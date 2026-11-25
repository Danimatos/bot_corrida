"""Estado persistente de sincronizacao (dedup de treinos e atividades).

Aproveita a ideia do legacy de nao repetir trabalho nem alertas para o mesmo
item: aqui guardamos a "assinatura" (hash) do que ja foi sincronizado, entao
cada ciclo de 15 min so processa treinos novos ou alterados.
"""
import json
import logging
import os
import threading

from .config import config

log = logging.getLogger("bot_corrida.state")

_STATE_FILE = os.path.join(config.data_dir, "sync_state.json")
_lock = threading.Lock()

# Estrutura:
# {
#   "tp_to_intervals": { "<workout_id>": "<signature>" },
#   "intervals_to_tp": { "<activity_id>": "<signature>" }
# }
_state: dict = {"tp_to_intervals": {}, "intervals_to_tp": {}}


def _load() -> None:
    global _state
    if os.path.exists(_STATE_FILE):
        try:
            with open(_STATE_FILE, "r", encoding="utf-8") as f:
                _state = json.load(f)
            _state.setdefault("tp_to_intervals", {})
            _state.setdefault("intervals_to_tp", {})
        except Exception as e:
            log.warning("Estado corrompido (%s); recomecando do zero.", e)


def _save() -> None:
    os.makedirs(config.data_dir, exist_ok=True)
    tmp = _STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(_state, f, indent=2)
    os.replace(tmp, _STATE_FILE)


def already_synced(direction: str, key: str, signature: str) -> bool:
    """True se este item ja foi sincronizado com a mesma assinatura."""
    with _lock:
        return _state[direction].get(str(key)) == signature


def mark_synced(direction: str, key: str, signature: str) -> None:
    with _lock:
        _state[direction][str(key)] = signature
        _save()


_load()
