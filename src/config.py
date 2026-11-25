"""Configuracao central: le variaveis do .env e expoe objetos tipados."""
import os
import logging
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)
# Silencia logs excessivos de bibliotecas externas
logging.getLogger("urllib3").setLevel(logging.WARNING)
logging.getLogger("apscheduler").setLevel(logging.WARNING)

log = logging.getLogger("bot_corrida")


def _require(name: str) -> str:
    val = os.getenv(name, "").strip()
    if not val:
        raise RuntimeError(f"Variavel de ambiente obrigatoria ausente: {name}")
    return val


@dataclass(frozen=True)
class Config:
    # TrainingPeaks
    tp_cookie: str            # valor do cookie Production_tpAuth
    tp_athlete_id: str        # ID do atleta no TP
    # Intervals.icu
    intervals_api_key: str
    intervals_athlete_id: str
    # Telegram
    telegram_token: str
    telegram_chat_id: str
    # Sincronizacao
    days_back: int
    days_ahead: int
    sync_interval_minutes: int
    # Webhook
    webhook_secret: str
    # Sondagem de atividades concluidas (plano B do webhook)
    intervals_poll_minutes: int
    # Servidor
    port: int
    # Pasta de estado
    data_dir: str


def load_config() -> Config:
    return Config(
        tp_cookie=_require("TP_SESSION_COOKIE"),
        tp_athlete_id=_require("TP_ATHLETE_ID"),
        intervals_api_key=_require("INTERVALS_API_KEY"),
        intervals_athlete_id=_require("INTERVALS_ATHLETE_ID"),
        telegram_token=os.getenv("TELEGRAM_TOKEN", "").strip(),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
        days_back=int(os.getenv("SYNC_DAYS_BACK", "2")),
        days_ahead=int(os.getenv("SYNC_DAYS_AHEAD", "7")),
        sync_interval_minutes=int(os.getenv("SYNC_INTERVAL_MINUTES", "15")),
        webhook_secret=os.getenv("INTERVALS_WEBHOOK_SECRET", "").strip(),
        intervals_poll_minutes=int(os.getenv("INTERVALS_POLL_MINUTES", "15")),
        port=int(os.getenv("PORT", "8000")),
        data_dir=os.getenv("DATA_DIR", os.path.join(os.path.dirname(__file__), "..", "data")),
    )


# Instancia unica carregada na importacao
config = load_config()
