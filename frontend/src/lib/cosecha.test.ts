// La etiqueta del QR y el día de la cosecha (src/lib/cosecha.ts), y el id que crea el teléfono (src/lib/ids.ts).   npm test
import { afterEach, expect, test, vi } from 'vitest';
import { seguimientoDe, textoDeLaCosecha } from './cosecha';
import { nuevoId } from './ids';

const cadena = (...eventos: string[]) => eventos.map((evento) => ({ evento, datos: 'Cosecha registrada después de cosechar, sin siembra en ChakraShop.' }));

test('Etiqueta: sale del tipo de evento, no del texto del bloque', () => {
  // El texto de todos los bloques dice "sin siembra": lo que manda es el tipo.
  expect(seguimientoDe(cadena('cosecha_registrada', 'llegada_almacen'))).toMatchObject({ clave: 'siembra', texto: 'Seguimiento desde la siembra' });
  expect(seguimientoDe(cadena('cosecha_sin_siembra', 'llegada_almacen', 'retiro_almacen'))).toMatchObject({ clave: 'solo-cosecha', texto: 'Solo cosecha' });
});

test('Etiqueta: sin bloque de cosecha no hay etiqueta', () => {
  expect(seguimientoDe([])).toBeNull();
  expect(seguimientoDe(cadena('llegada_almacen'))).toBeNull();
  expect(seguimientoDe(cadena('certificado_productor', 'verificado_punto_venta', 'venta_directa'))).toBeNull();
});

test('Etiqueta: vale aunque el bloque de la cosecha no sea el primero', () => {
  expect(seguimientoDe(cadena('certificado_productor', 'cosecha_registrada'))?.clave).toBe('siembra');
});

test('Día de la cosecha: qué día fue y hace cuánto', () => {
  const hoy = new Date(2026, 11, 21, 23, 30);
  expect(textoDeLaCosecha('2026-12-10', 'temporada', hoy)).toEqual({ dia: 'Cosechado el 10 de diciembre de 2026', hace: 'hace 11 días' });
  expect(textoDeLaCosecha('2026-12-21', null, hoy)?.hace).toBe('hoy');
  expect(textoDeLaCosecha('2026-12-20T00:00:00', 'frutal', hoy)).toEqual({ dia: 'Cosechado el 20 de diciembre de 2026', hace: 'ayer' });
  expect(textoDeLaCosecha('2026-10-22', null, hoy)?.hace).toBe('hace 60 días');
  expect(textoDeLaCosecha('2026-06-21', null, hoy)?.hace).toBe('hace 6 meses');
  expect(textoDeLaCosecha('2025-12-20', null, hoy)?.hace).toBe('hace 12 meses');
});

test('Día de la cosecha: los huevos se recogen y el queso se elabora', () => {
  const hoy = new Date(2026, 11, 21);
  expect(textoDeLaCosecha('2026-12-18', 'crianza', hoy)).toEqual({ dia: 'Recogido el 18 de diciembre de 2026', hace: 'hace 3 días' });
  expect(textoDeLaCosecha('2026-12-18', 'elaboracion', hoy)?.dia).toBe('Elaborado el 18 de diciembre de 2026');
});

test('Día de la cosecha: sin fecha no se dice nada, y una futura no dice hace cuánto', () => {
  expect(textoDeLaCosecha(null)).toBeNull();
  expect(textoDeLaCosecha('')).toBeNull();
  expect(textoDeLaCosecha('no es una fecha')).toBeNull();
  expect(textoDeLaCosecha('2026-12-22', null, new Date(2026, 11, 21))?.hace).toBe('');
});

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;
afterEach(() => { vi.unstubAllGlobals(); });

test('Id del teléfono: un UUID v4 distinto cada vez, también sin crypto.randomUUID (por http)', () => {
  const real = globalThis.crypto;
  expect(nuevoId()).toMatch(UUID_V4);
  vi.stubGlobal('crypto', { getRandomValues: (a: Uint8Array<ArrayBuffer>) => real.getRandomValues(a) });
  const ids = Array.from({ length: 200 }, nuevoId);
  for (const id of ids) expect(id).toMatch(UUID_V4);
  expect(new Set(ids).size).toBe(200);
});
