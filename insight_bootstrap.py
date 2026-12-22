"""Import only complete, recent public rankings from a trusted deploy source."""
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import time
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt
import requests

from news_crawler import RSS_SOURCES

BUILD_FILE = Path(__file__).resolve().parent / "build" / "market-insights.json"
HANDOFF_HOST = "ayak4-trading-strategy-bot-l4oa.onrender.com"
HANDOFF_URL = f"https://{HANDOFF_HOST}/api/market-insights?cached_only=true"
MAX_BYTES = 128 * 1024
MAX_AGES = {"build": 600, "handoff": 180}
MARKETS = {"上市", "上櫃"}
TAIPEI = timezone(timedelta(hours=8))
Text = Annotated[str, Field(min_length=1)]
Move = Annotated[float, Field(ge=-30, le=30)]


class PublicFields(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True)


class Stock(PublicFields):
    ticker: str = Field(pattern=r"^[0-9]{4,6}$")
    name: Text


class Leader(Stock):
    pct_change: Move


class Industry(PublicFields):
    industry_code: Text
    industry: Text
    average_change: Move
    median_change: Move
    company_count: int = Field(ge=3)
    advancers: NonNegativeInt
    decliners: NonNegativeInt
    leaders: list[Leader] = Field(min_length=3, max_length=3)


class Coverage(PublicFields):
    as_of: Text
    included_markets: list[Text]
    excluded_markets: list[Text] = Field(max_length=0)
    market_dates: dict[str, str]
    profile_snapshots: dict[str, str]


class Industries(PublicFields):
    items: list[Industry] = Field(min_length=10, max_length=10)
    as_of: Text
    coverage: Coverage
    market: Literal["上市、上櫃"]
    ranking_method: Text
    source: Text


class Mention(Stock):
    mention_count: PositiveInt
    source_count: PositiveInt
    sources: list[Text]
    heat_score: float = Field(gt=0)
    latest_headline: Text
    latest_link: str = Field(pattern=r"^(https?://[^\s]+)?$")


class Trending(PublicFields):
    items: list[Mention] = Field(min_length=5, max_length=5)
    article_count: PositiveInt
    sources: list[Text]
    unavailable_sources: list[Text] = Field(max_length=0)
    ranking_method: Text


class Rankings(PublicFields):
    industries: Industries
    trending: Trending


def valid_snapshot(payload, trigger, now):
    """Validate full public response, including original creation time, before admission."""
    try:
        if payload["status"] != "success" or payload["unavailable"] != []:
            return False
        meta = payload["cache"]
        stamp = datetime.fromisoformat(meta["generated_at"])
        age = (now - stamp).total_seconds()
        reported_age = meta.get("age_seconds", age)
        if (not 0 <= age < MAX_AGES[trigger] or meta.get("degradation") is not None
                or type(reported_age) not in (int, float) or not 0 <= reported_age < MAX_AGES[trigger]
                or meta.get("state", "fresh") not in ("fresh", "refreshing")):
            return False
        rankings = Rankings.model_validate(payload["data"])
        group, news = rankings.industries, rankings.trending
        day = date.fromisoformat(group.as_of)
        origin = stamp.astimezone(TAIPEI).date()
        coverage = group.coverage
        if (not 0 <= (origin - day).days <= 14 or group.as_of != day.isoformat()
                or coverage.as_of != group.as_of
                or sorted(coverage.included_markets) != sorted(MARKETS)
                or coverage.market_dates != dict.fromkeys(MARKETS, group.as_of)
                or not coverage.profile_snapshots.keys() <= MARKETS
                or any(date.fromisoformat(v) > origin for v in coverage.profile_snapshots.values())
                or "臺灣證券交易所" not in group.source or "櫃檯買賣中心" not in group.source):
            return False
        return (len({row.industry_code for row in group.items}) == 10
                and all(row.advancers + row.decliners <= row.company_count
                        and len({leader.ticker for leader in row.leaders}) == 3 for row in group.items)
                and sorted(news.sources) == sorted(feed["name"] for feed in RSS_SOURCES.values())
                and len({row.ticker for row in news.items}) == 5
                and all(row.source_count == len(set(row.sources)) <= row.mention_count <= news.article_count
                        for row in news.items))
    except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
        return False


def load_build():
    if not BUILD_FILE.is_file():
        return None
    with BUILD_FILE.open("rb") as handle:
        raw = handle.read(MAX_BYTES + 1)
    return json.loads(raw) if len(raw) <= MAX_BYTES else None


def load_handoff():
    # Never derive an outbound URL from environment variables or request headers.
    if os.getenv("RENDER_EXTERNAL_HOSTNAME") != HANDOFF_HOST:
        return None
    deadline = time.monotonic() + 3
    with requests.Session() as session:
        session.trust_env = False
        with session.get(HANDOFF_URL, stream=True, timeout=(1, 2), allow_redirects=False,
                         headers={"Accept-Encoding": "identity"}) as response:
            if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                return None
            body = bytearray()
            for chunk in response.iter_content(8192):
                if time.monotonic() >= deadline or len(body) + len(chunk) > MAX_BYTES:
                    return None
                body.extend(chunk)
            return json.loads(body)
