"""Conversao da estrutura de treino do TrainingPeaks para o workout_doc do Intervals.icu.

POR QUE ESTE MODULO EXISTE (descoberto testando contra a API real em 2026-11-24):

1. O .fit gerado pelo TP embute margem de +-5% nos alvos de pace (ex: alvo exato
   120% vira 3.508-3.877 m/s) e o importador do Intervals DESCARTA o campo
   intensity do FIT. Resultado: todos os passos chegavam ao relogio como
   "Corrida" e o pace exato virava faixa.
2. A API do Intervals aceita gravar o campo workout_doc do evento diretamente,
   e quando o POST/PUT leva FIT + workout_doc JUNTOS, o workout_doc VENCE o FIT
   (verificado com PUT real: o doc enviado e o que fica gravado).
3. O workout_doc preserva intensity (warmup/active/rest/cooldown) e aceita pace
   exato ("value" em vez de "start"/"end"), que e o que o Huawei mostra como
   7'30"-7'30"/km.

Entao o fluxo de ida passa a ser: baixar o .fit do TP (mantem o arquivo para o
Intervals calcular carga/distancia) E montar o workout_doc fiel a estrutura do
TP (labels + intensity + pace exato), enviando os dois no mesmo request.

FORMATO workout_doc (verificado gravando e lendo de volta):
  {"steps": [
     {"duration": 600, "text": "Aquecimento", "intensity": "warmup",
      "pace": {"units": "%pace", "start": 70, "end": 80}},
     {"reps": 5, "text": "5x", "duration": 300, "steps": [
        {"duration": 30, "text": "Tiro", "intensity": "active",
         "pace": {"units": "%pace", "value": 120}},          <- EXATO
        ...]},
     ...],
   "locales": [], "options": {}}

Regras verificadas:
  - "value" (sem start/end) = pace EXATO; "start"/"end" = faixa.
  - duration em segundos; distancia via "distance" (metros) em vez de duration.
  - hr aceita units "bpm" (start/end) ou "%lthr".
  - pace aceita "%pace", "m/s", "min/km", "pace_zone" (value = numero da zona).
  - "until_lap_press": true = passo aberto ate apertar volta (cooldown).
  - NAO incluir "warmup":true/"cooldown":true junto de intensity: em teste real
    um doc com ambos foi recusado silenciosamente (steps gravado vazio). So intensity.

LABELS PT-BR (pedido do usuario, conforme app Huawei Health):
  warmUp            -> "Aquecimento"
  rest/recovery     -> "Descansar" (ou "Caminhada" se o nome do passo disser isso)
  coolDown         -> "Relaxar"
  active           -> nome original do passo no TP (ex: "Zona 5") ou "Corrida"/"Tiro"
"""
import json
import logging

from .config import config

log = logging.getLogger("bot_corrida.workout_builder")

# intensityClass do TP -> intensity do Intervals
_TP_ICLASS_TO_INTERVALS = {
    "warmup": "warmup",
    "warmUp": "warmup",
    "cooldown": "cooldown",
    "coolDown": "cooldown",
    "rest": "rest",
    "recovery": "rest",
    "active": "active",
}


def _intensity(iclass: str | None) -> str:
    """Mapeia intensityClass do TP para intensity do workout_doc."""
    if not iclass:
        return "active"
    return _TP_ICLASS_TO_INTERVALS.get(iclass, "active")


def _label(step: dict, intensity: str) -> str:
    """Label do passo como deve aparecer no relogio.

    Regra (pedido do usuario): o relógio precisa DIFERENCIAR os passos.
      - warmup  -> "Aquecimento"
      - rest    -> "Descansar" (se o nome do passo no TP for "Caminhada",
                   mantemos "Caminhada", que e como o treinador chama)
      - cooldown-> "Relaxar"
      - active  -> nome original do passo no TP ("Zona 5", "Zona 1 - 2"...);
                   se vier sem nome, "Corrida".
    """
    name = (step.get("name") or "").strip()
    if intensity == "warmup":
        return "Aquecimento"
    if intensity == "cooldown":
        return "Relaxar"
    if intensity == "rest":
        return name if name.lower().startswith("caminh") else "Descansar"
    return name or "Corrida"


def _target(step: dict, primary_metric: str) -> dict | None:
    """Converte o targets[0] do TP no alvo (pace/hr) do workout_doc.

    TP manda targets=[{"minValue": 70, "maxValue": 80}] como % do limiar.
    minValue sem maxValue = alvo EXATO (verificado no treino real: Zona 5 com
    minValue=120 apenas). Nesse caso usamos "value" no lugar de start/end,
    que e o que gera pace 7'30"-7'30"/km no Huawei (sem margem de zona).
    """
    targets = step.get("targets") or []
    if not targets:
        return None
    t = targets[0] or {}
    t_min = t.get("minValue")
    t_max = t.get("maxValue")
    if t_min is None:
        return None

    if primary_metric == "percentOfThresholdPace":
        if t_max is None or t_max == t_min:
            # pace EXATO: sem start/end, so "value" (sem margem de zona)
            return {"pace": {"units": "%pace", "value": round(float(t_min), 1)}}
        return {"pace": {"units": "%pace", "start": float(t_min), "end": float(t_max)}}
    if primary_metric == "percentOfThresholdHr":
        # TP manda % do limiar de FC (LTHR). Convertemos para % da FC maxima
        # (%hr) usando TP_THRESHOLD_HR e MAX_HR (exame de esteira): a Huawei
        # aceita apenas a faixa 20%-100% e recusa alvos em "bpm" com HTTP 400
        # ("The Strength ValueH is incorrect."). Para garantir que nunca bata
        # no teto/rejeite faixa fechada em 100%, alvos >= 100% viram 95%-99%
        # (ex: subida 105-115% de LTHR 179 -> 95-99% de MAX_HR 171).
        lthr = config.tp_threshold_hr
        max_hr = config.max_hr
        lo = max(20, round(float(t_min) * lthr / max_hr))
        hi = max(20, round(float(t_max) * lthr / max_hr)) if t_max is not None else None
        if lo >= 100:
            return {"hr": {"units": "%hr", "start": 95, "end": 99}}
        if hi is not None:
            if hi >= 100:
                hi = 99
                lo = min(lo, 95)
            if hi == lo:
                return {"hr": {"units": "%hr", "value": lo}}
            return {"hr": {"units": "%hr", "start": lo, "end": hi}}
        return {"hr": {"units": "%hr", "value": lo}}
    # metricas nao suportadas (power etc.): sem alvo, so duracao
    return None


def _duration(step: dict, velocity_planned: float | None = None) -> dict:
    """Length do TP -> duration/distance do workout_doc.

    Passo por DISTANCIA tambem ganha uma 'duration' estimada (distancia /
    velocidade planejada): sem isso o Intervals RECUSA o workout_doc inteiro
    quando o FIT foi enviado antes (steps gravado vazio) -- bug do Treino de
    Subida. A duracao e so estimativa (o atleta corre ate cobrir a distancia).
    """
    length = step.get("length") or {}
    val = length.get("value")
    unit = length.get("unit")
    if unit == "second" and val:
        return {"duration": int(val)}
    if unit == "meter" and val:
        out = {"distance": float(val)}
        if velocity_planned and float(velocity_planned) > 0:
            out["duration"] = int(round(float(val) / float(velocity_planned)))
        return out
    return {}


def _convert_step(step: dict, primary_metric: str, velocity_planned: float | None = None) -> dict:
    intensity = _intensity(step.get("intensityClass"))
    out = {
        "text": _label(step, intensity),
        "intensity": intensity,
        **_duration(step, velocity_planned),
    }
    # Passo aberto (termina apertando volta): o TP marca openDuration=true.
    # No Intervals isso e "until_lap_press": true (verificado na API).
    if step.get("openDuration"):
        out["until_lap_press"] = True
    target = _target(step, primary_metric)
    if target:
        out.update(target)
    return out


def convert_tp_structure(structure: dict, velocity_planned: float | None = None) -> dict:
    """Estrutura JSON do TP -> workout_doc do Intervals.icu.

    Percorre os blocos de topo (step/repetition) recursivamente, preservando
    os blocos de repeticao (reps+steps) em vez de expandi-los: o Intervals
    entende blocos com "reps" e e assim que a contagem de etapas fica certa
    no relogio (5x2 passos internos = 10 etapas, nao 2).

    velocity_planned (m/s) e usado para estimar a duracao de passos por
    distancia (ver _duration).
    """
    if isinstance(structure, str):
        structure = json.loads(structure)
    items = structure.get("structure") or []
    primary_metric = structure.get("primaryIntensityMetric") or "percentOfThresholdHr"

    steps = []
    for item in items:
        itype = item.get("type")
        if itype == "repetition":
            reps = (item.get("length") or {}).get("value") or 1
            inner = [
                _convert_step(s, primary_metric, velocity_planned)
                for s in (item.get("steps") or [])
            ]
            # Total do bloco = passos internos VEZES o numero de repeticoes.
            # Bloco pode levar distance E duration juntos (treino por distancia
            # estima a duracao) ou so duration (treino por tempo).
            block = {
                "reps": int(reps),
                "text": f"{int(reps)}x",
                "steps": inner,
            }
            inner_secs = sum(s.get("duration", 0) for s in inner)
            inner_meters = sum(s.get("distance", 0) for s in inner)
            if inner_meters:
                block["distance"] = int(reps) * inner_meters
            if inner_secs:
                block["duration"] = int(reps) * inner_secs
            steps.append(block)
        elif itype == "step":
            for s in (item.get("steps") or []):
                steps.append(_convert_step(s, primary_metric, velocity_planned))
        else:
            # bloco sem tipo conhecido: trata como passo simples
            steps.append(_convert_step(item, primary_metric, velocity_planned))

    return {"steps": steps, "locales": [], "options": {}}


def count_expanded_steps(steps: list) -> int:
    """Contagem de etapas EXPANDIDAS (repeticoes contadas uma a uma).

    E o numero que o relógio mostra como total de etapas (ex: 45/47).
    """
    n = 0
    for s in steps:
        if s.get("reps"):
            n += s["reps"] * count_expanded_steps(s.get("steps") or [])
        else:
            n += 1
    return n


def total_duration_secs(steps: list) -> int:
    """Duracao total em segundos (blocos reps ja trazem a duration somada)."""
    return int(sum(s.get("duration", 0) for s in steps))


def total_distance_m(steps: list) -> float:
    """Distancia total em metros (blocos reps ja trazem a distance somada)."""
    return float(sum(s.get("distance", 0) for s in steps))


def build_description(steps: list) -> str:
    """Descricao limpa pedida: "Duração total: 55:00 | 45 etapas" para treino
    por tempo, ou "Distância total: 7,30 km | 26 etapas" para treino por
    distancia (ex: Treino de Subida, com passos em metros).

    Substitui a descricao antiga que repetia o treino inteiro em texto.
    """
    n = count_expanded_steps(steps)
    dist = total_distance_m(steps)
    if dist:
        km = dist / 1000.0
        return f"Distância total: {km:.2f} km | {n} etapas".replace(".", ",")
    total = total_duration_secs(steps)
    mm, ss = divmod(total, 60)
    return f"Duração total: {mm}:{ss:02d} | {n} etapas"
