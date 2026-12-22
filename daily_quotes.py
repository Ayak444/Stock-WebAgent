"""Single-flight, same-session exchange closes shared by public market views."""
from datetime import date, datetime, timedelta, timezone
import gzip
import json
import math
from pathlib import Path
import re
import threading
import time
import zlib

TAIPEI = timezone(timedelta(hours=8))
SEED_FILE = Path(__file__).with_name("daily_quotes_seed.json.gz")
HOLIDAY_URL = "https://www.twse.com.tw/rwd/zh/holidaySchedule/holidaySchedule?response=json&date={}0101"
SOURCES = {
    "上市": ("臺灣證券交易所 MI_INDEX", "臺灣證券交易所 OpenAPI STOCK_DAY_ALL（備援）"),
    "上櫃": ("證券櫃檯買賣中心 OpenAPI", "證券櫃檯買賣中心 每日收盤行情（不含定價，備援）"),
}
MIN_ROWS = {"上市": 1000, "上櫃": 800}


def read_seed(path=SEED_FILE):
    try:
        with gzip.open(path, "rb") as handle:
            raw = handle.read(2_000_001)
        payload = json.loads(raw) if len(raw) <= 2_000_000 else None
        return payload if isinstance(payload, dict) else {}
    except (OSError, EOFError, ValueError, RecursionError, zlib.error):
        return {}


def valid_rows(market, rows):
    """Reject duplicate, truncated, mixed-session and unusable official reports."""
    if not isinstance(rows, list) or not MIN_ROWS[market] <= len(rows) <= 10000:
        return False
    try:
        day, source = rows[0]["Date"], rows[0]["source"]
        if date.fromisoformat(day).isoformat() != day or source not in SOURCES[market]:
            return False
        codes = set()
        changes = 0
        for row in rows:
            code, price, change = row["Code"], row["ClosingPrice"], row["Change"]
            if (row["Date"] != day or row["source"] != source or code in codes
                    or not re.fullmatch(r"[0-9A-Z]{4,10}", code)
                    or not isinstance(row["Name"], str) or not row["Name"].strip()
                    or type(price) not in (float, int) or not 0 < price < 1e10
                    or any(type(row[k]) is not int or row[k] < 0 for k in ("Volume", "Turnover"))):
                return False
            if change is not None:
                if type(change) not in (int, float) or not math.isfinite(change) or change >= price:
                    return False
                changes += 1
            if market == "上櫃" and (type(row["Shares"]) is not int or row["Shares"] < 0):
                return False
            codes.add(code)
        return changes >= len(rows) * 0.9
    except (TypeError, ValueError, KeyError, OverflowError):
        return False


class DailyQuotes:
    """Only complete reports advance the last successful fetch timestamp."""
    FRESH = 60
    RETRY = 15
    MAX_BASELINE_DAYS = 14

    def __init__(self, loader, *, seed=None, now=None, clock=time.monotonic):
        self._loader = loader
        self._now = now or (lambda: datetime.now(timezone.utc))
        self._clock = clock
        self._lock = threading.RLock()
        self._revision = 0
        self._flight = None
        self._next = 0
        self._day = ""
        self._last_complete_day = ""
        self._last_complete_counts = {}
        self._markets = {}
        self._stamp = None
        self._failed = []
        self._origin = "live"
        self._closed = set()
        if seed:
            self._import_seed(seed)

    def _import_seed(self, seed):
        try:
            for calendar in seed.get("holidays", []):
                year = calendar["year"]
                if type(year) is int and calendar["source"] == HOLIDAY_URL.format(year):
                    self._closed.update(d for d in map(date.fromisoformat, calendar["dates"]) if d.year == year)
            stamp = datetime.fromisoformat(seed["fetched_at"])
            day = seed["as_of"]
            markets = seed["markets"]
            now = self._now()
            age = (now.astimezone(TAIPEI).date() - date.fromisoformat(day)).days
            if (stamp > now or not 0 <= age <= self.MAX_BASELINE_DAYS
                    or not self._allowed(day, at=stamp)
                    or any(not valid_rows(m, markets[m]) or markets[m][0]["Date"] != day
                           or type(seed["counts"][m]) is not int or seed["counts"][m] != len(markets[m])
                           or seed["sources"][m] != markets[m][0]["source"] for m in SOURCES)):
                return
            # The prior session can still bound report size on a cold start.
            # Never install its rows or fetch time beyond the publication cutoff.
            self._remember_complete(day, markets)
            if self._allowed(day):
                self._markets = {m: markets[m] for m in SOURCES}
                self._day, self._stamp, self._origin = day, stamp, "seed"
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
            return

    def _allowed(self, day, *, at=None):
        if not day:
            return False
        now = (at or self._now()).astimezone(TAIPEI)
        session = date.fromisoformat(day)
        today = now.date()
        if (session > today or (today - session).days > 14
                or session.weekday() >= 5 or session in self._closed):
            return False
        if session == today:
            return (now.hour, now.minute) >= (13, 30)
        next_day = session + timedelta(days=1)
        while next_day.weekday() >= 5 or next_day in self._closed:
            next_day += timedelta(days=1)
        return today < next_day or (today == next_day and now.hour < 15)

    def _expire(self):
        if self._markets and not self._allowed(self._day):
            self._markets, self._stamp, self._next = {}, None, 0
            self._revision += 1
            self._failed = list(SOURCES)

    def _remember_complete(self, day, markets):
        # Keep only counts when quotes expire. A partial retry must never
        # lower the minimum expected size of either exchange's next report.
        self._last_complete_day = day
        self._last_complete_counts = {m: len(markets[m]) for m in SOURCES}

    def _sufficient(self, market, rows):
        day = rows[0]["Date"]
        if self._last_complete_day:
            age = (date.fromisoformat(day) - date.fromisoformat(self._last_complete_day)).days
            if age > self.MAX_BASELINE_DAYS:
                return True
        baseline = self._last_complete_counts.get(market, 0)
        percent = 100 if day == self._last_complete_day else 95
        return len(rows) * 100 >= baseline * percent

    def _publish(self, candidates):
        self._expire()
        previous = self._markets
        candidates = {m: rows for m, rows in candidates.items()
                      if self._allowed(rows[0]["Date"]) and self._sufficient(m, rows)}
        day = max([self._day] + [rows[0]["Date"] for rows in candidates.values()])
        if day > self._day:
            self._day, self._markets, self._stamp = day, {}, None
        valid = {m: rows for m, rows in candidates.items() if rows[0]["Date"] == day
                 and len(rows) >= len(self._markets.get(m, ()))}
        self._failed = [m for m in SOURCES if m not in valid]
        if not self._failed:
            self._markets = valid
            self._remember_complete(day, valid)
            self._stamp = self._now()
            self._origin = "live"
        elif self._stamp is None:
            # Keep available rows for a newer, incomplete session, without
            # ever claiming separate partial attempts were a complete fetch.
            if valid:
                self._markets = valid
        if self._markets != previous:
            self._revision += 1
        self._next = self._clock() + (self.RETRY if self._failed else self.FRESH)

    def _refresh(self, event):
        try:
            quotes = self._loader()
            valid = {m: quotes[m] for m in SOURCES if valid_rows(m, quotes.get(m))}
        except Exception:
            valid = {}
        with self._lock:
            try:
                self._publish(valid)
            finally:
                self._flight = None
                event.set()

    def read(self, timeout=10):
        with self._lock:
            self._expire()
            if self._flight is None and self._clock() >= self._next:
                self._flight = threading.Event()
                try:
                    threading.Thread(target=self._refresh, args=(self._flight,),
                                     name="daily-quotes", daemon=True).start()
                except RuntimeError:
                    self._flight = None
                    self._publish({})
            if self._markets or self._flight is None:
                return dict(self._markets)
            pending = self._flight
        pending.wait(max(0, timeout))
        with self._lock:
            self._expire()
            return dict(self._markets)

    def snapshot(self, timeout=10):
        self.read(timeout)
        with self._lock:
            meta = self.metadata()
            return dict(self._markets), meta

    def matches(self, meta):
        current = self.metadata()
        return all(current[key] == meta.get(key) for key in ("revision", "as_of", "counts", "sources"))

    def metadata(self):
        with self._lock:
            self._expire()
            age = (self._now() - self._stamp).total_seconds() if self._stamp else None
            state = ("unavailable" if not self._stamp else "fallback" if self._failed
                     else "refreshing" if self._flight and self._origin != "seed" else self._origin)
            return {"state": state, "revision": self._revision,
                    "as_of": self._day if self._markets else "",
                    "fetched_at": self._stamp.isoformat() if self._stamp else None,
                    "age_seconds": max(0, int(age)) if age is not None else None,
                    "failed_markets": list(self._failed if self._markets else SOURCES),
                    "counts": {m: len(rows) for m, rows in self._markets.items()},
                    "sources": {m: rows[0]["source"] for m, rows in self._markets.items()}}
