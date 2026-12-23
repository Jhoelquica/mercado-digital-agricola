import { request, requestBlob, requestFormData } from './client';
import type { components } from './esquemas/pagos';

type Esquemas = components['schemas'];

export interface CondicionesDePago {
  comision_plataforma_porcentaje: number;
  yape_maximo_por_operacion: number;
  // null si la plataforma no tiene una cuenta configurada para transferir.
  transferencia: { banco: string; titular: string; cuenta: string; cci: string } | null;
  // Cuánto se guarda un pedido sin pagar, y si se paga por transferencia (la hora exacta es la de su pago: vence_en).
  plazo_para_pagar_minutos?: number;
  plazo_transferencia_minutos?: number;
}

// POST /pagos/{pedido_id}/plazo: al elegir transferencia o al abrir Culqi el plazo puede alargarse; vuelve el que vale.
export interface PlazoDelPago {
  pedido_id: string;
  estado: string;
  vence_en: string | null;
}

// POST /pagos/{pedido_id}/cancelar: el comprador cancela su pedido sin pagar ("Cancelar pedido", "Reemplazar").
export interface PedidoCanceladoSinPagar {
  pedido_id: string;
  estado: 'cancelado';
  // devuelto: volvió al catálogo en el acto; por_devolver: Productos no respondió y se reintenta solo; ya_devuelto: el
  // pago ya se había rechazado o vencido.
  stock: 'devuelto' | 'por_devolver' | 'ya_devuelto';
  // false: Pedidos no respondió y lo cancela el aviso en unos segundos.
  pedido_cancelado: boolean;
}

// La fila de la base más lo que el comprador tiene que pagar ahora (null si ya está todo pagado).
export interface Pago {
  id: string;
  pedido_id: string;
  monto: number;
  estado: string | null;
  metodo: string | null;
  culqi_charge_id: string | null;
  fecha_creacion: string | null;
  items: string | null;
  numero_operacion: string | null;
  constancia_objeto: string | null;
  constancia_tipo: string | null;
  fecha_constancia: string | null;
  motivo_rechazo: string | null;
  revisado_por: string | null;
  fecha_revision: string | null;
  monto_adelanto: number | null;
  fecha_adelanto: string | null;
  metodo_saldo: string | null;
  culqi_charge_id_saldo: string | null;
  fecha_saldo: string | null;
  parte_en_revision: string | null;
  vence_en: string | null;
  vencido_en: string | null;
  monto_reembolsado: number | null;
  reembolso_manual: number | null;
  reembolso_ids: string | null;
  motivo_reembolso: string | null;
  fecha_reembolso: string | null;
  // Lo que se devuelve a mano (reembolso_manual), cuando ya se hizo: el día ("AAAA-MM-DD") y la operación.
  devolucion_fecha: string | null;
  devolucion_operacion: string | null;
  parte_a_pagar: string | null;
  monto_a_pagar: number | null;
}

export interface ResultadoCobro {
  estado: string | null;
  parte: string;
  detalle: unknown;
}

export interface TransferenciaEnviada {
  estado: string;
  pedido_id: string;
  numero_operacion: string;
  parte: string;
}

export interface TransferenciaEnRevision {
  pedido_id: string;
  monto: number;
  parte: string;
  monto_total: number;
  estado: string | null;
  numero_operacion: string | null;
  fecha_constancia: string | null;
  motivo_rechazo: string | null;
}

// Lo pagado por transferencia de un pedido cancelado: lo devuelve un admin a mano y lo anota.
export interface DevolucionAMano {
  pedido_id: string;
  monto: number;
  motivo: string | null;
  desde: string;
  // Lleva más de `dias_para_devolver` sin hacerse.
  atrasada: boolean;
  // Con qué operación pagó (null si el pedido pudo pagarse con dos transferencias).
  numero_operacion: string | null;
  tiene_constancia: boolean;
  devuelta_el: string | null;
  operacion_de_la_devolucion: string | null;
}

export interface DevolucionesAMano {
  dias_para_devolver: number;
  pendientes: DevolucionAMano[];
  hechas: DevolucionAMano[];
}

// Un cobro o una devolución que no se resolvió solo (lleva más de 10 minutos en proceso): con la referencia que va en la
// metadata del cargo en Culqi, para buscarlo en su panel.
export interface PagoPorRevisar {
  pedido_id: string;
  tipo: 'cobro' | 'devolucion';
  parte: string | null;
  monto: number;
  desde: string;
  referencia: string | null;
  cargo_id: string | null;
  estado_del_intento: string | null;
  pasadas: number;
  revision_manual: boolean;
  puede_resolver: boolean;
  mensaje: string | null;
}

// Cómo resuelve el admin un caso de "Cobros por revisar en Culqi" (POST /pagos/admin/por-revisar/{referencia}/resolver).
export type ResolucionDelCaso = Esquemas['ResolucionManual'];
export type ResultadoDelCaso = ResolucionDelCaso['resultado'];
export interface CasoResuelto {
  resultado: ResultadoDelCaso;
  pedido_id: string;
  estado_del_pago: string;
}

export const pagos = {
  procesar: (datos: Esquemas['ProcesarPago']) => request<ResultadoCobro>('pagos', '/pagos/procesar', { method: 'POST', body: datos, auth: true }),
  obtener: (pedidoId: string) => request<Pago>('pagos', `/pagos/${pedidoId}`, { auth: true }),
  // Elegir transferencia (2 h desde que se creó el pedido) o abrir Culqi (unos minutos más si quedaban pocos).
  extenderPlazo: (pedidoId: string, motivo: 'transferencia' | 'culqi') =>
    request<PlazoDelPago>('pagos', `/pagos/${pedidoId}/plazo`, { method: 'POST', body: { motivo }, auth: true }),
  // El comprador cancela su pedido sin pagar: el stock vuelve en el acto (409 si su pago se está verificando).
  cancelarPedido: (pedidoId: string) => request<PedidoCanceladoSinPagar>('pagos', `/pagos/${pedidoId}/cancelar`, { method: 'POST', auth: true }),
  // Público: la comisión de la plataforma, el límite de Yape y la cuenta para transferir (null si no hay).
  condiciones: () => request<CondicionesDePago>('pagos', '/pagos/condiciones'),
  // El comprador sube la constancia de su transferencia: el pago queda "en revisión" hasta que un admin la revisa.
  enviarTransferencia: (pedidoId: string, numeroOperacion: string, archivo: File) => {
    const formData = new FormData();
    formData.append('pedido_id', pedidoId);
    formData.append('numero_operacion', numeroOperacion);
    formData.append('archivo', archivo);
    return requestFormData<TransferenciaEnviada>('pagos', '/pagos/transferencia', formData);
  },
  admin: {
    transferencias: () => request<TransferenciaEnRevision[]>('pagos', '/pagos/admin/transferencias', { auth: true }),
    devoluciones: () => request<DevolucionesAMano>('pagos', '/pagos/admin/devoluciones', { auth: true }),
    anotarDevolucion: (pedidoId: string, datos: Esquemas['DevolucionHecha']) =>
      request<DevolucionAMano>('pagos', `/pagos/admin/devoluciones/${pedidoId}/hecha`, { method: 'POST', body: datos, auth: true }),
    porRevisar: () => request<PagoPorRevisar[]>('pagos', '/pagos/admin/por-revisar', { auth: true }),
    resolver: (referencia: string, datos: ResolucionDelCaso) =>
      request<CasoResuelto>('pagos', `/pagos/admin/por-revisar/${referencia}/resolver`, { method: 'POST', body: datos, auth: true }),
    constancia: (pedidoId: string) => requestBlob('pagos', `/pagos/admin/transferencias/${pedidoId}/constancia`),
    aprobar: (pedidoId: string) => request<TransferenciaEnRevision>('pagos', `/pagos/admin/transferencias/${pedidoId}/aprobar`, { method: 'POST', auth: true }),
    rechazar: (pedidoId: string, motivo: string) => request<TransferenciaEnRevision>('pagos', `/pagos/admin/transferencias/${pedidoId}/rechazar`, { method: 'POST', body: { motivo } satisfies Esquemas['RechazarTransferencia'], auth: true }),
  },
};
