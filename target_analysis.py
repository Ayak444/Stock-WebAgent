"""Batch stock analysis shared by the API and scheduled jobs."""

import asyncio
import logging

import pandas as pd

from analyzer import TechnicalAnalyzer
from route_gateway import AIUnavailable


logger = logging.getLogger(__name__)
HISTORY_DAYS = 180
DEEP_TARGET_LIMIT = 5


def _result(target, price, evaluation):
    cost = target.cost
    return {
        "name": target.name, "ticker": target.id,
        "price": round(price, 2), "score": evaluation["score"],
        "advice": evaluation["advice"],
        "pl": round((price - cost) / cost * 100, 2) if cost > 0 else 0,
        "valuation": evaluation["valuation"], "signals": evaluation["signals"],
        "exit": evaluation["exit_note"], "sl": evaluation["stop_loss"],
    }


def _failure(target, error=None):
    return {
        "name": target.name, "ticker": target.id, "price": 0, "score": 0,
        "advice": "資料讀取失敗" if error is None else "運算錯誤",
        "pl": 0, "valuation": "無數據",
        "signals": ["無法取得歷史資料" if error is None else f"例外: {str(error)[:80]}"],
        "exit": "-", "sl": 0,
    }


async def _fetch_batch(provider, targets):
    tickers = list(dict.fromkeys(target.id for target in targets))
    tasks = []
    try:
        tasks.append(asyncio.create_task(provider.get_chip_data()))
        tasks.append(asyncio.create_task(provider.get_fx_status()))
        for ticker in tickers:
            tasks.append(asyncio.create_task(provider.get_stock_history(ticker, days=HISTORY_DAYS)))
        chip, fx, *frames = await asyncio.gather(*tasks)
    except BaseException:
        # gather propagates the first failure while its siblings may still be running.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return chip, fx, dict(zip(tickers, frames))


async def _news_titles(fetch_news):
    try:
        news = await asyncio.to_thread(fetch_news, limit_per_source=3)
        return "\n".join(str(item.get("title", ""))[:500] for item in news[:5])
    except Exception:
        return "News unavailable"


def _indicators(last, price):
    defaults = {
        "MA5": price, "MA20": price, "MA60": price, "RSI": 50,
        "MACD": 0, "Signal": 0, "K": 50, "D": 50, "Volume": 0,
    }
    return {key: float(last.get(key, default)) for key, default in defaults.items()}


async def _route_advice(mode, index, deep_analysis, ticker, indicators, news, evaluation):
    route = {"requested": mode, "used": False, "reason": "quick"}
    if mode == "deep":
        if index >= DEEP_TARGET_LIMIT:
            route["reason"] = "budget_limit"
        elif deep_analysis is None:
            route["reason"] = "unavailable"
        else:
            try:
                analysis = await asyncio.to_thread(deep_analysis, ticker, indicators, news)
                evaluation = {**evaluation, "advice": analysis["advice"], "score": analysis["score"]}
                route.update(used=True, reason="success")
            except AIUnavailable as exc:
                if exc.retry_after is None:
                    route["reason"] = "ai_failed_using_technical"
                else:
                    route.update(reason=exc.code, retry_after=exc.retry_after)
            except Exception:
                route["reason"] = "ai_failed_using_technical"
    return evaluation, route


def _institutional(data, frame):
    return {
        "available": bool(data),
        "used_in_score": bool(data and data.get("as_of") == pd.Timestamp(frame.index[-1]).date().isoformat()),
        **(data or {"reason": "official_data_unavailable"}),
    }


async def analyze_targets_async(
    targets, mode="quick", *, provider, evaluate, fetch_news, deep_analysis, audit
):
    """Use the same daily close as the indicators. A missing deep_analysis disables AI."""
    targets = tuple(targets)
    chip, (fx_val, fx_note), histories = await _fetch_batch(provider, targets)
    news = await _news_titles(fetch_news) if mode == "deep" and deep_analysis is not None else ""
    prepared = {}
    results = []
    consecutive_errors = 0
    for index, target in enumerate(targets):
        frame = histories[target.id]
        try:
            if frame.empty:
                results.append({**_failure(target), "route": frame.attrs.get("route", {})})
                continue

            # Indicators belong to a ticker, whereas each position has its own cost and shares.
            if target.id not in prepared:
                prepared[target.id] = TechnicalAnalyzer.calculate_indicators(frame)
            enriched = prepared[target.id]
            last = enriched.iloc[-1]
            price = float(last["Close"])
            indicators = _indicators(last, price)
            evaluation = evaluate(
                target.id, enriched, chip, fx_val, target.cost, target.shares, indicators_ready=True
            )
            evaluation, route = await _route_advice(
                mode, index, deep_analysis, target.id, indicators, news, evaluation
            )
            audit("analysis", "ai" if route["used"] else "technical", route["reason"])
            results.append({
                **_result(target, price, evaluation),
                "route": frame.attrs.get("route", {}),
                "ai_route": route,
                "institutional": _institutional(chip.get(target.id), frame),
            })
            consecutive_errors = 0
        except Exception as exc:
            consecutive_errors += 1
            if consecutive_errors >= 3:
                logger.error("全域例外熔斷：連續 %s 次出現異常，中止分析。", consecutive_errors)
                raise Exception(f"Circuit Breaker triggered: {exc}") from exc
            logger.exception("分析 %s 出現異常", target.id)
            results.append(_failure(target, exc))
    return results, fx_note


def analyze_targets(targets, *, provider, evaluate):
    """Legacy synchronous jobs prefer a real-time quote over the strategy price."""
    chip = provider.get_chip_data()
    fx_val, fx_note = provider.get_fx_status()
    results = []
    for target in targets:
        try:
            frame = provider.get_stock_history(target.id, days=HISTORY_DAYS)
            if frame.empty:
                results.append(_failure(target))
                continue
            quote = provider.get_realtime_price(target.id)
            evaluation = evaluate(target.id, frame, chip, fx_val, target.cost, target.shares)
            results.append(_result(target, quote or evaluation["price"], evaluation))
        except Exception as exc:
            logger.exception("分析 %s 出現異常", target.id)
            results.append(_failure(target, exc))
    return results, fx_note
