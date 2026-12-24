"""Cliente da API interna do TrainingPeaks (https://tpapi.trainingpeaks.com).

AUTENTICACAO (fluxo verificado em projetos open-source que usam esta API):
o cookie de sessao Production_tpAuth NAO e aceito diretamente nos endpoints
de fitness. Ele e enviado UMA vez no header Cookie para o endpoint de token,
que devolve um access_token OAuth de curta duracao; todas as demais chamadas
usam "Authorization: Bearer <token>". Em caso de 401, trocamos o cookie por
um token novo e repetimos a chamada uma unica vez.

FONTE DO COOKIE (em ordem): data/tp_cookie.txt (mantido fresco por
src/auth.py, que reloga com TP_USERNAME/TP_PASS a cada 7 dias) e, se o
arquivo nao existir, TP_SESSION_COOKIE do .env como fallback inicial.
Se o cookie for rejeitado (expirou), chamamos auth.refresh_tp_cookie()
e repetimos a troca uma unica vez.
"""
import base64
import hashlib
import json
import logging
import threading
import time
from datetime import date, datetime, timedelta

import requests

from . import auth
from .config import config

log = logging.getLogger("bot_corrida.tp")

BASE_URL = "https://tpapi.trainingpeaks.com"
TIMEOUT = 60
THROTTLE_SECONDS = 0.15  # pausa minima entre chamadas (educado com a API)

# Mapa de esporte do TP (workoutTypeValueId) -> nome de tipo do Intervals.icu
TP_TYPE_TO_INTERVALS = {1: "Swim", 2: "Ride", 3: "Run", 13: "Walk", 9: "WeightTraining", 29: "WeightTraining"}
INTERVALS_TO_TP_TYPE = {"Swim": 1, "Ride": 2, "Run": 3, "Walk": 13, "WeightTraining": 9}

# REGRA DE NEGOCIO: este bot sincroniza treinos de CORRIDA e de FORCA/academia.
# No TrainingPeaks: Run = workoutTypeValueId 3; WeightTraining = 9 (29 tambem).
# Bike (2), Swim (1), Walk (13) etc. sao ignorados.
TP_RUN_TYPE_ID = 3
TP_WEIGHT_TRAINING_TYPE_ID = 9
# Nomes de tipo de atividade no Intervals.icu que consideramos corrida.
INTERVALS_RUN_TYPES = {"Run", "VirtualRun", "TrailRun"}
# Nomes de tipo no Intervals.icu que consideramos treino de forca/academia.
# O Huawei Health sobe a musculacao como "Workout" (generico, FIT sport generic).
INTERVALS_STRENGTH_TYPES = {"Workout", "WeightTraining", "StrengthTraining", "Strength"}


def activity_kind(act_type: str | None) -> str | None:
    """Classifica o tipo de atividade do Intervals: 'run', 'strength' ou None.

    None = tipo que este bot NAO sincroniza (bike, swim, pilates, yoga etc.).
    """
    if act_type in INTERVALS_RUN_TYPES:
        return "run"
    if act_type in INTERVALS_STRENGTH_TYPES:
        return "strength"
    return None

_token_lock = threading.Lock()
_throttle_lock = threading.Lock()
_access_token: str | None = None
_token_expires_at: float = 0.0
_last_request_at: float = 0.0


def _raw_cookie_value() -> str:
    """Cookie vigente: arquivo data/tp_cookie.txt primeiro; .env como fallback."""
    value = auth.read_cookie_file()
    if value:
        return value
    if config.tp_cookie:
        return config.tp_cookie.strip()
    raise RuntimeError(
        "Sem cookie do TP: data/tp_cookie.txt nao existe e TP_SESSION_COOKIE "
        "esta vazio no .env. Preencha TP_USERNAME/TP_PASS para renovacao "
        "automatica ou cole um cookie em TP_SESSION_COOKIE."
    )


def _cookie_header() -> dict:
    """Monta o header Cookie de autenticacao do TrainingPeaks.

    A fonte e o VALOR do cookie Production_tpAuth (data/tp_cookie.txt, ou
    TP_SESSION_COOKIE do .env como fallback). O header enviado ao endpoint
    de token fica assim:

        Cookie: Production_tpAuth=<valor>

    Aceitamos colagens em qualquer uma destas formas (e normalizamos):
      - so o valor puro:                          "V00XXXX..."
      - com o nome do cookie na frente:           "Production_tpAuth=V00..."
      - o header Cookie inteiro do navegador, com varios cookies:
        "Production_tpAuth=V00...; outro_cookie=...; __Host-x=..."
        (cookies NAO podem conter ';' cru, entao cortar nele e seguro)
      - com o nome do header na frente:            "Cookie: Production_tpAuth=..."
      - com aspas em volta (colado de alguma UI):  "\"V00...\""
    """
    value = _raw_cookie_value()
    prefix = "Production_tpAuth="

    # Remove "Cookie:" se colaram o header inteiro
    if value.lower().startswith("cookie:"):
        value = value[len("cookie:"):].strip()

    if ";" in value:
        # Header com varios cookies: localiza o par Production_tpAuth=...
        # e usa so o valor dele (cookies nao contem ';' cru, entao e seguro).
        for part in value.split(";"):
            part = part.strip()
            if part.startswith(prefix):
                value = part[len(prefix):]
                break
        else:
            raise RuntimeError(
                "TP_SESSION_COOKIE parece um header com varios cookies, mas "
                "nenhum deles e o 'Production_tpAuth'."
            )
    elif value.startswith(prefix):
        # Colagem simples "Production_tpAuth=VALOR"
        value = value[len(prefix):]

    # Aspas que algumas UIs adicionam ao valor
    value = value.strip().strip('"').strip("'").strip()

    # Daemon de colagem truncada: o caractere de reticencias (U+2026, '...')
    # aparece quando o Chrome corta um valor longo na exibicao. Valor assim
    # nunca vai autenticar - erro explicito e melhor que 401 misterioso.
    if "…" in value or "..." in value:
        raise RuntimeError(
            'TP_SESSION_COOKIE parece truncado (contem reticencias no meio). '
            "Recopie o valor COMPLETO do cookie: DevTools -> Network -> "
            "clique numa requisicao -> copie o header Cookie, ou right-click "
            "-> Copy as cURL."
        )
    return {"Cookie": f"{prefix}{value}"}


def _exchange_cookie_for_token() -> str:
    """Troca o cookie de sessao por um access_token (Bearer) de curta duracao.

    Se o cookie for rejeitado (401/403 = expirou), tenta renovar o cookie
    automaticamente via auth.refresh_tp_cookie() e repete a troca UMA vez.
    """
    global _access_token, _token_expires_at
    for attempt in (1, 2):
        resp = requests.get(
            f"{BASE_URL}/users/v3/token",
            headers={**_cookie_header(), "Accept": "application/json"},
            timeout=TIMEOUT,
        )
        if resp.status_code in (401, 403):
            if attempt == 1:
                log.warning("Cookie do TP rejeitado (expirou); renovando via login automatico.")
                auth.refresh_tp_cookie()  # grava data/tp_cookie.txt; le de la na 2a volta
                continue
            raise RuntimeError(
                "Cookie Production_tpAuth rejeitado pelo TP mesmo apos renovacao "
                "automatica. Verifique TP_USERNAME/TP_PASS no .env (ou MFA/captcha "
                "na conta) e os logs de bot_corrida.auth."
            )
        resp.raise_for_status()
        body = resp.json()
        token = body.get("token", body)  # {"success": true, "token": {...}} ou direto
        _access_token = token["access_token"]
        # Renova 60s antes de expirar, por seguranca
        _token_expires_at = time.time() + float(token.get("expires_in", 3600)) - 60
        log.info("Token do TrainingPeaks obtido via cookie (expira em ~%ss).", token.get("expires_in", 3600))
        return _access_token
    raise RuntimeError("falha inesperada na troca cookie->token")


def _get_token() -> str:
    with _token_lock:
        if _access_token is None or time.time() >= _token_expires_at:
            return _exchange_cookie_for_token()
        return _access_token


def _throttle() -> None:
    global _last_request_at
    with _throttle_lock:
        wait = THROTTLE_SECONDS - (time.time() - _last_request_at)
        if wait > 0:
            time.sleep(wait)
        _last_request_at = time.time()


def _request(method: str, path: str, *, accept: str = "application/json", **kwargs) -> requests.Response:
    """Chamada autenticada com Bearer; em 401 troca o token e tenta 1x."""
    extra_headers = kwargs.pop("extra_headers", None) or {}
    for attempt in (1, 2):
        _throttle()
        headers = {
            "Authorization": f"Bearer {_get_token()}",
            "Accept": accept,
            **extra_headers,
        }
        resp = requests.request(
            method, f"{BASE_URL}{path}", headers=headers, timeout=TIMEOUT, **kwargs
        )
        if resp.status_code == 401 and attempt == 1:
            log.warning("401 do TP; renovando token via cookie e repetindo.")
            with _token_lock:
                _exchange_cookie_for_token()
            continue
        return resp
    raise RuntimeError("falha de autenticacao inesperada")


def _is_fit(data: bytes) -> bool:
    """Cabecalho FIT: os bytes 8 a 11 do arquivo sao '.FIT'."""
    return len(data) > 12 and data[8:12] == b".FIT"


def workout_has_file(workout_id) -> bool:
    """True se o treino ja tem arquivo de dispositivo (.fit) anexado.

    Verificado no app web do TP: a funcao workoutHasFiles() do front-end e
    exatamente 'workoutDetails.workoutDeviceFileInfos.length > 0'. O endpoint
    GET .../workouts/{id}/details devolve esse campo (lista vazia = sem arquivo).
    """
    resp = _request(
        "GET", f"/fitness/v6/athletes/{config.tp_athlete_id}/workouts/{workout_id}/details"
    )
    if not resp.ok:
        # Na duvida, tratamos como "tem arquivo" para nao sobrescrever nada.
        log.warning("Nao foi possivel ler details do workout %s (status %s).", workout_id, resp.status_code)
        return True
    infos = resp.json().get("workoutDeviceFileInfos") or []
    return len(infos) > 0


def find_planned_workout_for_day(day: str, workout_type_id: int = TP_RUN_TYPE_ID) -> dict | None:
    """Acha o treino PLANEJADO do tipo dado, sem arquivo anexado, na data dada.

    Fluxo (conforme pedido): consultar o calendario do TP para o dia do treino
    concluido e localizar o workoutId do treino ainda sem arquivo. Esse id e o
    que usamos na URL do upload para ANEXAR ao planejado em vez de criar um
    treino novo.

    Criterios: mesmo dia, workoutTypeValueId == workout_type_id (Run ou
    WeightTraining), sem dados de execucao (totalTime/tssActual vazios) e
    workoutDeviceFileInfos vazio.
    Retorna o dict do workout, ou None se nao houver candidato.
    """
    day = str(day)[:10]
    resp = _request(
        "GET", f"/fitness/v6/athletes/{config.tp_athlete_id}/workouts/{day}/{day}"
    )
    _raise_with_body(resp)
    data = resp.json()
    workouts = data if isinstance(data, list) else data.get("workouts", [])

    candidates = []
    for w in workouts:
        if w.get("workoutTypeValueId") != workout_type_id:
            continue  # so o tipo pedido
        if str(w.get("workoutDay", ""))[:10] != day:
            continue
        # Ja executado? (tem tempo real ou TSS real) -> nao e o planejado vazio
        if w.get("totalTime") or w.get("tssActual") or w.get("completed"):
            continue
        candidates.append(w)

    for w in candidates:
        wid = w.get("workoutId")
        if not workout_has_file(wid):
            log.info("Treino planejado encontrado para %s: ID %s (%s)", day, wid, w.get("title"))
            return w
        log.info("Workout %s ja tem arquivo anexado; procurando outro.", wid)

    log.info("Nenhum treino planejado de corrida sem arquivo em %s.", day)
    return None


# ---------------------------------------------------------------- Ida (TP -> Intervals)

def list_planned_workouts(days_back: int, days_ahead: int) -> list:
    """Lista treinos do calendario do TP na janela [hoje - back, hoje + ahead].

    Endpoint verificado: GET /fitness/v6/athletes/{id}/workouts/{start}/{end}
    com datas no formato simples YYYY-MM-DD. Retorna so treinos NAO concluidos
    (os concluidos voltam pelo fluxo Intervals -> TP) e APENAS de CORRIDA
    (workoutTypeValueId == 3); Bike, Swim, forca etc. sao ignorados.
    """
    start = (date.today() - timedelta(days=days_back)).isoformat()
    end = (date.today() + timedelta(days=days_ahead)).isoformat()
    resp = _request(
        "GET", f"/fitness/v6/athletes/{config.tp_athlete_id}/workouts/{start}/{end}"
    )
    resp.raise_for_status()
    data = resp.json()
    workouts = data if isinstance(data, list) else data.get("workouts", [])
    return [
        w for w in workouts
        if not w.get("completed") and w.get("workoutTypeValueId") == TP_RUN_TYPE_ID
    ]


def workout_id(w: dict):
    return w["workoutId"]


def workout_name(w: dict) -> str:
    return w.get("title") or w.get("description") or f"Treino {w.get('workoutId')}"


# Horario padrao quando o TP nao tem startTimePlanned. Usamos 18:00 (e nao
# 00:00) para que o treino de HOJE fique "no futuro" durante o dia: a
# integracao Huawei do Intervals so envia UM treino por vez (o "proximo"
# futuro), entao com 00:00 o treino de hoje ja nasce "no passado" e nunca
# sobe para o relogio.
_DEFAULT_WORKOUT_TIME = "18:00:00"


def workout_start_local(w: dict) -> str:
    """Data/hora local do treino no formato aceito pelo Intervals.icu.

    O TP manda workoutDay como 'YYYY-MM-DDT00:00:00'; se houver hora planejada
    (startTimePlanned), usamos ela para o evento cair no horario certo. Senao
    usamos um horario padrao (ver _DEFAULT_WORKOUT_TIME) para o treino de hoje
    nao nascer "no passado".
    """
    start = w.get("startTimePlanned")
    if start:
        return str(start)[:19]  # corta timezone/milissegundos -> hora local naive
    day = str(w.get("workoutDay", ""))[:10]
    return f"{day}T{_DEFAULT_WORKOUT_TIME}"


def workout_type(w: dict) -> str:
    # Como so sincronizamos corrida (filtro em list_planned_workouts), o tipo
    # enviado ao Intervals.icu e sempre "Run".
    return "Run"


def workout_signature(w: dict) -> str:
    """Assinatura dos campos que importam: se o treino mudar no TP (data,
    duracao, estrutura...), a assinatura muda e ele e reenviado ao Intervals
    (o upsert por external_id atualiza o evento, sem duplicar)."""
    relevant = {
        k: w.get(k)
        for k in ("workoutDay", "startTimePlanned", "title", "workoutTypeValueId",
                  "totalTimePlanned", "distancePlanned", "structure")
    }
    return hashlib.sha1(json.dumps(relevant, sort_keys=True, default=str).encode()).hexdigest()


def download_workout_fit(workout_id) -> bytes:
    """Baixa o .fit do treino planejado (endpoint informado pelo usuario)."""
    resp = _request(
        "GET",
        f"/fitness/v6/athletes/{config.tp_athlete_id}/workouts/{workout_id}/fordevice/fit",
        accept="*/*",
    )
    if resp.status_code == 400:
        # Caso comum: treino sem estrutura planejada (ex: "Alongamento diario").
        # O endpoint so gera FIT de treinos com estrutura; isso nao e um erro
        # critico, e esperado. Relancamos com mensagem explicativa.
        detail = resp.text[:200] if resp.text else "(sem corpo)"
        raise ValueError(
            f"TP nao gerou .fit para o treino {workout_id} (provavelmente sem "
            f"estrutura planejada, ex: alongamento). Resposta: {detail}"
        )
    _raise_with_body(resp)
    if not _is_fit(resp.content):
        raise ValueError(
            f"Resposta do TP para workout {workout_id} nao e um .fit "
            "(treino sem estrutura? o TP so gera FIT de treinos estruturados)"
        )
    return resp.content


# ---------------------------------------------------------------- Volta (Intervals -> TP)

def _raise_with_body(resp: requests.Response) -> None:
    """raise_for_status com o corpo da resposta na mensagem (facilita debug)."""
    try:
        resp.raise_for_status()
    except requests.HTTPError:
        detail = resp.text[:500] if resp.text else "(sem corpo)"
        raise requests.HTTPError(f"{resp.status_code} em {resp.url}: {detail}", response=resp)


def _attach_fit_to_workout(workout_id, fit_bytes: bytes, filename: str, workout_day: str) -> dict:
    """Anexa um .fit a um workout JA EXISTENTE do TP.

    Endpoint usado pelo proprio app web do TrainingPeaks (verificado no bundle
    de producao modules-79c78f06.js, funcao uploadWorkoutAndActivityFiles):

        POST /fitness/v6/athletes/{athleteId}/workouts/{workoutId}/filedata

    NAO existe endpoint multipart/form-data nesta API interna: o corpo e JSON e
    o arquivo vai em base64 no campo "data". O app web faz btoa(Uint8Array) do
    arquivo PURO -- sem gzip. O workoutId presente na URL e justamente o que faz
    o arquivo ANEXAR ao treino (preenchendo os dados reais nele) em vez de criar
    um treino novo. Sem workoutId na URL o TP usaria o caminho v7 de criacao.
    """
    resp = _request(
        "POST",
        f"/fitness/v6/athletes/{config.tp_athlete_id}/workouts/{workout_id}/filedata",
        json={
            "workoutDay": workout_day,  # o proprio workoutDay do treino alvo
            "data": base64.b64encode(fit_bytes).decode("ascii"),  # .fit puro, sem gzip
            "fileName": filename,
            "uploadClient": "TP Web App",
        },
    )
    _raise_with_body(resp)
    return resp.json() if resp.content else {"workoutId": workout_id}


def upload_completed_fit(
    fit_bytes: bytes,
    filename: str,
    workout_day: str | None = None,
    title: str | None = None,
    workout_type_id: int = TP_RUN_TYPE_ID,
) -> dict:
    """Anexa o .fit de um treino CONCLUIDO ao treino PLANEJADO do TP.

    Fluxo (o que o app web faz):
      1. Localiza o treino planejado do dia: mesma data, tipo workout_type_id e
         sem arquivo anexado ainda (find_planned_workout_for_day).
      2. Anexa o .fit direto nesse treino via .../workouts/{id}/filedata.
         O TP processa o arquivo e preenche FC, TSS, distancia, cadencia etc.
         no proprio treino planejado -- NAO cria um treino novo.

    Se nao houver treino planejado disponivel no dia (treino espontaneo, ou o
    planejado ja tem arquivo), criamos um workout novo como fallback para nao
    perder o registro, e sinalizamos isso no retorno ('attached_to_planned').
    """
    if workout_day is None:
        workout_day = date.today().isoformat()
    day = str(workout_day)[:10]

    planned = find_planned_workout_for_day(day, workout_type_id)

    if planned is not None:
        planned_id = planned.get("workoutId")
        # Usa o workoutDay do proprio treino (o TP exige o sufixo T00:00:00).
        planned_day = (str(planned.get("workoutDay") or "")[:10] or day) + "T00:00:00"
        log.info(
            "Anexando arquivo FIT ao treino planejado ID %s (%s)",
            planned_id, planned.get("title"),
        )
        result = _attach_fit_to_workout(planned_id, fit_bytes, filename, planned_day)
        result = dict(result) if isinstance(result, dict) else {"raw": result}
        result["_planned_workout_id"] = planned_id

        # Verificacao pos-upload: o arquivo realmente ficou no planejado?
        # (Se o TP aceitar o POST mas criar um treino separado, avisamos em vez
        # de fingir sucesso; o caminho de pareamento manual seria
        # POST .../commands/workouts/combine com completedWorkoutId+plannedWorkoutId.)
        if workout_has_file(planned_id):
            log.info(
                "Upload concluído com sucesso: %s anexado ao treino planejado %s.",
                filename, planned_id,
            )
            result["_attached_to_planned"] = True
        else:
            log.error(
                "Upload aceito, mas o arquivo NAO aparece no treino planejado %s "
                "apos o upload. O TP pode ter criado um treino separado.",
                planned_id,
            )
            result["_attached_to_planned"] = False
        return result

    # Fallback: sem treino planejado disponivel nesse dia.
    log.warning(
        "Nenhum treino planejado sem arquivo em %s; criando workout novo "
        "para nao perder o registro de %s.", day, filename,
    )
    # O corpo PRECISA repetir o athleteId da URL (o TP valida e devolve 400
    # "AthleteId of request and AthleteId of workout body do not match" sem isso).
    shell_day = f"{day}T00:00:00"
    resp = _request(
        "POST",
        f"/fitness/v6/athletes/{config.tp_athlete_id}/workouts",
        json={
            "athleteId": int(config.tp_athlete_id),
            "workoutDay": shell_day,
            "workoutTypeValueId": workout_type_id,
            "title": title or filename,
        },
    )
    _raise_with_body(resp)
    new_id = resp.json()["workoutId"]
    log.info("TP: workout criado (id=%s) para %s", new_id, filename)
    result = _attach_fit_to_workout(new_id, fit_bytes, filename, shell_day)
    log.info("Upload concluído com sucesso: %s anexado ao workout novo %s.", filename, new_id)
    result = dict(result) if isinstance(result, dict) else {"raw": result}
    result["_attached_to_planned"] = False
    result["_planned_workout_id"] = new_id
    return result
