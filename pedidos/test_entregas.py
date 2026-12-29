"""
«En ChakraShop, lo entrego yo», del lado de Pedidos (decisiones del usuario del 2026-12-21 y el 2026-12-23).

- Con la venta directa cerrada (así viene) nadie cotiza ni pide directo, aunque lo mande a la API. El perfil de entrega sí
  se puede llenar.
- El punto de entrega del agricultor solo lo ve él, en su perfil: nunca en otra respuesta, en un evento ni en un log.
- El comprador ve el precio, no la distancia: se mide desde el centro de una celda y consulta hasta 3 lugares al día.
- Un pedido directo es de un solo agricultor, sale de su oferta y su envío es lo que él cobra por ese tramo.
- Si se le vencen dos plazos en 30 días, sus entregas quedan en pausa hasta que un admin lo reactive.
- Un pedido cuyo dinero se devolvió queda cancelado con su motivo.

Mismo andamiaje que test_main.py: Postgres real; Productos y Productores simulados.
"""
import json
import logging
import random
import threading
import time
import uuid
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

import entregas
import main
import migraciones
import models
import rabbitmq_consumer
from comun.auth import verificar_token
from comun.conftest import bandeja  # noqa: F401 - es una fixture

client = TestClient(main.app)
main.sembrar_configuracion_almacen()
main.sembrar_configuracion_umbral_pedido_grande()
main.sembrar_destinos_lejanos()

CON_TOKEN = {"Authorization": "Bearer token-de-prueba"}  # el valor no importa: verificar_token está reemplazado
# El punto de entrega de las pruebas, en Huamanga: con decimales que no salen por casualidad en ningún otro dato.
PUNTO = (-13.163417, -74.223961)
RASTROS_DEL_PUNTO = ("163417", "223961")
KM_POR_GRADO = 111.195
IQUITOS = {"destino_latitud": -3.7437, "destino_longitud": -73.2516}
LIMA = {"destino_latitud": -12.0464, "destino_longitud": -77.0428}


# ---------------------------------------------------------------- andamiaje

class Red:
    """Productos y Productores, simulados: lo que Pedidos les pregunta y lo que les manda."""

    def __init__(self):
        self.productos, self.productor, self.enviado, self.leido = {}, None, [], []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def producto(self, productor_id, oferta=100, **cambios) -> str:
        producto_id = str(uuid.uuid4())
        self.productos[producto_id] = {
            "id": producto_id, "nombre": "Papa nativa", "precio": 50.0, "stock": 100, "unidades_alternativas": [],
            "unidad_medida": "kg", "equivalencia_kg": None, "estado": "disponible", "productor_id": productor_id,
            "oferta_directa": None if oferta is None else {"stock": oferta}, **cambios}
        return producto_id

    def get(self, url, **kwargs):
        self.leido.append(url)
        if url.endswith("/productores/me"):
            return httpx.Response(200, json=self.productor) if self.productor else httpx.Response(404, json={"detail": "no"})
        producto = self.productos.get(url.rsplit("/", 1)[1])
        return httpx.Response(200, json=producto) if producto else httpx.Response(404, json={"detail": "no"})

    def post(self, url, json=None, **kwargs):
        self.enviado.append((url.rsplit("/", 1)[1], json))
        return httpx.Response(200, json={})


@pytest.fixture(autouse=True)
def red(monkeypatch):
    simulada = Red()
    monkeypatch.setattr(main.httpx, "Client", lambda *args, **kwargs: simulada)
    monkeypatch.delenv("VENTA_DIRECTA_ACTIVA", raising=False)
    yield simulada
    main.app.dependency_overrides.pop(verificar_token, None)


@pytest.fixture
def abierta(monkeypatch):
    monkeypatch.setenv("VENTA_DIRECTA_ACTIVA", "true")


def _como(rol, sub=None):
    sub = str(sub or uuid.uuid4())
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


def _perfil(**cambios) -> dict:
    return {"entrega": True, "punto_latitud": PUNTO[0], "punto_longitud": PUNTO[1], "precio_10km": 6, "precio_25km": 9,
            "precio_region": 15, **cambios}


def _agricultor(red, **cambios) -> tuple[str, str]:
    """Un agricultor que ya llenó su perfil de entrega: (productor_id, usuario_id)."""
    usuario = _como("productor")
    red.productor = {"id": str(uuid.uuid4()), "nombre": "Asociación de prueba"}
    resp = client.put("/entregas/perfil", json=_perfil(**cambios), headers=CON_TOKEN)
    assert resp.status_code == 200, resp.text
    return red.productor["id"], usuario


def _a_km(km) -> dict:
    """Un destino a esos km, hacia el sur, del centro de la celda desde la que se mide."""
    latitud, longitud = entregas.centro_de_la_celda(*PUNTO)
    return {"destino_latitud": latitud - km / KM_POR_GRADO, "destino_longitud": longitud}


def _carrito(*lineas, destino=None, **cambios) -> dict:
    return {"comprador_nombre": "Rosa Quispe", "comprador_telefono": "987654321", "origen": "directo",
            **(destino or _a_km(5)),
            "items": [{"producto_id": producto_id, "cantidad": cantidad} for producto_id, cantidad in lineas], **cambios}


def _cotizar(destino):
    return client.post("/entregas/cotizar", json=destino)


def _cobra(productor_id, destino):
    """Lo que ese agricultor cobra por llevar algo ahí, para un comprador nuevo. None si no sale en la lista."""
    _como("comprador")
    resp = _cotizar(destino)
    assert resp.status_code == 200, resp.text
    return {a["productor_id"]: a["costo_envio"] for a in resp.json()["agricultores"]}.get(productor_id)


def _pedido(red, productor_id, estado="confirmado", **valores) -> str:
    """Un pedido directo ya hecho, puesto en ese estado."""
    _como("comprador")
    resp = client.post("/pedidos", json=_carrito((red.producto(productor_id), 2)))
    assert resp.status_code == 200, resp.text
    _cambiar_pedido(resp.json()["id"], estado=estado, **valores)
    return resp.json()["id"]


def _cambiar_pedido(pedido_id, **valores):
    _con_db(lambda db: db.query(models.Pedido).filter(models.Pedido.id == pedido_id).update(valores, synchronize_session=False))


def _leer(pedido_id):
    return _con_db(lambda db: db.query(
        models.Pedido.estado, models.Pedido.motivo_cancelacion, models.Pedido.fecha_cancelacion, models.Pedido.plazo_vencido,
        models.Pedido.origen, models.Pedido.productor_id, models.Pedido.costo_envio)
        .filter(models.Pedido.id == pedido_id).one())


def _recibir(pedido_id, evento, evento_id=None, **datos):
    canal = MagicMock()
    cuerpo = {"evento": evento, "pedido_id": str(pedido_id), "evento_id": str(evento_id or uuid.uuid4()), **datos}
    rabbitmq_consumer._procesar_mensaje_pago(canal, MagicMock(delivery_tag=1), None, json.dumps(cuerpo).encode())
    canal.basic_ack.assert_called_once_with(delivery_tag=1)


def _se_le_vence(red, productor_id, plazo="entrega", **valores) -> str:
    """Un pedido suyo que Pagos devolvió porque se le venció ese plazo."""
    pedido_id = _pedido(red, productor_id)
    _recibir(pedido_id, "pago_reembolsado", plazo=plazo, motivo="El agricultor no entregó el pedido a tiempo")
    if valores:
        _cambiar_pedido(pedido_id, **valores)
    return pedido_id


def _pausado(productor_id) -> bool:
    return _con_db(lambda db: db.get(models.PerfilDeEntrega, uuid.UUID(productor_id)).pausada_en is not None)


def _a_la_vez(*trabajos) -> list:
    """Corre los trabajos en hilos que empiezan juntos y devuelve sus resultados, en orden."""
    barrera, resultados = threading.Barrier(len(trabajos)), [None] * len(trabajos)

    def correr(i):
        barrera.wait()
        resultados[i] = trabajos[i]()

    hilos = [threading.Thread(target=correr, args=(i,)) for i in range(len(trabajos))]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join(timeout=30)
    return resultados


# ---------------------------------------------------------------- cerrada, no se vende así

def test_con_la_venta_directa_cerrada_no_se_cotiza_ni_se_pide_aunque_llegue_por_la_api(red):
    productor_id, _ = _agricultor(red)  # su perfil sí lo puede llenar: queda listo para cuando se abra
    comprador = _como("comprador")
    carrito = _carrito((red.producto(productor_id), 2))
    for ruta, cuerpo in (("/pedidos", carrito), ("/pedidos/cotizar", carrito), ("/entregas/cotizar", _a_km(5))):
        resp = client.post(ruta, json=cuerpo)
        assert resp.status_code == 409 and resp.json()["detail"] == entregas.VENTA_DIRECTA_CERRADA, (ruta, resp.text)
    assert red.enviado == []  # ni se tocó el stock
    assert _con_db(lambda db: db.query(models.Pedido).filter(models.Pedido.usuario_id == comprador).count()) == 0
    assert _con_db(lambda db: db.query(models.DestinoConsultado).filter(models.DestinoConsultado.usuario_id == comprador).count()) == 0
    # Lo del almacén no cambia, ni para quien no dice el origen (las pantallas de hoy).
    del_almacen = {clave: valor for clave, valor in carrito.items() if clave != "origen"}
    resp = client.post("/pedidos", json=del_almacen)
    assert resp.status_code == 200 and resp.json()["origen"] == "almacen" and resp.json()["productor_id"] is None
    assert [cuerpo["origen"] for _, cuerpo in red.enviado] == ["almacen"]


# ---------------------------------------------------------------- el perfil de entrega

def test_el_perfil_empieza_con_los_precios_del_almacen_y_despues_es_lo_que_guardo(red):
    usuario = _como("productor")
    red.productor = {"id": str(uuid.uuid4()), "nombre": "Asociación de prueba"}
    assert client.get("/entregas/perfil").json() == {
        "configurado": False, "entrega": False, "punto_latitud": None, "punto_longitud": None, "precio_10km": 5.0,
        "precio_25km": 8.0, "precio_region": 12.0, "pausada": False, "vencidos": 0, "vencidos_para_pausar": 2,
        "dias_de_los_vencidos": 30}
    guardado = client.put("/entregas/perfil", json=_perfil(precio_10km=0, precio_region=None), headers=CON_TOKEN)
    assert guardado.status_code == 200, guardado.text
    # 0 es «no cobro»; vacío es «No llego»
    assert guardado.json() == {
        "configurado": True, "entrega": True, "punto_latitud": PUNTO[0], "punto_longitud": PUNTO[1], "precio_10km": 0.0,
        "precio_25km": 9.0, "precio_region": None, "pausada": False, "vencidos": 0, "vencidos_para_pausar": 2,
        "dias_de_los_vencidos": 30}
    assert client.get("/entregas/perfil").json() == guardado.json()
    # Dejar de entregar no borra lo que ya puso, si lo vuelve a mandar.
    resp = client.put("/entregas/perfil", json=_perfil(entrega=False), headers=CON_TOKEN)
    assert resp.status_code == 200 and resp.json()["entrega"] is False and resp.json()["punto_latitud"] == PUNTO[0]
    filas = _con_db(lambda db: db.query(models.PerfilDeEntrega.productor_id, models.PerfilDeEntrega.productor_nombre)
                    .filter(models.PerfilDeEntrega.usuario_id == usuario).all())
    assert [(str(p), nombre) for p, nombre in filas] == [(red.productor["id"], "Asociación de prueba")]


@pytest.mark.parametrize("cambios, falta", [
    ({"punto_latitud": None, "punto_longitud": None}, "Marca tu punto de entrega"),
    ({"punto_longitud": None}, "dentro de la región de Ayacucho"),
    ({"punto_latitud": -12.0464, "punto_longitud": -77.0428}, "dentro de la región de Ayacucho"),
    ({"precio_10km": None}, "hasta 10 km"),
    ({"precio_25km": None}, "hasta 25 km"),
    ({"precio_10km": -1}, None), ({"precio_region": 500.01}, None), ({"precio_10km": 5.555}, None),
])
def test_el_perfil_no_se_guarda_a_medias(red, cambios, falta):
    _como("productor")
    red.productor = {"id": str(uuid.uuid4()), "nombre": "Asociación de prueba"}
    resp = client.put("/entregas/perfil", json=_perfil(**cambios), headers=CON_TOKEN)
    assert resp.status_code == 422, resp.text
    if falta:
        assert falta in resp.json()["detail"]
    assert client.get("/entregas/perfil").json()["configurado"] is False


def test_cada_agricultor_solo_ve_su_perfil_y_sin_ser_agricultor_no_hay_perfil(red):
    _agricultor(red)
    _como("productor")  # otro
    red.productor = None
    assert client.get("/entregas/perfil").json()["configurado"] is False
    resp = client.put("/entregas/perfil", json=_perfil(), headers=CON_TOKEN)
    assert resp.status_code == 404 and resp.json()["detail"] == "Completa primero tu perfil de productor para decir cómo entregas."
    for rol in ("comprador", "repartidor", "admin"):
        _como(rol)
        assert client.get("/entregas/perfil").status_code == 403, rol
        assert client.put("/entregas/perfil", json=_perfil(), headers=CON_TOKEN).status_code == 403, rol
        assert client.get("/entregas/perfil/estado").status_code == 403, rol
        assert client.post("/entregas/perfil/distancia", json={"latitud": -13.1, "longitud": -74.2}).status_code == 403, rol


def test_guardarlo_dos_veces_a_la_vez_deja_un_solo_perfil(red):
    usuario = _como("productor")
    red.productor = {"id": str(uuid.uuid4()), "nombre": "Asociación de prueba"}

    def guardar():
        return TestClient(main.app).put("/entregas/perfil", json=_perfil(), headers=CON_TOKEN).status_code

    assert _a_la_vez(guardar, guardar, guardar) == [200, 200, 200]
    assert _con_db(lambda db: db.query(models.PerfilDeEntrega).filter(models.PerfilDeEntrega.usuario_id == usuario).count()) == 1


def test_a_los_otros_servicios_solo_se_les_dice_si_entrega_y_a_cuanto_esta(red):
    usuario = _como("productor")
    lugar = {"latitud": PUNTO[0] + 2 / KM_POR_GRADO, "longitud": PUNTO[1]}
    assert client.get("/entregas/perfil/estado").json() == {"entrega": False, "pausada": False}
    assert client.post("/entregas/perfil/distancia", json=lugar).json() == {"distancia_km": None}
    productor_id, usuario = _agricultor(red)
    assert client.get("/entregas/perfil/estado").json() == {"entrega": True, "pausada": False}
    # Desde el punto de verdad, no desde la celda: la foto de su cosecha se compara con donde la guarda.
    assert client.post("/entregas/perfil/distancia", json=lugar).json() == {"distancia_km": 2.0}
    assert client.post("/entregas/perfil/distancia", json={"latitud": 91, "longitud": 0}).status_code == 422


# ---------------------------------------------------------------- cuánto cobra, sin decir de dónde sale

def test_cuesta_lo_que_puso_en_el_tramo_y_donde_no_llega_no_sale(red, abierta):
    productor_id, usuario = _agricultor(red)
    assert [_cobra(productor_id, _a_km(km)) for km in (0.5, 9.9, 10.1, 24.9, 25.1, 80)] == [6, 6, 9, 9, 15, 15]
    _como("productor", usuario)
    red.productor = {"id": productor_id, "nombre": "Asociación de prueba"}
    assert client.put("/entregas/perfil", json=_perfil(precio_10km=0, precio_region=None), headers=CON_TOKEN).status_code == 200
    assert [_cobra(productor_id, _a_km(km)) for km in (5, 20, 30)] == [0, 9, None]  # «No llego» a toda la región
    _como("productor", usuario)
    assert client.put("/entregas/perfil", json=_perfil(entrega=False), headers=CON_TOKEN).status_code == 200
    assert _cobra(productor_id, _a_km(5)) is None


def test_la_respuesta_es_el_precio_y_nada_mas(red, abierta):
    productor_id, _ = _agricultor(red)
    _como("comprador")
    resp = _cotizar(_a_km(5)).json()
    assert set(resp) == {"agricultores", "destinos_que_quedan_hoy"} and resp["destinos_que_quedan_hoy"] == 2
    assert all(set(agricultor) == {"productor_id", "costo_envio"} for agricultor in resp["agricultores"])
    for rol in ("productor", "repartidor", "admin"):
        _como(rol)
        assert _cotizar(_a_km(5)).status_code == 403, rol


def test_se_mide_desde_una_celda_no_desde_el_punto():
    azar = random.Random(20261223)
    for _ in range(2000):
        latitud, longitud = azar.uniform(-15.2, -12.85), azar.uniform(-75.1, -73.0)
        centro = entregas.centro_de_la_celda(latitud, longitud)
        assert entregas.calcular_distancia_km(latitud, longitud, *centro) <= 2.13  # «hasta unos 2 km»
        assert entregas.centro_de_la_celda(*centro) == pytest.approx(centro)  # el centro es el de su propia celda
    # Dos casas del mismo barrio cobran igual en todas partes: desde fuera no se distinguen.
    vecino = (PUNTO[0] + 0.004, PUNTO[1] - 0.006)
    assert entregas.centro_de_la_celda(*PUNTO) == entregas.centro_de_la_celda(*vecino)


def test_un_comprador_consulta_hasta_tres_lugares_al_dia_y_los_de_ayer_se_borran(red, abierta, monkeypatch):
    productor_id, _ = _agricultor(red)
    comprador = _como("comprador")
    assert [_cotizar(_a_km(km)).json()["destinos_que_quedan_hoy"] for km in (5, 12, 40)] == [2, 1, 0]
    cuarto = _cotizar(_a_km(60))
    assert cuarto.status_code == 429 and "3 lugares de entrega" in cuarto.json()["detail"], cuarto.text
    # Los que ya consultó, y lo que está al lado, los puede seguir usando: aquí, para comprar.
    assert _cotizar(_a_km(12.3)).status_code == 200
    red.producto(productor_id)
    [producto_id] = red.productos
    assert client.post("/pedidos/cotizar", json=_carrito((producto_id, 2), destino=_a_km(40))).status_code == 200
    assert client.post("/pedidos/cotizar", json=_carrito((producto_id, 2), destino=_a_km(60))).status_code == 429
    assert client.post("/pedidos", json=_carrito((producto_id, 2), destino=_a_km(60))).status_code == 429
    assert red.enviado == []
    _como("comprador")  # otro comprador tiene los suyos
    assert _cotizar(_a_km(60)).status_code == 200
    _como("comprador", comprador)
    manana = entregas.hoy_en_peru() + timedelta(days=1)
    monkeypatch.setattr(entregas, "hoy_en_peru", lambda: manana)
    assert _cotizar(_a_km(60)).json()["destinos_que_quedan_hoy"] == 2
    dias = _con_db(lambda db: [d for (d,) in db.query(models.DestinoConsultado.dia).filter(models.DestinoConsultado.usuario_id == comprador)])
    assert dias == [manana]


def test_moviendose_de_a_poco_no_se_averigua_donde_cambia_el_precio(red, abierta):
    """El límite de un tramo dibuja un círculo alrededor del agricultor. Correr el marcador 100 metros no gasta otro lugar,
    pero tampoco dice nada nuevo: se responde con el lugar que ya había consultado."""
    productor_id, _ = _agricultor(red)
    _como("comprador")

    def precio(km):
        return {a["productor_id"]: a["costo_envio"] for a in _cotizar(_a_km(km)).json()["agricultores"]}[productor_id]

    assert precio(9.8) == 6
    assert [precio(km) for km in (9.95, 10.05, 10.2)] == [6, 6, 6]  # desde 10 km costaría 9
    [producto_id] = [red.producto(productor_id)]
    cotizado = client.post("/pedidos/cotizar", json=_carrito((producto_id, 2), destino=_a_km(10.2))).json()
    assert cotizado["costo_envio"] == 6
    assert _cobra(productor_id, _a_km(10.2)) == 9  # para quien lo consulta de entrada


def test_dos_consultas_a_la_vez_no_pasan_del_limite(red, abierta, monkeypatch):
    _agricultor(red)
    comprador = _como("comprador")
    assert [_cotizar(_a_km(km)).status_code for km in (5, 12)] == [200, 200]
    distancia = entregas.calcular_distancia_km

    def lenta(*puntos):
        time.sleep(0.2)  # entre mirar cuántos lleva y anotar el nuevo
        return distancia(*puntos)

    monkeypatch.setattr(entregas, "calcular_distancia_km", lenta)
    codigos = _a_la_vez(lambda: TestClient(main.app).post("/entregas/cotizar", json=_a_km(40)).status_code,
                        lambda: TestClient(main.app).post("/entregas/cotizar", json=_a_km(60)).status_code)
    assert sorted(codigos) == [200, 429]
    assert _con_db(lambda db: db.query(models.DestinoConsultado).filter(models.DestinoConsultado.usuario_id == comprador).count()) == 3


def test_fuera_de_ayacucho_no_hay_venta_directa_ni_se_gasta_un_lugar(red, abierta):
    productor_id, _ = _agricultor(red)
    comprador = _como("comprador")
    carrito = _carrito((red.producto(productor_id), 2))
    for destino in (IQUITOS, LIMA):  # a Lima sí se manda, pero todo sale del almacén
        for ruta, cuerpo in (("/entregas/cotizar", destino), ("/pedidos", {**carrito, **destino}),
                             ("/pedidos/cotizar", {**carrito, **destino})):
            resp = client.post(ruta, json=cuerpo)
            assert resp.status_code == 400 and "Ayacucho" in resp.json()["detail"], (ruta, resp.text)
    assert client.post("/pedidos", json={**carrito, "modalidad_envio": "agencia"}).status_code == 422
    assert _con_db(lambda db: db.query(models.DestinoConsultado).filter(models.DestinoConsultado.usuario_id == comprador).count()) == 0
    assert red.enviado == []


# ---------------------------------------------------------------- el pedido directo

def test_el_pedido_directo_cuesta_lo_cotizado_sale_de_su_oferta_y_pagos_sabe_de_quien_es(red, abierta, bandeja):
    productor_id, _ = _agricultor(red)
    # La otra parte de la cosecha todavía viaja al almacén: lo que entrega él ya se puede comprar.
    papa, haba = red.producto(productor_id, estado="en_transito", oferta=80), red.producto(productor_id, oferta=5)
    _como("comprador")
    carrito = _carrito((papa, 60), (haba, 5), destino=_a_km(12))
    cotizado = client.post("/pedidos/cotizar", json=carrito).json()
    # S/ 9 de su segundo tramo y el recargo por mayor de siempre: 65 kg, 40 de más, S/ 4.
    assert (cotizado["costo_envio_base"], cotizado["recargo_envio_peso"], cotizado["costo_envio"]) == (9, 4, 13)
    assert cotizado["tipo"] == "directo" and cotizado["productor_id"] == productor_id and cotizado["subtotal"] == 3250
    assert "distancia_km" not in cotizado

    resp = client.post("/pedidos", json=carrito)
    assert resp.status_code == 200, resp.text
    pedido = resp.json()
    assert (float(pedido["costo_envio"]), pedido["origen"], pedido["productor_id"]) == (13, "directo", productor_id)
    assert red.enviado == [("descontar-stock-lote", {"origen": "directo", "lineas": [
        {"producto_id": papa, "cantidad": 60}, {"producto_id": haba, "cantidad": 5}]})]
    [creado] = [m for m in bandeja("pedido_creado") if m["pedido_id"] == pedido["id"]]
    assert (creado["origen"], creado["productor_id"], creado["costo_envio"]) == ("directo", productor_id, 13.0)
    # Si el evento se atrasa, Pagos lo pide y recibe lo mismo.
    por_cobrar = client.get(f"/pedidos/interno/{pedido['id']}/para-cobrar", headers={"X-Servicio-Secreto": main.PAGOS_A_PEDIDOS_SECRETO})
    assert por_cobrar.json() == {clave: valor for clave, valor in creado.items() if clave != "evento_id"}


def test_uno_del_almacen_le_dice_a_pagos_que_es_del_almacen(red, bandeja):
    productor_id = str(uuid.uuid4())
    _como("comprador")
    pedido = client.post("/pedidos", json=_carrito((red.producto(productor_id), 2), origen="almacen")).json()
    [creado] = [m for m in bandeja("pedido_creado") if m["pedido_id"] == pedido["id"]]
    assert (creado["origen"], creado["productor_id"]) == ("almacen", None)


def test_lo_que_no_esta_en_su_oferta_no_se_compra_directo(red, abierta):
    productor_id, _ = _agricultor(red)
    _como("comprador")
    casos = [(red.producto(productor_id, oferta=None), 409, "ya no está en venta directa"),
             (red.producto(productor_id, estado="borrador"), 409, "ya no está en venta directa"),
             (red.producto(productor_id, precio=None), 409, "ya no está en venta directa"),
             (red.producto(productor_id, oferta=3, stock=900), 409, "Stock insuficiente"),  # lo del almacén no cuenta
             (red.producto(productor_id, precio=5.0), 400, "monto mínimo")]
    for producto_id, codigo, mensaje in casos:
        resp = client.post("/pedidos", json=_carrito((producto_id, 4)))
        assert resp.status_code == codigo and mensaje in resp.json()["detail"], resp.text
    # y al revés: lo que solo entrega él no se compra del almacén mientras el resto viaja
    en_camino = red.producto(productor_id, estado="en_transito")
    assert client.post("/pedidos", json=_carrito((en_camino, 4), origen="almacen")).status_code == 409
    assert red.enviado == []


def test_un_pedido_directo_es_de_un_solo_agricultor_y_solo_hasta_donde_llega(red, abierta):
    uno, _ = _agricultor(red, precio_region=None)
    otro, _ = _agricultor(red)
    _como("comprador")
    mezclado = client.post("/pedidos", json=_carrito((red.producto(uno), 2), (red.producto(otro), 2)))
    assert mezclado.status_code == 422 and "cada agricultor" in mezclado.json()["detail"], mezclado.text
    lejos = client.post("/pedidos", json=_carrito((red.producto(uno), 2), destino=_a_km(40)))
    assert lejos.status_code == 409 and lejos.json()["detail"] == entregas.NO_ENTREGA_AHI, lejos.text
    # Uno que nunca llenó su perfil: el mismo mensaje. El porqué es asunto del agricultor.
    sin_perfil = client.post("/pedidos", json=_carrito((red.producto(str(uuid.uuid4())), 2)))
    assert sin_perfil.status_code == 409 and sin_perfil.json()["detail"] == entregas.NO_ENTREGA_AHI
    assert red.enviado == []


def test_si_no_se_puede_guardar_lo_reservado_vuelve_a_su_oferta(red, abierta, monkeypatch):
    productor_id, _ = _agricultor(red)
    _como("comprador")
    carrito = _carrito((red.producto(productor_id), 2))

    def base_caida(*args, **kwargs):
        monkeypatch.setattr(main.Session, "commit", MagicMock(side_effect=RuntimeError("la base no responde")))

    monkeypatch.setattr(main, "registrar_evento", base_caida)
    assert client.post("/pedidos", json=carrito).status_code == 503
    assert [(ruta, cuerpo["origen"]) for ruta, cuerpo in red.enviado] == [
        ("descontar-stock-lote", "directo"), ("reponer-stock-lote", "directo")]


def test_volver_a_pedir_lo_mismo_retoma_el_pedido_aunque_el_mismo_haya_agotado_el_stock(red, abierta):
    """El comprador se lleva lo último, cierra la ventana de pago y vuelve a pulsar «Pagar»: antes le decía «Stock
    insuficiente», por lo que él mismo tenía reservado."""
    productor_id, _ = _agricultor(red)
    for origen in ("almacen", "directo"):
        _como("comprador")
        producto_id = red.producto(productor_id, oferta=2, stock=2)
        carrito = _carrito((producto_id, 2), origen=origen)
        primero = client.post("/pedidos", json=carrito)
        assert primero.status_code == 200, primero.text
        red.productos[producto_id].update(stock=0, oferta_directa=None)  # lo reservó él
        segundo = client.post("/pedidos", json=carrito)
        assert segundo.status_code == 200, (origen, segundo.text)
        assert segundo.json()["id"] == primero.json()["id"] and segundo.json()["reutilizado"] is True
    assert [ruta for ruta, _ in red.enviado] == ["descontar-stock-lote"] * 2  # uno por pedido: no se reservó otra vez


def test_lo_mismo_del_almacen_y_directo_son_dos_pedidos(red, abierta):
    productor_id, _ = _agricultor(red)
    _como("comprador")
    producto_id = red.producto(productor_id)
    directo = client.post("/pedidos", json=_carrito((producto_id, 2)))
    del_almacen = client.post("/pedidos", json=_carrito((producto_id, 2), origen="almacen"))
    assert directo.status_code == 200 and del_almacen.status_code == 409, del_almacen.text
    pendiente = del_almacen.json()["detail"]["pedido_pendiente"]
    assert (pendiente["id"], pendiente["origen"]) == (directo.json()["id"], "directo")


def test_a_transporte_no_se_le_da_la_distancia_de_uno_directo(red, abierta):
    productor_id, _ = _agricultor(red)
    resumen = client.get(f"/pedidos/interno/{_pedido(red, productor_id)}/resumen-entrega",
                         headers={"X-Servicio-Secreto": main.TRANSPORTE_A_PEDIDOS_SECRETO}).json()
    assert resumen["distancia_km"] is None and resumen["costo_envio"] == 6


def test_a_transporte_se_le_dice_la_cuenta_del_agricultor_solo_en_uno_directo(red, abierta):
    """Para avisarle a él. Su perfil puede cambiar de cuenta (otro dueño): vale la que lo lleva ahora."""
    productor_id, usuario = _agricultor(red)
    _agricultor(red)  # otro agricultor: no se confunden
    directo = _pedido(red, productor_id)
    _como("comprador")
    del_almacen = client.post("/pedidos", json=_carrito((red.producto(productor_id), 2), origen="almacen")).json()["id"]

    def leer(pedido_id):
        resp = client.get(f"/pedidos/interno/{pedido_id}", headers={"X-Servicio-Secreto": main.TRANSPORTE_A_PEDIDOS_SECRETO})
        assert resp.status_code == 200, resp.text
        return resp.json()

    pedido = leer(directo)
    assert (pedido["productor_usuario_id"], pedido["productor_id"], pedido["origen"]) == (usuario, productor_id, "directo")
    assert pedido["items"][0]["producto_nombre"] == "Papa nativa" and pedido["comprador_telefono"] == "987654321"
    assert "productor_usuario_id" not in leer(del_almacen)
    _con_db(lambda db: db.query(models.PerfilDeEntrega).filter(models.PerfilDeEntrega.productor_id == productor_id).delete())
    assert leer(directo)["productor_usuario_id"] is None  # sin perfil: no se inventa


# ---------------------------------------------------------------- lo que le toca entregar

def test_el_agricultor_ve_a_quien_entregar_solo_cuando_ya_se_pago(red, abierta):
    productor_id, usuario = _agricultor(red)
    otro, _ = _agricultor(red)
    pagado, entregado = _pedido(red, productor_id), _pedido(red, productor_id, estado="entregado")
    devuelto = _pedido(red, productor_id, estado="cancelado", motivo_cancelacion="Se devolvió", fecha_cancelacion=datetime.utcnow())
    sin_pagar = [_pedido(red, productor_id, estado=estado) for estado in ("pendiente", "en_revision", "cancelado")]
    de_otro = _pedido(red, otro)

    _como("productor", usuario)
    lista = {p["id"]: p for p in client.get("/entregas/pedidos").json()}
    assert set(lista) == {pagado, entregado, devuelto} and not set(lista) & {*sin_pagar, de_otro}
    contacto = {"comprador_nombre", "comprador_telefono", "destino_latitud", "destino_longitud"}
    for pedido_id in (pagado, entregado):
        assert lista[pedido_id]["comprador_nombre"] == "Rosa Quispe" and lista[pedido_id]["comprador_telefono"] == "987654321"
        assert all(lista[pedido_id][campo] is not None for campo in contacto)
    assert all(lista[devuelto][campo] is None for campo in contacto) and lista[devuelto]["motivo_cancelacion"] == "Se devolvió"
    assert lista[pagado]["items"][0]["producto_nombre"] == "Papa nativa" and lista[pagado]["costo_envio"] == 6
    # El pedido completo, por su id, le sigue cerrado (también el suyo).
    assert client.get(f"/pedidos/{pagado}", headers=CON_TOKEN).status_code == 403
    _como("productor")
    assert client.get("/entregas/pedidos").json() == []
    _como("comprador")
    assert client.get("/entregas/pedidos").status_code == 403


# ---------------------------------------------------------------- el dinero se devolvió

@pytest.mark.parametrize("estado", ["pendiente", "en_revision", "confirmado"])
def test_devolver_el_pago_cancela_el_pedido_con_su_motivo(red, abierta, estado):
    productor_id, _ = _agricultor(red)
    pedido_id, evento_id = _pedido(red, productor_id, estado=estado), uuid.uuid4()
    for _ in range(2):  # repetido, se aplica una vez
        _recibir(pedido_id, "pago_reembolsado", evento_id, plazo="confirmacion", motivo="El agricultor no confirmó el pedido a tiempo")
    pedido = _leer(pedido_id)
    assert (pedido.estado, pedido.motivo_cancelacion, pedido.plazo_vencido) == (
        "cancelado", "El agricultor no confirmó el pedido a tiempo", "confirmacion")
    assert abs(pedido.fecha_cancelacion - datetime.utcnow()) < timedelta(minutes=1)
    _recibir(pedido_id, "pago_confirmado")  # uno atrasado ya no lo revive
    assert _leer(pedido_id).estado == "cancelado"


def test_devolver_uno_del_almacen_lo_cancela_sin_plazo_y_al_que_ya_cancelo_el_admin_no_lo_toca(red):
    _como("comprador")
    ids = []
    for _ in range(2):
        _como("comprador")
        ids.append(client.post("/pedidos", json=_carrito((red.producto(str(uuid.uuid4())), 2), origen="almacen")).json()["id"])
    # La cancelación del admin que se cortó después de devolver: la termina el evento.
    _cambiar_pedido(ids[0], estado="confirmado")
    _recibir(ids[0], "pago_reembolsado", plazo=None, motivo="El camión no sale")
    cortado = _leer(ids[0])
    assert (cortado.estado, cortado.motivo_cancelacion, cortado.plazo_vencido) == ("cancelado", "El camión no sale", None)
    antes = datetime(2026, 12, 1, 10, 0)
    _cambiar_pedido(ids[1], estado="cancelado", motivo_cancelacion="Sin repartidor", fecha_cancelacion=antes)
    _recibir(ids[1], "pago_reembolsado", plazo=None, motivo="otro texto")
    ya_estaba = _leer(ids[1])
    assert (ya_estaba.motivo_cancelacion, ya_estaba.fecha_cancelacion) == ("Sin repartidor", antes)


def test_devolver_el_pago_de_uno_entregado_no_lo_cambia_y_deja_un_error(red, abierta, caplog):
    productor_id, _ = _agricultor(red)
    pedido_id = _pedido(red, productor_id, estado="entregado")
    with caplog.at_level("ERROR", logger="pedidos.rabbitmq_consumer"):
        _recibir(pedido_id, "pago_reembolsado", plazo="entrega", motivo="El agricultor no entregó el pedido a tiempo")
    pedido = _leer(pedido_id)
    assert (pedido.estado, pedido.plazo_vencido) == ("entregado", None) and "REVISAR" in caplog.text
    assert not _pausado(productor_id)


# ---------------------------------------------------------------- dos vencidos en 30 días y queda en pausa

def test_con_dos_plazos_vencidos_en_30_dias_sus_entregas_quedan_en_pausa(red, abierta, bandeja):
    productor_id, usuario = _agricultor(red)
    _se_le_vence(red, productor_id, plazo="confirmacion")
    assert not _pausado(productor_id) and _cobra(productor_id, _a_km(5)) == 6
    segundo = _pedido(red, productor_id)
    evento_id = uuid.uuid4()
    for _ in range(2):  # el mismo evento dos veces: un solo aviso
        _recibir(segundo, "pago_reembolsado", evento_id, plazo="entrega", motivo="El agricultor no entregó el pedido a tiempo")
    assert _pausado(productor_id)
    [aviso] = [m for m in bandeja("entregas_en_pausa") if m["productor_id"] == productor_id]
    assert {clave: valor for clave, valor in aviso.items() if clave != "evento_id"} == {
        "evento": "entregas_en_pausa", "productor_id": productor_id, "usuario_id": usuario,
        "productor_nombre": "Asociación de prueba", "vencidos": 2, "dias": 30}

    # No recibe pedidos nuevos: ni sale al consultar ni se le puede comprar.
    assert _cobra(productor_id, _a_km(5)) is None
    resp = client.post("/pedidos", json=_carrito((red.producto(productor_id), 2)))
    assert resp.status_code == 409 and resp.json()["detail"] == entregas.NO_ENTREGA_AHI
    # Él lo ve, y guardar otra vez su perfil no le quita la pausa.
    _como("productor", usuario)
    red.productor = {"id": productor_id, "nombre": "Asociación de prueba"}
    assert client.get("/entregas/perfil/estado").json() == {"entrega": True, "pausada": True}
    guardado = client.put("/entregas/perfil", json=_perfil(), headers=CON_TOKEN).json()
    assert (guardado["pausada"], guardado["vencidos"]) == (True, 2)


def test_no_cuentan_los_de_hace_mas_de_30_dias_ni_lo_que_cancelo_un_admin(red, abierta):
    productor_id, _ = _agricultor(red)
    _se_le_vence(red, productor_id, fecha_cancelacion=datetime.utcnow() - timedelta(days=30, minutes=5))
    for _ in range(2):
        _recibir(_pedido(red, productor_id), "pago_reembolsado", plazo=None, motivo="Lo pidió el comprador")
    _se_le_vence(red, productor_id)
    assert not _pausado(productor_id)
    _se_le_vence(red, productor_id)
    assert _pausado(productor_id)


def test_si_se_le_vencen_dos_a_la_vez_tambien_queda_en_pausa_con_un_solo_aviso(red, abierta, bandeja, monkeypatch):
    productor_id, _ = _agricultor(red)
    pedidos, contar = [_pedido(red, productor_id), _pedido(red, productor_id)], entregas.vencidos_de

    def lento(db, perfil):
        cuantos = contar(db, perfil)
        time.sleep(0.3)  # entre contarlos y confirmar: sin el candado, cada uno vería solo el suyo
        return cuantos

    monkeypatch.setattr(entregas, "vencidos_de", lento)
    _a_la_vez(*(lambda pedido_id=pedido_id: _recibir(pedido_id, "pago_reembolsado", plazo="entrega", motivo="A tiempo no")
                for pedido_id in pedidos))
    assert _pausado(productor_id)
    assert [m["vencidos"] for m in bandeja("entregas_en_pausa") if m["productor_id"] == productor_id] == [2]


def test_solo_un_admin_lo_reactiva_y_desde_ahi_se_vuelve_a_contar(red, abierta, bandeja):
    productor_id, usuario = _agricultor(red)
    normal, _ = _agricultor(red)
    _se_le_vence(red, productor_id)
    _se_le_vence(red, productor_id)
    ruta = f"/entregas/admin/agricultores/{productor_id}/reactivar"
    for rol in ("productor", "comprador", "repartidor"):
        _como(rol, usuario)
        assert client.post(ruta).status_code == 403 and client.get("/entregas/admin/agricultores").status_code == 403, rol
    admin = _como("admin")
    lista = client.get("/entregas/admin/agricultores").json()
    suyos = [a for a in lista if a["productor_id"] in (productor_id, normal)]
    assert [(a["productor_id"], a["pausada_en"] is not None, a["vencidos"]) for a in suyos] == [
        (productor_id, True, 2), (normal, False, 0)]  # primero los que esperan que los reactive

    for _ in range(2):  # repetirlo no manda otro aviso
        resp = client.post(ruta)
        assert resp.status_code == 200 and resp.json()["pausada_en"] is None and resp.json()["vencidos"] == 0, resp.text
    [aviso] = [m for m in bandeja("entregas_reactivadas") if m["productor_id"] == productor_id]
    assert aviso["usuario_id"] == usuario
    assert str(_con_db(lambda db: db.get(models.PerfilDeEntrega, uuid.UUID(productor_id)).reactivada_por)) == admin
    assert client.post(f"/entregas/admin/agricultores/{uuid.uuid4()}/reactivar").status_code == 404

    assert _cobra(productor_id, _a_km(5)) == 6
    _se_le_vence(red, productor_id)  # el tercero en 30 días, pero el primero desde que lo reactivaron
    assert not _pausado(productor_id)
    _se_le_vence(red, productor_id)
    assert _pausado(productor_id)


# ---------------------------------------------------------------- su punto de entrega no sale de su perfil

def test_el_punto_de_entrega_no_sale_en_ninguna_respuesta_evento_ni_log(red, abierta, bandeja, caplog):
    caplog.set_level(logging.DEBUG)
    productor_id, usuario = _agricultor(red)
    respuestas, lugar = [], {"latitud": -13.17, "longitud": -74.22}
    respuestas += [client.get("/entregas/perfil/estado"), client.post("/entregas/perfil/distancia", json=lugar)]
    _como("comprador")
    carrito = _carrito((red.producto(productor_id), 2))
    pedido = client.post("/pedidos", json=carrito)
    respuestas += [_cotizar(_a_km(5)), client.post("/pedidos/cotizar", json=carrito), pedido, client.post("/pedidos", json=carrito),
                   client.post("/pedidos", json=_carrito((red.producto(productor_id), 3))), client.get("/pedidos/mios"),
                   client.post("/pedidos", json=_carrito((red.producto(str(uuid.uuid4())), 2)))]
    for secreto, ruta in ((main.TRANSPORTE_A_PEDIDOS_SECRETO, ""), (main.TRANSPORTE_A_PEDIDOS_SECRETO, "/resumen-entrega"),
                          (main.PAGOS_A_PEDIDOS_SECRETO, "/para-cobrar")):
        respuestas.append(client.get(f"/pedidos/interno/{pedido.json()['id']}{ruta}", headers={"X-Servicio-Secreto": secreto}))
    _cambiar_pedido(pedido.json()["id"], estado="confirmado")
    _se_le_vence(red, productor_id)
    _se_le_vence(red, productor_id)
    _como("admin")
    respuestas += [client.get("/entregas/admin/agricultores"), client.get("/pedidos/admin/sin-entregar"),
                   client.get(f"/pedidos/{pedido.json()['id']}", headers=CON_TOKEN),
                   client.post(f"/entregas/admin/agricultores/{productor_id}/reactivar")]
    _como("productor", usuario)
    respuestas.append(client.get("/entregas/pedidos"))
    rastro = "\n".join([*(r.text for r in respuestas), *(json.dumps(m) for m in bandeja()), caplog.text, json.dumps(red.enviado),
                        *red.leido])
    assert len(bandeja()) >= 4 and productor_id in rastro
    assert [r.status_code for r in respuestas if r.status_code >= 500] == []
    assert not any(huella in rastro for huella in RASTROS_DEL_PUNTO)
    # Donde sí sale: su propio perfil.
    assert all(huella in client.get("/entregas/perfil").text for huella in RASTROS_DEL_PUNTO)


def test_ninguna_otra_respuesta_de_la_api_tiene_un_campo_para_el_punto():
    esquemas = main.app.openapi()["components"]["schemas"]
    con_punto = {nombre for nombre, esquema in esquemas.items() if any("punto" in campo for campo in esquema.get("properties", {}))}
    assert con_punto == {"PerfilDeEntregaDatos", "PerfilDeEntregaSalida"}


# ---------------------------------------------------------------- la base de antes

def test_la_migracion_agrega_el_indice_de_los_pedidos_directos_y_repetirla_no_molesta():
    def existe():
        with main.engine.connect() as conexion:
            return conexion.execute(text("SELECT to_regclass(:n) IS NOT NULL"), {"n": models.INDICE_DE_PEDIDOS_DIRECTOS}).scalar()

    with main.engine.begin() as conexion:
        conexion.execute(text(f"DROP INDEX IF EXISTS {models.INDICE_DE_PEDIDOS_DIRECTOS}"))
    assert not existe()
    assert migraciones.asegurar_indice_de_pedidos_directos(main.engine) is True and existe()
    assert migraciones.asegurar_indice_de_pedidos_directos(main.engine) is True


def test_un_pedido_de_antes_sin_origen_es_del_almacen(red):
    _como("comprador")
    carrito = _carrito((red.producto(str(uuid.uuid4())), 2), origen="almacen")
    pedido_id = client.post("/pedidos", json=carrito).json()["id"]
    _cambiar_pedido(pedido_id, origen=None)
    por_cobrar = client.get(f"/pedidos/interno/{pedido_id}/para-cobrar", headers={"X-Servicio-Secreto": main.PAGOS_A_PEDIDOS_SECRETO}).json()
    assert (por_cobrar["origen"], por_cobrar["productor_id"]) == ("almacen", None)
    assert client.post("/pedidos", json=carrito).json()["id"] == pedido_id  # y se retoma igual
