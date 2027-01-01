"""Los textos de los avisos. Cada uno dice qué pasó y qué tiene que hacer quien lo recibe, si algo: la clave del estado sola
("en_destino") no le dice a nadie que tiene que pagar su saldo para que descarguen su pedido.

Funciones puras (sin base ni RabbitMQ): reciben el evento tal como llega y devuelven el texto.
"""
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from comun.unidades import nombre_de_unidad

GRACIAS = "¡Gracias por comprar en ChakraShop!"
LO_ENTREGO_YO = "«En ChakraShop, lo entrego yo»"
HORAS_PERU = timedelta(hours=-5)  # Perú no cambia de hora: UTC-5 todo el año

ESTADOS_LEGIBLES = {
    "pendiente": "pendiente",
    "pendiente_asignacion": "buscando repartidor",
    "propuesto": "propuesto a un repartidor",
    "asignado": "repartidor asignado",
    "en_camino": "en camino",
    "esperando_camion": "esperando que se llene el camión",
    "en_destino": "el camión llegó a tu ciudad",
    "en_agencia": "en la agencia de tu ciudad",
    "por_confirmar": "el agricultor tiene que decir qué día te lo lleva",
    "entregado": "entregado",
    "cancelado": "cancelado",
}


def soles(valor):
    """"S/ 1500.00" (mismo formato que el resto de la aplicación), o None si el evento no trae el monto."""
    if valor is None:
        return None
    try:
        return f"S/ {Decimal(str(valor)):.2f}"
    except (InvalidOperation, ValueError):
        return None


def _con_motivo(texto, motivo):
    motivo = (motivo or "").strip().rstrip(".")
    return f"{texto}: {motivo}." if motivo else f"{texto}."


def mensaje_pedido_creado(datos):
    nombre = (datos.get("comprador_nombre") or "").strip()
    modalidad = datos.get("modalidad_envio") or "local"
    if modalidad == "camion":
        cuerpo = ("registramos tu pedido en camión compartido. Lo subimos al camión apenas se apruebe tu adelanto (70%); "
                  "el 30% restante lo pagas cuando llegue a tu ciudad, antes de descargar.")
    elif modalidad == "agencia":
        cuerpo = "registramos tu pedido por agencia de carga. Lo confirmamos apenas se apruebe tu pago; el flete de la agencia lo pagas al recoger."
    else:
        cuerpo = "registramos tu pedido. Lo confirmamos apenas se apruebe tu pago."
    return f"Hola {nombre}, {cuerpo}" if nombre else cuerpo[0].upper() + cuerpo[1:]


def mensaje_envio(datos):
    estado = datos.get("estado") or ""
    modalidad = datos.get("modalidad_envio") or "local"
    ciudad = datos.get("destino_ciudad") or "tu ciudad"
    if modalidad == "camion":
        if estado == "en_camino":
            sacos = datos.get("sacos")
            carga = f"con tus {sacos} sacos" if sacos else "con tu pedido"
            return f"El camión salió de Huamanga rumbo a {ciudad} {carga}. Te avisamos cuando llegue."
        if estado == "en_destino":
            return (f"El camión llegó a {ciudad} con tu pedido. Paga tu saldo (30%) desde Mis Pedidos para que lo descarguen; "
                    "después dale tu código de entrega al chofer.")
        if estado == "entregado":
            return f"Descargaron y entregaron tu pedido en {ciudad}. {GRACIAS}"
    elif modalidad == "agencia":
        if estado == "asignado":
            return f"Un repartidor llevará tu pedido a la agencia de carga en Huamanga, con destino a {ciudad}."
        if estado == "en_camino":
            return "Tu pedido va camino a la agencia de carga en Huamanga."
        if estado == "en_agencia":
            agencia = datos.get("agencia_nombre") or "la agencia de carga"
            guia = datos.get("numero_guia")
            return (f"Tu pedido ya está en {agencia}{f' con la guía N.º {guia}' if guia else ''}. Recógelo en su oficina de "
                    f"{ciudad} con el DNI de quien recibe; el flete se paga al recoger. Luego confírmalo en Mis Pedidos.")
        if estado == "entregado":
            return f"Recogiste tu pedido en la agencia de {ciudad}. {GRACIAS}"
    else:
        if estado == "asignado":
            return "Un repartidor aceptó tu pedido y lo va a recoger del almacén."
        if estado == "pendiente_entrega_directa":
            return "Tu pedido es grande y ningún repartidor puede cargarlo: te lo lleva el propio agricultor. Te avisamos cuando salga."
        if estado == "confirmado":  # solo un pedido directo: el agricultor dijo qué día (o lo cambió)
            dia = fecha_corta(datos.get("dia_entrega"))
            return f"El agricultor {f'te lleva tu pedido el {dia}' if dia else 'confirmó tu pedido'}. Te avisamos cuando salga."
        if estado == "en_camino" and datos.get("productor_id"):  # no hay repartidor: lo lleva el propio agricultor
            return "El agricultor ya salió a llevarte tu pedido. Ten a mano tu código de entrega de 4 dígitos: te lo pedirá al entregártelo."
        if estado == "en_camino":
            return "Tu pedido va en camino. Ten a mano tu código de entrega de 4 dígitos: el repartidor te lo pedirá."
        if estado == "entregado":
            return f"Tu pedido fue entregado. {GRACIAS}"
    legible = ESTADOS_LEGIBLES.get(estado, estado.replace("_", " "))
    return f"Tu envío cambió de estado: {legible}."


def mensaje_cobro(datos):
    """El pago semanal que ChakraShop le hizo a un agricultor o repartidor."""
    monto = soles(datos.get("monto")) or "tu pago"
    medio = "Yape" if datos.get("metodo") == "yape" else "transferencia a tu cuenta"
    operacion = (datos.get("numero_operacion") or "").strip()
    que = "tus entregas" if datos.get("beneficiario_tipo") == "repartidor" else "lo que vendiste y ya se entregó"
    return (f"Te pagamos {monto} por {medio}{f' (operación {operacion})' if operacion else ''}: {que}. "
            "El detalle está en Mis ganancias.")


DIAS_SEMANA = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")


def fecha_y_hora(iso):
    """"jueves 16/10 a las 8:00" de "2026-10-16T08:00:00" (hora de Perú tal como la escribió el admin), o None."""
    try:
        f = datetime.fromisoformat(str(iso))
    except (TypeError, ValueError):
        return None
    return f"{DIAS_SEMANA[f.weekday()]} {f.day:02d}/{f.month:02d} a las {f.hour}:{f.minute:02d}"


def hasta_cuando(iso_utc):
    """"las 18:40 del jueves 01/01", en hora de Perú, de una hora en UTC sin zona (así manda los plazos Transporte), o None."""
    try:
        f = datetime.fromisoformat(str(iso_utc)) + HORAS_PERU
    except (TypeError, ValueError):
        return None
    return f"{'la' if f.hour == 1 else 'las'} {f.hour}:{f.minute:02d} del {DIAS_SEMANA[f.weekday()]} {f.day:02d}/{f.month:02d}"


def mensaje_recojo(datos):
    """Cómo va el recojo de una cosecha en la chacra, contado al agricultor."""
    producto = datos.get("producto_nombre") or "cosecha"
    quien = datos.get("repartidor_nombre") or "El repartidor"
    estado = datos.get("estado") or ""
    if estado == "asignado" and datos.get("contratado"):
        # H8: el transporte que contrató el admin. Todo lo que el agricultor necesita, y que puede anularlo.
        cuando = fecha_y_hora(datos.get("fecha_programada"))
        placa = datos.get("transportista_placa")
        telefono = datos.get("transportista_telefono")
        flete = soles(datos.get("costo"))
        partes = [f"{quien} pasa a recoger tu {producto}{f' el {cuando}' if cuando else ''}"
                  f"{f' en el vehículo {placa}' if placa else ''}."]
        if telefono:
            partes.append(f"Su celular: {telefono}.")
        if flete:
            partes.append(f"El flete acordado es {flete}: se descuenta de lo que ganes cuando se venda. "
                          "Si no estás de acuerdo, anula el recojo antes de que pase.")
        return " ".join(partes)
    if estado == "asignado":
        return f"{quien} aceptó recoger tu {producto} en tu chacra. Te llamará antes de llegar."
    if estado == "recogido":
        return f"{quien} ya recogió tu {producto} y la lleva al almacén."
    if estado == "en_almacen":
        return f"Tu {producto} ya está en el almacén. Cuando la pesen, sale a la venta."
    if estado == "completado":
        costo = soles(datos.get("costo"))
        if datos.get("modalidad") == "repartidor" and costo:
            return f"El almacén pesó tu {producto} y ya está a la venta. El recojo ({costo}) se descontará de lo que ganes cuando se venda."
        return f"El almacén recibió y pesó tu {producto}: ya está a la venta."
    if estado == "cancelado":
        return f"Tu {producto} llegó al almacén antes de que la recogieran: anulamos el recojo y no se te cobra nada."
    legible = ESTADOS_LEGIBLES.get(estado, estado.replace("_", " "))
    return f"Tu recojo cambió de estado: {legible}."


def _kilos(valor):
    try:
        return f"{float(valor):,.1f}".rstrip("0").rstrip(".").replace(",", " ")
    except (TypeError, ValueError):
        return None


def mensaje_recojo_sin_vehiculo(datos):
    """H8, para los admins: un recojo que ningún vehículo registrado carga."""
    quien = (datos.get("productor_nombre") or "Un agricultor").strip()
    kilos = _kilos(datos.get("peso_kg"))
    sacos = datos.get("sacos")
    carga = f"{kilos} kg" + (f" ({sacos} sacos)" if sacos else "") if kilos else "su cosecha"
    producto = datos.get("producto_nombre")
    distancia = _kilos(datos.get("distancia_km"))
    return (f"{quien} pidió recojo de {carga}{f' de {producto}' if producto else ''}"
            f"{f', a {distancia} km del almacén' if distancia else ''}, y ningún vehículo registrado lo carga. "
            "Contrata un transporte y asígnalo en Productos en tránsito.")


def _cambio_de_carga(datos):
    """Lo que pasó con la carga de un recojo que bajó: "ahora son 300 kg (6 sacos), no 600 kg"."""
    ahora = _cantidad_con_unidad(datos.get("cantidad"), datos.get("unidad_medida"))
    if ahora is None:
        return "ahora es menos carga"
    if (datos.get("unidad_medida") or "kg") != "kg":  # en arrobas, unidades…: cuánto pesa
        kilos = _kilos(datos.get("peso_kg"))
        aparte = f"{kilos} kg" if kilos else None
    else:
        aparte = _cantidad_con_unidad(datos.get("sacos"), "saco")
    antes = _cantidad_con_unidad(datos.get("cantidad_antes"), datos.get("unidad_medida"))
    return (f"ahora {'es' if ahora.startswith('1 ') else 'son'} {ahora}{f' ({aparte})' if aparte else ''}"
            f"{f', no {antes}' if antes else ''}")


def mensaje_recojo_bajado(datos):
    """Para el repartidor que ya tiene ese recojo (aceptado o por responder): el agricultor manda menos."""
    producto = datos.get("producto_nombre") or "una cosecha"
    return f"El agricultor bajó el recojo de {producto}: {_cambio_de_carga(datos)}. Abre tus recojos para ver cuánto ganas ahora."


def mensaje_recojo_anulado(datos):
    """Para el repartidor que tenía ese recojo: ya no va. El motivo viene como frase de Transporte."""
    producto = datos.get("producto_nombre") or "esa cosecha"
    motivo = (datos.get("motivo") or "").strip()
    return f"Ya no vayas a recoger {producto}.{f' {motivo}' if motivo else ''}"


def mensaje_recojo_bajado_contratado(datos):
    """Para los admins: bajó la carga de un transporte contratado. El flete lo acordaron ellos: se acuerda de nuevo."""
    producto = datos.get("producto_nombre") or "su cosecha"
    nombre = datos.get("transportista_nombre") or "el conductor"
    telefono = datos.get("transportista_telefono")
    flete = soles(datos.get("flete"))
    return (f"El agricultor bajó el recojo de {producto}: {_cambio_de_carga(datos)}. Acuerda de nuevo el flete"
            f"{f' ({flete})' if flete else ''} con {nombre}{f' ({telefono})' if telefono else ''} y anótalo en Productos en "
            "tránsito.")


def mensaje_bajada_no_aplicada(datos):
    """Para el agricultor: mandó menos al almacén, pero lo que había mandado ya estaba recibido y escrito en la cadena."""
    producto = datos.get("producto_nombre") or "tu cosecha"
    bajo_a = _cantidad_con_unidad(datos.get("cantidad"), datos.get("unidad_medida"))
    vale = _cantidad_con_unidad(datos.get("cantidad_declarada"), datos.get("unidad_medida"))
    que_hizo = (f"Bajaste a {bajo_a} lo que mandas de {producto}" if bajo_a and datos.get("cantidad")
                else f"Sacaste todo lo que mandabas de {producto}")
    return f"{que_hizo}, pero el almacén ya lo había recibido: vale lo que habías mandado{f', {vale}' if vale else ''}."


def mensaje_reserva_sin_envio(datos):
    """Para quien reservó algo que venía en camino: el agricultor ya no lo manda. Su reserva sigue."""
    producto = datos.get("nombre_producto") or "el producto"
    return (f"El agricultor ya no mandará por ahora {producto}, que reservaste. Tu reserva sigue: si vuelve a mandar, te avisamos "
            "cuando llegue al almacén.")


def mensaje_recojo_anulado_contratado(datos):
    """H8, para los admins: el agricultor anuló un recojo que ya tenía un transporte contratado en camino."""
    producto = datos.get("producto_nombre") or "su cosecha"
    nombre = datos.get("transportista_nombre") or "el conductor"
    telefono = datos.get("transportista_telefono")
    return f"El agricultor anuló el recojo de {producto}: avísale a {nombre}{f' ({telefono})' if telefono else ''} que ya no vaya."


def fecha_corta(iso):
    """"martes 23/12" de "2026-12-23", o None."""
    from datetime import date
    try:
        dia = date.fromisoformat(str(iso)[:10])
    except (TypeError, ValueError):
        return None
    return f"{DIAS_SEMANA[dia.weekday()]} {dia.day:02d}/{dia.month:02d}"


def _cantidad_con_unidad(cantidad, unidad):
    """"50 kg", "3 sacos", "1 saco"; None si el evento no trae la cantidad."""
    numero = _kilos(cantidad)
    return None if numero is None else f"{numero} {nombre_de_unidad(unidad, cantidad)}"


def mensaje_retiro(datos):
    """Un retiro del almacén: el aviso para los admins de que hay uno nuevo y, para el agricultor, lo que le pasó
    (cancelado por el almacén, entregado, mañana es su último día, venció). None si el evento no es de retiros."""
    evento = datos.get("evento")
    cantidad = _cantidad_con_unidad(datos.get("cantidad"), datos.get("unidad"))
    producto = datos.get("producto_nombre") or "tu producto"
    carga = f"{cantidad} de {producto}" if cantidad else producto
    singular = not cantidad or cantidad.startswith("1 ")
    los = (f"El {cantidad}" if singular else f"Los {cantidad}") if cantidad else "Tu producto"
    vuelven = "vuelve" if singular else "vuelven"
    dia = fecha_corta(datos.get("fecha_recojo"))
    if evento == "retiro_solicitado":
        quien = (datos.get("productor_nombre") or "Un agricultor").strip()
        return (f"{quien} pidió retirar {carga} del almacén{f' y pasa a recogerlo el {dia}' if dia else ''}. "
                "Entrégaselo en Retiros del almacén.")
    if evento == "retiro_cancelado":
        return (_con_motivo(f"El almacén canceló tu retiro de {carga}", datos.get("motivo"))
                + f" {los} {vuelven} a estar a la venta en ChakraShop.")
    if evento == "retiro_entregado":
        nota = (datos.get("nota") or "").strip().rstrip(".")
        return (f"El almacén te entregó {carga}: ya puedes venderlo por tu cuenta."
                + (f" Nota del almacén: {nota}." if nota else ""))
    if evento == "retiro_por_vencer":
        return (f"Mañana{f' ({dia})' if dia else ''} es el último día para recoger tu retiro de {carga} en el almacén. "
                f"Si no lo recoges, {los.lower() if cantidad else 'tu producto'} {vuelven} a la venta en ChakraShop.")
    if evento == "retiro_vencido":
        return (f"No se recogió tu retiro de {carga}{f' el {dia}' if dia else ''}, el día que elegiste: {los.lower()} "
                f"{vuelven} a estar a la venta en ChakraShop. Si todavía lo quieres, pide otro retiro.")
    return None


SI_NO = "se cancela y le devolvemos el dinero al comprador"


def mensaje_entrega(datos):
    """Un pedido que lleva el propio agricultor, contado a él: le tocó uno, se le acaba un plazo, tiene 3 horas más, o ya no
    tiene que llevarlo. Los plazos son los de transporte/entrega_agricultor.py. None si el evento no es de estos."""
    evento = datos.get("evento")
    pedido = f"el pedido #{str(datos.get('pedido_id') or '')[:8]}"
    hasta = hasta_cuando(datos.get("entregar_antes_de")) or "que venza su plazo"
    if evento == "pedido_por_entregar":
        que = ", ".join(datos.get("productos") or [])
        if datos.get("origen") == "directo":
            confirmar = hasta_cuando(datos.get("confirmar_antes_de")) or "que venza su plazo"
            return (f"Te compraron {que or 'un producto'} {LO_ENTREGO_YO}. Di qué día lo llevas antes de {confirmar}; para "
                    f"entregarlo tienes hasta {hasta}. Si se te pasa uno de los dos plazos, el pedido {SI_NO}.")
        kilos = _kilos(datos.get("peso_total_kg"))
        carga = ", ".join(dato for dato in (que, f"{kilos} kg" if kilos else "") if dato)
        return (f"Te toca llevar un pedido grande{f': {carga}' if carga else ''}. Ningún repartidor puede cargarlo, así que "
                "recógelo en el almacén y llévaselo tú al comprador: el envío que pagó es para ti. A dónde va está en "
                "«Pedidos que llevas tú».")
    if evento == "entrega_por_vencer":
        confirmar = datos.get("plazo") == "confirmacion"
        que_falta = f"decir qué día llevas {pedido}" if confirmar else f"entregar {pedido}"
        # Solo al que ya va en camino se le dan las 3 horas más.
        y_marcalo = "" if confirmar or datos.get("estado") == "en_camino" else " Si ya saliste con él, márcalo ahora en la aplicación."
        return (f"Te quedan menos de 2 horas para {que_falta}: tienes hasta {hasta_cuando(datos.get('vence_en')) or hasta}. "
                f"Si no, {SI_NO}.{y_marcalo}")
    if evento == "entrega_prorrogada":
        return (f"Se cumplieron las 48 horas y {pedido} va en camino: te damos 3 horas más, hasta {hasta}. Es la única vez: "
                f"si no lo entregas, {SI_NO}.")
    if evento == "entrega_cancelada" and not datos.get("plazo"):
        return f"ChakraShop canceló {pedido}: ya no lo lleves."
    if evento == "entrega_cancelada":
        por_que = ("pasaron 12 horas sin que dijeras qué día lo llevabas" if datos["plazo"] == "confirmacion"
                   else "se cumplió el plazo y no se entregó")
        return (f"Se canceló {pedido}: {por_que}. No lo lleves: le devolvemos el dinero al comprador. Si se te vencen varios "
                "pedidos, tus entregas quedan en pausa.")
    if evento == "entrega_a_un_repartidor":
        return (f"Ya no vayas por {pedido}: encontramos un repartidor que puede cargarlo. Si al final no lo toma, te "
                "avisamos.")
    return None


def mensaje_demora(datos):
    """Para el comprador: se cumplieron las 48 horas y el agricultor todavía va en camino."""
    return (f"El agricultor va en camino con tu pedido: tiene hasta {hasta_cuando(datos.get('entregar_antes_de')) or 'dentro de 3 horas'} "
            "para entregártelo. Si no llega, cancelamos el pedido y te devolvemos tu dinero.")


def mensaje_entregas_en_pausa(datos, para_los_admins=False):
    vencidos = datos.get("vencidos") or "varios"
    cuantos = f"{'venció' if vencidos == 1 else 'vencieron'} {vencidos} pedido{'' if vencidos == 1 else 's'}"
    en_dias = f" en {datos['dias']} días" if datos.get("dias") else ""
    if para_los_admins:
        quien = (datos.get("productor_nombre") or "un agricultor").strip()
        return f"Pausamos las entregas de {quien}: se le {cuantos}{en_dias}. Habla con el agricultor antes de reactivarlas."
    return (f"Pausamos tus entregas: se te {cuantos}{en_dias}. Por ahora nadie te puede comprar {LO_ENTREGO_YO}; lo del "
            "almacén se sigue vendiendo. Los pedidos que ya tienes, entrégalos igual.")


def mensaje_entregas_reactivadas(datos):
    return f"Reactivamos tus entregas: ya te pueden volver a comprar {LO_ENTREGO_YO}."


def mensaje_pago(datos):
    """El texto de un evento de Pagos, o None si no es uno que se le avise al comprador."""
    evento = datos.get("evento")
    monto = soles(datos.get("monto"))
    de_monto = f" de {monto}" if monto else ""
    if evento == "pago_confirmado":
        if datos.get("adelanto"):
            saldo = soles(datos.get("saldo"))
            return (f"Recibimos tu adelanto{de_monto}. Tu pedido ya está en un camión compartido: sale cuando junte su carga "
                    f"y te avisamos. El resto{f' ({saldo})' if saldo else ''} lo pagas al llegar, antes de descargar.")
        if datos.get("origen") == "directo":  # los plazos, en transporte/entrega_agricultor.py
            return (f"Recibimos tu pago{de_monto}. Tu pedido te lo lleva el propio agricultor: tiene 12 horas para decirte qué "
                    "día y 48 horas para entregártelo. Si no cumple, te devolvemos todo tu dinero.")
        return f"Recibimos tu pago{de_monto}. Tu pedido está confirmado y ya buscamos quién lo lleve."
    if evento == "saldo_pagado":
        return f"Recibimos tu saldo{de_monto}. Ya pueden descargar tu pedido: dale tu código de entrega al chofer."
    if evento == "pago_reembolsado":
        motivo = (datos.get("motivo") or "").strip().rstrip(".")
        partes = [f"Cancelamos tu pedido{': ' + motivo if motivo else ''}."]
        devuelto = soles(datos.get("monto"))
        if devuelto and float(datos.get("monto")) > 0:
            partes.append(f"Te devolvimos {devuelto} al medio con que pagaste; puede tardar unos días en verse en tu cuenta.")
        manual = soles(datos.get("manual"))
        if manual:
            partes.append(f"Los {manual} que pagaste por transferencia te los devolvemos también por transferencia, a la "
                          "misma cuenta. Lo hacemos a mano y puede tardar unos días.")
        return " ".join(partes)
    if evento == "devolucion_hecha":
        dia = "/".join(reversed(str(datos.get("fecha") or "").split("-")))
        return (f"Ya te devolvimos {monto or 'tu dinero'} por transferencia, a la misma cuenta con que pagaste "
                f"(operación {datos.get('numero_operacion')}, del {dia}).")
    if evento == "pago_rechazado" and datos.get("vencido"):
        return ("Venció el plazo para pagar tu pedido y los productos volvieron al catálogo. Si siguen disponibles, "
                "puedes pagarlo desde Mis Pedidos.")
    if evento == "pago_rechazado":
        return _con_motivo("Tu pago no se completó", datos.get("motivo")) + " Puedes volver a pagar tu pedido desde Mis Pedidos."
    if evento == "saldo_rechazado":
        return (_con_motivo("No aprobamos la transferencia de tu saldo", datos.get("motivo"))
                + " Vuelve a pagarlo desde Mis Pedidos para que descarguen tu pedido.")
    return None


def mensaje_devolucion_a_mano(datos):
    """Para los admins: un pedido pagado por transferencia se canceló y su dinero lo tiene que devolver una persona."""
    monto = soles(datos.get("monto")) or "lo pagado"
    pedido = str(datos.get("pedido_id") or "")[:8]
    operacion = (datos.get("numero_operacion") or "").strip()
    return (_con_motivo(f"Falta devolver {monto} por transferencia al comprador del pedido #{pedido}, que se canceló",
                        datos.get("motivo"))
            + f" Pagó por transferencia{f' (operación {operacion})' if operacion else ''}, así que Culqi no lo devuelve: "
              "hazlo tú, a la misma cuenta.")
