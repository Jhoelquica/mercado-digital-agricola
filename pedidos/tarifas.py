"""Lo que cuesta llevar un pedido dentro de Ayacucho: la distancia, los tramos y el recargo por peso.

La usan el envío desde el almacén (main.py) y el que hace el propio agricultor (entregas.py): los mismos tramos y el mismo
recargo; cambia desde dónde se mide y quién pone el precio de cada tramo."""
import math

# Rango aproximado del departamento de Ayacucho — el pedido solo se acepta si el destino de
# entrega cae dentro de esta caja (no es el polígono real del departamento, es un rectángulo que
# lo contiene; suficiente para la validación que se pidió, sin traer una librería de geometría).
AYACUCHO_LAT_MIN = -15.20
AYACUCHO_LAT_MAX = -12.85
AYACUCHO_LNG_MIN = -75.10
AYACUCHO_LNG_MAX = -73.00


def dentro_de_ayacucho(latitud: float, longitud: float) -> bool:
    return AYACUCHO_LAT_MIN <= latitud <= AYACUCHO_LAT_MAX and AYACUCHO_LNG_MIN <= longitud <= AYACUCHO_LNG_MAX


# Copiada tal cual de transporte/main.py (calcular_distancia_km) — cada microservicio de este
# proyecto es autosuficiente, no hay una librería compartida entre servicios (confirmado: la
# misma fórmula también vive, con otra variante numérica equivalente, en
# certificacion/logica_cadena.py para el geofencing de cosechas).
def calcular_distancia_km(lat1, lon1, lat2, lon2):
    lat1, lon1, lat2, lon2 = map(float, [lat1, lon1, lat2, lon2])
    R = 6371  # radio de la Tierra en km
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat/2)**2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(dlon/2)**2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1-a))
    return round(R * c, 2)


# Tramos de envío por distancia entre el almacén (ConfiguracionSistema) y el destino del pedido.
# Cada tupla es (límite_km, costo) — el primer límite que la distancia no supera define el costo;
# si supera todos, se cobra COSTO_ENVIO_MAS_DE_25KM.
COSTO_ENVIO_TRAMOS = [
    (10, 5.00),
    (25, 8.00),
]
COSTO_ENVIO_MAS_DE_25KM = 12.00


def calcular_costo_envio(distancia_km: float) -> float:
    for limite_km, costo in COSTO_ENVIO_TRAMOS:
        if distancia_km <= limite_km:
            return costo
    return COSTO_ENVIO_MAS_DE_25KM


# Compras por mayor (observación de la presentación del 2026-10-01): un pedido que pasa el umbral de peso (el mismo que
# pide vehículo grande, configurable por el admin) es "por mayor", y su envío suma este recargo por cada kg de más sobre
# la tarifa por distancia: el repartidor pone una camioneta y carga más (recibe el 90% del envío, como siempre). Ej.:
# 200 kg con umbral de 25 kg = 175 kg de más = S/ 17,50 sobre la tarifa por distancia.
RECARGO_ENVIO_POR_KG_EXTRA = 0.10


def calcular_recargo_por_peso(peso_total_kg, umbral_kg: float) -> float:
    """0 si el pedido no pasa el umbral o si su peso no se conoce (mismo criterio que requiere_vehiculo_grande)."""
    if peso_total_kg is None or peso_total_kg <= umbral_kg:
        return 0.0
    return round((peso_total_kg - umbral_kg) * RECARGO_ENVIO_POR_KG_EXTRA, 2)
