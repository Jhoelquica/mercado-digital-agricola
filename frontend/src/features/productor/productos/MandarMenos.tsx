// ---- Mandar menos al almacén (decisiones del 2026-12-21): mientras la cosecha la tiene él, el agricultor puede bajar lo
// que manda, o no mandar nada. Lo usan la tarjeta del envío (FormMandarMenos.tsx) y «Anotar una venta», que saca de ahí lo
// que le falta (FueraDeChakraShop.tsx). Qué pasa con cada cantidad: lib/recojos.ts ----
import { productos, type EnvioAlmacen, type ProductoMio } from '../../../api/productos';
import { recojos, type Recojo } from '../../../api/recojos';
import type { AlMandarMenos } from '../../../lib/recojos';

const PAUSA_MS = 700;
const INTENTOS = 20;

// Deja el envío en `cantidad`. Si ya tiene recojo lo baja Transporte, que es quien sabe si ya la recogieron, y Productos lo
// sigue unos segundos después; si no, lo baja Productos. Devuelve sus productos cuando ya se ve ahí, o null si demora más
// de lo normal (bajado está igual).
export async function mandarMenos(envio: EnvioAlmacen, recojo: Recojo | null, cantidad: number): Promise<ProductoMio[] | null> {
  if (recojo) await recojos.bajar(recojo.id, cantidad);
  else await productos.enviosAlmacen.bajar(envio.id, cantidad);
  for (let intento = 0; intento < INTENTOS; intento++) {
    const lista = await productos.mios().catch(() => null);
    const viaja = lista?.find((p) => p.id === envio.producto_id)?.fuera?.envio_en_camino;
    if (lista && (viaja?.id !== envio.id || viaja.cantidad <= cantidad)) return lista;
    await new Promise((seguir) => { setTimeout(seguir, PAUSA_MS); });
  }
  return null;
}

export function QuePasa({ lista }: { lista: AlMandarMenos[] }) {
  if (!lista.length) return null;
  return (
    <ul className="que-pasa">
      {lista.map(({ icono, texto, cuidado }) => <li key={texto} className={cuidado ? 'cuidado' : undefined}><i className={`ti ti-${icono}`} aria-hidden="true" /> <span>{texto}</span></li>)}
    </ul>
  );
}
