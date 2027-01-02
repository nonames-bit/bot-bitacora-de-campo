  /* ---------- Potreros: ¿están todos? (consulta del operario) ----------
     Jaime (2026-10-10): el operario necesita ver qué animales hay en cada
     potrero para verificar en campo si están todos o falta alguno. Solo
     lectura: las marcas de "lo vi" son ayuda en pantalla, no crean
     registros, y se guardan en este celular solo por hoy. Los datos vienen
     de /api/potreros/listado en una sola respuesta; el service worker guarda
     la última copia, así que funciona sin señal en el potrero. */
  var _potListado = null;
  var _potSel = null; // id del potrero abierto (null = lista de potreros)
  var _potSoloFaltan = false;
  var _potConteos = null; // historial de /api/potreros/conteos (null = sin cargar)
  var _potVolverTag = null; // animal cuya ficha se abrió desde el conteo
  var _potGrupoSel = null; // grupo del resumen tocado (null = todos)

  // Resumen por potrero (Jaime 2026-12-27): dando leche, con cría, horras...
  // para ver de un vistazo si una vaca está mal clasificada.
  var _POT_GRUPOS_VACA = { leche: 1, cria: 1, seca_cria: 1, horra: 1 };
  function _potNombreGrupo(clave, uno) {
    var g = ((_potListado && _potListado.grupos) || []).filter(function (x) { return x.clave === clave; })[0];
    return g ? (uno ? (g.uno || g.nombre) : g.nombre) : "";
  }
  function _potConteoGrupos(p) {
    var n = {};
    p.animales.forEach(function (a) { if (a.grupo) n[a.grupo] = (n[a.grupo] || 0) + 1; });
    return ((_potListado && _potListado.grupos) || []).filter(function (g) { return n[g.clave]; })
      .map(function (g) { return { clave: g.clave, nombre: n[g.clave] === 1 ? (g.uno || g.nombre) : g.nombre, n: n[g.clave] }; });
  }
  function _potOcultoPorFiltros(el, texto) {
    return (texto && el.getAttribute("data-busca").indexOf(texto) === -1)
      || (_potSoloFaltan && el.classList.contains("visto"))
      || (_potGrupoSel && el.getAttribute("data-grupo") !== _potGrupoSel);
  }

  function _potEsOperario() {
    return ((window.__usuarioActual && window.__usuarioActual.rol) || "").toUpperCase() === "TRABAJADOR";
  }

  function _potClaveMarcas() {
    return "potreros_marcas_" + hoyLocalISO();
  }
  function _potLeerMarcas() {
    try {
      var m = JSON.parse(localStorage.getItem(_potClaveMarcas()) || "{}");
      return m && typeof m === "object" ? m : {};
    } catch (e) { return {}; }
  }
  var _potMarcas = _potLeerMarcas();
  function _potGuardarMarcas() {
    try {
      // Las marcas de días anteriores ya no sirven: se borran.
      for (var i = localStorage.length - 1; i >= 0; i--) {
        var k = localStorage.key(i);
        if (k && k.indexOf("potreros_marcas_") === 0 && k !== _potClaveMarcas()) localStorage.removeItem(k);
      }
      localStorage.setItem(_potClaveMarcas(), JSON.stringify(_potMarcas));
    } catch (e) { /* sin almacenamiento: las marcas viven mientras la app esté abierta */ }
  }
  function _potVistos(p) {
    var m = _potMarcas[String(p.id)] || {};
    return p.animales.filter(function (a) { return m[a.tag]; }).length;
  }

  function renderPotreros(d) {
    _potListado = d || { potreros: [] };
    var pots = _potListado.potreros || [];
    var sel = _potSel === null ? null : pots.filter(function (p) { return String(p.id) === String(_potSel); })[0];
    if (sel) return _renderPotreroDetalle(sel);
    _potSel = null;

    // Para OWNER/ADMIN el conteo vive dentro de Inventario (Jaime,
    // 2026-10-10); el operario lo tiene directo en su barra.
    var h = (_potEsOperario() ? "" : "<button type='button' class='tema-btn pot-a-inventario'>← Inventario</button>")
      + "<h3>" + icon("fence", 20) + "Contar por potrero</h3>"
      + "<p class='aviso'>Toque un potrero para ver sus animales y márquelos a medida que los vea. "
      + "Sirve sin señal con la última lista descargada"
      + (_potListado.fecha ? " (" + esc(_potListado.fecha) + ")" : "") + ".</p>";
    if (!pots.length) return h + "<p class='aviso'>No hay animales activos en ningún potrero.</p>";
    h += "<div class='pot-lista'>";
    pots.forEach(function (p) {
      var vistos = _potVistos(p);
      var estado = vistos === 0 ? ""
        : vistos >= p.total ? "<span class='chip verde'>" + icon("check", 12) + "Todos</span>"
          : "<span class='chip ambar'>" + vistos + " de " + p.total + "</span>";
      h += "<button type='button' class='card pot-item' data-pot='" + esc(p.id) + "'>"
        + "<span class='pot-ico'>" + icon("grass", 20) + "</span>"
        + "<span class='pot-info'><b>" + esc(p.nombre) + "</b><small>" + p.total + (p.total === 1 ? " animal" : " animales") + "</small>"
        + (function () {
          var gs = _potConteoGrupos(p).filter(function (g) { return _POT_GRUPOS_VACA[g.clave]; });
          return gs.length ? "<small class='pot-grupos-linea'>" + gs.map(function (g) { return g.n + " " + esc(g.nombre.toLowerCase()); }).join(" · ") + "</small>" : "";
        })()
        + "</span>"
        + estado + "</button>";
    });
    h += "</div>";
    var nFotos = _potConFoto();
    if (nFotos) {
      h += "<div class='pot-fotos-offline'><button type='button' class='tema-btn' id='pot-descargar-fotos'>" + icon("download", 15)
        + "Guardar fotos para usar sin señal</button><small id='pot-descargar-estado'>" + nFotos + " animales con foto.</small></div>";
    }
    return h + _potHtmlHistorial(null, 10);
  }

  // Últimos conteos guardados (de todos los potreros o de uno).
  function _potHtmlHistorial(potId, max) {
    if (!_potConteos) return "<div class='pot-historial' data-pot-hist='" + esc(potId === null ? "" : potId) + "'></div>";
    var lista = _potConteos.filter(function (c) { return potId === null || String(c.potrero_id) === String(potId); }).slice(0, max);
    var h = "<div class='pot-historial'><h4>" + icon("clipboard", 16) + (potId === null ? "Últimos conteos guardados" : "Conteos anteriores de este potrero") + "</h4>";
    if (!lista.length) return h + "<p class='aviso'>Todavía no hay conteos guardados.</p></div>";
    lista.forEach(function (c) {
      if (c.modo === "foto") { h += _potHtmlConteoFoto(c); return; }
      var completo = c.vistos >= c.total;
      var faltan = (c.faltantes || []);
      h += "<div class='card pot-hist-item'>"
        + "<div class='pot-hist-cab'><b>" + esc(c.potrero || "Potrero") + "</b>"
        + "<span class='chip " + (completo ? "verde" : "ambar") + "'>" + c.vistos + " de " + c.total + "</span></div>"
        + "<small>" + esc(c.fecha || "") + (c.hora ? " · " + esc(c.hora) : "") + (c.por ? " · " + esc(c.por) : "") + "</small>"
        + (completo ? "<small class='pot-hist-ok'>Estaban todos.</small>"
          : "<small class='pot-hist-falta'>Faltaron: " + faltan.map(esc).join(", ") + "</small>")
        + "</div>";
    });
    return h + "</div>";
  }

  // Conteo hecho con "Contar con foto": cuántos, no cuáles.
  function _potHtmlConteoFoto(c) {
    var dif = c.vistos - c.total;
    return "<div class='card pot-hist-item'>"
      + "<div class='pot-hist-cab'><b>" + esc(c.potrero || "Potrero") + "</b>"
      + "<span class='chip " + (dif === 0 ? "verde" : "ambar") + "'>" + icon("camera", 12) + c.vistos + " de " + c.total + "</span></div>"
      + "<small>" + esc(c.fecha || "") + (c.hora ? " · " + esc(c.hora) : "") + (c.por ? " · " + esc(c.por) : "") + "</small>"
      + "<small class='" + (dif === 0 ? "pot-hist-ok" : "pot-hist-falta") + "'>Con foto: "
      + (dif === 0 ? "estaban todos." : dif < 0 ? "faltaron " + (-dif) + "." : "salieron " + dif + " de más.")
      + (c.detectados_ia !== null && c.detectados_ia !== undefined ? " El celular encontró " + c.detectados_ia + "." : " Contados a mano.")
      + "</small></div>";
  }

  function _potCargarHistorial() {
    fetch("/api/potreros/conteos?limite=60").then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    }).then(function (d) {
      _potConteos = (d && d.conteos) || [];
      if (actual === "potreros") _potRepintar(true);
    }).catch(function () { /* sin señal y sin copia: no se muestra historial */ });
  }

  function _potHoraAhora() {
    var d = new Date();
    return ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2);
  }

  // Guarda el conteo como registro (auditoría). Va por /api/sync y, sin
  // señal, queda en la cola offline hasta que haya conexión.
  function _potGuardarConteo(p) {
    var m = _potMarcas[String(p.id)] || {};
    var vistos = [], faltantes = [];
    p.animales.forEach(function (a) { (m[a.tag] ? vistos : faltantes).push(a.tag); });
    if (!vistos.length) {
      mostrarToast("Marque los animales que vio antes de guardar.", "ambar");
      return;
    }
    var pregunta = faltantes.length
      ? "Faltan " + faltantes.length + ": " + faltantes.slice(0, 12).join(", ") + (faltantes.length > 12 ? "…" : "") + ".\n¿Guardar el conteo así?"
      : "Están todos (" + p.total + "). ¿Guardar el conteo?";
    if (!confirm(pregunta)) return;
    var fecha = hoyLocalISO();
    var hora = _potHoraAhora();
    var nombreUsuario = (window.__usuarioActual && window.__usuarioActual.nombre) || "";
    var sinSenal = navigator.onLine === false;
    enviarEventoLt("conteo_potrero", {
      potrero_id: p.id, potrero_nombre: p.nombre, hora: hora,
      vistos: vistos, faltantes: faltantes
    });
    // Se muestra de una en el historial, aunque aún no haya subido.
    _potConteos = _potConteos || [];
    _potConteos.unshift({ fecha: fecha, hora: hora, potrero_id: p.id, potrero: p.nombre, total: p.total,
      vistos: vistos.length, faltantes: faltantes, por: nombreUsuario });
    delete _potMarcas[String(p.id)];
    _potGuardarMarcas();
    _potSel = null;
    _potRepintar();
    window.scrollTo(0, 0);
    mostrarToast(sinSenal ? "Conteo guardado. Se envía cuando haya señal." : "Conteo guardado.", "verde");
  }

  // Foto pequeña para reconocer el animal mientras se cuenta (Jaime,
  // 2026-11-29). Es la misma miniatura de "Buscar por foto": el celular la
  // guarda al verla con señal o con "Guardar fotos para usar sin señal".
  // Tocarla la muestra en grande; sin foto queda el dibujo del animal.
  function _potHtmlFoto(a) {
    if (!a.foto) {
      return "<span class='pot-foto sin-foto' aria-hidden='true'><img src='" + esc(_bpfIlustracion(a)) + "' alt=''></span>";
    }
    return "<button type='button' class='pot-foto' data-foto='" + esc(a.foto) + "' data-tag='" + esc(a.tag) + "' aria-label='Ver foto de " + esc(a.tag) + "'>"
      + "<img src='" + esc(a.foto) + "' alt='' loading='lazy' data-bpf-ilus='" + esc(_bpfIlustracion(a)) + "'></button>";
  }

  // "Vaca Parida (en ordeño)" -> "Vaca Parida": la fila cabe en un renglón
  // del celular y deja sitio a las señas.
  function _potCategoriaCorta(a) {
    var c = String(a.categoria_desc || a.categoria || "");
    return c.replace(/\s*\([^)]*\)\s*$/, "") || c;
  }

  function _potConFoto() {
    var n = 0;
    ((_potListado && _potListado.potreros) || []).forEach(function (p) {
      p.animales.forEach(function (a) { if (a.foto) n++; });
    });
    return n;
  }

  function _renderPotreroDetalle(p) {
    var m = _potMarcas[String(p.id)] || {};
    var vistos = _potVistos(p);
    var faltan = p.total - vistos;
    var h = "<button type='button' class='tema-btn pot-volver'>← Potreros</button>"
      + "<h3>" + icon("grass", 20) + esc(p.nombre) + "</h3>"
      + "<div class='card pot-resumen" + (faltan === 0 ? " completo" : "") + "' role='status' aria-live='polite'>"
      + (faltan === 0
        ? icon("checkCircle", 18) + "<b>Están todos: " + p.total + " de " + p.total + ".</b>"
        : "<b>Vistos " + vistos + " de " + p.total + "</b><span>Faltan " + faltan + "</span>")
      + "</div>"
      + (function () {
        var gs = _potConteoGrupos(p);
        if (!gs.length) return "";
        return "<div class='pot-grupos' role='group' aria-label='Resumen del potrero'>"
          + gs.map(function (g) {
            return "<button type='button' class='chip pot-grupo" + (_potGrupoSel === g.clave ? " act" : "") + "' data-grupo='" + esc(g.clave) + "'>"
              + "<b>" + g.n + "</b> " + esc(g.nombre) + "</button>";
          }).join("")
          + "</div>" + (_potGrupoSel ? "<small class='pot-grupos-ayuda'>Mostrando solo: " + esc(_potNombreGrupo(_potGrupoSel)) + ". Tóquelo otra vez para ver todos.</small>" : "");
      })()
      + "<button type='button' class='tema-btn pot-contar-foto'>" + icon("camera", 16) + "Contar con foto</button>"
      + "<div class='pot-herramientas'>"
      + "<input type='search' id='pot-buscar' placeholder='Buscar número o nombre' aria-label='Buscar animal' autocomplete='off'>"
      + "<label class='pot-filtro'><input type='checkbox' id='pot-solo-faltan'" + (_potSoloFaltan ? " checked" : "") + "> Solo los que faltan</label>"
      + "</div>"
      + "<div class='pot-animales'>";
    p.animales.forEach(function (a) {
      var visto = !!m[a.tag];
      var nombre = a.nombre && a.nombre !== "—" ? a.nombre : "";
      var ocultoG = _potGrupoSel && a.grupo !== _potGrupoSel;
      h += "<label class='pot-animal" + (visto ? " visto" : "") + "' data-tag='" + esc(a.tag) + "' data-grupo='" + esc(a.grupo || "") + "' data-busca='"
        + esc((a.tag + " " + nombre + " " + (a.desc || "")).toLowerCase()) + "'" + ((_potSoloFaltan && visto) || ocultoG ? " hidden" : "") + ">"
        + "<input type='checkbox' data-tag='" + esc(a.tag) + "'" + (visto ? " checked" : "") + ">"
        + _potHtmlFoto(a)
        + "<span class='pot-nombre'><span class='pot-cab'><span class='pot-tag'>" + esc(a.tag) + "</span>"
        + (nombre ? "<span class='pot-nom'>" + esc(nombre) + "</span>" : "") + "</span>"
        + "<small>" + esc(_POT_GRUPOS_VACA[a.grupo] ? _potNombreGrupo(a.grupo, true) : _potCategoriaCorta(a)) + (a.edad && a.edad !== "S/D" ? " · <span class='pot-edad'>" + esc(a.edad) + "</span>" : "") + "</small>"
        + (a.desc ? "<small class='pot-desc'>" + esc(a.desc) + "</small>" : "") + "</span>"
        + "<button type='button' class='pot-ver-ficha' data-tag='" + esc(a.tag) + "' aria-label='Ver ficha de " + esc(a.tag) + "'>"
        + icon("eye", 16) + "<span>Ficha</span></button>"
        + "</label>";
    });
    h += "</div>";
    h += "<button type='button' class='btn-guardar-manga pot-guardar'>" + icon("save", 16) + "Guardar conteo</button>";
    if (vistos) h += "<button type='button' class='btn-sec pot-borrar'>Empezar de nuevo</button>";
    return h + _potHtmlHistorial(p.id, 3);
  }

  function bindPotreros() {
    if (!vista) return;
    qa(".pot-item", vista).forEach(function (b) {
      b.addEventListener("click", function () {
        _potSel = b.getAttribute("data-pot");
        _potSoloFaltan = false;
        _potGrupoSel = null;
        _potRepintar();
        window.scrollTo(0, 0);
      });
    });
    var conFoto = vista.querySelector(".pot-contar-foto");
    if (conFoto) conFoto.addEventListener("click", function () {
      var p = ((_potListado && _potListado.potreros) || []).filter(function (x) { return String(x.id) === String(_potSel); })[0];
      if (p) abrirContarConFoto(p);
    });
    var volver = vista.querySelector(".pot-volver");
    if (volver) volver.addEventListener("click", function () {
      _potSel = null;
      _potRepintar();
      window.scrollTo(0, 0);
    });
    qa(".pot-animal input[type=checkbox]", vista).forEach(function (cb) {
      cb.addEventListener("change", function () {
        var k = String(_potSel);
        _potMarcas[k] = _potMarcas[k] || {};
        if (cb.checked) _potMarcas[k][cb.getAttribute("data-tag")] = 1;
        else delete _potMarcas[k][cb.getAttribute("data-tag")];
        _potGuardarMarcas();
        _potRepintar(true);
      });
    });
    var solo = vista.querySelector("#pot-solo-faltan");
    if (solo) solo.addEventListener("change", function () {
      _potSoloFaltan = solo.checked;
      _potRepintar(true);
    });
    var buscar = vista.querySelector("#pot-buscar");
    if (buscar) buscar.addEventListener("input", function () {
      var t = buscar.value.trim().toLowerCase();
      qa(".pot-animal", vista).forEach(function (el) {
        el.hidden = !!_potOcultoPorFiltros(el, t);
      });
    });
    qa(".pot-grupo", vista).forEach(function (b) {
      b.addEventListener("click", function () {
        var g = b.getAttribute("data-grupo");
        _potGrupoSel = _potGrupoSel === g ? null : g;
        _potRepintar(true);
      });
    });
    // Ver la ficha (color, foto) cuando el número no se lee bien, y volver al
    // mismo potrero con las marcas intactas (están en _potMarcas).
    qa(".pot-ver-ficha", vista).forEach(function (b) {
      b.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        _potVolverTag = b.getAttribute("data-tag");
        abrirFichaDesdeTag(_potVolverTag);
        _potMostrarVolver();
      });
    });
    // La foto se abre en grande sin marcar ni desmarcar al animal.
    qa(".pot-foto[data-foto]", vista).forEach(function (b) {
      b.addEventListener("click", function (e) {
        e.preventDefault();
        e.stopPropagation();
        var mini = b.getAttribute("data-foto");
        var img = b.querySelector("img");
        // Sin señal la grande puede no estar guardada: se usa la miniatura.
        var src = navigator.onLine === false ? mini : mini.replace("/media/mini/", "/media/");
        if (img && img.classList.contains("bpf-ilus")) return; // no cargó la foto
        // Si tiene fotos de otros lados, el visor las muestra abajo para pasar de una a otra.
        var tagF = b.getAttribute("data-tag"), animal = null;
        ((_potListado && _potListado.potreros) || []).forEach(function (p) {
          (p.animales || []).forEach(function (x) { if (String(x.tag) === String(tagF)) animal = x; });
        });
        var lados = animal ? fotosLadosAnimal(animal).map(function (l) {
          return { src: navigator.onLine === false ? l.foto : l.foto.replace("/media/mini/", "/media/"), mini: l.foto, etiqueta: l.etiqueta };
        }) : [];
        mostrarLightbox(src, tagF, lados);
      });
    });
    var descFotos = vista.querySelector("#pot-descargar-fotos");
    if (descFotos) descFotos.addEventListener("click", function () {
      descargarMiniaturas(_potListado, descFotos, document.getElementById("pot-descargar-estado"));
    });
    var aInv = vista.querySelector(".pot-a-inventario");
    if (aInv) aInv.addEventListener("click", function () {
      irAVista("inventario");
      cargar();
      window.scrollTo(0, 0);
    });
    var guardar = vista.querySelector(".pot-guardar");
    if (guardar) guardar.addEventListener("click", function () {
      var p = (_potListado.potreros || []).filter(function (x) { return String(x.id) === String(_potSel); })[0];
      if (p) _potGuardarConteo(p);
    });
    var borrar = vista.querySelector(".pot-borrar");
    if (borrar) borrar.addEventListener("click", function () {
      if (!confirm("¿Borrar las marcas de este potrero y empezar a contar de nuevo?")) return;
      delete _potMarcas[String(_potSel)];
      _potGuardarMarcas();
      _potRepintar(true);
    });
  }

  // Vuelve a pintar con los datos ya descargados (no pide nada al servidor).
  // Con mantenerScroll el operario no pierde el sitio en una lista larga.
  function _potRepintar(mantenerScroll) {
    if (!vista || !_potListado) return;
    var y = window.scrollY;
    var busq = vista.querySelector("#pot-buscar");
    var textoBusq = mantenerScroll && busq ? busq.value : "";
    montarVista(vista, renderPotreros(_potListado), false);
    bindPotreros();
    if (textoBusq) {
      var nb = vista.querySelector("#pot-buscar");
      if (nb) { nb.value = textoBusq; nb.dispatchEvent(new Event("input")); }
    }
    if (mantenerScroll) window.scrollTo(0, y);
  }

  // Botón fijo "Volver al conteo" mientras se mira la ficha. Usa el atrás
  // del historial (igual que el botón atrás del celular) para no apilar vistas.
  function _potMostrarVolver() {
    var viejo = document.getElementById("btn-volver-conteo");
    if (viejo) viejo.remove();
    var p = (_potListado && _potListado.potreros || []).filter(function (x) { return String(x.id) === String(_potSel); })[0];
    var b = document.createElement("button");
    b.type = "button";
    b.id = "btn-volver-conteo";
    b.innerHTML = icon("arrowRight", 16) + "<span>Volver al conteo" + (p ? " de " + esc(p.nombre) : "") + "</span>";
    b.addEventListener("click", function () {
      b.remove();
      if (_historialListo && window.history.length > 1) {
        window.history.back();
      } else {
        irAVista("potreros");
        cargar();
      }
    });
    document.body.appendChild(b);
  }
  function _potQuitarVolver() {
    var b = document.getElementById("btn-volver-conteo");
    if (b) b.remove();
  }

  // Al volver de la ficha se deja a la vista el animal que se fue a mirar.
  function _potIrAlAnimal() {
    if (!_potVolverTag || !vista) return;
    var tag = _potVolverTag;
    _potVolverTag = null;
    var fila = qa(".pot-animal", vista).filter(function (el) { return el.getAttribute("data-tag") === tag; })[0];
    if (fila && fila.scrollIntoView) fila.scrollIntoView({ block: "center" });
  }

  // El operario abre "Potreros" en el potrero, donde casi nunca hay señal:
  // se descarga la lista al entrar a la app para que quede guardada.
  function precargarPotreros() {
    try { fetch("/api/potreros/listado").catch(function () {}); } catch (e) { /* sin red */ }
  }
