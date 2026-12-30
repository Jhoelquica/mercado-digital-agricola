// El recojo de cada envío al almacén y lo que pasa si el agricultor manda menos. Un producto manda un envío al publicarse y
// otro con cada «Mandar al almacén», así que el recojo se busca por el envío. Reglas puras (recojos.test.ts).
import type { EnvioAlmacen, EnvioEnCamino, ProductoMio } from '../api/productos';
import type { Recojo } from '../api/recojos';
import { parsearFechaServidor } from './formato';
import { cantidadCon } from './productos';

// Mientras la cosecha la tiene el agricultor: nadie la recogió o la lleva él ("en_camino").
const LA_TIENE_EL_AGRICULTOR = ['pendiente_asignacion', 'propuesto', 'asignado', 'en_camino'];
const EN_CURSO = [...LA_TIENE_EL_AGRICULTOR, 'recogido', 'en_almacen'];

// El recojo en curso de ese envío, o null. Los de antes del 2026-12-28 no guardan su envío: son del único de su producto.
export const recojoDelEnvio = (lista: Recojo[], productoId: string, envioId: string | null): Recojo | null =>
  lista.find((r) => EN_CURSO.includes(r.estado) && (r.envio_almacen_id ? r.envio_almacen_id === envioId : r.producto_id === productoId)) ?? null;

export interface PorLlevar { p: ProductoMio; envio: EnvioEnCamino }

// Lo que el agricultor mandó y todavía no llegó: el envío en camino de cada producto (como mucho, uno).
export const porLlevarAlAlmacen = (lista: ProductoMio[]): PorLlevar[] =>
  lista.flatMap((p) => (p.fuera?.envio_en_camino ? [{ p, envio: p.fuera.envio_en_camino }] : []));

// ---- Mandar menos al almacén (decisiones del 2026-12-21). Los topes los cuida el servidor; aquí se adelantan ----

export const puedeMandarMenos = (recojo: Recojo | null): boolean => !recojo || LA_TIENE_EL_AGRICULTOR.includes(recojo.estado);

// Lo que hay que sacar del envío para anotar una venta de `vendido` cuando solo quedan `disponible` por vender: el envío va
// en números enteros. null si no hace falta, o si ni así alcanza.
export function sacarDelEnvio(vendido: number, disponible: number, enElEnvio: number): number | null {
  const falta = Math.ceil(Math.round((vendido - disponible) * 100) / 100);
  return falta > 0 && falta <= enElEnvio ? falta : null;
}

export interface AlMandarMenos { icono: string; texto: string; cuidado?: boolean }

// Lo que pasa si el envío queda en `cantidad` (0: ya no manda nada), para decirlo antes de que confirme.
export function quePasaAlMandarMenos(p: Pick<ProductoMio, 'nombre' | 'estado' | 'unidad_medida' | 'fuera'>, envio: EnvioEnCamino, recojo: Recojo | null, cantidad: number): AlMandarMenos[] {
  const pasa: AlMandarMenos[] = [];
  const nada = cantidad === 0;
  const conRepartidor = recojo?.modalidad === 'repartidor';
  const camion = recojo?.transporte_contratado;
  if (nada) {
    pasa.push({ icono: 'package-off', texto: conRepartidor ? 'Se anulan este envío y su recojo.' : 'Se anula este envío.' });
    // El primer envío es todo lo que el producto tiene en ChakraShop, salvo lo que entrega el agricultor.
    if (p.estado === 'en_transito' && !p.fuera?.oferta_directa?.asignada) {
      pasa.push({ icono: 'notes', texto: `${p.nombre} sale del catálogo y vuelve a tus borradores. Puedes publicar otra vez cuando quieras.` });
    }
  } else if (conRepartidor && !camion) {
    pasa.push({ icono: 'calculator', texto: 'Pesa menos: el costo del recojo se calcula otra vez.' });
  }
  if (camion) {
    const conductor = camion.nombre || 'el conductor';
    pasa.push({ icono: 'phone-calling', texto: `Le avisamos al administrador para que ${nada ? `${conductor} ya no vaya` : `acuerde otra vez el flete con ${conductor}`}.` });
  } else if (conRepartidor && ['propuesto', 'asignado'].includes(recojo.estado)) {
    pasa.push({ icono: 'truck', texto: `Le avisamos al repartidor ${nada ? 'que ya no vaya' : 'cuánto va a cargar'}.` });
  }
  // Una reserva no aparta la cosecha: se le advierte y puede seguir igual.
  const { personas, cantidad: reservado } = envio.reservado;
  if (nada && personas > 0) {
    pasa.push({ icono: 'alert-triangle', cuidado: true, texto: personas === 1
      ? 'Una persona lo reservó: le avisamos que por ahora no llega.'
      : `${personas} personas lo reservaron: les avisamos que por ahora no llega.` });
  } else if (reservado > cantidad) {
    const alcanza = `con ${cantidadCon(cantidad, p.unidad_medida)} no ${personas === 1 ? 'le alcanza' : 'alcanza para todas'}`;
    pasa.push({ icono: 'alert-triangle', cuidado: true, texto: personas === 1
      ? `Una persona reservó ${cantidadCon(reservado, p.unidad_medida)}: ${alcanza}.`
      : `${personas} personas reservaron ${cantidadCon(reservado, p.unidad_medida)} en total: ${alcanza}.` });
  }
  return pasa;
}

// Para el admin: el flete se acordó antes de que el agricultor mandara menos, así que hay que hablarlo otra vez.
export const fletePorAcordarDeNuevo = (envio: Pick<EnvioAlmacen, 'bajado_en'>, recojo: Recojo): boolean =>
  Boolean(recojo.transporte_contratado && recojo.estado === 'asignado' && envio.bajado_en
    && !(parsearFechaServidor(recojo.fecha_aceptado) >= parsearFechaServidor(envio.bajado_en)));
