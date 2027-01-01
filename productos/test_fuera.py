"""
«Por mi cuenta» (lo que vende fuera de ChakraShop) y retiros del almacén (decisiones del usuario del 2026-12-12).

- El borrador guarda lo cosechado (cantidad_cosechada) y el agricultor elige cuánto pone a la venta (PATCH stock): el
  resto le queda "fuera" para venderlo por su cuenta. Al publicar queda cantidad_publicada.
- POST /productos/{id}/ventas-fuera registra lo que vendió por su cuenta (con o sin precio), sin tocar el stock y sin
  pasar de lo que le queda por vender; se anula, no se borra. Un borrador que así queda vendido entero, sin nada en
  ChakraShop, se cierra sin publicarse (2026-12-21), y anular una de sus ventas lo vuelve a abrir.
- POST /productos/{id}/retiros saca stock del almacén en el acto (uno pendiente por producto); el admin lo entrega o
  cualquiera de los dos lo cancela (el admin con motivo) y la cantidad vuelve al stock. Lo entregado se suma a lo que
  el agricultor tiene fuera.
- GET /productos/{id}/fuera y GET /productos/mios dan el resumen; GET /productos/retiros es la lista del admin.

Mismo andamiaje que test_main.py: Postgres real (comun/database.py), verificar_token reemplazado y Productores simulado
con un httpx.Client falso.
"""
import json
import threading
import time
import uuid
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import main
import migraciones
import retiros
from comun.auth import verificar_token
from comun.bandeja_salida import EventoSaliente
from comun.conftest import token_de_prueba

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


def test_el_borrador_no_pone_mas_de_lo_cosechado_ni_una_cantidad_negativa(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=1000, cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)

    de_mas = client.patch(f"/productos/{borrador.id}", json={"stock": 1001}, headers=AUTH)
    assert de_mas.status_code == 422
    assert de_mas.json()["detail"] == "Como mucho puedes mandar 1000 kg al almacén: es lo que cosechaste."
    assert client.patch(f"/productos/{borrador.id}", json={"stock": -1}, headers=AUTH).status_code == 422
    assert _fila(borrador.id).stock == 1000
    # 0 sí (2026-12-21): todo lo tiene él. Publicar decide si puede salir así (test_lo_tengo_yo.py).
    assert client.patch(f"/productos/{borrador.id}", json={"stock": 0}, headers=AUTH).status_code == 200
    assert _fila(borrador.id).stock == 0


def test_el_borrador_descuenta_lo_ya_vendido_fuera(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=600, cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)
    assert _vender_fuera(borrador.id, 300).status_code == 200

    de_mas = client.patch(f"/productos/{borrador.id}", json={"stock": 800}, headers=AUTH)
    assert de_mas.status_code == 422
    assert de_mas.json()["detail"] == ("Como mucho puedes mandar 700 kg al almacén: cosechaste 1000 y ya anotaste 300 "
                                       "vendidos por tu cuenta.")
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
    assert resp.json()["detail"] == ("No te queda nada por vender de esta cosecha. Si quieres vender por tu cuenta lo que está "
                                     "en el almacén, retíralo primero.")

    # De lo que viaja al almacén se baja el envío si todavía lo tiene él; de lo agotado no hay nada más que decir.
    viajando = _producto(productor_id=productor_id, estado="en_transito", stock=1000, cantidad_publicada=1000)
    main.crear_envios_de_los_que_viajan(main.engine)
    assert _vender_fuera(viajando.id, 1).json()["detail"] == (
        "No te queda nada por vender de esta cosecha. Mandaste 1000 kg al almacén y todavía no llegan: si vendiste de ahí, "
        "baja primero esa cantidad; si ya los recogieron, los puedes retirar cuando lleguen.")
    agotado = _producto(productor_id=productor_id, stock=0, cantidad_publicada=1000)
    assert _vender_fuera(agotado.id, 1).json()["detail"] == "No te queda nada por vender de esta cosecha."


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


# ---------------------------------------------------------------- el borrador vendido entero por su cuenta se cierra

def _borrador(productor_id, stock=0, cosechado=100):
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=stock, cantidad_cosechada=cosechado,
                         cantidad_publicada=None)
    db = main.SessionLocal()
    try:
        db.add(main.models.ProductoImagen(producto_id=borrador.id, url="https://ejemplo.test/papa.jpg"))
        db.commit()
    finally:
        db.close()
    return borrador


def test_el_borrador_vendido_entero_por_su_cuenta_se_cierra_sin_publicarse(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _borrador(productor_id)
    _soy_productor(monkeypatch, productor_id)

    parte = _vender_fuera(borrador.id, 60, precio_unitario=2)
    assert parte.json()["estado"] == "borrador"  # todavía le quedan 40
    todo = _vender_fuera(borrador.id, 40, precio_unitario=1.5)

    assert todo.status_code == 200, todo.text
    assert todo.json()["estado"] == "cerrado"
    fila = _fila(borrador.id)
    assert (fila.estado, fila.fecha_publicacion, fila.cantidad_publicada, fila.stock) == ("cerrado", None, None, 0)
    # Sus cuentas lo siguen viendo, con lo que ganó por su cuenta.
    mio = next(p for p in client.get("/productos/mios", headers=AUTH).json() if p["id"] == str(borrador.id))
    assert mio["estado"] == "cerrado"
    assert (mio["fuera"]["vendido"], mio["fuera"]["ingreso"], mio["fuera"]["disponible"]) == (100, 180.0, 0)
    # Nunca se publicó: ni en el catálogo ni en su página, aunque alguien tenga el enlace; su agricultor sí lo ve (el
    # detalle lee la sesión por su cuenta: aquí hace falta un token firmado de verdad).
    token = token_de_prueba(sub=str(uuid.uuid4()), rol="productor", exp=int(time.time()) + 600)
    dueno = client.get(f"/productos/{borrador.id}", headers={"Authorization": f"Bearer {token}"})
    assert dueno.status_code == 200, dueno.text
    assert dueno.json()["estado"] == "cerrado"
    main.app.dependency_overrides.pop(verificar_token, None)
    assert str(borrador.id) not in {p["id"] for p in client.get("/productos").json()}
    assert client.get(f"/productos/{borrador.id}").status_code == 404
    assert client.get(f"/productos/{borrador.id}/unidades").json() == []


def test_un_cerrado_no_se_edita_ni_se_publica_ni_se_manda_al_almacen(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _borrador(productor_id)
    _soy_productor(monkeypatch, productor_id)
    assert _vender_fuera(borrador.id, 100).json()["estado"] == "cerrado"  # sin precio también: ya no lo tiene

    for respuesta in (client.patch(f"/productos/{borrador.id}", json={"precio": 5}, headers=AUTH),
                      client.patch(f"/productos/{borrador.id}/publicar", headers=AUTH)):
        assert respuesta.status_code == 409
        assert "Ya vendiste toda esta cosecha por tu cuenta" in respuesta.json()["detail"]
    assert client.post(f"/productos/{borrador.id}/envios-almacen", json={"cantidad": 1}, headers=AUTH).status_code == 422
    assert _vender_fuera(borrador.id, 1).status_code == 422
    assert _retirar(borrador.id, 1).status_code == 409
    assert _fila(borrador.id).estado == "cerrado"


def test_no_se_cierra_un_borrador_con_algo_en_chakrashop(monkeypatch):
    productor_id = uuid.uuid4()
    con_almacen, con_oferta = _borrador(productor_id, stock=10), _borrador(productor_id)
    db = main.SessionLocal()
    db.add(main.models.OfertaDirecta(producto_id=con_oferta.id, productor_id=productor_id, stock=10, asignada=10))
    db.commit()
    db.close()
    _soy_productor(monkeypatch, productor_id)

    for borrador in (con_almacen, con_oferta):
        venta = _vender_fuera(borrador.id, 90)
        assert venta.status_code == 200, venta.text
        assert (venta.json()["estado"], venta.json()["resumen"]["disponible"]) == ("borrador", 0)
        assert _fila(borrador.id).estado == "borrador"
    # Un producto publicado nunca se cierra así: se queda en el catálogo con lo que tenga en el almacén.
    publicado = _producto(productor_id=productor_id)
    assert _vender_fuera(publicado.id, 400).json()["estado"] == "disponible"


def test_anular_una_venta_de_un_cerrado_lo_vuelve_a_abrir(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _borrador(productor_id)
    _soy_productor(monkeypatch, productor_id)
    _vender_fuera(borrador.id, 70)
    venta_id = _vender_fuera(borrador.id, 30).json()["venta"]["id"]
    assert _fila(borrador.id).estado == "cerrado"

    resp = client.post(f"/productos/ventas-fuera/{venta_id}/anular", headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert (resp.json()["estado"], resp.json()["resumen"]["disponible"]) == ("borrador", 30)
    # Otra vez pendiente: puede repartir esos 30 y publicar, o volver a cerrarlo.
    assert client.patch(f"/productos/{borrador.id}", json={"stock": 30}, headers=AUTH).status_code == 200
    assert client.patch(f"/productos/{borrador.id}", json={"stock": 0}, headers=AUTH).status_code == 200
    assert _vender_fuera(borrador.id, 30).json()["estado"] == "cerrado"


def test_vender_y_anular_a_la_vez_no_se_traban_y_el_estado_cuadra(monkeypatch):
    """Las dos toman primero el producto y después la venta: ninguna espera a la otra con las filas cruzadas, y el
    borrador queda cerrado solo si de verdad no le queda nada."""
    productor_id = uuid.uuid4()
    _soy_productor(monkeypatch, productor_id)
    credenciales = main.HTTPAuthorizationCredentials(scheme="Bearer", credentials="faketoken")
    for _ in range(5):
        borrador = _borrador(productor_id)
        primera = _vender_fuera(borrador.id, 60).json()["venta"]["id"]
        salida, resultados = threading.Barrier(2), {}

        def correr(nombre, accion):
            db = main.SessionLocal()
            try:
                salida.wait()
                accion(db)
                resultados[nombre] = 200
            except main.HTTPException as error:
                resultados[nombre] = error.status_code
            except Exception as error:  # noqa: BLE001 - un bloqueo mutuo se vería aquí
                resultados[nombre] = repr(error)
            finally:
                db.close()

        hilos = [
            threading.Thread(target=correr, args=("anular", lambda db: main.anular_venta_fuera(
                uuid.UUID(primera), db=db, usuario={}, credenciales=credenciales))),
            threading.Thread(target=correr, args=("vender", lambda db: main.registrar_venta_fuera(
                borrador.id, main.VentaFueraCrear(cantidad=40), db=db, usuario={}, credenciales=credenciales))),
        ]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join()

        assert resultados == {"anular": 200, "vender": 200}
        assert (_fila(borrador.id).estado, _resumen(borrador.id)["disponible"]) == ("borrador", 60)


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
    monkeypatch.setattr(main, "_lo_que_manda_ahora", lambda token, envio_id: None)  # su envío no tiene recojo
    _como("admin")

    resp = client.patch(f"/productos/{producto.id}/confirmar-llegada-almacen", headers=AUTH,
                        json={"cantidad_recibida": 600, "cantidad_declarada": 600})

    assert resp.status_code == 200, resp.text
    assert "De su cosecha de 1000 kg, el productor mandó 600 al almacén: el resto lo tiene él." in llamadas[0]


def test_la_migracion_copia_lo_cosechado_solo_en_los_borradores_de_antes():
    borrador = _producto(estado="borrador", stock=80, cantidad_cosechada=None, cantidad_publicada=None,
                         registro_produccion_id=uuid.uuid4())
    publicado = _producto(stock=50, cantidad_cosechada=None, cantidad_publicada=None, registro_produccion_id=uuid.uuid4())

    migraciones.completar_cantidad_cosechada(main.engine)
    migraciones.completar_cantidad_cosechada(main.engine)  # idempotente

    assert _fila(borrador.id).cantidad_cosechada == 80
    assert _fila(publicado.id).cantidad_cosechada is None  # salió con toda su cosecha: no le queda nada fuera


# ---------------------------------------------------------------- etapa 2: día de recojo, avisos, cadena y vencimiento

@pytest.fixture
def cadena(monkeypatch):
    """Certificación simulada: guarda lo que se le pidió sellar. responde=False la simula caída."""
    estado = {"responde": True, "sellos": []}

    def llamar(producto_id, referencia, texto):
        if not estado["responde"]:
            return False
        estado["sellos"].append({"producto_id": str(producto_id), "referencia": referencia, "texto": texto})
        return True

    monkeypatch.setattr(retiros, "_llamar_a_certificacion", llamar)
    return estado


def _eventos(tipo, retiro_id):
    """Los avisos que dejó en la bandeja de salida un retiro, del tipo pedido."""
    db = main.SessionLocal()
    try:
        filas = db.query(EventoSaliente).filter(EventoSaliente.tipo == tipo,
                                                EventoSaliente.cuerpo.contains(str(retiro_id))).all()
        return [json.loads(f.cuerpo) for f in filas]
    finally:
        db.close()


def _pedir(producto_id, cantidad, fecha_recojo=None):
    cuerpo = {"cantidad": cantidad}
    if fecha_recojo is not None:
        cuerpo["fecha_recojo"] = fecha_recojo.isoformat()
    return client.post(f"/productos/{producto_id}/retiros", json=cuerpo, headers=AUTH)


def _hoy():
    return retiros.hoy_en_peru()


def _manana_en_utc():
    """Un momento de mañana en Perú: para el hilo, el día de hoy ya terminó."""
    return datetime.utcnow() + timedelta(days=1)


def _correr(paso, ahora=None):
    db = main.SessionLocal()
    try:
        return paso(db, ahora) if ahora is not None else paso(db)
    finally:
        db.close()


def _cambiar_retiro(retiro_id, **valores):
    db = main.SessionLocal()
    try:
        db.query(main.models.RetiroAlmacen).filter(main.models.RetiroAlmacen.id == retiro_id).update(valores)
        db.commit()
    finally:
        db.close()


def test_el_retiro_guarda_su_dia_de_recojo_hoy_o_hasta_7_dias(monkeypatch):
    productor_id = uuid.uuid4()
    _soy_productor(monkeypatch, productor_id)
    hoy = _hoy()

    hoy_mismo = _pedir(_producto(productor_id=productor_id).id, 10, hoy)
    al_septimo = _pedir(_producto(productor_id=productor_id).id, 10, hoy + timedelta(days=7))
    sin_dia = _pedir(_producto(productor_id=productor_id).id, 10)
    otro = _producto(productor_id=productor_id)
    al_octavo = _pedir(otro.id, 10, hoy + timedelta(days=8))
    ayer = _pedir(otro.id, 10, hoy - timedelta(days=1))

    assert hoy_mismo.status_code == 200 and hoy_mismo.json()["fecha_recojo"] == hoy.isoformat()
    assert al_septimo.status_code == 200
    # Sin día (una pantalla de antes): el último, como los pendientes de antes.
    assert sin_dia.json()["fecha_recojo"] == (hoy + timedelta(days=7)).isoformat()
    assert al_octavo.status_code == 422 and "próximos 7 días" in al_octavo.json()["detail"]
    assert ayer.status_code == 422
    assert _fila(otro.id).stock == 600  # los rechazados no apartan nada
    assert _resumen(hoy_mismo.json()["producto_id"])["retiro_pendiente"]["fecha_recojo"] == hoy.isoformat()

    # El admin ve el día, y los pendientes salen por el día de recojo (el que vence antes, primero).
    _como("admin")
    pendientes = [r for r in client.get("/productos/retiros", headers=AUTH).json()
                  if r["id"] in (hoy_mismo.json()["id"], al_septimo.json()["id"])]
    assert [r["id"] for r in pendientes] == [hoy_mismo.json()["id"], al_septimo.json()["id"]]
    assert pendientes[0]["fecha_recojo"] == hoy.isoformat()


def test_pedir_un_retiro_avisa_a_los_admins(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id, nombre="Oca QA")
    _soy_productor(monkeypatch, productor_id)

    retiro = _pedir(producto.id, 40, _hoy() + timedelta(days=2)).json()

    [aviso] = _eventos("retiro_solicitado", retiro["id"])
    assert aviso["producto_nombre"] == "Oca QA" and aviso["cantidad"] == 40 and aviso["unidad"] == "kg"
    assert aviso["productor_nombre"] == "Productor QA"
    assert aviso["fecha_recojo"] == (_hoy() + timedelta(days=2)).isoformat()
    assert "usuario_id" not in aviso  # es para todos los admins (aviso por rol), no para una cuenta


def test_el_admin_cancela_y_el_agricultor_recibe_el_motivo(monkeypatch):
    productor_id = uuid.uuid4()
    _soy_productor(monkeypatch, productor_id)
    del_admin = _pedir(_producto(productor_id=productor_id).id, 10).json()
    propio = _pedir(_producto(productor_id=productor_id).id, 10).json()
    agricultor = _retiro(del_admin["id"]).solicitado_por
    assert agricultor  # se guarda quién lo pidió: a esa cuenta le llegan los avisos

    assert client.post(f"/productos/retiros/{propio['id']}/cancelar", headers=AUTH).status_code == 200
    _como("admin")
    assert client.post(f"/productos/retiros/{del_admin['id']}/cancelar", json={"nota": "El almacén cerró por feriado"},
                       headers=AUTH).status_code == 200

    [aviso] = _eventos("retiro_cancelado", del_admin["id"])
    assert aviso["usuario_id"] == agricultor and aviso["motivo"] == "El almacén cerró por feriado"
    assert _eventos("retiro_cancelado", propio["id"]) == []  # lo canceló él mismo: no hace falta avisarle


def test_entregar_avisa_al_agricultor_y_sella_el_retiro_en_la_cadena(monkeypatch, cadena):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id, nombre="Papa amarilla QA", productor_nombre="Rosa Quispe")
    _soy_productor(monkeypatch, productor_id)
    retiro = _pedir(producto.id, 50).json()
    _como("admin")

    resp = client.post(f"/productos/retiros/{retiro['id']}/entregar", json={"nota": "Lo recogió su hijo"}, headers=AUTH)

    assert resp.status_code == 200, resp.text
    [sello] = cadena["sellos"]
    assert sello["referencia"] == retiro["id"] and sello["producto_id"] == str(producto.id)
    assert sello["texto"] == (f"50 kg de Papa amarilla QA volvieron al agricultor Rosa Quispe desde el almacén el "
                              f"{_hoy():%d/%m/%Y}.")
    assert _retiro(retiro["id"]).sellado_en is not None
    [aviso] = _eventos("retiro_entregado", retiro["id"])
    assert aviso["usuario_id"] == _retiro(retiro["id"]).solicitado_por and aviso["nota"] == "Lo recogió su hijo"
    # Ya sellado: el hilo no lo vuelve a sellar (puede sellar otros que dejaron otras pruebas, este no).
    _correr(retiros.sellar_entregados)
    assert [s["referencia"] for s in cadena["sellos"]].count(retiro["id"]) == 1


def test_si_certificacion_no_responde_la_entrega_vale_y_el_hilo_lo_sella_despues(monkeypatch, cadena):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    retiro = _pedir(producto.id, 20).json()
    _como("admin")
    cadena["responde"] = False

    resp = client.post(f"/productos/retiros/{retiro['id']}/entregar", headers=AUTH)

    assert resp.status_code == 200 and resp.json()["estado"] == "entregado"
    assert _retiro(retiro["id"]).sellado_en is None
    cadena["responde"] = True
    _correr(retiros.sellar_entregados)
    assert [s["referencia"] for s in cadena["sellos"]].count(retiro["id"]) == 1
    assert _retiro(retiro["id"]).sellado_en is not None


def test_un_retiro_pendiente_cancelado_o_vencido_nunca_se_sella(monkeypatch, cadena):
    productor_id = uuid.uuid4()
    _soy_productor(monkeypatch, productor_id)
    pendiente = _pedir(_producto(productor_id=productor_id).id, 10).json()
    cancelado = _pedir(_producto(productor_id=productor_id).id, 10).json()
    vencido = _pedir(_producto(productor_id=productor_id).id, 10, _hoy()).json()
    client.post(f"/productos/retiros/{cancelado['id']}/cancelar", headers=AUTH)
    _correr(retiros.vencer_retiros, _manana_en_utc())
    assert _retiro(vencido["id"]).estado == "vencido"

    _correr(retiros.sellar_entregados)

    sellados = {s["referencia"] for s in cadena["sellos"]}
    assert not sellados & {pendiente["id"], cancelado["id"], vencido["id"]}


def test_el_retiro_vence_al_terminar_su_dia_y_la_cantidad_vuelve_a_la_venta(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    retiro = _pedir(producto.id, 100, _hoy()).json()
    assert _fila(producto.id).stock == 500

    # Mientras dure su día, sigue pendiente.
    _correr(retiros.vencer_retiros)
    assert _retiro(retiro["id"]).estado == "pendiente"

    _correr(retiros.vencer_retiros, _manana_en_utc())

    fila = _retiro(retiro["id"])
    assert (fila.estado, fila.resuelto_por_rol) == ("vencido", "sistema")
    assert _fila(producto.id).stock == 600
    [aviso] = _eventos("retiro_vencido", retiro["id"])
    assert aviso["usuario_id"] == fila.solicitado_por and aviso["cantidad"] == 100
    # Una segunda pasada no lo vence otra vez ni devuelve el stock dos veces.
    _correr(retiros.vencer_retiros, _manana_en_utc())
    assert _fila(producto.id).stock == 600 and len(_eventos("retiro_vencido", retiro["id"])) == 1
    # Vencido: ni el admin lo entrega ni el agricultor lo cancela, y ya puede pedir otro.
    _como("admin")
    assert client.post(f"/productos/retiros/{retiro['id']}/entregar", headers=AUTH).status_code == 409
    _soy_productor(monkeypatch, productor_id)
    assert client.post(f"/productos/retiros/{retiro['id']}/cancelar", headers=AUTH).status_code == 409
    assert _pedir(producto.id, 10).status_code == 200
    _como("admin")
    assert retiro["id"] in [r["id"] for r in client.get("/productos/retiros?estado=vencido", headers=AUTH).json()]


def test_el_aviso_del_dia_antes_sale_una_sola_vez_y_no_a_quien_lo_acaba_de_pedir(monkeypatch):
    productor_id = uuid.uuid4()
    _soy_productor(monkeypatch, productor_id)
    manana = _hoy() + timedelta(days=1)
    de_antes = _pedir(_producto(productor_id=productor_id).id, 30, manana).json()
    _cambiar_retiro(de_antes["id"], fecha_solicitud=datetime.utcnow() - timedelta(days=2))
    recien = _pedir(_producto(productor_id=productor_id).id, 30, manana).json()  # lo pidió hoy para mañana
    lejos = _pedir(_producto(productor_id=productor_id).id, 30, _hoy() + timedelta(days=3)).json()
    _cambiar_retiro(lejos["id"], fecha_solicitud=datetime.utcnow() - timedelta(days=2))

    _correr(retiros.avisar_retiros_por_vencer)
    _correr(retiros.avisar_retiros_por_vencer)

    [aviso] = _eventos("retiro_por_vencer", de_antes["id"])
    assert aviso["fecha_recojo"] == manana.isoformat() and aviso["usuario_id"] == _retiro(de_antes["id"]).solicitado_por
    assert _retiro(de_antes["id"]).aviso_por_vencer_en is not None
    assert _eventos("retiro_por_vencer", recien["id"]) == []
    assert _eventos("retiro_por_vencer", lejos["id"]) == []


def test_la_limpieza_de_pruebas_borra_el_producto_con_lo_que_cuelga_de_el(monkeypatch):
    producto = _producto()
    _soy_productor(monkeypatch, producto.productor_id)
    assert _vender_fuera(producto.id, 100).status_code == 200
    assert _retirar(producto.id, 50).status_code == 200
    db = main.SessionLocal()
    try:
        db.add(main.models.OfertaDirecta(producto_id=producto.id, productor_id=producto.productor_id, stock=10))
        db.add(main.models.EnvioAlmacen(producto_id=producto.id, productor_id=producto.productor_id, cantidad=600, al_publicar=True))
        db.commit()
    finally:
        db.close()

    assert client.delete(f"/productos/{producto.id}").status_code == 403
    assert client.delete(f"/productos/{producto.id}", headers={"X-Servicio-Secreto": main.QA_LIMPIEZA_SECRETO}).status_code == 200
    db = main.SessionLocal()
    try:
        for modelo in (main.models.VentaFuera, main.models.RetiroAlmacen, main.models.OfertaDirecta, main.models.EnvioAlmacen):
            assert db.query(modelo).filter(modelo.producto_id == producto.id).count() == 0, modelo.__tablename__
        assert db.query(main.models.Producto).filter(main.models.Producto.id == producto.id).count() == 0
    finally:
        db.close()


def test_dos_pasadas_a_la_vez_no_vencen_ni_avisan_dos_veces(monkeypatch):
    """Productos corre en 3 réplicas y cada una tiene el hilo: dos pasadas al mismo tiempo no devuelven el stock dos
    veces ni dejan dos avisos (las filas se toman con skip_locked)."""
    productor_id = uuid.uuid4()
    _soy_productor(monkeypatch, productor_id)
    productos = [_producto(productor_id=productor_id) for _ in range(8)]
    por_vencer = [_pedir(p.id, 25, _hoy()).json() for p in productos[:6]]
    por_avisar = [_pedir(p.id, 25, _hoy() + timedelta(days=2)).json() for p in productos[6:]]
    for retiro in por_avisar:
        _cambiar_retiro(retiro["id"], fecha_solicitud=datetime.utcnow() - timedelta(days=3))
    # Para la pasada es "mañana": vencen los de hoy y se avisa a los del día siguiente (hoy + 2).
    ahora = _manana_en_utc()
    salida = threading.Barrier(2)
    errores = []

    def pasada():
        db = main.SessionLocal()
        try:
            salida.wait()
            retiros.vencer_retiros(db, ahora)
            retiros.avisar_retiros_por_vencer(db, ahora)
        except Exception as error:  # noqa: BLE001 - se comprueba abajo que no haya ninguno
            errores.append(error)
        finally:
            db.close()

    hilos = [threading.Thread(target=pasada) for _ in range(2)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()

    assert not errores, errores
    for producto, retiro in zip(productos, por_vencer):
        assert _retiro(retiro["id"]).estado == "vencido"
        assert _fila(producto.id).stock == 600  # devuelto una sola vez
        assert len(_eventos("retiro_vencido", retiro["id"])) == 1
    for retiro in por_avisar:
        assert len(_eventos("retiro_por_vencer", retiro["id"])) == 1


def test_lo_que_tiene_tomado_otra_replica_se_salta_y_queda_para_la_pasada_siguiente(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    retiro = _pedir(producto.id, 100, _hoy()).json()
    otra_replica = main.SessionLocal()
    try:
        # Otra réplica (o un botón) tiene tomado el producto: esta pasada lo salta sin esperar.
        otra_replica.query(main.models.Producto).filter(main.models.Producto.id == producto.id).with_for_update().first()
        _correr(retiros.vencer_retiros, _manana_en_utc())
        assert _retiro(retiro["id"]).estado == "pendiente" and _fila(producto.id).stock == 500
    finally:
        otra_replica.rollback()
        otra_replica.close()

    _correr(retiros.vencer_retiros, _manana_en_utc())
    assert _retiro(retiro["id"]).estado == "vencido" and _fila(producto.id).stock == 600


def test_un_retiro_de_antes_sin_quien_lo_pidio_vence_igual_sin_aviso(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    retiro = _pedir(producto.id, 10, _hoy()).json()
    _cambiar_retiro(retiro["id"], solicitado_por=None)

    _correr(retiros.vencer_retiros, _manana_en_utc())

    assert _retiro(retiro["id"]).estado == "vencido" and _fila(producto.id).stock == 600
    assert _eventos("retiro_vencido", retiro["id"]) == []


def test_la_migracion_da_7_dias_a_los_retiros_pendientes_de_antes():
    producto = _producto()
    db = main.SessionLocal()
    try:
        pendiente = main.models.RetiroAlmacen(producto_id=producto.id, productor_id=producto.productor_id, cantidad=5,
                                              estado="pendiente")
        entregado = main.models.RetiroAlmacen(producto_id=producto.id, productor_id=producto.productor_id, cantidad=5,
                                              estado="entregado")
        db.add_all([pendiente, entregado])
        db.commit()
        ids = (pendiente.id, entregado.id)
    finally:
        db.close()

    assert migraciones.dar_plazo_a_los_pendientes_de_antes(main.engine) >= 1
    assert migraciones.dar_plazo_a_los_pendientes_de_antes(main.engine) == 0  # idempotente

    assert _retiro(ids[0]).fecha_recojo == _hoy() + timedelta(days=7)
    assert _retiro(ids[1]).fecha_recojo is None  # los que ya se cerraron no se tocan
