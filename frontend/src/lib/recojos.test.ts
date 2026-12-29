import { describe, expect, it } from 'vitest';
import type { EnvioAlmacen, ProductoMio, ResumenFuera } from '../api/productos';
import type { Recojo } from '../api/recojos';
import { porLlevarAlAlmacen, recojoDelEnvio } from './recojos';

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
  const producto = (id: string, estado: string, envio: string | null) => ({ id, estado, fuera: { envio_en_camino: envio ? { id: envio } as EnvioAlmacen : null } as ResumenFuera }) as ProductoMio;

  it('va por envío: también lo que mandó después de publicar', () => {
    const lista = [producto('papa', 'en_transito', 'envio-1'), producto('olluco', 'disponible', 'envio-2'), producto('oca', 'disponible', null), producto('haba', 'borrador', null)];
    expect(porLlevarAlAlmacen(lista).map(({ p, envio }) => [p.id, envio.id])).toEqual([['papa', 'envio-1'], ['olluco', 'envio-2']]);
  });
});
