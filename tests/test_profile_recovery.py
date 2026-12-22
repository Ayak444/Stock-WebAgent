import threading
import unittest
from unittest.mock import Mock

import market_insights as mi


def seed():
    markets = {"上市": {"2330": "台積電", "2317": "鴻海"}, "上櫃": {"6488": "環球晶"}}
    return {"captured_on": "2024-11-13", "markets": markets,
            "industries": {m: dict.fromkeys(rows, "24") for m, rows in markets.items()}}


def quote(code, day="2024-11-15"):
    return {"Code": code, "Date": day, "ClosingPrice": 110, "Change": 10, "source": "daily"}


class ProfileRecovery(unittest.TestCase):
    def setUp(self):
        self.service = s = mi.MarketInsightsService(names_seed=seed())
        s._twse_daily = lambda: [quote("2330"), quote("2317")]
        s._tpex_daily = lambda: [quote("6488")]
        s._listed_companies = Mock(side_effect=ValueError("unavailable"))
        s._tpex_companies = Mock(side_effect=TimeoutError())
        s._recent_news = lambda: {}
        s._holder_distribution = lambda: {}

    def test_both_markets_recovered_and_attributed(self):
        for report in (self.service.overview()["data"]["industries"],
                       self.service.industry_performance(),
                       self.service.stock_snapshot("6488.TWO")["data"]["industry_context"]):
            self.assertEqual(report["coverage"]["profile_snapshots"],
                             {"上市": "2024-11-13", "上櫃": "2024-11-13"})
            self.assertIn("上櫃公司產業快照（2024-11-13）", report["source"])
        self.assertEqual(self.service.industry_performance()["items"][0]["company_count"], 3)

    def test_profile_deadline(self):
        release = threading.Event()
        self.service._tpex_companies = lambda: release.wait(3)
        try:
            result = self.service.industry_performance()
            self.assertFalse(release.is_set())
            self.assertEqual(result["items"][0]["average_change"], 10)
        finally:
            release.set()

    def test_live_wins_and_overlay_does_not_mutate_profiles(self):
        live = [{"公司代號": "2330", "公司簡稱": "新版", "產業別": "23"},
                {"公司代號": "2317", "公司簡稱": "新名", "產業別": ""}]
        self.service._listed_companies = lambda: live
        resources = self.service._snapshot_resources(1, include_holders=False)
        rows = resources["listed_companies"][1]
        self.assertEqual(rows[0], live[0])
        self.assertEqual(rows[1]["產業別"], "24")
        self.assertEqual(rows[1]["公司簡稱"], "新名")
        self.assertEqual(live[1]["產業別"], "")
        self.assertNotIn("industries", self.service._names)

    def test_excluded_day_never_credited(self):
        self.service._tpex_daily = lambda: [quote("6488", "2024-11-14")]
        self.service._tpex_for_session = lambda day: []
        result = self.service.overview()["data"]["industries"]
        self.assertEqual(result["coverage"]["excluded_markets"], ["上櫃"])
        self.assertNotIn("上櫃", result["coverage"]["profile_snapshots"])
        self.assertEqual(result["items"], [])

    def test_ignore_wrong_market_unknown_code_and_invalid_industry(self):
        data = seed()
        data["industries"]["上市"] = {"6488": "24", "9999": "24", "2330": "invalid"}
        self.assertFalse(mi.MarketInsightsService(data)._industry_seed.get("上市"))

    def test_future_seed_does_not_break_startup(self):
        data = seed()
        data["captured_on"] = "2099-01-01"
        self.assertFalse(mi.MarketInsightsService(data)._industry_seed)
