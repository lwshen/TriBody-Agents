"""No real model calls. Workspaces, receipts and HTTP clients use isolated test data."""
import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tribody.__main__ import main
from tribody.config import save_config
from tribody.server import TriBodyApp, make_handler
from tribody.store import TriBodyStore
from tribody.workflows import Workflows


PLAN = {"status": "planned", "steps": ["first", "second"]}
OK = {"status": "completed", "summary": "private evidence"}
ACCEPT = {"status": "accepted", "summary": "reviewed"}


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.ws = self.root / "example"
        self.ws.mkdir()
        (self.ws / "test_a.py").write_text("import unittest\nclass A(unittest.TestCase):\n def test_ok(self): pass\n")
        self.store = TriBodyStore(self.root / "runtime")
        self.path = self.root / "projects.json"
        self.profile = {"example": {"workspace": str(self.ws), "verify_commands": ["python3 -m unittest"]}}
        self.path.write_text(json.dumps(self.profile))
        self.queue = Workflows(self.store, self.path)
        self.addCleanup(lambda: self.queue.close())
        mock = patch("tribody.workflows.run_agent")
        self.agent = mock.start()
        self.addCleanup(mock.stop)
        self.agent.side_effect = [PLAN, OK, OK, ACCEPT]
        self.fields = dict(project="example", title="Build sample", brief="Private brief",
                           mode="run", request_id="example-request")

    def run_steps(self, count):
        for _ in range(count):
            self.assertTrue(self.queue.run_one())

    def test_ordered_execution_real_verification_and_idempotency(self):
        self.store.create_task("existing plan", stage="plan")
        self.assertFalse(self.queue.run_one())
        with ThreadPoolExecutor(max_workers=5) as pool:
            ids = list(pool.map(lambda _: self.queue.submit(**self.fields), range(10)))
        self.assertEqual(len(set(ids)), 1)
        with self.assertRaises(ValueError):
            self.queue.submit(**{**self.fields, "title": "different request"})
        self.run_steps(4)
        self.assertFalse(self.queue.snapshot(True)[0]["receipt_verified"])
        self.run_steps(1)
        self.assertFalse(self.queue.run_one())
        row = self.queue.snapshot(True)[0]
        self.assertEqual(row["status"], "done")
        self.assertEqual(row["workflow"]["count"], 2)
        self.assertTrue(row["receipt_verified"])
        self.assertEqual(row["workflow"]["checks"]["verdict"], "PASS")
        self.assertTrue((self.queue.directory / row["workflow"]["checks"]["receipt"]).exists())
        self.assertEqual(self.store.get_tasks()[0]["stage"], "plan")
        self.assertNotIn("private evidence", str(self.queue.snapshot(False)))
        self.assertNotIn("Private brief", str(self.queue.snapshot(False)))
        self.assertEqual(self.agent.call_count, 4)
        self.assertEqual(self.queue.submit(**self.fields), ids[0])

    def test_plan_only_then_pause_at_step_boundary(self):
        task = self.queue.submit(**{**self.fields, "mode": "plan"})
        self.run_steps(1)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.queue.jobs[task]["state"], "planned")
        self.queue.control(task, "resume")

        def pause(*args):
            self.assertFalse(self.queue.run_one())
            self.queue.control(task, "pause")
            return OK
        self.agent.side_effect = pause
        self.run_steps(1)
        self.assertEqual(self.queue.jobs[task]["state"], "paused")
        self.assertFalse(self.queue.run_one())
        self.queue.close()
        self.queue = Workflows(self.store, self.path)
        self.agent.side_effect = [OK, ACCEPT]
        self.queue.control(task, "resume")
        self.run_steps(3)
        self.assertEqual(self.queue.jobs[task]["state"], "done")
        self.assertEqual(self.agent.call_count, 4)

    def test_interruption_requires_reconciliation_and_single_writer(self):
        task = self.queue.submit(**self.fields)
        self.run_steps(1)
        self.queue._claim()
        with self.assertRaises(OSError):
            Workflows(self.store, self.path)
        self.queue.close()
        self.queue = Workflows(self.store, self.path)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.queue.jobs[task]["state"], "interrupted")
        with self.assertRaises(ValueError):
            self.queue.control(task, "resume")
        self.queue.control(task, "resume", "Checked old process; no changes")
        self.run_steps(1)
        self.assertEqual(len(self.queue.jobs[task]["completed"]), 1)

    def test_quota_wait_and_critical_review(self):
        save_config(self.store.data_dir, {"routing": {"must_consult_projects": ["example"],
                                                       "hub_fallback_role": "executor"}})
        task = self.queue.submit(**self.fields)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.queue.jobs[task]["state"], "advisor")
        self.queue.control(task, "resume", "Reviewed")
        self.store.set_quota("executor", 12)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.queue.jobs[task]["state"], "quota")
        self.store.set_quota("executor", None)
        self.assertFalse(self.queue.run_one())
        self.store.set_quota("executor", 90)
        self.store.set_quota("hub", 5)
        self.run_steps(1)
        self.assertEqual(self.agent.call_args.args[0], "codex")

    def test_failures_do_not_claim_success(self):
        self.agent.side_effect = [{"status": "planned", "steps": []},
                                  {"status": "blocked", "summary": "MFA"},
                                  subprocess.TimeoutExpired("mock", 1)]
        task = self.queue.submit(**self.fields)
        for i, state in enumerate(["blocked", "blocked", "interrupted"]):
            if i:
                self.queue.control(task, "resume", "resolved")
            self.run_steps(1)
            self.assertEqual(self.queue.jobs[task]["state"], state)
            self.assertFalse(self.queue.run_one())
            self.assertFalse(self.queue.snapshot(True)[0]["receipt_verified"])

    def test_failed_checks_rework_then_arbitration_then_stop(self):
        (self.ws / "test_a.py").write_text("import unittest\nclass A(unittest.TestCase):\n def test_fail(self): self.fail()\n")
        self.agent.side_effect = [PLAN, OK, OK, OK, OK, OK]
        task = self.queue.submit(**self.fields)
        self.run_steps(8)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.queue.jobs[task]["state"], "advisor")
        self.assertIn("python3 -m unittest", self.queue.jobs[task]["feedback"])
        self.queue.control(task, "resume", "Consulted, try one last time")
        self.run_steps(2)
        self.assertEqual(self.queue.jobs[task]["state"], "stopped")
        self.assertEqual(self.queue.jobs[task]["rework_count"], 3)
        self.assertFalse(self.queue.run_one())
        with self.assertRaises(ValueError):
            self.queue.control(task, "resume")

    def test_review_can_request_rework_and_detect_changed_workspace(self):
        self.agent.side_effect = [PLAN, OK, OK, {"status": "rework", "summary": "edge case"}, OK, ACCEPT]
        task = self.queue.submit(**self.fields)
        self.run_steps(5)
        self.assertEqual(self.queue.jobs[task]["feedback"], "edge case")
        self.run_steps(2)
        (self.ws / "extra.txt").write_text("changed")
        self.run_steps(1)
        self.assertEqual(self.queue.jobs[task]["stage"], "verify")
        self.assertEqual(self.queue.jobs[task]["state"], "blocked")

    def test_profile_change_and_unsafe_commands(self):
        task = self.queue.submit(**self.fields)
        self.queue.close()
        self.profile["example"]["timeout"] = 100
        self.path.write_text(json.dumps(self.profile))
        self.queue = Workflows(self.store, self.path)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.queue.jobs[task]["state"], "blocked")
        self.agent.assert_not_called()
        for commands in ([], ["unknown"], ["pytest-other"]):
            self.profile["example"]["verify_commands"] = commands
            self.path.write_text(json.dumps(self.profile))
            with self.assertRaises(ValueError):
                Workflows(self.store, self.path)

    def test_agent_subprocess_contract(self):
        from tribody.workflow_runner import run_agent
        task = self.queue.submit(**self.fields)
        job = self.queue.jobs[task]
        original = subprocess.run
        def fake(argv, **kwargs):
            self.assertEqual(argv[1:], ["exec", "--sandbox", "read-only", "-"])
            program = "import sys; assert 'Private brief' in sys.stdin.read(); print(" + repr(json.dumps(PLAN)) + ")"
            return original([sys.executable, "-c", program], **kwargs)
        with patch("tribody.workflow_runner.shutil.which", return_value="fake"), \
             patch("tribody.workflow_runner.subprocess.run", side_effect=fake):
            self.assertEqual(run_agent("codex", job, self.queue.projects["example"]), PLAN)

    def test_persistence_error_stops_worker_without_retry(self):
        self.queue.submit(**self.fields)
        with patch("tribody.workflows._atomic_write_json", side_effect=OSError("disk full")), \
             self.assertLogs("tribody.workflows", level="ERROR"):
            self.queue.start()
            self.queue.thread.join(timeout=3)
        self.assertTrue(self.queue.failure)
        self.assertEqual(self.queue.snapshot(True)[0]["workflow"]["state"], "interrupted")
        with self.assertRaises(ValueError):
            self.queue.submit(**self.fields)
        self.agent.assert_not_called()

    def test_provider_failure_does_not_publish_raw_output(self):
        from tribody.workflow_runner import run_agent
        self.agent.side_effect = run_agent
        task = self.queue.submit(**self.fields)
        failure = subprocess.CompletedProcess([], 17, stdout="private", stderr="private")
        with patch("tribody.workflow_runner.shutil.which", return_value="fake"), \
             patch("tribody.workflow_runner.subprocess.run", return_value=failure):
            self.run_steps(1)
        self.assertEqual(self.queue.jobs[task]["state"], "blocked")
        reason = self.queue.jobs[task]["reason"]
        self.assertIn("17", reason)
        self.assertNotIn("private", reason)

    def test_resume_only_links_original_and_rechecks_current_step(self):
        original = self.store.create_task("Original", project="example", status="blocked")
        unrelated = self.store.create_task("Other", project="example", status="blocked")
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [PLAN, OK, {"status": "blocked", "summary": "missing input"},
                                  {"status": "blocked", "summary": "still missing"}, OK, ACCEPT]
        self.run_steps(3)
        self.queue.close()
        runtime = self.store.data_dir
        (runtime / "projects.json").write_text(self.path.read_text())
        link = {"task_id": original["task_id"], "step": 2, "summary": "private handoff", "hint": "provide evidence"}
        (runtime / "workflows" / "links.json").write_text(json.dumps({task: link}))
        app = TriBodyApp(runtime, resume_workflows=runtime)
        self.queue = app.workflows
        self.assertFalse(self.queue.run_one())
        with self.assertRaises(ValueError):
            self.queue.submit(**self.fields)
        snap = app.snapshot(local=True)
        self.assertTrue(snap["workflow_controls"])
        self.assertEqual(snap["workflow_projects"], [])
        self.assertEqual([r["task_id"] for r in snap["tasks"]], [task, unrelated["task_id"]])
        w = snap["tasks"][0]["workflow"]
        self.assertEqual(w["linked_task"], original["task_id"])
        self.assertEqual(w["handoff"]["summary"], "private handoff")
        self.assertEqual(w["count"], 1)
        self.assertNotIn("handoff", app.snapshot()["tasks"][0]["workflow"])
        with self.assertRaises(ValueError):
            self.queue.control(task, "resume", "  ", response="resolved", revision=w["revision"])
        self.queue.control(task, "resume", "check again", response="clarify", revision=w["revision"])
        self.run_steps(1)
        self.assertIn("check again", self.agent.call_args.args[1]["guidance"])
        with self.assertRaises(ValueError):
            self.queue.control(task, "resume", "stale response", revision=w["revision"])
        fresh = app.snapshot(local=True)["tasks"][0]["workflow"]
        self.assertEqual(fresh["count"], 1)
        self.queue.control(task, "resume", "new evidence", response="resolved", revision=fresh["revision"])
        self.run_steps(3)
        self.assertEqual(self.queue.jobs[task]["state"], "done")
        self.assertNotIn("new evidence", str(app.snapshot()))
        self.assertEqual(self.queue.jobs[task]["completed"], [OK["summary"], OK["summary"]])

    def test_resume_only_missing_or_duplicate_links(self):
        with self.assertRaises(ValueError):
            TriBodyApp(self.store.data_dir, resume_workflows=self.root)
        self.queue.close()
        (self.queue.directory / "links.json").write_text(json.dumps({"WF-UNKNOWN": {"task_id": "T-ABC123"}}))
        with self.assertRaises(ValueError):
            Workflows(self.store, self.path)

    def test_approval_resumes_once_after_restart_and_only_for_one_step(self):
        from tribody.workflow_runner import prompt_for
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [PLAN, {"status": "blocked", "summary": "permission required",
                                        "blocker": {"kind": "approval", "scope": "check sample A"}},
                                  OK, OK, ACCEPT]
        self.run_steps(2)
        w = self.queue.snapshot(True)[0]["workflow"]
        args = dict(revision=w["revision"], request=w["blocker"]["request"], response="approve")
        self.assertEqual(w["blocker"]["route"], "worker")
        self.queue.control(task, "decide", **args)
        self.assertEqual(self.queue.jobs[task]["state"], "queued")
        with self.assertRaises(ValueError):
            self.queue.control(task, "decide", **args)
        self.queue.close()
        self.queue = Workflows(self.store, self.path)
        self.store.set_quota("executor", 10)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.queue.jobs[task]["state"], "quota")
        self.store.set_quota("executor", 90)
        self.queue.control(task, "pause")
        self.assertFalse(self.queue.run_one())
        self.queue.control(task, "resume")
        self.run_steps(1)
        call = self.agent.call_args.args[1]
        self.assertNotEqual(w["run_id"], call["run_id"])
        self.assertIn('"step_approval": "check sample A"', prompt_for(call))
        self.assertNotIn("step_approval", self.queue.jobs[task])
        self.run_steps(3)
        self.assertEqual(self.queue.jobs[task]["state"], "done")
        self.assertEqual(self.agent.call_count, 5)
        for call in self.agent.call_args_list[3:]:
            self.assertNotIn("check sample A", prompt_for(call.args[1]))
        self.assertFalse(self.queue.run_one())

    def test_changed_approval_is_not_replayed_and_repeat_block_is_not_a_loop(self):
        task = self.queue.submit(**self.fields)
        blocked = {"status": "blocked", "summary": "permission required",
                   "blocker": {"kind": "approval", "scope": "original scope"}}
        self.agent.side_effect = [PLAN, OK, blocked, blocked]
        self.run_steps(3)
        for _ in range(2):
            w = self.queue.snapshot(True)[0]["workflow"]
            self.assertEqual(w["state"], "blocked")
            self.assertIsNone(w["blocker"]["decision"])
            self.assertEqual(w["count"], 1)
            self.assertFalse(self.queue.run_one())
            self.queue.control(task, "decide", response="approve", revision=w["revision"],
                               request=w["blocker"]["request"])
            if _ == 0:
                self.run_steps(1)
        self.queue.jobs[task]["blocker"]["scope"] = "changed"
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.queue.jobs[task]["state"], "interrupted")
        self.assertEqual(self.agent.call_count, 4)

    def test_withdraw_before_claim_and_ignore_late_owner_receipt(self):
        for owner in (False, True):
            task = self.queue.submit(**{**self.fields, "request_id": f"sample-request-{owner}"})
            self.agent.side_effect = [PLAN, {"status": "blocked", "summary": "permission required",
                                            "blocker": {"kind": "approval", "scope": "this sample",
                                                        "requires_owner": owner}}]
            self.run_steps(2)
            w = self.queue.snapshot(True)[0]["workflow"]
            request = w["blocker"]["request"]
            self.queue.control(task, "decide", response="approve", revision=w["revision"], request=request)
            if owner:
                self.queue.claim_owner(task, w["run_id"])
            else:
                self.assertEqual(self.queue.snapshot(True)[0]["workflow"]["pending_request"], request)
            revision = self.queue.jobs[task]["revision"]
            self.queue.control(task, "decide", response="withdraw", revision=revision, request=request)
            with self.assertRaises(ValueError):
                self.queue.control(task, "resume", "late", revision=revision)
            self.assertFalse(self.queue.run_one())
            self.assertEqual(self.queue.jobs[task]["state"], "blocked")
            self.assertEqual(self.queue.jobs[task]["approval"]["decision"], "withdraw")

    def test_owner_approval_is_scoped_local_and_does_not_dispatch_to_worker(self):
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [PLAN, OK, {"status": "blocked", "summary": "waiting for owner",
                                           "blocker": {"kind": "approval", "scope": "one local sample",
                                                       "requires_owner": True}},
                                  {"status": "blocked", "summary": "missing evidence",
                                   "blocker": {"kind": "evidence", "hint": "Report IDs"}}, OK, ACCEPT]
        self.run_steps(3)

        def current():
            return self.queue.snapshot(True)[0]["workflow"]

        w = current()
        self.assertEqual(w["blocker"]["choices"], ["approve", "decline", "evidence"])
        self.assertIsNone(w["blocker"]["decision"])
        params = dict(revision=w["revision"], request=w["blocker"]["request"])
        for override in ({"request": None}, {"revision": None}, {"request": "wrong"}, {"guidance": "extra"}):
            with self.assertRaises(ValueError):
                self.queue.control(task, "decide", response="approve", **{**params, **override})
        with self.assertRaises(ValueError):
            self.queue.control(task, "resume", "not an approval", response="approve", **params)
        self.queue.control(task, "decide", response="decline", **params)
        with self.assertRaises(ValueError):
            self.queue.control(task, "decide", response="approve", **params)
        params["revision"] = current()["revision"]
        self.queue.control(task, "decide", response="approve", **params)
        self.queue.close()
        self.queue = Workflows(self.store, self.path)
        self.assertEqual(current()["blocker"]["decision"], "approve")
        self.assertEqual(current()["blocker"]["choices"], ["withdraw", "evidence"])
        self.assertEqual(current()["count"], 1)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.agent.call_count, 3)
        self.assertNotIn("blocker", self.queue.snapshot(False)[0]["workflow"])
        self.assertNotIn("one local sample", str(self.queue.snapshot(False)))
        params["revision"] = current()["revision"]
        self.queue.control(task, "decide", response="withdraw", **params)
        self.assertEqual(current()["blocker"]["decision"], "withdraw")
        self.assertFalse(self.queue.run_one())
        params["revision"] = current()["revision"]
        (self.ws / "results").write_text("only preliminary evidence")
        self.queue.control(task, "resume", "results", response="evidence", **params)
        self.run_steps(1)
        self.assertNotIn("one local sample", self.agent.call_args.args[1]["guidance"])
        self.assertEqual(current()["blocker"]["choices"], ["evidence"])
        self.assertEqual(current()["blocker"]["hint"], "Report IDs")
        self.assertEqual(current()["count"], 1)
        (self.ws / "report").write_text("final evidence")
        self.queue.control(task, "report", outcome="ready", artifact="report", revision=current()["revision"])
        self.run_steps(3)
        self.assertEqual(current()["state"], "done")
        self.assertNotIn("blocker", current())

    def test_legacy_owner_approval_claimed_once_then_evidence_auto_resumes(self):
        from tribody.workflow_runner import prompt_for
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [PLAN, OK, {"status": "blocked", "summary": "waiting for evidence"}, OK, ACCEPT]
        self.run_steps(3)
        job = self.queue.jobs[task]
        link = {"task_id": "T-AABBCC", "step": 2, "run_id": job["run_id"],
                "blocker": {"kind": "approval", "scope": "private owner scope"}}
        self.queue.links[task] = link
        (self.queue.directory / "links.json").write_text(json.dumps({task: link}))
        w = self.queue.snapshot(True)[0]["workflow"]
        self.assertFalse(self.queue.claim_owner(task, job["run_id"])["ready"])
        job["approval"] = dict(decision="approve", request=w["blocker"]["request"],
                               run_id=job["run_id"], scope=link["blocker"]["scope"])
        self.queue._save(job)
        self.queue.close()
        self.queue = Workflows(self.store, self.path)
        self.assertEqual(self.queue.jobs[task]["state"], "owner_wait")
        with self.assertRaises(ValueError):
            self.queue.claim_owner(task, "old-run")
        receipt = self.queue.claim_owner(task, job["run_id"])
        self.assertEqual(receipt["scope"], "private owner scope")
        self.assertTrue(receipt["ready"])
        self.assertFalse(self.queue.run_one())
        self.queue.close()
        self.queue = Workflows(self.store, self.path)
        with self.assertRaises(ValueError):
            self.queue.claim_owner(task, job["run_id"])
        with self.assertRaises(ValueError):
            self.queue.control(task, "resume", "unversioned receipt")
        with self.assertRaises(ValueError):
            self.queue.control(task, "resume", "not actually run", revision=receipt["revision"])
        self.queue.control(task, "report", "waiting for external approval", outcome="permission",
                           revision=receipt["revision"])
        self.assertFalse(self.queue.run_one())
        (self.ws / "results.md").write_text("actual results")
        self.queue.control(task, "report", "sample results", outcome="ready", artifact="results.md",
                           revision=self.queue.jobs[task]["revision"])
        self.run_steps(1)
        prompt = prompt_for(self.agent.call_args.args[1])
        self.assertNotIn("private owner scope", prompt)
        self.assertIn("sample results", prompt)
        self.run_steps(2)
        self.assertEqual(self.queue.jobs[task]["state"], "done")

    def test_linked_approval_rejects_changed_scope_and_expires_on_new_run(self):
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [PLAN, {"status": "blocked", "summary": "first block"},
                                  {"status": "blocked", "summary": "login",
                                   "blocker": {"kind": "login"}}, OK]
        self.run_steps(2)
        link = {"task_id": "T-ABC123", "step": 1, "run_id": self.queue.jobs[task]["run_id"],
                "summary": "First request", "blocker": {"kind": "approval", "scope": "old"}}
        self.queue.links[task] = link
        first = self.queue.snapshot(True)[0]["workflow"]
        self.assertEqual(first["blocker"]["scope"], "old")
        link["blocker"]["scope"] = "changed"
        with self.assertRaises(ValueError):
            self.queue.control(task, "decide", response="approve", revision=first["revision"],
                               request=first["blocker"]["request"])
        (self.ws / "evidence.md").write_text("owner evidence")
        fresh = self.queue.snapshot(True)[0]["workflow"]
        self.queue.control(task, "resume", "evidence.md", response="evidence", revision=fresh["revision"],
                           request=fresh["blocker"]["request"])
        self.run_steps(1)
        fresh = self.queue.snapshot(True)[0]["workflow"]
        self.assertNotIn("handoff", fresh)
        self.assertEqual(fresh["blocker"]["choices"], ["login"])
        with self.assertRaises(ValueError):
            self.queue.control(task, "decide", response="approve", revision=fresh["revision"])
        self.queue.control(task, "resume", response="login", revision=fresh["revision"])
        self.run_steps(1)
        self.assertIn("登录", self.agent.call_args.args[1]["guidance"])

    def test_free_text_and_unscoped_requests_do_not_offer_approval(self):
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [{"status": "blocked", "summary": "同意授权",
                                   "blocker": spec} for spec in
                                  [None, {"kind": "approval"}, {"kind": "approval", "scope": "x"*501},
                                   {"kind": "custom", "choices": ["approve"]}]]
        for _ in range(4):
            self.run_steps(1)
            w = self.queue.snapshot(True)[0]["workflow"]
            self.assertNotIn("approve", w["blocker"]["choices"])
            self.queue.control(task, "resume", "clarification", response="clarify", revision=w["revision"])

    def test_permission_check_legacy_form_new_form_and_single_owner(self):
        from tribody.workflow_runner import prompt_for
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [PLAN, OK, {"status": "blocked", "summary": "no results",
                                            "blocker": {"kind": "evidence"}}]
        self.run_steps(3)

        def current():
            return self.queue.snapshot(True)[0]["workflow"]

        def report(outcome, note=""):
            self.queue.control(task, "report", note, revision=current()["revision"], outcome=outcome)

        with self.assertRaises(ValueError):
            report("check_permission")
        report("permission", "external check needed")
        w = current()
        self.assertEqual(w["work"]["permission_choices"], ["check_permission", "prepare", "ready"])
        self.assertFalse(self.queue.claim_owner(task, w["run_id"])["ready"])
        for revision in (None, "expired"):
            with self.assertRaises(ValueError):
                self.queue.control(task, "resume", "legacy note", response="clarify", revision=revision)
        self.queue.control(task, "resume", "legacy note", response="clarify", revision=w["revision"])
        self.assertEqual(current()["work"]["check"], "requested")
        self.assertNotIn("clarify", current()["blocker"]["choices"])
        self.assertEqual(current()["work"]["note"], "legacy note")
        self.assertFalse(self.queue.run_one())
        report("cancel_check")
        self.assertEqual(current()["work"]["detail"], "external check needed")
        self.assertNotIn("note", current()["work"])
        report("check_permission", "local owner note")
        self.assertNotIn("local owner note", str(self.queue.snapshot(False)))
        self.assertNotIn("local owner note", prompt_for(self.queue.jobs[task]))
        for outcome in ("check_permission", "prepare", "ready"):
            with self.assertRaises(ValueError):
                report(outcome)
        self.queue.close()
        self.queue = Workflows(self.store, self.path)
        with self.assertRaises(ValueError):
            self.queue.claim_owner(task, "other-run")
        claim = self.queue.claim_owner(task, w["run_id"])
        self.assertEqual(claim["purpose"], "check_permission")
        self.assertIsNone(claim["scope"])
        self.assertIsNone(claim["request"])
        self.assertEqual(claim["note"], "local owner note")
        self.assertEqual(current()["work"]["check"], "claimed")
        with self.assertRaises(ValueError):
            self.queue.claim_owner(task, w["run_id"])
        with self.assertRaises(ValueError):
            report("cancel_check")
        report("permission", "still blocked")
        self.assertNotIn("check", current()["work"])
        self.assertNotIn("approval", self.queue.jobs[task])
        self.assertFalse(self.queue.run_one())
        self.assertEqual(current()["count"], 1)
        self.assertEqual(current()["run_id"], w["run_id"])
        self.assertEqual(self.agent.call_count, 3)

    def test_environment_recovery_does_not_dispatch_review_or_reuse_authorization(self):
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [PLAN, OK, {"status": "blocked", "summary": "no runs",
                                            "blocker": {"kind": "evidence"}}, OK, ACCEPT]
        self.run_steps(3)
        self.queue.links[task] = {"task_id": "T-000001", "execution": {
            "step": 2, "frontend": {"port": 12345}, "evidence_file": "results.json",
            "required_modes": ["A", "B"], "match": {"environment": "test"}}}
        def report(outcome, guidance=""):
            self.queue.control(task, "report", guidance, revision=self.queue.jobs[task]["revision"], outcome=outcome)
        def current():
            return self.queue.snapshot(True)[0]["workflow"]
        for outcome in ("environment", "login", "permission", "pending"):
            report(outcome, "not yet executed")
            self.assertFalse(self.queue.run_one())
            self.assertEqual(current()["work"]["status"], outcome)
        with self.assertRaises(ValueError):
            self.queue.control(task, "resume", "no results", response="clarify", revision=current()["revision"])
        with patch("tribody.workflows.ensure_frontend", side_effect=[ValueError("wrong version"), "started"]):
            report("prepare")
            self.run_steps(1)
            self.assertEqual(current()["work"]["status"], "environment")
            report("prepare")
            self.run_steps(1)
        self.assertEqual(current()["work"]["status"], "waiting")
        receipt = self.queue.claim_owner(task, current()["run_id"])
        self.assertIsNone(receipt["scope"])
        with self.assertRaises(ValueError):
            self.queue.claim_owner(task, current()["run_id"])
        with self.assertRaises(ValueError):
            report("prepare")
        self.assertNotIn("work", self.queue.snapshot(False)[0]["workflow"])
        path = self.ws / "results.json"
        a = dict(mode="A", project_id="example", run_id="one", environment="test", result="result A")
        b = dict(a, mode="B", run_id="two")
        payload = dict(workflow_id=task, source_run=receipt["run_id"], step=2)
        for runs in ([], [a], [a, a], [a, dict(b, run_id="one")], [a, dict(b, environment="other")],
                     [a, dict(b, result="")]):
            path.write_text(json.dumps(dict(payload, business_runs=runs)))
            with self.assertRaises(ValueError):
                report("ready")
            self.assertFalse(self.queue.run_one())
        self.assertEqual(self.agent.call_count, 3)
        path.write_text(json.dumps(dict(payload, business_runs=[a, b])))
        report("ready")
        path.write_text(json.dumps(dict(payload, business_runs=[a, b], changed=True)))
        self.assertFalse(self.queue.run_one())
        self.assertEqual(current()["count"], 1)
        self.assertEqual(self.agent.call_count, 3)
        report("ready")
        self.run_steps(3)
        self.assertEqual(current()["state"], "done")

    def test_proof_must_exist_in_registered_workspace(self):
        task = self.queue.submit(**self.fields)
        self.agent.side_effect = [{"status": "blocked", "summary": "need inputs", "blocker": {"kind": "evidence"}}]
        self.run_steps(1)
        (self.ws / "empty").touch()
        (self.ws / "outside").symlink_to(self.path)
        for path in ("", "../projects.json", str(self.path), "outside", "empty", "not run"):
            with self.assertRaises(ValueError):
                self.queue.control(task, "report", outcome="ready", artifact=path,
                                   revision=self.queue.jobs[task]["revision"])
        self.assertFalse(self.queue.run_one())

    def test_execution_policy_requires_results_before_first_review(self):
        task = self.queue.submit(**self.fields)
        self.queue.links[task] = {"task_id": "T-123ABC", "execution": {
            "step": 2, "evidence_file": "runs.json", "required_modes": ["A", "B"]}}
        self.run_steps(2)
        self.assertFalse(self.queue.run_one())
        self.assertEqual(self.agent.call_count, 2)
        self.assertEqual(self.queue.jobs[task]["blocker"]["kind"], "evidence")
        self.assertEqual(len(self.queue.jobs[task]["completed"]), 1)

    def test_frontend_checks_build_artifacts_before_using_port(self):
        from tribody.workflow_recovery import ensure_frontend
        (self.ws / ".git").touch()
        binary = self.ws / "app/node_modules/.bin/vite"
        binary.parent.mkdir(parents=True)
        binary.touch()
        spec = {"checkout": str(self.ws), "commit": "1"*40, "port": 19444,
                "required_files": ["dist/index.js"]}
        with patch("tribody.workflow_recovery.subprocess.run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=spec["commit"])), patch("tribody.workflow_recovery._listening", return_value=True), \
                patch("tribody.workflow_recovery._listener_in", return_value=False), \
                patch("tribody.workflow_recovery.subprocess.Popen") as spawn:
            with self.assertRaisesRegex(ValueError, "构建产物"):
                ensure_frontend(spec, self.root / "frontend.log")
            (self.ws / "dist").mkdir()
            (self.ws / "dist/index.js").write_text("export {}")
            with self.assertRaisesRegex(ValueError, "工作目录不匹配"):
                ensure_frontend(spec, self.root / "frontend.log")
            spawn.assert_not_called()

    def test_http_local_only_and_cli(self):
        self.queue.close()
        for kwargs in ({"demo_mode": True}, {"listen_host": "0.0.0.0"}):
            with self.assertRaises(ValueError):
                TriBodyApp(self.store.data_dir, workflow_projects=self.path, **kwargs)
        app = TriBodyApp(self.store.data_dir, workflow_projects=self.path)
        self.queue = app.workflows
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        self.addCleanup(server.server_close)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        self.addCleanup(connection.close)

        def submit(payload, **headers):
            connection.request("POST", "/api/workflows", json.dumps(payload),
                               {"Content-Type": "application/json", "X-TriBody-Workflow": "1", **headers})
            response = connection.getresponse()
            response.read()
            return response.status
        self.assertEqual(submit(self.fields, Origin="https://example.org"), 403)
        self.assertEqual(submit(self.fields, Host="example.org"), 403)
        self.assertEqual(submit(self.fields, **{"X-TriBody-Workflow": ""}), 403)
        self.assertEqual(submit({**self.fields, "workspace": "untrusted"}), 400)
        self.assertEqual(submit({**self.fields, "project": "unknown"}), 400)
        self.assertFalse(self.queue.jobs)
        self.assertEqual(submit(self.fields), 202)
        self.assertNotIn("workflow_projects", app.snapshot(force_demo=True, local=True))
        self.assertNotIn("workflow_projects", app.snapshot())
        self.assertEqual(app.snapshot(local=True)["workflow_projects"], ["example"])
        brief = self.root / "brief.md"
        brief.write_text("Second test")
        args = ["--data-dir", str(self.store.data_dir), "workflow", "--port", str(port)]
        with patch("tribody.__main__._configure_console_utf8"), patch("builtins.print"):
            self.assertEqual(main(args + ["submit", "--title", "cli", "--project", "example",
                                          "--prompt-file", str(brief), "--mode", "plan"]), 0)
            task = list(self.queue.jobs)[-1]
            for action in ("pause", "status", "resume"):
                self.assertEqual(main(args + [action, task]), 0)
        self.assertEqual(len(self.queue.jobs), 2)
        self.agent.assert_not_called()

    def test_combined_queue_keeps_old_state_and_serializes_work(self):
        # Identical project names must not cross runtime boundaries.
        old = self.queue.submit(**{**self.fields, "mode": "plan"})
        self.run_steps(1)
        legacy = self.store.data_dir
        (legacy / "projects.json").write_text(self.path.read_text())
        self.queue.close()
        before = (legacy / "workflows/queue.json").read_bytes()
        primary = self.root / "primary"
        app = TriBodyApp(primary, workflow_projects=self.path, resume_workflows=legacy)
        self.queue = app.workflows
        self.assertEqual(self.queue.submit(**{**self.fields, "mode": "plan"}), old)
        with self.assertRaisesRegex(ValueError, "Request ID"):
            self.queue.submit(**self.fields)
        new = self.queue.submit(**{**self.fields, "request_id": "second-job"})
        self.assertEqual(app.snapshot(local=True)["workflow_projects"], ["example"])
        self.assertTrue(app.snapshot(local=True)["workflow_legacy"])
        self.assertNotIn("workflow_legacy", app.snapshot())
        self.assertEqual({r["task_id"] for r in self.queue.snapshot(True)}, {old, new})
        with self.assertRaises((OSError, ValueError)):
            Workflows(self.store, self.path)
        self.agent.side_effect = [PLAN, OK, OK, ACCEPT, OK, OK, ACCEPT]
        self.run_steps(1)
        self.assertEqual((legacy / "workflows/queue.json").read_bytes(), before)
        self.queue.control(old, "resume")
        self.run_steps(4)
        self.assertEqual(self.queue.legacy.jobs[old]["state"], "done")
        self.assertEqual(self.queue.jobs[new]["state"], "queued")
        self.assertEqual(self.agent.call_args.args[1]["task_id"], old)
        self.queue.close()
        self.queue = TriBodyApp(primary, workflow_projects=self.path, resume_workflows=legacy).workflows
        self.run_steps(4)
        self.assertFalse(self.queue.run_one())
        self.assertTrue(all(r["receipt_verified"] for r in self.queue.snapshot(True)))
        self.assertEqual(list(self.queue.jobs), [new])
        self.assertEqual(list(self.queue.legacy.jobs), [old])
        for queue, task in ((self.queue, new), (self.queue.legacy, old)):
            self.assertTrue((queue.directory / queue.jobs[task]["checks"]["receipt"]).exists())

    def test_combined_rejects_ambiguous_ids_and_releases_both_locks(self):
        self.queue.submit(**self.fields)
        self.queue.close()
        legacy = self.store.data_dir
        (legacy / "projects.json").write_text(self.path.read_text())
        other = self.root / "other"
        (other / "workflows").mkdir(parents=True)
        (other / "workflows/queue.json").write_bytes((legacy / "workflows/queue.json").read_bytes())
        with self.assertRaisesRegex(ValueError, "Duplicate workflow ID"):
            TriBodyApp(other, workflow_projects=self.path, resume_workflows=legacy)
        for path in (other, legacy):
            Workflows(TriBodyStore(path), self.path).close()

    def test_task_cli_default_run_and_explicit_manual_and_plan(self):
        self.queue.close()
        home = self.store.data_dir
        app = TriBodyApp(home, workflow_projects=self.path)
        self.queue = app.workflows
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        args = ["--data-dir", str(home), "task", "create", "goal", "--port", str(server.server_port)]
        with patch("tribody.__main__._configure_console_utf8"), patch("builtins.print"):
            self.assertEqual(main(args), 0)
            (home / "workflow-projects.json").write_text(self.path.read_text())
            self.assertEqual(main(args + ["--mode", "manual"]), 0)
            self.assertFalse(self.queue.jobs)
            for _ in range(2):
                self.assertEqual(main(args + ["--request-id", "unique-id"]), 0)
            self.assertEqual(main(args + ["--mode", "plan", "--notes", "only plan"]), 0)
            self.assertEqual(main(args + ["--project", "invalid"]), 1)
            self.assertEqual(main(args[:2] + ["workflow", "--port", str(server.server_port),
                "submit", "--project", "example", "--title", "auto", "--prompt-file", str(self.path)]), 0)
        self.assertEqual([j["mode"] for j in self.queue.jobs.values()], ["run", "plan", "run"])
        self.assertEqual([j["brief"] for j in self.queue.jobs.values()][:2], ["goal", "only plan"])
        self.assertEqual(len(self.store.get_tasks()), 2)
        self.agent.assert_not_called()
