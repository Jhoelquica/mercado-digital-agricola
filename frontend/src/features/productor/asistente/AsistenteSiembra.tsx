// ---- Registrar siembra o producción (de abrirAsistenteSiembra y pasosAsistenteSiembra de app.js) ----
import { useQueryClient } from '@tanstack/react-query';
import { useEffect, useRef, useState } from 'react';
import { productores, type CatalogoPlantillas, type Plantilla, type SugerenciaCosecha } from '../../../api/productores';
import { toast } from '../../../components/Toast';
import { atajosDeCosecha } from '../../../lib/reglas';
import { fechaIso, fechaLegible, palabrasDe, sumarDias } from '../comun';
import { Asistente, CampoFecha, CampoNumero, type AtajoFecha, type ConfigAsistente, type Paso, type PropsPaso } from './Asistente';
import { lugaresDelAgricultor, pasoChacra, pasoCultivo, pasoUnidad, useChacraElegida, type ConCultivo } from './pasosComunes';
import { CamposGastos, gastosParaEnviar, pasoUbicacion, recogerGastos, resumenGastos, validarGastos, type GastoAsistente, type Lugar } from './piezas';
import { Voz } from './voz';

type Sugerencia = { clave: string; datos?: SugerenciaCosecha; error?: string };

interface EstadoSiembra extends ConCultivo {
  parcelas: string;
  fechaSiembra: string;
  fechaCosecha: string;
  sugerenciaCosecha?: Sugerencia | null;
  plantilla?: (Plantilla & { nombrePedido: string }) | null;
  gastosInicioValores: Record<string, string>;
  gastosInicio?: GastoAsistente[];
}

// ---- Sugerencia de la fecha de cosecha (observación de la presentación del 2026-10-01) ----
// Productores la calcula con IA (Gemini) para el cultivo y la zona de la chacra, o con una tabla de ciclos típicos si la
// IA no está disponible. Es solo una ayuda: el agricultor la usa con un toque o elige otra fecha.
const claveSugerenciaCosecha = (e: EstadoSiembra) => `${e.chacraId}|${(e.cultivo || '').trim().toLowerCase()}|${e.fechaSiembra}`;

function tiempoHastaCosecha(dias: number) {
  if (dias < 60) return `unas ${Math.round(dias / 7)} semanas`;
  const meses = Math.round(dias / 30.4);
  return meses === 1 ? 'un mes' : `unos ${meses} meses`;
}

function fechaDiaMes(iso: string, conAnio: boolean) {
  const [a, m, d] = iso.split('-').map(Number) as [number, number, number];
  return new Date(a, m - 1, d).toLocaleDateString('es-PE', { day: 'numeric', month: 'long', ...(conAnio ? { year: 'numeric' } : {}) });
}

function rangoSugerenciaCosecha(s: SugerenciaCosecha) {
  const mismoAnio = s.fecha_desde.slice(0, 4) === s.fecha_hasta.slice(0, 4);
  return `entre el ${fechaDiaMes(s.fecha_desde, !mismoAnio)} y el ${fechaDiaMes(s.fecha_hasta, true)}`;
}

// Validación con usuarios del 2026-10-14 (A05): un plazo solo no le sirvió. Se dice el rango, lo más probable, cómo darse
// cuenta de que ya está (la planta manda) y por qué varía.
function vozSugerenciaCosecha(s: SugerenciaCosecha) {
  return `Podrías cosechar ${rangoSugerenciaCosecha(s)}. Lo más probable, hacia el ${fechaLegible(s.fecha_sugerida)}, `
    + `${tiempoHastaCosecha(s.dias_probable)} después de sembrar. `
    + `${s.senal_cosecha ? `Sabrás que ya está así: ${s.senal_cosecha} ` : ''}${s.explicacion} `
    + 'Si te parece bien, toca "Usar la fecha más probable".';
}

const sugerenciaVigente = (e: EstadoSiembra) => (e.sugerenciaCosecha?.clave === claveSugerenciaCosecha(e) ? e.sugerenciaCosecha : null);

// Los atajos de la fecha de cosecha: los del rango del cultivo si ya llegó la sugerencia; si no, por meses.
function atajosFechaCosecha(e: EstadoSiembra): AtajoFecha[] {
  const delCultivo = atajosDeCosecha(sugerenciaVigente(e)?.datos) as AtajoFecha[];
  if (delCultivo.length) return delCultivo;
  const siembra = new Date(`${e.fechaSiembra}T00:00:00`);
  return [3, 4, 5, 6].map((meses) => {
    const fecha = new Date(siembra);
    fecha.setMonth(fecha.getMonth() + meses);
    return { etiqueta: `En ${meses} meses`, fecha: fechaIso(fecha) };
  });
}

function TarjetaSugerencia({ sugerencia, elegida, alUsar }: { sugerencia: Sugerencia | null | undefined; elegida: string; alUsar: (fecha: string) => void }) {
  if (!sugerencia) {
    return (
      <div className="sugerencia-cosecha cargando" aria-busy="true">
        <div className="sugerencia-cosecha-cabecera"><i className="ti ti-sparkles" aria-hidden="true" /><span>Calculando cuándo podrías cosechar…</span></div>
        <div className="sugerencia-cosecha-esqueleto" aria-hidden="true"><span /><span /><span /></div>
      </div>
    );
  }
  if (!sugerencia.datos) return <p className="sugerencia-cosecha-sin-dato"><i className="ti ti-info-circle" aria-hidden="true" /><span>{sugerencia.error}</span></p>;
  const s = sugerencia.datos;
  const esIa = s.fuente === 'ia';
  const rango = rangoSugerenciaCosecha(s);
  const usada = s.fecha_sugerida === elegida;
  return (
    <section className={`sugerencia-cosecha${usada ? ' usada' : ''}`} aria-labelledby="sugerencia-cosecha-titulo">
      <div className="sugerencia-cosecha-cabecera">
        <i className={`ti ${esIa ? 'ti-sparkles' : 'ti-book-2'}`} aria-hidden="true" />
        <span id="sugerencia-cosecha-titulo">Podrías cosechar</span>
        <span className="sugerencia-cosecha-fuente">{esIa ? 'Sugerencia con IA' : 'Tabla de cultivos'}</span>
      </div>
      <p className="sugerencia-cosecha-fecha">{rango.charAt(0).toUpperCase() + rango.slice(1)}</p>
      <p className="sugerencia-cosecha-detalle">Lo más probable: hacia el {fechaLegible(s.fecha_sugerida)}, {tiempoHastaCosecha(s.dias_probable)} después de sembrar.</p>
      {s.senal_cosecha && <p className="sugerencia-cosecha-senal"><i className="ti ti-plant" aria-hidden="true" /><span><strong>Cuándo cosechar:</strong> {s.senal_cosecha}</span></p>}
      <p className="sugerencia-cosecha-explicacion"><strong>Por qué varía:</strong> {s.explicacion}</p>
      <p className="sugerencia-cosecha-origen">{esIa
        ? 'Las fechas las calculó una inteligencia artificial para tu cultivo y tu zona.'
        : `Es lo que suele tardar un cultivo de ${(s.cultivo_tabla || '').toLowerCase()} en la sierra.`} Es una ayuda: tú decides la fecha, y la planta te dice cuándo.</p>
      <button type="button" className="btn btn-primary btn-usar-sugerencia" aria-pressed={usada} onClick={() => alUsar(s.fecha_sugerida)}>
        <i className={`ti ${usada ? 'ti-circle-check' : 'ti-calendar-check'}`} aria-hidden="true" /><span>{usada ? 'Elegiste esta fecha' : 'Usar la fecha más probable'}</span>
      </button>
    </section>
  );
}

// ---- paso "fecha de cosecha": con la sugerencia (solo los cultivos de temporada)
function PasoFechaCosecha({ estado, cambiar }: PropsPaso<EstadoSiembra>) {
  const montado = useRef(true);
  const conSugerencia = (estado.tipo || 'temporada') === 'temporada';

  useEffect(() => {
    montado.current = true;
    if (conSugerencia && !sugerenciaVigente(estado)) {
      const clave = claveSugerenciaCosecha(estado);
      cambiar({ sugerenciaCosecha: null }, false);
      productores.produccion.sugerirCosecha({ chacra_id: estado.chacraId as string, cultivo: estado.cultivo, fecha_siembra: estado.fechaSiembra })
        .then((datos): Sugerencia => ({ clave, datos }))
        .catch((err: { status?: number }): Sugerencia => ({
          clave,
          error: err.status === 404 ? 'No conocemos cuánto tarda ese cultivo: elige tú la fecha aquí abajo.'
            : 'Ahora no pudimos calcular una fecha sugerida. Elige tú la fecha aquí abajo.',
        }))
        .then((sugerencia) => {
          // Si mientras tanto cambió el cultivo, la chacra o la siembra, esta ya no sirve.
          cambiar((anterior) => (claveSugerenciaCosecha(anterior) === clave ? { sugerenciaCosecha: sugerencia } : {}), false);
          if (montado.current && Voz.leerSolo) Voz.hablar(sugerencia.datos ? vozSugerenciaCosecha(sugerencia.datos) : sugerencia.error, { encolar: true });
        });
    }
    return () => { montado.current = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const siembra = new Date(`${estado.fechaSiembra}T00:00:00`);
  // Atajos según el tipo: un cultivo tarda meses; un periodo de huevos, semanas; un queso, días.
  const enDias = (dias: number, etiqueta: string) => ({ etiqueta, fecha: fechaIso(sumarDias(siembra, dias)) });
  const atajos = ({
    crianza: [enDias(7, 'En 1 semana'), enDias(14, 'En 2 semanas'), enDias(30, 'En 1 mes'), enDias(60, 'En 2 meses')],
    elaboracion: [enDias(0, 'El mismo día'), enDias(1, 'Al día siguiente'), enDias(7, 'En 1 semana'), enDias(30, 'En 1 mes')],
  } as Record<string, AtajoFecha[]>)[estado.tipo || ''] || atajosFechaCosecha(estado);
  const usar = (fecha: string) => {
    cambiar({ fechaCosecha: fecha });
    if (Voz.leerSolo) Voz.hablar(`Listo. Elegiste el ${fechaLegible(fecha)}.`);
  };
  return (
    <>
      {conSugerencia && <div id="asistente-sugerencia-cosecha" aria-live="polite"><TarjetaSugerencia sugerencia={sugerenciaVigente(estado)} elegida={estado.fechaCosecha} alUsar={usar} /></div>}
      <CampoFecha id="asistente-fecha-cosecha" valor={estado.fechaCosecha} minimo={estado.fechaSiembra} maximo={fechaIso(sumarDias(siembra, 1826))} atajos={atajos} alCambiar={(fechaCosecha) => cambiar({ fechaCosecha })} />
    </>
  );
}

// ---- paso "gastos": los de las etapas del inicio, según la plantilla del cultivo
const etapasDelInicio = (e: EstadoSiembra) => (e.plantilla?.etapas || []).filter((x) => x.momento === 'inicio');

function PasoGastos({ estado, cambiar, catalogo }: PropsPaso<EstadoSiembra> & { catalogo: CatalogoPlantillas | null }) {
  const [listo, setListo] = useState(estado.plantilla?.nombrePedido === estado.cultivo);
  useEffect(() => {
    if (listo) return undefined;
    let vigente = true;
    const nombrePedido = estado.cultivo;
    productores.plantillaPara(nombrePedido)
      .then((p) => ({ ...p, nombrePedido }))
      .catch(() => null)
      .then((plantilla) => { cambiar({ plantilla }, false); if (vigente) setListo(true); });
    return () => { vigente = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);
  const etapas = etapasDelInicio(estado);
  return (
    <div id="asistente-gastos-etapas" className="asistente-gastos" aria-live="polite">
      {!listo ? <p className="muted">Buscando las etapas de tu cultivo…</p>
        : etapas.length ? <CamposGastos etapas={etapas} valores={estado.gastosInicioValores} catalogo={catalogo} alCambiar={(gastosInicioValores) => cambiar({ gastosInicioValores })} />
          : <p className="muted">Ahora no pudimos traer las etapas. Puedes seguir: anota tus gastos después en tu siembra.</p>}
    </div>
  );
}

function pasosAsistenteSiembra(lugares: Lugar[], chacraPorId: (id: string | null) => Lugar | null, catalogo: CatalogoPlantillas | null): Paso<EstadoSiembra>[] {
  const hoy = new Date();
  return [
    pasoChacra<EstadoSiembra>(lugares, chacraPorId, {
      pregunta: '¿En qué chacra o granja es?',
      ayuda: 'Toca el lugar donde está esta siembra o tu producción (tu chacra, tu granja o tu taller). Si no aparece, primero regístralo en "Mis chacras".',
    }),
    pasoUbicacion<EstadoSiembra>('registrar la siembra', 'siembra', chacraPorId),
    pasoCultivo<EstadoSiembra>(catalogo, {
      pregunta: '¿Qué sembraste o qué produces?',
      ayuda: 'Escribe o di el nombre, por ejemplo "papa amarilla", "quinua", "huevos de gallina" o "queso fresco". '
        + 'También puedes tocar uno de la lista.',
      falta: 'Escribe o di qué sembraste o qué produces.',
      conEtapas: true,
    }),
    {
      id: 'parcelas',
      omitir: (e) => e.tipo === 'elaboracion',
      pregunta: (e) => palabrasDe(e.tipo).preguntaCantidad,
      ayuda: (e) => (e.tipo === 'crianza'
        ? 'Cuenta las gallinas, vacas o colmenas de este lote. Usa los botones de menos y más, o di el número.'
        : 'Cuenta las parcelas donde está este cultivo. Usa los botones de menos y más, o di el número.'),
      Contenido: ({ estado, cambiar }) => (
        <CampoNumero id="asistente-parcelas" etiqueta={estado.tipo === 'crianza' ? 'Número de animales' : 'Número de parcelas'} valor={estado.parcelas}
          minimo={1} maximo={1000} decimales={false} unidad={palabrasDe(estado.tipo).unidadCantidad} alCambiar={(parcelas) => cambiar({ parcelas })} />
      ),
      validar: (e) => {
        const n = Number(e.parcelas);
        return e.parcelas !== '' && Number.isInteger(n) && n >= 1 && n <= 1000 ? null : 'Debe ser un número entero, de 1 a 1000.';
      },
      resumen: (e) => ({ etiqueta: palabrasDe(e.tipo).cantidad || '', valor: String(Number(e.parcelas)), icono: e.tipo === 'crianza' ? 'paw' : 'layout-grid' }),
    },
    {
      id: 'fecha-siembra',
      pregunta: (e) => palabrasDe(e.tipo).cuandoInicio,
      ayuda: (e) => ({
        crianza: 'El día en que empezaste a contar este periodo (por ejemplo, el lunes de esta semana). Toca una opción o elige en el calendario.',
        elaboracion: 'El día en que empezaste a elaborar este lote. Toca una opción o elige en el calendario.',
        frutal: 'El día en que empezaste los trabajos de esta campaña (la poda o el abonamiento). Toca una opción o elige en el calendario.',
      } as Record<string, string>)[e.tipo || ''] || 'Toca "Hoy", "Ayer" u otra opción. Si todavía vas a sembrar, elige el día en el calendario.',
      Contenido: ({ estado, cambiar }) => (
        <CampoFecha id="asistente-fecha-siembra" valor={estado.fechaSiembra} minimo="2000-01-01" maximo={fechaIso(sumarDias(hoy, 730))} alCambiar={(fechaSiembra) => cambiar({ fechaSiembra })} atajos={[
          { etiqueta: 'Hoy', fecha: fechaIso(hoy) },
          { etiqueta: 'Ayer', fecha: fechaIso(sumarDias(hoy, -1)) },
          { etiqueta: 'Hace una semana', fecha: fechaIso(sumarDias(hoy, -7)) },
          { etiqueta: 'Hace un mes', fecha: fechaIso(sumarDias(hoy, -30)) },
        ]} />
      ),
      validar: (e) => {
        if (!e.fechaSiembra) return 'Elige el día.';
        if (e.fechaSiembra < '2000-01-01' || e.fechaSiembra > fechaIso(sumarDias(hoy, 730))) return 'Esa fecha no es válida: puede ser desde el año 2000 hasta dos años desde hoy.';
        return null;
      },
      resumen: (e) => ({ etiqueta: palabrasDe(e.tipo).resumenInicio, valor: fechaLegible(e.fechaSiembra), icono: 'calendar' }),
    },
    {
      id: 'fecha-cosecha',
      pregunta: (e) => palabrasDe(e.tipo).cuandoFin,
      ayuda: (e) => ({
        crianza: 'Elige hasta cuándo cuentas este periodo: por ejemplo una semana o un mes. Al terminar registras lo que recogiste.',
        elaboracion: 'El día en que el producto estará listo para vender (el queso fresco, el mismo día o al siguiente).',
      } as Record<string, string>)[e.tipo || ''] || 'Arriba te decimos entre qué fechas podrías cosechar tu cultivo y cómo saber que ya está. '
        + 'No tiene que ser exacto: toca "Usar la fecha más probable", una de las opciones o un día en el calendario.',
      voz: (e) => {
        if (e.tipo && e.tipo !== 'temporada') return `${palabrasDe(e.tipo).cuandoFin} Toca una de las opciones o elige el día en el calendario.`;
        const lista = sugerenciaVigente(e)?.datos;
        return lista ? `¿Cuándo crees que vas a cosechar? ${vozSugerenciaCosecha(lista)}`
          : '¿Cuándo crees que vas a cosechar? Un momento: estamos calculando una fecha sugerida para tu cultivo.';
      },
      Contenido: PasoFechaCosecha,
      validar: (e) => {
        if (!e.fechaCosecha) return 'Elige la fecha.';
        if (e.fechaCosecha < e.fechaSiembra) return 'No puede ser antes del inicio.';
        return null;
      },
      resumen: (e) => ({ etiqueta: palabrasDe(e.tipo).resumenFin, valor: fechaLegible(e.fechaCosecha), icono: 'calendar-event' }),
    },
    pasoUnidad<EstadoSiembra>((e) => palabrasDe(e.tipo).medir),
    {
      id: 'gastos',
      pregunta: '¿Cuánto gastaste para empezar?',
      ayuda: (e) => 'Lo que gastaste en las primeras etapas, en soles. Si no gastaste en algo o no lo sabes, déjalo vacío. '
        + (({
          crianza: 'Lo que gastes después (vacunas, limpieza) lo anotas en "Mis siembras", cuando pase.',
          elaboracion: 'Lo que gastes al terminar (la mano de obra, el gas, los envases) te lo preguntamos al registrar lo elaborado.',
        } as Record<string, string>)[e.tipo || ''] || 'Lo que gastes después (por ejemplo el deshierbo o la fumigación) lo anotas en "Mis siembras", cuando pase.'),
      Contenido: (props) => <PasoGastos {...props} catalogo={catalogo} />,
      recoger: (e) => ({ gastosInicio: recogerGastos(etapasDelInicio(e), e.gastosInicioValores) }),
      validar: (e) => validarGastos(e.gastosInicio),
      resumen: (e) => ({ etiqueta: 'Gastos para empezar', valor: resumenGastos(e.gastosInicio), icono: 'coin' }),
    },
  ];
}

export function AsistenteSiembra({ chacras, chacraDelPerfil, catalogo, alCerrar }: { chacras: Lugar[]; chacraDelPerfil: Lugar | null; catalogo: CatalogoPlantillas | null; alCerrar: () => void }) {
  const queryClient = useQueryClient();
  const chacraElegida = useChacraElegida(chacraDelPerfil);
  const { lugares, chacraPorId, chacraInicial } = lugaresDelAgricultor(chacras, chacraDelPerfil);
  const [config] = useState<ConfigAsistente<EstadoSiembra>>(() => ({
    titulo: 'Registrar siembra o producción',
    icono: 'seedling',
    textoFinal: 'Registrar',
    estadoInicial: {
      chacraId: chacraInicial,
      cultivo: '', parcelas: '1', fechaSiembra: '', fechaCosecha: '', equivalencia: '', gastosInicioValores: {},
    },
    pasos: pasosAsistenteSiembra(lugares, chacraPorId, catalogo),
    alCerrar,
    enviar: async (estado, ui) => {
      ui.progreso('Registrando tu siembra…');
      let chacraId: string;
      try {
        chacraId = await chacraElegida(estado.chacraId);
      } catch (err) {
        ui.error((err as Error).message || 'No se pudo guardar tu chacra. Intenta de nuevo.');
        return false;
      }
      const unidad = estado.unidad || 'kg';
      try {
        await productores.produccion.crear({
          chacra_id: chacraId,
          cultivo: estado.cultivo,
          numero_parcelas: Number(estado.parcelas) || 1, // una elaboración no pregunta parcelas
          plantilla: estado.plantilla?.clave || null,
          gastos: gastosParaEnviar(estado.gastosInicio),
          unidad_medida: unidad,
          equivalencia_kg: unidad !== 'kg' ? Number(estado.equivalencia) : null,
          fecha_siembra: estado.fechaSiembra,
          fecha_cosecha_estimada: estado.fechaCosecha,
          ...(estado.ubicacion ? { latitud: estado.ubicacion.lat, longitud: estado.ubicacion.lng, precision_m: estado.ubicacion.precision ?? null } : {}),
        });
      } catch (err) {
        console.error('registrar la siembra', err);
        ui.error((err as Error).message || 'No se pudo registrar la siembra. Intenta de nuevo.');
        return false;
      }
      toast(estado.tipo === 'temporada' || !estado.tipo ? 'Siembra registrada 🌱' : 'Registrado 🌱');
      if (Voz.leerSolo) Voz.hablar('Listo. Quedó registrado.');
      void queryClient.invalidateQueries({ queryKey: ['productor'] });
      return true;
    },
  }));
  return <Asistente config={config} />;
}
