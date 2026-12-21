"""
Tests del consumer de RabbitMQ (rabbitmq_consumer.py) — no del transporte en sí (eso requeriría
un RabbitMQ real), sino de _procesar_mensaje: dado el body de un evento ya recibido, ¿arma y
guarda la Notificacion correcta?

Cubre el evento nuevo producto_disponible (nace de una Reserva en Productos, no de un Pedido):
crea la notificación con pedido_id=None y producto_id/usuario_id/mensaje correctos.

Requiere una base de datos Postgres real accesible según comun/database.py (tipos UUID de postgresql +
create_all() al importar) — no se puede sustituir por SQLite, mismo criterio que el resto de los
servicios de este proyecto.
"""
import json
import uuid
from unittest.mock import MagicMock

from comun.database import Base, engine, SessionLocal
import models
from rabbitmq_consumer import _procesar_mensaje
from comun.migraciones import agregar_columnas_faltantes

Base.metadata.create_all(bind=engine)
agregar_columnas_faltantes(engine, Base)  # la base de pruebas puede venir de antes de la columna `estado`


def _procesar(evento: dict):
    ch = MagicMock()
    method = MagicMock()
    _procesar_mensaje(ch, method, None, json.dumps(evento).encode())
    ch.basic_ack.assert_called_once_with(delivery_tag=method.delivery_tag)


def test_producto_disponible_crea_notificacion_con_pedido_id_nulo():
    usuario_id = str(uuid.uuid4())
    producto_id = str(uuid.uuid4())

    _procesar({
        "evento": "producto_disponible",
        "usuario_id": usuario_id,
        "producto_id": producto_id,
        "nombre_producto": "Papa Nativa",
    })

    db = SessionLocal()
    try:
        notificacion = db.query(models.Notificacion).filter(
            models.Notificacion.producto_id == producto_id
        ).first()
    finally:
        db.close()

    assert notificacion is not None
    assert notificacion.pedido_id is None
    assert str(notificacion.usuario_id) == usuario_id
    assert str(notificacion.producto_id) == producto_id
    assert notificacion.tipo == "producto_disponible"
    assert "Papa Nativa" in notificacion.mensaje


# ============ El secreto de limpieza falla cerrado ============

def test_el_endpoint_de_limpieza_rechaza_a_todos_si_el_secreto_no_esta_configurado(monkeypatch):
    """Antes el guarda hacía `if cabecera != SECRETO`: con la variable de entorno sin definir
    (SECRETO = None) una petición sin cabecera (None) resultaba igual y PASABA. Ahora, sin secreto
    configurado, no pasa nadie; y con uno configurado solo pasa el correcto. Se llama a la función del
    endpoint directamente: la imagen de este servicio no trae httpx, que necesita el TestClient."""
    import pytest
    from fastapi import HTTPException

    import main

    db = SessionLocal()
    try:
        for secreto in (None, ""):
            monkeypatch.setattr(main, "QA_LIMPIEZA_SECRETO", secreto)
            for cabecera in (None, ""):
                with pytest.raises(HTTPException) as error:
                    main.eliminar_notificacion(str(uuid.uuid4()), db, x_servicio_secreto=cabecera)
                assert error.value.status_code == 403, (secreto, cabecera)

        monkeypatch.setattr(main, "QA_LIMPIEZA_SECRETO", "secreto-de-prueba")
        with pytest.raises(HTTPException) as error:
            main.eliminar_notificacion(str(uuid.uuid4()), db, x_servicio_secreto="otro")
        assert error.value.status_code == 403
        with pytest.raises(HTTPException) as error:  # el correcto llega al endpoint: no existe -> 404
            main.eliminar_notificacion(str(uuid.uuid4()), db, x_servicio_secreto="secreto-de-prueba")
        assert error.value.status_code == 404
    finally:
        db.close()


# ============ GET /notificaciones/{pedido_id}: solo los avisos del propio usuario ============

def test_el_historial_de_un_pedido_solo_devuelve_los_avisos_del_usuario_que_lo_pide():
    """Antes cualquier usuario con sesión leía las notificaciones de cualquier pedido con solo conocer su id.
    Se llama a la función del endpoint directamente: la imagen de este servicio no trae httpx (TestClient)."""
    import main

    dueno = str(uuid.uuid4())
    pedido_id = str(uuid.uuid4())
    _procesar({"evento": "pedido_creado", "pedido_id": pedido_id, "usuario_id": dueno, "comprador_nombre": "Rosa", "costo_envio": 5})

    db = SessionLocal()
    try:
        propios = main.historial_por_pedido(uuid.UUID(pedido_id), db, {"sub": dueno, "rol": "comprador"})
        ajenos = main.historial_por_pedido(uuid.UUID(pedido_id), db, {"sub": str(uuid.uuid4()), "rol": "comprador"})
        admin = main.historial_por_pedido(uuid.UUID(pedido_id), db, {"sub": str(uuid.uuid4()), "rol": "admin"})
    finally:
        db.close()

    assert len(propios) == 1 and str(propios[0].usuario_id) == dueno
    assert ajenos == []
    assert len(admin) == 1


# ============ Avisos claros al comprador ============

def _avisos_de(pedido_id):
    db = SessionLocal()
    try:
        return db.query(models.Notificacion).filter(models.Notificacion.pedido_id == pedido_id).order_by(models.Notificacion.fecha_envio).all()
    finally:
        db.close()


def test_el_camion_que_llega_le_pide_al_comprador_su_saldo_y_guarda_el_estado():
    dueno, pedido_id = str(uuid.uuid4()), str(uuid.uuid4())
    _procesar({"evento": "pedido_creado", "pedido_id": pedido_id, "usuario_id": dueno, "comprador_nombre": "Rosa",
               "modalidad_envio": "camion"})
    _procesar({"evento": "pago_confirmado", "pedido_id": pedido_id, "adelanto": True, "monto": "700.00", "saldo": "300.00"})
    _procesar({"evento": "envio_actualizado", "pedido_id": pedido_id, "estado": "en_destino", "modalidad_envio": "camion",
               "destino_ciudad": "Lima", "sacos": 60})
    _procesar({"evento": "saldo_pagado", "pedido_id": pedido_id, "monto": "300.00"})

    creado, adelanto, llegada, saldo = _avisos_de(pedido_id)
    assert "camión compartido" in creado.mensaje and "70%" in creado.mensaje
    assert adelanto.tipo == "pago_confirmado" and "S/ 700.00" in adelanto.mensaje and "S/ 300.00" in adelanto.mensaje
    assert llegada.estado == "en_destino" and "llegó a Lima" in llegada.mensaje and "saldo (30%)" in llegada.mensaje
    assert saldo.tipo == "saldo_pagado" and "S/ 300.00" in saldo.mensaje and "código de entrega" in saldo.mensaje
    # los avisos de Pagos no traen el usuario: se toma del aviso del pedido
    assert {str(a.usuario_id) for a in (adelanto, llegada, saldo)} == {dueno}


def test_un_evento_de_pagos_que_no_es_para_el_comprador_no_crea_aviso():
    pedido_id = str(uuid.uuid4())
    _procesar({"evento": "liquidacion_creada", "pedido_id": pedido_id})
    assert _avisos_de(pedido_id) == []



def test_el_aviso_del_recojo_le_llega_al_agricultor_con_su_producto_y_estado():
    agricultor, producto_id = str(uuid.uuid4()), str(uuid.uuid4())
    _procesar({"evento": "recojo_actualizado", "recojo_id": str(uuid.uuid4()), "producto_id": producto_id, "usuario_id": agricultor,
               "estado": "recogido", "modalidad": "repartidor", "producto_nombre": "papa amarilla", "repartidor_nombre": "Juan", "costo": 42.5})
    db = SessionLocal()
    try:
        [aviso] = db.query(models.Notificacion).filter(models.Notificacion.producto_id == producto_id).all()
    finally:
        db.close()
    assert (str(aviso.usuario_id), aviso.tipo, aviso.estado, aviso.pedido_id) == (agricultor, "recojo_actualizado", "recogido", None)
    assert aviso.mensaje == "Juan ya recogió tu papa amarilla y la lleva al almacén."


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


def test_el_mismo_mensaje_dos_veces_deja_un_aviso_y_un_envio(monkeypatch):
    import rabbitmq_consumer
    envios = []
    monkeypatch.setattr(rabbitmq_consumer.avisos_externos, "despachar", lambda *args, **kwargs: envios.append(args))
    pedido_id, usuario_id = str(uuid.uuid4()), str(uuid.uuid4())
    evento = {"evento": "pedido_creado", "pedido_id": pedido_id, "usuario_id": usuario_id, "items": [],
              "total": 50, "evento_id": str(uuid.uuid4())}

    _procesar(evento)
    _procesar(evento)  # RabbitMQ lo reentrega, o la bandeja de salida de Pedidos lo reenvía

    db = SessionLocal()
    try:
        assert db.query(models.Notificacion).filter(models.Notificacion.pedido_id == pedido_id).count() == 1
    finally:
        db.close()
    assert len(envios) == 1


def test_dos_eventos_distintos_del_mismo_pedido_dejan_dos_avisos():
    pedido_id = str(uuid.uuid4())
    for evento in ("pago_rechazado", "pago_confirmado"):
        _procesar({"evento": evento, "pedido_id": pedido_id, "evento_id": str(uuid.uuid4())})
    db = SessionLocal()
    try:
        assert db.query(models.Notificacion).filter(models.Notificacion.pedido_id == pedido_id).count() == 2
    finally:
        db.close()


def test_un_retiro_nuevo_le_llega_a_los_admins_y_lo_demas_al_agricultor():
    producto_id, agricultor = str(uuid.uuid4()), str(uuid.uuid4())
    base = {"producto_id": producto_id, "retiro_id": str(uuid.uuid4()), "producto_nombre": "Papa amarilla",
            "cantidad": 50, "unidad": "kg", "fecha_recojo": "2026-12-23"}
    _procesar({**base, "evento": "retiro_solicitado", "productor_nombre": "Rosa Quispe", "evento_id": str(uuid.uuid4())})
    for tipo in ("retiro_cancelado", "retiro_entregado", "retiro_por_vencer", "retiro_vencido"):
        _procesar({**base, "evento": tipo, "usuario_id": agricultor, "evento_id": str(uuid.uuid4())})
    # Sin a quién avisarle (un retiro de antes), no se guarda nada.
    _procesar({**base, "evento": "retiro_vencido", "evento_id": str(uuid.uuid4())})

    db = SessionLocal()
    try:
        avisos = db.query(models.Notificacion).filter(models.Notificacion.producto_id == producto_id).all()
    finally:
        db.close()
    [para_admins] = [a for a in avisos if a.tipo == "retiro_solicitado"]
    assert para_admins.rol_destino == "admin" and para_admins.usuario_id is None
    assert para_admins.mensaje.startswith("Rosa Quispe pidió retirar 50 kg de Papa amarilla del almacén")
    del_agricultor = sorted(a.tipo for a in avisos if a.tipo != "retiro_solicitado")
    assert del_agricultor == ["retiro_cancelado", "retiro_entregado", "retiro_por_vencer", "retiro_vencido"]
    assert all(str(a.usuario_id) == agricultor for a in avisos if a.tipo != "retiro_solicitado")
