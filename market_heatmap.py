"""Cross-sectional common-stock prices, using one market report per exchange."""
from calendar import monthrange
from datetime import date, timedelta
from functools import partial
from typing import Literal

import market_history
from market_insights import (
    INDUSTRY_NAMES, TPEX_OTC_URL, TWSE_MI_INDEX_URL, _number, _quote_date,
    calculate_price_change,
)
from market_history import (
    calendar_days, calendar_url, parse_report, read_local, report_url, save_local, store_daily,
)

Period = Literal["1d", "5d", "1m", "ytd"]
MARKETS = (("上市", "TW", "twse_daily", "listed_companies"),
           ("上櫃", "TWO", "tpex_daily", "tpex_companies"))


def _fetch_sessions(service, target):
    report = service._fetch_json(calendar_url(target), timeout=3)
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
        sessions = _sessions(service, day, require_target=True)
        if len(sessions) < 6:
            sessions = _sessions(service, prior) + sessions
        if len(sessions) < 6:
            raise ValueError("insufficient trading calendar")
        return sessions[-6].isoformat()
    target = (date(day.year - 1, 12, 31) if period == "ytd" else
              prior.replace(day=min(day.day, monthrange(prior.year, prior.month)[1])))
    sessions = _sessions(service, target)
    if not sessions:
        sessions = _sessions(service, target.replace(day=1) - timedelta(days=1))
    if not sessions:
        raise ValueError("no prior session")
    return sessions[-1].isoformat()


def _sessions(service, target, *, require_target=False):
    # Only the latest 5d session is known to be a trading day. Month/year
    # cutoffs may fall on a holiday and can legitimately end before target.
    def usable(days):
        return days is not None and (not require_target or (bool(days) and days[-1] == target))

    observed = calendar_days(target)
    if usable(observed):
        return observed

    def load():
        try:
            days = _fetch_sessions(service, target)
            return days if usable(days) else None
        except (LookupError, ValueError, TypeError, TimeoutError, OSError):
            return None

    namespace = "calendar-current" if require_target else "calendar"
    result = _dated_cache(service, namespace, target.isoformat(), load)
    if result is None:
        raise ValueError("calendar unavailable")
    return result


def _dated_cache(service, namespace, day, load):
    # Each live quote date can add at most one slot per namespace. Prune older
    # entries on insertion without discarding in-flight provider requests.
    prefix = "heatmap:" + namespace + ":"
    key = prefix + day
    with service._lock:
        if key not in service._cache:
            keys = sorted(k for k in service._cache if k.startswith(prefix))
            for old in keys[:-7]:
                service._cache.pop(old, None)
    return service._cached(key, lambda result: 86400 if result is not None else 30, load)


def _get_report(service, market, day):
    def load():
        url = report_url(market, day)
        try:
            closes = parse_report(market, day, service._fetch_json(url, timeout=3))
        except (ValueError, TypeError, LookupError, OSError, TimeoutError):
            return None
        record = {"day": day, "market": market, "source": url, "closes": closes}
        save_local(record)
        return record, "live"

    return _dated_cache(service, market, day, load)


def _history(service, day):
    """Fetch only missing exchange/day pairs and never substitute another session."""
    # A blocked quote pool must not delay local snapshots. Only misses enqueue
    # upstream work. A late successful request still updates memory and disk.
    reports, pending = {}, {}
    for market, *_ in MARKETS:
        record, kind = read_local(market, day)
        if record is not None:
            reports[market] = (True, (record, kind), False)
        else:
            pending[market] = partial(_get_report, service, market, day)
    if pending:
        reports.update(service._parallel_resources(pending, 0.75 if reports else 2))
    closes, details = {}, {}
    for market, (_, result, timeout) in reports.items():
        if result is None:
            details[market] = {"source": report_url(market, day), "count": 0,
                               "reason": "timeout" if timeout else "invalid_or_unavailable_report"}
            continue
        record, kind = result
        closes[market] = record["closes"]
        details[market] = {"source": record["source"], "origin": kind,
                           "day": record["day"], "count": len(record["closes"])}
    return closes, details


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
    base, history, details = None, {}, {}
    if day and period != "1d":
        try:
            base = _base_date(service, period, day)
        except (LookupError, ValueError, TypeError, TimeoutError, OSError):
            details = {market: {"count": 0, "reason": "calendar_unavailable"} for market, *_ in MARKETS}
        else:
            history, details = _history(service, base)
    coverage["history"] = details
    coverage["comparable_counts"] = {}

    items = []
    coverage.update(counts={}, share_snapshots={}, missing_shares=0, missing_change=0,
                    missing_history=[] if period == "1d" else [
                        m for m in coverage["included_markets"] if m not in history])
    for market, suffix, daily_key, profile_key in MARKETS:
        if market not in coverage["included_markets"]:
            continue
        profiles = {row["公司代號"]: row for row in resources[profile_key][1]}
        store_daily(service, market, day, resources[daily_key][1])
        count = comparable = 0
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
            elif shares:
                comparable += 1
            count += 1
            items.append({
                "ticker": f"{code}.{suffix}", "market": market, "industry": industry,
                "name": profile["公司簡稱"], "price": close, "change_pct": change,
                "market_cap": round(close * shares) if shares else None,
                "shares_as_of": stamp, "volume": row.get("Volume"), "turnover": row.get("Turnover"),
            })
        coverage["counts"][market] = count
        coverage["comparable_counts"][market] = comparable
        if period != "1d" and market in history and not comparable:
            details[market]["reason"] = "no_comparable_stocks"
            coverage["missing_history"].append(market)

    # Count usable same-session issuers, excluding warrants and unclassified rows.
    coverage["incomplete_markets"] = [
        market for market, count in coverage["counts"].items()
        if count < market_history.MIN_REPORT_ROWS
    ]
    status = "success"
    if (coverage["excluded_markets"] or coverage["missing_history"] or coverage["incomplete_markets"]
            or not all(coverage["comparable_counts"].values())):
        status = "partial"
    if not any(item["change_pct"] is not None and item["market_cap"] for item in items):
        status = "unavailable"
    source = service._industry_source(daily, coverage) + "、公開資訊觀測站公司基本資料"
    if period != "1d":
        source += "、證交所 FMTQIK 交易日、歷史收盤行情（未還原權息）"
    return {"status": status, "data": {
        **({"quote_snapshot": resources["_quote_snapshot"]} if "_quote_snapshot" in resources else {}),
        "period": period, "as_of": day, "base_date": base, "coverage": coverage,
        "source": source, "weight": "market_cap", "items": items,
    }}


def heatmap(service, period: Period):
    cache = service.quote_cache

    def lifetime(value):
        if cache and not cache.matches(value["data"].get("quote_snapshot", {})):
            return 0
        return 60 if value["status"] == "success" else 15

    if cache:
        cache.read(0)
    for _ in range(2):
        result = service._cached("heatmap:" + period, lifetime, lambda: _build(service, period))
        if not cache:
            return result
        meta = cache.metadata()
        if result["data"]["quote_snapshot"]["revision"] == meta["revision"] and result["data"]["as_of"] == meta["as_of"]:
            return {**result, "data": {**result["data"], "quote_snapshot": meta}}
    raise TimeoutError("quote session changed during calculation")


def warm_heatmap(service):
    """Run from an off-loop maintenance worker after startup and market close."""
    for period in ("1d", "5d", "1m", "ytd"):
        heatmap(service, period)
