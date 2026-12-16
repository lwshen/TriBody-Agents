"""No provider calls. Exercise the actual scheduler with isolated storage."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tribody.config import save_config
from tribody.store import TriBodyStore
from tribody.workflow_policy import advisor_prompt
from tribody.workflow_runner import AgentFailure, TemporaryFailure, run_agent, run_advisor, prompt_for
from tribody.workflows import Workflows

PLAN = {"status": "planned", "steps": ["inspect", "change"], "routes": ["read", "build"]}
OPINION = {"status": "advised", "summary": "choose A", "model": "claude-opus-test"}
CONSULT = {"gate": "visual_or_tone", "question": "compare layouts", "options": ["grid", "list"]}
OK = {"status": "completed", "summary": "checked"}
ACCEPT = {"status": "accepted", "summary": "approved"}


class SmartTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.ws = root / "sample"
        self.ws.mkdir()
        (self.ws / "test_a.py").write_text("import unittest\nclass A(unittest.TestCase):\n def test_ok(self): pass\n")
        self.store = TriBodyStore(root / "runtime")
        self.path = root / "projects.json"
        self.path.write_text(json.dumps({"sample": {"workspace": str(self.ws), "smart_routing": True,
                                                   "verify_commands": ["python3 -m unittest"]}}))
        self.q = Workflows(self.store, self.path)
        self.addCleanup(lambda: self.q.close())
        self.agent = self.mock("tribody.workflows.run_agent")
        self.opus = self.mock("tribody.workflows.run_advisor")
        self.opus.return_value = OPINION
        self.mock("tribody.workflow_runner.shutil.which").return_value = "mock-cli"
        self.agent.side_effect = [PLAN, OK, OK, ACCEPT]

    def mock(self, key):
        handle = patch(key)
        self.addCleanup(handle.stop)
        return handle.start()

    def submit(self, mode="run", priority="normal", request_id="test-request"):
        self.task = self.q.submit("sample", "personal title", "private body", mode, request_id, priority)
        return self.task

    @property
    def job(self):
        return self.q.jobs[self.task]

    def steps(self, n):
        for _ in range(n):
            self.assertTrue(self.q.run_one())

    def restart(self):
        self.q.close()
        self.q = Workflows(self.store, self.path)

    def test_light_step_runs_during_codex_recovery_then_heavy_step_waits(self):
        self.store.set_quota("executor", 10)
        self.submit()
        self.steps(2)
        self.assertEqual([c.args[0] for c in self.agent.call_args_list], ["agy", "agy"])
        self.assertEqual(self.agent.call_args.args[1]["route"], "read")
        self.assertFalse(self.q.run_one())
        self.assertEqual(self.job["state"], "quota")
        self.store.set_quota("executor", None)
        self.assertFalse(self.q.run_one())
        self.store.set_quota("executor", 90)
        self.steps(3)
        self.assertEqual([c.args[0] for c in self.agent.call_args_list], ["agy", "agy", "codex", "agy"])
        self.assertEqual(self.job["state"], "done")
        self.opus.assert_not_called()

    def test_visual_consult_only_after_confirmation_and_private(self):
        self.submit(mode="plan")
        self.agent.side_effect = [dict(PLAN, consult=CONSULT), OK, OK, ACCEPT]
        self.steps(1)
        self.assertFalse(self.q.run_one())
        self.opus.assert_not_called()
        self.q.control(self.task, "resume")
        self.steps(1)
        self.opus.assert_called_once()
        prompt = self.opus.call_args.args[0]
        self.assertNotIn("private body", prompt)
        self.assertNotIn("personal title", prompt)
        self.assertIn("list", prompt)
        self.assertEqual(self.store.get_gates()[0]["gate"], "visual_or_tone")
        self.assertNotIn("choose A", str(self.q.snapshot(False)))
        self.assertIn("choose A", str(self.q.snapshot(True)))
        self.restart()
        self.steps(4)
        self.opus.assert_called_once()
        self.assertIn("choose A", prompt_for(self.agent.call_args.args[1]))
        self.assertEqual(self.job["state"], "done")

    def test_critical_review_and_manual_fallback(self):
        self.submit(priority="critical")
        self.agent.side_effect = [dict(PLAN, consult=CONSULT), OK]
        self.opus.side_effect = AgentFailure("not logged in")
        self.steps(2)
        self.assertEqual(self.job["state"], "advisor")
        self.assertTrue(self.store.get_gates()[0]["override"])
        self.assertFalse(self.q.run_one())
        with self.assertRaises(ValueError):
            self.q.control(self.task, "resume")
        self.q.control(self.task, "resume", "Manual decision")
        self.steps(1)
        self.assertIn("Manual decision", self.agent.call_args.args[1]["guidance"])
        self.opus.assert_called_once()

    def test_budget_denial_never_sends_or_advances(self):
        save_config(self.store.data_dir, {"advisor_gates": {"budget_enabled": True, "unknown_quota_limit": 0}})
        self.agent.side_effect = [dict(PLAN, consult=CONSULT)]
        self.submit()
        self.steps(2)
        self.opus.assert_not_called()
        self.assertEqual(self.job["state"], "advisor")
        self.assertFalse(self.q.run_one())

    def test_arbitration_before_last_rework(self):
        (self.ws / "test_a.py").write_text("raise Exception('test failure')\n")
        self.submit()
        self.agent.side_effect = [PLAN, OK, OK, OK, OK, OK]
        self.steps(8)
        self.assertEqual(self.job["stage"], "advise")
        self.steps(1)
        self.assertIn("rework_arbitration", self.opus.call_args.args[0])
        self.steps(2)
        self.assertEqual(self.job["state"], "stopped")
        self.assertEqual(self.job["rework_count"], 3)
        self.assertFalse(self.q.run_one())
        self.opus.assert_called_once()

    def test_delayed_retry_survives_restart_without_blocking_another_task(self):
        first = self.submit()
        second = self.submit(mode="plan", request_id="second-request")
        self.agent.side_effect = [TemporaryFailure("busy"), PLAN, PLAN]
        self.steps(1)
        retry = self.q.jobs[first]["retry"]
        self.restart()
        self.steps(1)
        self.assertEqual(self.q.jobs[second]["state"], "planned")
        self.assertFalse(self.q.run_one())
        with patch("tribody.workflows.time.time", return_value=retry["at"]+1):
            self.steps(1)
        self.assertEqual(self.agent.call_args.args[0], "codex")
        self.assertNotIn("retry", self.q.jobs[first])

    def test_malformed_plans_never_partially_advance_and_exhaust_retries(self):
        self.submit()
        self.agent.side_effect = [dict(PLAN, routes=["shell"]), dict(PLAN, routes=["build"]),
                                  subprocess.TimeoutExpired("mock", 1)]
        for count in [1, 2]:
            self.steps(1)
            self.assertEqual(self.job["stage"], "plan")
            self.assertEqual(self.job["steps"], [])
            self.assertEqual(self.job["retry"]["count"], count)
            self.assertFalse(self.q.run_one())
            self.job["retry"]["at"] = 0
        self.steps(1)
        self.assertEqual(self.job["state"], "interrupted")
        self.assertFalse(self.q.run_one())

    def test_crash_during_plan_recovers_but_execution_requires_reconciliation(self):
        self.submit()
        self.q._claim()
        self.restart()
        self.assertEqual(self.job["retry"]["count"], 1)
        self.job["retry"]["at"] = 0
        self.steps(2)
        self.q._claim()
        self.restart()
        self.assertEqual(self.job["state"], "interrupted")
        self.assertFalse(self.q.run_one())

    def test_transient_error_in_write_step_never_replays(self):
        self.submit()
        self.agent.side_effect = [PLAN, OK, TemporaryFailure("network")]
        self.steps(3)
        self.assertEqual(self.job["state"], "interrupted")
        self.assertNotIn("retry", self.job)
        self.assertFalse(self.q.run_one())

    def test_advisor_brief_and_cli_isolation(self):
        text = "内容" * 1000
        consult = dict(CONSULT, question="token=private " + text, options=["A" + text, "B" + text])
        prompt = advisor_prompt(dict(consult=consult))
        self.assertLessEqual(len(prompt.encode()), 3072)
        self.assertNotIn("private", prompt)
        call = self.mock("tribody.workflow_runner.subprocess.run")
        result = {"modelUsage": {"claude-opus-test": {}}, "result": json.dumps(OPINION)}
        call.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(result))
        self.assertEqual(run_advisor(prompt, 1800), OPINION)
        argv = call.call_args.args[0]
        self.assertEqual(argv[argv.index("--tools")+1], "")
        self.assertEqual(argv[argv.index("--model")+1], "opus")
        self.assertIn("--strict-mcp-config", argv)
        self.assertNotIn(prompt, argv)
        self.assertNotEqual(Path(call.call_args.kwargs["cwd"]), self.ws)
        result["modelUsage"] = {"sonnet": {}}
        call.return_value = subprocess.CompletedProcess([], 0, stdout=json.dumps(result))
        with self.assertRaises(AgentFailure):
            run_advisor(prompt, 180)

    def test_codex_light_step_is_read_only_and_error_is_sanitized(self):
        self.submit()
        self.steps(1)
        call = self.mock("tribody.workflow_runner.subprocess.run")
        call.return_value = subprocess.CompletedProcess([], 1, stdout="", stderr="503 secret")
        with self.assertRaises(TemporaryFailure) as error:
            run_agent("codex", dict(self.job, route="read"), self.q.projects["sample"])
        self.assertNotIn("secret", str(error.exception))
        self.assertIn("read-only", call.call_args.args[0])

    def test_unsupported_hub_switches_only_auto_and_survives_restart(self):
        from tribody.workflow_runner import HubUnavailable
        self.submit()
        detail = json.dumps(dict(error_code=400, short_error="User location is not supported for the API use."))
        failure = subprocess.CompletedProcess([], 3, stdout="", stderr="AGY_ERROR: " + detail)
        with patch("tribody.workflow_runner.subprocess.run", return_value=failure) as cli:
            with self.assertRaises(HubUnavailable) as error:
                run_agent("agy", self.job, self.q.projects["sample"])
            self.assertIn("--sandbox", cli.call_args.args[0])
            self.assertIn("plan", cli.call_args.args[0])
        self.agent.side_effect = [error.exception, PLAN, OK, OK, ACCEPT]
        self.steps(1)
        self.assertEqual(self.job["hub_fallback"], "codex")
        self.restart()
        self.steps(5)
        self.assertEqual(self.job["state"], "done")
        self.assertEqual([c.args[0] for c in self.agent.call_args_list], ["agy"] + ["codex"] * 4)
        self.q.projects["sample"]["hub"] = "agy"
        self.submit(request_id="fixed-01")
        self.agent.side_effect = [error.exception]
        self.steps(1)
        self.assertEqual(self.job["state"], "blocked")
        self.assertNotIn("hub_fallback", self.job)

    def test_approval_block_is_not_an_automatic_retry(self):
        self.submit()
        self.agent.side_effect = [PLAN, {"status": "blocked", "summary": "need permission",
                                         "blocker": {"kind": "approval", "scope": "specific step"}}]
        self.steps(2)
        self.restart()
        self.assertFalse(self.q.run_one())
        self.assertEqual(self.job["state"], "blocked")
        self.assertNotIn("retry", self.job)
        self.opus.assert_not_called()

    def test_critical_cannot_be_downgraded_on_retry(self):
        self.submit(priority="critical")
        with self.assertRaises(ValueError):
            self.submit(priority="normal")
        with self.assertRaises(ValueError):
            self.submit(priority="unauthorized")

    def test_critical_requires_dedicated_brief_before_consult(self):
        self.submit(priority="critical")
        self.steps(1)
        self.opus.assert_not_called()
        self.assertEqual(self.job["stage"], "plan")
        self.assertEqual(self.job["retry"]["count"], 1)
        self.assertFalse(self.job["steps"])

    def test_uncertain_approval_cannot_be_replayed_after_restart(self):
        self.submit()
        self.q._claim()
        self.job["approval"] = {"resumed_run": self.job["run_id"]}
        self.q._save(self.job)
        self.restart()
        self.assertEqual(self.job["state"], "interrupted")
        self.assertFalse(self.q.run_one())

    def test_planning_cannot_elevate_to_unrecognized_gate(self):
        self.agent.side_effect = [dict(PLAN, consult=dict(CONSULT, gate="arbitrary"))]
        self.submit()
        self.steps(1)
        self.assertEqual(self.job["stage"], "plan")
        self.assertIn("retry", self.job)
        self.opus.assert_not_called()
