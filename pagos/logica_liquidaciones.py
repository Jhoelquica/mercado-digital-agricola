"""Lógica de liquidaciones — separada de main.py por la misma razón que logica_repartidores.py
en Transporte: tanto el endpoint que confirma un pago (main.procesar_pago) como el job de
reintento en segundo plano (reintento_liquidaciones.py) necesitan la misma función
crear_liquidaciones. Si viviera en main.py, reintento_liquidaciones.py tendría que importarla
DESDE main.py — un import circular, porque main.py también importa el lanzador del hilo desde
reintento_liquidaciones.py.
"""
import os
import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

import httpx
from sqlalchemy import and_, exists, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

import models

logger = logging.getLogger("pagos.logica_liquidaciones")

PRODUCTOS_URL = os.getenv("PRODUCTOS_URL", "http://localhost:8002")
# 10% para la plataforma, 90% neto para el beneficiario — ver Liquidacion en models.py. Mismo
# porcentaje para cualquier tipo de beneficiario (productor o repartidor).
COMISION_PLATAFORMA_PORCENTAJE = Decimal("0.10")
CONCEPTO_ENVIO = "envio"  # el envío que cobra el agricultor cuando entrega él mismo (ver Liquidacion.concepto)


def es_la_venta_del_agricultor():
    """La condición SQL de la liquidación de una venta: la del agricultor sin concepto (con "envio" es lo que cobra por
    llevarla él mismo)."""
    return and_(models.Liquidacion.beneficiario_tipo == "productor", models.Liquidacion.concepto.is_(None))


def calcular_comision_y_neto(monto_bruto: Decimal):
    """Redondea monto_bruto a 2 decimales y calcula (comision_plataforma, monto_neto) sobre él —
    usado tanto por crear_liquidaciones (productor) como por crear_liquidacion_repartidor, para
    no repetir el redondeo con ROUND_HALF_UP en dos lugares."""
    monto_bruto = monto_bruto.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    comision = (monto_bruto * COMISION_PLATAFORMA_PORCENTAJE).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    monto_neto = monto_bruto - comision
    return monto_bruto, comision, monto_neto


def crear_liquidaciones(db: Session, pago: models.Pago):
    """Una Liquidacion por cada productor distinto involucrado en el pedido de este pago — se
    calcula acá porque ningún otro servicio tiene a la vez "cuánto" (precio_unitario/cantidad,
    que vive en Pedidos y viajó hasta acá en pago.items) y "de quién" (productor_id, que solo
    conoce Productos).

    La llaman dos lugares: main.procesar_pago (justo después de confirmar el pago, en su propio
    try/except) y reintento_liquidaciones.reintentar_liquidaciones_pendientes (el job de fondo
    que reintenta los que fallaron la primera vez). En ambos casos se llama DESPUÉS de que
    pago.estado ya quedó "aprobado" — no antes: el cargo en Culqi ya sucedió para cuando se llega
    acá, así que un fallo (ej. Productos no responde) NO debe impedir ni deshacer esa
    confirmación. Bloquearla dejaría al sistema mintiendo (dinero cobrado de verdad, pago marcado
    "pendiente"), que es peor que el problema que esto resuelve. Si esta función falla, el pago
    queda aprobado sin sus liquidaciones — un problema menor y recuperable (el job de fondo lo
    reintenta cada INTERVALO_SEGUNDOS, sin límite de reintentos: Productos eventualmente va a
    estar arriba de nuevo), no uno que amerite ocultar el cobro. No hace su propio commit: quien
    llama decide cuándo.

    Un pedido que entrega el propio agricultor no se liquida al pagarse sino al entregarse
    (_liquidar_venta_directa): se decide aquí, que es por donde pasan todos los que la llaman.
    """
    if pago.es_directo:
        _liquidar_venta_directa(db, pago)
        return
    items = json.loads(pago.items) if pago.items else []
    if not items:
        return

    # 1) Agrupa por producto_id único — evita pedirle a Productos el mismo producto dos veces
    # si por algún motivo aparece repetido en los items.
    subtotal_por_producto = {}
    for item in items:
        producto_id = item["producto_id"]
        monto_item = Decimal(str(item["precio_unitario"])) * item["cantidad"]
        subtotal_por_producto[producto_id] = subtotal_por_producto.get(producto_id, Decimal("0")) + monto_item

    # 2) Resuelve productor_id de cada producto y agrupa el subtotal por productor distinto.
    # Sin try/except acá a propósito: cualquier falla (RequestError, status != 2xx, respuesta sin
    # "productor_id") debe propagar tal cual hacia quien llama, que ya decide qué hacer con ella.
    subtotal_por_productor = {}
    with httpx.Client() as client:
        for producto_id, subtotal in subtotal_por_producto.items():
            resp = client.get(f"{PRODUCTOS_URL}/productos/{producto_id}", timeout=5)
            resp.raise_for_status()
            productor_id = resp.json()["productor_id"]
            subtotal_por_productor[productor_id] = subtotal_por_productor.get(productor_id, Decimal("0")) + subtotal

    ahora = datetime.utcnow()
    for productor_id, monto_bruto in subtotal_por_productor.items():
        monto_bruto, comision, monto_neto = calcular_comision_y_neto(monto_bruto)
        descuento = _cobrar_recojos_pendientes(db, productor_id, monto_neto)
        db.add(models.Liquidacion(
            pedido_id=pago.pedido_id,
            beneficiario_tipo="productor",
            beneficiario_id=productor_id,
            monto_bruto=monto_bruto,
            comision_plataforma=comision,
            monto_neto=monto_neto - descuento,
            descuento_recojo=descuento or None,
            estado="pendiente",
            fecha_creacion=ahora,
            fecha_limite=ahora + timedelta(hours=24),
        ))


def _liquidar_venta_directa(db: Session, pago: models.Pago) -> None:
    """Un pedido que entrega el propio agricultor («En ChakraShop, lo entrego yo»): la venta y el envío que pagó el
    comprador son los dos para él, cada uno con su comisión. Recién cuando lo entrega (decisión del usuario 2026-12-21):
    hasta entonces un plazo vencido le devuelve todo al comprador, así que antes de la entrega no hace nada, la llame
    quien la llame (el cobro, la conciliación, el admin o el reintento).

    Con la fila del pago bloqueada, la misma que cambia una devolución: un pedido se liquida o se devuelve, nunca las dos
    cosas, y si dos réplicas lo intentan a la vez, la segunda ya ve lo que hizo la primera. Lo que debe por recojos se
    descuenta de la venta, en el mismo commit; del envío no, porque se le dice que sale de lo que gane al vender."""
    pago = db.query(models.Pago).filter(models.Pago.id == pago.id).with_for_update().populate_existing().one()
    entregado = db.query(models.EntregaPedido.pedido_id).filter(models.EntregaPedido.pedido_id == pago.pedido_id).first()
    if entregado is None:
        return
    if pago.estado != "aprobado":
        logger.error("Pedido %s: el agricultor lo entregó con el pago en '%s': no se le liquida. Revisar a mano",
                     pago.pedido_id, pago.estado)
        return
    if db.query(models.Liquidacion.id).filter(models.Liquidacion.pedido_id == pago.pedido_id,
                                              es_la_venta_del_agricultor()).first():
        return
    venta = sum((Decimal(str(item["precio_unitario"])) * item["cantidad"] for item in json.loads(pago.items or "[]")),
                Decimal("0"))
    _anotar_al_agricultor(db, pago, pago.productor_id, venta)
    if pago.costo_envio:
        _anotar_al_agricultor(db, pago, pago.productor_id, pago.costo_envio, CONCEPTO_ENVIO)


def _anotar_al_agricultor(db: Session, pago: models.Pago, productor_id, monto, concepto=None) -> None:
    """Lo que gana por la venta (sin concepto), menos lo que debe por recojos, o por llevar el pedido (CONCEPTO_ENVIO)."""
    monto_bruto, comision, monto_neto = calcular_comision_y_neto(Decimal(str(monto)))
    descuento = Decimal("0") if concepto else _cobrar_recojos_pendientes(db, productor_id, monto_neto)
    ahora = datetime.utcnow()
    db.add(models.Liquidacion(
        pedido_id=pago.pedido_id, beneficiario_tipo="productor", beneficiario_id=productor_id,
        monto_bruto=monto_bruto, comision_plataforma=comision, monto_neto=monto_neto - descuento,
        descuento_recojo=descuento or None, concepto=concepto, estado="pendiente",
        fecha_creacion=ahora, fecha_limite=ahora + timedelta(hours=24),
    ))


def liquidar_envio_del_agricultor(db: Session, pago: models.Pago) -> None:
    """Un pedido del almacén que llevó el propio agricultor, porque ningún repartidor podía cargarlo: el envío que pagó el
    comprador es para él, con la misma comisión (la venta ya se le liquidó al pagarse). Bloquea la fila del pago, como
    _liquidar_venta_directa: si dos réplicas lo intentan a la vez, la segunda ya ve lo que hizo la primera."""
    pago = db.query(models.Pago).filter(models.Pago.id == pago.id).with_for_update().populate_existing().one()
    entrega = db.query(models.EntregaPedido).filter(models.EntregaPedido.pedido_id == pago.pedido_id).first()
    if entrega is None or entrega.productor_id is None or not pago.costo_envio:
        return
    if pago.estado != "aprobado":
        logger.error("Pedido %s: el agricultor lo entregó con el pago en '%s': no se le liquida el envío. Revisar a mano",
                     pago.pedido_id, pago.estado)
        return
    if db.query(models.Liquidacion.id).filter(models.Liquidacion.pedido_id == pago.pedido_id,
                                              models.Liquidacion.concepto == CONCEPTO_ENVIO).first():
        return
    _anotar_al_agricultor(db, pago, entrega.productor_id, pago.costo_envio, CONCEPTO_ENVIO)


def liquidar_al_entregar(db: Session, pedido_id) -> None:
    """Al llegar la entrega de un pedido (rabbitmq_consumer.py), lo que gana el agricultor que lo llevó él mismo: la venta y
    el envío de uno directo, o el envío de uno del almacén. Con un repartidor no hay nada que hacer aquí: la venta se
    liquidó al pagarse y su envío lo pide Transporte. Si falla, lo retoma el reintento."""
    pago = db.query(models.Pago).filter(models.Pago.pedido_id == pedido_id).first()
    if pago is not None:
        (crear_liquidaciones if pago.es_directo else liquidar_envio_del_agricultor)(db, pago)
        db.commit()


def _cobrar_recojos_pendientes(db: Session, productor_id, disponible: Decimal) -> Decimal:
    """Descuenta de esta venta lo que el productor debe por recojos de sus cosechas (los más antiguos primero), sin
    dejar la liquidación en negativo; lo que no alcanza se cobra de la siguiente. Bloquea las deudas (FOR UPDATE) para que
    dos ventas a la vez no cobren dos veces lo mismo. Mismo commit que la liquidación: si algo falla, no se cobra nada."""
    deudas = (
        db.query(models.DescuentoProductor)
        .filter(models.DescuentoProductor.productor_id == productor_id,
                models.DescuentoProductor.aplicado < models.DescuentoProductor.monto)
        .order_by(models.DescuentoProductor.fecha_creacion)
        .with_for_update()
        .all()
    )
    cobrado = Decimal("0")
    for deuda in deudas:
        if disponible <= 0:
            break
        falta = Decimal(str(deuda.monto)) - Decimal(str(deuda.aplicado))
        cobro = min(falta, disponible)
        deuda.aplicado = Decimal(str(deuda.aplicado)) + cobro
        disponible -= cobro
        cobrado += cobro
    return cobrado


def crear_liquidacion_recojo(db: Session, recojo_id, repartidor_id, productor_id, producto_id, costo) -> None:
    """El recojo de una cosecha ya pesada en el almacén: el repartidor cobra como en un envío (el costo menos la comisión
    de la plataforma) y el productor queda debiendo el costo, que se le descuenta de sus siguientes ventas. Idempotente
    por recojo_id (la clave única de la liquidación y la del descuento): un reintento no cobra dos veces.

    Sin repartidor (H8: transporte contratado por el admin, al que se le paga por fuera) solo se anota lo que debe el
    productor: el flete acordado."""
    monto_bruto, comision, monto_neto = calcular_comision_y_neto(Decimal(str(costo)))
    ahora = datetime.utcnow()
    if repartidor_id is None:
        db.add(models.DescuentoProductor(productor_id=productor_id, producto_id=producto_id, recojo_id=recojo_id, monto=monto_bruto))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
        return
    db.add(models.Liquidacion(
        pedido_id=recojo_id,
        beneficiario_tipo="repartidor",
        beneficiario_id=repartidor_id,
        monto_bruto=monto_bruto,
        comision_plataforma=comision,
        monto_neto=monto_neto,
        estado="pendiente",
        fecha_creacion=ahora,
        fecha_limite=ahora + timedelta(hours=24),
        concepto="recojo",
    ))
    db.add(models.DescuentoProductor(productor_id=productor_id, producto_id=producto_id, recojo_id=recojo_id, monto=monto_bruto))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()


def crear_liquidacion_repartidor(db: Session, pedido_id: str, repartidor_id: str, costo_envio) -> None:
    """Crea la Liquidacion del repartidor para un pedido ya entregado — la llama
    POST /pagos/interno/liquidar-repartidor (ver main.py), a su vez llamado por Transporte cuando
    un Envio pasa a "entregado" (y por su propio job de reintento si la primera llamada falló).

    A diferencia de crear_liquidaciones (productor), acá no hace falta ninguna llamada cruzada
    para calcular el monto: costo_envio ya viene resuelto — lo calculó Transporte contra la
    ubicación del almacén al crear el pedido originalmente (ver calcular_costo_envio en
    pedidos/main.py).

    Idempotente por construcción: la misma clave única (pedido_id, beneficiario_tipo,
    beneficiario_id, concepto) de Liquidacion que ya usa crear_liquidaciones es quien de verdad evita un
    duplicado si Transporte reintenta tras un fallo de red que sí había llegado a completarse acá
    — se traduce ese choque en un no-op silencioso, no en un error: un reintento
    exitoso-pero-tarde no es una falla del lado de Transporte, mismo criterio que
    crear_producto_desde_cosecha en Productos (409 tratado ahí; acá ni eso, éxito silencioso,
    porque quien llama no tiene por qué distinguir "ya estaba" de "se acaba de crear")."""
    monto_bruto, comision, monto_neto = calcular_comision_y_neto(Decimal(str(costo_envio)))
    ahora = datetime.utcnow()
    db.add(models.Liquidacion(
        pedido_id=pedido_id,
        beneficiario_tipo="repartidor",
        beneficiario_id=repartidor_id,
        monto_bruto=monto_bruto,
        comision_plataforma=comision,
        monto_neto=monto_neto,
        estado="pendiente",
        fecha_creacion=ahora,
        fecha_limite=ahora + timedelta(hours=24),
    ))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()


def pagos_sin_liquidaciones(db: Session):
    """Pago "aprobado" al que le falta liquidar la venta — la usan tanto el job
    de reintento (reintento_liquidaciones.py) como GET /pagos/sin-liquidaciones (main.py), para
    no duplicar el mismo query en dos lugares.

    Se mira la venta del agricultor y no cualquier liquidación: si la suya había fallado y el
    repartidor ya entregó, la del repartidor hacía creer que el pedido estaba liquidado. Un pedido que
    entrega el propio agricultor no falta mientras no lo entregue: se liquida recién ahí."""
    ya_liquidada = exists().where(models.Liquidacion.pedido_id == models.Pago.pedido_id, es_la_venta_del_agricultor())
    entregado = exists().where(models.EntregaPedido.pedido_id == models.Pago.pedido_id)
    del_almacen = or_(models.Pago.origen.is_(None), models.Pago.origen != models.ORIGEN_DIRECTO)
    return (
        db.query(models.Pago)
        .filter(models.Pago.estado == "aprobado", ~ya_liquidada, or_(del_almacen, entregado))
        .order_by(models.Pago.fecha_creacion.asc())
        .all()
    )


def envios_del_agricultor_sin_liquidar(db: Session):
    """Los pagos de pedidos del almacén que llevó el propio agricultor y todavía no tienen liquidado ese envío. (En los
    directos la venta y el envío se liquidan juntos: ver pagos_sin_liquidaciones.)"""
    ya_liquidado = exists().where(models.Liquidacion.pedido_id == models.Pago.pedido_id,
                                  models.Liquidacion.concepto == CONCEPTO_ENVIO)
    return (
        db.query(models.Pago)
        .join(models.EntregaPedido, models.EntregaPedido.pedido_id == models.Pago.pedido_id)
        .filter(models.EntregaPedido.productor_id.isnot(None), models.Pago.estado == "aprobado", models.Pago.costo_envio > 0,
                or_(models.Pago.origen.is_(None), models.Pago.origen != models.ORIGEN_DIRECTO), ~ya_liquidado)
        .order_by(models.Pago.fecha_creacion.asc())
        .all()
    )
