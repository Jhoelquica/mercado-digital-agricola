"""El recorrido de scripts/probar_venta_directa.sh, que lo corre dentro de su red: un agricultor ofrece lo que entrega él
mismo, y un comprador cotiza el envío, pide, paga por transferencia y lo recibe. También lo que pasa si al agricultor se le
vencen los plazos, si varios compran a la vez y si la entrega y la devolución se cruzan.

Transporte todavía no entrega pedidos directos, así que aquí se hace su parte con lo mismo que usará él: el evento
envio_actualizado al entregar y POST /pagos/interno/{pedido_id}/devolver-por-plazo cuando se vence un plazo."""
import json
import os
import struct
import sys
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor

import httpx
import pika

from comun.conftest import token_de_prueba

PRODUCTORES, PRODUCTOS, PEDIDOS, PAGOS, CERTIFICACION = (
    os.environ[f"{servicio}_URL"] for servicio in ("PRODUCTORES", "PRODUCTOS", "PEDIDOS", "PAGOS", "CERTIFICACION"))
PUNTO = (float(os.environ["PUNTO_LATITUD"]), float(os.environ["PUNTO_LONGITUD"]))  # donde el agricultor tiene su cosecha
# Donde está el comprador: a menos de 10 km, a 80 m de ahí, a unos 15 km, a unos 60 km y en un cuarto lugar.
CERCA, AL_LADO, A_15_KM, A_60_KM, OTRO_MAS = ((-13.158712, -74.223911), (-13.158012, -74.223911), (-13.295411, -74.231311),
                                              (-13.700311, -74.231311), (-13.158712, -74.400311))
LIMA = (-12.0464, -77.0428)

web = httpx.Client(timeout=15)
respuestas = []  # (quién, qué pidió, lo que le contestaron): al final se busca ahí el punto del agricultor
bien, mal = 0, []


def ok(que: str, condicion, detalle=None) -> None:
    global bien
    if condicion:
        bien += 1
        print("OK ", que)
    else:
        mal.append(que)
        print("MAL", que, "->", json.dumps(detalle, default=str, ensure_ascii=False)[:700])


class Persona:
    """Alguien con su sesión: persona("GET", url) devuelve (código, cuerpo)."""

    def __init__(self, nombre: str, rol: str):
        self.nombre, self.id = nombre, str(uuid.uuid4())
        self.sesion = {"Authorization": f"Bearer {token_de_prueba(sub=self.id, rol=rol)}"}

    def __call__(self, metodo: str, url: str, **peticion):
        r = web.request(metodo, url, headers=self.sesion, **peticion)
        respuestas.append((self.nombre, f"{metodo} {url}", r.text))
        return r.status_code, r.json()


def esperar(funcion, segundos=25):
    """Lo que devuelve la función en cuanto sirve: lo que va por RabbitMQ tarda un poco."""
    fin = time.time() + segundos
    while time.time() < fin:
        valor = funcion()
        if valor:
            return valor
        time.sleep(0.3)
    return funcion()


def foto() -> tuple:
    """Un PNG verde de 300 x 200, hecho a mano: la imagen de Docker no trae con qué dibujar."""
    def trozo(tipo, datos):
        return struct.pack(">I", len(datos)) + tipo + datos + struct.pack(">I", zlib.crc32(tipo + datos))
    filas = (b"\0" + bytes((90, 140, 60)) * 300) * 200
    return ("foto.png", b"\x89PNG\r\n\x1a\n" + trozo(b"IHDR", struct.pack(">IIBBBBB", 300, 200, 8, 2, 0, 0, 0))
            + trozo(b"IDAT", zlib.compress(filas)) + trozo(b"IEND", b""), "image/png")


agricultor, otro_agricultor = Persona("agricultor", "productor"), Persona("otro agricultor", "productor")
comprador, vecino, admin = Persona("comprador", "comprador"), Persona("vecino", "comprador"), Persona("admin", "admin")


def cosechar(quien, productor_id, nombre, al_almacen) -> str:
    """Su borrador de 100 kg a S/ 4, con foto, y lo que va al almacén. Lo crea Productores al completar una cosecha."""
    r = web.post(f"{PRODUCTOS}/productos/interno/crear-desde-cosecha", json={
        "productor_id": productor_id, "productor_nombre": quien.nombre, "nombre": nombre, "stock": 100, "cantidad_cosechada": 100,
        "registro_produccion_id": str(uuid.uuid4()), "categoria": "tuberculo"},
        headers={"X-Servicio-Secreto": os.environ["PRODUCTORES_A_PRODUCTOS_SECRETO"]})
    producto = f"{PRODUCTOS}/productos/{r.json()['id']}"
    assert quien("PATCH", producto, json={"precio": 4, "stock": al_almacen})[0] == 200
    assert quien("POST", f"{producto}/imagenes/subir", files={"archivo": foto()})[0] == 200
    return r.json()["id"]


def entrega_a_domicilio(quien, si=True, **precios):
    latitud, longitud = PUNTO if si else (None, None)
    return quien("PUT", f"{PEDIDOS}/entregas/perfil", json={
        "entrega": si, "punto_latitud": latitud, "punto_longitud": longitud,
        "precio_10km": precios.get("a10"), "precio_25km": precios.get("a25"), "precio_region": None})


def ofrecer(quien, producto, kg):
    return quien("PUT", f"{PRODUCTOS}/productos/{producto}/oferta-directa", json={"cantidad": kg})


def en_directo(producto):
    """Los kg que quedan en la oferta directa, como los ve cualquiera; None si no se ofrece así."""
    r = web.get(f"{PRODUCTOS}/productos/{producto}")
    respuestas.append(("visitante", f"GET /productos/{producto}", r.text))
    oferta = r.json().get("oferta_directa")
    return oferta and oferta["stock"]


def en_almacen(producto):
    return next(p for p in agricultor("GET", f"{PRODUCTOS}/productos/mios")[1] if p["id"] == producto)["stock"]


def quien_entrega(quien, donde):
    return quien("POST", f"{PEDIDOS}/entregas/cotizar", json={"destino_latitud": donde[0], "destino_longitud": donde[1]})


def pedir(quien, donde=CERCA, origen="directo", **kg_por_producto):
    return quien("POST", f"{PEDIDOS}/pedidos", json={
        "comprador_nombre": f"Prueba {quien.nombre}", "comprador_telefono": "987654321", "origen": origen,
        "destino_latitud": donde[0], "destino_longitud": donde[1],
        "items": [{"producto_id": productos[nombre], "cantidad": kg} for nombre, kg in kg_por_producto.items()]})


def estado(quien, pedido):
    return quien("GET", f"{PEDIDOS}/pedidos/{pedido}")[1].get("estado")


def pago(quien, pedido):
    """Su pago, cuando Pagos ya se enteró del pedido."""
    return esperar(lambda: (lambda r: r[1] if r[0] == 200 else None)(quien("GET", f"{PAGOS}/pagos/{pedido}")))


def arrepentirse(quien, pedido):
    pago(quien, pedido)
    return quien("POST", f"{PAGOS}/pagos/{pedido}/cancelar")


def transferir(quien, pedido):
    pago(quien, pedido)
    return quien("POST", f"{PAGOS}/pagos/transferencia", data={"pedido_id": pedido, "numero_operacion": "OP12345"},
                 files={"archivo": foto()})


def revisar(pedido, decision):
    return admin("POST", f"{PAGOS}/pagos/admin/transferencias/{pedido}/{decision}", **({"json": {"motivo": "No llegó"}} if decision == "rechazar" else {}))


def comprar(quien, **kg_por_producto) -> str:
    """Un pedido directo ya pagado."""
    codigo, pedido = pedir(quien, **kg_por_producto)
    assert codigo == 200, pedido
    assert transferir(quien, pedido["id"])[0] == 200 and revisar(pedido["id"], "aprobar")[0] == 200
    assert esperar(lambda: estado(quien, pedido["id"]) == "confirmado")
    return pedido["id"]


def se_vencio(pedido, plazo, secreto="TRANSPORTE_A_PAGOS_SECRETO"):
    """Lo que hará Transporte cuando el agricultor no confirme o no entregue a tiempo."""
    return web.post(f"{PAGOS}/pagos/interno/{pedido}/devolver-por-plazo", json={"plazo": plazo},
                    headers={"X-Servicio-Secreto": os.environ[secreto]})


canal = pika.BlockingConnection(pika.ConnectionParameters(
    os.environ["RABBITMQ_HOST"],
    credentials=pika.PlainCredentials(os.environ["RABBITMQ_USER"], os.environ["RABBITMQ_PASSWORD"]))).channel()
mensajes = []  # (cola, evento): Notificaciones y Transporte no están, así que sus colas se leen aquí


def eventos(cola, tipo) -> list:
    for nombre in ("notificaciones_pedidos", "notificaciones_pagos", "notificaciones_productos", "transporte_pagos", "transporte_productos"):
        while (mensaje := canal.basic_get(nombre, auto_ack=True))[0] is not None:
            mensajes.append((nombre, json.loads(mensaje[2])))
    return [m for donde, m in mensajes if donde == cola and m["evento"] == tipo]


def entregar(pedido):
    """El aviso que mandará Transporte cuando el agricultor entregue con el PIN."""
    canal.basic_publish("eventos_envios", "", json.dumps({"evento": "envio_actualizado", "evento_id": str(uuid.uuid4()),
                                                          "pedido_id": pedido, "estado": "entregado", "modalidad_envio": "local"}))


def ganancias():
    return agricultor("GET", f"{PAGOS}/ganancias/me")[1]["movimientos"]


for url in (PRODUCTORES, PRODUCTOS, PEDIDOS, PAGOS, CERTIFICACION):
    for _ in range(120):
        try:
            if web.get(f"{url}/salud").status_code == 200:
                break
        except httpx.RequestError:
            time.sleep(0.5)
    else:
        sys.exit(f"{url} no arrancó")

print("--- El agricultor lo ofrece")
yo = agricultor("POST", f"{PRODUCTORES}/productores", json={"nombre": "Agricultor de prueba"})[1]["id"]
el_otro = otro_agricultor("POST", f"{PRODUCTORES}/productores", json={"nombre": "Otro agricultor"})[1]["id"]
productos = {"papa": cosechar(agricultor, yo, "Papa huayro", al_almacen=60),
             "oca": cosechar(otro_agricultor, el_otro, "Oca", al_almacen=100),
             "olluco": cosechar(otro_agricultor, el_otro, "Olluco", al_almacen=50)}
papa = productos["papa"]
r = ofrecer(agricultor, papa, 40)
ok("sin decir cómo entrega no puede ofrecerlo", r[0] == 409 and "primero completa cómo entregas" in r[1]["detail"], r)
r = entrega_a_domicilio(agricultor, a10=6, a25=9)
ok("dice cómo entrega: S/ 6 hasta 10 km, S/ 9 hasta 25 km, y más lejos no llega", r[0] == 200, r)
r = ofrecer(agricultor, papa, 40)
ok("ahora sí ofrece 40 kg", r[0] == 200, r)
r = agricultor("PATCH", f"{PRODUCTOS}/productos/{papa}/publicar")
ok("lo publica: 60 kg viajan al almacén y los 40 ya se pueden comprar", (r[0], r[1].get("estado"), en_directo(papa)) == (200, "en_transito", 40), r)
en_catalogo = [p.get("oferta_directa") for p in web.get(f"{PRODUCTOS}/productos").json() if p["id"] == papa]
ok("también en el catálogo", en_catalogo == [{"stock": 40}], en_catalogo)

print("--- El comprador pregunta quién le entrega")
r = quien_entrega(comprador, CERCA)
ok("cerca: el precio del primer tramo, y hoy le quedan 2 lugares por consultar",
   r == (200, {"agricultores": [{"productor_id": yo, "costo_envio": 6.0}], "destinos_que_quedan_hoy": 2}), r)
r = quien_entrega(comprador, AL_LADO)
ok("mover un poco el marcador no gasta otro lugar", r[1].get("destinos_que_quedan_hoy") == 2, r)
r = quien_entrega(comprador, A_15_KM)
ok("a 15 km: el precio del segundo tramo", r[1].get("agricultores") == [{"productor_id": yo, "costo_envio": 9.0}], r)
r = quien_entrega(comprador, A_60_KM)
ok("a 60 km no llega: no aparece", r == (200, {"agricultores": [], "destinos_que_quedan_hoy": 0}), r)
r = quien_entrega(comprador, OTRO_MAS)
ok("un cuarto lugar en el día: 429", r[0] == 429, r)
r = quien_entrega(vecino, LIMA)
ok("fuera de Ayacucho: 400, sin gastarle un lugar", r[0] == 400 and quien_entrega(vecino, CERCA)[1]["destinos_que_quedan_hoy"] == 2, r)
r = comprador("POST", f"{PEDIDOS}/pedidos/cotizar", json={"destino_latitud": CERCA[0], "destino_longitud": CERCA[1], "origen": "directo",
                                                         "items": [{"producto_id": papa, "cantidad": 10}]})
ok("su carrito: S/ 40 más S/ 6 de envío, sin decirle a qué distancia está", (r[0], r[1].get("subtotal"), r[1].get("costo_envio")) == (200, 40, 6)
   and "distancia" not in json.dumps(r[1]), r)

print("--- Lo pide")
r = pedir(comprador, papa=5)
ok("menos de S/ 30: 400", r[0] == 400 and "S/30" in r[1]["detail"], r)
r = pedir(comprador, origen="almacen", papa=10)
ok("lo que aún viaja al almacén no se compra: 409", r[0] == 409, r)
r = pedir(comprador, donde=A_60_KM, papa=10)
ok("donde el agricultor no llega: 409, sin decir a cuánto está", r[0] == 409 and "no puede entregar en ese lugar" in r[1]["detail"], r)
r = pedir(comprador, papa=41)
ok("más de lo que ofrece: 409", r[0] == 409, r)
r = pedir(comprador, oca=10)
ok("un borrador ajeno, para él, no existe: 404", r[0] == 404, r)
otro_agricultor("PATCH", f"{PRODUCTOS}/productos/{productos['oca']}/publicar")
r = pedir(comprador, oca=10)
ok("de quien no ofrece venta directa no se compra directo: 409", r[0] == 409 and "ya no está en venta directa" in r[1]["detail"], r)

codigo, primero = pedir(comprador, papa=10)
ok("pide 10 kg: sin pagar, con su envío y a nombre de su agricultor",
   codigo == 200 and (primero["estado"], float(primero["costo_envio"]), primero["origen"], primero["productor_id"]) == ("pendiente", 6, "directo", yo), primero)
ok("salen de la oferta directa y no del almacén", (en_directo(papa), en_almacen(papa)) == (30, 60))
r = pedir(comprador, papa=10)
ok("el mismo carrito retoma ese pedido, sin apartar más", r[0] == 200 and r[1]["id"] == primero["id"] and en_directo(papa) == 30, r)
r = pedir(comprador, papa=12)
ok("otro carrito: 409 con el que tiene sin pagar", r[0] == 409 and r[1]["detail"]["codigo"] == "pedido_pendiente", r)
ok("el agricultor no lo ve: no está pagado", agricultor("GET", f"{PEDIDOS}/entregas/pedidos") == (200, []))
r = pago(comprador, primero["id"])
ok("Pagos espera S/ 46", r and (float(r["monto"]), r["origen"], r["productor_id"]) == (46, "directo", yo), r)
r = arrepentirse(comprador, primero["id"])
ok("se arrepiente: el pedido se cancela y los kg vuelven a la oferta directa",
   (r[0], estado(comprador, primero["id"]), en_directo(papa), en_almacen(papa)) == (200, "cancelado", 40, 60), r)

segundo = pedir(comprador, papa=10)[1]["id"]
transferir(comprador, segundo)
ok("vuelve a pedir y transfiere: en revisión, y el agricultor sigue sin verlo",
   esperar(lambda: estado(comprador, segundo) == "en_revision") and agricultor("GET", f"{PEDIDOS}/entregas/pedidos")[1] == [])
revisar(segundo, "rechazar")
ok("el admin la rechaza: los kg vuelven a la oferta directa", esperar(lambda: estado(comprador, segundo) == "cancelado") and en_directo(papa) == 40, en_directo(papa))
transferir(comprador, segundo)
ok("transfiere otra vez: se apartan otra vez de la oferta directa", (en_directo(papa), en_almacen(papa)) == (30, 60))
revisar(segundo, "aprobar")
ok("el admin la aprueba: confirmado", esperar(lambda: estado(comprador, segundo) == "confirmado"))

print("--- El agricultor lo entrega")
r = agricultor("GET", f"{PEDIDOS}/entregas/pedidos")
visto = r[1][0] if r[1] else {}
ok("ahora sí lo ve, con a quién y dónde", (visto.get("id"), visto.get("comprador_telefono"), visto.get("destino_latitud")) == (segundo, "987654321", CERCA[0]), r)
ok("otro agricultor no", otro_agricultor("GET", f"{PEDIDOS}/entregas/pedidos") == (200, []))
r = [m.get("origen") for m in eventos("transporte_pagos", "pago_confirmado") if m["pedido_id"] == segundo]
ok("a Transporte le llega que es directo", r == ["directo"], r)
ok("todavía no gana nada: falta entregarlo", ganancias() == [])
entregar(segundo)
entregar(segundo)  # el mismo aviso dos veces: no gana dos veces
ok("lo entrega: el pedido queda entregado", esperar(lambda: estado(comprador, segundo) == "entregado"))
r = esperar(ganancias)
ok("gana la venta y el envío, cada uno menos el 10 %", sorted((m["monto_bruto"], m["comision"], m["monto_neto"]) for m in r) == [(6, 0.6, 5.4), (40, 4, 36)], r)
r = se_vencio(segundo, "entrega")
ok("lo entregado ya no se devuelve: 409", r.status_code == 409, r.text)

print("--- Se le vencen dos pedidos")
uno, dos = comprar(comprador, papa=10), comprar(vecino, papa=10)
r = se_vencio(uno, "confirmacion", secreto="PAGOS_A_PRODUCTOS_SECRETO")
ok("la devolución por plazo pide el secreto de Transporte: 403", r.status_code == 403, r.text)
r = se_vencio(uno, "confirmacion")
ok("no confirmó el primero: se devuelve el dinero y el pedido se cancela con su motivo",
   r.status_code == 200 and esperar(lambda: estado(comprador, uno) == "cancelado")
   and comprador("GET", f"{PEDIDOS}/pedidos/{uno}")[1]["motivo_cancelacion"] == "El agricultor no confirmó la entrega a tiempo", r.text)
ok("los kg vuelven a la oferta directa", esperar(lambda: en_directo(papa) == 20), en_directo(papa))
ok("con uno solo no hay pausa", agricultor("GET", f"{PEDIDOS}/entregas/perfil/estado")[1] == {"entrega": True, "pausada": False})
se_vencio(dos, "entrega")
ok("no entregó el segundo: sus entregas quedan en pausa", esperar(lambda: agricultor("GET", f"{PEDIDOS}/entregas/perfil/estado")[1]["pausada"]))
se_vencio(dos, "entrega")
time.sleep(3)
ok("repetirlo no devuelve dos veces los kg", en_directo(papa) == 30, en_directo(papa))
r = [(m["usuario_id"], m["vencidos"], m["dias"]) for m in eventos("notificaciones_pedidos", "entregas_en_pausa")]
ok("un solo aviso de la pausa", r == [(agricultor.id, 2, 30)], r)
ok("en pausa, al comprador no le aparece", quien_entrega(vecino, CERCA)[1]["agricultores"] == [])
r = pedir(vecino, papa=10)
ok("ni le puede pedir: 409", r[0] == 409 and "no puede entregar en ese lugar" in r[1]["detail"], r)
r = ofrecer(agricultor, papa, 35)
ok("en pausa no puede ofrecer más, pero sí menos", r[0] == 409 and "en pausa" in r[1]["detail"] and ofrecer(agricultor, papa, 25)[0] == 200, r)
r = admin("GET", f"{PAGOS}/pagos/admin/devoluciones")[1]["pendientes"]
ok("el admin tiene las dos devoluciones por transferir", {(d["pedido_id"], d["monto"]) for d in r} == {(uno, 46), (dos, 46)}, r)
r = admin("GET", f"{PEDIDOS}/entregas/admin/agricultores")[1][0]
ok("y al agricultor el primero de la lista, en pausa", (r["productor_id"], r["vencidos"], bool(r["pausada_en"])) == (yo, 2, True), r)
for _ in range(2):
    r = admin("POST", f"{PEDIDOS}/entregas/admin/agricultores/{yo}/reactivar")
time.sleep(2)
ok("lo reactiva: cuenta desde cero, con un solo aviso", (r[1]["vencidos"], r[1]["pausada_en"]) == (0, None)
   and len(eventos("notificaciones_pedidos", "entregas_reactivadas")) == 1, r)
r = pedir(vecino, papa=10)
ok("y le vuelven a comprar", r[0] == 200 and en_directo(papa) == 15, r)
arrepentirse(vecino, r[1]["id"])

print("--- Dos agricultores, y las dos ofertas de un producto")
entrega_a_domicilio(otro_agricultor, a10=0)
ofrecer(otro_agricultor, productos["olluco"], 50)
otro_agricultor("PATCH", f"{PRODUCTOS}/productos/{productos['olluco']}/publicar")
r = pedir(comprador, papa=10, olluco=10)
ok("lo de dos agricultores no va en un mismo pedido: 422", r[0] == 422 and "se compra aparte" in r[1]["detail"], r)
r = {a["productor_id"]: a["costo_envio"] for a in quien_entrega(comprador, CERCA)[1]["agricultores"]}
ok("los dos le entregan, cada uno con su precio (uno, gratis)", r == {yo: 6, el_otro: 0}, r)
r = pedir(comprador, olluco=10)
ok("con el envío gratis paga solo lo que compra", r[0] == 200 and float(r[1]["costo_envio"]) == 0, r)
arrepentirse(comprador, r[1]["id"])
entrega_a_domicilio(otro_agricultor, si=False)
ok("si deja de entregar, desaparece", [a["productor_id"] for a in quien_entrega(comprador, CERCA)[1]["agricultores"]] == [yo])
r = admin("PATCH", f"{PRODUCTOS}/productos/{papa}/confirmar-llegada-almacen", json={"cantidad_recibida": 58})
ok("llegan al almacén 58 de los 60 kg: la oferta directa no cambia", r[0] == 200 and (en_almacen(papa), en_directo(papa)) == (58, 25), r)
r = pedir(comprador, origen="almacen", papa=10)
ok("compra del almacén: baja solo el almacén, y no lo entrega el agricultor",
   (en_almacen(papa), en_directo(papa), r[1].get("origen"), r[1].get("productor_id")) == (48, 25, "almacen", None), r)
otra = pedir(comprador, papa=10)
ok("lo mismo pero directo es otro carrito: 409 con el que tiene sin pagar", otra[0] == 409 and otra[1]["detail"]["codigo"] == "pedido_pendiente", otra)
arrepentirse(comprador, r[1]["id"])
ok("al cancelarlo vuelve al almacén", (en_almacen(papa), en_directo(papa)) == (58, 25))

print("--- Todos a la vez")
varios = [Persona(f"comprador {i}", "comprador") for i in range(1, 7)]
with ThreadPoolExecutor(6) as hilos:
    salidas = list(hilos.map(lambda quien: pedir(quien, papa=10), varios))
hechos = [(quien, pedido["id"]) for quien, (codigo, pedido) in zip(varios, salidas) if codigo == 200]
ok("6 piden 10 kg y quedan 25: compran 2 y los demás reciben 409",
   sorted(codigo for codigo, _ in salidas) == [200, 200, 409, 409, 409, 409] and en_directo(papa) == 5, salidas)
with ThreadPoolExecutor(6) as hilos:
    list(hilos.map(lambda hecho: arrepentirse(*hecho), hechos * 3))
ok("se arrepienten, tres veces cada uno a la vez: los 25 kg vuelven una sola vez", en_directo(papa) == 25, en_directo(papa))
with ThreadPoolExecutor(3) as hilos:
    cruzados = list(hilos.map(lambda quien: comprar(quien, papa=8), varios[:3]))
    codigos = []
    for pedido, espera in zip(cruzados, (0, 0.005, 0.03)):
        devolucion = hilos.submit(se_vencio, pedido, "entrega")
        time.sleep(espera)
        entregar(pedido)
        codigos.append(devolucion.result().status_code)
time.sleep(4)
for quien, pedido, codigo in zip(varios, cruzados, codigos):
    gana = [m for m in ganancias() if m["pedido_id"] == pedido and m["estado"] != "anulado"]
    r = (codigo, pago(quien, pedido)["estado"], len(gana))
    ok(f"la entrega y el plazo vencido se cruzan: {'ganó la entrega y cobra' if codigo == 409 else 'se devolvió y no cobra'}",
       r in ((409, "aprobado", 2), (200, "reembolsado", 0)), r)

print("--- La cadena, y que el punto del agricultor no salió")
r = esperar(lambda: [b["datos"] for b in web.get(f"{CERTIFICACION}/certificacion/{papa}/historial").json() if b["evento"] == "venta_directa"])
ok("la venta directa quedó en la cadena, una vez", len(r) == 1 and "lo entrega el agricultor, sin pasar por el almacén" in r[0], r)
ok("y la cadena es válida", web.get(f"{CERTIFICACION}/certificacion/{papa}/verificar").json()["valido"] is True)
eventos("", "")
punto = [f"{abs(x):.{decimales}f}" for x in PUNTO for decimales in (3, 4, 5, 6)]
lo_dice = [(quien, que) for quien, que, texto in respuestas if any(x in texto for x in punto)]
en_su_perfil = [x for x in lo_dice if "agricultor" in x[0] and x[1].endswith("/entregas/perfil")]
ok(f"en {len(respuestas)} respuestas, solo sale en su propio perfil", en_su_perfil and lo_dice == en_su_perfil, lo_dice)
lo_dice = [m for _, m in mensajes if any(x in json.dumps(m) for x in punto)]
ok(f"en {len(mensajes)} eventos no sale", mensajes and not lo_dice, lo_dice)

print(f"{bien} bien, {len(mal)} mal")
sys.exit(1 if mal else 0)
