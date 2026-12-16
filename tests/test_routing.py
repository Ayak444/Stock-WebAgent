import asyncio
import os
import unittest
from unittest.mock import patch, Mock, AsyncMock, call
import pandas as pd
from analyzer import TechnicalAnalyzer
from market_routing import MarketRouter
from models import StockTarget
from route_gateway import AIGateway, AIUnavailable
from routing_policy import deep_analysis
from strategy import StrategyEngine
from target_analysis import analyze_targets, analyze_targets_async

def bars():
    end = pd.Timestamp.now(tz='Asia/Taipei').normalize()
    return pd.DataFrame({'Open': 10., 'High': 12., 'Low': 9., 'Close': 11., 'Volume': 100},
                        index=pd.date_range(end-pd.Timedelta(days=30), end, freq='D'))

class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_cache_and_provenance(self):
        router = MarketRouter()
        router.yahoo = AsyncMock(side_effect=ValueError('unavailable'))
        router.twse = AsyncMock(return_value=bars())
        frame = await router.history(None, '2330.TW', 30)
        self.assertEqual(frame.attrs['route']['source'], 'twse')
        self.assertTrue(frame.attrs['route']['degraded'])
        cached = await router.history(None, '2330.TW', 30)
        self.assertTrue(cached.attrs['route']['from_cache'])
        self.assertEqual(router.twse.await_count, 1)

    async def test_wrong_exchange_never_falls_back_to_twse(self):
        router = MarketRouter()
        router.yahoo = AsyncMock(side_effect=ValueError())
        router.twse = AsyncMock()
        self.assertTrue((await router.history(None, '6488.TWO', 30)).empty)
        router.twse.assert_not_called()

    def test_invalid_stale_and_incomplete_rejected(self):
        for kind in ('invalid', 'stale', 'short'):
            frame = bars()
            if kind == 'invalid': frame.iloc[-1, 1] = 1
            if kind == 'stale': frame.index -= pd.Timedelta(days=20)
            if kind == 'short': frame = frame.iloc[-3:]
            with self.assertRaises(ValueError): MarketRouter.validate(frame, 30)

    async def test_yahoo_uses_requested_range(self):
        router = MarketRouter()
        fetch = AsyncMock(return_value={'chart': {'result': [{'timestamp': [], 'indicators': {
            'quote': [{'open': [], 'high': [], 'low': [], 'close': [], 'volume': []}]}}]}})
        await router.yahoo(fetch, 'TSM', 1000)
        url = fetch.call_args.args[0]
        self.assertIn('period1=', url)
        self.assertNotIn('range=1y', url)

class AITests(unittest.TestCase):
    @patch.dict(os.environ, {'GROQ_API_KEY': 'test-only-key'}, clear=True)
    @patch('route_gateway.requests.post')
    def test_deprecated_payload_model_is_replaced(self, post):
        post.return_value = Mock(status_code=200)
        post.return_value.json.return_value = {
            'choices': [{'message': {'content': 'OK'}}]
        }
        gateway = AIGateway()
        self.assertEqual(gateway.complete({'model': 'retired-model'}), 'OK')
        self.assertEqual(
            post.call_args.kwargs['json']['model'], 'openai/gpt-oss-120b'
        )

    @patch.dict(os.environ, {'GROQ_API_KEY': 'test-only-key'})
    @patch('route_gateway.requests.post')
    def test_auth_failure_blocks_following_requests(self, post):
        post.return_value = Mock(status_code=401)
        gateway = AIGateway()
        for _ in range(2):
            with self.assertRaises(AIUnavailable): gateway.complete({})
        self.assertEqual(post.call_count, 1)
        with patch.dict(os.environ, {'GROQ_API_KEY': 'replacement-test-key'}):
            with self.assertRaises(AIUnavailable): gateway.complete({})
        self.assertEqual(post.call_count, 2)

    @patch.dict(os.environ, {'GROQ_API_KEY': 'test-only-key'})
    @patch('route_gateway.requests.post')
    def test_rate_limit_cooldown(self, post):
        post.return_value = Mock(status_code=429, headers={'Retry-After': '60'})
        gateway = AIGateway()
        for _ in range(2):
            with self.assertRaises(AIUnavailable): gateway.complete({})
        self.assertEqual(post.call_count, 1)

    @patch('routing_policy.ai_gateway.complete', return_value='{"score": 999, "advice":"bad"}')
    def test_invalid_ai_score_rejected(self, complete):
        with self.assertRaises(ValueError): deep_analysis('2330.TW', {'RSI': 50.}, '')

class AnalysisIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.frame = bars()
        self.frame.attrs['route'] = {'source': 'test'}
        self.provider = Mock(
            get_chip_data=AsyncMock(return_value={}),
            get_fx_status=AsyncMock(return_value=(0, 'flat')),
            get_stock_history=AsyncMock(return_value=self.frame),
        )
        self.first = StockTarget('2330.TW', 'one', '', 10, 1)
        self.second = StockTarget('2330.TW', 'two', '', 20, 2)
        self.news = Mock(return_value=[{'title': 'test'}])
        self.deep = Mock(return_value={'score': 80, 'advice': 'deep'})
        self.audit = Mock()
        self.evaluate = Mock(wraps=StrategyEngine.evaluate)

    async def analyze(self, targets, mode='quick'):
        return await analyze_targets_async(
            targets, mode, provider=self.provider, evaluate=self.evaluate,
            fetch_news=self.news, deep_analysis=self.deep, audit=self.audit,
        )

    async def test_quick_duplicate_tickers_and_deep_failure(self):
        targets = [self.first, self.second]
        quick, note = await self.analyze(targets)
        self.assertEqual(note, 'flat')
        self.assertEqual([r['pl'] for r in quick], [10, -45])
        self.provider.get_stock_history.assert_awaited_once_with('2330.TW', days=180)
        self.deep.assert_not_called()
        self.news.assert_not_called()
        self.assertEqual(self.audit.call_args_list, [call('analysis', 'technical', 'quick')] * 2)
        self.deep.side_effect = ValueError('invalid')
        deep, _ = await self.analyze(targets, 'deep')
        self.news.assert_called_once_with(limit_per_source=3)
        self.assertEqual(self.deep.call_args.args[2], 'test')
        for actual, expected in zip(deep, quick, strict=True):
            self.assertEqual(actual['ai_route']['reason'], 'ai_failed_using_technical')
            self.assertEqual(actual['advice'], expected['advice'])
            self.assertEqual(actual['score'], expected['score'])

    async def test_deep_rate_limit_preserves_retry_metadata_and_technical_score(self):
        self.deep.side_effect = AIUnavailable('ai_caller_limited', retry_after=27)
        quick, _ = await self.analyze([self.first])
        deep, _ = await self.analyze([self.first], 'deep')
        self.assertEqual(deep[0]['ai_route'], {'requested': 'deep', 'used': False,
                                               'reason': 'ai_caller_limited', 'retry_after': 27})
        self.assertEqual(deep[0]['score'], quick[0]['score'])
        self.assertEqual(deep[0]['advice'], quick[0]['advice'])

    async def test_prepare_once_per_ticker_preserves_default_strategy(self):
        targets = [self.first, StockTarget('XYZ', 'other', '', 0, 3), self.second]
        chip = {'2330.TW': {'Foreign': 1200000, 'Trust': 0,
                           'as_of': self.frame.index[-1].date().isoformat()}}
        self.provider.get_chip_data.return_value = chip
        # A pre-existing column must never implicitly opt a raw frame into reuse.
        self.frame['MA20'] = -1
        with patch.object(TechnicalAnalyzer, 'calculate_indicators',
                          wraps=TechnicalAnalyzer.calculate_indicators) as prepare:
            results, _ = await self.analyze(targets)
            self.assertEqual(prepare.call_count, 2)
            self.assertEqual(self.provider.get_stock_history.await_count, 2)
            self.assertEqual([r['name'] for r in results], ['one', 'other', 'two'])
            self.assertEqual([c.args[4:] for c in self.evaluate.call_args_list],
                             [(10, 1), (0, 3), (20, 2)])
            for t, result in zip(targets, results, strict=True):
                expected = StrategyEngine.evaluate(t.id, self.frame, chip, 0, t.cost, t.shares)
                for key in ('price', 'score', 'advice', 'valuation', 'signals'):
                    self.assertEqual(result[key], expected[key])
                self.assertEqual(result['pl'], expected['pl_percent'])
                self.assertEqual(result['exit'], expected['exit_note'])
                self.assertEqual(result['sl'], expected['stop_loss'])
                self.assertEqual(result['route'], self.frame.attrs['route'])
                self.assertEqual(result['institutional']['used_in_score'], t.id in chip)
            self.assertEqual(prepare.call_count, 5)
        self.provider.get_realtime_price.assert_not_called()

    async def test_deep_budget_and_news_fallback(self):
        self.news.side_effect = ValueError('missing')
        results, _ = await self.analyze([self.first] * 6, 'deep')
        self.news.assert_called_once_with(limit_per_source=3)
        self.assertEqual(self.deep.call_count, 5)
        ticker, indicators, news = self.deep.call_args.args
        self.assertEqual((ticker, indicators['MA20'], news), ('2330.TW', 11, 'News unavailable'))
        self.assertEqual([r['score'] for r in results[:5]], [80] * 5)
        self.assertEqual(results[-1]['ai_route']['reason'], 'budget_limit')
        self.assertEqual(self.audit.call_args_list, [call('analysis', 'ai', 'success')] * 5
                         + [call('analysis', 'technical', 'budget_limit')])
        self.deep = None
        results, _ = await self.analyze([self.first], 'deep')
        self.assertEqual(results[0]['ai_route']['reason'], 'unavailable')
        self.news.assert_called_once()

    async def test_fetches_run_concurrently_and_drain_on_failure_or_cancellation(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                started = asyncio.Event()
                workers = []
                cleaned = []
                error = RuntimeError('missing history')

                async def fetch(*args, **kwargs):
                    workers.append(asyncio.current_task())
                    if len(workers) == 3:
                        started.set()
                    try:
                        await started.wait()
                        if args and not cancel:
                            raise error
                        await asyncio.Event().wait()
                    finally:
                        await asyncio.sleep(0)
                        cleaned.append(asyncio.current_task())

                self.provider = Mock(get_chip_data=fetch, get_fx_status=fetch, get_stock_history=fetch)
                async with asyncio.timeout(3):
                    task = asyncio.create_task(self.analyze([self.first]))
                    await started.wait()
                    if cancel:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                    else:
                        with self.assertRaises(RuntimeError) as raised:
                            await task
                        self.assertIs(raised.exception, error)
                    self.assertCountEqual(workers, cleaned)
                    self.assertTrue(all(worker.done() for worker in workers))

    async def test_empty_history_errors_reset_and_breaker(self):
        empty = self.frame.iloc[:0]
        self.provider.get_stock_history.return_value = empty
        results, _ = await self.analyze([self.first])
        self.assertEqual(results[0]['route'], self.frame.attrs['route'])
        self.assertEqual(results[0]['advice'], '資料讀取失敗')
        self.evaluate.assert_not_called()
        self.provider.get_stock_history.return_value = self.frame
        error = ValueError('x' * 90)
        good = StrategyEngine.evaluate(self.first.id, self.frame)
        self.evaluate.side_effect = [error, error, good, error, error]
        with self.assertLogs('target_analysis', 'ERROR'):
            results, _ = await self.analyze([self.first] * 5)
            self.assertEqual(results[2]['price'], 11)
            self.assertEqual(results[-1]['signals'], ['例外: ' + 'x' * 80])
            self.evaluate.side_effect = error
            with self.assertRaisesRegex(Exception, 'Circuit Breaker triggered'):
                await self.analyze([self.first] * 3)

    def test_legacy_sync_price_fallback_and_error_isolation(self):
        provider = Mock()
        provider.get_chip_data.return_value = {}
        provider.get_fx_status.return_value = (0, 'flat')
        provider.get_stock_history.side_effect = [self.frame.iloc[:0], *[ValueError()] * 3,
                                                  self.frame, self.frame]
        provider.get_realtime_price.side_effect = [12.346, None]
        with self.assertLogs('target_analysis', 'ERROR'):
            results, note = analyze_targets([self.first] * 6, provider=provider, evaluate=self.evaluate)
        self.assertEqual(note, 'flat')
        self.assertEqual([r['advice'] for r in results[:4]], ['資料讀取失敗'] + ['運算錯誤'] * 3)
        self.assertEqual([(r['price'], r['pl']) for r in results[-2:]], [(12.35, 23.46), (11, 10)])
        for result in results:
            self.assertEqual(set(result), {'name', 'ticker', 'price', 'score', 'advice', 'pl',
                                           'valuation', 'signals', 'exit', 'sl'})
