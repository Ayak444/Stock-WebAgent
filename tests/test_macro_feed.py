"""Exercise the eight instruments offline with a fixed Monday morning in Taipei."""
import asyncio
import unittest
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from macro_feed import TWSE, fetch_macro
from market_provenance import unavailable_quote


class MacroFallbackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        for module in ('market_provenance', 'macro_feed'):
            clock = self.enterContext(patch(module + '.datetime', wraps=datetime))
            clock.now.return_value = datetime.fromisoformat('2026-12-21T09:40:00+08:00')

    async def test_eight_independent_fallbacks_over_weekend(self):
        instruments = {
            '^GSPC': ('.INX', 'NYS'), '^VIX': ('.VIX', 'WCB'), '^SOX': ('.SOX', 'NSQ'),
            'TSM': ('TSM', 'NYS'), 'NVDA': ('NVDA.O', 'NSQ'), '^TWII': ('.TWII', 'TAI'),
            '^KS11': ('KOSPI', 'KS'), '^N225': ('.N225', 'TYO'),
        }
        for symbol, (code, exchange) in instruments.items():
            asia = exchange in ('KS', 'TYO', 'TAI')
            kind = 'index' if symbol.startswith('^') else 'stock'
            at = '2026-12-21T09:30:00+08:00' if asia else '2026-12-18T16:00:00-05:00'
            prior = '2026-12-18T13:30:00+08:00' if asia else '2026-12-17T16:00:00-05:00'

            async def read(url, timeout):
                if 'naver.com' not in url:
                    raise TimeoutError()
                if f'/{kind}/{code}/' not in url or timeout != 2:
                    return None
                if url.endswith('/basic'):
                    return dict(reutersCode=code, stockEndType=kind, stockExchangeType={'code': exchange},
                                currencyType={'code': 'USD'}, marketStatus='OPEN' if asia else 'CLOSE',
                                localTradedAt=at, closePrice='1,010', compareToPreviousClosePrice='10',
                                fluctuationsRatio='1.00')
                return [{'localTradedAt': prior, 'closePrice': '1,000'}] * 2

            with self.subTest(symbol=symbol):
                quote = await fetch_macro(read, symbol)
                self.assertTrue(quote['fallback'])
                self.assertFalse(quote['stale'])
                self.assertEqual(quote['source'], 'NAVER Finance')
                self.assertEqual(quote['session'], 'intraday' if asia else 'close')
                self.assertEqual([quote[k] for k in ('previous_close', 'price', 'change', 'pct_change')],
                                 [1000, 1010, 10, 1])
                self.assertEqual([p[1] for p in quote['history']], [1000, 1010])

    async def test_twse_waits_in_parallel_with_alternatives(self):
        for outage in (False, True):
            backup = asyncio.Event()
            order = []

            async def read(url, timeout):
                if url == TWSE:
                    order.append(('start', timeout))
                    await backup.wait()
                    order.append(('end', timeout))
                    if outage:
                        raise TimeoutError()
                    return {'rtcode': '0000', 'msgArray': [dict(ex='tse', c='t00', d='20261221',
                                                                t='09:39:00', z='990', y='1000')]}
                if 'query2.' in url:
                    order.append(('yahoo', timeout))
                if url.endswith('/basic'):
                    order.append(('naver', timeout))
                    backup.set()
                    return dict(reutersCode='.TWII', stockEndType='index', stockExchangeType={'code': 'TAI'},
                                marketStatus='OPEN', localTradedAt='2026-12-21T09:25:00+08:00',
                                closePrice='980', compareToPreviousClosePrice='-20', fluctuationsRatio='-2')
                return None

            with self.subTest(outage=outage):
                row = await asyncio.wait_for(fetch_macro(read, '^TWII'), timeout=1)
                self.assertEqual(order, [('start', 4.2), ('yahoo', 2), ('naver', 2), ('end', 4.2)])
                self.assertEqual(row['source'], 'NAVER Finance' if outage else 'TWSE 證交所')
                self.assertEqual(row['change'], -20 if outage else -10)
                self.assertEqual(row['previous_close'], 1000)

    async def test_absent_friday_timestamp_never_rewrites_thursday(self):
        thursday = int(datetime.fromisoformat('2026-12-17T09:00:00+08:00').timestamp())
        friday = '2026-12-18T13:30:00+08:00'
        monday = thursday + 4 * 86400
        for reported_price in (1000, 999, None):
            async def read(url, timeout):
                if url == TWSE:
                    return {'rtcode': '0000', 'msgArray': [dict(ex='tse', c='t00', d='20261221',
                                                                t='09:39:00', z='990', y='1000')]}
                if 'query2.' in url:
                    chart = {'meta': dict(symbol='^TWII', instrumentType='INDEX', dataGranularity='1d'),
                             'timestamp': [thursday, monday], 'indicators': {'quote': [{'close': [970, 991]}]}}
                    return {'chart': {'result': [chart]}}
                if '/price?' in url and reported_price is not None:
                    return [dict(worldIndexSymbol='.TWII', localTradedAt=friday, closePrice=reported_price)]
                return None

            with self.subTest(reported_price=reported_price):
                row = await fetch_macro(read, '^TWII')
                expected = [[thursday, 970]]
                if reported_price == 1000:
                    expected.append([int(datetime.fromisoformat(friday).timestamp()), 1000])
                self.assertEqual(row['history'][:-1], expected)
                self.assertEqual(row['history'][-1], [monday + 39 * 60, 990])
                self.assertEqual((row['previous_close'], row['change']), (1000, -10))

    async def test_newer_yahoo_price_uses_nearest_verified_session_across_weekend(self):
        thursday = int(datetime.fromisoformat('2026-12-17T09:00:00+08:00').timestamp())
        monday = thursday + 4 * 86400
        live = monday + 39 * 60
        for holiday in (False, True):
            prior = '2026-12-17T13:30:00+08:00' if holiday else '2026-12-18T13:30:00+08:00'
            previous = 970 if holiday else 1000

            async def read(url, timeout):
                if 'query2.' in url:
                    meta = dict(symbol='^TWII', instrumentType='INDEX', dataGranularity='1d', gmtoffset=28800,
                                regularMarketTime=live, regularMarketPrice=990)
                    return {'chart': {'result': [dict(meta=meta, timestamp=[thursday, monday],
                                                      indicators={'quote': [{'close': [970, 990]}]})]}}
                if url.endswith('/basic'):
                    return dict(reutersCode='.TWII', stockEndType='index', stockExchangeType={'code': 'TAI'},
                                marketStatus='OPEN', localTradedAt='2026-12-21T09:20:00+08:00',
                                closePrice='980', compareToPreviousClosePrice=980 - previous,
                                fluctuationsRatio=round(100 * (980 - previous) / previous, 2))
                if '/price?' in url:
                    return [dict(worldIndexSymbol='.TWII', localTradedAt=prior, closePrice=previous)]
                return None

            with self.subTest(holiday=holiday):
                row = await fetch_macro(read, '^TWII')
                expected = [[thursday, 970]]
                if not holiday:
                    expected.append([int(datetime.fromisoformat(prior).timestamp()), 1000])
                self.assertEqual(row['history'], expected + [[live, 990]])
                self.assertEqual(row['as_of'], '2026-12-21T01:39:00+00:00')
                self.assertEqual((row['previous_close'], row['change']), (previous, 990 - previous))
                self.assertEqual(row['pct_change'], 2.06 if holiday else -1)
                self.assertEqual(row['fallback'], not holiday)
                self.assertEqual(row['source'], 'Yahoo Finance 一般交易時段報價' if holiday
                                 else 'Yahoo Finance · 前收 NAVER Finance')

    async def test_preopen_zero_is_not_the_us_regular_session_change(self):
        for symbol, code, exchange, price, prior, change in (
            ('TSM', 'TSM', 'NYS', 347.09, 358.04, -10.95),
            ('NVDA', 'NVDA.O', 'NSQ', 134.93, 141.44, -6.51),
        ):
            base = f'/stock/{code}/'
            basic = dict(reutersCode=code, stockEndType='stock', stockExchangeType={'code': exchange},
                         currencyType={'code': 'USD'}, marketStatus='PREOPEN',
                         localTradedAt='2026-12-18T20:51:00-05:00', closePrice=price,
                         compareToPreviousClosePrice='0', fluctuationsRatio='0')
            rows = [dict(localTradedAt=f'2026-12-{day}T16:00:00-05:00', closePrice=value,
                         reutersCode=code, stockExchangeType={'code': exchange})
                    for day, value in [(18, price), (17, prior)]]
            rows[0]['compareToPreviousClosePrice'] = change

            async def read(url, timeout):
                if url.endswith(base + 'basic'):
                    return basic
                if base + 'price?' in url:
                    return rows
                return None

            with self.subTest(symbol=symbol):
                row = await fetch_macro(read, symbol)
                self.assertEqual((row['session'], row['as_of']), ('close', '2026-12-18T21:00:00+00:00'))
                self.assertEqual([point[1] for point in row['history']], [prior, price])
                self.assertEqual((row['previous_close'], row['price'], row['change']), (prior, price, change))
                self.assertEqual(row['pct_change'], round(change / prior * 100, 2))
                for target, invalid in [(basic, dict(closePrice=price + 1)), (basic, dict(reutersCode='OTHER')),
                                        (rows[0], dict(compareToPreviousClosePrice=0)),
                                        (rows[0], dict(localTradedAt=basic['localTradedAt'])),
                                        (rows[1], dict(localTradedAt=rows[0]['localTradedAt']))]:
                    with patch.dict(target, invalid):
                        missing = await fetch_macro(read, symbol)
                        self.assertFalse(missing['available'])
                        self.assertIsNone(missing['change'])

    async def test_twse_repairs_missing_friday_with_verified_previous(self):
        stamps = [int(datetime.fromisoformat(f'2026-12-{d}T09:00:00+08:00').timestamp()) for d in (17, 18, 21)]

        async def read(url, timeout):
            if url == TWSE:
                return {'rtcode': '0000', 'msgArray': [dict(ex='tse', c='t00', d='20261221',
                                                            t='09:39:00', z='990', y='1000')]}
            chart = {'meta': dict(symbol='^TWII', instrumentType='INDEX', dataGranularity='1d'),
                     'timestamp': stamps, 'indicators': {'quote': [{'close': [970, None, 991]}]}}
            return {'chart': {'result': [chart]}}

        row = await fetch_macro(read, '^TWII')
        self.assertEqual(row['source'], 'TWSE 證交所')
        self.assertEqual(row['as_of'], '2026-12-21T01:39:00+00:00')
        self.assertEqual(row['history'][-2], [stamps[1], 1000])
        self.assertEqual((row['price'], row['change'], row['pct_change']), (990, -10, -1))

    async def test_wrong_instrument_currency_or_ratio_never_fills(self):
        valid = dict(reutersCode='NVDA.O', stockEndType='stock', stockExchangeType={'code': 'NSQ'},
                     currencyType={'code': 'USD'}, marketStatus='CLOSE', localTradedAt='2026-12-18T16:00:00-05:00',
                     closePrice='101', compareToPreviousClosePrice='1', fluctuationsRatio='1')
        for bad in [dict(reutersCode='TSM'), dict(currencyType={'code': 'JPY'}), dict(fluctuationsRatio='4')]:
            row = await fetch_macro(AsyncMock(return_value={**valid, **bad}), 'NVDA')
            self.assertFalse(row['available'])
            self.assertIsNone(row['change'])

    async def test_newer_cached_twse_survives_delayed_feed_until_recovery(self):
        from async_data_provider import AsyncDataProvider
        older = dict(available=True, previous_close=100, price=97, as_of='2026-12-21T01:15:00+00:00',
                     stale=False, fallback=True, source='NAVER Finance')
        official = dict(older, price=99, as_of='2026-12-21T01:35:00+00:00', source='TWSE 證交所', fallback=False)
        recovered = dict(official, price=101, as_of='2026-12-21T01:40:00+00:00')
        cache = Mock()
        cache.get.side_effect = lambda key: official if key == 'macro_good:^TWII' else None
        with patch('async_data_provider.cache_manager', memory_cache=cache):
            for current in (older, unavailable_quote(), recovered):
                provider = SimpleNamespace(_fetch_macro_symbol=AsyncMock(return_value=current))
                board = await AsyncDataProvider.get_macro_indices(provider)
                row = board['台灣加權']
                self.assertEqual(len(board), 8)
                self.assertEqual(row['price'], 101 if current is recovered else 99)
                self.assertEqual(row['stale'], current is not recovered)
                cache.set.assert_called_with('macro_indices', board, ttl_seconds=45 if current is recovered else 15)
