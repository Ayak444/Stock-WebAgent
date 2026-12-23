"""Bounded public quote sources for the eight dashboard instruments."""
import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup

from market_provenance import (
    MARKETS, TW_TZ, finite_number, macro_quote, make_quote, market_time, session_close_hhmm, is_stale,
)

EASTMONEY = ("https://push2delay.eastmoney.com/api/qt/stock/get?secid=100.N225"
             "&fields=f43,f57,f58,f60,f86,f59,f170,f169,f124,f152,f13,f107")
NIKKEI_NEWS = "https://www.nikkei.com/marketdata/quote/NK225/"
NIKKEI = "https://indexes.nikkei.co.jp/nkave"
TWSE = "https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch=tse_t00.tw&json=1&delay=0"
NAVER = {
    "^TWII": (".TWII", "TAI"), "^N225": (".N225", "TYO"), "^KS11": ("KOSPI", "KS"),
    "^GSPC": (".INX", "NYS"), "^SOX": (".SOX", "NSQ"), "^VIX": (".VIX", "WCB"),
    "TSM": ("TSM", "NYS"), "NVDA": ("NVDA.O", "NSQ"),
}


def _us_close(symbol, local):
    # NAVER can label completed daily records 16:00 even on a half day.
    early = session_close_hhmm(symbol, local) == 1300
    if local.weekday() >= 5 or local.minute or not (local.hour == 16 or early and local.hour == 13):
        return None
    return local.replace(hour=13 if early else 16, second=0, microsecond=0)


def _nikkei(html):
    """Official Nikkei 225 spot index. Only read its own quote header."""
    if not isinstance(html, str):
        return None
    _, marker, fragment = html.partition('<header class="idx-header">')
    if not marker:
        return None
    header = BeautifulSoup(fragment.split("</header>", 1)[0][:6000], "html.parser")
    if header.select_one("h1.name").get_text(strip=True) != "日経平均株価":
        return None

    def field(name):
        return header.find("span", id=name).get_text(strip=True)

    label = field("datedtime")
    # The official header replaces the clock with 大引 at the final close.
    # 前引 denotes the midday break and must not be treated as a close.
    if label.endswith("(大引)"):
        label = label.removesuffix("(大引)") + "(15:30)"
    try:
        local = datetime.strptime(label, "%Y.%m.%d(%H:%M)").replace(tzinfo=ZoneInfo("Asia/Tokyo"))
    except ValueError:
        return None
    if local > datetime.now(timezone.utc):
        return None
    hhmm = local.hour * 100 + local.minute
    if local.weekday() >= 5 or not (900 <= hhmm <= 1130 or 1230 <= hhmm <= 1530):
        return None
    price = finite_number(field("current_price"), True)
    delta = finite_number(field("diff"))
    percent = finite_number(field("rate").removesuffix("%"))
    if not price or delta is None or percent is None:
        return None
    previous = round(price - delta, 2)
    if previous <= 0 or abs(delta * 100 / previous - percent) > 0.011:
        return None
    return local, price, previous, "close" if hhmm == 1530 else "intraday", "Nikkei 日經指數"


def _nikkei_news(html):
    # This page also carries derivatives and other indices. Read only the
    # published NK225 spot instrument from its own page data.
    _, marker, fragment = html.partition('<script id="__NEXT_DATA__" type="application/json">')
    if not marker:
        return None
    props = json.loads(fragment.partition("</script>")[0])["props"]["pageProps"]
    value = props["indicatorValue"]
    if props["page"] != "NK225" or value["code"] != "N101/T":
        return None
    zone = ZoneInfo("Asia/Tokyo")
    now = datetime.now(timezone.utc).astimezone(zone)
    # A Dec 31 (or earlier) close can still be on screen in January.
    year = now.year - int(now.month == 1 and value["time"].startswith("12/"))
    label = value["time"]
    if label.endswith(" 15:30 大引"):
        label = label.removesuffix(" 大引")
    try:
        local = datetime.strptime(f"{year} " + label, "%Y %m/%d %H:%M").replace(tzinfo=zone)
    except ValueError:
        return None
    if local > now:
        return None
    hhmm = local.hour * 100 + local.minute
    if local.weekday() >= 5 or not (900 <= hhmm <= 1130 or 1230 <= hhmm <= 1530):
        return None
    price = finite_number(value["value"], True)
    previous = finite_number(value["closeValue"], True)
    delta = finite_number(value["diff"])
    percent = finite_number(value["diffPercent"])
    if (not price or not previous or delta is None or percent is None
            or round(price - previous, 2) != delta or abs(delta * 100 / previous - percent) > 0.011):
        return None
    return local, price, previous, "close" if hhmm == 1530 else "intraday", "Nikkei 日本經濟新聞"


def _eastmoney(payload):
    """Eastmoney spot Nikkei 225. Price and percentage fields use hundredths."""
    d = payload["data"]
    if (payload["rc"] != 0 or d["f57"] != "N225" or d["f58"] != "日经225"
            or d["f107"] != 100 or d["f59"] != 2 or d["f152"] != 2
            or any(type(d[key]) is not int for key in ("f43", "f60", "f86", "f169", "f170"))):
        return None
    price, previous = d["f43"], d["f60"]
    if (min(price, previous) <= 0 or price - previous != d["f169"]
            or abs(10000 * d["f169"] / previous - d["f170"]) > 1):
        return None
    local = market_time("^N225", d["f86"])
    hhmm = local.hour * 100 + local.minute
    if local.weekday() >= 5 or not (900 <= hhmm <= 1130 or 1230 <= hhmm <= 1530):
        return None
    return local, price / 100, previous / 100, "close" if hhmm == 1530 else "intraday", "Eastmoney 東方財富"


def nikkei_warning(url, reason, started):
    source = {NIKKEI: "Nikkei", NIKKEI_NEWS: "NikkeiNews", EASTMONEY: "Eastmoney"}[url]
    logging.getLogger(__name__).warning("%s ^N225 %s %.0fms", source, reason, (time.monotonic() - started) * 1000)


def _naver_url(symbol):
    base = "https://m.stock.naver.com/api" if symbol == "^KS11" else "https://api.stock.naver.com"
    kind = "index" if symbol.startswith("^") else "stock"
    return f"{base}/{kind}/{NAVER[symbol][0]}"


def _twse(data):
    row = data["msgArray"][0]
    if data["rtcode"] != "0000" or row["ex"] != "tse" or row["c"] != "t00":
        return None
    dt = datetime.strptime(row["d"] + row["t"], "%Y%m%d%H:%M:%S").replace(tzinfo=TW_TZ)
    if (dt.weekday() >= 5 or dt.hour < 9 or dt.date() != datetime.now(TW_TZ).date()
            or abs(int(row.get("tlong", dt.timestamp() * 1000)) / 1000 - dt.timestamp()) > 2):
        return None
    session = "close" if dt.hour * 100 + dt.minute >= 1330 else "intraday"
    return dt, finite_number(row["z"], True), finite_number(row["y"], True), session, "TWSE 證交所"


def _naver(data, symbol, rows=None):
    code, exchange = NAVER[symbol]
    kind = "index" if symbol.startswith("^") else "stock"
    if (data["reutersCode"] != code or data["stockEndType"] != kind
            or data["stockExchangeType"]["code"] != exchange
            or (kind == "stock" and data["currencyType"]["code"] != "USD")):
        return None
    dt = datetime.fromisoformat(data["localTradedAt"])
    price = finite_number(data["closePrice"], True)
    if kind == "stock" and data["marketStatus"] == "PREOPEN":
        # The basic feed resets both changes to zero before the next open.
        # Pair its instrument and price with two completed US sessions.
        if not dt.tzinfo or not price or not isinstance(rows, list) or len(rows) < 2:
            return None
        closes = []
        for row in rows[:2]:
            traded = datetime.fromisoformat(row["localTradedAt"])
            close = finite_number(row["closePrice"], True)
            if (not traded.tzinfo or not close or row["stockExchangeType"]["code"] != exchange
                    or row.get("reutersCode", code) != code):
                return None
            local = _us_close(symbol, market_time(symbol, traded.timestamp()))
            if local is None:
                return None
            closes.append((local, close))
        (latest, current), (prior, previous) = closes
        if (current != price or not 0 < (latest.date() - prior.date()).days <= 10
                or not timedelta() <= dt - latest <= timedelta(days=5)
                or finite_number(rows[0]["compareToPreviousClosePrice"]) != round(current - previous, 2)):
            return None
        return latest, current, previous, "close", "NAVER Finance"
    delta = finite_number(data["compareToPreviousClosePrice"])
    ratio = finite_number(data["fluctuationsRatio"])
    if not dt.tzinfo or not price or delta is None or ratio is None:
        return None
    previous = round(price - delta, 2)
    if previous <= 0 or abs(delta / previous * 100 - ratio) > 0.06:
        return None
    session = {"OPEN": "intraday", "CLOSE": "close"}.get(data["marketStatus"])
    if session:
        # NAVER may change marketStatus before the delayed quote reaches the close.
        local = market_time(symbol, dt.timestamp())
        if session == "close" and local.hour * 100 + local.minute < session_close_hhmm(symbol, local):
            session = "intraday"
        return dt, price, previous, session, "NAVER Finance"


def _yahoo_asia(data, symbol):
    # 1d intraday's previousClose is session-specific on these exchanges.
    # Never use chartPreviousClose (start of range), or the US extended session.
    meta = data["chart"]["result"][0]["meta"]
    zone, currency, _, end = MARKETS[symbol]
    if (meta["symbol"] != symbol or meta["instrumentType"] != "INDEX"
            or meta["currency"] != currency or meta["exchangeTimezoneName"] != zone
            or meta["dataGranularity"] != "5m" or meta["range"] != "1d"):
        return None
    dt = market_time(symbol, meta["regularMarketTime"])
    session = "close" if dt.hour * 100 + dt.minute >= end else "intraday"
    return (dt, finite_number(meta["regularMarketPrice"], True), finite_number(meta["previousClose"], True),
            session, "Yahoo Finance 5m")


def _stamp(row):
    return datetime.fromisoformat(row["as_of"]).timestamp() if row.get("available") else 0


def _history(symbol, rows, day):
    points = {}
    for item in rows[:60] if isinstance(rows, list) else []:
        try:
            if item.get("worldIndexSymbol", NAVER[symbol][0]) != NAVER[symbol][0]:
                continue
            dt = datetime.fromisoformat(item["localTradedAt"])
            if not dt.tzinfo:
                if symbol != "^KS11":
                    continue
                dt = dt.replace(hour=15, minute=30, tzinfo=timezone(timedelta(hours=9)))
            if symbol in ("TSM", "NVDA"):
                dt = _us_close(symbol, market_time(symbol, dt.timestamp()))
                if dt is None:
                    continue
            stamp = int(dt.timestamp())
            date = market_time(symbol, stamp).date()
            price = finite_number(item["closePrice"], True)
            if price and 0 < (day - date).days <= 100:
                points[date] = [stamp, round(price, 2)]
        except (KeyError, AttributeError, TypeError, ValueError, OSError, OverflowError):
            continue
    return [points[d] for d in sorted(points)]


def _merge(symbol, candidate, daily, payload, rows, now):
    if not candidate:
        return daily
    dt, price, previous, session, source = candidate
    ts = dt.timestamp()
    if not price or not previous or not 0 <= now - ts <= 10 * 86400:
        return daily
    day = market_time(symbol, ts).date()
    stamp = _stamp(daily)
    daily_day = market_time(symbol, stamp).date() if stamp else None
    if daily_day:
        if daily_day > day or (daily_day == day and stamp > ts and daily.get("previous_close")):
            return daily
        # Never regress an intraday price just to fill the missing baseline.
        if daily_day == day and stamp > ts and daily["session"] == "intraday":
            price, ts, session = daily["price"], stamp, daily["session"]
            source = f"Yahoo Finance · 前收 {source}"

    points = [p for p in daily.get("history", []) if market_time(symbol, p[0]).date() < day]
    verified = _history(symbol, rows, day)
    if not points:
        points = verified
    elif (verified and verified[-1][1] == round(previous, 2)
          and market_time(symbol, verified[-1][0]).date() > market_time(symbol, points[-1][0]).date()):
        # A missing session has no Yahoo timestamp. Recover its real date,
        # without replacing the last *valid* close with another day's price.
        points.append(verified[-1])
    if daily_day == day:
        chart = payload["chart"]["result"][0]
        timestamps = chart["timestamp"]
        closes = chart["indicators"]["quote"][0]["close"]
        prior = finite_number(timestamps[-2], True) if len(timestamps) >= 2 else None
        if prior and closes[-2] is None and 0 < ts - prior <= 10 * 86400:
            prior_day = market_time(symbol, prior).date()
            if prior_day < day and (not points or market_time(symbol, points[-1][0]).date() < prior_day):
                points.append([int(prior), round(previous, 2)])
    return make_quote(symbol, price, previous, ts, source, points, session, now, fallback=source not in ("TWSE 證交所", "Nikkei 日經指數"))


async def fetch_macro(get_json, symbol, on_fallback=None):
    async def read(url, timeout=2):
        try:
            return await get_json(url, timeout=timeout)
        except Exception:
            return None

    yahoo = f"https://query2.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?range=3mo&interval=1d"
    def parse(parser, *args):
        try:
            return parser(*args)
        except (AttributeError, TypeError, KeyError, ValueError, IndexError, OverflowError, OSError):
            return None

    base = _naver_url(symbol)

    async def intraday():
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(symbol)}?range=1d&interval=5m"
        return parse(_yahoo_asia, await read(url), symbol)

    async def market_feeds():
        payload = await read(yahoo)
        daily = macro_quote(payload, symbol)
        history = daily.get("history", [])
        need_history = len(history) < 2
        if not need_history:
            expected = market_time(symbol, history[-1][0]).date() - timedelta(days=1)
            while expected.weekday() >= 5:
                expected -= timedelta(days=1)
            need_history = market_time(symbol, history[-2][0]).date() < expected
        if not need_history and daily.get("previous_close") and not daily["stale"] and daily["session"] != "daily":
            return payload, daily, [], None

        sources = [read(base + "/basic")]
        if symbol in ("^N225", "^KS11", "^TWII"):
            sources.append(intraday())
        need_history = need_history or symbol in ("TSM", "NVDA")
        if need_history:
            sources.append(read(base + "/price?pageSize=60&page=1"))
        candidates = await asyncio.gather(*sources)
        rows = candidates.pop() if need_history else None
        candidates[0] = parse(_naver, candidates[0], symbol, rows)
        return payload, daily, candidates, rows

    if symbol == "^TWII":
        # Send a usable snapshot while MIS is still running. The same
        # refresh continues and may replace that snapshot with a newer tick.
        request = asyncio.create_task(read(TWSE, timeout=4.2))
        try:
            await asyncio.sleep(0)
            feeds = await market_feeds()
            if on_fallback and not request.done():
                alternative = _select(symbol, feeds, None, parse)
                if alternative.get("previous_close") and len(alternative.get("history", [])) >= 2:
                    on_fallback(alternative)
            official = parse(_twse, await request)
        finally:
            if not request.done():
                request.cancel()
                await asyncio.gather(request, return_exceptions=True)
    elif symbol == "^N225":
        async def spot(url, parser):
            started = time.monotonic()
            try:
                data = await get_json(url, timeout=0.85 if url == EASTMONEY else 1.5)
            except Exception as exc:
                nikkei_warning(url, type(exc).__name__, started)
                return None
            if data is None:  # transport has already logged the failure
                return None
            result = parse(parser, data)
            if not result:
                nikkei_warning(url, "invalid_quote", started)
                return None
            stamp = result[0].timestamp()
            now = datetime.now(timezone.utc).timestamp()
            if stamp > now or is_stale(symbol, stamp, result[3], now):
                nikkei_warning(url, "stale_or_future", started)
                return None
            return result

        official, news, alternate, feeds = await asyncio.gather(
            spot(NIKKEI, _nikkei), spot(NIKKEI_NEWS, _nikkei_news),
            spot(EASTMONEY, _eastmoney), market_feeds())
        feeds[2].extend((news, alternate))
    else:
        feeds, official = await market_feeds(), None
    return _select(symbol, feeds, official, parse)


def _select(symbol, feeds, official, parse):
    payload, daily, candidates, rows = feeds
    now = datetime.now(timezone.utc).timestamp()
    best = daily
    for candidate in (official, *candidates):
        merged = parse(_merge, symbol, candidate, daily, payload, rows, now)
        if merged and merged.get("previous_close") and (
                not best.get("previous_close") or _stamp(merged) > _stamp(best)
                or (candidate is official and official and _stamp(merged) == _stamp(best))):
            best = merged
    # A newer Yahoo price can win even when its preceding candle is from
    # two sessions ago. Reconcile the baseline independently of quote age.
    if best is daily and rows and daily.get("previous_close"):
        stamp = _stamp(daily)
        day = market_time(symbol, stamp).date()
        points = daily["history"][:-1]
        verified = _history(symbol, rows, day)
        if verified and points:
            prior_stamp, prior_price = verified[-1]
            prior_day = market_time(symbol, prior_stamp).date()
            if prior_day.weekday() < 5 and market_time(symbol, points[-1][0]).date() < prior_day:
                return make_quote(symbol, daily["price"], prior_price, stamp,
                                  "Yahoo Finance · 前收 NAVER Finance", points + [verified[-1]],
                                  daily["session"], now, fallback=True)
    return best
