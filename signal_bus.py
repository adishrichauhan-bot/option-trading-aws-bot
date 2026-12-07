"""Durable fan-out of assembled Telegram events from one ingest to many tenants.

One ``signal_ingest.py`` process publishes; every tenant executor reads the same
ordered log, so all accounts act on identical, already-assembled calls and
commands. SQLite in WAL mode keeps this on the existing single-host stack.

The bus only distributes source events. It never holds account state, orders,
or credentials, and a consumer never writes events.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from typing import Any, Iterator

from telegram_trade_listener import TradeCallMessage
from trade_lifecycle import TradeCommand


DEFAULT_BUS_PATH = "~/.fyers/signal_bus.sqlite3"
CALL, COMMAND = "CALL", "COMMAND"


class SignalBusError(RuntimeError):
    """The shared event log cannot be read or written reliably."""


@dataclass(frozen=True)
class BusEvent:
    seq: int
    kind: str
    received_at: datetime
    event: TradeCallMessage | TradeCommand


def bus_path() -> str:
    return os.getenv("SIGNAL_BUS_PATH", DEFAULT_BUS_PATH)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def encode(event: TradeCallMessage | TradeCommand) -> tuple[str, dict[str, Any]]:
    if isinstance(event, TradeCallMessage):
        value = event.to_dict()
        value["source_message_ids"] = list(event.source_message_ids)
        return CALL, value
    if isinstance(event, TradeCommand):
        return COMMAND, event.to_dict()
    raise TypeError(f"Unsupported signal event: {type(event).__name__}")


def decode(kind: str, value: dict[str, Any]) -> TradeCallMessage | TradeCommand:
    if kind == COMMAND:
        return TradeCommand.from_dict(value)
    if kind != CALL:
        raise SignalBusError(f"Unknown signal event kind: {kind}")
    trigger_range = value.get("trigger_range")
    return TradeCallMessage(
        instrument_name=str(value["instrument_name"]),
        trigger_range=(float(trigger_range[0]), float(trigger_range[1])) if trigger_range else None,
        targets=tuple(float(item) for item in value["targets"]),  # type: ignore[arg-type]
        stoploss=float(value["stoploss"]),
        raw_text=value.get("raw_text") or "",
        buy_above=float(value["buy_above"]) if value.get("buy_above") is not None else None,
        message_id=value.get("message_id"),
        chat_id=value.get("chat_id"),
        message_date=value.get("message_date"),
        source_message_ids=tuple(int(item) for item in value.get("source_message_ids") or ()),
    )


class SignalBus:
    def __init__(self, path: str | Path | None = None) -> None:
        resolved = Path(path if path is not None else bus_path()).expanduser()
        if resolved.parent != Path("."):
            resolved.parent.mkdir(parents=True, exist_ok=True)
        self.path = str(resolved)
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute(
                "CREATE TABLE IF NOT EXISTS signal_events ("
                "seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, "
                "chat_id INTEGER, message_id INTEGER, payload TEXT NOT NULL, "
                "received_at TEXT NOT NULL, UNIQUE(kind, chat_id, message_id))"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS consumer_cursors ("
                "tenant_id TEXT PRIMARY KEY, last_seq INTEGER NOT NULL, updated_at TEXT NOT NULL)"
            )
            connection.execute(
                "CREATE TABLE IF NOT EXISTS ingest_heartbeat ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), at TEXT NOT NULL)"
            )

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        try:
            connection = sqlite3.connect(self.path, timeout=5)
        except sqlite3.Error as exc:
            raise SignalBusError(f"Cannot open signal bus: {exc}") from exc
        try:
            connection.execute("PRAGMA busy_timeout=5000")
            yield connection
            connection.commit()
        except sqlite3.Error as exc:
            raise SignalBusError(f"Signal bus operation failed: {exc}") from exc
        finally:
            connection.close()

    def publish(self, event: TradeCallMessage | TradeCommand, *, now: datetime | None = None) -> int | None:
        """Append one event; return its sequence, or None for a duplicate delivery.

        Duplicates are keyed by (kind, chat, message); events without a message
        ID are never treated as duplicates.
        """
        kind, value = encode(event)
        received = (now or utc_now()).astimezone(timezone.utc).isoformat()
        message_id = value.get("message_id")
        # SQLite treats NULLs as distinct in UNIQUE. Commands carry no chat ID;
        # ingest serves exactly one chat, so 0 is an unambiguous chat key.
        chat_id = (value.get("chat_id") or 0) if message_id is not None else None
        with self._connection() as connection:
            cursor = connection.execute(
                "INSERT OR IGNORE INTO signal_events (kind, chat_id, message_id, payload, received_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (kind, chat_id, message_id, json.dumps(value), received),
            )
            return cursor.lastrowid if cursor.rowcount else None

    def latest_seq(self) -> int:
        with self._connection() as connection:
            row = connection.execute("SELECT COALESCE(MAX(seq), 0) FROM signal_events").fetchone()
        return int(row[0])

    def read_after(self, seq: int, limit: int = 100) -> list[BusEvent]:
        with self._connection() as connection:
            rows = connection.execute(
                "SELECT seq, kind, payload, received_at FROM signal_events "
                "WHERE seq > ? ORDER BY seq LIMIT ?",
                (seq, limit),
            ).fetchall()
        events = []
        for row_seq, kind, payload, received_at in rows:
            try:
                event = decode(kind, json.loads(payload))
            except (KeyError, TypeError, ValueError) as exc:
                raise SignalBusError(f"Invalid signal event {row_seq}: {exc}") from exc
            events.append(BusEvent(row_seq, kind, datetime.fromisoformat(received_at), event))
        return events

    def get_cursor(self, tenant_id: str) -> int | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT last_seq FROM consumer_cursors WHERE tenant_id = ?", (tenant_id,)
            ).fetchone()
        return None if row is None else int(row[0])

    def set_cursor(self, tenant_id: str, seq: int) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO consumer_cursors (tenant_id, last_seq, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(tenant_id) DO UPDATE SET last_seq = excluded.last_seq, "
                "updated_at = excluded.updated_at",
                (tenant_id, seq, utc_now().isoformat()),
            )

    def heartbeat(self, now: datetime | None = None) -> None:
        with self._connection() as connection:
            connection.execute(
                "INSERT INTO ingest_heartbeat (id, at) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET at = excluded.at",
                ((now or utc_now()).astimezone(timezone.utc).isoformat(),),
            )

    def last_heartbeat(self) -> datetime | None:
        with self._connection() as connection:
            row = connection.execute("SELECT at FROM ingest_heartbeat WHERE id = 1").fetchone()
        return None if row is None else datetime.fromisoformat(row[0])
