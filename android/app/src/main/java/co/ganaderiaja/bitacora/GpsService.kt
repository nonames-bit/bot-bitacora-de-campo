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
 * - Guarda un punto cada 3 minutos, o antes si la persona se movió 20 m.
 * - Manda los puntos al servidor cada 3 minutos; sin señal los guarda y los
 *   manda cuando vuelve (con su fecha y hora reales).
 * - Muestra una notificación fija (Android lo exige para usar el GPS en
 *   segundo plano) que dice que la ubicación se está compartiendo.
 */
class GpsService : Service(), LocationListener {

    companion object {
        const val HORA_INICIO = 5   // 5:00 a. m.
        const val HORA_FIN = 19     // 7:00 p. m.
        private const val CADA_MS = 3 * 60 * 1000L
        private const val MOVIDO_M = 20f
        private const val CANAL = "ubicacion"
        private const val NOTIF_ID = 7

        fun iniciar(ctx: Context) {
            if (Ajustes.token(ctx) == null) return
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
    private var ultimoGuardado: Location? = null
    private var ultimoGuardadoMs = 0L
    private var ultimoVisto: Location? = null

    private val tic = object : Runnable {
        override fun run() {
            revisarJornada()
            // Quieto en un potrero: igual deja un punto cada 3 min.
            val ult = ultimoVisto
            if (ult != null && System.currentTimeMillis() - ultimoGuardadoMs >= CADA_MS - 5000
                && System.currentTimeMillis() - ult.time < CADA_MS) {
                guardar(ult)
            }
            enviar()
            handler.postDelayed(this, CADA_MS)
        }
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        cola = Cola(this)
        crearCanal()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (Ajustes.token(this) == null) {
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
        apagarGps()
        enviar()
        super.onDestroy()
    }

    private fun revisarJornada() {
        if (enJornada()) encenderGps() else apagarGps()
        actualizarNotificacion()
    }

    @SuppressLint("MissingPermission")
    private fun encenderGps() {
        if (escuchando) return
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION)
            != PackageManager.PERMISSION_GRANTED) return
        val lm = getSystemService(Context.LOCATION_SERVICE) as LocationManager
        try {
            if (lm.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
                lm.requestLocationUpdates(LocationManager.GPS_PROVIDER, 30_000L, 0f, this, Looper.getMainLooper())
            }
            if (lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                lm.requestLocationUpdates(LocationManager.NETWORK_PROVIDER, 60_000L, 0f, this, Looper.getMainLooper())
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
        // Las de red son malas (cientos de metros): solo se usan si no hay GPS reciente.
        val previo = ultimoVisto
        if (loc.provider == LocationManager.NETWORK_PROVIDER && previo != null
            && previo.provider == LocationManager.GPS_PROVIDER && loc.time - previo.time < 2 * 60 * 1000L) return
        if (loc.hasAccuracy() && loc.accuracy > 150f) return
        ultimoVisto = loc
        val ult = ultimoGuardado
        val ahora = System.currentTimeMillis()
        if (ult == null || ult.distanceTo(loc) >= MOVIDO_M || ahora - ultimoGuardadoMs >= CADA_MS) {
            guardar(loc)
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
        ultimoGuardado = loc
        ultimoGuardadoMs = System.currentTimeMillis()
    }

    private fun enviar() {
        val token = Ajustes.token(this) ?: return
        red.execute {
            var vueltas = 0
            while (vueltas < 20) { // hasta 4000 puntos por vez
                vueltas++
                val lineas = cola.primeros(200)
                if (lineas.isEmpty()) break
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
                    con.disconnect()
                    c
                } catch (e: Exception) {
                    -1
                }
                when {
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
            val canal = NotificationChannel(CANAL, "Ubicación en la finca", NotificationManager.IMPORTANCE_LOW)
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
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .build()
    }

    private fun actualizarNotificacion() {
        val nm = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        try { nm.notify(NOTIF_ID, notificacion()) } catch (_: Exception) {}
    }
}
