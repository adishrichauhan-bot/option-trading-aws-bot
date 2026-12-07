"""Multi-tenant executors: tenant isolation, identity, signal bus fan-out, staleness."""
from argparse import Namespace
from contextlib import nullcontext, redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from io import StringIO
import json
import os
from pathlib import Path
from queue import Queue
import sys
import tempfile
from threading import Event, Thread
import time
import unittest
from unittest.mock import Mock, patch

import auth
import live_trader
import position_sizing
import signal_ingest
import tenant_config
import trading
from signal_bus import SignalBus, SignalBusError, decode, encode
from telegram_trade_listener import TradeCallMessage
from trade_lifecycle import TradeCommand, TradeRegistry


def call(message_id=11, instrument="NIFTY 25000 CE", message_date=None, chat_id=-100):
    return TradeCallMessage(
        instrument_name=instrument, trigger_range=(100.0, 101.5), targets=(110.0, 120.0, 130.0),
        stoploss=95.0, raw_text=instrument, message_id=message_id, chat_id=chat_id,
        message_date=message_date, source_message_ids=(message_id - 1, message_id),
    )


def iso_ago(seconds: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(seconds=seconds)).isoformat()


class TempDirTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tenants = self.root / "tenants"
        self.tenants.mkdir()
        self.default_env = self.root / "default.env"
        self.default_env.write_text(
            "client_id=DEFAULT-100\nsecret_key=default-secret\npin=1111\n"
            "FYERS_ACCESS_TOKEN=default-token\nTELEGRAM_CHAT=calls\nFYERS_TRAILING_PERCENT=9\n",
            encoding="utf-8",
        )

    def write_tenant(self, tenant_id="acct-b", **overrides):
        values = {"FYERS_EXPECTED_ACCOUNT_ID": "yb123", "client_id": "TENANTB-100",
                  "secret_key": "tenant-secret", "redirect_uri": "https://example.invalid/cb"}
        values.update(overrides)
        lines = [f"{key}={value}" for key, value in values.items() if value is not None]
        (self.tenants / f"{tenant_id}.env").write_text("\n".join(lines) + "\n", encoding="utf-8")


class TenantConfigTests(TempDirTestCase):
    def activate(self, environ, tenant_id="acct-b"):
        return tenant_config.activate_tenant(tenant_id, directory=self.tenants,
                                             default_env=self.default_env, environ=environ)

    def test_default_env_and_account_keys_never_leak_into_a_tenant(self):
        self.write_tenant()
        # Simulate trading.py having loaded the default .env, plus a stale export.
        environ = {"client_id": "DEFAULT-100", "pin": "1111", "FYERS_ACCESS_TOKEN": "default-token",
                   "TELEGRAM_CHAT": "calls", "FYERS_TRAILING_PERCENT": "9", "refresh_token": "default-r",
                   "FYERS_MAX_QUANTITY": "500", "PATH": "keep"}
        tenant = self.activate(environ)
        self.assertEqual(environ["client_id"], "TENANTB-100")
        for leaked in ("pin", "FYERS_ACCESS_TOKEN", "TELEGRAM_CHAT", "FYERS_TRAILING_PERCENT",
                       "refresh_token", "FYERS_MAX_QUANTITY"):
            self.assertNotIn(leaked, environ, leaked)
        self.assertEqual(environ["PATH"], "keep")
        self.assertEqual(environ["PYTHON_DOTENV_DISABLED"], "1")
        self.assertEqual(environ["TENANT_ID"], "acct-b")
        self.assertEqual(environ["FYERS_EXPECTED_ACCOUNT_ID"], "YB123")
        self.assertEqual(tenant.expected_account_id, "YB123")

    def test_tenant_gets_private_token_and_journal_paths_and_order_tag(self):
        self.write_tenant()
        environ = {}
        tenant = self.activate(environ)
        self.assertIn(str(Path("tenants") / "acct-b"), environ["token_file"])
        self.assertTrue(environ["TRADE_REGISTRY_PATH"].endswith("trade_lifecycle.sqlite3"))
        self.assertNotEqual(Path(environ["token_file"]).resolve(),
                            Path(os.path.expanduser("~/.fyers/token.json")).resolve())
        self.assertEqual(tenant.order_tag, "mvpacctb")
        self.assertEqual(environ["FYERS_ORDER_TAG"], "mvpacctb")
        self.assertEqual((environ["grant_type"], environ["response_type"], environ["state"]),
                         ("authorization_code", "code", "acct-b"))

    def test_tenant_cannot_point_at_the_default_accounts_token_or_journal(self):
        for key, path in (("token_file", "~/.fyers/token.json"),
                          ("TRADE_REGISTRY_PATH", "~/.fyers/trade_lifecycle.sqlite3")):
            with self.subTest(key=key):
                self.write_tenant(**{key: path})
                with self.assertRaisesRegex(tenant_config.TenantConfigError, "default account"):
                    self.activate({})

    def test_missing_required_keys_refuse_without_printing_values(self):
        self.write_tenant(secret_key=None, FYERS_EXPECTED_ACCOUNT_ID=None)
        with self.assertRaises(tenant_config.TenantConfigError) as raised:
            self.activate({})
        self.assertIn("secret_key", str(raised.exception))
        self.assertIn("FYERS_EXPECTED_ACCOUNT_ID", str(raised.exception))
        self.assertNotIn("TENANTB-100", str(raised.exception))

    def test_missing_file_and_invalid_inputs_are_refused(self):
        with self.assertRaisesRegex(tenant_config.TenantConfigError, "not found"):
            self.activate({}, "nobody")
        for bad in ("", "../etc", "A B", "x" * 33):
            with self.subTest(tenant=bad), self.assertRaises(tenant_config.TenantConfigError):
                tenant_config.validate_tenant_id(bad)
        self.write_tenant(FYERS_ORDER_TAG="bad-tag")
        with self.assertRaisesRegex(tenant_config.TenantConfigError, "FYERS_ORDER_TAG"):
            self.activate({})
        self.write_tenant(TENANT_ENABLED="maybe")
        with self.assertRaisesRegex(tenant_config.TenantConfigError, "TENANT_ENABLED"):
            self.activate({})
        self.write_tenant(FYERS_EXPECTED_ACCOUNT_ID="ab-12")
        with self.assertRaisesRegex(tenant_config.TenantConfigError, "alphanumeric"):
            self.activate({})

    def test_flags_and_tenant_argument_extraction(self):
        self.write_tenant(TENANT_ENABLED="false", TENANT_FORCE_DRY_RUN="yes")
        tenant = self.activate({})
        self.assertFalse(tenant.enabled)
        self.assertTrue(tenant.force_dry_run)
        self.assertEqual(tenant_config.extract_tenant_arg(["--tenant", "b", "--x"]), "b")
        self.assertEqual(tenant_config.extract_tenant_arg(["--tenant=c"]), "c")
        self.assertIsNone(tenant_config.extract_tenant_arg(["--telegram-chat", "x"]))


class AccountIdentityTests(unittest.TestCase):
    def setUp(self):
        environment = patch.dict("os.environ", {"client_id": "app", "secret_key": "s", "pin": "1"}, clear=True)
        environment.start()
        self.addCleanup(environment.stop)

    @staticmethod
    def profile(fy_id):
        client = Mock()
        client.get_profile.return_value = {"s": "ok", "data": {"fy_id": fy_id}}
        return client

    def test_default_account_makes_no_identity_request(self):
        with (patch.object(auth, "read_tokens", return_value={"access_token": "t"}),
              patch.object(auth, "access_token_works", return_value=True),
              patch.object(auth, "build_client") as build):
            self.assertEqual(auth.trading_credentials(), ("app", "t"))
        build.assert_not_called()

    def test_matching_account_is_accepted_case_insensitively(self):
        with (patch.dict("os.environ", {"FYERS_EXPECTED_ACCOUNT_ID": "YB123"}),
              patch.object(auth, "read_tokens", return_value={"access_token": "t"}),
              patch.object(auth, "access_token_works", return_value=True),
              patch.object(auth, "build_client", return_value=self.profile("yb123"))):
            self.assertEqual(auth.trading_credentials(), ("app", "t"))

    def test_token_for_another_account_is_refused_without_ids_in_message(self):
        with (patch.dict("os.environ", {"FYERS_EXPECTED_ACCOUNT_ID": "YB123"}),
              patch.object(auth, "read_tokens", return_value={"access_token": "t"}),
              patch.object(auth, "access_token_works", return_value=True),
              patch.object(auth, "build_client", return_value=self.profile("FA99999"))):
            with self.assertRaises(trading.TradingAuthenticationError) as raised:
                trading.authenticated_credentials()
        self.assertIn("different account", str(raised.exception))
        self.assertNotIn("FA99999", str(raised.exception))
        self.assertNotIn("YB123", str(raised.exception))

    def test_refreshed_token_for_another_account_is_never_cached(self):
        with (patch.dict("os.environ", {"FYERS_EXPECTED_ACCOUNT_ID": "YB123"}),
              patch.object(auth, "read_tokens", return_value={"access_token": "old", "refresh_token": "r"}),
              patch.object(auth, "access_token_works", side_effect=[False, True]),
              patch.object(auth, "refresh_access_token", return_value={"access_token": "new", "refresh_token": "r"}),
              patch.object(auth, "build_client", return_value=self.profile("FA99999")),
              patch.object(auth, "write_tokens") as write):
            with self.assertRaisesRegex(auth.FyersAuthenticationError, "different account"):
                auth.trading_credentials()
        write.assert_not_called()

    def test_unreadable_profile_is_refused(self):
        client = Mock()
        client.get_profile.side_effect = OSError("down")
        with (patch.dict("os.environ", {"FYERS_EXPECTED_ACCOUNT_ID": "YB123"}),
              patch.object(auth, "build_client", return_value=client)):
            with self.assertRaisesRegex(auth.FyersAuthenticationError, "identity unknown"):
                auth.ensure_expected_account("app", "t")
        with patch.dict("os.environ", {"FYERS_EXPECTED_ACCOUNT_ID": "YB123"}):
            with self.assertRaisesRegex(auth.FyersAuthenticationError, "identity unknown"):
                auth.ensure_expected_account("app", "t", {"s": "ok", "data": {}})


class PerTenantRiskAndTagTests(unittest.TestCase):
    def test_sizing_fraction_parameter_and_validation(self):
        self.assertEqual(position_sizing.calculate_quantity(10000, 100, 10), 50)
        self.assertEqual(position_sizing.calculate_quantity(10000, 100, 10, fraction="0.95"), 90)
        self.assertEqual(position_sizing.calculate_quantity(10000, 100, 10, fraction=1), 100)
        for bad in ("0", "1.01", "-0.5", "abc"):
            with self.subTest(fraction=bad), self.assertRaises(position_sizing.SizingError):
                position_sizing.calculate_quantity(10000, 100, 10, fraction=bad)

    def test_funds_sizer_reads_tenant_fraction(self):
        client = Mock()
        client.funds.return_value = {"s": "ok", "fund_limit": [
            {"title": "Available Balance", "equityAmount": 10000}]}
        spec = position_sizing.ContractSpec("NSE:TEST", 10)
        with patch.dict("os.environ", {"FYERS_SIZING_FRACTION": "0.25"}):
            sizer = position_sizing.FundsSizer(client, spec)
            with redirect_stdout(StringIO()):
                self.assertEqual(sizer(100), 20)
        self.assertEqual(sizer.fraction, Decimal("0.25"))
        self.assertEqual(sizer.last_result["sizing_fraction"], "0.25")
        with patch.dict("os.environ", {"FYERS_SIZING_FRACTION": "2"}):
            with self.assertRaises(position_sizing.SizingError):
                position_sizing.FundsSizer(client, spec)

    def test_orders_carry_the_tenant_tag(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(trading.FyersOrderExecutor(None).market_order("S", 10, 1, "x")["order"]["orderTag"],
                             "mvpTrader")
            with patch.dict("os.environ", {"FYERS_ORDER_TAG": "mvpacctb"}):
                executor = trading.FyersOrderExecutor(None)
                self.assertEqual(executor.limit_order("S", 10, 1, 5.0, "x")["order"]["orderTag"], "mvpacctb")
        with patch.dict("os.environ", {"FYERS_ORDER_TAG": "has space"}):
            with self.assertRaisesRegex(ValueError, "FYERS_ORDER_TAG"):
                trading.FyersOrderExecutor(None)


class SignalBusTests(TempDirTestCase):
    def setUp(self):
        super().setUp()
        self.bus = SignalBus(self.root / "bus.sqlite3")

    def test_call_and_command_round_trip_with_exact_types(self):
        original = call(message_date=iso_ago(1))
        command = TradeCommand("MODIFY_SL", stoploss=97.5, targets=(1.0, 2.0, 3.0),
                               trigger_range=(1.0, 2.0), message_id=12, reply_to_message_id=11,
                               raw_text="SL 97.5")
        self.assertEqual(decode(*encode(original)), original)
        self.assertEqual(decode(*encode(command)), command)
        self.bus.publish(original)
        self.bus.publish(command)
        events = self.bus.read_after(0)
        self.assertEqual([event.event for event in events], [original, command])
        self.assertEqual([event.seq for event in events], [1, 2])
        self.assertIsInstance(events[0].event.targets, tuple)
        self.assertEqual(events[0].received_at.tzinfo, timezone.utc)

    def test_duplicate_deliveries_are_dropped_per_kind(self):
        self.assertEqual(self.bus.publish(call()), 1)
        self.assertIsNone(self.bus.publish(call()))  # Ingest restart / double delivery.
        command = TradeCommand("EXIT", message_id=20)
        self.assertIsNotNone(self.bus.publish(command))
        self.assertIsNone(self.bus.publish(command))
        # The same message ID as a different kind is a different event.
        self.assertIsNotNone(self.bus.publish(TradeCommand("CANCEL", message_id=11)))
        # Events without a message ID are never treated as duplicates.
        self.assertIsNotNone(self.bus.publish(TradeCommand("EXIT")))
        self.assertIsNotNone(self.bus.publish(TradeCommand("EXIT")))
        # AUTOINCREMENT may leave gaps after ignored duplicates; order is what matters.
        seqs = [event.seq for event in self.bus.read_after(0)]
        self.assertEqual(len(seqs), 5)
        self.assertEqual(seqs, sorted(seqs))
        self.assertEqual(self.bus.latest_seq(), seqs[-1])

    def test_every_tenant_reads_the_same_ordered_log_with_its_own_cursor(self):
        for message_id in (1, 2, 3):
            self.bus.publish(call(message_id=message_id + 10))
        other_process_view = SignalBus(self.bus.path)
        self.assertIsNone(self.bus.get_cursor("a"))
        self.bus.set_cursor("a", 3)
        other_process_view.set_cursor("b", 1)
        self.assertEqual(self.bus.get_cursor("a"), 3)
        self.assertEqual([e.seq for e in other_process_view.read_after(1)], [2, 3])
        self.assertEqual(self.bus.read_after(3), [])
        self.assertEqual(len(self.bus.read_after(0, limit=2)), 2)

    def test_heartbeat_and_invalid_payload(self):
        self.assertIsNone(self.bus.last_heartbeat())
        moment = datetime(2026, 12, 7, 4, 0, tzinfo=timezone.utc)
        self.bus.heartbeat(moment)
        self.assertEqual(self.bus.last_heartbeat(), moment)
        from contextlib import closing
        import sqlite3
        with closing(sqlite3.connect(self.bus.path)) as connection, connection:
            connection.execute("INSERT INTO signal_events (kind, payload, received_at) VALUES ('CALL', '{}', ?)",
                               (moment.isoformat(),))
        with self.assertRaises(SignalBusError):
            self.bus.read_after(0)

    def test_ingest_publisher_reports_duplicates(self):
        publish = signal_ingest.publisher(self.bus)
        with redirect_stdout(StringIO()) as output:
            publish(call())
            publish(call())
        self.assertIn("published seq=1", output.getvalue())
        self.assertIn("duplicate message 11", output.getvalue())

    def test_ingest_heartbeat_loop_stops(self):
        stop = Event()
        worker = Thread(target=signal_ingest.heartbeat_loop, args=(self.bus, stop, 0.01))
        worker.start()
        deadline = time.monotonic() + 5
        while self.bus.last_heartbeat() is None and time.monotonic() < deadline:
            time.sleep(0.01)
        stop.set()
        worker.join(timeout=5)
        self.assertFalse(worker.is_alive())
        self.assertIsNotNone(self.bus.last_heartbeat())


class StalenessTests(unittest.TestCase):
    def test_guard_is_disabled_without_positive_max_age(self):
        self.assertFalse(live_trader.is_stale(iso_ago(9999), None))
        self.assertFalse(live_trader.is_stale(None, 0))

    def test_age_boundaries_and_unknown_age(self):
        now = datetime(2026, 12, 7, 4, 0, tzinfo=timezone.utc)
        self.assertFalse(live_trader.is_stale((now - timedelta(seconds=60)).isoformat(), 60, now))
        self.assertTrue(live_trader.is_stale((now - timedelta(seconds=61)).isoformat(), 60, now))
        self.assertTrue(live_trader.is_stale(None, 60, now))
        self.assertTrue(live_trader.is_stale("not-a-date", 60, now))
        # A naive timestamp is interpreted as UTC.
        self.assertFalse(live_trader.is_stale("2026-12-07T03:59:30", 60, now))

    def test_queued_signal_is_still_a_string(self):
        queued = live_trader.QueuedSignal("NIFTY 1 CE", "2026-12-07T04:00:00+00:00")
        self.assertEqual(queued, "NIFTY 1 CE")
        self.assertEqual(queued.message_date, "2026-12-07T04:00:00+00:00")


class BusWorkerTests(TempDirTestCase):
    def test_worker_delivers_only_new_events_and_advances_cursor(self):
        bus = SignalBus(self.root / "bus.sqlite3")
        bus.publish(call(message_id=1))  # Before the tenant started: never delivered.
        calls, stop = Queue(), Event()
        worker = Thread(target=live_trader._bus_worker, args=(bus.path, "acct-b", calls, stop, 0.01))
        with redirect_stdout(StringIO()) as output:
            worker.start()
            deadline = time.monotonic() + 5
            while bus.get_cursor("acct-b") is None and time.monotonic() < deadline:
                time.sleep(0.01)
            bus.publish(call(message_id=2))
            bus.publish(TradeCommand("EXIT", message_id=3))
            first, second = calls.get(timeout=5), calls.get(timeout=5)
            stop.set()
            worker.join(timeout=5)
        self.assertEqual(first.message_id, 2)
        self.assertIsNotNone(first.message_date)  # Filled from the bus receive time.
        self.assertEqual(second, TradeCommand("EXIT", message_id=3))
        self.assertTrue(calls.empty())
        self.assertEqual(bus.get_cursor("acct-b"), 3)
        self.assertIn("heartbeat is missing or stale", output.getvalue())

    def test_worker_forwards_bus_failures_to_the_engine(self):
        calls = Queue()
        with patch("signal_bus.SignalBus", side_effect=SignalBusError("disk gone")):
            live_trader._bus_worker("ignored", "acct-b", calls, Event())
        self.assertIsInstance(calls.get_nowait(), SignalBusError)


class FakeBusThread:
    events = []

    def __init__(self, target, args, name, daemon):
        self.target, self.args, self.name = target, args, name

    def start(self):
        for event in type(self).events:
            self.args[2].put(event)
        self.args[2].put(KeyboardInterrupt())

    def join(self, timeout=None):
        pass


class BusEngineTests(TempDirTestCase):
    def args(self, **overrides):
        values = dict(signal_source="bus", signal_bus=str(self.root / "bus.sqlite3"),
                      signal_max_age_seconds=60.0, telegram_chat=None, telegram_session=None,
                      mock_market=True, signal_file=None)
        values.update(overrides)
        return Namespace(**values)

    def test_stale_call_is_journaled_and_skipped_fresh_call_trades(self):
        registry = TradeRegistry(self.root / "journal.sqlite3")
        FakeBusThread.events = [call(message_id=5, instrument="NIFTY 1 CE", message_date=iso_ago(300)),
                                call(message_id=6, instrument="NIFTY 2 CE", message_date=iso_ago(1))]
        with (patch.object(live_trader, "Thread", FakeBusThread),
              patch.object(live_trader, "run_trade", return_value=True) as run,
              redirect_stdout(StringIO()) as output):
            live_trader._run_engine(self.args(), registry)
        self.assertEqual(run.call_count, 1)
        self.assertIn("NIFTY 2 CE", run.call_args.args[1])
        self.assertIn("Skipping stale call NIFTY 1 CE", output.getvalue())
        stale_id = output.getvalue().split("Skipping stale call NIFTY 1 CE as ")[1].split(":")[0]
        status, payload = registry.get(stale_id)
        self.assertEqual(status, "SKIPPED_STALE")
        self.assertEqual(payload["remaining_quantity"], 0)
        # A stale skip is a resolved outcome, never a startup recovery item.
        self.assertNotIn(stale_id, registry.unresolved_trade_ids("acct"))

    def test_call_queued_behind_an_active_trade_expires_but_command_reentry_does_not(self):
        registry = TradeRegistry(self.root / "journal.sqlite3")
        FakeBusThread.events = [call(message_id=5, message_date=iso_ago(1))]

        def first_trade(args, signal_text, *, pending_signals, **kwargs):
            if run.call_count == 1:
                pending_signals.append(live_trader.QueuedSignal("QUEUED", iso_ago(300)))
                pending_signals.append("REENTRY FROM COMMAND")
            return True

        with (patch.object(live_trader, "Thread", FakeBusThread),
              patch.object(live_trader, "run_trade", side_effect=first_trade) as run,
              redirect_stdout(StringIO()) as output):
            live_trader._run_engine(self.args(), registry)
        traded = [c.args[1] for c in run.call_args_list]
        self.assertNotIn("QUEUED", traded)
        self.assertIn("REENTRY FROM COMMAND", traded)
        self.assertIn("went stale while a trade was active", output.getvalue())

    def test_bus_worker_is_started_with_this_tenant(self):
        started = []

        class Recorder(FakeBusThread):
            def __init__(self, target, args, name, daemon):
                super().__init__(target, args, name, daemon)
                started.append((target, args[0], args[1], name))

        FakeBusThread.events = []
        with (patch.dict("os.environ", {"TENANT_ID": "acct-b"}),
              patch.object(live_trader, "Thread", Recorder),
              redirect_stdout(StringIO())):
            live_trader._run_engine(self.args(), TradeRegistry(self.root / "journal.sqlite3"))
        self.assertEqual(started, [(live_trader._bus_worker, str(self.root / "bus.sqlite3"),
                                    "acct-b", "signal-bus-reader")])


class TenantStartupTests(TempDirTestCase):
    def run_main(self, argv, **patches):
        output = StringIO()
        environment = {"TENANTS_DIR": str(self.tenants), "DEFAULT_ENV_FILE": str(self.default_env)}
        with patch.dict("os.environ", environment), redirect_stdout(output):
            with (patch.object(live_trader, "authenticated_client", patches.get("client", Mock())),
                  patch.object(live_trader, "startup_session", return_value=nullcontext()),
                  patch.object(live_trader, "_run_engine", patches.get("engine", Mock())) as engine):
                try:
                    live_trader.main(argv)
                    code = None
                except SystemExit as exc:
                    code = exc.code
                environ = dict(os.environ)
        return code, output.getvalue(), engine, environ

    def test_tenant_executor_uses_bus_and_tenant_journal(self):
        self.write_tenant(TENANT_FORCE_DRY_RUN="true")
        engine = Mock()
        code, output, engine, environ = self.run_main(
            ["--tenant", "acct-b", "--signal-source", "bus", "--signal-bus", str(self.root / "b.sqlite3")],
            engine=engine)
        self.assertIsNone(code)
        args, registry = engine.call_args.args
        self.assertEqual(args.signal_source, "bus")
        self.assertEqual(args.signal_max_age_seconds, 60.0)
        self.assertEqual(Path(registry.path), Path(environ["TRADE_REGISTRY_PATH"]))
        self.assertIn(str(Path("tenants") / "acct-b"), registry.path)
        self.assertIn("FORCED DRY RUN", output)
        self.assertNotIn("pin", environ)  # From the default .env; removed for the tenant.

    def test_disabled_or_misconfigured_tenant_refuses_before_broker_access(self):
        self.write_tenant(TENANT_ENABLED="false")
        client = Mock()
        code, output, engine, _ = self.run_main(["--tenant", "acct-b"], client=client)
        self.assertEqual(code, 2)
        self.assertIn("disabled", output)
        client.assert_not_called()
        engine.assert_not_called()
        code, output, engine, _ = self.run_main(["--tenant", "missing"], client=client)
        self.assertEqual(code, 2)
        self.assertIn("Trading NOT READY", output)
        client.assert_not_called()

    def test_direct_telegram_mode_keeps_staleness_guard_off(self):
        environment = {"TRADE_REGISTRY_PATH": str(self.root / "default.sqlite3")}
        with (patch.dict("os.environ", environment),
              patch.object(live_trader, "authenticated_client", Mock()),
              patch.object(live_trader, "startup_session", return_value=nullcontext()),
              patch.object(live_trader, "_run_engine") as engine):
            live_trader.main(["--telegram-chat", "calls"])
        args = engine.call_args.args[0]
        self.assertEqual(args.signal_source, "telegram")
        self.assertIsNone(args.signal_max_age_seconds)

    def test_signal_file_cannot_be_combined_with_bus(self):
        with redirect_stdout(StringIO()), patch("sys.stderr", StringIO()):
            with self.assertRaises(SystemExit) as stopped:
                live_trader.main(["--signal-source", "bus", "--signal-file", "x.txt", "--mock-market"])
        self.assertEqual(stopped.exception.code, 2)


class TenantReconcileTests(TempDirTestCase):
    def test_reconcile_uses_the_tenant_journal_and_identity(self):
        import reconcile_journal

        self.write_tenant()
        seen = {}

        def session(client, registry, reconciliation_note):
            seen.update(path=registry.path, note=reconciliation_note,
                        expected=os.environ.get("FYERS_EXPECTED_ACCOUNT_ID"))
            return nullcontext()

        environment = {"TENANTS_DIR": str(self.tenants), "DEFAULT_ENV_FILE": str(self.default_env)}
        with (patch.dict("os.environ", environment),
              patch.object(sys, "argv", ["reconcile_journal.py", "--confirm-flat", "--note", "ok",
                                         "--tenant", "acct-b"]),
              patch.object(reconcile_journal, "authenticated_client", return_value=Mock()),
              patch.object(reconcile_journal, "startup_session", side_effect=session),
              redirect_stdout(StringIO())):
            reconcile_journal.main()
        self.assertIn(str(Path("tenants") / "acct-b"), seen["path"])
        self.assertEqual((seen["note"], seen["expected"]), ("ok", "YB123"))


class ForcedDryRunTests(unittest.TestCase):
    def test_tenant_force_dry_run_overrides_live_window(self):
        trader = Mock(closed=True, order_history=[])
        executors = []

        def executor(client, *, live):
            executors.append(live)
            return Mock()

        signal = "NIFTY 25000 CE\nTRIGGER RANGE - 100 - 101\nTARGET - 110, 120, 130\nSL - 95"
        common = dict(
            authenticated_credentials=Mock(return_value=("app", "token")),
            authenticated_client=Mock(), resolve_option_symbol=Mock(return_value="NSE:X"),
            contract_spec=Mock(return_value=Mock(lot_size=10)), FundsSizer=Mock(),
            FyersMarketDataSocket=Mock(), FyersOrderExecutor=executor,
            BreakoutTrader=Mock(return_value=trader), is_live_trading_window=Mock(return_value=True),
        )
        for forced, expected in (("true", False), ("false", True)):
            with self.subTest(forced=forced), redirect_stdout(StringIO()):
                with (patch.dict("os.environ", {"TENANT_FORCE_DRY_RUN": forced, "TENANT_ID": "acct-b"}),
                      patch.multiple(live_trader, **common)):
                    live_trader.run_trade(Namespace(mock_market=False, quantity=None, lot_size=None,
                                                    interval=0), signal)
            self.assertEqual(executors[-1], expected)


class SymbolMasterCacheTests(unittest.TestCase):
    def test_corrupt_cache_is_redownloaded_and_replaced_atomically(self):
        with tempfile.TemporaryDirectory() as home:
            cache = Path(home) / ".fyers" / "sym_master"
            cache.mkdir(parents=True)
            path = cache / "NSE_FO.json"
            path.write_text('{"partial": ', encoding="utf-8")  # A torn write by another process.
            response = Mock()
            response.json.return_value = {"NSE:X": {"symTicker": "NSE:X"}}
            with (patch("os.path.expanduser", side_effect=lambda p: p.replace("~", home)),
                  patch("requests.get", return_value=response) as download):
                self.assertEqual(trading._load_symbol_master("NSE"), {"NSE:X": {"symTicker": "NSE:X"}})
            download.assert_called_once()
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"NSE:X": {"symTicker": "NSE:X"}})
            self.assertEqual(list(cache.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
