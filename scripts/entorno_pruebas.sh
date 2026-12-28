# Lo que comparten correr_pruebas.sh y probar_venta_directa.sh, que lo cargan con source: la red y el Postgres desechables, y
# las variables con que arranca un servicio de prueba. Los secretos son valores de PRUEBA, no los del despliegue.

SERVICIOS_TODOS=(usuarios productores productos pedidos transporte notificaciones pagos certificacion)
RED=chakrashop-pruebas
PG=chakrashop-pg-pruebas

# El JWT va firmado con RS256 (comun/auth.py, usuarios/seguridad.py): cada contenedor de pruebas genera su propio par de
# claves de PRUEBA antes de pytest. JWT_CLAVE_PRIVADA la usa Usuarios para firmar, y las pruebas de todos para armar
# tokens (token_de_prueba en comun/conftest.py); JWT_CLAVES_PUBLICAS tiene solo su clave pública.
GENERAR_CLAVES_JWT='import pathlib as p; from cryptography.hazmat.primitives import serialization as s; from cryptography.hazmat.primitives.asymmetric import rsa; c = rsa.generate_private_key(public_exponent=65537, key_size=2048); d = p.Path("/tmp/jwt/publicas"); d.mkdir(parents=True, exist_ok=True); p.Path("/tmp/jwt/privada.pem").write_bytes(c.private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption())); (d / "prueba.pem").write_bytes(c.public_key().public_bytes(s.Encoding.PEM, s.PublicFormat.SubjectPublicKeyInfo))'
# Sin esto, Git Bash convierte las rutas /tmp/... de los -e en rutas de Windows antes de pasárselas a docker.
export MSYS_NO_PATHCONV=1

ENVS=(-e DB_USER=admin -e DB_PASSWORD=pruebas -e DB_HOST="$PG" -e DB_PORT=5432
  -e JWT_CLAVES_PUBLICAS=/tmp/jwt/publicas -e JWT_CLAVE_PRIVADA=/tmp/jwt/privada.pem -e GENERAR_CLAVES_JWT="$GENERAR_CLAVES_JWT"
  -e PRODUCTORES_A_PRODUCTOS_SECRETO=secreto-prueba-1 -e PEDIDOS_A_PRODUCTOS_SECRETO=secreto-prueba-2
  -e PAGOS_A_PRODUCTOS_SECRETO=secreto-prueba-3 -e QA_LIMPIEZA_SECRETO=secreto-prueba-4
  -e PRODUCTORES_A_CERTIFICACION_SECRETO=secreto-prueba-5 -e TRANSPORTE_A_CERTIFICACION_SECRETO=secreto-prueba-6
  -e TRANSPORTE_A_PAGOS_SECRETO=secreto-prueba-7 -e TRANSPORTE_A_PEDIDOS_SECRETO=secreto-prueba-8
  -e PRODUCTOS_A_CERTIFICACION_SECRETO=secreto-prueba-9 -e PAGOS_A_PEDIDOS_SECRETO=secreto-prueba-12
  -e RABBITMQ_USER=usuario-de-pruebas -e RABBITMQ_PASSWORD=clave-de-pruebas-rabbitmq
  -e MINIO_ACCESS_KEY=usuario-de-pruebas -e MINIO_SECRET_KEY=clave-de-pruebas-minio -e CULQI_SECRET_KEY=sk_test_de_pruebas)
# El código no tiene valores por defecto de credenciales: si falta una de estas, el servicio ni siquiera se importa.
# DB_NAME va aparte, en cada docker run.

# Postgres desechable con una base por servicio, que se llama como él (se reutiliza entre corridas).
postgres_de_pruebas() {
  docker network create "$RED" >/dev/null 2>&1
  if ! docker ps --format '{{.Names}}' | grep -q "^${PG}$"; then
    docker rm -f "$PG" >/dev/null 2>&1
    docker run -d --name "$PG" --network "$RED" -e POSTGRES_USER=admin -e POSTGRES_PASSWORD=pruebas postgres:16 >/dev/null || return 1
    for _ in $(seq 1 30); do docker exec "$PG" pg_isready -U admin >/dev/null 2>&1 && break; sleep 1; done
    sleep 2
    for db in "${SERVICIOS_TODOS[@]}"; do docker exec "$PG" psql -U admin -d postgres -qc "CREATE DATABASE $db" >/dev/null 2>&1; done
  fi
  return 0
}
