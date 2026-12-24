  /* ---------- Datos guardados para trabajar sin señal ----------
     Jaime, 2026-12-23: "hay potreros que no tienen [señal] y no se puede
     cargar información". Cuando hay señal, la app baja sola (sin tocar
     nada) lo que se necesita en el potrero:
       - la lista del hato (arete, nombre, sexo, edad, potrero),
       - los potreros con sus animales (conteo, Buscar por foto),
       - el resumen de cada animal activo (lo que sale bajo el arete en
         Registrar: estado, preñez, ordeño, último peso, cría al pie...),
       - la foto pequeña de cada animal.
     Todo queda en la caché "pwa-ja-datos-v1" / "pwa-ja-fotos-v1" del
     service worker (sw.js), que no se borra al actualizar la app. Se
     repite cada 6 horas como máximo, o al tocar "Actualizar ahora" en el
     menú del usuario. Las fotos ya guardadas no se vuelven a bajar. */
  var CACHE_DATOS_SS = "pwa-ja-datos-v1";
  var CLAVE_SS = "bitacora_sin_senal";
  var SS_CADA_MS = 6 * 3600 * 1000;
  var _ssCorriendo = false;
  var _ssProgreso = "";

  function _ssLeer() {
    try { return JSON.parse(localStorage.getItem(CLAVE_SS) || "null"); } catch (e) { return null; }
  }

  function _ssCuando(iso) {
    var d = new Date(iso);
    if (isNaN(d.getTime())) return "";
    var hora = d.toLocaleTimeString("es-CO", { hour: "numeric", minute: "2-digit" });
    var hoy = new Date();
    var ayer = new Date(Date.now() - 86400000);
    if (d.toDateString() === hoy.toDateString()) return "hoy " + hora;
    if (d.toDateString() === ayer.toDateString()) return "ayer " + hora;
    return d.toLocaleDateString("es-CO", { day: "numeric", month: "short" }) + " " + hora;
  }

  function pintarEstadoSinSenal() {
    var el = document.getElementById("menu-sinsenal-estado");
    if (!el) return;
    var btn = document.getElementById("menu-btn-sinsenal");
    if (btn) btn.disabled = _ssCorriendo;
    if (_ssCorriendo) { el.textContent = _ssProgreso || "Guardando…"; el.style.color = "var(--color-ambar-txt)"; return; }
    var st = _ssLeer();
    if (!st || !st.fecha) {
      el.textContent = "Todavía no hay datos guardados en este celular.";
      el.style.color = "var(--color-ambar-txt)";
      return;
    }
    var txt = "Guardado " + _ssCuando(st.fecha) + " · " + (st.animales || 0) + " animales";
    if (st.fotos != null) txt += " · " + st.fotos + " fotos";
    if (st.fallos) txt += " (" + st.fallos + " fotos no bajaron)";
    el.textContent = txt;
    el.style.color = "var(--texto-suave)";
  }

  function _ssJson(url) {
    return fetchConLimite(url, { credentials: "same-origin" }, 90000).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json().then(function (d) {
        if (d && d._offline) throw new Error("sin señal");
        return d;
      });
    });
  }

  function _ssRespuesta(datos, ahora) {
    return new Response(JSON.stringify(datos), {
      headers: { "Content-Type": "application/json", "X-SW-Stored-At": ahora }
    });
  }

  function _ssFotos(urls, cb) {
    var hechas = 0, fallos = 0, i = 0, enCurso = 0;
    if (!urls.length) { cb(0, 0); return; }
    function siguiente() {
      if (i >= urls.length) {
        if (enCurso === 0) cb(hechas - fallos, fallos);
        return;
      }
      var u = urls[i++];
      enCurso++;
      // La miniatura ya guardada sale de la caché al instante (sw.js).
      fetchConLimite(u, {}, 30000).then(function (r) { if (!r.ok) fallos++; })
        .catch(function () { fallos++; })
        .then(function () {
          enCurso--;
          hechas++;
          _ssProgreso = "Guardando fotos… " + hechas + " de " + urls.length;
          pintarEstadoSinSenal();
          siguiente();
        });
    }
    // Tres a la vez: rápido sin ahogar la conexión del campo.
    siguiente(); siguiente(); siguiente();
  }

  // manual: viene del botón (avisa al terminar y no mira las 6 horas).
  function guardarParaSinSenal(manual) {
    if (_ssCorriendo) return;
    if (!window.caches || !window.fetch) return;
    if (navigator.onLine === false) {
      if (manual) mostrarToast("Necesita señal para guardar los datos.", "ambar");
      return;
    }
    var st = _ssLeer();
    if (!manual && st && st.fecha && (Date.now() - Date.parse(st.fecha)) < SS_CADA_MS) return;
    _ssCorriendo = true;
    _ssProgreso = "Guardando lista del hato…";
    pintarEstadoSinSenal();
    var ahora = new Date().toISOString();
    var cache, potreros, nAnimales = 0;
    caches.open(CACHE_DATOS_SS).then(function (c) {
      cache = c;
      // Lista del hato y potreros. Con "_ss" el service worker va siempre a
      // la red (no entrega la copia vieja a los 5 s); aquí se guardan bajo
      // la dirección normal, que es la que piden las pantallas.
      return Promise.all([_ssJson("/api/buscar?q=&_ss=1"), _ssJson("/api/potreros/listado?_ss=1")]);
    }).then(function (r) {
      potreros = r[1] || {};
      return Promise.all([
        cache.put(new URL("/api/buscar?q=", location.href).href, _ssRespuesta(r[0], ahora)),
        cache.put(new URL("/api/potreros/listado", location.href).href, _ssRespuesta(potreros, ahora))
      ]);
    }).then(function () {
      _ssProgreso = "Guardando datos de cada animal…";
      pintarEstadoSinSenal();
      return _ssJson("/api/sin-senal/resumenes");
    }).then(function (d) {
      // La foto pequeña de cada animal (la misma de Buscar por foto) en vez
      // de la grande, que no está guardada.
      var mini = {};
      ((potreros && potreros.potreros) || []).forEach(function (p) {
        (p.animales || []).forEach(function (a) { if (a.tag && a.foto) mini[String(a.tag).toUpperCase()] = a.foto; });
      });
      var urlsResumen = {};
      var puestos = ((d && d.animales) || []).map(function (a) {
        var m = mini[String(a.tag || "").toUpperCase()];
        if (m) a.foto = m;
        var url = new URL("/api/animal/" + encodeURIComponent(a.tag) + "/resumen", location.href).href;
        urlsResumen[url] = true;
        return cache.put(url, _ssRespuesta(a, ahora));
      });
      nAnimales = puestos.length;
      return Promise.all(puestos).then(function () { return cache.keys(); }).then(function (keys) {
        // Animales que ya no están activos (vendidos, muertos): fuera.
        return Promise.all(keys.filter(function (k) {
          return /\/api\/animal\/[^/]+\/resumen$/.test(new URL(k.url).pathname) && !urlsResumen[k.url];
        }).map(function (k) { return cache.delete(k); }));
      });
    }).then(function () {
      var urls = [];
      ((potreros && potreros.potreros) || []).forEach(function (p) {
        (p.animales || []).forEach(function (a) {
          fotosLadosAnimal(a).forEach(function (l) { if (l.foto && urls.indexOf(l.foto) === -1) urls.push(l.foto); });
        });
      });
      _ssProgreso = "Guardando fotos…";
      pintarEstadoSinSenal();
      return new Promise(function (resolve) {
        _ssFotos(urls, function (ok, fallos) { resolve({ ok: ok, fallos: fallos }); });
      });
    }).then(function (f) {
      try {
        localStorage.setItem(CLAVE_SS, JSON.stringify({ fecha: ahora, animales: nAnimales, fotos: f.ok, fallos: f.fallos }));
      } catch (e) { /* sin almacenamiento */ }
      _ssCorriendo = false;
      pintarEstadoSinSenal();
      if (manual) mostrarToast("Listo: " + nAnimales + " animales y " + f.ok + " fotos guardados para usar sin señal.", "verde");
    }).catch(function (err) {
      _ssCorriendo = false;
      pintarEstadoSinSenal();
      if (manual) mostrarToast("No se pudo terminar de guardar (" + ((err && err.message) || "sin señal") + "). Se reintenta solo.", "ambar");
    });
  }

  function iniciarSinSenal() {
    var btn = document.getElementById("menu-btn-sinsenal");
    if (btn && !btn.__bound) {
      btn.__bound = true;
      btn.addEventListener("click", function () { guardarParaSinSenal(true); });
    }
    pintarEstadoSinSenal();
    iniciarEnvioAutomatico();
    // Unos segundos después de abrir, para no competir con la pantalla.
    setTimeout(function () { guardarParaSinSenal(false); }, 8000);
    window.addEventListener("online", function () { setTimeout(function () { guardarParaSinSenal(false); }, 5000); });
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) setTimeout(function () { guardarParaSinSenal(false); }, 3000);
    });
  }
