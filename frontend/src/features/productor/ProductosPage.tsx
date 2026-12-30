// ---- Mis Productos: cómo llega cada cosecha publicada al almacén y los productos publicados (reseñas, fotos,
// certificación, unidades de venta y lo que vende por su cuenta). Aparte, las cosechas que vendió enteras por su cuenta:
// nunca se publicaron, pero sus ventas siguen contando ----
import { useQuery, useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import { Link } from 'react-router';
import { productos, type ProductoMio } from '../../api/productos';
import { SkeletonFilas } from '../../components/SkeletonFilas';
import { Texto } from '../../idioma/IdiomaContext';
import { formatearFechaServidor, formatearMoneda } from '../../lib/formato';
import { cantidadCon, iconoCategoria, nombreCategoria, unidadCorta, unidadPlural } from '../../lib/productos';
import { porLlevarAlAlmacen } from '../../lib/recojos';
import { FORMAS_DE_VENTA } from '../../lib/reparto';
import { MediaProducto, SkeletonProductos } from '../catalogo/TarjetasProducto';
import { abrirModalCertificacion } from '../producto/ModalCertificacion';
import { Estrellas } from '../producto/ResenasDetalle';
import { palabrasDelProducto, useChacras, useMisProductos, useRegistros, type Palabras } from './comun';
import { ChipsFuera, PanelFuera } from './productos/FueraDeChakraShop';
import { GestorFotos } from './productos/GestorFotos';
import { GestorUnidades } from './productos/GestorUnidades';
import { LlegadasAlmacen } from './productos/LlegadasAlmacen';

function ResenasSoloLectura({ productoId }: { productoId: string }) {
  const consulta = useQuery({ queryKey: ['productor', 'resenas', productoId], queryFn: () => productos.listarResenas(productoId), staleTime: Infinity, retry: false });
  if (consulta.isLoading) return <SkeletonFilas cantidad={2} />;
  if (consulta.isError) return <p className="muted">No se pudieron cargar las reseñas.</p>;
  const resenas = consulta.data ?? [];
  if (!resenas.length) return <p className="muted" style={{ paddingTop: 6 }}>Aún no hay reseñas para este producto.</p>;
  return (
    <div className="resenas-lista" style={{ marginTop: 10 }}>
      {resenas.map((r) => (
        <div className="resena-card" key={r.id}>
          <div className="resena-header">
            <span className="resena-usuario">{r.usuario_nombre}</span>
            <span className="rating-stars"><Estrellas promedio={r.calificacion} /></span>
          </div>
          <div className="resena-fecha">{formatearFechaServidor(r.fecha_creacion)}</div>
          {r.comentario && <p className="resena-comentario">{r.comentario}</p>}
        </div>
      ))}
    </div>
  );
}

type Panel = 'resenas' | 'fotos' | 'unidades' | 'fuera';
const NINGUNO: Record<Panel, boolean> = { resenas: false, fotos: false, unidades: false, fuera: false };

function TarjetaProductorProducto({ p, indice, palabras }: { p: ProductoMio & { calificacion_promedio?: number | null; total_resenas?: number }; indice: number; palabras: Palabras }) {
  const stock = Number(p.stock ?? 0);
  const stockBajo = stock > 0 && stock <= 5;
  const sinStock = stock <= 0;
  const totalResenas = Number(p.total_resenas ?? 0);
  const tieneCalificacion = p.calificacion_promedio != null && totalResenas > 0;
  // Reseñas y Fotos se turnan entre sí; Unidades y Por mi cuenta cierran los demás paneles de la tarjeta. Lo abierto una
  // vez queda cargado (Por mi cuenta no: se arma de nuevo al abrirlo, para que los formularios empiecen limpios).
  const [abiertos, setAbiertos] = useState<Record<Panel, boolean>>(NINGUNO);
  const [cargados, setCargados] = useState<Record<Panel, boolean>>(NINGUNO);
  const [fotosCambiadas, setFotosCambiadas] = useState<number | null>(null);
  function alternar(panel: Panel) {
    setCargados({ ...cargados, [panel]: true });
    if (panel === 'resenas') setAbiertos({ ...abiertos, fotos: false, fuera: false, resenas: !abiertos.resenas });
    else if (panel === 'fotos') setAbiertos({ ...abiertos, resenas: false, fuera: false, fotos: !abiertos.fotos });
    else setAbiertos({ ...NINGUNO, [panel]: !abiertos[panel] });
  }
  return (
    <div className="product-card productor-card" style={{ animationDelay: `${Math.min(indice, 12) * 35}ms`, cursor: 'default' }}>
      <div className="product-card-media">
        <MediaProducto producto={p} clase="product-banner" />
        {sinStock && <span className="badge-flotante badge-stock-bajo">Sin stock</span>}
        {!sinStock && stockBajo && <span className="badge-flotante badge-stock-bajo"><i className="ti ti-alert-triangle" /> Poco stock</span>}
      </div>
      <div className="product-card-body">
        <div className="product-card-top">
          <span className="pill pill-categoria">{iconoCategoria(p.categoria)} {nombreCategoria(p.categoria)}</span>
        </div>
        <h4>{p.nombre}</h4>
        <span className="product-price">{formatearMoneda(p.precio)} <span className="price-unit">/ {unidadCorta(p.unidad_medida)}</span></span>
        <span className={`product-stock ${stockBajo || sinStock ? 'low' : ''}`}>{stock > 0 ? `${p.stock} ${unidadPlural(p.unidad_medida, stock)} disponibles` : 'Sin stock'}</span>
        <div className="stock-barra"><div className={`stock-barra-fill ${stockBajo || sinStock ? 'low' : ''}`} style={{ width: `${Math.min(100, (stock / 50) * 100)}%` }} /></div>
        <ChipsFuera p={p} />

        <div className="productor-card-acciones">
          <button type="button" className="btn btn-outline btn-sm btn-toggle-resenas" onClick={() => alternar('resenas')}>
            <i className="ti ti-star" /> {tieneCalificacion ? `${totalResenas} reseña${totalResenas === 1 ? '' : 's'}` : 'Reseñas'}
          </button>
          <button type="button" className="btn btn-outline btn-sm btn-toggle-fotos" onClick={() => alternar('fotos')}><i className="ti ti-camera" /> {fotosCambiadas == null ? 'Fotos' : `Fotos (${fotosCambiadas}/5)`}</button>
          <button type="button" className="btn btn-outline btn-sm btn-ver-certificacion" onClick={() => abrirModalCertificacion(p.id)}><i className="ti ti-link" /> Certificación</button>
          <button type="button" className="btn btn-outline btn-sm btn-toggle-unidades" onClick={() => alternar('unidades')}><i className="ti ti-scale" /> Unidades</button>
          <button type="button" className="btn btn-outline btn-sm btn-toggle-fuera" aria-expanded={abiertos.fuera} onClick={() => alternar('fuera')}><i className="ti ti-building-store" /> {FORMAS_DE_VENTA.porMiCuenta}</button>
        </div>

        <div className={`panel-expandible ${abiertos.resenas ? '' : 'hidden'}`} data-panel="resenas" data-id={p.id}>{cargados.resenas && <ResenasSoloLectura productoId={p.id} />}</div>
        <div className={`panel-expandible ${abiertos.fotos ? '' : 'hidden'}`} data-panel="fotos" data-id={p.id}>{cargados.fotos && <GestorFotos productoId={p.id} alCambiar={setFotosCambiadas} />}</div>
        <div className={`panel-expandible ${abiertos.unidades ? '' : 'hidden'}`} data-panel="unidades" data-id={p.id}>{cargados.unidades && <GestorUnidades producto={p} />}</div>
        {abiertos.fuera && <div className="panel-expandible" data-panel="fuera" data-id={p.id}><PanelFuera p={p} palabras={palabras} /></div>}
      </div>
    </div>
  );
}

// Un borrador que vendió entero por su cuenta se cerró sin publicarse: aquí quedan sus ventas y, si se equivocó, al anular
// una vuelve a sus borradores. No tiene página pública, así que no lleva certificación ni reseñas.
function TarjetaCerrada({ p, indice, palabras }: { p: ProductoMio; indice: number; palabras: Palabras }) {
  const [abierto, setAbierto] = useState(false);
  const vendido = Number(p.fuera?.vendido ?? 0);
  const conPrecio = Number(p.fuera?.cantidad_con_precio ?? 0); // el precio es opcional: solo se suma lo que lo lleva
  return (
    <div className="product-card productor-card productor-card-cerrada" data-producto-id={p.id} style={{ animationDelay: `${Math.min(indice, 12) * 35}ms`, cursor: 'default' }}>
      <div className="product-card-body">
        <span className="pill pill-estado pill-vendido-aparte"><i className="ti ti-circle-check" aria-hidden="true" /> Vendido por mi cuenta</span>
        <h4>{p.nombre}</h4>
        <p className="cerrada-resumen">
          Vendiste <strong>{cantidadCon(vendido, p.unidad_medida)}</strong>
          {conPrecio > 0 && <> y cobraste <strong>{formatearMoneda(p.fuera?.ingreso ?? 0)}</strong>{conPrecio < vendido && ` por ${cantidadCon(conPrecio, p.unidad_medida)}: lo demás lo anotaste sin precio`}</>}.
        </p>
        <button type="button" className="btn btn-outline btn-sm btn-toggle-fuera" aria-expanded={abierto} onClick={() => setAbierto(!abierto)}><i className="ti ti-building-store" aria-hidden="true" /> {abierto ? 'Ocultar mis ventas' : 'Ver mis ventas'}</button>
        {abierto && <div className="panel-expandible" data-panel="fuera" data-id={p.id}><PanelFuera p={p} palabras={palabras} /></div>}
      </div>
    </div>
  );
}

export default function ProductosPage() {
  const queryClient = useQueryClient();
  const misProductos = useMisProductos();
  const registros = useRegistros();
  const chacras = useChacras();
  const lista = misProductos.data ?? [];
  // Los publicados: en camino al almacén (en_transito) y a la venta (disponible).
  const publicados = lista.filter((p) => p.estado !== 'borrador' && p.estado !== 'cerrado');
  const cerrados = lista.filter((p) => p.estado === 'cerrado');
  function refrescar() {
    void queryClient.invalidateQueries({ queryKey: ['productor', 'mis-productos'] });
    void queryClient.invalidateQueries({ queryKey: ['productor', 'recojos'] });
  }
  return (
    <div className="productor-tab-panel active" data-tab-panel="productos">
      {/* Cómo llega al almacén lo que mandó: lo lleva el agricultor o lo recoge un repartidor. */}
      {/* Espera a las cosechas y a las chacras: el recojo empieza marcado en la chacra de ese producto. */}
      {!misProductos.isLoading && !registros.isLoading && !chacras.isLoading && <LlegadasAlmacen porLlevar={porLlevarAlAlmacen(lista)} registros={registros.data ?? []} chacras={chacras.data ?? []} />}

      <div className="section-header inner">
        <h3><Texto clave="seccion.publicados">Mis productos publicados</Texto></h3>
        <button type="button" className="btn btn-outline" id="btn-refrescar-mis-productos" onClick={refrescar}>↻ Refrescar</button>
      </div>
      <div id="mis-productos-grid" className="grid mis-productos-grid">
        {misProductos.isFetching && !publicados.length ? <SkeletonProductos cantidad={3} />
          : publicados.map((p, i) => <TarjetaProductorProducto key={p.id} p={p} indice={i} palabras={palabrasDelProducto(p, registros.data)} />)}
      </div>
      {!misProductos.isLoading && !misProductos.isError && !publicados.length && (
        <div id="mis-productos-empty" className="empty-state">
          <span className="empty-state-icon"><i className="ti ti-seedling" /></span>
          <p><strong>Aún no tienes productos publicados</strong></p>
          <p className="muted">Completa uno de <Link to="/productor/borradores">tus borradores</Link> y publícalo para que aparezca en el catálogo.</p>
        </div>
      )}

      {cerrados.length > 0 && (
        <section className="mis-cerrados" aria-labelledby="mis-cerrados-titulo">
          <div className="section-header inner"><h3 id="mis-cerrados-titulo">Vendido todo por mi cuenta</h3></div>
          <p className="muted">Estas cosechas no se publicaron en ChakraShop, pero cuentan en tu ganancia real.</p>
          <div className="grid mis-productos-grid">{cerrados.map((p, i) => <TarjetaCerrada key={p.id} p={p} indice={i} palabras={palabrasDelProducto(p, registros.data)} />)}</div>
        </section>
      )}
    </div>
  );
}
