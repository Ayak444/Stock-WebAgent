"""Exercise real HTTP boundaries and worker lifecycles with offline services."""
import asyncio
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi.testclient import TestClient

from task_queue import AsyncJobRunner


class PublicBoundaryTests(unittest.TestCase):
    def setUp(self):
        import main
        self.main = main
        # Avoid starting background services for HTTP contract tests.
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)

    def test_only_static_assets_use_gzip_and_revalidate_equivalent_content(self):
        path = '/static/core.js'
        identity = self.client.get(path, headers={'Accept-Encoding': 'identity'})
        self.assertEqual(identity.status_code, 200)
        self.assertGreater(len(identity.content), 1024)
        self.assertNotIn('content-encoding', identity.headers)
        for encoding, gzip in [('gzip', True), ('gzip;q=0, *;q=1', False),
                               ('identity', False), ('gzip;q=0.5, identity;q=1', False)]:
            with self.subTest(encoding=encoding):
                headers = {'Accept-Encoding': encoding}
                response = self.client.get(path, headers=headers)
                self.assertEqual(response.content, identity.content)
                self.assertEqual(response.headers.get('content-encoding'), 'gzip' if gzip else None)
                self.assertIn('accept-encoding', {token.strip().lower() for token in response.headers['vary'].split(',')})
                self.assertEqual(response.headers['cache-control'], 'no-cache')
                tag = response.headers['etag']
                self.assertTrue(tag.startswith('W/'))
                self.assertEqual(tag, identity.headers['etag'])
                response = self.client.get(path, headers={**headers, 'If-None-Match': tag})
                self.assertEqual(response.status_code, 304)
                self.assertEqual(response.content, b'')
                self.assertEqual(response.headers['etag'], tag)
                self.assertIn('accept-encoding', {token.strip().lower() for token in response.headers['vary'].split(',')})
        with patch.object(self.main.db, 'get_history', return_value=[{'ticker': 'A', 'advice': 'x' * 3000}]):
            response = self.client.get('/history', headers={'Accept-Encoding': 'gzip'})
        self.assertGreater(len(response.content), 1024)
        self.assertNotIn('content-encoding', response.headers)


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_blocking_daily_and_news_work_runs_outside_loop(self):
        import main
        calls = []

        def work(name):
            def record(*args, **kwargs):
                calls.append((name, threading.get_ident()))
                return 'offline'
            return record

        db = SimpleNamespace(save_market_analysis=work('daily'), save_news_analysis=work('news'))
        notifier = SimpleNamespace(format_analysis=Mock(return_value='caption'), send=work('send'))
        ai = SimpleNamespace(enabled=True, chat_async=AsyncMock(return_value={'status': 'success', 'reply': '[]'}))
        with patch.object(main, 'db', db), patch.object(main, 'notifier', notifier), \
                patch.object(main, 'mai_client', ai), \
                patch.object(main, '_analyze_targets_async', AsyncMock(return_value=([], 'test'))), \
                patch.object(main.NewsCrawler, 'fetch_all', return_value=[{'source': 'fake', 'title': 'test'}]):
            await main.daily_analysis_task_async()
            await main.analyze_news_batch(SimpleNamespace(sources=['fake'], limit=1))
        self.assertEqual([name for name, _ in calls], ['daily', 'send', 'news'])
        self.assertTrue(all(thread != threading.get_ident() for _, thread in calls))

    async def test_failed_startup_and_failed_request_scope_release_resources(self):
        import main
        for startup in (True, False):
            runner = AsyncMock()
            schedule = AsyncMock(side_effect=RuntimeError('test') if startup else None)
            with patch.object(main, 'get_async_provider', AsyncMock()), \
                    patch.object(main, 'initialize_websocket_system', AsyncMock()), \
                    patch.object(main, 'shutdown_websocket_system', AsyncMock()) as shutdown, \
                    patch.object(main, 'close_async_provider', AsyncMock()) as close, \
                    patch.object(main, 'job_runner', runner), patch.object(main, '_schedule_jobs', schedule):
                with self.assertRaisesRegex(RuntimeError, 'test'):
                    async with main.lifespan(main.app):
                        self.assertFalse(startup)
                        raise RuntimeError('test')
                runner.stop.assert_awaited_once()
                shutdown.assert_awaited_once()
                close.assert_awaited_once()

    async def test_job_runner_restart_has_fresh_workers_and_no_leftover_timers(self):
        runner = AsyncJobRunner()
        jobs = []
        for phase in (1, 2):
            await runner.start()
            try:
                self.assertEqual(len(runner.queue.workers), runner.queue.max_workers)
                runner.schedule_daily('day', 'test', AsyncMock())
                timer = runner.scheduler.scheduled_tasks['day']
                await runner.run_background('test', jobs.append, (phase,))
                await asyncio.wait_for(runner.queue.queue.join(), 2)
            finally:
                await asyncio.wait_for(runner.stop(), 2)
            self.assertTrue(timer.done())
            self.assertFalse(runner.scheduler.scheduled_tasks)
            self.assertFalse(runner.queue.workers)
        self.assertEqual(jobs, [1, 2])
