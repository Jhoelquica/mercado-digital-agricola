# GENERADO desde comun/ — no editar aquí; edita comun/ y corre scripts/sincronizar_comun.py
"""Las cantidades como se dicen: "360 unidades", "1 saco", "12.5 kg". Para los mensajes y para lo que se sella en la
cadena, que después ya no se puede corregir."""

PLURAL_DE_UNIDAD = {"unidad": "unidades", "saco": "sacos", "arroba": "arrobas", "litro": "litros"}


def numero_legible(valor) -> str:
    """12.0 -> "12", 12.5 -> "12.5"; hasta dos decimales, que es lo que se guarda."""
    return f"{float(valor):.2f}".rstrip("0").rstrip(".")


def nombre_de_unidad(unidad, cantidad) -> str:
    """"unidades" para 360 y "unidad" para 1. Los kilos no cambian; sin unidad, son kilos."""
    unidad = unidad or "kg"
    return unidad if float(cantidad) == 1 else PLURAL_DE_UNIDAD.get(unidad, unidad)


def con_unidad(cantidad, unidad) -> str:
    """"50 kg", "3 sacos", "1 saco"."""
    return f"{numero_legible(cantidad)} {nombre_de_unidad(unidad, cantidad)}"
