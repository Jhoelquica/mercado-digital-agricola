"""Recojo de cosechas en la chacra: el tramo chacra -> almacén (decisión del usuario, 2026-10-03).

Al publicar su cosecha el agricultor elige cómo llega al almacén: la lleva él (dice cuándo) o pide un recojo. El recojo
se cotiza con la misma tarifa que un envío (Pedidos, GET /pedidos/costo-recojo), se le propone a un repartidor con
capacidad para ese peso (como un envío) y recorre:

    pendiente_asignacion -> propuesto -> asignado -> recogido -> en_almacen -> completado

Cada recojo es de un envío al almacén (2026-12-28): un producto manda uno al publicarse y otro con cada «Mandar al
almacén». Qué envío viaja y cuánto es lo dice Productos, con el token del propio agricultor.

Se completa recién cuando el admin pesa ese envío en el almacén (evento llegada_almacen de Productos, con su id): ahí se
le liquida al repartidor y el agricultor queda debiendo el recojo, que Pagos le descuenta de sus siguientes ventas. Si la
cosecha llega sin que nadie la haya recogido (el agricultor la trajo igual), el recojo se anula sin cobrar nada.

«Bajar lo que mando al almacén» (2026-12-21): mientras la cosecha la tenga él, el agricultor puede mandar menos, o nada.
Si el envío ya tiene recojo, la orden llega aquí, porque solo Transporte sabe si ya la recogieron: se recalcula el recojo
y se publica envio_almacen_bajado con la cantidad NUEVA (no la diferencia, así un repetido no baja dos veces), que
Productos sigue. Si no tiene recojo, el envío lo baja Productos solo y publica el mismo evento, por si justo alguien pidió
el recojo con la cantidad de antes. Los dos lados solo bajan, nunca suben: los eventos se pueden cruzar sin deshacer nada.

Bajar y recibirlo en el almacén se pueden cruzar, y la merma se sella en la cadena contra lo declarado. Por eso Productos,
antes de sellar una llegada, pregunta aquí cuánto manda ahora el agricultor, y desde esa respuesta ya no se baja (pesar). Si
aun así se aceptara una bajada de un envío que Productos ya recibió, se deshace al llegar su aviso, que trae lo declarado, y
el agricultor se entera (_deshacer_bajada_tardia): la única vez que un recojo vuelve a subir.

Transporte contratado (H8 de la validación con usuarios del 2026-10-13: 1600 kg de papa y solo una moto registrada): si
ningún vehículo registrado carga el peso, se avisa a los admins y el agricultor lo sabe desde la cotización. El admin
contrata un camión y lo asigna (conductor, celular, placa, capacidad en kg y sacos, día y hora, flete acordado): el
recojo pasa a "asignado" sin repartidor, el agricultor recibe quién va y cuánto cuesta, el admin marca "recogido" y al
pesarse se completa. El flete se le descuenta al agricultor como cualquier recojo; al conductor se le paga por fuera.
"""
import logging
import math
import os
import sys
from datetime import datetime, timedelta

import httpx
from fastapi import HTTPException
from sqlalchemy import and_, case, func, or_

import models
from eventos import registrar_evento
from logica_repartidores import PLAZO_RESPUESTA_MINUTOS, SIN_RESPUESTA, tiene_otro_trabajo, _repartidor_existe

PRODUCTOS_URL = os.getenv("PRODUCTOS_URL", "http://localhost:8002")
PEDIDOS_URL = os.getenv("PEDIDOS_URL", "http://localhost:8003")
PAGOS_URL = os.getenv("PAGOS_URL", "http://localhost:8007")
TRANSPORTE_A_PAGOS_SECRETO = os.getenv("TRANSPORTE_A_PAGOS_SECRETO") or sys.exit("Falta la variable de entorno TRANSPORTE_A_PAGOS_SECRETO: el servicio no arranca sin ella.")

# Los que todavía están en curso: un envío no puede tener dos a la vez.
ESTADOS_EN_CURSO = ("pendiente_asignacion", "propuesto", "asignado", "recogido", "en_almacen", "en_camino")
# Hasta acá el agricultor puede anularlo, o mandar menos (todavía nadie cargó su cosecha).
ESTADOS_CANCELABLES = ("pendiente_asignacion", "propuesto", "asignado", "en_camino")

ENVIO_BAJADO = "envio_almacen_bajado"  # el evento con la cantidad nueva: lo publican Transporte y Productos
# Lo que tarda, con holgura, en sellarse una llegada y en volver aquí su aviso. Si al final no se confirmó, pasado esto el
# agricultor puede bajar otra vez lo que manda.
PLAZO_PESAJE = timedelta(minutes=2)
LO_ANULO = "Lo anuló el agricultor."
YA_NO_LO_MANDA = "El agricultor ya no manda esta cosecha al almacén."

logger = logging.getLogger("transporte.recojos")


def pedir_envio_en_camino(producto_id, token: str) -> dict:
    """Lo que el agricultor mandó al almacén y todavía no llegó: qué envío es, cuánto es y cómo se pasa a kg. Lo contesta
    Productos, que con su token comprueba que la cosecha sea suya (403) y que haya algo en camino (409)."""
    no_responde = HTTPException(status_code=503, detail="El catálogo no responde. Intenta de nuevo en unos momentos.")
    try:
        with httpx.Client() as client:
            resp = client.get(f"{PRODUCTOS_URL}/productos/{producto_id}/envio-en-camino",
                              headers={"Authorization": f"Bearer {token}"}, timeout=5)
    except httpx.RequestError:
        raise no_responde
    if resp.status_code in (403, 404, 409):
        raise HTTPException(status_code=resp.status_code, detail=resp.json().get("detail"))
    if resp.status_code != 200:
        raise no_responde
    return resp.json()


def _lo_menos_que_llevo(db, envio_almacen_id) -> int | None:
    """Un envío nunca vuelve a subir: vale lo menos que haya llevado un recojo suyo, también uno anulado. None: no tuvo."""
    return db.query(func.min(models.Recojo.cantidad)).filter(models.Recojo.envio_almacen_id == envio_almacen_id).scalar()


def lo_que_manda(db, producto_id, token: str) -> dict:
    """pedir_envio_en_camino contando lo que ya se bajó aquí, que Productos sabe unos segundos después (por el evento)."""
    envio = pedir_envio_en_camino(producto_id, token)
    menor = _lo_menos_que_llevo(db, envio["envio_almacen_id"]) if envio["envio_almacen_id"] else None
    if menor == 0:
        raise HTTPException(status_code=409, detail="No tienes nada de esta cosecha en camino al almacén.")
    return envio if menor is None else {**envio, "cantidad": min(menor, envio["cantidad"])}


def en_curso_de(db, envio: dict):
    """El recojo en curso de ese envío (ver pedir_envio_en_camino), si lo hay. Los de antes no guardan su envío: valen por
    el producto."""
    return _en_curso(db, envio["producto_id"], envio["envio_almacen_id"]).first()


def pesar(db, envio_almacen_id) -> int | None:
    """El almacén va a recibir ese envío: cuánto manda ahora el agricultor (None: no tiene recojo, así que aquí no se pudo
    bajar). Desde aquí ya no puede bajarlo. Tomar la fila espera a quien lo esté bajando, y la cantidad se lee después."""
    db.query(models.Recojo).filter(models.Recojo.envio_almacen_id == envio_almacen_id,
                                   models.Recojo.estado.in_(ESTADOS_EN_CURSO)).update(
        {models.Recojo.pesaje_desde: datetime.utcnow()}, synchronize_session=False)
    manda = _lo_menos_que_llevo(db, envio_almacen_id)
    db.commit()
    return manda


def lo_estan_pesando(recojo: models.Recojo) -> bool:
    return recojo.pesaje_desde is not None and recojo.pesaje_desde > datetime.utcnow() - PLAZO_PESAJE


def _en_curso(db, producto_id, envio_almacen_id):
    de_antes = and_(models.Recojo.producto_id == producto_id, models.Recojo.envio_almacen_id.is_(None))
    suyo = or_(models.Recojo.envio_almacen_id == envio_almacen_id, de_antes) if envio_almacen_id else de_antes
    return db.query(models.Recojo).filter(models.Recojo.estado.in_(ESTADOS_EN_CURSO), suyo)


def peso_kg_de(envio: dict):
    """Lo que pesa lo que manda: su cantidad, en la unidad del producto, pasada a kg (None si esa unidad no tiene
    equivalencia)."""
    cantidad = float(envio.get("cantidad") or 0)
    if (envio.get("unidad_medida") or "kg") == "kg":
        return cantidad
    equivalencia = envio.get("equivalencia_kg")
    return cantidad * float(equivalencia) if equivalencia else None


def cotizar(latitud: float, longitud: float, peso_kg: float) -> dict:
    """Costo del recojo según Pedidos (misma tarifa que un envío de ese peso a esa distancia)."""
    try:
        with httpx.Client() as client:
            resp = client.get(f"{PEDIDOS_URL}/pedidos/costo-recojo",
                              params={"latitud": latitud, "longitud": longitud, "peso_kg": peso_kg}, timeout=5)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="No se pudo calcular el costo del recojo. Intenta de nuevo en unos momentos.")
    if resp.status_code == 422:
        detalle = resp.json().get("detail")
        raise HTTPException(status_code=422, detail=detalle if isinstance(detalle, str) else "Revisa la ubicación de tu chacra.")
    if resp.status_code != 200:
        raise HTTPException(status_code=503, detail="No se pudo calcular el costo del recojo. Intenta de nuevo en unos momentos.")
    return resp.json()


def proponer_recojo(db, recojo_id, excluir_id=None) -> None:
    """Se lo propone al repartidor disponible de menor capacidad que cargue el peso (mismo criterio que un envío), sin
    volver a ofrecérselo a quien ya lo rechazó. Si no hay nadie, queda "pendiente_asignacion" y el job lo reintenta.
    Su fila se toma y se vuelve a comprobar aquí: el job corre en 3 réplicas (dos podían dárselo a dos repartidores, y el
    primero quedaba "ocupado" sin nada que hacer) y el agricultor pudo anularlo mientras tanto."""
    recojo = (db.query(models.Recojo)
              .filter(models.Recojo.id == recojo_id, models.Recojo.estado == "pendiente_asignacion")
              .with_for_update().populate_existing().first())
    if recojo is None:
        db.rollback()
        return
    rechazaron = db.query(models.RecojoRechazo.repartidor_id).filter(
        models.RecojoRechazo.recojo_id == recojo.id,
        or_(models.RecojoRechazo.motivo.is_(None), models.RecojoRechazo.motivo != SIN_RESPUESTA))
    no_respondieron = db.query(models.RecojoRechazo.repartidor_id).filter(
        models.RecojoRechazo.recojo_id == recojo.id, models.RecojoRechazo.motivo == SIN_RESPUESTA)
    candidatos = (
        db.query(models.Repartidor)
        .filter(models.Repartidor.estado_disponibilidad == "disponible", ~models.Repartidor.id.in_(rechazaron))
    )
    if excluir_id:
        candidatos = candidatos.filter(models.Repartidor.id != excluir_id)
    if recojo.peso_kg is not None:
        candidatos = candidatos.filter(models.Repartidor.capacidad_maxima_kg >= recojo.peso_kg)
    # Quien no respondió a tiempo va al final de la fila; después, el vehículo más chico que alcance.
    elegido = (candidatos
               .order_by(case((models.Repartidor.id.in_(no_respondieron), 1), else_=0), models.Repartidor.capacidad_maxima_kg.asc())
               .with_for_update(skip_locked=True).populate_existing().first())
    if elegido:
        recojo.estado = "propuesto"
        recojo.repartidor_id = elegido.id
        recojo.fecha_propuesto = datetime.utcnow()
        elegido.estado_disponibilidad = "ocupado"
    db.commit()


def pasar_recojos_sin_respuesta(db, ahora=None) -> int:
    """Los recojos propuestos que el repartidor no respondió a tiempo pasan al siguiente (mismo criterio que los envíos,
    ver logica_repartidores.pasar_propuestas_sin_respuesta): de a uno, bloqueado y vuelto a comprobar recién al tocarlo.
    Devuelve cuántos pasó."""
    ahora = ahora or datetime.utcnow()
    limite = ahora - timedelta(minutes=PLAZO_RESPUESTA_MINUTOS)
    sin_respuesta = (models.Recojo.estado == "propuesto", models.Recojo.fecha_propuesto < limite)
    ids = [fila.id for fila in db.query(models.Recojo.id).filter(*sin_respuesta).all()]
    db.rollback()
    pasados = 0
    for recojo_id in ids:
        recojo = (db.query(models.Recojo).filter(models.Recojo.id == recojo_id, *sin_respuesta)
                  .with_for_update(skip_locked=True).populate_existing().first())
        if recojo is None:
            db.rollback()
            continue
        # Un repartidor que ya no existe no frena la fila (ver logica_repartidores.pasar_propuestas_sin_respuesta).
        repartidor_id = recojo.repartidor_id if _repartidor_existe(db, recojo.repartidor_id) else None
        if repartidor_id and not db.query(models.RecojoRechazo).filter(
                models.RecojoRechazo.recojo_id == recojo.id, models.RecojoRechazo.repartidor_id == repartidor_id,
                models.RecojoRechazo.motivo == SIN_RESPUESTA).first():
            db.add(models.RecojoRechazo(recojo_id=recojo.id, repartidor_id=repartidor_id, motivo=SIN_RESPUESTA))
        if repartidor_id and not tiene_otro_trabajo(db, repartidor_id, salvo_recojo=recojo.id):
            liberar_repartidor(db, repartidor_id)
        dejar_sin_repartidor(recojo)
        db.flush()
        proponer_recojo(db, recojo_id)
        pasados += 1
    return pasados


def dejar_sin_repartidor(recojo) -> None:
    recojo.estado, recojo.repartidor_id = "pendiente_asignacion", None


def asignar_recojos_pendientes(db) -> None:
    """Red de seguridad del job periódico: vuelve a buscar repartidor para los recojos que se quedaron sin uno."""
    ids = [fila.id for fila in db.query(models.Recojo.id).filter(models.Recojo.estado == "pendiente_asignacion")
           .order_by(models.Recojo.fecha_creacion).all()]
    db.rollback()
    for recojo_id in ids:
        proponer_recojo(db, recojo_id)


def hay_vehiculo_para(db, peso_kg) -> bool:
    """¿Algún repartidor registrado (conectado o no) carga ese peso? Si ninguno, hace falta que el admin contrate un
    transporte. Sin peso conocido no se puede saber: se asume que sí (como en la propuesta, sin filtro de capacidad)."""
    if peso_kg is None:
        return True
    return db.query(models.Repartidor.id).filter(models.Repartidor.capacidad_maxima_kg >= peso_kg).first() is not None


def sacos_de(envio: dict, peso_kg):
    """Cuántos sacos son, si la cosecha se vende por saco (los kg por saco cambian con el alimento: salen de su unidad
    "saco"). None si no se vende por saco o no se sabe."""
    saco = next((a for a in envio.get("unidades_alternativas") or [] if a.get("unidad") == "saco"), None)
    if not saco or not peso_kg:
        return None
    factor = float(saco.get("factor_a_base") or 0)
    if (envio.get("unidad_medida") or "kg") != "kg":
        factor *= float(envio.get("equivalencia_kg") or 0)
    return math.ceil(peso_kg / factor) if factor > 0 else None


def es_contratado(recojo: models.Recojo) -> bool:
    return bool(recojo.transportista_nombre)


def avisar_a_los_admins(db, evento: dict) -> None:
    """Un aviso para todos los admins (Notificaciones lo guarda con rol_destino="admin" y lo manda a sus celulares). Va
    a la bandeja de salida, en la transacción de `db`: sale con el commit del paso que lo dispara."""
    registrar_evento(db, evento["evento"], evento)


def avisar_al_repartidor(db, recojo: models.Recojo, evento: str, **datos) -> None:
    """Lo que cambió de un recojo que tiene un repartidor (aceptado o por responder). Va a la bandeja de salida: sale con
    el commit de la transacción de `db`."""
    repartidor = (db.query(models.Repartidor).filter(models.Repartidor.id == recojo.repartidor_id).first()
                  if recojo.repartidor_id else None)
    if repartidor is None:
        return
    registrar_evento(db, evento, {"recojo_id": str(recojo.id), "producto_id": str(recojo.producto_id),
                                  "usuario_id": str(repartidor.usuario_id), "producto_nombre": recojo.producto_nombre, **datos})


def anular(db, recojo: models.Recojo, motivo: str):
    """Anula un recojo que todavía nadie cargó, con su fila ya bloqueada: deja libre al repartidor y le avisa que ya no
    vaya o, si el transporte es contratado, avisa a los admins (H8: ese conductor no tiene la app, se lo tienen que decir
    ellos). Sin commit. Devuelve el repartidor que quedó libre, si había uno."""
    liberado = recojo.repartidor_id if recojo.estado in ("propuesto", "asignado") else None
    if liberado:
        liberar_repartidor(db, liberado)
        avisar_al_repartidor(db, recojo, "recojo_anulado", motivo=motivo)
    if es_contratado(recojo) and recojo.estado == "asignado":
        avisar_a_los_admins(db, {
            "evento": "recojo_anulado_contratado", "recojo_id": str(recojo.id), "producto_id": str(recojo.producto_id),
            "producto_nombre": recojo.producto_nombre, "transportista_nombre": recojo.transportista_nombre,
            "transportista_telefono": recojo.transportista_telefono,
        })
    recojo.estado = "cancelado"
    recojo.motivo_cancelacion = motivo
    return liberado


def ya_estaba_bajado(recojo: models.Recojo, cantidad: int) -> bool:
    """Si ya lleva esa cantidad (0: ya se anuló por eso): la orden es repetida y no hay nada que cambiar."""
    en_eso = recojo.estado in ESTADOS_EN_CURSO or (cantidad == 0 and recojo.estado == "cancelado")
    return en_eso and recojo.cantidad == cantidad


def recalcular(recojo: models.Recojo, envio: dict, cantidad: int) -> dict:
    """Los campos del recojo que cambian al llevar `cantidad`: cuánto pesa, cuántos sacos son y cuánto cuesta. El flete de
    un transporte contratado no se toca: lo acuerda el admin. Espera a Pedidos: se llama sin filas tomadas."""
    peso = peso_kg_de({**envio, "cantidad": cantidad})
    if recojo.modalidad != "repartidor" or not peso:
        return {}
    campos = {"peso_kg": peso, "sacos": sacos_de(envio, peso)}
    if not es_contratado(recojo):
        cotizacion = cotizar(recojo.latitud, recojo.longitud, peso)
        campos.update(costo=cotizacion["total"], distancia_km=cotizacion["distancia_km"])
    return campos


def bajar(db, recojo: models.Recojo, cantidad: int, envio: dict, campos: dict):
    """El recojo pasa a llevar `cantidad`, menos que antes (campos: ver recalcular), con su fila ya bloqueada y sin commit.
    Con 0 se anula. Avisa a quien iba a recogerla: el repartidor o, si es contratado, los admins, para que acuerden el flete
    de nuevo. Devuelve el repartidor que quedó libre, si lo hubo."""
    antes = recojo.cantidad if recojo.cantidad is not None else envio["cantidad"]
    recojo.cantidad = cantidad
    if cantidad == 0:
        return anular(db, recojo, YA_NO_LO_MANDA)
    contratado = es_contratado(recojo)
    for campo, valor in campos.items():
        if not (contratado and campo == "costo"):  # se pudo contratar mientras se cotizaba: vale el flete acordado
            setattr(recojo, campo, valor)
    carga = {"cantidad_antes": antes, "cantidad": cantidad, "unidad_medida": recojo.unidad_medida or envio["unidad_medida"],
             "peso_kg": recojo.peso_kg, "sacos": recojo.sacos}
    if contratado:
        avisar_a_los_admins(db, {
            "evento": "recojo_bajado_contratado", "recojo_id": str(recojo.id), "producto_id": str(recojo.producto_id),
            "producto_nombre": recojo.producto_nombre, "transportista_nombre": recojo.transportista_nombre,
            "transportista_telefono": recojo.transportista_telefono, "flete": float(recojo.costo), **carga,
        })
    else:
        avisar_al_repartidor(db, recojo, "recojo_bajado", **carga)
    return None


def publicar_que_bajo(db, recojo: models.Recojo) -> None:
    """Productos baja el envío a la cantidad que lleva ahora su recojo."""
    registrar_evento(db, ENVIO_BAJADO, {
        "envio_almacen_id": str(recojo.envio_almacen_id), "producto_id": str(recojo.producto_id),
        "cantidad": recojo.cantidad, "bajado_en": datetime.utcnow().isoformat()})


def seguir_envio_bajado(db, envio: dict) -> None:
    """Productos bajó solo ese envío, que al mirarlo no tenía recojo. Si entretanto se pidió uno con la cantidad de antes, se
    baja también (envio: lo que viaja ahora, como en pedir_envio_en_camino). Lo normal es que no haya nada que hacer."""
    cantidad = envio["cantidad"]
    en_curso = _en_curso(db, envio["producto_id"], envio["envio_almacen_id"])
    recojo = en_curso.first()
    if recojo is None:
        return
    db.expunge(recojo)
    db.rollback()  # recalcular espera a Pedidos: sin transacción abierta
    recojo_id, campos = recojo.id, recalcular(recojo, envio, cantidad)
    recojo = en_curso.filter(models.Recojo.id == recojo_id).with_for_update().populate_existing().first()
    if recojo is None or (recojo.cantidad or 0) <= cantidad:
        db.rollback()
        return
    if recojo.estado not in ESTADOS_CANCELABLES:
        db.rollback()
        logger.warning("El envío al almacén %s bajó a %s y su recojo %s ya va en camino con más: lo muestra la conciliación",
                       envio["envio_almacen_id"], cantidad, recojo_id)
        return
    bajar(db, recojo, cantidad, envio, campos)
    db.commit()


def liberar_repartidor(db, repartidor_id) -> None:
    repartidor = db.query(models.Repartidor).filter(models.Repartidor.id == repartidor_id).first() if repartidor_id else None
    if repartidor and repartidor.estado_disponibilidad == "ocupado":
        repartidor.estado_disponibilidad = "disponible"


def avisar_al_agricultor(db, recojo: models.Recojo) -> None:
    """Le cuenta al agricultor cómo va su recojo (Notificaciones arma el texto). Va a la bandeja de salida, en la
    transacción de `db`: se llama ANTES del commit del cambio de estado, y sale con él."""
    if not recojo.productor_usuario_id:
        return
    repartidor = (db.query(models.Repartidor).filter(models.Repartidor.id == recojo.repartidor_id).first()
                  if recojo.repartidor_id else None)
    registrar_evento(db, "recojo_actualizado", {
            "recojo_id": str(recojo.id),
            "producto_id": str(recojo.producto_id),
            "usuario_id": str(recojo.productor_usuario_id),
            "estado": recojo.estado,
            "modalidad": recojo.modalidad,
            "producto_nombre": recojo.producto_nombre,
            "repartidor_nombre": repartidor.nombre if repartidor else recojo.transportista_nombre,
            "costo": float(recojo.costo) if recojo.costo is not None else None,
            # H8: con transporte contratado, quién va, cómo llamarlo y cuándo (el aviso lo cuenta todo).
            "contratado": es_contratado(recojo),
            "transportista_telefono": recojo.transportista_telefono,
            "transportista_placa": recojo.transportista_placa,
            "fecha_programada": recojo.fecha_programada.isoformat() if recojo.fecha_programada else None,
        })


def liquidar(recojo: models.Recojo) -> None:
    """Le pide a Pagos que liquide el recojo al repartidor y lo anote como deuda del agricultor. Propaga cualquier falla:
    quien llama marca liquidacion_confirmada solo si salió bien (y el job lo reintenta)."""
    with httpx.Client() as client:
        resp = client.post(
            f"{PAGOS_URL}/pagos/interno/liquidar-recojo",
            # Transporte contratado: sin repartidor (se le paga por fuera); Pagos solo anota el descuento al agricultor.
            json={"recojo_id": str(recojo.id), "repartidor_id": str(recojo.repartidor_id) if recojo.repartidor_id else None,
                  "productor_id": str(recojo.productor_id),
                  "producto_id": str(recojo.producto_id), "costo": float(recojo.costo)},
            headers={"X-Servicio-Secreto": TRANSPORTE_A_PAGOS_SECRETO},
            timeout=5,
        )
    resp.raise_for_status()


def _liquidar_sin_romper(db, recojo) -> None:
    try:
        liquidar(recojo)
        recojo.liquidacion_confirmada = True
        db.commit()
    except Exception:
        db.rollback()
        logger.error("No se pudo liquidar el recojo %s (queda para el reintento)", recojo.id, exc_info=True)


def _deshacer_bajada_tardia(db, envio: dict) -> None:
    """Si aquí se aceptó bajar un envío que Productos ya había recibido, no vale: el recojo vuelve a llevar (y a costar) lo
    que quedó sellado, y el agricultor se entera. No debería pasar (ver pesar); es la red por si el aviso de la llegada tardó
    más que PLAZO_PESAJE. Uno que se había anulado por bajar a 0 vuelve a estar como estaba, para cerrarse como cualquiera."""
    sellada = envio.get("cantidad")  # los avisos de antes del 2026-12-31 no la traen
    if sellada is None or not envio.get("envio_almacen_id"):
        return
    bajado_tarde = db.query(models.Recojo).filter(
        models.Recojo.envio_almacen_id == envio["envio_almacen_id"], models.Recojo.cantidad < sellada,
        or_(models.Recojo.estado.in_(ESTADOS_EN_CURSO), and_(models.Recojo.estado == "cancelado", models.Recojo.cantidad == 0)))
    recojo = bajado_tarde.first()
    if recojo is None:
        return
    db.expunge(recojo)
    db.rollback()  # recalcular espera a Pedidos: sin transacción abierta
    campos = recalcular(recojo, envio, sellada)
    recojo = bajado_tarde.with_for_update().populate_existing().first()
    if recojo is None:
        return
    bajo_a, recojo.cantidad = recojo.cantidad, sellada
    for campo, valor in campos.items():
        setattr(recojo, campo, valor)
    if recojo.estado == "cancelado":
        recojo.motivo_cancelacion = None
        if recojo.modalidad == "productor":
            recojo.estado = "en_camino"
        elif recojo.fecha_aceptado:
            recojo.estado = "en_almacen"  # ya llegó; y a su repartidor lo liberó la anulación: puede estar en otro trabajo
        else:
            dejar_sin_repartidor(recojo)
    if recojo.productor_usuario_id:
        registrar_evento(db, "bajada_no_aplicada", {
            "recojo_id": str(recojo.id), "producto_id": str(recojo.producto_id), "usuario_id": str(recojo.productor_usuario_id),
            "producto_nombre": recojo.producto_nombre, "cantidad": bajo_a, "cantidad_declarada": sellada,
            "unidad_medida": recojo.unidad_medida})
    db.flush()


def cerrar_por_llegada(db, envio: dict) -> None:
    """Ese envío ya se pesó en el almacén (envio: como en pedir_envio_en_camino, con la cantidad que decía al sellarse su
    llegada). Con repartidor de por medio (lo cargó: asignado, recogido o en_almacen) su recojo se completa y se liquida; si
    nadie lo había recogido todavía (el agricultor lo trajo igual) se anula sin cobrar. Si lo llevaba el agricultor, se
    completa. Idempotente: un segundo aviso no encuentra nada en curso, y nunca cierra el recojo de otro envío del mismo
    producto."""
    producto_id, envio_almacen_id = envio["producto_id"], envio.get("envio_almacen_id")
    _deshacer_bajada_tardia(db, envio)
    recojo = _en_curso(db, producto_id, envio_almacen_id).with_for_update().first()
    if not recojo:
        logger.info("Producto %s: el envío al almacén %s no tiene un recojo en curso; su llegada (repetida, o sin recojo) "
                    "se ignora", producto_id, envio_almacen_id)
        return
    ahora = datetime.utcnow()
    if recojo.modalidad == "repartidor" and recojo.estado in ("asignado", "recogido", "en_almacen"):
        if recojo.estado != "en_almacen":
            liberar_repartidor(db, recojo.repartidor_id)
        recojo.estado = "completado"
        recojo.fecha_completado = ahora
        avisar_al_agricultor(db, recojo)
        db.commit()
        _liquidar_sin_romper(db, recojo)
        return
    if recojo.modalidad == "repartidor":
        anular(db, recojo, "La cosecha llegó al almacén antes de que la recogieran.")
    else:
        recojo.estado = "completado"
    recojo.fecha_completado = ahora
    avisar_al_agricultor(db, recojo)
    db.commit()


def reintentar_liquidaciones(db) -> None:
    for recojo in (db.query(models.Recojo)
                   .filter(models.Recojo.estado == "completado", models.Recojo.modalidad == "repartidor",
                           models.Recojo.liquidacion_confirmada.is_(False))
                   .all()):
        _liquidar_sin_romper(db, recojo)


def _responder_antes_de(recojo):
    if recojo.estado != "propuesto" or not recojo.fecha_propuesto:
        return None
    return recojo.fecha_propuesto + timedelta(minutes=PLAZO_RESPUESTA_MINUTOS)


def recojo_para_mostrar(db, recojo: models.Recojo) -> dict:
    repartidor = (db.query(models.Repartidor).filter(models.Repartidor.id == recojo.repartidor_id).first()
                  if recojo.repartidor_id else None)
    return {
        "id": str(recojo.id),
        "producto_id": str(recojo.producto_id),
        "producto_nombre": recojo.producto_nombre,
        "envio_almacen_id": str(recojo.envio_almacen_id) if recojo.envio_almacen_id else None,
        "cantidad": recojo.cantidad,
        "unidad_medida": recojo.unidad_medida,
        "productor_id": str(recojo.productor_id),
        "modalidad": recojo.modalidad,
        "estado": recojo.estado,
        "latitud": recojo.latitud,
        "longitud": recojo.longitud,
        "referencia": recojo.referencia,
        "telefono": recojo.telefono,
        "fecha_estimada": recojo.fecha_estimada,
        "peso_kg": recojo.peso_kg,
        "distancia_km": recojo.distancia_km,
        "costo": float(recojo.costo) if recojo.costo is not None else None,
        "repartidor": {"id": str(repartidor.id), "nombre": repartidor.nombre, "tipo_vehiculo": repartidor.tipo_vehiculo} if repartidor else None,
        "motivo_cancelacion": recojo.motivo_cancelacion,
        "responder_antes_de": _responder_antes_de(recojo),
        "fecha_creacion": recojo.fecha_creacion,
        "fecha_aceptado": recojo.fecha_aceptado,  # cuándo lo aceptó el repartidor o se acordó el camión contratado
        "fecha_recogido": recojo.fecha_recogido,
        "fecha_en_almacen": recojo.fecha_en_almacen,
        "fecha_completado": recojo.fecha_completado,
        # H8
        "sacos": recojo.sacos,
        "transporte_contratado": {
            "nombre": recojo.transportista_nombre, "telefono": recojo.transportista_telefono,
            "placa": recojo.transportista_placa, "capacidad_kg": recojo.transportista_capacidad_kg,
            "capacidad_sacos": recojo.transportista_capacidad_sacos, "fecha_programada": recojo.fecha_programada,
        } if es_contratado(recojo) else None,
        "sin_vehiculo_registrado": (recojo.modalidad == "repartidor" and recojo.estado == "pendiente_asignacion"
                                    and not hay_vehiculo_para(db, recojo.peso_kg)),
    }
