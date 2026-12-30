"""Textos de los avisos (mensajes.py): funciones puras, sin base de datos."""
from mensajes import (mensaje_devolucion_a_mano, mensaje_envio, mensaje_pago, mensaje_pedido_creado, mensaje_recojo,
                      soles)


def test_la_agencia_da_la_guia_donde_recoger_y_que_el_flete_se_paga_al_recoger():
    texto = mensaje_envio({"estado": "en_agencia", "modalidad_envio": "agencia", "destino_ciudad": "Lima",
                           "agencia_nombre": "Shalom", "numero_guia": "B001-123"})
    assert "Shalom" in texto and "B001-123" in texto and "Lima" in texto
    assert "DNI de quien recibe" in texto and "flete se paga al recoger" in texto


def test_el_camion_avisa_al_salir_y_al_llegar_que_toca_pagar_el_saldo():
    salio = mensaje_envio({"estado": "en_camino", "modalidad_envio": "camion", "destino_ciudad": "Lima", "sacos": 80})
    llego = mensaje_envio({"estado": "en_destino", "modalidad_envio": "camion", "destino_ciudad": "Lima"})
    assert "salió de Huamanga rumbo a Lima con tus 80 sacos" in salio
    assert "llegó a Lima" in llego and "Paga tu saldo (30%)" in llego and "código de entrega" in llego


def test_un_envio_local_pide_tener_a_mano_el_codigo():
    assert "código de entrega" in mensaje_envio({"estado": "en_camino"})
    lo_lleva_el_agricultor = mensaje_envio({"estado": "en_camino", "productor_id": "p1"})
    assert "El agricultor" in lo_lleva_el_agricultor and "código de entrega" in lo_lleva_el_agricultor
    assert "repartidor" not in lo_lleva_el_agricultor
    assert "te lo lleva el propio agricultor" in mensaje_envio({"estado": "pendiente_entrega_directa", "productor_id": "p1"})
    assert mensaje_envio({"estado": "entregado", "modalidad_envio": "local"}).startswith("Tu pedido fue entregado")


def test_un_estado_sin_texto_propio_se_muestra_legible_y_no_como_clave():
    assert mensaje_envio({"estado": "pendiente_asignacion"}) == "Tu envío cambió de estado: buscando repartidor."
    assert mensaje_envio({"estado": "algo_nuevo"}) == "Tu envío cambió de estado: algo nuevo."


def test_los_pagos_dicen_el_monto_y_lo_que_sigue():
    assert mensaje_pago({"evento": "pago_confirmado", "monto": "45.5"}) == (
        "Recibimos tu pago de S/ 45.50. Tu pedido está confirmado y ya buscamos quién lo lleve.")
    adelanto = mensaje_pago({"evento": "pago_confirmado", "adelanto": True, "monto": "700.00", "saldo": "300.00"})
    assert "adelanto de S/ 700.00" in adelanto and "(S/ 300.00)" in adelanto and "antes de descargar" in adelanto
    assert "S/ 300.00" in mensaje_pago({"evento": "saldo_pagado", "monto": "300"})


def test_un_rechazo_lleva_su_motivo_sin_doble_punto_y_dice_como_seguir():
    texto = mensaje_pago({"evento": "saldo_rechazado", "motivo": "El monto no coincide."})
    assert texto.startswith("No aprobamos la transferencia de tu saldo: El monto no coincide. Vuelve a pagarlo")
    assert mensaje_pago({"evento": "pago_rechazado"}).startswith("Tu pago no se completó. Puedes volver a pagar")
    assert mensaje_pago({"evento": "otro"}) is None


def test_el_aviso_del_pedido_depende_de_como_viaja():
    assert mensaje_pedido_creado({"comprador_nombre": "Rosa"}).startswith("Hola Rosa, registramos tu pedido.")
    assert "flete de la agencia lo pagas al recoger" in mensaje_pedido_creado({"modalidad_envio": "agencia"})
    assert mensaje_pedido_creado({"modalidad_envio": "camion"}).startswith("Registramos tu pedido en camión compartido")
    assert soles(None) is None and soles("x") is None


def test_un_pedido_que_vencio_sin_pagar_lo_dice_asi():
    texto = mensaje_pago({"evento": "pago_rechazado", "vencido": True, "motivo": "Pasaron 60 minutos sin pagar"})
    assert texto.startswith("Venció el plazo para pagar tu pedido") and "Mis Pedidos" in texto


def test_el_agricultor_sabe_como_va_el_recojo_de_su_cosecha():
    base = {"producto_nombre": "papa amarilla", "repartidor_nombre": "Juan", "modalidad": "repartidor", "costo": 42.5}
    assert mensaje_recojo({**base, "estado": "asignado"}) == "Juan aceptó recoger tu papa amarilla en tu chacra. Te llamará antes de llegar."
    assert "ya recogió tu papa amarilla" in mensaje_recojo({**base, "estado": "recogido"})
    assert "ya está en el almacén" in mensaje_recojo({**base, "estado": "en_almacen"})
    pesada = mensaje_recojo({**base, "estado": "completado"})
    assert "ya está a la venta" in pesada and "(S/ 42.50) se descontará" in pesada
    assert mensaje_recojo({**base, "modalidad": "productor", "costo": None, "estado": "completado"}) == (
        "El almacén recibió y pesó tu papa amarilla: ya está a la venta.")
    assert "no se te cobra nada" in mensaje_recojo({**base, "estado": "cancelado"})



def test_al_cancelar_un_pedido_pagado_se_dice_por_que_y_cuanto_se_devolvio():
    texto = mensaje_pago({"evento": "pago_reembolsado", "motivo": "No hubo repartidor.", "monto": "40.80", "manual": None})
    assert texto == ("Cancelamos tu pedido: No hubo repartidor. Te devolvimos S/ 40.80 al medio con que pagaste; "
                     "puede tardar unos días en verse en tu cuenta.")
    a_mano = mensaje_pago({"evento": "pago_reembolsado", "motivo": "x", "monto": "0.00", "manual": "25.00"})
    assert a_mano == ("Cancelamos tu pedido: x. Los S/ 25.00 que pagaste por transferencia te los devolvemos también por "
                      "transferencia, a la misma cuenta. Lo hacemos a mano y puede tardar unos días.")
    # Un pedido en camión con el adelanto por tarjeta y el saldo por transferencia: las dos cosas.
    mixto = mensaje_pago({"evento": "pago_reembolsado", "motivo": "x", "monto": "70.00", "manual": "30.00"})
    assert "Te devolvimos S/ 70.00 al medio con que pagaste" in mixto and "Los S/ 30.00 que pagaste por transferencia" in mixto


def test_a_los_admins_se_les_dice_cuanto_devolver_a_quien_y_con_que_operacion_pago():
    base = {"evento": "devolucion_a_mano", "pedido_id": "1a2b3c4d-0000-0000-0000-000000000000", "monto": "108.00",
            "motivo": "El agricultor no entregó el pedido a tiempo"}
    assert mensaje_devolucion_a_mano({**base, "numero_operacion": "OP-1234"}) == (
        "Falta devolver S/ 108.00 por transferencia al comprador del pedido #1a2b3c4d, que se canceló: El agricultor no "
        "entregó el pedido a tiempo. Pagó por transferencia (operación OP-1234), así que Culqi no lo devuelve: hazlo tú, a "
        "la misma cuenta.")
    sin_operacion = mensaje_devolucion_a_mano({**base, "motivo": None, "numero_operacion": None})
    assert "que se canceló. Pagó por transferencia, así que" in sin_operacion



def test_el_pago_semanal_dice_cuanto_por_donde_y_la_operacion():
    from mensajes import mensaje_cobro
    texto = mensaje_cobro({"monto": "120.50", "metodo": "yape", "numero_operacion": "OP123", "beneficiario_tipo": "productor"})
    assert texto.startswith("Te pagamos S/ 120.50 por Yape (operación OP123): lo que vendiste")
    assert "tus entregas" in mensaje_cobro({"monto": "9.00", "metodo": "transferencia", "beneficiario_tipo": "repartidor"})


# ============ H8: transporte contratado por el admin ============

def test_el_agricultor_sabe_quien_va_cuando_y_cuanto_cuesta_el_flete():
    from mensajes import mensaje_recojo
    texto = mensaje_recojo({"estado": "asignado", "contratado": True, "producto_nombre": "papa blanca",
                            "repartidor_nombre": "Juan Quispe", "transportista_placa": "ABC-123",
                            "transportista_telefono": "987654321", "fecha_programada": "2026-10-15T08:30:00",
                            "costo": 350})
    assert texto.startswith("Juan Quispe pasa a recoger tu papa blanca el jueves 15/10 a las 8:30 en el vehículo ABC-123.")
    assert "Su celular: 987654321." in texto and "El flete acordado es S/ 350.00" in texto
    assert "anula el recojo antes de que pase" in texto


def test_los_admins_saben_que_hay_que_contratar_un_transporte_y_cuando_ya_no_va():
    from mensajes import mensaje_recojo_anulado_contratado, mensaje_recojo_sin_vehiculo
    assert mensaje_recojo_sin_vehiculo({"productor_nombre": "Agro Andina", "peso_kg": 1600.0, "sacos": 32,
                                        "producto_nombre": "Papa", "distancia_km": 12.0}) == (
        "Agro Andina pidió recojo de 1 600 kg (32 sacos) de Papa, a 12 km del almacén, y ningún vehículo registrado lo "
        "carga. Contrata un transporte y asígnalo en Productos en tránsito.")
    assert mensaje_recojo_anulado_contratado({"producto_nombre": "Papa", "transportista_nombre": "Juan",
                                              "transportista_telefono": "987654321"}) == (
        "El agricultor anuló el recojo de Papa: avísale a Juan (987654321) que ya no vaya.")


# ============ «Bajar lo que mando al almacén» ============

def test_el_repartidor_sabe_que_bajo_su_recojo_o_que_ya_no_vaya():
    from mensajes import mensaje_recojo_anulado, mensaje_recojo_bajado
    base = {"producto_nombre": "Papa amarilla", "cantidad_antes": 600, "cantidad": 300, "unidad_medida": "kg", "peso_kg": 300.0,
            "sacos": 6}
    assert mensaje_recojo_bajado(base) == (
        "El agricultor bajó el recojo de Papa amarilla: ahora son 300 kg (6 sacos), no 600 kg. Abre tus recojos para ver cuánto "
        "ganas ahora.")
    en_arrobas = mensaje_recojo_bajado({**base, "unidad_medida": "arroba", "cantidad_antes": 20, "cantidad": 1, "peso_kg": 11.5})
    assert "ahora es 1 arroba (11.5 kg), no 20 arrobas." in en_arrobas
    assert "ahora son 300 kg, no 600 kg." in mensaje_recojo_bajado({**base, "sacos": None})
    assert mensaje_recojo_bajado({}) == (
        "El agricultor bajó el recojo de una cosecha: ahora es menos carga. Abre tus recojos para ver cuánto ganas ahora.")
    assert mensaje_recojo_anulado({"producto_nombre": "Papa amarilla", "motivo": "Lo anuló el agricultor."}) == (
        "Ya no vayas a recoger Papa amarilla. Lo anuló el agricultor.")
    assert mensaje_recojo_anulado({}) == "Ya no vayas a recoger esa cosecha."


def test_los_admins_acuerdan_de_nuevo_el_flete_de_lo_que_bajo():
    from mensajes import mensaje_recojo_bajado_contratado
    assert mensaje_recojo_bajado_contratado({
        "producto_nombre": "Papa", "cantidad_antes": 1600, "cantidad": 900, "unidad_medida": "kg", "peso_kg": 900, "sacos": 18,
        "flete": 350, "transportista_nombre": "Juan Quispe", "transportista_telefono": "987654321"}) == (
        "El agricultor bajó el recojo de Papa: ahora son 900 kg (18 sacos), no 1 600 kg. Acuerda de nuevo el flete (S/ 350.00) "
        "con Juan Quispe (987654321) y anótalo en Productos en tránsito.")


def test_quien_reservo_sabe_que_ya_no_viene_y_que_su_reserva_sigue():
    from mensajes import mensaje_reserva_sin_envio
    assert mensaje_reserva_sin_envio({"nombre_producto": "Papa amarilla"}) == (
        "El agricultor ya no mandará por ahora Papa amarilla, que reservaste. Tu reserva sigue: si vuelve a mandar, te avisamos "
        "cuando llegue al almacén.")


# ============ Retiros del almacén (etapa 2) ============

def test_los_avisos_de_un_retiro_dicen_cuanto_de_que_y_que_dia():
    from mensajes import mensaje_retiro
    base = {"producto_nombre": "Papa amarilla", "cantidad": 50, "unidad": "kg", "fecha_recojo": "2026-12-23"}
    assert mensaje_retiro({**base, "evento": "retiro_solicitado", "productor_nombre": "Rosa Quispe"}) == (
        "Rosa Quispe pidió retirar 50 kg de Papa amarilla del almacén y pasa a recogerlo el miércoles 23/12. "
        "Entrégaselo en Retiros del almacén.")
    assert mensaje_retiro({**base, "evento": "retiro_cancelado", "motivo": "El almacén cerró por feriado."}) == (
        "El almacén canceló tu retiro de 50 kg de Papa amarilla: El almacén cerró por feriado. "
        "Los 50 kg vuelven a estar a la venta en ChakraShop.")
    assert mensaje_retiro({**base, "evento": "retiro_entregado", "nota": "Lo recogió su hijo"}) == (
        "El almacén te entregó 50 kg de Papa amarilla: ya puedes venderlo por tu cuenta. Nota del almacén: Lo recogió su hijo.")
    assert mensaje_retiro({**base, "evento": "retiro_entregado"}).endswith("ya puedes venderlo por tu cuenta.")
    assert mensaje_retiro({**base, "evento": "retiro_por_vencer"}) == (
        "Mañana (miércoles 23/12) es el último día para recoger tu retiro de 50 kg de Papa amarilla en el almacén. "
        "Si no lo recoges, los 50 kg vuelven a la venta en ChakraShop.")
    assert mensaje_retiro({**base, "evento": "retiro_vencido"}) == (
        "No se recogió tu retiro de 50 kg de Papa amarilla el miércoles 23/12, el día que elegiste: los 50 kg vuelven a "
        "estar a la venta en ChakraShop. Si todavía lo quieres, pide otro retiro.")


def test_los_avisos_de_un_retiro_ponen_bien_las_unidades():
    from mensajes import mensaje_retiro
    assert "3 sacos de Oca" in mensaje_retiro({"evento": "retiro_entregado", "producto_nombre": "Oca", "cantidad": 3,
                                               "unidad": "saco"})
    uno = mensaje_retiro({"evento": "retiro_vencido", "producto_nombre": "Oca", "cantidad": 1, "unidad": "saco"})
    assert "1 saco de Oca" in uno and "el 1 saco vuelve" in uno
    assert mensaje_retiro({"evento": "otra_cosa"}) is None
