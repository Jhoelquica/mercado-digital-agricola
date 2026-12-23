// Las tres formas de pagar una compra que sale del almacén, por las pantallas de React y con Culqi en modo de prueba.
// Sirve para comprobar que un cambio en Pagos, Pedidos o Transporte no rompió el cobro:
//   1. Yape → al pagarse se crea la ganancia del agricultor (con lo que debe por recojos) → qa-repartidor lo entrega con el
//      código y una foto, y recién ahí se crea la suya.
//   2. Tarjeta → el admin lo cancela en "Pedidos sin entregar": Culqi devuelve el dinero y nadie tiene que hacer nada más.
//   3. Transferencia → el admin la aprueba y después cancela el pedido: ese dinero lo devuelve una persona, así que les
//      llega un aviso a los admins, y al comprador se le dice cómo vuelve. El admin lo anota como devuelto en
//      "Devoluciones por hacer", con su operación, y el comprador se entera.
// Cada pedido se cierra antes de hacer el siguiente, para que el envío siempre le toque a qa-repartidor. Al terminar (o si
// falla) borra lo que creó y deja el stock, los descuentos y al repartidor como estaban.
//   npm run e2e:compras        (PRODUCTO=<id> compra otro; CAPTURAS=<carpeta> guarda capturas a 1280 y a 390)
import { execFileSync } from 'node:child_process';
import { chromium } from 'playwright';
import { API, BASE, contiene, fotoDePrueba, iniciarSesionApi, leerEnvQa, marcador, pagarConCulqi, sesionDelFrontend, sqlEnLaBase, texto, vigilarErrores, vigilarPendientes } from './comun.mjs';

const KILOS = 10;
const UBICACION = { latitude: -13.1588, longitude: -74.2232 };
const env = leerEnvQa();
const { ok, cerrar } = marcador();
const [comprador, repartidor, admin] = await Promise.all([
  iniciarSesionApi(env.QA_EMAIL, env.QA_PASSWORD), iniciarSesionApi(env.QA_REPARTIDOR_EMAIL, env.QA_REPARTIDOR_PASSWORD), iniciarSesionApi(env.QA_ADMIN_EMAIL, env.QA_ADMIN_PASSWORD)]);

// Un producto del agricultor de prueba. Si debe recojos, mejor: así se ve que el descuento sale bien.
const catalogo = await (await fetch(`${API}/productos/productos`)).json();
const sirve = (p) => p.estado === 'disponible' && p.unidad_medida === 'kg' && Number(p.stock) >= 5 * KILOS && Number(p.precio) * KILOS >= 30;
const producto = catalogo.find((p) => p.id === process.env.PRODUCTO) || catalogo.find((p) => p.nombre === 'Habas' && sirve(p)) || catalogo.find(sirve);
const VENTA = Number(producto.precio) * KILOS;
const { estado_disponibilidad: libre } = await repartidor.api('/transporte/repartidores/me');
console.log(`   ${producto.nombre} a S/ ${producto.precio} × ${KILOS} kg · qa-repartidor: ${libre}`);
if (libre !== 'disponible') throw new Error('qa-repartidor está ocupado: libéralo antes, o el envío le tocará a otra persona');

const soles = (n) => `S/ ${Number(n).toFixed(2)}`;
const esperar = (ms) => new Promise((r) => { setTimeout(r, ms); });
async function hastaQue(leer, listo, { segundos = 25, cada = 700 } = {}) {
  let valor = await leer();
  for (const fin = Date.now() + segundos * 1000; !listo(valor) && Date.now() < fin; valor = await leer()) await esperar(cada);
  return valor;
}

// Lo que ninguna pantalla muestra se mira en la base (solo lectura).
const enElStock = () => Number(sqlEnLaBase('productos', `select stock from productos where id='${producto.id}';`)[0]);
const descuentosDelAgricultor = () => sqlEnLaBase('pagos', `select id, aplicado, monto from descuentos_productor where productor_id='${producto.productor_id}' order by id;`).map((f) => f.split('|'));
const cobradoPorRecojos = () => descuentosDelAgricultor().reduce((s, [, aplicado]) => s + Number(aplicado), 0);
const ganancias = (pedidoId, quien) => sqlEnLaBase('pagos', `select monto_bruto, comision_plataforma, coalesce(descuento_recojo, 0), monto_neto, estado, coalesce(concepto, '') from liquidaciones where pedido_id='${pedidoId}' and beneficiario_tipo='${quien}';`)
  .map((f) => { const [bruto, comision, descuento, neto, estado, concepto] = f.split('|'); return { bruto: Number(bruto), comision: Number(comision), descuento: Number(descuento), neto: Number(neto), estado, concepto }; });
const eventosDePagos = (pedidoId, tipo) => sqlEnLaBase('pagos', `select cuerpo from eventos_salientes where tipo='${tipo}' and cuerpo like '%${pedidoId}%';`).map((c) => JSON.parse(c));
const pagoDe = (pedidoId) => comprador.api(`/pagos/pagos/${pedidoId}`);
const avisosDe = (pedidoId) => comprador.api(`/notificaciones/notificaciones/${pedidoId}`);
// Un envío que nadie cierra pasa de un repartidor a otro y los deja ocupados: al limpiar vuelven todos a como estaban.
const repartidores = () => sqlEnLaBase('transporte', 'select id, estado_disponibilidad from repartidores order by id;');
const repartidoresIniciales = repartidores();
const stockInicial = enElStock();
const descuentosIniciales = descuentosDelAgricultor();
const pedidos = [];

const b = await chromium.launch({ channel: 'msedge', headless: true });
const errores = [];
const sinRespuesta = [];
async function conSesion(sesion, nombre, email, { recordar = null, ...opciones } = {}) {
  const c = await b.newContext({ viewport: { width: 1280, height: 900 }, locale: 'es-PE', timezoneId: 'America/Lima', geolocation: UBICACION, permissions: ['geolocation'], ...opciones });
  await c.addInitScript(([s, id, pedido]) => {
    if (sessionStorage.getItem('puesta')) return;
    localStorage.setItem('agro_sesion', s);
    if (pedido) localStorage.setItem(`agro_pedidos_${id}`, JSON.stringify([pedido]));
    sessionStorage.setItem('puesta', '1');
  }, [sesionDelFrontend(sesion, { nombre, email }), sesion.usuarioId, recordar]);
  const p = await c.newPage();
  errores.push(vigilarErrores(p));
  sinRespuesta.push(vigilarPendientes(p));
  return p;
}
const toast = (p, t) => p.locator('.toast', { hasText: t }).first().waitFor({ timeout: 40000 });
async function captura(p, nombre, locator) {
  if (!process.env.CAPTURAS) return;
  for (const ancho of [1280, 390]) {
    await p.setViewportSize({ width: ancho, height: 900 });
    await p.waitForTimeout(500);
    await locator.scrollIntoViewIfNeeded();
    await locator.screenshot({ path: `${process.env.CAPTURAS}/${nombre}_${ancho}.png` });
  }
  await p.setViewportSize({ width: 1280, height: 900 });
}

// ---- Comprar, igual para las tres: del producto al método de pago
async function comprar(medio) {
  const p = await conSesion(comprador, 'QA Comprador', env.QA_EMAIL);
  let pedidoId = null;
  p.on('response', async (r) => {
    if (r.request().method() === 'POST' && /\/api\/pedidos\/pedidos$/.test(r.url()) && r.ok()) { pedidoId = (await r.json()).id; pedidos.push(pedidoId); }
  });
  await p.goto(`${BASE}/producto/${producto.id}`, { waitUntil: 'domcontentloaded' });
  await p.waitForSelector('#detalle-compra');
  for (let i = 1; i < KILOS; i++) await p.click('button[aria-label="Aumentar cantidad"]');
  await p.click('#detalle-compra button.btn-lg');
  await p.click('.cart-btn');
  await p.waitForSelector('#modal-pedido .carrito-item');
  await p.fill('#pedido-telefono', '912345678');
  await p.click('#btn-usar-mi-ubicacion');
  await p.waitForFunction((lat) => document.getElementById('mapa-destino-ayuda')?.textContent?.includes(lat), UBICACION.latitude.toFixed(5));
  await p.click('#btn-checkout-paso1-siguiente');
  await p.waitForSelector('#checkout-panel-2.active');
  const total = Number((await texto(p.locator('#checkout-total-paso2'))).replace(/[^\d.]/g, ''));
  if (medio !== 'transferencia') {
    await pagarConCulqi(p, medio, env);
    return { pedidoId, total, p, confirmacion: await texto(p.locator('#checkout-confirmacion')) };
  }
  await p.click('#metodo-transferencia-card');
  await p.click('#btn-checkout-pagar');
  const panel = p.locator('#checkout-transferencia');
  await panel.waitFor({ timeout: 30000 });
  const operacion = `QA${Date.now().toString().slice(-7)}`;
  await p.locator('#foto-constancia').setInputFiles(await fotoDePrueba(p, 'constancia-qa.jpg', '#9fc5e8'));
  await p.fill('#numero-operacion', operacion);
  await panel.locator('button[type=submit]').click();
  await p.getByText('¡Recibimos tu constancia!').waitFor({ timeout: 25000 });
  return { pedidoId, total, p, operacion, confirmacion: await texto(p.locator('#checkout-confirmacion')) };
}

// Lo que tiene que pasar cuando el pago queda aprobado, sea cual sea el método.
async function revisarPagado(medio, { pedidoId, total }, antes) {
  const pago = await hastaQue(() => pagoDe(pedidoId), (x) => x?.estado === 'aprobado');
  ok(`${medio}: el pago queda aprobado por ${soles(total)}`, pago?.estado === 'aprobado' && pago.metodo === medio && Number(pago.monto) === total && total === VENTA + Number((await comprador.api(`/pedidos/pedidos/${pedidoId}`)).costo_envio), pago);
  const [suya, ...mas] = await hastaQue(async () => ganancias(pedidoId, 'productor'), (x) => x.length > 0);
  const debia = descuentosIniciales.reduce((s, [, aplicado, monto]) => s + Number(monto) - Number(aplicado), 0) - (antes.cobrado - antes.inicial);
  const neto = VENTA - VENTA * 0.1;
  ok(`${medio}: la venta del agricultor se crea al pagarse, con su 10 % de comisión`, suya && !mas.length && suya.estado === 'pendiente' && suya.concepto === '' && Math.abs(suya.bruto - VENTA) < 0.005 && Math.abs(suya.comision - VENTA * 0.1) < 0.005, { suya, mas });
  ok(`${medio}: lo que debía por recojos (${soles(debia)}) se le descuenta de esa venta`, suya && Math.abs(suya.descuento - Math.min(debia, neto)) < 0.005 && Math.abs(suya.neto - (neto - suya.descuento)) < 0.005
    && Math.abs(cobradoPorRecojos() - antes.cobrado - suya.descuento) < 0.005, { suya, cobrado: cobradoPorRecojos(), antes });
  const [evento, ...otros] = eventosDePagos(pedidoId, 'pago_confirmado');
  ok(`${medio}: un solo pago_confirmado, y dice que sale del almacén`, evento && !otros.length && evento.origen === 'almacen', { evento, otros: otros.length });
  ok(`${medio}: se descuentan ${KILOS} kg del almacén`, enElStock() === antes.stock - KILOS, { antes: antes.stock, ahora: enElStock() });
  const avisos = await hastaQue(() => avisosDe(pedidoId), (x) => x?.some((n) => n.tipo === 'pago_confirmado'));
  ok(`${medio}: el comprador recibe su aviso de pago`, avisos.some((n) => n.tipo === 'pago_confirmado' && n.mensaje.includes(`Recibimos tu pago de ${soles(total)}`)), avisos.map((n) => n.mensaje));
  const propuesta = await hastaQue(async () => (await repartidor.api('/transporte/envios/propuestas')).find((x) => x.pedido_id === pedidoId), Boolean, { segundos: 40, cada: 1200 });
  ok(`${medio}: el envío se le propone a qa-repartidor`, Boolean(propuesta));
  return propuesta;
}
const comoEstaba = () => ({ stock: enElStock(), cobrado: cobradoPorRecojos(), inicial: descuentosIniciales.reduce((s, [, aplicado]) => s + Number(aplicado), 0) });

// "Pedidos sin entregar" → Cancelar y devolver. Devuelve el aviso que ve el admin.
async function cancelarComoAdmin(pa, pedidoId, motivo, mensaje) {
  await pa.goto(`${BASE}/admin/sin-entregar`, { waitUntil: 'domcontentloaded' });
  const tarjeta = pa.locator(`.sin-entregar-card[data-pedido-id="${pedidoId}"]`);
  await tarjeta.waitFor({ timeout: 30000 });
  await tarjeta.locator('.btn-sin-entregar-cancelar').click();
  const comoSeDevuelve = await texto(tarjeta.locator('.sin-entregar-confirmar p').first());
  await tarjeta.locator('textarea[name="motivo"]').fill(motivo);
  await tarjeta.locator('.sin-entregar-confirmar button[type=submit]').click();
  await toast(pa, mensaje);
  return comoSeDevuelve;
}

async function revisarCancelado(medio, pedidoId, antes) {
  ok(`${medio}: la ganancia del agricultor se anula y vuelve lo descontado por recojos`, ganancias(pedidoId, 'productor').every((g) => g.estado === 'anulada') && Math.abs(cobradoPorRecojos() - antes.cobrado) < 0.005,
    { ganancias: ganancias(pedidoId, 'productor'), cobrado: cobradoPorRecojos(), antes: antes.cobrado });
  const stock = await hastaQue(async () => enElStock(), (x) => x === antes.stock, { segundos: 15 });
  ok(`${medio}: los ${KILOS} kg vuelven al almacén`, stock === antes.stock, { antes: antes.stock, ahora: stock });
}

async function todo() {
  // ================= 1. Yape, y la entrega
  let antes = comoEstaba();
  const yape = await comprar('yape');
  console.log('   DATO: Yape', yape.pedidoId, '·', yape.confirmacion.slice(0, 90));
  const propuesta = await revisarPagado('yape', yape, antes);
  ok('yape: la del repartidor todavía no existe', ganancias(yape.pedidoId, 'repartidor').length === 0);
  const pr = await conSesion(repartidor, 'QA Repartidor', env.QA_REPARTIDOR_EMAIL);
  await pr.goto(`${BASE}/repartidor`, { waitUntil: 'domcontentloaded' });
  await pr.locator('.propuesta-card', { hasText: propuesta.id.slice(0, 8) }).locator('.btn-aceptar-propuesta').click({ timeout: 30000 });
  await toast(pr, 'Envío aceptado');
  const envio = pr.locator('#envios-list .pedido-card', { hasText: propuesta.id.slice(0, 8) });
  await envio.locator('.btn-actualizar-envio').click({ timeout: 20000 });
  await toast(pr, 'Listo: el envío está «En camino»');
  await pr.locator('.ubicacion-chip.ubicacion-ok').waitFor({ timeout: 20000 }).catch(() => {});
  await yape.p.goto(`${BASE}/comprador/pedidos`, { waitUntil: 'domcontentloaded' });
  const codigo = yape.p.locator(`.pedido-card[data-pedido-id="${yape.pedidoId}"] .mp-pin-digitos`);
  await codigo.waitFor({ timeout: 30000 });
  await envio.locator('.btn-abrir-entrega').click();
  const entrega = envio.locator('.form-confirmar-entrega');
  await entrega.locator('input[name="pin"]').fill((await codigo.getAttribute('aria-label')).replace(/\D/g, ''));
  await entrega.locator('.foto-entrega-input').setInputFiles(await fotoDePrueba(pr, 'entrega-qa.jpg', '#e0c060'));
  await entrega.locator('.foto-entrega[data-estado="lista"]').waitFor();
  await entrega.locator('button[type=submit]').click();
  await toast(pr, 'Entrega confirmada');
  const [delRepartidor, ...repetidas] = await hastaQue(async () => ganancias(yape.pedidoId, 'repartidor'), (x) => x.length > 0);
  const costoEnvio = yape.total - VENTA;
  ok(`yape: al entregar, el repartidor gana su envío (${soles(costoEnvio)} menos el 10 %)`, delRepartidor && !repetidas.length && Math.abs(delRepartidor.bruto - costoEnvio) < 0.005 && Math.abs(delRepartidor.neto - costoEnvio * 0.9) < 0.005 && delRepartidor.estado === 'pendiente', { delRepartidor, repetidas });
  ok('yape: entregarlo no le crea otra venta al agricultor', ganancias(yape.pedidoId, 'productor').length === 1);
  ok('yape: queda anotado como entregado', (await hastaQue(async () => sqlEnLaBase('pagos', `select estado from entregas_pedido where pedido_id='${yape.pedidoId}';`), (x) => x.length > 0))[0] === 'entregado');
  await pr.context().close();

  // ================= 2. Tarjeta, y la cancela el admin: devuelve Culqi
  antes = comoEstaba();
  const tarjeta = await comprar('tarjeta');
  console.log('   DATO: tarjeta', tarjeta.pedidoId, '·', tarjeta.confirmacion.slice(0, 90));
  await revisarPagado('tarjeta', tarjeta, antes);
  // Este admin también compró alguna vez desde este navegador: igual tiene que ver los avisos de su rol.
  const pa = await conSesion(admin, 'Admin', env.QA_ADMIN_EMAIL, { recordar: '00000000-0000-4000-8000-000000000000' });
  await cancelarComoAdmin(pa, tarjeta.pedidoId, 'Prueba QA: pago con tarjeta', `se devolvieron ${soles(tarjeta.total)} y el comprador ya tiene el aviso`);
  const devueltoPorCulqi = await pagoDe(tarjeta.pedidoId);
  ok('tarjeta: Culqi devolvió todo y nada queda a mano', devueltoPorCulqi.estado === 'reembolsado' && Number(devueltoPorCulqi.monto_reembolsado) === tarjeta.total && !Number(devueltoPorCulqi.reembolso_manual), devueltoPorCulqi);
  ok('tarjeta: no hay aviso de devolución por hacer', eventosDePagos(tarjeta.pedidoId, 'pago_reembolsado').length === 1 && eventosDePagos(tarjeta.pedidoId, 'devolucion_a_mano').length === 0);
  await revisarCancelado('tarjeta', tarjeta.pedidoId, antes);

  // ================= 3. Transferencia: el admin la aprueba y después cancela el pedido
  antes = comoEstaba();
  const transferencia = await comprar('transferencia');
  console.log('   DATO: transferencia', transferencia.pedidoId, '·', transferencia.confirmacion.slice(0, 90));
  ok('transferencia: queda en revisión y todavía no hay ganancia', (await pagoDe(transferencia.pedidoId)).estado === 'en_revision' && ganancias(transferencia.pedidoId, 'productor').length === 0);
  await pa.goto(`${BASE}/admin/transferencias`, { waitUntil: 'domcontentloaded' });
  const porAprobar = pa.locator(`.transferencia-card[data-pedido-id="${transferencia.pedidoId}"]`);
  await porAprobar.waitFor({ timeout: 30000 });
  ok('transferencia: el admin ve la operación', await contiene(porAprobar, transferencia.operacion));
  await porAprobar.locator('.btn-aprobar-transferencia').click();
  await porAprobar.locator('.btn-confirmar-aprobacion').click();
  await toast(pa, 'Transferencia aprobada');
  await revisarPagado('transferencia', transferencia, antes);
  const explicacion = await cancelarComoAdmin(pa, transferencia.pedidoId, 'Prueba QA: pago por transferencia', `Falta que devuelvas ${soles(transferencia.total)} por transferencia al comprador: queda en «Devoluciones por hacer», en Transferencias`);
  ok('transferencia: antes de cancelar se le dice que lo devuelve él', explicacion.includes('lo devuelves tú a la misma cuenta del comprador (queda en «devoluciones por hacer», en transferencias)'), explicacion);
  const devueltoAMano = await pagoDe(transferencia.pedidoId);
  ok('transferencia: todo queda por devolver a mano', devueltoAMano.estado === 'reembolsado' && !Number(devueltoAMano.monto_reembolsado) && Number(devueltoAMano.reembolso_manual) === transferencia.total, devueltoAMano);
  await revisarCancelado('transferencia', transferencia.pedidoId, antes);

  // El aviso de los admins, con todo lo que necesitan
  const corto = transferencia.pedidoId.slice(0, 8);
  await hastaQue(async () => (await admin.api('/notificaciones/notificaciones')).find((n) => n.tipo === 'devolucion_a_mano' && n.pedido_id === transferencia.pedidoId), Boolean);
  await pa.goto(`${BASE}/notificaciones`, { waitUntil: 'domcontentloaded' });
  const aviso = pa.locator('.notif-card', { hasText: `pedido #${corto}` });
  await aviso.first().waitFor({ timeout: 20000 });
  ok('admin: un solo aviso "Devolución por hacer", con el monto, la operación y el motivo', (await aviso.count()) === 1 && (await contiene(aviso.locator('.notif-titulo'), 'Devolución por hacer'))
    && (await contiene(aviso, `Falta devolver ${soles(transferencia.total)} por transferencia`)) && (await contiene(aviso, transferencia.operacion)) && (await contiene(aviso, 'Prueba QA: pago por transferencia')), await texto(aviso.first()));
  const irADevolver = aviso.first().locator('.notif-accion');
  ok('admin: el aviso lleva a "Devoluciones por hacer" y no a "Mis pedidos", que es del comprador', (await irADevolver.count()) === 1 && (await contiene(irADevolver, 'Ver devoluciones por hacer')) && (await contiene(aviso.locator('.notif-chip'), `Pedido #${corto}`)));
  await captura(pa, 'aviso_admin', aviso.first());

  // Lo que ve el comprador
  const pc = await conSesion(comprador, 'QA Comprador', env.QA_EMAIL);
  await hastaQue(() => avisosDe(transferencia.pedidoId), (x) => x?.some((n) => n.tipo === 'pago_reembolsado'));
  await pc.goto(`${BASE}/notificaciones`, { waitUntil: 'domcontentloaded' });
  const suyo = pc.locator('.notif-card', { hasText: 'Prueba QA: pago por transferencia' });
  await suyo.first().waitFor({ timeout: 20000 });
  ok('comprador: se le dice que vuelve por transferencia, a mano y a la misma cuenta', (await suyo.count()) === 1 && (await contiene(suyo.locator('.notif-titulo'), 'Pedido cancelado: devolución de tu dinero'))
    && (await contiene(suyo, `Los ${soles(transferencia.total)} que pagaste por transferencia te los devolvemos también por transferencia, a la misma cuenta. Lo hacemos a mano y puede tardar unos días.`)), await texto(suyo.first()));
  ok('comprador: el de la tarjeta dice que ya se lo devolvieron', await contiene(pc.locator('.notif-card', { hasText: 'Prueba QA: pago con tarjeta' }), `Te devolvimos ${soles(tarjeta.total)} al medio con que pagaste`));
  ok('comprador: no ve el aviso de los admins', (await pc.locator('.notif-card', { hasText: 'Devolución por hacer' }).count()) === 0);
  await captura(pc, 'aviso_comprador', suyo.first());
  await pc.goto(`${BASE}/comprador/pedidos`, { waitUntil: 'domcontentloaded' });
  const enMisPedidos = (id) => pc.locator(`.pedido-card[data-pedido-id="${id}"]`);
  await enMisPedidos(transferencia.pedidoId).waitFor({ timeout: 30000 });
  await pc.waitForTimeout(1200);
  ok('Mis pedidos: "Cancelado · devolución", y explica cómo vuelve el dinero', (await contiene(enMisPedidos(transferencia.pedidoId).locator('.pill-estado').first(), 'Cancelado · devolución'))
    && (await contiene(enMisPedidos(transferencia.pedidoId).locator('.mp-alerta'), 'te los devolvemos también por transferencia')), await texto(enMisPedidos(transferencia.pedidoId)));
  ok('Mis pedidos: el de la tarjeta sigue diciendo "Cancelado · dinero devuelto"', await contiene(enMisPedidos(tarjeta.pedidoId).locator('.pill-estado').first(), 'Cancelado · dinero devuelto'));
  await captura(pc, 'mis_pedidos', enMisPedidos(transferencia.pedidoId));
  await pc.setViewportSize({ width: 360, height: 800 });
  await pc.waitForTimeout(400);
  const cortadas = await pc.$$eval('.mp-card', (tarjetas) => tarjetas.filter((t) => {
    const etiqueta = t.querySelector('.pill-estado').getBoundingClientRect();
    return etiqueta.left < t.getBoundingClientRect().left || etiqueta.right > t.getBoundingClientRect().right;
  }).length);
  ok('Mis pedidos en un celular de 360: ninguna etiqueta de estado se sale de su tarjeta', cortadas === 0, cortadas);
  await pc.setViewportSize({ width: 1280, height: 900 });

  // El admin hace la transferencia desde su banco y la anota, llegando desde el aviso
  await irADevolver.click();
  const porDevolver = pa.locator(`.devolucion-card[data-pedido-id="${transferencia.pedidoId}"]`);
  await porDevolver.waitFor({ timeout: 30000 });
  ok('devolución: el admin ve cuánto, con qué operación pagó y a quién llamar', (await contiene(porDevolver, soles(transferencia.total))) && (await contiene(porDevolver, transferencia.operacion))
    && (await contiene(porDevolver, 'Por devolver')) && (await porDevolver.locator('a[href="tel:912345678"]').count()) === 1, await texto(porDevolver));
  await captura(pa, 'devolucion_admin', porDevolver);
  await porDevolver.locator('.btn-devolucion-hecha').click();
  await porDevolver.locator('.btn-devolucion-anotar').click();
  ok('devolución: sin el número de operación no se anota', (await contiene(porDevolver.locator('.form-entrega-mensaje.error'), 'Escribe el número de operación')) && !(await pagoDe(transferencia.pedidoId)).devolucion_fecha);
  const operacionDev = `DEV-${transferencia.operacion}`;
  await porDevolver.locator('input[name=numero_operacion]').fill(operacionDev);
  await porDevolver.locator('.btn-devolucion-anotar').click();
  await toast(pa, `Devolución de ${soles(transferencia.total)} anotada`);
  await porDevolver.waitFor({ state: 'detached', timeout: 15000 });
  ok('devolución: pasa a "Devoluciones ya hechas", con su operación', await contiene(pa.locator(`#devoluciones-hechas tr[data-pedido-id="${transferencia.pedidoId}"]`), operacionDev));
  await hastaQue(() => avisosDe(transferencia.pedidoId), (x) => x?.some((n) => n.tipo === 'devolucion_hecha'));
  const deLaHecha = (await avisosDe(transferencia.pedidoId)).filter((n) => n.tipo === 'devolucion_hecha');
  ok('comprador: un solo aviso de que ya se la devolvieron, con la operación', deLaHecha.length === 1 && deLaHecha[0].mensaje.includes(`Ya te devolvimos ${soles(transferencia.total)} por transferencia`) && deLaHecha[0].mensaje.includes(operacionDev), deLaHecha);
  await pc.goto(`${BASE}/comprador/pedidos`, { waitUntil: 'domcontentloaded' });
  await enMisPedidos(transferencia.pedidoId).waitFor({ timeout: 30000 });
  await pc.waitForTimeout(1200);
  ok('Mis pedidos: ahora sí "Cancelado · dinero devuelto", con la operación', (await contiene(enMisPedidos(transferencia.pedidoId).locator('.pill-estado').first(), 'Cancelado · dinero devuelto'))
    && (await contiene(enMisPedidos(transferencia.pedidoId).locator('.mp-alerta'), operacionDev)), await texto(enMisPedidos(transferencia.pedidoId)));

  // Esperado: recién creado el pedido, su pago y su envío todavía no existen (los crean Pagos y Transporte al enterarse).
  const inesperados = errores.flat().filter((e) => !/404 .*\/api\/(transporte\/envios|pagos\/pagos)\/[0-9a-f-]+\)$/.test(e));
  ok('sin errores de página', inesperados.length === 0, inesperados);
}

// ---- Dejar todo como estaba
function limpiar() {
  if (!pedidos.length) return;
  const ids = pedidos.map((id) => `'${id}'`).join(',');
  const enTexto = `cuerpo like any (array[${pedidos.map((id) => `'%${id}%'`).join(',')}])`;
  const vendidos = Number(sqlEnLaBase('pagos', `select count(*) from pagos where pedido_id in (${ids}) and estado not in ('reembolsado', 'rechazado', 'cancelado');`)[0]);
  const constancias = sqlEnLaBase('pagos', `select constancia_objeto from pagos where pedido_id in (${ids}) and constancia_objeto is not null;`).map((o) => `pagos-constancias/${o}`);
  const fotos = sqlEnLaBase('transporte', `select foto_entrega_url from envios where pedido_id in (${ids}) and foto_entrega_url is not null;`).map((u) => u.replace(/^https?:\/\/[^/]+\//, ''));
  sqlEnLaBase('transporte', `begin; delete from envio_rechazos where envio_id in (select id from envios where pedido_id in (${ids})); delete from envios where pedido_id in (${ids}); delete from eventos_salientes where ${enTexto};
    update repartidores r set estado_disponibilidad = 'disponible' where r.estado_disponibilidad = 'ocupado'
      and r.id in (${repartidoresIniciales.filter((r) => r.endsWith('|disponible')).map((r) => `'${r.split('|')[0]}'`).join(',')})
      and not exists (select 1 from envios e where e.repartidor_id = r.id and e.estado not in ('entregado', 'cancelado'))
      and not exists (select 1 from recojos c where c.repartidor_id = r.id and c.estado not in ('completado', 'cancelado')); commit;`);
  sqlEnLaBase('pagos', `begin; delete from liquidaciones where pedido_id in (${ids}); delete from intentos_pago where pedido_id in (${ids}); delete from extensiones_plazo where pago_id in (select id from pagos where pedido_id in (${ids}));
    delete from entregas_pedido where pedido_id in (${ids}); delete from devoluciones_stock where pedido_id in (${ids}); delete from eventos_salientes where ${enTexto}; delete from pagos where pedido_id in (${ids});
    ${descuentosIniciales.map(([id, aplicado]) => `update descuentos_productor set aplicado = ${aplicado} where id = '${id}';`).join(' ')} commit;`);
  // El bloque de la entrega es el último de la cadena del producto: quitarlo la deja como estaba. Uno del medio no se toca.
  sqlEnLaBase('certificacion', `begin; delete from certificados_pedido where pedido_id in (${ids});
    delete from bloques b where b.producto_id = '${producto.id}' and b.evento = 'verificado_punto_venta' and b.datos = any (array[${pedidos.map((id) => `'pedido ${id} entregado'`).join(',')}])
      and b.indice = (select max(indice) from bloques where producto_id = b.producto_id); commit;`);
  sqlEnLaBase('notificaciones', `delete from notificaciones where pedido_id in (${ids});`);
  sqlEnLaBase('pedidos', `begin; delete from pedido_items where pedido_id in (${ids}); delete from eventos_salientes where ${enTexto}; delete from pedidos where id in (${ids}); commit;`);
  if (vendidos) sqlEnLaBase('productos', `update productos set stock = stock + ${vendidos * KILOS} where id = '${producto.id}';`);
  const objetos = [...constancias, ...fotos];
  if (objetos.length) {
    execFileSync('kubectl', ['--context', process.env.CONTEXTO || 'docker-desktop', 'exec', 'deploy/minio', '--', 'sh', '-c',
      `mc alias set qa http://localhost:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null; for o in "$@"; do mc rm "qa/$o"; done; mc alias rm qa >/dev/null`, 'sh', ...objetos], { stdio: ['ignore', 'ignore', 'inherit'] });
  }
  const quedan = [['pagos', 'pagos', 'pedido_id'], ['pagos', 'liquidaciones', 'pedido_id'], ['pedidos', 'pedidos', 'id'], ['transporte', 'envios', 'pedido_id'], ['notificaciones', 'notificaciones', 'pedido_id'], ['certificacion', 'certificados_pedido', 'pedido_id']]
    .map(([base, tabla, columna]) => Number(sqlEnLaBase(base, `select count(*) from ${tabla} where ${columna} in (${ids});`)[0])).reduce((s, n) => s + n, 0);
  ok('limpieza: no queda nada de los pedidos de prueba', quedan === 0, quedan);
  ok('limpieza: los repartidores quedan como estaban', JSON.stringify(repartidores()) === JSON.stringify(repartidoresIniciales), repartidores());
  ok('limpieza: el stock y los descuentos quedan como estaban', enElStock() === stockInicial && JSON.stringify(descuentosDelAgricultor()) === JSON.stringify(descuentosIniciales), { stock: [stockInicial, enElStock()], descuentos: descuentosDelAgricultor() });
}

try {
  await todo();
} catch (error) {
  const pendientes = sinRespuesta.flatMap((leer) => leer());
  ok('la prueba llegó hasta el final', false, String(error.stack || error).slice(0, 380));
  console.log(`   Sin respuesta: ${pendientes.join(' · ') || 'ninguna petición'}`);
  if (process.env.CAPTURAS) for (const [i, p] of b.contexts().flatMap((c) => c.pages()).entries()) await p.screenshot({ path: `${process.env.CAPTURAS}/fallo_${i}.png` }).catch(() => {});
} finally {
  await b.close();
  limpiar();
  cerrar();
}
