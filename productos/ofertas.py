"""«En ChakraShop, lo entrego yo»: la oferta directa del agricultor (decisiones del usuario del 2026-12-21).

- El interruptor de la venta directa (venta_directa_activa) está APAGADO por defecto. Apagado, los compradores no ven
  las ofertas directas y ningún pedido descuenta de ellas, aunque llegue por la API. El agricultor tampoco puede subir la
  suya («Por ahora no disponible»); la que ya tenía sí la puede bajar o quitar: sirve antes del lanzamiento y también si
  un día se apaga como freno. Es la variable de entorno VENTA_DIRECTA_ACTIVA, que Productos y Pedidos leen de una sola
  ConfigMap (k8s/venta-directa.yaml). Se enciende cuando estén las pantallas del comprador y se hayan probado en el
  navegador.
- Cuando una oferta sale a la venta de verdad (producto publicado, con stock y la venta directa abierta) se sella una
  vez en la cadena de certificación el bloque venta_directa: lo que se compre así no pasa por el almacén. Idempotente por
  oferta en Certificación (la referencia es el id de la oferta).

El sello corre en el hilo de trabajos.py (una pasada por minuto en cada réplica) y, para no esperar, también justo
después de publicar o de cambiar la oferta. A diferencia de los retiros, aquí NO se toma la fila mientras se espera a
Certificación: la oferta la bloquean también las compras directas (descontar-stock-lote), que no deben esperar a otro
servicio. No hace falta: el sello no avisa a nadie y Certificación lo deja una sola vez por referencia (su índice único),
así que si dos réplicas sellan la misma oferta a la vez queda un solo bloque, y sellado_en se marca una sola vez (UPDATE
condicionado a que siga vacío).
"""
import logging
import os
from datetime import datetime, timedelta

import httpx

import models

logger = logging.getLogger("productos.ofertas")

HORAS_PERU = timedelta(hours=-5)  # Perú no cambia de hora: UTC-5 todo el año
LOTE = 50                         # ofertas por pasada; lo que sobre, en la siguiente
EVENTO_EN_LA_CADENA = "venta_directa"
CERTIFICACION_URL = os.getenv("CERTIFICACION_URL", "http://localhost:8008")
ESTADOS_PUBLICADOS = ("en_transito", "disponible")


def venta_directa_activa() -> bool:
    """El interruptor. Se lee en cada llamada (no al importar): así las pruebas lo cambian con monkeypatch.setenv."""
    return (os.getenv("VENTA_DIRECTA_ACTIVA") or "").strip().lower() in ("1", "true", "si", "sí", "yes")


def a_la_venta(oferta, producto) -> bool:
    """Si los compradores pueden comprar de esta oferta ahora."""
    return (oferta is not None and producto is not None and oferta.stock > 0
            and producto.estado in ESTADOS_PUBLICADOS and venta_directa_activa())


def texto_para_la_cadena(oferta, producto) -> str:
    dia = (datetime.utcnow() + HORAS_PERU).date()
    return (f"{producto.nombre} en venta directo del agricultor {producto.productor_nombre} desde el {dia:%d/%m/%Y}: "
            f"lo que se compre así no pasa por el almacén, lo entrega él mismo.")


def _llamar_a_certificacion(producto_id, referencia: str, texto: str) -> bool:
    """POST al endpoint interno de Certificación (idempotente por referencia). Devuelve si quedó sellado."""
    try:
        resp = httpx.post(
            f"{CERTIFICACION_URL}/certificacion/{producto_id}/eventos-productos",
            json={"evento": EVENTO_EN_LA_CADENA, "referencia": referencia, "datos": texto},
            headers={"X-Servicio-Secreto": os.getenv("PRODUCTOS_A_CERTIFICACION_SECRETO") or ""},
            timeout=5,
        )
    except httpx.RequestError:
        return False
    return resp.status_code == 200


def sellar(db, oferta_id) -> bool:
    """Sella una oferta que ya está a la venta y todavía no tiene su bloque. Devuelve si esta llamada la marcó como
    sellada. Si Certificación no responde, queda para la pasada siguiente. Sin filas tomadas mientras se espera a
    Certificación (ver el docstring del módulo)."""
    if not venta_directa_activa():
        return False
    oferta = (db.query(models.OfertaDirecta)
              .filter(models.OfertaDirecta.id == oferta_id, models.OfertaDirecta.sellado_en.is_(None))
              .populate_existing().first())
    producto = (db.query(models.Producto).filter(models.Producto.id == oferta.producto_id).populate_existing().first()
                if oferta is not None else None)
    if not a_la_venta(oferta, producto):
        db.rollback()
        return False
    producto_id, referencia, texto = oferta.producto_id, str(oferta.id), texto_para_la_cadena(oferta, producto)
    db.rollback()  # no se espera a Certificación con la transacción abierta
    if not _llamar_a_certificacion(producto_id, referencia, texto):
        logger.warning("No se pudo sellar en la cadena la oferta directa %s: se reintenta en la próxima pasada", oferta_id)
        return False
    marcadas = (db.query(models.OfertaDirecta)
                .filter(models.OfertaDirecta.id == oferta_id, models.OfertaDirecta.sellado_en.is_(None))
                .update({models.OfertaDirecta.sellado_en: datetime.utcnow()}, synchronize_session=False))
    db.commit()
    return marcadas == 1


def sellar_las_que_faltan(db) -> int:
    """Las ofertas a la venta que todavía no están en la cadena. Devuelve cuántas selló."""
    if not venta_directa_activa():
        return 0
    ids = [fila.id for fila in db.query(models.OfertaDirecta.id)
           .join(models.Producto, models.Producto.id == models.OfertaDirecta.producto_id)
           .filter(models.OfertaDirecta.sellado_en.is_(None), models.OfertaDirecta.stock > 0,
                   models.Producto.estado.in_(ESTADOS_PUBLICADOS))
           .order_by(models.OfertaDirecta.fecha_actualizacion).limit(LOTE).all()]
    db.rollback()
    return sum(1 for oferta_id in ids if sellar(db, oferta_id))


def sellar_sin_romper(db, oferta_id) -> None:
    """El intento inmediato, después de confirmar el cambio: si falla, lo hace el hilo en la próxima pasada."""
    try:
        sellar(db, oferta_id)
    except Exception:  # noqa: BLE001 - la oferta ya quedó guardada; el sello lo reintenta el hilo
        db.rollback()
        logger.warning("No se pudo sellar al momento la oferta directa %s: lo hará el hilo", oferta_id, exc_info=True)


PASOS = (sellar_las_que_faltan,)
