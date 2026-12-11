"""Renovacao automatica do cookie de sessao do TrainingPeaks (Production_tpAuth).

O cookie expira a cada ~30-60 dias. Este modulo faz login de novo com
TP_USERNAME / TP_PASS do .env e grava o valor novo em data/tp_cookie.txt.

ABORDAGEM A (principal, so requests): o login web do TP e um POST de
formulario em https://home.trainingpeaks.com/login. Fluxo verificado por
sondagem ao vivo (2026-11):

  1. GET /login -> HTML com o campo hidden __RequestVerificationToken e
     Set-Cookie: __RequestVerificationToken=... (o MESMO request precisa
     mandar o cookie de volta no POST, senao o TP redireciona para
     /tp/Error/EnableCookies).
  2. POST /login com os campos do formulario (Username, Password,
     __RequestVerificationToken, CaptchaHidden=true, CaptchaToken,
     Attempts, SelectedMfaMethod, submit). Credencial errada devolve 200
     com a mensagem "The username or password you entered is incorrect.";
     credencial certa devolve 302 e o Set-Cookie do Production_tpAuth
     (dominio .trainingpeaks.com).
  3. O CaptchaToken pode ir vazio nesse fluxo (reCAPTCHA v3 so e exigido
     em situacoes de risco); se o TP passar a exigir, caimos na abordagem B.

  NAO existe grant_type=password publico: oauth.trainingpeaks.com/api/v1/token
  responde 404 e /oauth/token exige client_id de app registrado (401).

ABORDAGEM B (fallback, Playwright headless): abre o formulario de login num
Chromium de verdade (resolve captcha v3, cookies e redirects sozinho),
preenche TP_USERNAME/TP_PASS e captura o cookie Production_tpAuth do
contexto. Requer `pip install playwright` + `playwright install chromium`
(no Docker a imagem ja traz isso; veja Dockerfile).

O valor novo e validado contra GET /users/v3/token antes de ser gravado,
para nunca sobrescrever um cookie bom com lixo.
"""
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from urllib.parse import quote

import requests

from .config import config

log = logging.getLogger("bot_corrida.auth")

LOGIN_URL = "https://home.trainingpeaks.com/login"
TOKEN_URL = "https://tpapi.trainingpeaks.com/users/v3/token"
COOKIE_NAME = "Production_tpAuth"
TIMEOUT = 60
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# Retry curto para a abordagem A: o gateway do TP responde 502/503/504
# "Gateway Time-out" em picos (temporario) -- esperar uns segundos e
# reenviar resolve sem abortar a renovacao inteira.
RETRY_ATTEMPTS = 3
RETRY_PAUSE_S = 5.0  # pausa entre tentativas (requests)
RETRYABLE_STATUS = {502, 503, 504}

# Evita dois refresh simultaneos (job de 7 dias + retry de 401 do tp_api)
_refresh_lock = threading.Lock()


def cookie_file_path() -> str:
    return os.path.join(config.data_dir, "tp_cookie.txt")


def save_cookie(value: str) -> None:
    """Grava o VALOR puro do Production_tpAuth em data/tp_cookie.txt."""
    os.makedirs(config.data_dir, exist_ok=True)
    path = cookie_file_path()
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="ascii") as f:
        f.write(value.strip() + "\n")
    os.replace(tmp, path)  # troca atomica: leitor nunca ve arquivo pela metade
    log.info("Cookie do TP renovado e salvo em %s", path)


def read_cookie_file() -> str | None:
    """Le o cookie salvo em disco; None se nao existir/estiver vazio."""
    try:
        with open(cookie_file_path(), encoding="ascii") as f:
            value = f.read().strip()
        return value or None
    except FileNotFoundError:
        return None


def validate_cookie(value: str) -> bool:
    """True se o cookie ainda autentica no endpoint de token do TP."""
    try:
        resp = requests.get(
            TOKEN_URL,
            headers={"Cookie": f"{COOKIE_NAME}={value}", "Accept": "application/json"},
            timeout=TIMEOUT,
        )
        return resp.status_code == 200
    except requests.RequestException as e:
        log.warning("Validacao do cookie falhou por rede: %s", e)
        return False


# ---------------------------------------------------------------- Abordagem A

def _request_with_retry(
    session: requests.Session, method: str, url: str, **kwargs
) -> requests.Response:
    """GET/POST com retry: timeout de rede e 502/503/504 do gateway sao
    temporarios (504 Gateway Time-out visto em prod apos restart). Espera
    alguns segundos entre as tentativas antes de desistir.
    """
    last_exc: Exception | None = None
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            resp = session.request(method, url, **kwargs)
        except requests.RequestException as e:  # Timeout/ConnectionError
            last_exc = e
        else:
            if resp.status_code in RETRYABLE_STATUS:
                last_exc = requests.HTTPError(
                    f"{resp.status_code} do gateway em {url}", response=resp
                )
            else:
                resp.raise_for_status()
                return resp
        if attempt < RETRY_ATTEMPTS:
            log.warning(
                "TP %s %s falhou (%s); tentativa %d/%d, tentando de novo em %.0fs...",
                method, url, last_exc, attempt, RETRY_ATTEMPTS, RETRY_PAUSE_S,
            )
            time.sleep(RETRY_PAUSE_S)
    assert last_exc is not None  # o loop sempre retorna ou define last_exc
    raise last_exc


def _login_via_requests() -> str:
    """Login por formulario HTTP puro. Devolve o valor do Production_tpAuth.

    Levanta RuntimeError com mensagem explicativa se o TP recusar (senha
    errada, captcha exigido, MFA, mudanca de layout) -- o chamador entao
    tenta a abordagem B.
    """
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})

    page = _request_with_retry(session, "GET", LOGIN_URL, timeout=TIMEOUT)
    m = re.search(
        r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', page.text
    )
    if not m:
        raise RuntimeError("Pagina de login do TP mudou: campo __RequestVerificationToken nao encontrado.")
    antiforgery = m.group(1)

    resp = _request_with_retry(
        session,
        "POST",
        LOGIN_URL,
        data={
            "__RequestVerificationToken": antiforgery,
            "CaptchaHidden": "true",
            "CaptchaToken": "",  # vazio funciona no fluxo normal (verificado)
            "Attempts": "",
            "SelectedMfaMethod": "",
            "Username": config.tp_username,
            "Password": config.tp_pass,
            "submit": "",
        },
        headers={"Referer": LOGIN_URL},
        timeout=TIMEOUT,
        allow_redirects=True,
    )

    cookie = session.cookies.get(COOKIE_NAME)
    if cookie:
        return cookie

    # Sem cookie: diagnostica pelo corpo/destino para uma mensagem util.
    body = resp.text
    if "invalid_credentials_message" in body or "username or password you entered is incorrect" in body:
        raise RuntimeError("TP recusou o login: TP_USERNAME/TP_PASS incorretos no .env.")
    if "EnableCookies" in resp.url:
        raise RuntimeError("TP redirecionou para EnableCookies (sessao/cookie de formulario rejeitada).")
    if "mfa" in resp.url.lower() or "SelectedMfaMethod" in body and "verification" in body.lower():
        raise RuntimeError("TP exigiu MFA/verificacao extra para este login.")
    if "captcha" in body.lower() and "grecaptcha" not in body:
        raise RuntimeError("TP parece ter exigido captcha interativo no login.")
    raise RuntimeError(
        f"Login no TP nao devolveu {COOKIE_NAME} (status {resp.status_code}, url final {resp.url})."
    )


# ---------------------------------------------------------------- Abordagem B

# Banner de consentimento OneTrust (home.trainingpeaks.com). O overlay
# div.onetrust-pc-dark-filter cobre a pagina e intercepta pointer events
# (erro visto em prod: "<div class='onetrust-pc-dark-filter ot-fade-in'>
# </div> ... intercepts pointer events" no clique do submit). Sem aceitar/
# fechar o banner, o click no #btnSubmit nunca chega ao botao.
_ONETRUST_BANNER = (
    "#onetrust-consent-sdk, #onetrust-banner-sdk, div.onetrust-pc-dark-filter"
)
_ONETRUST_ACCEPT = (
    "button#onetrust-accept-btn-handler",
    "#onetrust-accept-btn-handler",
    "#onetrust-reject-all-handler",  # recusar tambem tira o overlay
    "#onetrust-close-btn-container button",
    "button.onetrust-close-btn-handler",
)


def _onetrust_pre_cookies() -> list[dict]:
    """Cookies que marcam o banner OneTrust como 'ja respondido'.

    Injetados no contexto ANTES do goto, impedem o banner de aparecer
    (melhor do que ter que fecha-lo). Best-effort: se a OneTrust ignorar,
    o clique de aceite em _dismiss_onetrust_banner cobre o caso.
    """
    now = datetime.now(timezone.utc)
    # OptanonAlertBoxClosed: data ISO do fechamento (o SDK compara com a
    # data atual e so mostra o banner se estiver vencido/ausente).
    alert_closed = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
    datestamp = quote(
        now.strftime("%a %b %d %Y %H:%M:%S GMT+0000 (Coordinated Universal Time)")
    )
    consent = (
        "isGpcEnabled=0&datestamp=" + datestamp
        + "&version=6.30.0&hosts=&groups=C0001%3A1&interactionCount=1"
    )
    return [
        {
            "name": "OptanonAlertBoxClosed",
            "value": alert_closed,
            "domain": ".trainingpeaks.com",
            "path": "/",
        },
        {
            "name": "OptanonConsent",
            "value": consent,
            "domain": ".trainingpeaks.com",
            "path": "/",
        },
    ]


def _dismiss_onetrust_banner(page, wait_ms: int = 3000) -> bool:
    """Verifica se o banner de cookies OneTrust esta presente e o aceita.

    Devolve True se o banner estava visivel e foi clicado. Se nao houver
    banner (cookies pre-injetados ou site sem OneTrust), nao faz nada e
    devolve False -- try/except em tudo para nunca travar o login por
    causa do consentimento.
    """
    # 1) O banner esta visivel agora (ou aparece dentro de wait_ms)? O SDK
    #    da OneTrust e injetado por JS e pode chegar depois do domcontentloaded.
    if wait_ms:
        try:
            page.wait_for_selector(_ONETRUST_BANNER, state="visible", timeout=wait_ms)
        except Exception:
            return False  # banner nao apareceu: nada a fazer
    elif not page.locator(_ONETRUST_BANNER).first.is_visible():
        return False

    log.info("Banner OneTrust visivel; aceitando para liberar o form de login.")
    for sel in _ONETRUST_ACCEPT:
        try:
            btn = page.locator(sel)
            if btn.first.is_visible():
                btn.first.click(timeout=3000)
                break
        except Exception:
            continue  # seletor ausente/clique perdido: tenta o proximo
    else:
        log.warning("Banner OneTrust visivel, mas nenhum botao de aceite funcionou.")

    # O clique remove o overlay de forma assincrona; espera o filtro escuro
    # sair da frente para nao interceptar o click do submit.
    try:
        page.wait_for_selector(
            "div.onetrust-pc-dark-filter", state="hidden", timeout=5000
        )
    except Exception:
        pass  # se seguir na frente, _click_submit tenta force=True
    return True


def _click_submit(page) -> None:
    """Clica no botao de login (#btnSubmit), contornando o overlay OneTrust.

    Tentativas: 1) clique normal; 2) re-aceita o banner (pode ter voltado
    entre o goto e o clique) e clica de novo; 3) force=True, que ignora o
    hit-target check e dispara o evento mesmo com overlay na frente.
    """
    for attempt, kwargs in enumerate(
        (
            {"timeout": 5000},
            {"timeout": 5000},
            {"timeout": 5000, "force": True},
        ),
        start=1,
    ):
        try:
            page.click("#btnSubmit", **kwargs)
            return
        except Exception:
            if attempt == 3:
                raise
            _dismiss_onetrust_banner(page, wait_ms=0)


def _login_via_playwright() -> str:
    """Fallback: Chromium headless preenche o formulario e captura o cookie.

    playwright e importado aqui dentro para que o servico suba normalmente
    mesmo sem a lib instalada (a abordagem A cobre o caso comum).
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as e:
        raise RuntimeError(
            "Abordagem A falhou e o Playwright nao esta instalado. "
            "Rode: pip install playwright && playwright install --with-deps chromium"
        ) from e

    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-blink-features=AutomationControlled"],
        )
        try:
            context = browser.new_context(user_agent=UA, locale="en-US")
            # Pre-consentimento OneTrust: com esses cookies o banner nem
            # chega a aparecer (o overlay nao intercepta o #btnSubmit).
            try:
                context.add_cookies(_onetrust_pre_cookies())
            except Exception as e:
                log.warning("Nao conseguiu pre-injetar cookies OneTrust: %s", e)
            # Stealth minimo: esconde navigator.webdriver (playwright-stealth
            # completo e opcional; se estiver instalado, usamos).
            try:
                from playwright_stealth import stealth_sync  # type: ignore
                stealth = stealth_sync
            except ImportError:
                stealth = None
            page = context.new_page()
            if stealth:
                stealth(page)
            else:
                page.add_init_script(
                    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"
                )

            page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=TIMEOUT * 1000)
            # Banner OneTrust cobre a pagina e intercepta cliques: verifica
            # e aceita ANTES de mexer no formulario.
            _dismiss_onetrust_banner(page, wait_ms=3000)
            # reCAPTCHA v3 preenche o CaptchaToken sozinho; damos um tempo.
            page.wait_for_timeout(2500)
            page.fill('input[name="Username"]', config.tp_username)
            page.fill('input[name="Password"]', config.tp_pass)
            # Re-check instantaneo antes do submit: o SDK da OneTrust pode
            # ter injetado o banner entre o goto e este ponto.
            if page.locator(_ONETRUST_BANNER).first.is_visible():
                _dismiss_onetrust_banner(page, wait_ms=0)
            _click_submit(page)

            # Espera o cookie aparecer (redirect pos-login) ou erro na pagina.
            cookie_value = None
            for _ in range(30):  # ate ~30s
                for c in context.cookies():
                    if c["name"] == COOKIE_NAME and c["value"]:
                        cookie_value = c["value"]
                        break
                if cookie_value:
                    break
                if page.locator('[data_cy="invalid_credentials_message"], [data-cy="invalid_credentials_message"]').count():
                    raise RuntimeError("TP recusou o login (Playwright): usuario/senha incorretos.")
                page.wait_for_timeout(1000)
            if not cookie_value:
                raise RuntimeError(
                    f"Playwright nao capturou {COOKIE_NAME} apos o login "
                    f"(url final: {page.url}). Captcha/MFA pode estar bloqueando."
                )
            return cookie_value
        finally:
            browser.close()


# ---------------------------------------------------------------- API publica

def refresh_tp_cookie() -> str:
    """Renova o Production_tpAuth e salva em data/tp_cookie.txt.

    Tenta a abordagem A (requests); se falhar, a B (Playwright headless).
    O cookie novo so e gravado depois de validar contra o endpoint de token.
    Devolve o valor novo. Levanta RuntimeError se ambas falharem.
    """
    with _refresh_lock:
        if not config.tp_username or not config.tp_pass:
            raise RuntimeError(
                "TP_USERNAME/TP_PASS ausentes no .env; nao da para renovar o cookie automaticamente."
            )
        errors = []
        for name, fn in (("requests", _login_via_requests), ("playwright", _login_via_playwright)):
            try:
                log.info("Renovando cookie do TP via %s...", name)
                value = fn()
                if not validate_cookie(value):
                    raise RuntimeError("cookie capturado nao autenticou no endpoint de token")
                save_cookie(value)
                log.info("Renovacao do cookie do TP concluida via %s.", name)
                return value
            except Exception as e:
                log.warning("Renovacao via %s falhou: %s", name, e)
                errors.append(f"{name}: {e}")
        raise RuntimeError("Falha ao renovar cookie do TP -> " + " | ".join(errors))