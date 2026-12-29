  /* ---------- Vistas principales ---------- */
  function htmlClimaMm(opts) {
    var lluvia = Number(opts.lluvia_mm) || 0;
    var prob = opts.prob_lluvia_pct;
    var ahora = !!opts.esta_lloviendo || Number(opts.lluvia_actual_mm) > 0.1;
    var alerta = ahora ? "rojo" : (lluvia >= 8 ? "ambar" : "verde");
    var html = "<span class='chip " + alerta + "' style='font-size:11px;'>" + icon("droplet", 11) + esc(lluvia.toFixed(1)) + " mm</span>";
    if (ahora) html += "<span class='chip rojo' style='font-size:11px;'>Lloviendo ahora</span>";
    if (prob != null && prob !== "") {
      html += "<span style='font-size:11px; color:var(--texto-suave);'>" + esc(Math.round(prob)) + "% prob. del día</span>";
    }
    return html;
  }
  function renderResumenDiaTablero(d) {
    var clima = d.clima_hoy;
    var climaHtml;
    if (clima) {
      climaHtml = "<div style='display:flex; align-items:center; gap:6px; flex-wrap:wrap;'>"
        + "<b style='font-size:15px;'>" + esc(Math.round(clima.temp_max_c)) + "° / " + esc(clima.temp_min_c == null ? "—" : Math.round(clima.temp_min_c)) + "°</b>"
        + htmlClimaMm(clima)
        + "</div>";
    } else {
      climaHtml = "<span style='font-size:12.5px; color:var(--texto-suave);'>Sin pronóstico disponible.</span>";
    }

    return "<div style='display:flex; gap:12px; flex-wrap:wrap; margin:10px 0 16px;'>"
      + "<div class='card' style='flex:1; min-width:180px; padding:12px 14px;'>"
      + "<div style='font-size:11px; font-weight:700; color:var(--texto-suave); text-transform:uppercase; display:flex; align-items:center; gap:5px; margin-bottom:6px;'>" + icon("rain", 13) + "Clima hoy</div>"
      + climaHtml
      + "</div>"
      + "</div>";
  }
  function bindTablero() {
    mostrarBannerAvisos();
    var btnVerTodos = document.getElementById("btn-ver-todos-eventos-tablero");
    if (btnVerTodos) {
      btnVerTodos.addEventListener("click", function () {
        qa(".fila-evento-extra").forEach(function (tr) { tr.style.display = ""; });
        btnVerTodos.style.display = "none";
      });
    }
    bindBuscadorEventos();
  }
  // Buscador de eventos del Tablero: con tipo o texto pide al servidor
  // (/api/eventos/finca) de 50 en 50; sin filtros vuelve a la lista normal.
  function bindBuscadorEventos() {
    var selTipo = document.getElementById("eventos-buscar-tipo");
    var inpTexto = document.getElementById("eventos-buscar-texto");
    var cuerpo = document.getElementById("eventos-tablero-cuerpo");
    var cuenta = document.getElementById("eventos-tablero-cuenta");
    if (!selTipo || !inpTexto || !cuerpo) return;
    var cuerpoOriginal = cuerpo.innerHTML;
    var cuentaOriginal = cuenta ? cuenta.textContent : "";
    var POR_PAGINA = 50;
    var esOwner = window.__usuarioActual && (window.__usuarioActual.rol === "OWNER");
    var turno = 0;
    var temporizador = null;
    var cargados = [];

    function restaurar() {
      cuerpo.innerHTML = cuerpoOriginal;
      if (cuenta) cuenta.textContent = cuentaOriginal;
      var btn = document.getElementById("btn-ver-todos-eventos-tablero");
      if (btn) {
        btn.addEventListener("click", function () {
          qa(".fila-evento-extra").forEach(function (tr) { tr.style.display = ""; });
          btn.style.display = "none";
        });
      }
    }
    function pintar(hayMas) {
      var tipoTxt = selTipo.options[selTipo.selectedIndex] ? selTipo.options[selTipo.selectedIndex].text : "";
      if (!cargados.length) {
        cuerpo.innerHTML = vacio("No se encontraron eventos con esa búsqueda.");
        if (cuenta) cuenta.textContent = "0 encontrados";
        return;
      }
      var h = tablaEventosTablero(cargados, esOwner, null);
      if (hayMas) {
        h += "<button type='button' id='btn-eventos-ver-mas' class='tema-btn' style='margin-top:10px; font-size:12px; padding:6px 12px;'>Ver más eventos ↓</button>";
      }
      cuerpo.innerHTML = h;
      if (cuenta) cuenta.textContent = cargados.length + (hayMas ? "+" : "") + " · " + (selTipo.value ? tipoTxt : "encontrados");
      var btnMas = document.getElementById("btn-eventos-ver-mas");
      if (btnMas) {
        btnMas.addEventListener("click", function () {
          btnMas.disabled = true;
          btnMas.textContent = "Cargando…";
          buscar(cargados.length);
        });
      }
    }
    function buscar(offset) {
      var tipo = selTipo.value;
      var texto = inpTexto.value.trim();
      if (!tipo && !texto) { cargados = []; restaurar(); return; }
      var miTurno = ++turno;
      if (!offset) {
        cargados = [];
        cuerpo.innerHTML = "<div style='text-align:center; padding:18px; color:var(--texto-suave);'>Buscando eventos…</div>";
      }
      var url = "/api/eventos/finca?limite=" + POR_PAGINA + "&offset=" + (offset || 0)
        + (tipo ? "&tipo=" + encodeURIComponent(tipo) : "")
        + (texto ? "&q=" + encodeURIComponent(texto) : "");
      fetch(url, { credentials: "same-origin" })
        .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
        .then(function (d) {
          if (miTurno !== turno) return;
          cargados = cargados.concat(d.eventos || []);
          pintar(!!d.hay_mas);
        })
        .catch(function () {
          if (miTurno !== turno) return;
          cuerpo.innerHTML = "<div class='aviso' style='padding:12px;'>" + icon("alert", 14)
            + " No se pudo buscar. El buscador necesita señal; la lista de últimos eventos sí queda guardada.</div>";
        });
    }
    selTipo.addEventListener("change", function () { buscar(0); });
    inpTexto.addEventListener("input", function () {
      clearTimeout(temporizador);
      temporizador = setTimeout(function () { buscar(0); }, 350);
    });
  }
  // GPS de ronda (equivale al /aqui del bot): detecta el potrero donde
  // está parado y ofrece guardar la ronda. Sin mapa: funciona con
  // cualquier rol y con guantes (botones grandes). Vive en Registrar
  // desde que se quitó el Modo Campo.
  function localizarGPSRonda() {
    var box = document.getElementById("gps-ronda-box");
    if (!box) return;
    if (!navigator.geolocation) {
      box.innerHTML = "<div class='card gps-ronda'>" + icon("pin", 14) + "Este equipo no da ubicación GPS.</div>";
      return;
    }
    box.innerHTML = "<div class='card gps-ronda'>" + icon("pin", 14) + "Localizando… acepte el permiso de ubicación del navegador.</div>";
    try { if (navigator.vibrate) navigator.vibrate(15); } catch (eVib2) {}
    navigator.geolocation.getCurrentPosition(function (pos) {
      var lat = pos.coords.latitude;
      var lon = pos.coords.longitude;
      fetch("/api/gps/potrero", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ lat: lat, lon: lon })
      }).then(function (r) { return r.json(); }).then(function (d) {
        if (!d || !d.detectado) {
          box.innerHTML = "<div class='card gps-ronda'>" + icon("pin", 14) + "" + esc((d && d.mensaje) || "Ubicación fuera de los potreros.") + "</div>";
          // El aviso se quita solo para no dejar ocupado el espacio de arriba.
          var aviso = box.firstChild;
          setTimeout(function () { if (aviso && aviso.parentNode === box) box.innerHTML = ""; }, 6000);
          return;
        }
        var pot = d.potrero || {};
        box.innerHTML = "<div class='card gps-ronda' style='border-left:5px solid var(--verde-marca);'>"
          + "<div style='font-size:15px; font-weight:800;'>" + icon("pin", 16) + "Estás en " + esc(pot.nombre || pot.codigo || "potrero") + "</div>"
          + "<div style='font-size:13.5px; color:var(--texto-suave); margin:2px 0 10px;'>"
          + esc(d.total_animales || 0) + " animales aquí · " + esc(Number(lat).toFixed(5)) + ", " + esc(Number(lon).toFixed(5)) + "</div>"
          + "<button type='button' id='btn-gps-guardar-ronda' class='tema-btn' style='width:100%; padding:14px; font-size:15px; background:var(--verde-marca); color:#fff; font-weight:700; border:none;'>Guardar ronda aquí</button>"
          + "</div>";
        var btnG = document.getElementById("btn-gps-guardar-ronda");
        if (btnG) btnG.addEventListener("click", function () {
          btnG.disabled = true;
          btnG.textContent = "Guardando…";
          fetch("/api/gps/ronda", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ lat: lat, lon: lon, potrero_id: pot.id || null, potrero_nombre: pot.nombre || null, punto_control: "recorrido" })
          }).then(function (r2) { return r2.json(); }).then(function (ok) {
            if (ok && ok.ok) {
              mostrarToast("Ronda guardada en " + (pot.nombre || "campo"), "verde");
              try { if (navigator.vibrate) navigator.vibrate([30, 50, 30]); } catch (eVib3) {}
            } else {
              mostrarToast(((ok && ok.error) || "No se pudo guardar"), "rojo");
              btnG.disabled = false;
              btnG.textContent = "Guardar ronda aquí";
            }
          }).catch(function (err) {
            mostrarToast("Sin conexión: " + (err && err.message || err), "rojo");
            btnG.disabled = false;
            btnG.textContent = "Guardar ronda aquí";
          });
        });
      }).catch(function () {
        box.innerHTML = "<div class='card gps-ronda'>" + icon("pin", 14) + "Sin conexión: no se pudo detectar el potrero.</div>";
      });
    }, function () {
      box.innerHTML = "<div class='card gps-ronda'>" + icon("pin", 14) + "No se pudo obtener la ubicación. Revise el permiso de GPS del navegador.</div>";
    }, { enableHighAccuracy: true, timeout: 15000 });
  }

  function renderTareasAsignadasTablero(recs, recsComp) {
    recs = recs || [];
    recsComp = recsComp || [];
    var nPendientes = recs.length;
    var badgePend = nPendientes > 0
      ? "<span class='chip ambar' style='font-weight:700;'>" + nPendientes + " pendientes</span>"
      : "<span class='chip verde' style='font-weight:700;'>Al día</span>";

    var h = "<div class='card lt-card-tablero' style='padding:14px 16px; margin-bottom:14px; border-left:4px solid var(--verde-marca);'>"
      + "<div style='display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:10px;'>"
      + "<div style='display:flex; align-items:center; gap:8px; font-size:15px; font-weight:700; color:var(--texto);'>"
      + icon("pin", 17) + "Tareas Asignadas al Equipo " + badgePend
      + "</div>"
      + "<button type='button' class='btn-guardar-manga' id='btn-tablero-nueva-tarea' style='padding:6px 12px; font-size:12.5px; width:auto; display:inline-flex; align-items:center; gap:5px; cursor:pointer;'>"
      + icon("plus", 13) + "Asignar Tarea</button>"
      + "</div>";

    if (!nPendientes) {
      h += "<p class='aviso' style='margin:6px 0 10px; font-size:12.5px;'>" + icon("sparkles", 14) + "Sin tareas asignadas pendientes. Puedes asignar tareas entre el equipo (ej. Jaime a Sebas) con el botón de arriba.</p>";
    } else {
      h += "<div style='display:flex; flex-direction:column; gap:8px; margin-bottom:10px;'>";
      recs.forEach(function (rc) {
        var fh = esc(rc.fecha || "—") + (rc.hora ? " " + esc(rc.hora) : "");
        var objChip = "";
        if (rc.animal_tag) {
          objChip = "<a href='#' class='chip azul ficha-link' data-ir-ficha='" + esc(rc.animal_tag) + "' style='text-decoration:none; display:inline-flex; align-items:center; gap:4px; font-weight:700;'>" + icon("cow", 12) + esc(rc.animal_tag) + "</a> ";
        } else if (rc.potrero_nombre) {
          objChip = "<span class='chip azul'>" + icon("leaf", 12) + esc(rc.potrero_nombre) + "</span> ";
        }

        var deQuien = rc.creado_por_nombre ? ("De: <b>" + esc(rc.creado_por_nombre) + "</b> → ") : "";
        var paraQuien = rc.asignado_a ? ("Para: <b style='color:var(--verde-marca);'>" + esc(rc.asignado_a) + "</b>") : "Equipo";
        var asignacionChip = "<span class='chip verde' style='font-size:11.5px;'>" + icon("user", 12) + deQuien + paraQuien + "</span> ";
        var prioChip = (rc.prioridad === "URGENTE") ? ("<span class='chip rojo' style='font-size:11px; font-weight:700;'>" + icon("alertTriangle", 12) + "URGENTE</span> ") : "";

        var urgChip = "";
        if (rc.faltan_dias != null) {
          var clUrg = rc.faltan_dias <= 0 ? "rojo" : (rc.faltan_dias <= 2 ? "ambar" : "gris");
          var txtUrg = rc.faltan_dias < 0 ? ("Venció " + Math.abs(rc.faltan_dias) + "d") : (rc.faltan_dias === 0 ? "HOY" : ("En " + rc.faltan_dias + "d"));
          urgChip = "<span class='chip " + clUrg + "' style='font-size:11px; font-weight:700;'>" + txtUrg + "</span>";
        }

        h += "<div class='tarea-card " + (rc.prioridad === "URGENTE" ? "urgente" : "normal") + "' style='padding:10px 12px; border:1px solid var(--borde); border-radius:10px; background:var(--superficie); margin-bottom:2px;'>"
          + "<div style='display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:6px; margin-bottom:4px;'>"
          + "<div>" + objChip + asignacionChip + prioChip + urgChip + "</div>"
          + "<small style='color:var(--texto-suave); font-weight:600; font-size:11.5px;'>" + icon("calendar", 12) + fh + "</small>"
          + "</div>"
          + "<div style='font-size:14px; font-weight:700; color:var(--texto); margin:4px 0;'>" + esc(rc.mensaje || "—") + "</div>"
          + "<div style='display:flex; justify-content:flex-end; align-items:center; gap:8px; margin-top:6px;'>"
          + (window.__usuarioActual && window.__usuarioActual.rol === "OWNER" ? ("<button type='button' class='btn-eliminar-evento' data-accion='eliminar-evento' data-tipo='tarea' data-id='" + esc(rc.id) + "' data-desc='Tarea: " + esc(rc.mensaje || "") + "' title='Eliminar tarea (solo OWNER)' style='font-size:11px; padding:5px 8px; color:var(--color-rojo-txt); font-weight:600; display:inline-flex; align-items:center; gap:3px; background:none; border:none; cursor:pointer;'>" + icon("trash", 12) + "Eliminar</button>") : "")
          + "<button type='button' class='btn-guardar-manga btn-rec-completar' data-rec-id='" + esc(rc.id) + "' data-rec-msg='" + esc(rc.mensaje || "") + "' data-rec-asig='" + esc(rc.asignado_a || "") + "' data-rec-de='" + esc(rc.creado_por_nombre || "") + "' data-rec-tag='" + esc(rc.animal_tag || "") + "' style='font-size:12px; padding:6px 12px; width:auto; display:inline-flex; align-items:center; gap:5px; cursor:pointer;'>"
          + icon("check", 13) + "Completar / Acknowledge"
          + "</button>"
          + "</div>"
          + "</div>";
      });
      h += "</div>";
    }

    if (recsComp && recsComp.length) {
      h += "<details style='margin-top:10px; border-top:1px dashed var(--borde); padding-top:8px;'>"
        + "<summary style='font-size:12.5px; font-weight:700; color:var(--verde-marca); cursor:pointer; outline:none; display:inline-flex; align-items:center; gap:4px;'>"
        + icon("shieldCheck", 14) + "Ver tareas cumplidas recientemente (" + recsComp.length + ") con foto/soporte"
        + "</summary>"
        + "<div style='display:flex; flex-direction:column; gap:6px; margin-top:8px;'>";

      recsComp.forEach(function (rc) {
        var fechaComp = esc(rc.completado_en || rc.fecha || "—");
        var objChip = "";
        if (rc.animal_tag) {
          objChip = "<span class='chip azul' style='font-size:11px;'>" + icon("cow", 11) + esc(rc.animal_tag) + "</span> ";
        } else if (rc.potrero_nombre) {
          objChip = "<span class='chip azul' style='font-size:11px;'>" + icon("leaf", 11) + esc(rc.potrero_nombre) + "</span> ";
        }
        var quien = esc(rc.completado_por || rc.asignado_a || "Equipo");

        var fotoHtml = "";
        if (rc.foto_completado) {
          fotoHtml = "<div style='margin-top:6px;'><a href='/" + esc(rc.foto_completado) + "' target='_blank' style='display:inline-flex; align-items:center; gap:6px; font-size:12px; color:var(--verde-marca); text-decoration:none; font-weight:600;'>"
            + "<img src='/" + esc(rc.foto_completado) + "' alt='Comprobante' style='width:44px; height:44px; object-fit:cover; border-radius:6px; border:1px solid var(--borde);'>"
            + "<span>Ver foto soporte ↗</span></a></div>";
        }

        h += "<div style='padding:8px 12px; border:1px solid var(--borde); border-radius:8px; background:var(--superficie); font-size:12.5px; border-left:3px solid var(--verde-marca);'>"
          + "<div style='display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:4px;'>"
          + "<div>" + objChip + "<span class='chip verde' style='font-size:10.5px; font-weight:700;'>" + icon("check", 11) + "REALIZADA</span></div>"
          + "<small style='color:var(--texto-suave); font-size:11px;'>" + icon("clock", 12) + fechaComp + "</small>"
          + "</div>"
          + "<div style='font-weight:600; font-size:13px; margin:3px 0;'>" + esc(rc.mensaje || "—") + "</div>"
          + "<div style='font-size:11.5px; color:var(--texto-suave);'>" + icon("user", 12) + "Completada por: <b>" + quien + "</b></div>"
          + (rc.notas_completado ? ("<div style='font-size:11.5px; margin-top:3px; padding:4px 8px; background:var(--fondo); border-radius:4px; font-style:italic;'>" + icon("chat", 12) + esc(rc.notas_completado) + "</div>") : "")
          + fotoHtml
          + "</div>";
      });
      h += "</div></details>";
    }

    h += "</div>";
    return h;
  }

  function renderTablero(d) {
    window.__datosUltimoTablero = d;
    if (d && d.clima_hoy) {
      actualizarClimaHeader(d.clima_hoy);
    } else if (d && d.pronostico && d.pronostico.dias && d.pronostico.dias.length) {
      actualizarClimaHeader(d.pronostico.dias[0]);
    } else {
      actualizarClimaHeader();
    }
    var pot = d.potrero_filtro ? " — potrero: <b>" + esc(d.potrero_filtro) + "</b>" : "";
    var pdfBtn = botonDescargar("general");
    // Sin botón "Buscar": la lupita flotante abre el mismo buscador
    // con arete Y potrero, para no duplicar controles en el celular.
    var h = "<div class='tablero-head-barra' style='display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:12px;'>"
      + "<h3 style='margin:0; display:flex; align-items:center; gap:8px; font-size:18px;'>" + icon("grid") + "Tablero finca" + pot + "</h3>"
      + "<div style='display:flex; gap:6px; align-items:center;'>" + pdfBtn + "</div>"
      + "</div>";
    // KPIs tocables: llevan a la vista (y a la lista de trabajo) de cada dato.
    function kpiLink(html, vista, lt, sec) { return kpiIr(html, { vista: vista, lt: lt, sec: sec }); }
    h += "<div class='kpis'>"
      + kpiLink(kpi(d.activos, "Activos"), "inventario", null, "Estructura del hato")
      + kpiLink(kpi(d.hembras, "Hembras"), "inventario", null, "Estructura del hato")
      + kpiLink(kpi(d.machos, "Machos"), "inventario", null, "Estructura del hato")
      + kpiLink(kpi(d.partos_7d, "Partos (7 días)", d.partos_7d > 0 ? "alerta" : ""), "repro", "partos")
      + kpiLink(kpi(d.celos_7d, "Celos (7 días)"), "repro", "celos") + kpiLink(kpi(d.servicios_7d, "Servicios (7 días)"), "repro", "palpar")
      + kpiLink(kpi(d.retiros_activos, "En retiro", d.retiros_activos > 0 ? "alerta" : ""), "sanidad", "tratamientos") + "</div>";
    h += erroresHtml(d);
    h += renderTareasHoy(d.tareas_conteos, d.datos_revisar_n);
    h += renderTareasAsignadasTablero(d.tareas_asignadas, d.tareas_realizadas_hoy);
    h += renderResumenDiaTablero(d);
    h += grafico("evolucion", "Evolución del rebaño");

    // Últimos Eventos de la Finca (Partos, Muertes, Ventas, Traslados, Pesajes...)
    // Los 8 más recientes por defecto; "Ver los N eventos" despliega los 50
    // que trae el tablero, y el buscador (tipo + texto) consulta al servidor
    // con "Ver más" para ir más atrás.
    var eventos = d.eventos_recientes || [];
    var LIMITE_EVENTOS_TABLERO = 8;
    var hayMasEventos = eventos.length > LIMITE_EVENTOS_TABLERO;
    var esOwnerTab = window.__usuarioActual && (window.__usuarioActual.rol === "OWNER");
    h += "<div class='card' id='card-eventos-tablero' style='padding:16px; margin-top:16px; margin-bottom:16px;'>"
      + "<div style='display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:8px; margin-bottom:6px;'>"
      + "<h4 style='margin:0; display:flex; align-items:center; gap:6px;'>" + icon("calendar", 17) + "Últimos eventos</h4>"
      + "<span class='meta' id='eventos-tablero-cuenta' style='font-size:12px; font-weight:600;'>" + eventos.length + " eventos recientes</span>"
      + "</div>"
      + "<p class='aviso' style='margin:4px 0 12px 0; font-size:12.5px;'>Lo último que se registró en la finca. Toque un arete para abrir su ficha.</p>"
      + htmlBuscadorEventos();

    h += "<div id='eventos-tablero-cuerpo'>";
    if (!eventos.length) {
      h += vacio("No hay eventos recientes registrados.");
    } else {
      h += tablaEventosTablero(eventos, esOwnerTab, LIMITE_EVENTOS_TABLERO);
      if (hayMasEventos) {
        h += "<button type='button' id='btn-ver-todos-eventos-tablero' class='tema-btn' style='margin-top:10px; font-size:12px; padding:6px 12px;'>"
          + "Ver los " + eventos.length + " eventos →</button>";
      }
    }
    h += "</div></div>";
    return h;
  }

  // Tipos del buscador de eventos (claves de GRUPOS_EVENTOS en el servidor).
  var TIPOS_EVENTOS_BUSCADOR = [
    ["", "Todos los eventos"], ["PARTO", "Partos"], ["VENTA", "Ventas"], ["MUERTE", "Muertes"],
    ["PERDIDA", "Abortos y pérdidas"], ["TRASLADO", "Traslados"], ["SERVICIO", "Servicios / IA"],
    ["PALPACION", "Palpaciones"], ["CELO", "Celos"],
    ["TRATAMIENTO", "Tratamientos"], ["PESAJE", "Pesajes"], ["DESTETE", "Destetes"],
    ["SECADO", "Secados"], ["COMPRA", "Compras"], ["DESCARTE", "Descartes"], ["ORDENO", "Pausas de ordeño"]
  ];
  function htmlBuscadorEventos() {
    var opts = TIPOS_EVENTOS_BUSCADOR.map(function (t) {
      return "<option value='" + t[0] + "'>" + esc(t[1]) + "</option>";
    }).join("");
    return "<div class='buscador-eventos' style='display:flex; gap:8px; flex-wrap:wrap; margin-bottom:10px;'>"
      + "<select id='eventos-buscar-tipo' aria-label='Tipo de evento' style='flex:1 1 150px; min-width:0; min-height:40px;'>" + opts + "</select>"
      + "<input id='eventos-buscar-texto' type='search' inputmode='search' autocomplete='off' placeholder='Arete, nombre o detalle' aria-label='Buscar evento' style='flex:2 1 170px; min-width:0; min-height:40px;'>"
      + "</div>";
  }
  function tablaEventosTablero(eventos, esOwner, limiteVisible) {
    var h = "<div class='tabla-scroll tabla-eventos'><table class='tabla-eventos' id='tabla-eventos-tablero'>"
      + "<tr>"
      + "<th>Evento</th>"
      + "<th>Fecha</th>"
      + "<th>Animal</th>"
      + "<th>Detalle</th>"
      + (esOwner ? "<th style='width:36px; text-align:center;'></th>" : "")
      + "</tr>";
    eventos.forEach(function (ev, idxEv) {
      h += filaEventoTablero(ev, esOwner, limiteVisible != null && idxEv >= limiteVisible);
    });
    return h + "</table></div>";
  }
  function filaLoteTraslado(ev, esOwner, filaOculta, chipHtml) {
    var n = parseInt(String(ev.detalle_label).slice(5), 10) || 0;
    var aretes = String(ev.detalle_tag || "").split(" ").filter(Boolean).sort(function (a, b) {
      return a.localeCompare(b, "es", { numeric: true });
    });
    var lista = aretes.map(function (t) {
      return "<a href='#' class='ficha-link chip gris' data-ir-ficha=\"" + esc(t) + "\" style='font-size:12px; padding:3px 8px; font-weight:700; text-decoration:none;'>" + esc(t) + "</a>";
    }).join("");
    var animalHtml = "<div style='display:flex; align-items:center; gap:5px; font-size:13.5px; font-weight:bold;'>" + icon("cow", 15) + "<span>" + n + " animales</span></div>"
      + "<details class='lote-aretes' style='margin-top:4px;'><summary style='cursor:pointer; font-size:12.5px; color:var(--acento, inherit); font-weight:600; padding:4px 0;'>Ver los aretes</summary>"
      + "<div style='display:flex; flex-wrap:wrap; gap:5px; margin-top:6px;'>" + lista + "</div></details>";
    var descHtml = "<b>" + esc(ev.descripcion || "") + "</b>";
    if (ev.notas && String(ev.notas).trim()) {
      descHtml += "<div style='font-size:11.5px; color:var(--texto-suave); margin-top:2px;'>" + esc(ev.notas) + "</div>";
    }
    var btnBorrar = (esOwner && ev.id)
      ? ("<td style='text-align:center;'>" + renderBtnEliminar("traslado_lote", ev.id, "Traslado de " + n + " animales: " + (ev.descripcion || "") + " (" + fechaCorta(ev.fecha) + "). Cada animal vuelve a su potrero anterior") + "</td>")
      : (esOwner ? "<td></td>" : "");
    return "<tr" + (filaOculta ? " class='fila-evento-extra' style='display:none'" : "") + ">"
      + "<td data-label='Evento'>" + chipHtml + "</td>"
      + "<td data-label='Fecha'><b style='font-family:var(--font-mono); font-size:12px;'>" + esc(fechaCorta(ev.fecha)) + "</b></td>"
      + "<td data-label='Animal'>" + animalHtml + "</td>"
      + "<td data-label='Detalle'>" + descHtml + "</td>"
      + btnBorrar
      + "</tr>";
  }
  function filaEventoTablero(ev, esOwner, filaOculta) {
    var tipo = String(ev.tipo || "").toUpperCase();
    // Traslado de lote: el servidor junta en un renglón los animales que se
    // movieron juntos (mismo día, mismo origen y destino, misma persona).
    var esLote = tipo === "TRASLADO" && String(ev.detalle_label || "").indexOf("LOTE:") === 0;
    var chipHtml = "";
    if (tipo === "PARTO") {
      chipHtml = "<span class='chip verde' style='font-weight:700;'>" + icon("cowCalf", 13) + " Parto</span>";
    } else if (tipo === "GEMELAR") {
      chipHtml = "<span class='chip verde' style='font-weight:700;'>" + icon("cowCalf", 13) + " Gemelar</span>";
    } else if (tipo === "ABORTO") {
      chipHtml = "<span class='chip rojo' style='font-weight:700;'>" + icon("alert", 13) + " Aborto</span>";
    } else if (tipo === "REABSORCION" || tipo === "MOMIFICACION" || tipo === "MACERACION" || tipo === "MUERTE_FETAL") {
      chipHtml = "<span class='chip rojo' style='font-weight:700;'>" + icon("alert", 13) + " " + esc(tipo.replace("_", " ")) + "</span>";
    } else if (tipo === "MUERTE") {
      chipHtml = "<span class='chip rojo' style='font-weight:700;'>" + icon("skull", 13) + " Muerte</span>";
    } else if (tipo === "VENTA" || tipo === "DESCARTE" || tipo === "COMPRA") {
      chipHtml = "<span class='chip ambar' style='font-weight:700;'>" + icon("truck", 13) + " " + esc(tipo) + "</span>";
    } else if (tipo === "TRASLADO") {
      chipHtml = "<span class='chip azul' style='font-weight:700;'>" + icon("grass", 13) + (esLote ? " Traslado de lote" : " Traslado") + "</span>";
    } else if (tipo === "DESTETE") {
      chipHtml = "<span class='chip verde' style='font-weight:700;'>" + icon("destete", 13) + " Destete</span>";
    } else if (tipo === "SECADO") {
      chipHtml = "<span class='chip azul' style='font-weight:700;'>" + icon("secado", 13) + " Secado</span>";
    } else if (tipo === "PAUSA_ORDENO") {
      chipHtml = "<span class='chip ambar' style='font-weight:700;'>" + icon("milk", 13) + " Pausa ordeño</span>";
    } else if (tipo === "REANUDAR_ORDENO") {
      chipHtml = "<span class='chip verde' style='font-weight:700;'>" + icon("milk", 13) + " Reanudó ordeño</span>";
    } else if (tipo === "PESAJE") {
      chipHtml = "<span class='chip gris' style='font-weight:700;'>" + icon("scale", 13) + " Pesaje</span>";
    } else if (tipo === "TRATAMIENTO") {
      chipHtml = "<span class='chip rojo' style='font-weight:700;'>" + icon("pill", 13) + " Tratamiento</span>";
    } else if (tipo === "DIAGNOSTICO") {
      var prenada = String(ev.descripcion || "").toUpperCase().indexOf("PREÑADA") === 0;
      chipHtml = "<span class='chip " + (prenada ? "verde" : "ambar") + "' style='font-weight:700;'>" + icon("stethoscope", 13) + " Palpación</span>";
    } else if (tipo === "CELO") {
      chipHtml = "<span class='chip ambar' style='font-weight:700;'>" + icon("flame", 13) + " Celo</span>";
    } else if (tipo === "SERVICIO") {
      var descUpper = (ev.descripcion || "").toUpperCase();
      var esMonta = descUpper.indexOf("MONTA") >= 0 || descUpper.indexOf("MN") === 0 || descUpper.indexOf("TORO") >= 0;
      var esIATF = descUpper.indexOf("IATF") >= 0;
      if (esMonta) {
        chipHtml = "<span class='chip ambar' style='font-weight:700;'>" + icon("bull", 13) + " Monta Natural</span>";
      } else if (esIATF) {
        chipHtml = "<span class='chip verde' style='font-weight:700;'>" + icon("sperm", 13) + " IATF</span>";
      } else {
        chipHtml = "<span class='chip verde' style='font-weight:700;'>" + icon("sperm", 13) + " Inseminación</span>";
      }
    } else {
      chipHtml = "<span class='chip gris'>" + esc(tipo) + "</span>";
    }

    if (esLote) return filaLoteTraslado(ev, esOwner, filaOculta, chipHtml);

    var nomHtml = ev.nombre ? (" <small style='color:var(--texto-suave); font-weight:normal;'>(" + esc(ev.nombre) + ")</small>") : "";
    var esCria = (ev.detalle_label === "Madre");
    var iconoAnimal = esCria ? icon("calf", 15) : icon("cow", 15);
    var linkAnimal = "<a href='#' class='ficha-link' data-ir-ficha=\"" + esc(ev.tag) + "\" style='font-size:13.5px; font-weight:bold; display:inline-flex; align-items:center; gap:5px; text-decoration:none;'>" + iconoAnimal + "<span>" + esc(ev.tag) + "</span></a>" + nomHtml;

    var detalleExtra = "";
    if (ev.detalle_tag) {
      var labelDetalle = ev.detalle_label || "Cría";
      var icoDetalle = (labelDetalle.toLowerCase().indexOf("madre") >= 0) ? icon("cow", 13) : icon("calf", 13);
      detalleExtra = "<div style='margin-top:4px;'><small style='color:var(--texto-suave); margin-right:4px;'>" + esc(labelDetalle) + ":</small><a href='#' class='ficha-link chip verde' data-ir-ficha=\"" + esc(ev.detalle_tag) + "\" style='font-size:11.5px; padding:2px 7px; font-weight:bold; text-decoration:none; display:inline-flex; align-items:center; gap:4px;'>" + icoDetalle + "<span>" + esc(ev.detalle_tag) + "</span></a></div>";
    }

    var descHtml = "<b>" + esc(ev.descripcion || "") + "</b>";
    if (ev.notas && String(ev.notas).trim() && String(ev.notas).trim() !== String(ev.descripcion).trim()) {
      descHtml += "<div style='font-size:11.5px; color:var(--texto-suave); margin-top:2px;'>" + esc(ev.notas) + "</div>";
    }

    var btnBorrarTab = (esOwner && ev.id)
      ? ("<td style='text-align:center;'>" + renderBtnEliminar(tipo.toLowerCase(), ev.id, ev.tipo + " - " + ev.tag + " (" + fechaCorta(ev.fecha) + ")") + "</td>")
      : (esOwner ? "<td></td>" : "");

    return "<tr" + (filaOculta ? " class='fila-evento-extra' style='display:none'" : "") + ">"
      + "<td data-label='Evento'>" + chipHtml + "</td>"
      + "<td data-label='Fecha'><b style='font-family:var(--font-mono); font-size:12px;'>" + esc(fechaCorta(ev.fecha)) + "</b></td>"
      + "<td data-label='Animal'>" + linkAnimal + detalleExtra + "</td>"
      + "<td data-label='Detalle'>" + descHtml + "</td>"
      + btnBorrarTab
      + "</tr>";
  }
  function enlaceFicha(tag, opts) {
    var t = esc(tag);
    var chip = (opts && opts.chip) ? (" chip " + opts.chip) : "";
    return "<a href='#' class='ficha-link" + chip + "' data-ir-ficha='" + t + "' style='font-weight:700; text-decoration:none;'>" + t + "</a>";
  }
