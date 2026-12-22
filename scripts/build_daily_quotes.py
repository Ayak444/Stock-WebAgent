"""Capture the latest validated close and official non-trading dates."""
from datetime import datetime, timezone
import gzip
import json

from daily_quotes import DailyQuotes, HOLIDAY_URL, SEED_FILE, SOURCES, TAIPEI
from market_history import atomic_write
from market_insights import MarketInsightsService


def build(service):
    quotes = service._market_resources({}, 12)
    markets = {"上市": quotes["twse_daily"][1], "上櫃": quotes["tpex_daily"][1]}
    now = datetime.now(timezone.utc)
    day = markets["上市"][0]["Date"]
    holidays = []
    year = now.astimezone(TAIPEI).year
    for y in (year, year + 1):
        url = HOLIDAY_URL.format(y)
        response = service._fetch_json(url)
        if response.get("stat") != "ok" or not response["date"].startswith(str(y)):
            raise ValueError("invalid official holiday schedule")
        holidays.append({"year": y, "source": url, "dates": [
            row[0] for row in response["data"] if "開始交易" not in row[1] and "最後交易" not in row[1]
        ]})
    seed = {"markets": markets, "holidays": holidays, "as_of": day, "fetched_at": now.isoformat(),
            "counts": {m: len(markets[m]) for m in SOURCES},
            "sources": {m: markets[m][0]["source"] for m in SOURCES}}
    if DailyQuotes(None, seed=seed).metadata()["state"] != "seed":
        raise ValueError("incomplete or expired exchange close")
    raw = json.dumps(seed, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    atomic_write(SEED_FILE, gzip.compress(raw, mtime=0))
    print(day, seed["counts"], seed["sources"])


if __name__ == "__main__":
    build(MarketInsightsService())
