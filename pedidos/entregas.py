"""«En ChakraShop, lo entrego yo»: cómo entrega cada agricultor y cuánto le cuesta al comprador (decisiones del usuario del
2026-12-21).

- El perfil de entrega (models.PerfilDeEntrega) lo llena el agricultor: si entrega él mismo, su punto de entrega y cuánto
  cobra por cada tramo («Hasta 10 km», «Hasta 25 km», «Toda la región»), o «No llego» (vacío). El recargo por peso es el
  mismo que desde el almacén (tarifas.py).
- Su punto de entrega suele ser su casa: solo lo ve él, en su perfil. Nunca sale en otra respuesta, en un evento ni en un
  log. Por eso viaja siempre en el cuerpo de las peticiones (las direcciones quedan escritas en los registros del gateway
  y de cada servicio) y a los demás servicios solo se les dice la distancia a él, nunca dónde está.
- Al comprador se le dice el precio, no la distancia. Probando muchos destinos podría deducir de dónde sale el pedido, así
  que se mide desde el centro de una celda de unos 3 km (centro_de_la_celda: hasta 2,1 km del punto real) y cada comprador
  consulta como mucho MAXIMO_DE_DESTINOS_POR_DIA lugares distintos al día (destino_de_hoy).
- Al agricultor que deja vencer VENCIDOS_PARA_PAUSAR pedidos en DIAS_DE_LOS_VENCIDOS días se le pausan las entregas: no
  recibe pedidos nuevos hasta que un admin lo reactive. Desde ahí se vuelve a contar.
- Los compradores solo compran así con la venta directa abierta (comun/venta_directa.py). El perfil se puede llenar antes.
"""
import logging
import math
from datetime import date, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import and_, func, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

import models
from comun.venta_directa import venta_directa_activa
from eventos import registrar_evento
from tarifas import COSTO_ENVIO_MAS_DE_25KM, COSTO_ENVIO_TRAMOS, calcular_distancia_km, dentro_de_ayacucho
from ventas import HORAS_PERU

logger = logging.getLogger("pedidos.entregas")

# Hasta cuántos km llega cada tramo y en qué columna del perfil está su precio (NULL = «No llego»).
TRAMOS = ((10, "precio_10km"), (25, "precio_25km"), (math.inf, "precio_region"))
# Con lo que empieza su perfil: lo mismo que cuesta el envío desde el almacén. Él los cambia.
PRECIOS_SUGERIDOS = {"precio_10km": COSTO_ENVIO_TRAMOS[0][1], "precio_25km": COSTO_ENVIO_TRAMOS[1][1],
                     "precio_region": COSTO_ENVIO_MAS_DE_25KM}
PRECIO_MAXIMO = 500  # por si se escribe un cero de más

# La celda desde la que se mide: unos 3 km de lado en Ayacucho (un grado de latitud son 111,2 km; uno de longitud, 108,4).
CELDA_LATITUD, CELDA_LONGITUD = 0.027, 0.0277

MAXIMO_DE_DESTINOS_POR_DIA = 3
KM_DEL_MISMO_LUGAR = 0.5  # mover un poco el marcador del mapa no es consultar otro lugar

VENCIDOS_PARA_PAUSAR = 2
DIAS_DE_LOS_VENCIDOS = 30

VENTA_DIRECTA_CERRADA = "La venta directa del agricultor todavía no está abierta."
# El mismo mensaje si no llega hasta ahí, si dejó de entregar o si está en pausa: el porqué es asunto del agricultor.
NO_ENTREGA_AHI = ("Por ahora el agricultor no puede entregar en ese lugar. Elige otro lugar de entrega, o compra lo que sale "
                  "del almacén.")


def exigir_abierta() -> None:
    if not venta_directa_activa():
        raise HTTPException(status_code=409, detail=VENTA_DIRECTA_CERRADA)


# ---------------------------------------------------------------- el perfil del agricultor

def perfil_de(db: Session, usuario_id):
    """El perfil de entrega del agricultor con sesión, o None si todavía no lo llenó. Se busca por su cuenta, así no hace
    falta preguntarle a Productores quién es."""
    return (db.query(models.PerfilDeEntrega).filter(models.PerfilDeEntrega.usuario_id == usuario_id)
            .order_by(models.PerfilDeEntrega.fecha_actualizacion.desc()).first())


def cuenta_de(db: Session, productor_id) -> str | None:
    """La cuenta (usuario_id) de un agricultor que entrega, para avisarle. None si no tiene perfil de entrega."""
    usuario_id = (db.query(models.PerfilDeEntrega.usuario_id)
                  .filter(models.PerfilDeEntrega.productor_id == productor_id).scalar())
    return str(usuario_id) if usuario_id else None


def comprobar_perfil(datos) -> None:
    """422, con lo que le falta, si con esos datos no se puede calcular cuánto cobra."""
    punto = (datos.punto_latitud, datos.punto_longitud)
    if punto != (None, None):
        if None in punto or not dentro_de_ayacucho(*punto):
            raise HTTPException(status_code=422, detail="Tu punto de entrega tiene que estar dentro de la región de Ayacucho.")
    if not datos.entrega:
        return
    if punto == (None, None):
        raise HTTPException(status_code=422, detail="Marca tu punto de entrega en el mapa: desde ahí se calcula el envío.")
    if datos.precio_10km is None:
        raise HTTPException(status_code=422, detail="Pon cuánto cobras por entregar hasta 10 km. Si no cobras, pon 0.")
    if datos.precio_region is not None and datos.precio_25km is None:
        raise HTTPException(status_code=422, detail="Si llegas a toda la región, pon también cuánto cobras hasta 25 km.")


def guardar_perfil(db: Session, productor: dict, usuario_id, datos):
    """Crea o cambia el perfil. Primero la fila vacía y después los datos, con la fila bloqueada: así ninguna de las dos
    consultas puede fallar por una clave repetida (Postgres escribe en su log la consulta que falla, con el punto)."""
    comprobar_perfil(datos)
    db.execute(insert(models.PerfilDeEntrega).values(productor_id=productor["id"], usuario_id=usuario_id, entrega=False)
               .on_conflict_do_nothing())
    perfil = (db.query(models.PerfilDeEntrega).filter(models.PerfilDeEntrega.productor_id == productor["id"])
              .with_for_update().populate_existing().one())
    perfil.usuario_id, perfil.productor_nombre = usuario_id, productor.get("nombre")
    for campo in ("entrega", "punto_latitud", "punto_longitud", *PRECIOS_SUGERIDOS):
        setattr(perfil, campo, getattr(datos, campo))
    db.commit()
    db.refresh(perfil)
    return perfil


def distancia_al_punto(perfil, latitud: float, longitud: float) -> float | None:
    """A cuántos km de su punto de entrega está ese lugar; None si no lo ha marcado."""
    if perfil is None or perfil.punto_latitud is None:
        return None
    return calcular_distancia_km(perfil.punto_latitud, perfil.punto_longitud, latitud, longitud)


# ---------------------------------------------------------------- cuánto cobra por llevarlo

def centro_de_la_celda(latitud: float, longitud: float) -> tuple[float, float]:
    return ((math.floor(latitud / CELDA_LATITUD) + 0.5) * CELDA_LATITUD,
            (math.floor(longitud / CELDA_LONGITUD) + 0.5) * CELDA_LONGITUD)


def _entregan_ahora():
    """La condición SQL de los agricultores que hoy reciben pedidos: entregan, marcaron su punto y no están en pausa."""
    Perfil = models.PerfilDeEntrega
    return and_(Perfil.entrega.is_(True), Perfil.pausada_en.is_(None), Perfil.punto_latitud.isnot(None),
                Perfil.punto_longitud.isnot(None))


def costo_base(perfil, latitud: float, longitud: float) -> float | None:
    """Lo que cobra este agricultor por llevar un pedido hasta ahí, sin el recargo por peso. None si no llega."""
    km = calcular_distancia_km(*centro_de_la_celda(perfil.punto_latitud, perfil.punto_longitud), latitud, longitud)
    precio = next(getattr(perfil, columna) for hasta_km, columna in TRAMOS if km <= hasta_km)
    return None if precio is None else float(precio)


def costo_base_de(db: Session, productor_id, latitud: float, longitud: float) -> float:
    """El costo_base de un agricultor, o 409 si por ahora no puede entregar ahí."""
    perfil = db.query(models.PerfilDeEntrega).filter(models.PerfilDeEntrega.productor_id == productor_id,
                                                     _entregan_ahora()).first()
    costo = costo_base(perfil, latitud, longitud) if perfil is not None else None
    if costo is None:
        raise HTTPException(status_code=409, detail=NO_ENTREGA_AHI)
    return costo


def quienes_llegan(db: Session, latitud: float, longitud: float) -> list[dict]:
    """Los agricultores que entregan en ese lugar y cuánto cobra cada uno, sin el recargo por peso."""
    perfiles = db.query(models.PerfilDeEntrega).filter(_entregan_ahora()).order_by(models.PerfilDeEntrega.productor_id).all()
    costos = [(perfil.productor_id, costo_base(perfil, latitud, longitud)) for perfil in perfiles]
    return [{"productor_id": productor_id, "costo_envio": costo} for productor_id, costo in costos if costo is not None]


# ---------------------------------------------------------------- hasta 3 lugares por comprador al día

def hoy_en_peru() -> date:
    return (datetime.utcnow() - HORAS_PERU).date()


def destino_de_hoy(db: Session, usuario_id, latitud: float, longitud: float) -> tuple[float, float, int]:
    """El lugar con el que se calcula el envío de este comprador, y cuántos más puede consultar hoy: (latitud, longitud,
    quedan). Si ya consultó uno a menos de KM_DEL_MISMO_LUGAR, es ese (con sus coordenadas, no con las nuevas: moviéndose
    de a poco tampoco se averigua nada más). Si es nuevo queda anotado en el acto, aunque después el pedido no se haga.
    429 si ya consultó los tres.

    Hace commit: se llama antes de empezar a escribir otra cosa. El candado por comprador turna dos peticiones a la vez."""
    db.execute(text("SELECT pg_advisory_xact_lock(hashtext('pedidos.destinos'), hashtext(:usuario))"),
               {"usuario": str(usuario_id)})
    hoy = hoy_en_peru()
    de_hoy = db.query(models.DestinoConsultado).filter(models.DestinoConsultado.dia == hoy,
                                                       models.DestinoConsultado.usuario_id == usuario_id).all()
    cerca = [(calcular_distancia_km(d.latitud, d.longitud, latitud, longitud), d.latitud, d.longitud) for d in de_hoy]
    km, latitud_de_hoy, longitud_de_hoy = min(cerca, default=(math.inf, None, None))
    quedan = MAXIMO_DE_DESTINOS_POR_DIA - len(de_hoy)
    if km <= KM_DEL_MISMO_LUGAR:
        db.rollback()  # suelta el candado
        return latitud_de_hoy, longitud_de_hoy, quedan
    if quedan <= 0:
        db.rollback()
        raise HTTPException(status_code=429, detail=(
            f"Hoy ya consultaste {MAXIMO_DE_DESTINOS_POR_DIA} lugares de entrega para comprarle directo al agricultor. Mañana "
            "puedes consultar otros; hoy puedes seguir comprando para esos mismos lugares."))
    # Los de días anteriores ya no sirven. Sin esperar a otra réplica que los esté borrando.
    viejos = (db.query(models.DestinoConsultado.id).filter(models.DestinoConsultado.dia < hoy)
              .with_for_update(skip_locked=True))
    db.query(models.DestinoConsultado).filter(models.DestinoConsultado.id.in_(viejos)).delete(synchronize_session=False)
    db.add(models.DestinoConsultado(usuario_id=usuario_id, dia=hoy, latitud=latitud, longitud=longitud))
    db.commit()
    return latitud, longitud, quedan - 1


# ---------------------------------------------------------------- los plazos vencidos y la pausa

def _cuentan_desde(perfil, ahora: datetime) -> datetime:
    """Desde cuándo cuentan los plazos vencidos: los últimos 30 días o, si lo reactivaron después, desde entonces."""
    limite = ahora - timedelta(days=DIAS_DE_LOS_VENCIDOS)
    return max(limite, perfil.reactivada_en) if perfil.reactivada_en else limite


def vencidos_de(db: Session, perfil) -> int:
    """Cuántos pedidos se le cancelaron por no confirmar o no entregar a tiempo, de los que todavía cuentan."""
    return (db.query(func.count(models.Pedido.id))
            .filter(models.Pedido.productor_id == perfil.productor_id, models.Pedido.plazo_vencido.isnot(None),
                    models.Pedido.fecha_cancelacion > _cuentan_desde(perfil, datetime.utcnow())).scalar())


def _datos_del_aviso(perfil) -> dict:
    return {"productor_id": str(perfil.productor_id), "usuario_id": str(perfil.usuario_id),
            "productor_nombre": perfil.productor_nombre}


def pausar_si_corresponde(db: Session, productor_id) -> bool:
    """Después de anotar un plazo vencido, en su misma transacción: si con ese ya son VENCIDOS_PARA_PAUSAR, sus entregas
    quedan en pausa y sale el aviso (a él y a los admins). Con su perfil bloqueado: si se le vencen dos a la vez, la
    segunda transacción espera a la primera y ya ve su pedido. Devuelve si lo pausó."""
    perfil = (db.query(models.PerfilDeEntrega).filter(models.PerfilDeEntrega.productor_id == productor_id)
              .with_for_update().populate_existing().first())
    if perfil is None or perfil.pausada_en is not None:
        return False
    vencidos = vencidos_de(db, perfil)
    if vencidos < VENCIDOS_PARA_PAUSAR:
        return False
    perfil.pausada_en = datetime.utcnow()
    registrar_evento(db, "entregas_en_pausa", {**_datos_del_aviso(perfil), "vencidos": vencidos,
                                               "dias": DIAS_DE_LOS_VENCIDOS})
    logger.warning("Agricultor %s: se le vencieron %d pedidos en %d días; sus entregas quedan en pausa", productor_id,
                   vencidos, DIAS_DE_LOS_VENCIDOS)
    return True


def reactivar(db: Session, productor_id, admin_id):
    """Un admin le quita la pausa: vuelve a recibir pedidos y los vencidos se cuentan desde ahora. Repetirlo no hace nada
    (ni manda otro aviso)."""
    perfil = (db.query(models.PerfilDeEntrega).filter(models.PerfilDeEntrega.productor_id == productor_id)
              .with_for_update().first())
    if perfil is None:
        raise HTTPException(status_code=404, detail="Ese agricultor no tiene un perfil de entrega.")
    if perfil.pausada_en is not None:
        perfil.pausada_en = None
        perfil.reactivada_en, perfil.reactivada_por = datetime.utcnow(), admin_id
        registrar_evento(db, "entregas_reactivadas", _datos_del_aviso(perfil))
        logger.info("Agricultor %s: un admin reactivó sus entregas", productor_id)
    db.commit()
    db.refresh(perfil)
    return perfil
