import threading
import time
import unittest
from unittest.mock import patch

import market_insights as mi


DAY = "2024-11-15"
OLD = "2024-11-14"


def report():
    return {"stat": "ok", "date": "20241115", "tables": [{
        "title": "上櫃股票每日收盤行情(不含定價)", "date": "113/11/15",
        "fields": ["名稱", "代號", "收盤 ", "漲跌"],
        "data": [["環球晶", "6488", "1,050", "-19 "],
                 ["其他", "1234", "150", "除息"], ["錯誤", "x", "100", "+3"]],
    }]}


class SessionRecovery(unittest.TestCase):
    def test_report_validates_both_dates_columns_and_prices(self):
        payload = report()
        rows = mi.parse_tpex_otc(payload, DAY)
        self.assertEqual([(x["Code"], x["ClosingPrice"], x["Change"]) for x in rows],
                         [("6488", 1050, -19), ("1234", 150, None)])
        self.assertIn("備援", rows[0]["source"])
        table = payload["tables"][0]
        for bad in ({"date": "20241114"}, {"stat": "error"},
                    *({"tables": [{**table, **changes}]} for changes in (
                        {"date": "113/11/14"}, {"totalCount": 42},
                        {"fields": table["fields"] + ["代號"]},
                        {"data": [["環球晶", "6488", "--", "+3"]]}))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                mi.parse_tpex_otc({**payload, **bad}, DAY)

    def test_missing_or_stale_primary_uses_one_cached_dated_report(self):
        for primary in ([], [{"Date": OLD}], [{"Date": DAY}]):
            service = mi.MarketInsightsService()
            service._twse_daily = lambda: [{"Date": DAY}]
            service._tpex_daily = lambda: primary
            with patch.object(service, "_fetch_json", return_value=report()) as fetch:
                for _ in range(2):
                    rows = service._market_resources({}, 2)["tpex_daily"][1]
                    self.assertEqual(rows[0]["Date"], DAY)
                if primary and primary[0]["Date"] == DAY:
                    fetch.assert_not_called()
                else:
                    fetch.assert_called_once_with(mi.TPEX_OTC_URL.format("2024/11/15"), timeout=3)

    def test_failed_report_stays_partial_and_retries(self):
        service = mi.MarketInsightsService()
        service._twse_daily = lambda: [{"Date": DAY}]
        service._tpex_daily = lambda: [{"Date": OLD}]
        with patch.object(service, "_fetch_json", side_effect=[{}, report()]) as fetch:
            for _ in range(2):
                quotes = service._market_resources({}, 2)
                _, coverage = mi.same_date_market_rows([
                    ("上市", quotes["twse_daily"][1]), ("上櫃", quotes["tpex_daily"][1])])
                self.assertEqual(coverage["excluded_markets"], ["上櫃"])
            self.assertEqual(fetch.call_count, 1)
            key = "tpex_report:" + DAY
            stamp, rows = service._cache[key]
            service._cache[key] = stamp - 61, rows
            self.assertEqual(service._market_resources({}, 2)["tpex_daily"][1][0]["Date"], DAY)


class SeededNames(unittest.TestCase):
    def test_first_reads_return_snapshot_during_single_background_refresh(self):
        started, release = threading.Event(), threading.Event()
        workers = []
        service = mi.MarketInsightsService()
        service._names = mi.market_insights._names

        def blocked():
            workers.append(threading.current_thread())
            started.set()
            release.wait(3)
            return {"coverage": {"excluded_markets": ["上櫃"]}}

        with patch.object(service, "_load_stock_names", side_effect=blocked):
            try:
                start = time.monotonic()
                first = service.stock_names()
                self.assertLess(time.monotonic() - start, 1)
                self.assertTrue(started.wait(1))
                self.assertIs(service.stock_names(), first)
                self.assertEqual(first["source"], "official_snapshot")
                self.assertEqual(first["data"]["2330"], "台積電")
                self.assertEqual(first["data"]["6488"], "環球晶")
            finally:
                release.set()
                for worker in workers:
                    worker.join(2)
        self.assertEqual(len(workers), 1)
        self.assertIs(service.stock_names(), first)

    def test_truncated_profiles_not_cached_and_next_refresh_recovers(self):
        service = mi.MarketInsightsService(names_seed={
            "captured_on": DAY, "markets": {"上市": {"2330": "舊名", "2317": "鴻海"},
                                            "上櫃": {"6488": "環球晶"}}})
        listed = [{"公司代號": "2330", "公司簡稱": "台積電"}]

        def profiles(url):
            if url == mi.TWSE_COMPANY_URL:
                return listed
            return [{"SecuritiesCompanyCode": "6488", "CompanyAbbreviation": "環球晶",
                     "SecuritiesIndustryCode": "24"}]

        with patch.object(service, "_json", side_effect=profiles):
            service._refresh_names()
            self.assertNotIn("listed_companies", service._cache)
            self.assertEqual(service.stock_names()["data"]["2330"], "舊名")
            listed.append({"公司代號": "2317", "公司簡稱": "鴻海"})
            service._refresh_names()
            self.assertEqual(service.stock_names()["data"]["2330"], "台積電")
            self.assertEqual(service.stock_names()["source"], "official_profiles")
