"""Bounded dashboard regressions with fake providers and test-only credentials."""
import asyncio
import shutil
import subprocess
import time
import unittest
from concurrent.futures import Future
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from database import AccountAlertStoreError, Database, account_store_failure_category
from market_insights import MarketInsightsService, rank_trending_stocks, recent_unique_news, same_date_market_rows, upcoming_calendar
from supabase import ClientOptions, create_client


class DashboardReliabilityTests(unittest.TestCase):
    def test_calendar_uses_taipei_day_and_excludes_trading_markers(self):
        events = upcoming_calendar([
            {'Date': '1150930', 'Code': '2330', 'Name': 'old'},
            {'Date': '1151001', 'Code': '2330', 'Name': 'current'},
            {'Date': 'bad', 'Code': '2330'},
        ], [
            {'Date': '20261001', 'Name': '農曆春節後開始交易日'},
            {'Date': '20261002', 'Name': '市場無交易，僅辦理結算交割作業'},
        ], now=datetime(2026, 9, 30, 16, tzinfo=timezone.utc))
        self.assertEqual([e['date'] for e in events], ['2026-10-01', '2026-10-02'])
        self.assertTrue(all(e['source_url'].startswith('https://openapi.twse.com.tw/') for e in events))

    def test_market_dates_are_not_mixed(self):
        rows, coverage = same_date_market_rows([
            ('上市', [{'Date': '1150929', 'Code': '2330'}]),
            ('上櫃', [{'Date': '1150930', 'Code': '6488'}]),
        ])
        self.assertEqual([r['Code'] for r in rows], ['6488'])
        self.assertEqual(coverage['as_of'], '2026-09-30')
        self.assertEqual(coverage['excluded_markets'], ['上市'])

    def test_news_excludes_stale_future_undated_and_duplicates(self):
        now = 2_000_000
        items = [{'title': title, 'published_ts': ts, 'link': link} for title, ts, link in [
            ('current', now - 10, 'https://example.test/a'),
            ('current', now - 20, 'https://example.test/b'),
            ('same link', now - 30, 'https://example.test/a'),
            ('stale', now - 72 * 3600 - 1, ''),
            ('future', now + 1, ''), ('undated', 0, ''),
        ]]
        self.assertEqual([i['title'] for i in recent_unique_news(items, now)], ['current'])

    def test_price_outage_does_not_remove_company_names_from_news(self):
        service = MarketInsightsService()
        resources = {key: (False, None, False) for key in ('twse_daily', 'tpex_daily', 'tpex_companies')}
        resources['listed_companies'] = (True, [{'公司代號': '2330', '公司簡稱': '台積電'}], False)
        resources['news'] = (True, {'items': [{'title': '台積電 2330', 'published_ts': time.time() - 10}],
                                   'successful_sources': ['fake'], 'unavailable_sources': []}, False)
        with patch.object(service, '_snapshot_resources', return_value=resources):
            result = service.overview()
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['data']['trending']['items'][0]['ticker'], '2330')

    def test_large_profile_set_bounds_news_regex_work(self):
        import re
        companies = [{'公司代號': str(10000 + i), '公司簡稱': f'company{i}'} for i in range(2100)]
        now = time.time()
        news = [{'title': f'10000 update {i}', 'published_ts': now - i} for i in range(100)]
        import market_insights
        with patch('market_insights.re.compile', wraps=re.compile) as compile_pattern, \
             patch('market_insights._news_code_mention', wraps=market_insights._news_code_mention) as mention:
            result = rank_trending_stocks(news, companies, now_ts=now)
        self.assertEqual(result[0]['ticker'], '10000')
        self.assertEqual(result[0]['mention_count'], 100)
        self.assertEqual(result, rank_trending_stocks(news, companies[:1], now_ts=now))
        self.assertEqual(compile_pattern.call_count, 1)
        self.assertEqual(mention.call_count, len(news))

    def test_slow_feed_does_not_discard_healthy_feed(self):
        good, slow = Future(), Future()
        good.set_result([{'title': 'current', 'published_ts': time.time() - 10}])
        service = MarketInsightsService()
        sources = {'good': {'name': 'good'}, 'slow': {'name': 'slow'}}
        with patch('market_insights.RSS_SOURCES', sources), patch('news_crawler.RSS_SOURCES', sources), \
             patch('news_crawler.NEWS_EXECUTOR.submit', side_effect=[good, slow]), \
             patch('news_crawler.wait'):
            result = service._recent_news()
        self.assertFalse(slow.cancelled())
        slow.set_result([])
        self.assertEqual(len(result['items']), 1)
        self.assertEqual(result['unavailable_sources'], ['slow'])

    def test_read_retries_once_but_write_and_permission_failure_do_not(self):
        db = Database.__new__(Database)
        query = Mock()
        query.table.return_value = query
        query.select.return_value = query
        query.eq.return_value = query
        query.limit.return_value = query
        query.upsert.return_value = query
        db.supabase = query
        # Use a supported transport timeout type, not a generic application error.
        import requests
        query.execute.side_effect = [requests.exceptions.Timeout('test-only'), SimpleNamespace(data=[])]
        with patch('database.time.sleep'):
            self.assertEqual(db.get_account_volume_settings('fake-user')['tickers'], [])
        self.assertEqual(query.execute.call_count, 2)
        query.execute.reset_mock(side_effect=True)
        query.execute.side_effect = requests.exceptions.Timeout('test-only')
        with self.assertLogs('database', 'ERROR'), self.assertRaises(AccountAlertStoreError):
            db.save_account_volume_settings('fake-user', {'tickers': []})
        self.assertEqual(query.execute.call_count, 1)
        error = RuntimeError('test-only')
        error.code = '42501'
        error.response = SimpleNamespace(status_code=401)
        self.assertEqual(account_store_failure_category(error), 'permission_auth')

    def test_sync_supabase_options_construct_without_network(self):
        client = create_client('https://unit-test.invalid', 'sb_secret_test_only_placeholder',
                               options=ClientOptions(postgrest_client_timeout=8))
        self.assertEqual(client.options.postgrest_client_timeout, 8)
        self.assertIsNotNone(client.auth)

    def test_analysis_returns_the_caller_result_without_publication(self):
        import main
        from models import AnalyzeRequest

        async def scenario():
            for cost, shares, profit in ((80, 12, 25.0), (0, 0, 0.0)):
                with self.subTest(cost=cost):
                    req = AnalyzeRequest(targets=[{'id': '2330.TW', 'name': 'test-only position',
                                                   'type': '台股', 'cost': cost, 'shares': shares}])
                    analysis = [{'ticker': '2330.TW', 'name': 'test-only position', 'price': 100, 'pl': profit}]
                    provider = AsyncMock(return_value=(analysis, 'fake-fx'))
                    fake_publisher = Mock(push_analysis_result=AsyncMock())
                    with patch.object(main, '_analyze_targets_async', provider), \
                         patch.object(main, 'db') as store, \
                         patch.object(main, 'notifier') as notifier, \
                         patch('websocket_system.price_broadcaster', fake_publisher), \
                         patch.object(main.ws_manager, 'broadcast', new_callable=AsyncMock) as broadcast:
                        result = await main.analyze(req)
                        await asyncio.sleep(0)
                    self.assertEqual(result['status'], 'success')
                    self.assertEqual(result['data'], analysis)
                    self.assertEqual(result['fx'], 'fake-fx')
                    targets, mode = provider.await_args.args
                    self.assertEqual((targets[0].cost, targets[0].shares, mode), (cost, shares, 'quick'))
                    self.assertEqual(store.mock_calls, [])
                    self.assertEqual(notifier.mock_calls, [])
                    fake_publisher.push_analysis_result.assert_not_awaited()
                    broadcast.assert_not_awaited()

        asyncio.run(scenario())

    def test_analysis_timeout_returns_retryable_504(self):
        import main
        from fastapi import HTTPException
        async def timeout(awaitable, timeout):
            self.assertEqual(timeout, 55)
            awaitable.close()
            raise asyncio.TimeoutError()
        with patch.object(main, '_analyze_targets_async', AsyncMock()), \
             patch.object(main.asyncio, 'wait_for', side_effect=timeout):
            with self.assertRaises(HTTPException) as caught:
                asyncio.run(main.analyze(SimpleNamespace(targets=[], mode='quick')))
        self.assertEqual(caught.exception.status_code, 504)

    def test_scheduled_market_history_excludes_position_fields(self):
        import main

        db = Database.__new__(Database)
        db.supabase = Mock()
        market_row = {'ticker': '2330.TW', 'name': 'Fixture Market', 'price': 100,
                      'score': 40, 'advice': 'fixture advice', 'signals': ['notice']}
        result = {**market_row, 'pl': 37.25, 'cost': 72.86, 'shares': 12}
        with patch.object(main, 'db', db), \
             patch.object(main, '_analyze_targets_async', AsyncMock(return_value=([result], 'fixture'))) as analyze, \
             patch.object(main.notifier, 'send') as send:
            asyncio.run(main.daily_analysis_task_async())
        self.assertEqual([(target.id, target.cost, target.shares) for target in analyze.await_args.args[0]],
                         [('2330.TW', 0, 0), ('0050.TW', 0, 0)])
        db.supabase.table.assert_called_once_with('market_analysis_history')
        db.supabase.table.return_value.insert.assert_called_once_with([market_row])
        market_caption = send.call_args.args[1]
        self.assertIn('Fixture Market', market_caption)
        self.assertNotIn('損益', market_caption)
        self.assertNotIn('37.25', market_caption)

    def test_public_history_only_uses_the_projected_market_table(self):
        import main

        db = Database.__new__(Database)
        db.supabase = Mock()
        query = db.supabase.table.return_value
        safe = {'ticker': '2330.TW', 'name': 'Fixture Market', 'price': 100, 'score': 40,
                'advice': 'test advice', 'signals': [], 'id': 1, 'created_at': '2026-10-01T02:00:00Z'}
        returned = {**safe, 'pl_percent': 30, 'cost': 77, 'internal_notes': 'not a public column'}
        select = query.select.return_value
        select.order.return_value.eq.return_value.limit.return_value.execute.return_value = SimpleNamespace(data=[returned])
        select.execute.return_value = SimpleNamespace(data=[returned, returned])
        with patch.object(main, 'db', db):
            self.assertEqual(main.history('2330.TW', 2), {'status': 'success', 'data': [safe]})
            self.assertEqual(main.history_tickers(), {'status': 'success', 'data': [
                {'ticker': '2330.TW', 'name': 'Fixture Market'},
            ]})
        self.assertEqual([call.args for call in db.supabase.table.call_args_list],
                         [('market_analysis_history',), ('market_analysis_history',)])
        self.assertEqual(set(query.select.call_args_list[0].args[0].split(',')), set(safe))
        self.assertEqual(query.select.call_args_list[1].args[0], 'ticker,name')

        db.supabase.reset_mock()
        db.supabase.table.side_effect = RuntimeError('fixture migration pending')
        with self.assertLogs('database', 'WARNING'), patch.object(main, 'db', db):
            self.assertEqual(main.history(), {'status': 'success', 'data': []})
            self.assertEqual(main.history_tickers(), {'status': 'success', 'data': []})
        self.assertEqual([call.args for call in db.supabase.table.call_args_list],
                         [('market_analysis_history',), ('market_analysis_history',)])

    def test_public_price_stream_continues_with_market_only_payload(self):
        from websocket_system import PriceStreamBroadcaster

        manager = SimpleNamespace(user_subscriptions={'fixture': {'2330.TW'}}, broadcast=AsyncMock())
        broadcaster = PriceStreamBroadcaster(manager)

        async def send(message, *, room_id):
            if room_id == 'live':
                broadcaster.streaming = False

        manager.broadcast.side_effect = send
        provider = SimpleNamespace(get_multiple_prices=AsyncMock(return_value={'2330.TW': 100.0}))
        broadcaster.streaming = True
        asyncio.run(asyncio.wait_for(broadcaster._stream_loop(provider, interval=0), timeout=1))
        quote = {'type': 'price_update', 'ticker': '2330.TW', 'price': 100.0, 'change_pct': 0}
        self.assertEqual([(call.args[0], call.kwargs['room_id']) for call in manager.broadcast.await_args_list],
                         [(quote, 'prices'), (quote, 'live')])

    def test_market_history_rollout_documents_preserving_the_legacy_table(self):
        setup = Path('MANUAL_SETUP.md').read_text(encoding='utf-8')
        self.assertIn('004_market_analysis_history.sql', setup)
        self.assertIn('遷移保留原始資料', setup)
        migration = Path('migrations/004_market_analysis_history.sql').read_text(encoding='utf-8')
        self.assertNotRegex(migration.upper(), r'\b(DROP\s+TABLE|DELETE\s+FROM|TRUNCATE)\b')

    @unittest.skipUnless(shutil.which('node'), 'Node optional; standalone browser check available')
    def test_actual_browser_helpers_without_network(self):
        result = subprocess.run(['node', 'tests/dashboard_browser_checks.js'], capture_output=True,
                                text=True, encoding='utf-8', timeout=10)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == '__main__':
    unittest.main()
