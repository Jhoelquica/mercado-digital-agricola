#!/usr/bin/env bash
# Corre las pruebas automáticas (pytest) de los microservicios, cada suite DENTRO de la imagen Docker de su servicio y
# contra un PostgreSQL desechable (contenedor chakrashop-pg-pruebas). Nunca toca las bases del clúster ni las del Compose:
# algunas pruebas crean y borran datos.
#
# Uso (desde la raíz del repositorio; en Windows, con Git Bash):
#   bash scripts/correr_pruebas.sh                       # los 8 servicios y las reglas del frontend (Vitest)
#   bash scripts/correr_pruebas.sh pedidos pagos         # solo esos
#   bash scripts/correr_pruebas.sh --cobertura           # además mide la cobertura (pytest-cov, solo en el contenedor)
#   bash scripts/correr_pruebas.sh --limpiar             # borra el Postgres y la red de pruebas
#
# Requiere Docker. Los secretos son valores de PRUEBA, no los del despliegue.
set -u
cd "$(dirname "$0")/.."
source scripts/entorno_pruebas.sh  # la red, el Postgres desechable y las variables de prueba

COBERTURA=0
SERVICIOS=()
for arg in "$@"; do
  case "$arg" in
    --cobertura) COBERTURA=1 ;;
    --limpiar) docker rm -f "$PG" >/dev/null 2>&1; docker network rm "$RED" >/dev/null 2>&1; echo "Postgres y red de pruebas borrados."; exit 0 ;;
    *) SERVICIOS+=("$arg") ;;
  esac
done
[ ${#SERVICIOS[@]} -eq 0 ] && SERVICIOS=("${SERVICIOS_TODOS[@]}")

# Cada servicio lleva una copia de comun/ (el código común): si alguna no coincide con comun/, no se prueba nada.
python scripts/sincronizar_comun.py --verificar || exit 1

postgres_de_pruebas || exit 1

FALLARON=()
for s in "${SERVICIOS[@]}"; do
  echo "=== $s"
  if ! docker build -q -t "chakrashop-pruebas/$s" "$s" >/dev/null; then
    echo "No se pudo construir la imagen de $s"; FALLARON+=("$s"); continue
  fi
  if [ "$COBERTURA" -eq 1 ]; then
    comando="pip install -q pytest-cov >/dev/null 2>&1; printf '[run]\nomit =\n    test_*.py\n    */site-packages/*\n    venv/*\n' > /tmp/covrc;
             python -c \"\$GENERAR_CLAVES_JWT\" && python -m pytest -q -p no:cacheprovider -p no:warnings --cov=. --cov-config=/tmp/covrc --cov-report=term"
    docker run --rm --user root --network "$RED" "${ENVS[@]}" -e DB_NAME="$s" "chakrashop-pruebas/$s" sh -c "$comando" || FALLARON+=("$s")
  else
    docker run --rm --network "$RED" "${ENVS[@]}" -e DB_NAME="$s" "chakrashop-pruebas/$s" \
      sh -c 'python -c "$GENERAR_CLAVES_JWT" && exec python -m pytest -q -p no:cacheprovider -p no:warnings' || FALLARON+=("$s")
  fi
done

# Reglas puras del frontend (src/lib/reglas.ts y el diccionario de quechua), con Vitest. Solo en la corrida completa.
DIR_FRONTEND=frontend
if [ ${#SERVICIOS[@]} -eq ${#SERVICIOS_TODOS[@]} ]; then
  echo "=== frontend (vitest)"
  if command -v npm >/dev/null 2>&1; then
    [ -d "$DIR_FRONTEND/node_modules" ] || npm --prefix "$DIR_FRONTEND" ci --no-audit --no-fund >/dev/null
    npm --prefix "$DIR_FRONTEND" test --silent 2>&1 | grep -E "Test Files|Tests " || true
    npm --prefix "$DIR_FRONTEND" test --silent >/dev/null 2>&1 || FALLARON+=("frontend")
  else
    echo "npm no está instalado: se saltan las pruebas del frontend"
  fi
fi

echo
if [ ${#FALLARON[@]} -eq 0 ]; then
  echo "Todas las suites pasaron (${SERVICIOS[*]})."
else
  echo "Con fallas: ${FALLARON[*]}"; exit 1
fi
