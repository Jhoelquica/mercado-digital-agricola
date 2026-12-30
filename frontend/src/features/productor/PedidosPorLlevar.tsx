// Los pedidos que el agricultor lleva él mismo: los del almacén que ningún repartidor puede cargar. Qué lleva, a quién,
// dónde y cuánto gana por llevarlo; después, los mismos pasos que un repartidor (sale y entrega con el código y una foto).
// 21st.dev "Order Tracking": qué va, los pasos y la persona con su botón de llamar. ui-ux-pro-max: los pasos a la vista, una
// sola acción principal por tarjeta y el error junto al campo.
import { useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { Link } from 'react-router';
import type { ProductoMio } from '../../api/productos';
import type { EnvioPorEntregar } from '../../api/transporte';
import { formatearFechaServidor, formatearMoneda } from '../../lib/formato';
import { cantidadCon } from '../../lib/productos';
import { formatearKg } from '../checkout/lejanos';
import { ContactoComprador, FormEntrega, PasosDelEnvio } from '../envios/EntregaConCodigo';
import { enlaceMapaOsm, montoQueGana, useAlmacen, useCondicionesPago } from '../repartidor/comun';
import { useMisProductos, usePedidosPorLlevar } from './comun';

// «3,100 kg», «2 sacos». Sin unidad, lo compraron en la unidad base del producto: la dice el suyo.
type Linea = NonNullable<NonNullable<EnvioPorEntregar['pedido']>['items']>[number];
function cuantoLleva({ cantidad, unidad, producto_id }: Linea, misProductos: ProductoMio[]) {
  const enUnidad = unidad || misProductos.find((p) => p.id === producto_id)?.unidad_medida;
  return enUnidad ? cantidadCon(cantidad ?? 0, enUnidad) : (cantidad ?? 0).toLocaleString('es-PE', { maximumFractionDigits: 2 });
}

function EnlaceMapa({ latitud, longitud, children }: { latitud?: number | null; longitud?: number | null; children: string }) {
  if (latitud == null || longitud == null) return null;
  return <a className="por-llevar-mapa" href={enlaceMapaOsm(latitud, longitud)} target="_blank" rel="noopener"><i className="ti ti-map-pin" aria-hidden="true" /> {children} <i className="ti ti-external-link" aria-hidden="true" /></a>;
}

function TarjetaPorLlevar({ envio, indice, misProductos }: { envio: EnvioPorEntregar; indice: number; misProductos: ProductoMio[] }) {
  const queryClient = useQueryClient();
  const [abierto, setAbierto] = useState(false);
  const { data: condiciones } = useCondicionesPago();
  const { data: almacen } = useAlmacen(true);
  const { pedido } = envio;
  const porcentaje = condiciones?.comision_plataforma_porcentaje;
  const pago = pedido?.costo_envio ? montoQueGana(pedido.costo_envio, porcentaje) : null;
  const refrescar = () => queryClient.invalidateQueries({ queryKey: ['productor', 'por-llevar'] });
  const alEntregar = () => {
    void queryClient.invalidateQueries({ queryKey: ['ganancias'] }); // lo que gana por llevarlo ya está ahí
    return refrescar();
  };
  return (
    <article className="pedido-card por-llevar-card" style={{ animationDelay: `${Math.min(indice, 12) * 35}ms` }} data-envio-id={envio.id} data-pedido-id={envio.pedido_id}>
      <div className="pedido-card-header">
        <div>
          <h4>Pedido #{String(envio.pedido_id).slice(0, 8)}</h4>
          <div className="pedido-fecha">Te toca llevarlo desde el {formatearFechaServidor(envio.fecha_creacion)}</div>
        </div>
        {pago && (
          <p className="por-llevar-gana">
            <span>Ganas por llevarlo</span><strong>{formatearMoneda(pago.neto)}</strong>
            <small>{formatearMoneda(pago.bruto)} de envío menos {porcentaje?.toLocaleString('es-PE')}% de ChakraShop</small>
          </p>
        )}
      </div>
      {pedido ? (
        <div className="por-llevar-datos">
          <section aria-label="Qué llevas">
            <h5><i className="ti ti-package" aria-hidden="true" /> Qué llevas</h5>
            <ul>
              {(pedido.items ?? []).map((i, n) => <li key={n}><strong>{cuantoLleva(i, misProductos)}</strong> de {i.producto_nombre || 'producto'}</li>)}
            </ul>
            {pedido.peso_total_kg != null && <p className="muted">Pesa {formatearKg(pedido.peso_total_kg)} en total.</p>}
            <EnlaceMapa latitud={almacen?.latitud} longitud={almacen?.longitud}>Recógelo en el almacén</EnlaceMapa>
          </section>
          <section aria-label="A quién se lo llevas">
            <h5><i className="ti ti-home" aria-hidden="true" /> A quién se lo llevas</h5>
            <ContactoComprador nombre={pedido.comprador_nombre} telefono={pedido.comprador_telefono} />
            <EnlaceMapa latitud={pedido.destino_latitud} longitud={pedido.destino_longitud}>Ver dónde entregarlo</EnlaceMapa>
          </section>
        </div>
      ) : (
        <p className="envio-aviso espera" role="status">
          <i className="ti ti-hourglass" aria-hidden="true" />
          <span>No pudimos traer qué lleva ni a dónde va. <button type="button" className="btn-link" onClick={() => { void refrescar(); }}>Volver a intentar</button></span>
        </p>
      )}
      <PasosDelEnvio envio={envio} estados={['pendiente_entrega_directa', 'en_camino', 'entregado']} formularioAbierto={abierto} alAbrirFormulario={() => setAbierto(true)} alCambiar={refrescar} />
      <FormEntrega envio={envio} abierto={abierto} pedirUbicacion alCancelar={() => setAbierto(false)} alEntregar={alEntregar} />
    </article>
  );
}

export function PedidosPorLlevar() {
  const { data: envios = [], isError, refetch } = usePedidosPorLlevar();
  const { data: misProductos = [] } = useMisProductos(envios.length > 0);
  if (isError) {
    return (
      <p className="envio-aviso espera" role="alert">
        <i className="ti ti-alert-triangle" aria-hidden="true" />
        <span>No pudimos ver si tienes pedidos por llevar. <button type="button" className="btn-link" onClick={() => { void refetch(); }}>Volver a intentar</button></span>
      </p>
    );
  }
  if (!envios.length) return null;
  return (
    <section id="pedidos-por-llevar" aria-labelledby="por-llevar-titulo">
      <div className="section-header inner"><h3 id="por-llevar-titulo"><i className="ti ti-truck-delivery" aria-hidden="true" /> Pedidos que llevas tú</h3></div>
      <p className="muted">Pesan más de lo que puede cargar un repartidor, así que los llevas tú: el envío que pagó el comprador es para ti. Lo cobras en <Link to="/productor/ganancias">Mis ganancias</Link>.</p>
      <div className="por-llevar-lista">{envios.map((e, i) => <TarjetaPorLlevar key={e.id} envio={e} indice={i} misProductos={misProductos} />)}</div>
    </section>
  );
}
