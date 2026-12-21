"""Los trabajos periódicos de Productos. Cada réplica (corren 3) tiene un hilo que, cada INTERVALO_SEGUNDOS, corre:

- los pasos de los retiros del almacén (retiros.PASOS): vencer, avisar el día antes y sellar los entregados;
- los de las ofertas directas (ofertas.PASOS): sellar las que salieron a la venta.

Cada paso corre en su propia sesión: si uno falla, los demás corren igual y él se reintenta en la pasada siguiente. Cada
paso toma sus filas con with_for_update(skip_locked=True) y las vuelve a comprobar ya tomadas: lo que tiene otra réplica
se salta, así nada se procesa dos veces.
"""
import logging
import threading
import time

import ofertas
import retiros
from comun.database import SessionLocal

logger = logging.getLogger("productos.trabajos")

INTERVALO_SEGUNDOS = 60
PASOS = retiros.PASOS + ofertas.PASOS


def una_pasada(sesiones=SessionLocal) -> None:
    """Todos los pasos, cada uno en su sesión."""
    for paso in PASOS:
        db = sesiones()
        try:
            paso(db)
        except Exception:  # noqa: BLE001 - el hilo no se cae: se reintenta en la pasada siguiente
            db.rollback()
            logger.exception("Falló %s: se reintenta en la próxima pasada", paso.__name__)
        finally:
            db.close()


def _siempre():
    while True:
        una_pasada()
        time.sleep(INTERVALO_SEGUNDOS)


def lanzar_en_hilo() -> None:
    threading.Thread(target=_siempre, daemon=True, name="trabajos").start()
