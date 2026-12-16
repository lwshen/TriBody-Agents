"""Synthetic queues: never address a real Codex thread during the test suite."""
import json
import shlex
import subprocess
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from tribody.__main__ import main
from tribody.server import TriBodyApp, make_handler
from tribody.store import TriBodyStore
from tribody.workflows import Workflows
from tribody.workflow_owner import owner_thread


THREAD = "00000000-1111-4222-8333-444444444444"
RUN = "RUN-123456abcdef"


class OwnerWakeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.store = TriBodyStore(root / "runtime")
        self.projects = root / "projects.json"
        self.projects.write_text(json.dumps({"sample": {"workspace": str(root),
                                                      "verify_commands": ["python3 -m unittest"]}}))
        self.directory = self.store.data_dir / "workflows"
        self.directory.mkdir(exist_ok=True)
        self.binding = self.directory / "owner.json"
        self.binding.write_text(json.dumps({"thread_id": THREAD}))
        self.q = Workflows(self.store, self.projects, port=9123)
        self.addCleanup(lambda: self.q.close())
        self.task = self.q.submit("sample", "private title", "private brief", "run", "sample-01")
        job = self.q.jobs[self.task].copy()
        job.update(state="blocked", stage="execute", run_id=RUN, steps=["test"],
                   blocker={"kind": "evidence"}, work={"outcome": "permission", "detail": "private reason"})
        self.q._save(job)
        mock = patch("tribody.workflow_owner.subprocess.run")
        self.call = mock.start()
        self.addCleanup(mock.stop)
        self.call.return_value.returncode = 0

    def restart(self):
        self.q.close()
        self.q = Workflows(self.store, self.projects, port=9123)

    def current(self):
        return self.q.snapshot(True)[0]["workflow"]

    def report(self, outcome, message=""):
        self.q.control(self.task, "report", message, outcome=outcome, revision=self.current()["revision"])

    def test_permission_notification_persists_and_claim_is_revision_bound(self):
        self.assertFalse(self.q._notify_one())
        self.report("check_permission", "private note")
        revision = self.current()["revision"]
        self.restart()
        self.assertTrue(self.q._notify_one())
        self.assertEqual(self.current()["wake"], {"status": "queued", "retry": False})
        args = self.call.call_args.args[0]
        self.assertEqual(args[:5], ["codex", "queue", "--thread", THREAD, "--message"])
        self.assertIn("--port 9123 wait-owner " + self.task, args[-1])
        self.assertIn("--revision " + revision, args[-1])
        self.assertNotIn("private", args[-1])
        self.assertNotIn(THREAD, str(self.q.snapshot(True)))
        self.assertNotIn("wake", self.q.snapshot(False)[0]["workflow"])
        self.restart()
        self.assertFalse(self.q._notify_one())
        self.assertFalse(self.q.run_one())
        with self.assertRaises(ValueError):
            self.q.control(self.task, "retry-wake", revision=revision)
        self.report("cancel_check")
        self.report("check_permission")
        with self.assertRaises(ValueError):
            self.q.claim_owner(self.task, RUN, revision=revision)
        ticket = self.current()["revision"]
        receipt = self.q.claim_owner(self.task, RUN, revision=ticket)
        self.assertEqual(receipt["purpose"], "check_permission")
        self.assertIsNone(receipt["scope"])
        self.assertFalse(self.q._notify_one())
        self.call.assert_called_once()
        with self.assertRaises(ValueError):
            self.q.claim_owner(self.task, RUN, revision=ticket)
        self.report("permission", "still blocked")
        self.assertFalse(self.q._notify_one())
        self.assertEqual(self.current()["count"], 0)

    def test_combined_queue_routes_legacy_wake_and_claim_to_original_owner(self):
        legacy = self.store.data_dir
        self.q.close()
        (legacy / "projects.json").write_bytes(self.projects.read_bytes())
        app = TriBodyApp(legacy.parent / "primary", workflow_projects=self.projects,
                         resume_workflows=legacy, listen_port=9123)
        self.q = app.workflows
        self.assertIsNone(self.q.owner)
        self.assertEqual(self.q.legacy.owner, THREAD)
        self.report("check_permission")
        ticket = self.current()["revision"]
        self.assertTrue(self.q.legacy._notify_one())
        self.assertIn("--port 9123 wait-owner " + self.task, self.call.call_args.args[0][-1])
        answer = self.q.claim_owner(self.task, RUN, ticket)
        self.assertEqual(answer["purpose"], "check_permission")
        self.assertIsNone(answer["scope"])
        self.report("permission", "still blocked")
        self.assertFalse(self.q.run_one())
        self.assertFalse(self.q.jobs)
        self.call.assert_called_once()

    def test_cancel_during_notification_does_not_put_request_back(self):
        self.report("check_permission")
        revision = self.current()["revision"]
        def cancel(*args, **kwargs):
            self.report("cancel_check")
            return subprocess.CompletedProcess([], 0)
        self.call.side_effect = cancel
        self.assertTrue(self.q._notify_one())
        self.assertEqual(self.current()["wake"]["status"], "enabled")
        with self.assertRaises(ValueError):
            self.q.claim_owner(self.task, RUN, revision=revision)
        self.assertFalse(self.q._notify_one())

    def test_failure_retry_and_ambiguous_delivery_are_not_blindly_replayed(self):
        self.report("check_permission")
        self.call.side_effect = [FileNotFoundError(), subprocess.TimeoutExpired("codex", 20)]
        for status in ("failed", "unknown"):
            old = self.current()["revision"]
            self.assertTrue(self.q._notify_one())
            self.assertEqual(self.current()["wake"], {"status": status, "retry": True})
            self.assertFalse(self.q._notify_one())
            self.q.control(self.task, "retry-wake", revision=old)
            with self.assertRaises(ValueError):
                self.q.claim_owner(self.task, RUN, revision=old)
        job = self.q.jobs[self.task]
        job["owner_wake"]["status"] = "sending"
        self.q._write(job)
        self.restart()
        self.assertEqual(self.current()["wake"]["status"], "unknown")
        self.assertFalse(self.q._notify_one())

    def test_actual_notifier_wakes_only_after_preparation(self):
        notified = threading.Event()
        def capture(*args, **kwargs):
            notified.set()
            return subprocess.CompletedProcess([], 0)
        self.call.side_effect = capture
        self.report("prepare")
        self.assertFalse(self.q._notify_one())
        self.q.start()
        self.assertTrue(notified.wait(5))
        w = self.current()
        self.assertEqual(w["work"]["status"], "waiting")
        received = self.q.claim_owner(self.task, RUN, revision=w["revision"])
        self.assertIsNone(received["scope"])
        self.assertEqual(self.current()["work"]["status"], "active")
        self.call.assert_called_once()

    def test_generated_command_consumes_only_current_http_request_and_reports(self):
        self.q.close()
        app = TriBodyApp(self.store.data_dir, workflow_projects=self.projects)
        self.q = app.workflows
        server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
        self.addCleanup(server.server_close)
        self.q.port = server.server_port
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.report("check_permission")
        self.assertTrue(self.q._notify_one())
        message = self.call.call_args.args[0][-1]
        command = shlex.split(message.split("`")[1])
        self.assertEqual(command[:3], ["python3", "-m", "tribody"])
        args = ["--data-dir", str(self.store.data_dir)] + command[3:]
        with patch("tribody.__main__._configure_console_utf8"), patch("builtins.print") as output:
            self.assertEqual(main(args), 0)
            receipt = json.loads(output.call_args.args[0])
            self.assertEqual(receipt["purpose"], "check_permission")
            self.assertEqual(main(args), 1)
            self.assertEqual(main(args[:5] + ["report", self.task, "--revision", receipt["revision"],
                                              "--outcome", "permission", "--guidance", "no access"]), 0)
        self.assertFalse(self.q._notify_one())
        self.assertEqual(self.current()["work"]["detail"], "no access")
        self.assertEqual(self.current()["run_id"], RUN)
        self.call.assert_called_once()

    def test_owner_approval_and_revocation(self):
        job = self.q.jobs[self.task].copy()
        job.pop("work")
        job["blocker"] = {"kind": "approval", "scope": "private scope", "requires_owner": True}
        self.q._save(job)
        self.assertFalse(self.q._notify_one())
        for decision in ("approve", "withdraw", "approve"):
            w = self.current()
            self.q.control(self.task, "decide", response=decision, request=w["blocker"]["request"],
                           revision=w["revision"])
            self.assertEqual(self.q._notify_one(), decision == "approve")
            if decision == "withdraw":
                with self.assertRaises(ValueError):
                    self.q.claim_owner(self.task, RUN, revision=w["revision"])
        self.assertNotIn("private scope", str(self.call.call_args))
        receipt = self.q.claim_owner(self.task, RUN, revision=self.current()["revision"])
        self.assertEqual(receipt["scope"], "private scope")
        self.assertFalse(self.q._notify_one())

    def test_no_implicit_binding_and_no_command_override(self):
        self.binding.write_text(json.dumps({"thread_id": THREAD, "command": "ignored"}))
        with self.assertRaises(ValueError):
            owner_thread(self.directory)
        self.binding.write_text(json.dumps({"thread_id": "invalid"}))
        with self.assertRaises(ValueError):
            owner_thread(self.directory)
        self.q.owner = None
        self.report("check_permission")
        self.assertFalse(self.q._notify_one())
        self.assertNotIn("wake", self.current())
        self.call.assert_not_called()
