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

  // Resumen completo (respuesta de /api/animal/<arete>/resumen).
  function _resumenHtml(r, guardadoEl) {
    var titulo = "<b class='ra-tag'>" + esc(r.tag) + (r.nombre ? " · " + esc(r.nombre) : "") + "</b>";
    if (r.baja) {
      var txtBaja = r.baja.estado === "MUERTO" ? "MURIÓ" : r.baja.estado;
      return "<div class='ra-linea ra-alerta'>" + icon("alertTriangle", 15)
        + "<span>" + titulo + " · <b>" + esc(txtBaja) + "</b>"
        + (r.baja.fecha ? " el " + esc(fechaCorta(r.baja.fecha)) : "")
        + ". Ya no está en el hato: revise el arete.</span></div>";
    }
    var cat = _categoriaCorta(r.categoria);
    var edad = _edadCorta(r.edad);
    var chips = "";
    if (r.fisio) chips += _chipResumen(r.fisio);
    else if (cat) chips += "<span class='chip gris'>" + esc(cat) + "</span>";
    if (r.repro) chips += _chipResumen(r.repro);
    if (r.en_retiro) chips += "<span class='chip rojo'>En retiro</span>";
    if (r.huerfana_de) chips += "<span class='chip ambar'>Huérfana</span>";

    var linea = "<button type='button' class='ra-linea' aria-expanded='false'>"
      + _fotoMini(r)
      + "<span class='ra-texto'>" + titulo
      + (edad ? " <span class='ra-suave'>· " + esc(edad) + "</span>" : "")
      + "<span class='ra-chips'>" + chips + "</span></span>"
      + "<span class='ra-flecha' aria-hidden='true'>▾</span>"
      + "</button>";

    var det = "";
    det += _filaDet("Sexo / raza", esc([_sexoCorto(r.sexo), r.raza].filter(Boolean).join(" · ")));
    det += _filaDet("Categoría", esc(cat));
    det += _filaDet("Edad", esc(r.edad || ""));
    if (r.fisio) det += _filaDet("Estado", esc(r.fisio.texto));
    if (r.repro) det += _filaDet("Reproducción", esc(r.repro.texto));
    det += _filaDet("Potrero", esc(r.potrero || "Sin potrero asignado"));
    if (r.ultimo_peso) det += _filaDet("Último peso", esc(r.ultimo_peso.kg + " kg") + (r.ultimo_peso.fecha ? " <span class='ra-suave'>(" + esc(fechaCorta(r.ultimo_peso.fecha)) + ")</span>" : ""));
    if (r.ultimo_parto) det += _filaDet("Último parto", esc(fechaCorta(r.ultimo_parto)));
    if (r.cria_al_pie) det += _filaDet("Cría al pie", esc(r.cria_al_pie));
    if (r.huerfana_de) det += _filaDet("Madre", esc(r.huerfana_de) + " (murió)");
    if (r.en_retiro) det += _filaDet("Retiro", "<span style='color:var(--color-rojo-txt);'>Tiene retiro de leche o carne vigente</span>");
    if (guardadoEl) det += "<div class='ra-suave' style='margin-top:4px;'>Sin señal: datos guardados " + esc(guardadoEl) + ".</div>";
    return linea + "<div class='ra-detalle' hidden>" + det + "</div>";
  }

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

    function sinSenal(tag) {
      _hatoBasico(function (m) {
        if (inp.value.trim() !== tag) return;
        var a = m && m[tag.toUpperCase()];
        if (a) pintar(_resumenBasicoHtml(a));
        else if (m) pintar(_noExisteHtml(tag, true));
        else pintar("");
      });
    }

    function buscar() {
      var tag = inp.value.trim();
      if (tag === ultimo) return;
      ultimo = tag;
      abierto = false;
      if (!tag) { pintar(""); return; }
      fetch("/api/animal/" + encodeURIComponent(tag) + "/resumen")
        .then(function (r) {
          var guardado = r.headers.get("X-SW-Stored-At");
          return r.json().then(function (d) { return { ok: r.ok, d: d, guardado: guardado }; });
        })
        .then(function (res) {
          if (inp.value.trim() !== tag) return;
          var d = res.d || {};
          if (!res.ok || d._offline) { sinSenal(tag); return; }
          if (!d.existe) { pintar(_noExisteHtml(tag, false)); return; }
          pintar(_resumenHtml(d, res.guardado ? _hace(res.guardado) : ""));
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
