import uuid
from datetime import datetime
from sqlalchemy import (
    Boolean, CheckConstraint, Column, String, DateTime, Integer, Numeric, Float, ForeignKey, UniqueConstraint, event,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from comun.database import Base

class Productor(Base):
    __tablename__ = "productores"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    usuario_id = Column(UUID(as_uuid=True), nullable=True, unique=True)
    nombre = Column(String, nullable=False)
    comunidad = Column(String)
    contacto = Column(String)
    ubicacion = Column(String, nullable=True)
    fecha_registro = Column(DateTime, default=datetime.utcnow)
    latitud = Column(String, nullable=True)
    longitud = Column(String, nullable=True)


class Chacra(Base):
    """Parcela/finca que el productor registra y a la que asocia cada RegistroProduccion.
    Tabla nueva — la crea Base.metadata.create_all() al arrancar, igual que las demás
    (ver comentario en RegistroProduccion)."""
    __tablename__ = "chacras"
    __table_args__ = (
        # El código lo elige el productor y solo tiene que ser único DENTRO de su cuenta:
        # dos productores distintos pueden tener ambos, p. ej., "CH-01". Lo que no se repite
        # es la combinación (productor_id, codigo).
        UniqueConstraint("productor_id", "codigo", name="uq_chacra_productor_codigo"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    productor_id = Column(UUID(as_uuid=True), ForeignKey("productores.id"), nullable=False)
    codigo = Column(String, nullable=False)
    nombre = Column(String, nullable=True)  # nombre descriptivo opcional, ej. "Chacra del cerro"
    ubicacion_latitud = Column(Float, nullable=False)
    ubicacion_longitud = Column(Float, nullable=False)
    fecha_registro = Column(DateTime, default=datetime.utcnow)
    # Contorno de la chacra dibujado sobre el mapa satelital: GeoJSON Polygon con las coordenadas en [lng, lat], y
    # su área en m² calculada SIEMPRE en el servidor (contornos.py). Opcionales: el punto de arriba sigue siendo la
    # ubicación oficial (la que queda en la cadena de certificación). En una base ya creada los agrega migraciones.py.
    # none_as_null: al quitar el contorno queda un NULL de SQL. Sin esto JSONB guarda el None de Python como el JSON
    # `null`, que para SQL no es NULL: un `WHERE contorno IS NOT NULL` contaría esa chacra como dibujada.
    contorno = Column(JSONB(none_as_null=True), nullable=True)
    area_m2 = Column(Float, nullable=True)
    contorno_actualizado_en = Column(DateTime, nullable=True)
    # La versión vigente del contorno (ChacraContornoVersion); nulo si no tiene contorno. Sin ForeignKey a propósito:
    # la tabla de versiones ya apunta a esta, y dos claves foráneas cruzadas complican crear y borrar las dos tablas.
    contorno_version_id = Column(UUID(as_uuid=True), nullable=True)


class ChacraContornoVersion(Base):
    """Cada contorno que tuvo una chacra. Guardar un contorno distinto crea una versión nueva; quitarlo no borra
    ninguna. Una siembra o una cosecha anota contra qué versión se midió su geocerca y la huella de esa versión, que es
    lo que queda sellado en la cadena de certificación: con esta tabla la huella se puede recalcular
    (contornos.hash_del_contorno) y comprobar que el contorno de aquel día es este. Tabla nueva: la crea create_all()."""
    __tablename__ = "chacra_contorno_versiones"
    __table_args__ = (UniqueConstraint("chacra_id", "version", name="uq_contorno_version_chacra"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    chacra_id = Column(UUID(as_uuid=True), ForeignKey("chacras.id"), nullable=False, index=True)
    version = Column(Integer, nullable=False)      # 1, 2, 3... dentro de cada chacra
    contorno = Column(JSONB, nullable=False)       # GeoJSON Polygon, [lng, lat]
    hash_sha256 = Column(String(64), nullable=False)
    creado_en = Column(DateTime, default=datetime.utcnow)


# Los datos del inicio de una siembra: o están los tres, o el registro es de «solo cosecha» y no está ninguno. Lo exige la
# base (en una ya creada, la regla la agrega migraciones.permitir_solo_cosecha): así una siembra no pierde los suyos, y a
# una cosecha registrada sin siembra nadie se los inventa.
REGLA_SOLO_COSECHA = "ck_registro_siembra_o_solo_cosecha"
DATOS_DE_LA_SIEMBRA = ("numero_parcelas", "fecha_siembra", "fecha_cosecha_estimada")
CONDICION_SOLO_COSECHA = (
    f"(solo_cosecha IS TRUE AND {' AND '.join(f'{c} IS NULL' for c in DATOS_DE_LA_SIEMBRA)}) OR "
    f"(solo_cosecha IS NOT TRUE AND {' AND '.join(f'{c} IS NOT NULL' for c in DATOS_DE_LA_SIEMBRA)})"
)


class RegistroProduccion(Base):
    """Módulo 1 de Gestión Económica: una siembra planificada que eventualmente se cosecha, o una cosecha registrada sin
    su siembra («Ya coseché», 2026-12-21: ver solo_cosecha).
    Tabla nueva — no requiere ALTER TABLE, Base.metadata.create_all() (ya se llama al arrancar
    este servicio) la crea sola la primera vez que no exista, igual que las demás tablas de
    este proyecto."""
    __tablename__ = "registros_produccion"
    __table_args__ = (CheckConstraint(CONDICION_SOLO_COSECHA, name=REGLA_SOLO_COSECHA),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    productor_id = Column(UUID(as_uuid=True), ForeignKey("productores.id"), nullable=False)
    chacra_id = Column(UUID(as_uuid=True), ForeignKey("chacras.id"), nullable=False)

    cultivo = Column(String, nullable=False)
    numero_parcelas = Column(Integer, nullable=True)  # nulo solo en solo_cosecha, como las dos fechas de abajo
    ubicacion_cosecha = Column(String, nullable=True)

    # Costos de siembra (semillas/insumos, conocidos de entrada) vs. el costo "final" que solo
    # se conoce con certeza al cosechar (mano de obra acumulada) — por eso mano_obra arranca en 0
    # y se completa recién en completar-cosecha, no en la creación.
    costo_semillas = Column(Numeric(10, 2), nullable=False, default=0)
    costo_mano_obra = Column(Numeric(10, 2), nullable=False, default=0)
    costo_insumos = Column(Numeric(10, 2), nullable=False, default=0)
    # Ya no se pide ni se usa (se quitó del formulario de completar cosecha): se conserva solo para no tocar las
    # bases ya creadas. Las filas nuevas quedan en 0.
    costo_envio = Column(Numeric(10, 2), nullable=False, default=0)

    cantidad_cosechada = Column(Numeric(10, 2), nullable=True)
    unidad_medida = Column(String, nullable=False, default="kg")
    # "1 unidad de unidad_medida = equivalencia_kg kilogramos" — obligatorio solo si
    # unidad_medida != "kg" (validado en main.py, no acá).
    equivalencia_kg = Column(Numeric(10, 4), nullable=True)

    fecha_siembra = Column(DateTime, nullable=True)
    fecha_cosecha_estimada = Column(DateTime, nullable=True)
    fecha_cosecha_real = Column(DateTime, nullable=True)
    # «Ya coseché» (2026-12-21): el agricultor registró su cosecha después de cosechar, sin haberla seguido en ChakraShop
    # desde la siembra. Nace «cosechado» y sin datos de siembra. Su cadena empieza con cosecha_sin_siembra (y no con
    # cosecha_registrada), y no cuenta en "¿qué me conviene sembrar?". Nulo en las siembras de siempre.
    solo_cosecha = Column(Boolean, nullable=True)

    # Máquina de estados: planificado -> cosechado (o -> anulado); un registro de solo_cosecha nace ya cosechado. Al
    # completar la cosecha (con su foto) el producto nace como borrador en el catálogo. "aprobado" es histórico (rol
    # verificador retirado el 2026-10-01): lo tienen cosechas de antes, que ya tienen su producto y se tratan como
    # "cosechado"; es de solo lectura (ver el guardián de abajo).
    estado = Column(String, nullable=False, default="planificado")  # planificado | cosechado | anulado | (histórico: aprobado)
    fecha_registro = Column(DateTime, default=datetime.utcnow)

    # Evidencia en origen. Dónde estaba el agricultor (GPS del navegador) al registrar la siembra y al completar la
    # cosecha, y a cuántos km quedó de su chacra: si quedó fuera del radio, se permite igual y queda como advertencia
    # en la cadena (el GPS falla seguido en el campo). La foto de la cosecha es obligatoria y su huella SHA-256 se sella
    # en la cadena de Certificación. Columnas opcionales: en una base ya creada las agrega migraciones.py.
    siembra_latitud = Column(Float, nullable=True)
    siembra_longitud = Column(Float, nullable=True)
    siembra_distancia_km = Column(Float, nullable=True)
    cosecha_latitud = Column(Float, nullable=True)
    cosecha_longitud = Column(Float, nullable=True)
    cosecha_distancia_km = Column(Float, nullable=True)
    foto_cosecha_url = Column(String, nullable=True)
    foto_cosecha_sha256 = Column(String, nullable=True)
    foto_cosecha_fecha = Column(DateTime, nullable=True)
    # Geocerca de la siembra y de la cosecha (contornos.evaluar_geocerca). Con contorno en la chacra el método es
    # "poligono" y se anota la distancia al borde (0 si cayó dentro), la versión del contorno contra la que se midió y su
    # huella; sin contorno es "radio" (lo de siempre: distancia al punto, radio de 1,5 km) y esas tres quedan nulas.
    # resultado: dentro | cerca | fuera | precision_baja | sin_gps | radio. precision_m es la que dio el GPS del teléfono.
    # Lo mismo queda sellado como frase en la cadena de certificación: si alguna vez no coinciden, manda lo sellado.
    # Nulas en los registros de antes. En una base ya creada las agrega migraciones.py.
    siembra_metodo_geocerca = Column(String, nullable=True)
    siembra_resultado_geocerca = Column(String, nullable=True)
    siembra_distancia_borde_m = Column(Float, nullable=True)
    siembra_precision_m = Column(Float, nullable=True)
    siembra_contorno_version_id = Column(UUID(as_uuid=True), nullable=True)
    siembra_contorno_hash = Column(String(64), nullable=True)
    cosecha_metodo_geocerca = Column(String, nullable=True)
    cosecha_resultado_geocerca = Column(String, nullable=True)
    cosecha_distancia_borde_m = Column(Float, nullable=True)
    cosecha_precision_m = Column(Float, nullable=True)
    cosecha_contorno_version_id = Column(UUID(as_uuid=True), nullable=True)
    cosecha_contorno_hash = Column(String(64), nullable=True)
    # «Ya coseché»: a cuántos km de su punto de entrega estaba el agricultor, porque puede guardar ahí la cosecha. El punto lo
    # tiene Pedidos, que contesta solo la distancia: aquí nunca llega dónde es. Nula si no lo ha marcado, si no hubo GPS o si
    # Pedidos no contestó. La ven el agricultor y el admin; ni la cadena ni nada público la nombran.
    cosecha_distancia_entrega_km = Column(Float, nullable=True)
    # Cómo se obtiene este alimento y sus etapas (ver plantillas_produccion.py): la clave del alimento ("papa",
    # "huevo", "generica_temporada"...) y su tipo (temporada | frutal | crianza | elaboracion). None en los registros
    # de antes (decisión del usuario 2026-10-07: esos se quedan con sus 3 costos). Con plantilla, costo_semillas,
    # costo_insumos y costo_mano_obra son la suma de sus gastos (GastoProduccion) por rubro.
    plantilla = Column(String, nullable=True)
    tipo_produccion = Column(String, nullable=True)


# Estados que solo quedan en registros de antes: se leen, pero nada puede escribirlos.
ESTADOS_HISTORICOS = frozenset({"aprobado"})


@event.listens_for(RegistroProduccion.estado, "set", active_history=True)
def _ningun_registro_pasa_a_un_estado_historico(_registro, nuevo, anterior, _iniciador):
    """"aprobado" es histórico (rol verificador retirado el 2026-10-01): ningún endpoint ni transición puede llevar un
    registro ahí, ni crearlo así. Los que ya lo tienen se cargan sin pasar por aquí (leer no dispara el evento)."""
    if nuevo in ESTADOS_HISTORICOS and nuevo != anterior:
        raise ValueError(f'"{nuevo}" es un estado histórico de solo lectura: ningún registro puede pasar a él.')


class HistorialVerificacionCosecha(Base):
    """Histórico: rol verificador retirado el 2026-10-01. Las decisiones que tomaba el verificador sobre cada cosecha
    (aprobada o rechazada, con su motivo). Ya no se escriben filas nuevas: quedan las de antes, y la limpieza QA borra
    las de una siembra cuando la borra. verificador_id es el usuario_id de quien decidió; no es un ForeignKey porque los
    perfiles de verificador viven en la base de Certificación."""
    __tablename__ = "historial_verificacion_cosecha"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    registro_produccion_id = Column(UUID(as_uuid=True), ForeignKey("registros_produccion.id"), nullable=False)
    verificador_id = Column(UUID(as_uuid=True), nullable=False)
    accion = Column(String, nullable=False)  # aprobado | rechazado
    motivo = Column(String, nullable=True)  # el motivo de un "rechazado"
    fecha = Column(DateTime, default=datetime.utcnow)



class GastoProduccion(Base):
    """Un gasto de una siembra (o de un periodo de crianza, o de una elaboración) en una de sus etapas: "Aporque: 4
    jornales × S/ 50", "Siembra: semilla S/ 600". Se anota cuando ocurre, no solo al sembrar y al cosechar."""
    __tablename__ = "gastos_produccion"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    registro_id = Column(UUID(as_uuid=True), ForeignKey("registros_produccion.id"), nullable=False, index=True)
    etapa = Column(String, nullable=False)
    rubro = Column(String, nullable=False)
    descripcion = Column(String, nullable=True)
    cantidad = Column(Numeric(12, 2), nullable=True)
    unidad = Column(String, nullable=True)
    precio_unitario = Column(Numeric(12, 2), nullable=True)
    # Mano de obra como se cuenta en el campo (validación con usuarios del 2026-10-14, A04): cuántos peones y cuántos
    # días (medio día = 0.5); los jornales (cantidad) son peones × días. Nulos en los gastos de antes, anotados en jornales.
    peones = Column(Integer, nullable=True)
    dias = Column(Numeric(6, 2), nullable=True)
    monto = Column(Numeric(12, 2), nullable=False)
    fecha = Column(DateTime, nullable=False, default=datetime.utcnow)
    fecha_registro = Column(DateTime, nullable=False, default=datetime.utcnow)
