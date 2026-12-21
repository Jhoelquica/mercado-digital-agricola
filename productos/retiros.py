"""Lo que pasa con un retiro del almacén sin que nadie toque un botón (decisiones del usuario del 2026-12-21):

- vence: si termina su día de recojo (en Perú) sin entrega, la cantidad vuelve a la venta en ChakraShop y se le avisa al
  agricultor;
- avisa el día antes de su día de recojo ("mañana es tu último día"), una sola vez;
- sella en la cadena de certificación los entregados (bloque retiro_almacen, idempotente por retiro en Certificación).
  Un retiro pendiente, cancelado o vencido nunca se sella.

Cada réplica de Productos (corren 3) tiene un hilo que hace una pasada cada INTERVALO_SEGUNDOS. Ninguna fila se procesa
dos veces: cada paso toma las filas con with_for_update(skip_locked=True) (lo que otra réplica, o un botón, tiene tomado
se salta y queda para la pasada siguiente) y vuelve a comprobar el estado con la fila ya tomada. El orden de bloqueo es el
mismo que al pedir y cancelar un retiro (el producto y después el retiro): una pasada y un botón no se trancan entre sí.

Los avisos salen por la bandeja de salida (eventos.registrar_evento), en la misma transacción que el cambio: si el cambio
se deshace, el aviso no sale; si se confirma, sale aunque RabbitMQ esté caído.
"""
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta

import httpx

import cache
import models
from comun.database import SessionLocal
from eventos import registrar_evento

logger = logging.getLogger("productos.retiros")

INTERVALO_SEGUNDOS = 60
HORAS_PERU = timedelta(hours=-5)  # Perú no cambia de hora: UTC-5 todo el año
DIAS_PARA_RECOGER = 7             # el día de recojo: hoy o hasta 7 días adelante
LOTE = 50                         # filas por paso en cada pasada; lo que sobre, en la siguiente

CERTIFICACION_URL = os.getenv("CERTIFICACION_URL", "http://localhost:8008")
EVENTO_EN_LA_CADENA = "retiro_almacen"


def hoy_en_peru(ahora: datetime | None = None) -> date:
    return ((ahora or datetime.utcnow()) + HORAS_PERU).date()


def inicio_del_dia_en_utc(dia: date) -> datetime:
    """Las 00:00 de ese día en Perú, en la hora UTC con que se guardan las fechas."""
    return datetime(dia.year, dia.month, dia.day) - HORAS_PERU


def ultimo_dia_valido(ahora: datetime | None = None) -> date:
    return hoy_en_peru(ahora) + timedelta(days=DIAS_PARA_RECOGER)


# ---------------------------------------------------------------- avisos

def _datos_del_retiro(retiro, producto) -> dict:
    return {
        "retiro_id": str(retiro.id),
        "producto_id": str(retiro.producto_id),
        "producto_nombre": producto.nombre if producto else None,
        "cantidad": retiro.cantidad,
        "unidad": (producto.unidad_medida if producto else None) or "kg",
        "fecha_recojo": retiro.fecha_recojo.isoformat() if retiro.fecha_recojo else None,
    }


def avisar_al_agricultor(db, tipo: str, retiro, producto, **extra) -> bool:
    """Deja en la bandeja de salida (en la transacción de db) un aviso para el agricultor que pidió el retiro. Los retiros
    de antes no guardan quién lo pidió: sin a quién avisarle, no se deja nada. Devuelve si lo dejó."""
    if not retiro.solicitado_por:
        return False
    registrar_evento(db, tipo, {"usuario_id": retiro.solicitado_por, **_datos_del_retiro(retiro, producto), **extra})
    return True


def avisar_a_los_admins(db, retiro, producto) -> None:
    """Un retiro nuevo: el aviso va a todos los admins (aviso por rol, como el recojo sin vehículo)."""
    registrar_evento(db, "retiro_solicitado", {**_datos_del_retiro(retiro, producto),
                                               "productor_nombre": producto.productor_nombre if producto else None})


# ---------------------------------------------------------------- vencer

def vencer_retiros(db, ahora: datetime | None = None) -> int:
    """Los pendientes cuyo día de recojo ya terminó (en Perú): la cantidad vuelve al stock, quedan "vencido" y se le
    avisa al agricultor. Devuelve cuántos venció en esta pasada."""
    ahora = ahora or datetime.utcnow()
    hoy = hoy_en_peru(ahora)
    candidatos = (db.query(models.RetiroAlmacen.id, models.RetiroAlmacen.producto_id)
                  .filter(models.RetiroAlmacen.estado == "pendiente", models.RetiroAlmacen.fecha_recojo < hoy)
                  .order_by(models.RetiroAlmacen.fecha_recojo).limit(LOTE).all())
    db.rollback()
    vencidos = 0
    for retiro_id, producto_id in candidatos:
        # Primero el producto y después el retiro (el orden de pedir_retiro y cancelar_retiro). Lo que otro tiene tomado
        # se salta: si era otra réplica, ella lo vence; si era un botón, se revisa en la pasada siguiente.
        producto = (db.query(models.Producto).filter(models.Producto.id == producto_id)
                    .with_for_update(skip_locked=True).populate_existing().first())
        retiro = None
        if producto is not None:
            retiro = (db.query(models.RetiroAlmacen)
                      .filter(models.RetiroAlmacen.id == retiro_id, models.RetiroAlmacen.estado == "pendiente",
                              models.RetiroAlmacen.fecha_recojo < hoy)
                      .with_for_update(skip_locked=True).populate_existing().first())
        if retiro is None:
            db.rollback()
            continue
        producto.stock = (producto.stock or 0) + retiro.cantidad
        retiro.estado = "vencido"
        retiro.fecha_resolucion = ahora
        retiro.resuelto_por_rol = "sistema"
        retiro.resuelto_por = None
        avisar_al_agricultor(db, "retiro_vencido", retiro, producto)
        db.commit()
        cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto_id)))
        vencidos += 1
    return vencidos


# ---------------------------------------------------------------- avisar el día antes

def avisar_retiros_por_vencer(db, ahora: datetime | None = None) -> int:
    """El día antes de su día de recojo (el último), un aviso al agricultor, una sola vez. Uno pedido hoy para mañana no lo
    recibe: acaba de elegir ese día. Devuelve cuántos avisos dejó."""
    ahora = ahora or datetime.utcnow()
    hoy = hoy_en_peru(ahora)
    retiros = (db.query(models.RetiroAlmacen)
               .filter(models.RetiroAlmacen.estado == "pendiente",
                       models.RetiroAlmacen.aviso_por_vencer_en.is_(None),
                       models.RetiroAlmacen.fecha_recojo == hoy + timedelta(days=1),
                       models.RetiroAlmacen.fecha_solicitud < inicio_del_dia_en_utc(hoy))
               .order_by(models.RetiroAlmacen.fecha_solicitud)
               .with_for_update(skip_locked=True).limit(LOTE).all())
    for retiro in retiros:
        producto = db.query(models.Producto).filter(models.Producto.id == retiro.producto_id).first()
        retiro.aviso_por_vencer_en = ahora
        avisar_al_agricultor(db, "retiro_por_vencer", retiro, producto)
    db.commit()
    return len(retiros)


# ---------------------------------------------------------------- sellar en la cadena

def texto_para_la_cadena(retiro, producto) -> str:
    """Lo que queda escrito en la cadena (y se ve al escanear el QR): cuánto volvió al agricultor y qué día."""
    unidad = producto.unidad_medida or "kg"
    quien = (producto.productor_nombre or "").strip()
    agricultor = f"al agricultor {quien}" if quien else "a su agricultor"
    dia = hoy_en_peru(retiro.fecha_resolucion or datetime.utcnow())
    return f"{retiro.cantidad} {unidad} de {producto.nombre} volvieron {agricultor} desde el almacén el {dia:%d/%m/%Y}."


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


def sellar(db, retiro_id) -> bool:
    """Sella un retiro entregado que todavía no está sellado, si nadie lo está sellando ahora (la fila se toma con
    skip_locked). Devuelve si quedó sellado en esta llamada. Si Certificación no responde, queda para la pasada siguiente."""
    retiro = (db.query(models.RetiroAlmacen)
              .filter(models.RetiroAlmacen.id == retiro_id, models.RetiroAlmacen.estado == "entregado",
                      models.RetiroAlmacen.sellado_en.is_(None))
              .with_for_update(skip_locked=True).populate_existing().first())
    if retiro is None:
        db.rollback()
        return False
    producto = db.query(models.Producto).filter(models.Producto.id == retiro.producto_id).first()
    if not _llamar_a_certificacion(retiro.producto_id, str(retiro.id), texto_para_la_cadena(retiro, producto)):
        db.rollback()
        logger.warning("No se pudo sellar en la cadena el retiro %s: se reintenta en la próxima pasada", retiro_id)
        return False
    retiro.sellado_en = datetime.utcnow()
    db.commit()
    return True


def sellar_entregados(db) -> int:
    """Los entregados que todavía no están en la cadena (Certificación no respondió al entregarlos). Devuelve cuántos selló."""
    ids = [fila.id for fila in db.query(models.RetiroAlmacen.id)
           .filter(models.RetiroAlmacen.estado == "entregado", models.RetiroAlmacen.sellado_en.is_(None))
           .order_by(models.RetiroAlmacen.fecha_resolucion).limit(LOTE).all()]
    db.rollback()
    return sum(1 for retiro_id in ids if sellar(db, retiro_id))


# ---------------------------------------------------------------- el hilo

PASOS = (vencer_retiros, avisar_retiros_por_vencer, sellar_entregados)


def una_pasada(sesiones=SessionLocal) -> None:
    """Los tres pasos, cada uno en su sesión: si uno falla, los otros corren igual."""
    for paso in PASOS:
        db = sesiones()
        try:
            paso(db)
        except Exception:  # noqa: BLE001 - el hilo no se cae: se reintenta en la pasada siguiente
            db.rollback()
            logger.exception("Falló %s de los retiros: se reintenta en la próxima pasada", paso.__name__)
        finally:
            db.close()


def _siempre():
    while True:
        una_pasada()
        time.sleep(INTERVALO_SEGUNDOS)


def lanzar_en_hilo() -> None:
    threading.Thread(target=_siempre, daemon=True, name="retiros").start()
