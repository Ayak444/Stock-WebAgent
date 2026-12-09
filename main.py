import os
from dotenv import load_dotenv
load_dotenv()

import json
import re
import traceback
import asyncio
import logging
import pandas as pd
import requests as http_requests
from datetime import datetime, timezone, timedelta
from contextlib import asynccontextmanager
from ipaddress import ip_address
from uuid import uuid4
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Query, Request, Response, Depends
from pydantic import BaseModel
from urllib.parse import urlsplit
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

# 新的核心模塊
from cache_layer import cache_manager
from route_gateway import ai_caller, ai_gateway, audit, DEFAULT_GROQ_MODEL, AIUnavailable
from async_data_provider import get_async_provider, close_async_provider
from task_queue import job_runner
from websocket_system import ws_manager, msg_handler, initialize_websocket_system, shutdown_websocket_system
# 原有模塊
from routing_policy import get_sentiment_analysis
from sentiment_service import sentiment_service
from models import (
    TargetItem, AnalyzeRequest, ChatRequest, NewsRequest,
    BacktestRequest, NewsSourceRequest, StockTarget, SentimentResponse,
    ScreenerAnalyzeRequest, SyncPortfolioRequest, StressTestRecordRequest,
    TradeRequest, AuthRequest
)
from data_provider import DataProvider
from analyzer import TechnicalAnalyzer
from strategy import StrategyEngine
from news_crawler import NewsCrawler
from database import Database, DuplicateEmailError, RegistrationStoreError, AccountAlertStoreError, VirtualTradeRejected
from backtest import Backtester, SUPPORTED_BACKTEST_DAYS
from screener_engine import analyze_related_stocks
from market_insights import market_insights, recent_unique_news
from valuation_service import valuation_service, calculate_valuation
from notifier import DiscordNotifier
from volume_alerts import AccountVolumeAlertConfig, AccountVolumeAlertMonitor, should_startup_catchup
from etf_golden_cross_alerts import ETFAlertConfig, ETFGoldenCrossMonitor, SCAN_TIMES, is_etf_alert_time
from account_alert_security import (SESSION_COOKIE, SESSION_AGE_SECONDS, issue_session,
                                    read_session, encrypt_webhook)
from account_alert_security import decrypt_webhook
from holder_volume_alerts import parse_alert_tickers
from holder_volume_alerts import (
    HolderAlertConfig,
    HolderVolumeAlertMonitor,
)

def extract_json_object(text: str) -> str:
    """Extracts the first valid JSON object from a string using brace counting."""
    start_idx = text.find('{')
    if start_idx == -1: return ""
    
    brace_count = 0
    for i in range(start_idx, len(text)):
        if text[i] == '{': brace_count += 1
        elif text[i] == '}':
            brace_count -= 1
            if brace_count == 0:
                return text[start_idx:i+1]
    return ""

# 設置日誌
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


MAIAGENT_API_KEY = (
    os.environ.get("GROQ_API_KEY", "")
    or os.environ.get("MAIAGENT_API_KEY", "")
)
MAIAGENT_CHATBOT_ID = os.environ.get("MAIAGENT_CHATBOT_ID", "")
MAIAGENT_WEBCHAT_ID = os.environ.get("MAIAGENT_WEBCHAT_ID", "")
MAIAGENT_BASE_URL = "https://api.maiagent.ai/api"

# 舊版 MaiAgentClient（保留以支持舊 API）
class MaiAgentClient:
    def __init__(self, api_key: str, chatbot_id: str, webchat_id: str):
        self.api_key = api_key
        self.base_url = "https://api.groq.com/openai/v1"
        self.headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json"
        }
        self.enabled = bool(api_key)

    def create_conversation(self) -> str:
        return "groq-session"

    def send_message(self, content: str, conversation_id: str = None) -> str:
        url = "https://api.groq.com/openai/v1/chat/completions"
        payload = {
            "model": DEFAULT_GROQ_MODEL,
            "messages": [
                {"role": "user", "content": content}
            ],
            "temperature": 0.2
        }

        return ai_gateway.complete(payload)

    def chat(self, user_message: str, conversation_id: str = None) -> dict:
        try:
            if not conversation_id:
                conversation_id = self.create_conversation()
            reply = self.send_message(user_message, conversation_id)
            return {
                "status": "success",
                "reply": reply,
                "conversation_id": conversation_id
            }
        except AIUnavailable as exc:
            error = exc
        except http_requests.exceptions.Timeout:
            error = AIUnavailable("ai_timeout")
        except http_requests.exceptions.RequestException:
            error = AIUnavailable("ai_network_error")
        except Exception:
            error = AIUnavailable("ai_unavailable")
        return error.response()

    async def send_message_async(self, content: str, conversation_id: str = None) -> str:
        return await asyncio.to_thread(self.send_message, content, conversation_id)

    async def chat_async(self, user_message: str, conversation_id: str = None) -> dict:
        return await asyncio.to_thread(self.chat, user_message, conversation_id)

mai_client = MaiAgentClient(MAIAGENT_API_KEY, MAIAGENT_CHATBOT_ID, MAIAGENT_WEBCHAT_ID)


async def _bind_ai_caller(request: Request):
    try:
        user_id = read_session(request.cookies.get(SESSION_COOKIE))
    except RuntimeError:
        user_id = None
    if isinstance(user_id, str) and user_id:
        identity = ("account", user_id)
    else:
        # The ASGI server decides whether to trust any configured reverse proxy.
        try:
            address = ip_address(request.client.host) if request.client else None
        except ValueError:
            address = None
        identity = ("peer", str(getattr(address, "ipv4_mapped", None) or address or "unknown"))
    token = ai_caller.set(identity)
    try:
        yield
    finally:
        ai_caller.reset(token)


def _ai_preflight():
    if mai_client.enabled:
        try:
            ai_gateway.admit_request()
        except AIUnavailable as exc:
            return exc
    return None


def _ai_http_result(result):
    if "retry_after" in result:
        return JSONResponse(status_code=429, content=result,
                            headers={"Retry-After": str(result["retry_after"])})
    return result


async def _admit_direct_ai(_caller=Depends(_bind_ai_caller)):
    denied = _ai_preflight()
    if denied:
        raise HTTPException(status_code=429, detail=denied.response(),
                            headers={"Retry-After": str(denied.retry_after)})

# 後台任務調度器
scheduler = None
try:
    from apscheduler.schedulers.background import BackgroundScheduler
    scheduler = BackgroundScheduler(timezone='Asia/Taipei')
except ImportError:
    pass


def _daily_market_targets():
    return [
        StockTarget("2330.TW", "台積電", "台股", 0, 0),
        StockTarget("0050.TW", "元大台灣50", "ETF", 0, 0),
    ]


async def daily_analysis_task_async():
    results, _ = await _analyze_targets_async(_daily_market_targets())
    await asyncio.to_thread(db.save_market_analysis, results)
    desc = notifier.format_analysis(results)
    notifier.send(f"📊 每日台股分析 {datetime.now().strftime('%Y-%m-%d')}", desc)


async def _load_holder_alert_market(ticker: str):
    provider = await get_async_provider()
    return await provider.get_stock_history(ticker, days=60)


async def run_holder_alert_monitor():
    return await holder_alert_monitor.run(trigger="scheduled")


async def run_holder_alert_startup_catchup():
    return await holder_alert_monitor.run(trigger="startup_catchup")

async def run_volume_alert_monitor():
    return await volume_alert_monitor.run(trigger="scheduled")

async def run_volume_alert_startup_catchup():
    return await volume_alert_monitor.run(trigger="startup_catchup")

@asynccontextmanager
async def lifespan(app: FastAPI):
    # 初始化資料庫連線與 WebSocket 系統 (需在任務隊列前完成)
    async_provider = await get_async_provider()
    await initialize_websocket_system(async_provider)
    logger.info("✓ WebSocket 實時推送已啟動")

    # 啟動異步任務隊列
    await job_runner.start()
    logger.info("✓ 異步任務隊列已啟動")
    
    # 啟動定時任務
    job_runner.schedule_daily(
        "daily_analysis",
        "每日股票與資產配置分析",
        daily_analysis_task_async,
        hour=22,  # 晚上 10 點發送
        minute=0
    )
    
    # 舊 backtest_results 不含窗口/成本/資料來源，不能用於可信回測。

    if holder_alert_config.ready:
        job_runner.schedule_daily(
            "holder_volume_alerts",
            "大戶增持與量能放大監控",
            run_holder_alert_monitor,
            hour=20,
            minute=30,
            timezone_name="Asia/Taipei",
        )
        if await holder_alert_monitor.needs_startup_catchup():
            await job_runner.run_high_priority(
                "大戶增持與量能放大監控（啟動補跑）",
                run_holder_alert_startup_catchup,
            )
    
    if volume_alert_config.ready:
        job_runner.schedule_daily(
            "daily_volume_alerts", "台股當日成交量放大監控",
            run_volume_alert_monitor, hour=20, minute=30,
            timezone_name="Asia/Taipei",
        )
        if should_startup_catchup():
            await job_runner.run_high_priority(
                "台股當日成交量放大監控（啟動補跑）",
                run_volume_alert_startup_catchup,
            )

    if etf_alert_config.ready:
        for slot, start in enumerate(SCAN_TIMES):
            job_runner.schedule_daily(
                f"daily_etf_golden_cross_{slot}", "ETF 低檔黃金交叉 Discord 通知",
                etf_alert_monitor.run, hour=start.hour, minute=start.minute,
                timezone_name="Asia/Taipei",
            )
        if is_etf_alert_time():
            await job_runner.run_high_priority(
                "ETF 低檔黃金交叉 Discord 通知（啟動補跑）", etf_alert_monitor.run,
            )
        else:
            await job_runner.run_background(
                "驗證 ETF Discord 通知設定", etf_alert_monitor.check_destination,
            )
    elif etf_alert_config.errors:
        logger.warning("etf_golden_cross configuration_invalid reasons=%s", etf_alert_config.errors)

    logger.info("✓ 定時任務已排程（每日 22:00；監控視設定啟用）")
    
    yield
    
    # 清理
    await job_runner.stop()
    await shutdown_websocket_system()
    await close_async_provider()
    logger.info("✓ 應用清理完成")

app = FastAPI(title="台股智能分析 API", version="4.0（多代理升級版）", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

db = Database()
notifier = DiscordNotifier()
holder_alert_config = HolderAlertConfig.from_env()
holder_alert_monitor = HolderVolumeAlertMonitor(
    holder_alert_config,
    db,
    market_insights.holder_rows,
    _load_holder_alert_market,
    notifier,
)
volume_alert_config = AccountVolumeAlertConfig.from_env()
volume_alert_monitor = AccountVolumeAlertMonitor(volume_alert_config, db, _load_holder_alert_market)

etf_alert_config = ETFAlertConfig.from_env()
etf_alert_monitor = ETFGoldenCrossMonitor(etf_alert_config, db)

async def _analyze_targets_async(targets, mode="quick"):
    """
    異步目標分析 - 使用新的多代理系統
    並行獲取數據、計算指標、執行 AI 分析
    """
    async_provider = await get_async_provider()
    
    # 並行獲取籌碼、匯率和所有股票的歷史數據
    chip_task = asyncio.create_task(async_provider.get_chip_data())
    fx_task = asyncio.create_task(async_provider.get_fx_status())
    
    # 為所有目標並行獲取歷史數據
    history_tasks = {
        t.id: asyncio.create_task(async_provider.get_stock_history(t.id, days=180))
        for t in {t.id: t for t in targets}.values()
    }

    # 等待所有初始任務完成
    chip = await chip_task
    fx_val, fx_note = await fx_task
    histories = dict(zip(history_tasks, await asyncio.gather(*history_tasks.values())))
    news_text = ""
    if mode == "deep" and mai_client.enabled:
        try:
            news_list = (await asyncio.to_thread(NewsCrawler.fetch_all, limit_per_source=3))[:5]
            news_text = "\n".join(str(n.get("title", ""))[:500] for n in news_list)
        except Exception:
            news_text = "News unavailable"

    results = []
    consecutive_errors = 0

    for index, t in enumerate(targets):
        df = histories[t.id]
        try:
            if df.empty:
                results.append({
                    "name": t.name, "ticker": t.id, "price": 0,
                    "score": 0, "advice": "資料讀取失敗", "pl": 0,
                    "valuation": "無數據", "signals": ["無法取得歷史資料"],
                    "exit": "-", "sl": 0, "route": df.attrs.get("route", {})
                })
                continue

            # 計算技術指標
            df_with_indicators = TechnicalAnalyzer.calculate_indicators(df)
            last = df_with_indicators.iloc[-1]
            price = float(last['Close'])
            
            # 組合技術指標數據
            indicators = {
                'MA5': float(last.get('MA5', price)),
                'MA20': float(last.get('MA20', price)),
                'MA60': float(last.get('MA60', price)),
                'RSI': float(last.get('RSI', 50)),
                'MACD': float(last.get('MACD', 0)),
                'Signal': float(last.get('Signal', 0)),
                'K': float(last.get('K', 50)),
                'D': float(last.get('D', 50)),
                'Volume': float(last.get('Volume', 0))
            }

            # 獲取實時價格
            final_price = price  # Same dated daily bar as indicators.

            # 傳統策略評估（快速通道）
            eval_result = StrategyEngine.evaluate(
                t.id, df_with_indicators, chip, fx_val, t.cost, t.shares
            )

            # 獲取新聞進行多代理分析
            combined_advice, combined_score = eval_result['advice'], eval_result['score']
            ai_route = {"requested": mode, "used": False, "reason": "quick"}
            if mode == "deep":
                ai_route["reason"] = "budget_limit" if index >= 5 else "unavailable"
                if index < 5 and mai_client.enabled:
                    try:
                        from routing_policy import deep_analysis
                        analysis = await asyncio.to_thread(deep_analysis, t.id, indicators, news_text)
                        combined_advice, combined_score = analysis["advice"], analysis["score"]
                        ai_route.update(used=True, reason="success")
                    except AIUnavailable as exc:
                        if exc.retry_after is None:
                            ai_route["reason"] = "ai_failed_using_technical"
                        else:
                            ai_route.update(reason=exc.code, retry_after=exc.retry_after)
                    except Exception:
                        ai_route["reason"] = "ai_failed_using_technical"
            audit("analysis", "ai" if ai_route["used"] else "technical", ai_route["reason"])

            pl = round((final_price - t.cost) / t.cost * 100, 2) if t.cost > 0 else 0
            results.append({
                "name": t.name, "ticker": t.id,
                "price": round(final_price, 2), "score": combined_score,
                "advice": combined_advice, "pl": pl,
                "valuation": eval_result['valuation'],
                "signals": eval_result['signals'],
                "exit": eval_result['exit_note'],
                "sl": eval_result['stop_loss'],
                "route": df.attrs.get("route", {}), "ai_route": ai_route,
                "institutional": {"available": bool(chip.get(t.id)),
                                  "used_in_score": bool(chip.get(t.id) and chip[t.id].get("as_of") == pd.Timestamp(df.index[-1]).date().isoformat()),
                                  **(chip.get(t.id) or {"reason": "official_data_unavailable"})}
            })
            consecutive_errors = 0

        except Exception as e:
            consecutive_errors += 1
            if consecutive_errors >= 3:
                logger.error(f"全域例外熔斷：連續 {consecutive_errors} 次出現異常，中止分析。")
                raise Exception(f"Circuit Breaker triggered: {e}")
            logger.error(f"分析 {t.id} 出現異常: {e}")
            traceback.print_exc()
            results.append({
                "name": t.name, "ticker": t.id, "price": 0,
                "score": 0, "advice": "運算錯誤", "pl": 0,
                "valuation": "無數據", "signals": [f"例外: {str(e)[:80]}"],
                "exit": "-", "sl": 0
            })
    
    return results, fx_note


def _analyze_targets(targets):
    """
    同步版本（保留以支持舊 API）
    使用傳統的同步調用
    """
    chip = DataProvider.get_chip_data()
    fx_val, fx_note = DataProvider.get_fx_status()
    results = []
    for t in targets:
        try:
            df = DataProvider.get_stock_history(t.id, days=180)
            if df.empty:
                results.append({
                    "name": t.name, "ticker": t.id, "price": 0,
                    "score": 0, "advice": "資料讀取失敗", "pl": 0,
                    "valuation": "無數據", "signals": ["無法取得歷史資料"],
                    "exit": "-", "sl": 0
                })
                continue
            rt_price = DataProvider.get_realtime_price(t.id)
            eval_result = StrategyEngine.evaluate(
                t.id, df, chip, fx_val, t.cost, t.shares
            )
            price = rt_price or eval_result['price']
            pl = round((price - t.cost) / t.cost * 100, 2) if t.cost > 0 else 0
            results.append({
                "name": t.name, "ticker": t.id,
                "price": round(price, 2), "score": eval_result['score'],
                "advice": eval_result['advice'], "pl": pl,
                "valuation": eval_result['valuation'],
                "signals": eval_result['signals'],
                "exit": eval_result['exit_note'],
                "sl": eval_result['stop_loss']
            })
        except Exception as e:
            traceback.print_exc()
            results.append({
                "name": t.name, "ticker": t.id, "price": 0,
                "score": 0, "advice": "運算錯誤", "pl": 0,
                "valuation": "無數據", "signals": [f"例外: {str(e)[:80]}"],
                "exit": "-", "sl": 0
            })
    return results, fx_note

def _extract_screener_prompt_payload(message: str):
    if not message:
        return None
    if "深度關聯分析" not in message or "使用者勾選的篩選條件為" not in message:
        return None

    targets = []
    filters = []

    m_targets = re.search(r"分析：(.+?)。", message, re.DOTALL)
    if m_targets:
        targets = [x.strip() for x in m_targets.group(1).split(",") if x.strip()]

    m_filters = re.search(r"使用者勾選的篩選條件為：(.+?)。", message, re.DOTALL)
    if m_filters:
        filters = [x.strip() for x in m_filters.group(1).split(",") if x.strip()]

    if not targets or not filters:
        return None
    return {"targets": targets, "filters": filters}

def _to_legacy_screener_shape(items: list):
    out = []
    for item in items:
        target = item.get("target", {})
        supply = item.get("supply_chain", {})
        supply_lines = [
            f"上游: {'、'.join(supply.get('upstream', [])) or '無'}",
            f"中游: {'、'.join(supply.get('midstream', [])) or '無'}",
            f"下游: {'、'.join(supply.get('downstream', [])) or '無'}",
        ]
        matched = []
        for s in item.get("evaluated_stocks", []):
            reasons = s.get("tags", [])
            main_force = s.get("main_force", {})
            mf_text = ""
            if main_force:
                mf_text = (
                    f"｜主力:{main_force.get('bias', '無法判斷')}"
                    f"({main_force.get('score', 0)}/100)"
                )
            matched.append({
                "name": f"{s.get('ticker', '')} {s.get('name', '')}".strip(),
                "reason": (
                    f"近5日漲跌 {s.get('pct_5d', 0)}%，現價 {s.get('price', 0)}；"
                    f"條件：{'、'.join(reasons) if reasons else '無特殊標籤'}{mf_text}"
                )
            })
        out.append({
            "target": f"{target.get('ticker', '')} {target.get('name', '')}".strip(),
            "group": item.get("group", "未分類"),
            "concepts": item.get("concepts", []),
            "supply_chain": supply_lines,
            "filtered_stocks": matched
        })
    return out

def _ai_enrich_relation_profile(ticker: str, name: str, industry: str):
    if not mai_client.enabled:
        return None

    # 1. 攔截器：瞬間從 Yahoo Finance 抓取該標的最新新聞
    recent_news = []
    try:
        url = f"https://query2.finance.yahoo.com/v1/finance/search?q={ticker}&newsCount=5"
        headers = {"User-Agent": "Mozilla/5.0"}
        r = http_requests.get(url, headers=headers, timeout=5)
        data = r.json()
        if "news" in data:
            recent_news = [str(item["title"])[:500] for item in data["news"][:5] if item.get("title")]
    except Exception:
        logger.warning("screener_ai_news_unavailable")

    news_text = "\n".join([f"- {title}" for title in recent_news]) if recent_news else "近期無重大新聞"

    # 2. 組合新聞與思考鏈的 Prompt
    prompt = (
        "你是一位資深的台股產業研究員，擅長挖掘隱藏供應鏈與最新市場題材。\n"
        f"請針對標的「{ticker} {name[:200]}」進行深度分析，並參考以下最新新聞動態來定義其最新概念標籤：\n"
        f"【近期新聞】：\n{news_text}\n\n"
        "請依照以下步驟思考：\n"
        "1. 識別該公司的核心營收來源。\n"
        "2. 判斷其在產業鏈中的位置（上/中/下游）。\n"
        "3. 找出與該公司業務高度連動的真實台股標的。\n"
        "4. 根據近期新聞與科技趨勢，標記其所屬概念。\n\n"
        "【嚴格規定】\n"
        "1. 只能輸出合法 JSON 格式，絕對不可包含任何 Markdown 標記 (如 ```json) 或其他廢話。\n"
        '2. 格式：{"name":"公司中文簡稱","group":"精確產業族群","concepts":["概念1","概念2"],"related":["2330.TW"],"supply_chain":{"upstream":["2303.TW"],"midstream":["xxxx.TW"],"downstream":["xxxx.TW"]}}\n'
        "3. name、group 與 concepts 絕對不可留空或填未分類。若缺乏資訊請根據常理推斷。\n"
        "4. related 與 supply_chain 內只能填寫真實存在的台股代號 (4碼+.TW 或 .TWO，如 2330.TW)。\n"
    )
    
    result = mai_client.chat(prompt)
    if result.get("status") != "success":
        return None
        
    text = (result.get("reply") or "").strip()
    
    # 3. 雙重去殼法：強制剝離 Markdown 標記
    text = re.sub(r'```json\s*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'```\s*', '', text)
    
    extracted = extract_json_object(text)
    if extracted:
        clean_json = extracted
    else:
        clean_json = text
        
    try:
        data = json.loads(clean_json, strict=False)
        if isinstance(data, dict) and "name" in data:
            return data
    except Exception:
        logger.warning("screener_ai_response_invalid")
    
    return None

def daily_analysis_task():
    results, _ = _analyze_targets(_daily_market_targets())
    db.save_market_analysis(results)
    desc = notifier.format_analysis(results)
    notifier.send(f"📊 台股分析 {datetime.now().strftime('%Y-%m-%d')}", desc)

@app.get("/")
@app.head("/")
def root():
    if os.path.exists("static/index.html"):
        return FileResponse("static/index.html", headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
            "Expires": "0",
        })
    return {"status": "alive", "message": "API 運作中", "docs": "/docs"}

# ===== WebSocket 實時推送端點 =====
@app.websocket("/ws/live")
async def websocket_live(websocket: WebSocket):
    """
    實時行情推送 WebSocket 端點
    客戶端可訂閱特定股票的實時報價
    """
    client_id = str(uuid4())
    await ws_manager.connect(websocket, room_id="live")
    
    try:
        # 歡迎消息
        await ws_manager.send_to_client(websocket, {
            "type": "connection_established",
            "client_id": client_id,
            "message": "已連接到實時推送服務"
        })
        
        # 監聽客戶端消息
        while True:
            data = await websocket.receive_text()
            await msg_handler.handle_message(websocket, client_id, data)
    
    except WebSocketDisconnect:
        await ws_manager.disconnect(websocket, room_id="live", client_id=client_id)
        logger.info(f"客戶端 {client_id} 已斷開連接")
    except Exception as e:
        logger.error(f"WebSocket 錯誤 {client_id}: {e}")
        await ws_manager.disconnect(websocket, room_id="live", client_id=client_id)

@app.websocket("/ws/prices")
async def websocket_prices(websocket: WebSocket):
    """實時價格推送頻道"""
    await ws_manager.connect(websocket, room_id="prices")
    try:
        while True:
            data = await websocket.receive_text()
            if "ping" in data.lower():
                await websocket.send_json({"type": "pong", "timestamp": datetime.now().isoformat()})
    except WebSocketDisconnect:
        await ws_manager.disconnect(websocket, room_id="prices")

@app.websocket("/ws/analysis")
async def websocket_analysis(websocket: WebSocket):
    """分析結果推送頻道"""
    await ws_manager.connect(websocket, room_id="analysis")
    try:
        while True:
            data = await websocket.receive_text()
            if "ping" in data.lower():
                await websocket.send_json({"type": "pong", "timestamp": datetime.now().isoformat()})
    except WebSocketDisconnect:
        await ws_manager.disconnect(websocket, room_id="analysis")

# ===== WebSocket 統計和管理端點 =====
@app.get("/ws/stats")
def websocket_stats():
    """取得 WebSocket 連接統計"""
    return ws_manager.get_stats()

@app.get("/ws/queue-stats")
def queue_stats():
    """取得任務隊列統計"""
    return job_runner.get_stats()

@app.get("/cache/stats")
def cache_stats():
    """取得緩存統計"""
    return cache_manager.get_stats()

@app.get("/ping")
@app.head("/ping")
def ping():
    return {"status": "alive", "time": datetime.now().isoformat()}

@app.get("/health")
@app.head("/health")
def health():
    """系統健康檢查（包含新系統狀態）"""
    queue_stats = job_runner.get_stats()
    ws_stats = ws_manager.get_stats()
    cache_stats_data = cache_manager.get_stats()
    deployment_sha = os.getenv("RENDER_GIT_COMMIT", "")
    
    return {
        "status": "ok",
        "version": "4.0",
        **({"deployment_sha": deployment_sha.lower()} if re.fullmatch(r"[0-9a-fA-F]{40}", deployment_sha) else {}),
        "timestamp": datetime.now().isoformat(),
        
        # 傳統系統
        "maiagent": mai_client.enabled,
        "discord": notifier.enabled,
        "database": True if db.supabase else False,
        
        # 新系統狀態
        "systems": {
            "task_queue": {
                "running": True,
                "pending_tasks": queue_stats['pending'],
                "active_workers": queue_stats['workers'],
                "total_processed": queue_stats['success']
            },
            "websocket": {
                "active_connections": ws_stats['total_connections'],
                "subscriptions": ws_stats['total_subscriptions']
            },
            "cache": {
                "usage_percent": cache_stats_data['usage_percent'],
                "items": cache_stats_data['total_items']
            },
            "holder_alerts": holder_alert_monitor.health_summary(),
            "volume_alerts": volume_alert_monitor.status(),
        }
    }


@app.get("/api/etf-alerts/status")
async def etf_alert_status():
    return JSONResponse(content=await etf_alert_monitor.status(), headers={"Cache-Control": "no-store"})


@app.get("/api/holder-alerts/status")
def holder_alert_status():
    """Return in-memory configuration/run status without DB or network access."""
    return holder_alert_monitor.status()

@app.get("/api/volume-alerts/status")
def volume_alert_status():
    """Expose configuration and store availability without secrets or account data."""
    status = volume_alert_monitor.status()
    if status["configuration"] == "configured":
        status["store"] = "ready" if db.check_account_volume_store() else "unavailable"
        if status["store"] != "ready":
            status["configuration"] = "store_unavailable"
    return status


@app.get("/health/auth")
def auth_health():
    """Check login storage without exposing users, credentials, or provider errors."""
    result = db.check_auth_store()
    return JSONResponse(
        {
            "status": "ok" if result["ok"] else "error",
            "auth_store": result["reason"],
        },
        status_code=200 if result["ok"] else 503,
    )

@app.get("/macro")
async def macro_data():
    """
    獲取宏觀經濟指標
    使用異步數據提供者並結合緩存
    """
    async_provider = await get_async_provider()
    data = await async_provider.get_macro_indices()
    return {"status": "success", "data": data}

@app.post("/analyze", dependencies=[Depends(_bind_ai_caller)])
async def analyze(req: AnalyzeRequest):
    """
    異步分析端點
    使用新的多代理系統進行綜合分析
    """
    targets = [StockTarget(t.id, t.name, t.type, t.cost, t.shares) for t in req.targets]

    try:
        denied = _ai_preflight() if req.mode == "deep" else None
        mode = "quick" if denied else req.mode
        results, fx_note = await asyncio.wait_for(_analyze_targets_async(targets, mode), timeout=55)
        if denied:
            for result in results:
                result["ai_route"] = {"requested": "deep", "used": False, "reason": denied.code,
                                      "retry_after": denied.retry_after}
        # This response can include private position inputs and derived results.
        return {
            "status": "success",
            "data": results,
            "fx": fx_note,
            "cached_at": datetime.now().isoformat()
        }
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="分析資料讀取逾時，請稍後重試或選擇快速分析") from None
    except Exception as e:
        logger.error(f"分析失敗: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/chat", dependencies=[Depends(_bind_ai_caller)])
async def chat(req: ChatRequest):
    payload = _extract_screener_prompt_payload(req.message)
    denied = _ai_preflight()
    if payload:
        # 移至 Thread Pool 執行，避免阻塞主迴圈
        data = await asyncio.to_thread(
            analyze_related_stocks,
            payload["targets"],
            payload["filters"],
            ai_enricher=_ai_enrich_relation_profile if mai_client.enabled and not denied else None
        )
        legacy_data = _to_legacy_screener_shape(data)
        result = {
            "status": "success",
            "reply": json.dumps(legacy_data, ensure_ascii=False),
            "conversation_id": "local-screener"
        }
        if denied:
            result["ai_route"] = denied.response()
        return result

    if not mai_client.enabled:
        return {"status": "error", "message": "MaiAgent 未設定，請檢查環境變數"}
    if denied:
        return _ai_http_result(denied.response())
        
    conversation_id = getattr(req, 'conversation_id', None)
    user_msg = req.message
    
    rag_keywords = ["財報", "法說會", "資本支出", "營收", "毛利率", "淨利", "展望", "報告", "支出"]
    if any(kw in user_msg for kw in rag_keywords):
        context_chunks = await asyncio.to_thread(db.search_corporate_reports, user_msg[:300])
        if context_chunks:
            context_str = "\n".join(chunk[:2000] for chunk in context_chunks[:3] if isinstance(chunk, str))
            user_msg = (
                f"請根據以下企業官方財報與法說會文獻內容，深入且精確地回答使用者的問題。"
                f"如果文獻內容與問題無關，請結合您的金融知識回答。\n\n"
                f"【官方文獻背景資料】:\n{context_str}\n\n"
                f"【使用者問題】:\n{user_msg}"
            )

    result = await mai_client.chat_async(user_msg, conversation_id)
    return _ai_http_result(result)

@app.post("/analyze_news", dependencies=[Depends(_admit_direct_ai)])
async def analyze_news(req: NewsRequest):
    if not mai_client.enabled:
        return {"status": "error", "message": "MaiAgent 未設定"}
    prompt = (
        "請分析以下新聞，並以 JSON 格式回覆：\n"
        '{"summary": "一句話總結（20字內）", "sentiment": "利多/利空/中立", '
        '"impact_level": "高/中/低", "impact_stocks": ["代號或產業1"], '
        '"reasoning": "判斷原因（50字內）"}\n\n'
        f"新聞：\n{req.news_content[:2000]}"
    )
    result = await mai_client.chat_async(prompt)
    if result["status"] == "success":
        text = result["reply"].strip()
        if text.startswith("```"):
            text = text.split("```")[1]
            if text.startswith("json"):
                text = text[4:]
        return {"status": "success", "analysis": text.strip()}
    else:
        return _ai_http_result(result)

@app.get("/news")
def get_news(sources: str = "", limit: int = 5):
    source_list = [s.strip() for s in sources.split(",")] if sources else None
    news = NewsCrawler.fetch_all(sources=source_list, limit_per_source=limit)
    return {"status": "success", "count": len(news), "data": news}

@app.post("/news/analyze_batch", dependencies=[Depends(_admit_direct_ai)])
async def analyze_news_batch(req: NewsSourceRequest):
    if not mai_client.enabled:
        return {"status": "error", "message": "MaiAgent 未設定"}
    
    source_list = req.sources if req.sources else ['investing', 'ctee', 'cnyes']
    limit = req.limit if req.limit and req.limit > 0 else 5
    
    news_list = await asyncio.to_thread(NewsCrawler.fetch_all, sources=source_list, limit_per_source=limit)
    news_list = news_list[:15]
    if not news_list:
        return {"status": "error", "message": "沒有抓到新聞"}
    combined = "\n".join([
        f"{i+1}. [{str(n['source'])[:100]}] {str(n['title'])[:500]}"
        for i, n in enumerate(news_list)
    ])
    prompt = (
        "請分析以下新聞列表的情緒，以 JSON 陣列格式回覆：\n"
        '[{"index": 1, "sentiment": "利多/利空/中立", "impact": "高/中/低", "reason": "簡短說明(30字內)"}]\n\n'
        f"新聞列表：\n{combined}"
    )
    result = await mai_client.chat_async(prompt)
    if result["status"] != "success":
        return _ai_http_result(result)
    text = result["reply"].strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
    text = text.strip()
    try:
        analysis = json.loads(text)
    except json.JSONDecodeError:
        analysis = []
    for i, item in enumerate(news_list):
        matched = next((a for a in analysis if a.get("index") == i + 1), None)
        if matched:
            item['sentiment'] = matched.get('sentiment', '中立')
            item['impact'] = matched.get('impact', '低')
            item['ai_reason'] = matched.get('reason', '')
        else:
            item['sentiment'] = '中立'
            item['impact'] = '低'
            item['ai_reason'] = ''
        db.save_news_analysis({
            "source": item['source'],
            "title": item['title'],
            "sentiment": item['sentiment'],
            "summary": item.get('ai_reason', ''),
            "link": item.get('link', '')
        })
    stats = {
        "利多": sum(1 for n in news_list if n.get('sentiment') == '利多'),
        "利空": sum(1 for n in news_list if n.get('sentiment') == '利空'),
        "中立": sum(1 for n in news_list if n.get('sentiment') == '中立')
    }
    return {
        "status": "success",
        "count": len(news_list),
        "stats": stats,
        "data": news_list
    }

@app.get("/auto_news", dependencies=[Depends(_admit_direct_ai)])
async def auto_news():
    if not mai_client.enabled:
        error = AIUnavailable("ai_not_configured")
        return {"status": "error", "code": error.code, "message": error.message}
    try:
        news = await asyncio.to_thread(NewsCrawler.fetch_all, limit_per_source=3)
        news = recent_unique_news(news)[:10]
        if not news:
            return {"status": "error", "message": "無新聞資料"}
        request_time = datetime.now(timezone(timedelta(hours=8)))
        published = [datetime.fromtimestamp(n['published_ts'], request_time.tzinfo).isoformat() for n in news]
        titles = "\n".join(f"- [{str(n['source'])[:100]}] 發布於 {stamp}: {str(n['title'])[:500]}"
                           for n, stamp in zip(news, published))
        prompt = (
            f"目前台北時間 {request_time.isoformat()}。新聞發布範圍 {min(published)} 至 {max(published)}。\n"
            "根據以下最近 72 小時財經新聞標題，撰寫一份 200 字內的台股摘要；不得將較早新聞說成今日發生。\n"
            "包含：(1) 今日大盤氛圍 (2) 主要利多利空 (3) 操作建議。用繁體中文。\n\n"
            f"新聞：\n{titles}"
        )
        result = await mai_client.chat_async(prompt)
        if result["status"] == "success":
            return {
                "status": "success",
                "summary": result["reply"],
                "news_count": len(news),
                "sources_used": sorted(set(n['source'] for n in news)),
                "generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
                "news_published_from": min(published), "news_published_to": max(published),
                "news_window_hours": 72, "from_cache": False, "news_from_cache": False,
            }
        else:
            return _ai_http_result(result)
    except Exception:
        logger.warning("auto_news failure code=ai_unavailable")
        error = AIUnavailable("ai_unavailable")
        return {"status": "error", "code": error.code, "message": error.message}

@app.get("/kline/{ticker}")
async def get_kline(ticker: str, days: int = Query(default=180, ge=1, le=3650)):
    """
    獲取 K 線數據
    結合緩存和異步數據獲取
    """
    try:
        # 先檢查緩存
        async_provider = await get_async_provider()
        df = await async_provider.get_stock_history(ticker, days)
        route = df.attrs.get("route", {})

        if df.empty:
            return JSONResponse(
                {"status": "error", "message": "找不到資料"},
                status_code=404
            )
        
        # 計算技術指標
        df = TechnicalAnalyzer.calculate_indicators(df).reset_index()
        
        candles, volumes, ma5, ma20, ma60 = [], [], [], [], []
        rsi, macd, macd_signal, macd_hist = [], [], [], []
        kd_k, kd_d = [], []
        date_col = 'Date' if 'Date' in df.columns else df.columns[0]
        
        for _, row in df.iterrows():
            ts = int(row[date_col].timestamp()) if not pd.isna(row[date_col]) else 0
            candles.append({
                "time": ts,
                "open": round(float(row['Open']), 2),
                "high": round(float(row['High']), 2),
                "low": round(float(row['Low']), 2),
                "close": round(float(row['Close']), 2),
            })
            volumes.append({
                "time": ts, "value": float(row['Volume']),
                "color": "#26a69a" if row['Close'] >= row['Open'] else "#ef5350"
            })
            if not pd.isna(row.get('MA5')):
                ma5.append({"time": ts, "value": round(float(row['MA5']), 2)})
            if not pd.isna(row.get('MA20')):
                ma20.append({"time": ts, "value": round(float(row['MA20']), 2)})
            if not pd.isna(row.get('MA60')):
                ma60.append({"time": ts, "value": round(float(row['MA60']), 2)})
            if not pd.isna(row.get('RSI')):
                rsi.append({"time": ts, "value": round(float(row['RSI']), 2)})
            if not pd.isna(row.get('MACD')):
                macd.append({"time": ts, "value": round(float(row['MACD']), 2)})
            if not pd.isna(row.get('Signal')):
                macd_signal.append({"time": ts, "value": round(float(row['Signal']), 2)})
            if not pd.isna(row.get('Histogram')):
                macd_hist.append({
                    "time": ts, 
                    "value": round(float(row['Histogram']), 2),
                    "color": "#26a69a" if row['Histogram'] >= 0 else "#ef5350"
                })
            if not pd.isna(row.get('K')):
                kd_k.append({"time": ts, "value": round(float(row['K']), 2)})
            if not pd.isna(row.get('D')):
                kd_d.append({"time": ts, "value": round(float(row['D']), 2)})
        
        return {
            "status": "success", "ticker": ticker,
            "candles": candles, "volumes": volumes,
            "ma5": ma5, "ma20": ma20, "ma60": ma60,
            "rsi": rsi, "macd": macd, "macd_signal": macd_signal, "macd_hist": macd_hist,
            "kd_k": kd_k, "kd_d": kd_d,
            "from_cache": route.get("from_cache", False), "route": route
        }
    except Exception as e:
        logger.error(f"獲取 K 線失敗: {e}")
        traceback.print_exc()
        return JSONResponse(
            {"status": "error", "message": str(e)},
            status_code=500
        )

@app.get("/history")
def history(ticker: str = None, limit: int = 100):
    return {"status": "success", "data": db.get_history(ticker, limit)}

@app.get("/history/tickers")
def history_tickers():
    return {"status": "success", "data": db.get_all_tickers()}

@app.post("/backtest")
async def backtest(req: BacktestRequest):
    """Calculate the requested window/cost assumptions from fresh daily data."""
    if req.days not in SUPPORTED_BACKTEST_DAYS:
        return JSONResponse(
            status_code=400,
            content={"status": "error", "code": "unsupported_window",
                     "message": "回測僅支援 30、90、180 或 365 個交易日"},
        )
    try:
        return await asyncio.wait_for(asyncio.to_thread(
            Backtester.run, req.ticker, req.days, req.commission_rate,
            req.min_commission, req.sell_tax_rate,
        ), timeout=55)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="回測行情讀取逾時，請稍後重新執行") from None

def _private_user(request: Request) -> dict:
    return _account_user(request)


def _private_store_call(method, *args):
    try:
        return method(*args)
    except VirtualTradeRejected as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except RuntimeError:
        raise HTTPException(status_code=503, detail="個人資料暫時無法存取，請稍後再試或請管理員核對私有資料庫設定") from None

@app.get("/portfolio")
def get_user_portfolio(user: dict = Depends(_private_user)):
    data = _private_store_call(db.get_portfolio, user["id"])
    return {"status": "success", "data": data}

@app.post("/portfolio")
def sync_user_portfolio(req: SyncPortfolioRequest, request: Request, user: dict = Depends(_private_user)):
    _require_same_origin(request)
    portfolio = [item.model_dump(mode="json") for item in req.portfolio]
    if len({item["code"] for item in portfolio}) != len(portfolio):
        raise HTTPException(status_code=422, detail="持股清單不得有重複股票")
    _private_store_call(db.save_portfolio, user["id"], portfolio)
    return {"status": "success"}

@app.post("/stress_test/save")
def save_stress_test_final(req: StressTestRecordRequest, request: Request, user: dict = Depends(_private_user)):
    _require_same_origin(request)
    try:
        serialized = json.dumps(req.result, allow_nan=False)
    except ValueError:
        raise HTTPException(status_code=422, detail="壓力測試結果含無效數值") from None
    if len(serialized) > 100000:
        raise HTTPException(status_code=422, detail="壓力測試結果過大")
    _private_store_call(db.save_stress_test_record, user["id"], req.scenario, req.result)
    return {"status": "success"}

@app.post("/screener/analyze", dependencies=[Depends(_bind_ai_caller)])
def screener_analyze(req: ScreenerAnalyzeRequest, request: Request):
    targets = req.targets or []
    source = req.source
    if source == "portfolio":
        user = _account_user(request)
        _require_same_origin(request)
        portfolio = _private_store_call(db.get_portfolio, user["id"])
        targets = [p.get("code", "").strip() for p in portfolio if p.get("code")]

    targets = [t for t in targets if t]
    if not targets:
        return {"status": "error", "message": "沒有可分析的標的，請先輸入代號或匯入持股"}

    default_conditions = [
        "近5日跌幅超過10%", "近5日漲幅超過10%", "外資或投信近期連續買超",
        "預估殖利率大於5%", "本益比低於同業平均", "營收連續三個月年月雙增"
    ]

    denied = _ai_preflight()
    data = analyze_related_stocks(
        targets,
        default_conditions,
        ai_enricher=_ai_enrich_relation_profile if mai_client.enabled and not denied else None
    )
    result = {
        "status": "success",
        "source": source,
        "targets_count": len(targets),
        "data": data
    }
    if denied:
        result["ai_route"] = denied.response()
    return result

@app.get("/stress_test/history")
def get_stress_test_history_final(user: dict = Depends(_private_user)):
    data = _private_store_call(db.get_stress_test_history, user["id"])
    return {"status": "success", "data": data}

@app.post("/trade")
def execute_trade(req: TradeRequest, request: Request, user: dict = Depends(_private_user)):
    _require_same_origin(request)
    data = _private_store_call(db.record_trade, user["id"], req.action, req.ticker, req.amount, req.price)
    return {"status": "success", "message": "模擬交易已記錄", "data": data}

@app.post("/auth/signup")
def signup(req: AuthRequest):
    try:
        user = db.create_user(req.email, req.password, req.name)
    except DuplicateEmailError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    except RegistrationStoreError as exc:
        logger.error("Registration store unavailable: reason=%s", exc)
        raise HTTPException(status_code=503, detail="註冊服務暫時無法使用，請稍後再試") from None
    except Exception as exc:
        logger.error("Registration service failed: type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="註冊服務暫時無法使用，請稍後再試") from None
    if not user:
        logger.error("Registration service returned no user")
        raise HTTPException(status_code=503, detail="註冊服務暫時無法使用，請稍後再試")
    return {"status": "success", "user": user}

def _require_same_origin(request: Request) -> None:
    origin = request.headers.get("origin", "")
    if not origin:
        raise HTTPException(status_code=403, detail="請從本網站執行操作")
    try:
        parsed = urlsplit(origin)
        host = request.headers.get("host", "")
        scheme = request.headers.get("x-forwarded-proto", request.url.scheme).split(",", 1)[0].strip()
        if parsed.scheme not in {"http", "https"} or parsed.netloc != host or parsed.scheme != scheme:
            raise ValueError
    except ValueError:
        raise HTTPException(status_code=403, detail="跨網站操作遭拒絕")


def _secure_session_cookie(request: Request) -> bool:
    """Allow plain HTTP cookies only for direct loopback development."""
    return not (request.url.hostname in {"localhost", "127.0.0.1"}
                and request.url.scheme == "http")


def _account_user(request: Request) -> dict:
    try:
        user_id = read_session(request.cookies.get(SESSION_COOKIE))
    except RuntimeError:
        raise HTTPException(status_code=503, detail="登入設定尚未完成")
    if not user_id:
        raise HTTPException(status_code=401, detail="請先登入")
    try:
        user = db.get_public_user(user_id)
    except RuntimeError:
        raise HTTPException(status_code=503, detail="帳號資料庫暫時無法使用")
    if not user:
        raise HTTPException(status_code=401, detail="登入狀態已失效")
    return user


class AccountVolumeSettingsRequest(BaseModel):
    tickers: list[str]
    webhook: str | None = None
    remove_webhook: bool = False


@app.post("/auth/login")
def login(req: AuthRequest, request: Request, response: Response):
    _require_same_origin(request)
    try:
        user = db.verify_user(req.email, req.password)
    except RuntimeError:
        logger.exception("登入資料庫查詢失敗")
        raise HTTPException(status_code=503, detail="登入服務暫時無法使用，請檢查資料庫設定")
    if user:
        try:
            token = issue_session(user["id"])
        except RuntimeError:
            raise HTTPException(status_code=503, detail="登入設定尚未完成")
        response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_AGE_SECONDS,
                            httponly=True, secure=_secure_session_cookie(request),
                            samesite="lax", path="/")
        return {"status": "success", "user": user}
    raise HTTPException(status_code=401, detail="信箱或密碼錯誤")


@app.get("/auth/me")
def auth_me(user: dict = Depends(_account_user)):
    return {"status": "success", "user": user}


@app.post("/auth/logout")
def auth_logout(request: Request, response: Response):
    _require_same_origin(request)
    response.delete_cookie(SESSION_COOKIE, path="/", httponly=True,
                           secure=_secure_session_cookie(request), samesite="lax")
    return {"status": "success"}


@app.get("/api/account/volume-alerts")
def get_account_volume_alerts(user: dict = Depends(_account_user)):
    try:
        settings = db.get_account_volume_settings(user["id"])
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=_alert_store_message(exc)) from None
    readable, recovery_reason = True, None
    if settings.get("webhook_ciphertext"):
        try:
            decrypt_webhook(settings["webhook_ciphertext"])
        except RuntimeError as exc:
            category = getattr(exc, "category", "unknown")
            if category not in {"encryption_unavailable", "encryption_not_configured"}:
                raise HTTPException(status_code=503, detail=_alert_store_message(exc)) from None
            readable, recovery_reason = False, category
    return {"tickers": settings.get("tickers") or [],
            "webhook_configured": bool(settings.get("webhook_ciphertext")),
            "webhook_readable": readable, "recovery_reason": recovery_reason}


def _alert_store_message(exc):
    category = getattr(exc, "category", "unknown")
    return {
        "encryption_not_configured": "通知加密設定尚未完成，請聯絡管理員（encryption_not_configured）",
        "encryption_unavailable": "既有通知網址無法讀取，請聯絡管理員確認後重新設定 Webhook（encryption_unavailable）",
        "key_rejected": "通知服務授權失敗，請聯絡管理員（key_rejected）",
        "permission_auth": "通知服務權限不足，請聯絡管理員（permission_auth）",
        "missing_schema": "通知儲存結構尚未完成，請聯絡管理員（missing_schema）",
        "connectivity": "通知資料庫連線暫時不穩，已重試讀取；請稍後按重新載入（connectivity）",
        "not_configured": "通知服務尚未設定，請聯絡管理員（not_configured）",
    }.get(category, "通知設定暫時無法使用，請稍後重試或聯絡管理員（unknown）")


@app.get("/health/private")
def private_account_health():
    """Read-only deployment capability probe: only static labels and booleans."""
    data = db.check_private_account_store()
    return JSONResponse(status_code=200 if data["ready"] else 503, content=data)


@app.put("/api/account/volume-alerts")
def put_account_volume_alerts(payload: AccountVolumeSettingsRequest,
                              request: Request, user: dict = Depends(_account_user)):
    _require_same_origin(request)
    try:
        tickers = parse_alert_tickers(",".join(payload.tickers))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if payload.remove_webhook and payload.webhook:
        raise HTTPException(status_code=422, detail="請選擇更換或移除 Webhook")
    try:
        current = db.get_account_volume_settings(user["id"])
        ciphertext = current.get("webhook_ciphertext")
        if payload.remove_webhook:
            ciphertext = None
        elif payload.webhook:
            ciphertext = encrypt_webhook(payload.webhook)
        db.save_account_volume_settings(user["id"], {
            "tickers": list(tickers), "webhook_ciphertext": ciphertext,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
    except ValueError:
        raise HTTPException(status_code=422, detail="Discord Webhook 格式不正確")
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=_alert_store_message(exc)) from None
    return {"tickers": list(tickers), "webhook_configured": bool(ciphertext)}

@app.get("/api/sentiment", response_model=SentimentResponse, dependencies=[Depends(_bind_ai_caller)])
async def get_sentiment():
    try:
        return await asyncio.to_thread(sentiment_service.snapshot)
    except AIUnavailable as exc:
        return _ai_http_result(exc.response())

@app.get("/market_status")
def market_status():
    is_open = DataProvider.is_market_open()
    tw_tz = timezone(timedelta(hours=8))
    return {"status": "success", "is_open": is_open, "time": datetime.now(tw_tz).isoformat()}

@app.get("/api/rankings")
async def get_rankings():
    data = await asyncio.to_thread(DataProvider.get_rankings)
    return {"status": "success", "data": data}

@app.get("/api/fundamentals/{ticker}")
def get_fundamentals(ticker: str):
    data = DataProvider.get_fundamentals(ticker)
    return {"status": "success", "data": data}

@app.get("/api/chips")
def get_chips():
    data = DataProvider.get_chip_data()
    coverage = data.pop("_coverage", {})
    return {"status": "success" if data else "unavailable", "data": data, "coverage": coverage,
            "unit": "shares", "methodology": "官方單日外資與投信買賣超；不表示連續買超"}

@app.get("/api/stock_names")
def get_stock_names():
    from screener_engine import OPENAPI_CACHE
    return {"status": "success", "data": OPENAPI_CACHE.get("mapping", {})}


@app.get("/api/market-insights")
async def get_market_insights():
    """Return industry leaders and the five most-mentioned recent stocks."""
    return await asyncio.to_thread(market_insights.overview)


class ValuationAssumptionsRequest(BaseModel):
    current_pe: dict | None = None
    scenarios: list[dict] | None = None


@app.get("/api/valuation/{ticker}")
async def get_valuation(ticker: str):
    try:
        result = await asyncio.to_thread(valuation_service.snapshot, ticker)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    result["request_id"] = str(uuid4())
    return JSONResponse(status_code=503 if result["status"] == "unavailable" else 200, content=result)


@app.post("/api/valuation/{ticker}/assumptions")
async def post_valuation_assumptions(ticker: str, body: ValuationAssumptionsRequest):
    try:
        result = await asyncio.to_thread(valuation_service.snapshot, ticker)
        computed = calculate_valuation(result, body.current_pe, body.scenarios)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result["data"].update(computed)
    result["request_id"] = str(uuid4())
    return JSONResponse(status_code=503 if result["status"] == "unavailable" else 200, content=result)


@app.get("/api/market-calendar")
async def get_market_calendar():
    data = await asyncio.to_thread(market_insights.calendar)
    return {"status": "partial" if data["unavailable_sources"] else "success", "data": data}


@app.get("/api/market-insights/major-holders/{ticker}")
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


@app.get("/api/market-insights/stock-snapshot/{ticker}")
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

@app.get("/trades")
def get_trades(user: dict = Depends(_private_user)):
    data = _private_store_call(db.get_trade_history, user["id"])
    return {"status": "success", "data": data}

if os.path.isdir("static"):
    app.mount("/static", StaticFiles(directory="static"), name="static")

if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", 8080))
    uvicorn.run(app, host="0.0.0.0", port=port)
