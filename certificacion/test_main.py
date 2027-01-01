"""
Tests de POST /certificacion/{producto_id}/cosecha-aprobada — el endpoint interno que Productores
llama al completar una cosecha (cosecha_registrada) y al registrar una ya cosechada, «Ya coseché»
(cosecha_sin_siembra), con la evidencia en origen.

Cubre:
- sin secreto / con secreto incorrecto -> 403 (y falla cerrado si el secreto no está configurado)
- crea el bloque con el texto de la evidencia y la foto; la cadena resultante verifica como íntegra
- la foto queda fuera del hash: lo que la sella es su huella, dentro del texto
- ya no crea certificado_productor (el rol Verificador se retiró); los que ya existen se siguen mostrando
- idempotente: repetir la llamada no duplica el bloque
- la cadena no puede bifurcarse: un índice único por producto, reintento cuando otro proceso ocupó
  el índice y migración que lo agrega a una base ya creada
- POST /certificacion/{id}/eventos ya no existe: nadie puede agregar bloques a la cadena de un
  producto por la API pública (solo entran por los endpoints internos con secreto)

Requiere Postgres real (tipos UUID + create_all al importar main), igual que el resto de servicios.
"""
import threading
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

import main
import logica_cadena
import migraciones
from logica_cadena import verificar_cadena
from comun.auth import verificar_token

client = TestClient(main.app)
SECRETO = "secreto-de-prueba"


def _url(producto_id):
    return f"/certificacion/{producto_id}/cosecha-aprobada"


FOTO_URL = "http://localhost:9000/cosechas-evidencias/foto.jpg"


def _cuerpo(foto_url=FOTO_URL):
    return {
        "datos_cosecha": "45.5 kg de Papa Nativa cosechados en chacra CH-01. Foto de la cosecha (SHA-256 " + "a" * 64 + ").",
        "foto_url": foto_url,
    }


def _con_secreto(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTORES_A_CERTIFICACION_SECRETO", SECRETO)


def _bloques(producto_id):
    db = main.SessionLocal()
    try:
        return db.query(main.models.Bloque).filter(
            main.models.Bloque.producto_id == producto_id
        ).order_by(main.models.Bloque.indice).all()
    finally:
        db.close()


def test_sin_secreto_falla_403(monkeypatch):
    _con_secreto(monkeypatch)
    resp = client.post(_url(str(uuid.uuid4())), json=_cuerpo())
    assert resp.status_code == 403


def test_con_secreto_incorrecto_falla_403(monkeypatch):
    _con_secreto(monkeypatch)
    resp = client.post(_url(str(uuid.uuid4())), json=_cuerpo(), headers={"X-Servicio-Secreto": "otro"})
    assert resp.status_code == 403


def test_si_el_secreto_no_esta_configurado_rechaza_todo(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTORES_A_CERTIFICACION_SECRETO", None)
    # Sin el guard "not SECRETO", None == None dejaría pasar esta llamada.
    resp = client.post(_url(str(uuid.uuid4())), json=_cuerpo())
    assert resp.status_code == 403


def test_crea_el_bloque_de_la_cosecha_con_su_foto_y_la_cadena_es_integra(monkeypatch):
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())

    resp = client.post(_url(producto_id), json=_cuerpo(), headers={"X-Servicio-Secreto": SECRETO})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"creados": 1, "total_bloques": 1, "evento": "cosecha_registrada"}
    bloques = _bloques(producto_id)
    assert [b.evento for b in bloques] == ["cosecha_registrada"]  # ya no hay certificado_productor
    assert bloques[0].foto_url == FOTO_URL and "SHA-256" in bloques[0].datos
    assert bloques[0].verificador_id is None
    db = main.SessionLocal()
    try:
        assert verificar_cadena(db, producto_id)["valido"] is True
    finally:
        db.close()
    historial = client.get(f"/certificacion/{producto_id}/historial").json()
    assert historial[0]["foto_url"] == FOTO_URL


def test_la_foto_no_entra_en_el_hash_pero_su_huella_si(monkeypatch):
    """Cambiar el enlace de la foto no rompe la cadena (no está en el hash); cambiar el texto, donde va la huella, sí."""
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())
    client.post(_url(producto_id), json=_cuerpo(), headers={"X-Servicio-Secreto": SECRETO})

    db = main.SessionLocal()
    try:
        bloque = db.query(main.models.Bloque).filter(main.models.Bloque.producto_id == producto_id).one()
        bloque.foto_url = "http://localhost:9000/cosechas-evidencias/otra.jpg"
        db.commit()
        assert verificar_cadena(db, producto_id)["valido"] is True
        bloque.datos = bloque.datos.replace("a" * 64, "b" * 64)
        db.commit()
        assert verificar_cadena(db, producto_id)["valido"] is False
    finally:
        db.close()


def test_sin_foto_el_bloque_se_crea_igual(monkeypatch):
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())

    resp = client.post(_url(producto_id), json=_cuerpo(foto_url=None), headers={"X-Servicio-Secreto": SECRETO})

    assert resp.status_code == 200, resp.text
    assert _bloques(producto_id)[0].foto_url is None


def test_rechaza_una_url_de_foto_que_no_es_web_o_es_enorme(monkeypatch):
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())
    for foto_url in ("javascript:alert(1)", "ftp://x/y.jpg", "http://x/" + "a" * main.FOTO_URL_MAXIMO):
        resp = client.post(_url(producto_id), json=_cuerpo(foto_url), headers={"X-Servicio-Secreto": SECRETO})
        assert resp.status_code == 422, (foto_url[:20], resp.text)
    assert _bloques(producto_id) == []


def test_un_cliente_viejo_que_manda_el_verificador_ya_no_crea_su_certificado(monkeypatch):
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())
    cuerpo = {**_cuerpo(), "datos_certificado": "Cosecha revisada y aprobada.", "verificador_usuario_id": str(uuid.uuid4())}

    resp = client.post(_url(producto_id), json=cuerpo, headers={"X-Servicio-Secreto": SECRETO})

    assert resp.status_code == 200, resp.text
    assert [b.evento for b in _bloques(producto_id)] == ["cosecha_registrada"]


def test_un_certificado_de_antes_sigue_mostrando_a_su_verificador():
    producto_id = str(uuid.uuid4())
    db = main.SessionLocal()
    try:
        verificador = main.models.Verificador(usuario_id=uuid.uuid4(), nombre="Ana Verificadora", credencial="COL-1")
        db.add(verificador)
        db.commit()
        main.crear_bloque(db, producto_id, "cosecha_registrada", "45 kg de papa")
        # Histórico: rol verificador retirado el 2026-10-01. crear_bloque ya no recibe verificador_id (los bloques nuevos
        # lo dejan nulo); un certificado de antes se arma como quedó en la base, con la columna puesta.
        certificado = main.crear_bloque(db, producto_id, "certificado_productor", "Cosecha revisada y aprobada.")
        certificado.verificador_id = verificador.id
        db.commit()
    finally:
        db.close()

    historial = client.get(f"/certificacion/{producto_id}/historial").json()

    assert historial[1]["verificador_nombre"] == "Ana Verificadora"
    assert historial[1]["verificador_credencial"] == "COL-1"
    assert historial[0]["verificador_id"] is None and historial[0]["verificador_nombre"] is None
    assert historial[0]["foto_url"] is None and historial[1]["foto_url"] is None
    assert client.get(f"/certificacion/{producto_id}/verificar").json()["valido"] is True  # la cadena sigue íntegra


def test_es_idempotente_no_duplica_bloques(monkeypatch):
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())
    headers = {"X-Servicio-Secreto": SECRETO}

    client.post(_url(producto_id), json=_cuerpo(), headers=headers)
    resp = client.post(_url(producto_id), json=_cuerpo(), headers=headers)

    assert resp.status_code == 200
    assert resp.json() == {"creados": 0, "total_bloques": 1, "evento": "cosecha_registrada"}
    assert len(_bloques(producto_id)) == 1


# ============ «Ya coseché»: una cosecha registrada sin siembra (cosecha_sin_siembra) ============

def _cuerpo_sin_siembra():
    return {
        "evento": "cosecha_sin_siembra",
        "datos_cosecha": "120 kg de Olluco cosechados en chacra CH-01 por QA. Cosecha registrada después de cosechar, sin "
                         "siembra en ChakraShop. Foto de la cosecha (SHA-256 " + "b" * 64 + ").",
        "foto_url": FOTO_URL,
    }


def test_ya_coseche_sella_su_propio_tipo_de_evento_con_su_foto_y_entra_en_el_hash(monkeypatch):
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())

    resp = client.post(_url(producto_id), json=_cuerpo_sin_siembra(), headers={"X-Servicio-Secreto": SECRETO})

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"creados": 1, "total_bloques": 1, "evento": "cosecha_sin_siembra"}
    bloques = _bloques(producto_id)
    assert [b.evento for b in bloques] == ["cosecha_sin_siembra"]
    assert bloques[0].foto_url == FOTO_URL and "sin siembra en ChakraShop" in bloques[0].datos
    # La verificación pública y el historial del QR lo tratan como a cualquier bloque: de su tipo sale la etiqueta.
    assert client.get(f"/certificacion/{producto_id}/verificar").json()["valido"] is True
    historial = client.get(f"/certificacion/{producto_id}/historial").json()
    assert [(b["evento"], b["foto_url"]) for b in historial] == [("cosecha_sin_siembra", FOTO_URL)]
    # Hacerlo pasar por una cosecha con siembra rompe la cadena: el tipo está sellado.
    db = main.SessionLocal()
    try:
        db.query(main.models.Bloque).filter(main.models.Bloque.producto_id == producto_id).update({"evento": "cosecha_registrada"})
        db.commit()
    finally:
        db.close()
    assert client.get(f"/certificacion/{producto_id}/verificar").json()["valido"] is False


@pytest.mark.parametrize("primero, segundo", [
    (_cuerpo_sin_siembra, _cuerpo_sin_siembra), (_cuerpo_sin_siembra, _cuerpo), (_cuerpo, _cuerpo_sin_siembra),
])
def test_un_producto_tiene_una_sola_cosecha_de_cualquiera_de_los_dos_tipos(monkeypatch, primero, segundo):
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())
    headers = {"X-Servicio-Secreto": SECRETO}
    tipo = primero().get("evento", "cosecha_registrada")

    assert client.post(_url(producto_id), json=primero(), headers=headers).json()["creados"] == 1
    repetida = client.post(_url(producto_id), json=segundo(), headers=headers)

    # Devuelve el tipo que quedó en la cadena, aunque se haya pedido el otro: Productores lo compara con el suyo.
    assert repetida.status_code == 200 and repetida.json() == {"creados": 0, "total_bloques": 1, "evento": tipo}
    assert [b.evento for b in _bloques(producto_id)] == [tipo]


def test_una_cosecha_de_antes_sin_referencia_no_se_sella_otra_vez(monkeypatch):
    """Los bloques de cosecha de antes no llevan referencia: se reconocen por su tipo."""
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())
    db = main.SessionLocal()
    try:
        assert main.crear_bloque(db, producto_id, "cosecha_registrada", "45 kg de papa").referencia is None
    finally:
        db.close()

    resp = client.post(_url(producto_id), json=_cuerpo(), headers={"X-Servicio-Secreto": SECRETO})

    assert resp.json() == {"creados": 0, "total_bloques": 1, "evento": "cosecha_registrada"}


@pytest.mark.parametrize("cuerpo", [_cuerpo, _cuerpo_sin_siembra])
def test_dos_registros_de_la_misma_cosecha_a_la_vez_dejan_un_solo_bloque(monkeypatch, cuerpo):
    """El celular que reintenta mientras el primer envío sigue en curso: los dos llegan a Certificación."""
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())
    respuestas = []
    salida = threading.Barrier(4)

    def sellar():
        salida.wait()
        respuestas.append(client.post(_url(producto_id), json=cuerpo(), headers={"X-Servicio-Secreto": SECRETO}))

    hilos = [threading.Thread(target=sellar) for _ in range(4)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()

    assert [r.status_code for r in respuestas] == [200] * 4, [r.text for r in respuestas]
    assert sorted(r.json()["creados"] for r in respuestas) == [0, 0, 0, 1]
    assert len(_bloques(producto_id)) == 1


def test_el_endpoint_de_la_cosecha_solo_acepta_sus_dos_tipos(monkeypatch):
    _con_secreto(monkeypatch)
    producto_id = str(uuid.uuid4())
    for evento in ("llegada_almacen", "certificado_productor", "cosecha", "", None):
        resp = client.post(_url(producto_id), json={**_cuerpo(), "evento": evento}, headers={"X-Servicio-Secreto": SECRETO})
        assert resp.status_code == 422, (evento, resp.text)
    assert _bloques(producto_id) == []


def test_el_certificado_del_pedido_incluye_un_producto_de_solo_cosecha(monkeypatch):
    """El certificado del pedido toma el último bloque de cada producto, sea del tipo que sea."""
    _con_secreto(monkeypatch)
    monkeypatch.setattr(main, "TRANSPORTE_A_CERTIFICACION_SECRETO", "secreto-de-transporte")
    con_siembra, solo_cosecha = str(uuid.uuid4()), str(uuid.uuid4())
    for producto_id, cuerpo in ((con_siembra, _cuerpo()), (solo_cosecha, _cuerpo_sin_siembra())):
        client.post(_url(producto_id), json=cuerpo, headers={"X-Servicio-Secreto": SECRETO})

    pedido_id = str(uuid.uuid4())
    resp = client.post(f"/certificacion/pedido/{pedido_id}/certificado", json={"productos_ids": [con_siembra, solo_cosecha]},
                       headers={"X-Servicio-Secreto": "secreto-de-transporte"})

    assert resp.status_code == 200, resp.text
    detalle = client.get(f"/certificacion/pedido/{pedido_id}/certificado").json()["detalle"]
    assert detalle == [{"producto_id": p, "hash": _bloques(p)[0].hash_actual} for p in (con_siembra, solo_cosecha)]


def test_la_migracion_de_foto_url_es_idempotente():
    assert migraciones.asegurar_columna_foto_url(main.engine) is True
    assert migraciones.asegurar_columna_foto_url(main.engine) is True


def test_el_endpoint_publico_de_eventos_ya_no_existe():
    """Antes cualquier productor o verificador podía agregar bloques con texto libre a la cadena de
    CUALQUIER producto (existiera o no). Ahora la ruta no existe y no se crea ningún bloque."""
    producto_id = str(uuid.uuid4())
    for cuerpo in (
        {"evento": "cosecha_registrada", "datos": "texto falso", "latitud": "-13.15", "longitud": "-74.22"},
        {"evento": "certificado_productor", "datos": "certificado falso"},
    ):
        resp = client.post(f"/certificacion/{producto_id}/eventos", json=cuerpo, headers={"Authorization": "Bearer x"})
        assert resp.status_code == 404
    assert _bloques(producto_id) == []


# ============ La cadena no se puede bifurcar ============

def _nuevo_bloque_directo(producto_id, indice):
    db = main.SessionLocal()
    try:
        db.add(main.models.Bloque(
            producto_id=producto_id, indice=indice, evento="cosecha_registrada", datos="x",
            hash_anterior="0" * 64, hash_actual="a" * 64,
        ))
        db.commit()
    finally:
        db.close()


def test_la_base_rechaza_dos_bloques_con_el_mismo_indice():
    producto_id = str(uuid.uuid4())
    _nuevo_bloque_directo(producto_id, 0)
    with pytest.raises(IntegrityError):
        _nuevo_bloque_directo(producto_id, 0)
    _nuevo_bloque_directo(str(uuid.uuid4()), 0)  # otro producto puede usar el índice 0
    assert len(_bloques(producto_id)) == 1


def test_crear_bloque_reintenta_si_otro_proceso_ocupo_el_indice(monkeypatch):
    """Simula la carrera: este proceso leyó "la cadena está vacía" pero otro ya escribió el bloque 0."""
    producto_id = str(uuid.uuid4())
    db = main.SessionLocal()
    try:
        logica_cadena.crear_bloque(db, producto_id, "cosecha_registrada", "primero")

        real = logica_cadena._ultimo_bloque
        lecturas = []

        def lectura_vieja_una_vez(sesion, pid):
            lecturas.append(1)
            return None if len(lecturas) == 1 else real(sesion, pid)

        monkeypatch.setattr(logica_cadena, "_ultimo_bloque", lectura_vieja_una_vez)
        nuevo = logica_cadena.crear_bloque(db, producto_id, "certificado_productor", "segundo")
        assert nuevo.indice == 1
        assert len(lecturas) == 2
        assert verificar_cadena(db, producto_id)["valido"] is True
    finally:
        db.close()
    assert sorted(b.indice for b in _bloques(producto_id)) == [0, 1]


def test_crear_bloque_falla_con_409_si_no_logra_un_indice_libre(monkeypatch):
    producto_id = str(uuid.uuid4())
    db = main.SessionLocal()
    try:
        logica_cadena.crear_bloque(db, producto_id, "cosecha_registrada", "primero")
        monkeypatch.setattr(logica_cadena, "_ultimo_bloque", lambda sesion, pid: None)  # siempre lee "vacía"
        with pytest.raises(logica_cadena.HTTPException) as error:
            logica_cadena.crear_bloque(db, producto_id, "certificado_productor", "segundo")
        assert error.value.status_code == 409
    finally:
        db.close()
    assert len(_bloques(producto_id)) == 1  # no quedó nada a medias


def test_escrituras_simultaneas_no_bifurcan_la_cadena():
    producto_id = str(uuid.uuid4())
    errores = []

    def escribir(numero):
        db = main.SessionLocal()
        try:
            main.crear_bloque(db, producto_id, "verificado_punto_venta", f"evento {numero}")
        except Exception as error:  # noqa: BLE001 - se comprueba abajo que no haya ninguno
            errores.append(error)
        finally:
            db.close()

    hilos = [threading.Thread(target=escribir, args=(n,)) for n in range(4)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()

    assert not errores, errores
    assert sorted(b.indice for b in _bloques(producto_id)) == [0, 1, 2, 3]
    db = main.SessionLocal()
    try:
        assert verificar_cadena(db, producto_id)["valido"] is True
    finally:
        db.close()


def _motor_sqlite_con_bloques(filas):
    motor = create_engine("sqlite://")
    with motor.begin() as conexion:
        conexion.execute(text("CREATE TABLE bloques (id INTEGER PRIMARY KEY, producto_id TEXT, indice INTEGER)"))
        for producto_id, indice in filas:
            conexion.execute(text("INSERT INTO bloques (producto_id, indice) VALUES (:p, :i)"), {"p": producto_id, "i": indice})
    return motor


def test_la_migracion_agrega_el_indice_unico_a_una_tabla_existente_y_es_idempotente():
    motor = _motor_sqlite_con_bloques([("p", 0), ("p", 1)])
    assert migraciones.asegurar_indice_unico_de_bloques(motor) is True
    assert migraciones.asegurar_indice_unico_de_bloques(motor) is True
    with pytest.raises(IntegrityError):
        with motor.begin() as conexion:
            conexion.execute(text("INSERT INTO bloques (producto_id, indice) VALUES ('p', 1)"))
    with motor.begin() as conexion:
        conexion.execute(text("INSERT INTO bloques (producto_id, indice) VALUES ('otro', 1)"))  # otro producto: sí


def test_la_migracion_no_tumba_el_arranque_si_ya_hay_bloques_duplicados(caplog):
    motor = _motor_sqlite_con_bloques([("p", 0), ("p", 0)])
    assert migraciones.asegurar_indice_unico_de_bloques(motor) is False
    assert "uq_bloque_producto_indice" in caplog.text


# ============ Los secretos de servicio fallan cerrados ============

def test_los_endpoints_protegidos_por_secreto_rechazan_a_todos_si_el_secreto_no_esta_configurado(monkeypatch):
    """Antes cada guarda hacía `if cabecera != SECRETO`: con la variable de entorno sin definir
    (SECRETO = None) una petición sin cabecera (None) resultaba igual y PASABA. Ahora, sin secreto
    configurado, no pasa nadie; y con uno configurado solo pasa el correcto."""
    import uuid as _uuid
    protegidos = [
        ("POST", f"/certificacion/{_uuid.uuid4()}/llegada-almacen", {"datos": "llegaron 5 kg"}, "PRODUCTOS_A_CERTIFICACION_SECRETO"),
        ("POST", f"/certificacion/{_uuid.uuid4()}/eventos-productos",
         {"evento": "retiro_almacen", "referencia": "r-1", "datos": "volvieron 5 kg"}, "PRODUCTOS_A_CERTIFICACION_SECRETO"),
        ("POST", f"/certificacion/pedido/{_uuid.uuid4()}/certificado", {"productos_ids": []}, "TRANSPORTE_A_CERTIFICACION_SECRETO"),
        ("POST", f"/certificacion/{_uuid.uuid4()}/eventos-internos", {"evento": "verificado_punto_venta"}, "TRANSPORTE_A_CERTIFICACION_SECRETO"),
        ("POST", f"/certificacion/{_uuid.uuid4()}/cosecha-aprobada", {"datos_cosecha": "x"}, "PRODUCTORES_A_CERTIFICACION_SECRETO"),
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



# ============ POST /certificacion/{id}/llegada-almacen (lo llama Productos) ============

SECRETO_PRODUCTOS = "secreto-de-prueba-productos"


def _url_llegada(producto_id):
    return f"/certificacion/{producto_id}/llegada-almacen"


def _con_secreto_de_productos(monkeypatch):
    monkeypatch.setattr(main, "PRODUCTOS_A_CERTIFICACION_SECRETO", SECRETO_PRODUCTOS)


def _sembrar_cadena(producto_id):
    db = main.SessionLocal()
    try:
        main.crear_bloque(db, producto_id, "cosecha_registrada", "45 kg de papa cosechados")
        main.crear_bloque(db, producto_id, "certificado_productor", "revisada por un verificador")
    finally:
        db.close()


def test_la_llegada_sin_secreto_o_con_uno_incorrecto_falla_403_y_no_crea_bloques(monkeypatch):
    _con_secreto_de_productos(monkeypatch)
    producto_id = str(uuid.uuid4())

    assert client.post(_url_llegada(producto_id), json={"datos": "llegaron 5 kg"}).status_code == 403
    assert client.post(
        _url_llegada(producto_id), json={"datos": "llegaron 5 kg"}, headers={"X-Servicio-Secreto": "otro"}
    ).status_code == 403
    # el secreto de Productores o de Transporte tampoco sirve acá: cada par de servicios tiene el suyo
    assert client.post(
        _url_llegada(producto_id), json={"datos": "llegaron 5 kg"}, headers={"X-Servicio-Secreto": SECRETO}
    ).status_code == 403
    assert _bloques(producto_id) == []


def test_la_llegada_se_agrega_al_final_de_la_cadena_y_la_cadena_sigue_integra(monkeypatch):
    _con_secreto_de_productos(monkeypatch)
    producto_id = str(uuid.uuid4())
    _sembrar_cadena(producto_id)

    resp = client.post(
        _url_llegada(producto_id),
        json={"datos": "Llegaron al almacén 48 kg de Papa: 2 kg menos de las 50 declaradas por el productor."},
        headers={"X-Servicio-Secreto": SECRETO_PRODUCTOS},
    )

    assert resp.status_code == 200, resp.text
    assert (resp.json()["creado"], resp.json()["indice"]) == (True, 2)
    bloques = _bloques(producto_id)
    assert [b.evento for b in bloques] == ["cosecha_registrada", "certificado_productor", "llegada_almacen"]
    assert "48 kg" in bloques[2].datos
    assert bloques[2].hash_anterior == bloques[1].hash_actual
    db = main.SessionLocal()
    try:
        assert verificar_cadena(db, producto_id)["valido"] is True
    finally:
        db.close()
    historial = client.get(f"/certificacion/{producto_id}/historial").json()
    assert historial[-1]["evento"] == "llegada_almacen"


def test_la_llegada_es_idempotente_un_reintento_no_duplica_el_bloque(monkeypatch):
    _con_secreto_de_productos(monkeypatch)
    producto_id = str(uuid.uuid4())
    _sembrar_cadena(producto_id)
    headers = {"X-Servicio-Secreto": SECRETO_PRODUCTOS}

    primera = client.post(_url_llegada(producto_id), json={"datos": "llegaron 50 kg"}, headers=headers)
    segunda = client.post(_url_llegada(producto_id), json={"datos": "llegaron 48 kg"}, headers=headers)

    assert primera.json() == {"creado": True, "indice": 2, "datos": "llegaron 50 kg"}
    # Responde con lo que ya dice la cadena: así Productos se entera de que no es lo que quería sellar.
    assert segunda.status_code == 200 and segunda.json() == {"creado": False, "indice": 2, "datos": "llegaron 50 kg"}
    assert len(_bloques(producto_id)) == 3


def test_la_llegada_rechaza_textos_vacios_con_caracteres_nulos_o_enormes(monkeypatch):
    _con_secreto_de_productos(monkeypatch)
    producto_id = str(uuid.uuid4())
    headers = {"X-Servicio-Secreto": SECRETO_PRODUCTOS}

    for datos in ("", "   ", "mal\u0000texto", "x" * (main.DATOS_LLEGADA_MAXIMO + 1)):
        resp = client.post(_url_llegada(producto_id), json={"datos": datos}, headers=headers)
        assert resp.status_code == 422, (datos[:20], resp.text)
    assert _bloques(producto_id) == []


def test_la_llegada_con_un_id_de_producto_mal_formado_falla_422_no_500(monkeypatch):
    _con_secreto_de_productos(monkeypatch)
    resp = client.post(
        _url_llegada("no-es-un-uuid"), json={"datos": "llegaron 5 kg"}, headers={"X-Servicio-Secreto": SECRETO_PRODUCTOS}
    )
    assert resp.status_code == 422




# ============ El perfil del verificador se retiró con el rol (presentación del 2026-10-01) ============

def test_las_rutas_del_perfil_del_verificador_ya_no_existen():
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": str(uuid.uuid4()), "rol": "verificador"}
    try:
        for metodo, ruta, cuerpo in (
            ("POST", "/verificadores", {"nombre": "Ana Pérez"}),
            ("GET", "/verificadores/me", None),
            ("GET", "/verificadores/credencial-asignada", None),
            ("DELETE", f"/verificadores/{uuid.uuid4()}", None),
        ):
            assert client.request(metodo, ruta, json=cuerpo).status_code in (404, 405), ruta
    finally:
        main.app.dependency_overrides.pop(verificar_token, None)


def test_el_qr_abre_la_pagina_verificar_del_frontend(monkeypatch):
    # El QR lleva a /verificar (la ruta de la aplicación de React); los ya impresos con /verificar.html los redirige el
    # frontend. Una barra final en FRONTEND_URL no duplica la barra.
    monkeypatch.setattr(main, "FRONTEND_URL", "http://localhost:8000/")
    assert main.url_de_verificacion("abc") == "http://localhost:8000/verificar?producto_id=abc"
    with TestClient(main.app) as client:
        respuesta = client.get(f"/certificacion/{uuid.uuid4()}/qr")
    assert respuesta.status_code == 200 and respuesta.headers["content-type"] == "image/png"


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


# ============ POST /certificacion/{id}/eventos-productos (lo llama Productos: el retiro entregado) ============

def _url_evento_productos(producto_id):
    return f"/certificacion/{producto_id}/eventos-productos"


def _retiro(referencia, datos="Volvieron al agricultor 50 kg de Papa amarilla desde el almacén el 21/12/2026."):
    return {"evento": "retiro_almacen", "referencia": referencia, "datos": datos}


def test_el_retiro_se_sella_al_final_de_la_cadena_con_su_referencia_dentro_del_hash(monkeypatch):
    _con_secreto_de_productos(monkeypatch)
    producto_id = str(uuid.uuid4())
    _sembrar_cadena(producto_id)
    referencia = str(uuid.uuid4())

    resp = client.post(_url_evento_productos(producto_id), json=_retiro(referencia),
                       headers={"X-Servicio-Secreto": SECRETO_PRODUCTOS})

    assert resp.status_code == 200, resp.text
    assert (resp.json()["creado"], resp.json()["indice"]) == (True, 2)
    bloque = _bloques(producto_id)[2]
    assert (bloque.evento, bloque.referencia) == ("retiro_almacen", referencia)
    db = main.SessionLocal()
    try:
        assert verificar_cadena(db, producto_id)["valido"] is True
    finally:
        db.close()
    # Cualquiera puede recalcular el hash con lo que da el historial público, referencia incluida.
    [publico] = [b for b in client.get(f"/certificacion/{producto_id}/historial").json() if b["indice"] == 2]
    assert publico["referencia"] == referencia
    fecha = str(publico["fecha"]).replace("T", " ")
    assert logica_cadena.calcular_hash(2, producto_id, "retiro_almacen", publico["datos"], fecha,
                                       publico["hash_anterior"], publico["referencia"]) == publico["hash_actual"]
    # Cambiar la referencia de un bloque ya sellado rompe la cadena.
    db = main.SessionLocal()
    try:
        db.query(main.models.Bloque).filter(main.models.Bloque.id == bloque.id).update({"referencia": "otra"})
        db.commit()
        assert verificar_cadena(db, producto_id)["valido"] is False
    finally:
        db.close()


def test_cada_envio_al_almacen_sella_su_llegada_y_la_primera_sigue_siendo_una(monkeypatch):
    """Venta directa y envíos (2026-12-21): cada «Mandar al almacén» sella su propia llegada (con su referencia, una vez) y la
    primera llegada, la de siempre, sigue siendo una sola por producto aunque haya llegadas con referencia antes."""
    _con_secreto_de_productos(monkeypatch)
    producto_id = str(uuid.uuid4())
    _sembrar_cadena(producto_id)
    headers = {"X-Servicio-Secreto": SECRETO_PRODUCTOS}
    envio = str(uuid.uuid4())
    otra_llegada = {"evento": "llegada_almacen", "referencia": envio,
                    "datos": "Llegaron al almacén 75 kg de Papa de los 80 que el productor mandó el 21/12/2026. Merma: 5 kg."}

    assert client.post(_url_evento_productos(producto_id), json=otra_llegada, headers=headers).json() == \
        {"creado": True, "indice": 2, "datos": otra_llegada["datos"]}
    assert client.post(_url_evento_productos(producto_id), json={**otra_llegada, "datos": "otra cosa"}, headers=headers).json() == \
        {"creado": False, "indice": 2, "datos": otra_llegada["datos"]}
    # La primera llegada no confunde la de un envío con la suya: crea su bloque, y un reintento lo devuelve.
    assert client.post(_url_llegada(producto_id), json={"datos": "llegaron 50 kg"}, headers=headers).json() == \
        {"creado": True, "indice": 3, "datos": "llegaron 50 kg"}
    assert client.post(_url_llegada(producto_id), json={"datos": "llegaron 50 kg"}, headers=headers).json() == \
        {"creado": False, "indice": 3, "datos": "llegaron 50 kg"}
    venta_directa = {"evento": "venta_directa", "referencia": str(uuid.uuid4()),
                     "datos": "Papa en venta directo del agricultor QA desde el 21/12/2026."}
    assert client.post(_url_evento_productos(producto_id), json=venta_directa, headers=headers).json() == \
        {"creado": True, "indice": 4, "datos": venta_directa["datos"]}
    assert [b.evento for b in _bloques(producto_id)] == [
        "cosecha_registrada", "certificado_productor", "llegada_almacen", "llegada_almacen", "venta_directa"]
    db = main.SessionLocal()
    try:
        assert verificar_cadena(db, producto_id)["valido"] is True
    finally:
        db.close()


def test_los_bloques_de_antes_sin_referencia_dan_el_mismo_hash_que_siempre():
    producto_id, fecha, anterior = str(uuid.uuid4()), "2026-10-01 10:00:00", logica_cadena.HASH_GENESIS
    import hashlib
    viejo = hashlib.sha256(f"0{producto_id}llegada_almacenllegaron 5 kg{fecha}{anterior}".encode()).hexdigest()
    assert logica_cadena.calcular_hash(0, producto_id, "llegada_almacen", "llegaron 5 kg", fecha, anterior) == viejo
    assert logica_cadena.calcular_hash(0, producto_id, "llegada_almacen", "llegaron 5 kg", fecha, anterior, None) == viejo


def test_el_mismo_retiro_se_sella_una_sola_vez_y_otro_retiro_deja_otro_bloque(monkeypatch):
    _con_secreto_de_productos(monkeypatch)
    producto_id = str(uuid.uuid4())
    headers = {"X-Servicio-Secreto": SECRETO_PRODUCTOS}
    referencia = str(uuid.uuid4())

    primera = client.post(_url_evento_productos(producto_id), json=_retiro(referencia), headers=headers)
    segunda = client.post(_url_evento_productos(producto_id), json=_retiro(referencia, "otro texto"), headers=headers)
    otro_retiro = client.post(_url_evento_productos(producto_id), json=_retiro(str(uuid.uuid4())), headers=headers)

    assert [r.json()[clave] for r in (primera, segunda, otro_retiro) for clave in ("creado", "indice")] == [True, 0, False, 0, True, 1]
    assert segunda.status_code == 200 and segunda.json()["datos"] == primera.json()["datos"] != "otro texto"
    assert [b.datos for b in _bloques(producto_id)][0].startswith("Volvieron al agricultor")


def test_dos_sellos_del_mismo_retiro_a_la_vez_dejan_un_solo_bloque():
    producto_id = str(uuid.uuid4())
    referencia = str(uuid.uuid4())
    resultados, errores = [], []
    salida = threading.Barrier(4)

    def sellar():
        db = main.SessionLocal()
        try:
            salida.wait()
            resultados.append(main.crear_bloque_unico(db, producto_id, "retiro_almacen", "volvieron 5 kg", referencia)[1])
        except Exception as error:  # noqa: BLE001 - se comprueba abajo que no haya ninguno
            errores.append(error)
        finally:
            db.close()

    hilos = [threading.Thread(target=sellar) for _ in range(4)]
    for hilo in hilos:
        hilo.start()
    for hilo in hilos:
        hilo.join()

    assert not errores, errores
    assert sorted(resultados) == [False, False, False, True]
    assert len(_bloques(producto_id)) == 1


def test_el_evento_de_productos_valida_evento_referencia_y_texto(monkeypatch):
    _con_secreto_de_productos(monkeypatch)
    producto_id = str(uuid.uuid4())
    headers = {"X-Servicio-Secreto": SECRETO_PRODUCTOS}
    malos = [
        {"evento": "verificado_punto_venta", "referencia": "r", "datos": "x"},  # ese lo sella Transporte, no Productos
        {"evento": "cosecha_registrada", "referencia": "r", "datos": "x"},  # la sella Productores, al cosechar
        {"evento": "retiro_almacen", "referencia": "", "datos": "x"},
        {"evento": "retiro_almacen", "referencia": "r" * (main.REFERENCIA_MAXIMO + 1), "datos": "x"},
        {"evento": "retiro_almacen", "referencia": "r", "datos": "   "},
        {"evento": "retiro_almacen", "referencia": "r", "datos": "x" * (main.DATOS_LLEGADA_MAXIMO + 1)},
    ]
    for cuerpo in malos:
        resp = client.post(_url_evento_productos(producto_id), json=cuerpo, headers=headers)
        assert resp.status_code == 422, (cuerpo["evento"], resp.text)
    assert client.post(_url_evento_productos("no-es-un-uuid"), json=_retiro("r"), headers=headers).status_code == 422
    # El secreto de Transporte no sirve aquí.
    monkeypatch.setattr(main, "TRANSPORTE_A_CERTIFICACION_SECRETO", "secreto-de-transporte")
    assert client.post(_url_evento_productos(producto_id), json=_retiro("r"),
                       headers={"X-Servicio-Secreto": "secreto-de-transporte"}).status_code == 403
    assert _bloques(producto_id) == []


def test_la_migracion_de_la_referencia_es_idempotente():
    assert migraciones.asegurar_referencia_de_bloques(main.engine) is True
    assert migraciones.asegurar_referencia_de_bloques(main.engine) is True
