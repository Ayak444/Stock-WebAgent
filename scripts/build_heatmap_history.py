"""Build a compact, reproducible two-market close archive from official reports."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import gzip
import json
import time

from market_heatmap import _fetch_sessions
from market_history import SEED_FILE, calendar_url, report_url, parse_report, atomic_write
from market_insights import MarketInsightsService, _quote_date


def build(end, destination, service):
    def fetch(market, day):
        url = report_url(market, day)
        for attempt in range(3):
            try:
                rows = parse_report(market, day, service._fetch_json(url, timeout=10))
                if len(rows) < 500:
                    raise ValueError(f"Incomplete {market} report for {day}")
                return {"source": url, "market": market, "day": day, "closes": rows}
            except (ValueError, OSError):
                if attempt == 2:
                    raise
                time.sleep(1 + attempt)

    # Record full observed months, including the last session of the prior year.
    targets = {date(end.year - 1, 12, 31)}
    target = end
    while target >= end - timedelta(days=41):
        targets.add(target)
        target = target.replace(day=1) - timedelta(days=1)
    months = {}
    days = set()
    for target in sorted(targets):
        sessions = _fetch_sessions(service, target)
        if not sessions:
            raise ValueError("Missing trading days")
        months[target.strftime("%Y-%m")] = {
            "source": calendar_url(target), "through": target.isoformat(),
            "days": [day.isoformat() for day in sessions],
        }
        days.update(day for day in sessions if day >= end - timedelta(days=41))
        if target.year < end.year:
            days.add(sessions[-1])
    if end not in days:
        raise ValueError("Choose an observed TWSE session as --through")
    archive = {"calendar": months, "reports": {}}
    with ThreadPoolExecutor(max_workers=2) as pool:
        for day in sorted(days):
            stamp = day.isoformat()
            reports = {market: pool.submit(fetch, market, stamp) for market in ("上市", "上櫃")}
            archive["reports"][stamp] = {market: job.result() for market, job in reports.items()}
            print(stamp, *(len(r["closes"]) for r in archive["reports"][stamp].values()), flush=True)
            time.sleep(0.25)
    encoded = json.dumps(archive, ensure_ascii=False, sort_keys=True, allow_nan=False,
                         separators=(",", ":")).encode()
    atomic_write(destination, gzip.compress(encoded, mtime=0))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--through", required=True, type=lambda s: date.fromisoformat(_quote_date(s)))
    args = parser.parse_args()
    build(args.through, SEED_FILE, MarketInsightsService())
