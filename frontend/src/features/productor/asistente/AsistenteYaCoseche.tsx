// ---- «Ya coseché»: registrar una cosecha sin su siembra ----
// Para quien ya cosechó sin haber anotado nada en ChakraShop. No se le pide ningún dato de la siembra (tendría que
// inventarlo): dice qué, cuánto y cuándo cosechó, toma la foto donde la tiene ahora, y nace su borrador.
import { useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { useNavigate } from 'react-router';
import { productores, type CatalogoPlantillas, type RegistroProduccion, type YaCosecheDatos } from '../../../api/productores';
import { toast } from '../../../components/Toast';
import { nuevoId } from '../../../lib/ids';
import { unidadCorta } from '../../../lib/productos';
import { alimentoPorNombre, ESTADOS_POR_COMPLETAR, etapasDePlantilla, fechaIso, fechaLegible, palabrasDe, sumarDias } from '../comun';
import { abrirAsistenteCosecha } from './abrir';
import { Asistente, CampoFecha, CampoNumero, CampoOpciones, type ConfigAsistente, type Paso } from './Asistente';
import { lugaresDelAgricultor, pasoChacra, pasoCultivo, PasoFoto, pasoUnidad, useChacraElegida, type ConCultivo, type ConFoto } from './pasosComunes';
import { CamposGastos, gastosParaEnviar, pasoDondeLaTiene, recogerGastos, resumenGastos, validarGastos, type GastoAsistente, type Lugar } from './piezas';
import { Voz } from './voz';

interface EstadoYaCoseche extends ConCultivo, ConFoto {
  // La siembra abierta a la que corresponde, o OTRA_COSECHA.
  deSiembra: string;
  cantidad: string;
  fecha: string;
  anotarGastos: '' | 'si' | 'no';
  gastosValores: Record<string, string>;
  gastos?: GastoAsistente[];
}

const OTRA_COSECHA = 'otra';
// Igual que COSECHA_PASADA_MAXIMA_DIAS en productores/validaciones.py (y que las ventas por su cuenta).
const COSECHA_PASADA_MAXIMA_DIAS = 366;

// Las palabras de cada tipo, en pasado: aquí no hubo un periodo ni una siembra que preguntar.
const EN_PASADO: Record<string, { medir: string; cuanto: string; cuando: string; resumenCuando: string; todo: string }> = {
  crianza: { medir: '¿Cómo mides lo que recogiste?', cuanto: '¿Cuánto recogiste?', cuando: '¿Cuándo lo recogiste?', resumenCuando: 'Lo recogiste el', todo: 'Todo lo que recogiste' },
  elaboracion: { medir: '¿Cómo mides lo que elaboraste?', cuanto: '¿Cuánto elaboraste?', cuando: '¿Cuándo estuvo listo?', resumenCuando: 'Estuvo listo el', todo: 'Todo lo que elaboraste' },
};
const COSECHA = { medir: '¿Cómo mides tu cosecha?', cuanto: '¿Cuánto cosechaste?', cuando: '¿Cuándo cosechaste?', resumenCuando: 'Cosechaste el', todo: 'Todo lo que cosechaste' };
const enPasado = (tipo: string | undefined) => EN_PASADO[tipo || ''] ?? COSECHA;

const NOMBRE_UNIDAD: Record<string, string> = { kg: 'kilos', unidad: 'unidades', litro: 'litros' };
const nombreUnidad = (e: EstadoYaCoseche) => NOMBRE_UNIDAD[e.unidad || 'kg'] ?? 'kilos';

const normalizar = (texto: string) => texto.normalize('NFD').replace(/[̀-ͯ]/g, '').trim().toLowerCase();

// Las siembras sin cosechar de ese mismo alimento en esa chacra: quizá la cosecha es de una de ellas, y entonces conviene
// completar esa, que sí tiene su seguimiento desde la siembra.
function siembrasAbiertas(e: EstadoYaCoseche, registros: RegistroProduccion[], catalogo: CatalogoPlantillas | null) {
  const clave = alimentoPorNombre(catalogo, e.cultivo)?.clave;
  return registros.filter((r) => ESTADOS_POR_COMPLETAR.includes(r.estado) && String(r.chacra_id) === String(e.chacraId)
    && (normalizar(r.cultivo) === normalizar(e.cultivo) || (clave != null && alimentoPorNombre(catalogo, r.cultivo)?.clave === clave)));
}

function pasosAsistenteYaCoseche(
  lugares: Lugar[], chacraPorId: (id: string | null) => Lugar | null, registros: RegistroProduccion[], catalogo: CatalogoPlantillas | null,
): Paso<EstadoYaCoseche>[] {
  const hoy = new Date();
  const masAntigua = fechaIso(sumarDias(hoy, -COSECHA_PASADA_MAXIMA_DIAS));
  const etapasDe = (e: EstadoYaCoseche) => etapasDePlantilla(catalogo, alimentoPorNombre(catalogo, e.cultivo)?.clave || 'generica_temporada');
  const opcionesDeSiembra = (e: EstadoYaCoseche) => [
    ...siembrasAbiertas(e, registros, catalogo).map((r) => ({
      valor: String(r.id), titulo: `Sí, es de ${r.cultivo}`, icono: 'seedling',
      detalle: `${palabrasDe(r.tipo_produccion).inicio}: ${fechaLegible(String(r.fecha_siembra || '').slice(0, 10))}`,
    })),
    { valor: OTRA_COSECHA, titulo: 'No, es otra cosecha', icono: 'basket', detalle: 'De esta no registré nada antes de cosechar' },
  ];
  return [
    pasoChacra<EstadoYaCoseche>(lugares, chacraPorId, {
      pregunta: '¿De qué chacra o granja es?',
      ayuda: 'Toca el lugar donde cosechaste o produjiste. Si no aparece, primero regístralo en "Mis chacras".',
    }),
    pasoCultivo<EstadoYaCoseche>(catalogo, {
      pregunta: '¿Qué cosechaste o qué produjiste?',
      ayuda: 'Escribe o di el nombre, por ejemplo "papa amarilla", "quinua", "huevos de gallina" o "queso fresco". '
        + 'También puedes tocar uno de la lista.',
      falta: 'Escribe o di qué cosechaste o qué produjiste.',
      conEtapas: false,
    }),
    {
      id: 'siembra-abierta',
      omitir: (e) => !siembrasAbiertas(e, registros, catalogo).length,
      pregunta: '¿Es de una siembra que ya registraste?',
      ayuda: (e) => `En esa chacra tienes registrado ${e.cultivo} sin cosechar todavía. Si es de ahí, terminamos esa: `
        + 'así tu producto muestra su seguimiento desde la siembra.',
      voz: (e) => `¿Es de una siembra que ya registraste? Puedes elegir: ${opcionesDeSiembra(e).map((o) => `${o.titulo}, ${o.detalle}`).join('; ')}.`,
      Contenido: ({ estado, cambiar }) => (
        <CampoOpciones nombre="asistente-siembra-abierta" valor={estado.deSiembra} opciones={opcionesDeSiembra(estado)} alCambiar={(deSiembra) => cambiar({ deSiembra })} />
      ),
      validar: (e) => (opcionesDeSiembra(e).some((o) => o.valor === e.deSiembra) ? null : 'Toca una de las opciones para seguir.'),
      desviar: (e) => {
        if (e.deSiembra === OTRA_COSECHA) return false;
        abrirAsistenteCosecha(e.deSiembra);
        return true;
      },
    },
    pasoDondeLaTiene<EstadoYaCoseche>(chacraPorId),
    {
      id: 'foto',
      pregunta: (e) => palabrasDe(e.tipo).foto,
      ayuda: 'Toca el botón grande: se abre la cámara del teléfono. Toma la foto donde la tienes ahora, donde se vea bien. '
        + 'La foto queda en el certificado que ve el comprador.',
      Contenido: (props) => <PasoFoto {...props} titulo="Tomar foto" donde="Donde la tienes ahora" />,
      validar: (e) => (e.archivoFoto ? null : 'Falta la foto: tómala donde tienes la cosecha.'),
      resumen: () => ({ etiqueta: 'Foto', valor: 'Foto tomada', icono: 'camera' }),
    },
    pasoUnidad<EstadoYaCoseche>((e) => enPasado(e.tipo).medir),
    {
      id: 'cantidad',
      pregunta: (e) => enPasado(e.tipo).cuanto,
      ayuda: (e) => `${enPasado(e.tipo).todo}, en ${nombreUnidad(e)}, aunque ya hayas vendido una parte: lo que vendiste por tu cuenta lo anotas después.`,
      Contenido: ({ estado, cambiar }) => (
        <>
          <CampoNumero id="asistente-cantidad" etiqueta={`Cantidad en ${nombreUnidad(estado)}`} valor={estado.cantidad} minimo={0} maximo={1000000} paso={10} unidad={unidadCorta(estado.unidad || 'kg')} alCambiar={(cantidad) => cambiar({ cantidad })} />
          <p className="asistente-nota">{enPasado(estado.tipo).todo}, aunque ya hayas vendido una parte.</p>
        </>
      ),
      validar: (e) => {
        const n = Number(e.cantidad);
        return e.cantidad !== '' && n >= 1 && n <= 1000000 ? null : `Escribe cuántos ${nombreUnidad(e)} fueron: 1 o más.`;
      },
      resumen: (e) => ({ etiqueta: palabrasDe(e.tipo).resumenCuanto, valor: `${String(Number(e.cantidad)).replace('.', ',')} ${nombreUnidad(e)}`, icono: 'basket' }),
    },
    {
      id: 'fecha',
      pregunta: (e) => enPasado(e.tipo).cuando,
      ayuda: 'Toca "Hoy", "Ayer" u otra opción, o elige el día en el calendario (hasta un año atrás). El comprador ve esta fecha en la página de tu producto.',
      Contenido: ({ estado, cambiar }) => (
        <>
          <CampoFecha id="asistente-fecha-cosecha-real" valor={estado.fecha} minimo={masAntigua} maximo={fechaIso(hoy)} alCambiar={(fecha) => cambiar({ fecha })} atajos={[
            { etiqueta: 'Hoy', fecha: fechaIso(hoy) },
            { etiqueta: 'Ayer', fecha: fechaIso(sumarDias(hoy, -1)) },
            { etiqueta: 'Hace una semana', fecha: fechaIso(sumarDias(hoy, -7)) },
            { etiqueta: 'Hace un mes', fecha: fechaIso(sumarDias(hoy, -30)) },
          ]} />
          <p className="asistente-nota">El comprador ve esta fecha: así sabe cuánto tiempo lleva guardado.</p>
        </>
      ),
      validar: (e) => {
        if (!e.fecha) return 'Elige el día.';
        if (e.fecha > fechaIso(hoy)) return 'No puede ser en el futuro.';
        if (e.fecha < masAntigua) return 'Fue hace más de un año: no se puede registrar.';
        return null;
      },
      resumen: (e) => ({ etiqueta: enPasado(e.tipo).resumenCuando, valor: fechaLegible(e.fecha), icono: 'calendar' }),
    },
    {
      id: 'anotar-gastos',
      pregunta: '¿Quieres anotar lo que gastaste?',
      ayuda: 'No es obligatorio. Si los anotas, sabrás cuánto ganaste de verdad. Si no, podrás vender igual, pero después ya no se pueden agregar.',
      Contenido: ({ estado, cambiar }) => (
        <CampoOpciones nombre="asistente-anotar-gastos" valor={estado.anotarGastos} alCambiar={(v) => cambiar({ anotarGastos: v as 'si' | 'no' })} opciones={[
          { valor: 'si', titulo: 'Sí, anotar mis gastos', detalle: 'Así sabrás cuánto ganaste de verdad', icono: 'coin' },
          { valor: 'no', titulo: 'No, seguir sin gastos', detalle: 'Después ya no se pueden agregar', icono: 'arrow-right' },
        ]} />
      ),
      validar: (e) => (e.anotarGastos ? null : 'Toca una de las opciones para seguir.'),
      resumen: (e) => (e.anotarGastos === 'no' ? { etiqueta: 'Gastos', valor: 'Sin anotar: no sabrás cuánto ganaste', icono: 'coin-off' } : null),
    },
    {
      id: 'gastos',
      omitir: (e) => e.anotarGastos !== 'si',
      pregunta: '¿Cuánto gastaste en cada etapa?',
      ayuda: 'En soles. Toca una etapa para abrirla y llena solo lo que recuerdes: lo demás déjalo vacío. '
        + 'En la mano de obra escribe cuántos peones trabajaron, cuántos días y cuánto le pagaste a cada uno por día.',
      Contenido: ({ estado, cambiar }) => {
        const etapas = etapasDe(estado);
        return (
          <div className="asistente-gastos" id="asistente-gastos-etapas">
            {etapas.length
              ? <CamposGastos plegables etapas={etapas} valores={estado.gastosValores} catalogo={catalogo} alCambiar={(gastosValores) => cambiar({ gastosValores })} />
              : <p className="muted">Ahora no pudimos traer las etapas. Puedes seguir sin anotar los gastos.</p>}
          </div>
        );
      },
      recoger: (e) => ({ gastos: recogerGastos(etapasDe(e), e.gastosValores) }),
      validar: (e) => validarGastos(e.gastos),
      resumen: (e) => ({ etiqueta: 'Gastos', valor: e.gastos?.length ? resumenGastos(e.gastos) : 'Sin anotar: no sabrás cuánto ganaste', icono: e.gastos?.length ? 'coin' : 'coin-off' }),
    },
  ];
}

const esperar = (ms: number) => new Promise((resolver) => { setTimeout(resolver, ms); });

export function AsistenteYaCoseche({ chacras, chacraDelPerfil, registros, catalogo, alCerrar }: {
  chacras: Lugar[]; chacraDelPerfil: Lugar | null; registros: RegistroProduccion[]; catalogo: CatalogoPlantillas | null; alCerrar: () => void;
}) {
  const queryClient = useQueryClient();
  const navegar = useNavigate();
  const chacraElegida = useChacraElegida(chacraDelPerfil);
  const { lugares, chacraPorId, chacraInicial } = lugaresDelAgricultor(chacras, chacraDelPerfil);
  const [config] = useState<ConfigAsistente<EstadoYaCoseche>>(() => {
    // Uno por formulario abierto: si se pierde la respuesta y vuelve a enviar, el servidor sabe que es la misma cosecha.
    const id = nuevoId();
    return {
      titulo: 'Ya coseché',
      icono: 'basket',
      textoFinal: 'Registrar',
      notaFinal: 'Revisa bien: queda en el certificado de tu producto y después no se puede corregir.',
      estadoInicial: {
        chacraId: chacraInicial, cultivo: '', equivalencia: '', deSiembra: '',
        archivoFoto: null, errorFoto: '', fotoGuardadaUrl: null,
        cantidad: '', fecha: '', anotarGastos: '', gastosValores: {},
      },
      pasos: pasosAsistenteYaCoseche(lugares, chacraPorId, registros, catalogo),
      alCerrar,
      enviar: async (estado, ui) => {
        ui.progreso('Registrando…');
        const unidad = estado.unidad || 'kg';
        try {
          const datos: YaCosecheDatos = {
            id,
            chacra_id: await chacraElegida(estado.chacraId),
            cultivo: estado.cultivo,
            plantilla: null, // el servidor la reconoce por el nombre, igual que el asistente
            cantidad_cosechada: Number(estado.cantidad),
            unidad_medida: unidad,
            equivalencia_kg: unidad !== 'kg' ? Number(estado.equivalencia) : null,
            fecha_cosecha: estado.fecha,
            gastos: estado.anotarGastos === 'si' ? gastosParaEnviar(estado.gastos) : [],
            ...(estado.ubicacion ? { latitud: estado.ubicacion.lat, longitud: estado.ubicacion.lng, precision_m: estado.ubicacion.precision ?? null } : {}),
          };
          const registrada = await productores.produccion.yaCoseche(datos, estado.archivoFoto);
          if (!registrada.certificacion_registrada) {
            // La cosecha ya está guardada; faltó su bloque en la cadena. Se intenta una vez más, ya sin la foto.
            await esperar(1500);
            await productores.produccion.yaCoseche(datos, null).catch((err: unknown) => { console.error('sellar la cosecha', err); });
          }
        } catch (err) {
          console.error('registrar la cosecha', err);
          ui.error((err as Error).message || 'No se pudo registrar tu cosecha. Intenta de nuevo.');
          return false;
        }
        toast('Listo ✅ Quedó registrado. Ahora di cómo lo vas a vender.');
        if (Voz.leerSolo) Voz.hablar('Listo. Quedó registrado. Ahora di cómo lo vas a vender y ponle precio.');
        void queryClient.invalidateQueries({ queryKey: ['productor'] });
        void navegar('/productor/borradores');
        return true;
      },
    };
  });
  return <Asistente config={config} />;
}
