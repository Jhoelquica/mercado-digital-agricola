import { normalizarUrlImagen } from '../../api/imagenes';
import type { Bloque } from '../../api/certificacion';
import { COSECHA_SIN_SIEMBRA, seguimientoDe } from '../../lib/cosecha';
import { formatearFechaServidor, hashCorto } from '../../lib/formato';
import { textoPublicoDeGeocerca } from '../../lib/geocerca';

const EVENTOS_CERTIFICACION: Record<string, { icono: string; texto: string }> = {
  cosecha_registrada: { icono: 'wheat', texto: 'Cosecha registrada' },
  // «Ya coseché»: el agricultor no había registrado la siembra.
  [COSECHA_SIN_SIEMBRA]: { icono: 'basket', texto: 'Registrado después de cosechar' },
  certificado_productor: { icono: 'circle-check', texto: 'Certificado por el productor' },
  llegada_almacen: { icono: 'building-warehouse', texto: 'Llegada al almacén' },
  // Parte del producto volvió a su agricultor desde el almacén (el texto del bloque dice cuánto y cuándo).
  retiro_almacen: { icono: 'package-export', texto: 'Retiro del almacén' },
  // Salió a la venta sin pasar por el almacén: lo entrega el agricultor.
  venta_directa: { icono: 'tractor', texto: 'A la venta directo del agricultor' },
  verificado_punto_venta: { icono: 'building-store', texto: 'Verificado en punto de venta' },
};

function labelEvento(evento: string) {
  return EVENTOS_CERTIFICACION[evento] || { icono: 'package', texto: evento };
}

// El texto de un bloque de cosecha trae varias oraciones (cantidad y chacra; dónde estaba el agricultor al sembrar y al
// cosechar; la huella de la foto): se muestran una por línea y las advertencias con su ícono, no solo con color.
// La frase de la geocerca ("Geocerca siembra: metodo=...") se muestra como "Ubicación confirmada en la chacra" solo si
// lo sellado es dentro o cerca; con cualquier otro resultado va tal como está en la cadena, sin decir "confirmada".
export function DatosDeBloque({ datos, evento }: { datos: string; evento: string }) {
  const alTerminar = evento === COSECHA_SIN_SIEMBRA ? 'al registrarla' : 'al cosechar';
  const frases = String(datos).split(/(?<=\.)\s+(?=[A-ZÁÉÍÓÚÑ])/);
  if (frases.length < 2) return <p className="timeline-datos">{datos}</p>;
  return (
    <ul className="timeline-datos timeline-datos-lista">
      {frases.map((frase) => {
        const geocerca = textoPublicoDeGeocerca(frase);
        if (geocerca?.confirmada) {
          return (
            <li key={frase} className="es-confirmada" data-geocerca={geocerca.resultado} title={frase}>
              <i className="ti ti-map-pin-check" aria-hidden="true" />
              <span>{geocerca.texto} <small>({geocerca.momento === 'siembra' ? 'al sembrar' : alTerminar})</small></span>
            </li>
          );
        }
        if (geocerca) {
          // Sin contorno (método del radio) es un dato más; fuera, con poca precisión o sin GPS, una advertencia.
          const aviso = geocerca.resultado !== 'radio';
          return (
            <li key={frase} className={`es-geocerca${aviso ? ' es-advertencia' : ''}`} data-geocerca={geocerca.resultado}>
              <i className={`ti ti-${aviso ? 'alert-triangle' : 'map-pin'}`} aria-hidden="true" /><span>{geocerca.texto}</span>
            </li>
          );
        }
        const advertencia = frase.includes('(advertencia)');
        const icono = advertencia ? 'alert-triangle'
          : /^Al (registrar|completar)/.test(frase) ? 'map-pin'
            : /^Foto de (la cosecha|lo )/.test(frase) ? 'fingerprint' : 'point';
        return <li key={frase} className={advertencia ? 'es-advertencia' : undefined}><i className={`ti ti-${icono}`} aria-hidden="true" /><span>{frase}</span></li>;
      })}
    </ul>
  );
}

// La foto de la cosecha (solo en el bloque de la cosecha). Su huella está en el texto del bloque, que sí entra en el hash.
export function FotoDeBloque({ url, evento }: { url: string; evento: string }) {
  // La de «Ya coseché» es de donde la tiene guardada: no se dice que sea de la chacra.
  const enLaChacra = evento !== COSECHA_SIN_SIEMBRA;
  return (
    <a className="timeline-foto" href={url} target="_blank" rel="noopener">
      <img src={url} alt={enLaChacra ? 'Foto de la cosecha tomada en la chacra' : 'Foto de la cosecha'} loading="lazy" />
      <span><i className="ti ti-camera" aria-hidden="true" /> {enLaChacra ? 'Foto tomada en la chacra' : 'Foto de la cosecha'} · ver en grande</span>
    </a>
  );
}

// «Seguimiento desde la siembra» o «Solo cosecha», para que el comprador sepa desde cuándo hay datos (ver lib/cosecha.ts).
export function EtiquetaSeguimiento({ historial }: { historial: Bloque[] }) {
  const seguimiento = seguimientoDe(historial);
  if (!seguimiento) return null;
  return (
    <div className="seguimiento" data-seguimiento={seguimiento.clave}>
      <i className={`ti ti-${seguimiento.icono}`} aria-hidden="true" />
      <div>
        <strong>{seguimiento.texto}</strong>
        <p>{seguimiento.explicacion}</p>
      </div>
    </div>
  );
}

// Histórico: rol verificador retirado el 2026-10-01. Solo aplica a los bloques certificado_productor de antes; el
// backend resuelve el nombre en /historial (si no lo encuentra, se muestra el id truncado).
function LineaVerificador({ bloque }: { bloque: Bloque }) {
  if (bloque.evento !== 'certificado_productor' || !bloque.verificador_id) return null;
  const nombre = bloque.verificador_nombre || `verificador ${String(bloque.verificador_id).slice(0, 8)}`;
  return <p className="timeline-verificador"><i className="ti ti-user" /> Certificado por: {nombre}</p>;
}

export function LineaTiempoCertificacion({ historial }: { historial: Bloque[] }) {
  if (!historial.length) {
    return <p className="muted" style={{ textAlign: 'center', padding: '12px 0 28px' }}>Aún no hay eventos registrados para este producto.</p>;
  }
  return (
    <div className="timeline">
      {historial.map((b) => {
        const info = labelEvento(b.evento);
        return (
          <div className="timeline-item" key={b.id}>
            <div className="timeline-marker"><i className={`ti ti-${info.icono}`} /></div>
            <div className="timeline-content">
              <div className="timeline-header">
                <strong>{info.texto}</strong>
                <span className="timeline-indice">Bloque #{b.indice}</span>
              </div>
              <div className="timeline-fecha">{formatearFechaServidor(b.fecha)}</div>
              <LineaVerificador bloque={b} />
              {b.datos && <DatosDeBloque datos={b.datos} evento={b.evento} />}
              {b.foto_url && <FotoDeBloque url={normalizarUrlImagen(b.foto_url)} evento={b.evento} />}
              <div className="timeline-hash">Hash: <code>{hashCorto(b.hash_actual)}</code></div>
            </div>
          </div>
        );
      })}
    </div>
  );
}

// El QR de certificación; si no carga, un aviso en su lugar.
export function QrCertificacion({ url, alFallar }: { url: string; alFallar: () => void }) {
  return <img src={url} alt="Código QR de certificación" className="certificacion-qr" onError={alFallar} />;
}
