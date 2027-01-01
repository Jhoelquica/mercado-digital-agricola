"""Los eventos de Transporte salen por el exchange eventos_envios, siempre por la bandeja de salida (comun/bandeja_salida.py):
registrar_evento(sesion, tipo, datos) los deja en la transacción del cambio que los origina y solo el relevo publica."""
from functools import partial

from comun.bandeja_salida import registrar_evento as registrar_en

EXCHANGE = "eventos_envios"
registrar_evento = partial(registrar_en, exchange=EXCHANGE)


def evento_envio_actualizado(envio) -> dict:
    """envio_actualizado con lo que Notificaciones necesita para escribirle al comprador un aviso claro (la ciudad, si
    va por agencia o en camión, la guía de la agencia): "en_destino" solo no le dice que tiene que pagar su saldo.
    Con productor_id, solo si lo lleva el propio agricultor: él se lo entrega, y a él se le paga el envío."""
    del_agricultor = {
        "productor_id": str(envio.productor_id),
        "dia_entrega": envio.dia_entrega.isoformat() if envio.dia_entrega else None,
    } if envio.lo_lleva_el_agricultor else {}
    return {
        **del_agricultor,
        "evento": "envio_actualizado",
        "pedido_id": str(envio.pedido_id),
        "estado": envio.estado,
        "modalidad_envio": envio.modalidad_envio or "local",
        "destino_ciudad": envio.destino_ciudad,
        "sacos": envio.sacos,
        "agencia_nombre": envio.agencia_nombre,
        "numero_guia": envio.numero_guia,
    }
