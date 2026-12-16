"""Local-only concurrent scheduling and synthetic external task tests."""
import http.client
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from tribody.__main__ import main
from tribody.server import TriBodyApp, make_handler
from tribody.store import TriBodyStore
from tribody.workflow_sources import assigned, identifier, preview, read_rules, sync_assigned
from tribody.workflows import Workflows

GUID = "11111111-2222-4333-8444-555555555555"
PLAN = {"status": "planned", "steps": ["first"]}
OK = {"status": "completed", "summary": "finished"}
ACCEPT = {"status": "accepted", "summary": "private result"}


class Pipeline(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.store = TriBodyStore(root / "data")
        self.path = root / "projects.json"
        projects = {}
        for name, folder in (("app", "app"), ("other", "other"), ("nested", "app/src"), ("alias", "app")):
            workspace = root / folder
            workspace.mkdir(exist_ok=True)
            (workspace / "test_ok.py").write_text("import unittest\nclass T(unittest.TestCase):\n def test_ok(self): pass\n")
            projects[name] = {"workspace": str(workspace), "verify_commands": ["python3 -m unittest"]}
        self.path.write_text(json.dumps(projects))
        self.q = Workflows(self.store, self.path)
        self.addCleanup(lambda: self.q.close())
        mock = patch("tribody.workflows.run_agent")
        self.agent = mock.start()
        self.addCleanup(mock.stop)

    def add(self, key, project="app", deps=None, mode="run"):
        return self.q.submit(project, key, "test", mode, "request-" + key, depends_on=deps)

    def test_dependencies_verified_all_restart_and_context(self):
        a = self.add("a")
        b = self.add("b", "other")
        child = self.add("child", deps=[b, a])
        self.assertEqual(child, self.add("child", deps=[a, b]))
        for invalid in ([], [a, a], [child], ["T-ABC123"], ["WF-000000000001"], "x"):
            with self.assertRaises(ValueError):
                self.add("child", deps=invalid)
        self.agent.side_effect = [PLAN, OK, ACCEPT, PLAN, OK, ACCEPT, PLAN]
        for _ in range(3):
            self.assertTrue(self.q.run_one())
        waiting = self.q.snapshot(True)[0]["workflow"]["waiting_for"]
        self.assertEqual({i["task_id"] for i in waiting}, {a, b})
        self.q.close()
        self.q = Workflows(self.store, self.path)
        for _ in range(6):
            self.assertTrue(self.q.run_one())
        context = self.agent.call_args.args[1]["prerequisites"]
        parents = {i["task_id"]: i for i in context}
        self.assertEqual(parents[a]["summary"], "private result")
        self.assertNotIn("summary", parents[b])
        self.assertNotIn("prerequisites", self.q.jobs[child])
        self.assertFalse(self.q.snapshot(True)[0]["workflow"]["waiting_for"])
        self.assertNotIn("depends_on", self.q.snapshot(False)[0]["workflow"])

    def test_blocked_parent_skipped_and_no_control_bypass(self):
        a = self.add("blocked")
        b = self.add("child", "other", [a])
        c = self.add("next", "other", mode="plan")
        self.agent.side_effect = [{"status": "blocked", "summary": "login"}, PLAN]
        self.assertTrue(self.q.run_one())
        self.q.control(b, "pause")
        self.q.control(b, "resume")
        self.assertTrue(self.q.run_one())
        self.assertEqual(self.q.jobs[c]["state"], "planned")
        self.assertFalse(self.q.run_one())
        self.assertEqual(self.q.jobs[b]["stage"], "plan")
        self.assertEqual(self.q.snapshot(True)[1]["workflow"]["waiting_for"][0]["state"], "blocked")

    def test_real_worker_overlap_and_workspace_exclusion(self):
        first = self.add("first", mode="plan")
        for name in ("app", "alias", "nested"):
            self.add("next-" + name, name, mode="plan")
        other = self.add("other", "other", mode="plan")
        entered = threading.Barrier(3, timeout=6)
        release = threading.Event()
        def wait(provider, job, spec):
            if job["task_id"] in (first, other):
                entered.wait()
                release.wait(6)
            return PLAN
        self.agent.side_effect = wait
        self.q.start()
        try:
            entered.wait()
            self.assertEqual({k for k,v in self.q.jobs.items() if v["state"] == "running"}, {first, other})
            self.assertEqual(self.agent.call_count, 2)
        finally:
            release.set()
        deadline = time.monotonic() + 6
        while not all(j["state"] == "planned" for j in self.q.jobs.values()) and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual(self.agent.call_count, 5)
        self.assertTrue(all(j["state"] == "planned" for j in self.q.jobs.values()))
        self.assertEqual(len(json.loads(self.q.path.read_text())), 5)

    def test_busy_workspace_aliases_and_limit(self):
        self.add("first")
        self.add("second")
        self.add("alias", "alias")
        self.add("nested", "nested")
        self.q._claim()
        self.assertIsNone(self.q._claim())
        self.add("other", "other")
        self.q.workers = 1
        self.assertIsNone(self.q._claim())
        self.q.workers = 2
        self.assertEqual(self.q._claim()[1]["project"], "other")

    def test_uncertain_writer_blocks_only_overlapping_projects(self):
        old = self.add("old")
        self.agent.side_effect = [PLAN]
        self.assertTrue(self.q.run_one())
        self.q._claim()
        self.q.close()
        self.q = Workflows(self.store, self.path)
        self.assertEqual(self.q.jobs[old]["state"], "interrupted")
        self.add("nested", "nested")
        other = self.add("other", "other")
        self.assertEqual(self.q._claim()[1]["task_id"], other)
        self.assertIsNone(self.q._claim())

    def test_agent_environment_excludes_external_credentials(self):
        from tribody.workflow_runner import _agent_env
        with patch.dict("os.environ", {"JIRA_API_TOKEN":"fake","LARK_APP_SECRET":"fake","FEISHU_TOKEN":"fake"}):
            env = _agent_env()
            for key in ("JIRA_API_TOKEN","LARK_APP_SECRET","FEISHU_TOKEN"):
                self.assertNotIn(key, env)

    def test_legacy_dependency_and_disconnected_queue(self):
        old = self.add("old")
        self.q.close()
        legacy = self.store.data_dir
        (legacy / "projects.json").write_text(self.path.read_text())
        store = TriBodyStore(legacy.parent / "live")
        self.q = Workflows(store, self.path)
        self.q.attach(legacy)
        child = self.add("new", "other", [old])
        self.q.close()
        self.q = Workflows(store, self.path)
        self.assertFalse(self.q.run_one())
        self.assertEqual(self.q.snapshot(True)[0]["workflow"]["waiting_for"][0]["state"], "missing")
        self.q.attach(legacy)
        self.agent.side_effect = [PLAN, OK, ACCEPT, PLAN]
        for _ in range(5):
            self.assertTrue(self.q.run_one())
        self.assertEqual(self.q.jobs[child]["stage"], "execute")

    def test_opt_in_sync_marker_no_implicit_run_and_repeated_import(self):
        path = self.store.data_dir / "workflow-sources.json"
        self.assertEqual(read_rules(path, self.q.projects), {})
        rule = {"project": "app", "mode": "plan", "prefix": "[TriBody]"}
        path.write_text(json.dumps({"jira": dict(rule, prefix="")}))
        with self.assertRaises(ValueError):
            read_rules(path, self.q.projects)
        path.write_text(json.dumps({"jira": rule}))
        self.q.close()
        self.q = Workflows(self.store, self.path)
        items = [{"title": "unrelated", "source": {"kind": "jira", "id": "QA-2"}},
                 {"title": "[TriBody] goal", "source": {"kind": "jira", "id": "QA-1"}}]
        with patch("tribody.workflow_sources.assigned", return_value=items), \
             patch("tribody.workflow_sources.preview", return_value=dict(items[1], brief="test")) as read:
            for count in (1, 0):
                result = sync_assigned(self.q, "jira", self.q.sources["jira"])
                self.assertEqual(result["imported"], count)
            read.assert_called_once()
        self.assertEqual(next(iter(self.q.jobs.values()))["mode"], "plan")
        self.agent.assert_not_called()

    def test_http_import_cli_preview_dedup_and_local_only(self):
        self.q.close()
        app = TriBodyApp(self.store.data_dir, workflow_projects=self.path)
        self.q = app.workflows
        parent = self.add("parent")
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        cli = ["--data-dir", str(self.store.data_dir), "workflow", "--port", str(server.server_port)]
        item = {"title": "example", "brief": "details", "source": {"kind": "jira", "id": "APP-1"}}
        with patch("tribody.server.preview", return_value=item) as read, patch("builtins.print"), \
             patch("tribody.__main__._configure_console_utf8"):
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port)
            self.addCleanup(conn.close)
            conn.request("POST", "/api/workflows/source", json.dumps(dict(kind="jira", reference="APP-1")),
                         {"Content-Type": "application/json","X-TriBody-Workflow":"1","Origin":"https://invalid.test"})
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.status, 403)
            read.assert_not_called()
            args = cli + ["import", "jira", "APP-1"]
            self.assertEqual(main(args), 0)
            self.assertEqual(len(self.q.jobs), 1)
            for _ in range(2):
                self.assertEqual(main(args + ["--project", "app", "--mode", "run", "--depends-on", parent]), 0)
        self.assertEqual(len(self.q.jobs), 2)
        self.assertEqual(self.q.snapshot(True)[0]["workflow"]["depends_on"], [parent])
        self.assertNotIn("source", self.q.snapshot(False)[0]["workflow"])
        self.agent.assert_not_called()


class AdapterTests(unittest.TestCase):
    def test_reference_validation(self):
        self.assertEqual(identifier("jira", "https://jira.invalid/browse/ab-2?x=1"), "AB-2")
        self.assertEqual(identifier("feishu", "https://applink.feishu.cn/client/todo/task?guid="+GUID), GUID)
        for kind, value in (("jira", "--help"), ("feishu","T100"), ("jira","XX-1;id"), ("unknown",GUID)):
            with self.assertRaises(ValueError):
                preview(kind, value)

    def test_normalize_sources_and_fail_closed(self):
        issue = {"key":"APP-1","fields":{"summary":"example","resolution":{"name":""},"comment":"private",
                 "description":{"type":"doc","content":[{"type":"paragraph","content":[{"type":"text","text":"hello"}]}]}}}
        with patch("tribody.workflow_sources._read", return_value=[issue]):
            self.assertEqual(len(assigned("jira")), 1)
        with patch("tribody.workflow_sources._read", return_value=issue):
            info = preview("jira", "app-1")
            self.assertEqual(info["brief"], "hello")
            self.assertNotIn("private", str(info))
            with self.assertRaises(ValueError):
                preview("jira","APP-2")
            issue["fields"]["status"] = {"statusCategory":{"key":"done"}}
            with self.assertRaises(ValueError):
                preview("jira","APP-1")
        task = dict(guid=GUID,summary="title",description="notes",completed_at="0")
        envelope = dict(ok=True,identity="user",data={"task":task})
        with patch("tribody.workflow_sources.shutil.which",return_value="lark-cli"), \
             patch("tribody.workflow_sources.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([],0,stdout=json.dumps(envelope))
            self.assertEqual(preview("feishu", GUID)["brief"], "notes")
            self.assertIn("--as",run.call_args.args[0])
            run.return_value = subprocess.CompletedProcess([],1,stderr="private details")
            with self.assertRaises(ValueError) as error:
                preview("feishu", GUID)
            self.assertNotIn("private",str(error.exception))
