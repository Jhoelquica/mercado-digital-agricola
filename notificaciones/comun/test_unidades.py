# GENERADO desde comun/ — no editar aquí; edita comun/ y corre scripts/sincronizar_comun.py
"""Pruebas de comun/unidades.py: las cantidades como se dicen."""
from decimal import Decimal

import pytest

from comun.unidades import con_unidad, nombre_de_unidad, numero_legible


@pytest.mark.parametrize("cantidad, unidad, esperado", [
    (360, "unidad", "360 unidades"),
    (1, "unidad", "1 unidad"),
    (Decimal("1.00"), "saco", "1 saco"),
    (3, "saco", "3 sacos"),
    (2, "arroba", "2 arrobas"),
    (12.5, "litro", "12.5 litros"),
    (0, "unidad", "0 unidades"),
    (1, "kg", "1 kg"),
    (1000, "kg", "1000 kg"),
    (50, None, "50 kg"),          # sin unidad, kilos
    (4, "atado", "4 atado"),      # una unidad que no se conoce se deja como viene
])
def test_la_cantidad_va_con_su_unidad(cantidad, unidad, esperado):
    assert con_unidad(cantidad, unidad) == esperado


def test_los_numeros_no_pierden_cifras():
    assert numero_legible(Decimal("1234567.25")) == "1234567.25"  # con ":g" salía 1.23457e+06
    assert numero_legible("0.10") == "0.1"
    assert numero_legible(100) == "100"


def test_el_nombre_solo():
    assert nombre_de_unidad("unidad", 2) == "unidades"
    assert nombre_de_unidad("unidad", 1.0) == "unidad"
