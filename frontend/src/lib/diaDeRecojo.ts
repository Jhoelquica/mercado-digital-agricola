// El día de recojo de un retiro del almacén (decisión del 2026-12-21): una fecha de calendario en Perú, como la valida el
// servidor (productos/retiros.py): hoy o hasta 7 días adelante. Se cuenta en hora de Perú (UTC−5 todo el año) y no con la
// hora del teléfono: así un teléfono con otra hora no ofrece un día que el servidor rechaza. Si el día termina sin que lo
// recoja, el retiro vence solo y la cantidad vuelve a la venta.

export const DIAS_PARA_RECOGER = 7;
const MS_DIA = 86_400_000;
const MS_HORAS_PERU = -5 * 3_600_000;

/** El día en Perú, como 'AAAA-MM-DD': hoy con 0, mañana con 1. */
export function diaEnPeru(desplazamiento = 0, ahora = Date.now()): string {
  return new Date(ahora + MS_HORAS_PERU + desplazamiento * MS_DIA).toISOString().slice(0, 10);
}

/** Los días que se pueden elegir para recoger: de hoy al séptimo, en orden. */
export function diasParaRecoger(ahora = Date.now()): string[] {
  return Array.from({ length: DIAS_PARA_RECOGER + 1 }, (_, i) => diaEnPeru(i, ahora));
}

/** Cuántos días faltan (en Perú) para un día 'AAAA-MM-DD': 0 si es hoy, 1 si es mañana, negativo si ya pasó. */
export function diasHasta(dia: string, ahora = Date.now()): number {
  return Math.round((Date.parse(`${dia}T00:00:00Z`) - Date.parse(`${diaEnPeru(0, ahora)}T00:00:00Z`)) / MS_DIA);
}

// Los días se arman a las 00:00 UTC y se leen en UTC: así ninguna zona horaria los corre al día anterior.
const enUtc = (dia: string, opciones: Intl.DateTimeFormatOptions) =>
  new Date(`${dia}T00:00:00Z`).toLocaleDateString('es-PE', { ...opciones, timeZone: 'UTC' }).replace(/[.,]/g, '');

/** "martes 23 de diciembre" */
export const diaLargo = (dia: string) => enUtc(dia, { weekday: 'long', day: 'numeric', month: 'long' });

/** "mar 23 dic" */
export const diaCorto = (dia: string) => enUtc(dia, { weekday: 'short', day: 'numeric', month: 'short' });

/** Para frases como "Recógelo {cuando}": "hoy", "mañana" o "el martes 23 de diciembre". */
export function cuandoEs(dia: string, ahora = Date.now()): string {
  const faltan = diasHasta(dia, ahora);
  if (faltan === 0) return 'hoy';
  if (faltan === 1) return 'mañana';
  return `el ${diaLargo(dia)}`;
}

/** Lo mismo, corto, para una ficha o una etiqueta: "hoy", "mañana" o "el mar 23 dic". */
export function cuandoCorto(dia: string, ahora = Date.now()): string {
  const faltan = diasHasta(dia, ahora);
  if (faltan === 0) return 'hoy';
  if (faltan === 1) return 'mañana';
  return `el ${diaCorto(dia)}`;
}

/** Una ficha del selector de días: arriba "Hoy", "Mañana" o el día de la semana; al medio el número; abajo el mes. */
export function fichaDeDia(dia: string, ahora = Date.now()) {
  const faltan = diasHasta(dia, ahora);
  return {
    // Solos, el mes y el día de la semana salen con mayúscula en algunos navegadores ("Dic"): se igualan.
    arriba: faltan === 0 ? 'Hoy' : faltan === 1 ? 'Mañana' : enUtc(dia, { weekday: 'short' }).toLowerCase(),
    numero: enUtc(dia, { day: 'numeric' }),
    mes: enUtc(dia, { month: 'short' }).toLowerCase(),
    // Lo que lee el lector de pantalla: "hoy, lunes 21 de diciembre".
    nombre: faltan === 0 ? `hoy, ${diaLargo(dia)}` : faltan === 1 ? `mañana, ${diaLargo(dia)}` : diaLargo(dia),
  };
}
