from comun.logging import configurar_logging

configurar_logging()  # lo primero: lo que se registre al importar lo demás ya sale con hora, nivel y nombre del logger

from prometheus_fastapi_instrumentator import Instrumentator
import io
import logging
import math
import os
import sys
import unicodedata
import uuid
import httpx
from typing import Literal
from datetime import date, datetime, timedelta
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, Field, field_validator
from fastapi import FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from comun.auth import verificar_token, requiere_rol, security, security_opcional, usuario_opcional
from comun.auth import secreto_de_servicio_valido
from fastapi.security import HTTPAuthorizationCredentials
from comun.database import Base, engine, SessionLocal, get_db
from comun.migraciones import agregar_columnas_faltantes
from migraciones import (completar_cantidad_cosechada, separar_fecha_de_creacion, dar_plazo_a_los_pendientes_de_antes,
                         crear_envios_de_los_que_viajan, marcar_reservas_ya_avisadas)
import models
from sqlalchemy import case, func
from fastapi import FastAPI, Depends, HTTPException, Header, Query

from fastapi import UploadFile, File
from minio_client import subir_imagen, asegurar_bucket_publico
import pybreaker
import cache
import envios_almacen
import ofertas
import retiros
import trabajos
from eventos import EXCHANGE as EXCHANGE_DE_EVENTOS, registrar_evento
from rabbitmq_consumer import lanzar_consumidor_en_hilo
from comun import bandeja_salida
from comun.imagenes import leer_imagen_validada, LIMITE_CUERPO_BYTES, MENSAJE_MUY_GRANDE
from comun.unidades import con_unidad, numero_legible


Base.metadata.create_all(bind=engine)
# create_all() no agrega columnas a una tabla que ya existe (p. ej. productos.descripcion).
agregar_columnas_faltantes(engine, Base)
separar_fecha_de_creacion(engine)
completar_cantidad_cosechada(engine)
dar_plazo_a_los_pendientes_de_antes(engine)  # los retiros pendientes de antes: 7 días
crear_envios_de_los_que_viajan(engine)  # el primer envío al almacén de los productos que ya viajaban
marcar_reservas_ya_avisadas(engine)  # después de crear los envíos: no toca las reservas que esperan uno
bandeja_salida.asegurar_esquema(engine, EXCHANGE_DE_EVENTOS)  # los índices de la bandeja de salida


def _asegurar_una_resena_por_comprador():
    """El índice único de Resena en una base creada antes de que existiera (create_all no lo agrega). Si hubiera
    reseñas repetidas de antes, no se crea y lo sigue cuidando la comprobación de crear_resena."""
    try:
        with engine.begin() as conexion:
            conexion.exec_driver_sql(
                "CREATE UNIQUE INDEX IF NOT EXISTS uq_resena_producto_usuario ON resenas (producto_id, usuario_id)")
    except Exception as error:  # noqa: BLE001 - no impedir que el servicio arranque
        logging.getLogger(__name__).warning("No se creó el índice único de reseñas: %s", error)


_asegurar_una_resena_por_comprador()
breaker_productores = pybreaker.CircuitBreaker(fail_max=3, reset_timeout=30)

app = FastAPI()

Instrumentator().instrument(app).expose(app)


@app.exception_handler(RequestValidationError)
async def _errores_de_validacion(request, exc):
    """Igual que el manejador por defecto de FastAPI, pero sin el valor recibido ("input"): si el
    cliente manda NaN o Infinity, ese valor no se puede serializar a JSON y la respuesta 422 salía
    como un error 500."""
    detalle = [{clave: valor for clave, valor in error.items() if clave != "input"} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(detalle)})

@app.middleware("http")
async def limitar_el_tamano_de_las_subidas(request, call_next):
    """Rechaza por su Content-Length una subida demasiado grande ANTES de leer el cuerpo: sin esto el servidor
    recibía entero un archivo de cualquier tamaño y recién después decidía. Va antes del middleware de CORS a
    propósito (queda por dentro), para que el 413 también lleve las cabeceras CORS y el navegador muestre el
    mensaje en vez de un error de red."""
    if request.method == "POST" and request.url.path.endswith("/imagenes/subir"):
        longitud = request.headers.get("content-length", "")
        if longitud.isdigit() and int(longitud) > LIMITE_CUERPO_BYTES:
            return JSONResponse(status_code=413, content={"detail": MENSAJE_MUY_GRANDE})
    return await call_next(request)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

PRODUCTORES_URL = os.getenv("PRODUCTORES_URL", "http://localhost:8001")

# Lista fija de unidades válidas — hasta ahora Producto.unidad_medida no se validaba contra nada
# (string libre), pero UnidadAlternativa.unidad sí lo necesita para no terminar con valores
# inconsistentes ("Kg", "kilos", etc.) mezclados con los ya establecidos. Constante Python
# compartida en este servicio (la usa crear_unidad_alternativa) en vez de repetirla en cada
# endpoint. Mismo conjunto que ya usa el frontend en UNIDADES_MEDIDA (frontend/src/lib/productos.ts) —
# si se agrega una unidad acá, hay que agregarla ahí también.
UNIDADES_VALIDAS = ["kg", "unidad", "saco", "arroba", "litro"]

# Las 8 categorías del catálogo (mismo conjunto que CATEGORIAS_PRODUCTO en frontend/src/lib/productos.ts — si
# cambia en un lado, hay que cambiarlo en el otro). Antes la categoría era texto libre: cualquier
# cosa que un productor escribiera terminaba en la página pública del producto.
CATEGORIAS_VALIDAS = ("fruta", "verdura", "tuberculo", "grano", "legumbre", "lacteo", "huevo", "hierba")

# Unidades de venta de cada categoría, para los productos creados antes de que Productores mandara la de su alimento
# (H1 de la validación del 2026-10-13: la papa no se vende por unidades). Es la unión de las familias de cada categoría
# en productores/plantillas_produccion.UNIDADES_VENTA_POR_FAMILIA: si cambia allá, revisar acá.
UNIDADES_POR_CATEGORIA = {
    "tuberculo": ("kg", "saco", "arroba"),
    "grano": ("kg", "unidad", "saco", "arroba"),
    "legumbre": ("kg", "saco", "arroba"),
    "verdura": ("kg", "unidad", "saco"),
    "fruta": ("kg", "unidad", "saco"),
    "hierba": ("kg", "unidad"),
    "huevo": ("unidad",),
    "lacteo": ("kg", "unidad", "litro"),
}


def unidades_permitidas_de(producto) -> list[str] | None:
    """En qué unidades se puede vender el producto (la base siempre): la lista de su alimento o, en los de antes, la de
    su categoría. None = sin restricción (producto sin alimento ni categoría conocidos)."""
    if producto.unidades_permitidas:
        return producto.unidades_permitidas.split(",")
    unidades = UNIDADES_POR_CATEGORIA.get(producto.categoria)
    return list(unidades) if unidades else None


def alternativas_a_la_venta(producto, alternativas):
    """Las unidades alternativas que se ofrecen al comprador: las que el alimento permite. Las que no (p. ej. "unidad" en
    una papa de antes) no se publican; como Pedidos busca la unidad en esta misma respuesta, tampoco se pueden comprar."""
    permitidas = unidades_permitidas_de(producto)
    return [a for a in alternativas if permitidas is None or a["unidad"] in permitidas]


def normalizar_categoria(valor):
    """Devuelve la categoría canónica (minúsculas, sin tildes) o None si no es una de las 8."""
    if valor is None:
        return None
    sin_tildes = "".join(
        c for c in unicodedata.normalize("NFKD", str(valor).strip().lower()) if not unicodedata.combining(c)
    )
    return sin_tildes if sin_tildes in CATEGORIAS_VALIDAS else None


# Topes de lo que se puede escribir en un precio/factor/texto. NaN e Infinity entran por JSON
# (Python los acepta) y NaN pasa cualquier comparación "<= 0" sin saltar: se rechazan acá. El límite
# inferior (> 0) lo comprueba cada endpoint con su propio mensaje.
PRECIO_MAXIMO = 100_000            # soles por unidad de venta
FACTOR_MAXIMO = 10_000             # unidades base por unidad alternativa (ej. un saco de 50 kg)
COMENTARIO_RESENA_MAXIMO = 1_000
DESCRIPCION_MAXIMA = 600
TERMINO_BUSQUEDA_MAXIMO = 100


def _numero_acotado(valor, maximo):
    if valor is None:
        return None
    if not math.isfinite(valor):
        raise ValueError("debe ser un número válido")
    if valor > maximo:
        raise ValueError(f"no puede superar {maximo}")
    return valor


def _texto_acotado(valor, maximo):
    if valor is None:
        return None
    valor = valor.strip()
    if "\x00" in valor:
        raise ValueError("contiene caracteres no válidos")
    if len(valor) > maximo:
        raise ValueError(f"no puede superar {maximo} caracteres")
    return valor

class ProductoCrearDesdeCosecha(BaseModel):
    productor_id: str
    productor_nombre: str
    nombre: str
    unidad_medida: str = "kg"
    stock: int
    # Lo cosechado, en la misma unidad y entero como el stock (2026-12-17). Sin él, es el stock: el borrador nace con
    # toda la cosecha a la venta y el agricultor elige después cuánto pone en ChakraShop.
    cantidad_cosechada: int | None = None
    registro_produccion_id: str
    # Mismo campo y mismo criterio de obligatoriedad que RegistroProduccion.equivalencia_kg en
    # Productores (obligatorio solo si unidad_medida != "kg", validado abajo) — Productores ya lo
    # valida al crear el registro, esto es una segunda barrera del lado de Productos.
    equivalencia_kg: float | None = None
    # La categoría que corresponde al alimento (huevos → huevo, queso → lacteo...), ver
    # productores/plantillas_produccion.categoria_de. Si no es una de las 8, el borrador nace sin categoría.
    categoria: str | None = None
    # Las unidades en que se vende el alimento (productores/plantillas_produccion.unidades_venta); None = sin restricción.
    unidades_permitidas: list[str] | None = None

    @field_validator("unidades_permitidas")
    @classmethod
    def _unidades_conocidas(cls, valor):
        if valor is None:
            return None
        limpias = list(dict.fromkeys(valor))
        if not limpias or any(u not in UNIDADES_VALIDAS for u in limpias):
            raise ValueError(f"Las unidades deben ser de: {', '.join(UNIDADES_VALIDAS)}")
        return limpias

class ProductoActualizar(BaseModel):
    categoria: str | None = None
    precio: float | None = None
    # None = no tocar; "" = borrarla.
    descripcion: str | None = None
    # Cuánto de la cosecha se pone a la venta en ChakraShop (el stock del borrador); el resto lo vende por su cuenta.
    # None = no tocar. El tope (lo cosechado menos lo ya vendido por su cuenta y lo de su oferta directa) lo comprueba el
    # endpoint.
    stock: int | None = None

    @field_validator("descripcion")
    @classmethod
    def _descripcion_acotada(cls, valor):
        return _texto_acotado(valor, DESCRIPCION_MAXIMA)

    @field_validator("categoria")
    @classmethod
    def _categoria_valida(cls, valor):
        if valor is None:
            return None
        canonica = normalizar_categoria(valor)
        if canonica is None:
            raise ValueError("Categoría no válida. Elige una de: " + ", ".join(CATEGORIAS_VALIDAS))
        return canonica

    @field_validator("precio")
    @classmethod
    def _precio_acotado(cls, valor):
        return _numero_acotado(valor, PRECIO_MAXIMO)

class ImagenCrear(BaseModel):
    url: str
    orden: int = 0

class ResenaCrear(BaseModel):
    calificacion: int
    comentario: str | None = None

    @field_validator("comentario")
    @classmethod
    def _comentario_acotado(cls, valor):
        return _texto_acotado(valor, COMENTARIO_RESENA_MAXIMO)

# Tope de una línea de compra o reposición. Sin límite inferior, una cantidad negativa "descontaba" stock
# al revés: el stock subía en vez de bajar.
CANTIDAD_MAXIMA_LINEA = 1_000_000


# De dónde sale lo que se compra (2026-12-21): del almacén (el stock del producto, lo de siempre) o de la oferta directa
# del agricultor («En ChakraShop, lo entrego yo», su propio stock). Un pedido es de un solo origen; sin origen, es del
# almacén.
Origen = Literal["almacen", "directo"]


class DescontarStock(BaseModel):
    cantidad: int = Field(ge=1, le=CANTIDAD_MAXIMA_LINEA)

class ReponerStock(BaseModel):
    cantidad: int = Field(ge=1, le=CANTIDAD_MAXIMA_LINEA)
    origen: Origen = "almacen"


class OfertaDirectaCambiar(BaseModel):
    """Cuánto ofrece el agricultor para entregarlo él mismo (en la unidad del producto). 0 = quitar la oferta."""
    cantidad: int = Field(ge=0, le=CANTIDAD_MAXIMA_LINEA)


class EnvioAlmacenCrear(BaseModel):
    """«Mandar al almacén»: cuánto de lo que le queda manda el agricultor (en la unidad del producto)."""
    cantidad: int = Field(ge=1, le=CANTIDAD_MAXIMA_LINEA)


# ---- «Por mi cuenta» (lo que vende fuera de ChakraShop) y retiros del almacén (decisiones del 2026-12-12) ----
VENTA_FUERA_ANTIGUEDAD_MAXIMA_DIAS = 366   # una venta por su cuenta de hace más de un año no se registra
NOTA_RETIRO_MAXIMO = 300
HORAS_PERU = timedelta(hours=-5)           # Perú no cambia de hora: UTC-5 todo el año


class VentaFueraCrear(BaseModel):
    """Una venta «Por mi cuenta», fuera de ChakraShop: cuánto (en la unidad del producto), a cuánto (opcional) y qué
    día."""
    cantidad: float
    # Soles por unidad del producto. Sin precio, la venta solo cuenta la cantidad.
    precio_unitario: float | None = None
    # El día de la venta; sin él, hoy (en Perú).
    fecha_venta: date | None = None

    @field_validator("cantidad")
    @classmethod
    def _cantidad_valida(cls, valor):
        if valor is None or not math.isfinite(valor) or round(valor, 2) <= 0:
            raise ValueError("La cantidad debe ser mayor a 0")
        if valor > CANTIDAD_MAXIMA_LINEA:
            raise ValueError(f"La cantidad no puede superar {CANTIDAD_MAXIMA_LINEA}")
        return round(valor, 2)

    @field_validator("precio_unitario")
    @classmethod
    def _precio_valido(cls, valor):
        if valor is None:
            return None
        if not math.isfinite(valor) or round(valor, 2) <= 0:
            raise ValueError("El precio debe ser mayor a 0 (o déjalo vacío)")
        if valor > PRECIO_MAXIMO:
            raise ValueError(f"El precio no puede superar {PRECIO_MAXIMO}")
        return round(valor, 2)


class RetiroCrear(BaseModel):
    # Entera, como el stock del que sale.
    cantidad: int = Field(ge=1, le=CANTIDAD_MAXIMA_LINEA)
    # El día (en Perú) en que pasa a recogerlo: hoy o hasta 7 días adelante. Sin él, el último (como los pendientes de
    # antes): así una pantalla que todavía no lo pide sigue funcionando.
    fecha_recojo: date | None = None


class RetiroResolver(BaseModel):
    """Lo que anota quien cierra el retiro: el admin al entregarlo (opcional) o por qué se cancela."""
    nota: str | None = None

    @field_validator("nota")
    @classmethod
    def _nota_acotada(cls, valor):
        return _texto_acotado(valor, NOTA_RETIRO_MAXIMO) or None


OBSERVACIONES_LLEGADA_MAXIMO = 300


class LlegadaAlmacen(BaseModel):
    """Lo que el Admin comprobó al recibir el producto en el almacén."""
    # Unidades enteras, igual que el stock. El tope contra lo declarado por el productor lo comprueba el
    # endpoint (depende del producto).
    cantidad_recibida: int = Field(ge=1, le=CANTIDAD_MAXIMA_LINEA)
    # Lo declarado que tenía a la vista al confirmar: la merma se sella contra eso, así que si el agricultor lo cambió
    # mientras tanto la llegada se rechaza.
    cantidad_declarada: int = Field(ge=1, le=CANTIDAD_MAXIMA_LINEA)
    observaciones: str | None = None

    @field_validator("observaciones")
    @classmethod
    def _observaciones_acotadas(cls, valor):
        return _texto_acotado(valor, OBSERVACIONES_LLEGADA_MAXIMO) or None


class LineaDescuento(BaseModel):
    producto_id: uuid.UUID
    # En la unidad base del producto; puede ser fraccionaria (1 arroba = 11,5 kg) y se redondea hacia
    # arriba al descontar, porque el stock es un entero.
    cantidad: float = Field(gt=0, le=CANTIDAD_MAXIMA_LINEA, allow_inf_nan=False)


class DescontarLote(BaseModel):
    lineas: list[LineaDescuento] = Field(min_length=1, max_length=100)
    origen: Origen = "almacen"

class OrdenImagen(BaseModel):
    orden: int


class ReservaCrear(BaseModel):
    """H7: cuánto le interesa al comprador (opcional). Sin unidad, es la unidad base del producto."""
    cantidad: float | None = Field(default=None, gt=0, le=CANTIDAD_MAXIMA_LINEA)
    unidad: str | None = Field(default=None, max_length=20)

class BusquedaRegistrar(BaseModel):
    termino: str

    @field_validator("termino")
    @classmethod
    def _termino_acotado(cls, valor):
        return _texto_acotado(valor, TERMINO_BUSQUEDA_MAXIMO)

class UnidadAlternativaCrear(BaseModel):
    unidad: str
    precio: float
    factor_a_base: float

    @field_validator("precio")
    @classmethod
    def _precio_acotado(cls, valor):
        return _numero_acotado(valor, PRECIO_MAXIMO)

    @field_validator("factor_a_base")
    @classmethod
    def _factor_acotado(cls, valor):
        return _numero_acotado(valor, FACTOR_MAXIMO)

class UnidadAlternativaActualizar(BaseModel):
    precio: float | None = None
    factor_a_base: float | None = None

    @field_validator("precio")
    @classmethod
    def _precio_acotado(cls, valor):
        return _numero_acotado(valor, PRECIO_MAXIMO)

    @field_validator("factor_a_base")
    @classmethod
    def _factor_acotado(cls, valor):
        return _numero_acotado(valor, FACTOR_MAXIMO)

# Circuit Breaker de Productos hacia Productores (RNF01). Todas las rutas que preguntan "¿quién es el productor de
# este token?" pasan por acá. Antes el breaker envolvía una función que nadie llamaba y cada ruta iba directo a
# Productores: con Productores caído, cada petición esperaba su propio intento. Ahora, tras 3 fallos seguidos, el
# circuito se abre 30 s y las rutas responden 503 al instante, sin intentar conectar.
# Solo cuentan como fallo los errores de red: un 404 ("todavía no tienes perfil") es una respuesta válida.
@breaker_productores
def _pedir_productor_me(token: str):
    with httpx.Client() as client:
        return client.get(
            f"{PRODUCTORES_URL}/productores/me",
            headers={"Authorization": f"Bearer {token}"},
            timeout=5,
        )


def productor_del_token(token: str):
    """GET /productores/me con el token del usuario, a través del breaker. Productores caído (o el circuito abierto)
    es 503; cualquier otra respuesta (200, 404 sin perfil) la decide quien llama."""
    try:
        return _pedir_productor_me(token)
    except (pybreaker.CircuitBreakerError, httpx.RequestError):
        raise HTTPException(status_code=503, detail="Servicio de Productores no disponible")

@app.on_event("startup")
def lanzar_relevo_de_eventos():
    bandeja_salida.lanzar_relevo_en_hilo()  # el único que publica: lo que dejó registrar_evento, en orden


@app.on_event("startup")
def lanzar_consumidor():
    lanzar_consumidor_en_hilo()  # sigue lo que Transporte baja de los envíos al almacén


@app.on_event("startup")
def lanzar_hilo_de_los_trabajos():
    # Una pasada por minuto: vence los retiros, avisa el día antes y sella los entregados; sella las ofertas directas.
    trabajos.lanzar_en_hilo()


@app.on_event("startup")
def preparar_almacen_de_imagenes():
    """Crea el bucket de imágenes (y su lectura pública) si no existe: en un MinIO nuevo no hay nada. Best-effort: MinIO
    puede tardar en estar listo, y subir_imagen lo vuelve a intentar en la primera subida."""
    try:
        asegurar_bucket_publico()
    except Exception:
        logging.getLogger(__name__).warning("No se pudo preparar el bucket de imágenes al arrancar", exc_info=True)


@app.get("/salud")
def salud():
    return {"estado": "ok", "servicio": "productos"}

USUARIOS_URL = os.getenv("USUARIOS_URL", "http://localhost:8006")
PEDIDOS_URL = os.getenv("PEDIDOS_URL", "http://localhost:8003")
TRANSPORTE_URL = os.getenv("TRANSPORTE_URL", "http://localhost:8004")

def _nombre_publico(nombre: str | None) -> str:
    """Cómo se ve quién escribió una reseña: nombre e inicial del apellido ("Rosa Q."). La lista es pública y antes
    mostraba el nombre completo del comprador a cualquiera."""
    partes = (nombre or "").split()
    if not partes:
        return "Comprador"
    return partes[0] if len(partes) == 1 else f"{partes[0]} {partes[1][0].upper()}."


@app.get("/productos/{producto_id}/resenas")
def listar_resenas(producto_id: str, db: Session = Depends(get_db)):
    resenas = db.query(models.Resena).filter(
        models.Resena.producto_id == producto_id
    ).order_by(models.Resena.fecha_creacion.desc()).all()
    return [{**jsonable_encoder(r), "usuario_nombre": _nombre_publico(r.usuario_nombre)} for r in resenas]

# Antes cualquiera con sesión (también el agricultor dueño del producto) dejaba reseñas sin haber comprado, y cuantas
# quisiera: el promedio que se ve en el catálogo se podía inflar o hundir a mano. Ahora solo califica un comprador que
# RECIBIÓ el producto (Pedidos lo dice con el token del propio comprador) y una sola vez.
def _productos_que_recibio(client: httpx.Client, token: str) -> set[str]:
    try:
        resp = client.get(f"{PEDIDOS_URL}/pedidos/mios/productos-recibidos",
                          headers={"Authorization": f"Bearer {token}"}, timeout=5)
    except httpx.RequestError:
        resp = None
    if resp is None or resp.status_code != 200:
        raise HTTPException(status_code=503, detail="No pudimos comprobar tu compra. Intenta de nuevo en un momento.")
    return set(resp.json().get("productos") or [])


@app.post("/productos/{producto_id}/resenas")
def crear_resena(
        producto_id: uuid.UUID,
        datos: ResenaCrear,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("comprador")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    if datos.calificacion < 1 or datos.calificacion > 5:
        raise HTTPException(status_code=422, detail="La calificación debe ser entre 1 y 5")

    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    usuario_id = usuario.get("sub")
    ya_califico = db.query(models.Resena).filter(models.Resena.producto_id == producto_id,
                                                 models.Resena.usuario_id == usuario_id).first()
    if ya_califico:
        raise HTTPException(status_code=409, detail="Ya calificaste este producto.")

    with httpx.Client() as client:
        if str(producto_id) not in _productos_que_recibio(client, credenciales.credentials):
            raise HTTPException(status_code=403, detail="Solo quien compró y recibió este producto puede calificarlo.")
        try:
            resp = client.get(
                f"{USUARIOS_URL}/usuarios/{usuario_id}",
                headers={"Authorization": f"Bearer {credenciales.credentials}"},
                timeout=5,
            )
        except httpx.RequestError:
            usuario_nombre = "Usuario"
        else:
            usuario_nombre = resp.json().get("nombre", "Usuario") if resp.status_code == 200 else "Usuario"

    nueva_resena = models.Resena(
        producto_id=producto_id,
        usuario_id=usuario_id,
        usuario_nombre=usuario_nombre,
        calificacion=datos.calificacion,
        comentario=datos.comentario,
    )
    db.add(nueva_resena)
    try:
        db.commit()
    except IntegrityError:  # doble clic: la otra petición ya la guardó (índice uq_resena_producto_usuario)
        db.rollback()
        raise HTTPException(status_code=409, detail="Ya calificaste este producto.")
    db.refresh(nueva_resena)
    # calificacion_promedio/total_resenas se muestran tanto en el catálogo como en el detalle,
    # así que una reseña nueva deja ambos cachés desactualizados igual que un cambio de stock.
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id))
    return nueva_resena

# 3 claves dedicadas (sin fallback hardcodeado a propósito — ver el mismo comentario en
# usuarios/main.py) en vez del SERVICIO_SECRETO único de antes: cada endpoint interno valida
# contra la clave de SU llamador específico, no una compartida por los tres.
PAGOS_A_PRODUCTOS_SECRETO = os.getenv("PAGOS_A_PRODUCTOS_SECRETO") or sys.exit("Falta la variable de entorno PAGOS_A_PRODUCTOS_SECRETO: el servicio no arranca sin ella.")  # reponer_stock (Pagos llama tras un pago rechazado)
PEDIDOS_A_PRODUCTOS_SECRETO = os.getenv("PEDIDOS_A_PRODUCTOS_SECRETO") or sys.exit("Falta la variable de entorno PEDIDOS_A_PRODUCTOS_SECRETO: el servicio no arranca sin ella.")  # descontar_stock (Pedidos llama al crear un pedido)
QA_LIMPIEZA_SECRETO = os.getenv("QA_LIMPIEZA_SECRETO") or sys.exit("Falta la variable de entorno QA_LIMPIEZA_SECRETO: el servicio no arranca sin ella.")  # eliminar_producto (DELETE de limpieza QA)
CERTIFICACION_URL = os.getenv("CERTIFICACION_URL", "http://localhost:8008")
PRODUCTOS_A_CERTIFICACION_SECRETO = os.getenv("PRODUCTOS_A_CERTIFICACION_SECRETO") or sys.exit("Falta la variable de entorno PRODUCTOS_A_CERTIFICACION_SECRETO: el servicio no arranca sin ella.")  # registrar la llegada al almacén en la cadena (Productos llama a Certificación)
PRODUCTORES_A_PRODUCTOS_SECRETO = os.getenv("PRODUCTORES_A_PRODUCTOS_SECRETO") or sys.exit("Falta la variable de entorno PRODUCTORES_A_PRODUCTOS_SECRETO: el servicio no arranca sin ella.")  # crear_producto_desde_cosecha (Productores llama al aprobar una cosecha — sub-entrega 3, todavía no conectado)

@app.post("/productos/{producto_id}/stock/reponer")
def reponer_stock(producto_id: str, datos: ReponerStock, x_servicio_secreto: str = Header(None), db: Session = Depends(get_db)):
    if not secreto_de_servicio_valido(x_servicio_secreto, PAGOS_A_PRODUCTOS_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).with_for_update().first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    if datos.origen == "directo":
        # A la oferta de la que salió, aunque la venta directa esté cerrada (ver reponer_stock_lote).
        oferta = _ofertas_bloqueadas(db, [producto.id]).get(producto.id)
        if oferta is None:
            raise HTTPException(status_code=404, detail="Este producto no tiene oferta directa")
        oferta.stock += datos.cantidad
    else:
        producto.stock += datos.cantidad
    db.commit()
    db.refresh(producto)
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id))
    return producto

# POST /productos se eliminó: dejaba a cualquier productor publicar un producto "disponible" con
# nombre, precio, stock y unidad libres, sin cosecha, sin verificación y sin certificación. Un
# producto solo nace cuando el agricultor completa su cosecha con la foto tomada en la chacra
# (crear_producto_desde_cosecha, más abajo),
# pasa por borrador -> en_transito -> disponible y su cadena de certificación se registra en ese mismo flujo.

@app.post("/productos/{producto_id}/imagenes/subir")
def subir_imagen_producto(
        producto_id: str,
        archivo: UploadFile = File(...),
        orden: int = 0,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    if archivo.content_type not in ["image/jpeg", "image/png", "image/webp"]:
        raise HTTPException(status_code=422, detail="Solo se permiten imágenes JPEG, PNG o WEBP")

    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor para subir imágenes")

    productor = resp.json()
    if str(producto.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="No puedes modificar un producto que no te pertenece")

    total_imagenes = db.query(models.ProductoImagen).filter(
        models.ProductoImagen.producto_id == producto_id
    ).count()
    if total_imagenes >= 5:
        raise HTTPException(status_code=409, detail="Este producto ya tiene el máximo de 5 imágenes")

    # Tamaño y contenido reales (ver comun/imagenes.py): el content-type de arriba solo lo declara el cliente.
    datos_imagen, tipo_imagen = leer_imagen_validada(archivo)
    try:
        url_publica = subir_imagen(io.BytesIO(datos_imagen), tipo_imagen)
    except Exception:
        raise HTTPException(status_code=502, detail="No se pudo subir la imagen al almacenamiento")

    nueva_imagen = models.ProductoImagen(
        producto_id=producto_id,
        url=url_publica,
        orden=orden,
    )
    db.add(nueva_imagen)
    db.commit()
    db.refresh(nueva_imagen)
    # imagen_principal (catálogo) y el arreglo "imagenes" (detalle) cambian con esto.
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id))
    return nueva_imagen

@app.delete("/productos/imagenes/{imagen_id}")
def eliminar_imagen(
        imagen_id: str,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    imagen = db.query(models.ProductoImagen).filter(models.ProductoImagen.id == imagen_id).first()
    if not imagen:
        raise HTTPException(status_code=404, detail="Imagen no encontrada")

    producto = db.query(models.Producto).filter(models.Producto.id == imagen.producto_id).first()

    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor")

    productor = resp.json()
    if str(producto.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="No puedes eliminar imágenes de un producto que no te pertenece")

    producto_id_afectado = str(producto.id)
    db.delete(imagen)
    db.commit()
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id_afectado))
    return {"mensaje": "Imagen eliminada"}

@app.delete("/productos/{producto_id}")
def eliminar_producto(producto_id: str, db: Session = Depends(get_db), x_servicio_secreto: str = Header(None)):
    if not secreto_de_servicio_valido(x_servicio_secreto, QA_LIMPIEZA_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    # Solo para limpiar datos de prueba. Lo que cuelga del producto va primero: sin esto, uno con ventas por su cuenta,
    # un envío o una oferta hacía fallar el borrado con un 500 por la clave foránea.
    for modelo in (models.ProductoImagen, models.Resena, models.Reserva, models.UnidadAlternativa, models.VentaFuera,
                   models.RetiroAlmacen, models.OfertaDirecta, models.EnvioAlmacen):
        db.query(modelo).filter(modelo.producto_id == producto_id).delete()
    db.delete(producto)
    db.commit()
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id))
    return {"mensaje": "Producto eliminado"}

# Precio de referencia: qué tan reciente y con cuántos productos de cuántos productores vale como precio de mercado.
REFERENCIA_DIAS = 90
REFERENCIA_MIN_PRODUCTOS = 3
REFERENCIA_MIN_PRODUCTORES = 2


@app.get("/productos/precio-referencia")
def precio_referencia(nombre: str = Query(..., min_length=1, max_length=200), db: Session = Depends(get_db)):
    """Precio de mercado de referencia para un nombre de cultivo/producto: promedio (AVG) del
    precio entre todos los productos del catálogo con ese nombre exacto (sin distinguir
    mayúsculas/minúsculas). Público — lo usa el Módulo de Gestión Económica de Productores para
    estimar ingresos, pero no requiere pertenecer a nadie en particular.

    El nombre va en la consulta y no en la ruta (2026-12-23): lo escribe el agricultor, y uno con barra («Papa
    amarilla/huayro») no puede ir en una ruta (el gateway rechaza la barra codificada).

    LIMITACIÓN CONOCIDA: promedia el campo "precio" tal cual está en cada producto, sin agrupar
    por unidad_medida — si el mismo nombre de producto existe en el catálogo con precios en
    distintas unidades (ej. "Papa" vendida por kg en un caso y por saco en otro), el promedio
    mezcla unidades distintas y deja de ser un precio-por-kg real. Aceptado así para este primer
    módulo (así se especificó); si se vuelve un problema real, la forma correcta sería promediar
    solo dentro de una misma unidad_medida, o normalizar todo a precio-por-kg antes de promediar.

    Qué productos entran (2026-11-15; antes entraban todos, también los borradores y los de un solo productor):
    - solo los que están a la venta: "en_transito" o "disponible" (un "disponible" con stock 0 —agotado— cuenta: su
      precio fue real). Los borradores no: su precio todavía no lo vio ningún comprador;
    - solo los publicados en los últimos REFERENCIA_DIAS días (fecha_publicacion: cuando salió a la venta, no cuando
      nació el borrador, que es fecha_creacion);
    - muestra mínima: REFERENCIA_MIN_PRODUCTOS productos de REFERENCIA_MIN_PRODUCTORES productores distintos. Con
      menos, precio_promedio es None ("Sin precio de referencia suficiente"): el precio de un solo productor no es un
      precio de mercado.
    Siempre devuelve con cuántos productos y productores contó, para mostrar "basado en N productos de M productores".
    """
    nombre_normalizado = nombre.strip()
    filas = db.query(models.Producto.precio, models.Producto.productor_id).filter(
        func.lower(models.Producto.nombre) == nombre_normalizado.lower(),
        models.Producto.estado.in_(["en_transito", "disponible"]),
        models.Producto.precio.isnot(None),
        models.Producto.precio > 0,
        models.Producto.fecha_publicacion >= datetime.utcnow() - timedelta(days=REFERENCIA_DIAS),
    ).all()
    productores = {str(productor_id) for _precio, productor_id in filas}
    respuesta = {
        "nombre_producto": nombre_normalizado,
        "precio_promedio": None,
        "productos_usados": len(filas),
        "productores_usados": len(productores),
        "minimo_productos": REFERENCIA_MIN_PRODUCTOS,
        "minimo_productores": REFERENCIA_MIN_PRODUCTORES,
        "dias": REFERENCIA_DIAS,
    }
    if len(filas) < REFERENCIA_MIN_PRODUCTOS or len(productores) < REFERENCIA_MIN_PRODUCTORES:
        return {**respuesta, "mensaje": "Sin precio de referencia suficiente"}

    promedio = sum(float(precio) for precio, _productor_id in filas) / len(filas)
    return {**respuesta, "precio_promedio": round(promedio, 2)}

def _ofertas_y_envios_visibles(db: Session, ids) -> tuple[dict, dict]:
    """Lo que el catálogo y el detalle muestran de cada origen (2026-12-21), con una consulta por tabla:
    - oferta_directa: {producto_id: {"stock"}} de las ofertas con stock, SOLO con la venta directa abierta. Nunca dice
      dónde está el agricultor: eso no está aquí.
    - en_camino: {producto_id: cantidad} del envío que viene al almacén (lo que se puede reservar con el almacén en 0)."""
    if not ids:
        return {}, {}
    visibles = {}
    if ofertas.venta_directa_activa():
        visibles = {str(o.producto_id): {"stock": o.stock} for o in db.query(models.OfertaDirecta).filter(
            models.OfertaDirecta.producto_id.in_(ids), models.OfertaDirecta.stock > 0).all()}
    en_camino = {str(e.producto_id): e.cantidad for e in db.query(models.EnvioAlmacen).filter(
        models.EnvioAlmacen.producto_id.in_(ids), models.EnvioAlmacen.estado == "en_camino").all()}
    return visibles, en_camino


@app.get("/productos")
def listar_productos(db: Session = Depends(get_db)):
    # Cache-aside: catálogo completo, TTL corto (ver cache.TTL_SEGUNDOS). Cualquier acción que
    # cambie lo que se ve acá (crear producto, stock, imágenes, reseñas) invalida esta clave de
    # inmediato — el TTL es solo la red de seguridad, no el mecanismo principal de frescura.
    cacheado = cache.obtener(cache.CLAVE_CATALOGO)
    if cacheado is not None:
        return cacheado

    # en_transito Y disponible: el comprador necesita ver ambos para poder reservar los que
    # todavía están en camino (POST /productos/{id}/reservar) o comprar directo los que ya
    # llegaron al almacén — el campo "estado" en la respuesta es lo que el frontend usa para
    # distinguir qué botón mostrar.
    productos = db.query(models.Producto).filter(
        models.Producto.estado.in_(["en_transito", "disponible"])
    ).all()

    imagenes = db.query(models.ProductoImagen).order_by(models.ProductoImagen.orden).all()
    primera_imagen_por_producto = {}
    for img in imagenes:
        pid = str(img.producto_id)
        if pid not in primera_imagen_por_producto:
            primera_imagen_por_producto[pid] = img.url

    stats_resenas = db.query(
        models.Resena.producto_id,
        func.avg(models.Resena.calificacion),
        func.count(models.Resena.id),
    ).group_by(models.Resena.producto_id).all()
    stats_por_producto = {
        str(pid): (round(float(promedio), 1), total)
        for pid, promedio, total in stats_resenas
    }

    # Join simple, una sola query para todo el catálogo — igual que imagenes/stats_resenas de
    # arriba: el frontend necesita ver las unidades alternativas de cada producto para poder
    # ofrecer "comprar por saco" además de "comprar por kg" sin una llamada aparte por producto.
    unidades_alt = db.query(models.UnidadAlternativa).filter(
        models.UnidadAlternativa.producto_id.in_([p.id for p in productos])
    ).order_by(models.UnidadAlternativa.unidad).all() if productos else []
    unidades_por_producto = {}
    for u in unidades_alt:
        unidades_por_producto.setdefault(str(u.producto_id), []).append({
            "id": u.id,
            "unidad": u.unidad,
            "precio": u.precio,
            "factor_a_base": u.factor_a_base,
        })
    ofertas_visibles, en_camino = _ofertas_y_envios_visibles(db, [p.id for p in productos])

    resultado = [
        {
            "id": p.id,
            "productor_id": p.productor_id,
            "productor_nombre": p.productor_nombre,
            "nombre": p.nombre,
            "categoria": p.categoria,
            "precio": p.precio,
            "stock": p.stock,
            "unidad_medida": p.unidad_medida,
            "equivalencia_kg": p.equivalencia_kg,
            "imagen_url": p.imagen_url,
            "fecha_publicacion": p.fecha_publicacion,
            "imagen_principal": primera_imagen_por_producto.get(str(p.id)),
            "calificacion_promedio": stats_por_producto.get(str(p.id), (None, 0))[0],
            "total_resenas": stats_por_producto.get(str(p.id), (None, 0))[1],
            "estado": p.estado,
            # La siembra de la que nació (None en los creados a mano), igual que en el detalle: con ella el admin
            # consulta la geocerca de la cosecha al recibirla en el almacén.
            "registro_produccion_id": p.registro_produccion_id,
            "unidades_alternativas": alternativas_a_la_venta(p, unidades_por_producto.get(str(p.id), [])),
            "unidades_permitidas": unidades_permitidas_de(p),
            # «Directo del agricultor» (2026-12-21): stock es el del almacén; esto, lo que el agricultor entrega él mismo.
            "oferta_directa": ofertas_visibles.get(str(p.id)),
            "en_camino": en_camino.get(str(p.id)),
        }
        for p in productos
    ]
    cache.guardar(cache.CLAVE_CATALOGO, resultado)
    return resultado

# Lo que el comprador reservó (para que la página del producto diga "te avisaremos" en vez de ofrecer reservar otra
# vez). Va antes de /productos/{producto_id}, que se comería "mis-reservas" como id.
@app.get("/productos/mis-reservas")
def mis_reservas(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("comprador"))):
    # Solo las que esperan: las ya avisadas (su producto llegó) no le dicen "te avisaremos".
    filas = db.query(models.Reserva).filter(models.Reserva.comprador_id == usuario.get("sub"),
                                            models.Reserva.avisada_en.is_(None)).all()
    return {"productos": sorted(str(r.producto_id) for r in filas),
            # H7: cuánto pidió en cada una (para decirle "reservaste 2 sacos")
            "reservas": [{"producto_id": str(r.producto_id), "cantidad": float(r.cantidad) if r.cantidad is not None else None,
                          "unidad": r.unidad} for r in filas]}


@app.get("/productos/mios")
def listar_mis_productos(
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """Reemplaza el patrón del frontend de traer TODO el catálogo (GET /productos) y filtrar del
    lado del cliente por productor_id — acá el filtro ya viene hecho, y a diferencia del
    catálogo público, incluye los productos en "borrador" (para que el productor pueda verlos y
    completarlos). Sin caché a propósito: es data personal de bajo tráfico, no el catálogo
    compartido por todos los compradores."""
    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes crear tu perfil de productor antes de ver tus productos")

    productor_id = resp.json()["id"]

    productos = db.query(models.Producto).filter(
        models.Producto.productor_id == productor_id
    ).order_by(models.Producto.fecha_creacion.desc()).all()  # los borradores no tienen fecha_publicacion

    imagenes = db.query(models.ProductoImagen).filter(
        models.ProductoImagen.producto_id.in_([p.id for p in productos])
    ).order_by(models.ProductoImagen.orden).all() if productos else []
    primera_imagen_por_producto = {}
    for img in imagenes:
        pid = str(img.producto_id)
        if pid not in primera_imagen_por_producto:
            primera_imagen_por_producto[pid] = img.url
    fuera = resumenes_fuera(db, productos)

    return [
        {
            "id": p.id,
            "productor_id": p.productor_id,
            "productor_nombre": p.productor_nombre,
            "nombre": p.nombre,
            "categoria": p.categoria,
            "precio": p.precio,
            "stock": p.stock,
            "unidad_medida": p.unidad_medida,
            "imagen_url": p.imagen_url,
            "fecha_creacion": p.fecha_creacion,
            "fecha_publicacion": p.fecha_publicacion,
            "imagen_principal": primera_imagen_por_producto.get(str(p.id)),
            "estado": p.estado,
            "registro_produccion_id": p.registro_produccion_id,
            "descripcion": p.descripcion,
            "unidades_permitidas": unidades_permitidas_de(p),
            "cantidad_cosechada": p.cantidad_cosechada,
            "cantidad_publicada": p.cantidad_publicada,
            "fuera": fuera.get(str(p.id)),
        }
        for p in productos
    ]

# ============ «POR MI CUENTA» Y RETIROS DEL ALMACÉN (decisiones del 2026-12-12) ============
# Lo que le queda "fuera" de una cosecha al agricultor: lo que no puso a la venta aquí, más lo que retiró del almacén,
# menos lo que ya registró como vendido por su cuenta. Las rutas van antes de GET /productos/{producto_id}: si no,
# "/productos/retiros" la tomaría esa ruta como un id.

def _quedo_fuera_de_la_cosecha(producto) -> int:
    """Lo que el agricultor no puso a la venta en ChakraShop. En un borrador (o uno cerrado), lo cosechado menos su stock
    (lo que piensa poner); ya publicado, lo cosechado menos lo que puso. 0 si no se sabe lo cosechado (productos de
    antes)."""
    if producto.cantidad_cosechada is None:
        return 0
    puesta = producto.stock if producto.estado in models.SIN_PUBLICAR else producto.cantidad_publicada
    if puesta is None:
        return 0
    return max(0, producto.cantidad_cosechada - puesta)


def _oferta_salida(oferta) -> dict:
    return {"stock": oferta.stock, "asignada": oferta.asignada, "vendido": oferta.asignada - oferta.stock,
            "sellada": oferta.sellado_en is not None}


def _envio_salida(envio, producto=None) -> dict:
    salida = {
        "id": str(envio.id),
        "producto_id": str(envio.producto_id),
        "cantidad": envio.cantidad,
        "cantidad_inicial": envio.cantidad_inicial,  # si la bajó: lo que había declarado, y cuándo la bajó
        "bajado_en": envio.bajado_en,
        "al_publicar": envio.al_publicar,
        "estado": envio.estado,
        "fecha_creacion": envio.fecha_creacion,
        "cantidad_recibida": envio.cantidad_recibida,
        "merma": envio.cantidad - envio.cantidad_recibida if envio.cantidad_recibida is not None else None,
        "observaciones": envio.observaciones,
        "fecha_llegada": envio.fecha_llegada,
    }
    if producto is not None:
        salida.update({"producto_nombre": producto.nombre, "productor_nombre": producto.productor_nombre,
                       "unidad_medida": producto.unidad_medida or "kg"})
    return salida


def resumenes_fuera(db: Session, productos) -> dict:
    """{producto_id: resumen} de lo que cada producto tiene fuera del almacén, con pocas consultas para todos juntos.

    «Te queda por vender» (disponible) es lo que el agricultor tiene y todavía no comprometió (decisiones del
    2026-12-21): lo que no mandó al almacén al publicar (quedo_fuera) más lo que retiró del almacén, menos lo que vendió
    por su cuenta, lo que mandó después al almacén («Mandar al almacén») y lo que puso en su oferta directa (asignada: lo
    que sigue en la oferta más lo que ya se vendió así). La merma de un envío no vuelve: se mandó y no llegó. Lo que bajó
    antes de mandarlo sí (envios_almacen.py): no está en la cantidad del envío ni en la publicada."""
    ids = [p.id for p in productos]
    if not ids:
        return {}
    cantidad_con_precio = case((models.VentaFuera.precio_unitario.isnot(None), models.VentaFuera.cantidad), else_=0)
    ventas = {
        str(producto_id): (float(cantidad), float(soles), float(con_precio), cuantas)
        for producto_id, cantidad, soles, con_precio, cuantas in db.query(
            models.VentaFuera.producto_id,
            func.coalesce(func.sum(models.VentaFuera.cantidad), 0),
            # cantidad * NULL es NULL y SUM lo salta: solo suman las ventas con precio.
            func.coalesce(func.sum(models.VentaFuera.cantidad * models.VentaFuera.precio_unitario), 0),
            func.coalesce(func.sum(cantidad_con_precio), 0),
            func.count(models.VentaFuera.id),
        ).filter(models.VentaFuera.producto_id.in_(ids), models.VentaFuera.anulada_en.is_(None))
        .group_by(models.VentaFuera.producto_id).all()
    }
    retirados = {
        str(producto_id): int(total)
        for producto_id, total in db.query(models.RetiroAlmacen.producto_id, func.sum(models.RetiroAlmacen.cantidad))
        .filter(models.RetiroAlmacen.producto_id.in_(ids), models.RetiroAlmacen.estado == "entregado")
        .group_by(models.RetiroAlmacen.producto_id).all()
    }
    pendientes = {
        str(r.producto_id): r for r in db.query(models.RetiroAlmacen).filter(
            models.RetiroAlmacen.producto_id.in_(ids), models.RetiroAlmacen.estado == "pendiente").all()
    }
    enviados = {
        str(producto_id): int(total)
        for producto_id, total in db.query(models.EnvioAlmacen.producto_id, func.sum(models.EnvioAlmacen.cantidad))
        .filter(models.EnvioAlmacen.producto_id.in_(ids), models.EnvioAlmacen.al_publicar.is_(False))
        .group_by(models.EnvioAlmacen.producto_id).all()
    }
    en_camino = {
        str(e.producto_id): e for e in db.query(models.EnvioAlmacen).filter(
            models.EnvioAlmacen.producto_id.in_(ids), models.EnvioAlmacen.estado == "en_camino").all()
    }
    reservado = {
        str(producto_id): {"personas": personas, "cantidad": round(float(cantidad), 2)}
        for producto_id, personas, cantidad in db.query(
            models.Reserva.producto_id, func.count(models.Reserva.id),
            func.coalesce(func.sum(models.Reserva.cantidad * func.coalesce(models.UnidadAlternativa.factor_a_base, 1)), 0),
        ).outerjoin(models.UnidadAlternativa, (models.UnidadAlternativa.producto_id == models.Reserva.producto_id)
                    & (models.UnidadAlternativa.unidad == models.Reserva.unidad))
        .filter(models.Reserva.producto_id.in_([e.producto_id for e in en_camino.values()]),
                models.Reserva.avisada_en.is_(None))
        .group_by(models.Reserva.producto_id).all()
    } if en_camino else {}
    ofertas_directas = {
        str(o.producto_id): o for o in db.query(models.OfertaDirecta).filter(models.OfertaDirecta.producto_id.in_(ids)).all()
    }
    resultado = {}
    for p in productos:
        clave = str(p.id)
        vendido, soles, con_precio, cuantas = ventas.get(clave, (0.0, 0.0, 0.0, 0))
        quedo = _quedo_fuera_de_la_cosecha(p)
        retirado = retirados.get(clave, 0)
        enviado = enviados.get(clave, 0)
        oferta = ofertas_directas.get(clave)
        asignada = oferta.asignada if oferta else 0
        pendiente = pendientes.get(clave)
        envio = en_camino.get(clave)
        resultado[clave] = {
            "quedo_fuera": quedo,          # de la cosecha, lo que no mandó al almacén al publicar
            "retirado": retirado,          # lo que sacó del almacén (retiros entregados)
            "vendido": round(vendido, 2),  # lo que anotó como vendido por su cuenta (sin las anuladas)
            "enviado_al_almacen": enviado,  # lo que mandó después de publicar («Mandar al almacén»)
            # «Te queda por vender»
            "disponible": round(max(0.0, quedo + retirado - vendido - enviado - asignada), 2),
            "ventas": cuantas,
            "ingreso": round(soles, 2),    # solo de las ventas con precio
            "cantidad_con_precio": round(con_precio, 2),
            "precio_promedio": round(soles / con_precio, 2) if con_precio else None,
            "retiro_pendiente": {"id": str(pendiente.id), "cantidad": pendiente.cantidad,
                                 "fecha_solicitud": pendiente.fecha_solicitud,
                                 "fecha_recojo": pendiente.fecha_recojo} if pendiente else None,
            "oferta_directa": _oferta_salida(oferta) if oferta else None,  # «En ChakraShop, lo entrego yo»
            # Con lo reservado que lo espera, en la unidad del producto (quien no dijo cuánto solo cuenta como persona): si
            # va a bajar a menos que eso, su pantalla se lo advierte. Una reserva no aparta stock.
            "envio_en_camino": {**_envio_salida(envio), "reservado": reservado.get(clave, {"personas": 0, "cantidad": 0.0})}
            if envio else None,
        }
    return resultado


def _stock_valido_del_borrador(db: Session, producto, stock: int) -> int:
    """«En ChakraShop, desde el almacén»: cuánto de la cosecha manda el agricultor al publicar. 0 si todo lo tiene él (para
    entregarlo él mismo o para venderlo por su cuenta) y, como mucho, lo cosechado menos lo que ya anotó como vendido por
    su cuenta y lo que puso en su oferta directa (eso ya no lo puede mandar)."""
    if producto.cantidad_cosechada is None:
        raise HTTPException(status_code=422, detail="Este borrador no guarda cuánto se cosechó: no se puede cambiar la cantidad.")
    if stock < 0:
        raise HTTPException(status_code=422, detail="La cantidad no puede ser negativa.")
    resumen = resumenes_fuera(db, [producto])[str(producto.id)]
    vendido = resumen["vendido"]
    ofrecido = resumen["oferta_directa"]["asignada"] if resumen["oferta_directa"] else 0
    maximo = math.floor(producto.cantidad_cosechada - vendido - ofrecido)
    if stock > maximo:
        partes = [f"cosechaste {producto.cantidad_cosechada}"]
        if vendido:
            partes.append(f"ya anotaste {numero_legible(vendido)} vendidos por tu cuenta")
        if ofrecido:
            partes.append(f"pusiste {ofrecido} en «En ChakraShop, lo entrego yo»")
        porque = "es lo que cosechaste" if len(partes) == 1 else f"{', '.join(partes[:-1])} y {partes[-1]}"
        raise HTTPException(status_code=422, detail=f"Como mucho puedes mandar {con_unidad(max(maximo, 0), producto.unidad_medida)} "
                                                    f"al almacén: {porque}.")
    return stock


def _no_alcanza(queda: float, unidad: str | None, para: str) -> str:
    """El 422 de cuando se quiere comprometer más de lo que le queda por vender (para: "mandar al almacén"...)."""
    if queda <= 0:
        return f"No te queda nada por vender de esta cosecha para {para}."
    return f"Solo te quedan {con_unidad(queda, unidad)} por vender: es lo más que puedes {para}."


def _productor_id_del_token(credenciales: HTTPAuthorizationCredentials) -> str:
    """El id del perfil de productor del token. Se resuelve ANTES de bloquear filas: es una llamada a Productores."""
    resp = productor_del_token(credenciales.credentials)
    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor")
    return str(resp.json()["id"])


def _producto_del_productor(db: Session, producto_id, productor_id: str, bloquear: bool = False):
    consulta = db.query(models.Producto).filter(models.Producto.id == producto_id)
    if bloquear:
        consulta = consulta.with_for_update()
    producto = consulta.first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    if str(producto.productor_id) != productor_id:
        raise HTTPException(status_code=403, detail="Este producto no es tuyo")
    return producto


def _fecha_de_venta_valida(fecha: date | None) -> datetime:
    """El día de la venta por su cuenta: hoy si no se dice; nunca en el futuro (un día de margen por la hora del celular)
    ni de hace más de un año."""
    hoy = (datetime.utcnow() + HORAS_PERU).date()
    fecha = fecha or hoy
    if fecha > hoy + timedelta(days=1):
        raise HTTPException(status_code=422, detail="La fecha de la venta no puede estar en el futuro.")
    if fecha < hoy - timedelta(days=VENTA_FUERA_ANTIGUEDAD_MAXIMA_DIAS):
        raise HTTPException(status_code=422, detail="Esa venta es de hace más de un año: no se puede registrar.")
    return datetime(fecha.year, fecha.month, fecha.day)


def _venta_fuera_salida(venta) -> dict:
    return {
        "id": str(venta.id),
        "producto_id": str(venta.producto_id),
        "cantidad": float(venta.cantidad),
        "precio_unitario": float(venta.precio_unitario) if venta.precio_unitario is not None else None,
        "fecha_venta": venta.fecha_venta,
        "fecha_registro": venta.fecha_registro,
        "anulada": venta.anulada_en is not None,
    }


def _retiro_salida(retiro, producto=None) -> dict:
    salida = {
        "id": str(retiro.id),
        "producto_id": str(retiro.producto_id),
        "cantidad": retiro.cantidad,
        "estado": retiro.estado,
        "fecha_solicitud": retiro.fecha_solicitud,
        "fecha_resolucion": retiro.fecha_resolucion,
        "resuelto_por_rol": retiro.resuelto_por_rol,
        "nota": retiro.nota,
        "fecha_recojo": retiro.fecha_recojo,
    }
    if producto is not None:
        salida.update({"producto_nombre": producto.nombre, "productor_nombre": producto.productor_nombre,
                       "unidad_medida": producto.unidad_medida, "stock": producto.stock})
    return salida


@app.get("/productos/retiros")
def listar_retiros(
        estado: str = Query("pendiente"),
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("admin")),
):
    """El admin: los retiros del almacén. Los pendientes, por su día de recojo (el que vence antes, primero) y después por
    antigüedad; los demás (entregado, cancelado, vencido o todos), los 100 últimos."""
    if estado not in ("pendiente", "entregado", "cancelado", "vencido", "todos"):
        raise HTTPException(status_code=422, detail="Estado no válido: pendiente, entregado, cancelado, vencido o todos")
    consulta = db.query(models.RetiroAlmacen, models.Producto).join(
        models.Producto, models.Producto.id == models.RetiroAlmacen.producto_id)
    if estado != "todos":
        consulta = consulta.filter(models.RetiroAlmacen.estado == estado)
    if estado == "pendiente":
        consulta = consulta.order_by(models.RetiroAlmacen.fecha_recojo.asc().nulls_last(),
                                     models.RetiroAlmacen.fecha_solicitud.asc())
    else:
        consulta = consulta.order_by(models.RetiroAlmacen.fecha_solicitud.desc()).limit(100)
    return [_retiro_salida(r, p) for r, p in consulta.all()]


@app.get("/productos/{producto_id}/fuera")
def fuera_de_un_producto(
        producto_id: uuid.UUID,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """El agricultor, «Por mi cuenta»: lo que le queda por vender de este producto, las ventas que anotó (también las
    anuladas), sus retiros del almacén y lo que mandó al almacén (cada envío, con lo que llegó), de lo más nuevo a lo más
    viejo."""
    productor_id = _productor_id_del_token(credenciales)
    producto = _producto_del_productor(db, producto_id, productor_id)
    ventas = db.query(models.VentaFuera).filter(models.VentaFuera.producto_id == producto.id).order_by(
        models.VentaFuera.fecha_venta.desc(), models.VentaFuera.fecha_registro.desc()).all()
    retiros = db.query(models.RetiroAlmacen).filter(models.RetiroAlmacen.producto_id == producto.id).order_by(
        models.RetiroAlmacen.fecha_solicitud.desc()).all()
    envios = db.query(models.EnvioAlmacen).filter(models.EnvioAlmacen.producto_id == producto.id).order_by(
        models.EnvioAlmacen.fecha_creacion.desc()).all()
    return {
        "resumen": resumenes_fuera(db, [producto])[str(producto.id)],
        "ventas": [_venta_fuera_salida(v) for v in ventas],
        "retiros": [_retiro_salida(r) for r in retiros],
        "envios": [_envio_salida(e) for e in envios],
    }


@app.get("/productos/{producto_id}/envio-en-camino")
def lo_que_viaja_de_un_producto(
        producto_id: uuid.UUID,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """Lo que el agricultor mandó al almacén y todavía no llegó, con lo que hace falta para coordinar su recojo: qué envío
    es, cuánto es y cómo se pasa a kg. Lo pide Transporte, con el token del propio agricultor. Sin caché, a diferencia del
    detalle público: de aquí salen el peso y el costo del recojo."""
    producto = _producto_del_productor(db, producto_id, _productor_id_del_token(credenciales))
    envio = _envio_en_camino(db, producto.id)
    if envio is None and producto.estado != "en_transito":
        raise HTTPException(status_code=409, detail="No tienes nada de esta cosecha en camino al almacén.")
    return _para_transporte(producto, envio)


def _para_transporte(producto, envio) -> dict:
    """Un envío al almacén como lo necesita Transporte para coordinar su recojo."""
    return {
        # Nulo solo en un producto en tránsito cargado directo en la base: su fila de envío la crea la llegada.
        "envio_almacen_id": str(envio.id) if envio else None,
        "cantidad": envio.cantidad if envio else producto.stock,
        "producto_id": str(producto.id),
        "nombre": producto.nombre,
        "productor_id": str(producto.productor_id),
        "productor_nombre": producto.productor_nombre,
        "unidad_medida": producto.unidad_medida or "kg",
        "equivalencia_kg": float(producto.equivalencia_kg) if producto.equivalencia_kg is not None else None,
        "unidades_alternativas": alternativas_a_la_venta(producto, [
            {"unidad": u.unidad, "factor_a_base": float(u.factor_a_base)} for u in producto.unidades_alternativas]),
    }


def _no_queda_por_vender(producto, resumen: dict) -> str:
    """El 422 de una venta por su cuenta que no alcanza: qué le queda y, si lo que falta está en ChakraShop, qué hacer
    primero. Una venta por su cuenta nunca toca lo que puso en ChakraShop (decisión del 2026-12-21)."""
    unidad = producto.unidad_medida
    disponible = resumen["disponible"]
    if disponible > 0:
        partes = [f"Solo te quedan {con_unidad(disponible, unidad)} por vender."]
    else:
        partes = ["No te queda nada por vender de esta cosecha."]
    if (producto.stock or 0) > 0 and producto.estado == "borrador":
        partes.append(f"Pusiste {con_unidad(producto.stock, unidad)} en «En ChakraShop, desde el almacén»: si vendiste de ahí, "
                      "baja primero esa cantidad.")
    envio = resumen["envio_en_camino"]
    if envio:
        partes.append(f"Mandaste {con_unidad(envio['cantidad'], unidad)} al almacén y todavía no llegan: si vendiste de ahí, "
                      "baja primero esa cantidad; si ya los recogieron, los puedes retirar cuando lleguen.")
    if (producto.stock or 0) > 0 and producto.estado == "disponible":
        partes.append("Si quieres vender por tu cuenta lo que está en el almacén, retíralo primero.")
    oferta = resumen["oferta_directa"]
    if oferta and oferta["stock"] > 0:
        partes.append(f"Tienes {con_unidad(oferta['stock'], unidad)} en «En ChakraShop, lo entrego yo»: si vendiste de ahí, "
                      "baja primero esa cantidad.")
    return " ".join(partes)


def _se_vendio_todo_por_su_cuenta(producto, resumen: dict) -> bool:
    """Un borrador sin nada en ChakraShop (ni al almacén ni en su oferta directa) y sin nada por vender: ya no hay qué
    publicar, así que se cierra (decisión del 2026-12-21)."""
    oferta = resumen["oferta_directa"]
    return (producto.estado == "borrador" and (producto.stock or 0) <= 0 and not (oferta and oferta["asignada"])
            and resumen["vendido"] > 0 and resumen["disponible"] <= 0)


@app.post("/productos/{producto_id}/ventas-fuera")
def registrar_venta_fuera(
        producto_id: uuid.UUID,
        datos: VentaFueraCrear,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """«Por mi cuenta»: el agricultor anota una venta hecha fuera de ChakraShop, de lo que le queda por vender. No toca el
    stock ni su oferta directa. Si con eso un borrador quedó vendido entero y sin nada en ChakraShop, se cierra: sale de
    los pendientes sin publicarse (estado, en la respuesta, lo dice).
    La fila del producto se bloquea: dos registros a la vez no pueden vender dos veces lo mismo."""
    productor_id = _productor_id_del_token(credenciales)
    fecha = _fecha_de_venta_valida(datos.fecha_venta)
    producto = _producto_del_productor(db, producto_id, productor_id, bloquear=True)
    resumen = resumenes_fuera(db, [producto])[str(producto.id)]
    if datos.cantidad > resumen["disponible"]:
        raise HTTPException(status_code=422, detail=_no_queda_por_vender(producto, resumen))
    venta = models.VentaFuera(producto_id=producto.id, productor_id=producto.productor_id, cantidad=datos.cantidad,
                              precio_unitario=datos.precio_unitario, fecha_venta=fecha)
    db.add(venta)
    db.flush()  # el resumen de abajo ya cuenta esta venta
    if _se_vendio_todo_por_su_cuenta(producto, resumenes_fuera(db, [producto])[str(producto.id)]):
        producto.estado = "cerrado"
    db.commit()
    db.refresh(venta)
    return {"venta": _venta_fuera_salida(venta), "resumen": resumenes_fuera(db, [producto])[str(producto.id)],
            "estado": producto.estado}


@app.post("/productos/ventas-fuera/{venta_id}/anular")
def anular_venta_fuera(
        venta_id: uuid.UUID,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """El agricultor anula una venta por su cuenta mal anotada (no se borra: queda anulada). Lo vendido vuelve a «Te queda
    por vender», y un borrador que se había cerrado se vuelve a abrir.
    Las filas se bloquean en el orden de siempre: el producto y después la venta (al anotar una, el producto también va
    primero)."""
    productor_id = _productor_id_del_token(credenciales)
    venta = db.query(models.VentaFuera).filter(models.VentaFuera.id == venta_id).first()
    if not venta:
        raise HTTPException(status_code=404, detail="Venta no encontrada")
    if str(venta.productor_id) != productor_id:
        raise HTTPException(status_code=403, detail="Esta venta no es tuya")
    producto = _producto_del_productor(db, venta.producto_id, productor_id, bloquear=True)
    venta = db.query(models.VentaFuera).filter(
        models.VentaFuera.id == venta_id).with_for_update().populate_existing().first()
    if venta.anulada_en is not None:
        raise HTTPException(status_code=409, detail="Esta venta ya estaba anulada")
    venta.anulada_en = datetime.utcnow()
    if producto.estado == "cerrado":
        producto.estado = "borrador"
    db.commit()
    return {"venta": _venta_fuera_salida(venta), "resumen": resumenes_fuera(db, [producto])[str(producto.id)],
            "estado": producto.estado}


@app.post("/productos/{producto_id}/retiros")
def pedir_retiro(
        producto_id: uuid.UUID,
        datos: RetiroCrear,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """El agricultor pide sacar del almacén parte de su producto para venderlo por su cuenta. Esa cantidad sale del stock
    en el acto (nadie más puede comprarla) y queda pendiente hasta que el admin se la entregue o termine el día de recojo
    que eligió (entonces vence y vuelve a la venta: retiros.vencer_retiros). Uno pendiente a la vez. A los admins les
    llega un aviso."""
    hoy = retiros.hoy_en_peru()
    fecha_recojo = datos.fecha_recojo or retiros.ultimo_dia_valido()
    if not hoy <= fecha_recojo <= retiros.ultimo_dia_valido():
        raise HTTPException(status_code=422, detail=f"Elige el día en que pasas a recogerlo: hoy o uno de los próximos "
                                                    f"{retiros.DIAS_PARA_RECOGER} días.")
    productor_id = _productor_id_del_token(credenciales)
    producto = _producto_del_productor(db, producto_id, productor_id, bloquear=True)
    ocupado = HTTPException(status_code=409, detail="Ya pediste un retiro de este producto: recógelo en el almacén o "
                                                    "cancélalo antes de pedir otro.")
    if producto.estado != "disponible":
        raise HTTPException(status_code=409, detail="Solo se puede retirar un producto que ya llegó al almacén.")
    if db.query(models.RetiroAlmacen).filter(models.RetiroAlmacen.producto_id == producto.id,
                                             models.RetiroAlmacen.estado == "pendiente").first():
        raise ocupado
    if datos.cantidad > (producto.stock or 0):
        if not producto.stock:
            detalle = "No queda nada a la venta en el almacén de este producto."
        else:
            detalle = (f"En el almacén hay {con_unidad(producto.stock, producto.unidad_medida)} a la venta: retira esa "
                       f"cantidad o menos.")
        raise HTTPException(status_code=422, detail=detalle)
    producto.stock -= datos.cantidad
    # El id se pone aquí (y no al insertar) porque el aviso lo lleva y va en la misma transacción.
    retiro = models.RetiroAlmacen(id=uuid.uuid4(), producto_id=producto.id, productor_id=producto.productor_id,
                                  cantidad=datos.cantidad, estado="pendiente", fecha_recojo=fecha_recojo,
                                  solicitado_por=usuario.get("sub"))
    db.add(retiro)
    retiros.avisar_a_los_admins(db, retiro, producto)
    try:
        db.commit()
    except IntegrityError:  # otro retiro pendiente entró justo antes (índice uq_retiro_pendiente_por_producto)
        db.rollback()
        raise ocupado
    db.refresh(retiro)
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
    return _retiro_salida(retiro, producto)


@app.post("/productos/retiros/{retiro_id}/cancelar")
def cancelar_retiro(
        retiro_id: uuid.UUID,
        datos: RetiroResolver | None = None,
        db: Session = Depends(get_db),
        usuario: dict = Depends(verificar_token),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """Cancela un retiro pendiente y la cantidad vuelve al stock. Lo puede cancelar el agricultor dueño (sin motivo) o el
    admin (con motivo, que ve el agricultor)."""
    rol = usuario.get("rol")
    if rol not in ("admin", "productor"):
        raise HTTPException(status_code=403, detail="No tienes permiso para cancelar retiros")
    nota = datos.nota if datos else None
    if rol == "admin" and not nota:
        raise HTTPException(status_code=422, detail="Escribe por qué se cancela el retiro: el agricultor lo verá.")
    retiro = db.query(models.RetiroAlmacen).filter(models.RetiroAlmacen.id == retiro_id).first()
    if not retiro:
        raise HTTPException(status_code=404, detail="Retiro no encontrado")
    if rol == "productor" and str(retiro.productor_id) != _productor_id_del_token(credenciales):
        raise HTTPException(status_code=403, detail="Este retiro no es tuyo")
    # Mismo orden de bloqueo que al pedirlo (el producto y después el retiro): dos operaciones cruzadas no se trancan.
    producto = db.query(models.Producto).filter(models.Producto.id == retiro.producto_id).with_for_update().first()
    retiro = db.query(models.RetiroAlmacen).filter(models.RetiroAlmacen.id == retiro_id).with_for_update() \
        .populate_existing().first()
    if retiro.estado != "pendiente":
        raise HTTPException(status_code=409, detail=f"Este retiro ya está {retiro.estado}.")
    producto.stock = (producto.stock or 0) + retiro.cantidad
    retiro.estado = "cancelado"
    retiro.fecha_resolucion = datetime.utcnow()
    retiro.resuelto_por_rol = rol
    retiro.resuelto_por = usuario.get("sub")
    retiro.nota = nota
    if rol == "admin":  # si lo canceló el propio agricultor, no hace falta avisarle
        retiros.avisar_al_agricultor(db, "retiro_cancelado", retiro, producto, motivo=nota)
    db.commit()
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
    return _retiro_salida(retiro, producto)


@app.post("/productos/retiros/{retiro_id}/entregar")
def entregar_retiro(
        retiro_id: uuid.UUID,
        datos: RetiroResolver | None = None,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("admin")),
):
    """El admin confirma que le entregó al agricultor lo que pidió retirar. El stock ya había bajado al pedirlo. Al
    agricultor le llega un aviso y el retiro se sella en la cadena de certificación: ahora mismo si Certificación
    responde; si no, lo reintenta el hilo de los retiros (retiros.sellar_entregados). Se sella DESPUÉS de guardar la
    entrega: un retiro que no se entregó nunca queda en la cadena."""
    retiro = db.query(models.RetiroAlmacen).filter(models.RetiroAlmacen.id == retiro_id).with_for_update().first()
    if not retiro:
        raise HTTPException(status_code=404, detail="Retiro no encontrado")
    if retiro.estado != "pendiente":
        raise HTTPException(status_code=409, detail=f"Este retiro ya está {retiro.estado}.")
    producto = db.query(models.Producto).filter(models.Producto.id == retiro.producto_id).first()
    retiro.estado = "entregado"
    retiro.fecha_resolucion = datetime.utcnow()
    retiro.resuelto_por_rol = "admin"
    retiro.resuelto_por = usuario.get("sub")
    retiro.nota = datos.nota if datos else None
    retiros.avisar_al_agricultor(db, "retiro_entregado", retiro, producto, nota=retiro.nota)
    db.commit()
    try:
        retiros.sellar(db, retiro.id)
    except Exception:  # noqa: BLE001 - la entrega ya quedó; el sello lo reintenta el hilo
        db.rollback()
        logging.getLogger(__name__).warning("No se pudo sellar el retiro %s al entregarlo", retiro.id, exc_info=True)
    db.refresh(retiro)
    return _retiro_salida(retiro, producto)


# ============ «EN CHAKRASHOP, LO ENTREGO YO»: OFERTA DIRECTA, Y ENVÍOS AL ALMACÉN (decisiones del 2026-12-21) ============
# Van antes de GET /productos/{producto_id}, que tomaría "venta-directa" o "envios-almacen" como un id.

@app.get("/productos/venta-directa")
def estado_de_la_venta_directa():
    """Si la venta directa del agricultor está abierta (el interruptor). Público: las pantallas lo usan para decidir qué
    mostrar; quien decide de verdad son el catálogo, el descuento de stock y Pedidos."""
    return {"activa": ofertas.venta_directa_activa()}


def _envio_en_camino(db: Session, producto_id):
    return db.query(models.EnvioAlmacen).filter(models.EnvioAlmacen.producto_id == producto_id,
                                                models.EnvioAlmacen.estado == "en_camino").first()


def _exigir_que_entregue(token: str, alternativa: str = "") -> None:
    """Solo ofrece «En ChakraShop, lo entrego yo» el agricultor que entrega y no está en pausa. Su perfil de entrega lo tiene
    Pedidos, que lo contesta con el token del propio agricultor, sin decir dónde está ni cuánto cobra. Se llama sin filas
    tomadas. `alternativa`: lo que puede hacer mientras tanto, para el final del mensaje."""
    try:
        with httpx.Client() as client:
            resp = client.get(f"{PEDIDOS_URL}/entregas/perfil/estado", headers={"Authorization": f"Bearer {token}"}, timeout=5)
    except httpx.RequestError:
        resp = None
    if resp is None or resp.status_code != 200:
        raise HTTPException(status_code=503, detail="No pudimos comprobar cómo entregas. Intenta de nuevo en un momento.")
    estado = resp.json()
    if not estado["entrega"]:
        raise HTTPException(status_code=409, detail="Para ofrecerlo en «En ChakraShop, lo entrego yo», primero completa cómo "
                                                    "entregas: tu punto de entrega y cuánto cobras por el envío." + alternativa)
    if estado["pausada"]:
        raise HTTPException(status_code=409, detail="Tus entregas están en pausa porque se te vencieron pedidos sin confirmar o "
                                                    "sin entregar. Un administrador tiene que reactivarlas." + alternativa)


def _producto_y_oferta_bloqueados(db: Session, producto_id, productor_id: str):
    producto = _producto_del_productor(db, producto_id, productor_id, bloquear=True)
    oferta = db.query(models.OfertaDirecta).filter(
        models.OfertaDirecta.producto_id == producto.id).with_for_update().first()
    return producto, oferta


@app.put("/productos/{producto_id}/oferta-directa")
def cambiar_oferta_directa(
        producto_id: uuid.UUID,
        datos: OfertaDirectaCambiar,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """«En ChakraShop, lo entrego yo»: cuánto ofrece el agricultor para entregarlo él mismo (0 = quitar la oferta). Lo que
    sube sale de «Te queda por vender»; lo que baja vuelve ahí. Lo ya vendido no se toca: si de 100 se vendieron 30 y pone
    20, quedan 20 a la venta y 50 vuelven a lo suyo. Se puede preparar en el borrador.
    Con el interruptor apagado no se puede subir («Por ahora no disponible»), y solo la sube quien entrega y no está en
    pausa; pero lo que ya ofrecía se baja o se quita siempre, sin preguntarle nada a nadie.
    El producto se bloquea primero (y después la oferta, como al descontar un pedido): una venta por su cuenta, un pedido
    directo o un «Mandar al almacén» a la vez no pueden usar dos veces lo mismo."""
    productor_id = _productor_id_del_token(credenciales)
    producto, oferta = _producto_y_oferta_bloqueados(db, producto_id, productor_id)
    diferencia = datos.cantidad - (oferta.stock if oferta else 0)
    if diferencia > 0:
        if not ofertas.venta_directa_activa():
            raise HTTPException(status_code=409, detail="«En ChakraShop, lo entrego yo» por ahora no está disponible. Lo que "
                                                        "ya pusiste ahí sí lo puedes bajar o quitar.")
        db.rollback()  # no se espera a Pedidos con las filas tomadas: después se vuelve a mirar todo
        _exigir_que_entregue(credenciales.credentials)
        producto, oferta = _producto_y_oferta_bloqueados(db, producto_id, productor_id)
        diferencia = datos.cantidad - (oferta.stock if oferta else 0)
    if diferencia > 0:
        queda = resumenes_fuera(db, [producto])[str(producto.id)]["disponible"]
        if diferencia > queda:
            raise HTTPException(status_code=422, detail=_no_alcanza(
                queda, producto.unidad_medida, "agregar en «En ChakraShop, lo entrego yo»"))
    if oferta is None and datos.cantidad > 0:
        oferta = models.OfertaDirecta(id=uuid.uuid4(), producto_id=producto.id, productor_id=producto.productor_id,
                                      stock=0, asignada=0)
        db.add(oferta)
    if oferta is not None and diferencia:
        oferta.asignada += diferencia
        oferta.stock = datos.cantidad
        oferta.fecha_actualizacion = datetime.utcnow()
    db.commit()
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
    if oferta is not None:
        ofertas.sellar_sin_romper(db, oferta.id)
    return {"resumen": resumenes_fuera(db, [producto])[str(producto.id)]}


@app.post("/productos/{producto_id}/envios-almacen")
def mandar_al_almacen(
        producto_id: uuid.UUID,
        datos: EnvioAlmacenCrear,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """«Mandar al almacén»: el agricultor manda al almacén parte de lo que le queda por vender (de lo que ofrece directo,
    no: primero lo baja de su oferta). Viaja hasta que el admin confirma cuánto llegó, y eso se suma al stock del
    almacén. Un envío en camino por producto a la vez."""
    productor_id = _productor_id_del_token(credenciales)
    producto = _producto_del_productor(db, producto_id, productor_id, bloquear=True)
    if producto.estado == "borrador":
        raise HTTPException(status_code=400, detail="Primero publica tu producto: en el borrador eliges cuánto mandas al almacén.")
    ya_viaja = HTTPException(status_code=409, detail="Ya tienes un envío en camino al almacén: cuando llegue, podrás mandar otro.")
    if producto.estado == "en_transito" or _envio_en_camino(db, producto.id) is not None:
        raise ya_viaja
    queda = resumenes_fuera(db, [producto])[str(producto.id)]["disponible"]
    if datos.cantidad > queda:
        raise HTTPException(status_code=422, detail=_no_alcanza(queda, producto.unidad_medida, "mandar al almacén"))
    envio = models.EnvioAlmacen(id=uuid.uuid4(), producto_id=producto.id, productor_id=producto.productor_id,
                                cantidad=datos.cantidad, al_publicar=False, estado="en_camino",
                                solicitado_por=usuario.get("sub"))
    db.add(envio)
    try:
        db.commit()
    except IntegrityError:  # el índice único: otro envío del mismo producto entró justo antes
        db.rollback()
        raise ya_viaja
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
    return {"envio": _envio_salida(envio, producto), "resumen": resumenes_fuera(db, [producto])[str(producto.id)]}


class EnvioAlmacenBajar(BaseModel):
    cantidad: int = Field(ge=0)  # lo que manda ahora, en la unidad del producto; 0: ya no manda nada


def _envio_que_se_puede_bajar(db: Session, envio_id, productor_id: str, cantidad: int):
    """(producto, envio) con sus filas tomadas. Uno anulado pasa si se pide 0: es la misma orden repetida."""
    producto, envio = envios_almacen.bloquear(db, envio_id)
    if envio is None:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    if str(envio.productor_id) != productor_id:
        raise HTTPException(status_code=403, detail="Este envío no es tuyo")
    if envio.estado == envios_almacen.RECIBIDO:
        raise HTTPException(status_code=409, detail="Este envío ya llegó al almacén: lo que quieras vender por tu cuenta, retíralo.")
    if envios_almacen.ya_lo_pesaron(envio):
        raise HTTPException(status_code=409, detail="El almacén ya recibió este envío y lo está registrando: ya no puedes cambiar "
                                                    "lo que mandas.")
    if envio.estado == envios_almacen.ANULADO and cantidad:
        raise HTTPException(status_code=409, detail="Ya no mandas nada en este envío. Actualiza la página.")
    if cantidad > envio.cantidad:
        raise HTTPException(status_code=422, detail=f"Solo puedes bajar lo que mandas (ahora, "
                                                    f"{con_unidad(envio.cantidad, producto.unidad_medida)}). Para mandar más, haz "
                                                    f"otro envío cuando este llegue.")
    return producto, envio


def _exigir_que_no_tenga_recojo(token: str, producto_id, envio_id) -> None:
    """Si el envío ya tiene cómo llegar, solo Transporte sabe si ya lo recogieron: se baja desde ahí. Lo contesta con el
    token del propio agricultor. Se llama sin filas tomadas."""
    no_responde = HTTPException(status_code=503, detail="No pudimos comprobar si ya recogen tu cosecha. Intenta de nuevo en un momento.")
    try:
        with httpx.Client() as client:
            resp = client.get(f"{TRANSPORTE_URL}/recojos/en-curso",
                              params={"producto_id": str(producto_id), "envio_almacen_id": str(envio_id)},
                              headers={"Authorization": f"Bearer {token}"}, timeout=5)
    except httpx.RequestError:
        raise no_responde
    if resp.status_code != 200:
        raise no_responde
    if resp.json()["en_curso"]:
        raise HTTPException(status_code=409, detail="Esta cosecha ya tiene cómo llegar al almacén: actualiza la página y baja la "
                                                    "cantidad desde ahí.")


@app.post("/productos/envios-almacen/{envio_id}/bajar")
def bajar_un_envio_sin_recojo(
        envio_id: uuid.UUID,
        datos: EnvioAlmacenBajar,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """«Bajar lo que mando al almacén» de un envío que todavía no tiene cómo llegar (ver envios_almacen.py): el agricultor
    manda menos, o nada, y lo que baja vuelve a «Te queda por vender». Si ya tiene recojo, la orden es de Transporte
    (POST /recojos/{id}/bajar)."""
    productor_id = _productor_id_del_token(credenciales)
    producto, envio = _envio_que_se_puede_bajar(db, envio_id, productor_id, datos.cantidad)
    if datos.cantidad < envio.cantidad:
        producto_id = producto.id
        db.rollback()  # no se espera a Transporte con las filas tomadas: después se vuelve a mirar todo
        _exigir_que_no_tenga_recojo(credenciales.credentials, producto_id, envio_id)
        producto, envio = _envio_que_se_puede_bajar(db, envio_id, productor_id, datos.cantidad)
    if datos.cantidad < envio.cantidad:
        envios_almacen.bajar(db, producto, envio, datos.cantidad)
        registrar_evento(db, envios_almacen.BAJADO, _para_transporte(producto, envio))
        db.commit()
        cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
    return {"envio": _envio_salida(envio, producto), "resumen": resumenes_fuera(db, [producto])[str(producto.id)]}


@app.get("/productos/envios-almacen")
def listar_envios_almacen(
        estado: Literal["en_camino", "recibido"] = Query("en_camino"),
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("admin")),
):
    """El admin: los envíos que vienen al almacén (los que llegaron antes, de a 200, con estado=recibido), cada uno con lo
    que muestra su tarjeta: el producto y cuántas reservas esperan."""
    consulta = (db.query(models.EnvioAlmacen, models.Producto)
                .join(models.Producto, models.Producto.id == models.EnvioAlmacen.producto_id)
                .filter(models.EnvioAlmacen.estado == estado))
    if estado == "en_camino":
        consulta = consulta.order_by(models.EnvioAlmacen.fecha_creacion)
    else:
        consulta = consulta.order_by(models.EnvioAlmacen.fecha_llegada.desc()).limit(200)
    filas = consulta.all()
    esperan = dict(db.query(models.Reserva.producto_id, func.count(models.Reserva.id))
                   .filter(models.Reserva.producto_id.in_({producto.id for _, producto in filas}),
                           models.Reserva.avisada_en.is_(None))
                   .group_by(models.Reserva.producto_id).all()) if filas else {}
    return [{**_envio_salida(envio, producto), "categoria": producto.categoria, "precio": producto.precio,
             "registro_produccion_id": producto.registro_produccion_id, "reservas": esperan.get(producto.id, 0)}
            for envio, producto in filas]


@app.patch("/productos/envios-almacen/{envio_id}/confirmar-llegada")
def confirmar_llegada_de_un_envio(
        envio_id: uuid.UUID,
        datos: LlegadaAlmacen,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("admin")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """El admin confirma cuánto llegó de un envío al almacén (el primero o un «Mandar al almacén»): se suma al stock y
    queda sellado en la cadena. Mismas reglas que la primera llegada (ver _recibir_envio)."""
    producto, envio = _recibir_envio(db, envio_id, datos, usuario, credenciales.credentials)
    return {"envio": _envio_salida(envio, producto),
            "producto": {"id": str(producto.id), "estado": producto.estado, "stock": producto.stock}}


@app.post("/productos/busquedas/registrar")
def registrar_busqueda(datos: BusquedaRegistrar, db: Session = Depends(get_db)):
    # Público, sin auth: cualquiera que busque cuenta, con o sin sesión. Ignora términos muy
    # cortos (ruido de una letra suelta) — el resto de la limpieza de ruido (debounce, no registrar
    # cada tecla) vive del lado del frontend, acá solo se guarda lo que ya llegó.
    termino = datos.termino.strip().lower()
    if len(termino) < 2:
        return {"registrado": False}
    db.add(models.BusquedaLog(termino=termino))
    db.commit()
    return {"registrado": True}

@app.get("/productos/busquedas/populares")
def busquedas_populares(db: Session = Depends(get_db)):
    desde = datetime.utcnow() - timedelta(days=7)
    resultados = (
        db.query(models.BusquedaLog.termino, func.count(models.BusquedaLog.id).label("total"))
        .filter(models.BusquedaLog.fecha >= desde)
        .group_by(models.BusquedaLog.termino)
        .order_by(func.count(models.BusquedaLog.id).desc())
        .limit(8)
        .all()
    )
    return [{"termino": termino, "total": total} for termino, total in resultados]

def _puede_ver_el_borrador(producto, usuario, credenciales) -> bool:
    """Un borrador (todavía sin publicar: sin precio confirmado, sin imagen, sin revisión del productor) o uno cerrado
    (nunca se publicó) lo ven solo su productor y el admin. Antes GET /productos/{id} lo devolvía a cualquiera que
    conociera el id."""
    if usuario is None:
        return False
    if usuario.get("rol") == "admin":
        return True
    if usuario.get("rol") != "productor" or credenciales is None:
        return False
    resp = productor_del_token(credenciales.credentials)
    return resp.status_code == 200 and str(producto.productor_id) == str(resp.json().get("id"))


@app.get("/productos/{producto_id}")
def obtener_producto(
        producto_id: uuid.UUID,
        db: Session = Depends(get_db),
        usuario: dict | None = Depends(usuario_opcional),
        credenciales: HTTPAuthorizationCredentials | None = Depends(security_opcional),
):
    producto_id = str(producto_id)
    clave = cache.clave_detalle(producto_id)
    cacheado = cache.obtener(clave)
    # Un borrador nunca se sirve desde la caché (ni se guarda en ella): esa respuesta la comparten todos los
    # visitantes. Una entrada sin "estado" es de antes de que el detalle lo trajera: se ignora por si era un borrador.
    if cacheado is not None and cacheado.get("estado") not in (None, *models.SIN_PUBLICAR):
        return cacheado

    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    sin_publicar = producto.estado in models.SIN_PUBLICAR
    if sin_publicar and not _puede_ver_el_borrador(producto, usuario, credenciales):
        # 404 y no 403: a quien no es el dueño no se le confirma ni que existe
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    imagenes = db.query(models.ProductoImagen).filter(
        models.ProductoImagen.producto_id == producto_id
    ).order_by(models.ProductoImagen.orden).all()

    stats = db.query(
        func.avg(models.Resena.calificacion),
        func.count(models.Resena.id)
    ).filter(models.Resena.producto_id == producto_id).first()

    promedio, total_resenas = stats
    promedio = round(float(promedio), 1) if promedio else None

    unidades_alt = db.query(models.UnidadAlternativa).filter(
        models.UnidadAlternativa.producto_id == producto_id
    ).order_by(models.UnidadAlternativa.unidad).all()

    resultado = {
        "id": producto.id,
        "productor_id": producto.productor_id,
        "productor_nombre": producto.productor_nombre,
        "nombre": producto.nombre,
        "descripcion": producto.descripcion,
        "categoria": producto.categoria,
        "precio": producto.precio,
        "stock": producto.stock,
        "unidad_medida": producto.unidad_medida,
        "equivalencia_kg": producto.equivalencia_kg,
        "imagen_url": producto.imagen_url,
        "fecha_publicacion": producto.fecha_publicacion,
        "estado": producto.estado,
        # La siembra de la que nació (None en los creados a mano): con ella el detalle le pide a Productores el origen
        # público (GET /productores/produccion/{id}/origen: la chacra, su área y si tiene contorno, sin coordenadas).
        "registro_produccion_id": producto.registro_produccion_id,
        "imagenes": [{"id": img.id, "url": img.url, "orden": img.orden} for img in imagenes],
        "calificacion_promedio": promedio,
        "total_resenas": total_resenas,
        "unidades_alternativas": alternativas_a_la_venta(producto, [
            {"id": u.id, "unidad": u.unidad, "precio": u.precio, "factor_a_base": u.factor_a_base}
            for u in unidades_alt
        ]),
        "unidades_permitidas": unidades_permitidas_de(producto),
    }
    ofertas_visibles, en_camino = _ofertas_y_envios_visibles(db, [producto.id])
    resultado["oferta_directa"] = ofertas_visibles.get(producto_id) if not sin_publicar else None
    resultado["en_camino"] = en_camino.get(producto_id)
    if not sin_publicar:
        cache.guardar(clave, resultado)
    return resultado

# Descuenta el stock de TODAS las líneas de un pedido en una sola transacción: o se descuentan todas o no
# se descuenta ninguna. Antes Pedidos llamaba a PATCH /productos/{id}/stock una vez por línea y no miraba la
# respuesta: si una fallaba (stock que otro se llevó justo antes, cantidad fraccionaria rechazada por el
# tipo entero) el pedido se creaba igual y se vendía stock que no existía. Además es aquí donde se decide
# de verdad qué se puede comprar: solo los productos "disponible" (ya en el almacén), no los borradores ni
# los que siguen en tránsito. Las filas se bloquean en orden de id, así dos pedidos simultáneos no se
# traban entre sí, y las líneas repetidas de un mismo producto se suman antes de comparar con el stock.
def _ofertas_bloqueadas(db: Session, producto_ids) -> dict:
    """{producto_id: oferta} de esos productos, bloqueadas en orden de producto (después de los productos: el mismo orden
    que al cambiar una oferta)."""
    if not producto_ids:
        return {}
    filas = db.query(models.OfertaDirecta).filter(models.OfertaDirecta.producto_id.in_(producto_ids)).order_by(
        models.OfertaDirecta.producto_id).with_for_update().all()
    return {o.producto_id: o for o in filas}


def _descontar_de_ofertas_directas(db: Session, ids, por_id: dict, pedido_por_producto: dict) -> None:
    """Un pedido directo (origen "directo") descuenta de la oferta de cada agricultor, no del almacén. Con la venta
    directa cerrada no se descuenta nada, aunque el pedido llegue por la API (Pedidos también lo rechaza antes). Todo o
    nada: si una línea no alcanza, no se descuenta ninguna."""
    if not ofertas.venta_directa_activa():
        raise HTTPException(status_code=409, detail="La venta directa del agricultor todavía no está abierta.")
    ofertas_por_producto = _ofertas_bloqueadas(db, list(por_id))
    for producto_id in ids:
        producto = por_id.get(producto_id)
        if producto is None:
            raise HTTPException(status_code=404, detail=f"Producto {producto_id} no existe")
        if producto.estado not in ofertas.ESTADOS_PUBLICADOS:
            raise HTTPException(status_code=409, detail=f"{producto.nombre} no está a la venta")
        oferta = ofertas_por_producto.get(producto_id)
        if oferta is None or oferta.stock < math.ceil(pedido_por_producto[producto_id]):
            raise HTTPException(status_code=409, detail=f"Stock insuficiente para {producto.nombre}")
    for producto_id in ids:
        ofertas_por_producto[producto_id].stock -= math.ceil(pedido_por_producto[producto_id])


@app.post("/productos/interno/descontar-stock-lote")
def descontar_stock_lote(datos: DescontarLote, x_servicio_secreto: str = Header(None), db: Session = Depends(get_db)):
    # Lo llaman dos servicios, cada uno con su propia clave: Pedidos al crear un pedido y Pagos al reintentar
    # el pago de uno rechazado (cuyo stock ya se había devuelto). Cada comparación falla cerrado por separado.
    if not (
        secreto_de_servicio_valido(x_servicio_secreto, PEDIDOS_A_PRODUCTOS_SECRETO)
        or secreto_de_servicio_valido(x_servicio_secreto, PAGOS_A_PRODUCTOS_SECRETO)
    ):
        raise HTTPException(status_code=403, detail="No autorizado")

    pedido_por_producto = {}
    for linea in datos.lineas:
        pedido_por_producto[linea.producto_id] = pedido_por_producto.get(linea.producto_id, 0) + linea.cantidad

    ids = sorted(pedido_por_producto, key=str)
    productos = db.query(models.Producto).filter(
        models.Producto.id.in_(ids)
    ).order_by(models.Producto.id).with_for_update().all()
    por_id = {p.id: p for p in productos}

    if datos.origen == "directo":
        _descontar_de_ofertas_directas(db, ids, por_id, pedido_por_producto)
        db.commit()
        cache.invalidar(cache.CLAVE_CATALOGO, *[cache.clave_detalle(str(pid)) for pid in ids])
        return {"descontados": len(ids)}

    for producto_id in ids:
        producto = por_id.get(producto_id)
        if producto is None:
            raise HTTPException(status_code=404, detail=f"Producto {producto_id} no existe")
        if producto.estado != "disponible":
            raise HTTPException(status_code=409, detail=f"{producto.nombre} aún no está disponible para comprar")
        if producto.stock < math.ceil(pedido_por_producto[producto_id]):
            raise HTTPException(status_code=409, detail=f"Stock insuficiente para {producto.nombre}")

    for producto_id in ids:
        por_id[producto_id].stock -= math.ceil(pedido_por_producto[producto_id])
    db.commit()
    cache.invalidar(cache.CLAVE_CATALOGO, *[cache.clave_detalle(str(pid)) for pid in ids])
    return {"descontados": len(ids)}


# La compensación del descuento de arriba (saga del pedido): Pedidos devuelve lo que descontó si al final no pudo guardar
# el pedido. Mismas claves y mismo redondeo hacia arriba que al descontar, así vuelve exactamente lo que salió. Un
# producto que ya no existe se informa y no frena a los demás.
@app.post("/productos/interno/reponer-stock-lote")
def reponer_stock_lote(datos: DescontarLote, x_servicio_secreto: str = Header(None), db: Session = Depends(get_db)):
    if not (
        secreto_de_servicio_valido(x_servicio_secreto, PEDIDOS_A_PRODUCTOS_SECRETO)
        or secreto_de_servicio_valido(x_servicio_secreto, PAGOS_A_PRODUCTOS_SECRETO)
    ):
        raise HTTPException(status_code=403, detail="No autorizado")

    por_producto = {}
    for linea in datos.lineas:
        por_producto[linea.producto_id] = por_producto.get(linea.producto_id, 0) + linea.cantidad
    ids = sorted(por_producto, key=str)
    productos = db.query(models.Producto).filter(
        models.Producto.id.in_(ids)
    ).order_by(models.Producto.id).with_for_update().all()
    por_id = {p.id: p for p in productos}
    if datos.origen == "directo":
        # Vuelve a la oferta de la que salió (no a «Te queda por vender»), aunque la venta directa esté cerrada: una
        # devolución nunca se frena.
        destino = _ofertas_bloqueadas(db, list(por_id))
    else:
        destino = por_id
    for producto_id, fila in destino.items():
        fila.stock += math.ceil(por_producto[producto_id])
    db.commit()
    cache.invalidar(cache.CLAVE_CATALOGO, *[cache.clave_detalle(str(pid)) for pid in destino])
    return {"repuestos": len(destino), "no_encontrados": [str(pid) for pid in ids if pid not in destino]}

@app.patch("/productos/{producto_id}/stock")
def descontar_stock(producto_id: str, datos: DescontarStock, x_servicio_secreto: str = Header(None), db: Session = Depends(get_db)):
    if not secreto_de_servicio_valido(x_servicio_secreto, PEDIDOS_A_PRODUCTOS_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    if producto.stock < datos.cantidad:
        raise HTTPException(status_code=409, detail="Stock insuficiente")
    producto.stock -= datos.cantidad
    db.commit()
    db.refresh(producto)
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id))
    return producto

# Lo que se le dice a quien quiere editar o publicar un borrador que ya se cerró (por ejemplo, desde una pantalla abierta
# de antes).
CERRADO_POR_VENDIDO = ("Ya vendiste toda esta cosecha por tu cuenta, así que se cerró sin publicarse. Si te equivocaste, "
                       "anula la venta en «Mis productos» y vuelve a tus borradores.")


@app.patch("/productos/{producto_id}")
def actualizar_producto(
        producto_id: str,
        datos: ProductoActualizar,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """Edita categoria/precio/descripcion de un producto propio — de a uno o juntos, lo que venga en
    el body (None = no tocar ese campo). Solo mientras está en "borrador": editar un producto ya
    publicado es una conversación aparte (¿republicar? ¿efecto inmediato en el catálogo?), no se
    resuelve acá.

    stock (2026-12-17): cuánto de la cosecha manda al almacén (2026-12-21: puede ser 0); el resto lo tiene él. La fila se
    bloquea (después de preguntarle a Productores) para que una venta por su cuenta o un cambio de su oferta directa a la
    vez no dejen usar dos veces lo mismo."""
    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor")

    productor = resp.json()
    if str(producto.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="No puedes modificar un producto que no te pertenece")

    producto = db.query(models.Producto).filter(
        models.Producto.id == producto_id).with_for_update().populate_existing().first()

    if producto.estado == "cerrado":
        raise HTTPException(status_code=409, detail=CERRADO_POR_VENDIDO)
    if producto.estado != "borrador":
        raise HTTPException(status_code=400, detail="Solo se puede editar un producto mientras está en borrador")

    if datos.precio is not None:
        if datos.precio <= 0:
            raise HTTPException(status_code=422, detail="El precio debe ser mayor a 0")
        producto.precio = datos.precio
    if datos.categoria is not None:
        producto.categoria = datos.categoria
    if datos.descripcion is not None:
        producto.descripcion = datos.descripcion or None
    if datos.stock is not None:
        producto.stock = _stock_valido_del_borrador(db, producto, datos.stock)

    db.commit()
    db.refresh(producto)
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id))
    return producto

@app.get("/productos/{producto_id}/unidades")
def listar_unidades_alternativas(
        producto_id: uuid.UUID,
        db: Session = Depends(get_db),
        usuario: dict | None = Depends(usuario_opcional),
        credenciales: HTTPAuthorizationCredentials | None = Depends(security_opcional),
):
    # Público: el comprador necesita verlas en el catálogo/detalle (aunque en la
    # práctica el frontend las trae embebidas en GET /productos y GET /productos/{id} — este
    # endpoint queda para consultarlas sueltas si hace falta). Mismo criterio que listar_resenas:
    # sin 404 si el producto no existe, simplemente no hay filas que devolver. Las de un borrador solo las
    # ve su productor (o el admin): para el resto, como si no hubiera ninguna.
    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if (producto is not None and producto.estado in models.SIN_PUBLICAR
            and not _puede_ver_el_borrador(producto, usuario, credenciales)):
        return []
    return db.query(models.UnidadAlternativa).filter(
        models.UnidadAlternativa.producto_id == producto_id
    ).order_by(models.UnidadAlternativa.unidad).all()

@app.post("/productos/{producto_id}/unidades")
def crear_unidad_alternativa(
        producto_id: str,
        datos: UnidadAlternativaCrear,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """Unidad adicional en la que se puede comprar este producto, con su propio precio — no
    reemplaza precio/unidad_medida del producto (la unidad "base"), la complementa. Sin gate de
    estado a propósito, a diferencia de PATCH /productos/{id}: el productor puede ajustar sus
    unidades alternativas en cualquier momento, publicado o no."""
    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor")

    productor = resp.json()
    if str(producto.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="No puedes modificar un producto que no te pertenece")

    if datos.unidad not in UNIDADES_VALIDAS:
        raise HTTPException(status_code=422, detail=f"Unidad no válida. Debe ser una de: {', '.join(UNIDADES_VALIDAS)}")
    permitidas = unidades_permitidas_de(producto)
    if permitidas is not None and datos.unidad not in permitidas:
        raise HTTPException(status_code=422, detail=f"{producto.nombre} se vende por {', '.join(permitidas)}: no por {datos.unidad}.")
    if datos.unidad == producto.unidad_medida:
        raise HTTPException(status_code=400, detail="Esa unidad ya es la unidad base del producto, no tiene sentido agregarla como alternativa")
    if datos.precio <= 0:
        raise HTTPException(status_code=422, detail="El precio debe ser mayor a 0")
    if datos.factor_a_base <= 0:
        raise HTTPException(status_code=422, detail="El factor de conversión debe ser mayor a 0")

    ya_existe = db.query(models.UnidadAlternativa).filter(
        models.UnidadAlternativa.producto_id == producto_id,
        models.UnidadAlternativa.unidad == datos.unidad,
    ).first()
    if ya_existe:
        raise HTTPException(status_code=400, detail="Ya existe una unidad alternativa con esa unidad para este producto")

    nueva = models.UnidadAlternativa(
        producto_id=producto_id,
        unidad=datos.unidad,
        precio=datos.precio,
        factor_a_base=datos.factor_a_base,
    )
    db.add(nueva)
    try:
        db.commit()
    except IntegrityError:
        # Carrera entre el SELECT de arriba y este insert — el UniqueConstraint del modelo es
        # quien de verdad evita el duplicado, acá solo se traduce a un 400 legible en vez de 500.
        db.rollback()
        raise HTTPException(status_code=400, detail="Ya existe una unidad alternativa con esa unidad para este producto")
    db.refresh(nueva)
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id))
    return nueva

@app.patch("/productos/unidades/{unidad_id}")
def actualizar_unidad_alternativa(
        unidad_id: str,
        datos: UnidadAlternativaActualizar,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    unidad_alt = db.query(models.UnidadAlternativa).filter(models.UnidadAlternativa.id == unidad_id).first()
    if not unidad_alt:
        raise HTTPException(status_code=404, detail="Unidad alternativa no encontrada")

    producto = db.query(models.Producto).filter(models.Producto.id == unidad_alt.producto_id).first()

    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor")

    productor = resp.json()
    if str(producto.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="No puedes modificar una unidad alternativa de un producto que no te pertenece")

    if datos.precio is not None:
        if datos.precio <= 0:
            raise HTTPException(status_code=422, detail="El precio debe ser mayor a 0")
        unidad_alt.precio = datos.precio
    if datos.factor_a_base is not None:
        if datos.factor_a_base <= 0:
            raise HTTPException(status_code=422, detail="El factor de conversión debe ser mayor a 0")
        unidad_alt.factor_a_base = datos.factor_a_base

    db.commit()
    db.refresh(unidad_alt)
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
    return unidad_alt

@app.delete("/productos/unidades/{unidad_id}")
def eliminar_unidad_alternativa(
        unidad_id: str,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    unidad_alt = db.query(models.UnidadAlternativa).filter(models.UnidadAlternativa.id == unidad_id).first()
    if not unidad_alt:
        raise HTTPException(status_code=404, detail="Unidad alternativa no encontrada")

    producto = db.query(models.Producto).filter(models.Producto.id == unidad_alt.producto_id).first()

    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor")

    productor = resp.json()
    if str(producto.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="No puedes eliminar una unidad alternativa de un producto que no te pertenece")

    producto_id_afectado = str(producto.id)
    db.delete(unidad_alt)
    db.commit()
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id_afectado))
    return {"mensaje": "Unidad alternativa eliminada"}

@app.patch("/productos/{producto_id}/publicar")
def publicar_producto(
        producto_id: str,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """Saca el borrador a la venta. Lo que puso para el almacén (su stock) viaja como su primer envío: queda
    "en_transito" (visible y reservable) hasta que un Admin confirme la llegada. Con 0 para el almacén (2026-12-21: todo
    lo tiene él) pasa directo a "disponible", si tiene algo en su oferta directa y la venta directa está abierta.
    La fila se bloquea (después de preguntarles a Productores y a Pedidos: nunca se espera a otro servicio con la fila
    tomada): un cambio de la oferta a la vez no se mezcla con la publicación."""
    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor")

    productor = resp.json()
    if str(producto.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="No puedes publicar un producto que no te pertenece")

    # Lo que puso para entregarlo él sale a la venta ahora. Pudo dejar de entregar, o quedar en pausa, después de prepararlo.
    ofrece = db.query(models.OfertaDirecta.id).filter(models.OfertaDirecta.producto_id == producto.id,
                                                      models.OfertaDirecta.stock > 0).first()
    db.rollback()
    if ofrece and ofertas.venta_directa_activa():
        _exigir_que_entregue(credenciales.credentials,
                             " Si quieres publicarlo ya, quita lo que pusiste en «En ChakraShop, lo entrego yo».")

    producto = db.query(models.Producto).filter(
        models.Producto.id == producto_id).with_for_update().populate_existing().first()

    if producto.estado == "cerrado":
        raise HTTPException(status_code=409, detail=CERRADO_POR_VENDIDO)
    if producto.estado != "borrador":
        raise HTTPException(status_code=400, detail="Este producto ya está publicado")

    # Se valida en orden y se corta en el primer faltante — un solo detail específico por
    # respuesta, no una lista acumulada (mismo estilo que el resto de las validaciones del
    # proyecto, ej. crear_registro_produccion en Productores).
    if producto.precio is None or producto.precio <= 0:
        raise HTTPException(status_code=400, detail="Agrega un precio mayor a 0 antes de publicar.")
    if not producto.categoria or not producto.categoria.strip():
        raise HTTPException(status_code=400, detail="Elige una categoría antes de publicar.")
    if normalizar_categoria(producto.categoria) is None:
        raise HTTPException(status_code=400, detail="Elige una categoría válida antes de publicar.")
    tiene_imagen = db.query(models.ProductoImagen).filter(
        models.ProductoImagen.producto_id == producto_id
    ).first() is not None
    if not tiene_imagen:
        raise HTTPException(status_code=400, detail="Agrega al menos una imagen antes de publicar.")

    oferta = db.query(models.OfertaDirecta).filter(
        models.OfertaDirecta.producto_id == producto.id).with_for_update().first()
    if (producto.stock or 0) <= 0:
        unidad = producto.unidad_medida or "kg"
        if not ofertas.venta_directa_activa():
            raise HTTPException(status_code=400,
                                detail=f"Para publicar, manda al menos 1 {unidad} al almacén: «En ChakraShop, lo entrego yo» "
                                       f"por ahora no está disponible.")
        if oferta is None or oferta.stock <= 0:
            raise HTTPException(status_code=400,
                                detail="Para publicar, pon una parte en ChakraShop: desde el almacén o entregándola tú. Si vas "
                                       "a vender todo por tu cuenta, no hace falta publicar.")
        producto.estado = "disponible"
    else:
        # No pasa directo a "disponible": lo del almacén todavía tiene que viajar hasta allá. Queda "en_transito" —
        # visible en el catálogo y reservable — hasta que un Admin confirme la llegada de este primer envío.
        producto.estado = "en_transito"
        db.add(models.EnvioAlmacen(id=uuid.uuid4(), producto_id=producto.id, productor_id=producto.productor_id,
                                   cantidad=producto.stock, al_publicar=True, estado="en_camino",
                                   solicitado_por=usuario.get("sub")))
    producto.fecha_publicacion = datetime.utcnow()  # recién ahora sale a la venta (fecha_creacion no cambia)
    producto.cantidad_publicada = producto.stock  # lo que mandó al almacén; lo demás de la cosecha lo tiene él
    db.commit()
    db.refresh(producto)
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(producto_id))
    if oferta is not None:
        ofertas.sellar_sin_romper(db, oferta.id)
        db.refresh(producto)
    return producto

def _texto_de_llegada(producto, declarada: int, recibida: int, observaciones: str | None) -> str:
    """El texto que queda en la cadena por la PRIMERA llegada (el envío de cuando se publicó): lo que se declaró, lo que
    llegó y, si hay diferencia u observaciones, también eso. La fecha la pone el bloque."""
    unidad = producto.unidad_medida
    llegaron = f"Llegaron al almacén {con_unidad(recibida, unidad)} de {producto.nombre}"
    if recibida == declarada:
        texto = f"{llegaron}: la cantidad completa declarada por el productor."
    else:
        texto = f"{llegaron}: {con_unidad(declarada - recibida, unidad)} menos de las {declarada} declaradas por el productor."
    if producto.cantidad_cosechada and producto.cantidad_cosechada > declarada:
        texto += (f" De su cosecha de {con_unidad(producto.cantidad_cosechada, unidad)}, el productor mandó {declarada} al "
                  f"almacén: el resto lo tiene él.")
    if observaciones:
        texto += f" Observaciones: {observaciones}"
    return texto


def _texto_de_otra_llegada(producto, envio, recibida: int, observaciones: str | None) -> str:
    """El texto de la llegada de un «Mandar al almacén»: lo que mandó y cuándo, lo que llegó y la merma si la hubo."""
    unidad = producto.unidad_medida
    dia = (envio.fecha_creacion + HORAS_PERU).date()
    llegaron = f"Llegaron al almacén {con_unidad(recibida, unidad)} de {producto.nombre}"
    if recibida == envio.cantidad:
        texto = f"{llegaron} que el productor mandó el {dia:%d/%m/%Y}: la cantidad completa."
    else:
        texto = (f"{llegaron} de los {envio.cantidad} que el productor mandó el {dia:%d/%m/%Y}. "
                 f"Merma: {con_unidad(envio.cantidad - recibida, unidad)}.")
    if observaciones:
        texto += f" Observaciones: {observaciones}"
    return texto


def _registrar_llegada_en_la_cadena(producto_id, texto: str, referencia: str | None = None) -> None:
    """Deja el evento llegada_almacen en Certificación ANTES de cambiar el producto: si no se puede registrar, nada
    cambia (el envío sigue en camino) y el Admin reintenta. Así ningún envío suma stock sin su registro de llegada.
    Un intento anterior pudo sellarla sin que la respuesta llegara hasta aquí. La cadena no se corrige: vale lo que ya dice,
    y si el admin confirma otra cosa se le muestra (409).
    - La primera llegada (sin referencia): la ruta de siempre, idempotente por producto.
    - Las de cada «Mandar al almacén»: su propio bloque, idempotente por envío (la referencia es su id)."""
    error = HTTPException(
        status_code=503,
        detail="No se pudo registrar la llegada en la cadena de certificación. El envío sigue en tránsito: intenta de nuevo en un momento.",
    )
    if referencia is None:
        url, cuerpo = f"{CERTIFICACION_URL}/certificacion/{producto_id}/llegada-almacen", {"datos": texto}
    else:
        url = f"{CERTIFICACION_URL}/certificacion/{producto_id}/eventos-productos"
        cuerpo = {"evento": "llegada_almacen", "referencia": referencia, "datos": texto}
    try:
        resp = httpx.post(url, json=cuerpo, headers={"X-Servicio-Secreto": PRODUCTOS_A_CERTIFICACION_SECRETO}, timeout=5)
    except httpx.RequestError:
        raise error
    if resp.status_code != 200:
        raise error
    sellado = resp.json().get("datos") or texto
    if sellado != texto:
        raise HTTPException(status_code=409, detail=f"Esta llegada ya quedó escrita en la cadena: «{sellado}» Confírmala con esa "
                                                    f"misma cantidad y esas observaciones.")


def _lo_que_manda_ahora(token: str, envio_id) -> int | None:
    """Cuánto manda ahora el agricultor en ese envío según Transporte, que pudo recibir hace un instante la orden de bajarlo.
    Desde que contesta ya no acepta otra, para que no cambie mientras se sella la llegada. None: el envío no tiene recojo, y
    bajarlo es cosa de Productos. Lo contesta con el token del propio admin. Se llama sin filas tomadas."""
    no_responde = HTTPException(status_code=503, detail="No pudimos comprobar si el agricultor bajó lo que manda. El envío sigue "
                                                        "en tránsito: intenta de nuevo en un momento.")
    try:
        with httpx.Client() as client:
            resp = client.post(f"{TRANSPORTE_URL}/recojos/envio/{envio_id}/pesar",
                               headers={"Authorization": f"Bearer {token}"}, timeout=5)
    except httpx.RequestError:
        raise no_responde
    if resp.status_code != 200:
        raise no_responde
    return resp.json()["cantidad"]


def _envio_por_recibir(db: Session, envio_id, datos: LlegadaAlmacen) -> tuple:
    """(producto, envio) con sus filas tomadas, si esa llegada se puede confirmar."""
    producto, envio = envios_almacen.bloquear(db, envio_id)
    if envio is None:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    if envio.estado == envios_almacen.ANULADO:
        raise HTTPException(status_code=400, detail="El agricultor ya no manda este envío. Actualiza la lista.")
    if envio.estado != envios_almacen.EN_CAMINO:
        raise HTTPException(status_code=400, detail="Este envío ya llegó al almacén")
    declarada = con_unidad(envio.cantidad, producto.unidad_medida)
    if datos.cantidad_declarada != envio.cantidad:
        raise HTTPException(status_code=409, detail=f"El agricultor cambió lo que manda: ahora son {declarada}, no "
                                                    f"{datos.cantidad_declarada}. Revisa cuánto llegó y confírmalo de nuevo.")
    if datos.cantidad_recibida > envio.cantidad:
        detalle = (f"No puede llegar más de lo declarado por el productor ({declarada}): esa es la cantidad que certificó la "
                   f"cosecha." if envio.al_publicar else f"No puede llegar más de lo que mandó el productor ({declarada}).")
        raise HTTPException(status_code=422, detail=detalle)
    return producto, envio


def _recibir_envio(db: Session, envio_id, datos: LlegadaAlmacen, usuario: dict, token: str) -> tuple:
    """La llegada de un envío al almacén. Devuelve (producto, envio).

    - La merma se sella contra lo que de verdad mandó: si el agricultor lo bajó después de que el admin abriera su pantalla,
      aunque su aviso todavía no haya llegado aquí, la llegada se rechaza y el admin la confirma con la cantidad de ahora.
    - No puede recibirse más de lo mandado. En el primer envío eso es lo declarado, lo que certificó la cosecha aprobada.
    - Si llegó menos, la diferencia (merma) queda escrita en su bloque y no vuelve a «Te queda por vender».
    - El primer envío pone el stock en lo recibido (mientras viajaba, el stock era lo declarado) y el producto pasa a
      "disponible"; los demás SUMAN lo recibido al stock del almacén.
    - Avisa la llegada (Transporte cierra su recojo, si lo hubo) y a cada reserva que espera."""
    _envio_por_recibir(db, envio_id, datos)
    db.rollback()  # no se espera a Transporte con las filas tomadas: después se vuelve a mirar todo
    manda = _lo_que_manda_ahora(token, envio_id)
    if manda is not None and manda < datos.cantidad_declarada:
        envios_almacen.seguir_a_transporte(db, envio_id, manda)
    producto, envio = _envio_por_recibir(db, envio_id, datos)
    recibida = datos.cantidad_recibida
    # Anotado antes de sellarla: desde aquí el agricultor ya no la puede bajar, aunque Certificación no alcance a contestar.
    envio.cantidad_recibida, envio.observaciones = recibida, datos.observaciones
    db.commit()
    producto, envio = _envio_por_recibir(db, envio_id, datos)

    if envio.al_publicar:
        _registrar_llegada_en_la_cadena(producto.id, _texto_de_llegada(producto, envio.cantidad, recibida, datos.observaciones))
        producto.stock = recibida
    else:
        _registrar_llegada_en_la_cadena(producto.id, _texto_de_otra_llegada(producto, envio, recibida, datos.observaciones),
                                        referencia=str(envio.id))
        producto.stock = (producto.stock or 0) + recibida
    producto.estado = "disponible"
    ahora = datetime.utcnow()
    envio.estado = "recibido"
    envio.cantidad_recibida = recibida
    envio.observaciones = datos.observaciones
    envio.fecha_llegada = ahora
    envio.recibido_por = usuario.get("sub")
    # Los avisos van en la MISMA transacción que la llegada (comun/bandeja_salida.py): salen aunque RabbitMQ esté caído.
    # llegada_almacen: la cosecha ya está pesada; Transporte cierra su recojo en la chacra (si lo hubo) y recién ahí se
    # le liquida al repartidor. `cantidad` es la declarada con que se selló: si allá el recojo llevara menos, vale esta.
    registrar_evento(db, "llegada_almacen", {**_para_transporte(producto, envio), "cantidad_recibida": recibida})
    # Un producto_disponible por cada reserva que espera: Notificaciones le avisa a cada comprador.
    reservas = db.query(models.Reserva).filter(models.Reserva.producto_id == producto.id,
                                               models.Reserva.avisada_en.is_(None)).all()
    for reserva in reservas:
        registrar_evento(db, "producto_disponible", {
            "usuario_id": str(reserva.comprador_id),
            "producto_id": str(producto.id),
            "nombre_producto": producto.nombre,
        })
        reserva.avisada_en = ahora
    db.commit()
    db.refresh(producto)
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
    return producto, envio


@app.patch("/productos/{producto_id}/confirmar-llegada-almacen")
def confirmar_llegada_almacen(
        producto_id: uuid.UUID,
        datos: LlegadaAlmacen,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("admin")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """El Admin confirma que llegó al almacén el envío en camino de un producto y cuánto llegó, por el producto (la pantalla
    lo hace por el envío). Las reglas, en _recibir_envio: de dos confirmaciones simultáneas, la segunda ya no lo encuentra en
    camino (400). Un producto en tránsito sin su fila de envío (los que se cargan directo en la base) la recibe aquí, con lo
    declarado; con la fila del producto tomada, para que dos pedidos a la vez no creen dos."""
    producto = db.query(models.Producto).filter(
        models.Producto.id == str(producto_id)
    ).with_for_update().first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")
    envio = _envio_en_camino(db, producto.id)
    if envio is None:
        if producto.estado != "en_transito":
            raise HTTPException(status_code=400, detail="Este producto no está en tránsito hacia el almacén")
        envio = models.EnvioAlmacen(id=uuid.uuid4(), producto_id=producto.id, productor_id=producto.productor_id,
                                    cantidad=producto.stock, al_publicar=True, estado="en_camino",
                                    fecha_creacion=producto.fecha_publicacion or datetime.utcnow())
        db.add(envio)
    envio_id = envio.id
    db.commit()
    producto, _ = _recibir_envio(db, envio_id, datos, usuario, credenciales.credentials)
    return producto


def _lo_que_viaja(db: Session, producto) -> int | None:
    """Lo que viene en camino al almacén y se puede reservar (decisión del 2026-12-21: solo cuando el almacén está en 0):
    el primer envío de un producto en tránsito (su stock, lo declarado), o el envío en camino de uno ya a la venta cuyo
    almacén se quedó sin nada. None: no hay nada que reservar."""
    if producto.estado == "en_transito":
        return producto.stock
    if producto.estado == "disponible" and (producto.stock or 0) <= 0:
        envio = _envio_en_camino(db, producto.id)
        return envio.cantidad if envio else None
    return None


def _cantidad_de_la_reserva(producto, datos: ReservaCrear | None, viaja: int):
    """H7: la cantidad y la unidad que pidió el comprador, validadas: la unidad tiene que ser una en que se vende el
    producto (la base o una alternativa a la venta) y la cantidad no puede pasar de lo que viene en camino (viaja)."""
    if datos is None or datos.cantidad is None:
        return None, None
    unidad = datos.unidad or producto.unidad_medida
    if unidad == producto.unidad_medida:
        factor = 1.0
    else:
        alternativas = alternativas_a_la_venta(producto, [
            {"unidad": u.unidad, "factor_a_base": u.factor_a_base} for u in producto.unidades_alternativas])
        alternativa = next((a for a in alternativas if a["unidad"] == unidad), None)
        if not alternativa:
            raise HTTPException(status_code=422, detail=f"{producto.nombre} no se vende por {unidad}.")
        factor = float(alternativa["factor_a_base"])
    if viaja is not None and datos.cantidad * factor > float(viaja):
        raise HTTPException(status_code=422,
                            detail=f"Solo vienen {con_unidad(viaja, producto.unidad_medida)}: reserva una cantidad menor.")
    return datos.cantidad, unidad


@app.post("/productos/{producto_id}/reservar")
def reservar_producto(
        producto_id: str,
        datos: ReservaCrear | None = None,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("comprador")),
):
    """Reserva de interés (sin monto, sin pago) sobre lo que viene en camino al almacén: el primer envío de un
    producto "en_transito" o, con el almacén en 0, el envío en camino de uno ya a la venta (ver _lo_que_viaja). Lo que
    está en el almacén se compra directo. Puede decir cuánto le interesa (H7): no aparta stock, solo le avisa al
    agricultor y al Admin cuánto se pide. Quien ya fue avisado de una llegada y vuelve a reservar (otro envío en camino)
    reusa su reserva y espera de nuevo."""
    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    viaja = _lo_que_viaja(db, producto)
    if viaja is None:
        raise HTTPException(
            status_code=400,
            detail="Este producto no está en tránsito — si ya está disponible, cómpralo directamente",
        )

    comprador_id = usuario.get("sub")
    ya_reservado = db.query(models.Reserva).filter(
        models.Reserva.producto_id == producto_id,
        models.Reserva.comprador_id == comprador_id,
    ).first()
    if ya_reservado and ya_reservado.avisada_en is None:
        raise HTTPException(status_code=400, detail="Ya reservaste este producto")

    cantidad, unidad = _cantidad_de_la_reserva(producto, datos, viaja)
    if ya_reservado:
        ya_reservado.cantidad, ya_reservado.unidad = cantidad, unidad
        ya_reservado.fecha_creacion = datetime.utcnow()
        ya_reservado.avisada_en = None
        db.commit()
        db.refresh(ya_reservado)
        return ya_reservado
    nueva_reserva = models.Reserva(producto_id=producto_id, comprador_id=comprador_id, cantidad=cantidad, unidad=unidad)
    db.add(nueva_reserva)
    try:
        db.commit()
    except IntegrityError:
        # Carrera entre el SELECT de arriba y este insert (ej. doble clic) — el
        # UniqueConstraint("producto_id", "comprador_id") del modelo es quien de verdad evita el
        # duplicado, acá solo se traduce a un 400 legible en vez de un 500.
        db.rollback()
        raise HTTPException(status_code=400, detail="Ya reservaste este producto")
    db.refresh(nueva_reserva)
    return nueva_reserva

@app.delete("/productos/{producto_id}/reservar")
def cancelar_reserva(
        producto_id: uuid.UUID,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("comprador")),
):
    """"Ya no me avises": el comprador quita SU reserva (nunca la de otro) mientras espera."""
    borradas = db.query(models.Reserva).filter(models.Reserva.producto_id == producto_id,
                                               models.Reserva.comprador_id == usuario.get("sub"),
                                               models.Reserva.avisada_en.is_(None)).delete()
    db.commit()
    if not borradas:
        raise HTTPException(status_code=404, detail="No tenías una reserva de este producto")
    return {"mensaje": "Listo: ya no te avisaremos de este producto"}


@app.get("/productos/{producto_id}/reservas")
def listar_reservas(
        producto_id: str,
        db: Session = Depends(get_db),
        usuario: dict = Depends(verificar_token),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """Quién reservó este producto — la va a consumir el servicio de Notificaciones en la
    sub-entrega siguiente para avisarles cuando el Admin confirme la llegada al almacén (ver el
    TODO en confirmar_llegada_almacen), todavía no conectado acá. Acceso: admin, o el productor
    dueño del producto."""
    producto = db.query(models.Producto).filter(models.Producto.id == producto_id).first()
    if not producto:
        raise HTTPException(status_code=404, detail="Producto no encontrado")

    if usuario.get("rol") != "admin":
        resp = productor_del_token(credenciales.credentials)

        if resp.status_code != 200 or str(producto.productor_id) != str(resp.json().get("id")):
            raise HTTPException(status_code=403, detail="No tienes permiso para ver las reservas de este producto")

    # Las que esperan lo que viene en camino; las ya avisadas de una llegada anterior no (2026-12-21: varios envíos).
    return db.query(models.Reserva).filter(
        models.Reserva.producto_id == producto_id, models.Reserva.avisada_en.is_(None)
    ).order_by(models.Reserva.fecha_creacion.asc()).all()

def _producto_que_ya_existia(db: Session, valores: dict) -> JSONResponse:
    """El 409 de una cosecha que ya tiene su producto: Productores reintenta porque no le llegó la respuesta anterior.
    Lleva el id (si es del mismo agricultor) para que Productores termine lo que faltó: el bloque de la cosecha en la
    cadena. Como aquella vez no quedó confirmada en Productores, el agricultor pudo corregir algo antes de reintentar: un
    borrador que todavía no tocó queda con los datos de ahora; uno que ya empezó a completar, no."""
    producto = db.query(models.Producto).filter(
        models.Producto.registro_produccion_id == valores["registro_produccion_id"]).with_for_update().first()
    respuesta = {"detail": "Ya existe un producto para esta cosecha."}
    if producto is not None and str(producto.productor_id) == valores["productor_id"]:
        respuesta["id"] = str(producto.id)
        sin_tocar = (producto.estado == "borrador" and producto.precio is None
                     and producto.stock == producto.cantidad_cosechada and not producto.unidades_alternativas
                     and not db.query(models.VentaFuera.id).filter(models.VentaFuera.producto_id == producto.id).first()
                     and not db.query(models.OfertaDirecta.id).filter(models.OfertaDirecta.producto_id == producto.id).first())
        if sin_tocar:
            for campo, valor in valores.items():
                setattr(producto, campo, valor)
    db.commit()
    return JSONResponse(status_code=409, content=respuesta)


@app.post("/productos/interno/crear-desde-cosecha")
def crear_producto_desde_cosecha(
        datos: ProductoCrearDesdeCosecha,
        db: Session = Depends(get_db),
        x_servicio_secreto: str = Header(None),
):
    """Llamado por Productores cuando el agricultor completa su cosecha (completar_cosecha). Nace en "borrador", sin
    precio y con la categoría que corresponde al alimento (si se conoce): el productor completa precio + imágenes y publica
    a mano (PATCH /productos/{id}/publicar) antes de que sea visible en el catálogo.

    productor_nombre viaja en el body en vez de resolverse acá: quien llama (Productores) ya
    tiene ese dato en su propia base, así que no hace falta una llamada cruzada solo para
    obtenerlo (mismo criterio que productor_id, que tampoco se resuelve desde un token).

    Idempotente por construcción: UniqueConstraint("registro_produccion_id") en el modelo
    (models.py) es quien de verdad evita duplicados si Productores reintenta esta llamada tras
    un fallo de red — acá solo se traduce esa violación en un 409 legible (con el id del producto
    que ya existía: ver _producto_que_ya_existia), no se re-implementa la unicidad a mano con un
    SELECT previo (que además sería vulnerable a una carrera entre el chequeo y el insert)."""
    if not secreto_de_servicio_valido(x_servicio_secreto, PRODUCTORES_A_PRODUCTOS_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    if datos.unidad_medida != "kg" and not datos.equivalencia_kg:
        raise HTTPException(
            status_code=422,
            detail="Cuando la unidad de medida no es 'kg', debes indicar la equivalencia a kg (ej. 1 litro = X kg)",
        )

    cosechada = datos.cantidad_cosechada if datos.cantidad_cosechada is not None else datos.stock
    if cosechada < datos.stock:
        raise HTTPException(status_code=422, detail="Lo cosechado no puede ser menos que lo que se pone a la venta.")

    valores = {
        "productor_id": datos.productor_id,
        "productor_nombre": datos.productor_nombre,
        "nombre": datos.nombre,
        "categoria": normalizar_categoria(datos.categoria),
        "stock": datos.stock,
        "cantidad_cosechada": cosechada,
        "unidad_medida": datos.unidad_medida,
        "unidades_permitidas": ",".join(datos.unidades_permitidas) if datos.unidades_permitidas else None,
        "registro_produccion_id": datos.registro_produccion_id,
        "equivalencia_kg": datos.equivalencia_kg,
    }
    nuevo = models.Producto(**valores, precio=None, estado="borrador")
    db.add(nuevo)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _producto_que_ya_existia(db, valores)
    db.refresh(nuevo)
    # Sin invalidar CLAVE_CATALOGO: un producto en "borrador" no aparece en GET /productos de
    # todos modos (filtrado por estado == "publicado"), así que esta alta no le cambia el
    # resultado a nadie — invalidar un caché válido sin necesidad sería puro desperdicio.
    return nuevo

@app.patch("/productos/imagenes/{imagen_id}/orden")
def actualizar_orden_imagen(
        imagen_id: str,
        datos: OrdenImagen,
        db: Session = Depends(get_db),
        usuario: dict = Depends(requiere_rol("productor")),
        credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    imagen = db.query(models.ProductoImagen).filter(models.ProductoImagen.id == imagen_id).first()
    if not imagen:
        raise HTTPException(status_code=404, detail="Imagen no encontrada")

    producto = db.query(models.Producto).filter(models.Producto.id == imagen.producto_id).first()

    resp = productor_del_token(credenciales.credentials)

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Debes tener un perfil de productor")

    productor = resp.json()
    if str(producto.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="No puedes modificar imágenes de un producto que no te pertenece")

    imagen.orden = datos.orden
    db.commit()
    db.refresh(imagen)
    # imagen_principal en el catálogo depende del orden de las imágenes.
    cache.invalidar(cache.CLAVE_CATALOGO, cache.clave_detalle(str(producto.id)))
    return imagen