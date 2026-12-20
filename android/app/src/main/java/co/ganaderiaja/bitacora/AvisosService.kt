package co.ganaderiaja.bitacora

import com.google.firebase.messaging.FirebaseMessagingService
import com.google.firebase.messaging.RemoteMessage

/** Recibe los avisos de Firebase, con la app abierta o cerrada. */
class AvisosService : FirebaseMessagingService() {
    override fun onMessageReceived(mensaje: RemoteMessage) {
        val datos = mensaje.data
        if (datos.isNotEmpty()) {
            Avisos.mostrar(this, datos)
        } else {
            mensaje.notification?.let { n ->
                Avisos.mostrar(this, mapOf("titulo" to (n.title ?: "Bitácora JA"), "cuerpo" to (n.body ?: "")))
            }
        }
    }

    override fun onNewToken(codigo: String) {
        // Google cambió el código de este celular: avisarle al servidor.
        Thread { Avisos.anotarCodigo(applicationContext, codigo) }.start()
    }
}
