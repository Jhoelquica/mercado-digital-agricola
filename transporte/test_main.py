"""
Tests de las dos notificaciones al entregar un envío: liquidación de repartidor
(transporte/main.py + logica_liquidacion_repartidor.py + reintento_liquidacion_repartidor.py) y
certificación (logica_certificacion.py + reintento_certificacion.py) — mismo patrón para las dos,
implementado primero para liquidación y calcado después para certificación.

Cubre, para cada una:
- PATCH /envios/{id}/estado a "entregado" con el servicio externo respondiendo bien ->
  *_confirmada=True
- lo mismo con el servicio externo fallando -> *_confirmada queda False, pero la respuesta al
  repartidor sigue siendo 200 (la transición de estado no se bloquea)
- la función de "un ciclo" del job de fondo correspondiente (sin loop ni sleep) resuelve un envío
  "entregado" que había quedado sin confirmar

No se levantan Pedidos, Pagos, Certificación ni RabbitMQ reales:
- httpx.Client (usado por logica_liquidacion_repartidor para GET /pedidos/{id} y
  POST /pagos/interno/liquidar-repartidor, y por logica_certificacion para GET /pedidos/{id} y
  las llamadas a Certificación) se mockea con stubs en cada módulo por separado — cada uno tiene
  su propio `import httpx`, ver el docstring de logica_certificacion.py sobre por qué.
- Los eventos no tocan RabbitMQ: quedan en la bandeja de salida (comun/bandeja_salida.py).

Requiere una base de datos Postgres real accesible según comun/database.py (tipos UUID de postgresql +
create_all() al importar main) — no se puede sustituir por SQLite, mismo criterio que el resto de
los servicios de este proyecto.
"""
import re
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi import Header
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

import main
from comun.conftest import anotar_eventos
import logica_liquidacion_repartidor
import logica_certificacion
import logica_repartidores
from reintento_liquidacion_repartidor import reintentar_liquidaciones_repartidor_pendientes
from reintento_certificacion import reintentar_certificaciones_pendientes
from comun.auth import verificar_token, security

client = TestClient(main.app)


def _auth(sub: str, rol: str = "repartidor"):
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": sub, "rol": rol}
    # actualizar_estado y envios_pendientes_entrega_directa además dependen de `security`
    # (HTTPBearer crudo) para reenviar el token a Productores — sin esto, TestClient (que no
    # manda header Authorization por defecto) recibe 401 "Not authenticated" ANTES de llegar al
    # código, sin importar el override de verificar_token de arriba.
    main.app.dependency_overrides[security] = lambda: HTTPAuthorizationCredentials(
        scheme="Bearer", credentials="token-de-prueba"
    )


class _RespuestaFalsa:
    def __init__(self, status_code, data):
        self.status_code = status_code
        self._data = data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise logica_liquidacion_repartidor.httpx.HTTPStatusError("error", request=None, response=self)

    def json(self):
        return self._data


class _ClienteLiquidacionFalso:
    """Reemplaza httpx.Client() dentro de logica_liquidacion_repartidor: GET /pedidos/{id}
    devuelve un costo_envio fijo, POST a Pagos devuelve 200, sin tocar la red."""
    def __init__(self, costo_envio):
        self._costo_envio = costo_envio

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        return _RespuestaFalsa(200, {"costo_envio": self._costo_envio})

    def post(self, url, **kwargs):
        return _RespuestaFalsa(200, {"mensaje": "ok"})


class _ClienteRoto:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, *a, **kw):
        raise logica_liquidacion_repartidor.httpx.RequestError("boom", request=None)


def _mockear_pagos_ok(monkeypatch, costo_envio=8.0):
    monkeypatch.setattr(
        logica_liquidacion_repartidor.httpx, "Client",
        lambda *a, **kw: _ClienteLiquidacionFalso(costo_envio),
    )


def _mockear_pagos_roto(monkeypatch):
    monkeypatch.setattr(logica_liquidacion_repartidor.httpx, "Client", lambda *a, **kw: _ClienteRoto())


class _ClienteCertificacionFalso:
    """Reemplaza httpx.Client() dentro de logica_certificacion: GET /pedidos/{id} devuelve items
    con un producto_id fijo, cualquier POST a Certificación devuelve 200, sin tocar la red."""
    def __init__(self, producto_id):
        self._producto_id = producto_id

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        return _RespuestaFalsa(200, {"items": [{"producto_id": self._producto_id}]})

    def post(self, url, **kwargs):
        return _RespuestaFalsa(200, {"mensaje": "ok"})


def _mockear_certificacion_ok(monkeypatch, producto_id=None):
    monkeypatch.setattr(
        logica_certificacion.httpx, "Client",
        lambda *a, **kw: _ClienteCertificacionFalso(producto_id or str(uuid.uuid4())),
    )


def _mockear_certificacion_rota(monkeypatch):
    monkeypatch.setattr(logica_certificacion.httpx, "Client", lambda *a, **kw: _ClienteRoto())


def _crear_repartidor_directo(usuario_id=None) -> "main.models.Repartidor":
    db = main.SessionLocal()
    try:
        repartidor = main.models.Repartidor(
            usuario_id=usuario_id or uuid.uuid4(),
            nombre="Repartidor Test",
            dni="12345678",
            estado_disponibilidad="ocupado",
        )
        db.add(repartidor)
        db.commit()
        db.refresh(repartidor)
        db.expunge(repartidor)
        return repartidor
    finally:
        db.close()


def _crear_envio_directo(repartidor_id, estado="asignado", pedido_id=None, productor_id=None, motivo_pendiente=None, pin_entrega="1234") -> "main.models.Envio":
    db = main.SessionLocal()
    try:
        envio = main.models.Envio(
            repartidor_id=repartidor_id,
            pedido_id=pedido_id or uuid.uuid4(),
            estado=estado,
            productor_id=productor_id,
            motivo_pendiente=motivo_pendiente,
            pin_entrega=pin_entrega,
        )
        db.add(envio)
        db.commit()
        db.refresh(envio)
        db.expunge(envio)
        return envio
    finally:
        db.close()


def _envio_recargado(envio_id):
    db = main.SessionLocal()
    try:
        return db.query(main.models.Envio).filter(main.models.Envio.id == envio_id).first()
    finally:
        db.close()


# Los primeros bytes de un JPEG de verdad: la entrega ahora comprueba el contenido real de la foto, no solo
# el content-type que declara el cliente (ver comun/imagenes.py).
FOTO_JPEG_VALIDA = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00" + bytes(40)


def _confirmar_entrega(envio_id, pin="1234"):
    """POST /envios/{id}/entregar con una foto falsa — subir_foto_entrega se mockea en cada test
    que llama a esto, así que el content_type/bytes reales no importan, solo pasar la validación
    de content_type del endpoint."""
    return client.post(
        f"/envios/{envio_id}/entregar",
        data={"pin": pin},
        files={"foto": ("foto.jpg", FOTO_JPEG_VALIDA, "image/jpeg")},
    )


def test_entregar_envio_con_pagos_ok_marca_liquidacion_confirmada(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="asignado")

    _mockear_pagos_ok(monkeypatch, costo_envio=8.0)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://fake/foto.jpg")

    _auth(usuario_id)
    resp = _confirmar_entrega(envio.id)
    assert resp.status_code == 200, resp.text

    assert _envio_recargado(envio.id).liquidacion_confirmada is True


def test_entregar_envio_con_pagos_fallando_no_bloquea_respuesta(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="asignado")

    _mockear_pagos_roto(monkeypatch)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://fake/foto.jpg")

    _auth(usuario_id)
    resp = _confirmar_entrega(envio.id)
    assert resp.status_code == 200, resp.text

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "entregado"  # la transición ocurrió igual
    assert envio_recargado.liquidacion_confirmada is False  # queda pendiente para el reintento


def test_reintento_resuelve_envio_entregado_pendiente(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    # Ya "entregado" de entrada (liquidacion_confirmada=False por default) — simula el resultado
    # de una entrega cuya notificación a Pagos falló la primera vez.
    envio = _crear_envio_directo(repartidor.id, estado="entregado")

    _mockear_pagos_ok(monkeypatch, costo_envio=5.0)

    db = main.SessionLocal()
    try:
        reintentar_liquidaciones_repartidor_pendientes(db)
    finally:
        db.close()

    assert _envio_recargado(envio.id).liquidacion_confirmada is True


def test_entregar_envio_con_certificacion_ok_marca_certificacion_confirmada(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="asignado")

    _mockear_certificacion_ok(monkeypatch)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://fake/foto.jpg")

    _auth(usuario_id)
    resp = _confirmar_entrega(envio.id)
    assert resp.status_code == 200, resp.text

    assert _envio_recargado(envio.id).certificacion_confirmada is True


def test_entregar_envio_con_certificacion_fallando_no_bloquea_respuesta(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="asignado")

    _mockear_certificacion_rota(monkeypatch)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://fake/foto.jpg")

    _auth(usuario_id)
    resp = _confirmar_entrega(envio.id)
    assert resp.status_code == 200, resp.text

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "entregado"  # la transición ocurrió igual
    assert envio_recargado.certificacion_confirmada is False  # queda pendiente para el reintento


def test_reintento_resuelve_envio_sin_certificar(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    # Ya "entregado" de entrada (certificacion_confirmada=False por default) — simula el
    # resultado de una entrega cuya notificación a Certificación falló la primera vez.
    envio = _crear_envio_directo(repartidor.id, estado="entregado")

    _mockear_certificacion_ok(monkeypatch)

    db = main.SessionLocal()
    try:
        reintentar_certificaciones_pendientes(db)
    finally:
        db.close()

    assert _envio_recargado(envio.id).certificacion_confirmada is True


# ============ POST /envios/{id}/entregar (PIN + foto + GPS) ============

def test_confirmar_entrega_con_pin_correcto_marca_entregado_y_copia_gps(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="en_camino", pin_entrega="7391")

    # repartidor_latitud/longitud ya vienen actualizándose por PATCH /ubicacion (cada 15s) antes
    # de que el repartidor confirme la entrega — simulado acá escribiéndolos directo en la fila.
    db = main.SessionLocal()
    try:
        envio_db = db.query(main.models.Envio).filter(main.models.Envio.id == envio.id).first()
        envio_db.repartidor_latitud = "-12.0464"
        envio_db.repartidor_longitud = "-77.0428"
        db.commit()
    finally:
        db.close()

    _mockear_pagos_ok(monkeypatch, costo_envio=6.0)
    _mockear_certificacion_ok(monkeypatch)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://fake/foto-entrega.jpg")

    _auth(usuario_id)
    resp = _confirmar_entrega(envio.id, pin="7391")
    assert resp.status_code == 200, resp.text

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "entregado"
    assert envio_recargado.foto_entrega_url == "http://fake/foto-entrega.jpg"
    # Copiado de repartidor_latitud/longitud EN ESE INSTANTE, no una referencia — si el
    # repartidor sigue moviéndose después, esto no debe cambiar.
    assert envio_recargado.entrega_latitud == "-12.0464"
    assert envio_recargado.entrega_longitud == "-77.0428"


from comun.conftest import bandeja  # noqa: E402,F401 - la fixture de los eventos que quedaron en la bandeja de salida


def test_con_rabbitmq_caido_la_entrega_responde_bien_y_su_aviso_queda_en_la_bandeja(monkeypatch, bandeja):
    usuario_id = str(uuid.uuid4())
    envio = _crear_envio_directo(_crear_repartidor_directo(usuario_id=usuario_id).id, estado="en_camino",
                                 pin_entrega="2468")
    _mockear_pagos_ok(monkeypatch, costo_envio=6.0)
    _mockear_certificacion_ok(monkeypatch)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://fake/foto-entrega.jpg")
    monkeypatch.setattr("pika.BlockingConnection",
                        MagicMock(side_effect=AssertionError("la petición no debe conectarse a RabbitMQ")))

    _auth(usuario_id)
    resp = _confirmar_entrega(envio.id, pin="2468")

    assert resp.status_code == 200, resp.text
    [aviso] = [m for m in bandeja("envio_actualizado") if m["pedido_id"] == str(envio.pedido_id)]
    assert aviso["estado"] == "entregado" and aviso["evento_id"]


def test_confirmar_entrega_con_pin_incorrecto_falla_400(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="en_camino", pin_entrega="7391")

    _auth(usuario_id)
    resp = _confirmar_entrega(envio.id, pin="0000")

    assert resp.status_code == 400, resp.text
    assert _envio_recargado(envio.id).estado == "en_camino"  # no se movió el estado


def test_confirmar_entrega_de_envio_de_otro_repartidor_falla_403(monkeypatch):
    dueño = _crear_repartidor_directo(usuario_id=str(uuid.uuid4()))
    envio = _crear_envio_directo(dueño.id, estado="en_camino", pin_entrega="7391")

    otro_usuario_id = str(uuid.uuid4())
    _crear_repartidor_directo(usuario_id=otro_usuario_id)

    _auth(otro_usuario_id)
    resp = _confirmar_entrega(envio.id, pin="7391")

    assert resp.status_code == 403, resp.text


def test_confirmar_entrega_en_estado_pendiente_falla_409(monkeypatch):
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="propuesto", pin_entrega="7391")

    _auth(usuario_id)
    resp = _confirmar_entrega(envio.id, pin="7391")

    assert resp.status_code == 409, resp.text


def test_actualizar_estado_repartidor_a_entregado_ya_no_funciona_falla_400(monkeypatch):
    """Regresión intencional: desde este cambio, un repartidor NO puede marcar "entregado" por
    el PATCH /estado de siempre — tiene que confirmar con PIN + foto vía POST /entregar."""
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="en_camino")

    _auth(usuario_id)
    resp = client.patch(f"/envios/{envio.id}/estado", json={"estado": "entregado"})

    assert resp.status_code == 400, resp.text
    assert _envio_recargado(envio.id).estado == "en_camino"


# ============ Matching por peso/capacidad (proponer_envio_a_repartidor) ============

class _ClienteRepartidoresFalso:
    """Reemplaza httpx.Client() dentro de logica_repartidores: distingue la URL de Pedidos de la
    de Productos por el path pedido, sin tocar la red. pedido: dict que devuelve GET
    /pedidos/{id}. productor_por_producto: dict producto_id -> productor_id para GET
    /productos/{id} (usado solo por _pedido_es_de_un_solo_productor)."""
    def __init__(self, pedido, productor_por_producto=None, pedidos_no_disponible=False):
        self._pedido = pedido
        self._productor_por_producto = productor_por_producto or {}
        self._pedidos_no_disponible = pedidos_no_disponible

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        if "/pedidos/" in url:
            if self._pedidos_no_disponible:
                raise logica_repartidores.httpx.RequestError("boom", request=None)
            return _RespuestaFalsa(200, self._pedido)
        producto_id = url.rstrip("/").split("/")[-1]
        return _RespuestaFalsa(200, {"productor_id": self._productor_por_producto.get(producto_id)})


def _mockear_pedido(monkeypatch, pedido, productor_por_producto=None, pedidos_no_disponible=False):
    monkeypatch.setattr(
        logica_repartidores.httpx, "Client",
        lambda *a, **kw: _ClienteRepartidoresFalso(pedido, productor_por_producto, pedidos_no_disponible),
    )


def _pedido_falso(peso_total_kg=None, requiere_vehiculo_grande=False, items=None):
    return {
        "peso_total_kg": peso_total_kg,
        "requiere_vehiculo_grande": requiere_vehiculo_grande,
        "items": items if items is not None else [{"producto_id": str(uuid.uuid4())}],
    }


def _crear_repartidor_disponible(capacidad_maxima_kg=None, tipo_vehiculo="moto") -> "main.models.Repartidor":
    """A diferencia de _crear_repartidor_directo (que arranca "ocupado", pensado para los tests
    de liquidación/certificación de arriba), este arranca "disponible" — el estado que
    proponer_envio_a_repartidor exige para considerar un candidato."""
    db = main.SessionLocal()
    try:
        repartidor = main.models.Repartidor(
            usuario_id=uuid.uuid4(),
            nombre="Repartidor Test",
            dni="12345678",
            estado_disponibilidad="disponible",
            tipo_vehiculo=tipo_vehiculo,
            capacidad_maxima_kg=capacidad_maxima_kg,
        )
        db.add(repartidor)
        db.commit()
        db.refresh(repartidor)
        db.expunge(repartidor)
        return repartidor
    finally:
        db.close()


@pytest.fixture
def matching():
    """Los tests de matching de abajo, a diferencia de _crear_repartidor_directo (que arranca
    "ocupado" justamente para NUNCA ser un candidato real para otro test), crean repartidores
    "disponible" a propósito — es lo que proponer_envio_a_repartidor necesita para encontrarlos.
    Sin este archivo aislar tests por transacción (comparten un único Postgres real, ver docstring
    del módulo), un repartidor "disponible" que un test deja sin consumir queda como candidato
    fantasma para CUALQUIER test posterior que dispare intentar_resolver_envio_huerfano —
    crear_repartidor siempre lo hace al registrar uno nuevo. Este fixture borra al terminar (pase
    o falle el test) todo lo que el test haya registrado en las listas que devuelve.

    Antes de arrancar, además, neutraliza cualquier repartidor "disponible" que ya exista en la
    tabla: los tests de liquidación/certificación de más arriba en este archivo dejan sus propios
    repartidores "disponible" otra vez al completar una entrega real (ver actualizar_estado en
    main.py, líneas 200/263) — sin capacidad declarada (NULL), esos son candidatos fantasma
    igual de válidos que cualquier otro cuando un test de acá abajo prueba el caso "peso
    desconocido" (sin filtro de capacidad, exactamente el hueco por el que se cuelan). No hace
    falta revertir este cambio al terminar: son repartidores de tests ya completados, que no
    vuelven a mirar su propio estado_disponibilidad después de terminar."""
    db_previo = main.SessionLocal()
    try:
        db_previo.query(main.models.Repartidor).filter(
            main.models.Repartidor.estado_disponibilidad == "disponible"
        ).update({"estado_disponibilidad": "ocupado"}, synchronize_session=False)
        db_previo.commit()
    finally:
        db_previo.close()

    repartidor_ids, envio_ids = [], []
    yield repartidor_ids, envio_ids
    db = main.SessionLocal()
    try:
        if repartidor_ids:
            db.query(main.models.Repartidor).filter(main.models.Repartidor.id.in_(repartidor_ids)).delete(synchronize_session=False)
        if envio_ids:
            db.query(main.models.Envio).filter(main.models.Envio.id.in_(envio_ids)).delete(synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_proponer_envio_con_peso_bajo_capacidad_de_todos_prioriza_el_mas_chico(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    chico = _crear_repartidor_disponible(capacidad_maxima_kg=50)
    grande = _crear_repartidor_disponible(capacidad_maxima_kg=200)
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids += [chico.id, grande.id]
    envio_ids.append(envio.id)

    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=20))

    db = main.SessionLocal()
    try:
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
    finally:
        db.close()

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "propuesto"
    assert str(envio_recargado.repartidor_id) == str(chico.id)  # el más chico que alcanza, no cualquiera


def test_proponer_envio_con_peso_que_solo_un_vehiculo_grande_puede_llevar(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    pequeno = _crear_repartidor_disponible(capacidad_maxima_kg=10)  # insuficiente, aunque se crea primero
    grande = _crear_repartidor_disponible(capacidad_maxima_kg=100)  # suficiente
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids += [pequeno.id, grande.id]
    envio_ids.append(envio.id)

    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=50))

    db = main.SessionLocal()
    try:
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
    finally:
        db.close()

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "propuesto"
    assert str(envio_recargado.repartidor_id) == str(grande.id)  # NO el primero disponible (el pequeño)


def test_proponer_envio_sin_capacidad_suficiente_y_un_solo_productor_queda_pendiente_entrega_directa(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    insuficiente = _crear_repartidor_disponible(capacidad_maxima_kg=10)  # insuficiente para los 50 kg de abajo
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids.append(insuficiente.id)
    envio_ids.append(envio.id)

    producto_a, producto_b = str(uuid.uuid4()), str(uuid.uuid4())
    mismo_productor = str(uuid.uuid4())
    pedido = _pedido_falso(
        peso_total_kg=50,
        requiere_vehiculo_grande=True,
        items=[{"producto_id": producto_a}, {"producto_id": producto_b}],
    )
    _mockear_pedido(monkeypatch, pedido, productor_por_producto={producto_a: mismo_productor, producto_b: mismo_productor})

    db = main.SessionLocal()
    try:
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
    finally:
        db.close()

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "pendiente_entrega_directa"
    assert envio_recargado.repartidor_id is None
    # El mismo productor_id ya resuelto para decidir la transición queda guardado — no se
    # descarta, para que GET /envios/pendientes-entrega-directa lo pueda filtrar server-side.
    assert str(envio_recargado.productor_id) == mismo_productor


def test_proponer_envio_sin_capacidad_suficiente_y_varios_productores_sigue_pendiente_asignacion(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    insuficiente = _crear_repartidor_disponible(capacidad_maxima_kg=10)  # insuficiente para los 50 kg de abajo
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids.append(insuficiente.id)
    envio_ids.append(envio.id)

    producto_a, producto_b = str(uuid.uuid4()), str(uuid.uuid4())
    pedido = _pedido_falso(
        peso_total_kg=50,
        requiere_vehiculo_grande=True,
        items=[{"producto_id": producto_a}, {"producto_id": producto_b}],
    )
    # Dos productores DISTINTOS — no se puede resolver un único productor.
    _mockear_pedido(monkeypatch, pedido, productor_por_producto={producto_a: str(uuid.uuid4()), producto_b: str(uuid.uuid4())})

    db = main.SessionLocal()
    try:
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
    finally:
        db.close()

    # Comportamiento actual: NO se inventa un estado nuevo cuando no se puede confirmar un solo
    # productor — el hilo de reintento de huérfanos ya existente lo sigue intentando después.
    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "pendiente_asignacion"
    # Había un candidato disponible (insuficiente), pero ninguno con capacidad suficiente — no
    # "nadie disponible en absoluto".
    assert envio_recargado.motivo_pendiente == "sin_capacidad_suficiente"


def test_proponer_envio_con_peso_desconocido_no_aplica_filtro_de_capacidad_regresion(monkeypatch, matching):
    """Regresión: un repartidor SIN capacidad_maxima_kg declarada (legado, previo a esta
    sub-entrega) sigue siendo un candidato válido cuando el peso del pedido es desconocido — el
    comportamiento debe ser idéntico al de antes de este cambio, sin ningún filtro."""
    repartidor_ids, envio_ids = matching
    sin_capacidad = _crear_repartidor_disponible(capacidad_maxima_kg=None)
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids.append(sin_capacidad.id)
    envio_ids.append(envio.id)

    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=None))

    db = main.SessionLocal()
    try:
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
    finally:
        db.close()

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "propuesto"
    assert str(envio_recargado.repartidor_id) == str(sin_capacidad.id)


def test_proponer_envio_con_pedidos_inalcanzable_degrada_a_peso_desconocido(monkeypatch, matching):
    """Si Pedidos no responde, no se bloquea la asignación — se comporta como si el peso fuera
    desconocido (mismo criterio que peso_total_kg null)."""
    repartidor_ids, envio_ids = matching
    disponible = _crear_repartidor_disponible(capacidad_maxima_kg=None)
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids.append(disponible.id)
    envio_ids.append(envio.id)

    _mockear_pedido(monkeypatch, pedido=None, pedidos_no_disponible=True)

    db = main.SessionLocal()
    try:
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
    finally:
        db.close()

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "propuesto"
    assert str(envio_recargado.repartidor_id) == str(disponible.id)


# ============ motivo_pendiente + GET /envios/pendientes-por-capacidad ============

def test_motivo_pendiente_sin_repartidor_disponible_cuando_nadie_esta_disponible(monkeypatch, matching):
    """Cero repartidores disponibles, aunque el peso SÍ se conoce — la ausencia total de
    candidatos es "sin_repartidor_disponible", no "sin_capacidad_suficiente" (que implicaría que
    había alguien, solo que no alcanzaba)."""
    _, envio_ids = matching
    envio = _crear_envio_directo(None, estado="pendiente")
    envio_ids.append(envio.id)

    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=50))

    db = main.SessionLocal()
    try:
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
    finally:
        db.close()

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "pendiente_asignacion"
    assert envio_recargado.motivo_pendiente == "sin_repartidor_disponible"


def test_motivo_pendiente_se_limpia_al_asignar_exitosamente(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    suficiente = _crear_repartidor_disponible(capacidad_maxima_kg=100)
    # Simula un intento previo fallido: el envío ya venía con un motivo_pendiente asignado.
    envio = _crear_envio_directo(None, estado="pendiente_asignacion", motivo_pendiente="sin_repartidor_disponible")
    repartidor_ids.append(suficiente.id)
    envio_ids.append(envio.id)

    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=50))

    db = main.SessionLocal()
    try:
        logica_repartidores.proponer_envio_a_repartidor(envio.id, db)
    finally:
        db.close()

    envio_recargado = _envio_recargado(envio.id)
    assert envio_recargado.estado == "propuesto"
    assert str(envio_recargado.repartidor_id) == str(suficiente.id)
    assert envio_recargado.motivo_pendiente is None


def test_envios_pendientes_por_capacidad_filtra_correctamente():
    sin_capacidad = _crear_envio_directo(None, estado="pendiente_asignacion", motivo_pendiente="sin_capacidad_suficiente")
    _crear_envio_directo(None, estado="pendiente_asignacion", motivo_pendiente="sin_repartidor_disponible")
    _crear_envio_directo(None, estado="propuesto", motivo_pendiente=None)

    _auth(str(uuid.uuid4()), rol="admin")
    resp = client.get("/envios/pendientes-por-capacidad")

    assert resp.status_code == 200, resp.text
    ids = {e["id"] for e in resp.json()}
    assert str(sin_capacidad.id) in ids
    for e in resp.json():
        assert e["motivo_pendiente"] == "sin_capacidad_suficiente"
        assert e["estado"] == "pendiente_asignacion"


# ============ POST /repartidores: tipo_vehiculo / capacidad_maxima_kg ============

def _payload_repartidor(**overrides):
    datos = {
        "nombre": "Repartidor Test",
        "dni": "12345678",
        "tipo_vehiculo": "moto",
        "capacidad_maxima_kg": 30.0,
    }
    datos.update(overrides)
    return datos


def test_crear_repartidor_con_vehiculo_y_capacidad_validos_funciona():
    _auth(str(uuid.uuid4()))
    resp = client.post("/repartidores", json=_payload_repartidor())

    assert resp.status_code == 200, resp.text
    cuerpo = resp.json()
    assert cuerpo["tipo_vehiculo"] == "moto"
    assert float(cuerpo["capacidad_maxima_kg"]) == 30.0


def test_crear_repartidor_con_tipo_vehiculo_invalido_falla_422():
    _auth(str(uuid.uuid4()))
    resp = client.post("/repartidores", json=_payload_repartidor(tipo_vehiculo="bicicleta"))

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "El tipo de vehículo debe ser uno de: moto, auto, camioneta, camion"


def test_crear_repartidor_con_capacidad_cero_falla_422():
    _auth(str(uuid.uuid4()))
    resp = client.post("/repartidores", json=_payload_repartidor(capacidad_maxima_kg=0))

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "La capacidad máxima debe ser mayor a 0 kg"


def test_crear_repartidor_con_capacidad_negativa_falla_422():
    _auth(str(uuid.uuid4()))
    resp = client.post("/repartidores", json=_payload_repartidor(capacidad_maxima_kg=-5))

    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"] == "La capacidad máxima debe ser mayor a 0 kg"


# ============ Entrega directa: GET /envios/pendientes-entrega-directa y PATCH por productor ============

class _ClienteProductoresFalso:
    """Reemplaza httpx.Client() dentro de main: GET /productores/me devuelve un productor fijo,
    sin tocar la red — mismo espíritu que _ClienteRepartidoresFalso, pero para el único call
    site de Transporte hacia Productores."""
    def __init__(self, productor_id, status_code=200):
        self._productor_id = productor_id
        self._status_code = status_code

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        return _RespuestaFalsa(self._status_code, {"id": self._productor_id})


def _mockear_productor_autenticado(monkeypatch, productor_id, status_code=200):
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ClienteProductoresFalso(productor_id, status_code))


def test_envios_pendientes_entrega_directa_filtra_por_productor_correcto(monkeypatch):
    productor_a, productor_b = str(uuid.uuid4()), str(uuid.uuid4())
    envio_de_a = _crear_envio_directo(None, estado="pendiente_entrega_directa", productor_id=productor_a)
    _crear_envio_directo(None, estado="pendiente_entrega_directa", productor_id=productor_b)
    # Mismo productor A, pero en otro estado — no debe aparecer aunque el productor coincida.
    _crear_envio_directo(None, estado="propuesto", productor_id=productor_a)

    _mockear_productor_autenticado(monkeypatch, productor_a)
    _auth(str(uuid.uuid4()), rol="productor")
    resp = client.get("/envios/pendientes-entrega-directa")

    assert resp.status_code == 200, resp.text
    ids = {e["id"] for e in resp.json()}
    assert ids == {str(envio_de_a.id)}


class _ClienteEntregaDirectaFalso:
    """httpx.Client es el MISMO objeto de módulo compartido por TODO archivo que hace
    `import httpx` (main.py, logica_certificacion.py, etc. — Python cachea el módulo una sola
    vez en sys.modules) — mockearlo dos veces con dos propósitos distintos en un solo test (uno
    para /productores/me, otro para /certificacion/...) hace que el segundo pise al primero. Este
    cliente combinado responde según la URL, cubriendo TODAS las llamadas salientes de la
    request completa "productor marca entregado": la propia (GET /productores/me) y la que
    dispara notificar_entrega_a_certificacion (GET /pedidos/{id}, POST a Certificación)."""
    def __init__(self, productor_id, producto_id=None):
        self._productor_id = productor_id
        self._producto_id = producto_id or str(uuid.uuid4())

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        if "/productores/me" in url:
            return _RespuestaFalsa(200, {"id": self._productor_id})
        return _RespuestaFalsa(200, {"items": [{"producto_id": self._producto_id}]})

    def post(self, url, **kwargs):
        return _RespuestaFalsa(200, {"mensaje": "ok"})


def test_actualizar_estado_productor_marca_entregado_si_le_corresponde(monkeypatch):
    productor_id = str(uuid.uuid4())
    envio = _crear_envio_directo(None, estado="pendiente_entrega_directa", productor_id=productor_id)

    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ClienteEntregaDirectaFalso(productor_id))

    _auth(str(uuid.uuid4()), rol="productor")
    resp = client.patch(f"/envios/{envio.id}/estado", json={"estado": "entregado"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["estado"] == "entregado"


def test_actualizar_estado_productor_sobre_envio_de_otro_productor_falla_403(monkeypatch):
    envio = _crear_envio_directo(None, estado="pendiente_entrega_directa", productor_id=str(uuid.uuid4()))

    _mockear_productor_autenticado(monkeypatch, str(uuid.uuid4()))  # un productor DISTINTO
    _auth(str(uuid.uuid4()), rol="productor")
    resp = client.patch(f"/envios/{envio.id}/estado", json={"estado": "entregado"})

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "No puedes actualizar un envío que no te corresponde"


def test_actualizar_estado_productor_sobre_envio_no_pendiente_entrega_directa_falla_409(monkeypatch):
    productor_id = str(uuid.uuid4())
    envio = _crear_envio_directo(None, estado="propuesto", productor_id=productor_id)

    _mockear_productor_autenticado(monkeypatch, productor_id)
    _auth(str(uuid.uuid4()), rol="productor")
    resp = client.patch(f"/envios/{envio.id}/estado", json={"estado": "entregado"})

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "Este envío no está pendiente de entrega directa"


def test_actualizar_estado_productor_con_estado_distinto_de_entregado_falla_403(monkeypatch):
    productor_id = str(uuid.uuid4())
    envio = _crear_envio_directo(None, estado="pendiente_entrega_directa", productor_id=productor_id)

    _mockear_productor_autenticado(monkeypatch, productor_id)
    _auth(str(uuid.uuid4()), rol="productor")
    resp = client.patch(f"/envios/{envio.id}/estado", json={"estado": "en_camino"})

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Un productor solo puede marcar un envío como entregado"


def test_actualizar_estado_repartidor_sigue_funcionando_igual_regresion(monkeypatch):
    """El repartidor no queda sujeto a la whitelist nueva del productor — puede seguir
    transicionando a estados intermedios como "en_camino", exactamente igual que antes."""
    usuario_id = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_id)
    envio = _crear_envio_directo(repartidor.id, estado="asignado")


    _auth(usuario_id)  # rol="repartidor" por defecto
    resp = client.patch(f"/envios/{envio.id}/estado", json={"estado": "en_camino"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["estado"] == "en_camino"


# ============ Los secretos de servicio fallan cerrados ============

def test_los_endpoints_protegidos_por_secreto_rechazan_a_todos_si_el_secreto_no_esta_configurado(monkeypatch):
    """Antes cada guarda hacía `if cabecera != SECRETO`: con la variable de entorno sin definir
    (SECRETO = None) una petición sin cabecera (None) resultaba igual y PASABA. Ahora, sin secreto
    configurado, no pasa nadie; y con uno configurado solo pasa el correcto."""
    import uuid as _uuid
    protegidos = [
        ("DELETE", f"/envios/{_uuid.uuid4()}", None, "QA_LIMPIEZA_SECRETO"),
        ("DELETE", f"/repartidores/{_uuid.uuid4()}", None, "QA_LIMPIEZA_SECRETO"),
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



# ============ Privacidad: quién ve un envío, el PIN de entrega y el tope de intentos ============

class _ClientePedidosFalso:
    """Reemplaza httpx.Client() para las llamadas a Pedidos: guarda cada (url, kwargs) para poder
    comprobar que se usó la ruta interna con el secreto, y responde un pedido fijo."""
    def __init__(self, pedido, llamadas, status=200, roto=False):
        self._pedido, self._llamadas, self._status, self._roto = pedido, llamadas, status, roto

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self._llamadas.append((url, kwargs))
        if self._roto:
            raise main.httpx.RequestError("boom", request=None)
        return _RespuestaFalsa(self._status, self._pedido)


def _pedido_de(comprador_sub, **extra):
    return {"id": str(uuid.uuid4()), "usuario_id": str(comprador_sub), "destino_latitud": "-13.16",
            "destino_longitud": "-74.22", **extra}


def _mockear_pedidos(monkeypatch, pedido, status=200, roto=False):
    llamadas = []
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ClientePedidosFalso(pedido, llamadas, status, roto))
    return llamadas


def _sin_sesion():
    main.app.dependency_overrides.pop(verificar_token, None)
    main.app.dependency_overrides.pop(security, None)


# ---- El PIN de entrega en las respuestas ----
# Antes se buscaba el PIN como texto en toda la respuesta (en resp.text): fallaba por casualidad cuando esos 4
# dígitos aparecían dentro de otra cosa (una fecha con microsegundos, un UUID). Ahora se mira la estructura: ningún objeto
# trae un campo de PIN, con ningún nombre (pin, pin_entrega, pinEntrega, PIN...), y ningún campo vale exactamente el PIN.
def _claves_y_valores(dato):
    """(claves, valores escalares) de una respuesta JSON, a cualquier profundidad."""
    claves, valores = [], []
    pendientes = [dato]
    while pendientes:
        actual = pendientes.pop()
        if isinstance(actual, dict):
            claves.extend(actual.keys())
            pendientes.extend(actual.values())
        elif isinstance(actual, list):
            pendientes.extend(actual)
        else:
            valores.append(actual)
    return claves, valores


def _es_campo_de_pin(clave) -> bool:
    """La palabra "pin" en el nombre del campo, en snake_case o camelCase (pin_entrega, pinEntrega, codigo_pin, PIN), sin
    confundirla con otras palabras que la contienen (opinion, spinner)."""
    palabras = re.split(r"[^a-z0-9]+", re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(clave)).lower())
    return "pin" in palabras


def _sin_pin(resp, *pines):
    try:
        cuerpo = resp.json()
    except ValueError:
        cuerpo = resp.text  # una respuesta sin JSON: el texto entero es su único valor
    claves, valores = _claves_y_valores(cuerpo)
    con_pin = [clave for clave in claves if _es_campo_de_pin(clave)]
    exactos = [valor for valor in valores if valor is not None and str(valor).strip() in pines]
    assert not con_pin and not exactos, f"campos de PIN: {con_pin}; valores iguales al PIN: {exactos}"


def test_la_comprobacion_del_pin_lo_detecta_con_cualquier_nombre_y_no_falla_por_casualidad():
    class Respuesta:
        def __init__(self, cuerpo):
            self.cuerpo = cuerpo

        def json(self):
            return self.cuerpo

    _sin_pin(Respuesta({"id": "a7391b00-0000-4000-8000-000000007391", "fecha": "2026-11-22T23:16:41.739123",
                        "lista": [{"monto": 17391, "opinion": "7391 kg", "spinner": None}]}), "7391")
    for con_pin in ({"pin_entrega": None}, {"envio": {"pinEntrega": "1"}}, [{"PIN": "x"}], {"codigo_pin": "x"},
                    {"codigo": "7391"}, {"envios": [{"codigo": 7391}]}, {"codigo": " 7391 "}):
        with pytest.raises(AssertionError):
            _sin_pin(Respuesta(con_pin), "7391")


def test_un_envio_no_se_puede_leer_sin_sesion():
    envio = _crear_envio_directo(_crear_repartidor_directo().id, estado="en_camino", pin_entrega="7391")
    _sin_sesion()
    try:
        for ruta in (f"/envios/{envio.pedido_id}", f"/envios/{envio.id}/ruta"):
            resp = client.get(ruta)
            assert resp.status_code in (401, 403), (ruta, resp.status_code)
            _sin_pin(resp, "7391")
    finally:
        _auth(str(uuid.uuid4()))


def test_el_comprador_dueno_ve_su_envio_con_el_pin(monkeypatch):
    comprador = str(uuid.uuid4())
    envio = _crear_envio_directo(_crear_repartidor_directo().id, estado="en_camino", pin_entrega="7391")
    _mockear_pedidos(monkeypatch, _pedido_de(comprador))

    _auth(comprador, "comprador")
    resp = client.get(f"/envios/{envio.pedido_id}")

    assert resp.status_code == 200, resp.text
    assert resp.json()["pin_entrega"] == "7391"
    assert resp.json()["id"] == str(envio.id)


def test_un_comprador_ajeno_no_ve_el_envio_ni_su_pin_ni_su_ruta(monkeypatch):
    envio = _crear_envio_directo(_crear_repartidor_directo().id, estado="en_camino", pin_entrega="7391")
    _mockear_pedidos(monkeypatch, _pedido_de(uuid.uuid4()))  # el pedido es de otro comprador

    _auth(str(uuid.uuid4()), "comprador")
    for ruta in (f"/envios/{envio.pedido_id}", f"/envios/{envio.id}/ruta"):
        resp = client.get(ruta)
        assert resp.status_code == 403, (ruta, resp.text)
        _sin_pin(resp, "7391")


def test_el_repartidor_asignado_ve_el_envio_pero_sin_el_pin():
    """El PIN es la prueba de que el comprador recibió el pedido: si el repartidor lo leyera, podría
    marcar la entrega sin verlo y cobrar la liquidación."""
    usuario = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario)
    envio = _crear_envio_directo(repartidor.id, estado="en_camino", pin_entrega="7391")

    _auth(usuario)
    resp = client.get(f"/envios/{envio.pedido_id}")

    assert resp.status_code == 200, resp.text
    _sin_pin(resp, "7391")


def test_otro_repartidor_no_ve_un_envio_que_no_es_suyo():
    dueno = _crear_repartidor_directo(usuario_id=str(uuid.uuid4()))
    envio = _crear_envio_directo(dueno.id, estado="en_camino", pin_entrega="7391")
    otro = str(uuid.uuid4())
    _crear_repartidor_directo(usuario_id=otro)

    _auth(otro)
    for ruta in (f"/envios/{envio.pedido_id}", f"/envios/{envio.id}/ruta"):
        resp = client.get(ruta)
        assert resp.status_code == 403, (ruta, resp.text)
        _sin_pin(resp, "7391")


def test_el_admin_ve_el_envio_con_el_pin_y_un_productor_no_lo_ve():
    envio = _crear_envio_directo(_crear_repartidor_directo().id, estado="en_camino", pin_entrega="7391")

    _auth(str(uuid.uuid4()), "admin")
    admin = client.get(f"/envios/{envio.pedido_id}")
    assert admin.status_code == 200 and admin.json()["pin_entrega"] == "7391"

    _auth(str(uuid.uuid4()), "productor")
    productor = client.get(f"/envios/{envio.pedido_id}")
    assert productor.status_code == 403 and "7391" not in productor.text


def test_la_ruta_del_envio_solo_la_ven_el_comprador_dueno_y_el_repartidor_asignado(monkeypatch):
    comprador, usuario_repartidor = str(uuid.uuid4()), str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario_repartidor)
    envio = _crear_envio_directo(repartidor.id, estado="en_camino", pin_entrega="7391")
    _mockear_pedidos(monkeypatch, _pedido_de(comprador))

    _auth(comprador, "comprador")
    duenio = client.get(f"/envios/{envio.id}/ruta")
    assert duenio.status_code == 200, duenio.text
    assert "7391" not in duenio.text

    _auth(usuario_repartidor)
    assert client.get(f"/envios/{envio.id}/ruta").status_code == 200


def test_transporte_le_pide_el_pedido_a_pedidos_por_la_ruta_interna_con_el_secreto(monkeypatch):
    import pedidos_interno
    monkeypatch.setattr(pedidos_interno, "TRANSPORTE_A_PEDIDOS_SECRETO", "secreto-de-prueba-pedidos")
    comprador = str(uuid.uuid4())
    envio = _crear_envio_directo(_crear_repartidor_directo().id, estado="en_camino")
    llamadas = _mockear_pedidos(monkeypatch, _pedido_de(comprador))

    _auth(comprador, "comprador")
    assert client.get(f"/envios/{envio.pedido_id}").status_code == 200

    url, kwargs = llamadas[0]
    assert url.endswith(f"/pedidos/interno/{envio.pedido_id}")
    assert kwargs["headers"] == {"X-Servicio-Secreto": "secreto-de-prueba-pedidos"}


def test_los_procesos_internos_tambien_usan_la_ruta_interna_de_pedidos(monkeypatch):
    """Proponer un envío, liquidar al repartidor y certificar la entrega no tienen a un usuario detrás:
    si siguieran llamando a GET /pedidos/{id} (que ahora exige sesión), dejarían de funcionar."""
    import pedidos_interno
    monkeypatch.setattr(pedidos_interno, "TRANSPORTE_A_PEDIDOS_SECRETO", "secreto-de-prueba-pedidos")
    llamadas = []

    class _Captura:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url, **kwargs):
            llamadas.append((url, kwargs))
            return _RespuestaFalsa(200, {"costo_envio": 5.0, "items": []})

        def post(self, url, **kwargs):
            return _RespuestaFalsa(200, {"mensaje": "ok"})

    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _Captura())
    repartidor = _crear_repartidor_directo()
    envio = _crear_envio_directo(repartidor.id, estado="entregado")

    db = main.SessionLocal()
    try:
        logica_repartidores._obtener_pedido(str(envio.pedido_id))
        logica_certificacion.notificar_entrega_a_certificacion(db, _envio_recargado(envio.id))
        logica_liquidacion_repartidor.notificar_liquidacion_repartidor(db, _envio_recargado(envio.id))
    finally:
        db.close()

    assert len(llamadas) >= 3
    for url, kwargs in llamadas:
        if "/pedidos/" in url:
            assert "/pedidos/interno/" in url, url
            assert kwargs["headers"] == {"X-Servicio-Secreto": "secreto-de-prueba-pedidos"}


def test_si_pedidos_no_responde_ver_un_envio_da_503_no_un_error_del_servidor(monkeypatch):
    comprador = str(uuid.uuid4())
    envio = _crear_envio_directo(_crear_repartidor_directo().id, estado="en_camino")
    _mockear_pedidos(monkeypatch, None, roto=True)

    _auth(comprador, "comprador")
    assert client.get(f"/envios/{envio.pedido_id}").status_code == 503


def test_un_id_de_pedido_o_envio_mal_formado_falla_422(monkeypatch):
    _auth(str(uuid.uuid4()), "admin")
    assert client.get("/envios/no-es-un-uuid").status_code == 422
    assert client.get("/envios/no-es-un-uuid/ruta").status_code == 422


def test_un_repartidor_solo_lista_sus_propios_envios_y_sin_pin():
    usuario = str(uuid.uuid4())
    mio = _crear_envio_directo(_crear_repartidor_directo(usuario_id=usuario).id, estado="en_camino", pin_entrega="7391")
    ajeno = _crear_envio_directo(_crear_repartidor_directo(usuario_id=str(uuid.uuid4())).id, estado="en_camino", pin_entrega="5150")

    _auth(usuario)
    resp = client.get("/envios")

    assert resp.status_code == 200, resp.text
    ids = [e["id"] for e in resp.json()]
    assert ids == [str(mio.id)]
    assert str(ajeno.id) not in ids
    _sin_pin(resp, "7391", "5150")


def test_un_usuario_repartidor_sin_perfil_lista_cero_envios():
    _auth(str(uuid.uuid4()))
    resp = client.get("/envios")
    assert resp.status_code == 200 and resp.json() == []


def test_las_respuestas_que_devuelven_un_envio_no_llevan_el_pin(monkeypatch):
    usuario = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario)
    propuesto = _crear_envio_directo(repartidor.id, estado="propuesto", pin_entrega="7391")
    _mockear_pedidos(monkeypatch, _pedido_de(str(uuid.uuid4()), estado="confirmado"))

    _auth(usuario)
    propuestas = client.get("/envios/propuestas")
    assert propuestas.status_code == 200 and propuestas.text.count("pin_entrega") == 0

    aceptado = client.post(f"/envios/{propuesto.id}/aceptar")
    assert aceptado.status_code == 200, aceptado.text
    assert "pin_entrega" not in aceptado.json() and "7391" not in aceptado.text

    ubicacion = client.patch(f"/envios/{propuesto.id}/ubicacion", json={"latitud": "-13.16", "longitud": "-74.22"})
    assert ubicacion.status_code == 200, ubicacion.text
    assert "pin_entrega" not in ubicacion.json()


# ---- un repartidor no puede aceptar un pedido sin pagar

def _preparar_propuesta(monkeypatch, estado_pedido):
    usuario = str(uuid.uuid4())
    propuesto = _crear_envio_directo(_crear_repartidor_directo(usuario_id=usuario).id, estado="propuesto")
    monkeypatch.setattr(main, "registrar_evento", MagicMock(wraps=main.registrar_evento))
    _mockear_pedidos(monkeypatch, _pedido_de(str(uuid.uuid4()), estado=estado_pedido))
    _auth(usuario)
    return propuesto


@pytest.mark.parametrize("estado_pedido", ["pendiente", "cancelado"])
def test_no_se_acepta_la_propuesta_de_un_pedido_sin_pagar(monkeypatch, estado_pedido):
    propuesto = _preparar_propuesta(monkeypatch, estado_pedido)

    resp = client.post(f"/envios/{propuesto.id}/aceptar")

    assert resp.status_code == 409, resp.text
    assert "pago" in resp.json()["detail"]
    assert _envio_recargado(propuesto.id).estado == "propuesto"  # no avanzó
    main.registrar_evento.assert_not_called()  # ni un aviso


def test_se_acepta_la_propuesta_de_un_pedido_pagado(monkeypatch):
    propuesto = _preparar_propuesta(monkeypatch, "confirmado")

    resp = client.post(f"/envios/{propuesto.id}/aceptar")

    assert resp.status_code == 200, resp.text
    assert _envio_recargado(propuesto.id).estado == "asignado"


def test_si_pedidos_no_responde_no_se_acepta_a_ciegas(monkeypatch):
    usuario = str(uuid.uuid4())
    propuesto = _crear_envio_directo(_crear_repartidor_directo(usuario_id=usuario).id, estado="propuesto")
    _mockear_pedidos(monkeypatch, None, roto=True)
    _auth(usuario)

    assert client.post(f"/envios/{propuesto.id}/aceptar").status_code == 503
    assert _envio_recargado(propuesto.id).estado == "propuesto"


# ---- tope de intentos con el PIN

def _preparar_entrega_con_pin(monkeypatch, pin="7391"):
    usuario = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario)
    envio = _crear_envio_directo(repartidor.id, estado="en_camino", pin_entrega=pin)
    _mockear_pagos_ok(monkeypatch)
    _mockear_certificacion_ok(monkeypatch)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://fake/foto-entrega.jpg")
    _auth(usuario)
    return envio


def test_tras_cinco_codigos_incorrectos_el_envio_se_bloquea_aunque_el_sexto_sea_el_bueno(monkeypatch):
    """Sin tope, un repartidor podía probar los 10.000 códigos y marcar la entrega sin ver al comprador."""
    envio = _preparar_entrega_con_pin(monkeypatch)

    for _ in range(main.MAX_INTENTOS_PIN - 1):
        assert _confirmar_entrega(envio.id, pin="0000").status_code == 400

    # el intento que agota el tope ya responde 429, no el siguiente
    ultimo = _confirmar_entrega(envio.id, pin="0000")
    assert ultimo.status_code == 429, ultimo.text
    assert f"se bloqueó {main.BLOQUEO_PIN_MINUTOS} minutos" in ultimo.json()["detail"]

    bloqueado = _confirmar_entrega(envio.id, pin="7391")  # el código correcto, pero ya está bloqueado
    assert bloqueado.status_code == 429, bloqueado.text
    assert "minuto" in bloqueado.json()["detail"]
    recargado = _envio_recargado(envio.id)
    assert recargado.estado == "en_camino"
    assert recargado.pin_bloqueado_hasta is not None


def test_el_bloqueo_del_pin_se_levanta_solo_y_una_entrega_correcta_reinicia_el_contador(monkeypatch):
    envio = _preparar_entrega_con_pin(monkeypatch)
    for _ in range(main.MAX_INTENTOS_PIN):
        assert _confirmar_entrega(envio.id, pin="0000").status_code in (400, 429)

    # pasan los minutos de bloqueo
    db = main.SessionLocal()
    try:
        fila = db.query(main.models.Envio).filter(main.models.Envio.id == envio.id).first()
        fila.pin_bloqueado_hasta = main.datetime.utcnow() - main.timedelta(seconds=1)
        db.commit()
    finally:
        db.close()

    resp = _confirmar_entrega(envio.id, pin="7391")
    assert resp.status_code == 200, resp.text
    recargado = _envio_recargado(envio.id)
    assert recargado.estado == "entregado"
    assert recargado.pin_intentos_fallidos == 0
    assert recargado.pin_bloqueado_hasta is None


def test_menos_de_cinco_fallos_no_bloquean_y_el_codigo_correcto_sigue_funcionando(monkeypatch):
    envio = _preparar_entrega_con_pin(monkeypatch)
    for _ in range(main.MAX_INTENTOS_PIN - 1):
        assert _confirmar_entrega(envio.id, pin="0000").status_code == 400

    assert _envio_recargado(envio.id).pin_bloqueado_hasta is None
    assert _confirmar_entrega(envio.id, pin="7391").status_code == 200


def test_cada_codigo_incorrecto_dice_cuantos_intentos_quedan(monkeypatch):
    """El repartidor tiene que saber, antes de que ocurra, que el envío se va a bloquear."""
    envio = _preparar_entrega_con_pin(monkeypatch)

    detalles = [_confirmar_entrega(envio.id, pin="0000").json()["detail"] for _ in range(main.MAX_INTENTOS_PIN - 1)]

    assert "Te quedan 4 intentos" in detalles[0]
    assert "Te quedan 1 intento antes" in detalles[-1]  # singular en el último
    assert all("no coincide" in d for d in detalles)


# ============ POST /envios/{id}/entregar: la foto se valida por su contenido y su tamaño ============

from comun import imagenes

FOTO_PNG_VALIDA = b"\x89PNG\r\n\x1a\n" + bytes(64)


def _entrega_con_foto(envio_id, contenido, tipo="image/jpeg", pin="7391"):
    return client.post(
        f"/envios/{envio_id}/entregar",
        data={"pin": pin},
        files={"foto": ("foto.jpg", contenido, tipo)},
    )


def test_una_foto_que_no_es_una_imagen_no_entrega_ni_gasta_un_intento_del_codigo(monkeypatch):
    """Antes bastaba ponerle "image/jpeg": se podía subir un HTML, un SVG con scripts o un PDF como evidencia."""
    envio = _preparar_entrega_con_pin(monkeypatch)
    subidas = []
    monkeypatch.setattr(main, "subir_foto_entrega", lambda archivo, tipo: subidas.append(tipo) or "http://fake/foto")

    for contenido in (b"<html>no soy una foto</html>", b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>', b"GIF89a.....", b""):
        resp = _entrega_con_foto(envio.id, contenido)
        assert resp.status_code == 422, (contenido[:20], resp.text)
        assert "JPEG, PNG o WEBP" in resp.json()["detail"]

    recargado = _envio_recargado(envio.id)
    assert recargado.estado == "en_camino"
    assert not recargado.pin_intentos_fallidos  # el código correcto no se "quemó" por una foto mala
    assert subidas == []


def test_una_foto_de_mas_de_5_mb_se_rechaza_con_413_sin_entregar(monkeypatch):
    envio = _preparar_entrega_con_pin(monkeypatch)
    subidas = []
    monkeypatch.setattr(main, "subir_foto_entrega", lambda archivo, tipo: subidas.append(tipo) or "http://fake/foto")
    de_mas = FOTO_JPEG_VALIDA + bytes(imagenes.TAMANO_MAXIMO_BYTES)  # 5 MB y unos bytes: lo rechaza el endpoint
    enorme = FOTO_JPEG_VALIDA + bytes(imagenes.LIMITE_CUERPO_BYTES)  # más que el tope del cuerpo: el middleware

    for contenido in (de_mas, enorme):
        resp = _entrega_con_foto(envio.id, contenido)
        assert resp.status_code == 413, resp.status_code
        assert "5 MB" in resp.json()["detail"]

    assert _envio_recargado(envio.id).estado == "en_camino"
    assert subidas == []


def test_una_foto_valida_se_sube_con_el_tipo_detectado_y_entrega(monkeypatch):
    envio = _preparar_entrega_con_pin(monkeypatch)
    subidas = []

    def subir(archivo, tipo):
        subidas.append((archivo.read(), tipo))
        return "http://fake/foto-entrega.png"

    monkeypatch.setattr(main, "subir_foto_entrega", subir)

    resp = _entrega_con_foto(envio.id, FOTO_PNG_VALIDA, tipo="image/jpeg")  # un PNG que dice ser JPEG

    assert resp.status_code == 200, resp.text
    assert subidas == [(FOTO_PNG_VALIDA, "image/png")]
    assert _envio_recargado(envio.id).estado == "entregado"


# ============ GET /envios/propuestas: cada propuesta trae distancia, peso y tarifa del pedido ============

RESUMEN_DE_PRUEBA = {"distancia_km": 12.4, "peso_total_kg": 30.0, "costo_envio": 8.0, "requiere_vehiculo_grande": False}


def test_una_propuesta_trae_el_resumen_del_pedido_para_decidir(monkeypatch):
    usuario = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario)
    propuesto = _crear_envio_directo(repartidor.id, estado="propuesto", pin_entrega="7391")
    llamadas = _mockear_pedidos(monkeypatch, RESUMEN_DE_PRUEBA)

    _auth(usuario)
    resp = client.get("/envios/propuestas")

    assert resp.status_code == 200, resp.text
    [propuesta] = resp.json()
    assert propuesta["id"] == str(propuesto.id)
    assert propuesta["resumen"] == RESUMEN_DE_PRUEBA
    _sin_pin(resp, "7391")  # el PIN sigue sin salir
    # se le pide a Pedidos por la ruta interna y con el secreto de servicio
    url, kwargs = llamadas[0]
    assert url.endswith(f"/pedidos/interno/{propuesto.pedido_id}/resumen-entrega")
    assert "X-Servicio-Secreto" in kwargs["headers"]


def test_si_pedidos_no_responde_la_propuesta_se_muestra_igual_sin_resumen_y_no_se_insiste(monkeypatch):
    usuario = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario)
    _crear_envio_directo(repartidor.id, estado="propuesto")
    _crear_envio_directo(repartidor.id, estado="propuesto")
    llamadas = _mockear_pedidos(monkeypatch, None, roto=True)

    _auth(usuario)
    resp = client.get("/envios/propuestas")

    assert resp.status_code == 200, resp.text
    assert len(resp.json()) == 2 and all(p["resumen"] is None for p in resp.json())
    assert len(llamadas) == 1  # tras el primer fallo de conexión no se le pregunta por las demás


def test_un_pedido_sin_resumen_o_con_respuesta_rara_deja_esa_propuesta_sin_datos(monkeypatch):
    usuario = str(uuid.uuid4())
    repartidor = _crear_repartidor_directo(usuario_id=usuario)
    _crear_envio_directo(repartidor.id, estado="propuesto")

    for status, cuerpo in ((404, {"detail": "Pedido no encontrado"}), (503, {}), (200, {"distancia_km": "no-es-un-numero"})):
        _mockear_pedidos(monkeypatch, cuerpo, status=status)
        _auth(usuario)
        resp = client.get("/envios/propuestas")
        assert resp.status_code == 200, (status, resp.text)
        assert resp.json()[0]["resumen"] is None, status


def test_sin_propuestas_no_se_le_pregunta_nada_a_pedidos(monkeypatch):
    usuario = str(uuid.uuid4())
    _crear_repartidor_directo(usuario_id=usuario)
    llamadas = _mockear_pedidos(monkeypatch, RESUMEN_DE_PRUEBA)

    _auth(usuario)
    resp = client.get("/envios/propuestas")

    assert resp.status_code == 200 and resp.json() == []
    assert llamadas == []



# ============ Compradores lejanos: agencia de carga, transportistas de carga y viajes compartidos en camión ============

import logica_viajes  # noqa: E402
import rabbitmq_consumer  # noqa: E402

PDF_FALSO = b"%PDF-1.7 documento de prueba"


@pytest.fixture
def lejanos(monkeypatch):
    """Sin RabbitMQ, MinIO, Pagos ni Certificación de verdad: todo queda capturado o simulado."""
    eventos = []
    anotar_eventos(monkeypatch, main, eventos)
    monkeypatch.setattr(main, "subir_foto_entrega", lambda *a, **kw: "http://fake/guia.jpg")
    monkeypatch.setattr(main, "intentar_resolver_envio_huerfano", MagicMock())
    guardados = {}
    monkeypatch.setattr(main, "subir_documento_transportista", lambda datos, tipo: guardados.setdefault(f"doc-{len(guardados)}", datos) and f"doc-{len(guardados) - 1}")
    monkeypatch.setattr(main, "leer_documento_transportista", lambda nombre: guardados[nombre])
    # Pagos y Certificación se simulan reemplazando el mismo httpx.Client: cada test elige cuál necesita.
    _mockear_pagos_ok(monkeypatch)
    return {"eventos": eventos, "guardados": guardados}


def _repartidor(capacidad=None, verificado=False, disponible="disponible"):
    db = main.SessionLocal()
    try:
        r = main.models.Repartidor(usuario_id=uuid.uuid4(), nombre="Transportista QA", dni="12345678",
                                   estado_disponibilidad=disponible, tipo_vehiculo="camion" if capacidad else "moto",
                                   capacidad_maxima_kg=capacidad,
                                   transportista_carga=True if verificado else None,
                                   verificacion_estado="verificado" if verificado else None, placa="ABC-123" if verificado else None)
        db.add(r)
        db.commit()
        db.refresh(r)
        db.expunge(r)
        return r
    finally:
        db.close()


def _envio_lejano(repartidor_id, modalidad, estado="asignado", **extra):
    db = main.SessionLocal()
    try:
        envio = main.models.Envio(repartidor_id=repartidor_id, pedido_id=uuid.uuid4(), estado=estado, pin_entrega="1234",
                                  modalidad_envio=modalidad, **extra)
        db.add(envio)
        db.commit()
        db.refresh(envio)
        db.expunge(envio)
        return envio
    finally:
        db.close()


def _fila(modelo, id_):
    db = main.SessionLocal()
    try:
        return db.query(modelo).filter(modelo.id == id_).first()
    finally:
        db.close()


def _despachar(envio_id, agencia="Shalom", guia="GR-000123"):
    return client.post(f"/envios/{envio_id}/despachar-agencia", data={"agencia": agencia, "numero_guia": guia},
                       files={"foto": ("guia.jpg", FOTO_JPEG_VALIDA, "image/jpeg")})


# ---- viajes compartidos desde los eventos ----

def _preparar_camion(monkeypatch, pedidos, capacidad=100, para_salir=80):
    monkeypatch.setattr(rabbitmq_consumer, "_obtener_pedido", lambda pid: pedidos.get(str(pid)))
    monkeypatch.setattr(logica_viajes, "_destino", lambda did: {"ciudad": "Lima", "camion": {"capacidad_sacos": capacidad, "sacos_para_salir": para_salir}})
    proponer = MagicMock()
    monkeypatch.setattr(rabbitmq_consumer, "proponer_envio_a_repartidor", proponer)
    return proponer


def _envio_del_pedido(pedido_id):
    db = main.SessionLocal()
    try:
        return db.query(main.models.Envio).filter(main.models.Envio.pedido_id == pedido_id).first()
    finally:
        db.close()


def test_los_pedidos_en_camion_se_juntan_en_un_viaje_que_sale_al_80(monkeypatch):
    destino = str(uuid.uuid4())
    p1, p2, p3 = (str(uuid.uuid4()) for _ in range(3))
    pedidos = {p: {"modalidad_envio": "camion", "destino_lejano_id": destino, "sacos": s, "destino_ciudad": "Lima"}
               for p, s in ((p1, 50), (p2, 30), (p3, 40))}
    proponer = _preparar_camion(monkeypatch, pedidos)

    rabbitmq_consumer.crear_envio_si_falta(p1, adelanto=True)
    e1 = _envio_del_pedido(p1)
    viaje = _fila(main.models.Viaje, e1.viaje_id)
    assert (e1.estado, e1.modalidad_envio, e1.sacos, e1.saldo_pagado) == ("esperando_camion", "camion", 50, False)
    assert (viaje.estado, viaje.capacidad_sacos, viaje.sacos_para_salir) == ("abierto", 100, 80)

    rabbitmq_consumer.crear_envio_si_falta(p2, adelanto=True)
    assert _envio_del_pedido(p2).viaje_id == viaje.id
    assert _fila(main.models.Viaje, viaje.id).estado == "listo"  # 80 sacos: ya puede salir

    rabbitmq_consumer.crear_envio_si_falta(p3, adelanto=True)  # 120 > 100: otro viaje
    assert _envio_del_pedido(p3).viaje_id != viaje.id
    proponer.assert_not_called()  # nada en camión se le propone a un repartidor local


def test_si_pedidos_no_responde_el_envio_en_camion_espera_y_el_job_lo_sube(monkeypatch):
    destino, pedido_id = str(uuid.uuid4()), str(uuid.uuid4())
    pedidos = {}
    proponer = _preparar_camion(monkeypatch, pedidos)
    rabbitmq_consumer.crear_envio_si_falta(pedido_id, adelanto=True)  # el adelanto basta para saber que va en camión
    envio = _envio_del_pedido(pedido_id)
    assert (envio.estado, envio.modalidad_envio, envio.viaje_id) == ("esperando_camion", "camion", None)
    proponer.assert_not_called()

    pedidos[pedido_id] = {"modalidad_envio": "camion", "destino_lejano_id": destino, "sacos": 60, "destino_ciudad": "Lima"}
    db = main.SessionLocal()
    try:
        assert logica_viajes.asignar_envios_de_camion_sin_viaje(db, lambda pid: pedidos.get(str(pid))) >= 1
    finally:
        db.close()
    assert _envio_del_pedido(pedido_id).viaje_id is not None


def test_un_pedido_por_agencia_se_propone_a_un_repartidor_local(monkeypatch):
    pedido_id = str(uuid.uuid4())
    proponer = _preparar_camion(monkeypatch, {pedido_id: {"modalidad_envio": "agencia", "destino_ciudad": "Lima"}})
    rabbitmq_consumer.crear_envio_si_falta(pedido_id)
    envio = _envio_del_pedido(pedido_id)
    assert envio.modalidad_envio == "agencia" and envio.destino_ciudad == "Lima"
    proponer.assert_called_once()


def test_el_saldo_pagado_habilita_la_descarga():
    envio = _envio_lejano(None, "camion", estado="esperando_camion", saldo_pagado=False)
    rabbitmq_consumer.marcar_saldo_pagado(str(envio.pedido_id))
    assert _envio_recargado(envio.id).saldo_pagado is True


# ---- por agencia ----

def test_el_repartidor_deja_el_pedido_en_la_agencia_y_queda_libre(lejanos):
    repartidor = _repartidor(disponible="ocupado")
    envio = _envio_lejano(repartidor.id, "agencia", estado="en_camino")
    _auth(str(repartidor.usuario_id), "repartidor")

    assert _despachar(envio.id, guia="?").status_code == 422
    resp = _despachar(envio.id, agencia="  Shalom  ", guia=" GR-000123 ")
    assert resp.status_code == 200, resp.text
    fila = _envio_recargado(envio.id)
    assert (fila.estado, fila.agencia_nombre, fila.numero_guia) == ("en_agencia", "Shalom", "GR-000123")
    assert fila.foto_guia_url == "http://fake/guia.jpg" and fila.fecha_despacho is not None
    assert fila.liquidacion_confirmada is True  # su tramo ya se liquida
    assert _fila(main.models.Repartidor, repartidor.id).estado_disponibilidad == "disponible"
    assert lejanos["eventos"][-1]["estado"] == "en_agencia"
    assert _despachar(envio.id).status_code == 409  # ya está en la agencia
    assert _confirmar_entrega(envio.id).status_code == 409  # por agencia no se entrega con PIN


def test_solo_se_despacha_por_agencia_un_envio_propio_que_va_por_agencia(lejanos):
    repartidor, otro = _repartidor(), _repartidor()
    local = _envio_lejano(repartidor.id, "local")
    ajeno = _envio_lejano(otro.id, "agencia")
    _auth(str(repartidor.usuario_id), "repartidor")
    assert _despachar(local.id).status_code == 409
    assert _despachar(ajeno.id).status_code == 403


def test_el_comprador_confirma_que_recogio_su_pedido(lejanos, monkeypatch):
    comprador = str(uuid.uuid4())
    _mockear_certificacion_ok(monkeypatch)
    envio = _envio_lejano(None, "agencia", estado="en_agencia")
    monkeypatch.setattr(main, "_pedido_interno", lambda pid: {"usuario_id": comprador})

    _auth(str(uuid.uuid4()), "repartidor")
    assert client.post(f"/envios/{envio.id}/recibido").status_code == 403
    _auth(str(uuid.uuid4()), "comprador")
    assert client.post(f"/envios/{envio.id}/recibido").status_code == 403  # no es su pedido

    _auth(comprador, "comprador")
    resp = client.post(f"/envios/{envio.id}/recibido")
    assert resp.status_code == 200, resp.text
    fila = _envio_recargado(envio.id)
    assert fila.estado == "entregado" and fila.fecha_recibido is not None and fila.certificacion_confirmada is True
    assert client.post(f"/envios/{envio.id}/recibido").status_code == 409


# ---- camión: se descarga en destino y con el saldo pagado ----

def _viaje_con(transportista_id, envios_sacos, estado="listo", capacidad=100, para_salir=80):
    db = main.SessionLocal()
    try:
        viaje = main.models.Viaje(destino_lejano_id=uuid.uuid4(), destino_ciudad="Lima", capacidad_sacos=capacidad,
                                  sacos_para_salir=para_salir, estado=estado, transportista_id=transportista_id)
        db.add(viaje)
        db.flush()
        envios = []
        for sacos in envios_sacos:
            envio = main.models.Envio(pedido_id=uuid.uuid4(), estado="esperando_camion", pin_entrega="1234",
                                      modalidad_envio="camion", sacos=sacos, viaje_id=viaje.id, saldo_pagado=False)
            db.add(envio)
            envios.append(envio)
        db.commit()
        ids = (viaje.id, [e.id for e in envios])
        return ids
    finally:
        db.close()


def test_en_camion_no_se_descarga_sin_llegar_ni_sin_el_saldo(lejanos):
    transportista = _repartidor(capacidad=5000, verificado=True, disponible="ocupado")
    viaje_id, (envio_id,) = _viaje_con(transportista.id, [50], estado="en_ruta")
    db = main.SessionLocal()
    try:
        envio = db.query(main.models.Envio).filter(main.models.Envio.id == envio_id).one()
        envio.repartidor_id, envio.estado = transportista.id, "en_camino"
        db.commit()
    finally:
        db.close()
    _auth(str(transportista.usuario_id), "repartidor")
    resp = _confirmar_entrega(envio_id)
    assert resp.status_code == 409 and "llegó" in resp.json()["detail"]

    assert client.post(f"/viajes/{viaje_id}/llegar").status_code == 200
    assert _envio_recargado(envio_id).estado == "en_destino"
    resp = _confirmar_entrega(envio_id)
    assert resp.status_code == 409 and "saldo" in resp.json()["detail"]

    rabbitmq_consumer.marcar_saldo_pagado(str(_envio_recargado(envio_id).pedido_id))
    assert _confirmar_entrega(envio_id).status_code == 200
    assert _fila(main.models.Viaje, viaje_id).estado == "completado"  # era el único envío
    assert _fila(main.models.Repartidor, transportista.id).estado_disponibilidad == "disponible"


# ---- transportistas de carga ----

def _enviar_documentos(placa="abc-123", licencia="q12345678", archivo=PDF_FALSO):
    return client.post("/repartidores/me/carga", data={"placa": placa, "licencia_numero": licencia},
                       files={"licencia": ("licencia.pdf", archivo, "application/pdf"),
                              "tarjeta_propiedad": ("tarjeta.jpg", FOTO_JPEG_VALIDA, "image/jpeg"),
                              "soat": ("soat.pdf", PDF_FALSO, "application/pdf")})


def test_un_transportista_envia_sus_documentos_y_el_admin_los_verifica(lejanos):
    transportista = _repartidor(capacidad=5000)
    _auth(str(transportista.usuario_id), "repartidor")
    assert _enviar_documentos(placa="1").status_code == 422
    assert _enviar_documentos(archivo=b"<html></html>").status_code == 422
    resp = _enviar_documentos()
    assert resp.status_code == 200 and resp.json() == {"verificacion_estado": "pendiente"}
    fila = _fila(main.models.Repartidor, transportista.id)
    assert (fila.placa, fila.licencia_numero, fila.transportista_carga) == ("ABC-123", "Q12345678", True)

    assert client.get("/repartidores/admin/transportistas").status_code == 403
    _auth(str(uuid.uuid4()), "admin")
    [item] = [t for t in client.get("/repartidores/admin/transportistas").json() if t["id"] == str(transportista.id)]
    assert item["documentos"] == {"licencia": "application/pdf", "tarjeta": "image/jpeg", "soat": "application/pdf"}
    doc = client.get(f"/repartidores/admin/transportistas/{transportista.id}/documento/licencia")
    assert doc.status_code == 200 and doc.content == PDF_FALSO and doc.headers["cache-control"] == "no-store"
    assert client.get(f"/repartidores/admin/transportistas/{transportista.id}/documento/otro").status_code == 404
    assert client.post(f"/repartidores/admin/transportistas/{transportista.id}/rechazar", json={"motivo": "x"}).status_code == 422
    rechazo = client.post(f"/repartidores/admin/transportistas/{transportista.id}/rechazar", json={"motivo": "El SOAT está vencido"})
    assert rechazo.json()["verificacion_estado"] == "rechazado" and rechazo.json()["verificacion_motivo"] == "El SOAT está vencido"
    assert client.post(f"/repartidores/admin/transportistas/{transportista.id}/verificar").json()["verificacion_estado"] == "verificado"


def test_un_vehiculo_chico_no_hace_viajes_de_carga(lejanos):
    moto = _repartidor(capacidad=150)
    _auth(str(moto.usuario_id), "repartidor")
    resp = _enviar_documentos()
    assert resp.status_code == 422 and "2500 kg" in resp.json()["detail"]


# ---- viajes: asignar, salir y llegar ----

def test_el_admin_asigna_un_transportista_verificado_con_capacidad_y_el_viaje_sale(lejanos):
    viaje_id, envios = _viaje_con(None, [50, 40], estado="listo")
    sin_verificar, chico, bueno = _repartidor(capacidad=9000), _repartidor(capacidad=2000, verificado=True), _repartidor(capacidad=5000, verificado=True)
    _auth(str(uuid.uuid4()), "admin")
    assert client.post(f"/viajes/{viaje_id}/salir", json={}).status_code == 409  # sin transportista
    assert client.post(f"/viajes/{viaje_id}/asignar", json={"transportista_id": str(sin_verificar.id)}).status_code == 422
    assert client.post(f"/viajes/{viaje_id}/asignar", json={"transportista_id": str(chico.id)}).status_code == 422  # 90 sacos = 4500 kg
    assert client.post(f"/viajes/{viaje_id}/asignar", json={"transportista_id": str(bueno.id)}).status_code == 200
    [listado] = [v for v in client.get("/viajes").json() if v["id"] == str(viaje_id)]
    assert listado["sacos_cargados"] == 90 and listado["transportista"]["placa"] == "ABC-123" and len(listado["envios"]) == 2

    _auth(str(uuid.uuid4()), "repartidor")
    assert client.post(f"/viajes/{viaje_id}/salir", json={}).status_code in (403, 404)  # no es su viaje
    _auth(str(bueno.usuario_id), "repartidor")
    assert [v["id"] for v in client.get("/viajes/mios").json()] == [str(viaje_id)]
    resp = client.post(f"/viajes/{viaje_id}/salir", json={})
    assert resp.status_code == 200 and resp.json()["estado"] == "en_ruta"
    assert all(_envio_recargado(e).estado == "en_camino" and _envio_recargado(e).repartidor_id == bueno.id for e in envios)
    assert _fila(main.models.Repartidor, bueno.id).estado_disponibilidad == "ocupado"
    assert client.post(f"/viajes/{viaje_id}/llegar").json()["estado"] == "llegado"
    assert {_envio_recargado(e).estado for e in envios} == {"en_destino"}


def test_un_viaje_abierto_no_sale_salvo_que_el_admin_lo_fuerce(lejanos):
    transportista = _repartidor(capacidad=5000, verificado=True)
    viaje_id, _ = _viaje_con(transportista.id, [50], estado="abierto")
    _auth(str(transportista.usuario_id), "repartidor")
    resp = client.post(f"/viajes/{viaje_id}/salir", json={"forzar": True})  # el transportista no puede forzar
    assert resp.status_code == 409 and "80 sacos" in resp.json()["detail"]
    _auth(str(uuid.uuid4()), "admin")
    assert client.post(f"/viajes/{viaje_id}/salir", json={"forzar": True}).status_code == 200


def test_el_comprador_ve_cuanto_le_falta_al_camion(lejanos, monkeypatch):
    comprador = str(uuid.uuid4())
    viaje_id, (envio_id, _) = _viaje_con(None, [50, 10], estado="abierto")
    monkeypatch.setattr(main, "_pedido_interno", lambda pid: {"usuario_id": comprador})
    _auth(comprador, "comprador")
    datos = client.get(f"/envios/{_envio_recargado(envio_id).pedido_id}").json()
    assert datos["modalidad_envio"] == "camion" and datos["sacos"] == 50
    assert datos["viaje"]["sacos_cargados"] == 60 and datos["viaje"]["sacos_para_salir"] == 80
    assert datos["viaje"]["estado"] == "abierto" and datos["pin_entrega"] == "1234"



# ============ Una propuesta sin respuesta pasa al siguiente repartidor ============

def _poner_propuesto(envio_id, repartidor_id, hace_minutos):
    from datetime import datetime, timedelta
    db = main.SessionLocal()
    try:
        envio = db.query(main.models.Envio).filter(main.models.Envio.id == envio_id).one()
        envio.estado, envio.repartidor_id = "propuesto", repartidor_id
        envio.fecha_propuesta = datetime.utcnow() - timedelta(minutes=hace_minutos)
        db.query(main.models.Repartidor).filter(main.models.Repartidor.id == repartidor_id).update({"estado_disponibilidad": "ocupado"})
        db.commit()
    finally:
        db.close()


def _rechazos_de(envio_id):
    db = main.SessionLocal()
    try:
        return [(str(r.repartidor_id), r.motivo) for r in db.query(main.models.EnvioRechazo).filter(main.models.EnvioRechazo.envio_id == envio_id)]
    finally:
        db.close()


def _borrar_rechazos(envio_id):
    db = main.SessionLocal()
    try:
        db.query(main.models.EnvioRechazo).filter(main.models.EnvioRechazo.envio_id == envio_id).delete()
        db.commit()
    finally:
        db.close()


def _disponibilidad_de(repartidor_id):
    db = main.SessionLocal()
    try:
        return db.query(main.models.Repartidor).filter(main.models.Repartidor.id == repartidor_id).one().estado_disponibilidad
    finally:
        db.close()


def _sin_otras_propuestas_vencidas():
    """La base de pruebas es compartida y sobrevive entre corridas: otros tests (y corridas anteriores) dejan envíos
    "propuesto" a repartidores que ya se borraron. pasar_propuestas_sin_respuesta los procesa todos y alguno se llevaría
    al repartidor de este test. Se dan por cerrados antes de empezar."""
    db = main.SessionLocal()
    try:
        db.query(main.models.Envio).filter(main.models.Envio.estado == "propuesto").update(
            {"estado": "entregado"}, synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_una_propuesta_sin_respuesta_pasa_al_siguiente_y_libera_al_que_no_respondio(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    _sin_otras_propuestas_vencidas()
    callado = _crear_repartidor_disponible(capacidad_maxima_kg=50)
    otro = _crear_repartidor_disponible(capacidad_maxima_kg=80)
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids += [callado.id, otro.id]
    envio_ids.append(envio.id)
    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=20))
    _poner_propuesto(envio.id, callado.id, hace_minutos=logica_repartidores.PLAZO_RESPUESTA_MINUTOS + 1)
    try:
        db = main.SessionLocal()
        try:
            assert logica_repartidores.pasar_propuestas_sin_respuesta(db) >= 1
        finally:
            db.close()
        recargado = _envio_recargado(envio.id)
        assert (recargado.estado, str(recargado.repartidor_id)) == ("propuesto", str(otro.id))
        assert _disponibilidad_de(callado.id) == "disponible"
        assert _rechazos_de(envio.id) == [(str(callado.id), "sin_respuesta")]
    finally:
        _borrar_rechazos(envio.id)


def test_si_no_hay_nadie_mas_se_le_vuelve_a_ofrecer_al_que_no_respondio(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    _sin_otras_propuestas_vencidas()
    unico = _crear_repartidor_disponible(capacidad_maxima_kg=50)
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids.append(unico.id)
    envio_ids.append(envio.id)
    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=20))
    _poner_propuesto(envio.id, unico.id, hace_minutos=logica_repartidores.PLAZO_RESPUESTA_MINUTOS + 1)
    try:
        db = main.SessionLocal()
        try:
            logica_repartidores.pasar_propuestas_sin_respuesta(db)
        finally:
            db.close()
        recargado = _envio_recargado(envio.id)
        assert (recargado.estado, str(recargado.repartidor_id)) == ("propuesto", str(unico.id))  # nadie más: vuelve a él
        assert _disponibilidad_de(unico.id) == "ocupado"
    finally:
        _borrar_rechazos(envio.id)


def test_una_propuesta_todavia_a_tiempo_no_se_toca(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    _sin_otras_propuestas_vencidas()
    a_tiempo = _crear_repartidor_disponible(capacidad_maxima_kg=50)
    envio = _crear_envio_directo(None, estado="pendiente")
    repartidor_ids.append(a_tiempo.id)
    envio_ids.append(envio.id)
    _poner_propuesto(envio.id, a_tiempo.id, hace_minutos=1)
    db = main.SessionLocal()
    try:
        logica_repartidores.pasar_propuestas_sin_respuesta(db)
    finally:
        db.close()
    assert str(_envio_recargado(envio.id).repartidor_id) == str(a_tiempo.id)
    assert _rechazos_de(envio.id) == []



# ============ Cancelar el envío de un pedido pagado ============

def test_el_envio_se_cancela_si_todavia_no_salio_y_libera_al_repartidor(monkeypatch):
    _auth(str(uuid.uuid4()), rol="admin")
    monkeypatch.setattr(main, "intentar_resolver_envio_huerfano", MagicMock())
    repartidor = _crear_repartidor_directo()
    envio = _crear_envio_directo(repartidor.id, estado="propuesto")

    revisar = client.post(f"/envios/pedido/{envio.pedido_id}/cancelar", params={"solo_revisar": "true"})
    assert revisar.status_code == 200 and revisar.json()["cancelable"] is True
    assert _envio_recargado(envio.id).estado == "propuesto"  # solo revisar no cambia nada

    resp = client.post(f"/envios/pedido/{envio.pedido_id}/cancelar")
    assert resp.status_code == 200 and resp.json()["estado"] == "cancelado"
    assert _envio_recargado(envio.id).estado == "cancelado"
    db = main.SessionLocal()
    try:
        assert db.query(main.models.Repartidor).filter(main.models.Repartidor.id == repartidor.id).one().estado_disponibilidad == "disponible"
    finally:
        db.close()
    assert client.post(f"/envios/pedido/{envio.pedido_id}/cancelar").status_code == 200  # repetir no rompe nada


def test_un_envio_que_ya_salio_no_se_cancela_y_un_pedido_sin_envio_si():
    _auth(str(uuid.uuid4()), rol="admin")
    envio = _crear_envio_directo(None, estado="en_camino")
    resp = client.post(f"/envios/pedido/{envio.pedido_id}/cancelar", params={"solo_revisar": "true"})
    assert resp.status_code == 409 and "en camino" in resp.json()["detail"]
    assert client.post(f"/envios/pedido/{uuid.uuid4()}/cancelar").json()["cancelable"] is True
    _auth(str(uuid.uuid4()), rol="repartidor")
    assert client.post(f"/envios/pedido/{envio.pedido_id}/cancelar").status_code == 403



def test_el_admin_ve_el_nombre_de_los_repartidores():
    repartidor = _crear_repartidor_directo()
    _auth(str(uuid.uuid4()), rol="admin")
    resp = client.get("/repartidores/admin/nombres", params={"ids": f"{repartidor.id},{uuid.uuid4()}"})
    assert resp.status_code == 200 and resp.json() == {str(repartidor.id): repartidor.nombre}
    assert client.get("/repartidores/admin/nombres", params={"ids": "no-es-uuid"}).status_code == 422
    _auth(str(uuid.uuid4()), rol="repartidor")
    assert client.get("/repartidores/admin/nombres", params={"ids": str(repartidor.id)}).status_code == 403



def test_una_propuesta_vencida_de_un_repartidor_borrado_no_traba_a_las_demas(monkeypatch):
    _sin_otras_propuestas_vencidas()
    from datetime import datetime, timedelta
    monkeypatch.setattr(logica_repartidores, "proponer_envio_a_repartidor", MagicMock())
    envio = _crear_envio_directo(uuid.uuid4(), estado="propuesto")  # su repartidor ya no existe
    db = main.SessionLocal()
    try:
        db.query(main.models.Envio).filter(main.models.Envio.id == envio.id).update(
            {"fecha_propuesta": datetime.utcnow() - timedelta(hours=2)})
        db.commit()
        logica_repartidores.pasar_propuestas_sin_respuesta(db)
    finally:
        db.close()
    recargado = _envio_recargado(envio.id)
    assert (recargado.estado, recargado.repartidor_id) == ("pendiente_asignacion", None)



# ============ Hallazgos de la validación con usuarios (2026-10-13) ============

def _sin_otras_entregas_directas():
    """La base de pruebas es compartida: otros tests dejan envíos esperando repartidor ("pendiente_asignacion" o
    "pendiente_entrega_directa"), y como se ofrecen del más antiguo al más nuevo se llevarían al repartidor de este test.
    Se dan por cerrados antes de empezar."""
    db = main.SessionLocal()
    try:
        esperando = ("pendiente_entrega_directa", "pendiente_asignacion")
        db.query(main.models.Envio).filter(main.models.Envio.estado.in_(esperando)).update(
            {"estado": "entregado"}, synchronize_session=False)
        db.commit()
    finally:
        db.close()


def test_una_entrega_directa_se_vuelve_a_ofrecer_cuando_aparece_un_vehiculo_con_espacio(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    _sin_otras_entregas_directas()
    envio = _crear_envio_directo(None, estado="pendiente_entrega_directa", productor_id=uuid.uuid4())
    envio_ids.append(envio.id)
    moto = _crear_repartidor_disponible(capacidad_maxima_kg=30)
    repartidor_ids.append(moto.id)
    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=120, requiere_vehiculo_grande=True))

    db = main.SessionLocal()
    try:
        assert logica_repartidores.reofrecer_entregas_directas(db) == 0  # la moto no alcanza: no se toca
        assert _envio_recargado(envio.id).estado == "pendiente_entrega_directa"
        camioneta = _crear_repartidor_disponible(capacidad_maxima_kg=500, tipo_vehiculo="camioneta")
        repartidor_ids.append(camioneta.id)
        assert logica_repartidores.reofrecer_entregas_directas(db) == 1
    finally:
        db.close()
    recargado = _envio_recargado(envio.id)
    assert (recargado.estado, str(recargado.repartidor_id)) == ("propuesto", str(camioneta.id))


def test_el_repartidor_cambia_su_vehiculo_y_le_llega_lo_que_ahora_puede_llevar(monkeypatch, matching):
    repartidor_ids, envio_ids = matching
    _sin_otras_entregas_directas()
    yo = _crear_repartidor_disponible(capacidad_maxima_kg=30)
    repartidor_ids.append(yo.id)
    envio = _crear_envio_directo(None, estado="pendiente_entrega_directa", productor_id=uuid.uuid4())
    envio_ids.append(envio.id)
    _mockear_pedido(monkeypatch, _pedido_falso(peso_total_kg=120, requiere_vehiculo_grande=True))
    _auth(str(yo.usuario_id), "repartidor")

    resp = client.patch("/repartidores/me/vehiculo", json={"tipo_vehiculo": "camion", "capacidad_maxima_kg": 3000})
    assert resp.status_code == 200, resp.text
    assert resp.json()["tipo_vehiculo"] == "camion" and float(resp.json()["capacidad_maxima_kg"]) == 3000
    recargado = _envio_recargado(envio.id)
    assert (recargado.estado, str(recargado.repartidor_id)) == ("propuesto", str(yo.id))


def test_editar_el_vehiculo_valida_el_tipo_y_la_capacidad():
    yo = _crear_repartidor_directo()
    _auth(str(yo.usuario_id), "repartidor")
    for cuerpo in ({"tipo_vehiculo": "avion", "capacidad_maxima_kg": 100}, {"tipo_vehiculo": "moto", "capacidad_maxima_kg": 0},
                   {"tipo_vehiculo": "moto", "capacidad_maxima_kg": 40001}):
        assert client.patch("/repartidores/me/vehiculo", json=cuerpo).status_code == 422, cuerpo
    _auth(str(uuid.uuid4()), "repartidor")
    assert client.patch("/repartidores/me/vehiculo", json={"tipo_vehiculo": "moto", "capacidad_maxima_kg": 30}).status_code == 404
    _auth(str(uuid.uuid4()), "comprador")
    assert client.patch("/repartidores/me/vehiculo", json={"tipo_vehiculo": "moto", "capacidad_maxima_kg": 30}).status_code == 403


def test_si_un_transportista_verificado_cambia_de_vehiculo_vuelve_a_revision():
    transportista = _repartidor(capacidad=5000, verificado=True, disponible="ocupado")
    _auth(str(transportista.usuario_id), "repartidor")
    resp = client.patch("/repartidores/me/vehiculo", json={"tipo_vehiculo": "camion", "capacidad_maxima_kg": 8000})
    assert resp.status_code == 200, resp.text
    assert resp.json()["verificacion_estado"] == "pendiente"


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


# ============ Buckets de MinIO: dos réplicas pueden crearlos a la vez ============

def _error_s3(codigo):
    from minio.error import S3Error
    return S3Error(None, codigo, "simulado", "/transporte-entregas", "id-de-prueba", "host-de-prueba")


class _MinioQueFalla:
    """No existe el bucket y crearlo da `error` (o nada): como si otra réplica se adelantara."""

    def __init__(self, error=None):
        self.error, self.creados = error, []

    def bucket_exists(self, nombre):
        return False

    def make_bucket(self, nombre):
        self.creados.append(nombre)
        if self.error:
            raise self.error

    def put_object(self, *args, **kwargs):
        pass


@pytest.mark.parametrize("codigo", ["BucketAlreadyOwnedByYou", "BucketAlreadyExists"])
def test_si_otra_replica_crea_el_bucket_a_la_vez_se_sigue_adelante(monkeypatch, codigo):
    import minio_client
    falso = _MinioQueFalla(_error_s3(codigo))
    monkeypatch.setattr(minio_client, "client", falso)
    minio_client._asegurar_bucket()
    assert minio_client.subir_documento_transportista(b"%PDF-1.4", "application/pdf").endswith(".pdf")
    assert falso.creados == ["transporte-entregas", "transporte-documentos"]


def test_un_error_real_al_crear_el_bucket_no_se_traga(monkeypatch):
    import minio_client
    from minio.error import S3Error
    monkeypatch.setattr(minio_client, "client", _MinioQueFalla(_error_s3("AccessDenied")))
    with pytest.raises(S3Error):
        minio_client._asegurar_bucket()


# ============ Saga de cancelación: el envío se cancela de forma atómica y nada lo revive ============
import threading as _hilos  # noqa: E402


def _cancelar_envio_del_pedido(pedido_id):
    _auth(str(uuid.uuid4()), rol="admin")
    return client.post(f"/envios/pedido/{pedido_id}/cancelar")


def test_un_envio_que_ya_salio_no_se_cancela():
    envio = _crear_envio_directo(_crear_repartidor_directo().id, estado="en_camino")
    resp = _cancelar_envio_del_pedido(envio.pedido_id)
    assert resp.status_code == 409 and "en camino" in resp.json()["detail"]
    assert _envio_recargado(envio.id).estado == "en_camino"


def test_un_envio_cancelado_no_revive_ni_con_el_repartidor_ni_con_el_camion(monkeypatch):
    usuario = str(uuid.uuid4())
    envio = _crear_envio_directo(_crear_repartidor_directo(usuario_id=usuario).id, estado="asignado")
    assert _cancelar_envio_del_pedido(envio.pedido_id).json()["estado"] == "cancelado"
    assert _cancelar_envio_del_pedido(envio.pedido_id).status_code == 200  # repetirlo no hace nada
    _auth(usuario)
    resp = client.patch(f"/envios/{envio.id}/estado", json={"estado": "en_camino"}, headers={"Authorization": "Bearer x"})
    assert resp.status_code == 409 and _envio_recargado(envio.id).estado == "cancelado"


def _usuario_por_cabecera(x_prueba_sub: str = Header(None), x_prueba_rol: str = Header(None)):
    """Para las pruebas con peticiones a la vez: el falso de verificar_token es uno solo para toda la app, así que cada
    petición dice quién es en una cabecera."""
    return {"sub": x_prueba_sub, "rol": x_prueba_rol}


def test_cancelar_y_salir_a_la_vez_solo_gana_uno():
    usuario = str(uuid.uuid4())
    envio = _crear_envio_directo(_crear_repartidor_directo(usuario_id=usuario).id, estado="asignado")
    _auth(usuario)  # deja puesto el falso de `security`
    main.app.dependency_overrides[verificar_token] = _usuario_por_cabecera
    resultados = {}

    def cancelar():
        resultados["cancelar"] = client.post(f"/envios/pedido/{envio.pedido_id}/cancelar",
                                             headers={"X-Prueba-Sub": str(uuid.uuid4()), "X-Prueba-Rol": "admin"}).status_code

    def salir():
        resultados["salir"] = client.patch(f"/envios/{envio.id}/estado", json={"estado": "en_camino"},
                                           headers={"X-Prueba-Sub": usuario, "X-Prueba-Rol": "repartidor"}).status_code

    try:
        hilos = [_hilos.Thread(target=cancelar), _hilos.Thread(target=salir)]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join(timeout=30)
    finally:
        _auth(usuario)
    final = _envio_recargado(envio.id).estado
    assert sorted(resultados.values()) == [200, 409], resultados
    assert final == ("cancelado" if resultados["cancelar"] == 200 else "en_camino")


# ---- El pedido se cancela antes de que exista su envío (el pago_confirmado que lo crea todavía está en la cola) ----
import rabbitmq_consumer  # noqa: E402
import logica_viajes  # noqa: E402


@pytest.fixture
def propuestos(monkeypatch):
    """A qué envíos se les buscó repartidor al crearlos."""
    llamadas = []
    monkeypatch.setattr(rabbitmq_consumer, "proponer_envio_a_repartidor", lambda envio_id, db: llamadas.append(envio_id))
    monkeypatch.setattr(rabbitmq_consumer, "_obtener_pedido", lambda pedido_id: None)
    return llamadas


def _envios_de(pedido_id):
    db = main.SessionLocal()
    try:
        return db.query(main.models.Envio).filter(main.models.Envio.pedido_id == pedido_id).all()
    finally:
        db.close()


def test_cancelar_un_pedido_sin_envio_impide_que_nazca_despues(propuestos):
    pedido_id = uuid.uuid4()
    resp = _cancelar_envio_del_pedido(pedido_id)
    assert resp.status_code == 200 and resp.json()["estado"] == "cancelado" and resp.json()["cancelable"] is True

    assert rabbitmq_consumer.crear_envio_si_falta(pedido_id) is None  # el pago_confirmado llega recién ahora
    [envio] = _envios_de(pedido_id)
    assert envio.estado == "cancelado" and str(envio.id) == resp.json()["envio_id"]
    assert propuestos == []
    assert _cancelar_envio_del_pedido(pedido_id).status_code == 200  # repetirlo no hace nada
    assert len(_envios_de(pedido_id)) == 1


def test_solo_revisar_un_pedido_sin_envio_no_deja_nada(propuestos):
    pedido_id = uuid.uuid4()
    _auth(str(uuid.uuid4()), rol="admin")
    resp = client.post(f"/envios/pedido/{pedido_id}/cancelar", params={"solo_revisar": "true"})
    assert resp.status_code == 200 and resp.json() == {"envio_id": None, "estado": None, "cancelable": True}
    assert _envios_de(pedido_id) == []
    rabbitmq_consumer.crear_envio_si_falta(pedido_id)
    assert len(propuestos) == 1


def test_cancelar_mientras_se_esta_creando_el_envio_no_deja_dos(propuestos, monkeypatch):
    # El consumidor ya miró que no había envío cuando el admin cancela: solo el índice único puede frenarlo.
    pedido_id = uuid.uuid4()

    def cancelar_justo_ahora(pid):
        assert _cancelar_envio_del_pedido(pid).status_code == 200

    monkeypatch.setattr(rabbitmq_consumer, "_obtener_pedido", cancelar_justo_ahora)
    assert rabbitmq_consumer.crear_envio_si_falta(pedido_id) is None
    assert [e.estado for e in _envios_de(pedido_id)] == ["cancelado"]
    assert propuestos == []


def test_cancelar_y_crear_el_envio_a_la_vez_siempre_queda_cancelado(monkeypatch):
    monkeypatch.setattr(rabbitmq_consumer, "_obtener_pedido", lambda pid: None)
    monkeypatch.setattr(logica_repartidores, "_obtener_pedido", lambda pid: None)
    _auth(str(uuid.uuid4()), rol="admin")
    for _ in range(8):
        pedido_id, salida, estados = uuid.uuid4(), _hilos.Barrier(2, timeout=10), []

        def crear():
            salida.wait()
            rabbitmq_consumer.crear_envio_si_falta(pedido_id)

        def cancelar():
            salida.wait()
            estados.append(client.post(f"/envios/pedido/{pedido_id}/cancelar").status_code)

        hilos = [_hilos.Thread(target=crear), _hilos.Thread(target=cancelar)]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join(timeout=30)
        assert estados == [200]
        assert [e.estado for e in _envios_de(pedido_id)] == ["cancelado"]


# ---- Nada revive un envío cancelado ----
def _esperar_a_que_alguien_espere_una_fila(segundos=10):
    """Hasta que otra transacción quede esperando una fila tomada (así se sabe que la petición ya llegó a la base)."""
    import time
    from sqlalchemy import text
    limite = time.monotonic() + segundos
    with main.engine.connect() as conexion:
        while time.monotonic() < limite:
            if conexion.execute(text("SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a USING (pid) "
                                     "WHERE NOT l.granted AND a.datname = current_database()")).scalar():
                return True
            conexion.rollback()
            time.sleep(0.05)
    return False


def test_rechazar_una_propuesta_que_se_esta_cancelando_no_la_revive(monkeypatch):
    monkeypatch.setattr(main, "proponer_envio_a_repartidor", MagicMock())
    monkeypatch.setattr(main, "intentar_resolver_envio_huerfano", MagicMock())
    usuario = str(uuid.uuid4())
    envio = _crear_envio_directo(_crear_repartidor_directo(usuario_id=usuario).id, estado="propuesto")
    _auth(usuario)
    cancelacion = main.SessionLocal()
    respuestas = []
    try:
        cancelacion.query(main.models.Envio).filter(main.models.Envio.id == envio.id).with_for_update().one().estado = "cancelado"
        cancelacion.flush()  # la cancelación tiene la fila y todavía no confirmó
        hilo = _hilos.Thread(target=lambda: respuestas.append(client.post(f"/envios/{envio.id}/rechazar").status_code))
        hilo.start()
        assert _esperar_a_que_alguien_espere_una_fila()
        cancelacion.commit()
        hilo.join(timeout=30)
    finally:
        cancelacion.close()
    assert _envio_recargado(envio.id).estado == "cancelado"
    assert respuestas == [409]


def test_una_propuesta_vencida_que_se_cancela_a_mitad_del_ciclo_no_revive(monkeypatch):
    _sin_otras_propuestas_vencidas()
    from datetime import datetime, timedelta
    envios = [_crear_envio_directo(_crear_repartidor_directo().id, estado="propuesto") for _ in range(2)]
    db = main.SessionLocal()
    try:
        db.query(main.models.Envio).filter(main.models.Envio.id.in_([e.id for e in envios])).update(
            {"fecha_propuesta": datetime.utcnow() - timedelta(hours=2)}, synchronize_session=False)
        db.commit()
        vistos = []

        def al_pasar_la_primera(envio_id, _db):
            vistos.append(envio_id)
            if len(vistos) == 1:  # mientras el ciclo trabaja con la primera, el admin cancela la otra
                otra = next(e for e in envios if e.id != envio_id)
                assert _cancelar_envio_del_pedido(otra.pedido_id).status_code == 200

        monkeypatch.setattr(logica_repartidores, "proponer_envio_a_repartidor", al_pasar_la_primera)
        monkeypatch.setattr(main, "intentar_resolver_envio_huerfano", MagicMock())
        assert logica_repartidores.pasar_propuestas_sin_respuesta(db) == 1
    finally:
        db.close()
    assert sorted(_envio_recargado(e.id).estado for e in envios) == ["cancelado", "pendiente_asignacion"]
    for envio in envios:
        _borrar_rechazos(envio.id)


def _pedido_en_camion(pedido_id):
    return {"id": str(pedido_id), "modalidad_envio": "camion", "destino_lejano_id": str(uuid.uuid4()), "sacos": 60,
            "destino_ciudad": "Lima"}


def test_un_envio_en_camion_que_se_cancela_al_crearse_no_sube_al_viaje(monkeypatch):
    pedido_id = uuid.uuid4()
    monkeypatch.setattr(rabbitmq_consumer, "_obtener_pedido", _pedido_en_camion)
    monkeypatch.setattr(logica_viajes, "_destino", lambda destino_id: None)
    generar = rabbitmq_consumer._generar_pin_entrega
    consumidor = main.SessionLocal()
    confirmar = consumidor.commit

    def confirmar_y_cancelar():  # el admin cancela justo después de que el envío queda creado
        confirmar()
        consumidor.commit = confirmar
        assert _cancelar_envio_del_pedido(pedido_id).status_code == 200

    consumidor.commit = confirmar_y_cancelar
    monkeypatch.setattr(rabbitmq_consumer, "SessionLocal", lambda: consumidor)
    monkeypatch.setattr(rabbitmq_consumer, "_generar_pin_entrega", generar)
    rabbitmq_consumer.crear_envio_si_falta(pedido_id, adelanto=True)
    [envio] = _envios_de(pedido_id)
    assert (envio.estado, envio.viaje_id) == ("cancelado", None)


def test_un_envio_en_camion_cancelado_mientras_se_le_busca_viaje_no_sube(monkeypatch):
    monkeypatch.setattr(logica_viajes, "_destino", lambda destino_id: None)
    envio = _crear_envio_directo(None, estado="esperando_camion")
    db = main.SessionLocal()
    try:
        # Los sueltos que hayan dejado otras pruebas no cuentan aquí.
        db.query(main.models.Envio).filter(main.models.Envio.modalidad_envio == "camion", main.models.Envio.viaje_id.is_(None),
                                           main.models.Envio.estado == "esperando_camion").update(
            {"estado": "cancelado"}, synchronize_session=False)
        db.query(main.models.Envio).filter(main.models.Envio.id == envio.id).update({"modalidad_envio": "camion"})
        db.commit()

        def pedir_y_cancelar(pedido_id):
            assert _cancelar_envio_del_pedido(pedido_id).status_code == 200
            return _pedido_en_camion(pedido_id)

        assert logica_viajes.asignar_envios_de_camion_sin_viaje(db, pedir_y_cancelar) == 0
    finally:
        db.close()
    final = _envio_recargado(envio.id)
    assert (final.estado, final.viaje_id) == ("cancelado", None)


def test_un_viaje_con_un_envio_cancelado_se_completa_y_libera_al_transportista():
    transportista = _crear_repartidor_directo()
    db = main.SessionLocal()
    try:
        viaje = main.models.Viaje(destino_lejano_id=uuid.uuid4(), capacidad_sacos=100, sacos_para_salir=80, estado="llegado",
                                  transportista_id=transportista.id)
        db.add(viaje)
        db.query(main.models.Repartidor).filter(main.models.Repartidor.id == transportista.id).update(
            {"estado_disponibilidad": "ocupado"})
        db.commit()
        for estado in ("entregado", "cancelado"):
            db.add(main.models.Envio(pedido_id=uuid.uuid4(), estado=estado, modalidad_envio="camion", viaje_id=viaje.id))
        db.commit()
        main._cerrar_viaje_si_termino(db, viaje.id)
        db.refresh(viaje)
        assert viaje.estado == "completado"
        assert db.query(main.models.Repartidor).filter(
            main.models.Repartidor.id == transportista.id).one().estado_disponibilidad == "disponible"
    finally:
        db.close()
