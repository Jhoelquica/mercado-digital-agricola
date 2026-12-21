"""Migraciones propias de Productos: separar_fecha_de_creacion, que separa la fecha de creación de la de publicación
en los productos de antes, y completar_cantidad_cosechada, que copia lo cosechado en los borradores de antes.

La de las columnas nuevas de una tabla que ya existe es común: agregar_columnas_faltantes, en comun/migraciones.py.
"""
import logging

from sqlalchemy import text

logger = logging.getLogger("productos.migraciones")


def separar_fecha_de_creacion(engine):
    """2026-11-16: fecha_publicacion se ponía al crear el borrador. Ahora fecha_creacion guarda eso y
    fecha_publicacion es nula hasta publicar. Para las filas de antes:
    - fecha_creacion = la fecha_publicacion que tenían (la de su creación), en todas las que no la tengan;
    - los borradores quedan con fecha_publicacion nula;
    - los ya publicados se quedan con su fecha_publicacion (no hay un dato mejor de cuándo se publicaron).
    Idempotente (solo toca lo que falta): corre en cada arranque y con varias réplicas a la vez. Devuelve cuántas filas
    cambió en cada paso; nunca lanza."""
    try:
        with engine.begin() as conexion:
            creadas = conexion.execute(text(
                "UPDATE productos SET fecha_creacion = fecha_publicacion "
                "WHERE fecha_creacion IS NULL AND fecha_publicacion IS NOT NULL")).rowcount
            borradores = conexion.execute(text(
                "UPDATE productos SET fecha_publicacion = NULL "
                "WHERE estado = 'borrador' AND fecha_publicacion IS NOT NULL")).rowcount
    except Exception:
        logger.exception("No se pudo separar fecha_creacion de fecha_publicacion")
        return None
    if creadas or borradores:
        logger.warning("Migración de fechas: %s con fecha_creacion copiada, %s borradores sin fecha_publicacion",
                       creadas, borradores)
    return {"fecha_creacion": creadas, "borradores": borradores}


def completar_cantidad_cosechada(engine):
    """2026-12-17 (venta fuera de ChakraShop): el borrador guarda cuánto se cosechó (cantidad_cosechada) para que el
    agricultor elija cuánto pone a la venta. Los borradores de antes no la tienen, pero su stock nunca se pudo cambiar:
    es lo cosechado, y se copia. Los ya publicados quedan nulos a propósito: salieron con toda su cosecha.
    Idempotente (solo toca lo que falta): corre en cada arranque y con varias réplicas a la vez. Devuelve cuántas filas
    cambió; nunca lanza."""
    try:
        with engine.begin() as conexion:
            completados = conexion.execute(text(
                "UPDATE productos SET cantidad_cosechada = stock "
                "WHERE estado = 'borrador' AND cantidad_cosechada IS NULL AND registro_produccion_id IS NOT NULL "
                "AND stock IS NOT NULL")).rowcount
    except Exception:
        logger.exception("No se pudo completar cantidad_cosechada en los borradores de antes")
        return None
    if completados:
        logger.warning("Migración de la venta fuera: %s borradores con cantidad_cosechada copiada de su stock", completados)
    return completados


def dar_plazo_a_los_pendientes_de_antes(engine, ahora=None):
    """2026-12-21 (vencimiento de retiros): un retiro guarda su día de recojo y, si ese día termina sin entrega, vence.
    Los que estaban pendientes al desplegar no tienen día: reciben uno a 7 días desde ese momento (decisión del usuario).
    Idempotente (solo toca los que no tienen día): corre en cada arranque y con varias réplicas a la vez. Devuelve cuántos
    cambió; nunca lanza."""
    from retiros import ultimo_dia_valido  # aquí y no arriba: retiros importa la caché y la bandeja de salida

    try:
        with engine.begin() as conexion:
            con_plazo = conexion.execute(text(
                "UPDATE retiros_almacen SET fecha_recojo = :dia WHERE estado = 'pendiente' AND fecha_recojo IS NULL"),
                {"dia": ultimo_dia_valido(ahora)}).rowcount
    except Exception:
        logger.exception("No se pudo dar el plazo de 7 días a los retiros pendientes de antes")
        return None
    if con_plazo:
        logger.warning("Migración de los retiros: %s pendientes de antes con 7 días para recogerlos", con_plazo)
    return con_plazo
