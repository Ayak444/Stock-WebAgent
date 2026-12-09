"""Offline WebStock job lifecycle and per-symbol transactional hydration checks."""

import asyncio
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID, uuid4

import pandas as pd
from fastapi import BackgroundTasks
from fastapi.testclient import TestClient

from WebStock.backend import hydrate_data as hydration
from WebStock.backend import hydration_jobs as jobs
from WebStock.backend import main as web


TOKEN = "test-only-webstock-fixture"
AUTH = f"Bearer {TOKEN}"
STOCK = hydration.TARGET_STOCKS[0]


def cursor_connection():
    conn = MagicMock()
    return conn, conn.cursor.return_value.__enter__.return_value


class JobStoreFixture:
    def __init__(self):
        self.rows = {}
        self.transitions = []
        self.connections = []
        self.locks = 0
        self.now = datetime(2026, 11, 10, 8, tzinfo=timezone.utc)

    def connect(self):
        conn, cursor = cursor_connection()
        self.connections.append(conn)

        def execute(sql, args=()):
            sql = " ".join(sql.split())
            cursor.fetchone.return_value = None
            cursor.rowcount = 0
            if sql.startswith("SET LOCAL"):
                return
            if sql.startswith("SELECT pg_advisory_xact_lock"):
                self.locks += 1
                return
            if sql.startswith("UPDATE job_status SET status = 'FAILED'"):
                job_type, seconds = args
                for row in self.rows.values():
                    if row["job_type"] == job_type and row["status"] == "IN_PROGRESS" and row.get("age", 0) >= seconds:
                        row.update(status="FAILED", error_message="worker_interrupted", updated_at=self.now)
                return
            if sql.startswith("SELECT job_id, status FROM"):
                active = [r for r in self.rows.values() if r["job_type"] == args[0] and r["status"] in {"PENDING", "IN_PROGRESS"}]
                cursor.fetchone.return_value = active[-1] if active else None
                return
            if sql.startswith("INSERT INTO job_status"):
                job_id, job_type, progress = args
                self.rows[job_id] = {"job_id": job_id, "job_type": job_type, "status": "PENDING",
                                     "progress_details": progress, "error_message": None,
                                     "created_at": self.now, "updated_at": self.now}
                self.transitions.append((job_id, "PENDING"))
                return
            if sql.startswith("UPDATE job_status SET status = %s"):
                status, progress, error, job_id, job_type, previous = args
                row = self.rows.get(job_id)
                if row and row["job_type"] == job_type and row["status"] == previous:
                    row.update(status=status, progress_details=progress, error_message=error, updated_at=self.now)
                    self.transitions.append((job_id, status))
                    cursor.rowcount = 1
                return
            if sql.startswith("SELECT job_id, status, progress_details"):
                seconds, job_id, job_type = args
                row = self.rows.get(job_id)
                if row and row["job_type"] == job_type:
                    cursor.fetchone.return_value = {**row, "retry_required": row["status"] == "IN_PROGRESS" and row.get("age", 0) >= seconds}
                return
            raise AssertionError(f"unexpected job fixture SQL: {sql}")

        cursor.execute.side_effect = execute
        return conn


class CronApiTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(web.app)
        self.addCleanup(self.client.close)

    def test_missing_blank_and_legacy_default_are_disabled_before_database_access(self):
        route = f"/api/cron/jobs/{uuid4()}"
        for value in (None, "", "  ", "default-secret-key", " default-secret-key "):
            env = {} if value is None else {"CRON_SECRET": value}
            with self.subTest(value=value), patch.dict("os.environ", env, clear=True), \
                 patch.object(web, "get_db_connection") as connect:
                created = self.client.post("/api/cron/update", headers={"Authorization": "Bearer default-secret-key"})
                status = self.client.get(route, headers={"Authorization": AUTH})
                self.assertEqual([created.status_code, status.status_code], [503, 503])
                connect.assert_not_called()

    def test_configured_secret_rejects_absent_or_incorrect_authorization_before_database(self):
        with patch.dict("os.environ", {"CRON_SECRET": TOKEN}, clear=True), \
             patch.object(web, "get_db_connection") as connect:
            for method, route in (("POST", "/api/cron/update"), ("GET", f"/api/cron/jobs/{uuid4()}")):
                for token in (None, "Bearer wrong-fixture", f"Basic {TOKEN}"):
                    headers = {"Authorization": token} if token is not None else {}
                    response = self.client.request(method, route, headers=headers)
                    self.assertEqual(response.status_code, 401)
                    self.assertEqual(response.headers["WWW-Authenticate"], "Bearer")
                    self.assertNotIn(TOKEN, response.text)
            connect.assert_not_called()

    def test_accepted_cron_persists_uuid_and_protected_status_visits_real_worker(self):
        store = JobStoreFixture()
        observations = []

        def hydrate(_conn, stock, *, job_id):
            durable = jobs.get_hydration_job(store.connect, job_id)
            self.assertEqual(durable["status"], "IN_PROGRESS")
            self.assertEqual(durable["progress"]["current_stock"], stock["symbol"])
            observations.append((job_id, stock["symbol"]))
            return stock is STOCK

        with patch.dict("os.environ", {"CRON_SECRET": TOKEN}, clear=True), \
             patch.object(web, "get_db_connection", side_effect=store.connect), patch.object(jobs, "hydrate_stock", side_effect=hydrate):
            accepted = self.client.post("/api/cron/update", headers={"Authorization": AUTH})
            self.assertEqual(accepted.status_code, 202)
            payload = accepted.json()
            job_id = payload["job_id"]
            self.assertEqual(UUID(job_id).version, 4)
            self.assertEqual(payload["status"], "PENDING")
            self.assertEqual(store.transitions[0], (job_id, "PENDING"))
            self.assertEqual(observations, [(job_id, stock["symbol"]) for stock in hydration.TARGET_STOCKS])
            status = self.client.get(f"/api/cron/jobs/{job_id}", headers={"Authorization": AUTH})
            self.assertEqual(status.status_code, 200)
            self.assertEqual(status.json()["status"], "PARTIAL")
            self.assertEqual(status.json()["error"], "stock_hydration_failed")
            total = len(hydration.TARGET_STOCKS)
            self.assertEqual(status.json()["progress"], {"processed": total, "total": total, "succeeded": 1, "failed": total-1})
            self.assertNotIn(TOKEN, status.text)
            self.assertEqual(self.client.get(f"/api/cron/jobs/{uuid4()}", headers={"Authorization": AUTH}).status_code, 404)
        self.assertTrue(store.connections)
        for conn in store.connections:
            conn.close.assert_called_once()

    def test_store_errors_in_trigger_and_status_are_static(self):
        marker = "internal-fixture-connection-detail"
        with patch.dict("os.environ", {"CRON_SECRET": TOKEN}, clear=True), \
             patch.object(web, "get_db_connection", side_effect=RuntimeError(marker)):
            for method, route in (("POST", "/api/cron/update"), ("GET", f"/api/cron/jobs/{uuid4()}")):
                response = self.client.request(method, route, headers={"Authorization": AUTH})
                self.assertEqual(response.status_code, 503)
                self.assertNotIn(marker, response.text)


class HydrationJobTests(unittest.TestCase):
    def test_duplicate_trigger_reuses_pending_id_and_only_one_worker_hydrates(self):
        store = JobStoreFixture()
        with patch.dict("os.environ", {"CRON_SECRET": TOKEN}, clear=True), \
             patch.object(web, "get_db_connection", side_effect=store.connect), patch.object(jobs, "hydrate_stock", return_value=True) as hydrate:
            first, second = BackgroundTasks(), BackgroundTasks()
            initial = web.trigger_daily_update(first, AUTH)
            duplicate = web.trigger_daily_update(second, AUTH)
            self.assertEqual(duplicate, initial)
            self.assertEqual(store.locks, 2)
            asyncio.run(first())
            asyncio.run(second())
        self.assertEqual(hydrate.call_count, len(hydration.TARGET_STOCKS))
        self.assertEqual(store.rows[initial["job_id"]]["status"], "COMPLETED")

    def test_active_job_reused_until_abandoned_then_replaced(self):
        store = JobStoreFixture()
        active, _ = jobs.enqueue_hydration(store.connect)
        store.rows[active].update(status="IN_PROGRESS", age=jobs.STALE_AFTER_SECONDS - 1)
        self.assertEqual(jobs.enqueue_hydration(store.connect), (active, "IN_PROGRESS"))
        store.rows[active]["age"] += 1
        self.assertTrue(jobs.get_hydration_job(store.connect, active)["retry_required"])
        replacement, status = jobs.enqueue_hydration(store.connect)
        self.assertNotEqual(replacement, active)
        self.assertEqual(status, "PENDING")
        self.assertEqual(jobs.get_hydration_job(store.connect, active)["error"], "worker_interrupted")
        self.assertEqual(store.rows[active]["status"], "FAILED")
        with patch.object(jobs, "hydrate_stock", return_value=True) as hydrate:
            jobs.run_daily_hydration_task(active, store.connect)
        hydrate.assert_not_called()

    def test_hydration_failures_update_durable_job_with_static_reason(self):
        for cause, reason in ((None, "stock_hydration_failed"), (RuntimeError("internal fixture"), "worker_error")):
            with self.subTest(reason=reason):
                store = JobStoreFixture()
                job_id, _ = jobs.enqueue_hydration(store.connect)
                with patch.object(jobs, "hydrate_stock", return_value=False, side_effect=cause):
                    jobs.run_daily_hydration_task(job_id, store.connect)
                snapshot = jobs.get_hydration_job(store.connect, job_id)
                self.assertEqual(snapshot["status"], "FAILED")
                self.assertEqual(snapshot["error"], reason)
                self.assertNotIn("internal fixture", str(snapshot))
                if cause is None:
                    self.assertEqual(snapshot["progress"]["failed"], len(hydration.TARGET_STOCKS))
                for conn in store.connections:
                    conn.close.assert_called_once()


class StockDetailTests(unittest.TestCase):
    def test_quotes_and_metrics_share_one_read_only_repeatable_snapshot(self):
        conn, cursor = cursor_connection()
        quotes = [{"date": "2026-11-09", "close": 100}, {"date": "2026-11-10", "close": 120}]
        metrics = {"symbol": "AAPL", "latest_signal": "BUY", "win_rate": 60}
        cursor.fetchall.return_value = list(reversed(quotes))
        cursor.fetchone.return_value = metrics
        with TestClient(web.app) as client, patch.object(web, "get_db_connection", return_value=conn):
            response = client.get("/api/stocks/aapl")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"symbol": "AAPL", "quotes": quotes, "backtest": metrics})
        conn.__enter__.assert_called_once()
        conn.cursor.assert_called_once()
        conn.close.assert_called_once()
        commands = [(" ".join(call.args[0].split()), *call.args[1:]) for call in cursor.execute.call_args_list]
        self.assertEqual(commands[0], ("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY",))
        queries = [command for command in commands if command[0].startswith("SELECT")]
        self.assertEqual(len(queries), 2)
        self.assertIn("FROM daily_quotes", queries[0][0])
        self.assertIn("FROM backtest_results", queries[1][0])
        self.assertEqual([query[1] for query in queries], [("AAPL",), ("AAPL",)])


class MarketHydrationTests(unittest.TestCase):
    @staticmethod
    def frame(closes):
        latest = pd.Timestamp.now(tz="Asia/Taipei").normalize() - pd.Timedelta(days=1)
        index = pd.bdate_range(end=latest, periods=len(closes))
        closes = pd.Series(closes, index=index)
        return pd.DataFrame({"Open": closes, "High": closes + 1, "Low": closes - 1, "Close": closes, "Volume": 20_000})

    def test_refresh_validates_quotes_and_writes_every_metric_in_one_transaction(self):
        conn, cursor = cursor_connection()
        cursor.fetchone.side_effect = [None, None]
        first = self.frame([100] * 61 + list(range(101, 172)))
        second = self.frame([200] * 61 + list(range(199, 128, -1)))
        with patch.object(hydration.yf, "Ticker") as ticker, patch.object(hydration, "execute_values") as insert:
            ticker.return_value.history.side_effect = [first, second]
            self.assertTrue(hydration.hydrate_stock(conn, STOCK))
            self.assertTrue(hydration.hydrate_stock(conn, STOCK))
        self.assertEqual(insert.call_count, 2)
        self.assertIs(insert.call_args.args[0], cursor)
        self.assertEqual(conn.__enter__.call_count, 2)
        self.assertEqual(conn.__exit__.call_args_list[0].args, (None, None, None))
        self.assertEqual(conn.__exit__.call_args_list[1].args, (None, None, None))
        self.assertEqual(insert.call_args_list[0].args[2][-1][1], first.index[-1].date())
        self.assertEqual(insert.call_args_list[0].args[2][-1][5], 171)
        self.assertEqual(insert.call_args_list[1].args[2][-1][5], 129)
        self.assertFalse(any("READ ONLY" in call.args[0] for call in cursor.execute.call_args_list))
        writes = [call.args for call in cursor.execute.call_args_list if "INSERT INTO backtest_results" in call.args[0]]
        self.assertEqual(len(writes), 2)
        self.assertEqual([write[1][-1] for write in writes], ["BUY", "NEUTRAL"])
        self.assertNotEqual(writes[0][1][4], writes[1][1][4])
        for sql, params in writes:
            self.assertEqual(params[:2], (STOCK["symbol"], "MA_Cross_20_60"))
            for field in ("win_rate", "max_drawdown", "total_return", "latest_signal", "calculated_at"):
                self.assertIn(f"{field} = EXCLUDED.{field}", sql)

    def test_empty_bad_stale_or_insufficient_bars_do_not_enter_write_transaction(self):
        good = self.frame([100] * 100)
        stale = good.set_axis(good.index - pd.Timedelta(days=45))
        invalid = good.assign(High=1)
        incomplete = good.drop(columns="Volume")
        for data in (pd.DataFrame(), invalid, stale, good.tail(60), incomplete):
            with self.subTest(shape=data.shape), patch.object(hydration.yf, "Ticker") as ticker:
                ticker.return_value.history.return_value = data
                conn = Mock()
                self.assertFalse(hydration.hydrate_stock(conn, STOCK))
                self.assertEqual(conn.mock_calls, [])

    def test_partial_sql_failure_rolls_back_symbol_and_stale_lease_writes_nothing(self):
        conn, cursor = cursor_connection()
        history = self.frame([100] * 100)
        with patch.object(hydration.yf, "Ticker") as ticker, \
             patch.object(hydration, "execute_values", side_effect=RuntimeError("fixture write failure")) as insert:
            ticker.return_value.history.return_value = history
            cursor.fetchone.return_value = None
            self.assertFalse(hydration.hydrate_stock(conn, STOCK))
            self.assertIs(conn.__exit__.call_args.args[0], RuntimeError)
            self.assertFalse(any("INSERT INTO backtest_results" in call.args[0] for call in cursor.execute.call_args_list))
            insert.reset_mock()
            cursor.execute.reset_mock()
            self.assertFalse(hydration.hydrate_stock(conn, STOCK, job_id=str(uuid4())))
            insert.assert_not_called()
            self.assertFalse(any("INSERT INTO stock_info" in call.args[0] for call in cursor.execute.call_args_list))

    def test_cli_uses_same_hydrator_and_closes_connection_on_partial_failure(self):
        conn = Mock()
        with patch.object(hydration, "connect_database", return_value=conn), \
             patch.object(hydration, "hydrate_stock", side_effect=[True] * (len(hydration.TARGET_STOCKS) - 1) + [False]) as hydrate:
            self.assertEqual(hydration.main(), 1)
        self.assertEqual([call.args[1] for call in hydrate.call_args_list], hydration.TARGET_STOCKS)
        conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
