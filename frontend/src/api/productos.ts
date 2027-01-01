import { request, requestFormData } from './client';
import type { components } from './esquemas/productos';
import { exigirImagenLiviana } from './errors';
import { normalizarImagenesDeProducto, normalizarUrlImagen } from './imagenes';

type Esquemas = components['schemas'];

export interface UnidadAlternativa {
  id: string;
  unidad: string;
  precio: number;
  factor_a_base: number;
}

export interface UnidadAlternativaGuardada extends UnidadAlternativa {
  producto_id: string;
}

export interface ImagenProducto {
  id: string;
  url: string;
  orden: number | null;
}

// Decimal llega como número, también desde la caché (ver productos/cache.py).
interface ProductoBase {
  id: string;
  productor_id: string;
  productor_nombre: string;
  nombre: string;
  categoria: string | null;
  precio: number | null;
  stock: number | null;
  unidad_medida: string | null;
  imagen_url: string | null;
  // Cuándo salió a la venta: null en los borradores (cuándo nació el producto es fecha_creacion, solo en /productos/mios).
  fecha_publicacion: string | null;
  estado: string;
  unidades_permitidas: string[] | null;
}

export interface ProductoCatalogo extends ProductoBase {
  equivalencia_kg: number | null;
  // La siembra de la que nació (null en los creados a mano); una respuesta en caché de antes puede no traerlo.
  registro_produccion_id?: string | null;
  imagen_principal: string | null;
  calificacion_promedio: number | null;
  total_resenas: number;
  unidades_alternativas: UnidadAlternativa[];
}

export interface ProductoMio extends ProductoBase {
  fecha_creacion: string | null;
  imagen_principal: string | null;
  registro_produccion_id: string | null;
  descripcion: string | null;
  // Lo cosechado y lo que puso a la venta al publicar (null en los productos de antes del 2026-12-17: salieron con toda
  // su cosecha). Lo demás lo entrega él mismo o lo vende por su cuenta.
  cantidad_cosechada?: number | null;
  cantidad_publicada?: number | null;
  fuera?: ResumenFuera | null;
}

// ---- «En ChakraShop, lo entrego yo» (decisiones del 2026-12-21): lo que ofrece para llevárselo él al comprador ----
export interface OfertaDirecta {
  stock: number;                // lo que sigue a la venta
  asignada: number;             // lo que puso ahí: lo que sigue más lo ya vendido
  vendido: number;
  sellada: boolean;             // si ya tiene su bloque en la cadena de certificación
}

// Lo que manda al almacén: el primero sale al publicar; los demás, de lo que le queda por vender.
export interface EnvioAlmacen {
  id: string;
  producto_id: string;
  cantidad: number;
  al_publicar: boolean;
  estado: 'en_camino' | 'recibido' | 'anulado';
  fecha_creacion: string | null;
  // Si bajó lo que mandaba antes de que la recogieran: cuánto era al principio y cuándo lo cambió por última vez.
  cantidad_inicial: number | null;
  bajado_en: string | null;
  cantidad_recibida: number | null;
  merma: number | null;
  observaciones: string | null;
  fecha_llegada: string | null;
}

// El que viaja, en Mis productos: con lo que suman las reservas que lo esperan, en la unidad del producto (quien no dijo
// cuánto solo cuenta como persona).
export interface EnvioEnCamino extends EnvioAlmacen {
  reservado: { personas: number; cantidad: number };
}

// En la lista del admin: cada envío que viene, con su producto y cuántas reservas lo esperan.
export interface EnvioParaRecibir extends EnvioAlmacen {
  producto_nombre: string;
  productor_nombre: string;
  unidad_medida: string;
  categoria: string | null;
  precio: number | null;
  registro_produccion_id: string | null;
  reservas: number;
}

// ---- «Por mi cuenta»: lo que vende fuera de ChakraShop, y los retiros del almacén (productos/main.py) ----
export interface ResumenFuera {
  quedo_fuera: number;          // de la cosecha, lo que no mandó al almacén al publicar
  retirado: number;             // lo que sacó del almacén (retiros entregados)
  vendido: number;              // lo que anotó como vendido por su cuenta (sin las anuladas)
  enviado_al_almacen: number;   // lo que mandó después de publicar
  disponible: number;           // «Te queda por vender»
  ventas: number;
  ingreso: number;              // soles, solo de las ventas con precio
  cantidad_con_precio: number;
  precio_promedio: number | null;
  // fecha_recojo: el día (en Perú) en que pasa a recogerlo; null solo en los de antes del 2026-12-21.
  retiro_pendiente: { id: string; cantidad: number; fecha_solicitud: string | null; fecha_recojo: string | null } | null;
  oferta_directa: OfertaDirecta | null;
  envio_en_camino: EnvioEnCamino | null;
}

export interface VentaFuera {
  id: string;
  producto_id: string;
  cantidad: number;
  precio_unitario: number | null;
  fecha_venta: string;
  fecha_registro: string;
  anulada: boolean;
}

// vencido: no lo recogió el día que eligió y volvió a la venta solo (productos/retiros.py).
export type EstadoRetiro = 'pendiente' | 'entregado' | 'cancelado' | 'vencido';

export interface RetiroAlmacen {
  id: string;
  producto_id: string;
  cantidad: number;
  estado: EstadoRetiro;
  fecha_solicitud: string;
  fecha_resolucion: string | null;
  resuelto_por_rol: string | null;   // 'admin', 'productor' o 'sistema' (venció)
  nota: string | null;
  fecha_recojo: string | null;       // 'AAAA-MM-DD', el día en Perú en que pasa a recogerlo
  // Solo en las respuestas que traen el producto (la lista del admin y las acciones).
  producto_nombre?: string;
  productor_nombre?: string;
  unidad_medida?: string | null;
  stock?: number | null;
}

// Lo que responden anotar y anular una venta. `estado` es el del producto: un borrador que vendió entero por su cuenta
// pasa a 'cerrado' (sale de los pendientes sin publicarse), y al anular una de sus ventas vuelve a 'borrador'.
export interface VentaAnotada {
  venta: VentaFuera;
  resumen: ResumenFuera;
  estado: string;
}

export interface FueraDeProducto {
  resumen: ResumenFuera;
  ventas: VentaFuera[];
  retiros: RetiroAlmacen[];
}

export interface ProductoDetalle extends ProductoBase {
  descripcion: string | null;
  // La siembra de la que nació (null en los creados a mano): con ella se pide el origen público a Productores.
  registro_produccion_id: string | null;
  equivalencia_kg: number | null;
  imagenes: ImagenProducto[];
  calificacion_promedio: number | null;
  total_resenas: number;
  unidades_alternativas: UnidadAlternativa[];
}

// Las acciones sobre un producto devuelven la fila de la base. unidades_permitidas viene como texto separado por comas.
export interface ProductoFila {
  id: string;
  productor_id: string;
  productor_nombre: string;
  nombre: string;
  descripcion: string | null;
  unidades_permitidas: string | null;
  imagen_url: string | null;
  categoria: string | null;
  precio: number | null;
  stock: number | null;
  unidad_medida: string | null;
  fecha_creacion: string | null;
  fecha_publicacion: string | null;
  estado: string;
  registro_produccion_id: string | null;
  equivalencia_kg: number | null;
}

export interface Resena {
  id: string;
  producto_id: string;
  usuario_id: string;
  usuario_nombre: string;
  calificacion: number;
  comentario: string | null;
  fecha_creacion: string | null;
}

export interface Reserva {
  id: string;
  producto_id: string;
  comprador_id: string;
  fecha_creacion: string | null;
  cantidad: number | null;
  unidad: string | null;
}

export interface MisReservas {
  productos: string[];
  reservas: { producto_id: string; cantidad: number | null; unidad: string | null }[];
}

export interface PrecioReferencia {
  nombre_producto: string;
  // null = no alcanza la muestra mínima (minimo_productos de minimo_productores, en los últimos `dias` días).
  precio_promedio: number | null;
  productos_usados: number;
  productores_usados: number;
  minimo_productos: number;
  minimo_productores: number;
  dias: number;
  mensaje?: string;
}

export const productos = {
  listar: () => request<ProductoCatalogo[]>('productos', '/productos').then((lista) => lista.map(normalizarImagenesDeProducto)),
  mios: () => request<ProductoMio[]>('productos', '/productos/mios', { auth: true }).then((lista) => lista.map(normalizarImagenesDeProducto)),
  // Con sesión si la hay: el detalle de un borrador solo lo devuelve a su productor (y al admin).
  obtener: (id: string) => request<ProductoDetalle>('productos', `/productos/${id}`, { auth: 'opcional' }).then(normalizarImagenesDeProducto),
  // La página pública de verificación (QR) siempre pide como visitante: el dueño de un borrador no lo ve ahí.
  obtenerComoVisitante: (id: string) => request<ProductoDetalle>('productos', `/productos/${id}`).then(normalizarImagenesDeProducto),
  precioReferencia: (nombre: string) => request<PrecioReferencia>('productos', `/productos/precio-referencia?nombre=${encodeURIComponent(nombre)}`),
  actualizar: (id: string, datos: Esquemas['ProductoActualizar']) => request<ProductoFila>('productos', `/productos/${id}`, { method: 'PATCH', body: datos, auth: true }),
  publicar: (id: string) => request<ProductoFila>('productos', `/productos/${id}/publicar`, { method: 'PATCH', auth: true }),
  // «En ChakraShop, lo entrego yo». El interruptor (público): apagado, el agricultor no puede subir lo que ofrece, pero sí
  // bajarlo o quitarlo (0). Lo que baja vuelve a «Te queda por vender».
  ventaDirecta: () => request<{ activa: boolean }>('productos', '/productos/venta-directa'),
  cambiarOfertaDirecta: (id: string, cantidad: number) => request<{ resumen: ResumenFuera }>('productos', `/productos/${id}/oferta-directa`, { method: 'PUT', body: { cantidad } satisfies Esquemas['OfertaDirectaCambiar'], auth: true }),
  enviosAlmacen: {
    enCamino: () => request<EnvioParaRecibir[]>('productos', '/productos/envios-almacen', { auth: true }),
    // El agricultor manda menos (0: nada). Solo si el envío todavía no tiene recojo: si lo tiene, es recojos.bajar.
    bajar: (envioId: string, cantidad: number) => request<{ envio: EnvioAlmacen; resumen: ResumenFuera }>('productos', `/productos/envios-almacen/${envioId}/bajar`, { method: 'POST', body: { cantidad } satisfies Esquemas['EnvioAlmacenBajar'], auth: true }),
    // El Admin dice cuánto llegó de verdad (entero, no más de lo declarado) y, si quiere, una observación:
    // el servidor deja ambos escritos en la cadena de certificación del producto. Va también lo declarado que tenía a la
    // vista: si el agricultor lo bajó mientras tanto, se rechaza (409), porque la diferencia quedaría escrita como merma.
    confirmarLlegada: (envioId: string, cantidadRecibida: number, cantidadDeclarada: number, observaciones = '') => request<{ envio: EnvioAlmacen; producto: { id: string; estado: string; stock: number } }>('productos', `/productos/envios-almacen/${envioId}/confirmar-llegada`, { method: 'PATCH', body: { cantidad_recibida: cantidadRecibida, cantidad_declarada: cantidadDeclarada, observaciones: observaciones || null } satisfies Esquemas['LlegadaAlmacen'], auth: true }),
  },
  reservas: (id: string) => request<Reserva[]>('productos', `/productos/${id}/reservas`, { auth: true }),
  // Comprador: reservar lo que todavía viene en camino (sin pagar; se le avisa cuando llega), ver qué reservó y
  // quitar su reserva ("ya no me avises").
  // datos (opcional, H7): { cantidad, unidad } — cuánto le interesa; sin datos es solo el aviso.
  reservar: (id: string, datos?: Esquemas['ReservaCrear']) => request<Reserva>('productos', `/productos/${id}/reservar`, { method: 'POST', body: datos || undefined, auth: true }),
  misReservas: () => request<MisReservas>('productos', '/productos/mis-reservas', { auth: true }),
  quitarReserva: (id: string) => request<{ mensaje: string }>('productos', `/productos/${id}/reservar`, { method: 'DELETE', auth: true }),
  listarResenas: (id: string) => request<Resena[]>('productos', `/productos/${id}/resenas`),
  crearResena: (id: string, datos: Esquemas['ResenaCrear']) => request<Resena>('productos', `/productos/${id}/resenas`, { method: 'POST', body: datos, auth: true }),
  subirImagen: (id: string, archivo: File, orden = 0) => {
    exigirImagenLiviana(archivo);
    const formData = new FormData();
    formData.append('archivo', archivo);
    return requestFormData<ImagenProducto & { producto_id: string }>('productos', `/productos/${id}/imagenes/subir?orden=${orden}`, formData).then((img) => {
      if (img.url) img.url = normalizarUrlImagen(img.url);
      return img;
    });
  },
  eliminarImagen: (imagenId: string) => request<{ mensaje: string }>('productos', `/productos/imagenes/${imagenId}`, { method: 'DELETE', auth: true }),
  actualizarOrdenImagen: (imagenId: string, orden: number) => request<ImagenProducto & { producto_id: string }>('productos', `/productos/imagenes/${imagenId}/orden`, { method: 'PATCH', body: { orden } satisfies Esquemas['OrdenImagen'], auth: true }),
  unidades: {
    listar: (id: string) => request<UnidadAlternativaGuardada[]>('productos', `/productos/${id}/unidades`, { auth: 'opcional' }),
    crear: (id: string, datos: Esquemas['UnidadAlternativaCrear']) => request<UnidadAlternativaGuardada>('productos', `/productos/${id}/unidades`, { method: 'POST', body: datos, auth: true }),
    editar: (unidadId: string, datos: Esquemas['UnidadAlternativaActualizar']) => request<UnidadAlternativaGuardada>('productos', `/productos/unidades/${unidadId}`, { method: 'PATCH', body: datos, auth: true }),
    eliminar: (unidadId: string) => request<{ mensaje: string }>('productos', `/productos/unidades/${unidadId}`, { method: 'DELETE', auth: true }),
  },
  registrarBusqueda: (termino: string) => request<{ registrado: boolean }>('productos', '/productos/busquedas/registrar', { method: 'POST', body: { termino } satisfies Esquemas['BusquedaRegistrar'] }),
  busquedasPopulares: () => request<{ termino: string; total: number }[]>('productos', '/productos/busquedas/populares'),
  // El agricultor: lo que le queda por vender de un producto, sus ventas por su cuenta y sus retiros del almacén.
  fuera: {
    detalle: (id: string) => request<FueraDeProducto>('productos', `/productos/${id}/fuera`, { auth: true }),
    registrarVenta: (id: string, datos: Esquemas['VentaFueraCrear']) => request<VentaAnotada>('productos', `/productos/${id}/ventas-fuera`, { method: 'POST', body: datos, auth: true }),
    anularVenta: (ventaId: string) => request<VentaAnotada>('productos', `/productos/ventas-fuera/${ventaId}/anular`, { method: 'POST', auth: true }),
    pedirRetiro: (id: string, cantidad: number, fechaRecojo: string) => request<RetiroAlmacen>('productos', `/productos/${id}/retiros`, { method: 'POST', body: { cantidad, fecha_recojo: fechaRecojo } satisfies Esquemas['RetiroCrear'], auth: true }),
    // El agricultor cancela el suyo sin motivo; el admin, con motivo (lo ve el agricultor).
    cancelarRetiro: (retiroId: string, nota?: string) => request<RetiroAlmacen>('productos', `/productos/retiros/${retiroId}/cancelar`, { method: 'POST', body: nota ? ({ nota } satisfies Esquemas['RetiroResolver']) : undefined, auth: true }),
  },
  // El admin: los retiros del almacén (pendientes, por su día de recojo: el que vence antes, primero) y la entrega.
  retiros: {
    listar: (estado: EstadoRetiro | 'todos' = 'pendiente') => request<RetiroAlmacen[]>('productos', `/productos/retiros?estado=${estado}`, { auth: true }),
    entregar: (retiroId: string, nota?: string) => request<RetiroAlmacen>('productos', `/productos/retiros/${retiroId}/entregar`, { method: 'POST', body: nota ? ({ nota } satisfies Esquemas['RetiroResolver']) : undefined, auth: true }),
  },
};
