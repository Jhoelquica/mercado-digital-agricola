import { describe, expect, it } from 'vitest';
import { almacenTrasVender, cambiosDelReparto, repartir, type Cosecha } from './reparto';

const cosecha = (cambios: Partial<Cosecha> = {}): Cosecha => ({ cosechada: 1000, vendido: 0, ofertaGuardada: 0, ventaDirecta: true, ...cambios });

describe('repartir la cosecha', () => {
  it('nace con todo al almacén', () => {
    expect(repartir(cosecha(), null, '')).toMatchObject({ almacen: 1000, entregoYo: 0, porMiCuenta: 0 });
  });

  it('lo que no manda al almacén queda por su cuenta', () => {
    expect(repartir(cosecha(), '700', '')).toMatchObject({ almacen: 700, entregoYo: 0, porMiCuenta: 300 });
  });

  it('con «Todo», lo que entrega él sale solo del almacén', () => {
    expect(repartir(cosecha(), null, '200')).toMatchObject({ almacen: 800, entregoYo: 200, porMiCuenta: 0 });
    // Si después lo baja, el almacén vuelve a subir.
    expect(repartir(cosecha(), null, '40')).toMatchObject({ almacen: 960, entregoYo: 40, porMiCuenta: 0 });
  });

  it('las tres opciones a la vez', () => {
    expect(repartir(cosecha({ vendido: 100 }), '500', '200')).toEqual({
      almacen: 500, entregoYo: 200, maximoAlmacen: 700, maximoEntregoYo: 400, porMiCuenta: 200,
    });
  });

  it('puede no mandar nada: todo por su cuenta', () => {
    expect(repartir(cosecha(), '0', '')).toMatchObject({ almacen: 0, entregoYo: 0, porMiCuenta: 1000 });
  });

  it('no se reparte más de lo que hay', () => {
    expect(repartir(cosecha(), '1001', '').almacen).toBeNull();
    expect(repartir(cosecha({ vendido: 300 }), '800', '')).toMatchObject({ almacen: null, maximoAlmacen: 700 });
    const seCruzan = repartir(cosecha(), '900', '200');
    expect(seCruzan).toMatchObject({ almacen: null, entregoYo: null, maximoAlmacen: 800, maximoEntregoYo: 100 });
    expect(repartir(cosecha(), null, '1500')).toMatchObject({ entregoYo: null, maximoEntregoYo: 1000 });
  });

  it('solo cantidades enteras desde 0, y el almacén no puede quedar vacío', () => {
    for (const malo of ['', '  ', '-5', '12.5', '1e3', 'todo']) expect(repartir(cosecha(), malo, '').almacen).toBeNull();
    for (const malo of ['-5', '12.5', 'x']) expect(repartir(cosecha(), null, malo).entregoYo).toBeNull();
  });

  it('con decimales vendidos, lo que sobra de un entero queda por su cuenta', () => {
    expect(repartir(cosecha({ cosechada: 100, vendido: 12.5 }), null, '')).toMatchObject({ almacen: 87, porMiCuenta: 0.5 });
  });

  describe('con la venta directa apagada', () => {
    it('«lo entrego yo» no se puede subir', () => {
      expect(repartir(cosecha({ ventaDirecta: false }), '500', '100')).toMatchObject({ entregoYo: null, maximoEntregoYo: 0 });
      expect(repartir(cosecha({ ventaDirecta: false, ofertaGuardada: 200 }), '500', '300')).toMatchObject({ entregoYo: null, maximoEntregoYo: 200 });
    });

    it('lo que ya tenía ahí se puede dejar, bajar o quitar', () => {
      const conOferta = cosecha({ ventaDirecta: false, ofertaGuardada: 200 });
      expect(repartir(conOferta, null, '200')).toMatchObject({ almacen: 800, entregoYo: 200 });
      expect(repartir(conOferta, '500', '50')).toMatchObject({ entregoYo: 50, porMiCuenta: 450 });
      expect(repartir(conOferta, null, '0')).toMatchObject({ almacen: 1000, entregoYo: 0 });
    });
  });
});

describe('en qué orden se guardan los cambios', () => {
  it('nada que guardar', () => {
    expect(cambiosDelReparto({ almacen: 700, entregoYo: 0 }, { almacen: 700, entregoYo: 0 })).toEqual([]);
  });

  it('primero lo que baja', () => {
    expect(cambiosDelReparto({ almacen: 1000, entregoYo: 0 }, { almacen: 700, entregoYo: 300 })).toEqual(['almacen', 'entregoYo']);
    expect(cambiosDelReparto({ almacen: 700, entregoYo: 300 }, { almacen: 1000, entregoYo: 0 })).toEqual(['entregoYo', 'almacen']);
  });

  it('solo lo que cambió', () => {
    expect(cambiosDelReparto({ almacen: 1000, entregoYo: 0 }, { almacen: 600, entregoYo: 0 })).toEqual(['almacen']);
    expect(cambiosDelReparto({ almacen: 600, entregoYo: 200 }, { almacen: 600, entregoYo: 100 })).toEqual(['entregoYo']);
  });
});

describe('anotar una venta desde el borrador', () => {
  it('si le queda por su cuenta, lo del almacén no cambia', () => {
    expect(almacenTrasVender(700, 300, 300)).toBe(700);
  });

  it('si no alcanza, sale de lo que pensaba mandar al almacén', () => {
    expect(almacenTrasVender(1000, 0, 100)).toBe(900);
    expect(almacenTrasVender(700, 300, 350)).toBe(650);
    expect(almacenTrasVender(1000, 0, 1000)).toBe(0);
  });

  it('con decimales, el almacén baja al entero de abajo', () => {
    expect(almacenTrasVender(1000, 0, 12.5)).toBe(987);
    expect(almacenTrasVender(87, 0.5, 87.5)).toBe(0);
  });
});
