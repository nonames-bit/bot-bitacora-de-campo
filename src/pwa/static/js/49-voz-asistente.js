  /* ---------- El asistente responde con voz ----------
     Usa la voz del propio celular (gratis, no envía nada a ningún servicio):
     speechSynthesis en el navegador y, en la app Android (su WebView no trae
     speechSynthesis), el puente BitacoraAndroid.hablar (TextToSpeech).
     Cada respuesta tiene su botón "Escuchar". Si la pregunta se hizo por
     micrófono, la respuesta se lee sola. El parlante de arriba del chat deja
     la lectura siempre prendida o siempre apagada (se guarda en el celular). */
  var LS_VOZ_CHAT = "ja_chat_voz"; // "1" siempre, "0" nunca, vacío = solo si preguntó por voz
  var _vozBoton = null;            // botón "Detener" de lo que está sonando
  var _vozTurno = 0;               // evita que un "terminó" viejo apague el botón nuevo

  function _puenteVoz() {
    var p = window.BitacoraAndroid;
    return p && typeof p.hablar === "function" ? p : null;
  }

  function vozDisponible() {
    return !!(_puenteVoz() || (window.speechSynthesis && window.SpeechSynthesisUtterance));
  }

  function vozPreferencia() {
    try { return localStorage.getItem(LS_VOZ_CHAT) || ""; } catch (e) { return ""; }
  }

  // Convierte la respuesta del chat en algo que suene bien al oído.
  function textoParaVoz(raw, hoy) {
    var s = String(raw || "");
    var anio = String((hoy || new Date()).getFullYear());
    s = s.replace(/<pre[\s\S]*?<\/pre>/gi, "\nLa tabla está en la pantalla.\n")
      .replace(/<[^>]+>/g, "")
      .replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&quot;/g, "\"").replace(/&#39;/g, "'").replace(/&amp;/g, "&");
    // 2026-12-20 -> "20 de diciembre" (con el año solo si no es el actual)
    var meses = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"];
    s = s.replace(/\b(\d{4})-(\d{2})-(\d{2})\b/g, function (m, a, me, d) {
      var mes = meses[parseInt(me, 10) - 1];
      return mes ? parseInt(d, 10) + " de " + mes + (a === anio ? "" : " de " + a) : m;
    });
    // $2.500.000 -> "2500000 pesos"; 1.234 -> 1234
    s = s.replace(/(-?)\$\s?(\d{1,3}(?:\.\d{3})+|\d+)/g, function (m, menos, n) {
      return (menos ? "menos " : "") + n.replace(/\./g, "") + " pesos";
    }).replace(/\b(\d{1,3}(?:\.\d{3})+)\b/g, function (m) { return m.replace(/\./g, ""); });
    // V055 -> "V 0 55", JA26-6 -> "JA 26 guion 6": así se entiende el arete.
    s = s.replace(/\b([A-Z]{1,3})(0*)(\d+)(?:-(\d+))?\b/g, function (m, letras, ceros, num, cria) {
      return letras + " " + ceros.split("").join(" ") + (ceros ? " " : "") + num + (cria ? " guion " + cria : "");
    });
    s = s.replace(/\bkg\b/g, "kilos").replace(/\bha\b/g, "hectáreas").replace(/→/g, " a ").replace(/ +[—·] +/g, ", ")
      .replace(/[^\n0-9A-Za-zÁÉÍÓÚÜÑáéíóúüñ.,;:¿?¡!()%°"' -]/g, " ")
      .replace(/ +/g, " ");
    var partes = s.split("\n").map(function (l) { return l.trim(); }).filter(Boolean).map(function (l) {
      return /[.,;:!?]$/.test(l) ? l : l + ".";
    });
    // Una lista larga no se lee completa.
    var out = "", i = 0;
    while (i < partes.length && (i === 0 || (out + partes[i]).length <= 500)) { out += (i ? " " : "") + partes[i]; i++; }
    if (out.length > 900) out = out.slice(0, 900);
    return i < partes.length ? out + " El resto está en la pantalla." : out;
  }

  function _vozEspanol() {
    var voces = window.speechSynthesis.getVoices() || [];
    var orden = [/^es[-_]CO/i, /^es[-_](419|US|MX)/i, /^es/i];
    for (var i = 0; i < orden.length; i++) {
      for (var j = 0; j < voces.length; j++) if (orden[i].test(voces[j].lang)) return voces[j];
    }
    return null;
  }

  function _pintarBotonVoz(btn, sonando) {
    if (!btn) return;
    btn.classList.toggle("sonando", sonando);
    btn.innerHTML = sonando ? icon("square", 13) + "Detener" : icon("volume", 14) + "Escuchar";
  }

  function vozTermino(turno) {
    if (turno !== undefined && turno !== _vozTurno) return;
    _pintarBotonVoz(_vozBoton, false);
    _vozBoton = null;
  }
  // La app Android avisa aquí cuando termina de hablar.
  window.__vozAndroidFin = function (turno) { vozTermino(parseInt(turno, 10)); };
  window.__vozAndroidError = function (texto) { vozTermino(); mostrarToast(texto, "ambar"); };

  function callarVoz() {
    _vozTurno++;
    var p = _puenteVoz();
    try { if (p) p.callar(); else if (window.speechSynthesis) window.speechSynthesis.cancel(); } catch (e) { /* sin voz */ }
    vozTermino();
  }

  function hablarVoz(texto, btn) {
    callarVoz();
    var t = textoParaVoz(texto);
    if (!t || !vozDisponible()) return;
    var turno = _vozTurno;
    _vozBoton = btn || null;
    _pintarBotonVoz(_vozBoton, true);
    var p = _puenteVoz();
    if (p) { p.hablar(t, String(turno)); return; }
    // Por frases: Chrome corta los textos largos a los ~15 segundos.
    var frases = t.match(/[^.!?]+[.!?]*/g) || [t];
    var voz = _vozEspanol();
    frases.forEach(function (f, i) {
      var u = new SpeechSynthesisUtterance(f.trim());
      u.lang = voz ? voz.lang : "es-CO";
      if (voz) u.voice = voz;
      if (i === frases.length - 1) u.onend = function () { vozTermino(turno); };
      u.onerror = function () { vozTermino(turno); };
      window.speechSynthesis.speak(u);
    });
  }

  // iPhone solo deja hablar si la primera vez fue con un toque: se llama al
  // enviar la pregunta, antes de que llegue la respuesta.
  var _vozDesbloqueada = false;
  function desbloquearVoz() {
    if (_vozDesbloqueada || _puenteVoz() || !vozDisponible()) return;
    _vozDesbloqueada = true;
    try {
      var u = new SpeechSynthesisUtterance(" ");
      u.volume = 0;
      window.speechSynthesis.speak(u);
    } catch (e) { /* sin voz */ }
  }

  // Agrega "Escuchar" a una respuesta y la lee sola si corresponde.
  function ponerVozRespuesta(burbuja, texto, porMicrofono) {
    if (!burbuja || !vozDisponible() || !textoParaVoz(texto)) return;
    var btn = document.createElement("button");
    btn.type = "button";
    btn.className = "chat-voz-btn";
    _pintarBotonVoz(btn, false);
    btn.addEventListener("click", function () {
      if (btn === _vozBoton) callarVoz(); else hablarVoz(texto, btn);
    });
    var hora = burbuja.querySelector(".chat-msg-hora");
    burbuja.insertBefore(btn, hora || null);
    var pref = vozPreferencia();
    if (pref === "1" || (pref !== "0" && porMicrofono)) hablarVoz(texto, btn);
  }

  // Parlante de la cabecera del chat: leer siempre / nunca.
  function setupVozChat() {
    var btn = document.getElementById("btn-voz-chat");
    if (!btn || !vozDisponible()) return;
    btn.style.display = "";
    function pintar() {
      var on = vozPreferencia() === "1";
      btn.innerHTML = icon(on ? "volume" : "volumeX", 14);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
      btn.title = on ? "Respuestas con voz: siempre" : "Leer siempre las respuestas en voz alta";
      btn.setAttribute("aria-label", btn.title);
    }
    btn.addEventListener("click", function () {
      var prender = vozPreferencia() !== "1";
      try { localStorage.setItem(LS_VOZ_CHAT, prender ? "1" : "0"); } catch (e) { /* sin almacenamiento */ }
      if (prender) hablarVoz("Listo, le leo las respuestas."); else callarVoz();
      mostrarToast(prender ? "Las respuestas se leen en voz alta" : "Respuestas sin voz. Use Escuchar cuando quiera oír una", "verde");
      pintar();
    });
    pintar();
    window.addEventListener("pagehide", callarVoz);
  }
