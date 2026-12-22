"""Offline two-market rollover, stale refresh and cross-view response contracts."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import daily_quotes as daily
import insight_bootstrap as boot
from insight_cache import OverviewCache
import insights_api as api
import market_history
import market_insights as market


class DailyQuoteTests(unittest.TestCase):
    def setUp(self):
        self.seed = daily.read_seed()
        self.markets = self.seed["markets"]
        self.now = datetime.fromisoformat(self.seed["fetched_at"]) + timedelta(seconds=120)
        self.elapsed = 0

    def cache(self, loader, *, seed=None):
        return daily.DailyQuotes(loader, seed=seed, now=lambda: self.now, clock=lambda: self.elapsed)

    def advance(self, seconds):
        self.now += timedelta(seconds=seconds)
        self.elapsed += seconds

    def settle(self, quotes):
        quotes.read(0)
        with quotes._lock:
            pending = quotes._flight
        if pending:
            self.assertTrue(pending.wait(3), "daily quote worker did not finish")
        return quotes.metadata()

    def next_day(self, day):
        return {m: [dict(row, Date=day) for row in rows] for m, rows in self.markets.items()}

    def test_bundled_close_rejects_corruption_wrong_dates_and_incomplete_reports(self):
        meta = self.cache(None, seed=self.seed).metadata()
        self.assertEqual((meta["state"], meta["as_of"]), ("seed", "2026-12-22"))
        self.assertEqual(meta["counts"], {"上市": 1378, "上櫃": 978})
        self.assertEqual(meta["age_seconds"], 120)
        self.assertEqual(meta["sources"], self.seed["sources"])
        for market_name, symbol, price, turnover in (
                ("上市", "2330", 2145, 51144747147), ("上櫃", "6488", 550, 5937397000)):
            rows = self.markets[market_name]
            quote = next(row for row in rows if row["Code"] == symbol)
            self.assertEqual((quote["ClosingPrice"], quote["Turnover"]), (price, turnover))
            for overrides in ({"Date": "2026-12-21"}, {"Code": rows[1]["Code"]}, {"ClosingPrice": -1},
                              {"source": "unknown"}, {"Volume": None}, {"Turnover": -1}):
                with self.subTest(exchange=market_name, bad=overrides):
                    damaged = [{**rows[0], **overrides}, *rows[1:]]
                    self.assertFalse(daily.valid_rows(market_name, damaged))
        for change in ({"counts": {"上市": 5, "上櫃": 978}}, {"as_of": "2026-12-21"},
                       {"fetched_at": (self.now + timedelta(seconds=1)).isoformat()},
                       {"markets": {**self.markets, "上櫃": []}}, {"sources": {}}):
            self.assertEqual(self.cache(None, seed={**self.seed, **change}).metadata()["state"], "unavailable")

    def test_expired_seed_at_cold_start_can_only_bound_new_report_counts(self):
        self.now = datetime(2026, 12, 23, 15, 1, tzinfo=daily.TAIPEI)
        fresh = self.next_day("2026-12-23")
        short = {**fresh, "上櫃": fresh["上櫃"][:800]}
        cache = self.cache(Mock(side_effect=[short, fresh]), seed=self.seed)
        self.assertEqual(cache.metadata()["counts"], {})
        self.assertIsNone(cache.metadata()["fetched_at"])
        self.assertEqual(self.settle(cache)["failed_markets"], ["上櫃"])
        self.assertEqual(cache.read(), {"上市": fresh["上市"]})
        self.assertIsNone(cache.metadata()["fetched_at"])
        self.advance(15)
        self.assertEqual(self.settle(cache)["state"], "live")
        self.assertEqual(cache.read(), fresh)

        # A malformed seed must not set a rejection threshold for future trading days.
        for change in ({"sources": {**self.seed["sources"], "上櫃": "unknown"}},
                       {"as_of": "2026-12-21"}, {"counts": {"上市": 1378, "上櫃": 978.0}},
                       {"fetched_at": "2026-12-22T13:29:59+08:00"},
                       {"fetched_at": "2026-12-23T15:00:00+08:00"}):
            with self.subTest(change=change):
                cache = self.cache(None, seed={**self.seed, **change})
                self.assertEqual(cache._last_complete_counts, {})
                self.assertEqual(cache.metadata()["counts"], {})

        for age in (14, 15):
            self.now = datetime(2026, 12, 22, 16, tzinfo=daily.TAIPEI) + timedelta(days=age)
            cache = self.cache(None, seed=self.seed)
            self.assertEqual(cache._last_complete_counts, self.seed["counts"] if age == 14 else {})
            self.assertEqual(cache.metadata()["counts"], {})

    def test_expired_readers_return_immediately_and_share_one_revalidation(self):
        started, release = threading.Event(), threading.Event()

        def blocked():
            started.set()
            release.wait(5)
            return {**self.markets, "上櫃": []}

        loader = Mock()
        loader.side_effect = lambda: self.markets if loader.call_count == 1 else blocked()
        quotes = self.cache(loader)
        first = self.settle(quotes)
        self.advance(59)
        self.assertEqual(quotes.metadata()["state"], "live")
        quotes.read()
        self.assertEqual(loader.call_count, 1)
        self.advance(1)
        with ThreadPoolExecutor(max_workers=8) as pool:
            try:
                requests = [pool.submit(quotes.snapshot) for _ in range(24)]
                self.assertTrue(started.wait(2))
                for future in requests:
                    rows, meta = future.result(timeout=1)
                    self.assertEqual(meta["state"], "refreshing")
                    self.assertEqual(rows, self.markets)
                self.assertEqual(loader.call_count, 2)
            finally:
                release.set()
        failed = self.settle(quotes)
        self.assertEqual(failed["state"], "fallback")
        self.assertEqual(failed["failed_markets"], ["上櫃"])
        self.assertEqual(failed["fetched_at"], first["fetched_at"])

    def test_failures_do_not_change_prices_or_duration_since_last_success(self):
        attempts = [self.markets, TimeoutError(), {**self.markets, "上市": []},
                    {**self.markets, "上櫃": self.markets["上櫃"][:-1]}, self.markets]
        loader = Mock(side_effect=attempts)
        cache = self.cache(loader)
        first = self.settle(cache)
        self.advance(60)
        for call, failed in enumerate((["上市", "上櫃"], ["上市"], ["上櫃"]), start=2):
            meta = self.settle(cache)
            self.assertEqual((meta["state"], meta["failed_markets"]), ("fallback", failed))
            self.assertEqual(meta["fetched_at"], first["fetched_at"])
            self.assertEqual(meta["age_seconds"], self.elapsed)
            self.advance(14)
            self.assertEqual(cache.read(), self.markets)
            self.assertEqual(loader.call_count, call)
            self.advance(1)
        recovered = self.settle(cache)
        self.assertEqual(recovered["state"], "live")
        self.assertEqual(recovered["age_seconds"], 0)
        self.assertNotEqual(recovered["fetched_at"], first["fetched_at"])

    def test_partial_new_day_displaces_yesterday_and_repeated_truncation_is_not_recovery(self):
        self.now = datetime(2026, 12, 23, 13, 0, tzinfo=daily.TAIPEI)
        fresh = self.next_day("2026-12-23")
        short = {**fresh, "上櫃": fresh["上櫃"][:800]}
        loader = Mock(side_effect=[fresh, short, short, self.markets, fresh])
        cache = self.cache(loader, seed=self.seed)
        self.assertEqual(self.settle(cache)["as_of"], "2026-12-22")
        self.advance(3600)
        for _ in range(3):
            meta = self.settle(cache)
            self.assertEqual(meta["as_of"], "2026-12-23")
            self.assertEqual(meta["counts"], {"上市": 1378})
            self.assertIsNone(meta["fetched_at"])
            self.assertEqual(set(cache.read()), {"上市"})
            self.advance(15)
        self.assertEqual(self.settle(cache)["state"], "live")
        self.assertEqual(cache.read(), fresh)

    def test_yesterdays_data_expires_at_next_session_cutoff_including_holidays(self):
        self.now = datetime(2026, 12, 23, 14, 59, tzinfo=daily.TAIPEI)
        quotes = self.cache(lambda: self.markets, seed=self.seed)
        self.assertEqual(quotes.metadata()["state"], "seed")
        self.advance(60)
        self.assertEqual(self.settle(quotes)["state"], "unavailable")
        self.assertEqual(quotes.read(), {})
        self.assertEqual(self.cache(None, seed=self.seed).metadata()["counts"], {})

        # Thursday's close survives the Friday holiday and weekend.
        self.now = datetime(2026, 12, 24, 16, tzinfo=daily.TAIPEI)
        thursday = self.next_day("2026-12-24")
        quotes = self.cache(lambda: thursday, seed=self.seed)
        self.assertEqual(self.settle(quotes)["state"], "live")
        self.now = datetime(2026, 12, 28, 14, 59, tzinfo=daily.TAIPEI)
        self.assertEqual(quotes.metadata()["as_of"], "2026-12-24")
        self.advance(60)
        self.assertEqual(quotes.metadata()["state"], "unavailable")

    def test_public_apis_share_exact_quote_metadata_and_keep_handoff_strict(self):
        loader = Mock(side_effect=[{**self.markets, "上櫃": []}, self.markets])
        quotes = self.cache(loader, seed=self.seed)
        expected = self.settle(quotes)
        self.assertEqual(expected["state"], "fallback")
        self.assertEqual(expected["failed_markets"], ["上櫃"])
        self.assertEqual(expected["fetched_at"], self.seed["fetched_at"])

        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(market_history, "DISK", directory))
        for target in ("market_insights.datetime", "insight_cache.datetime"):
            clock = self.enterContext(patch(target, wraps=datetime))
            clock.now.side_effect = lambda *args: self.now
        names = json.loads(Path("stock_names_seed.json").read_text(encoding="utf8"))
        service = market.MarketInsightsService(names_seed=names, quote_cache=quotes)
        service._listed_companies = Mock(return_value=[])
        service._tpex_companies = Mock(return_value=[])
        service._fetch_json = Mock(side_effect=AssertionError("unexpected exchange fetch"))
        feeds = [feed["name"] for feed in market.RSS_SOURCES.values()]
        service._recent_news = Mock(return_value={
            "successful_sources": feeds, "unavailable_sources": [],
            "items": [{"title": name + "公布財報", "published_ts": self.now.timestamp(), "source": feeds[0]}
                      for name in ("台積電", "台達電", "聯電", "鴻海", "聯發科")],
        })
        cache = OverviewCache(service.overview, lambda: self.elapsed, quote_cache=quotes)
        self.enterContext(patch.object(api, "overview_cache", cache))
        self.enterContext(patch.object(api, "market_insights", service))
        app = FastAPI()
        app.include_router(api.router)
        client = self.enterContext(TestClient(app))
        for state in ("fallback", "live"):
            if state == "live":
                self.advance(15)
                expected = self.settle(quotes)
            self.assertEqual(expected["state"], state)
            overview = client.get("/api/market-insights").json()
            self.assertEqual(overview["status"], "success")
            self.assertNotIn("_quote_snapshot", overview)
            self.assertEqual(overview["data"]["quote_snapshot"], expected)
            self.assertEqual(overview["data"]["industries"]["as_of"], expected["as_of"])
            handoff = client.get("/api/market-insights?cached_only=true").json()
            self.assertNotIn("_quote_snapshot", handoff)
            self.assertNotIn("quote_snapshot", handoff["data"])
            self.assertTrue(boot.valid_snapshot(handoff, "handoff", self.now))
            for period in ("1d", "5d", "1m", "ytd"):
                result = client.get("/api/market-heatmap", params={"period": period}).json()
                self.assertEqual(result["status"], "success")
                data = result["data"]
                self.assertEqual(data["quote_snapshot"], expected)
                self.assertEqual(data["as_of"], expected["as_of"])
                self.assertEqual(data["coverage"]["excluded_markets"], [])
                self.assertEqual(data["coverage"]["missing_history"], [])
                self.assertEqual(len(data["items"]), 1941)

        # Newer TWSE data must invalidate both cached views before the TPEx report arrives.
        fresh = self.next_day("2026-12-23")
        loader.side_effect = [{**fresh, "上櫃": self.markets["上櫃"]}, fresh]
        self.now = datetime(2026, 12, 23, 14, tzinfo=daily.TAIPEI)
        self.elapsed += 60
        for status, excluded in (("partial", ["上櫃"]), ("success", [])):
            expected = self.settle(quotes)
            self.assertEqual(expected["as_of"], "2026-12-23")
            overview = client.get("/api/market-insights").json()
            heatmap = client.get("/api/market-heatmap").json()
            for payload in (overview, heatmap):
                self.assertEqual(payload["status"], status)
                self.assertEqual(payload["data"]["quote_snapshot"], expected)
            for group in (overview["data"]["industries"], heatmap["data"]):
                self.assertEqual(group["as_of"], expected["as_of"])
                self.assertEqual(group["coverage"]["excluded_markets"], excluded)
            self.advance(15)
        self.assertEqual(loader.call_count, 4)
        service._fetch_json.assert_not_called()
