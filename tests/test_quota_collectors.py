import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tribody.config import save_config
from tribody.store import TriBodyStore
from tribody.quota_collectors import QuotaCollector, codex_windows, antigravity_windows, claude_windows, save_claude_snapshot

FUTURE = '2099-01-01T00:00:00Z'

class QuotaCollectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.store = TriBodyStore(self.root)
        cfg = self.store.get_config()
        cfg['collectors']['quotas']['enabled'] = True
        cfg['routing']['quota_stale_after_seconds'] = 900
        save_config(self.root, cfg)
        self.collector = QuotaCollector(self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def test_codex_percent_direction_and_windows(self):
        result = codex_windows({'rateLimits':{'primary':{'usedPercent':25,'windowDurationMins':10080},'secondary':{'usedPercent':90,'windowDurationMins':300}}})
        self.assertEqual([x['remaining_pct'] for x in result],[75,10])
        self.assertEqual([x['window_label'] for x in result],['7d','5h'])
        self.assertEqual(codex_windows({'rateLimits':{'primary':{'usedPercent':True}}}),[])
        self.assertEqual(codex_windows({'rateLimits':{'primary':{'usedPercent':float('nan')}}}),[])

    def test_antigravity_never_confuses_claude_pool(self):
        result = antigravity_windows({'command':{'data':{'groups':[
            {'name':'Gemini Models','buckets':[{'remaining_fraction':.375,'window':'weekly','reset_time':FUTURE},{'remaining_fraction':1,'window':'5h','reset_time':FUTURE}]},
            {'name':'Claude and GPT models','buckets':[{'remaining_fraction':0,'window':'weekly'}]},
        ]}}})
        self.assertEqual([x['remaining_pct'] for x in result],[37.5,100])
        self.collector.apply('hub',result,'auto:antigravity')
        self.assertEqual(self.store.get_quotas()['hub']['remaining_pct'],37.5)

    def test_claude_capture_retains_only_native_quota_fields(self):
        payload = {'rate_limits':{'five_hour':{'used_percentage':25,'resets_at':4070908800},'seven_day':{'used_percentage':70,'resets_at':4070908800}},'transcript_path':'private','secret':'do-not-store','context_window':{'used_percentage':99}}
        self.assertTrue(save_claude_snapshot(self.root,payload))
        saved=(self.root/'claude-quota.json').read_text()
        self.assertNotIn('private',saved)
        self.assertNotIn('do-not-store',saved)
        self.assertNotIn('context_window',saved)
        self.assertEqual(self.collector.refresh_claude(),'ok')
        first=self.store.get_quotas()['advisor']
        self.assertEqual(first['remaining_pct'],30)
        self.collector.refresh_claude()
        self.assertEqual(self.store.get_quotas()['advisor']['synced_at'],first['synced_at'])
        self.assertFalse(save_claude_snapshot(self.root,{'context_window':{'used_percentage':20}}))

    def test_stale_values_and_reset_are_unknown(self):
        old=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=1)).isoformat()
        self.store.set_quota('hub',50,source='auto:antigravity',observed_at=old)
        self.store.set_quota('executor',40,source='manual')
        value=self.store.get_quotas()['hub']
        self.assertIsNone(value['remaining_pct'])
        self.assertEqual(value['last_known_remaining_pct'],50)
        self.assertEqual(json.loads(self.store.quotas_path.read_text())['hub']['remaining_pct'],50)
        self.store.set_quota('advisor',90,source='auto:claude-statusline',resets_at='2000-01-01T00:00:00Z')
        self.assertIsNone(self.store.get_quotas()['advisor']['remaining_pct'])
        self.assertEqual(self.store.get_quotas()['executor']['remaining_pct'],40)

    def test_disabled_does_not_run_commands_or_capture(self):
        cfg=self.store.get_config();cfg['collectors']['quotas']['enabled']=False;save_config(self.root,cfg)
        with patch('tribody.quota_collectors.read_codex') as reader:
            self.assertFalse(self.collector.collect()['enabled'])
            self.assertEqual(self.collector.refresh_claude(),'disabled')
            reader.assert_not_called()

    def test_failure_preserves_timestamp_and_redacts_errors(self):
        self.store.set_quota('executor',55,source='auto:codex')
        before=self.store.get_quotas()['executor']['synced_at']
        with patch('tribody.quota_collectors.read_codex',side_effect=RuntimeError('private-token')), patch('tribody.quota_collectors.read_antigravity',return_value={}):
            result=self.collector.collect()
        self.assertEqual(result['providers']['codex'],'unavailable')
        self.assertEqual(result['providers']['claude'],'waiting_for_claude')
        self.assertEqual(self.store.get_quotas()['executor']['synced_at'],before)
        self.assertNotIn('private-token',(self.root/'quota-collection.json').read_text())

    def test_stale_claude_snapshot_not_refreshed(self):
        old=(dt.datetime.now(dt.timezone.utc)-dt.timedelta(hours=1)).isoformat()
        (self.root/'claude-quota.json').write_text(json.dumps({'observed_at':old,'windows':[{'window_label':'5h','remaining_pct':99,'resets_at':FUTURE}]}))
        self.assertEqual(self.collector.refresh_claude(),'stale')
        self.assertIsNone(self.store.get_quotas()['advisor']['remaining_pct'])
