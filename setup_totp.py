"""One-time setup for Fyers TOTP auto-login.

Run on the server from the bot folder:

    .venv/bin/python setup_totp.py

It asks for your Fyers client ID, PIN and TOTP secret key (PIN and key are
hidden while typing), saves them to .env, then performs a real TOTP login to
prove the setup works. Values are never printed.
"""
from __future__ import annotations

import base64
import binascii
import getpass
import os
import re
import sys
from pathlib import Path

ENV_PATH = Path(__file__).resolve().parent / ".env"


def read_env_lines() -> list[str]:
    if not ENV_PATH.exists():
        sys.exit(f"{ENV_PATH} not found. Run this from the bot folder on the server.")
    return ENV_PATH.read_text(encoding="utf-8").splitlines()


def current_value(lines: list[str], key: str) -> str | None:
    for line in lines:
        if line.startswith(f"{key}="):
            return line.split("=", 1)[1].strip() or None
    return None


def set_values(lines: list[str], values: dict[str, str]) -> list[str]:
    """Replace the first KEY= line (or '# KEY=' placeholder) per key; drop duplicate active lines; else append."""
    written: set[str] = set()
    updated = []
    for line in lines:
        match = re.match(r"^\s*(#\s*)?([A-Za-z_][A-Za-z0-9_]*)=", line)
        key = match.group(2) if match else None
        if key not in values:
            updated.append(line)
        elif key not in written:
            updated.append(f"{key}={values[key]}")
            written.add(key)
        elif match.group(1):
            updated.append(line)  # keep any later commented line untouched
    missing = [key for key in values if key not in written]
    if missing:
        updated.append("")
        updated.append("# Fyers TOTP auto-login (written by setup_totp.py)")
        updated.extend(f"{key}={values[key]}" for key in missing)
    return updated


def write_env(lines: list[str]) -> None:
    temporary = ENV_PATH.with_suffix(".tmp")
    temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(ENV_PATH)


def ask_hidden(prompt: str) -> str:
    try:
        return getpass.getpass(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nCancelled. Nothing was changed.")


def ask_fy_id(existing: str | None) -> str:
    hint = f" [Enter keeps {existing}]" if existing else ""
    try:
        entered = input(f"Fyers client ID (e.g. AB12345){hint}: ").strip().upper()
    except (EOFError, KeyboardInterrupt):
        sys.exit("\nCancelled. Nothing was changed.")
    value = entered or (existing or "").upper()
    if not re.fullmatch(r"[A-Z0-9]{4,12}", value):
        sys.exit("Client ID looks wrong (letters and digits only, e.g. AB12345). Nothing was changed.")
    return value


def ask_pin() -> str:
    for _ in range(3):
        pin = ask_hidden("Fyers 4-digit PIN (hidden): ")
        if not re.fullmatch(r"\d{4}", pin):
            print("PIN must be exactly 4 digits. Try again.")
            continue
        if ask_hidden("Type the PIN again to confirm (hidden): ") == pin:
            return pin
        print("PINs did not match. Try again.")
    sys.exit("PIN not set. Nothing was changed.")


def ask_totp_key() -> str:
    for _ in range(3):
        key = ask_hidden("TOTP secret key, or the otpauth:// link from the QR code (hidden): ").strip()
        if key.lower().startswith("otpauth://"):
            from urllib.parse import parse_qs, urlsplit

            key = (parse_qs(urlsplit(key).query).get("secret") or [""])[0]
        key = key.replace(" ", "").upper()
        if re.fullmatch(r"\d{6,8}", key):
            print("That is a 6-digit login code, not the secret key. Use the long key Fyers shows "
                  "under the QR code when enabling External 2FA TOTP. Try again.")
            continue
        bad = sorted(set(re.sub(r"[A-Z2-7]", "", key)))
        if bad:
            print(f"The key contains characters a TOTP key never has: {' '.join(bad)} "
                  "(only letters A-Z and digits 2-7 are allowed). Try again.")
            continue
        try:
            base64.b32decode(key + "=" * (-len(key) % 8), casefold=True)
        except (binascii.Error, ValueError):
            print(f"The key has {len(key)} characters, which is not a valid TOTP key length "
                  "(Fyers keys are 32). A character is probably missing or extra - copy-paste it "
                  "instead of typing. Try again.")
            continue
        if len(key) < 16:
            print("TOTP secret is too short (Fyers keys are usually 32 characters). Try again.")
            continue
        return key
    sys.exit("TOTP key not set. Nothing was changed.")


def test_login() -> bool:
    os.environ.pop("pin", None)
    os.environ.pop("totp_key", None)
    os.environ.pop("fy_id", None)
    from dotenv import load_dotenv

    load_dotenv(ENV_PATH, override=True)
    import auth

    missing = [name for name in ("client_id", "secret_key", "redirect_uri") if not os.getenv(name)]
    if missing:
        print(f"Cannot test yet: {', '.join(missing)} missing in .env.")
        return False
    print("Testing TOTP login with Fyers...")
    try:
        tokens = auth.totp_login()
    except Exception as exc:
        print(f"TOTP login FAILED: {auth.safe_reason(exc)}")
        return False
    if not auth.access_token_works(os.environ["client_id"], tokens["access_token"]):
        print("TOTP login returned a token that failed validation.")
        return False
    auth.write_tokens({**auth.read_tokens(), **tokens})
    print("TOTP login OK. New access token saved and validated.")
    return True


def main() -> None:
    print("Fyers TOTP auto-login setup")
    print("Your PIN and TOTP key are hidden while you type and are never printed.\n")
    lines = read_env_lines()
    fy_id = ask_fy_id(current_value(lines, "fy_id"))
    pin = ask_pin()
    totp_key = ask_totp_key()
    write_env(set_values(lines, {"fy_id": fy_id, "pin": pin, "totp_key": totp_key}))
    print(f"\nSaved fy_id, pin and totp_key to {ENV_PATH}.\n")
    if test_login():
        print("\nSetup complete. The bot will log in to Fyers by itself every weekday morning (cron 07:15).")
        return
    print("\nThe values are saved, but the test login failed. Check the message above:")
    print("  - verify_otp failed  -> TOTP key is wrong, or server clock is off")
    print("  - verify_pin failed  -> PIN is wrong")
    print("  - send_login_otp     -> client ID is wrong, or External 2FA TOTP is not enabled in Fyers")
    print("Run this script again to re-enter the values.")
    sys.exit(1)


if __name__ == "__main__":
    main()
