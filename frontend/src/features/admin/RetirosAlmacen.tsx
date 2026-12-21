// ---- Retiros del almacén (2026-12-17): lo que un agricultor pidió sacar del almacén para venderlo por su cuenta, antes
// de que se malogre. El stock ya bajó al pedirlo; aquí el admin confirma que se lo entregó o lo cancela con un motivo que
// el agricultor ve (y la cantidad vuelve a la venta). Va debajo de los productos en tránsito: es el mismo almacén.
// Desde el 2026-12-21 cada retiro trae el día en que el agricultor pasa a recogerlo (hoy o hasta 7 días): los pendientes
// vienen por ese día y, si termina sin entrega, el retiro vence solo y vuelve a la venta (pestaña Vencidos).
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useId, useRef, useState, type FormEvent } from 'react';
import { productos, type EstadoRetiro, type RetiroAlmacen } from '../../api/productos';
import { SkeletonFilas } from '../../components/SkeletonFilas';
import { manejarError, toast } from '../../components/Toast';
import { cuandoEs, diaLargo, diasHasta } from '../../lib/diaDeRecojo';
import { formatearFechaServidor } from '../../lib/formato';
import { unidadPlural } from '../../lib/productos';
import { Vacio } from './comun';

// Mismo tope que el servidor (NOTA_RETIRO_MAXIMO).
const NOTA_MAXIMA = 300;
const FILTROS: { estado: EstadoRetiro; etiqueta: string }[] = [
  { estado: 'pendiente', etiqueta: 'Por entregar' },
  { estado: 'entregado', etiqueta: 'Entregados' },
  { estado: 'cancelado', etiqueta: 'Cancelados' },
  { estado: 'vencido', etiqueta: 'Vencidos' },
];
const PILL: Record<EstadoRetiro, { icono: string; texto: string }> = {
  pendiente: { icono: 'clock', texto: 'Por entregar' },
  entregado: { icono: 'circle-check', texto: 'Entregado' },
  cancelado: { icono: 'circle-x', texto: 'Cancelado' },
  vencido: { icono: 'clock-x', texto: 'Venció' },
};
const VACIO: Record<EstadoRetiro, string> = {
  pendiente: 'No hay retiros por entregar',
  entregado: 'Aún no hay retiros entregados',
  cancelado: 'No hay retiros cancelados',
  vencido: 'No hay retiros vencidos',
};

const cantidad = (n: number | null | undefined, unidad: string | null | undefined) => `${Number(n ?? 0).toLocaleString('es-PE')} ${unidadPlural(unidad, Number(n ?? 0))}`;

export const useRetirosAlmacen = (estado: EstadoRetiro) => useQuery({ queryKey: ['admin', 'retiros', estado], queryFn: () => productos.retiros.listar(estado) });

function AccionesRetiro({ r }: { r: RetiroAlmacen }) {
  const queryClient = useQueryClient();
  const id = useId();
  const [modo, setModo] = useState<'entregar' | 'cancelar'>('entregar');
  const [nota, setNota] = useState('');
  const [motivo, setMotivo] = useState('');
  const [errorMotivo, setErrorMotivo] = useState(false);
  const [enviando, setEnviando] = useState(false);
  const campoMotivo = useRef<HTMLInputElement>(null);

  async function terminar(accion: () => Promise<RetiroAlmacen>, mensaje: string, contexto: string) {
    setEnviando(true);
    try {
      await accion();
      toast(mensaje);
      // Sale de "por entregar" y aparece en su pestaña; el catálogo cambia si se canceló (vuelve el stock).
      await queryClient.invalidateQueries({ queryKey: ['admin', 'retiros'] });
      void queryClient.invalidateQueries({ queryKey: ['catalogo'] });
    } catch (err) {
      manejarError(err, contexto);
      setEnviando(false);
    }
  }
  function entregar(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    void terminar(() => productos.retiros.entregar(r.id, nota.trim() || undefined), `Entregado: ${cantidad(r.cantidad, r.unidad_medida)} de ${r.producto_nombre ?? 'su producto'} a ${r.productor_nombre ?? 'su productor'}`, 'marcar el retiro como entregado');
  }
  function cancelar(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!motivo.trim()) { setErrorMotivo(true); campoMotivo.current?.focus(); return; }
    void terminar(() => productos.fuera.cancelarRetiro(r.id, motivo.trim()), `Retiro cancelado: ${cantidad(r.cantidad, r.unidad_medida)} vuelven a la venta`, 'cancelar el retiro');
  }

  if (modo === 'cancelar') {
    return (
      <form className="retiro-form retiro-form-cancelar" noValidate onSubmit={cancelar}>
        <label htmlFor={`${id}-motivo`}>¿Por qué se cancela? <span className="retiro-form-aviso">El agricultor lo verá.</span>
          <input ref={campoMotivo} id={`${id}-motivo`} type="text" maxLength={NOTA_MAXIMA} required autoFocus autoComplete="off" placeholder="Ej.: El almacén no abre ese día"
            aria-invalid={errorMotivo} aria-describedby={errorMotivo ? `${id}-motivo-error` : undefined} disabled={enviando}
            value={motivo} onChange={(e) => { setMotivo(e.target.value); if (e.target.value.trim()) setErrorMotivo(false); }} />
          {errorMotivo && <span className="retiro-form-error" id={`${id}-motivo-error`} role="alert">Escribe el motivo para cancelar.</span>}
        </label>
        <div className="retiro-form-acciones">
          <button type="button" className="btn btn-ghost" disabled={enviando} onClick={() => { setModo('entregar'); setErrorMotivo(false); }}>Volver</button>
          <button type="submit" className="btn btn-danger" disabled={enviando}><i className="ti ti-circle-x" aria-hidden="true" /> Cancelar retiro</button>
        </div>
      </form>
    );
  }
  return (
    <form className="retiro-form" noValidate onSubmit={entregar}>
      <label htmlFor={`${id}-nota`}><span>Nota <span className="borrador-opcional">(opcional)</span></span>
        <input id={`${id}-nota`} type="text" maxLength={NOTA_MAXIMA} autoComplete="off" placeholder="Ej.: Lo recogió su hijo" disabled={enviando} value={nota} onChange={(e) => setNota(e.target.value)} />
      </label>
      <div className="retiro-form-acciones">
        <button type="button" className="btn btn-ghost" disabled={enviando} onClick={() => setModo('cancelar')}>Cancelar retiro</button>
        <button type="submit" className="btn btn-primary" disabled={enviando}><i className="ti ti-package-export" aria-hidden="true" /> Ya se lo entregué</button>
      </div>
    </form>
  );
}

// Cuándo pasa a recogerlo, en palabras; hoy y mañana resaltados (son los que vencen primero).
function DiaDeRecojo({ dia }: { dia: string }) {
  const faltan = diasHasta(dia);
  const clase = faltan <= 0 ? ' retiro-dia--hoy' : faltan === 1 ? ' retiro-dia--manana' : '';
  return (
    <p className={`retiro-dia${clase}`}>
      <i className="ti ti-calendar-event" aria-hidden="true" />
      <span>Pasa a recogerlo <strong>{cuandoEs(dia)}</strong>{faltan <= 1 && ` (${diaLargo(dia)})`}</span>
    </p>
  );
}

function TarjetaRetiro({ r, indice }: { r: RetiroAlmacen; indice: number }) {
  const pill = PILL[r.estado];
  const dato = (etiqueta: string, valor: string) => <div className="perfil-dato"><span className="perfil-dato-label">{etiqueta}</span><span className="perfil-dato-valor">{valor}</span></div>;
  const cierre = r.estado === 'entregado' ? 'Entregado' : r.estado === 'vencido' ? 'Volvió a la venta' : 'Cancelado';
  return (
    <div className={`pedido-card retiro-card retiro-${r.estado}`} style={{ animationDelay: `${Math.min(indice, 12) * 35}ms` }} data-retiro-id={r.id}>
      <div className="pedido-card-header">
        <h4>{r.producto_nombre ?? 'Producto'}</h4>
        <span className={`pill pill-estado pill-${r.estado}`}><i className={`ti ti-${pill.icono}`} aria-hidden="true" /> {pill.texto}</span>
      </div>
      <p className="retiro-cantidad"><strong>{cantidad(r.cantidad, r.unidad_medida)}</strong> para {r.productor_nombre ?? 'el productor'}</p>
      {r.estado === 'pendiente' && r.fecha_recojo && <DiaDeRecojo dia={r.fecha_recojo} />}
      <div className="perfil-datos-grid">
        {dato('Lo pidió', formatearFechaServidor(r.fecha_solicitud))}
        {r.estado === 'pendiente' && dato('Sigue a la venta', cantidad(r.stock, r.unidad_medida))}
        {r.estado !== 'pendiente' && r.fecha_recojo && dato('Día de recojo', diaLargo(r.fecha_recojo))}
        {r.fecha_resolucion && dato(cierre, formatearFechaServidor(r.fecha_resolucion))}
        {r.estado === 'cancelado' && dato('Lo canceló', r.resuelto_por_rol === 'admin' ? 'El almacén' : 'El agricultor')}
      </div>
      {r.nota && <p className="retiro-nota"><i className="ti ti-note" aria-hidden="true" /> {r.nota}</p>}
      {r.estado === 'pendiente' && <AccionesRetiro r={r} />}
    </div>
  );
}

export function RetirosAlmacen() {
  const [estado, setEstado] = useState<EstadoRetiro>('pendiente');
  const consulta = useRetirosAlmacen(estado);
  const lista = consulta.data ?? [];
  return (
    <section className="retiros-almacen" aria-labelledby="retiros-almacen-titulo">
      <div className="section-header inner ventas-encabezado">
        <h3 id="retiros-almacen-titulo"><i className="ti ti-package-export" /> Retiros del almacén</h3>
        <div className="ventas-periodo" role="group" aria-label="Qué retiros ver">
          {FILTROS.map((f) => <button key={f.estado} type="button" className="ventas-periodo-btn" aria-pressed={estado === f.estado} onClick={() => setEstado(f.estado)}>{f.etiqueta}</button>)}
        </div>
      </div>
      <p className="muted ventas-intro">Lo que un agricultor pidió sacar del almacén para venderlo por su cuenta, y el día en que pasa a recogerlo. Ya no se vende en ChakraShop: entrégaselo cuando venga, o cancélalo y vuelve a la venta. Si no viene ese día, el retiro vence solo y vuelve a la venta.</p>
      <div id="retiros-almacen-lista" className="grid-admin">
        {consulta.isLoading ? <SkeletonFilas cantidad={2} /> : lista.map((r, i) => <TarjetaRetiro key={r.id} r={r} indice={i} />)}
      </div>
      {consulta.isError && <p className="muted">No se pudieron cargar los retiros: {(consulta.error as Error).message}</p>}
      {consulta.data && !lista.length && (
        <Vacio icono="package-off" titulo={VACIO[estado]} />
      )}
    </section>
  );
}
