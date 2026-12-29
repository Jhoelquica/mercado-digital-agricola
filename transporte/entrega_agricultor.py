"""Lo que el agricultor le lleva él mismo al comprador, sin repartidor. Son dos casos:

- el pedido directo («En ChakraShop, lo entrego yo»; decisiones del usuario del 2026-12-21). Nace con el pago aprobado:
  por_confirmar → confirmado (dijo qué día lo lleva) → en_camino → entregado;
- el pedido del almacén que ningún vehículo registrado puede cargar, si es todo de un solo agricultor:
  pendiente_entrega_directa → en_camino → entregado (ver proponer_envio_a_repartidor, en logica_repartidores.py).

Los dos se cierran como los del repartidor: con el código del comprador y una foto (confirmar_entrega, en main.py). La
ubicación del agricultor es opcional: nunca se muestra en vivo, y la del momento de entregar solo la ve el admin.

Los plazos de un pedido directo corren desde que nace su envío, segundos después de aprobarse el pago: si ese aviso llega
tarde por una caída nuestra, el agricultor no pierde tiempo.
"""
from datetime import date, datetime, timedelta

from fastapi import HTTPException

import models
from eventos import registrar_evento
from logica_repartidores import _obtener_pedido

PLAZO_CONFIRMAR = timedelta(hours=12)  # para decir qué día lo entrega
PLAZO_ENTREGAR = timedelta(hours=48)   # para entregarlo
HORAS_PERU = timedelta(hours=-5)       # Perú no cambia de hora: UTC-5 todo el año

POR_CONFIRMAR, CONFIRMADO, EN_CAMINO = "por_confirmar", "confirmado", "en_camino"
DEL_ALMACEN = "pendiente_entrega_directa"  # el pedido grande del almacén que le toca llevar a él
DIRECTOS_EN_CURSO = (POR_CONFIRMAR, CONFIRMADO, EN_CAMINO)
EN_CURSO = (*DIRECTOS_EN_CURSO, DEL_ALMACEN)

LOTE = 50  # filas por paso en cada pasada; lo que sobre, en la siguiente


def dia_en_peru(momento: datetime) -> date:
    return (momento + HORAS_PERU).date()


def plazos_desde(momento: datetime) -> dict:
    return {"confirmar_antes_de": momento + PLAZO_CONFIRMAR, "entregar_antes_de": momento + PLAZO_ENTREGAR}


# ---------------------------------------------------------------- lo que hace él

def confirmar_dia(envio, dia: date) -> bool:
    """Dice qué día lleva un pedido directo: de hoy al último día de su plazo. Lo puede cambiar mientras no haya salido.
    Devuelve si cambió algo (repetir el mismo día no avisa otra vez)."""
    if not envio.es_directo:
        raise HTTPException(status_code=409, detail="Este pedido no necesita que elijas un día: llévalo cuando puedas.")
    if envio.estado not in (POR_CONFIRMAR, CONFIRMADO):
        raise HTTPException(status_code=409, detail="Este pedido ya salió: el día no se puede cambiar.")
    hoy, ultimo = dia_en_peru(datetime.utcnow()), dia_en_peru(envio.entregar_antes_de)
    if hoy > ultimo:
        raise HTTPException(status_code=409, detail="Ya pasó el plazo para entregar este pedido.")
    if not hoy <= dia <= ultimo:
        hasta = "hoy" if ultimo == hoy else f"entre hoy y el {ultimo:%d/%m/%Y}"
        raise HTTPException(status_code=422, detail=f"Elige un día {hasta}: el pedido se entrega dentro de las 48 horas.")
    if envio.estado == CONFIRMADO and envio.dia_entrega == dia:
        return False
    envio.estado, envio.dia_entrega = CONFIRMADO, dia
    return True


def comprobar_que_puede_salir(envio) -> None:
    if envio.estado == POR_CONFIRMAR:
        raise HTTPException(status_code=409, detail="Primero di qué día lo vas a entregar.")
    if envio.estado not in (CONFIRMADO, DEL_ALMACEN):
        raise HTTPException(status_code=409, detail="Este pedido no está listo para salir.")


def comprobar_que_puede_entregar(envio) -> None:
    if envio.estado == POR_CONFIRMAR:
        raise HTTPException(status_code=409, detail="Primero di qué día lo vas a entregar.")
    if envio.estado not in (CONFIRMADO, EN_CAMINO, DEL_ALMACEN):
        raise HTTPException(status_code=409, detail="Este envío no está en un estado que permita confirmar la entrega")


def ubicacion_al_entregar(latitud, longitud) -> tuple[str | None, str | None]:
    """Dónde estaba al entregar, si su celular lo dijo. Nunca bloquea una entrega: lo que no sirve se descarta."""
    try:
        latitud, longitud = float(latitud), float(longitud)
    except (TypeError, ValueError):
        return None, None
    if abs(latitud) <= 90 and abs(longitud) <= 180:  # con NaN ninguna de las dos se cumple
        return str(latitud), str(longitud)
    return None, None


# ---------------------------------------------------------------- lo que se le avisa

def datos_del_aviso(envio) -> dict:
    """Lo que lleva cada aviso al agricultor sobre un pedido que le toca entregar. Las horas van en UTC, sin zona."""
    return {
        "usuario_id": str(envio.productor_usuario_id),
        "productor_id": str(envio.productor_id),
        "pedido_id": str(envio.pedido_id),
        "confirmar_antes_de": envio.confirmar_antes_de.isoformat(),
        "entregar_antes_de": envio.entregar_antes_de.isoformat(),
        "dia_entrega": envio.dia_entrega.isoformat() if envio.dia_entrega else None,
    }


def _sin_avisar():
    return (models.Envio.origen == models.ORIGEN_DIRECTO, models.Envio.productor_usuario_id.is_(None),
            models.Envio.estado.in_(DIRECTOS_EN_CURSO))


def avisar_pedido_nuevo(db, envio_id) -> bool:
    """Le avisa al agricultor que tiene un pedido por entregar, una sola vez: el aviso sale en la misma transacción que
    anota su cuenta en el envío. Esa cuenta la dice Pedidos; si no contesta, se reintenta en la próxima pasada (trabajos.py).
    Devuelve si le avisó."""
    pedido_id = db.query(models.Envio.pedido_id).filter(models.Envio.id == envio_id, *_sin_avisar()).scalar()
    db.rollback()  # nada abierto mientras contesta Pedidos
    pedido = (_obtener_pedido(pedido_id) if pedido_id else None) or {}
    if not pedido.get("productor_usuario_id"):
        return False
    envio = (db.query(models.Envio).filter(models.Envio.id == envio_id, *_sin_avisar())
             .with_for_update(skip_locked=True).populate_existing().first())
    if envio is None:  # otra réplica le está avisando, o ya le avisó
        db.rollback()
        return False
    envio.productor_usuario_id = pedido["productor_usuario_id"]
    db.flush()  # la cuenta, ya como la lee datos_del_aviso
    productos = [item["producto_nombre"] for item in pedido.get("items") or [] if item.get("producto_nombre")]
    registrar_evento(db, "pedido_por_entregar", {**datos_del_aviso(envio), "productos": productos})
    db.commit()
    return True


def avisar_pedidos_nuevos(db) -> int:
    """Los que se quedaron sin avisar porque Pedidos no contestó cuando nacieron. Devuelve a cuántos les avisó."""
    pendientes = (db.query(models.Envio.id).filter(*_sin_avisar())
                  .order_by(models.Envio.fecha_creacion).limit(LOTE).all())
    db.rollback()
    return sum(avisar_pedido_nuevo(db, envio_id) for (envio_id,) in pendientes)


PASOS = (avisar_pedidos_nuevos,)
