"""Offline privacy, financial storage and dated-source regressions."""
import asyncio
import base64
import os
import time
import unittest
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pandas as pd
from fastapi.testclient import TestClient

from account_alert_security import SESSION_COOKIE, issue_session
from database import AccountAlertStoreError, Database
from market_provenance import (InstitutionalProvider, macro_quote,
                               normalize_twse_institutional, normalize_tpex_institutional)

OWNER = '11111111-1111-1111-1111-111111111111'
OTHER = '22222222-2222-2222-2222-222222222222'
PRIVATE = 'test-only-private-marker'


class PrivateEndpointTests(unittest.TestCase):
    def setUp(self):
        import main
        self.main = main
        self.env = patch.dict(os.environ, {'AUTH_SESSION_SECRET': 'test-only-session-secret-' * 3})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.store = Mock()
        self.store.get_public_user.side_effect = lambda uid: {'id': uid, 'name': 'test'}
        self.store.get_portfolio.return_value = [{'code': '2330.TW'}]
        self.store.get_trade_history.return_value = []
        self.store.get_stress_test_history.return_value = []
        self.store.record_trade.return_value = {'ok': True}
        self.db_patch = patch.object(main, 'db', self.store)
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def login(self):
        self.client.cookies.set(SESSION_COOKIE, issue_session(OWNER))

    def test_missing_invalid_and_expired_sessions_are_denied(self):
        requests = [('GET', '/portfolio', None), ('GET', '/trades', None),
                    ('GET', '/stress_test/history', None),
                    ('POST', '/screener/analyze', {'source': 'portfolio', 'user_id': OTHER}),
                    ('POST', '/portfolio', {'portfolio': []}),
                    ('POST', '/stress_test/save', {'result': {}}),
                    ('POST', '/trade', {'action': '買入', 'ticker': '2330', 'amount': 1, 'price': 1})]
        with patch('itsdangerous.timed.TimestampSigner.get_timestamp', return_value=int(time.time()) - 8 * 86400):
            expired = issue_session(OWNER)
        for cookie in (None, 'test-only-invalid', expired):
            self.client.cookies.clear()
            if cookie:
                self.client.cookies.set(SESSION_COOKIE, cookie)
            for method, url, body in requests:
                with self.subTest(cookie=cookie is not None, url=url):
                    result = self.client.request(method, url, json=body, headers={'origin': 'http://testserver'})
                    self.assertEqual(result.status_code, 401)
        self.store.get_portfolio.assert_not_called()
        self.store.record_trade.assert_not_called()

    def test_forged_user_identity_never_controls_private_operations(self):
        self.login()
        for url, method in (('/portfolio', 'get_portfolio'), ('/trades', 'get_trade_history'),
                            ('/stress_test/history', 'get_stress_test_history')):
            self.assertEqual(self.client.get(url, params={'user_id': OTHER}).status_code, 200)
            getattr(self.store, method).assert_called_with(OWNER)
        headers = {'origin': 'http://testserver'}
        self.assertEqual(self.client.post('/portfolio', json={'user_id': OTHER, 'portfolio': []}, headers=headers).status_code, 200)
        self.store.save_portfolio.assert_called_with(OWNER, [])
        self.assertEqual(self.client.post('/trade', json={'user_id': OTHER, 'action': '買入', 'ticker': '2330', 'amount': '0.1', 'price': '0.2'}, headers=headers).status_code, 200)
        self.store.record_trade.assert_called_with(OWNER, '買入', '2330.TW', Decimal('0.1'), Decimal('0.2'))
        self.assertEqual(self.client.post('/stress_test/save', json={'user_id': OTHER, 'result': {'x': 1}}, headers=headers).status_code, 200)
        self.store.save_stress_test_record.assert_called_with(OWNER, '常規測試', {'x': 1})
        with patch.object(self.main, 'analyze_related_stocks', return_value=[]):
            self.assertEqual(self.client.post('/screener/analyze', json={'source': 'portfolio', 'user_id': OTHER}, headers=headers).status_code, 200)
            self.store.get_portfolio.assert_called_with(OWNER)

    def test_cross_origin_writes_validation_and_storage_failures(self):
        self.login()
        for origin in ('https://foreign.invalid', None):
            for url, body in [('/portfolio', {'portfolio': []}),
                              ('/stress_test/save', {'result': {}}),
                              ('/trade', {'action': '買入', 'ticker': '2330', 'amount': 1, 'price': 1}),
                              ('/screener/analyze', {'source': 'portfolio'})]:
                result = self.client.post(url, json=body, headers={'origin': origin} if origin else {})
                self.assertEqual(result.status_code, 403)
        headers = {'origin': 'http://testserver'}
        item = {'code': '2330', 'type': '台股', 'cost': 1, 'shares': 1}
        self.assertEqual(self.client.post('/portfolio', json={'portfolio': [item, item]}, headers=headers).status_code, 422)
        self.assertEqual(self.client.post('/stress_test/save', content='{"result":{"x":NaN}}', headers={**headers, 'content-type': 'application/json'}).status_code, 422)
        self.store.save_portfolio.assert_not_called()
        self.store.save_stress_test_record.assert_not_called()
        for method, url, body in [('GET', '/portfolio', None), ('POST', '/portfolio', {'portfolio': []}), ('POST', '/stress_test/save', {'result': {}}), ('POST', '/trade', {'action': '買入', 'ticker': '2330', 'amount': 1, 'price': 1})]:
            for name in ('get_portfolio', 'save_portfolio', 'save_stress_test_record', 'record_trade'):
                getattr(self.store, name).side_effect = RuntimeError(PRIVATE)
            response = self.client.request(method, url, json=body, headers=headers)
            self.assertEqual(response.status_code, 503)
            self.assertNotIn(PRIVATE, response.text)

    def test_alert_categories_are_actionable_and_contain_no_configuration_values(self):
        self.login()
        categories = ['missing_schema', 'permission_auth', 'key_rejected', 'connectivity',
                      'encryption_not_configured', 'encryption_unavailable', 'not_configured']
        for category in categories:
            self.store.get_account_volume_settings.side_effect = AccountAlertStoreError(category)
            result = self.client.get('/api/account/volume-alerts')
            self.assertEqual(result.status_code, 503)
            self.assertIn(category, result.text)
            for forbidden in (PRIVATE, 'SUPABASE_', 'ALERT_WEBHOOK_ENCRYPTION_KEY', 'AUTH_SESSION_SECRET', 'Render', '.sql'):
                self.assertNotIn(forbidden, result.text)

    def test_rpc_adapter_preserves_decimals_and_does_not_fallback_to_partial_writes(self):
        db = Database.__new__(Database)
        db.supabase = Mock()
        db.supabase.rpc.return_value.execute.return_value = SimpleNamespace(data={'ok': True})
        db.record_trade(OWNER, '買入', '2330.TW', Decimal('0.123456'), Decimal('12.345678'))
        self.assertEqual(db.supabase.rpc.call_args.args[1]['p_amount'], '0.123456')
        db.supabase.rpc.return_value.execute.side_effect = RuntimeError(PRIVATE)
        with self.assertRaises(RuntimeError):
            db.save_portfolio(OWNER, [])
        db.supabase.table.assert_not_called()

    def test_real_encryption_errors_are_static_and_never_expose_ciphertext(self):
        self.login()
        self.store.get_account_volume_settings.return_value = {'tickers': ['2330.TW'], 'webhook_ciphertext': PRIVATE}
        for key, category in [('not-a-key-測試', 'encryption_not_configured'),
                              (base64.urlsafe_b64encode(b't' * 32).decode(), 'encryption_unavailable')]:
            with patch.dict(os.environ, {'ALERT_WEBHOOK_ENCRYPTION_KEY': key}):
                result = self.client.get('/api/account/volume-alerts')
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json(), {'tickers': ['2330.TW'], 'webhook_configured': True,
                                            'webhook_readable': False, 'recovery_reason': category})
            self.assertNotIn(PRIVATE, result.text)
            self.assertNotIn(key, result.text)

    def test_unreadable_webhook_can_be_removed_without_key_or_replaced_with_valid_key(self):
        self.login()
        self.store.get_account_volume_settings.return_value = {'tickers': ['2330.TW'], 'webhook_ciphertext': PRIVATE}
        headers = {'origin': 'http://testserver'}
        webhook = 'https://discord.com/api/webhooks/123456/test_only_webhook'
        with patch.dict(os.environ, {'ALERT_WEBHOOK_ENCRYPTION_KEY': ''}):
            removed = self.client.put('/api/account/volume-alerts', json={'tickers': ['2330.TW'], 'remove_webhook': True}, headers=headers)
            self.assertEqual(removed.status_code, 200)
            self.assertFalse(removed.json()['webhook_configured'])
            self.assertIsNone(self.store.save_account_volume_settings.call_args.args[1]['webhook_ciphertext'])
            self.store.save_account_volume_settings.reset_mock()
            rejected = self.client.put('/api/account/volume-alerts', json={'tickers': ['2330.TW'], 'webhook': webhook}, headers=headers)
            self.assertEqual(rejected.status_code, 503)
            self.assertIn('encryption_not_configured', rejected.text)
            self.store.save_account_volume_settings.assert_not_called()
        with patch.dict(os.environ, {'ALERT_WEBHOOK_ENCRYPTION_KEY': base64.urlsafe_b64encode(b't' * 32).decode()}):
            replaced = self.client.put('/api/account/volume-alerts', json={'tickers': ['2330.TW'], 'webhook': webhook}, headers=headers)
        self.assertEqual(replaced.status_code, 200)
        self.assertTrue(replaced.json()['webhook_configured'])
        self.assertNotIn(webhook, replaced.text)
        self.assertNotEqual(self.store.save_account_volume_settings.call_args.args[1]['webhook_ciphertext'], webhook)

    def test_notification_recovery_ui_keeps_form_available_and_refreshes_after_save(self):
        html = Path('static/account.js').read_text(encoding='utf-8')
        load = html.split('async function loadVolumeSettings()', 1)[1].split('\nasync function ', 1)[0]
        save = html.split('async function saveVolumeSettings()', 1)[1].split('\nasync function ', 1)[0]
        self.assertIn('result.webhook_readable === false', load)
        self.assertIn("result.recovery_reason === 'encryption_not_configured'", load)
        self.assertIn('可勾選移除', load)
        self.assertIn('請重新輸入網址', load)
        self.assertLess(load.index('const needsRecovery'), load.index("form.style.display = 'block'"))
        self.assertIn('await loadVolumeSettings()', save)

    def test_private_capability_probe_has_static_labels_and_no_payload(self):
        import database as database_module
        db = Database.__new__(Database)
        db.supabase = Mock()
        db.supabase.rpc.return_value.execute.return_value = SimpleNamespace(data=PRIVATE)
        with patch.object(database_module, 'SUPABASE_KEY', 'sb_secret_' + PRIVATE):
            result = db.check_private_account_store()
        self.assertEqual(result, {'ready': False, 'reason': 'permission_auth', 'credential_kind': 'backend_secret'})
        self.assertNotIn(PRIVATE, str(result))


class MacroIndexTests(unittest.IsolatedAsyncioTestCase):
    # Yahoo chart samples from 2026-12-16. All fixture timestamps are UTC.
    cases = (
        ('^TWII', '台灣加權', 'Asia/Taipei', 28800, 1, '05:33:25', 36102.05859375, 36866.52, 764.46, 2.12),
        ('^N225', '日經 225', 'Asia/Tokyo', 32400, 0, '06:45:03', 58198.2109375, 58033.11, -165.10, -0.28),
        ('^KS11', '韓國綜合', 'Asia/Seoul', 32400, 0, '11:05:40', 5010.0400390625, 5039.69, 29.65, 0.59),
    )

    def setUp(self):
        self.now = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)
        clock = self.enterContext(patch('market_provenance.datetime', wraps=datetime))
        clock.now.return_value = self.now

    @staticmethod
    def chart(case):
        symbol, _, zone, offset, hour, clock, previous, price, *_ = case
        bar = int(datetime(2026, 12, 16, hour, tzinfo=timezone.utc).timestamp())
        stamp = int(datetime.fromisoformat('2026-12-16T' + clock + '+00:00').timestamp())
        return {'meta': {'symbol': symbol, 'instrumentType': 'INDEX', 'dataGranularity': '1d',
                         'exchangeTimezoneName': zone, 'gmtoffset': offset,
                         'regularMarketTime': stamp, 'regularMarketPrice': price},
                'timestamp': [bar - 86400, bar],
                'indicators': {'quote': [{'close': [previous, None]}]}}

    @staticmethod
    def parse(chart, symbol='^TWII'):
        return macro_quote({'chart': {'result': [chart]}}, expected_symbol=symbol)

    async def test_null_close_uses_same_session_quote_in_both_providers(self):
        from async_data_provider import AsyncDataProvider
        from data_provider import DataProvider

        for case in self.cases:
            symbol, name, _, _, _, clock, _, price, change, pct = case
            expected = {'available': True, 'price': price, 'change': change, 'pct_change': pct,
                        'previous_close': round(case[6], 2), 'session': 'close', 'stale': False, 'fallback': False,
                        'reason': None, 'source': 'Yahoo Finance 一般交易時段報價',
                        'as_of': '2026-12-16T' + clock + '+00:00'}
            chart = self.chart(case)
            expected['history'] = [[chart['timestamp'][0], round(case[6], 2)], [chart['meta']['regularMarketTime'], price]]
            payload = {'chart': {'result': [chart]}}
            with self.subTest(symbol=symbol), patch('data_provider.requests.get') as get:
                # Every request receives this payload. Only the requested symbol may use it.
                get.return_value.json.return_value = payload
                quotes = DataProvider.get_macro_indices()
                self.assertEqual(quotes[name], expected)
                self.assertEqual(sum(row['available'] for row in quotes.values()), 1)
                provider = SimpleNamespace(_get_json=AsyncMock(return_value=payload))
                self.assertEqual(await AsyncDataProvider._fetch_macro_symbol(provider, symbol, name), expected)
                mismatch = await AsyncDataProvider._fetch_macro_symbol(provider, '^GSPC', 'S&P 500')
                self.assertFalse(mismatch['available'])

    def test_daily_close_precedence_and_explicit_null_only(self):
        chart = self.chart(self.cases[0])
        closes = chart['indicators']['quote'][0]['close']
        closes[-1] = 36200
        result = self.parse(chart)
        self.assertEqual(result['price'], 36200)
        self.assertEqual(result['source'], 'Yahoo Finance daily chart')
        self.assertEqual(result['as_of'], '2026-12-16T01:00:00+00:00')
        for invalid in (0, -1, 'bad', float('nan'), float('inf')):
            closes[-1] = invalid
            self.assertFalse(self.parse(chart)['available'])

    def test_untrusted_metadata_never_replaces_missing_close(self):
        chart = self.chart(self.cases[0])
        self.assertFalse(self.parse(chart, None)['available'])
        self.assertFalse(self.parse(chart, '^KS11')['available'])
        for field, values in {
            'symbol': ['^N225'], 'instrumentType': ['EQUITY'], 'dataGranularity': ['1h'],
            'gmtoffset': [None, 32400], 'exchangeTimezoneName': ['Asia/Seoul'],
            'regularMarketPrice': [None, 0, -1, True, float('inf'), float('nan')],
            'regularMarketTime': [None, chart['timestamp'][-1] - 1, self.now.timestamp() + 1],
        }.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    row = self.chart(self.cases[0])
                    row['meta'][field] = value
                    self.assertFalse(self.parse(row)['available'])
        chart['meta']['symbol'] = '^OTHER'
        self.assertFalse(self.parse(chart, '^OTHER')['available'])
        chart = self.chart(self.cases[0])
        chart['timestamp'].pop(0)
        self.assertFalse(self.parse(chart)['available'])

    def test_reject_stale_quotes_and_local_midnight_crossing(self):
        chart = self.chart(self.cases[0])
        chart['timestamp'][-1] -= 11 * 86400
        chart['meta']['regularMarketTime'] -= 11 * 86400
        self.assertFalse(self.parse(chart)['available'])
        # Same UTC date, but Taipei moves from 23:59 to 00:01.
        chart['timestamp'][-1] = datetime(2026, 12, 15, 15, 59, tzinfo=timezone.utc).timestamp()
        chart['meta']['regularMarketTime'] = chart['timestamp'][-1] + 120
        self.assertFalse(self.parse(chart)['available'])

    def test_change_requires_a_valid_previous_exchange_day(self):
        chart = self.chart(self.cases[0])
        bar = chart['timestamp'][-1]
        for stamp, close in ((bar - 7200, 36100), (bar + 1, 36100), (bar - 86400, None)):
            # The first case is an earlier UTC date but the same trading day in Taipei.
            chart['timestamp'][0] = stamp
            chart['indicators']['quote'][0]['close'][0] = close
            quote = self.parse(chart)
            self.assertEqual(quote['price'], 36866.52)
            self.assertEqual(quote['reason'], 'previous_quote_unavailable')
            self.assertIsNone(quote['change'])
            self.assertIsNone(quote['pct_change'])


class ProvenanceTests(unittest.IsolatedAsyncioTestCase):
    def test_macro_missing_invalid_stale_and_single_bar(self):
        now = time.time() - 60
        def payload(closes, times=None):
            return {'chart': {'result': [{'timestamp': times or [now] * len(closes), 'indicators': {'quote': [{'close': closes}]}}]}}
        for value in (None, 0, -1, 'bad', float('nan'), float('inf')):
            result = macro_quote(payload([value]))
            self.assertFalse(result['available'])
            self.assertIsNone(result['price'])
            self.assertIsNone(result['pct_change'])
        for stamp in (time.time() + 86400, time.time() - 11 * 86400):
            self.assertFalse(macro_quote(payload([10], [stamp]))['available'])
        result = macro_quote(payload([12]))
        self.assertTrue(result['available'])
        self.assertIsNone(result['change'])
        self.assertIsNotNone(datetime.fromisoformat(result['as_of']).tzinfo)
        self.assertEqual(macro_quote(payload([10, 12]))['pct_change'], 20)

    def test_macro_history_is_bounded_ordered_and_valid(self):
        now = int(time.time()) - 60
        times = [now - i * 86400 for i in reversed(range(65))]
        prices = list(range(1, 66))
        chart = {'timestamp': times, 'indicators': {'quote': [{'close': prices}]}}
        payload = {'chart': {'result': [chart]}}
        self.assertEqual(macro_quote(payload)['history'], [[t, p] for t, p in zip(times, prices)][-60:])
        prices[-4] = None
        times[-2] = times[-3]
        history = macro_quote(payload)['history']
        self.assertEqual(len(history), 58)
        self.assertEqual(history[-2:], [[now - 2 * 86400, 63], [now, 65]])

    def test_official_chip_parsing_units_dates_and_warrant_exclusion(self):
        date = datetime.now(timezone(timedelta(hours=8))).strftime('%Y%m%d')
        payload = {'stat': 'OK', 'date': date, 'fields': ['證券代號', '外陸資買賣超股數(不含外資自營商)', '投信買賣超股數'],
                   'data': [['2330', '1,500', '-2,000'], ['00935', '3,000', '0'], ['030001', '999999', '10'], ['6488', 'NaN', '10']]}
        rows = normalize_twse_institutional(payload)
        self.assertEqual(set(rows), {'2330.TW', '00935.TW'})
        self.assertEqual((rows['2330.TW']['Foreign'], rows['2330.TW']['Trust'], rows['2330.TW']['unit']), (1500, -2000, 'shares'))
        self.assertTrue(rows['2330.TW']['source'].startswith('https://www.twse.com.tw/'))
        self.assertEqual(normalize_twse_institutional({**payload, 'date': '20010101'}), {})
        self.assertEqual(normalize_tpex_institutional([{'Date': date, 'SecuritiesCompanyCode': '6488', 'ForeignInvestorsIncludeMainlandAreaInvestors-Difference': '2000', 'SecuritiesInvestmentTrustCompanies-Difference': '-500'}])['6488.TWO']['Foreign'], 2000)

    def test_twse_monday_and_holiday_fallback_is_bounded_and_newest(self):
        import market_provenance as mp
        monday = datetime(2026, 10, 5, 8, tzinfo=mp.TW_TZ)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return monday.astimezone(tz or timezone.utc)
        class ImmediatePool:
            def submit(self, method, offset):
                future = Future()
                future.set_result(method(offset))
                return future
        provider = InstitutionalProvider()
        self.addCleanup(provider._pool.shutdown, wait=True)
        for age in (3, 7):
            expected = (monday - timedelta(days=age)).strftime('%Y%m%d')
            def response(url):
                if f'date={expected}' not in url:
                    return {'stat': 'no data'}
                return {'stat': 'OK', 'date': expected, 'fields': ['證券代號', '外陸資買賣超股數(不含外資自營商)', '投信買賣超股數'], 'data': [['2330', '1000', '0']]}
            with patch.object(mp, 'datetime', Clock), patch.object(mp, 'TWSE_CHIP_EXECUTOR', ImmediatePool()), patch.object(provider, '_json', side_effect=response) as query, patch.object(mp, 'wait', wraps=mp.wait) as waiter:
                self.assertIn('2330.TW', provider._twse())
                self.assertEqual(query.call_count, 8)
                self.assertEqual(waiter.call_args.kwargs['timeout'], 8)

    async def test_async_analysis_preserves_official_provenance_but_not_misdated_score(self):
        import main
        date = '2026-10-01'
        frame = pd.DataFrame({'Close': [100], 'Volume': [1000]}, index=pd.to_datetime([date]))
        chips = {'2330.TW': {'Foreign': 2000, 'Trust': 1000, 'as_of': '2026-09-30', 'unit': 'shares', 'source': 'https://official.invalid'}}
        provider = SimpleNamespace(get_chip_data=AsyncMock(return_value=chips), get_fx_status=AsyncMock(return_value=(0, 'test')), get_stock_history=AsyncMock(return_value=frame))
        evaluation = {'score': 50, 'advice': 'test', 'valuation': 'test', 'signals': [], 'exit_note': '-', 'stop_loss': 0}
        with patch.object(main, 'get_async_provider', AsyncMock(return_value=provider)), patch.object(main.TechnicalAnalyzer, 'calculate_indicators', return_value=frame), patch.object(main.StrategyEngine, 'evaluate', return_value=evaluation) as evaluate:
            results, _ = await main._analyze_targets_async([SimpleNamespace(id='2330.TW', name='test', cost=0, shares=0)])
        self.assertEqual(evaluate.call_args.args[2], chips)
        self.assertFalse(results[0]['institutional']['used_in_score'])
        self.assertEqual(results[0]['institutional']['unit'], 'shares')

    async def test_ai_summary_filters_old_future_undated_and_reports_generation_time(self):
        import main
        now = time.time()
        news = [{'title': title, 'source': 'test source', 'published_ts': stamp} for title, stamp in
                [('recent', now - 600), ('old', now - 73 * 3600), ('future', now + 86400), ('undated', 0)]]
        client = SimpleNamespace(enabled=True, chat_async=AsyncMock(return_value={'status': 'success', 'reply': 'safe summary'}))
        before = datetime.now(timezone.utc)
        with patch.object(main.NewsCrawler, 'fetch_all', return_value=news), patch.object(main, 'mai_client', client):
            result = await main.auto_news()
        after = datetime.now(timezone.utc)
        self.assertEqual(result['news_count'], 1)
        generated = datetime.fromisoformat(result['generated_at'])
        self.assertLessEqual(before, generated)
        self.assertLessEqual(generated, after)
        self.assertEqual(generated.utcoffset(), timedelta(hours=8))
        self.assertLess(datetime.fromisoformat(result['news_published_to']), generated)
        prompt = client.chat_async.call_args.args[0]
        self.assertIn(result['news_published_from'], prompt)
        self.assertIn('recent', prompt)
        for excluded in ('old', 'future', 'undated'):
            self.assertNotIn(excluded, prompt)


if __name__ == '__main__':
    unittest.main()
