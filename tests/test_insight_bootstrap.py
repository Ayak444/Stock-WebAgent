"""Offline deploy handoff, validation, and cold-reader tests."""
import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

import insight_bootstrap as boot
from insight_cache import OverviewCache
import insights_api
from scripts import build_insight_snapshot as build


NOW = datetime(2025, 8, 1, 10, tzinfo=timezone.utc)


def snapshot(age=10):
    stamp = NOW - timedelta(seconds=age)
    day = stamp.date().isoformat()
    feeds = [feed["name"] for feed in boot.RSS_SOURCES.values()]
    markets = ["上市", "上櫃"]
    industries = {
        "coverage": {"as_of": day, "included_markets": markets, "excluded_markets": [],
                     "market_dates": dict.fromkeys(markets, day), "profile_snapshots": {}},
        "as_of": day, "market": "上市、上櫃", "ranking_method": "mean",
        "source": "臺灣證券交易所、證券櫃檯買賣中心",
        "items": [{"industry_code": str(i), "industry": f"group{i}", "average_change": 1.5,
                   "median_change": 1.0, "company_count": 6, "advancers": 4, "decliners": 2,
                   "leaders": [{"ticker": str(1000 + 10*i + j), "name": "stock", "pct_change": 2.0}
                               for j in range(3)]} for i in range(10)],
    }
    trending = {
        "items": [{"ticker": str(2000+i), "name": "stock", "mention_count": 3, "source_count": 1,
                   "sources": [feeds[0]], "heat_score": 3.5, "latest_headline": "example",
                   "latest_link": "https://example.org/"} for i in range(5)],
        "sources": feeds, "unavailable_sources": [], "article_count": 30, "ranking_method": "heat",
    }
    return {"status": "success", "data": {"industries": industries, "trending": trending},
            "unavailable": [], "cache": {"generated_at": stamp.isoformat()}}


class BootstrapTests(unittest.IsolatedAsyncioTestCase):
    def test_requires_recent_complete_two_market_public_rankings(self):
        for origin, seconds in (("build", 600), ("handoff", 180)):
            self.assertTrue(boot.valid_snapshot(snapshot(seconds-1), origin, NOW))
            for age in (-1, seconds):
                self.assertFalse(boot.valid_snapshot(snapshot(age), origin, NOW))
        for field, bad in (
            ("status", "partial"), ("cache.age_seconds", 200), ("cache.state", "stale"),
            ("cache.generated_at", "2025-08-01T10:00:00"), ("cache.degradation", {}),
            ("data.industries.coverage.included_markets", ["上市"]),
            ("data.industries.coverage.market_dates.上櫃", "2025-07-31"),
            ("data.industries.coverage.profile_snapshots", {"上市": "2025-08-02"}),
            ("data.industries.source", "臺灣證券交易所"), ("data.industries.items", []),
            ("data.trending.sources", []), ("data.trending.unavailable_sources", ["feed"]),
            ("data.trending.private", "unexpected"),
        ):
            with self.subTest(field=field):
                source = snapshot()
                target = source
                *path, attr = field.split(".")
                for name in path:
                    target = target[name]
                target[attr] = bad
                self.assertFalse(boot.valid_snapshot(source, "handoff", NOW))

    def test_handoff_only_contacts_literal_host_without_redirects(self):
        with patch.object(boot.os, "getenv", return_value="another.example.org") as env, \
                patch.object(boot.requests, "Session") as session:
            self.assertIsNone(boot.load_handoff())
            session.assert_not_called()
            env.return_value = boot.HANDOFF_HOST
            client = session.return_value.__enter__.return_value
            response = client.get.return_value.__enter__.return_value
            response.headers = {}
            response.status_code = 302
            self.assertIsNone(boot.load_handoff())
            response.iter_content.assert_not_called()
            self.assertFalse(client.trust_env)
            self.assertEqual(client.get.call_args.args, (
                f"https://{boot.HANDOFF_HOST}/api/market-insights?cached_only=true",))
            self.assertFalse(client.get.call_args.kwargs["allow_redirects"])
            response.status_code = 200
            response.iter_content.return_value = [b"x" * (boot.MAX_BYTES + 1)]
            self.assertIsNone(boot.load_handoff())
            response.iter_content.return_value = [json.dumps(snapshot()).encode()]
            self.assertEqual(boot.load_handoff(), snapshot())

    def test_optional_build_replaces_old_artifact_and_survives_errors(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "market-insights.json"
            with patch.object(build, "BUILD_FILE", path), patch.object(boot, "BUILD_FILE", path), \
                    patch.object(build.market_insights, "overview", side_effect=[snapshot(), TimeoutError()]), \
                    patch.object(build, "datetime") as clock:
                clock.now.return_value = NOW
                build.main()
                self.assertTrue(boot.valid_snapshot(boot.load_build(), "build", NOW))
                build.main()
                self.assertIsNone(boot.load_build())

    async def test_cache_only_miss_never_starts_upstream_work(self):
        loader = Mock()
        with patch.object(insights_api, "overview_cache", OverviewCache(loader)):
            response = await insights_api.get_market_insights(cached_only=True)
        self.assertEqual(response.status_code, 204)
        loader.assert_not_called()

    async def test_incompatible_import_and_early_wakeup_still_wait_for_live_quotes(self):
        release = threading.Event()
        live = snapshot()
        live["data"]["industries"]["source"] = "臺灣證券交易所 MI_INDEX、證券櫃檯買賣中心 OpenAPI"
        quotes = Mock()
        quotes.metadata.return_value = {
            "as_of": live["data"]["industries"]["as_of"], "counts": {"上市": 1378, "上櫃": 978},
            "sources": {"上市": "臺灣證券交易所 MI_INDEX", "上櫃": "證券櫃檯買賣中心 OpenAPI"},
        }
        loader = Mock(side_effect=lambda: live if release.wait(4) else None)
        cache = OverviewCache(loader, quote_cache=quotes)
        flight = cache.refresh_if_due("startup")
        with patch.object(insights_api, "overview_cache", cache), \
                patch("insight_cache.datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            try:
                readers = [asyncio.create_task(insights_api.get_market_insights()) for _ in range(2)]
                await asyncio.sleep(0)
                cache._import_snapshot("handoff", snapshot)
                self.assertEqual(cache._trigger, "handoff")
                self.assertIsNone(cache.cached_only())
                self.assertFalse(cache._ready.done())
                # Simulate a signal sent just before the old ranking became incompatible.
                # Cancel only after both readers have moved past the completed
                # ready signal and are waiting on the live flight. A fixed sleep
                # races asyncio.wait_for on slower Windows event loops.
                waiting = asyncio.Event()
                readers_on_flight = set()
                wrap = asyncio.wrap_future

                def track_flight(signal, *args, **kwargs):
                    if signal is flight:
                        readers_on_flight.add(asyncio.current_task())
                        if readers_on_flight.issuperset(readers):
                            waiting.set()
                    return wrap(signal, *args, **kwargs)

                with patch.object(asyncio, "wrap_future", track_flight):
                    cache._ready.set_result(None)
                    await asyncio.wait_for(waiting.wait(), 1)
                self.assertFalse(any(task.done() for task in readers))
                readers[0].cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await readers[0]
                self.assertFalse(flight.done())
            finally:
                release.set()
                await asyncio.wrap_future(flight)
            result = await asyncio.wait_for(readers[1], 1)
            self.assertEqual(result["cache"]["trigger"], "startup")
            self.assertEqual(result["data"], live["data"])
            loader.assert_called_once()

    async def test_incompatible_result_retry_uses_one_deadline_and_shields_live_refresh(self):
        release = threading.Event()
        cache = OverviewCache(lambda: snapshot() if release.wait(4) else None, quote_cache=Mock())
        flight = cache.refresh_if_due("startup")
        try:
            with patch("insight_cache.SNAPSHOT_DEADLINE_SECONDS", -1.95), \
                    patch.object(cache, "_get_once", wraps=cache._get_once) as attempt:
                self.assertIsNone(await asyncio.wait_for(cache.get(), 1))
                self.assertEqual(attempt.await_count, 2)
                self.assertEqual(attempt.await_args_list[0], attempt.await_args_list[1])
                self.assertFalse(flight.done())
                self.assertFalse(cache._ready.cancelled())
        finally:
            release.set()
            await asyncio.wrap_future(flight)

    async def test_import_releases_already_waiting_readers_then_live_wins(self):
        release = threading.Event()
        live = snapshot()
        live["data"]["trending"]["article_count"] = 50
        cache = OverviewCache(lambda: live if release.wait(4) else None)
        flight = cache.refresh_if_due("startup")
        try:
            readers = [asyncio.create_task(cache.get()) for _ in range(4)]
            await asyncio.sleep(0)
            self.assertTrue(all(not task.done() for task in readers))
            with patch("insight_cache.datetime", wraps=datetime) as clock:
                clock.now.return_value = NOW
                cache._import_snapshot("handoff", snapshot)
                results = await asyncio.wait_for(asyncio.gather(*readers), 1)
            self.assertFalse(flight.done())
            for result in results:
                self.assertEqual(result["cache"]["trigger"], "handoff")
                self.assertEqual(result["cache"]["generated_at"], snapshot()["cache"]["generated_at"])
        finally:
            release.set()
            await asyncio.wrap_future(flight)
        with patch("insight_cache.datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            cache._import_snapshot("build", snapshot)
        self.assertEqual(cache.cached_only()["cache"]["trigger"], "startup")
        self.assertEqual(cache.cached_only()["data"], live["data"])

    def test_initial_age_is_not_reset_on_import_or_reimport(self):
        with patch("insight_cache.datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            for origin, seconds in (("build", 600), ("handoff", 180)):
                monotonic = Mock(return_value=0)
                cache = OverviewCache(Mock(), monotonic)
                cache._import_snapshot(origin, lambda: snapshot(seconds-1))
                cache._import_snapshot(origin, lambda: snapshot(seconds-0.5))
                self.assertEqual(cache.cached_only()["cache"]["age_seconds"], seconds-1)
                monotonic.return_value = 1
                self.assertIsNone(cache.cached_only())

    def test_disk_snapshot_is_public_atomic_and_keeps_the_last_good_revision(self):
        with TemporaryDirectory() as tmp, patch.object(boot, "datetime", wraps=datetime) as clock, \
                patch.object(boot, "DISK_FILE", Path(tmp) / "runtime.json"):
            clock.now.return_value = NOW
            first = snapshot()
            first["cache"]["diagnostics"] = "internal"
            self.assertTrue(boot.save_disk(first))
            self.assertEqual(boot.load_disk(), snapshot())
            self.assertFalse(boot.save_disk(snapshot(11)))
            self.assertFalse(boot.save_disk(snapshot(180)))
            invalid = snapshot(5)
            invalid["data"]["trending"]["private"] = "unexpected"
            self.assertFalse(boot.save_disk(invalid))
            with patch.object(boot.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    boot.save_disk(snapshot(1))
            self.assertEqual(boot.load_disk(), snapshot())
            self.assertEqual(list(Path(tmp).iterdir()), [boot.DISK_FILE])
            boot.DISK_FILE.write_bytes(b"{")
            self.assertIsNone(boot.load_disk())
