from comun.logging import configurar_logging

configurar_logging()  # lo primero: lo que se registre al importar lo demás ya sale con hora, nivel y nombre del logger

import hashlib
import math
import os
import sys
import uuid
import logging
import httpx
from datetime import date, datetime, timedelta

from prometheus_fastapi_instrumentator import Instrumentator
from fastapi import FastAPI, Depends, HTTPException, Header, UploadFile, File, Form, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from comun.auth import verificar_token, requiere_rol, security
from fastapi.security import HTTPAuthorizationCredentials
from comun.auth import secreto_de_servicio_valido
import pybreaker
from validaciones import (
    Cantidad, CodigoChacra, Comunidad, Contacto, Cultivo, Equivalencia, Fecha, Latitud, LatitudTexto,
    Longitud, LongitudTexto, Monto, NombreChacra, NombreProductor, Parcelas, Ubicacion,
    UnidadMedida, CICLO_MAXIMO_DIAS, COSECHA_FUTURA_TOLERANCIA_DIAS, COSECHA_PASADA_MAXIMA_DIAS, FECHA_SIEMBRA_MINIMA,
    HORAS_PERU, SIEMBRA_FUTURA_MAXIMA_DIAS,
)
from comun.imagenes import leer_imagen_validada, LIMITE_CUERPO_BYTES, MENSAJE_MUY_GRANDE
from comun.unidades import con_unidad
from minio_client import subir_foto_cosecha, asegurar_bucket_publico
from comun.migraciones import agregar_columnas_faltantes
from migraciones import pasar_entero_a_decimal, permitir_solo_cosecha
import contornos
from contornos import ContornoInvalido, validar_contorno
import sugerencia_cosecha
import plantillas_produccion as plantillas
import recomendacion_siembra

from comun.database import Base, engine, SessionLocal, get_db
import models

Base.metadata.create_all(bind=engine)
# create_all() no agrega columnas a una tabla que ya existe (p. ej. la evidencia GPS/foto de registros_produccion).
agregar_columnas_faltantes(engine, Base)
# Los días de la mano de obra nacieron enteros (9f69abb) y ahora aceptan medio día (validación del 2026-10-14).
pasar_entero_a_decimal(engine, "gastos_produccion", "dias", "NUMERIC(6, 2)")
# «Ya coseché» (2026-12-21): un registro puede no tener siembra. Va después de agregar la columna solo_cosecha.
permitir_solo_cosecha(engine)

logger = logging.getLogger("productores.main")

app = FastAPI()

Instrumentator().instrument(app).expose(app)

# Los POST que traen una foto.
RUTAS_CON_FOTO = ("/foto-cosecha", "/ya-coseche")


@app.middleware("http")
async def limitar_el_tamano_de_las_subidas(request, call_next):
    """Rechaza por su Content-Length una foto demasiado grande ANTES de leer el cuerpo (mismo criterio que
    productos/main.py). Va antes del middleware de CORS (queda por dentro) para que el 413 lleve las cabeceras CORS."""
    if request.method == "POST" and request.url.path.endswith(RUTAS_CON_FOTO):
        longitud = request.headers.get("content-length", "")
        if longitud.isdigit() and int(longitud) > LIMITE_CUERPO_BYTES:
            return JSONResponse(status_code=413, content={"detail": MENSAJE_MUY_GRANDE})
    return await call_next(request)


@app.on_event("startup")
def preparar_almacen_de_fotos():
    """Crea el bucket de fotos de cosechas (y su lectura pública) si no existe. Best-effort: MinIO puede tardar en
    estar listo, y subir_foto_cosecha lo vuelve a intentar en la primera subida."""
    try:
        asegurar_bucket_publico()
    except Exception:
        logger.warning("No se pudo preparar el bucket de fotos de cosechas al arrancar", exc_info=True)


@app.exception_handler(RequestValidationError)
async def _errores_de_validacion(request, exc):
    """Igual que el manejador por defecto de FastAPI, pero sin el valor recibido ("input"): si el
    cliente manda NaN o Infinity, ese valor no se puede serializar a JSON y la respuesta 422 salía
    como un error 500."""
    detalle = [{clave: valor for clave, valor in error.items() if clave != "input"} for error in exc.errors()]
    return JSONResponse(status_code=422, content={"detail": jsonable_encoder(detalle)})

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

class ProductorCrear(BaseModel):
    # Los tipos de validaciones.py exigen lo mismo que el formulario (largos, coordenadas numéricas)
    # sin depender de que la petición venga del frontend.
    nombre: NombreProductor
    comunidad: Comunidad | None = None
    contacto: Contacto | None = None
    ubicacion: Ubicacion | None = None
    latitud: LatitudTexto | None = None
    longitud: LongitudTexto | None = None

class ProductorPublico(BaseModel):
    """Lo que ve cualquier visitante de un productor (rutas públicas GET /productores y
    /productores/{id}, que consume el detalle de producto para mostrar "cultivado por" y la zona de
    origen). No incluye el contacto (teléfono) ni el usuario_id, y las coordenadas van redondeadas:
    el dueño lo ve todo en /productores/me y el admin en /productores/admin/todos."""
    id: uuid.UUID
    nombre: str
    comunidad: str | None = None
    ubicacion: str | None = None
    fecha_registro: datetime | None = None
    latitud: str | None = None
    longitud: str | None = None


DECIMALES_COORDENADA_PUBLICA = 2  # 0,01° ≈ 1,1 km: sirve para mostrar la zona de origen, no la finca


def _aproximar_coordenada(valor):
    if valor is None:
        return None
    try:
        numero = float(valor)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(numero):
        return None
    return f"{numero:.{DECIMALES_COORDENADA_PUBLICA}f}"


def _a_publico(productor) -> ProductorPublico:
    return ProductorPublico(
        id=productor.id,
        nombre=productor.nombre,
        comunidad=productor.comunidad,
        ubicacion=productor.ubicacion,
        fecha_registro=productor.fecha_registro,
        latitud=_aproximar_coordenada(productor.latitud),
        longitud=_aproximar_coordenada(productor.longitud),
    )

# ============ Chacras ============

class ChacraCrear(BaseModel):
    codigo: CodigoChacra
    nombre: NombreChacra | None = None
    ubicacion_latitud: Latitud
    ubicacion_longitud: Longitud

class ChacraSalida(BaseModel):
    # Los demás endpoints devuelven el objeto ORM crudo; acá se usa un schema de salida
    # explícito (y como response_model) para dejar clara la forma pública de la entidad.
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    productor_id: uuid.UUID
    codigo: str
    nombre: str | None = None
    ubicacion_latitud: float
    ubicacion_longitud: float
    fecha_registro: datetime
    # Contorno dibujado sobre el mapa satelital (GeoJSON Polygon, [lng, lat]) y su área calculada en el servidor;
    # nulos mientras el productor no lo dibuje.
    contorno: dict | None = None
    area_m2: float | None = None
    contorno_actualizado_en: datetime | None = None


class ContornoDatos(BaseModel):
    """El polígono que dibujó el agricultor. Cualquier área que mande el cliente se ignora: la calcula el servidor."""
    contorno: dict


class ContornoSalida(BaseModel):
    """El contorno EXACTO de una chacra (GET /chacras/{id}/contorno): solo para su dueño o un admin."""
    chacra_id: uuid.UUID
    productor_id: uuid.UUID
    codigo: str
    nombre: str | None = None
    contorno: dict | None = None
    area_m2: float | None = None
    contorno_actualizado_en: datetime | None = None
    # La versión vigente y su huella (la que queda sellada en la cadena con cada siembra y cada cosecha).
    version: int | None = None
    hash_sha256: str | None = None


class ContornoVersionSalida(BaseModel):
    """Una versión del contorno de una chacra (GET /chacras/{id}/contorno/versiones): con el polígono, para poder
    recalcular su huella. Solo para el dueño o un admin."""
    version: int
    hash_sha256: str
    creado_en: datetime | None = None
    vigente: bool
    contorno: dict


class GeocercaMomento(BaseModel):
    """La geocerca de una siembra o de una cosecha, sin coordenadas. Todo nulo en un registro de antes."""
    metodo: str | None = None              # poligono | radio
    resultado: str | None = None           # dentro | cerca | fuera | precision_baja | sin_gps | radio
    distancia_borde_m: float | None = None
    precision_m: float | None = None
    distancia_km: float | None = None      # al punto registrado de la chacra, como siempre
    distancia_entrega_km: float | None = None  # «Ya coseché»: a su punto de entrega (nunca dónde es)
    contorno_sha256: str | None = None


class GeocercaRegistro(BaseModel):
    """Lo que ve el admin al recibir una cosecha en el almacén (GET /productores/produccion/{id}/geocerca): dónde estaba
    el agricultor respecto de su chacra al sembrar y al cosechar. Nunca coordenadas ni el polígono."""
    registro_id: uuid.UUID
    estado: str
    # «Ya coseché»: sin siembra, y la foto puede ser de donde guarda la cosecha (estar lejos no es una advertencia).
    solo_cosecha: bool = False
    chacra_codigo: str | None = None
    chacra_nombre: str | None = None
    radio_km: float
    tolerancia_borde_m: float
    precision_maxima_m: float
    siembra: GeocercaMomento
    cosecha: GeocercaMomento


class OrigenPublico(BaseModel):
    """Lo que cualquiera puede saber del origen de un producto (GET /productores/produccion/{id}/origen, sin sesión): de
    su chacra, el código, el nombre, el área si el productor dibujó el contorno y si lo dibujó; y el día de la cosecha,
    para que el comprador sepa cuánto lleva guardado. NUNCA el polígono ni coordenadas: lo público no expone la finca
    exacta (mismo criterio que ProductorPublico, que redondea su punto). Tampoco "con sesión": cualquiera puede
    registrarse como comprador. Si acá se agrega un campo, que no permita ubicar la chacra.
    Si se siguió desde la siembra o es «solo cosecha» no va aquí: lo dice el bloque de la cadena de certificación."""
    chacra_codigo: str
    chacra_nombre: str | None = None
    area_m2: float | None = None
    tiene_contorno: bool
    fecha_cosecha: date | None = None
    # Para decirlo con sus palabras: unos huevos se recogen y un queso se elabora. None en un registro de antes.
    tipo_produccion: str | None = None

# ============ Gestión Económica (Módulo 1) ============

class _ConUbicacionGps(BaseModel):
    """Dónde está el agricultor al enviar el formulario (GPS del navegador). Opcional: si el navegador no la da (sin
    permiso, sin señal) se registra igual, con advertencia en la cadena. Si llega, tienen que llegar las dos."""
    latitud: Latitud | None = None
    longitud: Longitud | None = None
    # La precisión que dio el GPS del teléfono, en metros (coords.accuracy). Opcional: un cliente de antes no la manda.
    # Con más de 100 m la geocerca por contorno queda como "precision_baja"; nunca impide registrar.
    precision_m: float | None = Field(default=None, ge=0, le=1_000_000)

    @model_validator(mode="after")
    def _las_dos_o_ninguna(self):
        if (self.latitud is None) != (self.longitud is None):
            raise ValueError("La ubicación necesita latitud y longitud")
        if self.latitud is None:
            self.precision_m = None   # sin ubicación no hay precisión que guardar
        return self


class GastoDatos(BaseModel):
    """Un gasto de una etapa: o el monto, o cantidad × precio ("4 jornales × S/ 50")."""
    etapa: str = Field(min_length=2, max_length=40)
    rubro: str = Field(min_length=2, max_length=40)
    descripcion: str | None = Field(default=None, max_length=120)
    cantidad: float | None = Field(default=None, gt=0, le=1_000_000)
    unidad: str | None = Field(default=None, max_length=20)
    precio_unitario: float | None = Field(default=None, ge=0, le=1_000_000)
    monto: float | None = Field(default=None, ge=0, le=9_999_999.99)
    fecha: datetime | None = None
    # Mano de obra en peones y días (validación con usuarios del 2026-10-14, A04): los jornales salen de ahí. Los peones
    # son enteros; los días aceptan decimales (medio día = 0.5).
    peones: int | None = Field(default=None, ge=1, le=500)
    dias: float | None = Field(default=None, gt=0, le=366)


class RegistroProduccionCrear(_ConUbicacionGps):
    # Toda siembra se asocia a una chacra del productor (obligatorio). Se valida en el
    # endpoint que la chacra pertenezca a la cuenta autenticada, no solo que exista.
    chacra_id: uuid.UUID
    cultivo: Cultivo
    numero_parcelas: Parcelas
    ubicacion_cosecha: Ubicacion | None = None
    # Solo costos "de entrada" — la mano de obra se completa recién al cosechar
    # (ver comentario en models.RegistroProduccion).
    costo_semillas: Monto = 0
    costo_insumos: Monto = 0
    unidad_medida: UnidadMedida = "kg"
    equivalencia_kg: Equivalencia | None = None
    fecha_siembra: Fecha
    fecha_cosecha_estimada: Fecha
    # Cómo se obtiene (clave de plantillas_produccion); si no llega, se reconoce por el nombre del cultivo.
    plantilla: str | None = Field(default=None, max_length=40)
    # Lo que se gastó en las etapas de inicio (preparar el terreno, sembrar...). Lo demás se anota después.
    gastos: list[GastoDatos] = Field(default_factory=list, max_length=60)

class RegistroProduccionEditar(BaseModel):
    """Lo que el productor puede corregir de una siembra todavía planificada. La chacra y dónde estaba al registrarla
    (siembra_latitud/longitud) no: son la evidencia en origen que después queda sellada en la cadena."""
    cultivo: Cultivo
    numero_parcelas: Parcelas
    costo_semillas: Monto = 0
    costo_insumos: Monto = 0
    unidad_medida: UnidadMedida = "kg"
    equivalencia_kg: Equivalencia | None = None
    fecha_siembra: Fecha
    fecha_cosecha_estimada: Fecha

class SugerirCosechaDatos(BaseModel):
    chacra_id: uuid.UUID
    cultivo: Cultivo
    fecha_siembra: Fecha


class CompletarCosechaDatos(_ConUbicacionGps):
    cantidad_cosechada: Cantidad
    fecha_cosecha_real: Fecha
    # Solo en los registros de antes (sin plantilla). Con plantilla, lo de la cosecha llega en `gastos`.
    costo_mano_obra: Monto | None = None
    gastos: list[GastoDatos] = Field(default_factory=list, max_length=60)
    # Ya no se pide el "costo de envío final": se confundía con el envío que paga el comprador (observación de la
    # presentación del 2026-10-01). Si un cliente viejo lo sigue mandando, se ignora.


class YaCosecheDatos(_ConUbicacionGps):
    """«Ya coseché»: lo que cosechó un agricultor que no registró su siembra en ChakraShop. No lleva ningún dato de la
    siembra: no se pide ni se inventa."""
    # Lo crea el teléfono, uno por formulario: si la respuesta se pierde y el agricultor vuelve a enviar, es la misma
    # cosecha y no otra.
    id: uuid.UUID
    chacra_id: uuid.UUID
    cultivo: Cultivo
    plantilla: str | None = Field(default=None, max_length=40)
    cantidad_cosechada: Cantidad
    unidad_medida: UnidadMedida = "kg"
    equivalencia_kg: Equivalencia | None = None
    fecha_cosecha: date
    # Opcionales, de cualquier etapa. Se anotan aquí o ya no: la cosecha nace cerrada.
    gastos: list[GastoDatos] = Field(default_factory=list, max_length=60)

PRODUCTOS_URL = os.getenv("PRODUCTOS_URL", "http://localhost:8002")
# "¿Qué me conviene sembrar?": lo que se vende en la plataforma.
PEDIDOS_URL = os.getenv("PEDIDOS_URL", "http://localhost:8003")
# Sin fallback hardcodeado a propósito (ver mismo comentario en usuarios/main.py). Usada SOLO
# por los DELETE de limpieza QA de este servicio (eliminar_productor, eliminar_registro_
# produccion) — ningún otro servicio llama a estos endpoints.
QA_LIMPIEZA_SECRETO = os.getenv("QA_LIMPIEZA_SECRETO") or sys.exit("Falta la variable de entorno QA_LIMPIEZA_SECRETO: el servicio no arranca sin ella.")
# Sin fallback hardcodeado a propósito (mismo criterio). La envía completar_cosecha al crear el
# producto en el catálogo — Productos valida este mismo valor en crear_producto_desde_cosecha.
PRODUCTORES_A_PRODUCTOS_SECRETO = os.getenv("PRODUCTORES_A_PRODUCTOS_SECRETO") or sys.exit("Falta la variable de entorno PRODUCTORES_A_PRODUCTOS_SECRETO: el servicio no arranca sin ella.")
CERTIFICACION_URL = os.getenv("CERTIFICACION_URL", "http://localhost:8008")
# Sin fallback hardcodeado a propósito (mismo criterio). La envía completar_cosecha a Certificación
# para dejar registrada la cosecha (con su evidencia en origen) del producto recién creado.
PRODUCTORES_A_CERTIFICACION_SECRETO = os.getenv("PRODUCTORES_A_CERTIFICACION_SECRETO") or sys.exit("Falta la variable de entorno PRODUCTORES_A_CERTIFICACION_SECRETO: el servicio no arranca sin ella.")

# Solo unidades chicas/granulares como unidad_medida de una cosecha — una unidad de empaque
# grande (saco, arroba) como base generaría, en cualquier unidad de venta alternativa que se
# agregue después en Productos (ver UnidadAlternativa.factor_a_base), conversiones con
# fracciones raras en vez de números enteros cómodos. Esas unidades de empaque siguen
# existiendo, pero recién como unidad alternativa del producto ya publicado, no acá. Mismo
# conjunto que UNIDADES_VALIDAS en productos/main.py menos "saco"/"arroba" — no se comparte
# literalmente entre servicios (no hay librería común entre microservicios en este proyecto);
# si se agrega una unidad chica nueva en un lado, hay que revisar si corresponde en el otro.
UNIDADES_COSECHA_VALIDAS = ["kg", "unidad", "litro"]

# Radio alrededor de la chacra dentro del cual se considera que el agricultor está en ella al registrar la siembra o la
# cosecha (cuando la chacra no tiene contorno). Fuera de él se permite igual (el GPS falla seguido en el campo) pero queda
# como advertencia en la cadena.
RADIO_CHACRA_KM = 1.5


def calcular_distancia_km(lat1, lon1, lat2, lon2):
    """Haversine, en km. Copiada de pedidos/main.py: cada microservicio es autosuficiente."""
    lat1, lon1, lat2, lon2 = map(float, [lat1, lon1, lat2, lon2])
    radio_tierra = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon / 2) ** 2
    return round(radio_tierra * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)), 3)


# ---- Versiones del contorno y geocerca (ver contornos.py) ----

def _nueva_version_del_contorno(chacra, contorno, db: Session) -> models.ChacraContornoVersion:
    """Guarda `contorno` como la versión siguiente de la chacra y la deja como vigente. Si es idéntico a la última
    versión guardada (misma huella: el agricultor volvió a guardar sin cambiar nada, o repuso el que había quitado),
    no se duplica: vuelve a ser la vigente."""
    huella = contornos.hash_del_contorno(contorno)
    ultima = db.query(models.ChacraContornoVersion).filter(
        models.ChacraContornoVersion.chacra_id == chacra.id
    ).order_by(models.ChacraContornoVersion.version.desc()).first()
    if ultima is None or ultima.hash_sha256 != huella:
        ultima = models.ChacraContornoVersion(
            chacra_id=chacra.id, version=(ultima.version + 1 if ultima else 1), contorno=contorno, hash_sha256=huella,
        )
        db.add(ultima)
        db.flush()
    chacra.contorno_version_id = ultima.id
    return ultima


def _version_vigente_del_contorno(chacra, db: Session) -> models.ChacraContornoVersion | None:
    """La versión del contorno contra la que se mide hoy la geocerca; None si la chacra no tiene contorno. Un contorno
    guardado antes de que existieran las versiones recibe la suya la primera vez que hace falta."""
    if chacra is None or chacra.contorno is None:
        return None
    if chacra.contorno_version_id:
        version = db.get(models.ChacraContornoVersion, chacra.contorno_version_id)
        if version is not None:
            return version
    return _nueva_version_del_contorno(chacra, chacra.contorno, db)


def _geocerca_de(chacra, datos, db: Session) -> dict:
    """Las columnas de geocerca (sin el prefijo siembra_/cosecha_) para lo que mandó el agricultor: método, resultado,
    distancia al borde, precisión y, con contorno, la versión contra la que se midió y su huella."""
    version = _version_vigente_del_contorno(chacra, db)
    geocerca = contornos.evaluar_geocerca(
        version.contorno if version else None, datos.latitud, datos.longitud, datos.precision_m, calcular_distancia_km,
    )
    geocerca["contorno_version_id"] = version.id if version else None
    geocerca["contorno_hash"] = version.hash_sha256 if version else None
    return geocerca


def _poner_geocerca(registro, momento: str, geocerca: dict) -> None:
    """momento: "siembra" o "cosecha"."""
    for campo, valor in geocerca.items():
        setattr(registro, f"{momento}_{campo}", valor)


def _geocerca_del_momento(registro, momento: str) -> "GeocercaMomento":
    return GeocercaMomento(
        metodo=getattr(registro, f"{momento}_metodo_geocerca"),
        resultado=getattr(registro, f"{momento}_resultado_geocerca"),
        distancia_borde_m=getattr(registro, f"{momento}_distancia_borde_m"),
        precision_m=getattr(registro, f"{momento}_precision_m"),
        distancia_km=getattr(registro, f"{momento}_distancia_km"),
        distancia_entrega_km=getattr(registro, f"{momento}_distancia_entrega_km", None),  # de la siembra no hay
        contorno_sha256=getattr(registro, f"{momento}_contorno_hash"),
    )


def _distancia_a_la_chacra(chacra, latitud, longitud):
    """None si no hay ubicación del agricultor (o no se sabe dónde está la chacra)."""
    if latitud is None or longitud is None or chacra is None:
        return None
    return calcular_distancia_km(chacra.ubicacion_latitud, chacra.ubicacion_longitud, latitud, longitud)

@app.get("/salud")
def salud():
    return {"estado": "ok", "servicio": "productores"}

@app.get("/productores/me")
def mi_perfil_productor(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor"))):
    productor = db.query(models.Productor).filter(
        models.Productor.usuario_id == usuario.get("sub")
    ).first()
    if not productor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de productor. Créalo primero.")
    return productor


# Lista completa (con contacto y coordenadas exactas) solo para el panel de administración. Va con dos
# segmentos de ruta, así que no choca con GET /productores/{productor_id}.
@app.get("/productores/admin/todos")
def listar_productores_completo(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    return db.query(models.Productor).all()


# Públicas a propósito (el comprador ve quién cultiva un producto y de qué zona viene), pero solo con
# lo público: antes devolvían la fila entera, con el teléfono, el usuario_id y las coordenadas exactas
# de cada finca, a cualquiera y sin sesión. productor_id va tipado como UUID: un id mal formado da 422
# en vez de un error 500 de la base.
@app.get("/productores/{productor_id}", response_model=ProductorPublico)
def obtener_productor(productor_id: uuid.UUID, db: Session = Depends(get_db)):
    productor = db.query(models.Productor).filter(models.Productor.id == productor_id).first()
    if not productor:
        raise HTTPException(status_code=404, detail="Productor no encontrado")
    return _a_publico(productor)

@app.get("/productores", response_model=list[ProductorPublico])
def listar_productores(db: Session = Depends(get_db)):
    return [_a_publico(p) for p in db.query(models.Productor).all()]

CODIGO_CHACRA_DEL_PERFIL = "CH-01"


@app.post("/productores")
def crear_productor(datos: ProductorCrear, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor"))):
    usuario_id = usuario.get("sub")

    existente = db.query(models.Productor).filter(models.Productor.usuario_id == usuario_id).first()
    if existente:
        raise HTTPException(status_code=409, detail="Ya tienes un perfil de productor registrado")

    nuevo = models.Productor(
        usuario_id=usuario_id,
        nombre=datos.nombre,
        comunidad=datos.comunidad,
        contacto=datos.contacto,
        ubicacion=datos.ubicacion,
        latitud=datos.latitud,
        longitud=datos.longitud,
    )
    
    db.add(nuevo)
    db.flush()
    # H2 de la validación con usuarios (2026-10-13): el agricultor marcaba su parcela en el perfil y después tenía que
    # volver a marcarla como chacra para poder sembrar. Ahora esa ubicación ya es su primera chacra.
    if datos.latitud and datos.longitud:
        db.add(models.Chacra(productor_id=nuevo.id, codigo=CODIGO_CHACRA_DEL_PERFIL, nombre="Mi chacra",
                             ubicacion_latitud=float(datos.latitud), ubicacion_longitud=float(datos.longitud)))
    db.commit()
    db.refresh(nuevo)
    return nuevo

@app.delete("/productores/{productor_id}")
def eliminar_productor(productor_id: str, db: Session = Depends(get_db), x_servicio_secreto: str = Header(None)):
    if not secreto_de_servicio_valido(x_servicio_secreto, QA_LIMPIEZA_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    productor = db.query(models.Productor).filter(models.Productor.id == productor_id).first()
    if not productor:
        raise HTTPException(status_code=404, detail="Productor no encontrado")

    try:
        resp = httpx.get(f"{PRODUCTOS_URL}/productos", timeout=5)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="No se pudo verificar si el productor tiene productos (servicio de Productos no disponible)")

    if resp.status_code == 200:
        tiene_productos = any(
            str(p.get("productor_id")) == str(productor_id) for p in resp.json()
        )
        if tiene_productos:
            raise HTTPException(status_code=409, detail="Este productor aún tiene productos registrados, bórralos primero")

    db.delete(productor)
    db.commit()
    return {"mensaje": "Productor eliminado"}


def _obtener_productor_del_token(usuario: dict, db: Session) -> models.Productor:
    productor = db.query(models.Productor).filter(
        models.Productor.usuario_id == usuario.get("sub")
    ).first()
    if not productor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de productor. Créalo primero.")
    return productor


# ============ Chacras (CRUD) ============

def _obtener_chacra_propia(chacra_id: str, productor: models.Productor, db: Session) -> models.Chacra:
    """Devuelve la chacra si existe y es del productor. 404 si no existe, 403 si es de otro
    (mismo criterio que completar_cosecha con los registros de producción)."""
    chacra = db.query(models.Chacra).filter(models.Chacra.id == chacra_id).first()
    if not chacra:
        raise HTTPException(status_code=404, detail="Chacra no encontrada")
    if str(chacra.productor_id) != str(productor.id):
        raise HTTPException(status_code=403, detail="Esta chacra no te pertenece")
    return chacra


@app.post("/chacras", response_model=ChacraSalida)
def crear_chacra(
    datos: ChacraCrear,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    productor = _obtener_productor_del_token(usuario, db)

    # Pre-chequeo para dar el mensaje amigable; el UniqueConstraint (productor_id, codigo)
    # en models.Chacra es el respaldo a nivel de base de datos. Mismo enfoque que crear_productor.
    duplicada = db.query(models.Chacra).filter(
        models.Chacra.productor_id == productor.id,
        models.Chacra.codigo == datos.codigo,
    ).first()
    if duplicada:
        raise HTTPException(
            status_code=400,
            detail=f"Ya tienes una chacra registrada con el código '{datos.codigo}'.",
        )

    nueva = models.Chacra(
        productor_id=productor.id,
        codigo=datos.codigo,
        nombre=datos.nombre,
        ubicacion_latitud=datos.ubicacion_latitud,
        ubicacion_longitud=datos.ubicacion_longitud,
    )
    db.add(nueva)
    db.commit()
    db.refresh(nueva)
    return nueva


@app.get("/chacras/me", response_model=list[ChacraSalida])
def listar_mis_chacras(
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    productor = _obtener_productor_del_token(usuario, db)
    return db.query(models.Chacra).filter(
        models.Chacra.productor_id == productor.id
    ).order_by(models.Chacra.fecha_registro.desc()).all()


@app.get("/chacras/{chacra_id}", response_model=ChacraSalida)
def obtener_chacra(
    chacra_id: str,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    productor = _obtener_productor_del_token(usuario, db)
    return _obtener_chacra_propia(chacra_id, productor, db)


@app.put("/chacras/{chacra_id}", response_model=ChacraSalida)
def editar_chacra(
    chacra_id: str,
    datos: ChacraCrear,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    productor = _obtener_productor_del_token(usuario, db)
    chacra = _obtener_chacra_propia(chacra_id, productor, db)

    # Si cambia el código, no debe chocar con otra chacra del mismo productor.
    if datos.codigo != chacra.codigo:
        choque = db.query(models.Chacra).filter(
            models.Chacra.productor_id == productor.id,
            models.Chacra.codigo == datos.codigo,
            models.Chacra.id != chacra.id,
        ).first()
        if choque:
            raise HTTPException(
                status_code=400,
                detail=f"Ya tienes una chacra registrada con el código '{datos.codigo}'.",
            )

    # Con cosechas ya registradas, la ubicación y el código de la chacra quedaron en la cadena de certificación (y la
    # distancia de cada cosecha se midió contra ese punto): moverla cambiaría la historia. El nombre sí se corrige.
    if (datos.ubicacion_latitud, datos.ubicacion_longitud, datos.codigo) != (chacra.ubicacion_latitud, chacra.ubicacion_longitud, chacra.codigo):
        cosechada = db.query(models.RegistroProduccion).filter(
            models.RegistroProduccion.chacra_id == chacra.id,
            models.RegistroProduccion.estado.notin_(("planificado", "anulado")),
        ).first()
        if cosechada:
            raise HTTPException(
                status_code=409,
                detail="Esta chacra ya tiene cosechas registradas: su ubicación y su código quedaron en la cadena de "
                       "certificación y no se cambian. Si la marcaste mal, registra una chacra nueva.",
            )

    chacra.codigo = datos.codigo
    chacra.nombre = datos.nombre
    chacra.ubicacion_latitud = datos.ubicacion_latitud
    chacra.ubicacion_longitud = datos.ubicacion_longitud
    db.commit()
    db.refresh(chacra)
    return chacra


@app.delete("/chacras/{chacra_id}")
def eliminar_chacra(
    chacra_id: str,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    """H4 (validación con usuarios del 2026-10-13): borrar una chacra registrada por error. Solo si no tiene siembras:
    las que están en curso la necesitan para cosecharse, y las cosechadas o anuladas son historia (la cadena de
    certificación guarda su código y su ubicación)."""
    productor = _obtener_productor_del_token(usuario, db)
    chacra = _obtener_chacra_propia(chacra_id, productor, db)
    estados = [e for (e,) in db.query(models.RegistroProduccion.estado)
               .filter(models.RegistroProduccion.chacra_id == chacra.id).all()]
    en_curso = estados.count("planificado")
    if en_curso:
        raise HTTPException(
            status_code=409,
            detail=f"Esta chacra tiene {en_curso} {'siembra' if en_curso == 1 else 'siembras'} en curso: no se puede "
                   "eliminar. Primero cosecha o anula esas siembras.",
        )
    if estados:
        raise HTTPException(
            status_code=409,
            detail="Esta chacra ya tiene cosechas en su historia (quedaron en la cadena de certificación): no se "
                   "elimina. Si quieres, cámbiale el nombre.",
        )
    # Sin siembras, ninguna huella de sus contornos quedó sellada en la cadena: sus versiones se van con ella.
    db.query(models.ChacraContornoVersion).filter(models.ChacraContornoVersion.chacra_id == chacra.id).delete()
    db.delete(chacra)
    db.commit()
    return {"mensaje": "Chacra eliminada"}


# El contorno exacto ubica la finca: además del dueño solo lo ve el admin. Un productor ve el de sus chacras (403 en
# una ajena, como en el resto de /chacras); cualquier otro rol, ninguno.
def _chacra_para_ver_su_contorno(chacra_id: uuid.UUID, usuario: dict, db: Session) -> models.Chacra:
    if usuario.get("rol") == "productor":
        return _obtener_chacra_propia(str(chacra_id), _obtener_productor_del_token(usuario, db), db)
    chacra = db.query(models.Chacra).filter(models.Chacra.id == chacra_id).first()
    if not chacra:
        raise HTTPException(status_code=404, detail="Chacra no encontrada")
    return chacra


@app.get("/chacras/{chacra_id}/contorno", response_model=ContornoSalida)
def ver_contorno(
    chacra_id: uuid.UUID,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor", "admin")),
):
    chacra = _chacra_para_ver_su_contorno(chacra_id, usuario, db)
    version = _version_vigente_del_contorno(chacra, db)
    db.commit()   # por si un contorno de antes acaba de recibir su versión
    return ContornoSalida(
        chacra_id=chacra.id, productor_id=chacra.productor_id, codigo=chacra.codigo, nombre=chacra.nombre,
        contorno=chacra.contorno, area_m2=chacra.area_m2, contorno_actualizado_en=chacra.contorno_actualizado_en,
        version=version.version if version else None, hash_sha256=version.hash_sha256 if version else None,
    )


# Todas las versiones que tuvo el contorno, con su polígono: sirve para recalcular la huella que quedó sellada en la
# cadena de certificación con una siembra o una cosecha de aquel momento. Mismos permisos que el contorno exacto.
@app.get("/chacras/{chacra_id}/contorno/versiones", response_model=list[ContornoVersionSalida])
def versiones_del_contorno(
    chacra_id: uuid.UUID,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor", "admin")),
):
    chacra = _chacra_para_ver_su_contorno(chacra_id, usuario, db)
    _version_vigente_del_contorno(chacra, db)
    db.commit()
    versiones = db.query(models.ChacraContornoVersion).filter(
        models.ChacraContornoVersion.chacra_id == chacra.id
    ).order_by(models.ChacraContornoVersion.version).all()
    return [
        ContornoVersionSalida(version=v.version, hash_sha256=v.hash_sha256, creado_en=v.creado_en,
                              vigente=v.id == chacra.contorno_version_id, contorno=v.contorno)
        for v in versiones
    ]


@app.put("/chacras/{chacra_id}/contorno", response_model=ChacraSalida)
def dibujar_contorno(
    chacra_id: uuid.UUID,
    datos: ContornoDatos,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    """El contorno de la chacra dibujado sobre el mapa satelital. Se dibuja o se corrige aunque la chacra ya tenga
    cosechas: el punto registrado (el que quedó en la cadena de certificación) no cambia, y el contorno tiene que
    rodearlo o quedar a menos de 50 m de él. El área la calcula el servidor (contornos.py); la del cliente se ignora.
    Cada contorno distinto queda como una versión nueva (ChacraContornoVersion): las siembras y cosechas ya
    registradas conservan la versión y la huella contra las que se midieron.
    chacra_id va tipado como UUID: un id mal formado da 422 en vez de un error de la base."""
    productor = _obtener_productor_del_token(usuario, db)
    chacra = _obtener_chacra_propia(str(chacra_id), productor, db)
    try:
        contorno, area_m2 = validar_contorno(datos.contorno, chacra.ubicacion_latitud, chacra.ubicacion_longitud,
                                             calcular_distancia_km)
    except ContornoInvalido as e:
        raise HTTPException(status_code=422, detail=str(e))
    chacra.contorno = contorno
    chacra.area_m2 = area_m2
    chacra.contorno_actualizado_en = datetime.utcnow()
    _nueva_version_del_contorno(chacra, contorno, db)
    db.commit()
    db.refresh(chacra)
    return chacra


@app.delete("/chacras/{chacra_id}/contorno", response_model=ChacraSalida)
def borrar_contorno(
    chacra_id: uuid.UUID,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    """Quita el contorno dibujado; la chacra sigue con su punto registrado y sus siembras vuelven a medirse por el
    radio. Las versiones guardadas NO se borran: son la prueba de las huellas ya selladas en la cadena."""
    productor = _obtener_productor_del_token(usuario, db)
    chacra = _obtener_chacra_propia(str(chacra_id), productor, db)
    chacra.contorno = None
    chacra.area_m2 = None
    chacra.contorno_actualizado_en = None
    chacra.contorno_version_id = None
    db.commit()
    db.refresh(chacra)
    return chacra


# Mismo patrón que breaker_productores en productos/main.py (fail_max=3, reset_timeout=30):
# tras 3 fallos seguidos llamando a Productos, deja de intentar la conexión real durante 30s y
# falla instantáneo con CircuitBreakerError — así una caída de Productos no le cuesta hasta 5s
# de timeout a cada registro de cada GET /productores/produccion/me mientras dure la caída
# (medido: 3 registros con 3 cultivos distintos tardaban 10.2s en total antes de esto).
breaker_productos = pybreaker.CircuitBreaker(fail_max=3, reset_timeout=30)

# Dedicado a la llamada de completar_cosecha (POST /productos/interno/crear-desde-cosecha) — NO
# comparte breaker con breaker_productos (arriba): son llamadas distintas hacia el mismo
# servicio, con causas y consecuencias de fallo propias. Que precio-referencia esté fallando no
# debería abrir el circuito de creación de productos, ni al revés.
breaker_crear_producto = pybreaker.CircuitBreaker(fail_max=3, reset_timeout=30)


def _pedir_precio_referencia(cultivo: str):
    return httpx.get(f"{PRODUCTOS_URL}/productos/precio-referencia", params={"nombre": cultivo}, timeout=5)


def _pedir_crear_producto_desde_cosecha(payload: dict):
    return httpx.post(
        f"{PRODUCTOS_URL}/productos/interno/crear-desde-cosecha",
        json=payload,
        headers={"X-Servicio-Secreto": PRODUCTORES_A_PRODUCTOS_SECRETO},
        timeout=5,
    )


def _km(valor: float, formato: str) -> str:
    """Con coma decimal, como se lee en Perú: el texto lo ve el comprador en la página del QR."""
    return format(valor, formato).replace(".", ",")


def _texto_ubicacion(momento: str, distancia_km, lugar: str = "chacra") -> str:
    if distancia_km is None:
        return f"Al {momento}: sin ubicación GPS (advertencia)."
    radio = _km(RADIO_CHACRA_KM, "g")
    if distancia_km > RADIO_CHACRA_KM:
        return f"Al {momento}: a {_km(distancia_km, '.2f')} km de la {lugar}, fuera del radio de {radio} km (advertencia)."
    return f"Al {momento}: a {_km(distancia_km, '.2f')} km de la {lugar} (dentro del radio de {radio} km)."


def _frases_de_ubicacion(momento_texto: str, momento: str, registro, lugar: str) -> list[str]:
    """Lo que la cadena dice de dónde estaba el agricultor en un momento ("siembra" o "cosecha"):
    - la frase de siempre (distancia en km al punto de la chacra, o "sin ubicación GPS"), cuando la geocerca fue por el
      radio, cuando no hubo GPS y en los registros de antes;
    - la frase de formato fijo de la geocerca (contornos.frase_de_geocerca), si el registro la tiene. Con contorno es la
      única: lo que vale es el resultado contra el polígono, con la huella de su versión.
    Ninguna lleva coordenadas."""
    metodo = getattr(registro, f"{momento}_metodo_geocerca", None)
    resultado = getattr(registro, f"{momento}_resultado_geocerca", None)
    frases = []
    if metodo != contornos.METODO_POLIGONO or resultado == "sin_gps":
        frases.append(_texto_ubicacion(momento_texto, getattr(registro, f"{momento}_distancia_km"), lugar))
    if metodo:
        frases.append(contornos.frase_de_geocerca(
            momento, metodo, resultado,
            getattr(registro, f"{momento}_distancia_borde_m", None), getattr(registro, f"{momento}_precision_m", None),
            getattr(registro, f"{momento}_contorno_hash", None),
        ))
    return frases


def _ubicacion_sin_siembra(palabras: dict, registro) -> str:
    """«Ya coseché»: dónde estaba el agricultor al tomar la foto, respecto de su chacra. Nunca es una advertencia, porque
    la cosecha puede estar guardada en su casa: si estaba dentro del contorno de su chacra, la frase de la geocerca lo
    confirma; si no, se dice a qué distancia y nada más. Sin coordenadas."""
    metodo, resultado = registro.cosecha_metodo_geocerca, registro.cosecha_resultado_geocerca
    if metodo == contornos.METODO_POLIGONO and resultado in contornos.RESULTADOS_CONFIRMADOS:
        return contornos.frase_de_geocerca("cosecha", metodo, resultado, registro.cosecha_distancia_borde_m,
                                           registro.cosecha_precision_m, registro.cosecha_contorno_hash)
    km = registro.cosecha_distancia_km
    if km is None:
        return f"Al {palabras['al_registrar']}: sin ubicación GPS."
    if (registro.cosecha_precision_m or 0) > contornos.PRECISION_MAXIMA_M:
        return f"Al {palabras['al_registrar']}: a unos {_km(km, '.1f')} km {palabras['del_lugar']} (ubicación poco precisa)."
    return f"Al {palabras['al_registrar']}: a {_km(km, '.2f')} km {palabras['del_lugar']}."


# El bloque con el que empieza la cadena de un producto dice cómo se registró su cosecha con su TIPO de evento, no solo con
# el texto: de ahí salen las etiquetas «Seguimiento desde la siembra» y «Solo cosecha».
COSECHA_CON_SIEMBRA = "cosecha_registrada"
COSECHA_SIN_SIEMBRA = "cosecha_sin_siembra"


def _texto_de_la_cosecha(registro, productor, chacra) -> str:
    """Lo que se sella en la cadena: qué se cosechó, quién, dónde y cuándo; dónde estaba el agricultor respecto de su
    chacra (al sembrar y al cosechar; o solo al registrar, si fue «Ya coseché») y la huella SHA-256 de la foto."""
    def _fecha(valor):
        return valor.strftime("%d/%m/%Y") if valor else "—"

    # Las palabras según cómo se obtiene: huevos "recogidos en la granja", queso "elaborado en el taller"...
    tipo = getattr(registro, "tipo_produccion", None)
    if tipo not in plantillas.TIPOS:
        tipo = "temporada"
    t = plantillas.TIPOS[tipo]
    lugar = t["lugar"]
    ubicacion = f"{lugar} {chacra.codigo}" + (f" ({chacra.nombre})" if chacra and chacra.nombre else "") if chacra else f"{lugar} no especificada"
    que_es = (f"{con_unidad(registro.cantidad_cosechada, registro.unidad_medida)} de {registro.cultivo} {t['obtenidos']} en "
              f"{ubicacion} por {productor.nombre}")
    if getattr(registro, "solo_cosecha", None):
        s = plantillas.SOLO_COSECHA[tipo]
        partes = [
            f"{que_es} ({s['fecha']} {_fecha(registro.fecha_cosecha_real)}, fecha declarada).",
            s["registrado"],
            _ubicacion_sin_siembra(s, registro),
        ]
    else:
        partes = [
            f"{que_es} ({t['desde']} {_fecha(registro.fecha_siembra)}, {t['hasta']} {_fecha(registro.fecha_cosecha_real)}).",
            *_frases_de_ubicacion(t["al_inicio"], "siembra", registro, lugar),
            *_frases_de_ubicacion(t["al_fin"], "cosecha", registro, lugar),
        ]
    if registro.foto_cosecha_sha256:
        partes.append(f"{t['foto']} (SHA-256 {registro.foto_cosecha_sha256}).")
    return " ".join(partes)


def _registrar_certificacion_cosecha(registro, productor, chacra, producto_id: str) -> bool:
    """Deja en la cadena de Certificación el primer evento del producto con la evidencia en origen (_texto_de_la_cosecha;
    va en el bloque, así que queda sellada por el hash): cosecha_registrada si se siguió desde la siembra, o
    cosecha_sin_siembra si fue «Ya coseché». Ver POST /certificacion/{id}/cosecha-aprobada. Best-effort a propósito: para
    este punto el producto ya existe, y deshacer eso porque Certificación no respondió sería peor que dejar el registro
    pendiente (el endpoint es idempotente, así que se puede reintentar sin duplicar). Devuelve si se registró."""
    evento = COSECHA_SIN_SIEMBRA if getattr(registro, "solo_cosecha", None) else COSECHA_CON_SIEMBRA
    try:
        resp = httpx.post(
            f"{CERTIFICACION_URL}/certificacion/{producto_id}/cosecha-aprobada",
            json={"evento": evento, "datos_cosecha": _texto_de_la_cosecha(registro, productor, chacra),
                  "foto_url": registro.foto_cosecha_url},
            headers={"X-Servicio-Secreto": PRODUCTORES_A_CERTIFICACION_SECRETO},
            timeout=5,
        )
    except httpx.RequestError:
        logger.error("Certificación no respondió al registrar la cosecha del producto %s", producto_id, exc_info=True)
        return False
    if resp.status_code != 200:
        logger.error("Certificación rechazó registrar la cosecha del producto %s (HTTP %s)", producto_id, resp.status_code)
        return False
    # Un bloque no se corrige después: si quedó con otro tipo (p. ej. un Certificación de antes, que solo conoce
    # cosecha_registrada), la etiqueta del producto dirá lo que no es. Que se vea en el log.
    if evento == COSECHA_SIN_SIEMBRA and resp.json().get("evento") != evento:
        logger.error("El producto %s es de solo cosecha, pero en su cadena quedó como %s", producto_id, resp.json().get("evento"))
    return True


SIN_REFERENCIA_SUFICIENTE = "Sin precio de referencia suficiente"
SIN_GASTOS_ANOTADOS = "No anotaste gastos en esta cosecha: sin ellos no se sabe cuánto ganaste"


def _consultar_precio_referencia(cultivo: str):
    """Devuelve (precio_por_kg_o_None, motivo_de_fallo_o_None, muestra_o_None). La muestra es con cuántos productos de
    cuántos productores contó Productos ({"productos", "productores"}); None si Productos no respondió. Sin precio y
    con muestra = no alcanza la muestra mínima (ver precio_referencia en productos/main.py)."""
    try:
        resp = breaker_productos.call(_pedir_precio_referencia, cultivo)
    except (pybreaker.CircuitBreakerError, httpx.RequestError):
        # CircuitBreakerError = el circuito ya está abierto, ni se intentó conectar.
        # RequestError = sí se intentó (circuito cerrado/medio-abierto) y falló de verdad.
        # Mismo motivo para el usuario en ambos casos — la diferencia es interna (qué tan rápido
        # se rindió), no algo que le sirva ver a quien consulta su Gestión Económica.
        return None, "No se pudo consultar el precio de mercado (servicio de Productos no disponible)", None

    if resp.status_code != 200:
        return None, "No se pudo consultar el precio de mercado", None

    datos = resp.json()
    muestra = {"productos": int(datos.get("productos_usados") or 0), "productores": int(datos.get("productores_usados") or 0)}
    precio = datos.get("precio_promedio")
    if precio is None:
        return None, SIN_REFERENCIA_SUFICIENTE, muestra
    return float(precio), None, muestra


def _calcular_metricas(registro: models.RegistroProduccion, cache_precios: dict) -> dict:
    # Sin costo_envio: ese campo ya no se pide (ver CompletarCosechaDatos) y los registros viejos que lo tengan no
    # deben dar una ganancia distinta a la de uno nuevo.
    costo_total = (
        float(registro.costo_semillas or 0)
        + float(registro.costo_mano_obra or 0)
        + float(registro.costo_insumos or 0)
    )

    base = {
        "costo_total": round(costo_total, 2),
        "precio_referencia_kg": None,
        "ingreso_estimado": None,
        "ganancia_estimada": None,
        "margen_porcentaje": None,
        "motivo_sin_calculo": None,
        # Con cuántos productos de cuántos productores se sacó (o se intentó sacar) el precio de referencia, y si no
        # alcanzó la muestra mínima: la pantalla dice "basado en N productos de M productores" o "Sin precio de
        # referencia suficiente" en vez de una ganancia.
        "referencia_productos": None,
        "referencia_productores": None,
        "sin_referencia_suficiente": False,
    }

    # Aún no cosechado: no es un "fallo", simplemente no hay nada que calcular todavía.
    if registro.cantidad_cosechada is None:
        return base

    if registro.unidad_medida != "kg" and not registro.equivalencia_kg:
        base["motivo_sin_calculo"] = "Falta la equivalencia a kg para esta unidad de medida"
        return base

    clave = registro.cultivo.strip().lower()
    if clave not in cache_precios:
        cache_precios[clave] = _consultar_precio_referencia(registro.cultivo)
    precio_kg, motivo, muestra = cache_precios[clave]
    if muestra:
        base["referencia_productos"], base["referencia_productores"] = muestra["productos"], muestra["productores"]

    if precio_kg is None:
        base["motivo_sin_calculo"] = motivo
        base["sin_referencia_suficiente"] = muestra is not None
        return base

    cantidad_kg = (
        float(registro.cantidad_cosechada)
        if registro.unidad_medida == "kg"
        else float(registro.cantidad_cosechada) * float(registro.equivalencia_kg)
    )
    ingreso_estimado = cantidad_kg * precio_kg
    if registro.solo_cosecha and costo_total <= 0:
        # Sin un solo gasto, la "ganancia" sería todo lo que se venda. En «Ya coseché» los gastos son opcionales y es lo
        # habitual: se dice por qué falta el número en vez de dar ese.
        return {**base, "precio_referencia_kg": round(precio_kg, 2), "ingreso_estimado": round(ingreso_estimado, 2),
                "motivo_sin_calculo": SIN_GASTOS_ANOTADOS}
    ganancia_estimada = ingreso_estimado - costo_total
    margen_porcentaje = (ganancia_estimada / ingreso_estimado * 100) if ingreso_estimado else None

    base.update({
        "precio_referencia_kg": round(precio_kg, 2),
        "ingreso_estimado": round(ingreso_estimado, 2),
        "ganancia_estimada": round(ganancia_estimada, 2),
        "margen_porcentaje": round(margen_porcentaje, 1) if margen_porcentaje is not None else None,
    })
    return base


def _serializar_registro(registro: models.RegistroProduccion, cache_precios: dict, db: Session) -> dict:
    return {
        "id": registro.id,
        "productor_id": registro.productor_id,
        "chacra_id": registro.chacra_id,
        "cultivo": registro.cultivo,
        "numero_parcelas": registro.numero_parcelas,
        "ubicacion_cosecha": registro.ubicacion_cosecha,
        "costo_semillas": registro.costo_semillas,
        "costo_mano_obra": registro.costo_mano_obra,
        "costo_insumos": registro.costo_insumos,
        "cantidad_cosechada": registro.cantidad_cosechada,
        "unidad_medida": registro.unidad_medida,
        "equivalencia_kg": registro.equivalencia_kg,
        "fecha_siembra": registro.fecha_siembra,
        "fecha_cosecha_estimada": registro.fecha_cosecha_estimada,
        "fecha_cosecha_real": registro.fecha_cosecha_real,
        "estado": registro.estado,
        "fecha_registro": registro.fecha_registro,
        # «Ya coseché»: sin siembra (el número de parcelas y las dos primeras fechas van nulos).
        "solo_cosecha": bool(registro.solo_cosecha),
        # Evidencia en origen (ver models.RegistroProduccion): la distancia sirve para avisarle al agricultor si quedó
        # lejos de su chacra; las coordenadas no se devuelven.
        "siembra_distancia_km": registro.siembra_distancia_km,
        "cosecha_distancia_km": registro.cosecha_distancia_km,
        "cosecha_distancia_entrega_km": registro.cosecha_distancia_entrega_km,
        "radio_chacra_km": RADIO_CHACRA_KM,
        # Geocerca de cada momento (método, resultado, metros al borde, precisión del GPS y huella del contorno):
        # nulos en los registros de antes. Tampoco llevan coordenadas.
        **{f"{momento}_{campo}": getattr(registro, f"{momento}_{campo}")
           for momento in ("siembra", "cosecha")
           for campo in ("metodo_geocerca", "resultado_geocerca", "distancia_borde_m", "precision_m", "contorno_hash")},
        "foto_cosecha_url": registro.foto_cosecha_url,
        **_resumen_plantilla(registro, db),
        **_calcular_metricas(registro, cache_precios),
    }


def _validar_fecha_siembra(fecha_siembra: datetime):
    if fecha_siembra < FECHA_SIEMBRA_MINIMA or fecha_siembra > datetime.utcnow() + timedelta(days=SIEMBRA_FUTURA_MAXIMA_DIAS):
        raise HTTPException(
            status_code=422,
            detail="La fecha de siembra no es válida: debe ser posterior al año 2000 y no pasar de dos años a partir de hoy",
        )


def _validar_unidad_de_la_cosecha(datos) -> None:
    """La unidad en que se mide una cosecha y, si no es kg, cuánto pesa cada una."""
    if datos.unidad_medida not in UNIDADES_COSECHA_VALIDAS:
        raise HTTPException(
            status_code=422,
            detail="La unidad de la cosecha debe ser kg, unidad o litro. Las unidades de empaque "
                   "(saco, arroba) se agregan después, como unidad de venta alternativa del producto.",
        )
    if datos.unidad_medida != "kg" and not datos.equivalencia_kg:
        raise HTTPException(
            status_code=422,
            detail="Cuando la unidad de medida no es 'kg', debes indicar la equivalencia a kg (ej. 1 litro = X kg)",
        )


def _validar_datos_de_siembra(datos) -> None:
    """Las reglas de una siembra, al crearla y al corregirla."""
    if datos.numero_parcelas <= 0:
        raise HTTPException(status_code=422, detail="El número de parcelas debe ser mayor a 0")
    if datos.fecha_cosecha_estimada < datos.fecha_siembra:
        raise HTTPException(status_code=422, detail="La fecha de cosecha estimada no puede ser anterior a la de siembra")
    _validar_fecha_siembra(datos.fecha_siembra)
    if datos.fecha_cosecha_estimada > datos.fecha_siembra + timedelta(days=CICLO_MAXIMO_DIAS):
        raise HTTPException(status_code=422, detail="La fecha de cosecha estimada no puede pasar de cinco años desde la siembra")
    _validar_unidad_de_la_cosecha(datos)


@app.post("/productores/produccion")
def crear_registro_produccion(
    datos: RegistroProduccionCrear,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    productor = _obtener_productor_del_token(usuario, db)

    # La chacra debe pertenecer al productor autenticado — que exista no alcanza (podría ser
    # de otro productor). Mismo trato para "no existe" y "no es tuya": 403, sin filtrar cuál.
    chacra = db.query(models.Chacra).filter(models.Chacra.id == datos.chacra_id).first()
    if not chacra or str(chacra.productor_id) != str(productor.id):
        raise HTTPException(status_code=403, detail="La chacra especificada no pertenece a tu cuenta.")

    _validar_datos_de_siembra(datos)

    plantilla = _plantilla_pedida(datos.plantilla, datos.cultivo)
    _validar_unidad_de_la_plantilla(plantilla, datos.unidad_medida)
    nuevo = models.RegistroProduccion(
        productor_id=productor.id,
        chacra_id=datos.chacra_id,
        cultivo=datos.cultivo,
        numero_parcelas=datos.numero_parcelas,
        ubicacion_cosecha=datos.ubicacion_cosecha,
        plantilla=plantilla["clave"],
        tipo_produccion=plantilla["tipo"],
        unidad_medida=datos.unidad_medida,
        equivalencia_kg=datos.equivalencia_kg,
        fecha_siembra=datos.fecha_siembra,
        fecha_cosecha_estimada=datos.fecha_cosecha_estimada,
        estado="planificado",
        siembra_latitud=datos.latitud,
        siembra_longitud=datos.longitud,
        siembra_distancia_km=_distancia_a_la_chacra(chacra, datos.latitud, datos.longitud),
    )
    _poner_geocerca(nuevo, "siembra", _geocerca_de(chacra, datos, db))
    db.add(nuevo)
    db.flush()
    gastos = [_gasto_validado(plantilla, g, datos.fecha_siembra) for g in datos.gastos]
    # Una pantalla de antes manda semillas e insumos sueltos: van como gastos de la etapa de inicio.
    gastos += _gastos_de_antes(plantilla, datos.fecha_siembra, semilla=datos.costo_semillas, insumos=datos.costo_insumos)
    for g in gastos:
        db.add(models.GastoProduccion(registro_id=nuevo.id, **g))
    db.flush()
    _recalcular_costos(nuevo, db)
    db.commit()
    db.refresh(nuevo)
    return _serializar_registro(nuevo, {}, db)


@app.get("/productores/produccion/me")
def listar_mi_produccion(
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    productor = _obtener_productor_del_token(usuario, db)
    registros = db.query(models.RegistroProduccion).filter(
        models.RegistroProduccion.productor_id == productor.id,
        models.RegistroProduccion.estado != "anulado",
    ).order_by(models.RegistroProduccion.fecha_registro.desc()).all()

    # Un solo cache de precios de referencia por cultivo, compartido entre todos los registros
    # de esta respuesta — evita pedirle a Productos el mismo precio varias veces si hay más de
    # un registro con el mismo cultivo.
    cache_precios = {}
    return [_serializar_registro(r, cache_precios, db) for r in registros]


def _siembra_propia_planificada(registro_id, productor, db: Session) -> models.RegistroProduccion:
    registro = db.query(models.RegistroProduccion).filter(models.RegistroProduccion.id == registro_id).first()
    if not registro or registro.estado == "anulado":
        raise HTTPException(status_code=404, detail="Siembra no encontrada")
    if str(registro.productor_id) != str(productor.id):
        raise HTTPException(status_code=403, detail="Esta siembra no te pertenece")
    if registro.estado != "planificado":
        raise HTTPException(status_code=409, detail="Esta siembra ya se cosechó: lo que se registró quedó en la cadena de certificación y no se cambia.")
    return registro


@app.put("/productores/produccion/{registro_id}")
def corregir_siembra(
    registro_id: uuid.UUID,
    datos: RegistroProduccionEditar,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    """El productor corrige un dato mal puesto (cultivo, parcelas, fechas, costos) mientras la siembra no se cosecha."""
    productor = _obtener_productor_del_token(usuario, db)
    registro = _siembra_propia_planificada(registro_id, productor, db)
    _validar_datos_de_siembra(datos)
    valores = datos.model_dump()
    if registro.plantilla:
        # Sus costos son la suma de sus gastos por etapa: se corrigen allí, no aquí.
        valores.pop("costo_semillas", None)
        valores.pop("costo_insumos", None)
        if datos.cultivo != registro.cultivo:
            nueva = plantillas.plantilla_para(datos.cultivo)
            registro.plantilla, registro.tipo_produccion = nueva["clave"], nueva["tipo"]
        _validar_unidad_de_la_plantilla(plantillas.plantilla_por_clave(registro.plantilla) or {}, datos.unidad_medida)
    for campo, valor in valores.items():
        setattr(registro, campo, valor)
    db.commit()
    db.refresh(registro)
    return _serializar_registro(registro, {}, db)


@app.post("/productores/produccion/{registro_id}/anular")
def anular_siembra(
    registro_id: uuid.UUID,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    """Una siembra que no va (se registró por error, se perdió el cultivo): se anula, no se borra, para que quede su
    rastro. Deja de aparecer en la lista y ya no se puede cosechar."""
    productor = _obtener_productor_del_token(usuario, db)
    registro = _siembra_propia_planificada(registro_id, productor, db)
    registro.estado = "anulado"
    db.commit()
    return {"id": str(registro.id), "estado": "anulado"}


@app.post("/productores/produccion/sugerir-cosecha")
def sugerir_fecha_de_cosecha(
    datos: SugerirCosechaDatos,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    """Cuándo se podría cosechar lo que se está por registrar (paso "¿Cuándo crees que vas a cosechar?" del asistente
    de siembra). Es solo una sugerencia: el agricultor decide la fecha. Ver sugerencia_cosecha.py."""
    productor = _obtener_productor_del_token(usuario, db)
    chacra = _obtener_chacra_propia(str(datos.chacra_id), productor, db)
    _validar_fecha_siembra(datos.fecha_siembra)
    sugerencia = sugerencia_cosecha.sugerir(
        datos.cultivo, datos.fecha_siembra, chacra.ubicacion_latitud, chacra.ubicacion_longitud, str(productor.id),
    )
    if sugerencia is None:
        raise HTTPException(status_code=404, detail="No conocemos cuánto tarda ese cultivo: elige tú la fecha.")
    return sugerencia


# Solo una siembra "planificado" se completa, y una sola vez (después queda "cosechado").
ESTADOS_QUE_SE_PUEDEN_COMPLETAR = ("planificado",)


def _registro_propio_por_completar(registro_id, productor, db: Session) -> models.RegistroProduccion:
    registro = db.query(models.RegistroProduccion).filter(models.RegistroProduccion.id == registro_id).first()
    if not registro:
        raise HTTPException(status_code=404, detail="Registro de producción no encontrado")
    if str(registro.productor_id) != str(productor.id):
        raise HTTPException(status_code=403, detail="Este registro de producción no te pertenece")
    if registro.estado not in ESTADOS_QUE_SE_PUEDEN_COMPLETAR:
        raise HTTPException(status_code=409, detail="Esta cosecha ya fue completada")
    return registro


def _clave_del_alimento(registro) -> str | None:
    return registro.plantilla if registro.plantilla in plantillas.ALIMENTOS else plantillas.clave_para(registro.cultivo)


def _crear_producto_en_catalogo(registro, productor):
    """Crea en Productos el borrador de la cosecha y devuelve su id. Si ya existía (un intento anterior llegó a crearlo,
    pero su respuesta no llegó o se falló después, antes de confirmar acá: UniqueConstraint sobre registro_produccion_id
    en productos/models.py), el 409 es el resultado esperado de un reintento y trae el id de ese producto: sin él, la
    cosecha se quedaría sin su bloque en la cadena. None si no lo trae. Cualquier otra respuesta es un 502: la cosecha no
    se da por completada sin un producto real detrás."""
    payload = {
        "productor_id": str(registro.productor_id),
        "productor_nombre": productor.nombre,
        "nombre": registro.cultivo,
        "unidad_medida": registro.unidad_medida,
        # RegistroProduccion.cantidad_cosechada es Numeric (admite decimales, ej. 45.5 kg);
        # Producto.stock es entero — se redondea en vez de truncar para no perder unidades
        # completas por un simple recorte de decimales (45.9 -> 46, no 45).
        "stock": round(float(registro.cantidad_cosechada)),
        # Lo cosechado (el mismo número): el agricultor elige en el borrador cuánto pone a la venta y el resto lo vende
        # por su cuenta (venta fuera de ChakraShop, 2026-12-17).
        "cantidad_cosechada": round(float(registro.cantidad_cosechada)),
        "registro_produccion_id": str(registro.id),
        # Sin esto el peso de estos productos sería indeterminable en Pedidos (ver Producto.equivalencia_kg en
        # productos/models.py). float(...) porque es un Numeric (Decimal) y httpx no serializa Decimal a JSON.
        "equivalencia_kg": float(registro.equivalencia_kg) if registro.equivalencia_kg is not None else None,
        # Con lo que se sabe del alimento, el borrador ya trae su categoría (huevos → huevo, queso → lacteo...).
        "categoria": plantillas.categoria_de(_clave_del_alimento(registro)),
        # Y las unidades en que se puede vender (papa: kg, saco o arroba; nunca por unidad). None = sin restricción.
        "unidades_permitidas": plantillas.unidades_venta(_clave_del_alimento(registro)),
    }
    error = HTTPException(
        status_code=502,
        detail="No se pudo crear el producto en el catálogo. Intenta de nuevo en unos momentos.",
    )
    try:
        resp = breaker_crear_producto.call(_pedir_crear_producto_desde_cosecha, payload)
    except (pybreaker.CircuitBreakerError, httpx.RequestError):
        raise error
    if resp.status_code in (200, 409):
        return resp.json().get("id")
    raise error


def _respuesta_de_la_cosecha(registro, productor, chacra, producto_id, db: Session) -> dict:
    """La cosecha ya guardada, con su producto y su bloque en la cadena (que se registra aquí, o ya estaba)."""
    resultado = _serializar_registro(registro, {}, db)
    resultado["producto_id"] = producto_id
    # Solo si conocemos el producto.
    resultado["certificacion_registrada"] = bool(producto_id) and _registrar_certificacion_cosecha(
        registro, productor, chacra, producto_id
    )
    return resultado


def _exigir_tipo_de_foto(archivo: UploadFile) -> None:
    if archivo.content_type not in ["image/jpeg", "image/png", "image/webp"]:
        raise HTTPException(status_code=422, detail="Solo se permiten fotos JPEG, PNG o WEBP")


def _poner_foto_de_la_cosecha(registro, datos_foto: bytes, tipo_foto: str) -> None:
    """Guarda la foto (ya validada) y deja en el registro su dirección y su huella SHA-256, calculada acá sobre los bytes
    recibidos: es la que queda sellada en la cadena de Certificación."""
    try:
        url = subir_foto_cosecha(datos_foto, tipo_foto)
    except Exception:
        logger.error("No se pudo subir la foto de la cosecha %s", registro.id, exc_info=True)
        raise HTTPException(status_code=502, detail="No se pudo guardar la foto. Intenta de nuevo en unos momentos.")
    registro.foto_cosecha_url = url
    registro.foto_cosecha_sha256 = hashlib.sha256(datos_foto).hexdigest()
    registro.foto_cosecha_fecha = datetime.utcnow()


@app.post("/productores/produccion/{registro_id}/foto-cosecha")
def subir_foto_de_cosecha(
    registro_id: uuid.UUID,
    archivo: UploadFile = File(...),
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    """Primer paso de completar la cosecha: la foto, tomada en la chacra. Se sube aparte (y antes) para que el
    formulario de completar siga siendo JSON, y se puede repetir: vale la última."""
    _exigir_tipo_de_foto(archivo)
    productor = _obtener_productor_del_token(usuario, db)
    registro = _registro_propio_por_completar(registro_id, productor, db)

    # Tamaño y contenido reales (ver comun/imagenes.py): el content-type de arriba solo lo declara el cliente.
    datos_foto, tipo_foto = leer_imagen_validada(archivo)
    _poner_foto_de_la_cosecha(registro, datos_foto, tipo_foto)
    db.commit()
    return {"foto_cosecha_url": registro.foto_cosecha_url, "foto_cosecha_sha256": registro.foto_cosecha_sha256}


@app.patch("/productores/produccion/{registro_id}/completar-cosecha")
def completar_cosecha(
    registro_id: uuid.UUID,
    datos: CompletarCosechaDatos,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
):
    """Cierra la cosecha y la publica como borrador en el catálogo, sin pasar por nadie (histórico: rol verificador retirado el 2026-10-01).
    Lo que respalda a la cosecha es la evidencia en origen (la foto obligatoria y dónde
    estaba el agricultor, sellados en la cadena) y, después, la pesada del administrador al recibirla en el almacén."""
    productor = _obtener_productor_del_token(usuario, db)
    registro = _registro_propio_por_completar(registro_id, productor, db)

    if datos.cantidad_cosechada <= 0:
        raise HTTPException(status_code=422, detail="La cantidad cosechada debe ser mayor a 0")
    # Una cosecha no puede ser anterior a su siembra ni haber ocurrido en el futuro (margen de un día
    # por la diferencia de zona horaria con el navegador).
    if datos.fecha_cosecha_real < registro.fecha_siembra:
        raise HTTPException(status_code=422, detail="La fecha de cosecha real no puede ser anterior a la de siembra")
    if datos.fecha_cosecha_real > datetime.utcnow() + timedelta(days=COSECHA_FUTURA_TOLERANCIA_DIAS):
        raise HTTPException(status_code=422, detail="La fecha de cosecha real no puede estar en el futuro")
    if not registro.foto_cosecha_url:
        raise HTTPException(
            status_code=422, detail="Falta la foto de la cosecha: tómala desde tu chacra antes de confirmar.",
        )

    chacra = db.query(models.Chacra).filter(models.Chacra.id == registro.chacra_id).first()
    plantilla = plantillas.plantilla_por_clave(registro.plantilla)
    if plantilla:
        gastos = [_gasto_validado(plantilla, g, datos.fecha_cosecha_real) for g in datos.gastos]
        gastos += _gastos_de_antes(plantilla, datos.fecha_cosecha_real, mano_obra=datos.costo_mano_obra)
        for g in gastos:
            db.add(models.GastoProduccion(registro_id=registro.id, **g))
        db.flush()
        _recalcular_costos(registro, db)
    elif datos.costo_mano_obra is None:
        raise HTTPException(status_code=422, detail="Escribe cuánto pagaste por la mano de obra (puede ser cero).")
    else:
        registro.costo_mano_obra = datos.costo_mano_obra
    registro.cantidad_cosechada = datos.cantidad_cosechada
    registro.fecha_cosecha_real = datos.fecha_cosecha_real
    registro.cosecha_latitud = datos.latitud
    registro.cosecha_longitud = datos.longitud
    registro.cosecha_distancia_km = _distancia_a_la_chacra(chacra, datos.latitud, datos.longitud)
    _poner_geocerca(registro, "cosecha", _geocerca_de(chacra, datos, db))

    # El producto se crea ANTES de confirmar: si falla, nada de lo de arriba se guarda (la sesión se descarta) y el
    # agricultor puede reintentar; nunca queda una cosecha "cosechada" sin su producto.
    producto_id = _crear_producto_en_catalogo(registro, productor)
    registro.estado = "cosechado"
    db.commit()
    db.refresh(registro)
    return _respuesta_de_la_cosecha(registro, productor, chacra, producto_id, db)


# ============ «Ya coseché»: una cosecha sin su siembra (decisión del usuario del 2026-12-21) ============

def _leer_ya_coseche(crudo: str) -> YaCosecheDatos:
    """El campo «datos» del formulario, en JSON. Sus errores salen igual que los de cualquier cuerpo JSON (422)."""
    try:
        return YaCosecheDatos.model_validate_json(crudo)
    except ValidationError as error:
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in error.errors(include_url=False)])


def _distancia_al_punto_de_entrega(token: str, latitud, longitud) -> float | None:
    """A cuántos km de su punto de entrega está el agricultor (con 10 m de detalle): puede guardar ahí la cosecha. Se lo dice
    Pedidos, con su propio token, y nunca dónde es. Es un dato de más: si no lo ha marcado, si no hay GPS o si Pedidos no
    contesta, se registra sin él. Se llama sin la base tomada."""
    if latitud is None or longitud is None:
        return None
    try:
        resp = httpx.post(f"{PEDIDOS_URL}/entregas/perfil/distancia", json={"latitud": latitud, "longitud": longitud},
                          headers={"Authorization": f"Bearer {token}"}, timeout=3)
        resp.raise_for_status()
        km = resp.json()["distancia_km"]
        return None if km is None else round(km, 2)
    except Exception as error:
        # Solo qué falló: la ubicación del agricultor no se escribe en el log.
        logger.warning("Ya coseché: no se supo a qué distancia está de su punto de entrega (%s)", type(error).__name__)
        return None


def _validar_ya_coseche(datos: YaCosecheDatos, plantilla: dict) -> None:
    _validar_unidad_de_la_cosecha(datos)
    _validar_unidad_de_la_plantilla(plantilla, datos.unidad_medida)
    # El producto se vende en cantidades enteras (Producto.stock): lo que se redondea a cero no se podría vender.
    if round(datos.cantidad_cosechada) < 1:
        raise HTTPException(status_code=422, detail="La cantidad tiene que ser de 1 o más.")
    # Estricta, por el día de Perú: aquí la fecha es lo único que dice cuánto lleva guardado el producto.
    hoy = (datetime.utcnow() + HORAS_PERU).date()
    if datos.fecha_cosecha > hoy:
        raise HTTPException(status_code=422, detail="La fecha de la cosecha no puede estar en el futuro.")
    if datos.fecha_cosecha < hoy - timedelta(days=COSECHA_PASADA_MAXIMA_DIAS):
        raise HTTPException(status_code=422, detail="Esa cosecha es de hace más de un año: no se puede registrar.")


def _repetir_ya_coseche(registro, datos: YaCosecheDatos, productor, db: Session) -> dict:
    """El mismo formulario otra vez, porque la respuesta anterior se perdió: no se registra de nuevo, se contesta con lo
    que ya quedó (y se termina lo que faltara: su bloque en la cadena)."""
    if not registro.solo_cosecha or str(registro.productor_id) != str(productor.id):
        # Ese id es de otro registro. No se dice de quién.
        raise HTTPException(status_code=409, detail="No se pudo registrar: cierra este formulario y vuelve a empezar.")
    es_la_misma = (
        str(registro.chacra_id) == str(datos.chacra_id) and registro.cultivo == datos.cultivo
        and registro.unidad_medida == datos.unidad_medida and registro.fecha_cosecha_real.date() == datos.fecha_cosecha
        and abs(float(registro.cantidad_cosechada) - datos.cantidad_cosechada) < 0.01
    )
    if not es_la_misma:
        raise HTTPException(status_code=409, detail=(
            f"Esto ya quedó registrado: {con_unidad(registro.cantidad_cosechada, registro.unidad_medida)} de {registro.cultivo}. "
            "Si quieres registrar otra cosecha, cierra este formulario y vuelve a empezar."))
    chacra = db.query(models.Chacra).filter(models.Chacra.id == registro.chacra_id).first()
    try:
        producto_id = _crear_producto_en_catalogo(registro, productor)  # ya existe: devuelve su id
    except HTTPException:
        # La cosecha se guardó con su producto (se crea antes de confirmarla): que Productos no conteste ahora no la deshace.
        producto_id = None
    return _respuesta_de_la_cosecha(registro, productor, chacra, producto_id, db)


@app.post("/productores/produccion/ya-coseche")
def registrar_cosecha_sin_siembra(
    datos: str = Form(...),
    archivo: UploadFile | None = File(None),
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("productor")),
    credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """«Ya coseché»: el agricultor cosechó sin haber registrado la siembra en ChakraShop. Queda «cosechado» de una vez,
    sin datos de siembra (no se inventan), con su foto obligatoria, y crea su borrador como cualquier cosecha. En la
    cadena empieza con cosecha_sin_siembra: la fecha es declarada y no hay evidencia de siembra.

    La foto y los datos (el campo «datos», en JSON: YaCosecheDatos) van en una sola petición: o queda todo, o nada."""
    cosecha = _leer_ya_coseche(datos)
    productor = _obtener_productor_del_token(usuario, db)
    anterior = db.query(models.RegistroProduccion).filter(models.RegistroProduccion.id == cosecha.id).first()
    if anterior:
        return _repetir_ya_coseche(anterior, cosecha, productor, db)

    chacra = _obtener_chacra_propia(str(cosecha.chacra_id), productor, db)
    plantilla = _plantilla_pedida(cosecha.plantilla, cosecha.cultivo)
    _validar_ya_coseche(cosecha, plantilla)
    dia = datetime(cosecha.fecha_cosecha.year, cosecha.fecha_cosecha.month, cosecha.fecha_cosecha.day)
    gastos = [_gasto_validado(plantilla, g, dia) for g in cosecha.gastos]
    if archivo is None:
        raise HTTPException(status_code=422, detail="Falta la foto: tómala donde tienes la cosecha.")
    _exigir_tipo_de_foto(archivo)
    datos_foto, tipo_foto = leer_imagen_validada(archivo)
    db.rollback()  # no se espera a Pedidos con la base tomada (todavía no se escribió nada)
    distancia_entrega = _distancia_al_punto_de_entrega(credenciales.credentials, cosecha.latitud, cosecha.longitud)

    registro = models.RegistroProduccion(
        id=cosecha.id, productor_id=productor.id, chacra_id=chacra.id, cultivo=cosecha.cultivo,
        plantilla=plantilla["clave"], tipo_produccion=plantilla["tipo"],
        unidad_medida=cosecha.unidad_medida, equivalencia_kg=cosecha.equivalencia_kg,
        cantidad_cosechada=cosecha.cantidad_cosechada, fecha_cosecha_real=dia,
        solo_cosecha=True, estado="cosechado",
        cosecha_latitud=cosecha.latitud, cosecha_longitud=cosecha.longitud,
        cosecha_distancia_km=_distancia_a_la_chacra(chacra, cosecha.latitud, cosecha.longitud),
        cosecha_distancia_entrega_km=distancia_entrega,
    )
    _poner_geocerca(registro, "cosecha", _geocerca_de(chacra, cosecha, db))
    db.add(registro)
    try:
        # Primero la fila: si el mismo formulario llega dos veces a la vez, la segunda espera aquí a que termine la primera.
        db.flush()
    except IntegrityError:
        db.rollback()
        anterior = db.query(models.RegistroProduccion).filter(models.RegistroProduccion.id == cosecha.id).first()
        if not anterior:
            raise
        return _repetir_ya_coseche(anterior, cosecha, productor, db)
    for g in gastos:
        db.add(models.GastoProduccion(registro_id=registro.id, **g))
    db.flush()
    _recalcular_costos(registro, db)
    _poner_foto_de_la_cosecha(registro, datos_foto, tipo_foto)
    # Como en completar_cosecha: el producto se crea ANTES de confirmar, y si falla no queda nada de lo de arriba.
    producto_id = _crear_producto_en_catalogo(registro, productor)
    db.commit()
    db.refresh(registro)
    return _respuesta_de_la_cosecha(registro, productor, chacra, producto_id, db)


@app.delete("/productores/produccion/{registro_id}")
def eliminar_registro_produccion(
    registro_id: str,
    db: Session = Depends(get_db),
    x_servicio_secreto: str = Header(None),
):
    if not secreto_de_servicio_valido(x_servicio_secreto, QA_LIMPIEZA_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    registro = db.query(models.RegistroProduccion).filter(
        models.RegistroProduccion.id == registro_id
    ).first()
    if not registro:
        raise HTTPException(status_code=404, detail="Registro de producción no encontrado")

    # Solo para limpiar datos de prueba (el agricultor no borra siembras: las anula). Lo que cuelga del registro va
    # primero: sin esto, una siembra con gastos anotados hacía fallar el borrado con un 500 por la clave foránea.
    db.query(models.GastoProduccion).filter(models.GastoProduccion.registro_id == registro.id).delete()
    db.query(models.HistorialVerificacionCosecha).filter(
        models.HistorialVerificacionCosecha.registro_produccion_id == registro.id
    ).delete()
    db.delete(registro)
    db.commit()
    return {"mensaje": "Registro de producción eliminado"}


# ============ Etapas y gastos de cada alimento (ver plantillas_produccion.py) ============
NOMBRES_UNIDAD = {"kg": "kilos", "unidad": "unidades", "litro": "litros", "saco": "sacos", "arroba": "arrobas"}


def _validar_unidad_de_la_plantilla(plantilla: dict, unidad_medida: str) -> None:
    """Un alimento conocido solo se mide en sus unidades (H1 de la validación del 2026-10-13: la papa no va por
    unidades). Sin alimento reconocido no se restringe."""
    permitidas = plantillas.unidades_cosecha(plantilla.get("clave"))
    if permitidas and unidad_medida not in permitidas:
        nombre = (plantilla.get("nombre") or "Este cultivo").lower()
        venta = " o ".join(NOMBRES_UNIDAD.get(u, u) for u in plantillas.unidades_venta(plantilla["clave"]))
        raise HTTPException(status_code=422, detail=f"La cosecha de {nombre} se mide en {' o '.join(NOMBRES_UNIDAD[u] for u in permitidas)} "
                                                    f"(se vende por {venta}).")


def _plantilla_pedida(clave: str | None, cultivo: str) -> dict:
    """La plantilla que eligió la pantalla (si existe) o la que se reconoce por el nombre del cultivo."""
    return plantillas.plantilla_por_clave(clave) or plantillas.plantilla_para(cultivo)


def _gasto_validado(plantilla: dict, gasto: GastoDatos, fecha_por_defecto: datetime) -> dict:
    etapas = {e["clave"] for e in plantilla["etapas"]}
    if gasto.etapa not in etapas:
        raise HTTPException(status_code=422, detail=f"La etapa \"{gasto.etapa}\" no es de {plantilla['nombre'] or 'este cultivo'}.")
    if gasto.rubro not in plantillas.RUBROS:
        raise HTTPException(status_code=422, detail=f"No conocemos el gasto \"{gasto.rubro}\".")
    cantidad, unidad = gasto.cantidad, (gasto.unidad or "").strip() or None
    # Los días se guardan con 2 decimales (columna NUMERIC(6, 2)): 0.001 queda en 0 y no es un día de trabajo.
    dias = round(gasto.dias, 2) if gasto.dias is not None else None
    if gasto.peones is not None or dias is not None:
        if gasto.rubro != "mano_obra":
            raise HTTPException(status_code=422, detail="Los peones y los días van solo en la mano de obra.")
        if not gasto.peones or not dias:
            raise HTTPException(status_code=422, detail="En la mano de obra escribe cuántos peones trabajaron y cuántos días (medio día = 0,5).")
        if gasto.precio_unitario is None:
            raise HTTPException(status_code=422, detail="Escribe cuánto le pagaste a cada peón por día.")
        cantidad, unidad = round(gasto.peones * dias, 2), "jornal"
    if cantidad is not None and gasto.precio_unitario is not None:
        monto = round(cantidad * gasto.precio_unitario, 2)
    elif gasto.monto is not None:
        monto = round(gasto.monto, 2)
    else:
        raise HTTPException(status_code=422, detail="Escribe cuánto gastaste, o la cantidad y el precio de cada uno.")
    if monto <= 0:
        raise HTTPException(status_code=422, detail="El gasto tiene que ser mayor a cero.")
    if monto > 9_999_999.99:
        raise HTTPException(status_code=422, detail="Ese gasto es demasiado grande: revisa la cantidad y el precio.")
    descripcion = " ".join((gasto.descripcion or "").split()) or None
    return {"etapa": gasto.etapa, "rubro": gasto.rubro, "descripcion": descripcion, "cantidad": cantidad,
            "unidad": unidad, "precio_unitario": gasto.precio_unitario, "monto": monto,
            "peones": gasto.peones, "dias": dias, "fecha": gasto.fecha or fecha_por_defecto}


def _gastos_de_antes(plantilla: dict, fecha: datetime, semilla=0, insumos=0, mano_obra=None) -> list[dict]:
    """Los montos sueltos que manda una pantalla de antes (semillas, insumos, mano de obra), como gastos de su etapa:
    las semillas en la etapa de inicio que lleva semilla (la siembra), los insumos en la que lleva abono, y la mano de
    obra en la primera etapa final."""
    inicios = [e for e in plantilla["etapas"] if e["momento"] == "inicio"] or plantilla["etapas"][:1]
    de_semilla = next((e for e in inicios if "semilla" in e["rubros"]), inicios[0])
    de_insumos = next((e for e in inicios if "abono" in e["rubros"]), de_semilla)
    final = next((e for e in plantilla["etapas"] if e["momento"] == "final"), plantilla["etapas"][-1])
    salida = []
    if semilla:
        salida.append({"etapa": de_semilla["clave"], "rubro": "semilla", "descripcion": "Semillas", "monto": round(semilla, 2), "fecha": fecha})
    if insumos:
        rubro = "abono" if "abono" in de_insumos["rubros"] else de_insumos["rubros"][0]
        salida.append({"etapa": de_insumos["clave"], "rubro": rubro, "descripcion": "Insumos", "monto": round(insumos, 2), "fecha": fecha})
    if mano_obra:
        salida.append({"etapa": final["clave"], "rubro": "mano_obra", "descripcion": "Mano de obra", "monto": round(mano_obra, 2), "fecha": fecha})
    return salida


def _recalcular_costos(registro, db: Session) -> None:
    """Con plantilla, las 3 columnas de siempre son la suma de sus gastos por rubro (la ganancia y los gráficos de la
    Gestión Económica las siguen usando)."""
    sumas = {"costo_semillas": 0.0, "costo_insumos": 0.0, "costo_mano_obra": 0.0}
    for g in db.query(models.GastoProduccion).filter(models.GastoProduccion.registro_id == registro.id).all():
        sumas[plantillas.columna_de(g.rubro)] += float(g.monto)
    for columna, valor in sumas.items():
        setattr(registro, columna, round(valor, 2))


def _gasto_salida(g) -> dict:
    return {"id": str(g.id), "etapa": g.etapa, "rubro": g.rubro, "descripcion": g.descripcion,
            "cantidad": float(g.cantidad) if g.cantidad is not None else None, "unidad": g.unidad,
            "precio_unitario": float(g.precio_unitario) if g.precio_unitario is not None else None,
            "monto": float(g.monto), "peones": g.peones, "dias": float(g.dias) if g.dias is not None else None,
            "fecha": g.fecha}


def _resumen_plantilla(registro, db: Session) -> dict:
    """Para la tarjeta: cómo se obtiene el alimento y cuánto lleva gastado en cada etapa (sin el detalle)."""
    plantilla = plantillas.plantilla_por_clave(registro.plantilla)
    if not plantilla:
        return {"plantilla": None, "tipo_produccion": None, "alimento": None, "gastos_por_etapa": None}
    totales = {}
    for g in db.query(models.GastoProduccion).filter(models.GastoProduccion.registro_id == registro.id).all():
        t = totales.setdefault(g.etapa, [0.0, 0])
        t[0] += float(g.monto)
        t[1] += 1
    etapas = [{"clave": e["clave"], "nombre": e["nombre"], "momento": e["momento"],
               "total": round(totales.get(e["clave"], [0.0])[0], 2), "gastos": totales.get(e["clave"], [0.0, 0])[1]}
              for e in plantilla["etapas"]]
    claves = {e["clave"] for e in plantilla["etapas"]}
    otras = [v for k, v in totales.items() if k not in claves]  # etapas de un cultivo anterior (se corrigió el cultivo)
    if otras:
        etapas.append({"clave": "otras", "nombre": "Otras etapas", "momento": "cuidado",
                       "total": round(sum(v[0] for v in otras), 2), "gastos": sum(v[1] for v in otras)})
    return {"plantilla": plantilla["clave"], "tipo_produccion": plantilla["tipo"], "alimento": plantilla["nombre"],
            "gastos_por_etapa": etapas}


def _detalle_gastos(registro, db: Session) -> dict:
    gastos = (db.query(models.GastoProduccion).filter(models.GastoProduccion.registro_id == registro.id)
              .order_by(models.GastoProduccion.fecha, models.GastoProduccion.fecha_registro).all())
    resumen = _resumen_plantilla(registro, db)
    return {**resumen, "etapas": (plantillas.plantilla_por_clave(registro.plantilla) or {}).get("etapas", []),
            "gastos": [_gasto_salida(g) for g in gastos], "total": round(sum(float(g.monto) for g in gastos), 2),
            "costo_semillas": float(registro.costo_semillas or 0), "costo_insumos": float(registro.costo_insumos or 0),
            "costo_mano_obra": float(registro.costo_mano_obra or 0)}


def _registro_propio_con_etapas(registro_id, productor, db: Session, para_cambiar: bool):
    registro = db.query(models.RegistroProduccion).filter(models.RegistroProduccion.id == registro_id).first()
    if not registro or registro.estado == "anulado":
        raise HTTPException(status_code=404, detail="Registro no encontrado")
    if str(registro.productor_id) != str(productor.id):
        raise HTTPException(status_code=403, detail="Este registro no te pertenece")
    if not registro.plantilla:
        raise HTTPException(status_code=409, detail="Este registro es de antes de las etapas: sus costos se corrigen con \"Corregir datos\".")
    if para_cambiar and registro.estado != "planificado":
        raise HTTPException(status_code=409, detail="Ya se cosechó: sus gastos quedaron cerrados.")
    return registro


@app.get("/plantillas")
def catalogo_de_plantillas():
    """Público: los tipos de producción, los rubros de gasto y las etapas de cada alimento."""
    return plantillas.catalogo()


@app.get("/plantillas/para")
def plantilla_para_un_nombre(nombre: str = Query(min_length=1, max_length=80)):
    """La plantilla que corresponde al nombre que escribió el agricultor ("Papa amarilla" → papa). Si no se reconoce,
    la genérica de cultivo de temporada (reconocido=false)."""
    clave = plantillas.clave_para(nombre)
    return {**plantillas.plantilla(clave or ""), "reconocido": clave is not None}


# Para el admin al recibir la cosecha en el almacén: dónde estaba el agricultor respecto de su chacra. response_model
# es la garantía de que no salen las coordenadas guardadas en el registro (siembra_latitud, cosecha_longitud...).
@app.get("/productores/produccion/{registro_id}/geocerca", response_model=GeocercaRegistro)
def geocerca_del_registro(
    registro_id: uuid.UUID,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("admin")),
):
    registro = db.query(models.RegistroProduccion).filter(models.RegistroProduccion.id == registro_id).first()
    if not registro:
        raise HTTPException(status_code=404, detail="Registro de producción no encontrado")
    chacra = db.query(models.Chacra).filter(models.Chacra.id == registro.chacra_id).first()
    return GeocercaRegistro(
        registro_id=registro.id, estado=registro.estado, solo_cosecha=bool(registro.solo_cosecha),
        chacra_codigo=chacra.codigo if chacra else None, chacra_nombre=chacra.nombre if chacra else None,
        radio_km=RADIO_CHACRA_KM, tolerancia_borde_m=contornos.TOLERANCIA_PUNTO_M,
        precision_maxima_m=contornos.PRECISION_MAXIMA_M,
        siembra=_geocerca_del_momento(registro, "siembra"), cosecha=_geocerca_del_momento(registro, "cosecha"),
    )


# Pública a propósito (la consume el detalle de producto, sin sesión): de qué chacra salió, sin decir dónde está.
# response_model=OrigenPublico es la garantía: aunque acá se devolviera la fila entera, solo salen sus campos.
@app.get("/productores/produccion/{registro_id}/origen", response_model=OrigenPublico)
def origen_publico(registro_id: uuid.UUID, db: Session = Depends(get_db)):
    registro = db.query(models.RegistroProduccion).filter(models.RegistroProduccion.id == registro_id).first()
    chacra = db.query(models.Chacra).filter(models.Chacra.id == registro.chacra_id).first() if registro else None
    if not chacra:
        raise HTTPException(status_code=404, detail="Registro de producción no encontrado")
    tiene_contorno = chacra.contorno is not None
    return OrigenPublico(
        chacra_codigo=chacra.codigo, chacra_nombre=chacra.nombre,
        area_m2=chacra.area_m2 if tiene_contorno else None, tiene_contorno=tiene_contorno,
        fecha_cosecha=registro.fecha_cosecha_real.date() if registro.fecha_cosecha_real else None,
        tipo_produccion=registro.tipo_produccion,
    )


@app.get("/productores/produccion/{registro_id}/gastos")
def gastos_de_un_registro(registro_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor"))):
    productor = _obtener_productor_del_token(usuario, db)
    registro = _registro_propio_con_etapas(registro_id, productor, db, para_cambiar=False)
    return _detalle_gastos(registro, db)


@app.post("/productores/produccion/{registro_id}/gastos")
def anotar_gasto(registro_id: uuid.UUID, datos: GastoDatos, db: Session = Depends(get_db),
                 usuario: dict = Depends(requiere_rol("productor"))):
    """Un gasto en una etapa, cuando ocurre (el deshierbo, el aporque, la fumigación...)."""
    productor = _obtener_productor_del_token(usuario, db)
    registro = _registro_propio_con_etapas(registro_id, productor, db, para_cambiar=True)
    gasto = _gasto_validado(plantillas.plantilla_por_clave(registro.plantilla), datos, datetime.utcnow())
    db.add(models.GastoProduccion(registro_id=registro.id, **gasto))
    db.flush()
    _recalcular_costos(registro, db)
    db.commit()
    return _detalle_gastos(registro, db)


def _gasto_propio(registro, gasto_id, db: Session):
    gasto = db.query(models.GastoProduccion).filter(models.GastoProduccion.id == gasto_id,
                                                    models.GastoProduccion.registro_id == registro.id).first()
    if not gasto:
        raise HTTPException(status_code=404, detail="Gasto no encontrado")
    return gasto


@app.put("/productores/produccion/{registro_id}/gastos/{gasto_id}")
def corregir_gasto(registro_id: uuid.UUID, gasto_id: uuid.UUID, datos: GastoDatos, db: Session = Depends(get_db),
                   usuario: dict = Depends(requiere_rol("productor"))):
    productor = _obtener_productor_del_token(usuario, db)
    registro = _registro_propio_con_etapas(registro_id, productor, db, para_cambiar=True)
    gasto = _gasto_propio(registro, gasto_id, db)
    for campo, valor in _gasto_validado(plantillas.plantilla_por_clave(registro.plantilla), datos, gasto.fecha).items():
        setattr(gasto, campo, valor)
    db.flush()
    _recalcular_costos(registro, db)
    db.commit()
    return _detalle_gastos(registro, db)


@app.delete("/productores/produccion/{registro_id}/gastos/{gasto_id}")
def borrar_gasto(registro_id: uuid.UUID, gasto_id: uuid.UUID, db: Session = Depends(get_db),
                 usuario: dict = Depends(requiere_rol("productor"))):
    productor = _obtener_productor_del_token(usuario, db)
    registro = _registro_propio_con_etapas(registro_id, productor, db, para_cambiar=True)
    db.delete(_gasto_propio(registro, gasto_id, db))
    db.flush()
    _recalcular_costos(registro, db)
    db.commit()
    return _detalle_gastos(registro, db)



# ============ ¿Qué me conviene sembrar? (ver recomendacion_siembra.py) ============
def _clave_de(registro_o_nombre) -> str | None:
    if isinstance(registro_o_nombre, str):
        return plantillas.clave_para(registro_o_nombre)
    return registro_o_nombre.plantilla if registro_o_nombre.plantilla in plantillas.ALIMENTOS else plantillas.clave_para(registro_o_nombre.cultivo)


def _kg_cosechados(r) -> float | None:
    if r.cantidad_cosechada is None:
        return None
    if r.unidad_medida == "kg":
        return float(r.cantidad_cosechada)
    return float(r.cantidad_cosechada) * float(r.equivalencia_kg) if r.equivalencia_kg else None


def _sumas_de_costos(registros) -> dict:
    """{clave: [soles, kilos, cosechas, {productores}]} de las cosechas con gastos anotados."""
    sumas = {}
    for r in registros:
        clave, kg = _clave_de(r), _kg_cosechados(r)
        costo = float(r.costo_semillas or 0) + float(r.costo_insumos or 0) + float(r.costo_mano_obra or 0)
        if not clave or not kg or costo <= 0:
            continue
        s = sumas.setdefault(clave, [0.0, 0.0, 0, set()])
        s[0] += costo
        s[1] += kg
        s[2] += 1
        s[3].add(str(r.productor_id))
    return sumas


def _costos_por_kg(registros) -> dict:
    """{clave: S/ por kg} de cosechas con gastos anotados (suma de costos / suma de kilos). Sin muestra mínima: es para
    las cosechas del propio agricultor, que son sus gastos y no una muestra del mercado."""
    return {k: v[0] / v[1] for k, v in _sumas_de_costos(registros).items() if v[1]}


def _costos_de_otros(registros) -> tuple[dict, dict]:
    """El costo por kg de las cosechas de OTROS agricultores, solo con muestra suficiente (ver recomendacion_siembra):
    ({clave: S/ por kg}, {clave: {"cosechas", "productores"}} de los que no alcanzan)."""
    suficientes, escasos = {}, {}
    for clave, (soles, kilos, cosechas, productores) in _sumas_de_costos(registros).items():
        if not kilos:
            continue
        if recomendacion_siembra.muestra_suficiente(cosechas, len(productores)):
            suficientes[clave] = soles / kilos
        else:
            escasos[clave] = {"cosechas": cosechas, "productores": len(productores)}
    return suficientes, escasos


def _mercado(token: str) -> tuple[dict, bool]:
    try:
        resp = httpx.get(f"{PEDIDOS_URL}/ventas/mercado", params={"meses": 6}, headers={"Authorization": f"Bearer {token}"}, timeout=8)
        resp.raise_for_status()
    except Exception:
        logger.warning("Qué sembrar: Pedidos no respondió las ventas del mercado", exc_info=True)
        return {}, False
    salida = {}
    for p in resp.json()["productos"]:
        clave = _clave_de(p["nombre"])
        if not clave:
            continue
        m = salida.setdefault(clave, {"kg": 0.0, "soles": 0.0, "soles_con_kg": 0.0, "kg_por_mes": [0.0] * len(p["kg_por_mes"]),
                                      "ventas": 0, "vendedores": set()})
        m["kg"] += p["kg"]
        m["soles"] += p["soles"]
        m["soles_con_kg"] += p.get("soles_con_kg", p["soles"])
        m["kg_por_mes"] = [a + b for a, b in zip(m["kg_por_mes"], p["kg_por_mes"])]
        # La muestra: los pedidos en que se vendió cada nombre (un pedido con dos variedades cuenta por las dos) y los
        # productores distintos entre todos los nombres del alimento (números anónimos de Pedidos, no ids).
        m["ventas"] += p.get("pedidos", 0)
        m["vendedores"] |= set(p.get("vendedores", []))
    for m in salida.values():
        m["productores"] = len(m.pop("vendedores"))
    return salida, True


def _catalogo_por_alimento() -> dict:
    try:
        resp = httpx.get(f"{PRODUCTOS_URL}/productos", timeout=8)
        resp.raise_for_status()
    except Exception:
        logger.warning("Qué sembrar: Productos no respondió el catálogo", exc_info=True)
        return {}
    # El precio, como el precio de referencia de Productos: solo con los productos de los últimos días (el stock sí
    # cuenta entero: es lo que hay hoy en el catálogo). Si alcanza la muestra mínima lo decide recomendar().
    desde = datetime.utcnow() - timedelta(days=recomendacion_siembra.DIAS_CATALOGO)

    def reciente(fecha) -> bool:
        try:
            return datetime.fromisoformat(str(fecha)[:19]) >= desde
        except ValueError:
            return False  # sin fecha legible no se puede decir que sea reciente

    grupos = {}
    for p in resp.json():
        clave = _clave_de(p.get("nombre") or "")
        if not clave or p.get("unidad_medida") != "kg" or not p.get("precio"):
            continue
        g = grupos.setdefault(clave, {"precios": [], "stock_kg": 0.0, "productores": set()})
        g["stock_kg"] += float(p.get("stock") or 0)
        if reciente(p.get("fecha_publicacion")):
            g["precios"].append(float(p["precio"]))
            g["productores"].add(str(p.get("productor_id")))
    return {k: {"precio_kg": sum(g["precios"]) / len(g["precios"]) if g["precios"] else None, "stock_kg": g["stock_kg"],
                "productos": len(g["precios"]), "productores": len(g["productores"])} for k, g in grupos.items()}


@app.get("/que-sembrar")
def que_me_conviene_sembrar(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor")),
                            credenciales: HTTPAuthorizationCredentials = Depends(security)):
    """El ranking de cultivos para sembrar ahora, con lo que se vende, a cuánto, cuánto cuesta producirlo, cuánto tarda y
    cuántos otros agricultores cosechan en la misma fecha. Sin rutas bajo /productores/ (chocaría con /productores/{id})."""
    productor = _obtener_productor_del_token(usuario, db)
    hoy = datetime.utcnow()
    mercado, ventas_ok = _mercado(credenciales.credentials)
    planificadas = {}
    for r in (db.query(models.RegistroProduccion)
              .filter(models.RegistroProduccion.estado == "planificado", models.RegistroProduccion.productor_id != productor.id,
                      models.RegistroProduccion.fecha_cosecha_estimada >= hoy - timedelta(days=30)).all()):
        clave = _clave_de(r)
        if clave:
            planificadas.setdefault(clave, []).append(r.fecha_cosecha_estimada)
    # Las de «Ya coseché» no cuentan: sin la siembra, sus gastos (si los hay) no son lo que cuesta producir un kilo.
    cosechados = (db.query(models.RegistroProduccion)
                  .filter(models.RegistroProduccion.estado.in_(("cosechado", "aprobado")),
                          models.RegistroProduccion.solo_cosecha.isnot(True)).all())
    costos_de_otros, costos_escasos = _costos_de_otros([r for r in cosechados if str(r.productor_id) != str(productor.id)])
    resultado = recomendacion_siembra.recomendar(
        mercado, _catalogo_por_alimento(), planificadas,
        _costos_por_kg([r for r in cosechados if str(r.productor_id) == str(productor.id)]),
        costos_de_otros, hoy, costos_escasos)
    return {**resultado, "generado": hoy, "ventas_disponibles": ventas_ok,
            "consejo": recomendacion_siembra.consejo(resultado["recomendaciones"], str(productor.id)),
            "referencias": [{"cultivo": plantillas.ALIMENTOS[k][0], "fuente": v["fuente"]} for k, v in recomendacion_siembra.REFERENCIAS.items()]}
