"""Servico de sincronizacao TrainingPeaks <-> Intervals.icu.

- Ida (TP -> Intervals): job agendado a cada SYNC_INTERVAL_MINUTES le o
  calendario do TP, baixa o .fit de cada treino planejado e sobe no Intervals.
- Volta (Intervals -> TP): endpoint POST /webhook/intervals recebe a
  notificao de treino concluido, baixa o .fit e sobe no TP. Como webhooks do
  Intervals exigem OAuth app, existe tambem um job de sondagem (plano B).
- Notificacoes de sucesso/erro vao para o Telegram.
"""
import hmac
import logging
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from apscheduler.schedulers.background import BackgroundScheduler

from . import auth, intervals_api, shoe_km, tp_api
from .config import config
from .notify import escape_html, send_telegram_msg
from . import state

log = logging.getLogger("bot_corrida.main")

scheduler = BackgroundScheduler(timezone="UTC")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Ida: a cada SYNC_INTERVAL_MINUTES (padrao 15)
    scheduler.add_job(
        sync_tp_to_intervals,
        "interval",
        minutes=config.sync_interval_minutes,
        id="tp_to_intervals",
        next_run_time=datetime.now(timezone.utc),  # primeira execucao logo apos a subida
    )
    # Volta (plano B): sondagem de atividades concluidas
    if config.intervals_poll_minutes > 0:
        scheduler.add_job(
            poll_completed_activities,
            "interval",
            minutes=config.intervals_poll_minutes,
            id="intervals_poll",
        )
    # Manutencao: renova o cookie do TP a cada 7 dias (primeira execucao na
    # subida, para ja partir de um cookie fresco se houver credenciais).
    if config.tp_username and config.tp_pass:
        scheduler.add_job(
            refresh_tp_cookie_job,
            "interval",
            days=7,
            id="tp_cookie_refresh",
            next_run_time=datetime.now(timezone.utc),
        )
    # Quilometragem do tenis: a cada ciclo de sincronizacao, verifica se o TP
    # registrou novos km e grava/atualiza a linha do dia na tabela
    # (data/leili_km_history.csv). Primeira execucao 30s apos a subida.
    if config.sync_interval_minutes > 0:
        scheduler.add_job(
            update_shoe_km_job,
            "interval",
            minutes=config.sync_interval_minutes,
            id="shoe_km_update",
            next_run_time=datetime.now(timezone.utc) + timedelta(seconds=30),
        )
    scheduler.start()
    log.info(
        "Servico iniciado. Ida TP->Intervals a cada %d min; sondagem Intervals a cada %d min; "
        "renovacao do cookie TP: %s.",
        config.sync_interval_minutes,
        config.intervals_poll_minutes,
        "a cada 7 dias" if (config.tp_username and config.tp_pass) else "desativada (sem TP_USERNAME/TP_PASS)",
    )
    send_telegram_msg("🖥️ <b>bot_corrida acordou!</b> 🏃‍♂️💨")
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)
        log.info("Servico encerrado.")


app = FastAPI(title="bot_corrida", docs_url=None, redoc_url=None, lifespan=lifespan)

# Evita dois ciclos de sincronizacao rodando juntos (job lento + timer curto)
_sync_lock = threading.Lock()
_backfill_lock = threading.Lock()
# Serializa uploads Intervals->TP entre webhook e sondagem (evita duplicidade)
_upload_lock = threading.Lock()

# Supressao de alertas repetidos (ideia do legacy tp_sync_pc.py):
# se uma atividade falha e continua falhando igual a cada sondagem,
# avisamos o Telegram so na primeira vez (ou quando o erro mudar).
_failed_poll_errors: dict = {}


# ---------------------------------------------------------------- Ida (TP -> Intervals)

def sync_tp_to_intervals() -> None:
    """Ciclo de ida: calendario TP -> eventos planejados no Intervals.icu."""
    if not _sync_lock.acquire(blocking=False):
        log.info("Ciclo anterior ainda em andamento; pulando esta execucao.")
        return
    try:
        workouts = tp_api.list_planned_workouts(
            days_back=config.days_back, days_ahead=config.days_ahead
        )
        log.info("Calendario TP: %d treinos na janela de sincronizacao.", len(workouts))

        sent, skipped, failed = 0, 0, 0
        for w in workouts:
            workout_id = tp_api.workout_id(w)
            signature = tp_api.workout_signature(w)
            if state.already_synced("tp_to_intervals", workout_id, signature):
                skipped += 1
                continue
            try:
                fit_bytes = tp_api.download_workout_fit(workout_id)
                intervals_api.upload_planned_fit(
                    fit_bytes=fit_bytes,
                    name=tp_api.workout_name(w),
                    start_date_local=tp_api.workout_start_local(w),
                    external_id=f"tp-{workout_id}",
                    tp_structure=w.get("structure"),
                    velocity_planned=w.get("velocityPlanned"),
                )
                state.mark_synced("tp_to_intervals", workout_id, signature)
                sent += 1
                log.info("TP->Intervals OK: %s (%s)", tp_api.workout_name(w), workout_id)
            except ValueError as e:
                # "Workout has no structure": treino sem estrutura planejada
                # (alongamento, mobilidade etc.) nao tem .fit para baixar.
                # Nao e falha: marcamos como sincronizado para nao repetir e seguimos.
                log.info("TP->Intervals ignora treino sem estrutura: %s (%s)", tp_api.workout_name(w), workout_id)
                state.mark_synced("tp_to_intervals", workout_id, signature)
                skipped += 1
            except Exception as e:
                failed += 1
                log.error("TP->Intervals FALHOU workout %s: %s", workout_id, e)
                send_telegram_msg(
                    f"❌ Falha ao enviar treino <code>{escape_html(tp_api.workout_name(w))}</code> "
                    f"({escape_html(workout_id)}) do TP para o Intervals.icu: <code>{escape_html(e)}</code>"
                )

        log.info("Ciclo concluido: %d enviados, %d ja sincronizados, %d falhas.", sent, skipped, failed)
        if sent:
            send_telegram_msg(
                f"✅ <b>Sincronizacao TP ➔ Intervals</b>\n"
                f"🚀 {sent} treino(s) enviado(s), {skipped} já sincronizado(s)."
            )
    except Exception as e:
        log.error("Erro no ciclo TP->Intervals: %s", e)
        send_telegram_msg(f"❌ Erro no ciclo TP ➔ Intervals: <code>{escape_html(e)}</code>")
    finally:
        _sync_lock.release()


# ------------------------------------------------- Volta (Intervals -> TP)

def _upload_completed_to_tp(activity: dict) -> None:
    """Baixa o .fit da atividade concluida no Intervals e sobe no TP.

    REGRA DO BOT: sobem corrida e treino de forca/academia (o filtro por tipo
    fica em intervals_api.list_recent_activities / no webhook). Treino de forca
    nao gera o aviso detalhado de "anexado/criado": so confirma "sincronizado".
    """
    with _upload_lock:
        activity_id = activity["id"]
        signature = str(activity_id)  # id da atividade e imutavel
        if state.already_synced("intervals_to_tp", activity_id, signature):
            log.info("Atividade %s ja sincronizada; ignorando.", activity_id)
            return

        kind = tp_api.activity_kind(activity.get("type"))
        workout_type_id = (
            tp_api.TP_WEIGHT_TRAINING_TYPE_ID
            if kind == "strength"
            else tp_api.TP_RUN_TYPE_ID
        )

        fit_bytes = intervals_api.download_activity_fit(activity_id)
        result = tp_api.upload_completed_fit(
            fit_bytes,
            filename=f"intervals-{activity_id}.fit",
            workout_day=activity.get("start_date_local") or activity.get("start_time"),
            title=activity.get("name"),
            workout_type_id=workout_type_id,
        )
        state.mark_synced("intervals_to_tp", activity_id, signature)

        if kind == "strength":
            # Treino de forca: os treinadores so querem saber se foi realizado.
            # Mensagem simples, sem nome/ID nem explicacao de "criado/anexado".
            log.info("Intervals->TP OK: treino de forca %s sincronizado.", activity_id)
            send_telegram_msg("✅ <b>Treino de força sincronizado com sucesso!</b>")
            return

        attached = result.get("_attached_to_planned")
        if attached:
            destino = f"anexado ao treino planejado (ID {result.get('_planned_workout_id')})"
        else:
            destino = (
                "criado como treino novo no TP (nenhum planejado de corrida sem arquivo "
                f"naquele dia; ID {result.get('_planned_workout_id')})"
            )
        log.info("Intervals->TP OK: atividade %s - %s", activity_id, destino)
        send_telegram_msg(
            f"✅ <b>Treino concluído sincronizado!</b>\n"
            f"🏃 <code>{escape_html(activity.get('name') or activity_id)}</code> — {escape_html(destino)}."
        )

        # Quilometragem do tenis: o TP recalculou a distancia do equipamento apos
        # este treino; grava a linha do dia na tabela (data/leili_km_history.csv).
        try:
            shoe_km.update_watched_shoes(notify=True)
        except Exception as e:
            log.error("Falha ao atualizar tabela de km do tenis: %s", e)


@app.post("/webhook/intervals")
async def webhook_intervals(request: Request) -> dict:
    """Recebe webhook do Intervals.icu (treino concluido) e sobe o .fit no TP.

    Corpo esperado (formato documentado do webhook do Intervals.icu):
    {"secret": "...", "events": [{"athlete_id": "...", "type": "ACTIVITY_UPLOADED",
      "activity": {"id": 123, "name": "..."}}]}

    O segredo vem no campo "secret" do corpo JSON (nao em header), pois e assim
    que o Intervals.icu envia webhooks de OAuth apps.
    """
    if not config.webhook_secret:
        raise HTTPException(
            status_code=503,
            detail="webhook desativado: INTERVALS_WEBHOOK_SECRET nao configurado",
        )

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="corpo nao e JSON valido")

    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="corpo JSON deve ser um objeto")

    provided_secret = body.get("secret")
    if not isinstance(provided_secret, str) or not hmac.compare_digest(
        provided_secret, config.webhook_secret
    ):
        raise HTTPException(status_code=403, detail="secret invalido")

    events = body.get("events")
    if not isinstance(events, list):
        events = []

    processed = 0
    for event in events:
        # So atividades concluidas nos interessam (ignora CALENDAR_UPDATED etc.)
        if event.get("type") not in ("ACTIVITY_UPLOADED", "ACTIVITY_ANALYZED"):
            continue
        activity = event.get("activity") or {}
        activity_id = activity.get("id")
        if not activity_id:
            continue
        # REGRA DO BOT: sobem corrida e treino de forca/academia.
        # Bike/Swim/Pilates etc. sao ignorados.
        act_type = activity.get("type")
        if tp_api.activity_kind(act_type) is None:
            log.info("Webhook: atividade %s e %s (nao sincronizada); ignorando.", activity_id, act_type)
            continue
        try:
            await run_in_threadpool(_upload_completed_to_tp, activity)
            processed += 1
        except Exception as e:
            log.error("Intervals->TP FALHOU atividade %s: %s", activity_id, e)
            send_telegram_msg(
                f"❌ Falha ao subir atividade <code>{escape_html(activity_id)}</code> "
                f"({escape_html(activity.get('name', ''))}) do Intervals para o TP: <code>{escape_html(e)}</code>"
            )
    return {"processed": processed}


def poll_completed_activities() -> None:
    """Plano B: sonda atividades recentes do Intervals e sobe as novas no TP.

    Webhooks do Intervals.icu exigem um OAuth app; com API key pessoal nao ha
    webhook, entao esta sondagem garante que treinos concluidos nao se percam
    (alem de cobrir entregas de webhook que falharam e nao sao reenviadas).
    """
    if config.intervals_poll_minutes <= 0:
        return
    if not _backfill_lock.acquire(blocking=False):
        return
    try:
        activities = intervals_api.list_recent_activities(days_back=2)
        log.info("Sondagem Intervals: %d atividades recentes.", len(activities))
        for act in activities:
            activity_id = act.get("id")
            if not activity_id:
                continue
            if state.already_synced("intervals_to_tp", activity_id, str(activity_id)):
                continue
            try:
                _upload_completed_to_tp(act)
                _failed_poll_errors.pop(activity_id, None)
            except Exception as e:
                log.error("Sondagem: falha na atividade %s: %s", activity_id, e)
                # Alerta so uma vez por erro (nao repetir a cada 15 min)
                if _failed_poll_errors.get(activity_id) != str(e):
                    _failed_poll_errors[activity_id] = str(e)
                    send_telegram_msg(
                        f"❌ Falha ao subir atividade <code>{escape_html(activity_id)}</code> "
                        f"({escape_html(act.get('name', ''))}) ao TP: <code>{escape_html(e)}</code>. "
                        "Alertas repetidos pausados ate o erro mudar; veja os logs."
                    )
    except Exception as e:
        log.error("Erro na sondagem Intervals->TP: %s", e)
    finally:
        _backfill_lock.release()


# ---------------------------------------------------------------- Renovacao do cookie TP

def refresh_tp_cookie_job() -> None:
    """Job de manutencao: reloga no TP a cada 7 dias para o cookie nunca expirar.

    O cookie Production_tpAuth dura ~30-60 dias; renovando semanalmente temos
    folga grande mesmo se uma execucao falhar (o tp_api ainda renova sob demanda
    quando recebe 401). So alerta no Telegram se a renovacao falhar.
    """
    if not config.tp_username or not config.tp_pass:
        log.info("TP_USERNAME/TP_PASS ausentes; renovacao automatica do cookie desativada.")
        return
    try:
        auth.refresh_tp_cookie()
        log.info("Renovacao semanal do cookie do TP concluida.")
    except Exception as e:
        log.error("Renovacao automatica do cookie do TP falhou: %s", e)
        send_telegram_msg(
            "⚠️ Falha ao renovar o cookie do TrainingPeaks: "
            f"<code>{escape_html(e)}</code>\nO bot continua com o cookie atual ate ele expirar."
        )


# ---------------------------------------------------------------- Km do tenis

def update_shoe_km_job() -> None:
    """Job: atualiza a tabela de km do tenis (data/leili_km_history.csv).

    Consulta o TP (actualDistance do equipamento) e grava a linha do dia.
    So notifica no Telegram quando o km muda em relacao ao ultimo registro.
    """
    try:
        shoe_km.update_watched_shoes(notify=True)
    except Exception as e:
        log.error("Job de km do tenis falhou: %s", e)


# ---------------------------------------------------------------- Rotas auxiliares

@app.get("/health")
def health() -> dict:
    """Endpoint simples para checagem de vida (uptime da VPS, Docker etc.)."""
    return {"status": "ok"}
