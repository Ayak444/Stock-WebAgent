"""Public market context, calendar and individual stock snapshots."""
import asyncio
import logging

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import JSONResponse

from insight_bootstrap import load_build, load_disk, load_handoff, save_disk
from insight_cache import OverviewCache
from market_heatmap import Period, heatmap
from market_insights import market_insights

logger = logging.getLogger(__name__)
router = APIRouter()
overview_cache = OverviewCache(
    lambda: market_insights.overview(),
    bootstrap={"disk": load_disk, "build": load_build, "handoff": load_handoff},
    persist=save_disk, quote_cache=market_insights.quote_cache,
)


@router.get("/api/market-insights")
async def get_market_insights(cached_only: bool = False):
    """Return industry leaders and the five most-mentioned recent stocks."""
    if cached_only:
        snapshot = overview_cache.cached_only()
        if snapshot is None:
            return Response(status_code=204)
        snapshot.pop("_quote_snapshot", None)
        return snapshot
    result = await overview_cache.get()
    if result is None:
        return JSONResponse(status_code=503, content={
            "status": "unavailable", "message": "市場洞察暫時無法取得，請稍後重試。",
        })
    meta = result.pop("_quote_snapshot", None)
    if meta is not None:
        result["data"]["quote_snapshot"] = meta
    return result


@router.get("/api/market-heatmap")
def get_market_heatmap(period: Period = "1d"):
    """Official common-stock market caps and unadjusted close-to-close returns."""
    try:
        return JSONResponse(heatmap(market_insights, period))
    except TimeoutError:
        return JSONResponse({"status": "unavailable", "message": "行情更新中，請稍後重試。"},
                            status_code=503)


@router.get("/api/market-calendar")
async def get_market_calendar():
    data = await asyncio.to_thread(market_insights.calendar)
    return {"status": "partial" if data["unavailable_sources"] else "success", "data": data}


@router.get("/api/market-insights/major-holders/{ticker}")
async def get_major_holders(ticker: str):
    """Analyze the latest TDCC ownership distribution for one security."""
    try:
        data = await asyncio.to_thread(market_insights.major_holders, ticker)
        return {"status": "success", "data": data}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        logger.exception("大戶持股資料讀取失敗")
        raise HTTPException(status_code=502, detail="集保資料目前無法取得，請稍後再試") from exc


@router.get("/api/market-insights/stock-snapshot/{ticker}")
async def get_stock_snapshot(ticker: str):
    """Return one stock's price, industry, ownership, and news context."""
    try:
        snapshot = await asyncio.to_thread(market_insights.stock_snapshot, ticker)
    except ValueError:
        return JSONResponse(
            status_code=400,
            content={
                "status": "error",
                "code": "invalid_ticker",
                "message": "請輸入有效的台股代號，例如 2330、2330.TW 或 6488.TWO",
            },
        )
    except Exception:
        logger.exception("個股決策摘要建立失敗")
        return JSONResponse(
            status_code=503,
            content={
                "status": "unavailable",
                "code": "snapshot_unavailable",
                "message": "個股決策摘要目前無法取得，請稍後再試",
            },
        )

    if snapshot["status"] == "unavailable":
        return JSONResponse(status_code=503, content=snapshot)
    return snapshot
