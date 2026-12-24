"""Notificacoes via Telegram (adaptado do legacy/tp_sync_pc.py)."""
import html
import logging
import requests

from .config import config

log = logging.getLogger("bot_corrida.notify")


def escape_html(value: object) -> str:
    """Escapa texto dinamico para uso seguro com parse_mode='HTML'."""
    return html.escape(str(value), quote=False)


def send_telegram_msg(message: str) -> None:
    """Envia mensagem HTML ao chat configurado. Falhas nao propagam (so logam)."""
    token = config.telegram_token
    chat_id = config.telegram_chat_id
    if not token or not chat_id:
        log.info("Telegram nao configurado (TELEGRAM_TOKEN/TELEGRAM_CHAT_ID vazios); mensagem nao enviada.")
        return
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {"chat_id": chat_id, "text": message, "parse_mode": "HTML"}
    try:
        resp = requests.post(url, data=payload, timeout=15)
        if resp.status_code == 400 and "can't parse entities" in resp.text:
            # Mensagem interpolou texto com '<' '>' (ex: erro HTTP com HTML do
            # TP dentro de <code>). Reenvia sem parse_mode para nao perder o alerta.
            payload.pop("parse_mode")
            resp = requests.post(url, data=payload, timeout=15)
        if resp.status_code != 200:
            log.error("Telegram respondeu %s: %s", resp.status_code, resp.text[:200])
    except Exception as e:
        log.error("Erro Telegram: %s", e)
