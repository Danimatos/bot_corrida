# bot_corrida — Sincronização TrainingPeaks ⇄ Intervals.icu

Serviço Python que mantém os dois calendários em sincronia:

- **Ida (TP ➔ Intervals):** a cada 15 min (configurável) lê o calendário do
  TrainingPeaks, baixa o `.fit` de cada treino planejado e cria/atualiza o
  evento correspondente no Intervals.icu.
- **Volta (Intervals ➔ TP):** recebe treinos concluídos por webhook
  (`POST /webhook/intervals`) **e** por sondagem periódica da lista de
  atividades (plano B), baixa o `.fit` e sobe no TrainingPeaks.
- **Notificações:** sucesso e erro vão para o Telegram.

Sem Selenium — apenas `requests` contra as APIs HTTP.

## Estrutura

```
src/
  config.py        # leitura do .env
  tp_api.py        # cliente TrainingPeaks (cookie -> token Bearer)
  intervals_api.py # cliente Intervals.icu (Basic Auth API_KEY)
  notify.py        # Telegram
  state.py         # dedup persistente em data/sync_state.json
  main.py          # FastAPI + APScheduler (jobs e webhook)
data/              # estado de sincronização (volume no Docker)
```

## Como a autenticação funciona

**TrainingPeaks:** o `.env` recebe só o **valor** do cookie `Production_tpAuth`
(copie do navegador logado: DevTools → Application → Cookies). O código monta o
header `Cookie: Production_tpAuth=<valor>` e o envia a
`GET https://tpapi.trainingpeaks.com/users/v3/token`, que devolve um token
Bearer de ~1 h. Todas as demais chamadas usam `Authorization: Bearer <token>`;
em 401 o token é renovado automaticamente. **Se o cookie expirar, o serviço
avisa no Telegram — basta atualizar `TP_SESSION_COOKIE` no `.env` e reiniciar.**

- Calendário: `GET /fitness/v6/athletes/{id}/workouts/{YYYY-MM-DD}/{YYYY-MM-DD}`
- Download planejado: `GET /fitness/v6/athletes/{id}/workouts/{workoutId}/fordevice/fit`
- Upload concluído (2 passos): cria workout via `POST .../workouts` e anexa o
  arquivo via `POST .../workouts/{id}/filedata` (`.fit` gzipado + base64).

**Intervals.icu:** Basic Auth com usuário literal `API_KEY` e senha igual à
chave gerada em *Settings → Developer Settings*.

- Upload planejado: `POST /athlete/{id}/events/bulk?upsert=true` — JSON com o
  `.fit` em `file_contents_base64` e `external_id = tp-{workoutId}` (reexecuções
  **atualizam** o evento, não duplicam).
- Download concluído: `GET /activity/{id}/file` (arquivo original); se não for
  `.fit`, cai para `GET /activity/{id}/fit-file` (FIT gerado pelo Intervals).

> ⚠️ **Webhook do Intervals.icu:** webhooks oficiais só existem para **OAuth
> apps** (registro em https://intervals.icu/oauth/apply); chave de API pessoal
> não tem webhook. Por isso o serviço também **sonda** as atividades recentes a
> cada `INTERVALS_POLL_MINUTES` — a volta funciona mesmo sem webhook. Se você
> registrar um OAuth app, aponte o webhook dele para
> `http://SEU_SERVIDOR:8085/webhook/intervals` e configure
> `INTERVALS_WEBHOOK_SECRET` (o Intervals envia o segredo no campo `secret` do
> corpo JSON).

## Rodando localmente (Windows, sem Docker)

```bash
cd D:\desenvolvimento\bot_corrida
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env    # e preencha os valores
python -m uvicorn src.main:app --host 127.0.0.1 --port 8000
```

- Healthcheck: http://127.0.0.1:8000/health
- O primeiro ciclo TP ➔ Intervals roda logo após a subida; depois a cada
  `SYNC_INTERVAL_MINUTES`.
- Logs saem no console.

### Variáveis do `.env`

| Variável | Descrição |
|---|---|
| `TP_SESSION_COOKIE` | valor do cookie `Production_tpAuth` |
| `TP_ATHLETE_ID` | ID numérico do atleta no TP |
| `INTERVALS_API_KEY` | chave de API do Intervals.icu |
| `INTERVALS_ATHLETE_ID` | ID do atleta no Intervals.icu |
| `TELEGRAM_TOKEN` / `TELEGRAM_CHAT_ID` | bot e chat das notificações |
| `SYNC_DAYS_BACK` / `SYNC_DAYS_AHEAD` | janela do calendário (padrão 2 / 7 dias) |
| `SYNC_INTERVAL_MINUTES` | intervalo do job de ida (padrão 15) |
| `INTERVALS_POLL_MINUTES` | sondagem de concluídos (padrão 15; `0` desativa) |
| `INTERVALS_WEBHOOK_SECRET` | segredo do webhook (vazio = sem verificação) |
| `PORT` | porta local (padrão 8000; Docker ignora, usa 8000 interno) |

## Rodando na VPS (Ubuntu, Docker)

O serviço é isolado dos outros apps (ERP / Gestor Financeiro) e publica a
**porta 8085**.

```bash
# no servidor, dentro da pasta do projeto (com o .env preenchido)
docker compose up -d --build
docker compose logs -f          # acompanhar logs
docker compose restart          # após mudar o .env (ex.: cookie novo do TP)
```

- Healthcheck: `http://localhost:8085/health`
- Webhook (se tiver OAuth app): `http://SEU_HOST:8085/webhook/intervals`
- O estado de dedup fica em `./data/sync_state.json` (volume), sobrevivendo a
  rebuilds.
- Se quiser expor o webhook na internet, coloque atrás do seu proxy/reverso
  existente com HTTPS — não abra a 8085 direto sem necessidade.

## Dedup e comportamento

- `data/sync_state.json` guarda a assinatura de cada treino enviado. Um treino
  do TP só é reenviado se **mudar** (data, duração, estrutura...); o upsert por
  `external_id` atualiza o evento no Intervals sem duplicar.
- Atividades concluídas são identificadas pelo ID (imutável): cada uma sobe ao
  TP uma única vez, venha do webhook ou da sondagem.
- Falhas repetidas na sondagem geram **um** alerta no Telegram (não um a cada
  15 min), até o erro mudar — mesma ideia do script legacy.
- Treinos do TP **sem estrutura** não geram `.fit` no endpoint `fordevice/fit`;
  o erro é logado e notificado (o treino continua aparecendo no TP normalmente).
