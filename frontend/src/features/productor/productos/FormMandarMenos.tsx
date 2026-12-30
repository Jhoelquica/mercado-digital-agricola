// «Mandar menos», en la tarjeta del envío: cuánto manda ahora, cómo queda y a quién se le avisa, antes de confirmar.
// Referencias: 21st.dev "Quantity Stepper" (la cantidad manda y lo demás la sigue) y "Warning Alert" (lo que tiene que
// saber antes). ui-ux-pro-max: la consecuencia a la vista antes de confirmar, el botón dice lo que hace, lo escrito no se
// pierde si falla.
import { useQueryClient } from '@tanstack/react-query';
import { useId, useRef, useState, type FormEvent } from 'react';
import type { EnvioEnCamino, ProductoMio } from '../../../api/productos';
import type { Recojo } from '../../../api/recojos';
import { toast } from '../../../components/Toast';
import { cantidadCon, unidadPlural } from '../../../lib/productos';
import { quePasaAlMandarMenos } from '../../../lib/recojos';
import { BarraReparto } from './FueraDeChakraShop';
import { mandarMenos, QuePasa } from './MandarMenos';

interface Props { p: ProductoMio; envio: EnvioEnCamino; recojo: Recojo | null; alTerminar: () => void }

export function FormMandarMenos({ p, envio, recojo, alTerminar }: Props) {
  const id = useId();
  const queryClient = useQueryClient();
  const unidad = p.unidad_medida || 'kg';
  const [escrito, setEscrito] = useState('');
  const [falta, setFalta] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [enviando, setEnviando] = useState(false);
  const campo = useRef<HTMLInputElement>(null);

  const texto = escrito.trim();
  const entero = /^\d+$/.test(texto);
  const cantidad = entero && Number(texto) < envio.cantidad ? Number(texto) : null;
  const problema = cantidad !== null ? null
    : texto === '' ? (falta ? 'Escribe cuánto mandas. Si ya no mandas nada, pon 0.' : null)
      : entero ? `Escribe menos de ${cantidadCon(envio.cantidad, unidad)}: es lo que mandas ahora.` : 'Escribe un número entero, sin decimales.';
  const queda = cantidad ?? envio.cantidad;
  const vuelve = envio.cantidad - queda;
  const mitad = Math.floor(envio.cantidad / 2);

  function poner(valor: string) {
    setEscrito(valor);
    setFalta(false);
    setError(null);
  }
  function refrescar() {
    void queryClient.invalidateQueries({ queryKey: ['productor', 'mis-productos'] });
    void queryClient.invalidateQueries({ queryKey: ['productor', 'recojos'] });
    void queryClient.invalidateQueries({ queryKey: ['productor', 'fuera', p.id] });
  }

  async function guardar(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (cantidad === null) { setFalta(true); campo.current?.focus(); return; }
    setEnviando(true);
    setError(null);
    try {
      const lista = await mandarMenos(envio, recojo, cantidad);
      if (lista) queryClient.setQueryData(['productor', 'mis-productos'], lista);
      const volvioABorradores = lista?.find((x) => x.id === p.id)?.estado === 'borrador';
      toast(!lista ? 'Listo: ya bajamos lo que mandas. En un momento lo verás aquí.'
        : cantidad === 0 ? `Listo: ya no mandas ${p.nombre} al almacén.${volvioABorradores ? ' Está otra vez en tus borradores.' : ''}`
          : `Listo: ahora mandas ${cantidadCon(cantidad, unidad)}. Ya puedes vender por tu cuenta ${cantidadCon(vuelve, unidad)} más.`);
      refrescar();
      alTerminar();
    } catch (err) {
      setError((err as Error).message || 'No se pudo cambiar lo que mandas.');
      setEnviando(false);
    }
  }
  function cancelar() {
    if (error) refrescar(); // falló porque algo cambió (ya la recogieron, llegó…): que la tarjeta se ponga al día
    alTerminar();
  }

  return (
    <form className="mandar-menos" noValidate aria-labelledby={`${id}-titulo`} onSubmit={(e) => { void guardar(e); }}>
      <div className="mandar-menos-cabeza">
        <h5 id={`${id}-titulo`}>Mandar menos al almacén</h5>
        <p>Lo que no mandes vuelve a «Te queda por vender», para que lo vendas por tu cuenta.</p>
      </div>
      <div className="mandar-menos-cuanto">
        <div className="como-cantidad">
          <label htmlFor={`${id}-cantidad`}>¿Cuánto vas a mandar?</label>
          <span className="como-cantidad-campo">
            <input ref={campo} id={`${id}-cantidad`} type="number" inputMode="numeric" min="0" max={envio.cantidad - 1} step="1" autoFocus disabled={enviando}
              aria-invalid={Boolean(problema)} aria-describedby={`${id}-ayuda`} value={escrito} onChange={(e) => poner(e.target.value)} />
            <span aria-hidden="true">{unidadPlural(unidad, 2)}</span>
          </span>
          <span className={`fuera-ayuda${problema ? ' error' : ''}`} id={`${id}-ayuda`} aria-live="polite">{problema ?? `Ahora mandas ${cantidadCon(envio.cantidad, unidad)}. Si ya no mandas nada, pon 0.`}</span>
        </div>
        <div className="reparto-rapidos" role="group" aria-label="Elegir rápido cuánto vas a mandar">
          {mitad >= 1 && <button type="button" className="reparto-rapido" aria-pressed={cantidad === mitad} disabled={enviando} onClick={() => poner(String(mitad))}>La mitad</button>}
          <button type="button" className="reparto-rapido" aria-pressed={cantidad === 0} disabled={enviando} onClick={() => poner('0')}>Nada</button>
        </div>
      </div>
      <div className="mandar-menos-queda">
        <BarraReparto grande segmentos={[{ clave: 'chakrashop', valor: queda }, { clave: 'queda', valor: vuelve }]} />
        <ul className="fuera-leyenda">
          <li><span className="fuera-punto chakrashop" aria-hidden="true" /><span className="fuera-leyenda-nombre">Mandas al almacén</span><strong>{cantidadCon(queda, unidad)}</strong></li>
          <li><span className="fuera-punto queda" aria-hidden="true" /><span className="fuera-leyenda-nombre">Vuelve a ti</span><strong>{cantidadCon(vuelve, unidad)}</strong></li>
        </ul>
        <div aria-live="polite">{cantidad !== null && <QuePasa lista={quePasaAlMandarMenos(p, envio, recojo, cantidad)} />}</div>
      </div>
      {error && <p className="fuera-error" role="alert">{error}</p>}
      <div className="mandar-menos-acciones">
        <button type="button" className="btn btn-ghost fuera-btn" disabled={enviando} onClick={cancelar}>Cancelar</button>
        <button type="submit" className={`btn ${cantidad === 0 ? 'btn-danger' : 'btn-primary'} fuera-btn btn-guardar-mandar-menos`} disabled={enviando || Boolean(problema)}>
          <i className={`ti ti-${enviando ? 'loader-2 icono-girando' : cantidad === 0 ? 'package-off' : 'check'}`} aria-hidden="true" />{' '}
          {enviando ? 'Guardando…' : cantidad === null ? 'Guardar' : cantidad === 0 ? 'Ya no mandar nada' : `Mandar solo ${cantidadCon(cantidad, unidad)}`}
        </button>
      </div>
    </form>
  );
}
