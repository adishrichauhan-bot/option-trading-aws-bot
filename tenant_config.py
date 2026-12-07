"""Opt-in per-tenant (per trading account) configuration.

Without ``--tenant`` nothing here runs and the default account keeps using the
repository ``.env`` and the default ``~/.fyers`` paths, exactly as before.

With a tenant, configuration comes ONLY from ``tenants/<tenant>.env`` plus code
defaults. Values from the default ``.env`` (which ``trading.py`` loads at import
time) and account-scoped variables already in the process environment are
removed first, so a key missing from a tenant file can never silently fall back
to another account's credentials, token cache, journal, or risk limits.
"""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Mapping

from dotenv import dotenv_values


REPOSITORY = Path(__file__).resolve().parent
TENANT_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
ORDER_TAG_PATTERN = re.compile(r"[A-Za-z0-9]{1,20}")

# Every key that identifies, authenticates, sizes, or journals one account.
ACCOUNT_SCOPED_KEYS = frozenset({
    "client_id", "FYERS_CLIENT_ID", "secret_key", "redirect_uri", "grant_type",
    "response_type", "state", "auth_code", "pin", "refresh_token",
    "FYERS_ACCESS_TOKEN", "token_file", "TRADE_REGISTRY_PATH",
    "MOCK_TRADE_REGISTRY_PATH", "FYERS_EXPECTED_ACCOUNT_ID",
    "FYERS_SIZING_FRACTION", "FYERS_MAX_QUANTITY", "FYERS_FUNDS_RESERVE",
    "FYERS_SIZING_ROUNDING", "FYERS_PRODUCT_TYPE", "FYERS_ORDER_TAG",
    "TENANT_ENABLED", "TENANT_FORCE_DRY_RUN", "TENANT_ID",
})
REQUIRED_KEYS = ("FYERS_EXPECTED_ACCOUNT_ID", "client_id", "secret_key", "redirect_uri")
TRUE_VALUES = {"1", "true", "yes", "y", "on"}
FALSE_VALUES = {"0", "false", "no", "n", "off"}


class TenantConfigError(RuntimeError):
    """A tenant cannot start safely; the message never contains secret values."""


@dataclass(frozen=True)
class Tenant:
    tenant_id: str
    expected_account_id: str
    config_file: Path
    state_dir: Path
    token_file: Path
    registry_path: Path
    order_tag: str
    enabled: bool
    force_dry_run: bool


def validate_tenant_id(tenant_id: str) -> str:
    normalized = (tenant_id or "").strip().lower()
    if not TENANT_ID_PATTERN.fullmatch(normalized):
        raise TenantConfigError(
            "Tenant ID must be 1-32 characters: lowercase letters, digits, '-' or '_'"
        )
    return normalized


def tenants_dir() -> Path:
    return Path(os.path.expanduser(os.getenv("TENANTS_DIR", str(REPOSITORY / "tenants"))))


def default_env_file() -> Path:
    return Path(os.path.expanduser(os.getenv("DEFAULT_ENV_FILE", str(REPOSITORY / ".env"))))


def _flag(values: Mapping[str, str | None], key: str, default: bool) -> bool:
    raw = values.get(key)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().casefold()
    if value in TRUE_VALUES:
        return True
    if value in FALSE_VALUES:
        return False
    raise TenantConfigError(f"{key} must be true or false")


def _default_order_tag(tenant_id: str) -> str:
    return ("mvp" + re.sub(r"[^a-z0-9]", "", tenant_id))[:20]


def load_tenant_values(tenant_id: str, directory: Path | None = None) -> tuple[Path, dict[str, str]]:
    tenant_id = validate_tenant_id(tenant_id)
    path = (directory or tenants_dir()) / f"{tenant_id}.env"
    if not path.is_file():
        raise TenantConfigError(f"Tenant config file not found: {path}")
    values = {key: value for key, value in dotenv_values(path).items() if value is not None}
    missing = [key for key in REQUIRED_KEYS if not values.get(key, "").strip()]
    if missing:
        raise TenantConfigError(f"Tenant {tenant_id} config is missing: {', '.join(missing)}")
    return path, values


def activate_tenant(
    tenant_id: str,
    *,
    directory: Path | None = None,
    default_env: Path | None = None,
    environ: dict[str, str] | None = None,
) -> Tenant:
    """Replace this process's account configuration with one tenant's config.

    Must run before credentials, journals, or brokers are touched. One process
    serves exactly one tenant; activation is not reversible.
    """
    env = os.environ if environ is None else environ
    tenant_id = validate_tenant_id(tenant_id)
    config_file, values = load_tenant_values(tenant_id, directory)

    expected = values["FYERS_EXPECTED_ACCOUNT_ID"].strip().upper()
    if not re.fullmatch(r"[A-Z0-9]+", expected):
        raise TenantConfigError("FYERS_EXPECTED_ACCOUNT_ID must be alphanumeric")

    state_dir = Path(os.path.expanduser(
        values.get("TENANT_STATE_DIR") or f"~/.fyers/tenants/{tenant_id}"
    ))
    token_file = Path(os.path.expanduser(values.get("token_file") or str(state_dir / "token.json")))
    registry = Path(os.path.expanduser(
        values.get("TRADE_REGISTRY_PATH") or str(state_dir / "trade_lifecycle.sqlite3")
    ))
    mock_registry = Path(os.path.expanduser(
        values.get("MOCK_TRADE_REGISTRY_PATH") or str(state_dir / "mock_trade_lifecycle.sqlite3")
    ))
    shared_defaults = {
        Path(os.path.expanduser("~/.fyers/token.json")).resolve(),
        Path(os.path.expanduser("~/.fyers/trade_lifecycle.sqlite3")).resolve(),
        Path(os.path.expanduser("~/.fyers/mock_trade_lifecycle.sqlite3")).resolve(),
    }
    for label, path in (("token_file", token_file), ("TRADE_REGISTRY_PATH", registry),
                        ("MOCK_TRADE_REGISTRY_PATH", mock_registry)):
        if path.resolve() in shared_defaults:
            raise TenantConfigError(f"Tenant {label} must not use the default account's path")

    order_tag = values.get("FYERS_ORDER_TAG") or _default_order_tag(tenant_id)
    if not ORDER_TAG_PATTERN.fullmatch(order_tag):
        raise TenantConfigError("FYERS_ORDER_TAG must be 1-20 alphanumeric characters")
    enabled = _flag(values, "TENANT_ENABLED", True)
    force_dry_run = _flag(values, "TENANT_FORCE_DRY_RUN", False)

    # Remove anything that could belong to another account before applying.
    leaked = set(ACCOUNT_SCOPED_KEYS)
    default_path = default_env or default_env_file()
    if default_path.is_file():
        leaked.update(dotenv_values(default_path).keys())
    for key in leaked:
        env.pop(key, None)

    env.update(values)
    env.update({
        "TENANT_ID": tenant_id,
        "FYERS_EXPECTED_ACCOUNT_ID": expected,
        "token_file": str(token_file),
        "TRADE_REGISTRY_PATH": str(registry),
        "MOCK_TRADE_REGISTRY_PATH": str(mock_registry),
        "FYERS_ORDER_TAG": order_tag,
        "TENANT_ENABLED": "true" if enabled else "false",
        "TENANT_FORCE_DRY_RUN": "true" if force_dry_run else "false",
        # Later imports (auth.py) must not reload the default account's .env.
        "PYTHON_DOTENV_DISABLED": "1",
    })
    env.setdefault("grant_type", "authorization_code")
    env.setdefault("response_type", "code")
    env.setdefault("state", tenant_id)
    return Tenant(tenant_id, expected, config_file, state_dir, token_file, registry,
                  order_tag, enabled, force_dry_run)


def active_tenant_id() -> str | None:
    return os.getenv("TENANT_ID") or None


def force_dry_run() -> bool:
    return (os.getenv("TENANT_FORCE_DRY_RUN") or "").strip().casefold() in TRUE_VALUES


def extract_tenant_arg(argv: list[str]) -> str | None:
    """Read ``--tenant`` before full argument parsing reads env-based defaults."""
    for index, value in enumerate(argv):
        if value == "--tenant" and index + 1 < len(argv):
            return argv[index + 1]
        if value.startswith("--tenant="):
            return value.split("=", 1)[1]
    return None
