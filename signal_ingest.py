"""Single Telegram reader that publishes assembled calls/commands to the signal bus.

Run exactly one ingest per Telegram session. Tenant executors read the bus with
``live_trader.py --tenant <id> --signal-source bus``. This process holds no
FYERS credentials and places no orders.
"""
from __future__ import annotations

import argparse
import asyncio
import os
from threading import Event, Thread
from typing import Callable

from signal_bus import SignalBus, bus_path
from telegram_trade_listener import TradeCallMessage, listen_for_trade_calls
from trade_lifecycle import TradeCommand


HEARTBEAT_SECONDS = 10.0


def publisher(bus: SignalBus) -> Callable[[TradeCallMessage | TradeCommand], None]:
    def publish(event: TradeCallMessage | TradeCommand) -> None:
        seq = bus.publish(event)
        label = event.instrument_name if isinstance(event, TradeCallMessage) else event.action
        if seq is None:
            print(f"SIGNAL BUS: duplicate message {event.message_id} ignored ({label})", flush=True)
        else:
            print(f"SIGNAL BUS: published seq={seq} {label} message={event.message_id}", flush=True)
    return publish


def heartbeat_loop(bus: SignalBus, stop: Event, interval: float = HEARTBEAT_SECONDS) -> None:
    while not stop.is_set():
        try:
            bus.heartbeat()
        except Exception as exc:  # A heartbeat failure must not stop ingestion.
            print(f"SIGNAL BUS heartbeat failed: {exc}", flush=True)
        stop.wait(interval)


def main(argv: list[str] | None = None) -> None:
    # Telegram settings come from the default .env; this process never trades.
    from dotenv import load_dotenv

    load_dotenv()
    parser = argparse.ArgumentParser(description="Publish Telegram trade calls to the shared signal bus")
    parser.add_argument("--telegram-chat", default=os.getenv("TELEGRAM_CHAT"),
                        help="Telegram username, ID, or 'me'")
    parser.add_argument("--telegram-session",
                        default=os.getenv("TELEGRAM_SESSION", "~/.telegram/trade_listener"),
                        help="Telethon session path")
    parser.add_argument("--signal-bus", default=bus_path(), help="Shared signal bus SQLite path")
    args = parser.parse_args(argv)
    if not args.telegram_chat:
        parser.error("--telegram-chat or TELEGRAM_CHAT is required")

    bus = SignalBus(args.signal_bus)
    stop = Event()
    beat = Thread(target=heartbeat_loop, args=(bus, stop), name="signal-bus-heartbeat", daemon=True)
    beat.start()
    print(f"Signal ingest publishing chat {args.telegram_chat} to {bus.path}", flush=True)
    try:
        asyncio.run(listen_for_trade_calls(args.telegram_chat, args.telegram_session, publisher(bus), stop))
    except KeyboardInterrupt:
        print("\nSignal ingest stopped.")
    finally:
        stop.set()
        beat.join(timeout=3)


if __name__ == "__main__":
    main()
