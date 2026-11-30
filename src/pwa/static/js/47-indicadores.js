  /* ---------- Indicadores (Más → Indicadores) ----------
     Todos los indicadores del hato con su meta y color (verde = cumple,
     ámbar = cerca, rojo = lejos, gris = sin datos). Los calcula
     /api/indicadores (engine/indicadores.py) con los últimos 12 meses.
     Solo OWNER y ADMIN. Arriba van las listas para actuar: vacas problema
     y lactancias largas. Tocar una tarjeta muestra cómo se calcula. */
  var IND_ICONOS = { reproduccion: "sperm", leche: "milk", carne: "cow", sanidad: "shieldPlus", pasturas: "sprout" };
  var IND_COLOR = { verde: "var(--color-verde-txt)", ambar: "var(--color-ambar-txt)", rojo: "var(--color-rojo-txt)", gris: "var(--texto-suave)" };
  var IND_PALABRA = { verde: "Cumple", ambar: "Cerca", rojo: "Lejos", gris: "Sin datos" };

  function indTarjeta(it) {
    var c = it.color || "gris";
    var base = it.n ? "Con " + it.n + " dato" + (it.n === 1 ? "" : "s") : "Sin datos todavía";
    return "<details class='card ind-card ind-" + esc(c) + "'>"
      + "<summary>"
      + "<span class='ind-nombre'>" + esc(it.nombre) + "</span>"
      + "<span class='ind-valor' style='color:" + IND_COLOR[c] + "'>" + esc(it.texto) + "</span>"
      + "<span class='ind-meta'>" + (it.meta
        ? esc(it.meta) + (it.valor != null ? " · <b style='color:" + IND_COLOR[c] + "'>" + IND_PALABRA[c] + "</b>" : "")
        : (it.valor != null ? "Dato para seguir (sin meta)" : "")) + "</span>"
      + (it.detalle ? "<span class='ind-meta'>" + esc(it.detalle) + "</span>" : "")
      + "</summary>"
      + "<p class='ind-ayuda'>" + esc(it.ayuda || "") + " " + esc(base) + ".</p>"
      + "</details>";
  }

  function indLista(titulo, ico, filas, vacioTxt) {
    var h = "<div class='card ind-lista'><div class='ind-lista-tit'>" + icon(ico, 16) + esc(titulo)
      + " <span class='chip'>" + filas.length + "</span></div>";
    if (!filas.length) return h + "<p class='ind-ayuda'>" + esc(vacioTxt) + "</p></div>";
    h += "<ul>";
    filas.slice(0, 30).forEach(function (f) {
      h += "<li><button type='button' class='ind-ficha' data-tag='" + esc(f.tag) + "'>" + esc(f.tag) + "</button>"
        + (f.nombre ? " <small>" + esc(f.nombre) + "</small>" : "")
        + "<div class='ind-motivo'>" + esc(f.motivo) + "</div></li>";
    });
    if (filas.length > 30) h += "<li><small>y " + (filas.length - 30) + " más…</small></li>";
    return h + "</ul></div>";
  }

  function renderIndicadores(d) {
    var h = "<h3>" + icon("chartBar", 20) + "Indicadores del hato</h3>";
    if (d && d.error) return h + "<p class='aviso'>" + esc(d.error) + "</p>";
    h += erroresHtml(d);
    var r = d.resumen || {};
    h += "<p class='aviso'>Últimos 12 meses (" + esc(fechaCorta(d.desde)) + " a " + esc(fechaCorta(d.hasta)) + "). "
      + "Toque una tarjeta para ver cómo se calcula. Las metas son de referencia para doble propósito.</p>";
    // Gráficas mes a mes: plegadas; se piden solo al tocar el botón (Jaime, 2026-11-30).
    h += "<div class='card ind-graf-wrap'>"
      + "<button type='button' class='tema-btn ind-graf-toggle' aria-expanded='false'>" + icon("chartBar", 16)
      + "<span>Ver gráficas mes a mes</span><small>Leche · Preñez · Peso · Partos</small></button>"
      + "<div class='ind-graf' hidden></div></div>";
    h += "<div class='ind-resumen'>"
      + "<span class='ind-chip ind-verde'>" + (r.verde || 0) + " cumplen</span>"
      + "<span class='ind-chip ind-ambar'>" + (r.ambar || 0) + " cerca</span>"
      + "<span class='ind-chip ind-rojo'>" + (r.rojo || 0) + " lejos</span>"
      + "<span class='ind-chip ind-gris'>" + (r.gris || 0) + " sin datos</span>"
      + "</div>";
    h += indLista("Vacas problema", "alertTriangle", d.vacas_problema || [],
      "Ninguna vaca vacía con más de 150 días de parida ni con 3 servicios o más.");
    h += indLista("Lactancias largas (vacías)", "milk", d.lactancias_largas || [],
      "Ninguna vaca vacía con más de 305 días en leche.");
    (d.grupos || []).forEach(function (g) {
      h += "<h4>" + icon(IND_ICONOS[g.k] || "chartBar", 18) + esc(g.titulo) + "</h4>";
      h += "<div class='ind-grid'>" + (g.items || []).map(indTarjeta).join("") + "</div>";
    });
    return h;
  }

  /* ---------- Gráficas mes a mes (GET /api/indicadores/mensual) ---------- */
  var _indMensual = null, _indSerie = "leche", _indSel = null;
  var IND_GRAF_ICONO = { leche: "milk", prenez: "heart", peso: "scale", partos: "calendar" };

  function indNum(v, dec) {
    var t = Number(v).toFixed(dec || 0).split(".");
    t[0] = t[0].replace(/\B(?=(\d{3})+(?!\d))/g, ".");
    return t.join(",");
  }
  function indColorBarra(s, v) {
    if (s.meta == null) return "var(--verde-marca)";
    var mayor = s.tipo !== "menor";
    if (mayor ? v >= s.meta : v <= s.meta) return "var(--color-verde-txt)";
    if (mayor ? v >= s.ambar : v <= s.ambar) return "var(--color-ambar-txt)";
    return "var(--color-rojo-txt)";
  }
  // Tope del eje en un número redondo (4 rayas: 0, 2, 4, 6, 8 · 0, 25, 50...).
  function indTopeBonito(v, entero) {
    var paso = v / 4, pot = Math.pow(10, Math.floor(Math.log(paso) / Math.LN10));
    var n = paso / pot;
    paso = [1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10].filter(function (x) { return x >= n - 1e-9; })[0] * pot;
    if (entero) paso = Math.max(1, Math.ceil(paso));
    return paso * 4;
  }
  function indSvgBarras(d, s, sel) {
    var W = 358, H = 196, L = 32, R = 6, T = 16, B = 30;
    var iw = W - L - R, ih = H - T - B, bw = iw / d.meses.length;
    var vals = s.valores.map(function (x) { return x.v; });
    var mx = Math.max.apply(null, vals.filter(function (v) { return v != null; }).concat([s.meta || 0, 1]));
    mx = s.unidad === "%" ? 100 : indTopeBonito(mx * 1.12, s.k === "partos");
    var g = "<svg class='ind-graf-svg' viewBox='0 0 " + W + " " + H + "' role='img' aria-label='" + esc(s.titulo) + "'>"
      + "<defs><pattern id='ind-rayas' width='6' height='6' patternUnits='userSpaceOnUse' patternTransform='rotate(45)'>"
      + "<rect width='6' height='6' class='ind-g-raya-fondo'/><line x1='0' y1='0' x2='0' y2='6' class='ind-g-raya'/></pattern></defs>";
    for (var k = 0; k <= 4; k++) {
      var yk = T + ih - ih * k / 4;
      g += "<line x1='" + L + "' x2='" + (W - R) + "' y1='" + yk.toFixed(1) + "' y2='" + yk.toFixed(1) + "' class='ind-g-rejilla'/>"
        + "<text x='" + (L - 5) + "' y='" + (yk + 3.5).toFixed(1) + "' class='ind-g-eje' text-anchor='end'>" + indNum(mx * k / 4, (mx / 4) % 1 ? 1 : 0) + "</text>";
    }
    d.meses.forEach(function (m, i) {
      var x = L + i * bw + bw * 0.17, w = bw * 0.66, it = s.valores[i] || {};
      var activo = sel === i;
      g += "<g class='ind-g-barra' data-ind-mes='" + i + "' tabindex='0' role='button' aria-label='" + esc(m.largo) + "'>"
        + "<rect x='" + (L + i * bw).toFixed(1) + "' y='" + T + "' width='" + bw.toFixed(1) + "' height='" + (ih + B) + "' class='ind-g-toque'/>";
      if (it.pendiente) {
        g += "<rect x='" + x.toFixed(1) + "' y='" + (T + ih * 0.08).toFixed(1) + "' width='" + w.toFixed(1) + "' height='" + (ih * 0.92).toFixed(1) + "' rx='3' class='ind-g-pend" + (activo ? " act" : "") + "'/>";
      } else if (it.v == null) {
        g += "<rect x='" + x.toFixed(1) + "' y='" + (T + ih - 5) + "' width='" + w.toFixed(1) + "' height='5' rx='2' class='ind-g-vacia'/>";
      } else {
        var h = Math.max(it.v > 0 ? 2 : 0, ih * it.v / mx);
        g += "<rect x='" + x.toFixed(1) + "' y='" + (T + ih - h).toFixed(1) + "' width='" + w.toFixed(1) + "' height='" + h.toFixed(1) + "' rx='3' style='fill:" + indColorBarra(s, it.v) + "; opacity:" + (sel == null || activo ? 1 : 0.8) + "'/>";
        if (activo) {
          g += "<rect x='" + (x - 2).toFixed(1) + "' y='" + (T + ih - h - 2).toFixed(1) + "' width='" + (w + 4).toFixed(1) + "' height='" + (h + 2).toFixed(1) + "' rx='4' class='ind-g-sel'/>"
            + "<text x='" + (x + w / 2).toFixed(1) + "' y='" + (T + ih - h - 6).toFixed(1) + "' class='ind-g-valor' text-anchor='middle'>" + indNum(it.v, s.dec) + "</text>";
        }
      }
      g += "<text x='" + (x + w / 2).toFixed(1) + "' y='" + (H - 14) + "' class='ind-g-mes" + (activo ? " act" : "") + "' text-anchor='middle'>" + esc(m.corto) + "</text>";
      if (i === 0 || m.corto === "Ene") g += "<text x='" + (x + w / 2).toFixed(1) + "' y='" + (H - 2) + "' class='ind-g-anio' text-anchor='middle'>" + m.anio + "</text>";
      g += "</g>";
    });
    if (s.meta != null) {
      var ym = T + ih - ih * s.meta / mx;
      g += "<line x1='" + L + "' x2='" + (W - R) + "' y1='" + ym.toFixed(1) + "' y2='" + ym.toFixed(1) + "' class='ind-g-meta'/>"
        + "<text x='" + (L + 3) + "' y='" + (ym - 4).toFixed(1) + "' class='ind-g-meta-txt' text-anchor='start'>Meta " + indNum(s.meta, s.meta % 1 ? 1 : 0) + "</text>";
    }
    return g + "</svg>";
  }
  function indGraficaHtml(d) {
    var s = d.series.filter(function (x) { return x.k === _indSerie; })[0] || d.series[0];
    if (_indSel == null) {
      for (var i = s.valores.length - 1; i >= 0; i--) { if (s.valores[i].v != null && !s.valores[i].pendiente) { _indSel = i; break; } }
    }
    var h = "<div class='ind-graf-pills' role='group' aria-label='Gráfica'>" + d.series.map(function (x) {
      var act = x.k === s.k;
      return "<button type='button' class='ind-graf-pill" + (act ? " act" : "") + "' data-ind-serie='" + esc(x.k) + "' aria-pressed='" + act + "'>"
        + icon(IND_GRAF_ICONO[x.k] || "chartBar", 14) + esc(x.boton) + "</button>";
    }).join("") + "</div>"
      + "<b class='ind-graf-tit'>" + esc(s.titulo) + "</b><small class='ind-graf-sub'>" + esc(s.sub) + "</small>"
      + indSvgBarras(d, s, _indSel);
    h += "<div class='ind-graf-ley'>"
      + (s.meta != null
        ? "<span><i style='background:var(--color-verde-txt)'></i>Cumple</span><span><i style='background:var(--color-ambar-txt)'></i>Cerca</span><span><i style='background:var(--color-rojo-txt)'></i>Lejos</span>"
        : "")
      + "<span><i class='ind-ley-vacia'></i>Sin datos</span>"
      + (s.k === "prenez" ? "<span><i class='ind-ley-pend'></i>Falta palpar</span>" : "")
      + "</div>";
    if (_indSel != null && d.meses[_indSel]) {
      h += "<div class='ind-graf-detalle'><b>" + esc(d.meses[_indSel].largo) + ":</b> " + esc((s.valores[_indSel] || {}).detalle || "Sin datos.") + "</div>";
    }
    h += "<p class='ind-ayuda'>Toque una barra para ver ese mes. " + esc(s.nota || "") + "</p>";
    return h;
  }
  function indGrafPintar(cont) {
    if (cont && _indMensual) cont.innerHTML = indGraficaHtml(_indMensual);
  }
  function bindGraficasIndicadores() {
    var wrap = q(".ind-graf-wrap");
    if (!wrap) return;
    var btn = wrap.querySelector(".ind-graf-toggle");
    var cont = wrap.querySelector(".ind-graf");
    _indMensual = null; // cada vez que se abre Indicadores se piden de nuevo
    btn.addEventListener("click", function () {
      var abrir = cont.hasAttribute("hidden");
      btn.setAttribute("aria-expanded", abrir ? "true" : "false");
      btn.querySelector("span").textContent = abrir ? "Ocultar gráficas" : "Ver gráficas mes a mes";
      if (!abrir) { cont.setAttribute("hidden", ""); return; }
      cont.removeAttribute("hidden");
      if (_indMensual) { indGrafPintar(cont); return; }
      cont.innerHTML = "<p class='ind-ayuda'>Cargando gráficas…</p>";
      fetch("/api/indicadores/mensual").then(function (r) { return r.json(); }).then(function (d) {
        if (!d || d.error || !d.series) throw new Error((d && d.error) || "sin datos");
        _indMensual = d;
        _indSel = null;
        indGrafPintar(cont);
      }).catch(function (e) {
        cont.innerHTML = "<p class='aviso'>" + (navigator.onLine === false
          ? "Sin señal: las gráficas necesitan conexión."
          : "No se pudieron cargar las gráficas. " + esc(String((e && e.message) || ""))) + "</p>";
      });
    });
    cont.addEventListener("click", function (e) {
      var pill = e.target.closest && e.target.closest("[data-ind-serie]");
      if (pill) { _indSerie = pill.getAttribute("data-ind-serie"); _indSel = null; indGrafPintar(cont); return; }
      var barra = e.target.closest && e.target.closest("[data-ind-mes]");
      if (barra) { _indSel = Number(barra.getAttribute("data-ind-mes")); indGrafPintar(cont); }
    });
    cont.addEventListener("keydown", function (e) {
      if (e.key !== "Enter" && e.key !== " ") return;
      var barra = e.target.closest && e.target.closest("[data-ind-mes]");
      if (barra) { e.preventDefault(); _indSel = Number(barra.getAttribute("data-ind-mes")); indGrafPintar(cont); }
    });
  }

  function bindIndicadores() {
    bindGraficasIndicadores();
    qa(".ind-ficha").forEach(function (b) {
      b.addEventListener("click", function () {
        var tag = b.getAttribute("data-tag");
        if (tag) abrirFichaDesdeTag(tag);
      });
    });
  }
