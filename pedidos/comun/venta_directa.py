# GENERADO desde comun/ — no editar aquí; edita comun/ y corre scripts/sincronizar_comun.py
"""El interruptor de la venta directa del agricultor («En ChakraShop, lo entrego yo»), apagado por defecto.

Lo leen Productos (qué ofertas directas se ven y de cuáles se descuenta) y Pedidos (si acepta un pedido directo). Es la
variable de entorno VENTA_DIRECTA_ACTIVA, que los dos toman de una sola ConfigMap (k8s/venta-directa.yaml), y la
interpreta este único código: si cada uno la leyera a su manera, un mismo valor podría ser «encendido» para uno y
«apagado» para el otro. Cómo encenderla: README, «Encender la venta directa».
"""
import os

ENCENDIDA = ("1", "true", "si", "sí", "yes")


def venta_directa_activa() -> bool:
    """Se lee en cada llamada (no al importar): así las pruebas la cambian con monkeypatch.setenv."""
    return (os.getenv("VENTA_DIRECTA_ACTIVA") or "").strip().lower() in ENCENDIDA
