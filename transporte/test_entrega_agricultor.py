"""Lo que el agricultor le lleva él mismo al comprador (entrega_agricultor.py y sus rutas en main.py): el pedido directo («En
ChakraShop, lo entrego yo») y el pedido grande del almacén que ningún repartidor puede cargar.

La base es la Postgres de pruebas. Productores, Pedidos, Certificación y Pagos se reemplazan por una red falsa.
"""
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi import Header
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

import entrega_agricultor
import logica_certificacion
import logica_liquidacion_repartidor
import logica_repartidores
import main
import migraciones
import models
import rabbitmq_consumer
import trabajos
from comun.auth import security, verificar_token
from comun.conftest import bandeja  # noqa: F401 - es una fixture

client = TestClient(main.app)

FOTO = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(40)  # los primeros bytes de un JPEG de verdad
AL_ENTREGAR = {"latitud": "-13.158712", "longitud": "-74.223345"}
COMPRADOR = str(uuid.uuid4())
PRODUCTO = str(uuid.uuid4())


# ---------------------------------------------------------------- andamiaje

class Red:
    """Lo que contestan los otros servicios y lo que se les manda."""

    def __init__(self):
        self.productor_id, self.cuenta = str(uuid.uuid4()), str(uuid.uuid4())
        self.pedidos_caido, self.sin_cuenta, self.enviado, self.al_preguntar = False, False, [], None
        self.preguntas_a_pedidos = 0
        self.pagos = 200  # lo que contesta Pagos a una devolución; None: no contesta

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _responder(self, metodo, url, datos):
        return httpx.Response(200, json=datos, request=httpx.Request(metodo, url))

    def get(self, url, **kwargs):
        if url.endswith("/productores/me"):
            return self._responder("GET", url, {"id": self.productor_id})
        if "/productos/" in url:
            return self._responder("GET", url, {"productor_id": self.productor_id})
        assert "/pedidos/interno/" in url, url
        self.preguntas_a_pedidos += 1
        if self.pedidos_caido:
            raise httpx.ConnectError("Pedidos caído")
        if self.al_preguntar:
            self.al_preguntar()
        return self._responder("GET", url, {
            "id": url.rsplit("/", 1)[1], "usuario_id": COMPRADOR, "estado": "confirmado", "origen": "directo",
            "productor_id": self.productor_id, "productor_usuario_id": None if self.sin_cuenta else self.cuenta,
            "comprador_nombre": "Rosa Quispe", "comprador_telefono": "987654321", "destino_latitud": -13.1587,
            "destino_longitud": -74.2233, "costo_envio": 8.0, "peso_total_kg": 120.0, "requiere_vehiculo_grande": True,
            "items": [{"producto_id": PRODUCTO, "producto_nombre": "Papa nativa", "cantidad": 3, "unidad": None}]})

    def post(self, url, json=None, headers=None, **kwargs):
        self.enviado.append((url, json))
        if url.endswith("/devolver-por-plazo"):
            assert headers == {"X-Servicio-Secreto": logica_liquidacion_repartidor.TRANSPORTE_A_PAGOS_SECRETO}
            if self.pagos is None:
                raise httpx.ConnectError("Pagos caído")
            return httpx.Response(self.pagos, json={"estado": "reembolsado"}, request=httpx.Request("POST", url))
        return self._responder("POST", url, {"mensaje": "ok"})


@pytest.fixture(autouse=True)
def red(monkeypatch):
    simulada = Red()
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: simulada)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://minio/entrega.jpg")
    # La base se reusa entre corridas: lo que dejaron otras pruebas no se lleva los avisos ni a los repartidores de esta.
    _con_db(lambda db: (
        db.query(models.Envio).filter(models.Envio.estado.notin_(("entregado", "cancelado")))
          .update({"estado": "cancelado"}, synchronize_session=False),
        db.query(models.Repartidor).update({"estado_disponibilidad": "desconectado"}, synchronize_session=False)))
    yield simulada
    main.app.dependency_overrides.pop(verificar_token, None)
    main.app.dependency_overrides.pop(security, None)


def _con_db(hacer):
    db = main.SessionLocal(expire_on_commit=False)  # lo que devuelve se puede leer con la sesión ya cerrada
    try:
        resultado = hacer(db)
        db.commit()
        return resultado
    finally:
        db.close()


def _como(rol, sub=None):
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": str(sub or uuid.uuid4()), "rol": rol}
    main.app.dependency_overrides[security] = lambda: HTTPAuthorizationCredentials(scheme="Bearer", credentials="token")


def _pagar(red, pedido_id=None, **cambios):
    """Llega el pago_confirmado de un pedido directo. Devuelve el id del pedido."""
    pedido_id = str(pedido_id or uuid.uuid4())
    aviso = {"evento": "pago_confirmado", "pedido_id": pedido_id, "monto": "108.00", "origen": "directo",
             "productor_id": red.productor_id, "evento_id": str(uuid.uuid4()), **cambios}
    canal = MagicMock()
    rabbitmq_consumer._procesar_mensaje(canal, MagicMock(), None, json.dumps(aviso).encode())
    canal.basic_ack.assert_called_once()
    return pedido_id


def _envio(pedido_id) -> models.Envio:
    return _con_db(lambda db: db.query(models.Envio).filter(models.Envio.pedido_id == pedido_id).one())


def _cambiar(pedido_id, **valores):
    _con_db(lambda db: db.query(models.Envio).filter(models.Envio.pedido_id == pedido_id).update(valores))


def _del_almacen(red, **cambios) -> str:
    """Un pedido grande del almacén que ningún repartidor puede cargar: lo lleva el agricultor. Devuelve el id del pedido."""
    pedido_id = str(uuid.uuid4())
    datos = {"pedido_id": pedido_id, "estado": "pendiente_entrega_directa", "productor_id": red.productor_id,
             "pin_entrega": "4821", "modalidad_envio": "local", **cambios}
    _con_db(lambda db: db.add(models.Envio(**datos)))
    return pedido_id


def _hoy():
    return entrega_agricultor.dia_en_peru(datetime.utcnow())


def _confirmar(pedido_id, dia=None):
    return client.post(f"/envios/{_envio(pedido_id).id}/confirmar", json={"dia": (dia or _hoy()).isoformat()})


def _salir(pedido_id):
    return client.patch(f"/envios/{_envio(pedido_id).id}/estado", json={"estado": "en_camino"})


def _entregar(pedido_id, pin=None, foto=FOTO, **ubicacion):
    envio = _envio(pedido_id)
    return client.post(f"/envios/{envio.id}/entregar", data={"pin": pin or envio.pin_entrega, **ubicacion},
                       files={"foto": ("foto.jpg", foto, "image/jpeg")})


def _avisos(bandeja, pedido_id, tipo):
    return [a for a in bandeja(tipo) if a["pedido_id"] == pedido_id]


def _estados_avisados(bandeja, pedido_id):
    return [a["estado"] for a in _avisos(bandeja, pedido_id, "envio_actualizado")]


def _repartidor(capacidad=1000):
    return _con_db(lambda db: _nuevo(db, models.Repartidor(
        usuario_id=uuid.uuid4(), nombre="QA rep", dni="00000001", tipo_vehiculo="camioneta",
        capacidad_maxima_kg=capacidad, estado_disponibilidad="disponible")))


def _nuevo(db, fila):
    db.add(fila)
    db.commit()
    db.refresh(fila)
    return fila


def _a_la_vez(*tareas):
    """Las corre en hilos que arrancan juntos y devuelve lo que devolvió cada una."""
    juntos = threading.Barrier(len(tareas))

    def correr(tarea):
        juntos.wait(timeout=10)
        return tarea()

    with ThreadPoolExecutor(len(tareas)) as grupo:
        return list(grupo.map(correr, tareas))


# ---------------------------------------------------------------- nace con el pago

def test_el_pago_de_un_pedido_directo_crea_su_envio_y_le_avisa_al_agricultor(red, bandeja):
    repartidor = _repartidor()
    antes = datetime.utcnow()
    pedido_id = _pagar(red)

    envio = _envio(pedido_id)
    assert (envio.estado, envio.origen, str(envio.productor_id), envio.repartidor_id) == ("por_confirmar", "directo", red.productor_id, None)
    assert envio.pin_entrega.isdigit() and len(envio.pin_entrega) == 4
    assert abs(envio.confirmar_antes_de - antes - timedelta(hours=12)) < timedelta(minutes=1)
    assert abs(envio.entregar_antes_de - antes - timedelta(hours=48)) < timedelta(minutes=1)
    [aviso] = _avisos(bandeja, pedido_id, "pedido_por_entregar")
    assert {k: v for k, v in aviso.items() if k != "evento_id"} == {
        "evento": "pedido_por_entregar", "usuario_id": red.cuenta, "productor_id": red.productor_id, "pedido_id": pedido_id,
        "confirmar_antes_de": envio.confirmar_antes_de.isoformat(), "entregar_antes_de": envio.entregar_antes_de.isoformat(),
        "dia_entrega": None, "origen": "directo", "productos": ["Papa nativa"], "peso_total_kg": 120.0}

    # Nunca se le ofrece a un repartidor, por ninguno de los caminos que le buscan uno.
    def buscarle_repartidor(db):
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
        logica_repartidores.intentar_resolver_envio_huerfano(db)
        logica_repartidores.reofrecer_entregas_directas(db)
        logica_repartidores.pasar_propuestas_sin_respuesta(db)
        return db.query(models.Repartidor.estado_disponibilidad).filter(models.Repartidor.id == repartidor.id).scalar()

    assert _con_db(buscarle_repartidor) == "disponible"
    assert (_envio(pedido_id).estado, _envio(pedido_id).repartidor_id) == ("por_confirmar", None)


def test_el_mismo_pago_repetido_o_a_la_vez_crea_un_envio_y_avisa_una_vez(red, bandeja):
    pedido_id = str(uuid.uuid4())
    _a_la_vez(*[lambda: _pagar(red, pedido_id)] * 4)
    primero = _envio(pedido_id)  # uno solo
    _pagar(red, pedido_id)
    assert _envio(pedido_id).entregar_antes_de == primero.entregar_antes_de  # el repetido no le da más tiempo
    trabajos.una_pasada()
    assert len(_avisos(bandeja, pedido_id, "pedido_por_entregar")) == 1


def test_sin_decir_que_agricultor_lo_lleva_no_se_crea_nada(red):
    """El mensaje falla y termina en la cola de fallidos: a quién le toca no se adivina."""
    pedido_id = str(uuid.uuid4())
    aviso = {"evento": "pago_confirmado", "pedido_id": pedido_id, "origen": "directo"}
    canal = MagicMock()
    with pytest.raises(KeyError):
        rabbitmq_consumer._procesar_mensaje(canal, MagicMock(), None, json.dumps(aviso).encode())
    canal.basic_ack.assert_not_called()
    assert _con_db(lambda db: db.query(models.Envio).filter(models.Envio.pedido_id == pedido_id).count()) == 0


@pytest.mark.parametrize("falla", ["caido", "sin_cuenta"])
def test_si_pedidos_no_dice_su_cuenta_el_aviso_sale_en_la_pasada_siguiente_y_una_sola_vez(red, bandeja, falla):
    red.pedidos_caido, red.sin_cuenta = falla == "caido", falla == "sin_cuenta"
    pedido_id = _pagar(red)
    trabajos.una_pasada()
    assert _envio(pedido_id).estado == "por_confirmar" and _avisos(bandeja, pedido_id, "pedido_por_entregar") == []

    red.pedidos_caido = red.sin_cuenta = False
    juntas = threading.Barrier(2, timeout=5)
    red.al_preguntar = juntas.wait  # las dos réplicas llegan a preguntar por él antes de que una le avise
    _a_la_vez(trabajos.una_pasada, trabajos.una_pasada)
    red.al_preguntar = None
    trabajos.una_pasada()
    [aviso] = _avisos(bandeja, pedido_id, "pedido_por_entregar")
    assert aviso["usuario_id"] == red.cuenta and str(_envio(pedido_id).productor_usuario_id) == red.cuenta


def test_el_que_se_cancelo_antes_de_llegar_el_pago_no_nace_ni_se_avisa(red, bandeja):
    pedido_id = str(uuid.uuid4())
    _como("admin")
    assert client.post(f"/envios/pedido/{pedido_id}/cancelar").json()["estado"] == "cancelado"
    _pagar(red, pedido_id)
    trabajos.una_pasada()
    assert _envio(pedido_id).estado == "cancelado" and _avisos(bandeja, pedido_id, "pedido_por_entregar") == []


# ---------------------------------------------------------------- por confirmar -> confirmado con su día

def test_confirma_con_un_dia_dentro_de_las_48_horas_y_lo_puede_cambiar(red, bandeja):
    pedido_id = _pagar(red)
    ultimo = entrega_agricultor.dia_en_peru(_envio(pedido_id).entregar_antes_de)
    _como("productor")
    for fuera in (_hoy() - timedelta(days=1), ultimo + timedelta(days=1)):
        resp = _confirmar(pedido_id, fuera)
        assert resp.status_code == 422 and "Elige un día" in resp.json()["detail"], resp.text
    assert (_envio(pedido_id).estado, _envio(pedido_id).dia_entrega) == ("por_confirmar", None)

    for dia in (_hoy(), _hoy(), ultimo):  # repetir el mismo no avisa otra vez
        resp = _confirmar(pedido_id, dia)
        assert resp.status_code == 200, resp.text
        assert (resp.json()["estado"], resp.json()["dia_entrega"]) == ("confirmado", dia.isoformat())
    avisos = _avisos(bandeja, pedido_id, "envio_actualizado")
    assert [(a["estado"], a["dia_entrega"], a["productor_id"]) for a in avisos] == [
        ("confirmado", _hoy().isoformat(), red.productor_id), ("confirmado", ultimo.isoformat(), red.productor_id)]
    _como("comprador", COMPRADOR)
    visto = client.get(f"/envios/{pedido_id}").json()
    assert (visto["dia_entrega"], visto["origen"], visto["pin_entrega"]) == (ultimo.isoformat(), "directo", _envio(pedido_id).pin_entrega)


def test_con_el_plazo_de_entrega_pasado_ya_no_se_elige_dia(red):
    pedido_id = _pagar(red)
    _cambiar(pedido_id, entregar_antes_de=datetime.utcnow() - timedelta(days=1))
    _como("productor")
    resp = _confirmar(pedido_id)
    assert resp.status_code == 409 and "Ya pasó el plazo" in resp.json()["detail"]


def test_ya_en_camino_o_del_almacen_no_se_elige_dia(red):
    directo, grande = _pagar(red), _del_almacen(red)
    _como("productor")
    assert _confirmar(directo).status_code == 200 and _salir(directo).status_code == 200
    assert _confirmar(directo).status_code == 409
    assert _confirmar(grande).status_code == 409 and _envio(grande).estado == "pendiente_entrega_directa"


# ---------------------------------------------------------------- en camino -> entregado

def test_de_punta_a_punta_con_el_codigo_del_comprador_y_la_foto(red, bandeja):
    pedido_id = _pagar(red)
    _como("productor")
    for adelantarse in (_salir(pedido_id), _entregar(pedido_id)):
        assert adelantarse.status_code == 409 and "qué día" in adelantarse.json()["detail"]
    respuestas = [_confirmar(pedido_id), _salir(pedido_id), _salir(pedido_id), client.get("/envios/por-entregar"),
                  _entregar(pedido_id, **AL_ENTREGAR)]
    assert [r.status_code for r in respuestas] == [200] * 5, [r.text for r in respuestas]

    envio = _envio(pedido_id)
    assert (envio.estado, envio.foto_entrega_url) == ("entregado", "http://minio/entrega.jpg")
    assert (envio.entrega_latitud, envio.entrega_longitud) == (AL_ENTREGAR["latitud"], AL_ENTREGAR["longitud"])
    assert _estados_avisados(bandeja, pedido_id) == ["confirmado", "en_camino", "entregado"]
    assert _avisos(bandeja, pedido_id, "envio_actualizado")[-1]["productor_id"] == red.productor_id  # a él se le paga
    # Él nunca ve el código: ni en la lista, ni en ninguna respuesta.
    assert all("pin" not in r.text.lower() and f'"{envio.pin_entrega}"' not in r.text for r in respuestas)
    assert _entregar(pedido_id).status_code == 409  # una sola vez


def test_se_puede_entregar_sin_haber_marcado_que_salio(red):
    pedido_id = _pagar(red)
    _como("productor")
    assert _confirmar(pedido_id).status_code == 200 and _entregar(pedido_id).json()["estado"] == "entregado"


@pytest.mark.parametrize("ubicacion", [
    {}, {"latitud": "-13.15"}, {"longitud": "-74.22"}, {"latitud": "", "longitud": ""}, {"latitud": "hola", "longitud": "-74.22"},
    {"latitud": "NaN", "longitud": "-74.22"}, {"latitud": "-13.15", "longitud": "inf"}, {"latitud": "-130", "longitud": "-74.22"},
])
def test_la_ubicacion_nunca_bloquea_la_entrega(red, ubicacion):
    pedido_id = _pagar(red)
    _como("productor")
    _confirmar(pedido_id)
    resp = _entregar(pedido_id, **ubicacion)
    assert resp.status_code == 200, resp.text
    assert (_envio(pedido_id).entrega_latitud, _envio(pedido_id).entrega_longitud) == (None, None)


def test_donde_estaba_al_entregar_solo_lo_ve_el_admin(red, bandeja):
    """Puede ser su casa: ni el comprador ni un aviso llevan ese punto."""
    pedido_id = _pagar(red)
    _como("productor")
    _confirmar(pedido_id)
    assert _entregar(pedido_id, **AL_ENTREGAR).status_code == 200
    _como("comprador", COMPRADOR)
    del_comprador = client.get(f"/envios/{pedido_id}")
    assert del_comprador.json()["foto_entrega_url"] and del_comprador.json()["entrega_latitud"] is None
    avisos = json.dumps(_avisos(bandeja, pedido_id, "envio_actualizado"))
    assert "158712" not in del_comprador.text + avisos and "223345" not in del_comprador.text + avisos
    _como("admin")
    assert client.get(f"/envios/{pedido_id}").json()["entrega_latitud"] == AL_ENTREGAR["latitud"]


@pytest.mark.parametrize("hacer_pedido", [_pagar, _del_almacen])
def test_el_codigo_equivocado_no_entrega_y_a_los_cinco_se_bloquea(red, hacer_pedido):
    pedido_id = hacer_pedido(red)
    malo = "0000" if _envio(pedido_id).pin_entrega != "0000" else "1111"
    _como("productor")
    if hacer_pedido is _pagar:
        _confirmar(pedido_id)
    assert _entregar(pedido_id, foto=b"esto no es una foto").status_code in (415, 422)  # no gasta un intento
    respuestas = [_entregar(pedido_id, malo).status_code for _ in range(main.MAX_INTENTOS_PIN)]
    assert respuestas == [400] * (main.MAX_INTENTOS_PIN - 1) + [429]
    assert _entregar(pedido_id).status_code == 429  # ni el correcto, hasta que pase el bloqueo
    _cambiar(pedido_id, pin_bloqueado_hasta=datetime.utcnow() - timedelta(seconds=1))
    assert _entregar(pedido_id).json()["estado"] == "entregado"


# ---------------------------------------------------------------- quién puede y qué se ve

def test_solo_lo_mueve_el_agricultor_a_quien_le_toca(red):
    pedido_id, repartidor = _pagar(red), _repartidor()
    for rol, sub, esperado in (("productor", None, 403), ("repartidor", repartidor.usuario_id, 403), ("comprador", COMPRADOR, 403)):
        red.productor_id = str(uuid.uuid4())  # otro agricultor
        _como(rol, sub)
        for hacer in (_confirmar, _salir, _entregar):
            assert hacer(pedido_id).status_code == esperado, (rol, hacer.__name__)
    envio = _envio(pedido_id)
    assert (envio.estado, envio.pin_intentos_fallidos) == ("por_confirmar", None)


def test_no_hay_mapa_en_vivo_de_lo_que_lleva_el_agricultor(red):
    for pedido_id in (_pagar(red), _del_almacen(red)):
        _cambiar(pedido_id, estado="en_camino")
        for rol, sub in (("comprador", COMPRADOR), ("admin", None)):
            _como(rol, sub)
            ruta = client.get(f"/envios/{_envio(pedido_id).id}/ruta").json()
            assert set(ruta) == {"disponible", "mensaje"} and ruta["disponible"] is False and "propio agricultor" in ruta["mensaje"]


def test_su_lista_trae_lo_que_le_toca_llevar_con_a_quien_y_donde(red):
    directo, grande = _pagar(red), _del_almacen(red)
    urgente = _pagar(red)
    _cambiar(urgente, entregar_antes_de=datetime.utcnow() + timedelta(hours=3))
    for estado in ("entregado", "cancelado"):
        _cambiar(_pagar(red), estado=estado)
    mio = red.productor_id
    red.productor_id = str(uuid.uuid4())
    de_otro = _pagar(red)
    red.productor_id = mio

    _como("productor")
    resp = client.get("/envios/por-entregar")
    lista = resp.json()
    assert [e["pedido_id"] for e in lista] == [urgente, directo, grande] and de_otro not in resp.text
    assert "pin" not in resp.text.lower()
    assert lista[0]["pedido"] == {
        "comprador_nombre": "Rosa Quispe", "comprador_telefono": "987654321", "destino_latitud": -13.1587,
        "destino_longitud": -74.2233, "costo_envio": 8.0, "peso_total_kg": 120.0,
        "items": [{"producto_id": PRODUCTO, "producto_nombre": "Papa nativa", "cantidad": 3.0, "unidad": None}]}
    red.pedidos_caido = True  # la lista sale igual, sin esos datos
    assert [(e["pedido_id"], e["pedido"]) for e in client.get("/envios/por-entregar").json()] == [
        (urgente, None), (directo, None), (grande, None)]
    for rol in ("comprador", "repartidor", "admin"):
        _como(rol)
        assert client.get("/envios/por-entregar").status_code == 403


# ---------------------------------------------------------------- cancelar

@pytest.mark.parametrize("estado", ["por_confirmar", "confirmado"])
def test_el_admin_lo_cancela_mientras_no_haya_salido_y_se_le_avisa_al_agricultor(red, bandeja, estado):
    pedido_id = _pagar(red)
    _cambiar(pedido_id, estado=estado, dia_entrega=_hoy() if estado == "confirmado" else None)
    _como("admin")
    for _ in range(2):  # repetirlo no avisa otra vez
        assert client.post(f"/envios/pedido/{pedido_id}/cancelar").json()["estado"] == "cancelado"
    [aviso] = _avisos(bandeja, pedido_id, "entrega_cancelada")
    assert (aviso["plazo"], aviso["usuario_id"]) == (None, red.cuenta)
    trabajos.una_pasada()
    assert _devoluciones(red, pedido_id) == []  # el dinero lo devuelve la cancelación del admin, no un plazo
    _como("productor")
    for hacer in (_confirmar, _salir, _entregar):
        resp = hacer(pedido_id)
        assert resp.status_code == 409 and "se canceló" in resp.json()["detail"], resp.text
    assert client.get("/envios/por-entregar").json() == []


def test_en_camino_ya_no_lo_cancela_el_admin(red):
    pedido_id = _pagar(red)
    _cambiar(pedido_id, estado="en_camino")
    _como("admin")
    assert client.post(f"/envios/pedido/{pedido_id}/cancelar").status_code == 409


def _segun_la_cabecera(x_prueba_rol: str = Header(None)):
    return {"sub": str(uuid.uuid4()), "rol": x_prueba_rol}


def test_entregar_y_cancelar_a_la_vez_solo_gana_uno(red, bandeja):
    for _ in range(5):
        pedido_id = _pagar(red)
        _cambiar(pedido_id, estado="confirmado", dia_entrega=_hoy())
        envio = _envio(pedido_id)
        _como("productor")
        main.app.dependency_overrides[verificar_token] = _segun_la_cabecera
        entregado, cancelado = _a_la_vez(
            lambda: client.post(f"/envios/{envio.id}/entregar", data={"pin": envio.pin_entrega}, headers={"X-Prueba-Rol": "productor"},
                                files={"foto": ("foto.jpg", FOTO, "image/jpeg")}).status_code,
            lambda: client.post(f"/envios/pedido/{pedido_id}/cancelar", headers={"X-Prueba-Rol": "admin"}).status_code)
        assert sorted((entregado, cancelado)) == [200, 409]
        assert _envio(pedido_id).estado == ("entregado" if entregado == 200 else "cancelado")
        assert _estados_avisados(bandeja, pedido_id) == (["entregado"] if entregado == 200 else [])


# ---------------------------------------------------------------- los plazos

PASADO = timedelta(seconds=-1)


def _con_plazos(red, estado="por_confirmar", confirmar=timedelta(hours=12), entregar=timedelta(hours=48), con_prorroga=False) -> str:
    """Un pedido directo en ese estado al que le falta ese tiempo para cada plazo. con_prorroga: ya tuvo la suya."""
    pedido_id, ahora = _pagar(red), datetime.utcnow()
    _cambiar(pedido_id, estado=estado, confirmar_antes_de=ahora + confirmar, entregar_antes_de=ahora + entregar,
             dia_entrega=None if estado == "por_confirmar" else _hoy(), **({"prorroga_en": ahora} if con_prorroga else {}))
    return pedido_id


def _devoluciones(red, pedido_id):
    """Lo que se le pidió a Pagos que devuelva de ese pedido."""
    return [datos for url, datos in red.enviado if url.endswith(f"/pagos/interno/{pedido_id}/devolver-por-plazo")]


def _mas_lento(monkeypatch, modulo, nombre, segundos=0.05):
    """Para que lo que corre a la vez llegue mientras este tiene la fila tomada."""
    original = getattr(modulo, nombre)

    def lento(*args, **kwargs):
        time.sleep(segundos)
        return original(*args, **kwargs)

    monkeypatch.setattr(modulo, nombre, lento)


@pytest.mark.parametrize("estado, vence, plazo", [
    ("por_confirmar", {"confirmar": PASADO}, "confirmacion"),
    ("confirmado", {"confirmar": PASADO, "entregar": PASADO}, "entrega"),
    ("en_camino", {"confirmar": PASADO, "entregar": PASADO, "con_prorroga": True}, "entrega"),
])
def test_el_plazo_que_vence_cancela_avisa_y_devuelve_una_sola_vez(red, bandeja, estado, vence, plazo):
    vencido = _con_plazos(red, estado, **vence)
    a_tiempo = _con_plazos(red, estado, confirmar=PASADO if estado != "por_confirmar" else timedelta(hours=12))
    for _ in range(3):
        trabajos.una_pasada()
    envio = _envio(vencido)
    assert (envio.estado, envio.plazo_vencido) == ("cancelado", plazo) and envio.devuelto_en
    [aviso] = _avisos(bandeja, vencido, "entrega_cancelada")
    assert (aviso["plazo"], aviso["usuario_id"], aviso["productor_id"]) == (plazo, red.cuenta, red.productor_id)
    assert _devoluciones(red, vencido) == [{"plazo": plazo}]
    assert (_envio(a_tiempo).estado, _devoluciones(red, a_tiempo), _avisos(bandeja, a_tiempo, "entrega_cancelada")) == (estado, [], [])
    _como("productor")
    for hacer in (_confirmar, _salir, _entregar):
        resp = hacer(vencido)
        assert resp.status_code == 409 and "se canceló" in resp.json()["detail"], resp.text


def test_lo_entregado_lo_cancelado_y_lo_del_almacen_no_vencen(red):
    estados = {_con_plazos(red, estado, confirmar=PASADO, entregar=PASADO): estado for estado in ("entregado", "cancelado")}
    estados |= {_del_almacen(red, estado=estado): estado for estado in ("pendiente_entrega_directa", "en_camino")}
    red.enviado.clear()
    trabajos.una_pasada()
    assert {pedido_id: _envio(pedido_id).estado for pedido_id in estados} == estados and red.enviado == []


def test_tres_replicas_a_la_vez_no_cancelan_ni_avisan_ni_devuelven_dos_veces(red, bandeja, monkeypatch):
    vencidos = [_con_plazos(red, "confirmado", entregar=PASADO) for _ in range(5)]
    por_vencer = [_con_plazos(red, confirmar=timedelta(hours=1)) for _ in range(5)]
    _mas_lento(monkeypatch, entrega_agricultor, "registrar_evento")
    _mas_lento(monkeypatch, entrega_agricultor, "_pedir_la_devolucion")
    for _ in range(2):
        _a_la_vez(*[trabajos.una_pasada] * 3)
    for pedido_id in vencidos:
        assert (_envio(pedido_id).estado, len(_avisos(bandeja, pedido_id, "entrega_cancelada"))) == ("cancelado", 1)
        assert _devoluciones(red, pedido_id) == [{"plazo": "entrega"}] and _envio(pedido_id).devuelto_en
    for pedido_id in por_vencer:
        assert (_envio(pedido_id).estado, len(_avisos(bandeja, pedido_id, "entrega_por_vencer"))) == ("por_confirmar", 1)


def test_si_a_las_48_horas_ya_va_en_camino_tiene_3_horas_mas_una_sola_vez(red, bandeja):
    pedido_id = _con_plazos(red, "en_camino", confirmar=PASADO, entregar=PASADO)
    assert _con_db(entrega_agricultor.vencer_plazos) == 0  # aunque falle el paso que da la prórroga, no se cancela sin ella
    for _ in range(3):
        trabajos.una_pasada()
    envio = _envio(pedido_id)
    assert (envio.estado, envio.plazo_vencido, _devoluciones(red, pedido_id)) == ("en_camino", None, [])
    # Desde ahora, no desde que venció: si el trabajo estuvo parado, no se le da una hora que ya pasó.
    assert abs(envio.entregar_antes_de - datetime.utcnow() - timedelta(hours=3)) < timedelta(seconds=30)
    [al_agricultor] = _avisos(bandeja, pedido_id, "entrega_prorrogada")
    [al_comprador] = _avisos(bandeja, pedido_id, "entrega_demorada")
    hasta = envio.entregar_antes_de.isoformat()
    assert (al_agricultor["usuario_id"], al_agricultor["entregar_antes_de"]) == (red.cuenta, hasta)
    assert {k: v for k, v in al_comprador.items() if k not in ("evento", "evento_id")} == {"pedido_id": pedido_id, "entregar_antes_de": hasta}

    _cambiar(pedido_id, entregar_antes_de=datetime.utcnow() + timedelta(hours=1))
    trabajos.una_pasada()
    assert _avisos(bandeja, pedido_id, "entrega_por_vencer") == []  # ya sabe hasta qué hora tiene
    _cambiar(pedido_id, entregar_antes_de=datetime.utcnow() + PASADO)
    for _ in range(2):
        trabajos.una_pasada()
    assert (_envio(pedido_id).estado, _envio(pedido_id).plazo_vencido) == ("cancelado", "entrega")
    assert _devoluciones(red, pedido_id) == [{"plazo": "entrega"}]
    assert [len(_avisos(bandeja, pedido_id, tipo)) for tipo in ("entrega_prorrogada", "entrega_demorada", "entrega_cancelada")] == [1, 1, 1]


def test_en_la_prorroga_lo_entrega_como_siempre(red, bandeja):
    pedido_id = _con_plazos(red, "en_camino", confirmar=PASADO, entregar=PASADO)
    trabajos.una_pasada()
    _como("productor")
    assert [e["pedido_id"] for e in client.get("/envios/por-entregar").json()] == [pedido_id]
    assert _entregar(pedido_id).status_code == 200
    _cambiar(pedido_id, entregar_antes_de=datetime.utcnow() + PASADO)
    trabajos.una_pasada()
    assert (_envio(pedido_id).estado, _devoluciones(red, pedido_id)) == ("entregado", [])
    assert _avisos(bandeja, pedido_id, "entrega_cancelada") == []


def test_la_prorroga_la_ve_el_comprador_aunque_no_se_sepa_la_cuenta_del_agricultor(red, bandeja):
    red.pedidos_caido = True
    pedido_id = _con_plazos(red, "en_camino", confirmar=PASADO, entregar=PASADO)
    trabajos.una_pasada()
    assert _envio(pedido_id).estado == "en_camino" and len(_avisos(bandeja, pedido_id, "entrega_demorada")) == 1
    assert _avisos(bandeja, pedido_id, "entrega_prorrogada") == []


def test_tres_replicas_a_la_vez_dan_una_sola_prorroga(red, bandeja, monkeypatch):
    pedidos = [_con_plazos(red, "en_camino", confirmar=PASADO, entregar=PASADO) for _ in range(5)]
    _mas_lento(monkeypatch, entrega_agricultor, "registrar_evento")
    for _ in range(2):
        _a_la_vez(*[trabajos.una_pasada] * 3)
    for pedido_id in pedidos:
        assert _envio(pedido_id).estado == "en_camino"
        assert [len(_avisos(bandeja, pedido_id, tipo)) for tipo in ("entrega_prorrogada", "entrega_demorada", "entrega_cancelada")] == [1, 1, 0]


@pytest.mark.parametrize("contesta", [None, 500, 409])
def test_si_pagos_no_devuelve_se_reintenta_sin_cancelar_ni_avisar_otra_vez(red, bandeja, contesta):
    pedidos, red.pagos = [_con_plazos(red, confirmar=PASADO) for _ in range(2)], contesta
    trabajos.una_pasada()
    intentos = [len(_devoluciones(red, pedido_id)) for pedido_id in pedidos]
    assert intentos == ([1, 0] if contesta is None else [1, 1])  # si no contesta, no insiste con los demás
    trabajos.una_pasada()
    assert [len(_devoluciones(red, pedido_id)) for pedido_id in pedidos] == [1, 1]  # deja pasar un rato entre intentos
    assert [(_envio(p).estado, _envio(p).devuelto_en) for p in pedidos] == [("cancelado", None)] * 2

    red.pagos = 202  # la dejó a medias: la termina Pagos
    for pedido_id in pedidos:
        _cambiar(pedido_id, devolucion_intentada_en=datetime.utcnow() - entrega_agricultor.ENTRE_DEVOLUCIONES)
    for _ in range(2):
        trabajos.una_pasada()
    for pedido_id in pedidos:
        assert len(_devoluciones(red, pedido_id)) == 2 and _envio(pedido_id).devuelto_en
        assert len(_avisos(bandeja, pedido_id, "entrega_cancelada")) == 1


@pytest.mark.parametrize("primero", ["el agricultor", "el plazo"])
def test_entregar_y_vencer_a_la_vez_solo_gana_uno(red, bandeja, monkeypatch, primero):
    pedido_id = _con_plazos(red, "en_camino", confirmar=PASADO, entregar=PASADO, con_prorroga=True)
    _como("productor")
    # El que gana tiene la fila tomada cuando llega el otro.
    _mas_lento(monkeypatch, *((main, "subir_foto_entrega") if primero == "el agricultor" else (entrega_agricultor, "registrar_evento")), 0.4)

    def despues(hacer):
        time.sleep(0.2)
        return hacer()

    entregar, vencer = lambda: _entregar(pedido_id).status_code, trabajos.una_pasada
    if primero == "el agricultor":
        respuesta, _ = _a_la_vez(entregar, lambda: despues(vencer))
    else:
        _, respuesta = _a_la_vez(vencer, lambda: despues(entregar))
    trabajos.una_pasada()
    gano = primero == "el agricultor"
    assert (respuesta, _envio(pedido_id).estado) == ((200, "entregado") if gano else (409, "cancelado"))
    assert _devoluciones(red, pedido_id) == ([] if gano else [{"plazo": "entrega"}])
    assert _estados_avisados(bandeja, pedido_id) == (["entregado"] if gano else [])
    assert len(_avisos(bandeja, pedido_id, "entrega_cancelada")) == (0 if gano else 1)


@pytest.mark.parametrize("estado, plazo, cual", [
    ("por_confirmar", "confirmacion", "confirmar"), ("confirmado", "entrega", "entregar"), ("en_camino", "entrega", "entregar")])
def test_dos_horas_antes_se_le_avisa_que_el_plazo_vence_una_sola_vez(red, bandeja, estado, plazo, cual):
    por_vencer = _con_plazos(red, estado, **{cual: timedelta(minutes=119)})
    todavia_no = _con_plazos(red, estado, **{cual: timedelta(minutes=121)})
    for _ in range(3):
        trabajos.una_pasada()
    [aviso] = _avisos(bandeja, por_vencer, "entrega_por_vencer")
    envio = _envio(por_vencer)
    assert (aviso["plazo"], aviso["vence_en"]) == (plazo, getattr(envio, f"{cual}_antes_de").isoformat())
    assert (aviso["usuario_id"], aviso["estado"], envio.estado) == (red.cuenta, estado, estado)
    assert _avisos(bandeja, todavia_no, "entrega_por_vencer") == []


def test_sin_saber_su_cuenta_no_se_le_avisa_pero_el_plazo_vence_igual(red, bandeja):
    """Pedidos no contestó nunca: el comprador recupera su dinero igual."""
    red.pedidos_caido = True
    por_vencer, vencido = _con_plazos(red, confirmar=timedelta(hours=1)), _con_plazos(red, confirmar=PASADO)
    trabajos.una_pasada()
    assert _avisos(bandeja, por_vencer, "entrega_por_vencer") == _avisos(bandeja, vencido, "entrega_cancelada") == []
    assert _envio(vencido).estado == "cancelado" and _devoluciones(red, vencido) == [{"plazo": "confirmacion"}]
    red.pedidos_caido = False
    for _ in range(2):
        trabajos.una_pasada()
    # Cuando se sabe, le llegan los dos avisos: el pedido y que está por vencer.
    assert [len(_avisos(bandeja, por_vencer, tipo)) for tipo in ("pedido_por_entregar", "entrega_por_vencer")] == [1, 1]


# ---------------------------------------------------------------- el pedido grande del almacén

def test_el_grande_del_almacen_ya_no_se_cierra_sin_codigo_ni_foto(red, bandeja):
    pedido_id = _del_almacen(red)
    _como("productor")
    assert client.patch(f"/envios/{_envio(pedido_id).id}/estado", json={"estado": "entregado"}).status_code == 400
    assert _envio(pedido_id).estado == "pendiente_entrega_directa"
    assert _entregar(pedido_id, **AL_ENTREGAR).status_code == 200
    [aviso] = _avisos(bandeja, pedido_id, "envio_actualizado")
    assert (aviso["estado"], aviso["productor_id"], aviso["dia_entrega"]) == ("entregado", red.productor_id, None)


def _entra_a_su_panel(red) -> list:
    """Mira lo que le toca llevar, con su sesión. Devuelve los pedidos que ve."""
    _como("productor", red.cuenta)
    return [envio["pedido_id"] for envio in client.get("/envios/por-entregar").json()]


def _grande_pagado(red) -> str:
    """Un pedido del almacén recién pagado que ningún vehículo puede cargar. Devuelve el id del pedido."""
    pedido_id = str(uuid.uuid4())
    rabbitmq_consumer.crear_envio_si_falta(pedido_id)
    return pedido_id


def test_el_grande_se_le_avisa_una_sola_vez_y_el_comprador_sabe_quien_se_lo_lleva(red, bandeja):
    _entra_a_su_panel(red)  # desde que entra a su panel se sabe cuál es su cuenta
    _repartidor(capacidad=30)
    pedido_id = _grande_pagado(red)
    assert _envio(pedido_id).estado == "pendiente_entrega_directa"
    [al_comprador] = _avisos(bandeja, pedido_id, "envio_actualizado")
    assert (al_comprador["estado"], al_comprador["productor_id"]) == ("pendiente_entrega_directa", red.productor_id)
    for _ in range(2):
        trabajos.una_pasada()
    [aviso] = _avisos(bandeja, pedido_id, "pedido_por_entregar")
    assert {k: v for k, v in aviso.items() if k != "evento_id"} == {
        "evento": "pedido_por_entregar", "usuario_id": red.cuenta, "productor_id": red.productor_id, "pedido_id": pedido_id,
        "confirmar_antes_de": None, "entregar_antes_de": None, "dia_entrega": None, "origen": "almacen",
        "productos": ["Papa nativa"], "peso_total_kg": 120.0}
    assert len(_avisos(bandeja, pedido_id, "envio_actualizado")) == 1


def test_el_grande_de_un_agricultor_sin_cuenta_conocida_espera_a_que_entre_a_su_panel(red, bandeja):
    pedido_id = _grande_pagado(red)
    red.preguntas_a_pedidos = 0
    trabajos.una_pasada()
    assert _avisos(bandeja, pedido_id, "pedido_por_entregar") == [] and red.preguntas_a_pedidos == 0  # ni lo pregunta
    assert _entra_a_su_panel(red) == [pedido_id]
    for _ in range(2):
        trabajos.una_pasada()
    assert [a["usuario_id"] for a in _avisos(bandeja, pedido_id, "pedido_por_entregar")] == [red.cuenta]


def test_tres_replicas_a_la_vez_avisan_el_grande_una_sola_vez(red, bandeja, monkeypatch):
    _entra_a_su_panel(red)
    pedido_id = _grande_pagado(red)
    _mas_lento(monkeypatch, entrega_agricultor, "registrar_evento")
    _a_la_vez(*[trabajos.una_pasada] * 3)
    assert len(_avisos(bandeja, pedido_id, "pedido_por_entregar")) == 1


def test_si_lo_toma_un_repartidor_se_le_dice_que_ya_no_lo_lleve_y_si_vuelve_a_tocarle_tambien(red, bandeja):
    _entra_a_su_panel(red)
    pedido_id, sin_avisar = _grande_pagado(red), _del_almacen(red, productor_id=uuid.uuid4())
    trabajos.una_pasada()
    _con_db(logica_repartidores.reofrecer_entregas_directas)
    assert _avisos(bandeja, pedido_id, "entrega_a_un_repartidor") == []  # no hay quién: sigue siendo suyo

    repartidor, otro = _repartidor(), _repartidor()
    _con_db(logica_repartidores.reofrecer_entregas_directas)
    assert {_envio(p).estado for p in (pedido_id, sin_avisar)} == {"propuesto"}
    [aviso] = _avisos(bandeja, pedido_id, "entrega_a_un_repartidor")
    assert {k: v for k, v in aviso.items() if k not in ("evento", "evento_id")} == {"usuario_id": red.cuenta, "pedido_id": pedido_id}
    assert _avisos(bandeja, sin_avisar, "entrega_a_un_repartidor") == []  # nunca supo que le tocaba

    while (envio := _envio(pedido_id)).estado == "propuesto":  # lo rechazan todos: le vuelve a tocar
        _como("repartidor", next(r.usuario_id for r in (repartidor, otro) if r.id == envio.repartidor_id))
        assert client.post(f"/envios/{envio.id}/rechazar").status_code == 200
    assert _envio(pedido_id).estado == "pendiente_entrega_directa"
    trabajos.una_pasada()
    assert len(_avisos(bandeja, pedido_id, "pedido_por_entregar")) == 2
    assert len(_avisos(bandeja, pedido_id, "entrega_a_un_repartidor")) == 1
    assert _estados_avisados(bandeja, pedido_id) == ["pendiente_entrega_directa"]  # al comprador no se le repite


def test_si_el_admin_cancela_el_grande_el_agricultor_se_entera(red, bandeja):
    _entra_a_su_panel(red)
    pedido_id = _grande_pagado(red)
    trabajos.una_pasada()
    _como("admin")
    for _ in range(2):
        assert client.post(f"/envios/pedido/{pedido_id}/cancelar").json()["estado"] == "cancelado"
    [aviso] = _avisos(bandeja, pedido_id, "entrega_cancelada")
    assert (aviso["usuario_id"], aviso["plazo"], aviso["entregar_antes_de"]) == (red.cuenta, None, None)


def test_la_cuenta_de_quien_ya_pidio_un_recojo_se_sabe_sin_que_vuelva_a_entrar(red):
    """Al actualizar el servicio: los recojos de antes ya dicen qué cuenta usa cada agricultor."""
    def la_cuenta(db):
        return db.query(models.CuentaDeAgricultor.usuario_id).filter_by(productor_id=red.productor_id).scalar()

    for cuenta, hace in ((uuid.uuid4(), 9), (red.cuenta, 1), (None, 0)):
        _con_db(lambda db, c=cuenta, h=hace: db.add(models.Recojo(
            producto_id=uuid.uuid4(), productor_id=red.productor_id, productor_usuario_id=c, modalidad="productor",
            estado="completado", fecha_creacion=datetime.utcnow() - timedelta(days=h))))
    for _ in range(2):  # en cada arranque
        migraciones.recordar_cuentas_de_los_recojos(main.engine)
    assert str(_con_db(la_cuenta)) == red.cuenta  # la del último
    red.cuenta = str(uuid.uuid4())
    _entra_a_su_panel(red)  # entró con otra: vale la de ahora, y un arranque no la pisa
    migraciones.recordar_cuentas_de_los_recojos(main.engine)
    assert str(_con_db(la_cuenta)) == red.cuenta


def test_cuando_el_agricultor_sale_con_el_grande_ya_no_se_le_ofrece_a_un_repartidor(red):
    saliendo, esperando = _del_almacen(red), _del_almacen(red)
    _como("productor")
    assert _salir(saliendo).status_code == 200
    repartidor = _repartidor()
    _con_db(logica_repartidores.reofrecer_entregas_directas)
    assert (_envio(saliendo).estado, _envio(saliendo).repartidor_id) == ("en_camino", None)
    # El otro sí pasa al repartidor: desde ese momento ya no es del agricultor.
    propuesto = _envio(esperando)
    assert (propuesto.estado, propuesto.repartidor_id, propuesto.productor_id) == ("propuesto", repartidor.id, None)
    assert [e["pedido_id"] for e in client.get("/envios/por-entregar").json()] == [saliendo]
    assert _entregar(esperando).status_code == 403 and _entregar(saliendo).status_code == 200


# ---------------------------------------------------------------- lo que sigue a la entrega

def test_no_se_le_liquida_a_un_repartidor_y_la_cadena_dice_quien_lo_llevo(red):
    pedido_id = _pagar(red)
    _como("productor")
    _confirmar(pedido_id)
    red.enviado.clear()
    assert _entregar(pedido_id).status_code == 200
    a_pagos = [url for url, _ in red.enviado if "liquidar-repartidor" in url]
    a_la_cadena = [datos["datos"] for url, datos in red.enviado if url.endswith("/eventos-internos")]
    assert a_pagos == [] and a_la_cadena == [f"pedido {pedido_id} entregado por el propio agricultor"]
    assert _envio(pedido_id).certificacion_confirmada is True
    pendientes = _con_db(lambda db: {str(e.pedido_id) for e in logica_liquidacion_repartidor.envios_entregados_sin_liquidar(db)})
    assert pedido_id not in pendientes  # ni lo intenta el reintento

    con_repartidor = models.Envio(pedido_id=uuid.uuid4(), estado="entregado", repartidor_id=_repartidor().id)
    red.enviado.clear()
    _con_db(lambda db: logica_certificacion.notificar_entrega_a_certificacion(db, _nuevo(db, con_repartidor)))
    [(_, bloque)] = [e for e in red.enviado if e[0].endswith("/eventos-internos")]
    assert bloque["datos"].endswith(" entregado")
