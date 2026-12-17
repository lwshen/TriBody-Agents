"""Exercise the scheduler with disposable Git repositories and an offline origin."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tribody.store import TriBodyStore
from tribody.workflow_runner import load_projects
from tribody.workflows import Workflows


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args],
                                   stderr=subprocess.PIPE, text=True).strip()


class WorktreeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = patch.dict(os.environ, HOME=str(self.root), GIT_CONFIG_GLOBAL=os.devnull)
        env.start()
        self.addCleanup(env.stop)
        self.repo = self.root / "project"
        self.repo.mkdir()
        git(self.repo, "init", "-b", "main")
        git(self.repo, "config", "core.hooksPath", os.devnull)
        (self.repo / "test_unit.py").write_text("import unittest\nclass T(unittest.TestCase):\n def test_ok(self): pass\n")
        git(self.repo, "add", "test_unit.py")
        git(self.repo, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-m", "base")
        self.base = git(self.repo, "rev-parse", "HEAD")
        origin = self.root / "origin.git"
        git(self.root, "clone", "--bare", str(self.repo), str(origin))
        git(self.repo, "remote", "add", "origin", str(origin))
        git(self.repo, "switch", "-c", "daily")
        (self.repo / "test_unit.py").write_text("personal edit")
        (self.repo / "personal").write_text("private")
        self.hook = self.root / "setup.py"
        self.hook.write_text("with open('prepared', 'a') as f: f.write('ok')\n")
        self.profile = self.root / "projects.json"
        self.spec = dict(workspace=str(self.repo), verify_commands=["python3 -m unittest"],
                         worktree=dict(base="origin/main", setup=str(self.hook)))
        self.profile.write_text(json.dumps({"example": self.spec}))
        self.store = TriBodyStore(self.root / "runtime")
        self.queue = Workflows(self.store, self.profile, workers=2)
        self.addCleanup(lambda: self.queue.close())
        mock = patch("tribody.workflows.run_agent")
        self.agent = mock.start()
        self.addCleanup(mock.stop)
        self.agent.return_value = {"status": "planned", "steps": ["change"]}
        self.trees = self.root / ".codex/worktrees"

    def submit(self, key, group=None, mode="run"):
        return self.queue.submit("example", "Example", "Work", mode, "request-" + key, worktree_group=group)

    def test_parallel_same_repo_and_verified_checkouts(self):
        first = self.submit("first", "feature")
        second = self.submit("second")
        barrier = threading.Barrier(2, timeout=20)

        def agent(provider, job, spec):
            path = Path(spec["workspace"])
            expected = "feature" if job["task_id"] == first else second
            self.assertEqual(path, self.trees / expected / self.repo.name)
            self.assertEqual(git(path, "branch", "--show-current"), "codex/" + expected)
            self.assertEqual(job["worktree"]["base_commit"], self.base)
            self.assertFalse((path / "personal").exists())
            if job["stage"] == "plan":
                self.assertFalse((path / "prepared").exists())
                barrier.wait()
                return {"status": "planned", "steps": ["write", "check"]}
            self.assertEqual((path / "prepared").read_text(), "ok")
            if job["stage"] == "execute":
                if not job["completed"]:
                    (path / "result").write_text(expected)
                    barrier.wait()
                self.assertEqual((path / "result").read_text(), expected)
                return {"status": "completed", "summary": "ready"}
            return {"status": "accepted", "summary": "checked"}

        self.agent.side_effect = agent
        with ThreadPoolExecutor(max_workers=2) as pool:
            for _ in range(2):
                self.assertEqual(list(pool.map(lambda _: self.queue.run_one(), range(2))), [True, True])
        for _ in range(6):
            self.assertTrue(self.queue.run_one())
        for task in (first, second):
            job = self.queue.jobs[task]
            self.assertEqual(job["state"], "done", job["reason"])
            self.assertEqual(job["checks"]["verdict"], "PASS")
        self.assertIn("worktree", self.queue.snapshot(True)[0]["workflow"])
        self.assertNotIn(str(self.trees), str(self.queue.snapshot(False)))
        self.assertEqual(git(self.repo, "branch", "--show-current"), "daily")
        self.assertEqual((self.repo / "test_unit.py").read_text(), "personal edit")
        self.assertEqual((self.repo / "personal").read_text(), "private")
        self.assertFalse((self.repo / "prepared").exists())
        self.assertFalse((self.repo / "result").exists())

    def test_group_validation_collisions_and_retry(self):
        for group in ("../escape", "-x", "a/b", "", "a.b", "a"*97, 42):
            with self.assertRaises(ValueError):
                self.submit("invalid", group)
        task = self.submit("ticket", "ticket")
        self.assertEqual(task, self.submit("ticket", "ticket"))
        with self.assertRaises(ValueError):
            self.submit("ticket", "different")
        with self.assertRaises(ValueError):
            self.submit("other", "TICKET")
        self.trees.mkdir(parents=True)
        (self.trees / "ticket").symlink_to(self.root, target_is_directory=True)
        self.queue.run_one()
        self.assertEqual(self.queue.jobs[task]["state"], "blocked")
        self.agent.assert_not_called()

    def test_reload_and_switch_blocks_instead_of_using_daily_checkout(self):
        task = self.submit("plan", mode="plan")
        self.queue.run_one()
        path = self.trees / task / self.repo.name
        self.assertEqual(self.queue.jobs[task]["state"], "planned")
        self.queue.close()
        self.queue = Workflows(self.store, self.profile)
        git(path, "switch", "--detach")
        self.queue.control(task, "resume")
        self.queue.run_one()
        self.assertEqual(self.queue.jobs[task]["state"], "blocked")
        self.assertEqual(self.agent.call_count, 1)
        self.assertFalse((self.repo / "prepared").exists())

    def test_failed_setup_retries_in_existing_tree(self):
        task = self.submit("setup")
        self.queue.run_one()
        self.hook.write_text("raise SystemExit(1)")
        self.queue.run_one()
        self.assertEqual(self.queue.jobs[task]["state"], "blocked")
        self.assertEqual(self.agent.call_count, 1)
        tree = self.queue.jobs[task]["worktree"]
        self.hook.write_text("pass")
        self.queue.control(task, "resume", "Setup repaired")
        self.agent.return_value = {"status": "completed", "summary": "ready"}
        self.queue.run_one()
        self.assertEqual(self.queue.jobs[task]["worktree"], dict(tree, prepared=True))
        self.assertEqual(self.queue.jobs[task]["stage"], "verify")

    def test_reject_invalid_policy(self):
        for policy in (False, {}, {"base": "HEAD"}, {"base": "origin/../x"},
                       {"base": "origin/main", "setup": None}, {"base": "origin/main", "path": "/"}):
            self.profile.write_text(json.dumps({"example": dict(self.spec, worktree=policy)}))
            with self.assertRaises(ValueError):
                load_projects(self.profile)
