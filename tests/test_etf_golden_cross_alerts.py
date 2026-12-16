"""Offline coverage for the ETF golden-cross notification path."""

import asyncio
import io
import json
import logging
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock, patch
from urllib.parse import parse_qs, urlsplit

import pandas as pd
from cryptography.fernet import Fernet

import etf_golden_cross_alerts as alerts
from account_alert_security import encrypt_webhook
from database import AccountAlertStoreError, Database
from notifier import DiscordNotifier


MARKET_DATE = date(2024, 6, 14)
AFTER_CLOSE = datetime(2024, 6, 14, 20, 30, tzinfo=alerts.TAIPEI)
ACCOUNT_EMAIL = "recipient@example.test"
ACCOUNT_ID = "test-account-id"
PRIVATE_HOOK = "https://discord.com/api/webhooks/1234/test_only_account_destination"
GLOBAL_HOOK = "https://discord.com/api/webhooks/5678/test_only_global_destination"
FAKE_ENV = {
    "ETF_ALERT_ENABLED": "true",
    "ETF_ALERT_TICKERS": " 0050,00937b.two,0050.tw ",
    "ETF_ALERT_DISCORD_ACCOUNT_EMAIL": " Recipient@Example.Test ",
    "ETF_ALERT_EMAIL_TO": "legacy@example.test",
    "VOLUME_ALERT_ENABLED": "false",
    "VOLUME_ALERT_TICKERS": "2330.TW",
    "DISCORD_WEBHOOK_URL": GLOBAL_HOOK,
}


def matching_bars(market_date=MARKET_DATE):
    closes = pd.Series(
        [*range(150, 90, -1), 94],
        index=pd.bdate_range(end=market_date, periods=61),
    )
    return pd.DataFrame({
        "Close": closes,
        "Open": closes,
        "High": closes + 1,
        "Low": closes - 1,
        "Volume": 100,
    })


def history_with_warmup():
    recent = matching_bars()
    earlier = pd.bdate_range(end=recent.index[0] - pd.Timedelta(days=1), periods=75)
    seed = pd.DataFrame({"Open": 150, "High": 151, "Low": 149, "Close": 150, "Volume": 100}, index=earlier)
    return pd.concat([seed, recent]).rename_axis("Date")


def official_reports(ticker, frame):
    symbol, market = ticker.split(".")

    def load(url):
        parsed = urlsplit(url)
        args = parse_qs(parsed.query)
        raw = args["date"][0].replace("/", "")
        month = date.fromisoformat(f"{raw[:4]}-{raw[4:6]}-01")
        rows = [[f"{stamp.year - 1911}/{stamp:%m/%d}", *(str(row[name]) for name in ("Open", "High", "Low", "Close")), "100"]
                for stamp, row in frame.iterrows() if stamp.date().replace(day=1) == month]
        if market == "TW":
            assert parsed.netloc == "www.twse.com.tw" and args["stockNo"] == [symbol]
            return {"date": raw, "stat": "OK", "title": f"{month.year - 1911}年{month:%m}月 {symbol} 測試標的 各日成交資訊",
                    "fields": ["日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數"],
                    "total": len(rows), "data": rows}
        assert parsed.netloc == "www.tpex.org.tw" and args["code"] == [symbol]
        return {"date": raw, "stat": "ok", "code": symbol, "tables": [{
            "date": raw, "title": "個股日成交資訊", "fields": ["日 期", "開盤", "最高", "最低", "收盤", "成交張數"],
            "totalCount": len(rows), "data": rows,
        }]}

    return load


class ConfigurationTests(unittest.TestCase):
    def test_defaults_off_and_normalizes_taiwan_etf_symbols(self):
        self.assertFalse(alerts.ETFAlertConfig.from_env({}).ready)
        config = alerts.ETFAlertConfig.from_env(FAKE_ENV)
        self.assertTrue(config.ready)
        self.assertEqual(config.tickers, ("0050.TW", "00937B.TWO"))
        self.assertEqual(config.account_email, ACCOUNT_EMAIL)
        self.assertNotIn(ACCOUNT_EMAIL, repr(config))

    def test_empty_destination_uses_legacy_lookup_and_invalid_explicit_value_fails_closed(self):
        setting = "ETF_ALERT_DISCORD_ACCOUNT_EMAIL"
        legacy = alerts.ETFAlertConfig.from_env({**FAKE_ENV, setting: " "})
        self.assertTrue(legacy.ready)
        self.assertEqual(legacy.account_email, "legacy@example.test")
        invalid = alerts.ETFAlertConfig.from_env({**FAKE_ENV, setting: "recipient@.example.test"})
        self.assertFalse(invalid.ready)
        self.assertEqual(invalid.errors, ("invalid_account_email",))

    def test_invalid_flag_missing_etf_watchlist_and_missing_email_fail_closed(self):
        cases = (
            ("ETF_ALERT_ENABLED", "yes", "invalid_enabled"),
            ("ETF_ALERT_TICKERS", "", "invalid_tickers"),
            ("ETF_ALERT_TICKERS", "0050.TW,2330.TW", "invalid_tickers"),
            ("ETF_ALERT_TICKERS", ",".join(f"00{code:02}" for code in range(21)), "too_many_tickers"),
        )
        for name, value, error in cases:
            with self.subTest(name=name, error=error):
                config = alerts.ETFAlertConfig.from_env({**FAKE_ENV, name: value})
                self.assertFalse(config.ready)
                self.assertIn(error, config.errors)
        no_account = alerts.ETFAlertConfig.from_env({
            **FAKE_ENV, "ETF_ALERT_DISCORD_ACCOUNT_EMAIL": "", "ETF_ALERT_EMAIL_TO": "",
        })
        self.assertEqual(no_account.errors, ("invalid_account_email",))


class AccountLookupTests(unittest.TestCase):
    def test_lookup_normalizes_and_queries_only_id_for_the_exact_email(self):
        store = Database.__new__(Database)
        store.supabase = Mock()
        query = store.supabase.table.return_value.select.return_value.eq.return_value.limit
        query.return_value.execute.return_value = SimpleNamespace(data=[{"id": ACCOUNT_ID}])
        self.assertEqual(store.get_account_user_id_by_email(" Recipient@Example.Test "), ACCOUNT_ID)
        store.supabase.table.assert_called_once_with("users")
        store.supabase.table.return_value.select.assert_called_once_with("id")
        store.supabase.table.return_value.select.return_value.eq.assert_called_once_with("email", ACCOUNT_EMAIL)
        query.assert_called_once_with(2)

    def test_lookup_rejects_duplicate_missing_and_invalid_ids(self):
        store = Database.__new__(Database)
        store.supabase = Mock()
        execute = store.supabase.table.return_value.select.return_value.eq.return_value.limit.return_value.execute
        for rows in ([], [{"id": ACCOUNT_ID}, {"id": "other"}], [{"id": 2}], [{}]):
            with self.subTest(rows=rows):
                execute.return_value = SimpleNamespace(data=rows)
                self.assertIsNone(store.get_account_user_id_by_email(ACCOUNT_EMAIL))
        execute.side_effect = RuntimeError(f"mock request failed for {ACCOUNT_EMAIL}")
        with self.assertRaises(AccountAlertStoreError) as error:
            store.get_account_user_id_by_email(ACCOUNT_EMAIL)
        self.assertNotIn(ACCOUNT_EMAIL, str(error.exception))
        self.assertGreaterEqual(logging.getLogger("httpx").getEffectiveLevel(), logging.WARNING)

    def test_status_and_lease_updates_are_scoped_to_current_scan_or_delivery(self):
        store = Database.__new__(Database)
        store.supabase = Mock()
        execute = store.supabase.rpc.return_value.execute
        execute.return_value = SimpleNamespace(data=True)
        day = MARKET_DATE.isoformat()
        self.assertTrue(store.claim_etf_alert_scan(day, 1, AFTER_CLOSE))
        store.supabase.rpc.assert_called_once_with("claim_etf_alert_scan", {
            "p_date": day, "p_slot": 1, "p_now": AFTER_CLOSE.isoformat(),
        })
        store.supabase.table.return_value.update.return_value.eq.return_value.eq.return_value.eq.return_value.execute.return_value = SimpleNamespace(data=[])
        with self.assertRaisesRegex(RuntimeError, "etf_scan_lease_lost"):
            store.finish_etf_alert_scan(day, 1, "completed_no_signal", AFTER_CLOSE)
        scan = store.supabase.table.return_value.update.return_value
        scan.eq.assert_called_once_with("market_date", day)
        scan.eq.return_value.eq.assert_called_once_with("slot", 1)
        scan.eq.return_value.eq.return_value.eq.assert_called_once_with("status", "running")

        store.supabase.reset_mock()
        store.finish_account_volume_event(ACCOUNT_ID, "etf-golden-cross:0050.TW", day, "sent", AFTER_CLOSE, AFTER_CLOSE)
        update = store.supabase.table.return_value.update.return_value
        for key, value in (("user_id", ACCOUNT_ID), ("ticker", "etf-golden-cross:0050.TW"),
                           ("market_date", day), ("status", "claimed"), ("last_attempt_at", AFTER_CLOSE.isoformat())):
            update.eq.assert_called_once_with(key, value)
            update = update.eq.return_value


class SignalTests(unittest.TestCase):
    def test_real_analyzer_crosses_as_k_leaves_oversold_range(self):
        bars = matching_bars()
        bars.index = bars.index.tz_localize(alerts.TAIPEI).tz_convert("UTC")
        signal = alerts.find_golden_cross(bars.iloc[::-1], MARKET_DATE)
        self.assertIsNotNone(signal)
        self.assertEqual(signal.market_date, MARKET_DATE)
        self.assertEqual(signal.close, 94)
        self.assertLess(signal.signal, signal.macd)
        self.assertLess(signal.macd, 0)
        self.assertGreater(signal.k, 20)
        self.assertGreater(signal.k, signal.d)
        self.assertAlmostEqual(signal.j, 3 * signal.k - 2 * signal.d)

    def test_both_indicators_must_cross_from_low_zone_on_same_bar(self):
        bars = matching_bars()
        columns = ["MACD", "Signal", "K", "D"]
        prior, current = (-2, -2, 19, 19), (-1, -2, 23, 20)
        cases = (
            ("equal before and strictly crossing", prior, current, True),
            ("MACD crossed earlier", (-1, -2, 19, 19), current, False),
            ("KD crossed earlier", (-2, -2, 19, 18), current, False),
            ("MACD touches signal", prior, (-2, -2, 23, 20), False),
            ("KD touches signal", prior, (-1, -2, 20, 20), False),
            ("MACD crosses zero", prior, (0, -2, 23, 20), False),
            ("D starts at threshold", (-2, -2, 19, 20), current, False),
            ("missing indicator", prior, (-1, -2, float("nan"), 20), False),
        )
        for name, previous, latest, expected in cases:
            with self.subTest(name=name):
                indicators = pd.DataFrame([previous, latest], columns=columns)
                with patch.object(alerts.TechnicalAnalyzer, "calculate_indicators", return_value=indicators):
                    self.assertEqual(alerts.find_golden_cross(bars, MARKET_DATE) is not None, expected)

    def test_rejects_stale_future_short_and_invalid_bars(self):
        bars = matching_bars()
        cases = {
            "stale": bars.iloc[:-1],
            "future": matching_bars(date(2024, 6, 17)),
            "short": bars.tail(alerts.MINIMUM_BARS - 1),
            "missing": bars.drop(columns="Volume"),
            "nonfinite": bars.assign(Close=float("inf")),
            "out of range": bars.assign(High=1),
            "zero volume": bars.assign(Volume=0),
            "duplicate date": pd.concat([bars, bars.tail(1)]),
            "non-date index": bars.reset_index(drop=True),
            "flat KD range": bars.assign(High=100, Low=100, Close=100),
        }
        for name, data in cases.items():
            with self.subTest(name=name):
                self.assertIsNone(alerts.find_golden_cross(data, MARKET_DATE))


class ProviderFallbackTests(unittest.IsolatedAsyncioTestCase):
    async def test_missing_stale_gapped_and_invalid_yahoo_use_the_correct_official_market(self):
        bars = history_with_warmup()
        sessions = tuple(bars.index.date)
        cases = (
            ("0050.TW", "TW", pd.DataFrame()),
            ("0050.TW", "TW", bars.iloc[:-1]),
            ("00937B.TWO", "TWO", bars.drop(index=bars.index[-4])),
            ("00937B.TWO", "TWO", bars.assign(Low=0)),
        )
        for ticker, market, primary in cases:
            with self.subTest(ticker=ticker, rows=len(primary)), \
                 patch.object(alerts, "_yahoo_backtest_history", return_value=primary) as yahoo, \
                 patch.object(alerts, "_bounded_json_get", side_effect=official_reports(ticker, bars)) as official, \
                 self.assertLogs(alerts.LOGGER, "INFO") as captured:
                signal = await alerts.load_etf_alert_signal(ticker, sessions, AFTER_CLOSE)
            self.assertEqual(signal, alerts.find_golden_cross(bars, MARKET_DATE))
            self.assertEqual(signal.close, 94)
            yahoo.assert_called_once_with(ticker, "1y")
            self.assertEqual(len({call.args[0] for call in official.call_args_list}), official.call_count)
            self.assertEqual(official.call_count, len({day.replace(day=1) for day in sessions}))
            self.assertIn(f"official_price_selected market={market} window=full", " ".join(captured.output))

    async def test_full_official_window_preferred_to_short_yahoo_and_returns_real_no_signal(self):
        ticker = "0050.TW"
        bars = history_with_warmup()
        recent_only = bars.loc[bars.index >= pd.Timestamp(MARKET_DATE - timedelta(days=60))]
        full_no_cross = bars.assign(Open=100, High=101, Low=99, Close=100)
        with patch.object(alerts, "_yahoo_backtest_history", return_value=recent_only), \
             patch.object(alerts, "_bounded_json_get", side_effect=official_reports(ticker, full_no_cross)), \
             self.assertLogs(alerts.LOGGER, "INFO") as captured:
            signal = await alerts.load_etf_alert_signal(ticker, tuple(bars.index.date), AFTER_CLOSE)
        self.assertIsNotNone(alerts.find_golden_cross(recent_only, MARKET_DATE))
        self.assertIsNone(signal)
        self.assertIn("official_price_selected market=TW window=full", " ".join(captured.output))

    async def test_verified_recent_official_history_works_when_old_reports_are_missing(self):
        ticker = "00937B.TWO"
        bars = history_with_warmup()
        cutoff = pd.Timestamp(MARKET_DATE - timedelta(days=60))
        official = bars.loc[bars.index >= cutoff]
        self.assertGreaterEqual(len(official), alerts.MINIMUM_BARS)
        with patch.object(alerts, "_yahoo_backtest_history", return_value=bars.iloc[:-1]), \
             patch.object(alerts, "_bounded_json_get", side_effect=official_reports(ticker, official)), \
             self.assertLogs(alerts.LOGGER, "INFO") as captured:
            signal = await alerts.load_etf_alert_signal(ticker, tuple(bars.index.date), AFTER_CLOSE)
        self.assertIsNotNone(signal)
        self.assertIn("official_price_selected market=TWO window=recent", " ".join(captured.output))

    async def test_primary_complete_avoids_official_and_incomplete_both_remains_retryable(self):
        ticker = "0050.TW"
        bars = history_with_warmup()
        sessions = tuple(bars.index.date)
        with patch.object(alerts, "_yahoo_backtest_history", return_value=bars), \
             patch.object(alerts, "official_stock_month") as official:
            signal = await alerts.load_etf_alert_signal(ticker, sessions, AFTER_CLOSE)
            self.assertIsNotNone(signal)
            official.assert_not_called()

        key = Fernet.generate_key().decode("ascii")
        with patch.dict("os.environ", {"ALERT_WEBHOOK_ENCRYPTION_KEY": key}):
            store = FakeAccountStore(encrypt_webhook(PRIVATE_HOOK))
            config = alerts.ETFAlertConfig.from_env({**FAKE_ENV, "ETF_ALERT_TICKERS": ticker})
            notifier = Mock()
            monitor = alerts.ETFGoldenCrossMonitor(config, store, notifier_factory=notifier,
                                                   clock=lambda: AFTER_CLOSE, session_loader=AsyncMock(return_value=sessions))
            incomplete = bars.drop(index=bars.index[-7])
            with patch.object(alerts, "_yahoo_backtest_history", return_value=incomplete), \
                 patch.object(alerts, "_bounded_json_get", side_effect=RuntimeError(PRIVATE_HOOK)), \
                 self.assertLogs(alerts.LOGGER, "INFO") as logs:
                result = await monitor.run()
            self.assertEqual(result["status"], "market_data_unavailable")
            self.assertEqual((await monitor.status())["status"], "market_data_unavailable")
            self.assertIn("official_price_unavailable market=TW window=recent", " ".join(logs.output))
            self.assertNotIn(PRIVATE_HOOK, " ".join(logs.output))
            store.claim_account_volume_event.assert_not_awaited()
            notifier.assert_not_called()


class FakeAccountStore:
    def __init__(self, encrypted_webhook):
        self.get_account_user_id_by_email = AsyncMock(return_value=ACCOUNT_ID)
        self.get_account_volume_settings = AsyncMock(return_value={
            "tickers": ["2330.TW"],
            "webhook_ciphertext": encrypted_webhook,
        })
        self.events = {}
        self.event_leases = {}
        self.scans = {}
        self.claim_account_volume_event = AsyncMock(side_effect=self.claim)
        self.get_account_volume_event_status = AsyncMock(side_effect=lambda *key: self.events.get(key))
        self.finish_account_volume_event = AsyncMock(side_effect=self.finish)
        self.claim_etf_alert_scan = AsyncMock(side_effect=self.claim_scan)
        self.get_etf_alert_scan_status = AsyncMock(side_effect=lambda day: self.scans.get(day, {}).get("status"))
        self.finish_etf_alert_scan = AsyncMock(side_effect=self.finish_scan)

    def claim(self, user_id, ticker, market_date, now):
        key = (user_id, ticker, market_date)
        state = self.events.get(key)
        leased_at = self.event_leases.get(key, now)
        if state == "sent" or (state == "claimed" and now - leased_at < timedelta(minutes=15)):
            return False
        self.events[key] = "claimed"
        self.event_leases[key] = now
        return True

    def finish(self, user_id, ticker, market_date, state, _now, claimed_at=None):
        key = (user_id, ticker, market_date)
        if self.events[key] != "claimed":
            raise AssertionError("event completion requires an active claim")
        if claimed_at is not None and self.event_leases[key] != claimed_at:
            raise AssertionError("event completion requires the current lease")
        self.events[key] = state

    def claim_scan(self, day, slot, now):
        previous = self.scans.get(day)
        if previous and (previous["slot"] >= slot or previous["status"] in alerts.TERMINAL_STATES
                         or now - previous["started_at"] < timedelta(minutes=16)):
            return False
        self.scans[day] = {"slot": slot, "status": "running", "started_at": now}
        return True

    def finish_scan(self, day, slot, status, _now):
        scan = self.scans[day]
        if scan["slot"] != slot or scan["status"] != "running":
            raise AssertionError("scan completion requires the current slot")
        scan["status"] = status


class MonitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.key = Fernet.generate_key().decode("ascii")
        self.env = patch.dict("os.environ", {
            **FAKE_ENV, "ALERT_WEBHOOK_ENCRYPTION_KEY": self.key,
        }, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.config = alerts.ETFAlertConfig.from_env()
        self.encrypted_webhook = encrypt_webhook(PRIVATE_HOOK)
        self.store = FakeAccountStore(self.encrypted_webhook)
        self.loader = AsyncMock(return_value=matching_bars())
        self.now = AFTER_CLOSE
        sessions = tuple(matching_bars().index.date[-alerts.MINIMUM_BARS:])
        self.session_loader = AsyncMock(return_value=sessions)
        self.transport = Mock(return_value=SimpleNamespace(status_code=204))
        self.notifier_factory = Mock(side_effect=lambda url: DiscordNotifier(url, transport=self.transport))

    def monitor(self, *, config=None, clock=None, notifier_factory=None):
        return alerts.ETFGoldenCrossMonitor(
            config if config is not None else self.config, self.store, self.load_fixture_signal,
            notifier_factory if notifier_factory is not None else self.notifier_factory,
            clock=clock or (lambda: self.now), session_loader=self.session_loader,
        )

    async def load_fixture_signal(self, ticker, sessions, now):
        frame = await self.loader(ticker)
        return alerts._evaluate_golden_cross(frame, now.date(), sessions)

    def contents_are_private(self, output):
        for value in (ACCOUNT_EMAIL, ACCOUNT_ID, PRIVATE_HOOK, GLOBAL_HOOK, self.encrypted_webhook, self.key):
            self.assertNotIn(value, output)

    async def test_disabled_invalid_early_and_weekend_runs_do_not_query_or_send(self):
        invalid = alerts.ETFAlertConfig.from_env({"ETF_ALERT_ENABLED": "true"})
        cases = (
            (alerts.ETFAlertConfig(), AFTER_CLOSE, "disabled"),
            (invalid, AFTER_CLOSE, "invalid_config"),
            (self.config, AFTER_CLOSE - timedelta(minutes=1), "outside_scan_window"),
            (self.config, AFTER_CLOSE + timedelta(days=1), "outside_scan_window"),
        )
        for settings, when, status in cases:
            with self.subTest(status=status, when=when):
                self.assertEqual((await self.monitor(config=settings, clock=lambda: when).run())["status"], status)
        self.store.get_account_user_id_by_email.assert_not_awaited()
        self.loader.assert_not_awaited()
        self.session_loader.assert_not_awaited()
        self.store.claim_etf_alert_scan.assert_not_awaited()
        self.transport.assert_not_called()

    async def test_matching_etf_uses_only_designated_accounts_encrypted_webhook_and_own_watchlist(self):
        self.loader.side_effect = [ValueError(f"offline fixture failure for {ACCOUNT_EMAIL}"), matching_bars()]
        stdout = io.StringIO()
        with self.assertLogs(alerts.LOGGER, "INFO") as logs, redirect_stdout(stdout):
            result = await self.monitor(clock=lambda: AFTER_CLOSE.astimezone(timezone.utc)).run()
        self.assertEqual(result, {
            "status": "market_data_unavailable", "checked": 2, "matched": 1, "sent": 1, "failed": 1, "suppressed": 0,
        })
        self.contents_are_private(" ".join(logs.output) + stdout.getvalue() + str(result))
        self.store.get_account_user_id_by_email.assert_awaited_once_with(ACCOUNT_EMAIL)
        self.store.get_account_volume_settings.assert_awaited_once_with(ACCOUNT_ID)
        self.assertEqual([call.args[0] for call in self.loader.await_args_list], ["0050.TW", "00937B.TWO"])
        self.notifier_factory.assert_called_once_with(PRIVATE_HOOK)
        self.transport.assert_called_once()
        self.assertEqual(self.transport.call_args.args, (PRIVATE_HOOK,))
        request = self.transport.call_args.kwargs
        self.assertFalse(request["allow_redirects"])
        self.assertEqual(request["json"]["allowed_mentions"], {"parse": []})
        embeds = request["json"]["embeds"]
        self.assertEqual(len(embeds), 1)
        self.assertEqual(embeds[0]["title"], "ETF 低檔黃金交叉通知")
        signal = alerts.find_golden_cross(matching_bars(), MARKET_DATE)
        for detail in (
            "標的：00937B.TWO", f"交易日：{MARKET_DATE}", "收盤價：94.00",
            f"MACD：{signal.macd:.4f}", f"訊號線：{signal.signal:.4f}",
            f"K：{signal.k:.2f}", f"D：{signal.d:.2f}", f"J：{signal.j:.2f}",
        ):
            self.assertIn(detail, embeds[0]["description"])
        self.contents_are_private(str(request["json"]))

        self.now += timedelta(minutes=30)
        self.loader.reset_mock(side_effect=True)
        self.loader.return_value = matching_bars().assign(Close=100, High=101, Low=99)
        restarted = self.monitor()
        self.assertEqual(await restarted.status(), {"status": "market_data_unavailable", "market_date": str(MARKET_DATE)})
        self.assertEqual(await restarted.run(), {
            "status": "completed_delivered", "checked": 2, "matched": 0, "sent": 0, "failed": 0, "suppressed": 1,
        })
        self.loader.assert_awaited_once_with("0050.TW")
        self.transport.assert_called_once()

    async def test_unavailable_history_fails_and_stale_history_skips_discord(self):
        self.loader.side_effect = [pd.DataFrame(), matching_bars().iloc[:-1]]
        with self.assertLogs(alerts.LOGGER, "WARNING") as logs:
            result = await self.monitor().run()
        self.assertIn("history_unavailable", logs.output[0])
        self.assertEqual(result, {
            "status": "market_data_unavailable", "checked": 2, "matched": 0, "sent": 0, "failed": 2, "suppressed": 0,
        })
        self.store.claim_account_volume_event.assert_not_awaited()
        self.transport.assert_not_called()

    async def test_status_distinguishes_closed_unknown_gap_and_valid_no_signal(self):
        monitor = self.monitor()
        self.assertEqual(await monitor.status(), {"status": "pending", "market_date": str(MARKET_DATE)})
        self.session_loader.return_value = ()
        self.assertEqual((await monitor.run())["status"], "market_closed")
        self.assertEqual((await self.monitor().status())["status"], "market_closed")
        self.store.get_account_user_id_by_email.assert_not_awaited()
        self.loader.assert_not_awaited()
        self.transport.assert_not_called()

        self.store.scans.clear()
        self.session_loader.side_effect = TimeoutError(f"fixture {PRIVATE_HOOK}")
        with self.assertLogs(alerts.LOGGER, "INFO") as captured:
            self.assertEqual((await monitor.run())["status"], "market_data_unavailable")
        self.assertIn("session_proof_unavailable", " ".join(captured.output))
        self.contents_are_private(" ".join(captured.output))
        self.loader.assert_not_awaited()

        self.now += timedelta(minutes=30)
        self.session_loader.side_effect = None
        self.session_loader.return_value = tuple(matching_bars().index.date[-alerts.MINIMUM_BARS:])
        self.loader.return_value = matching_bars().drop(index=matching_bars().index[-4])
        self.assertEqual((await monitor.run())["status"], "market_data_unavailable")

        self.now += timedelta(minutes=30)
        self.loader.return_value = matching_bars().assign(Close=100, High=101, Low=99)
        result = await self.monitor().run()
        self.assertEqual((result["status"], result["checked"], result["sent"]), ("completed_no_signal", 2, 0))
        self.store.claim_account_volume_event.assert_not_awaited()
        self.transport.assert_not_called()

    async def test_claimed_delivery_is_retryable_and_final_slot_is_not_run_twice(self):
        self.config = alerts.ETFAlertConfig.from_env({**FAKE_ENV, "ETF_ALERT_TICKERS": "0050.TW"})
        key = (ACCOUNT_ID, "etf-golden-cross:0050.TW", str(MARKET_DATE))
        self.store.events[key] = "claimed"
        self.now += timedelta(hours=1)
        result = await self.monitor().run()
        self.assertEqual((result["status"], result["matched"], result["sent"]), ("delivery_in_progress", 1, 0))
        self.transport.assert_not_called()
        self.now = AFTER_CLOSE.replace(hour=23, minute=59)
        self.assertEqual((await self.monitor().run())["status"], "delivery_in_progress")
        self.loader.assert_awaited_once_with("0050.TW")
        self.assertEqual(self.store.claim_etf_alert_scan.await_args.args[1], 2)

    async def test_revised_non_crossing_quote_does_not_close_a_claimed_delivery(self):
        self.config = alerts.ETFAlertConfig.from_env({**FAKE_ENV, "ETF_ALERT_TICKERS": "0050.TW"})
        day = str(MARKET_DATE)
        key = (ACCOUNT_ID, "etf-golden-cross:0050.TW", day)
        self.store.events[key] = "claimed"
        self.store.event_leases[key] = AFTER_CLOSE
        self.loader.return_value = matching_bars().assign(Close=100, High=101, Low=99)
        self.now += timedelta(minutes=30)
        result = await self.monitor().run()
        self.assertEqual((result["status"], result["matched"], result["sent"]), ("delivery_in_progress", 0, 0))
        self.assertEqual(self.store.scans[day]["status"], "delivery_in_progress")
        self.store.claim_account_volume_event.assert_not_awaited()
        self.transport.assert_not_called()

        self.loader.return_value = matching_bars()
        self.now += timedelta(minutes=30)
        result = await self.monitor().run()
        self.assertEqual((result["status"], result["sent"]), ("completed_delivered", 1))
        self.assertEqual(self.store.events[key], "sent")
        self.assertEqual(self.store.event_leases[key], self.now)
        self.store.claim_account_volume_event.assert_awaited_once_with(*key, self.now)
        self.transport.assert_called_once()

    async def test_rollover_before_delivery_prevents_sending_yesterdays_signal(self):
        self.config = alerts.ETFAlertConfig.from_env({**FAKE_ENV, "ETF_ALERT_TICKERS": "0050.TW"})
        self.now = AFTER_CLOSE.replace(hour=23, minute=59)

        async def delayed(_ticker):
            self.now += timedelta(minutes=1)
            return matching_bars()

        self.loader.side_effect = delayed
        result = await self.monitor().run()
        self.assertEqual(result["status"], "interrupted")
        self.assertEqual(self.store.scans[str(MARKET_DATE)]["status"], "interrupted")
        self.store.claim_account_volume_event.assert_not_awaited()
        self.transport.assert_not_called()

    async def test_missing_account_store_or_webhook_never_falls_back_to_global_destination(self):
        for case, status in (
            ("missing account", "account_unavailable"),
            ("store error", "store_unavailable"),
            ("missing webhook", "webhook_unavailable"),
            ("invalid webhook", "webhook_unavailable"),
            ("missing encryption key", "webhook_unavailable"),
        ):
            with self.subTest(case=case):
                self.store.scans.clear()
                lookup = self.store.get_account_user_id_by_email
                settings = self.store.get_account_volume_settings
                lookup.reset_mock(side_effect=True, return_value=True)
                settings.reset_mock(side_effect=True, return_value=True)
                lookup.return_value = None if case == "missing account" else ACCOUNT_ID
                if case == "store error":
                    settings.side_effect = RuntimeError(f"offline failure: {PRIVATE_HOOK}")
                ciphertext = {
                    "missing webhook": "",
                    "invalid webhook": Fernet(self.key.encode("ascii")).encrypt(
                        b"https://example.test/not-discord"
                    ).decode("ascii"),
                }.get(case, self.encrypted_webhook)
                settings.return_value = {"webhook_ciphertext": ciphertext}
                key = "" if case == "missing encryption key" else self.key
                with patch.dict("os.environ", {"ALERT_WEBHOOK_ENCRYPTION_KEY": key}):
                    with self.assertLogs(alerts.LOGGER, "WARNING") as logs:
                        self.assertEqual((await self.monitor().run())["status"], status)
                    self.contents_are_private(" ".join(logs.output))
                if case == "missing account":
                    settings.assert_not_awaited()
        self.loader.assert_not_awaited()
        self.store.claim_account_volume_event.assert_not_awaited()
        self.notifier_factory.assert_not_called()

    async def test_destination_readiness_never_reads_history_claims_or_sends(self):
        self.assertEqual(await self.monitor().check_destination(), {"status": "ready"})
        self.store.get_account_volume_settings.assert_awaited_once_with(ACCOUNT_ID)
        self.loader.assert_not_awaited()
        self.store.claim_account_volume_event.assert_not_awaited()
        self.notifier_factory.assert_not_called()

    async def test_cross_is_claimed_once_across_workers_without_touching_volume_event(self):
        self.config = alerts.ETFAlertConfig.from_env({**FAKE_ENV, "ETF_ALERT_TICKERS": "0050.TW"})
        volume_key = (ACCOUNT_ID, "0050.TW", str(MARKET_DATE))
        etf_key = (ACCOUNT_ID, "etf-golden-cross:0050.TW", str(MARKET_DATE))
        self.store.events[volume_key] = "sent"
        entered = asyncio.Event()
        released = asyncio.Event()

        async def send(*_args):
            entered.set()
            await released.wait()
            return True

        notifier_factory = Mock(return_value=Mock(send_alert=AsyncMock(side_effect=send)))
        first = asyncio.create_task(self.monitor(notifier_factory=notifier_factory).run())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            other_worker = self.monitor(notifier_factory=notifier_factory)
            during = await other_worker.run()
            self.assertEqual(during["status"], "running")
            self.assertEqual((await other_worker.status())["status"], "running")
        finally:
            released.set()
            sent = await asyncio.wait_for(first, timeout=2)
        repeated = await self.monitor(notifier_factory=notifier_factory).run()
        self.assertEqual(sent["sent"], 1)
        self.assertEqual(repeated["status"], "completed_delivered")
        self.assertEqual(repeated["checked"], 0)
        notifier_factory.return_value.send_alert.assert_awaited_once()
        self.assertEqual(self.store.events, {volume_key: "sent", etf_key: "sent"})
        self.assertTrue(all(call.args[:3] == etf_key for call in self.store.claim_account_volume_event.await_args_list))

    async def test_confirmed_discord_failure_releases_event_for_same_day_retry(self):
        self.config = alerts.ETFAlertConfig.from_env({**FAKE_ENV, "ETF_ALERT_TICKERS": "0050.TW"})
        self.transport.side_effect = [SimpleNamespace(status_code=503), SimpleNamespace(status_code=204)]
        monitor = self.monitor()
        self.assertEqual((await monitor.run())["status"], "delivery_failed")
        self.assertEqual(list(self.store.events.values()), ["failed"])
        self.assertEqual((await monitor.run())["status"], "delivery_failed")
        self.transport.assert_called_once()
        self.now += timedelta(minutes=30)
        self.assertEqual((await self.monitor().run())["sent"], 1)
        self.assertEqual(list(self.store.events.values()), ["sent"])
        self.now += timedelta(minutes=30)
        self.assertEqual((await self.monitor().run())["status"], "completed_delivered")
        self.assertEqual(self.transport.call_count, 2)

    async def test_claim_failure_fails_closed_before_transport(self):
        self.store.claim_account_volume_event.side_effect = RuntimeError(f"offline failure: {PRIVATE_HOOK}")
        with self.assertLogs(alerts.LOGGER, "WARNING") as logs:
            result = await self.monitor().run()
        self.assertEqual(result["status"], "store_unavailable")
        self.assertEqual(result["failed"], 1)
        self.contents_are_private(" ".join(logs.output))
        self.notifier_factory.assert_not_called()

    async def test_one_shot_check_uses_real_readiness_path_and_never_sends(self):
        close = AsyncMock()
        with (
            patch("database.Database", return_value=self.store),
            patch("async_data_provider.close_async_provider", close),
            patch("async_data_provider.get_async_provider", AsyncMock()) as provider,
            patch("notifier.requests.post") as transport,
        ):
            self.assertEqual(await alerts._run_once(check=True), 0)
            self.store.get_account_user_id_by_email.return_value = None
            self.assertEqual(await alerts._run_once(check=True), 1)
        self.assertEqual(close.await_count, 2)
        provider.assert_not_awaited()
        self.store.claim_account_volume_event.assert_not_awaited()
        transport.assert_not_called()

    async def test_one_shot_scan_propagates_failure_and_closes_market_provider(self):
        close = AsyncMock()
        monitor = Mock(run=AsyncMock(side_effect=[{"status": "market_data_unavailable"}, {"status": "completed_delivered"}]))
        with (
            patch("database.Database", return_value=self.store),
            patch.object(alerts, "ETFGoldenCrossMonitor", return_value=monitor),
            patch("async_data_provider.close_async_provider", close),
        ):
            self.assertEqual(await alerts._run_once(), 1)
            self.assertEqual(await alerts._run_once(), 0)
        self.assertEqual(close.await_count, 2)


class SchedulingTests(unittest.IsolatedAsyncioTestCase):
    async def test_application_lifespan_wires_daily_handler_catchup_and_non_sending_probe(self):
        import main

        configured = alerts.ETFAlertConfig.from_env(FAKE_ENV)
        for config, after_close in ((configured, True), (configured, False), (alerts.ETFAlertConfig(), True)):
            with self.subTest(ready=config.ready, after_close=after_close):
                job_runner = MagicMock(
                    start=AsyncMock(), stop=AsyncMock(), run_high_priority=AsyncMock(), run_background=AsyncMock(),
                )
                monitor = MagicMock(run=AsyncMock(), check_destination=AsyncMock())
                with patch.multiple(
                    main,
                    get_async_provider=AsyncMock(),
                    initialize_websocket_system=AsyncMock(),
                    shutdown_websocket_system=AsyncMock(),
                    close_async_provider=AsyncMock(),
                    job_runner=job_runner,
                    holder_alert_config=MagicMock(ready=False),
                    volume_alert_config=MagicMock(ready=False),
                    etf_alert_config=config,
                    etf_alert_monitor=monitor,
                    is_etf_alert_time=MagicMock(return_value=after_close),
                ):
                    async with main.lifespan(main.app):
                        pass
                job_runner.start.assert_awaited_once()
                job_runner.stop.assert_awaited_once()
                scheduled = [
                    call for call in job_runner.schedule_daily.call_args_list
                    if call.args[0].startswith("daily_etf_golden_cross_")
                ]
                self.assertEqual(len(scheduled), 3 if config.ready else 0)
                if config.ready:
                    for slot, (call, (hour, minute)) in enumerate(zip(scheduled, ((20, 30), (21, 0), (21, 30)))):
                        self.assertEqual(call.args[0], f"daily_etf_golden_cross_{slot}")
                        self.assertIs(call.args[2], monitor.run)
                        self.assertEqual(call.kwargs, {"hour": hour, "minute": minute, "timezone_name": "Asia/Taipei"})
                self.assertEqual(job_runner.run_high_priority.await_count, int(config.ready and after_close))
                if config.ready and after_close:
                    self.assertIs(job_runner.run_high_priority.await_args.args[1], monitor.run)
                self.assertEqual(job_runner.run_background.await_count, int(config.ready and not after_close))
                if config.ready and not after_close:
                    self.assertIs(job_runner.run_background.await_args.args[1], monitor.check_destination)

    async def test_etf_status_endpoint_is_read_only_separate_from_liveness(self):
        import main

        store = FakeAccountStore("fixture-ciphertext")
        store.scans[str(MARKET_DATE)] = {"status": "delivery_in_progress", "private_notes": PRIVATE_HOOK}
        monitor = alerts.ETFGoldenCrossMonitor(alerts.ETFAlertConfig.from_env(FAKE_ENV), store, clock=lambda: AFTER_CLOSE)
        with patch.object(main, "etf_alert_monitor", monitor):
            response = await main.etf_alert_status()
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(json.loads(response.body), {"status": "delivery_in_progress", "market_date": str(MARKET_DATE)})
            store.get_etf_alert_scan_status.side_effect = RuntimeError(f"fixture: {PRIVATE_HOOK}")
            response = await main.etf_alert_status()
            self.assertEqual(json.loads(response.body), {"status": "store_unavailable", "market_date": str(MARKET_DATE)})
            self.assertEqual(main.health()["status"], "ok")
        store.claim_etf_alert_scan.assert_not_awaited()
        store.get_account_user_id_by_email.assert_not_awaited()

    async def test_health_exposes_only_a_valid_render_commit(self):
        import main

        for revision in ("", "deadbeef", "g" * 40, "A" * 41, PRIVATE_HOOK):
            with self.subTest(valid=False, chars=len(revision)), patch.dict("os.environ", {"RENDER_GIT_COMMIT": revision}):
                self.assertNotIn("deployment_sha", main.health())
        with patch.dict("os.environ", {"RENDER_GIT_COMMIT": "F1" * 20}):
            self.assertEqual(main.health()["deployment_sha"], "f1" * 20)

    async def test_workflow_polls_dated_scan_result_for_three_taipei_slots(self):
        workflow = Path(".github/workflows/etf-render-wake.yml").read_text(encoding="utf-8")
        self.assertIn("cron: '30 12 * * 1-5'", workflow)
        self.assertIn("cron: '0,30 13 * * 1-5'", workflow)
        script = textwrap.dedent(workflow.split("run: |\n", 1)[1])
        self.assertNotIn("/health", script)
        self.assertIn("/api/etf-alerts/status", script)
        self.assertIn(".[0].market_date == $day", script)
        self.assertIn("completed_no_signal|completed_delivered|market_closed)", script)
        self.assertIn("exit 1", script)
        if shutil.which("bash"):
            # Preserve LF on Windows when sending the workflow to Bash.
            subprocess.run(["bash", "-n"], input=script.encode("utf-8"), check=True, timeout=5)

    @unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "bash and jq required for workflow shell replay")
    async def test_workflow_replays_skip_success_unconfirmed_and_midnight(self):
        workflow = Path(".github/workflows/etf-render-wake.yml").read_text(encoding="utf-8")
        script = textwrap.dedent(workflow.split("run: |\n", 1)[1])
        shim = r'''
date() {
  if [[ "$1" == '+%F %u %H %M %S' ]]; then
    printf '%s\n' "$FIXTURE_CLOCK"
  elif [[ -s "$FIXTURE_CALLS" && -n "$FIXTURE_ROLLOVER" ]]; then
    printf '%s\n' "$FIXTURE_ROLLOVER"
  else
    printf '%s\n' "${FIXTURE_CLOCK%% *}"
  fi
}
curl() {
  while (( $# )); do
    case "$1" in
      --output) printf '%s\n' "$FIXTURE_RESPONSE" > "$2"; shift ;;
      --max-time) printf '%s\n' "$2" >> "$FIXTURE_CALLS"; shift ;;
    esac
    shift
  done
}
sleep() { SECONDS=3600; }
'''
        terminal = {"market_date": "2026-12-09", "status": "completed_delivered"}
        cases = (
            ("2026-12-09 3 09 00 00", terminal, "", 0, False, "check skipped"),
            ("2026-12-12 6 20 30 00", terminal, "", 0, False, "check skipped"),
            ("2026-12-09 3 20 30 00", terminal, "", 0, True, "completed_delivered"),
            ("2026-12-09 3 20 30 00", {**terminal, "market_date": "2026-12-08"}, "", 1, True, "unconfirmed"),
            ("2026-12-09 3 20 30 00", {**terminal, "status": "delivery_failed"}, "", 1, True, "delivery_failed"),
            ("2026-12-09 3 23 59 55", terminal, "2026-12-10", 1, True, "unconfirmed"),
        )
        with tempfile.TemporaryDirectory() as temp:
            shell_env = Path(temp) / "workflow-fixture.bash"
            shell_env.write_text(shim, encoding="utf-8")
            calls = Path(temp) / "curl.log"
            for clock, payload, rollover, code, polled, output in cases:
                with self.subTest(clock=clock, payload=payload, rollover=rollover):
                    calls.write_text("")
                    process = subprocess.run(["bash", "--noprofile", "--norc", "-c", script],
                                             env={**os.environ, "BASH_ENV": str(shell_env), "FIXTURE_CLOCK": clock,
                                                  "FIXTURE_RESPONSE": json.dumps(payload), "FIXTURE_ROLLOVER": rollover,
                                                  "FIXTURE_CALLS": str(calls)}, capture_output=True, text=True, timeout=5)
                    self.assertEqual(process.returncode, code, process.stdout + process.stderr)
                    self.assertIn(output, process.stdout + process.stderr)
                    self.assertEqual(bool(calls.read_text().strip()), polled)
                    if rollover:
                        self.assertLessEqual(int(calls.read_text().strip()), 4)
