"""Public price-inspector snapshots and client-supplied assumptions."""
import asyncio
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from valuation_service import calculate_valuation, valuation_service

router = APIRouter()


class ValuationAssumptionsRequest(BaseModel):
    current_pe: dict | None = None
    scenarios: list[dict] | None = None


@router.get("/api/valuation/{ticker}")
async def get_valuation(ticker: str):
    try:
        result = await asyncio.to_thread(valuation_service.snapshot, ticker)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result["request_id"] = str(uuid4())
    return JSONResponse(status_code=503 if result["status"] == "unavailable" else 200, content=result)


@router.post("/api/valuation/{ticker}/assumptions")
async def post_valuation_assumptions(ticker: str, body: ValuationAssumptionsRequest):
    try:
        result = await asyncio.to_thread(valuation_service.snapshot, ticker)
        computed = calculate_valuation(result, body.current_pe, body.scenarios)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result["data"].update(computed)
    result["request_id"] = str(uuid4())
    return JSONResponse(status_code=503 if result["status"] == "unavailable" else 200, content=result)
