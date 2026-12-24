  /* ---------- Lista de sugerencias propia (reemplaza el <datalist> nativo) ----------
     En la app Android (WebView) el menú nativo del <datalist> salía gris,
     semitransparente y "doble" (borroso) cuando sus opciones cambiaban mientras
     estaba abierto, cosa que pasa a cada tecla porque /api/buscar las rellena.
     Aquí cada <input list="dl-..."> pasa a data-lista="dl-..." (sin menú nativo)
     y se muestra una lista dibujada por la app con las mismas opciones. */
  var _sug = { caja: null, input: null, obs: null };

  function sugNormalizar(s) {
    s = String(s || "").toLowerCase();
    try { s = s.normalize("NFD").replace(/[\u0300-\u036f]/g, ""); } catch (eN) { /* noop */ }
    return s.trim();
  }

  function sugConvertir(raiz) {
    if (!raiz || !raiz.querySelectorAll) return;
    var lista = [];
    if (raiz.matches && raiz.matches("input[list]")) lista.push(raiz);
    var internos = raiz.querySelectorAll("input[list]");
    for (var i = 0; i < internos.length; i++) lista.push(internos[i]);
    lista.forEach(function (inp) {
      var id = inp.getAttribute("list");
      if (!id) return;
      inp.setAttribute("data-lista", id);
      inp.removeAttribute("list");
      inp.setAttribute("autocomplete", "off");
    });
  }

  function sugCaja() {
    if (_sug.caja) return _sug.caja;
    var c = document.createElement("div");
    c.id = "sugerencias-lista";
    c.className = "sugerencias-lista";
    c.setAttribute("role", "listbox");
    c.style.display = "none";
    // Tocar una opción no debe quitar el foco del campo (evita parpadeo del teclado).
    c.addEventListener("mousedown", function (e) { e.preventDefault(); });
    c.addEventListener("touchstart", function () { c._tocando = true; }, { passive: true });
    c.addEventListener("click", function (e) {
      var op = e.target && e.target.closest ? e.target.closest(".sug-op") : null;
      c._tocando = false;
      if (!op || !_sug.input) return;
      var inp = _sug.input;
      inp.value = op.getAttribute("data-valor") || "";
      sugCerrar();
      try { inp.dispatchEvent(new Event("input", { bubbles: true })); } catch (eI) { /* noop */ }
      try { inp.dispatchEvent(new Event("change", { bubbles: true })); } catch (eC) { /* noop */ }
      // El "input" de arriba vuelve a abrir la lista: se cierra otra vez.
      setTimeout(sugCerrar, 0);
    });
    document.body.appendChild(c);
    _sug.caja = c;
    return c;
  }

  function sugCerrar() {
    if (_sug.caja) _sug.caja.style.display = "none";
    if (_sug.obs) { try { _sug.obs.disconnect(); } catch (eD) { /* noop */ } _sug.obs = null; }
    _sug.input = null;
  }

  function sugUbicar() {
    var c = _sug.caja, inp = _sug.input;
    if (!c || !inp) return;
    var r = inp.getBoundingClientRect();
    if (!r.width && !r.height) { sugCerrar(); return; }
    var altoVista = window.innerHeight || document.documentElement.clientHeight;
    var abajo = altoVista - r.bottom - 8;
    var arriba = r.top - 8;
    var hacia_arriba = abajo < 180 && arriba > abajo;
    var maxAlto = Math.max(120, Math.min(300, hacia_arriba ? arriba : abajo));
    c.style.left = Math.max(4, r.left) + "px";
    c.style.width = Math.max(200, r.width) + "px";
    c.style.maxHeight = maxAlto + "px";
    if (hacia_arriba) { c.style.top = ""; c.style.bottom = (altoVista - r.top + 2) + "px"; }
    else { c.style.bottom = ""; c.style.top = (r.bottom + 2) + "px"; }
  }

  function sugMostrar(inp) {
    var id = inp.getAttribute("data-lista");
    var dl = id ? document.getElementById(id) : null;
    var c = sugCaja();
    if (_sug.input !== inp) {
      if (_sug.obs) { try { _sug.obs.disconnect(); } catch (eD2) { /* noop */ } _sug.obs = null; }
      _sug.input = inp;
      // Si la lista se rellena después (fetch), se vuelve a dibujar sin parpadeo.
      if (dl && window.MutationObserver) {
        _sug.obs = new MutationObserver(function () { if (_sug.input === inp) sugDibujar(inp, dl); });
        _sug.obs.observe(dl, { childList: true });
      }
    }
    sugDibujar(inp, dl);
    if (c.style.display !== "none") sugUbicar();
  }

  function sugDibujar(inp, dl) {
    var c = sugCaja();
    var opciones = dl ? dl.querySelectorAll("option") : [];
    var texto = sugNormalizar(inp.value);
    var vistos = {};
    var html = [];
    var total = 0;
    for (var i = 0; i < opciones.length; i++) {
      var val = opciones[i].value || "";
      var lbl = opciones[i].getAttribute("label") || opciones[i].textContent || "";
      if (!val || vistos[val]) continue;
      if (texto && sugNormalizar(val).indexOf(texto) < 0 && sugNormalizar(lbl).indexOf(texto) < 0) continue;
      vistos[val] = true;
      total++;
      if (html.length >= 60) continue;
      var resto = "";
      if (lbl && lbl !== val) {
        resto = lbl.indexOf(val) === 0 ? lbl.slice(val.length).replace(/^\s*·\s*/, "") : lbl;
      }
      html.push("<div class='sug-op' role='option' data-valor='" + esc(val) + "'>"
        + "<span class='sug-valor'>" + esc(val) + "</span>"
        + (resto ? "<span class='sug-detalle'>" + esc(resto) + "</span>" : "")
        + "</div>");
    }
    if (!html.length) { c.style.display = "none"; return; }
    if (total > html.length) {
      html.push("<div class='sug-mas'>Hay " + total + ". Escriba más para filtrar.</div>");
    }
    c.innerHTML = html.join("");
    c.scrollTop = 0;
    c.style.display = "block";
    sugUbicar();
  }

  function sugEsCampo(el) {
    return el && el.tagName === "INPUT" && el.getAttribute && el.getAttribute("data-lista");
  }

  sugConvertir(document.body);
  if (window.MutationObserver) {
    new MutationObserver(function (cambios) {
      cambios.forEach(function (m) {
        for (var i = 0; i < m.addedNodes.length; i++) {
          if (m.addedNodes[i].nodeType === 1) sugConvertir(m.addedNodes[i]);
        }
        if (m.type === "attributes" && m.target && m.target.getAttribute && m.target.getAttribute("list")) {
          sugConvertir(m.target);
        }
      });
    }).observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["list"] });
  }
  document.addEventListener("focusin", function (e) {
    if (e.target && e.target.getAttribute && e.target.getAttribute("list")) sugConvertir(e.target);
    // Campo vacío que recibe el foco solo (autofocus al abrir Ficha): no abrir
    // la lista, que tapaba el botón Buscar y lo demás. Al tocarlo sí se abre
    // (lo hace el "click" de abajo) y al escribir también.
    if (sugEsCampo(e.target) && String(e.target.value || "").trim()) sugMostrar(e.target);
  }, true);
  document.addEventListener("input", function (e) {
    if (sugEsCampo(e.target)) sugMostrar(e.target);
  });
  document.addEventListener("click", function (e) {
    if (sugEsCampo(e.target) && _sug.input !== e.target) sugMostrar(e.target);
  });
  document.addEventListener("focusout", function (e) {
    if (e.target !== _sug.input) return;
    var c = _sug.caja;
    // En el celular el toque en la lista puede quitar el foco antes del click.
    setTimeout(function () {
      if (c && c._tocando) { c._tocando = false; return; }
      if (document.activeElement !== e.target) sugCerrar();
    }, 200);
  });
  document.addEventListener("keydown", function (e) {
    if (!_sug.input || e.target !== _sug.input) return;
    if (e.key === "Escape" || e.key === "Enter") sugCerrar();
  });
  window.addEventListener("resize", sugUbicar);
  window.addEventListener("scroll", function (e) {
    if (!_sug.input) return;
    if (_sug.caja && e.target && _sug.caja.contains && _sug.caja.contains(e.target)) return;
    sugUbicar();
  }, true);
