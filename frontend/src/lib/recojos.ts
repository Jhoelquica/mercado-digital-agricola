// Qué recojo es de qué envío al almacén. Un producto manda uno al publicarse y otro con cada «Mandar al almacén», así que
// el recojo se busca por el envío. Reglas puras (recojos.test.ts).
import type { EnvioAlmacen, ProductoMio } from '../api/productos';
import type { Recojo } from '../api/recojos';

const EN_CURSO = ['pendiente_asignacion', 'propuesto', 'asignado', 'recogido', 'en_almacen', 'en_camino'];

// El recojo en curso de ese envío, o null. Los de antes del 2026-12-28 no guardan su envío: son del único de su producto.
export const recojoDelEnvio = (lista: Recojo[], productoId: string, envioId: string | null): Recojo | null =>
  lista.find((r) => EN_CURSO.includes(r.estado) && (r.envio_almacen_id ? r.envio_almacen_id === envioId : r.producto_id === productoId)) ?? null;

export interface PorLlevar { p: ProductoMio; envio: EnvioAlmacen }

// Lo que el agricultor mandó y todavía no llegó: el envío en camino de cada producto (como mucho, uno).
export const porLlevarAlAlmacen = (lista: ProductoMio[]): PorLlevar[] =>
  lista.flatMap((p) => (p.fuera?.envio_en_camino ? [{ p, envio: p.fuera.envio_en_camino }] : []));
