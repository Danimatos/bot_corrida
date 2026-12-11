"""Cliente da API oficial do Intervals.icu (https://intervals.icu/api/v1).

Autenticacao: HTTP Basic Auth com usuario literal "API_KEY" e senha igual a
chave de API (gerada em Settings -> Developer Settings do Intervals.icu).
"""
import base64
import logging
from datetime import datetime, timedelta, timezone

import requests

from . import workout_builder
from .config import config
from .tp_api import activity_kind

log = logging.getLogger("bot_corrida.intervals")

BASE_URL = "https://intervals.icu/api/v1"
TIMEOUT = 60  # uploads de .fit embutidos em JSON podem demorar

# User-Agent explicito: o Cloudflare do Intervals.icu pode desafiar/bloquear
# clientes com User-Agent padrao de biblioteca HTTP.
HEADERS = {
    "User-Agent": "bot-corrida/1.0 (TrainingPeaks<->Intervals sync)",
    "Accept": "application/json",
}


def _auth():
    """Basic Auth do Intervals.icu: usuario literal 'API_KEY', senha = chave."""
    return ("API_KEY", config.intervals_api_key)


def _get(path: str, **kwargs) -> requests.Response:
    kwargs.setdefault("timeout", TIMEOUT)
    return requests.get(f"{BASE_URL}{path}", auth=_auth(), headers=HEADERS, **kwargs)


def _is_fit(data: bytes) -> bool:
    """Cabecalho FIT: os bytes 8 a 11 do arquivo sao '.FIT'."""
    return len(data) > 12 and data[8:12] == b".FIT"


def upload_planned_fit(
    fit_bytes: bytes,
    name: str,
    start_date_local: str,
    external_id: str,
    tp_structure: dict | None = None,
    velocity_planned: float | None = None,
) -> list:
    """Cria (ou atualiza) um treino planejado no calendario do Intervals.icu.

    O Intervals NAO tem upload multipart para eventos planejados: o .fit vai
    embutido no corpo JSON, codificado em base64 (campo 'file_contents_base64').
    Usamos o endpoint /events/bulk?upsert=true com um external_id estavel
    ("tp-{workout_id}"), entao reexecucoes ATUALIZAM o evento em vez de
    duplicarem no calendario.

    CORRECAO HUAWEI (2026-11-24): o .fit gerado pelo TP injeta margem de +-5%
    no pace e o importador do Intervals descarta o campo intensity do FIT --
    era por isso que todos os passos chegavam ao relogio como "Corrida" e o
    pace exato virava faixa. Quando o mesmo request leva FIT + workout_doc,
    o workout_doc VENCE (verificado com PUT real na API). Entao, quando temos
    a estrutura do treino no TP, enviamos junto o workout_doc montado por
    workout_builder.convert_tp_structure() com:
      - labels PT-BR por intensity (Aquecimento/Descansar/Relaxar/Corrida);
      - pace EXATO (campo "value") quando o alvo do TP e exato;
      - descricao limpa "Duracao total: MM:SS | N etapas".

    REGRA DO BOT: sincroniza APENAS corrida; o tipo do evento e sempre "Run".
    """
    event: dict = {
        "category": "WORKOUT",
        "start_date_local": start_date_local,  # ex: "2026-11-25T06:00:00"
        "type": "Run",  # forçado: este bot so sincroniza treinos de corrida
        "name": name,
        "filename": f"{external_id}.fit",  # precisa terminar em .fit
        "file_contents_base64": base64.b64encode(fit_bytes).decode("ascii"),
        "external_id": external_id,
    }

    resp = requests.post(
        f"{BASE_URL}/athlete/{config.intervals_athlete_id}/events/bulk",
        params={"upsert": "true"},
        json=[event],
        auth=_auth(),
        headers=HEADERS,
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    created = resp.json()

    # Fase 2 (correcao Huawei): o upsert com FIT regenera a description a partir
    # do FIT e o importador descarta intensity/pace exato. Um PUT SEM FIT com
    # workout_doc + description JUNTOS corrige os dois sem apagar o doc
    # (PUT so com description APAGA o workout_doc -- verificado na API real).
    if tp_structure:
        doc = workout_builder.convert_tp_structure(tp_structure, velocity_planned)
        steps = doc.get("steps", [])
        if steps:
            event_id = created[0]["id"] if created else None
            if event_id:
                payload = {"workout_doc": doc}
                # Treino por DISTANCIA: mandar 'description' junto faz o
                # Intervals RECUSAR o workout_doc inteiro (steps gravado vazio
                # -- bug do Treino de Subida, verificado na API real). Para
                # esses deixamos a description derivada do FIT (que e correta).
                # Para treino por tempo, mandamos a description limpa de sempre.
                if workout_builder.total_distance_m(steps) <= 0:
                    payload["description"] = workout_builder.build_description(steps)
                put = requests.put(
                    f"{BASE_URL}/athlete/{config.intervals_athlete_id}/events/{event_id}",
                    json=payload,
                    auth=_auth(),
                    headers=HEADERS,
                    timeout=TIMEOUT,
                )
                if put.ok:
                    log.info(
                        "workout_doc aplicado: %d etapas expandidas | %s",
                        workout_builder.count_expanded_steps(steps),
                        payload.get("description", "(description mantida do FIT)"),
                    )
                else:
                    log.error(
                        "Falha ao aplicar workout_doc no evento %s (status %s): %s",
                        event_id, put.status_code, put.text[:200],
                    )
    return created


def download_activity_fit(activity_id) -> bytes:
    """Baixa o arquivo de uma atividade concluida, garantindo formato .fit.

    1) GET /activity/{id}/file -> arquivo ORIGINAL enviado pelo relogio/app
       (pode ser .tcx/.gpx/.zip, nao necessariamente .fit).
    2) Se o original nao for .fit (ou nao existir), usa GET /activity/{id}/fit-file,
       o .fit gerado pelo proprio Intervals.icu a partir dos dados armazenados.
       Obs.: atividades vindas do Strava nao tem arquivo na API.
    """
    resp = _get(f"/activity/{activity_id}/file")
    if resp.ok and _is_fit(resp.content):
        log.info("Atividade %s: arquivo original ja e .fit.", activity_id)
        return resp.content
    if resp.ok:
        log.info(
            "Atividade %s: arquivo original nao e .fit (provavelmente tcx/gpx); baixando .fit gerado.",
            activity_id,
        )

    resp2 = _get(f"/activity/{activity_id}/fit-file")
    resp2.raise_for_status()
    if not _is_fit(resp2.content):
        raise ValueError(f"Conteudo baixado da atividade {activity_id} nao parece um .fit")
    return resp2.content


def list_recent_activities(days_back: int) -> list:
    """Lista atividades concluidas de CORRIDA e FORCA dos ultimos N dias.

    Plano B do webhook: webhooks do Intervals.icu exigem um OAuth app
    configurado; com API key pessoal nao ha webhook, entao sondamos a lista
    de atividades periodicamente para nao perder treinos concluidos.

    REGRA DO BOT: sobem corrida (Run/VirtualRun/TrailRun) e treino de
    forca/academia (o Huawei Health sobe a musculacao como 'Workout' generico).
    Bike/Swim/Pilates etc. sao ignorados.

    A API exige o parametro 'oldest' (data de corte). O formato aceito e a
    data simples YYYY-MM-DD (ISO com hora/timezone e rejeitado com 422).
    """
    oldest = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y-%m-%d")
    resp = _get(
        f"/athlete/{config.intervals_athlete_id}/activities",
        params={"oldest": oldest},
    )
    resp.raise_for_status()
    data = resp.json()
    # Alguns endpoints retornam lista direta; outros, objeto com campo.
    activities = data if isinstance(data, list) else data.get("activities", [])

    def _is_syncable(act: dict) -> bool:
        return activity_kind(act.get("type")) is not None

    return [a for a in activities if _is_syncable(a)]
