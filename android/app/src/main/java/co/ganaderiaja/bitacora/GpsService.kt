package co.ganaderiaja.bitacora

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.location.Location
import android.location.LocationListener
import android.location.LocationManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.IBinder
import android.os.Looper
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.text.SimpleDateFormat
import java.util.Calendar
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

/**
 * Servicio que guarda la ubicación aunque el celular esté bloqueado.
 *
 * - Solo entre HORA_INICIO y HORA_FIN (jornada); fuera de ese horario apaga el GPS.
 * - Para cuidar la batería el GPS NO queda prendido: cada 3 minutos se
 *   prende, espera una ubicación buena (máx. 40 s), guarda un punto y se apaga.
 * - Manda los puntos al servidor cada 9 minutos (de a varios) para no tener
 *   el radio despierto; sin señal los guarda y los manda cuando vuelve.
 * - Muestra una notificación fija (Android lo exige para usar el GPS en
 *   segundo plano), en el canal de menor importancia: sin icono arriba ni
 *   sonido, queda doblada al final de las notificaciones.
 */
class GpsService : Service(), LocationListener {

    companion object {
        const val HORA_INICIO = 5   // 5:00 a. m.
        const val HORA_FIN = 19     // 7:00 p. m.
        private const val CADA_MS = 3 * 60 * 1000L
        private const val ENVIAR_CADA = 3          // tics: 3 x 3 min = 9 min
        private const val ESPERA_FIJO_MS = 40_000L // tiempo máx. con el GPS prendido
        private const val PRECISION_BUENA_M = 30f
        private const val CANAL = "ubicacion_discreta"
        private const val CANAL_VIEJO = "ubicacion"
        private const val NOTIF_ID = 7

        fun iniciar(ctx: Context) {
            if (Ajustes.token(ctx) == null || !Ajustes.rastrear(ctx)) return
            if (ContextCompat.checkSelfPermission(ctx, Manifest.permission.ACCESS_FINE_LOCATION)
                != PackageManager.PERMISSION_GRANTED) return
            val i = Intent(ctx, GpsService::class.java)
            try {
                ContextCompat.startForegroundService(ctx, i)
            } catch (e: Exception) {
                // Android 12+ no deja iniciarlo desde segundo plano: se inicia
                // la próxima vez que abran la app.
            }
        }

        fun detener(ctx: Context) {
            ctx.stopService(Intent(ctx, GpsService::class.java))
        }

        fun enJornada(): Boolean {
            val h = Calendar.getInstance().get(Calendar.HOUR_OF_DAY)
            return h in HORA_INICIO until HORA_FIN
        }
    }

    private lateinit var cola: Cola
    private val handler = Handler(Looper.getMainLooper())
    private val red = Executors.newSingleThreadExecutor()
    private var escuchando = false
    private var mejor: Location? = null
    private var tics = 0
    private var jornadaAnterior: Boolean? = null

    private val tic = object : Runnable {
        override fun run() {
            revisarJornada()
            if (enJornada()) tomarUnPunto()
            tics++
            if (tics % ENVIAR_CADA == 0) enviar()
            handler.postDelayed(this, CADA_MS)
        }
    }

    /** Se acabó el tiempo de espera: guarda lo mejor que llegó y apaga el GPS. */
    private val cerrarFijo = Runnable { terminarPunto() }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        cola = Cola(this)
        crearCanal()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (Ajustes.token(this) == null || !Ajustes.rastrear(this)) {
            stopSelf()
            return START_NOT_STICKY
        }
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
                startForeground(NOTIF_ID, notificacion(), ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION)
            } else {
                startForeground(NOTIF_ID, notificacion())
            }
        } catch (e: Exception) {
            stopSelf()
            return START_NOT_STICKY
        }
        handler.removeCallbacks(tic)
        handler.post(tic)
        return START_STICKY
    }

    override fun onDestroy() {
        handler.removeCallbacks(tic)
        handler.removeCallbacks(cerrarFijo)
        apagarGps()
        enviar()
        super.onDestroy()
    }

    private fun revisarJornada() {
        val ahora = enJornada()
        if (!ahora) apagarGps()
        if (jornadaAnterior != ahora) {
            jornadaAnterior = ahora
            actualizarNotificacion()
        }
    }

    private fun tomarUnPunto() {
        if (escuchando) return
        mejor = null
        encenderGps()
        if (escuchando) handler.postDelayed(cerrarFijo, ESPERA_FIJO_MS)
    }

    private fun terminarPunto() {
        handler.removeCallbacks(cerrarFijo)
        apagarGps()
        mejor?.let { guardar(it) }
        mejor = null
    }

    @SuppressLint("MissingPermission")
    private fun encenderGps() {
        if (escuchando) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION)
            != PackageManager.PERMISSION_GRANTED) return
        val lm = getSystemService(Context.LOCATION_SERVICE) as LocationManager
        try {
            if (lm.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
                lm.requestLocationUpdates(LocationManager.GPS_PROVIDER, 1_000L, 0f, this, Looper.getMainLooper())
            }
            if (lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                lm.requestLocationUpdates(LocationManager.NETWORK_PROVIDER, 10_000L, 0f, this, Looper.getMainLooper())
            }
            escuchando = true
        } catch (e: Exception) {
            escuchando = false
        }
    }

    private fun apagarGps() {
        if (!escuchando) return
        val lm = getSystemService(Context.LOCATION_SERVICE) as LocationManager
        try { lm.removeUpdates(this) } catch (_: Exception) {}
        escuchando = false
    }

    override fun onLocationChanged(loc: Location) {
        if (!escuchando) return
        if (loc.hasAccuracy() && loc.accuracy > 150f) return
        // Se queda con la más precisa de esta toma (la de red solo si no hay GPS).
        val m = mejor
        if (m == null || !m.hasAccuracy() || (loc.hasAccuracy() && loc.accuracy < m.accuracy)) mejor = loc
        val b = mejor!!
        if (b.provider == LocationManager.GPS_PROVIDER && b.hasAccuracy() && b.accuracy <= PRECISION_BUENA_M) {
            terminarPunto()
        }
    }

    @Deprecated("API vieja; se deja por compatibilidad con Android 7-9")
    override fun onStatusChanged(provider: String?, status: Int, extras: Bundle?) {}
    override fun onProviderEnabled(provider: String) {}
    override fun onProviderDisabled(provider: String) {}

    private fun guardar(loc: Location) {
        if (!enJornada()) return
        val cuando = Date(System.currentTimeMillis())
        val p = JSONObject()
            .put("lat", loc.latitude)
            .put("lon", loc.longitude)
            .put("fecha", SimpleDateFormat("yyyy-MM-dd", Locale.US).format(cuando))
            .put("hora", SimpleDateFormat("HH:mm:ss", Locale.US).format(cuando))
        if (loc.hasAccuracy()) p.put("precision_m", Math.round(loc.accuracy))
        cola.agregar(p)
    }

    private fun enviar() {
        val token = Ajustes.token(this) ?: return
        red.execute {
            var vueltas = 0
            while (vueltas < 20) { // hasta 4000 puntos por vez
                vueltas++
                val lineas = cola.primeros(200)
                if (lineas.isEmpty()) break
                var siga = true
                val codigo = try {
                    val con = URL(BuildConfig.URL_BITACORA + "/api/telemetria/lote").openConnection() as HttpURLConnection
                    con.requestMethod = "POST"
                    con.connectTimeout = 15000
                    con.readTimeout = 20000
                    con.doOutput = true
                    con.setRequestProperty("Content-Type", "application/json")
                    con.setRequestProperty("Authorization", "Bearer $token")
                    con.outputStream.use { it.write(cola.comoLote(lineas).toByteArray(Charsets.UTF_8)) }
                    val c = con.responseCode
                    if (c in 200..299) {
                        // El servidor dice si esta persona se rastrea (solo operarios).
                        val r = con.inputStream.bufferedReader().use { it.readText() }
                        siga = try { JSONObject(r).optBoolean("rastrear", true) } catch (_: Exception) { true }
                    }
                    con.disconnect()
                    c
                } catch (e: Exception) {
                    -1
                }
                when {
                    codigo in 200..299 && !siga -> {
                        Ajustes.ponerRastreo(this, false)
                        cola.vaciar()
                        handler.post { stopSelf() }
                        break
                    }
                    codigo in 200..299 -> cola.quitarPrimeros(lineas.size)
                    codigo == 401 -> {
                        // Código vencido o usuario borrado: hay que volver a entrar.
                        Ajustes.borrar(this)
                        cola.vaciar()
                        handler.post { stopSelf() }
                        break
                    }
                    else -> break // sin señal: se reintenta en el próximo tic
                }
            }
        }
    }

    private fun crearCanal() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val nm = getSystemService(NotificationManager::class.java)
            // Android no deja bajarle la importancia a un canal ya creado: se
            // borra el viejo y se crea uno nuevo en la mínima.
            try { nm.deleteNotificationChannel(CANAL_VIEJO) } catch (_: Exception) {}
            val canal = NotificationChannel(CANAL, "Ubicación en la finca", NotificationManager.IMPORTANCE_MIN)
            canal.setShowBadge(false)
            canal.description = "Aviso fijo mientras la app comparte la ubicación durante la jornada"
            nm.createNotificationChannel(canal)
        }
    }

    private fun notificacion(): Notification {
        val abrir = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val nombre = Ajustes.nombre(this)
        val texto = if (enJornada())
            "Compartiendo ubicación de la jornada" + (if (nombre.isNotEmpty()) " · $nombre" else "")
        else
            "Fuera de jornada: GPS apagado hasta las $HORA_INICIO a. m."
        return NotificationCompat.Builder(this, CANAL)
            .setSmallIcon(android.R.drawable.ic_menu_mylocation)
            .setContentTitle("Bitácora JA")
            .setContentText(texto)
            .setOngoing(true)
            .setContentIntent(abrir)
            .setPriority(NotificationCompat.PRIORITY_MIN)
            .setSilent(true)
            .setShowWhen(false)
            .build()
    }

    private fun actualizarNotificacion() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        try { nm.notify(NOTIF_ID, notificacion()) } catch (_: Exception) {}
    }
}
