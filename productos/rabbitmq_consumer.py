import json

import envios_almacen
from comun import rabbitmq
from comun.database import SessionLocal


def _procesar_mensaje_envio(ch, method, properties, body):
    # De todo lo que publica Transporte, a Productos solo le importa que un envío al almacén baje. Sin eventos_procesados
    # (comun/inbox.py): lleva la cantidad nueva y solo se baja, así que un repetido no cambia nada.
    datos = json.loads(body)
    if datos.get("evento") == envios_almacen.BAJADO:
        db = SessionLocal()
        try:
            envios_almacen.seguir_a_transporte(db, datos["envio_almacen_id"], datos["cantidad"])
        finally:
            db.close()
    ch.basic_ack(delivery_tag=method.delivery_tag)


# (exchange, cola, manejador). La conexión, los reintentos y las colas de fallidos están en comun/rabbitmq.py.
SUSCRIPCIONES = (
    ("eventos_envios", "productos_envios", _procesar_mensaje_envio),
)


def lanzar_consumidor_en_hilo():
    rabbitmq.lanzar_consumidor_en_hilo("Productos", SUSCRIPCIONES)
