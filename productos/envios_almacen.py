"""«Bajar lo que mando al almacén» (decisiones del usuario del 2026-12-21): mientras la cosecha la tenga él, el agricultor
puede mandar menos de lo que declaró, o nada. Lo que baja vuelve a «Te queda por vender» y la cantidad declarada del envío
pasa a ser la nueva: la llegada compara contra ella, así lo que vendió antes de mandarla no queda escrito como merma.

Quién lo decide:
- si el envío ya tiene recojo, Transporte, el único que sabe si ya lo recogieron. Lo baja ahí y publica envio_almacen_bajado,
  que aquí se sigue (rabbitmq_consumer.py);
- si no tiene recojo, Productos (POST /productos/envios-almacen/{id}/bajar), que publica el mismo evento por si justo alguien
  pidió el recojo con la cantidad de antes.
El evento lleva la cantidad nueva, no la diferencia, y los dos lados solo bajan: uno repetido, atrasado o cruzado con otro
no deshace nada. Un envío que ya llegó no se toca.

Al confirmar una llegada (_recibir_envio, en main.py) el evento puede estar todavía en camino, y lo que bajó quedaría sellado
como merma. Por eso el admin confirma diciendo qué cantidad declarada vio, que se rechaza si cambió, y antes de sellar se le
pregunta a Transporte cuánto manda ahora: desde que contesta, Transporte ya no acepta bajarlo. Lo que pesó el admin queda
anotado en el envío antes de sellarlo: si Certificación no contesta no se sabe si lo selló, y por eso ya no se baja.
"""
import logging
from datetime import datetime

import cache
import models
from comun.venta_directa import venta_directa_activa
from eventos import registrar_evento

logger = logging.getLogger("productos.envios_almacen")

EN_CAMINO, RECIBIDO, ANULADO = "en_camino", "recibido", "anulado"
BAJADO = "envio_almacen_bajado"  # el evento: lo publican Transporte y Productos, con la cantidad nueva


def bloquear(db, envio_id):
    """(producto, envio) con sus filas tomadas, o (None, None) si no existe. Primero el producto y después el envío: el
    mismo orden que al mandarlo."""
    envio = db.query(models.EnvioAlmacen).filter(models.EnvioAlmacen.id == envio_id).first()
    if envio is None:
        return None, None
    producto = (db.query(models.Producto).filter(models.Producto.id == envio.producto_id)
                .with_for_update().populate_existing().first())
    envio = (db.query(models.EnvioAlmacen).filter(models.EnvioAlmacen.id == envio_id)
             .with_for_update().populate_existing().first())
    return producto, envio


def ya_lo_pesaron(envio) -> bool:
    """El admin ya confirmó cuánto llegó, aunque todavía falte que quede sellado: lo que manda no cambia más."""
    return envio.estado == RECIBIDO or envio.cantidad_recibida is not None


def bajar(db, producto, envio, cantidad: int) -> None:
    """El envío pasa a llevar `cantidad`, menos que antes; con 0 se anula. Con las dos filas tomadas y sin commit."""
    antes = envio.cantidad
    if envio.cantidad_inicial is None:
        envio.cantidad_inicial = antes
    envio.cantidad = cantidad
    envio.bajado_en = datetime.utcnow()
    if envio.al_publicar:  # el primero: es lo que el producto puso en ChakraShop desde el almacén
        if producto.cantidad_cosechada is None:  # los publicados antes de guardarla salieron con toda su cosecha
            producto.cantidad_cosechada = antes
        producto.stock = producto.cantidad_publicada = cantidad
    if cantidad == 0:
        _anular(db, producto, envio)


def _anular(db, producto, envio) -> None:
    """Ya no manda nada. Si era el primer envío y el producto no tiene nada a la venta en ChakraShop, sale del catálogo:
    vuelve a ser un borrador, que puede publicar de nuevo. Si ya se vendió algo de lo que entrega él, se queda publicado
    (agotado), para que quien le compró lo siga viendo."""
    envio.estado = ANULADO
    if producto.estado == "en_transito":
        oferta = (db.query(models.OfertaDirecta).filter(models.OfertaDirecta.producto_id == producto.id)
                  .with_for_update().first())
        sigue = oferta is not None and (oferta.asignada > oferta.stock or (oferta.stock > 0 and venta_directa_activa()))
        producto.estado = "disponible" if sigue else "borrador"
        if not sigue:
            producto.cantidad_publicada = producto.fecha_publicacion = None
    # Quien lo reservó se entera de que ya no viene. Su reserva sigue: si vuelve a mandar, se le avisa al llegar.
    for reserva in db.query(models.Reserva).filter(models.Reserva.producto_id == producto.id,
                                                   models.Reserva.avisada_en.is_(None)).all():
        registrar_evento(db, "reserva_sin_envio", {
            "usuario_id": str(reserva.comprador_id), "producto_id": str(producto.id), "nombre_producto": producto.nombre})


def seguir_a_transporte(db, envio_id, cantidad: int) -> None:
    """Transporte bajó el recojo de ese envío: el envío lo sigue."""
    producto, envio = bloquear(db, envio_id)
    if envio is None:
        logger.warning("Transporte bajó el envío al almacén %s, que no existe: se ignora", envio_id)
    elif envio.estado != EN_CAMINO or ya_lo_pesaron(envio) or cantidad >= envio.cantidad:
        logger.info("El envío al almacén %s ya está en '%s' con %s: el aviso de Transporte (%s) no cambia nada",
                    envio_id, envio.estado, envio.cantidad, cantidad)
    else:
        bajar(db, producto, envio, cantidad)
        db.commit()
        cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
        return
    db.rollback()
