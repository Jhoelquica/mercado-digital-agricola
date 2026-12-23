// ---- Devoluciones por hacer (2026-12-23): lo que un comprador pagó por transferencia y hay que devolverle porque su
// pedido se canceló. Culqi no puede devolverlo: lo hace un admin desde el banco y lo anota aquí con el número de operación
// y el día; el comprador recibe el aviso. Va debajo de las transferencias por revisar: es el mismo dinero, de vuelta.
import { useEffect, useId, useRef, useState, type FormEvent } from 'react';
import { useLocation } from 'react-router';
import { ApiError } from '../../api/errors';
import { pagos, type DevolucionAMano } from '../../api/pagos';
import { SkeletonFilas } from '../../components/SkeletonFilas';
import { manejarError, toast } from '../../components/Toast';
import { diaEnPeru } from '../../lib/diaDeRecojo';
import { formatearDia, formatearFechaCortaServidor, formatearMoneda, parsearFechaServidor } from '../../lib/formato';
import { copiarAlPortapapeles, EncabezadoSeccion, MensajeError, useDevoluciones, useRefrescarAdmin, Vacio, VisorDocumento, type DevolucionPendiente } from './comun';

// El mismo formato que valida el servidor (NUMERO_OPERACION en pagos/main.py).
const OPERACION_VALIDA = /^[A-Za-z0-9-]{4,30}$/;
const MS_DIA = 86_400_000;

function FormHecha({ d, alCerrar }: { d: DevolucionPendiente; alCerrar: () => void }) {
  const refrescar = useRefrescarAdmin();
  const id = useId();
  const hoy = diaEnPeru();
  const [operacion, setOperacion] = useState('');
  const [fecha, setFecha] = useState(hoy);
  const [errores, setErrores] = useState<{ operacion?: string; fecha?: string; general?: string }>({});
  const [enviando, setEnviando] = useState(false);
  const campoOperacion = useRef<HTMLInputElement>(null);
  const campoFecha = useRef<HTMLInputElement>(null);
  const canceladoEl = diaEnPeru(0, parsearFechaServidor(d.desde).getTime());

  async function anotar(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const numero = operacion.trim();
    const problemas: typeof errores = {};
    if (!OPERACION_VALIDA.test(numero)) problemas.operacion = 'Escribe el número de operación que te dio tu banco: de 4 a 30 letras o números, sin espacios.';
    if (!fecha) problemas.fecha = 'Elige el día en que la hiciste.';
    else if (fecha > hoy) problemas.fecha = 'Ese día todavía no llega: anótala cuando ya hayas transferido.';
    else if (fecha < canceladoEl) problemas.fecha = `El pedido se canceló el ${formatearDia(canceladoEl)}: no puede ser de antes.`;
    setErrores(problemas);
    if (problemas.operacion) { campoOperacion.current?.focus(); return; }
    if (problemas.fecha) { campoFecha.current?.focus(); return; }
    setEnviando(true);
    try {
      await pagos.admin.anotarDevolucion(d.pedido_id, { numero_operacion: numero, fecha });
      toast(`Devolución de ${formatearMoneda(d.monto)} anotada: el comprador recibe el aviso.`);
      await refrescar('devoluciones');
    } catch (err) {
      setEnviando(false);
      if (err instanceof ApiError && err.status === 422) { setErrores({ general: err.message }); return; }
      manejarError(err, 'anotar la devolución');
      if (err instanceof ApiError && err.status === 409) void refrescar('devoluciones'); // ya la anotó otro admin
    }
  }

  const error = (campo: 'operacion' | 'fecha') => errores[campo]
    && <span id={`${id}-${campo}-error`} className="form-entrega-mensaje error" role="alert"><i className="ti ti-alert-circle" aria-hidden="true" /> {errores[campo]}</span>;
  return (
    <form className="form-rechazar-transferencia form-resolver-caso form-devolucion" noValidate aria-label={`Anotar la devolución del pedido ${d.pedido_id.slice(0, 8)}`} onSubmit={(e) => { void anotar(e); }}>
      <label>N.º de operación de tu transferencia
        <input ref={campoOperacion} name="numero_operacion" type="text" className="perfil-dato-mono" autoComplete="off" autoFocus spellCheck={false} maxLength={30} placeholder="Ej.: 12345678" disabled={enviando}
          value={operacion} onChange={(e) => { setOperacion(e.target.value); setErrores({}); }}
          aria-invalid={Boolean(errores.operacion)} aria-describedby={errores.operacion ? `${id}-operacion-error` : undefined} />
        {error('operacion')}
      </label>
      <label>¿Qué día la hiciste?
        <input ref={campoFecha} name="fecha" type="date" min={canceladoEl} max={hoy} disabled={enviando}
          value={fecha} onChange={(e) => { setFecha(e.target.value); setErrores({}); }}
          aria-invalid={Boolean(errores.fecha)} aria-describedby={errores.fecha ? `${id}-fecha-error` : undefined} />
        {error('fecha')}
      </label>
      <MensajeError texto={errores.general ?? null} />
      <div className="tarjeta-acciones">
        <button type="button" className="btn btn-ghost btn-devolucion-volver" disabled={enviando} onClick={alCerrar}>Todavía no</button>
        <button type="submit" className="btn btn-primary btn-devolucion-anotar" disabled={enviando}>{enviando ? <><i className="ti ti-loader-2 icono-girando" aria-hidden="true" /> Anotando…</> : `Ya devolví ${formatearMoneda(d.monto)}`}</button>
      </div>
    </form>
  );
}

function TarjetaDevolucion({ d, indice }: { d: DevolucionPendiente; indice: number }) {
  const [anotando, setAnotando] = useState(false);
  const [verConstancia, setVerConstancia] = useState(false);
  const [cargada, setCargada] = useState(false);
  const corto = d.pedido_id.slice(0, 8);
  const dias = Math.floor((Date.now() - parsearFechaServidor(d.desde).getTime()) / MS_DIA);
  const telefono = d.pedido?.comprador_telefono;
  return (
    <div className="pedido-card transferencia-card devolucion-card" style={{ animationDelay: `${Math.min(indice, 12) * 35}ms` }} data-pedido-id={d.pedido_id}>
      <div className="pedido-card-header">
        <h4>Pedido #{corto}</h4>
        {d.atrasada
          ? <span className="pill pill-estado pill-rechazado"><i className="ti ti-clock-exclamation" aria-hidden="true" /> Lleva {dias} días</span>
          : <span className="pill pill-estado pill-pendiente"><i className="ti ti-hourglass" aria-hidden="true" /> Por devolver</span>}
      </div>
      <div className="transferencia-card-monto"><span>Hay que devolver</span><strong>{formatearMoneda(d.monto)}</strong></div>
      <div className="perfil-datos-grid">
        <div className="perfil-dato"><span className="perfil-dato-label">Comprador</span><span className="perfil-dato-valor">{d.pedido?.comprador_nombre || '—'}{telefono && <><br /><a href={`tel:${telefono.replace(/\D/g, '')}`}>{telefono}</a></>}</span></div>
        <div className="perfil-dato"><span className="perfil-dato-label">Se canceló</span><span className="perfil-dato-valor">{formatearFechaCortaServidor(d.desde)}</span></div>
      </div>
      {d.numero_operacion && (
        <div className="pph-medio">
          <i className="ti ti-building-bank" aria-hidden="true" />
          <div><span>Pagó con la operación</span><strong className="perfil-dato-mono">{d.numero_operacion}</strong></div>
          <button type="button" className="btn btn-ghost btn-sm btn-copiar" aria-label={`Copiar la operación con que pagó el pedido ${corto}`} onClick={() => { void copiarAlPortapapeles(d.numero_operacion!); }}><i className="ti ti-copy" aria-hidden="true" /></button>
        </div>
      )}
      {d.motivo && <p className="muted devolucion-motivo">Motivo: {d.motivo}</p>}
      {d.tiene_constancia && (
        <>
          <button type="button" className="btn btn-outline btn-ver-constancia" aria-expanded={verConstancia} onClick={() => { setVerConstancia(!verConstancia); setCargada(true); }}><i className="ti ti-receipt" aria-hidden="true" /> Ver su constancia</button>
          <div className={`transferencia-constancia ${verConstancia ? '' : 'hidden'}`}>
            {cargada && <VisorDocumento cargar={() => pagos.admin.constancia(d.pedido_id)} titulo="la constancia" descripcion={`Constancia con que se pagó el pedido #${corto}`} soloImagen />}
          </div>
        </>
      )}
      {anotando
        ? <FormHecha d={d} alCerrar={() => setAnotando(false)} />
        : <div className="tarjeta-acciones"><button type="button" className="btn btn-primary btn-devolucion-hecha" onClick={() => setAnotando(true)}><i className="ti ti-check" aria-hidden="true" /> Ya la devolví</button></div>}
    </div>
  );
}

function Hechas({ hechas }: { hechas: DevolucionAMano[] }) {
  return (
    <div className="card-panel pph-historial">
      <h4><i className="ti ti-history" aria-hidden="true" /> Devoluciones ya hechas</h4>
      <div id="devoluciones-hechas" className="tabla-wrap">
        <table className="tabla-simple tabla-ganancias">
          <thead><tr><th>Día</th><th>Pedido</th><th className="num">Monto</th><th>Operación</th></tr></thead>
          <tbody>
            {hechas.map((d) => (
              <tr key={d.pedido_id} data-pedido-id={d.pedido_id}>
                <td data-etiqueta="Día">{formatearDia(d.devuelta_el)}</td>
                <td data-etiqueta="Pedido">#{d.pedido_id.slice(0, 8)}</td>
                <td data-etiqueta="Monto" className="num">{formatearMoneda(d.monto)}</td>
                <td data-etiqueta="Operación">{d.operacion_de_la_devolucion}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function DevolucionesPorHacer() {
  const consulta = useDevoluciones();
  const refrescar = useRefrescarAdmin();
  const { hash } = useLocation();
  const seccion = useRef<HTMLElement>(null);
  const cargada = Boolean(consulta.data);
  // Desde el aviso o desde Inicio se llega directo aquí, aunque quede debajo de las transferencias por revisar.
  useEffect(() => {
    if (cargada && hash === '#devoluciones') seccion.current?.scrollIntoView({ block: 'start' });
  }, [cargada, hash]);
  const { pendientes = [], hechas = [], dias_para_devolver: plazo } = consulta.data ?? {};
  return (
    <section ref={seccion} id="devoluciones" className="seccion-devoluciones" aria-labelledby="titulo-devoluciones">
      <EncabezadoSeccion icono="receipt-refund" titulo={<span id="titulo-devoluciones">Devoluciones por hacer{pendientes.length > 0 && ` (${pendientes.length})`}</span>} alRefrescar={() => { void refrescar('devoluciones'); }} />
      <p className="muted admin-nota">Pedidos cancelados que se pagaron por transferencia: Culqi no devuelve ese dinero. Transfiérelo tú a la misma cuenta con que pagaron (está en su constancia){plazo ? `, en ${plazo} días como máximo,` : ''} y anótalo aquí: el comprador recibe el aviso con tu número de operación.</p>
      <div id="devoluciones-lista" className="grid-admin">{consulta.isLoading ? <SkeletonFilas cantidad={1} /> : pendientes.map((d, i) => <TarjetaDevolucion key={d.pedido_id} d={d} indice={i} />)}</div>
      {cargada && !pendientes.length && <Vacio icono="receipt-refund" titulo="No hay devoluciones por hacer" detalle="Si se cancela un pedido pagado por transferencia, aparece acá." />}
      {hechas.length > 0 && <Hechas hechas={hechas} />}
    </section>
  );
}
