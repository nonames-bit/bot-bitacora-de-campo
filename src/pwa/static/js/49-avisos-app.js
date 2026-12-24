  /* ---------- Avisos de la app Android: Sistema → Avisos, solo OWNER ----------
     El dueño sube los dos archivos que da Firebase (google-services.json y
     la clave de la cuenta de servicio). Con eso la app Android recibe los
     avisos aunque esté cerrada. Rutas en src/pwa/rutas/app_android.py
     (/api/avisos-app) y envío en src/server/fcm_sender.py. */

  function htmlPasoAvisos(listo, texto) {
    return "<p class='cf-estado " + (listo ? "cf-ok" : "") + "'>" + icon(listo ? "check" : "clock", 14)
      + esc(texto) + (listo ? " · listo" : " · falta") + "</p>";
  }

  function htmlAvisosApp(d) {
    var h = "<h4 style='margin:0 0 6px;'>" + icon("bell", 16) + "Avisos de la app Android</h4>"
      + "<p class='aviso' style='margin:0 0 10px;'>Para que los avisos (chat, tareas, Por revisar, resumen de las 6:30) "
      + "lleguen a la app Android aunque esté cerrada, suba aquí los dos archivos que le da Firebase. "
      + "Puede subirlos en cualquier orden.</p>";
    h += htmlPasoAvisos(d.cliente, "1. Archivo google-services.json");
    h += htmlPasoAvisos(d.cuenta, "2. Clave de la cuenta de servicio (.json)");
    if (d.proyectos_distintos) {
      h += "<p class='cf-estado cf-error'>" + icon("alert", 14)
        + "Los dos archivos son de proyectos distintos de Firebase. Suba los dos del mismo proyecto.</p>";
    }
    if (d.configurado) {
      h += "<p class='cf-estado cf-ok'>" + icon("check", 14) + "<span>Activo (proyecto " + esc(d.proyecto) + "). "
        + Number(d.celulares || 0) + (Number(d.celulares) === 1 ? " celular registrado." : " celulares registrados.")
        + "</span></p>";
    } else if (!d.cliente && !d.cuenta) {
      h += "<p class='cf-estado'>" + icon("info", 14) + "<span>En Firebase, la app Android debe llamarse exactamente "
        + "<b>" + esc(d.paquete) + "</b>.</span></p>";
    }
    h += "<div class='cf-form'>"
      + "<label for='av-archivo'>Subir archivo de Firebase</label>"
      + "<input id='av-archivo' type='file' accept='.json,application/json'>"
      + "<small>Al escogerlo se sube solo. Se reconoce cuál de los dos es.</small>"
      + "</div>"
      + "<p id='av-resultado' class='cf-estado' hidden></p>";
    if (d.configurado) {
      h += "<p class='cf-estado'>" + icon("info", 14) + "<span>La prueba sale 20 segundos después de tocarla: "
        + "cierre la app y bloquee el celular para ver si llega con la app cerrada.</span></p>";
    }
    if (d.configurado) {
      h += "<div class='resp-acciones' style='margin-top:10px;'>"
        + "<button type='button' id='av-probar'>" + icon("send", 14) + "Enviarme un aviso de prueba</button>"
        + "<button type='button' class='btn-peligro' id='av-quitar'>" + icon("trash", 14) + "Quitar Firebase</button>"
        + "</div>";
    }
    return h;
  }

  function cargarAvisosApp() {
    var panel = document.getElementById("avisos-app-panel");
    if (!panel) return;
    fetch("/api/avisos-app").then(function (r) { return r.json(); }).then(function (d) {
      if (!d || !d.ok) throw new Error((d && d.error) || "Sin acceso");
      panel.innerHTML = htmlAvisosApp(d);
      bindAvisosApp(panel);
    }).catch(function (e) {
      panel.innerHTML = "<p class='aviso'>No se pudo cargar los avisos de la app: " + esc(e.message) + "</p>";
    });
  }

  function bindAvisosApp(panel) {
    var inp = panel.querySelector("#av-archivo");
    var out = panel.querySelector("#av-resultado");
    if (inp) inp.addEventListener("change", function () {
      var f = inp.files && inp.files[0];
      if (!f) return;
      var fd = new FormData();
      fd.append("archivo", f);
      inp.disabled = true;
      out.hidden = false;
      out.className = "cf-estado";
      out.innerHTML = icon("clock", 14) + "Subiendo y revisando el archivo…";
      fetch("/api/avisos-app/archivo", { method: "POST", body: fd })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (!d.ok) throw new Error(d.error || "No se pudo guardar el archivo.");
          mostrarToast(d.configurado ? "Listo. Abra la app Android en cada celular para que se registre."
            : (d.subido === "cuenta" ? "Clave guardada. Falta google-services.json." : "google-services.json guardado. Falta la clave."), "verde");
          cargarAvisosApp();
        }).catch(function (err) {
          out.className = "cf-estado cf-error";
          out.innerHTML = icon("alert", 14) + esc(err.message);
          inp.disabled = false;
          inp.value = "";
        });
    });
    var bProbar = panel.querySelector("#av-probar");
    if (bProbar) bProbar.addEventListener("click", function () {
      bProbar.disabled = true;
      fetch("/api/push/probar", { method: "POST" }).then(function (r) { return r.json(); }).then(function (d) {
        if (d && d.ok && d.programado) { avisoPruebaProgramada(bProbar, d.segundos); return; }
        if (d && d.ok) mostrarToast("Enviado a " + d.enviados + " celular(es). Debe llegar en segundos.", "verde");
        else mostrarToast((d && d.error) || "No se pudo enviar. Abra la app Android en su celular y pruebe otra vez.", "ambar");
        bProbar.disabled = false;
      }).catch(function () { mostrarToast("Sin conexión con el servidor.", "rojo"); bProbar.disabled = false; });
    });
    var bQuitar = panel.querySelector("#av-quitar");
    if (bQuitar) bQuitar.addEventListener("click", function () {
      if (!confirm("¿Quitar Firebase? La app Android deja de recibir avisos hasta que suba los archivos otra vez.")) return;
      fetch("/api/avisos-app", { method: "DELETE" }).then(function (r) { return r.json(); }).then(function (d) {
        if (!d.ok) throw new Error(d.error || "No se pudo quitar.");
        mostrarToast("Firebase quitado", "verde");
        cargarAvisosApp();
      }).catch(function (err) { mostrarToast(err.message, "rojo"); });
    });
  }

