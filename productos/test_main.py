"""
Tests del ciclo de vida borrador -> en_transito -> disponible de Producto (antes solo
borrador/publicado — "publicado" se renombró a "disponible" y se agregó el estado intermedio
"en_transito") y su interacción con el catálogo público y las reservas de compradores.

Cubre:
- GET /productos (catálogo público) incluye "en_transito" y "disponible", excluye "borrador"
- GET /productos/mios trae los tres estados, solo del productor autenticado
- PATCH .../publicar: sin precio -> 400, sin imagen -> 400, con todo completo -> 200 y pasa a
  "en_transito" (no a "disponible" directo), ya publicado -> 400
- PATCH /productos/{id}/confirmar-llegada-almacen: requiere rol admin, solo funciona desde
  "en_transito", pasa a "disponible"
- POST /productos/{id}/reservar: requiere rol comprador, solo funciona desde "en_transito",
  falla si el mismo comprador ya reservó ese producto
- GET /productos/{id}/reservas: admin o el productor dueño del producto
- PATCH /productos/{id}: edita categoria y/o precio de un borrador propio; falla si no es el
  dueño, si el producto ya está publicado, o si el precio es <= 0; la categoría debe ser una de
  las 8 (se normaliza a minúsculas sin tildes) y cualquier otra cosa -> 422
- POST /productos ya no existe (405): un producto solo nace de una cosecha aprobada
- POST /productos/interno/crear-desde-cosecha: sin el secreto correcto -> 403,
  con el secreto correcto crea el borrador esperado (sin precio/categoría, no visible en el
  catálogo)

Requiere una base de datos Postgres real accesible según comun/database.py (tipos UUID de
postgresql + create_all() al importar main) — no se puede sustituir por SQLite. No requiere
Redis real: cache.py se degrada a "sin caché" solo con que Redis no responda (ver su propio
docstring), así que un Redis inalcanzable en el entorno de test no rompe nada, solo hace que
cada GET pegue directo a Postgres.

Las operaciones sobre imágenes/publicar/editar
validan el perfil de productor llamando a PRODUCTORES_URL/productores/me con httpx.Client()
crudo (no un helper con circuit breaker) — se mockea reemplazando main.httpx.Client por un
stub, en vez de levantar un servicio de Productores real. Los productos que estos tests
necesitan como fixture se insertan directo en la base vía SessionLocal(), no a través de
POST /productos, para no depender de ese mock en cada test que no está probando ese endpoint
puntual.
"""
import uuid
from datetime import datetime

import pytest
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

import main
from comun.conftest import anotar_eventos, bandeja  # noqa: F401 - bandeja es una fixture
from comun.auth import verificar_token

client = TestClient(main.app)

# listar_mis_productos y publicar_producto declaran, además de Depends(requiere_rol(...)), un
# Depends(security) aparte (para reenviar el token crudo a Productores) — overridear solo
# verificar_token no alcanza para ese segundo, independiente HTTPBearer(): sin un header
# Authorization real en la petición, FastAPI lo rechaza con 401 antes de llegar al cuerpo del
# endpoint. El valor en sí no importa (verificar_token está overrideado y nunca lo decodifica).
HEADERS_AUTH = {"Authorization": "Bearer faketoken"}


@pytest.fixture(autouse=True)
def _circuito_hacia_productores_cerrado():
    """El breaker es un objeto del módulo: los tests que simulan a Productores caído no deben dejarlo abierto para el
    siguiente."""
    main.breaker_productores.close()
    yield
    main.breaker_productores.close()


def _auth(sub: str, rol: str = "productor"):
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": sub, "rol": rol}


class _RespuestaFalsa:
    def __init__(self, status_code, data):
        self.status_code = status_code
        self._data = data

    def json(self):
        return self._data


class _ClienteFalso:
    def __init__(self, status_code, data):
        self._status_code = status_code
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, *args, **kwargs):
        return _RespuestaFalsa(self._status_code, self._data)


def _mockear_productores_me(monkeypatch, productor_id: str, status_code: int = 200):
    """listar_mis_productos y publicar_producto resuelven el perfil del productor autenticado
    con un httpx.Client() crudo — se reemplaza acá por un stub que siempre devuelve la misma
    respuesta fija, sin tocar la red."""
    datos = {"id": productor_id, "nombre": "Productor de prueba"} if status_code == 200 else {}
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ClienteFalso(status_code, datos))


def _crear_producto_directo(**overrides) -> "main.models.Producto":
    db = main.SessionLocal()
    try:
        valores = dict(
            productor_id=uuid.uuid4(),
            productor_nombre="Productor Test",
            nombre="Producto Test",
            categoria="fruta",
            precio=10.0,
            stock=5,
            unidad_medida="kg",
            estado="disponible",
        )
        valores.update(overrides)
        producto = main.models.Producto(**valores)
        db.add(producto)
        db.commit()
        db.refresh(producto)
        db.expunge(producto)
        return producto
    finally:
        db.close()


def _agregar_imagen(producto_id) -> None:
    db = main.SessionLocal()
    try:
        db.add(main.models.ProductoImagen(producto_id=producto_id, url="https://ejemplo.test/img.jpg"))
        db.commit()
    finally:
        db.close()


# ============ GET /productos (catálogo público) ============

def test_listar_productos_incluye_en_transito_y_disponible_excluye_borrador():
    en_transito = _crear_producto_directo(nombre="En transito Test", estado="en_transito")
    disponible = _crear_producto_directo(nombre="Disponible Test", estado="disponible")
    borrador = _crear_producto_directo(nombre="Borrador Test", estado="borrador", precio=None, categoria=None)

    resp = client.get("/productos")
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    ids = {p["id"] for p in cuerpo}

    assert str(en_transito.id) in ids
    assert str(disponible.id) in ids
    assert str(borrador.id) not in ids

    fila_en_transito = next(p for p in cuerpo if p["id"] == str(en_transito.id))
    fila_disponible = next(p for p in cuerpo if p["id"] == str(disponible.id))
    assert fila_en_transito["estado"] == "en_transito"
    assert fila_disponible["estado"] == "disponible"


# ============ GET /productos/mios ============

def test_mios_trae_ambos_estados_del_productor_correcto(monkeypatch):
    productor_id = str(uuid.uuid4())
    borrador = _crear_producto_directo(
        productor_id=productor_id, nombre="Mi borrador", estado="borrador", precio=None, categoria=None,
    )
    disponible = _crear_producto_directo(
        productor_id=productor_id, nombre="Mi disponible", estado="disponible",
    )
    # Producto de otro productor: no debe aparecer.
    ajeno = _crear_producto_directo(nombre="Producto ajeno", estado="disponible")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.get("/productos/mios", headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text
    ids = {p["id"] for p in resp.json()}

    assert str(borrador.id) in ids
    assert str(disponible.id) in ids
    assert str(ajeno.id) not in ids

    fila_borrador = next(p for p in resp.json() if p["id"] == str(borrador.id))
    assert fila_borrador["estado"] == "borrador"


def test_mios_requiere_rol_productor():
    _auth(str(uuid.uuid4()), rol="comprador")
    resp = client.get("/productos/mios", headers=HEADERS_AUTH)
    assert resp.status_code == 403


# ============ PATCH /productos/{id}/publicar ============

def test_publicar_sin_precio_falla_400(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=productor_id, estado="borrador", precio=None, categoria="fruta",
    )
    _agregar_imagen(producto.id)

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}/publicar", headers=HEADERS_AUTH)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Agrega un precio mayor a 0 antes de publicar."


def test_publicar_sin_categoria_falla_400(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=productor_id, estado="borrador", precio=5.0, categoria=None,
    )
    _agregar_imagen(producto.id)

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}/publicar", headers=HEADERS_AUTH)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Elige una categoría antes de publicar."


def test_publicar_sin_imagen_falla_400(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=productor_id, estado="borrador", precio=5.0, categoria="fruta",
    )
    # Sin _agregar_imagen(...) a propósito.

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}/publicar", headers=HEADERS_AUTH)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Agrega al menos una imagen antes de publicar."


def test_publicar_con_todo_completo_funciona(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=productor_id, estado="borrador", precio=12.5, categoria="verdura",
    )
    _agregar_imagen(producto.id)

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}/publicar", headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text
    # Transiciona a "en_transito", no directo a "disponible" — todavía tiene que llegar
    # físicamente al almacén y ser confirmado por un Admin.
    assert resp.json()["estado"] == "en_transito"

    # Ya visible en el catálogo público (reservable, aunque no comprable todavía).
    catalogo = client.get("/productos")
    assert catalogo.status_code == 200, catalogo.text
    ids_catalogo = {p["id"] for p in catalogo.json()}
    assert str(producto.id) in ids_catalogo


def test_publicar_ya_publicado_falla_400(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="disponible")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}/publicar", headers=HEADERS_AUTH)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Este producto ya está publicado"


def test_publicar_producto_ajeno_falla_403(monkeypatch):
    dueño_real = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=dueño_real, estado="borrador", precio=5.0, categoria="fruta",
    )
    _agregar_imagen(producto.id)

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, str(uuid.uuid4()))  # otro productor autenticado

    resp = client.patch(f"/productos/{producto.id}/publicar", headers=HEADERS_AUTH)
    assert resp.status_code == 403


# ============ PATCH /productos/{id}/confirmar-llegada-almacen ============

def _mockear_cadena(monkeypatch, status=200, roto=False):
    """La llegada se registra en Certificación con un httpx.post directo: se reemplaza por un stub que
    guarda cada (url, kwargs) para comprobar qué se le mandó, sin tocar la red."""
    llamadas = []

    def falso_post(url, **kwargs):
        llamadas.append((url, kwargs))
        if roto:
            raise main.httpx.RequestError("boom")
        return _RespuestaFalsa(status, {"creado": True, "indice": 2})

    monkeypatch.setattr(main.httpx, "post", falso_post)
    monkeypatch.setattr(main, "PRODUCTOS_A_CERTIFICACION_SECRETO", "secreto-de-prueba-certificacion")
    monkeypatch.setattr(main, "_lo_que_manda_ahora", lambda token, envio_id: None)  # sin recojo (test_lo_tengo_yo.py)
    return llamadas


def _confirmar_llegada(producto, cantidad, **extra):
    """Como el admin que ve en su pantalla lo que declaró el productor (su stock mientras viaja)."""
    return client.patch(
        f"/productos/{producto.id}/confirmar-llegada-almacen",
        json={"cantidad_recibida": cantidad, "cantidad_declarada": producto.stock, **extra}, headers=HEADERS_AUTH,
    )


def _estado_y_stock(producto_id):
    db = main.SessionLocal()
    try:
        fila = db.query(main.models.Producto).filter(main.models.Producto.id == producto_id).first()
        return fila.estado, fila.stock
    finally:
        db.close()


def test_confirmar_llegada_con_toda_la_cantidad_declarada_funciona(monkeypatch):
    producto = _crear_producto_directo(estado="en_transito", stock=50)
    llamadas = _mockear_cadena(monkeypatch)

    _auth(str(uuid.uuid4()), rol="admin")
    resp = _confirmar_llegada(producto, 50)

    assert resp.status_code == 200, resp.text
    assert resp.json()["estado"] == "disponible"
    assert _estado_y_stock(producto.id) == ("disponible", 50)
    # queda escrito en la cadena, con el secreto del par Productos -> Certificación
    assert len(llamadas) == 1
    url, kwargs = llamadas[0]
    assert url.endswith(f"/certificacion/{producto.id}/llegada-almacen")
    assert kwargs["headers"] == {"X-Servicio-Secreto": "secreto-de-prueba-certificacion"}
    assert "50 kg" in kwargs["json"]["datos"] and "cantidad completa" in kwargs["json"]["datos"]


def test_confirmar_llegada_con_menos_cantidad_deja_el_stock_en_lo_recibido_y_la_diferencia_en_la_cadena(monkeypatch):
    """Antes no se registraba ninguna cantidad: el stock seguía siendo lo que el productor declaró, aunque
    en el almacén hubiera llegado menos."""
    producto = _crear_producto_directo(estado="en_transito", stock=50, nombre="Papa Nativa")
    llamadas = _mockear_cadena(monkeypatch)

    _auth(str(uuid.uuid4()), rol="admin")
    resp = _confirmar_llegada(producto, 48, observaciones="  2 cajas golpeadas  ")

    assert resp.status_code == 200, resp.text
    assert resp.json()["stock"] == 48
    assert _estado_y_stock(producto.id) == ("disponible", 48)
    texto = llamadas[0][1]["json"]["datos"]
    assert "48 kg de Papa Nativa" in texto
    assert "2 kg menos de las 50 declaradas" in texto
    assert texto.endswith("Observaciones: 2 cajas golpeadas")


def test_no_puede_llegar_mas_de_lo_declarado_por_el_productor(monkeypatch):
    """La cantidad declarada es la que certificó la cosecha aprobada: recibir más inflaría el stock por
    encima de lo certificado."""
    producto = _crear_producto_directo(estado="en_transito", stock=50)
    llamadas = _mockear_cadena(monkeypatch)

    _auth(str(uuid.uuid4()), rol="admin")
    resp = _confirmar_llegada(producto, 51)

    assert resp.status_code == 422, resp.text
    assert "50 kg" in resp.json()["detail"]
    assert _estado_y_stock(producto.id) == ("en_transito", 50)
    assert llamadas == []


def test_la_cantidad_recibida_es_obligatoria_y_debe_ser_un_entero_positivo(monkeypatch):
    producto = _crear_producto_directo(estado="en_transito", stock=50)
    llamadas = _mockear_cadena(monkeypatch)
    _auth(str(uuid.uuid4()), rol="admin")

    for cantidad in (0, -3, "abc", 2.5, 10_000_000):
        resp = _confirmar_llegada(producto, cantidad)
        assert resp.status_code == 422, (cantidad, resp.text)
        assert _confirmar_llegada(producto, 50, cantidad_declarada=cantidad).status_code == 422
    for cuerpo in (None, {}, {"cantidad_recibida": 50}, {"cantidad_declarada": 50}):
        resp = client.patch(f"/productos/{producto.id}/confirmar-llegada-almacen", json=cuerpo, headers=HEADERS_AUTH)
        assert resp.status_code == 422
    assert _estado_y_stock(producto.id) == ("en_transito", 50)
    assert llamadas == []


def test_las_observaciones_de_la_llegada_se_acotan(monkeypatch):
    producto = _crear_producto_directo(estado="en_transito", stock=50)
    _mockear_cadena(monkeypatch)
    _auth(str(uuid.uuid4()), rol="admin")

    for observaciones in ("mal\u0000texto", "x" * (main.OBSERVACIONES_LLEGADA_MAXIMO + 1)):
        assert _confirmar_llegada(producto, 50, observaciones=observaciones).status_code == 422
    assert _estado_y_stock(producto.id) == ("en_transito", 50)


def test_sin_observaciones_o_en_blanco_la_cadena_no_lleva_esa_frase(monkeypatch):
    producto = _crear_producto_directo(estado="en_transito", stock=50)
    llamadas = _mockear_cadena(monkeypatch)
    _auth(str(uuid.uuid4()), rol="admin")

    resp = _confirmar_llegada(producto, 50, observaciones="   ")

    assert resp.status_code == 200, resp.text
    assert "Observaciones" not in llamadas[0][1]["json"]["datos"]


def test_si_la_cadena_no_responde_o_rechaza_el_producto_sigue_en_transito(monkeypatch):
    """Ningún producto pasa a "disponible" sin su registro de llegada: el Admin reintenta."""
    _auth(str(uuid.uuid4()), rol="admin")

    producto = _crear_producto_directo(estado="en_transito", stock=50)
    _mockear_cadena(monkeypatch, roto=True)
    resp = _confirmar_llegada(producto, 50)
    assert resp.status_code == 503, resp.text
    assert "sigue en tránsito" in resp.json()["detail"]
    assert _estado_y_stock(producto.id) == ("en_transito", 50)

    _mockear_cadena(monkeypatch, status=500)
    assert _confirmar_llegada(producto, 50).status_code == 503
    assert _estado_y_stock(producto.id) == ("en_transito", 50)

    # y al reintentar cuando Certificación responde, funciona
    _mockear_cadena(monkeypatch)
    assert _confirmar_llegada(producto, 50).status_code == 200
    assert _estado_y_stock(producto.id) == ("disponible", 50)


def test_confirmar_dos_veces_la_llegada_no_registra_dos_eventos(monkeypatch):
    producto = _crear_producto_directo(estado="en_transito", stock=50)
    llamadas = _mockear_cadena(monkeypatch)
    _auth(str(uuid.uuid4()), rol="admin")

    assert _confirmar_llegada(producto, 50).status_code == 200
    segunda = _confirmar_llegada(producto, 50)

    assert segunda.status_code == 400, segunda.text
    assert len(llamadas) == 1


def test_confirmar_llegada_falla_si_no_esta_en_transito(monkeypatch):
    producto = _crear_producto_directo(estado="borrador", precio=None, categoria=None)
    llamadas = _mockear_cadena(monkeypatch)

    _auth(str(uuid.uuid4()), rol="admin")
    resp = _confirmar_llegada(producto, 5)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Este producto no está en tránsito hacia el almacén"
    assert llamadas == []


def test_confirmar_llegada_de_un_producto_que_no_existe_o_con_id_mal_formado(monkeypatch):
    _mockear_cadena(monkeypatch)
    _auth(str(uuid.uuid4()), rol="admin")

    for producto_id, codigo in ((uuid.uuid4(), 404), ("no-es-uuid", 422)):
        resp = client.patch(f"/productos/{producto_id}/confirmar-llegada-almacen", headers=HEADERS_AUTH,
                            json={"cantidad_recibida": 5, "cantidad_declarada": 5})
        assert resp.status_code == codigo


def test_confirmar_llegada_requiere_admin(monkeypatch):
    producto = _crear_producto_directo(estado="en_transito")
    llamadas = _mockear_cadena(monkeypatch)

    for rol in ("productor", "comprador", "verificador", "repartidor"):
        _auth(str(uuid.uuid4()), rol=rol)
        resp = client.patch(
            f"/productos/{producto.id}/confirmar-llegada-almacen",
            json={"cantidad_recibida": 1, "cantidad_declarada": 1}, headers=HEADERS_AUTH
        )
        assert resp.status_code == 403, (rol, resp.text)
    assert _estado_y_stock(producto.id)[0] == "en_transito"
    assert llamadas == []


def test_confirmar_llegada_publica_un_evento_por_cada_reserva(monkeypatch):
    """No se levanta un RabbitMQ real: los eventos quedan en la bandeja de salida y se anotan al registrarse
    (anotar_eventos), mismo criterio que _mockear_productores_me con httpx."""
    producto = _crear_producto_directo(estado="en_transito")
    comprador_1 = str(uuid.uuid4())
    comprador_2 = str(uuid.uuid4())

    _auth(comprador_1, rol="comprador")
    resp1 = client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH)
    assert resp1.status_code == 200, resp1.text

    _auth(comprador_2, rol="comprador")
    resp2 = client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH)
    assert resp2.status_code == 200, resp2.text

    anotados = []
    anotar_eventos(monkeypatch, main, anotados)
    _mockear_cadena(monkeypatch)

    _auth(str(uuid.uuid4()), rol="admin")
    resp = _confirmar_llegada(producto, producto.stock)
    assert resp.status_code == 200, resp.text

    assert len(anotados) == 3
    llegada, *eventos = anotados
    # envio_almacen_id (2026-12-21): cada envío al almacén tiene su llegada; este es el primero, nacido al confirmar.
    assert uuid.UUID(llegada.pop("envio_almacen_id"))
    assert llegada == {"evento": "llegada_almacen", "producto_id": str(producto.id), "productor_id": str(producto.productor_id),
                       "cantidad_recibida": producto.stock, "cantidad": producto.stock, "nombre": producto.nombre,
                       "productor_nombre": "Productor Test", "unidad_medida": "kg", "equivalencia_kg": None,
                       "unidades_alternativas": []}
    for evento in eventos:
        assert evento["evento"] == "producto_disponible"
        assert evento["producto_id"] == str(producto.id)
        assert evento["nombre_producto"] == producto.nombre
    assert {e["usuario_id"] for e in eventos} == {comprador_1, comprador_2}


def test_confirmar_llegada_sin_reservas_solo_avisa_la_llegada(monkeypatch):
    producto = _crear_producto_directo(estado="en_transito")

    anotados = []
    anotar_eventos(monkeypatch, main, anotados)
    _mockear_cadena(monkeypatch)

    _auth(str(uuid.uuid4()), rol="admin")
    resp = _confirmar_llegada(producto, producto.stock)
    assert resp.status_code == 200, resp.text
    [llegada] = anotados
    assert llegada["evento"] == "llegada_almacen"


def test_con_rabbitmq_caido_la_llegada_al_almacen_se_confirma_y_su_aviso_queda_en_la_bandeja(monkeypatch, bandeja):
    producto = _crear_producto_directo(estado="en_transito")
    _mockear_cadena(monkeypatch)
    monkeypatch.setattr("pika.BlockingConnection",
                        MagicMock(side_effect=AssertionError("la petición no debe conectarse a RabbitMQ")))

    _auth(str(uuid.uuid4()), rol="admin")
    resp = _confirmar_llegada(producto, producto.stock)

    assert resp.status_code == 200, resp.text
    assert _estado_y_stock(producto.id)[0] == "disponible"
    [aviso] = [m for m in bandeja("llegada_almacen") if m["producto_id"] == str(producto.id)]
    assert aviso["productor_id"] == str(producto.productor_id) and aviso["evento_id"]


# ============ POST /productos/{id}/reservar ============

def test_reservar_en_transito_funciona():
    producto = _crear_producto_directo(estado="en_transito")

    _auth(str(uuid.uuid4()), rol="comprador")
    resp = client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text
    assert resp.json()["producto_id"] == str(producto.id)


def test_reservar_producto_disponible_falla_400():
    producto = _crear_producto_directo(estado="disponible")

    _auth(str(uuid.uuid4()), rol="comprador")
    resp = client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH)
    assert resp.status_code == 400
    assert "en tránsito" in resp.json()["detail"]


def test_reservar_dos_veces_el_mismo_comprador_falla_400():
    producto = _crear_producto_directo(estado="en_transito")
    comprador_id = str(uuid.uuid4())

    _auth(comprador_id, rol="comprador")
    primera = client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH)
    assert primera.status_code == 200, primera.text

    segunda = client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH)
    assert segunda.status_code == 400
    assert segunda.json()["detail"] == "Ya reservaste este producto"


def test_mis_reservas_y_ya_no_me_avises():
    producto = _crear_producto_directo(estado="en_transito")
    otro = _crear_producto_directo(estado="en_transito")
    yo, vecino = str(uuid.uuid4()), str(uuid.uuid4())
    _auth(vecino, rol="comprador")
    assert client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH).status_code == 200
    _auth(yo, rol="comprador")
    assert client.get("/productos/mis-reservas", headers=HEADERS_AUTH).json()["productos"] == []
    assert client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH).status_code == 200
    assert client.get("/productos/mis-reservas", headers=HEADERS_AUTH).json()["productos"] == [str(producto.id)]

    assert client.delete(f"/productos/{otro.id}/reservar", headers=HEADERS_AUTH).status_code == 404
    assert client.delete(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH).status_code == 200
    assert client.get("/productos/mis-reservas", headers=HEADERS_AUTH).json()["productos"] == []
    _auth(vecino, rol="comprador")  # la del vecino sigue en pie
    assert client.get("/productos/mis-reservas", headers=HEADERS_AUTH).json()["productos"] == [str(producto.id)]


def test_mis_reservas_es_solo_para_compradores():
    _auth(str(uuid.uuid4()), rol="productor")
    assert client.get("/productos/mis-reservas", headers=HEADERS_AUTH).status_code == 403


# ============ GET /productos/{id}/reservas ============

def test_listar_reservas_admin_funciona():
    producto = _crear_producto_directo(estado="en_transito")
    _auth(str(uuid.uuid4()), rol="comprador")
    client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH)

    _auth(str(uuid.uuid4()), rol="admin")
    resp = client.get(f"/productos/{producto.id}/reservas", headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text
    assert len(resp.json()) == 1


def test_listar_reservas_productor_dueno_funciona(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="en_transito")

    _auth(str(uuid.uuid4()), rol="comprador")
    client.post(f"/productos/{producto.id}/reservar", headers=HEADERS_AUTH)

    _auth(str(uuid.uuid4()), rol="productor")
    _mockear_productores_me(monkeypatch, productor_id)
    resp = client.get(f"/productos/{producto.id}/reservas", headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text
    assert len(resp.json()) == 1


def test_listar_reservas_productor_ajeno_falla_403(monkeypatch):
    producto = _crear_producto_directo(productor_id=str(uuid.uuid4()), estado="en_transito")

    _auth(str(uuid.uuid4()), rol="productor")
    _mockear_productores_me(monkeypatch, str(uuid.uuid4()))  # otro productor autenticado
    resp = client.get(f"/productos/{producto.id}/reservas", headers=HEADERS_AUTH)
    assert resp.status_code == 403


# ============ Unidades alternativas (POST/GET/PATCH/DELETE) ============

def test_crear_unidad_alternativa_valida(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, unidad_medida="kg")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "saco", "precio": 45.0, "factor_a_base": 10.0},
        headers=HEADERS_AUTH,
    )
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["unidad"] == "saco"
    assert float(cuerpo["precio"]) == 45.0
    assert float(cuerpo["factor_a_base"]) == 10.0

    listado = client.get(f"/productos/{producto.id}/unidades")
    assert listado.status_code == 200, listado.text
    assert len(listado.json()) == 1


def test_crear_unidad_alternativa_duplica_base_falla_400(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, unidad_medida="kg")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "kg", "precio": 5.0, "factor_a_base": 1.0},
        headers=HEADERS_AUTH,
    )
    assert resp.status_code == 400


def test_crear_unidad_alternativa_duplicada_falla_400(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, unidad_medida="kg")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    primera = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "saco", "precio": 45.0, "factor_a_base": 10.0},
        headers=HEADERS_AUTH,
    )
    assert primera.status_code == 200, primera.text

    segunda = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "saco", "precio": 50.0, "factor_a_base": 12.0},
        headers=HEADERS_AUTH,
    )
    assert segunda.status_code == 400


def test_crear_unidad_alternativa_no_dueno_falla_403(monkeypatch):
    dueño_real = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=dueño_real, unidad_medida="kg")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, str(uuid.uuid4()))  # otro productor autenticado

    resp = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "saco", "precio": 45.0, "factor_a_base": 10.0},
        headers=HEADERS_AUTH,
    )
    assert resp.status_code == 403


def test_crear_unidad_alternativa_no_valida_falla_422(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, unidad_medida="kg")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "tonelada", "precio": 500.0, "factor_a_base": 1000.0},
        headers=HEADERS_AUTH,
    )
    assert resp.status_code == 422


def test_actualizar_unidad_alternativa_precio_y_factor(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, unidad_medida="kg")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    creada = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "saco", "precio": 45.0, "factor_a_base": 10.0},
        headers=HEADERS_AUTH,
    ).json()

    resp = client.patch(
        f"/productos/unidades/{creada['id']}",
        json={"precio": 48.0, "factor_a_base": 11.0},
        headers=HEADERS_AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert float(resp.json()["precio"]) == 48.0
    assert float(resp.json()["factor_a_base"]) == 11.0


def test_eliminar_unidad_alternativa(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, unidad_medida="kg")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    creada = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "saco", "precio": 45.0, "factor_a_base": 10.0},
        headers=HEADERS_AUTH,
    ).json()

    resp = client.delete(f"/productos/unidades/{creada['id']}", headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text

    listado = client.get(f"/productos/{producto.id}/unidades")
    assert listado.json() == []


def test_listar_productos_incluye_unidades_alternativas(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, unidad_medida="kg", estado="disponible")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)
    creada = client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "saco", "precio": 45.0, "factor_a_base": 10.0},
        headers=HEADERS_AUTH,
    )
    assert creada.status_code == 200, creada.text

    catalogo = client.get("/productos")
    assert catalogo.status_code == 200, catalogo.text
    fila = next(p for p in catalogo.json() if p["id"] == str(producto.id))
    assert len(fila["unidades_alternativas"]) == 1
    assert fila["unidades_alternativas"][0]["unidad"] == "saco"
    assert float(fila["unidades_alternativas"][0]["precio"]) == 45.0


def test_obtener_producto_incluye_unidades_alternativas(monkeypatch):
    productor_id = str(uuid.uuid4())
    # Tubérculo: se vende por arroba (una fruta ya no, ver H1).
    producto = _crear_producto_directo(productor_id=productor_id, unidad_medida="kg", categoria="tuberculo")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)
    client.post(
        f"/productos/{producto.id}/unidades",
        json={"unidad": "arroba", "precio": 30.0, "factor_a_base": 11.5},
        headers=HEADERS_AUTH,
    )

    detalle = client.get(f"/productos/{producto.id}")
    assert detalle.status_code == 200, detalle.text
    assert len(detalle.json()["unidades_alternativas"]) == 1
    assert detalle.json()["unidades_alternativas"][0]["unidad"] == "arroba"


# ============ PATCH /productos/{id} (editar categoria/precio de un borrador) ============

def test_actualizar_categoria_sola(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=productor_id, estado="borrador", precio=None, categoria=None,
    )

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}", json={"categoria": "verdura"}, headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text
    assert resp.json()["categoria"] == "verdura"
    assert resp.json()["precio"] is None


def test_actualizar_precio_solo(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=productor_id, estado="borrador", precio=None, categoria="fruta",
    )

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}", json={"precio": 15.5}, headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text
    assert float(resp.json()["precio"]) == 15.5
    assert resp.json()["categoria"] == "fruta"


def test_actualizar_categoria_y_precio_juntos(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=productor_id, estado="borrador", precio=None, categoria=None,
    )

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(
        f"/productos/{producto.id}", json={"categoria": "tuberculo", "precio": 8.0}, headers=HEADERS_AUTH,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["categoria"] == "tuberculo"
    assert float(resp.json()["precio"]) == 8.0


def test_actualizar_producto_ajeno_falla_403(monkeypatch):
    dueño_real = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=dueño_real, estado="borrador", precio=None, categoria=None)

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, str(uuid.uuid4()))  # otro productor autenticado

    resp = client.patch(f"/productos/{producto.id}", json={"precio": 9.0}, headers=HEADERS_AUTH)
    assert resp.status_code == 403


def test_actualizar_producto_ya_publicado_falla_400(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="disponible")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}", json={"precio": 20.0}, headers=HEADERS_AUTH)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Solo se puede editar un producto mientras está en borrador"


def test_actualizar_precio_invalido_falla_422(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="borrador", precio=None, categoria="fruta")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}", json={"precio": 0}, headers=HEADERS_AUTH)
    assert resp.status_code == 422


# ============ POST /productos/interno/crear-desde-cosecha ============

def test_crear_desde_cosecha_sin_secreto_falla_403():
    resp = client.post(
        "/productos/interno/crear-desde-cosecha",
        json={
            "productor_id": str(uuid.uuid4()),
            "productor_nombre": "Chacra de Juana",
            "nombre": "Papa Nativa",
            "unidad_medida": "kg",
            "stock": 50,
            "registro_produccion_id": str(uuid.uuid4()),
        },
        headers={"X-Servicio-Secreto": "secreto-incorrecto"},
    )
    assert resp.status_code == 403


def test_crear_desde_cosecha_con_secreto_crea_borrador():
    productor_id = str(uuid.uuid4())
    registro_id = str(uuid.uuid4())

    resp = client.post(
        "/productos/interno/crear-desde-cosecha",
        json={
            "productor_id": productor_id,
            "productor_nombre": "Chacra de Juana",
            "nombre": "Papa Nativa",
            "unidad_medida": "kg",
            "stock": 50,
            "registro_produccion_id": registro_id,
        },
        headers={"X-Servicio-Secreto": main.PRODUCTORES_A_PRODUCTOS_SECRETO},
    )
    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["estado"] == "borrador"
    assert cuerpo["precio"] is None
    assert cuerpo["categoria"] is None
    assert cuerpo["productor_id"] == productor_id
    assert cuerpo["productor_nombre"] == "Chacra de Juana"
    assert cuerpo["registro_produccion_id"] == registro_id
    assert cuerpo["stock"] == 50

    # No debe aparecer en el catálogo público todavía.
    catalogo = client.get("/productos")
    assert catalogo.status_code == 200, catalogo.text
    ids_catalogo = {p["id"] for p in catalogo.json()}
    assert cuerpo["id"] not in ids_catalogo


def test_crear_desde_cosecha_con_equivalencia_kg_se_propaga_y_aparece_en_get():
    """Producto con unidad base "litro" — equivalencia_kg viaja en el body (mismo criterio que
    RegistroProduccion.equivalencia_kg en Productores) y queda visible en GET /productos/{id},
    que es lo que Pedidos necesita para calcular peso real (ver crear_pedido en pedidos/main.py)."""
    resp = client.post(
        "/productos/interno/crear-desde-cosecha",
        json={
            "productor_id": str(uuid.uuid4()),
            "productor_nombre": "Chacra de Juana",
            "nombre": "Leche de cabra",
            "unidad_medida": "litro",
            "stock": 20,
            "registro_produccion_id": str(uuid.uuid4()),
            "equivalencia_kg": 1.03,
        },
        headers={"X-Servicio-Secreto": main.PRODUCTORES_A_PRODUCTOS_SECRETO},
    )
    assert resp.status_code == 200, resp.text
    producto_id = resp.json()["id"]
    assert float(resp.json()["equivalencia_kg"]) == 1.03

    # nace como borrador: el detalle de un borrador solo lo ve su productor o el admin (aquí, un admin)
    detalle = client.get(f"/productos/{producto_id}", headers=_con_sesion(uuid.uuid4(), "admin"))
    assert detalle.status_code == 200, detalle.text
    assert float(detalle.json()["equivalencia_kg"]) == 1.03


def test_crear_desde_cosecha_unidad_no_kg_sin_equivalencia_falla_422():
    resp = client.post(
        "/productos/interno/crear-desde-cosecha",
        json={
            "productor_id": str(uuid.uuid4()),
            "productor_nombre": "Chacra de Juana",
            "nombre": "Leche de cabra",
            "unidad_medida": "litro",
            "stock": 20,
            "registro_produccion_id": str(uuid.uuid4()),
        },
        headers={"X-Servicio-Secreto": main.PRODUCTORES_A_PRODUCTOS_SECRETO},
    )
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == (
        "Cuando la unidad de medida no es 'kg', debes indicar la equivalencia a kg (ej. 1 litro = X kg)"
    )


def test_crear_desde_cosecha_en_kg_deja_equivalencia_null():
    resp = client.post(
        "/productos/interno/crear-desde-cosecha",
        json={
            "productor_id": str(uuid.uuid4()),
            "productor_nombre": "Chacra de Juana",
            "nombre": "Papa Nativa",
            "unidad_medida": "kg",
            "stock": 50,
            "registro_produccion_id": str(uuid.uuid4()),
        },
        headers={"X-Servicio-Secreto": main.PRODUCTORES_A_PRODUCTOS_SECRETO},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["equivalencia_kg"] is None


def test_crear_desde_cosecha_duplicado_falla_409():
    # Simula el reintento de Productores tras un fallo de red que sí había llegado a crear el
    # producto la primera vez: mismo registro_produccion_id, segunda llamada.
    payload = {
        "productor_id": str(uuid.uuid4()),
        "productor_nombre": "Chacra de Juana",
        "nombre": "Papa Nativa",
        "unidad_medida": "kg",
        "stock": 50,
        "registro_produccion_id": str(uuid.uuid4()),
    }
    headers = {"X-Servicio-Secreto": main.PRODUCTORES_A_PRODUCTOS_SECRETO}

    primera = client.post("/productos/interno/crear-desde-cosecha", json=payload, headers=headers)
    assert primera.status_code == 200, primera.text

    segunda = client.post("/productos/interno/crear-desde-cosecha", json=payload, headers=headers)
    assert segunda.status_code == 409
    # Con el id: sin él, Productores no podría sellar el bloque de la cosecha que quedó a medias.
    assert segunda.json() == {"detail": "Ya existe un producto para esta cosecha.", "id": primera.json()["id"]}

    # A otro agricultor (un id que no es suyo) no se le dice cuál es.
    ajena = client.post("/productos/interno/crear-desde-cosecha", json={**payload, "productor_id": str(uuid.uuid4())}, headers=headers)
    assert ajena.status_code == 409 and "id" not in ajena.json()


def test_el_reintento_de_una_cosecha_pone_al_dia_el_borrador_que_nadie_toco():
    """La primera vez Productores no recibió la respuesta y no guardó la cosecha: el agricultor pudo corregir la cantidad
    antes de volver a enviar. El borrador tiene que quedar con lo que se registró al final."""
    headers = {"X-Servicio-Secreto": main.PRODUCTORES_A_PRODUCTOS_SECRETO}
    base = {"productor_id": str(uuid.uuid4()), "productor_nombre": "Chacra de Juana", "nombre": "Huevos de campo",
            "unidad_medida": "unidad", "equivalencia_kg": 0.06, "stock": 300, "cantidad_cosechada": 300,
            "unidades_permitidas": ["unidad"], "categoria": "huevo"}

    def crear(**cambios):
        return client.post("/productos/interno/crear-desde-cosecha", json={**base, **cambios}, headers=headers)

    def fila(producto_id):
        db = main.SessionLocal()
        try:
            p = db.get(main.models.Producto, producto_id)
            return p.nombre, p.stock, p.cantidad_cosechada, p.unidad_medida, float(p.equivalencia_kg or 0), p.estado
        finally:
            db.close()

    registro = str(uuid.uuid4())
    producto_id = crear(registro_produccion_id=registro).json()["id"]
    corregido = crear(registro_produccion_id=registro, nombre="Huevos criollos", stock=360, cantidad_cosechada=360, equivalencia_kg=0.05)
    assert corregido.status_code == 409 and corregido.json()["id"] == producto_id
    assert fila(producto_id) == ("Huevos criollos", 360, 360, "unidad", 0.05, "borrador")

    # Uno que el agricultor ya empezó a completar no se toca: con precio, con el reparto cambiado o con una venta anotada.
    def con_precio(db, p):
        p.precio = 1

    def con_reparto(db, p):
        p.stock = 100

    def con_venta(db, p):
        db.add(main.models.VentaFuera(producto_id=p.id, productor_id=p.productor_id, cantidad=5, fecha_venta=datetime.utcnow()))

    for tocar in (con_precio, con_reparto, con_venta):
        registro = str(uuid.uuid4())
        producto_id = crear(registro_produccion_id=registro).json()["id"]
        db = main.SessionLocal()
        try:
            tocar(db, db.get(main.models.Producto, producto_id))
            db.commit()
        finally:
            db.close()
        antes = fila(producto_id)
        otra = crear(registro_produccion_id=registro, stock=360, cantidad_cosechada=360)
        assert otra.status_code == 409 and otra.json()["id"] == producto_id
        assert fila(producto_id) == antes, tocar.__name__


# ============ Categoría validada en el servidor + POST /productos cerrado ============

def test_post_productos_ya_no_existe():
    """POST /productos dejaba a cualquier productor crear un producto "disponible" sin cosecha ni
    verificación, con precio y stock libres. Ya no existe: un producto solo nace de una cosecha
    aprobada (POST /productos/interno/crear-desde-cosecha, con secreto de servicio)."""
    _auth(str(uuid.uuid4()))
    resp = client.post(
        "/productos",
        json={"nombre": "QA falso", "categoria": "fruta", "precio": -5, "stock": 999},
        headers=HEADERS_AUTH,
    )
    assert resp.status_code == 405


def test_actualizar_categoria_no_valida_falla_422(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="borrador", precio=None, categoria=None)

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    for basura in ['"><img src=x onerror=alert(1)>', "Hortaliza", "<b>fruta</b>", ""]:
        resp = client.patch(f"/productos/{producto.id}", json={"categoria": basura}, headers=HEADERS_AUTH)
        assert resp.status_code == 422, (basura, resp.text)

    # y el borrador no cambió
    db = main.SessionLocal()
    try:
        assert db.query(main.models.Producto).get(producto.id).categoria is None
    finally:
        db.close()


def test_actualizar_categoria_se_normaliza_a_minusculas_sin_tildes(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="borrador", precio=None, categoria=None)

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    for escrito, canonico in [("Tubérculo ", "tuberculo"), ("LÁCTEO", "lacteo"), ("Fruta", "fruta")]:
        resp = client.patch(f"/productos/{producto.id}", json={"categoria": escrito}, headers=HEADERS_AUTH)
        assert resp.status_code == 200, (escrito, resp.text)
        assert resp.json()["categoria"] == canonico


def test_publicar_con_categoria_no_valida_falla_400(monkeypatch):
    """Defensa en profundidad: aunque un borrador llegara con una categoría sucia (dato viejo o
    escrito directo en la base), no se puede publicar."""
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(
        productor_id=productor_id, estado="borrador", precio=10.0, categoria='"><img src=x onerror=alert(1)>',
    )
    _agregar_imagen(producto.id)

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{producto.id}/publicar", headers=HEADERS_AUTH)
    assert resp.status_code == 400
    assert resp.json()["detail"] == "Elige una categoría válida antes de publicar."


# ============ Números finitos y textos acotados ============

def _con_json_crudo(metodo, ruta, texto_json):
    """JSON.stringify no puede producir NaN ni Infinity, pero cualquier otro cliente de la API sí."""
    return client.request(metodo, ruta, content=texto_json, headers={**HEADERS_AUTH, "Content-Type": "application/json"})


def test_actualizar_precio_no_finito_o_gigante_falla_422(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="borrador", precio=None, categoria="fruta")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    for valor in ("NaN", "Infinity", "-Infinity", "1e9", "100001"):
        resp = _con_json_crudo("PATCH", f"/productos/{producto.id}", '{"precio": %s}' % valor)
        assert resp.status_code == 422, (valor, resp.text)

    db = main.SessionLocal()
    try:
        assert db.query(main.models.Producto).get(producto.id).precio is None
    finally:
        db.close()


def test_unidad_alternativa_con_numeros_no_finitos_o_gigantes_falla_422(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="disponible")

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    for precio, factor in (("NaN", "10"), ("Infinity", "10"), ("100001", "10"), ("5", "NaN"), ("5", "Infinity"), ("5", "10001")):
        cuerpo = '{"unidad": "saco", "precio": %s, "factor_a_base": %s}' % (precio, factor)
        resp = _con_json_crudo("POST", f"/productos/{producto.id}/unidades", cuerpo)
        assert resp.status_code == 422, (precio, factor, resp.text)


class _ClientePorRuta(_ClienteFalso):
    """Responde según la ruta: Pedidos dice qué productos recibió el comprador, Usuarios su nombre."""
    def __init__(self, recibidos, estado_pedidos=200):
        self._recibidos, self._estado_pedidos = recibidos, estado_pedidos

    def get(self, url, *args, **kwargs):
        if "/pedidos/mios/productos-recibidos" in url:
            return _RespuestaFalsa(self._estado_pedidos, {"productos": [str(p) for p in self._recibidos]})
        return _RespuestaFalsa(200, {"nombre": "Rosa QA"})


def _resenar(producto_id, calificacion=5):
    return client.post(f"/productos/{producto_id}/resenas", json={"calificacion": calificacion, "comentario": "Rica"},
                       headers=HEADERS_AUTH)


def test_solo_califica_un_comprador_que_recibio_el_producto_y_una_sola_vez(monkeypatch):
    producto = _crear_producto_directo()
    otro = _crear_producto_directo()
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ClientePorRuta([producto.id]))
    _auth(str(uuid.uuid4()), "comprador")

    respuesta = _resenar(otro.id)
    assert respuesta.status_code == 403 and "recibió" in respuesta.json()["detail"]
    respuesta = _resenar(producto.id)
    assert respuesta.status_code == 200 and respuesta.json()["usuario_nombre"] == "Rosa QA"
    assert _resenar(producto.id, 1).status_code == 409
    assert [r["calificacion"] for r in client.get(f"/productos/{producto.id}/resenas").json()] == [5]


def test_un_agricultor_no_califica_y_sin_pedidos_no_se_acepta(monkeypatch):
    producto = _crear_producto_directo()
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ClientePorRuta([producto.id]))
    _auth(str(uuid.uuid4()), "productor")
    assert _resenar(producto.id).status_code == 403

    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ClientePorRuta([producto.id], estado_pedidos=503))
    _auth(str(uuid.uuid4()), "comprador")
    assert _resenar(producto.id).status_code == 503
    assert client.get(f"/productos/{producto.id}/resenas").json() == []


def test_la_lista_publica_de_resenas_no_muestra_el_nombre_completo():
    producto = _crear_producto_directo()
    db = main.SessionLocal()
    try:
        for nombre in ("Rosa Quispe Huamán", "Juan", ""):
            db.add(main.models.Resena(producto_id=producto.id, usuario_id=uuid.uuid4(), usuario_nombre=nombre, calificacion=5))
        db.commit()
    finally:
        db.close()
    nombres = sorted(r["usuario_nombre"] for r in client.get(f"/productos/{producto.id}/resenas").json())
    assert nombres == ["Comprador", "Juan", "Rosa Q."]
    assert main._nombre_publico("  maría   elena  ") == "maría E."


def test_el_agricultor_escribe_la_descripcion_del_borrador_y_se_ve_en_el_detalle(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="borrador")
    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)

    texto = "  Papa amarilla de altura, cosechada a mano. Ideal para puré.  "
    resp = client.patch(f"/productos/{producto.id}", json={"descripcion": texto}, headers=HEADERS_AUTH)
    assert resp.status_code == 200, resp.text
    assert resp.json()["descripcion"] == texto.strip()
    # el detalle de un borrador lo decodifica usuario_opcional con un token firmado de verdad
    detalle = client.get(f"/productos/{producto.id}", headers=_con_sesion(uuid.uuid4(), "productor"))
    assert detalle.status_code == 200, detalle.text
    assert detalle.json()["descripcion"] == texto.strip()
    assert client.get("/productos/mios", headers=HEADERS_AUTH).json()[0]["descripcion"] == texto.strip()

    # cambiar solo el precio no la borra; "" sí
    assert client.patch(f"/productos/{producto.id}", json={"precio": 4}, headers=HEADERS_AUTH).json()["descripcion"] == texto.strip()
    assert client.patch(f"/productos/{producto.id}", json={"descripcion": ""}, headers=HEADERS_AUTH).json()["descripcion"] is None


def test_la_descripcion_tiene_tope_y_no_acepta_caracteres_nulos(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, estado="borrador")
    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)
    for malo in ("x" * 601, "texto\u0000raro"):
        assert client.patch(f"/productos/{producto.id}", json={"descripcion": malo}, headers=HEADERS_AUTH).status_code == 422


def test_resena_y_busqueda_limitan_el_largo_del_texto():
    import pytest
    from pydantic import ValidationError

    assert main.ResenaCrear(calificacion=5, comentario="  Muy buena  ").comentario == "Muy buena"
    with pytest.raises(ValidationError):
        main.ResenaCrear(calificacion=5, comentario="x" * 1001)
    with pytest.raises(ValidationError):
        main.ResenaCrear(calificacion=5, comentario="mal\u0000texto")
    with pytest.raises(ValidationError):
        main.BusquedaRegistrar(termino="b" * 101)
    assert main.BusquedaRegistrar(termino="  papa ").termino == "papa"


# ============ Los secretos de servicio fallan cerrados ============

def test_los_endpoints_protegidos_por_secreto_rechazan_a_todos_si_el_secreto_no_esta_configurado(monkeypatch):
    """Antes cada guarda hacía `if cabecera != SECRETO`: con la variable de entorno sin definir
    (SECRETO = None) una petición sin cabecera (None) resultaba igual y PASABA. Ahora, sin secreto
    configurado, no pasa nadie; y con uno configurado solo pasa el correcto."""
    import uuid as _uuid
    protegidos = [
        ("DELETE", f"/productos/{_uuid.uuid4()}", None, "QA_LIMPIEZA_SECRETO"),
        ("POST", f"/productos/{_uuid.uuid4()}/stock/reponer", {"cantidad": 1}, "PAGOS_A_PRODUCTOS_SECRETO"),
        ("PATCH", f"/productos/{_uuid.uuid4()}/stock", {"cantidad": 1}, "PEDIDOS_A_PRODUCTOS_SECRETO"),
        ("POST", "/productos/interno/descontar-stock-lote", {"lineas": [{"producto_id": str(_uuid.uuid4()), "cantidad": 1}]}, "PEDIDOS_A_PRODUCTOS_SECRETO"),
        ("POST", "/productos/interno/reponer-stock-lote", {"lineas": [{"producto_id": str(_uuid.uuid4()), "cantidad": 1}]}, "PEDIDOS_A_PRODUCTOS_SECRETO"),
        ("POST", "/productos/interno/crear-desde-cosecha", {"productor_id": str(_uuid.uuid4()), "productor_nombre": "x", "nombre": "x", "stock": 1, "registro_produccion_id": str(_uuid.uuid4())}, "PRODUCTORES_A_PRODUCTOS_SECRETO"),
    ]
    for metodo, ruta, cuerpo, variable in protegidos:
        for valor in (None, ""):
            monkeypatch.setattr(main, variable, valor)
            sin_cabecera = client.request(metodo, ruta, json=cuerpo)
            assert sin_cabecera.status_code == 403, (ruta, valor, sin_cabecera.text)
            cabecera_vacia = client.request(metodo, ruta, json=cuerpo, headers={"X-Servicio-Secreto": ""})
            assert cabecera_vacia.status_code == 403, (ruta, valor, cabecera_vacia.text)

    # con el secreto configurado: el incorrecto no pasa y el correcto sí llega al endpoint
    metodo, ruta, cuerpo, variable = protegidos[0]
    monkeypatch.setattr(main, variable, "secreto-de-prueba")
    assert client.request(metodo, ruta, json=cuerpo, headers={"X-Servicio-Secreto": "otro"}).status_code == 403
    assert client.request(metodo, ruta, json=cuerpo, headers={"X-Servicio-Secreto": "secreto-de-prueba"}).status_code != 403



# ============ Descuento de stock en lote y estado del producto ============

SECRETO_PEDIDOS = "secreto-de-prueba-pedidos"


def _descontar_lote(monkeypatch, lineas, secreto=SECRETO_PEDIDOS):
    monkeypatch.setattr(main, "PEDIDOS_A_PRODUCTOS_SECRETO", SECRETO_PEDIDOS)
    headers = {"X-Servicio-Secreto": secreto} if secreto is not None else {}
    return client.post(
        "/productos/interno/descontar-stock-lote",
        json={"lineas": [{"producto_id": str(pid), "cantidad": cantidad} for pid, cantidad in lineas]},
        headers=headers,
    )


def _stock_de(producto_id):
    db = main.SessionLocal()
    try:
        return db.query(main.models.Producto).filter(main.models.Producto.id == producto_id).first().stock
    finally:
        db.close()


def test_descontar_lote_baja_el_stock_de_todas_las_lineas(monkeypatch):
    a = _crear_producto_directo(stock=10)
    b = _crear_producto_directo(stock=20)

    resp = _descontar_lote(monkeypatch, [(a.id, 3), (b.id, 5)])

    assert resp.status_code == 200, resp.text
    assert (_stock_de(a.id), _stock_de(b.id)) == (7, 15)


def test_descontar_lote_sin_el_secreto_correcto_falla_403_y_no_toca_el_stock(monkeypatch):
    a = _crear_producto_directo(stock=10)

    assert _descontar_lote(monkeypatch, [(a.id, 3)], secreto=None).status_code == 403
    assert _descontar_lote(monkeypatch, [(a.id, 3)], secreto="otro").status_code == 403
    assert _stock_de(a.id) == 10


def test_descontar_lote_es_todo_o_nada_si_una_linea_no_alcanza(monkeypatch):
    """Antes se descontaba línea por línea y no se miraba la respuesta: si la segunda fallaba, la primera
    ya estaba descontada y el pedido se creaba igual."""
    alcanza = _crear_producto_directo(stock=10)
    no_alcanza = _crear_producto_directo(stock=2)

    resp = _descontar_lote(monkeypatch, [(alcanza.id, 4), (no_alcanza.id, 3)])

    assert resp.status_code == 409, resp.text
    assert "Stock insuficiente" in resp.json()["detail"]
    assert (_stock_de(alcanza.id), _stock_de(no_alcanza.id)) == (10, 2)


def test_descontar_lote_suma_las_lineas_repetidas_del_mismo_producto(monkeypatch):
    """Dos líneas de 6 con stock 10: cada una por separado cabe, juntas no."""
    producto = _crear_producto_directo(stock=10)

    resp = _descontar_lote(monkeypatch, [(producto.id, 6), (producto.id, 6)])

    assert resp.status_code == 409, resp.text
    assert _stock_de(producto.id) == 10

    ok = _descontar_lote(monkeypatch, [(producto.id, 6), (producto.id, 4)])
    assert ok.status_code == 200, ok.text
    assert _stock_de(producto.id) == 0


def test_descontar_lote_solo_vende_productos_disponibles(monkeypatch):
    """Un producto en tránsito hacia el almacén (solo reservable) o un borrador no se compran por API."""
    disponible = _crear_producto_directo(stock=10)
    en_transito = _crear_producto_directo(stock=10, estado="en_transito")
    borrador = _crear_producto_directo(stock=10, estado="borrador", precio=None, categoria=None)

    for producto in (en_transito, borrador):
        resp = _descontar_lote(monkeypatch, [(disponible.id, 1), (producto.id, 1)])
        assert resp.status_code == 409, resp.text
        assert "no está disponible" in resp.json()["detail"]
        assert (_stock_de(disponible.id), _stock_de(producto.id)) == (10, 10)


def test_descontar_lote_con_un_producto_que_no_existe_falla_404(monkeypatch):
    existente = _crear_producto_directo(stock=10)

    resp = _descontar_lote(monkeypatch, [(existente.id, 1), (uuid.uuid4(), 1)])

    assert resp.status_code == 404, resp.text
    assert _stock_de(existente.id) == 10


def test_descontar_lote_redondea_hacia_arriba_una_cantidad_fraccionaria(monkeypatch):
    """1 arroba = 11,5 kg: el stock es un entero, así que se descuentan 12 (antes el PATCH con un
    número fraccionario se rechazaba y, como nadie miraba la respuesta, no se descontaba nada)."""
    producto = _crear_producto_directo(stock=20)

    resp = _descontar_lote(monkeypatch, [(producto.id, 11.5)])

    assert resp.status_code == 200, resp.text
    assert _stock_de(producto.id) == 8


def test_descontar_lote_rechaza_cantidades_negativas_cero_o_no_numericas(monkeypatch):
    """Con una cantidad negativa el stock subía en vez de bajar."""
    producto = _crear_producto_directo(stock=10)
    monkeypatch.setattr(main, "PEDIDOS_A_PRODUCTOS_SECRETO", SECRETO_PEDIDOS)
    headers = {"X-Servicio-Secreto": SECRETO_PEDIDOS}

    for cantidad in (-5, 0, "abc", 10_000_000):
        resp = client.post(
            "/productos/interno/descontar-stock-lote",
            json={"lineas": [{"producto_id": str(producto.id), "cantidad": cantidad}]},
            headers=headers,
        )
        assert resp.status_code == 422, (cantidad, resp.text)
    # NaN no es JSON válido pero Python lo emite y acepta: se manda como texto crudo
    resp = client.post(
        "/productos/interno/descontar-stock-lote",
        content='{"lineas": [{"producto_id": "%s", "cantidad": NaN}]}' % producto.id,
        headers={**headers, "Content-Type": "application/json"},
    )
    assert resp.status_code == 422, resp.text
    for cuerpo in ({"lineas": []}, {"lineas": [{"producto_id": "no-es-uuid", "cantidad": 1}]}):
        assert client.post("/productos/interno/descontar-stock-lote", json=cuerpo, headers=headers).status_code == 422
    assert _stock_de(producto.id) == 10


def test_el_descuento_y_la_reposicion_individuales_tampoco_aceptan_cantidades_negativas(monkeypatch):
    producto = _crear_producto_directo(stock=10)
    monkeypatch.setattr(main, "PEDIDOS_A_PRODUCTOS_SECRETO", SECRETO_PEDIDOS)
    monkeypatch.setattr(main, "PAGOS_A_PRODUCTOS_SECRETO", "secreto-de-prueba-pagos")

    descontar = client.patch(f"/productos/{producto.id}/stock", json={"cantidad": -5}, headers={"X-Servicio-Secreto": SECRETO_PEDIDOS})
    reponer = client.post(f"/productos/{producto.id}/stock/reponer", json={"cantidad": -5}, headers={"X-Servicio-Secreto": "secreto-de-prueba-pagos"})

    assert descontar.status_code == 422 and reponer.status_code == 422
    assert _stock_de(producto.id) == 10


def test_el_detalle_publico_del_producto_incluye_su_estado():
    producto = _crear_producto_directo(estado="en_transito")

    resp = client.get(f"/productos/{producto.id}")

    assert resp.status_code == 200, resp.text
    assert resp.json()["estado"] == "en_transito"


def test_descontar_lote_tambien_lo_acepta_del_secreto_de_pagos(monkeypatch):
    """Pagos vuelve a reservar el stock al reintentar el pago de un pedido rechazado; cada servicio usa su
    propia clave y cada comparación falla cerrada por separado."""
    producto = _crear_producto_directo(stock=10)
    monkeypatch.setattr(main, "PEDIDOS_A_PRODUCTOS_SECRETO", "secreto-de-prueba-pedidos")
    monkeypatch.setattr(main, "PAGOS_A_PRODUCTOS_SECRETO", "secreto-de-prueba-pagos")
    cuerpo = {"lineas": [{"producto_id": str(producto.id), "cantidad": 1}]}

    for secreto, esperado in (("secreto-de-prueba-pagos", 200), ("secreto-de-prueba-pedidos", 200), ("otro", 403)):
        resp = client.post("/productos/interno/descontar-stock-lote", json=cuerpo, headers={"X-Servicio-Secreto": secreto})
        assert resp.status_code == esperado, (secreto, resp.text)
    assert _stock_de(producto.id) == 8

    # sin ninguna de las dos claves configuradas no pasa nadie
    monkeypatch.setattr(main, "PEDIDOS_A_PRODUCTOS_SECRETO", None)
    monkeypatch.setattr(main, "PAGOS_A_PRODUCTOS_SECRETO", None)
    for cabeceras in ({}, {"X-Servicio-Secreto": ""}):
        assert client.post("/productos/interno/descontar-stock-lote", json=cuerpo, headers=cabeceras).status_code == 403
    assert _stock_de(producto.id) == 8


# ============ GET /productos/{id}: un borrador solo lo ve su productor (o el admin) ============

def _token_real(sub, rol, segundos=3600):
    """usuario_opcional decodifica el token por su cuenta (no pasa por verificar_token), así que estos tests
    firman uno de verdad con el mismo secreto del servicio."""
    import time

    from comun.conftest import token_de_prueba
    return token_de_prueba(sub=str(sub), rol=rol, exp=int(time.time()) + segundos)


def _con_sesion(sub, rol, **kwargs):
    return {"Authorization": f"Bearer {_token_real(sub, rol, **kwargs)}"}


def _borrador_de_prueba():
    return _crear_producto_directo(nombre="Borrador Privado", estado="borrador", precio=None, categoria=None)


def test_un_visitante_no_ve_un_borrador_pero_si_los_productos_publicados():
    """Antes cualquiera que conociera el id leía un borrador (productor, stock, precio) sin sesión."""
    borrador = _borrador_de_prueba()
    en_transito = _crear_producto_directo(estado="en_transito")
    disponible = _crear_producto_directo(estado="disponible")

    resp = client.get(f"/productos/{borrador.id}")
    assert resp.status_code == 404, resp.text
    assert "Borrador Privado" not in resp.text
    assert client.get(f"/productos/{en_transito.id}").status_code == 200
    assert client.get(f"/productos/{disponible.id}").status_code == 200


def test_el_productor_dueno_y_el_admin_ven_el_borrador(monkeypatch):
    borrador = _borrador_de_prueba()
    _mockear_productores_me(monkeypatch, str(borrador.productor_id))

    dueno = client.get(f"/productos/{borrador.id}", headers=_con_sesion(uuid.uuid4(), "productor"))
    assert dueno.status_code == 200, dueno.text
    assert dueno.json()["estado"] == "borrador" and dueno.json()["nombre"] == "Borrador Privado"

    admin = client.get(f"/productos/{borrador.id}", headers=_con_sesion(uuid.uuid4(), "admin"))
    assert admin.status_code == 200, admin.text


def test_otro_productor_un_comprador_y_un_verificador_no_ven_el_borrador(monkeypatch):
    borrador = _borrador_de_prueba()
    _mockear_productores_me(monkeypatch, str(uuid.uuid4()))  # el perfil del productor que pregunta NO es el dueño

    for rol in ("productor", "comprador", "verificador", "repartidor"):
        resp = client.get(f"/productos/{borrador.id}", headers=_con_sesion(uuid.uuid4(), rol))
        assert resp.status_code == 404, (rol, resp.text)
        assert "Borrador Privado" not in resp.text


def test_un_token_vencido_o_invalido_se_trata_como_visitante_sin_dar_401():
    """Mirar un producto público no exige sesión: un token vencido no debe romper la página (ni cerrar la sesión)."""
    borrador = _borrador_de_prueba()
    disponible = _crear_producto_directo(estado="disponible")
    vencido = _con_sesion(uuid.uuid4(), "productor", segundos=-60)
    basura = {"Authorization": "Bearer esto-no-es-un-token"}

    for cabeceras in (vencido, basura):
        assert client.get(f"/productos/{disponible.id}", headers=cabeceras).status_code == 200
        assert client.get(f"/productos/{borrador.id}", headers=cabeceras).status_code == 404


def test_si_productores_no_responde_un_productor_que_pide_un_borrador_recibe_503(monkeypatch):
    borrador = _borrador_de_prueba()
    _mockear_productores_me(monkeypatch, "", status_code=503)  # /productores/me responde con error

    resp = client.get(f"/productos/{borrador.id}", headers=_con_sesion(uuid.uuid4(), "productor"))

    assert resp.status_code == 404  # sin perfil de productor no es el dueño
    # y si el servicio ni siquiera contesta:
    class _Caido:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, *a, **kw):
            raise main.httpx.RequestError("boom")

    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _Caido())
    resp = client.get(f"/productos/{borrador.id}", headers=_con_sesion(uuid.uuid4(), "productor"))
    assert resp.status_code == 503, resp.text


def test_un_borrador_no_se_guarda_ni_se_sirve_desde_la_cache(monkeypatch):
    borrador = _borrador_de_prueba()
    publicado = _crear_producto_directo(estado="disponible")
    _mockear_productores_me(monkeypatch, str(borrador.productor_id))
    guardar = MagicMock()
    monkeypatch.setattr(main.cache, "guardar", guardar)

    assert client.get(f"/productos/{publicado.id}").status_code == 200
    assert guardar.call_count == 1  # lo publicado sí se cachea

    assert client.get(f"/productos/{borrador.id}", headers=_con_sesion(uuid.uuid4(), "productor")).status_code == 200
    assert guardar.call_count == 1  # el borrador no

    # una entrada de la caché que era de un borrador (o sin "estado", de antes) no se sirve a un visitante
    for entrada in ({"estado": "borrador", "nombre": "Borrador Privado"}, {"nombre": "Borrador Privado"}):
        monkeypatch.setattr(main.cache, "obtener", lambda clave, entrada=entrada: entrada)
        resp = client.get(f"/productos/{borrador.id}")
        assert resp.status_code == 404, (entrada, resp.text)

    # y una entrada publicada sí se sirve tal cual
    monkeypatch.setattr(main.cache, "obtener", lambda clave: {"estado": "disponible", "nombre": "Desde caché"})
    assert client.get(f"/productos/{publicado.id}").json()["nombre"] == "Desde caché"


def test_un_id_de_producto_mal_formado_falla_422():
    assert client.get("/productos/no-es-un-uuid").status_code == 422
    assert client.get("/productos/no-es-un-uuid/unidades").status_code == 422


def test_las_unidades_alternativas_de_un_borrador_solo_las_ve_su_productor(monkeypatch):
    borrador = _borrador_de_prueba()
    db = main.SessionLocal()
    try:
        db.add(main.models.UnidadAlternativa(producto_id=borrador.id, unidad="saco", precio=45, factor_a_base=10))
        db.commit()
    finally:
        db.close()

    assert client.get(f"/productos/{borrador.id}/unidades").json() == []  # visitante: como si no hubiera ninguna

    _mockear_productores_me(monkeypatch, str(borrador.productor_id))
    propias = client.get(f"/productos/{borrador.id}/unidades", headers=_con_sesion(uuid.uuid4(), "productor"))
    assert propias.status_code == 200 and [u["unidad"] for u in propias.json()] == ["saco"]

    _mockear_productores_me(monkeypatch, str(uuid.uuid4()))
    ajenas = client.get(f"/productos/{borrador.id}/unidades", headers=_con_sesion(uuid.uuid4(), "productor"))
    assert ajenas.json() == []


# ============ POST /productos/{id}/imagenes/subir: tamaño y contenido reales ============

from comun import imagenes

PNG_VALIDO = b"\x89PNG\r\n\x1a\n" + bytes(64)
JPEG_VALIDO = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(64)
WEBP_VALIDO = b"RIFF\x24\x00\x00\x00WEBPVP8 " + bytes(32)


def _subir(producto, contenido, nombre="foto.png", tipo="image/png", extra=None):
    return client.post(
        f"/productos/{producto.id}/imagenes/subir?orden=0",
        files={"archivo": (nombre, contenido, tipo)},
        headers={**HEADERS_AUTH, **(extra or {})},
    )


def _preparar_subida(monkeypatch):
    producto = _crear_producto_directo(estado="borrador", precio=None, categoria=None)
    _auth(str(uuid.uuid4()), "productor")
    _mockear_productores_me(monkeypatch, str(producto.productor_id))
    subidas = []

    def subir_falso(archivo, content_type):
        subidas.append((archivo.read(), content_type))
        return "http://minio.test/productos-imagenes/falsa.png"

    monkeypatch.setattr(main, "subir_imagen", subir_falso)
    return producto, subidas


def _imagenes_de(producto):
    db = main.SessionLocal()
    try:
        return db.query(main.models.ProductoImagen).filter(main.models.ProductoImagen.producto_id == producto.id).count()
    finally:
        db.close()


def test_la_firma_del_contenido_distingue_jpeg_png_webp_y_nada_mas():
    assert imagenes.tipo_segun_el_contenido(JPEG_VALIDO) == "image/jpeg"
    assert imagenes.tipo_segun_el_contenido(PNG_VALIDO) == "image/png"
    assert imagenes.tipo_segun_el_contenido(WEBP_VALIDO) == "image/webp"
    for no_es_imagen in (b"", b"GIF89a....", b"%PDF-1.7", b"<svg xmlns='http://www.w3.org/2000/svg'/>", b"RIFF\x24\x00\x00\x00WAVEfmt ", b"\xff\xd8"):
        assert imagenes.tipo_segun_el_contenido(no_es_imagen) is None, no_es_imagen


def test_una_imagen_valida_se_sube_con_el_tipo_detectado(monkeypatch):
    producto, subidas = _preparar_subida(monkeypatch)

    for contenido, tipo in ((PNG_VALIDO, "image/png"), (JPEG_VALIDO, "image/jpeg"), (WEBP_VALIDO, "image/webp")):
        resp = _subir(producto, contenido, tipo=tipo)
        assert resp.status_code == 200, (tipo, resp.text)

    assert subidas == [(PNG_VALIDO, "image/png"), (JPEG_VALIDO, "image/jpeg"), (WEBP_VALIDO, "image/webp")]
    assert _imagenes_de(producto) == 3


def test_lo_que_se_guarda_lleva_el_tipo_real_no_el_que_declara_el_cliente(monkeypatch):
    producto, subidas = _preparar_subida(monkeypatch)

    resp = _subir(producto, PNG_VALIDO, nombre="foto.jpg", tipo="image/jpeg")  # un PNG que dice ser JPEG

    assert resp.status_code == 200, resp.text
    assert subidas == [(PNG_VALIDO, "image/png")]


def test_un_archivo_que_no_es_una_imagen_se_rechaza_aunque_diga_ser_png(monkeypatch):
    """Antes bastaba ponerle "image/png": se podía subir un HTML, un SVG con scripts o un PDF."""
    producto, subidas = _preparar_subida(monkeypatch)
    intentos = (
        b"<html><script>alert(1)</script></html>",
        b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
        b"%PDF-1.7 ...",
        b"GIF89a.....",
        b"",
    )

    for contenido in intentos:
        resp = _subir(producto, contenido)
        assert resp.status_code == 422, (contenido[:20], resp.text)
        assert "JPEG, PNG o WEBP" in resp.json()["detail"]

    assert subidas == [] and _imagenes_de(producto) == 0


def test_una_imagen_de_mas_de_5_mb_se_rechaza_con_413(monkeypatch):
    producto, subidas = _preparar_subida(monkeypatch)
    justo = PNG_VALIDO + bytes(imagenes.TAMANO_MAXIMO_BYTES - len(PNG_VALIDO))  # exactamente 5 MB: pasa
    de_mas = justo + b"\x00"  # 5 MB y un byte: lo rechaza el endpoint
    enorme = PNG_VALIDO + bytes(imagenes.LIMITE_CUERPO_BYTES)  # más que el tope del cuerpo: lo rechaza el middleware

    assert _subir(producto, justo).status_code == 200
    for contenido in (de_mas, enorme):
        resp = _subir(producto, contenido)
        assert resp.status_code == 413, resp.status_code
        assert "5 MB" in resp.json()["detail"]

    assert len(subidas) == 1 and _imagenes_de(producto) == 1


def test_el_413_por_tamano_lleva_las_cabeceras_cors_para_que_el_navegador_muestre_el_mensaje(monkeypatch):
    producto, _ = _preparar_subida(monkeypatch)
    enorme = PNG_VALIDO + bytes(imagenes.LIMITE_CUERPO_BYTES)

    resp = _subir(producto, enorme, extra={"Origin": "http://localhost:5500"})

    assert resp.status_code == 413
    assert resp.headers.get("access-control-allow-origin") == "*"


def test_subir_una_imagen_sigue_pidiendo_ser_el_productor_dueno(monkeypatch):
    producto = _crear_producto_directo(estado="borrador", precio=None, categoria=None)
    _auth(str(uuid.uuid4()), "productor")
    _mockear_productores_me(monkeypatch, str(uuid.uuid4()))  # otro productor
    monkeypatch.setattr(main, "subir_imagen", lambda *a: "http://x")

    assert _subir(producto, PNG_VALIDO).status_code == 403
    assert _subir(producto, b"no soy una imagen").status_code == 403  # la propiedad se comprueba antes que el contenido



# ============ Bucket de imágenes: se prepara solo (antes se hacía a mano en la consola de MinIO) ============
# En un MinIO nuevo (otro entorno) no existía `productos-imagenes`: toda subida fallaba con NoSuchBucket y, aunque se
# creara a mano, sus fotos no se veían sin la política de lectura pública.

import io
import json as _json

import pytest

import minio_client
from minio.error import S3Error


def _error_s3(codigo):
    return S3Error(None, codigo, "simulado", "/productos-imagenes", "id-de-prueba", "host-de-prueba")  # la respuesta HTTP va primero


class _MinioFalso:
    def __init__(self, existe=False, fallas_al_crear=(), fallas_al_subir=()):
        self.existe = existe
        self.fallas_al_crear = list(fallas_al_crear)
        self.fallas_al_subir = list(fallas_al_subir)
        self.buckets_creados = []
        self.politicas = []
        self.subidas = []

    def bucket_exists(self, nombre):
        return self.existe

    def make_bucket(self, nombre):
        if self.fallas_al_crear:
            raise self.fallas_al_crear.pop(0)
        self.buckets_creados.append(nombre)
        self.existe = True

    def set_bucket_policy(self, nombre, politica):
        self.politicas.append((nombre, _json.loads(politica)))

    def put_object(self, bucket, nombre, archivo, **kwargs):
        contenido = archivo.read()  # como el cliente real, consume el archivo
        if self.fallas_al_subir:
            raise self.fallas_al_subir.pop(0)
        self.subidas.append((bucket, nombre, contenido))


def _con_minio_falso(monkeypatch, **kwargs):
    falso = _MinioFalso(**kwargs)
    monkeypatch.setattr(minio_client, "client", falso)
    return falso


def test_el_bucket_de_imagenes_se_crea_y_queda_de_lectura_publica(monkeypatch):
    falso = _con_minio_falso(monkeypatch, existe=False)

    minio_client.asegurar_bucket_publico()

    assert falso.buckets_creados == ["productos-imagenes"]
    [(bucket, politica)] = falso.politicas
    assert bucket == "productos-imagenes"
    [regla] = politica["Statement"]
    # cualquiera puede LEER las fotos; nada más (escribir exige credenciales)
    assert regla["Effect"] == "Allow" and regla["Principal"] == {"AWS": ["*"]}
    assert regla["Action"] == ["s3:GetObject"]
    assert regla["Resource"] == ["arn:aws:s3:::productos-imagenes/*"]


def test_si_el_bucket_ya_existe_no_se_crea_de_nuevo_pero_se_reafirma_la_politica(monkeypatch):
    falso = _con_minio_falso(monkeypatch, existe=True)

    minio_client.asegurar_bucket_publico()
    minio_client.asegurar_bucket_publico()

    assert falso.buckets_creados == []
    assert len(falso.politicas) == 2  # idempotente: repetirlo no rompe nada


def test_si_otra_replica_creo_el_bucket_a_la_vez_se_sigue_adelante(monkeypatch):
    falso = _con_minio_falso(monkeypatch, existe=False, fallas_al_crear=[_error_s3("BucketAlreadyOwnedByYou")])

    minio_client.asegurar_bucket_publico()

    assert len(falso.politicas) == 1  # igual se fijó la política


def test_un_error_real_al_preparar_el_bucket_no_se_traga(monkeypatch):
    _con_minio_falso(monkeypatch, existe=False, fallas_al_crear=[_error_s3("AccessDenied")])
    with pytest.raises(S3Error):
        minio_client.asegurar_bucket_publico()


def test_subir_una_imagen_a_un_minio_sin_bucket_lo_prepara_y_reintenta_una_vez(monkeypatch):
    falso = _con_minio_falso(monkeypatch, existe=False, fallas_al_subir=[_error_s3("NoSuchBucket")])
    monkeypatch.setattr(minio_client, "MINIO_PUBLIC_URL", "https://tienda.ejemplo/media")
    contenido = b"\x89PNG\r\n\x1a\n" + bytes(64)

    url = minio_client.subir_imagen(io.BytesIO(contenido), "image/png")

    assert url.startswith("https://tienda.ejemplo/media/productos-imagenes/") and url.endswith(".png")
    assert falso.buckets_creados == ["productos-imagenes"]
    [(bucket, nombre, subido)] = falso.subidas
    assert subido == contenido  # el reintento subió el archivo COMPLETO, no lo que quedó tras el primer intento


def test_otros_errores_al_subir_se_propagan_sin_reintentar(monkeypatch):
    falso = _con_minio_falso(monkeypatch, existe=True, fallas_al_subir=[_error_s3("AccessDenied")])

    with pytest.raises(S3Error):
        minio_client.subir_imagen(io.BytesIO(b"x"), "image/png")

    assert falso.subidas == [] and falso.buckets_creados == []


def test_el_arranque_no_se_cae_si_minio_todavia_no_responde(monkeypatch):
    class _MinioCaido:
        def bucket_exists(self, nombre):
            raise ConnectionError("MinIO todavía no responde")

    monkeypatch.setattr(minio_client, "client", _MinioCaido())
    main.preparar_almacen_de_imagenes()  # solo avisa: subir_imagen lo vuelve a intentar en la primera subida


def test_reponer_lote_devuelve_exactamente_lo_que_se_desconto(monkeypatch):
    """La compensación de la saga del pedido: mismo redondeo que al descontar (11,5 kg salen como 12 y vuelven 12)."""
    producto = _crear_producto_directo(stock=20)
    otro_id = uuid.uuid4()  # ya no existe: se informa y no frena al resto
    assert _descontar_lote(monkeypatch, [(producto.id, 11.5)]).status_code == 200
    assert _stock_de(producto.id) == 8

    resp = client.post(
        "/productos/interno/reponer-stock-lote",
        json={"lineas": [{"producto_id": str(producto.id), "cantidad": 11.5}, {"producto_id": str(otro_id), "cantidad": 1}]},
        headers={"X-Servicio-Secreto": SECRETO_PEDIDOS},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"repuestos": 1, "no_encontrados": [str(otro_id)]}
    assert _stock_de(producto.id) == 20



def test_crear_desde_cosecha_trae_la_categoria_del_alimento_si_es_valida():
    def crear(categoria):
        return client.post("/productos/interno/crear-desde-cosecha", json={
            "productor_id": str(uuid.uuid4()), "productor_nombre": "Granja QA", "nombre": "Huevo de campo",
            "unidad_medida": "kg", "stock": 10, "registro_produccion_id": str(uuid.uuid4()), "categoria": categoria,
        }, headers={"X-Servicio-Secreto": main.PRODUCTORES_A_PRODUCTOS_SECRETO})
    assert crear("huevo").json()["categoria"] == "huevo"
    assert crear("Lácteo").json()["categoria"] == "lacteo"
    assert crear("cohetes").json()["categoria"] is None


def test_el_circuit_breaker_hacia_productores_se_abre_al_tercer_fallo_y_ya_no_intenta(monkeypatch):
    intentos = []

    class _ProductoresCaido(_ClienteFalso):
        def __init__(self):
            pass

        def get(self, *args, **kwargs):
            intentos.append(1)
            raise main.httpx.ConnectError("Productores no responde")

    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ProductoresCaido())
    _auth(str(uuid.uuid4()))
    respuestas = [client.get("/productos/mios", headers=HEADERS_AUTH).status_code for _ in range(5)]
    assert respuestas == [503] * 5
    assert len(intentos) == 3  # del 4.º en adelante el circuito está abierto: responde 503 sin intentar conectar
    assert main.breaker_productores.current_state == "open"


def test_un_404_de_productores_no_cuenta_como_fallo_del_circuito(monkeypatch):
    _mockear_productores_me(monkeypatch, str(uuid.uuid4()), status_code=404)
    _auth(str(uuid.uuid4()))
    for _ in range(4):
        assert client.get("/productos/mios", headers=HEADERS_AUTH).status_code == 404
    assert main.breaker_productores.current_state == "closed"


# ============ H1 (validación con usuarios del 2026-10-13): cada producto en sus unidades de venta ============

def _borrador_desde_cosecha(**extra):
    cuerpo = {"productor_id": str(uuid.uuid4()), "productor_nombre": "QA", "nombre": "Papa amarilla", "stock": 100,
              "registro_produccion_id": str(uuid.uuid4()), "categoria": "tuberculo", **extra}
    return client.post("/productos/interno/crear-desde-cosecha", json=cuerpo,
                       headers={"X-Servicio-Secreto": "secreto-de-prueba-productores"})


def _agregar_unidad(monkeypatch, producto_id, productor_id, unidad):
    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)
    return client.post(f"/productos/{producto_id}/unidades", json={"unidad": unidad, "precio": 30, "factor_a_base": 10},
                       headers=HEADERS_AUTH)


def test_el_borrador_guarda_sus_unidades_y_no_acepta_otras(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTORES_A_PRODUCTOS_SECRETO", "secreto-de-prueba-productores")
    resp = _borrador_desde_cosecha(unidades_permitidas=["kg", "saco", "arroba"])
    assert resp.status_code == 200, resp.text
    producto_id, productor_id = resp.json()["id"], resp.json()["productor_id"]
    assert _agregar_unidad(monkeypatch, producto_id, productor_id, "unidad").status_code == 422
    assert _agregar_unidad(monkeypatch, producto_id, productor_id, "saco").status_code == 200
    mios = client.get("/productos/mios", headers=HEADERS_AUTH).json()
    assert next(p for p in mios if p["id"] == producto_id)["unidades_permitidas"] == ["kg", "saco", "arroba"]
    assert _borrador_desde_cosecha(unidades_permitidas=["docena"]).status_code == 422


def test_una_unidad_de_antes_que_su_alimento_no_permite_no_se_publica_ni_se_compra(monkeypatch):
    """La papa de antes tenía "unidad" (0,5 kg) además del saco: el comprador ya no la ve (y Pedidos, que busca la
    unidad en esta respuesta, tampoco la acepta); el agricultor sí, para poder borrarla."""
    productor_id = uuid.uuid4()
    producto = _crear_producto_directo(productor_id=productor_id, nombre="papa blanca", categoria="tuberculo")
    db = main.SessionLocal()
    try:
        for unidad, factor in (("unidad", 0.5), ("saco", 120)):
            db.add(main.models.UnidadAlternativa(producto_id=producto.id, unidad=unidad, precio=10, factor_a_base=factor))
        db.commit()
    finally:
        db.close()
    main.cache.invalidar(main.cache.CLAVE_CATALOGO, main.cache.clave_detalle(str(producto.id)))
    detalle = client.get(f"/productos/{producto.id}").json()
    assert [u["unidad"] for u in detalle["unidades_alternativas"]] == ["saco"]
    assert detalle["unidades_permitidas"] == ["kg", "saco", "arroba"]
    en_catalogo = next(p for p in client.get("/productos").json() if p["id"] == str(producto.id))
    assert [u["unidad"] for u in en_catalogo["unidades_alternativas"]] == ["saco"]
    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, str(productor_id))
    del_agricultor = client.get(f"/productos/{producto.id}/unidades", headers=HEADERS_AUTH).json()
    assert sorted(u["unidad"] for u in del_agricultor) == ["saco", "unidad"]


def test_sin_alimento_ni_categoria_no_se_restringe(monkeypatch):
    productor_id = str(uuid.uuid4())
    producto = _crear_producto_directo(productor_id=productor_id, categoria=None)
    assert client.get(f"/productos/{producto.id}").json()["unidades_permitidas"] is None
    assert _agregar_unidad(monkeypatch, producto.id, productor_id, "litro").status_code == 200


# ============ H7 (validación con usuarios del 2026-10-13): reservar diciendo cuánto ============

def _papa_en_camino(stock=500):
    producto = _crear_producto_directo(estado="en_transito", nombre="Papa amarilla", categoria="tuberculo", stock=stock,
                                       unidades_permitidas="kg,saco,arroba")
    db = main.SessionLocal()
    try:
        db.add(main.models.UnidadAlternativa(producto_id=producto.id, unidad="saco", precio=90, factor_a_base=50))
        db.commit()
    finally:
        db.close()
    return producto


def test_el_comprador_reserva_cuantos_sacos_le_interesan():
    producto = _papa_en_camino()
    _auth(str(uuid.uuid4()), rol="comprador")

    resp = client.post(f"/productos/{producto.id}/reservar", json={"cantidad": 2, "unidad": "saco"}, headers=HEADERS_AUTH)

    assert resp.status_code == 200, resp.text
    assert client.get("/productos/mis-reservas", headers=HEADERS_AUTH).json()["reservas"] == [
        {"producto_id": str(producto.id), "cantidad": 2.0, "unidad": "saco"}]
    _auth(str(uuid.uuid4()), rol="admin")
    assert [(float(r["cantidad"]), r["unidad"]) for r in client.get(f"/productos/{producto.id}/reservas", headers=HEADERS_AUTH).json()] == [(2.0, "saco")]


def test_la_cantidad_sin_unidad_es_en_la_unidad_base_y_sin_cantidad_sigue_siendo_solo_un_aviso():
    producto = _papa_en_camino()
    _auth(str(uuid.uuid4()), rol="comprador")
    assert client.post(f"/productos/{producto.id}/reservar", json={"cantidad": 30}, headers=HEADERS_AUTH).status_code == 200
    assert client.get("/productos/mis-reservas", headers=HEADERS_AUTH).json()["reservas"][0]["unidad"] == "kg"

    otro = _papa_en_camino()
    assert client.post(f"/productos/{otro.id}/reservar", headers=HEADERS_AUTH).status_code == 200  # como antes, sin cuerpo
    sin_cantidad = [r for r in client.get("/productos/mis-reservas", headers=HEADERS_AUTH).json()["reservas"] if r["producto_id"] == str(otro.id)]
    assert sin_cantidad == [{"producto_id": str(otro.id), "cantidad": None, "unidad": None}]


def test_no_se_reserva_en_otra_unidad_ni_mas_de_lo_que_viene():
    producto = _papa_en_camino(stock=500)
    _auth(str(uuid.uuid4()), rol="comprador")

    otra_unidad = client.post(f"/productos/{producto.id}/reservar", json={"cantidad": 3, "unidad": "unidad"}, headers=HEADERS_AUTH)
    assert otra_unidad.status_code == 422 and "no se vende por unidad" in otra_unidad.json()["detail"]
    demasiado = client.post(f"/productos/{producto.id}/reservar", json={"cantidad": 11, "unidad": "saco"}, headers=HEADERS_AUTH)  # 550 kg
    assert demasiado.status_code == 422 and "Solo vienen 500 kg" in demasiado.json()["detail"]
    assert client.post(f"/productos/{producto.id}/reservar", json={"cantidad": 0}, headers=HEADERS_AUTH).status_code == 422
    assert client.post(f"/productos/{producto.id}/reservar", json={"cantidad": 10, "unidad": "saco"}, headers=HEADERS_AUTH).status_code == 200


def test_el_detalle_publico_dice_de_que_siembra_salio_el_producto():
    """Con ese id el detalle de producto le pide a Productores el origen público (la chacra, sin coordenadas)."""
    registro_id = uuid.uuid4()
    de_una_siembra = _crear_producto_directo(registro_produccion_id=registro_id)
    a_mano = _crear_producto_directo()

    assert client.get(f"/productos/{de_una_siembra.id}").json()["registro_produccion_id"] == str(registro_id)
    assert client.get(f"/productos/{a_mano.id}").json()["registro_produccion_id"] is None


def test_un_token_con_un_rol_retirado_no_vale_aunque_no_haya_vencido():
    """El rol verificador se retiró del todo y sus cuentas están desactivadas: un token que todavía lo lleve se rechaza
    en este servicio igual que uno vencido, antes de mirar qué pide."""
    from comun import auth
    from fastapi import HTTPException
    from fastapi.security import HTTPAuthorizationCredentials
    from comun.conftest import token_de_prueba

    def credenciales(rol):
        return HTTPAuthorizationCredentials(scheme="Bearer", credentials=token_de_prueba(rol=rol))

    assert auth.verificar_token(credenciales("comprador"))["rol"] == "comprador"
    try:
        auth.verificar_token(credenciales("verificador"))
    except HTTPException as error:
        assert error.status_code == 401 and "desactivada" in error.detail
    else:
        raise AssertionError("un token con rol verificador pasó la validación")


def test_el_catalogo_tambien_dice_de_que_siembra_salio_cada_producto():
    registro_id = uuid.uuid4()
    producto = _crear_producto_directo(registro_produccion_id=registro_id, estado="en_transito")
    main.cache.invalidar(main.cache.CLAVE_CATALOGO)

    del_catalogo = next(p for p in client.get("/productos").json() if p["id"] == str(producto.id))

    assert del_catalogo["registro_produccion_id"] == str(registro_id)


# ============ Precio de referencia: solo a la venta, últimos 90 días y con muestra mínima (2026-11-15) ============

def _referencia(nombre):
    resp = client.get("/productos/precio-referencia", params={"nombre": nombre})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _nombre_unico(base="Olluco QA"):
    return f"{base} {uuid.uuid4().hex[:8]}"


def test_precio_referencia_de_un_nombre_con_barra():
    # El nombre lo escribe el agricultor: con la barra en la ruta no llegaba (el gateway rechaza %2F).
    nombre = _nombre_unico("Papa amarilla/huayro QA")
    for precio, productor in ((2.0, uuid.uuid4()), (3.0, uuid.uuid4()), (4.0, uuid.uuid4())):
        _crear_producto_directo(nombre=nombre, productor_id=productor, precio=precio)

    datos = _referencia(nombre)

    assert datos["nombre_producto"] == nombre
    assert datos["precio_promedio"] == 3.0


def test_precio_referencia_dos_productores_con_tres_productos_dan_precio():
    nombre, ana, beto = _nombre_unico(), uuid.uuid4(), uuid.uuid4()
    _crear_producto_directo(nombre=nombre, productor_id=ana, precio=2.0)
    _crear_producto_directo(nombre=nombre, productor_id=ana, precio=3.0, estado="en_transito")
    _crear_producto_directo(nombre=nombre.upper(), productor_id=beto, precio=4.0)  # sin distinguir mayúsculas
    datos = _referencia(nombre)
    assert datos["precio_promedio"] == 3.0
    assert (datos["productos_usados"], datos["productores_usados"]) == (3, 2)
    assert (datos["minimo_productos"], datos["minimo_productores"], datos["dias"]) == (3, 2, 90)
    assert "mensaje" not in datos


def test_precio_referencia_un_solo_productor_da_null():
    nombre, ana = _nombre_unico(), uuid.uuid4()
    for precio in (3.8, 3.8, 3.8, 3.8):  # como la "Papa amarilla" del clúster: cuatro productos, un productor
        _crear_producto_directo(nombre=nombre, productor_id=ana, precio=precio)
    datos = _referencia(nombre)
    assert datos["precio_promedio"] is None and datos["mensaje"] == "Sin precio de referencia suficiente"
    assert (datos["productos_usados"], datos["productores_usados"]) == (4, 1)
    # Dos productores pero solo dos productos: tampoco alcanza.
    otro = _nombre_unico()
    _crear_producto_directo(nombre=otro, productor_id=uuid.uuid4(), precio=5.0)
    _crear_producto_directo(nombre=otro, productor_id=uuid.uuid4(), precio=6.0)
    assert _referencia(otro)["precio_promedio"] is None
    # Y un nombre que no existe en el catálogo.
    nada = _referencia(_nombre_unico())
    assert nada["precio_promedio"] is None and (nada["productos_usados"], nada["productores_usados"]) == (0, 0)


def test_precio_referencia_excluye_los_borradores():
    nombre, ana, beto = _nombre_unico(), uuid.uuid4(), uuid.uuid4()
    _crear_producto_directo(nombre=nombre, productor_id=ana, precio=2.0)
    _crear_producto_directo(nombre=nombre, productor_id=beto, precio=4.0)
    # El tercero es un borrador (con precio puesto y sin él): no cuenta para la muestra ni para el promedio.
    _crear_producto_directo(nombre=nombre, productor_id=uuid.uuid4(), precio=90.0, estado="borrador")
    _crear_producto_directo(nombre=nombre, productor_id=uuid.uuid4(), precio=None, estado="borrador")
    datos = _referencia(nombre)
    assert datos["precio_promedio"] is None and (datos["productos_usados"], datos["productores_usados"]) == (2, 2)
    _crear_producto_directo(nombre=nombre, productor_id=beto, precio=6.0)
    assert _referencia(nombre)["precio_promedio"] == 4.0  # (2 + 4 + 6) / 3: el borrador de S/ 90 sigue fuera


def test_precio_referencia_excluye_lo_publicado_hace_mas_de_90_dias():
    from datetime import datetime, timedelta
    nombre, ana, beto = _nombre_unico(), uuid.uuid4(), uuid.uuid4()
    _crear_producto_directo(nombre=nombre, productor_id=ana, precio=2.0)
    _crear_producto_directo(nombre=nombre, productor_id=beto, precio=4.0, fecha_publicacion=datetime.utcnow() - timedelta(days=89))
    _crear_producto_directo(nombre=nombre, productor_id=uuid.uuid4(), precio=60.0, fecha_publicacion=datetime.utcnow() - timedelta(days=91))
    datos = _referencia(nombre)
    assert datos["precio_promedio"] is None and (datos["productos_usados"], datos["productores_usados"]) == (2, 2)
    _crear_producto_directo(nombre=nombre, productor_id=ana, precio=3.0)
    assert _referencia(nombre)["precio_promedio"] == 3.0  # el de hace 91 días (S/ 60) no entra


def test_precio_referencia_incluye_el_producto_agotado():
    nombre, ana, beto = _nombre_unico(), uuid.uuid4(), uuid.uuid4()
    _crear_producto_directo(nombre=nombre, productor_id=ana, precio=2.0)
    _crear_producto_directo(nombre=nombre, productor_id=ana, precio=3.0)
    _crear_producto_directo(nombre=nombre, productor_id=beto, precio=7.0, stock=0)  # agotado: su precio fue real
    datos = _referencia(nombre)
    assert datos["precio_promedio"] == 4.0 and (datos["productos_usados"], datos["productores_usados"]) == (3, 2)


# ============ fecha_creacion y fecha_publicacion separadas (2026-11-16) ============

def _fechas_de(producto_id):
    db = main.SessionLocal()
    try:
        p = db.query(main.models.Producto).filter(main.models.Producto.id == producto_id).one()
        return p.fecha_creacion, p.fecha_publicacion
    finally:
        db.close()


def test_un_borrador_sin_publicar_no_tiene_fecha_de_publicacion(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTORES_A_PRODUCTOS_SECRETO", "secreto-de-prueba-productores")
    resp = _borrador_desde_cosecha(nombre=_nombre_unico("Mashua QA"))
    assert resp.status_code == 200, resp.text
    creado, publicado = _fechas_de(resp.json()["id"])
    assert creado is not None and publicado is None
    assert _crear_producto_directo(estado="borrador").fecha_publicacion is None
    # Uno que se inserta ya a la venta (semillas, pruebas) se publica al insertarse.
    assert _crear_producto_directo(estado="disponible").fecha_publicacion is not None


def test_un_borrador_de_hace_100_dias_publicado_hoy_entra_en_la_ventana(monkeypatch):
    from datetime import datetime, timedelta
    nombre, ana, beto = _nombre_unico(), str(uuid.uuid4()), uuid.uuid4()
    hace_100 = datetime.utcnow() - timedelta(days=100)
    borrador = _crear_producto_directo(nombre=nombre, productor_id=ana, estado="borrador", precio=6.0, categoria="tuberculo",
                                       fecha_creacion=hace_100)
    _agregar_imagen(borrador.id)
    _crear_producto_directo(nombre=nombre, productor_id=beto, precio=2.0)
    _crear_producto_directo(nombre=nombre, productor_id=beto, precio=4.0)
    assert _referencia(nombre)["productos_usados"] == 2  # el borrador todavía no cuenta

    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, ana)
    assert client.patch(f"/productos/{borrador.id}/publicar", headers=HEADERS_AUTH).status_code == 200
    creado, publicado = _fechas_de(borrador.id)
    assert abs((creado - hace_100).total_seconds()) < 1  # publicar no cambia cuándo nació
    assert datetime.utcnow() - publicado < timedelta(minutes=1)
    datos = _referencia(nombre)
    assert datos["precio_promedio"] == 4.0 and (datos["productos_usados"], datos["productores_usados"]) == (3, 2)


def test_la_migracion_copia_la_fecha_de_creacion_y_vacia_la_de_los_borradores():
    from datetime import datetime
    from sqlalchemy import text
    import migraciones
    antes = datetime(2026, 9, 19, 10, 30)
    borrador = _crear_producto_directo(estado="borrador")
    publicado = _crear_producto_directo(estado="disponible")
    with main.engine.begin() as conexion:  # como estaban las filas de antes: solo fecha_publicacion, la de su creación
        conexion.execute(text("UPDATE productos SET fecha_creacion = NULL, fecha_publicacion = :f WHERE id IN (:a, :b)"),
                         {"f": antes, "a": str(borrador.id), "b": str(publicado.id)})
    assert migraciones.separar_fecha_de_creacion(main.engine)["fecha_creacion"] >= 2
    assert _fechas_de(borrador.id) == (antes, None)
    assert _fechas_de(publicado.id) == (antes, antes)  # sin un dato mejor, se queda con la que tenía
    assert migraciones.separar_fecha_de_creacion(main.engine) == {"fecha_creacion": 0, "borradores": 0}  # idempotente


def test_mis_productos_salen_por_fecha_de_creacion(monkeypatch):
    from datetime import datetime, timedelta
    productor_id = str(uuid.uuid4())
    viejo = _crear_producto_directo(productor_id=productor_id, fecha_creacion=datetime.utcnow() - timedelta(days=5))
    nuevo = _crear_producto_directo(productor_id=productor_id, estado="borrador")
    _auth(str(uuid.uuid4()))
    _mockear_productores_me(monkeypatch, productor_id)
    mios = client.get("/productos/mios", headers=HEADERS_AUTH).json()
    assert [p["id"] for p in mios] == [str(nuevo.id), str(viejo.id)]
    assert mios[0]["fecha_publicacion"] is None and mios[0]["fecha_creacion"]
