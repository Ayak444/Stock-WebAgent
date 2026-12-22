"""Cross-sectional common-stock prices, using one market report per exchange."""
from calendar import monthrange
from datetime import date, timedelta
from typing import Literal

from market_insights import (
    INDUSTRY_NAMES, TPEX_OTC_URL, TWSE_MI_INDEX_URL, _number, _quote_date,
    calculate_price_change, parse_tpex_otc, parse_twse_mi_index,
)

Period = Literal["1d", "5d", "1m", "ytd"]
SESSIONS_URL = "https://www.twse.com.tw/rwd/zh/afterTrading/FMTQIK?response=json&date={:%Y%m%d}"
MARKETS = (("上市", "TW", "twse_daily", "listed_companies"),
           ("上櫃", "TWO", "tpex_daily", "tpex_companies"))


def _sessions(service, target):
    report = service._fetch_json(SESSIONS_URL.format(target), timeout=3)
    if not isinstance(report, dict) or report.get("stat") != "OK":
        raise ValueError("no trading calendar")
    rows = report.get("data")
    if (not isinstance(rows, list) or not rows or len(rows) > 31
            or any(not isinstance(row, list) or not row for row in rows)):
        raise ValueError("malformed trading calendar")
    days = {date.fromisoformat(_quote_date(row[0])) for row in rows}
    if len(days) != len(rows):
        raise ValueError("duplicate trading session")
    if any(day.replace(day=1) != target.replace(day=1) for day in days):
        raise ValueError("wrong session month")
    return sorted(day for day in days if day <= target)


def _base_date(service, period, as_of):
    day = date.fromisoformat(as_of)
    prior = day.replace(day=1) - timedelta(days=1)
    if period == "5d":
        sessions = _sessions(service, day)
        if not sessions or sessions[-1] != day:
            raise ValueError("calendar missing latest session")
        if len(sessions) < 6:
            sessions = _sessions(service, prior) + sessions
        return sessions[-6].isoformat()
    target = (date(day.year - 1, 12, 31) if period == "ytd" else
              prior.replace(day=min(day.day, monthrange(prior.year, prior.month)[1])))
    sessions = _sessions(service, target)
    if not sessions:
        sessions = _sessions(service, target.replace(day=1) - timedelta(days=1))
    return sessions[-1].isoformat()


def _history(service, period, as_of):
    """Validate the requested date independently on both exchanges."""
    day = _base_date(service, period, as_of)
    reports = service._parallel_resources({
        "上市": lambda: parse_twse_mi_index(service._fetch_json(
            TWSE_MI_INDEX_URL + "&date=" + day.replace("-", ""), timeout=3)),
        "上櫃": lambda: parse_tpex_otc(service._fetch_json(
            TPEX_OTC_URL.format(day.replace("-", "/")), timeout=3), day),
    }, 5)
    closes = {}
    for market, (ok, rows, _) in reports.items():
        if ok and rows and all(row["Date"] == day for row in rows):
            closes[market] = {row["Code"]: row["ClosingPrice"] for row in rows}
    return day, closes


def _shares(service, market, quote, profile, coverage):
    if quote.get("Shares", 0) > 0:
        return quote["Shares"], quote["Date"]
    raw = profile.get("IssueShares") or profile.get("已發行普通股數或TDR原股發行股數")
    shares = _number(raw)
    if shares > 0 and shares == int(shares):
        try:
            return int(shares), _quote_date(profile.get("出表日期"))
        except ValueError:
            pass
    fallback = service._shares_seed.get(market, {}).get(quote["Code"])
    if fallback:
        stamp = service._share_dates[market]
        coverage["share_snapshots"][market] = stamp
        return fallback, stamp
    return None, None


def _build(service, period):
    resources = service._market_resources({
        "listed_companies": service._listed_companies, "tpex_companies": service._tpex_companies,
    }, 6)
    daily, _, coverage = service._ranking_inputs(resources)
    day = coverage["as_of"]
    base, history = None, {}
    if day and period != "1d":
        # One bounded slot per period. A session advance always invalidates it.
        key = "heatmap-history:" + period
        try:
            base, history = service._cached(
                key, lambda value: (3600 if len(value[2]) == 2 else 30) if value[0] == day else 0,
                lambda: (day, *_history(service, period, day)),
            )[1:]
        except (LookupError, ValueError, TypeError, TimeoutError, OSError):
            # Never substitute a daily change for missing historical prices.
            pass

    items = []
    coverage.update(counts={}, share_snapshots={}, missing_shares=0, missing_change=0,
                    missing_history=[] if period == "1d" else [
                        m for m in coverage["included_markets"] if m not in history])
    for market, suffix, daily_key, profile_key in MARKETS:
        if market not in coverage["included_markets"]:
            continue
        profiles = {row["公司代號"]: row for row in resources[profile_key][1]}
        count = 0
        for row in resources[daily_key][1]:
            code = row["Code"]
            if row["Date"] != day or code not in profiles:
                continue
            profile = profiles[code]
            industry = INDUSTRY_NAMES.get(str(profile.get("產業別") or "").strip().zfill(2))
            if not industry:
                continue
            close = row["ClosingPrice"]
            shares, stamp = _shares(service, market, row, profile, coverage)
            change = None
            if period == "1d":
                move = calculate_price_change(close, row["Change"])
                if move:
                    change = move["change_percent"]
            else:
                previous = history.get(market, {}).get(code)
                if previous:
                    change = round((close / previous - 1) * 100, 2)
            if not shares:
                coverage["missing_shares"] += 1
            if change is None:
                coverage["missing_change"] += 1
            count += 1
            items.append({
                "ticker": f"{code}.{suffix}", "market": market, "industry": industry,
                "name": profile["公司簡稱"], "price": close, "change_pct": change,
                "market_cap": round(close * shares) if shares else None,
                "shares_as_of": stamp, "volume": row.get("Volume"), "turnover": row.get("Turnover"),
            })
        coverage["counts"][market] = count

    status = "success"
    if coverage["excluded_markets"] or coverage["missing_history"] or not all(coverage["counts"].values()):
        status = "partial"
    if not any(item["change_pct"] is not None and item["market_cap"] for item in items):
        status = "unavailable"
    source = service._industry_source(daily, coverage) + "、公開資訊觀測站公司基本資料"
    if period != "1d":
        source += "、證交所交易日與兩市歷史收盤行情（未還原權息）"
    return {"status": status, "data": {
        "period": period, "as_of": day, "base_date": base, "coverage": coverage,
        "source": source, "weight": "market_cap", "items": items,
    }}


def heatmap(service, period: Period):
    return service._cached("heatmap:" + period,
                           lambda value: 60 if value["status"] == "success" else 15,
                           lambda: _build(service, period))
