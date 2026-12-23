"""Offline coverage for the complete public overview and its refresh lifecycle."""
import asyncio
import os
import threading
import unittest
from unittest.mock import AsyncMock, Mock, patch

import insights_api
from insight_cache import OverviewCache


def report(day="2024-11-15", *, otc=True, news=True):
    markets = ["上市", "上櫃"] if otc else ["上市"]
    return {
        "status": "success", "unavailable": [],
        "data": {
            "industries": {
                "items": [{"industry": "半導體業"}], "source": "exchange",
                "coverage": {"as_of": day, "included_markets": markets,
                             "excluded_markets": [] if otc else ["上櫃"],
                             "market_dates": dict.fromkeys(markets, day),
                             "profile_snapshots": {"上市": day}},
            },
            "trending": {"items": [{"ticker": "2330"}],
                         "unavailable_sources": [] if news else ["feed"]},
        },
    }


class OverviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Mock(return_value=0)

    async def test_render_lifespan_joins_overview_starts_warmup_and_stops_task(self):
        import main
        for marker in ({}, {"RENDER": "true"}, {"RENDER_GIT_COMMIT": "test"}, {"RENDER_GIT_COMMIT": "timeout"}):
            timeout = marker.get("RENDER_GIT_COMMIT") == "timeout"
            order = []
            started = asyncio.Event()
            stopped = asyncio.Event()

            async def maintain():
                order.append("overview")
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    stopped.set()

            workers = set()

            async def worker(name):
                workers.add(name)
                try:
                    await asyncio.Event().wait()
                finally:
                    workers.remove(name)

            async def macro(provider, ready):
                order.append("macro")
                if not timeout:
                    ready.set()
                await worker("macro")

            cache = Mock(maintain=maintain, get=AsyncMock(return_value=None))
            with self.subTest(marker=marker), patch.dict(os.environ, marker, clear=True), \
                    patch.object(insights_api, "overview_cache", cache), \
                    patch.object(main, "MACRO_STARTUP_SECONDS", .05 if timeout else 1), \
                    patch("static_assets.warm_home", side_effect=lambda board: order.append("gzip")), \
                    patch.object(main, "maintain_macro", macro), \
                    patch.object(main.us_market_calendar, "maintain", lambda: worker("calendar")), \
                    patch.object(main, "warm_heatmap", Mock()), \
                    patch.object(main, "get_async_provider", AsyncMock()), \
                    patch.object(main, "initialize_websocket_system", AsyncMock()), \
                    patch.object(main, "shutdown_websocket_system", AsyncMock()), \
                    patch.object(main, "close_async_provider", AsyncMock()), \
                    patch.object(main, "job_runner", AsyncMock()), \
                    patch.object(main, "_schedule_jobs", AsyncMock()):
                async with main.lifespan(main.app):
                    await asyncio.sleep(0)
                    self.assertEqual(started.is_set(), bool(marker))
                    self.assertEqual(cache.get.await_count, int(bool(marker)))
                    self.assertEqual(order, ["macro", "gzip", "overview"] if marker else [])
                    self.assertEqual(workers, {"macro", "calendar"} if marker else set())
                self.assertEqual(stopped.is_set(), bool(marker))
                self.assertFalse(workers)

    async def test_render_startup_deadline_does_not_cancel_live_refresh(self):
        import main
        release = threading.Event()
        loader = Mock(side_effect=lambda: report() if release.wait(3) else None)
        cache = OverviewCache(loader, self.clock)
        loop = asyncio.get_running_loop()
        with patch.object(insights_api, "overview_cache", cache):
            flight = cache.refresh_if_due("startup")
            try:
                await asyncio.wait_for(main._await_overview(loop.time() + .025), 1)
                self.assertFalse(flight.done())
            finally:
                release.set()
                await asyncio.wrap_future(flight)
            self.assertEqual((await cache.get())["status"], "success")
            loader.assert_called_once()
        with patch.object(insights_api.overview_cache, "get", AsyncMock(side_effect=ValueError())) as read:
            await main._await_overview(loop.time() - 1)
            read.assert_not_called()
            await main._await_overview(loop.time() + 1)
            read.assert_awaited_once()

    async def test_slow_heatmap_is_off_loop_and_does_not_overlap(self):
        import main
        loop = asyncio.get_running_loop()
        started = asyncio.Event()
        release = threading.Event()
        threads = []

        def warm(service):
            threads.append(threading.get_ident())
            loop.call_soon_threadsafe(started.set)
            release.wait(3)

        with patch.object(main, "warm_heatmap", warm), patch.object(main, "HEATMAP_REFRESH_SECONDS", .01):
            task = asyncio.create_task(main._maintain_heatmap())
            try:
                await asyncio.wait_for(started.wait(), 1)
                await asyncio.sleep(.04)
                self.assertEqual(len(threads), 1)
                self.assertNotEqual(threads[0], threading.get_ident())
                started.clear()
                release.set()
                await asyncio.wait_for(started.wait(), 1)
            finally:
                release.set()
                await main._stop_market_warmup(task)
            self.assertTrue(task.cancelled())

    async def test_cold_readers_share_warmup_despite_cancellation(self):
        release = threading.Event()
        loader = Mock(side_effect=lambda: report() if release.wait(3) else None)
        cache = OverviewCache(loader, self.clock)
        warming = asyncio.create_task(cache.maintain())
        requests = [asyncio.create_task(cache.get()) for _ in range(6)]
        try:
            await asyncio.sleep(0)
            requests[0].cancel()
            with self.assertRaises(asyncio.CancelledError):
                await requests[0]
        finally:
            release.set()
            warming.cancel()
            await asyncio.gather(warming, return_exceptions=True)
        results = await asyncio.gather(*requests[1:])
        self.assertTrue(all(x["cache"]["trigger"] == "startup" for x in results))
        results[0]["data"]["industries"]["items"].clear()
        self.assertEqual((await cache.get())["data"], report()["data"])
        loader.assert_called_once_with()

    async def test_same_session_partial_does_not_extend_age_then_recovers(self):
        loader = Mock(side_effect=[report(), report(otc=False, news=False), report()])
        cache = OverviewCache(loader, self.clock)
        await cache.get()
        self.clock.return_value = cache.FRESH
        await asyncio.wrap_future(cache.refresh_if_due("periodic"))
        stale = await cache.get()
        self.assertEqual(stale["status"], "partial")
        self.assertEqual(stale["data"], report()["data"])
        self.assertEqual(stale["cache"]["age_seconds"], cache.FRESH)
        self.assertEqual(stale["cache"]["degradation"]["excluded_markets"], ["上櫃"])
        self.assertEqual(stale["cache"]["degradation"]["unavailable_sources"], ["feed"])
        self.clock.return_value += cache.RETRY
        await asyncio.wrap_future(cache.refresh_if_due("periodic"))
        self.assertEqual((await cache.get())["status"], "success")
        self.assertEqual(loader.call_count, 3)

    async def test_rollover_prefers_newer_partial_and_rejects_older_complete(self):
        newer = report("2024-11-18", otc=False)
        cache = OverviewCache(Mock(side_effect=[report(), newer, report()]), self.clock)
        await cache.get()
        self.clock.return_value = cache.FRESH
        await asyncio.wrap_future(cache.refresh_if_due())
        current = await cache.get()
        self.assertEqual(current["status"], "partial")
        self.assertEqual(current["data"], newer["data"])
        self.clock.return_value += cache.RETRY
        await asyncio.wrap_future(cache.refresh_if_due())
        current = await cache.get()
        self.assertEqual(current["data"], newer["data"])
        self.assertEqual(current["cache"]["degradation"]["reason"], "older_session")

    async def test_mixed_dates_and_missing_news_cannot_be_success(self):
        mixed = report()
        mixed["data"]["industries"]["coverage"]["market_dates"]["上櫃"] = "2024-11-14"
        for payload in (mixed, report(news=False)):
            cache = OverviewCache(lambda: payload, self.clock)
            self.assertEqual((await cache.get())["status"], "partial")

    async def test_refresh_keeps_reads_fast_but_hard_expiry_returns_503(self):
        release = threading.Event()

        def fail():
            release.wait(3)
            raise TimeoutError()

        loader = Mock(side_effect=[report(), None])
        cache = OverviewCache(loader, self.clock)
        await cache.get()
        loader.side_effect = fail
        self.clock.return_value = cache.FRESH
        with self.assertLogs("insight_cache", "ERROR"):
            flight = cache.refresh_if_due()
            try:
                result = await asyncio.wait_for(cache.get(), 1)
                self.assertEqual(result["cache"]["state"], "refreshing")
                self.assertIs(cache.refresh_if_due(), flight)
            finally:
                release.set()
                await asyncio.wrap_future(flight)
            self.assertEqual((await cache.get())["cache"]["state"], "stale")
            self.clock.return_value = cache.MAX_AGE
            with patch.object(insights_api, "overview_cache", cache):
                self.assertEqual((await insights_api.get_market_insights()).status_code, 503)
        self.assertIsNone(await cache.get())
        self.assertEqual(loader.call_count, 3)
        self.clock.return_value += cache.RETRY
        loader.side_effect = report
        self.assertEqual((await cache.get())["status"], "success")
