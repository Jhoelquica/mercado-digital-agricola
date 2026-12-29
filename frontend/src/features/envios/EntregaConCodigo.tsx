// Lo que comparten quienes entregan un pedido, el repartidor y el agricultor que lo lleva él mismo: el contacto del
// comprador, los pasos con el botón del que sigue y la entrega con el código del comprador y una foto.
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react';
import { ApiError } from '../../api/errors';
import { transporte } from '../../api/transporte';
import { manejarError, toast } from '../../components/Toast';
import { siguienteEstadoEnvio } from '../../lib/reglas';
import { obtenerUbicacionActual } from '../../lib/ubicacion';
import { SelectorFoto } from './SelectorFoto';

// El teléfono del comprador (obligatorio al pedir): los pedidos anteriores pueden no tenerlo.
export function ContactoComprador({ nombre, telefono }: { nombre: string | null | undefined; telefono: string | null | undefined }) {
  const numero = String(telefono || '').replace(/\D/g, '');
  if (!numero) return null;
  return (
    <div className="envio-contacto">
      <span className="envio-contacto-nombre"><i className="ti ti-user" aria-hidden="true" /> {nombre || 'Comprador'}</span>
      <a className="btn btn-outline btn-sm envio-contacto-llamar" href={`tel:${numero}`} aria-label={`Llamar a ${nombre || 'quien compró'}: ${numero}`}><i className="ti ti-phone" aria-hidden="true" /> {numero}</a>
    </div>
  );
}

const ETIQUETAS_PASO: Record<string, string> = { asignado: 'Asignado', pendiente_entrega_directa: 'Por llevar', en_camino: 'En camino', entregado: 'Entregado', en_agencia: 'En la agencia' };

// H11 (validación con usuarios del 2026-10-13, R03): los pasos a la vista, qué hacer ahora y UN botón con el estado que
// sigue. "Entregado" abre el formulario del código + foto; "En la agencia" es el despacho con la guía (`extra`).
const GUIAS: Record<string, { boton?: string; icono?: string; guia: string }> = {
  en_camino: { boton: 'Ya salí: marcar «En camino»', icono: 'truck-delivery', guia: 'Cuando salgas del almacén con el pedido, toca «Ya salí»: el comprador verá que va en camino.' },
  entregado: { boton: 'Ya llegué: entregar con código y foto', icono: 'package', guia: 'Al llegar, toca «Ya llegué», pídele al comprador su código de 4 dígitos y toma una foto de la entrega.' },
  en_agencia: { guia: 'Cuando lo dejes en la agencia, toca «Dejé el pedido en la agencia» y registra la guía.' },
};

interface PropsPasos {
  envio: { id: string; estado?: string | null };
  estados: string[];
  extra?: ReactNode;
  formularioAbierto: boolean;
  alAbrirFormulario: () => void;
  alCambiar: () => Promise<unknown>;
}

export function PasosDelEnvio({ envio, estados, extra, formularioAbierto, alAbrirFormulario, alCambiar }: PropsPasos) {
  const [moviendo, setMoviendo] = useState(false);
  const actual = estados.indexOf(envio.estado || '');
  const siguiente = siguienteEstadoEnvio(envio.estado, estados);
  const paso = siguiente ? GUIAS[siguiente] : undefined;
  async function mover() {
    if (!siguiente) return;
    setMoviendo(true);
    try {
      await transporte.actualizarEstado(envio.id, siguiente);
      toast(`Listo: el envío está «${ETIQUETAS_PASO[siguiente] || siguiente}» ✅`);
      await alCambiar();
    } catch (err) {
      manejarError(err, 'actualizar el estado del envío');
    }
    setMoviendo(false);
  }
  let accion: ReactNode = null;
  if (siguiente === 'entregado') {
    accion = <button type="button" className={`btn btn-primary btn-abrir-entrega ${formularioAbierto ? 'hidden' : ''}`} aria-expanded={formularioAbierto} onClick={alAbrirFormulario}><i className={`ti ti-${paso?.icono}`} aria-hidden="true" /> {paso?.boton}</button>;
  } else if (siguiente === 'en_agencia') {
    accion = extra;
  } else if (paso) {
    accion = <button type="button" className="btn btn-primary btn-actualizar-envio" data-estado={siguiente} disabled={moviendo} aria-busy={moviendo} onClick={() => { void mover(); }}><i className={`ti ti-${paso.icono}`} aria-hidden="true" /> {paso.boton}</button>;
  }
  return (
    <div className="envio-estado">
      <ol className="envio-estado-pasos" aria-label="Pasos del envío">
        {estados.map((e, i) => (
          <li key={e} className={i < actual ? 'hecho' : i === actual ? 'actual' : ''} aria-current={i === actual ? 'step' : undefined}>
            {i < actual ? <i className="ti ti-check" aria-hidden="true" /> : <span aria-hidden="true">{i + 1}</span>}{ETIQUETAS_PASO[e]}
          </li>
        ))}
      </ol>
      {paso && <p className="envio-guia"><i className="ti ti-info-circle" aria-hidden="true" /><span><strong>Ahora:</strong> {paso.guia}</span></p>}
      {accion && <div className="envio-actualizar">{accion}</div>}
    </div>
  );
}

export type MensajeForm = { texto: string; tipo: 'error' | 'bloqueado' } | null;

export function MensajeEntrega({ mensaje }: { mensaje: MensajeForm }) {
  return mensaje
    ? <p className={`form-entrega-mensaje ${mensaje.tipo}`} role="alert"><i className={`ti ${mensaje.tipo === 'bloqueado' ? 'ti-lock' : 'ti-alert-circle'}`} aria-hidden="true" /><span>{mensaje.texto}</span></p>
    : <p className="form-entrega-mensaje hidden" role="alert" />;
}

interface PropsEntrega {
  envio: { id: string };
  ayuda?: string;
  abierto: boolean;
  alCancelar: () => void;
  alEntregar: () => Promise<unknown>;
  // El agricultor no va mandando su ubicación en el camino, como el repartidor: se le pide solo al entregar, y si no la da
  // (o tarda) la entrega se confirma igual.
  pedirUbicacion?: boolean;
}

// "Entregado" necesita el código que el comprador le dicta a quien se lo lleva y una foto (POST /envios/{id}/entregar).
export function FormEntrega({ envio, ayuda = 'Pídele al comprador el código de 4 dígitos de su pedido.', abierto, alCancelar, alEntregar, pedirUbicacion = false }: PropsEntrega) {
  const [pin, setPin] = useState('');
  const [foto, setFoto] = useState<File | null>(null);
  const [mensaje, setMensaje] = useState<MensajeForm>(null);
  const [estado, setEstado] = useState<'libre' | 'enviando' | 'bloqueado'>('libre');
  const campoPin = useRef<HTMLInputElement>(null);
  const campoFoto = useRef<HTMLInputElement>(null);
  const ubicacion = useRef<{ lat: number; lng: number } | null>(null);
  // Al abrirlo, el foco va al código (el botón que lo abrió se esconde y vuelve con "Cancelar").
  useEffect(() => {
    if (!abierto) return;
    campoPin.current?.focus();
    if (pedirUbicacion) obtenerUbicacionActual().then((u) => { ubicacion.current = u; }, () => undefined);
  }, [abierto, pedirUbicacion]);

  async function confirmar(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!foto) {
      setMensaje({ texto: 'Agrega la foto de la entrega antes de confirmar.', tipo: 'error' });
      campoFoto.current?.focus();
      return;
    }
    setMensaje(null);
    setEstado('enviando');
    try {
      await transporte.confirmarEntrega(envio.id, pin.trim(), foto, ubicacion.current);
      toast('Entrega confirmada ✅');
      await alEntregar();
    } catch (err) {
      manejarError(err, 'confirmar la entrega');
      const codigo = err instanceof ApiError ? err.status : 0;
      setMensaje({ texto: (err as Error).message, tipo: codigo === 429 ? 'bloqueado' : 'error' });
      if (codigo === 429) {
        // Bloqueado por demasiados códigos incorrectos: queda deshabilitado (con el mensaje a la vista) hasta que pase.
        setEstado('bloqueado');
        return;
      }
      setEstado('libre');
      // Solo un código incorrecto (400) se borra; si falló la foto, el código sigue bueno y el foco va a la foto.
      if (codigo === 400) { setPin(''); setTimeout(() => campoPin.current?.focus()); } else setTimeout(() => campoFoto.current?.focus());
    }
  }

  const deshabilitado = estado !== 'libre';
  return (
    <form className={`form-confirmar-entrega ${abierto ? '' : 'hidden'}`} data-envio-id={envio.id} onSubmit={(e) => { void confirmar(e); }}>
      <p className="muted"><i className="ti ti-shield-check" aria-hidden="true" /> {ayuda}</p>
      <div className="form-confirmar-entrega-campos">
        <label>Código del comprador
          <input ref={campoPin} type="text" name="pin" inputMode="numeric" maxLength={4} pattern="[0-9]{4}" required placeholder="0000" value={pin} disabled={deshabilitado} onChange={(e) => { setPin(e.target.value); setMensaje(null); }} />
        </label>
        <SelectorFoto id={envio.id} titulo="Foto de la entrega" detalle="Del paquete entregado · JPG, PNG o WEBP · máx. 5 MB" textoAlternativo="Vista previa de la foto de la entrega" disabled={deshabilitado} alCambiar={(archivo) => { setFoto(archivo); setMensaje(null); }} inputRef={campoFoto} />
      </div>
      {pedirUbicacion && <p className="form-entrega-ubicacion"><i className="ti ti-map-pin" aria-hidden="true" /> Si tu celular lo permite, también se guarda dónde lo entregaste. Si no, igual puedes confirmar.</p>}
      <MensajeEntrega mensaje={mensaje} />
      <div className="form-confirmar-entrega-acciones">
        <button type="button" className="btn btn-ghost btn-sm btn-cancelar-entrega" disabled={estado === 'enviando'} onClick={alCancelar}>Cancelar</button>
        <button type="submit" className="btn btn-primary btn-sm" disabled={deshabilitado}>{estado === 'enviando' ? 'Confirmando...' : estado === 'bloqueado' ? 'Bloqueado temporalmente' : 'Confirmar entrega'}</button>
      </div>
    </form>
  );
}
