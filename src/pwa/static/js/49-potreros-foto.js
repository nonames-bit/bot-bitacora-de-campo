  /* ---------- Contar con foto (Jaime, 2027-01-01/02) ----------
     "Quiero hacer el sistema de conteo de ganado ... a lo que uno pone el
     celular así se mira ... una foto y que cuente." En la prueba con sus
     fotos (hilo "Contar ganado con la cámara") se vio que el celular solo
     no da un número confiable: se le pasan animales lejanos o tapados y a
     veces cuenta uno dos veces. Por eso: el celular pone un punto en cada
     animal que encuentra, la persona corrige con el dedo (tocar donde falta
     suma, tocar un punto lo quita) y el total se compara con los animales
     ACTIVOS del potrero. Se guarda como un conteo más del potrero (modo
     'foto': cuántos, no cuáles).

     El "contador" es MediaPipe Object Detector (Google, Apache-2.0) con el
     modelo EfficientDet-Lite2 int8 (clase "cow" de COCO). Corre en el
     celular, sin señal y sin servicios pagos. Pesa ~22 MB: se baja una sola
     vez a pedido y el service worker lo guarda aparte (CACHE_VISION). Los
     archivos los pone scripts/descargar_vision.py. Sin contador la pantalla
     sirve igual para contar a mano tocando la foto.

     La foto se parte en cuadros de 640 px (con 25 % de traslape) porque con
     la foto entera el modelo solo veía 10 a 19 de ~45 animales; los repetidos
     entre cuadros se unen. La foto nunca sale del celular. */
  var CF_BASE = "/static/vision/v1/";
  var CF_ARCHIVOS = ["vision_bundle.js", "vision_wasm_internal.js", "vision_wasm_internal.wasm", "efficientdet_lite2_int8.tflite"];
  var CF_CACHE = "pwa-ja-vision-v1";
  var CF_MB = 22;
  var CF_CUADRO = 640;
  var CF_PASO = 480;
  var CF_LADO_MAX = 4000;
  var CF_UMBRAL = 0.25;
  var CF_TOQUE_PX = 22; // radio en pantalla para tocar un punto y quitarlo
  var _cf = null; // pantalla abierta: { p, paso, puntos, ia, historial, ... }
  var _cfDetector = null;
  var _cfCargando = null;

  // --- Contador (descarga y carga) ---------------------------------------
  function _cfHayCache() {
    return !!(window.caches && navigator.serviceWorker && navigator.serviceWorker.controller);
  }
  // true si los 4 archivos están guardados en este celular.
  function _cfGuardado() {
    if (!window.caches) return Promise.resolve(false);
    return caches.open(CF_CACHE).then(function (c) {
      return Promise.all(CF_ARCHIVOS.map(function (f) { return c.match(CF_BASE + f); }));
    }).then(function (r) { return r.every(Boolean); }).catch(function () { return false; });
  }

  // Baja los archivos mostrando el avance. El service worker los guarda en
  // su caché al pasar; sin service worker (computador en desarrollo) se
  // guardan aquí mismo para que el estado "descargado" sea el mismo.
  function _cfDescargar(avance) {
    var total = CF_MB * 1e6, bajado = 0;
    return CF_ARCHIVOS.reduce(function (cadena, f) {
      return cadena.then(function () {
        return fetch(CF_BASE + f, { cache: "no-store" }).then(function (r) {
          if (!r.ok) throw new Error(r.status === 404 ? "no-servidor" : "HTTP " + r.status);
          var copia = _cfHayCache() ? null : r.clone();
          var lector = r.body && r.body.getReader ? r.body.getReader() : null;
          var fin = lector ? (function leer() {
            return lector.read().then(function (x) {
              if (x.done) return;
              bajado += x.value.length;
              avance(Math.min(99, Math.round(bajado * 100 / total)));
              return leer();
            });
          })() : r.arrayBuffer().then(function (b) { bajado += b.byteLength; avance(Math.min(99, Math.round(bajado * 100 / total))); });
          return fin.then(function () {
            if (copia && window.caches) return caches.open(CF_CACHE).then(function (c) { return c.put(CF_BASE + f, copia); });
          });
        });
      });
    }, Promise.resolve()).then(function () {
      try { if (navigator.storage && navigator.storage.persist) navigator.storage.persist(); } catch (e) { /* opcional */ }
      avance(100);
    });
  }

  function _cfScript(src) {
    return new Promise(function (ok, mal) {
      if (window.Vision) return ok();
      var s = document.createElement("script");
      s.src = src;
      s.onload = function () { ok(); };
      s.onerror = function () { mal(new Error("no cargó " + src)); };
      document.head.appendChild(s);
    });
  }

  function _cfCargarDetector() {
    if (_cfDetector) return Promise.resolve(_cfDetector);
    if (_cfCargando) return _cfCargando;
    _cfCargando = _cfScript(CF_BASE + "vision_bundle.js").then(function () {
      var V = window.Vision;
      if (!V || !V.ObjectDetector) throw new Error("sin motor");
      return V.ObjectDetector.createFromOptions({
        wasmLoaderPath: CF_BASE + "vision_wasm_internal.js",
        wasmBinaryPath: CF_BASE + "vision_wasm_internal.wasm"
      }, {
        baseOptions: { modelAssetPath: CF_BASE + "efficientdet_lite2_int8.tflite", delegate: "CPU" },
        runningMode: "IMAGE", scoreThreshold: CF_UMBRAL, maxResults: 60, categoryAllowlist: ["cow"]
      });
    }).then(function (d) { _cfDetector = d; return d; }, function (e) { _cfCargando = null; throw e; });
    return _cfCargando;
  }

  // --- Búsqueda por cuadros ------------------------------------------------
  function _cfCuadros(W, H) {
    function pos(L) {
      if (L <= CF_CUADRO) return [0];
      var xs = [];
      for (var x = 0; x + CF_CUADRO < L; x += CF_PASO) xs.push(x);
      xs.push(L - CF_CUADRO);
      return xs;
    }
    var out = [{ x: 0, y: 0, w: W, h: H }]; // la foto entera: animales grandes de cerca
    pos(H).forEach(function (y) {
      pos(W).forEach(function (x) { out.push({ x: x, y: y, w: Math.min(CF_CUADRO, W), h: Math.min(CF_CUADRO, H) }); });
    });
    return out;
  }

  // Une repetidos: dos cajas muy encimadas, o una casi dentro de otra (el
  // mismo animal partido entre dos cuadros), quedan como una.
  function _cfUnir(cajas) {
    cajas.sort(function (a, b) { return b.s - a.s; });
    var quedan = [];
    cajas.forEach(function (b) {
      var ab = (b.x2 - b.x1) * (b.y2 - b.y1);
      var repetida = quedan.some(function (k) {
        var ix = Math.max(0, Math.min(b.x2, k.x2) - Math.max(b.x1, k.x1));
        var iy = Math.max(0, Math.min(b.y2, k.y2) - Math.max(b.y1, k.y1));
        var inter = ix * iy, ak = (k.x2 - k.x1) * (k.y2 - k.y1);
        return inter / (ab + ak - inter || 1) > 0.45 || inter / (Math.min(ab, ak) || 1) > 0.6;
      });
      if (!repetida) quedan.push(b);
    });
    return quedan;
  }

  // Cuadro de puro cielo azul: no puede tener animales (ninguna vaca es
  // azul) y se salta para ahorrar tiempo. Las nubes blancas no cuentan como
  // cielo, así que un cuadro con nubes (o con una vaca blanca) se revisa.
  function _cfEsCielo(datos) {
    var d = datos.data, n = 0, azules = 0;
    for (var k = 0; k < d.length; k += 4 * 37) {
      n++;
      if (d[k + 2] > d[k] + 20 && d[k + 2] >= d[k + 1]) azules++;
    }
    return n > 0 && azules / n > 0.9;
  }

  function _cfDetectar(det, foto, avance) {
    var W = foto.width, H = foto.height;
    var cuadros = _cfCuadros(W, H);
    var lienzo = document.createElement("canvas");
    var ctx = lienzo.getContext("2d", { willReadFrequently: true });
    var cajas = [];
    var i = 0;
    return new Promise(function (ok, mal) {
      function siguiente() {
        if (i >= cuadros.length) return ok(_cfUnir(cajas));
        var q = cuadros[i];
        try {
          // La foto entera se achica a 1024 px: el modelo igual la reduce.
          var esc1 = i === 0 ? Math.min(1, 1024 / Math.max(W, H)) : 1;
          lienzo.width = Math.round(q.w * esc1);
          lienzo.height = Math.round(q.h * esc1);
          ctx.drawImage(foto, q.x, q.y, q.w, q.h, 0, 0, lienzo.width, lienzo.height);
          var datos = ctx.getImageData(0, 0, lienzo.width, lienzo.height);
          var r = i > 0 && _cfEsCielo(datos) ? { detections: [] } : det.detect(datos);
          (r.detections || []).forEach(function (d) {
            var b = d.boundingBox;
            if (!b) return;
            cajas.push({
              x1: q.x + b.originX / esc1, y1: q.y + b.originY / esc1,
              x2: q.x + (b.originX + b.width) / esc1, y2: q.y + (b.originY + b.height) / esc1,
              s: (d.categories && d.categories[0] && d.categories[0].score) || 0
            });
          });
        } catch (e) { return mal(e); }
        i++;
        avance(i, cuadros.length);
        setTimeout(siguiente, 0); // deja pintar el avance entre cuadro y cuadro
      }
      siguiente();
    });
  }

  // --- Pantalla -------------------------------------------------------------
  function _cfTotal() { return _cf ? _cf.puntos.length : 0; }

  function _cfHtmlResumen() {
    var n = _cfTotal(), esp = _cf.p.total, dif = n - esp;
    var estado = dif === 0 ? "<span class='chip verde'>" + icon("check", 12) + "Están todos</span>"
      : dif < 0 ? "<span class='chip ambar'>Faltan " + (-dif) + "</span>"
        : "<span class='chip ambar'>Sobran " + dif + "</span>";
    return "<div class='cf-total'><b>" + n + "</b><span>contados</span></div>"
      + "<div class='cf-esperados'><span>Esperados en el potrero: <b>" + esp + "</b></span>" + estado + "</div>";
  }

  function _cfPintar() {
    var ov = document.getElementById("cf-pantalla");
    if (!ov || !_cf) return;
    var cuerpo = ov.querySelector(".cf-cuerpo");
    var h = "";
    if (_cf.paso === "inicio") {
      h += "<div class='card cf-esperado-card'><b>" + esc(_cf.p.nombre) + "</b><span>" + _cf.p.total
        + (_cf.p.total === 1 ? " animal activo" : " animales activos") + " en la lista</span></div>";
      if (_cf.contador === "listo") {
        h += "<p class='aviso cf-contador ok'>" + icon("checkCircle", 15) + "El contador está en este celular: busca los animales solo, también sin señal.</p>";
      } else if (_cf.contador === "revisando") {
        h += "";
      } else if (_cf.contador === "bajando") {
        h += "<div class='cf-barra' role='progressbar' aria-valuemin='0' aria-valuemax='100' aria-valuenow='" + _cf.bajado + "'><span style='width:" + _cf.bajado + "%'></span></div>"
          + "<p class='aviso'>Descargando el contador… " + _cf.bajado + " %</p>";
      } else {
        h += "<div class='card cf-descarga'><p>Para que el celular encuentre los animales solo, descargue el contador <b>una sola vez</b> ("
          + CF_MB + " MB, mejor con Wi‑Fi). Después funciona sin señal.</p>"
          + (_cf.contador === "error" ? "<p class='aviso cf-error'>" + esc(_cf.errorDescarga || "No se pudo descargar.") + "</p>" : "")
          + "<button type='button' class='tema-btn' id='cf-descargar'>" + icon("download", 15) + "Descargar el contador</button>"
          + "<small>Sin el contador también puede contar a mano tocando cada animal en la foto.</small></div>";
      }
      h += "<label class='btn-guardar-manga cf-tomar'>" + icon("camera", 18) + "Tomar o elegir foto"
        + "<input type='file' id='cf-foto' accept='image/*' hidden></label>"
        + "<div class='cf-consejos'><b>Para que cuente mejor</b><ul>"
        + "<li>Tome la foto desde un punto alto, con el lote reunido.</li>"
        + "<li>Que salgan todos en la misma foto; no sume dos fotos del mismo lote.</li>"
        + "<li>Los animales muy lejos o tapados por árboles puede que no los vea: agréguelos usted.</li>"
        + "</ul></div>";
    } else if (_cf.paso === "buscando") {
      h += "<p class='cf-buscando'>" + icon("search", 18) + "Buscando animales en la foto…</p>"
        + "<div class='cf-barra' role='progressbar' aria-valuemin='0' aria-valuemax='100' aria-valuenow='" + _cf.avance + "'><span style='width:" + _cf.avance + "%'></span></div>"
        + "<small class='cf-ayuda'>Puede tardar unos segundos. La foto no sale del celular.</small>";
    } else {
      h += "<div class='cf-resumen' role='status' aria-live='polite'>" + _cfHtmlResumen() + "</div>"
        + "<p class='cf-ayuda'>" + (_cf.manual
          ? "Toque cada animal para contarlo. Toque un punto para quitarlo."
          : "Toque donde hay un animal sin punto para sumarlo. Toque un punto que sobra para quitarlo.")
        + " Con dos dedos acerca la foto.</p>"
        + "<div class='cf-lienzo-caja'><canvas id='cf-lienzo' aria-label='Foto del lote con un punto en cada animal contado'></canvas>"
        + "<div class='cf-zoom'><button type='button' data-cf-zoom='1.6' aria-label='Acercar'>+</button>"
        + "<button type='button' data-cf-zoom='0.625' aria-label='Alejar'>−</button>"
        + "<button type='button' data-cf-zoom='0' class='cf-zoom-toda' aria-label='Ver toda la foto'>Toda</button></div></div>"
        + "<div class='cf-leyenda'><span><i class='cf-punto ia'></i>Los encontró el celular" + (_cf.manual ? "" : " (" + _cf.ia + ")") + "</span>"
        + "<span><i class='cf-punto mano'></i>Los sumó usted</span></div>"
        + "<div class='cf-acciones'>"
        + "<button type='button' class='btn-sec' id='cf-deshacer'" + (_cf.historial.length ? "" : " disabled") + ">Deshacer</button>"
        + "<button type='button' class='btn-sec' id='cf-otra'>Otra foto</button>"
        + "<input type='file' id='cf-foto' accept='image/*' hidden>"
        + "</div>"
        + "<button type='button' class='btn-guardar-manga' id='cf-guardar'>" + icon("save", 16) + "Guardar conteo</button>"
        + "<small class='cf-ayuda'>Si parte del lote no salió en la foto, la diferencia no quiere decir que falten.</small>";
    }
    cuerpo.innerHTML = h;
    _cfEnlazar();
    if (_cf.paso === "corregir") _cfMontarLienzo();
  }

  function _cfRepintarResumen() {
    var r = document.querySelector("#cf-pantalla .cf-resumen");
    if (r) r.innerHTML = _cfHtmlResumen();
    var d = document.getElementById("cf-deshacer");
    if (d) d.disabled = !_cf.historial.length;
  }

  function _cfEnlazar() {
    var ov = document.getElementById("cf-pantalla");
    var desc = document.getElementById("cf-descargar");
    if (desc) desc.addEventListener("click", function () {
      if (navigator.onLine === false) {
        mostrarToast("Sin señal: descargue el contador cuando tenga señal o Wi‑Fi.", "ambar");
        return;
      }
      _cf.contador = "bajando";
      _cf.bajado = 0;
      _cfPintar();
      _cfDescargar(function (pct) {
        if (!_cf) return;
        _cf.bajado = pct;
        var barra = document.querySelector("#cf-pantalla .cf-barra span");
        if (barra) barra.style.width = pct + "%";
        var txt = document.querySelector("#cf-pantalla .cf-barra + .aviso");
        if (txt) txt.textContent = "Descargando el contador… " + pct + " %";
      }).then(function () {
        if (!_cf) return;
        _cf.contador = "listo";
        _cfPintar();
        mostrarToast("Contador descargado. Ya funciona sin señal.", "verde");
      }).catch(function (e) {
        if (!_cf) return;
        _cf.contador = "error";
        _cf.errorDescarga = String(e && e.message) === "no-servidor"
          ? "El contador todavía no está en el servidor. Intente más tarde."
          : "Se cortó la descarga. Intente otra vez con mejor señal.";
        _cfPintar();
      });
    });
    var inp = ov.querySelector("#cf-foto");
    if (inp) inp.addEventListener("change", function () {
      var f = inp.files && inp.files[0];
      if (f) _cfAbrirFoto(f);
    });
    var otra = document.getElementById("cf-otra");
    if (otra && inp) otra.addEventListener("click", function () { inp.value = ""; inp.click(); });
    var des = document.getElementById("cf-deshacer");
    if (des) des.addEventListener("click", function () {
      var u = _cf.historial.pop();
      if (!u) return;
      if (u.tipo === "suma") _cf.puntos.splice(_cf.puntos.indexOf(u.punto), 1);
      else _cf.puntos.splice(Math.min(u.i, _cf.puntos.length), 0, u.punto);
      _cfDibujar();
      _cfRepintarResumen();
    });
    qa("[data-cf-zoom]", ov).forEach(function (b) {
      b.addEventListener("click", function () {
        var f = parseFloat(b.getAttribute("data-cf-zoom"));
        if (!f) _cfAjustar();
        else _cfZoom(f, _cf.vw / 2, _cf.vh / 2);
        _cfDibujar();
      });
    });
    var g = document.getElementById("cf-guardar");
    if (g) g.addEventListener("click", _cfGuardar);
  }

  function _cfAbrirFoto(archivo) {
    var opciones = { imageOrientation: "from-image" };
    createImageBitmap(archivo, opciones).then(function (bm) {
      var lado = Math.max(bm.width, bm.height);
      if (lado <= CF_LADO_MAX) return bm;
      var k = CF_LADO_MAX / lado;
      return createImageBitmap(bm, { resizeWidth: Math.round(bm.width * k), resizeHeight: Math.round(bm.height * k), resizeQuality: "high" })
        .then(function (chica) { bm.close(); return chica; });
    }).then(function (bm) {
      if (_cf.foto && _cf.foto.close) _cf.foto.close();
      _cf.foto = bm;
      _cf.puntos = [];
      _cf.historial = [];
      _cf.ia = 0;
      _cf.vista = null;
      _cf.manual = _cf.contador !== "listo" && !_cf.sinServiceWorker;
      if (_cf.manual) { _cf.paso = "corregir"; _cfPintar(); return; }
      _cf.paso = "buscando";
      _cf.avance = 0;
      _cfPintar();
      var t0 = Date.now();
      return _cfCargarDetector().then(function (det) {
        return _cfDetectar(det, bm, function (i, n) {
          if (!_cf) return;
          _cf.avance = Math.round(i * 100 / n);
          var barra = document.querySelector("#cf-pantalla .cf-barra span");
          if (barra) barra.style.width = _cf.avance + "%";
        });
      }).then(function (cajas) {
        if (!_cf || _cf.foto !== bm) return;
        _cf.puntos = cajas.map(function (c) { return { x: (c.x1 + c.x2) / 2, y: (c.y1 + c.y2) / 2, ia: true }; });
        _cf.ia = _cf.puntos.length;
        _cf.segundos = Math.round((Date.now() - t0) / 100) / 10;
        _cf.paso = "corregir";
        _cfPintar();
      }).catch(function (e) {
        if (!_cf) return;
        if (window.console) console.warn("[contar con foto]", e);
        _cf.manual = true;
        _cf.paso = "corregir";
        _cfPintar();
        mostrarToast("El celular no pudo buscar los animales. Cuéntelos tocando la foto.", "ambar");
      });
    }).catch(function () {
      mostrarToast("No se pudo abrir esa foto. Pruebe con otra.", "rojo");
    });
  }

  // --- Lienzo: foto + puntos, con zoom y toques -----------------------------
  function _cfMontarLienzo() {
    var c = document.getElementById("cf-lienzo");
    if (!c || !_cf.foto) return;
    var caja = c.parentNode;
    var dpr = window.devicePixelRatio || 1;
    _cf.vw = caja.clientWidth;
    _cf.vh = caja.clientHeight;
    c.width = Math.round(_cf.vw * dpr);
    c.height = Math.round(_cf.vh * dpr);
    c.style.width = _cf.vw + "px";
    c.style.height = _cf.vh + "px";
    _cf.dpr = dpr;
    if (!_cf.vista) _cfAjustar();
    _cfDibujar();
    _cfGestos(c);
  }

  function _cfAjustar() {
    var s = Math.min(_cf.vw / _cf.foto.width, _cf.vh / _cf.foto.height);
    _cf.vista = { s: s, s0: s, ox: (_cf.vw - _cf.foto.width * s) / 2, oy: (_cf.vh - _cf.foto.height * s) / 2 };
  }

  function _cfLimitar() {
    var v = _cf.vista, W = _cf.foto.width * v.s, H = _cf.foto.height * v.s;
    v.ox = W <= _cf.vw ? (_cf.vw - W) / 2 : Math.min(0, Math.max(_cf.vw - W, v.ox));
    v.oy = H <= _cf.vh ? (_cf.vh - H) / 2 : Math.min(0, Math.max(_cf.vh - H, v.oy));
  }

  // Acerca o aleja dejando quieto el punto (px, py) de la pantalla.
  function _cfZoom(factor, px, py) {
    var v = _cf.vista;
    var s = Math.max(v.s0, Math.min(v.s0 * 12, v.s * factor));
    var ix = (px - v.ox) / v.s, iy = (py - v.oy) / v.s;
    v.s = s;
    v.ox = px - ix * s;
    v.oy = py - iy * s;
    _cfLimitar();
  }

  function _cfDibujar() {
    var c = document.getElementById("cf-lienzo");
    if (!c || !_cf || !_cf.foto) return;
    var ctx = c.getContext("2d"), v = _cf.vista, d = _cf.dpr;
    ctx.setTransform(d, 0, 0, d, 0, 0);
    ctx.fillStyle = "#111";
    ctx.fillRect(0, 0, _cf.vw, _cf.vh);
    ctx.imageSmoothingQuality = "high";
    ctx.drawImage(_cf.foto, v.ox, v.oy, _cf.foto.width * v.s, _cf.foto.height * v.s);
    var zoom = v.s / v.s0;
    var r = Math.max(5, Math.min(14, 5 + (zoom - 1) * 1.5));
    // De cerca el punto se vuelve un aro, para ver el animal que marca.
    var aro = zoom > 2.5;
    _cf.puntos.forEach(function (p) {
      var x = v.ox + p.x * v.s, y = v.oy + p.y * v.s;
      if (x < -r || y < -r || x > _cf.vw + r || y > _cf.vh + r) return;
      var color = p.ia ? "#16c35a" : "#ffcf1a";
      ctx.beginPath();
      ctx.arc(x, y, r, 0, Math.PI * 2);
      if (aro) {
        ctx.lineWidth = 6;
        ctx.strokeStyle = "rgba(0,0,0,0.55)";
        ctx.stroke();
        ctx.lineWidth = 3.5;
        ctx.strokeStyle = color;
        ctx.stroke();
      } else {
        ctx.fillStyle = color;
        ctx.fill();
        ctx.lineWidth = 2;
        ctx.strokeStyle = p.ia ? "#ffffff" : "#5a3d00";
        ctx.stroke();
      }
    });
  }

  function _cfTocar(px, py) {
    var v = _cf.vista, mejor = -1, dmin = CF_TOQUE_PX;
    _cf.puntos.forEach(function (p, i) {
      var dx = v.ox + p.x * v.s - px, dy = v.oy + p.y * v.s - py, dd = Math.sqrt(dx * dx + dy * dy);
      if (dd < dmin) { dmin = dd; mejor = i; }
    });
    if (mejor >= 0) {
      var quitado = _cf.puntos.splice(mejor, 1)[0];
      _cf.historial.push({ tipo: "quita", punto: quitado, i: mejor });
    } else {
      var ix = (px - v.ox) / v.s, iy = (py - v.oy) / v.s;
      if (ix < 0 || iy < 0 || ix > _cf.foto.width || iy > _cf.foto.height) return;
      var nuevo = { x: ix, y: iy, ia: false };
      _cf.puntos.push(nuevo);
      _cf.historial.push({ tipo: "suma", punto: nuevo });
    }
    _cfDibujar();
    _cfRepintarResumen();
  }

  function _cfGestos(c) {
    var dedos = {};
    var g = null; // gesto en curso
    function pos(e) { var r = c.getBoundingClientRect(); return { x: e.clientX - r.left, y: e.clientY - r.top }; }
    function lista() { return Object.keys(dedos).map(function (k) { return dedos[k]; }); }
    c.addEventListener("pointerdown", function (e) {
      try { c.setPointerCapture(e.pointerId); } catch (err) { /* sin captura */ }
      dedos[e.pointerId] = pos(e);
      var l = lista();
      if (l.length === 1) {
        g = { tipo: "toque", x: l[0].x, y: l[0].y, t: Date.now(), ox: _cf.vista.ox, oy: _cf.vista.oy };
      } else if (l.length === 2) {
        var dx = l[1].x - l[0].x, dy = l[1].y - l[0].y;
        g = { tipo: "pinza", d: Math.sqrt(dx * dx + dy * dy) || 1, s: _cf.vista.s,
          mx: (l[0].x + l[1].x) / 2, my: (l[0].y + l[1].y) / 2, ox: _cf.vista.ox, oy: _cf.vista.oy };
      }
      e.preventDefault();
    });
    c.addEventListener("pointermove", function (e) {
      if (!dedos[e.pointerId] || !g) return;
      dedos[e.pointerId] = pos(e);
      var l = lista(), v = _cf.vista;
      if (g.tipo === "pinza" && l.length >= 2) {
        var dx = l[1].x - l[0].x, dy = l[1].y - l[0].y;
        var d = Math.sqrt(dx * dx + dy * dy) || 1;
        var mx = (l[0].x + l[1].x) / 2, my = (l[0].y + l[1].y) / 2;
        var s = Math.max(v.s0, Math.min(v.s0 * 12, g.s * d / g.d));
        var ix = (g.mx - g.ox) / g.s, iy = (g.my - g.oy) / g.s;
        v.s = s;
        v.ox = mx - ix * s;
        v.oy = my - iy * s;
        _cfLimitar();
        _cfDibujar();
      } else if (l.length === 1 && (g.tipo === "toque" || g.tipo === "mover")) {
        var mvx = l[0].x - g.x, mvy = l[0].y - g.y;
        if (g.tipo === "toque" && Math.sqrt(mvx * mvx + mvy * mvy) > 8) g.tipo = "mover";
        if (g.tipo === "mover") {
          v.ox = g.ox + mvx;
          v.oy = g.oy + mvy;
          _cfLimitar();
          _cfDibujar();
        }
      }
    });
    function soltar(e) {
      if (!dedos[e.pointerId]) return;
      delete dedos[e.pointerId];
      var quedan = lista().length;
      if (g && g.tipo === "toque" && quedan === 0 && Date.now() - g.t < 600) _cfTocar(g.x, g.y);
      if (quedan === 0) g = null;
      else if (g && g.tipo === "pinza") g = { tipo: "nada" }; // levantó un dedo: no es toque
    }
    c.addEventListener("pointerup", soltar);
    c.addEventListener("pointercancel", function (e) { delete dedos[e.pointerId]; g = null; });
    c.addEventListener("wheel", function (e) {
      e.preventDefault();
      var p = pos(e);
      _cfZoom(e.deltaY < 0 ? 1.25 : 0.8, p.x, p.y);
      _cfDibujar();
    }, { passive: false });
  }

  // --- Guardar ----------------------------------------------------------------
  function _cfGuardar() {
    var n = _cfTotal(), esp = _cf.p.total;
    if (!n) { mostrarToast("Marque los animales en la foto antes de guardar.", "ambar"); return; }
    var dif = n - esp;
    var pregunta = "Contados " + n + " de " + esp + " esperados"
      + (dif === 0 ? " (están todos)." : dif < 0 ? " (faltan " + (-dif) + ")." : " (sobran " + dif + ").")
      + "\n¿Guardar el conteo?";
    if (!confirm(pregunta)) return;
    var p = _cf.p, hora = _potHoraAhora();
    var sinSenal = navigator.onLine === false;
    enviarEventoLt("conteo_potrero", {
      modo: "foto", potrero_id: p.id, potrero_nombre: p.nombre, hora: hora,
      esperados: esp, contados: n, detectados_ia: _cf.manual ? null : _cf.ia
    });
    _potConteos = _potConteos || [];
    _potConteos.unshift({ fecha: hoyLocalISO(), hora: hora, potrero_id: p.id, potrero: p.nombre, total: esp,
      vistos: n, faltantes: [], modo: "foto", detectados_ia: _cf.manual ? null : _cf.ia,
      por: (window.__usuarioActual && window.__usuarioActual.nombre) || "" });
    _cfCerrar();
    if (actual === "potreros") _potRepintar(true);
    mostrarToast(sinSenal ? "Conteo guardado. Se envía cuando haya señal." : "Conteo guardado.", "verde");
  }

  function _cfCerrar() {
    var ov = document.getElementById("cf-pantalla");
    if (ov) ov.remove();
    if (_cf && _cf.foto && _cf.foto.close) _cf.foto.close();
    _cf = null;
    document.removeEventListener("keydown", _cfTecla);
    window.removeEventListener("resize", _cfAlCambiarTamano);
  }
  function _cfTecla(e) { if (e.key === "Escape") _cfCerrar(); }
  function _cfAlCambiarTamano() {
    if (_cf && _cf.paso === "corregir") { _cf.vista = null; _cfMontarLienzo(); }
  }

  function abrirContarConFoto(p) {
    _cfCerrar();
    _cf = { p: p, paso: "inicio", puntos: [], historial: [], ia: 0, contador: "revisando", bajado: 0,
      sinServiceWorker: false };
    var ov = document.createElement("div");
    ov.id = "cf-pantalla";
    ov.className = "cf-pantalla";
    ov.setAttribute("role", "dialog");
    ov.setAttribute("aria-modal", "true");
    ov.setAttribute("aria-labelledby", "cf-titulo");
    ov.innerHTML = "<div class='modal-header cf-cab'><b id='cf-titulo'>" + icon("camera", 16) + "Contar con foto · " + esc(p.nombre) + "</b>"
      + "<button type='button' class='modal-cerrar' id='cf-cerrar' aria-label='Cerrar'>" + icon("xmark", 16) + "</button></div>"
      + "<div class='cf-cuerpo'></div>";
    document.body.appendChild(ov);
    ov.querySelector("#cf-cerrar").addEventListener("click", _cfCerrar);
    document.addEventListener("keydown", _cfTecla);
    window.addEventListener("resize", _cfAlCambiarTamano);
    _cfPintar();
    _cfGuardado().then(function (ok) {
      if (!_cf) return;
      // Sin service worker (computador de desarrollo) no hay caché: se usa
      // directo del servidor mientras haya señal.
      if (!ok && !(navigator.serviceWorker && navigator.serviceWorker.controller) && navigator.onLine !== false) {
        _cf.sinServiceWorker = true;
        ok = true;
      }
      _cf.contador = ok ? "listo" : "falta";
      if (_cf.paso === "inicio") _cfPintar();
    });
  }
