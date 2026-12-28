"""
«Ya coseché» (decisión del usuario del 2026-12-21): registrar una cosecha sin haber registrado su siembra.

- POST /productores/produccion/ya-coseche: los datos y la foto (obligatoria) en una sola petición. Queda «cosechado» de una
  vez, marcado solo_cosecha y SIN datos de siembra (no se inventan: la base lo exige con una regla), y crea su borrador.
- La fecha es de hoy a 366 días atrás, por el día de Perú, y nunca futura.
- En la cadena sella su propio tipo de evento (cosecha_sin_siembra), con la fecha declarada y la foto, sin evidencia de
  siembra; estar lejos de la chacra no es una advertencia (puede guardar la cosecha en su casa). Nunca coordenadas.
- La ubicación también se compara con su punto de entrega, si lo marcó: Pedidos dice solo la distancia, y si no contesta se
  registra igual. La ven el agricultor y el admin; la cadena y lo público no la nombran.
- El id lo crea el teléfono: el mismo formulario enviado dos veces (también a la vez) es una sola cosecha.
- No cuenta en «¿qué me conviene sembrar?», y sin gastos anotados no se calcula una ganancia que sería todo lo vendido.
- La migración: los datos de siembra aceptan nulo, solo en estos registros, aunque arranquen tres copias a la vez.

Mismo andamiaje que test_main.py: Postgres real; Productos, Pedidos, Certificación y MinIO simulados.
"""
import hashlib
import json
import threading
import time
import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

import main
import migraciones
import models
from test_main import (  # noqa: F401 - las dos primeras son fixtures autouse: aquí también simulan los otros servicios
    _catalogo_y_almacen_simulados, _sin_certificacion_real,
    CERCA, COORDENADAS_QUE_NUNCA_SALEN, FOTO_URL_FALSA, JPEG_FALSO, LEJOS, _auth, _capturar_payload_a_productos,
    _capturar_post_a_certificacion, _chacra_con_contorno, _chacra_nueva, _claves, _completar_cosecha, _fila, _gps, _huella,
    _mi_registro, _nuevo_productor, _registrar_certificacion_real, _RespuestaFalsaProductos, _sembrar, _sin_sesion,
    _subir_foto, client,
)

DATOS_DE_SIEMBRA = ("numero_parcelas", "fecha_siembra", "fecha_cosecha_estimada")
AUTH = {"Authorization": "Bearer token"}


class _PedidosSimulado:
    """Pedidos: a cuántos km de su punto de entrega está el agricultor (None = no lo ha marcado). `falla` es lo que lanza o
    contesta en vez de eso. Anota cada pregunta y cuántas conexiones a la base seguían tomadas mientras contestaba."""

    def __init__(self):
        self.distancia_km, self.falla = None, None
        self.preguntas, self.conexiones_tomadas = [], []

    def post(self, url, json=None, headers=None, timeout=None):
        self.preguntas.append((url, json, headers))
        self.conexiones_tomadas.append(main.engine.pool.checkedout())
        if isinstance(self.falla, Exception):
            raise self.falla
        estado, cuerpo = self.falla or (200, {"distancia_km": self.distancia_km})
        return httpx.Response(estado, json=cuerpo, request=httpx.Request("POST", url))


@pytest.fixture(autouse=True)
def pedidos(monkeypatch):
    simulado = _PedidosSimulado()
    monkeypatch.setattr(main.httpx, "post", simulado.post)
    return simulado


def _hoy_en_peru() -> date:
    return (datetime.utcnow() - timedelta(hours=5)).date()


def _datos(chacra, **cambios):
    return {"id": str(uuid.uuid4()), "chacra_id": chacra["id"], "cultivo": "Olluco", "cantidad_cosechada": 120,
            "unidad_medida": "kg", "fecha_cosecha": _hoy_en_peru().isoformat(), **cambios}


def _enviar(datos, foto=JPEG_FALSO, tipo="image/jpeg"):
    archivos = {"archivo": ("cosecha.jpg", foto, tipo)} if foto is not None else None
    # Sin archivo, data= va como formulario simple: FastAPI lo lee igual y el endpoint contesta que falta la foto.
    return client.post("/productores/produccion/ya-coseche", data={"datos": json.dumps(datos)}, files=archivos, headers=AUTH)


def _cuantos_registros():
    return len(client.get("/productores/produccion/me").json())


# ---------------------------------------------------------------- el registro

def test_ya_coseche_queda_cosechado_con_su_foto_y_sin_datos_de_siembra(monkeypatch):
    chacra = _chacra_nueva()
    a_productos = _capturar_payload_a_productos(monkeypatch)
    dia = _hoy_en_peru() - timedelta(days=11)
    datos = _datos(chacra, cantidad_cosechada=120.4, fecha_cosecha=dia.isoformat(), **CERCA)

    resp = _enviar(datos)

    assert resp.status_code == 200, resp.text
    r = resp.json()
    assert (r["id"], r["estado"], r["solo_cosecha"], r["cultivo"]) == (datos["id"], "cosechado", True, "Olluco")
    assert r["fecha_cosecha_real"] == f"{dia.isoformat()}T00:00:00" and r["cantidad_cosechada"] == 120.4
    # Ni un dato de siembra: ni inventado, ni en la geocerca.
    assert [r[c] for c in DATOS_DE_SIEMBRA] == [None] * 3
    assert {k: v for k, v in r.items() if k.startswith("siembra_") and v is not None} == {}
    fila = _fila(datos["id"])
    assert [getattr(fila, c) for c in DATOS_DE_SIEMBRA] == [None] * 3 and fila.siembra_latitud is None
    # La foto con su huella, la distancia de la foto a su chacra y su borrador, como cualquier cosecha.
    assert fila.foto_cosecha_sha256 == hashlib.sha256(JPEG_FALSO).hexdigest() and r["foto_cosecha_url"] == FOTO_URL_FALSA
    assert 0.5 < r["cosecha_distancia_km"] < 0.6 and _claves(r).isdisjoint(COORDENADAS_QUE_NUNCA_SALEN)
    assert a_productos["registro_produccion_id"] == datos["id"] and a_productos["nombre"] == "Olluco"
    assert (a_productos["stock"], a_productos["cantidad_cosechada"]) == (120, 120)
    assert r["producto_id"] == "producto-capturado" and r["certificacion_registrada"] is True
    assert _mi_registro(datos["id"])["solo_cosecha"] is True


def test_una_siembra_de_siempre_no_queda_marcada():
    chacra = _chacra_nueva()
    siembra = _sembrar(chacra)
    assert siembra["solo_cosecha"] is False
    assert _subir_foto(siembra["id"]).status_code == 200
    assert _completar_cosecha(siembra["id"]).json()["solo_cosecha"] is False


def test_sin_foto_o_con_un_archivo_que_no_es_foto_no_se_registra_nada(monkeypatch):
    chacra = _chacra_nueva()
    a_productos = _capturar_payload_a_productos(monkeypatch)

    sin_foto = _enviar(_datos(chacra), foto=None)
    assert sin_foto.status_code == 422 and sin_foto.json()["detail"] == "Falta la foto: tómala donde tienes la cosecha."
    assert _enviar(_datos(chacra), foto=b"hola", tipo="text/plain").status_code == 422
    disfrazado = _enviar(_datos(chacra), foto=b"<html></html>")
    assert disfrazado.status_code == 422 and "no es una imagen" in disfrazado.json()["detail"]
    enorme = _enviar(_datos(chacra), foto=b"\xff\xd8\xff" + b"0" * (6 * 1024 * 1024))
    assert enorme.status_code == 413  # por su Content-Length, antes de leerla

    assert _cuantos_registros() == 0 and a_productos == {}
    main.subir_foto_cosecha.assert_not_called()


def test_la_fecha_es_de_hoy_a_366_dias_atras_y_nunca_futura():
    chacra = _chacra_nueva()
    hoy = _hoy_en_peru()
    for dias in (0, 1, 366):
        assert _enviar(_datos(chacra, fecha_cosecha=(hoy - timedelta(days=dias)).isoformat())).status_code == 200, dias
    manana = _enviar(_datos(chacra, fecha_cosecha=(hoy + timedelta(days=1)).isoformat()))
    assert manana.status_code == 422 and manana.json()["detail"] == "La fecha de la cosecha no puede estar en el futuro."
    vieja = _enviar(_datos(chacra, fecha_cosecha=(hoy - timedelta(days=367)).isoformat()))
    assert vieja.status_code == 422 and "hace más de un año" in vieja.json()["detail"]
    assert _cuantos_registros() == 3


def test_el_dia_es_el_de_peru_aunque_en_utc_ya_sea_manana(monkeypatch):
    class _Reloj(datetime):
        @classmethod
        def utcnow(cls):
            return cls(2026, 12, 22, 3, 0)  # en Perú son las 10 de la noche del 21

    chacra = _chacra_nueva()
    monkeypatch.setattr(main, "datetime", _Reloj)
    assert _enviar(_datos(chacra, fecha_cosecha="2026-12-22")).status_code == 422
    assert _enviar(_datos(chacra, fecha_cosecha="2026-12-21")).status_code == 200
    assert _enviar(_datos(chacra, fecha_cosecha="2025-12-20")).status_code == 200  # 366 días
    assert _enviar(_datos(chacra, fecha_cosecha="2025-12-19")).status_code == 422


def test_las_mismas_reglas_de_siempre_para_la_chacra_la_cantidad_y_la_unidad():
    ajena = _chacra_nueva()
    chacra = _chacra_nueva()  # otro agricultor, que queda como el autenticado
    assert _enviar(_datos(ajena)).status_code == 403
    assert _enviar(_datos({"id": str(uuid.uuid4())})).status_code == 404
    for cantidad in (0, -5, 0.4):  # 0,4 kg se redondearía a un producto con nada que vender
        assert _enviar(_datos(chacra, cantidad_cosechada=cantidad)).status_code == 422, cantidad
    papa = _enviar(_datos(chacra, cultivo="Papa amarilla", unidad_medida="unidad", equivalencia_kg=0.2))
    assert papa.status_code == 422 and "se mide en kilos" in papa.json()["detail"]
    assert _enviar(_datos(chacra, unidad_medida="saco", equivalencia_kg=50)).status_code == 422
    assert _enviar(_datos(chacra, cultivo="Producto sin plantilla", unidad_medida="unidad")).status_code == 422  # sin su peso
    # Lo mal formado sale como en cualquier cuerpo JSON: la lista de errores, con el campo.
    sin_cultivo = _enviar({k: v for k, v in _datos(chacra).items() if k != "cultivo"})
    assert sin_cultivo.status_code == 422 and sin_cultivo.json()["detail"][0]["loc"] == ["body", "cultivo"]
    a_medias = _enviar(_datos(chacra, latitud=-13.1))
    assert a_medias.status_code == 422 and "latitud y longitud" in a_medias.text
    no_es_json = client.post("/productores/produccion/ya-coseche", data={"datos": "{"}, headers=AUTH,
                             files={"archivo": ("f.jpg", JPEG_FALSO, "image/jpeg")})
    assert no_es_json.status_code == 422
    assert _cuantos_registros() == 0


def test_solo_el_agricultor_registra_su_cosecha():
    chacra = _chacra_nueva()
    for rol in ("comprador", "repartidor", "admin"):
        _auth(str(uuid.uuid4()), rol)
        assert _enviar(_datos(chacra)).status_code == 403, rol
    _sin_sesion()
    assert _enviar(_datos(chacra)).status_code == 401


def test_huevos_por_unidad_con_las_palabras_de_su_tipo():
    chacra = _chacra_nueva()
    resp = _enviar(_datos(chacra, cultivo="Huevos de campo", unidad_medida="unidad", equivalencia_kg=0.06, cantidad_cosechada=360))
    assert resp.status_code == 200, resp.text
    assert (resp.json()["tipo_produccion"], resp.json()["equivalencia_kg"]) == ("crianza", 0.06)


# ---------------------------------------------------------------- después de registrada

def test_nace_cerrada_ni_se_corrige_ni_se_completa_ni_cambia_su_foto():
    chacra = _chacra_nueva()
    datos = _datos(chacra)
    assert _enviar(datos).status_code == 200
    registro_id = datos["id"]
    assert _subir_foto(registro_id).status_code == 409
    assert _completar_cosecha(registro_id).status_code == 409
    assert client.post(f"/productores/produccion/{registro_id}/anular").status_code == 409
    gasto = {"etapa": "siembra", "rubro": "semilla", "monto": 10}
    assert client.post(f"/productores/produccion/{registro_id}/gastos", json=gasto).status_code == 409
    # Y su chacra ya no cambia de lugar: la cosecha se midió contra ella.
    movida = client.put(f"/chacras/{chacra['id']}", json={"codigo": chacra["codigo"], "ubicacion_latitud": -13.0, "ubicacion_longitud": -74.0})
    assert movida.status_code == 409


def test_la_ganancia_sin_gastos_no_se_inventa_y_con_gastos_si_se_calcula():
    chacra = _chacra_nueva()
    sin_gastos = _enviar(_datos(chacra)).json()
    assert (sin_gastos["costo_total"], sin_gastos["ingreso_estimado"]) == (0, 1200.0)  # 120 kg a S/ 10
    assert sin_gastos["ganancia_estimada"] is None and sin_gastos["margen_porcentaje"] is None
    assert sin_gastos["motivo_sin_calculo"] == main.SIN_GASTOS_ANOTADOS and sin_gastos["sin_referencia_suficiente"] is False

    etapas = client.get("/plantillas/para", params={"nombre": "Olluco"}).json()["etapas"]
    ultima = next(e for e in etapas if e["momento"] == "final")
    con_gastos = _enviar(_datos(chacra, gastos=[
        {"etapa": ultima["clave"], "rubro": "mano_obra", "peones": 2, "dias": 1.5, "precio_unitario": 50},
        {"etapa": etapas[0]["clave"], "rubro": "maquinaria", "monto": 80},
    ])).json()
    assert (con_gastos["costo_total"], con_gastos["ganancia_estimada"]) == (230.0, 970.0)
    assert {e["clave"]: e["total"] for e in con_gastos["gastos_por_etapa"] if e["gastos"]} == {ultima["clave"]: 150.0, etapas[0]["clave"]: 80.0}
    # Un gasto que no es de ese alimento no pasa, y no queda nada a medias.
    antes = _cuantos_registros()
    assert _enviar(_datos(chacra, gastos=[{"etapa": "ordeño", "rubro": "mano_obra", "monto": 5}])).status_code == 422
    assert _cuantos_registros() == antes


def test_no_cuenta_en_que_me_conviene_sembrar(monkeypatch):
    """Ni en el costo por kilo del propio agricultor ni en el de los demás: sin la siembra, no es lo que cuesta producir."""
    vistos = []

    def recomendar(mercado, catalogo, planificadas, propios, de_otros, hoy, escasos):
        vistos.append((propios, de_otros, escasos))
        return {"recomendaciones": []}

    monkeypatch.setattr(main.recomendacion_siembra, "recomendar", recomendar)
    monkeypatch.setattr(main.recomendacion_siembra, "consejo", lambda ranking, clave: None)
    monkeypatch.setattr(main, "_mercado", lambda token: ({}, True))
    monkeypatch.setattr(main, "_catalogo_por_alimento", lambda: {})

    def que_sembrar():
        assert client.get("/que-sembrar", headers={"Authorization": "Bearer token"}).status_code == 200
        return vistos[-1]

    _nuevo_productor()
    _, otros_antes, escasos_antes = que_sembrar()
    chacra = _chacra_nueva()  # otro agricultor
    etapa = client.get("/plantillas/para", params={"nombre": "Olluco"}).json()["etapas"][0]
    for _ in range(3):
        assert _enviar(_datos(chacra, gastos=[{"etapa": etapa["clave"], "rubro": "maquinaria", "monto": 300}])).status_code == 200
    assert que_sembrar()[0] == {}  # con sus propias tres cosechas (y gastos), nada
    _nuevo_productor()
    assert que_sembrar()[1:] == (otros_antes, escasos_antes)


def test_el_origen_publico_dice_el_dia_y_el_admin_ve_que_es_solo_cosecha():
    chacra = _chacra_nueva()
    dia = _hoy_en_peru() - timedelta(days=40)
    datos = _datos(chacra, fecha_cosecha=dia.isoformat(), **LEJOS)
    assert _enviar(datos).status_code == 200
    _sin_sesion()
    origen = client.get(f"/productores/produccion/{datos['id']}/origen").json()
    assert origen["fecha_cosecha"] == dia.isoformat() and _claves(origen).isdisjoint(COORDENADAS_QUE_NUNCA_SALEN)
    assert origen["tipo_produccion"] == "temporada"
    # Si se siguió o no desde la siembra lo dice el tipo de su bloque en la cadena, no este endpoint.
    assert "solo_cosecha" not in origen
    _auth(str(uuid.uuid4()), "admin")
    geocerca = client.get(f"/productores/produccion/{datos['id']}/geocerca").json()
    assert geocerca["solo_cosecha"] is True and set(geocerca["siembra"].values()) == {None}
    assert geocerca["cosecha"]["resultado"] == "radio" and 4 < geocerca["cosecha"]["distancia_km"] < 5


# ---------------------------------------------------------------- la foto, comparada también con su punto de entrega

def test_la_ubicacion_tambien_se_compara_con_su_punto_de_entrega(pedidos):
    chacra = _chacra_nueva()
    datos = _datos(chacra, **LEJOS)
    pedidos.distancia_km = 0.0312  # guarda la cosecha donde la entrega
    r = _enviar(datos).json()
    assert r["cosecha_distancia_entrega_km"] == 0.03 and 4.4 < r["cosecha_distancia_km"] < 4.5
    # Con el token del propio agricultor, sin otra clave, y sin tener la base tomada mientras Pedidos contesta.
    assert pedidos.preguntas == [(f"{main.PEDIDOS_URL}/entregas/perfil/distancia", LEJOS, AUTH)]
    assert pedidos.conexiones_tomadas == [0]
    assert _mi_registro(datos["id"])["cosecha_distancia_entrega_km"] == 0.03

    pedidos.distancia_km = 9.0
    assert _enviar(datos).json()["cosecha_distancia_entrega_km"] == 0.03  # el mismo formulario otra vez: no se mide de nuevo
    assert len(pedidos.preguntas) == 1

    # El admin ve las dos distancias; lo público, ninguna. Coordenadas, nadie.
    _auth(str(uuid.uuid4()), "admin")
    geocerca = client.get(f"/productores/produccion/{datos['id']}/geocerca").json()
    assert geocerca["cosecha"]["distancia_entrega_km"] == 0.03 and 4.4 < geocerca["cosecha"]["distancia_km"] < 4.5
    assert _claves(geocerca).isdisjoint(COORDENADAS_QUE_NUNCA_SALEN)
    _sin_sesion()
    assert "entrega" not in client.get(f"/productores/produccion/{datos['id']}/origen").text


@pytest.mark.parametrize("falla", [
    None,  # contesta, pero no ha marcado su punto
    httpx.ConnectTimeout("Pedidos no responde"), (500, {"detail": "error"}), (404, {"detail": "Not Found"}), (200, {}), (200, []),
])
def test_sin_ese_dato_se_registra_igual(pedidos, caplog, falla):
    chacra = _chacra_nueva()
    pedidos.falla = falla
    with caplog.at_level("INFO"):
        resp = _enviar(_datos(chacra, **LEJOS))
    assert resp.status_code == 200 and resp.json()["producto_id"], resp.text
    assert resp.json()["cosecha_distancia_entrega_km"] is None and 4.4 < resp.json()["cosecha_distancia_km"] < 4.5
    assert ("no se supo a qué distancia está de su punto de entrega" in caplog.text) == (falla is not None)
    for coordenada in LEJOS.values():
        assert str(coordenada) not in caplog.text


def test_sin_gps_o_con_siembra_no_se_pregunta(pedidos):
    chacra = _chacra_nueva()
    pedidos.distancia_km = 1.5
    assert _enviar(_datos(chacra)).json()["cosecha_distancia_entrega_km"] is None
    siembra = _sembrar(chacra, **LEJOS)
    assert _subir_foto(siembra["id"]).status_code == 200
    assert _completar_cosecha(siembra["id"], **LEJOS).json()["cosecha_distancia_entrega_km"] is None
    assert pedidos.preguntas == []


# ---------------------------------------------------------------- el bloque de la cadena

def _sellado(monkeypatch, datos):
    """Lo que se manda a Certificación al registrar esa cosecha (con la función de verdad)."""
    capturado = _capturar_post_a_certificacion(monkeypatch)
    monkeypatch.setattr(main, "_registrar_certificacion_cosecha", _registrar_certificacion_real)
    resp = _enviar(datos)
    assert resp.status_code == 200 and resp.json()["certificacion_registrada"] is True, resp.text
    return capturado["json"]


def test_el_bloque_es_de_su_propio_tipo_con_la_fecha_declarada_y_sin_evidencia_de_siembra(monkeypatch):
    chacra = _chacra_nueva()
    productor = client.get("/productores/me").json()["nombre"]
    datos = _datos(chacra, fecha_cosecha=(_hoy_en_peru() - timedelta(days=3)).isoformat(), **LEJOS)

    enviado = _sellado(monkeypatch, datos)

    assert enviado["evento"] == "cosecha_sin_siembra" and enviado["foto_url"] == FOTO_URL_FALSA
    dia = _hoy_en_peru() - timedelta(days=3)
    assert enviado["datos_cosecha"] == (
        f"120 kg de Olluco cosechados en chacra {chacra['codigo']} ({chacra['nombre']}) por {productor} "
        f"(cosechado el {dia:%d/%m/%Y}, fecha declarada). "
        "Cosecha registrada después de cosechar, sin siembra en ChakraShop. "
        "Al registrar la cosecha: a 4,45 km de la chacra. "
        f"Foto de la cosecha (SHA-256 {hashlib.sha256(JPEG_FALSO).hexdigest()})."
    )
    for coordenada in (*LEJOS.values(), chacra["ubicacion_latitud"], chacra["ubicacion_longitud"]):
        assert str(coordenada) not in json.dumps(enviado)


def test_la_cadena_no_nombra_su_punto_de_entrega_aunque_este_ahi(monkeypatch, pedidos):
    pedidos.distancia_km = 0.01
    texto = _sellado(monkeypatch, _datos(_chacra_nueva(), **LEJOS))["datos_cosecha"]
    assert len(pedidos.preguntas) == 1
    assert "Al registrar la cosecha: a 4,45 km de la chacra." in texto and "entrega" not in texto and "0,01" not in texto


def test_una_cosecha_con_siembra_sigue_sellando_el_tipo_de_siempre(monkeypatch):
    capturado = _capturar_post_a_certificacion(monkeypatch)
    siembra = _sembrar(_chacra_nueva(), **CERCA)
    assert _subir_foto(siembra["id"]).status_code == 200
    monkeypatch.setattr(main, "_registrar_certificacion_cosecha", _registrar_certificacion_real)
    assert _completar_cosecha(siembra["id"], **CERCA).json()["certificacion_registrada"] is True
    assert capturado["json"]["evento"] == "cosecha_registrada"
    assert "Al registrar la siembra" in capturado["json"]["datos_cosecha"] and "sin siembra" not in capturado["json"]["datos_cosecha"]


def test_estar_lejos_de_la_chacra_o_sin_gps_no_es_una_advertencia(monkeypatch):
    con_punto, con_contorno = _chacra_nueva(), None
    casos = [
        ({}, "Al registrar la cosecha: sin ubicación GPS."),
        (CERCA, "Al registrar la cosecha: a 0,56 km de la chacra."),
        ({**LEJOS, "precision_m": 900}, "Al registrar la cosecha: a unos 4,4 km de la chacra (ubicación poco precisa)."),
    ]
    for ubicacion, frase in casos:
        texto = _sellado(monkeypatch, _datos(con_punto, **ubicacion))["datos_cosecha"]
        assert frase in texto and "advertencia" not in texto and "radio" not in texto and "Geocerca" not in texto, texto

    con_contorno = _chacra_con_contorno()  # el borde, a 50 m del punto
    huella = _huella(con_contorno)
    # Dentro (o a menos de 50 m del borde): lo confirma la frase de la geocerca, con la huella del contorno.
    dentro = _sellado(monkeypatch, _datos(con_contorno, **_gps(con_contorno, 0, precision=8)))["datos_cosecha"]
    assert f"Geocerca cosecha: metodo=poligono; resultado=dentro; distancia_borde_m=0; precision_m=8; contorno_sha256={huella}." in dentro
    assert "km de la chacra" not in dentro
    assert "resultado=cerca" in _sellado(monkeypatch, _datos(con_contorno, **_gps(con_contorno, 80, precision=8)))["datos_cosecha"]
    # Fuera, o sin poder saberlo: a qué distancia y nada más.
    for metros, precision, frase in ((250, 8, "a 0,25 km de la chacra."), (0, 400, "a unos 0,0 km de la chacra (ubicación poco precisa).")):
        texto = _sellado(monkeypatch, _datos(con_contorno, **_gps(con_contorno, metros, precision=precision)))["datos_cosecha"]
        assert f"Al registrar la cosecha: {frase}" in texto and "Geocerca" not in texto and "advertencia" not in texto, texto
    sin_gps = _sellado(monkeypatch, _datos(con_contorno))["datos_cosecha"]
    assert "Al registrar la cosecha: sin ubicación GPS." in sin_gps and "Geocerca" not in sin_gps


@pytest.mark.parametrize("cultivo, unidad, kilos, frases", [
    ("Palta fuerte", "kg", None, ["cosechados en huerto", "(cosechado el", "sin el inicio de la campaña en ChakraShop.",
                                  "Al registrar la cosecha: a 4,45 km del huerto.", "Foto de la cosecha (SHA-256"]),
    ("Huevos de campo", "unidad", 0.06, ["recogidos en granja", "(recogido el", "Registrado después de recoger, sin el inicio del periodo en ChakraShop.",
                                         "Al registrar lo recogido: a 4,45 km de la granja.", "Foto de lo recogido (SHA-256"]),
    ("Queso fresco", "kg", None, ["elaborados en taller", "(listo el", "Registrado después de elaborar, sin el inicio de la elaboración en ChakraShop.",
                                  "Al registrar lo elaborado: a 4,45 km del taller.", "Foto de lo elaborado (SHA-256"]),
])
def test_cada_tipo_de_produccion_con_sus_palabras(monkeypatch, cultivo, unidad, kilos, frases):
    datos = _datos(_chacra_nueva(), cultivo=cultivo, unidad_medida=unidad, equivalencia_kg=kilos, **LEJOS)
    texto = _sellado(monkeypatch, datos)["datos_cosecha"]
    for frase in frases:
        assert frase in texto, (frase, texto)
    assert "fecha declarada" in texto and "—" not in texto  # ni un hueco donde iría la siembra


def test_si_la_cadena_quedo_con_otro_tipo_se_ve_en_el_log(monkeypatch, caplog):
    """Un Certificación de antes no conoce cosecha_sin_siembra y sella cosecha_registrada: no se corrige después."""
    monkeypatch.setattr(main.httpx, "post", lambda *a, **kw: SimpleNamespace(status_code=200, json=lambda: {"creados": 1, "total_bloques": 1}))
    monkeypatch.setattr(main, "_registrar_certificacion_cosecha", _registrar_certificacion_real)
    with caplog.at_level("ERROR", logger="productores.main"):
        assert _enviar(_datos(_chacra_nueva())).status_code == 200
    assert "es de solo cosecha, pero en su cadena quedó como" in caplog.text


# ---------------------------------------------------------------- el mismo formulario otra vez

def test_enviarlo_dos_veces_es_una_sola_cosecha(monkeypatch):
    chacra = _chacra_nueva()
    datos = _datos(chacra)
    ids = []

    def productos(payload):
        ids.append(payload["registro_produccion_id"])
        return _RespuestaFalsaProductos(200 if len(ids) == 1 else 409, {"id": "el-producto"})

    monkeypatch.setattr(main, "_pedir_crear_producto_desde_cosecha", productos)
    primera, segunda = _enviar(datos), _enviar(datos)
    assert primera.status_code == segunda.status_code == 200
    assert primera.json() == segunda.json() and segunda.json()["producto_id"] == "el-producto"
    assert _cuantos_registros() == 1 and main.subir_foto_cosecha.call_count == 1

    # Con otros datos no se cambia lo que ya quedó: se le dice qué es.
    otra = _enviar({**datos, "cantidad_cosechada": 200})
    assert otra.status_code == 409 and "Esto ya quedó registrado: 120 kg de Olluco." in otra.json()["detail"]
    assert float(_fila(datos["id"]).cantidad_cosechada) == 120


def test_el_id_de_otro_registro_no_sirve_ni_dice_de_quien_es():
    datos = _datos(_chacra_nueva())
    assert _enviar(datos).status_code == 200
    mia = _chacra_nueva()  # otro agricultor
    ajeno = _enviar({**datos, "chacra_id": mia["id"]})
    assert ajeno.status_code == 409 and "Olluco" not in ajeno.text
    # Tampoco el de una siembra suya: no se convierte en una cosecha sin siembra.
    siembra = _sembrar(mia)
    assert _enviar(_datos(mia, id=siembra["id"])).status_code == 409
    assert _mi_registro(siembra["id"])["estado"] == "planificado"


def test_dos_envios_a_la_vez_dejan_una_sola_cosecha(monkeypatch):
    datos = _datos(_chacra_nueva())
    creados = []

    def productos_lento(payload):
        creados.append(payload)
        time.sleep(0.4)  # el segundo envío llega mientras el primero todavía no confirma
        return _RespuestaFalsaProductos(200 if len(creados) == 1 else 409, {"id": "el-producto"})

    monkeypatch.setattr(main, "_pedir_crear_producto_desde_cosecha", productos_lento)
    respuestas = []
    hilos = [threading.Thread(target=lambda: respuestas.append(_enviar(datos))) for _ in range(3)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()
    assert [r.status_code for r in respuestas] == [200] * 3, [r.text for r in respuestas]
    assert {r.json()["producto_id"] for r in respuestas} == {"el-producto"}
    assert _cuantos_registros() == 1 and main.subir_foto_cosecha.call_count == 1


def test_si_falla_la_foto_o_productos_no_queda_nada_y_se_puede_reintentar(monkeypatch):
    chacra = _chacra_nueva()
    datos = _datos(chacra)
    guardar_foto = main.subir_foto_cosecha
    monkeypatch.setattr(main, "subir_foto_cosecha", lambda *a: (_ for _ in ()).throw(Exception("MinIO caído")))
    assert _enviar(datos).status_code == 502 and _cuantos_registros() == 0
    monkeypatch.setattr(main, "subir_foto_cosecha", guardar_foto)
    monkeypatch.setattr(main, "_pedir_crear_producto_desde_cosecha", lambda payload: _RespuestaFalsaProductos(500))
    fallo = _enviar(datos)
    assert fallo.status_code == 502 and "Intenta de nuevo" in fallo.json()["detail"] and _cuantos_registros() == 0
    # El producto sí se había creado y su respuesta se perdió: el reintento (con la cantidad corregida) lo encuentra.
    monkeypatch.setattr(main, "_pedir_crear_producto_desde_cosecha", lambda payload: _RespuestaFalsaProductos(409, {"id": "el-producto"}))
    reintento = _enviar({**datos, "cantidad_cosechada": 130})
    assert reintento.status_code == 200 and reintento.json()["producto_id"] == "el-producto"
    assert reintento.json()["certificacion_registrada"] is True and _cuantos_registros() == 1


def test_si_certificacion_no_respondio_se_vuelve_a_enviar_sin_la_foto_y_queda(monkeypatch):
    datos = _datos(_chacra_nueva())
    monkeypatch.setattr(main, "_registrar_certificacion_cosecha", lambda *a: False)
    assert _enviar(datos).json()["certificacion_registrada"] is False  # la cosecha quedó; falta su bloque
    monkeypatch.setattr(main, "_registrar_certificacion_cosecha", lambda *a: True)
    # La foto ya está guardada: no hace falta mandarla otra vez.
    assert _enviar(datos, foto=None).json()["certificacion_registrada"] is True
    # Y si es Productos el que no contesta, la cosecha sigue registrada: no es un error.
    monkeypatch.setattr(main, "_pedir_crear_producto_desde_cosecha", lambda payload: _RespuestaFalsaProductos(500))
    repetido = _enviar(datos, foto=None)
    assert repetido.status_code == 200 and repetido.json()["producto_id"] is None


# ---------------------------------------------------------------- la base

def test_la_base_no_deja_una_siembra_sin_fecha_ni_una_cosecha_sola_con_siembra():
    chacra = _chacra_nueva()
    productor_id = client.get("/productores/me").json()["id"]
    siembra = {"numero_parcelas": 1, "fecha_siembra": datetime(2026, 1, 1), "fecha_cosecha_estimada": datetime(2026, 5, 1)}
    for valores in ({}, {**siembra, "fecha_siembra": None}, {**siembra, "solo_cosecha": True}, {"solo_cosecha": True, "numero_parcelas": 1}):
        db = main.SessionLocal()
        try:
            db.add(models.RegistroProduccion(productor_id=productor_id, chacra_id=chacra["id"], cultivo="Olluco", **valores))
            with pytest.raises(IntegrityError, match=models.REGLA_SOLO_COSECHA):
                db.flush()
        finally:
            db.rollback()
            db.close()


def test_la_migracion_permite_los_nulos_una_sola_vez_aunque_arranquen_tres_copias():
    tabla = f"prueba_registros_{uuid.uuid4().hex[:8]}"
    with main.engine.begin() as conexion:  # como quedó en las bases ya creadas, con la columna nueva ya agregada
        conexion.execute(text(f'CREATE TABLE "{tabla}" (id SERIAL, numero_parcelas INTEGER NOT NULL, fecha_siembra TIMESTAMP NOT NULL, '
                              'fecha_cosecha_estimada TIMESTAMP NOT NULL, solo_cosecha BOOLEAN)'))
        conexion.execute(text(f"INSERT INTO \"{tabla}\" (numero_parcelas, fecha_siembra, fecha_cosecha_estimada) VALUES (2, '2026-01-01', '2026-05-01')"))
    try:
        resultados = []
        hilos = [threading.Thread(target=lambda: resultados.append(migraciones.permitir_solo_cosecha(main.engine, tabla))) for _ in range(3)]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join()
        assert sorted(resultados) == [False, False, True]  # una la aplica; las otras dos ven que ya está
        assert {c["name"]: c["nullable"] for c in inspect(main.engine).get_columns(tabla) if c["name"] in DATOS_DE_SIEMBRA} == dict.fromkeys(DATOS_DE_SIEMBRA, True)
        with main.engine.begin() as conexion:
            conexion.execute(text(f'INSERT INTO "{tabla}" (solo_cosecha) VALUES (true)'))
            assert conexion.execute(text(f'SELECT count(*) FROM "{tabla}" WHERE fecha_siembra IS NOT NULL')).scalar() == 1  # la de antes, igual
        with pytest.raises(IntegrityError):
            with main.engine.begin() as conexion:
                conexion.execute(text(f'INSERT INTO "{tabla}" (numero_parcelas) VALUES (1)'))
        assert migraciones.permitir_solo_cosecha(main.engine, tabla) is False
        assert migraciones.permitir_solo_cosecha(main.engine, "tabla_que_no_existe") is False  # nunca lanza: el servicio arranca igual
    finally:
        with main.engine.begin() as conexion:
            conexion.execute(text(f'DROP TABLE "{tabla}"'))
