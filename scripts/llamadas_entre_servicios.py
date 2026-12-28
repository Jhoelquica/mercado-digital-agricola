"""Las llamadas de un servicio a otro van a una ruta que existe.

Las pruebas de cada servicio simulan a los demás, así que no se enteran si uno cambia una ruta y otro la sigue pidiendo
como antes. Le pasó a precio-referencia en diciembre de 2026: Productos pasó el nombre del cultivo a la consulta y
Productores lo siguió pidiendo dentro de la ruta; daba 404 y al agricultor no le salía su ganancia estimada.

Aquí se leen del código las direcciones f"{PRODUCTOS_URL}/productos/..." de los 8 servicios y se comparan con las rutas del
servicio al que van. Lo usa scripts/sincronizar_comun.py --verificar, antes de cada corrida de pruebas.
"""
import ast
import re
from pathlib import Path

from rutas_internas import CARPETAS_AJENAS, METODOS, RAIZ, _rutas_de

UN_DATO = "{}"  # un pedazo de la ruta que se sabe recién al llamar: {producto_id}


def _codigo(servicio: str, raiz):
    """[(archivo relativo, árbol)] del código del servicio, sin sus pruebas ni su copia de comun/."""
    carpeta = Path(raiz) / servicio
    for archivo in sorted(carpeta.rglob("*.py")):
        partes = archivo.relative_to(carpeta).parts
        if not CARPETAS_AJENAS & set(partes) and not archivo.name.startswith("test_") and archivo.name != "conftest.py":
            yield f"{servicio}/{'/'.join(partes)}", ast.parse(archivo.read_text(encoding="utf-8"))


def _pedazos(ruta: str) -> list:
    """/productos/{producto_id}/resenas -> ["productos", "{}", "resenas"]."""
    return [UN_DATO if "{" in pedazo else pedazo for pedazo in ruta.split("?")[0].strip("/").split("/")]


def _rutas(servicio: str, raiz) -> list:
    """[(MÉTODO, pedazos)] de lo que atiende el servicio, en el orden en que FastAPI las prueba."""
    funciones = [nodo for _, arbol in _codigo(servicio, raiz) for nodo in ast.walk(arbol)
                 if isinstance(nodo, (ast.FunctionDef, ast.AsyncFunctionDef))]
    return [(metodo, _pedazos(ruta)) for f in sorted(funciones, key=lambda f: f.lineno) for metodo, ruta in _rutas_de(f)]


def _destino(nodo, servicios) -> str | None:
    """A qué servicio apunta esa variable: PRODUCTOS_URL -> productos."""
    nombre = nodo.id if isinstance(nodo, ast.Name) else ""
    servicio = nombre.removesuffix("_URL").lower()
    return servicio if nombre.endswith("_URL") and servicio in servicios else None


def buscar(servicios, raiz=RAIZ) -> tuple:
    """(llamadas, sin_leer). llamadas: [(dónde, servicio al que va, MÉTODO o None, ruta)]; None si la dirección se guarda en
    una variable y no se ve con qué método se usa. sin_leer: dónde se usa la dirección de un servicio de otra forma."""
    llamadas, sin_leer = [], []
    for servicio in servicios:
        for archivo, arbol in _codigo(servicio, raiz):
            metodo_de = {id(nodo.args[0]): nodo.func.attr.upper() for nodo in ast.walk(arbol)
                         if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute)
                         and nodo.func.attr in METODOS and nodo.args}
            leidas = set()
            for nodo in ast.walk(arbol):
                primero = nodo.values[0] if isinstance(nodo, ast.JoinedStr) and nodo.values else None
                a_quien = _destino(primero.value, servicios) if isinstance(primero, ast.FormattedValue) else None
                if a_quien is None:
                    continue
                leidas.add(id(primero.value))
                ruta = "".join(v.value if isinstance(v, ast.Constant) else UN_DATO for v in nodo.values[1:])
                llamadas.append((f"{archivo}:{nodo.lineno}", a_quien, metodo_de.get(id(nodo)), ruta))
            sin_leer += [f"{archivo}:{nodo.lineno}" for nodo in ast.walk(arbol)
                         if _destino(nodo, servicios) and isinstance(nodo.ctx, ast.Load) and id(nodo) not in leidas]
    return llamadas, sin_leer


def _la_atiende(pedida: list, ofrecida: list) -> bool:
    """Si FastAPI le daría esa petición a esa ruta: un parámetro acepta cualquier pedazo."""
    return len(pedida) == len(ofrecida) and all(o in (UN_DATO, p) for p, o in zip(pedida, ofrecida))


def sin_ruta(servicios, raiz=RAIZ) -> list:
    """En frases, las llamadas que no van a donde se quería. Vacío si todas tienen su ruta. Un nombre fijo tiene que estar
    igual en la ruta: que /productos/precio-referencia entre por /productos/{producto_id} es justo lo que hay que ver."""
    llamadas, sin_leer = buscar(servicios, raiz)
    problemas = [f"{donde} usa la dirección de otro servicio de una forma que scripts/llamadas_entre_servicios.py no sabe leer"
                 for donde in sin_leer]
    rutas = {servicio: _rutas(servicio, raiz) for servicio in servicios}
    for donde, a_quien, metodo, ruta in llamadas:
        pedida = _pedazos(ruta)
        la_atienden = [o for m, o in rutas[a_quien] if metodo in (None, m) and _la_atiende(pedida, o)]
        que = f"{donde} pide {metodo or 'algo de'} {re.sub(re.escape(UN_DATO), '{…}', ruta)} a {a_quien}"
        if pedida not in la_atienden:
            problemas.append(f"{que}, que no tiene esa ruta")
        elif la_atienden[0] != pedida:
            problemas.append(f"{que}, pero la atiende antes /{'/'.join(la_atienden[0])}")
    return problemas
