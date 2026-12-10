"""Official Taiwan cash-market sessions and monthly OHLCV for backtests."""

import re
import time
from datetime import date, timedelta
from urllib.parse import urlencode

from cache_layer import MemoryCache
from valuation_service import load_calendar_exceptions, validated_calendar_exceptions


HOLIDAY_URL = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule"
TWSE_INDEX_URL = "https://www.twse.com.tw/rwd/zh/TAIEX/MI_5MINS_HIST"
TPEX_INDEX_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingIndex"
TPEX_STOCK_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/tradingStock"
BACKTEST_WORKERS = 6
_calendar_cache = MemoryCache(max_size=64)


class BacktestHistoryError(RuntimeError):
    """A structured reason for refusing an unverified backtest window."""


def _roc_day(value):
    year, month, day = map(int, value.split("/"))
    return date(year + 1911, month, day)


def _remaining(deadline):
    return max(0, deadline - time.monotonic())


def _report_rows(report, count_key):
    fields = tuple(field.replace(" ", "") for field in report["fields"])
    rows = report["data"]
    if (not isinstance(rows, list) or len(rows) != report[count_key] or not rows
            or len(set(fields)) != len(fields)
            or any(not isinstance(row, list) or len(row) != len(fields) for row in rows)):
        raise ValueError("invalid exchange report rows")
    return fields, rows


def _closures(load_json, year):
    key = f"annual:{year}"
    cached = _calendar_cache.get(key)
    if cached is not None:
        return cached
    report = load_json(f"{HOLIDAY_URL}?date={year}&response=json")
    if (report["stat"] != "ok" or report["queryYear"] != year
            or report["date"] != f"{year}0101"):
        raise ValueError("annual calendar year mismatch")
    fields, rows = _report_rows(report, "total")
    day_col, name_col = fields.index("日期"), fields.index("名稱")
    days = set()
    for row in rows:
        day = date.fromisoformat(row[day_col])
        name = row[name_col].strip()
        if day.year != year or not name:
            raise ValueError("invalid annual calendar entry")
        if not any(marker in name for marker in ("開始交易", "最後交易", "恢復交易")):
            days.add(day)
    _calendar_cache.set(key, frozenset(days), ttl_seconds=3600)
    return days


def _most_recent_completed(load_json, pool, market, now, deadline):
    exceptions = {date.fromisoformat(row["date"]) for row in validated_calendar_exceptions(
        load_calendar_exceptions(), market, now.date())}
    # The exchange can publish its closing series after the 13:30 closing bell.
    day = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
    annual = {}
    for _ in range(31):
        if day.weekday() < 5 and day not in exceptions:
            if day.year not in annual:
                annual[day.year] = pool.submit(_closures, load_json, day.year).result(_remaining(deadline))
            if day not in annual[day.year]:
                return day
        day -= timedelta(days=1)
    raise ValueError("no verified completed market day")


def closed_market_day(load_json, market, day):
    if day.weekday() >= 5:
        return True
    exceptions = validated_calendar_exceptions(load_calendar_exceptions(), market, day)
    return any(row["date"] == day.isoformat() for row in exceptions) or day in _closures(load_json, day.year)


def _index_days(load_json, market, month, latest):
    first = month.strftime("%Y%m%d")
    recent = month == latest.replace(day=1)
    key = f"{market}:{first}:{latest if recent else 'archive'}"
    cached = _calendar_cache.get(key)
    if cached is not None:
        return cached

    if market == "TW":
        report = load_json(f"{TWSE_INDEX_URL}?date={first}&response=json")
        title = f"{month.year - 1911}年{month.month:02d}月"
        if (report["stat"] != "OK" or report["date"] != first
                or title not in report["title"] or "發行量加權股價指數歷史資料" not in report["title"]):
            raise ValueError("TWSE index report month mismatch")
        fields, rows = _report_rows(report, "total")
    else:
        params = urlencode({"date": month.strftime("%Y/%m/%d"), "response": "json"})
        payload = load_json(f"{TPEX_INDEX_URL}?{params}")
        if payload["stat"] != "ok" or payload["date"] != first:
            raise ValueError("TPEx index report month mismatch")
        report = next(table for table in payload["tables"] if table["title"] == "日成交量值指數")
        if report["date"] != first:
            raise ValueError("TPEx index table month mismatch")
        fields, rows = _report_rows(report, "totalCount")

    day_col = fields.index("日期")
    days = sorted(_roc_day(row[day_col]) for row in rows)
    if len(set(days)) != len(days) or any(day.replace(day=1) != month for day in days):
        raise ValueError("invalid market session dates")
    completed = tuple(day for day in days if day <= latest)
    if not completed or (recent and completed[-1] != latest):
        raise ValueError("market index has not published the latest completed session")
    _calendar_cache.set(key, completed, ttl_seconds=300 if recent else 86_400)
    return completed


def verified_backtest_sessions(load_json, pool, market, now, required, month_limit, deadline, *, since=None):
    latest = _most_recent_completed(load_json, pool, market, now, deadline)
    month = latest.replace(day=1)
    months = []
    for _ in range(month_limit):
        months.append(month)
        month = (month - timedelta(days=1)).replace(day=1)
    sessions = []
    for start in range(0, len(months), BACKTEST_WORKERS):
        batch = months[start:start + BACKTEST_WORKERS]
        reports = pool.map(lambda month: _index_days(load_json, market, month, latest),
                           batch, timeout=_remaining(deadline))
        for month, days in zip(batch, reports):
            if since is None:
                sessions.extend(reversed(days))
                if len(sessions) >= required:
                    return tuple(reversed(sessions[:required]))
            else:
                sessions.extend(day for day in reversed(days) if day >= since)
                if month <= since.replace(day=1):
                    if len(sessions) >= required:
                        return tuple(reversed(sessions))
                    raise ValueError("market session history does not cover the requested period")
    raise ValueError("market session history does not cover the requested period")


def official_stock_month(load_json, market, stock_id, month):
    """Read only the echoed exchange, instrument and month in the backtest path."""
    first = month.strftime("%Y%m") + "01"
    if market == "TW":
        url = f"https://www.twse.com.tw/rwd/zh/afterTrading/STOCK_DAY?response=json&date={first}&stockNo={stock_id}"
        report = load_json(url)
        title = f"{month.year - 1911}年{month.month:02d}月 {stock_id} "
        if (report["stat"] != "OK" or report["date"] != first
                or not report["title"].startswith(title)):
            raise ValueError("TWSE OHLCV report identity mismatch")
        fields, rows = _report_rows(report, "total")
        names = ("日期", "開盤價", "最高價", "最低價", "收盤價", "成交股數")
        units = 1
    else:
        params = urlencode({"code": stock_id, "date": month.strftime("%Y/%m/01"), "response": "json"})
        url = f"{TPEX_STOCK_URL}?{params}"
        payload = load_json(url)
        if payload["stat"] != "ok" or payload["date"] != first or payload["code"] != stock_id:
            raise ValueError("TPEx OHLCV report identity mismatch")
        report = next(table for table in payload["tables"] if table["title"] == "個股日成交資訊")
        if report["date"] != first:
            raise ValueError("TPEx OHLCV table month mismatch")
        fields, rows = _report_rows(report, "totalCount")
        volume_name = "成交張數" if "成交張數" in fields else "成交仟股"
        names = ("日期", "開盤", "最高", "最低", "收盤", volume_name)
        units = 1000

    day_col, *prices, volume_col = (fields.index(name) for name in names)
    result = []
    for row in rows:
        day = _roc_day(row[day_col])
        if day.strftime("%Y%m") != first[:6]:
            raise ValueError("exchange OHLCV row outside requested month")
        try:
            values = [float(row[col].replace(",", "")) for col in prices]
            volume = int(row[volume_col].replace(",", "")) * units
        except (ValueError, TypeError, AttributeError):
            # Keep the invalid date in the candidate so window validation fails.
            values = [None] * 4
            volume = None
        result.append([day.isoformat(), *values, volume])
    return result
