"""Entry point for the Fyers breakout strategy.

Quantity is sized from funds and the lot size from contract metadata. Live mode is enabled
automatically only during the India-market weekday window.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from queue import Queue
from pathlib import Path
from threading import Event, Thread

from market_data_ws import FyersMarketDataSocket, MockMarketDataSocket
from position_sizing import FundsSizer, SizingError, contract_spec
from trading import (
    BreakoutTrader,
    BrokerStateError,
    CommandRejected,
    TradingAuthenticationError,
    FyersOrderExecutor,
    authenticated_client,
    authenticated_credentials,
    is_live_trading_window,
    parse_trade_call,
    resolve_option_symbol,
)
from telegram_trade_listener import TradeCallMessage, listen_for_trade_calls
from trade_lifecycle import TradeCommand, TradeRegistry
from startup_recovery import RecoveryRequired, startup_session
from trading_policy import TradingDayOff, ensure_trading_day
from tenant_config import (
    TenantConfigError,
    activate_tenant,
    active_tenant_id,
    extract_tenant_arg,
    force_dry_run,
)


DEFAULT_SIGNAL_MAX_AGE_SECONDS = 60.0
INGEST_STALE_SECONDS = 60.0


class QueuedSignal(str):
    """Signal text queued behind an active trade, keeping its source time.

    A plain ``str`` everywhere else; the timestamp lets a tenant that was busy
    refuse a call that has gone stale while it waited.
    """

    message_date: str | None

    def __new__(cls, text: str, message_date: str | None = None) -> "QueuedSignal":
        value = super().__new__(cls, text)
        value.message_date = message_date
        return value


def signal_age_seconds(message_date: str | None, now: datetime | None = None) -> float | None:
    if not message_date:
        return None
    try:
        sent = datetime.fromisoformat(message_date)
    except ValueError:
        return None
    if sent.tzinfo is None:
        sent = sent.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - sent).total_seconds()


def is_stale(message_date: str | None, max_age: float | None, now: datetime | None = None) -> bool:
    """Only an explicit positive max age enables the guard (bus mode)."""
    if not max_age or max_age <= 0:
        return False
    age = signal_age_seconds(message_date, now)
    # Bus events always carry a time; unknown age is refused rather than traded.
    return age is None or age > max_age


def _positive_int(value: str, label: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise ValueError(f"{label} must be a whole number") from exc
    if number <= 0:
        raise ValueError(f"{label} must be greater than zero")
    return number


def read_signal(signal_file: Path | None) -> str:
    if signal_file:
        return signal_file.read_text(encoding="utf-8")

    print("Enter the trade call. Press Enter after each line.")
    instrument = input("Instrument (example: NIFTY 23450 CE): ")
    buy_line = input("Buy line (BUY ABOVE or TRIGGER RANGE): ").strip()
    target_line = input("Targets (example: TARGET - 150, 163, 180): ").strip()
    stoploss_line = input("Stop-loss (example: SL - 127): ").strip()

    return normalize_interactive_signal([instrument, buy_line, target_line, stoploss_line])


def normalize_interactive_signal(lines: list[str]) -> str:
    """Convert shorthand prompt values into the parser's explicit format."""
    instrument, buy_line, target_line, stoploss_line = lines
    # Accept the short values users naturally type at the interactive prompts.
    # File-based signals remain explicit and are parsed unchanged.
    if re.fullmatch(r"\s*\d+(?:\.\d+)?\s*[,/]\s*\d+(?:\.\d+)?\s*", buy_line):
        low, high = re.split(r"\s*[,/]\s*", buy_line)
        buy_line = f"TRIGGER RANGE - {low} - {high}"
    if re.fullmatch(
        r"\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?\s*,\s*\d+(?:\.\d+)?\s*",
        target_line,
    ):
        target_line = f"TARGET - {target_line}"
    if re.fullmatch(r"\s*\d+(?:\.\d+)?\s*", stoploss_line):
        stoploss_line = f"SL - {stoploss_line}"

    return "\n".join([instrument, buy_line, target_line, stoploss_line])


def telegram_call_to_signal(call: TradeCallMessage) -> str:
    """Convert a validated Telegram call to the trading parser's format."""

    targets = ", ".join(f"{target:g}" for target in call.targets)
    if call.trigger_range is not None:
        low, high = call.trigger_range
        entry_line = f"TRIGGER RANGE - {low:g} - {high:g}"
    else:
        if call.buy_above is None:
            raise ValueError("Telegram trade call has no entry condition")
        entry_line = f"BUY ABOVE - {call.buy_above:g}"
    return "\n".join(
        [
            call.instrument_name,
            entry_line,
            f"TARGET - {targets}",
            f"SL - {call.stoploss:g}",
        ]
    )


def _telegram_worker(
    chat: str,
    session: str,
    calls: Queue[TradeCallMessage | TradeCommand | BaseException],
    stop_event: Event,
    mock_market: bool = False,
) -> None:
    def on_trade_call(call: TradeCallMessage | TradeCommand) -> None:
        calls.put(call)

    try:
        if not mock_market:
            authenticated_credentials()
            print("Fyers authentication verified. Starting Telegram listener for NEW calls.", flush=True)
            print("Authentication is valid NOW, not indefinitely. Run auth.py each trading morning unless unattended refresh is configured with pin.", flush=True)
        asyncio.run(listen_for_trade_calls(chat, session, on_trade_call, stop_event))
    except BaseException as exc:  # Forward listener failures to the main thread.
        calls.put(exc)


def _bus_worker(
    bus_file: str,
    tenant_id: str,
    calls: Queue[TradeCallMessage | TradeCommand | BaseException],
    stop_event: Event,
    poll_seconds: float = 0.2,
) -> None:
    """Deliver NEW bus events into the same queue the Telegram worker used."""
    from dataclasses import replace

    from signal_bus import SignalBus

    try:
        bus = SignalBus(bus_file)
        cursor = bus.latest_seq()  # New calls only, as with a fresh Telegram listener.
        bus.set_cursor(tenant_id, cursor)
        print(f"[{tenant_id}] Reading signal bus {bus.path} after seq={cursor}.", flush=True)
        ingest_warned = False
        next_health_check = 0.0
        while not stop_event.is_set():
            events = bus.read_after(cursor)
            for record in events:
                event = record.event
                if isinstance(event, TradeCallMessage) and not event.message_date:
                    event = replace(event, message_date=record.received_at.isoformat())
                calls.put(event)
                cursor = record.seq
            if events:
                bus.set_cursor(tenant_id, cursor)
            if time.monotonic() >= next_health_check:
                next_health_check = time.monotonic() + 30
                beat = bus.last_heartbeat()
                stale = beat is None or (datetime.now(timezone.utc) - beat).total_seconds() > INGEST_STALE_SECONDS
                if stale and not ingest_warned:
                    print(f"[{tenant_id}] WARNING: signal ingest heartbeat is missing or stale; "
                          "no new calls will arrive. Open trades are still managed.", flush=True)
                elif not stale and ingest_warned:
                    print(f"[{tenant_id}] Signal ingest heartbeat restored.", flush=True)
                ingest_warned = stale
            stop_event.wait(poll_seconds)
    except BaseException as exc:  # Forward bus failures to the main thread.
        calls.put(exc)


def _mock_price_sequence(signal: object, raw_prices: str | None) -> list[float]:
    if raw_prices:
        try:
            prices = [float(value.strip()) for value in raw_prices.split(",") if value.strip()]
        except ValueError as exc:
            raise ValueError("--mock-prices must be comma-separated positive numbers") from exc
        if not prices or any(price <= 0 for price in prices):
            raise ValueError("--mock-prices must contain positive numbers")
        return prices

    trigger_range = getattr(signal, "trigger_range", None)
    entry = getattr(signal, "buy_above")
    targets = getattr(signal, "targets")
    start = trigger_range[0] if trigger_range else max(0.01, entry - 1)
    crossing_price = trigger_range[1] + 1 if trigger_range else entry + 1
    # Demonstrate the runner: T3, another high, then a trailing-stop retracement.
    high = targets[2] * 1.10 + 1
    return [start, crossing_price, targets[0] + 1, targets[1] + 1, targets[2] + 1, high, targets[2] - 0.1]


def _command_applies(command: TradeCommand, trade_id: str, source_message_ids: tuple[int, ...]) -> bool:
    if command.trade_id is not None:
        return command.trade_id == trade_id
    if command.reply_to_message_id is not None and source_message_ids:
        # Telegram often replies to the immediately preceding MODIFY ENTRY
        # message rather than to the original multi-message call. There is
        # only one active trade in this engine, so keep the command attached
        # to that active trade when the reply is outside its original chunks.
        return True
    return True


def _signal_with_command(signal: object, command: TradeCommand) -> str:
    if command.trigger_range is not None:
        entry = f"TRIGGER RANGE - {command.trigger_range[0]:g} - {command.trigger_range[1]:g}"
    elif command.buy_above is not None:
        entry = f"BUY ABOVE - {command.buy_above:g}"
    else:
        entry = f"BUY ABOVE - {getattr(signal, 'buy_above'):g}"
    targets = command.targets or getattr(signal, "targets")
    stoploss = command.stoploss if command.stoploss is not None else getattr(signal, "stoploss")
    return "\n".join([
        command.instrument_name or getattr(signal, "instrument_name"),
        entry,
        "TARGET - " + ", ".join(f"{value:g}" for value in targets),
        f"SL - {stoploss:g}",
    ])


def run_trade(
    args: argparse.Namespace,
    signal_text: str,
    *,
    event_queue: Queue[TradeCallMessage | TradeCommand | BaseException] | None = None,
    pending_signals: list[str] | None = None,
    trade_id: str = "manual",
    source_message_ids: tuple[int, ...] = (),
    registry: TradeRegistry | None = None,
) -> bool:
    """Return whether the trade is closed; an exhausted mock feed may leave a runner."""
    if not args.mock_market:
        ensure_trading_day()
    signal = parse_trade_call(signal_text)
    sizer = None
    if args.mock_market:
        quantity = _positive_int(str(args.quantity if args.quantity is not None else 100), "Mock quantity")
        lot_size = _positive_int(str(args.lot_size if args.lot_size is not None else 10), "Mock lot size")
    else:
        if args.quantity is not None or args.lot_size is not None:
            raise SizingError("--quantity and --lot-size are mock-only; real contracts use automatic sizing")
        quantity, lot_size = None, None

    if args.mock_market:
        live = False
        print("Mock market mode enabled; live orders are disabled.")
    else:
        live = is_live_trading_window()
        if live and force_dry_run():
            live = False
            print(f"Tenant {active_tenant_id()} has TENANT_FORCE_DRY_RUN=true; live orders are disabled.")
        print(
            "Automatic session mode: "
            f"{'LIVE' if live else 'DRY RUN'} (Monday-Thursday, 09:00-15:40 IST; Friday off)."
        )
    mode = "MOCK DRY RUN" if args.mock_market else ("LIVE" if live else "DRY RUN")
    print("\nTrade preflight")
    print(json.dumps({
        "trade_id": trade_id,
        "instrument": signal.instrument_name,
        "trigger_range": signal.trigger_range,
        "buy_above": signal.buy_above,
        "targets": signal.targets,
        "stoploss": signal.stoploss,
        "quantity": quantity if args.mock_market else "calculated from fresh funds at entry",
        "lot_size": lot_size,
        "mode": mode,
    }, indent=2, default=str))

    client = None
    if args.mock_market:
        symbol = f"MOCK:{signal.instrument_name}"
        prices = _mock_price_sequence(signal, args.mock_prices)
        stream = MockMarketDataSocket(prices, interval=args.interval)
        print(f"Mock prices: {prices}")
    else:
        client_id, access_token = authenticated_credentials()
        client = authenticated_client((client_id, access_token))
        symbol = resolve_option_symbol(client, signal)
        print(f"Resolved Fyers symbol: {symbol}")
        spec = contract_spec(symbol)
        lot_size = spec.lot_size
        quantity = lot_size  # Placeholder only; entry_sizer replaces it before any BUY.
        sizer = FundsSizer(client, spec, rounding=getattr(args, "sizing_rounding", "floor"))
        print(f"Contract lot size: {lot_size}; automatic {sizer.rounding} sizing at entry.")
        stream = FyersMarketDataSocket(client_id, access_token)
    stream.subscribe([symbol])
    trader = BreakoutTrader(
        signal,
        symbol,
        quantity,
        lot_size,
        FyersOrderExecutor(client, live=live),
        entry_sizer=sizer,
    )
    journal_snapshot = None

    def journal() -> None:
        nonlocal journal_snapshot
        snapshot = {
            "symbol": symbol,
            "remaining_quantity": trader.remaining_quantity,
            "confirmed_entry_quantity": trader.confirmed_entry_quantity,
            "entry_cap": trader.entry_cap,
            "entry_min_rr": trader.entry_min_rr,
            "entry_stop_reason": trader.entry_stop_reason,
            "active_stoploss": trader.active_stoploss,
            "trailing": trader.trailing,
            "lot_size": lot_size,
            "entry_sizing": sizer.last_result if sizer is not None else None,
            "closed": trader.closed,
            "orders": [
                {"id": order.response.get("id"), "side": order.side, "quantity": order.quantity,
                 "filled_quantity": order.applied_fill, "reason": order.reason,
                 "cancel_requested": order.cancel_requested, "status": order.status,
                 "limit_price": order.limit_price}
                for order in trader.order_history
            ],
        }
        if registry is not None and snapshot != journal_snapshot:
            try:
                registry.update(trade_id, "CLOSED" if trader.closed else "ACTIVE", **snapshot)
            except Exception as exc:
                raise BrokerStateError(f"Cannot persist broker lifecycle state: {exc}") from exc
            journal_snapshot = snapshot
    print("Waiting for an eligible buying-range ask; the first tick may enter."
          if signal.trigger_range else
          "Waiting for a breakout tick. Press Ctrl+C to stop monitoring.")

    try:
        while not trader.closed:
            trader.poll_orders()
            journal()
            if trader.closed:
                break
            if event_queue is not None:
                while True:
                    try:
                        event = event_queue.get_nowait()
                    except Exception:
                        break
                    if isinstance(event, BaseException):
                        raise event
                    if isinstance(event, TradeCallMessage):
                        if pending_signals is not None:
                            if is_stale(event.message_date, getattr(args, "signal_max_age_seconds", None)):
                                print(f"Skipping stale queued call {event.instrument_name} "
                                      f"(message {event.message_id}).", flush=True)
                            else:
                                pending_signals.append(QueuedSignal(
                                    telegram_call_to_signal(event), event.message_date))
                        continue
                    if not _command_applies(event, trade_id, source_message_ids):
                        print(f"Ignoring control command for another trade: {event.raw_text}")
                        continue
                    if event.action in {"MODIFY_ENTRY", "MODIFY_SL", "MODIFY_TARGETS"}:
                        try:
                            if event.action == "MODIFY_ENTRY":
                                trader.modify_entry(trigger_range=event.trigger_range, buy_above=event.buy_above)
                            elif event.action == "MODIFY_SL" and event.stoploss is not None:
                                trader.modify_stoploss(event.stoploss)
                            elif event.action == "MODIFY_TARGETS" and event.targets is not None:
                                trader.modify_targets(event.targets)
                        except CommandRejected as exc:
                            print(f"COMMAND REJECTED: {trade_id}: {exc}", flush=True)
                            continue
                        print(f"{trade_id}: {event.action} applied")
                    elif event.action == "CANCEL":
                        trader.cancel("Telegram cancellation")
                    elif event.action == "EXIT":
                        trader.manual_exit("Telegram manual exit")
                    elif event.action == "REENTRY" and pending_signals is not None:
                        trader.manual_exit("Telegram re-entry requested")
                        if not event.awaiting_levels:
                            pending_signals.append(_signal_with_command(signal, event))
                    if trader.closed:
                        break
                journal()
                if trader.closed:
                    break
            try:
                message = stream.wait_for_update(
                    symbol, timeout=min(1.0, max(0.05, args.interval or 1.0))
                )
            except TimeoutError:
                continue
            price = float(message["ltp"])
            timestamp = message.get("timestamp")
            actions = trader.on_price(price, timestamp=timestamp)
            journal()
            print(
                f"{symbol} | LTP={price} | active SL={trader.active_stoploss:g} "
                f"| remaining={trader.remaining_quantity}"
            )
            for action in actions:
                print(f"ACTION: {action.reason} quantity={action.quantity} price={action.price}")
            if args.interval > 0:
                time.sleep(args.interval)
    except StopIteration as exc:
        print(f"Mock market test finished: {exc}")
    except KeyboardInterrupt:
        print("\nMonitoring stopped. Any broker position remains open; verify it in Fyers.")
        raise
    except Exception as exc:
        if live and (trader.entered or trader.entry_order is not None or trader.exit_order is not None):
            raise BrokerStateError(f"Monitoring failed with possible broker exposure: {exc}") from exc
        raise
    finally:
        try:
            journal()
        finally:
            close_stream = getattr(stream, "close", None)
            if close_stream is not None:
                try:
                    close_stream()
                except Exception as exc:
                    print(f"Market-data stream cleanup failed: {exc}")
    return trader.closed


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    tenant_arg = extract_tenant_arg(argv)
    if tenant_arg:
        # Activate before any env-based default below is read.
        try:
            tenant = activate_tenant(tenant_arg)
        except TenantConfigError as exc:
            print(f"Trading NOT READY: {exc}", flush=True)
            raise SystemExit(2) from None
        if not tenant.enabled:
            print(f"Tenant {tenant.tenant_id} is disabled (TENANT_ENABLED=false); not starting.", flush=True)
            raise SystemExit(2)
        print(f"Tenant {tenant.tenant_id}: journal {tenant.registry_path}; order tag {tenant.order_tag}"
              f"{'; FORCED DRY RUN' if tenant.force_dry_run else ''}.", flush=True)

    parser = argparse.ArgumentParser(description="Run the simple Fyers trade assistant")
    parser.add_argument("--tenant", help="Trade a tenant account from tenants/<tenant>.env")
    parser.add_argument(
        "--signal-source",
        choices=("telegram", "bus"),
        default=os.getenv("SIGNAL_SOURCE", "telegram"),
        help="Read calls directly from Telegram, or from the shared signal bus fed by signal_ingest.py",
    )
    parser.add_argument("--signal-bus", default=os.getenv("SIGNAL_BUS_PATH", "~/.fyers/signal_bus.sqlite3"),
                        help="Shared signal bus SQLite path (bus source)")
    parser.add_argument(
        "--signal-max-age-seconds",
        type=float,
        default=float(os.getenv("SIGNAL_MAX_AGE_SECONDS", str(DEFAULT_SIGNAL_MAX_AGE_SECONDS))),
        help="Bus source: skip calls older than this when they reach this account (0 disables)",
    )
    parser.add_argument("--signal-file", type=Path, help="Optional file containing a trade call")
    parser.add_argument(
        "--telegram-chat",
        default=os.getenv("TELEGRAM_CHAT"),
        help="Continuously read completed trade calls from this Telegram chat",
    )
    parser.add_argument(
        "--telegram-session",
        default=os.getenv("TELEGRAM_SESSION", "~/.telegram/trade_listener"),
        help="Telethon session path for --telegram-chat",
    )
    parser.add_argument(
        "--mock-market",
        action="store_true",
        help="Use deterministic dry-run prices instead of Fyers market data",
    )
    parser.add_argument(
        "--mock-prices",
        help="Optional comma-separated mock prices, for example 160,168,150",
    )
    parser.add_argument(
        "--quantity",
        type=int,
        help="Mock-market quantity only (default: 100); real trades use fresh funds",
    )
    parser.add_argument(
        "--lot-size",
        type=int,
        help="Mock-market lot size only (default: 10); real contracts use symbol metadata",
    )
    parser.add_argument("--sizing-rounding", choices=("floor", "ceil"),
                        default=os.getenv("FYERS_SIZING_ROUNDING", "floor"),
                        help="Whole-lot sizing rule; ceil skips orders exceeding funds")
    parser.add_argument("--interval", type=float, default=0.05, help="Minimum delay between processed ticks")
    args = parser.parse_args(argv)
    if args.signal_source == "bus" and args.signal_file:
        parser.error("--signal-file cannot be combined with --signal-source bus")
    if args.signal_source != "bus":
        # The staleness guard is part of bus fan-out; the direct flow is unchanged.
        args.signal_max_age_seconds = None

    if not args.mock_market:
        try:
            ensure_trading_day()
        except TradingDayOff as exc:
            print(str(exc), flush=True)
            raise SystemExit(2) from None

    registry = TradeRegistry(
        os.getenv("MOCK_TRADE_REGISTRY_PATH", "~/.fyers/mock_trade_lifecycle.sqlite3")
        if args.mock_market else
        os.getenv("TRADE_REGISTRY_PATH", "~/.fyers/trade_lifecycle.sqlite3")
    )
    if args.mock_market:
        _run_engine(args, registry)
        return
    try:
        client = authenticated_client()
        with startup_session(client, registry):
            print("Startup reconciliation passed; local account ownership acquired.", flush=True)
            _run_engine(args, registry)
    except (RecoveryRequired, TradingAuthenticationError) as exc:
        print(f"Trading NOT READY: {exc}", flush=True)
        raise SystemExit(2) from None


def _run_engine(args: argparse.Namespace, registry: TradeRegistry) -> None:
    """Run only within startup ownership, or with an explicit mock market."""

    telegram_thread: Thread | None = None
    telegram_stop = Event()
    calls: Queue[TradeCallMessage | TradeCommand | BaseException] | None = None
    pending_signals: list[str] = []
    if getattr(args, "signal_source", "telegram") == "bus":
        calls = Queue()
        telegram_thread = Thread(
            target=_bus_worker,
            args=(args.signal_bus, active_tenant_id() or "default", calls, telegram_stop),
            name="signal-bus-reader",
            daemon=True,
        )
        telegram_thread.start()
    elif args.telegram_chat:
        calls = Queue()
        telegram_thread = Thread(
            target=_telegram_worker,
            args=(args.telegram_chat, args.telegram_session, calls, telegram_stop, args.mock_market),
            name="telegram-trade-listener",
            daemon=True,
        )
        print(f"Preparing Telegram listener for chat {args.telegram_chat}; checking Fyers readiness first...")
        telegram_thread.start()

    try:
        while True:
            if calls is not None:
                max_age = getattr(args, "signal_max_age_seconds", None)
                if pending_signals:
                    item = None
                    signal_text = pending_signals.pop(0)
                    # Reentries built from a live command are current by construction.
                    if isinstance(signal_text, QueuedSignal) and is_stale(signal_text.message_date, max_age):
                        print("Skipping a queued call that went stale while a trade was active.", flush=True)
                        continue
                    trade_id = "reentry"
                    source_message_ids = ()
                else:
                    item = calls.get()
                    if isinstance(item, BaseException):
                        raise item
                    if isinstance(item, TradeCommand):
                        print(f"Ignoring control command without an active trade: {item.raw_text}")
                        continue
                    if is_stale(item.message_date, max_age):
                        stale_id = registry.create({"instrument": item.instrument_name,
                                                    "message_id": item.message_id})
                        registry.update(stale_id, "SKIPPED_STALE", remaining_quantity=0, orders=[],
                                        message_date=item.message_date)
                        print(f"Skipping stale call {item.instrument_name} as {stale_id}: older than "
                              f"{max_age:g}s when this account received it.", flush=True)
                        continue
                    signal_text = telegram_call_to_signal(item)
                    trade_id = registry.create(
                        {"instrument": item.instrument_name, "message_id": item.message_id}
                    )
                    source_message_ids = item.source_message_ids
                    print(f"Telegram trade call accepted as {trade_id}.")
            else:
                signal_text = read_signal(args.signal_file)
                trade_id = "manual"
                source_message_ids = ()

            try:
                if trade_id not in {"manual", "reentry"}:
                    registry.update(trade_id, "ACTIVE")
                completed = run_trade(
                    args,
                    signal_text,
                    event_queue=calls,
                    pending_signals=pending_signals,
                    trade_id=trade_id,
                    source_message_ids=source_message_ids,
                    registry=registry if trade_id not in {"manual", "reentry"} else None,
                )
                if trade_id not in {"manual", "reentry"}:
                    registry.update(trade_id, "MOCK_INCOMPLETE" if completed is False else "CLOSED")
                if completed is False:
                    print("Mock feed exhausted with an open simulated position; not a completed trade.")
                else:
                    print("Trade completed. Returning to Telegram listener for the next trade call.")
                if calls is None:
                    return
            except KeyboardInterrupt:
                raise
            except TradingAuthenticationError as exc:
                if trade_id not in {"manual", "reentry"}:
                    registry.update(trade_id, "AUTH_REQUIRED", error=str(exc))
                print(f"Trading stopped: authentication required. {exc}", flush=True)
                return
            except TradingDayOff as exc:
                if trade_id not in {"manual", "reentry"}:
                    registry.update(trade_id, "SKIPPED_DAY_OFF", remaining_quantity=0, orders=[])
                print(str(exc), flush=True)
                raise SystemExit(2) from None
            except SizingError as exc:
                if trade_id not in {"manual", "reentry"}:
                    registry.update(trade_id, "SKIPPED_SIZING", error=str(exc))
                print(f"Trade skipped before entry: {exc}", flush=True)
                if calls is None:
                    return
            except BrokerStateError as exc:
                if trade_id not in {"manual", "reentry"}:
                    registry.update(trade_id, "RECONCILIATION_REQUIRED", error=str(exc))
                print(f"Broker state requires reconciliation; no next trade will start: {exc}")
                return
            except Exception as exc:
                if trade_id not in {"manual", "reentry"}:
                    registry.update(trade_id, "ERROR", error=str(exc))
                print(f"Trade stopped before completion: {exc}")
                if calls is None:
                    raise
                print("Returning to Telegram listener for the next trade call.")
    except TradingAuthenticationError as exc:
        print(f"Trading NOT READY: {exc}", flush=True)
    except KeyboardInterrupt:
        print("\nTrading engine stopped.")
    finally:
        telegram_stop.set()
        if telegram_thread is not None:
            telegram_thread.join(timeout=3)


if __name__ == "__main__":
    main()
