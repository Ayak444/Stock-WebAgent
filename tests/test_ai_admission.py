"""Offline coverage of public AI admission and provider budgets."""

import json
import os
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from account_alert_security import SESSION_COOKIE, issue_session
from route_gateway import AIGateway, AIUnavailable, MAX_PROVIDER_PROMPT_CHARS, ai_caller
from sentiment_service import SentimentService


PROMPT = {"messages": [{"role": "user", "content": "fixture"}]}
QUOTE = {"id": "2330.TW", "name": "fixture", "type": "台股", "cost": 0, "shares": 0}


@contextmanager
def caller(identity):
    token = ai_caller.set(identity)
    try:
        yield
    finally:
        ai_caller.reset(token)


def completion(content="fixture reply"):
    return Mock(status_code=200, json=Mock(return_value={"choices": [{"message": {"content": content}}]}))


class AIGatewayAdmissionTests(unittest.TestCase):
    def setUp(self):
        self.gateway = AIGateway()
        self.now = 1000
        self.enterContext(patch.dict(os.environ, {"GROQ_API_KEY": "test-only-fixture"}, clear=True))
        self.enterContext(patch("route_gateway.time", SimpleNamespace(monotonic=lambda: self.now)))
        self.post = self.enterContext(patch("route_gateway.requests.post", return_value=completion()))

    def test_admission_expiry_and_caller_state_capacity(self):
        self.enterContext(patch("route_gateway.AI_CALLER_REQUESTS_PER_MINUTE", 2))
        self.enterContext(patch("route_gateway.AI_CALLER_CAPACITY", 1))
        with caller(("peer", "fixture-one")):
            self.gateway.admit_request()
            self.gateway.admit_request()
            self.now += 2
            with self.assertRaisesRegex(AIUnavailable, "上限") as rejection:
                self.gateway.admit_request()
            self.assertEqual(rejection.exception.code, "ai_caller_limited")
            self.assertEqual(rejection.exception.retry_after, 58)
        with caller(("peer", "fixture-two")):
            with self.assertRaises(AIUnavailable) as full:
                self.gateway.admit_request()
            self.assertEqual(full.exception.retry_after, 58)
            self.now += 58
            self.gateway.admit_request()
        self.post.assert_not_called()

    def test_failed_attempts_count_at_caller_and_site_provider_boundary(self):
        self.enterContext(patch("route_gateway.AI_CALLER_ATTEMPTS_PER_MINUTE", 1))
        self.enterContext(patch("route_gateway.AI_SITE_ATTEMPTS_PER_MINUTE", 2))
        self.post.side_effect = [Mock(status_code=400), completion(), completion()]
        with caller(("peer", "fixture-one")):
            with self.assertRaises(AIUnavailable) as provider_error:
                self.gateway.complete(PROMPT)
            self.assertEqual(provider_error.exception.code, "ai_request_rejected")
            with self.assertRaises(AIUnavailable) as limit:
                self.gateway.complete(PROMPT)
            self.assertEqual(limit.exception.code, "ai_caller_limited")
        with caller(("account", "synthetic-account")):
            self.assertEqual(self.gateway.complete(PROMPT), "fixture reply")
        with self.assertRaises(AIUnavailable) as site:
            self.gateway.complete(PROMPT)
        self.assertEqual(site.exception.code, "ai_site_limited")
        self.assertEqual(site.exception.retry_after, 60)
        self.assertEqual(self.post.call_count, 2)
        self.now += 60
        self.gateway.complete(PROMPT)
        self.assertEqual(self.post.call_count, 3)

    def test_concurrent_callers_share_site_budget_and_daily_expiry(self):
        self.enterContext(patch("route_gateway.AI_SITE_ATTEMPTS_PER_DAY", 3))

        def complete(index):
            with caller(("peer", f"fixture-{index}")):
                try:
                    self.gateway.complete(PROMPT)
                    return "success"
                except AIUnavailable as error:
                    return error.code

        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(complete, range(12)))
        self.assertEqual(outcomes.count("success"), 3)
        self.assertEqual(outcomes.count("ai_site_limited"), 9)
        self.assertEqual(self.post.call_count, 3)
        self.now += 61
        with self.assertRaises(AIUnavailable) as still_limited:
            self.gateway.complete(PROMPT)
        self.assertEqual(still_limited.exception.retry_after, 86_339)
        self.now += 86_339
        self.gateway.complete(PROMPT)
        self.assertEqual(self.post.call_count, 4)

    def test_provider_input_size_is_a_hard_last_boundary(self):
        fragments = ["例" * 9000, "例" * 8000]
        with self.assertRaises(AIUnavailable) as oversized:
            self.gateway.complete({"messages": [{"content": text} for text in fragments]})
        self.assertEqual(oversized.exception.code, "ai_input_too_large")
        self.post.assert_not_called()
        self.gateway.complete({"messages": [{"role": "user", "content": "例" * MAX_PROVIDER_PROMPT_CHARS}]})
        self.post.assert_called_once()


class ScreenerFallbackTests(unittest.TestCase):
    def test_heuristics_do_not_prevent_later_enrichment_and_only_success_is_cached(self):
        import screener_engine as engine

        known = "2330.TW"
        unknown = "9876.TW"
        seeded = {"name": "Original seeded company", "group": "Seeded industry", "concepts": ["seed"]}
        profile = {"ticker": unknown, "name": "Fixture company", "industry": "Fixture industry"}
        enriched = {"name": "Enriched fixture", "group": "Refined fixture industry", "concepts": ["fixture concept"],
                    "supply_chain": {"upstream": [], "midstream": [unknown], "downstream": []}, "related": []}
        self.enterContext(patch.object(engine, "RELATION_DB", {known: seeded}))
        self.enterContext(patch.object(engine, "_find_company_profile", return_value=profile))
        self.enterContext(patch.object(engine, "_build_industry_peers", return_value=[]))
        self.enterContext(patch.object(engine, "_calc_metrics", return_value={"price": 100, "pct_5d": 0}))
        self.enterContext(patch.object(engine, "_detect_main_force", return_value={"score": 50}))
        self.enterContext(patch.object(engine, "_get_ticker_with_name", side_effect=lambda code: code))

        initial = engine.analyze_related_stocks([unknown], [])[0]
        self.assertEqual(initial["target"]["name"], profile["name"])
        self.assertNotIn(unknown, engine.RELATION_DB)
        failing = Mock(side_effect=AIUnavailable("ai_timeout"))
        self.assertEqual(engine.analyze_related_stocks([unknown], [], ai_enricher=failing)[0], initial)
        self.assertNotIn(unknown, engine.RELATION_DB)
        malformed = Mock(return_value={**enriched, "supply_chain": {"upstream": "unexpected"}})
        self.assertEqual(engine.analyze_related_stocks([unknown], [], ai_enricher=malformed)[0], initial)
        self.assertNotIn(unknown, engine.RELATION_DB)

        recovered = Mock(return_value=enriched)
        result = engine.analyze_related_stocks([unknown, known], [], ai_enricher=recovered)
        recovered.assert_called_once_with(unknown, profile["name"], profile["industry"])
        self.assertEqual(result[0]["target"]["name"], enriched["name"])
        self.assertEqual(result[0]["concepts"], enriched["concepts"])
        self.assertEqual(result[1]["target"]["name"], seeded["name"])
        self.assertEqual(engine.RELATION_DB[known], seeded)
        self.assertEqual(engine.analyze_related_stocks([unknown], [])[0], result[0])


class PublicAIBudgetTests(unittest.TestCase):
    def setUp(self):
        import main

        self.main = main
        self.gateway = AIGateway()
        self.enterContext(patch.dict(os.environ, {"GROQ_API_KEY": "test-only-fixture",
                                                 "AUTH_SESSION_SECRET": "test-only-fixture-secret-" * 3}, clear=True))
        self.enterContext(patch("route_gateway.time", SimpleNamespace(monotonic=lambda: 1000)))
        self.enterContext(patch.object(main, "ai_gateway", self.gateway))
        self.enterContext(patch.object(main.mai_client, "enabled", True))
        self.post = self.enterContext(patch("route_gateway.requests.post", return_value=completion()))
        self.client = TestClient(main.app, client=("192.0.2.10", 32100))
        self.addCleanup(self.client.close)

    def test_input_validation_and_rag_limits_preserve_normal_chat(self):
        context = ["甲" * 3000, "乙" * 3000, "丙" * 3000, "丁" * 3000]
        with patch.object(self.main.db, "search_corporate_reports", return_value=context) as search:
            for invalid in ("例" * 4001, "  "):
                response = self.client.post("/chat", json={"message": invalid})
                self.assertEqual(response.status_code, 422)
            search.assert_not_called()
            self.post.assert_not_called()
            message = "財報" + "例" * 3998
            response = self.client.post("/chat", json={"message": message})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["reply"], "fixture reply")
        search.assert_called_once_with(message[:300])
        sent = self.post.call_args.kwargs["json"]["messages"][0]["content"]
        self.assertIn(message, sent)
        self.assertEqual([sent.count(c) for c in "甲乙丙丁"], [2000, 2000, 2000, 0])
        self.assertLessEqual(len(sent), MAX_PROVIDER_PROMPT_CHARS)

    def test_same_peer_uses_one_budget_across_routes_and_quick_work_survives(self):
        self.enterContext(patch("route_gateway.AI_CALLER_ATTEMPTS_PER_MINUTE", 1))
        recorded = []

        def invoke(*args, **kwargs):
            recorded.append(ai_caller.get())
            return completion()

        self.post.side_effect = invoke
        first = self.client.post("/chat", json={"message": "first fixture"},
                                 headers={"X-Forwarded-For": "198.51.100.4"})
        self.assertEqual(first.status_code, 200)
        with patch.object(self.main.NewsCrawler, "fetch_all") as fetch_news:
            response = self.client.get("/auto_news", headers={"X-Forwarded-For": "198.51.100.5"})
            self.assertEqual(response.status_code, 429)
            self.assertEqual(response.headers["retry-after"], "60")
            self.assertEqual(response.json()["detail"]["code"], "ai_caller_limited")
            fetch_news.assert_not_called()
        with patch.object(self.main, "_analyze_targets_async", new_callable=AsyncMock) as analyze:
            analyze.side_effect = lambda *args: ([{"ticker": "2330.TW", "score": 42}], "fixture")
            for mode in ("quick", "deep"):
                result = self.client.post("/analyze", json={"targets": [QUOTE], "mode": mode})
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.json()["data"][0]["score"], 42)
                if mode == "deep":
                    self.assertEqual(result.json()["data"][0]["ai_route"]["reason"], "ai_caller_limited")
            self.assertEqual([call.args[1] for call in analyze.await_args_list], ["quick", "quick"])
        with patch.object(self.main, "analyze_related_stocks", return_value=[]) as screener:
            response = self.client.post("/screener/analyze", json={"source": "manual", "targets": ["2330.TW"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["ai_route"]["code"], "ai_caller_limited")
        self.assertIsNone(screener.call_args.kwargs["ai_enricher"])
        self.assertEqual(recorded, [("peer", "192.0.2.10")])

    def test_signed_account_identity_reaches_sentiment_scoring_executor(self):
        self.enterContext(patch("route_gateway.AI_CALLER_ATTEMPTS_PER_MINUTE", 1))
        self.enterContext(patch("sentiment_service.ai_gateway", self.gateway))
        link = "https://unit-test.invalid/news/" + "x" * 1850
        service = SentimentService(vix_loader=lambda: "fixture", news_loader=lambda: [{
            "title": "fixture headline", "source": "fixture", "summary": "fixture",
            "link": link, "published_ts": time.time() - 60,
        }])
        self.addCleanup(service._pool.shutdown)
        recorded = []

        def invoke(*args, **kwargs):
            recorded.append(ai_caller.get())
            return completion(json.dumps({"articles": [{"id": 0, "score": 65, "summary": "fixture"}]}))

        self.post.side_effect = invoke
        session = issue_session("synthetic-account")
        self.client.cookies.set(SESSION_COOKIE, session)
        with patch.object(self.main, "sentiment_service", service), \
             patch("sentiment_service.parse_vix", return_value={"status": "available", "score": 50}):
            response = self.client.get("/api/sentiment")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["components"]["news"]["scored_count"], 1)
            self.assertEqual(response.json()["news_analysis"][0]["link"], link)
        articles = json.loads(self.post.call_args.kwargs["json"]["messages"][1]["content"])
        self.assertEqual(articles[0]["title"], "fixture headline")
        self.assertNotIn("link", articles[0])
        another_peer = TestClient(self.main.app, client=("192.0.2.99", 32200))
        self.addCleanup(another_peer.close)
        another_peer.cookies.set(SESSION_COOKIE, session)
        denied = another_peer.post("/chat", json={"message": "next fixture"})
        self.assertEqual(denied.status_code, 429)
        self.assertEqual(denied.headers["retry-after"], "60")
        self.assertEqual(denied.json()["code"], "ai_caller_limited")
        self.assertEqual(recorded, [("account", "synthetic-account")])

    def test_budget_documentation_states_process_scope_and_retries(self):
        setup = Path("MANUAL_SETUP.md").read_text(encoding="utf-8")
        budget = setup.split("## 公開 AI 額度", 1)[1]
        self.assertIn("Retry-After", budget)
        self.assertIn("單一程序記憶體", budget)


if __name__ == "__main__":
    unittest.main()
