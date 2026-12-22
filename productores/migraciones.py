"""Migraciones propias de Productores: pasar_entero_a_decimal, para cambiar el tipo de una columna que ya existe
(p. ej. gastos_produccion.dias), y permitir_solo_cosecha, para que un registro pueda no tener siembra («Ya coseché»).

La de las columnas nuevas de una tabla que ya existe es común: agregar_columnas_faltantes, en comun/migraciones.py.
"""
import logging

from sqlalchemy import inspect, text

from models import CONDICION_SOLO_COSECHA, DATOS_DE_LA_SIEMBRA, REGLA_SOLO_COSECHA

logger = logging.getLogger("productores.migraciones")


def pasar_entero_a_decimal(engine, tabla: str, columna: str, tipo: str) -> bool:
    """Cambia una columna entera a decimal (p. ej. los días de la mano de obra, que ahora aceptan medio día). Solo si la
    columna existe y todavía es entera: las siguientes veces no hace nada. Los valores enteros se conservan tal cual.

    Devuelve True si la cambió. Nunca lanza, como agregar_columnas_faltantes. Solo en Postgres (SQLite no cambia tipos
    con ALTER, y ahí la columna nace ya con el tipo del modelo)."""
    if engine.dialect.name != "postgresql":
        return False
    try:
        inspector = inspect(engine)
        if not inspector.has_table(tabla):
            return False
        actual = next((c for c in inspector.get_columns(tabla) if c["name"] == columna), None)
        if actual is None or actual["type"].python_type is not int:
            return False
        with engine.begin() as conexion:
            conexion.execute(text(f'ALTER TABLE "{tabla}" ALTER COLUMN "{columna}" TYPE {tipo} USING "{columna}"::numeric'))
    except Exception:
        logger.exception("No se pudo pasar %s.%s a %s", tabla, columna, tipo)
        return False
    logger.warning("Migración: %s.%s pasó de entero a %s", tabla, columna, tipo)
    return True


def permitir_solo_cosecha(engine, tabla: str = "registros_produccion") -> bool:
    """2026-12-21 («Ya coseché»): el número de parcelas y las fechas de siembra y de cosecha estimada dejan de ser
    obligatorios, y la regla REGLA_SOLO_COSECHA exige que falten los tres solo en los registros de solo_cosecha. Necesita
    la columna solo_cosecha (agregar_columnas_faltantes va antes). No cambia ninguna fila.

    Idempotente: mira qué falta y solo cambia eso, así que un arranque normal no bloquea la tabla. Con varias réplicas
    arrancando a la vez pasa una por vez (ADD CONSTRAINT no tiene IF NOT EXISTS). Devuelve True si cambió algo; nunca lanza."""
    try:
        with engine.begin() as conexion:
            conexion.execute(text("SELECT pg_advisory_xact_lock(hashtext(:regla))"), {"regla": REGLA_SOLO_COSECHA})
            obligatorias = conexion.execute(text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = current_schema() "
                "AND table_name = :tabla AND is_nullable = 'NO' AND column_name = ANY(:columnas)"),
                {"tabla": tabla, "columnas": list(DATOS_DE_LA_SIEMBRA)}).scalars().all()
            for columna in obligatorias:
                conexion.execute(text(f'ALTER TABLE "{tabla}" ALTER COLUMN "{columna}" DROP NOT NULL'))
            tiene_la_regla = conexion.execute(text(
                "SELECT 1 FROM pg_constraint WHERE conname = :regla AND conrelid = to_regclass(:tabla)"),
                {"regla": REGLA_SOLO_COSECHA, "tabla": f'"{tabla}"'}).first()
            if not tiene_la_regla:
                conexion.execute(text(f'ALTER TABLE "{tabla}" ADD CONSTRAINT {REGLA_SOLO_COSECHA} CHECK ({CONDICION_SOLO_COSECHA})'))
    except Exception:
        logger.exception("No se pudo permitir los registros de solo cosecha en %s", tabla)
        return False
    if not obligatorias and tiene_la_regla:
        return False
    logger.warning("Migración de «Ya coseché»: %s acepta registros sin siembra", tabla)
    return True
