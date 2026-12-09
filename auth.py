"""Fyers v3 authentication with browser login, token caching, refresh and TOTP.

The browser login and OTP remain interactive only when no usable cached token
exists. Tokens are stored outside the repository by default at
``~/.fyers/token.json``.

Optional TOTP auto-login (enabled only when fy_id, pin and totp_key are set in
.env, see setup_totp.py):

    python auth.py           # unchanged: cached token -> refresh -> browser login
    python auth.py --totp    # fresh TOTP login (used by the daily cron job)
    python auth.py --auto    # non-interactive: cached token -> TOTP login -> refresh token
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import getpass
import json
import os
import sys
import time
import warnings
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import requests
from dotenv import load_dotenv
from fyers_apiv3 import fyersModel
from playwright.sync_api import Error as PlaywrightError
from playwright.sync_api import sync_playwright


load_dotenv()

TOKEN_ENDPOINT = "https://api-t1.fyers.in/api/v3/validate-authcode"
REFRESH_ENDPOINT = "https://api-t1.fyers.in/api/v3/validate-refresh-token"
# Fyers web-login endpoints used by TOTP auto-login. Fyers does not officially
# document these for API users and may change them without notice.
LOGIN_BASE = "https://api-t2.fyers.in/vagator/v2"
AUTHORIZE_ENDPOINT = "https://api-t1.fyers.in/api/v3/token"
TOTP_STEP_SECONDS = 30


class FyersAuthenticationError(RuntimeError):
    """Interactive login/configuration is needed; never expose credential values."""


class FyersTotpLoginError(RuntimeError):
    """A TOTP login step failed. The message names the step and never holds secrets."""

    def __init__(self, step: str, detail: str):
        super().__init__(f"{step}: {detail}")
        self.step = step


def safe_reason(exc: BaseException) -> str:
    """Describe a failure without echoing values that might contain credentials."""
    if isinstance(exc, (FyersTotpLoginError, FyersAuthenticationError)):
        return str(exc)
    if isinstance(exc, requests.RequestException):
        return f"network error ({type(exc).__name__})"
    return type(exc).__name__


def totp_configured() -> bool:
    return all(os.getenv(name) for name in ("fy_id", "pin", "totp_key"))


def trading_credentials() -> tuple[str, str]:
    """Validate or refresh credentials without browser prompts in the trading loop."""
    client_id = os.getenv("FYERS_CLIENT_ID") or os.getenv("client_id")
    if not client_id:
        raise FyersAuthenticationError("Fyers client ID is missing. Configure .env and run python auth.py.")
    cached = read_tokens()
    # An old environment override must not hide a newly generated cache token.
    candidates = dict.fromkeys((os.getenv("FYERS_ACCESS_TOKEN"), cached.get("access_token")))
    for token in candidates:
        if token and access_token_works(client_id, token):
            return client_id, token
    totp_failure = None
    if totp_configured():
        # TOTP is the primary login; the refresh token is only a fallback.
        try:
            return client_id, _trading_totp_login(client_id, cached)
        except FyersAuthenticationError as exc:
            totp_failure = exc
            print(f"{exc} Trying refresh token.", flush=True)
    refresh_token = os.getenv("refresh_token") or cached.get("refresh_token")
    secret_key, pin = os.getenv("secret_key"), os.getenv("pin")
    if not (refresh_token and secret_key and pin):
        if totp_failure:
            raise totp_failure
        raise FyersAuthenticationError(
            "Fyers access token is unusable and automatic refresh needs a refresh token, secret_key and pin. "
            "Run python auth.py interactively on this server before starting the engine. "
            "A token file existing does not mean its token is valid."
        )
    try:
        refreshed = refresh_access_token(client_id, secret_key, refresh_token, pin)
        token = refreshed.get("access_token")
        if not token or not access_token_works(client_id, token):
            raise ValueError("Refreshed token failed validation")
        write_tokens({**cached, **refreshed})
    except Exception:
        # Refresh responses/exceptions can include credentials; do not forward them.
        raise FyersAuthenticationError(
            "Fyers automatic token refresh failed. Run python auth.py interactively on this server."
        ) from None
    print("Fyers access token refreshed and validated.", flush=True)
    return client_id, token


def _trading_totp_login(client_id: str, cached: dict[str, str]) -> str:
    try:
        tokens = totp_login()
        if not access_token_works(client_id, tokens["access_token"]):
            raise FyersTotpLoginError("validate", "new access token failed the profile check")
    except Exception as exc:
        raise FyersAuthenticationError(
            f"Fyers TOTP login failed ({safe_reason(exc)}). Run python auth.py interactively on this server."
        ) from None
    write_tokens({**cached, **tokens})
    print("Fyers TOTP login succeeded; access token validated.", flush=True)
    return tokens["access_token"]


def required_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required .env variable: {name}")
    return value


def token_path() -> Path:
    configured = os.getenv("token_file", "~/.fyers/token.json")
    return Path(os.path.expanduser(configured))


def read_tokens() -> dict[str, str]:
    """Read cached credentials without printing or exposing their values."""
    try:
        data = json.loads(token_path().read_text(encoding="utf-8"))
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def write_tokens(tokens: dict[str, str]) -> None:
    """Atomically cache tokens outside the repository."""
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(f"{path.suffix}.tmp")
    temporary.write_text(json.dumps(tokens, indent=2), encoding="utf-8")
    temporary.replace(path)
    try:
        path.chmod(0o600)
    except OSError:
        # Windows does not consistently support Unix file modes.
        pass


def app_id_hash(client_id: str, secret_key: str) -> str:
    return hashlib.sha256(f"{client_id}:{secret_key}".encode("utf-8")).hexdigest()


def response_is_ok(response: Any) -> bool:
    return isinstance(response, dict) and (
        response.get("s") == "ok" or response.get("code") in {200, 201}
    )


def extract_auth_code(url: str, expected_state: str) -> str | None:
    """Extract and validate auth_code from a Fyers redirect URL."""
    parsed = urlsplit(url)
    values: dict[str, list[str]] = parse_qs(parsed.query, keep_blank_values=True)
    for key, value in parse_qs(parsed.fragment, keep_blank_values=True).items():
        values.setdefault(key, value)

    error = values.get("error", [""])[0]
    if error:
        raise RuntimeError("Fyers login failed; retry authentication")

    returned_state = values.get("state", [None])[0]
    if returned_state and returned_state != expected_state:
        raise RuntimeError("Fyers redirect state does not match the .env state")

    return (values.get("auth_code") or values.get("code") or [None])[0]


def manual_auth_code(login_url: str, expected_state: str) -> str:
    """Print the login URL and accept a redirect URL/code in a headless shell."""
    print("Open this Fyers login URL in a browser on your local machine:")
    print(login_url)
    try:
        with warnings.catch_warnings():
            # getpass otherwise falls back to echoed input when no TTY exists.
            warnings.simplefilter('error', getpass.GetPassWarning)
            entered = getpass.getpass("Paste the full redirect URL or auth_code here (hidden): ").strip()
    except getpass.GetPassWarning:
        raise RuntimeError("Hidden credential input requires an interactive terminal") from None
    if not entered:
        raise RuntimeError("No auth_code or redirect URL was provided")

    candidate_url = entered
    if "auth_code=" in entered and "://" not in entered:
        candidate_url = f"https://localhost/?{entered}"
    return extract_auth_code(candidate_url, expected_state) or entered


def browser_auth_code(login_url: str, expected_state: str) -> str:
    """Use Chromium or a manual paste flow to obtain auth_code."""
    timeout = int(os.getenv("auth_timeout_seconds", "300"))
    headless = os.getenv("browser_headless", "false").lower() == "true"
    if headless or (os.name != "nt" and not os.getenv("DISPLAY")):
        return manual_auth_code(login_url, expected_state)

    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=headless)
        page = browser.new_page()
        try:
            try:
                page.goto(login_url, wait_until="domcontentloaded")
            except PlaywrightError:
                # A registered redirect URI may not serve a page. The URL can
                # still contain the auth_code after the redirect.
                pass

            print("Complete Fyers login/OTP in the browser window.")
            print(f"Waiting up to {timeout} seconds for the redirect...")
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                code = extract_auth_code(page.url, expected_state)
                if code:
                    return code
                page.wait_for_timeout(1000)
            raise TimeoutError("Timed out waiting for the Fyers auth redirect")
        finally:
            browser.close()


def build_client(client_id: str, access_token: str) -> Any:
    return fyersModel.FyersModel(
        token=access_token,
        is_async=False,
        client_id=client_id,
        log_path="",
    )


def access_token_works(client_id: str, access_token: str) -> bool:
    """Validate the cached token with a lightweight profile request."""
    try:
        return response_is_ok(build_client(client_id, access_token).get_profile())
    except Exception:
        return False


def exchange_auth_code(app_session: Any, auth_code: str) -> dict[str, str]:
    try:
        app_session.set_token(auth_code)
        response = app_session.generate_token()
    except Exception:
        raise RuntimeError("Fyers authorization-code exchange failed") from None
    if not isinstance(response, dict) or (not response_is_ok(response) and "access_token" not in response):
        raise RuntimeError("Fyers authorization-code exchange failed")
    tokens = {
        key: str(response[key])
        for key in ("access_token", "refresh_token")
        if response.get(key)
    }
    if "access_token" not in tokens:
        raise RuntimeError("Fyers authorization response did not contain access_token")
    return tokens


def refresh_access_token(
    client_id: str, secret_key: str, refresh_token: str, pin: str
) -> dict[str, str]:
    """Use Fyers' refresh endpoint and retain the existing refresh token."""
    response = requests.post(
        REFRESH_ENDPOINT,
        json={
            "grant_type": "refresh_token",
            "appIdHash": app_id_hash(client_id, secret_key),
            "refresh_token": refresh_token,
            "pin": pin,
        },
        headers={"Content-Type": "application/json", "User-Agent": "fyers-auth-mvp/1.0"},
        timeout=30,
    )
    response.raise_for_status()
    data = response.json()
    if not response_is_ok(data) and "access_token" not in data:
        raise RuntimeError(f"Fyers refresh failed: {data}")
    if not data.get("access_token"):
        raise RuntimeError("Fyers refresh response did not contain access_token")
    return {
        "access_token": str(data["access_token"]),
        "refresh_token": str(data.get("refresh_token", refresh_token)),
    }


def _b64(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _login_post(step: str, url: str, payload: dict[str, Any], headers: dict[str, str] | None = None) -> dict[str, Any]:
    """POST one login step; raise a FyersTotpLoginError naming the step on failure."""
    try:
        response = requests.post(
            url,
            json=payload,
            headers={"Content-Type": "application/json", "User-Agent": "fyers-auth-mvp/1.0", **(headers or {})},
            timeout=30,
            allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise FyersTotpLoginError(step, f"network error ({type(exc).__name__})") from None
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise FyersTotpLoginError(step, f"unexpected HTTP {response.status_code} response")
    if response.status_code >= 400 or data.get("s") == "error" or (
        isinstance(data.get("code"), int) and data["code"] < 0
    ):
        # Fyers error messages are short public texts such as "invalid request".
        message = str(data.get("message") or "error")[:200]
        raise FyersTotpLoginError(step, f"{message} ({data.get('code')})")
    return data


def _current_totp(secret: str) -> str:
    import pyotp

    totp = pyotp.TOTP(secret.replace(" ", "").upper())
    # Avoid sending a code that expires before Fyers checks it.
    remaining = TOTP_STEP_SECONDS - (time.time() % TOTP_STEP_SECONDS)
    if remaining < 5:
        time.sleep(remaining + 1)
    return totp.now()


def totp_login() -> dict[str, str]:
    """Log in with fy_id + TOTP + PIN and return fresh access/refresh tokens.

    Steps: send_login_otp_v2 -> verify_otp -> verify_pin_v2 -> authorize -> validate-authcode.
    """
    fy_id = required_env("fy_id").strip().upper()
    pin = required_env("pin").strip()
    totp_key = required_env("totp_key")
    client_id = required_env("client_id")
    secret_key = required_env("secret_key")
    redirect_uri = required_env("redirect_uri")
    if "-" not in client_id:
        raise FyersTotpLoginError("config", "client_id must look like APPID-100")
    app_id, app_type = client_id.rsplit("-", 1)

    data = _login_post("send_login_otp_v2", f"{LOGIN_BASE}/send_login_otp_v2", {"fy_id": _b64(fy_id), "app_id": "2"})
    request_key = data.get("request_key")
    if not request_key:
        raise FyersTotpLoginError("send_login_otp_v2", "no request_key in response")

    data = _login_post("verify_otp", f"{LOGIN_BASE}/verify_otp", {"request_key": request_key, "otp": _current_totp(totp_key)})
    request_key = data.get("request_key")
    if not request_key:
        raise FyersTotpLoginError("verify_otp", "no request_key in response")

    data = _login_post(
        "verify_pin_v2",
        f"{LOGIN_BASE}/verify_pin_v2",
        {"request_key": request_key, "identity_type": "pin", "identifier": _b64(pin)},
    )
    session_token = (data.get("data") or {}).get("access_token")
    if not session_token:
        raise FyersTotpLoginError("verify_pin_v2", "no session token in response")

    data = _login_post(
        "authorize",
        AUTHORIZE_ENDPOINT,
        {
            "fyers_id": fy_id,
            "app_id": app_id,
            "redirect_uri": redirect_uri,
            "appType": app_type,
            "code_challenge": "",
            "state": os.getenv("state") or "sample_state",
            "scope": "",
            "nonce": "",
            "response_type": "code",
            "create_cookie": True,
        },
        headers={"Authorization": f"Bearer {session_token}"},
    )
    redirect_url = data.get("Url") or data.get("url") or ""
    auth_code = (parse_qs(urlsplit(redirect_url).query).get("auth_code") or [None])[0]
    if not auth_code:
        raise FyersTotpLoginError("authorize", "no auth_code returned (is the API app active and the redirect_uri right?)")

    app_session = fyersModel.SessionModel(
        client_id=client_id,
        redirect_uri=redirect_uri,
        response_type="code",
        secret_key=secret_key,
        grant_type="authorization_code",
    )
    try:
        return exchange_auth_code(app_session, auth_code)
    except Exception as exc:
        raise FyersTotpLoginError("validate-authcode", safe_reason(exc)) from None


def _stamp(message: str) -> None:
    print(f"[{datetime.now().astimezone():%Y-%m-%d %H:%M:%S %Z}] {message}", flush=True)


def run_totp_login() -> int:
    """Force a fresh TOTP login, cache and validate the token. Returns an exit code."""
    client_id = required_env("client_id")
    try:
        tokens = totp_login()
    except Exception as exc:
        _stamp(f"TOTP login FAILED: {safe_reason(exc)}")
        return 1
    if not access_token_works(client_id, tokens["access_token"]):
        _stamp("TOTP login returned a token that failed validation.")
        return 1
    write_tokens({**read_tokens(), **tokens})
    _stamp("TOTP login OK. New access token saved and validated.")
    return 0


def run_auto() -> int:
    """Non-interactive check: cached token -> TOTP login (primary) -> refresh + PIN (fallback)."""
    client_id = required_env("client_id")
    cached = read_tokens()
    for token in dict.fromkeys((os.getenv("FYERS_ACCESS_TOKEN"), cached.get("access_token"))):
        if token and access_token_works(client_id, token):
            _stamp("Cached access token is valid. No login needed.")
            return 0
    if totp_configured() and run_totp_login() == 0:
        return 0
    refresh_token = os.getenv("refresh_token") or read_tokens().get("refresh_token")
    secret_key, pin = os.getenv("secret_key"), os.getenv("pin")
    if not (refresh_token and secret_key and pin):
        _stamp("No valid token, and no TOTP (fy_id, pin, totp_key) or refresh token to log in with. Run setup_totp.py.")
        return 1
    try:
        refreshed = refresh_access_token(client_id, secret_key, refresh_token, pin)
        if access_token_works(client_id, refreshed["access_token"]):
            write_tokens({**read_tokens(), **refreshed})
            _stamp("Access token refreshed with refresh token + PIN and validated.")
            return 0
        _stamp("Refreshed token failed validation.")
    except Exception as exc:
        _stamp(f"Refresh failed ({safe_reason(exc)}).")
    return 1


def main() -> Any:
    redirect_uri = required_env("redirect_uri")
    client_id = required_env("client_id")
    secret_key = required_env("secret_key")
    grant_type = required_env("grant_type")
    response_type = required_env("response_type")
    state = required_env("state")

    app_session = fyersModel.SessionModel(
        client_id=client_id,
        redirect_uri=redirect_uri,
        response_type=response_type,
        state=state,
        secret_key=secret_key,
        grant_type=grant_type,
    )

    cached = read_tokens()
    access_token = os.getenv("FYERS_ACCESS_TOKEN") or cached.get("access_token")
    refresh_token = os.getenv("refresh_token") or cached.get("refresh_token")

    if access_token:
        if access_token_works(client_id, access_token):
            print("Using cached access token.")
        else:
            access_token = None

    if not access_token and refresh_token and os.getenv("pin"):
        try:
            refreshed = refresh_access_token(client_id, secret_key, refresh_token, required_env("pin"))
            cached.update(refreshed)
            write_tokens(cached)
            access_token = refreshed["access_token"]
            print("Access token refreshed successfully.")
        except Exception:
            print("Refresh unavailable; starting browser login")
            access_token = None

    if not access_token:
        auth_code = os.getenv("auth_code") or browser_auth_code(
            app_session.generate_authcode(), state
        )
        tokens = exchange_auth_code(app_session, auth_code)
        cached.update(tokens)
        write_tokens(cached)
        access_token = tokens["access_token"]
        print("Access and refresh tokens generated and cached successfully.")

    fyers = build_client(client_id, access_token)
    try:
        profile = fyers.get_profile()
    except Exception:
        raise RuntimeError("Fyers profile check failed") from None
    if not response_is_ok(profile):
        raise RuntimeError("Fyers profile check failed")
    print("Fyers authentication is ready.")
    return fyers


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Fyers authentication")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--auto", action="store_true", help="non-interactive: cached token, TOTP login, then refresh token")
    mode.add_argument("--totp", action="store_true", help="fresh TOTP login now (daily cron job)")
    args = parser.parse_args()
    if args.auto:
        sys.exit(run_auto())
    if args.totp:
        sys.exit(run_totp_login())
    main()
