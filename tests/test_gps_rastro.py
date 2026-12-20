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


def _poner_lindero(db, pid, lat0, lon0, d=0.002):
    wkt = f"POLYGON(({lon0} {lat0}, {lon0 + d} {lat0}, {lon0 + d} {lat0 + d}, {lon0} {lat0 + d}, {lon0} {lat0}))"
    db.execute("UPDATE potreros SET geom_wkt_4326=?, centroide_lat=?, centroide_lon=? WHERE id=?",
               (wkt, lat0 + d / 2, lon0 + d / 2, pid))


def test_informe_del_dia_tiempo_por_potrero_y_potreros_sin_visita(db):
    from src.engine.informe_rondas import informe_rondas_dia

    hoy = date.today().isoformat()
    loma = db.registrar_potrero(nombre="LA LOMA", area_has=5.0)
    bajo = db.registrar_potrero(nombre="EL BAJO", area_has=5.0)
    vacio = db.registrar_potrero(nombre="VACIO", area_has=5.0)
    _poner_lindero(db, loma, 3.4050, -74.0950)
    _poner_lindero(db, bajo, 3.4100, -74.0950)
    _poner_lindero(db, vacio, 3.4150, -74.0950)
    db.registrar_animal("V1", sexo="Hembra", estado="ACTIVO")
    db.registrar_animal("V2", sexo="Hembra", estado="ACTIVO")
    db.registrar_animal("V3", sexo="Hembra", estado="VENDIDO")
    db.execute("UPDATE animales SET potrero_id=? WHERE tag='V1'", (loma,))
    db.execute("UPDATE animales SET potrero_id=? WHERE tag='V2'", (bajo,))
    db.execute("UPDATE animales SET potrero_id=? WHERE tag='V3'", (vacio,))

    # Andrés: 06:00-06:30 en LA LOMA cada 3 min, luego 2 h sin datos.
    for k in range(11):
        db.registrar_telemetria_gps(user_id=7, usuario_nombre="Andres", rol="TRABAJADOR",
                                    lat=3.4060, lon=-74.0940, fecha=hoy, hora=f"06:{k * 3:02d}:00")
    db.registrar_telemetria_gps(user_id=7, usuario_nombre="Andres", rol="TRABAJADOR",
                                lat=3.4061, lon=-74.0940, fecha=hoy, hora="08:30:00")

    inf = informe_rondas_dia(db, hoy)
    assert inf["potreros_con_ganado"] == 2  # VACIO solo tiene un vendido
    assert [p["nombre"] for p in inf["potreros_con_ganado_sin_visita"]] == ["EL BAJO"]
    andres = inf["personas"][0]
    assert andres["nombre"] == "Andres"
    assert andres["potreros_con_ganado_visitados"] == 1
    loma_reg = [lg for lg in andres["lugares"] if lg["potrero"] == "LA LOMA"][0]
    assert loma_reg["minutos"] == 30
    assert andres["huecos"] == [{"desde": "06:30", "hasta": "08:30", "minutos": 120}]


def test_informe_cuenta_la_ronda_guardada_como_visita(db):
    from src.engine.informe_rondas import informe_rondas_dia

    hoy = date.today().isoformat()
    bajo = db.registrar_potrero(nombre="EL BAJO", area_has=5.0)
    _poner_lindero(db, bajo, 3.4100, -74.0950)
    db.registrar_animal("V2", sexo="Hembra", estado="ACTIVO")
    db.execute("UPDATE animales SET potrero_id=? WHERE tag='V2'", (bajo,))
    db.execute(
        "INSERT INTO rondas_campo (user_id, usuario_nombre, fecha, hora, lat, lon, potrero_id, potrero_nombre) "
        "VALUES (7, 'Andres', ?, '07:00:00', 3.411, -74.094, ?, 'EL BAJO')", (hoy, bajo))
    inf = informe_rondas_dia(db, hoy)
    assert inf["potreros_con_ganado_sin_visita"] == []
    assert len(inf["personas"][0]["rondas"]) == 1
