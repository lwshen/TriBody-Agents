import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tribody.task_activity import ActivityObserver, normalize_tools
from tribody.config import save_config
from tribody.store import TriBodyStore
from tribody.server import TriBodyApp

AGENT = '11111111-2222-4333-8444-555555555555'


class ActivityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = TriBodyStore(self.root)
        self.task = self.store.create_task('Synthetic activity task', progress=32)
        cfg = self.store.get_config()
        cfg['collectors']['activity']['enabled'] = True
        save_config(self.root, cfg)
        self.observer = ActivityObserver(self.store)
        self.observer.bind(self.task['task_id'], AGENT)

    def tearDown(self):
        self.tmp.cleanup()

    def test_only_allowlisted_tool_metadata_is_saved(self):
        raw = {'items':[
            {'type':'reasoning','text':'private-thought'},
            {'type':'assistant_message','text':'not-a-tool'},
            {'type':'tool_call','callId':'1','name':'Bash','status':'completed','detail':{'type':'shell','command':'TOKEN=private-value python3 script.py\ngit status --secret private-value','output':'private-output'}},
            {'type':'tool_call','callId':'2','name':'Read','status':'completed','detail':{'type':'read','filePath':'/private/example/.env','content':'private-content'}},
        ]}
        normalized = normalize_tools(raw)
        text = json.dumps(normalized)
        for secret in ('private-thought','not-a-tool','private-value','private-output','private-content','/private/example'):
            self.assertNotIn(secret,text)
        self.assertEqual(len(normalized),2)
        self.assertEqual(normalized[0]['target'],'git status')
        self.assertEqual(normalized[1]['target'],'[sensitive file]')
        self.assertIsNone(normalized[0]['at'])
        self.assertEqual(normalize_tools(raw,normalized)[0]['observed_at'],normalized[0]['observed_at'])

    def collect(self, status='idle'):
        info={'Id':AGENT,'Provider':'claude','Model':'example-model','Status':status,'UpdatedAt':'2026-01-01T00:00:00Z','PendingPermissions':[]}
        logs={'agentId':AGENT,'items':[{'type':'tool_call','callId':'x','name':'Write','status':'completed','detail':{'type':'write','filePath':'/private/project/state.md','content':'do-not-store'}}]}
        with patch('tribody.task_activity.read_paseo',side_effect=[info,logs]) as read:
            self.observer.collect()
        return read

    def test_idle_does_not_mark_task_done_and_filters_since_creation(self):
        read=self.collect()
        snapshot=self.observer.snapshots()[self.task['task_id']]
        self.assertEqual(snapshot['runtime_status'],'idle')
        self.assertEqual(snapshot['provider'],'claude')
        self.assertEqual(self.store.get_tasks()[0]['status'],'in_progress')
        self.assertEqual(self.store.get_tasks()[0]['progress'],32)
        self.assertIn('--since',read.call_args_list[1].args[0])
        self.assertNotIn('do-not-store',self.observer.snapshot_path.read_text())

    def test_unavailable_or_stale_is_not_running(self):
        self.collect('running')
        old=self.observer.snapshots()[self.task['task_id']]['checked_at']
        with patch('tribody.task_activity.read_paseo',side_effect=RuntimeError('private-error')):
            self.observer.collect()
        value=self.observer.snapshots()[self.task['task_id']]
        self.assertEqual(value['runtime_status'],'unknown')
        self.assertEqual(value['checked_at'],old)
        self.assertNotIn('private-error',self.observer.snapshot_path.read_text())
        self.collect('running')
        raw=json.loads(self.observer.snapshot_path.read_text())
        raw[self.task['task_id']]['checked_at']=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(minutes=2)).isoformat()
        self.observer.snapshot_path.write_text(json.dumps(raw))
        self.assertEqual(self.observer.snapshots()[self.task['task_id']]['runtime_status'],'unknown')

    def test_disabled_does_not_read_agent(self):
        cfg=self.store.get_config();cfg['collectors']['activity']['enabled']=False;save_config(self.root,cfg)
        with patch('tribody.task_activity.read_paseo') as read:
            self.assertFalse(self.observer.collect()['enabled'])
            read.assert_not_called()
        self.assertEqual(self.observer.snapshots()[self.task['task_id']]['runtime_status'],'disabled')

    def test_invalid_binding_and_session_mismatch_rejected(self):
        with self.assertRaises(ValueError):self.observer.bind('missing',AGENT)
        with self.assertRaises(ValueError):self.observer.bind(self.task['task_id'],'--help')
        with patch('tribody.task_activity.read_paseo',side_effect=[{'Id':'wrong'},{'agentId':AGENT,'items':[]}]):self.observer.collect()
        self.assertEqual(self.observer.snapshots()[self.task['task_id']]['runtime_status'],'unknown')

    def test_permission_wait_is_visible(self):
        with patch('tribody.task_activity.read_paseo',side_effect=[{'Id':AGENT,'Provider':'claude','Status':'running','PendingPermissions':[{'secret':'hidden'}]},{'agentId':AGENT,'items':[]}]):self.observer.collect()
        self.assertEqual(self.observer.snapshots()[self.task['task_id']]['runtime_status'],'waiting_permission')
        self.assertNotIn('hidden',self.observer.snapshot_path.read_text())

    def test_rebinding_never_shows_previous_agents_history(self):
        self.collect('running')
        other = 'aaaaaaaa-2222-4333-8444-555555555555'
        self.observer.bind(self.task['task_id'],other)
        snapshot=self.observer.snapshots()[self.task['task_id']]
        self.assertEqual(snapshot['runtime_status'],'unknown')
        self.assertFalse(snapshot.get('events'))
        with patch('tribody.task_activity.read_paseo',side_effect=RuntimeError('unavailable')):
            self.observer.collect()
        snapshot=self.observer.snapshots()[self.task['task_id']]
        self.assertEqual(snapshot['agent_id'],other)
        self.assertFalse(snapshot.get('events'))

    def test_live_snapshot_exposes_metadata_and_demo_stays_isolated(self):
        self.collect()
        app=TriBodyApp(self.root)
        self.assertEqual(app.snapshot()['task_activity'][self.task['task_id']]['runtime_status'],'idle')
        demo=app.snapshot(force_demo=True)
        self.assertNotIn('task_activity',demo)
        self.assertNotIn(AGENT,json.dumps(demo))
