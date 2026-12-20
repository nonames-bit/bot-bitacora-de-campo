"""GPS de operarios: rastro con los últimos puntos, potreros sin el ir y
venir del lindero y potreros sin lectura satelital en gris."""
from datetime import date

from src.db.database import secuencia_potreros_estable
from src.engine.mapa_data import COLOR_SIN_LECTURA, datos_mapa_finca

_WKT = "POLYGON((-74.07 3.39, -74.06 3.39, -74.06 3.40, -74.07 3.40, -74.07 3.39))"


def _pt(pot, lat=3.406265, lon=-74.093984, hora="10:00:00"):
    return {"potrero_nombre": pot, "lat": lat, "lon": lon, "hora": hora}


def test_ir_y_venir_en_el_lindero_no_cuenta_como_cambio_de_potrero():
    # Caso real (19-dic): parado en el corral, el GPS pasó 10 puntos seguidos
    # a CASA ABAJO moviéndose 3-4 m y volvió.
    pts = [_pt("CORRAL", hora="10:18:02")]
    pts += [_pt("CASA ABAJO", lat=3.406259 + k * 0.000001, lon=-74.093945, hora=f"10:18:{3 + k:02d}") for k in range(10)]
    pts += [_pt("CORRAL", lat=3.406266, lon=-74.093949, hora="10:18:13"), _pt("CORRAL", hora="10:18:14")]
    sec = secuencia_potreros_estable(pts)
    assert [s["potrero"] for s in sec] == ["CORRAL"]


def test_cambio_real_de_potrero_si_se_registra():
    pts = [
        _pt("CORRAL", hora="10:00:00"),
        _pt("GUAYABAL", lat=3.4070, hora="10:05:00"),
        _pt("GUAYABAL", lat=3.4071, hora="10:06:00"),
    ]
    sec = secuencia_potreros_estable(pts)
    assert [(s["potrero"], s["hora"]) for s in sec] == [("CORRAL", "10:00:00"), ("GUAYABAL", "10:05:00")]


def test_un_solo_punto_lejos_cuenta_como_cambio():
    # Con pings cada 3 min puede haber un solo punto en un potrero: si está
    # lejos del anterior es movimiento real.
    pts = [_pt("CORRAL"), _pt("LA LOMA", lat=3.4080, hora="10:03:00"), _pt("CORRAL", hora="10:06:00")]
    assert [s["potrero"] for s in secuencia_potreros_estable(pts)] == ["CORRAL", "LA LOMA", "CORRAL"]


def test_rutas_del_dia_traen_los_ultimos_puntos_no_los_primeros(db):
    hoy = date.today().isoformat()
    for i in range(30):
        db.execute(
            "INSERT INTO telemetria_gps (user_id, usuario_nombre, rol, fecha, hora, lat, lon) "
            "VALUES (1, 'Andres', 'TRABAJADOR', ?, ?, 3.4, -74.0)",
            (hoy, f"{6 + i // 60:02d}:{i % 60:02d}:00"),
        )
    pts = db.listar_telemetria_gps(fecha=hoy, limite=10)
    horas = [p["hora"] for p in pts]
    assert horas == sorted(horas)
    assert horas[-1] == "06:29:00"
    assert horas[0] == "06:20:00"


def test_potrero_sin_lectura_satelital_va_en_gris(db):
    pid = db.registrar_potrero(nombre="Sin Satelite", area_has=5.0)
    db.execute(
        "UPDATE potreros SET geom_wkt_4326 = ?, centroide_lat = 3.395, centroide_lon = -74.065 WHERE id = ?",
        (_WKT, pid),
    )
    res = datos_mapa_finca(db)
    props = {f["properties"]["nombre"]: f["properties"] for f in res["potreros_geojson"]["features"]}
    assert props["Sin Satelite"]["color_ndvi"] == COLOR_SIN_LECTURA
    assert props["Sin Satelite"]["categoria_ndvi"] == "SIN LECTURA"
