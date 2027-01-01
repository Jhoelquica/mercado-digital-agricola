import json

from comun import inbox, rabbitmq
from comun.database import SessionLocal
import avisos_externos
import models
from mensajes import (mensaje_bajada_no_aplicada, mensaje_cobro, mensaje_demora, mensaje_devolucion_a_mano, mensaje_entrega,
                      mensaje_entregas_en_pausa, mensaje_entregas_reactivadas, mensaje_envio, mensaje_pago,
                      mensaje_pedido_creado, mensaje_recojo, mensaje_recojo_anulado, mensaje_recojo_anulado_contratado,
                      mensaje_recojo_bajado, mensaje_recojo_bajado_contratado, mensaje_recojo_sin_vehiculo,
                      mensaje_reserva_sin_envio, mensaje_retiro)


# Un evento llega por una sola de las 4 colas (cada uno se publica en un solo exchange): basta el nombre del servicio.
CONSUMIDOR = "notificaciones"

# Lo que le pasa a un retiro del almacén, contado al agricultor que lo pidió (Productos manda su usuario).
EVENTOS_DE_RETIRO_PARA_EL_AGRICULTOR = ("retiro_cancelado", "retiro_entregado", "retiro_por_vencer", "retiro_vencido")
# Lo que le pasa a un pedido que lleva el propio agricultor, contado a él (Transporte manda su usuario).
EVENTOS_DE_ENTREGA_PARA_EL_AGRICULTOR = ("pedido_por_entregar", "entrega_por_vencer", "entrega_prorrogada", "entrega_cancelada",
                                         "entrega_a_un_repartidor")


def _comprador_de(db, pedido_id):
    """De quién es un aviso sobre un pedido cuando el evento no lo dice (el estado de su envío, los de Pagos): de quien
    recibió el de pedido_creado. Los demás avisos de ese pedido pueden ser del agricultor que lo lleva."""
    return (db.query(models.Notificacion.usuario_id)
            .filter(models.Notificacion.pedido_id == pedido_id, models.Notificacion.tipo == "pedido_creado",
                    models.Notificacion.usuario_id.isnot(None))
            .limit(1).scalar())


def _guardar(evento_id, *avisos: dict) -> bool:
    """Guarda los avisos de un evento (las columnas de cada uno) y los manda fuera de la aplicación (push o correo). Devuelve
    si los guardó: el mismo evento repetido (mismo evento_id) no guarda nada ni vuelve a mandar el push o el correo."""
    db = SessionLocal()
    try:
        # La marca del evento y los avisos van en la misma transacción (comun/inbox.py).
        if inbox.ya_procesado(db, CONSUMIDOR, evento_id):
            print(f"[Notificaciones] El evento {evento_id} ya tiene su aviso: no se repite")
            return False
        for aviso in avisos:
            # El de un rol no es de nadie en particular: con el comprador como dueño, le llegaría a él lo que es para los admins.
            if aviso.get("usuario_id") is None and aviso.get("rol_destino") is None and aviso.get("pedido_id") is not None:
                aviso["usuario_id"] = _comprador_de(db, aviso["pedido_id"])
            db.add(models.Notificacion(**aviso))
        db.commit()
    finally:
        db.close()
    # H6: además, al celular (Web Push) o, de respaldo, por correo. En otro hilo y sin poder romper este consumo. Solo
    # llega aquí un aviso recién guardado.
    for aviso in avisos:
        print(f"[Notificaciones] {aviso['mensaje']}")
        avisos_externos.despachar(aviso.get("usuario_id"), aviso["tipo"], aviso["mensaje"], rol=aviso.get("rol_destino"))
    return True


def _guardar_notificacion(tipo: str, mensaje: str, evento_id=None, **columnas) -> bool:
    """Un evento con un solo aviso, que es lo de casi siempre."""
    return _guardar(evento_id, {"tipo": tipo, "mensaje": mensaje, **columnas})


def _procesar_mensaje(ch, method, properties, body):
    datos = json.loads(body)
    evento = datos.get("evento")
    evento_id = inbox.evento_id_de(datos)

    if evento == "pedido_creado":
        _guardar_notificacion(
            pedido_id=datos["pedido_id"],
            tipo="pedido_creado",
            mensaje=mensaje_pedido_creado(datos),
            usuario_id=datos.get("usuario_id"),
            evento_id=evento_id,
        )
    elif evento == "envio_actualizado":
        _guardar_notificacion(
            pedido_id=datos["pedido_id"],
            tipo="envio_actualizado",
            mensaje=mensaje_envio(datos),
            estado=datos.get("estado"),
            evento_id=evento_id,
        )
    elif evento == "producto_disponible":
        _guardar_notificacion(
            producto_id=datos["producto_id"],
            usuario_id=datos.get("usuario_id"),
            tipo="producto_disponible",
            mensaje=f"¡Buenas noticias! El producto \"{datos.get('nombre_producto')}\" que reservaste ya está disponible para comprar.",
            evento_id=evento_id,
        )
    elif evento == "recojo_actualizado" and datos.get("usuario_id") and datos.get("producto_id"):
        # El recojo de una cosecha en la chacra: el aviso es para el agricultor (Transporte manda su usuario).
        _guardar_notificacion(producto_id=datos["producto_id"], usuario_id=datos["usuario_id"], tipo="recojo_actualizado",
                              mensaje=mensaje_recojo(datos), estado=datos.get("estado"), evento_id=evento_id)
    elif evento == "recojo_sin_vehiculo" and datos.get("producto_id"):
        # H8: para todos los admins (y sus celulares): hay que contratar un transporte.
        _guardar_notificacion(producto_id=datos["producto_id"], rol_destino="admin", tipo=evento,
                              mensaje=mensaje_recojo_sin_vehiculo(datos), evento_id=evento_id)
    elif evento == "recojo_anulado_contratado" and datos.get("producto_id"):
        _guardar_notificacion(producto_id=datos["producto_id"], rol_destino="admin", tipo=evento,
                              mensaje=mensaje_recojo_anulado_contratado(datos), evento_id=evento_id)
    elif evento == "recojo_bajado_contratado" and datos.get("producto_id"):
        _guardar_notificacion(producto_id=datos["producto_id"], rol_destino="admin", tipo=evento,
                              mensaje=mensaje_recojo_bajado_contratado(datos), evento_id=evento_id)
    elif evento in ("recojo_bajado", "recojo_anulado") and datos.get("usuario_id") and datos.get("producto_id"):
        # Al repartidor que lo tiene (Transporte manda su usuario): el agricultor manda menos, o ya nada.
        _guardar_notificacion(producto_id=datos["producto_id"], usuario_id=datos["usuario_id"], tipo=evento,
                              mensaje=mensaje_recojo_bajado(datos) if evento == "recojo_bajado" else mensaje_recojo_anulado(datos),
                              evento_id=evento_id)
    elif evento == "reserva_sin_envio" and datos.get("usuario_id") and datos.get("producto_id"):
        _guardar_notificacion(producto_id=datos["producto_id"], usuario_id=datos["usuario_id"], tipo=evento,
                              mensaje=mensaje_reserva_sin_envio(datos), evento_id=evento_id)
    elif evento == "retiro_solicitado" and datos.get("producto_id"):
        # Un retiro nuevo del almacén: para todos los admins (y sus celulares), como el recojo sin vehículo.
        _guardar_notificacion(producto_id=datos["producto_id"], rol_destino="admin", tipo=evento,
                              mensaje=mensaje_retiro(datos), evento_id=evento_id)
    elif evento in EVENTOS_DE_RETIRO_PARA_EL_AGRICULTOR and datos.get("usuario_id") and datos.get("producto_id"):
        _guardar_notificacion(producto_id=datos["producto_id"], usuario_id=datos["usuario_id"], tipo=evento,
                              mensaje=mensaje_retiro(datos), evento_id=evento_id)
    elif evento == "bajada_no_aplicada" and datos.get("usuario_id") and datos.get("producto_id"):
        # Al agricultor: quiso mandar menos al almacén justo cuando se lo recibían.
        _guardar_notificacion(producto_id=datos["producto_id"], usuario_id=datos["usuario_id"], tipo=evento,
                              mensaje=mensaje_bajada_no_aplicada(datos), evento_id=evento_id)
    elif evento in EVENTOS_DE_ENTREGA_PARA_EL_AGRICULTOR and datos.get("usuario_id") and datos.get("pedido_id"):
        _guardar_notificacion(pedido_id=datos["pedido_id"], usuario_id=datos["usuario_id"], tipo=evento,
                              mensaje=mensaje_entrega(datos), evento_id=evento_id)
    elif evento == "entrega_demorada" and datos.get("pedido_id"):
        # Al comprador, como los del envío: Transporte no sabe quién es.
        _guardar_notificacion(pedido_id=datos["pedido_id"], tipo=evento, mensaje=mensaje_demora(datos), evento_id=evento_id)
    elif evento == "entregas_en_pausa" and datos.get("usuario_id"):
        # Al agricultor y a todos los admins, que son quienes las reactivan.
        _guardar(evento_id,
                 {"usuario_id": datos["usuario_id"], "tipo": evento, "mensaje": mensaje_entregas_en_pausa(datos)},
                 {"rol_destino": "admin", "tipo": evento, "mensaje": mensaje_entregas_en_pausa(datos, para_los_admins=True)})
    elif evento == "entregas_reactivadas" and datos.get("usuario_id"):
        _guardar_notificacion(usuario_id=datos["usuario_id"], tipo=evento, mensaje=mensaje_entregas_reactivadas(datos),
                              evento_id=evento_id)
    elif evento == "pago_a_beneficiario" and datos.get("usuario_id"):
        # El pago semanal a un agricultor o repartidor: Pagos manda a quién avisarle.
        _guardar_notificacion(usuario_id=datos["usuario_id"], tipo=evento, mensaje=mensaje_cobro(datos), evento_id=evento_id)
    elif (evento in ("pago_confirmado", "saldo_pagado", "pago_rechazado", "saldo_rechazado", "pago_reembolsado", "devolucion_hecha")
          and datos.get("pedido_id")):
        # Pagos no manda el usuario: se toma del aviso de pedido_creado de ese pedido (ver _guardar_notificacion).
        _guardar_notificacion(pedido_id=datos["pedido_id"], tipo=evento, mensaje=mensaje_pago(datos), evento_id=evento_id)
    elif evento == "devolucion_a_mano" and datos.get("pedido_id"):
        # Para todos los admins: lo pagado por transferencia no lo devuelve Culqi, lo devuelven ellos.
        _guardar_notificacion(pedido_id=datos["pedido_id"], rol_destino="admin", tipo=evento,
                              mensaje=mensaje_devolucion_a_mano(datos), evento_id=evento_id)

    ch.basic_ack(delivery_tag=method.delivery_tag)


# (exchange, cola, manejador). La conexión, los reintentos y las colas de fallidos están en comun/rabbitmq.py.
SUSCRIPCIONES = (
    ("eventos_pedidos", "notificaciones_pedidos", _procesar_mensaje),
    ("eventos_envios", "notificaciones_envios", _procesar_mensaje),
    ("eventos_productos", "notificaciones_productos", _procesar_mensaje),
    ("eventos_pagos", "notificaciones_pagos", _procesar_mensaje),
)


def lanzar_consumidor_en_hilo():
    rabbitmq.lanzar_consumidor_en_hilo("Notificaciones", SUSCRIPCIONES)
