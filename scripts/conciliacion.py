#!/usr/bin/env python
"""Conciliación: lo que quedó inconsistente entre servicios porque un evento no llegó. Solo lee: no corrige nada.

Cruza las bases de Pagos, Pedidos, Transporte y Productos (cada servicio tiene la suya) y lista:
  1. pagos aprobados con el pedido sin confirmar (pago_confirmado no llegó a Pedidos);
  2. envíos entregados con el pedido sin "entregado" (envio_actualizado no llegó a Pedidos);
  3. envíos al almacén que ya llegaron, o que se anularon, con su recojo sin terminar (llegada_almacen o
     envio_almacen_bajado no llegó a Transporte);
  4. pedidos cancelados con devolución que tienen un envío entregado o en curso;
  5. pagos aprobados sin envío (pago_confirmado no llegó a Transporte);
  6. envíos cumplidos (entregado o en agencia) sin la entrega anotada en Pagos (el cobro del agricultor no se desbloqueó);
  7. cobros "procesando" hace más de MINUTOS_EN_PROCESO minutos (la conciliación de Pagos no pudo resolverlos), con su
     referencia para buscarla en el panel de Culqi;
  8. devoluciones a medias ("reembolso_procesando" hace más de MINUTOS_EN_PROCESO minutos), con sus referencias;
  9. la regla inversa: pedidos confirmados o entregados sin el pago aprobado (un entregado exige el pago aprobado; un
     confirmado admite el adelanto pagado o un cobro o una devolución en proceso);
 10. pedidos "pendiente" con el pago rechazado, vencido o cancelado por el comprador (pago_rechazado o
     pedido_cancelado_sin_pagar no llegó a Pedidos): con un solo pendiente por comprador, ese pedido no le deja armar otro;
     y pedidos "en_revision" con el pago rechazado (el admin rechazó la transferencia y el aviso no llegó);
 11. pagos aprobados (o con el adelanto pagado) de un pedido que su comprador canceló sin pagar: ese pedido es final, sus
     productos ya volvieron al catálogo y no sale, así que hay que devolver el dinero. Se ve en Pedidos (cancelado con
     fecha y sin motivo) o en Pagos (el pago tiene cancelado_en). No espera a ningún evento: nada lo arregla solo. Un
     pedido así no cuenta además en las reglas 1 ni 5 (no hay que confirmarlo ni crearle un envío);
 12. pedidos directos a los que se les venció un plazo (12 h para confirmar; 48 h para entregar, más 3 si ya iba en camino)
     hace más de MINUTOS_EN_PROCESO minutos y siguen en curso o sin devolver: el trabajo de plazos de Transporte no corre, o
     Pagos no toma la devolución;
 13. envíos al almacén en camino que declaran una cantidad distinta de la que lleva su recojo: el agricultor bajó lo que
     manda y uno de los dos no se enteró (envio_almacen_bajado no llegó), o justo ya lo habían recogido con la de antes.

Aparte (no es una inconsistencia, es trabajo atrasado): transferencias_en_revision_hace_mucho(), las que llevan más de
HORAS_MAX_REVISION horas esperando al admin, y devoluciones_a_mano_sin_hacer(), lo pagado por transferencia que hay que
devolver a mano y lleva más de DIAS_PARA_DEVOLVER días sin anotarse como hecho. verificar_despliegue.py avisa para que el
comprador no quede esperando.

Lo que todavía está en camino no cuenta: si la bandeja de salida del servicio que avisa tiene ese evento pendiente, o lo
publicó hace menos de EN_CAMINO_MINUTOS, se espera. Si un pendiente se atasca, verificar_despliegue.py avisa aparte
(bandejas(): el pendiente más antiguo de cada una).

Excepciones documentadas (scripts/excepciones_conciliacion.json): un hallazgo que se conserva a propósito (por ejemplo,
un pedido con un bloque sellado en la cadena, que no se borra ni se le inventa un pago) se lista aparte y no cuenta.
Cada una dice su regla, el id, el contexto, el motivo y la fecha. Solo valen en docker-desktop: en producción la lista
debe quedar vacía, y una excepción para otro contexto es un problema de la lista (verificar_despliegue.py da FALLA).

Uso (desde la raíz del repositorio):
    python scripts/conciliacion.py --contexto docker-desktop    # el clúster
    python scripts/conciliacion.py --compose                    # docker compose
Sale con 1 si encontró inconsistencias (o la lista de excepciones tiene problemas).
"""
import argparse
import json
import os
import subprocess
import sys
import uuid

EN_CAMINO_MINUTOS = 2
MINUTOS_EN_PROCESO = 10
# Con qué estado del pago está bien cada estado del pedido (regla 9).
PAGO_ESPERADO = {"entregado": ("aprobado",),
                 "confirmado": ("aprobado", "adelanto_pagado", "procesando", "reembolso_procesando")}
PAGADOS = ("aprobado", "adelanto_pagado")
# Regla 10: un pago que ya no se va a cobrar con el pedido "pendiente" (rechazado o vencido, o cancelado por el
# comprador) o "en_revision" (la transferencia se rechazó).
SIN_COBRO = {"pendiente": ("rechazado", "cancelado"), "en_revision": ("rechazado",)}
# Una transferencia que lleva más que esto en revisión deja al comprador esperando (verificar_despliegue.py avisa).
HORAS_MAX_REVISION = int(os.environ.get("HORAS_MAX_REVISION", "12"))
# Lo pagado por transferencia lo devuelve un admin a mano: pasados estos días sin anotarse como hecho, se avisa.
DIAS_PARA_DEVOLVER = int(os.environ.get("DIAS_PARA_DEVOLVER", "2"))
CUMPLIDOS = ("entregado", "en_agencia")
RECOJO_EN_CURSO = ("pendiente_asignacion", "propuesto", "asignado", "recogido", "en_almacen", "en_camino")
CON_BANDEJA = ("pedidos", "pagos", "transporte", "productos")
SEPARADOR = "|"
# Dentro del contenedor de la base: las variables del propio Postgres (la contraseña no hace falta por el socket local).
PSQL = f'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -q -tA -F "{SEPARADOR}"'
RAIZ = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def _correr(comando, sql):
    r = subprocess.run(comando, input=sql, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=60, cwd=RAIZ)
    if r.returncode != 0:
        raise RuntimeError((r.stderr.strip().splitlines() or ["la consulta falló"])[-1][:200])
    return [linea.split(SEPARADOR) for linea in r.stdout.splitlines() if linea.strip()]


def consultar_en_k8s(contexto=None):
    def consultar(servicio, sql):
        return _correr(["kubectl"] + (["--context", contexto] if contexto else [])
                       + ["exec", "-i", f"deploy/db-{servicio}", "--", "sh", "-c", PSQL], sql)
    return consultar


def consultar_en_compose():
    def consultar(servicio, sql):
        return _correr(["docker", "compose", "exec", "-T", f"db-{servicio}", "sh", "-c", PSQL], sql)
    return consultar


def _en(valores) -> str:
    """Una lista SQL de UUID ('a', 'b'), validados: vienen de las bases, pero no se pega texto sin revisar."""
    return "(" + ", ".join(f"'{uuid.UUID(v)}'" for v in valores) + ")"


def _tiene_bandeja(consultar, servicio) -> bool:
    return _tiene_tabla(consultar, servicio, "eventos_salientes")


def _tiene_tabla(consultar, servicio, tabla) -> bool:
    return consultar(servicio, f"SELECT to_regclass('{tabla}') IS NOT NULL")[0][0] == "t"


def _en_camino(consultar, servicio, tipo, clave) -> set:
    """Los ids (los que el evento lleva en `clave`) de los eventos `tipo` que la bandeja de `servicio` todavía no publicó o
    publicó hace muy poco: su efecto puede no haber llegado aún."""
    if not _tiene_bandeja(consultar, servicio):
        return set()
    return {fila[0] for fila in consultar(servicio, (
        f"SELECT cuerpo::json->>'{clave}' FROM eventos_salientes WHERE tipo = '{tipo}' AND (fecha_envio IS NULL OR "
        f"fecha_envio > timezone('utc', now()) - interval '{EN_CAMINO_MINUTOS} minutes')")) if fila[0]}


def inconsistencias(consultar) -> list:
    """[(número de la regla, frase)] de lo inconsistente ahora mismo; vacío si todo coincide."""
    filas_pedidos = consultar("pedidos", (
        "SELECT id, estado, motivo_cancelacion IS NOT NULL, (estado = 'cancelado' AND motivo_cancelacion IS NULL AND "
        "fecha_cancelacion IS NOT NULL) FROM pedidos"))
    pedidos = {fila[0]: (fila[1], fila[2] == "t") for fila in filas_pedidos}
    # Regla 11: lo canceló su comprador sin pagar (con fecha y sin motivo). Es final: nada lo reabre.
    cancelados_por_el_comprador = {fila[0] for fila in filas_pedidos if fila[3] == "t"}
    filas_pagados = consultar("pagos", f"SELECT pedido_id, estado, cancelado_en IS NOT NULL FROM pagos "
                                       f"WHERE estado IN {PAGADOS!r}")
    pagados = {fila[0]: fila[1] for fila in filas_pagados}
    cancelado_en_pagos = {fila[0] for fila in filas_pagados if fila[2] == "t"}
    entregas_en_pagos = {fila[0] for fila in consultar("pagos", "SELECT pedido_id FROM entregas_pedido")}
    envios = {fila[0]: fila[1] for fila in consultar("transporte", "SELECT pedido_id, estado FROM envios")}
    pago_en_camino = _en_camino(consultar, "pagos", "pago_confirmado", "pedido_id")
    sin_cobro_en_camino = (_en_camino(consultar, "pagos", "pago_rechazado", "pedido_id")
                           | _en_camino(consultar, "pagos", "pedido_cancelado_sin_pagar", "pedido_id"))
    envio_en_camino = _en_camino(consultar, "transporte", "envio_actualizado", "pedido_id")

    hallazgos = []
    for pedido_id, estado_pago in sorted(pagados.items()):
        en_pedidos, en_pagos = pedido_id in cancelados_por_el_comprador, pedido_id in cancelado_en_pagos
        if en_pedidos or en_pagos:
            donde = "en Pedidos y en Pagos" if en_pedidos and en_pagos else ("en Pedidos" if en_pedidos else "en Pagos")
            hallazgos.append((11, f"pago {estado_pago} del pedido {pedido_id}, que su comprador canceló sin pagar (se "
                                  f"ve {donde}): el pedido ya no sale, hay que devolverle el dinero"))
            continue
        if pedido_id in pago_en_camino:
            continue
        estado, con_motivo = pedidos.get(pedido_id, (None, False))
        if estado is None:
            hallazgos.append((1, f"pago {estado_pago} del pedido {pedido_id}, que no existe en Pedidos"))
        elif estado in ("pendiente", "en_revision", "cancelado"):
            hallazgos.append((1, f"pago {estado_pago} con el pedido {pedido_id} en '{estado}'"
                                 + (" (cancelado por el admin: ¿falta la devolución?)" if con_motivo else "")))
        if pedido_id not in envios:
            hallazgos.append((5, f"pago {estado_pago} del pedido {pedido_id} sin envío en Transporte"))
    for pedido_id, estado_envio in sorted(envios.items()):
        estado, con_motivo = pedidos.get(pedido_id, (None, False))
        if estado == "cancelado" and con_motivo:
            if estado_envio != "cancelado":
                hallazgos.append((4, f"pedido {pedido_id} cancelado con devolución y su envío en '{estado_envio}'"))
        elif estado_envio == "entregado" and estado != "entregado" and pedido_id not in envio_en_camino:
            hallazgos.append((2, f"envío entregado con el pedido {pedido_id} en '{estado}'"))
        if estado_envio in CUMPLIDOS and pedido_id not in entregas_en_pagos and pedido_id not in envio_en_camino:
            hallazgos.append((6, f"envío '{estado_envio}' del pedido {pedido_id} sin la entrega anotada en Pagos"))
    hallazgos.extend(_recojos_sin_terminar(consultar))
    hallazgos.extend(_en_proceso_hace_mucho(consultar))
    hallazgos.extend(_plazos_sin_devolver(consultar))
    hallazgos.extend(_recojos_que_no_cuadran(consultar))
    estados_de_pago = {fila[0]: fila[1] for fila in consultar("pagos", "SELECT pedido_id, estado FROM pagos")}
    for pedido_id, (estado, _) in sorted(pedidos.items()):
        if estado in PAGO_ESPERADO and estados_de_pago.get(pedido_id) not in PAGO_ESPERADO[estado]:
            if pedido_id not in pago_en_camino:
                hallazgos.append((9, f"pedido {pedido_id} '{estado}' con el pago "
                                     + (f"'{estados_de_pago[pedido_id]}'" if pedido_id in estados_de_pago else "sin registro")))
        if estados_de_pago.get(pedido_id) in SIN_COBRO.get(estado, ()) and pedido_id not in sin_cobro_en_camino:
            hallazgos.append((10, f"pedido {pedido_id} '{estado}' con el pago '{estados_de_pago[pedido_id]}'"
                                  + (" (su comprador no puede armar otro pedido)" if estado == "pendiente" else "")))
    return sorted(hallazgos)


def transferencias_en_revision_hace_mucho(consultar, horas=HORAS_MAX_REVISION) -> list:
    """[(pedido_id, horas en revisión)] de las transferencias que esperan al admin hace más de `horas`."""
    return [(fila[0], int(float(fila[1]))) for fila in consultar("pagos", (
        "SELECT pedido_id, EXTRACT(EPOCH FROM timezone('utc', now()) - fecha_constancia) / 3600 FROM pagos "
        f"WHERE estado = 'en_revision' AND fecha_constancia < timezone('utc', now()) - interval '{int(horas)} hours' "
        "ORDER BY fecha_constancia"))]


def devoluciones_a_mano_sin_hacer(consultar, dias=DIAS_PARA_DEVOLVER) -> list:
    """[(pedido_id, días esperando)] de lo pagado por transferencia que se canceló y nadie anotó como devuelto en más de
    `dias` (se anota en Transferencias, en el panel del admin)."""
    return [(fila[0], int(float(fila[1]))) for fila in consultar("pagos", (
        "SELECT pedido_id, EXTRACT(EPOCH FROM timezone('utc', now()) - fecha_reembolso) / 86400 FROM pagos "
        "WHERE estado = 'reembolsado' AND reembolso_manual > 0 AND devolucion_fecha IS NULL "
        f"AND fecha_reembolso < timezone('utc', now()) - interval '{int(dias)} days' ORDER BY fecha_reembolso"))]


def _recojos_sin_terminar(consultar) -> list:
    """Regla 3: los recojos en curso de un envío al almacén que ya no está en camino. Se mira el envío y no el producto,
    que puede tener en el almacén lo de un envío anterior. Los recojos de antes del 2026-12-28 no guardan su envío: son del
    primero de su producto, que ya llegó si está a la venta."""
    recojos = consultar("transporte", ("SELECT id, estado, producto_id, coalesce(envio_almacen_id::text, '') FROM recojos "
                                       f"WHERE estado IN {RECOJO_EN_CURSO!r}"))
    if not recojos:
        return []
    envios = {envio_id for _, _, _, envio_id in recojos if envio_id}
    de_antes = {producto_id for _, _, producto_id, envio_id in recojos if not envio_id}
    viajan = {fila[0] for fila in consultar("productos", (
        f"SELECT id FROM envios_almacen WHERE estado = 'en_camino' AND id IN {_en(envios)}"))} if envios else set()
    a_la_venta = {fila[0] for fila in consultar("productos", (
        f"SELECT id FROM productos WHERE estado = 'disponible' AND id IN {_en(de_antes)}"))} if de_antes else set()
    llegada_en_camino = (_en_camino(consultar, "productos", "llegada_almacen", "envio_almacen_id")
                         | _en_camino(consultar, "productos", "llegada_almacen", "producto_id")
                         | _en_camino(consultar, "productos", "envio_almacen_bajado", "envio_almacen_id"))
    hallazgos = []
    for recojo_id, estado, producto_id, envio_id in recojos:
        termino = envio_id not in viajan if envio_id else producto_id in a_la_venta
        if termino and (envio_id or producto_id) not in llegada_en_camino:
            de = f"el envío al almacén {envio_id}" if envio_id else "el envío al almacén"
            hallazgos.append((3, f"recojo {recojo_id} en '{estado}' con {de} del producto {producto_id} ya terminado"))
    return hallazgos


def _en_proceso_hace_mucho(consultar) -> list:
    """Reglas 7 y 8: los cobros y devoluciones en proceso hace más de MINUTOS_EN_PROCESO minutos, con las referencias de
    sus intentos (las que se buscan en el panel de Culqi)."""
    if not _tiene_tabla(consultar, "pagos", "intentos_pago"):
        return []
    filas = consultar("pagos", (
        "SELECT p.pedido_id, p.estado, coalesce(string_agg(i.id::text || CASE WHEN i.revision_manual THEN ' (revisión "
        "manual)' ELSE '' END, ', '), '') FROM pagos p LEFT JOIN intentos_pago i ON i.pago_id = p.id AND "
        "(i.estado = 'en_curso' OR i.revision_manual) WHERE p.estado IN ('procesando', 'reembolso_procesando') AND "
        f"p.procesando_desde < timezone('utc', now()) - interval '{MINUTOS_EN_PROCESO} minutes' "
        "GROUP BY p.pedido_id, p.estado ORDER BY p.pedido_id"))
    hallazgos = []
    for pedido_id, estado, referencias in filas:
        detalle = f"referencia {referencias}" if referencias else "sin intento en curso"
        if estado == "procesando":
            hallazgos.append((7, f"cobro del pedido {pedido_id} 'procesando' hace más de {MINUTOS_EN_PROCESO} minutos "
                                 f"({detalle})"))
        else:
            hallazgos.append((8, f"devolución del pedido {pedido_id} a medias hace más de {MINUTOS_EN_PROCESO} minutos "
                                 f"({detalle})"))
    return hallazgos


def _plazos_sin_devolver(consultar) -> list:
    """Regla 12: los pedidos directos con un plazo vencido hace más de MINUTOS_EN_PROCESO minutos que siguen en curso, o que
    ya se cancelaron y Pagos no tomó su devolución (a los que sí tomó y quedaron a medias los cubre la regla 8)."""
    vencio = f"< timezone('utc', now()) - interval '{MINUTOS_EN_PROCESO} minutes'"
    filas = consultar("transporte", (
        "SELECT pedido_id, estado, coalesce(plazo_vencido, '') FROM envios WHERE origen = 'directo' AND ("
        f"(estado = 'por_confirmar' AND confirmar_antes_de {vencio}) OR "
        f"(estado IN ('confirmado', 'en_camino') AND entregar_antes_de {vencio}) OR "
        "(plazo_vencido IS NOT NULL AND devuelto_en IS NULL AND CASE plazo_vencido WHEN 'confirmacion' THEN confirmar_antes_de "
        f"ELSE entregar_antes_de END {vencio})) ORDER BY pedido_id"))
    return [(12, f"pedido directo {pedido_id} con el plazo vencido hace más de {MINUTOS_EN_PROCESO} minutos y "
                 + (f"sin devolver (se canceló por el de {plazo})" if plazo else f"su envío todavía en '{estado}'"))
            for pedido_id, estado, plazo in filas]


def _recojos_que_no_cuadran(consultar) -> list:
    """Regla 13: el envío en camino y su recojo dicen cantidades distintas (o pesos, con el margen del redondeo). Un recojo
    anulado con cantidad 0 es del agricultor que bajó a nada: su envío ya no debería seguir en camino."""
    recojos = consultar("transporte", (
        "SELECT envio_almacen_id, id, estado, coalesce(cantidad::text, ''), coalesce(peso_kg::text, '') FROM recojos WHERE "
        f"envio_almacen_id IS NOT NULL AND (estado IN {RECOJO_EN_CURSO!r} OR (estado = 'cancelado' AND cantidad = 0)) "
        "ORDER BY id"))
    if not recojos:
        return []
    declarados = {fila[0]: fila[1:] for fila in consultar("productos", (
        "SELECT e.id, e.cantidad, coalesce((e.cantidad * CASE WHEN coalesce(p.unidad_medida, 'kg') = 'kg' THEN 1 "
        "ELSE p.equivalencia_kg END)::text, '') FROM envios_almacen e JOIN productos p ON p.id = e.producto_id "
        f"WHERE e.estado = 'en_camino' AND e.id IN {_en({fila[0] for fila in recojos})}"))}
    bajando = (_en_camino(consultar, "transporte", "envio_almacen_bajado", "envio_almacen_id")
               | _en_camino(consultar, "productos", "envio_almacen_bajado", "envio_almacen_id"))
    hallazgos = []
    for envio_id, recojo_id, estado, cantidad, peso in recojos:
        if envio_id not in declarados or envio_id in bajando:
            continue
        declara, pesa = declarados[envio_id]
        if cantidad and float(cantidad) != float(declara):
            hallazgos.append((13, f"envío al almacén {envio_id} con {declara} declarados y su recojo {recojo_id} "
                                  f"('{estado}') con {cantidad}"))
        elif peso and pesa and abs(float(peso) - float(pesa)) > max(0.5, float(pesa) * 0.01):
            hallazgos.append((13, f"envío al almacén {envio_id} de {float(pesa):g} kg y su recojo {recojo_id} ('{estado}') de "
                                  f"{float(peso):g} kg"))
    return hallazgos


def bandejas(consultar) -> list:
    """[(servicio, pendientes, segundos del más antiguo)] de cada bandeja de salida (None si el servicio todavía no la
    tiene)."""
    resultado = []
    for servicio in CON_BANDEJA:
        if not _tiene_bandeja(consultar, servicio):
            resultado.append((servicio, None, None))
            continue
        cuantos, segundos = consultar(servicio, (
            "SELECT count(*), coalesce(EXTRACT(EPOCH FROM timezone('utc', now()) - min(fecha_creacion))::int, 0) "
            "FROM eventos_salientes WHERE fecha_envio IS NULL"))[0]
        resultado.append((servicio, int(cuantos), int(segundos)))
    return resultado


REGLAS = {
    1: "Pago aprobado con el pedido sin confirmar",
    2: "Envío entregado con el pedido sin «entregado»",
    3: "Envío al almacén que ya llegó, o que se anuló, con su recojo sin terminar",
    4: "Pedido cancelado con devolución con un envío entregado o en curso",
    5: "Pago aprobado sin envío",
    6: "Envío cumplido sin la entrega anotada en Pagos (el cobro no se desbloqueó)",
    7: f"Cobro en proceso hace más de {MINUTOS_EN_PROCESO} minutos (resolverlo en el panel «Cobros por revisar en Culqi»)",
    8: f"Devolución a medias hace más de {MINUTOS_EN_PROCESO} minutos (resolverla en el mismo panel)",
    9: "Pedido confirmado o entregado sin el pago aprobado",
    10: "Pedido pendiente con el pago rechazado, vencido o cancelado (bloquea al comprador), o en revisión con el pago rechazado",
    11: "Pago aprobado con el pedido cancelado por el comprador (no sale: hay que devolver el dinero)",
    12: f"Pedido directo con un plazo vencido hace más de {MINUTOS_EN_PROCESO} minutos, sin cancelar o sin devolver",
    13: "Envío al almacén que declara una cantidad distinta de la que lleva su recojo",
}


def resumen(hallazgos) -> str:
    por_regla = {}
    for regla, _ in hallazgos:
        por_regla[regla] = por_regla.get(regla, 0) + 1
    return "; ".join(f"{REGLAS[regla]}: {cuantos}" for regla, cuantos in sorted(por_regla.items()))


# ---- Excepciones documentadas ----
EXCEPCIONES = os.environ.get("EXCEPCIONES_CONCILIACION") or os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                                          "excepciones_conciliacion.json")
CONTEXTO_DE_EXCEPCIONES = "docker-desktop"  # el único donde puede haberlas (el clúster local)
CAMPOS_DE_EXCEPCION = ("regla", "id", "contexto", "motivo", "fecha")


def cargar_excepciones(ruta=None) -> list:
    """[{regla, id, contexto, motivo, fecha}] de la lista (vacía si no existe el archivo)."""
    ruta = ruta or EXCEPCIONES
    if not os.path.exists(ruta):
        return []
    with open(ruta, encoding="utf-8") as archivo:
        return json.load(archivo).get("excepciones", [])


def problemas_de_excepciones(excepciones) -> list:
    """Lo que está mal en la lista: una excepción incompleta, de una regla que no existe, o para un contexto que no es
    docker-desktop (en producción la lista debe estar vacía)."""
    problemas = []
    for numero, excepcion in enumerate(excepciones, 1):
        faltan = [campo for campo in CAMPOS_DE_EXCEPCION if not excepcion.get(campo)]
        if faltan:
            problemas.append(f"la excepción {numero} no tiene {', '.join(faltan)}")
        if excepcion.get("regla") not in REGLAS:
            problemas.append(f"la excepción {numero} es de una regla que no existe ({excepcion.get('regla')})")
        if excepcion.get("contexto") != CONTEXTO_DE_EXCEPCIONES:
            problemas.append(f"la excepción {numero} ({excepcion.get('id')}) es para «{excepcion.get('contexto')}»: solo "
                             f"se aceptan en {CONTEXTO_DE_EXCEPCIONES}; en producción la lista debe estar vacía")
    return problemas


def aplicar_excepciones(hallazgos, excepciones, contexto) -> tuple:
    """Separa los hallazgos con una excepción documentada para este contexto (la misma regla y su id en la frase).
    Devuelve (los que quedan, [(excepción, frase)] aplicadas, las excepciones de este contexto que ya no aparecen)."""
    de_aqui = [e for e in excepciones if e.get("contexto") == contexto]
    quedan, aplicadas, usadas = [], [], set()
    for regla, frase in hallazgos:
        excepcion = next((e for e in de_aqui if e.get("regla") == regla and str(e.get("id")) in frase), None)
        if excepcion is None:
            quedan.append((regla, frase))
        else:
            aplicadas.append((excepcion, frase))
            usadas.add(id(excepcion))
    return quedan, aplicadas, [e for e in de_aqui if id(e) not in usadas]


def contexto_actual():
    """El contexto de kubectl en uso, o None si no se puede saber."""
    try:
        r = subprocess.run(["kubectl", "config", "current-context"], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() or None


def main():
    for salida in (sys.stdout, sys.stderr):
        if hasattr(salida, "reconfigure"):
            salida.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description="Lista lo inconsistente entre Pagos, Pedidos, Transporte y Productos.")
    ap.add_argument("--contexto", default=None, help="contexto de kubectl (por defecto el actual)")
    ap.add_argument("--compose", action="store_true", help="las bases de docker compose en vez del clúster")
    args = ap.parse_args()
    consultar = consultar_en_compose() if args.compose else consultar_en_k8s(args.contexto)
    contexto = "compose" if args.compose else (args.contexto or contexto_actual())
    excepciones = cargar_excepciones()
    problemas = problemas_de_excepciones(excepciones)
    hallazgos, aplicadas, sin_uso = aplicar_excepciones(inconsistencias(consultar), excepciones, contexto)
    for regla, texto in REGLAS.items():
        de_esta = [frase for numero, frase in hallazgos if numero == regla]
        print(f"{regla}. {texto}: {len(de_esta)}")
        for frase in de_esta[:20]:
            print(f"     - {frase}")
        if len(de_esta) > 20:
            print(f"     ... y {len(de_esta) - 20} más")
    for servicio, pendientes, segundos in bandejas(consultar):
        print(f"Bandeja de salida de {servicio}: "
              + ("todavía no existe" if pendientes is None else f"{pendientes} pendiente(s), el más antiguo de hace {segundos} s"))
    atrasadas = transferencias_en_revision_hace_mucho(consultar)
    print(f"AVISO, trabajo atrasado: transferencias en revisión hace más de {HORAS_MAX_REVISION} h: {len(atrasadas)}")
    for pedido_id, horas in atrasadas:
        print(f"     - pedido {pedido_id}, hace {horas} h")
    por_devolver = devoluciones_a_mano_sin_hacer(consultar)
    print(f"AVISO, trabajo atrasado: devoluciones a mano sin hacer hace más de {DIAS_PARA_DEVOLVER} días: {len(por_devolver)}")
    for pedido_id, dias in por_devolver:
        print(f"     - pedido {pedido_id}, hace {dias} días")
    print(f"Excepciones documentadas (no cuentan; scripts/excepciones_conciliacion.json): {len(aplicadas)}")
    for excepcion, frase in aplicadas:
        print(f"     - regla {excepcion['regla']}: {frase}. Motivo: {excepcion['motivo']} (documentada el {excepcion['fecha']})")
    for excepcion in sin_uso:
        print(f"     - sin uso (ya no aparece: se puede quitar): regla {excepcion.get('regla')}, {excepcion.get('id')}")
    for problema in problemas:
        print(f"PROBLEMA en la lista de excepciones: {problema}")
    print(f"\n{len(hallazgos)} inconsistencia(s)")
    sys.exit(1 if hallazgos or problemas else 0)


if __name__ == "__main__":
    main()
