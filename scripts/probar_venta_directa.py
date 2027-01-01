"""El recorrido de scripts/probar_venta_directa.sh, que lo corre dentro de su red: un agricultor ofrece lo que entrega él
mismo, y un comprador cotiza el envío, pide, paga por transferencia y lo recibe con su código. También lo que pasa si al
agricultor se le vencen los plazos, si varios compran a la vez y si la entrega y el plazo vencido se cruzan; y lo que manda al
almacén: pedir que lo recojan, mandar menos mientras lo tiene él y llevar él mismo el pedido que ningún vehículo carga.

Corre con la imagen y la base de Transporte, como una réplica más: así adelanta la hora de un plazo y hace la pasada del
trabajo que los vence (trabajos.una_pasada) sin esperar el minuto que tarda. Al final, la conciliación (conciliacion.py) no
tiene que encontrar nada a medias entre los servicios."""
import json
import os
import struct
import sys
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import httpx
import pika
import psycopg2

import conciliacion
import models
import trabajos
from comun.conftest import token_de_prueba
from comun.database import SessionLocal
from entrega_agricultor import dia_en_peru

PRODUCTORES, PRODUCTOS, PEDIDOS, PAGOS, CERTIFICACION, TRANSPORTE = SERVICIOS = [
    os.environ[f"{servicio}_URL"] for servicio in ("PRODUCTORES", "PRODUCTOS", "PEDIDOS", "PAGOS", "CERTIFICACION", "TRANSPORTE")]
PUNTO = (float(os.environ["PUNTO_LATITUD"]), float(os.environ["PUNTO_LONGITUD"]))  # donde el agricultor tiene su cosecha
# Donde está el comprador: a menos de 10 km, a 80 m de ahí, a unos 15 km, a unos 60 km y en un cuarto lugar.
CERCA, AL_LADO, A_15_KM, A_60_KM, OTRO_MAS = ((-13.158712, -74.223911), (-13.158012, -74.223911), (-13.295411, -74.231311),
                                              (-13.700311, -74.231311), (-13.158712, -74.400311))
LIMA = (-12.0464, -77.0428)
CHACRA = {"latitud": -13.220117, "longitud": -74.210311}  # donde recogen lo que manda al almacén: no es su punto de entrega
HOY = dia_en_peru(datetime.utcnow())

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


def mi_producto(producto):
    """Como lo ve el agricultor en Mis productos."""
    return next(p for p in agricultor("GET", f"{PRODUCTOS}/productos/mios")[1] if p["id"] == producto)


def en_almacen(producto):
    return mi_producto(producto)["stock"]


def manda_y_le_queda(producto) -> tuple:
    """Los kg que declara su envío en camino al almacén (None si no hay) y los que le quedan por vender."""
    fuera = mi_producto(producto)["fuera"]
    return (fuera["envio_en_camino"] or {}).get("cantidad"), fuera["disponible"]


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
    """Un pedido ya pagado (directo, si no se dice otra cosa)."""
    codigo, pedido = pedir(quien, **kg_por_producto)
    assert codigo == 200, pedido
    assert transferir(quien, pedido["id"])[0] == 200 and revisar(pedido["id"], "aprobar")[0] == 200
    assert esperar(lambda: estado(quien, pedido["id"]) == "confirmado")
    return pedido["id"]


def envio_de(quien, pedido):
    """El envío de su pedido, cuando Transporte ya lo creó y decidió quién lo lleva (hasta ahí está "pendiente"). El comprador
    ve ahí el código que dicta al recibirlo."""
    return esperar(lambda: (lambda r: r[1] if r[0] == 200 and r[1]["estado"] != "pendiente" else None)(
        quien("GET", f"{TRANSPORTE}/envios/{pedido}")))


def por_entregar(quien) -> list:
    return quien("GET", f"{TRANSPORTE}/envios/por-entregar")[1]


def dice_el_dia(quien, envio, dia):
    return quien("POST", f"{TRANSPORTE}/envios/{envio['id']}/confirmar", json={"dia": str(dia)})


def sale(envio, estado="en_camino"):
    return agricultor("PATCH", f"{TRANSPORTE}/envios/{envio['id']}/estado", json={"estado": estado})


def entrega(envio, codigo=None):
    return agricultor("POST", f"{TRANSPORTE}/envios/{envio['id']}/entregar", data={"pin": codigo or envio["pin_entrega"]},
                      files={"foto": foto()})


def le_faltan(pedido, plazo, horas):
    """Mueve la hora en que se le vence un plazo a ese envío; con horas negativas, ya se le venció."""
    with SessionLocal() as db:
        db.query(models.Envio).filter(models.Envio.pedido_id == pedido).update({plazo: datetime.utcnow() + timedelta(hours=horas)})
        db.commit()


def tres_pasadas():
    """El trabajo de los plazos en tres réplicas a la vez, como en el despliegue."""
    with ThreadPoolExecutor(3) as hilos:
        list(hilos.map(lambda _: trabajos.una_pasada(), range(3)))


def devolver_por_plazo(pedido, plazo, secreto="TRANSPORTE_A_PAGOS_SECRETO"):
    """Lo que Transporte le pide a Pagos cuando se vence un plazo."""
    return web.post(f"{PAGOS}/pagos/interno/{pedido}/devolver-por-plazo", json={"plazo": plazo},
                    headers={"X-Servicio-Secreto": os.environ[secreto]})


def pedir_recojo(quien, producto, **como):
    return quien("POST", f"{TRANSPORTE}/recojos", json={"producto_id": producto, **como})


def bajar(recojo, kg):
    """Manda menos de lo que iba en ese recojo."""
    return agricultor("POST", f"{TRANSPORTE}/recojos/{recojo['id']}/bajar", json={"cantidad": kg})


def bajar_sin_recojo(envio, kg):
    return agricultor("POST", f"{PRODUCTOS}/productos/envios-almacen/{envio['id']}/bajar", json={"cantidad": kg})


def el_repartidor(que, recojo):
    return repartidor("POST", f"{TRANSPORTE}/recojos/{recojo['id']}/{que}")


def llega(envio, kg):
    """El admin lo pesa con esa pantalla a la vista: su cantidad declarada es la que tenía el envío al mirarlo."""
    return admin("PATCH", f"{PRODUCTOS}/productos/envios-almacen/{envio['id']}/confirmar-llegada",
                 json={"cantidad_recibida": kg, "cantidad_declarada": envio["cantidad"]})


canal = pika.BlockingConnection(pika.ConnectionParameters(
    os.environ["RABBITMQ_HOST"],
    credentials=pika.PlainCredentials(os.environ["RABBITMQ_USER"], os.environ["RABBITMQ_PASSWORD"]))).channel()
mensajes = []  # (de quién, evento): Notificaciones no está, así que sus colas se leen aquí


def avisos(de, tipo) -> list:
    """Lo que ya le llegó a Notificaciones de ese tipo, de "pedidos", "pagos", "productos" o "envios"."""
    for nombre in ("pedidos", "pagos", "productos", "envios"):
        while (mensaje := canal.basic_get(f"notificaciones_{nombre}", auto_ack=True))[0] is not None:
            mensajes.append((nombre, json.loads(mensaje[2])))
    return [m for quien, m in mensajes if quien == de and m["evento"] == tipo]


def esperar_avisos(de, tipo, cuantos=1) -> list:
    return esperar(lambda: (lambda llegaron: llegaron if len(llegaron) >= cuantos else None)(avisos(de, tipo))) or avisos(de, tipo)


def ganancias(quien=None, pedido=None) -> list:
    movimientos = (quien or agricultor)("GET", f"{PAGOS}/ganancias/me")[1]["movimientos"]
    return [m for m in movimientos if pedido in (None, m["pedido_id"])]


def debe_de_recojos() -> float:
    """Lo que el agricultor debe de sus recojos: se le descuenta de sus ventas."""
    return agricultor("GET", f"{PAGOS}/ganancias/me")[1]["resumen"]["deuda_recojos"]


for url in SERVICIOS:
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
r = esperar(lambda: por_entregar(agricultor))
visto = r[0] if r else {"pedido": {}}
ok("ahora sí lo ve: por confirmar, con a quién y dónde, y sin el código del comprador",
   (visto.get("pedido_id"), visto.get("estado"), visto["pedido"].get("comprador_telefono"), visto["pedido"].get("destino_latitud"))
   == (segundo, "por_confirmar", "987654321", CERCA[0]) and "pin_entrega" not in visto, r)
ok("otro agricultor no", (por_entregar(otro_agricultor), otro_agricultor("GET", f"{PEDIDOS}/entregas/pedidos")) == ([], (200, [])))
r = [(m["usuario_id"], m["productos"]) for m in esperar_avisos("envios", "pedido_por_entregar")]
ok("se le avisa que lo tiene que llevar", r == [(agricultor.id, ["Papa huayro"])], r)
envio = envio_de(comprador, segundo)
ok("el comprador ve su código; otro comprador, ni el envío",
   len(envio["pin_entrega"]) == 4 and vecino("GET", f"{TRANSPORTE}/envios/{segundo}")[0] == 403, envio)
r = sale(envio)
ok("no puede salir sin decir qué día lo lleva: 409", r[0] == 409 and "qué día" in r[1]["detail"], r)
r = dice_el_dia(agricultor, envio, HOY + timedelta(days=5))
ok("ni decir un día fuera de las 48 horas: 422", r[0] == 422 and "48 horas" in r[1]["detail"], r)
r = dice_el_dia(otro_agricultor, envio, HOY)
ok("otro agricultor no lo puede confirmar: 403", r[0] == 403, r)
r = dice_el_dia(agricultor, envio, HOY + timedelta(days=1))
ok("dice que mañana: confirmado", (r[0], r[1].get("estado"), r[1].get("dia_entrega")) == (200, "confirmado", str(HOY + timedelta(days=1))), r)
r = sale(envio)
ok("sale con el pedido", (r[0], r[1].get("estado")) == (200, "en_camino"), r)
r = entrega(envio, codigo=f"{(int(envio['pin_entrega']) + 1) % 10000:04d}")
ok("con otro código no se entrega: 400", r[0] == 400 and "no coincide" in r[1]["detail"], r)
ok("todavía no gana nada: falta entregarlo", ganancias() == [])
r = entrega(envio)
ok("con el código y una foto, sí: el pedido queda entregado",
   (r[0], r[1].get("estado"), bool(r[1].get("foto_entrega_url"))) == (200, "entregado", True) and esperar(lambda: estado(comprador, segundo) == "entregado"), r)
r = entrega(envio)
ok("una sola vez: 409", r[0] == 409, r)
r = [m for m in esperar_avisos("envios", "envio_actualizado", 3) if m["estado"] == "entregado"]
canal.basic_publish("eventos_envios", "", json.dumps(r[0]))  # RabbitMQ entrega «al menos una vez»: el mismo mensaje, repetido
r = esperar(ganancias)
ok("gana la venta y el envío, cada uno menos el 10 %", sorted((m["monto_bruto"], m["comision"], m["monto_neto"]) for m in r) == [(6, 0.6, 5.4), (40, 4, 36)], r)
r = devolver_por_plazo(segundo, "entrega")
ok("lo entregado ya no se devuelve: 409", r.status_code == 409, r.text)

print("--- Se le vencen dos pedidos")
uno, dos = comprar(comprador, papa=10), comprar(vecino, papa=10)
envio_uno, envio_dos = envio_de(comprador, uno), envio_de(vecino, dos)
r = devolver_por_plazo(uno, "confirmacion", secreto="PAGOS_A_PRODUCTOS_SECRETO")
ok("la devolución por plazo pide el secreto de Transporte: 403", r.status_code == 403, r.text)
le_faltan(uno, "confirmar_antes_de", horas=1)
tres_pasadas()
le_faltan(uno, "confirmar_antes_de", horas=-1)
tres_pasadas()
ok("no confirmó el primero: se devuelve el dinero y el pedido se cancela con su motivo",
   esperar(lambda: estado(comprador, uno) == "cancelado") and pago(comprador, uno)["estado"] == "reembolsado"
   and comprador("GET", f"{PEDIDOS}/pedidos/{uno}")[1]["motivo_cancelacion"] == "El agricultor no confirmó la entrega a tiempo", envio_de(comprador, uno))
ok("los kg vuelven a la oferta directa", esperar(lambda: en_directo(papa) == 20), en_directo(papa))
ok("con uno solo no hay pausa", agricultor("GET", f"{PEDIDOS}/entregas/perfil/estado")[1] == {"entrega": True, "pausada": False})
r = entrega(envio_uno)
ok("ya no lo puede entregar: 409", r[0] == 409 and "se canceló" in r[1]["detail"], r)
dice_el_dia(agricultor, envio_dos, HOY)
sale(envio_dos)
le_faltan(dos, "entregar_antes_de", horas=-1)
tres_pasadas()
r = envio_de(vecino, dos)
quedan = datetime.fromisoformat(r["entregar_antes_de"]) - datetime.utcnow()
ok("el segundo ya iba en camino a las 48 horas: no se cancela, tiene 3 horas más",
   r["estado"] == "en_camino" and timedelta(hours=2, minutes=58) < quedan <= timedelta(hours=3), (r, quedan))
r = [(tipo, m.get("usuario_id"), m["pedido_id"]) for tipo in ("entrega_prorrogada", "entrega_demorada") for m in esperar_avisos("envios", tipo)]
ok("se les avisa una vez al agricultor y una al comprador, con tres réplicas a la vez",
   r == [("entrega_prorrogada", agricultor.id, dos), ("entrega_demorada", None, dos)], r)
le_faltan(dos, "entregar_antes_de", horas=-1)
tres_pasadas()
ok("tampoco lo entregó en esas 3 horas: se cancela, y con dos sus entregas quedan en pausa",
   esperar(lambda: agricultor("GET", f"{PEDIDOS}/entregas/perfil/estado")[1]["pausada"]), envio_de(vecino, dos))
tres_pasadas()
devolver_por_plazo(dos, "entrega")
time.sleep(3)
ok("repetirlo no devuelve dos veces los kg", en_directo(papa) == 30, en_directo(papa))
r = [(m["usuario_id"], m["pedido_id"], m["plazo"]) for m in avisos("envios", "entrega_por_vencer")]
ok("un solo aviso de que se le vencía, con tres réplicas a la vez", r == [(agricultor.id, uno, "confirmacion")], r)
r = [(m["usuario_id"], m["pedido_id"], m["plazo"]) for m in avisos("envios", "entrega_cancelada")]
ok("y uno por cada pedido que ya no tiene que llevar", r == [(agricultor.id, uno, "confirmacion"), (agricultor.id, dos, "entrega")], r)
r = [(m["usuario_id"], m["vencidos"], m["dias"]) for m in avisos("pedidos", "entregas_en_pausa")]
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
   and len(avisos("pedidos", "entregas_reactivadas")) == 1, r)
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
r = admin("PATCH", f"{PRODUCTOS}/productos/{papa}/confirmar-llegada-almacen", json={"cantidad_recibida": 58, "cantidad_declarada": 60})
ok("llegan al almacén 58 de los 60 kg: la oferta directa no cambia", r[0] == 200 and (en_almacen(papa), en_directo(papa)) == (58, 25), r)
r = pedir(comprador, origen="almacen", papa=10)
ok("compra del almacén: baja solo el almacén, y no lo entrega el agricultor",
   (en_almacen(papa), en_directo(papa), r[1].get("origen"), r[1].get("productor_id")) == (48, 25, "almacen", None), r)
otra = pedir(comprador, papa=10)
ok("lo mismo pero directo es otro carrito: 409 con el que tiene sin pagar", otra[0] == 409 and otra[1]["detail"]["codigo"] == "pedido_pendiente", otra)
arrepentirse(comprador, r[1]["id"])
ok("al cancelarlo vuelve al almacén", (en_almacen(papa), en_directo(papa)) == (58, 25))

print("--- Lo que manda al almacén: lo recogen, y manda menos mientras lo tiene él")
repartidor = Persona("repartidor", "repartidor")
repartidor("POST", f"{TRANSPORTE}/repartidores", json={"nombre": "Repartidor", "dni": "12345678", "tipo_vehiculo": "moto", "capacidad_maxima_kg": 45})
mashua = productos["mashua"] = cosechar(agricultor, yo, "Mashua", al_almacen=60)
agricultor("PATCH", f"{PRODUCTOS}/productos/{mashua}/publicar")
r = agricultor("GET", f"{TRANSPORTE}/recojos/cotizacion", params={"producto_id": mashua, **CHACRA})
ok("manda 60 kg y la única moto carga 45: lo sabe antes de pedir el recojo", (r[0], r[1].get("hay_vehiculo")) == (200, False), r)
recojo = pedir_recojo(agricultor, mashua, modalidad="repartidor", telefono="912345678", **CHACRA)[1]
r = [m["peso_kg"] for m in esperar_avisos("envios", "recojo_sin_vehiculo")]
ok("lo pide igual: los admins se enteran de que hay que contratar un camión", recojo.get("estado") == "pendiente_asignacion" and r == [60], (recojo, r))
r = bajar(recojo, 40)
ok("baja a 40 kg: la moto ya puede, y el recojo le cuesta menos",
   (r[0], r[1].get("estado"), r[1].get("peso_kg")) == (200, "propuesto", 40) and r[1]["costo"] < recojo["costo"], r)
ok("su envío lo sigue: declara 40 kg y le quedan 60 por vender", esperar(lambda: manda_y_le_queda(mashua) == (40, 60)), manda_y_le_queda(mashua))
r = repartidor("GET", f"{TRANSPORTE}/recojos/propuestas")[1]
ok("al repartidor se lo ofrecen con lo que pesa ahora", [(p["id"], p["peso_kg"]) for p in r] == [(recojo["id"], 40)], r)
el_repartidor("aceptar", recojo)
r = bajar(recojo, 30)
avisado = [(m["usuario_id"], m["cantidad_antes"], m["cantidad"]) for m in esperar_avisos("envios", "recojo_bajado")]
ok("aceptado, baja a 30: sigue siendo del repartidor y se le avisa",
   (r[0], r[1].get("estado"), r[1].get("peso_kg")) == (200, "asignado", 30) and avisado == [(repartidor.id, 40, 30)], (r, avisado))
r = bajar(recojo, 45)
ok("mandar más no se puede: 422", r[0] == 422 and "Solo puedes bajar" in r[1]["detail"], r)
with ThreadPoolExecutor(2) as hilos:
    baja, recoge = hilos.submit(bajar, recojo, 20), hilos.submit(el_repartidor, "recogido", recojo)
    codigos = baja.result()[0], recoge.result()[0]
carga = 20 if codigos[0] == 200 else 30
ok(f"baja a 20 justo cuando lo recogen: {'se lleva 20' if carga == 20 else 'ya era tarde, se lleva 30'}, y los dos lados dicen lo mismo",
   codigos in ((200, 200), (409, 200)) and esperar(lambda: manda_y_le_queda(mashua) == (carga, 100 - carga))
   and [(x["cantidad"], x["estado"]) for x in agricultor("GET", f"{TRANSPORTE}/recojos/mios")[1]] == [(carga, "recogido")], (codigos, manda_y_le_queda(mashua)))
r = bajar(recojo, 10)
ok("ya recogido no se puede: 409", r[0] == 409 and "Ya recogieron" in r[1]["detail"], r)
el_repartidor("en-almacen", recojo)
envio = mi_producto(mashua)["fuera"]["envio_en_camino"]
r = llega(envio, carga + 1)
ok("nunca se recibe más de lo que declara ahora: 422", r[0] == 422, r)
r = llega(envio, carga)
ok("llega lo que bajó: sin merma, y a la venta", (r[0], r[1]["envio"]["merma"], r[1]["producto"]["estado"], en_almacen(mashua)) == (200, 0, "disponible", carga), r)
costo = agricultor("GET", f"{TRANSPORTE}/recojos/mios")[1][0]["costo"]
r = esperar(lambda: ganancias(repartidor))
ok("el repartidor gana su recojo menos el 10 %, y el agricultor lo debe",
   [(m["concepto"], m["monto_bruto"], m["monto_neto"]) for m in r] == [("recojo", costo, round(costo * 0.9, 2))] and debe_de_recojos() == costo, (r, costo))

r = agricultor("POST", f"{PRODUCTOS}/productos/{mashua}/envios-almacen", json={"cantidad": 25})
otro_envio = r[1].get("envio")
r = bajar_sin_recojo(otro_envio, 15)
ok("manda otros 25 y, sin recojo todavía, los baja a 15", r[0] == 200 and manda_y_le_queda(mashua) == (15, 85 - carga), r)
r = suyo = pedir_recojo(agricultor, mashua, modalidad="productor", fecha_estimada=f"{HOY}T15:00:00")
ok("los lleva él, y son 15", (r[0], r[1].get("estado"), r[1].get("cantidad")) == (200, "en_camino", 15), r)
r = bajar_sin_recojo(otro_envio, 5)
ok("con recojo, la orden ya es de Transporte: 409", r[0] == 409 and "ya tiene cómo llegar" in r[1]["detail"], r)
r = bajar(suyo[1], 0)
ok("al final no manda nada: se anulan el envío y su recojo, y lo del almacén sigue a la venta",
   (r[0], r[1].get("estado")) == (200, "cancelado") and esperar(lambda: manda_y_le_queda(mashua) == (None, 100 - carga))
   and (mi_producto(mashua)["estado"], en_almacen(mashua)) == ("disponible", carga), (r, manda_y_le_queda(mashua)))

quinua = productos["quinua"] = cosechar(agricultor, yo, "Quinua", al_almacen=50)
agricultor("PATCH", f"{PRODUCTOS}/productos/{quinua}/publicar")
vecino("POST", f"{PRODUCTOS}/productos/{quinua}/reservar", json={"cantidad": 20})
envio = mi_producto(quinua)["fuera"]["envio_en_camino"]
ok("otra cosecha: ve cuánto le reservaron de lo que viaja", envio["reservado"] == {"personas": 1, "cantidad": 20}, envio)
r = bajar_sin_recojo(envio, 0)
visible = [p["id"] for p in web.get(f"{PRODUCTOS}/productos").json()]
ok("ya no la manda, y era lo único en ChakraShop: vuelve a ser un borrador y sale del catálogo",
   r[0] == 200 and mi_producto(quinua)["estado"] == "borrador" and quinua not in visible and mashua in visible
   and web.get(f"{PRODUCTOS}/productos/{quinua}").status_code == 404, r)
r = [m["usuario_id"] for m in esperar_avisos("productos", "reserva_sin_envio")]
ok("quien la reservó se entera", r == [vecino.id], r)
agricultor("PATCH", f"{PRODUCTOS}/productos/{quinua}", json={"stock": 30})
r = agricultor("PATCH", f"{PRODUCTOS}/productos/{quinua}/publicar")
ok("la publica otra vez, con 30 kg", (r[0], r[1].get("estado"), manda_y_le_queda(quinua)) == (200, "en_transito", (30, 70)), r)
# Se quedan en camino, cada una con su recojo: son las que se descuadran a propósito al final.
r = (pedir_recojo(agricultor, quinua, modalidad="productor", fecha_estimada=f"{HOY}T15:00:00"),
     pedir_recojo(otro_agricultor, productos["oca"], modalidad="productor", fecha_estimada=f"{HOY}T15:00:00"))
ok("la lleva él, y otro agricultor la suya", [(x[0], x[1].get("cantidad")) for x in r] == [(200, 30), (200, 100)], r)

print("--- Baja lo que manda justo cuando el admin lo recibe")
tarwi = productos["tarwi"] = cosechar(agricultor, yo, "Tarwi", al_almacen=10)
agricultor("PATCH", f"{PRODUCTOS}/productos/{tarwi}/publicar")
r = llega(mi_producto(tarwi)["fuera"]["envio_en_camino"], 10)
ok("otra cosecha, con 10 kg ya en el almacén", r[0] == 200 and en_almacen(tarwi) == 10, r)


def manda_8(**como) -> tuple:
    """Manda 8 kg más al almacén. Devuelve el envío, como lo ve el admin en ese momento, y su recojo."""
    envio = agricultor("POST", f"{PRODUCTOS}/productos/{tarwi}/envios-almacen", json={"cantidad": 8})[1]["envio"]
    return envio, pedir_recojo(agricultor, tarwi, **(como or {"modalidad": "productor", "fecha_estimada": f"{HOY}T15:00:00"}))[1]


def lo_sellado() -> list:
    """Cómo quedó escrita en la cadena cada llegada, después de la primera: sin merma o con cuánta."""
    bloques = web.get(f"{CERTIFICACION}/certificacion/{tarwi}/historial").json()
    return ["completa" if "la cantidad completa" in b["datos"] else b["datos"].split(" Merma: ")[1]
            for b in bloques if b["evento"] == "llegada_almacen"][1:]


envio, suyo = manda_8()
bajada = bajar(suyo, 5)
r = llega(envio, 5)
ok("baja de 8 a 5 y, antes de que Productos se entere, el admin confirma viendo 8: no se acepta, y se le dice cuánto es ahora",
   bajada[0] == 200 and r[0] == 409 and "ahora son 5 kg, no 8" in r[1]["detail"] and lo_sellado() == [], (bajada, r))
envio = mi_producto(tarwi)["fuera"]["envio_en_camino"]
r = llega(envio, 5)
ok("lo confirma con la cantidad de ahora: llegó completo, no hay merma", r[0] == 200 and lo_sellado() == ["completa"], (r, lo_sellado()))


def a_la_vez(ventaja) -> tuple:
    """El agricultor baja a 5 lo que manda justo cuando el admin lo recibe: lo que les contestan a los dos. `ventaja`: cuántos
    segundos antes empieza él (negativa: empieza el admin)."""
    def dentro_de(segundos, hacer, *con):
        time.sleep(max(segundos, 0))
        return hacer(*con)[0]
    envio, suyo = manda_8()
    with ThreadPoolExecutor(2) as hilos:
        codigos = [x.result() for x in (hilos.submit(dentro_de, -ventaja, bajar, suyo, 5), hilos.submit(dentro_de, ventaja, llega, envio, 5))]
    if codigos[1] == 409:
        llega({**envio, "cantidad": 5}, 5)
    return tuple(codigos)


vueltas = [a_la_vez(ventaja) for ventaja in (-0.2, -0.03, 0, 0.02, 0.05, 0.3)]
ok(f"los dos a la vez, seis veces: siempre vale uno solo ({vueltas.count((200, 409))} el agricultor y {vueltas.count((409, 200))} el almacén)",
   set(vueltas) == {(200, 409), (409, 200)}, vueltas)
r = lo_sellado()[1:]
ok("y la cadena dice la verdad: merma solo donde no llegó a bajarlo", r == ["3 kg." if del_admin == 200 else "completa" for _, del_admin in vueltas], (vueltas, r))
# La red: una bajada que Transporte aceptara cuando Productos ya lo recibió. No hay cómo provocarla desde fuera, así que se
# escribe en su base antes de que le llegue el aviso de la llegada (casi siempre se alcanza a la primera).
for _ in range(5):
    envio, suyo = manda_8(modalidad="repartidor", telefono="912345678", **CHACRA)
    debia = debe_de_recojos()
    el_repartidor("aceptar", suyo)
    llega(envio, 8)
    with SessionLocal() as db:
        a_tiempo = db.query(models.Recojo).filter(models.Recojo.id == suyo["id"], models.Recojo.estado == "asignado").update(
            {"cantidad": 5, "peso_kg": 5, "costo": 1})
        db.commit()
    if a_tiempo:
        break
avisado = [(m["usuario_id"], m["recojo_id"], m["cantidad"], m["cantidad_declarada"]) for m in esperar_avisos("envios", "bajada_no_aplicada")]
ok("una bajada aceptada cuando ya lo habían recibido se deshace, y el agricultor se entera",
   avisado == [(agricultor.id, suyo["id"], 5, 8)]
   and esperar(lambda: [(x["estado"], x["cantidad"], x["peso_kg"], x["costo"]) for x in agricultor("GET", f"{TRANSPORTE}/recojos/mios")[1]
                        if x["id"] == suyo["id"]] == [("completado", 8, 8, suyo["costo"])]), (avisado, suyo))
ok("el recojo cuesta lo que costaba", esperar(lambda: debe_de_recojos() == round(debia + suyo["costo"], 2)), (debia, suyo["costo"], debe_de_recojos()))
costo = debe_de_recojos()

print("--- El pedido del almacén que ningún vehículo carga")
grande = comprar(vecino, origen="almacen", papa=50)
envio = envio_de(vecino, grande)
ok("50 kg y una moto de 45: lo lleva el agricultor, sin plazos",
   (envio["estado"], envio["productor_id"], envio["entregar_antes_de"]) == ("pendiente_entrega_directa", yo, None), envio)
r = por_entregar(agricultor)
ok("lo ve con a quién y dónde, sin el código", [(x["pedido_id"], x["pedido"]["comprador_telefono"], x["pedido"]["destino_latitud"]) for x in r]
   == [(grande, "987654321", CERCA[0])] and "pin_entrega" not in r[0], r)
r = dice_el_dia(agricultor, envio, HOY)
ok("aquí no tiene que elegir un día: 409", r[0] == 409 and "no necesita" in r[1]["detail"], r)
r = sale(envio)
ok("sale con el pedido", (r[0], r[1].get("estado")) == (200, "en_camino"), r)
r = sale(envio, estado="entregado")
ok("no se marca entregado sin el código: 400", r[0] == 400 and "código" in r[1]["detail"], r)
r = entrega(envio)
ok("con el código y una foto, sí", (r[0], r[1].get("estado")) == (200, "entregado") and esperar(lambda: estado(vecino, grande) == "entregado"), r)
costo_envio = float(vecino("GET", f"{PEDIDOS}/pedidos/{grande}")[1]["costo_envio"])
r = esperar(lambda: (lambda suyas: suyas if len(suyas) == 2 else None)(ganancias(pedido=grande))) or ganancias(pedido=grande)
ok("gana la venta, menos lo que debía del recojo, y el envío (90 %)",
   sorted((m["concepto"], m["monto_bruto"], m["descuento_recojo"], m["monto_neto"]) for m in r)
   == [("envio", costo_envio, None, round(costo_envio * 0.9, 2)), ("venta", 200, costo, round(180 - costo, 2))] and debe_de_recojos() == 0, (r, costo, costo_envio))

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
    for quien, pedido, espera in zip(varios, cruzados, (0, 0.03, 0.1)):
        envio = envio_de(quien, pedido)
        dice_el_dia(agricultor, envio, HOY)
        le_faltan(pedido, "entregar_antes_de", horas=-1)
        la_entrega = hilos.submit(entrega, envio)
        time.sleep(espera)
        trabajos.una_pasada()
        codigos.append(la_entrega.result()[0])
time.sleep(4)
for quien, pedido, codigo in zip(varios, cruzados, codigos):
    r = (codigo, envio_de(quien, pedido)["estado"], pago(quien, pedido)["estado"], estado(quien, pedido),
         len([m for m in ganancias(pedido=pedido) if m["estado"] != "anulado"]))
    ok(f"la entrega y el plazo vencido se cruzan: {'ganó la entrega y cobra' if codigo == 200 else 'se devolvió y no cobra'}",
       r in ((200, "entregado", "aprobado", "entregado", 2), (409, "cancelado", "reembolsado", "cancelado", 0)), r)
ok("el aviso repetido de la primera entrega no le pagó dos veces", len(ganancias(pedido=segundo)) == 2, ganancias(pedido=segundo))

print("--- La cadena, y que el punto del agricultor no salió")
r = esperar(lambda: [b["datos"] for b in web.get(f"{CERTIFICACION}/certificacion/{papa}/historial").json() if b["evento"] == "venta_directa"])
ok("la venta directa quedó en la cadena, una vez", len(r) == 1 and "lo entrega el agricultor, sin pasar por el almacén" in r[0], r)
r = {nombre: web.get(f"{CERTIFICACION}/certificacion/{producto}/verificar").json()["valido"] for nombre, producto in productos.items()}
ok("y las cadenas son válidas", all(r.values()), r)
avisos("", "")
fallidos = {cola: canal.queue_declare(cola, passive=True).method.message_count for cola in (
    f"{servicio}.fallidos" for servicio in ("pedidos_pagos", "pedidos_envios", "pagos_pedidos", "pagos_envios", "productos_envios",
                                            "transporte_pagos", "transporte_productos"))}
ok("ningún servicio dejó un mensaje sin poder procesar", not any(fallidos.values()), fallidos)
punto = [f"{abs(x):.{decimales}f}" for x in PUNTO for decimales in (3, 4, 5, 6)]
lo_dice = [(quien, que) for quien, que, texto in respuestas if any(x in texto for x in punto)]
en_su_perfil = [x for x in lo_dice if "agricultor" in x[0] and x[1].endswith("/entregas/perfil")]
ok(f"en {len(respuestas)} respuestas, solo sale en su propio perfil", en_su_perfil and lo_dice == en_su_perfil, lo_dice)
lo_dice = [m for _, m in mensajes if any(x in json.dumps(m) for x in punto)]
ok(f"en {len(mensajes)} eventos no sale", mensajes and not lo_dice, lo_dice)

print("--- La conciliación")
bases = {}


def consultar(servicio, sql) -> list:
    """Una consulta a la base de ese servicio, con cada valor escrito como lo escribe psql: así los lee conciliacion.py."""
    if servicio not in bases:
        bases[servicio] = psycopg2.connect(host=os.environ["DB_HOST"], user=os.environ["DB_USER"],
                                           password=os.environ["DB_PASSWORD"], dbname=f"directa_{servicio}")
        bases[servicio].autocommit = True
    with bases[servicio].cursor() as cursor:
        cursor.execute(sql)
        filas = cursor.fetchall() if cursor.description else []
    return [["" if v is None else "t" if v is True else "f" if v is False else str(v) for v in fila] for fila in filas]


conciliacion.EN_CAMINO_MINUTOS = conciliacion.MINUTOS_EN_PROCESO = 0  # sin el margen que le da a lo que recién salió
esperar(lambda: not any(pendientes for _, pendientes, _ in conciliacion.bandejas(consultar)) and not conciliacion.inconsistencias(consultar), 10)
r = conciliacion.inconsistencias(consultar)
ok("no encuentra nada a medias entre los servicios", r == [], r)
if not os.environ["DEJAR"]:  # con --dejar, las bases quedan como las dejó el recorrido
    for servicio, sql in (
            ("productos", "UPDATE envios_almacen SET estado = 'recibido' WHERE estado = 'en_camino' AND producto_id IN "
                          "(SELECT id FROM productos WHERE nombre = 'Quinua')"),
            ("pagos", "DELETE FROM entregas_pedido WHERE pedido_id = (SELECT pedido_id FROM entregas_pedido LIMIT 1)"),
            ("transporte", "UPDATE envios SET devuelto_en = NULL WHERE plazo_vencido = 'confirmacion'"),
            ("transporte", "UPDATE recojos SET cantidad = cantidad - 1 WHERE producto_nombre = 'Oca'")):
        consultar(servicio, sql)
    r = conciliacion.inconsistencias(consultar)
    ok("y si se rompe algo, lo encuentra: un recojo sin cerrar, una entrega sin anotar, un plazo sin devolver y un recojo que no cuadra",
       [regla for regla, _ in r] == [3, 6, 12, 13], r)

print(f"{bien} bien, {len(mal)} mal")
sys.exit(1 if mal else 0)
