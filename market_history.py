"""Date-addressed public closing prices only. Never persist user requests."""
from datetime import date
from functools import lru_cache
import gzip
import json
import os
from pathlib import Path
import re
import tempfile
import zlib

from market_insights import (
    TPEX_DAILY_URL, TPEX_OTC_URL, TWSE_DAILY_URL, TWSE_MI_INDEX_URL, _quote_date, parse_tpex_otc, parse_twse_mi_index,
)

MIN_REPORT_ROWS = 500
SEED_FILE = Path(__file__).with_name("market_history_seed.json.gz")
DISK = SEED_FILE.parent / "build" / "heatmap-history"
SESSIONS_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json&date={:%Y%m%d}"


def calendar_url(target):
    return SESSIONS_URL.format(target)


def report_url(market, day):
    if _quote_date(day) != day:
        raise ValueError("invalid report date")
    if market == "上市":
        return TWSE_MI_INDEX_URL + "&date=" + day.replace("-", "")
    if market == "上櫃":
        return TPEX_OTC_URL.format(day.replace("-", "/"))
    raise ValueError("unknown exchange")


def parse_report(market, day, payload):
    rows = parse_twse_mi_index(payload) if market == "上市" else parse_tpex_otc(payload, day)
    if not rows or any(row["Date"] != day for row in rows):
        raise ValueError("wrong session")
    closes = {row["Code"]: row["ClosingPrice"] for row in rows
              if re.fullmatch(r"[0-9]{4,6}", row["Code"])}
    if len(closes) < MIN_REPORT_ROWS:
        raise ValueError("incomplete session")
    return closes


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
            tmp = Path(file.name)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


@lru_cache(maxsize=1)
def _archive(path):
    try:
        with gzip.open(path, "rb") as file:
            raw = file.read(4_000_001)
        data = json.loads(raw) if len(raw) <= 4_000_000 else None
        if (isinstance(data, dict) and isinstance(data.get("calendar"), dict)
                and isinstance(data.get("reports"), dict)):
            return data
    except (OSError, EOFError, ValueError, RecursionError, zlib.error):
        pass
    return {"calendar": {}, "reports": {}}


def calendar_days(target):
    month = target.strftime("%Y-%m")
    try:
        record = _archive(SEED_FILE)["calendar"][month]
        through = date.fromisoformat(_quote_date(record["through"]))
        if (target > through or through.strftime("%Y-%m") != month
                or record["source"] != calendar_url(through)):
            return None
        days = [date.fromisoformat(_quote_date(day)) for day in record["days"]]
        if (not days or len(days) > 31 or days != sorted(set(days))
                or days[0].strftime("%Y-%m") != month or days[-1] > through):
            return None
        return [day for day in days if day <= target]
    except (KeyError, TypeError, ValueError):
        return None


def _valid(record, market, day, sources):
    if (not isinstance(record, dict) or record.get("market") != market
            or record.get("day") != day or record.get("source") not in sources):
        return False
    prices = record.get("closes")
    return (isinstance(prices, dict) and MIN_REPORT_ROWS <= len(prices) <= 10000
            and all(re.fullmatch(r"[0-9]{4,6}", code)
                    and type(value) in (int, float) and 0 < value < 1e10
                    for code, value in prices.items()))


def _path(market, day):
    if _quote_date(day) != day or market not in ("上市", "上櫃"):
        raise ValueError("invalid historical key")
    return DISK / (day + ("-TW.json" if market == "上市" else "-TWO.json"))


def _sources(market, day):
    return (report_url(market, day), TWSE_MI_INDEX_URL, TWSE_DAILY_URL) if market == "上市" else (
        report_url(market, day), TPEX_DAILY_URL)


def read_local(market, day):
    url = report_url(market, day)
    entries = _archive(SEED_FILE)["reports"].get(day)
    record = entries.get(market) if isinstance(entries, dict) else None
    if _valid(record, market, day, (url,)):
        return record, "seed"
    try:
        with _path(market, day).open("rb") as file:
            raw = file.read(256001)
        if len(raw) <= 256000:
            record = json.loads(raw)
            if _valid(record, market, day, _sources(market, day)):
                return record, "disk"
    except (OSError, ValueError, RecursionError):
        pass
    return None, None


def save_local(record):
    market, day = record["market"], record["day"]
    if not _valid(record, market, day, _sources(market, day)):
        return False
    try:
        raw = json.dumps(record, allow_nan=False, separators=(",", ":")).encode()
        atomic_write(_path(market, day), raw)
        # Retain enough sessions to cover month changes and two year-end anchors.
        suffix = "-TW.json" if market == "上市" else "-TWO.json"
        files = sorted(path for path in DISK.glob("*" + suffix)
                       if re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.name[: -len(suffix)]))
        for old in files[:-50]:
            if old.name[5:7] != "12" or int(old.name[:4]) < int(day[:4]) - 1:
                old.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def store_daily(service, market, day, rows):
    if len(rows) < MIN_REPORT_ROWS or any(row["Date"] != day for row in rows):
        return

    def save():
        # Match only the known, normalized provider labels.
        source = rows[0].get("source", "")
        if market == "上市":
            if "MI_INDEX" in source:
                url = TWSE_MI_INDEX_URL
            elif "STOCK_DAY_ALL" in source:
                url = TWSE_DAILY_URL
            else:
                return False
        elif source == "證券櫃檯買賣中心 OpenAPI":
            url = TPEX_DAILY_URL
        elif "每日收盤行情（不含定價，備援）" in source:
            url = report_url(market, day)
        else:
            return False
        prices = {row["Code"]: row["ClosingPrice"] for row in rows
                  if re.fullmatch(r"[0-9]{4,6}", row["Code"])}
        return save_local({"source": url, "market": market, "day": day, "closes": prices})

    service._cached("heatmap-save:" + market,
                    lambda value: 600 if value == day else 0, lambda: day if save() else None)
