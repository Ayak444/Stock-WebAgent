"""Official-data market insights used by the dashboard.

Network access is deliberately lazy: importing this module never calls an
external service.  The pure aggregation helpers are also kept public enough
to be tested without relying on live market data.
"""

from __future__ import annotations

import json
import math
import re
import statistics
import threading
import time
from collections import defaultdict
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor, wait
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit
from typing import Any, Dict, Iterable, List, Mapping, Sequence

import requests

from daily_quotes import DailyQuotes, read_seed, valid_rows
from news_crawler import NewsCrawler, RSS_SOURCES


TDCC_DISTRIBUTION_URL = "https://openapi.tdcc.com.tw/v1/opendata/1-5"
TWSE_MI_INDEX_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX?type=ALLBUT0999&response=json"
TWSE_DAILY_URL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TWSE_COMPANY_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap03_L"
TPEX_COMPANY_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap03_O"
TPEX_OTC_URL = "https://www.tpex.org.tw/www/zh-tw/afterTrading/otc?type=EW&date={}&response=json"
TPEX_DAILY_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_quotes"
TWSE_DIVIDEND_URL = "https://openapi.twse.com.tw/v1/exchangeReport/TWT48U_ALL"
TWSE_HOLIDAY_URL = "https://openapi.twse.com.tw/v1/holidaySchedule/holidaySchedule"

REQUEST_HEADERS = {
    "Accept": "application/json",
    "User-Agent": "Stock-WebAgent/4.1 (+market-insights)",
}

SNAPSHOT_DEADLINE_SECONDS = 12.0
SOURCE_TIMEOUT_SECONDS = 7
RSS_TIMEOUT_SECONDS = 4
SNAPSHOT_EXECUTOR = ThreadPoolExecutor(
    max_workers=8,
    thread_name_prefix="market-insight",
)

# TWSE industry codes used by the listed-company profile dataset.
INDUSTRY_NAMES = {
    "01": "水泥工業", "02": "食品工業", "03": "塑膠工業", "04": "紡織纖維",
    "05": "電機機械", "06": "電器電纜", "07": "化學生技醫療", "08": "玻璃陶瓷",
    "09": "造紙工業", "10": "鋼鐵工業", "11": "橡膠工業", "12": "汽車工業",
    "14": "建材營造", "15": "航運業", "16": "觀光餐旅", "17": "金融保險",
    "18": "貿易百貨", "19": "綜合企業", "20": "其他", "21": "化學工業",
    "22": "生技醫療業", "23": "油電燃氣業", "24": "半導體業",
    "25": "電腦及週邊設備業", "26": "光電業", "27": "通信網路業",
    "28": "電子零組件業", "29": "電子通路業", "30": "資訊服務業",
    "31": "其他電子業", "32": "文化創意業", "33": "農業科技業",
    "34": "電子商務", "35": "綠能環保", "36": "數位雲端",
    "37": "運動休閒", "38": "居家生活", "80": "管理股票",
}

# TDCC levels: 12-15 are 400,001 shares and above; 17 is the total row.
HOLDER_GROUPS = (
    ("未滿 1 張", frozenset({1})),
    ("1–10 張", frozenset({2, 3})),
    ("10–100 張", frozenset(range(4, 10))),
    ("100–400 張", frozenset({10, 11})),
    ("400 張以上", frozenset({12, 13, 14, 15})),
)

# These short names are common words or global brands in financial news.  A
# numeric ticker is required for them so, for example, Samsung Electronics is
# not counted as Taiwan-listed San Shing Fastech (5007).
AMBIGUOUS_STOCK_NAMES = {
    "三星", "世界", "材料", "統一", "聯合", "中華", "台灣", "國際",
    "大成", "大同", "巨大", "環球", "東方", "第一", "全國",
    "時報", "全台", "國眾", "信義", "新建", "互動", "全新", "全域", "幸福", "數字",
    "新興", "大量", "光環", "創意", "安心", "南港", "國產", "宏觀", "地球", "冠軍",
}

# Keep real company mentions even when the short form is a place or common word.
NEWS_COMPANY_NAMES = {
    "全台": "全台晶像", "國眾": "國眾電腦", "信義": "信義房屋", "新建": "新亞建設",
    "互動": "互動國際", "全新": "全新光電", "數字": "數字科技", "安心": "安心食品",
    "南港": "南港輪胎", "創意": "創意電子", "國產": "國產建材",
}

# Quantities and dates can coincide with a security code (e.g. 1236 points).
# Stock compounds such as 股價 and 股息 are not share quantity units.
# Keep patterns compiled outside the per-article/profile loop.
NEWS_QUANTITY_AFTER = re.compile(
    r"^\s*(?:\.\d|,\d{3}(?!\d)|[-/]\d{1,2}(?!\d)|:\d{2}(?!\d)|點|年|月|日|元|美元|美金|港幣|人民幣|"
    r"萬|億|兆|張|股(?![價票利息東權本])|倍|人|件|家|戶|噸|公斤|公里|%|％)"
)
NEWS_CURRENCY_BEFORE = re.compile(r"(?:[$＄]|新台幣|台幣|美元|美金|港幣|人民幣)\s*$")
NEWS_DECIMAL_BEFORE = re.compile(r"\d\.$")
NEWS_EXPLICIT_SUFFIX = re.compile(r"^\.TW(?:O)?(?![A-Z0-9])", re.IGNORECASE)
NEWS_TAINAN_COMPANY = re.compile(r"台南\s*(?:企業|股價|股票|股利|財報|法說|董事會|營收)")
NEWS_TIMES_COMPANY = re.compile(r"(?<!工商)時報\s*(?:文化|出版|公司|董事|營收|獲利|股價|股票)")


def _news_code_mention(text: str, pattern: re.Pattern) -> bool:
    """Accept any non-quantity occurrence, including an explicit TW suffix."""
    for match in pattern.finditer(text):
        following = text[match.end():]
        if NEWS_EXPLICIT_SUFFIX.match(following):
            return True
        if NEWS_QUANTITY_AFTER.match(following):
            continue
        if NEWS_CURRENCY_BEFORE.search(text[max(0, match.start() - 12):match.start()]):
            continue
        if NEWS_DECIMAL_BEFORE.search(text[max(0, match.start() - 2):match.start()]):
            continue
        return True
    return False

SECTION_METADATA = {
    "identity": {
        "source": "臺灣證券交易所、證券櫃檯買賣中心公司基本資料與每日行情",
        "methodology": "依證券代號比對公司基本資料；無公司資料的商品以每日行情名稱補足",
    },
    "price": {
        "source": "臺灣證券交易所、證券櫃檯買賣中心每日行情",
        "methodology": "單日漲跌幅 = 漲跌價差 ÷（收盤價 − 漲跌價差）× 100%",
    },
    "industry_context": {
        "source": "臺灣證券交易所、證券櫃檯買賣中心每日行情",
        "methodology": "普通股依官方產業別分組，以有效成分股單日漲跌幅等權計算",
    },
    "ownership": {
        "source": "臺灣集中保管結算所（TDCC）集保戶股權分散表",
        "methodology": "大戶採持股分級 12–15、小額持股採 1–3，分級 17 作總計",
    },
    "news_attention": {
        "source": "近期財經 RSS",
        "methodology": "統計最近 72 小時個股提及；每篇至多一次，並列出跨來源數",
    },
}


def normalize_taiwan_ticker(value: Any) -> tuple[str, str]:
    """Validate a Taiwan ticker and return its code plus optional suffix."""
    raw = str(value or "").strip().upper()
    match = re.fullmatch(r"([0-9A-Z]{4,10})(?:\.(TW|TWO))?", raw)
    if not match:
        raise ValueError("請輸入有效的台股代號，例如 2330、2330.TW 或 6488.TWO")
    return match.group(1), match.group(2) or ""


def _number(value: Any, default: float = 0.0) -> float:
    try:
        number = float(str(value).replace(",", "").strip())
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _clean_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Remove BOMs occasionally included in the first TDCC field name."""
    return {str(key).lstrip("\ufeff"): value for key, value in row.items()}


def _display_date(value: Any) -> str:
    raw = str(value or "").strip()
    if re.fullmatch(r"\d{7}", raw):  # TWSE Republic of China year (YYYMMDD)
        return f"{int(raw[:3]) + 1911:04d}-{raw[3:5]}-{raw[5:7]}"
    if re.fullmatch(r"\d{8}", raw):
        return f"{int(raw[:4]):04d}-{raw[4:6]}-{raw[6:8]}"
    if re.fullmatch(r"\d{2,3}/\d{2}/\d{2}", raw):
        year, month, day = raw.split("/")
        return f"{int(year) + 1911:04d}-{month}-{day}"
    return raw


def _quote_date(raw: Any) -> str:
    day = _display_date(raw)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
        raise ValueError("invalid quote date")
    if date.fromisoformat(day) > datetime.now(timezone(timedelta(hours=8))).date():
        raise ValueError("future quote date")
    return day


def _quote_rows(rows, source):
    """Normalize both OpenAPI tables and reject empty or mixed-session data."""
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        code = str(row.get("Code") or row.get("SecuritiesCompanyCode") or "").strip()
        close = _number(row.get("ClosingPrice") or row.get("Close"))
        change = _number(row.get("Change"), math.nan)
        if not code or close <= 0:
            continue
        if not math.isfinite(change) or close <= change:
            # A distribution day can still identify a security (notably ETFs).
            # None makes the snapshot price unavailable and skips this move in rankings.
            change = None
        day = _quote_date(row.get("Date"))
        if (result and day != result[0]["Date"]) or code in seen:
            raise ValueError("ambiguous market quotes")
        seen.add(code)
        result.append({"Date": day, "Code": code, "Name": row.get("Name") or row.get("CompanyName"),
                       "ClosingPrice": close, "Change": change, "source": source})
        for key, raw in (("Volume", row.get("TradeVolume", row.get("TradingShares"))),
                         ("Turnover", row.get("TradeValue", row.get("TransactionAmount"))),
                         ("Shares", row.get("Capitals"))):
            value = _number(raw, -1)
            if value >= 0 and value == int(value):
                result[-1][key] = int(value)
    if not any(row["Change"] is not None for row in result):
        raise ValueError("no usable market quotes")
    return result


def parse_twse_mi_index(payload):
    """Read signed changes from the stock table, not the index summary."""
    if not isinstance(payload, dict) or payload.get("stat") != "OK":
        raise ValueError("unavailable TWSE report")
    day = _quote_date(payload.get("date"))
    required = ("證券代號", "證券名稱", "收盤價", "漲跌(+/-)", "漲跌價差")
    tables = payload.get("tables")
    if not isinstance(tables, list):
        raise ValueError("missing TWSE tables")
    matches = [table for table in tables if isinstance(table, dict)
               and isinstance(table.get("fields"), list)
               and all(table["fields"].count(key) == 1 for key in required)]
    if len(matches) != 1 or not isinstance(matches[0].get("data"), list):
        raise ValueError("ambiguous TWSE stock table")
    table = matches[0]
    title = re.search(r"(\d{3,4})年(\d{1,2})月(\d{1,2})日", str(table.get("title", "")))
    if title:
        year, month, number = map(int, title.groups())
        if date(year + 1911 if year < 1911 else year, month, number).isoformat() != day:
            raise ValueError("TWSE table date mismatch")

    fields = table["fields"]
    indices = [fields.index(key) for key in required]
    rows = []
    for values in table["data"]:
        if not isinstance(values, list) or len(values) != len(fields):
            continue
        code, name, close, raw_sign, magnitude = (values[i] for i in indices)
        # MI_INDEX separates the absolute change from its HTML-formatted sign.
        sign = re.sub(r"</?p(?:\s[^>]*)?>", "", str(raw_sign)).strip()
        change = _number(magnitude, math.nan)
        if change < 0 or not (sign in ("+", "-") or (not sign and change == 0)):
            change = math.nan  # X, ex-dividend or missing direction
        rows.append({"Date": day, "Code": code, "Name": name, "ClosingPrice": close,
                     "Change": -change if sign == "-" else change,
                     "TradeVolume": values[fields.index("成交股數")] if "成交股數" in fields else None,
                     "TradeValue": values[fields.index("成交金額")] if "成交金額" in fields else None})
    return _quote_rows(rows, "臺灣證券交易所 MI_INDEX")


def parse_tpex_otc(payload, day):
    """TPEx's dated ex-warrant report has both Gregorian and ROC session dates."""
    if (not isinstance(payload, dict) or payload.get("stat") != "ok"
            or _quote_date(payload.get("date")) != day or not isinstance(payload.get("tables"), list)):
        raise ValueError("invalid TPEx report")
    tables = [table for table in payload["tables"] if isinstance(table, dict)
              and table.get("title") == "上櫃股票每日收盤行情(不含定價)"]
    if len(tables) != 1 or _quote_date(tables[0].get("date")) != day:
        raise ValueError("wrong TPEx session")
    table = tables[0]
    rows = table.get("data")
    if (not isinstance(rows, list) or not isinstance(table.get("fields"), list)
            or str(table.get("totalCount", len(rows))) != str(len(rows))):
        raise ValueError("incomplete TPEx table")
    fields = [str(field).strip() for field in table["fields"]]
    required = ("代號", "名稱", "收盤", "漲跌")
    if any(fields.count(field) != 1 for field in required):
        raise ValueError("ambiguous TPEx columns")
    indexes = [fields.index(field) for field in required]
    quotes = []
    for row in rows:
        if not isinstance(row, list) or len(row) <= max(indexes):
            continue
        code, name, close, change = (str(row[i]).strip() for i in indexes)
        if not re.fullmatch(r"[0-9]{4,6}[A-Z]?", code) or not name:
            continue
        if not re.fullmatch(r"(?:[+-][0-9,]+(?:[.][0-9]+)?|0(?:[.]0+)?)", change):
            change = None
        quotes.append({"Date": day, "Code": code, "Name": name, "Close": close, "Change": change})
        for field, key in (("成交股數", "TradingShares"), ("成交金額(元)", "TransactionAmount"),
                           ("發行股數", "Capitals")):
            if field in fields and fields.index(field) < len(row):
                quotes[-1][key] = row[fields.index(field)]
    return _quote_rows(quotes, "證券櫃檯買賣中心 每日收盤行情（不含定價，備援）")


def _market_source(rows):
    return "、".join(dict.fromkeys(row["source"] for row in rows if row.get("source"))) or "每日行情"


def same_date_market_rows(datasets, target_date=None):
    """Select a single observed trading date and report excluded markets."""
    dated = [(name, rows, max((_display_date(r.get("Date")) for r in rows), default=""))
             for name, rows in datasets]
    as_of = target_date or max((date for _, _, date in dated), default="")
    selected, included, excluded = [], [], []
    for name, rows, date in dated:
        matching = [r for r in rows if _display_date(r.get("Date")) == as_of]
        if matching:
            selected.extend(matching)
            included.append(name)
        else:
            excluded.append(name)
    return selected, {"as_of": as_of, "included_markets": included,
                      "excluded_markets": excluded, "market_dates": {n: d for n, _, d in dated}}


def _news_link_key(link):
    try:
        parts = urlsplit(link)
        query = [(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                 if not key.lower().startswith("utm_") and key.lower() not in {"fbclid", "gclid"}]
        return parts._replace(query=urlencode(query), fragment="").geturl()
    except ValueError:
        return link


def _news_publisher(source):
    name = str(source or "").removesuffix("（Google 新聞彙整）").strip()
    return {"Yahoo股市": "Yahoo 財經", "自由財經": "自由時報財經"}.get(name, name)


def recent_unique_news(items, now_ts=None):
    now_ts = datetime.now(timezone.utc).timestamp() if now_ts is None else now_ts
    seen, result = set(), []
    for item in sorted(items, key=lambda x: _number(x.get("published_ts")), reverse=True):
        ts = _number(item.get("published_ts"))
        title = str(item.get("title", "")).strip()
        link = _news_link_key(str(item.get("link", "")).strip())
        publisher = str(item.get("source") or "").removesuffix("（Google 新聞彙整）").strip()
        if publisher:
            title = title.removesuffix(" - " + publisher).strip()
        key = re.sub(r"\s+", "", title).casefold()
        if not title or not ts or not 0 <= now_ts - ts <= 72 * 3600 or key in seen:
            continue
        if link and link in seen:
            continue
        seen.add(key)
        if link:
            seen.add(link)
        result.append(dict(item))
    return result


def upcoming_calendar(dividends, holidays, now=None, limit=20):
    today = (now or datetime.now(timezone(timedelta(hours=8)))).astimezone(
        timezone(timedelta(hours=8))).date()
    end = today + timedelta(days=60)
    events, seen = [], set()
    for kind, rows, source in (("除權息", dividends, TWSE_DIVIDEND_URL),
                               ("市場休市", holidays, TWSE_HOLIDAY_URL)):
        for row in rows:
            raw = _display_date(row.get("Date"))
            try:
                date = datetime.strptime(raw, "%Y-%m-%d").date()
            except ValueError:
                continue
            if not today <= date <= end:
                continue
            title = (f"{row.get('Code', '')} {row.get('Name', '')} {row.get('Exdividend', '')}"
                     if kind == "除權息" else str(row.get("Name") or row.get("Description") or "休市"))
            if kind == "市場休市" and any(token in title for token in ("開始交易", "最後交易", "恢復交易")):
                continue
            key = (raw, title)
            if key in seen:
                continue
            seen.add(key)
            events.append({"date": raw, "title": title.strip(), "kind": kind, "source_url": source})
    return sorted(events, key=lambda x: (x["date"], x["title"]))[:limit]


def aggregate_holder_rows(rows: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """Aggregate the latest TDCC distribution rows for every security."""
    securities: Dict[str, Dict[str, Any]] = {}
    for raw_row in rows:
        row = _clean_row(raw_row)
        code = str(row.get("證券代號", "")).strip()
        if not code:
            continue
        try:
            level = int(str(row.get("持股分級", "")).strip())
        except ValueError:
            continue
        item = securities.setdefault(code, {
            "ticker": code,
            "data_date": _display_date(row.get("資料日期")),
            "levels": {},
        })
        item["data_date"] = max(item["data_date"], _display_date(row.get("資料日期")))
        item["levels"][level] = {
            "accounts": int(_number(row.get("人數"))),
            "shares": int(_number(row.get("股數"))),
            "ratio": round(_number(row.get("占集保庫存數比例%")), 4),
        }

    result: Dict[str, Dict[str, Any]] = {}
    for code, item in securities.items():
        levels = item["levels"]
        total = levels.get(17, {"accounts": 0, "shares": 0, "ratio": 0.0})
        breakdown = []
        for label, group_levels in HOLDER_GROUPS:
            selected = [levels[level] for level in group_levels if level in levels]
            breakdown.append({
                "label": label,
                "accounts": sum(row["accounts"] for row in selected),
                "shares": sum(row["shares"] for row in selected),
                "ratio": round(sum(row["ratio"] for row in selected), 2),
            })
        large = breakdown[-1]
        small = breakdown[0]["ratio"] + breakdown[1]["ratio"]
        result[code] = {
            "ticker": code,
            "data_date": item["data_date"],
            "large_holder_threshold": "400 張以上（400,001 股以上）",
            "large_holder_ratio": large["ratio"],
            "large_holder_accounts": large["accounts"],
            "small_holder_ratio": round(small, 2),
            "total_accounts": total["accounts"],
            "total_shares": total["shares"],
            "breakdown": breakdown,
            "source": "臺灣集中保管結算所（TDCC）集保戶股權分散表",
        }
    return result


def aggregate_industry_performance(
    daily_rows: Iterable[Mapping[str, Any]],
    company_rows: Iterable[Mapping[str, Any]],
    *,
    limit: int = 10,
    minimum_companies: int = 3,
) -> List[Dict[str, Any]]:
    """Compute equal-weight industry returns from official listed-stock rows."""
    companies = {}
    for row in company_rows:
        code = str(row.get("公司代號", "")).strip()
        industry_code = str(row.get("產業別", "")).strip()
        if code and industry_code:
            companies[code] = {
                "name": str(row.get("公司簡稱", "")).strip(),
                "industry_code": industry_code.zfill(2),
            }
    grouped: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    daily_rows = list(daily_rows)
    latest_date = max((_display_date(row.get("Date")) for row in daily_rows), default="")
    for row in daily_rows:
        if _display_date(row.get("Date")) != latest_date:
            continue
        code = str(row.get("Code", "")).strip()
        profile = companies.get(code)
        if not profile:
            continue  # Excludes ETFs, warrants and non-common listed products.
        close = _number(row.get("ClosingPrice"), math.nan)
        change = _number(row.get("Change"), math.nan)
        previous = close - change
        if not math.isfinite(close) or not math.isfinite(change) or previous <= 0:
            continue
        pct = change / previous * 100
        if not math.isfinite(pct) or abs(pct) > 30:
            continue
        grouped[profile["industry_code"]].append({
            "ticker": code,
            "name": profile["name"],
            "pct_change": pct,
        })

    result = []
    for industry_code, stocks in grouped.items():
        if len(stocks) < minimum_companies:
            continue
        changes = [stock["pct_change"] for stock in stocks]
        leaders = sorted(stocks, key=lambda stock: stock["pct_change"], reverse=True)[:3]
        result.append({
            "industry_code": industry_code,
            "industry": INDUSTRY_NAMES.get(industry_code, f"產業 {industry_code}"),
            "average_change": round(statistics.fmean(changes), 2),
            "median_change": round(statistics.median(changes), 2),
            "advancers": sum(change > 0 for change in changes),
            "decliners": sum(change < 0 for change in changes),
            "company_count": len(stocks),
            "leaders": [
                {**stock, "pct_change": round(stock["pct_change"], 2)}
                for stock in leaders
            ],
        })
    result.sort(key=lambda row: (row["average_change"], row["median_change"]), reverse=True)
    return result[:limit]


def normalize_tpex_companies(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Convert TPEx English field names to the MOPS/TWSE company schema."""
    return [
        {
            "公司代號": row.get("公司代號") or row.get("SecuritiesCompanyCode", ""),
            "公司簡稱": row.get("公司簡稱") or row.get("CompanyAbbreviation", ""),
            "公司名稱": row.get("公司名稱") or row.get("CompanyName", ""),
            "產業別": row.get("產業別") or row.get("SecuritiesIndustryCode", ""),
            **({"IssueShares": row["IssueShares"], "出表日期": row.get("Date")} if row.get("IssueShares") else {}),
        }
        for row in rows
    ]


def _name_mention(text, name, longer_names=()):
    if not name:
        return False
    if name in NEWS_COMPANY_NAMES and NEWS_COMPANY_NAMES[name] in text:
        return True
    if name not in text:
        return False
    if name == "時報":
        return bool(NEWS_TIMES_COMPANY.search(text))
    if name == "台南":
        return bool(NEWS_TAINAN_COMPANY.search(text))
    if name in AMBIGUOUS_STOCK_NAMES:
        return False
    # Remove longer names first. A later standalone occurrence still counts.
    if name == "聯發":
        text = text.replace("聯發科", "")
    for longer in longer_names:
        text = text.replace(longer, "")
    return name in text


def _longer_names(names):
    names = set(names)
    overlaps = defaultdict(set)
    for name in names:
        for start in range(len(name)):
            for end in range(start + 2, len(name) + 1):
                short = name[start:end]
                if short != name and short in names:
                    overlaps[short].add(name)
    return {short: sorted(matches, key=len, reverse=True) for short, matches in overlaps.items()}


def rank_trending_stocks(
    news_items: Sequence[Mapping[str, Any]],
    company_rows: Iterable[Mapping[str, Any]],
    *,
    limit: int = 5,
    now_ts: float | None = None,
) -> List[Dict[str, Any]]:
    """Rank stocks by unique recent news mentions with recency/source boosts."""
    now_ts = now_ts or datetime.now(timezone.utc).timestamp()
    profiles = []
    for row in company_rows:
        code = str(row.get("公司代號", "")).strip()
        name = str(row.get("公司簡稱", "")).strip()
        if re.fullmatch(r"\d{4,6}", code) and len(name) >= 2:
            profiles.append((code, name))

    # Most articles mention only a few issuers. Compile boundary checks on
    # first use and reuse those patterns only within this ranking pass.
    longer_names = _longer_names(name for _, name in profiles)
    code_patterns = {}
    stats: Dict[str, Dict[str, Any]] = {}
    for article in recent_unique_news(news_items, now_ts):
        title = str(article.get("title", "")).strip()
        summary = str(article.get("summary", "")).strip()
        text = f"{title} {summary}"
        if not text.strip():
            continue
        mentioned = []
        for code, name in profiles:
            code_match = False
            if code in text:
                if code not in code_patterns:
                    code_patterns[code] = re.compile(rf"(?<!\d){re.escape(code)}(?!\d)")
                code_match = _news_code_mention(text, code_patterns[code])
            name_match = _name_mention(text, name, longer_names.get(name, ()))
            if code_match or name_match:
                mentioned.append((code, name))
        for code, name in set(mentioned):
            item = stats.setdefault(code, {
                "ticker": code,
                "name": name,
                "mention_count": 0,
                "weighted_score": 0.0,
                "sources": set(),
                "latest_headline": "",
                "latest_link": "",
                "latest_ts": 0.0,
            })
            published_ts = _number(article.get("published_ts"))
            age_hours = max(0.0, (now_ts - published_ts) / 3600) if published_ts else 72.0
            recency_boost = max(0.0, 1.0 - age_hours / 72.0)
            item["mention_count"] += 1
            item["weighted_score"] += 1.0 + recency_boost
            source = _news_publisher(article.get("source"))
            if source:
                item["sources"].add(source)
            if published_ts >= item["latest_ts"]:
                item["latest_ts"] = published_ts
                item["latest_headline"] = title
                item["latest_link"] = str(article.get("link", "")).strip()

    ranked = []
    for item in stats.values():
        source_count = len(item["sources"])
        item["weighted_score"] += max(0, source_count - 1) * 0.5
        ranked.append({
            "ticker": item["ticker"],
            "name": item["name"],
            "mention_count": item["mention_count"],
            "source_count": source_count,
            "sources": sorted(item["sources"]),
            "heat_score": round(item["weighted_score"], 2),
            "latest_headline": item["latest_headline"],
            "latest_link": item["latest_link"],
        })
    ranked.sort(
        key=lambda row: (row["heat_score"], row["mention_count"], row["source_count"]),
        reverse=True,
    )
    return ranked[:limit]


def calculate_price_change(close_value: Any, change_value: Any) -> Dict[str, float] | None:
    """Return a validated close/change snapshot using the official change formula."""
    close = _number(close_value, math.nan)
    change = _number(change_value, math.nan)
    previous_close = close - change
    if (
        not math.isfinite(close)
        or not math.isfinite(change)
        or not math.isfinite(previous_close)
        or close < 0
        or previous_close <= 0
    ):
        return None
    percentage = change / previous_close * 100
    if not math.isfinite(percentage):
        return None
    return {
        "close": round(close, 4),
        "change": round(change, 4),
        "previous_close": round(previous_close, 4),
        "change_percent": round(percentage, 2),
    }


def analyze_stock_news_attention(
    news_items: Sequence[Mapping[str, Any]],
    ticker: str,
    name: str = "",
    *,
    longer_names=(),
    now_ts: float | None = None,
) -> Dict[str, Any]:
    """Summarize one stock's unique article mentions from the last 72 hours."""
    now_ts = now_ts or datetime.now(timezone.utc).timestamp()
    code_pattern = re.compile(rf"(?<!\d){re.escape(ticker)}(?!\d)")
    articles = []
    for article in recent_unique_news(news_items, now_ts):
        published_ts = _number(article.get("published_ts"), math.nan)
        if not math.isfinite(published_ts):
            continue
        age_hours = max(0.0, (now_ts - published_ts) / 3600)
        if age_hours > 72:
            continue
        title = str(article.get("title", "")).strip()
        summary = str(article.get("summary", "")).strip()
        text = f"{title} {summary}"
        ticker_match = _news_code_mention(text, code_pattern)
        name_match = _name_mention(text, name, longer_names)
        if not ticker_match and not name_match:
            continue
        articles.append({
            "title": title,
            "link": str(article.get("link", "")).strip(),
            "source": str(article.get("source", "")).strip(),
            "published": str(article.get("published", "")).strip(),
            "published_ts": published_ts,
        })

    articles.sort(key=lambda item: item["published_ts"], reverse=True)
    sources = sorted({_news_publisher(item["source"]) for item in articles if item["source"]})
    return {
        "mention_count": len(articles),
        "source_count": len(sources),
        "cross_source": len(sources) > 1,
        "sources": sources,
        "articles": articles[:5],
    }


def _unavailable_section(section: str, code: str) -> Dict[str, Any]:
    metadata = SECTION_METADATA[section]
    return {
        "available": False,
        "as_of": "",
        "source": metadata["source"],
        "methodology": metadata["methodology"],
        "code": code,
    }


def _available_section(section: str, as_of: str, **values: Any) -> Dict[str, Any]:
    metadata = SECTION_METADATA[section]
    return {
        "available": True,
        "as_of": as_of,
        "source": metadata["source"],
        "methodology": metadata["methodology"],
        **values,
    }


class _CacheFlight:
    def __init__(self) -> None:
        self.event = threading.Event()
        self.error: BaseException | None = None


def _consume_future_exception(future: Future) -> None:
    """Prevent late bounded loader failures from becoming unobserved errors."""
    try:
        future.exception()
    except CancelledError:
        pass


class MarketInsightsService:
    """Small TTL-cached facade around the three insight calculations."""

    def __init__(self, names_seed=None, *, quote_cache=None) -> None:
        self.quote_cache = quote_cache
        self._names = None
        self._industry_seed = {}
        self._shares_seed = {}
        self._share_dates = {}
        self._seed_date = None
        self._names_refreshing = False
        self._names_due = 0.0
        if names_seed:
            markets = names_seed["markets"]
            if names_seed.get("industries"):
                try:
                    self._seed_date = _quote_date(names_seed.get("captured_on"))
                except ValueError:
                    # A clock skew or invalid date must not prevent app startup.
                    self._seed_date = None
            if self._seed_date:
                for market, entries in names_seed.get("shares", {}).items():
                    try:
                        stamp = _quote_date(names_seed.get("share_dates", {}).get(market))
                    except ValueError:
                        continue
                    self._share_dates[market] = stamp
                    self._shares_seed[market] = {
                        code: count for code, count in entries.items()
                        if code in markets.get(market, {}) and type(count) is int and count > 0
                    }
                self._industry_seed = {
                    market: {
                        code: (markets[market][code], industry)
                        for code, industry in codes.items()
                        if re.fullmatch(r"[0-9]{4,6}", code)
                        and code in markets.get(market, {})
                        and code not in markets.get("上市" if market == "上櫃" else "上櫃", {})
                        and industry in (*INDUSTRY_NAMES, "91")
                    }
                    for market, codes in names_seed["industries"].items()
                    if market in ("上市", "上櫃")
                }
            names = {code: name for entries in markets.values() for code, name in entries.items()}
            self._names = {
                "status": "success", "data": names,
                "coverage": {"included_markets": list(markets), "excluded_markets": [],
                             "counts": {m: len(items) for m, items in markets.items()}},
                "source": "official_snapshot", "captured_on": names_seed.get("captured_on"),
            }
        self._cache: Dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self._flights: Dict[str, _CacheFlight] = {}

    def _cached(self, key: str, ttl, loader):
        while True:
            now = time.monotonic()
            with self._lock:
                cached = self._cache.get(key)
                if cached:
                    lifetime = ttl(cached[1]) if callable(ttl) else ttl
                    if now - cached[0] < lifetime:
                        return cached[1]
                flight = self._flights.get(key)
                if flight is None:
                    flight = _CacheFlight()
                    self._flights[key] = flight
                    is_loader = True
                else:
                    is_loader = False

            if is_loader:
                break
            if not flight.event.wait(SNAPSHOT_DEADLINE_SECONDS):
                raise TimeoutError("insight shared source deadline")
            if flight.error is not None:
                raise flight.error

        try:
            value = loader()
        except BaseException as exc:
            with self._lock:
                self._flights.pop(key, None)
                flight.error = exc
                flight.event.set()
            raise
        with self._lock:
            self._cache[key] = (time.monotonic(), value)
            self._flights.pop(key, None)
            flight.event.set()
        return value

    def _fetch_json(self, url: str, timeout: int = SOURCE_TIMEOUT_SECONDS):
        with requests.Session() as session:
            session.headers.update(REQUEST_HEADERS)
            response = session.get(url, timeout=(3, timeout))
            response.raise_for_status()
            return response.json()

    def _json(self, url: str, timeout: int = SOURCE_TIMEOUT_SECONDS) -> List[Dict[str, Any]]:
        payload = self._fetch_json(url, timeout)
        if not isinstance(payload, list):
            raise ValueError(f"Unexpected response from {url}")
        return payload

    def _profiles(self, url):
        rows = [row for row in self._json(url) if isinstance(row, dict)]
        if url == TPEX_COMPANY_URL:
            rows = normalize_tpex_companies(rows)
        profiles = {}
        for row in rows:
            code = str(row.get("公司代號") or "").strip()
            name = str(row.get("公司簡稱") or "").strip() or str(row.get("公司名稱") or "").strip()
            if re.fullmatch(r"[0-9]{4,6}", code) and name:
                profiles.setdefault(code, {**row, "公司代號": code, "公司簡稱": name})
        if not profiles:
            raise ValueError("empty company profile list")
        # Without a classification fallback, never cache a truncated profile list.
        # Seeded markets can keep valid live rows briefly for the ranking overlay.
        if self._names is not None:
            market = "上櫃" if url == TPEX_COMPANY_URL else "上市"
            expected = self._names["coverage"]["counts"].get(market, 0)
            if len(profiles) < expected * 0.9 and not self._industry_seed.get(market):
                raise ValueError("truncated company profile list")
        return list(profiles.values())

    def _profile_ttl(self, market, rows):
        seed = self._industry_seed.get(market)
        if seed and (len(rows) < len(seed) * 0.9 or any(
            not str(row.get("產業別") or "").strip() for row in rows
        )):
            return 60
        return 6 * 3600

    def _listed_companies(self) -> List[Dict[str, Any]]:
        return self._cached("listed_companies", lambda rows: self._profile_ttl("上市", rows),
                            lambda: self._profiles(TWSE_COMPANY_URL))

    def _tpex_companies(self) -> List[Dict[str, Any]]:
        rows = self._cached("tpex_companies", lambda rows: self._profile_ttl("上櫃", rows),
                            lambda: self._profiles(TPEX_COMPANY_URL))
        if rows and "公司代號" not in rows[0]:
            return normalize_tpex_companies(rows)
        return rows

    def stock_names(self):
        # The name response never exposes the separate industry mappings.
        # The first response does not depend on either remote service.
        if self._names is None:
            return self._load_stock_names()
        with self._lock:
            current = self._names
            if not self._names_refreshing and time.monotonic() >= self._names_due:
                self._names_refreshing = True
                try:
                    threading.Thread(target=self._refresh_names, daemon=True, name="stock-names").start()
                except RuntimeError:  # Resource exhaustion must not disable the snapshot.
                    self._names_refreshing = False
                    self._names_due = time.monotonic() + 60
            return current

    def _refresh_names(self):
        delay = 60
        try:
            result = self._load_stock_names()
            if result["coverage"]["excluded_markets"]:
                return
            # Reject truncated but otherwise successful lists.
            counts = result["coverage"]["counts"]
            if any(counts.get(m, 0) < n * 0.9 for m, n in self._names["coverage"]["counts"].items()):
                return
            result["source"] = "official_profiles"
            result["captured_on"] = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
            with self._lock:
                self._names = result
            delay = 6 * 3600
        finally:
            with self._lock:
                self._names_due = time.monotonic() + delay
                self._names_refreshing = False

    def _load_stock_names(self):
        profiles = self._parallel_resources(
            {"上市": self._listed_companies, "上櫃": self._tpex_companies}, SNAPSHOT_DEADLINE_SECONDS
        )
        names, counts = {}, {}
        for market, (_, rows, _) in profiles.items():
            before = len(names)
            for row in rows or []:
                names.setdefault(row["公司代號"], row["公司簡稱"])
            counts[market] = len(names) - before
        return {
            "status": "success" if names else "unavailable",
            "data": names,
            "coverage": {
                "included_markets": [key for key, count in counts.items() if count],
                "excluded_markets": [key for key, count in counts.items() if not count],
                "counts": counts,
            },
        }

    def _twse_daily(self) -> List[Dict[str, Any]]:
        def load():
            try:
                return parse_twse_mi_index(self._fetch_json(TWSE_MI_INDEX_URL, timeout=3))
            except (requests.RequestException, ValueError):
                return _quote_rows(self._json(TWSE_DAILY_URL, timeout=3),
                                   "臺灣證券交易所 OpenAPI STOCK_DAY_ALL（備援）")

        # Retry the primary promptly when the bulk OpenAPI file may still lag.
        return self._cached("twse_daily", lambda rows: 60 if "備援" in rows[0]["source"] else 600, load)

    def _tpex_daily(self) -> List[Dict[str, Any]]:
        source = "證券櫃檯買賣中心 OpenAPI"

        def load():
            try:
                return _quote_rows(self._json(TPEX_DAILY_URL, timeout=3), source)
            except (requests.RequestException, ValueError):
                return []

        def lifetime(rows):
            today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
            return 600 if rows and _display_date(rows[0].get("Date")) == today else 60

        rows = self._cached("tpex_daily", lifetime, load)
        if not rows:
            raise ValueError("TPEx daily quotes unavailable")
        # Older cache entries contain the original TPEx English fields.
        return rows if rows and rows[0].get("source") == source else _quote_rows(rows, source)

    def _tpex_for_session(self, day):
        def load():
            try:
                url = TPEX_OTC_URL.format(_quote_date(day).replace("-", "/"))
                return parse_tpex_otc(self._fetch_json(url, timeout=3), day)
            except (requests.RequestException, ValueError):
                return []

        # A delayed publication is common right after market close.
        key = "tpex_report:" + day
        with self._lock:
            for old in list(self._cache):
                if old.startswith("tpex_report:") and old != key:
                    del self._cache[old]
        return self._cached(key, lambda rows: 600 if rows else 60, load)

    def _holder_distribution(self) -> Dict[str, Dict[str, Any]]:
        return self._cached(
            "tdcc_holder_distribution",
            6 * 3600,
            lambda: aggregate_holder_rows(self.holder_rows()),
        )

    def holder_rows(self) -> List[Dict[str, Any]]:
        """Return cached raw TDCC rows for snapshot and historical alert analysis."""
        return self._cached(
            "tdcc_holder_rows",
            6 * 3600,
            lambda: self._json(TDCC_DISTRIBUTION_URL),
        )

    def _recent_news(self) -> Dict[str, Any]:
        def load():
            items = []
            successful_sources = []
            unavailable_sources = []
            fetched = NewsCrawler.fetch_feeds(
                RSS_SOURCES, 100, timeout=RSS_TIMEOUT_SECONDS, deadline=RSS_TIMEOUT_SECONDS + 4
            )
            for key, source_info in RSS_SOURCES.items():
                source_name = str(source_info.get("name", key))
                rows = recent_unique_news(fetched.get(key, []))
                if rows:
                    items.extend(rows)
                    successful_sources.append(source_name)
                else:
                    unavailable_sources.append(source_name)
            items.sort(key=lambda item: _number(item.get("published_ts")), reverse=True)
            return {
                "items": recent_unique_news(items),
                "successful_sources": successful_sources,
                "unavailable_sources": unavailable_sources,
            }
        bundle = self._cached(
            "recent_news", lambda value: 60 if value["unavailable_sources"] else 600, load
        )
        return {
            "items": [dict(row) for row in bundle["items"]],
            "successful_sources": list(bundle["successful_sources"]),
            "unavailable_sources": list(bundle["unavailable_sources"]),
        }

    def _all_companies(self) -> List[Dict[str, Any]]:
        listed = self._listed_companies()
        try:
            return listed + self._tpex_companies()
        except (requests.RequestException, ValueError):
            return listed

    def major_holders(self, ticker: str) -> Dict[str, Any]:
        code, _ = normalize_taiwan_ticker(ticker)
        dataset = self._holder_distribution()
        if code not in dataset:
            raise LookupError(f"集保資料中找不到 {code}，請確認代號或稍後再試")
        return dataset[code]

    def industry_performance(self, limit: int = 10) -> Dict[str, Any]:
        resources = self._market_resources({
            "listed_companies": self._listed_companies, "tpex_companies": self._tpex_companies,
        }, SNAPSHOT_DEADLINE_SECONDS)
        daily, companies, coverage = self._ranking_inputs(resources)
        tpex_included = len(coverage["included_markets"]) == 2
        rows = aggregate_industry_performance(daily, companies, limit=limit)
        date = _display_date(daily[0].get("Date")) if daily else ""
        return {
            "as_of": date,
            "coverage": coverage,
            "market": "上市櫃普通股" if tpex_included else "、".join(coverage["included_markets"]) + "普通股（部分市場資料暫缺）",
            "ranking_method": "依各產業成分股單日漲跌幅等權平均排序",
            "items": rows,
            "source": self._industry_source(daily, coverage),
        }

    def calendar(self) -> Dict[str, Any]:
        def load():
            loaders = {"除權息": lambda: self._json(TWSE_DIVIDEND_URL),
                       "市場休市": lambda: self._json(TWSE_HOLIDAY_URL)}
            futures = {key: SNAPSHOT_EXECUTOR.submit(loader) for key, loader in loaders.items()}
            wait(futures.values(), timeout=SNAPSHOT_DEADLINE_SECONDS)
            data, unavailable = {}, []
            for key, future in futures.items():
                try:
                    if not future.done():
                        future.cancel()
                        future.add_done_callback(_consume_future_exception)
                        raise TimeoutError
                    data[key] = future.result()
                except Exception:
                    data[key] = []
                    unavailable.append(key)
            return {"items": upcoming_calendar(data["除權息"], data["市場休市"]),
                    "unavailable_sources": unavailable, "timezone": "Asia/Taipei",
                    "source_urls": [TWSE_DIVIDEND_URL, TWSE_HOLIDAY_URL]}
        data = self._cached("calendar", 3600, load)
        today = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        return {**data, "items": [item for item in data["items"] if item["date"] >= today]}

    def _complete_profiles(self, resources):
        """Enrich only this request. Never feed snapshot fields into the live profile cache."""
        for market, key, daily in (("上市", "listed_companies", "twse_daily"),
                                   ("上櫃", "tpex_companies", "tpex_daily")):
            seed = self._industry_seed.get(market)
            if not seed or key not in resources or not resources[daily][0]:
                continue
            rows = resources[key][1] or []
            profiles = {row["公司代號"]: row for row in rows}
            for quote in resources[daily][1]:
                code = quote.get("Code")
                if code not in seed:
                    continue
                live = profiles.get(code, {})
                industry = str(live.get("產業別") or "").strip().zfill(2)
                if industry in INDUSTRY_NAMES or industry == "91":
                    continue
                name, industry = seed[code]
                profiles[code] = {**live, "公司代號": code, "產業別": industry,
                                  "公司簡稱": live.get("公司簡稱") or quote.get("Name") or name,
                                  "_profile_snapshot": self._seed_date}
            if profiles:
                resources[key] = (True, list(profiles.values()), False)

    @staticmethod
    def _industry_source(daily, coverage):
        source = _market_source(daily)
        for market, stamp in coverage.get("profile_snapshots", {}).items():
            source += f"、{market}公司產業快照（{stamp}）"
        return source

    def _ranking_inputs(self, resources, target_date=None):
        datasets, companies, snapshots = [], [], {}

        for name, daily_key, profile_key in (("上市", "twse_daily", "listed_companies"),
                                              ("上櫃", "tpex_daily", "tpex_companies")):
            if resources[profile_key][0]:
                companies.extend(resources[profile_key][1])
            if resources[daily_key][0] and resources[profile_key][0]:
                if self._industry_seed.get(name):
                    classified = {row["公司代號"] for row in resources[profile_key][1]
                                  if row.get("產業別")}
                    if not any(q.get("Code") in classified for q in resources[daily_key][1]):
                        continue
                datasets.append((name, resources[daily_key][1]))
                if any(row.get("_profile_snapshot") for row in resources[profile_key][1]):
                    snapshots[name] = self._seed_date
        daily, coverage = same_date_market_rows(datasets, target_date)
        coverage["profile_snapshots"] = {m: stamp for m, stamp in snapshots.items()
                                         if m in coverage["included_markets"]}
        coverage["excluded_markets"] = [name for name in ("上市", "上櫃")
                                          if name not in coverage["included_markets"]]
        return daily, companies, coverage

    def overview(self):
        resources = self._snapshot_resources(SNAPSHOT_DEADLINE_SECONDS, include_holders=False)
        daily, companies, coverage = self._ranking_inputs(resources)
        news = resources["news"][1] or {}
        industries = {"items": aggregate_industry_performance(daily, companies),
                      "as_of": coverage["as_of"], "coverage": coverage,
                      "market": "、".join(coverage["included_markets"]) or "資料暫缺",
                      "ranking_method": "同一交易日普通股漲跌幅等權平均",
                      "source": self._industry_source(daily, coverage)}
        trending = {"items": rank_trending_stocks(news.get("items", []), companies),
                    "article_count": len(news.get("items", [])),
                    "sources": news.get("successful_sources", []),
                    "unavailable_sources": news.get("unavailable_sources", [v["name"] for v in RSS_SOURCES.values()]),
                    "ranking_method": "最近 72 小時有效新聞去重提及次數與跨來源權重"}
        errors = [key for key, value in (("industries", industries), ("trending", trending))
                  if not value["items"]]
        return {**({"_quote_snapshot": resources["_quote_snapshot"]} if "_quote_snapshot" in resources else {}),
                "status": "partial" if errors or coverage["excluded_markets"] or
                trending["unavailable_sources"] else "success",
                "data": {"industries": industries, "trending": trending}, "unavailable": errors}

    def trending_stocks(self, limit: int = 5) -> Dict[str, Any]:
        news_bundle = self._recent_news()
        news = news_bundle["items"]
        rows = rank_trending_stocks(news, self._all_companies(), limit=limit)
        return {
            "article_count": len(news),
            "ranking_method": "近期財經 RSS 的個股提及次數，並加入 72 小時時間與跨來源權重",
            "items": rows,
            "sources": news_bundle["successful_sources"],
            "unavailable_sources": news_bundle["unavailable_sources"],
        }

    def _snapshot_resources(
        self,
        deadline_seconds: float,
        include_holders: bool = True,
    ) -> Dict[str, tuple[bool, Any, bool]]:
        loaders = {
            "listed_companies": self._listed_companies,
            "tpex_companies": self._tpex_companies,
            "holders": self._holder_distribution,
            "news": self._recent_news,
        }
        if not include_holders:
            del loaders["holders"]
        return self._market_resources(loaders, deadline_seconds)

    def _market_resources(self, loaders, deadline_seconds):
        # Start a dated fallback as soon as both quotes finish, in parallel with
        # slower profile/news calls. Never extend the caller's total deadline.
        deadline = time.monotonic() + deadline_seconds
        if self.quote_cache is not None:
            futures = {k: SNAPSHOT_EXECUTOR.submit(fn) for k, fn in loaders.items()}
            markets, meta = self.quote_cache.snapshot(deadline - time.monotonic())
            result = {"_quote_snapshot": meta}
            for key, market in (("twse_daily", "上市"), ("tpex_daily", "上櫃")):
                rows = markets.get(market)
                result[key] = (bool(rows), rows, not rows and time.monotonic() >= deadline)
        else:
            quotes = {"twse_daily": self._twse_daily, "tpex_daily": self._tpex_daily}
            futures = {k: SNAPSHOT_EXECUTOR.submit(fn) for k, fn in {**quotes, **loaders}.items()}
            result = self._collect({k: futures.pop(k) for k in quotes}, deadline - time.monotonic())
            listed = result["twse_daily"][1] or []
            otc = result["tpex_daily"][1] or []
            if listed and time.monotonic() < deadline:
                day = _display_date(listed[0].get("Date"))
                if day and (not otc or _display_date(otc[0].get("Date")) < day):
                    futures["report"] = SNAPSHOT_EXECUTOR.submit(self._tpex_for_session, day)
        # Wait only briefly for seeded profiles once all other data has arrived.
        # Running loaders can still fill the live cache for the next request.
        profiles = {key: futures.pop(key) for key, market in (
            ("listed_companies", "上市"), ("tpex_companies", "上櫃")
        ) if key in futures and self._industry_seed.get(market)}
        result.update(self._collect(futures, deadline - time.monotonic()))
        if profiles:
            result.update(self._collect(profiles, min(0.15, deadline - time.monotonic())))
        report = result.pop("report", None)
        if report and report[1]:
            result["tpex_daily"] = report
        if profiles:
            self._complete_profiles(result)
        return result

    @staticmethod
    def _parallel_resources(loaders, deadline_seconds):
        futures = {k: SNAPSHOT_EXECUTOR.submit(fn) for k, fn in loaders.items()}
        return MarketInsightsService._collect(futures, deadline_seconds)

    @staticmethod
    def _collect(futures, deadline_seconds):
        wait(futures.values(), timeout=max(0, deadline_seconds))

        resources: Dict[str, tuple[bool, Any, bool]] = {}
        for key, future in futures.items():
            if not future.done():
                future.cancel()
                future.add_done_callback(_consume_future_exception)
                resources[key] = (False, None, True)
                continue
            try:
                resources[key] = (True, future.result(), False)
            except Exception:
                resources[key] = (False, None, False)
        return resources

    def stock_snapshot(
        self,
        ticker: str,
        *,
        deadline_seconds: float = SNAPSHOT_DEADLINE_SECONDS,
    ) -> Dict[str, Any]:
        """Build an explainable, partially available snapshot for one security."""
        code, suffix = normalize_taiwan_ticker(ticker)
        resources = self._snapshot_resources(deadline_seconds)

        def upstream_code(section: str, *resource_keys: str) -> str:
            suffix_name = (
                "upstream_timeout"
                if any(resources[key][2] for key in resource_keys)
                else "upstream_unavailable"
            )
            return f"{section}_{suffix_name}"

        listed_companies = resources["listed_companies"][1] or []
        tpex_companies = resources["tpex_companies"][1] or []
        twse_daily = resources["twse_daily"][1] or []
        tpex_daily = resources["tpex_daily"][1] or []

        listed_profile = next(
            (row for row in listed_companies if str(row.get("公司代號", "")).strip() == code),
            None,
        )
        tpex_profile = next(
            (row for row in tpex_companies if str(row.get("公司代號", "")).strip() == code),
            None,
        )
        listed_price = next(
            (row for row in twse_daily if str(row.get("Code", "")).strip() == code),
            None,
        )
        tpex_price = next(
            (row for row in tpex_daily if str(row.get("Code", "")).strip() == code),
            None,
        )

        if suffix == "TW":
            profile, price_row, market = listed_profile, listed_price, "上市"
            selected_company_keys = ("listed_companies",)
            selected_daily_keys = ("twse_daily",)
            selected_company_ok = resources["listed_companies"][0]
            selected_daily_ok = resources["twse_daily"][0]
        elif suffix == "TWO":
            profile, price_row, market = tpex_profile, tpex_price, "上櫃"
            selected_company_keys = ("tpex_companies",)
            selected_daily_keys = ("tpex_daily",)
            selected_company_ok = resources["tpex_companies"][0]
            selected_daily_ok = resources["tpex_daily"][0]
        elif listed_profile or listed_price:
            profile, price_row, market = listed_profile, listed_price, "上市"
            selected_company_keys = ("listed_companies",)
            selected_daily_keys = ("twse_daily",)
            selected_company_ok = resources["listed_companies"][0]
            selected_daily_ok = resources["twse_daily"][0]
        elif tpex_profile or tpex_price:
            profile, price_row, market = tpex_profile, tpex_price, "上櫃"
            selected_company_keys = ("tpex_companies",)
            selected_daily_keys = ("tpex_daily",)
            selected_company_ok = resources["tpex_companies"][0]
            selected_daily_ok = resources["tpex_daily"][0]
        else:
            profile, price_row, market = None, None, ""
            selected_company_keys = ("listed_companies", "tpex_companies")
            selected_daily_keys = ("twse_daily", "tpex_daily")
            selected_company_ok = (
                resources["listed_companies"][0] and resources["tpex_companies"][0]
            )
            selected_daily_ok = (
                resources["twse_daily"][0] and resources["tpex_daily"][0]
            )

        profile_name = ""
        if profile:
            profile_name = str(
                profile.get("公司簡稱") or profile.get("公司名稱") or ""
            ).strip()
        price_name = str((price_row or {}).get("Name", "")).strip()
        name = profile_name or price_name
        price_date = _display_date((price_row or {}).get("Date"))
        inferred_suffix = "TW" if market == "上市" else "TWO"

        if profile or price_row:
            identity = _available_section(
                "identity",
                price_date,
                ticker=code,
                symbol=f"{code}.{inferred_suffix}",
                name=name,
                market=market,
            )
        else:
            identity_source_complete = selected_company_ok and selected_daily_ok
            identity = _unavailable_section(
                "identity",
                "identity_not_found" if identity_source_complete else upstream_code(
                    "identity",
                    *selected_company_keys,
                    *selected_daily_keys,
                ),
            )

        calculated_price = calculate_price_change(
            (price_row or {}).get("ClosingPrice"),
            (price_row or {}).get("Change"),
        )
        if calculated_price:
            price = _available_section("price", price_date, **calculated_price)
            price["source"] = price_row.get("source") or SECTION_METADATA["price"]["source"]
        else:
            price = _unavailable_section(
                "price",
                "price_not_found" if selected_daily_ok else upstream_code(
                    "price",
                    *selected_daily_keys,
                ),
            )

        industry_code = str((profile or {}).get("產業別", "")).strip()
        if industry_code:
            industry_code = industry_code.zfill(2)
        industry = None
        if not selected_company_ok or not selected_daily_ok:
            industry_context = _unavailable_section(
                "industry_context",
                upstream_code(
                    "industry",
                    *selected_company_keys,
                    *selected_daily_keys,
                ),
            )
        elif not industry_code:
            industry_context = _unavailable_section(
                "industry_context",
                "industry_not_applicable",
            )
        elif not calculated_price:
            industry_context = _unavailable_section(
                "industry_context",
                "industry_comparison_unavailable",
            )
        else:
            combined_daily, combined_companies, coverage = self._ranking_inputs(resources, price_date)
            rankings = aggregate_industry_performance(
                combined_daily,
                combined_companies,
                limit=200,
            )
            industry = next(
                (row for row in rankings if row["industry_code"] == industry_code),
                None,
            )
            if industry:
                rank = rankings.index(industry) + 1
                industry_context = _available_section(
                    "industry_context",
                    price_date,
                    industry_code=industry_code,
                    industry=industry["industry"],
                    rank=rank,
                    total_industries=len(rankings),
                    mean_change=industry["average_change"],
                    median_change=industry["median_change"],
                    advancers=industry["advancers"],
                    company_count=industry["company_count"],
                    stock_minus_industry=round(
                        calculated_price["change_percent"] - industry["average_change"],
                        2,
                    ),
                    coverage=coverage,
                )
                available_markets = []
                if "上市" in coverage["included_markets"] and resources["listed_companies"][0]:
                    available_markets.append("臺灣證券交易所")
                if "上櫃" in coverage["included_markets"] and resources["tpex_companies"][0]:
                    available_markets.append("證券櫃檯買賣中心")
                industry_context["source"] = self._industry_source(combined_daily, coverage)
                industry_context["market_coverage"] = (
                    "上市櫃普通股" if len(available_markets) == 2
                    else "部分市場普通股"
                )
                industry_context["degraded"] = len(available_markets) < 2
            else:
                industry_context = _unavailable_section(
                    "industry_context",
                    "industry_insufficient_sample",
                )

        holders_ok, holder_dataset, _ = resources["holders"]
        holder = (holder_dataset or {}).get(code) if holders_ok else None
        if holder:
            ownership = _available_section(
                "ownership",
                holder.get("data_date", ""),
                **{key: value for key, value in holder.items() if key != "source"},
            )
        else:
            ownership = _unavailable_section(
                "ownership",
                "ownership_not_found" if holders_ok else upstream_code("ownership", "holders"),
            )

        news_ok, news_bundle, _ = resources["news"]
        news_bundle = news_bundle or {}
        successful_news_sources = list(news_bundle.get("successful_sources", []))
        unavailable_news_sources = list(news_bundle.get("unavailable_sources", []))
        if news_ok and successful_news_sources:
            news_items = list(news_bundle.get("items", []))
            longer = {str(row.get("公司簡稱") or "") for row in listed_companies + tpex_companies}
            overlaps = sorted((other for other in longer if name and name != other and name in other),
                              key=len, reverse=True)
            attention = analyze_stock_news_attention(news_items, code, name, longer_names=overlaps)
            newest_ts = max(
                (_number(item.get("published_ts")) for item in news_items),
                default=0,
            )
            news_as_of = (
                datetime.fromtimestamp(newest_ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if newest_ts else ""
            )
            news_attention = _available_section(
                "news_attention",
                news_as_of,
                **attention,
                article_count=len(news_items),
                available_sources=successful_news_sources,
                unavailable_sources=unavailable_news_sources,
                degraded=bool(unavailable_news_sources),
            )
            news_attention["source"] = "、".join(successful_news_sources)
        else:
            news_attention = _unavailable_section(
                "news_attention",
                upstream_code("news", "news"),
            )

        sections = {
            "identity": identity,
            "price": price,
            "industry_context": industry_context,
            "ownership": ownership,
            "news_attention": news_attention,
        }
        unavailable = [
            {"section": section, "code": payload["code"]}
            for section, payload in sections.items()
            if not payload["available"]
        ]
        warnings = []
        if industry_context.get("degraded"):
            warnings.append({
                "section": "industry_context",
                "code": "industry_market_partial",
            })
        if news_attention.get("degraded"):
            warnings.append({
                "section": "news_attention",
                "code": "news_sources_partial",
            })

        available_count = sum(payload["available"] for payload in sections.values())
        if not available_count:
            status = "unavailable"
        elif unavailable or warnings:
            status = "partial"
        else:
            status = "success"
        return {
            "status": status,
            "ticker": code,
            "data": sections,
            "unavailable": unavailable,
            "warnings": warnings,
        }


def _load_daily_quotes():
    # Use a new provider to force real revalidation, never stamp an old source
    # cache entry as newly fetched. All public consumers share a single flight.
    provider = MarketInsightsService()
    result = provider._market_resources({}, 10)
    listed, otc = result["twse_daily"][1], result["tpex_daily"][1]
    if listed and otc and not valid_rows("上櫃", otc):
        otc = provider._tpex_for_session(listed[0]["Date"])
    return {"上市": listed, "上櫃": otc}


market_insights = MarketInsightsService(
    names_seed=json.loads(Path(__file__).with_name("stock_names_seed.json").read_text(encoding="utf8")),
    quote_cache=DailyQuotes(_load_daily_quotes, seed=read_seed()),
)
