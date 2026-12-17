"""
Venta fuera de ChakraShop y retiros del almacén (decisiones del usuario del 2026-12-12).

- El borrador guarda lo cosechado (cantidad_cosechada) y el agricultor elige cuánto pone a la venta (PATCH stock): el
  resto le queda "fuera" para venderlo por su cuenta. Al publicar queda cantidad_publicada.
- POST /productos/{id}/ventas-fuera registra lo que vendió por su cuenta (con o sin precio), sin tocar el stock y sin
  pasar de lo que le queda fuera; se anula, no se borra.
- POST /productos/{id}/retiros saca stock del almacén en el acto (uno pendiente por producto); el admin lo entrega o
  cualquiera de los dos lo cancela (el admin con motivo) y la cantidad vuelve al stock. Lo entregado se suma a lo que
  el agricultor tiene fuera.
- GET /productos/{id}/fuera y GET /productos/mios dan el resumen; GET /productos/retiros es la lista del admin.

Mismo andamiaje que test_main.py: Postgres real (comun/database.py), verificar_token reemplazado y Productores simulado
con un httpx.Client falso.
"""
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import main
import migraciones
from comun.auth import verificar_token

client = TestClient(main.app)
AUTH = {"Authorization": "Bearer faketoken"}  # el valor no importa: verificar_token está reemplazado


@pytest.fixture(autouse=True)
def _limpio():
    main.breaker_productores.close()
    yield
    main.app.dependency_overrides.pop(verificar_token, None)
    main.breaker_productores.close()


def _como(rol, sub=None):
    sub = sub or str(uuid.uuid4())
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": sub, "rol": rol}
    return sub


class _Respuesta:
    def __init__(self, status_code, data):
        self.status_code = status_code
        self._data = data

    def json(self):
        return self._data


class _ClienteProductores:
    """Productores simulado: GET /productores/me devuelve siempre el mismo perfil."""

    def __init__(self, productor_id):
        self._productor_id = productor_id

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, *args, **kwargs):
        return _Respuesta(200, {"id": str(self._productor_id), "nombre": "Productor QA"})


def _soy_productor(monkeypatch, productor_id):
    _como("productor")
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _ClienteProductores(productor_id))


def _producto(**valores):
    db = main.SessionLocal()
    try:
        datos = dict(productor_id=uuid.uuid4(), productor_nombre="Productor QA", nombre="Papa amarilla QA",
                     categoria="tuberculo", precio=2.0, stock=600, unidad_medida="kg", estado="disponible",
                     cantidad_cosechada=1000, cantidad_publicada=600)
        datos.update(valores)
        producto = main.models.Producto(**datos)
        db.add(producto)
        db.commit()
        db.refresh(producto)
        db.expunge(producto)
        return producto
    finally:
        db.close()


def _fila(producto_id):
    db = main.SessionLocal()
    try:
        fila = db.query(main.models.Producto).filter(main.models.Producto.id == producto_id).first()
        db.expunge(fila)
        return fila
    finally:
        db.close()


def _resumen(producto_id):
    resp = client.get(f"/productos/{producto_id}/fuera", headers=AUTH)
    assert resp.status_code == 200, resp.text
    return resp.json()["resumen"]


def _vender_fuera(producto_id, cantidad, **extra):
    return client.post(f"/productos/{producto_id}/ventas-fuera", json={"cantidad": cantidad, **extra}, headers=AUTH)


def _retirar(producto_id, cantidad):
    return client.post(f"/productos/{producto_id}/retiros", json={"cantidad": cantidad}, headers=AUTH)


def _retiro(retiro_id):
    db = main.SessionLocal()
    try:
        fila = db.query(main.models.RetiroAlmacen).filter(main.models.RetiroAlmacen.id == retiro_id).first()
        db.expunge(fila)
        return fila
    finally:
        db.close()


# ---------------------------------------------------------------- lo cosechado y cuánto se pone a la venta

def _crear_desde_cosecha(**extra):
    cuerpo = {"productor_id": str(uuid.uuid4()), "productor_nombre": "QA", "nombre": "Papa amarilla", "stock": 100,
              "registro_produccion_id": str(uuid.uuid4()), "categoria": "tuberculo", **extra}
    return client.post("/productos/interno/crear-desde-cosecha", json=cuerpo,
                       headers={"X-Servicio-Secreto": main.PRODUCTORES_A_PRODUCTOS_SECRETO})


def test_el_borrador_guarda_lo_cosechado():
    con_cosechado = _crear_desde_cosecha(stock=100, cantidad_cosechada=100)
    assert con_cosechado.status_code == 200, con_cosechado.text
    assert _fila(con_cosechado.json()["id"]).cantidad_cosechada == 100

    # Sin el dato (un Productores de antes del cambio), lo cosechado es el stock.
    sin_cosechado = _crear_desde_cosecha(stock=80)
    assert sin_cosechado.status_code == 200, sin_cosechado.text
    assert _fila(sin_cosechado.json()["id"]).cantidad_cosechada == 80

    assert _crear_desde_cosecha(stock=100, cantidad_cosechada=90).status_code == 422


def test_el_borrador_pone_a_la_venta_solo_una_parte(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=1000, cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{borrador.id}", json={"stock": 600}, headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert _fila(borrador.id).stock == 600
    resumen = _resumen(borrador.id)
    assert resumen["quedo_fuera"] == 400 and resumen["disponible"] == 400 and resumen["vendido"] == 0


def test_el_borrador_no_pone_mas_de_lo_cosechado_ni_menos_de_uno(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=1000, cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)

    de_mas = client.patch(f"/productos/{borrador.id}", json={"stock": 1001}, headers=AUTH)
    assert de_mas.status_code == 422
    assert "Como mucho puedes poner 1000 kg" in de_mas.json()["detail"]
    assert client.patch(f"/productos/{borrador.id}", json={"stock": 0}, headers=AUTH).status_code == 422
    assert _fila(borrador.id).stock == 1000


def test_el_borrador_descuenta_lo_ya_vendido_fuera(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=600, cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)
    assert _vender_fuera(borrador.id, 300).status_code == 200

    de_mas = client.patch(f"/productos/{borrador.id}", json={"stock": 800}, headers=AUTH)
    assert de_mas.status_code == 422
    assert "Como mucho puedes poner 700 kg" in de_mas.json()["detail"]
    assert client.patch(f"/productos/{borrador.id}", json={"stock": 700}, headers=AUTH).status_code == 200


def test_el_stock_de_un_producto_publicado_no_se_cambia(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)

    assert client.patch(f"/productos/{producto.id}", json={"stock": 10}, headers=AUTH).status_code == 400
    assert _fila(producto.id).stock == 600


def test_publicar_guarda_lo_que_se_puso_a_la_venta(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=600, cantidad_publicada=None)
    db = main.SessionLocal()
    db.add(main.models.ProductoImagen(producto_id=borrador.id, url="https://ejemplo.test/papa.jpg"))
    db.commit()
    db.close()
    _soy_productor(monkeypatch, productor_id)

    resp = client.patch(f"/productos/{borrador.id}/publicar", headers=AUTH)

    assert resp.status_code == 200, resp.text
    fila = _fila(borrador.id)
    assert fila.estado == "en_transito" and fila.cantidad_publicada == 600
    assert _resumen(borrador.id)["quedo_fuera"] == 400


# ---------------------------------------------------------------- ventas fuera

def test_venta_fuera_con_y_sin_precio_no_toca_el_stock(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)

    con_precio = _vender_fuera(producto.id, 100, precio_unitario=1.5)
    sin_precio = _vender_fuera(producto.id, 50)

    assert con_precio.status_code == 200, con_precio.text
    assert sin_precio.status_code == 200, sin_precio.text
    assert con_precio.json()["venta"]["precio_unitario"] == 1.5
    assert sin_precio.json()["venta"]["precio_unitario"] is None
    resumen = sin_precio.json()["resumen"]
    assert resumen["vendido"] == 150 and resumen["disponible"] == 250
    assert resumen["ingreso"] == 150.0 and resumen["cantidad_con_precio"] == 100 and resumen["precio_promedio"] == 1.5
    assert resumen["ventas"] == 2
    assert _fila(producto.id).stock == 600  # lo vendido fuera nunca estuvo a la venta aquí


def test_no_se_vende_fuera_mas_de_lo_que_queda(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)

    resp = _vender_fuera(producto.id, 401)
    assert resp.status_code == 422
    assert "Solo te quedan 400 kg" in resp.json()["detail"]

    # Un producto publicado antes del cambio salió con toda su cosecha: no le queda nada fuera.
    de_antes = _producto(productor_id=productor_id, cantidad_cosechada=None, cantidad_publicada=None)
    resp = _vender_fuera(de_antes.id, 1)
    assert resp.status_code == 422
    assert "retíralo primero del almacén" in resp.json()["detail"]


def test_anular_una_venta_fuera_devuelve_lo_vendido(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    venta_id = _vender_fuera(producto.id, 100, precio_unitario=2).json()["venta"]["id"]

    resp = client.post(f"/productos/ventas-fuera/{venta_id}/anular", headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json()["venta"]["anulada"] is True
    assert resp.json()["resumen"]["disponible"] == 400 and resp.json()["resumen"]["ingreso"] == 0
    assert client.post(f"/productos/ventas-fuera/{venta_id}/anular", headers=AUTH).status_code == 409
    # La anulada sigue en el historial, marcada.
    ventas = client.get(f"/productos/{producto.id}/fuera", headers=AUTH).json()["ventas"]
    assert [v["anulada"] for v in ventas if v["id"] == venta_id] == [True]

    _soy_productor(monkeypatch, uuid.uuid4())  # otro agricultor
    assert client.post(f"/productos/ventas-fuera/{venta_id}/anular", headers=AUTH).status_code == 403


def test_venta_fuera_valida_cantidad_precio_y_fecha(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    hoy = (datetime.utcnow() + main.HORAS_PERU).date()

    assert _vender_fuera(producto.id, 0).status_code == 422
    assert _vender_fuera(producto.id, -5).status_code == 422
    assert _vender_fuera(producto.id, 10, precio_unitario=0).status_code == 422
    assert _vender_fuera(producto.id, 10, precio_unitario=-1).status_code == 422
    assert _vender_fuera(producto.id, 10, fecha_venta=str(hoy + timedelta(days=3))).status_code == 422
    assert _vender_fuera(producto.id, 10, fecha_venta=str(hoy - timedelta(days=400))).status_code == 422

    ayer = _vender_fuera(producto.id, 10, fecha_venta=str(hoy - timedelta(days=1)))
    assert ayer.status_code == 200, ayer.text
    assert ayer.json()["venta"]["fecha_venta"].startswith(str(hoy - timedelta(days=1)))
    sin_fecha = _vender_fuera(producto.id, 10)
    assert sin_fecha.json()["venta"]["fecha_venta"].startswith(str(hoy))


def test_no_se_registra_una_venta_fuera_de_un_producto_ajeno(monkeypatch):
    producto = _producto()
    _soy_productor(monkeypatch, uuid.uuid4())

    assert _vender_fuera(producto.id, 10).status_code == 403
    assert client.get(f"/productos/{producto.id}/fuera", headers=AUTH).status_code == 403
    assert client.get(f"/productos/{uuid.uuid4()}/fuera", headers=AUTH).status_code == 404


# ---------------------------------------------------------------- retiros del almacén

def test_el_retiro_aparta_el_stock_y_el_admin_lo_entrega(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)

    resp = _retirar(producto.id, 100)

    assert resp.status_code == 200, resp.text
    retiro = resp.json()
    assert retiro["estado"] == "pendiente" and retiro["cantidad"] == 100
    assert _fila(producto.id).stock == 500  # apartado en el acto: nadie más puede comprarlo
    assert _resumen(producto.id)["retiro_pendiente"]["cantidad"] == 100

    admin = _como("admin")
    pendientes = client.get("/productos/retiros", headers=AUTH)
    assert pendientes.status_code == 200, pendientes.text
    assert retiro["id"] in [r["id"] for r in pendientes.json()]
    entregado = client.post(f"/productos/retiros/{retiro['id']}/entregar", json={"nota": "Lo recogió su hijo"}, headers=AUTH)
    assert entregado.status_code == 200, entregado.text
    fila = _retiro(retiro["id"])
    assert fila.estado == "entregado" and fila.resuelto_por == admin and fila.nota == "Lo recogió su hijo"
    assert _fila(producto.id).stock == 500

    _soy_productor(monkeypatch, productor_id)
    resumen = _resumen(producto.id)
    # Lo retirado se suma a lo que tiene fuera: ahora puede registrar su venta.
    assert resumen["retirado"] == 100 and resumen["disponible"] == 500 and resumen["retiro_pendiente"] is None
    assert _vender_fuera(producto.id, 500).status_code == 200


def test_un_solo_retiro_pendiente_por_producto(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    assert _retirar(producto.id, 10).status_code == 200

    otro = _retirar(producto.id, 10)

    assert otro.status_code == 409
    assert _fila(producto.id).stock == 590


def test_no_se_retira_mas_de_lo_que_hay_ni_lo_que_no_llego_al_almacen(monkeypatch):
    productor_id = uuid.uuid4()
    _soy_productor(monkeypatch, productor_id)

    disponible = _producto(productor_id=productor_id)
    de_mas = _retirar(disponible.id, 601)
    assert de_mas.status_code == 422
    assert "hay 600 kg a la venta" in de_mas.json()["detail"]
    agotado = _producto(productor_id=productor_id, stock=0)
    assert "No queda nada" in _retirar(agotado.id, 1).json()["detail"]

    en_camino = _producto(productor_id=productor_id, estado="en_transito")
    borrador = _producto(productor_id=productor_id, estado="borrador", cantidad_publicada=None)
    assert _retirar(en_camino.id, 1).status_code == 409
    assert _retirar(borrador.id, 1).status_code == 409
    assert _retirar(disponible.id, 0).status_code == 422


def test_el_agricultor_cancela_su_retiro_y_vuelve_el_stock(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    retiro_id = _retirar(producto.id, 100).json()["id"]

    resp = client.post(f"/productos/retiros/{retiro_id}/cancelar", headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json()["estado"] == "cancelado" and resp.json()["resuelto_por_rol"] == "productor"
    assert _fila(producto.id).stock == 600
    assert client.post(f"/productos/retiros/{retiro_id}/cancelar", headers=AUTH).status_code == 409
    _como("admin")
    assert client.post(f"/productos/retiros/{retiro_id}/entregar", headers=AUTH).status_code == 409
    # Cancelado, ya se puede pedir otro.
    _soy_productor(monkeypatch, productor_id)
    assert _retirar(producto.id, 50).status_code == 200


def test_el_admin_cancela_un_retiro_solo_con_motivo(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    retiro_id = _retirar(producto.id, 100).json()["id"]
    _como("admin")

    assert client.post(f"/productos/retiros/{retiro_id}/cancelar", headers=AUTH).status_code == 422
    resp = client.post(f"/productos/retiros/{retiro_id}/cancelar", json={"nota": "No vino a recogerlo en 3 días"},
                       headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert resp.json()["nota"] == "No vino a recogerlo en 3 días" and resp.json()["resuelto_por_rol"] == "admin"
    assert _fila(producto.id).stock == 600


def test_permisos_de_los_retiros(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    retiro_id = _retirar(producto.id, 10).json()["id"]

    assert client.post(f"/productos/retiros/{retiro_id}/entregar", headers=AUTH).status_code == 403
    assert client.get("/productos/retiros", headers=AUTH).status_code == 403
    _soy_productor(monkeypatch, uuid.uuid4())
    assert client.post(f"/productos/retiros/{retiro_id}/cancelar", headers=AUTH).status_code == 403
    assert _retirar(producto.id, 1).status_code == 403
    _como("comprador")
    assert client.post(f"/productos/retiros/{retiro_id}/cancelar", headers=AUTH).status_code == 403
    _como("admin")
    assert client.get("/productos/retiros?estado=raro", headers=AUTH).status_code == 422
    assert client.post(f"/productos/retiros/{uuid.uuid4()}/entregar", headers=AUTH).status_code == 404
    assert _retiro(retiro_id).estado == "pendiente"


# ---------------------------------------------------------------- resúmenes, cadena y migración

def test_mis_productos_trae_lo_que_queda_fuera(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    _vender_fuera(producto.id, 100, precio_unitario=1.8)

    resp = client.get("/productos/mios", headers=AUTH)

    assert resp.status_code == 200, resp.text
    mio = next(p for p in resp.json() if p["id"] == str(producto.id))
    assert mio["cantidad_cosechada"] == 1000 and mio["cantidad_publicada"] == 600
    assert mio["fuera"]["disponible"] == 300 and mio["fuera"]["ingreso"] == 180.0


def test_la_cadena_dice_que_parte_de_la_cosecha_se_vende_fuera(monkeypatch):
    producto = _producto(estado="en_transito")
    llamadas = []

    def falso_post(url, **kwargs):
        llamadas.append(kwargs["json"]["datos"])
        return _Respuesta(200, {"creado": True, "indice": 2})

    monkeypatch.setattr(main.httpx, "post", falso_post)
    _como("admin")

    resp = client.patch(f"/productos/{producto.id}/confirmar-llegada-almacen", json={"cantidad_recibida": 600},
                        headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert "De su cosecha de 1000 kg, el productor puso 600 a la venta en ChakraShop" in llamadas[0]


def test_la_migracion_copia_lo_cosechado_solo_en_los_borradores_de_antes():
    borrador = _producto(estado="borrador", stock=80, cantidad_cosechada=None, cantidad_publicada=None,
                         registro_produccion_id=uuid.uuid4())
    publicado = _producto(stock=50, cantidad_cosechada=None, cantidad_publicada=None, registro_produccion_id=uuid.uuid4())

    migraciones.completar_cantidad_cosechada(main.engine)
    migraciones.completar_cantidad_cosechada(main.engine)  # idempotente

    assert _fila(borrador.id).cantidad_cosechada == 80
    assert _fila(publicado.id).cantidad_cosechada is None  # salió con toda su cosecha: no le queda nada fuera
