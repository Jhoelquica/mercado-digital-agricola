import { describe, expect, it } from 'vitest';
import type { EnvioEnCamino, ProductoMio, ResumenFuera } from '../api/productos';
import type { Recojo } from '../api/recojos';
import { fletePorAcordarDeNuevo, porLlevarAlAlmacen, puedeMandarMenos, quePasaAlMandarMenos, recojoDelEnvio, sacarDelEnvio } from './recojos';

const recojo = (cambios: Partial<Recojo>) => ({ id: 'r1', producto_id: 'papa', envio_almacen_id: 'envio-1', estado: 'propuesto', ...cambios }) as Recojo;

describe('el recojo de un envío al almacén', () => {
  it('es el de ese envío, no el de otro del mismo producto', () => {
    const lista = [recojo({ id: 'del primero', envio_almacen_id: 'envio-1', estado: 'asignado' }), recojo({ id: 'del segundo', envio_almacen_id: 'envio-2' })];
    expect(recojoDelEnvio(lista, 'papa', 'envio-2')?.id).toBe('del segundo');
    expect(recojoDelEnvio(lista, 'papa', 'envio-3')).toBeNull();
  });

  it('solo cuenta el que está en curso', () => {
    expect(recojoDelEnvio([recojo({ estado: 'cancelado' }), recojo({ estado: 'completado' })], 'papa', 'envio-1')).toBeNull();
    expect(recojoDelEnvio([recojo({ estado: 'cancelado' }), recojo({ id: 'nuevo', estado: 'en_camino' })], 'papa', 'envio-1')?.id).toBe('nuevo');
  });

  it('uno de antes, sin su envío, vale por el producto', () => {
    const deAntes = [recojo({ envio_almacen_id: null })];
    expect(recojoDelEnvio(deAntes, 'papa', 'envio-1')?.id).toBe('r1');
    expect(recojoDelEnvio(deAntes, 'olluco', 'envio-1')).toBeNull();
  });
});

describe('lo que falta llevar al almacén', () => {
  const producto = (id: string, estado: string, envio: string | null) => ({ id, estado, fuera: { envio_en_camino: envio ? { id: envio } as EnvioEnCamino : null } as ResumenFuera }) as ProductoMio;

  it('va por envío: también lo que mandó después de publicar', () => {
    const lista = [producto('papa', 'en_transito', 'envio-1'), producto('olluco', 'disponible', 'envio-2'), producto('oca', 'disponible', null), producto('haba', 'borrador', null)];
    expect(porLlevarAlAlmacen(lista).map(({ p, envio }) => [p.id, envio.id])).toEqual([['papa', 'envio-1'], ['olluco', 'envio-2']]);
  });
});

describe('mandar menos al almacén', () => {
  const papa = { nombre: 'Papa amarilla', estado: 'en_transito', unidad_medida: 'kg', fuera: null } as ProductoMio;
  const envio = (reservado = { personas: 0, cantidad: 0 }) => ({ id: 'envio-1', cantidad: 600, reservado }) as EnvioEnCamino;
  const conRepartidor = (cambios: Partial<Recojo> = {}) => recojo({ modalidad: 'repartidor', estado: 'asignado', transporte_contratado: null, ...cambios });
  const camion = { nombre: 'Juan Quispe' } as Recojo['transporte_contratado'];
  const textos = (...args: Parameters<typeof quePasaAlMandarMenos>) => quePasaAlMandarMenos(...args).map((x) => x.texto);

  it('se puede hasta que la recojan o, si la lleva él, hasta que llegue', () => {
    expect(puedeMandarMenos(null)).toBe(true);
    for (const estado of ['pendiente_asignacion', 'propuesto', 'asignado', 'en_camino']) expect(puedeMandarMenos(recojo({ estado }))).toBe(true);
    for (const estado of ['recogido', 'en_almacen']) expect(puedeMandarMenos(recojo({ estado }))).toBe(false);
  });

  it('para anotar una venta saca del envío solo lo que falta, en enteros', () => {
    expect(sacarDelEnvio(80, 50, 400)).toBe(30);
    expect(sacarDelEnvio(50, 50, 400)).toBeNull();      // le alcanza: no hace falta
    expect(sacarDelEnvio(450, 50, 400)).toBe(400);      // todo el envío
    expect(sacarDelEnvio(450.01, 50, 400)).toBeNull();  // ni así alcanza
    expect(sacarDelEnvio(10.2, 0.5, 10)).toBe(10);
    expect(sacarDelEnvio(0.3, 0.1, 5)).toBe(1);
    expect(sacarDelEnvio(16.1, 15.1, 5)).toBe(1);       // 16.1 - 15.1 da 1.0000000000000018
  });

  it('una parte: el recojo se calcula otra vez y se avisa a quien iba', () => {
    expect(textos(papa, envio(), conRepartidor(), 300)).toEqual(['Pesa menos: el costo del recojo se calcula otra vez.', 'Le avisamos al repartidor cuánto va a cargar.']);
    expect(textos(papa, envio(), conRepartidor({ estado: 'pendiente_asignacion' }), 300)).toEqual(['Pesa menos: el costo del recojo se calcula otra vez.']);
    expect(textos(papa, envio(), conRepartidor({ transporte_contratado: camion }), 300)).toEqual(['Le avisamos al administrador para que acuerde otra vez el flete con Juan Quispe.']);
    expect(textos(papa, envio(), recojo({ modalidad: 'productor', estado: 'en_camino' }), 300)).toEqual([]);
    expect(textos(papa, envio(), null, 300)).toEqual([]);
  });

  it('nada: se anula el envío y, si no tiene otra cosa en ChakraShop, vuelve a borradores', () => {
    const vuelve = 'Papa amarilla sale del catálogo y vuelve a tus borradores. Puedes publicar otra vez cuando quieras.';
    expect(textos(papa, envio(), conRepartidor(), 0)).toEqual(['Se anulan este envío y su recojo.', vuelve, 'Le avisamos al repartidor que ya no vaya.']);
    expect(textos(papa, envio(), conRepartidor({ transporte_contratado: camion }), 0)).toEqual(['Se anulan este envío y su recojo.', vuelve, 'Le avisamos al administrador para que Juan Quispe ya no vaya.']);
    expect(textos(papa, envio(), null, 0)).toEqual(['Se anula este envío.', vuelve]);
    // Ya se vende en el almacén (es su segundo envío), o entrega él una parte: sigue publicado.
    expect(textos({ ...papa, estado: 'disponible' }, envio(), null, 0)).toEqual(['Se anula este envío.']);
    expect(textos({ ...papa, fuera: { oferta_directa: { asignada: 50 } } as ResumenFuera }, envio(), null, 0)).toEqual(['Se anula este envío.']);
  });

  it('advierte cuando lo reservado suma más de lo que queda', () => {
    const cuidados = (e: EnvioEnCamino, cantidad: number) => quePasaAlMandarMenos(papa, e, null, cantidad).filter((x) => x.cuidado).map((x) => x.texto);
    const tres = envio({ personas: 3, cantidad: 450 });
    expect(cuidados(tres, 300)).toEqual(['3 personas reservaron 450 kg en total: con 300 kg no alcanza para todas.']);
    expect(cuidados(tres, 450)).toEqual([]);
    expect(cuidados(envio({ personas: 1, cantidad: 450 }), 300)).toEqual(['Una persona reservó 450 kg: con 300 kg no le alcanza.']);
    expect(cuidados(tres, 0)).toEqual(['3 personas lo reservaron: les avisamos que por ahora no llega.']);
    expect(cuidados(envio({ personas: 1, cantidad: 0 }), 0)).toEqual(['Una persona lo reservó: le avisamos que por ahora no llega.']); // no dijo cuánto
    expect(cuidados(envio({ personas: 1, cantidad: 0 }), 300)).toEqual([]);
  });

  it('el flete contratado se acuerda otra vez solo si bajó después de acordarlo', () => {
    const contratado = recojo({ estado: 'asignado', transporte_contratado: camion, fecha_aceptado: '2026-12-30T15:00:00' });
    expect(fletePorAcordarDeNuevo({ bajado_en: '2026-12-30T15:00:01' }, contratado)).toBe(true);
    expect(fletePorAcordarDeNuevo({ bajado_en: '2026-12-30T14:59:59' }, contratado)).toBe(false);
    expect(fletePorAcordarDeNuevo({ bajado_en: null }, contratado)).toBe(false);
    expect(fletePorAcordarDeNuevo({ bajado_en: '2026-12-30T15:00:01' }, { ...contratado, fecha_aceptado: null })).toBe(true); // de antes de guardar la fecha
    expect(fletePorAcordarDeNuevo({ bajado_en: '2026-12-30T15:00:01' }, { ...contratado, transporte_contratado: null })).toBe(false);
    expect(fletePorAcordarDeNuevo({ bajado_en: '2026-12-30T15:00:01' }, { ...contratado, estado: 'recogido' })).toBe(false);
  });
});
