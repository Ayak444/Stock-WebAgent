"""Shared quote and official institutional provenance for sync/async callers."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from zoneinfo import ZoneInfo
import math
import re
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone, timedelta

import requests

TW_TZ = timezone(timedelta(hours=8))
TPEX_INSTITUTIONAL_URL = "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"
TWSE_INSTITUTIONAL_URL = "https://www.twse.com.tw/rwd/zh/fund/T86"
TWSE_CHIP_EXECUTOR = ThreadPoolExecutor(max_workers=3, thread_name_prefix="twse-institutional")
ORDINARY_OR_ETF_CODE = r"(?:[1-9][0-9]{3}|00[0-9]{3,4}[A-Z]?)"
INSTITUTIONAL_SUCCESS_TTL = 300
INSTITUTIONAL_FAILURE_TTL = 20


def institutional_failure_reason(exc):
    """Return a fixed category only; never serialize provider exception text."""
    pending, seen, causes = [exc], set(), set()
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, socket.gaierror) or type(current).__name__ == "NameResolutionError":
            return "dns"
        if isinstance(current, requests.exceptions.ReadTimeout) or type(current).__name__ == "ReadTimeoutError":
            causes.add("read")
        if isinstance(current, requests.exceptions.ConnectTimeout) or type(current).__name__ == "ConnectTimeoutError":
            causes.add("connect")
        if isinstance(current, BaseException):
            pending.extend(value for value in current.args if isinstance(value, BaseException))
            pending.extend(value for value in (current.__cause__, current.__context__,
                                               getattr(current, "reason", None))
                           if isinstance(value, BaseException))
    if "read" in causes:
        return "read"
    if "connect" in causes:
        return "connect"
    if isinstance(exc, TimeoutError):
        return "deadline"
    if isinstance(exc, (requests.exceptions.ConnectionError, requests.exceptions.HTTPError)):
        return "connect"
    return "schema"


def finite_number(value, positive=False):
    try:
        number = float(str(value).replace(",", "").replace("−", "-").strip())
        return number if math.isfinite(number) and (not positive or number > 0) else None
    except (TypeError, ValueError):
        return None


def unavailable_quote(reason="source_unavailable"):
    return {"available": False, "price": None, "change": None, "pct_change": None,
            "reason": reason, "source": "Yahoo Finance daily chart", "as_of": None,
            "previous_close": None, "session": None, "stale": False, "fallback": False}


# Session boundaries in the exchange's own timezone (including US DST).
# A daily candle timestamp identifies a session, not the time of its close.
MARKETS = {
    "^TWII": ("Asia/Taipei", "TWD", 900, 1330),
    "^N225": ("Asia/Tokyo", "JPY", 900, 1530),
    "^KS11": ("Asia/Seoul", "KRW", 900, 1530),
    "^VIX": ("America/Chicago", "USD", 315, 1515),
    **{s: ("America/New_York", "USD", 930, 1600) for s in ("TSM", "NVDA", "^GSPC", "^SOX")},
}


# Published US equity sessions (ET), not extended trading or options.
# https://www.nyse.com/trade/hours-calendars — extend when the next schedule is published.
_US_EARLY = frozenset({
    "2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24",
})


def session_close_hhmm(symbol, local):
    if symbol in ("TSM", "NVDA") and local.date().isoformat() in _US_EARLY:
        return 1300
    return MARKETS[symbol][3]


def market_time(symbol, ts):
    return datetime.fromtimestamp(ts, ZoneInfo(MARKETS[symbol][0]))


def is_stale(symbol, stamp, session, now):
    """Conservative on exchange holidays. Retain the true timestamp and flag a possible lag."""
    local = market_time(symbol, now)
    quoted = market_time(symbol, stamp)
    expected = local.date()
    if local.hour * 100 + local.minute < MARKETS[symbol][2]:
        expected -= timedelta(days=1)
    while expected.weekday() >= 5:
        expected -= timedelta(days=1)
    if quoted.date() < expected:
        return True
    if session == "intraday":
        # The Tokyo lunch recess is not an outage.
        if symbol == "^N225" and 1130 <= local.hour * 100 + local.minute < 1300 and quoted.hour == 11:
            return False
        return now - stamp > 1800
    return False


def make_quote(symbol, price, previous, ts, source, history, session, now, fallback=False):
    # Round the published inputs before subtraction. Daily float32 samples
    # (e.g. SOX) otherwise disagree with the two-decimal amounts shown.
    price = float(Decimal(str(price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    previous = round(previous, 2) if previous else None
    if price <= 0:
        return unavailable_quote("invalid_quote")
    change = round(price - previous, 2) if previous else None
    return {"available": True, "price": price, "history": history[-59:] + [[int(ts), price]],
            "previous_close": previous or None, "change": change,
            "pct_change": round(change / previous * 100, 2) if previous else None,
            "reason": None if previous else "previous_quote_unavailable",
            "source": source, "as_of": datetime.fromtimestamp(ts, timezone.utc).isoformat(),
            "session": session, "fallback": fallback,
            "stale": is_stale(symbol, ts, session, now) if symbol in MARKETS else False}


def _positive_quote_number(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _regular_quote(meta, symbol, bar_ts, now):
    if symbol not in MARKETS or not isinstance(meta, dict):
        return None
    price, ts = meta.get("regularMarketPrice"), meta.get("regularMarketTime")
    if not all(_positive_quote_number(v) for v in (price, ts, bar_ts)) or not bar_ts <= ts <= now:
        return None
    local = market_time(symbol, ts)
    if (meta.get("gmtoffset") != local.utcoffset().total_seconds()
            or market_time(symbol, bar_ts).date() != local.date()):
        return None
    return price, ts


def macro_quote(payload, expected_symbol=None):
    try:
        chart = payload['chart']['result'][0]
        closes = chart['indicators']['quote'][0]['close']
        timestamps = chart['timestamp']
        if not closes or not timestamps or len(closes) != len(timestamps):
            return unavailable_quote("missing_quote")
        meta = chart.get("meta") or {}
        symbol = expected_symbol
        if symbol in MARKETS:
            zone, currency, _, _ = MARKETS[symbol]
            kind = "INDEX" if symbol.startswith("^") else "EQUITY"
            if (meta.get("symbol") != symbol or meta.get("currency", currency) != currency
                    or meta.get("instrumentType") != kind or meta.get("dataGranularity") != "1d"
                    or meta.get("exchangeTimezoneName", zone) != zone):
                return unavailable_quote("invalid_instrument")
        price = finite_number(closes[-1], positive=True)
        ts = finite_number(timestamps[-1], positive=True)
        if ts is None or (price is None and closes[-1] is not None):
            return unavailable_quote("invalid_quote")
        now = datetime.now(timezone.utc).timestamp()
        if not 0 <= now - ts <= 10 * 86400:
            return unavailable_quote("stale_or_future_quote")
        session = "daily"
        source = "Yahoo Finance daily chart"
        regular = _regular_quote(meta, symbol, timestamps[-1], now)
        if regular and (price is None or abs(regular[0] - price) <= 0.01):
            price, ts = regular
            local = market_time(symbol, ts)
            session = "close" if local.hour * 100 + local.minute >= session_close_hhmm(symbol, local) else "intraday"
            source = "Yahoo Finance 一般交易時段報價"
        elif price is None:
            return unavailable_quote("invalid_quote")

        previous = finite_number(closes[-2], positive=True) if len(closes) > 1 else None
        if symbol in MARKETS and previous:
            prior = finite_number(timestamps[-2], positive=True)
            if (not prior or not 0 < ts - prior <= 10 * 86400
                    or market_time(symbol, prior).date() >= market_time(symbol, ts).date()):
                previous = None
        history = []
        for raw_ts, raw_close in zip(timestamps[-60:-1], closes[-60:-1]):
            stamp = finite_number(raw_ts, positive=True)
            close = finite_number(raw_close, positive=True)
            if (stamp and close and 0 < ts - stamp <= 100 * 86400
                    and (not history or stamp > history[-1][0])
                    and (symbol not in MARKETS or market_time(symbol, stamp).date() < market_time(symbol, ts).date())):
                history.append([int(stamp), round(close, 2)])
        return make_quote(symbol, price, previous, ts, source, history, session, now)
    except (AttributeError, TypeError, ValueError, KeyError, IndexError, OverflowError, OSError, InvalidOperation):
        return unavailable_quote("invalid_response")


def official_date(value):
    raw = str(value or "").strip().replace("/", "").replace("-", "")
    if len(raw) == 7 and raw.isdigit():
        raw = str(int(raw[:3]) + 1911) + raw[3:]
    try:
        date = datetime.strptime(raw, "%Y%m%d").date()
    except ValueError:
        return None
    today = datetime.now(TW_TZ).date()
    return date.isoformat() if 0 <= (today - date).days <= 7 else None


def normalize_twse_institutional(payload):
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        return {}
    as_of = official_date(payload.get("date"))
    headers = [str(field).replace(" ", "") for field in payload.get("fields", [])]
    foreign_name = "外陸資買賣超股數(不含外資自營商)"
    if not as_of or foreign_name not in headers or "投信買賣超股數" not in headers:
        return {}
    fi, ti = headers.index(foreign_name), headers.index("投信買賣超股數")
    code_index = headers.index("證券代號") if "證券代號" in headers else 0
    result = {}
    for row in payload.get("data", []):
        if len(row) <= max(fi, ti, code_index):
            continue
        code = str(row[code_index]).strip()
        foreign, trust = finite_number(row[fi]), finite_number(row[ti])
        if not re.fullmatch(ORDINARY_OR_ETF_CODE, code) or foreign is None or trust is None:
            continue
        result[code + ".TW"] = {"Foreign": foreign, "Trust": trust, "unit": "shares",
                                 "as_of": as_of, "source": TWSE_INSTITUTIONAL_URL, "market": "上市"}
    return result


def normalize_tpex_institutional(rows):
    result = {}
    for row in rows if isinstance(rows, list) else []:
        clean = {str(key).replace(" ", ""): value for key, value in row.items()}
        code = str(clean.get("SecuritiesCompanyCode", "")).strip()
        as_of = official_date(clean.get("Date"))
        foreign = finite_number(clean.get("ForeignInvestorsIncludeMainlandAreaInvestors-Difference"))
        trust = finite_number(clean.get("SecuritiesInvestmentTrustCompanies-Difference"))
        if not re.fullmatch(ORDINARY_OR_ETF_CODE, code) or not as_of or foreign is None or trust is None:
            continue
        result[code + ".TWO"] = {"Foreign": foreign, "Trust": trust, "unit": "shares",
                                  "as_of": as_of, "source": TPEX_INSTITUTIONAL_URL, "market": "上櫃"}
    return result


class InstitutionalProvider:
    def __init__(self):
        self._lock = threading.Lock()
        self._market_cache = {}
        self._pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="institutional")

    @staticmethod
    def _json(url):
        response = requests.get(url, timeout=(2,4), headers={"User-Agent": "Stock-WebAgent"})
        response.raise_for_status()
        return response.json()

    def _twse(self):
        # Keep the historical rows-only interface for callers of this helper.
        return self._twse_result()[0]

    def _twse_result(self):
        def load(offset):
            date = (datetime.now(TW_TZ) - timedelta(days=offset)).strftime("%Y%m%d")
            try:
                payload = self._json(
                    f"{TWSE_INSTITUTIONAL_URL}?date={date}&selectType=ALLBUT0999&response=json")
                if not isinstance(payload, dict) or not isinstance(payload.get("stat"), str):
                    return {}, "schema"
                if payload["stat"] != "OK":
                    return {}, "no_data"
                if not isinstance(payload.get("data"), list) or not isinstance(payload.get("fields"), list):
                    return {}, "schema"
                rows = normalize_twse_institutional(payload)
                return rows, None if rows else ("no_data" if not payload["data"] else "schema")
            except Exception as exc:
                return {}, institutional_failure_reason(exc)
        futures = [TWSE_CHIP_EXECUTOR.submit(load, offset) for offset in range(8)]
        done, pending = wait(futures, timeout=8)
        for future in pending:
            future.cancel()
        outcomes = [future.result() for future in done]
        candidates = [rows for rows, reason in outcomes if rows]
        if candidates:
            return max(candidates, key=lambda rows: max(row['as_of'] for row in rows.values())), None
        reasons = {reason for rows, reason in outcomes}
        if pending:
            reasons.add("deadline")
        reason = next((value for value in ("dns", "connect", "read", "deadline", "schema", "no_data")
                       if value in reasons), "no_data")
        return {}, reason

    def _tpex_result(self):
        try:
            payload = self._json(TPEX_INSTITUTIONAL_URL)
            if not isinstance(payload, list):
                return {}, "schema"
            rows = normalize_tpex_institutional(payload)
            return rows, None if rows else ("no_data" if not payload else "schema")
        except Exception as exc:
            return {}, institutional_failure_reason(exc)

    def get(self):
        with self._lock:
            now = time.monotonic()
            loaders = {"上市": self._twse_result, "上櫃": self._tpex_result}
            futures = {market: self._pool.submit(loader) for market, loader in loaders.items()
                       if market not in self._market_cache or now >= self._market_cache[market]["expires"]}
            wait(futures.values(), timeout=12)
            for market, future in futures.items():
                try:
                    if not future.done():
                        future.cancel()
                        raise TimeoutError
                    rows, reason = future.result()
                except Exception as exc:
                    rows, reason = {}, institutional_failure_reason(exc)
                ttl = INSTITUTIONAL_SUCCESS_TTL if rows else INSTITUTIONAL_FAILURE_TTL
                self._market_cache[market] = {"rows": rows, "reason": reason,
                                              "expires": time.monotonic() + ttl}
            result, coverage = {}, {}
            for market, cached in self._market_cache.items():
                rows = cached["rows"]
                result.update({ticker: dict(row) for ticker, row in rows.items()})
                coverage[market] = {"available": bool(rows), "as_of": max((r["as_of"] for r in rows.values()), default=None),
                                    "reason": None if rows else cached["reason"]}
            result["_coverage"] = coverage
            return result


institutional_provider = InstitutionalProvider()
