# ChakraShop: frontend

La aplicación web en React + Vite + TypeScript: la parte pública (landing, búsqueda, detalle, la página del QR en
/verificar), el acceso (correo o Google), la compra (carrito, checkout, Culqi con tarjeta o Yape, transferencia, Mis
Pedidos), Mi perfil, Notificaciones con los avisos al celular, y los paneles del productor, el repartidor y el admin.
Reemplazó al frontend anterior en HTML/JS (fases 0 a 8a de la rama `feat/frontend-react`; el anterior queda en el
historial de git).

En el clúster la sirve nginx (`Dockerfile`, `nginx.conf`, `security-headers.conf` con la CSP); el gateway Traefik le
manda todo lo que no es `/api/...` ni `/media/...`.

## Probar en local

Con el clúster arriba (ver el README de la raíz), desde esta carpeta:

```bash
npm install
npm run dev
```

Abre <http://localhost:5173>. El proxy de Vite lleva `/api` y `/media` a Traefik en `localhost:8000`. Las variables están
en `.env.example`: para pagar con Culqi en local, copia el archivo a `.env.local` y pon la llave pública de pruebas
(`pk_test_...`). El script de Culqi se descarga recién al abrir el checkout. El botón de Google necesita además
`VITE_GOOGLE_CLIENT_ID` y que el origen (por ejemplo `http://localhost:5173`) esté autorizado en ese Client ID.

Los avisos al celular (push) necesitan el service worker, que el servidor de desarrollo no sirve: para probarlos,
`npm run build` y `npm run preview` (puerto 4173, con el mismo proxy a la API).

## Comprobar antes de subir

```bash
npm run build
npm test
```

`npm run build` revisa los tipos con las tres configuraciones (aplicación, service worker y Vite) y genera `dist/`.
`npm test` corre con Vitest las pruebas de las reglas puras y del diccionario de quechua (`src/**/*.test.ts`); también las
corre `scripts/correr_pruebas.sh` en la raíz.

Con el servidor de desarrollo en marcha, `BASE=http://localhost:5173 npm run e2e:mapa` comprueba tres veces seguidas que
el mapa del detalle carga sus teselas.

Las demás pruebas de `e2e/` usan las cuentas de `.env.qa` (no se sube) y comparan textos normalizados (`e2e/comun.mjs`).
Corren contra Vite (`BASE=http://localhost:5173`, por defecto) o contra el clúster (`BASE=http://localhost:8000`).
Solo leen: `e2e:admin` (las 11 pantallas del admin a 375 y 1280 px), `e2e:notificaciones` y `e2e:viajes` (API
simulada). **Escriben datos reales en el clúster local:** `e2e:siembra`, `e2e:ya-coseche`, `e2e:borrador`, `e2e:entrega`
(Yape, o `MEDIO=tarjeta`), `e2e:transferencia-viaje`, `e2e:camion-saldo` y `e2e:reclamo-pagos`; cada una dice al
empezar qué crea. La tarjeta de prueba de Culqi se lee de `QA_CULQI_TARJETA` en `.env.qa`.

`e2e:compras` compra del almacén con Yape, con tarjeta y con transferencia (Culqi en modo de prueba): la de Yape se
entrega, y las otras dos las cancela el admin, una con devolución de Culqi y la otra a mano. Revisa las ganancias, el
descuento de los recojos, el stock y los avisos. Al terminar, también si falla, borra lo que creó (necesita `kubectl`).

`e2e:almacen` recorre lo que el agricultor manda al almacén, con una cosecha propia: un transporte contratado, un
repartidor y él mismo, mandando menos antes de que la recojan (se acuerda otra vez el flete, cambia el costo, se avisa a
quien corresponde) y sacando de ahí lo que vende por su cuenta. Después, un pedido que ningún vehículo carga: lo lleva él,
con el código del comprador y una foto, y cobra la venta y el envío. También borra lo que creó. No la corras a la vez que
`e2e:compras`: las dos miran los mismos repartidores y los mismos descuentos del agricultor.

`e2e:contorno` dibuja el contorno de la chacra CH-01 del agricultor QA en el editor satelital, lo guarda, lo comprueba en
la tarjeta y en Mi perfil y al final lo quita (no deja datos). Con el contorno guardado abre, como visitante sin sesión,
el detalle de un producto de esa chacra: debe decir su nombre, sus hectáreas y "Contorno registrado", con el mapa en la
zona aproximada y sin que ninguna respuesta de la red traiga el polígono ni coordenadas. `ANCHO=390` lo corre con el
ancho de un celular. Necesita internet (teselas de Esri) y deja capturas en `e2e/capturas/`, que no se versionan.

`e2e:siembra` (asistente real del agricultor, con voz y GPS simulados) corre el flujo dos veces: con CH-01 sin
contorno, donde la cadena sella la frase de los km de siempre, y con un contorno temporal en CH-01, donde sella la frase
de la geocerca por polígono y no la de los km. Al terminar, también si falla, quita el contorno temporal y borra los
borradores que creó; deja una siembra cosechada por cada caso. `CONSERVAR_BORRADORES=1` deja los borradores, que es lo
que necesita `e2e:borrador` para tener uno que publicar (toma uno de la última hora; otro, solo con `BORRADOR=<id>`). `ANCHO=390` lo corre con el ancho de un celular.

`e2e:ya-coseche` registra con «Ya coseché» una cosecha sin su siembra (foto obligatoria; fecha de hasta un año atrás y
nunca futura) y, en su borrador, la reparte entre las tres opciones de «¿Cómo vendes tu cosecha?»: anota ventas por su
cuenta hasta venderla entera (el borrador se cierra sin publicarse) y anula una (vuelve a sus borradores). «En
ChakraShop, lo entrego yo» se mira encendido solo en ese navegador, con la respuesta del interruptor simulada: el del
clúster no se toca. Después publica lo que le queda y mira, como visitante sin sesión, la página del producto y el QR: el
día de la cosecha, «Solo cosecha» y ninguna respuesta con la ubicación exacta. Al terminar, también si falla, borra el
producto y el registro que creó; quedan sus dos fotos en MinIO y el bloque de la cosecha en Certificación. `ANCHO=390` lo
corre con el ancho de un celular.

`e2e:geocerca` recorre la geocerca por contorno de punta a punta. Por la API le pone un contorno a la chacra CH-02 del
agricultor QA, registra una siembra fuera y una cosecha dentro, y publica el producto. Después comprueba la frase sellada
en la cadena, la página del QR ("Ubicación confirmada en la chacra" solo en la cosecha), Mis siembras y la etiqueta de la
llegada al almacén del admin. **Escribe datos reales y los borra al final** con los DELETE de limpieza QA, llamados
dentro de cada pod con `kubectl exec`. Queda un bloque en la cadena de certificación, que no se borra.

## Tipos de la API

- `src/api/esquemas/` son los cuerpos que acepta cada servicio, generados de su OpenAPI. Con el clúster arriba, se
  regeneran con `node scripts/generar-esquemas.mjs`.
- Las respuestas están escritas a mano en cada dominio de `src/api/`, leídas del código de cada servicio: la mayoría de
  las rutas no declara `response_model`, así que su OpenAPI no las describe. Si cambia lo que devuelve un servicio, hay
  que actualizar su tipo a mano.

## Pendientes de backend

- Añadir `response_model` a los endpoints para generar también los tipos de las respuestas, empezando por los de las
  pantallas que se migren. Cuando un endpoint lo tenga, su tipo escrito a mano se reemplaza por el generado.
