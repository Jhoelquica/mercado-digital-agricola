from comun.logging import configurar_logging

configurar_logging()  # lo primero: lo que se registre al importar lo demás ya sale con hora, nivel y nombre del logger

from prometheus_fastapi_instrumentator import Instrumentator
import logging
import os
import sys
import random
import re
import math
import threading
import time
from decimal import Decimal
from typing import Annotated, Literal
import uuid
from datetime import datetime
import httpx
from fastapi import FastAPI, Depends, HTTPException, Header, Query
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import or_
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from pydantic import BaseModel, Field, field_validator
from eventos import EXCHANGE as EXCHANGE_DE_EVENTOS, registrar_evento
from comun.auth import verificar_token
from comun.auth import secreto_de_servicio_valido
from rabbitmq_consumer import lanzar_consumidor_en_hilo
from comun.auth import verificar_token, requiere_rol, security

from comun.database import Base, engine, SessionLocal, get_db
from comun import bandeja_salida, inbox
from comun.migraciones import agregar_columnas_faltantes
from migraciones import asegurar_indice_de_pedidos_directos, asegurar_un_pendiente_por_comprador
import entregas
import models
import reniec
import ventas
from tarifas import (RECARGO_ENVIO_POR_KG_EXTRA, calcular_costo_envio, calcular_distancia_km,
                     calcular_recargo_por_peso, dentro_de_ayacucho)
from sqlalchemy import func, text
from fastapi.encoders import jsonable_encoder

logger = logging.getLogger("pedidos")

Base.metadata.create_all(bind=engine)
agregar_columnas_faltantes(engine, Base)
asegurar_un_pendiente_por_comprador(engine)  # un solo pedido sin pagar por comprador (el índice, en una base de antes)
asegurar_indice_de_pedidos_directos(engine)  # después de las columnas: usa productor_id
inbox.asegurar_indice_de_fecha(engine)  # el de eventos_procesados, en una tabla de antes
bandeja_salida.asegurar_esquema(engine, EXCHANGE_DE_EVENTOS)  # la bandeja de antes: le faltan secuencia y exchange

app = FastAPI()

Instrumentator().instrument(app).expose(app)

# evento de aranque
@app.on_event("startup")
def iniciar():
    lanzar_consumidor_en_hilo()
    inbox.lanzar_limpieza_en_hilo()  # borra las marcas de eventos_procesados viejas, cada hora
    bandeja_salida.lanzar_relevo_en_hilo()  # el único que publica: lo que dejó registrar_evento, en orden

CLAVE_ALMACEN = "almacen_ubicacion"
# Aproximación del Mercado Nery García Zárate, en Ayacucho — valor inicial hasta que el Admin lo
# cambie desde PATCH /configuracion/almacen. Sembrado una sola vez al arrancar (ver
# sembrar_configuracion_almacen); un cambio posterior por el Admin nunca se pisa con esto.
ALMACEN_LATITUD_DEFAULT = -13.1553
ALMACEN_LONGITUD_DEFAULT = -74.2287

@app.on_event("startup")
def sembrar_configuracion_almacen():
    db = SessionLocal()
    try:
        # Idempotente por existencia de la clave, no por sus valores — así un cambio hecho por el
        # Admin en un arranque anterior nunca se pisa en el siguiente restart.
        ya_existe = db.query(models.ConfiguracionSistema).filter(
            models.ConfiguracionSistema.clave == CLAVE_ALMACEN
        ).first()
        if ya_existe:
            return

        nueva = models.ConfiguracionSistema(
            clave=CLAVE_ALMACEN,
            valor_latitud=ALMACEN_LATITUD_DEFAULT,
            valor_longitud=ALMACEN_LONGITUD_DEFAULT,
        )
        db.add(nueva)
        try:
            db.commit()
        except IntegrityError:
            # Mismo caso de carrera que sembrar_admin_inicial en usuarios/main.py: con varias
            # réplicas arrancando a la vez sobre una BD recién creada, más de una puede pasar el
            # chequeo "no existe" antes de que cualquiera haga commit — el UNIQUE en clave deja
            # pasar solo a la primera, las demás ceden la siembra sin romper el arranque del pod.
            db.rollback()
    finally:
        db.close()

CLAVE_UMBRAL_PEDIDO_GRANDE = "umbral_pedido_grande_kg"
# Aproximación del peso de un saco chico — valor inicial hasta que el Admin lo cambie desde
# PATCH /configuracion/umbral-pedido-grande. Mismo criterio de siembra que el almacén: una sola
# vez al arrancar, un cambio posterior del Admin nunca se pisa.
UMBRAL_PEDIDO_GRANDE_KG_DEFAULT = 25.0

@app.on_event("startup")
def sembrar_configuracion_umbral_pedido_grande():
    db = SessionLocal()
    try:
        ya_existe = db.query(models.ConfiguracionSistema).filter(
            models.ConfiguracionSistema.clave == CLAVE_UMBRAL_PEDIDO_GRANDE
        ).first()
        if ya_existe:
            return

        nueva = models.ConfiguracionSistema(
            clave=CLAVE_UMBRAL_PEDIDO_GRANDE,
            valor_numerico=UMBRAL_PEDIDO_GRANDE_KG_DEFAULT,
        )
        db.add(nueva)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
    finally:
        db.close()

CLAVE_AGENCIA_DESPACHO = "agencia_despacho_ubicacion"
# Dónde deja el repartidor los pedidos que van por agencia de carga: las agencias (Shalom, Marvisur...) están junto al
# Terminal Terrestre Libertadores de América, en Huamanga. Coordenadas APROXIMADAS: el admin las corrige desde
# PATCH /configuracion/agencia-despacho. Misma siembra que el almacén: una sola vez, nunca pisa un cambio del admin.
AGENCIA_DESPACHO_LATITUD_DEFAULT = -13.1460
AGENCIA_DESPACHO_LONGITUD_DEFAULT = -74.2190

@app.on_event("startup")
def sembrar_agencia_de_despacho():
    db = SessionLocal()
    try:
        if db.query(models.ConfiguracionSistema).filter(models.ConfiguracionSistema.clave == CLAVE_AGENCIA_DESPACHO).first():
            return
        db.add(models.ConfiguracionSistema(clave=CLAVE_AGENCIA_DESPACHO, valor_latitud=AGENCIA_DESPACHO_LATITUD_DEFAULT,
                                           valor_longitud=AGENCIA_DESPACHO_LONGITUD_DEFAULT))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
    finally:
        db.close()

# Lima, para empezar (valores DE EJEMPLO que el admin edita: el flete por kg de la agencia hay que confirmarlo con la
# agencia, y el precio por saco del camión sale del informe de rentabilidad). Solo si todavía no hay ningún destino.
DESTINO_INICIAL = {
    "ciudad": "Lima", "departamento": "Lima", "latitud": -12.0464, "longitud": -77.0428, "radio_km": 40,
    "agencia_disponible": True, "agencia_nombre": "Shalom", "agencia_flete_kg": 0.50, "agencia_dias": 2,
    "camion_disponible": True, "camion_precio_saco": 38.00, "camion_minimo_sacos": 50, "camion_capacidad_sacos": 100,
    "camion_porcentaje_salida": 80, "camion_dias": 3,
    "nota": "Valores de ejemplo: confirma el flete con la agencia y el precio del camión con el transportista.",
}

@app.on_event("startup")
def sembrar_destinos_lejanos():
    db = SessionLocal()
    try:
        if db.query(models.DestinoLejano).first():
            return
        db.add(models.DestinoLejano(**DESTINO_INICIAL))
        db.commit()
    except IntegrityError:
        db.rollback()
    finally:
        db.close()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

PRODUCTOS_URL = os.getenv("PRODUCTOS_URL", "http://localhost:8002")
TRANSPORTE_URL = os.getenv("TRANSPORTE_URL", "http://localhost:8004")
PAGOS_URL = os.getenv("PAGOS_URL", "http://localhost:8007")
# "Mis ventas" y el perfil de entrega: quién es el agricultor con sesión.
PRODUCTORES_URL = os.getenv("PRODUCTORES_URL", "http://localhost:8001")
# Sin fallback hardcodeado a propósito (ver mismo comentario en usuarios/main.py).
PEDIDOS_A_PRODUCTOS_SECRETO = os.getenv("PEDIDOS_A_PRODUCTOS_SECRETO") or sys.exit("Falta la variable de entorno PEDIDOS_A_PRODUCTOS_SECRETO: el servicio no arranca sin ella.")  # para llamar a descontar_stock en Productos
QA_LIMPIEZA_SECRETO = os.getenv("QA_LIMPIEZA_SECRETO") or sys.exit("Falta la variable de entorno QA_LIMPIEZA_SECRETO: el servicio no arranca sin ella.")  # eliminar_pedido (DELETE de limpieza QA)
# Pagos -> Pedidos: /pedidos/interno/{id}/para-cobrar (Pagos crea el pago al cobrar si pedido_creado no llegó).
PAGOS_A_PEDIDOS_SECRETO = os.getenv("PAGOS_A_PEDIDOS_SECRETO") or sys.exit("Falta la variable de entorno PAGOS_A_PEDIDOS_SECRETO: el servicio no arranca sin ella.")
TRANSPORTE_A_PEDIDOS_SECRETO = os.getenv("TRANSPORTE_A_PEDIDOS_SECRETO") or sys.exit("Falta la variable de entorno TRANSPORTE_A_PEDIDOS_SECRETO: el servicio no arranca sin ella.")  # obtener_pedido_interno (lo llama Transporte)

MONTO_MINIMO_PEDIDO = 30.00  # soles, sobre el subtotal (precio × cantidad de cada item, sin envío)

# Validación fail-fast: el destino de entrega debe caer dentro de la región de Ayacucho. La usan
# crear_pedido y la cotización del envío, para que ambas rechacen exactamente lo mismo.
def validar_destino_en_region(latitud: float, longitud: float):
    if not dentro_de_ayacucho(latitud, longitud):
        raise HTTPException(
            status_code=400,
            detail="El destino del pedido debe estar dentro de la región de Ayacucho.",
        )

# Distancia y costo de envío desde la ubicación ACTUAL del almacén (nunca hardcodeada: un cambio del
# Admin en /configuracion/almacen afecta a los pedidos nuevos sin tocar código). Es la única
# fuente del costo: la usan crear_pedido (que lo guarda) y la cotización (que lo muestra antes de
# pagar), así que lo que ve el comprador es siempre lo que se le cobra.
def calcular_envio_a_destino(db: Session, latitud: float, longitud: float):
    almacen = db.query(models.ConfiguracionSistema).filter(
        models.ConfiguracionSistema.clave == CLAVE_ALMACEN
    ).first()
    if not almacen:
        # No debería pasar nunca en la práctica (sembrar_configuracion_almacen corre al arrancar
        # cada réplica), pero sin esto se devolvería/guardaría un costo de envío inventado.
        raise HTTPException(status_code=503, detail="No se pudo calcular el costo de envío: falta la configuración del almacén")

    distancia_km = calcular_distancia_km(almacen.valor_latitud, almacen.valor_longitud, latitud, longitud)
    return distancia_km, calcular_costo_envio(distancia_km)

def _peso_total(items_validados):
    """Peso total del pedido: null si CUALQUIER línea tiene peso desconocido — no se aproxima ni se ignora la línea
    faltante, porque no podemos afirmar un total si falta un dato."""
    pesos = [peso_kg for _, _, _, _, peso_kg in items_validados]
    return sum(pesos) if all(p is not None for p in pesos) else None

def _umbral_pedido_grande_kg(db: Session) -> float:
    """Mismo criterio que el almacén: el umbral se lee de ConfiguracionSistema (nunca hardcodeado), así un cambio del
    Admin en /configuracion/umbral-pedido-grande afecta a los pedidos nuevos sin tocar código."""
    umbral_config = db.query(models.ConfiguracionSistema).filter(
        models.ConfiguracionSistema.clave == CLAVE_UMBRAL_PEDIDO_GRANDE
    ).first()
    if not umbral_config:
        # No debería pasar nunca en la práctica (sembrar_configuracion_umbral_pedido_grande corre al arrancar cada
        # réplica), pero sin esto un pedido se crearía con un criterio de vehículo grande inventado.
        raise HTTPException(status_code=503, detail="No se pudo determinar el umbral de pedido grande: falta la configuración")
    return umbral_config.valor_numerico

# ---- Compradores lejanos (decisiones del usuario, 2026-10-03) ----
KG_POR_SACO = 50
PORCENTAJE_ADELANTO_CAMION = 70  # se paga al pedir; el resto al llegar, antes de descargar
MODALIDADES_LEJANAS = ("agencia", "camion")

def destino_lejano_para(db: Session, latitud: float, longitud: float):
    """None si el punto está en Ayacucho (reparto local); si no, el destino lejano ACTIVO más cercano que lo cubre (dentro
    de su radio). Fuera de todo, 400 con la lista de ciudades a las que sí se llega."""
    if dentro_de_ayacucho(latitud, longitud):
        return None
    activos = db.query(models.DestinoLejano).filter(models.DestinoLejano.activo.is_(True)).all()
    todas = [(calcular_distancia_km(d.latitud, d.longitud, latitud, longitud), d) for d in activos]
    cerca = [(km, d) for km, d in todas if km <= d.radio_km]
    if not cerca:
        ciudades = ", ".join(sorted(d.ciudad for d in activos))
        # El límite de cada ciudad es su radio (validación con usuarios del 2026-10-14, C06: "un rango límite de
        # entrega"): se dice a cuánto quedó el punto de la más cercana y hasta dónde se llega.
        limite = " Tu punto de entrega no está cerca de ninguna de esas ciudades."
        if todas:
            km, d = min(todas, key=lambda par: par[0])
            limite = f" Tu punto está a {round(km)} km de {d.ciudad}, y ahí entregamos hasta {round(d.radio_km)} km del centro."
        raise HTTPException(
            status_code=400,
            detail=f"Por ahora entregamos en la región de Ayacucho{' y en ' + ciudades if ciudades else ''}.{limite}",
        )
    return min(cerca, key=lambda par: par[0])[1]

def _agencia_de_despacho(db: Session):
    config = db.query(models.ConfiguracionSistema).filter(models.ConfiguracionSistema.clave == CLAVE_AGENCIA_DESPACHO).first()
    if not config:
        raise HTTPException(status_code=503, detail="Falta la configuración de la agencia de despacho")
    return config

def opcion_agencia(db: Session, destino, peso_total_kg, umbral_kg) -> dict | None:
    """Por agencia: se cobra el tramo local almacén -> agencia en Huamanga (con el recargo por peso, como cualquier envío
    local); el flete de la agencia lo paga el comprador al recoger y aquí solo se estima."""
    if not destino.agencia_disponible:
        return None
    almacen = db.query(models.ConfiguracionSistema).filter(models.ConfiguracionSistema.clave == CLAVE_ALMACEN).first()
    agencia = _agencia_de_despacho(db)
    tramo_km = calcular_distancia_km(almacen.valor_latitud, almacen.valor_longitud, agencia.valor_latitud, agencia.valor_longitud)
    recargo = calcular_recargo_por_peso(peso_total_kg, umbral_kg)
    flete_kg = float(destino.agencia_flete_kg) if destino.agencia_flete_kg is not None else None
    return {
        "agencia": destino.agencia_nombre,
        "direccion": destino.agencia_direccion,
        "dias": destino.agencia_dias,
        "costo_envio": round(calcular_costo_envio(tramo_km) + recargo, 2),
        "recargo_envio_peso": recargo,
        "flete_kg": flete_kg,
        "flete_destino_estimado": round(peso_total_kg * flete_kg, 2) if peso_total_kg is not None and flete_kg is not None else None,
        "motivo_no_disponible": None,
    }

def opcion_camion(destino, subtotal: float, peso_total_kg) -> dict | None:
    """Camión compartido: precio por saco (de 50 kg), mínimo por comprador, y sale cuando junta el porcentaje de su
    capacidad. Se paga un adelanto al pedir y el resto al llegar."""
    if not destino.camion_disponible or destino.camion_precio_saco is None:
        return None
    precio = float(destino.camion_precio_saco)
    sacos = math.ceil(peso_total_kg / KG_POR_SACO) if peso_total_kg else None
    motivo = None
    if sacos is None:
        motivo = "Para el camión necesitamos saber el peso: hay productos de este carrito sin peso conocido."
    elif sacos < destino.camion_minimo_sacos:
        motivo = (f"El camión lleva desde {destino.camion_minimo_sacos} sacos de {KG_POR_SACO} kg por comprador "
                  f"({destino.camion_minimo_sacos * KG_POR_SACO} kg) y este pedido es de {sacos}.")
    elif sacos > destino.camion_capacidad_sacos:
        motivo = (f"Este pedido ({sacos} sacos) no entra en un solo camión (hasta {destino.camion_capacidad_sacos} sacos): "
                  "divídelo en dos pedidos o escríbenos.")
    costo = round(sacos * precio, 2) if sacos else None
    total = round(subtotal + costo, 2) if costo is not None else None
    adelanto = round(total * PORCENTAJE_ADELANTO_CAMION / 100, 2) if total is not None else None
    return {
        "sacos": sacos,
        "precio_saco": precio,
        "minimo_sacos": destino.camion_minimo_sacos,
        "capacidad_sacos": destino.camion_capacidad_sacos,
        "porcentaje_salida": destino.camion_porcentaje_salida,
        "sacos_para_salir": math.ceil(destino.camion_capacidad_sacos * destino.camion_porcentaje_salida / 100),
        "dias": destino.camion_dias,
        "costo_envio": costo,
        "porcentaje_adelanto": PORCENTAJE_ADELANTO_CAMION,
        "adelanto": adelanto,
        "saldo": round(total - adelanto, 2) if total is not None else None,
        "motivo_no_disponible": motivo,
    }

def destino_publico(destino) -> dict:
    return {
        "id": destino.id, "ciudad": destino.ciudad, "departamento": destino.departamento,
        "latitud": destino.latitud, "longitud": destino.longitud, "radio_km": destino.radio_km, "nota": destino.nota,
        "agencia": {"nombre": destino.agencia_nombre, "direccion": destino.agencia_direccion,
                    "flete_kg": float(destino.agencia_flete_kg) if destino.agencia_flete_kg is not None else None,
                    "dias": destino.agencia_dias} if destino.agencia_disponible else None,
        "camion": {"precio_saco": float(destino.camion_precio_saco), "minimo_sacos": destino.camion_minimo_sacos,
                   "capacidad_sacos": destino.camion_capacidad_sacos, "porcentaje_salida": destino.camion_porcentaje_salida,
                   "sacos_para_salir": math.ceil(destino.camion_capacidad_sacos * destino.camion_porcentaje_salida / 100),
                   "dias": destino.camion_dias}
                  if destino.camion_disponible and destino.camion_precio_saco is not None else None,
    }

# ---- DNI de quien recibe, consultado en RENIEC (reniec.py) ----
CONSULTAS_DNI_POR_HORA = 10  # por comprador: el endpoint no debe servir para averiguar nombres de cualquier DNI
_consultas_dni = {}
_candado_dni = threading.Lock()

def _puede_consultar_dni(usuario_id: str) -> bool:
    ahora = time.monotonic()
    with _candado_dni:
        recientes = [t for t in _consultas_dni.get(usuario_id, []) if ahora - t < 3600]
        permitido = len(recientes) < CONSULTAS_DNI_POR_HORA
        _consultas_dni[usuario_id] = recientes + ([ahora] if permitido else [])
        return permitido

def nombre_en_reniec(dni: str) -> str:
    """El nombre oficial del DNI, o la HTTPException con el motivo (422 si RENIEC no lo tiene, 503 si no responde)."""
    if not (len(dni or "") == 8 and dni.isdigit()):
        raise HTTPException(status_code=422, detail="El DNI de quien recibe son 8 dígitos.")
    try:
        datos = reniec.consultar_dni(dni)
    except reniec.ReniecNoDisponible as error:
        logger.warning("No se pudo consultar el DNI en RENIEC (%s)", error)
        raise HTTPException(status_code=503, detail="No pudimos consultar RENIEC en este momento. Intenta en unos minutos.")
    if datos is None:
        raise HTTPException(status_code=422, detail=f"RENIEC no tiene registrado el DNI {dni}. Revisa que esté bien escrito.")
    return datos["nombre"]

def pedido_para(usuario: dict, pedido) -> dict:
    """El pedido como lo ve quien lo pide: el comprador ve el nombre de quien recibe ENMASCARADO (si no, crear pedidos
    serviría para averiguar el nombre de cualquier DNI); el admin y el repartidor del envío lo ven completo."""
    datos = jsonable_encoder(pedido)
    if datos.get("receptor_nombre") and usuario.get("rol") not in ("admin", "repartidor"):
        datos["receptor_nombre"] = reniec.nombre_para_confirmar(datos["receptor_nombre"])
    return datos

# Topes de un pedido. Sin límite inferior, una línea con cantidad negativa restaba dinero al total (el
# cargo se calcula sumando cantidad x precio) y "descontaba" stock al revés; con una segunda línea
# positiva para pasar el mínimo de compra, el pedido salía casi gratis y el stock del producto subía.
CANTIDAD_MAXIMA_POR_LINEA = 100_000
LINEAS_MAXIMAS_POR_PEDIDO = 50
NOMBRE_COMPRADOR_MAXIMO = 100


class ItemPedido(BaseModel):
    # UUID y no str: el valor se pega en la URL que se le pide a Productos, y un texto libre podía
    # colar rutas ("../") en esa petición.
    producto_id: uuid.UUID
    cantidad: int = Field(ge=1, le=CANTIDAD_MAXIMA_POR_LINEA)
    # None = unidad base del producto (comportamiento de siempre). Un valor (ej. "saco") busca esa
    # unidad dentro de producto["unidades_alternativas"] al validar (ver crear_pedido) — nunca se
    # acepta un precio del cliente, solo el nombre de la unidad; el precio siempre sale de
    # Productos.
    unidad: str | None = Field(default=None, max_length=30)

class PedidoCrear(BaseModel):
    comprador_nombre: str

    @field_validator("comprador_nombre")
    @classmethod
    def _nombre_valido(cls, valor: str) -> str:
        limpio = (valor or "").strip()
        if not limpio:
            raise ValueError("Indica el nombre de quien recibe el pedido")
        if "\x00" in limpio:
            raise ValueError("El nombre contiene caracteres no válidos")
        if len(limpio) > NOMBRE_COMPRADOR_MAXIMO:
            raise ValueError(f"El nombre no puede superar {NOMBRE_COMPRADOR_MAXIMO} caracteres")
        return limpio

    # Obligatorio: es el único canal para que el repartidor coordine la entrega con el
    # comprador (ver el bloque de contacto en Gestionar Envíos). Celular peruano: 9 dígitos
    # que empiezan con 9 — se normaliza (sin espacios) antes de guardarse.
    comprador_telefono: str

    @field_validator("comprador_telefono")
    @classmethod
    def _telefono_valido(cls, valor: str) -> str:
        limpio = re.sub(r"\s+", "", valor or "")
        if not re.fullmatch(r"9\d{8}", limpio):
            raise ValueError("El teléfono de contacto debe tener 9 dígitos y empezar con 9 (ej. 987654321)")
        return limpio

    destino_latitud: float
    destino_longitud: float
    items: list[ItemPedido] = Field(min_length=1, max_length=LINEAS_MAXIMAS_POR_PEDIDO)
    # Fuera de Ayacucho hay que elegir cómo llega (agencia o camión) y dar el DNI de quien recibe.
    modalidad_envio: Literal["local", "agencia", "camion"] = "local"
    receptor_dni: str | None = Field(default=None, max_length=12)
    # Del almacén, o directo del agricultor (lo entrega él). Un pedido es de un solo origen: se pagan por separado.
    origen: Literal["almacen", "directo"] = models.ORIGEN_ALMACEN

class DestinoLejanoDatos(BaseModel):
    ciudad: str = Field(min_length=2, max_length=80)
    departamento: str | None = Field(default=None, max_length=80)
    latitud: float = Field(ge=-18.5, le=0.2)    # dentro del Perú (aprox.)
    longitud: float = Field(ge=-81.5, le=-68.5)
    radio_km: float = Field(default=40, gt=0, le=200)
    activo: bool = True
    agencia_disponible: bool = True
    agencia_nombre: str | None = Field(default=None, max_length=80)
    agencia_direccion: str | None = Field(default=None, max_length=160)
    agencia_flete_kg: float | None = Field(default=None, ge=0, le=100)
    agencia_dias: int | None = Field(default=None, ge=0, le=60)
    camion_disponible: bool = True
    camion_precio_saco: float | None = Field(default=None, ge=0, le=100000)
    camion_minimo_sacos: int = Field(default=50, ge=1, le=10000)
    camion_capacidad_sacos: int = Field(default=100, ge=1, le=10000)
    camion_porcentaje_salida: int = Field(default=80, ge=1, le=100)
    camion_dias: int | None = Field(default=None, ge=0, le=60)
    nota: str | None = Field(default=None, max_length=300)

    @field_validator("ciudad", "departamento", "agencia_nombre", "agencia_direccion", "nota")
    @classmethod
    def _texto(cls, valor):
        if valor is None:
            return None
        valor = " ".join(valor.split())
        if "\x00" in valor:
            raise ValueError("contiene caracteres no válidos")
        return valor or None

class AgenciaDespachoActualizar(BaseModel):
    latitud: float
    longitud: float

class CotizacionCrear(BaseModel):
    destino_latitud: float
    destino_longitud: float
    items: list[ItemPedido] = Field(min_length=1, max_length=LINEAS_MAXIMAS_POR_PEDIDO)
    origen: Literal["almacen", "directo"] = models.ORIGEN_ALMACEN

class AlmacenActualizar(BaseModel):
    latitud: float
    longitud: float

class UmbralActualizar(BaseModel):
    umbral_kg: float

@app.get("/salud")
def salud():
    return {"estado": "ok", "servicio": "pedidos"}

# Público a propósito (sin Depends de auth): el comprador necesita poder ver de dónde sale su
# pedido antes de pagar, sin que eso exija tener sesión iniciada.
@app.get("/configuracion/almacen")
def obtener_ubicacion_almacen(db: Session = Depends(get_db)):
    config = db.query(models.ConfiguracionSistema).filter(
        models.ConfiguracionSistema.clave == CLAVE_ALMACEN
    ).first()
    if not config:
        raise HTTPException(status_code=404, detail="No se encontró la configuración del almacén")
    return {
        "latitud": config.valor_latitud,
        "longitud": config.valor_longitud,
        "fecha_actualizacion": config.fecha_actualizacion,
    }

@app.patch("/configuracion/almacen")
def actualizar_ubicacion_almacen(
    datos: AlmacenActualizar,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("admin")),
):
    config = db.query(models.ConfiguracionSistema).filter(
        models.ConfiguracionSistema.clave == CLAVE_ALMACEN
    ).first()
    if not config:
        raise HTTPException(status_code=404, detail="No se encontró la configuración del almacén")

    config.valor_latitud = datos.latitud
    config.valor_longitud = datos.longitud
    db.commit()
    db.refresh(config)
    return {
        "latitud": config.valor_latitud,
        "longitud": config.valor_longitud,
        "fecha_actualizacion": config.fecha_actualizacion,
    }

# Público a propósito, mismo criterio que /configuracion/almacen: el comprador (o cualquier
# integración) puede querer saber desde cuánto peso un pedido va a requerir vehículo grande, sin
# necesitar sesión iniciada.
@app.get("/configuracion/umbral-pedido-grande")
def obtener_umbral_pedido_grande(db: Session = Depends(get_db)):
    config = db.query(models.ConfiguracionSistema).filter(
        models.ConfiguracionSistema.clave == CLAVE_UMBRAL_PEDIDO_GRANDE
    ).first()
    if not config:
        raise HTTPException(status_code=404, detail="No se encontró la configuración del umbral de pedido grande")
    return {
        "umbral_kg": config.valor_numerico,
        "fecha_actualizacion": config.fecha_actualizacion,
    }

@app.patch("/configuracion/umbral-pedido-grande")
def actualizar_umbral_pedido_grande(
    datos: UmbralActualizar,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("admin")),
):
    config = db.query(models.ConfiguracionSistema).filter(
        models.ConfiguracionSistema.clave == CLAVE_UMBRAL_PEDIDO_GRANDE
    ).first()
    if not config:
        raise HTTPException(status_code=404, detail="No se encontró la configuración del umbral de pedido grande")

    config.valor_numerico = datos.umbral_kg
    db.commit()
    db.refresh(config)
    return {
        "umbral_kg": config.valor_numerico,
        "fecha_actualizacion": config.fecha_actualizacion,
    }

def _a_la_venta(producto: dict, directo: bool) -> int:
    """El stock del que se compra: el del almacén o el de la oferta directa del agricultor. 409 si no está a la venta ahí.

    Un borrador (sin precio) o un producto que aún viaja al almacén no se compra; la oferta directa sí se puede comprar
    mientras la otra parte viaja. Esta es la revisión rápida para dar un mensaje claro antes de tocar la base; la
    definitiva es atómica, dentro de Productos, al descontar el stock."""
    nombre, estado = producto.get("nombre", "El producto"), producto.get("estado", "disponible")
    if directo:
        oferta = producto.get("oferta_directa")
        if estado not in ("en_transito", "disponible") or producto.get("precio") is None or not oferta:
            raise HTTPException(status_code=409, detail=f"{nombre} ya no está en venta directa del agricultor")
        return oferta["stock"]
    if estado != "disponible" or producto.get("precio") is None:
        raise HTTPException(status_code=409, detail=f"{nombre} aún no está disponible para comprar")
    return producto["stock"]


def _validar_items(client, items, origen: str):
    """Valida cada línea contra Productos (existe, se puede comprar en ese origen, unidad, stock) y devuelve
    [(item, producto, precio_unitario, cantidad_base, peso_kg)]. La usan crear_pedido y la cotización: el envío
    que se muestra antes de pagar sale de los mismos datos que el que se cobra."""
    items_validados = []
    for item in items:
        try:
            resp = client.get(f"{PRODUCTOS_URL}/productos/{item.producto_id}", timeout=5)
        except httpx.RequestError:
            raise HTTPException(status_code=503, detail="Servicio de Productos no disponible")

        if resp.status_code != 200:
            raise HTTPException(status_code=404, detail=f"Producto {item.producto_id} no existe")

        producto = resp.json()

        stock = _a_la_venta(producto, directo=origen == models.ORIGEN_DIRECTO)

        if item.unidad is None:
            # Comportamiento de siempre, sin cambios: precio y cantidad ya están en la unidad
            # base del producto.
            precio_unitario = producto["precio"]
            cantidad_base = item.cantidad
        else:
            # Busca la unidad alternativa DENTRO de la respuesta fresca de Productos — nunca
            # se confía en un precio que mande el cliente (acá ni siquiera existe ese campo
            # en ItemPedido), solo en el nombre de la unidad.
            unidad_alt = next(
                (u for u in producto.get("unidades_alternativas", []) if u["unidad"] == item.unidad),
                None,
            )
            if unidad_alt is None:
                raise HTTPException(status_code=400, detail="Este producto no está disponible en esa unidad.")
            precio_unitario = unidad_alt["precio"]
            # Conversión a unidad base SOLO para validar stock y para lo que se le manda a
            # descontar_stock (que sigue recibiendo todo en unidad base, sin cambios de su
            # lado) — precio_unitario y la cantidad guardada en PedidoItem quedan en la
            # unidad que eligió el comprador.
            cantidad_base = item.cantidad * unidad_alt["factor_a_base"]

        if stock < cantidad_base:
            raise HTTPException(status_code=409, detail=f"Stock insuficiente para {producto['nombre']}")

        # Peso real de esta línea (cantidad ya en unidad base): directo si la unidad base del
        # producto es "kg" (1 unidad base = 1 kg, no hace falta factor). Si no es "kg", se
        # convierte con producto["equivalencia_kg"] cuando el producto lo tiene (llega desde
        # RegistroProduccion.equivalencia_kg vía aprobar_cosecha — ver Producto.equivalencia_kg
        # en productos/models.py); si el producto no lo tiene (ej. uno creado a mano, sin ese
        # dato), el peso sigue siendo indeterminable.
        if producto.get("unidad_medida") == "kg":
            peso_kg = cantidad_base
        elif producto.get("equivalencia_kg") is not None:
            peso_kg = cantidad_base * producto["equivalencia_kg"]
        else:
            peso_kg = None

        items_validados.append((item, producto, precio_unitario, cantidad_base, peso_kg))
    return items_validados


def _envio_del_agricultor(db: Session, usuario: dict, datos, items_validados) -> tuple[str, float]:
    """Un pedido directo: quién lo entrega (todo el carrito tiene que ser suyo) y cuánto cobra por llevarlo, sin el recargo
    por peso. Cuenta como uno de los lugares que este comprador puede consultar hoy (ver entregas.destino_de_hoy)."""
    agricultores = {str(producto["productor_id"]) for _, producto, _, _, _ in items_validados}
    if len(agricultores) > 1:
        raise HTTPException(status_code=422, detail="Lo que entrega cada agricultor se compra aparte, y aquí hay productos de varios.")
    [productor_id] = agricultores
    latitud, longitud, _ = entregas.destino_de_hoy(db, usuario.get("sub"), datos.destino_latitud, datos.destino_longitud)
    return productor_id, entregas.costo_base_de(db, productor_id, latitud, longitud)


# ---- Un solo pedido sin pagar por comprador ----
# Si el pago no se completa (el comprador cierra la ventana de Culqi, o el token no llega), volver a pedir el mismo
# carrito retoma ese pedido en vez de crear otro que reserve el stock por segunda vez. Otro carrito recibe 409 con los
# datos del pendiente: el comprador lo paga o lo reemplaza (POST /pagos/{pedido_id}/cancelar y otra vez POST /pedidos).
CODIGO_PEDIDO_PENDIENTE = "pedido_pendiente"
MENSAJE_PEDIDO_PENDIENTE = ("Tienes un pedido sin pagar con otros productos o datos de entrega: págalo o reemplázalo por "
                            "este carrito.")


def _tomar_turno_del_comprador(db: Session, comprador) -> None:
    """Un candado por comprador hasta que termina la transacción: dos pestañas que piden a la vez se turnan, y la segunda
    ve el pedido de la primera. La garantía final es el índice uq_pedidos_pendiente_por_comprador."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('pedidos.pendiente'), hashtext(:comprador))"),
               {"comprador": str(comprador)})


def _pedido_pendiente_de(db: Session, comprador):
    return (db.query(models.Pedido)
            .filter(models.Pedido.usuario_id == comprador, models.Pedido.estado == "pendiente")
            .order_by(models.Pedido.fecha_creacion).first())


def _lineas(items) -> list:
    return sorted((str(i.producto_id), i.unidad or None, int(i.cantidad)) for i in items)


def _es_el_mismo_pedido(pedido, datos: PedidoCrear) -> bool:
    """El mismo carrito (productos, unidades y cantidades) con los mismos datos de entrega: el pedido que ya está
    reservado sirve tal cual. Cualquier diferencia es otro pedido (el envío, por ejemplo, depende del destino)."""
    modalidad = pedido.modalidad_envio or "local"
    return ((pedido.origen or models.ORIGEN_ALMACEN) == datos.origen
            and _lineas(pedido.items) == _lineas(datos.items)
            and math.isclose(pedido.destino_latitud, datos.destino_latitud, abs_tol=1e-7)
            and math.isclose(pedido.destino_longitud, datos.destino_longitud, abs_tol=1e-7)
            and modalidad == datos.modalidad_envio
            and (modalidad == "local" or (pedido.receptor_dni or "") == (datos.receptor_dni or "").strip())
            and (pedido.comprador_telefono or "") == datos.comprador_telefono)


def _resumen_del_pendiente(pedido) -> dict:
    """Lo que el checkout muestra del pedido sin pagar para que el comprador elija (pagarlo o reemplazarlo)."""
    subtotal = sum(float(i.precio_unitario) * i.cantidad for i in pedido.items)
    costo_envio = float(pedido.costo_envio or 0)
    return {
        "id": str(pedido.id),
        "fecha_creacion": jsonable_encoder(pedido.fecha_creacion),
        "costo_envio": costo_envio,
        "total": round(subtotal + costo_envio, 2),
        "monto_adelanto": float(pedido.monto_adelanto) if pedido.monto_adelanto is not None else None,
        "modalidad_envio": pedido.modalidad_envio or "local",
        "origen": pedido.origen or models.ORIGEN_ALMACEN,
        "items": [{"producto_id": str(i.producto_id), "producto_nombre": i.producto_nombre, "cantidad": i.cantidad,
                   "unidad": i.unidad} for i in pedido.items],
    }


def _responder_con_el_pendiente(usuario: dict, pendiente, datos: PedidoCrear) -> dict:
    """El mismo carrito: ese pedido (reutilizado, sin reservar stock otra vez). Otro carrito: 409 con sus datos."""
    if _es_el_mismo_pedido(pendiente, datos):
        logger.info("Pedido %s: el comprador volvió a pedir el mismo carrito; se retoma ese pedido sin pagar", pendiente.id)
        respuesta = pedido_para(usuario, pendiente)
        respuesta["reutilizado"] = True
        return respuesta
    raise HTTPException(status_code=409, detail={"codigo": CODIGO_PEDIDO_PENDIENTE, "mensaje": MENSAJE_PEDIDO_PENDIENTE,
                                                 "pedido_pendiente": _resumen_del_pendiente(pendiente)})


@app.post("/pedidos")
def crear_pedido(datos: PedidoCrear, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("comprador"))):
    directo = datos.origen == models.ORIGEN_DIRECTO
    if directo:
        entregas.exigir_abierta()  # apagada, aunque el pedido llegue por la API

    # El mismo carrito que ya tiene sin pagar: ese pedido, sin validar nada otra vez. Lo que él mismo reservó puede haber
    # agotado el stock, y no por eso dejó de estar reservado para él.
    pendiente = _pedido_pendiente_de(db, usuario.get("sub"))
    if pendiente is not None and _es_el_mismo_pedido(pendiente, datos):
        return _responder_con_el_pendiente(usuario, pendiente, datos)

    # Validación 1 (fail-fast, antes de tocar la base de datos): el destino es la región de Ayacucho (reparto local) o
    # una de las ciudades lejanas que el admin habilitó; fuera de eso, 400. A las ciudades lejanas todo sale del almacén.
    destino = receptor_nombre = None
    if directo:
        validar_destino_en_region(datos.destino_latitud, datos.destino_longitud)
    else:
        destino = destino_lejano_para(db, datos.destino_latitud, datos.destino_longitud)
    if destino is None:
        if datos.modalidad_envio != "local":
            raise HTTPException(status_code=422, detail="Dentro de Ayacucho el pedido va con un repartidor local.")
        if not directo:  # el del agricultor depende de quién es: se calcula después de validar los items
            _, costo_envio = calcular_envio_a_destino(db, datos.destino_latitud, datos.destino_longitud)
    else:
        if datos.modalidad_envio not in MODALIDADES_LEJANAS:
            raise HTTPException(status_code=422, detail=f"Para {destino.ciudad} elige cómo llega tu pedido: por agencia de carga o en camión.")
        receptor_nombre = nombre_en_reniec((datos.receptor_dni or "").strip())

    with httpx.Client() as client:
        items_validados = _validar_items(client, datos.items, datos.origen)

        # Validación 2 (fail-fast, todavía antes de tocar la base de datos): el subtotal (precio ×
        # cantidad de cada item, sin contar envío) debe alcanzar el mínimo de compra. precio_unitario
        # y cantidad ya están en la MISMA unidad (la que eligió el comprador), así que la cuenta es
        # correcta sin importar si es la unidad base o una alternativa.
        subtotal = sum(precio_unitario * item.cantidad for item, producto, precio_unitario, cantidad_base, peso_kg in items_validados)
        if subtotal < MONTO_MINIMO_PEDIDO:
            raise HTTPException(
                status_code=400,
                detail="El monto mínimo de compra es S/30.00. Agrega más productos para continuar.",
            )

        productor_id = None
        if directo:
            productor_id, costo_envio = _envio_del_agricultor(db, usuario, datos, items_validados)

        peso_total_kg = _peso_total(items_validados)
        umbral_kg = _umbral_pedido_grande_kg(db)
        requiere_vehiculo_grande = peso_total_kg is not None and peso_total_kg > umbral_kg
        recargo_envio_peso = calcular_recargo_por_peso(peso_total_kg, umbral_kg)
        lejano = {}
        if destino is not None:
            if datos.modalidad_envio == "agencia":
                opcion = opcion_agencia(db, destino, peso_total_kg, umbral_kg)
                if opcion is None:
                    raise HTTPException(status_code=422, detail=f"A {destino.ciudad} no se envía por agencia: elige el camión.")
                costo_envio, recargo_envio_peso = opcion["costo_envio"], opcion["recargo_envio_peso"]
                lejano = {"flete_destino_estimado": opcion["flete_destino_estimado"]}
            else:
                opcion = opcion_camion(destino, subtotal, peso_total_kg)
                if opcion is None:
                    raise HTTPException(status_code=422, detail=f"A {destino.ciudad} no va el camión: elige la agencia.")
                if opcion["motivo_no_disponible"]:
                    raise HTTPException(status_code=422, detail=opcion["motivo_no_disponible"])
                costo_envio, recargo_envio_peso = opcion["costo_envio"], 0.0
                lejano = {"sacos": opcion["sacos"], "monto_adelanto": opcion["adelanto"],
                          "porcentaje_adelanto": PORCENTAJE_ADELANTO_CAMION}
            costo_envio -= recargo_envio_peso  # abajo se vuelve a sumar (igual que en el reparto local)
            lejano.update(modalidad_envio=datos.modalidad_envio, destino_lejano_id=destino.id, destino_ciudad=destino.ciudad,
                          receptor_dni=datos.receptor_dni.strip(), receptor_nombre=receptor_nombre)

        # Un solo pedido sin pagar por comprador: con el turno tomado, el que ya tiene uno pendiente recibe ese mismo pedido
        # (mismo carrito) o un 409 con sus datos (otro carrito), antes de tocar el stock.
        comprador = usuario.get("sub")
        _tomar_turno_del_comprador(db, comprador)
        pendiente = _pedido_pendiente_de(db, comprador)
        if pendiente is not None:
            return _responder_con_el_pendiente(usuario, pendiente, datos)

        # Todo validado: ahora sí descontamos stock y creamos el pedido
        nuevo_pedido = models.Pedido(
            usuario_id=comprador,
            comprador_nombre=datos.comprador_nombre,
            comprador_telefono=datos.comprador_telefono,
            destino_latitud=datos.destino_latitud,
            destino_longitud=datos.destino_longitud,
            costo_envio=round(costo_envio + recargo_envio_peso, 2),
            peso_total_kg=peso_total_kg,
            requiere_vehiculo_grande=requiere_vehiculo_grande,
            recargo_envio_peso=recargo_envio_peso,
            origen=datos.origen,
            productor_id=productor_id,
            **lejano,
        )
        db.add(nuevo_pedido)
        try:
            db.flush()  # genera el id del pedido sin cerrar la transacción todavía
        except IntegrityError:
            # El índice de un pendiente por comprador frenó a uno que no tomó el turno (una réplica de antes, durante un
            # despliegue): todavía no se descontó nada, así que se responde con el pendiente que ganó.
            db.rollback()
            pendiente = _pedido_pendiente_de(db, comprador)
            if pendiente is None:
                raise HTTPException(status_code=503, detail="No se pudo registrar tu pedido y no se te cobró nada. "
                                                            "Intenta de nuevo en unos momentos.")
            return _responder_con_el_pendiente(usuario, pendiente, datos)

        # Todas las líneas se descuentan juntas, en una sola llamada: si una no alcanza (otro comprador se
        # llevó el stock justo antes, dos líneas del mismo producto que juntas superan el stock, un
        # producto que ya no está disponible) Productos responde 409 y no descuenta nada. Antes se llamaba
        # línea por línea sin mirar la respuesta y el pedido se creaba igual.
        try:
            resp_stock = client.post(
                f"{PRODUCTOS_URL}/productos/interno/descontar-stock-lote",
                json={"origen": datos.origen, "lineas": [
                    {"producto_id": str(item.producto_id), "cantidad": cantidad_base}
                    for item, _, _, cantidad_base, _ in items_validados
                ]},
                headers={"X-Servicio-Secreto": PEDIDOS_A_PRODUCTOS_SECRETO},
                timeout=5,
            )
        except httpx.RequestError:
            raise HTTPException(status_code=503, detail="Servicio de Productos no disponible")
        if resp_stock.status_code != 200:
            try:
                detalle = resp_stock.json().get("detail")
            except ValueError:
                detalle = None
            if resp_stock.status_code in (404, 409) and isinstance(detalle, str):
                raise HTTPException(status_code=resp_stock.status_code, detail=detalle)
            raise HTTPException(status_code=503, detail="No se pudo reservar el stock de los productos")

        filas_con_base = []  # (fila del pedido, cantidad en unidad base) para el evento de más abajo
        for item, producto, precio_unitario, cantidad_base, peso_kg in items_validados:
            nuevo_item = models.PedidoItem(
                pedido_id=nuevo_pedido.id,
                producto_id=item.producto_id,
                cantidad=item.cantidad,
                unidad=item.unidad,
                precio_unitario=precio_unitario,
                peso_kg=peso_kg,
                productor_id=producto.get("productor_id"),
                producto_nombre=producto.get("nombre"),
                cantidad_base=cantidad_base,
            )
            db.add(nuevo_item)
            filas_con_base.append((nuevo_item, cantidad_base))

        # El evento va a la bandeja de salida en la MISMA transacción que el pedido (comun/bandeja_salida.py): si el
        # pedido no se guarda, el evento tampoco; si se guarda, sale aunque RabbitMQ esté caído.
        registrar_evento(db, "pedido_creado", _evento_pedido_creado(nuevo_pedido, usuario, filas_con_base))
        try:
            db.commit()
        except Exception:
            # El stock ya salió de Productos pero el pedido no quedó guardado: se devuelve (compensación de la saga).
            db.rollback()
            logger.error("No se pudo guardar el pedido después de descontar el stock: se devuelve", exc_info=True)
            _devolver_stock(client, datos.origen,
                            [(item.producto_id, cantidad_base) for item, _, _, cantidad_base, _ in items_validados])
            raise HTTPException(status_code=503, detail="No se pudo registrar tu pedido y no se te cobró nada. Intenta de nuevo en unos momentos.")

    # El commit vence los atributos del pedido ya cargados: se vuelven a leer para la respuesta.
    db.refresh(nuevo_pedido)
    nuevo_pedido.items  # fuerza la carga de la relación: sin esto la respuesta sale sin "items"
    return pedido_para(usuario, nuevo_pedido)


def _evento_pedido_creado(nuevo_pedido, usuario: dict, filas_con_base) -> dict:
    return _datos_para_cobrar(nuevo_pedido, str(usuario.get("sub")), filas_con_base)


def _datos_para_cobrar(nuevo_pedido, usuario_id: str, filas_con_base) -> dict:
    """Lo que necesita Pagos para crear el pago del pedido: el cuerpo de pedido_creado y la respuesta de
    /pedidos/interno/{id}/para-cobrar, que es lo mismo."""
    return {
        "evento": "pedido_creado",
        "pedido_id": str(nuevo_pedido.id),
        "usuario_id": usuario_id,
        "comprador_nombre": nuevo_pedido.comprador_nombre,
        "costo_envio": float(nuevo_pedido.costo_envio),
        # De dónde vuelve a salir el stock si se reintenta el pago y a quién se le liquida: lo que entrega el propio
        # agricultor es suyo, la venta y el envío.
        "origen": nuevo_pedido.origen or models.ORIGEN_ALMACEN,
        "productor_id": str(nuevo_pedido.productor_id) if nuevo_pedido.productor_id else None,
        # Pagos cobra el adelanto en vez del total cuando el pedido va en camión (el resto al llegar).
        "modalidad_envio": nuevo_pedido.modalidad_envio or "local",
        "monto_adelanto": float(nuevo_pedido.monto_adelanto) if nuevo_pedido.monto_adelanto is not None else None,
        # cantidad_base es lo que se descontó del stock (ya convertido a la unidad base del producto: 3 sacos de
        # 10 kg = 30) mientras que cantidad es lo que compró el comprador. Pagos lo necesita para devolver o
        # volver a reservar exactamente ese stock si el pago se rechaza o se reintenta.
        "items": [
            {
                "producto_id": str(fila.producto_id),
                "cantidad": fila.cantidad,
                "unidad": fila.unidad,
                "cantidad_base": cantidad_base,
                "precio_unitario": float(fila.precio_unitario),
            }
            for fila, cantidad_base in filas_con_base
        ],
    }


def _devolver_stock(client, origen: str, lineas) -> None:
    """Compensación de la saga del pedido: devuelve a Productos (al almacén o a la oferta directa, de donde salió) lo que se
    descontó para un pedido que no se pudo guardar.
    Si tampoco se puede devolver, queda en el log para corregirlo a mano (con las cantidades exactas)."""
    try:
        resp = client.post(
            f"{PRODUCTOS_URL}/productos/interno/reponer-stock-lote",
            json={"origen": origen,
                  "lineas": [{"producto_id": str(producto_id), "cantidad": cantidad} for producto_id, cantidad in lineas]},
            headers={"X-Servicio-Secreto": PEDIDOS_A_PRODUCTOS_SECRETO},
            timeout=5,
        )
    except httpx.RequestError:
        logger.error("Productos no respondió al devolver el stock (%s) de un pedido que no se guardó. REVISAR A MANO: %s",
                     origen, lineas, exc_info=True)
        return
    if resp.status_code != 200:
        logger.error("Productos no devolvió el stock (%s) (HTTP %s). REVISAR A MANO: %s", origen, resp.status_code, lineas)


# Público a propósito (mismo criterio que /configuracion/almacen): el comprador ve cuánto le va a
# costar el envío ANTES de pagar, sin crear todavía el pedido. DEBE declararse antes de
# /pedidos/{pedido_id}: si no, esa ruta con parámetro se comería "costo-envio" como si fuera un id.
@app.get("/pedidos/costo-envio")
def cotizar_costo_envio(latitud: float, longitud: float, db: Session = Depends(get_db)):
    validar_destino_en_region(latitud, longitud)
    distancia_km, costo_envio = calcular_envio_a_destino(db, latitud, longitud)
    return {"costo_envio": costo_envio, "distancia_km": distancia_km}


# Recojo de una cosecha en la chacra (tramo chacra -> almacén; decisión del usuario 2026-10-03): la misma tarifa que el
# envío a un comprador (por distancia al almacén + recargo por los kg sobre el umbral), así el agricultor paga lo mismo
# que pagaría un comprador por mover ese peso esa distancia. Lo pide Transporte al cotizar y al crear el recojo; es
# público como /pedidos/costo-envio porque es solo una calculadora.
@app.get("/pedidos/costo-recojo")
def cotizar_costo_recojo(latitud: float, longitud: float, peso_kg: float = Query(gt=0, le=100000), db: Session = Depends(get_db)):
    if not dentro_de_ayacucho(latitud, longitud):
        raise HTTPException(status_code=422, detail="El recojo es solo dentro de la región de Ayacucho: revisa la ubicación de tu chacra.")
    distancia_km, tarifa = calcular_envio_a_destino(db, latitud, longitud)
    recargo = calcular_recargo_por_peso(peso_kg, _umbral_pedido_grande_kg(db))
    return {"distancia_km": distancia_km, "peso_kg": peso_kg, "tarifa_distancia": tarifa, "recargo_peso": recargo,
            "total": round(tarifa + recargo, 2)}


# El envío EXACTO de este carrito a este destino, antes de pagar: misma validación de productos y mismas fórmulas que
# crear_pedido (no crea nada ni reserva stock), así que lo que ve el comprador es lo que se le cobra. Dice además si la
# compra es por mayor (pasa el umbral de peso) y cuánto suma el recargo por los kg de más.
@app.post("/pedidos/cotizar")
def cotizar_pedido(datos: CotizacionCrear, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("comprador"))):
    directo = datos.origen == models.ORIGEN_DIRECTO
    destino = None
    if directo:
        entregas.exigir_abierta()
        validar_destino_en_region(datos.destino_latitud, datos.destino_longitud)
    else:
        destino = destino_lejano_para(db, datos.destino_latitud, datos.destino_longitud)
    with httpx.Client() as client:
        items_validados = _validar_items(client, datos.items, datos.origen)
    peso_total_kg = _peso_total(items_validados)
    umbral_kg = _umbral_pedido_grande_kg(db)
    subtotal = round(sum(precio * item.cantidad for item, _, precio, _, _ in items_validados), 2)
    if destino is not None:
        # Fuera de Ayacucho: las dos formas de llegar, con todo lo que el comprador necesita saber para elegir.
        return {
            "tipo": "lejano",
            "destino": destino_publico(destino),
            "subtotal": subtotal,
            "peso_total_kg": peso_total_kg,
            "kg_por_saco": KG_POR_SACO,
            "opciones": {
                "agencia": opcion_agencia(db, destino, peso_total_kg, umbral_kg),
                "camion": opcion_camion(destino, subtotal, peso_total_kg),
            },
        }
    if directo:
        # Sin la distancia: el comprador solo ve cuánto le cuesta (ver entregas.py).
        productor_id, costo_base = _envio_del_agricultor(db, usuario, datos, items_validados)
        quien = {"tipo": "directo", "productor_id": productor_id}
    else:
        distancia_km, costo_base = calcular_envio_a_destino(db, datos.destino_latitud, datos.destino_longitud)
        quien = {"tipo": "local", "distancia_km": distancia_km}
    recargo = calcular_recargo_por_peso(peso_total_kg, umbral_kg)
    return {
        **quien,
        "subtotal": subtotal,
        "peso_total_kg": peso_total_kg,
        "umbral_kg": umbral_kg,
        "por_mayor": peso_total_kg is not None and peso_total_kg > umbral_kg,
        "kg_extra": round(max(0.0, peso_total_kg - umbral_kg), 3) if peso_total_kg is not None else 0.0,
        "recargo_por_kg": RECARGO_ENVIO_POR_KG_EXTRA,
        "costo_envio_base": costo_base,
        "recargo_envio_peso": recargo,
        "costo_envio": round(costo_base + recargo, 2),
    }


# Lo que el comprador necesita saber ANTES de armar su pedido: el monto mínimo de compra (el carrito no deja seguir hasta
# llegar, en vez de que se entere al pulsar "Confirmar y pagar") y desde cuántos kg la compra es por mayor y cuánto suma
# el envío por cada kg de más. Pública, y declarada antes de /pedidos/{pedido_id} por la misma razón que
# /pedidos/costo-envio. Las reglas reales se siguen aplicando al crear el pedido.
@app.get("/pedidos/condiciones")
def condiciones_de_compra(db: Session = Depends(get_db)):
    return {
        "monto_minimo": float(MONTO_MINIMO_PEDIDO),
        "umbral_por_mayor_kg": _umbral_pedido_grande_kg(db),
        "recargo_envio_por_kg": RECARGO_ENVIO_POR_KG_EXTRA,
        "kg_por_saco": KG_POR_SACO,
        "porcentaje_adelanto_camion": PORCENTAJE_ADELANTO_CAMION,
    }


# ---- Ciudades lejanas: la lista que ve el comprador y que edita el admin ----
@app.get("/destinos-lejanos")
def listar_destinos_lejanos(db: Session = Depends(get_db)):
    activos = db.query(models.DestinoLejano).filter(models.DestinoLejano.activo.is_(True)).order_by(models.DestinoLejano.ciudad).all()
    return [destino_publico(d) for d in activos]


@app.get("/destinos-lejanos/admin")
def listar_destinos_lejanos_admin(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    return db.query(models.DestinoLejano).order_by(models.DestinoLejano.ciudad).all()


def _validar_destino(datos: DestinoLejanoDatos):
    if dentro_de_ayacucho(datos.latitud, datos.longitud):
        raise HTTPException(status_code=422, detail="Esa ciudad está en Ayacucho: ahí ya se reparte con repartidores locales.")
    if datos.camion_capacidad_sacos < datos.camion_minimo_sacos:
        raise HTTPException(status_code=422, detail="La capacidad del camión no puede ser menor que el mínimo por comprador.")
    if datos.camion_disponible and datos.camion_precio_saco is None:
        raise HTTPException(status_code=422, detail="Pon el precio por saco del camión, o desactiva el camión para esta ciudad.")


@app.post("/destinos-lejanos")
def crear_destino_lejano(datos: DestinoLejanoDatos, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    _validar_destino(datos)
    destino = models.DestinoLejano(**datos.model_dump())
    db.add(destino)
    db.commit()
    db.refresh(destino)
    return destino


@app.put("/destinos-lejanos/{destino_id}")
def actualizar_destino_lejano(destino_id: uuid.UUID, datos: DestinoLejanoDatos, db: Session = Depends(get_db),
                              usuario: dict = Depends(requiere_rol("admin"))):
    destino = db.query(models.DestinoLejano).filter(models.DestinoLejano.id == destino_id).first()
    if not destino:
        raise HTTPException(status_code=404, detail="Destino no encontrado")
    _validar_destino(datos)
    for campo, valor in datos.model_dump().items():
        setattr(destino, campo, valor)
    db.commit()
    db.refresh(destino)
    return destino


@app.get("/configuracion/agencia-despacho")
def obtener_agencia_despacho(db: Session = Depends(get_db)):
    config = _agencia_de_despacho(db)
    return {"latitud": config.valor_latitud, "longitud": config.valor_longitud, "fecha_actualizacion": config.fecha_actualizacion}


@app.patch("/configuracion/agencia-despacho")
def actualizar_agencia_despacho(datos: AgenciaDespachoActualizar, db: Session = Depends(get_db),
                                usuario: dict = Depends(requiere_rol("admin"))):
    if not dentro_de_ayacucho(datos.latitud, datos.longitud):
        raise HTTPException(status_code=422, detail="La agencia de despacho tiene que estar en Ayacucho (donde el repartidor deja los pedidos).")
    config = _agencia_de_despacho(db)
    config.valor_latitud, config.valor_longitud = datos.latitud, datos.longitud
    db.commit()
    return {"latitud": config.valor_latitud, "longitud": config.valor_longitud}


# El comprador confirma que el DNI de quien recibe es el correcto: se le muestra el nombre ENMASCARADO (reniec.py).
@app.get("/pedidos/dni/{dni}")
def consultar_dni_de_quien_recibe(dni: str, usuario: dict = Depends(requiere_rol("comprador"))):
    if not _puede_consultar_dni(str(usuario.get("sub"))):
        raise HTTPException(status_code=429, detail="Hiciste muchas consultas de DNI seguidas. Intenta en una hora.")
    nombre = nombre_en_reniec(dni.strip())
    return {"dni": dni.strip(), "nombre_para_confirmar": reniec.nombre_para_confirmar(nombre)}


def _pedido_o_404(db: Session, pedido_id: uuid.UUID):
    pedido = db.query(models.Pedido).filter(models.Pedido.id == pedido_id).first()
    if not pedido:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    pedido.items  # fuerza la carga de la relación para que se incluya en la respuesta
    return pedido


# Ruta INTERNA para Transporte (proponer envíos, liquidar al repartidor, certificar la entrega y comprobar
# de quién es un pedido antes de mostrar un envío): esos procesos no tienen a ningún usuario detrás, así que
# se protege con el secreto de servicio TRANSPORTE_A_PEDIDOS_SECRETO. Va antes de /pedidos/{pedido_id}.
# De uno que entrega el propio agricultor, además la cuenta de ese agricultor (Transporte le avisa a él), nunca su punto de
# entrega.
@app.get("/pedidos/interno/{pedido_id}")
def obtener_pedido_interno(
    pedido_id: uuid.UUID,
    db: Session = Depends(get_db),
    x_servicio_secreto: str = Header(None),
):
    if not secreto_de_servicio_valido(x_servicio_secreto, TRANSPORTE_A_PEDIDOS_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")
    pedido = _pedido_o_404(db, pedido_id)
    datos = jsonable_encoder(pedido)
    if pedido.es_directo:
        datos["productor_usuario_id"] = entregas.cuenta_de(db, pedido.productor_id)
    return datos


# Lo que Pagos necesita para crear el pago de un pedido cuyo pedido_creado todavía no le llegó (RabbitMQ caído o
# atrasado): lo mismo que el evento, monto incluido, calculado aquí (nunca lo dice el cliente). Solo de un pedido que
# todavía se puede pagar. Ruta interna, con el secreto de Pagos; va antes de /pedidos/{pedido_id}.
@app.get("/pedidos/interno/{pedido_id}/para-cobrar")
def pedido_para_cobrar(pedido_id: uuid.UUID, db: Session = Depends(get_db), x_servicio_secreto: str = Header(None)):
    if not secreto_de_servicio_valido(x_servicio_secreto, PAGOS_A_PEDIDOS_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")
    pedido = _pedido_o_404(db, pedido_id)
    if pedido.estado != "pendiente":
        raise HTTPException(status_code=409, detail="Este pedido ya no se puede pagar")
    filas = [(item, item.cantidad_base if item.cantidad_base is not None else item.cantidad) for item in pedido.items]
    return _datos_para_cobrar(pedido, str(pedido.usuario_id), filas)


# Pagos, cuando el comprador cancela su pedido sin pagar (POST /pagos/{pedido_id}/cancelar, desde "Mis pedidos" o al
# reemplazarlo en el checkout): el pedido queda cancelado en el acto, para que pueda armar otro enseguida (un solo
# pendiente por comprador). Si esta llamada no llega, lo hace el evento pedido_cancelado_sin_pagar. Idempotente. Ruta
# interna, con el secreto de Pagos; va antes de /pedidos/{pedido_id}.
@app.post("/pedidos/interno/{pedido_id}/cancelar-sin-pagar")
def cancelar_pedido_sin_pagar(pedido_id: uuid.UUID, db: Session = Depends(get_db), x_servicio_secreto: str = Header(None)):
    if not secreto_de_servicio_valido(x_servicio_secreto, PAGOS_A_PEDIDOS_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")
    # Desde un pendiente, o desde un cancelado sin motivo (lo cancela después de un rechazo o de un vencimiento): con la
    # fecha queda final, como su pago en Pagos, y un pago_confirmado ya no lo reabre.
    cambiados = (db.query(models.Pedido)
                 .filter(models.Pedido.id == pedido_id,
                         or_(models.Pedido.estado == "pendiente", models.cancelado_sin_motivo()))
                 .update({models.Pedido.estado: "cancelado", models.Pedido.fecha_cancelacion: datetime.utcnow()},
                         synchronize_session=False))
    db.commit()
    if cambiados:
        logger.info("Pedido %s: el comprador lo canceló antes de pagar", pedido_id)
        return {"pedido_id": str(pedido_id), "estado": "cancelado"}
    fila = db.query(models.Pedido.estado).filter(models.Pedido.id == pedido_id).first()
    if fila is None:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    if fila.estado != "cancelado":
        raise HTTPException(status_code=409, detail=f"El pedido está '{fila.estado}': ya no se cancela sin pagar.")
    return {"pedido_id": str(pedido_id), "estado": "cancelado"}  # ya lo estaba (el evento llegó antes)


# Lo que un repartidor necesita para decidir si acepta un envío que se le PROPONE: cuánto hay que recorrer, cuánto
# pesa y cuánto se paga. Sin nombre, teléfono ni coordenadas del comprador: el pedido completo solo se ve una vez
# aceptado el envío (ver más abajo). Ruta interna, con el secreto de Transporte, que la pide para armar la lista de
# propuestas. distancia_km es la del almacén al destino (la misma con la que se calculó la tarifa).
@app.get("/pedidos/interno/{pedido_id}/resumen-entrega")
def resumen_de_entrega_interno(
    pedido_id: uuid.UUID,
    db: Session = Depends(get_db),
    x_servicio_secreto: str = Header(None),
):
    if not secreto_de_servicio_valido(x_servicio_secreto, TRANSPORTE_A_PEDIDOS_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")
    pedido = _pedido_o_404(db, pedido_id)
    distancia_km = None  # el que entrega el agricultor no sale del almacén, y desde dónde sale no se dice
    if not pedido.es_directo:
        distancia_km, _ = calcular_envio_a_destino(db, pedido.destino_latitud, pedido.destino_longitud)
    return {
        "distancia_km": distancia_km,
        "peso_total_kg": float(pedido.peso_total_kg) if pedido.peso_total_kg is not None else None,
        "costo_envio": float(pedido.costo_envio),
        "requiere_vehiculo_grande": bool(pedido.requiere_vehiculo_grande),
        # Fuera de Ayacucho: por agencia (el repartidor lo deja en la agencia) o en camión (viaje compartido).
        "modalidad_envio": pedido.modalidad_envio or "local",
        "destino_ciudad": pedido.destino_ciudad,
        "sacos": pedido.sacos,
    }


# El repartidor solo ve el pedido (nombre, teléfono y dirección del comprador) cuando ya aceptó el envío: una
# propuesta que todavía no aceptó, o que rechazó, no cuenta.
# "en_destino": el camión de un viaje compartido ya llegó a la ciudad y el transportista entrega pedido por pedido.
ESTADOS_DE_ENVIO_CON_ACCESO_AL_PEDIDO = ("asignado", "en_camino", "en_destino", "entregado")


def _repartidor_tiene_el_envio(pedido_id: uuid.UUID, token: str) -> bool:
    """¿El repartidor que pide el pedido tiene asignado su envío? Se le pregunta a Transporte con el token del
    propio repartidor: GET /envios/{pedido_id} solo responde 200 al repartidor asignado (además del comprador
    dueño y el admin), y ese 200 trae el estado del envío."""
    try:
        with httpx.Client() as client:
            resp = client.get(
                f"{TRANSPORTE_URL}/envios/{pedido_id}",
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Servicio de Transporte no disponible")
    return resp.status_code == 200 and resp.json().get("estado") in ESTADOS_DE_ENVIO_CON_ACCESO_AL_PEDIDO


# Quién puede ver un pedido: el comprador que lo hizo, el admin y el repartidor que tiene asignado su envío.
# Antes era público (bastaba conocer el id para leer el nombre, el teléfono y las coordenadas exactas del
# comprador) y, tras exigir sesión, lo leía cualquier repartidor o productor con solo conocer el id. Un
# productor no lo necesita para nada (ve sus ventas en otro lado), así que no entra. pedido_id va tipado
# como UUID: un id mal formado da 422 en vez de un error de la base.
# Para el admin: los pedidos pagados que todavía no se entregaron (ahí ve los que se quedaron sin repartidor y puede
# cancelarlos devolviendo el dinero). Antes de /pedidos/{pedido_id}, que se comería "admin" como id.
@app.get("/pedidos/admin/sin-entregar")
def pedidos_sin_entregar(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    pedidos = db.query(models.Pedido).filter(models.Pedido.estado == "confirmado").order_by(models.Pedido.fecha_creacion).all()
    for pedido in pedidos:
        pedido.items  # carga la relación para la respuesta
    return [pedido_para(usuario, p) for p in pedidos]


# Los pedidos del comprador con sesión, del más nuevo al más viejo. Antes "Mis pedidos" solo mostraba los que ese
# navegador recordaba (localStorage): en otro celular, o tras borrar los datos del navegador, el comprador no veía sus
# pedidos, ni el PIN de entrega ni cómo reintentar un pago. Va antes de /pedidos/{pedido_id}, que se comería "mios".
PEDIDOS_MIOS_MAXIMO = 100


@app.get("/pedidos/mios")
def mis_pedidos(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("comprador"))):
    pedidos = (db.query(models.Pedido).filter(models.Pedido.usuario_id == usuario.get("sub"))
               .order_by(models.Pedido.fecha_creacion.desc()).limit(PEDIDOS_MIOS_MAXIMO).all())
    for pedido in pedidos:
        pedido.items  # carga la relación para la respuesta
    return [pedido_para(usuario, p) for p in pedidos]


# Los productos que el comprador ya RECIBIÓ (pedido entregado): solo de esos puede dejar una reseña. Lo usa la página
# del producto para mostrar o no el formulario, y Productos para aceptar la reseña (le pregunta con el token del propio
# comprador, sin secreto de servicio).
@app.get("/pedidos/mios/productos-recibidos")
def productos_que_recibi(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("comprador"))):
    filas = (db.query(models.PedidoItem.producto_id)
             .join(models.Pedido, models.Pedido.id == models.PedidoItem.pedido_id)
             .filter(models.Pedido.usuario_id == usuario.get("sub"), models.Pedido.estado == "entregado")
             .distinct().all())
    return {"productos": sorted(str(producto_id) for (producto_id,) in filas)}


class CancelacionPedido(BaseModel):
    motivo: str = Field(min_length=3, max_length=300)


def _detalle_de(resp) -> str:
    try:
        detalle = resp.json().get("detail")
    except ValueError:
        detalle = None
    return detalle if isinstance(detalle, str) else f"HTTP {resp.status_code}"


@app.post("/pedidos/{pedido_id}/cancelar")
def cancelar_pedido_pagado(pedido_id: uuid.UUID, datos: CancelacionPedido, db: Session = Depends(get_db),
                           usuario: dict = Depends(requiere_rol("admin")),
                           credenciales: HTTPAuthorizationCredentials = Depends(security)):
    """Saga para cancelar un pedido ya pagado (la pide el admin; cada paso va con su token). Lo irreversible va al final:
    1) Transporte cancela el envío de forma atómica (UPDATE ... WHERE estado IN cancelables). Si ya salió: 409 y no se
       hace nada más (no se devuelve dinero).
    2) Pagos devuelve el dinero, en dos fases (lo pagado por transferencia queda para devolverlo a mano). Si la devolución
       queda a medias o falla, la cancelación del envío NO se deshace: Pagos la reintenta sola (con tope) y queda en el
       aviso de conciliación (pago aprobado con el pedido cancelado).
    3) El pedido queda cancelado con su motivo (UPDATE condicional desde "confirmado"; el aviso al comprador lo publica
       Pagos al terminar de devolver).
    Ninguna llamada se hace con el pedido bloqueado ni con una transacción abierta. Repetirla retoma lo que falte: cada
    paso es idempotente."""
    pedido = db.query(models.Pedido).filter(models.Pedido.id == pedido_id).first()
    if not pedido:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    ya_cancelado = pedido.estado == "cancelado" and bool(pedido.motivo_cancelacion)
    if pedido.estado != "confirmado" and not ya_cancelado:
        raise HTTPException(status_code=409, detail="Solo se cancela así un pedido pagado que todavía no se entregó.")
    motivo = pedido.motivo_cancelacion if ya_cancelado else " ".join(datos.motivo.split())
    db.rollback()  # sin transacción abierta mientras se llama a Transporte y a Pagos
    cabecera = {"Authorization": f"Bearer {credenciales.credentials}"}
    try:
        with httpx.Client() as client:
            envio = client.post(f"{TRANSPORTE_URL}/envios/pedido/{pedido_id}/cancelar", headers=cabecera, timeout=10)
            if envio.status_code == 409:
                raise HTTPException(status_code=409, detail=_detalle_de(envio))
            if envio.status_code != 200:
                raise HTTPException(status_code=503, detail="Transporte no respondió: no se canceló nada.")
            try:
                devolucion = client.post(f"{PAGOS_URL}/pagos/admin/{pedido_id}/devolver", json={"motivo": motivo},
                                         headers=cabecera, timeout=60)
                if devolucion.status_code in (200, 202):
                    resumen = devolucion.json()
                else:
                    resumen = {"estado": "pendiente", "detalle": _detalle_de(devolucion)}
            except httpx.RequestError:
                resumen = {"estado": "pendiente", "detalle": "Pagos no respondió."}
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Transporte no respondió: no se canceló nada.")
    if resumen.get("estado") != "reembolsado":
        logger.error("Pedido %s: el envío ya se canceló pero la devolución quedó %s (%s): se reintenta y queda en el "
                     "aviso de conciliación", pedido_id, resumen.get("estado"), resumen.get("detalle"))
    (db.query(models.Pedido)
     .filter(models.Pedido.id == pedido_id, models.Pedido.estado == "confirmado")
     .update({models.Pedido.estado: "cancelado", models.Pedido.motivo_cancelacion: motivo,
              models.Pedido.fecha_cancelacion: datetime.utcnow()}, synchronize_session=False))
    db.commit()
    pedido = db.query(models.Pedido).filter(models.Pedido.id == pedido_id).first()
    pedido.items
    respuesta = pedido_para(usuario, pedido)
    respuesta["devolucion"] = resumen
    return respuesta


@app.get("/pedidos/{pedido_id}")
def obtener_pedido(
    pedido_id: uuid.UUID,
    db: Session = Depends(get_db),
    usuario: dict = Depends(verificar_token),
    credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    pedido = _pedido_o_404(db, pedido_id)
    rol = usuario.get("rol")
    es_el_comprador = str(pedido.usuario_id) == str(usuario.get("sub"))
    if es_el_comprador or rol == "admin":
        return pedido_para(usuario, pedido)
    if rol == "repartidor" and _repartidor_tiene_el_envio(pedido_id, credenciales.credentials):
        return pedido_para(usuario, pedido)
    raise HTTPException(status_code=403, detail="No tienes permiso para ver este pedido")

@app.delete("/pedidos/{pedido_id}")
def eliminar_pedido(pedido_id: str, db: Session = Depends(get_db), x_servicio_secreto: str = Header(None)):
    if not secreto_de_servicio_valido(x_servicio_secreto, QA_LIMPIEZA_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    pedido = db.query(models.Pedido).filter(models.Pedido.id == pedido_id).first()
    if not pedido:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")

    db.query(models.PedidoItem).filter(models.PedidoItem.pedido_id == pedido_id).delete()
    db.delete(pedido)
    db.commit()
    return {"mensaje": "Pedido eliminado"}


def _perfil_de_productor(token: str, para: str) -> dict:
    """El perfil de productor (id, nombre...) del agricultor con sesión: Productores lo resuelve con su token. `para`: qué
    quería hacer, para decírselo si todavía no lo tiene."""
    try:
        with httpx.Client() as client:
            resp = client.get(f"{PRODUCTORES_URL}/productores/me", headers={"Authorization": f"Bearer {token}"}, timeout=5)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="No se pudo consultar tu perfil. Intenta de nuevo en un momento.")
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=f"Completa primero tu perfil de productor para {para}.")
    if resp.status_code != 200:
        raise HTTPException(status_code=503, detail="No se pudo consultar tu perfil. Intenta de nuevo en un momento.")
    return resp.json()


# ============ «En ChakraShop, lo entrego yo»: cómo entrega cada agricultor (ver entregas.py) ============
# Su punto de entrega solo sale en GET y PUT /entregas/perfil, que son suyos. En las demás rutas, el response_model es la
# garantía: aunque se devolviera la fila entera, solo salen sus campos.
PrecioDeTramo = Annotated[Decimal, Field(ge=0, le=entregas.PRECIO_MAXIMO, decimal_places=2)]


class PerfilDeEntregaDatos(BaseModel):
    """Lo que guarda el agricultor: siempre completo, lo que no manda queda vacío. Un precio vacío es «No llego»."""
    entrega: bool
    punto_latitud: float | None = None
    punto_longitud: float | None = None
    precio_10km: PrecioDeTramo | None = None
    precio_25km: PrecioDeTramo | None = None
    precio_region: PrecioDeTramo | None = None


class PerfilDeEntregaSalida(BaseModel):
    configurado: bool  # si ya lo guardó alguna vez; si no, los precios son los sugeridos
    entrega: bool
    punto_latitud: float | None
    punto_longitud: float | None
    precio_10km: float | None
    precio_25km: float | None
    precio_region: float | None
    pausada: bool
    vencidos: int  # los que cuentan hoy para la pausa
    vencidos_para_pausar: int = entregas.VENCIDOS_PARA_PAUSAR
    dias_de_los_vencidos: int = entregas.DIAS_DE_LOS_VENCIDOS


def _perfil_para_el_agricultor(db: Session, perfil) -> PerfilDeEntregaSalida:
    if perfil is None:
        return PerfilDeEntregaSalida(configurado=False, entrega=False, punto_latitud=None, punto_longitud=None,
                                     **entregas.PRECIOS_SUGERIDOS, pausada=False, vencidos=0)
    return PerfilDeEntregaSalida(
        configurado=True, entrega=perfil.entrega, punto_latitud=perfil.punto_latitud, punto_longitud=perfil.punto_longitud,
        **{columna: getattr(perfil, columna) for columna in entregas.PRECIOS_SUGERIDOS},
        pausada=perfil.pausada_en is not None, vencidos=entregas.vencidos_de(db, perfil))


@app.get("/entregas/perfil", response_model=PerfilDeEntregaSalida)
def mi_perfil_de_entrega(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor"))):
    return _perfil_para_el_agricultor(db, entregas.perfil_de(db, usuario.get("sub")))


# Se puede llenar aunque la venta directa esté cerrada: así queda listo para cuando se abra.
@app.put("/entregas/perfil", response_model=PerfilDeEntregaSalida)
def guardar_mi_perfil_de_entrega(datos: PerfilDeEntregaDatos, db: Session = Depends(get_db),
                                 usuario: dict = Depends(requiere_rol("productor")),
                                 credenciales: HTTPAuthorizationCredentials = Depends(security)):
    productor = _perfil_de_productor(credenciales.credentials, "decir cómo entregas")
    return _perfil_para_el_agricultor(db, entregas.guardar_perfil(db, productor, usuario.get("sub"), datos))


class EstadoDeEntrega(BaseModel):
    entrega: bool
    pausada: bool


# Productos, con el token del agricultor, antes de dejarle ofrecer algo «En ChakraShop, lo entrego yo»: solo lo ofrece
# quien entrega. Sin su punto ni sus precios.
@app.get("/entregas/perfil/estado", response_model=EstadoDeEntrega)
def estado_de_mis_entregas(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor"))):
    perfil = entregas.perfil_de(db, usuario.get("sub"))
    return EstadoDeEntrega(entrega=bool(perfil and perfil.entrega), pausada=bool(perfil and perfil.pausada_en))


class Ubicacion(BaseModel):
    latitud: float = Field(ge=-90, le=90)
    longitud: float = Field(ge=-180, le=180)


class DistanciaAlPuntoDeEntrega(BaseModel):
    distancia_km: float | None


# Productores, con el token del agricultor, al registrar «Ya coseché»: puede tener la cosecha guardada donde entrega. Se le
# dice a cuánto está de ahí, nunca dónde es. POST y no GET para que la ubicación no quede escrita en los registros.
@app.post("/entregas/perfil/distancia", response_model=DistanciaAlPuntoDeEntrega)
def distancia_a_mi_punto_de_entrega(lugar: Ubicacion, db: Session = Depends(get_db),
                                    usuario: dict = Depends(requiere_rol("productor"))):
    perfil = entregas.perfil_de(db, usuario.get("sub"))
    return DistanciaAlPuntoDeEntrega(distancia_km=entregas.distancia_al_punto(perfil, lugar.latitud, lugar.longitud))


class DestinoDeEntrega(BaseModel):
    destino_latitud: float
    destino_longitud: float


class AgricultorQueLlega(BaseModel):
    productor_id: uuid.UUID
    costo_envio: float


class AgricultoresQueLlegan(BaseModel):
    agricultores: list[AgricultorQueLlega]
    destinos_que_quedan_hoy: int


# Para el comprador, en el catálogo: qué agricultores le entregan en su dirección y cuánto cobra cada uno por el envío (el
# recargo por peso depende del carrito: ese lo da /pedidos/cotizar). El precio, nunca la distancia ni por qué falta alguno.
# POST para que su dirección no quede escrita en los registros.
@app.post("/entregas/cotizar", response_model=AgricultoresQueLlegan)
def agricultores_que_llegan(datos: DestinoDeEntrega, db: Session = Depends(get_db),
                            usuario: dict = Depends(requiere_rol("comprador"))):
    entregas.exigir_abierta()
    validar_destino_en_region(datos.destino_latitud, datos.destino_longitud)
    latitud, longitud, quedan = entregas.destino_de_hoy(db, usuario.get("sub"), datos.destino_latitud, datos.destino_longitud)
    return {"agricultores": entregas.quienes_llegan(db, latitud, longitud), "destinos_que_quedan_hoy": quedan}


PEDIDOS_POR_ENTREGAR_MAXIMO = 100


class LineaPorEntregar(BaseModel):
    producto_id: uuid.UUID
    producto_nombre: str | None
    cantidad: int
    unidad: str | None
    precio_unitario: float


class PedidoPorEntregar(BaseModel):
    id: uuid.UUID
    estado: str
    fecha_creacion: datetime
    items: list[LineaPorEntregar]
    costo_envio: float
    peso_total_kg: float | None
    # A quién y dónde: solo mientras hay que entregarlo o si ya lo entregó. De uno cancelado, no.
    comprador_nombre: str | None = None
    comprador_telefono: str | None = None
    destino_latitud: float | None = None
    destino_longitud: float | None = None
    motivo_cancelacion: str | None = None


def _pedido_por_entregar(pedido) -> PedidoPorEntregar:
    contacto = {}
    if pedido.estado in ventas.ESTADOS_VENDIDOS:
        contacto = {"comprador_nombre": pedido.comprador_nombre, "comprador_telefono": pedido.comprador_telefono,
                    "destino_latitud": pedido.destino_latitud, "destino_longitud": pedido.destino_longitud}
    return PedidoPorEntregar(
        id=pedido.id, estado=pedido.estado, fecha_creacion=pedido.fecha_creacion, costo_envio=pedido.costo_envio,
        peso_total_kg=pedido.peso_total_kg, motivo_cancelacion=pedido.motivo_cancelacion, **contacto,
        items=[LineaPorEntregar(producto_id=i.producto_id, producto_nombre=i.producto_nombre, cantidad=i.cantidad,
                                unidad=i.unidad, precio_unitario=i.precio_unitario) for i in pedido.items])


# Los pedidos que le toca entregar al agricultor (y los que ya entregó o se le cancelaron), del más nuevo al más viejo. Solo
# los que se pagaron: antes no ve ni el pedido ni quién lo hizo.
@app.get("/entregas/pedidos", response_model=list[PedidoPorEntregar])
def pedidos_que_entrego(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor"))):
    perfil = entregas.perfil_de(db, usuario.get("sub"))
    if perfil is None:
        return []
    pagados = or_(models.Pedido.estado.in_(ventas.ESTADOS_VENDIDOS),
                  (models.Pedido.estado == "cancelado") & models.Pedido.motivo_cancelacion.isnot(None))
    pedidos = (db.query(models.Pedido).filter(models.Pedido.productor_id == perfil.productor_id, pagados)
               .order_by(models.Pedido.fecha_creacion.desc()).limit(PEDIDOS_POR_ENTREGAR_MAXIMO).all())
    return [_pedido_por_entregar(p) for p in pedidos]


class AgricultorQueEntrega(BaseModel):
    productor_id: uuid.UUID
    productor_nombre: str | None
    entrega: bool
    precio_10km: float | None
    precio_25km: float | None
    precio_region: float | None
    pausada_en: datetime | None
    reactivada_en: datetime | None
    vencidos: int


def _agricultor_para_el_admin(db: Session, perfil) -> AgricultorQueEntrega:
    campos = [c for c in AgricultorQueEntrega.model_fields if c != "vencidos"]
    return AgricultorQueEntrega(**{c: getattr(perfil, c) for c in campos}, vencidos=entregas.vencidos_de(db, perfil))


@app.get("/entregas/admin/agricultores", response_model=list[AgricultorQueEntrega])
def agricultores_que_entregan(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    """Para el admin: los agricultores que entregan ellos mismos, primero los que están en pausa. Sin su punto de entrega."""
    Perfil = models.PerfilDeEntrega
    perfiles = (db.query(Perfil).filter(or_(Perfil.entrega.is_(True), Perfil.pausada_en.isnot(None)))
                .order_by(Perfil.pausada_en.desc().nulls_last(), Perfil.productor_nombre).all())
    return [_agricultor_para_el_admin(db, p) for p in perfiles]


@app.post("/entregas/admin/agricultores/{productor_id}/reactivar", response_model=AgricultorQueEntrega)
def reactivar_entregas(productor_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    return _agricultor_para_el_admin(db, entregas.reactivar(db, productor_id, usuario.get("sub")))


# ============ Ventas para los paneles (ver ventas.py) ============
def _productor_autenticado(token: str) -> str:
    """El id de productor del agricultor con sesión."""
    return str(_perfil_de_productor(token, "ver tus ventas")["id"])


def _lineas_vendidas(db: Session, desde: datetime, productor_id: str | None = None) -> list[dict]:
    consulta = (db.query(models.Pedido, models.PedidoItem)
                .join(models.PedidoItem, models.PedidoItem.pedido_id == models.Pedido.id)
                .filter(models.Pedido.estado.in_(ventas.ESTADOS_VENDIDOS), models.Pedido.fecha_creacion >= desde))
    if productor_id:
        consulta = consulta.filter(models.PedidoItem.productor_id == productor_id)
    return [ventas.linea(p, i) for p, i in consulta.all()]


def _ventana(meses: int, ahora: datetime):
    """Los meses del panel y desde cuándo leer: al menos 13 meses, para comparar con el mismo mes del año pasado."""
    ventana = ventas.meses_hasta(ahora, meses)
    lectura = ventas.meses_hasta(ahora, max(meses, 13))[0]
    desde = datetime(int(lectura[:4]), int(lectura[5:]), 1) + ventas.HORAS_PERU
    return ventana, desde


@app.get("/ventas/mias")
def mis_ventas(meses: int = Query(12, ge=1, le=24), db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor")),
               credenciales: HTTPAuthorizationCredentials = Depends(security)):
    """El agricultor: lo que vendió (pedidos pagados) por mes y por producto, y las comparativas."""
    productor_id = _productor_autenticado(credenciales.credentials)
    ahora = datetime.utcnow()
    ventana, desde = _ventana(meses, ahora)
    return ventas.resumen(_lineas_vendidas(db, desde, productor_id), ventana, ventana[-1])


@app.get("/ventas/admin")
def ventas_de_la_plataforma(meses: int = Query(12, ge=1, le=24), db: Session = Depends(get_db),
                            usuario: dict = Depends(requiere_rol("admin"))):
    """El admin: lo vendido en toda la plataforma, los productores que más venden, los compradores nuevos de cada mes y
    los pedidos cancelados (pagados y devueltos) o que no se pagaron."""
    ahora = datetime.utcnow()
    ventana, desde = _ventana(meses, ahora)
    lineas = _lineas_vendidas(db, desde)
    datos = ventas.resumen(lineas, ventana, ventana[-1])
    datos["productos"] = datos["productos"][:10]
    datos["productores"] = ventas.productores_que_mas_venden(lineas, ventana)
    primeras = (db.query(models.Pedido.usuario_id, func.min(models.Pedido.fecha_creacion))
                .filter(models.Pedido.estado.in_(ventas.ESTADOS_VENDIDOS), models.Pedido.usuario_id.isnot(None))
                .group_by(models.Pedido.usuario_id).all())
    nuevos = ventas.compradores_nuevos_por_mes({str(u): ventas.mes_peru(f) for u, f in primeras}, ventana)
    cancelados = (db.query(models.Pedido.fecha_creacion, models.Pedido.motivo_cancelacion)
                  .filter(models.Pedido.estado == "cancelado", models.Pedido.fecha_creacion >= desde).all())
    devueltos, sin_pagar = {}, {}
    for fecha, motivo in cancelados:
        destino = devueltos if motivo else sin_pagar
        mes = ventas.mes_peru(fecha)
        destino[mes] = destino.get(mes, 0) + 1
    envio = (db.query(models.Pedido.fecha_creacion, models.Pedido.costo_envio)
             .filter(models.Pedido.estado.in_(ventas.ESTADOS_VENDIDOS), models.Pedido.fecha_creacion >= desde).all())
    envio_por_mes = {}
    for fecha, costo in envio:
        mes = ventas.mes_peru(fecha)
        envio_por_mes[mes] = envio_por_mes.get(mes, 0.0) + float(costo or 0)
    for i, fila in enumerate(datos["por_mes"]):
        fila.update({"compradores_nuevos": nuevos[i], "cancelados_devueltos": devueltos.get(fila["mes"], 0),
                     "sin_pagar": sin_pagar.get(fila["mes"], 0), "soles_envio": round(envio_por_mes.get(fila["mes"], 0.0), 2)})
    return datos



@app.get("/ventas/mercado")
def ventas_del_mercado(meses: int = Query(6, ge=1, le=24), db: Session = Depends(get_db), usuario: dict = Depends(verificar_token)):
    """Lo que se vendió en la plataforma por producto (pedidos pagados), sin decir quién lo vendió ni a quién: la
    demanda que usa "¿qué me conviene sembrar?" en Productores.

    "vendedores" son números anónimos de quienes vendieron cada producto: se barajan en cada respuesta y solo sirven
    para contar productores DISTINTOS al juntar varios nombres del mismo alimento ("Papa amarilla" + "Papa blanca"),
    que es lo que pide la muestra mínima de Productores. No son un id ni se repiten entre respuestas."""
    ahora = datetime.utcnow()
    ventana = ventas.meses_hasta(ahora, meses)
    desde = datetime(int(ventana[0][:4]), int(ventana[0][5:]), 1) + ventas.HORAS_PERU
    grupos = {}
    for l in _lineas_vendidas(db, desde):
        nombre = (l["nombre"] or "").strip()
        if not nombre:
            continue
        g = grupos.setdefault(nombre.lower(), {"nombre": nombre, "kg": 0.0, "soles": 0.0, "soles_con_kg": 0.0, "pedidos": set(),
                                               "vendedores": set(), "kg_por_mes": {m: 0.0 for m in ventana}})
        if l["productor_id"]:
            g["vendedores"].add(l["productor_id"])
        g["kg"] += l["kg"]
        g["soles"] += l["soles"]
        if l["kg"]:
            g["soles_con_kg"] += l["soles"]  # para el precio por kg: solo lo vendido con peso (no los atados o unidades)
        g["pedidos"].add(l["pedido_id"])
        if l["mes"] in g["kg_por_mes"]:
            g["kg_por_mes"][l["mes"]] += l["kg"]
    todos = list({v for g in grupos.values() for v in g["vendedores"]})
    random.shuffle(todos)
    anonimo = {productor_id: i for i, productor_id in enumerate(todos)}
    return {"meses": ventana, "productos": [
        {"nombre": g["nombre"], "kg": round(g["kg"], 2), "soles": round(g["soles"], 2),
         "soles_con_kg": round(g["soles_con_kg"], 2), "pedidos": len(g["pedidos"]),
         "productores": len(g["vendedores"]), "vendedores": sorted(anonimo[v] for v in g["vendedores"]),
         "kg_por_mes": [round(g["kg_por_mes"][m], 2) for m in ventana]} for g in grupos.values()]}
