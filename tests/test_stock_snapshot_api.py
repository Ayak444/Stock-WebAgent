import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

import insights_api


class StockSnapshotEndpointTests(unittest.TestCase):
    def request_snapshot(self, service, ticker):
        app = FastAPI()
        app.include_router(insights_api.router)
        with patch.object(insights_api, "market_insights", service), TestClient(app) as client:
            return client.get(f"/api/market-insights/stock-snapshot/{ticker}")

    def test_success_and_partial_payloads_remain_200(self):
        for status in ("success", "partial"):
            service = SimpleNamespace(
                stock_snapshot=lambda _ticker, value=status: {
                    "status": value,
                    "ticker": "2330",
                    "data": {},
                    "unavailable": [],
                    "warnings": [],
                }
            )
            response = self.request_snapshot(service, "2330.TW")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["status"], status)

    def test_invalid_ticker_is_sanitized_400(self):
        def invalid(_ticker):
            raise ValueError("internal validation detail")

        response = self.request_snapshot(SimpleNamespace(stock_snapshot=invalid), "bad.ticker")
        payload = response.json()
        self.assertEqual(response.status_code, 400)
        self.assertEqual(payload["code"], "invalid_ticker")
        self.assertNotIn("internal validation detail", str(payload))

    def test_all_sections_unavailable_is_503(self):
        payload = {
            "status": "unavailable",
            "ticker": "2330",
            "data": {},
            "unavailable": [
                {"section": "price", "code": "price_upstream_unavailable"}
            ],
            "warnings": [],
        }
        service = SimpleNamespace(stock_snapshot=lambda _ticker: payload)
        response = self.request_snapshot(service, "2330")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), payload)

    def test_unexpected_failure_is_sanitized_503(self):
        def failed(_ticker):
            raise RuntimeError("secret upstream response")

        response = self.request_snapshot(SimpleNamespace(stock_snapshot=failed), "2330")
        payload = response.json()
        self.assertEqual(response.status_code, 503)
        self.assertEqual(payload["code"], "snapshot_unavailable")
        self.assertNotIn("secret upstream response", str(payload))


if __name__ == "__main__":
    unittest.main()
