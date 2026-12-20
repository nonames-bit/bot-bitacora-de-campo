package co.ganaderiaja.bitacora

import android.content.Context
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/**
 * Puntos GPS pendientes de mandar, uno por línea (JSON) en un archivo del
 * celular. Sin señal se acumulan y se mandan después con su fecha y hora.
 */
class Cola(ctx: Context) {
    private val archivo = File(ctx.filesDir, "puntos_pendientes.jsonl")
    private val maxPuntos = 20000 // ~2 semanas a 1 punto cada 3 min

    @Synchronized
    fun agregar(p: JSONObject) {
        archivo.appendText(p.toString() + "\n")
        recortarSiHaceFalta()
    }

    @Synchronized
    fun primeros(n: Int): List<String> {
        if (!archivo.exists()) return emptyList()
        return archivo.useLines { it.filter { l -> l.isNotBlank() }.take(n).toList() }
    }

    @Synchronized
    fun quitarPrimeros(n: Int) {
        if (!archivo.exists()) return
        val resto = archivo.readLines().filter { it.isNotBlank() }.drop(n)
        archivo.writeText(if (resto.isEmpty()) "" else resto.joinToString("\n", postfix = "\n"))
    }

    @Synchronized
    fun tamano(): Int = if (!archivo.exists()) 0 else archivo.useLines { it.count { l -> l.isNotBlank() } }

    @Synchronized
    fun vaciar() {
        archivo.delete()
    }

    private fun recortarSiHaceFalta() {
        val lineas = archivo.readLines().filter { it.isNotBlank() }
        if (lineas.size > maxPuntos) {
            archivo.writeText(lineas.takeLast(maxPuntos).joinToString("\n", postfix = "\n"))
        }
    }

    fun comoLote(lineas: List<String>): String {
        val arr = JSONArray()
        lineas.forEach { runCatching { arr.put(JSONObject(it)) } }
        return JSONObject().put("puntos", arr).toString()
    }
}
