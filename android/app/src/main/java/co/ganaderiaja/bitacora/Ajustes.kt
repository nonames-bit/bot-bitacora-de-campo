package co.ganaderiaja.bitacora

import android.content.Context

/** Código del celular y persona vinculada (los guarda la bitácora al entrar). */
object Ajustes {
    private const val ARCHIVO = "bitacora"

    private fun prefs(ctx: Context) = ctx.getSharedPreferences(ARCHIVO, Context.MODE_PRIVATE)

    fun token(ctx: Context): String? = prefs(ctx).getString("token", null)
    fun usuario(ctx: Context): String = prefs(ctx).getString("usuario", "") ?: ""
    fun nombre(ctx: Context): String = prefs(ctx).getString("nombre", "") ?: ""

    fun guardar(ctx: Context, token: String, usuario: String, nombre: String) {
        prefs(ctx).edit().putString("token", token).putString("usuario", usuario)
            .putString("nombre", nombre).apply()
    }

    fun borrar(ctx: Context) {
        prefs(ctx).edit().remove("token").remove("usuario").remove("nombre").apply()
    }

    /** Solo los operarios comparten la ubicación en segundo plano (lo dice la bitácora). */
    fun rastrear(ctx: Context): Boolean = prefs(ctx).getBoolean("rastrear", false)
    fun ponerRastreo(ctx: Context, si: Boolean) = prefs(ctx).edit().putBoolean("rastrear", si).apply()

    fun yaPidioBateria(ctx: Context): Boolean = prefs(ctx).getBoolean("pidio_bateria", false)
    fun marcarPidioBateria(ctx: Context) = prefs(ctx).edit().putBoolean("pidio_bateria", true).apply()
    fun yaPidioSiempre(ctx: Context): Boolean = prefs(ctx).getBoolean("pidio_siempre", false)
    fun marcarPidioSiempre(ctx: Context) = prefs(ctx).edit().putBoolean("pidio_siempre", true).apply()
}
