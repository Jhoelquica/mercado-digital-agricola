// «Ya coseché» y «¿Cómo vendes tu cosecha?» con el agricultor de prueba (agricultor01, QA_PRODUCTOR_* de .env.qa), por
// las pantallas de React y contra el clúster local:
//   1. Registra una cosecha sin su siembra: sin foto no avanza, la fecha nunca es futura ni de hace más de un año. La
//      tiene guardada a 2,2 km de su chacra, donde entrega sus pedidos (su punto de entrega, que solo sabe Pedidos).
//   2. Su borrador ofrece las tres opciones. Reparte la cosecha, anota una venta por su cuenta (baja lo del almacén), la
//      vende entera (el borrador se cierra sin publicarse) y anula esa venta (vuelve a sus borradores).
//   3. Mira «En ChakraShop, lo entrego yo» con la venta directa encendida, simulada SOLO en este navegador: el interruptor
//      del clúster no se toca, y el servidor sigue rechazando lo que se intente poner ahí.
//   4. Lo publica y mira, en otro navegador sin sesión, lo que ve quien compra: el día de la cosecha y «Solo cosecha» en
//      la página del producto y en el QR, sin la ubicación exacta de la chacra, la del agricultor ni su punto de entrega.
//   5. El admin, al recibirla en el almacén, ve que se registró en el punto de entrega, sin ver dónde queda.
// Al terminar, también si algo falla, deja el perfil de entrega como estaba y borra el producto y el registro (el DELETE
// de limpieza QA, dentro de los pods).
// Quedan las dos fotos en MinIO (la de la cosecha y la del producto) y el bloque de la cosecha en Certificación.
//   npm run e2e:ya-coseche        ANCHO=390 lo corre con el ancho de un celular.
import { chromium } from 'playwright';
import {
  API, BASE, borrarEnElPod, contiene, entrarPorPantalla, esIgual, incluye, iniciarSesionApi, leerEnvQa, marcador, rutaDelRepo, sesionDelFrontend, sqlEnLaBase, texto, textos,
  vigilarErrores,
} from './comun.mjs';

const ANCHO = Number(process.env.ANCHO) || 1280;
const CULTIVO = 'Olluco';
const FOTO = rutaDelRepo('frontend/public/static/hero-valle-andino-1600.jpg');
const env = leerEnvQa();
const { ok, cerrar } = marcador();

const { api, usuarioId } = await iniciarSesionApi(env.QA_PRODUCTOR_EMAIL, env.QA_PRODUCTOR_PASSWORD);
const admin = await iniciarSesionApi(env.QA_ADMIN_EMAIL, env.QA_ADMIN_PASSWORD);
const misProductos = () => api('/productos/productos/mios');
const misRegistros = () => api('/productores/productores/produccion/me');
const ch01 = (await api('/productores/chacras/me')).find((c) => c.codigo === 'CH-01');
// Lo que creó esta corrida, según la respuesta del servidor: es lo único que se borra al final.
let creado = null;
let fotoDelProducto = null;

// El día de Perú, como lo cuentan la pantalla y el servidor.
const dia = (menos) => new Date(Date.now() - 5 * 3600_000 - menos * 86400_000).toISOString().slice(0, 10);

const b = await chromium.launch({ channel: process.env.CANAL || 'msedge', headless: true });
// Donde guarda la cosecha: a 2,2 km de CH-01 y a unos 11 m de su punto de entrega.
const PUNTO = { latitude: Number(ch01.ubicacion_latitud) + 0.02, longitude: Number(ch01.ubicacion_longitud), accuracy: 12 };
const PUNTO_DE_ENTREGA = { punto_latitud: PUNTO.latitude + 0.0001, punto_longitud: PUNTO.longitude };
const perfilDeAntes = await api('/pedidos/entregas/perfil');
const ponerPerfil = (perfil) => api('/pedidos/entregas/perfil', { method: 'PUT', conEstado: true, body: JSON.stringify(
  Object.fromEntries(['entrega', 'punto_latitud', 'punto_longitud', 'precio_10km', 'precio_25km', 'precio_region'].map((c) => [c, perfil[c]]))) });
const ctx = await b.newContext({
  viewport: { width: ANCHO, height: 900 }, locale: 'es-PE', timezoneId: 'America/Lima',
  permissions: ['geolocation'], geolocation: PUNTO,
});
const p = await ctx.newPage();
const errores = vigilarErrores(p);
p.on('response', async (r) => {
  if (r.url().endsWith('/produccion/ya-coseche') && r.ok()) creado = await r.json().catch(() => creado);
});
const siguiente = () => p.click('.btn-asistente-siguiente');
const pregunta = p.locator('#asistente-pregunta');
const esperarPregunta = (t) => p.waitForFunction((x) => document.querySelector('#asistente-pregunta')?.textContent.includes(x), t, { timeout: 15000 });
const esperarToast = (t) => p.locator('.toast', { hasText: t }).first().waitFor({ timeout: 20000 });
const error = p.locator('.asistente-error');
const sinDesborde = () => p.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);

async function recorrer() {
  // Marca dónde entrega (todavía sin pantalla: va por la API). No cambia si ya entregaba o no.
  const guardado = await ponerPerfil({ ...perfilDeAntes, ...PUNTO_DE_ENTREGA });
  ok('guarda su punto de entrega', guardado.estado === 200 && guardado.datos.punto_latitud === PUNTO_DE_ENTREGA.punto_latitud, guardado);
  await entrarPorPantalla(p, env.QA_PRODUCTOR_EMAIL, env.QA_PRODUCTOR_PASSWORD, '/productor');

  // ---------------------------------------------------------------- 1. «Ya coseché»
  await p.goto(`${BASE}/productor/siembras`, { waitUntil: 'domcontentloaded' });
  await p.locator('.btn-abrir-ya-coseche').first().click();
  await p.waitForSelector('#modal-asistente .asistente');
  await esperarPregunta('¿De qué chacra o granja es?');
  await p.locator('.asistente-opcion', { hasText: 'CH-01' }).click();
  await siguiente();
  await esperarPregunta('¿Qué cosechaste o qué produjiste?');
  await p.fill('#asistente-cultivo', CULTIVO);
  await siguiente();
  await p.waitForFunction(() => !document.querySelector('#asistente-pregunta')?.textContent.includes('¿Qué cosechaste'), null, { timeout: 8000 });
  if (await contiene(pregunta, '¿Es de una siembra que ya registraste?')) {
    await p.locator('.asistente-opcion', { hasText: 'No, es otra cosecha' }).click();
    await siguiente();
  }
  await esperarPregunta('¿Estás donde tienes tu cosecha?');
  // CH-01 no tiene contorno: se dice a qué distancia está de su chacra, sin advertencia (puede guardarla en su casa).
  // El GPS simulado de Edge a veces responde «sin señal», sobre todo con otra prueba corriendo a la vez: se pone de
  // nuevo el punto y se vuelve a tomar, como haría una persona.
  const gps = p.locator('.evidencia-gps');
  const esperarGps = () => p.waitForFunction(() => !['espera', 'buscando'].includes(document.querySelector('.evidencia-gps')?.dataset.estado), null, { timeout: 25000 });
  await esperarGps();
  for (let i = 0; i < 6 && (await gps.getAttribute('data-estado')) === 'sin-gps'; i++) {
    await ctx.setGeolocation(PUNTO);
    await p.click('.btn-gps-tomar');
    await esperarGps();
  }
  ok('toma la ubicación y dice a cuánto está de su chacra', (await gps.getAttribute('data-estado')) === 'tomada' && await contiene(p.locator('.evidencia-gps-texto'), 'Estás a 2,2 km de tu chacra'), await texto(p.locator('.evidencia-gps-texto')));
  ok('la ubicación nunca es una advertencia', !/advertencia/i.test(await p.locator('.asistente').textContent()), await texto(p.locator('.evidencia-gps-texto')));
  await siguiente();
  await esperarPregunta('Toma una foto de tu cosecha');
  await siguiente();
  ok('sin foto no avanza', await contiene(error, 'Falta la foto: tómala donde tienes la cosecha.'), await texto(error));
  await p.setInputFiles('#asistente-foto-cosecha', FOTO);
  await p.waitForSelector('.foto-entrega[data-estado="lista"]');
  await siguiente();
  await esperarPregunta('¿Cuánto cosechaste?');
  await p.fill('#asistente-cantidad', '1000');
  await siguiente();
  await esperarPregunta('¿Cuándo cosechaste?');
  await p.fill('#asistente-fecha-cosecha-real', dia(-1));
  await siguiente();
  ok('la fecha no puede ser futura', await contiene(error, 'No puede ser en el futuro.'), await texto(error));
  await p.fill('#asistente-fecha-cosecha-real', dia(367));
  await siguiente();
  ok('ni de hace más de un año', await contiene(error, 'Fue hace más de un año'), await texto(error));
  await p.fill('#asistente-fecha-cosecha-real', dia(10));
  await siguiente();
  await esperarPregunta('¿Quieres anotar lo que gastaste?');
  await p.locator('.asistente-opcion', { hasText: 'No, seguir sin gastos' }).click();
  await siguiente();
  await esperarPregunta('Revisa y confirma');
  const resumen = await textos(p.locator('.asistente-resumen li'));
  console.log('   resumen:', resumen.join(' | '));
  ok('el resumen dice que sin gastos no sabrá cuánto ganó', resumen.some((x) => x.includes('sin anotar: no sabrás cuánto ganaste')), resumen);
  ok('no se le pide ningún dato de la siembra', !resumen.some((x) => /siembra|sembr|surcos/.test(x)), resumen);
  await p.click('.btn-asistente-siguiente.es-final');
  await esperarToast('Listo ✅ Quedó registrado. Ahora di cómo lo vas a vender.');
  await p.waitForURL((u) => u.pathname === '/productor/borradores', { timeout: 15000 });

  const registro = (await misRegistros()).find((r) => r.id === creado?.id);
  ok('el registro nace cosechado, «solo cosecha» y sin fecha de siembra', registro?.estado === 'cosechado' && registro.solo_cosecha === true && registro.fecha_siembra === null, registro);
  ok('guarda a cuánto estaba de su chacra y de su punto de entrega', registro?.cosecha_distancia_km > 2.1 && registro.cosecha_distancia_km < 2.3 && registro.cosecha_distancia_entrega_km === 0.01, registro);
  const producto = (await misProductos()).find((x) => x.id === creado?.producto_id);
  ok('nació su borrador con toda la cosecha', producto?.estado === 'borrador' && Number(producto.cantidad_cosechada) === 1000 && Number(producto.stock) === 1000, producto);
  const historial = await (await fetch(`${API}/certificacion/certificacion/${producto.id}/historial`)).json();
  ok('la cadena tiene un bloque propio, sin evidencia de siembra', historial.length === 1 && historial[0].evento === 'cosecha_sin_siembra'
    && incluye(historial[0].datos, 'Cosecha registrada después de cosechar, sin siembra en ChakraShop') && !/Al registrar la siembra|Geocerca siembra/i.test(historial[0].datos), historial);
  ok('la cadena dice la distancia a su chacra y nada de su punto de entrega', /a 2,\d\d km de la chacra/.test(historial[0].datos) && !/entrega/i.test(historial[0].datos), historial[0].datos);
  await p.goto(`${BASE}/productor/siembras`, { waitUntil: 'domcontentloaded' });
  const enMisSiembras = p.locator('.produccion-card', { has: p.locator(`.evidencia-resumen-foto[href*="${creado.foto_cosecha_url.split('/').pop()}"]`) }).locator('.evidencia-resumen-lista li');
  await enMisSiembras.waitFor({ timeout: 20000 });
  ok('en Mis siembras: la registró en su punto de entrega, lo más cercano', await esIgual(enMisSiembras, 'Al registrarla: en tu punto de entrega'), await texto(enMisSiembras));
  if (process.env.CAPTURAS) await enMisSiembras.locator('xpath=ancestor::div[contains(@class, "produccion-card")][1]').screenshot({ path: `${process.env.CAPTURAS}/ya-coseche-mis-siembras-${ANCHO}.png` });
  await p.goto(`${BASE}/productor/borradores`, { waitUntil: 'domcontentloaded' });

  // ---------------------------------------------------------------- 2. las tres opciones
  const tarjeta = p.locator(`.borrador-card[data-producto-id="${producto.id}"]`);
  await tarjeta.waitFor({ timeout: 20000 });
  // El borrador puede llegar antes que su registro: la descripción se completa igual cuando llega.
  const descripcion = tarjeta.locator('.borrador-descripcion');
  await p.waitForFunction((id) => document.querySelector(`.borrador-card[data-producto-id="${id}"] .borrador-descripcion`)?.value, producto.id, { timeout: 10000 }).catch(() => {});
  ok('trae escrita la descripción con los datos de su cosecha, sin siembra', /^Olluco de la chacra «.+»\. Se cosechó el .+ De esta cosecha salieron 1000 kg\.$/.test(await descripcion.inputValue()), await descripcion.inputValue());
  const almacen = tarjeta.locator('.borrador-almacen');
  const frase = tarjeta.locator('.como-frase');
  ok('pregunta «¿Cómo vendes tu cosecha?»', await esIgual(tarjeta.locator('.como-vendes h5'), '¿Cómo vendes tu cosecha?'));
  const opciones = await textos(tarjeta.locator('.como-opcion h6'));
  ok('con sus tres opciones', JSON.stringify(opciones) === JSON.stringify(['en chakrashop, desde el almacén', 'en chakrashop, lo entrego yo', 'por mi cuenta']), opciones);
  ok('«lo entrego yo» está apagado: se dice y no se puede escribir', (await contiene(tarjeta.locator('.como-opcion.entrego'), 'Por ahora no disponible')) && (await tarjeta.locator('.borrador-entrego').count()) === 0);
  ok('explica por qué anotar lo que vende por su cuenta', await contiene(tarjeta.locator('.como-opcion.cuenta'), 'lo que no anotas la app cree que todavía lo tienes'));
  ok('empieza con todo para el almacén', (await almacen.inputValue()) === '1000' && await contiene(frase, 'Mandas todo al almacén'), await texto(frase));
  await tarjeta.locator('.reparto-rapido', { hasText: 'La mitad' }).click();
  ok('la mitad: 500 al almacén y 500 por su cuenta', (await almacen.inputValue()) === '500' && await esIgual(frase, 'Mandas 500 kg al almacén y te quedan 500 kg para vender por tu cuenta.'), await texto(frase));
  await almacen.fill('1500');
  ok('no deja mandar más de lo que tiene', (await almacen.getAttribute('aria-invalid')) === 'true' && await contiene(tarjeta.locator('.como-opcion.almacen .fuera-ayuda'), 'Como mucho 1,000 kg'), await texto(tarjeta.locator('.como-opcion.almacen .fuera-ayuda')));
  ok('y dice qué falta para publicar', await contiene(tarjeta.locator('.borrador-falta'), 'corregir las cantidades'), await texto(tarjeta.locator('.borrador-falta')));
  await tarjeta.locator('.reparto-rapido', { hasText: 'Nada' }).click();
  ok('con nada en ChakraShop no hay nada que publicar', (await contiene(frase, 'no hay nada que publicar')) && (await tarjeta.locator('.btn-publicar-borrador').count()) === 0);
  await tarjeta.locator('.reparto-rapido', { hasText: 'La mitad' }).click();
  ok(`sin desborde a lo ancho (${ANCHO} px)`, await sinDesborde());

  // ---- anotar una venta que no alcanza con lo que dejó por su cuenta: baja lo del almacén
  const anotar = async (cantidad, precio) => {
    await tarjeta.locator('.btn-anotar-venta').click();
    const formulario = tarjeta.locator('.como-anotar form');
    await formulario.locator('input[type=number]').nth(0).fill(String(cantidad));
    if (precio) await formulario.locator('input[type=number]').nth(1).fill(String(precio));
    const ayuda = await texto(formulario.locator('.fuera-ayuda').first());
    return { formulario, ayuda };
  };
  const primera = await anotar(700, 2);
  ok('avisa que baja lo del almacén', primera.ayuda === 'al guardar, lo que mandas al almacén baja a 300 kg.', primera.ayuda);
  await primera.formulario.locator('button[type=submit]').click();
  await esperarToast('Venta anotada: 700 kg vendidos por tu cuenta');
  await p.waitForFunction((id) => document.querySelector(`.borrador-card[data-producto-id="${id}"] .borrador-almacen`)?.value === '300', producto.id, { timeout: 10000 });
  const trasVender = (await misProductos()).find((x) => x.id === producto.id);
  ok('en el servidor: 300 al almacén y 700 vendidos', Number(trasVender.stock) === 300 && trasVender.fuera?.vendido === 700 && trasVender.fuera?.disponible === 0, trasVender);
  ok('la opción «por mi cuenta» lo muestra', (await contiene(tarjeta.locator('.como-opcion.cuenta'), 'Ya vendiste')) && await contiene(tarjeta.locator('.como-cuenta-total'), '700 kg'));
  await tarjeta.locator('.btn-ver-ventas').click();
  await tarjeta.locator('.fuera-historial li').first().waitFor({ timeout: 10000 });
  ok('y sus ventas anotadas se ven ahí mismo', await contiene(tarjeta.locator('.fuera-historial li').first(), '700 kg'), await textos(tarjeta.locator('.fuera-historial li')));

  // ---- lo vende entero: el borrador se cierra sin publicarse
  const segunda = await anotar(300);
  ok('avisa que el almacén queda en 0', segunda.ayuda === 'al guardar, lo que mandas al almacén baja a 0 kg.', segunda.ayuda);
  await segunda.formulario.locator('button[type=submit]').click();
  await esperarToast('Listo: vendiste todo por tu cuenta.');
  await tarjeta.waitFor({ state: 'detached', timeout: 15000 });
  ok('salió de sus borradores', true);
  await p.goto(`${BASE}/productor/economia`, { waitUntil: 'domcontentloaded' });
  const fila = p.locator('.tabla-ganancia-real tbody tr', { hasText: 'Vendido todo por mi cuenta' }).first(); // la más nueva va primero
  await fila.waitFor({ timeout: 20000 });
  ok('en Economía: no se publicó, lo que cobró y que no resta los gastos que no anotó', (await contiene(fila, 'no se publicó')) && (await contiene(fila, 'S/ 1400.00')) && await contiene(fila, 'sin restar tus gastos'), await texto(fila));
  ok('y su ganancia se ve sin deslizar la tabla', await p.locator('.ganancia-real-caja').evaluate((c) => c.scrollWidth <= c.clientWidth + 1));
  await p.goto(`${BASE}/productor/productos`, { waitUntil: 'domcontentloaded' });
  const cerrada = p.locator(`.productor-card-cerrada[data-producto-id="${producto.id}"]`);
  await cerrada.waitFor({ timeout: 20000 });
  ok('quedó en «Vendido todo por mi cuenta»', (await contiene(p.locator('#mis-cerrados-titulo'), 'Vendido todo por mi cuenta')) && await contiene(cerrada, 'Vendiste 1,000 kg y cobraste S/ 1400.00 por 700 kg: lo demás lo anotaste sin precio.'), await texto(cerrada));
  ok('no está entre los publicados', (await p.locator(`#mis-productos-grid [data-producto-id="${producto.id}"]`).count()) === 0);
  await cerrada.locator('.btn-toggle-fuera').click();
  await cerrada.locator('.fuera-historial li').first().waitFor({ timeout: 10000 });
  ok('dice cómo volver a abrirla', await contiene(cerrada, 'Si te equivocaste, anula esa venta'), await texto(cerrada));
  const ultima = cerrada.locator('.fuera-historial li', { hasText: '300 kg' });
  await ultima.locator('button', { hasText: 'Anular' }).click();
  await ultima.locator('button', { hasText: 'Sí, anular' }).click();
  await esperarToast('Venta anulada: esta cosecha volvió a tus borradores');
  await cerrada.waitFor({ state: 'detached', timeout: 15000 });
  ok('al anular vuelve a ser un borrador', (await misProductos()).find((x) => x.id === producto.id)?.estado === 'borrador');

  // ---------------------------------------------------------------- 3. «lo entrego yo», encendido solo en este navegador
  await p.route('**/api/productos/productos/venta-directa', (ruta) => ruta.fulfill({ json: { activa: true } }));
  await p.goto(`${BASE}/productor/borradores`, { waitUntil: 'domcontentloaded' });
  await tarjeta.waitFor({ timeout: 20000 });
  const entrego = tarjeta.locator('.borrador-entrego');
  await entrego.waitFor({ timeout: 10000 });
  ok('encendido: se puede escribir y ya no dice «Por ahora no disponible»', !(await contiene(tarjeta.locator('.como-opcion.entrego'), 'Por ahora no disponible')));
  await tarjeta.locator('.reparto-rapido', { hasText: 'Todo' }).click();
  await entrego.fill('100');
  ok('lo que entrega él sale de lo que iba al almacén', (await almacen.inputValue()) === '200' && await esIgual(frase, 'Mandas 200 kg al almacén y entregas tú 100 kg.'), await texto(frase));
  ok('le recuerda anotar antes lo que ya vendió', await contiene(tarjeta.locator('.como-recordatorio'), 'Anótala antes'));
  await almacen.fill('150');
  ok('la frase nombra las tres partes', await esIgual(frase, 'Mandas 150 kg al almacén, entregas tú 100 kg y te quedan 50 kg para vender por tu cuenta.'), await texto(frase));
  ok(`encendido, sin desborde a lo ancho (${ANCHO} px)`, await sinDesborde());
  if (process.env.CAPTURAS) await tarjeta.locator('.como-vendes').screenshot({ path: `${process.env.CAPTURAS}/como-vendes-${ANCHO}.png` });
  const tercera = await anotar(210);
  ok('una venta por su cuenta nunca sale de lo que entrega él', tercera.ayuda.startsWith('solo te quedan 200 kg por vender. tienes 100 kg en «en chakrashop, lo entrego yo»'), tercera.ayuda);
  await tercera.formulario.locator('input[type=number]').nth(0).fill('20');
  await tercera.formulario.locator('button[type=submit]').click();
  await tercera.formulario.locator('.fuera-error').waitFor({ timeout: 10000 });
  ok('con el interruptor apagado, el servidor lo rechaza y se ve por qué', await contiene(tercera.formulario.locator('.fuera-error'), '«En ChakraShop, lo entrego yo» por ahora no está disponible'), await texto(tercera.formulario.locator('.fuera-error')));
  const alFinal = (await misProductos()).find((x) => x.id === producto.id);
  ok('y no anotó la venta ni creó la oferta', alFinal.fuera?.vendido === 700 && alFinal.fuera?.oferta_directa === null, alFinal.fuera);

  // ---------------------------------------------------------------- 4. lo que ve quien compra
  await p.unroute('**/api/productos/productos/venta-directa');
  await p.goto(`${BASE}/productor/borradores`, { waitUntil: 'domcontentloaded' });
  await tarjeta.waitFor({ timeout: 20000 });
  await tarjeta.locator('.reparto-rapido', { hasText: 'Todo' }).click();
  if (!(await tarjeta.locator('.borrador-categoria').inputValue())) await tarjeta.locator('.borrador-categoria').selectOption('tuberculo');
  await tarjeta.locator('.borrador-precio').fill('3');
  await tarjeta.locator('.gestor-fotos .upload-input').setInputFiles(FOTO);
  await tarjeta.locator('.upload-miniatura').first().waitFor({ timeout: 20000 });
  ok('con la categoría, el precio y la foto ya no falta nada', (await tarjeta.locator('.borrador-falta').count()) === 0);
  await tarjeta.locator('.btn-publicar-borrador').click();
  await esperarToast('Producto publicado');
  const publicado = (await misProductos()).find((x) => x.id === producto.id);
  fotoDelProducto = publicado.imagen_principal ?? publicado.imagen_url ?? null;
  ok('se publicó lo que le quedaba: 300 kg en camino al almacén', publicado.estado === 'en_transito' && Number(publicado.stock) === 300, publicado);

  const visita = await (await b.newContext({ viewport: { width: ANCHO, height: 900 }, locale: 'es-PE', timezoneId: 'America/Lima' })).newPage();
  const erroresVisita = vigilarErrores(visita);
  const respuestas = [];
  visita.on('response', async (r) => { if (/json/.test(r.headers()['content-type'] ?? '')) respuestas.push(await r.text().catch(() => '')); });
  await visita.goto(`${BASE}/producto/${producto.id}`, { waitUntil: 'domcontentloaded' });
  await visita.locator('.seguimiento').waitFor({ timeout: 20000 });
  const cosechado = await texto(visita.locator('.detalle-cosecha'));
  ok('la página del producto dice qué día se cosechó y hace cuánto', /^cosechado el \d{1,2} de \S+ de \d{4} · hace 10 días$/.test(cosechado), cosechado);
  ok('con la etiqueta «Solo cosecha»', (await visita.locator('.seguimiento').getAttribute('data-seguimiento')) === 'solo-cosecha' && await contiene(visita.locator('.seguimiento'), 'Solo cosecha'));
  ok('y no dice que la foto sea de la chacra', !(await contiene(visita.locator('main'), 'Foto tomada en la chacra')) && await contiene(visita.locator('main'), 'Foto de la cosecha'));
  ok('sin desborde a lo ancho en la página del producto', await visita.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  await visita.goto(`${BASE}/verificar?producto_id=${producto.id}`, { waitUntil: 'domcontentloaded' });
  await visita.locator('.seguimiento').waitFor({ timeout: 20000 });
  ok('el QR dice lo mismo, con la cadena íntegra', (await visita.locator('.seguimiento').getAttribute('data-seguimiento')) === 'solo-cosecha' && await contiene(visita.locator('body'), 'Cadena íntegra, sin alteraciones'));
  // Ni el punto de la chacra, ni el del agricultor al registrar, ni donde entrega (el mapa usa una zona aproximada).
  const exactas = [ch01.ubicacion_latitud, ch01.ubicacion_longitud, PUNTO.latitude, PUNTO_DE_ENTREGA.punto_latitud].map((x) => Number(x).toFixed(4));
  ok('lo público no dice nada de su punto de entrega', !respuestas.some((r) => /distancia_entrega|punto_latitud/.test(r)));
  ok('ninguna respuesta trae la ubicación exacta', respuestas.length > 0 && !respuestas.some((r) => exactas.some((x) => r.includes(x))), respuestas.filter((r) => exactas.some((x) => r.includes(x))).map((r) => r.slice(0, 200)));
  ok('sin errores en la consola de quien compra', erroresVisita.length === 0, erroresVisita);

  // ---------------------------------------------------------------- 5. lo que ve el admin al recibirla
  const ca = await b.newContext({ viewport: { width: ANCHO, height: 900 }, locale: 'es-PE', timezoneId: 'America/Lima' });
  await ca.addInitScript((s) => localStorage.setItem('agro_sesion', s), sesionDelFrontend(admin, { nombre: 'Admin', email: env.QA_ADMIN_EMAIL }));
  const pa = await ca.newPage();
  const erroresAdmin = vigilarErrores(pa);
  const geocerca = pa.waitForResponse((r) => r.url().endsWith(`/produccion/${creado.id}/geocerca`), { timeout: 30000 }).then((r) => r.text());
  await pa.goto(`${BASE}/admin/transito`, { waitUntil: 'domcontentloaded' });
  const enTransito = pa.locator(`.pedido-card[data-producto-id="${producto.id}"]`);
  const etiqueta = enTransito.locator('.alm-admin-geocerca');
  await etiqueta.waitFor({ timeout: 30000 });
  ok('el admin ve que la registró en su punto de entrega', await esIgual(etiqueta, 'Solo cosecha, sin siembra registrada. Se registró en su punto de entrega'), await texto(etiqueta));
  const loDelAdmin = await geocerca;
  ok('y le llega la distancia, no el lugar', JSON.parse(loDelAdmin).cosecha.distancia_entrega_km === 0.01 && !exactas.some((x) => loDelAdmin.includes(x)) && !/latitud|longitud/.test(loDelAdmin), loDelAdmin);
  ok('sin desborde a lo ancho en la página del admin', await pa.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  if (process.env.CAPTURAS) await enTransito.screenshot({ path: `${process.env.CAPTURAS}/ya-coseche-admin-${ANCHO}.png` });
  ok('sin errores en la consola del admin', erroresAdmin.length === 0, erroresAdmin);
}

try {
  await recorrer();
  // El 409 del final es a propósito: el navegador lo anota como un recurso que falló.
  const inesperados = errores.filter((e) => !/409.*oferta-directa/.test(e));
  ok('sin errores en la consola', inesperados.length === 0, inesperados);
} catch (e) {
  ok('la prueba llegó hasta el final', false, e.message);
  // Dónde se quedó: ayuda a distinguir una falla de la pantalla de una recarga del servidor de desarrollo.
  console.log('   se quedó en:', p.url(), '|', await p.locator('.asistente, .borrador-card').first().textContent({ timeout: 2000 }).catch(() => '(sin asistente ni borrador)'), '|', errores.join(' | '));
} finally {
  await b.close();
  // Su perfil de entrega, como estaba: si no lo tenía, se borra la fila que creó esta prueba.
  if (perfilDeAntes.configurado) ok('su perfil de entrega quedó como estaba', (await ponerPerfil(perfilDeAntes)).estado === 200);
  else ok('borrado su perfil de entrega de prueba', sqlEnLaBase('pedidos', `delete from perfiles_entrega where usuario_id = '${usuarioId}' returning 1;`).length === 1);
  if (creado) {
    ok('borrado el producto de prueba', borrarEnElPod('productos', 8002, `/productos/${creado.producto_id}`), creado.producto_id);
    ok('borrado el registro de prueba', borrarEnElPod('productores', 8001, `/productores/produccion/${creado.id}`), creado.id);
    console.log(`   DATO: queda en Certificación la cadena del producto ${creado.producto_id}`);
    console.log(`   DATO: quedan en MinIO las fotos ${creado.foto_cosecha_url} ${fotoDelProducto ?? ''}`);
  }
}
cerrar(`${ANCHO} px`);
