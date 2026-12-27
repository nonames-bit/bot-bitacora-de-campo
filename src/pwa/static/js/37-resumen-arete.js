  // -----------------------------------------------------------------------
  // Resumen del animal al escribir el arete (Registrar y Sanidad).
  // Jaime, 2026-11-28: "pongo el número del animal pero a veces me hace
  // falta información de ese animal (edad, estado...) para saber si sí es
  // ese animal; me toca buscarlo en Ficha y después regresar". Y en el
  // celular "que salga de alguna forma que no estorbe".
  //
  // Debajo del campo del arete aparece UNA línea corta (foto, arete,
  // categoría, edad, preñez/ordeño). Al tocarla se abre el detalle (potrero,
  // último peso, último parto, cría al pie, retiro). Si el arete no existe
  // o el animal ya fue vendido / murió, la línea lo avisa en color.
  // Sin señal: usa la copia guardada (si ese animal ya se vio antes) o la
  // lista del hato guardada en el celular (arete, nombre, sexo, edad,
  // potrero).
  // -----------------------------------------------------------------------
  var _hatoListaResumen = null;
  var _hatoListaPidiendo = false;

  function _hatoBasico(cb) {
    if (_hatoListaResumen) { cb(_hatoListaResumen); return; }
    if (_hatoListaPidiendo) { cb(null); return; }
    _hatoListaPidiendo = true;
    fetch("/api/buscar?q=").then(function (r) { return r.json(); })
      .then(function (d) {
        _hatoListaPidiendo = false;
        if (d && d.animales && d.animales.length) {
          var m = {};
          d.animales.forEach(function (a) { if (a.tag) m[String(a.tag).toUpperCase()] = a; });
          _hatoListaResumen = m;
        }
        cb(_hatoListaResumen);
      })
      .catch(function () { _hatoListaPidiendo = false; cb(null); });
  }

  function _edadDesdeNacimiento(fn) {
    if (!fn) return "";
    var n = new Date(String(fn).slice(0, 10) + "T00:00:00");
    if (isNaN(n.getTime())) return "";
    var dias = Math.floor((Date.now() - n.getTime()) / 86400000);
    if (dias < 0) return "";
    if (dias < 30) return dias + (dias === 1 ? " día" : " días");
    var meses = Math.floor(dias / 30.44);
    if (meses < 12) return meses + (meses === 1 ? " mes" : " meses");
    var anos = Math.floor(meses / 12);
    var resto = meses % 12;
    return anos + (anos === 1 ? " año" : " años") + (resto ? " " + resto + (resto === 1 ? " mes" : " meses") : "");
  }

  // "4 años 7 meses (1.700 días)" -> "4 años 7 meses": en una línea corta
  // los días totales sobran.
  function _edadCorta(txt) {
    return String(txt || "").replace(/\s*\([^)]*\)\s*$/, "");
  }

  // "Hembras 4-8 años (Vaca adulta)" -> "Vaca adulta".
  function _categoriaCorta(c) {
    var m = String(c || "").match(/\(([^)]+)\)\s*$/);
    return m ? m[1] : String(c || "");
  }

  function _sexoCorto(sx) {
    var s = String(sx || "").toLowerCase();
    if (s.indexOf("h") === 0 || s.indexOf("f") === 0) return "Hembra";
    if (s.indexOf("m") === 0) return "Macho";
    return "";
  }

  function _chipResumen(c, extraIcon) {
    if (!c || !c.texto) return "";
    return "<span class='chip " + esc(c.color || "gris") + "' title='" + esc(c.detalle || "") + "'>"
      + (extraIcon || "") + esc(c.texto) + "</span>";
  }

  function _fotoMini(r) {
    var src = r.foto;
    if (!src) {
      var cat = String(r.categoria || "").toLowerCase();
      var esCria = cat.indexOf("<1 año") !== -1;
      var esToro = cat.indexOf("toro") !== -1;
      src = esCria ? "/static/ternero.png" : (esToro ? "/static/toro_reproductor.png" : "/static/vaca_comiendo.png");
      return "<span class='ra-foto ra-foto-ilus'><img src='" + src + "' alt=''></span>";
    }
    return "<span class='ra-foto'><img src='" + esc(src) + "' alt='Foto de " + esc(r.tag) + "' data-onerror-hide='parent'></span>";
  }

  function _filaDet(etq, val) {
    if (val === null || val === undefined || val === "") return "";
    return "<div class='ra-det-fila'><span>" + esc(etq) + "</span><b>" + val + "</b></div>";
  }

  // Enlace para "saltar" a otro animal o a un potrero sin salir del
  // registro: abre la ventana flotante de abajo (Jaime, 2026-11-28: "dejar
  // hacer click sobre la cría e ir a la ficha de la cría, al potrero y así
  // saltar").
  function _saltoAnimal(tag, texto) {
    return "<button type='button' class='ra-salto' data-ra-animal='" + esc(tag) + "'>" + esc(texto || tag) + " ›</button>";
  }
  function _saltoPotrero(nombre) {
    return "<button type='button' class='ra-salto' data-ra-potrero='" + esc(nombre) + "'>" + esc(nombre) + " ›</button>";
  }

  function _cabeceraHtml(r) {
    var edad = _edadCorta(r.edad);
    var cat = _categoriaCorta(r.categoria);
    var chips = "";
    if (r.fisio) chips += _chipResumen(r.fisio);
    else if (cat) chips += "<span class='chip gris'>" + esc(cat) + "</span>";
    if (r.repro) chips += _chipResumen(r.repro);
    if (r.en_retiro) chips += "<span class='chip rojo'>En retiro</span>";
    if (r.huerfana_de) chips += "<span class='chip ambar'>Huérfana</span>";
    if (r.para_descarte) chips += "<span class='chip rojo'>Para descarte</span>";
    if (r.cuartos != null && Number(r.cuartos) < 4) chips += "<span class='chip ambar'>" + esc(r.cuartos) + (Number(r.cuartos) === 1 ? " cuarto" : " cuartos") + "</span>";
    return _fotoMini(r)
      + "<span class='ra-texto'><b class='ra-tag'>" + esc(r.tag) + (r.nombre ? " · " + esc(r.nombre) : "") + "</b>"
      + (edad ? " <span class='ra-suave'>· " + esc(edad) + "</span>" : "")
      + "<span class='ra-chips'>" + chips + "</span></span>";
  }

  function _bajaHtml(r) {
    var txtBaja = r.baja.estado === "MUERTO" ? "MURIÓ" : r.baja.estado;
    return "<div class='ra-linea ra-alerta'>" + icon("alertTriangle", 15)
      + "<span><b class='ra-tag'>" + esc(r.tag) + (r.nombre ? " · " + esc(r.nombre) : "") + "</b> · <b>" + esc(txtBaja) + "</b>"
      + (r.baja.fecha ? " el " + esc(fechaCorta(r.baja.fecha)) : "")
      + ". Ya no está en el hato.</span></div>";
  }

  function _detalleHtml(r, guardadoEl) {
    var det = "";
    det += _filaDet("Sexo / raza", esc([_sexoCorto(r.sexo), r.raza].filter(Boolean).join(" · ")));
    det += _filaDet("Categoría", esc(_categoriaCorta(r.categoria)));
    det += _filaDet("Edad", esc(r.edad || ""));
    if (r.fisio) det += _filaDet("Estado", esc(r.fisio.texto));
    if (r.repro) det += _filaDet("Reproducción", esc(r.repro.texto));
    det += _filaDet("Potrero", r.potrero ? _saltoPotrero(r.potrero) : "Sin potrero asignado");
    if (r.ultimo_peso) det += _filaDet("Último peso", esc(r.ultimo_peso.kg + " kg") + (r.ultimo_peso.fecha ? " <span class='ra-suave'>(" + esc(fechaCorta(r.ultimo_peso.fecha)) + ")</span>" : ""));
    if (r.ultimo_parto) det += _filaDet("Último parto", esc(fechaCorta(r.ultimo_parto)));
    if (r.cria_al_pie) det += _filaDet("Cría al pie", _saltoAnimal(r.cria_al_pie));
    if (r.madre) det += _filaDet("Madre", _saltoAnimal(r.madre) + (r.huerfana_de ? " <span class='ra-suave'>(murió)</span>" : ""));
    if (r.cuartos != null) det += _filaDet("Ubre", esc(Number(r.cuartos) === 4 ? "Los 4 cuartos funcionan" : r.cuartos + " de 4 cuartos funcionan"));
    if (r.para_descarte) det += _filaDet("Descarte", "<span style='color:var(--color-rojo-txt);'>Va para descarte" + (r.descarte_motivo ? ": " + esc(r.descarte_motivo) : "") + "</span>");
    if (r.en_retiro) det += _filaDet("Retiro", "<span style='color:var(--color-rojo-txt);'>Tiene retiro de leche o carne vigente</span>");
    if (guardadoEl) det += "<div class='ra-suave' style='margin-top:4px;'>Sin señal: datos guardados " + esc(guardadoEl) + ".</div>";
    return det;
  }

  // Resumen completo (respuesta de /api/animal/<arete>/resumen).
  function _resumenHtml(r, guardadoEl) {
    if (r.baja) return _bajaHtml(r).replace("Ya no está en el hato.", "Ya no está en el hato: revise el arete.");
    var linea = "<button type='button' class='ra-linea' aria-expanded='false'>"
      + _cabeceraHtml(r)
      + "<span class='ra-flecha' aria-hidden='true'>▾</span>"
      + "</button>";
    return linea + "<div class='ra-detalle' hidden>" + _detalleHtml(r, guardadoEl) + "</div>";
  }

  // -----------------------------------------------------------------------
  // Ventana flotante para "saltar" (cría, madre, potrero y sus animales)
  // ENCIMA del registro: el formulario queda tal cual debajo, con lo que ya
  // se escribió. "‹ Atrás" vuelve al paso anterior dentro de la ventana; la
  // X (o el botón atrás del celular) la cierra y deja el registro como
  // estaba. "Abrir ficha completa" sí sale del registro.
  // -----------------------------------------------------------------------
  var _raPila = [];

  function _raCerrarPanel() {
    _raPila = [];
    var ov = document.getElementById("ra-panel");
    if (ov) ov.remove();
  }

  function _raAbrir(paso) {
    _raPila.push(paso);
    _raPintarPanel();
  }

  function _raPintarPanel() {
    var paso = _raPila[_raPila.length - 1];
    if (!paso) { _raCerrarPanel(); return; }
    var ov = document.getElementById("ra-panel");
    if (!ov) {
      ov = document.createElement("div");
      ov.id = "ra-panel";
      ov.className = "modal-overlay ra-panel-fondo";
      ov.addEventListener("click", function (e) {
        if (e.target === ov) { _raCerrarPanel(); return; }
        var atras = e.target.closest("[data-ra-atras]");
        if (atras) { _raPila.pop(); _raPintarPanel(); return; }
        if (e.target.closest("[data-ra-cerrar]")) { _raCerrarPanel(); return; }
        var fichaBtn = e.target.closest("[data-ra-ficha]");
        if (fichaBtn) {
          var t = fichaBtn.getAttribute("data-ra-ficha");
          _raCerrarPanel();
          abrirFichaDesdeTag(t);
        }
      });
      document.body.appendChild(ov);
    }
    var hayAtras = _raPila.length > 1;
    // El botón atrás del celular cierra la capa con el primer
    // ".modal-cerrar" (ver cerrarCapaAbierta): con historial es "Atrás".
    var cab = "<div class='ra-panel-cab'>"
      + (hayAtras ? "<button type='button' class='ra-panel-btn modal-cerrar' data-ra-atras aria-label='Atrás'>‹ Atrás</button>" : "")
      + "<b class='ra-panel-titulo'>" + esc(paso.tipo === "potrero" ? "Potrero " + paso.ref : "Animal " + paso.ref) + "</b>"
      + "<button type='button' class='ra-panel-btn" + (hayAtras ? "" : " modal-cerrar") + "' data-ra-cerrar aria-label='Cerrar'>" + icon("xmark", 16) + "</button>"
      + "</div>";
    ov.innerHTML = "<div class='modal-contenido ra-panel' role='dialog' aria-modal='true'>" + cab
      + "<div class='ra-panel-cuerpo'><div class='ra-suave'>Cargando…</div></div>"
      + "<div class='ra-panel-pie'>Su registro sigue abierto debajo, con lo que ya escribió.</div></div>";
    var cuerpo = ov.querySelector(".ra-panel-cuerpo");
    var pie = ov.querySelector(".ra-panel-pie");
    var url = paso.tipo === "potrero"
      ? "/api/potrero/" + encodeURIComponent(paso.ref) + "/animales"
      : "/api/animal/" + encodeURIComponent(paso.ref) + "/resumen";
    fetch(url).then(function (r) { return r.json(); }).then(function (d) {
      if (_raPila[_raPila.length - 1] !== paso) return;
      if (d && d._offline) { cuerpo.innerHTML = "<div class='ra-suave'>Sin señal: esto se puede ver cuando vuelva la señal.</div>"; return; }
      if (paso.tipo === "potrero") {
        var lista = (d && d.animales) || [];
        if (!lista.length) { cuerpo.innerHTML = "<div class='ra-suave'>" + esc((d && d.error) || "No hay animales activos en este potrero.") + "</div>"; return; }
        cuerpo.innerHTML = "<div class='ra-suave' style='margin-bottom:6px;'>" + lista.length + (lista.length === 1 ? " animal activo" : " animales activos") + ". Toque uno para ver su resumen.</div>"
          + "<div class='ra-pot-lista'>" + lista.map(function (a) {
            var desc = [a.categoria_desc, a.edad && a.edad !== "S/D" ? a.edad : ""].filter(Boolean).join(" · ");
            return "<button type='button' class='ra-pot-fila' data-ra-animal='" + esc(a.tag) + "'>"
              + "<b>" + esc(a.tag) + (a.nombre && a.nombre !== "—" ? " · " + esc(a.nombre) : "") + "</b>"
              + "<span class='ra-suave'>" + esc(desc) + "</span><span class='ra-flecha'>›</span></button>";
          }).join("") + "</div>";
        return;
      }
      if (!d || !d.existe) { cuerpo.innerHTML = "<div class='ra-suave'>No hay ningún animal con el arete " + esc(paso.ref) + ".</div>"; return; }
      cuerpo.innerHTML = (d.baja ? _bajaHtml(d) : "<div class='ra-linea ra-linea-fija'>" + _cabeceraHtml(d) + "</div>")
        + "<div class='ra-detalle'>" + _detalleHtml(d) + "</div>";
      pie.innerHTML = "<button type='button' class='tema-btn ra-btn-ficha' data-ra-ficha='" + esc(d.tag) + "'>" + icon("cow", 14) + " Abrir ficha completa</button>"
        + "<div class='ra-suave'>La ficha completa sale del registro. Para volver sin perder lo escrito, use la X.</div>";
    }).catch(function () {
      if (_raPila[_raPila.length - 1] === paso) cuerpo.innerHTML = "<div class='ra-suave'>Sin señal: esto se puede ver cuando vuelva la señal.</div>";
    });
  }

  // Un solo escuchador para todos los enlaces de salto (resumen debajo del
  // arete y dentro de la ventana flotante).
  document.addEventListener("click", function (e) {
    var el = e.target.closest && e.target.closest("[data-ra-animal], [data-ra-potrero]");
    if (!el) return;
    e.preventDefault();
    e.stopPropagation();
    var tag = el.getAttribute("data-ra-animal");
    if (tag) _raAbrir({ tipo: "animal", ref: tag });
    else _raAbrir({ tipo: "potrero", ref: el.getAttribute("data-ra-potrero") });
  }, true);

  // Sin señal y sin copia del resumen: lo básico de la lista del hato.
  function _resumenBasicoHtml(a) {
    var edad = _edadDesdeNacimiento(a.fecha_nacimiento);
    var partes = [_sexoCorto(a.sexo), edad, a.potrero].filter(Boolean);
    return "<div class='ra-linea ra-basico'>" + icon("info", 15)
      + "<span><b class='ra-tag'>" + esc(a.tag) + (a.nombre ? " · " + esc(a.nombre) : "") + "</b>"
      + (partes.length ? " <span class='ra-suave'>· " + esc(partes.join(" · ")) + "</span>" : "")
      + "<span class='ra-suave' style='display:block;'>Sin señal: preñez, ordeño y pesos se ven cuando vuelva la señal.</span></span></div>";
  }

  function _noExisteHtml(tag, sinSenal) {
    if (sinSenal) {
      return "<div class='ra-linea ra-basico'>" + icon("info", 15)
        + "<span>Sin señal: el arete <b>" + esc(tag) + "</b> no está en la lista del hato guardada en este celular. Revise el número.</span></div>";
    }
    return "<div class='ra-linea ra-alerta'>" + icon("alertTriangle", 15)
      + "<span>No hay ningún animal con el arete <b>" + esc(tag) + "</b>. Revise el número.</span></div>";
  }

  function _hace(iso) {
    var t = new Date(iso).getTime();
    if (isNaN(t)) return "";
    var min = Math.round((Date.now() - t) / 60000);
    if (min < 60) return "hace " + Math.max(1, min) + " min";
    var h = Math.round(min / 60);
    if (h < 48) return "hace " + h + " h";
    return "hace " + Math.round(h / 24) + " días";
  }

  // ancla (opcional): elemento después del cual va el resumen, cuando el
  // label del arete está dentro de una fila con otros campos (Sanidad).
  function bindResumenArete(inputId, ancla) {
    var inp = document.getElementById(inputId);
    if (!inp || inp.__resumenArete) return;
    inp.__resumenArete = true;
    var caja = document.createElement("div");
    caja.className = "resumen-arete";
    caja.setAttribute("aria-live", "polite");
    caja.hidden = true;
    ancla = ancla || inp.closest("label") || inp;
    ancla.parentNode.insertBefore(caja, ancla.nextSibling);

    var timer = null;
    var ultimo = null;
    var abierto = false;

    function pintar(html) {
      caja.innerHTML = html;
      caja.hidden = !html;
      var btn = caja.querySelector("button.ra-linea");
      var det = caja.querySelector(".ra-detalle");
      if (btn && det) {
        det.hidden = !abierto;
        btn.setAttribute("aria-expanded", abierto ? "true" : "false");
        btn.addEventListener("click", function () {
          abierto = !abierto;
          det.hidden = !abierto;
          btn.setAttribute("aria-expanded", abierto ? "true" : "false");
        });
      }
    }

    // Avisa a la pantalla (p. ej. Traslado llena el Potrero Origen) en qué
    // potrero está hoy el animal. potrero = null si no existe, ya no está en
    // el hato o no tiene potrero.
    function avisar(tag, potrero) {
      try {
        inp.dispatchEvent(new CustomEvent("resumen-arete", { detail: { tag: tag, potrero: potrero || null } }));
      } catch (eAv) { /* navegador viejo */ }
    }

    function sinSenal(tag) {
      _hatoBasico(function (m) {
        if (inp.value.trim() !== tag) return;
        var a = m && m[tag.toUpperCase()];
        if (a) pintar(_resumenBasicoHtml(a));
        else if (m) pintar(_noExisteHtml(tag, true));
        else pintar("");
        avisar(tag, a ? a.potrero : null);
      });
    }

    function buscar() {
      var tag = inp.value.trim();
      if (tag === ultimo) return;
      ultimo = tag;
      abierto = false;
      if (!tag) { pintar(""); avisar("", null); return; }
      fetch("/api/animal/" + encodeURIComponent(tag) + "/resumen")
        .then(function (r) {
          var guardado = r.headers.get("X-SW-Stored-At");
          return r.json().then(function (d) { return { ok: r.ok, d: d, guardado: guardado }; });
        })
        .then(function (res) {
          if (inp.value.trim() !== tag) return;
          var d = res.d || {};
          if (!res.ok || d._offline) { sinSenal(tag); return; }
          if (!d.existe) { pintar(_noExisteHtml(tag, false)); avisar(tag, null); return; }
          pintar(_resumenHtml(d, res.guardado ? _hace(res.guardado) : ""));
          avisar(tag, d.baja ? null : d.potrero);
        })
        .catch(function () { if (inp.value.trim() === tag) sinSenal(tag); });
    }

    inp.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(buscar, 600);
    });
    inp.addEventListener("change", function () { clearTimeout(timer); buscar(); });
    inp.addEventListener("blur", function () { clearTimeout(timer); buscar(); });
    if (inp.value.trim()) buscar();
  }
