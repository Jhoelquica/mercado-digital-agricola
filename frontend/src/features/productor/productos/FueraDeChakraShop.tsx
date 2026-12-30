// ---- «Por mi cuenta» (decisiones del 2026-12-12 y del 2026-12-21): lo que el agricultor vende sin ChakraShop (en la
// feria, a sus vecinos o a sus clientes) y los retiros del almacén, para que lo que no se vende aquí no se malogre
// esperando. Es un panel de cada tarjeta de Mis productos; el borrador usa su formulario y su historial (ComoVendes.tsx).
// Los topes los cuida el servidor (productos/main.py): nunca se vende más de lo que queda, y el retiro aparta el stock en
// el acto. Aquí se adelantan para avisar junto al campo.
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useId, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { productos, type EstadoRetiro, type FueraDeProducto, type ProductoMio, type ResumenFuera, type RetiroAlmacen } from '../../../api/productos';
import { SkeletonFilas } from '../../../components/SkeletonFilas';
import { manejarError, toast } from '../../../components/Toast';
import { cuandoCorto, cuandoEs, diaCorto, DIAS_PARA_RECOGER, diasParaRecoger, fichaDeDia } from '../../../lib/diaDeRecojo';
import { formatearFechaCortaServidor, formatearMoneda } from '../../../lib/formato';
import { cantidadCon, unidadPlural } from '../../../lib/productos';
import { puedeMandarMenos, quePasaAlMandarMenos, recojoDelEnvio, sacarDelEnvio, type AlMandarMenos } from '../../../lib/recojos';
import { FORMAS_DE_VENTA } from '../../../lib/reparto';
import { fechaIso, formatearFechaCorta, sumarDias, useRecojos, type Palabras } from '../comun';
import { mandarMenos, QuePasa } from './MandarMenos';

// Mismo tope que el servidor (VENTA_FUERA_ANTIGUEDAD_MAXIMA_DIAS).
const ANTIGUEDAD_MAXIMA_DIAS = 366;

const leerNumero = (texto: string) => (texto.trim() === '' ? NaN : Number(texto.replace(',', '.')));

const ESTADO_RETIRO: Record<EstadoRetiro, string> = { pendiente: 'Por recoger', entregado: 'Entregado', cancelado: 'Cancelado', vencido: 'Venció' };

// Por qué anotar (decisión del 2026-12-21): se dice en el panel y en el borrador.
export const POR_QUE_ANOTAR = 'Anota lo que vendas: tu ganancia real solo cuenta lo anotado, y lo que no anotas la app cree que todavía lo tienes.';

export interface Segmento { clave: 'chakrashop' | 'retiro' | 'entrego' | 'vendido' | 'queda'; etiqueta: string; valor: number }

// En qué quedó la cosecha, según cómo se vende: lo que fue al almacén (vendido o a la venta), lo que espera ser recogido
// ahí, lo que entrega él mismo, lo vendido por su cuenta y lo que le queda por vender. Suman lo cosechado. null en los
// productos de antes del cambio (no guardan cuánto se cosechó).
export function segmentosDeCosecha(p: ProductoMio, r: ResumenFuera): Segmento[] | null {
  if (p.cantidad_cosechada == null) return null;
  const pendiente = r.retiro_pendiente?.cantidad ?? 0;
  const sinPublicar = p.estado === 'borrador' || p.estado === 'cerrado';
  const alAlmacen = sinPublicar ? Number(p.stock ?? 0) : Number(p.cantidad_publicada ?? p.cantidad_cosechada) + r.enviado_al_almacen;
  return [
    { clave: 'chakrashop', etiqueta: FORMAS_DE_VENTA.almacen, valor: Math.max(0, alAlmacen - r.retirado - pendiente) },
    { clave: 'retiro', etiqueta: 'Por recoger en el almacén', valor: pendiente },
    { clave: 'entrego', etiqueta: FORMAS_DE_VENTA.entregoYo, valor: r.oferta_directa?.asignada ?? 0 },
    { clave: 'vendido', etiqueta: 'Vendido por mi cuenta', valor: r.vendido },
    { clave: 'queda', etiqueta: 'Te queda por vender', valor: r.disponible },
  ];
}

// La barra es decorativa: la leyenda (o el texto de al lado) dice lo mismo con números.
export function BarraReparto({ segmentos, grande = false }: { segmentos: Pick<Segmento, 'clave' | 'valor'>[]; grande?: boolean }) {
  const total = segmentos.reduce((suma, s) => suma + Math.max(0, s.valor), 0);
  return (
    <div className={`fuera-barra${grande ? ' grande' : ''}`} aria-hidden="true">
      {total > 0 && segmentos.filter((s) => s.valor > 0).map((s) => <span key={s.clave} className={`fuera-seg ${s.clave}`} style={{ width: `${(s.valor / total) * 100}%` }} />)}
    </div>
  );
}

// En la tarjeta, a la vista sin abrir nada: lo que espera en el almacén y lo que le queda por vender por su cuenta.
export function ChipsFuera({ p }: { p: ProductoMio }) {
  const r = p.fuera;
  if (!r || (!r.retiro_pendiente && r.disponible <= 0)) return null;
  return (
    <div className="fuera-chips">
      {r.retiro_pendiente && (
        <span className="fuera-chip pendiente">
          <i className="ti ti-building-warehouse" aria-hidden="true" /> Por recoger{r.retiro_pendiente.fecha_recojo ? ` ${cuandoCorto(r.retiro_pendiente.fecha_recojo)}` : ''}: {cantidadCon(r.retiro_pendiente.cantidad, p.unidad_medida)}
        </span>
      )}
      {r.disponible > 0 && <span className="fuera-chip"><i className="ti ti-building-store" aria-hidden="true" /> Te quedan {cantidadCon(r.disponible, p.unidad_medida)} por vender</span>}
    </div>
  );
}

// Primer toque: pregunta en el mismo lugar (No / Sí); segundo: lo hace. Igual que al eliminar una chacra.
function ConfirmarEnLinea({ texto, pregunta, si, alConfirmar }: { texto: ReactNode; pregunta: string; si: string; alConfirmar: () => Promise<boolean> }) {
  const [confirmando, setConfirmando] = useState(false);
  const [haciendo, setHaciendo] = useState(false);
  const no = useRef<HTMLButtonElement>(null);
  if (!confirmando) {
    return <button type="button" className="btn btn-ghost btn-sm fuera-btn-chico" onClick={() => { setConfirmando(true); requestAnimationFrame(() => no.current?.focus()); }}>{texto}</button>;
  }
  return (
    <span className="fuera-confirmar" role="group" aria-label={pregunta}>
      <span>{pregunta}</span>
      <button ref={no} type="button" className="btn btn-ghost btn-sm fuera-btn-chico" disabled={haciendo} onClick={() => setConfirmando(false)}>No</button>
      <button type="button" className="btn btn-danger btn-sm fuera-btn-chico" disabled={haciendo}
        onClick={() => { setHaciendo(true); void alConfirmar().then((ok) => { if (!ok) { setHaciendo(false); setConfirmando(false); } }); }}>{si}</button>
    </span>
  );
}

// Lo que manda al almacén y todavía tiene él: si no le alcanza para anotar una venta, puede sacar de ahí lo que falta.
export interface DelEnvio {
  cantidad: number;
  quePasa: (queda: number) => AlMandarMenos[];
  dejarEn: (queda: number) => Promise<boolean>;            // false: se bajó, pero todavía no se ve
  recargar: () => void;
}

interface PropsFormVenta {
  p: ProductoMio;
  disponible: number;                                      // lo más que puede anotar sin tocar el envío
  enOferta: number;                                        // lo que tiene en «lo entrego yo»: una venta por su cuenta nunca sale de ahí
  delEnvio?: DelEnvio | null;
  aviso?: (cantidad: number) => string | null;             // qué más cambia al guardar (el borrador baja lo del almacén)
  antesDeAnotar?: (cantidad: number) => Promise<void>;     // y lo que hay que guardar antes para que cambie
  alTerminar: (guardada: boolean) => void;
}

// Hasta cuánto puede anotar y por qué, cuando escribió más que eso.
function comoMucho(disponible: number, enOferta: number, enElEnvio: number, unidad: string): string {
  const oferta = enOferta > 0 ? ` Tienes ${cantidadCon(enOferta, unidad)} en «${FORMAS_DE_VENTA.entregoYo}»: si vendiste de ahí, baja primero esa cantidad.` : '';
  if (!enElEnvio) return `Solo te quedan ${cantidadCon(disponible, unidad)} por vender.${oferta}`;
  const deDonde = `${cantidadCon(enElEnvio, unidad)} que mandas al almacén y todavía tienes`;
  return `Como mucho ${cantidadCon(disponible + enElEnvio, unidad)}: ${disponible > 0 ? `${cantidadCon(disponible, unidad)} que te quedan por vender y ` : ''}${deDonde}.${oferta}`;
}

export function FormVenta({ p, disponible, enOferta, delEnvio, aviso, antesDeAnotar, alTerminar }: PropsFormVenta) {
  const id = useId();
  const unidad = p.unidad_medida || 'kg';
  const hoy = fechaIso(new Date());
  const [cantidad, setCantidad] = useState('');
  const [precio, setPrecio] = useState('');
  const [fecha, setFecha] = useState(hoy);
  const [sacar, setSacar] = useState(false);
  const [faltaMarcar, setFaltaMarcar] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [enviando, setEnviando] = useState(false);
  const campoCantidad = useRef<HTMLInputElement>(null);
  const campoSacar = useRef<HTMLInputElement>(null);
  const campoPrecio = useRef<HTMLInputElement>(null);

  const n = leerNumero(cantidad);
  const enElEnvio = delEnvio?.cantidad ?? 0;
  const falta = n > 0 ? sacarDelEnvio(n, disponible, enElEnvio) : null;
  const quedaEnElEnvio = enElEnvio - (falta ?? 0);
  const errorCantidad = cantidad.trim() === '' ? null
    : !(n > 0) ? 'Escribe cuánto vendiste: más de 0.'
    : n > disponible && !falta ? comoMucho(disponible, enOferta, enElEnvio, unidad) : null;
  const ayudaCantidad = errorCantidad ?? (n > 0 ? aviso?.(n) : null)
    ?? (disponible > 0 || !enElEnvio ? `Te quedan ${cantidadCon(disponible, unidad)} por vender.` : `Puedes sacar hasta ${cantidadCon(enElEnvio, unidad)} de lo que mandas al almacén.`);
  const precioNumero = leerNumero(precio);
  const conPrecio = precio.trim() !== '';
  const errorPrecio = conPrecio && !(precioNumero > 0) ? 'El precio debe ser mayor a 0, o déjalo vacío.' : null;
  const total = conPrecio && !errorPrecio && n > 0 ? Math.round(n * precioNumero * 100) / 100 : null;

  async function guardar(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!(n > 0) || errorCantidad) { campoCantidad.current?.focus(); return; }
    if (falta && !sacar) { setFaltaMarcar(true); campoSacar.current?.focus(); return; }
    if (errorPrecio) { campoPrecio.current?.focus(); return; }
    setEnviando(true);
    setError(null);
    let sacado = false;
    try {
      const vendida = Math.round(n * 100) / 100;
      if (falta && delEnvio) {
        const yaSeVe = await delEnvio.dejarEn(quedaEnElEnvio);
        sacado = true;
        if (!yaSeVe) throw new Error('Todavía se está actualizando: espera un momento y guárdala otra vez.');
      }
      await antesDeAnotar?.(vendida);
      const { estado } = await productos.fuera.registrarVenta(p.id, {
        cantidad: vendida,
        precio_unitario: conPrecio ? Math.round(precioNumero * 100) / 100 : null,
        fecha_venta: fecha || null,
      });
      const queda = !sacado ? '' : quedaEnElEnvio > 0 ? `. Ahora mandas ${cantidadCon(quedaEnElEnvio, unidad)} al almacén`
        : estado === 'borrador' ? `. ${p.nombre} volvió a tus borradores` : '. Ya no mandas nada al almacén';
      toast(estado === 'cerrado'
        ? 'Listo: vendiste todo por tu cuenta. Salió de tus borradores y tus ventas quedan en «Mis productos».'
        : `Venta anotada: ${cantidadCon(vendida, unidad)} vendidos por tu cuenta${queda}`);
      alTerminar(true);
    } catch (err) {
      // Lo escrito se queda: solo se muestra por qué no se pudo.
      const motivo = (err as Error).message || 'No se pudo anotar la venta.';
      setError(motivo);
      setEnviando(false);
      if (sacado) { // el envío ya bajó: la tarjeta se pone al día (y puede irse a los borradores con este formulario)
        toast(`Ya sacamos ${cantidadCon(falta ?? 0, unidad)} de lo que mandas al almacén, pero la venta no se anotó. ${motivo}`, 'error');
        delEnvio?.recargar();
      }
    }
  }

  return (
    <form className="fuera-form" id={`${id}-form`} noValidate onSubmit={(e) => { void guardar(e); }} aria-labelledby={`${id}-titulo`}>
      <h6 id={`${id}-titulo`}><i className="ti ti-receipt" aria-hidden="true" /> Anotar una venta por tu cuenta</h6>
      <label htmlFor={`${id}-cantidad`}>¿Cuánto vendiste? ({unidad})
        <input ref={campoCantidad} id={`${id}-cantidad`} type="number" inputMode="decimal" min="0.01" max={disponible + enElEnvio} step="0.01" required autoFocus
          aria-invalid={Boolean(errorCantidad)} aria-describedby={`${id}-cantidad-ayuda`} disabled={enviando} value={cantidad} onChange={(e) => setCantidad(e.target.value)} />
        <span className={`fuera-ayuda${errorCantidad ? ' error' : ''}`} id={`${id}-cantidad-ayuda`} aria-live="polite">{ayudaCantidad}</span>
      </label>
      {falta && delEnvio && (
        <div className={`sacar-envio${sacar ? ' marcado' : faltaMarcar ? ' error' : ''}`}>
          <label className="sacar-envio-casilla">
            <input ref={campoSacar} type="checkbox" checked={sacar} disabled={enviando} aria-describedby={`${id}-sacar`} aria-invalid={faltaMarcar && !sacar}
              onChange={(e) => { setSacar(e.target.checked); setFaltaMarcar(false); }} />
            <strong>Sacar {cantidadCon(falta, unidad)} de lo que mandas al almacén</strong>
          </label>
          <div className="sacar-envio-detalle" id={`${id}-sacar`}>
            <p>Todavía {falta === 1 ? 'lo tienes' : 'los tienes'} tú. {quedaEnElEnvio > 0 ? <>Mandarías <strong>{cantidadCon(quedaEnElEnvio, unidad)}</strong> en vez de {cantidadCon(enElEnvio, unidad)}.</> : 'Ya no mandarías nada.'}</p>
            <QuePasa lista={delEnvio.quePasa(quedaEnElEnvio)} />
            {faltaMarcar && !sacar && <p className="fuera-ayuda error" role="alert">Marca la casilla para sacar lo que falta{disponible > 0 && `, o anota como mucho ${cantidadCon(disponible, unidad)}`}.</p>}
          </div>
        </div>
      )}
      <label htmlFor={`${id}-precio`}><span>¿A cuánto cada {unidadPlural(unidad, 1)}? <span className="borrador-opcional">(opcional)</span></span>
        <input ref={campoPrecio} id={`${id}-precio`} type="number" inputMode="decimal" min="0.01" step="0.01" placeholder="S/ 0.00"
          aria-invalid={Boolean(errorPrecio)} aria-describedby={`${id}-precio-ayuda`} disabled={enviando} value={precio} onChange={(e) => setPrecio(e.target.value)} />
        <span className={`fuera-ayuda${errorPrecio ? ' error' : ''}`} id={`${id}-precio-ayuda`} aria-live="polite">
          {errorPrecio ?? (total != null ? <>Total de la venta: <strong>{formatearMoneda(total)}</strong></> : 'Con el precio sabrás cuánto ganaste de verdad con tu cosecha.')}
        </span>
      </label>
      <label htmlFor={`${id}-fecha`}>¿Qué día la vendiste?
        <input id={`${id}-fecha`} type="date" max={hoy} min={fechaIso(sumarDias(new Date(), -ANTIGUEDAD_MAXIMA_DIAS))} disabled={enviando} value={fecha} onChange={(e) => setFecha(e.target.value)} />
      </label>
      {error && <p className="fuera-error" role="alert">{error}</p>}
      <div className="fuera-form-acciones">
        <button type="button" className="btn btn-ghost fuera-btn" disabled={enviando} onClick={() => alTerminar(false)}>Cancelar</button>
        <button type="submit" className="btn btn-primary fuera-btn" disabled={enviando || Boolean(errorCantidad) || Boolean(errorPrecio)}>
          <i className="ti ti-check" aria-hidden="true" /> {enviando ? 'Guardando…' : 'Guardar venta'}
        </button>
      </div>
    </form>
  );
}

function FormRetiro({ p, alTerminar }: { p: ProductoMio; alTerminar: (pedido: boolean) => void }) {
  const id = useId();
  const unidad = p.unidad_medida || 'kg';
  const stock = Math.max(0, Number(p.stock ?? 0));
  const [cantidad, setCantidad] = useState('');
  // Los días se fijan al abrir el formulario (en hora de Perú, como los valida el servidor). Si pasa la medianoche con él
  // abierto, el servidor rechaza el día que ya pasó y el mensaje pide elegir otro.
  const [dias] = useState(diasParaRecoger);
  const [dia, setDia] = useState<string | null>(null);
  const [faltaDia, setFaltaDia] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [enviando, setEnviando] = useState(false);
  const campo = useRef<HTMLInputElement>(null);
  const primerDia = useRef<HTMLInputElement>(null);
  const n = leerNumero(cantidad);
  const errorCantidad = cantidad.trim() === '' ? null
    : !Number.isInteger(n) || n < 1 ? `Escribe una cantidad entera, desde 1 ${unidadPlural(unidad, 1)}.`
    : n > stock ? `En el almacén hay ${cantidadCon(stock, unidad)} a la venta: retira esa cantidad o menos.` : null;

  async function pedir(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!Number.isInteger(n) || errorCantidad) { campo.current?.focus(); return; }
    // Sin día elegido no se adivina uno: si eligiéramos hoy y no puede venir, vencería esta misma noche.
    if (!dia) { setFaltaDia(true); primerDia.current?.focus(); return; }
    setEnviando(true);
    setError(null);
    try {
      await productos.fuera.pedirRetiro(p.id, n, dia);
      toast(`Retiro pedido: recoge ${cantidadCon(n, unidad)} en el almacén ${cuandoEs(dia)}`);
      alTerminar(true);
    } catch (err) {
      setError((err as Error).message || 'No se pudo pedir el retiro.');
      setEnviando(false);
    }
  }

  return (
    <form className="fuera-form" noValidate onSubmit={(e) => { void pedir(e); }} aria-labelledby={`${id}-titulo`}>
      <h6 id={`${id}-titulo`}><i className="ti ti-building-warehouse" aria-hidden="true" /> Retirar del almacén</h6>
      <p className="fuera-form-intro">Si no se vende y temes que se malogre, sácalo y véndelo tú. Lo que retires deja de venderse en ChakraShop en el acto, y lo recoges en el almacén.</p>
      <label htmlFor={`${id}-cantidad`}>¿Cuánto quieres sacar? ({unidad})
        <input ref={campo} id={`${id}-cantidad`} type="number" inputMode="numeric" min="1" max={stock} step="1" required autoFocus
          aria-invalid={Boolean(errorCantidad)} aria-describedby={`${id}-cantidad-ayuda`} disabled={enviando} value={cantidad} onChange={(e) => setCantidad(e.target.value)} />
        <span className={`fuera-ayuda${errorCantidad ? ' error' : ''}`} id={`${id}-cantidad-ayuda`} aria-live="polite">{errorCantidad ?? `Hay ${cantidadCon(stock, unidad)} a la venta en el almacén.`}</span>
      </label>
      <fieldset className={`dia-recojo${faltaDia ? ' dia-recojo--error' : ''}`} disabled={enviando} aria-describedby={`${id}-dia-ayuda`}>
        <legend>¿Qué día pasas a recogerlo?</legend>
        <div className="dia-recojo-fichas">
          {dias.map((d, i) => {
            const ficha = fichaDeDia(d);
            return (
              <label key={d} className="dia-ficha">
                <input ref={i === 0 ? primerDia : undefined} type="radio" name={`${id}-dia`} value={d} checked={dia === d} aria-label={ficha.nombre}
                  onChange={() => { setDia(d); setFaltaDia(false); }} />
                <span className="dia-ficha-arriba" aria-hidden="true">{ficha.arriba}</span>
                <span className="dia-ficha-numero" aria-hidden="true">{ficha.numero}</span>
                <span className="dia-ficha-mes" aria-hidden="true">{ficha.mes}</span>
              </label>
            );
          })}
        </div>
        <span className={`fuera-ayuda${faltaDia ? ' error' : ''}`} id={`${id}-dia-ayuda`} aria-live="polite">
          {faltaDia ? 'Elige el día en que pasas a recogerlo.'
            : dia ? <>Recógelo <strong>{cuandoEs(dia)}</strong>. Si no lo recoges ese día, vuelve a la venta en ChakraShop.</>
              : `Hoy o hasta ${DIAS_PARA_RECOGER} días después. Si no lo recoges ese día, vuelve a la venta en ChakraShop.`}
        </span>
      </fieldset>
      {error && <p className="fuera-error" role="alert">{error}</p>}
      <div className="fuera-form-acciones">
        <button type="button" className="btn btn-ghost fuera-btn" disabled={enviando} onClick={() => alTerminar(false)}>Cancelar</button>
        <button type="submit" className="btn btn-primary fuera-btn" disabled={enviando || Boolean(errorCantidad)}>
          <i className="ti ti-check" aria-hidden="true" /> {enviando ? 'Pidiendo…' : 'Pedir retiro'}
        </button>
      </div>
    </form>
  );
}

// Lo que sigue a "Pedido el …" en el historial: el día de recojo mientras espera, o cómo terminó.
function cierreDelRetiro(r: RetiroAlmacen): string {
  if (r.estado === 'pendiente') return r.fecha_recojo ? ` · recógelo ${cuandoCorto(r.fecha_recojo)}` : '';
  if (r.estado === 'vencido') return r.fecha_recojo ? ` · no se recogió el ${diaCorto(r.fecha_recojo)}` : '';
  if (!r.fecha_resolucion) return '';
  return ` · ${r.estado === 'entregado' ? 'entregado' : 'cancelado'} el ${formatearFechaCortaServidor(r.fecha_resolucion)}`;
}

export function Historial({ datos, unidad, alAnular }: { datos: FueraDeProducto; unidad: string; alAnular: (ventaId: string) => Promise<boolean> }) {
  const { ventas, retiros } = datos;
  if (!ventas.length && !retiros.length) return <p className="muted fuera-vacio">Aún no anotaste ventas por tu cuenta ni retiros del almacén.</p>;
  return (
    <div className="fuera-historial">
      {ventas.length > 0 && (
        <section aria-label="Tus ventas por tu cuenta">
          <h6>Tus ventas por tu cuenta</h6>
          <ul>
            {ventas.map((v) => (
              <li key={v.id} className={v.anulada ? 'anulada' : ''}>
                <div className="fuera-item-fila">
                  <strong>{cantidadCon(v.cantidad, unidad)}</strong>
                  <span className="fuera-item-monto">{v.precio_unitario != null ? formatearMoneda(v.cantidad * v.precio_unitario) : 'Sin precio'}</span>
                </div>
                <div className="fuera-item-fila fuera-item-pie">
                  <span>{formatearFechaCorta(v.fecha_venta.slice(0, 10))}{v.precio_unitario != null && ` · ${formatearMoneda(v.precio_unitario)} c/u`}</span>
                  {v.anulada
                    ? <span className="pill pill-estado pill-cancelado">Anulada</span>
                    : <ConfirmarEnLinea texto="Anular" pregunta="¿Anular esta venta?" si="Sí, anular" alConfirmar={() => alAnular(v.id)} />}
                </div>
              </li>
            ))}
          </ul>
        </section>
      )}
      {retiros.length > 0 && (
        <section aria-label="Tus retiros del almacén">
          <h6>Tus retiros del almacén</h6>
          <ul>
            {retiros.map((r) => (
              <li key={r.id}>
                <div className="fuera-item-fila">
                  <strong>{cantidadCon(r.cantidad, unidad)}</strong>
                  <span className={`pill pill-estado pill-${r.estado}`}>{ESTADO_RETIRO[r.estado]}</span>
                </div>
                <div className="fuera-item-fila fuera-item-pie">
                  <span>Pedido el {formatearFechaCortaServidor(r.fecha_solicitud)}{cierreDelRetiro(r)}</span>
                </div>
                {r.estado === 'vencido' && <p className="fuera-item-nota">No lo recogiste ese día: volvió a la venta en ChakraShop.</p>}
                {r.nota && <p className="fuera-item-nota">{r.estado === 'cancelado' && r.resuelto_por_rol === 'admin' ? 'Motivo del almacén: ' : 'Nota: '}{r.nota}</p>}
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}

// Lo que anotó de un producto y cómo se anula una venta: lo usan el panel y el borrador (que lo pide solo al abrirlo).
export function useVentasPorMiCuenta(p: ProductoMio, activa = true) {
  const queryClient = useQueryClient();
  const clave = ['productor', 'fuera', p.id];
  const consulta = useQuery({ queryKey: clave, queryFn: () => productos.fuera.detalle(p.id), enabled: activa });

  // Tras cada cambio se recarga el detalle y la lista (el stock y los avisos de la tarjeta salen de ahí).
  async function recargar() {
    await Promise.all([clave, ['productor', 'mis-productos'], ['productor', 'recojos']].map((queryKey) => queryClient.invalidateQueries({ queryKey })));
  }
  async function anular(ventaId: string) {
    try {
      const { estado } = await productos.fuera.anularVenta(ventaId);
      toast(p.estado === 'cerrado' && estado === 'borrador'
        ? 'Venta anulada: esta cosecha volvió a tus borradores'
        : 'Venta anulada: lo vendido vuelve a lo que te queda por vender');
      await recargar();
      return true;
    } catch (err) {
      manejarError(err, 'anular la venta');
      return false;
    }
  }
  return { consulta, recargar, anular };
}

export function PanelFuera({ p, palabras }: { p: ProductoMio; palabras: Palabras }) {
  const id = useId();
  const { consulta, recargar, anular } = useVentasPorMiCuenta(p);
  const [abierto, setAbierto] = useState<'venta' | 'retiro' | null>(null);
  const unidad = p.unidad_medida || 'kg';
  const cerrado = p.estado === 'cerrado';
  const envio = consulta.data?.resumen.envio_en_camino ?? null;
  const losRecojos = useRecojos(Boolean(envio));
  const recojo = envio ? recojoDelEnvio(losRecojos.data ?? [], p.id, envio.id) : null;
  const delEnvio: DelEnvio | null = envio && losRecojos.isSuccess && puedeMandarMenos(recojo) ? {
    cantidad: envio.cantidad,
    quePasa: (queda) => quePasaAlMandarMenos(p, envio, recojo, queda),
    dejarEn: async (queda) => Boolean(await mandarMenos(envio, recojo, queda)),
    recargar: () => { void recargar(); },
  } : null;

  async function cancelarRetiro(retiroId: string) {
    try {
      await productos.fuera.cancelarRetiro(retiroId);
      toast('Retiro cancelado: vuelve a la venta en ChakraShop');
      await recargar();
      return true;
    } catch (err) {
      manejarError(err, 'cancelar el retiro');
      return false;
    }
  }
  function terminar(cambio: boolean) {
    setAbierto(null);
    if (cambio) void recargar();
  }

  let cuerpo: ReactNode;
  if (consulta.isLoading) cuerpo = <SkeletonFilas cantidad={2} />;
  else if (consulta.isError || !consulta.data) {
    cuerpo = (
      <p className="muted">No se pudo cargar lo que vendes por tu cuenta.{' '}
        <button type="button" className="btn btn-ghost btn-sm fuera-btn-chico" onClick={() => { void consulta.refetch(); }}>Reintentar</button>
      </p>
    );
  } else {
    const datos = consulta.data;
    const r = datos.resumen;
    const segmentos = segmentosDeCosecha(p, r);
    const pendiente = r.retiro_pendiente;
    const stock = Number(p.stock ?? 0);
    const puedeRetirar = p.estado === 'disponible' && stock > 0 && !pendiente;
    const sinPrecio = Math.max(0, Math.round((r.vendido - r.cantidad_con_precio) * 100) / 100);
    cuerpo = (
      <>
        {segmentos ? (
          <div className="fuera-reparto">
            <p className="fuera-reparto-total">{palabras.resumenCuanto} <strong>{cantidadCon(p.cantidad_cosechada ?? 0, unidad)}</strong></p>
            <BarraReparto segmentos={segmentos} />
            <ul className="fuera-leyenda" aria-label="En qué quedó tu cosecha">
              {segmentos.filter((s) => s.valor > 0 || !['retiro', 'entrego'].includes(s.clave)).map((s) => (
                <li key={s.clave}>
                  <span className={`fuera-punto ${s.clave}`} aria-hidden="true" />
                  <span className="fuera-leyenda-nombre">{s.etiqueta}</span>
                  <strong>{cantidadCon(s.valor, unidad)}</strong>
                </li>
              ))}
            </ul>
          </div>
        ) : (r.retirado > 0 || r.vendido > 0) && (
          // Producto de antes del cambio: salió con toda su cosecha, así que por su cuenta solo tiene lo retirado.
          <ul className="fuera-leyenda" aria-label="Lo que vendes por tu cuenta">
            <li><span className="fuera-punto retiro" aria-hidden="true" /><span className="fuera-leyenda-nombre">Retiraste del almacén</span><strong>{cantidadCon(r.retirado, unidad)}</strong></li>
            <li><span className="fuera-punto vendido" aria-hidden="true" /><span className="fuera-leyenda-nombre">Vendido por mi cuenta</span><strong>{cantidadCon(r.vendido, unidad)}</strong></li>
            <li><span className="fuera-punto queda" aria-hidden="true" /><span className="fuera-leyenda-nombre">Te queda por vender</span><strong>{cantidadCon(r.disponible, unidad)}</strong></li>
          </ul>
        )}

        {pendiente && (
          <div className="fuera-aviso" role="status">
            <i className="ti ti-building-warehouse" aria-hidden="true" />
            <div className="fuera-aviso-texto">
              <strong>Retiro pendiente: {cantidadCon(pendiente.cantidad, unidad)}</strong>
              {pendiente.fecha_recojo
                ? <span>Recógelo <strong>{cuandoEs(pendiente.fecha_recojo)}</strong> en el almacén. Mientras tanto ya no se vende en ChakraShop; si no lo recoges ese día, vuelve a la venta.</span>
                : <span>Recógelo en el almacén. Mientras tanto ya no se vende en ChakraShop.</span>}
            </div>
            <ConfirmarEnLinea texto="Cancelar retiro" pregunta="¿Cancelar? Vuelve a la venta." si="Sí, cancelar" alConfirmar={() => cancelarRetiro(pendiente.id)} />
          </div>
        )}

        {r.ingreso > 0 && (
          <p className="fuera-ingreso">
            <i className="ti ti-coin" aria-hidden="true" />
            <span>Ganaste <strong>{formatearMoneda(r.ingreso)}</strong> vendiendo por tu cuenta
              {r.precio_promedio != null && <> (en promedio {formatearMoneda(r.precio_promedio)} por {unidadPlural(unidad, 1)})</>}
              {sinPrecio > 0 && <>; {cantidadCon(sinPrecio, unidad)} sin precio</>}.</span>
          </p>
        )}

        {abierto === 'venta' && <FormVenta p={p} disponible={r.disponible} enOferta={r.oferta_directa?.stock ?? 0} delEnvio={delEnvio} alTerminar={terminar} />}
        {abierto === 'retiro' && <FormRetiro p={p} alTerminar={terminar} />}
        {abierto === null && !cerrado && (
          <div className="fuera-acciones">
            <button type="button" className="btn btn-primary fuera-btn btn-anotar-venta" disabled={r.disponible <= 0 && !delEnvio} aria-describedby={r.disponible <= 0 ? `${id}-sin-fuera` : undefined} onClick={() => setAbierto('venta')}>
              <i className="ti ti-receipt" aria-hidden="true" /> Anotar una venta
            </button>
            {puedeRetirar && (
              <button type="button" className="btn btn-outline fuera-btn" onClick={() => setAbierto('retiro')}>
                <i className="ti ti-building-warehouse" aria-hidden="true" /> Retirar del almacén
              </button>
            )}
          </div>
        )}
        {abierto === null && r.disponible <= 0 && (
          <p className="fuera-nota" id={`${id}-sin-fuera`}>
            {cerrado
              ? 'Ya vendiste todo por tu cuenta. Si te equivocaste, anula esa venta: la cosecha vuelve a tus borradores.'
              : delEnvio
                ? `Mandas al almacén ${cantidadCon(delEnvio.cantidad, unidad)} que todavía tienes tú. Si vendes una parte por tu cuenta, anótala y la sacamos de ahí.`
                : p.estado === 'disponible' && stock > 0
                  ? 'No te queda nada por vender por tu cuenta. Si no se vende en ChakraShop, retira una parte del almacén y véndela tú.'
                  : p.estado === 'en_transito'
                    ? 'No te queda nada por vender por tu cuenta. Cuando llegue al almacén podrás retirar una parte si no se vende.'
                    : 'No te queda nada por vender por tu cuenta.'}
          </p>
        )}

        <Historial datos={datos} unidad={unidad} alAnular={anular} />
      </>
    );
  }

  return (
    <div className="fuera-panel">
      <div className="fuera-cabeza">
        <h5><i className="ti ti-building-store" aria-hidden="true" /> {FORMAS_DE_VENTA.porMiCuenta}</h5>
        <p>Lo que vendes sin ChakraShop: en la feria, a tus vecinos o a tus clientes. {!cerrado && POR_QUE_ANOTAR}</p>
      </div>
      {cuerpo}
    </div>
  );
}
