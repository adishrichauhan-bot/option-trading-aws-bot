"""Trade result reports from the journal (read-only).

  python trade_report.py                    # summary sheet: daily (30 days), weekly, monthly, yearly
  python trade_report.py --period month     # one summary period only
  python trade_report.py --eod              # detailed end-of-day report for today (IST)
  python trade_report.py --eod 2026-12-10 --out ~/reports/eod_2026-12-10.md

Summary columns
  Calls     trade calls accepted from Telegram     Entered   calls the bot bought
  No entry  entry level never reached (normal)     Failed    bot should have acted but could not
  T1 hit    entered and reached target 1           SL hit    stopped out before target 1
  Manual    closed by Telegram/emergency exit      Hit %     T1 hit / Entered
  Net P&L   LIVE trades, after estimated charges   Sim P&L   Friday dry-run trades (simulated)
  A "*" after P&L: some entered trades that period have no recorded fill prices (journal
  entries from before fill prices were recorded), so they are left out of the money.
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3

DEFAULT_JOURNAL = '~/.fyers/trade_lifecycle.sqlite3'
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
FAILED_STATUSES = {'AUTH_REQUIRED', 'ERROR', 'SKIPPED_SIZING', 'RECONCILIATION_REQUIRED',
                   'SKIPPED_DAY_OFF'}

# Estimated Fyers index-option charges (edit if your contract note differs).
BROKERAGE_PER_ORDER = 20.0      # Rs per executed order
STT_SELL = 0.0015               # on sell premium
EXCHANGE_TXN = 0.00035          # on total premium turnover
SEBI_FEE = 0.000001             # Rs 10 per crore
STAMP_BUY = 0.00003             # on buy premium
GST = 0.18                      # on brokerage + exchange + SEBI


def money(value: float | None) -> str:
    return '-' if value is None else f"{value:,.0f}"


def failure_reason(status: str, payload: dict) -> str:
    error = payload.get('error') or ''
    text = error.lower()
    if status == 'SKIPPED_DAY_OFF':
        return 'Trading day off'
    if 'token' in text or status == 'AUTH_REQUIRED':
        return 'Fyers login expired'
    if 'margin shortfall' in text:
        amount = re.search(r'shortfall:\s*inr\s*([\d,\.]+)', text)
        return f"Fyers rejected: margin short by Rs {amount.group(1)}" if amount else 'Fyers rejected: margin shortfall'
    if 'freeze qty' in text:
        return 'Fyers rejected: above freeze quantity'
    if status == 'SKIPPED_SIZING':
        sizing = payload.get('entry_sizing') or {}
        try:
            need = float(sizing['entry_price']) * int(sizing['lot_size'])
            have = float(sizing['available_funds'])
            return f"Not enough funds: 1 lot needs Rs {need:,.0f}, had Rs {have:,.0f}"
        except (KeyError, TypeError, ValueError):
            return 'Not enough funds for one lot'
    if 'fyers rejected' in text:
        return 'Fyers rejected order'
    return f'{status.title()}: {error[:60]}' if error else status.title()


def reason_group(reason: str) -> str:
    """Drop per-trade amounts so the same failure type counts together."""
    return re.sub(r':? 1 lot.*| for one lot', ' for one lot', re.sub(r' by Rs.*', '', reason))


def charges(buy_value: float, sell_value: float, orders: int) -> float:
    brokerage = BROKERAGE_PER_ORDER * orders
    exchange = EXCHANGE_TXN * (buy_value + sell_value)
    sebi = SEBI_FEE * (buy_value + sell_value)
    return (brokerage + exchange + sebi + GST * (brokerage + exchange + sebi)
            + STT_SELL * sell_value + STAMP_BUY * buy_value)


def classify(trade_id: str, status: str, payload: dict) -> dict:
    day = dt.datetime.strptime(trade_id.split('-')[1], '%Y%m%d').date()
    mode = payload.get('mode') or ('DRY RUN' if day.weekday() >= 4 else 'LIVE')
    row = {'trade_id': trade_id, 'date': day, 'dry_run': mode != 'LIVE', 'mode': mode,
           'instrument': payload.get('instrument', '?'), 'signal': payload.get('signal') or {},
           'payload': payload, 'result': None, 'reason': None, 'net': None}
    fills = [o for o in payload.get('orders', []) if (o.get('filled_quantity') or 0) > 0]
    buys = [o for o in fills if o.get('side') == 1]
    sells = [o for o in fills if o.get('side') == -1]
    if not buys:
        if status in FAILED_STATUSES:
            row['result'], row['reason'] = 'failed', failure_reason(status, payload)
        elif status == 'ACTIVE':
            row['result'], row['reason'] = 'failed', 'Left open in journal (needs reconcile)'
        else:
            row['result'], row['reason'] = 'no_entry', no_entry_reason(row)
        return row
    exits = [o.get('reason') or '' for o in sells]
    if any(r.startswith('target_') for r in exits):
        row['result'] = 't1'
    elif any(r.startswith('stoploss_') for r in exits):
        row['result'] = 'sl'
    else:
        row['result'] = 'manual'
    row['entry_type'] = 'range' if 'range' in (buys[0].get('reason') or '') else 'breakout'
    row['qty'] = sum(o['filled_quantity'] for o in buys)
    row['exits'] = [(o['filled_quantity'], o.get('fill_price'), o.get('reason') or '') for o in sells]
    if all(o.get('fill_price') for o in fills):
        buy_value = sum(o['filled_quantity'] * o['fill_price'] for o in buys)
        sell_value = sum(o['filled_quantity'] * o['fill_price'] for o in sells)
        sold = sum(o['filled_quantity'] for o in sells)
        row['entry'] = buy_value / row['qty']
        row['exit'] = sell_value / sold if sold else None
        row['points'] = row['exit'] - row['entry'] if sold else None
        row['gross'] = sell_value - buy_value
        row['charges'] = charges(buy_value, sell_value, len(fills))
        row['net'] = row['gross'] - row['charges']
    else:
        row['entry'] = buys[0].get('limit_price') or (payload.get('entry_sizing') or {}).get('entry_price')
    return row


def no_entry_reason(row: dict) -> str:
    payload, signal = row['payload'], row['signal']
    if payload.get('entry_stop_reason'):
        return f"Entry cancelled: {payload['entry_stop_reason']}"
    low, high = payload.get('price_low'), payload.get('price_high')
    if signal.get('trigger_range') and low is not None:
        top = max(signal['trigger_range'])
        if low > top:
            return f"Price never came down into the range (lowest seen {low:g})"
    if signal.get('buy_above') and high is not None and high < signal['buy_above']:
        return f"Price never broke above {signal['buy_above']:g} (highest seen {high:g})"
    return 'Entry level not reached before the call ended'


def suggestion(row: dict) -> str:
    reason, signal = row['reason'] or '', row['signal']
    if row['result'] == 'failed':
        if 'login' in reason:
            return 'Auto TOTP login runs 07:15 IST on weekdays; if this repeats check ~/trader_daily.log.'
        if 'margin' in reason:
            return ('Fyers margin is higher than premium-based sizing assumes: set FYERS_FUNDS_RESERVE '
                    '(e.g. 5000-20000) so sizing leaves a buffer.')
        if 'funds' in reason:
            return 'Add funds, or the call needs a premium/lot size the account cannot cover.'
        if 'freeze' in reason:
            return 'Order exceeded the exchange freeze quantity: cap quantity at freeze limit (FYERS_MAX_QUANTITY).'
        if 'reconcile' in reason:
            return 'Run reconcile_journal.py after confirming the Fyers position is flat.'
        return 'Check the bot log for this trade id.'
    if row['result'] == 'no_entry':
        if 'target' in reason.lower():
            return ('Price ran to T1 before a fill in range. If this repeats, allow entry slightly above '
                    'the range (e.g. lower FYERS_ENTRY_MIN_RR from 1.0 to 0.8).')
        return 'No action: the call did not trigger.'
    if row['result'] == 'sl':
        rng = signal.get('trigger_range')
        if rng and row.get('entry') and row['entry'] >= (min(rng) + max(rng)) / 2:
            return (f"Bought in the upper half of the range ({min(rng):g}-{max(rng):g}); entries in the "
                    'lower half give a better risk:reward on stop-outs.')
        if row.get('entry_type') == 'breakout':
            return 'Breakout failed; consider confirming with a 1-minute close above the level before buying.'
        return 'Stopped out before T1; normal loss within the plan.'
    if row['result'] == 't1':
        stops = [x for x in row['exits'] if x[2].startswith('stoploss_')]
        return ('T1 booked, rest stopped at cost/trailing SL: working as designed.' if stops
                else 'Targets booked.')
    return "Closed on the channel's exit message / emergency exit."


def load_trades(journal: str) -> list[dict]:
    path = Path(journal).expanduser().resolve()
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        rows = db.execute('SELECT trade_id, status, payload FROM trades ORDER BY trade_id').fetchall()
    return [classify(t, s, json.loads(p)) for t, s, p in rows]


# ---------------------------------------------------------------- summary sheet

def period_key(day: dt.date, period: str) -> str:
    if period == 'day':
        return f"{day.isoformat()} {day.strftime('%a')}"
    if period == 'week':
        monday = day - dt.timedelta(days=day.weekday())
        year, week, _ = day.isocalendar()
        return f"{year}-W{week:02d} ({monday.strftime('%d %b')})"
    if period == 'month':
        return day.strftime('%Y-%m %b')
    return str(day.year)


HEADERS = ['Period', 'Calls', 'Entered', 'No entry', 'Failed', 'T1 hit', 'SL hit', 'Manual',
           'Hit %', 'Net P&L', 'Sim P&L']


def summarise(trades: list[dict], period: str) -> list[list[str]]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for trade in trades:
        groups[period_key(trade['date'], period)].append(trade)
    table = []
    for key in sorted(groups):
        group = groups[key]
        counts = Counter(t['result'] for t in group)
        entered = [t for t in group if t['result'] in {'t1', 'sl', 'manual'}]
        hit = f"{100 * counts['t1'] / len(entered):.0f}%" if entered else '-'
        cells = []
        for dry in (False, True):
            subset = [t for t in entered if t['dry_run'] == dry]
            priced = [t['net'] for t in subset if t['net'] is not None]
            cell = money(sum(priced)) if priced else '-'
            cells.append(cell + ('*' if len(priced) < len(subset) else ''))
        table.append([key, str(len(group)), str(len(entered)), str(counts['no_entry']),
                      str(counts['failed']), str(counts['t1']), str(counts['sl']),
                      str(counts['manual']), hit, *cells])
    return table


def render(title: str, headers: list[str], table: list[list[str]]) -> str:
    widths = [max(len(r[i]) for r in [headers] + table) for i in range(len(headers))]
    line = lambda r: '  '.join(c.ljust(w) if i == 0 else c.rjust(w)
                               for i, (c, w) in enumerate(zip(r, widths)))
    out = [title, line(headers), line(['-' * w for w in widths])]
    return '\n'.join(out + ([line(r) for r in table] or ['(no trades)']))


# ---------------------------------------------------------------- end-of-day report

def ist_time(value: str | None) -> str:
    if not value:
        return '-'
    try:
        return dt.datetime.fromisoformat(value).astimezone(IST).strftime('%H:%M')
    except ValueError:
        return '-'


def call_text(signal: dict) -> str:
    if not signal:
        return '(call levels not recorded)'
    entry = (f"range {min(signal['trigger_range']):g}-{max(signal['trigger_range']):g}"
             if signal.get('trigger_range') else f"buy above {signal.get('buy_above'):g}")
    targets = '/'.join(f'{t:g}' for t in signal.get('targets') or [])
    return f"{entry} | T {targets} | SL {signal.get('stoploss'):g}"


RESULT_LABEL = {'t1': 'Target 1 hit', 'sl': 'Stop-loss hit', 'manual': 'Manual/emergency exit',
                'no_entry': 'Missed (no entry)', 'failed': 'Missed (failed)'}


def eod_report(trades: list[dict], day: dt.date, history_days: int = 30) -> str:
    today = [t for t in trades if t['date'] == day]
    entered = [t for t in today if t['result'] in {'t1', 'sl', 'manual'}]
    live = [t['net'] for t in entered if not t['dry_run'] and t['net'] is not None]
    sim = [t['net'] for t in entered if t['dry_run'] and t['net'] is not None]
    priced = [t['net'] for t in entered if t['net'] is not None]
    wins = f"{sum(n > 0 for n in priced)}/{len(priced)}" if priced else '-'
    out = [f"# End-of-day trade report - {day:%a %d %b %Y}", '',
           f"Calls received: {len(today)} | Entered: {len(entered)} | "
           f"Missed: {len(today) - len(entered)} | Profitable: {wins}",
           f"Net P&L live: Rs {money(sum(live)) if live else '-'}"
           + (f" | Simulated (dry run): Rs {money(sum(sim))}" if sim else ''), '']
    if any(t['dry_run'] for t in today):
        out += ['_DRY RUN day: no real Fyers orders were placed; prices are simulated._', '']
    if not today:
        out.append('No trade calls today.')

    for n, t in enumerate(today, 1):
        signal = t['signal']
        out += [f"## {n}. {t['instrument']} - {RESULT_LABEL[t['result']]}",
                f"- Call ({ist_time(signal.get('message_date'))} IST, {t['trade_id']}, {t['mode']}): "
                f"{call_text(signal)}"]
        if t['result'] in {'t1', 'sl', 'manual'}:
            buy_time = next((o.get('filled_at') for o in t['payload'].get('orders', [])
                             if o.get('side') == 1 and o.get('filled_at')), None)
            entry = f"{t['entry']:.2f}" if t.get('entry') else '?'
            out.append(f"- Entry: {t['qty']} qty @ {entry} ({ist_time(buy_time)} IST)")
            for qty, price, reason in t['exits']:
                label = (reason.split(';')[0].replace(' crossed', '')
                         .replace('target_', 'target ').replace('stoploss_', 'stop-loss at '))
                out.append(f"- Exit: {qty} qty @ {f'{price:.2f}' if price else '?'} - {label}")
            if t['net'] is not None:
                points = f"{t['points']:+.2f}" if t.get('points') is not None else '-'
                out.append(f"- Points: {points} | Gross: Rs {money(t['gross'])} | "
                           f"Charges (est.): Rs {money(t['charges'])} | **Net: Rs {money(t['net'])}**")
            else:
                out.append('- P&L: not available (fill prices were not recorded for this trade)')
        else:
            out.append(f"- Reason: {t['reason']}")
        out += [f"- Suggestion: {suggestion(t)}", '']

    out += insights(trades, day, history_days)
    return '\n'.join(out)


def insights(trades: list[dict], day: dt.date, days: int) -> list[str]:
    """Data-driven improvement notes over the recent window (only well-supported ones)."""
    recent = [t for t in trades if day - dt.timedelta(days=days) < t['date'] <= day]
    entered = [t for t in recent if t['result'] in {'t1', 'sl', 'manual'}]
    notes = []
    if recent:
        failed = Counter(reason_group(t['reason']) for t in recent if t['result'] == 'failed')
        if failed:
            notes.append('Missed because of the bot/account (fixable): ' +
                         ', '.join(f'{r} x{c}' for r, c in failed.most_common()))
        no_entry = sum(t['result'] == 'no_entry' for t in recent)
        notes.append(f"{no_entry}/{len(recent)} calls never triggered an entry "
                     f"({100 * no_entry / len(recent):.0f}%).")

    def rate(group: list[dict]) -> str:
        return f"{100 * sum(t['result'] == 't1' for t in group) / len(group):.0f}% ({len(group)} trades)"

    for label, key in (('index', lambda t: t['instrument'].split()[0]),
                       ('entry type', lambda t: t.get('entry_type'))):
        groups = defaultdict(list)
        for t in entered:
            groups[key(t)].append(t)
        if len([g for g in groups.values() if len(g) >= 3]) >= 2:
            notes.append(f'T1 hit rate by {label}: ' + ', '.join(
                f'{k} {rate(g)}' for k, g in sorted(groups.items()) if len(g) >= 3))
    sl = [t for t in entered if t['result'] == 'sl']
    if entered:
        notes.append(f"Stopped out before T1: {len(sl)}/{len(entered)} entered trades.")
    priced = [t for t in entered if t['net'] is not None and not t['dry_run']]
    if len(priced) >= 5:
        wins = [t['net'] for t in priced if t['net'] > 0]
        losses = [t['net'] for t in priced if t['net'] <= 0]
        if wins and losses:
            notes.append(f"Average win Rs {money(sum(wins) / len(wins))} vs average loss "
                         f"Rs {money(sum(losses) / len(losses))} (live, after charges).")
    if not notes:
        return []
    return [f'## Patterns over the last {days} days', *[f'- {n}' for n in notes], '']


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--journal', default=os.getenv('TRADE_REGISTRY_PATH', DEFAULT_JOURNAL))
    parser.add_argument('--period', choices=['day', 'week', 'month', 'year', 'all'], default='all')
    parser.add_argument('--days', type=int, default=30, help='daily rows to show (default 30)')
    parser.add_argument('--live-only', action='store_true', help='exclude dry-run calls from the summary')
    parser.add_argument('--eod', nargs='?', const='today', metavar='YYYY-MM-DD',
                        help='detailed end-of-day report (default: today IST)')
    parser.add_argument('--out', help='also write the report to this file')
    args = parser.parse_args(argv)

    trades = load_trades(args.journal)
    if args.eod:
        day = (dt.datetime.now(IST).date() if args.eod == 'today'
               else dt.date.fromisoformat(args.eod))
        text = eod_report(trades, day)
    else:
        if args.live_only:
            trades = [t for t in trades if not t['dry_run']]
        periods = ['day', 'week', 'month', 'year'] if args.period == 'all' else [args.period]
        titles = {'day': 'DAILY', 'week': 'WEEKLY', 'month': 'MONTHLY', 'year': 'YEARLY'}
        parts = []
        for period in periods:
            table = summarise(trades, period)
            parts.append(render(f"\n{titles[period]}", HEADERS,
                                table[-args.days:] if period == 'day' else table))
        reasons = Counter(reason_group(t['reason']) for t in trades if t['result'] == 'failed')
        if reasons:
            parts.append('\nFAILURE REASONS\n' + '\n'.join(
                f'  {c:>3}  {r}' for r, c in reasons.most_common()))
        parts.append('\nNet P&L = live trades after estimated charges. Sim P&L = dry-run (Friday) '
                     'simulation.\n"*" = some entered trades that period have no recorded fill '
                     'prices and are left out of the money.')
        text = '\n'.join(parts)
    print(text)
    if args.out:
        out = Path(args.out).expanduser()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
