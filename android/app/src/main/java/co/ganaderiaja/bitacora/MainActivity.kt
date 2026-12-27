package co.ganaderiaja.bitacora

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.AlertDialog
import android.app.KeyguardManager
import android.hardware.biometrics.BiometricPrompt
import android.os.CancellationSignal
import android.content.ActivityNotFoundException
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.MediaStore
import android.provider.Settings
import android.speech.tts.TextToSpeech
import android.speech.tts.UtteranceProgressListener
import android.webkit.GeolocationPermissions
import android.webkit.JavascriptInterface
import android.webkit.PermissionRequest
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import org.json.JSONObject
import androidx.annotation.RequiresApi
import androidx.core.content.ContextCompat
import androidx.core.content.FileProvider
import java.io.File
import java.util.Locale

/**
 * Abre la bitácora (la misma página de siempre) y pide los permisos para
 * compartir la ubicación durante la jornada. La página le pasa a la app el
 * código del celular cuando el operario entra con su PIN.
 */
class MainActivity : Activity() {

    private lateinit var web: WebView
    private var archivoCallback: ValueCallback<Array<Uri>>? = null
    private var fotoCamara: Uri? = null
    private val pedirPermisos = 10
    private val pedirSiempre = 11
    private val pedirMicrofono = 12
    private val elegirArchivo = 20
    private val pedirCamara = 13
    private var selectorPendiente: WebChromeClient.FileChooserParams? = null
    private var permisoWeb: PermissionRequest? = null

    private val host: String by lazy { Uri.parse(BuildConfig.URL_BITACORA).host ?: "" }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        web = WebView(this)
        setContentView(web)

        val s = web.settings
        s.javaScriptEnabled = true
        s.domStorageEnabled = true
        s.databaseEnabled = true
        s.setGeolocationEnabled(true)
        s.mediaPlaybackRequiresUserGesture = false
        s.mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
        s.userAgentString = s.userAgentString + " BitacoraAndroid/" + BuildConfig.VERSION_NAME

        web.addJavascriptInterface(Puente(), "BitacoraAndroid")
        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                val u = req.url
                if (u.host == host) return false
                // Enlaces de afuera (Google Maps, WhatsApp...): en su app.
                try { startActivity(Intent(Intent.ACTION_VIEW, u)) } catch (_: ActivityNotFoundException) {}
                return true
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onGeolocationPermissionsShowPrompt(origin: String, callback: GeolocationPermissions.Callback) {
                callback.invoke(origin, Uri.parse(origin).host == host, false)
            }

            // Micrófono del chat: solo para la bitácora y solo audio.
            override fun onPermissionRequest(request: PermissionRequest) {
                runOnUiThread {
                    val audio = PermissionRequest.RESOURCE_AUDIO_CAPTURE
                    if (request.origin.host != host || !request.resources.contains(audio)) {
                        request.deny()
                    } else if (tiene(Manifest.permission.RECORD_AUDIO)) {
                        request.grant(arrayOf(audio))
                    } else {
                        permisoWeb?.deny()
                        permisoWeb = request
                        requestPermissions(arrayOf(Manifest.permission.RECORD_AUDIO), pedirMicrofono)
                    }
                }
            }

            override fun onPermissionRequestCanceled(request: PermissionRequest) {
                if (permisoWeb == request) permisoWeb = null
            }

            override fun onShowFileChooser(
                view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams
            ): Boolean {
                archivoCallback?.onReceiveValue(null)
                archivoCallback = callback
                abrirSelectorArchivo(params)
                return true
            }
        }
        web.setDownloadListener { url, _, _, _, _ ->
            try { startActivity(Intent(Intent.ACTION_VIEW, Uri.parse(url))) } catch (_: Exception) {}
        }

        val desdeAviso = urlDeAviso(intent)
        if (desdeAviso != null) web.loadUrl(desdeAviso)
        else if (savedInstanceState != null) web.restoreState(savedInstanceState)
        else web.loadUrl(BuildConfig.URL_BITACORA + "/")
        pedirPermisosBasicos()
    }

    // Tocar un aviso con la app ya abierta: ir a la pantalla del aviso.
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        urlDeAviso(intent)?.let { web.loadUrl(it) }
    }

    private fun urlDeAviso(i: Intent?): String? {
        val ruta = i?.getStringExtra(Avisos.EXTRA_URL) ?: return null
        i.removeExtra(Avisos.EXTRA_URL)
        // Solo rutas de la bitácora ("/?chat=3"), nunca otra dirección.
        if (!ruta.startsWith("/") || ruta.startsWith("//")) return null
        return BuildConfig.URL_BITACORA + ruta
    }

    override fun onSaveInstanceState(outState: Bundle) {
        super.onSaveInstanceState(outState)
        web.saveState(outState)
    }

    override fun onResume() {
        super.onResume()
        GpsService.iniciar(this)
        Avisos.registrar(this)
    }

    @Deprecated("Se usa onBackPressed por compatibilidad con Android 7")
    override fun onBackPressed() {
        if (web.canGoBack()) web.goBack() else super.onBackPressed()
    }

    // ------------------------------------------------------------- permisos
    private fun pedirPermisosBasicos() {
        val faltan = mutableListOf<String>()
        if (!tiene(Manifest.permission.ACCESS_FINE_LOCATION)) {
            faltan += Manifest.permission.ACCESS_FINE_LOCATION
            faltan += Manifest.permission.ACCESS_COARSE_LOCATION
        }
        if (Build.VERSION.SDK_INT >= 33 && !tiene(Manifest.permission.POST_NOTIFICATIONS)) {
            faltan += Manifest.permission.POST_NOTIFICATIONS
        }
        if (faltan.isNotEmpty()) {
            requestPermissions(faltan.toTypedArray(), pedirPermisos)
        } else {
            despuesDePermisos()
        }
    }

    override fun onRequestPermissionsResult(code: Int, permisos: Array<out String>, resultados: IntArray) {
        super.onRequestPermissionsResult(code, permisos, resultados)
        if (code == pedirPermisos) despuesDePermisos()
        if (code == pedirSiempre) pedirBateria()
        if (code == pedirCamara) {
            // Con o sin permiso se sigue: sin cámara queda la galería.
            val params = selectorPendiente
            selectorPendiente = null
            if (params != null && archivoCallback != null) abrirSelectorArchivo(params, yaPidio = true)
        }
        if (code == pedirMicrofono) {
            val pedido = permisoWeb
            permisoWeb = null
            if (tiene(Manifest.permission.RECORD_AUDIO)) pedido?.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
            else pedido?.deny()
        }
    }

    private fun despuesDePermisos() {
        if (!tiene(Manifest.permission.ACCESS_FINE_LOCATION)) return
        GpsService.iniciar(this)
        // Dueños y administradores no se rastrean: no se les pide nada más.
        if (!Ajustes.rastrear(this)) return
        // "Permitir todo el tiempo": así el GPS sigue si Android reinicia el servicio.
        if (Build.VERSION.SDK_INT >= 29 && !tiene(Manifest.permission.ACCESS_BACKGROUND_LOCATION)
            && !Ajustes.yaPidioSiempre(this)) {
            Ajustes.marcarPidioSiempre(this)
            AlertDialog.Builder(this)
                .setTitle("Ubicación todo el tiempo")
                .setMessage("Para registrar los recorridos con el celular bloqueado, en la siguiente pantalla elija \"Permitir todo el tiempo\".")
                .setPositiveButton("Entendido") { _, _ ->
                    requestPermissions(arrayOf(Manifest.permission.ACCESS_BACKGROUND_LOCATION), pedirSiempre)
                }
                .setNegativeButton("Ahora no") { _, _ -> pedirBateria() }
                .show()
        } else {
            pedirBateria()
        }
    }

    @SuppressLint("BatteryLife")
    private fun pedirBateria() {
        if (Build.VERSION.SDK_INT < 23 || Ajustes.yaPidioBateria(this)) return
        val pm = getSystemService(POWER_SERVICE) as PowerManager
        if (pm.isIgnoringBatteryOptimizations(packageName)) return
        Ajustes.marcarPidioBateria(this)
        try {
            startActivity(Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS, Uri.parse("package:$packageName")))
        } catch (_: Exception) {}
    }

    private fun tiene(p: String) = ContextCompat.checkSelfPermission(this, p) == PackageManager.PERMISSION_GRANTED

    // ------------------------------------------------------ fotos y archivos
    // La app declara CAMERA en el manifiesto; así Android NO deja abrir la
    // cámara (ACTION_IMAGE_CAPTURE) hasta que la persona da el permiso. Antes
    // nunca se pedía y el botón Foto no hacía nada (2026-12-27).
    // Si la persona lo niega, Android deja de preguntar solo y queda la galería.
    private fun abrirSelectorArchivo(params: WebChromeClient.FileChooserParams, yaPidio: Boolean = false) {
        val aceptaImagen = params.acceptTypes.isEmpty() || params.acceptTypes.any { it.isBlank() || it.startsWith("image") }
        if (aceptaImagen && !yaPidio && !tiene(Manifest.permission.CAMERA)) {
            selectorPendiente = params
            requestPermissions(arrayOf(Manifest.permission.CAMERA), pedirCamara)
            return
        }
        var camara: Intent? = null
        if (aceptaImagen && tiene(Manifest.permission.CAMERA)) {
            try {
                val dir = File(cacheDir, "fotos").apply { mkdirs() }
                val f = File.createTempFile("foto_", ".jpg", dir)
                fotoCamara = FileProvider.getUriForFile(this, "$packageName.fotos", f)
                camara = Intent(MediaStore.ACTION_IMAGE_CAPTURE).putExtra(MediaStore.EXTRA_OUTPUT, fotoCamara)
                    .addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION or Intent.FLAG_GRANT_READ_URI_PERMISSION)
            } catch (_: Exception) {
                camara = null
            }
        }
        val intento = if (params.isCaptureEnabled && camara != null) {
            camara
        } else {
            val elegir = params.createIntent()
            if (params.mode == WebChromeClient.FileChooserParams.MODE_OPEN_MULTIPLE) {
                elegir.putExtra(Intent.EXTRA_ALLOW_MULTIPLE, true)
            }
            Intent.createChooser(elegir, "Elegir foto o archivo").apply {
                if (camara != null) putExtra(Intent.EXTRA_INITIAL_INTENTS, arrayOf(camara))
            }
        }
        try {
            startActivityForResult(intento, elegirArchivo)
        } catch (_: Exception) {
            // Si la cámara no abre, al menos la galería.
            try {
                startActivityForResult(Intent.createChooser(params.createIntent(), "Elegir foto o archivo"), elegirArchivo)
            } catch (_: Exception) {
                archivoCallback?.onReceiveValue(null)
                archivoCallback = null
            }
        }
    }

    @Deprecated("startActivityForResult se usa por compatibilidad sin androidx.activity")
    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        super.onActivityResult(requestCode, resultCode, data)
        if (requestCode != elegirArchivo) return
        val cb = archivoCallback ?: return
        archivoCallback = null
        if (resultCode != RESULT_OK) {
            cb.onReceiveValue(null)
            return
        }
        val uris = mutableListOf<Uri>()
        data?.clipData?.let { cd -> for (i in 0 until cd.itemCount) uris += cd.getItemAt(i).uri }
        data?.data?.let { if (uris.isEmpty()) uris += it }
        if (uris.isEmpty()) {
            val foto = fotoCamara
            if (foto != null) uris += foto
        }
        cb.onReceiveValue(if (uris.isEmpty()) null else uris.toTypedArray())
    }

    // ------------------------------------------- puente con la página (JS)
    inner class Puente {
        @JavascriptInterface
        fun usuarioVinculado(): String = if (Ajustes.token(this@MainActivity) != null) Ajustes.usuario(this@MainActivity) else ""

        @JavascriptInterface
        fun guardarToken(token: String, usuario: String, nombre: String) {
            if (token.isBlank()) return
            Ajustes.guardar(this@MainActivity, token, usuario, nombre)
            runOnUiThread { GpsService.iniciar(this@MainActivity) }
            Avisos.registrar(this@MainActivity, forzar = true)
        }

        /** La bitácora dice si esta persona comparte la ubicación (solo operarios). */
        @JavascriptInterface
        fun rastreo(si: Boolean) {
            val antes = Ajustes.rastrear(this@MainActivity)
            Ajustes.ponerRastreo(this@MainActivity, si)
            runOnUiThread {
                if (!si) GpsService.detener(this@MainActivity)
                else if (!antes) despuesDePermisos()
                else GpsService.iniciar(this@MainActivity)
            }
        }

        @JavascriptInterface
        fun borrarToken() {
            Avisos.olvidar(this@MainActivity)
            Ajustes.borrar(this@MainActivity)
            runOnUiThread { GpsService.detener(this@MainActivity) }
        }

        /** Lee en voz alta una respuesta del chat. ``turno`` vuelve en __vozAndroidFin. */
        @JavascriptInterface
        fun hablar(texto: String, turno: String) {
            runOnUiThread { decir(texto.take(1500), turno) }
        }

        @JavascriptInterface
        fun callar() {
            runOnUiThread {
                vozPendiente = null
                voz?.stop()
            }
        }

        @JavascriptInterface
        fun version(): String = BuildConfig.VERSION_NAME

        /** Esta app ya pide el permiso de cámara (las viejas no: el botón Foto no abría nada). */
        @JavascriptInterface
        fun camaraLista(): Boolean = true

        /** ¿Android deja mostrar avisos de esta app? */
        @JavascriptInterface
        fun avisosPermitidos(): Boolean = Avisos.permitidos(this@MainActivity)

        /** Botón «Activar» de la bitácora: pide permiso si falta y se registra. */
        @JavascriptInterface
        fun activarAvisos() {
            runOnUiThread {
                if (!Avisos.permitidos(this@MainActivity)) {
                    if (Build.VERSION.SDK_INT >= 33 && !tiene(Manifest.permission.POST_NOTIFICATIONS)
                        && shouldShowRequestPermissionRationale(Manifest.permission.POST_NOTIFICATIONS)) {
                        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), pedirPermisos)
                    } else if (Build.VERSION.SDK_INT >= 26) {
                        try {
                            startActivity(Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                                .putExtra(Settings.EXTRA_APP_PACKAGE, packageName))
                        } catch (_: Exception) {}
                    }
                }
                Avisos.registrar(this@MainActivity, forzar = true)
            }
        }

        /** Hay código de una persona en este celular y el celular tiene bloqueo. */
        @JavascriptInterface
        fun huellaDisponible(): Boolean = huellaPosible()

        @JavascriptInterface
        fun nombreVinculado(): String =
            if (Ajustes.token(this@MainActivity) != null) Ajustes.nombre(this@MainActivity) else ""

        @JavascriptInterface
        fun pedirHuella() {
            runOnUiThread {
                when {
                    Ajustes.token(this@MainActivity) == null -> avisarWeb("__huellaAndroidError",
                        "Este celular ya no tiene su ingreso guardado. Entre una vez con su PIN y la huella vuelve a quedar activa.")
                    Build.VERSION.SDK_INT >= 28 && huellaPosible() -> mostrarHuella()
                    else -> avisarWeb("__huellaAndroidError", "Este celular no tiene huella ni bloqueo de pantalla. Use su PIN.")
                }
            }
        }
    }

    // ------------------------------------------------------ voz del asistente
    private var voz: TextToSpeech? = null
    private var vozLista = false
    private var vozPendiente: Pair<String, String>? = null

    private fun decir(texto: String, turno: String) {
        val motor = voz
        if (motor != null && vozLista) {
            motor.speak(texto, TextToSpeech.QUEUE_FLUSH, null, turno)
            return
        }
        vozPendiente = Pair(texto, turno)
        if (motor != null) return // todavía está arrancando
        voz = TextToSpeech(applicationContext) { estado -> runOnUiThread { alArrancarVoz(estado) } }
    }

    private fun alArrancarVoz(estado: Int) {
        val motor = voz
        val idioma = if (estado == TextToSpeech.SUCCESS && motor != null) {
            listOf(Locale("es", "CO"), Locale("es", "US"), Locale("es", "MX"), Locale("es"))
                .firstOrNull { motor.isLanguageAvailable(it) >= TextToSpeech.LANG_AVAILABLE }
        } else null
        if (motor == null || idioma == null) {
            motor?.shutdown()
            voz = null
            vozPendiente = null
            avisarWeb("__vozAndroidError", "Este celular no tiene voz en español. Actívela en Ajustes → Texto a voz.")
            return
        }
        motor.language = idioma
        motor.setOnUtteranceProgressListener(object : UtteranceProgressListener() {
            override fun onStart(id: String?) {}
            override fun onDone(id: String?) = fin(id)
            override fun onStop(id: String?, interrupted: Boolean) = fin(id)
            @Deprecated("Lo exige la clase base")
            override fun onError(id: String?) = fin(id)
            private fun fin(id: String?) {
                runOnUiThread { avisarWeb("__vozAndroidFin", id ?: "") }
            }
        })
        vozLista = true
        vozPendiente?.let { (texto, turno) -> decir(texto, turno) }
        vozPendiente = null
    }

    override fun onPause() {
        super.onPause()
        voz?.stop()
    }

    override fun onDestroy() {
        voz?.shutdown()
        voz = null
        super.onDestroy()
    }

    // ------------------------------------------------------------- huella
    private fun huellaPosible(): Boolean {
        if (Build.VERSION.SDK_INT < 28 || Ajustes.token(this) == null) return false
        val km = getSystemService(KEYGUARD_SERVICE) as KeyguardManager
        return km.isDeviceSecure
    }

    private fun avisarWeb(funcion: String, valor: String) {
        web.evaluateJavascript("window.$funcion && window.$funcion(${JSONObject.quote(valor)})", null)
    }

    /** Huella abierta: un segundo toque no abre otra (en algunos Samsung se trababa). */
    private var huellaAbierta: CancellationSignal? = null

    @RequiresApi(28)
    private fun mostrarHuella() {
        if (huellaAbierta != null) return
        val senal = CancellationSignal()
        huellaAbierta = senal
        val b = BiometricPrompt.Builder(this)
            .setTitle("Bitácora JA")
            .setSubtitle("Entrar como " + Ajustes.nombre(this))
        val ejecutor = mainExecutor
        when {
            Build.VERSION.SDK_INT >= 30 -> b.setAllowedAuthenticators(
                android.hardware.biometrics.BiometricManager.Authenticators.BIOMETRIC_WEAK or
                    android.hardware.biometrics.BiometricManager.Authenticators.DEVICE_CREDENTIAL
            )
            Build.VERSION.SDK_INT == 29 -> {
                @Suppress("DEPRECATION")
                b.setDeviceCredentialAllowed(true)
            }
            else -> b.setNegativeButton("Usar PIN", ejecutor) { _, _ ->
                huellaAbierta = null
                avisarWeb("__huellaAndroidError", "")
            }
        }
        val prompt = try { b.build() } catch (e: Exception) {
            huellaAbierta = null
            avisarWeb("__huellaAndroidError", "No se pudo abrir la huella en este celular. Use su PIN.")
            return
        }
        try { prompt.authenticate(senal, ejecutor, object : BiometricPrompt.AuthenticationCallback() {
            override fun onAuthenticationSucceeded(result: BiometricPrompt.AuthenticationResult) {
                huellaAbierta = null
                val token = Ajustes.token(this@MainActivity) ?: return
                avisarWeb("__huellaAndroid", token)
            }

            override fun onAuthenticationError(errorCode: Int, errString: CharSequence) {
                huellaAbierta = null
                if (errorCode == BiometricPrompt.BIOMETRIC_ERROR_USER_CANCELED ||
                    errorCode == BiometricPrompt.BIOMETRIC_ERROR_CANCELED) {
                    avisarWeb("__huellaAndroidError", "")
                } else {
                    avisarWeb("__huellaAndroidError", errString.toString())
                }
            }
        }) } catch (e: Exception) {
            huellaAbierta = null
            avisarWeb("__huellaAndroidError", "No se pudo abrir la huella en este celular. Use su PIN.")
        }
    }
}
