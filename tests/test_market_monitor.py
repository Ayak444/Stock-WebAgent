"""Run the exact inline monitor offline, substituting HTTP responses and timers."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import re
import textwrap
import unittest
from unittest.mock import Mock, patch


WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/render-market-health.yml").read_text(encoding="utf-8")
SCRIPT = textwrap.dedent(WORKFLOW.split("python3 - <<'PY'\n", 1)[1]).rsplit("\nPY", 1)[0]
NAMES = ("台灣加權", "費城半導體", "S&P 500", "VIX 恐慌", "台積電 ADR", "輝達", "日經 225", "韓國綜合")


def response(status=200, partial=False, **changes):
    row = dict(price=10, previous_close=10, change=0, pct_change=0, available=True,
               stale=False, session="close", as_of="2026-12-22T21:00:00+00:00",
               history=[[1797863400, 10], [1797973200, 10]])
    data = {name: row for name in NAMES}
    data[NAMES[0]] = {**row, **changes}
    reply = Mock(status=status)
    reply.read.return_value = json.dumps(dict(status="partial" if partial else "success", data=data)).encode()
    return reply


class MarketMonitorTests(unittest.TestCase):
    def test_public_schedule(self):
        minutes = list(map(int, re.search(r"cron: '([0-9,]+) \* \* \* \*'", WORKFLOW)[1].split(",")))
        self.assertNotIn(0, minutes)
        self.assertTrue(all(b - a in (7, 8) for a, b in zip(minutes, minutes[1:] + [60 + minutes[0]])))
        for setting in ("workflow_dispatch:", "permissions: {}", "runs-on: ubuntu-latest", "timeout-minutes: 5"):
            self.assertIn(setting, WORKFLOW)
        self.assertNotRegex(WORKFLOW, r"secrets\.|actions/checkout")

    def monitor(self, outcomes, fails=False):
        log = io.StringIO()
        with patch("http.client.HTTPSConnection") as connect, patch("time.sleep") as sleep, redirect_stdout(log):
            connect.return_value.getresponse.side_effect = outcomes
            if fails:
                with self.assertRaises(SystemExit) as exit_info:
                    exec(SCRIPT, {})
                self.assertTrue(exit_info.exception.code)
            else:
                exec(SCRIPT, {})
            self.assertEqual(connect.call_count, len(outcomes))
            self.assertEqual(connect.return_value.close.call_count, len(outcomes))
            self.assertEqual(sleep.call_count, len(outcomes) - 1)
            connect.assert_called_with("ayak4-trading-strategy-bot-l4oa.onrender.com", timeout=75)
            connect.return_value.request.assert_called_with("GET", "/macro", headers={"Accept": "application/json"})
        self.assertEqual(log.getvalue().count("elapsed="), len(outcomes))
        return log.getvalue()

    def test_zero_change_recovers_after_cold_start(self):
        log = self.monitor([TimeoutError(), response(503), response()])
        for message in ("TimeoutError", "http=503", "valid=8/8", "result=ok"):
            self.assertIn(message, log)

    def test_invalid_indicators_exhaust_retries(self):
        log = self.monitor([response(stale=True, session="intraday"), response(change=None),
                            response(history=[[1, 10]])], fails=True)
        self.assertEqual(log.count("valid=7/8"), 3)

    def test_complete_stale_close_warns_once(self):
        log = self.monitor([response(partial=True, stale=True)])
        self.assertIn("valid=7/8", log)
        self.assertIn("result=stale_close", log)
        self.assertIn(NAMES[0], log)
        self.assertEqual(log.count("::warning::"), 1)

    def test_partial_stale_intraday_and_incomplete_closes_fail(self):
        log = self.monitor([response(partial=True, stale=True, session="intraday"),
                            response(partial=True, stale=True, change=None),
                            response(partial=True, stale=True, history=[])], fails=True)
        self.assertNotIn("::warning::", log)
        self.assertEqual(log.count("result=incomplete"), 3)
