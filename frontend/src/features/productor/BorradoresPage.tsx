// ---- Borradores (nacen al completar una cosecha con su foto, o con «Ya coseché»: crear_producto_desde_cosecha en
// productos/main.py): cómo vende la cosecha, el precio, la descripción y las fotos, hasta publicarlo ----
import { useQueryClient } from '@tanstack/react-query';
import { useState } from 'react';
import type { Chacra } from '../../api/chacras';
import type { RegistroProduccion } from '../../api/productores';
import { productos, type ProductoMio } from '../../api/productos';
import { SkeletonFilas } from '../../components/SkeletonFilas';
import { manejarError, toast } from '../../components/Toast';
import { Texto } from '../../idioma/IdiomaContext';
import { formatearMoneda } from '../../lib/formato';
import { CATEGORIAS_PRODUCTO, ICONOS_CATEGORIA, NOMBRE_CATEGORIA } from '../../lib/productos';
import { baseDeReferencia, descripcionSugerida, precioSugerido, SIN_REFERENCIA_SUFICIENTE } from '../../lib/reglas';
import { palabrasDe, useChacras, useMisProductos, useRegistros, type Palabras } from './comun';
import { ComoVendes, useReparto } from './productos/ComoVendes';
import { GestorFotos, useImagenesProducto } from './productos/GestorFotos';
import { GestorUnidades } from './productos/GestorUnidades';
import { TarjetaProductoVistaPrevia } from './productos/VistaPrevia';

// Mismo tope que el servidor (DESCRIPCION_MAXIMA en productos/main.py).
const DESCRIPCION_MAXIMA = 600;

// `base`: "basado en N productos de M productores" (de dónde salió el precio de referencia); vacío si no hay.
interface Sugerencias { precio: number | null; referenciaKg: number | null; base: string; descripcion: string | null }

// H6 (validación con usuarios del 2026-10-14): el precio y la descripción sugeridos salen de la siembra de la que nació el
// borrador. Vienen escritos en los campos si el agricultor todavía no puso nada, y los puede cambiar antes de publicar.
function sugerenciasDeBorrador(p: ProductoMio, registros: RegistroProduccion[], chacras: Chacra[]): Sugerencias {
  const registro = registros.find((r) => String(r.id) === String(p.registro_produccion_id));
  if (!registro) return { precio: null, referenciaKg: null, base: '', descripcion: null };
  const chacra = chacras.find((c) => String(c.id) === String(registro.chacra_id));
  return {
    referenciaKg: registro.precio_referencia_kg,
    base: baseDeReferencia(registro.referencia_productos, registro.referencia_productores),
    precio: precioSugerido({ precioReferenciaKg: registro.precio_referencia_kg, unidad: p.unidad_medida, equivalenciaKg: registro.equivalencia_kg }),
    descripcion: descripcionSugerida({
      cultivo: registro.cultivo, tipo: registro.tipo_produccion, chacra: chacra?.nombre || chacra?.codigo, fechaSiembra: registro.fecha_siembra,
      fechaCosecha: registro.fecha_cosecha_real, cantidad: registro.cantidad_cosechada, unidad: registro.unidad_medida,
    }),
  };
}

function TextoPrecioSugerido({ p, sug }: { p: ProductoMio; sug: Sugerencias }) {
  if (sug.precio == null) {
    // Sin la muestra mínima (3 productos de 2 productores) no se sugiere nada: el campo del precio queda vacío.
    return <><i className="ti ti-info-circle" aria-hidden="true" /><span><strong>{SIN_REFERENCIA_SUFICIENTE}</strong> para «{p.nombre}»: todavía no hay en la tienda al menos 3 productos de 2 productores para comparar. Pon el precio que te parezca justo.</span></>;
  }
  const porKg = p.unidad_medida !== 'kg' ? ` (${formatearMoneda(sug.referenciaKg)} el kg)` : '';
  return <><i className="ti ti-bulb" aria-hidden="true" /><span><strong>Sugerido: {formatearMoneda(sug.precio)} por {p.unidad_medida}</strong>, el precio de referencia de «{p.nombre}» en la tienda{porKg}{sug.base && `, ${sug.base}`}. Puedes cambiarlo.</span></>;
}

const enumerar = new Intl.ListFormat('es', { type: 'conjunction' });

function TarjetaBorrador({ p, indice, sug, palabras }: { p: ProductoMio; indice: number; sug: Sugerencias; palabras: Palabras }) {
  const queryClient = useQueryClient();
  const { data: imagenes = [] } = useImagenesProducto(p.id);
  const [categoria, setCategoria] = useState(p.categoria ?? '');
  // null: todavía no lo tocó, y sigue a lo guardado o a lo sugerido. Recién registrada la cosecha, el borrador puede llegar
  // antes que ella, y las sugerencias salen de ahí.
  const [precioEscrito, setPrecio] = useState<string | null>(null);
  const [descripcionEscrita, setDescripcion] = useState<string | null>(null);
  const precio = precioEscrito ?? String(p.precio ?? sug.precio ?? '');
  const descripcion = descripcionEscrita ?? (p.descripcion || sug.descripcion || '');
  const [verUnidades, setVerUnidades] = useState(false);
  const [unidadesAbiertas, setUnidadesAbiertas] = useState(false);
  const [publicando, setPublicando] = useState(false);
  // Cómo vende su cosecha. Los borradores muy viejos no guardan cuánto se cosechó: en esos no se elige.
  const reparto = useReparto(p);
  const conReparto = p.cantidad_cosechada != null;
  const enAlmacen = conReparto ? reparto.almacen : Number(p.stock ?? 0);
  // Si todo lo vende por su cuenta no hay nada que publicar: se esconde lo demás (mientras corrige una cantidad, no).
  const hayQuePublicar = !conReparto || !reparto.valido || Number(reparto.almacen) > 0 || (reparto.ventaDirecta && Number(reparto.entregoYo) > 0);
  const descripcionFueSugerida = !p.descripcion && Boolean(sug.descripcion);
  const precioNumero = parseFloat(precio);
  const conPrecio = Number.isFinite(precioNumero) && precioNumero > 0;
  const falta = [
    conReparto && !reparto.valido ? 'corregir las cantidades' : '',
    categoria ? '' : 'elegir la categoría',
    conPrecio ? '' : 'poner el precio',
    imagenes.length > 0 ? '' : 'subir una foto',
  ].filter(Boolean);
  // Progreso solo visual (categoría / precio / al menos 1 foto = 3 pasos): ayuda a ver qué falta.
  const progreso = Math.round((((categoria ? 1 : 0) + (conPrecio ? 1 : 0) + (imagenes.length > 0 ? 1 : 0)) / 3) * 100);
  const primeraImagen = [...imagenes].sort((a, b) => (a.orden ?? 0) - (b.orden ?? 0))[0]?.url;

  async function publicar() {
    setPublicando(true);
    try {
      if (conReparto) await reparto.guardar({ almacen: reparto.almacen ?? 0, entregoYo: reparto.entregoYo ?? 0 });
      await productos.actualizar(p.id, { categoria: categoria || null, precio: Number.isFinite(precioNumero) ? precioNumero : null, descripcion: descripcion.trim() });
      await productos.publicar(p.id);
      toast('Producto publicado — ya está visible en el catálogo 🎉');
      // Se recarga la sección: "publicados" necesita datos que este borrador no tenía (la imagen principal, p. ej.).
      await queryClient.invalidateQueries({ queryKey: ['productor', 'mis-productos'] });
      void queryClient.invalidateQueries({ queryKey: ['productor', 'recojos'] });
      void queryClient.invalidateQueries({ queryKey: ['catalogo'] });
    } catch (err) {
      manejarError(err, 'publicar el producto');
      setPublicando(false);
    }
  }

  return (
    <div className="pedido-card borrador-card" style={{ animationDelay: `${Math.min(indice, 12) * 35}ms` }} data-producto-id={p.id}>
      <div className="borrador-card-header">
        <h4>{p.nombre} <span className="pill pill-estado pill-pendiente"><i className="ti ti-pencil" /> Borrador</span></h4>
        {hayQuePublicar && <div className="borrador-progreso-wrap">{progreso}% completo <div className="borrador-progreso-barra"><div className="borrador-progreso-fill" style={{ width: `${progreso}%` }} /></div></div>}
      </div>
      <div className="borrador-card-body">
        {conReparto ? <ComoVendes p={p} palabras={palabras} r={reparto} deshabilitado={publicando} />
          : <p className="muted">{Number(p.stock)} {p.unidad_medida} de tu cosecha: completa lo que falta para publicarlo.</p>}

        {hayQuePublicar && (
          <>
            <div className="publicar-layout">
              <div className="form-grid">
                <label>Categoría
                  <select className="borrador-categoria" value={categoria} disabled={publicando} onChange={(e) => setCategoria(e.target.value)}>
                    <option value="">Elige una categoría</option>
                    {CATEGORIAS_PRODUCTO.map((c) => <option key={c} value={c}>{ICONOS_CATEGORIA[c]} {NOMBRE_CATEGORIA[c]}</option>)}
                  </select>
                </label>
                <label>Precio (S/ por {p.unidad_medida})
                  <input type="number" className="borrador-precio" min="0" step="0.01" placeholder="0.00" value={precio} disabled={publicando} aria-describedby={`borrador-precio-ayuda-${p.id}`} onChange={(e) => setPrecio(e.target.value)} />
                  <span className="borrador-sugerencia" id={`borrador-precio-ayuda-${p.id}`}><TextoPrecioSugerido p={p} sug={sug} /></span>
                </label>
                <label><span>Descripción <span className="borrador-opcional">(opcional)</span></span>
                  <textarea className="borrador-descripcion" rows={4} maxLength={DESCRIPCION_MAXIMA} aria-describedby={`borrador-desc-ayuda-${p.id}`} disabled={publicando}
                    placeholder="Ej.: Papa amarilla de altura, cosechada a mano en Quinua. Ideal para puré y sancochado." value={descripcion} onChange={(e) => setDescripcion(e.target.value)} />
                  <span className="borrador-descripcion-pie" id={`borrador-desc-ayuda-${p.id}`}>
                    <span>{descripcionFueSugerida
                      ? 'Te la escribimos con los datos de tu cosecha: cámbiala como quieras o agrégale la variedad y para qué sirve.'
                      : 'Cuenta la variedad, cómo la cultivaste o para qué sirve. Sale en la página del producto.'}</span>
                    <span className={`borrador-descripcion-contador${descripcion.length >= DESCRIPCION_MAXIMA * 0.9 ? ' cerca' : ''}`} aria-live="polite">{descripcion.length}/{DESCRIPCION_MAXIMA}</span>
                  </span>
                </label>
              </div>
              <div className="publicar-preview">
                <span className="publicar-preview-label"><i className="ti ti-eye" /> Vista previa</span>
                <div className="borrador-preview-card">
                  <TarjetaProductoVistaPrevia producto={{ ...p, categoria: categoria || p.categoria, precio: Number.isFinite(precioNumero) ? precioNumero : 0, stock: enAlmacen ?? p.stock, imagen_principal: primeraImagen || p.imagen_principal }} />
                </div>
              </div>
            </div>

            <div className="fotos-upload-bloque">
              <div className="fotos-upload-header">
                <h4><i className="ti ti-camera" /> Fotos del producto</h4>
              </div>
              <p className="muted">La primera foto será la principal en el catálogo. Formatos: JPG, PNG o WEBP.</p>
              <div className="gestor-fotos-borrador"><GestorFotos productoId={p.id} /></div>
            </div>

            <div className="fotos-upload-bloque">
              <div className="fotos-upload-header">
                <h4><i className="ti ti-scale" /> Unidades de venta adicionales</h4>
                <button type="button" className="btn btn-outline btn-sm btn-toggle-unidades" disabled={publicando} onClick={() => { setVerUnidades(!verUnidades); setUnidadesAbiertas(true); }}>Ver / editar</button>
              </div>
              <p className="muted">Editable en cualquier momento, publicado o no.</p>
              <div className={`panel-expandible ${verUnidades ? '' : 'hidden'}`} data-panel="unidades" data-id={p.id}>{unidadesAbiertas && <GestorUnidades producto={p} />}</div>
            </div>

            {falta.length > 0 && <p className="borrador-falta" id={`borrador-falta-${p.id}`}><i className="ti ti-list-check" aria-hidden="true" /><span>Para publicar te falta <strong>{enumerar.format(falta)}</strong>.</span></p>}
            <button type="button" className="btn btn-primary btn-block btn-publicar-borrador" data-producto-id={p.id} aria-describedby={falta.length > 0 ? `borrador-falta-${p.id}` : undefined}
              disabled={falta.length > 0 || publicando} onClick={() => { void publicar(); }}>{publicando ? 'Publicando…' : 'Publicar'}</button>
          </>
        )}
      </div>
    </div>
  );
}

export default function BorradoresPage() {
  const misProductos = useMisProductos();
  const registros = useRegistros();
  const chacras = useChacras();
  const borradores = (misProductos.data ?? []).filter((p) => p.estado === 'borrador');
  // Las siembras y las chacras dan el precio y la descripción sugeridos; si fallan, el borrador sale sin ellos.
  const listos = !misProductos.isLoading && !registros.isLoading && !chacras.isLoading;
  return (
    <div className="productor-tab-panel active" data-tab-panel="borradores">
      <div className="section-header inner">
        <h3><i className="ti ti-pencil" /> <Texto clave="seccion.borradores">Borradores pendientes de completar</Texto></h3>
      </div>
      <div id="productor-borradores-lista" className="borradores-lista">
        {!listos && <SkeletonFilas cantidad={1} />}
        {listos && borradores.map((p, i) => (
          <TarjetaBorrador key={p.id} p={p} indice={i} sug={sugerenciasDeBorrador(p, registros.data ?? [], chacras.data ?? [])}
            palabras={palabrasDe(registros.data?.find((r) => String(r.id) === String(p.registro_produccion_id))?.tipo_produccion)} />
        ))}
      </div>
      {listos && !misProductos.isError && !borradores.length && (
        <div id="productor-borradores-empty" className="empty-state">
          <span className="empty-state-icon"><i className="ti ti-pencil" /></span>
          <p><strong>No tienes borradores pendientes</strong></p>
          <p className="muted">Cuando completes una cosecha, o registres con «Ya coseché» la que ya tienes, nace aquí su borrador: eliges cómo la vendes, le pones precio y lo publicas.</p>
        </div>
      )}
    </div>
  );
}
