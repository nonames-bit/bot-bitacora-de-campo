  // -----------------------------------------------------------------------
  // Buscar el animal por su foto, potrero por potrero.
  // Jaime, 2026-11-28: "a veces las chapetas están sucias y me es difícil
  // identificar el número, pero yo sé los animales que están en determinado
  // potrero y los puedo buscar por la foto".
  //
  // Junto al campo del arete (Registrar, Sanidad, Ficha) aparece el botón
  // "Buscar por foto": se elige el potrero, salen las fotos de sus animales
  // (los que no tienen foto van al final con un dibujo), se toca el animal,
  // se ve en grande para confirmar y "Usar este animal" llena el arete.
  // Sin señal: la lista de potreros es la última descargada y las fotos son
  // miniaturas que el celular guarda (botón "Guardar fotos para usar sin
  // señal"). A los animales sin foto se les puede tomar una desde aquí.
  // -----------------------------------------------------------------------
  var _bpfDatos = null;      // respuesta de /api/potreros/listado
  var _bpfGuardado = "";     // hora de la copia guardada (sin señal)
  var _bpfCfg = null;        // { alElegir: fn(tag) } de la búsqueda abierta
  var _bpfPot = null;        // id del potrero abierto
  var _bpfAnimal = null;     // arete abierto en grande
  var _bpfFiltro = "";
  var _bpfSexo = "";         // "" | "H" | "M"

  function _bpfLeerUltimo() {
    try { return localStorage.getItem("bpf_ultimo_potrero"); } catch (e) { return null; }
  }
  function _bpfGuardarUltimo(id) {
    try { localStorage.setItem("bpf_ultimo_potrero", String(id)); } catch (e) { /* sin almacenamiento */ }
  }

  function _bpfIlustracion(a) {
    var cat = String((a && (a.categoria_desc || a.categoria)) || "").toLowerCase();
    if (cat.indexOf("cría") !== -1 || cat.indexOf("cria") !== -1 || cat.indexOf("<1") !== -1 || cat === "ch" || cat === "cm") return "/static/ternero.png";
    if (cat.indexOf("toro") !== -1 || cat === "tr" || cat === "rp") return "/static/toro_reproductor.png";
    return "/static/vaca_comiendo.png";
  }

  function _bpfSexo1(sx) {
    var s = String(sx || "").toUpperCase();
    return s.indexOf("H") === 0 || s.indexOf("F") === 0 ? "H" : (s.indexOf("M") === 0 ? "M" : "");
  }

  function _bpfPotrero(id) {
    var pots = (_bpfDatos && _bpfDatos.potreros) || [];
    return pots.filter(function (p) { return String(p.id) === String(id); })[0] || null;
  }

  function _bpfConFoto(p) {
    return p.animales.filter(function (a) { return a.foto; }).length;
  }

  function _bpfNombre(a) {
    var n = String(a.nombre || "").trim();
    return n === "—" || n === "-" ? "" : n;
  }

  function _bpfCategoria(a) {
    var m = String(a.categoria_desc || "").match(/\(([^)]+)\)\s*$/);
    return m ? m[1] : (a.categoria_desc || a.categoria || "");
  }

  // --- Pantallas del modal ---------------------------------------------
  function _bpfHtmlPotreros() {
    var pots = (_bpfDatos && _bpfDatos.potreros) || [];
    var h = "<p class='aviso bpf-ayuda'>¿En qué potrero está el animal? Toque el potrero y busque el animal por su foto.</p>";
    if (_bpfGuardado) h += "<p class='aviso bpf-guardado'>Sin señal: lista guardada " + esc(_bpfGuardado) + ".</p>";
    if (!pots.length) return h + "<p class='aviso'>No hay animales activos en ningún potrero.</p>";
    h += "<div class='bpf-potreros'>";
    pots.forEach(function (p) {
      var cf = _bpfConFoto(p);
      h += "<button type='button' class='card bpf-pot' data-bpf-pot='" + esc(p.id) + "'>"
        + "<span class='bpf-pot-ico'>" + icon("grass", 20) + "</span>"
        + "<span class='bpf-pot-info'><b>" + esc(p.nombre) + "</b>"
        + "<small>" + p.total + (p.total === 1 ? " animal" : " animales") + " · "
        + (cf === p.total ? "todos con foto" : cf + " con foto") + "</small></span>"
        + "</button>";
    });
    h += "</div>";
    var totalFotos = pots.reduce(function (s, p) { return s + _bpfConFoto(p); }, 0);
    if (totalFotos) {
      h += "<div class='bpf-offline'>"
        + "<button type='button' class='tema-btn' id='bpf-descargar'>" + icon("download", 15) + "Guardar fotos para usar sin señal</button>"
        + "<small id='bpf-descargar-estado'>Descarga " + totalFotos + " fotos pequeñas a este celular (hágalo con señal, antes de ir al potrero).</small>"
        + "</div>";
    }
    return h;
  }

  function _bpfFiltrar(p) {
    var f = _bpfFiltro.trim().toUpperCase();
    return p.animales.filter(function (a) {
      if (_bpfSexo && _bpfSexo1(a.sexo) !== _bpfSexo) return false;
      if (!f) return true;
      return (String(a.tag || "") + " " + _bpfNombre(a) + " " + _bpfCategoria(a)).toUpperCase().indexOf(f) !== -1;
    });
  }

  function _bpfTarjeta(a) {
    var img = a.foto
      ? "<img class='bpf-img' src='" + esc(a.foto) + "' alt='' loading='lazy' data-bpf-ilus='" + esc(_bpfIlustracion(a)) + "'>"
      : "<img class='bpf-img bpf-ilus' src='" + esc(_bpfIlustracion(a)) + "' alt=''>";
    return "<button type='button' class='bpf-tarjeta" + (a.foto ? "" : " sin-foto") + "' data-bpf-tag='" + esc(a.tag) + "'>"
      + "<span class='bpf-marco'>" + img + "</span>"
      + "<b>" + esc(a.tag) + "</b>"
      + "<small>" + esc(_bpfNombre(a) || _bpfCategoria(a) || "") + "</small>"
      + "</button>";
  }

  function _bpfHtmlGaleria(p) {
    return "<div class='bpf-barra'><button type='button' class='tema-btn bpf-volver' data-bpf-ir='potreros'>← Potreros</button>"
      + "<b class='bpf-titulo'>" + esc(p.nombre) + "</b></div>"
      + "<input type='search' id='bpf-filtro' class='bpf-filtro' placeholder='Filtrar por número, nombre o categoría' autocomplete='off' value='" + esc(_bpfFiltro) + "'>"
      + "<div id='bpf-resultados'>" + _bpfHtmlResultados(p) + "</div>";
  }

  function _bpfHtmlResultados(p) {
    var h = "<div class='bpf-chips' role='group' aria-label='Sexo'>"
      + [["", "Todos"], ["H", "Hembras"], ["M", "Machos"]].map(function (o) {
        var act = _bpfSexo === o[0];
        return "<button type='button' class='tema-btn bpf-chip" + (act ? " act" : "") + "' data-bpf-sexo='" + o[0] + "' aria-pressed='" + act + "'>" + o[1] + "</button>";
      }).join("")
      + "</div>";
    var lista = _bpfFiltrar(p);
    var con = lista.filter(function (a) { return a.foto; });
    var sin = lista.filter(function (a) { return !a.foto; });
    if (!lista.length) return h + "<p class='aviso'>Ningún animal de este potrero coincide.</p>";
    if (con.length) h += "<div class='bpf-grid'>" + con.map(_bpfTarjeta).join("") + "</div>";
    if (sin.length) {
      h += "<h4 class='bpf-sin-titulo'>Sin foto (" + sin.length + ")</h4>"
        + "<p class='aviso bpf-ayuda'>Toque uno para usarlo o para tomarle la foto cuando lo tenga identificado.</p>"
        + "<div class='bpf-grid'>" + sin.map(_bpfTarjeta).join("") + "</div>";
    }
    return h;
  }

  // Fotos para pasar de un lado a otro: la principal primero y después los
  // lados que tengan foto (izquierdo, derecho, cara, atrás). También la usa
  // "Contar por potrero" (49-potreros-campo.js).
  function fotosLadosAnimal(a) {
    var out = [];
    if (a.foto) out.push({ foto: a.foto, etiqueta: "Principal" });
    (a.vistas || []).forEach(function (v) {
      if (!v.foto || v.foto === a.foto) return;
      var l = galLado(v.vista);
      out.push({ foto: v.foto, etiqueta: l ? l.corto : v.vista });
    });
    return out;
  }

  function _bpfHtmlAnimal(p, a) {
    var grande = a.foto ? a.foto.replace("/media/mini/", "/media/") : "";
    var sx = _bpfSexo1(a.sexo);
    var datos = [sx === "H" ? "Hembra" : (sx === "M" ? "Macho" : ""), _bpfCategoria(a), a.edad || ""]
      .filter(Boolean).map(esc).join(" · ");
    var h = "<div class='bpf-barra'><button type='button' class='tema-btn bpf-volver' data-bpf-ir='galeria'>← " + esc(p.nombre) + "</button></div>"
      + "<div class='bpf-grande" + (a.foto ? "" : " sin-foto") + "'>"
      + (a.foto
        ? "<img src='" + esc(grande) + "' alt='Foto de " + esc(a.tag) + "' data-bpf-respaldo='" + esc(a.foto) + "'>"
        : "<img class='bpf-ilus' src='" + esc(_bpfIlustracion(a)) + "' alt=''><span>Este animal todavía no tiene foto.</span>")
      + "</div>"
      + _bpfHtmlLados(a)
      + "<div class='bpf-datos'><b>" + esc(a.tag) + (_bpfNombre(a) ? " · " + esc(_bpfNombre(a)) : "") + "</b>"
      + (datos ? "<small>" + datos + "</small>" : "") + "</div>"
      + "<button type='button' class='bpf-usar' data-bpf-usar='" + esc(a.tag) + "'>" + icon("check", 16) + "Usar este animal</button>";
    if (!a.foto) {
      h += "<button type='button' class='tema-btn bpf-tomar' data-bpf-foto='" + esc(a.tag) + "'>" + icon("camera", 15) + "Tomarle la foto ahora</button>"
        + "<small class='bpf-nota'>Solo si ya está seguro de que es " + esc(a.tag) + " (necesita señal).</small>";
    }
    return h;
  }

  // "Ver otros lados": plegado; solo sale si el animal tiene fotos de otros lados.
  function _bpfHtmlLados(a) {
    var lados = fotosLadosAnimal(a);
    if (lados.length < 2) return "";
    return "<button type='button' class='tema-btn bpf-otros' data-bpf-otros aria-expanded='false'>" + icon("camera", 14)
      + "Ver otros lados (" + (lados.length - 1) + ")</button>"
      + "<div class='bpf-lados' hidden>" + lados.map(function (l, i) {
        return "<button type='button' class='bpf-lado" + (i === 0 ? " act" : "") + "' data-bpf-lado='" + esc(l.foto) + "'>"
          + "<span class='bpf-marco'><img class='bpf-img' src='" + esc(l.foto) + "' alt='' loading='lazy'></span>"
          + "<small>" + esc(l.etiqueta) + "</small></button>";
      }).join("") + "</div>";
  }

  function _bpfPintar() {
    var cuerpo = document.getElementById("bpf-cuerpo");
    if (!cuerpo) return;
    if (!_bpfDatos) {
      cuerpo.innerHTML = "<p class='aviso'>Cargando potreros…</p>";
      return;
    }
    var p = _bpfPot === null ? null : _bpfPotrero(_bpfPot);
    var a = p && _bpfAnimal ? p.animales.filter(function (x) { return String(x.tag) === String(_bpfAnimal); })[0] : null;
    if (a) cuerpo.innerHTML = _bpfHtmlAnimal(p, a);
    else if (p) cuerpo.innerHTML = _bpfHtmlGaleria(p);
    else { _bpfPot = null; cuerpo.innerHTML = _bpfHtmlPotreros(); }
    cuerpo.scrollTop = 0;
  }

  // Solo repinta la cuadrícula (al escribir en el filtro no se pierde el foco).
  function _bpfRepintarGaleria() {
    var p = _bpfPotrero(_bpfPot);
    var res = document.getElementById("bpf-resultados");
    if (p && res) res.innerHTML = _bpfHtmlResultados(p);
  }

  function _bpfCargar() {
    fetch("/api/potreros/listado").then(function (r) {
      var guardado = r.headers.get("X-SW-Stored-At");
      return r.json().then(function (d) { return { ok: r.ok, d: d, guardado: guardado }; });
    }).then(function (res) {
      if (!res.ok || !res.d || res.d._offline || !res.d.potreros) throw new Error("sin datos");
      _bpfDatos = res.d;
      _bpfGuardado = res.guardado && navigator.onLine === false ? _hace(res.guardado) : "";
      if (_bpfPot === null) {
        var ult = _bpfLeerUltimo();
        if (ult !== null && _bpfPotrero(ult)) _bpfPot = ult;
      }
      _bpfPintar();
    }).catch(function () {
      var cuerpo = document.getElementById("bpf-cuerpo");
      if (cuerpo) cuerpo.innerHTML = "<p class='aviso'>Sin señal y sin lista guardada de potreros. Abra esta búsqueda una vez con señal para que quede guardada en el celular.</p>";
    });
  }

  // Descarga todas las miniaturas: el service worker las guarda aparte y
  // sobreviven a las actualizaciones de la app.
  function _bpfDescargarTodas(btn) {
    descargarMiniaturas(_bpfDatos, btn, document.getElementById("bpf-descargar-estado"));
  }

  // También la usa "Contar por potrero" (49-potreros-campo.js).
  function descargarMiniaturas(datos, btn, est) {
    var urls = [];
    ((datos && datos.potreros) || []).forEach(function (p) {
      p.animales.forEach(function (a) {
        fotosLadosAnimal(a).forEach(function (l) { if (urls.indexOf(l.foto) === -1) urls.push(l.foto); });
      });
    });
    if (navigator.onLine === false) {
      if (est) est.textContent = "Necesita señal para guardar las fotos.";
      return;
    }
    btn.disabled = true;
    var hechas = 0, fallos = 0, i = 0;
    function siguiente() {
      if (i >= urls.length) {
        // Las otras dos descargas pueden seguir en camino: el aviso de
        // "Listo" sale solo cuando terminó la última.
        if (hechas < urls.length) return;
        btn.disabled = false;
        if (est) est.textContent = fallos
          ? "Listo: " + (hechas - fallos) + " fotos guardadas, " + fallos + " no se pudieron bajar."
          : "Listo: las " + hechas + " fotos quedan en el celular para usar sin señal.";
        return;
      }
      var u = urls[i++];
      fetch(u).then(function (r) { if (!r.ok) fallos++; })
        .catch(function () { fallos++; })
        .then(function () {
          hechas++;
          if (est) est.textContent = "Guardando fotos… " + hechas + " de " + urls.length;
          siguiente();
        });
    }
    // Tres a la vez: rápido sin ahogar la conexión del campo.
    siguiente(); siguiente(); siguiente();
  }

  function _bpfCerrar() {
    var ov = document.getElementById("bpf-modal");
    if (ov) ov.remove();
    _bpfCfg = null;
  }

  function abrirBuscarPorFoto(cfg) {
    _bpfCerrar();
    _bpfCfg = cfg || {};
    _bpfAnimal = null;
    _bpfFiltro = "";
    _bpfSexo = "";
    var ov = document.createElement("div");
    ov.id = "bpf-modal";
    ov.className = "modal-overlay bpf-overlay";
    ov.innerHTML = "<div class='modal-contenido bpf-modal' role='dialog' aria-modal='true' aria-labelledby='bpf-titulo'>"
      + "<div class='modal-header'><b id='bpf-titulo'>" + icon("camera", 16) + "Buscar por foto</b>"
      + "<button type='button' class='modal-cerrar' id='bpf-cerrar' aria-label='Cerrar'>" + icon("xmark", 16) + "</button></div>"
      + "<div class='bpf-cuerpo' id='bpf-cuerpo'></div></div>";
    document.body.appendChild(ov);
    ov.addEventListener("click", function (e) {
      if (e.target === ov) { _bpfCerrar(); return; }
      var t = e.target.closest ? e.target.closest("button") : null;
      if (!t) return;
      if (t.id === "bpf-cerrar") { _bpfCerrar(); return; }
      if (t.id === "bpf-descargar") { _bpfDescargarTodas(t); return; }
      if (t.hasAttribute("data-bpf-pot")) {
        _bpfPot = t.getAttribute("data-bpf-pot");
        _bpfGuardarUltimo(_bpfPot);
        _bpfFiltro = ""; _bpfSexo = "";
        _bpfPintar();
        return;
      }
      if (t.hasAttribute("data-bpf-ir")) {
        if (t.getAttribute("data-bpf-ir") === "potreros") _bpfPot = null;
        _bpfAnimal = null;
        _bpfPintar();
        return;
      }
      if (t.hasAttribute("data-bpf-sexo")) {
        _bpfSexo = t.getAttribute("data-bpf-sexo");
        _bpfRepintarGaleria();
        return;
      }
      if (t.hasAttribute("data-bpf-tag")) {
        _bpfAnimal = t.getAttribute("data-bpf-tag");
        _bpfPintar();
        return;
      }
      if (t.hasAttribute("data-bpf-otros")) {
        var lados = ov.querySelector(".bpf-lados");
        if (lados) {
          var abrir = lados.hasAttribute("hidden");
          if (abrir) lados.removeAttribute("hidden"); else lados.setAttribute("hidden", "");
          t.setAttribute("aria-expanded", abrir ? "true" : "false");
        }
        return;
      }
      if (t.hasAttribute("data-bpf-lado")) {
        var mini = t.getAttribute("data-bpf-lado");
        var gimg = ov.querySelector(".bpf-grande img");
        if (gimg) {
          // Sin señal la grande puede no estar guardada: cae a la miniatura.
          gimg.setAttribute("data-bpf-respaldo", mini);
          gimg.src = navigator.onLine === false ? mini : mini.replace("/media/mini/", "/media/");
        }
        qa(".bpf-lado", ov).forEach(function (b) { b.classList.toggle("act", b === t); });
        return;
      }
      if (t.hasAttribute("data-bpf-usar")) {
        var tag = t.getAttribute("data-bpf-usar");
        var fn = _bpfCfg && _bpfCfg.alElegir;
        _bpfCerrar();
        if (fn) fn(tag);
        return;
      }
      if (t.hasAttribute("data-bpf-foto")) {
        if (navigator.onLine === false) { mostrarToast("Sin señal: la foto se puede tomar luego desde la ficha.", "ambar"); return; }
        if (typeof iniciarCapturaFotoAnimal === "function") iniciarCapturaFotoAnimal(t.getAttribute("data-bpf-foto"));
      }
    });
    ov.addEventListener("input", function (e) {
      if (e.target && e.target.id === "bpf-filtro") {
        _bpfFiltro = e.target.value || "";
        _bpfRepintarGaleria();
      }
    });
    _bpfPintar();
    _bpfCargar();
  }
  window.abrirBuscarPorFoto = abrirBuscarPorFoto;

  // Foto que no carga (sin señal y sin copia): la grande cae a la miniatura
  // y la miniatura al dibujo del animal.
  document.addEventListener("error", function (e) {
    var el = e.target;
    if (!el || el.tagName !== "IMG") return;
    var resp = el.getAttribute("data-bpf-respaldo");
    if (resp) { el.removeAttribute("data-bpf-respaldo"); el.src = resp; return; }
    var ilus = el.getAttribute("data-bpf-ilus");
    if (ilus) { el.removeAttribute("data-bpf-ilus"); el.classList.add("bpf-ilus"); el.src = ilus; }
  }, true);

  // Una foto recién tomada aparece de una vez en la galería abierta.
  document.addEventListener("foto-animal-guardada", function (e) {
    var d = (e && e.detail) || {};
    if (!_bpfDatos || !d.tag || !d.url) return;
    var mini = String(d.url).replace(/^\/media\//, "/media/mini/");
    _bpfDatos.potreros.forEach(function (p) {
      p.animales.forEach(function (a) {
        if (String(a.tag).toUpperCase() !== String(d.tag).toUpperCase()) return;
        // Solo la foto sin lado o la del lado izquierdo pasa a ser la principal.
        if (!d.vista || d.vista === "IZQ") a.foto = mini;
        if (d.vista) {
          a.vistas = (a.vistas || []).filter(function (v) { return v.vista !== d.vista; });
          a.vistas.push({ vista: d.vista, foto: mini });
          var orden = ["IZQ", "DER", "CARA", "ATRAS"];
          a.vistas.sort(function (x, y) { return orden.indexOf(x.vista) - orden.indexOf(y.vista); });
        }
      });
    });
    if (document.getElementById("bpf-modal")) _bpfPintar();
  });

  // Pone el botón "Buscar por foto" debajo del campo del arete.
  // alElegir (opcional): qué hacer con el arete elegido; por defecto lo
  // escribe en el campo y avisa como si se hubiera tecleado (así se
  // actualiza el resumen del animal y las sugerencias del formulario).
  function bindBuscarPorFoto(inputId, opciones) {
    var inp = document.getElementById(inputId);
    if (!inp || inp.__buscarPorFoto) return;
    inp.__buscarPorFoto = true;
    opciones = opciones || {};
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "tema-btn btn-buscar-por-foto";
    btn.innerHTML = icon("camera", 15) + "Buscar por foto";
    btn.title = "Chapeta sucia o ilegible: elija el animal por su foto en el potrero";
    var ancla = opciones.ancla || inp.closest("label") || inp;
    ancla.parentNode.insertBefore(btn, ancla.nextSibling);
    btn.addEventListener("click", function () {
      abrirBuscarPorFoto({
        alElegir: function (tag) {
          inp.value = tag;
          inp.dispatchEvent(new Event("input", { bubbles: true }));
          inp.dispatchEvent(new Event("change", { bubbles: true }));
          if (opciones.alElegir) opciones.alElegir(tag);
          else mostrarToast("Animal " + tag + " seleccionado.", "verde");
        }
      });
    });
  }
