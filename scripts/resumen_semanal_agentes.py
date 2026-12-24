"""Resumen de la semana en la consola. Solo lee la base; no envía nada.

Es el mismo resumen de la app (Más → Resumen de la semana) y del aviso de
los lunes. Por reglas, salvo que se pida --con-ia (o RESUMEN_SEMANAL_IA=1).

    python scripts/resumen_semanal_agentes.py --db data/bitacora.db --ver-pasos
"""
from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="Resumen semanal del hato con agentes (solo lectura)")
    p.add_argument("--db", default=os.getenv("BITACORA_DB", str(RAIZ / "data" / "bitacora.db")))
    p.add_argument("--hoy", type=date.fromisoformat, help="Fecha de corte AAAA-MM-DD")
    p.add_argument("--con-ia", action="store_true", help="Usa los agentes con IA (los datos van al proveedor)")
    p.add_argument("--sin-ia", action="store_true", help="Solo reglas, aunque RESUMEN_SEMANAL_IA esté prendido")
    p.add_argument("--ver-pasos", action="store_true", help="Muestra qué decidió cada agente")
    args = p.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if not Path(args.db).exists():
        print(f"No existe la base: {args.db}")
        return 1
    try:
        from dotenv import load_dotenv
        load_dotenv(RAIZ / ".env")
    except ImportError:
        pass

    from src.agentes.resumen_semanal import armar_resumen, formatear, ia_activada, modelo_configurado
    from src.db.database import Database

    db = Database(args.db)
    try:
        db.conn.execute("PRAGMA query_only = ON;")  # SQLite rechaza cualquier escritura
        con_ia = (args.con_ia or ia_activada()) and not args.sin_ia
        r = armar_resumen(db, args.hoy, modelo_configurado() if con_ia else None)
    finally:
        db.close()
    print(formatear(r))
    if args.ver_pasos:
        print("\n--- Pasos de cada agente ---")
        for nombre, pasos in r["pasos"].items():
            print(f"{nombre}: " + " -> ".join(pasos))
            for d in r["descartados"].get(nombre, []):
                print(f"   descartado por el revisor: {d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
