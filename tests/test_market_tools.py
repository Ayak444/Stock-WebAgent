"""Two-exchange heatmap contracts and public news regression cases, all offline."""
import shutil
import subprocess
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import insights_api
import market_heatmap as heat
import market_insights as market


def twse(day, close=110):
    table = {
        "fields": ["證券代號", "證券名稱", "收盤價", "漲跌(+/-)", "漲跌價差", "成交股數", "成交金額"],
        "data": [["2330", "台積電", str(close), "+", "10", "1,234", "123,456"]],
    }
    return {"stat": "OK", "date": day, "tables": [table]}


def tpex(day, close=90, change="-10"):
    table = {
        "title": "上櫃股票每日收盤行情(不含定價)", "date": day,
        "fields": ["代號", "名稱", "收盤", "漲跌", "成交股數", "成交金額(元)", "發行股數"],
        "data": [["6488", "環球晶", str(close), change, "999", "92,000", "12,000"],
                 ["1234", "無分類", "100", "+1", "40", "4000", "3000"]],
    }
    return {"stat": "ok", "date": day, "tables": [table]}


class HeatmapTests(unittest.TestCase):
    def setUp(self):
        day = "2024-11-15"
        self.service = market.MarketInsightsService()
        self.resources = {
            "twse_daily": (True, market.parse_twse_mi_index(twse(day)), False),
            "tpex_daily": (True, market.parse_tpex_otc(tpex(day), day), False),
            "listed_companies": (True, [{"公司代號": "2330", "公司簡稱": "台積電", "產業別": "24",
                                         "出表日期": "1131114", "已發行普通股數或TDR原股發行股數": "10,000"}], False),
            "tpex_companies": (True, [{"公司代號": "6488", "公司簡稱": "環球晶", "產業別": "24"}], False),
        }
        self.service._market_resources = Mock(return_value=self.resources)
        self.service._fetch_json = Mock(side_effect=AssertionError("unexpected upstream call"))

    def test_route_validates_period_and_reuses_daily_weights(self):
        app = FastAPI()
        app.include_router(insights_api.router)
        with TestClient(app) as client, patch.object(insights_api, "market_insights", self.service):
            path = "/api/market-heatmap"
            self.assertEqual(client.get(path + "?period=other").status_code, 422)
            result = client.get(path).json()
            self.assertEqual(client.get(path + "?period=1d").json(), result)
        self.service._market_resources.assert_called_once()
        self.service._fetch_json.assert_not_called()
        self.assertEqual(result["status"], "success")
        data = result["data"]
        self.assertEqual(data["coverage"]["counts"], {"上市": 1, "上櫃": 1})
        self.assertEqual(data["as_of"], "2024-11-15")
        self.assertIsNone(data["base_date"])
        self.assertEqual([(v["ticker"], v["change_pct"], v["market_cap"], v["shares_as_of"],
                           v["volume"], v["turnover"]) for v in data["items"]], [
            ("2330.TW", 10, 1100000, "2024-11-14", 1234, 123456),
            ("6488.TWO", -10, 1080000, "2024-11-15", 999, 92000),
        ])

    def test_mixed_sessions_drop_older_market_and_disclose_share_fallback(self):
        for row in self.resources["tpex_daily"][1]:
            row["Date"] = "2024-11-14"
        self.resources["listed_companies"][1][0].pop("已發行普通股數或TDR原股發行股數")
        self.service._shares_seed = {"上市": {"2330": 300}}
        self.service._share_dates = {"上市": "2024-11-01"}
        result = heat.heatmap(self.service, "1d")
        self.assertEqual(result["status"], "partial")
        data = result["data"]
        self.assertEqual(data["coverage"]["excluded_markets"], ["上櫃"])
        self.assertEqual(data["coverage"]["share_snapshots"], {"上市": "2024-11-01"})
        self.assertEqual([v["market_cap"] for v in data["items"]], [33000])

    def test_all_historical_periods_use_actual_trading_dates_and_raw_closes(self):
        for period, day in (("5d", "2024-11-08"), ("1m", "2024-10-15"), ("ytd", "2023-12-29")):
            def fetch(url, timeout):
                self.assertEqual(timeout, 3)
                if "FMTQIK" in url:
                    days = [day] + (["2024-11-" + str(i) for i in range(11, 16)] if period == "5d" else [])
                    return {"stat": "OK", "data": [[d] for d in days]}
                if url == heat.TWSE_MI_INDEX_URL + "&date=" + day.replace("-", ""):
                    return twse(day, 88)
                self.assertEqual(url, heat.TPEX_OTC_URL.format(day.replace("-", "/")))
                return tpex(day, 120, "除息")

            with self.subTest(period=period):
                self.service._fetch_json = Mock(side_effect=fetch)
                result = heat.heatmap(self.service, period)
                self.assertEqual(result["status"], "success")
                self.assertEqual(result["data"]["base_date"], day)
                self.assertEqual([v["change_pct"] for v in result["data"]["items"]], [25, -25])
                self.assertEqual(self.service._fetch_json.call_count, 3)

    def test_invalid_calendar_never_falls_back_to_daily_change(self):
        for report in ([], None, {"stat": "OK", "data": [["2024-10-15"]]},
                       {"stat": "OK", "data": [["2024-11-15"]] * 6}):
            with self.subTest(report=report):
                self.service._cache.clear()
                self.service._fetch_json = Mock(return_value=report)
                result = heat.heatmap(self.service, "5d")
                self.assertEqual(result["status"], "unavailable")
                self.assertEqual(result["data"]["coverage"]["missing_change"], 2)
                self.assertEqual([v["change_pct"] for v in result["data"]["items"]], [None, None])

    def test_one_wrong_history_date_only_disables_that_exchange(self):
        def fetch(url, timeout):
            if "FMTQIK" in url:
                return {"stat": "OK", "data": [["2024-10-15"]]}
            if url.startswith(heat.TWSE_MI_INDEX_URL):
                return twse("2024-10-14")
            return tpex("2024-10-15", 120)

        self.service._fetch_json = fetch
        result = heat.heatmap(self.service, "1m")
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["data"]["coverage"]["missing_history"], ["上市"])
        self.assertEqual([v["change_pct"] for v in result["data"]["items"]], [None, -25])


class MarketToolsTests(unittest.TestCase):
    def test_distinct_issuers_tracking_links_and_publisher_aliases(self):
        companies = [{"公司代號": code, "公司簡稱": name}
                     for code, name in (("2454", "聯發科"), ("1459", "聯發"), ("1473", "台南"))]
        articles = [
            {"title": "聯發科赴台南設廠 - Yahoo股市", "source": "Yahoo股市（Google 新聞彙整）",
             "link": "https://example.org/?id=1&utm_source=example", "published_ts": 100},
            {"title": "聯發科新廠", "link": "https://example.org/?id=1#top", "published_ts": 99},
            {"title": "聯發科赴台南設廠", "published_ts": 98},
            {"title": "聯發科新品", "source": "Yahoo 財經", "link": "https://example.org/?id=2", "published_ts": 97},
        ]
        rows = market.rank_trending_stocks(articles, companies, now_ts=100)
        self.assertEqual([(row["ticker"], row["mention_count"], row["sources"]) for row in rows],
                         [("2454", 2, ["Yahoo 財經"])])
        for name, code in (("聯發", "1459"), ("台南", "1473")):
            attention = market.analyze_stock_news_attention(articles, code, name, now_ts=100)
            self.assertEqual(attention["mention_count"], 0)
        articles.append({"title": "聯發與台南企業公布財報", "published_ts": 95})
        self.assertEqual({row["ticker"] for row in market.rank_trending_stocks(articles, companies, now_ts=100)},
                         {"2454", "1459", "1473"})

    @unittest.skipUnless(shutil.which("node"), "Node unavailable; run market_tools_checks.cjs separately")
    def test_chart_and_mobile_tools(self):
        result = subprocess.run(["node", "tests/market_tools_checks.cjs"], capture_output=True,
                                text=True, encoding="utf-8", timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
