from comun.logging import configurar_logging

configurar_logging()  # lo primero: lo que se registre al importar lo demás ya sale con hora, nivel y nombre del logger

from prometheus_fastapi_instrumentator import Instrumentator
import os
import sys
import uuid

from fastapi import FastAPI, Depends, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from pydantic import BaseModel, field_validator
import qrcode
import io
from fastapi.responses import StreamingResponse

from comun.database import Base, engine, SessionLocal, get_db
import models
from migraciones import asegurar_indice_unico_de_bloques, asegurar_columna_foto_url, asegurar_referencia_de_bloques
from logica_cadena import crear_bloque, crear_bloque_unico, verificar_cadena, generar_certificado_pedido
from comun.auth import secreto_de_servicio_valido
from fastapi import Header
import json

Base.metadata.create_all(bind=engine)
# create_all() no agrega restricciones a una tabla que ya existe: ver migraciones.py.
asegurar_indice_unico_de_bloques(engine)
asegurar_columna_foto_url(engine)
asegurar_referencia_de_bloques(engine)

app = FastAPI()

Instrumentator().instrument(app).expose(app)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# Sin fallback hardcodeado a propósito (ver mismo comentario en usuarios/main.py).
TRANSPORTE_A_CERTIFICACION_SECRETO = os.getenv("TRANSPORTE_A_CERTIFICACION_SECRETO") or sys.exit("Falta la variable de entorno TRANSPORTE_A_CERTIFICACION_SECRETO: el servicio no arranca sin ella.")  # crear_certificado_pedido, registrar_evento_interno (los llama Transporte)
PRODUCTORES_A_CERTIFICACION_SECRETO = os.getenv("PRODUCTORES_A_CERTIFICACION_SECRETO") or sys.exit("Falta la variable de entorno PRODUCTORES_A_CERTIFICACION_SECRETO: el servicio no arranca sin ella.")  # registrar_cosecha_aprobada (lo llama Productores)
PRODUCTOS_A_CERTIFICACION_SECRETO = os.getenv("PRODUCTOS_A_CERTIFICACION_SECRETO") or sys.exit("Falta la variable de entorno PRODUCTOS_A_CERTIFICACION_SECRETO: el servicio no arranca sin ella.")  # registrar_llegada_almacen (lo llama Productos)

class EventoInterno(BaseModel):
    evento: str
    datos: str | None = None

class CertificadoPedidoCrear(BaseModel):
    productos_ids: list[str]

DATOS_LLEGADA_MAXIMO = 600


def _texto_del_bloque(valor: str, si_falta: str) -> str:
    """El texto que va a la cadena: sin espacios de más, sin caracteres nulos y acotado."""
    limpio = (valor or "").strip()
    if not limpio:
        raise ValueError(si_falta)
    if "\x00" in limpio:
        raise ValueError("El texto contiene caracteres no válidos")
    if len(limpio) > DATOS_LLEGADA_MAXIMO:
        raise ValueError(f"El texto no puede superar {DATOS_LLEGADA_MAXIMO} caracteres")
    return limpio


class LlegadaAlmacenInterno(BaseModel):
    datos: str

    @field_validator("datos")
    @classmethod
    def _datos_validos(cls, valor: str) -> str:
        return _texto_del_bloque(valor, "Indica qué llegó al almacén")


# Los eventos que Productos sella con su referencia (lo que no se sella dos veces):
# - retiro_almacen: lo que el admin le entregó al agricultor desde el almacén (los retiros pendientes, cancelados o
#   vencidos no sellan nada);
# - llegada_almacen: la llegada de cada «Mandar al almacén» (2026-12-21), con su merma si llegó menos. La primera llegada
#   (el envío de cuando se publicó) va por /llegada-almacen, sin referencia;
# - venta_directa: el producto salió a la venta directo del agricultor, sin pasar por el almacén (su agricultor eligió «En
#   ChakraShop, lo entrego yo»).
EVENTOS_DE_PRODUCTOS = ("retiro_almacen", "llegada_almacen", "venta_directa")
REFERENCIA_MAXIMO = 80


class EventoDeProductos(BaseModel):
    evento: str
    referencia: str
    datos: str

    @field_validator("evento")
    @classmethod
    def _evento_permitido(cls, valor: str) -> str:
        if valor not in EVENTOS_DE_PRODUCTOS:
            raise ValueError(f"Evento no permitido: {', '.join(EVENTOS_DE_PRODUCTOS)}")
        return valor

    @field_validator("referencia")
    @classmethod
    def _referencia_valida(cls, valor: str) -> str:
        limpio = (valor or "").strip()
        if not limpio or "\x00" in limpio or len(limpio) > REFERENCIA_MAXIMO:
            raise ValueError(f"La referencia es obligatoria y no puede superar {REFERENCIA_MAXIMO} caracteres")
        return limpio

    @field_validator("datos")
    @classmethod
    def _datos_validos(cls, valor: str) -> str:
        return _texto_del_bloque(valor, "Indica qué se sella")


FOTO_URL_MAXIMO = 500

# Cómo empieza la cadena de un producto. El tipo entra en el hash, y de él (nunca de leer el texto) sale la etiqueta que ve
# el comprador en el QR y en la página del producto:
# - cosecha_registrada: una siembra seguida en ChakraShop que se cosechó → «Seguimiento desde la siembra». Todas las
#   cosechas de antes del 2026-12-21 son de estas;
# - cosecha_sin_siembra: «Ya coseché», una cosecha registrada después de cosechar → «Solo cosecha».
# Un producto tiene una sola cosecha: uno de los dos bloques, y una sola vez.
EVENTOS_DE_COSECHA = ("cosecha_registrada", "cosecha_sin_siembra")
REFERENCIA_DE_LA_COSECHA = "cosecha"


class CosechaAprobadaInterno(BaseModel):
    evento: str = "cosecha_registrada"
    datos_cosecha: str | None = None
    # La foto de la cosecha (su huella SHA-256 viene dentro de datos_cosecha). Ver Bloque.foto_url.
    foto_url: str | None = None

    @field_validator("evento")
    @classmethod
    def _evento_de_cosecha(cls, valor: str) -> str:
        if valor not in EVENTOS_DE_COSECHA:
            raise ValueError(f"Evento no permitido: {', '.join(EVENTOS_DE_COSECHA)}")
        return valor

    @field_validator("foto_url")
    @classmethod
    def _foto_url_valida(cls, valor):
        if valor is None:
            return None
        if not valor.startswith(("http://", "https://")) or len(valor) > FOTO_URL_MAXIMO:
            raise ValueError("La URL de la foto no es válida")
        return valor

@app.post("/certificacion/pedido/{pedido_id}/certificado")
def crear_certificado_pedido(
        pedido_id: str,
        datos: CertificadoPedidoCrear,
        db: Session = Depends(get_db),
        x_servicio_secreto: str = Header(None)
):
    if not secreto_de_servicio_valido(x_servicio_secreto, TRANSPORTE_A_CERTIFICACION_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    existente = db.query(models.CertificadoPedido).filter(
        models.CertificadoPedido.pedido_id == pedido_id
    ).first()
    if existente:
        return existente  # idempotente: si ya se generó, se devuelve el mismo

    resultado = generar_certificado_pedido(db, pedido_id, datos.productos_ids)

    nuevo_certificado = models.CertificadoPedido(
        pedido_id=pedido_id,
        merkle_root=resultado["merkle_root"],
        detalle=json.dumps(resultado["detalle"]),
    )
    db.add(nuevo_certificado)
    db.commit()
    db.refresh(nuevo_certificado)
    return nuevo_certificado


@app.get("/certificacion/pedido/{pedido_id}/certificado")
def obtener_certificado_pedido(pedido_id: str, db: Session = Depends(get_db)):
    certificado = db.query(models.CertificadoPedido).filter(
        models.CertificadoPedido.pedido_id == pedido_id
    ).first()
    if not certificado:
        raise HTTPException(status_code=404, detail="Este pedido aún no tiene certificado generado")

    return {
        "pedido_id": str(certificado.pedido_id),
        "merkle_root": certificado.merkle_root,
        "detalle": json.loads(certificado.detalle),
        "fecha_generado": certificado.fecha_generado,
    }

@app.post("/certificacion/{producto_id}/eventos-internos")
def registrar_evento_interno(
        producto_id: str,
        datos: EventoInterno,
        db: Session = Depends(get_db),
        x_servicio_secreto: str = Header(None)
):
    if not secreto_de_servicio_valido(x_servicio_secreto, TRANSPORTE_A_CERTIFICACION_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    if datos.evento != "verificado_punto_venta":
        raise HTTPException(status_code=422, detail="Este endpoint solo acepta el evento verificado_punto_venta")

    bloque = crear_bloque(db, producto_id, datos.evento, datos.datos)
    return bloque

@app.post("/certificacion/{producto_id}/cosecha-aprobada")
def registrar_cosecha_aprobada(
        producto_id: str,
        datos: CosechaAprobadaInterno,
        db: Session = Depends(get_db),
        x_servicio_secreto: str = Header(None)
):
    """Llamado por Productores al completar una cosecha (completar_cosecha) y al registrar una ya cosechada («Ya coseché»):
    sella el primer evento de la cadena del producto recién creado (ver EVENTOS_DE_COSECHA) con la evidencia en origen y
    la foto. Antes también se agregaba un certificado_productor firmado por el verificador (histórico: rol verificador
    retirado el 2026-10-01); esos bloques se conservan tal cual. La ruta conserva su nombre para no cambiar el contrato
    entre servicios.

    Idempotente: si el producto ya tiene su cosecha, de cualquiera de los dos tipos, no se agrega otra; y dos llamadas a la
    vez dejan un solo bloque (la referencia fija). `evento` es el tipo que quedó en la cadena: Productores comprueba que sea
    el que pidió. Falla cerrado: si el secreto no está configurado en este servicio, rechaza todo (a diferencia de comparar
    None == None)."""
    if not secreto_de_servicio_valido(x_servicio_secreto, PRODUCTORES_A_CERTIFICACION_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    # Por el tipo y no por la referencia: las cosechas de antes no la tienen.
    bloque = db.query(models.Bloque).filter(
        models.Bloque.producto_id == producto_id, models.Bloque.evento.in_(EVENTOS_DE_COSECHA),
    ).order_by(models.Bloque.indice).first()
    creado = False
    if not bloque:
        bloque, creado = crear_bloque_unico(db, producto_id, datos.evento, datos.datos_cosecha, REFERENCIA_DE_LA_COSECHA,
                                            foto_url=datos.foto_url)

    evento = bloque.evento
    total = db.query(models.Bloque).filter(models.Bloque.producto_id == producto_id).count()
    return {"creados": int(creado), "total_bloques": total, "evento": evento}

@app.post("/certificacion/{producto_id}/llegada-almacen")
def registrar_llegada_almacen(
        producto_id: uuid.UUID,
        datos: LlegadaAlmacenInterno,
        db: Session = Depends(get_db),
        x_servicio_secreto: str = Header(None)
):
    """Llamado por Productos cuando un Admin confirma que el producto llegó al almacén: deja el evento
    llegada_almacen (con lo declarado, lo recibido y las observaciones, en texto) al final de la cadena.
    Hasta ahora esa llegada no dejaba ningún rastro: el producto pasaba a "disponible" sin cantidad
    recibida y sin evento en la cadena que escanea el comprador.

    Idempotente: un producto tiene una sola PRIMERA llegada, así que un reintento (por ejemplo, tras un fallo de
    Productos justo después de esta llamada) no duplica el bloque: recibe lo que ya dice (datos). Las llegadas de cada «Mandar al almacén» van por
    /eventos-productos con su referencia y no cuentan aquí. Falla cerrado si el secreto no está configurado."""
    if not secreto_de_servicio_valido(x_servicio_secreto, PRODUCTOS_A_CERTIFICACION_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")

    existente = db.query(models.Bloque).filter(
        models.Bloque.producto_id == producto_id,
        models.Bloque.evento == "llegada_almacen",
        models.Bloque.referencia.is_(None),
    ).first()
    if existente:
        return {"creado": False, "indice": existente.indice, "datos": existente.datos}

    bloque = crear_bloque(db, str(producto_id), "llegada_almacen", datos.datos)
    return {"creado": True, "indice": bloque.indice, "datos": bloque.datos}

@app.post("/certificacion/{producto_id}/eventos-productos")
def registrar_evento_de_productos(
        producto_id: uuid.UUID,
        datos: EventoDeProductos,
        db: Session = Depends(get_db),
        x_servicio_secreto: str = Header(None)
):
    """Llamado por Productos para sellar lo que ocurre con el producto después de su primera llegada al almacén (ver
    EVENTOS_DE_PRODUCTOS). Idempotente por referencia: un reintento, o dos a la vez, dejan un solo bloque y devuelven su
    índice y lo que dice. Falla cerrado si el secreto no está configurado."""
    if not secreto_de_servicio_valido(x_servicio_secreto, PRODUCTOS_A_CERTIFICACION_SECRETO):
        raise HTTPException(status_code=403, detail="No autorizado")
    bloque, creado = crear_bloque_unico(db, str(producto_id), datos.evento, datos.datos, datos.referencia)
    return {"creado": creado, "indice": bloque.indice, "datos": bloque.datos}

@app.get("/salud")
def salud():
    return {"estado": "ok", "servicio": "certificacion"}

@app.get("/certificacion/{producto_id}/historial")
def historial(producto_id: str, db: Session = Depends(get_db)):
    bloques = db.query(models.Bloque).filter(
        models.Bloque.producto_id == producto_id
    ).order_by(models.Bloque.indice).all()

    # Histórico: rol verificador retirado el 2026-10-01. Los bloques certificado_productor de antes muestran quién los
    # certificó (nombre y credencial); los bloques nuevos no tienen verificador_id.
    verificador_ids = {b.verificador_id for b in bloques if b.verificador_id}
    nombres_por_id = {}
    credenciales_por_id = {}
    if verificador_ids:
        verificadores = db.query(models.Verificador).filter(
            models.Verificador.id.in_(verificador_ids)
        ).all()
        nombres_por_id = {str(v.id): v.nombre for v in verificadores}
        credenciales_por_id = {str(v.id): v.credencial for v in verificadores}

    return [
        {
            "id": b.id,
            "producto_id": b.producto_id,
            "indice": b.indice,
            "evento": b.evento,
            "datos": b.datos,
            "fecha": b.fecha,
            "hash_anterior": b.hash_anterior,
            "hash_actual": b.hash_actual,
            "verificador_id": b.verificador_id,
            "verificador_nombre": nombres_por_id.get(str(b.verificador_id)) if b.verificador_id else None,
            "verificador_credencial": credenciales_por_id.get(str(b.verificador_id)) if b.verificador_id else None,
            "foto_url": b.foto_url,
            # Entra en el hash (ver Bloque.referencia): con ella cualquiera puede recalcularlo desde este historial.
            "referencia": b.referencia,
        }
        for b in bloques
    ]

@app.get("/certificacion/{producto_id}/verificar")
def verificar(producto_id: str, db: Session = Depends(get_db)):
    return verificar_cadena(db, producto_id)

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:5500")

def url_de_verificacion(producto_id: str) -> str:
    """La página pública que abre quien escanea el QR. Los QR ya impresos apuntan a /verificar.html: el frontend los lleva a
    /verificar con los mismos parámetros."""
    return f"{FRONTEND_URL.rstrip('/')}/verificar?producto_id={producto_id}"

@app.get("/certificacion/{producto_id}/qr")
def generar_qr(producto_id: str):
    url_verificacion = url_de_verificacion(producto_id)

    qr = qrcode.QRCode(box_size=10, border=4)
    qr.add_data(url_verificacion)
    qr.make(fit=True)
    imagen = qr.make_image(fill_color="black", back_color="white")

    buffer = io.BytesIO()
    imagen.save(buffer, format="PNG")
    buffer.seek(0)

    return StreamingResponse(buffer, media_type="image/png")

