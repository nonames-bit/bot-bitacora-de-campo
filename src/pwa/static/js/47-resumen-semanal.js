  /* ---------- Resumen de la semana (Más → Resumen de la semana) ----------
     Lo urgente 🔴, lo de la semana 🟡 y lo que va bien 🟢. Lo arma
     /api/resumen-semanal (src/agentes/resumen_semanal.py) con las listas de
     trabajo y los indicadores de la app, sin IA salvo que el dueño la
     prenda. Es también el destino del aviso de los lunes (/?v=resumen).
     Solo OWNER y ADMIN. Cada arete abre la ficha del animal. */
  function rsFecha(iso) {
    var p = String(iso || "").split("-");
    return p.length === 3 ? p[2] + "/" + p[1] : esc(iso);
  }

  function rsItem(x) {
    var tags = x.tags || [];
    var h = "<li><div class='rs-texto'>" + esc(x.texto) + "</div>";
    if (x.area) h += "<small class='rs-area'>" + esc(x.area) + "</small>";
    if (tags.length) {
      h += "<div class='rs-tags'>" + tags.map(function (t) {
        return "<button type='button' class='rs-tag' data-tag='" + esc(t) + "'>" + esc(t) + "</button>";
      }).join("");
      if (x.total && x.total > tags.length) h += "<small>y " + (x.total - tags.length) + " más</small>";
      h += "</div>";
    }
    return h + "</li>";
  }

  function rsSeccion(clase, emoji, titulo, items, vacio) {
    var h = "<div class='card rs-seccion " + clase + "'><div class='rs-tit'>" + emoji + " " + esc(titulo)
      + " <span class='chip'>" + items.length + "</span></div>";
    if (!items.length) return h + "<p class='rs-vacio'>" + esc(vacio) + "</p></div>";
    return h + "<ul>" + items.join("") + "</ul></div>";
  }

  function renderResumenSemanal(d) {
    var h = "<h3>" + icon("clipboard", 20) + "Resumen de la semana</h3>";
    if (d && d.error) return h + "<p class='aviso'>" + esc(d.error) + "</p>";
    h += "<p class='aviso'>Del " + rsFecha(d.desde) + " al " + rsFecha(d.hoy) + ". "
      + (d.con_ia ? "Preparado con IA a partir de las listas de la app." : "Sale de las listas de trabajo y los indicadores de la app.")
      + " Toque un arete para abrir la ficha.</p>";
    if (d.registrado && d.registrado.length) {
      h += "<div class='card rs-registrado'><b>Se anotó esta semana:</b> " + esc(d.registrado.join(" · ")) + "</div>";
    }
    h += rsSeccion("rs-rojo", "🔴", "Urgente", (d.urgente || []).map(rsItem), "Nada urgente esta semana.");
    h += rsSeccion("rs-ambar", "🟡", "Para esta semana", (d.semana || []).map(rsItem), "Nada pendiente para la semana.");
    h += rsSeccion("rs-verde", "🟢", "Va bien", (d.bien || []).map(function (b) {
      return "<li><div class='rs-texto'>" + esc(b) + "</div></li>";
    }), "Todavía no hay datos suficientes para decir qué va bien.");
    var err = Object.keys(d.errores || {});
    if (err.length) h += "<p class='aviso'>No se pudo revisar todo (" + esc(err.join(", ")) + "). El resto está al día.</p>";
    h += "<button type='button' class='tema-btn rs-actualizar'>" + icon("refresh", 16) + "<span>Actualizar</span></button>";
    return h;
  }

  function cargarResumenSemanal(vista, nuevo) {
    skeleton(vista, "resumen");
    fetchJSON("/api/resumen-semanal" + (nuevo ? "?nuevo=1" : ""), function (d) {
      if (!vista) return;
      montarVista(vista, renderResumenSemanal(d), true);
      bindResumenSemanal(vista);
    }, vista);
  }

  function bindResumenSemanal(vista) {
    qa(".rs-tag").forEach(function (b) {
      b.addEventListener("click", function () {
        var tag = b.getAttribute("data-tag");
        if (tag) abrirFichaDesdeTag(tag);
      });
    });
    var act = q(".rs-actualizar");
    if (act) act.addEventListener("click", function () { cargarResumenSemanal(vista, true); });
  }

