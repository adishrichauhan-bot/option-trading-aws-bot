"""Parse trade calls and execute a cross/target/stop-loss strategy.

This module is dry-run outside the automatic IST weekday market window.
Live mode is selected automatically Monday-Thursday, 09:00-15:40 IST.
Friday is a trade off day: startup and new live entries are refused.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import re
import time
from collections import deque
from dataclasses import asdict, dataclass, replace
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path
from typing import Any, Callable, Protocol

from dotenv import load_dotenv

from market_data_ws import FyersMarketDataSocket
from position_sizing import FundsSizer, SizingError, contract_spec
from startup_recovery import RecoveryRequired, startup_session
from trade_lifecycle import TradeRegistry
from trading_policy import TradingDayOff, ensure_trading_day

load_dotenv()

UNDERLYING_SYMBOLS = {
    "NIFTY": "NSE:NIFTY50-INDEX",
    "NIFTY50": "NSE:NIFTY50-INDEX",
    "BANKNIFTY": "NSE:NIFTYBANK-INDEX",
    "FINNIFTY": "NSE:FINNIFTY-INDEX",
    "MIDCPNIFTY": "NSE:MIDCPNIFTY-INDEX",
    "SENSEX": "BSE:SENSEX-INDEX",
    "BANKEX": "BSE:BANKEX-INDEX",
}
NUMBER = r"\d+(?:\.\d+)?"
DASH = r"[-–—]"


@dataclass(frozen=True)
class TradeCall:
    instrument_name: str
    underlying: str
    strike: float | None
    option_type: str
    buy_above: float
    targets: tuple[float, float, float]
    stoploss: float
    trigger_range: tuple[float, float] | None = None
    fyers_symbol: str | None = None

    @property
    def underlying_symbol(self) -> str:
        if ":" in self.underlying:
            return self.underlying
        return UNDERLYING_SYMBOLS.get(
            self.underlying,
            f"{os.getenv('FYERS_DEFAULT_EXCHANGE', 'NSE')}:{self.underlying}-INDEX",
        )


def _match(text: str, pattern: str, label: str) -> re.Match[str]:
    match = re.search(pattern, text, flags=re.IGNORECASE | re.MULTILINE)
    if not match:
        raise ValueError(f"Could not parse {label} from trade call")
    return match


def parse_trade_call(text: str) -> TradeCall:
    """Parse BUY ABOVE or TRIGGER RANGE trade-call formats."""
    full_symbol_match = re.search(
        r"^\s*(?P<symbol>(?P<exchange>NSE|BSE|MCX):(?P<body>[A-Z0-9&._-]+(?:CE|PE)))\s*$",
        text,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    shorthand_match = re.search(
        rf"^\s*(?P<underlying>(?:(?:NSE|BSE|MCX):)?[A-Z0-9][A-Z0-9&._-]*)\s+"
        rf"(?P<strike>{NUMBER})\s+(?P<option_type>CE|PE)\s*$",
        text,
        flags=re.IGNORECASE | re.MULTILINE,
    )
    fyers_symbol: str | None = None
    if full_symbol_match:
        fyers_symbol = full_symbol_match.group("symbol").upper()
        body = full_symbol_match.group("body").upper()
        option_type = body[-2:]
        # The exact Fyers symbol is retained and resolved directly. Its expiry
        # encoding makes strike extraction ambiguous without the symbol master.
        strike = None
        underlying = body[:-2]
        instrument_name = fyers_symbol
    elif shorthand_match:
        raw_underlying = shorthand_match.group("underlying").upper()
        underlying = raw_underlying
        strike = float(shorthand_match.group("strike"))
        option_type = shorthand_match.group("option_type").upper()
        instrument_name = f"{underlying} {strike:g} {option_type}"
    else:
        raise ValueError(
            "Instrument must be '<UNDERLYING> <STRIKE> CE/PE' or a full Fyers symbol"
        )

    buy_above_match = re.search(
        rf"BUY\s+ABOVE\s*{DASH}\s*(?P<price>{NUMBER})", text, flags=re.IGNORECASE
    )
    range_match = re.search(
        rf"(?:TRIGGER|BUYING)\s+RANGE\s*{DASH}\s*(?P<low>{NUMBER})\s*{DASH}\s*(?P<high>{NUMBER})",
        text,
        flags=re.IGNORECASE,
    )
    if buy_above_match:
        buy_above = float(buy_above_match.group("price"))
        trigger_range = None
    elif range_match:
        low = float(range_match.group("low"))
        high = float(range_match.group("high"))
        if low >= high:
            raise ValueError("Trigger-range low must be less than high")
        # Retain the high for validation/calculations, not as an entry trigger.
        buy_above = high
        trigger_range = (low, high)
    else:
        raise ValueError("Trade call must contain BUY ABOVE or TRIGGER RANGE")

    target_match = _match(
        text,
        rf"TARGETS?\s*{DASH}\s*(?P<t1>{NUMBER})\s*,\s*(?P<t2>{NUMBER})\s*,\s*(?P<t3>{NUMBER})",
        "three targets",
    )
    targets = tuple(float(target_match.group(name)) for name in ("t1", "t2", "t3"))
    if not buy_above < targets[0] < targets[1] < targets[2]:
        raise ValueError("Targets must be strictly above the entry and ascending")

    stoploss_match = _match(
        text,
        rf"(?:SL|STOP\s*LOSS|STOPLOSS)\s*{DASH}\s*(?P<stoploss>{NUMBER})",
        "stoploss",
    )
    stoploss = float(stoploss_match.group("stoploss"))
    if stoploss >= buy_above:
        raise ValueError("Stoploss must be below the buy-above price")

    return TradeCall(
        instrument_name=instrument_name,
        underlying=underlying,
        strike=strike,
        option_type=option_type,
        buy_above=buy_above,
        targets=targets,
        stoploss=stoploss,
        trigger_range=trigger_range,
        fyers_symbol=fyers_symbol,
    )


class OrderExecutor(Protocol):
    def market_order(self, symbol: str, quantity: int, side: int, reason: str) -> Any:
        ...

    def limit_order(
        self, symbol: str, quantity: int, side: int, limit_price: float, reason: str
    ) -> Any:
        ...


class BrokerStateError(RuntimeError):
    """Stop accepting new trades when broker exposure cannot safely be established."""


class TradingAuthenticationError(RuntimeError):
    """Do not consume further signals until Fyers authentication is restored."""


class CommandRejected(ValueError):
    """Invalid amendment; preserve the last valid state and keep monitoring."""


@dataclass(frozen=True)
class OrderState:
    order_id: str
    status: str
    filled_quantity: int
    average_fill_price: float | None = None

    @property
    def terminal(self) -> bool:
        return self.status in {"FILLED", "CANCELLED", "REJECTED", "EXPIRED"}


@dataclass
class TrackedOrder:
    response: Any
    quantity: int
    side: int
    reason: str
    applied_fill: int = 0
    cancel_requested: bool = False
    status: str = "SUBMITTED"
    limit_price: float | None = None
    # Reporting only: broker average fill price (paper: simulated) and last fill time.
    fill_price: float | None = None
    filled_at: str | None = None


class FyersOrderExecutor:
    def __init__(self, client: Any, *, live: bool = False) -> None:
        self.client = client
        self.live = live
        self.product_type = os.getenv("FYERS_PRODUCT_TYPE", "INTRADAY")
        self.poll_interval = float(os.getenv("FYERS_ORDER_POLL_SECONDS", "1"))
        if not math.isfinite(self.poll_interval) or self.poll_interval < 0:
            raise ValueError("FYERS_ORDER_POLL_SECONDS must be nonnegative and finite")
        self._states: dict[str, tuple[float, OrderState]] = {}
        self._submitted_quantities: dict[str, int] = {}

    def entry_quote(self, symbol: str, max_age: float) -> float | None:
        """Read an executable ask; never substitute LTP for missing depth.

        FYERS ltt is last-trade time, not a book timestamp. Freshness here is
        bounded on-demand request latency, followed by a second pre-submit read.
        """
        started = time.monotonic()
        try:
            result = self.client.depth(data={"symbol": symbol, "ohlcv_flag": 0})
            if not isinstance(result, dict) or result.get("s") != "ok":
                return None
            book = result["d"][symbol]
            levels = book["ask"]
            if not isinstance(levels, list) or not levels:
                return None
            asks = []
            for level in levels:
                price, volume = level["price"], level["volume"]
                if (isinstance(price, bool) or not isinstance(price, (int, float)) or
                        isinstance(volume, bool) or not isinstance(volume, (int, float)) or
                        not math.isfinite(price) or not math.isfinite(volume) or price < 0 or volume < 0):
                    return None
                if price > 0 and volume > 0:
                    asks.append(float(price))
            if not asks or time.monotonic() - started > max_age:
                return None
            return min(asks)
        except Exception:
            # Read-only failure: remain unentered until a fresh quote.
            return None

    def _place_order(self, order: dict[str, Any], reason: str) -> Any:
        # Recheck at dispatch: an executor may have been armed on Thursday.
        # Risk-reducing exits remain possible for an existing position.
        if self.live and order["side"] == 1:
            ensure_trading_day()
        order_type = "LIMIT" if order["type"] == 1 else "MARKET"
        side = "BUY" if order["side"] == 1 else "SELL"
        limit_price = order.get("limitPrice", 0)
        price_text = f" limit_price={limit_price:g}" if order_type == "LIMIT" else ""
        print(
            f"ORDER SUBMIT: {order_type} {side} quantity={order['qty']} "
            f"symbol={order['symbol']}{price_text} reason={reason}",
            flush=True,
        )
        if not self.live:
            print(json.dumps({"dry_run": True, "reason": reason, "order": order}), flush=True)
            return {"s": "dry_run", "order": order}
        print(
            f"LIVE ORDER: {reason}: side={order['side']} "
            f"quantity={order['qty']} symbol={order['symbol']}"
        )
        print(f"LIVE ORDER PAYLOAD: {json.dumps(order, sort_keys=True)}")
        if order["side"] == 1:
            # Logging itself may span midnight; keep this outside the transport
            # exception handler so refusal is never labelled an unknown write.
            ensure_trading_day()
        try:
            response = self.client.place_order(order)
        except Exception as exc:
            # A network failure may occur AFTER the broker accepts the request.
            raise BrokerStateError(f"Order submission outcome unknown; reconcile broker orders: {exc}") from exc
        if isinstance(response, dict) and response.get("s") == "error":
            raise BrokerStateError(f"Fyers rejected order: {response}")
        if not isinstance(response, dict) or not response.get("id"):
            raise BrokerStateError(f"Order submission has no trackable ID: {response}")
        self._submitted_quantities[str(response["id"])] = order["qty"]
        return response

    def order_state(self, response: Any, quantity: int, *, force: bool = False) -> OrderState:
        """Read fresh cumulative fills by broker order ID, never from an acknowledgement."""
        if not self.live:
            return OrderState("dry-run", "FILLED", quantity)
        order_id = str(response["id"])
        cached = self._states.get(order_id)
        if not force and cached and time.monotonic() - cached[0] < self.poll_interval:
            return cached[1]
        try:
            result = self.client.orderbook(data={"id": order_id})
            if not isinstance(result, dict) or result.get("s") == "error":
                raise ValueError(f"orderbook failed: {result}")
            row = next(item for item in result.get("orderBook", []) if str(item.get("id")) == order_id)
            status = str(row["status"]).upper()
            status = {"1": "CANCELLED", "2": "FILLED", "4": "TRANSIT", "5": "REJECTED",
                      "6": "PENDING", "7": "EXPIRED", "TRADED": "FILLED",
                      "COMPLETE": "FILLED", "EXECUTED": "FILLED", "CANCELED": "CANCELLED"}.get(status, status)
            if status not in {"FILLED", "CANCELLED", "REJECTED", "EXPIRED", "PENDING", "TRANSIT", "PARTIALLY_FILLED"}:
                raise ValueError(f"unknown order status: {status}")
            raw_filled = row["filledQty"]
            # JSON integer quantities and legacy digit strings only. int(float)
            # truncates and int(bool) invents a quantity; neither is a valid fill.
            if type(raw_filled) is int:
                filled = raw_filled
            elif isinstance(raw_filled, str) and re.fullmatch(r"[0-9]+", raw_filled):
                filled = int(raw_filled)
            else:
                raise ValueError("filledQty must be an exact integer")
            if not 0 <= filled <= quantity or (status == "FILLED" and filled != quantity):
                raise ValueError(f"inconsistent filledQty: {row}")
            average_fill_price = None
            raw_price = row.get("tradedPrice")
            if filled and type(raw_price) in (int, float, str):
                try:
                    price = float(raw_price)
                except (ValueError, OverflowError):
                    pass
                else:
                    if math.isfinite(price) and price > 0:
                        average_fill_price = price
            state = OrderState(order_id, status, filled, average_fill_price)
        except Exception as exc:
            raise BrokerStateError(f"Cannot reconcile order {order_id}: {exc}") from exc
        self._states[order_id] = (time.monotonic(), state)
        return state

    def cancel_order(self, response: Any) -> None:
        if self.live:
            # A cancellation acknowledgement is NOT confirmation of cancellation.
            try:
                result = self.client.cancel_order(data={"id": str(response["id"])})
            except Exception as exc:
                raise BrokerStateError(f"Cancellation outcome unknown for {response['id']}: {exc}") from exc
            self._states.pop(str(response["id"]), None)
            if not isinstance(result, dict) or result.get("s") != "ok":
                # A completed fill can legitimately win the cancellation race.
                state = self.order_state(response, self._submitted_quantities[str(response["id"])], force=True)
                if not state.terminal:
                    raise BrokerStateError(f"Cancellation rejected for pending order {response['id']}: {result}")
            print(f"ORDER CANCEL requested: {response['id']}: {result}")

    def market_order(self, symbol: str, quantity: int, side: int, reason: str) -> Any:
        order = {
            "symbol": symbol,
            "qty": quantity,
            "type": 2,
            "side": side,
            "productType": self.product_type,
            "limitPrice": 0,
            "stopPrice": 0,
            "validity": "DAY",
            "disclosedQty": 0,
            "offlineOrder": False,
            "stopLoss": 0,
            "takeProfit": 0,
            # Fyers orderTag accepts alphanumeric characters only.
            "orderTag": "mvpTrader",
            "isSliceOrder": False,
        }
        return self._place_order(order, reason)

    def limit_order(
        self, symbol: str, quantity: int, side: int, limit_price: float, reason: str
    ) -> Any:
        order = {
            "symbol": symbol,
            "qty": quantity,
            "type": 1,
            "side": side,
            "productType": self.product_type,
            "limitPrice": limit_price,
            "stopPrice": 0,
            "validity": "DAY",
            "disclosedQty": 0,
            "offlineOrder": False,
            "stopLoss": 0,
            "takeProfit": 0,
            "orderTag": "mvpTrader",
            "isSliceOrder": False,
        }
        return self._place_order(order, reason)

    def is_order_filled(self, response: Any) -> bool:
        """Compatibility helper using refreshed broker state, not submission status."""
        if not self.live:
            return True
        if not isinstance(response, dict) or not response.get("id"):
            return False
        quantity = self._submitted_quantities.get(str(response["id"]))
        if quantity is None:
            raise BrokerStateError(f"Unknown submitted order ID: {response['id']}")
        return self.order_state(response, quantity).status == "FILLED"


# India has a fixed UTC+05:30 offset and does not observe daylight saving time.
INDIA_TIMEZONE = dt.timezone(dt.timedelta(hours=5, minutes=30), name="IST")
LIVE_MARKET_START = dt.time(9, 0)
LIVE_MARKET_END = dt.time(15, 40)


def is_live_trading_window(now: dt.datetime | None = None) -> bool:
    """Return whether automatic live trading is allowed at the current IST time.

    The live window is Monday-Thursday, 09:00:00 through 15:40:00 IST,
    inclusive. A datetime argument is supported for deterministic tests.
    """
    current = now or dt.datetime.now(INDIA_TIMEZONE)
    if current.tzinfo is None:
        current = current.replace(tzinfo=INDIA_TIMEZONE)
    current = current.astimezone(INDIA_TIMEZONE)
    return current.weekday() < 4 and LIVE_MARKET_START <= current.time() <= LIVE_MARKET_END


def ask_live_session() -> bool:
    """Backward-compatible name for the automatic live-session decision."""
    return is_live_trading_window()

@dataclass(frozen=True)
class OrderAction:
    reason: str
    quantity: int
    side: int
    price: float


class OneMinuteATR:
    """Build one-minute bars from LTP ticks and calculate ATR."""

    def __init__(self, period: int = 14) -> None:
        if period <= 0:
            raise ValueError("ATR period must be positive")
        self.period = period
        self._bucket: int | None = None
        self._high: float | None = None
        self._low: float | None = None
        self._close: float | None = None
        self._previous_close: float | None = None
        self._true_ranges: deque[float] = deque(maxlen=period)

    @property
    def value(self) -> float | None:
        if not self._true_ranges:
            return None
        return sum(self._true_ranges) / len(self._true_ranges)

    def update(self, price: float, timestamp: float | None = None) -> float | None:
        if price <= 0:
            raise ValueError("Price must be positive")
        current_timestamp = time.time() if timestamp is None else float(timestamp)
        if current_timestamp > 100_000_000_000:
            current_timestamp /= 1000.0
        bucket = int(current_timestamp // 60)

        if self._bucket is None:
            self._bucket = bucket
            self._high = self._low = self._close = price
            return self.value

        if bucket != self._bucket:
            assert self._high is not None and self._low is not None and self._close is not None
            if self._previous_close is None:
                true_range = self._high - self._low
            else:
                true_range = max(
                    self._high - self._low,
                    abs(self._high - self._previous_close),
                    abs(self._low - self._previous_close),
                )
            self._true_ranges.append(true_range)
            self._previous_close = self._close
            self._bucket = bucket
            self._high = self._low = self._close = price
            return self.value

        assert self._high is not None and self._low is not None
        self._high = max(self._high, price)
        self._low = min(self._low, price)
        self._close = price
        return self.value


class BreakoutTrader:
    """State machine for entry, staged exits, and a trailing stop by target."""

    def __init__(
        self,
        trade_call: TradeCall,
        symbol: str,
        quantity: int,
        lot_size: int,
        executor: OrderExecutor,
        *,
        entry_sizer: Callable[[float], int] | None = None,
    ) -> None:
        if quantity <= 0 or lot_size <= 0 or quantity % lot_size:
            raise ValueError("quantity must be a positive multiple of lot_size")
        self.trade_call = trade_call
        self.symbol = symbol
        self.quantity = quantity
        self.lot_size = lot_size
        self.executor = executor
        self.entry_sizer = entry_sizer
        self.previous_price: float | None = None
        self.entered = False
        self.closed = False
        self.remaining_quantity = 0
        self.active_stoploss = trade_call.stoploss
        self.targets_hit: set[int] = set()
        self.target_exits_sent: set[int] = set()
        self.target_quantities = self._allocate_targets()
        self.atr = OneMinuteATR(
            period=int(os.getenv("FYERS_ATR_PERIOD", "14"))
        )
        self.pending_exit: tuple[Any, int, float] | None = None
        self.emergency_exit_sent = False
        self.entry_order: TrackedOrder | None = None
        self.exit_order: TrackedOrder | None = None
        self.order_history: list[TrackedOrder] = []
        self.confirmed_entry_quantity = 0
        self.entry_fill_price: float | None = None
        self.exit_requested: str | None = None
        self.trailing = False
        self.high_watermark: float | None = None
        self.trailing_percent = float(os.getenv("FYERS_TRAILING_PERCENT", "3")) / 100
        self.trailing_atr_multiple = float(os.getenv("FYERS_TRAILING_ATR_MULTIPLE", "2"))
        self.price_tick = float(os.getenv("FYERS_PRICE_TICK", "0.05"))
        self.entry_min_rr = float(os.getenv("FYERS_ENTRY_MIN_RR", "1.0"))
        self.entry_quote_age = float(os.getenv("FYERS_ENTRY_MAX_QUOTE_AGE_SECONDS", "5"))
        if not all(math.isfinite(value) and value > 0 for value in (
                self.entry_min_rr, self.entry_quote_age)):
            raise ValueError("Range entry settings must be positive and finite")
        self.entry_cap: float | None = None
        self.entry_stop_reason: str | None = None
        self._range_next_quote_at = 0.0
        self.last_quote_at: float | None = None
        self.last_quote_price: float | None = None
        # Reporting only: price range seen while this call was monitored.
        self.price_low: float | None = None
        self.price_high: float | None = None
        if not 0 < self.trailing_percent < 1 or not math.isfinite(self.trailing_atr_multiple) or self.trailing_atr_multiple <= 0:
            raise ValueError("Trailing percent must be between 0 and 100; ATR multiple must be positive")
        if not math.isfinite(self.price_tick) or self.price_tick <= 0:
            raise ValueError("FYERS_PRICE_TICK must be positive and finite")
        if getattr(self.executor, "live", False) and not self.confirms_orders:
            raise ValueError("Live execution requires broker order-state confirmation")

    @property
    def confirms_orders(self) -> bool:
        return callable(getattr(self.executor, "order_state", None))

    def _advance_targets(self, price: float) -> list[int]:
        targets = self.trade_call.targets
        stop_levels = (self.entry_fill_price, targets[0], targets[1])
        reached = []
        for index, target in enumerate(targets):
            if price < target:
                break
            if index in self.targets_hit:
                continue
            self.targets_hit.add(index)
            reached.append(index)
            stop_level = stop_levels[index]
            if stop_level is not None:
                self.active_stoploss = max(self.active_stoploss, stop_level)
            if index == 2:
                self.trailing = True
                self.high_watermark = price
                print(f"T3 reached: retaining runner, trailing SL={self.active_stoploss:g}")
        return reached

    def _update_trailing_stop(self, price: float) -> None:
        if not self.trailing:
            return
        # Ratchet only at new highs: volatility changes alone never tighten the stop.
        if self.high_watermark is not None and price <= self.high_watermark:
            return
        self.high_watermark = price
        gap = max(price * self.trailing_percent, (self.atr.value or 0) * self.trailing_atr_multiple)
        self.active_stoploss = max(self.active_stoploss, price - gap)

    def _apply_order_state(self, order: TrackedOrder) -> OrderState:
        state = self.executor.order_state(order.response, order.quantity)
        order.status = state.status
        delta = state.filled_quantity - order.applied_fill
        if delta < 0:
            raise BrokerStateError(f"Fill quantity regressed for {state.order_id}")
        self.remaining_quantity += delta * order.side
        if self.remaining_quantity < 0:
            raise BrokerStateError("Confirmed sells exceed confirmed buys")
        order.applied_fill = state.filled_quantity
        if delta:
            recorded = state.average_fill_price
            if recorded is None and not getattr(self.executor, "live", True):
                recorded = order.limit_price or self.last_quote_price
            if recorded is not None:
                order.fill_price = recorded
            order.filled_at = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
        if order.side == 1:
            self.confirmed_entry_quantity += delta
            self.entered = self.confirmed_entry_quantity > 0
            fill_price = state.average_fill_price
            if fill_price is None and delta and not getattr(self.executor, "live", True):
                fill_price = order.limit_price or self.last_quote_price
            # The final buy fill can revise the cost after T1 requests cancellation.
            if fill_price is not None and fill_price != self.entry_fill_price and self.targets_hit == {0}:
                self.active_stoploss = max(self.active_stoploss, fill_price)
            if fill_price is not None or delta:
                self.entry_fill_price = fill_price
        return state

    def _cancel_tracked(self, order: TrackedOrder) -> None:
        if not order.cancel_requested:
            self.executor.cancel_order(order.response)
            order.cancel_requested = True

    def poll_orders(self) -> None:
        """Reconcile cumulative fills even when no market-data tick arrives."""
        if not self.confirms_orders:
            self._maintain_range_entry()
            return
        if self.entry_order is not None:
            order = self.entry_order
            state = self._apply_order_state(order)
            if state.terminal:
                self.entry_order = None
                # Allocate targets against the actual position, including cancelled partial entries.
                first = math.floor(self.confirmed_entry_quantity * 0.50 / self.lot_size) * self.lot_size
                second = math.floor(self.confirmed_entry_quantity * 0.30 / self.lot_size) * self.lot_size
                self.target_quantities = (first, second, self.confirmed_entry_quantity - first - second)
                if not self.entered:
                    self.closed = True
                print(f"ENTRY {state.order_id}: {state.status}, filled={state.filled_quantity}")
        self._maintain_range_entry()
        if self.exit_order is not None:
            order = self.exit_order
            state = self._apply_order_state(order)
            if state.terminal:
                self.exit_order = None
                if state.status in {"REJECTED", "EXPIRED"} and self.remaining_quantity:
                    raise BrokerStateError(f"Exit {state.order_id} {state.status}; remaining={self.remaining_quantity}")
                if state.status == "CANCELLED" and not order.cancel_requested and self.remaining_quantity:
                    raise BrokerStateError(f"Exit {state.order_id} unexpectedly cancelled")
        if self.entered and self.remaining_quantity == 0 and self.entry_order is None:
            self.closed = True
        if self.exit_requested and not self.closed and self.entry_order is None and self.exit_order is None:
            self._submit_confirmed_exit(self.remaining_quantity, self.exit_requested, 0, market=True)

    def _submit_confirmed_exit(self, quantity: int, reason: str, price: float, *, market: bool) -> OrderAction | None:
        if quantity <= 0 or self.exit_order is not None:
            return None
        if market:
            response = self.executor.market_order(self.symbol, quantity, -1, reason)
        else:
            # This is a locally triggered limit SELL, not a resting broker stop order.
            tick = self.price_tick
            limit_price = max(tick, round(math.floor(self.active_stoploss * 0.999 / tick) * tick, 8))
            response = self.executor.limit_order(self.symbol, quantity, -1, limit_price, reason)
        self.exit_order = TrackedOrder(response, quantity, -1, reason)
        self.order_history.append(self.exit_order)
        # Paper orders fill synchronously; live acknowledgements remain pending.
        if not getattr(self.executor, "live", True):
            self.poll_orders()
        return OrderAction(reason, quantity, -1, price)

    def _request_confirmed_exit(self, reason: str, price: float) -> list[OrderAction]:
        self.exit_requested = reason
        if self.entry_order is not None:
            self._cancel_tracked(self.entry_order)
        if self.exit_order is not None:
            self._cancel_tracked(self.exit_order)
        if self.entry_order is None and self.exit_order is None:
            action = self._submit_confirmed_exit(self.remaining_quantity, reason, price, market=True)
            return [] if action is None else [action]
        return []

    def _on_confirmed_price(self, price: float) -> list[OrderAction]:
        self.poll_orders()
        if self.closed:
            return []
        managing_targets = self.exit_requested is None and (
            self.exit_order is None or self.exit_order.reason.startswith("target_")
        )
        if self.entered and managing_targets:
            # Observe all crossed levels even while a target sale is partially filled.
            self._advance_targets(price)
            self._update_trailing_stop(price)
        emergency = price <= self.active_stoploss * 0.98
        if self.entry_order is not None:
            # Cancel the unfilled buy remainder before any sell; reconcile cancellation races first.
            if price <= self.active_stoploss or (self.entered and price >= self.trade_call.targets[0]):
                self._cancel_tracked(self.entry_order)
                if price <= self.active_stoploss:
                    self.exit_requested = f"stoploss_{self.active_stoploss:g} crossed"
            return []
        if self.exit_order is not None:
            if emergency and not self.exit_requested:
                self.emergency_exit_sent = True
                reason = "emergency market exit: active stop-loss breached by 2%"
                actions = self._request_confirmed_exit(reason, price)
                return actions + [OrderAction(reason, 0, -1, price)]
            if price <= self.active_stoploss and not self.exit_requested and self.exit_order.reason.startswith("target_"):
                return self._request_confirmed_exit("active stop-loss while target exit pending", price)
            return []
        if self.exit_requested:
            return []
        if not self.entered and self.trade_call.trigger_range is not None:
            return self._try_range_entry(price)
        if self.previous_price is None:
            if not self.entered:
                threshold = self.trade_call.trigger_range[1] if self.trade_call.trigger_range else self.trade_call.buy_above
                if price > threshold:
                    print(f"ENTRY WAIT: first received LTP={price:g} is already above trigger={threshold:g}; "
                          "no upward cross observed. Waiting for a move to/below trigger and a fresh cross.", flush=True)
            return []
        if not self.entered:
            trigger = self.trade_call.trigger_range
            threshold = trigger[1] if trigger else self.trade_call.buy_above
            if self.previous_price <= threshold < price:
                limit_price = price
                reason = "buy-above crossed"
                self._size_entry(price)
                response = self.executor.market_order(self.symbol, self.quantity, 1, reason)
                self.entry_order = TrackedOrder(response, self.quantity, 1, reason)
                self.order_history.append(self.entry_order)
                if not getattr(self.executor, "live", True):
                    self.poll_orders()
                return [OrderAction(reason, self.quantity, 1, limit_price)]
            return []
        # Level checks also protect fills confirmed after the crossing tick.
        if price <= self.active_stoploss:
            reason = f"stoploss_{self.active_stoploss:g} crossed"
            if emergency:
                self.emergency_exit_sent = True
                reason += "; emergency market exit: active stop-loss breached by 2%"
            action = self._submit_confirmed_exit(self.remaining_quantity, reason, price, market=emergency)
            return [] if action is None else [action]
        actions = []
        for index in (0, 1):
            if index not in self.targets_hit or index in self.target_exits_sent:
                continue
            quantity = min(self.target_quantities[index], self.remaining_quantity)
            action = self._submit_confirmed_exit(quantity, f"target_{index + 1} crossed", price, market=True)
            self.target_exits_sent.add(index)
            if action is not None:
                actions.append(action)
            if self.exit_order is not None:
                break
        return actions

    def _entry_tick(self, price: float | Decimal, *, up: bool = False) -> float:
        tick = Decimal(str(self.price_tick))
        units = (Decimal(str(price)) / tick).to_integral_value(
            rounding=ROUND_CEILING if up else ROUND_FLOOR)
        return float(units * tick)

    def _risk_entry_cap(self) -> float:
        _, high = self.trade_call.trigger_range
        rr = Decimal(str(self.entry_min_rr))
        cap = min(Decimal(str(high)), (Decimal(str(self.trade_call.targets[0])) +
                  rr * Decimal(str(self.active_stoploss))) / (1 + rr))
        return self._entry_tick(cap)

    def _maintain_range_entry(self) -> None:
        if self.closed or self.trade_call.trigger_range is None:
            return
        order = self.entry_order
        if self.entered and order is None:
            return  # Keep managing confirmed exposure.
        self.entry_cap = self._risk_entry_cap()
        now = time.monotonic()
        price = self.last_quote_price
        reason = self.entry_stop_reason
        if price is not None and price <= self.active_stoploss:
            reason = "stop-loss reached before entry completed"
            if self.entered or order is not None:
                self.exit_requested = f"stoploss_{self.active_stoploss:g} crossed"
        elif price is not None and price >= self.trade_call.targets[0]:
            reason = "first target reached before entry completed"
        elif self.entry_cap < self.trade_call.trigger_range[0] or self.entry_cap <= self.active_stoploss:
            reason = "no valid entry price within risk/reward ceiling"
        elif order is not None and (self.last_quote_at is None or now - self.last_quote_at > self.entry_quote_age):
            reason = "entry market feed stale"
        elif order is not None and order.limit_price is not None and order.limit_price > self.entry_cap:
            reason = "amended risk/reward ceiling below pending entry"
        if reason:
            if self.entry_stop_reason is None:
                print(f"RANGE ENTRY STOP: {reason}", flush=True)
            self.entry_stop_reason = reason
            if order is not None:
                self._cancel_tracked(order)
            elif not self.entered:
                self.closed = True

    def _try_range_entry(self, price: float) -> list[OrderAction]:
        """Enter the buy zone at the ask, with no breakout or repricing step."""
        self._maintain_range_entry()
        if self.closed or self.entry_stop_reason is not None:
            return []
        live = getattr(self.executor, "live", False)
        if live and time.monotonic() < self._range_next_quote_at:
            return []
        self._range_next_quote_at = time.monotonic() + 1.0
        quote_reader = getattr(self.executor, "entry_quote", None)
        ask = quote_reader(self.symbol, self.entry_quote_age) if live and callable(quote_reader) else (None if live else price)
        low = self.trade_call.trigger_range[0]
        if ask is None or not low <= ask <= self.entry_cap or ask <= self.active_stoploss:
            return []
        limit = self._entry_tick(ask, up=True)
        if limit > self.entry_cap:
            return []
        self._size_entry(limit)
        self._maintain_range_entry()
        if self.closed or self.entry_stop_reason is not None:
            return []
        # Funds reads can be slow. Revalidate after sizing, keeping this limit
        # and quantity fixed; never chase a higher ask with stale affordability.
        if live:
            ask = quote_reader(self.symbol, self.entry_quote_age)
            self._maintain_range_entry()
            if (self.closed or self.entry_stop_reason is not None or ask is None or
                    not low <= ask <= limit or ask <= self.active_stoploss or
                    self.last_quote_at is None or time.monotonic() - self.last_quote_at > self.entry_quote_age):
                return []
        reason = "buying range eligible ask"
        response = self.executor.limit_order(self.symbol, self.quantity, 1, limit, reason)
        if self.confirms_orders:
            self.entry_order = TrackedOrder(response, self.quantity, 1, reason, limit_price=limit)
            self.order_history.append(self.entry_order)
            if not live:
                self.poll_orders()
        else:
            self.entered = True
            self.remaining_quantity = self.quantity
            self.entry_fill_price = limit
        print(f"RANGE ENTRY: ask={ask:g} limit={limit:g} ceiling={self.entry_cap:g} min_RR={self.entry_min_rr:g}", flush=True)
        return [OrderAction(reason, self.quantity, 1, limit)]

    def _size_entry(self, price: float) -> None:
        if self.entry_sizer is not None:
            quantity = self.entry_sizer(price)
            if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0 or quantity % self.lot_size:
                raise ValueError("Entry sizing must return a positive whole-lot quantity")
            self.quantity = quantity
            self.target_quantities = self._allocate_targets()

    def _allocate_targets(self) -> tuple[int, int, int]:
        first = math.floor(self.quantity * 0.50 / self.lot_size) * self.lot_size
        second = math.floor(self.quantity * 0.30 / self.lot_size) * self.lot_size
        third = self.quantity - first - second
        return first, second, third

    def modify_entry(
        self,
        *,
        trigger_range: tuple[float, float] | None = None,
        buy_above: float | None = None,
    ) -> None:
        if self.entered or self.closed or self.entry_order is not None:
            raise CommandRejected("entry cannot be modified after the trade has started or closed")
        if trigger_range is None and buy_above is None:
            raise CommandRejected("modified entry requires a range or BUY ABOVE price")
        if trigger_range is not None:
            low, high = trigger_range
            if low > high:
                raise CommandRejected("modified trigger range is invalid")
        self.trade_call = replace(self.trade_call, trigger_range=trigger_range, buy_above=buy_above)

    def modify_stoploss(self, stoploss: float) -> None:
        if not math.isfinite(stoploss) or stoploss <= 0 or (self.entered and stoploss >= self.previous_price):
            raise CommandRejected("modified stop-loss is invalid")
        if self.trailing and stoploss < self.active_stoploss:
            raise CommandRejected("a trailing stop-loss cannot be lowered")
        self.active_stoploss = stoploss
        self.trade_call = replace(self.trade_call, stoploss=stoploss)

    def modify_targets(self, targets: tuple[float, ...]) -> None:
        if len(targets) != 3 or not all(first < second for first, second in zip(targets, targets[1:])):
            raise CommandRejected("exactly three ascending targets are required")
        if targets[0] <= self.active_stoploss:
            raise CommandRejected("first target must be above the active stop-loss")
        self.trade_call = replace(self.trade_call, targets=targets)  # type: ignore[arg-type]

    def _exit_order(self, quantity: int, reason: str, price: float) -> OrderAction | None:
        if quantity <= 0:
            return None
        response = self.executor.market_order(self.symbol, quantity, -1, reason)
        is_filled = getattr(self.executor, "is_order_filled", None)
        filled = True if is_filled is None else bool(is_filled(response))
        if filled:
            self.remaining_quantity = max(0, self.remaining_quantity - quantity)
        else:
            self.pending_exit = (response, quantity, self.active_stoploss)
        return OrderAction(reason, quantity, -1, price)

    def manual_exit(self, reason: str = "manual exit", price: float = 0.0) -> list[OrderAction]:
        if self.confirms_orders:
            if not self.entered and self.entry_order is None:
                self.closed = True
                return []
            return self._request_confirmed_exit(reason, price)
        action = self._exit_order(self.remaining_quantity, reason, price)
        if action is not None and self.pending_exit is None:
            self.closed = True
        return [] if action is None else [action]

    def cancel(self, reason: str = "trade cancelled", price: float = 0.0) -> list[OrderAction]:
        if self.confirms_orders:
            return self.manual_exit(reason, price)
        if not self.entered:
            self.closed = True
            return []
        return self.manual_exit(reason, price)

    def _check_pending_exit(self, price: float) -> list[OrderAction]:
        if self.pending_exit is None:
            return []
        response, quantity, stoploss = self.pending_exit
        is_filled = getattr(self.executor, "is_order_filled", None)
        if is_filled is not None and is_filled(response):
            self.remaining_quantity = 0
            self.pending_exit = None
            self.closed = True
            return []
        if price <= stoploss * 0.98 and not self.emergency_exit_sent:
            self.emergency_exit_sent = True
            emergency = self.executor.market_order(
                self.symbol, quantity, -1, "emergency market exit: stop-loss order pending >2%"
            )
            filled = True if is_filled is None else bool(is_filled(emergency))
            if filled:
                self.remaining_quantity = 0
                self.pending_exit = None
                self.closed = True
            else:
                self.pending_exit = (emergency, quantity, stoploss)
            return [OrderAction("emergency market exit: stop-loss order pending >2%", quantity, -1, price)]
        return []

    def on_price(self, price: float, timestamp: float | None = None) -> list[OrderAction]:
        if not math.isfinite(price) or price <= 0:
            raise ValueError("Price must be positive")
        current_atr = self.atr.update(price, timestamp)
        self.last_quote_at = time.monotonic()
        self.last_quote_price = price
        self.price_low = price if self.price_low is None else min(self.price_low, price)
        self.price_high = price if self.price_high is None else max(self.price_high, price)
        if self.confirms_orders:
            try:
                return self._on_confirmed_price(price)
            finally:
                self.previous_price = price
        # Compatibility path for the original in-memory/test executors only.
        # Every real FyersOrderExecutor (including paper mode) uses confirmed fills above.
        if self.closed:
            return []
        self._update_trailing_stop(price)
        pending_actions = self._check_pending_exit(price)
        if self.pending_exit is not None:
            self.previous_price = price
            return pending_actions
        if pending_actions and self.closed:
            self.previous_price = price
            return pending_actions
        if not self.entered and self.trade_call.trigger_range is not None:
            try:
                return self._try_range_entry(price)
            finally:
                self.previous_price = price
        if self.previous_price is None:
            self.previous_price = price
            return []

        previous = self.previous_price
        actions: list[OrderAction] = []
        if not self.entered:
            crossed_buy_above = (
                self.trade_call.buy_above is not None
                and previous <= self.trade_call.buy_above < price
            )
            if crossed_buy_above:
                reason = "buy-above crossed"
                self._size_entry(price)
                self.executor.market_order(self.symbol, self.quantity, 1, reason)
                self.entered = True
                self.remaining_quantity = self.quantity
                self.entry_fill_price = price
                actions.append(OrderAction(reason, self.quantity, 1, price))
            self.previous_price = price
            return actions

        reached = self._advance_targets(price)
        if price <= self.active_stoploss:
            quantity = self.remaining_quantity
            if quantity:
                reason = f"stoploss_{self.active_stoploss:g} crossed"
                exit_action = self._exit_order(quantity, reason, price)
                if exit_action is not None:
                    actions.append(exit_action)
            if self.pending_exit is None:
                self.remaining_quantity = 0
                self.closed = True
            self.previous_price = price
            return actions

        for index in reached:
            if index == 2:
                continue
            quantity = min(self.target_quantities[index], self.remaining_quantity)
            if quantity:
                exit_action = self._exit_order(quantity, f"target_{index + 1} crossed", price)
                if exit_action is not None:
                    actions.append(exit_action)

        if self.remaining_quantity == 0:
            self.closed = True
        self.previous_price = price
        return actions


def _option_rows(response: dict[str, Any]) -> list[dict[str, Any]]:
    data = response.get("data", response.get("d", {}))
    if isinstance(data, dict):
        rows = data.get("optionsChain", data.get("options_chain", []))
    else:
        rows = []
    return [row for row in rows if isinstance(row, dict)]


def _option_type(row: dict[str, Any]) -> str:
    return str(
        row.get("option_type", row.get("optionType", row.get("optType", "")))
    ).upper()


def _strike(row: dict[str, Any]) -> float | None:
    value = row.get("strike_price", row.get("strikePrice", row.get("strike")))
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _master_code(exchange: str) -> str:
    return {"NSE": "NSE_FO", "BSE": "BSE_FO", "MCX": "MCX_COM"}.get(
        exchange, "NSE_FO"
    )


def _load_symbol_master(exchange: str) -> dict[str, Any]:
    try:
        import requests
    except ImportError as exc:
        raise RuntimeError("Install dependencies with: pip install -r requirements.txt") from exc

    master = _master_code(exchange)
    cache_dir = Path(os.path.expanduser("~/.fyers/sym_master"))
    cache_path = cache_dir / f"{master}.json"
    today = dt.date.today().isoformat()
    if cache_path.exists() and dt.datetime.fromtimestamp(
        cache_path.stat().st_mtime, tz=dt.timezone.utc
    ).date().isoformat() == today:
        return json.loads(cache_path.read_text(encoding="utf-8"))

    try:
        response = requests.get(
            f"https://public.fyers.in/sym_details/{master}_sym_master.json",
            timeout=20,
        )
        response.raise_for_status()
    except requests.RequestException as exc:
        raise RuntimeError(f"Could not download the Fyers symbol master: {exc}") from exc
    data = response.json()
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected {master} symbol-master response")
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(data), encoding="utf-8")
    return data


def _resolve_from_symbol_master(trade_call: TradeCall) -> str | None:
    exchange = trade_call.underlying.split(":", 1)[0] if ":" in trade_call.underlying else "NSE"
    underlying = trade_call.underlying.split(":", 1)[-1].upper()
    master = _load_symbol_master(exchange)
    now = dt.datetime.now(dt.timezone.utc).timestamp()
    matches: list[tuple[float, str]] = []
    for key, raw_record in master.items():
        if not isinstance(raw_record, dict):
            continue
        symbol = str(raw_record.get("symTicker", key))
        if not symbol.upper().startswith(f"{exchange}:"):
            continue
        if _option_type(raw_record) != trade_call.option_type:
            continue
        if _strike(raw_record) != trade_call.strike:
            continue
        searchable = " ".join(
            [symbol]
            + [
                str(raw_record.get(field, ""))
            for field in ("underlyingSymbol", "underlying_symbol", "exSymName", "symDetails", "symbol")
            ]
        ).upper()
        if underlying not in searchable:
            continue
        try:
            expiry = float(raw_record.get("expiryDate", raw_record.get("expiry_date", 0)) or 0)
        except (TypeError, ValueError):
            expiry = 0
        if expiry and expiry < now:
            continue
        matches.append((expiry or float("inf"), symbol))
    if not matches:
        return None
    return min(matches, key=lambda item: item[0])[1]


def resolve_option_symbol(client: Any, trade_call: TradeCall) -> str:
    if trade_call.fyers_symbol:
        return trade_call.fyers_symbol
    response = client.optionchain(
        data={"symbol": trade_call.underlying_symbol, "strikecount": 50}
    )
    for row in _option_rows(response):
        if (
            _option_type(row) == trade_call.option_type
            and _strike(row) == trade_call.strike
        ):
            return str(row["symbol"])
    symbol = _resolve_from_symbol_master(trade_call)
    if symbol:
        return symbol
    raise ValueError(
        f"Could not resolve {trade_call.instrument_name}. Check the exchange, expiry, "
        "strike, and option type against the current Fyers symbol master."
    )


def authenticated_credentials() -> tuple[str, str]:
    # Keep Fyers imports out of parser-only usage.
    from auth import FyersAuthenticationError, trading_credentials

    try:
        return trading_credentials()
    except FyersAuthenticationError as exc:
        raise TradingAuthenticationError(str(exc)) from None


def authenticated_client(credentials: tuple[str, str] | None = None) -> Any:
    from auth import build_client

    client_id, access_token = credentials or authenticated_credentials()
    return build_client(client_id, access_token)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the breakout target/stop strategy")
    parser.add_argument("signal_file", type=Path, help="Text file containing the trade call")
    parser.add_argument("--sizing-rounding", choices=("floor", "ceil"),
                        default=os.getenv("FYERS_SIZING_ROUNDING", "floor"))
    parser.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds")
    parser.add_argument(
        "--parse-only", action="store_true", help="Parse and print the signal without API access"
    )
    args = parser.parse_args()

    if not args.parse_only:
        try:
            ensure_trading_day()
        except TradingDayOff as exc:
            print(str(exc), flush=True)
            raise SystemExit(2) from None

    trade_call = parse_trade_call(args.signal_file.read_text(encoding="utf-8"))
    if args.parse_only:
        print(json.dumps(asdict(trade_call)))
        return

    live = is_live_trading_window()
    print(
        "Automatic session mode: "
        f"{'LIVE' if live else 'DRY RUN'} (Monday-Thursday, 09:00-15:40 IST; Friday off)."
    )
    client_id, access_token = authenticated_credentials()
    client = authenticated_client((client_id, access_token))
    registry = TradeRegistry(os.getenv("TRADE_REGISTRY_PATH", "~/.fyers/trade_lifecycle.sqlite3"))
    try:
        with startup_session(client, registry):
            _run_standalone(args, trade_call, client_id, access_token, client, live)
    except (RecoveryRequired, TradingDayOff) as exc:
        print(f"Trading NOT READY: {exc}", flush=True)
        raise SystemExit(2) from None


def _run_standalone(args: argparse.Namespace, trade_call: TradeCall,
                    client_id: str, access_token: str, client: Any, live: bool) -> None:
    symbol = resolve_option_symbol(client, trade_call)
    spec = contract_spec(symbol)
    sizer = FundsSizer(client, spec, rounding=args.sizing_rounding)
    print(json.dumps({"signal": trade_call.__dict__, "symbol": symbol, "live": live}, default=str))

    trader = BreakoutTrader(
        trade_call, symbol, spec.lot_size, spec.lot_size, FyersOrderExecutor(client, live=live),
        entry_sizer=sizer,
    )
    stream = FyersMarketDataSocket(client_id, access_token)
    stream.subscribe([symbol])
    print("Waiting for an eligible range ask; the first tick may enter."
          if trade_call.trigger_range else
          "Waiting for WebSocket ticks and a confirmed upward cross; no order is placed on the first tick.")
    try:
        while not trader.closed:
            trader.poll_orders()
            if trader.closed:
                break
            try:
                message = stream.wait_for_update(symbol, timeout=1.0)
            except TimeoutError:
                continue
            price = float(message["ltp"])
            print(f"{symbol} price={price} active_sl={trader.active_stoploss:g} remaining={trader.remaining_quantity}")
            trader.on_price(price, timestamp=message.get("timestamp"))
            if args.interval > 0:
                time.sleep(args.interval)
    finally:
        stream.close()


if __name__ == "__main__":
    main()
