import hashlib
import models
from datetime import datetime
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

HASH_GENESIS = "0" * 64


def calcular_hash(indice, producto_id, evento, datos, fecha, hash_anterior, referencia=None) -> str:
    # La referencia va al final y solo si existe: los bloques de antes (sin ella) dan el mismo hash que siempre. Detrás
    # de hash_anterior, que mide siempre 64 caracteres, no se confunde con el resto.
    contenido = f"{indice}{producto_id}{evento}{datos}{fecha}{hash_anterior}{referencia or ''}"
    return hashlib.sha256(contenido.encode()).hexdigest()


INTENTOS_CREAR_BLOQUE = 5


class BloqueYaExiste(Exception):
    """Otro proceso selló la misma referencia justo antes (índice uq_bloque_producto_evento_referencia)."""

    def __init__(self, bloque):
        super().__init__(f"Ya existe el bloque {bloque.indice} con esa referencia")
        self.bloque = bloque


def bloque_con_referencia(db, producto_id, evento: str, referencia: str):
    return db.query(models.Bloque).filter(
        models.Bloque.producto_id == producto_id,
        models.Bloque.evento == evento,
        models.Bloque.referencia == referencia,
    ).first()


def crear_bloque_unico(db, producto_id: str, evento: str, datos: str, referencia: str, foto_url: str = None):
    """Sella `referencia` una sola vez: (bloque, True) si lo crea, (el que ya estaba, False) si ya existía, aunque dos
    llamadas lleguen a la vez (la base impide el segundo y aquí se devuelve el primero)."""
    existente = bloque_con_referencia(db, producto_id, evento, referencia)
    if existente:
        return existente, False
    try:
        return crear_bloque(db, producto_id, evento, datos, foto_url=foto_url, referencia=referencia), True
    except BloqueYaExiste as ya:
        return ya.bloque, False


def _ultimo_bloque(db, producto_id):
    return db.query(models.Bloque).filter(
        models.Bloque.producto_id == producto_id
    ).order_by(models.Bloque.indice.desc()).first()


def crear_bloque(db, producto_id: str, evento: str, datos: str = None, foto_url: str = None,
                 referencia: str = None) -> models.Bloque:
    """Agrega un bloque al final de la cadena del producto.

    La base exige un índice único por producto (uq_bloque_producto_indice): si otro proceso agregó un
    bloque entre que se leyó el último y se insertó este, el insert falla, se vuelve a leer el último
    (ahora el del otro proceso) y se reintenta con el índice siguiente. Sin esto, dos escrituras
    simultáneas dejaban dos bloques con el mismo índice y la cadena bifurcada.

    Con `referencia`, si el insert falló porque otro proceso ya selló esa misma referencia, no se reintenta: lanza
    BloqueYaExiste con ese bloque (ver crear_bloque_unico)."""
    for intento in range(1, INTENTOS_CREAR_BLOQUE + 1):
        ultimo = _ultimo_bloque(db, producto_id)

        if ultimo:
            indice = ultimo.indice + 1
            hash_anterior = ultimo.hash_actual
        else:
            indice = 0
            hash_anterior = HASH_GENESIS

        fecha = datetime.utcnow()
        hash_actual = calcular_hash(indice, producto_id, evento, datos, str(fecha), hash_anterior, referencia)

        nuevo_bloque = models.Bloque(
            producto_id=producto_id,
            indice=indice,
            evento=evento,
            datos=datos,
            fecha=fecha,
            hash_anterior=hash_anterior,
            hash_actual=hash_actual,
            foto_url=foto_url,
            referencia=referencia,
        )
        db.add(nuevo_bloque)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if referencia is not None:
                ya_sellado = bloque_con_referencia(db, producto_id, evento, referencia)
                if ya_sellado:
                    raise BloqueYaExiste(ya_sellado)
            if intento == INTENTOS_CREAR_BLOQUE:
                raise HTTPException(
                    status_code=409,
                    detail="No se pudo registrar el evento porque se estaba registrando otro a la vez. Intenta de nuevo.",
                )
            continue
        db.refresh(nuevo_bloque)
        return nuevo_bloque

def verificar_cadena(db, producto_id: str) -> dict:
    bloques = db.query(models.Bloque).filter(
        models.Bloque.producto_id == producto_id
    ).order_by(models.Bloque.indice).all()

    if not bloques:
        return {"valido": True, "total_bloques": 0, "mensaje": "Sin historial de certificación aún"}

    hash_esperado = HASH_GENESIS
    for bloque in bloques:
        recalculado = calcular_hash(
            bloque.indice, str(bloque.producto_id), bloque.evento,
            bloque.datos, str(bloque.fecha), hash_esperado, bloque.referencia,
        )
        if bloque.hash_anterior != hash_esperado or bloque.hash_actual != recalculado:
            return {
                "valido": False,
                "total_bloques": len(bloques),
                "mensaje": f"Alteración detectada en el bloque #{bloque.indice} ({bloque.evento})",
            }
        hash_esperado = bloque.hash_actual

    return {"valido": True, "total_bloques": len(bloques), "mensaje": "Cadena íntegra, sin alteraciones"}

def construir_arbol_merkle(hashes: list[str]) -> str:
    if not hashes:
        return HASH_GENESIS

    nivel = hashes[:]
    while len(nivel) > 1:
        if len(nivel) % 2 == 1:
            nivel.append(nivel[-1])  # duplica el último si es impar

        siguiente_nivel = []
        for i in range(0, len(nivel), 2):
            combinado = nivel[i] + nivel[i + 1]
            siguiente_nivel.append(hashlib.sha256(combinado.encode()).hexdigest())
        nivel = siguiente_nivel

    return nivel[0]


def generar_certificado_pedido(db, pedido_id: str, productos_ids: list[str]) -> dict:
    detalle = []
    for producto_id in productos_ids:
        ultimo_bloque = db.query(models.Bloque).filter(
            models.Bloque.producto_id == producto_id
        ).order_by(models.Bloque.indice.desc()).first()

        if not ultimo_bloque:
            continue  # producto sin historial de certificación aún, se omite

        detalle.append({
            "producto_id": str(producto_id),
            "hash": ultimo_bloque.hash_actual,
        })

    if not detalle:
        raise HTTPException(status_code=422, detail="Ninguno de los productos del pedido tiene historial de certificación")

    hashes = [item["hash"] for item in detalle]
    raiz = construir_arbol_merkle(hashes)

    return {"merkle_root": raiz, "detalle": detalle}