  /* ===== Quién palpó / quién inseminó, en la ficha =====
     Cada diagnóstico muestra quién lo hizo y cada servicio quién inseminó.
     Los registros viejos no lo tienen: el dueño o un administrador puede
     anotarlo ahí mismo con "Anotar" (o corregirlo tocando el nombre). */

  function puedeAnotarTecnico() {
    var rol = window.__usuarioActual && window.__usuarioActual.rol;
    return rol === "OWNER" || rol === "ADMIN";
  }

  function celdaTecnico(tipo, r, nombre) {
    r = r || {};
    var monta = tipo === "servicio" && /MONTA|^MN$/i.test(String(r.tipo_servicio || ""));
    if (monta && !nombre) return "—";
    var puede = puedeAnotarTecnico() && r.id;
    var attrs = " data-accion-tecnico='" + esc(tipo) + "' data-id='" + esc(r.id) + "' data-nombre='" + esc(nombre || "") + "'";
    if (nombre) {
      if (!puede) return "<b>" + esc(nombre) + "</b>";
      return "<button type='button' class='btn-tecnico con-nombre'" + attrs + " title='Corregir'>" + esc(nombre) + "</button>";
    }
    if (!puede) return "<span style='color:var(--texto-suave);'>Sin anotar</span>";
    return "<button type='button' class='btn-tecnico'" + attrs + ">" + icon("plus", 12) + "Anotar</button>";
  }

  function abrirEditorTecnico(btn) {
    var tipo = btn.getAttribute("data-accion-tecnico");
    var id = btn.getAttribute("data-id");
    var celda = btn.parentNode;
    var lista = tipo === "servicio" ? "dl-inseminadores-ficha" : "dl-responsables";
    var nombres = tipo === "servicio"
      ? (window.__evaluacionInseminadores || []).map(function (x) { return x.inseminador; })
      : (window.__responsablesSugeridos || []);
    var dl = tipo === "servicio" ? "<datalist id='dl-inseminadores-ficha'>" + nombres.map(function (n) {
      return "<option value='" + esc(n) + "'>";
    }).join("") + "</datalist>" : "";
    var original = celda.innerHTML;
    celda.innerHTML = "<form class='form-tecnico'>" + dl
      + "<input list='" + lista + "' value='" + esc(btn.getAttribute("data-nombre") || "") + "' placeholder='" + (tipo === "servicio" ? "¿Quién inseminó?" : "¿Quién palpó?") + "' enterkeyhint='done' required>"
      + "<button type='submit' class='tema-btn'>Guardar</button>"
      + "<button type='button' class='tema-btn btn-cancelar-tecnico'>Cancelar</button></form>";
    var form = celda.querySelector("form");
    var input = form.querySelector("input");
    input.focus();
    form.querySelector(".btn-cancelar-tecnico").addEventListener("click", function () { celda.innerHTML = original; });
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var nombre = input.value.trim();
      if (!nombre) return;
      if (!navigator.onLine) { mostrarToast("Esto necesita señal. Inténtelo cuando tenga internet.", "ambar"); return; }
      fetch("/api/tecnico-evento", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tipo: tipo, id: parseInt(id, 10), nombre: nombre })
      })
        .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
        .then(function (res) {
          if (!res.ok || !res.d.ok) { mostrarToast((res.d && res.d.error) || "No se pudo guardar.", "rojo"); return; }
          celda.innerHTML = celdaTecnico(tipo, { id: id }, res.d.nombre);
          mostrarToast("Guardado", "verde");
          var cache = window.__ultimaFicha && (tipo === "servicio" ? window.__ultimaFicha.servicios : window.__ultimaFicha.diagnosticos);
          (cache || []).forEach(function (x) {
            if (String(x.id) === String(id)) x[tipo === "servicio" ? "inseminador" : "responsable"] = res.d.nombre;
          });
        })
        .catch(function () { mostrarToast("Sin conexión. No se guardó.", "rojo"); });
    });
  }

  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-accion-tecnico]");
    if (!btn) return;
    e.preventDefault();
    abrirEditorTecnico(btn);
  });

