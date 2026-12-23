"""Resumen corto de un animal para confirmar el arete al registrar un evento.

Jaime (2026-11-28): al escribir el arete en Registrar quiere ver, ahí mismo,
qué animal es (edad, estado, preñez, ordeño, potrero...) sin ir a la Ficha
y volver. Se arma desde la misma ficha (``datos_ficha_animal``) para que los
estados digan exactamente lo mismo que la Ficha, pero solo con lo necesario.

Es una consulta puntual por arete: devuelve también animales vendidos o
muertos (para avisar que ya no están en el hato), como las fichas.
"""
from __future__ import annotations

from typing import Any, Optional

try:
    from .dashboard_data import datos_ficha_animal
except ImportError:  # ejecución directa
    from src.engine.dashboard_data import datos_ficha_animal  # type: ignore

# Estados reproductivos que no dicen nada útil en el resumen (machos,
# terneras en crecimiento, bajas): no se muestran.
_REPRO_SIN_INTERES = {"TORO_REPRODUCTOR", "MACHO", "MACHO_ACTIVO", "CRECIMIENTO", "BAJA", "SIN_DATOS"}


def _chip(estado: Any) -> Optional[dict[str, str]]:
    if not isinstance(estado, dict) or not estado.get("badge"):
        return None
    return {"texto": str(estado["badge"]), "color": str(estado.get("color") or "gris"),
            "detalle": str(estado.get("detalle") or estado.get("titulo") or "")}


def resumen_animal(db, tag: str) -> dict[str, Any]:
    t = str(tag or "").strip()
    if not t:
        return {"existe": False, "tag": t}
    f = datos_ficha_animal(db, t)
    if not f.get("existe"):
        return {"existe": False, "tag": t}

    estado = str(f.get("estado") or "").upper() or None
    out: dict[str, Any] = {
        "existe": True,
        "tag": f.get("tag"),
        "nombre": f.get("nombre"),
        "sexo": f.get("sexo"),
        "raza": f.get("raza"),
        "estado": estado,
        "fecha_nacimiento": f.get("fecha_nacimiento"),
        "edad": f.get("edad_str") if f.get("edad_str") not in (None, "S/D") else None,
        "categoria": f.get("categoria_sg"),
        "potrero": f.get("potrero") if f.get("potrero_id") else None,
        "en_retiro": bool(f.get("en_retiro")),
        "fisio": _chip(f.get("estado_fisiologico")),
        "repro": None,
        "ultimo_peso": None,
        "ultimo_parto": None,
        "cria_al_pie": None,
        "huerfana_de": (f.get("huerfana") or {}).get("madre"),
        # Para saltar a la madre desde el resumen (Jaime, 2026-11-28).
        "madre": (f.get("madre") or {}).get("tag") if isinstance(f.get("madre"), dict) else None,
        "foto": None,
        "baja": None,
        "para_descarte": bool(f.get("para_descarte")),
        "descarte_motivo": f.get("descarte_motivo"),
        "cuartos": f.get("cuartos_funcionales"),
    }
    er = f.get("estado_reproductivo") or {}
    if isinstance(er, dict) and er.get("codigo") not in _REPRO_SIN_INTERES:
        out["repro"] = _chip(er)

    up = f.get("ultimo_peso") or {}
    if up.get("peso_kg") is not None:
        out["ultimo_peso"] = {"kg": up.get("peso_kg"), "fecha": up.get("fecha")}
    parto = f.get("ultimo_parto") or {}
    if parto.get("fecha"):
        out["ultimo_parto"] = parto.get("fecha")
    fotos = f.get("fotos") or []
    if fotos and isinstance(fotos[0], dict) and fotos[0].get("url"):
        out["foto"] = fotos[0]["url"]

    if estado in ("VENDIDO", "MUERTO", "DESCARTADO"):
        fecha = (f.get("muerte") or {}).get("fecha") if estado == "MUERTO" else (f.get("venta") or {}).get("fecha")
        out["baja"] = {"estado": estado, "fecha": fecha}
        out["en_retiro"] = False
        out["para_descarte"] = False
    elif estado == "ACTIVO":
        try:
            cria = db.cria_activa_de_madre(out["tag"])
        except Exception:
            cria = None
        if cria:
            out["cria_al_pie"] = cria.get("tag")
    return out
