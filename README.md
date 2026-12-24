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
  auth.py          # renovacao automatica do cookie do TP (login -> tp_cookie.txt)
  tp_api.py        # cliente TrainingPeaks (cookie -> token Bearer)
  intervals_api.py # cliente Intervals.icu (Basic Auth API_KEY)
  notify.py        # Telegram
  state.py         # dedup persistente em data/sync_state.json
  main.py          # FastAPI + APScheduler (jobs e webhook)
data/              # estado de sincronização (volume no Docker)
```

## Como a autenticação funciona

**TrainingPeaks:** o cookie de sessão `Production_tpAuth` (válido por ~30–60
dias) é renovado **automaticamente** pelo `src/auth.py`: com `TP_USERNAME` e
`TP_PASS` no `.env`, um job do APScheduler reloga a cada 7 dias (e também na
subida) e salva o valor novo em `data/tp_cookie.txt`. O login usa o formulário
web (`POST https://home.trainingpeaks.com/login` com token antiforgery, só
`requests`); se o TP exigir captcha/MFA, há fallback com Playwright headless
(já instalado na imagem Docker). O cookie novo é validado contra o endpoint de
token antes de ser gravado.

O `tp_api.py` lê o cookie **sempre de `data/tp_cookie.txt`**; o
`TP_SESSION_COOKIE` do `.env` é apenas o fallback inicial enquanto o arquivo
não existir. O código monta o header `Cookie: Production_tpAuth=<valor>` e o
envia a `GET https://tpapi.trainingpeaks.com/users/v3/token`, que devolve um
token Bearer de ~1 h. Todas as demais chamadas usam
`Authorization: Bearer <token>`; em 401 o token é renovado — e se o **cookie**
tiver expirado, o login automático roda na hora e a chamada é repetida. Se a
renovação falhar (senha errada, MFA, captcha), o serviço avisa no Telegram.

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
| `TP_THRESHOLD_HR` | LTHR (limiar de FC) configurado no TP, em BPM (padrão 179; usado para converter alvos de FC % do limiar em BPM absoluto no Intervals) |
| `MAX_HR` | FC máxima do atleta em BPM (padrão 171; alvos de FC acima disso são capados) |
| `INTERVALS_API_KEY` | chave de API do Intervals.icu |
| `INTERVALS_ATHLETE_ID` | ID do atleta no Intervals.icu |
| `TELEGRAM_TOKEN` / `TELEGRAM_CHAT_ID` | bot e chat das notificações |
| `SYNC_DAYS_BACK` / `SYNC_DAYS_AHEAD` | janela do calendário (padrão 2 / 7 dias) |
| `SYNC_INTERVAL_MINUTES` | intervalo do job de ida (padrão 15) |
| `INTERVALS_POLL_MINUTES` | sondagem de concluídos (padrão 15; `0` desativa) |
| `INTERVALS_WEBHOOK_SECRET` | segredo do webhook (vazio = webhook desativado, retorna 503) |
| `SHOE_WATCH` | nome do tênis acompanhado na tabela de km (padrão "Leili 1.0") |
| `PORT` | porta local (padrão 8000; Docker ignora, usa 8000 interno) |

## Rodando na VPS (Ubuntu, Docker)

O serviço é isolado dos outros apps (ERP / Gestor Financeiro) e publica a
**porta 8085 em `127.0.0.1`** (acessível apenas localmente ou via proxy reverso).

```bash
# no servidor, dentro da pasta do projeto (com o .env preenchido)
docker compose up -d --build
docker compose logs -f          # acompanhar logs
docker compose restart          # após mudar o .env (ex.: cookie novo do TP)
```

### Atualizando (deploy por git pull)

A pasta do servidor (`/opt/treino-bot`) é um **clone deste repo**. O `.env`,
o estado em `data/` e os backups `backup_*/` ficam de fora do git — um
`pull` nunca sobrescreve nada de runtime:

```bash
ssh linveo
cd /opt/treino-bot
git pull                        # traz o código novo
docker compose up -d --build    # reconstrói e reinicia
curl -s http://localhost:8085/health
```

- Se um pull reclamar de conflito em arquivo rastreado, o arquivo mudou no
  repo **e** no servidor — resolva com `git stash && git pull && git stash pop`
  e confira antes de seguir.
- `data/` é volume Docker: rebuild não apaga `sync_state.json`,
  `tp_cookie.txt` nem a tabela de km do tênis.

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

## Quilometragem do tênis (`data/leili_km_history.csv`)

O bot mantém uma **tabela simples em CSV** com a quilometragem acumulada do
tênis acompanhado (padrão: **Leili 1.0**, configurável em `SHOE_WATCH` no
`.env`). Não usa Excel nem Google Sheets — só arquivos no servidor:

```
data/leili_km_history.csv   # a tabela (fonte da verdade, uma linha por dia)
data/leili_km_history.txt   # o mesmo em texto legível
```

- **Fonte do valor:** o campo `actualDistance` do equipamento no próprio
  TrainingPeaks (`GET /fitness/v1/athletes/{id}/equipment`), que o TP recalcula
  a cada treino vinculado ao tênis — a tabela nunca desanda.
- **Quando atualiza:** a cada ciclo de sincronização (job `shoe_km_update`) e
  logo após cada treino concluído subir ao TP. Se o km não mudou, nada é
  gravado nem notificado.
- **Regras:** uma linha por dia (treinos no mesmo dia atualizam a linha);
  delta = hoje − último dia anterior; se o TP devolver um valor menor, o
  maior é mantido (contador de tênis não anda para trás).
- **Notificação:** quando o km muda, vai uma mensagem ao Telegram com o
  acumulado, o delta do dia e o nº de treinos.

Manual (a qualquer momento, local ou dentro do container):

```bash
python track_leili.py                 # consulta o TP e atualiza a tabela
python track_leili.py --check         # só consulta, não grava
python track_leili.py --no-telegram   # atualiza sem notificar
# no Docker:
docker compose exec treino-sync python track_leili.py
```

Exemplo de conteúdo:

```
date,equipment_id,equipment_name,km_total,km_delta,n_workouts
2026-12-09,1310713,Leili 1.0,500.66,500.66,44
```

Módulos: `src/km_log.py` (persistência CSV/TXT atômica) e `src/shoe_km.py`
(consulta ao TP + regras). A variável `SHOE_WATCH` do `.env` define o tênis
acompanhado (case-insensitive; vários separados por vírgula).
