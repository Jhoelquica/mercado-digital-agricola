"""Lo que el agricultor le lleva él mismo al comprador, sin repartidor. Son dos casos:

- el pedido directo («En ChakraShop, lo entrego yo»; decisiones del usuario del 2026-12-21). Nace con el pago aprobado:
  por_confirmar → confirmado (dijo qué día lo lleva) → en_camino → entregado;
- el pedido del almacén que ningún vehículo registrado puede cargar, si es todo de un solo agricultor:
  pendiente_entrega_directa → en_camino → entregado (ver proponer_envio_a_repartidor, en logica_repartidores.py).

Los dos se cierran como los del repartidor: con el código del comprador y una foto (confirmar_entrega, en main.py). La
ubicación del agricultor es opcional: nunca se muestra en vivo, y la del momento de entregar solo la ve el admin.

Los plazos de un pedido directo corren desde que nace su envío, segundos después de aprobarse el pago: si ese aviso llega
tarde por una caída nuestra, el agricultor no pierde tiempo. Al que ya va en camino cuando vence el de entregar se le dan 3
horas más, una sola vez (dar_prorroga; decisión del usuario del 2026-12-31). Si vence uno, el pedido se cancela y se devuelve
todo, en tres pasos que se pueden repetir sin efectos dobles: aquí se cancela el envío (vencer_plazos), Pagos devuelve el
dinero (devolver_lo_vencido) y, con su aviso, Pedidos cancela el pedido.
"""
import logging
from datetime import date, datetime, timedelta

import httpx
from fastapi import HTTPException
from sqlalchemy import and_, exists, or_
from sqlalchemy.dialects.postgresql import insert

import models
from eventos import registrar_evento
from logica_liquidacion_repartidor import PAGOS_URL, TRANSPORTE_A_PAGOS_SECRETO
from logica_repartidores import _obtener_pedido

logger = logging.getLogger("transporte.entrega_agricultor")

PLAZO_CONFIRMAR = timedelta(hours=12)  # para decir qué día lo entrega
PLAZO_ENTREGAR = timedelta(hours=48)   # para entregarlo
PRORROGA = timedelta(hours=3)          # una sola, si al vencer el de entregar ya va en camino
AVISAR_ANTES = timedelta(hours=2)      # de que venza cada uno
CONFIRMACION, ENTREGA = "confirmacion", "entrega"  # cómo se llama cada plazo, también en Pagos y en Pedidos
ESPERA_A_PAGOS = 60                         # segundos: Pagos le pide cada devolución a Culqi antes de contestar
ENTRE_DEVOLUCIONES = timedelta(minutes=2)   # más que ESPERA_A_PAGOS: nadie la repite mientras otro la está pidiendo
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

def recordar_cuenta(db, productor_id, usuario_id) -> None:
    """Con qué cuenta entra ese agricultor (ver CuentaDeAgricultor). Solo escribe la primera vez, o si cambió."""
    anotada = db.get(models.CuentaDeAgricultor, productor_id)
    if anotada is None or str(anotada.usuario_id) != str(usuario_id):
        db.execute(insert(models.CuentaDeAgricultor).values(productor_id=productor_id, usuario_id=usuario_id)
                   .on_conflict_do_update(index_elements=["productor_id"], set_={"usuario_id": usuario_id}))
        db.commit()


def datos_del_aviso(envio) -> dict:
    """Lo que lleva cada aviso al agricultor sobre un pedido que le toca entregar. Las horas van en UTC, sin zona; el grande
    del almacén no tiene plazos."""
    def texto(momento):
        return momento.isoformat() if momento else None

    return {
        "usuario_id": str(envio.productor_usuario_id),
        "productor_id": str(envio.productor_id),
        "pedido_id": str(envio.pedido_id),
        "confirmar_antes_de": texto(envio.confirmar_antes_de),
        "entregar_antes_de": texto(envio.entregar_antes_de),
        "dia_entrega": texto(envio.dia_entrega),
    }


def _tomar(db, envio_id, *condiciones):
    """El envío, bloqueado y vuelto a comprobar con lo que hay ahora. None si ya no cumple o si lo tiene otro: una réplica, o
    quien lo está entregando en este momento."""
    envio = (db.query(models.Envio).filter(models.Envio.id == envio_id, *condiciones)
             .with_for_update(skip_locked=True).populate_existing().first())
    if envio is None:
        db.rollback()
    return envio


def _ids(db, *condiciones) -> list:
    ids = [fila.id for fila in db.query(models.Envio.id).filter(*condiciones)
           .order_by(models.Envio.fecha_creacion).limit(LOTE).all()]
    db.rollback()
    return ids


def _sin_avisar():
    # Los del almacén, recién cuando se sabe la cuenta de su agricultor: los demás no ocupan el lote ni se preguntan en vano.
    se_sabe_su_cuenta = exists().where(models.CuentaDeAgricultor.productor_id == models.Envio.productor_id)
    return (models.Envio.productor_usuario_id.is_(None),
            or_(and_(models.Envio.origen == models.ORIGEN_DIRECTO, models.Envio.estado.in_(DIRECTOS_EN_CURSO)),
                and_(models.Envio.estado == DEL_ALMACEN, se_sabe_su_cuenta)))


def avisar_pedido_nuevo(db, envio_id) -> bool:
    """Le avisa al agricultor que tiene un pedido por entregar, una sola vez: el aviso sale en la misma transacción que
    anota su cuenta en el envío. La de un pedido directo la dice Pedidos. Si Pedidos no contesta, se reintenta en la próxima
    pasada (trabajos.py). Devuelve si le avisó."""
    pedido_id = db.query(models.Envio.pedido_id).filter(models.Envio.id == envio_id, *_sin_avisar()).scalar()
    db.rollback()  # nada abierto mientras contesta Pedidos
    pedido = _obtener_pedido(pedido_id) if pedido_id else None
    envio = _tomar(db, envio_id, *_sin_avisar()) if pedido else None
    if envio is None:  # no contestó, o lo tiene otra réplica, o ya se le avisó
        return False
    cuenta = (pedido.get("productor_usuario_id") if envio.es_directo
              else db.get(models.CuentaDeAgricultor, envio.productor_id).usuario_id)
    if not cuenta:
        db.rollback()
        return False
    envio.productor_usuario_id = cuenta
    productos = [item["producto_nombre"] for item in pedido.get("items") or [] if item.get("producto_nombre")]
    registrar_evento(db, "pedido_por_entregar", {
        **datos_del_aviso(envio), "origen": envio.origen or models.ORIGEN_ALMACEN, "productos": productos,
        "peso_total_kg": pedido.get("peso_total_kg")})
    db.commit()
    return True


def avisar_pedidos_nuevos(db) -> int:
    """Los grandes del almacén que le tocaron desde la última pasada, y los directos que se quedaron sin avisar porque Pedidos
    no contestó cuando nacieron. Devuelve a cuántos les avisó."""
    return sum(avisar_pedido_nuevo(db, envio_id) for envio_id in _ids(db, *_sin_avisar()))


def avisar_que_se_cancelo(db, envio, plazo: str | None = None) -> None:
    """Que ya no lo lleve, en la transacción que lo cancela: se le venció ese plazo o, sin plazo, lo canceló un admin. Si no se
    le había avisado que lo tenía (o lo lleva un repartidor), no hay nada que decirle."""
    if envio.productor_usuario_id:
        registrar_evento(db, "entrega_cancelada", {**datos_del_aviso(envio), "plazo": plazo})


# ---------------------------------------------------------------- los plazos

def _vence_en_camino(ahora: datetime):
    return (models.Envio.origen == models.ORIGEN_DIRECTO, models.Envio.estado == EN_CAMINO,
            models.Envio.entregar_antes_de <= ahora, models.Envio.prorroga_en.is_(None))


def dar_prorroga(db) -> int:
    """A los que ya van en camino cuando se les cumplen las 48 h, PRORROGA más: se le avisa al agricultor y al comprador hasta
    qué hora. Cuenta desde ahora y no desde que venció: si este trabajo estuvo parado, no se le da una hora que ya pasó.
    Devuelve a cuántos se la dio."""
    ahora = datetime.utcnow()
    condiciones, cuantos = _vence_en_camino(ahora), 0
    for envio_id in _ids(db, *condiciones):
        envio = _tomar(db, envio_id, *condiciones)
        if envio is None:
            continue
        envio.prorroga_en, envio.entregar_antes_de = ahora, ahora + PRORROGA
        envio.aviso_entregar_en = ahora  # este aviso ya le dice hasta cuándo tiene
        if envio.productor_usuario_id:
            registrar_evento(db, "entrega_prorrogada", datos_del_aviso(envio))
        registrar_evento(db, "entrega_demorada", {"pedido_id": str(envio.pedido_id),
                                                  "entregar_antes_de": envio.entregar_antes_de.isoformat()})
        db.commit()
        cuantos += 1
    return cuantos


def _vencidos(ahora: datetime):
    tuvo_su_tiempo = or_(models.Envio.estado == CONFIRMADO,
                         and_(models.Envio.estado == EN_CAMINO, models.Envio.prorroga_en.isnot(None)))
    return (models.Envio.origen == models.ORIGEN_DIRECTO,
            or_(and_(models.Envio.estado == POR_CONFIRMAR, models.Envio.confirmar_antes_de <= ahora),
                and_(tuvo_su_tiempo, models.Envio.entregar_antes_de <= ahora)))


def vencer_plazos(db) -> int:
    """Los que pasaron 12 h sin que dijera qué día, o 48 h sin entregarse (si ya iba en camino, también su prórroga): el envío
    se cancela y se le avisa. Bloquea la misma fila que la entrega: o se entregó o venció, nunca las dos cosas. Devuelve
    cuántos vencieron."""
    condiciones, cuantos = _vencidos(datetime.utcnow()), 0
    for envio_id in _ids(db, *condiciones):
        envio = _tomar(db, envio_id, *condiciones)
        if envio is None:
            continue
        plazo = CONFIRMACION if envio.estado == POR_CONFIRMAR else ENTREGA
        envio.estado, envio.plazo_vencido = "cancelado", plazo
        avisar_que_se_cancelo(db, envio, plazo)
        db.commit()
        cuantos += 1
    return cuantos


def avisar_por_vencer(db) -> int:
    """Un aviso al agricultor AVISAR_ANTES de que venza cada plazo, una sola vez. Devuelve cuántos dejó."""
    ahora, cuantos = datetime.utcnow(), 0
    for plazo, estados, vence, avisado in (
            (CONFIRMACION, (POR_CONFIRMAR,), models.Envio.confirmar_antes_de, models.Envio.aviso_confirmar_en),
            (ENTREGA, (CONFIRMADO, EN_CAMINO), models.Envio.entregar_antes_de, models.Envio.aviso_entregar_en)):
        envios = (db.query(models.Envio)
                  .filter(models.Envio.origen == models.ORIGEN_DIRECTO, models.Envio.estado.in_(estados),
                          models.Envio.productor_usuario_id.isnot(None), avisado.is_(None),
                          vence > ahora, vence <= ahora + AVISAR_ANTES)
                  .order_by(vence).with_for_update(skip_locked=True).limit(LOTE).all())
        for envio in envios:
            setattr(envio, avisado.key, ahora)
            registrar_evento(db, "entrega_por_vencer", {**datos_del_aviso(envio), "plazo": plazo, "estado": envio.estado,
                                                        "vence_en": getattr(envio, vence.key).isoformat()})
        db.commit()
        cuantos += len(envios)
    return cuantos


def _por_devolver():
    return (models.Envio.plazo_vencido.isnot(None), models.Envio.devuelto_en.is_(None),
            or_(models.Envio.devolucion_intentada_en.is_(None),
                models.Envio.devolucion_intentada_en < datetime.utcnow() - ENTRE_DEVOLUCIONES))


def devolver_lo_vencido(db) -> int:
    """Le pide a Pagos que devuelva lo de cada envío que venció. Se anota el intento y se suelta la fila antes de llamar: las
    otras réplicas no lo repiten, y nada queda bloqueado mientras contesta. Si no sale, se reintenta (Pagos no devuelve dos
    veces). Devuelve cuántos quedaron en manos de Pagos."""
    cuantos = 0
    for envio_id in _ids(db, *_por_devolver()):
        envio = _tomar(db, envio_id, *_por_devolver())
        if envio is None:
            continue
        envio.devolucion_intentada_en = datetime.utcnow()
        pedido_id, plazo = envio.pedido_id, envio.plazo_vencido
        db.commit()
        try:
            tomada = _pedir_la_devolucion(pedido_id, plazo)
        except httpx.RequestError as error:
            logger.error("Pedido %s: Pagos no contestó la devolución por el plazo vencido (%s); se reintenta", pedido_id, error)
            break  # con los demás pasaría lo mismo
        if tomada:
            db.query(models.Envio).filter(models.Envio.id == envio_id).update({"devuelto_en": datetime.utcnow()})
            db.commit()
            cuantos += 1
    return cuantos


def _pedir_la_devolucion(pedido_id, plazo: str) -> bool:
    with httpx.Client() as client:
        resp = client.post(f"{PAGOS_URL}/pagos/interno/{pedido_id}/devolver-por-plazo", json={"plazo": plazo},
                           headers={"X-Servicio-Secreto": TRANSPORTE_A_PAGOS_SECRETO}, timeout=ESPERA_A_PAGOS)
    if resp.status_code in (200, 202):  # 202: quedó a medias, y la termina Pagos
        return True
    logger.error("Pedido %s: Pagos no devolvió lo del plazo vencido (%s, %s); se reintenta", pedido_id, resp.status_code,
                 resp.text[:200])
    return False


# Primero los que no dependen de otro servicio: que uno no conteste no atrasa los plazos ni sus avisos.
PASOS = (dar_prorroga, vencer_plazos, avisar_por_vencer, devolver_lo_vencido, avisar_pedidos_nuevos)
