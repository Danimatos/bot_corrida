"""Acompanhamento da quilometragem do tenis no TrainingPeaks.

Fluxo: consulta o endpoint de equipamentos do TP
(GET /fitness/v1/athletes/{id}/equipment — campo 'actualDistance' em METROS),
localiza o tenis acompanhado (SHOE_WATCH no .env, padrao "Leili 1.0") e grava
a linha do dia na tabela via km_log. Usado por:
  - track_leili.py (CLI manual);
  - main.py (job agendado + gancho pos-upload de treino concluido).

Economia de chamadas: a contagem de treinos vinculados ao tenis (coluna
informativa da tabela) so e feita quando a quilometragem mudou em relacao ao
que ja esta gravado para o dia.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta

from . import km_log, tp_api
from .config import config
from .notify import escape_html, send_telegram_msg

log = logging.getLogger("bot_corrida.shoe_km")


def watched_names() -> list[str]:
    """Nomes acompanhados, do .env (config.shoe_watch), separados por virgula."""
    raw = (config.shoe_watch or "Leili 1.0").strip() or "Leili 1.0"
    return [p.strip() for p in raw.split(",") if p.strip()]


def fetch_equipment() -> list[dict]:
    """Lista de equipamentos (tenis/bikes) do atleta no TrainingPeaks."""
    aid = tp_api.config.tp_athlete_id
    resp = tp_api._request("GET", f"/fitness/v1/athletes/{aid}/equipment")
    if resp.status_code != 200:
        raise RuntimeError(
            f"TP respondeu {resp.status_code} ao listar equipamentos: {resp.text[:200]}"
        )
    data = resp.json()
    return data if isinstance(data, list) else data.get("equipment", [])


def _match(name: str, wanted: str) -> bool:
    n = str(name or "").strip().lower()
    w = wanted.strip().lower()
    return n == w or (w.split()[0] in n if w else False)


def find_watched(items: list[dict]) -> dict | None:
    """Localiza o primeiro tenis da lista de acompanhamento."""
    names = watched_names()
    for wanted in names:  # 1) nome exato tem prioridade
        for e in items:
            if str(e.get("name") or "").strip().lower() == wanted.lower():
                return e
    for wanted in names:  # 2) depois, nome contendo o apelido
        for e in items:
            if _match(e.get("name"), wanted):
                return e
    return None


def count_workouts_for_shoe(equipment_id, since: date | None = None, since_days: int = 400) -> int:
    """Quantos treinos do calendario estao vinculados a este tenis.

    'since' (padrao: data de compra do tenis) define o inicio da contagem,
    para o numero nao variar conforme a janela desliza. Falha silenciosa.
    """
    try:
        aid = tp_api.config.tp_athlete_id
        end = date.today()
        start = since or (end - timedelta(days=since_days))
        resp = tp_api._request(
            "GET",
            f"/fitness/v6/athletes/{aid}/workouts/{start.isoformat()}/{end.isoformat()}",
        )
        if resp.status_code != 200:
            return 0
        data = resp.json()
        workouts = data if isinstance(data, list) else data.get("workouts", [])
        return sum(
            1 for w in workouts
            if w.get("equipmentShoeId") == equipment_id
            or str(w.get("equipmentShoeId")) == str(equipment_id)
        )
    except Exception as e:
        log.warning("Nao consegui contar treinos do tenis: %s", e)
        return 0


def _purchase_date(shoe: dict) -> date | None:
    """Data de compra do equipamento (campo dateOfPurchase do TP), se houver."""
    raw = str(shoe.get("dateOfPurchase") or "")[:10]
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def update_one_shoe(shoe: dict, *, notify: bool = True) -> dict:
    """Grava a linha de hoje para um equipamento e retorna o resultado.

    - km igual ao ja gravado hoje => nao reconta treinos nem notifica.
    - km mudou (ou e o primeiro registro do dia) => reconta os treinos
      vinculados e grava; notifica no Telegram se notify=True.
    """
    km = (shoe.get("actualDistance") or 0) / 1000.0
    name = str(shoe.get("name") or "tenis")
    eid = shoe.get("equipmentId")
    today = km_log._local_day()

    # Ja gravou hoje exatamente esse km? Entao nada a fazer (evita recontar).
    for r in km_log.read_rows():
        if r.get("equipment_id") == str(eid) and str(r.get("date"))[:10] == today:
            if abs(float(r.get("km_total") or 0) - round(km, 2)) < 0.005:
                log.info("Tenis %s: sem mudanca (%.2f km); tabela em dia.", name, km)
                return {
                    "date": today, "km_total": km, "km_delta": 0.0,
                    "n_workouts": int(float(r.get("n_workouts") or 0)),
                    "changed": False,
                    "message": f"Sem mudanca: {km:.2f} km (ja registrado hoje).",
                }
            break  # mudou: segue para regravar

    n_workouts = count_workouts_for_shoe(eid, since=_purchase_date(shoe))
    res = km_log.upsert(
        equipment_id=eid,
        equipment_name=name,
        km_total=km,
        n_workouts=n_workouts,
    )
    log.info("Tenis %s: %s", name, res["message"])

    if res["changed"] and notify:
        try:
            send_telegram_msg(
                f"👟 <b>{escape_html(name)}</b> — {km:.2f} km acumulados\n"
                f"📅 {res['date']} | +{res['km_delta']:.2f} km no dia "
                f"({res['n_workouts']} treinos no total)"
            )
        except Exception as e:
            log.warning("Falha ao notificar Telegram sobre km do tenis: %s", e)
    return res


def update_watched_shoes(*, notify: bool = True) -> list[dict]:
    """Atualiza a tabela para todos os tenis acompanhados. Usado pelo job."""
    items = fetch_equipment()
    results = []
    for wanted in watched_names():
        shoe = next((e for e in items if _match(e.get("name"), wanted)), None)
        if shoe is None:
            log.warning("Tenis '%s' nao encontrado no TP.", wanted)
            continue
        results.append(update_one_shoe(shoe, notify=notify))
    return results
