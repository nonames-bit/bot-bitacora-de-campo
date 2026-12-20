package co.ganaderiaja.bitacora

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.os.Build
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import com.google.firebase.FirebaseApp
import com.google.firebase.FirebaseOptions
import com.google.firebase.messaging.FirebaseMessaging
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors

/**
 * Avisos nativos (chat, tareas, Por revisar, resumen de las 6:30...).
 *
 * La ventana de la bitácora (WebView) no recibe notificaciones web, así que
 * la app usa Firebase Cloud Messaging:
 * 1. Con el código del celular pide al servidor los datos públicos de
 *    Firebase (`/api/app/firebase`). Así no hay que volver a construir la app
 *    si cambia el proyecto: el dueño solo sube los archivos en Sistema → Avisos.
 * 2. Inicia Firebase con esos datos, saca el código de avisos de este celular
 *    y lo manda al servidor (`/api/app/aviso-token`).
 * 3. El servidor envía por Firebase; [AvisosService] recibe y [mostrar] pinta
 *    la notificación. Tocarla abre la pantalla que diga el aviso.
 */
object Avisos {
    private const val ARCHIVO = "avisos"
    private const val CANAL = "avisos"
    private const val CANAL_URGENTE = "avisos_urgentes"
    private const val CADA_MS = 6 * 3600 * 1000L // se vuelve a anotar cada 6 h por si el servidor lo borró
    const val EXTRA_URL = "abrir_url"

    private val red = Executors.newSingleThreadExecutor()

    private fun prefs(ctx: Context) = ctx.getSharedPreferences(ARCHIVO, Context.MODE_PRIVATE)

    /** Inicia Firebase con los datos guardados (al abrir la app o al llegar un aviso). */
    fun iniciarFirebase(ctx: Context): Boolean {
        if (FirebaseApp.getApps(ctx).isNotEmpty()) return true
        val p = prefs(ctx)
        val appId = p.getString("app_id", null) ?: return false
        val opciones = FirebaseOptions.Builder()
            .setApplicationId(appId)
            .setApiKey(p.getString("api_key", "") ?: "")
            .setProjectId(p.getString("project_id", "") ?: "")
            .setGcmSenderId(p.getString("sender_id", "") ?: "")
            .build()
        return try {
            FirebaseApp.initializeApp(ctx.applicationContext, opciones)
            true
        } catch (e: Exception) {
            false
        }
    }

    fun permitidos(ctx: Context): Boolean = NotificationManagerCompat.from(ctx).areNotificationsEnabled()

    /** Pide los datos de Firebase y anota este celular en el servidor. */
    fun registrar(ctx: Context, forzar: Boolean = false) {
        val app = ctx.applicationContext
        val token = Ajustes.token(app) ?: return
        val p = prefs(app)
        if (!forzar && System.currentTimeMillis() - p.getLong("anotado_en", 0) < CADA_MS &&
            p.getString("usuario", "") == Ajustes.usuario(app)) return
        red.execute {
            val (codigo, cuerpo) = pedir("GET", "/api/app/firebase", token, null)
            if (codigo != 200 || cuerpo == null) return@execute
            val d = try { JSONObject(cuerpo) } catch (e: Exception) { return@execute }
            if (!d.optBoolean("configurado")) {
                p.edit().remove("app_id").apply()
                return@execute
            }
            val appIdNuevo = d.optString("app_id")
            val appIdViejo = p.getString("app_id", null)
            p.edit().putString("app_id", appIdNuevo).putString("api_key", d.optString("api_key"))
                .putString("project_id", d.optString("project_id"))
                .putString("sender_id", d.optString("sender_id")).apply()
            if (appIdViejo != null && appIdViejo != appIdNuevo && FirebaseApp.getApps(app).isNotEmpty()) {
                // Cambiaron de proyecto Firebase: se toma al reiniciar la app.
                return@execute
            }
            if (!iniciarFirebase(app)) return@execute
            try {
                FirebaseMessaging.getInstance().token.addOnSuccessListener { t ->
                    if (!t.isNullOrBlank()) red.execute { anotarCodigo(app, t) }
                }
            } catch (_: Exception) {}
        }
    }

    /** Manda al servidor el código de avisos de este celular. */
    fun anotarCodigo(ctx: Context, codigo: String) {
        val token = Ajustes.token(ctx) ?: return
        val p = prefs(ctx)
        val anterior = p.getString("codigo", "") ?: ""
        val datos = JSONObject().put("codigo", codigo).put("anterior", anterior).toString()
        val (c, _) = pedir("POST", "/api/app/aviso-token", token, datos)
        if (c in 200..299) {
            p.edit().putString("codigo", codigo).putLong("anotado_en", System.currentTimeMillis())
                .putString("usuario", Ajustes.usuario(ctx)).apply()
        }
    }

    /** Al cerrar sesión: el servidor deja de mandarle avisos a este celular. */
    fun olvidar(ctx: Context) {
        val app = ctx.applicationContext
        val token = Ajustes.token(app) ?: return
        val p = prefs(app)
        val codigo = p.getString("codigo", "") ?: ""
        p.edit().remove("codigo").remove("anotado_en").remove("usuario").apply()
        if (codigo.isEmpty()) return
        red.execute {
            pedir("POST", "/api/app/aviso-token/borrar", token, JSONObject().put("codigo", codigo).toString())
        }
    }

    private fun pedir(metodo: String, ruta: String, token: String, cuerpo: String?): Pair<Int, String?> {
        return try {
            val con = URL(BuildConfig.URL_BITACORA + ruta).openConnection() as HttpURLConnection
            con.requestMethod = metodo
            con.connectTimeout = 15000
            con.readTimeout = 20000
            con.setRequestProperty("Authorization", "Bearer $token")
            if (cuerpo != null) {
                con.doOutput = true
                con.setRequestProperty("Content-Type", "application/json")
                con.outputStream.use { it.write(cuerpo.toByteArray(Charsets.UTF_8)) }
            }
            val c = con.responseCode
            val texto = try {
                (if (c in 200..299) con.inputStream else con.errorStream)?.bufferedReader()?.use { it.readText() }
            } catch (_: Exception) { null }
            con.disconnect()
            Pair(c, texto)
        } catch (e: Exception) {
            Pair(-1, null)
        }
    }

    // ------------------------------------------------------- notificación
    private fun crearCanales(ctx: Context) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val nm = ctx.getSystemService(NotificationManager::class.java)
        val normal = NotificationChannel(CANAL, "Avisos de la finca", NotificationManager.IMPORTANCE_HIGH)
        normal.description = "Chat del equipo, tareas, registros por revisar y resumen de la mañana"
        val urgente = NotificationChannel(CANAL_URGENTE, "Avisos urgentes", NotificationManager.IMPORTANCE_HIGH)
        urgente.description = "Partos, retiros y fallas del servidor"
        urgente.enableVibration(true)
        urgente.vibrationPattern = longArrayOf(0, 400, 200, 400, 200, 400)
        nm.createNotificationChannel(normal)
        nm.createNotificationChannel(urgente)
    }

    fun mostrar(ctx: Context, datos: Map<String, String>) {
        val titulo = datos["titulo"] ?: "Bitácora JA"
        val cuerpo = datos["cuerpo"] ?: ""
        val url = datos["url"] ?: "/"
        val tag = datos["tag"] ?: "bitacora-push"
        val urgente = datos["urgente"] == "1"
        crearCanales(ctx)
        val id = tag.hashCode()
        val abrir = PendingIntent.getActivity(
            ctx, id,
            Intent(ctx, MainActivity::class.java).putExtra(EXTRA_URL, url)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val n = NotificationCompat.Builder(ctx, if (urgente) CANAL_URGENTE else CANAL)
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle(titulo)
            .setContentText(cuerpo)
            .setStyle(NotificationCompat.BigTextStyle().bigText(cuerpo))
            .setAutoCancel(true)
            .setContentIntent(abrir)
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(if (urgente) NotificationCompat.CATEGORY_ALARM else NotificationCompat.CATEGORY_MESSAGE)
            .build()
        try {
            NotificationManagerCompat.from(ctx).notify(tag, id, n)
        } catch (_: SecurityException) {
            // Sin permiso de notificaciones (Android 13+): no se puede mostrar.
        }
    }
}
