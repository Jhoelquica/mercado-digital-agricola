# GENERADO desde comun/ — no editar aquí; edita comun/ y corre scripts/sincronizar_comun.py
"""Pruebas de comun/venta_directa.py: el interruptor de la venta directa, que Productos y Pedidos leen igual."""
import pytest

from comun.venta_directa import venta_directa_activa


@pytest.mark.parametrize("valor", ["true", "1", "si", "sí", "yes", " TRUE ", "Sí"])
def test_encendida(monkeypatch, valor):
    monkeypatch.setenv("VENTA_DIRECTA_ACTIVA", valor)
    assert venta_directa_activa() is True


@pytest.mark.parametrize("valor", [None, "", "false", "0", "no", "apagada", "encender", "verdadero"])
def test_apagada_si_no_dice_claramente_que_si(monkeypatch, valor):
    if valor is None:
        monkeypatch.delenv("VENTA_DIRECTA_ACTIVA", raising=False)
    else:
        monkeypatch.setenv("VENTA_DIRECTA_ACTIVA", valor)
    assert venta_directa_activa() is False
