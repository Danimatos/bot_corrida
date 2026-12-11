"""Consulta o TrainingPeaks: quilometragem acumulada do tenis "Leili 1.0".

Endpoint descoberto no projeto open-source trainingpeaks-mcp:
    GET /fitness/v1/athletes/{athleteId}/equipment
Retorna lista de equipamentos (bikes e tenis) com o campo 'distance' em
METROS (distancia acumulada pelo TP em cada item).
"""
import json
import logging
import sys

sys.path.insert(0, r"D:\desenvolvimento\bot_corrida")

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

from src import tp_api  # noqa: E402


def main() -> int:
    aid = tp_api.config.tp_athlete_id
    resp = tp_api._request("GET", f"/fitness/v1/athletes/{aid}/equipment")
    print(f"Status: {resp.status_code}")
    if resp.status_code != 200:
        print("Corpo:", resp.text[:500])
        return 1

    items = resp.json()
    print(f"Total de equipamentos: {len(items)}\n")

    print(f"{'ID':<10} {'Nome':<30} {'Marca':<15} {'Km acumulado':>12} {'Aposentado':>10}")
    print("-" * 80)
    for e in items:
        etype = "bike" if e.get("equipmentType") == 1 else "shoe"
        # 'actualDistance' em metros e a distancia realmente rodada;
        # 'distance' pode vir zerado na listagem
        actual_m = e.get("actualDistance") or 0
        km = actual_m / 1000.0
        print(
            f"{str(e.get('equipmentId')):<10} {str(e.get('name')):<30} "
            f"{str(e.get('brand') or ''):<15} {km:>12.2f} {str(bool(e.get('retired'))):>10}"
        )

    # Busca o Leili 1.0
    print("\n=== BUSCA PELO 'LEILI 1.0' ===")
    leili = [
        e for e in items
        if "leili" in json.dumps(e, ensure_ascii=False).lower()
    ]
    if leili:
        for e in leili:
            actual_m = e.get("actualDistance") or 0
            km = actual_m / 1000.0
            start_km = (e.get("startingDistance") or 0) / 1000.0
            print(json.dumps(e, indent=2, ensure_ascii=False))
            print(f"\n>>> NOME: {e.get('name')}")
            print(f">>> KM ACUMULADOS NO TP: {km:,.2f} km")
            if actual_m:
                print(f">>> (em metros: {int(actual_m):,})")
            if start_km:
                print(f">>> (distancia inicial cadastrada: {start_km:.2f} km)")
            if e.get("maxDistance"):
                print(f">>> Limite para aposentadoria: {e['maxDistance']/1000:.2f} km")
            print(f">>> Data de compra: {e.get('dateOfPurchase')}")
            print(f">>> Aposentado: {bool(e.get('retired'))}")
    else:
        print("Nenhum equipamento com 'Leili' no nome/brand/modelo.")
        print("Lista completa acima para identificacao manual.")

    return 0


if __name__ == "__main__":
    sys.exit(main())
