import uuid
from datetime import datetime
from sqlalchemy import Column, String, Numeric, Integer, DateTime
from sqlalchemy.dialects.postgresql import UUID
from comun.database import Base
from sqlalchemy import Boolean, Column, String, Numeric, Integer, Date, DateTime, ForeignKey, UniqueConstraint, Index, event, text
from sqlalchemy.orm import relationship

class Producto(Base):
    __tablename__ = "productos"
    __table_args__ = (
        # Un solo producto por cosecha aprobada — evita duplicados si Productores reintenta
        # crear_producto_desde_cosecha (ej. tras un timeout de red que sí llegó a completarse
        # del lado de Productos). NULL no choca contra NULL en Postgres, así que los productos
        # creados a mano (sin registro_produccion_id) conviven sin problema entre sí.
        UniqueConstraint("registro_produccion_id", name="uq_producto_registro_produccion"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    productor_id = Column(UUID(as_uuid=True), nullable=False)
    productor_nombre = Column(String, nullable=False)  # copia replicada
    nombre = Column(String, nullable=False)
    # Lo que el agricultor cuenta del producto (variedad, cómo se cultivó, para qué sirve). Opcional, hasta 600
    # caracteres; se edita en el borrador y se muestra en la página del producto.
    descripcion = Column(String, nullable=True)
    # Unidades en que se puede vender ("kg,saco,arroba"), según el alimento (las manda Productores al crear el borrador).
    # NULL en los productos de antes: para esos rige la lista de su categoría (ver unidades_permitidas_de en main.py).
    unidades_permitidas = Column(String, nullable=True)
    imagen_url = Column(String, nullable=True)
    categoria = Column(String)
    # Nullable: un producto en estado "borrador" puede no tener precio todavía (ver estado).
    precio = Column(Numeric(10, 2), nullable=True)
    stock = Column(Integer, default=0)
    unidad_medida = Column(String, default="kg")
    # Dos fechas (2026-11-16; antes solo fecha_publicacion, que se ponía al crear el borrador):
    # - fecha_creacion: cuando nace el producto (el borrador), a mano o desde una cosecha.
    # - fecha_publicacion: cuando sale a la venta (PATCH /productos/{id}/publicar). Nula mientras es borrador. Un
    #   producto que se inserta ya a la venta (semillas, pruebas) la recibe al insertarse: ver el evento de abajo.
    fecha_creacion = Column(DateTime, default=datetime.utcnow)
    fecha_publicacion = Column(DateTime, nullable=True)
    # borrador: recién creado (a mano vía POST /productos, o automático vía
    # /productos/interno/crear-desde-cosecha), no aparece en GET /productos hasta que el
    # productor lo complete y publique (PATCH /productos/{id}/publicar). en_transito: publicado
    # por el productor pero todavía viajando al almacén central — visible en el catálogo, pero
    # solo reservable (POST /productos/{id}/reservar), no comprable. disponible (antes se
    # llamaba "publicado"): un Admin confirmó que llegó al almacén (PATCH
    # /productos/{id}/confirmar-llegada-almacen) — recién ahí es comprable de verdad. Mismo
    # patrón de nomenclatura que pagos.estado / transporte Envio.estado.
    # cerrado (2026-12-21): un borrador que el agricultor vendió entero por su cuenta, sin poner nada en ChakraShop. No
    # queda nada que publicar, así que sale de sus borradores pendientes; sus ventas siguen contando en sus cuentas. Si
    # anula una de esas ventas, vuelve a ser borrador. Tan privado como un borrador (SIN_PUBLICAR).
    estado = Column(String, nullable=False, default="borrador")  # borrador | en_transito | disponible | cerrado
    # NO es un ForeignKey real a pesar del nombre: RegistroProduccion vive en la base de datos
    # del servicio Productores, una BD completamente distinta — mismo caso que
    # Envio.pedido_id en Transporte. Nulo para productos creados a mano (el flujo de siempre);
    # solo se llena cuando el producto nace automáticamente al completarse una cosecha.
    registro_produccion_id = Column(UUID(as_uuid=True), nullable=True)
    # "1 unidad de unidad_medida = equivalencia_kg kilogramos" — null si unidad_medida YA es "kg"
    # (no hace falta factor, 1 kg = 1 kg). Mismo campo/criterio que
    # RegistroProduccion.equivalencia_kg en Productores, copiado acá al crear el producto (ver
    # crear_producto_desde_cosecha) para que Pedidos pueda calcular un peso real (ver
    # crear_pedido en pedidos/main.py) sin tener que ir a buscarlo a otro servicio.
    equivalencia_kg = Column(Numeric(10, 4), nullable=True)
    # Venta fuera de ChakraShop (decisión del 2026-12-12): el agricultor elige en el borrador cuánto de su cosecha pone
    # a la venta aquí, y el resto lo vende por su cuenta. Las dos en unidad_medida y enteras, como el stock.
    # - cantidad_cosechada: lo cosechado, copiado de la cosecha al crear el borrador (en los borradores de antes, su
    #   stock: ver migraciones.completar_cantidad_cosechada). Nula en los productos publicados antes de este cambio:
    #   esos salieron a la venta con toda su cosecha, así que no les quedó nada fuera.
    # - cantidad_publicada: el stock al publicar, lo que se puso en ChakraShop. Nula mientras es borrador (ahí vale el
    #   stock) y en los publicados antes de este cambio.
    cantidad_cosechada = Column(Integer, nullable=True)
    cantidad_publicada = Column(Integer, nullable=True)

# Los productos que nunca salieron a la venta aquí: solo los ven su agricultor y el admin, y lo que pusieron en
# ChakraShop es su stock (cantidad_publicada queda nula).
SIN_PUBLICAR = ("borrador", "cerrado")


@event.listens_for(Producto, "before_insert")
def _fecha_de_publicacion_al_insertar_a_la_venta(_mapper, _conexion, producto):
    """Un producto que se inserta directamente a la venta (no como borrador) se publica en ese momento."""
    if producto.estado not in (None, *SIN_PUBLICAR) and producto.fecha_publicacion is None:
        producto.fecha_publicacion = producto.fecha_creacion or datetime.utcnow()


class ProductoImagen(Base):
    __tablename__ = "producto_imagenes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    producto_id = Column(UUID(as_uuid=True), ForeignKey("productos.id"), nullable=False)
    url = Column(String, nullable=False)
    orden = Column(Integer, default=0)

    producto = relationship("Producto", backref="imagenes")

class Resena(Base):
    __tablename__ = "resenas"
    __table_args__ = (
        # Una reseña por comprador y producto (antes se podía repetir sin límite y subir el promedio a mano). En una
        # base que ya existía, create_all no agrega la restricción: main.py crea el mismo índice al arrancar.
        UniqueConstraint("producto_id", "usuario_id", name="uq_resena_producto_usuario"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    producto_id = Column(UUID(as_uuid=True), ForeignKey("productos.id"), nullable=False)
    usuario_id = Column(UUID(as_uuid=True), nullable=False)
    usuario_nombre = Column(String, nullable=False)
    calificacion = Column(Integer, nullable=False)  # 1 a 5
    comentario = Column(String, nullable=True)
    fecha_creacion = Column(DateTime, default=datetime.utcnow)

class Reserva(Base):
    """Registro de interés de un comprador en un producto "en_transito" — sin monto ni estado de
    pago, a propósito: no es una compra, solo sirve para saber a quién avisar (ver
    GET /productos/{id}/reservas) cuando el Admin confirme la llegada al almacén y el producto
    pase a "disponible" (ese aviso todavía no está conectado con Notificaciones, ver el TODO en
    confirmar_llegada_almacen en main.py)."""
    __tablename__ = "reservas"
    __table_args__ = (
        # Mismo criterio que uq_producto_registro_produccion: evitar duplicados es un constraint
        # de base de datos, no solo el SELECT-antes-de-insertar del endpoint (que por sí solo
        # sería vulnerable a una carrera entre el chequeo y el insert).
        UniqueConstraint("producto_id", "comprador_id", name="uq_reserva_producto_comprador"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # FK real (a diferencia de comprador_id): Reserva vive en la misma base que Producto.
    producto_id = Column(UUID(as_uuid=True), ForeignKey("productos.id"), nullable=False)
    # NO es un ForeignKey real: el comprador es un Usuario del servicio Usuarios, otra base
    # completamente distinta — mismo caso que Producto.productor_id.
    comprador_id = Column(UUID(as_uuid=True), nullable=False)
    fecha_creacion = Column(DateTime, default=datetime.utcnow)
    # H7 (validación con usuarios del 2026-10-13): cuánto le interesa, opcional (p. ej. 2 sacos). Sigue sin ser una
    # compra: no aparta stock, solo informa al agricultor y al Admin cuánto se pide.
    cantidad = Column(Numeric(10, 2), nullable=True)
    unidad = Column(String, nullable=True)
    # Cuándo salió su aviso de "ya llegó al almacén" (nulo: todavía espera). Con varios envíos al almacén por producto
    # (2026-12-21), cada llegada avisa solo a las reservas que esperan; quien ya fue avisado y vuelve a reservar (otro
    # envío en camino) reusa su fila y espera de nuevo.
    avisada_en = Column(DateTime, nullable=True)

class UnidadAlternativa(Base):
    """Una unidad adicional en la que se puede comprar un Producto, con su propio precio — no
    reemplaza ni modifica precio/unidad_medida del producto (la unidad "base"), los complementa.
    Ej.: un producto base en "kg" a S/5/kg puede venderse TAMBIÉN por "saco" a S/45, con
    factor_a_base=10 (1 saco = 10 kg)."""
    __tablename__ = "unidades_alternativas"
    __table_args__ = (
        # Un producto no puede tener dos filas para la misma unidad alternativa — mismo criterio
        # que uq_producto_registro_produccion: constraint de base de datos, no solo el chequeo de
        # aplicación (que por sí solo sería vulnerable a una carrera entre el chequeo y el insert).
        UniqueConstraint("producto_id", "unidad", name="uq_unidad_alternativa_producto_unidad"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # FK real: UnidadAlternativa vive en la misma base que Producto.
    producto_id = Column(UUID(as_uuid=True), ForeignKey("productos.id"), nullable=False)
    unidad = Column(String, nullable=False)
    precio = Column(Numeric(10, 2), nullable=False)
    # "1 unidad de ESTA unidad alternativa = factor_a_base unidades de Producto.unidad_medida" —
    # mismo espíritu que RegistroProduccion.equivalencia_kg en Productores, pero generalizado a
    # cualquier unidad base (no siempre kg) y con precio propio, no solo para un cálculo interno.
    factor_a_base = Column(Numeric(10, 4), nullable=False)

    producto = relationship("Producto", backref="unidades_alternativas")

class VentaFuera(Base):
    """Lo que el agricultor vendió por su cuenta, fuera de ChakraShop, de lo que le quedó de una cosecha (lo que no puso
    a la venta aquí o lo que retiró del almacén). Sirve para sus cuentas (la ganancia real de la cosecha) y, con su
    precio, de referencia para productos parecidos. No toca el stock: lo vendido fuera nunca estuvo a la venta aquí.
    El agricultor no la borra: la anula (anulada_en), igual que una siembra."""
    __tablename__ = "ventas_fuera"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    producto_id = Column(UUID(as_uuid=True), ForeignKey("productos.id"), nullable=False, index=True)
    # Copia de Producto.productor_id (otra base, sin FK): para filtrar las del agricultor sin unir con productos.
    productor_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    # En unidad_medida del producto. Admite decimales (medio saco), a diferencia del stock.
    cantidad = Column(Numeric(10, 2), nullable=False)
    # Soles por unidad_medida. Opcional: sin precio, solo cuenta la cantidad.
    precio_unitario = Column(Numeric(10, 2), nullable=True)
    fecha_venta = Column(DateTime, nullable=False)  # el día que vendió (lo dice el agricultor)
    fecha_registro = Column(DateTime, default=datetime.utcnow, nullable=False)
    anulada_en = Column(DateTime, nullable=True)


class RetiroAlmacen(Base):
    """El agricultor saca del almacén parte de su producto para venderlo por su cuenta. Al pedirlo, esa cantidad sale
    del stock (nadie más puede comprarla); el admin confirma cuando se la entrega en el almacén. Mientras está
    pendiente, el agricultor o el admin pueden cancelarlo y la cantidad vuelve al stock.
    estado: pendiente -> entregado | cancelado."""
    __tablename__ = "retiros_almacen"
    __table_args__ = (
        # Un solo retiro pendiente por producto: la base lo impide aunque dos pedidos lleguen a la vez.
        Index("uq_retiro_pendiente_por_producto", "producto_id", unique=True,
              postgresql_where=text("estado = 'pendiente'")),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    producto_id = Column(UUID(as_uuid=True), ForeignKey("productos.id"), nullable=False, index=True)
    productor_id = Column(UUID(as_uuid=True), nullable=False, index=True)
    cantidad = Column(Integer, nullable=False)  # en unidad_medida, entera como el stock del que sale
    # pendiente → entregado (el admin se lo dio), cancelado (el agricultor, o el admin con motivo) o vencido (pasó su día
    # de recojo sin entrega: la cantidad vuelve a la venta; lo hace retiros.vencer_retiros).
    estado = Column(String, nullable=False, default="pendiente")
    fecha_solicitud = Column(DateTime, default=datetime.utcnow, nullable=False)
    fecha_resolucion = Column(DateTime, nullable=True)
    # Quién lo cerró: "admin" (entregado o cancelado), "productor" (cancelado) o "sistema" (vencido), y el usuario (sub
    # del token; nulo si venció).
    resuelto_por_rol = Column(String, nullable=True)
    resuelto_por = Column(String, nullable=True)
    # Lo que anotó el admin al entregarlo, o por qué se canceló.
    nota = Column(String, nullable=True)
    # El día (en Perú) en que el agricultor dijo que pasa a recogerlo: hoy o hasta 7 días adelante. Si termina ese día sin
    # entrega, vence. Nulo solo en una base de antes: retiros.dar_plazo_a_los_pendientes_de_antes le pone uno al arrancar.
    fecha_recojo = Column(Date, nullable=True)
    # Quién lo pidió (sub del token del agricultor): a esa cuenta le llegan los avisos. Nulo en los retiros de antes.
    solicitado_por = Column(String, nullable=True)
    # Cuándo salió el aviso de "mañana es tu último día" (nulo: todavía no salió). Sale una sola vez.
    aviso_por_vencer_en = Column(DateTime, nullable=True)
    # Cuándo quedó sellado en la cadena de certificación (solo los entregados; nulo: falta sellarlo y se reintenta).
    sellado_en = Column(DateTime, nullable=True)


class OfertaDirecta(Base):
    """«En ChakraShop, lo entrego yo» (decisiones del usuario del 2026-12-21): la parte de su cosecha que el agricultor
    ofrece en ChakraShop y entrega él mismo, sin pasar por el almacén. Una por producto, con su propio stock: sale de «Te
    queda por vender» (lo que tiene él) y quitarla lo devuelve ahí; una venta por su cuenta nunca la toca.
    Sin ubicación a propósito: dónde está y hasta dónde llega lo guarda Pedidos en el perfil de entrega del agricultor,
    que solo ve él. Los compradores la ven solo con la venta directa abierta (ofertas.venta_directa_activa).
    - stock: lo que se puede comprar ahora. Baja con cada pedido directo y vuelve si el pedido se cancela.
    - asignada: lo que el agricultor puso en la oferta y no quitó. asignada - stock es lo vendido (neto de devoluciones),
      así que «Te queda por vender» resta asignada."""
    __tablename__ = "ofertas_directas"
    __table_args__ = (
        UniqueConstraint("producto_id", name="uq_oferta_directa_producto"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    producto_id = Column(UUID(as_uuid=True), ForeignKey("productos.id"), nullable=False)
    productor_id = Column(UUID(as_uuid=True), nullable=False, index=True)  # copia de Producto.productor_id
    stock = Column(Integer, nullable=False, default=0)      # en unidad_medida, entero como el stock del almacén
    asignada = Column(Integer, nullable=False, default=0)
    fecha_creacion = Column(DateTime, default=datetime.utcnow, nullable=False)
    fecha_actualizacion = Column(DateTime, default=datetime.utcnow, nullable=False)
    # Cuándo quedó sellado su bloque «En venta directa del agricultor» en la cadena (nulo: falta, y se reintenta). Se
    # sella una vez, cuando la oferta sale a la venta de verdad: producto publicado, con stock y la venta directa abierta.
    sellado_en = Column(DateTime, nullable=True)


class EnvioAlmacen(Base):
    """Cada vez que el agricultor manda parte de su cosecha al almacén (decisiones del usuario del 2026-12-21): el
    primero al publicar (al_publicar: lo que puso en el borrador para el almacén) y otro con cada «Mandar al almacén»,
    que sale de «Te queda por vender».
    Viaja (en_camino) hasta que el admin confirma cuánto llegó (recibido): eso SUMA al stock del almacén y sella su
    propio bloque en la cadena. Las reglas de la primera llegada valen para todas: no se recibe más de lo mandado, y si
    llega menos, la diferencia (merma) queda escrita en su bloque y no vuelve a «Te queda por vender».
    Mientras la cosecha la tenga él, puede mandar menos de lo que declaró (envios_almacen.py): cantidad pasa a ser la nueva,
    y con 0 el envío queda anulado.
    Un solo envío en camino por producto a la vez: la base lo impide aunque dos lleguen juntos.
    El primer envío de un producto conserva lo de siempre: mientras viaja, el producto está en_transito y su stock es lo
    declarado; al llegar, el stock pasa a ser lo recibido."""
    __tablename__ = "envios_almacen"
    __table_args__ = (
        Index("uq_envio_almacen_en_camino_por_producto", "producto_id", unique=True,
              postgresql_where=text("estado = 'en_camino'")),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    producto_id = Column(UUID(as_uuid=True), ForeignKey("productos.id"), nullable=False, index=True)
    productor_id = Column(UUID(as_uuid=True), nullable=False, index=True)  # copia de Producto.productor_id
    cantidad = Column(Integer, nullable=False)  # lo que manda, en unidad_medida
    cantidad_inicial = Column(Integer, nullable=True)  # lo que declaró al principio, si después la bajó
    bajado_en = Column(DateTime, nullable=True)        # cuándo la bajó por última vez
    # True: el que nació al publicar (su cantidad es cantidad_publicada, que ya no está en «Te queda por vender»).
    # False: un «Mandar al almacén» posterior, que se resta de «Te queda por vender».
    al_publicar = Column(Boolean, nullable=False, default=False)
    estado = Column(String, nullable=False, default="en_camino")  # en_camino | recibido | anulado (la bajó a 0)
    fecha_creacion = Column(DateTime, default=datetime.utcnow, nullable=False)
    # Quién lo mandó (sub del token del agricultor). Nulo en el primero de los productos que ya viajaban antes.
    solicitado_por = Column(String, nullable=True)
    # Lo que comprobó el admin al recibirlo. En uno que sigue en_camino: ya lo pesó, pero falta que Certificación conteste.
    cantidad_recibida = Column(Integer, nullable=True)
    observaciones = Column(String, nullable=True)
    fecha_llegada = Column(DateTime, nullable=True)
    recibido_por = Column(String, nullable=True)


class BusquedaLog(Base):
    __tablename__ = "busqueda_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    termino = Column(String, nullable=False)
    fecha = Column(DateTime, default=datetime.utcnow)