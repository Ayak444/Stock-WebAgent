"""Single-flight cache of the public, same-session market overview."""
import asyncio
from concurrent.futures import Future
from copy import deepcopy
from datetime import datetime, timezone
import logging
import threading
import time

from market_insights import SNAPSHOT_DEADLINE_SECONDS

logger = logging.getLogger(__name__)


class OverviewCache:
    """One aggregate per worker. Source-specific TTLs still govern upstream reads."""

    FRESH = 60
    RETRY = 15
    MAX_AGE = 180

    def __init__(self, loader, clock=time.monotonic):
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
        while True:
            await asyncio.sleep(self.RETRY)
            self.refresh_if_due("periodic")

    def refresh_if_due(self, trigger="request"):
        with self._lock:
            if self._flight or self._clock() < self._next:
                return self._flight
            flight = self._flight = Future()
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
            flight.set_result(None)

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
        if older or (not complete and day <= self._session and self._result
                     and self._result["status"] == "success" and now - self._saved < self.MAX_AGE):
            self._degradation = {
                "reason": "older_session" if older else "partial",
                "as_of": day, "excluded_markets": coverage["excluded_markets"],
                "unavailable_sources": news["unavailable_sources"],
                "unavailable": result["unavailable"],
            }
            return
        self._result = {**result, "status": "success" if complete else "partial"}
        self._saved = now
        self._session = max(self._session, day)
        self._degradation = None
        self._generated_at = datetime.now(timezone.utc).isoformat()
        self._trigger = trigger

    def _read(self):
        with self._lock:
            age = self._clock() - self._saved
            if self._result is None or age >= self.MAX_AGE:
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
        return deepcopy(snapshot)

    async def get(self):
        flight = self.refresh_if_due()
        result = self._read()
        if result is None and flight is not None:
            # One disconnected client must not cancel the shared fetch.
            try:
                await asyncio.wait_for(asyncio.shield(asyncio.wrap_future(flight)),
                                       timeout=SNAPSHOT_DEADLINE_SECONDS + 2)
            except asyncio.TimeoutError:
                pass
            result = self._read()
        return result
