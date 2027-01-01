from comun.logging import configurar_logging

configurar_logging()  # lo primero: lo que se registre al importar lo demás ya sale con hora, nivel y nombre del logger

from prometheus_fastapi_instrumentator import Instrumentator
import io
import os
import sys
import hmac
import uuid
import logging

import httpx
from datetime import date, datetime, timedelta
from fastapi import FastAPI, Depends, HTTPException, Header, UploadFile, File, Form
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal
from comun.auth import verificar_token, requiere_rol, security
from comun.auth import secreto_de_servicio_valido
from pedidos_interno import cabecera_pedidos
from fastapi.responses import JSONResponse
from comun.imagenes import leer_imagen_validada, LIMITE_CUERPO_BYTES, MENSAJE_MUY_GRANDE

from comun.database import Base, engine, SessionLocal, get_db
import models
from comun.migraciones import agregar_columnas_faltantes
from migraciones import asegurar_indice_unico_de_envios, asegurar_indice_unico_de_recojos
from minio_client import subir_foto_entrega, subir_documento_transportista, leer_documento_transportista
from comun.documentos import leer_documento_validado, limite_del_cuerpo
from fastapi import Response
import re
import entrega_agricultor
import logica_viajes
import logica_recojos
from comun.unidades import con_unidad
import trabajos
from logica_repartidores import proponer_envio_a_repartidor, intentar_resolver_envio_huerfano, PLAZO_RESPUESTA_MINUTOS, tiene_otro_trabajo
from logica_repartidores import reofrecer_entregas_directas
from logica_liquidacion_repartidor import notificar_liquidacion_repartidor
from logica_certificacion import notificar_entrega_a_certificacion
from rabbitmq_consumer import lanzar_consumidor_en_hilo
from eventos import EXCHANGE as EXCHANGE_DE_EVENTOS, registrar_evento
from comun import bandeja_salida
from reintento_huerfanos import lanzar_reintento_huerfanos_en_hilo
from reintento_liquidacion_repartidor import lanzar_reintento_liquidacion_repartidor_en_hilo
from reintento_certificacion import lanzar_reintento_certificacion_en_hilo
import math

logger = logging.getLogger("transporte.main")

Base.metadata.create_all(bind=engine)
# create_all() no agrega columnas nuevas a tablas que ya existen: sin esto, una base creada antes de
# una columna nueva en models.py falla en cada consulta (ver migraciones.py).
agregar_columnas_faltantes(engine, Base)
asegurar_indice_unico_de_envios(engine)
asegurar_indice_unico_de_recojos(engine)
bandeja_salida.asegurar_esquema(engine, EXCHANGE_DE_EVENTOS)  # los índices de la bandeja de salida

# Un transportista de carga sube tres documentos: licencia, tarjeta de propiedad y SOAT.
LIMITE_CUERPO_DOCUMENTOS_BYTES = limite_del_cuerpo(3)

app = FastAPI()

Instrumentator().instrument(app).expose(app)

@app.middleware("http")
async def limitar_el_tamano_de_las_subidas(request, call_next):
    """Rechaza por su Content-Length una subida demasiado grande ANTES de leer el cuerpo: sin esto el servidor
    recibía entero un archivo de cualquier tamaño y recién después decidía. Va antes del middleware de CORS a
    propósito (queda por dentro), para que el 413 también lleve las cabeceras CORS y el navegador muestre el
    mensaje en vez de un error de red."""
    if request.method == "POST" and request.url.path.endswith(("/entregar", "/despachar-agencia")):
        longitud = request.headers.get("content-length", "")
        if longitud.isdigit() and int(longitud) > LIMITE_CUERPO_BYTES:
            return JSONResponse(status_code=413, content={"detail": MENSAJE_MUY_GRANDE})
    if request.method == "POST" and request.url.path.endswith("/repartidores/me/carga"):
        longitud = request.headers.get("content-length", "")
        if longitud.isdigit() and int(longitud) > LIMITE_CUERPO_DOCUMENTOS_BYTES:
            return JSONResponse(status_code=413, content={"detail": "Cada documento puede pesar hasta 5 MB."})
    return await call_next(request)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
#FUNCIONES AUXILIARES
@app.on_event("startup")
def iniciar():
    lanzar_consumidor_en_hilo()
    bandeja_salida.lanzar_relevo_en_hilo()  # el único que publica: lo que dejó registrar_evento, en orden
    lanzar_reintento_huerfanos_en_hilo()
    lanzar_reintento_liquidacion_repartidor_en_hilo()
    lanzar_reintento_certificacion_en_hilo()
    trabajos.lanzar_en_hilo()  # lo que entrega el propio agricultor

def calcular_distancia_km(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(float, [lat1, lon1, lat2, lon2])
    R = 6371  # radio de la Tierra en km
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))
    return round(R * c, 2)

#clases esquemas de entrada

class EstadoEnvio(BaseModel):
    estado: str

# Lista fija — mismo criterio que UNIDADES_VALIDAS en productos/main.py: sin esto, tipo_vehiculo
# terminaría con valores inconsistentes ("Moto", "motocicleta", etc.) que el matching por
# capacidad de la sub-entrega siguiente no podría agrupar de forma confiable.
TIPOS_VEHICULO_VALIDOS = ["moto", "auto", "camioneta", "camion"]

class RepartidorCrear(BaseModel):
    nombre: str
    dni: str
    tipo_vehiculo: str
    capacidad_maxima_kg: float

# Tope de la capacidad que declara un repartidor: un camión grande de carga lleva unas 30 t.
CAPACIDAD_MAXIMA_VEHICULO_KG = 40_000


class VehiculoActualizar(BaseModel):
    tipo_vehiculo: str
    capacidad_maxima_kg: float = Field(gt=0, le=CAPACIDAD_MAXIMA_VEHICULO_KG, allow_inf_nan=False)


class UbicacionActualizar(BaseModel):
    latitud: str
    longitud: str

#endpoint


# Un envío SIN el PIN: es lo que reciben el repartidor, el agricultor que entrega él mismo y el admin en los
# listados y en cada respuesta que devuelve un envío. El PIN (pin_entrega) es el código que el comprador le
# dicta en la puerta a quien se lo lleva, como prueba de que de verdad recibió el pedido: si quien lo lleva
# pudiera leerlo, podría marcar la entrega sin ver al comprador y cobrar. Solo lo ven el comprador dueño del
# pedido y el admin (EnvioConPin, en GET /envios/{pedido_id}).
class EnvioSalida(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    repartidor_id: uuid.UUID | None = None
    pedido_id: uuid.UUID
    estado: str | None = None
    transportista: str | None = None
    fecha_creacion: datetime | None = None
    repartidor_latitud: str | None = None
    repartidor_longitud: str | None = None
    liquidacion_confirmada: bool | None = None
    certificacion_confirmada: bool | None = None
    productor_id: uuid.UUID | None = None
    motivo_pendiente: str | None = None
    foto_entrega_url: str | None = None
    entrega_latitud: str | None = None
    entrega_longitud: str | None = None
    # Compradores lejanos
    modalidad_envio: str | None = None
    destino_ciudad: str | None = None
    sacos: int | None = None
    viaje_id: uuid.UUID | None = None
    saldo_pagado: bool | None = None
    agencia_nombre: str | None = None
    numero_guia: str | None = None
    fecha_despacho: datetime | None = None
    fecha_recibido: datetime | None = None
    # Pedidos directos: los lleva el propio agricultor
    origen: str | None = None
    confirmar_antes_de: datetime | None = None
    entregar_antes_de: datetime | None = None
    dia_entrega: date | None = None


class EnvioConPin(EnvioSalida):
    pin_entrega: str | None = None


class ResumenEntrega(BaseModel):
    """Lo que el repartidor ve de un pedido para decidir si acepta la propuesta (sin datos del comprador)."""
    distancia_km: float | None = None
    peso_total_kg: float | None = None
    costo_envio: float | None = None
    requiere_vehiculo_grande: bool | None = None


class PropuestaSalida(EnvioSalida):
    # None si Pedidos no respondió: la propuesta se muestra igual, solo sin estos datos.
    resumen: ResumenEntrega | None = None
    # Hasta cuándo puede responder el repartidor: después pasa al siguiente (logica_repartidores).
    responder_antes_de: datetime | None = None


class LineaPorEntregar(BaseModel):
    producto_id: uuid.UUID | None = None
    producto_nombre: str | None = None
    cantidad: float | None = None
    # None: en la unidad base del producto. Cuál es lo sabe Productos, y el agricultor la tiene en los suyos (producto_id).
    unidad: str | None = None


class PedidoPorEntregar(BaseModel):
    """Qué lleva el agricultor, a quién y dónde. Solo lo ve él, y un envío existe recién cuando el pedido está pagado."""
    comprador_nombre: str | None = None
    comprador_telefono: str | None = None
    destino_latitud: float | None = None
    destino_longitud: float | None = None
    costo_envio: float | None = None
    peso_total_kg: float | None = None
    items: list[LineaPorEntregar] = []


class EnvioPorEntregar(EnvioSalida):
    # None si Pedidos no respondió: el envío se muestra igual, solo sin estos datos.
    pedido: PedidoPorEntregar | None = None


class DiaDeEntrega(BaseModel):
    dia: date


def evento_envio_actualizado(envio) -> dict:
    """envio_actualizado con lo que Notificaciones necesita para escribirle al comprador un aviso claro (la ciudad, si
    va por agencia o en camión, la guía de la agencia): "en_destino" solo no le dice que tiene que pagar su saldo.
    Con productor_id, solo si lo lleva el propio agricultor: él se lo entrega, y a él se le paga el envío."""
    del_agricultor = {
        "productor_id": str(envio.productor_id),
        "dia_entrega": envio.dia_entrega.isoformat() if envio.dia_entrega else None,
    } if envio.lo_lleva_el_agricultor else {}
    return {
        **del_agricultor,
        "evento": "envio_actualizado",
        "pedido_id": str(envio.pedido_id),
        "estado": envio.estado,
        "modalidad_envio": envio.modalidad_envio or "local",
        "destino_ciudad": envio.destino_ciudad,
        "sacos": envio.sacos,
        "agencia_nombre": envio.agencia_nombre,
        "numero_guia": envio.numero_guia,
    }


@app.get("/salud")
def salud():
    return {"estado": "ok", "servicio": "transporte"}

# Solo los envíos del propio repartidor: antes devolvía TODOS los envíos (con su PIN y su ubicación) a
# cualquier repartidor.
@app.get("/envios", response_model=list[EnvioSalida])
def listar_envios(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = db.query(models.Repartidor).filter(
        models.Repartidor.usuario_id == usuario.get("sub")
    ).first()
    if not repartidor:
        return []
    return db.query(models.Envio).filter(models.Envio.repartidor_id == repartidor.id).all()

def _preguntar_a_pedidos(pedidos_ids, ruta, modelo) -> dict:
    """pedido_id -> modelo, pidiéndoselo a Pedidos por su ruta interna (con el secreto de servicio). Lo que no se pueda
    obtener queda fuera (el envío se muestra sin esos datos): si Pedidos no responde no se insiste con los demás, para no
    sumar un tiempo de espera por cada uno."""
    respuestas = {}
    try:
        with httpx.Client() as client:
            for pedido_id in pedidos_ids:
                resp = client.get(ruta(pedido_id), headers=cabecera_pedidos(), timeout=5)
                if resp.status_code == 200:
                    try:
                        respuestas[pedido_id] = modelo(**resp.json())
                    except (ValueError, TypeError):
                        pass
    except httpx.RequestError:
        pass
    return respuestas


#ENDPOINT PARA VER PROPUESTAS PENDIENTES
@app.get("/envios/propuestas", response_model=list[PropuestaSalida])
def mis_propuestas(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = db.query(models.Repartidor).filter(
        models.Repartidor.usuario_id == usuario.get("sub")
    ).first()
    if not repartidor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de repartidor")

    envios = db.query(models.Envio).filter(
        models.Envio.repartidor_id == repartidor.id,
        models.Envio.estado == "propuesto"
    ).all()
    resumenes = _preguntar_a_pedidos([e.pedido_id for e in envios],
                                     lambda pedido_id: f"{PEDIDOS_URL}/pedidos/interno/{pedido_id}/resumen-entrega", ResumenEntrega)
    propuestas = []
    for envio in envios:
        propuesta = PropuestaSalida.model_validate(envio)
        propuesta.resumen = resumenes.get(envio.pedido_id)
        propuesta.responder_antes_de = (envio.fecha_propuesta or envio.fecha_creacion) + timedelta(minutes=PLAZO_RESPUESTA_MINUTOS)
        propuestas.append(propuesta)
    return propuestas

PEDIDOS_URL = os.getenv("PEDIDOS_URL", "http://localhost:8003")
PRODUCTORES_URL = os.getenv("PRODUCTORES_URL", "http://localhost:8001")
QA_LIMPIEZA_SECRETO = os.getenv("QA_LIMPIEZA_SECRETO") or sys.exit("Falta la variable de entorno QA_LIMPIEZA_SECRETO: el servicio no arranca sin ella.")  # eliminar_envio, eliminar_repartidor (DELETE de limpieza QA)

MAX_INTENTOS_PIN = 5        # códigos incorrectos seguidos antes de bloquear la confirmación
BLOQUEO_PIN_MINUTOS = 15    # con 5 intentos cada 15 minutos, probar los 10.000 códigos toma semanas


def _pedido_interno(pedido_id) -> dict:
    """El pedido completo por la ruta interna de Pedidos (con el secreto de servicio). 503 si Pedidos no
    responde, 404 si no existe."""
    try:
        with httpx.Client() as client:
            resp = client.get(f"{PEDIDOS_URL}/pedidos/interno/{pedido_id}", headers=cabecera_pedidos(), timeout=5)
    except httpx.RequestError:
        raise HTTPException(status_code=503, detail="Servicio de Pedidos no disponible")
    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Pedido no encontrado")
    return resp.json()


def _autorizar_envio(envio, usuario: dict, db: Session, pedido: dict | None = None) -> bool:
    """Comprueba que quien pide puede ver este envío y devuelve si además puede ver su PIN.

    - admin: sí, con PIN.
    - comprador: solo si el pedido es suyo (se le pregunta a Pedidos), con PIN.
    - repartidor: solo si el envío está asignado a él, SIN PIN.
    Cualquier otro caso: 403 (el agricultor ve los que le toca llevar en GET /envios/por-entregar). Antes GET /envios/{pedido_id} y GET /envios/{id}/ruta eran públicos."""
    rol, sub = usuario.get("rol"), str(usuario.get("sub"))
    if rol == "admin":
        return True
    if rol == "comprador":
        pedido = pedido or _pedido_interno(envio.pedido_id)
        if str(pedido.get("usuario_id")) == sub:
            return True
    elif rol == "repartidor":
        repartidor = db.query(models.Repartidor).filter(models.Repartidor.usuario_id == sub).first()
        if repartidor and str(envio.repartidor_id) == str(repartidor.id):
            return False
    raise HTTPException(status_code=403, detail="No tienes permiso para ver este envío")

def _resolver_productor_autenticado(token: str):
    """Resuelve el Productor autenticado llamando a GET /productores/me con el mismo bearer
    token del caller — mismo patrón inline que ya usa Productos en varios de sus endpoints (ej.
    subir_imagen) para lo mismo. Sin circuit breaker a propósito: a diferencia de Productos (que
    llama a Productores en casi todos sus endpoints de escritura), Transporte lo llama poco: no es una
    dependencia de alto tráfico."""
    with httpx.Client() as client:
        try:
            resp = client.get(
                f"{PRODUCTORES_URL}/productores/me",
                headers={"Authorization": f"Bearer {token}"},
                timeout=5,
            )
        except httpx.RequestError:
            raise HTTPException(status_code=503, detail="Servicio de Productores no disponible")

    if resp.status_code != 200:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de productor")
    return resp.json()

@app.get("/envios/por-entregar", response_model=list[EnvioPorEntregar])
def envios_por_entregar(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor")),
                        credenciales: HTTPAuthorizationCredentials = Depends(security)):
    """Los pedidos que el agricultor tiene que llevar él mismo (los directos y los grandes del almacén que ningún
    repartidor puede cargar), con qué lleva, a quién y dónde. Sin el código del comprador. Primero el que vence antes."""
    productor = _resolver_productor_autenticado(credenciales.credentials)
    envios = (db.query(models.Envio)
              .filter(models.Envio.productor_id == productor["id"], models.Envio.repartidor_id.is_(None),
                      models.Envio.estado.in_(entrega_agricultor.EN_CURSO))
              .order_by(models.Envio.entregar_antes_de.asc().nulls_last(), models.Envio.fecha_creacion).all())
    pedidos = _preguntar_a_pedidos([e.pedido_id for e in envios],
                                   lambda pedido_id: f"{PEDIDOS_URL}/pedidos/interno/{pedido_id}", PedidoPorEntregar)
    por_entregar = [EnvioPorEntregar.model_validate(envio) for envio in envios]
    for envio in por_entregar:
        envio.pedido = pedidos.get(envio.pedido_id)
    return por_entregar


# Solo los que de verdad necesitan que el Admin registre un vehículo más grande (motivo_pendiente
# == "sin_capacidad_suficiente") — no los que simplemente esperan que se libere cualquier
# repartidor (motivo_pendiente == "sin_repartidor_disponible"), que no requieren ninguna acción
# del Admin y se resuelven solos apenas alguien quede disponible.
@app.get("/envios/pendientes-por-capacidad", response_model=list[EnvioSalida])
def envios_pendientes_por_capacidad(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    return db.query(models.Envio).filter(
        models.Envio.estado == "pendiente_asignacion",
        models.Envio.motivo_pendiente == "sin_capacidad_suficiente",
    ).all()

@app.get("/envios/{envio_id}/ruta")
def obtener_ruta(envio_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(verificar_token)):
    envio = db.query(models.Envio).filter(models.Envio.id == envio_id).first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado")

    # A Pedidos solo se le pregunta antes de autorizar cuando hace falta (el comprador: su pedido dice de
    # quién es); el resto se autoriza con la base de Transporte y el pedido se pide después, para la ruta.
    pedido = _pedido_interno(envio.pedido_id) if usuario.get("rol") == "comprador" else None
    _autorizar_envio(envio, usuario, db, pedido=pedido)
    if envio.lo_lleva_el_agricultor:
        return {"disponible": False, "mensaje": "Este pedido lo lleva el propio agricultor: su ubicación no se muestra en el mapa."}
    pedido = pedido or _pedido_interno(envio.pedido_id)

    if not pedido.get("destino_latitud") or not pedido.get("destino_longitud"):
        return {"disponible": False, "mensaje": "Este pedido no tiene coordenadas de destino registradas"}

    if not envio.repartidor_latitud or not envio.repartidor_longitud:
        return {"disponible": False, "mensaje": "El repartidor aún no ha compartido su ubicación"}

    distancia = calcular_distancia_km(
        envio.repartidor_latitud, envio.repartidor_longitud,
        pedido["destino_latitud"], pedido["destino_longitud"],
    )

    return {
        "disponible": True,
        "distancia_km": distancia,
        "tiempo_estimado_min": round(distancia / 25 * 60),  # asumiendo ~25 km/h promedio urbano/rural
        "origen": {"latitud": envio.repartidor_latitud, "longitud": envio.repartidor_longitud},
        "destino": {"latitud": pedido["destino_latitud"], "longitud": pedido["destino_longitud"]},
    }
@app.post("/envios/{envio_id}/aceptar", response_model=EnvioSalida)
def aceptar_propuesta(envio_id: str, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = db.query(models.Repartidor).filter(
        models.Repartidor.usuario_id == usuario.get("sub")
    ).first()
    if not repartidor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de repartidor")

    # Bloqueada: si el admin la cancela a la vez, una de las dos espera a la otra (y aceptar ve el "cancelado").
    envio = db.query(models.Envio).filter(models.Envio.id == envio_id).with_for_update().first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    if str(envio.repartidor_id) != str(repartidor.id):
        raise HTTPException(status_code=403, detail="Esta propuesta no es tuya")
    if envio.estado != "propuesto":
        raise HTTPException(status_code=409, detail="Esta propuesta ya no está disponible")
    # Un envío nuevo ya solo nace con el pago confirmado (rabbitmq_consumer.py), pero los creados antes de ese
    # arreglo nacían con el pedido: esto evita que se acepte, se entregue y se liquide un pedido sin pagar.
    if _pedido_interno(envio.pedido_id).get("estado") != "confirmado":
        raise HTTPException(status_code=409, detail="El pago de este pedido todavía no está confirmado: no se puede aceptar")

    envio.estado = "asignado"
    registrar_evento(db, "envio_actualizado", evento_envio_actualizado(envio))
    db.commit()
    db.refresh(envio)
    return envio


@app.post("/envios/{envio_id}/rechazar")
def rechazar_propuesta(envio_id: str, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = db.query(models.Repartidor).filter(
        models.Repartidor.usuario_id == usuario.get("sub")
    ).first()
    if not repartidor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de repartidor")

    # Bloqueada, como al aceptar: si el admin la cancela a la vez, rechazarla no la revive.
    envio = db.query(models.Envio).filter(models.Envio.id == envio_id).with_for_update().first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    if str(envio.repartidor_id) != str(repartidor.id):
        raise HTTPException(status_code=403, detail="Esta propuesta no es tuya")
    if envio.estado != "propuesto":
        raise HTTPException(status_code=409, detail="Esta propuesta ya no está disponible")

    # Se guarda ANTES de reasignar (misma transacción que el cambio de estado de abajo): a
    # partir de acá, este repartidor queda excluido de este envío para siempre, no solo para
    # este intento — proponer_envio_a_repartidor consulta esta tabla completa, no un ID puntual.
    db.add(models.EnvioRechazo(envio_id=envio.id, repartidor_id=repartidor.id))

    repartidor.estado_disponibilidad = "disponible"
    envio.repartidor_id = None
    envio.estado = "pendiente_asignacion"
    db.commit()

    proponer_envio_a_repartidor(envio.id, db, excluir_id=repartidor.id)
    # El repartidor que acaba de rechazar sigue "disponible" — puede tomar OTRO envío huérfano
    # más antiguo que este (si lo hay). excluir_id evita que, si el envío de arriba no encontró
    # a nadie más y volvió a quedar huérfano, este mismo disparador se lo re-ofrezca de
    # inmediato al mismo repartidor que lo acaba de rechazar.
    intentar_resolver_envio_huerfano(db, excluir_id=repartidor.id)

    return {"mensaje": "Propuesta rechazada, se ofreció a otro repartidor"}

@app.get("/envios/{pedido_id}")
def obtener_envio(pedido_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(verificar_token)):
    envio = db.query(models.Envio).filter(models.Envio.pedido_id == pedido_id).first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado para ese pedido")
    ve_el_pin = _autorizar_envio(envio, usuario, db)
    modelo = EnvioConPin if ve_el_pin else EnvioSalida
    datos = modelo.model_validate(envio).model_dump(mode="json")
    if envio.lo_lleva_el_agricultor and usuario.get("rol") != "admin":
        # Dónde estaba el agricultor al marcar la entrega puede ser su casa: eso solo lo ve el admin.
        datos.update(entrega_latitud=None, entrega_longitud=None)
    if envio.viaje_id:
        viaje = db.query(models.Viaje).filter(models.Viaje.id == envio.viaje_id).first()
        datos["viaje"] = logica_viajes.resumen_de_viaje(db, viaje) if viaje else None
    return datos

@app.delete("/envios/{envio_id}")
def eliminar_envio(envio_id: str, db: Session = Depends(get_db), x_servicio_secreto: str = Header(None)):
    if not secreto_de_servicio_valido(x_servicio_secreto, QA_LIMPIEZA_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    envio = db.query(models.Envio).filter(models.Envio.id == envio_id).first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado")

    db.delete(envio)
    db.commit()
    return {"mensaje": "Envío eliminado"}

def _cerrar_viaje_si_termino(db: Session, viaje_id):
    """Cuando el último envío de un viaje se entrega, el viaje se completa y el transportista queda libre. Uno cancelado
    conserva su viaje_id, pero ya no hay nada que entregar: no cuenta."""
    viaje = db.query(models.Viaje).filter(models.Viaje.id == viaje_id).first()
    if not viaje:
        return
    pendientes = db.query(models.Envio).filter(models.Envio.viaje_id == viaje_id,
                                               models.Envio.estado.notin_(("entregado", "cancelado"))).count()
    if pendientes:
        return
    viaje.estado = "completado"
    viaje.fecha_cierre = datetime.utcnow()
    if viaje.transportista_id:
        transportista = db.query(models.Repartidor).filter(models.Repartidor.id == viaje.transportista_id).first()
        if transportista:
            transportista.estado_disponibilidad = "disponible"
    db.commit()


def _liquidar_al_repartidor(db: Session, envio: models.Envio):
    """Mismo criterio no intrusivo de siempre: un fallo queda para reintento_liquidacion_repartidor.py."""
    try:
        notificar_liquidacion_repartidor(db, envio)
        db.commit()
    except Exception:
        db.rollback()
        logger.error("No se pudo confirmar la liquidación del repartidor para el pedido %s (queda pendiente para el reintento)",
                     envio.pedido_id, exc_info=True)


def _efectos_post_entrega(db: Session, envio: models.Envio):
    """Lo que sigue a una entrega confirmada (confirmar_entrega), la haya hecho un repartidor o el propio agricultor. Lo
    que gana el agricultor no va aquí: lo liquida Pagos al recibir el aviso de la entrega (envio_actualizado)."""
    # Solo si hubo repartidor (el que lleva el propio agricultor no tiene): si no, no hay a quién
    # liberar ni a quién buscarle un huérfano nuevo, porque nadie quedó libre.
    if envio.viaje_id:
        _cerrar_viaje_si_termino(db, envio.viaje_id)
    elif envio.repartidor_id:
        repartidor_envio = db.query(models.Repartidor).filter(
            models.Repartidor.id == envio.repartidor_id
        ).first()
        if repartidor_envio:
            repartidor_envio.estado_disponibilidad = "disponible"
            db.commit()
            # Disparador inmediato: este repartidor recién quedó libre, revisa si hay algún
            # envío huérfano esperando (el más antiguo primero) e intenta resolverlo ahora
            # mismo, sin esperar al job periódico de reintento_huerfanos.py.
            intentar_resolver_envio_huerfano(db)

    # TODO: "verificado_punto_venta" quedó a medias — falta geofencing y disparo automático real.
    # Un fallo acá no bloquea nada ni deshace la entrega ya confirmada — igual que con la
    # liquidación de repartidor de abajo, queda un rastro reintentable:
    # envio.certificacion_confirmada sigue en False y reintento_certificacion.py lo va a
    # reintentar cada INTERVALO_SEGUNDOS hasta que Certificación responda. Se dispara igual sin
    # importar quién marcó la entrega (repartidor o productor): la trazabilidad del producto no
    # depende de quién lo entregó.
    try:
        notificar_entrega_a_certificacion(db, envio)
        db.commit()
    except Exception:
        db.rollback()
        logger.error(
            "No se pudo notificar a Certificación para el pedido %s (queda pendiente para el reintento)",
            envio.pedido_id,
            exc_info=True,
        )

    # Mismo guard que arriba: sin repartidor no hay a quién liquidarle el envío — mandar
    # "repartidor_id": "None" a Pagos crearía una liquidación basura para un repartidor que nunca existió.
    if envio.repartidor_id:
        # Mismo criterio no intrusivo que arriba: un fallo acá no bloquea nada ni deshace la
        # entrega ya confirmada. envio.liquidacion_confirmada sigue en False y
        # reintento_liquidacion_repartidor.py lo va a reintentar cada INTERVALO_SEGUNDOS hasta que
        # Pagos responda.
        try:
            notificar_liquidacion_repartidor(db, envio)
            db.commit()
        except Exception:
            db.rollback()
            logger.error(
                "No se pudo confirmar la liquidación del repartidor para el pedido %s (queda pendiente para el reintento)",
                envio.pedido_id,
                exc_info=True,
            )


def _envio_que_lleva(db: Session, envio_id, usuario: dict, credenciales) -> models.Envio:
    """El envío que lleva quien lo pide (un repartidor, o el agricultor que entrega él mismo), con su fila bloqueada: dos
    cambios a la vez se turnan, también con la cancelación del admin y con un plazo que vence. 404 si no existe, 403 si lo
    lleva otro y 409 si se canceló."""
    es_agricultor = usuario.get("rol") == "productor"
    # Antes de bloquear: el agricultor se pregunta a otro servicio.
    quien = _resolver_productor_autenticado(credenciales.credentials)["id"] if es_agricultor else _repartidor_de(usuario, db).id
    envio = db.query(models.Envio).filter(models.Envio.id == envio_id).with_for_update().first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    lo_lleva = (envio.productor_id if envio.lo_lleva_el_agricultor else None) if es_agricultor else envio.repartidor_id
    if str(lo_lleva) != str(quien):
        raise HTTPException(status_code=403, detail="Este envío no es tuyo: lo lleva otra persona")
    if envio.estado == "cancelado":
        raise HTTPException(status_code=409, detail="Este pedido se canceló: ya no hay que llevarlo.")
    return envio


@app.post("/envios/{envio_id}/confirmar", response_model=EnvioSalida)
def confirmar_dia_de_entrega(envio_id: uuid.UUID, datos: DiaDeEntrega, db: Session = Depends(get_db),
                             usuario: dict = Depends(requiere_rol("productor")),
                             credenciales: HTTPAuthorizationCredentials = Depends(security)):
    """El agricultor confirma un pedido directo diciendo qué día lo lleva. Lo puede cambiar mientras no haya salido."""
    envio = _envio_que_lleva(db, envio_id, usuario, credenciales)
    if entrega_agricultor.confirmar_dia(envio, datos.dia):
        registrar_evento(db, "envio_actualizado", evento_envio_actualizado(envio))
    db.commit()
    db.refresh(envio)
    return envio


@app.patch("/envios/{envio_id}/estado", response_model=EnvioSalida)
def actualizar_estado(
    envio_id: uuid.UUID,
    datos: EstadoEnvio,
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("repartidor", "productor")),
    credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """«Ya salí con el pedido»: el único estado que quien lo lleva marca sin evidencia. Los demás tienen su propia ruta: la
    entrega pide el código del comprador y una foto; la agencia, su guía y su foto; el camión sale y llega con su viaje."""
    if datos.estado == "entregado":
        raise HTTPException(
            status_code=400,
            detail="Para marcar un envío como entregado usa POST /envios/{id}/entregar con el código del comprador y una foto.",
        )
    if datos.estado != "en_camino":
        raise HTTPException(status_code=422, detail="Aquí solo se marca que el pedido ya salió (en_camino).")

    envio = _envio_que_lleva(db, envio_id, usuario, credenciales)
    if envio.estado == "en_camino":
        return envio  # ya lo había marcado: repetirlo no avisa otra vez al comprador
    if envio.lo_lleva_el_agricultor:
        entrega_agricultor.comprobar_que_puede_salir(envio)
    elif envio.estado != "asignado":
        raise HTTPException(status_code=409, detail="Este envío no está listo para salir.")

    envio.estado = "en_camino"
    registrar_evento(db, "envio_actualizado", evento_envio_actualizado(envio))
    db.commit()
    db.refresh(envio)
    return envio


def _comprobar_que_se_puede_entregar(envio) -> None:
    """409 si a este envío todavía no le toca (o no le corresponde) entregarse con el código del comprador."""
    if envio.lo_lleva_el_agricultor:
        entrega_agricultor.comprobar_que_puede_entregar(envio)
    elif envio.modalidad_envio == "agencia":
        raise HTTPException(status_code=409, detail="Este pedido va por agencia: regístralo con \"Dejé el pedido en la agencia\".")
    elif envio.modalidad_envio == "camion":
        if envio.estado != "en_destino":
            raise HTTPException(status_code=409, detail="Marca primero que el camión llegó a la ciudad.")
        if not envio.saldo_pagado:
            raise HTTPException(status_code=409, detail="El comprador todavía no pagó el saldo (30%): no descargues hasta que el sistema lo confirme.")
    elif envio.estado not in ("asignado", "en_camino"):
        raise HTTPException(status_code=409, detail="Este envío no está en un estado que permita confirmar la entrega")


def _comprobar_codigo(db: Session, envio, pin: str) -> None:
    """El código que el comprador dicta en la puerta. Con la fila del envío bloqueada: dos intentos a la vez se turnan en vez
    de leer el mismo contador de fallos (sin esto, mandar muchos códigos en paralelo esquivaba el tope). Sin el tope, quien
    lo lleva podía probar los 10.000 códigos posibles y marcar la entrega sin ver al comprador. La comparación va en tiempo
    constante."""
    ahora = datetime.utcnow()
    if envio.pin_bloqueado_hasta and envio.pin_bloqueado_hasta > ahora:
        minutos = -(-int((envio.pin_bloqueado_hasta - ahora).total_seconds()) // 60)
        raise HTTPException(
            status_code=429,
            detail=f"Demasiados códigos incorrectos. Vuelve a intentarlo en {max(minutos, 1)} minuto(s).",
        )
    if envio.pin_entrega and hmac.compare_digest(pin.encode("utf-8"), envio.pin_entrega.encode("utf-8")):
        return
    envio.pin_intentos_fallidos = (envio.pin_intentos_fallidos or 0) + 1
    restantes = MAX_INTENTOS_PIN - envio.pin_intentos_fallidos
    if restantes <= 0:
        # El intento que agota el tope ya responde 429: se ve al momento, no en el siguiente intento.
        envio.pin_bloqueado_hasta = ahora + timedelta(minutes=BLOQUEO_PIN_MINUTOS)
        envio.pin_intentos_fallidos = 0
        db.commit()
        raise HTTPException(
            status_code=429,
            detail=f"Demasiados códigos incorrectos. Por seguridad, la confirmación de este envío se bloqueó {BLOQUEO_PIN_MINUTOS} minutos.",
        )
    db.commit()
    raise HTTPException(
        status_code=400,
        detail=f"El código no coincide con el que le dieron al comprador. Te quedan {restantes} intento{'s' if restantes != 1 else ''} antes de que se bloquee.",
    )


@app.post("/envios/{envio_id}/entregar", response_model=EnvioSalida)
def confirmar_entrega(
    envio_id: uuid.UUID,
    pin: str = Form(...),
    foto: UploadFile = File(...),
    latitud: str | None = Form(None),
    longitud: str | None = Form(None),
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("repartidor", "productor")),
    credenciales: HTTPAuthorizationCredentials = Depends(security),
):
    """La única manera de cerrar una entrega, la haga un repartidor o el propio agricultor: el código que el comprador le
    dicta en la puerta (ver pin_entrega, generado al crear el envío) y una foto de lo entregado. La ubicación acompaña si la
    hay y nunca bloquea: la del repartidor es la última que venía mandando (PATCH /ubicacion), copiada antes de que siga
    cambiando con el siguiente envío; la del agricultor, la de su celular en ese momento (latitud y longitud, opcionales)."""
    if foto.content_type not in ["image/jpeg", "image/png", "image/webp"]:
        raise HTTPException(status_code=422, detail="Solo se permiten imágenes JPEG, PNG o WEBP")
    # Tamaño y contenido reales (ver comun/imagenes.py), antes de tocar la base: una foto inválida no gasta un intento
    # del código ni cambia nada.
    datos_foto, tipo_foto = leer_imagen_validada(foto)

    envio = _envio_que_lleva(db, envio_id, usuario, credenciales)
    _comprobar_que_se_puede_entregar(envio)
    _comprobar_codigo(db, envio, pin)

    try:
        url_foto = subir_foto_entrega(io.BytesIO(datos_foto), tipo_foto)
    except Exception:
        raise HTTPException(status_code=502, detail="No se pudo subir la foto al almacenamiento")

    donde = (entrega_agricultor.ubicacion_al_entregar(latitud, longitud) if envio.lo_lleva_el_agricultor
             else (envio.repartidor_latitud, envio.repartidor_longitud))
    envio.estado = "entregado"
    envio.foto_entrega_url = url_foto
    envio.entrega_latitud, envio.entrega_longitud = donde
    envio.pin_intentos_fallidos = 0
    envio.pin_bloqueado_hasta = None
    registrar_evento(db, "envio_actualizado", evento_envio_actualizado(envio))
    db.commit()
    db.refresh(envio)

    _efectos_post_entrega(db, envio)

    return envio

# ============ Compradores lejanos (decisiones del usuario, 2026-10-03) ============

# ---- Por agencia de carga: el repartidor deja el pedido en la agencia y el comprador confirma que lo recogió ----
NUMERO_GUIA = re.compile(r"^[A-Za-z0-9-]{3,40}$")


def _repartidor_de(usuario: dict, db: Session) -> models.Repartidor:
    repartidor = db.query(models.Repartidor).filter(models.Repartidor.usuario_id == usuario.get("sub")).first()
    if not repartidor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de repartidor")
    return repartidor


@app.post("/envios/{envio_id}/despachar-agencia", response_model=EnvioSalida)
def despachar_en_agencia(
    envio_id: uuid.UUID,
    agencia: str = Form(...),
    numero_guia: str = Form(...),
    foto: UploadFile = File(...),
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("repartidor")),
):
    agencia = " ".join((agencia or "").split())
    numero_guia = (numero_guia or "").strip()
    if not 2 <= len(agencia) <= 60:
        raise HTTPException(status_code=422, detail="Escribe el nombre de la agencia (por ejemplo, Shalom).")
    if not NUMERO_GUIA.match(numero_guia):
        raise HTTPException(status_code=422, detail="El número de guía tiene de 3 a 40 letras, números o guiones: está en el comprobante de la agencia.")
    datos_foto, tipo_foto = leer_imagen_validada(foto)
    repartidor = _repartidor_de(usuario, db)
    envio = db.query(models.Envio).filter(models.Envio.id == envio_id).with_for_update().first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    if str(envio.repartidor_id) != str(repartidor.id):
        raise HTTPException(status_code=403, detail="Este envío no es tuyo")
    if envio.modalidad_envio != "agencia":
        raise HTTPException(status_code=409, detail="Este pedido no va por agencia")
    if envio.estado not in ("asignado", "en_camino"):
        raise HTTPException(status_code=409, detail="Este envío no está en camino a la agencia")
    try:
        url_foto = subir_foto_entrega(io.BytesIO(datos_foto), tipo_foto)
    except Exception:
        raise HTTPException(status_code=502, detail="No se pudo subir la foto al almacenamiento")
    envio.estado = "en_agencia"
    envio.agencia_nombre = agencia
    envio.numero_guia = numero_guia
    envio.foto_guia_url = url_foto
    envio.fecha_despacho = datetime.utcnow()
    registrar_evento(db, "envio_actualizado", evento_envio_actualizado(envio))
    db.commit()
    db.refresh(envio)
    # Su parte terminó: queda libre para otro envío y se le liquida su tramo.
    repartidor.estado_disponibilidad = "disponible"
    db.commit()
    intentar_resolver_envio_huerfano(db)
    _liquidar_al_repartidor(db, envio)
    return envio


@app.post("/envios/{envio_id}/recibido", response_model=EnvioSalida)
def confirmar_que_lo_recogi(envio_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(verificar_token)):
    """El comprador (o el admin) confirma que recogió en la agencia de su ciudad el pedido que se mandó por agencia."""
    if usuario.get("rol") not in ("comprador", "admin"):
        raise HTTPException(status_code=403, detail="Solo el comprador confirma que recogió su pedido")
    envio = db.query(models.Envio).filter(models.Envio.id == envio_id).with_for_update().first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    _autorizar_envio(envio, usuario, db)
    if envio.estado != "en_agencia":
        raise HTTPException(status_code=409, detail="Este pedido todavía no está en la agencia (o ya lo confirmaste)")
    envio.estado = "entregado"
    envio.fecha_recibido = datetime.utcnow()
    registrar_evento(db, "envio_actualizado", evento_envio_actualizado(envio))
    db.commit()
    db.refresh(envio)
    try:
        notificar_entrega_a_certificacion(db, envio)
        db.commit()
    except Exception:
        db.rollback()
        logger.error("No se pudo notificar a Certificación para el pedido %s (queda pendiente para el reintento)",
                     envio.pedido_id, exc_info=True)
    return envio


# ---- Transportistas de carga: documentos que revisa el admin ----
PLACA = re.compile(r"^[A-Z0-9]{3}-?[A-Z0-9]{3}$")
LICENCIA = re.compile(r"^[A-Z0-9-]{6,15}$")
KG_MINIMOS_PARA_CARGA = 2500  # 50 sacos de 50 kg: el mínimo de un comprador lejano
DOCUMENTOS_DE_CARGA = {"licencia": ("doc_licencia_objeto", "doc_licencia_tipo"),
                       "tarjeta": ("doc_tarjeta_objeto", "doc_tarjeta_tipo"),
                       "soat": ("doc_soat_objeto", "doc_soat_tipo")}


def _transportista_para_admin(r: models.Repartidor) -> dict:
    return {"id": str(r.id), "nombre": r.nombre, "dni": r.dni, "tipo_vehiculo": r.tipo_vehiculo,
            "capacidad_maxima_kg": float(r.capacidad_maxima_kg) if r.capacidad_maxima_kg is not None else None,
            "placa": r.placa, "licencia_numero": r.licencia_numero, "estado_disponibilidad": r.estado_disponibilidad,
            "verificacion_estado": r.verificacion_estado, "verificacion_motivo": r.verificacion_motivo,
            "fecha_documentos": r.fecha_documentos, "documentos": {cual: getattr(r, campos[1]) for cual, campos in DOCUMENTOS_DE_CARGA.items()}}


@app.post("/repartidores/me/carga")
def enviar_documentos_de_carga(
    placa: str = Form(...),
    licencia_numero: str = Form(...),
    licencia: UploadFile = File(...),
    tarjeta_propiedad: UploadFile = File(...),
    soat: UploadFile = File(...),
    db: Session = Depends(get_db),
    usuario: dict = Depends(requiere_rol("repartidor")),
):
    repartidor = _repartidor_de(usuario, db)
    placa = (placa or "").strip().upper().replace(" ", "")
    licencia_numero = (licencia_numero or "").strip().upper().replace(" ", "")
    if not PLACA.match(placa):
        raise HTTPException(status_code=422, detail="La placa son 6 letras o números (por ejemplo ABC-123).")
    if not LICENCIA.match(licencia_numero):
        raise HTTPException(status_code=422, detail="Escribe el número de tu licencia de conducir (6 a 15 letras o números).")
    if repartidor.capacidad_maxima_kg is None or float(repartidor.capacidad_maxima_kg) < KG_MINIMOS_PARA_CARGA:
        raise HTTPException(status_code=422, detail=f"Para viajes de carga el vehículo debe llevar al menos {KG_MINIMOS_PARA_CARGA} kg (50 sacos). Actualiza la capacidad de tu vehículo.")
    leidos = {cual: leer_documento_validado(archivo) for cual, archivo in
              (("licencia", licencia), ("tarjeta", tarjeta_propiedad), ("soat", soat))}
    try:
        objetos = {cual: subir_documento_transportista(datos, tipo) for cual, (datos, tipo) in leidos.items()}
    except Exception:
        logger.error("No se pudieron guardar los documentos de carga del repartidor %s", repartidor.id, exc_info=True)
        raise HTTPException(status_code=502, detail="No se pudieron guardar los documentos. Intenta de nuevo en unos momentos.")
    for cual, (campo_objeto, campo_tipo) in DOCUMENTOS_DE_CARGA.items():
        setattr(repartidor, campo_objeto, objetos[cual])
        setattr(repartidor, campo_tipo, leidos[cual][1])
    repartidor.transportista_carga = True
    repartidor.placa = placa
    repartidor.licencia_numero = licencia_numero
    repartidor.verificacion_estado = "pendiente"
    repartidor.verificacion_motivo = None
    repartidor.fecha_documentos = datetime.utcnow()
    db.commit()
    return {"verificacion_estado": "pendiente"}


# El nombre de unos repartidores, para el admin (en "Pagos por hacer" sale quién es cada uno aunque todavía no haya
# registrado su cuenta de cobro).
@app.get("/repartidores/admin/nombres")
def nombres_de_repartidores(ids: str, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    try:
        buscados = [uuid.UUID(i) for i in ids.split(",") if i.strip()][:100]
    except ValueError:
        raise HTTPException(status_code=422, detail="ids debe ser una lista de UUID separados por comas")
    repartidores = db.query(models.Repartidor).filter(models.Repartidor.id.in_(buscados)).all() if buscados else []
    return {str(r.id): r.nombre for r in repartidores}


@app.get("/repartidores/admin/transportistas")
def listar_transportistas(estado: str = "pendiente", db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    consulta = db.query(models.Repartidor).filter(models.Repartidor.transportista_carga.is_(True))
    if estado != "todos":
        consulta = consulta.filter(models.Repartidor.verificacion_estado == estado)
    return [_transportista_para_admin(r) for r in consulta.order_by(models.Repartidor.fecha_documentos).all()]


def _transportista_o_404(db: Session, repartidor_id) -> models.Repartidor:
    r = db.query(models.Repartidor).filter(models.Repartidor.id == repartidor_id, models.Repartidor.transportista_carga.is_(True)).first()
    if not r:
        raise HTTPException(status_code=404, detail="Transportista no encontrado")
    return r


@app.get("/repartidores/admin/transportistas/{repartidor_id}/documento/{cual}")
def ver_documento_de_carga(repartidor_id: uuid.UUID, cual: str, db: Session = Depends(get_db),
                           usuario: dict = Depends(requiere_rol("admin"))):
    if cual not in DOCUMENTOS_DE_CARGA:
        raise HTTPException(status_code=404, detail="El documento es 'licencia', 'tarjeta' o 'soat'")
    r = _transportista_o_404(db, repartidor_id)
    campo_objeto, campo_tipo = DOCUMENTOS_DE_CARGA[cual]
    try:
        datos = leer_documento_transportista(getattr(r, campo_objeto))
    except Exception:
        logger.error("No se pudo leer el documento %s del transportista %s", cual, repartidor_id, exc_info=True)
        raise HTTPException(status_code=502, detail="No se pudo leer el documento. Intenta de nuevo en unos momentos.")
    return Response(content=datos, media_type=getattr(r, campo_tipo), headers={"Cache-Control": "no-store"})


class RechazoDocumentos(BaseModel):
    motivo: str


@app.post("/repartidores/admin/transportistas/{repartidor_id}/verificar")
def verificar_transportista(repartidor_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    r = _transportista_o_404(db, repartidor_id)
    r.verificacion_estado = "verificado"
    r.verificacion_motivo = None
    r.verificado_por = usuario.get("sub")
    r.fecha_verificacion = datetime.utcnow()
    db.commit()
    return _transportista_para_admin(r)


@app.post("/repartidores/admin/transportistas/{repartidor_id}/rechazar")
def rechazar_transportista(repartidor_id: uuid.UUID, datos: RechazoDocumentos, db: Session = Depends(get_db),
                           usuario: dict = Depends(requiere_rol("admin"))):
    motivo = " ".join((datos.motivo or "").split())
    if not 3 <= len(motivo) <= 300:
        raise HTTPException(status_code=422, detail="Escribe el motivo (lo verá el transportista).")
    r = _transportista_o_404(db, repartidor_id)
    r.verificacion_estado = "rechazado"
    r.verificacion_motivo = motivo
    r.verificado_por = usuario.get("sub")
    r.fecha_verificacion = datetime.utcnow()
    db.commit()
    return _transportista_para_admin(r)


# ---- Viajes compartidos (logica_viajes.py) ----
def _viaje_para_mostrar(db: Session, viaje: models.Viaje, con_envios: bool = True) -> dict:
    datos = logica_viajes.resumen_de_viaje(db, viaje)
    transportista = db.query(models.Repartidor).filter(models.Repartidor.id == viaje.transportista_id).first() if viaje.transportista_id else None
    datos["transportista"] = ({"id": str(transportista.id), "nombre": transportista.nombre, "placa": transportista.placa,
                               "capacidad_maxima_kg": float(transportista.capacidad_maxima_kg or 0)} if transportista else None)
    if con_envios:
        datos["envios"] = [{"id": str(e.id), "pedido_id": str(e.pedido_id), "sacos": e.sacos, "estado": e.estado,
                            "saldo_pagado": bool(e.saldo_pagado)}
                           for e in db.query(models.Envio).filter(models.Envio.viaje_id == viaje.id).all()]
    return datos


def _viaje_o_404(db: Session, viaje_id) -> models.Viaje:
    viaje = db.query(models.Viaje).filter(models.Viaje.id == viaje_id).with_for_update().first()
    if not viaje:
        raise HTTPException(status_code=404, detail="Viaje no encontrado")
    return viaje


@app.get("/viajes")
def listar_viajes(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    viajes = db.query(models.Viaje).filter(models.Viaje.estado != "completado").order_by(models.Viaje.fecha_creacion).all()
    return [_viaje_para_mostrar(db, v) for v in viajes]


@app.get("/viajes/mios")
def mis_viajes(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = _repartidor_de(usuario, db)
    viajes = (db.query(models.Viaje).filter(models.Viaje.transportista_id == repartidor.id, models.Viaje.estado != "completado")
              .order_by(models.Viaje.fecha_creacion).all())
    return [_viaje_para_mostrar(db, v) for v in viajes]


class AsignarTransportista(BaseModel):
    transportista_id: uuid.UUID


@app.post("/viajes/{viaje_id}/asignar")
def asignar_transportista(viaje_id: uuid.UUID, datos: AsignarTransportista, db: Session = Depends(get_db),
                          usuario: dict = Depends(requiere_rol("admin"))):
    viaje = _viaje_o_404(db, viaje_id)
    if viaje.estado not in ("abierto", "listo"):
        raise HTTPException(status_code=409, detail="Este viaje ya salió")
    transportista = db.query(models.Repartidor).filter(models.Repartidor.id == datos.transportista_id).first()
    if not transportista or transportista.verificacion_estado != "verificado":
        raise HTTPException(status_code=422, detail="Solo se asigna un transportista de carga con sus documentos verificados.")
    if float(transportista.capacidad_maxima_kg or 0) < logica_viajes.sacos_cargados(db, viaje) * 50:
        raise HTTPException(status_code=422, detail="El vehículo de ese transportista no carga todos los sacos de este viaje.")
    viaje.transportista_id = transportista.id
    db.commit()
    return _viaje_para_mostrar(db, viaje)


class SalidaDeViaje(BaseModel):
    forzar: bool = False  # el admin puede hacerlo salir antes de juntar el % (p. ej. un pedido urgente que paga el viaje)


@app.post("/viajes/{viaje_id}/salir")
def salir_de_viaje(viaje_id: uuid.UUID, datos: SalidaDeViaje = SalidaDeViaje(), db: Session = Depends(get_db),
                   usuario: dict = Depends(requiere_rol("admin", "repartidor"))):
    viaje = _viaje_o_404(db, viaje_id)
    if usuario.get("rol") == "repartidor" and str(viaje.transportista_id) != str(_repartidor_de(usuario, db).id):
        raise HTTPException(status_code=403, detail="Este viaje no es tuyo")
    if not viaje.transportista_id:
        raise HTTPException(status_code=409, detail="Asígnale primero un transportista verificado.")
    if viaje.estado == "abierto" and not (datos.forzar and usuario.get("rol") == "admin"):
        raise HTTPException(status_code=409, detail=f"El camión sale al juntar {viaje.sacos_para_salir} sacos; lleva {logica_viajes.sacos_cargados(db, viaje)}.")
    if viaje.estado not in ("abierto", "listo"):
        raise HTTPException(status_code=409, detail="Este viaje ya salió")
    viaje.estado = "en_ruta"
    viaje.fecha_salida = datetime.utcnow()
    transportista = db.query(models.Repartidor).filter(models.Repartidor.id == viaje.transportista_id).first()
    transportista.estado_disponibilidad = "ocupado"
    # Solo los que siguen en pie: uno cancelado conserva su viaje_id y no debe revivir (bloqueados, por la cancelación).
    envios = (db.query(models.Envio).filter(models.Envio.viaje_id == viaje.id, models.Envio.estado != "cancelado")
              .with_for_update().all())
    for envio in envios:
        envio.repartidor_id = viaje.transportista_id
        envio.estado = "en_camino"
        registrar_evento(db, "envio_actualizado", evento_envio_actualizado(envio))
    db.commit()
    return _viaje_para_mostrar(db, viaje)


@app.post("/viajes/{viaje_id}/llegar")
def llegar_a_destino(viaje_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    """El camión llegó a la ciudad: cada comprador paga su saldo y recién ahí se descarga (con su PIN)."""
    viaje = _viaje_o_404(db, viaje_id)
    if str(viaje.transportista_id) != str(_repartidor_de(usuario, db).id):
        raise HTTPException(status_code=403, detail="Este viaje no es tuyo")
    if viaje.estado != "en_ruta":
        raise HTTPException(status_code=409, detail="Este viaje no está en ruta")
    viaje.estado = "llegado"
    viaje.fecha_llegada = datetime.utcnow()
    envios = db.query(models.Envio).filter(models.Envio.viaje_id == viaje.id, models.Envio.estado == "en_camino").all()
    for envio in envios:
        envio.estado = "en_destino"
        registrar_evento(db, "envio_actualizado", evento_envio_actualizado(envio))
    db.commit()
    return _viaje_para_mostrar(db, viaje)


@app.post("/repartidores")
def crear_repartidor(datos: RepartidorCrear, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    if not datos.dni.isdigit() or len(datos.dni) != 8:
        raise HTTPException(status_code=422, detail="El DNI debe tener exactamente 8 dígitos numéricos")

    if datos.tipo_vehiculo not in TIPOS_VEHICULO_VALIDOS:
        raise HTTPException(
            status_code=422,
            detail=f"El tipo de vehículo debe ser uno de: {', '.join(TIPOS_VEHICULO_VALIDOS)}",
        )

    if datos.capacidad_maxima_kg <= 0:
        raise HTTPException(status_code=422, detail="La capacidad máxima debe ser mayor a 0 kg")

    usuario_id = usuario.get("sub")
    existente = db.query(models.Repartidor).filter(models.Repartidor.usuario_id == usuario_id).first()
    if existente:
        raise HTTPException(status_code=409, detail="Ya tienes un perfil de repartidor registrado")

    nuevo = models.Repartidor(
        usuario_id=usuario_id,
        nombre=datos.nombre,
        dni=datos.dni,
        tipo_vehiculo=datos.tipo_vehiculo,
        capacidad_maxima_kg=datos.capacidad_maxima_kg,
    )
    db.add(nuevo)
    db.commit()
    db.refresh(nuevo)
    # Un repartidor recién registrado arranca "disponible" (default del modelo) — es otra forma
    # más de que uno "se libere", así que dispara el mismo intento inmediato. No estaba en la
    # lista original de lugares donde esto pasa, pero es el mismo principio aplicado de forma
    # consistente, y es justo lo que hace falta para el caso de prueba de "registrar uno nuevo".
    intentar_resolver_envio_huerfano(db)
    # Y también lo que quedó para entrega directa porque nadie tenía espacio (hallazgo de la validación del 2026-10-13).
    reofrecer_entregas_directas(db)
    return nuevo


@app.get("/repartidores/me")
def mi_perfil_repartidor(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = db.query(models.Repartidor).filter(
        models.Repartidor.usuario_id == usuario.get("sub")
    ).first()
    if not repartidor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de repartidor. Créalo primero.")
    return repartidor

# El repartidor cambia de vehículo (o corrige su capacidad). Antes no había cómo: en la validación con usuarios del
# 2026-10-13 un repartidor registrado con moto no podía tomar un recojo de 1600 kg ni pasarse a un camión.
@app.patch("/repartidores/me/vehiculo")
def actualizar_mi_vehiculo(datos: VehiculoActualizar, db: Session = Depends(get_db),
                           usuario: dict = Depends(requiere_rol("repartidor"))):
    if datos.tipo_vehiculo not in TIPOS_VEHICULO_VALIDOS:
        raise HTTPException(status_code=422, detail=f"El tipo de vehículo debe ser uno de: {', '.join(TIPOS_VEHICULO_VALIDOS)}")
    repartidor = db.query(models.Repartidor).filter(models.Repartidor.usuario_id == usuario.get("sub")).with_for_update().first()
    if not repartidor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de repartidor. Créalo primero.")
    cambio = (repartidor.tipo_vehiculo != datos.tipo_vehiculo
              or repartidor.capacidad_maxima_kg is None
              or float(repartidor.capacidad_maxima_kg) != float(datos.capacidad_maxima_kg))
    repartidor.tipo_vehiculo = datos.tipo_vehiculo
    repartidor.capacidad_maxima_kg = datos.capacidad_maxima_kg
    # Los documentos de carga (tarjeta de propiedad, SOAT) se revisaron para el vehículo de antes: con otro, el admin los
    # vuelve a revisar antes de asignarle viajes en camión.
    if cambio and repartidor.verificacion_estado == "verificado":
        repartidor.verificacion_estado = "pendiente"
        repartidor.verificacion_motivo = "Cambió su vehículo: revisar de nuevo los documentos de carga."
    db.commit()
    db.refresh(repartidor)
    if repartidor.estado_disponibilidad == "disponible":
        # Con más capacidad puede tomar lo que estaba esperando un vehículo así: envíos, entregas directas y recojos.
        intentar_resolver_envio_huerfano(db)
        reofrecer_entregas_directas(db)
        logica_recojos.asignar_recojos_pendientes(db)
        db.refresh(repartidor)
    return repartidor


@app.delete("/repartidores/{repartidor_id}")
def eliminar_repartidor(repartidor_id: str, db: Session = Depends(get_db), x_servicio_secreto: str = Header(None)):
    if not secreto_de_servicio_valido(x_servicio_secreto, QA_LIMPIEZA_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    repartidor = db.query(models.Repartidor).filter(models.Repartidor.id == repartidor_id).first()
    if not repartidor:
        raise HTTPException(status_code=404, detail="Repartidor no encontrado")

    envios_activos = db.query(models.Envio).filter(
        models.Envio.repartidor_id == repartidor_id,
        models.Envio.estado.in_(["asignado", "en_camino"])
    ).count()
    if envios_activos > 0:
        raise HTTPException(status_code=409, detail="Este repartidor tiene envíos activos, no se puede eliminar")

    db.delete(repartidor)
    db.commit()
    return {"mensaje": "Repartidor eliminado"}

@app.patch("/envios/{envio_id}/ubicacion", response_model=EnvioSalida)
def actualizar_ubicacion(envio_id: str, datos: UbicacionActualizar, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = db.query(models.Repartidor).filter(
        models.Repartidor.usuario_id == usuario.get("sub")
    ).first()
    if not repartidor:
        raise HTTPException(status_code=404, detail="Aún no tienes un perfil de repartidor")

    envio = db.query(models.Envio).filter(models.Envio.id == envio_id).first()
    if not envio:
        raise HTTPException(status_code=404, detail="Envío no encontrado")
    if str(envio.repartidor_id) != str(repartidor.id):
        raise HTTPException(status_code=403, detail="No puedes actualizar la ubicación de un envío que no es tuyo")
    if envio.estado not in ["asignado", "en_camino"]:
        raise HTTPException(status_code=409, detail="Este envío no está en un estado que permita actualizar ubicación")

    envio.repartidor_latitud = datos.latitud
    envio.repartidor_longitud = datos.longitud
    db.commit()
    db.refresh(envio)
    return envio





# ============ Recojo de cosechas en la chacra (tramo chacra -> almacén, ver logica_recojos.py) ============
class RecojoCrear(BaseModel):
    producto_id: uuid.UUID
    modalidad: Literal["repartidor", "productor"]
    latitud: float | None = Field(default=None, ge=-90, le=90)
    longitud: float | None = Field(default=None, ge=-180, le=180)
    referencia: str | None = Field(default=None, max_length=200)
    telefono: str | None = Field(default=None, max_length=15)
    fecha_estimada: datetime | None = None


def _peso_conocido(envio: dict) -> float:
    peso = logica_recojos.peso_kg_de(envio)
    if not peso:
        raise HTTPException(status_code=422, detail="No sabemos cuánto pesa esta cosecha (su unidad no tiene equivalencia en kg): llévala tú.")
    return peso


@app.get("/recojos/cotizacion")
def cotizar_recojo(producto_id: uuid.UUID, latitud: float, longitud: float, db: Session = Depends(get_db),
                   usuario: dict = Depends(requiere_rol("productor")),
                   credenciales: HTTPAuthorizationCredentials = Depends(security)):
    """Cuánto costaría que un repartidor recoja en ese punto lo que manda al almacén (se le descuenta al agricultor al
    venderlo). hay_vehiculo (H8): si ningún vehículo registrado carga el peso, el agricultor lo sabe ANTES de pedirlo (el
    admin tendrá que contratar uno y le dirá el flete)."""
    envio = logica_recojos.lo_que_manda(db, producto_id, credenciales.credentials)
    peso = _peso_conocido(envio)
    return {**logica_recojos.cotizar(latitud, longitud, peso), "hay_vehiculo": logica_recojos.hay_vehiculo_para(db, peso),
            "sacos": logica_recojos.sacos_de(envio, peso)}


@app.post("/recojos")
def pedir_recojo(datos: RecojoCrear, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor")),
                 credenciales: HTTPAuthorizationCredentials = Depends(security)):
    """Cómo llega al almacén lo que mandó de esa cosecha (su envío en camino): lo lleva él o lo recoge un repartidor."""
    envio = logica_recojos.lo_que_manda(db, datos.producto_id, credenciales.credentials)
    ya_tiene = HTTPException(status_code=409, detail="Esta cosecha ya tiene cómo llegar al almacén. Anúlalo primero si quieres cambiarlo.")
    if logica_recojos.en_curso_de(db, envio):
        raise ya_tiene
    recojo = models.Recojo(producto_id=datos.producto_id, envio_almacen_id=envio["envio_almacen_id"],
                           cantidad=envio["cantidad"], unidad_medida=envio["unidad_medida"],
                           productor_id=envio["productor_id"], producto_nombre=envio["nombre"],
                           productor_usuario_id=usuario.get("sub"),
                           modalidad=datos.modalidad, referencia=(datos.referencia or "").strip() or None)
    if datos.modalidad == "productor":
        hoy = datetime.utcnow().date()
        if not datos.fecha_estimada or not (hoy - timedelta(days=1) <= datos.fecha_estimada.date() <= hoy + timedelta(days=60)):
            raise HTTPException(status_code=422, detail="Di qué día la llevas al almacén (desde hoy y hasta dentro de dos meses).")
        recojo.fecha_estimada = datos.fecha_estimada
        recojo.estado = "en_camino"
        _guardar_recojo_nuevo(db, recojo, ya_tiene)
        db.commit()
        return logica_recojos.recojo_para_mostrar(db, recojo)

    if datos.latitud is None or datos.longitud is None:
        raise HTTPException(status_code=422, detail="Marca dónde recoger la cosecha.")
    telefono = re.sub(r"\D", "", datos.telefono or "")
    if not re.fullmatch(r"9\d{8}", telefono):
        raise HTTPException(status_code=422, detail="Deja un celular de 9 dígitos para que el repartidor te avise cuando llegue.")
    peso = _peso_conocido(envio)
    cotizacion = logica_recojos.cotizar(datos.latitud, datos.longitud, peso)
    recojo.latitud, recojo.longitud, recojo.telefono = datos.latitud, datos.longitud, telefono
    recojo.peso_kg, recojo.distancia_km, recojo.costo = peso, cotizacion["distancia_km"], cotizacion["total"]
    recojo.sacos = logica_recojos.sacos_de(envio, peso)
    recojo.estado = "pendiente_asignacion"
    _guardar_recojo_nuevo(db, recojo, ya_tiene)
    if not logica_recojos.hay_vehiculo_para(db, peso):
        # H8: ningún vehículo registrado lo carga: los admins tienen que contratar uno (aviso en la app y al celular).
        # Va en la misma transacción que el recojo: la confirma proponer_recojo.
        logica_recojos.avisar_a_los_admins(db, {
            "evento": "recojo_sin_vehiculo", "recojo_id": str(recojo.id), "producto_id": str(recojo.producto_id),
            "producto_nombre": recojo.producto_nombre, "productor_nombre": envio["productor_nombre"],
            "peso_kg": peso, "sacos": recojo.sacos, "distancia_km": recojo.distancia_km,
        })
    logica_recojos.proponer_recojo(db, recojo.id)
    return logica_recojos.recojo_para_mostrar(db, recojo)


def _guardar_recojo_nuevo(db: Session, recojo: models.Recojo, ya_tiene: HTTPException) -> None:
    """Sin confirmar la transacción. El índice único frena a dos pedidos a la vez del mismo envío (un doble clic)."""
    db.add(recojo)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise ya_tiene


@app.get("/recojos/mios")
def mis_recojos(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor")),
                credenciales: HTTPAuthorizationCredentials = Depends(security)):
    productor = _resolver_productor_autenticado(credenciales.credentials)
    recojos = (db.query(models.Recojo).filter(models.Recojo.productor_id == productor["id"])
               .order_by(models.Recojo.fecha_creacion.desc()).limit(100).all())
    return [logica_recojos.recojo_para_mostrar(db, r) for r in recojos]


@app.get("/recojos/en-curso")
def hay_recojo_en_curso(producto_id: uuid.UUID, envio_almacen_id: uuid.UUID, db: Session = Depends(get_db),
                        usuario: dict = Depends(requiere_rol("productor"))):
    """Si ese envío al almacén ya tiene cómo llegar. Lo pregunta Productos, con el token del agricultor, antes de bajar un
    envío por su cuenta: si tiene recojo, la orden es de Transporte."""
    envio = {"producto_id": producto_id, "envio_almacen_id": envio_almacen_id}
    return {"en_curso": logica_recojos.en_curso_de(db, envio) is not None}


def _recojo_o_404(db: Session, recojo_id) -> models.Recojo:
    """Con su fila tomada, y como está ahora aunque esta sesión ya la hubiera leído."""
    recojo = db.query(models.Recojo).filter(models.Recojo.id == recojo_id).with_for_update().populate_existing().first()
    if not recojo:
        raise HTTPException(status_code=404, detail="Recojo no encontrado")
    return recojo


def _recojo_del_agricultor(db: Session, recojo_id, productor: dict) -> models.Recojo:
    recojo = _recojo_o_404(db, recojo_id)
    if str(recojo.productor_id) != str(productor["id"]):
        raise HTTPException(status_code=403, detail="Este recojo no es tuyo")
    return recojo


@app.post("/recojos/{recojo_id}/cancelar")
def cancelar_recojo(recojo_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("productor")),
                    credenciales: HTTPAuthorizationCredentials = Depends(security)):
    productor = _resolver_productor_autenticado(credenciales.credentials)
    recojo = _recojo_del_agricultor(db, recojo_id, productor)
    if recojo.estado not in logica_recojos.ESTADOS_CANCELABLES:
        raise HTTPException(status_code=409, detail="El repartidor ya recogió tu cosecha: ya no se puede anular.")
    liberado = logica_recojos.anular(db, recojo, logica_recojos.LO_ANULO)
    db.commit()
    if liberado:
        intentar_resolver_envio_huerfano(db)
    return logica_recojos.recojo_para_mostrar(db, recojo)


class RecojoBajar(BaseModel):
    cantidad: int = Field(ge=0)  # lo que manda ahora, en la unidad del producto; 0: ya no manda nada


def _recojo_que_se_puede_bajar(db: Session, recojo_id, productor: dict, cantidad: int) -> models.Recojo:
    """Con su fila tomada. Uno que ya lleva esa cantidad pasa: es una orden repetida."""
    recojo = _recojo_del_agricultor(db, recojo_id, productor)
    if logica_recojos.ya_estaba_bajado(recojo, cantidad):
        return recojo
    if recojo.estado in logica_recojos.ESTADOS_CANCELABLES:
        if logica_recojos.lo_estan_pesando(recojo):
            raise HTTPException(status_code=409, detail="El almacén está recibiendo esta cosecha en este momento. Si en unos "
                                                        "minutos sigue en camino, intenta de nuevo.")
        return recojo
    if recojo.estado in logica_recojos.ESTADOS_EN_CURSO:
        raise HTTPException(status_code=409, detail="Ya recogieron tu cosecha: ya no puedes bajar lo que mandas.")
    raise HTTPException(status_code=409, detail="Este recojo ya no está en curso. Actualiza la página.")


@app.post("/recojos/{recojo_id}/bajar")
def bajar_lo_que_mando(recojo_id: uuid.UUID, datos: RecojoBajar, db: Session = Depends(get_db),
                       usuario: dict = Depends(requiere_rol("productor")),
                       credenciales: HTTPAuthorizationCredentials = Depends(security)):
    """«Bajar lo que mando al almacén» (decisiones del 2026-12-21): mientras la cosecha la tenga él, el agricultor puede
    mandar menos. Se puede hasta que la recojan (la misma ventana que para anular el recojo) o, si la lleva él, hasta que el
    admin confirme la llegada. Con 0 se anulan el envío y su recojo. Los sin recojo los baja Productos.
    La fila del recojo se bloquea recién al final: lo que pesa y lo que cuesta ahora se pregunta antes, sin filas tomadas, y
    marcarlo «recogido» a la vez se turna con esto (quien llega segundo ve lo que hizo el primero)."""
    productor = _resolver_productor_autenticado(credenciales.credentials)
    recojo = _recojo_que_se_puede_bajar(db, recojo_id, productor, datos.cantidad)
    if logica_recojos.ya_estaba_bajado(recojo, datos.cantidad):
        return logica_recojos.recojo_para_mostrar(db, recojo)
    db.expunge(recojo)  # como está ahora, para calcular; lo que sigue espera a otros servicios sin nada tomado
    db.rollback()
    envio = logica_recojos.pedir_envio_en_camino(recojo.producto_id, credenciales.credentials)
    if envio["envio_almacen_id"] is None or str(recojo.envio_almacen_id or envio["envio_almacen_id"]) != envio["envio_almacen_id"]:
        raise HTTPException(status_code=409, detail="Ese envío ya no está en camino al almacén. Actualiza la página.")
    campos = logica_recojos.recalcular(recojo, envio, datos.cantidad)

    recojo = _recojo_que_se_puede_bajar(db, recojo_id, productor, datos.cantidad)
    if logica_recojos.ya_estaba_bajado(recojo, datos.cantidad):
        return logica_recojos.recojo_para_mostrar(db, recojo)
    manda = recojo.cantidad if recojo.cantidad is not None else envio["cantidad"]
    if datos.cantidad > manda:
        raise HTTPException(status_code=422, detail=f"Solo puedes bajar lo que mandas (ahora, {con_unidad(manda, envio['unidad_medida'])}). "
                                                    f"Para mandar más, haz otro envío cuando este llegue.")
    recojo.envio_almacen_id = envio["envio_almacen_id"]  # los recojos de antes no lo guardaban
    liberado = logica_recojos.bajar(db, recojo, datos.cantidad, envio, campos)
    logica_recojos.publicar_que_bajo(db, recojo)
    db.commit()
    if liberado:
        intentar_resolver_envio_huerfano(db)
    elif recojo.estado == "pendiente_asignacion":  # con menos peso, quizá ahora sí hay quién lo cargue
        logica_recojos.proponer_recojo(db, recojo.id)
    return logica_recojos.recojo_para_mostrar(db, recojo)


@app.post("/recojos/envio/{envio_almacen_id}/pesar")
def pesar_un_envio(envio_almacen_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    """Lo pide Productos, con el token del admin, justo antes de sellar la llegada de ese envío al almacén: cuánto manda ahora
    el agricultor, que pudo bajarlo hace un instante. Mientras se sella, ya no lo puede bajar (ver logica_recojos.pesar)."""
    return {"cantidad": logica_recojos.pesar(db, envio_almacen_id)}


def _recojo_del_repartidor(db: Session, recojo_id, usuario: dict, estado_esperado: str) -> tuple:
    repartidor = _repartidor_de(usuario, db)
    recojo = _recojo_o_404(db, recojo_id)
    if str(recojo.repartidor_id) != str(repartidor.id):
        raise HTTPException(status_code=403, detail="Este recojo no es tuyo")
    if recojo.estado != estado_esperado:
        raise HTTPException(status_code=409, detail="Este recojo ya no está en ese paso. Actualiza tu lista.")
    return recojo, repartidor


@app.get("/recojos/propuestas")
def recojos_propuestos(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = _repartidor_de(usuario, db)
    recojos = db.query(models.Recojo).filter(models.Recojo.repartidor_id == repartidor.id, models.Recojo.estado == "propuesto").all()
    return [logica_recojos.recojo_para_mostrar(db, r) for r in recojos]


@app.get("/recojos/asignados")
def recojos_asignados(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    repartidor = _repartidor_de(usuario, db)
    recojos = (db.query(models.Recojo)
               .filter(models.Recojo.repartidor_id == repartidor.id, models.Recojo.estado.in_(("asignado", "recogido", "en_almacen")))
               .order_by(models.Recojo.fecha_creacion).all())
    return [logica_recojos.recojo_para_mostrar(db, r) for r in recojos]


@app.post("/recojos/{recojo_id}/aceptar")
def aceptar_recojo(recojo_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    recojo, _ = _recojo_del_repartidor(db, recojo_id, usuario, "propuesto")
    recojo.estado = "asignado"
    recojo.fecha_aceptado = datetime.utcnow()
    logica_recojos.avisar_al_agricultor(db, recojo)
    db.commit()
    return logica_recojos.recojo_para_mostrar(db, recojo)


@app.post("/recojos/{recojo_id}/rechazar")
def rechazar_recojo(recojo_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    recojo, repartidor = _recojo_del_repartidor(db, recojo_id, usuario, "propuesto")
    db.add(models.RecojoRechazo(recojo_id=recojo.id, repartidor_id=repartidor.id))
    repartidor.estado_disponibilidad = "disponible"
    logica_recojos.dejar_sin_repartidor(recojo)
    db.flush()
    logica_recojos.proponer_recojo(db, recojo.id, excluir_id=repartidor.id)
    intentar_resolver_envio_huerfano(db, excluir_id=repartidor.id)
    return {"mensaje": "Recojo rechazado"}


@app.post("/recojos/{recojo_id}/recogido")
def marcar_recogido(recojo_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    recojo, _ = _recojo_del_repartidor(db, recojo_id, usuario, "asignado")
    recojo.estado = "recogido"
    recojo.fecha_recogido = datetime.utcnow()
    logica_recojos.avisar_al_agricultor(db, recojo)
    db.commit()
    return logica_recojos.recojo_para_mostrar(db, recojo)


@app.post("/recojos/{recojo_id}/en-almacen")
def dejar_en_almacen(recojo_id: uuid.UUID, db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("repartidor"))):
    """El repartidor dejó la cosecha en el almacén: queda libre para otro trabajo. El recojo se cobra cuando el admin
    la pese (llegada_almacen), no antes."""
    recojo, repartidor = _recojo_del_repartidor(db, recojo_id, usuario, "recogido")
    recojo.estado = "en_almacen"
    recojo.fecha_en_almacen = datetime.utcnow()
    repartidor.estado_disponibilidad = "disponible"
    logica_recojos.avisar_al_agricultor(db, recojo)
    db.commit()
    intentar_resolver_envio_huerfano(db)
    logica_recojos.asignar_recojos_pendientes(db)
    return logica_recojos.recojo_para_mostrar(db, recojo)


# ---- H8: transporte contratado por el admin (cuando ningún vehículo registrado carga la cosecha) ----
PLACA_VALIDA = re.compile(r"^[A-Z0-9]{2,4}-?[A-Z0-9]{2,4}$")
DIAS_MAXIMOS_PARA_PROGRAMAR = 60


class TransporteContratado(BaseModel):
    nombre: str = Field(min_length=2, max_length=80)
    telefono: str = Field(min_length=9, max_length=15)
    placa: str = Field(min_length=5, max_length=10)
    capacidad_kg: float = Field(gt=0, le=60000)
    capacidad_sacos: int | None = Field(default=None, gt=0, le=5000)
    fecha_programada: datetime  # hora de Perú, como la escribe el admin
    flete: float = Field(gt=0, le=100000)


@app.post("/recojos/{recojo_id}/transporte-contratado")
def contratar_transporte(recojo_id: uuid.UUID, datos: TransporteContratado, db: Session = Depends(get_db),
                         usuario: dict = Depends(requiere_rol("admin"))):
    """El admin asigna el camión que consiguió: el recojo queda "asignado" (sin repartidor de la app), con el flete
    acordado como costo, y el agricultor recibe quién va, cuándo y cuánto cuesta (si no está de acuerdo, puede anularlo
    antes de que lo recojan). Si estaba ofrecido a un repartidor que no respondió, se le libera.
    Uno ya contratado se puede acordar de nuevo hasta que la recojan (el agricultor bajó lo que manda, cambió el conductor
    o el día): el agricultor recibe otra vez cómo quedó."""
    recojo = _recojo_o_404(db, recojo_id)
    se_acuerda_de_nuevo = logica_recojos.es_contratado(recojo) and recojo.estado == "asignado"
    if recojo.modalidad != "repartidor" or (recojo.estado not in ("pendiente_asignacion", "propuesto") and not se_acuerda_de_nuevo):
        raise HTTPException(status_code=409, detail="Este recojo ya tiene quién lo recoja o ya no está en curso. Actualiza la lista.")
    telefono = re.sub(r"\D", "", datos.telefono)
    if not re.fullmatch(r"9\d{8}", telefono):
        raise HTTPException(status_code=422, detail="El celular del conductor debe tener 9 dígitos y empezar con 9.")
    placa = re.sub(r"\s", "", datos.placa).upper()
    if not PLACA_VALIDA.fullmatch(placa):
        raise HTTPException(status_code=422, detail="Escribe la placa como en la tarjeta del vehículo (por ejemplo ABC-123).")
    if recojo.peso_kg and datos.capacidad_kg < recojo.peso_kg:
        raise HTTPException(status_code=422, detail=f"Ese vehículo carga {datos.capacidad_kg:g} kg y la cosecha pesa {recojo.peso_kg:g} kg: no alcanza.")
    if datos.capacidad_sacos and recojo.sacos and datos.capacidad_sacos < recojo.sacos:
        raise HTTPException(status_code=422, detail=f"Ese vehículo lleva {datos.capacidad_sacos} sacos y la cosecha son {recojo.sacos}: no alcanza.")
    ahora = datetime.utcnow()
    programada = datos.fecha_programada.replace(tzinfo=None)
    if not (ahora - timedelta(days=1) <= programada <= ahora + timedelta(days=DIAS_MAXIMOS_PARA_PROGRAMAR)):
        raise HTTPException(status_code=422, detail="El día del recojo debe ser desde hoy y hasta dentro de dos meses.")

    liberado = recojo.repartidor_id if recojo.estado == "propuesto" else None
    logica_recojos.liberar_repartidor(db, liberado)
    recojo.repartidor_id = None
    recojo.transportista_nombre = datos.nombre.strip()
    recojo.transportista_telefono = telefono
    recojo.transportista_placa = placa
    recojo.transportista_capacidad_kg = datos.capacidad_kg
    recojo.transportista_capacidad_sacos = datos.capacidad_sacos
    recojo.fecha_programada = programada
    recojo.costo = datos.flete
    recojo.contratado_por = usuario.get("sub")
    recojo.estado = "asignado"
    recojo.fecha_aceptado = ahora
    logica_recojos.avisar_al_agricultor(db, recojo)
    db.commit()
    if liberado:
        intentar_resolver_envio_huerfano(db)
    return logica_recojos.recojo_para_mostrar(db, recojo)


@app.post("/recojos/{recojo_id}/recogido-contratado")
def marcar_recogido_por_contratado(recojo_id: uuid.UUID, db: Session = Depends(get_db),
                                   usuario: dict = Depends(requiere_rol("admin"))):
    """El conductor contratado no tiene la app: el admin marca que ya recogió la cosecha. Se completa al pesarla."""
    recojo = _recojo_o_404(db, recojo_id)
    if not logica_recojos.es_contratado(recojo) or recojo.estado != "asignado":
        raise HTTPException(status_code=409, detail="Solo se marca así un recojo con transporte contratado que todavía no se recogió.")
    recojo.estado = "recogido"
    recojo.fecha_recogido = datetime.utcnow()
    logica_recojos.avisar_al_agricultor(db, recojo)
    db.commit()
    return logica_recojos.recojo_para_mostrar(db, recojo)


@app.get("/recojos")
def recojos_en_curso(db: Session = Depends(get_db), usuario: dict = Depends(requiere_rol("admin"))):
    """Para "Productos en tránsito" del admin: cómo llega cada cosecha que se espera en el almacén."""
    recojos = (db.query(models.Recojo).filter(models.Recojo.estado.in_(logica_recojos.ESTADOS_EN_CURSO))
               .order_by(models.Recojo.fecha_creacion).all())
    return [logica_recojos.recojo_para_mostrar(db, r) for r in recojos]



# ============ Cancelar el envío de un pedido pagado que se cancela (lo pide Pedidos, con el token del admin) ============
ESTADOS_ENVIO_CANCELABLES = ("pendiente", "pendiente_asignacion", "propuesto", "asignado", "esperando_camion",
                             "pendiente_entrega_directa", "por_confirmar", "confirmado")
ESTADOS_QUE_YA_SALIERON = {"en_camino": "en camino", "en_destino": "en la ciudad de destino", "en_agencia": "en la agencia de carga",
                           "entregado": "entregado"}


@app.post("/envios/pedido/{pedido_id}/cancelar")
def cancelar_envio_de_pedido(pedido_id: uuid.UUID, solo_revisar: bool = False, db: Session = Depends(get_db),
                             usuario: dict = Depends(requiere_rol("admin"))):
    """Paso 1 de la saga de cancelación de un pedido pagado (cancelar_pedido_pagado en Pedidos, ANTES de devolver el
    dinero): el envío se cancela solo si todavía no salió, en un UPDATE condicional (WHERE estado IN cancelables): si el
    repartidor lo sacó justo antes, no se cancela (409) y Pedidos no devuelve nada. Las transiciones del repartidor
    bloquean la fila y no pisan un envío cancelado. Con solo_revisar=true no cambia nada, solo dice si se puede. Libera
    al repartidor que lo tenía propuesto o asignado y saca sus sacos del camión. Repetirlo no hace nada.
    Si el pedido todavía no tiene envío, deja uno cancelado (_dejar_envio_cancelado)."""
    previo = db.query(models.Envio.id, models.Envio.estado).filter(models.Envio.pedido_id == pedido_id).first()
    if solo_revisar:
        db.rollback()
        if previo and previo.estado not in (*ESTADOS_ENVIO_CANCELABLES, "cancelado"):
            raise HTTPException(status_code=409, detail=_ya_salio(previo.estado))
        return {"envio_id": str(previo.id) if previo else None, "estado": previo.estado if previo else None, "cancelable": True}
    if previo is None:
        nuevo_id = _dejar_envio_cancelado(db, pedido_id)
        if nuevo_id:
            return {"envio_id": str(nuevo_id), "estado": "cancelado", "cancelable": True}
    cancelado = db.execute(text(
        "UPDATE envios e SET estado = 'cancelado' "
        "FROM (SELECT id, estado AS anterior FROM envios WHERE pedido_id = :pedido FOR UPDATE) v "
        "WHERE e.id = v.id AND v.anterior IN :cancelables "
        "RETURNING e.id, v.anterior, e.repartidor_id, e.viaje_id"
    ).bindparams(bindparam("cancelables", expanding=True)),
        {"pedido": pedido_id, "cancelables": list(ESTADOS_ENVIO_CANCELABLES)}).first()
    if cancelado is None:
        db.rollback()
        actual = db.query(models.Envio.id, models.Envio.estado).filter(models.Envio.pedido_id == pedido_id).first()
        if actual.estado == "cancelado":
            return {"envio_id": str(actual.id), "estado": "cancelado", "cancelable": True}
        raise HTTPException(status_code=409, detail=_ya_salio(actual.estado))
    repartidor_id = cancelado.repartidor_id if cancelado.anterior in ("propuesto", "asignado") else None
    viaje = (db.query(models.Viaje).filter(models.Viaje.id == cancelado.viaje_id).with_for_update().first()
             if cancelado.viaje_id else None)
    if repartidor_id and not tiene_otro_trabajo(db, repartidor_id, salvo_envio=cancelado.id):
        repartidor = db.query(models.Repartidor).filter(models.Repartidor.id == repartidor_id).first()
        if repartidor:
            repartidor.estado_disponibilidad = "disponible"
    if viaje and viaje.estado == "listo" and logica_viajes.sacos_cargados(db, viaje) < viaje.sacos_para_salir:
        viaje.estado = "abierto"  # sin esos sacos ya no junta lo necesario para salir
    if cancelado.anterior in entrega_agricultor.DIRECTOS_EN_CURSO:
        entrega_agricultor.avisar_que_se_cancelo(db, db.get(models.Envio, cancelado.id))
    db.commit()
    if repartidor_id:
        intentar_resolver_envio_huerfano(db)
    return {"envio_id": str(cancelado.id), "estado": "cancelado", "cancelable": True}


def _dejar_envio_cancelado(db: Session, pedido_id):
    """El pedido se cancela antes de tener envío: el pago_confirmado que lo crea todavía está en la cola. Se deja uno ya
    cancelado para que ese mensaje, cuando llegue, no cree uno para un pedido cancelado (crear_envio_si_falta no toca un
    envío que ya existe, y el índice único de envios.pedido_id no deja crear otro). Devuelve su id, o None si el envío
    nació justo antes: ese se cancela por el camino de siempre."""
    nuevo_id = db.execute(insert(models.Envio).values(pedido_id=pedido_id, estado="cancelado")
                          .on_conflict_do_nothing().returning(models.Envio.id)).scalar()
    db.commit()
    return nuevo_id


def _ya_salio(estado: str) -> str:
    legible = ESTADOS_QUE_YA_SALIERON.get(estado, (estado or "").replace("_", " "))
    return f"El pedido ya está {legible}: no se puede cancelar."
