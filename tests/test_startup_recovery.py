"""Startup containment uses synthetic broker state and isolated journals only."""
import json
import os
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from trade_lifecycle import TradeRegistry
from startup_recovery import AccountLock, RecoveryRequired, startup_session
from trading_test_clock import use_monday


def flat_client():
    client = Mock(spec=['get_profile', 'orderbook', 'tradebook', 'positions'])
    client.get_profile.return_value = {'s': 'ok', 'data': {'fy_id': 'TEST123'}}
    client.orderbook.return_value = {'s': 'ok', 'orderBook': []}
    client.tradebook.return_value = {'s': 'ok', 'tradeBook': []}
    client.positions.return_value = {'s': 'ok', 'netPositions': []}
    return client


class StartupRecoveryTests(unittest.TestCase):
    def setUp(self):
        use_monday(self)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.registry = TradeRegistry(self.root / 'journal.sqlite3')
        self.client = flat_client()

    def session(self, **kwargs):
        return startup_session(self.client, self.registry, lock_directory=self.root / 'locks', **kwargs)

    def test_clean_flat_boot_is_repeatable_and_lock_held_until_exit(self):
        for _ in range(2):
            with self.session() as permit:
                self.assertTrue(permit.active)
                with self.assertRaises(RecoveryRequired):
                    with AccountLock('TEST123', self.root / 'locks'):
                        self.fail('second owner admitted')
            self.assertFalse(permit.active)
        with self.registry._connection() as db:
            rows = db.execute('SELECT outcome FROM startup_recovery_v1').fetchall()
        self.assertEqual(rows, [('READY',), ('READY',)])

    def test_mock_startup_does_not_touch_live_journal(self):
        import live_trader
        live_path = self.root / 'live.sqlite3'
        mock_path = self.root / 'mock.sqlite3'
        with (patch.dict(os.environ, {'TRADE_REGISTRY_PATH': str(live_path),
                                    'MOCK_TRADE_REGISTRY_PATH': str(mock_path)}),
              patch.object(sys, 'argv', ['live_trader.py', '--mock-market']),
              patch.object(live_trader, '_run_engine') as engine,
              patch.object(live_trader, 'authenticated_client') as authenticate):
            live_trader.main()
        self.assertFalse(live_path.exists())
        self.assertTrue(mock_path.exists())
        self.assertEqual(engine.call_args.args[1].path, str(mock_path))
        authenticate.assert_not_called()

    def test_read_only_report_preserves_legacy_evidence_and_missing_path(self):
        from journal_report import report
        import sqlite3
        trade_id = self.registry.create({'instrument': 'FAKE'})
        before = Path(self.registry.path).read_bytes()
        rows = report(self.registry.path)['trades']
        self.assertEqual(rows[0]['trade_id'], trade_id)
        self.assertIsNone(rows[0]['remaining_quantity'])
        self.assertEqual(Path(self.registry.path).read_bytes(), before)
        missing = self.root / 'missing.sqlite3'
        with self.assertRaises(sqlite3.OperationalError):
            report(missing)
        self.assertFalse(missing.exists())

    def test_pending_partial_and_foreign_orders_refuse_startup(self):
        for status, filled in ((4, 0), (6, 0), (6, 20)):
            with self.subTest(status=status, filled=filled):
                self.client.orderbook.return_value['orderBook'] = [
                    {'id': 'FOREIGN', 'status': status, 'qty': 100, 'filledQty': filled}]
                with self.assertRaisesRegex(RecoveryRequired, 'OPEN_ORDERS'):
                    with self.session():
                        self.fail('pending order admitted')

    def test_long_short_and_manual_positions_refuse_without_adoption(self):
        for quantity in (20, -20):
            self.client.positions.return_value['netPositions'] = [{'symbol': 'NSE:FAKE', 'netQty': quantity}]
            with self.assertRaisesRegex(RecoveryRequired, 'OPEN_POSITIONS'):
                with self.session():
                    self.fail('foreign exposure admitted')

    def test_failed_missing_or_malformed_broker_reads_never_mean_flat(self):
        for method, key in (('orderbook', 'orderBook'), ('tradebook', 'tradeBook'), ('positions', 'netPositions')):
            for response in ({'s': 'error', 'message': 'PRIVATE'}, {'s': 'ok'}, {'s': 'ok', key: [None]}):
                with self.subTest(method=method, response=response):
                    client = flat_client()
                    getattr(client, method).return_value = response
                    with self.assertRaises(RecoveryRequired) as caught:
                        with startup_session(client, self.registry, lock_directory=self.root/'locks'):
                            self.fail('malformed response admitted')
                    self.assertNotIn('PRIVATE', str(caught.exception))
        self.client.positions.side_effect = TimeoutError('PRIVATE')
        with self.assertRaisesRegex(RecoveryRequired, 'BROKER_READ_FAILED'):
            with self.session():
                self.fail('unavailable broker admitted')

    def test_malformed_quantities_and_unknown_status_block(self):
        for value in (None, True, 0.1, float('nan'), '0'):
            self.client.positions.return_value['netPositions'] = [{'symbol': 'NSE:FAKE', 'netQty': value}]
            with self.assertRaises(RecoveryRequired):
                with self.session():
                    self.fail('malformed quantity admitted')
        self.client.positions.return_value['netPositions'] = []
        self.client.orderbook.return_value['orderBook'] = [{'id': 'O1', 'status': 999, 'qty': 100, 'filledQty': 0}]
        with self.assertRaises(RecoveryRequired):
            with self.session():
                self.fail('unknown status admitted')

    def test_terminal_orders_and_closed_positions_do_not_block_clean_account(self):
        self.client.orderbook.return_value['orderBook'] = [
            {'id': 'O1', 'status': 2, 'qty': 100, 'filledQty': 100},
            {'id': 'O2', 'status': 1, 'qty': 100, 'filledQty': 20}]
        self.client.positions.return_value['netPositions'] = [{'symbol': 'NSE:FAKE', 'netQty': 0}]
        with self.session():
            pass

    def test_legacy_unresolved_rows_are_preserved_and_do_not_block_broker_flatness(self):
        trade_id = self.registry.create({'instrument': 'FAKE'})
        self.registry.update(trade_id, 'RECONCILIATION_REQUIRED', remaining_quantity=20)
        before = self.registry.get(trade_id)
        for _ in range(2):
            with self.session():
                pass
        self.assertEqual(self.registry.get(trade_id), before)
        self.assertEqual(self.registry.unresolved_trade_ids('TEST123'), [trade_id])

    def test_operator_reconciliation_preserves_rows_and_is_account_and_snapshot_bound(self):
        trade_id = self.registry.create({})
        before = self.registry.get(trade_id)
        with self.session(reconciliation_note='Operator verified legacy trades flat'):
            pass
        self.assertEqual(self.registry.get(trade_id), before)
        with self.session():
            pass
        self.client.get_profile.return_value['data']['fy_id'] = 'OTHER123'
        self.assertEqual(self.registry.unresolved_trade_ids('OTHER123'), [trade_id])
        self.client.get_profile.return_value['data']['fy_id'] = 'TEST123'
        self.registry.update(trade_id, 'ACTIVE', remaining_quantity=20)
        self.assertEqual(self.registry.unresolved_trade_ids('TEST123'), [trade_id])

    def test_operator_confirmation_cannot_override_broker_exposure(self):
        trade_id = self.registry.create({})
        self.client.positions.return_value['netPositions'] = [{'symbol': 'FAKE', 'netQty': 20}]
        with self.assertRaisesRegex(RecoveryRequired, 'OPEN_POSITIONS'):
            with self.session(reconciliation_note='Operator confirmed'):
                pass
        self.assertEqual(self.registry.unresolved_trade_ids(), [trade_id])

    def test_reconciliation_cli_authenticates_and_acknowledges_without_execution(self):
        import reconcile_journal
        self.registry.create({})
        with (patch.dict(os.environ, {'TRADE_REGISTRY_PATH': self.registry.path}),
              patch.object(sys, 'argv', ['reconcile_journal.py', '--confirm-flat', '--note', 'Reviewed']),
              patch.object(reconcile_journal, 'authenticated_client', return_value=self.client),
              patch('startup_recovery.Path.home', return_value=self.root),
              redirect_stdout(StringIO())):
            reconcile_journal.main()
        with self.session():
            pass

    def test_closed_label_with_exposure_or_nonterminal_order_stays_unresolved_in_journal(self):
        trade_id = self.registry.create({})
        for fields in ({'remaining_quantity': 20, 'orders': []},
                       {'remaining_quantity': 0, 'orders': [{'status': 'PENDING'}]}):
            self.registry.update(trade_id, 'CLOSED', **fields)
            self.assertEqual(self.registry.unresolved_trade_ids('TEST123'), [trade_id])
            with self.session():
                pass

    def test_record_failure_prevents_readiness_and_releases_lock(self):
        self.registry.record_startup = Mock(side_effect=OSError('PRIVATE'))
        with self.assertRaisesRegex(RecoveryRequired, 'RECOVERY_STORE_FAILED'):
            with self.session():
                self.fail('unrecorded readiness admitted')
        with AccountLock('TEST123', self.root/'locks'):
            pass

    def test_profile_without_exact_account_identity_blocks(self):
        for response in ({'s': 'error'}, {'s': 'ok', 'data': {}}, {'s': 'ok', 'data': {'fy_id': '*MASKED*'}}):
            self.client.get_profile.return_value = response
            with self.assertRaises(RecoveryRequired):
                with self.session():
                    self.fail('unknown identity admitted')

    def test_os_lock_excludes_another_process_and_releases_after_process_death(self):
        script = (
            'from startup_recovery import AccountLock\n'
            'from pathlib import Path\n'
            'import sys,time\n'
            'with AccountLock("TEST123", Path(sys.argv[1])):\n'
            ' print("LOCKED", flush=True)\n'
            ' time.sleep(30)\n'
        )
        child = subprocess.Popen([sys.executable, '-B', '-c', script, str(self.root/'locks')],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                 cwd=str(Path(__file__).resolve().parents[1]))
        try:
            self.assertEqual(child.stdout.readline().strip(), 'LOCKED')
            with self.assertRaises(RecoveryRequired):
                with AccountLock('TEST123', self.root/'locks'):
                    self.fail('second process admitted')
        finally:
            child.kill()
            child.communicate(timeout=10)
        with AccountLock('TEST123', self.root/'locks'):
            pass

    def test_integrated_cli_starts_with_open_positions_and_leaves_them_unmanaged(self):
        import live_trader
        self.client.positions.return_value['netPositions'] = [{'symbol': 'NSE:FAKE', 'netQty': 20}]
        with (patch.dict(os.environ, {'TRADE_REGISTRY_PATH': str(self.root/'journal.sqlite3')}),
              patch.object(sys, 'argv', ['live_trader.py', '--telegram-chat', 'fake']),
              patch.object(live_trader, 'authenticated_client', return_value=self.client),
              patch('startup_recovery.Path.home', return_value=self.root),
              patch.object(live_trader, '_run_engine') as engine,
              redirect_stdout(StringIO()) as output):
            live_trader.main()
        engine.assert_called_once()
        self.assertIn('1 existing open position(s) ignored', output.getvalue())
        self.assertIn('Startup reconciliation passed', output.getvalue())
        # Ignoring is read-only: no order, cancel, or exit was sent for it.
        self.assertTrue({call[0] for call in self.client.mock_calls} <=
                        {'get_profile', 'orderbook', 'tradebook', 'positions'})
        with TradeRegistry(self.root/'journal.sqlite3')._connection() as db:
            rows = db.execute('SELECT outcome, reason FROM startup_recovery_v1').fetchall()
        self.assertEqual(rows, [('READY', 'OPEN_POSITIONS_IGNORED')])

    def test_integrated_cli_still_refuses_pending_orders_before_listener_and_execution(self):
        import live_trader
        self.client.positions.return_value['netPositions'] = [{'symbol': 'NSE:FAKE', 'netQty': 20}]
        self.client.orderbook.return_value['orderBook'] = [
            {'id': 'FOREIGN', 'status': 6, 'qty': 100, 'filledQty': 0}]
        with (patch.dict(os.environ, {'TRADE_REGISTRY_PATH': str(self.root/'journal.sqlite3')}),
              patch.object(sys, 'argv', ['live_trader.py', '--telegram-chat', 'fake']),
              patch.object(live_trader, 'authenticated_client', return_value=self.client),
              patch('startup_recovery.Path.home', return_value=self.root),
              patch.object(live_trader, 'Thread') as worker,
              patch.object(live_trader, 'run_trade') as run,
              redirect_stdout(StringIO()) as output):
            with self.assertRaises(SystemExit) as stopped:
                live_trader.main()
            self.assertEqual(stopped.exception.code, 2)
        worker.assert_not_called()
        run.assert_not_called()
        self.assertIn('OPEN_ORDERS', output.getvalue())

    def test_allow_open_positions_admits_exposure_but_never_reconciles_it_as_flat(self):
        trade_id = self.registry.create({})
        self.client.positions.return_value['netPositions'] = [
            {'symbol': 'NSE:A', 'netQty': 20}, {'symbol': 'NSE:B', 'netQty': -10}, {'symbol': 'NSE:C', 'netQty': 0}]
        with self.session(allow_open_positions=True, reconciliation_note='Operator confirmed') as permit:
            self.assertTrue(permit.active)
            self.assertEqual(permit.ignored_open_positions, 2)
        # Exposure exists, so legacy records are not acknowledged as flat.
        self.assertEqual(self.registry.unresolved_trade_ids(), [trade_id])
        with self.registry._connection() as db:
            outcome, reason, observations = db.execute(
                'SELECT outcome, reason, observations FROM startup_recovery_v1').fetchone()
        self.assertEqual((outcome, reason), ('READY', 'OPEN_POSITIONS_IGNORED'))
        self.assertEqual(json.loads(observations)['ignored_open_positions'], 2)

    def test_allow_open_positions_on_a_flat_account_is_a_normal_flat_start(self):
        with self.session(allow_open_positions=True) as permit:
            self.assertEqual(permit.ignored_open_positions, 0)
        with self.registry._connection() as db:
            self.assertEqual(db.execute('SELECT reason FROM startup_recovery_v1').fetchone(), ('FLAT_CONFIRMED',))

    def test_integrated_cli_holds_lock_during_engine_and_releases_on_failure(self):
        import live_trader
        def engine(*args):
            with self.assertRaises(RecoveryRequired):
                with AccountLock('TEST123', self.root/'.fyers'/'execution-locks'):
                    self.fail('owner missing during execution')
            raise RuntimeError('synthetic engine failure')
        with (patch.dict(os.environ, {'TRADE_REGISTRY_PATH': str(self.root/'journal.sqlite3')}),
              patch.object(sys, 'argv', ['live_trader.py']),
              patch.object(live_trader, 'authenticated_client', return_value=self.client),
              patch('startup_recovery.Path.home', return_value=self.root),
              patch.object(live_trader, '_run_engine', side_effect=engine)):
            with self.assertRaisesRegex(RuntimeError, 'synthetic engine'):
                live_trader.main()
        with AccountLock('TEST123', self.root/'.fyers'/'execution-locks'):
            pass

    def test_standalone_cli_refuses_before_resolution_or_orders(self):
        import trading
        signal = self.root/'signal.txt'
        signal.write_text('NIFTY 25000 CE\nBUY ABOVE - 101\nTARGET - 110, 120, 130\nSL - 90')
        self.client.orderbook.return_value['orderBook'] = [{'id': 'O1', 'status': 6, 'qty': 100, 'filledQty': 20}]
        with (patch.dict(os.environ, {'TRADE_REGISTRY_PATH': str(self.root/'journal.sqlite3')}),
              patch.object(sys, 'argv', ['trading.py', str(signal)]),
              patch.object(trading, 'authenticated_credentials', return_value=('fake', 'fake')),
              patch.object(trading, 'authenticated_client', return_value=self.client),
              patch('startup_recovery.Path.home', return_value=self.root),
              patch.object(trading, '_run_standalone') as run,
              redirect_stdout(StringIO()) as output):
            with self.assertRaises(SystemExit) as stopped:
                trading.main()
            self.assertEqual(stopped.exception.code, 2)
        run.assert_not_called()
        self.assertIn('OPEN_ORDERS', output.getvalue())

    def test_standalone_cli_holds_same_account_lock(self):
        import trading
        signal = self.root/'signal.txt'
        signal.write_text('NIFTY 25000 CE\nBUY ABOVE - 101\nTARGET - 110, 120, 130\nSL - 90')
        def run(*args):
            with self.assertRaises(RecoveryRequired):
                with AccountLock('TEST123', self.root/'.fyers'/'execution-locks'):
                    self.fail('standalone missing ownership')
        with (patch.dict(os.environ, {'TRADE_REGISTRY_PATH': str(self.root/'journal.sqlite3')}),
              patch.object(sys, 'argv', ['trading.py', str(signal)]),
              patch.object(trading, 'authenticated_credentials', return_value=('fake', 'fake')),
              patch.object(trading, 'authenticated_client', return_value=self.client),
              patch('startup_recovery.Path.home', return_value=self.root),
              patch.object(trading, '_run_standalone', side_effect=run) as execute):
            trading.main()
        execute.assert_called_once()


if __name__ == '__main__':
    unittest.main()
