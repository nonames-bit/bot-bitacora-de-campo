"""Resumen semanal con agentes. Solo lee la base; no envía nada.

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
    p.add_argument("--sin-ia", action="store_true", help="Solo reglas, sin llamar al modelo")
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

    from src.agentes.resumen_semanal import coordinar, formatear, modelo_configurado
    from src.db.database import Database

    db = Database(args.db)
    try:
        db.conn.execute("PRAGMA query_only = ON;")  # SQLite rechaza cualquier escritura
        r = coordinar(db, args.hoy, None if args.sin_ia else modelo_configurado())
    finally:
        db.close()
    print(formatear(r))
    if args.ver_pasos:
        print("\n--- Pasos de cada agente ---")
        for res in r["resultados"]:
            print(f"{res.agente.nombre}: " + " -> ".join(res.pasos))
            for d in res.descartados:
                print(f"   descartado por el revisor: {d}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
