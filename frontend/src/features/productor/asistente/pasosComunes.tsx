// Pasos que comparten los asistentes del agricultor: en qué chacra, qué alimento, cómo se mide y la foto de lo obtenido.
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { chacras as apiChacras } from '../../../api/chacras';
import { normalizarUrlImagen } from '../../../api/imagenes';
import { productores, type CatalogoPlantillas, type Plantilla } from '../../../api/productores';
import { productos } from '../../../api/productos';
import { formatearMoneda } from '../../../lib/formato';
import { formatearTamanoArchivo, problemaDeFoto } from '../../../lib/fotos';
import { baseDeReferencia, opcionesPermitidas, SIN_REFERENCIA_SUFICIENTE, unidadDeCosecha } from '../../../lib/reglas';
import { alimentoPorNombre } from '../comun';
import { CampoNumero, CampoOpciones, CampoTexto, type Paso, type PropsPaso } from './Asistente';
import type { ConUbicacion, Lugar } from './piezas';
import { Voz } from './voz';

// ---------------------------------------------------------------- la chacra
// La parcela que el agricultor marcó en su perfil, ofrecida como chacra si todavía no registró ninguna (H2 de la
// validación con usuarios: no volver a marcarla). Se crea de verdad recién al registrar la siembra o la cosecha.
export const ID_CHACRA_DEL_PERFIL = 'chacra-del-perfil';

export const nombreChacra = (chacra: Lugar | null) => (chacra ? `${chacra.codigo}${chacra.nombre ? ` — ${chacra.nombre}` : ''}` : '—');

// Los lugares para elegir y cómo se busca uno por su id: sus chacras o, si no tiene, la parcela de su perfil.
export function lugaresDelAgricultor(chacras: Lugar[], chacraDelPerfil: Lugar | null) {
  return {
    lugares: chacraDelPerfil ? [chacraDelPerfil] : chacras,
    chacraPorId: (id: string | null) => (id === ID_CHACRA_DEL_PERFIL ? chacraDelPerfil : chacras.find((c) => String(c.id) === String(id)) || null),
    // Con un solo lugar, ya va elegido.
    chacraInicial: chacraDelPerfil ? ID_CHACRA_DEL_PERFIL : (chacras.length === 1 ? chacras[0]!.id : null),
  };
}

// El id de la chacra elegida, que se crea aquí si es la parcela del perfil. Si se creó y falló lo que venía después, el
// reintento usa esa misma (no crea otra).
export function useChacraElegida(chacraDelPerfil: Lugar | null) {
  const queryClient = useQueryClient();
  const creada = useRef<string | null>(null);
  return async (chacraId: string | null): Promise<string> => {
    if (chacraId !== ID_CHACRA_DEL_PERFIL || !chacraDelPerfil) return chacraId as string;
    if (!creada.current) {
      const nueva = await apiChacras.crear({
        codigo: 'CH-01', nombre: 'Mi chacra',
        ubicacion_latitud: chacraDelPerfil.ubicacion_latitud, ubicacion_longitud: chacraDelPerfil.ubicacion_longitud,
      });
      creada.current = nueva.id;
      void queryClient.invalidateQueries({ queryKey: ['productor', 'chacras'] });
    }
    return creada.current;
  };
}

export function pasoChacra<E extends ConUbicacion>(lugares: Lugar[], chacraPorId: (id: string | null) => Lugar | null, { pregunta, ayuda }: { pregunta: string; ayuda: string }): Paso<E> {
  return {
    id: 'chacra',
    pregunta,
    ayuda,
    voz: () => `${pregunta} Tus lugares son: ${lugares.map((c) => nombreChacra(c).replace(' — ', ', ')).join('; ')}. Toca uno.`,
    Contenido: ({ estado, cambiar }) => (
      <CampoOpciones nombre="asistente-chacra" valor={estado.chacraId} alCambiar={(chacraId) => cambiar({ chacraId } as Partial<E>)} opciones={lugares.map((c) => ({
        valor: c.id, titulo: c.id === ID_CHACRA_DEL_PERFIL ? 'Usar mi chacra registrada' : c.codigo,
        detalle: c.id === ID_CHACRA_DEL_PERFIL ? 'La parcela que marcaste en tu perfil' : (c.nombre || 'Sin nombre'), icono: 'map-pin',
      }))} />
    ),
    validar: (e) => (e.chacraId ? null : 'Toca una de tus chacras para seguir.'),
    resumen: (e) => ({ etiqueta: 'Lugar', valor: nombreChacra(chacraPorId(e.chacraId)), icono: 'map-2' }),
  };
}

// ---------------------------------------------------------------- el alimento
export interface ConCultivo extends ConUbicacion {
  cultivo: string;
  // Lo que se deduce del nombre: cómo se obtiene, en qué se mide y con qué unidad queda.
  tipo?: string;
  unidadesCosecha?: string[] | null;
  unidad?: string;
  unidadTocada?: boolean;
  equivalencia: string;
}

const CULTIVOS_FRECUENTES = ['Papa', 'Maíz', 'Quinua', 'Habas', 'Arveja', 'Trigo', 'Cebada', 'Oca', 'Olluco', 'Kiwicha'];

// La plantilla que se reconoce en el nombre y el precio de referencia de la tienda. conEtapas: se nombran las etapas que
// va a seguir (solo sirve si todavía no cosecha).
function PasoCultivo<E extends ConCultivo>({ estado, cambiar, conEtapas }: PropsPaso<E> & { conEtapas: boolean }) {
  const [plantilla, setPlantilla] = useState<Plantilla | null>(null);
  const [precio, setPrecio] = useState('');
  const nombre = estado.cultivo.trim();

  useEffect(() => {
    if (nombre.length < 2) { setPlantilla(null); return undefined; }
    let vigente = true;
    const espera = setTimeout(() => {
      productores.plantillaPara(nombre).then((p) => { if (vigente) setPlantilla(p); }).catch(() => { if (vigente) setPlantilla(null); });
    }, 350);
    return () => { vigente = false; clearTimeout(espera); };
  }, [nombre]);

  useEffect(() => {
    if (nombre.length < 3) { setPrecio(''); return undefined; }
    let vigente = true;
    const espera = setTimeout(() => {
      productos.precioReferencia(nombre)
        .then((d) => {
          if (!vigente) return;
          setPrecio(d.precio_promedio != null
            ? `En la tienda, "${nombre}" se vende a ${formatearMoneda(d.precio_promedio)} el kilo (${['promedio', baseDeReferencia(d.productos_usados, d.productores_usados)].filter(Boolean).join(', ')}).`
            : `${SIN_REFERENCIA_SUFICIENTE} para "${nombre}".`);
        })
        .catch(() => { if (vigente) setPrecio(''); });
    }, 500);
    return () => { vigente = false; clearTimeout(espera); };
  }, [nombre]);

  const etapas = plantilla?.etapas.map((e) => e.nombre).join(' → ');
  return (
    <>
      <CampoTexto id="asistente-cultivo" etiqueta="Nombre del cultivo o producto" valor={estado.cultivo} ejemplo="Ej. Papa amarilla" sugerencias={CULTIVOS_FRECUENTES} alCambiar={(cultivo) => cambiar({ cultivo } as Partial<E>)} />
      <p className="asistente-plantilla" id="asistente-plantilla" aria-live="polite">
        {plantilla && (plantilla.reconocido
          ? <><i className="ti ti-circle-check" aria-hidden="true" /><span><strong>{plantilla.nombre}</strong> · {plantilla.etiquetas.nombre.toLowerCase()}.{conEtapas && ` Etapas: ${etapas}.`}</span></>
          : <><i className="ti ti-info-circle" aria-hidden="true" /><span>{conEtapas ? `No lo tenemos en la lista: usaremos las etapas de un cultivo común (${etapas}).` : 'No lo tenemos en la lista, pero igual lo puedes registrar.'}</span></>)}
      </p>
      <p className="asistente-nota" id="asistente-precio-referencia" aria-live="polite">{precio}</p>
    </>
  );
}

export function pasoCultivo<E extends ConCultivo>(catalogo: CatalogoPlantillas | null, textos: { pregunta: string; ayuda: string; falta: string; conEtapas: boolean }): Paso<E> {
  return {
    id: 'cultivo',
    pregunta: textos.pregunta,
    ayuda: textos.ayuda,
    Contenido: (props) => <PasoCultivo {...props} conEtapas={textos.conEtapas} />,
    recoger: (e) => {
      const cultivo = e.cultivo.trim();
      const alimento = alimentoPorNombre(catalogo, cultivo);
      // H1 (validación con usuarios): cada alimento se mide solo en sus unidades (la papa en kilos, los huevos por unidad).
      const unidadesCosecha = alimento?.unidades_cosecha || null;
      return {
        cultivo, tipo: alimento?.tipo || 'temporada', unidadesCosecha,
        unidad: unidadDeCosecha(e.unidadTocada ? e.unidad : null, alimento?.unidad || 'kg', unidadesCosecha),
      } as Partial<E>;
    },
    validar: (e) => (e.cultivo.length >= 2 ? null : textos.falta),
    resumen: (e) => ({ etiqueta: ['temporada', 'frutal'].includes(e.tipo || 'temporada') ? 'Cultivo' : 'Producto', valor: e.cultivo, icono: 'plant' }),
  };
}

// ---------------------------------------------------------------- cómo se mide (y cuánto pesa una unidad o un litro)
const OPCIONES_UNIDAD = [
  { valor: 'kg', titulo: 'Por kilos', detalle: 'Lo pesas en kilos (lo más común)', icono: 'scale' },
  { valor: 'unidad', titulo: 'Por unidades', detalle: 'Se cuenta uno por uno, por ejemplo choclos o zapallos', icono: 'box' },
  { valor: 'litro', titulo: 'Por litros', detalle: 'Por ejemplo leche o miel', icono: 'droplet' },
];

function PasoUnidad<E extends ConCultivo>({ estado, cambiar }: PropsPaso<E>) {
  const unidad = estado.unidad || 'kg';
  const caja = useRef<HTMLDivElement>(null);
  return (
    <>
      <CampoOpciones nombre="asistente-unidad" valor={unidad} opciones={opcionesPermitidas(OPCIONES_UNIDAD, estado.unidadesCosecha)} alCambiar={(valor) => {
        cambiar({ unidad: valor, unidadTocada: true } as Partial<E>);
        if (valor !== 'kg') setTimeout(() => caja.current?.querySelector('input')?.focus());
      }} />
      <div ref={caja} className={`asistente-equivalencia ${unidad === 'kg' ? 'hidden' : ''}`}>
        <CampoNumero id="asistente-equivalencia" etiqueta="¿Cuántos kilos pesa una unidad (o un litro)?" valor={estado.equivalencia} minimo={0} maximo={5000} paso={0.5} unidad="kg" alCambiar={(equivalencia) => cambiar({ equivalencia } as Partial<E>)} />
      </div>
    </>
  );
}

export function pasoUnidad<E extends ConCultivo>(pregunta: (e: E) => string): Paso<E> {
  return {
    id: 'unidad',
    // Si el alimento solo se mide en kilos (papa, quinua...), no se pregunta: ya se sabe.
    omitir: (e) => (e.unidadesCosecha || []).length === 1 && e.unidadesCosecha?.[0] === 'kg',
    pregunta,
    ayuda: 'Casi siempre es por kilos. Si la cuentas por unidades o por litros, dinos cuánto pesa cada una.',
    voz: (e) => `${pregunta(e)} Puedes elegir: ${opcionesPermitidas(OPCIONES_UNIDAD, e.unidadesCosecha).map((o) => o.titulo.toLowerCase()).join(', ')}.`,
    Contenido: PasoUnidad,
    recoger: (e) => ({ unidad: e.unidad || 'kg', unidadTocada: true }) as Partial<E>,
    validar: (e) => {
      if ((e.unidad || 'kg') === 'kg') return null;
      const eq = Number(e.equivalencia);
      return e.equivalencia !== '' && eq > 0 && eq <= 5000 ? null : 'Escribe cuántos kilos pesa una unidad (o un litro).';
    },
    resumen: (e) => ({
      etiqueta: 'Se mide',
      valor: (e.unidad || 'kg') === 'kg' ? 'Por kilos'
        : `${e.unidad === 'litro' ? 'Por litros' : 'Por unidades'} (1 = ${String(Number(e.equivalencia)).replace('.', ',')} kg)`,
      icono: 'scale',
    }),
  };
}

// ---------------------------------------------------------------- la foto
export interface ConFoto { archivoFoto: File | null; errorFoto: string; fotoGuardadaUrl: string | null }

// La foto es el mismo selector de la foto de entrega del repartidor: aquí solo se guarda el archivo en el estado.
export function PasoFoto<E extends ConFoto>({ estado, cambiar, titulo, donde }: PropsPaso<E> & { titulo: string; donde: string }) {
  const entrada = useRef<HTMLInputElement>(null);
  const botonCambiar = useRef<HTMLButtonElement>(null);
  const [previa, setPrevia] = useState('');
  const [recienElegida, setRecienElegida] = useState(false);
  const guardada = !estado.archivoFoto && estado.fotoGuardadaUrl ? normalizarUrlImagen(estado.fotoGuardadaUrl) : null;

  useEffect(() => {
    if (!estado.archivoFoto) { setPrevia(''); return undefined; }
    const url = URL.createObjectURL(estado.archivoFoto);
    setPrevia(url);
    return () => URL.revokeObjectURL(url);
  }, [estado.archivoFoto]);

  function alElegir() {
    const archivo = entrada.current?.files?.[0];
    if (!archivo) { cambiar({ archivoFoto: null, errorFoto: '' } as Partial<E>); return; }
    const problema = problemaDeFoto(archivo);
    if (problema) {
      if (entrada.current) entrada.current.value = '';
      cambiar({ archivoFoto: null, errorFoto: problema } as Partial<E>);
      return;
    }
    cambiar({ archivoFoto: archivo, errorFoto: '' } as Partial<E>);
    setRecienElegida(true);
    setTimeout(() => botonCambiar.current?.focus({ preventScroll: true })); // el foco no se pierde con la zona oculta
    if (Voz.leerSolo) Voz.hablar('Foto lista. Toca Siguiente.');
  }

  function quitar() {
    if (entrada.current) entrada.current.value = '';
    cambiar({ archivoFoto: null, errorFoto: '', fotoGuardadaUrl: null } as Partial<E>); // quitada la foto guardada, hay que tomar otra
    entrada.current?.focus({ preventScroll: true });
  }

  const vista = estado.errorFoto ? 'error' : estado.archivoFoto || guardada ? 'lista' : 'vacia';
  const mensaje = estado.errorFoto || (estado.archivoFoto ? (recienElegida ? 'Foto lista para enviar.' : 'Foto lista.') : '');
  return (
    <div className="foto-entrega asistente-foto" data-estado={vista}>
      {/* En el celular "capture" abre la cámara directamente. */}
      <input ref={entrada} className="foto-entrega-input" id="asistente-foto-cosecha" type="file" name="foto" accept="image/jpeg,image/png,image/webp"
        capture="environment" aria-labelledby="asistente-pregunta" aria-describedby="asistente-foto-ayuda" onChange={alElegir} />
      <label className="foto-entrega-zona" htmlFor="asistente-foto-cosecha">
        <span className="foto-entrega-icono"><i className="ti ti-camera" aria-hidden="true" /></span>
        <span className="foto-entrega-texto">
          <strong>{titulo}</strong>
          <small>{donde} · JPG, PNG o WEBP · máx. 5 MB</small>
        </span>
      </label>
      <div className="foto-entrega-previa">
        <img alt="Vista previa de la foto de la cosecha" src={previa || guardada || undefined} />
        <div className="foto-entrega-datos">
          <strong className="foto-nombre">{estado.archivoFoto ? estado.archivoFoto.name : guardada ? 'Foto ya guardada' : ''}</strong>
          <small className="foto-peso">{estado.archivoFoto ? formatearTamanoArchivo(estado.archivoFoto.size) : ''}</small>
        </div>
        <div className="foto-entrega-botones">
          <button ref={botonCambiar} type="button" className="btn btn-ghost foto-cambiar" onClick={() => entrada.current?.click()}><i className="ti ti-refresh" aria-hidden="true" /> Cambiar</button>
          <button type="button" className="btn btn-ghost foto-quitar" onClick={quitar}><i className="ti ti-trash" aria-hidden="true" /> Quitar</button>
        </div>
      </div>
      <p className={`foto-entrega-ayuda${vista === 'error' ? ' error' : estado.archivoFoto ? ' ok' : ''}`} id="asistente-foto-ayuda" role={vista === 'error' ? 'alert' : 'status'} aria-live="polite">{mensaje}</p>
    </div>
  );
}
