// «¿Cómo vendes tu cosecha?»: cuánto de una cosecha va a cada una de las tres opciones del borrador (desde el almacén, lo
// entrego yo, por mi cuenta). Los topes los cuida el servidor (productos/main.py: _stock_valido_del_borrador,
// cambiar_oferta_directa y registrar_venta_fuera); aquí se adelantan para avisar junto a cada campo.

// Los nombres dicen cómo se vende, no dónde está el producto (decisión del 2026-12-21). El comprador ve otro texto
// («Directo del agricultor»).
export const FORMAS_DE_VENTA = {
  almacen: 'En ChakraShop, desde el almacén',
  entregoYo: 'En ChakraShop, lo entrego yo',
  porMiCuenta: 'Por mi cuenta',
} as const;

export interface Cosecha {
  cosechada: number;
  vendido: number;          // lo que ya anotó como vendido por su cuenta
  ofertaGuardada: number;   // lo que ya tenía en «lo entrego yo»
  ventaDirecta: boolean;    // el interruptor: apagado, «lo entrego yo» solo se puede bajar
}

export interface Reparto {
  almacen: number | null;       // null: lo escrito no vale
  entregoYo: number | null;
  maximoAlmacen: number;
  maximoEntregoYo: number;
  porMiCuenta: number;          // lo que le queda para vender por su cuenta (sin lo que ya vendió)
}

const dosDecimales = (n: number) => Math.round(n * 100) / 100;

// Un entero desde 0, o null: el stock y las ofertas son enteros en el servidor.
function entero(texto: string): number | null {
  const limpio = texto.trim();
  return /^\d{1,9}$/.test(limpio) ? Number(limpio) : null;
}

// `almacen` null es «Todo»: lo que no puso en otra opción, que es como nace el borrador. Así, cuando pone algo en «lo
// entrego yo» o anota una venta, lo del almacén baja solo: el agricultor no tiene que restar.
// `entregoYo` vacío es 0; en el almacén, vacío no vale (si no, al borrar para escribir otro número parecería que no manda
// nada).
export function repartir(c: Cosecha, almacen: string | null, entregoYo: string): Reparto {
  const libre = Math.max(0, dosDecimales(c.cosechada - c.vendido));
  const enAlmacen = almacen === null ? null : entero(almacen);
  const entrega = entregoYo.trim() === '' ? 0 : entero(entregoYo);

  const queDejaElAlmacen = Math.max(0, Math.floor(dosDecimales(libre - (enAlmacen ?? 0))));
  const maximoEntregoYo = c.ventaDirecta ? queDejaElAlmacen : Math.min(c.ofertaGuardada, queDejaElAlmacen);
  const maximoAlmacen = Math.max(0, Math.floor(dosDecimales(libre - (entrega ?? 0))));

  const entregoYoVale = entrega !== null && entrega <= maximoEntregoYo ? entrega : null;
  const propuesto = almacen === null ? maximoAlmacen : enAlmacen;
  const almacenVale = propuesto !== null && propuesto <= maximoAlmacen ? propuesto : null;
  return {
    almacen: almacenVale,
    entregoYo: entregoYoVale,
    maximoAlmacen,
    maximoEntregoYo,
    porMiCuenta: Math.max(0, dosDecimales(libre - (almacenVale ?? 0) - (entregoYoVale ?? 0))),
  };
}

export interface Cantidades { almacen: number; entregoYo: number }

// En qué orden se guardan los dos cambios: primero el que baja, para que el que sube tenga de dónde salir (el servidor
// revisa cada uno contra lo que está guardado en ese momento).
export function cambiosDelReparto(antes: Cantidades, despues: Cantidades): (keyof Cantidades)[] {
  const cambios = (['almacen', 'entregoYo'] as const).filter((opcion) => despues[opcion] !== antes[opcion]);
  return despues.entregoYo < antes.entregoYo ? cambios.reverse() : cambios;
}

// Al anotar una venta desde el borrador: si lo que le queda por su cuenta no alcanza, sale de lo que pensaba mandar al
// almacén, que todavía es solo un plan (nada viajó). De «lo entrego yo» nunca: eso lo baja él primero (decisión del
// 2026-12-21).
export function almacenTrasVender(almacen: number, porMiCuenta: number, cantidad: number): number {
  const falta = dosDecimales(cantidad - porMiCuenta);
  return falta > 0 ? Math.max(0, Math.floor(dosDecimales(almacen - falta))) : almacen;
}
