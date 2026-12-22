"""Single-flight cache of the public, same-session market overview."""
import asyncio
from concurrent.futures import Future
from copy import deepcopy
from datetime import datetime, timezone
import logging
import threading
import time

from insight_bootstrap import MAX_AGES, valid_snapshot
from market_insights import SNAPSHOT_DEADLINE_SECONDS

logger = logging.getLogger(__name__)


class OverviewCache:
    """One aggregate per worker. Source-specific TTLs still govern upstream reads."""

    FRESH = 60
    RETRY = 15
    MAX_AGE = 180

    def __init__(self, loader, clock=time.monotonic, *, bootstrap=None, persist=None, quote_cache=None):
        self._quotes = quote_cache
        self._persist = persist
        self._bootstrap = bootstrap or {}
        self._ready = None
        self._max_age = self.MAX_AGE
        self._loader = loader
        self._clock = clock
        self._lock = threading.Lock()
        self._flight = None
        self._result = None
        self._session = ""
        self._next = self._saved = 0.0
        self._degradation = None

    async def maintain(self):
        self.refresh_if_due("startup")
        for trigger, load in self._bootstrap.items():
            try:
                threading.Thread(target=self._import_snapshot, args=(trigger, load),
                                 name=f"overview-{trigger}", daemon=True).start()
            except RuntimeError:
                logger.warning("Market bootstrap worker unavailable")
        while True:
            await asyncio.sleep(self.RETRY)
            self.refresh_if_due("periodic")

    def _import_snapshot(self, trigger, load):
        try:
            payload = load()
            now = datetime.now(timezone.utc)
            if not valid_snapshot(payload, trigger, now):
                return
            stamp = payload["cache"]["generated_at"]
            age = (now - datetime.fromisoformat(stamp)).total_seconds()
            day = payload["data"]["industries"]["as_of"]
            with self._lock:
                # A completed local read wins. If the imports race, prefer the
                # latest session and then the newest aggregate within it.
                if self._result is not None and (
                        self._trigger not in MAX_AGES or day < self._session
                        or (day == self._session and age >= self._clock() - self._saved)):
                    return
                self._result = {"status": "success", "data": payload["data"], "unavailable": []}
                self._saved = self._clock() - age
                self._max_age = MAX_AGES[trigger]
                self._generated_at = stamp
                self._trigger = trigger
                self._session = day
                if self._current():
                    self._notify_readers()
        except Exception:
            logger.warning("Market snapshot unavailable (%s)", trigger)

    def _notify_readers(self):
        # Wake HTTP callers without ending the independent live refresh.
        if self._ready is not None and not self._ready.done():
            self._ready.set_result(None)

    def _current(self):
        if self._quotes is None or not self._result:
            return True
        meta = self._result.get("_quote_snapshot")
        if meta is not None:
            return self._quotes.matches(meta)
        # Build and handoff records contain rankings, not live quote state.
        current = self._quotes.metadata()
        industry = self._result["data"]["industries"]
        return (industry["as_of"] == current["as_of"] and len(current["counts"]) == 2
                and all(source in industry["source"] for source in current["sources"].values()))

    def refresh_if_due(self, trigger="request"):
        if self._quotes:
            self._quotes.read(0)
        with self._lock:
            if self._flight or (self._clock() < self._next and self._current()):
                return self._flight
            flight = self._flight = Future()
            self._ready = Future()
            # The aggregate itself waits on the source pool, so never run it there.
            try:
                threading.Thread(target=self._refresh, args=(flight, trigger),
                                 name="market-overview", daemon=True).start()
            except RuntimeError:
                self._flight = None
                self._failed()
                return None
            return flight

    def _failed(self):
        self._degradation = {"reason": "upstream_error"}
        self._next = self._clock() + self.RETRY

    def _refresh(self, flight, trigger):
        try:
            result = self._loader()
            with self._lock:
                self._publish(result, trigger)
        except Exception:
            logger.exception("市場洞察更新失敗")
            with self._lock:
                self._failed()
        finally:
            with self._lock:
                self._flight = None
                self._notify_readers()
            flight.set_result(None)
        # Neither a full disk nor a slow filesystem should delay HTTP responses.
        if self._persist:
            try:
                snapshot = self.cached_only()
                if (snapshot and snapshot["status"] == "success"
                        and snapshot["cache"]["trigger"] not in MAX_AGES):
                    self._persist(snapshot)
            except Exception:
                logger.warning("Market overview disk cache unavailable")

    def _publish(self, result, trigger):
        now = self._clock()
        industries = result["data"]["industries"]
        news = result["data"]["trending"]
        coverage = industries["coverage"]
        day = coverage["as_of"] or ""
        markets = {"上市", "上櫃"}
        complete = (result["status"] == "success" and day and industries["items"]
                    and set(coverage["included_markets"]) == markets
                    and all(coverage["market_dates"].get(m) == day for m in markets)
                    and not coverage["excluded_markets"] and not result["unavailable"]
                    and news["items"] and not news["unavailable_sources"])
        self._next = now + (self.FRESH if complete else self.RETRY)
        older = bool(day and day < self._session)
        # Never roll back a known session. A newer partial report supersedes the
        # previous day's complete one. Failed attempts never reset the age.
        keep_complete = (not complete and day <= self._session and self._result
                         and self._result["status"] == "success" and now - self._saved < self._max_age)
        if (older or keep_complete) and self._current():
            self._degradation = {
                "reason": "older_session" if older else "partial",
                "as_of": day, "excluded_markets": coverage["excluded_markets"],
                "unavailable_sources": news["unavailable_sources"],
                "unavailable": result["unavailable"],
            }
            return
        self._result = {**result, "status": "success" if complete else "partial"}
        self._saved = now
        self._max_age = self.MAX_AGE
        self._session = max(self._session, day)
        self._degradation = None
        self._generated_at = datetime.now(timezone.utc).isoformat()
        self._trigger = trigger

    def cached_only(self):
        with self._lock:
            age = self._clock() - self._saved
            if self._result is None or age >= self._max_age or not self._current():
                return None
            state = "stale" if self._degradation else "refreshing" if self._flight else "fresh"
            snapshot = {
                **self._result,
                "status": "partial" if self._degradation else self._result["status"],
                "cache": {
                    "state": state, "generated_at": self._generated_at,
                    "age_seconds": round(age, 3), "trigger": self._trigger,
                    "refreshing": self._flight is not None, "degradation": self._degradation,
                },
            }
            if self._quotes is not None and "_quote_snapshot" in snapshot:
                # Bind metadata only to the exact rows used for this result.
                current = self._quotes.metadata()
                if current["as_of"] != snapshot["data"]["industries"]["as_of"] or (
                        current["revision"] != snapshot["_quote_snapshot"]["revision"]):
                    return None
                snapshot["_quote_snapshot"] = current
        return deepcopy(snapshot)

    async def get(self):
        # A session can roll over while a slow news fetch finishes.
        deadline = asyncio.get_running_loop().time() + SNAPSHOT_DEADLINE_SECONDS + 2
        for _ in range(2):
            result = await self._get_once(deadline)
            if result is not None or self._quotes is None:
                return result
        return None

    async def _get_once(self, deadline):
        self.refresh_if_due()
        with self._lock:
            flight, ready = self._flight, self._ready
        result = self.cached_only()
        if result is not None or flight is None:
            return result
        # A bootstrap can be superseded between notification and delivery.
        # In that case wait for the actual live refresh within the same budget.
        for signal in (ready, flight):
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(signal)), timeout=remaining)
            except asyncio.TimeoutError:
                break
            result = self.cached_only()
            if result is not None:
                return result
        return self.cached_only()
