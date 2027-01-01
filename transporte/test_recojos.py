"""Recojo de cosechas en la chacra (logica_recojos.py y las rutas /recojos de main.py). Productos, Pedidos y Pagos se
reemplazan por funciones falsas; la base es la Postgres de pruebas (no la del clúster)."""
import json
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient

import main
import migraciones
import models
import logica_recojos
from comun.conftest import anotar_eventos
import rabbitmq_consumer
from comun.auth import verificar_token, security

client = TestClient(main.app)


def _como(sub, rol, productor_id=None):
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": sub, "rol": rol}
    main.app.dependency_overrides[security] = lambda: HTTPAuthorizationCredentials(scheme="Bearer", credentials="token")


@pytest.fixture
def mundo(monkeypatch):
    """Un productor que mandó 400 kg de su cosecha al almacén y Pagos que anota lo que se liquida. mundo["envio"] es lo que
    contesta Productos sobre ese envío (nada en camino: None). Los repartidores de otros tests quedan desconectados para que
    la elección sea predecible."""
    db = main.SessionLocal()
    db.query(models.Repartidor).update({models.Repartidor.estado_disponibilidad: "desconectado"})
    # La base de pruebas se reusa entre corridas: un recojo que quedó en curso se llevaría a los repartidores de este test.
    db.query(models.Recojo).filter(models.Recojo.estado.in_(logica_recojos.ESTADOS_EN_CURSO)).update(
        {models.Recojo.estado: "cancelado"}, synchronize_session=False)
    db.commit()
    db.close()
    productor_id, producto_id = str(uuid.uuid4()), str(uuid.uuid4())
    mundo = {"productor_id": productor_id, "producto_id": producto_id, "envio": _envio(producto_id, productor_id)}

    def lo_que_viaja(pid, token):  # como GET /productos/{id}/envio-en-camino
        if str(pid) != mundo["producto_id"]:
            raise HTTPException(status_code=403, detail="Este producto no es tuyo")
        if mundo["envio"] is None:
            raise HTTPException(status_code=409, detail="No tienes nada de esta cosecha en camino al almacén.")
        return dict(mundo["envio"])

    monkeypatch.setattr(main, "_resolver_productor_autenticado", lambda token: {"id": productor_id})
    monkeypatch.setattr(logica_recojos, "pedir_envio_en_camino", lo_que_viaja)
    monkeypatch.setattr(logica_recojos, "cotizar", lambda lat, lng, peso: {"distancia_km": 6.5, "peso_kg": peso, "tarifa_distancia": 5.0, "recargo_peso": 37.5, "total": 42.5})
    liquidados = []
    monkeypatch.setattr(logica_recojos, "liquidar", lambda recojo: liquidados.append((str(recojo.id), float(recojo.costo))))
    monkeypatch.setattr(main, "intentar_resolver_envio_huerfano", MagicMock())
    avisos = []
    anotar_eventos(monkeypatch, logica_recojos, avisos)
    mundo.update(liquidados=liquidados, avisos=avisos)
    return mundo


def _envio(producto_id, productor_id, **cambios):
    return {"envio_almacen_id": str(uuid.uuid4()), "cantidad": 400, "producto_id": producto_id, "nombre": "Papa amarilla QA",
            "productor_id": productor_id, "productor_nombre": "Agro Andina QA", "unidad_medida": "kg",
            "equivalencia_kg": None, "unidades_alternativas": [], **cambios}


def _repartidor(capacidad, estado="disponible"):
    db = main.SessionLocal()
    try:
        r = models.Repartidor(usuario_id=uuid.uuid4(), nombre=f"QA rep {capacidad}", dni="00000001", tipo_vehiculo="camioneta",
                              capacidad_maxima_kg=capacidad, estado_disponibilidad=estado)
        db.add(r)
        db.commit()
        db.refresh(r)
        return r
    finally:
        db.close()


AGRICULTOR = str(uuid.uuid4())  # el usuario del agricultor: a él le llegan los avisos


def _pedir(mundo, **extra):
    _como(AGRICULTOR, "productor")
    cuerpo = {"producto_id": mundo["producto_id"], "modalidad": "repartidor", "latitud": -13.10, "longitud": -74.25,
              "referencia": "Junto al puente", "telefono": "987 654 321", **extra}
    return client.post("/recojos", json=cuerpo)


def _fila(recojo_id):
    db = main.SessionLocal()
    try:
        return db.query(models.Recojo).filter(models.Recojo.id == recojo_id).one()
    finally:
        db.close()


def _disponibilidad(repartidor_id):
    db = main.SessionLocal()
    try:
        return db.query(models.Repartidor).filter(models.Repartidor.id == repartidor_id).one().estado_disponibilidad
    finally:
        db.close()


def _como_repartidor(repartidor):
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": str(repartidor.usuario_id), "rol": "repartidor"}


def _llega_de_productos(aviso):
    canal = MagicMock()
    rabbitmq_consumer._procesar_mensaje(canal, MagicMock(), None, json.dumps(aviso).encode())
    canal.basic_ack.assert_called_once()


def _llega_al_almacen(mundo, envio_almacen_id=None):
    """El admin pesó en el almacén ese envío (el que viaja ahora, si no se dice otro). Como lo avisaba Productos antes de
    mandar también lo declarado."""
    _llega_de_productos({"evento": "llegada_almacen", "producto_id": mundo["producto_id"], "cantidad_recibida": 400,
                         "envio_almacen_id": envio_almacen_id or mundo["envio"]["envio_almacen_id"]})


def _llega_sellada(mundo, declarada=400):
    """La llegada como la avisa Productos ahora: con lo que decía el envío al sellarla en la cadena."""
    _llega_de_productos({"evento": "llegada_almacen", **mundo["envio"], "cantidad": declarada, "cantidad_recibida": declarada})


def _aviso_de_anulado(recojo_id, mundo, repartidor, motivo):
    return {"evento": "recojo_anulado", "recojo_id": recojo_id, "producto_id": mundo["producto_id"],
            "usuario_id": str(repartidor.usuario_id), "producto_nombre": "Papa amarilla QA", "motivo": motivo}


def test_el_recojo_se_propone_al_repartidor_mas_chico_que_carga_el_peso(mundo):
    _repartidor(200)  # no carga 400 kg
    justo = _repartidor(500)
    _repartidor(3000)

    resp = _pedir(mundo)

    assert resp.status_code == 200, resp.text
    recojo = resp.json()
    assert (recojo["estado"], recojo["costo"], recojo["peso_kg"]) == ("propuesto", 42.5, 400.0)
    assert recojo["repartidor"]["id"] == str(justo.id) and _disponibilidad(justo.id) == "ocupado"
    assert _fila(recojo["id"]).telefono == "987654321"
    assert [r["id"] for r in client.get("/recojos/mios").json()] == [recojo["id"]]
    assert _pedir(mundo).status_code == 409  # una cosecha, un recojo en curso


def test_de_punta_a_punta_se_cobra_recien_con_la_cosecha_pesada(mundo):
    repartidor = _repartidor(1000)
    recojo_id = _pedir(mundo).json()["id"]
    _como_repartidor(repartidor)

    assert [r["id"] for r in client.get("/recojos/propuestas").json()] == [recojo_id]
    assert client.post(f"/recojos/{recojo_id}/recogido").status_code == 409  # primero se acepta
    assert client.post(f"/recojos/{recojo_id}/aceptar").json()["estado"] == "asignado"
    assert client.post(f"/recojos/{recojo_id}/recogido").json()["estado"] == "recogido"
    assert client.post(f"/recojos/{recojo_id}/en-almacen").json()["estado"] == "en_almacen"
    assert _disponibilidad(repartidor.id) == "disponible"
    assert mundo["liquidados"] == []  # todavía nadie pesó la cosecha

    _llega_al_almacen(mundo)
    _llega_al_almacen(mundo)  # un segundo aviso no cobra dos veces
    fila = _fila(recojo_id)
    assert (fila.estado, fila.liquidacion_confirmada) == ("completado", True)
    assert mundo["liquidados"] == [(recojo_id, 42.5)]
    # el agricultor se enteró de cada paso (no de la propuesta: eso es entre el sistema y el repartidor)
    assert [a["estado"] for a in mundo["avisos"]] == ["asignado", "recogido", "en_almacen", "completado"]
    assert {a["usuario_id"] for a in mundo["avisos"]} == {AGRICULTOR}
    assert mundo["avisos"][0] == {"evento": "recojo_actualizado", "recojo_id": recojo_id, "producto_id": mundo["producto_id"],
                                  "usuario_id": AGRICULTOR, "estado": "asignado", "modalidad": "repartidor",
                                  "producto_nombre": "Papa amarilla QA", "repartidor_nombre": "QA rep 1000", "costo": 42.5,
                                  "contratado": False, "transportista_telefono": None, "transportista_placa": None,
                                  "fecha_programada": None}


def test_sin_repartidor_con_capacidad_espera_y_el_job_lo_asigna_despues(mundo):
    _repartidor(100)
    recojo_id = _pedir(mundo).json()["id"]
    assert _fila(recojo_id).estado == "pendiente_asignacion"

    nuevo = _repartidor(800)
    db = main.SessionLocal()
    try:
        logica_recojos.asignar_recojos_pendientes(db)
    finally:
        db.close()
    fila = _fila(recojo_id)
    assert (fila.estado, str(fila.repartidor_id)) == ("propuesto", str(nuevo.id))


def test_un_rechazo_pasa_al_siguiente_y_no_vuelve_a_quien_rechazo(mundo):
    primero = _repartidor(450)
    segundo = _repartidor(900)
    recojo_id = _pedir(mundo).json()["id"]
    assert str(_fila(recojo_id).repartidor_id) == str(primero.id)

    _como_repartidor(primero)
    assert client.post(f"/recojos/{recojo_id}/rechazar").status_code == 200
    fila = _fila(recojo_id)
    assert (fila.estado, str(fila.repartidor_id)) == ("propuesto", str(segundo.id))
    assert _disponibilidad(primero.id) == "disponible"

    _como_repartidor(segundo)
    client.post(f"/recojos/{recojo_id}/rechazar")
    assert _fila(recojo_id).estado == "pendiente_asignacion"  # el primero ya lo rechazó: no se le vuelve a ofrecer


def test_el_agricultor_anula_antes_de_que_lo_recojan_y_libera_al_repartidor(mundo):
    repartidor = _repartidor(1000)
    recojo_id = _pedir(mundo).json()["id"]
    _como(str(uuid.uuid4()), "productor")
    assert client.post(f"/recojos/{recojo_id}/cancelar").json()["estado"] == "cancelado"
    assert _disponibilidad(repartidor.id) == "disponible"
    assert mundo["avisos"] == [_aviso_de_anulado(recojo_id, mundo, repartidor, "Lo anuló el agricultor.")]

    otro = _pedir(mundo).json()["id"]  # anulado, ya puede pedir otro
    _como_repartidor(repartidor)
    client.post(f"/recojos/{otro}/aceptar")
    client.post(f"/recojos/{otro}/recogido")
    _como(str(uuid.uuid4()), "productor")
    assert client.post(f"/recojos/{otro}/cancelar").status_code == 409


def test_si_la_cosecha_llega_antes_de_recogerla_el_recojo_se_anula_sin_cobrar(mundo):
    repartidor = _repartidor(1000)
    recojo_id = _pedir(mundo).json()["id"]  # propuesto, nadie la recogió

    _llega_al_almacen(mundo)

    fila = _fila(recojo_id)
    assert fila.estado == "cancelado" and "antes de que la recogieran" in fila.motivo_cancelacion
    assert _disponibilidad(repartidor.id) == "disponible" and mundo["liquidados"] == []
    al_repartidor, al_agricultor = mundo["avisos"]
    assert al_repartidor == _aviso_de_anulado(recojo_id, mundo, repartidor, fila.motivo_cancelacion)
    assert (al_agricultor["usuario_id"], al_agricultor["estado"]) == (AGRICULTOR, "cancelado")


def test_si_la_lleva_el_agricultor_dice_cuando_y_no_cuesta_nada(mundo):
    _como(str(uuid.uuid4()), "productor")
    sin_fecha = client.post("/recojos", json={"producto_id": mundo["producto_id"], "modalidad": "productor"})
    assert sin_fecha.status_code == 422
    manana = (datetime.utcnow() + timedelta(days=1)).replace(microsecond=0).isoformat()
    resp = client.post("/recojos", json={"producto_id": mundo["producto_id"], "modalidad": "productor", "fecha_estimada": manana})
    assert resp.status_code == 200 and resp.json()["estado"] == "en_camino" and resp.json()["costo"] is None

    _llega_al_almacen(mundo)
    assert _fila(resp.json()["id"]).estado == "completado" and mundo["liquidados"] == []


def test_solo_el_dueno_y_solo_con_algo_en_camino(mundo):
    _como(str(uuid.uuid4()), "productor")
    ajeno = client.post("/recojos", json={"producto_id": str(uuid.uuid4()), "modalidad": "productor",
                                          "fecha_estimada": datetime.utcnow().isoformat()})
    assert ajeno.status_code == 403
    mundo["envio"] = None
    assert _pedir(mundo).status_code == 409


def test_un_recojo_sin_respuesta_pasa_al_siguiente_repartidor(mundo):
    callado = _repartidor(450)
    otro = _repartidor(900)
    recojo_id = _pedir(mundo).json()["id"]
    assert str(_fila(recojo_id).repartidor_id) == str(callado.id)
    assert client.get("/recojos/mios").json()[0]["responder_antes_de"] is not None

    db = main.SessionLocal()
    try:
        logica_recojos.pasar_recojos_sin_respuesta(db, ahora=datetime.utcnow() + timedelta(minutes=logica_recojos.PLAZO_RESPUESTA_MINUTOS + 1))
    finally:
        db.close()
    fila = _fila(recojo_id)
    assert (fila.estado, str(fila.repartidor_id)) == ("propuesto", str(otro.id))
    assert _disponibilidad(callado.id) == "disponible"


# ============ H8 (validación con usuarios del 2026-10-13): transporte contratado por el admin ============

def _mas_pesado_que_todo_vehiculo(mundo, kg_por_saco=50):
    """La cosecha pesa más que cualquier vehículo registrado en la base de pruebas (que se reusa entre corridas), y se
    vende también por saco."""
    db = main.SessionLocal()
    try:
        maximo = max([float(c or 0) for (c,) in db.query(models.Repartidor.capacidad_maxima_kg).all()] + [0])
    finally:
        db.close()
    peso = int(maximo) + 1600
    mundo["envio"].update(cantidad=peso, unidades_alternativas=[{"unidad": "saco", "factor_a_base": kg_por_saco}])
    return peso


def _camion(peso, **cambios):
    manana = (datetime.utcnow() + timedelta(days=1)).replace(hour=13, minute=30, second=0, microsecond=0)
    return {"nombre": "Juan Quispe", "telefono": "987 654 321", "placa": "abc-123", "capacidad_kg": peso + 1000,
            "capacidad_sacos": 2000, "fecha_programada": manana.isoformat(), "flete": 350, **cambios}


def test_sin_vehiculo_que_cargue_el_peso_el_agricultor_lo_sabe_y_se_avisa_a_los_admins(mundo):
    peso = _mas_pesado_que_todo_vehiculo(mundo)
    _como(AGRICULTOR, "productor")
    cotizacion = client.get(f"/recojos/cotizacion?producto_id={mundo['producto_id']}&latitud=-13.1&longitud=-74.25").json()
    assert (cotizacion["hay_vehiculo"], cotizacion["sacos"]) == (False, -(-peso // 50))

    recojo = _pedir(mundo).json()
    assert (recojo["estado"], recojo["sin_vehiculo_registrado"], recojo["sacos"]) == ("pendiente_asignacion", True, -(-peso // 50))
    [aviso] = [a for a in mundo["avisos"] if a["evento"] == "recojo_sin_vehiculo"]
    assert aviso == {"evento": "recojo_sin_vehiculo", "recojo_id": recojo["id"], "producto_id": mundo["producto_id"],
                     "producto_nombre": "Papa amarilla QA", "productor_nombre": "Agro Andina QA", "peso_kg": float(peso),
                     "sacos": -(-peso // 50), "distancia_km": 6.5}


def test_el_admin_contrata_un_camion_y_el_recojo_se_completa_al_pesarlo(mundo):
    peso = _mas_pesado_que_todo_vehiculo(mundo)
    recojo_id = _pedir(mundo).json()["id"]
    contratar = lambda **c: client.post(f"/recojos/{recojo_id}/transporte-contratado", json=_camion(peso, **c))

    _como(str(uuid.uuid4()), "productor")
    assert contratar().status_code == 403  # solo el admin
    _como(str(uuid.uuid4()), "admin")
    assert "no alcanza" in contratar(capacidad_kg=peso - 1).json()["detail"]
    assert "sacos" in contratar(capacidad_sacos=10).json()["detail"]
    assert contratar(telefono="12345").status_code == 422
    assert contratar(placa="??").status_code == 422
    assert contratar(fecha_programada=(datetime.utcnow() + timedelta(days=90)).isoformat()).status_code == 422

    resp = contratar()
    assert resp.status_code == 200, resp.text
    recojo = resp.json()
    assert (recojo["estado"], recojo["costo"], recojo["repartidor"]) == ("asignado", 350.0, None)
    assert recojo["transporte_contratado"]["placa"] == "ABC-123" and recojo["transporte_contratado"]["telefono"] == "987654321"
    aviso = mundo["avisos"][-1]
    assert (aviso["estado"], aviso["contratado"], aviso["repartidor_nombre"], aviso["transportista_placa"], aviso["costo"]) == (
        "asignado", True, "Juan Quispe", "ABC-123", 350.0)
    assert aviso["fecha_programada"].endswith("13:30:00")
    _como(AGRICULTOR, "productor")
    assert client.get("/recojos/mios").json()[0]["transporte_contratado"]["nombre"] == "Juan Quispe"

    _como(str(uuid.uuid4()), "admin")
    assert client.post(f"/recojos/{recojo_id}/recogido-contratado").json()["estado"] == "recogido"
    assert client.post(f"/recojos/{recojo_id}/recogido-contratado").status_code == 409
    _llega_al_almacen(mundo)
    fila = _fila(recojo_id)
    assert (fila.estado, fila.liquidacion_confirmada, fila.repartidor_id) == ("completado", True, None)
    assert mundo["liquidados"] == [(recojo_id, 350.0)]  # el flete acordado se le descuenta al agricultor
    assert [a["estado"] for a in mundo["avisos"] if a["evento"] == "recojo_actualizado"] == ["asignado", "recogido", "completado"]


def test_si_el_agricultor_anula_el_camion_contratado_se_avisa_a_los_admins(mundo):
    peso = _mas_pesado_que_todo_vehiculo(mundo)
    recojo_id = _pedir(mundo).json()["id"]
    _como(str(uuid.uuid4()), "admin")
    assert client.post(f"/recojos/{recojo_id}/transporte-contratado", json=_camion(peso)).status_code == 200

    _como(AGRICULTOR, "productor")
    assert client.post(f"/recojos/{recojo_id}/cancelar").json()["estado"] == "cancelado"
    [aviso] = [a for a in mundo["avisos"] if a["evento"] == "recojo_anulado_contratado"]
    assert (aviso["transportista_nombre"], aviso["transportista_telefono"]) == ("Juan Quispe", "987654321")


def test_el_que_ya_acepto_un_repartidor_no_se_contrata(mundo):
    repartidor = _repartidor(1000)
    recojo_id = _pedir(mundo).json()["id"]
    _como_repartidor(repartidor)
    client.post(f"/recojos/{recojo_id}/aceptar")
    _como(str(uuid.uuid4()), "admin")
    assert client.post(f"/recojos/{recojo_id}/transporte-contratado", json=_camion(400)).status_code == 409
    assert _fila(recojo_id).repartidor_id == repartidor.id


def test_un_recojo_ofrecido_a_un_repartidor_tambien_se_puede_contratar_y_lo_libera(mundo):
    repartidor = _repartidor(1000)
    _como(AGRICULTOR, "productor")
    assert client.get(f"/recojos/cotizacion?producto_id={mundo['producto_id']}&latitud=-13.1&longitud=-74.25").json()["hay_vehiculo"] is True
    recojo = _pedir(mundo).json()
    assert recojo["estado"] == "propuesto" and recojo["sin_vehiculo_registrado"] is False
    assert not [a for a in mundo["avisos"] if a["evento"] == "recojo_sin_vehiculo"]

    _como(str(uuid.uuid4()), "admin")
    assert client.post(f"/recojos/{recojo['id']}/transporte-contratado", json=_camion(400, capacidad_kg=500, capacidad_sacos=None)).status_code == 200
    assert _disponibilidad(repartidor.id) == "disponible" and _fila(recojo["id"]).repartidor_id is None


def test_pagos_recibe_el_recojo_contratado_sin_repartidor(monkeypatch):
    enviado = {}

    class ClienteFalso:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, url, json=None, headers=None, timeout=None):
            enviado.update(json)
            return MagicMock(raise_for_status=lambda: None)

    monkeypatch.setattr(logica_recojos.httpx, "Client", ClienteFalso)
    recojo = models.Recojo(id=uuid.uuid4(), producto_id=uuid.uuid4(), productor_id=uuid.uuid4(), modalidad="repartidor",
                           estado="completado", costo=350, transportista_nombre="Juan Quispe")
    logica_recojos.liquidar(recojo)
    assert enviado["repartidor_id"] is None and enviado["costo"] == 350.0


# ============ Dos réplicas a la vez, y lo que cambia mientras el ciclo trabaja ============

def _con_sesion(trabajo, *args, **kwargs):
    db = main.SessionLocal()
    try:
        return trabajo(db, *args, **kwargs)
    finally:
        db.close()


def test_dos_pasadas_a_la_vez_no_dan_un_recojo_a_dos_repartidores(mundo, monkeypatch):
    recojo_id = _pedir(mundo).json()["id"]  # nadie disponible: espera
    repartidores = [_repartidor(500), _repartidor(900)]
    proponer = logica_recojos.proponer_recojo
    otra_replica = []

    def cuando_la_otra_ya_lo_dio(db, recojo, **extra):
        if not otra_replica:  # esta réplica ya había leído el recojo como pendiente; la otra hace su pasada entera
            otra_replica.append(True)
            _con_sesion(logica_recojos.asignar_recojos_pendientes)
        proponer(db, recojo, **extra)

    monkeypatch.setattr(logica_recojos, "proponer_recojo", cuando_la_otra_ya_lo_dio)
    _con_sesion(logica_recojos.asignar_recojos_pendientes)
    fila = _fila(recojo_id)
    assert fila.estado == "propuesto"
    ocupados = [r.id for r in repartidores if _disponibilidad(r.id) == "ocupado"]
    assert ocupados == [fila.repartidor_id]


def test_un_recojo_sin_respuesta_que_se_anula_a_mitad_del_ciclo_no_revive(mundo, monkeypatch):
    callados = [_repartidor(450), _repartidor(460)]
    recojos = [_pedir(mundo).json()["id"]]
    mundo["producto_id"] = str(uuid.uuid4())  # otra cosecha del mismo agricultor
    mundo["envio"] = _envio(mundo["producto_id"], mundo["productor_id"])
    recojos.append(_pedir(mundo).json()["id"])
    assert {_fila(r).repartidor_id for r in recojos} == {c.id for c in callados}
    proponer = logica_recojos.proponer_recojo
    vistos = []

    def al_pasar_el_primero(db, recojo, **extra):
        proponer(db, recojo, **extra)
        vistos.append(str(getattr(recojo, "id", recojo)))
        if len(vistos) == 1:  # mientras el ciclo trabaja con el primero, el agricultor anula el otro
            [otro] = [r for r in recojos if r != vistos[0]]
            _como(AGRICULTOR, "productor")
            assert client.post(f"/recojos/{otro}/cancelar").status_code == 200

    monkeypatch.setattr(logica_recojos, "proponer_recojo", al_pasar_el_primero)
    despues = datetime.utcnow() + timedelta(minutes=logica_recojos.PLAZO_RESPUESTA_MINUTOS + 1)
    assert _con_sesion(logica_recojos.pasar_recojos_sin_respuesta, ahora=despues) == 1
    assert "cancelado" in {_fila(r).estado for r in recojos}
    assert len(vistos) == 1


# ============ El recojo es de un envío al almacén, no del producto ============

def _mandar_otro(mundo, cantidad=100):
    """«Mandar al almacén»: otro envío del mismo producto. Devuelve el id del anterior."""
    anterior = mundo["envio"]["envio_almacen_id"]
    mundo["envio"] = _envio(mundo["producto_id"], mundo["productor_id"], cantidad=cantidad)
    return anterior


def test_la_llegada_repetida_de_un_envio_no_cierra_el_recojo_del_siguiente(mundo):
    _repartidor(1000)
    primero = _pedir(mundo).json()
    assert (primero["envio_almacen_id"], primero["cantidad"]) == (mundo["envio"]["envio_almacen_id"], 400)
    _llega_al_almacen(mundo)
    assert _fila(primero["id"]).estado == "cancelado"  # llegó sin que nadie lo recogiera

    primer_envio = _mandar_otro(mundo)
    segundo = _pedir(mundo).json()
    assert segundo["envio_almacen_id"] != primer_envio
    assert (segundo["cantidad"], segundo["peso_kg"]) == (100, 100.0)  # lo que manda, no lo que ya hay en el almacén
    _llega_al_almacen(mundo, primer_envio)
    assert _fila(segundo["id"]).estado == "propuesto"  # sigue: el que llegó fue el otro
    _llega_al_almacen(mundo)
    assert _fila(segundo["id"]).estado == "cancelado"


def test_se_puede_pedir_el_recojo_de_un_envio_aunque_el_anterior_siga_abierto(mundo):
    # La llegada del primero todavía no se procesó (RabbitMQ atrasado): el segundo no tiene por qué esperar.
    primero = _pedir(mundo).json()["id"]
    primer_envio = _mandar_otro(mundo)
    segundo = _pedir(mundo)
    assert segundo.status_code == 200, segundo.text
    assert _pedir(mundo).status_code == 409  # de este ya hay uno
    _llega_al_almacen(mundo, primer_envio)
    assert (_fila(primero).estado, _fila(segundo.json()["id"]).estado) == ("cancelado", "pendiente_asignacion")


def test_un_recojo_de_antes_sin_su_envio_se_cierra_por_el_producto(mundo):
    db = main.SessionLocal()
    try:
        de_antes = models.Recojo(producto_id=mundo["producto_id"], productor_id=mundo["productor_id"], modalidad="productor",
                                 estado="en_camino")
        db.add(de_antes)
        db.commit()
        recojo_id = de_antes.id
    finally:
        db.close()
    assert _pedir(mundo).status_code == 409  # sigue contando como el suyo
    _llega_al_almacen(mundo)
    assert _fila(recojo_id).estado == "completado"
    assert _pedir(mundo).status_code == 200


def test_dos_pedidos_a_la_vez_dejan_un_solo_recojo(mundo, monkeypatch):
    cotizar = logica_recojos.cotizar
    juntos = threading.Barrier(2, timeout=10)

    def cotizar_a_la_vez(*datos):  # los dos ya comprobaron que no había ninguno
        juntos.wait()
        return cotizar(*datos)

    monkeypatch.setattr(logica_recojos, "cotizar", cotizar_a_la_vez)
    with ThreadPoolExecutor(2) as hilos:
        codigos = sorted(r.status_code for r in hilos.map(lambda _: _pedir(mundo), range(2)))
    assert codigos == [200, 409]
    assert len(client.get("/recojos/mios").json()) == 1


def test_lo_que_viaja_lo_contesta_productos_con_el_token_del_agricultor(monkeypatch):
    pedidos = []
    respuestas = {}

    class ClienteFalso:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def get(self, url, headers=None, timeout=None):
            pedidos.append((url, headers))
            if respuestas["codigo"] is None:
                raise logica_recojos.httpx.ConnectError("no responde")
            return MagicMock(status_code=respuestas["codigo"], json=lambda: respuestas["cuerpo"])

    monkeypatch.setattr(logica_recojos.httpx, "Client", ClienteFalso)
    producto_id = uuid.uuid4()
    respuestas.update(codigo=200, cuerpo={"cantidad": 400})
    assert logica_recojos.pedir_envio_en_camino(producto_id, "el-token") == {"cantidad": 400}
    [(url, cabeceras)] = pedidos
    assert url.endswith(f"/productos/{producto_id}/envio-en-camino") and cabeceras == {"Authorization": "Bearer el-token"}
    for codigo, esperado in ((403, 403), (404, 404), (409, 409), (401, 503), (500, 503), (None, 503)):
        respuestas.update(codigo=codigo, cuerpo={"detail": "por algo"})
        with pytest.raises(HTTPException) as error:
            logica_recojos.pedir_envio_en_camino(producto_id, "el-token")
        assert error.value.status_code == esperado
        assert (error.value.detail == "por algo") == (esperado == codigo)


def test_el_indice_de_los_recojos_se_crea_en_una_base_de_antes():
    from sqlalchemy import text
    def existe():
        with main.engine.connect() as conexion:
            return conexion.execute(text("SELECT count(*) FROM pg_indexes WHERE indexname = 'uq_recojos_en_curso_por_envio'")).scalar()

    with main.engine.begin() as conexion:
        conexion.execute(text("DROP INDEX uq_recojos_en_curso_por_envio"))
    assert existe() == 0
    assert migraciones.asegurar_indice_unico_de_recojos(main.engine) is True
    assert migraciones.asegurar_indice_unico_de_recojos(main.engine) is True  # repetirlo no hace nada
    assert existe() == 1


# ============ «Bajar lo que mando al almacén», mientras la cosecha la tenga él ============

@pytest.fixture
def con_tarifa(mundo, monkeypatch):
    """Recoger 1 kg cuesta 10 céntimos: el costo cambia con el peso."""
    monkeypatch.setattr(logica_recojos, "cotizar", lambda lat, lng, peso: {"distancia_km": 6.5, "peso_kg": peso, "total": peso / 10})
    return mundo


def _bajar(recojo_id, cantidad, usuario_id=AGRICULTOR):
    _como(usuario_id, "productor")
    return client.post(f"/recojos/{recojo_id}/bajar", json={"cantidad": cantidad})


def _avisos(mundo, evento):
    return [a for a in mundo["avisos"] if a["evento"] == evento]


def _lo_que_se_le_dijo_a_productos(mundo):
    """Las cantidades de envio_almacen_bajado, en orden (la hora de cada una es la del momento)."""
    bajados = _avisos(mundo, "envio_almacen_bajado")
    for bajado in bajados:
        assert set(bajado) == {"evento", "envio_almacen_id", "producto_id", "cantidad", "bajado_en"}
        assert (bajado["envio_almacen_id"], bajado["producto_id"]) == (mundo["envio"]["envio_almacen_id"], mundo["producto_id"])
        assert abs((datetime.utcnow() - datetime.fromisoformat(bajado["bajado_en"])).total_seconds()) < 60
    return [bajado["cantidad"] for bajado in bajados]


def test_bajar_recalcula_el_recojo_y_avisa_al_repartidor(con_tarifa):
    mundo = con_tarifa
    mundo["envio"]["unidades_alternativas"] = [{"unidad": "saco", "factor_a_base": 50}]
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]
    for paso in ("propuesto", "asignado"):  # antes y después de aceptarlo
        recojo = _bajar(recojo_id, 300 if paso == "propuesto" else 120).json()
        assert recojo["estado"] == paso and recojo["repartidor"]["id"] == str(repartidor.id)
        if paso == "propuesto":
            assert (recojo["cantidad"], recojo["peso_kg"], recojo["sacos"], recojo["costo"]) == (300, 300.0, 6, 30.0)
            _como_repartidor(repartidor)
            assert client.post(f"/recojos/{recojo_id}/aceptar").json()["costo"] == 30.0
    assert (recojo["cantidad"], recojo["peso_kg"], recojo["sacos"], recojo["costo"]) == (120, 120.0, 3, 12.0)

    comun = {"evento": "recojo_bajado", "recojo_id": recojo_id, "producto_id": mundo["producto_id"],
             "usuario_id": str(repartidor.usuario_id), "producto_nombre": "Papa amarilla QA", "unidad_medida": "kg"}
    assert _avisos(mundo, "recojo_bajado") == [
        {**comun, "cantidad_antes": 400, "cantidad": 300, "peso_kg": 300.0, "sacos": 6},
        {**comun, "cantidad_antes": 300, "cantidad": 120, "peso_kg": 120.0, "sacos": 3}]
    assert _lo_que_se_le_dijo_a_productos(mundo) == [300, 120]  # la cantidad nueva, no la diferencia


def test_despues_de_recogida_ya_no_se_baja(con_tarifa):
    mundo = con_tarifa
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]
    _como_repartidor(repartidor)
    client.post(f"/recojos/{recojo_id}/aceptar")
    for paso in ("recogido", "en-almacen"):
        _como_repartidor(repartidor)
        assert client.post(f"/recojos/{recojo_id}/{paso}").status_code == 200
        for cantidad in (300, 0):
            resp = _bajar(recojo_id, cantidad)
            assert (resp.status_code, resp.json()["detail"]) == (409, "Ya recogieron tu cosecha: ya no puedes bajar lo que mandas.")
    assert (_fila(recojo_id).cantidad, _lo_que_se_le_dijo_a_productos(mundo)) == (400, [])


def test_bajar_a_cero_anula_el_recojo_libera_al_repartidor_y_le_avisa(con_tarifa):
    mundo = con_tarifa
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]
    _como_repartidor(repartidor)
    client.post(f"/recojos/{recojo_id}/aceptar")
    for _ in range(2):  # la segunda es la misma orden repetida: contesta igual y no avisa de nuevo
        resp = _bajar(recojo_id, 0)
        assert (resp.status_code, resp.json()["estado"], resp.json()["cantidad"]) == (200, "cancelado", 0)
    motivo = "El agricultor ya no manda esta cosecha al almacén."
    assert _fila(recojo_id).motivo_cancelacion == motivo and _disponibilidad(repartidor.id) == "disponible"
    assert _avisos(mundo, "recojo_anulado") == [_aviso_de_anulado(recojo_id, mundo, repartidor, motivo)]
    assert _lo_que_se_le_dijo_a_productos(mundo) == [0]
    main.intentar_resolver_envio_huerfano.assert_called_once()  # el repartidor quedó libre: puede tomar otro trabajo

    # Productos se entera unos segundos después y todavía contesta 400: pedir otro recojo ya no vale.
    for resp in (_pedir(mundo), client.get(f"/recojos/cotizacion?producto_id={mundo['producto_id']}&latitud=-13.1&longitud=-74.25")):
        assert (resp.status_code, resp.json()["detail"]) == (409, "No tienes nada de esta cosecha en camino al almacén.")
    assert _bajar(recojo_id, 100).status_code == 409


def test_un_recojo_nuevo_del_mismo_envio_lleva_lo_que_ya_se_bajo(con_tarifa):
    mundo = con_tarifa
    recojo_id = _pedir(mundo).json()["id"]
    assert _bajar(recojo_id, 250).status_code == 200
    assert client.post(f"/recojos/{recojo_id}/cancelar").status_code == 200
    otro = _pedir(mundo).json()  # Productos todavía contesta 400
    assert (otro["cantidad"], otro["peso_kg"], otro["costo"]) == (250, 250.0, 25.0)


def test_si_la_lleva_el_puede_bajar_hasta_que_llegue(con_tarifa):
    mundo = con_tarifa
    manana = (datetime.utcnow() + timedelta(days=1)).replace(microsecond=0).isoformat()
    recojo_id = _pedir(mundo, modalidad="productor", fecha_estimada=manana).json()["id"]
    for cantidad in (350, 90):
        recojo = _bajar(recojo_id, cantidad).json()
        assert (recojo["estado"], recojo["cantidad"], recojo["costo"], recojo["peso_kg"]) == ("en_camino", cantidad, None, None)
    assert [a["evento"] for a in mundo["avisos"]] == ["envio_almacen_bajado"] * 2  # no hay a quién más avisarle
    assert _lo_que_se_le_dijo_a_productos(mundo) == [350, 90]
    _llega_al_almacen(mundo)
    resp = _bajar(recojo_id, 50)
    assert (resp.status_code, resp.json()["detail"]) == (409, "Este recojo ya no está en curso. Actualiza la página.")


def test_con_camion_contratado_se_avisa_a_los_admins_y_se_acuerda_de_nuevo(mundo, monkeypatch):
    peso = _mas_pesado_que_todo_vehiculo(mundo)
    recojo_id = _pedir(mundo).json()["id"]
    contratar = lambda **c: client.post(f"/recojos/{recojo_id}/transporte-contratado", json=_camion(peso, **c))
    _como(str(uuid.uuid4()), "admin")
    acordado = contratar().json()["fecha_aceptado"]
    monkeypatch.setattr(logica_recojos, "cotizar", lambda *a: pytest.fail("el flete lo acuerda el admin: no se cotiza"))

    recojo = _bajar(recojo_id, 1000).json()
    assert (recojo["estado"], recojo["cantidad"], recojo["peso_kg"], recojo["sacos"], recojo["costo"]) == ("asignado", 1000, 1000.0, 20, 350.0)
    assert recojo["fecha_aceptado"] == acordado  # bajar no es acordarlo: su pantalla le pide al admin que lo hable otra vez
    assert _avisos(mundo, "recojo_bajado_contratado") == [{
        "evento": "recojo_bajado_contratado", "recojo_id": recojo_id, "producto_id": mundo["producto_id"],
        "producto_nombre": "Papa amarilla QA", "transportista_nombre": "Juan Quispe", "transportista_telefono": "987654321",
        "flete": 350.0, "cantidad_antes": peso, "cantidad": 1000, "unidad_medida": "kg", "peso_kg": 1000.0, "sacos": 20}]
    assert _avisos(mundo, "recojo_bajado") == []

    _como(str(uuid.uuid4()), "admin")
    resp = contratar(flete=220, capacidad_kg=1200, capacidad_sacos=None)  # el mismo conductor, con el flete nuevo
    assert (resp.status_code, resp.json()["costo"], resp.json()["estado"]) == (200, 220.0, "asignado")
    assert resp.json()["fecha_aceptado"] > acordado
    al_agricultor = _avisos(mundo, "recojo_actualizado")[-1]
    assert (al_agricultor["usuario_id"], al_agricultor["costo"]) == (AGRICULTOR, 220.0)
    assert client.post(f"/recojos/{recojo_id}/recogido-contratado").status_code == 200
    assert contratar(flete=100).status_code == 409
    assert _bajar(recojo_id, 500).status_code == 409


def test_bajar_a_cero_con_camion_contratado_avisa_a_los_admins(mundo):
    peso = _mas_pesado_que_todo_vehiculo(mundo)
    recojo_id = _pedir(mundo).json()["id"]
    _como(str(uuid.uuid4()), "admin")
    client.post(f"/recojos/{recojo_id}/transporte-contratado", json=_camion(peso))
    assert _bajar(recojo_id, 0).json()["estado"] == "cancelado"
    [aviso] = _avisos(mundo, "recojo_anulado_contratado")
    assert aviso["transportista_nombre"] == "Juan Quispe" and _avisos(mundo, "recojo_bajado_contratado") == []


def test_solo_se_baja_y_solo_lo_suyo(con_tarifa, monkeypatch):
    mundo = con_tarifa
    recojo_id = _pedir(mundo).json()["id"]
    antes = len(mundo["avisos"])
    resp = _bajar(recojo_id, 401)
    assert resp.status_code == 422 and "Solo puedes bajar lo que mandas (ahora, 400 kg)" in resp.json()["detail"]
    assert _bajar(recojo_id, 400).status_code == 200  # ya son 400: no cambia nada
    assert _bajar(recojo_id, -1).status_code == 422
    assert _bajar(uuid.uuid4(), 100).status_code == 404
    for rol in ("comprador", "repartidor", "admin"):
        _como(str(uuid.uuid4()), rol)
        assert client.post(f"/recojos/{recojo_id}/bajar", json={"cantidad": 100}).status_code == 403
    monkeypatch.setattr(main, "_resolver_productor_autenticado", lambda token: {"id": str(uuid.uuid4())})
    assert _bajar(recojo_id, 100).status_code == 403
    assert _fila(recojo_id).cantidad == 400 and len(mundo["avisos"]) == antes


def test_no_se_baja_un_envio_que_ya_llego(con_tarifa):
    # El admin ya confirmó la llegada en Productos y su aviso todavía no se procesó aquí.
    mundo = con_tarifa
    recojo_id = _pedir(mundo).json()["id"]
    el_suyo = mundo["envio"]
    mundo["envio"] = None
    assert _bajar(recojo_id, 100).status_code == 409
    mundo["envio"] = {**el_suyo, "envio_almacen_id": str(uuid.uuid4())}  # y ya mandó otro
    resp = _bajar(recojo_id, 0)
    assert (resp.status_code, resp.json()["detail"]) == (409, "Ese envío ya no está en camino al almacén. Actualiza la página.")
    assert (_fila(recojo_id).cantidad, mundo["avisos"]) == (400, [])


def test_con_menos_peso_se_le_ofrece_a_quien_si_lo_carga(con_tarifa):
    mundo = con_tarifa
    moto = _repartidor(60)
    recojo_id = _pedir(mundo).json()["id"]
    assert _fila(recojo_id).estado == "pendiente_asignacion"
    recojo = _bajar(recojo_id, 50).json()
    assert (recojo["estado"], recojo["repartidor"]["id"]) == ("propuesto", str(moto.id))
    assert _avisos(mundo, "recojo_bajado") == []  # a quien se lo ofrecen recién no le bajó nada


def test_si_lo_recogen_mientras_se_calcula_ya_no_se_baja(con_tarifa, monkeypatch):
    mundo = con_tarifa
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]
    _como_repartidor(repartidor)
    client.post(f"/recojos/{recojo_id}/aceptar")

    def justo_lo_recogen(lat, lng, peso):
        _como_repartidor(repartidor)
        assert client.post(f"/recojos/{recojo_id}/recogido").status_code == 200
        return {"distancia_km": 6.5, "total": peso / 10}

    monkeypatch.setattr(logica_recojos, "cotizar", justo_lo_recogen)
    assert _bajar(recojo_id, 300).status_code == 409
    fila = _fila(recojo_id)
    assert (fila.estado, fila.cantidad, float(fila.costo)) == ("recogido", 400, 40.0)
    assert _lo_que_se_le_dijo_a_productos(mundo) == [] and _avisos(mundo, "recojo_bajado") == []


@pytest.mark.parametrize("cantidad", [300, 0])
def test_quien_marca_recogido_mientras_se_baja_espera_y_ve_lo_que_quedo(con_tarifa, monkeypatch, cantidad):
    mundo = con_tarifa
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]
    _como_repartidor(repartidor)
    client.post(f"/recojos/{recojo_id}/aceptar")
    publicar = logica_recojos.publicar_que_bajo
    recogido = []

    def con_la_fila_tomada(db, recojo):
        def recoger():
            sesion = main.SessionLocal()
            try:
                recogido.append(main.marcar_recogido(uuid.UUID(recojo_id), sesion, {"sub": str(repartidor.usuario_id), "rol": "repartidor"}))
            except HTTPException as error:
                recogido.append(error.status_code)
            finally:
                sesion.close()
        hilo = threading.Thread(target=recoger)
        hilo.start()
        hilo.join(0.7)
        assert hilo.is_alive()  # espera a que termine de bajar
        mundo["hilo"] = hilo
        publicar(db, recojo)

    monkeypatch.setattr(logica_recojos, "publicar_que_bajo", con_la_fila_tomada)
    assert _bajar(recojo_id, cantidad).status_code == 200
    mundo["hilo"].join(10)
    [recojo] = recogido
    if cantidad:
        assert (recojo["estado"], recojo["cantidad"], recojo["costo"]) == ("recogido", 300, 30.0)
    else:  # ya no hay nada que recoger
        assert recojo == 409
    assert _fila(recojo_id).estado == ("recogido" if cantidad else "cancelado")


def _bajado_en_productos(mundo, cantidad):
    _llega_de_productos({**mundo["envio"], "evento": "envio_almacen_bajado", "cantidad": cantidad, "evento_id": str(uuid.uuid4())})


def test_si_productos_lo_bajo_solo_y_justo_se_pidio_el_recojo_se_baja_tambien(con_tarifa):
    # Productos preguntó, no había recojo y bajó el envío; entretanto se pidió uno con la cantidad de antes.
    mundo = con_tarifa
    _bajado_en_productos(mundo, 300)  # lo normal: sin recojo, no hay nada que hacer
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]
    for _ in range(2):  # repetido, no baja otra vez
        _bajado_en_productos(mundo, 300)
        fila = _fila(recojo_id)
        assert (fila.estado, fila.cantidad, fila.peso_kg, float(fila.costo)) == ("propuesto", 300, 300.0, 30.0)
    [aviso] = mundo["avisos"]  # a él, y nada más: Productos ya lo sabe
    assert (aviso["evento"], aviso["usuario_id"], aviso["cantidad"]) == ("recojo_bajado", str(repartidor.usuario_id), 300)
    _bajado_en_productos(mundo, 350)  # uno viejo, que llega tarde
    assert _fila(recojo_id).cantidad == 300

    _bajado_en_productos(mundo, 0)
    assert _fila(recojo_id).estado == "cancelado" and _disponibilidad(repartidor.id) == "disponible"


def test_si_productos_lo_bajo_solo_y_ya_lo_recogieron_no_se_toca(con_tarifa, caplog):
    mundo = con_tarifa
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]
    _como_repartidor(repartidor)
    client.post(f"/recojos/{recojo_id}/aceptar")
    client.post(f"/recojos/{recojo_id}/recogido")
    _bajado_en_productos(mundo, 300)
    assert (_fila(recojo_id).estado, _fila(recojo_id).cantidad) == ("recogido", 400)
    assert "ya va en camino con más" in caplog.text


def test_productos_pregunta_si_ese_envio_tiene_recojo(mundo):
    def tiene(envio_almacen_id=None):
        resp = client.get(f"/recojos/en-curso?producto_id={mundo['producto_id']}"
                          f"&envio_almacen_id={envio_almacen_id or mundo['envio']['envio_almacen_id']}")
        assert resp.status_code == 200, resp.text
        return resp.json()
    _como(AGRICULTOR, "productor")
    assert tiene() == {"en_curso": False}
    recojo_id = _pedir(mundo).json()["id"]
    assert (tiene(), tiene(uuid.uuid4())) == ({"en_curso": True}, {"en_curso": False})
    client.post(f"/recojos/{recojo_id}/cancelar")
    assert tiene() == {"en_curso": False}
    _como(str(uuid.uuid4()), "comprador")
    assert client.get(f"/recojos/en-curso?producto_id={mundo['producto_id']}&envio_almacen_id={uuid.uuid4()}").status_code == 403


# ============ Bajar y recibirlo en el almacén, a la vez ============
# La merma se sella en la cadena contra lo declarado: si el agricultor acaba de bajarlo, sellar lo de antes sería una merma
# falsa. Por eso Productos pregunta antes de sellar, y desde esa respuesta aquí ya no se baja.

def _pesar(mundo, rol="admin"):
    _como(str(uuid.uuid4()), rol)
    return client.post(f"/recojos/envio/{mundo['envio']['envio_almacen_id']}/pesar")


def _cambiar(recojo_id, **campos):
    db = main.SessionLocal()
    try:
        db.query(models.Recojo).filter(models.Recojo.id == recojo_id).update(campos)
        db.commit()
    finally:
        db.close()


def test_al_pesarlo_se_sabe_cuanto_manda_ahora(con_tarifa):
    mundo = con_tarifa
    assert _pesar(mundo).json() == {"cantidad": None}  # todavía no dijo cómo llega: lo que manda solo lo sabe Productos
    recojo_id = _pedir(mundo).json()["id"]
    assert _pesar(mundo).json() == {"cantidad": 400}
    _cambiar(recojo_id, pesaje_desde=None)
    assert _bajar(recojo_id, 250).status_code == 200
    assert _pesar(mundo).json() == {"cantidad": 250}
    # Anuló ese recojo y pidió otro: un envío nunca vuelve a subir.
    assert client.post(f"/recojos/{recojo_id}/cancelar").status_code == 403  # el admin no lo anula
    _como(AGRICULTOR, "productor")
    assert client.post(f"/recojos/{recojo_id}/cancelar").status_code == 200
    assert _pesar(mundo).json() == {"cantidad": 250}
    otro = _pedir(mundo).json()["id"]
    assert _bajar(otro, 0).status_code == 200
    assert _pesar(mundo).json() == {"cantidad": 0}
    for rol in ("productor", "comprador", "repartidor"):
        assert _pesar(mundo, rol).status_code == 403


def test_mientras_el_almacen_lo_pesa_ya_no_se_baja(con_tarifa):
    mundo = con_tarifa
    recojo_id = _pedir(mundo).json()["id"]
    assert _pesar(mundo).json() == {"cantidad": 400}
    for cantidad in (300, 0):
        resp = _bajar(recojo_id, cantidad)
        assert (resp.status_code, resp.json()["detail"]) == (
            409, "El almacén está recibiendo esta cosecha en este momento. Si en unos minutos sigue en camino, intenta de nuevo.")
    assert _bajar(recojo_id, 400).status_code == 200  # una orden que no cambia nada
    assert (_fila(recojo_id).cantidad, _lo_que_se_le_dijo_a_productos(mundo)) == (400, [])

    # El admin no llegó a confirmarla (la cadena no respondió, o se fue): a los dos minutos puede de nuevo.
    _cambiar(recojo_id, pesaje_desde=datetime.utcnow() - timedelta(minutes=2, seconds=1))
    assert _bajar(recojo_id, 300).json()["cantidad"] == 300


def test_si_lo_pesan_mientras_se_calcula_lo_que_baja_ya_no_se_baja(con_tarifa, monkeypatch):
    mundo = con_tarifa
    recojo_id = _pedir(mundo).json()["id"]

    def justo_lo_pesan(lat, lng, peso):
        assert _pesar(mundo).json() == {"cantidad": 400}
        _como(AGRICULTOR, "productor")
        return {"distancia_km": 6.5, "total": peso / 10}

    monkeypatch.setattr(logica_recojos, "cotizar", justo_lo_pesan)
    resp = _bajar(recojo_id, 300)
    assert resp.status_code == 409 and resp.json()["detail"].startswith("El almacén está recibiendo esta cosecha")
    assert (_fila(recojo_id).cantidad, mundo["avisos"]) == (400, [])


def test_bajar_y_pesar_a_la_vez_se_turnan(con_tarifa):
    """En cada vuelta gana uno: o el almacén se entera de la cantidad nueva, o el agricultor ya no puede bajar. Nunca las dos
    cosas: el almacén sellaría una merma que no existió."""
    mundo = con_tarifa
    for vuelta in range(12):
        mundo["envio"] = _envio(mundo["producto_id"], mundo["productor_id"])
        manana = (datetime.utcnow() + timedelta(days=1)).isoformat()
        recojo_id = _pedir(mundo, modalidad="productor", fecha_estimada=manana).json()["id"]
        listos = threading.Barrier(2)

        def bajar():
            db = main.SessionLocal()
            try:
                listos.wait(5)
                main.bajar_lo_que_mando(uuid.UUID(recojo_id), main.RecojoBajar(cantidad=300), db, {"sub": AGRICULTOR, "rol": "productor"},
                                        HTTPAuthorizationCredentials(scheme="Bearer", credentials="token"))
                return True
            except HTTPException as error:
                assert error.status_code == 409
                return False
            finally:
                db.close()

        def pesar():
            listos.wait(5)
            time.sleep(vuelta * 0.003)  # cada vez un poco después: se cruzan en todos los puntos
            return _con_sesion(logica_recojos.pesar, mundo["envio"]["envio_almacen_id"])

        with ThreadPoolExecutor(2) as hilos:
            bajo, peso = hilos.submit(bajar), hilos.submit(pesar)
            resultado = (bajo.result(10), peso.result(10))
        assert resultado in ((True, 300), (False, 400)), resultado
        assert _fila(recojo_id).cantidad == resultado[1]
        _llega_sellada(mundo, resultado[1])  # cierra el recojo: la próxima vuelta manda otro envío


# ---- La red: una bajada que se aceptó aquí cuando Productos ya había recibido el envío con la cantidad de antes ----

def _bajar_tarde(mundo, recojo_id, cantidad):
    """Lo pesaron hace rato (el aviso de la llegada tarda: RabbitMQ estuvo caído) y aquí todavía se acepta bajarlo."""
    assert _pesar(mundo).json() == {"cantidad": 400}
    _cambiar(recojo_id, pesaje_desde=datetime.utcnow() - timedelta(minutes=5))
    assert _bajar(recojo_id, cantidad).status_code == 200


def _no_se_aplico(mundo, recojo_id, cantidad):
    return [{"evento": "bajada_no_aplicada", "recojo_id": recojo_id, "producto_id": mundo["producto_id"],
             "usuario_id": AGRICULTOR, "producto_nombre": "Papa amarilla QA", "cantidad": cantidad, "cantidad_declarada": 400,
             "unidad_medida": "kg"}]


@pytest.mark.parametrize("cantidad", [300, 0])
def test_una_bajada_que_llega_tarde_se_deshace_y_el_agricultor_se_entera(con_tarifa, cantidad):
    mundo = con_tarifa
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]
    _como_repartidor(repartidor)
    client.post(f"/recojos/{recojo_id}/aceptar")
    _bajar_tarde(mundo, recojo_id, cantidad)

    _llega_sellada(mundo)
    _llega_sellada(mundo)  # repetido: no avisa ni paga otra vez

    fila = _fila(recojo_id)
    assert (fila.estado, fila.cantidad, fila.peso_kg, float(fila.costo), fila.motivo_cancelacion) == ("completado", 400, 400.0, 40.0, None)
    assert mundo["liquidados"] == [(recojo_id, 40.0)]  # lo que costaba recoger 400 kg
    assert _disponibilidad(repartidor.id) == "disponible"
    assert _avisos(mundo, "bajada_no_aplicada") == _no_se_aplico(mundo, recojo_id, cantidad)


@pytest.mark.parametrize("cantidad", [300, 0])
def test_la_bajada_tardia_de_lo_que_lleva_el_tambien_se_deshace(con_tarifa, cantidad):
    mundo = con_tarifa
    manana = (datetime.utcnow() + timedelta(days=1)).isoformat()
    recojo_id = _pedir(mundo, modalidad="productor", fecha_estimada=manana).json()["id"]
    _bajar_tarde(mundo, recojo_id, cantidad)
    _llega_sellada(mundo)
    fila = _fila(recojo_id)
    assert (fila.estado, fila.cantidad, fila.costo) == ("completado", 400, None)
    assert mundo["liquidados"] == [] and _avisos(mundo, "bajada_no_aplicada") == _no_se_aplico(mundo, recojo_id, cantidad)


def test_la_bajada_tardia_a_cero_de_un_recojo_que_nadie_acepto_no_cobra_nada(con_tarifa):
    mundo = con_tarifa
    repartidor = _repartidor(500)
    recojo_id = _pedir(mundo).json()["id"]  # propuesto: no llegó a aceptarlo
    _bajar_tarde(mundo, recojo_id, 0)
    _como(AGRICULTOR, "productor")
    _llega_sellada(mundo)
    fila = _fila(recojo_id)
    assert (fila.estado, fila.cantidad, fila.motivo_cancelacion) == (
        "cancelado", 400, "La cosecha llegó al almacén antes de que la recogieran.")
    assert mundo["liquidados"] == [] and _disponibilidad(repartidor.id) == "disponible"
    assert _avisos(mundo, "bajada_no_aplicada") == _no_se_aplico(mundo, recojo_id, 0)


def test_una_bajada_a_tiempo_no_se_deshace(con_tarifa):
    mundo = con_tarifa
    recojo_id = _pedir(mundo).json()["id"]
    assert _bajar(recojo_id, 300).status_code == 200
    _llega_sellada(mundo, declarada=300)
    assert (_fila(recojo_id).cantidad, _avisos(mundo, "bajada_no_aplicada")) == (300, [])
    # Ni un aviso de antes, que no dice cuánto se declaró.
    mundo["envio"] = _envio(mundo["producto_id"], mundo["productor_id"])
    otro = _pedir(mundo).json()["id"]
    assert _bajar(otro, 200).status_code == 200
    _llega_al_almacen(mundo)
    assert (_fila(otro).cantidad, _avisos(mundo, "bajada_no_aplicada")) == (200, [])
