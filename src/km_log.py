"""Tabela de quilometragem do tenis, gravada em CSV + resumo TXT legivel.

Arquivos (ambos em data/, volume persistente no Docker):

  - leili_km_history.csv : a "tabela" (uma linha por dia com corrida):
        date,equipment_id,equipment_name,km_total,km_delta,n_workouts
        2026-12-09,1310713,Leili 1.0,500.66,0.00,42

  - leili_km_history.txt : o mesmo em texto facil de ler:
        09/12/26   500,66 km   (+0,00 | 42 treinos)  Leili 1.0
        10/12/26   510,66 km   (+10,00 | 43 treinos) Leili 1.0

Regras:
  - Uma linha por dia; corridas no mesmo dia atualizam a linha do dia.
  - km_total vem SEMPRE do TrainingPeaks (actualDistance do equipamento),
    entao e a fonte da verdade: nunca desanda, nunca duplica.
  - Se o TP devolver um valor MENOR que o ultimo registrado, o ultimo e
    mantido (contador de tenis nao anda para tras).
  - Escrita atomica (arquivo .tmp + rename): nunca corrompe.
"""

from __future__ import annotations

import csv
import logging
import os
import threading
from datetime import date, datetime, timezone

from .config import config

log = logging.getLogger("bot_corrida.km_log")

_lock = threading.Lock()

CSV_FILE = os.path.join(config.data_dir, "leili_km_history.csv")
TXT_FILE = os.path.join(config.data_dir, "leili_km_history.txt")

COLUMNS = ["date", "equipment_id", "equipment_name", "km_total", "km_delta", "n_workouts"]


def _local_day() -> str:
    """Dia local da maquina (America/Sao_Paulo na VPS)."""
    return date.today().isoformat()


# ---------------------------------------------------------------- leitura

def read_rows() -> list[dict]:
    """Linhas do CSV como dicts; [] se o arquivo ainda nao existe."""
    if not os.path.exists(CSV_FILE):
        return []
    with open(CSV_FILE, "r", encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def _last_row_for(equipment_id: str) -> dict | None:
    """Ultima linha ja gravada para o equipamento dado."""
    rows = [r for r in read_rows() if r.get("equipment_id") == str(equipment_id)]
    return rows[-1] if rows else None


# ---------------------------------------------------------------- escrita

def _write_rows(rows: list[dict]) -> None:
    os.makedirs(config.data_dir, exist_ok=True)
    tmp = CSV_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(tmp, CSV_FILE)
    _write_readable(rows)


def _write_readable(rows: list[dict]) -> None:
    """Gera o .txt legivel a partir das linhas do CSV."""
    lines = []
    for r in rows:
        try:
            d = date.fromisoformat(str(r.get("date", ""))[:10])
            d_txt = f"{d.day:02d}/{d.month:02d}/{d.year % 100:02d}"
        except ValueError:
            d_txt = str(r.get("date", ""))
        km = float(r.get("km_total") or 0)
        delta = float(r.get("km_delta") or 0)
        n = int(float(r.get("n_workouts") or 0))
        lines.append(
            f"{d_txt}  {km:8.2f} km  (+{delta:6.2f} | {n} treinos)  {r.get('equipment_name', '')}"
        )
    tmp = TXT_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + ("\n" if lines else ""))
    os.replace(tmp, TXT_FILE)


# ---------------------------------------------------------------- atualizacao

def upsert(equipment_id, equipment_name: str, km_total: float, n_workouts: int) -> dict:
    """Grava/atualiza a linha de HOJE com a quilometragem atual do tenis.

    - Corridas novas no mesmo dia => atualiza a linha de hoje (nao duplica).
    - km_total menor que o ultimo registrado => mantem o maior (nao regride).
    - km_delta e sempre a diferenca entre a linha de hoje e a ANTERIOR.

    Retorna {"date", "km_total", "km_delta", "n_workouts", "changed", "message"}.
    """
    with _lock:
        today = _local_day()
        eid = str(equipment_id)
        rows = read_rows()

        # Linha anterior (qualquer dia, inclusive hoje) deste equipamento:
        prev = _last_row_for(eid)
        prev_km = float(prev.get("km_total") or 0) if prev else 0.0
        prev_day = str(prev.get("date"))[:10] if prev else None

        # Protecao: contador de tenis nao anda para tras.
        if prev and km_total < prev_km:
            original = km_total
            km_total = prev_km
            if n_workouts < int(prev.get("n_workouts") or 0):
                n_workouts = int(prev.get("n_workouts") or 0)
            log.warning(
                "TP devolveu km menor que o registrado (%.2f < %.2f); mantido o maior.",
                original, prev_km,
            )

        # Delta = hoje menos a ULTIMA LINHA DE UM DIA ANTERIOR deste tenis.
        prev_other_day = None
        for r in rows:
            if r.get("equipment_id") == eid and str(r.get("date"))[:10] != today:
                prev_other_day = r
        base_km = float(prev_other_day.get("km_total") or 0) if prev_other_day else 0.0
        delta = max(km_total - base_km, 0.0)

        # Ja existe linha de hoje para este tenis? Atualiza; senao, anexa.
        today_row = None
        for r in rows:
            if r.get("date") == today and r.get("equipment_id") == eid:
                today_row = r
                break

        if today_row is not None:
            changed = (
                float(today_row.get("km_total") or 0) != km_total
                or int(float(today_row.get("n_workouts") or 0)) != n_workouts
            )
            today_row["km_total"] = f"{km_total:.2f}"
            today_row["km_delta"] = f"{delta:.2f}"
            today_row["n_workouts"] = str(n_workouts)
            today_row["equipment_name"] = equipment_name
            msg = f"Linha de hoje ({today}) atualizada: {km_total:.2f} km."
        else:
            changed = True
            rows.append({
                "date": today,
                "equipment_id": eid,
                "equipment_name": equipment_name,
                "km_total": f"{km_total:.2f}",
                "km_delta": f"{delta:.2f}",
                "n_workouts": str(n_workouts),
            })
            rows.sort(key=lambda r: (r.get("date", ""), r.get("equipment_id", "")))
            msg = f"Novo registro ({today}): {km_total:.2f} km (+{delta:.2f})."

        _write_rows(rows)
        return {
            "date": today,
            "km_total": km_total,
            "km_delta": delta,
            "n_workouts": n_workouts,
            "changed": changed,
            "message": msg,
        }


# ---------------------------------------------------------------- consulta

def summary() -> str:
    """Resumo de uma linha para o log/Telegram."""
    rows = read_rows()
    if not rows:
        return "Tabela de km do tenis: vazia ainda."
    r = rows[-1]
    return (
        f"Tabela de km do tenis ({r.get('equipment_name')}): "
        f"{float(r.get('km_total') or 0):.2f} km em {str(r.get('date'))[:10]} "
        f"(+{float(r.get('km_delta') or 0):.2f} km, {r.get('n_workouts')} treinos)"
    )


def latest_snapshot() -> dict:
    """Ultimo registro: {"date", "km_total", "equipment_id", "equipment_name"}."""
    rows = read_rows()
    if not rows:
        return {"date": None, "km_total": 0.0, "equipment_id": None, "equipment_name": None}
    r = rows[-1]
    return {
        "date": str(r.get("date"))[:10],
        "km_total": float(r.get("km_total") or 0),
        "equipment_id": r.get("equipment_id"),
        "equipment_name": r.get("equipment_name"),
    }
