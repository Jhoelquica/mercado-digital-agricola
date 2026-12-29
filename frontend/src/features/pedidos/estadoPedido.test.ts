// "Pago en revisión" en Mis pedidos (src/features/pedidos/estadoPedido.ts): lo dice el pago de Pagos, también en un
// re-pago por transferencia sobre un pedido cancelado; si el pago no se pudo leer, lo dice el pedido.   npm test
import { expect, test } from 'vitest';
import type { Pago } from '../../api/pagos';
import type { Pedido } from '../../api/pedidos';
import type { EnvioDetalle } from '../../api/transporte';
import { estadoGeneralPedido, pasosPedido, textoEstadoPago } from './estadoPedido';

const pedido = (estado: string) => ({ id: 'a1b2c3d4-0000-4000-8000-000000000001', estado, items: [], costo_envio: 5 }) as unknown as Pedido;
const pago = (estado: string, metodo = 'transferencia') => ({ estado, metodo }) as unknown as Pago;
const pasoDelPago = (d: Parameters<typeof pasosPedido>[0]) => {
  const paso = pasosPedido(d).find((p) => p.titulo === 'Pago');
  if (!paso) throw new Error('falta el paso del pago');
  return paso;
};

test('con la constancia enviada el pedido dice "Pago en revisión", no "Pago pendiente"', () => {
  const d = { pedido: pedido('en_revision'), envio: null, pago: pago('en_revision') };
  expect(estadoGeneralPedido(d).etiqueta).toBe('Pago en revisión');
  expect([pasoDelPago(d).detalle, pasoDelPago(d).estado]).toEqual(['En revisión', 'actual']);
  expect(textoEstadoPago(d.pago)).toBe('En revisión · transferencia');
});

test('un re-pago por transferencia sobre un pedido cancelado sin motivo también se ve en revisión, no como fallo', () => {
  const d = { pedido: pedido('cancelado'), envio: null, pago: pago('en_revision') };
  expect(estadoGeneralPedido(d).etiqueta).toBe('Pago en revisión');
  expect(pasoDelPago(d).estado).toBe('actual');
});

test('si el pago no se pudo leer, lo dice el pedido de Pedidos', () => {
  expect(estadoGeneralPedido({ pedido: pedido('en_revision'), envio: null, pago: null }).etiqueta).toBe('Pago en revisión');
});

test('aprobada la transferencia, ya no está en revisión', () => {
  const d = { pedido: pedido('confirmado'), envio: null, pago: pago('aprobado') };
  expect(estadoGeneralPedido(d).etiqueta).not.toBe('Pago en revisión');
  expect(pasoDelPago(d).estado).toBe('hecho');
});

test('un pedido grande que lleva el propio agricultor no dice que se busca un repartidor', () => {
  const envio = (estado: string, quien: object) => ({ id: 'e1', estado, ...quien }) as unknown as EnvioDetalle;
  const enCamino = (d: Parameters<typeof pasosPedido>[0]) => pasosPedido(d).find((p) => p.titulo === 'En camino')?.detalle;
  const pagado = { pedido: pedido('confirmado'), pago: pago('aprobado', 'yape') };

  const deEl = { ...pagado, envio: envio('pendiente_entrega_directa', { productor_id: 'p1', repartidor_id: null }) };
  expect([estadoGeneralPedido(deEl).etiqueta, enCamino(deEl)]).toEqual(['Lo lleva el agricultor', 'Lo lleva el agricultor']);
  const salio = { ...pagado, envio: envio('en_camino', { productor_id: 'p1' }) };
  expect([estadoGeneralPedido(salio).etiqueta, enCamino(salio)]).toEqual(['En camino', 'En ruta hacia ti']);
  const sinNadie = { ...pagado, envio: envio('pendiente_asignacion', {}) };
  expect([estadoGeneralPedido(sinNadie).etiqueta, enCamino(sinNadie)]).toEqual(['Preparando tu pedido', 'Buscando repartidor']);
});

test('cancelado y pagado por transferencia: se dice cómo vuelve el dinero, no que ya se devolvió', () => {
  const devuelto = (metodo: string, montos: object) => ({ pedido: pedido('cancelado'), envio: null, pago: { ...pago('reembolsado', metodo), ...montos } as Pago });
  const porCulqi = devuelto('tarjeta', { monto_reembolsado: 108, reembolso_manual: null });
  expect(estadoGeneralPedido(porCulqi).etiqueta).toBe('Cancelado · dinero devuelto');
  expect([pasoDelPago(porCulqi).detalle, textoEstadoPago(porCulqi.pago)]).toEqual(['Devuelto', 'Devuelto · tarjeta']);
  // La API manda los montos como número o como texto, según el servicio.
  for (const reembolso_manual of [108, '108.00']) {
    const aMano = devuelto('transferencia', { monto_reembolsado: 0, reembolso_manual });
    expect(estadoGeneralPedido(aMano).etiqueta).toBe('Cancelado · devolución');
    expect([pasoDelPago(aMano).detalle, textoEstadoPago(aMano.pago)]).toEqual(['Devolución', 'Devolución por transferencia']);
    // Cuando el admin ya la hizo y lo anotó, sí se dice "devuelto".
    const hecha = { ...aMano, pago: { ...aMano.pago, devolucion_fecha: '2026-12-23', devolucion_operacion: 'DEV-9001' } as Pago };
    expect(estadoGeneralPedido(hecha).etiqueta).toBe('Cancelado · dinero devuelto');
    expect([pasoDelPago(hecha).detalle, textoEstadoPago(hecha.pago)]).toEqual(['Devuelto', 'Devuelto · transferencia']);
  }
});
