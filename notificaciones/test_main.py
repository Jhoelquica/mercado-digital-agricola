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


# ============ Una devolución que hay que hacer a mano: para los admins, no para el comprador ============

def test_la_devolucion_a_mano_les_llega_a_los_admins_y_no_al_comprador(monkeypatch):
    import avisos_externos
    mandados = []
    monkeypatch.setattr(avisos_externos, "despachar", lambda usuario_id, tipo, mensaje, rol=None: mandados.append((tipo, usuario_id, rol)))
    pedido_id, comprador = str(uuid.uuid4()), str(uuid.uuid4())
    a_mano = {"evento": "devolucion_a_mano", "pedido_id": pedido_id, "monto": "108.00", "motivo": "x", "numero_operacion": "OP-1234"}
    # Hay uno antes y otro después del primer aviso del comprador: ninguno se le atribuye a él...
    _procesar({**a_mano, "evento_id": str(uuid.uuid4())})
    _procesar({"evento": "pedido_creado", "pedido_id": pedido_id, "usuario_id": comprador, "evento_id": str(uuid.uuid4())})
    _procesar({**a_mano, "evento_id": str(uuid.uuid4())})
    # ... y los que siguen, que no dicen de quién son, encuentran al comprador aunque el primero del pedido sea de los admins.
    _procesar({"evento": "pago_reembolsado", "pedido_id": pedido_id, "motivo": "x", "monto": "0.00", "manual": "108.00",
               "evento_id": str(uuid.uuid4())})

    de_los_admins = [a for a in _avisos_de(pedido_id) if a.tipo == "devolucion_a_mano"]
    del_comprador = [a for a in _avisos_de(pedido_id) if a.tipo != "devolucion_a_mano"]
    assert [(a.rol_destino, a.usuario_id) for a in de_los_admins] == [("admin", None)] * 2
    assert {(a.tipo, str(a.usuario_id), a.rol_destino) for a in del_comprador} == {
        ("pedido_creado", comprador, None), ("pago_reembolsado", comprador, None)}
    # Al celular, lo mismo: el de los admins va al rol y nunca al comprador.
    assert {(tipo, str(usuario), rol) for tipo, usuario, rol in mandados} == {
        ("devolucion_a_mano", "None", "admin"), ("pedido_creado", comprador, None), ("pago_reembolsado", comprador, None)}


def test_cuando_el_admin_ya_la_devolvio_se_entera_el_comprador_y_no_los_admins():
    pedido_id, comprador = str(uuid.uuid4()), str(uuid.uuid4())
    _procesar({"evento": "pedido_creado", "pedido_id": pedido_id, "usuario_id": comprador, "evento_id": str(uuid.uuid4())})
    _procesar({"evento": "devolucion_hecha", "pedido_id": pedido_id, "monto": "53.00", "numero_operacion": "DEV-9001",
               "fecha": "2026-12-23", "evento_id": str(uuid.uuid4())})
    [aviso] = [a for a in _avisos_de(pedido_id) if a.tipo == "devolucion_hecha"]
    assert (str(aviso.usuario_id), aviso.rol_destino) == (comprador, None)
    assert aviso.mensaje == ("Ya te devolvimos S/ 53.00 por transferencia, a la misma cuenta con que pagaste (operación "
                             "DEV-9001, del 23/12/2026).")


def test_todo_aviso_que_sale_al_celular_tiene_su_titulo(monkeypatch):
    """Un tipo sin título sale como "ChakraShop · Aviso": quien lo recibe no sabe de qué se trata sin abrirlo."""
    import avisos_externos
    tipos = set()
    monkeypatch.setattr(avisos_externos, "despachar", lambda usuario_id, tipo, mensaje, rol=None: tipos.add(tipo))
    for evento in ("pedido_creado", "envio_actualizado", "producto_disponible", "recojo_actualizado", "recojo_sin_vehiculo",
                   "recojo_anulado_contratado", "retiro_solicitado", "retiro_cancelado", "retiro_entregado", "retiro_por_vencer",
                   "retiro_vencido", "pago_a_beneficiario", "pago_confirmado", "saldo_pagado", "pago_rechazado", "saldo_rechazado",
                   "pago_reembolsado", "devolucion_a_mano", "devolucion_hecha", "recojo_bajado", "recojo_anulado",
                   "recojo_bajado_contratado", "reserva_sin_envio", "pedido_por_entregar", "entrega_por_vencer",
                   "entrega_prorrogada", "entrega_demorada", "entrega_cancelada", "entrega_a_un_repartidor", "entregas_en_pausa",
                   "entregas_reactivadas", "bajada_no_aplicada"):
        _procesar({"evento": evento, "pedido_id": str(uuid.uuid4()), "producto_id": str(uuid.uuid4()),
                   "usuario_id": str(uuid.uuid4()), "evento_id": str(uuid.uuid4())})
    assert len(tipos) == 32 and tipos == set(avisos_externos.TITULOS)


def test_lo_que_baja_un_recojo_se_le_dice_solo_a_quien_le_toca():
    """Al repartidor que lo tiene, o a los admins si el transporte es contratado; a quien lo reservó, que ya no viene."""
    repartidor, comprador, producto_id = (str(uuid.uuid4()) for _ in range(3))
    bajado = {"producto_id": producto_id, "producto_nombre": "Papa", "cantidad_antes": 600, "cantidad": 300, "unidad_medida": "kg",
              "peso_kg": 300, "sacos": 6}
    for mensaje in ({**bajado, "evento": "recojo_bajado", "usuario_id": repartidor},
                    {**bajado, "evento": "recojo_bajado_contratado", "transportista_nombre": "Juan"},
                    {"evento": "recojo_anulado", "producto_id": producto_id, "usuario_id": repartidor, "producto_nombre": "Papa",
                     "motivo": "Lo anuló el agricultor."},
                    {"evento": "reserva_sin_envio", "producto_id": producto_id, "usuario_id": comprador, "nombre_producto": "Papa"}):
        evento_id = str(uuid.uuid4())
        for _ in range(2):  # un repetido no se guarda dos veces
            _procesar({**mensaje, "evento_id": evento_id})
    db = SessionLocal()
    try:
        avisos = db.query(models.Notificacion).filter(models.Notificacion.producto_id == producto_id).all()
        assert sorted((a.tipo, str(a.usuario_id) if a.usuario_id else None, a.rol_destino) for a in avisos) == sorted([
            ("recojo_bajado", repartidor, None), ("recojo_anulado", repartidor, None),
            ("recojo_bajado_contratado", None, "admin"), ("reserva_sin_envio", comprador, None)])
    finally:
        db.close()


# ============ Lo que entrega el propio agricultor: cada aviso, solo a quien le toca ============

DE_LA_ENTREGA = ("pedido_por_entregar", "entrega_por_vencer", "entrega_prorrogada", "entrega_cancelada", "entrega_a_un_repartidor")


def test_los_avisos_de_la_entrega_son_del_agricultor_y_los_del_pedido_siguen_siendo_del_comprador():
    """Los dos tienen avisos del mismo pedido: los que no dicen de quién son (los de Pagos y los del envío) son del comprador,
    también si el agricultor recibió el suyo antes."""
    pedido_id, comprador, agricultor = (str(uuid.uuid4()) for _ in range(3))
    for tipo in DE_LA_ENTREGA:
        _procesar({"evento": tipo, "pedido_id": pedido_id, "usuario_id": agricultor, "evento_id": str(uuid.uuid4())})
    _procesar({"evento": "pedido_creado", "pedido_id": pedido_id, "usuario_id": comprador, "evento_id": str(uuid.uuid4())})
    del_comprador = ("pago_confirmado", "envio_actualizado", "entrega_demorada", "pago_reembolsado")
    for tipo in del_comprador:
        _procesar({"evento": tipo, "pedido_id": pedido_id, "estado": "confirmado", "evento_id": str(uuid.uuid4())})
    _procesar({"evento": "pedido_por_entregar", "pedido_id": pedido_id, "evento_id": str(uuid.uuid4())})  # sin decir a quién: nada

    de_quien = {(a.tipo, str(a.usuario_id), a.rol_destino) for a in _avisos_de(pedido_id)}
    assert de_quien == ({(tipo, agricultor, None) for tipo in DE_LA_ENTREGA}
                        | {(tipo, comprador, None) for tipo in ("pedido_creado", *del_comprador)})


def test_la_pausa_le_llega_al_agricultor_y_a_los_admins_y_una_sola_vez(monkeypatch):
    import avisos_externos
    mandados = []
    monkeypatch.setattr(avisos_externos, "despachar", lambda usuario_id, tipo, mensaje, rol=None: mandados.append((usuario_id, rol)))
    agricultor, evento_id = str(uuid.uuid4()), str(uuid.uuid4())
    for _ in range(2):  # RabbitMQ lo reentrega
        _procesar({"evento": "entregas_en_pausa", "usuario_id": agricultor, "productor_id": str(uuid.uuid4()),
                   "productor_nombre": f"Rosa {agricultor}", "vencidos": 2, "dias": 30, "evento_id": evento_id})
    _procesar({"evento": "entregas_reactivadas", "usuario_id": agricultor, "productor_nombre": "Rosa", "evento_id": str(uuid.uuid4())})
    db = SessionLocal()
    try:
        suyos = db.query(models.Notificacion.tipo).filter(models.Notificacion.usuario_id == agricultor).all()
        de_los_admins = db.query(models.Notificacion).filter(models.Notificacion.rol_destino == "admin",
                                                             models.Notificacion.mensaje.contains(agricultor)).all()
    finally:
        db.close()
    assert sorted(t for (t,) in suyos) == ["entregas_en_pausa", "entregas_reactivadas"]
    assert [(a.tipo, a.usuario_id) for a in de_los_admins] == [("entregas_en_pausa", None)]
    assert mandados == [(agricultor, None), (None, "admin"), (agricultor, None)]


def test_la_bajada_que_llego_tarde_se_le_dice_al_agricultor_con_su_producto():
    agricultor, producto_id = str(uuid.uuid4()), str(uuid.uuid4())
    _procesar({"evento": "bajada_no_aplicada", "recojo_id": str(uuid.uuid4()), "producto_id": producto_id, "usuario_id": agricultor,
               "producto_nombre": "Tarwi", "cantidad": 5, "cantidad_declarada": 8, "unidad_medida": "kg", "evento_id": str(uuid.uuid4())})
    db = SessionLocal()
    try:
        [aviso] = db.query(models.Notificacion).filter(models.Notificacion.producto_id == producto_id).all()
    finally:
        db.close()
    assert (aviso.tipo, str(aviso.usuario_id), aviso.pedido_id) == ("bajada_no_aplicada", agricultor, None)
    assert aviso.mensaje.startswith("Bajaste a 5 kg lo que mandas de Tarwi")
