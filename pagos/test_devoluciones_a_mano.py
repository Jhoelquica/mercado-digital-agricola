"""
Las devoluciones que se hacen a mano (decisión del usuario del 2026-12-23): lo que se pagó por transferencia no lo devuelve
Culqi, lo devuelve un admin y lo anota con el número de operación y el día.

- La lista muestra lo que falta, lo más antiguo primero, y marca lo que lleva más de 2 días.
- Anotarla avisa al comprador una sola vez, aunque se repita o la anoten dos admins a la vez.
- El día es el de Perú: ni futuro ni anterior a la cancelación.
"""
import threading
import uuid
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

import main
import models
from comun.auth import verificar_token
from comun.conftest import bandeja  # noqa: F401 - bandeja es una fixture

client = TestClient(main.app)
CON_TOKEN = {"Authorization": "Bearer faketoken"}
ADMIN = str(uuid.uuid4())
HOY = main._dia_en_peru(datetime.utcnow())


@pytest.fixture(autouse=True)
def _sesion():
    anterior = main.app.dependency_overrides.get(verificar_token)
    _como("admin")
    yield
    if anterior is None:
        main.app.dependency_overrides.pop(verificar_token, None)
    else:
        main.app.dependency_overrides[verificar_token] = anterior


def _como(rol):
    main.app.dependency_overrides[verificar_token] = lambda: {"sub": ADMIN, "rol": rol}


def _con_db(hacer):
    db = main.SessionLocal()
    try:
        return hacer(db)
    finally:
        db.close()


def _devuelto(**cambios) -> str:
    """Un pedido pagado por transferencia que se canceló hace un rato: su dinero falta devolverlo."""
    pedido_id = uuid.uuid4()
    datos = {"pedido_id": pedido_id, "monto": 53, "estado": "reembolsado", "metodo": "transferencia", "reembolso_manual": 53,
             "monto_reembolsado": 0, "numero_operacion": "OP-1234", "motivo_reembolso": "Ya no hay producto",
             "fecha_reembolso": datetime.utcnow() - timedelta(minutes=5), "constancia_objeto": "x.jpg", **cambios}

    def crear(db):
        db.add(models.Pago(**datos))
        db.commit()
    _con_db(crear)
    return str(pedido_id)


def _lista(cual):
    resp = client.get("/pagos/admin/devoluciones", headers=CON_TOKEN)
    assert resp.status_code == 200, resp.text
    return resp.json()[cual]


def _de(pedido_id, cual="pendientes"):
    return next((d for d in _lista(cual) if d["pedido_id"] == pedido_id), None)


def _anotar(pedido_id, operacion="DEV-9001", fecha=HOY):
    return client.post(f"/pagos/admin/devoluciones/{pedido_id}/hecha", headers=CON_TOKEN,
                       json={"numero_operacion": operacion, "fecha": str(fecha)})


def _avisos(bandeja, pedido_id):  # noqa: F811
    return [m for m in bandeja("devolucion_hecha") if m["pedido_id"] == pedido_id]


def test_la_lista_trae_lo_que_falta_devolver_a_mano_lo_mas_antiguo_primero():
    reciente = _devuelto()
    antigua = _devuelto(fecha_reembolso=datetime.utcnow() - timedelta(days=2, minutes=1))
    por_culqi = _devuelto(metodo="tarjeta", reembolso_manual=None, monto_reembolsado=53)
    a_medias = _devuelto(estado="reembolso_procesando")

    pendientes = [d["pedido_id"] for d in _lista("pendientes")]

    assert pendientes.index(antigua) < pendientes.index(reciente)
    assert por_culqi not in pendientes and a_medias not in pendientes
    assert (_de(antigua)["atrasada"], _de(reciente)["atrasada"]) == (True, False)
    assert {k: _de(reciente)[k] for k in ("monto", "motivo", "numero_operacion", "tiene_constancia", "devuelta_el")} == {
        "monto": 53.0, "motivo": "Ya no hay producto", "numero_operacion": "OP-1234", "tiene_constancia": True, "devuelta_el": None}


def test_de_un_pedido_en_camion_no_dice_con_que_operacion_pago():
    # Pudo pagar con dos (adelanto y saldo) y solo queda guardada la última.
    assert _de(_devuelto(monto=1000, monto_adelanto=700, reembolso_manual=1000))["numero_operacion"] is None


def test_anotarla_guarda_la_operacion_y_el_dia_y_avisa_al_comprador_una_sola_vez(bandeja):  # noqa: F811
    pedido_id = _devuelto(fecha_reembolso=datetime.utcnow() - timedelta(days=5))

    resp = _anotar(pedido_id, "  DEV-9001 ", HOY - timedelta(days=1))

    assert resp.status_code == 200, resp.text
    assert (resp.json()["operacion_de_la_devolucion"], resp.json()["devuelta_el"]) == ("DEV-9001", str(HOY - timedelta(days=1)))
    assert _de(pedido_id) is None and _de(pedido_id, "hechas")["atrasada"] is False
    assert _anotar(pedido_id, "DEV-9001", HOY - timedelta(days=1)).status_code == 200  # un doble toque
    otra = _anotar(pedido_id, "DEV-7777")
    assert otra.status_code == 409 and "DEV-9001" in otra.json()["detail"]
    [aviso] = _avisos(bandeja, pedido_id)
    assert (aviso["monto"], aviso["numero_operacion"], aviso["fecha"]) == ("53.00", "DEV-9001", str(HOY - timedelta(days=1)))
    guardado = _con_db(lambda db: db.query(models.Pago).filter(models.Pago.pedido_id == uuid.UUID(pedido_id)).first())
    assert str(guardado.devolucion_anotada_por) == ADMIN and guardado.devolucion_anotada_en is not None


def test_dos_admins_a_la_vez_la_anotan_una_sola_vez(bandeja):  # noqa: F811
    pedido_id = _devuelto()
    salida, respuestas = threading.Barrier(4), []

    def uno(n):
        salida.wait()
        respuestas.append(_anotar(pedido_id, f"DEV-000{n}").status_code)
    hilos = [threading.Thread(target=uno, args=(n,)) for n in range(4)]
    for h in hilos:
        h.start()
    for h in hilos:
        h.join()

    assert sorted(respuestas) == [200, 409, 409, 409]
    assert len(_avisos(bandeja, pedido_id)) == 1


def test_el_dia_no_puede_ser_futuro_ni_de_antes_de_la_cancelacion():
    pedido_id = _devuelto(fecha_reembolso=datetime.utcnow() - timedelta(days=3))

    futura, de_antes = _anotar(pedido_id, fecha=HOY + timedelta(days=1)), _anotar(pedido_id, fecha=HOY - timedelta(days=4))

    assert futura.status_code == 422 and "futura" in futura.json()["detail"]
    assert de_antes.status_code == 422 and "se canceló el" in de_antes.json()["detail"]
    assert _de(pedido_id) is not None
    assert _anotar(pedido_id, fecha=HOY - timedelta(days=3)).status_code == 200  # el mismo día sí


def test_el_dia_es_el_de_peru_y_no_el_del_servidor():
    # Las 9 de la noche del 22 en Perú ya son las 2 de la mañana del 23 en el servidor (UTC).
    assert main._dia_en_peru(datetime(2026, 12, 23, 2, 0)) == date(2026, 12, 22)
    assert main._dia_en_peru(datetime(2026, 12, 23, 5, 0)) == date(2026, 12, 23)


@pytest.mark.parametrize("operacion", ["", "12", "op 1234", "x" * 31, "OP_1234;"])
def test_la_operacion_tiene_el_mismo_formato_que_la_del_comprador(operacion):
    pedido_id = _devuelto()
    assert _anotar(pedido_id, operacion).status_code == 422
    assert _de(pedido_id) is not None


def test_solo_un_admin_y_solo_donde_hay_algo_que_devolver_a_mano():
    pedido_id = _devuelto()
    for cambios in ({"metodo": "tarjeta", "reembolso_manual": None}, {"estado": "aprobado", "reembolso_manual": None},
                    {"estado": "reembolso_procesando"}):
        assert _anotar(_devuelto(**cambios)).status_code == 404
    assert _anotar(uuid.uuid4()).status_code == 404
    for rol in ("comprador", "productor", "repartidor"):
        _como(rol)
        assert client.get("/pagos/admin/devoluciones", headers=CON_TOKEN).status_code == 403
        assert _anotar(pedido_id).status_code == 403


def test_el_comprador_ve_con_que_operacion_y_cuando_pero_no_que_admin(monkeypatch):
    pedido_id = _devuelto()
    assert _anotar(pedido_id).status_code == 200
    monkeypatch.setattr(main, "_exigir_que_el_pedido_es_del_usuario", lambda *args, **kwargs: None)
    _como("comprador")

    pago = client.get(f"/pagos/{pedido_id}", headers=CON_TOKEN).json()

    assert (pago["devolucion_operacion"], pago["devolucion_fecha"]) == ("DEV-9001", str(HOY))
    assert "devolucion_anotada_por" not in pago
