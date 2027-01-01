"""Migraciones propias de Transporte: los índices únicos de los envíos (uno por pedido) y de los recojos (uno en curso por
envío al almacén). create_all no agrega índices a una tabla que ya existe.

La de las columnas nuevas de una tabla que ya existe es común: agregar_columnas_faltantes, en comun/migraciones.py.

Y las cuentas de los agricultores que dicen sus recojos de antes (recordar_cuentas_de_los_recojos).
"""
import logging

from sqlalchemy import text

logger = logging.getLogger("transporte.migraciones")


INDICE_UNICO_DE_ENVIOS = "uq_envios_pedido_id"


INDICE_UNICO_DE_RECOJOS = "uq_recojos_en_curso_por_envio"


def _crear_indice_unico(engine, nombre: str, sobre: str, si_no_se_pudo: str) -> bool:
    """Crea el índice único si falta (idempotente; varias réplicas pueden arrancar a la vez). Nunca lanza: si falla (por
    ejemplo porque ya hay filas repetidas, que hay que resolver a mano) se registra y el servicio arranca igual. Devuelve
    si el índice quedó garantizado."""
    try:
        with engine.begin() as conexion:
            conexion.execute(text(f"CREATE UNIQUE INDEX IF NOT EXISTS {nombre} ON {sobre}"))
    except Exception:
        logger.exception("No se pudo crear el índice único %s sobre %s. %s", nombre, sobre, si_no_se_pudo)
        return False
    return True


def asegurar_indice_unico_de_envios(engine) -> bool:
    return _crear_indice_unico(engine, INDICE_UNICO_DE_ENVIOS, "envios (pedido_id)",
                               "Si hay pedidos con dos envíos hay que resolverlos a mano; mientras tanto dos entregas a la "
                               "vez pueden crear dos.")


def asegurar_indice_unico_de_recojos(engine) -> bool:
    return _crear_indice_unico(engine, INDICE_UNICO_DE_RECOJOS,
                               "recojos (envio_almacen_id) WHERE estado NOT IN ('completado', 'cancelado')",
                               "Si hay envíos al almacén con dos recojos en curso hay que resolverlos a mano; mientras tanto "
                               "un doble clic puede crear dos.")


def recordar_cuentas_de_los_recojos(engine) -> bool:
    """Un recojo de antes ya dice con qué cuenta entra su agricultor (ver CuentaDeAgricultor, en models.py): así se le avisa
    lo que le toca llevar sin esperar a que vuelva a entrar. No toca a quien ya tiene la suya anotada. Nunca lanza."""
    try:
        with engine.begin() as conexion:
            conexion.execute(text(
                "INSERT INTO cuentas_agricultores (productor_id, usuario_id) "
                "SELECT DISTINCT ON (productor_id) productor_id, productor_usuario_id FROM recojos "
                "WHERE productor_usuario_id IS NOT NULL ORDER BY productor_id, fecha_creacion DESC "
                "ON CONFLICT (productor_id) DO NOTHING"))
    except Exception:
        logger.exception("No se pudieron anotar las cuentas de los agricultores que dicen sus recojos")
        return False
    return True
