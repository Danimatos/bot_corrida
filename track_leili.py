"""track_leili.py — Atualiza a tabela de km do tenis acompanhado (padrao: Leili 1.0).

Uso:
    python track_leili.py                 # consulta o TP e atualiza a tabela
    python track_leili.py --check         # so consulta e mostra, sem gravar
    python track_leili.py --no-telegram   # atualiza sem notificar o Telegram

Saidas:
    data/leili_km_history.csv  -> a tabela (uma linha por dia; fonte de verdade)
    data/leili_km_history.txt  -> a mesma coisa em texto legivel

A quilometragem vem do campo 'actualDistance' do equipamento no TrainingPeaks
(GET /fitness/v1/athletes/{id}/equipment), que ja confere com a soma das
corridas vinculadas ao tenis (500,66 km em 42 treinos ate 08/12/2026).
"""
from __future__ import annotations

import argparse
import sys

from src import shoe_km


def main() -> int:
    ap = argparse.ArgumentParser(description="Atualiza a tabela de km do tenis no TP.")
    ap.add_argument("--check", action="store_true",
                    help="apenas consulta e exibe, sem gravar na tabela")
    ap.add_argument("--no-telegram", action="store_true",
                    help="nao notifica o Telegram")
    args = ap.parse_args()

    items = shoe_km.fetch_equipment()
    shoe = shoe_km.find_watched(items)
    if not shoe:
        print("Nao encontrei o tenis acompanhado:", shoe_km.watched_names())
        print("Equipamentos no TP:")
        for e in items:
            km = (e.get("actualDistance") or 0) / 1000.0
            print(f"  {e.get('equipmentId'):<10} {e.get('name'):<28} {km:9.2f} km")
        return 1

    km = (shoe.get("actualDistance") or 0) / 1000.0
    print(f"Tenis: {shoe.get('name')} (ID {shoe.get('equipmentId')})")
    print(f"Quilometragem no TrainingPeaks: {km:.2f} km")

    if args.check:
        print("\n(--check: nada foi gravado)")
        return 0

    res = shoe_km.update_one_shoe(shoe, notify=not args.no_telegram)
    print(res["message"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
