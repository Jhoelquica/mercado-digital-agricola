"""Migraciones propias de Pagos: asegurar_indice_unico_de_pagos, el índice único de pagos.pedido_id;
asegurar_indices_de_cargos, los del id del cargo de Culqi, y asegurar_clave_de_liquidaciones, la clave de las
liquidaciones con el concepto (create_all no agrega índices a una tabla que ya existe).

La de las columnas nuevas de una tabla que ya existe es común: agregar_columnas_faltantes, en comun/migraciones.py.
"""
import logging

from sqlalchemy import text

logger = logging.getLogger("pagos.migraciones")


INDICE_UNICO_DE_PAGOS = "uq_pagos_pedido_id"


def asegurar_indice_unico_de_pagos(engine) -> bool:
    """Crea el índice único de pagos.pedido_id si falta (idempotente; varias réplicas pueden arrancar a la vez). Nunca
    lanza: si falla (por ejemplo porque ya hay dos pagos del mismo pedido, que hay que resolver a mano) se registra y el
    servicio arranca igual. Devuelve si el índice quedó garantizado."""
    try:
        with engine.begin() as conexion:
            conexion.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {INDICE_UNICO_DE_PAGOS} ON pagos (pedido_id)"))
    except Exception:
        logger.exception("No se pudo crear el índice único %s sobre pagos(pedido_id). Si hay pedidos con dos pagos hay "
                         "que resolverlos a mano; mientras tanto dos entregas a la vez pueden crear dos.",
                         INDICE_UNICO_DE_PAGOS)
        return False
    return True


# Un cargo de Culqi nunca se asigna a dos pagos ni a dos partes (los mismos índices que declaran los modelos).
INDICES_DE_CARGOS = {
    "uq_pagos_culqi_charge_id": "ON pagos (culqi_charge_id) WHERE culqi_charge_id IS NOT NULL",
    "uq_pagos_culqi_charge_id_saldo": "ON pagos (culqi_charge_id_saldo) WHERE culqi_charge_id_saldo IS NOT NULL",
    "uq_intentos_pago_cargo_cobro": "ON intentos_pago (cargo_id) WHERE tipo = 'cobro' AND cargo_id IS NOT NULL",
}


def asegurar_indices_de_cargos(engine) -> list:
    """Crea los índices únicos del id del cargo si faltan (idempotente). Nunca lanza: si uno falla (un cargo ya asignado a
    dos pagos, que hay que resolver a mano) se registra y el servicio arranca igual. Devuelve los que no quedaron."""
    faltan = []
    for nombre, definicion in INDICES_DE_CARGOS.items():
        try:
            with engine.begin() as conexion:
                conexion.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {nombre} {definicion}"))
        except Exception:
            logger.exception("No se pudo crear el índice único %s: ¿un cargo de Culqi asignado a dos pagos? Hay que "
                             "resolverlo a mano; mientras tanto la base no lo impide.", nombre)
            faltan.append(nombre)
    return faltan


CLAVE_DE_LIQUIDACIONES = "uq_liquidacion_pedido_beneficiario_concepto"
CLAVE_ANTERIOR_DE_LIQUIDACIONES = "uq_liquidacion_pedido_beneficiario"


def asegurar_clave_de_liquidaciones(engine) -> bool:
    """2026-12-22: la clave única de una liquidación suma el concepto, para que el agricultor que entrega él mismo cobre la
    venta y el envío del mismo pedido (la de antes era pedido + beneficiario y solo dejaba una). Se crea la nueva y se
    quita la anterior en la misma transacción: la tabla nunca queda sin garantía. Una réplica de antes sigue bien con la
    nueva: las liquidaciones sin concepto siguen siendo una por pedido y beneficiario.

    Idempotente, y con varias réplicas arrancando a la vez pasa una por vez. Nunca lanza. Devuelve si la clave nueva
    quedó puesta."""
    try:
        with engine.begin() as conexion:
            conexion.execute(text("SELECT pg_advisory_xact_lock(hashtext(:clave))"), {"clave": CLAVE_DE_LIQUIDACIONES})
            falta_la_nueva = conexion.execute(text("SELECT to_regclass(:nueva) IS NULL"),
                                              {"nueva": CLAVE_DE_LIQUIDACIONES}).scalar()
            sigue_la_anterior = conexion.execute(text(
                "SELECT count(*) > 0 FROM pg_constraint WHERE conname = :anterior AND conrelid = to_regclass('liquidaciones')"),
                {"anterior": CLAVE_ANTERIOR_DE_LIQUIDACIONES}).scalar()
            if falta_la_nueva or sigue_la_anterior:  # un arranque normal no bloquea nada
                # De una vez el bloqueo que pide quitar la anterior: tomarlo después de crear el índice podría cruzarse
                # con una liquidación que otra réplica está guardando.
                conexion.execute(text("LOCK TABLE liquidaciones IN ACCESS EXCLUSIVE MODE"))
                conexion.execute(text(
                    f"CREATE UNIQUE INDEX IF NOT EXISTS {CLAVE_DE_LIQUIDACIONES} ON liquidaciones "
                    "(pedido_id, beneficiario_tipo, beneficiario_id, coalesce(concepto, ''))"))
                conexion.execute(text(
                    f"ALTER TABLE liquidaciones DROP CONSTRAINT IF EXISTS {CLAVE_ANTERIOR_DE_LIQUIDACIONES}"))
    except Exception:
        logger.exception("No se pudo poner la clave única %s en liquidaciones: mientras tanto sigue la anterior, y un "
                         "agricultor que entrega él mismo no puede cobrar la venta y el envío del mismo pedido.",
                         CLAVE_DE_LIQUIDACIONES)
        return False
    if sigue_la_anterior:
        logger.warning("Migración: la clave única de liquidaciones ahora incluye el concepto (%s)", CLAVE_DE_LIQUIDACIONES)
    return True
