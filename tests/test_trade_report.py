import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import trade_report


def order(side, qty, reason, price=None):
    return {'side': side, 'filled_quantity': qty, 'reason': reason, 'fill_price': price}


SIGNAL = {'trigger_range': [140, 148], 'buy_above': None, 'targets': [158, 170, 188],
          'stoploss': 130, 'message_date': '2026-12-10T06:49:02+00:00'}


class ClassifyTests(unittest.TestCase):
    def test_outcomes(self):
        c = trade_report.classify
        self.assertEqual(c('FB-20261210-0001', 'CLOSED', {'orders': [
            order(1, 60, 'buy-above crossed'), order(-1, 30, 'target_1 crossed'),
            order(-1, 30, 'stoploss_100 crossed')]})['result'], 't1')
        self.assertEqual(c('FB-20261210-0002', 'CLOSED', {'orders': [
            order(1, 60, 'x'), order(-1, 0, 'target_1 crossed'),
            order(-1, 60, 'stoploss_90 crossed')]})['result'], 'sl')
        self.assertEqual(c('FB-20261210-0003', 'CLOSED', {'orders': [
            order(1, 60, 'x'), order(-1, 60, 'Telegram manual exit')]})['result'], 'manual')
        self.assertEqual(c('FB-20261210-0004', 'CLOSED', {})['result'], 'no_entry')

    def test_money_uses_fill_prices_and_charges(self):
        row = trade_report.classify('FB-20261210-0001', 'CLOSED', {'mode': 'LIVE', 'orders': [
            order(1, 100, 'buying range eligible ask', 100), order(-1, 50, 'target_1 crossed', 110),
            order(-1, 50, 'stoploss_100 crossed', 100)]})
        self.assertEqual((row['gross'], row['points']), (500, 5))
        self.assertAlmostEqual(row['net'], 500 - row['charges'])
        self.assertTrue(85 < row['charges'] < 100)  # 3 orders x Rs 20 brokerage + taxes
        legacy = trade_report.classify('FB-20261210-0002', 'CLOSED', {'orders': [
            order(1, 100, 'x'), order(-1, 100, 'stoploss_90 crossed')]})
        self.assertIsNone(legacy['net'])

    def test_missed_reasons(self):
        row = trade_report.classify('FB-20261211-0001', 'RECONCILIATION_REQUIRED', {
            'error': "Fyers rejected order: {'code': -99, 'message': 'RED:Margin Shortfall:INR 1,709.65 Avail'}"})
        self.assertEqual(row['reason'], 'Fyers rejected: margin short by Rs 1,709.65')
        self.assertTrue(row['dry_run'])  # Friday without a recorded mode
        self.assertIn('needs Rs 23,660', trade_report.classify('FB-20261210-0005', 'SKIPPED_SIZING', {
            'entry_sizing': {'entry_price': 364, 'lot_size': 65, 'available_funds': '1000'}})['reason'])
        self.assertIn('lowest seen 150', trade_report.classify('FB-20261210-0006', 'CLOSED', {
            'signal': SIGNAL, 'price_low': 150, 'price_high': 170})['reason'])
        self.assertIn('first target', trade_report.classify('FB-20261210-0007', 'CLOSED', {
            'entry_stop_reason': 'first target reached before entry completed'})['reason'])


class ReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.journal = Path(tmp.name) / 'j.sqlite3'
        rows = [
            ('FB-20261210-0001', 'CLOSED', {'mode': 'LIVE', 'instrument': 'NIFTY 25750 CE', 'signal': SIGNAL,
                                            'orders': [order(1, 10, 'buying range eligible ask', 146),
                                                       order(-1, 10, 'target_1 crossed', 160)]}),
            ('FB-20261210-0002', 'SKIPPED_SIZING', {'instrument': 'SENSEX 84600 PE'}),
            ('FB-20261209-0001', 'CLOSED', {'instrument': 'SENSEX 84900 CE',
                                            'orders': [order(1, 10, 'x'), order(-1, 10, 'stoploss_1 crossed')]}),
        ]
        with closing(sqlite3.connect(self.journal)) as db:
            db.execute('CREATE TABLE trades (trade_id TEXT, status TEXT, payload TEXT, updated_at TEXT)')
            db.executemany("INSERT INTO trades VALUES (?,?,?,'')", [(t, s, json.dumps(p)) for t, s, p in rows])
            db.commit()

    def test_summary_has_money_and_flags_unpriced(self):
        trades = trade_report.load_trades(str(self.journal))
        [row] = trade_report.summarise(trades, 'month')
        self.assertEqual(row[:9], ['2026-12 Dec', '3', '2', '0', '1', '1', '1', '0', '50%'])
        self.assertEqual(row[9], '89*')  # 140 gross - ~51 charges; one entry unpriced
        self.assertEqual(row[10], '-')

    def test_eod_report_details_each_call(self):
        text = trade_report.eod_report(trade_report.load_trades(str(self.journal)), dt.date(2026, 12, 10))
        self.assertIn('Calls received: 2 | Entered: 1 | Missed: 1', text)
        self.assertIn('Call (12:19 IST, FB-20261210-0001, LIVE): range 140-148 | T 158/170/188 | SL 130', text)
        self.assertIn('Exit: 10 qty @ 160.00 - target 1', text)
        self.assertIn('Points: +14.00 | Gross: Rs 140', text)
        self.assertIn('Missed (failed)', text)
        self.assertIn('Suggestion:', text)


if __name__ == '__main__':
    unittest.main()
