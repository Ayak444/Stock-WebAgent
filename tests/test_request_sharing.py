"""Offline coverage for concurrent market and RSS requests."""
import asyncio
import time
import unittest
from concurrent.futures import Future
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pandas as pd

from market_insights import MarketInsightsService
from market_routing import MarketRouter
from news_crawler import NewsCrawler


def bars():
    dates = pd.date_range(end=pd.Timestamp.now(tz='Asia/Taipei').normalize(), periods=4)
    return pd.DataFrame({'Open': 5, 'Close': 6, 'High': 7, 'Low': 4, 'Volume': 100}, index=dates)


class HistorySharingTests(unittest.IsolatedAsyncioTestCase):
    async def test_share_by_key_and_isolate_copies_including_cached_metadata(self):
        router = MarketRouter()
        router.yahoo = AsyncMock(return_value=bars())
        keys = [('A', 4), ('A', 4), ('B', 4), ('A', 5)]
        first, second, *_ = await asyncio.gather(*(router.history(None, *key) for key in keys))
        self.assertEqual(router.yahoo.await_count, 3)
        first.iloc[0, 0] = 99
        first.attrs['route']['failed_sources'].append('synthetic')
        cached = await router.history(None, 'A', 4)
        self.assertTrue(cached.attrs['route']['from_cache'])
        self.assertFalse(second.attrs['route']['from_cache'])
        for copy in (second, cached):
            self.assertEqual(copy.iloc[0, 0], 5)
            self.assertEqual(copy.attrs['route']['failed_sources'], [])
        self.assertEqual(next(reversed(router.cache)), ('A', 4))
        router.cache[('A', 4)] = (0, cached)
        await router.history(None, 'A', 4)
        self.assertEqual(router.yahoo.await_count, 4)

    async def test_failed_shared_lookup_retries(self):
        router = MarketRouter()
        router.yahoo = AsyncMock(side_effect=[ValueError('no rows'), bars()])
        first, second = await asyncio.gather(*(router.history(None, 'A', 4) for _ in range(2)))
        self.assertTrue(first.empty and second.empty)
        self.assertFalse((await router.history(None, 'A', 4)).empty)
        self.assertEqual(router.yahoo.await_count, 2)

    async def test_one_departure_preserves_fetch_last_departure_drains(self):
        for cancel_last in (True, False):
            router = MarketRouter()
            started, release, drained = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def slow(*args):
                started.set()
                try:
                    await release.wait()
                    return bars()
                finally:
                    await asyncio.sleep(0)
                    drained.set()

            router.yahoo = AsyncMock(side_effect=slow)
            one, two = [asyncio.create_task(router.history(None, 'A', 4)) for _ in range(2)]
            await asyncio.wait_for(started.wait(), 2)
            one.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await one
            self.assertFalse(drained.is_set())
            if cancel_last:
                two.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await two
            else:
                release.set()
                self.assertFalse((await two).empty)
            self.assertTrue(drained.is_set())
            self.assertFalse(router._flights)
            self.assertEqual(router.yahoo.await_count, 1)

    async def test_twse_cancels_siblings_before_propagating_failure(self):
        started, drained = asyncio.Event(), asyncio.Event()
        error = ValueError('upstream')

        async def fetch(url):
            if not started.is_set():
                started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    await asyncio.sleep(0)
                    drained.set()
            raise error

        with self.assertRaises(ValueError) as caught:
            await MarketRouter().twse(fetch, '2330.TW', 62)
        self.assertIs(caught.exception, error)
        self.assertTrue(drained.is_set())


class RSSSharingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch('news_crawler._feed_cache', {}))
        self.enterContext(patch('news_crawler._feed_flights', {}))

    def test_success_expires_empty_retries_and_callers_get_independent_articles(self):
        now = time.time()
        futures = [Future() for _ in range(3)]
        futures[0].set_result([])
        futures[1].set_result([dict(title='first', published_ts=now - 5)])
        futures[2].set_result([dict(title='replacement', published_ts=now - 5)])
        with patch('news_crawler.NEWS_EXECUTOR.submit', side_effect=futures) as submit, \
                patch('news_crawler.monotonic', return_value=10) as clock:
            def read():
                return NewsCrawler.fetch_all(['google_tw'])
            self.assertEqual(read(), [])
            result = read()
            result[0]['title'] = 'edited'
            clock.return_value = 309
            self.assertEqual(read()[0]['title'], 'first')
            self.assertEqual(submit.call_count, 2)
            clock.return_value = 310
            self.assertEqual(read()[0]['title'], 'replacement')
            self.assertEqual(submit.call_count, 3)

    def test_overlapping_news_and_overview_keep_limits_order_and_independent_articles(self):
        # Interleave the two consumers deterministically at their wait boundary.
        future = Future()
        sources = {'google_tw': {'name': 'test'}}
        deadlines = []
        overview = []

        def wait_for_feed(futures, timeout):
            deadlines.append(timeout)
            if len(deadlines) == 1:
                overview.extend(MarketInsightsService()._recent_news()['items'])
            else:
                now = time.time()
                future.set_result([{'title': str(i), 'published_ts': now - 10 + i} for i in range(3)])

        with patch('news_crawler.RSS_SOURCES', sources), patch('market_insights.RSS_SOURCES', sources), \
                patch('news_crawler.NEWS_EXECUTOR.submit', return_value=future) as submit, \
                patch('news_crawler.wait', side_effect=wait_for_feed):
            news = NewsCrawler.fetch_all(limit_per_source=2)
        submit.assert_called_once_with(NewsCrawler.fetch_rss, 'google_tw', 100, 4)
        self.assertEqual(deadlines, [12, 8])
        self.assertEqual([row['title'] for row in news], ['1', '0'])
        self.assertEqual([row['title'] for row in overview], ['2', '1', '0'])
        news[0]['title'] = 'changed'
        self.assertEqual(overview[1]['title'], '1')

    def test_deadline_preserves_shared_work_and_failure_can_retry(self):
        first, retry = Future(), Future()
        retry.set_result([{'title': 'fresh'}])
        with patch('news_crawler.NEWS_EXECUTOR.submit', side_effect=[first, retry]) as submit:
            def read():
                return NewsCrawler.fetch_feeds(['google_tw'], 1, deadline=0)['google_tw']

            self.assertEqual(read(), [])
            self.assertFalse(first.cancelled())
            self.assertEqual(read(), [])
            self.assertEqual(submit.call_count, 1)
            first.set_exception(RuntimeError('offline'))
            self.assertEqual(read(), [{'title': 'fresh'}])
            self.assertEqual(submit.call_count, 2)

    def test_malformed_later_entry_does_not_erase_earlier_article(self):
        feed = SimpleNamespace(bozo=False, entries=[{'title': 'valid'}, {'title': None}])
        with patch('news_crawler.requests.get'), patch('news_crawler.feedparser.parse', return_value=feed):
            rows = NewsCrawler.fetch_rss('google_tw', limit=100)
        self.assertEqual([row['title'] for row in rows], ['valid'])
