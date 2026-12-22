"""Two-exchange heatmap contracts and public news regression cases, all offline."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import insights_api
import market_heatmap as heat
import market_history as history
import market_insights as market


def full_report(table):
    # Unclassified tickers keep the exchange report realistic without affecting the two companies.
    rows = table["data"]
    rows.extend([[str(code), "無分類", *rows[0][2:]] for code in range(8000, 8500 - len(rows))])
    return table


def twse(day, close=110):
    table = {
        "fields": ["證券代號", "證券名稱", "收盤價", "漲跌(+/-)", "漲跌價差", "成交股數", "成交金額"],
        "data": [["2330", "台積電", str(close), "+", "10", "1,234", "123,456"]],
    }
    return {"stat": "OK", "date": day, "tables": [full_report(table)]}


def tpex(day, close=90, change="-10"):
    table = {
        "title": "上櫃股票每日收盤行情(不含定價)", "date": day,
        "fields": ["代號", "名稱", "收盤", "漲跌", "成交股數", "成交金額(元)", "發行股數"],
        "data": [["6488", "環球晶", str(close), change, "999", "92,000", "12,000"],
                 ["1234", "無分類", "100", "+1", "40", "4000", "3000"]],
    }
    return {"stat": "ok", "date": day, "tables": [full_report(table)]}


class HeatmapTests(unittest.TestCase):
    def setUp(self):
        self.disk = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(history, "DISK", self.disk))
        clock = self.enterContext(patch.object(market, "datetime", wraps=datetime))
        clock.now.return_value = datetime(2026, 12, 23, tzinfo=timezone.utc)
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

    @patch.object(history, "MIN_REPORT_ROWS", 1)  # One classified issuer per exchange in fixtures.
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

    @patch.object(history, "MIN_REPORT_ROWS", 1)  # One classified issuer per exchange in fixtures.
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


    @patch.object(history, "MIN_REPORT_ROWS", 1)  # One classified issuer per exchange in fixtures.
    def test_bundled_baselines_roll_over_and_do_not_refetch_reports(self):
        for day, baselines in (
            ("2026-12-22", (("2026-12-15", 2000, 473), ("2026-11-20", 2000, 441.5))),
            ("2026-12-23", (("2026-12-16", 2020, 512), ("2026-11-23", 2030, 460.5))),
        ):
            for key, price in (("twse_daily", 2145), ("tpex_daily", 550)):
                for row in self.resources[key][1]:
                    row.update(Date=day, ClosingPrice=price)
            if day.endswith("23"):
                # Only the new trading calendar should be requested. All closes are already bundled.
                days = [f"2026-12-{i}" for i in (16, 17, 18, 21, 22, 23)]
                self.service._fetch_json = Mock(return_value={"stat": "OK", "data": [[d] for d in days]})
            for period, (base, tw, otc) in zip(("5d", "1m", "ytd"), (*baselines, ("2025-12-31", 1550, 406))):
                with self.subTest(day=day, period=period):
                    result = heat._build(self.service, period)
                    self.assertEqual(result["status"], "success")
                    data = result["data"]
                    self.assertEqual(data["base_date"], base)
                    self.assertEqual([item["change_pct"] for item in data["items"]],
                                     [round((2145 / tw - 1) * 100, 2), round((550 / otc - 1) * 100, 2)])
                    self.assertEqual(data["coverage"]["comparable_counts"], {"上市": 1, "上櫃": 1})
                    for exchange in ("上市", "上櫃"):
                        entry = data["coverage"]["history"][exchange]
                        self.assertEqual((entry["day"], entry["origin"]), (base, "seed"))
                        self.assertGreaterEqual(entry["count"], 500)
                        self.assertEqual(entry["source"], history.report_url(exchange, base))
            if day.endswith("22"):
                self.service._fetch_json.assert_not_called()
            else:
                self.service._fetch_json.assert_called_once()
                self.assertIn("FMTQIK", self.service._fetch_json.call_args.args[0])

    def test_five_day_anchor_retries_lagging_seed_and_calendar_after_cooldown(self):
        observed = [datetime(2024, 1, day).date() for day in (8, 9, 10, 11, 12, 15, 16)]
        complete = [[day.isoformat()] for day in observed]
        lagging = {"stat": "OK", "data": complete[:-1]}
        self.service._fetch_json = Mock(side_effect=[lagging, lagging, {"stat": "OK", "data": complete}])
        with patch.object(market, "time") as clock, patch.object(heat, "calendar_days") as seed:
            clock.monotonic.return_value = 0
            # A monthly lookup may use the previous session and cache it under January 16.
            seed.return_value = None
            self.assertEqual(heat._base_date(self.service, "1m", "2024-02-16"), "2024-01-15")
            self.service._fetch_json.assert_called_once()

            # Neither the cached cutoff nor the seed includes the actual quote date.
            seed.return_value = observed[:-1]
            for second in (0, 29):
                clock.monotonic.return_value = second
                with self.assertRaises(ValueError):
                    heat._base_date(self.service, "5d", "2024-01-16")
                self.assertEqual(self.service._fetch_json.call_count, 2)

            clock.monotonic.return_value = 31
            self.assertEqual(heat._base_date(self.service, "5d", "2024-01-16"), "2024-01-09")
            self.assertEqual(self.service._fetch_json.call_count, 3)
            # The recovered session is reusable and remains separate from the historical cutoff.
            seed.return_value = None
            self.assertEqual(heat._base_date(self.service, "5d", "2024-01-16"), "2024-01-09")
            self.assertEqual(heat._base_date(self.service, "1m", "2024-02-16"), "2024-01-15")
            self.assertEqual(self.service._fetch_json.call_count, 3)

    def test_five_sessions_cross_year_with_holiday(self):
        def month_report(url, timeout):
            days = (["2024-01-02", "2024-01-03"] if "202401" in url else
                    ["2023-12-26", "2023-12-27", "2023-12-28", "2023-12-29"])
            return {"stat": "OK", "data": [[day] for day in days]}

        self.service._fetch_json = Mock(side_effect=month_report)
        self.assertEqual(heat._base_date(self.service, "5d", "2024-01-03"), "2023-12-26")
        self.assertEqual(heat._base_date(self.service, "ytd", "2024-01-03"), "2023-12-29")
        self.assertEqual(self.service._fetch_json.call_count, 2)

    def test_corrupt_archive_and_untrusted_disk_records_are_ignored(self):
        day = "2024-10-15"
        archive = self.disk / "broken.gz"
        archive.write_bytes(b"truncated")
        record = {"day": day, "market": "上市", "source": history.report_url("上市", day),
                  "closes": {str(i): 120 for i in range(1000, 1500)}}
        with patch.object(history, "SEED_FILE", archive):
            self.assertTrue(history.save_local(record))
            path = history._path("上市", day)
            with patch.object(history.os, "replace", side_effect=OSError("disk unavailable")):
                self.assertFalse(history.save_local({**record, "closes": dict.fromkeys(record["closes"], 140)}))
            self.assertEqual(history.read_local("上市", day), (record, "disk"))
            for change in ({"day": "2024-10-14"}, {"market": "上櫃"}, {"source": "unverified"},
                           {"closes": {"2330": 100}}, {"closes": {**record["closes"], "2330": -1}}):
                path.write_text(json.dumps({**record, **change}), encoding="utf8")
                self.assertEqual(history.read_local("上市", day), (None, None))
            path.write_bytes(b"{")
            self.assertEqual(history.read_local("上市", day), (None, None))

    def test_concurrent_fetch_is_shared_and_failure_cooldown_is_bounded(self):
        day = "2024-10-15"
        started, release = threading.Event(), threading.Event()

        def delayed(url, timeout):
            started.set()
            self.assertTrue(release.wait(3))
            return tpex(day)

        self.service._fetch_json = Mock(side_effect=delayed)
        with ThreadPoolExecutor(max_workers=4) as workers:
            requests = [workers.submit(heat._get_report, self.service, "上櫃", day) for _ in range(4)]
            self.assertTrue(started.wait(2))
            release.set()
            for future in requests:
                self.assertEqual(future.result()[0]["closes"]["6488"], 90)
        self.service._fetch_json.assert_called_once()
        self.assertEqual(history.read_local("上櫃", day)[1], "disk")
        self.service._fetch_json = Mock(side_effect=[TimeoutError(), twse(day)])
        with patch.object(market, "time") as clock:
            clock.monotonic.side_effect = [0, 0, 29, 30, 30]
            self.assertIsNone(heat._get_report(self.service, "上市", day))
            self.assertIsNone(heat._get_report(self.service, "上市", day))
            self.assertEqual(heat._get_report(self.service, "上市", day)[0]["closes"]["2330"], 110)
        self.assertEqual(self.service._fetch_json.call_count, 2)

    @patch.object(history, "MIN_REPORT_ROWS", 1)  # One classified issuer per exchange in fixtures.
    def test_late_otc_does_not_block_ready_twse_and_populates_next_request(self):
        day = "2024-10-15"
        self.service._fetch_json = Mock(return_value=twse(day))
        heat._get_report(self.service, "上市", day)
        release, finished = threading.Event(), threading.Event()

        def delayed(url, timeout):
            self.assertEqual(url, history.report_url("上櫃", day))
            self.assertTrue(release.wait(4))
            return tpex(day, 120)

        def persist(record):
            try:
                return history.save_local(record)
            finally:
                finished.set()

        self.service._fetch_json = Mock(side_effect=delayed)
        with patch.object(heat, "_base_date", return_value=day), patch.object(heat, "save_local", persist):
            try:
                result = heat._build(self.service, "1m")
                self.assertEqual(result["status"], "partial")
                self.assertEqual(result["data"]["coverage"]["history"]["上櫃"]["reason"], "timeout")
                self.assertEqual([v["change_pct"] for v in result["data"]["items"]], [0, None])
            finally:
                release.set()
                self.assertTrue(finished.wait(3))
            self.assertEqual(heat._build(self.service, "1m")["status"], "success")
        self.service._fetch_json.assert_called_once()

    def test_short_historical_or_current_report_cannot_claim_two_market_success(self):
        day = "2024-10-15"
        short = tpex(day)
        short["tables"][0]["data"].pop()
        self.service._fetch_json = Mock(return_value=short)
        self.assertIsNone(heat._get_report(self.service, "上櫃", day))
        self.assertEqual(history.read_local("上櫃", day), (None, None))
        self.resources["tpex_daily"][1].pop()
        result = heat.heatmap(self.service, "1d")
        self.assertEqual(result["status"], "partial")
        self.assertIn("上櫃", result["data"]["coverage"]["incomplete_markets"])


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
