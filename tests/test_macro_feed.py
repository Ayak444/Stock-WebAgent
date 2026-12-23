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
            if symbol == '^VIX':
                at = '2026-12-18T15:15:00-06:00'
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

    async def test_board_publishes_before_twse_and_refreshes_once(self):
        import async_data_provider as provider
        from cache_layer import MemoryCache

        clock = self.enterContext(patch.object(provider, 'datetime', wraps=datetime))
        clock.now.return_value = datetime.fromisoformat('2026-12-21T09:40:00+08:00')
        cache = MemoryCache()
        self.enterContext(patch.object(provider.cache_manager, 'memory_cache', cache))
        api = provider.AsyncDataProvider()
        release = asyncio.Event()
        starts = []

        async def read(url, timeout):
            if url == TWSE:
                starts.append(timeout)
                await asyncio.wait_for(release.wait(), timeout)
                return {'rtcode': '0000', 'msgArray': [dict(ex='tse', c='t00', d='20261221',
                                                            t='09:39:00', z='990', y='1000')]}
            if url.endswith('/basic'):
                return dict(reutersCode='.TWII', stockEndType='index', stockExchangeType={'code': 'TAI'},
                            marketStatus='CLOSE', localTradedAt='2026-12-21T09:25:00+08:00',
                            closePrice='980', compareToPreviousClosePrice='-20', fluctuationsRatio='-2')
            if '/price?' in url:
                return [dict(localTradedAt='2026-12-18T13:30:00+08:00', closePrice=1000)]
            return None

        api._get_json = read
        original = api._fetch_macro_symbol

        async def fetch(symbol, name, on_fallback=None):
            if symbol == '^TWII':
                return await original(symbol, name, on_fallback)
            return dict(available=True, source='fixture', as_of='2026-12-21T01:35:00+00:00',
                        previous_close=200, price=201, session='intraday', fallback=False, stale=False)

        api._fetch_macro_symbol = fetch
        for deadline in (1.5, 0.5):
            release.clear()
            cold = deadline == 1.5
            cache.delete('macro_indices')
            boards = await asyncio.wait_for(asyncio.gather(*(api.get_macro_indices() for _ in range(8))), deadline)
            self.assertFalse(release.is_set())
            for board in boards:
                self.assertEqual(len(board), 8)
                row = board['台灣加權']
                self.assertTrue(row['refreshing'])
                self.assertEqual(row['session'], 'intraday')
                self.assertEqual((row['price'], row['fallback']), (980, True) if cold else (990, False))
            release.set()
            await provider._macro_refresh
            final = (await api.get_macro_indices())['台灣加權']
            self.assertEqual((final['source'], final['price']), ('TWSE 證交所', 990))
            self.assertFalse(final.get('refreshing'))
        self.assertEqual(starts, [4.2, 4.2])

    def test_nikkei_final_label_means_tokyo_close_only_after_real_close(self):
        from macro_feed import _nikkei

        header = ('<header class="idx-header"><h1 class="name">日経平均株価</h1>'
                  '<span id="datedtime">2026.12.18(大引)</span><span id="current_price">60,400.00</span>'
                  '<span id="diff">-600</span><span id="rate">-0.98%</span></header>')
        timestamp, price, previous, session, _ = _nikkei(header)
        self.assertEqual(timestamp.isoformat(), '2026-12-18T15:30:00+09:00')
        self.assertEqual((price, previous, session), (60400, 61000, 'close'))
        for invalid in ('2026.12.18(前引)', '2026.12.21(大引)', '2026.12.21(15:30)',
                        '2026.12.19(大引)', '2026.12.18(12:15)'):
            with self.subTest(label=invalid):
                self.assertIsNone(_nikkei(header.replace('2026.12.18(大引)', invalid)))

    async def test_nikkei_validated_and_ranked_against_delayed_feed(self):
        from macro_feed import NIKKEI

        header = ('<header class="idx-header"><h1 class="name">日経平均株価</h1>'
                  '<span id="datedtime">2026.12.21(10:39)</span><span id="current_price">60,400.00</span>'
                  '<span id="diff">-600</span><span id="rate">-0.98%</span></header>')

        async def read(url, timeout):
            if url == NIKKEI:
                return html
            if url.endswith('/basic'):
                return dict(reutersCode='.N225', stockEndType='index', stockExchangeType={'code': 'TYO'},
                            marketStatus='OPEN', localTradedAt='2026-12-21T10:25:00+09:00',
                            closePrice='60390', compareToPreviousClosePrice='-610', fluctuationsRatio='-1')
            if '/price?' in url:
                return [dict(localTradedAt='2026-12-18T15:30:00+09:00', closePrice='61000')]
            return None

        for html in (header, None, header.replace('日経平均株価', 'TOPIX'), header.replace('-0.98', '-1.5'),
                     header.replace('10:39', '10:20'), header.replace('10:39', '10:59')):
            with self.subTest(page=html):
                row = await fetch_macro(read, '^N225')
                self.assertEqual(row['source'], 'Nikkei 日經指數' if html == header else 'NAVER Finance')
                self.assertEqual(row['previous_close'], 61000)
                self.assertEqual(row['as_of'][11:16], '01:39' if html == header else '01:25')
                self.assertEqual([p[1] for p in row['history']], [61000, 60400 if html == header else 60390])

    async def test_half_days_use_exchange_clock_for_both_daily_closes(self):
        from macro_feed import _naver, _history
        for symbol, code, exchange, day, earlier, later, zone in (
            ('TSM', 'TSM', 'NYS', '2026-11-27', '2026-11-25', '2026-11-30', '-05:00'),
            ('NVDA', 'NVDA.O', 'NSQ', '2028-07-03', '2028-06-30', '2028-07-05', '-04:00'),
        ):
            basic = dict(reutersCode=code, stockEndType='stock', stockExchangeType={'code': exchange},
                         currencyType={'code': 'USD'}, marketStatus='PREOPEN', closePrice=101,
                         compareToPreviousClosePrice=0, fluctuationsRatio=0)
            expected = datetime.fromisoformat(f'{day}T13:00:00{zone}')
            for hour in (13, 16):
                for dates in ((day, earlier), (later, day)):
                    with self.subTest(symbol=symbol, hour=hour, dates=dates):
                        basic['localTradedAt'] = f'{dates[0]}T20:00:00{zone}'
                        rows = [dict(stockExchangeType={'code': exchange}, closePrice=101-i,
                                     compareToPreviousClosePrice=1,
                                     localTradedAt=f'{d}T{hour if d == day else 16}:00:00{zone}')
                                for i, d in enumerate(dates)]
                        stamp, price, prev, session, _ = _naver(basic, symbol, rows)
                        self.assertEqual((price, prev, session), (101, 100, 'close'))
                        if dates[0] == day:
                            self.assertEqual(stamp, expected)
                        else:
                            self.assertEqual(_history(symbol, rows, stamp.date()), [[int(expected.timestamp()), 100]])
                        normal = dates.index(earlier if earlier in dates else later)
                        rows[normal]['localTradedAt'] = f'{dates[normal]}T13:00:00{zone}'
                        self.assertIsNone(_naver(basic, symbol, rows))

    async def test_official_nikkei_http_is_bounded_and_isolated(self):
        from async_data_provider import AsyncDataProvider
        from macro_feed import NIKKEI

        provider = AsyncDataProvider()
        with patch('async_data_provider.requests.Session') as session:
            client = session.return_value.__enter__.return_value
            client.get.return_value.status_code = 200
            client.get.return_value.content = '日経平均株価'.encode()
            self.assertEqual(await provider._get_json(NIKKEI, timeout=1), '日経平均株価')
            self.assertEqual(client.get.call_args.args, (NIKKEI,))
            self.assertFalse(client.get.call_args.kwargs['allow_redirects'])
            self.assertEqual(client.get.call_args.kwargs['timeout'], 1)
            self.assertFalse(client.trust_env)
            client.get.return_value.status_code = 403
            self.assertIsNone(await provider._get_json(NIKKEI, timeout=1))
            self.assertIsNone(provider.session)

    async def test_new_nikkei_sources_validate_cash_identity_dates_and_changes(self):
        import json
        from macro_feed import _eastmoney, _nikkei_news

        def page(**updates):
            value = dict(code='N101/T', time='12/30 15:30', value=60600, closeValue=60000,
                         diff=600, diffPercent=1)
            data = {'props': {'pageProps': {'page': 'NK225', 'indicatorValue': {**value, **updates}}}}
            return '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(data) + '</script>'

        with patch('macro_feed.datetime', wraps=datetime) as clock:
            clock.now.return_value = datetime.fromisoformat('2027-01-01T00:15:00+09:00')
            local, price, prior, session, _ = _nikkei_news(page())
            self.assertEqual(local.isoformat(), '2026-12-30T15:30:00+09:00')
            self.assertEqual((price, prior, session), (60600, 60000, 'close'))
            self.assertEqual(_nikkei_news(page(time='12/30 15:30 大引')), _nikkei_news(page()))
            for invalid in ('12/30 11:30 前引', '12/30 15:29 大引', '01/04 15:30 大引'):
                self.assertIsNone(_nikkei_news(page(time=invalid)))
            for bad in [dict(code='N101/F'), dict(diff=0), dict(diffPercent=4), dict(time='12/30 12:01')]:
                self.assertIsNone(_nikkei_news(page(**bad)))

        east = dict(f57='N225', f58='日经225', f107=100, f59=2, f152=2, f43=6030000, f60=6000000,
                    f86=int(datetime.fromisoformat('2026-12-21T10:37:00+09:00').timestamp()),
                    f169=30000, f170=50)
        for bad in [dict(f57='N225F'), dict(f107=99), dict(f59=1), dict(f60=1), dict(f170=90), dict(f43=True)]:
            self.assertIsNone(_eastmoney(dict(rc=0, data={**east, **bad})))

        from macro_feed import NIKKEI_NEWS, EASTMONEY, NIKKEI
        for stamp, price in [('10:39', 60600), ('10:35', 60300), ('10:41', 60300)]:
            started = {}
            parallel = asyncio.Event()

            async def read(url, timeout):
                if url not in (NIKKEI_NEWS, EASTMONEY, NIKKEI):
                    return None
                started[url] = timeout
                if len(started) == 3:
                    parallel.set()
                await asyncio.wait_for(parallel.wait(), 1)
                if url == NIKKEI:
                    raise TimeoutError('private-response-marker')
                if url == EASTMONEY:
                    return dict(rc=0, data=east)
                return page(time='12/21 ' + stamp)

            with self.assertLogs('macro_feed', level='WARNING') as logs:
                row = await fetch_macro(read, '^N225')
            self.assertEqual(started, {NIKKEI_NEWS: 1.5, NIKKEI: 1.5, EASTMONEY: .85})
            self.assertEqual((row['price'], row['previous_close'], row['change']), (price, 60000, price - 60000))
            self.assertEqual(row['source'], 'Nikkei 日本經濟新聞' if price == 60600 else 'Eastmoney 東方財富')
            self.assertIn('Nikkei ^N225 TimeoutError', ' '.join(logs.output))
            self.assertNotRegex(' '.join(logs.output), r'private-response-marker|https?://')

    async def test_nikkei_news_http_failure_logs_only_metadata(self):
        from async_data_provider import AsyncDataProvider
        from macro_feed import NIKKEI_NEWS
        session = Mock()
        session.get.return_value = AsyncMock()
        response = session.get.return_value.__aenter__.return_value
        response.status = 403
        response.text.return_value = 'private-response-marker'
        api = AsyncDataProvider(session)
        with self.assertLogs('macro_feed', level='WARNING') as logs:
            self.assertIsNone(await api._get_json(NIKKEI_NEWS, 1.5))
        self.assertRegex(logs.records[0].getMessage(), r'^NikkeiNews \^N225 HTTP_403 \d+ms$')
        self.assertFalse(session.get.call_args.kwargs['allow_redirects'])
        response.text.assert_not_called()
