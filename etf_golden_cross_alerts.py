"""After-close Discord alerts for simultaneous low-zone MACD and KD crossovers."""

import asyncio
import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from email.errors import HeaderParseError
from email.headerregistry import Address
from time import monotonic
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from account_alert_security import decrypt_webhook
from analyzer import TechnicalAnalyzer
from backtest_market import BACKTEST_WORKERS, closed_market_day, official_stock_month, verified_backtest_sessions
from data_provider import BACKTEST_OHLCV, _bounded_json_get, _complete_backtest_window, _yahoo_backtest_history
from holder_volume_alerts import _invoke
from notifier import DiscordNotifier


LOGGER = logging.getLogger(__name__)
TAIPEI = ZoneInfo("Asia/Taipei")
SCAN_TIME = time(20, 30)
SCAN_TIMES = (SCAN_TIME, time(21), time(21, 30))
SCAN_TIMEOUT_SECONDS = 12 * 60
TERMINAL_STATES = frozenset({"completed_no_signal", "completed_delivered", "market_closed"})
RETRY_STATES = (
    "interrupted", "store_unavailable", "account_unavailable", "webhook_unavailable",
    "delivery_failed", "delivery_in_progress", "market_data_unavailable",
)
SCAN_STATES = TERMINAL_STATES.union(RETRY_STATES, {"running"})
HISTORY_DAYS = 180
RECENT_HISTORY_DAYS = 60
MINIMUM_BARS = 35
OVERSOLD_KD = 20
ETF_CODE = re.compile(r"00[0-9]{2,4}[A-Z]?(?:\.TW|\.TWO)?")
DOMAIN_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?")
EVENT_TICKER_PREFIX = "etf-golden-cross:"


def _is_mailbox(value: str) -> bool:
    if len(value) > 254 or not value.isascii():
        return False
    try:
        address = Address(addr_spec=value)
    except (ValueError, HeaderParseError, IndexError):
        return False
    labels = address.domain.split(".")
    return (
        address.addr_spec == value and 0 < len(address.username) <= 64
        and len(labels) > 1 and all(DOMAIN_LABEL.fullmatch(label) for label in labels)
    )


@dataclass(frozen=True)
class ETFAlertConfig:
    enabled: bool = False
    tickers: tuple[str, ...] = ()
    account_email: str = field(default="", repr=False)
    errors: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.enabled and not self.errors

    @classmethod
    def from_env(cls, env=None):
        env = os.environ if env is None else env
        enabled = env.get("ETF_ALERT_ENABLED", "false").strip().lower()
        if enabled == "false":
            return cls()
        if enabled != "true":
            return cls(errors=("invalid_enabled",))

        codes = [code.strip().upper() for code in env.get("ETF_ALERT_TICKERS", "").split(",")]
        codes = [code for code in codes if code]
        tickers = tuple(dict.fromkeys(code if "." in code else f"{code}.TW" for code in codes))
        account_email = env.get("ETF_ALERT_DISCORD_ACCOUNT_EMAIL", "").strip().lower()
        if not account_email:
            account_email = env.get("ETF_ALERT_EMAIL_TO", "").strip().lower()
        errors = []
        if not codes or any(not ETF_CODE.fullmatch(code) for code in codes):
            errors.append("invalid_tickers")
        elif len(tickers) > 20:
            errors.append("too_many_tickers")
        if not _is_mailbox(account_email):
            errors.append("invalid_account_email")
        return cls(True, tickers, account_email, tuple(errors))


def _taipei_time(now: datetime) -> datetime:
    if now.tzinfo is None:
        return now.replace(tzinfo=TAIPEI)
    return now.astimezone(TAIPEI)


def is_etf_alert_time(now: datetime | None = None) -> bool:
    local = _taipei_time(now or datetime.now(TAIPEI))
    return local.weekday() < 5 and local.time() >= SCAN_TIME


def _scan_slot(now: datetime) -> int:
    return sum(now.time() >= start for start in SCAN_TIMES) - 1


@dataclass(frozen=True)
class GoldenCross:
    market_date: date
    close: float
    macd: float
    signal: float
    k: float
    d: float

    @property
    def j(self) -> float:
        return 3 * self.k - 2 * self.d


def find_golden_cross(frame: pd.DataFrame, market_date: date) -> GoldenCross | None:
    """Evaluate only the completed session and the preceding available bar."""
    try:
        return _evaluate_golden_cross(frame, market_date)
    except ValueError:
        return None


def _evaluate_golden_cross(frame, market_date, sessions=()):
    columns = ["Close", "Low", "High", "Volume"]
    if not isinstance(frame, pd.DataFrame) or len(frame) < MINIMUM_BARS:
        raise ValueError("insufficient ETF data")
    if not isinstance(frame.index, pd.DatetimeIndex) or not set(columns).issubset(frame.columns):
        raise ValueError("invalid ETF data columns")
    if not frame.columns.is_unique or frame.index.hasnans or market_date.weekday() >= 5:
        raise ValueError("invalid ETF data index")

    index = frame.index
    if index.tz is not None:
        index = index.tz_convert(TAIPEI)
    index = index.normalize()
    if not index.is_unique or index.max().date() != market_date:
        raise ValueError("stale or duplicate ETF dates")
    if sessions and tuple(index.sort_values().date[-len(sessions):]) != sessions:
        raise ValueError("ETF data missing verified sessions")

    bars = frame[columns].apply(pd.to_numeric, errors="coerce")
    bars.index = index
    bars = bars.sort_index()
    if not np.isfinite(bars.to_numpy(dtype=float, na_value=np.nan)).all():
        raise ValueError("invalid ETF prices or volumes")
    if ((bars["Low"] <= 0) | (bars["Close"] < bars["Low"]) |
            (bars["Close"] > bars["High"]) | (bars["Volume"] < 0)).any():
        raise ValueError("invalid ETF price range")
    if (bars["Volume"].tail(2) <= 0).any():
        raise ValueError("zero ETF trading volume")
    kd_range = bars["High"].rolling(9).max() - bars["Low"].rolling(9).min()
    if (kd_range.tail(2) <= 0).any():
        raise ValueError("flat ETF KD range")

    indicators = TechnicalAnalyzer.calculate_indicators(bars)
    last_two = indicators[["MACD", "Signal", "K", "D"]].tail(2)
    if not np.isfinite(last_two.to_numpy()).all():
        raise ValueError("invalid ETF indicators")
    previous, current = last_two.iloc[0], last_two.iloc[1]
    if not (previous.MACD <= previous.Signal and current.Signal < current.MACD < 0
            and previous.K <= previous.D < OVERSOLD_KD and current.K > current.D):
        return None
    return GoldenCross(
        market_date, float(bars["Close"].iloc[-1]),
        float(current.MACD), float(current.Signal), float(current.K), float(current.D),
    )


def _etf_market_sessions(market, now):
    if closed_market_day(_bounded_json_get, market, now.date()):
        return ()
    pool = ThreadPoolExecutor(max_workers=BACKTEST_WORKERS)
    try:
        deadline = monotonic() + 18
        recent = verified_backtest_sessions(_bounded_json_get, pool, market, now, 1, 4, deadline,
                                            since=now.date() - timedelta(days=RECENT_HISTORY_DAYS))
        try:
            days = verified_backtest_sessions(_bounded_json_get, pool, market, now, MINIMUM_BARS,
                                              7, deadline, since=now.date() - timedelta(days=HISTORY_DAYS))
        except Exception:
            if len(recent) < MINIMUM_BARS:
                raise
            days = recent
        if days[-1] != now.date():
            raise ValueError("latest ETF session unavailable")
        return days
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


async def load_etf_market_sessions(market, now):
    return await asyncio.wait_for(asyncio.to_thread(_etf_market_sessions, market, now), timeout=24)


def _official_etf_history(pool, ticker, sessions, deadline):
    stock_id, market = ticker.rsplit(".", 1)
    months = list(dict.fromkeys(day.replace(day=1) for day in reversed(sessions)))

    def load_month(month):
        try:
            return official_stock_month(_bounded_json_get, market, stock_id, month)
        except Exception:
            return []  # A missing old month can still allow the verified recent window.

    batches = [pool.submit(load_month, month) for month in months]
    completed, _ = wait(batches, timeout=max(0, deadline - monotonic()))
    rows = [row for batch in batches if batch in completed for row in batch.result()]
    frame = pd.DataFrame(rows, columns=["Date", *BACKTEST_OHLCV])
    frame["Date"] = pd.to_datetime(frame["Date"])
    return frame.set_index("Date")


def _verified_etf_signal(frame, sessions, source, market, now):
    window = _complete_backtest_window(frame, sessions, source, market, now)
    if window is None:
        raise ValueError("incomplete or invalid ETF quote window")
    return _evaluate_golden_cross(window, now.date(), sessions)


def _load_etf_alert_signal(ticker, sessions, now):
    market = ticker.rsplit(".", 1)[1]
    official_source = "tpex" if market == "TWO" else "twse"
    deadline = monotonic() + 38
    recent_start = now.date() - timedelta(days=RECENT_HISTORY_DAYS)
    recent_sessions = tuple(day for day in sessions if day >= recent_start)
    windows = [("full" if sessions != recent_sessions else "recent", sessions)]
    if len(recent_sessions) >= MINIMUM_BARS and recent_sessions != sessions:
        windows.append(("recent", recent_sessions))

    pool = ThreadPoolExecutor(max_workers=BACKTEST_WORKERS)
    try:
        try:
            primary = pool.submit(_yahoo_backtest_history, ticker, "1y").result(timeout=8)
        except Exception:
            primary = pd.DataFrame()
        official = None
        for horizon, days in windows:
            try:
                return _verified_etf_signal(primary, days, "yahoo", market, now)
            except Exception:
                LOGGER.info("etf_golden_cross primary_price_unavailable window=%s", horizon)
            if official is None:
                try:
                    official = _official_etf_history(pool, ticker, sessions, deadline)
                except Exception:
                    official = pd.DataFrame()
            try:
                signal = _verified_etf_signal(official, days, official_source, market, now)
                LOGGER.info("etf_golden_cross official_price_selected market=%s window=%s", market, horizon)
                return signal
            except Exception:
                LOGGER.info("etf_golden_cross official_price_unavailable market=%s window=%s", market, horizon)
        raise ValueError("ETF quote sources did not verify")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


async def load_etf_alert_signal(ticker, sessions, now):
    return await asyncio.to_thread(_load_etf_alert_signal, ticker, sessions, now)


class ETFGoldenCrossMonitor:
    def __init__(self, config: ETFAlertConfig, store, market_loader=load_etf_alert_signal,
                 notifier_factory=DiscordNotifier, *, clock=None, session_loader=load_etf_market_sessions):
        self.config = config
        self.store = store
        self.market_loader = market_loader
        self.notifier_factory = notifier_factory
        self.clock = clock if clock is not None else lambda: datetime.now(TAIPEI)
        self.session_loader = session_loader
        self._lock = asyncio.Lock()

    def _configuration_status(self) -> str:
        if self.config.ready:
            return "ready"
        return "invalid_config" if self.config.errors else "disabled"

    async def _resolve_destination(self) -> tuple[str, tuple[str, str] | None]:
        try:
            user_id = await _invoke(self.store.get_account_user_id_by_email, self.config.account_email)
            if not user_id:
                return "account_unavailable", None
            settings = await _invoke(self.store.get_account_volume_settings, user_id)
        except Exception:
            return "store_unavailable", None
        try:
            webhook = decrypt_webhook(settings.get("webhook_ciphertext") or "")
        except Exception:
            return "webhook_unavailable", None
        return "ready", (user_id, webhook)

    def _log_destination_status(self, status: str) -> None:
        log = LOGGER.info if status in {"ready", "disabled"} else LOGGER.warning
        log("etf_golden_cross destination=%s", status)

    async def check_destination(self) -> dict:
        """Check server-side account configuration without sending any alert."""
        status = self._configuration_status()
        if status == "ready":
            status, _ = await self._resolve_destination()
        self._log_destination_status(status)
        return {"status": status}

    async def status(self) -> dict:
        now = _taipei_time(self.clock())
        status = self._configuration_status()
        if status == "ready":
            if now.weekday() >= 5:
                status = "market_closed"
            else:
                try:
                    recorded = await _invoke(self.store.get_etf_alert_scan_status, now.date().isoformat())
                    status = recorded if recorded in SCAN_STATES else "pending"
                except Exception:
                    status = "store_unavailable"
        return {"status": status, "market_date": now.date().isoformat()}

    async def _deliver(self, user_id: str, webhook: str, ticker: str, signal: GoldenCross) -> str:
        now = _taipei_time(self.clock())
        if now.date() != signal.market_date:
            return "outside_scan_window"
        event_ticker = f"{EVENT_TICKER_PREFIX}{ticker}"
        market_date = signal.market_date.isoformat()
        try:
            claimed = await _invoke(
                self.store.claim_account_volume_event, user_id, event_ticker, market_date, now,
            )
            if not claimed:
                existing = await _invoke(self.store.get_account_volume_event_status, user_id, event_ticker, market_date)
                if existing == "sent":
                    return "already_sent"
                return "delivery_in_progress" if existing == "claimed" else "store_unavailable"
        except Exception:
            LOGGER.warning("etf_golden_cross event_claim_failed")
            return "store_unavailable"

        sent = False
        same_day = _taipei_time(self.clock()).date() == signal.market_date
        if same_day:
            message = "\n".join([
                f"標的：{ticker}",
                f"交易日：{market_date}",
                f"收盤價：{signal.close:.2f}",
                f"MACD：{signal.macd:.4f}　訊號線：{signal.signal:.4f}",
                f"K：{signal.k:.2f}　D：{signal.d:.2f}　J：{signal.j:.2f}",
            ])
            try:
                sent = bool(await _invoke(
                    self.notifier_factory(webhook).send_alert, "ETF 低檔黃金交叉通知", message, "success",
                ))
            except Exception:
                pass

        state = "sent" if sent else "failed"
        try:
            await _invoke(
                self.store.finish_account_volume_event, user_id, event_ticker, market_date,
                state, _taipei_time(self.clock()), now,
            )
        except Exception:
            LOGGER.warning("etf_golden_cross event_update_failed delivery=%s", state)
            return "store_unavailable"
        if not same_day:
            return "outside_scan_window"
        return "sent" if sent else "delivery_failed"

    async def _scan(self, now, results) -> str:
        deadline = monotonic() + SCAN_TIMEOUT_SECONDS
        markets = sorted({ticker.rsplit(".", 1)[1] for ticker in self.config.tickers})
        loaded = await asyncio.gather(*(self.session_loader(market, now) for market in markets),
                                      return_exceptions=True)
        sessions = dict(zip(markets, loaded))
        if all(days == () for days in loaded):
            return "market_closed"

        destination_status, destination = await self._resolve_destination()
        self._log_destination_status(destination_status)
        if destination is None:
            return destination_status
        user_id, webhook = destination

        failures = set()
        for ticker in self.config.tickers:
            if _taipei_time(self.clock()).date() != now.date() or monotonic() >= deadline:
                return "interrupted"
            market = ticker.rsplit(".", 1)[1]
            days = sessions[market]
            if days == ():
                continue
            results["checked"] += 1
            try:
                event = f"{EVENT_TICKER_PREFIX}{ticker}"
                existing = await _invoke(self.store.get_account_volume_event_status, user_id, event, now.date().isoformat())
            except Exception:
                results["failed"] += 1
                return "store_unavailable"
            if existing == "sent":
                results["suppressed"] += 1
                continue

            if not isinstance(days, tuple) or len(days) < MINIMUM_BARS or days[-1] != now.date():
                results["failed"] += 1
                failures.add("market_data_unavailable")
                LOGGER.warning("etf_golden_cross session_proof_unavailable market=%s", market)
                continue
            try:
                signal = await asyncio.wait_for(self.market_loader(ticker, days, now), timeout=45)
            except Exception:
                results["failed"] += 1
                failures.add("market_data_unavailable")
                LOGGER.warning("etf_golden_cross history_unavailable")
                continue
            if signal is None:
                if existing == "claimed":
                    results["failed"] += 1
                    failures.add("delivery_in_progress")
                continue
            results["matched"] += 1
            delivery = await self._deliver(user_id, webhook, ticker, signal)
            if delivery == "outside_scan_window":
                return "interrupted"
            if delivery == "store_unavailable":
                results["failed"] += 1
                return "store_unavailable"
            if delivery == "sent":
                results["sent"] += 1
            elif delivery == "already_sent":
                results["suppressed"] += 1
            else:
                results["failed"] += 1
                failures.add(delivery)

        if _taipei_time(self.clock()).date() != now.date():
            return "interrupted"
        if failures:
            return next(state for state in RETRY_STATES if state in failures)
        return "completed_delivered" if results["sent"] or results["suppressed"] else "completed_no_signal"

    async def run(self) -> dict:
        now = _taipei_time(self.clock())
        results = {"checked": 0, "matched": 0, "sent": 0, "failed": 0, "suppressed": 0}
        status = self._configuration_status()
        if status != "ready":
            return {"status": status, **results}
        if not is_etf_alert_time(now):
            return {"status": "outside_scan_window", **results}
        if self._lock.locked():
            return {"status": "running", **results}

        day = now.date().isoformat()
        slot = _scan_slot(now)
        async with self._lock:
            try:
                claimed = await _invoke(self.store.claim_etf_alert_scan, day, slot, now)
            except Exception:
                LOGGER.warning("etf_golden_cross scan_claim_failed")
                return {"status": "store_unavailable", **results}
            if not claimed:
                current = await self.status()
                return {"status": current["status"] if current["market_date"] == day else "interrupted", **results}

            status = await self._scan(now, results)
            try:
                await _invoke(self.store.finish_etf_alert_scan, day, slot, status, _taipei_time(self.clock()))
            except Exception:
                LOGGER.warning("etf_golden_cross scan_update_failed")
                status = "store_unavailable"
        LOGGER.info("etf_golden_cross date=%s status=%s counts=%s", now.date(), status, results)
        return {"status": status, **results}


async def _run_once(*, check: bool = False) -> int:
    from async_data_provider import close_async_provider
    from database import Database

    config = ETFAlertConfig.from_env()
    if config.errors:
        LOGGER.warning("etf_golden_cross configuration_invalid reasons=%s", config.errors)
        return 1
    if not config.enabled:
        LOGGER.info("etf_golden_cross status=disabled")
        return 0
    try:
        store = Database()
    except Exception:
        LOGGER.warning("etf_golden_cross destination=store_unavailable")
        return 1
    monitor = ETFGoldenCrossMonitor(config, store)
    try:
        result = await (monitor.check_destination() if check else monitor.run())
    finally:
        await close_async_provider()
    if result["status"] in ("disabled", "outside_scan_window"):
        LOGGER.info("etf_golden_cross status=%s", result["status"])
    return int(result["status"] not in TERMINAL_STATES.union({"ready", "outside_scan_window"}))


if __name__ == "__main__":
    from argparse import ArgumentParser
    from dotenv import load_dotenv

    parser = ArgumentParser(description="Run the ETF Discord alert or check its stored destination.")
    parser.add_argument("--check", action="store_true", help="Verify the destination without sending.")
    args = parser.parse_args()
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    raise SystemExit(asyncio.run(_run_once(check=args.check)))
