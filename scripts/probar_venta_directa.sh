#!/usr/bin/env bash
# Un pedido directo («En ChakraShop, lo entrego yo») y lo que el agricultor manda al almacén, de punta a punta entre los
# servicios de verdad, FUERA del clúster y con la venta directa encendida solo aquí: en la tienda sigue apagada
# (k8s/venta-directa.yaml).
#
# Con el código de esta carpeta levanta Productores, Productos, Pedidos, Transporte, Pagos y Certificación (contenedores
# directa-*), con bases, RabbitMQ y MinIO propios y vacíos; hace el recorrido de scripts/probar_venta_directa.py, comprueba con
# la conciliación que no quedó nada a medias y al final lo borra todo. Culqi no está: se paga por transferencia.
#
# Uso (desde la raíz del repositorio; en Windows, con Git Bash):
#   bash scripts/probar_venta_directa.sh             # cerca de un minuto
#   bash scripts/probar_venta_directa.sh --dejar     # no lo borra al terminar, para mirarlo por dentro
#   bash scripts/probar_venta_directa.sh --borrar    # solo borra lo que quedó
set -u
cd "$(dirname "$0")/.."
source scripts/entorno_pruebas.sh

SERVICIOS=(productores:8001 productos:8002 pedidos:8003 transporte:8004 pagos:8007 certificacion:8008)
# El punto de entrega del agricultor. Solo lo ve él, en su perfil: al final se busca en los logs y en las bases.
PUNTO_LATITUD=-13.160437
PUNTO_LONGITUD=-74.225619
EL_PUNTO='13\.1604|74\.2256'

CONTENEDORES=(directa-rabbitmq directa-minio directa-recorrido); CREAR=(); QUITAR=()
for par in "${SERVICIOS[@]}"; do
  s=${par%%:*}
  CONTENEDORES+=("directa-$s"); CREAR+=(-c "CREATE DATABASE directa_$s"); QUITAR+=(-c "DROP DATABASE IF EXISTS directa_$s WITH (FORCE)")
done

borrar() {
  docker rm -f -v "${CONTENEDORES[@]}" >/dev/null 2>&1
  docker volume rm directa-jwt >/dev/null 2>&1
  docker exec "$PG" psql -U admin -d postgres -q "${QUITAR[@]}" >/dev/null 2>&1
}

case "${1:-}" in
  --borrar) borrar; echo "Borrado."; exit 0 ;;
  --dejar) ;;
  "") trap borrar EXIT ;;
  *) echo "Opción desconocida: $1 (--dejar o --borrar)"; exit 2 ;;
esac

python scripts/sincronizar_comun.py --verificar >/dev/null || exit 1
postgres_de_pruebas || exit 1
borrar  # lo que haya quedado de una corrida anterior

# RabbitMQ es lo que más tarda en arrancar: el resto se prepara mientras.
docker run -d --name directa-rabbitmq --hostname directa-rabbitmq --network "$RED" \
  -e RABBITMQ_DEFAULT_USER=usuario-de-pruebas -e RABBITMQ_DEFAULT_PASS=clave-de-pruebas-rabbitmq rabbitmq:3-management >/dev/null || exit 1
docker run -d --name directa-minio --network "$RED" -e MINIO_ROOT_USER=usuario-de-pruebas -e MINIO_ROOT_PASSWORD=clave-de-pruebas-minio \
  quay.io/minio/minio:latest server /data >/dev/null || exit 1
trabajos=()
for par in "${SERVICIOS[@]}"; do s=${par%%:*}; docker build -q -t "chakrashop-pruebas/$s" "$s" >/dev/null & trabajos+=($!); done
for pid in "${trabajos[@]}"; do wait "$pid" || { echo "No se pudo construir una imagen."; exit 1; }; done
docker run --rm --user root -v directa-jwt:/tmp/jwt "${ENVS[@]}" --entrypoint python chakrashop-pruebas/productos \
  -c 'import os; exec(os.environ["GENERAR_CLAVES_JWT"])' || exit 1
docker exec "$PG" psql -U admin -d postgres -q "${CREAR[@]}" || exit 1
# Mientras RabbitMQ arranca no se le hace docker exec: el comando crearía la cookie como root y el servidor no la podría leer.
for _ in $(seq 1 60); do docker logs directa-rabbitmq 2>&1 | grep -q "Server startup complete" && break; sleep 1; done
docker cp -q deploy/rabbitmq/definiciones.json directa-rabbitmq:/tmp/definiciones.json || exit 1
docker exec directa-rabbitmq rabbitmqctl -q import_definitions /tmp/definiciones.json || exit 1

ENVS+=(-e RABBITMQ_HOST=directa-rabbitmq -e MINIO_ENDPOINT=directa-minio:9000 -e VENTA_DIRECTA_ACTIVA=true
  -e PUNTO_LATITUD="$PUNTO_LATITUD" -e PUNTO_LONGITUD="$PUNTO_LONGITUD" -e CULQI_API_BASE=http://127.0.0.1:9 -e RENIEC_MODO=simulado
  -e TRANSFERENCIA_BANCO=Banco -e TRANSFERENCIA_TITULAR=Prueba -e TRANSFERENCIA_CUENTA=1 -e TRANSFERENCIA_CCI=2)
for par in "${SERVICIOS[@]}"; do s=${par%%:*}; ENVS+=(-e "${s^^}_URL=http://directa-$s:${par##*:}"); done
trabajos=()
for par in "${SERVICIOS[@]}"; do
  s=${par%%:*}
  docker run -d --name "directa-$s" --network "$RED" "${ENVS[@]}" -e DB_NAME="directa_$s" -v directa-jwt:/tmp/jwt:ro \
    "chakrashop-pruebas/$s" >/dev/null & trabajos+=($!)
done
for pid in "${trabajos[@]}"; do wait "$pid" || exit 1; done

docker create --name directa-recorrido --network "$RED" "${ENVS[@]}" -e DB_NAME=directa_transporte -e DEJAR="${1:-}" \
  -e PYTHONWARNINGS=ignore::DeprecationWarning -v directa-jwt:/tmp/jwt:ro --entrypoint python chakrashop-pruebas/transporte \
  probar_venta_directa.py >/dev/null || exit 1
for archivo in probar_venta_directa.py conciliacion.py; do docker cp -q "scripts/$archivo" directa-recorrido:/app/ || exit 1; done
docker start -a directa-recorrido
resultado=$?

buscar_el_punto() {  # en el log y la base de un servicio
  local s=$1 esperado tablas
  esperado=$([ "$s" = pedidos ] && echo public.perfiles_entrega)
  tablas=$(docker exec "$PG" pg_dump -U admin -a "directa_$s" | awk '/^COPY /{tabla=$2} {print tabla "\t" $0}' | grep -E "$EL_PUNTO" | cut -f1 | sort -u)
  if docker logs "directa-$s" 2>&1 | grep -qE "$EL_PUNTO" || [ "$tablas" != "$esperado" ]; then
    echo "MAL el punto de entrega del agricultor sale en el log de $s o en una tabla que no es su perfil: ${tablas:-(ninguna)}"; return 1
  fi
}
trabajos=()
for par in "${SERVICIOS[@]}"; do buscar_el_punto "${par%%:*}" & trabajos+=($!); done
for pid in "${trabajos[@]}"; do wait "$pid" || resultado=1; done
[ "$resultado" -eq 0 ] && echo "Todo bien: cada pedido y cada envío hace su recorrido, y el punto del agricultor solo está en su perfil."
exit "$resultado"
