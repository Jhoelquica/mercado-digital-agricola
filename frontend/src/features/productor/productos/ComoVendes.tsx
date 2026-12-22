// ---- «¿Cómo vendes tu cosecha?» (decisión del 2026-12-21): el borrador reparte la cosecha en tres opciones según cómo se
// vende: desde el almacén, la entrega él mismo o por su cuenta. Se ve cuánto va a cada una y ahí mismo se anota lo que
// vende por su cuenta. Las cuentas están en lib/reparto.ts; los topes los cuida el servidor (productos/main.py).
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { Fragment, useId, useRef, useState, type ReactNode } from 'react';
import { productos, type ProductoMio } from '../../../api/productos';
import { SkeletonFilas } from '../../../components/SkeletonFilas';
import { unidadPlural } from '../../../lib/productos';
import { almacenTrasVender, cambiosDelReparto, FORMAS_DE_VENTA, repartir, type Cantidades, type Cosecha, type Reparto } from '../../../lib/reparto';
import type { Palabras } from '../comun';
import { BarraReparto, cantidadCon, FormVenta, Historial, POR_QUE_ANOTAR, useVentasPorMiCuenta } from './FueraDeChakraShop';

export interface ControlDelReparto extends Cosecha, Reparto {
  valido: boolean;
  escritoAlmacen: string | null;   // null es «Todo» (ver repartir)
  escritoEntregoYo: string;
  ponerAlmacen: (texto: string | null) => void;
  ponerEntregoYo: (texto: string) => void;
  guardar: (cantidades: Cantidades) => Promise<void>;
}

// Lo usa la tarjeta del borrador, y no solo este componente: al publicar también se guarda el reparto.
export function useReparto(p: ProductoMio): ControlDelReparto {
  const queryClient = useQueryClient();
  // Mientras no se sabe (o si falla), «lo entrego yo» sale como no disponible: el servidor tampoco dejaría subirlo.
  const interruptor = useQuery({ queryKey: ['venta-directa'], queryFn: productos.ventaDirecta, staleTime: 60_000, retry: 1 });
  const cosecha: Cosecha = {
    cosechada: Number(p.cantidad_cosechada ?? 0),
    vendido: Number(p.fuera?.vendido ?? 0),
    ofertaGuardada: Number(p.fuera?.oferta_directa?.stock ?? 0),
    ventaDirecta: interruptor.data?.activa ?? false,
  };
  const guardado: Cantidades = { almacen: Number(p.stock ?? 0), entregoYo: cosecha.ofertaGuardada };
  const [escritoAlmacen, setAlmacen] = useState<string | null>(
    () => (repartir(cosecha, null, String(guardado.entregoYo)).almacen === guardado.almacen ? null : String(guardado.almacen)),
  );
  const [escritoEntregoYo, setEntregoYo] = useState(guardado.entregoYo > 0 ? String(guardado.entregoYo) : '');
  const reparto = repartir(cosecha, escritoAlmacen, escritoEntregoYo);

  async function guardar(cantidades: Cantidades) {
    // Cada respuesta se anota en la lista que está en pantalla: así «lo guardado» es siempre lo del servidor, aunque el
    // segundo cambio falle.
    const enLista = (cambio: Partial<ProductoMio>) => queryClient.setQueryData<ProductoMio[]>(
      ['productor', 'mis-productos'], (lista) => lista?.map((x) => (x.id === p.id ? { ...x, ...cambio } : x)),
    );
    for (const opcion of cambiosDelReparto(guardado, cantidades)) {
      if (opcion === 'almacen') {
        await productos.actualizar(p.id, { stock: cantidades.almacen });
        enLista({ stock: cantidades.almacen });
      } else {
        const { resumen } = await productos.cambiarOfertaDirecta(p.id, cantidades.entregoYo);
        enLista({ fuera: resumen });
      }
    }
  }

  return {
    ...cosecha,
    ...reparto,
    valido: reparto.almacen !== null && reparto.entregoYo !== null,
    escritoAlmacen,
    escritoEntregoYo,
    // Escribir justo el máximo es lo mismo que «Todo».
    ponerAlmacen: (texto) => setAlmacen(texto && reparto.maximoAlmacen > 0 && Number(texto) === reparto.maximoAlmacen ? null : texto),
    ponerEntregoYo: setEntregoYo,
    guardar,
  };
}

const sinDecimales = (texto: string) => /^\d+$/.test(texto.trim());

function ayudaDelAlmacen(r: ControlDelReparto, unidad: string): string {
  if (r.almacen !== null) return r.maximoAlmacen > 0 ? `Puedes mandar hasta ${cantidadCon(r.maximoAlmacen, unidad)}.` : 'No te queda nada para mandar.';
  const escrito = r.escritoAlmacen ?? '';
  if (escrito.trim() === '') return 'Escribe cuánto mandas. Si no mandas nada, pon 0.';
  if (!sinDecimales(escrito)) return 'Escribe un número entero, sin decimales.';
  const enOferta = Number(r.escritoEntregoYo) || 0;
  const porque = [
    r.vendido > 0 ? `ya vendiste ${cantidadCon(r.vendido, unidad)}` : '',
    enOferta > 0 ? `pusiste ${cantidadCon(enOferta, unidad)} en «lo entrego yo»` : '',
  ].filter(Boolean).join(' y ');
  return `Como mucho ${cantidadCon(r.maximoAlmacen, unidad)}: ${porque || 'es todo lo que tienes'}.`;
}

function ayudaDeLoQueEntrega(r: ControlDelReparto, unidad: string): string {
  if (r.entregoYo === null) {
    if (!sinDecimales(r.escritoEntregoYo)) return 'Escribe un número entero, sin decimales.';
    if (r.ventaDirecta) return `Como mucho ${cantidadCon(r.maximoEntregoYo, unidad)}: lo demás lo mandas al almacén${r.vendido > 0 ? ' o ya lo vendiste' : ''}.`;
  }
  return r.ventaDirecta ? `Puedes poner hasta ${cantidadCon(r.maximoEntregoYo, unidad)}.`
    : `Por ahora solo puedes bajar lo que ya pusiste (${cantidadCon(r.ofertaGuardada, unidad)}) o quitarlo.`;
}

interface PropsOpcion { forma: 'almacen' | 'entrego' | 'cuenta'; icono: string; titulo: string; texto: string; apagada?: boolean; children?: ReactNode }

function Opcion({ forma, icono, titulo, texto, apagada = false, children }: PropsOpcion) {
  return (
    <li className={`como-opcion ${forma}${apagada ? ' apagada' : ''}`}>
      <div className="como-opcion-cabeza">
        <span className="como-opcion-icono" aria-hidden="true"><i className={`ti ti-${icono}`} /></span>
        <h6>{titulo}</h6>
      </div>
      {apagada && <span className="como-pill"><i className="ti ti-clock-pause" aria-hidden="true" /> Por ahora no disponible</span>}
      <p className="como-opcion-texto">{texto}</p>
      {children}
    </li>
  );
}

interface PropsCantidad { id: string; etiqueta: string; clase: string; unidad: string; valor: string; maximo: number; malo: boolean; ayuda: string; deshabilitado: boolean; alCambiar: (texto: string) => void }

function Cantidad({ id, etiqueta, clase, unidad, valor, maximo, malo, ayuda, deshabilitado, alCambiar }: PropsCantidad) {
  return (
    <div className="como-cantidad">
      <label htmlFor={id}>{etiqueta}</label>
      <span className="como-cantidad-campo">
        <input id={id} type="number" className={clase} inputMode="numeric" min="0" max={maximo} step="1" placeholder="0" disabled={deshabilitado}
          aria-invalid={malo} aria-describedby={`${id}-ayuda`} value={valor} onChange={(e) => alCambiar(e.target.value)} />
        <span aria-hidden="true">{unidadPlural(unidad, 2)}</span>
      </span>
      <span className={`fuera-ayuda${malo ? ' error' : ''}`} id={`${id}-ayuda`} aria-live="polite">{ayuda}</span>
    </div>
  );
}

function Rapido({ texto, elegido, deshabilitado, alElegir }: { texto: string; elegido: boolean; deshabilitado: boolean; alElegir: () => void }) {
  return <button type="button" className="reparto-rapido" aria-pressed={elegido} disabled={deshabilitado} onClick={alElegir}>{texto}</button>;
}

// Lo mismo que la barra, en una frase; si no hay nada que publicar, qué puede hacer.
function Frase({ r, unidad }: { r: ControlDelReparto; unidad: string }) {
  if (!r.valido) return <span className="reparto-error">Corrige la cantidad marcada para ver cómo queda tu cosecha.</span>;
  const almacen = r.almacen ?? 0;
  const entrega = r.entregoYo ?? 0;
  if (almacen + entrega === 0) {
    return <>No pones nada en ChakraShop, así que <strong>no hay nada que publicar</strong>. Anota lo que vas vendiendo: cuando vendas todo, sale solo de tus borradores. Si cambias de idea, pon una cantidad para el almacén.</>;
  }
  if (almacen === 0 && !r.ventaDirecta) {
    return <>«{FORMAS_DE_VENTA.entregoYo}» por ahora no está disponible: para publicar, manda al menos <strong>{cantidadCon(1, unidad)}</strong> al almacén.</>;
  }
  if (entrega + r.porMiCuenta === 0) {
    return <>Mandas <strong>{r.vendido > 0 ? 'todo lo que te queda' : 'todo'}</strong> al almacén. Si vendes una parte por tu cuenta, baja esa cantidad o anota tu venta.</>;
  }
  const partes = [
    { antes: 'mandas', cantidad: almacen, despues: ' al almacén' },
    { antes: 'entregas tú', cantidad: entrega, despues: '' },
    { antes: r.porMiCuenta === 1 ? 'te queda' : 'te quedan', cantidad: r.porMiCuenta, despues: ' para vender por tu cuenta' },
  ].filter((parte) => parte.cantidad > 0);
  return (
    <>
      {partes.map(({ antes, cantidad, despues }, i) => (
        <Fragment key={antes}>
          {i > 0 && (i === partes.length - 1 ? ' y ' : ', ')}
          {i === 0 ? antes.charAt(0).toUpperCase() + antes.slice(1) : antes} <strong>{cantidadCon(cantidad, unidad)}</strong>{despues}
        </Fragment>
      ))}.
    </>
  );
}

export function ComoVendes({ p, palabras, r, deshabilitado }: { p: ProductoMio; palabras: Palabras; r: ControlDelReparto; deshabilitado: boolean }) {
  const id = useId();
  const unidad = p.unidad_medida || 'kg';
  const [anotando, setAnotando] = useState(false);
  const [verVentas, setVerVentas] = useState(false);
  const { consulta, recargar, anular } = useVentasPorMiCuenta(p, verVentas);
  const botonAnotar = useRef<HTMLButtonElement>(null);
  const ventas = p.fuera?.ventas ?? 0;
  const enOferta = r.entregoYo ?? 0;
  const almacen = r.almacen ?? 0;
  // Lo más que puede anotar: todo menos lo que entrega él (de ahí nunca sale una venta por su cuenta).
  const puedeAnotar = r.valido ? Math.round((almacen + r.porMiCuenta) * 100) / 100 : 0;
  const mitad = Math.floor(r.maximoAlmacen / 2);

  // El borrador nace con toda la cosecha para el almacén: antes de anotar se guarda el reparto, para que el servidor
  // también vea que esa cantidad le queda por vender.
  async function guardarAntesDeAnotar(cantidad: number) {
    const nuevo = almacenTrasVender(almacen, r.porMiCuenta, cantidad);
    await r.guardar({ almacen: nuevo, entregoYo: enOferta });
    if (r.escritoAlmacen !== null) r.ponerAlmacen(String(nuevo));
  }
  function avisoAlAnotar(cantidad: number) {
    const nuevo = almacenTrasVender(almacen, r.porMiCuenta, cantidad);
    return nuevo === almacen ? null : `Al guardar, lo que mandas al almacén baja a ${cantidadCon(nuevo, unidad)}.`;
  }
  function terminar(anotada: boolean) {
    setAnotando(false);
    if (anotada) void recargar();
    else requestAnimationFrame(() => botonAnotar.current?.focus());
  }

  return (
    <section className="como-vendes" aria-labelledby={`${id}-titulo`}>
      <div className="como-vendes-cabeza">
        <h5 id={`${id}-titulo`}>{palabras.comoVendes}</h5>
        <span>{palabras.resumenCuanto} <strong>{cantidadCon(r.cosechada, unidad)}</strong></span>
      </div>
      <BarraReparto grande segmentos={[
        { clave: 'chakrashop', valor: almacen },
        { clave: 'entrego', valor: enOferta },
        { clave: 'vendido', valor: r.vendido },
        { clave: 'queda', valor: r.valido ? r.porMiCuenta : 0 },
      ]} />

      <ul className="como-vendes-opciones">
        <Opcion forma="almacen" icono="building-warehouse" titulo={FORMAS_DE_VENTA.almacen}
          texto="Lo llevas al almacén o pides que lo recojan, y ChakraShop se lo entrega al comprador.">
          <Cantidad id={`${id}-almacen`} etiqueta="¿Cuánto mandas?" clase="borrador-almacen" unidad={unidad} maximo={r.maximoAlmacen} malo={r.almacen === null}
            valor={r.escritoAlmacen ?? String(r.maximoAlmacen)} ayuda={ayudaDelAlmacen(r, unidad)} deshabilitado={deshabilitado || anotando} alCambiar={r.ponerAlmacen} />
          <div className="reparto-rapidos" role="group" aria-label="Elegir rápido cuánto mandas al almacén">
            <Rapido texto="Todo" elegido={r.maximoAlmacen > 0 && r.almacen === r.maximoAlmacen} deshabilitado={deshabilitado || anotando} alElegir={() => r.ponerAlmacen(null)} />
            {mitad >= 1 && <Rapido texto="La mitad" elegido={r.almacen === mitad} deshabilitado={deshabilitado || anotando} alElegir={() => r.ponerAlmacen(String(mitad))} />}
            <Rapido texto="Nada" elegido={r.almacen === 0} deshabilitado={deshabilitado || anotando} alElegir={() => r.ponerAlmacen('0')} />
          </div>
        </Opcion>

        <Opcion forma="entrego" icono="truck-delivery" titulo={FORMAS_DE_VENTA.entregoYo} apagada={!r.ventaDirecta}
          texto="Se queda contigo: cuando alguien lo compre en ChakraShop, se lo llevas tú.">
          {(r.ventaDirecta || r.ofertaGuardada > 0) && (
            <Cantidad id={`${id}-entrego`} etiqueta="¿Cuánto entregas tú?" clase="borrador-entrego" unidad={unidad} maximo={r.maximoEntregoYo} malo={r.entregoYo === null}
              valor={r.escritoEntregoYo} ayuda={ayudaDeLoQueEntrega(r, unidad)} deshabilitado={deshabilitado || anotando} alCambiar={r.ponerEntregoYo} />
          )}
          {r.ventaDirecta && enOferta > 0 && (
            <p className="como-recordatorio"><i className="ti ti-bulb" aria-hidden="true" /><span>¿Ya vendiste una parte por tu cuenta? <strong>Anótala antes</strong>: así no ofreces lo que ya no tienes.</span></p>
          )}
        </Opcion>

        <Opcion forma="cuenta" icono="building-store" titulo={FORMAS_DE_VENTA.porMiCuenta} texto="En la feria, a tus vecinos o a tus clientes, sin ChakraShop.">
          <p className="como-cuenta-total">{r.valido ? cantidadCon(Math.round((r.vendido + r.porMiCuenta) * 100) / 100, unidad) : '—'}</p>
          {r.vendido > 0 && (
            <ul className="fuera-leyenda">
              <li><span className="fuera-punto vendido" aria-hidden="true" /><span className="fuera-leyenda-nombre">Ya vendiste</span><strong>{cantidadCon(r.vendido, unidad)}</strong></li>
              <li><span className="fuera-punto queda" aria-hidden="true" /><span className="fuera-leyenda-nombre">Te queda por vender</span><strong>{r.valido ? cantidadCon(r.porMiCuenta, unidad) : '—'}</strong></li>
            </ul>
          )}
          <p className="como-porque">{POR_QUE_ANOTAR}</p>
          <button ref={botonAnotar} type="button" className="btn btn-outline fuera-btn btn-anotar-venta" aria-expanded={anotando} disabled={deshabilitado || anotando || puedeAnotar <= 0} onClick={() => setAnotando(true)}>
            <i className="ti ti-receipt" aria-hidden="true" /> Anotar una venta
          </button>
        </Opcion>
      </ul>

      {anotando && <div className="como-anotar"><FormVenta p={p} disponible={puedeAnotar} enOferta={enOferta} aviso={avisoAlAnotar} antesDeAnotar={guardarAntesDeAnotar} alTerminar={terminar} /></div>}

      <p className="como-frase" aria-live="polite"><Frase r={r} unidad={unidad} /></p>

      {ventas > 0 && (
        <div className="como-ventas">
          <button type="button" className="btn btn-ghost btn-sm fuera-btn-chico btn-ver-ventas" aria-expanded={verVentas} onClick={() => setVerVentas(!verVentas)}>
            <i className="ti ti-history" aria-hidden="true" /> {verVentas ? 'Ocultar mis ventas' : `Ver mis ventas anotadas (${ventas})`}
          </button>
          {verVentas && (consulta.data ? <Historial datos={consulta.data} unidad={unidad} alAnular={anular} />
            : consulta.isError ? <p className="muted">No se pudieron cargar tus ventas. <button type="button" className="btn btn-ghost btn-sm fuera-btn-chico" onClick={() => { void consulta.refetch(); }}>Reintentar</button></p>
              : <SkeletonFilas cantidad={1} />)}
        </div>
      )}
    </section>
  );
}
