# GENERADO desde comun/ — no editar aquí; edita comun/ y corre scripts/sincronizar_comun.py
"""La conexión del servicio a su base de datos (SQLAlchemy) y la sesión de cada petición.

Todo sale de variables de entorno:
  DB_USER, DB_PASSWORD, DB_NAME   obligatorias: sin una de ellas el servicio no arranca.
  DB_HOST                         por defecto localhost.
  DB_PORT                         por defecto 5432.
  DB_POOL_SIZE, DB_MAX_OVERFLOW   conexiones por proceso: las que el pool mantiene abiertas y las que puede abrir de más
                                  en un momento de carga. Por defecto 5 y 10 (los valores de SQLAlchemy).
"""
import logging
import os
import sys

from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker, declarative_base

load_dotenv()


def _obligatoria(nombre: str) -> str:
    return os.getenv(nombre) or sys.exit(f"Falta la variable de entorno {nombre}: el servicio no arranca sin ella.")


def _entero(nombre: str, por_defecto: int) -> int:
    valor = os.getenv(nombre)
    if not valor:
        return por_defecto
    try:
        return int(valor)
    except ValueError:
        sys.exit(f"La variable de entorno {nombre} debe ser un número entero, no {valor!r}: el servicio no arranca.")


# URL.create y no un f-string: escapa la contraseña. Con el f-string, una contraseña con @ : / # o ? rompía la URL.
URL_DE_LA_BASE = URL.create(
    "postgresql",
    username=_obligatoria("DB_USER"),
    password=_obligatoria("DB_PASSWORD"),
    host=os.getenv("DB_HOST") or "localhost",
    port=_entero("DB_PORT", 5432),
    database=_obligatoria("DB_NAME"),
)

# pool_pre_ping: antes de usar una conexión del pool comprueba que siga viva. Sin esto, cuando la base se reinicia (una
# actualización, el mantenimiento del nodo) cada conexión vieja del pool falla UNA vez con un 500 antes de renovarse.
# connect_timeout: una base que no contesta (en vez de rechazar) dejaba colgada la petición hasta el límite de TCP, unos
# 2 minutos; ahora una conexión nueva se rinde a los 5 segundos.
# hide_parameters: el error de una consulta dice qué consulta falló, pero no con qué valores. Un corte de la base al
# guardar escribía en el log lo que se estaba guardando: teléfonos, DNI o el punto de entrega de un agricultor (su casa).
engine = create_engine(
    URL_DE_LA_BASE,
    pool_pre_ping=True,
    pool_size=_entero("DB_POOL_SIZE", 5),
    max_overflow=_entero("DB_MAX_OVERFLOW", 10),
    connect_args={"connect_timeout": 5},
    hide_parameters=True,
)
SessionLocal = sessionmaker(bind=engine)
Base = declarative_base()


def get_db():
    """La sesión de una petición (`db: Session = Depends(get_db)`). Se cierra al terminar la petición, y al cerrarse se
    deshace lo que no se haya confirmado con commit."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def en_su_sesion_sin_lanzar(trabajo, descripcion: str, registro: logging.Logger, sesiones=None) -> bool:
    """Para los hilos de fondo: corre trabajo(sesión) en una sesión propia y devuelve si salió bien. Nunca lanza: si falla
    el trabajo, el rollback o el cierre, lo deja en el log y sigue. Antes un rollback que fallaba dentro del except
    sacaba la excepción del bucle y el hilo moría sin avisar."""
    db = None
    try:
        db = (sesiones or SessionLocal)()
        trabajo(db)
        return True
    except Exception:
        registro.error("%s falló; se reintenta en la próxima pasada", descripcion, exc_info=True)
        try:
            if db is not None:
                db.rollback()
        except Exception:
            registro.error("%s: tampoco se pudo deshacer", descripcion, exc_info=True)
        return False
    finally:
        try:
            if db is not None:
                db.close()
        except Exception:
            registro.error("%s: no se pudo cerrar la sesión", descripcion, exc_info=True)
