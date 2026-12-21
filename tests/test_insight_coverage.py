import threading
import unittest
from unittest.mock import patch

import market_api
import market_insights as insights
from news_crawler import NewsCrawler


def report():
    return {
        "date": "20241115", "stat": "OK",
        "tables": [
            {"fields": ["收盤價"], "data": [["123"]]},
            {"title": "113年11月15日 每日收盤行情",
             "fields": ["證券代號", "證券名稱", "收盤價", "漲跌(+/-)", "漲跌價差"],
             "data": [
                 ["2330", "台積電", "1,010", "<p style= color:red>+</p>", "10"],
                 ["2317", "鴻海", "200", "<p style= color:green>-</p>", "4"],
                 ["2454", "聯發科", "900", "<p> </p>", "0"],
                 ["0050", "元大台灣50", "120", "<p>X</p>", "2"],
                 ["1234", "錯誤", "--", "+", "2"], ["短列"],
             ]},
        ],
    }


class InsightCoverageTests(unittest.TestCase):
    def setUp(self):
        self.service = insights.MarketInsightsService()

    def test_stock_table_and_signed_changes(self):
        with patch.object(self.service, "_fetch_json", return_value=report()) as fetch:
            rows = self.service._twse_daily()
        fetch.assert_called_once_with(insights.TWSE_MI_INDEX_URL, timeout=3)
        self.assertEqual([row["Change"] for row in rows], [10, -4, 0, None])
        self.assertEqual(rows[0]["ClosingPrice"], 1010)
        self.assertIn("MI_INDEX", rows[0]["source"])
        self.assertEqual(rows[-1]["Code"], "0050")

    def test_invalid_reports(self):
        payload = report()
        duplicate = payload["tables"] * 2
        for changes in ({"stat": "error"}, {"date": "20241131"}, {"date": "20241114"},
                        {"tables": duplicate}, {"tables": payload["tables"][:1]}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                insights.parse_twse_mi_index({**payload, **changes})

    def test_fallback_source_and_lagging_session(self):
        daily = [{"Date": "1131114", "Code": "2330", "ClosingPrice": "980", "Change": "-5"}]
        with patch.object(self.service, "_fetch_json", side_effect=[{}, daily, report()]) as fetch:
            listed = self.service._twse_daily()
            self.assertIn("STOCK_DAY_ALL", listed[0]["source"])
            self.assertEqual(fetch.call_args.args[0], insights.TWSE_DAILY_URL)
            otc = [{"Date": "1131115", "Code": "6488"}]
            rows, coverage = insights.same_date_market_rows([("上市", listed), ("上櫃", otc)])
            self.assertEqual(rows, otc)
            self.assertEqual(coverage["excluded_markets"], ["上市"])
            self.assertEqual(coverage["market_dates"]["上市"], "2024-11-14")
            stamp, value = self.service._cache["twse_daily"]
            self.service._cache["twse_daily"] = stamp - 61, value
            self.assertIn("MI_INDEX", self.service._twse_daily()[0]["source"])

    def test_cold_names_read_both_sources_once(self):
        barrier = threading.Barrier(2, timeout=2)

        def load(url):
            barrier.wait()
            if url == insights.TWSE_COMPANY_URL:
                return [{"公司代號": "2330 ", "公司簡稱": " 台積電 "},
                        {"公司代號": "2330", "公司簡稱": "重複"},
                        {"公司代號": "1234", "公司簡稱": " "}]
            return [{"SecuritiesCompanyCode": "6488", "CompanyAbbreviation": "環球晶",
                     "SecuritiesIndustryCode": "24"}]

        with patch.object(market_api, "market_insights", self.service), patch.object(
            self.service, "_json", side_effect=load
        ) as fetch:
            result = market_api.get_stock_names()
            self.assertEqual(result["data"], {"2330": "台積電", "6488": "環球晶"})
            self.assertEqual(result["coverage"]["counts"], {"上市": 1, "上櫃": 1})
            self.assertEqual(result, market_api.get_stock_names())
            self.assertEqual(fetch.call_count, 2)

    def test_partial_and_unavailable_names(self):
        def load(url):
            if url == insights.TPEX_COMPANY_URL:
                raise TimeoutError()
            return [{"公司代號": "2330", "公司名稱": "台灣積體電路製造"}]

        with patch.object(self.service, "_json", side_effect=load):
            result = self.service.stock_names()
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["coverage"]["excluded_markets"], ["上櫃"])
            self.assertEqual(result["data"]["2330"], "台灣積體電路製造")
        with patch.object(insights.MarketInsightsService, "_json", return_value=[]):
            result = insights.MarketInsightsService().stock_names()
            self.assertEqual(result["status"], "unavailable")
            self.assertEqual(result["data"], {})

    @patch("news_crawler.requests.get")
    def test_legacy_feed_uses_zoned_ltn_entries(self, get):
        get.return_value.content = (
            b'<rss version="2.0"><channel><item><title>Zoned</title>'
            b'<pubDate>Fri, 15 Nov 2024 09:30:00 +0800</pubDate></item>'
            b'<item><title>Missing zone</title>'
            b'<pubDate>Fri, 15 Nov 2024 09:30:00</pubDate></item></channel></rss>'
        )
        entries = NewsCrawler.fetch_rss("investing", timeout=4)
        self.assertEqual(get.call_args.kwargs["timeout"], (3, 4))
        self.assertEqual(get.call_args.args[0], "https://news.ltn.com.tw/rss/business.xml")
        self.assertEqual([e["title"] for e in entries], ["Zoned"])
        self.assertEqual(entries[0]["source"], "自由時報財經")
        self.assertEqual(entries[0]["published"], "2024-11-15 09:30 台北")
