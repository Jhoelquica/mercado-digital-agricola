"""
«En ChakraShop, lo entrego yo» (al principio «Lo tengo yo»): la oferta directa del agricultor y los envíos al almacén por
lote (decisiones del usuario del 2026-12-21).

- PUT /productos/{id}/oferta-directa: cuánto ofrece el agricultor para entregarlo él mismo. Sale de «Te queda por
  vender» y, al bajarla o quitarla, vuelve ahí (lo ya vendido así no vuelve). La venta por su cuenta nunca la toca.
- descontar/reponer con origen "directo" usan el stock de la oferta, no el del almacén. Con la venta directa cerrada (el
  interruptor VENTA_DIRECTA_ACTIVA, apagado por defecto) los compradores no la ven, nada descuenta de ella y el
  agricultor no la puede subir; bajar o quitar la que ya tenía, sí.
- Solo la sube (y solo la publica) el agricultor que entrega y no está en pausa: lo contesta Pedidos.
- El borrador puede mandar 0 al almacén; publicar crea el primer envío al almacén (o, con 0, pasa directo a la venta).
- POST /productos/{id}/envios-almacen («Mandar al almacén»): solo de lo que le queda y uno en camino a la vez. Su llegada
  suma al stock y sella su propio bloque, con la merma si llegó menos; nunca se recibe más de lo mandado.
- «Bajar lo que mando al almacén» (envios_almacen.py): mientras la cosecha la tenga él. Con recojo manda Transporte y
  Productos lo sigue por su evento; sin recojo, POST /productos/envios-almacen/{id}/bajar. Lo que baja vuelve a «Te queda
  por vender» y con 0 se anula.
- Reservas de lo que viaja solo con el almacén en 0; el aviso de llegada, solo a las que esperan.
- El sello «En venta directa del agricultor» en la cadena: una vez por oferta, solo cuando de verdad sale a la venta.

Mismo andamiaje que test_fuera.py: Postgres real (comun/database.py), verificar_token reemplazado, Productores y
Certificación simulados.
"""
import json
import threading
import uuid
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import main
import migraciones
import ofertas
import rabbitmq_consumer
from comun.auth import verificar_token
from comun.bandeja_salida import EventoSaliente

client = TestClient(main.app)
AUTH = {"Authorization": "Bearer faketoken"}  # el valor no importa: verificar_token está reemplazado
DE_PEDIDOS = {"X-Servicio-Secreto": main.PEDIDOS_A_PRODUCTOS_SECRETO}
DE_PAGOS = {"X-Servicio-Secreto": main.PAGOS_A_PRODUCTOS_SECRETO}


@pytest.fixture(autouse=True)
def _limpio(monkeypatch):
    main.breaker_productores.close()
    monkeypatch.delenv("VENTA_DIRECTA_ACTIVA", raising=False)  # apagada, como en el despliegue
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: _OtrosServicios(None))  # el envío no tiene recojo
    yield
    main.app.dependency_overrides.pop(verificar_token, None)
    main.breaker_productores.close()


# ---------------------------------------------------------------- andamiaje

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


class _OtrosServicios:
    """Productores simulado (GET /productores/me devuelve siempre el mismo perfil), Pedidos (si ese agricultor entrega) y
    Transporte (si el envío ya tiene recojo y, al recibirlo, cuánto manda ahora). Con entregas=None o recojo=None, ese
    servicio no responde; con pesa=None, tampoco contesta cuánto manda. Anota cuántas veces se le preguntó a Pedidos y a
    Transporte."""

    def __init__(self, productor_id):
        self._productor_id = productor_id
        self.entregas = {"entrega": True, "pausada": False}
        self.recojo = False
        self.pesa = _Respuesta(200, {"cantidad": None})
        self.preguntas = 0
        self.preguntas_a_transporte = []
        self.pesajes = []
        self.mientras_pregunta = lambda: None
        self.mientras_pesa = lambda: None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def post(self, url, **kwargs):
        assert url.endswith("/pesar") and kwargs["headers"] == AUTH  # con el token del admin: no hace falta otra clave
        self.pesajes.append(url.split("/recojos/envio/")[1].split("/")[0])
        self.mientras_pesa()
        if self.pesa is None:
            raise main.httpx.ConnectError("Transporte no responde")
        return self.pesa

    def get(self, url, **kwargs):
        if url.endswith("/recojos/en-curso"):
            assert kwargs["headers"] == AUTH
            self.preguntas_a_transporte.append(kwargs["params"])
            self.mientras_pregunta()
            if self.recojo is None:
                raise main.httpx.ConnectError("Transporte no responde")
            return _Respuesta(200, {"en_curso": self.recojo})
        if not url.endswith("/entregas/perfil/estado"):
            return _Respuesta(200, {"id": str(self._productor_id), "nombre": "Productor QA"})
        self.preguntas += 1
        assert kwargs["headers"] == AUTH  # con el token del agricultor: no hace falta otra clave
        self.mientras_pregunta()
        if self.entregas is None:
            raise main.httpx.ConnectError("Pedidos no responde")
        return _Respuesta(200, self.entregas)


def _soy_productor(monkeypatch, productor_id):
    _como("productor")
    servicios = _OtrosServicios(productor_id)
    monkeypatch.setattr(main.httpx, "Client", lambda *a, **kw: servicios)
    return servicios


def _abrir_venta_directa(monkeypatch):
    monkeypatch.setenv("VENTA_DIRECTA_ACTIVA", "true")


def _cerrar_venta_directa(monkeypatch):
    monkeypatch.delenv("VENTA_DIRECTA_ACTIVA")


class _Cadena:
    """Certificación simulada: responde 200 y, como la de verdad, deja un solo bloque por referencia (y una sola primera
    llegada por producto), y a una repetición le contesta con lo que ya había sellado. Con rota=True no responde; con
    sella_sin_contestar=True sella, pero se la deja de esperar antes."""

    def __init__(self, rota=False):
        self.rota = rota
        self.sella_sin_contestar = False
        self.llamadas = []
        self.bloques = {}
        self._candado = threading.Lock()

    def __call__(self, url, **kwargs):
        cuerpo = kwargs.get("json") or {}
        with self._candado:
            self.llamadas.append((url, cuerpo))
            if self.rota:
                raise main.httpx.ConnectError("Certificación no responde")
            producto_id = url.split("/certificacion/")[1].split("/")[0]
            clave = (producto_id, cuerpo.get("evento", "llegada_almacen"), cuerpo.get("referencia"))
            creado = clave not in self.bloques
            if creado:
                self.bloques[clave] = {"indice": len(self.bloques), "datos": cuerpo["datos"]}
            if self.sella_sin_contestar:
                raise main.httpx.ReadTimeout("Certificación demora en contestar")
            return _Respuesta(200, {"creado": creado, **self.bloques[clave]})

    def de(self, evento, producto_id=None):
        return [(url, cuerpo) for url, cuerpo in self.llamadas
                if cuerpo.get("evento", "llegada_almacen") == evento
                and (producto_id is None or f"/certificacion/{producto_id}/" in url)]


def _cadena(monkeypatch, rota=False):
    cadena = _Cadena(rota)
    monkeypatch.setattr(main.httpx, "post", cadena)  # el mismo módulo httpx que usa ofertas.py
    return cadena


def _producto(**valores):
    """Por defecto: cosechó 1000 kg, mandó 600 al almacén (ya llegaron) y le quedan 400."""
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


def _borrador_listo(productor_id, stock, cosechado=1000):
    """Un borrador que se puede publicar (precio, categoría e imagen)."""
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=stock, cantidad_cosechada=cosechado,
                         cantidad_publicada=None)
    db = main.SessionLocal()
    try:
        db.add(main.models.ProductoImagen(producto_id=borrador.id, url="https://ejemplo.test/img.jpg"))
        db.commit()
    finally:
        db.close()
    return borrador


def _con_oferta(producto, cantidad):
    """Una oferta que ya estaba (de cuando la venta directa estuvo abierta), todavía sin su bloque en la cadena."""
    db = main.SessionLocal()
    try:
        db.add(main.models.OfertaDirecta(producto_id=producto.id, productor_id=producto.productor_id, stock=cantidad,
                                         asignada=cantidad))
        db.commit()
    finally:
        db.close()


def _leer(modelo, *condiciones, todas=False):
    db = main.SessionLocal()
    try:
        consulta = db.query(modelo).filter(*condiciones)
        filas = consulta.all() if todas else [consulta.first()]
        for fila in filas:
            if fila is not None:
                db.expunge(fila)
        return filas if todas else filas[0]
    finally:
        db.close()


def _fila(producto_id):
    return _leer(main.models.Producto, main.models.Producto.id == producto_id)


def _oferta(producto_id):
    return _leer(main.models.OfertaDirecta, main.models.OfertaDirecta.producto_id == producto_id)


def _envios(producto_id):
    filas = _leer(main.models.EnvioAlmacen, main.models.EnvioAlmacen.producto_id == producto_id, todas=True)
    return sorted(filas, key=lambda e: e.fecha_creacion)


def _resumen(producto_id):
    resp = client.get(f"/productos/{producto_id}/fuera", headers=AUTH)
    assert resp.status_code == 200, resp.text
    return resp.json()["resumen"]


def _ofrecer(producto_id, cantidad):
    return client.put(f"/productos/{producto_id}/oferta-directa", json={"cantidad": cantidad}, headers=AUTH)


def _mandar(producto_id, cantidad):
    return client.post(f"/productos/{producto_id}/envios-almacen", json={"cantidad": cantidad}, headers=AUTH)


def _bajar(envio_id, cantidad):
    return client.post(f"/productos/envios-almacen/{envio_id}/bajar", json={"cantidad": cantidad}, headers=AUTH)


def _vender_fuera(producto_id, cantidad):
    return client.post(f"/productos/{producto_id}/ventas-fuera", json={"cantidad": cantidad}, headers=AUTH)


def _descontar(lineas, origen=None):
    cuerpo = {"lineas": [{"producto_id": str(pid), "cantidad": cantidad} for pid, cantidad in lineas]}
    if origen is not None:
        cuerpo["origen"] = origen
    return client.post("/productos/interno/descontar-stock-lote", json=cuerpo, headers=DE_PEDIDOS)


def _reponer_lote(lineas, origen=None):
    cuerpo = {"lineas": [{"producto_id": str(pid), "cantidad": cantidad} for pid, cantidad in lineas]}
    if origen is not None:
        cuerpo["origen"] = origen
    return client.post("/productos/interno/reponer-stock-lote", json=cuerpo, headers=DE_PEDIDOS)


def _confirmar_envio(envio_id, recibida, observaciones=None, declarada=None):
    """El admin confirma con la cantidad declarada que ve en su pantalla: la de ahora, si no se dice otra."""
    _como("admin")
    if declarada is None:
        declarada = _leer(main.models.EnvioAlmacen, main.models.EnvioAlmacen.id == envio_id).cantidad
    cuerpo = {"cantidad_recibida": recibida, "cantidad_declarada": declarada}
    if observaciones is not None:
        cuerpo["observaciones"] = observaciones
    return client.patch(f"/productos/envios-almacen/{envio_id}/confirmar-llegada", json=cuerpo, headers=AUTH)


def _eventos(tipo, contiene):
    db = main.SessionLocal()
    try:
        filas = db.query(EventoSaliente).filter(EventoSaliente.tipo == tipo,
                                                EventoSaliente.cuerpo.contains(str(contiene))).all()
        return [json.loads(f.cuerpo) for f in filas]
    finally:
        db.close()


def _en_el_catalogo(producto_id):
    resp = client.get("/productos")
    assert resp.status_code == 200, resp.text
    return next(p for p in resp.json() if p["id"] == str(producto_id))


# ---------------------------------------------------------------- la oferta directa y «Te queda por vender»

def test_las_dos_ofertas_tienen_cada_una_su_stock(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)

    resp = _ofrecer(producto.id, 150)
    assert resp.status_code == 200, resp.text
    assert resp.json()["resumen"]["disponible"] == 250  # 400 que le quedaban − 150 ofrecidos
    assert resp.json()["resumen"]["oferta_directa"] == {"stock": 150, "asignada": 150, "vendido": 0, "sellada": True}

    assert _descontar([(producto.id, 20)], origen="directo").status_code == 200
    assert _descontar([(producto.id, 30)]).status_code == 200  # sin origen: del almacén, como siempre
    assert (_oferta(producto.id).stock, _fila(producto.id).stock) == (130, 570)
    resumen = _resumen(producto.id)
    assert resumen["disponible"] == 250  # lo vendido directo no vuelve a «Te queda por vender»
    assert resumen["oferta_directa"]["vendido"] == 20


def test_la_venta_por_su_cuenta_no_toca_lo_ofrecido(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    assert _ofrecer(producto.id, 300).status_code == 200

    de_mas = _vender_fuera(producto.id, 150)
    assert de_mas.status_code == 422
    assert de_mas.json()["detail"].startswith("Solo te quedan 100 kg por vender.")
    assert ("Tienes 300 kg en «En ChakraShop, lo entrego yo»: si vendiste de ahí, baja primero esa cantidad."
            in de_mas.json()["detail"])
    assert _vender_fuera(producto.id, 100).status_code == 200
    assert _oferta(producto.id).stock == 300
    assert _resumen(producto.id)["disponible"] == 0


def test_quitar_la_oferta_devuelve_lo_que_no_se_vendio(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    assert _ofrecer(producto.id, 200).status_code == 200
    assert _descontar([(producto.id, 50)], origen="directo").status_code == 200

    bajar = _ofrecer(producto.id, 100)  # de los 150 que quedan en la oferta, 50 vuelven
    assert bajar.status_code == 200, bajar.text
    assert bajar.json()["resumen"]["disponible"] == 250
    quitar = _ofrecer(producto.id, 0)
    assert quitar.status_code == 200, quitar.text
    assert quitar.json()["resumen"]["disponible"] == 350  # todo menos los 50 vendidos
    assert quitar.json()["resumen"]["oferta_directa"] == {"stock": 0, "asignada": 50, "vendido": 50, "sellada": True}


def test_no_se_ofrece_mas_de_lo_que_le_queda(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)

    de_mas = _ofrecer(producto.id, 401)
    assert de_mas.status_code == 422
    assert de_mas.json()["detail"] == ("Solo te quedan 400 kg por vender: es lo más que puedes agregar en «En ChakraShop, "
                                       "lo entrego yo».")
    assert _oferta(producto.id) is None
    assert _ofrecer(producto.id, 400).status_code == 200
    nada = _ofrecer(producto.id, 401)
    assert nada.status_code == 422
    assert nada.json()["detail"] == ("No te queda nada por vender de esta cosecha para agregar en «En ChakraShop, lo "
                                     "entrego yo».")
    assert _ofrecer(producto.id, 10).status_code == 200  # bajar siempre se puede
    assert _ofrecer(producto.id, -1).status_code == 422


def test_la_oferta_solo_la_cambia_su_agricultor(monkeypatch):
    producto = _producto()
    _soy_productor(monkeypatch, uuid.uuid4())
    assert _ofrecer(producto.id, 10).status_code == 403
    assert _mandar(producto.id, 10).status_code == 403
    _como("comprador")
    assert _ofrecer(producto.id, 10).status_code == 403
    _como("admin")
    assert _ofrecer(producto.id, 10).status_code == 403
    assert _oferta(producto.id) is None


def test_con_la_venta_directa_cerrada_la_oferta_no_se_sube_pero_si_se_baja(monkeypatch):
    """El interruptor también es un freno: apagado, nadie agrega a «lo entrego yo», pero lo que ya estaba ahí lo puede
    sacar su agricultor para venderlo de otra forma."""
    productor_id = uuid.uuid4()
    producto, borrador = _producto(productor_id=productor_id), _borrador_listo(productor_id, stock=0)
    _soy_productor(monkeypatch, productor_id)

    for sin_oferta in (producto, borrador):
        apagada = _ofrecer(sin_oferta.id, 10)
        assert apagada.status_code == 409
        assert "«En ChakraShop, lo entrego yo» por ahora no está disponible" in apagada.json()["detail"]
        assert _oferta(sin_oferta.id) is None
        assert _ofrecer(sin_oferta.id, 0).status_code == 200  # guardar «0 así» no es agregar
        assert _oferta(sin_oferta.id) is None

    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    assert _ofrecer(producto.id, 100).status_code == 200
    _cerrar_venta_directa(monkeypatch)
    assert _ofrecer(producto.id, 101).status_code == 409
    assert _ofrecer(producto.id, 100).status_code == 200  # dejarla igual tampoco es agregar
    bajar = _ofrecer(producto.id, 40)
    assert bajar.status_code == 200, bajar.text
    assert (_oferta(producto.id).stock, bajar.json()["resumen"]["disponible"]) == (40, 360)
    quitar = _ofrecer(producto.id, 0)
    assert quitar.status_code == 200, quitar.text
    assert (_oferta(producto.id).stock, quitar.json()["resumen"]["disponible"]) == (0, 400)


NO_LA_SUBE = [({"entrega": False, "pausada": False}, 409, "primero completa cómo entregas"),
              ({"entrega": True, "pausada": True}, 409, "Tus entregas están en pausa"),
              (None, 503, "No pudimos comprobar cómo entregas")]


@pytest.mark.parametrize("entregas, codigo, mensaje", NO_LA_SUBE)
def test_solo_la_sube_quien_entrega_pero_bajarla_o_quitarla_puede_siempre(monkeypatch, entregas, codigo, mensaje):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    pedidos = _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    assert _ofrecer(producto.id, 100).status_code == 200 and pedidos.preguntas == 1

    pedidos.entregas = entregas  # dejó de entregar, quedó en pausa, o Pedidos no contesta
    subir = _ofrecer(producto.id, 101)
    assert subir.status_code == codigo and mensaje in subir.json()["detail"], subir.text
    assert (_oferta(producto.id).stock, _oferta(producto.id).asignada, pedidos.preguntas) == (100, 100, 2)
    for menos in (100, 40, 0):
        resp = _ofrecer(producto.id, menos)
        assert resp.status_code == 200 and _oferta(producto.id).stock == menos, resp.text
    assert pedidos.preguntas == 2  # para eso no se le pregunta a nadie


@pytest.mark.parametrize("entregas, codigo, mensaje", NO_LA_SUBE)
def test_un_borrador_con_oferta_solo_lo_publica_quien_entrega(monkeypatch, entregas, codigo, mensaje):
    productor_id = uuid.uuid4()
    borrador, sin_oferta = _borrador_listo(productor_id, stock=600), _borrador_listo(productor_id, stock=600)
    pedidos = _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    assert _ofrecer(borrador.id, 100).status_code == 200
    pedidos.entregas = entregas

    def publicar(producto):
        return client.patch(f"/productos/{producto.id}/publicar", headers=AUTH)

    frenado = publicar(borrador)
    assert frenado.status_code == codigo and mensaje in frenado.json()["detail"], frenado.text
    assert codigo == 503 or "quita lo que pusiste en «En ChakraShop, lo entrego yo»" in frenado.json()["detail"]
    assert _fila(borrador.id).estado == "borrador" and _envios(borrador.id) == []
    assert publicar(sin_oferta).status_code == 200  # el que va todo al almacén no depende de eso
    assert _ofrecer(borrador.id, 0).status_code == 200
    assert publicar(borrador).status_code == 200


def test_mientras_se_pregunta_si_entrega_se_puede_seguir_vendiendo(monkeypatch):
    """La pregunta a Pedidos puede tardar: no deja tomadas las filas, y lo que se venda mientras tanto cuenta."""
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    pedidos = _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    assert _ofrecer(producto.id, 100).status_code == 200
    ventas = []

    def vender_mientras():
        hilo = threading.Thread(target=lambda: ventas.append(_descontar([(producto.id, 30)], origen="directo").status_code))
        hilo.start()
        hilo.join(timeout=5)
        ventas.append("tardó" if hilo.is_alive() else "enseguida")

    pedidos.mientras_pregunta = vender_mientras
    resp = _ofrecer(producto.id, 120)
    assert ventas == [200, "enseguida"] and resp.status_code == 200, (ventas, resp.text)
    # Vendió 30 y ofrece 120: salieron 150 de lo suyo.
    assert (_oferta(producto.id).stock, _oferta(producto.id).asignada) == (120, 150)
    assert resp.json()["resumen"]["disponible"] == 250


def test_con_la_venta_directa_cerrada_nadie_la_ve_ni_compra_de_ella(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _con_oferta(producto, 100)
    cadena = _cadena(monkeypatch)
    assert client.get("/productos/venta-directa").json() == {"activa": False}

    cerrada = _descontar([(producto.id, 5)], origen="directo")
    assert cerrada.status_code == 409
    assert "todavía no está abierta" in cerrada.json()["detail"]
    assert _oferta(producto.id).stock == 100
    assert _en_el_catalogo(producto.id)["oferta_directa"] is None
    assert client.get(f"/productos/{producto.id}").json()["oferta_directa"] is None
    assert cadena.de("venta_directa") == []  # no se sella lo que no se puede comprar

    _abrir_venta_directa(monkeypatch)
    assert client.get("/productos/venta-directa").json() == {"activa": True}
    # Solo cuánto hay: nunca dónde está el agricultor.
    assert _en_el_catalogo(producto.id)["oferta_directa"] == {"stock": 100}
    assert client.get(f"/productos/{producto.id}").json()["oferta_directa"] == {"stock": 100}
    assert _descontar([(producto.id, 5)], origen="directo").status_code == 200


def test_lo_devuelto_vuelve_a_la_oferta_aunque_la_venta_directa_se_cierre(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    sin_oferta = _producto()
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    assert _ofrecer(producto.id, 100).status_code == 200
    assert _descontar([(producto.id, 30)], origen="directo").status_code == 200
    monkeypatch.delenv("VENTA_DIRECTA_ACTIVA")

    lote = _reponer_lote([(producto.id, 20), (sin_oferta.id, 5)], origen="directo")
    assert lote.status_code == 200, lote.text
    assert lote.json() == {"repuestos": 1, "no_encontrados": [str(sin_oferta.id)]}
    uno = client.post(f"/productos/{producto.id}/stock/reponer", json={"cantidad": 10, "origen": "directo"},
                      headers=DE_PAGOS)
    assert uno.status_code == 200, uno.text
    assert client.post(f"/productos/{sin_oferta.id}/stock/reponer", json={"cantidad": 1, "origen": "directo"},
                       headers=DE_PAGOS).status_code == 404
    assert (_oferta(producto.id).stock, _fila(producto.id).stock, _fila(sin_oferta.id).stock) == (100, 600, 600)


def test_el_descuento_directo_es_todo_o_nada_y_pide_el_producto_a_la_venta(monkeypatch):
    productor_id = uuid.uuid4()
    uno, otro = _producto(productor_id=productor_id), _producto(productor_id=productor_id)
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=0, cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    for producto, cantidad in ((uno, 10), (otro, 5), (borrador, 10)):
        assert _ofrecer(producto.id, cantidad).status_code == 200

    no_alcanza = _descontar([(uno.id, 3), (otro.id, 6)], origen="directo")
    assert no_alcanza.status_code == 409
    assert "Stock insuficiente" in no_alcanza.json()["detail"]
    assert (_oferta(uno.id).stock, _oferta(otro.id).stock) == (10, 5)
    sin_publicar = _descontar([(borrador.id, 1)], origen="directo")
    assert sin_publicar.status_code == 409 and "no está a la venta" in sin_publicar.json()["detail"]
    assert _descontar([(uno.id, 2.5)], origen="directo").status_code == 200  # se redondea hacia arriba, como siempre
    assert _oferta(uno.id).stock == 7


def test_dos_compras_directas_a_la_vez_no_venden_de_mas(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)
    assert _ofrecer(producto.id, 10).status_code == 200
    salida = threading.Barrier(2)
    respuestas = []

    def comprar():
        # Directo a la función, cada hilo con su sesión: dos pedidos de Pedidos llegando juntos a dos réplicas.
        db = main.SessionLocal()
        datos = main.DescontarLote(lineas=[{"producto_id": str(producto.id), "cantidad": 6}], origen="directo")
        try:
            salida.wait()
            main.descontar_stock_lote(datos, x_servicio_secreto=main.PEDIDOS_A_PRODUCTOS_SECRETO, db=db)
            respuestas.append(200)
        except main.HTTPException as error:
            respuestas.append(error.status_code)
        finally:
            db.close()

    hilos = [threading.Thread(target=comprar) for _ in range(2)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()

    assert sorted(respuestas) == [200, 409]
    assert _oferta(producto.id).stock == 4


# ---------------------------------------------------------------- borrador y publicación

def test_el_borrador_prepara_la_oferta_sin_pasarse_de_lo_cosechado(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _producto(productor_id=productor_id, estado="borrador", stock=600, cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)

    assert _ofrecer(borrador.id, 401).status_code == 422  # 1000 cosechados − 600 para el almacén
    assert _ofrecer(borrador.id, 300).status_code == 200
    de_mas = client.patch(f"/productos/{borrador.id}", json={"stock": 701}, headers=AUTH)
    assert de_mas.status_code == 422
    assert de_mas.json()["detail"] == ("Como mucho puedes mandar 700 kg al almacén: cosechaste 1000 y pusiste 300 en «En "
                                       "ChakraShop, lo entrego yo».")
    assert client.patch(f"/productos/{borrador.id}", json={"stock": 700}, headers=AUTH).status_code == 200


def test_el_borrador_reparte_su_cosecha_en_las_tres_opciones(monkeypatch):
    """«¿Cómo vendes tu cosecha?»: 500 desde el almacén, 200 los entrega él, 300 por su cuenta (anota 100 ya vendidos)."""
    productor_id = uuid.uuid4()
    borrador = _borrador_listo(productor_id, stock=1000)  # así nace: toda la cosecha para el almacén
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    _cadena(monkeypatch)

    todo_en_el_almacen = _vender_fuera(borrador.id, 100)
    assert todo_en_el_almacen.status_code == 422
    assert todo_en_el_almacen.json()["detail"] == (
        "No te queda nada por vender de esta cosecha. Pusiste 1000 kg en «En ChakraShop, desde el almacén»: si vendiste de "
        "ahí, baja primero esa cantidad.")
    assert client.patch(f"/productos/{borrador.id}", json={"stock": 500}, headers=AUTH).status_code == 200
    assert _ofrecer(borrador.id, 200).status_code == 200
    vendida = _vender_fuera(borrador.id, 100)
    assert vendida.status_code == 200, vendida.text
    assert vendida.json()["estado"] == "borrador"
    assert vendida.json()["resumen"]["disponible"] == 200
    de_mas = client.patch(f"/productos/{borrador.id}", json={"stock": 701}, headers=AUTH)
    assert de_mas.json()["detail"] == ("Como mucho puedes mandar 700 kg al almacén: cosechaste 1000, ya anotaste 100 vendidos "
                                       "por tu cuenta y pusiste 200 en «En ChakraShop, lo entrego yo».")

    assert client.patch(f"/productos/{borrador.id}/publicar", headers=AUTH).status_code == 200
    resumen = _resumen(borrador.id)
    assert (resumen["quedo_fuera"], resumen["vendido"], resumen["oferta_directa"]["stock"], resumen["disponible"]) == (
        500, 100, 200, 200)


def test_publicar_con_cero_al_almacen(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _borrador_listo(productor_id, stock=0, cosechado=100)
    _soy_productor(monkeypatch, productor_id)
    cadena = _cadena(monkeypatch)
    publicar = lambda: client.patch(f"/productos/{borrador.id}/publicar", headers=AUTH)  # noqa: E731

    cerrada = publicar()
    assert cerrada.status_code == 400
    assert cerrada.json()["detail"] == ("Para publicar, manda al menos 1 kg al almacén: «En ChakraShop, lo entrego yo» por "
                                        "ahora no está disponible.")
    _abrir_venta_directa(monkeypatch)
    sin_oferta = publicar()
    assert sin_oferta.status_code == 400
    assert sin_oferta.json()["detail"].startswith("Para publicar, pon una parte en ChakraShop")
    assert _fila(borrador.id).estado == "borrador"

    assert _ofrecer(borrador.id, 40).status_code == 200
    assert cadena.de("venta_directa") == []  # en el borrador todavía no está a la venta
    resp = publicar()
    assert resp.status_code == 200, resp.text
    fila = _fila(borrador.id)
    assert (fila.estado, fila.stock, fila.cantidad_publicada) == ("disponible", 0, 0)
    assert _envios(borrador.id) == []  # no viaja nada al almacén
    [(url, cuerpo)] = cadena.de("venta_directa")
    assert url.endswith(f"/certificacion/{borrador.id}/eventos-productos")
    assert cuerpo["referencia"] == str(_oferta(borrador.id).id)
    assert "en venta directa del agricultor Productor QA desde el" in cuerpo["datos"]
    assert cuerpo["datos"].endswith("lo entrega el agricultor, sin pasar por el almacén.")
    assert _oferta(borrador.id).sellado_en is not None
    resumen = _resumen(borrador.id)
    assert (resumen["quedo_fuera"], resumen["disponible"]) == (100, 60)


def test_publicar_crea_el_primer_envio_al_almacen_y_sella_la_oferta(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _borrador_listo(productor_id, stock=600)
    _soy_productor(monkeypatch, productor_id)
    _abrir_venta_directa(monkeypatch)
    cadena = _cadena(monkeypatch)
    assert _ofrecer(borrador.id, 100).status_code == 200

    resp = client.patch(f"/productos/{borrador.id}/publicar", headers=AUTH)

    assert resp.status_code == 200, resp.text
    assert _fila(borrador.id).estado == "en_transito"
    [envio] = _envios(borrador.id)
    assert (envio.cantidad, envio.al_publicar, envio.estado) == (600, True, "en_camino")
    assert len(cadena.de("venta_directa")) == 1
    detalle = client.get(f"/productos/{borrador.id}").json()
    assert (detalle["stock"], detalle["en_camino"], detalle["oferta_directa"]) == (600, 600, {"stock": 100})
    assert _resumen(borrador.id)["disponible"] == 300  # 1000 − 600 al almacén − 100 ofrecidos


# ---------------------------------------------------------------- «Mandar al almacén» y sus llegadas

def test_mandar_al_almacen_solo_de_lo_que_le_queda_y_uno_a_la_vez(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    viajando = _producto(productor_id=productor_id, estado="en_transito")
    borrador = _producto(productor_id=productor_id, estado="borrador", cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)
    _con_oferta(producto, 300)  # le quedan 100

    de_mas = _mandar(producto.id, 101)
    assert de_mas.status_code == 422
    assert de_mas.json()["detail"] == "Solo te quedan 100 kg por vender: es lo más que puedes mandar al almacén."
    resp = _mandar(producto.id, 80)
    assert resp.status_code == 200, resp.text
    assert resp.json()["envio"]["cantidad"] == 80 and resp.json()["envio"]["estado"] == "en_camino"
    resumen = resp.json()["resumen"]
    assert (resumen["disponible"], resumen["enviado_al_almacen"], resumen["envio_en_camino"]["cantidad"]) == (20, 80, 80)
    otro = _mandar(producto.id, 10)
    assert otro.status_code == 409 and "Ya tienes un envío en camino" in otro.json()["detail"]
    assert _mandar(viajando.id, 10).status_code == 409  # su primer envío todavía no llegó
    assert _mandar(borrador.id, 10).status_code == 400
    assert _en_el_catalogo(producto.id)["en_camino"] == 80
    assert _fila(producto.id).stock == 600  # el almacén suma recién cuando llega


def test_la_segunda_llegada_suma_al_stock_y_sella_su_bloque_con_la_merma(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    envio_id = _mandar(producto.id, 80).json()["envio"]["id"]

    rota = _cadena(monkeypatch, rota=True)
    caida = _confirmar_envio(envio_id, 75)
    assert caida.status_code == 503 and "sigue en tránsito" in caida.json()["detail"]
    assert len(rota.llamadas) == 1
    assert (_envios(producto.id)[0].estado, _fila(producto.id).stock) == ("en_camino", 600)

    cadena = _cadena(monkeypatch)
    de_mas = _confirmar_envio(envio_id, 81)
    assert de_mas.status_code == 422
    assert de_mas.json()["detail"] == "No puede llegar más de lo que mandó el productor (80 kg)."
    assert cadena.llamadas == []

    resp = _confirmar_envio(envio_id, 75, observaciones="Dos sacos mojados")
    assert resp.status_code == 200, resp.text
    assert resp.json()["producto"] == {"id": str(producto.id), "estado": "disponible", "stock": 675}
    assert (resp.json()["envio"]["cantidad_recibida"], resp.json()["envio"]["merma"]) == (75, 5)
    [(url, cuerpo)] = cadena.llamadas
    assert url.endswith(f"/certificacion/{producto.id}/eventos-productos")
    assert (cuerpo["evento"], cuerpo["referencia"]) == ("llegada_almacen", envio_id)
    assert "Llegaron al almacén 75 kg de Papa amarilla QA de los 80 que el productor mandó el" in cuerpo["datos"]
    assert "Merma: 5 kg." in cuerpo["datos"] and cuerpo["datos"].endswith("Observaciones: Dos sacos mojados")
    # Transporte cierra con él su recojo: lleva lo declarado y cómo se pasa a kg, por si allá dijera menos.
    [evento] = _eventos("llegada_almacen", envio_id)
    evento_id = evento.pop("evento_id")
    assert evento_id and evento == {
        "evento": "llegada_almacen", "producto_id": str(producto.id), "productor_id": str(productor_id), "envio_almacen_id": envio_id,
        "cantidad": 80, "cantidad_recibida": 75, "nombre": "Papa amarilla QA", "productor_nombre": "Productor QA",
        "unidad_medida": "kg", "equivalencia_kg": None, "unidades_alternativas": []}

    otra_vez = _confirmar_envio(envio_id, 75)
    assert otra_vez.status_code == 400 and otra_vez.json()["detail"] == "Este envío ya llegó al almacén"
    assert len(cadena.llamadas) == 1 and _fila(producto.id).stock == 675
    _soy_productor(monkeypatch, productor_id)
    resumen = _resumen(producto.id)
    assert resumen["disponible"] == 320  # 400 − 80 mandados: la merma no vuelve
    assert resumen["envio_en_camino"] is None
    # Ya puede mandar otro, y su llegada también tiene su propio bloque.
    otro_id = _mandar(producto.id, 20).json()["envio"]["id"]
    assert _confirmar_envio(otro_id, 20).status_code == 200
    assert [c["referencia"] for _, c in cadena.de("llegada_almacen", producto.id)] == [envio_id, otro_id]
    assert "la cantidad completa" in cadena.llamadas[-1][1]["datos"]
    assert _fila(producto.id).stock == 695


def test_la_primera_llegada_pone_el_stock_en_lo_recibido_y_usa_la_ruta_de_siempre(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _borrador_listo(productor_id, stock=600)
    _soy_productor(monkeypatch, productor_id)
    cadena = _cadena(monkeypatch)
    assert client.patch(f"/productos/{borrador.id}/publicar", headers=AUTH).status_code == 200
    _como("admin")
    [envio] = [e for e in client.get("/productos/envios-almacen", headers=AUTH).json()
               if e["producto_id"] == str(borrador.id)]
    assert (envio["cantidad"], envio["al_publicar"], envio["producto_nombre"]) == (600, True, "Papa amarilla QA")

    resp = _confirmar_envio(envio["id"], 590)

    assert resp.status_code == 200, resp.text
    assert resp.json()["producto"]["stock"] == 590  # lo recibido, no 600 + 590
    [(url, cuerpo)] = cadena.llamadas
    assert url.endswith(f"/certificacion/{borrador.id}/llegada-almacen")
    assert "10 kg menos de las 600 declaradas por el productor" in cuerpo["datos"]
    assert "De su cosecha de 1000 kg, el productor mandó 600 al almacén: el resto lo tiene él." in cuerpo["datos"]
    recibidos = client.get("/productos/envios-almacen", params={"estado": "recibido"}, headers=AUTH).json()
    assert any(e["id"] == envio["id"] and e["merma"] == 10 for e in recibidos)
    _como("productor")
    assert client.get("/productos/envios-almacen", headers=AUTH).status_code == 403


# ---------------------------------------------------------------- «Bajar lo que mando al almacén»

def _viajando(productor_id, cantidad=600, **valores):
    """Recién publicado: su primer envío va en camino con `cantidad`. Devuelve (producto, id del envío)."""
    producto = _producto(productor_id=productor_id, estado="en_transito", stock=cantidad,
                         **{"cantidad_publicada": cantidad, **valores})
    migraciones.crear_envios_de_los_que_viajan(main.engine)
    [envio] = _envios(producto.id)
    return producto, str(envio.id)


def _reservar(producto_id, **cuanto):
    comprador_id = _como("comprador")
    assert client.post(f"/productos/{producto_id}/reservar", json=cuanto or None, headers=AUTH).status_code == 200
    return comprador_id


def _cache_vaciada(monkeypatch):
    """Anota lo que se saca de la caché (en las pruebas no hay Redis): el catálogo y el detalle tienen que verse al día."""
    vaciadas = []
    monkeypatch.setattr(main.cache, "invalidar", lambda *claves: vaciadas.append(claves))
    return vaciadas


def _llega_de_transporte(**datos):
    canal = MagicMock()
    rabbitmq_consumer._procesar_mensaje_envio(canal, MagicMock(), None, json.dumps(datos).encode())
    canal.basic_ack.assert_called_once()


def _transporte_bajo(envio_id, cantidad):
    _llega_de_transporte(evento="envio_almacen_bajado", envio_almacen_id=str(envio_id), cantidad=cantidad)


def test_lo_que_baja_vuelve_a_ser_suyo_y_la_llegada_compara_contra_lo_nuevo(monkeypatch):
    productor_id = uuid.uuid4()
    producto, envio_id = _viajando(productor_id)  # cosechó 1000 y mandó 600: le quedan 400
    servicios = _soy_productor(monkeypatch, productor_id)
    cadena = _cadena(monkeypatch)
    vaciadas = _cache_vaciada(monkeypatch)

    resp = _bajar(envio_id, 450)

    assert resp.status_code == 200, resp.text
    assert vaciadas == [(main.cache.CLAVE_CATALOGO, main.cache.clave_detalle(str(producto.id)))]
    envio, resumen = resp.json()["envio"], resp.json()["resumen"]
    assert (envio["cantidad"], envio["cantidad_inicial"], envio["estado"]) == (450, 600, "en_camino")
    assert envio["bajado_en"] is not None
    assert (resumen["disponible"], resumen["envio_en_camino"]["cantidad"]) == (550, 450)
    fila = _fila(producto.id)
    assert (fila.estado, fila.stock, fila.cantidad_publicada, fila.cantidad_cosechada) == ("en_transito", 450, 450, 1000)
    assert (_en_el_catalogo(producto.id)["stock"], _en_el_catalogo(producto.id)["en_camino"]) == (450, 450)
    assert servicios.preguntas_a_transporte == [{"producto_id": str(producto.id), "envio_almacen_id": envio_id}]
    # Transporte lo sabe, por si justo se pidió su recojo: lo mismo que contesta /envio-en-camino.
    [evento] = _eventos("envio_almacen_bajado", envio_id)
    viaja = client.get(f"/productos/{producto.id}/envio-en-camino", headers=AUTH).json()
    assert {k: v for k, v in evento.items() if k not in ("evento", "evento_id")} == viaja
    assert (viaja["cantidad"], viaja["unidad_medida"], viaja["equivalencia_kg"]) == (450, "kg", None)

    assert _vender_fuera(producto.id, 550).status_code == 200  # lo que bajó lo vende por su cuenta
    assert _bajar(envio_id, 300).json()["envio"]["cantidad_inicial"] == 600  # lo que declaró al principio, no lo de antes
    de_mas = _confirmar_envio(envio_id, 301)
    assert de_mas.status_code == 422 and "(300 kg)" in de_mas.json()["detail"]
    llegada = _confirmar_envio(envio_id, 300)
    assert (llegada.json()["envio"]["merma"], llegada.json()["producto"]["stock"]) == (0, 300)
    [(_, cuerpo)] = cadena.llamadas
    assert "la cantidad completa declarada por el productor" in cuerpo["datos"]
    assert "el productor mandó 300 al almacén" in cuerpo["datos"]

    _soy_productor(monkeypatch, productor_id)
    tarde = _bajar(envio_id, 100)
    assert (tarde.status_code, tarde.json()["detail"]) == (
        409, "Este envío ya llegó al almacén: lo que quieras vender por tu cuenta, retíralo.")


def test_bajar_un_mandar_al_almacen_no_toca_lo_que_ya_esta_en_el_almacen(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)  # 600 en el almacén, le quedan 400
    _soy_productor(monkeypatch, productor_id)
    envio_id = _mandar(producto.id, 80).json()["envio"]["id"]

    assert _bajar(envio_id, 50).json()["resumen"]["disponible"] == 350
    fila = _fila(producto.id)
    assert (fila.estado, fila.stock, fila.cantidad_publicada) == ("disponible", 600, 600)
    assert _en_el_catalogo(producto.id)["en_camino"] == 50

    nada = _bajar(envio_id, 0)
    assert (nada.json()["envio"]["estado"], nada.json()["envio"]["cantidad_inicial"]) == ("anulado", 80)
    resumen = nada.json()["resumen"]
    assert (resumen["disponible"], resumen["enviado_al_almacen"], resumen["envio_en_camino"]) == (400, 0, None)
    assert (_fila(producto.id).estado, _en_el_catalogo(producto.id)["en_camino"]) == ("disponible", None)
    otro_id = _mandar(producto.id, 120).json()["envio"]["id"]  # ya no hay ninguno en camino: puede mandar otro
    tarde = _confirmar_envio(envio_id, 50, declarada=50)
    assert (tarde.status_code, tarde.json()["detail"]) == (400, "El agricultor ya no manda este envío. Actualiza la lista.")
    assert [e.estado for e in _envios(producto.id)] == ["anulado", "en_camino"]
    _cadena(monkeypatch)
    assert _confirmar_envio(otro_id, 120).json()["producto"]["stock"] == 720


def test_bajar_a_cero_lo_unico_que_vendia_lo_saca_del_catalogo(monkeypatch):
    productor_id = uuid.uuid4()
    borrador = _borrador_listo(productor_id, stock=600)
    _soy_productor(monkeypatch, productor_id)
    assert client.patch(f"/productos/{borrador.id}/publicar", headers=AUTH).status_code == 200
    [envio] = _envios(borrador.id)
    compradores = {_reservar(borrador.id), _reservar(borrador.id)}
    db = main.SessionLocal()
    try:  # otro que ya no espera: su aviso salió con una llegada
        db.add(main.models.Reserva(producto_id=borrador.id, comprador_id=uuid.uuid4(), avisada_en=main.datetime.utcnow()))
        db.commit()
    finally:
        db.close()
    _soy_productor(monkeypatch, productor_id)

    for _ in range(2):  # la segunda es la misma orden repetida: contesta igual y no avisa de nuevo
        resp = _bajar(envio.id, 0)
        assert (resp.status_code, resp.json()["envio"]["estado"], resp.json()["resumen"]["disponible"]) == (200, "anulado", 1000)
    fila = _fila(borrador.id)
    assert (fila.estado, fila.stock, fila.cantidad_publicada, fila.fecha_publicacion) == ("borrador", 0, None, None)
    assert str(borrador.id) not in {p["id"] for p in client.get("/productos").json()}
    assert _bajar(envio.id, 5).status_code == 409
    sin_envio = _eventos("reserva_sin_envio", borrador.id)
    assert {e["usuario_id"] for e in sin_envio} == compradores and len(sin_envio) == 2
    assert sin_envio[0]["nombre_producto"] == "Papa amarilla QA"
    assert len(_eventos("envio_almacen_bajado", envio.id)) == 1
    _como("comprador")
    assert client.get(f"/productos/{borrador.id}").status_code == 404

    # Lo puede publicar otra vez, y quienes lo habían reservado se enteran cuando llegue.
    _soy_productor(monkeypatch, productor_id)
    assert client.patch(f"/productos/{borrador.id}", json={"stock": 200}, headers=AUTH).status_code == 200
    assert client.patch(f"/productos/{borrador.id}/publicar", headers=AUTH).status_code == 200
    assert _resumen(borrador.id)["disponible"] == 800
    _cadena(monkeypatch)
    assert _confirmar_envio(_envios(borrador.id)[-1].id, 200).status_code == 200
    assert {e["usuario_id"] for e in _eventos("producto_disponible", borrador.id)} == compradores


@pytest.mark.parametrize("abierta, ofrece, vendido, estado", [
    (True, 100, 0, "disponible"),   # sigue a la venta con lo que entrega él
    (True, 100, 100, "disponible"),  # ya vendió todo lo que entregaba: queda agotado, no desaparece
    (False, 100, 30, "disponible"),
    (False, 100, 0, "borrador"),    # nadie ve la oferta y nunca vendió nada: vuelve a ser un borrador, con su oferta
])
def test_bajar_a_cero_con_lo_que_entrega_el(monkeypatch, abierta, ofrece, vendido, estado):
    productor_id = uuid.uuid4()
    producto, envio_id = _viajando(productor_id)
    _con_oferta(producto, ofrece)
    _abrir_venta_directa(monkeypatch)
    if vendido:
        assert _descontar([(producto.id, vendido)], origen="directo").status_code == 200
    if not abierta:
        _cerrar_venta_directa(monkeypatch)
    _soy_productor(monkeypatch, productor_id)

    assert _bajar(envio_id, 0).status_code == 200

    fila, oferta = _fila(producto.id), _oferta(producto.id)
    assert (fila.estado, fila.stock, oferta.stock, oferta.asignada) == (estado, 0, ofrece - vendido, ofrece)
    assert _resumen(producto.id)["disponible"] == 900
    en_el_catalogo = {p["id"]: p for p in client.get("/productos").json()}.get(str(producto.id))
    assert (en_el_catalogo is not None) == (estado == "disponible")
    if abierta and vendido < ofrece:
        assert en_el_catalogo["oferta_directa"] == {"stock": ofrece}


def test_antes_de_bajar_sabe_cuanto_le_reservaron(monkeypatch):
    productor_id = uuid.uuid4()
    producto, envio_id = _viajando(productor_id)
    sin_reservas, _ = _viajando(productor_id)
    db = main.SessionLocal()
    try:
        db.add(main.models.UnidadAlternativa(producto_id=producto.id, unidad="saco", precio=90, factor_a_base=50))
        db.commit()
    finally:
        db.close()
    _reservar(producto.id, cantidad=2, unidad="saco")
    _reservar(producto.id, cantidad=30.5, unidad="kg")
    _reservar(producto.id)  # sin decir cuánto
    _soy_productor(monkeypatch, productor_id)

    mios = {p["id"]: p["fuera"]["envio_en_camino"] for p in client.get("/productos/mios", headers=AUTH).json()}
    assert mios[str(producto.id)]["reservado"] == {"personas": 3, "cantidad": 130.5}
    assert mios[str(sin_reservas.id)]["reservado"] == {"personas": 0, "cantidad": 0}
    # Una reserva no aparta stock: se puede bajar a menos.
    assert _bajar(envio_id, 100).json()["resumen"]["envio_en_camino"]["reservado"] == {"personas": 3, "cantidad": 130.5}


def test_un_producto_de_antes_tambien_se_baja(monkeypatch):
    # Los publicados antes de guardar lo cosechado salieron con toda su cosecha: lo que declararon es lo que cosecharon.
    productor_id = uuid.uuid4()
    producto, envio_id = _viajando(productor_id, cantidad_cosechada=None, cantidad_publicada=None)
    _soy_productor(monkeypatch, productor_id)
    assert _resumen(producto.id)["disponible"] == 0
    assert _bajar(envio_id, 500).json()["resumen"]["disponible"] == 100
    assert _bajar(envio_id, 420).json()["resumen"]["disponible"] == 180
    assert _fila(producto.id).cantidad_cosechada == 600


def test_solo_se_baja_y_solo_lo_suyo(monkeypatch):
    productor_id = uuid.uuid4()
    producto, envio_id = _viajando(productor_id)
    servicios = _soy_productor(monkeypatch, productor_id)
    de_mas = _bajar(envio_id, 601)
    assert de_mas.status_code == 422 and "Solo puedes bajar lo que mandas (ahora, 600 kg)" in de_mas.json()["detail"]
    assert _bajar(envio_id, 600).status_code == 200  # ya son 600: no cambia nada, ni hace falta preguntar
    assert _bajar(envio_id, -1).status_code == 422
    assert _bajar(uuid.uuid4(), 10).status_code == 404
    assert servicios.preguntas_a_transporte == []
    _soy_productor(monkeypatch, uuid.uuid4())
    assert _bajar(envio_id, 10).status_code == 403
    for rol in ("comprador", "admin", "repartidor"):
        _como(rol)
        assert _bajar(envio_id, 10).status_code == 403
    [envio] = _envios(producto.id)
    assert (envio.cantidad, envio.cantidad_inicial, envio.bajado_en) == (600, None, None)
    assert _eventos("envio_almacen_bajado", envio_id) == []


@pytest.mark.parametrize("recojo, codigo, mensaje", [
    (True, 409, "ya tiene cómo llegar al almacén"), (None, 503, "No pudimos comprobar si ya recogen tu cosecha")])
def test_si_ya_tiene_recojo_la_orden_es_de_transporte(monkeypatch, recojo, codigo, mensaje):
    productor_id = uuid.uuid4()
    producto, envio_id = _viajando(productor_id)
    servicios = _soy_productor(monkeypatch, productor_id)
    servicios.recojo = recojo
    resp = _bajar(envio_id, 0)
    assert resp.status_code == codigo and mensaje in resp.json()["detail"]
    assert (_envios(producto.id)[0].cantidad, _fila(producto.id).estado) == (600, "en_transito")
    assert _eventos("envio_almacen_bajado", envio_id) == []


def test_si_llega_mientras_se_le_pregunta_a_transporte_ya_no_se_baja(monkeypatch):
    productor_id = uuid.uuid4()
    producto, envio_id = _viajando(productor_id)
    _cadena(monkeypatch)
    servicios = _soy_productor(monkeypatch, productor_id)

    def llega():  # y sin filas tomadas: si no, la llegada se quedaría esperando
        assert _confirmar_envio(envio_id, 600).status_code == 200
        _como("productor")

    servicios.mientras_pregunta = llega
    assert _bajar(envio_id, 100).status_code == 409
    assert (_envios(producto.id)[0].cantidad, _fila(producto.id).stock) == (600, 600)


def test_lo_que_baja_transporte_lo_sigue_el_envio_y_nunca_sube(monkeypatch):
    productor_id = uuid.uuid4()
    producto, envio_id = _viajando(productor_id)
    vaciadas = _cache_vaciada(monkeypatch)
    for cantidad, queda in ((450, 450), (450, 450), (500, 450), (300, 300)):  # repetido y atrasado, no cambian nada
        _transporte_bajo(envio_id, cantidad)
        assert (_envios(producto.id)[0].cantidad, _en_el_catalogo(producto.id)["en_camino"]) == (queda, queda)
    assert vaciadas == [(main.cache.CLAVE_CATALOGO, main.cache.clave_detalle(str(producto.id)))] * 2
    assert _envios(producto.id)[0].cantidad_inicial == 600
    _soy_productor(monkeypatch, productor_id)
    assert _resumen(producto.id)["disponible"] == 700
    assert _eventos("envio_almacen_bajado", envio_id) == []  # Transporte ya lo sabe: no se le contesta

    _transporte_bajo(envio_id, 0)
    assert (_envios(producto.id)[0].estado, _fila(producto.id).estado) == ("anulado", "borrador")
    _transporte_bajo(envio_id, 0)
    _transporte_bajo(uuid.uuid4(), 10)  # de un envío que no existe
    _llega_de_transporte(evento="envio_actualizado", pedido_id=str(uuid.uuid4()), estado="entregado")  # no es para él


def test_lo_que_baja_transporte_despues_de_llegar_no_cambia_nada(monkeypatch):
    producto, envio_id = _viajando(uuid.uuid4())
    _cadena(monkeypatch)
    assert _confirmar_envio(envio_id, 590).status_code == 200
    for cantidad in (300, 0):
        _transporte_bajo(envio_id, cantidad)
    [envio] = _envios(producto.id)
    assert (envio.estado, envio.cantidad, envio.cantidad_recibida, _fila(producto.id).stock) == ("recibido", 600, 590, 590)


def test_bajar_y_confirmar_la_llegada_a_la_vez_se_turnan(monkeypatch):
    producto, envio_id = _viajando(uuid.uuid4())
    cadena = _cadena(monkeypatch)
    hilos = []

    def con_las_filas_tomadas(url, **kwargs):  # el admin está confirmando: ahí llega lo que bajó Transporte
        hilo = threading.Thread(target=_transporte_bajo, args=(envio_id, 300))
        hilo.start()
        hilo.join(0.7)
        assert hilo.is_alive()
        hilos.append(hilo)
        return cadena(url, **kwargs)

    monkeypatch.setattr(main.httpx, "post", con_las_filas_tomadas)
    assert _confirmar_envio(envio_id, 580).status_code == 200
    hilos[0].join(10)
    [envio] = _envios(producto.id)
    assert (envio.estado, envio.cantidad, envio.cantidad_recibida, _fila(producto.id).stock) == ("recibido", 600, 580, 580)


def test_el_admin_ve_cada_envio_con_su_producto_y_las_reservas_que_esperan(monkeypatch):
    """La lista del almacén va por envío: también muestra el segundo de un producto que ya está a la venta."""
    productor_id = uuid.uuid4()
    registro = uuid.uuid4()
    producto = _producto(productor_id=productor_id, stock=0, registro_produccion_id=registro)
    _soy_productor(monkeypatch, productor_id)
    envio_id = _mandar(producto.id, 80).json()["envio"]["id"]
    for _ in range(2):
        _como("comprador")
        assert client.post(f"/productos/{producto.id}/reservar", headers=AUTH).status_code == 200
    db = main.SessionLocal()
    try:  # a esta ya se le avisó de una llegada anterior: no espera
        db.add(main.models.Reserva(producto_id=producto.id, comprador_id=uuid.uuid4(), avisada_en=main.datetime.utcnow()))
        db.commit()
    finally:
        db.close()

    _como("admin")
    [envio] = [e for e in client.get("/productos/envios-almacen", headers=AUTH).json() if e["id"] == envio_id]
    assert (envio["producto_id"], envio["producto_nombre"], envio["productor_nombre"], envio["categoria"],
            float(envio["precio"]), envio["registro_produccion_id"], envio["reservas"]) == (
        str(producto.id), "Papa amarilla QA", "Productor QA", "tuberculo", 2.0, str(registro), 2)


def test_la_llegada_por_producto_recibe_el_envio_que_viene_en_camino(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    sin_envio = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    assert _mandar(producto.id, 50).status_code == 200
    _cadena(monkeypatch)
    _como("admin")

    def confirmar(producto_id, recibida, declarada):
        return client.patch(f"/productos/{producto_id}/confirmar-llegada-almacen", headers=AUTH,
                            json={"cantidad_recibida": recibida, "cantidad_declarada": declarada})

    cambio = confirmar(producto.id, 50, 60)
    assert cambio.status_code == 409 and "ahora son 50 kg, no 60" in cambio.json()["detail"]
    resp = confirmar(producto.id, 50, 50)
    assert resp.status_code == 200, resp.text
    assert _fila(producto.id).stock == 650
    nada = confirmar(sin_envio.id, 1, 1)
    assert nada.status_code == 400 and nada.json()["detail"] == "Este producto no está en tránsito hacia el almacén"


# ---------------------------------------------------------------- bajarlo y recibirlo, a la vez
# La merma se sella en la cadena contra lo declarado. Si el agricultor acaba de bajarlo, lo que no mandó no es merma.

def _sigue_en_camino(producto, cadena, cantidad):
    """No se selló ni se recibió nada, y el envío manda `cantidad`."""
    [envio] = _envios(producto.id)
    return (cadena.llamadas, envio.estado, envio.cantidad, envio.cantidad_recibida) == ([], "en_camino", cantidad, None)


def test_la_llegada_se_rechaza_si_cambio_lo_que_vio_el_admin(monkeypatch):
    producto, envio_id = _viajando(uuid.uuid4())
    servicios = _soy_productor(monkeypatch, producto.productor_id)
    cadena = _cadena(monkeypatch)
    _transporte_bajo(envio_id, 500)  # con su pantalla abierta, donde todavía dice 600

    resp = _confirmar_envio(envio_id, 500, declarada=600)
    assert (resp.status_code, resp.json()["detail"]) == (
        409, "El agricultor cambió lo que manda: ahora son 500 kg, no 600. Revisa cuánto llegó y confírmalo de nuevo.")
    assert _confirmar_envio(envio_id, 501).status_code == 422
    assert client.patch(f"/productos/envios-almacen/{envio_id}/confirmar-llegada", json={"cantidad_recibida": 500},
                        headers=AUTH).status_code == 422  # sin decir qué vio, tampoco
    assert _confirmar_envio(uuid.uuid4(), 1, declarada=1).status_code == 404
    assert _sigue_en_camino(producto, cadena, 500) and servicios.pesajes == []

    assert _confirmar_envio(envio_id, 500).status_code == 200
    assert "la cantidad completa declarada" in cadena.llamadas[0][1]["datos"] and servicios.pesajes == [envio_id]


@pytest.mark.parametrize("manda, codigo, queda", [
    (600, 200, (600, "recibido")),
    (None, 200, (600, "recibido")),  # no tiene recojo
    (700, 200, (600, "recibido")),   # Productos lo bajó solo, y allá todavía no lo saben: vale lo de aquí
    (500, 409, (500, "en_camino")),  # lo acaba de bajar: el aviso viene en camino
    (0, 400, (0, "anulado")),
])
def test_antes_de_sellar_se_pregunta_cuanto_manda_ahora(monkeypatch, manda, codigo, queda):
    producto, envio_id = _viajando(uuid.uuid4())
    servicios = _soy_productor(monkeypatch, producto.productor_id)
    servicios.pesa = _Respuesta(200, {"cantidad": manda})
    cadena = _cadena(monkeypatch)
    vaciadas = _cache_vaciada(monkeypatch)

    resp = _confirmar_envio(envio_id, 500)

    assert resp.status_code == codigo, resp.text
    [envio] = _envios(producto.id)
    assert (envio.cantidad, envio.estado) == queda and servicios.pesajes == [envio_id]
    assert vaciadas == [(main.cache.CLAVE_CATALOGO, main.cache.clave_detalle(str(producto.id)))]  # el catálogo, al día
    if codigo == 200:
        assert "100 kg menos de las 600 declaradas" in cadena.llamadas[0][1]["datos"]
        return
    assert cadena.llamadas == [] and _eventos("llegada_almacen", envio_id) == []
    _transporte_bajo(envio_id, manda)  # llega por fin el aviso: ya estaba hecho
    assert (_envios(producto.id)[0].cantidad, _envios(producto.id)[0].cantidad_inicial) == (manda, 600)
    if manda:  # y el admin confirma con lo que ve ahora: no hay merma
        servicios.pesa = _Respuesta(200, {"cantidad": manda})
        assert _confirmar_envio(envio_id, 500).status_code == 200
        assert "la cantidad completa declarada" in cadena.llamadas[0][1]["datos"]


@pytest.mark.parametrize("pesa", [None, 500, 403])
def test_si_transporte_no_contesta_cuanto_manda_no_se_sella_nada(monkeypatch, pesa):
    producto, envio_id = _viajando(uuid.uuid4())
    servicios = _soy_productor(monkeypatch, producto.productor_id)
    servicios.pesa = pesa and _Respuesta(pesa, {})
    cadena = _cadena(monkeypatch)
    resp = _confirmar_envio(envio_id, 600)
    assert (resp.status_code, resp.json()["detail"]) == (
        503, "No pudimos comprobar si el agricultor bajó lo que manda. El envío sigue en tránsito: intenta de nuevo en un momento.")
    assert _sigue_en_camino(producto, cadena, 600)


def test_si_lo_baja_mientras_se_le_pregunta_a_transporte_no_se_sella(monkeypatch):
    """Sin recojo lo baja Productos. Mientras se espera a Transporte no hay filas tomadas: el agricultor no se queda esperando."""
    producto, envio_id = _viajando(uuid.uuid4())
    servicios = _soy_productor(monkeypatch, producto.productor_id)
    cadena = _cadena(monkeypatch)

    def justo_lo_baja():
        _como("productor")
        assert _bajar(envio_id, 450).status_code == 200

    servicios.mientras_pesa = justo_lo_baja
    resp = _confirmar_envio(envio_id, 450)
    assert resp.status_code == 409 and "ahora son 450 kg, no 600" in resp.json()["detail"]
    assert _sigue_en_camino(producto, cadena, 450)


def _lo_que_viaja(producto_id):
    return client.get(f"/productos/{producto_id}/envio-en-camino", headers=AUTH)


@pytest.mark.parametrize("primero", [True, False], ids=["el primer envío", "un «Mandar al almacén»"])
def test_si_la_cadena_la_sello_y_no_alcanzo_a_contestar_vale_lo_sellado(monkeypatch, primero):
    """Certificación selló la llegada, pero su respuesta se perdió: aquí el envío sigue en camino. Si el agricultor pudiera
    bajarlo a lo que llegó, la cadena se quedaría con una merma que no hubo; y el admin no puede confirmar otra cosa."""
    productor_id = uuid.uuid4()
    _soy_productor(monkeypatch, productor_id)
    if primero:
        producto = _borrador_listo(productor_id, 80)
        cadena = _cadena(monkeypatch)
        assert client.patch(f"/productos/{producto.id}/publicar", headers=AUTH).status_code == 200
        [envio] = _envios(producto.id)
        envio_id, habia = str(envio.id), 0
    else:
        producto, habia = _producto(productor_id=productor_id), 600
        cadena = _cadena(monkeypatch)
        envio_id = _mandar(producto.id, 80).json()["envio"]["id"]

    cadena.sella_sin_contestar = True
    assert _confirmar_envio(envio_id, 75).status_code == 503
    [(de_la_llegada, sellado)] = [(c, b["datos"]) for c, b in cadena.bloques.items() if c[1] == "llegada_almacen"]
    _como("productor")
    baja = _bajar(envio_id, 75)
    assert (baja.status_code, baja.json()["detail"]) == (
        409, "El almacén ya recibió este envío y lo está registrando: ya no puedes cambiar lo que mandas.")
    db = main.SessionLocal()
    try:  # Transporte pudo aceptarla justo antes: su aviso tampoco lo cambia
        main.envios_almacen.seguir_a_transporte(db, uuid.UUID(envio_id), 75)
    finally:
        db.close()
    assert [(e.estado, e.cantidad) for e in _envios(producto.id)] == [("en_camino", 80)]

    cadena.sella_sin_contestar = False
    otra_cosa = _confirmar_envio(envio_id, 80)
    assert otra_cosa.status_code == 409 and f"«{sellado}»" in otra_cosa.json()["detail"]
    assert [(e.estado, e.cantidad) for e in _envios(producto.id)] == [("en_camino", 80)]
    assert _eventos("llegada_almacen", producto.id) == []
    assert _confirmar_envio(envio_id, 75).status_code == 200
    [envio] = _envios(producto.id)
    assert (envio.estado, envio.cantidad, envio.cantidad_recibida, _fila(producto.id).stock) == ("recibido", 80, 75, habia + 75)
    assert cadena.bloques[de_la_llegada]["datos"] == sellado
    assert [(e["cantidad"], e["cantidad_recibida"]) for e in _eventos("llegada_almacen", producto.id)] == [(80, 75)]


def test_transporte_pregunta_que_viaja_con_el_token_del_agricultor(monkeypatch):
    """De aquí salen el peso y el costo del recojo: es lo que manda, no lo que ya hay en el almacén."""
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id, unidad_medida="arroba", equivalencia_kg=11.5)
    _soy_productor(monkeypatch, productor_id)
    nada = _lo_que_viaja(producto.id)
    assert nada.status_code == 409 and nada.json()["detail"] == "No tienes nada de esta cosecha en camino al almacén."

    envio_id = _mandar(producto.id, 80).json()["envio"]["id"]
    viaja = _lo_que_viaja(producto.id)
    assert viaja.status_code == 200, viaja.text
    assert viaja.json() == {"envio_almacen_id": envio_id, "cantidad": 80, "producto_id": str(producto.id),
                            "nombre": "Papa amarilla QA", "productor_id": str(productor_id),
                            "productor_nombre": "Productor QA", "unidad_medida": "arroba", "equivalencia_kg": 11.5,
                            "unidades_alternativas": []}

    _soy_productor(monkeypatch, uuid.uuid4())  # otro agricultor
    assert _lo_que_viaja(producto.id).status_code == 403
    assert _lo_que_viaja(uuid.uuid4()).status_code == 404
    _como("comprador")
    assert _lo_que_viaja(producto.id).status_code == 403


def test_lo_que_viaja_de_un_producto_en_transito_sin_su_envio(monkeypatch):
    # Cargado directo en la base: su fila de envío la crea la llegada (ver confirmar_llegada_almacen).
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id, estado="en_transito", stock=600)
    _soy_productor(monkeypatch, productor_id)
    viaja = _lo_que_viaja(producto.id).json()
    assert (viaja["envio_almacen_id"], viaja["cantidad"]) == (None, 600)


# ---------------------------------------------------------------- reservas de lo que viaja

def test_se_reserva_lo_que_viaja_solo_con_el_almacen_en_cero(monkeypatch):
    productor_id = uuid.uuid4()
    con_stock = _producto(productor_id=productor_id)
    agotado = _producto(productor_id=productor_id, stock=0)
    _soy_productor(monkeypatch, productor_id)
    assert _mandar(con_stock.id, 80).status_code == 200
    envio_id = _mandar(agotado.id, 80).json()["envio"]["id"]
    _cadena(monkeypatch)
    comprador = _como("comprador")
    reservar = lambda producto_id, **cuerpo: client.post(  # noqa: E731
        f"/productos/{producto_id}/reservar", json=cuerpo or None, headers=AUTH)

    con_almacen = reservar(con_stock.id)
    assert con_almacen.status_code == 400 and "cómpralo directamente" in con_almacen.json()["detail"]
    assert reservar(agotado.id, cantidad=50).status_code == 200
    assert reservar(agotado.id).json()["detail"] == "Ya reservaste este producto"
    _como("comprador")
    de_mas = reservar(agotado.id, cantidad=90)
    assert de_mas.status_code == 422 and de_mas.json()["detail"] == "Solo vienen 80 kg: reserva una cantidad menor."

    assert _confirmar_envio(envio_id, 80).status_code == 200
    avisos = _eventos("producto_disponible", agotado.id)
    assert [a["usuario_id"] for a in avisos] == [comprador]
    _como("comprador", comprador)
    assert str(agotado.id) not in client.get("/productos/mis-reservas", headers=AUTH).json()["productos"]

    # Se vende todo otra vez y viene otro envío: vuelve a reservar con la misma fila, y el aviso es solo para él.
    assert _descontar([(agotado.id, 80)]).status_code == 200
    _soy_productor(monkeypatch, productor_id)
    otro_envio = _mandar(agotado.id, 30).json()["envio"]["id"]
    _como("comprador", comprador)
    assert reservar(agotado.id, cantidad=30).status_code == 200
    assert str(agotado.id) in client.get("/productos/mis-reservas", headers=AUTH).json()["productos"]
    assert _confirmar_envio(otro_envio, 30).status_code == 200
    assert len(_eventos("producto_disponible", agotado.id)) == 2
    assert len(_leer(main.models.Reserva, main.models.Reserva.producto_id == agotado.id, todas=True)) == 1


# ---------------------------------------------------------------- el sello de la oferta en la cadena

def test_la_oferta_se_sella_recien_cuando_sale_a_la_venta_y_se_reintenta(monkeypatch):
    productor_id = uuid.uuid4()
    producto = _producto(productor_id=productor_id)
    _soy_productor(monkeypatch, productor_id)
    cadena = _cadena(monkeypatch)
    _con_oferta(producto, 50)  # con la venta directa cerrada: no se sella
    db = main.SessionLocal()
    try:
        assert ofertas.sellar_las_que_faltan(db) == 0
        _abrir_venta_directa(monkeypatch)
        _cadena(monkeypatch, rota=True)
        assert ofertas.sellar(db, _oferta(producto.id).id) is False  # Certificación no responde: queda para después
        assert _oferta(producto.id).sellado_en is None
        cadena = _cadena(monkeypatch)
        assert ofertas.sellar(db, _oferta(producto.id).id) is True
        assert ofertas.sellar(db, _oferta(producto.id).id) is False  # ya sellada
    finally:
        db.close()
    assert len(cadena.de("venta_directa")) == 1
    assert _oferta(producto.id).sellado_en is not None


def test_dos_pasadas_a_la_vez_sellan_cada_oferta_una_sola_vez(monkeypatch):
    """Productos corre en 3 réplicas y cada una tiene el hilo: dos pasadas al mismo tiempo dejan un bloque por oferta y
    la marcan sellada una sola vez."""
    productor_id = uuid.uuid4()
    productos = [_producto(productor_id=productor_id) for _ in range(6)]
    for producto in productos:
        _con_oferta(producto, 10)  # sin sellar
    _abrir_venta_directa(monkeypatch)
    cadena = _cadena(monkeypatch)
    salida = threading.Barrier(2)
    selladas, errores = [], []

    def pasada():
        db = main.SessionLocal()
        try:
            salida.wait()
            selladas.append(ofertas.sellar_las_que_faltan(db))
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
    for producto in productos:
        assert _oferta(producto.id).sellado_en is not None
        bloques = {cuerpo["referencia"] for _, cuerpo in cadena.de("venta_directa", producto.id)}
        assert bloques == {str(_oferta(producto.id).id)}
    # Cada oferta la marca una sola pasada (las de otras pruebas que estuvieran pendientes también cuentan).
    assert sum(selladas) >= len(productos)
    assert sum(selladas) == len({c["referencia"] for _, c in cadena.de("venta_directa")})


# ---------------------------------------------------------------- migraciones

def test_la_migracion_crea_el_envio_de_los_que_ya_viajaban_una_sola_vez():
    viajando = _producto(estado="en_transito", stock=70)
    a_la_venta = _producto()

    migraciones.crear_envios_de_los_que_viajan(main.engine)
    migraciones.crear_envios_de_los_que_viajan(main.engine)

    [envio] = _envios(viajando.id)
    assert (envio.cantidad, envio.al_publicar, envio.estado) == (70, True, "en_camino")
    assert _envios(a_la_venta.id) == []


def test_la_migracion_da_por_avisadas_las_reservas_de_lo_que_ya_llego():
    llego, viajando, ya_no_viene = _producto(), _producto(estado="en_transito"), _producto(stock=0)
    db = main.SessionLocal()
    try:
        for producto in (llego, viajando, ya_no_viene):
            db.add(main.models.Reserva(producto_id=producto.id, comprador_id=uuid.uuid4()))
        db.add(main.models.EnvioAlmacen(producto_id=ya_no_viene.id, productor_id=ya_no_viene.productor_id, cantidad=0,
                                        estado="anulado"))
        db.commit()
    finally:
        db.close()

    migraciones.marcar_reservas_ya_avisadas(main.engine)

    def avisada(producto):
        [reserva] = _leer(main.models.Reserva, main.models.Reserva.producto_id == producto.id, todas=True)
        return reserva.avisada_en is not None

    assert (avisada(llego), avisada(viajando), avisada(ya_no_viene)) == (True, False, False)
