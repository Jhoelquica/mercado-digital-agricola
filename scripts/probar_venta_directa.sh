#!/usr/bin/env bash
# Un pedido directo («En ChakraShop, lo entrego yo») de punta a punta entre los servicios de verdad, FUERA del clúster y con
# la venta directa encendida solo aquí: en la tienda sigue apagada (k8s/venta-directa.yaml).
#
# Con el código de esta carpeta levanta Productores, Productos, Pedidos, Pagos y Certificación (contenedores directa-*), con
# bases, RabbitMQ y MinIO propios y vacíos; hace el recorrido de scripts/probar_venta_directa.py y al final lo borra todo.
# Culqi no está: se paga por transferencia. Transporte tampoco, todavía: el recorrido hace su parte.
#
# Uso (desde la raíz del repositorio; en Windows, con Git Bash):
#   bash scripts/probar_venta_directa.sh             # cerca de un minuto
#   bash scripts/probar_venta_directa.sh --dejar     # no lo borra al terminar, para mirarlo por dentro
#   bash scripts/probar_venta_directa.sh --borrar    # solo borra lo que quedó
set -u
cd "$(dirname "$0")/.."
source scripts/entorno_pruebas.sh

SERVICIOS=(productores:8001 productos:8002 pedidos:8003 pagos:8007 certificacion:8008)
# El punto de entrega del agricultor. Solo lo ve él, en su perfil: al final se busca en los logs y en las bases.
PUNTO_LATITUD=-13.160437
PUNTO_LONGITUD=-74.225619
EL_PUNTO='13\.1604|74\.2256'

borrar() {
  for par in "${SERVICIOS[@]}" rabbitmq: minio:; do docker rm -f -v "directa-${par%%:*}" >/dev/null 2>&1; done
  docker volume rm directa-jwt >/dev/null 2>&1
  for par in "${SERVICIOS[@]}"; do
    docker exec "$PG" psql -U admin -d postgres -qc "DROP DATABASE IF EXISTS directa_${par%%:*} WITH (FORCE)" >/dev/null 2>&1
  done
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

construcciones=()
for par in "${SERVICIOS[@]}"; do s=${par%%:*}; docker build -q -t "chakrashop-pruebas/$s" "$s" >/dev/null & construcciones+=($!); done
for pid in "${construcciones[@]}"; do wait "$pid" || { echo "No se pudo construir una imagen."; exit 1; }; done

docker run --rm --user root -v directa-jwt:/tmp/jwt "${ENVS[@]}" --entrypoint python chakrashop-pruebas/productos \
  -c 'import os; exec(os.environ["GENERAR_CLAVES_JWT"])' || exit 1
docker run -d --name directa-rabbitmq --hostname directa-rabbitmq --network "$RED" \
  -e RABBITMQ_DEFAULT_USER=usuario-de-pruebas -e RABBITMQ_DEFAULT_PASS=clave-de-pruebas-rabbitmq rabbitmq:3-management >/dev/null || exit 1
docker run -d --name directa-minio --network "$RED" -e MINIO_ROOT_USER=usuario-de-pruebas -e MINIO_ROOT_PASSWORD=clave-de-pruebas-minio \
  quay.io/minio/minio:latest server /data >/dev/null || exit 1
# Mientras RabbitMQ arranca no se le hace docker exec: el comando crearía la cookie como root y el servidor no la podría leer.
for _ in $(seq 1 60); do docker logs directa-rabbitmq 2>&1 | grep -q "Server startup complete" && break; sleep 1; done
docker cp -q deploy/rabbitmq/definiciones.json directa-rabbitmq:/tmp/definiciones.json || exit 1
docker exec directa-rabbitmq rabbitmqctl -q import_definitions /tmp/definiciones.json || exit 1

ENVS+=(-e RABBITMQ_HOST=directa-rabbitmq -e MINIO_ENDPOINT=directa-minio:9000 -e VENTA_DIRECTA_ACTIVA=true
  -e PUNTO_LATITUD="$PUNTO_LATITUD" -e PUNTO_LONGITUD="$PUNTO_LONGITUD" -e CULQI_API_BASE=http://127.0.0.1:9 -e RENIEC_MODO=simulado
  -e TRANSFERENCIA_BANCO=Banco -e TRANSFERENCIA_TITULAR=Prueba -e TRANSFERENCIA_CUENTA=1 -e TRANSFERENCIA_CCI=2)
for par in "${SERVICIOS[@]}"; do s=${par%%:*}; ENVS+=(-e "${s^^}_URL=http://directa-$s:${par##*:}"); done
for par in "${SERVICIOS[@]}"; do
  s=${par%%:*}
  docker exec "$PG" psql -U admin -d postgres -qc "CREATE DATABASE directa_$s" || exit 1
  docker run -d --name "directa-$s" --network "$RED" "${ENVS[@]}" -e DB_NAME="directa_$s" -v directa-jwt:/tmp/jwt:ro "chakrashop-pruebas/$s" >/dev/null || exit 1
done

docker run --rm -i --network "$RED" "${ENVS[@]}" -v directa-jwt:/tmp/jwt:ro --entrypoint python chakrashop-pruebas/productos \
  - < scripts/probar_venta_directa.py
resultado=$?

for par in "${SERVICIOS[@]}"; do
  s=${par%%:*}
  esperado=$([ "$s" = pedidos ] && echo public.perfiles_entrega)
  tablas=$(docker exec "$PG" pg_dump -U admin -a "directa_$s" | awk '/^COPY /{tabla=$2} {print tabla "\t" $0}' | grep -E "$EL_PUNTO" | cut -f1 | sort -u)
  if docker logs "directa-$s" 2>&1 | grep -qE "$EL_PUNTO" || [ "$tablas" != "$esperado" ]; then
    echo "MAL el punto de entrega del agricultor sale en el log de $s o en una tabla que no es su perfil: ${tablas:-(ninguna)}"; resultado=1
  fi
done
[ "$resultado" -eq 0 ] && echo "Todo bien: el pedido directo hace su recorrido, y el punto del agricultor solo está en su perfil."
exit "$resultado"
