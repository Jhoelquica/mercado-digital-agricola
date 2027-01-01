// Lo que el agricultor de prueba (agricultor01) manda al almacén y el pedido grande que lleva él mismo, por las pantallas de
// React y contra el clúster local, con una cosecha propia que se borra al final. Las cantidades de aquí son con un camión de
// 3000 kg como el vehículo más grande registrado; se calculan, así que valen con otro.
//   1. Publica 3500 kg y, antes de decir cómo llegan, ya no manda nada: vuelve a sus borradores y se entera quien los reservó.
//   2. Los publica otra vez. Ningún vehículo los carga: el admin contrata un camión, él manda 3200 y el admin acuerda otra vez
//      el flete. Ya recogidos no puede mandar menos, y al llegar no se recibe más de lo que bajó.
//   3. Manda otros 60, que recoge qa-repartidor (antes cambia su moto por un auto de 60 kg). Los baja a 40 y a él le llega el
//      aviso. Esa llegada cierra su recojo y no toca el primero.
//   4. Manda otros 100, que lleva él: saca de ahí lo que le falta para anotar una venta por su cuenta. Después baja otra vez,
//      con la pantalla del admin abierta: no se confirma la llegada con la cantidad de antes. Y al final no manda nada.
//   5. qa-comprador pide 3100 kg y ningún vehículo los carga: los lleva el agricultor, con el código del comprador y una foto,
//      y cobra la venta y el envío.
// Al terminar, también si algo falla, borra lo que creó (la cosecha, su producto y su cadena, los recojos, el pedido, lo que
// ganó cada uno, los avisos y las fotos) y deja a los repartidores y los descuentos del agricultor como estaban.
//   npm run e2e:almacen        ANCHO=390 lo corre con el ancho de un celular; CAPTURAS=<carpeta> guarda capturas.
import { randomUUID } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { chromium } from 'playwright';
import {
  API, BASE, borrarDeMinio, borrarEnElPod, borrarPedidos, contiene, enLista, esperar, fotoDePrueba, hastaQue, iniciarSesionApi, leerEnvQa, losQueNombran, marcador,
  rutaDelRepo, sesionDelFrontend, sqlEnLaBase, texto, textos, vigilarErrores, vigilarPendientes,
} from './comun.mjs';

const ANCHO = Number(process.env.ANCHO) || 1280;
const env = leerEnvQa();
const { ok, cerrar } = marcador();
const [agricultor, comprador, repartidor, admin] = await Promise.all([
  [env.QA_PRODUCTOR_EMAIL, env.QA_PRODUCTOR_PASSWORD], [env.QA_EMAIL, env.QA_PASSWORD], [env.QA_REPARTIDOR_EMAIL, env.QA_REPARTIDOR_PASSWORD], [env.QA_ADMIN_EMAIL, env.QA_ADMIN_PASSWORD],
].map(([email, clave]) => iniciarSesionApi(email, clave)));
const ch01 = (await agricultor.api('/productores/chacras/me')).find((c) => c.codigo === 'CH-01');

// Lo que ninguna pantalla muestra se mira en la base.
const losRepartidores = () => sqlEnLaBase('transporte', 'select id, capacidad_maxima_kg, estado_disponibilidad, tipo_vehiculo from repartidores order by id;');
const losDescuentos = () => sqlEnLaBase('pagos', `select id, aplicado, monto from descuentos_productor where productor_id = '${ch01.productor_id}' order by id;`);
const repartidoresIniciales = losRepartidores();
const descuentosIniciales = losDescuentos();
const suVehiculo = await repartidor.api('/transporte/repartidores/me');
if (suVehiculo.estado_disponibilidad !== 'disponible') throw new Error('qa-repartidor está ocupado: libéralo antes, o el recojo le tocará a otra persona');

const CULTIVO = `Olluco QA ${Date.now().toString().slice(-5)}`; // único: los avisos que lo nombran son los de esta corrida
const PEDIDO = Math.max(...repartidoresIniciales.map((r) => Number(r.split('|')[1]))) + 100; // más de lo que carga cualquiera
const [PRIMERO, PRIMERO_BAJADO] = [PEDIDO + 400, PEDIDO + 100];
const [SEGUNDO, SEGUNDO_BAJADO, TERCERO] = [Number(suVehiculo.capacidad_maxima_kg) + 10, 40, 100];
const COSECHA = PRIMERO + 1500;
const [FLETE, FLETE_NUEVO] = [300, 280];
const EN_EL_ALMACEN = PRIMERO_BAJADO + SEGUNDO_BAJADO;
const kg = (n) => `${n.toLocaleString('es-PE')} kg`;
const soles = (n) => `S/ ${Number(n).toFixed(2)}`;
const FOTO = () => new Blob([readFileSync(rutaDelRepo('frontend/public/static/hero-valle-andino-1600.jpg'))], { type: 'image/jpeg' });
const dia = (masDias) => new Date(Date.now() - 5 * 3600_000 + masDias * 86400_000).toISOString().slice(0, 10); // en Perú

let registro = null; // { id, producto_id, foto_cosecha_url }: lo que creó esta corrida, y lo único que borra
let fotoDelProducto = null;
const pedidos = [];

const b = await chromium.launch({ channel: process.env.CANAL || 'msedge', headless: true });
const errores = [];
const sinRespuesta = [];
async function conSesion(sesion, nombre, email) {
  const c = await b.newContext({
    viewport: { width: ANCHO, height: 900 }, locale: 'es-PE', timezoneId: 'America/Lima', permissions: ['geolocation'], geolocation: { latitude: -13.1588, longitude: -74.2232 },
  });
  await c.addInitScript((s) => localStorage.setItem('agro_sesion', s), sesionDelFrontend(sesion, { nombre, email }));
  const p = await c.newPage();
  errores.push(vigilarErrores(p));
  sinRespuesta.push(vigilarPendientes(p));
  return p;
}
const [A, C, R, V] = await Promise.all([ // el agricultor, el comprador, el repartidor y el admin
  conSesion(agricultor, 'Agricultor', env.QA_PRODUCTOR_EMAIL), conSesion(comprador, 'QA Comprador', env.QA_EMAIL), conSesion(repartidor, 'QA Repartidor', env.QA_REPARTIDOR_EMAIL),
  conSesion(admin, 'Admin', env.QA_ADMIN_EMAIL)]);
const ir = (p, ruta) => p.goto(`${BASE}${ruta}`, { waitUntil: 'domcontentloaded' });
const toast = (p, t) => p.locator('.toast', { hasText: t }).first().waitFor({ timeout: 25000 });
const captura = async (p, nombre, locator) => {
  ok(`${nombre}: sin desborde a lo ancho (${ANCHO} px)`, await p.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
  if (process.env.CAPTURAS) await locator.screenshot({ path: `${process.env.CAPTURAS}/almacen-${nombre}-${ANCHO}.png` });
};
const conCuerpo = (metodo, datos) => ({ method: metodo, conEstado: true, body: datos instanceof FormData ? datos : JSON.stringify(datos) });

// ---- cómo va todo, según los servidores
const suProducto = async () => (await agricultor.api('/productos/productos/mios')).find((x) => x.id === registro.producto_id);
const susRecojos = async () => (await agricultor.api('/transporte/recojos/mios')).filter((r) => r.producto_id === registro.producto_id);
const recojoDe = async (envioId) => (await susRecojos()).find((r) => r.envio_almacen_id === envioId && r.estado !== 'cancelado');
const enCamino = async () => (await suProducto()).fuera.envio_en_camino;
const avisoDe = (quien, tipo) => hastaQue(async () => (await quien.api('/notificaciones/notificaciones')).find((n) => n.tipo === tipo && n.mensaje.includes(CULTIVO)));

// ---- lo que hace cada uno en su pantalla
const llegada = A.locator('.alm-card', { hasText: CULTIVO });
const enTransito = V.locator('.pedido-card', { hasText: CULTIVO });
async function verLlegada() {
  await ir(A, '/productor/productos');
  await llegada.waitFor({ timeout: 30000 });
}
async function verEnTransito() {
  await ir(V, '/admin/transito');
  await enTransito.waitFor({ timeout: 30000 });
}
// Escribe cuánto manda ahora y devuelve lo que la pantalla le dice que va a pasar, sin confirmar todavía.
async function mandarMenos(cantidad) {
  await llegada.locator('.btn-mandar-menos').click();
  await llegada.locator('.mandar-menos input[type=number]').fill(String(cantidad));
  return textos(llegada.locator('.que-pasa li'));
}
const confirmarMandarMenos = async (mensaje) => {
  await llegada.locator('.btn-guardar-mandar-menos').click();
  await toast(A, mensaje);
};
const publicar = async () => {
  const { estado, datos } = await agricultor.api(`/productos/productos/${registro.producto_id}`, conCuerpo('PATCH', { precio: 1, stock: PRIMERO, categoria: 'tuberculo' }));
  if (estado !== 200) throw new Error(`No se pudo completar el borrador: ${JSON.stringify(datos)}`);
  return agricultor.api(`/productos/productos/${registro.producto_id}/publicar`, { method: 'PATCH', conEstado: true });
};
const mandarOtro = async (cantidad) => (await agricultor.api(`/productos/productos/${registro.producto_id}/envios-almacen`, conCuerpo('POST', { cantidad }))).datos.envio; // todavía sin pantalla
async function recibir(cantidad) {
  const formulario = enTransito.locator('.form-llegada');
  const campo = formulario.locator('input[name=cantidad]');
  await campo.fill(String(cantidad + 1));
  ok(`el almacén no puede recibir ${cantidad + 1} kg si bajó a ${cantidad}`, (await contiene(formulario.locator('.form-llegada-ayuda'), `No puede llegar más de lo declarado (${cantidad} kg)`)) && await formulario.locator('.btn-confirmar-llegada').isDisabled(),
    await texto(formulario.locator('.form-llegada-ayuda')));
  await campo.fill(String(cantidad));
  await formulario.locator('.btn-confirmar-llegada').click();
  await toast(V, `Llegada confirmada: ${cantidad} kg`);
}

// ================= la cosecha, con su borrador y su foto (sus pantallas las prueba ya-coseche.mjs)
async function cosechar() {
  const datos = new FormData();
  datos.set('datos', JSON.stringify({ id: randomUUID(), chacra_id: ch01.id, cultivo: CULTIVO, cantidad_cosechada: COSECHA, fecha_cosecha: dia(-3) }));
  datos.set('archivo', FOTO(), 'cosecha.jpg');
  const r = await agricultor.api('/productores/productores/produccion/ya-coseche', conCuerpo('POST', datos));
  if (r.estado !== 200) throw new Error(`No se pudo registrar la cosecha: ${JSON.stringify(r.datos)}`);
  registro = r.datos;
  const imagen = new FormData();
  imagen.set('archivo', FOTO(), 'producto.jpg');
  await agricultor.api(`/productos/productos/${registro.producto_id}/imagenes/subir`, conCuerpo('POST', imagen));
  fotoDelProducto = (await suProducto()).imagen_principal;
}

// ================= 1. Al final no manda nada
async function noMandarNada() {
  ok('publica su cosecha: viaja al almacén', (await publicar()).datos.estado === 'en_transito');
  await comprador.api(`/productos/productos/${registro.producto_id}/reservar`, conCuerpo('POST', { cantidad: 20 }));
  await verLlegada();
  ok('la ve entre las que tiene por llevar', await contiene(llegada, `Declaraste ${kg(PRIMERO)}`), await texto(llegada));
  const pasa = await mandarMenos(0);
  ok('antes de confirmar: vuelve a sus borradores, y a quien la reservó se le avisa', pasa.some((t) => t.includes('vuelve a tus borradores')) && pasa.includes('una persona lo reservó: le avisamos que por ahora no llega.'), pasa);
  await confirmarMandarMenos('Está otra vez en tus borradores');
  await llegada.waitFor({ state: 'detached', timeout: 15000 });
  ok('es un borrador y quien compra ya no lo ve', (await suProducto()).estado === 'borrador' && (await fetch(`${API}/productos/productos/${registro.producto_id}`)).status === 404);
  const aviso = await avisoDe(comprador, 'reserva_sin_envio');
  ok('al comprador le llega que por ahora no lo mandan, y que su reserva sigue', aviso?.mensaje.includes('Tu reserva sigue'), aviso);
}

// ================= 2. Un transporte contratado, y el flete acordado otra vez
async function conTransporteContratado() {
  ok('la publica otra vez', (await publicar()).datos.estado === 'en_transito');
  const envio = await enCamino();
  await verLlegada();
  await llegada.locator('input[value="repartidor"]').check();
  await llegada.locator('.alm-cotizacion-total').waitFor({ timeout: 20000 });
  ok('pide que la recojan: ningún vehículo la carga', await contiene(llegada.locator('.alm-cotizacion-aviso'), `Ningún vehículo registrado carga ${kg(PRIMERO)}`));
  await llegada.locator('input[name="referencia"]').fill('Prueba QA: pasando el puente');
  await llegada.locator('input[name="telefono"]').fill('987654321');
  await llegada.locator('.btn-pedir-recojo').click();
  await toast(A, 'avisamos al administrador para que consiga un camión');

  await verEnTransito();
  await enTransito.locator('.btn-abrir-transporte').click();
  for (const [campo, valor] of Object.entries({ nombre: 'Conductor QA', telefono: '987654321', placa: 'QAA-123', capacidadKg: PRIMERO, fecha: `${dia(1)}T08:00`, flete: FLETE })) {
    await enTransito.locator(`.form-transporte input[name=${campo}]`).fill(String(valor));
  }
  await enTransito.locator('.form-transporte button[type=submit]').click();
  await toast(V, 'Transporte asignado');

  await verLlegada();
  ok('el agricultor ve quién va y el flete', (await contiene(llegada, 'Conductor QA pasa a recogerla')) && await contiene(llegada, `Flete acordado: ${soles(FLETE)}`), await texto(llegada));
  const pasa = await mandarMenos(PRIMERO_BAJADO);
  ok('manda menos: el flete se acuerda otra vez', pasa.includes('le avisamos al administrador para que acuerde otra vez el flete con conductor qa.'), pasa);
  await captura(A, 'mandar-menos', llegada);
  await confirmarMandarMenos(`Listo: ahora mandas ${kg(PRIMERO_BAJADO)}`);
  await llegada.getByText('Ahora mandas').waitFor({ timeout: 10000 });
  ok('la tarjeta dice cuánto manda ahora y cuánto antes', await contiene(llegada, `Ahora mandas ${kg(PRIMERO_BAJADO)} (antes, ${kg(PRIMERO)})`), await texto(llegada));
  ok('Productos y Transporte dicen lo mismo', (await enCamino()).cantidad === PRIMERO_BAJADO && (await recojoDe(envio.id)).cantidad === PRIMERO_BAJADO);
  const aviso = await avisoDe(admin, 'recojo_bajado_contratado');
  ok('a los admins les llega el aviso, con el flete y a quién llamar', aviso?.mensaje.includes(`Acuerda de nuevo el flete (${soles(FLETE)}) con Conductor QA`), aviso);

  await verEnTransito();
  ok('el admin ve cuánto bajó, y que falta acordar el flete', (await contiene(enTransito, `el agricultor bajó lo que manda de ${kg(PRIMERO)} a ${kg(PRIMERO_BAJADO)}`)) && await contiene(enTransito, `Acuerda otra vez el flete: los ${soles(FLETE)}`), await texto(enTransito));
  await captura(V, 'flete-por-acordar', enTransito);
  await enTransito.locator('.btn-abrir-transporte').click();
  await enTransito.locator('.form-transporte input[name=flete]').fill(String(FLETE_NUEVO));
  await enTransito.locator('.form-transporte button[type=submit]').click();
  await toast(V, 'Anotado: le avisamos al agricultor cómo quedó');
  await enTransito.getByText(`Flete de ${soles(FLETE_NUEVO)}`).waitFor({ timeout: 15000 });
  ok('anotado: ya no se lo pide', !(await contiene(enTransito, 'Acuerda otra vez el flete')));
  await enTransito.locator('.btn-recogido-contratado').click();
  await toast(V, 'le avisamos al agricultor que ya recogieron su cosecha');

  await verLlegada();
  ok('ya recogida, no puede mandar menos', (await contiene(llegada, 'Ya la recogieron')) && (await llegada.locator('.btn-mandar-menos').count()) === 0, await texto(llegada));
  const tarde = await agricultor.api(`/transporte/recojos/${(await recojoDe(envio.id)).id}/bajar`, conCuerpo('POST', { cantidad: 10 }));
  ok('tampoco si se lo pide al servidor: 409', tarde.estado === 409 && tarde.datos.detail.includes('Ya recogieron tu cosecha'), tarde);
  await verEnTransito();
  await recibir(PRIMERO_BAJADO);
  const producto = await suProducto();
  ok('llega y se vende', producto.estado === 'disponible' && Number(producto.stock) === PRIMERO_BAJADO, producto);
  const recojo = await hastaQue(() => recojoDe(envio.id), (r) => r.estado === 'completado');
  ok('su recojo termina, con el flete nuevo', recojo.estado === 'completado' && Number(recojo.costo) === FLETE_NUEVO, recojo);
  return recojo;
}

// ================= 3. Otro envío, con un repartidor
async function cambiarVehiculo(tipo, capacidad) {
  await ir(R, '/repartidor/vehiculo');
  await R.locator('.btn-editar-vehiculo').click();
  await R.locator('#form-vehiculo select[name="tipo_vehiculo"]').selectOption(tipo);
  const campo = R.locator('#form-vehiculo input[name="capacidad_maxima_kg"]');
  await campo.fill('0');
  await R.locator('#form-vehiculo button[type=submit]').click();
  const error = await texto(R.locator('#form-vehiculo .form-entrega-mensaje'));
  await campo.fill(String(capacidad));
  await R.locator('#form-vehiculo button[type=submit]').click();
  await toast(R, 'Vehículo actualizado');
  return error;
}

async function conRepartidor(primerRecojo) {
  const error = await cambiarVehiculo('auto', SEGUNDO);
  const suyo = await repartidor.api('/transporte/repartidores/me');
  ok('qa-repartidor cambia de vehículo (0 kg no vale)', error.includes('de 1 a 40 000 kg') && suyo.tipo_vehiculo === 'auto' && Number(suyo.capacidad_maxima_kg) === SEGUNDO, { error, suyo });
  const envio = await mandarOtro(SEGUNDO);
  const pedido = await agricultor.api('/transporte/recojos', conCuerpo('POST', {
    producto_id: registro.producto_id, modalidad: 'repartidor', latitud: Number(ch01.ubicacion_latitud), longitud: Number(ch01.ubicacion_longitud), telefono: '987654321', referencia: 'Prueba QA' }));
  ok(`manda otros ${SEGUNDO} kg: es otro recojo, con su propio envío`, pedido.estado === 200 && pedido.datos.id !== primerRecojo.id && pedido.datos.envio_almacen_id === envio.id && Number(pedido.datos.cantidad) === SEGUNDO, pedido);
  const tarjeta = R.locator(`.recojo-card[data-recojo-id="${pedido.datos.id}"]`);
  const accion = async (nombre, mensaje) => {
    await tarjeta.locator(`.btn-recojo-accion[data-accion="${nombre}"]`).click({ timeout: 20000 });
    await toast(R, mensaje);
  };
  await ir(R, '/repartidor/recojos');
  await tarjeta.waitFor({ timeout: 20000 });
  ok('la propuesta dice a qué distancia queda, cuánto pesa y dónde es', (await contiene(tarjeta, 'Del almacén')) && (await contiene(tarjeta, `${SEGUNDO} kg`)) && await contiene(tarjeta, 'Prueba QA'), await texto(tarjeta));
  await accion('aceptar', 'Recojo aceptado');

  await verLlegada();
  const pasa = await mandarMenos(SEGUNDO_BAJADO);
  ok('manda menos: el recojo le cuesta según lo que pese, y se le avisa al repartidor', pasa.includes('pesa menos: el costo del recojo se calcula otra vez.') && pasa.includes('le avisamos al repartidor cuánto va a cargar.'), pasa);
  await confirmarMandarMenos(`Listo: ahora mandas ${kg(SEGUNDO_BAJADO)}`);
  const ahora = await recojoDe(envio.id);
  ok('sigue siendo del mismo repartidor, y cuesta menos', ahora.estado === 'asignado' && Number(ahora.peso_kg) === SEGUNDO_BAJADO && Number(ahora.costo) < Number(pedido.datos.costo), ahora);
  await avisoDe(repartidor, 'recojo_bajado');
  await ir(R, '/notificaciones');
  const aviso = R.locator('.notif-card', { hasText: CULTIVO }).first();
  await aviso.waitFor({ timeout: 20000 });
  ok('al repartidor le llega cuánto va a cargar', await contiene(aviso, `ahora son ${SEGUNDO_BAJADO} kg`) && await contiene(aviso, `no ${SEGUNDO} kg`), await texto(aviso));
  await captura(R, 'aviso-repartidor', aviso);
  await ir(R, '/repartidor/recojos');
  await tarjeta.waitFor({ timeout: 20000 });
  ok('y su tarjeta dice lo que pesa ahora, y a quién llamar', (await contiene(tarjeta, `${SEGUNDO_BAJADO} kg`)) && !(await contiene(tarjeta, `${SEGUNDO} kg`)) && (await tarjeta.locator('a[href="tel:987654321"]').count()) === 1, await texto(tarjeta));
  await accion('recogido', 'Listo: ahora llévala al almacén.');
  const tarde = await agricultor.api(`/transporte/recojos/${ahora.id}/bajar`, conCuerpo('POST', { cantidad: 10 }));
  ok('ya recogido no puede bajar más: 409', tarde.estado === 409, tarde);
  await accion('en-almacen', 'lo que ganas se registra cuando el almacén la pese');
  await verLlegada();
  ok('el agricultor ve que ya está en el almacén', await contiene(llegada.locator('.alm-pasos li.actual'), 'En el almacén, por pesar'));

  await verEnTransito();
  ok('el admin ve que la dejaron, y que se suma a lo que ya se vende', (await contiene(enTransito, 'la dejó en el almacén: pésala y confirma la llegada')) && await contiene(enTransito, 'Ya se vende en el almacén: lo que llegue se suma a su stock.'), await texto(enTransito));
  await recibir(SEGUNDO_BAJADO);
  ok('y se suma', Number((await suProducto()).stock) === EN_EL_ALMACEN);
  const recojo = await hastaQue(() => recojoDe(envio.id), (r) => r.estado === 'completado');
  const elPrimero = (await susRecojos()).find((r) => r.id === primerRecojo.id);
  ok('esa llegada termina su recojo y no toca el primero', recojo.estado === 'completado' && JSON.stringify(elPrimero) === JSON.stringify(primerRecojo), { recojo, elPrimero, primerRecojo });
  const [ganado] = await hastaQue(() => sqlEnLaBase('pagos', `select monto_bruto, monto_neto from liquidaciones where pedido_id = '${recojo.id}' and concepto = 'recojo';`), (x) => x.length > 0);
  ok('el repartidor gana su recojo menos el 10 %', ganado === `${Number(recojo.costo).toFixed(2)}|${(recojo.costo * 0.9).toFixed(2)}`, { ganado, costo: recojo.costo });
  return recojo;
}

// ================= 4. Otro, que lleva él: vende una parte por su cuenta y al final no manda nada
async function loLlevaEl() {
  const envio = await mandarOtro(TERCERO);
  await verLlegada();
  await llegada.locator('input[value="productor"]').check();
  await llegada.locator('[data-detalle="productor"] button[type=submit]').click();
  await toast(A, 'Listo: el almacén te espera ese día.');
  const queda = COSECHA - EN_EL_ALMACEN - TERCERO;
  const [saca, vende] = [70, queda + 70];
  const suTarjeta = A.locator('#mis-productos-grid .productor-card', { hasText: CULTIVO });
  await suTarjeta.locator('.btn-toggle-fuera').click();
  await suTarjeta.locator('.btn-anotar-venta').click({ timeout: 15000 });
  const formulario = suTarjeta.locator('.fuera-form');
  await formulario.locator('input[type=number]').first().fill(String(vende));
  const sacar = formulario.locator('.sacar-envio');
  ok(`vendió ${kg(vende)} y le quedan ${kg(queda)}: puede sacar lo que falta del envío`, (await contiene(sacar, `Sacar ${kg(saca)} de lo que mandas al almacén`)) && await contiene(sacar, `Mandarías ${kg(TERCERO - saca)} en vez de ${kg(TERCERO)}`), await texto(formulario));
  await formulario.locator('button[type=submit]').click();
  ok('no lo saca sin que lo marque', await contiene(sacar, 'Marca la casilla para sacar lo que falta') && (await enCamino()).cantidad === TERCERO);
  await sacar.locator('input[type=checkbox]').check();
  await captura(A, 'sacar-del-envio', formulario);
  await formulario.locator('button[type=submit]').click();
  await toast(A, `Venta anotada: ${kg(vende)} vendidos por tu cuenta. Ahora mandas ${kg(TERCERO - saca)} al almacén`);
  await llegada.getByText('Ahora mandas').waitFor({ timeout: 10000 });
  const { fuera } = await suProducto();
  ok('queda vendido por su cuenta, y manda menos', fuera.vendido === vende && fuera.disponible === 0 && fuera.envio_en_camino.cantidad === TERCERO - saca, fuera);
  await verEnTransito();
  ok('el admin ve que lo trae el agricultor, y cuánto', (await contiene(enTransito, 'La trae el agricultor')) && await contiene(enTransito, `de ${kg(TERCERO)} a ${kg(TERCERO - saca)}`), await texto(enTransito));

  // El admin tiene esa cantidad a la vista cuando él vuelve a bajarla: con la de antes, la diferencia quedaría como merma.
  const [antes, ahora] = [TERCERO - saca, TERCERO - saca - 10];
  await mandarMenos(ahora);
  await confirmarMandarMenos(`Listo: ahora mandas ${kg(ahora)}`);
  const aLaVista = enTransito.locator('.form-llegada');
  ok('el admin sigue viendo la cantidad de antes', (await aLaVista.getAttribute('data-declarada')) === String(antes) && (await aLaVista.locator('input[name=cantidad]').inputValue()) === String(antes));
  await aLaVista.locator('.btn-confirmar-llegada').click();
  await toast(V, `El agricultor cambió lo que manda: ahora son ${kg(ahora)}, no ${antes}`);
  await enTransito.locator(`.form-llegada[data-declarada="${ahora}"]`).waitFor({ timeout: 15000 });
  ok('no se confirma con ella: se le dice cuánto es ahora y la tarjeta ya lo trae', (await enCamino()).cantidad === ahora && Number((await suProducto()).stock) === EN_EL_ALMACEN && (await aLaVista.locator('input[name=cantidad]').inputValue()) === String(ahora), await texto(enTransito));
  await captura(V, 'bajo-mientras-tanto', enTransito);

  const pasa = await mandarMenos(0);
  ok('al final no manda nada: se anula el envío, y lo que ya está en el almacén se sigue vendiendo', pasa.includes('se anula este envío.') && !pasa.some((t) => t.includes('borradores')), pasa);
  await confirmarMandarMenos(`Listo: ya no mandas ${CULTIVO} al almacén.`);
  await llegada.waitFor({ state: 'detached', timeout: 15000 });
  await aLaVista.locator('.btn-confirmar-llegada').click();
  await toast(V, 'El agricultor ya no manda este envío');
  await enTransito.waitFor({ state: 'detached', timeout: 15000 });
  const llegadas = (await (await fetch(`${API}/certificacion/certificacion/${registro.producto_id}/historial`)).json()).filter((x) => x.evento === 'llegada_almacen');
  ok('tampoco lo que ya no manda: la cadena solo tiene las dos llegadas de verdad', llegadas.length === 2 && llegadas.every((x) => !x.datos.includes('Merma')), llegadas);
  const producto = await suProducto();
  const suRecojo = (await susRecojos()).find((r) => r.envio_almacen_id === envio.id);
  ok('se anulan los dos, y el producto sigue a la venta', producto.estado === 'disponible' && Number(producto.stock) === EN_EL_ALMACEN && producto.fuera.envio_en_camino === null && suRecojo.estado === 'cancelado', { producto, suRecojo });
}

// ================= 5. El pedido que ningún vehículo carga
async function pedidoGrande(recojos) {
  const { datos: pedido, estado } = await comprador.api('/pedidos/pedidos', conCuerpo('POST', {
    comprador_nombre: 'QA Comprador', comprador_telefono: '912345678', destino_latitud: -13.1588, destino_longitud: -74.2232, items: [{ producto_id: registro.producto_id, cantidad: PEDIDO }] }));
  if (estado !== 200) throw new Error(`No se pudo pedir: ${JSON.stringify(pedido)}`);
  pedidos.push(pedido.id);
  await hastaQue(() => comprador.api(`/pagos/pagos/${pedido.id}`, { conEstado: true }), (r) => r.estado === 200); // Pagos se entera por un evento
  const constancia = new FormData();
  constancia.set('pedido_id', pedido.id);
  constancia.set('numero_operacion', `QA${Date.now().toString().slice(-7)}`);
  constancia.set('archivo', FOTO(), 'constancia.jpg');
  await comprador.api('/pagos/pagos/transferencia', conCuerpo('POST', constancia));
  const aprobado = await admin.api(`/pagos/pagos/admin/transferencias/${pedido.id}/aprobar`, { method: 'POST', conEstado: true });
  const envio = await hastaQue(async () => { const r = await comprador.api(`/transporte/envios/${pedido.id}`, { conEstado: true }); return r.estado === 200 && r.datos.estado !== 'pendiente' ? r.datos : null; });
  ok(`qa-comprador paga ${kg(PEDIDO)}: ningún vehículo los carga y le toca al agricultor`, aprobado.estado === 200 && envio?.estado === 'pendiente_entrega_directa' && envio.productor_id === ch01.productor_id, { aprobado, envio });

  await ir(A, '/productor');
  const tarjeta = A.locator(`.por-llevar-card[data-pedido-id="${pedido.id}"]`);
  await tarjeta.waitFor({ timeout: 30000 });
  const suEnvio = Number(pedido.costo_envio);
  await tarjeta.locator('.por-llevar-gana').waitFor({ timeout: 10000 });
  ok('el agricultor ve qué lleva, a quién llamar y cuánto gana por llevarlo', (await contiene(tarjeta, `${kg(PEDIDO)} de ${CULTIVO}`)) && (await tarjeta.locator('a[href="tel:912345678"]').count()) === 1
    && (await contiene(tarjeta, 'Ver dónde entregarlo')) && await contiene(tarjeta.locator('.por-llevar-gana'), soles(suEnvio * 0.9)), await texto(tarjeta));
  ok('y no ve el código del comprador', !JSON.stringify(await agricultor.api('/transporte/envios/por-entregar')).includes(envio.pin_entrega));
  await captura(A, 'por-llevar', tarjeta);

  await ir(C, '/comprador/pedidos');
  const suPedido = C.locator(`.pedido-card[data-pedido-id="${pedido.id}"]`);
  const codigo = suPedido.locator('.mp-pin-digitos');
  await codigo.waitFor({ timeout: 30000 });
  const pin = (await codigo.getAttribute('aria-label')).replace(/\D/g, '');
  ok('el comprador ve que se lo lleva el agricultor, y su código', pin === envio.pin_entrega && await contiene(suPedido, 'Te lo lleva el agricultor'), await texto(suPedido));
  await captura(C, 'pedido-del-comprador', suPedido);

  await tarjeta.locator('.btn-actualizar-envio').click();
  await toast(A, 'Listo: el envío está «En camino»');
  const aMano = await agricultor.api(`/transporte/envios/${envio.id}/estado`, conCuerpo('PATCH', { estado: 'entregado' }));
  ok('sin el código no se marca entregado: 400', aMano.estado === 400, aMano);
  await tarjeta.locator('.btn-abrir-entrega').click();
  const entrega = tarjeta.locator('.form-confirmar-entrega');
  await entrega.locator('.foto-entrega-input').setInputFiles(await fotoDePrueba(A, 'entrega-qa.jpg', '#e0c060'));
  await entrega.locator('.foto-entrega[data-estado="lista"]').waitFor();
  await entrega.locator('input[name="pin"]').fill(String((Number(pin) + 1) % 10000).padStart(4, '0'));
  await entrega.locator('button[type=submit]').click();
  await entrega.locator('.form-entrega-mensaje.error').waitFor({ timeout: 15000 });
  ok('con otro código no se entrega', await contiene(entrega.locator('.form-entrega-mensaje'), 'no coincide'), await texto(entrega.locator('.form-entrega-mensaje')));
  await entrega.locator('input[name="pin"]').fill(pin);
  await entrega.locator('button[type=submit]').click();
  await toast(A, 'Entrega confirmada');
  await tarjeta.waitFor({ state: 'detached', timeout: 15000 });

  await hastaQue(async () => (await comprador.api(`/pedidos/pedidos/${pedido.id}`)).estado, (e) => e === 'entregado');
  await ir(C, '/comprador/pedidos');
  await suPedido.waitFor({ timeout: 30000 });
  await C.waitForTimeout(1200);
  ok('el comprador lo ve entregado', (await suPedido.getAttribute('data-estado')) === 'entregado', await texto(suPedido.locator('.pill-estado').first()));

  // Lo que debía de recojos (lo de antes y los dos de hoy) sale de la venta; el envío lo cobra completo, menos la comisión.
  const debia = descuentosIniciales.map((d) => d.split('|')).reduce((s, [, aplicado, monto]) => s + Number(monto) - Number(aplicado), 0) + recojos.reduce((s, r) => s + Number(r.costo), 0);
  const esperado = [`envio|${suEnvio.toFixed(2)}|0.00|${(suEnvio * 0.9).toFixed(2)}`, `venta|${PEDIDO.toFixed(2)}|${debia.toFixed(2)}|${(PEDIDO * 0.9 - debia).toFixed(2)}`];
  const ganado = await hastaQue(() => sqlEnLaBase('pagos', `select coalesce(concepto, 'venta'), monto_bruto, coalesce(descuento_recojo, 0)::numeric(12, 2), monto_neto from liquidaciones where pedido_id = '${pedido.id}' order by 1;`), (x) => x.length > 1);
  ok('gana la venta, menos lo que debía de recojos, y el envío: cada uno menos el 10 %', JSON.stringify(ganado) === JSON.stringify(esperado), { ganado, esperado });
  await ir(A, '/productor/ganancias');
  const filas = A.locator('.tabla-ganancias tbody tr', { hasText: `#${pedido.id.slice(0, 8)}` });
  await filas.first().waitFor({ timeout: 20000 });
  ok('y los ve en Mis ganancias', JSON.stringify((await textos(filas.locator('td.num'))).sort()) === JSON.stringify(esperado.map((e) => soles(e.split('|')[3]).toLowerCase()).sort()), await textos(filas));
  await captura(A, 'mis-ganancias', filas.first());
}

async function todo() {
  await cosechar();
  console.log(`   ${CULTIVO}: ${kg(COSECHA)}, producto ${registro.producto_id}`);
  await noMandarNada();
  const primero = await conTransporteContratado();
  const segundo = await conRepartidor(primero);
  await loLlevaEl();
  await pedidoGrande([primero, segundo]);
  const cadena = await (await fetch(`${API}/certificacion/certificacion/${registro.producto_id}/verificar`)).json();
  ok('la cadena del producto es válida', cadena.valido === true, cadena);
  // Se esperan el código equivocado y las dos llegadas con la cantidad de antes, que son a propósito, y el 404 de los pedidos
  // de antes que nunca tuvieron envío.
  const inesperados = errores.flat().filter((e) => !/El código no coincide|400 .*\/entregar\)|El agricultor (cambió|ya no manda)|4(00|09) .*\/confirmar-llegada\)|404 .*\/transporte\/envios\//.test(e));
  ok('sin errores de página', inesperados.length === 0, inesperados);
}

// ---- Dejar todo como estaba
async function limpiar() {
  if (!registro) return;
  await esperar(4000); // lo último que hizo la prueba todavía puede estar avisándose entre los servicios
  const producto = registro.producto_id;
  const recojos = sqlEnLaBase('transporte', `select id from recojos where producto_id = '${producto}';`);
  const ids = [producto, registro.id, ...recojos];
  const quedan = borrarPedidos(pedidos);
  sqlEnLaBase('transporte', `begin; delete from recojo_rechazos where recojo_id in (select id from recojos where producto_id = '${producto}'); delete from recojos where producto_id = '${producto}';
    delete from eventos_salientes where ${losQueNombran(ids)};
    ${repartidoresIniciales.map((r) => r.split('|')).map(([id, capacidad, disponible, tipo]) => `update repartidores set capacidad_maxima_kg = ${capacidad}, estado_disponibilidad = '${disponible}', tipo_vehiculo = '${tipo}' where id = '${id}';`).join(' ')} commit;`);
  sqlEnLaBase('pagos', `begin; delete from descuentos_productor where producto_id = '${producto}'; ${recojos.length ? `delete from liquidaciones where pedido_id in (${enLista(recojos)});` : ''} delete from eventos_salientes where ${losQueNombran(ids)};
    ${descuentosIniciales.map((d) => d.split('|')).map(([id, aplicado]) => `update descuentos_productor set aplicado = ${aplicado} where id = '${id}';`).join(' ')} commit;`);
  sqlEnLaBase('certificacion', `delete from bloques where producto_id = '${producto}';`); // la cadena entera: es de esta corrida
  sqlEnLaBase('notificaciones', `delete from notificaciones where producto_id = '${producto}' or pedido_id in (${enLista(ids)}) or mensaje like '%${CULTIVO}%';`);
  sqlEnLaBase('productos', `delete from eventos_salientes where ${losQueNombran(ids)};`);
  ok('limpieza: borrados el producto y su registro', borrarEnElPod('productos', 8002, `/productos/${producto}`) && borrarEnElPod('productores', 8001, `/productores/produccion/${registro.id}`), registro);
  borrarDeMinio([registro.foto_cosecha_url, fotoDelProducto]);
  ok('limpieza: no queda nada de los pedidos ni de los recojos', quedan === 0 && sqlEnLaBase('transporte', `select 1 from recojos where producto_id = '${producto}';`).length === 0, quedan);
  ok('limpieza: los repartidores y los descuentos quedan como estaban', JSON.stringify([losRepartidores(), losDescuentos()]) === JSON.stringify([repartidoresIniciales, descuentosIniciales]), [losRepartidores(), losDescuentos()]);
}

try {
  await todo();
} catch (error) {
  ok('la prueba llegó hasta el final', false, String(error.stack || error).slice(0, 380));
  console.log(`   Sin respuesta: ${sinRespuesta.flatMap((leer) => leer()).join(' · ') || 'ninguna petición'}`);
  if (process.env.CAPTURAS) for (const [nombre, p] of Object.entries({ A, C, R, V })) await p.screenshot({ path: `${process.env.CAPTURAS}/fallo_${nombre}.png` }).catch(() => {});
} finally {
  await b.close();
  await limpiar();
  cerrar(`${ANCHO} px`);
}
