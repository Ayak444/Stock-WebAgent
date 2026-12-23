"""Offline checks for the warmed homepage and automatic US close schedule."""
import asyncio
from datetime import date, datetime
import gzip
import json
import re
import unittest
from unittest.mock import AsyncMock, Mock, patch
from zoneinfo import ZoneInfo

from starlette.datastructures import Headers

import async_data_provider as feeds
from cache_layer import MemoryCache
from market_provenance import session_close_hhmm
from static_assets import home_response
import us_market_calendar as nyse


class FirstVisit(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.board = {
            name: dict(price=100, previous_close=100, change=0, pct_change=0, available=True,
                       history=[[1700000000, 100], [1700086400, 100]],
                       as_of="2023-11-15T22:13:20+00:00", session="close", source="fixture")
            for name in feeds._MACRO_TICKERS.values()
        }
        self.cache = MemoryCache()
        self.enterContext(patch.object(feeds.cache_manager, "memory_cache", self.cache))

    def test_public_board_requires_anonymous_copy_request(self):
        import main

        def read(query="", **headers):
            return main.public_board(Mock(headers=Headers(headers), url=Mock(query=query)))

        flag = {"x-board-copy": "1"}
        for params in ({}, dict(flag, query="q=1"), dict(flag, cookie="test"), dict(flag, authorization="test")):
            denied = read(**params)
            self.assertEqual(denied.status_code, 403)
            self.assertEqual(denied.headers["cache-control"], "no-store")
        self.assertEqual(read(**flag).status_code, 503)
        self.board["台灣加權"]["unexpected"] = "not-for-cache"
        with patch.object(main, "cached_macro_snapshot", return_value=self.board):
            copy = read(**flag)
        self.assertEqual(copy.status_code, 200)
        self.assertNotIn(b"not-for-cache", copy.body)
        self.assertIn(f'data-copied-at="{copy.headers["x-board-time"]}"'.encode(), copy.body)
        self.assertEqual(set(copy.headers["vary"].lower().split(", ")),
                         {"accept-encoding", "x-board-copy", "cookie", "authorization"})

    def test_only_complete_fresh_market_board_embedded(self):
        self.assertIsNone(feeds.cached_macro_snapshot())
        self.cache.set("macro_indices", self.board)
        with patch.object(feeds, "is_stale", return_value=False):
            self.assertIs(feeds.cached_macro_snapshot(), self.board)
            for invalid in (dict(previous_close=None), dict(history=[]), dict(stale=True),
                            dict(available=False), dict(change=None), dict(pct_change=None)):
                with self.subTest(invalid=invalid), patch.dict(self.board["台灣加權"], invalid):
                    self.assertIsNone(feeds.cached_macro_snapshot())
            self.cache.set("macro_indices", dict(list(self.board.items())[1:]))
            self.assertIsNone(feeds.cached_macro_snapshot())
        self.cache.set("macro_indices", self.board)
        with patch.object(feeds, "is_stale", return_value=True):
            self.assertIsNone(feeds.cached_macro_snapshot())

    async def test_warmup_recovers_and_readers_use_cached_board_during_next_refresh(self):
        provider = feeds.AsyncDataProvider()
        entered, release = asyncio.Event(), asyncio.Event()

        async def fetch(symbol, name, *args):
            entered.set()
            await release.wait()
            return self.board[name]

        provider._fetch_macro_symbol = AsyncMock(side_effect=fetch)
        self.cache.set("macro_indices", self.board)
        ready = asyncio.Event()
        with patch.object(feeds, "is_stale", return_value=False):
            task = asyncio.create_task(feeds.maintain_macro(provider, ready))
            try:
                await asyncio.wait_for(entered.wait(), 1)
                self.assertFalse(ready.is_set())
                readers = await asyncio.wait_for(asyncio.gather(*(
                    provider.get_macro_indices() for _ in range(8)
                )), 1)
                self.assertTrue(all(data is self.board for data in readers))
                release.set()
                await asyncio.wait_for(ready.wait(), 1)
                self.assertEqual(provider._fetch_macro_symbol.await_count, 8)
                self.assertEqual(feeds.cached_macro_snapshot(), self.board)
            finally:
                release.set()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def test_failed_warmup_retries_before_setting_ready(self):
        ready = asyncio.Event()
        provider = Mock(get_macro_indices=AsyncMock(side_effect=[TimeoutError(), self.board]))
        with patch.object(feeds, "cached_macro_snapshot", return_value=self.board), \
                patch.object(feeds.asyncio, "sleep", AsyncMock(side_effect=[None, asyncio.CancelledError()])):
            with self.assertRaises(asyncio.CancelledError):
                await feeds.maintain_macro(provider, ready)
        self.assertTrue(ready.is_set())
        self.assertEqual(provider.get_macro_indices.await_count, 2)
        provider.get_macro_indices.assert_awaited_with(refresh=True)

    async def test_partial_board_retry_schedule_and_api_status(self):
        import main
        partial = dict(self.board)
        partial.pop("台灣加權")
        provider = Mock(get_macro_indices=AsyncMock())
        ready = asyncio.Event()
        waits = []

        async def pause(delay):
            waits.append((delay, ready.is_set()))
            if len(waits) == 4:
                raise asyncio.CancelledError()

        with patch.object(feeds, "is_stale", return_value=False), \
                patch.object(main, "get_async_provider", AsyncMock(return_value=provider)):
            for board, expected in [(partial, "partial"), (self.board, "success")]:
                provider.get_macro_indices.return_value = board
                self.assertEqual(await main.macro_data(), {"status": expected, "data": board})
            provider.get_macro_indices.reset_mock()
            boards = iter([partial, partial, partial, self.board])

            def refresh(*, refresh):
                self.assertTrue(refresh)
                self.cache.set("macro_indices", next(boards))

            provider.get_macro_indices.side_effect = refresh
            with patch.object(feeds.asyncio, "sleep", side_effect=pause):
                with self.assertRaises(asyncio.CancelledError):
                    await feeds.maintain_macro(provider, ready)
            self.assertEqual(waits, [(0.5, False), (2, False), (10, False), (36, True)])

    def test_warm_home_reuses_gzip_only_for_matching_snapshot(self):
        import static_assets as assets
        assets.warm_home(self.board)
        hits = assets._home_bytes.cache_info().hits
        same = home_response(Headers({"accept-encoding": "gzip"}), self.board)
        self.assertEqual(assets._home_bytes.cache_info().hits, hits + 1)
        self.board["台灣加權"]["price"] = 101
        changed = home_response(Headers({"accept-encoding": "gzip"}), self.board)
        self.assertNotEqual(same.body, changed.body)

    def test_shell_inline_assets_data_escape_gzip_and_no_cross_request_leak(self):
        payload = "</script><script>alert('unexpected')</script>"
        self.board["日經 225"]["source"] = payload
        zipped = home_response(Headers({"accept-encoding": "gzip"}), self.board)
        plain = home_response(Headers({"accept-encoding": "gzip;q=0"}), self.board)
        self.assertNotIn("content-encoding", plain.headers)
        self.assertEqual(zipped.headers["content-encoding"], "gzip")
        self.assertEqual(gzip.decompress(zipped.body), plain.body)
        html = plain.body.decode()
        self.assertIn("no-store", zipped.headers["cache-control"])
        self.assertEqual(zipped.headers["vary"], "Accept-Encoding")
        self.assertNotIn(payload, html)
        self.assertNotIn('<script defer src="/static/', html)
        self.assertNotIn('<link rel="stylesheet" href="/static/', html)
        self.assertIn("function fetchRankings()", html)
        marker = r'id="initial-macro">([^<]*)</script>'
        self.assertEqual(json.loads(re.search(marker, html)[1]), self.board)
        self.assertIsNone(json.loads(re.search(marker, home_response(Headers(), None).body.decode())[1]))


NYSE = """
<p>All NYSE markets observe U.S. holidays as listed below for 2027, 2028, and 2029.</p>
<p>Each market will close early at 1:00 p.m. (1:15 p.m. for eligible options) on
Monday, July 3, 2028, and July 3, 2029.</p>
<p>Each market will close early at 1:00 p.m. on Friday, November 26, 2027,
November 24, 2028, and November 23, 2029, respectively (the day after Thanksgiving).</p>
<p>Each market will close early at 1:00 p.m. on Monday, December 24, 2029.</p>
"""


class CloseCalendar(unittest.IsolatedAsyncioTestCase):
    def test_reject_incomplete_wrong_year_or_unexpected_dates(self):
        for invalid in ("", NYSE.replace("July 3, 2029", "July 4, 2029"),
                        NYSE.replace("November 23", "November 24"),
                        NYSE.replace("December 24, 2029", ""),
                        NYSE.replace("1:00 p.m.", "1:15 p.m.")):
            with self.subTest(case=invalid), self.assertRaises(ValueError):
                nyse.parse_calendar(invalid, 2027)
        with self.assertRaises(ValueError):
            nyse.parse_calendar(NYSE, 2030)

    async def test_new_year_dst_and_retention_on_timeout_or_empty_feed(self):
        days = nyse.parse_calendar(NYSE * 2, 2027)
        self.assertEqual(len(days), 6)
        old = nyse._BUNDLED | {date(2028, 12, 21)}
        with patch.object(nyse, "_snapshot", (old, None)), \
                patch.object(nyse, "_download", side_effect=[days, TimeoutError(), frozenset()]), \
                patch.object(nyse.asyncio, "sleep", AsyncMock(
                    side_effect=[None, None, asyncio.CancelledError()])) as pause:
            self.assertEqual(nyse.status()["source"], "bundled")
            with self.assertRaises(asyncio.CancelledError):
                await nyse.maintain()
            self.assertEqual([c.args[0] for c in pause.await_args_list], [86400, 3600, 3600])
            self.assertFalse(nyse.is_early_close(date(2028, 12, 21)))
            self.assertTrue(nyse.is_early_close(date(2026, 12, 24)))
            self.assertEqual(nyse.status()["source"], nyse.URL)
            self.assertIn(2029, nyse.status()["years"])
            self.assertIsNotNone(nyse.status()["updated_at"])
            for month, day in [(7, 3), (11, 23), (12, 24)]:
                local = datetime(2029, month, day, 13, tzinfo=ZoneInfo("America/New_York"))
                for symbol in ("TSM", "NVDA"):
                    self.assertEqual(session_close_hhmm(symbol, local), 1300)
                self.assertEqual(session_close_hhmm("NVDA", local.replace(day=day - 1)), 1600)
