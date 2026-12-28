  /* ---------- Cola Offline con IndexedDB (ja_bitacora_offline) ---------- */
  function abrirDB() {
    return new Promise(function (resolve, reject) {
      if (!window.indexedDB) return reject(new Error("IndexedDB no soportado"));
      var req = window.indexedDB.open("ja_bitacora_offline", 1);
      req.onupgradeneeded = function (e) {
        var db = e.target.result;
        if (!db.objectStoreNames.contains("outbox")) {
          db.createObjectStore("outbox", { keyPath: "id", autoIncrement: true });
        }
      };
      req.onsuccess = function (e) { resolve(e.target.result); };
      req.onerror = function (e) { reject(e.target.error); };
    });
  }

  function nuevoIdLocal() {
    return "loc_" + Date.now() + "_" + Math.random().toString(36).substr(2, 6);
  }

  // fetch con tiempo máximo: con señal débil una petición puede quedarse
  // colgada minutos. Pasado el tiempo se rechaza y el registro va a la cola
  // (el servidor descarta duplicados por id_local, así que si sí alcanzó a
  // llegar no se guarda dos veces).
  function fetchConLimite(url, opciones, ms) {
    opciones = opciones || {};
    var ctrl = window.AbortController ? new AbortController() : null;
    if (ctrl) opciones.signal = ctrl.signal;
    return new Promise(function (resolve, reject) {
      var reloj = setTimeout(function () {
        if (ctrl) { try { ctrl.abort(); } catch (e) { /* noop */ } }
        reject(new Error("La señal está muy débil (sin respuesta)."));
      }, ms || 15000);
      fetch(url, opciones).then(function (r) { clearTimeout(reloj); resolve(r); },
        function (err) { clearTimeout(reloj); reject(err); });
    });
  }

  // idLocal: el mismo con que ya se intentó enviar directo (si se intentó).
  function encolarOffline(tipo, payload, fecha, idLocal) {
    return abrirDB().then(function (db) {
      return new Promise(function (resolve, reject) {
        var tx = db.transaction("outbox", "readwrite");
        var store = tx.objectStore("outbox");
        var ev = {
          tipo: tipo,
          payload: payload || {},
          fecha: fecha || new Date().toISOString().slice(0, 10),
          id_local: idLocal || nuevoIdLocal(),
          creado_en: new Date().toISOString()
        };
        var req = store.add(ev);
        req.onsuccess = function () {
          resolve(ev);
          actualizarContadorSync();
        };
        req.onerror = function (e) { reject(e.target.error); };
      });
    }).catch(function (err) {
      console.warn("Fallo encolar offline:", err);
    });
  }

  // Acciones que no van por /api/sync (mover un potrero completo, completar
  // una tarea asignada): se guardan tal cual y al volver la señal se envían
  // a su misma dirección. "desc" es lo que se le muestra a la persona.
  function encolarPeticion(url, cuerpo, desc) {
    return encolarOffline("__post", { url: url, cuerpo: cuerpo || {}, desc: desc || "" });
  }

  function obtenerColaOffline() {
    return abrirDB().then(function (db) {
      return new Promise(function (resolve, reject) {
        var tx = db.transaction("outbox", "readonly");
        var store = tx.objectStore("outbox");
        var req = store.getAll();
        req.onsuccess = function () { resolve(req.result || []); };
        req.onerror = function (e) { reject(e.target.error); };
      });
    }).catch(function () { return []; });
  }

  function eliminarDeColaOffline(ids) {
    if (!ids || !ids.length) return Promise.resolve();
    return abrirDB().then(function (db) {
      return new Promise(function (resolve, reject) {
        var tx = db.transaction("outbox", "readwrite");
        var store = tx.objectStore("outbox");
        ids.forEach(function (id) { store.delete(id); });
        tx.oncomplete = function () {
          resolve();
          actualizarContadorSync();
        };
        tx.onerror = function (e) { reject(e.target.error); };
      });
    });
  }

  function actualizarContadorSync() {
    obtenerColaOffline().then(function (lista) {
      var badge = document.getElementById("sync-count");
      var n = lista.length;
      if (badge) {
        if (n > 0) {
          badge.textContent = n > 99 ? "99+" : String(n);
          badge.style.display = "";
          badge.classList.add("on");
        } else {
          badge.textContent = "0";
          badge.style.display = "none";
          badge.classList.remove("on");
        }
      }
      actualizarMenuEstadoSync(n);
    });
  }

  // Envío de la cola: de a pocos (máx. 10 registros o ~1,5 MB por envío,
  // porque las fotos pesan) para que con señal débil no se caiga todo el
  // paquete. Lo que el servidor confirma sale de la cola; si la red falla,
  // se para y se reintenta en el siguiente minuto.
  var _sincronizando = false;
  var LOTE_MAX = 10, LOTE_BYTES = 1500000;

  function _lotesSync(eventos) {
    var lotes = [], actual = [], bytes = 0;
    eventos.forEach(function (ev) {
      var tam = 0;
      try { tam = JSON.stringify(ev).length; } catch (e) { tam = 0; }
      if (actual.length && (actual.length >= LOTE_MAX || bytes + tam > LOTE_BYTES)) {
        lotes.push(actual); actual = []; bytes = 0;
      }
      actual.push(ev); bytes += tam;
    });
    if (actual.length) lotes.push(actual);
    return lotes;
  }

  function _enviarLote(lote, total) {
    return fetchConLimite("/api/sync", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ eventos: lote })
    }, 60000).then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    }).then(function (res) {
      // Solo se borran de la cola local los eventos que el servidor
      // confirmó explícitamente (ids_ok, correlacionado por id_local) --
      // antes se borraba TODA la cola con un simple HTTP 200, aunque un
      // evento individual hubiera fallado (ej. tag inexistente): ese
      // evento desaparecía de la cola sin haberse guardado, una pérdida
      // de datos de campo silenciosa (peor aún en la sincronización
      // automática en segundo plano, sin aviso visible).
      var okSet = {};
      (res.ids_ok || []).forEach(function (idl) { okSet[idl] = true; });
      var idsBorrar = lote.filter(function (x) { return okSet[x.id_local]; }).map(function (x) { return x.id; });
      total.procesados += res.procesados || 0;
      total.en_revision += res.en_revision || 0;
      total.pendientes += lote.length - idsBorrar.length;
      (res.errores || []).forEach(function (e) { total.errores.push(e); });
      return eliminarDeColaOffline(idsBorrar);
    });
  }

  // Una acción guardada con encolarPeticion. 2xx: hecha. 4xx (la tarea ya
  // estaba hecha, el potrero no existe...): reintentar no la arregla, sale
  // de la cola con el aviso. 401 (sesión vencida), 429 y 5xx: se reintenta.
  function _enviarPeticion(item, total) {
    var p = item.payload || {};
    return fetchConLimite(p.url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(p.cuerpo || {})
    }, 60000).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (b) {
        if (r.status === 401 || r.status === 429 || r.status >= 500) {
          total.pendientes++;
          return;
        }
        if (r.ok && b.ok !== false) {
          total.procesados++;
          if (b.en_revision) total.en_revision++;
        } else {
          total.errores.push((p.desc ? p.desc + ": " : "") + (b.error || ("no se pudo (HTTP " + r.status + ")")));
        }
        return eliminarDeColaOffline([item.id]);
      });
    });
  }

  function sincronizarColaOffline(mostrarAviso) {
    if (_sincronizando) {
      if (mostrarAviso) mostrarToast("Ya se están enviando los pendientes…", "ambar");
      return;
    }
    obtenerColaOffline().then(function (lista) {
      if (!lista || !lista.length) {
        if (mostrarAviso) alert("No hay eventos pendientes por sincronizar en la cola local.");
        return;
      }
      if (navigator.onLine === false) {
        if (mostrarAviso) alert("Sin conexión a internet. Los " + lista.length + " eventos se sincronizarán al recuperar la señal.");
        return;
      }
      _sincronizando = true;
      var btnSync = document.getElementById("btn-sync");
      if (btnSync) btnSync.classList.add("girando");
      var menuBtnSync = document.getElementById("menu-btn-sync");
      if (menuBtnSync) menuBtnSync.classList.add("girando");

      var eventos = lista.filter(function (x) { return x.tipo !== "__post"; });
      var peticiones = lista.filter(function (x) { return x.tipo === "__post"; });
      var pasos = _lotesSync(eventos).map(function (lote) { return function (t) { return _enviarLote(lote, t); }; })
        .concat(peticiones.map(function (it) { return function (t) { return _enviarPeticion(it, t); }; }));
      var total = { procesados: 0, en_revision: 0, pendientes: 0, errores: [], fallo: null };
      var i = 0;
      function siguiente() {
        if (i >= pasos.length) return Promise.resolve();
        var paso = pasos[i++];
        return paso(total).then(siguiente);
      }
      siguiente().catch(function (err) {
        // Se cayó la red a mitad: lo que no alcanzó a salir sigue en la cola.
        total.fallo = err;
      }).then(function () {
        _sincronizando = false;
        if (btnSync) btnSync.classList.remove("girando");
        if (menuBtnSync) menuBtnSync.classList.remove("girando");
        return obtenerColaOffline();
      }).then(function (resto) {
        var quedan = (resto || []).length;
        if (mostrarAviso) {
          var msg = total.procesados ? "Sincronizados " + total.procesados + " eventos con éxito." : "";
          if (total.en_revision > 0) msg += "\n" + total.en_revision + " quedaron por revisar: se registran cuando el administrador los apruebe.";
          if (total.fallo) msg += "\nLa señal se cortó a mitad del envío. Quedan " + quedan + " por enviar; se reintenta solo cada minuto.";
          else if (quedan > 0) msg += "\n" + quedan + " evento(s) no se pudieron guardar y siguen en la cola local.";
          if (total.errores.length) msg += "\nAvisos: " + total.errores.join("; ");
          alert(msg.replace(/^\n/, "") || "No se pudo enviar. Se reintenta solo cada minuto.");
        } else {
          if (total.procesados > 0) mostrarToast("Se enviaron " + total.procesados + " registro(s) guardados sin señal", "verde");
          // Lo que el servidor rechazó (potrero que no existe, tarea ya
          // hecha...) no se reintenta: se avisa para que no pase callado.
          if (total.errores.length) {
            console.warn("Sincronización en segundo plano:", total.errores);
            setTimeout(function () {
              mostrarToast("No se pudo guardar: " + total.errores.join("; ").slice(0, 160), "rojo");
            }, total.procesados > 0 ? 3500 : 0);
          }
        }
        if (total.procesados > 0) {
          actualizarBadges();
          if (actual !== "manga" && actual !== "captura") cargar(false);
        }
      });
    });
  }

  // Reintento automático: cada minuto, al abrir la app y al volver a ella,
  // mientras haya pendientes. Antes solo se enviaban cuando el celular
  // pasaba de "sin red" a "con red"; con señal que va y viene eso casi no
  // pasa y los registros se quedaban en el celular.
  function iniciarEnvioAutomatico() {
    function intentar() {
      if (document.hidden || navigator.onLine === false || _sincronizando) return;
      obtenerColaOffline().then(function (l) { if (l.length) sincronizarColaOffline(false); });
    }
    setTimeout(intentar, 4000);
    setInterval(intentar, 60000);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) setTimeout(intentar, 1500); });
  }

  function setupSyncOffline() {
    var btnSync = document.getElementById("btn-sync");
    if (btnSync) {
      btnSync.addEventListener("click", function () {
        sincronizarColaOffline(true);
      });
    }
  }

  /* ---------- App Android de la finca (GPS en segundo plano) ----------
     Dentro de la app Android existe window.BitacoraAndroid. Si el celular
     no tiene código, o lo tiene de otra persona, se pide uno al servidor y
     se le pasa a la app, que desde ahí manda la ubicación sola aunque el
     celular esté bloqueado (ver src/pwa/rutas/app_android.py). */
  function vincularAppAndroid(u) {
    var app = window.BitacoraAndroid;
    if (!app || !u || u.user_id == null) return;
    // Solo los operarios comparten la ubicación en segundo plano.
    var esOperario = String(u.rol || "").toUpperCase() === "TRABAJADOR";
    try { if (app.rastreo) app.rastreo(esOperario); } catch (e) { /* app vieja */ }
    // ¿La app manda la ubicación sola? Solo a operarios (o una app vieja,
    // que rastrea a todos). Si no, la página manda los puntos mientras la
    // app está abierta, igual que en el navegador. Antes el dueño en la app
    // Android quedaba sin puntos: ni la app ni la página los mandaban.
    window.__gpsNativoActivo = esOperario || !app.rastreo;
    try {
      if (String(app.usuarioVinculado() || "") === String(u.user_id)) return;
    } catch (e) { return; }
    fetch("/api/dispositivo/token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ equipo: (navigator.userAgent || "").slice(0, 80) })
    }).then(function (r) { return r.json(); }).then(function (d) {
      if (d && d.ok && d.token) app.guardarToken(d.token, String(u.user_id), d.nombre || u.nombre || "");
    }).catch(function () { /* se reintenta la próxima vez que abra */ });
  }

  /* ---------- Usuario y Control de Acceso (RBAC) ---------- */
  var usuarioActual = null;
  function cargarUsuario() {
    return fetch("/api/usuario").then(function (r) {
      if (!r.ok) throw new Error("HTTP " + r.status);
      return r.json();
    }).then(function (u) {
      usuarioActual = u || {};
      window.__usuarioActual = usuarioActual;
      aplicarRBAC(usuarioActual);
      vincularAppAndroid(usuarioActual);
      return usuarioActual;
    }).catch(function () { /* modo seguro */ });
  }

  function aplicarRBAC(u) {
    var badge = document.getElementById("user-badge");
    if (badge && u && u.nombre) {
      var rol = (u.rol || "INVITADO").toUpperCase();
      var nv = rolToNivel(rol);
      var avKey = u.avatar || defaultAvatar(rol);
      badge.innerHTML = renderAvatarBadge(avKey, rol, 20, false)
        + "<span style='margin-left:4px; font-weight:600;'>" + esc(u.nombre) + "</span>"
        + "<span class='chip " + nv.chip + "' style='font-size:10px; padding:1px 6px; margin-left:5px; line-height:1.2;'>" + nv.badge + "</span>";
      badge.style.display = "inline-flex";
    }

    // Actualizar datos del perfil en el menú desplegable de usuario
    var mNombre = document.getElementById("menu-usuario-nombre");
    var mRol = document.getElementById("menu-usuario-rol");
    var mAvatar = document.getElementById("menu-avatar-wrap");
    if (u && u.nombre) {
      if (mNombre) mNombre.textContent = u.nombre;
      if (mRol) {
        var rolTexto = (u.rol || "INVITADO").toUpperCase();
        var rolNv = rolToNivel(rolTexto);
        mRol.className = "chip " + rolNv.chip;
        mRol.textContent = rolNv.badge + " · " + rolTexto;
      }
      if (mAvatar) {
        var rolAv = (u.rol || "INVITADO").toUpperCase();
        var avKeyModal = u.avatar || defaultAvatar(rolAv);
        mAvatar.innerHTML = renderAvatarBadge(avKeyModal, rolAv, 38, false);
      }
    }

    var rol = (u.rol || "").toUpperCase();
    var btnSistema = document.getElementById("btn-nav-sistema");
    var btnUsuarios = document.getElementById("btn-nav-usuarios");
    var btnGps = document.getElementById("btn-nav-gps");
    var btnMapa = document.getElementById("btn-nav-mapa");
    var sheetSistema = document.getElementById("sheet-item-sistema");
    var sheetUsuarios = document.getElementById("sheet-item-usuarios");
    var sheetGps = document.getElementById("sheet-item-gps");
    var sheetMapa = document.getElementById("sheet-item-mapa");
    var sheetDeshacer = document.getElementById("sheet-item-deshacer");

    if (rol === "OWNER") {
      if (btnSistema) btnSistema.style.display = "";
      if (btnUsuarios) btnUsuarios.style.display = "";
      if (btnGps) btnGps.style.display = "none";
      if (btnMapa) btnMapa.style.display = "";
      if (sheetSistema) sheetSistema.style.display = "";
      if (sheetUsuarios) sheetUsuarios.style.display = "";
      if (sheetGps) sheetGps.style.display = "none";
      if (sheetMapa) sheetMapa.style.display = "";
      if (sheetDeshacer) sheetDeshacer.style.display = "";
      qa("#nav-principal button").forEach(function (b) {
        var v = b.getAttribute("data-v");
        // "Potreros" (conteo) para OWNER/ADMIN se abre desde Inventario.
        if (v === "gps" || v === "potreros") b.style.display = "none";
        else b.style.display = "";
      });
      qa("#modal-mas-modulos .modulo-item").forEach(function (m) {
        var v = m.getAttribute("data-v");
        if (v === "gps" || v === "potreros") m.style.display = "none";
        else if (v !== "sistema" && v !== "usuarios") m.style.display = "";
      });
    } else if (rol === "ADMIN" || rol === "ADMINISTRADOR") {
      if (btnSistema) btnSistema.style.display = "none";
      if (btnGps) btnGps.style.display = "none";
      if (btnMapa) btnMapa.style.display = "";
      if (btnUsuarios) btnUsuarios.style.display = "";
      if (sheetSistema) sheetSistema.style.display = "none";
      if (sheetGps) sheetGps.style.display = "none";
      if (sheetMapa) sheetMapa.style.display = "";
      if (sheetUsuarios) sheetUsuarios.style.display = "";
      if (sheetDeshacer) sheetDeshacer.style.display = "none";
      qa("#nav-principal button").forEach(function (b) {
        var v = b.getAttribute("data-v");
        if (v === "sistema" || v === "gps" || v === "potreros") b.style.display = "none";
        else b.style.display = "";
      });
      qa("#modal-mas-modulos .modulo-item").forEach(function (m) {
        var v = m.getAttribute("data-v");
        if (v === "sistema" || v === "gps" || v === "potreros" || m.id === "sheet-item-deshacer") m.style.display = "none";
        else if (v !== "usuarios") m.style.display = "";
      });
    } else if (rol === "TRABAJADOR") {
      if (btnSistema) btnSistema.style.display = "none";
      if (btnUsuarios) btnUsuarios.style.display = "none";
      if (btnGps) btnGps.style.display = "none";
      if (btnMapa) btnMapa.style.display = "none";
      if (sheetSistema) sheetSistema.style.display = "none";
      if (sheetUsuarios) sheetUsuarios.style.display = "none";
      if (sheetGps) sheetGps.style.display = "none";
      if (sheetMapa) sheetMapa.style.display = "none";
      if (sheetDeshacer) sheetDeshacer.style.display = "none";
      if (sheetMapa) sheetMapa.style.display = "none";
      // El mayordomo entra directo a Registrar (antes era el Modo Campo,
      // que se quitó). La Agenda es lectura/consulta que ya necesita en el
      // corral. El mapa satelital sigue exclusivo de oficina (ver
      // /api/mapa/datos): el botón GPS de Registrar localiza y guarda la
      // ronda sin mapa.
      // "Potreros" (2026-10-10): lista de animales por potrero para
      // verificar en campo si están todos; se precarga para usarla sin señal.
      var permitidas = ["captura", "manga", "ficha", "agenda", "potreros"];
      precargarPotreros();
      // Sus 5 vistas ya están en la barra: "Más" solo repetiría las mismas y
      // obligaría a una segunda fila en el celular.
      var btnMasT = document.getElementById("btn-nav-mas");
      if (btnMasT) btnMasT.classList.add("sin-mas");
      qa("#nav-principal button").forEach(function (b) {
        var v = b.getAttribute("data-v");
        if (!v) return; // e.g. #btn-nav-mas
        if (v === "mapa") {
          b.style.display = "none";
          return;
        }
        if (permitidas.indexOf(v) !== -1) {
          b.style.display = "";
          // Con solo 5 vistas, todas caben en la barra inferior del celular.
          b.classList.remove("nav-secundario");
          b.classList.add("nav-primario");
        } else {
          b.style.display = "none";
        }
      });
      qa("#modal-mas-modulos .modulo-item").forEach(function (m) {
        var v = m.getAttribute("data-v");
        if (v === "mapa") {
          m.style.display = "none";
          return;
        }
        if (permitidas.indexOf(v) !== -1) {
          m.style.display = "";
        } else {
          m.style.display = "none";
        }
      });
      if (permitidas.indexOf(actual) === -1 && actual !== "ayuda") {
        irAVista("captura");
        cargar();
      }
    }

    // Ocultar categorías sin módulos disponibles para este rol
    qa("#modal-mas-modulos .modulo-seccion").forEach(function (sec) {
      var items = qa(".modulo-item", sec);
      var visible = items.some(function (it) { return it.style.display !== "none"; });
      sec.style.display = visible ? "" : "none";
    });
  }

