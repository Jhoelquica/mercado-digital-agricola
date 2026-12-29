"""
Los pedidos que entrega el propio agricultor («En ChakraShop, lo entrego yo»; decisiones del usuario del 2026-12-21 y el
2026-12-22), del lado de Pagos.

- Cada pago guarda de dónde sale el pedido (almacén o directo del agricultor) y, si es directo, quién lo vende y lo lleva.
- Su venta y su envío se le liquidan a él recién cuando entrega: ni el cobro, ni la conciliación, ni el admin, ni el
  reintento de liquidaciones los crean antes. Los dos caben en el mismo pedido (la clave única lleva el concepto).
- Lo que debe por recojos se descuenta de esa venta, una sola vez, aunque la entrega llegue repetida o a la vez.
- También cobra el envío de un pedido del almacén que llevó él mismo porque ningún repartidor podía cargarlo.
- El stock que vuelve (o que se reserva otra vez) es el de su oferta directa, no el del almacén.
- Si se le vence un plazo, Transporte pide la devolución: solo de un pedido directo que no se entregó, una sola vez. Lo
  pagado por transferencia se devuelve a mano, con aviso a los admins y al comprador.

Mismo andamiaje que test_main.py: Postgres real, y Culqi, Productos y Pedidos simulados.
"""
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

import logica_liquidaciones
import main
import migraciones
import models
import rabbitmq_consumer
from comun.auth import verificar_token
from comun.conftest import anotar_eventos, bandeja  # noqa: F401 - bandeja es una fixture
from comun.database import URL_DE_LA_BASE
from reintento_liquidaciones import reintentar_liquidaciones_pendientes

client = TestClient(main.app)
CON_TOKEN = {"Authorization": "Bearer faketoken"}  # el valor no importa: verificar_token está reemplazado
DE_TRANSPORTE = {"X-Servicio-Secreto": main.TRANSPORTE_A_PAGOS_SECRETO}


@pytest.fixture(autouse=True)
def _andamiaje(monkeypatch):
    anterior = main.app.dependency_overrides.get(verificar_token)
    _como("comprador")
    monkeypatch.setattr(main, "_exigir_dueno_para_pagar", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "_exigir_dueno_para_cancelar", lambda *args, **kwargs: None)
    monkeypatch.setattr(main, "devuelto_del_cargo", lambda cargo_id: 0)
    # Lo que entrega el agricultor ya dice de quién es: liquidarlo no le pregunta nada a Productos.
    monkeypatch.setattr(logica_liquidaciones.httpx, "Client", MagicMock(side_effect=AssertionError("no hace falta Productos")))
    yield
    if anterior is None:
        main.app.dependency_overrides.pop(verificar_token, None)
    else:
        main.app.dependency_overrides[verificar_token] = anterior


# ---------------------------------------------------------------- andamiaje

def _como(rol):
    sub = str(uuid.uuid4())
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": sub, "rol": rol}
    return sub


def _con_db(hacer):
    db = main.SessionLocal()
    try:
        resultado = hacer(db)
        db.commit()
        return resultado
    finally:
        db.close()


def _recibir(evento):
    canal = MagicMock()
    rabbitmq_consumer._procesar_mensaje(canal, MagicMock(delivery_tag=1), None, json.dumps(evento).encode())
    canal.basic_ack.assert_called_once()


def _pedido_creado(**cambios) -> dict:
    """El evento con que Pedidos avisa de un pedido directo: 2 sacos a S/ 50 y S/ 8 de envío."""
    return {"evento": "pedido_creado", "pedido_id": str(uuid.uuid4()), "usuario_id": str(uuid.uuid4()), "costo_envio": 8.0,
            "items": [{"producto_id": str(uuid.uuid4()), "cantidad": 2, "precio_unitario": 50.0, "cantidad_base": 20}],
            "origen": "directo", "productor_id": str(uuid.uuid4()), **cambios}


def _pago_de(pedido_id):
    db = main.SessionLocal()
    try:
        return db.query(models.Pago).filter(models.Pago.pedido_id == pedido_id).one_or_none()
    finally:
        db.close()


def _cambiar_pago(pedido_id, **valores):
    def cambiar(db):
        pago = db.query(models.Pago).filter(models.Pago.pedido_id == pedido_id).one()
        for campo, valor in valores.items():
            setattr(pago, campo, valor)
    _con_db(cambiar)


def _pedido_pagado(metodo="tarjeta", **cambios) -> dict:
    evento = _pedido_creado(**cambios)
    _recibir(evento)
    cargo = None if metodo == "transferencia" else f"chr_test_{uuid.uuid4().hex[:12]}"
    _cambiar_pago(evento["pedido_id"], estado="aprobado", metodo=metodo, culqi_charge_id=cargo)
    return evento


def _entregar(pedido_id, estado="entregado", **lo_llevo):
    _recibir({"evento": "envio_actualizado", "pedido_id": pedido_id, "estado": estado, **lo_llevo})


def _liquidaciones(pedido_id):
    """{concepto: liquidación}; la venta va con None."""
    db = main.SessionLocal()
    try:
        filas = db.query(models.Liquidacion).filter(models.Liquidacion.pedido_id == pedido_id).all()
    finally:
        db.close()
    assert len({(f.beneficiario_tipo, f.concepto) for f in filas}) == len(filas), "liquidaciones repetidas"
    return {f.concepto: f for f in filas}


def _montos(liquidacion):
    return float(liquidacion.monto_bruto), float(liquidacion.comision_plataforma), float(liquidacion.monto_neto)


def _debe_un_recojo(productor_id, monto):
    recojo_id = uuid.uuid4()
    _con_db(lambda db: db.add(models.DescuentoProductor(recojo_id=recojo_id, productor_id=productor_id, monto=monto, aplicado=0,
                                                        fecha_creacion=datetime.utcnow())))
    return recojo_id


def _aplicado(recojo_id):
    db = main.SessionLocal()
    try:
        return float(db.query(models.DescuentoProductor).filter(models.DescuentoProductor.recojo_id == recojo_id).one().aplicado)
    finally:
        db.close()


def _reintentar():
    db = main.SessionLocal()
    try:
        reintentar_liquidaciones_pendientes(db)
    finally:
        db.close()


def _sin_liquidar():
    db = main.SessionLocal()
    try:
        return {str(p.pedido_id) for p in logica_liquidaciones.pagos_sin_liquidaciones(db)}
    finally:
        db.close()


# ---------------------------------------------------------------- de dónde sale el pedido

def test_el_pago_guarda_de_donde_sale_quien_lo_entrega_y_cuanto_es_el_envio():
    directo = _pedido_creado()
    del_almacen = _pedido_creado(origen="almacen", productor_id=None)
    de_antes = {k: v for k, v in _pedido_creado().items() if k not in ("origen", "productor_id")}
    for evento in (directo, del_almacen, de_antes):
        _recibir(evento)

    pago = _pago_de(directo["pedido_id"])
    assert (pago.origen, str(pago.productor_id), float(pago.costo_envio), float(pago.monto)) == ("directo", directo["productor_id"], 8.0, 108.0)
    assert pago.es_directo
    for evento in (del_almacen, de_antes):  # sin origen (un Pedidos de antes) es del almacén
        pago = _pago_de(evento["pedido_id"])
        assert (pago.origen, pago.productor_id, float(pago.costo_envio)) == ("almacen", None, 8.0) and not pago.es_directo


def test_si_el_pago_se_crea_al_cobrar_tambien_sabe_de_donde_sale(monkeypatch):
    """pedido_creado no llegó: Pagos le pregunta a Pedidos, que contesta con el mismo cuerpo del evento."""
    pedido = _pedido_creado()
    respuesta = MagicMock(status_code=200)
    respuesta.json.return_value = pedido
    monkeypatch.setattr(main.httpx, "get", lambda url, **kwargs: respuesta)
    db = main.SessionLocal()
    try:
        main._pago_o_crearlo(db, uuid.UUID(pedido["pedido_id"]))
    finally:
        db.close()
    pago = _pago_de(pedido["pedido_id"])
    assert (pago.origen, str(pago.productor_id)) == ("directo", pedido["productor_id"])


@pytest.mark.parametrize("cambios, motivo", [({"productor_id": None}, "no dice cuál"), ({"origen": "tienda"}, "origen desconocido")])
def test_un_origen_que_no_se_entiende_no_se_adivina(cambios, motivo):
    evento = _pedido_creado(**cambios)
    with pytest.raises(ValueError, match=motivo):  # tras los reintentos, el mensaje va a la cola de fallidos
        _recibir(evento)
    assert _pago_de(evento["pedido_id"]) is None


# ---------------------------------------------------------------- nada se liquida antes de entregar

def _cobrar(monkeypatch, pedido_id, metodo):
    """Paga el pedido por uno de los caminos que terminan en crear_liquidaciones."""
    cargo = f"chr_test_{uuid.uuid4().hex[:12]}"
    if metodo in ("tarjeta", "yape"):
        monkeypatch.setattr(main, "crear_cargo", lambda **kwargs: {"status_code": 201, "data": {"id": cargo}})
        resp = client.post("/pagos/procesar", headers=CON_TOKEN, json={"pedido_id": pedido_id, "token_culqi": "tkn", "email": "a@b.pe", "metodo": metodo})
        assert resp.status_code == 200, resp.text
    elif metodo == "transferencia":
        _cambiar_pago(pedido_id, estado="en_revision", metodo="transferencia", parte_en_revision="total", numero_operacion="OP-1234")
        _como("admin")
        assert client.post(f"/pagos/admin/transferencias/{pedido_id}/aprobar", headers=CON_TOKEN).status_code == 200
    else:  # lo que quedó en proceso y resuelven la conciliación o el admin: las mismas dos funciones
        db = main.SessionLocal()
        try:
            pago = db.query(models.Pago).filter(models.Pago.pedido_id == pedido_id).one()
            intento = main._empezar_cobro(db, pago, "total", main.monto_de(pago, "total"), "tarjeta")
            main._despues_del_cobro(db, main._cerrar_cobro(db, intento["referencia"], True, cargo_id=cargo), True)
        finally:
            db.close()


@pytest.mark.parametrize("metodo", ["tarjeta", "yape", "transferencia", "conciliacion"])
def test_pagar_no_le_liquida_nada_todavia_ni_lo_hace_el_reintento(monkeypatch, bandeja, metodo):
    evento = _pedido_creado()
    _recibir(evento)
    pedido_id, deuda = evento["pedido_id"], _debe_un_recojo(evento["productor_id"], 30)

    _cobrar(monkeypatch, pedido_id, metodo)

    assert _pago_de(pedido_id).estado == "aprobado"
    [aviso] = [m for m in bandeja("pago_confirmado") if m["pedido_id"] == pedido_id]
    # Transporte no se lo propone a un repartidor: le toca a ese agricultor.
    assert (aviso["origen"], aviso["productor_id"]) == ("directo", evento["productor_id"])
    assert _liquidaciones(pedido_id) == {}
    assert pedido_id not in _sin_liquidar()  # no le falta nada: ni en el reintento ni en la lista del admin
    _reintentar()
    _entregar(pedido_id, "en_camino")  # todavía no es la entrega
    assert _liquidaciones(pedido_id) == {} and _aplicado(deuda) == 0


# ---------------------------------------------------------------- al entregar

def test_al_entregar_cobra_la_venta_y_el_envio_cada_uno_con_su_comision(monkeypatch):
    evento = _pedido_pagado()
    pedido_id = evento["pedido_id"]
    for _ in range(3):  # el evento puede llegar repetido
        _entregar(pedido_id)
    _reintentar()

    ganado = _liquidaciones(pedido_id)
    assert set(ganado) == {None, "envio"}
    assert _montos(ganado[None]) == (100.0, 10.0, 90.0) and _montos(ganado["envio"]) == (8.0, 0.8, 7.2)
    assert {(g.beneficiario_tipo, str(g.beneficiario_id), g.estado) for g in ganado.values()} == {("productor", evento["productor_id"], "pendiente")}

    # En «Mis ganancias»: los dos por cobrar desde la entrega (no «esperando la entrega»), con su concepto.
    monkeypatch.setattr(main, "_beneficiario_autenticado", lambda usuario, token: {
        "tipo": "productor", "id": uuid.UUID(evento["productor_id"]), "nombre": "QA", "usuario_id": str(uuid.uuid4())})
    cuerpo = client.get("/ganancias/me", headers=CON_TOKEN).json()
    assert {(m["concepto"], m["estado"], m["monto_neto"]) for m in cuerpo["movimientos"]} == {("venta", "por_cobrar", 90.0), ("envio", "por_cobrar", 7.2)}
    assert (cuerpo["resumen"]["por_cobrar"], cuerpo["resumen"]["esperando_entrega"]) == (97.2, 0.0)


def test_un_envio_gratis_no_deja_una_ganancia_en_cero():
    pedido_id = _pedido_pagado(costo_envio=0)["pedido_id"]
    _entregar(pedido_id)
    assert set(_liquidaciones(pedido_id)) == {None}


def test_lo_que_debe_por_recojos_se_descuenta_al_entregar_de_la_venta_y_no_del_envio():
    productor = str(uuid.uuid4())
    primero = _pedido_pagado(productor_id=productor, items=[{"producto_id": str(uuid.uuid4()), "cantidad": 1, "precio_unitario": 20.0}])
    segundo = _pedido_pagado(productor_id=productor)
    deuda = _debe_un_recojo(productor, 30)  # nació después de que pagaran y antes de que él entregue
    assert _aplicado(deuda) == 0

    _entregar(primero["pedido_id"])  # gana S/ 18 por la venta: se le cobran los 18 de los 30, y el envío queda entero
    ganado = _liquidaciones(primero["pedido_id"])
    assert (float(ganado[None].monto_neto), float(ganado[None].descuento_recojo)) == (0.0, 18.0)
    assert (float(ganado["envio"].monto_neto), ganado["envio"].descuento_recojo) == (7.2, None)
    assert _aplicado(deuda) == 18.0

    for _ in range(2):  # repetida no le descuenta otra vez
        _entregar(segundo["pedido_id"])
    ganado = _liquidaciones(segundo["pedido_id"])
    assert (float(ganado[None].monto_neto), float(ganado[None].descuento_recojo)) == (78.0, 12.0)  # 90 menos lo que faltaba
    assert _aplicado(deuda) == 30.0


def _en_cuatro_replicas(hacer):
    juntos, errores = threading.Barrier(4), []

    def replica():
        try:
            juntos.wait()
            hacer()
        except Exception as error:  # noqa: BLE001 - se mira abajo
            errores.append(error)

    hilos = [threading.Thread(target=replica) for _ in range(4)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()
    assert errores == []


def test_la_misma_entrega_a_la_vez_en_varias_replicas_se_liquida_y_descuenta_una_sola_vez():
    evento = _pedido_pagado()
    deuda = _debe_un_recojo(evento["productor_id"], 25)
    _en_cuatro_replicas(lambda: _entregar(evento["pedido_id"]))
    ganado = _liquidaciones(evento["pedido_id"])
    assert set(ganado) == {None, "envio"}
    assert (float(ganado[None].monto_neto), float(ganado[None].descuento_recojo)) == (65.0, 25.0) and _aplicado(deuda) == 25.0


def test_si_falla_al_entregar_la_entrega_queda_anotada_y_el_reintento_la_liquida(monkeypatch):
    evento = _pedido_pagado()
    deuda = _debe_un_recojo(evento["productor_id"], 10)
    pedido_id = evento["pedido_id"]
    with monkeypatch.context() as roto:
        roto.setattr(logica_liquidaciones, "calcular_comision_y_neto", MagicMock(side_effect=RuntimeError("boom")))
        _entregar(pedido_id)  # el mensaje se confirma igual
    assert _liquidaciones(pedido_id) == {} and _aplicado(deuda) == 0
    assert pedido_id in _sin_liquidar()

    _reintentar()
    ganado = _liquidaciones(pedido_id)
    assert (float(ganado[None].monto_neto), float(ganado["envio"].monto_neto)) == (80.0, 7.2) and _aplicado(deuda) == 10.0
    assert pedido_id not in _sin_liquidar()


@pytest.mark.parametrize("estado", ["reembolso_procesando", "reembolsado"])
def test_lo_que_ya_se_esta_devolviendo_no_se_le_liquida_aunque_llegue_la_entrega(caplog, estado):
    evento = _pedido_pagado()
    _cambiar_pago(evento["pedido_id"], estado=estado, estado_antes_de_procesar="aprobado")
    with caplog.at_level(logging.ERROR, logger="pagos.logica_liquidaciones"):
        _entregar(evento["pedido_id"])
    assert _liquidaciones(evento["pedido_id"]) == {}
    assert evento["pedido_id"] in caplog.text and "Revisar a mano" in caplog.text  # el agricultor lo entregó: alguien lo mira


def test_el_envio_de_un_pedido_directo_no_se_le_paga_a_un_repartidor():
    directo, del_almacen = _pedido_pagado(), _pedido_pagado(origen="almacen", productor_id=None)
    cuerpo = {"repartidor_id": str(uuid.uuid4()), "costo_envio": 8.0}
    pedir = lambda pedido: client.post("/pagos/interno/liquidar-repartidor", json={**cuerpo, "pedido_id": pedido["pedido_id"]}, headers=DE_TRANSPORTE)
    assert pedir(directo).status_code == 409 and _liquidaciones(directo["pedido_id"]) == {}
    assert pedir(del_almacen).status_code == 200 and set(_liquidaciones(del_almacen["pedido_id"])) == {None}


# ---------------------------------------------------------------- el pedido grande del almacén que llevó el agricultor

def _del_almacen_vendido(**cambios) -> tuple[str, str]:
    """Un pedido del almacén ya pagado, con la venta del agricultor ya liquidada: (pedido_id, productor_id)."""
    pedido_id, productor_id = _pedido_pagado(origen="almacen", productor_id=None, **cambios)["pedido_id"], str(uuid.uuid4())
    _con_db(lambda db: db.add(_liquidacion(pedido_id, productor_id)))
    return pedido_id, productor_id


def _envios_sin_liquidar():
    return _con_db(lambda db: {str(p.pedido_id) for p in logica_liquidaciones.envios_del_agricultor_sin_liquidar(db)})


def test_si_lo_llevo_el_agricultor_el_envio_es_para_el_menos_la_comision(monkeypatch):
    pedido_id, productor_id = _del_almacen_vendido()
    deuda = _debe_un_recojo(productor_id, 30)
    _entregar(pedido_id, "en_camino", productor_id=productor_id)  # salió: todavía nada
    assert set(_liquidaciones(pedido_id)) == {None}
    for _ in range(3):  # el evento puede llegar repetido
        _entregar(pedido_id, productor_id=productor_id)
    _reintentar()

    ganado = _liquidaciones(pedido_id)
    assert set(ganado) == {None, "envio"} and _montos(ganado["envio"]) == (8.0, 0.8, 7.2)
    assert (str(ganado["envio"].beneficiario_id), ganado["envio"].beneficiario_tipo) == (productor_id, "productor")
    assert float(ganado[None].monto_neto) == 9.0 and _aplicado(deuda) == 0  # la venta queda como estaba; lo del recojo sale de otra venta
    monkeypatch.setattr(main, "_beneficiario_autenticado", lambda usuario, token: {
        "tipo": "productor", "id": uuid.UUID(productor_id), "nombre": "QA", "usuario_id": str(uuid.uuid4())})
    movimientos = client.get("/ganancias/me", headers=CON_TOKEN).json()["movimientos"]
    assert {(m["concepto"], m["estado"], m["monto_neto"]) for m in movimientos} == {("venta", "por_cobrar", 9.0), ("envio", "por_cobrar", 7.2)}


def _errores(caplog, pedido_id):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR and pedido_id in r.getMessage()]


def test_si_lo_llevo_un_repartidor_el_envio_no_es_para_el_agricultor(caplog):
    pedido_id, _ = _del_almacen_vendido()
    _entregar(pedido_id)
    _reintentar()
    assert set(_liquidaciones(pedido_id)) == {None} and pedido_id not in _envios_sin_liquidar()
    assert _errores(caplog, pedido_id) == []


def test_un_envio_gratis_del_almacen_no_deja_una_ganancia_en_cero():
    pedido_id, productor_id = _del_almacen_vendido(costo_envio=0)
    _entregar(pedido_id, productor_id=productor_id)
    assert set(_liquidaciones(pedido_id)) == {None} and pedido_id not in _envios_sin_liquidar()


def test_el_envio_que_llevo_se_le_paga_una_sola_vez_aunque_la_entrega_llegue_a_varias_replicas(monkeypatch, caplog):
    pedido_id, productor_id = _del_almacen_vendido()
    calcular = logica_liquidaciones.calcular_comision_y_neto
    # Más lento: las otras réplicas llegan mientras la primera lo está liquidando.
    monkeypatch.setattr(logica_liquidaciones, "calcular_comision_y_neto", lambda monto: (time.sleep(0.1), calcular(monto))[1])
    _en_cuatro_replicas(lambda: _entregar(pedido_id, productor_id=productor_id))
    assert set(_liquidaciones(pedido_id)) == {None, "envio"}  # _liquidaciones comprueba que no haya dos
    assert _errores(caplog, pedido_id) == []  # se turnan: ninguna choca con la clave única


def test_si_falla_al_entregar_el_reintento_le_paga_el_envio(monkeypatch):
    pedido_id, productor_id = _del_almacen_vendido()
    with monkeypatch.context() as roto:
        roto.setattr(logica_liquidaciones, "calcular_comision_y_neto", MagicMock(side_effect=RuntimeError("boom")))
        _entregar(pedido_id, productor_id=productor_id)  # el mensaje se confirma igual
    assert set(_liquidaciones(pedido_id)) == {None} and pedido_id in _envios_sin_liquidar()
    _reintentar()
    assert float(_liquidaciones(pedido_id)["envio"].monto_neto) == 7.2 and pedido_id not in _envios_sin_liquidar()


# ---------------------------------------------------------------- el reintento y la clave única

def test_al_agricultor_no_le_falta_su_venta_solo_porque_el_repartidor_ya_cobro(monkeypatch):
    """Un pedido del almacén cuya venta no se pudo liquidar al pagar (Productos caído) y que el repartidor ya entregó:
    antes, la liquidación del repartidor lo sacaba del reintento y el agricultor se quedaba sin cobrar."""
    producto, productor = str(uuid.uuid4()), str(uuid.uuid4())
    evento = _pedido_pagado(origen="almacen", productor_id=None, items=[{"producto_id": producto, "cantidad": 1, "precio_unitario": 40.0}])
    pedido_id = evento["pedido_id"]
    client.post("/pagos/interno/liquidar-repartidor", headers=DE_TRANSPORTE,
                json={"pedido_id": pedido_id, "repartidor_id": str(uuid.uuid4()), "costo_envio": 8.0})
    assert pedido_id in _sin_liquidar()

    respuesta = MagicMock(status_code=200)
    respuesta.json.return_value = {"productor_id": productor}
    cliente = MagicMock()
    cliente.return_value.__enter__.return_value.get.return_value = respuesta
    monkeypatch.setattr(logica_liquidaciones.httpx, "Client", cliente)
    _reintentar()
    db = main.SessionLocal()
    try:
        filas = db.query(models.Liquidacion).filter(models.Liquidacion.pedido_id == pedido_id).all()
    finally:
        db.close()
    assert {(f.beneficiario_tipo, float(f.monto_neto)) for f in filas} == {("repartidor", 7.2), ("productor", 36.0)}
    assert pedido_id not in _sin_liquidar()


def _liquidacion(pedido_id, productor_id, concepto=None):
    ahora = datetime.utcnow()
    return models.Liquidacion(pedido_id=pedido_id, beneficiario_tipo="productor", beneficiario_id=productor_id, monto_bruto=10,
                              comision_plataforma=1, monto_neto=9, estado="pendiente", fecha_creacion=ahora,
                              fecha_limite=ahora + timedelta(hours=24), concepto=concepto)


def test_la_base_deja_una_venta_y_un_envio_por_pedido_y_no_dos_de_lo_mismo():
    pedido_id, productor_id = uuid.uuid4(), uuid.uuid4()
    _con_db(lambda db: db.add_all([_liquidacion(pedido_id, productor_id), _liquidacion(pedido_id, productor_id, "envio")]))
    for concepto in (None, "envio"):
        with pytest.raises(IntegrityError, match=migraciones.CLAVE_DE_LIQUIDACIONES):
            _con_db(lambda db: db.add(_liquidacion(pedido_id, productor_id, concepto)))


@pytest.fixture
def base_de_antes():
    """Un esquema aparte con la tabla como quedó en las bases ya creadas: con la clave anterior y tres liquidaciones."""
    esquema = f"prueba_{uuid.uuid4().hex[:10]}"
    with main.engine.begin() as conexion:
        conexion.execute(text(f'CREATE SCHEMA "{esquema}"'))
    motor = create_engine(URL_DE_LA_BASE, connect_args={"options": f"-csearch_path={esquema}"})
    with motor.begin() as conexion:
        conexion.execute(text(
            "CREATE TABLE liquidaciones (id SERIAL PRIMARY KEY, pedido_id INTEGER NOT NULL, beneficiario_tipo VARCHAR NOT NULL, "
            "beneficiario_id INTEGER NOT NULL, concepto VARCHAR, "
            f"CONSTRAINT {migraciones.CLAVE_ANTERIOR_DE_LIQUIDACIONES} UNIQUE (pedido_id, beneficiario_tipo, beneficiario_id))"))
        conexion.execute(text("INSERT INTO liquidaciones (pedido_id, beneficiario_tipo, beneficiario_id, concepto) VALUES "
                              "(1, 'productor', 7, NULL), (1, 'repartidor', 8, NULL), (2, 'repartidor', 8, 'recojo')"))
    yield motor
    motor.dispose()
    with main.engine.begin() as conexion:
        conexion.execute(text(f'DROP SCHEMA "{esquema}" CASCADE'))


def _claves_unicas(motor):
    with motor.begin() as conexion:
        return {fila[0] for fila in conexion.execute(text(
            "SELECT i.relname FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid "
            "WHERE x.indrelid = to_regclass('liquidaciones') AND x.indisunique AND NOT x.indisprimary"))}


def test_la_migracion_cambia_la_clave_sin_perder_nada_aunque_arranquen_tres_replicas(base_de_antes):
    motor, resultados = base_de_antes, []
    anotar = lambda: resultados.append(migraciones.asegurar_clave_de_liquidaciones(motor))
    hilos = [threading.Thread(target=anotar) for _ in range(3)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()
    assert resultados == [True, True, True]
    assert _claves_unicas(motor) == {migraciones.CLAVE_DE_LIQUIDACIONES}

    insertar = "INSERT INTO liquidaciones (pedido_id, beneficiario_tipo, beneficiario_id, concepto) VALUES (1, 'productor', 7, {})"
    with motor.begin() as conexion:
        assert conexion.execute(text("SELECT count(*) FROM liquidaciones")).scalar() == 3
        conexion.execute(text(insertar.format("'envio'")))  # lo que la clave anterior no dejaba
    for repetido in ("NULL", "'envio'"):
        with pytest.raises(IntegrityError):
            with motor.begin() as conexion:
                conexion.execute(text(insertar.format(repetido)))
    assert migraciones.asegurar_clave_de_liquidaciones(motor) is True and _claves_unicas(motor) == {migraciones.CLAVE_DE_LIQUIDACIONES}


def test_si_la_migracion_no_se_puede_hacer_sigue_la_clave_anterior_y_el_servicio_arranca(base_de_antes):
    with base_de_antes.begin() as conexion:  # algo que no debería pasar: dos iguales que la clave nueva no admite
        conexion.execute(text(f"ALTER TABLE liquidaciones DROP CONSTRAINT {migraciones.CLAVE_ANTERIOR_DE_LIQUIDACIONES}"))
        conexion.execute(text("INSERT INTO liquidaciones (pedido_id, beneficiario_tipo, beneficiario_id) VALUES (1, 'productor', 7)"))
    assert migraciones.asegurar_clave_de_liquidaciones(base_de_antes) is False  # no lanza
    with base_de_antes.begin() as conexion:
        conexion.execute(text("DROP TABLE liquidaciones"))
    assert migraciones.asegurar_clave_de_liquidaciones(base_de_antes) is False


# ---------------------------------------------------------------- el stock vuelve a la oferta directa

class _Productos:
    """Productos para las rutas de stock: responde `estado` (o no conecta, con None) y guarda cada (ruta, cuerpo)."""
    def __init__(self, llamadas, estado=200):
        self._llamadas, self._estado = llamadas, estado

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, json=None, **kwargs):
        self._llamadas.append((url.split("/productos/")[-1], json))
        if self._estado is None:
            raise main.httpx.ConnectError("[Errno 111] Connection refused")
        return MagicMock(status_code=self._estado)


@pytest.mark.parametrize("origen, esperado", [("directo", "directo"), ("almacen", "almacen"), (None, "almacen")])
def test_el_stock_se_devuelve_y_se_reserva_donde_estaba(monkeypatch, origen, esperado):
    llamadas, producto = [], str(uuid.uuid4())
    items = json.dumps([{"producto_id": producto, "cantidad": 2, "cantidad_base": 20, "precio_unitario": 50.0}])
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _Productos(llamadas))
    main.compensar_stock(items, pedido_id=uuid.uuid4(), origen=origen)
    main.reservar_stock(items, origen=origen)
    assert llamadas == [(f"{producto}/stock/reponer", {"cantidad": 20, "origen": esperado}),
                        ("interno/descontar-stock-lote", {"lineas": [{"producto_id": producto, "cantidad": 20.0}], "origen": esperado})]
    with pytest.raises(TypeError):
        main.compensar_stock(items)  # olvidarse de decir de dónde salió no se puede


def test_una_devolucion_de_stock_que_se_reintenta_vuelve_a_la_oferta_directa(monkeypatch):
    llamadas, producto, pedido = [], str(uuid.uuid4()), uuid.uuid4()
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _Productos(llamadas, estado=None))
    main.compensar_stock(json.dumps([{"producto_id": producto, "cantidad": 3, "precio_unitario": 5.0}]), pedido_id=pedido, origen="directo")
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _Productos(llamadas))
    _con_db(main.reintentar_devoluciones_pendientes)
    mias = [cuerpo for ruta, cuerpo in llamadas if ruta.startswith(producto)]
    assert mias == [{"cantidad": 3, "origen": "directo"}] * 2


def _tarjeta_rechazada(monkeypatch, pedido_id):
    monkeypatch.setattr(main, "crear_cargo", lambda **kwargs: {"status_code": 400, "data": {"user_message": "Tarjeta rechazada"}})
    client.post("/pagos/procesar", headers=CON_TOKEN, json={"pedido_id": pedido_id, "token_culqi": "tkn", "email": "a@b.pe"})


def _vence(monkeypatch, pedido_id):
    _cambiar_pago(pedido_id, vence_en=datetime.utcnow() - timedelta(minutes=1))
    _con_db(main.vencer_pagos_sin_pagar)


def _lo_cancela_el_comprador(monkeypatch, pedido_id):
    monkeypatch.setattr(main, "_cancelar_en_pedidos", lambda pedido: True)
    assert client.post(f"/pagos/{pedido_id}/cancelar", headers=CON_TOKEN).status_code == 200


def _transferencia_rechazada(monkeypatch, pedido_id):
    _cambiar_pago(pedido_id, estado="en_revision", metodo="transferencia", parte_en_revision="total")
    _como("admin")
    client.post(f"/pagos/admin/transferencias/{pedido_id}/rechazar", headers=CON_TOKEN, json={"motivo": "No llegó"})


def _lo_devuelve_el_admin(monkeypatch, pedido_id):
    _cambiar_pago(pedido_id, estado="aprobado", metodo="transferencia")
    _como("admin")
    client.post(f"/pagos/admin/{pedido_id}/devolver", headers=CON_TOKEN, json={"motivo": "No se pudo entregar"})


@pytest.mark.parametrize("deshacer", [_tarjeta_rechazada, _vence, _lo_cancela_el_comprador, _transferencia_rechazada, _lo_devuelve_el_admin])
def test_todos_los_caminos_que_deshacen_un_pedido_dicen_de_donde_salio(monkeypatch, deshacer):
    evento = _pedido_creado()
    _recibir(evento)
    devueltos = []
    monkeypatch.setattr(main, "compensar_stock", lambda items, pedido_id=None, *, origen: devueltos.append((str(pedido_id), origen)))
    deshacer(monkeypatch, evento["pedido_id"])
    assert [origen for pedido, origen in devueltos if pedido == evento["pedido_id"]] == ["directo"]


def test_volver_a_pagar_un_pedido_directo_reserva_de_su_oferta_y_no_del_almacen(monkeypatch):
    evento = _pedido_creado()
    _recibir(evento)
    _cambiar_pago(evento["pedido_id"], estado="rechazado")
    reservas = []
    monkeypatch.setattr(main, "reservar_stock", lambda items, *, origen: reservas.append(origen))
    _cobrar(monkeypatch, evento["pedido_id"], "tarjeta")
    assert reservas == ["directo"] and _pago_de(evento["pedido_id"]).estado == "aprobado"


# ---------------------------------------------------------------- la devolución cuando se vence un plazo

def _por_plazo(pedido_id, plazo="entrega", headers=DE_TRANSPORTE):
    return client.post(f"/pagos/interno/{pedido_id}/devolver-por-plazo", json={"plazo": plazo}, headers=headers)


@pytest.fixture
def devolver(monkeypatch):
    """Culqi devuelve lo que se le pida; anota las devoluciones y el stock que vuelve."""
    hecho = {"culqi": [], "stock": []}
    monkeypatch.setattr(main, "crear_devolucion", lambda cargo, monto, **kw: hecho["culqi"].append((cargo, monto)) or
                        {"status_code": 201, "data": {"id": f"ref_{uuid.uuid4().hex[:10]}"}})
    monkeypatch.setattr(main, "compensar_stock", lambda items, pedido_id=None, *, origen: hecho["stock"].append((str(pedido_id), origen)))
    return hecho


@pytest.mark.parametrize("plazo, motivo", [("confirmacion", "El agricultor no confirmó la entrega a tiempo"),
                                           ("entrega", "El agricultor no entregó el pedido a tiempo")])
@pytest.mark.parametrize("metodo", ["tarjeta", "yape"])
def test_un_plazo_vencido_le_devuelve_al_comprador_el_producto_y_el_envio(bandeja, devolver, metodo, plazo, motivo):
    pedido_id = _pedido_pagado(metodo)["pedido_id"]
    cargo = _pago_de(pedido_id).culqi_charge_id

    resp = _por_plazo(pedido_id, plazo)

    assert resp.status_code == 200, resp.text
    assert (resp.json()["estado"], resp.json()["monto_reembolsado"], resp.json()["reembolso_manual"]) == ("reembolsado", 108.0, None)
    assert _por_plazo(pedido_id, plazo).status_code == 200  # Transporte puede repetirlo: no devuelve dos veces
    assert devolver == {"culqi": [(cargo, 108.0)], "stock": [(pedido_id, "directo")]}
    avisos = [m for m in bandeja() if m.get("pedido_id") == pedido_id and m["evento"] != "pago_confirmado"]
    # Con el plazo como dato (no hay que deducirlo del motivo): Pedidos lo cuenta para pausar sus entregas.
    assert [(m["evento"], m["motivo"], m["plazo"], m["monto"], m["manual"]) for m in avisos] == [
        ("pago_reembolsado", motivo, plazo, "108.00", None)]
    assert _pago_de(pedido_id).motivo_reembolso == motivo and _liquidaciones(pedido_id) == {}


def test_lo_pagado_por_transferencia_se_devuelve_a_mano_y_se_les_avisa_a_los_admins(monkeypatch, bandeja, devolver):
    pedido_id = _pedido_pagado("transferencia")["pedido_id"]
    _cambiar_pago(pedido_id, numero_operacion="OP-1234")
    for _ in range(2):  # repetirlo no manda otro aviso
        resp = _por_plazo(pedido_id)
        assert (resp.status_code, resp.json()["reembolso_manual"], resp.json()["monto_reembolsado"]) == (200, 108.0, 0.0)
    assert devolver == {"culqi": [], "stock": [(pedido_id, "directo")]}  # Culqi no tiene nada que devolver; el stock vuelve igual

    del_comprador, de_los_admins = [m for m in bandeja() if m.get("pedido_id") == pedido_id]
    assert (del_comprador["evento"], del_comprador["monto"], del_comprador["manual"]) == ("pago_reembolsado", "0.00", "108.00")
    assert {k: v for k, v in de_los_admins.items() if k != "evento_id"} == {
        "evento": "devolucion_a_mano", "pedido_id": pedido_id, "monto": "108.00", "numero_operacion": "OP-1234",
        "motivo": "El agricultor no entregó el pedido a tiempo"}


def test_si_lo_cancela_un_admin_tambien_queda_avisado_lo_que_hay_que_devolver_a_mano(bandeja, devolver):
    """Un pedido en camión: el adelanto por transferencia y el saldo con tarjeta. Solo lo primero es a mano y, como pudo
    pagar con dos transferencias, no se dice con qué operación."""
    pedido_id = _pedido_pagado("transferencia", origen="almacen", productor_id=None)["pedido_id"]
    _cambiar_pago(pedido_id, monto=1000, monto_adelanto=700, numero_operacion="OP-9", metodo_saldo="tarjeta",
                  culqi_charge_id_saldo=f"chr_test_{uuid.uuid4().hex[:12]}")
    _como("admin")
    resp = client.post(f"/pagos/admin/{pedido_id}/devolver", headers=CON_TOKEN, json={"motivo": "  Se malogró   el camión "})
    assert (resp.status_code, resp.json()["monto_reembolsado"], resp.json()["reembolso_manual"]) == (200, 300.0, 700.0)
    [a_mano] = [m for m in bandeja("devolucion_a_mano") if m["pedido_id"] == pedido_id]
    assert (a_mano["monto"], a_mano["motivo"], a_mano["numero_operacion"]) == ("700.00", "Se malogró el camión", None)
    assert devolver["stock"] == [(pedido_id, "almacen")]


def test_la_devolucion_por_plazo_solo_la_pide_transporte_y_solo_donde_corresponde(devolver):
    directo = _pedido_pagado()["pedido_id"]
    assert _por_plazo(directo, headers={}).status_code == 403
    assert _por_plazo(directo, headers={"X-Servicio-Secreto": "otro"}).status_code == 403
    assert _por_plazo(directo, plazo="porque sí").status_code == 422
    assert _por_plazo(uuid.uuid4()).status_code == 404
    del_almacen = _pedido_pagado(origen="almacen", productor_id=None)["pedido_id"]
    assert _por_plazo(del_almacen).status_code == 409  # lo lleva un repartidor: no hay plazo del agricultor
    sin_pagar = _pedido_creado()
    _recibir(sin_pagar)
    assert _por_plazo(sin_pagar["pedido_id"]).status_code == 409
    entregado = _pedido_pagado()["pedido_id"]
    _entregar(entregado)
    resp = _por_plazo(entregado)
    assert resp.status_code == 409 and "ya entregó" in resp.json()["detail"]
    assert devolver == {"culqi": [], "stock": []}
    assert [_pago_de(p).estado for p in (directo, del_almacen, sin_pagar["pedido_id"], entregado)] == ["aprobado", "aprobado", "pendiente", "aprobado"]
    assert set(_liquidaciones(entregado)) == {None, "envio"}  # lo que ya ganó sigue siendo suyo


def test_si_culqi_no_devuelve_a_la_primera_queda_a_medias_y_se_termina_sola(monkeypatch, bandeja, devolver):
    pedido_id = _pedido_pagado()["pedido_id"]
    funciona = main.crear_devolucion
    monkeypatch.setattr(main, "crear_devolucion", lambda cargo, monto, **kw: {"status_code": 400, "data": {"user_message": "No se pudo"}})
    resp = _por_plazo(pedido_id)
    assert resp.status_code == 202 and resp.json()["estado"] == "reembolso_procesando"
    assert devolver["stock"] == [] and not [m for m in bandeja("pago_reembolsado") if m["pedido_id"] == pedido_id]

    # El ciclo de la conciliación la termina (y las que otras pruebas dejaron a medias: aquí solo se mira esta).
    monkeypatch.setattr(main, "crear_devolucion", funciona)
    _con_db(lambda db: main.reintentar_devoluciones_a_medias(db, ahora=datetime.utcnow() + timedelta(minutes=5)))
    assert _pago_de(pedido_id).estado == "reembolsado"
    assert [vuelta for vuelta in devolver["stock"] if vuelta[0] == pedido_id] == [(pedido_id, "directo")]
    [aviso] = [m for m in bandeja("pago_reembolsado") if m["pedido_id"] == pedido_id]
    assert (aviso["motivo"], aviso["plazo"]) == ("El agricultor no entregó el pedido a tiempo", "entrega")


def test_si_la_entrega_se_esta_anotando_la_devolucion_la_espera_y_no_devuelve(devolver):
    """El plazo vence justo cuando el agricultor entrega: las dos cosas bloquean la fila del pago. Aquí la entrega llegó
    primero y su commit tarda; sin el bloqueo, la devolución no la vería y el agricultor se quedaría sin producto ni pago."""
    pedido_id, respuestas = _pedido_pagado()["pedido_id"], []
    db = main.SessionLocal()
    try:
        db.query(models.Pago.id).filter(models.Pago.pedido_id == pedido_id).with_for_update().first()
        db.add(models.EntregaPedido(pedido_id=pedido_id, estado="entregado", fecha=datetime.utcnow()))
        db.flush()
        hilo = threading.Thread(target=lambda: respuestas.append(_por_plazo(pedido_id)))
        hilo.start()
        hilo.join(1)
        assert hilo.is_alive() and respuestas == []  # espera
        db.commit()
        hilo.join(20)
    finally:
        db.close()
    assert [r.status_code for r in respuestas] == [409] and devolver["culqi"] == []
    assert _pago_de(pedido_id).estado == "aprobado"


def test_una_entrega_que_llega_mientras_se_decide_la_devolucion_la_espera_y_no_se_liquida():
    """Al revés: el plazo llegó primero. La entrega no se anota hasta que la devolución termina de decidirse, y entonces ya
    no se liquida: el dinero vuelve al comprador."""
    pedido_id = _pedido_pagado()["pedido_id"]
    anotada = lambda: _con_db(lambda db: db.query(models.EntregaPedido).filter(models.EntregaPedido.pedido_id == pedido_id).count())
    db = main.SessionLocal()
    try:
        pago = db.query(models.Pago).filter(models.Pago.pedido_id == pedido_id).with_for_update().first()
        hilo = threading.Thread(target=lambda: _entregar(pedido_id))
        hilo.start()
        hilo.join(1)
        assert hilo.is_alive() and anotada() == 0
        pago.estado = "reembolso_procesando"
        db.commit()
        hilo.join(20)
    finally:
        db.close()
    assert anotada() == 1 and _liquidaciones(pedido_id) == {}


def test_entregar_y_devolver_a_la_vez_nunca_hacen_las_dos_cosas(devolver):
    """Diez pedidos con la entrega y el plazo a la vez, sin saber cuál llega primero: o cobra el agricultor o se le
    devuelve al comprador."""
    pedidos = [_pedido_pagado()["pedido_id"] for _ in range(10)]
    juntos = threading.Barrier(2)
    respuestas = {}

    def entregar():
        for pedido_id in pedidos:
            juntos.wait()
            _entregar(pedido_id)

    def vencer():
        for pedido_id in pedidos:
            juntos.wait()
            respuestas[pedido_id] = _por_plazo(pedido_id).status_code

    hilos = [threading.Thread(target=entregar), threading.Thread(target=vencer)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join(60)
    _reintentar()

    assert len(respuestas) == 10
    for pedido_id, codigo in respuestas.items():
        cobro, estado = set(_liquidaciones(pedido_id)), _pago_de(pedido_id).estado
        assert (codigo, estado, cobro) in ((200, "reembolsado", set()), (409, "aprobado", {None, "envio"})), (codigo, estado, cobro)
