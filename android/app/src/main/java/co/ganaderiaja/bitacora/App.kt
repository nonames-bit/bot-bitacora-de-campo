package co.ganaderiaja.bitacora

import android.app.Application

/** Inicia Firebase antes que nada, para que un aviso que llega con la app
 *  cerrada encuentre todo listo. */
class App : Application() {
    override fun onCreate() {
        super.onCreate()
        Avisos.iniciarFirebase(this)
    }
}
