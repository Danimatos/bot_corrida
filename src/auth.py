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

def _login_via_requests() -> str:
    """Login por formulario HTTP puro. Devolve o valor do Production_tpAuth.

    Levanta RuntimeError com mensagem explicativa se o TP recusar (senha
    errada, captcha exigido, MFA, mudanca de layout) -- o chamador entao
    tenta a abordagem B.
    """
    session = requests.Session()
    session.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})

    page = session.get(LOGIN_URL, timeout=TIMEOUT)
    page.raise_for_status()
    m = re.search(
        r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', page.text
    )
    if not m:
        raise RuntimeError("Pagina de login do TP mudou: campo __RequestVerificationToken nao encontrado.")
    antiforgery = m.group(1)

    resp = session.post(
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
            # Banner de consentimento OneTrust cobre a pagina e intercepta
            # cliques (visto na VPS): aceita/fecha antes de mexer no form.
            for sel in ("#onetrust-accept-btn-handler", "#onetrust-close-btn-container button"):
                try:
                    btn = page.locator(sel)
                    if btn.count():
                        btn.first.click(timeout=3000)
                        page.wait_for_timeout(500)
                        break
                except Exception:
                    pass  # banner pode nao aparecer; seguimos
            # reCAPTCHA v3 preenche o CaptchaToken sozinho; damos um tempo.
            page.wait_for_timeout(2500)
            page.fill('input[name="Username"]', config.tp_username)
            page.fill('input[name="Password"]', config.tp_pass)
            page.click('button[type="submit"]')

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