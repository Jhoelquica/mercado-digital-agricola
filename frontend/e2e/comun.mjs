// Lo que comparten las pruebas e2e: dónde está la aplicación, las cuentas de prueba de .env.qa (ignorado por git), el
// conteo de resultados y, sobre todo, cómo se comparan los textos.
//
// Los textos se comparan NORMALIZADOS: textContent (no innerText, que depende del CSS: un text-transform: uppercase o un
// salto de línea entre bloques cambian lo que devuelve), sin distinguir mayúsculas y con los espacios colapsados.
import { execFileSync } from 'node:child_process';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';

export const BASE = process.env.BASE || 'http://localhost:5173';
export const API = process.env.API || 'http://localhost:8000/api';

// Una ruta del repositorio a partir de esta carpeta (e2e/).
export const rutaDelRepo = (relativa) => fileURLToPath(new URL(`../../${relativa}`, import.meta.url));

export function leerEnvQa() {
  const texto = readFileSync(new URL('../.env.qa', import.meta.url), 'utf8');
  return Object.fromEntries(texto.split(/\r?\n/).filter((l) => l.includes('=') && !l.startsWith('#'))
    .map((l) => [l.slice(0, l.indexOf('=')).trim(), l.slice(l.indexOf('=') + 1).trim()]));
}

// ---- textos
export const normalizar = (s) => String(s ?? '').replace(/\s+/g, ' ').trim().toLocaleLowerCase('es-PE');

// El texto normalizado de un elemento (el locator debe apuntar a uno solo).
export async function texto(locator) {
  return normalizar(await locator.textContent());
}

// Los textos normalizados de todos los elementos del locator.
export async function textos(locator) {
  return (await locator.allTextContents()).map(normalizar);
}

export async function contiene(locator, esperado) {
  return (await texto(locator)).includes(normalizar(esperado));
}

export async function empiezaCon(locator, esperado) {
  return (await texto(locator)).startsWith(normalizar(esperado));
}

export async function esIgual(locator, esperado) {
  return (await texto(locator)) === normalizar(esperado);
}

// Para un texto que ya se tiene (de la API, de la voz espiada…).
export const incluye = (textoCompleto, esperado) => normalizar(textoCompleto).includes(normalizar(esperado));

// ---- resultados
export function marcador() {
  let bien = 0;
  let mal = 0;
  const ok = (nombre, condicion, detalle = '') => {
    if (condicion) bien++; else mal++;
    console.log(`${condicion ? 'OK ' : 'MAL'} ${nombre}${!condicion && detalle !== '' ? ` -> ${JSON.stringify(detalle).slice(0, 400)}` : ''}`);
  };
  const cerrar = (etiqueta = '') => {
    console.log(`${bien} bien, ${mal} mal${etiqueta ? ` (${etiqueta})` : ''}`);
    if (mal) process.exitCode = 1;
  };
  return { ok, cerrar };
}

// ---- esperar
export const esperar = (ms) => new Promise((r) => { setTimeout(r, ms); });

// Vuelve a leer hasta que el valor sirva (los servicios se avisan por eventos: tardan unos segundos). Devuelve el último.
export async function hastaQue(leer, listo = Boolean, { segundos = 25, cada = 700 } = {}) {
  let valor = await leer();
  for (const fin = Date.now() + segundos * 1000; !listo(valor) && Date.now() < fin; valor = await leer()) await esperar(cada);
  return valor;
}

// ---- limpieza de lo que crea una prueba
// El DELETE de limpieza de pruebas de un servicio (p. ej. `/productos/<id>` en productos, puerto 8002). Lo protege
// QA_LIMPIEZA_SECRETO y el gateway no lo deja pasar desde fuera: se llama DENTRO del pod con kubectl exec, así el
// secreto no sale del clúster. Devuelve si lo borró.
export function borrarEnElPod(servicio, puerto, ruta, contexto = process.env.CONTEXTO || 'docker-desktop') {
  const programa = [
    'import os, urllib.request',
    `peticion = urllib.request.Request('http://127.0.0.1:${puerto}${ruta}', method='DELETE', headers={'X-Servicio-Secreto': os.environ.get('QA_LIMPIEZA_SECRETO', '')})`,
    'try:',
    '    urllib.request.urlopen(peticion, timeout=10)',
    "    print('ok')",
    'except Exception as error:',
    "    print('no', error)",
  ].join('\n');
  try {
    return execFileSync('kubectl', ['--context', contexto, 'exec', `deploy/${servicio}`, '--', 'python', '-c', programa], { encoding: 'utf8' }).trim() === 'ok';
  } catch {
    return false;
  }
}

// SQL en la base de un servicio, dentro del clúster local (kubectl exec): para mirar lo que ninguna API muestra y para borrar
// lo que creó la prueba. Devuelve las filas, con los campos separados por |.
export function sqlEnLaBase(servicio, consulta, contexto = process.env.CONTEXTO || 'docker-desktop') {
  return execFileSync('kubectl', ['--context', contexto, 'exec', '-i', `deploy/db-${servicio}`, '--', 'sh', '-c',
    'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qtAf -'], { input: consulta, encoding: 'utf8' }).split(/\r?\n/).filter(Boolean);
}

export const enLista = (ids) => ids.map((id) => `'${id}'`).join(',');
// Los eventos de una bandeja de salida que nombran alguno de esos ids.
export const losQueNombran = (ids) => `cuerpo like any (array[${ids.map((id) => `'%${id}%'`).join(',')}])`;

// Borra archivos de MinIO. Cada uno es «bucket/objeto», o la dirección con que quedó guardada la foto.
export function borrarDeMinio(archivos, contexto = process.env.CONTEXTO || 'docker-desktop') {
  const rutas = archivos.filter(Boolean).map((a) => a.replace(/^https?:\/\/[^/]+\//, ''));
  if (!rutas.length) return;
  execFileSync('kubectl', ['--context', contexto, 'exec', 'deploy/minio', '--', 'sh', '-c',
    `mc alias set qa http://localhost:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null; for o in "$@"; do mc rm "qa/$o"; done; mc alias rm qa >/dev/null`, 'sh', ...rutas], { stdio: ['ignore', 'ignore', 'inherit'] });
}

// Borra de cada servicio lo que dejaron esos pedidos de prueba, con sus constancias y sus fotos de entrega. Devuelve cuántas
// filas quedan: 0. Lo que cambiaron en algo que ya existía (stock, descuentos del agricultor, repartidores, el bloque de la
// entrega) lo repone cada prueba, que sabe cómo estaba.
export function borrarPedidos(pedidos) {
  if (!pedidos.length) return 0;
  const ids = enLista(pedidos);
  const archivos = [
    ...sqlEnLaBase('pagos', `select 'pagos-constancias/' || constancia_objeto from pagos where pedido_id in (${ids}) and constancia_objeto is not null;`),
    ...sqlEnLaBase('transporte', `select foto_entrega_url from envios where pedido_id in (${ids}) and foto_entrega_url is not null;`)];
  sqlEnLaBase('transporte', `begin; delete from envio_rechazos where envio_id in (select id from envios where pedido_id in (${ids})); delete from envios where pedido_id in (${ids});
    delete from eventos_salientes where ${losQueNombran(pedidos)}; commit;`);
  sqlEnLaBase('pagos', `begin; delete from liquidaciones where pedido_id in (${ids}); delete from intentos_pago where pedido_id in (${ids}); delete from extensiones_plazo where pago_id in (select id from pagos where pedido_id in (${ids}));
    delete from entregas_pedido where pedido_id in (${ids}); delete from devoluciones_stock where pedido_id in (${ids}); delete from eventos_salientes where ${losQueNombran(pedidos)}; delete from pagos where pedido_id in (${ids}); commit;`);
  sqlEnLaBase('certificacion', `delete from certificados_pedido where pedido_id in (${ids});`);
  sqlEnLaBase('notificaciones', `delete from notificaciones where pedido_id in (${ids});`);
  sqlEnLaBase('pedidos', `begin; delete from pedido_items where pedido_id in (${ids}); delete from eventos_salientes where ${losQueNombran(pedidos)}; delete from pedidos where id in (${ids}); commit;`);
  borrarDeMinio(archivos);
  return [['pagos', 'pagos', 'pedido_id'], ['pagos', 'liquidaciones', 'pedido_id'], ['pedidos', 'pedidos', 'id'], ['transporte', 'envios', 'pedido_id'], ['notificaciones', 'notificaciones', 'pedido_id'], ['certificacion', 'certificados_pedido', 'pedido_id']]
    .map(([base, tabla, columna]) => Number(sqlEnLaBase(base, `select count(*) from ${tabla} where ${columna} in (${ids});`)[0])).reduce((s, n) => s + n, 0);
}

// ---- sesión y API
export async function iniciarSesionApi(email, password) {
  const r = await fetch(`${API}/usuarios/usuarios/login`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ email, password }) });
  if (!r.ok) throw new Error(`No se pudo iniciar sesión con ${email}: ${r.status}`);
  const { access_token: token } = await r.json();
  const carga = JSON.parse(Buffer.from(token.split('.')[1], 'base64url').toString());
  const api = async (ruta, opciones = {}) => {
    const enJson = opciones.body && !(opciones.body instanceof FormData); // un FormData pone él mismo su Content-Type
    const resp = await fetch(`${API}${ruta}`, { ...opciones, headers: { Authorization: `Bearer ${token}`, ...(enJson ? { 'Content-Type': 'application/json' } : {}), ...opciones.headers } });
    const datos = await resp.json().catch(() => null);
    return opciones.conEstado ? { estado: resp.status, datos } : datos;
  };
  return { token, usuarioId: carga.sub, rol: carga.rol, api };
}

// La sesión tal como la guarda el frontend (para entrar sin pasar por la pantalla de login).
export function sesionDelFrontend({ token, usuarioId, rol }, { nombre = 'QA', email = '' } = {}) {
  return JSON.stringify({ token, usuarioId, nombre, email, rol, tipoComprador: null });
}

// Login por la pantalla de React.
export async function entrarPorPantalla(pagina, email, password, destino) {
  await pagina.goto(`${BASE}/login`, { waitUntil: 'domcontentloaded' });
  await pagina.fill('#login-email', email);
  await pagina.fill('#login-password', password);
  await pagina.click('button[type=submit]');
  await pagina.waitForURL((u) => u.pathname.startsWith(destino), { timeout: 20000 });
}

// Errores de la página, sin el ruido conocido (teselas del mapa, Google, favicon).
export function vigilarErrores(pagina) {
  const errores = [];
  pagina.on('pageerror', (e) => errores.push(e.message));
  // Un recurso que no cargó se informa con su dirección (el texto de la consola no la dice).
  pagina.on('console', (m) => {
    const textoError = `${m.text()}${m.location()?.url && /Failed to load resource/.test(m.text()) ? ` (${m.location().url})` : ''}`;
    if (m.type() === 'error' && !/favicon|openstreetmap|tile|GSI|403/i.test(textoError)) errores.push(textoError.slice(0, 260));
  });
  return errores;
}

// Las peticiones que siguen sin respuesta hace más de 3 s. Si una prueba se queda esperando, dicen dónde: en la API, en
// Culqi o en el puerto.
export function vigilarPendientes(pagina) {
  const abiertas = new Map();
  pagina.on('request', (r) => abiertas.set(r, Date.now()));
  for (const fin of ['requestfinished', 'requestfailed']) pagina.on(fin, (r) => abiertas.delete(r));
  return () => [...abiertas].map(([r, desde]) => [r, (Date.now() - desde) / 1000]).filter(([, segundos]) => segundos > 3)
    .map(([r, segundos]) => `${r.method()} ${r.url().split('?')[0]} (${Math.round(segundos)} s)`);
}

// Una foto JPEG de prueba dibujada en el navegador (sin usar fotos de nadie): un fondo de color con círculos.
export async function fotoDePrueba(pagina, nombre, color) {
  const base64 = await pagina.evaluate((c) => {
    const lienzo = document.createElement('canvas');
    lienzo.width = 800; lienzo.height = 600;
    const ctx = lienzo.getContext('2d');
    ctx.fillStyle = '#5b4a32'; ctx.fillRect(0, 0, 800, 600);
    for (let i = 0; i < 40; i++) {
      ctx.fillStyle = c; ctx.beginPath();
      ctx.ellipse(40 + (i % 8) * 100, 60 + Math.floor(i / 8) * 115, 42, 32, (i % 5) / 3, 0, Math.PI * 2); ctx.fill();
    }
    return lienzo.toDataURL('image/jpeg', 0.85).split(',')[1];
  }, color);
  return { name: nombre, mimeType: 'image/jpeg', buffer: Buffer.from(base64, 'base64') };
}

// Paga en la ventana de Culqi (sandbox) lo que el checkout ya tiene listo: elige el medio y confirma. Tarjeta: la de
// prueba publicada por Culqi, desde QA_CULQI_TARJETA de .env.qa (numero|MMAA|cvv; no se imprime ni se guarda en el
// repositorio). Yape: el número y el código de aprobación de prueba de Culqi (no son datos de nadie).
export async function pagarConCulqi(pagina, medio, env) {
  await pagina.locator('.metodo-pago-card', { hasText: medio === 'yape' ? 'Yape' : 'Tarjeta' }).click();
  await pagina.locator('#btn-checkout-pagar').click();
  const culqi = pagina.frameLocator('iframe[src*="checkoutview.culqi.com"]');
  const pagar = medio === 'tarjeta' ? culqi.locator('button', { hasText: /^Pagar/ }) : culqi.locator('button', { hasText: /Pagar|Yapear|Confirmar/i }).last();
  if (medio === 'tarjeta') {
    const [numero, vence, cvv] = String(env.QA_CULQI_TARJETA || '').split('|');
    if (!cvv) throw new Error('Falta QA_CULQI_TARJETA en .env.qa');
    await culqi.locator('#cardNum').waitFor({ timeout: 30000 });
    await culqi.locator('#cardNum').pressSequentially(numero, { delay: 20 });
    await culqi.locator('#cardDate').pressSequentially(vence, { delay: 20 });
    await culqi.locator('#cardCvv').pressSequentially(cvv, { delay: 20 });
    await culqi.locator('#cardEmail').fill(env.QA_EMAIL);
  } else {
    await culqi.locator('button', { hasText: 'Continuar' }).click({ timeout: 30000 });
    await pagina.waitForTimeout(1500);
    const campos = culqi.locator('input');
    await campos.nth(0).pressSequentially('900000001', { delay: 20 });
    if ((await campos.count()) >= 7) { for (let i = 1; i <= 6; i++) await campos.nth(i).fill(String(i)); } else await campos.nth(1).pressSequentially('123456', { delay: 20 });
  }
  await pagar.click();
  // El servicio de prueba de Culqi a veces falla antes de dar el token («Ups! Algo salió mal», CCKT-408). No cobró nada y
  // su ventana sigue abierta: se acepta y se toca Pagar otra vez, como haría el comprador.
  const listo = pagina.locator('#checkout-panel-3.active #checkout-confirmacion h3');
  const fallo = culqi.getByText('Algo salió mal').first();
  for (let fallos = 0, fin = Date.now() + 90000; !(await listo.isVisible()); await pagina.waitForTimeout(400)) {
    if (Date.now() > fin) throw new Error('El pago en la ventana de Culqi no terminó en 90 s');
    if (await fallo.isVisible()) {
      fallos += 1;
      if (fallos > 3) throw new Error('El servicio de prueba de Culqi falló cuatro veces seguidas (no es la aplicación)');
      console.log('   Culqi falló de su lado («Ups! Algo salió mal»): se reintenta en su misma ventana');
      await culqi.getByRole('button', { name: 'Aceptar' }).click();
      await fallo.waitFor({ state: 'hidden', timeout: 10000 });
      await pagar.click();
    }
  }
}
