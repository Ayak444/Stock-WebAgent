"""
異步數據提供者
使用 asyncio + aiohttp 實現高效的並發數據獲取
替代原本的同步 requests 調用
"""
import asyncio
import logging
import time
import aiohttp
import requests
import pandas as pd
from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, List, Tuple
import json
from cache_layer import cache_manager
from macro_feed import EASTMONEY, NIKKEI, NIKKEI_NEWS, fetch_macro, nikkei_warning
from market_provenance import is_stale, unavailable_quote, institutional_provider

_MACRO_TICKERS = {
    "^TWII": "台灣加權", "^SOX": "費城半導體", "^GSPC": "S&P 500",
    "TSM": "台積電 ADR", "NVDA": "輝達", "^N225": "日經 225",
    "^KS11": "韓國綜合", "^VIX": "VIX 恐慌",
}
_macro_refresh = None
_macro_ready = None


def cached_macro_snapshot():
    """Return the fresh public quote data only, without triggering network I/O."""
    board = cache_manager.memory_cache.get("macro_indices")
    return board if complete_macro_board(board) else None


def complete_macro_board(board):
    if not board or set(board) != set(_MACRO_TICKERS.values()):
        return False
    now = time.time()
    for symbol, name in _MACRO_TICKERS.items():
        row = board[name]
        if (not row.get("available") or row.get("stale") or not row.get("previous_close")
                or row.get("change") is None or row.get("pct_change") is None
                or len(row.get("history", ())) < 2 or not row.get("as_of")
                or is_stale(symbol, datetime.fromisoformat(row["as_of"]).timestamp(), row.get("session"), now)):
            return False
    return True


async def maintain_macro(provider, ready):
    """Bypass the public TTL on retries, but share the flight with HTTP readers."""
    failures = 0
    while True:
        complete = False
        try:
            await provider.get_macro_indices(refresh=True)
            complete = cached_macro_snapshot() is not None
        except Exception as exc:
            logging.getLogger(__name__).warning("Market board warmup failed: %s", type(exc).__name__)
        if complete:
            ready.set()
            failures = 0
            delay = 36  # Refresh before the 45s public TTL.
        else:
            failures += 1
            delay = 0.5 if failures == 1 else 2 if failures == 2 else 10
        await asyncio.sleep(delay)


def _publish_macro(cache, responses):
    result = {}
    ttl = 45
    for (symbol, name), response in zip(_MACRO_TICKERS.items(), responses):
        row = response if isinstance(response, dict) else unavailable_quote()
        key = "macro_good:" + symbol
        old = cache.get(key)
        if old and (not row.get("available") or old["as_of"] > row["as_of"]
                    or (not row.get("previous_close") and old["as_of"] == row["as_of"])):
            row = dict(old, stale=True, fallback=True)
        elif row.get("previous_close") and not row.get("stale"):
            cache.set(key, row, ttl_seconds=3600)
        if row.get("stale") or not row.get("previous_close"):
            ttl = 15
        result[name] = row
    if all(row.get("previous_close") for row in result.values()):
        cache.set("macro_recent", result, ttl_seconds=180)
    else:
        cache.delete("macro_recent")
    cache.set("macro_indices", result, ttl_seconds=ttl)
    return result


async def _refresh_macro(provider, cache, ready):
    """Publish the first complete board, then let a slower TWSE improve it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 0.55
    fallback = loop.create_future()
    twse = asyncio.gather(
        provider._fetch_macro_symbol("^TWII", _MACRO_TICKERS["^TWII"], fallback.set_result),
        return_exceptions=True,
    )
    try:
        others = await asyncio.gather(*(
            provider._fetch_macro_symbol(symbol, name)
            for symbol, name in _MACRO_TICKERS.items() if symbol != "^TWII"
        ), return_exceptions=True)
        await asyncio.wait((twse, fallback), return_when=asyncio.FIRST_COMPLETED)
        if not twse.done():
            # Fast official replies get priority without charging every request
            # the entire MIS timeout. This budget starts with the first fetch.
            await asyncio.wait((twse,), timeout=max(0, deadline - loop.time()))
        if not twse.done():
            provisional = dict(fallback.result(), fallback=True, refreshing=True)
            ready.set_result(_publish_macro(cache, [provisional, *others]))
        (final,) = await twse
        result = _publish_macro(cache, [final, *others])
        if not ready.done():
            ready.set_result(result)
    finally:
        if not twse.done():
            twse.cancel()
            await asyncio.gather(twse, return_exceptions=True)


def _finish_macro(task, ready):
    global _macro_refresh, _macro_ready
    error = None if task.cancelled() else task.exception()
    if not ready.done():
        ready.cancel()
    if task is _macro_refresh:
        _macro_refresh = _macro_ready = None
    if error:
        task.get_loop().call_exception_handler({"message": "Market refresh failed", "exception": error})


TW_TZ = timezone(timedelta(hours=8))

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def _nikkei_request(url, timeout):
    # The official index page rejects our aiohttp client. Keep this transport
    # independent of shared async sessions and bound both connect and read.
    with requests.Session() as client:
        client.trust_env = False
        response = client.get(url, headers=HEADERS, timeout=timeout, allow_redirects=False)
        if response.status_code != 200:
            raise requests.HTTPError(response=response)
        result = response.content.decode("utf-8") if url == NIKKEI else response.json()
        if result is None:
            raise ValueError("empty quote response")
        return result


class AsyncDataProvider:
    """
    異步數據提供者
    - 並行請求多個數據源
    - 結果自動緩存
    - 線程安全的 asyncio 操作
    """
    
    def __init__(self, session: Optional[aiohttp.ClientSession] = None):
        self.session = session
        self._session_owned = session is None  # 是否由本類管理 session
    
    async def __aenter__(self):
        if self._session_owned and self.session is None:
            self.session = aiohttp.ClientSession()
        return self
    
    async def __aexit__(self, exc_type, exc_val, exc_tb):
        if self._session_owned and self.session:
            await self.session.close()
    
    async def _ensure_session(self):
        """確保 session 存在"""
        if self.session is None:
            self.session = aiohttp.ClientSession()
    
    async def _get_json(self, url: str, timeout: float = 10):
        """Fetch JSON, except for the official Nikkei UTF-8 index page."""
        if url in (NIKKEI, NIKKEI_NEWS, EASTMONEY):
            started = time.monotonic()
            try:
                if url == NIKKEI_NEWS:
                    await self._ensure_session()
                    async with self.session.get(url, headers=HEADERS, timeout=timeout, allow_redirects=False) as resp:
                        if resp.status == 200:
                            return await resp.text(encoding="utf-8")
                        nikkei_warning(url, f"HTTP_{resp.status}", started)
                        return None
                return await asyncio.wait_for(asyncio.to_thread(_nikkei_request, url, timeout), timeout)
            except requests.HTTPError as exc:
                nikkei_warning(url, f"HTTP_{exc.response.status_code}" if exc.response is not None else "HTTPError", started)
            except Exception as exc:
                nikkei_warning(url, type(exc).__name__, started)
            return None
        try:
            await self._ensure_session()
            async with self.session.get(url, headers=HEADERS, timeout=timeout) as resp:
                if resp.status == 200:
                    return await resp.json()
        except asyncio.TimeoutError:
            print(f"超時：{url}")
        except Exception as e:
            print(f"請求失敗 {url}: {e}")
        return None
    
    async def is_market_open(self) -> bool:
        """檢查市場是否開盤"""
        now = datetime.now(TW_TZ)
        if now.weekday() >= 5:  # 週末
            return False
        start = now.replace(hour=9, minute=0, second=0, microsecond=0)
        end = now.replace(hour=13, minute=30, second=0, microsecond=0)
        return start <= now <= end
    
    async def get_macro_indices(self, *, refresh=False) -> Dict[str, Dict]:
        """Share one refresh across requests, including disconnected clients."""
        global _macro_refresh, _macro_ready
        cache = cache_manager.memory_cache
        cached = cache.get("macro_indices")
        if cached and not refresh:
            return cached
        # No await between checking and registering the shared event-loop task.
        if _macro_refresh is None or _macro_refresh.done():
            ready = _macro_ready = asyncio.get_running_loop().create_future()
            _macro_refresh = asyncio.create_task(_refresh_macro(self, cache, _macro_ready))
            _macro_refresh.add_done_callback(lambda task: _finish_macro(task, ready))
        recent = cache.get("macro_recent")
        if recent and not refresh:
            # The normal TTL expired. Preserve the source time and distinguish
            # the previous snapshot from a successful live refresh.
            result = {}
            now = datetime.now(timezone.utc).timestamp()
            for symbol, name in _MACRO_TICKERS.items():
                row = recent[name]
                stamp = datetime.fromisoformat(row["as_of"]).timestamp()
                stale = row.get("stale") or is_stale(symbol, stamp, row.get("session"), now)
                result[name] = dict(row, refreshing=True, stale=stale, fallback=row.get("fallback") or stale)
            return result
        return await asyncio.shield(_macro_ready)

    async def _fetch_macro_symbol(self, symbol: str, name: str, on_fallback=None) -> Dict:
        """Keep the full refresh bounded even during DNS/provider outages."""
        try:
            return await asyncio.wait_for(fetch_macro(self._get_json, symbol, on_fallback), timeout=4.5)
        except asyncio.TimeoutError:
            return unavailable_quote("deadline")

    async def get_stock_history(self, ticker: str, days: int = 180) -> pd.DataFrame:
        from market_routing import market_router
        return await market_router.history(self._get_json, ticker, days)

    async def get_realtime_price(self, ticker: str) -> Optional[float]:
        """獲取實時價格"""
        try:
            url = f"https://query2.finance.yahoo.com/v10/finance/quoteSummary/{ticker}"
            data = await self._get_json(url, timeout=5)
            
            if data and 'quoteSummary' in data and 'result' in data['quoteSummary']:
                price = data['quoteSummary']['result'][0]['price']['regularMarketPrice']
                return float(price)
        except Exception as e:
            print(f"獲取 {ticker} 實時價格失敗: {e}")
        
        return None
    
    async def get_multiple_prices(self, tickers: List[str]) -> Dict[str, float]:
        """
        並行獲取多個股票的實時價格
        """
        tasks = [self.get_realtime_price(ticker) for ticker in tickers]
        prices = await asyncio.gather(*tasks, return_exceptions=True)
        
        result = {}
        for ticker, price in zip(tickers, prices):
            result[ticker] = price if isinstance(price, (int, float)) else None
        
        return result
    
    async def get_fx_status(self) -> Tuple[int, str]:
        """
        獲取外匯狀況（台幣升貶）
        返回：(狀態值: -1升1貶0平, 說明文字)
        """
        try:
            url = "https://query2.finance.yahoo.com/v8/finance/chart/USDTWD=X?range=30d&interval=1d"
            data = await self._get_json(url, timeout=8)
            
            if data and 'chart' in data and data['chart']['result']:
                result_data = data['chart']['result'][0]
                closes = result_data['indicators']['quote'][0]['close']
                closes = [c for c in closes if c is not None]
                
                if len(closes) >= 10:
                    current = closes[-1]
                    prev = closes[-10]
                    change_pct = (current - prev) / prev * 100
                    
                    if change_pct > 0.5:
                        return 1, "台幣貶值（對出口股有利）"
                    elif change_pct < -0.5:
                        return -1, "台幣升值（對出口股不利）"
                    else:
                        return 0, "台幣波動不大"
        except Exception as e:
            print(f"獲取匯率失敗: {e}")
        
        return 0, "無法判斷"
    
    async def get_chip_data(self) -> Dict:
        """
        獲取籌碼面數據（外資、投信、自營商）
        注：此示例返回格式，實際需連接真實數據源
        """
        return await asyncio.to_thread(institutional_provider.get)
    
    async def close(self):
        """關閉 session"""
        if self._session_owned and self.session:
            await self.session.close()


# 便利函數：創建全局異步數據提供者
_async_provider_session = None


async def get_async_provider() -> AsyncDataProvider:
    """取得全局異步數據提供者"""
    global _async_provider_session
    if _async_provider_session is None:
        _async_provider_session = aiohttp.ClientSession()
    return AsyncDataProvider(_async_provider_session)


async def close_async_provider():
    """關閉全局異步數據提供者"""
    global _async_provider_session
    if _macro_refresh is not None:
        _macro_refresh.cancel()
        await asyncio.gather(_macro_refresh, return_exceptions=True)
    if _async_provider_session:
        await _async_provider_session.close()
        _async_provider_session = None
