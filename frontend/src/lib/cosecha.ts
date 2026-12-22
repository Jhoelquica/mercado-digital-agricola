// Lo que el comprador sabe de la cosecha de un producto: cómo entró a ChakraShop (la etiqueta del QR) y qué día se cosechó.

// ---------------------------------------------------------------- «Seguimiento desde la siembra» o «Solo cosecha»
export interface Seguimiento { clave: 'siembra' | 'solo-cosecha'; texto: string; icono: string; explicacion: string }

export const COSECHA_SIN_SIEMBRA = 'cosecha_sin_siembra';

// Sale del TIPO del bloque de la cosecha, que entra en el hash, y nunca de leer el texto sellado: si un día cambia el
// texto, la etiqueta no se rompe. Todas las cosechas de antes de «Ya coseché» vienen de una siembra.
const SEGUIMIENTO_POR_EVENTO: Record<string, Seguimiento> = {
  cosecha_registrada: {
    clave: 'siembra', texto: 'Seguimiento desde la siembra', icono: 'seedling',
    explicacion: 'El agricultor registró primero la siembra (o el inicio de su producción) y después la cosecha.',
  },
  [COSECHA_SIN_SIEMBRA]: {
    clave: 'solo-cosecha', texto: 'Solo cosecha', icono: 'basket',
    explicacion: 'El agricultor lo registró cuando ya tenía la cosecha: de la siembra (o el inicio de su producción) no hay datos.',
  },
};

// null si la cadena no tiene bloque de cosecha: de lo que no se sabe no se pone etiqueta.
export function seguimientoDe(historial: { evento: string }[]): Seguimiento | null {
  for (const bloque of historial) {
    const seguimiento = SEGUIMIENTO_POR_EVENTO[bloque.evento];
    if (seguimiento) return seguimiento;
  }
  return null;
}

// ---------------------------------------------------------------- el día de la cosecha en la página del producto
const DICHO_POR_TIPO: Record<string, string> = { crianza: 'Recogido', elaboracion: 'Elaborado' };
const DIAS_EN_UN_MES = 30.4;

// "Cosechado el 10 de diciembre de 2026" y "hace 11 días", para que el comprador sepa cuánto lleva guardado. Las fechas de
// cosecha son días de calendario ("2026-12-10"): se comparan con el día de hoy del teléfono, sin zona horaria.
export function textoDeLaCosecha(fecha: string | null | undefined, tipo?: string | null, hoy = new Date()): { dia: string; hace: string } | null {
  const partes = /^(\d{4})-(\d{2})-(\d{2})/.exec(fecha || '');
  if (!partes) return null;
  const [anio, mes, dia] = [Number(partes[1]), Number(partes[2]) - 1, Number(partes[3])];
  const legible = new Date(anio, mes, dia).toLocaleDateString('es-PE', { day: 'numeric', month: 'long', year: 'numeric' });
  const dias = Math.round((Date.UTC(hoy.getFullYear(), hoy.getMonth(), hoy.getDate()) - Date.UTC(anio, mes, dia)) / 86_400_000);
  const meses = Math.round(dias / DIAS_EN_UN_MES);
  const hace = dias < 0 ? '' : dias === 0 ? 'hoy' : dias === 1 ? 'ayer' : dias <= 60 ? `hace ${dias} días` : `hace ${meses} meses`;
  return { dia: `${DICHO_POR_TIPO[tipo || ''] ?? 'Cosechado'} el ${legible}`, hace };
}
