/* Service Worker — PWA Bitácora JA (Fase 7, Etapa B "lite": lectura offline
   + Etapa D+: escritura de eventos de campo con cola offline en IndexedDB).

Estrategia:
- Precarga del app-shell al instalar (/, /login, /offline.html, css, js, íconos).
- Estáticos (mismo origen): cache-first (rápido y offline).
- /api/* y /media/*: network-first con respaldo a la última copia en caché;
  si no hay copia y no hay red, se responde JSON 503 (la UI muestra aviso).
- Navegaciones: network-first; si no hay red se sirve /offline.html.

Este SW en sí sigue sin interceptar escrituras (no cachea respuestas de
login/logout ni rutas no-GET): la cola offline de eventos de campo (Manga,
GPS, etc.) la maneja app.js directo contra IndexedDB, no este archivo.
*/
// v21: rate limit en /login (el PIN son 4 digitos en texto plano en
// users.json -- sin limite de intentos era fuerza-bruteable en segundos),
// fix perdida de datos en la cola offline (antes se borraba TODA la cola
// con un solo HTTP 200 aunque un evento individual fallara), variables de
// color --gris que faltaban en el tema "sun".
// v22: homogeneización completa de interfaz con iconos vectoriales SVG Lucide
// v23: Módulo interactivo de Gestión de Usuarios y Roles (RBAC) para Admin y Owner.
// v24: SVG manga corral, celo, muerte, pajuelas, logo Ganadería JA y fix safe-area celular.
// v25: Motor de telemetría GPS silenciosa en segundo plano y auditoría de rutas para OWNER.
// v26: Niveles de acceso (Level 1, 2, 3), IDs locales y Telegram, campo nombre ampliado y avatares temáticos.
// v27: Eliminación de parpadeos y skeletons en auto-refresco en segundo plano y carga inicial fluida.
// v28: Formateo enriquecido y tablas monospaciadas en Asistente IA y dictado por voz con copiado rápido.
// v29: Reparación de endpoint de reporte PDF general, ficha técnica animal zootécnica ejecutiva y tarjeta QR completa A4.
// v30: Visor Lightbox interactivo con zoom táctil y descarga para imágenes de ficha animal y gráficos.
// v31: Métricas de RAM/Disco en vivo para VPS, selector multi-canal de logs (Telegram, PWA, Copias) y auto-recarga de usuarios.
// v32: Logo oficial Ganadería JA, desvinculación de SG y monitor de presencia de usuarios en vivo (exclusivo OWNER).
// v33: Captura de foto opcional en eventos de campo (partos/crías, tratamientos y muertes) con compresión client-side.
// v34: Instalación directa como App en pantalla de inicio (Android, iPhone iOS y PC) con manifest enriquecido y guía táctil.
// v37: Sección interactiva de últimos eventos en tablero y solución de colores en pirámide de edades para Sol de Campo.
// v38: Fix de clics rotos por el CSP (script-src 'self') en árbol genealógico, crías, feed de eventos y exportar CSV -- de onclick inline a delegación de eventos.
// v39: Fix navegación de ficha en página standalone /ficha/<tag> (apuntaba al contenedor #vista inexistente en vez de #ficha).
// v40: Botón de ayuda movido al header con ?, navegación directa a ficha desde eventos/crías con scroll suave, icono SVG para crías y retiro de columna Acción.
// v41: Quita los 2 botones "Ver Pedigree 3G" / "Abrir Árbol Genealógico" duplicados en la tarjeta de Identificación -- la pestaña "Genealogía (3G)" ya es el único acceso.
// v42: Icono de cría adaptado fielmente de la vaquita favorita con frente redondeada tierna sin cuernos e icono de parto con Vaca Madre + Cría juntas en estilo idéntico.
// v43: Selector de temas en /ficha/<tag>, botones de Asistente IA (Chat) y Ayuda en header de ficha, e icono SVG Lucide de vaca sin emojis.
// v44: Foto de recibo/planilla quincenal de leche en captura rápida, galería de recibos en vista Leche con zoom táctil.
// v45: Digitalización inteligente de recibos/planillas de leche con IA Multimodal (Gemini Vision) y desglose interactivo.
// v46: Módulo de Finanzas (fase 1) -- libro de ingresos/egresos, resumen de utilidad por año y captura de gastos con foto de factura.
// v47: Eventos de ventas en tablero con vinculación bidireccional Madre ⇄ Cría, iconos dinámicos y navegación a fichas.
// v49: Modal de detalle por movimiento en Finanzas (fecha/categoría/monto/animal/notas y foto de factura ampliable), y la foto de gasto en Captura ahora queda enlazada al registro de finanzas.
// v50: Sincronización de eventos de venta con trazabilidad de crías.
// v51: Barra inferior de 5 botones con bottom sheet categorizado para módulos en móviles (cero scroll horizontal) y sincronización con RBAC.
// v52: Aislamiento estricto de #nav-principal vs #ficha-tabs mini para evitar superposición y bloqueo de navegación en móviles al abrir ficha animal.
// v54: La foto del recibo de leche se guarda al analizarla con IA (no se pierde si no llegas a "Guardar Quincena"); extrae precio/litro y valor pagado del recibo y crea el ingreso en Finanzas (Venta de leche) al guardar la quincena.
// v55: Información explícita de bajas por venta y muerte en ficha animal (banners destacados con fecha exacta, comprador/precio, causa/diagnóstico, vínculos de venta conjunta madre-cría y tabla consolidada de movimientos).
// v56: Estructura del hato (SG: cría/levante/novilla/vaca parida-seca/reproductor con % y UGG estimado) en Inventario, e Indicadores reproductivos del hato (IEP, días abiertos, servicios/concepción, tasa de concepción, edad 1er parto) en Reproducción.
// v57: Integración del Hierro / Marca de fuego de cada animal en ficha técnica (chip de encabezado, tarjeta de identificación, árbol genealógico, reporte PDF y bot).
// v58: Estructura del hato en Inventario ahora usa una barra única apilada por colores (reemplaza las 8 barras de progreso repetidas); Distribución por raza en Genética ahora es un donut real en vez de barras HTML.
// v59: Crear Animal y Editar Animal (identidad, genealogía, potrero, hierro, chip/RFID, color, notas) directamente en la PWA -- primer paso para dejar de depender de Software Ganadero para el alta/edición del hato. Solo ADMIN/OWNER.
// v60: Finanzas Fase 2 -- indicadores de rentabilidad (margen de utilidad, costo por litro de leche, costo por cabeza, costo estimado por kg de carne) y gráfico de flujo de caja mensual; digitalización con IA de facturas/recibos generales de gasto o ingreso (categoría, concepto, monto, proveedor), con la foto guardada de inmediato como evidencia igual que el recibo de leche.
// v61: Pronóstico del clima (Open-Meteo, 7 días) en Pasturas -- ya estaba en el Despacho Matutino del bot, ahora también visible en la PWA con recomendaciones prácticas (fumigar, heno, mover ganado).
// v62: Visor de fotos con arrastre interactivo (manito / pan), zoom suave multi-nivel (+/-, rueda, doble toque/clic) y soporte táctil fluido para inspeccionar detalles de recibos, hierros y ganado.
// v63: Ícono de vaca adulta actualizado a silueta de cuerpo completo con relleno (el de cría/ternero se mantiene sin cambios).
// v64: Ícono combinado de Parto (madre + cría) actualizado para usar la nueva silueta de vaca junto a la cabeza de cría, en vez de las dos cabezas de trazo anteriores.
// v65: Fix Diagnóstico General en Sistema -- las etiquetas <b>/<i> del texto salían literales en vez de renderizarse en negrita/cursiva.
// v66: Recibos y Planillas de Quincena (Leche) ahora es una sección colapsada al final de la vista (antes salía primero); fix del filtro que mezclaba facturas de Finanzas ahí.
// v67: Editar y eliminar movimientos manuales de Finanzas (ingresos/gastos), exclusivo para OWNER, desde "Movimientos recientes".
// v69: Traslado masivo por potrero (mover TODOS los animales activos de un potrero a otro sin escribir cada arete) en Captura; autocompletado de potreros (solo reales) precargado desde el inicio en todos los campos; fix de fondo -- Traslado ahora sí actualiza el potrero actual del animal (antes solo quedaba como nota histórica).
// v70: Mapa Satelital Interactivo con Leaflet, polígonos de potreros, vigor NDVI/SAR y ubicación en vivo de operarios; Indicadores económicos de costo y margen unitario para leche y carne; Soporte de Notificaciones Web Push nativas en celular.
// v71: Botón "Ver simple/técnico" en Pasturas -- Modo Simple (por defecto) muestra SPI y monitoreo satelital como semáforo en palabras (Excelente/Regular/Bajo), sin jerga (NDVI, RVI, SAR, kg/ha); Modo Técnico mantiene el detalle completo de siempre.
// v72: Nuevo evento "Destete" en Captura (separar la cría, pesarla, moverla a levante y opcionalmente secar/mover a la madre -- equivalente a "Secados/Destetos" de SG); Parto ahora permite fijar el potrero de la cría y/o de la madre en el momento del nacimiento.
// v73: Vaquita decorativa pastando en el header (SVG inline COW_HEAD + pasto, solo CSS @keyframes, respeta reduced-motion y queda estática en Sol de Campo).
// v74: Ícono de Destete cambiado a cabeza de cría + flecha (antes reusaba el mismo ícono que "Cría", sin distinguirse a simple vista en el botón de Captura ni en el feed de eventos).
// v75: Unificación de Mapa Satelital y Rutas GPS en un solo módulo para ADMIN y OWNER (bloqueado para TRABAJADOR); dock de chat flotante/expandible con dictado de voz estilo WhatsApp; depuración de terminología zootécnica.
// v77: Unificación definitiva de Mapa Satelital y Rutas GPS (ADMIN y OWNER), dock de chat WhatsApp con notas de voz y depuración integral de terminología.
// v78: "Distribución por potrero" del Tablero sube justo después de "Evolución del rebaño" (antes quedaba al final, después del feed de eventos); se quita el gráfico de torta duplicado con Inventario.
// v81: Vaquita realista comiendo pasto en el header (vaca_comiendo.png con animación de pastar y caminar).
// v82: Tablero visual interactivo de subastas ganaderas con comparativa de plazas, barras de precios relativos a Granada y curvas de tendencia semanal.
// v83: Vaquita animada en GIF convertida de vaca.mp4 con ciclos naturales de pastoreo, masticado y cola en el header.
// v85: Bloque 2 Accesibilidad y CSP — registro de SW y script de login
// extraídos a /static/sw-register.js y /static/login.js (sin <script>
// inline, cumple script-src 'self'); aria-live/roles/tabs y bump v85.
// v86: Animaciones contextuales en el header (vaca_echada en descanso nocturno y vaca_con_cria para fichas de paridas), easter egg interactivo con métricas en vivo y lluvia animada en header.
// v87: Login con huella / Face ID (WebAuthn) en la PWA -- botón "Ingresar con huella" en /login, activación por dispositivo desde el menú de perfil y revocación por OWNER/ADMIN; /api/webauthn* se sirve siempre de red (nunca desde caché).
// v88: Aviso "Hay una versión nueva" + versión visible en el menú; los
// estáticos con ?v= que no están en caché se piden a la red (antes se servía
// el app.js viejo tras cada actualización hasta cerrar y abrir la app).
// v89: trabajar sin señal -- caché aparte para los datos del hato (no se
// borra al actualizar), y con señal débil se usa la copia a los 5 s en vez
// de quedarse cargando.
// BLOQUE 3: versionado automático por hash — CACHE y ?v= usan el token
// __PWA_VERSION__ que Flask sustituye al servir /sw.js (sin bump manual).
// P1.4 (auditoría 2026-09-23): (a) no se cachean /api/grafico* ni URLs con
// parámetro volátil t= (llenaban Cache Storage sin límite); (b) precache con
// una URL canónica por asset (antes GIF/PNG duplicados con y sin ?v=) y match
// con ignoreSearch; (c) precache asset por asset con Promise.allSettled manual
// -- un fallo aislado ya no se traga todo en silencio y el install falla si el
// app-shell queda incompleto. (b-banner de datos rancios: pendiente.)
// P1.5 (auditoría 2026-09-24): el header animado pasó de GIF (763 KB eager) a
// WebP animado (~263 KB) y usa PNG estático con prefers-reduced-motion reduce;
// la miniatura de ficha usa PNG. Precache actualizado (webp + png; sin GIF).
var CACHE = "pwa-ja-__PWA_VERSION__"; // token → hash SHA1(estáticos) al servir
// Miniaturas de "Buscar por foto" (/media/mini/...): caché aparte que NO se
// borra al actualizar la app, para que las fotos de los potreros sigan
// sirviendo sin señal después de cada despliegue. Cada foto tiene nombre
// único, así que una miniatura guardada nunca queda vieja: caché primero.
var CACHE_FOTOS = "pwa-ja-fotos-v1";
// Datos para trabajar sin señal (Jaime, 2026-12-23: "hay potreros que no
// tienen [señal] y no se puede cargar información"): lista del hato,
// potreros con sus animales y el resumen de cada animal activo. La app los
// baja sola cuando hay señal (53-sin-senal.js) y aquí se guardan aparte para
// que NO se borren con cada actualización de la app.
var CACHE_DATOS = "pwa-ja-datos-v1";
// Contar con foto (2027-01-02): el contador de ganado (motor WebAssembly +
// modelo, ~22 MB) se baja una sola vez y vive en su propia caché, que NO se
// borra al actualizar la app. Las URLs llevan la versión (/static/vision/v1/),
// así que una copia guardada nunca queda vieja: caché primero.
var CACHE_VISION = "pwa-ja-vision-v1";
// Con señal débil (una rayita) la red puede tardar minutos en contestar o
// fallar: si hay copia guardada y la red no responde en este tiempo, se
// muestra la copia (la respuesta de red, si llega, igual actualiza la copia).
var ESPERA_RED_MS = 5000;

function esDatosSinSenal(url) {
  var p = url.pathname;
  if (p === "/api/potreros/listado") return true;
  if (p === "/api/buscar" && !url.searchParams.get("q")) return true;
  return /^\/api\/animal\/[^/]+\/resumen$/.test(p);
}

// La copia más reciente entre la caché de la versión y la de datos sin señal.
function copiaGuardada(req) {
  return Promise.all([
    caches.open(CACHE).then(function (c) { return c.match(req); }).catch(function () { return null; }),
    caches.open(CACHE_DATOS).then(function (c) { return c.match(req); }).catch(function () { return null; })
  ]).then(function (r) {
    var a = r[0], b = r[1];
    if (!a || !b) return a || b || null;
    var ta = Date.parse(a.headers.get("X-SW-Stored-At") || "") || 0;
    var tb = Date.parse(b.headers.get("X-SW-Stored-At") || "") || 0;
    return tb > ta ? b : a;
  });
}

// Red primero, pero sin quedarse pegada: si en ESPERA_RED_MS no contesta y
// hay copia guardada, se entrega la copia. Sin copia se espera a la red.
// sinRed() arma la respuesta cuando no hay ni red ni copia.
function redConLimite(req, guardar, sinRed) {
  return new Promise(function (resolve) {
    var listo = false;
    function entregar(r) { if (!listo) { listo = true; resolve(r); } }
    var reloj = setTimeout(function () {
      copiaGuardada(req).then(function (hit) { if (hit) entregar(hit); });
    }, ESPERA_RED_MS);
    fetch(req).then(function (r) {
      clearTimeout(reloj);
      entregar(guardar(r));
    }, function () {
      clearTimeout(reloj);
      copiaGuardada(req).then(function (hit) { entregar(hit || sinRed()); });
    });
  });
}
// (P1.4c) Una sola URL canónica por asset (antes cada GIF/PNG aparecía con y
// sin ?v= → ~1.2 MB duplicados en el precache). El match en runtime usa
// ignoreSearch, así que una entrada plana sirve tanto /x como /x?v=<hash>.
// Caso real: app.js pide los GIFs en forma plana (window.__PWA_V__ no está
// definido) mientras las plantillas piden css/js con ?v=.
var PRECACHE = [
  "/",
  "/login",
  "/offline.html",
  "/manifest.json",
  "/static/style.css",
  "/static/app.js",
  "/static/ja-core.js",
  "/static/sw-register.js",
  "/static/login.js",
  "/static/vaca_comiendo.webp",
  "/static/vaca_comiendo.png",
  "/static/vaca_echada.webp",
  "/static/vaca_echada.png",
  "/static/vaca_con_cria.webp",
  "/static/vaca_con_cria.png",
  "/static/toro_reproductor.webp",
  "/static/toro_reproductor.png",
  "/static/ternero.webp",
  "/static/ternero.png",
  "/static/leaflet/leaflet.css",
  "/static/leaflet/leaflet.js",
  "/static/favicon.svg",
  "/static/favicon.png",
  "/static/logo.jpg",
  "/static/icon-192.png",
  "/static/icon-512.png",
  "/static/badge-96.png",
  "/static/fonts/geist-sans-latin-400-normal.woff2",
  "/static/fonts/geist-sans-latin-500-normal.woff2",
  "/static/fonts/geist-sans-latin-600-normal.woff2",
  "/static/fonts/geist-sans-latin-700-normal.woff2"
];

// App-shell crítico: sin esto la PWA queda inutilizable offline. Si falla su
// precache, el install DEBE fallar (el navegador conserva el SW anterior en
// lugar de activar uno a medias).
var APP_SHELL = ["/", "/static/style.css", "/static/app.js", "/static/ja-core.js"];

self.addEventListener("install", function (e) {
  // (P1.4d) Precarga asset por asset: un fallo aislado (p. ej. un GIF) ya no
  // se traga el precache completo en silencio (antes c.addAll(...).catch(()=>{})).
  e.waitUntil(
    caches.open(CACHE).then(function (c) {
      return Promise.all(PRECACHE.map(function (url) {
        return c.add(url).then(
          function () { return { url: url, ok: true }; },
          function (err) { return { url: url, ok: false, err: err }; }
        );
      }));
    }).then(function (resultados) {
      var fallidos = resultados.filter(function (r) { return !r.ok; });
      if (fallidos.length) {
        console.warn("[sw] precache parcial (" + fallidos.length + " fallo(s)): " +
          fallidos.map(function (f) { return f.url; }).join(", "));
      }
      var shellRoto = fallidos.some(function (f) { return APP_SHELL.indexOf(f.url) !== -1; });
      if (shellRoto) {
        throw new Error("[sw] app-shell incompleto en precache; se cancela el install.");
      }
    }).then(function () { return self.skipWaiting(); })
  );
});

self.addEventListener("activate", function (e) {
  e.waitUntil(
    caches.keys().then(function (keys) {
      return Promise.all(keys.filter(function (k) { return k !== CACHE && k !== CACHE_FOTOS && k !== CACHE_DATOS && k !== CACHE_VISION; }).map(function (k) { return caches.delete(k); }));
    }).then(function () { return self.clients.claim(); })
  );
});

function guardarEnCache(request, response, sellarTiempo) {
  if (response && response.ok && request.method === "GET") {
    var paraCache = response.clone();
    if (sellarTiempo) {
      // (P1.4b) Marca de frescura: al guardar una respuesta /api/* se le añade
      // X-SW-Stored-At. Si luego se sirve desde la caché (sin señal), la UI
      // puede avisar "datos de hace X h" en vez de mostrarlos como si fueran
      // de ahora (riesgo real: decidir sobre inventario rancio).
      try {
        var headers = new Headers(paraCache.headers);
        headers.set("X-SW-Stored-At", new Date().toISOString());
        paraCache = new Response(paraCache.body, {
          status: paraCache.status,
          statusText: paraCache.statusText,
          headers: headers
        });
      } catch (e) { /* si no se puede reconstruir, se cachea sin sello */ }
    }
    var destino = CACHE;
    try { if (esDatosSinSenal(new URL(request.url))) destino = CACHE_DATOS; } catch (e) { /* URL rara */ }
    caches.open(destino).then(function (c) { c.put(request, paraCache).catch(function () {}); });
  }
  return response;
}

self.addEventListener("fetch", function (e) {
  var req = e.request;
  if (req.method !== "GET") return;
  var url = new URL(req.url);
  if (url.origin !== location.origin) return; // solo mismo origen

  // Navegaciones (documento HTML): red primero, offline.html como respaldo.
  if (req.mode === "navigate") {
    // Con señal débil no se queda en blanco: a los 5 s abre la copia.
    e.respondWith(
      redConLimite(req, function (r) { return guardarEnCache(req, r); }, function () { return null; })
        .then(function (r) {
          return r || caches.match(req).then(function (hit) {
            return hit || caches.match("/", { ignoreSearch: true });
          }).then(function (hit) { return hit || caches.match("/offline.html"); });
        })
    );
    return;
  }

  // Contador de ganado (Contar con foto): caché primero, caché propia.
  if (url.pathname.indexOf("/static/vision/") === 0) {
    e.respondWith(
      caches.open(CACHE_VISION).then(function (c) {
        return c.match(req, { ignoreSearch: true }).then(function (hit) {
          if (hit) return hit;
          return fetch(req).then(function (r) {
            if (r && r.ok) c.put(req, r.clone()).catch(function () {});
            return r;
          }).catch(function () { return new Response("", { status: 503 }); });
        });
      })
    );
    return;
  }

  // Miniaturas de la galería por potrero: caché primero, caché propia.
  if (url.pathname.indexOf("/media/mini/") === 0) {
    e.respondWith(
      caches.open(CACHE_FOTOS).then(function (c) {
        return c.match(req).then(function (hit) {
          if (hit) return hit;
          return fetch(req).then(function (r) {
            if (r && r.ok) c.put(req, r.clone()).catch(function () {});
            return r;
          }).catch(function () { return new Response("", { status: 503 }); });
        });
      })
    );
    return;
  }

  // API y media: red primero con copia de respaldo.
  if (url.pathname.indexOf("/api/") === 0 || url.pathname.indexOf("/media/") === 0) {
    // (P1.4a) Los gráficos (/api/grafico/...) llegan con ?t=<timestamp> único
    // por render (ja-core.js): cachearlos llena Cache Storage sin límite y
    // nunca se reutilizan. Igual cualquier URL con parámetro volátil t=.
    // (v87) WebAuthn tampoco se cachea: los challenge/verificación son de un
    // solo uso y una respuesta vieja de /api/webauthn* rompería el login.
    // (v88) /api/version tampoco: una copia vieja diría "al día" sin serlo.
    // Estas URLs se sirven solo de red (sin escribir ni leer caché).
    var volatil = url.pathname.indexOf("/api/grafico") === 0
      || url.pathname.indexOf("/api/webauthn") === 0
      || url.pathname === "/api/version"
      || url.pathname.indexOf("/api/sin-senal/") === 0
      || url.searchParams.has("_ss")
      || url.searchParams.has("t");
    if (volatil) {
      e.respondWith(
        fetch(req).catch(function () {
          if (url.pathname.indexOf("/api/") === 0) {
            return new Response(JSON.stringify({
              errores: { red: "Sin conexión: gráfico no disponible." },
              _offline: true
            }), { status: 503, headers: { "Content-Type": "application/json" } });
          }
          return new Response("", { status: 503 });
        })
      );
      return;
    }
    e.respondWith(
      // Para /api/* se sella la hora de guardado (P1.4b): si luego se sirve de
      // la caché, la UI avisa de la antigüedad de los datos.
      redConLimite(req, function (r) { return guardarEnCache(req, r, true); }, function () {
        if (url.pathname.indexOf("/api/") === 0) {
          return new Response(JSON.stringify({
            errores: { red: "Sin conexión y sin copia local." },
            _offline: true
          }), { status: 503, headers: { "Content-Type": "application/json" } });
        }
        return new Response("", { status: 503 });
      })
    );
    return;
  }

  // Estáticos: cache-first. Si la página pide una versión concreta
  // (?v=<hash>) que no está en caché, se busca en la red ANTES de caer a la
  // copia sin ?v=: si no, tras una actualización del servidor la página
  // nueva seguía corriendo el app.js viejo guardado en caché. Sin red, se
  // sirve la copia que haya (ignoreSearch).
  var pideVersion = url.searchParams.has("v");
  e.respondWith(
    caches.match(req).then(function (hit) {
      if (hit) return hit;
      if (pideVersion) {
        return fetch(req).then(function (r) { return guardarEnCache(req, r); })
          .catch(function () {
            return caches.match(req, { ignoreSearch: true }).then(function (h2) {
              return h2 || new Response("", { status: 503 });
            });
          });
      }
      return caches.match(req, { ignoreSearch: true }).then(function (h2) {
        return h2 || fetch(req).then(function (r) { return guardarEnCache(req, r); });
      });
    })
  );
});

// -----------------------------------------------------------------------------
// Web Push Notifications
// -----------------------------------------------------------------------------
self.addEventListener("push", function (event) {
  var data = {
    titulo: "Bitácora JA",
    cuerpo: "Aviso importante de campo o sanidad",
    icono: "/static/icon-192.png",
    tag: "bitacora-notif",
    url: "/"
  };
  if (event.data) {
    try {
      var parsed = event.data.json();
      data = Object.assign(data, parsed);
    } catch (e) {
      data.cuerpo = event.data.text();
    }
  }
  var options = {
    body: data.cuerpo || data.body || "",
    icon: data.icono || data.icon || "/static/icon-192.png",
    // badge (no icon): Android lo pinta como silueta a partir del canal
    // alfa -- icon-192.png es una imagen opaca (medalla plateada), así que
    // la "silueta" salía como un cuadrado blanco sólido en la barra de
    // estado. badge-96.png es blanco puro sobre fondo transparente, hecho
    // a propósito para esto.
    badge: "/static/badge-96.png",
    tag: data.tag || "bitacora-push",
    renotify: true,
    data: { url: data.url || "/" }
  };
  // Avisos urgentes (parto atrasado, retiro que termina, salud del
  // servidor): quedan fijos hasta tocarlos y vibran más fuerte.
  if (data.urgente) {
    options.requireInteraction = true;
    options.vibrate = [300, 120, 300, 120, 600];
  } else {
    options.vibrate = [150, 80, 150];
  }
  event.waitUntil(
    self.registration.showNotification(data.titulo || data.title || "Bitácora JA", options)
  );
});

self.addEventListener("notificationclick", function (event) {
  event.notification.close();
  var targetUrl = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true }).then(function (clientList) {
      for (var i = 0; i < clientList.length; i++) {
        var client = clientList[i];
        if (client.url && client.url.indexOf(targetUrl) !== -1 && "focus" in client) {
          return client.focus();
        }
      }
      if (clients.openWindow) {
        return clients.openWindow(targetUrl);
      }
    })
  );
});

