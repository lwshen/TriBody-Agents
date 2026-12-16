"""Exercise local collection controls without a real account or task queue."""
import json
from http.server import ThreadingHTTPServer
from http.client import HTTPConnection
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from tribody.antigravity import CACHE
from tribody.config import update_config
from tribody.quota_collectors import save_claude_snapshot
from tribody.server import TriBodyApp, make_handler
from tribody.store import utc_now
from tribody.telemetry import preferences, settings_patch


class TelemetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.app = TriBodyApp(self.root)
        self.addCleanup(self.app.close)
        self.store = self.app.store
        self.options = dict(gemini=True, codex=True, claude=True,
                            claude_source='claude_code', models=True, tasks=False)

    def set_options(self, **kwargs):
        return update_config(self.root, settings_patch({**self.options, **kwargs}))

    def cache(self):
        rows = {model: dict(source='agy_usage', synced_at=utc_now(), remaining_pct=pct, pool=pool)
                for model, pct, pool in [('gemini', 64, 'gemini'), ('claude', 2, 'claude_gpt')]}
        (self.root / CACHE).write_text(json.dumps(dict(status='ok', quotas=rows)))

    def test_legacy_native_config_never_switches_subscription_by_label(self):
        update_config(self.root, {'roles': {'advisor': {'provider': 'Claude Opus'}},
                                  'collectors': {'quotas': {'enabled': True}}})
        self.cache()
        self.store.set_quota('advisor', 81)
        save_claude_snapshot(self.root, {'rate_limits': {'five_hour': {'used_percentage': 24}}})
        snap = self.app.snapshot()
        self.assertEqual(snap['quotas']['hub']['remaining_pct'], 64)
        self.assertEqual(snap['quotas']['advisor']['remaining_pct'], 76)
        self.assertFalse(snap['telemetry']['settings']['models'])
        self.assertEqual(snap['telemetry']['settings']['claude_source'], 'claude_code')
        self.set_options(claude_source='claude_gpt', models=False)
        self.assertEqual(self.app.snapshot()['quotas']['advisor']['remaining_pct'], 2)
        self.set_options(claude=False, models=False)
        self.assertEqual(self.app.snapshot()['quotas']['advisor']['remaining_pct'], 81)
        self.set_options(models=False)
        self.assertEqual(self.app.snapshot()['quotas']['advisor']['remaining_pct'], 76)

    def test_missing_subscription_cannot_use_shared_pool_or_manual_quota(self):
        self.cache()
        self.store.set_quota('advisor', 98)
        self.set_options(models=False)
        snap = self.app.snapshot()
        self.assertIsNone(snap['quotas']['advisor']['remaining_pct'])
        self.assertEqual(snap['telemetry']['channels']['advisor']['status'], 'waiting_for_claude')
        self.assertEqual(snap['routing']['gate_budget']['mode'], 'unknown_quota')

    def test_source_settings_are_local_live_only_and_atomic(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(self.app))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        def post(data, path='/api/collectors', headers=None):
            conn = HTTPConnection('127.0.0.1', server.server_port, timeout=3)
            try:
                conn.request('POST', path, json.dumps(data),
                             {'Content-Type': 'application/json', **(headers or {})})
                response = conn.getresponse()
                response.read()
                return response.status
            finally:
                conn.close()
        local = {'X-TriBody-Local': '1'}
        self.assertEqual(post(self.options), 403)
        self.assertEqual(post(self.options, headers={**local, 'Origin': 'https://example.invalid'}), 403)
        for malformed in [dict(self.options, codex='yes'), dict(self.options, claude_source='other'),
                          dict(self.options, command='never'), {}]:
            self.assertEqual(post(malformed, headers=local), 400)
        self.assertEqual(post(settings_patch(self.options), '/api/config'), 200)
        self.assertFalse(preferences(self.store.get_config())['codex'])
        self.app.configure(demo=True)
        self.assertEqual(post(self.options, headers=local), 403)
        self.app.configure(demo=False)
        opt = dict(self.options, gemini=False, models=False, codex=False)
        self.assertEqual(post(opt, headers=local), 200)
        self.assertEqual(preferences(self.store.get_config()), opt)

    def test_native_reader_stops_before_late_response_and_restarts(self):
        started, finish = threading.Event(), threading.Event()
        def slow(**kwargs):
            started.set()
            finish.wait(4)
            return {'rateLimits': {'primary': {'usedPercent': 33}}}
        opt = dict(self.options, gemini=False, models=False)
        with patch('tribody.quota_collectors.read_codex', side_effect=slow):
            self.app.configure(patch=settings_patch(opt))
            self.assertTrue(started.wait(2))
            first = self.app.quota_collector.thread
            self.app.configure(patch=settings_patch(dict(opt, codex=False)))
            finish.set()
            first.join(2)
            self.assertFalse((self.root / 'native-quotas.json').exists())
            self.app.configure(patch=settings_patch(opt))
            second = self.app.quota_collector.thread
            self.assertIsNot(first, second)
            self.app.configure(demo=True)
            second.join(2)
            self.assertFalse(second.is_alive())

    def test_task_binding_controls_task_activity_without_claiming_model_activity(self):
        task_id = self.store.create_task('Local example', owner='executor')['task_id']
        agent = '11111111-2222-4333-8444-555555555555'
        self.app.activity_observer.bind(task_id, agent)
        self.set_options(tasks=True)
        observation = {task_id: dict(agent_id=agent, runtime_status='idle', checked_at=utc_now(),
                                     available=True, events=[{'target': 'local-only'}])}
        path = self.app.activity_observer.snapshot_path
        path.write_text(json.dumps(observation))
        sample = {'status': 'ok', 'unattributed': 0, 'sessions': [
            dict(role='gemini', session_id='AG-01', label='Antigravity', status='running')]}
        with patch('tribody.antigravity.collect_activity', return_value=sample):
            snap = self.app.snapshot(local=True)
            self.assertTrue(snap['orbit']['nodes'][0]['active'])
            self.assertFalse(snap['orbit']['nodes'][1]['active'])
            self.assertEqual(snap['task_activity'][task_id]['runtime_status'], 'idle')
            self.assertNotIn('local-only', json.dumps(self.app.snapshot(local=False)))
            self.assertNotIn(agent, json.dumps(self.app.snapshot(local=False)))
            observation[task_id]['runtime_status'] = 'running'
            path.write_text(json.dumps(observation))
            self.assertTrue(self.app.snapshot()['orbit']['nodes'][1]['active'])
            self.assertNotIn('telemetry', self.app.snapshot(force_demo=True))
