import uuid
from datetime import datetime
from sqlalchemy import Column, String, Integer, DateTime, ForeignKey, UniqueConstraint, Index, text
from sqlalchemy.dialects.postgresql import UUID
from comun.database import Base

class Bloque(Base):
    __tablename__ = "bloques"
    __table_args__ = (
        # Un solo bloque por posición dentro de la cadena de cada producto: sin esto, dos escrituras
        # simultáneas dejaban dos bloques con el mismo índice y verificar_cadena marcaba la cadena como
        # alterada. En una base ya creada la restricción la agrega migraciones.py al arrancar.
        UniqueConstraint("producto_id", "indice", name="uq_bloque_producto_indice"),
        # Un solo bloque por cosa que se sella (un retiro, un envío al almacén, una oferta): la base impide el segundo
        # aunque dos reintentos lleguen a la vez. Solo los bloques con referencia; los de antes no la tienen.
        Index("uq_bloque_producto_evento_referencia", "producto_id", "evento", "referencia", unique=True,
              postgresql_where=text("referencia IS NOT NULL")),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    verificador_id = Column(UUID(as_uuid=True), nullable=True)  # histórico: rol verificador retirado el 2026-10-01; nula en los bloques nuevos
    producto_id = Column(UUID(as_uuid=True), nullable=False)
    indice = Column(Integer, nullable=False)  # posición dentro de la cadena de ESE producto
    # cosecha_registrada o cosecha_sin_siembra (ver EVENTOS_DE_COSECHA en main.py), llegada_almacen, retiro_almacen,
    # venta_directa, verificado_punto_venta (y el histórico certificado_productor). Entra en el hash.
    evento = Column(String, nullable=False)
    datos = Column(String, nullable=True)     # descripción libre del evento
    fecha = Column(DateTime, default=datetime.utcnow)
    hash_anterior = Column(String, nullable=False)
    hash_actual = Column(String, nullable=False)
    # Foto de la cosecha (solo en los bloques de cosecha), para mostrarla en la página del QR. Fuera del hash a propósito:
    # lo que sella la foto es su huella SHA-256, que va dentro de "datos" (y "datos" sí entra en el hash). Si alguien
    # cambiara el archivo o este enlace, la huella dejaría de coincidir. En una base ya creada la agrega migraciones.py.
    foto_url = Column(String, nullable=True)
    # Qué cosa selló este bloque (el id del retiro, del envío al almacén o de la oferta; "cosecha" en la cosecha, que es
    # una sola por producto), para no sellarla dos veces. A diferencia de foto_url, entra en el hash (al final, solo si
    # existe: los bloques de antes no cambian) y el historial público la devuelve, así cualquiera puede recalcularlo. En
    # una base ya creada la agrega migraciones.py.
    referencia = Column(String, nullable=True)

class Verificador(Base):
    # Histórico: rol verificador retirado el 2026-10-01. Ya no se crean perfiles nuevos: queda para que los bloques
    # certificado_productor de antes sigan mostrando quién los certificó.
    __tablename__ = "verificadores"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    usuario_id = Column(UUID(as_uuid=True), nullable=False, unique=True)
    nombre = Column(String, nullable=False)
    credencial = Column(String, nullable=False)  # ej. número de colegiatura o código interno
    fecha_registro = Column(DateTime, default=datetime.utcnow)

class CertificadoPedido(Base):
    __tablename__ = "certificados_pedido"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    pedido_id = Column(UUID(as_uuid=True), nullable=False, unique=True)
    merkle_root = Column(String, nullable=False)
    detalle = Column(String, nullable=False)  # JSON serializado: [{"producto_id": ..., "hash": ...}, ...]
    fecha_generado = Column(DateTime, default=datetime.utcnow)