"""Las rutas internas de los servicios (las que piden un secreto de servicio) y la regla «bloqueados» del gateway.

La regla de k8s/traefik-routes.yaml se escribe a mano, así que una ruta interna nueva puede quedar fuera: le pasó a
eventos-productos en diciembre de 2026 (la protegía su secreto, pero se alcanzaba desde Internet). Aquí las rutas salen
del código de los 8 servicios, y las usan:
  - scripts/sincronizar_comun.py --verificar, antes de cada corrida de pruebas: las compara con la regla, sin clúster;
  - scripts/verificar_despliegue.py: las pide desde fuera, sin secreto, y exige que las rechace el gateway.
"""
import ast
import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parents[1]
REGLAS_DEL_GATEWAY = Path("k8s") / "traefik-routes.yaml"
METODOS = {"get", "post", "put", "patch", "delete", "head", "options"}
CARPETAS_AJENAS = {"comun", "venv", "__pycache__"}
UN_ID = "00000000-0000-4000-8000-000000000000"
# Un término de la regla: PathRegexp(`…`), solo o con su método: (Method(`POST`) && PathRegexp(`…`)).
TERMINO = re.compile(r"\(\s*Method\(`(?P<metodo>[A-Z]+)`\)\s*&&\s*PathRegexp\(`(?P<con_metodo>[^`]+)`\)\s*\)"
                     r"|PathRegexp\(`(?P<sola>[^`]+)`\)")


def _pide_el_secreto(funcion) -> bool:
    """Recibe la cabecera X-Servicio-Secreto (con el nombre que sea) o comprueba un secreto de servicio."""
    for nodo in ast.walk(funcion.args):
        if isinstance(nodo, ast.arg) and nodo.arg == "x_servicio_secreto":
            return True
        if isinstance(nodo, ast.Constant) and str(nodo.value).lower() == "x-servicio-secreto":
            return True
    return any(isinstance(nodo, ast.Call) and "secreto_de_servicio_valido" in (getattr(nodo.func, "id", ""), getattr(nodo.func, "attr", ""))
               for nodo in ast.walk(funcion))


def _rutas_de(funcion) -> list:
    """[(MÉTODO, ruta)] de sus decoradores @app.<método>("ruta"). Con un router no se sabría el prefijo: no cuenta."""
    return [(d.func.attr.upper(), d.args[0].value) for d in funcion.decorator_list
            if isinstance(d, ast.Call) and isinstance(d.func, ast.Attribute) and d.func.attr in METODOS
            and getattr(d.func.value, "id", "") == "app" and d.args and isinstance(d.args[0], ast.Constant)]


def buscar(servicios, raiz=RAIZ) -> tuple:
    """(rutas, sin_ruta). rutas: [(MÉTODO, ruta de /api)] de los endpoints que piden un secreto de servicio. sin_ruta: las
    funciones que lo piden sin que se vea en qué ruta están (una dependencia, un router): hay que enseñárselas a este
    módulo, porque si no, quedarían sin comprobar en silencio."""
    rutas, sin_ruta = [], []
    for servicio in servicios:
        carpeta = Path(raiz) / servicio
        for archivo in sorted(carpeta.rglob("*.py")):
            partes = archivo.relative_to(carpeta).parts
            if CARPETAS_AJENAS & set(partes) or archivo.name.startswith("test_") or archivo.name == "conftest.py":
                continue
            for funcion in ast.walk(ast.parse(archivo.read_text(encoding="utf-8"))):
                if not isinstance(funcion, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _pide_el_secreto(funcion):
                    continue
                suyas = _rutas_de(funcion)
                rutas += [(metodo, f"/api/{servicio}{re.sub(r'{[^}]+}', UN_ID, ruta)}") for metodo, ruta in suyas]
                if not suyas:
                    sin_ruta.append(f"{servicio}/{'/'.join(partes)}:{funcion.lineno} {funcion.name}")
    return rutas, sin_ruta


def con_la_barra_codificada(ruta: str) -> str:
    """La misma ruta escrita con %2F: el servicio la entiende igual, y la regla tiene que bloquearla también (es la segunda
    capa: antes, el gateway ya rechaza cualquier %2F con allowEncodedSlash=false)."""
    return "%2F".join(ruta.rsplit("/", 1))


def regla_bloqueados(raiz=RAIZ) -> list:
    """[(método o None, expresión)] de la regla «bloqueados». ValueError si dice algo que aquí no se sabe leer."""
    texto = (Path(raiz) / REGLAS_DEL_GATEWAY).read_text(encoding="utf-8")
    documento = next((d for d in re.split(r"(?m)^---\s*$", texto) if re.search(r"(?m)^  name: bloqueados\s*$", d)), "")
    regla = re.search(r"match: >-\n(.*?)\n\s*middlewares:", documento, re.S)
    if not regla:
        raise ValueError("no encuentro la regla «bloqueados»")
    resto = TERMINO.sub("", regla.group(1)).replace("||", "").strip()
    if resto:
        raise ValueError(f"la regla «bloqueados» tiene algo que esta comprobación no sabe leer: {resto[:80]}")
    return [(t["metodo"], re.compile(t["con_metodo"] or t["sola"])) for t in TERMINO.finditer(regla.group(1))]


def sin_bloquear(servicios, raiz=RAIZ) -> list:
    """En frases, lo que la regla «bloqueados» deja pasar. Vacío si cubre todas las rutas internas."""
    rutas, sin_ruta = buscar(servicios, raiz)
    try:
        regla = regla_bloqueados(raiz)
    except ValueError as error:
        return [f"{REGLAS_DEL_GATEWAY.as_posix()}: {error}"]
    problemas = [f"{donde} pide el secreto de servicio y no se ve en qué ruta está (scripts/rutas_internas.py)" for donde in sin_ruta]
    for metodo, ruta in rutas:
        for forma in (ruta, con_la_barra_codificada(ruta)):
            if not any(m in (None, metodo) and expresion.search(forma) for m, expresion in regla):
                problemas.append(f"{metodo} {forma} es interna y la regla «bloqueados» de {REGLAS_DEL_GATEWAY.as_posix()} la deja pasar")
    return problemas
