"""Validate LaunchAgent arguments without registering any service."""
import json
from pathlib import Path
import plistlib
import tempfile
import unittest
from unittest.mock import patch

from scripts.launch_agent import definition
from tribody.__main__ import main


class LaunchAgentTests(unittest.TestCase):
    def test_combined_launch_arguments_and_cli(self):
        with tempfile.TemporaryDirectory(prefix="TriBody test ") as folder:
            root = Path(folder).resolve()
            data = root / "data"
            old = data / "legacy"
            (old / "workflows").mkdir(parents=True)
            profile = json.dumps({"sample": {"workspace": str(root), "verify_commands": ["python3 -m unittest"]}})
            (data / "workflow-projects.json").write_text(profile)
            (old / "projects.json").write_text(profile)
            with self.assertRaises(FileNotFoundError):
                definition(root, old, 9876)
            (old / "workflows/queue.json").write_text("{}")
            spec = plistlib.loads(plistlib.dumps(definition(root, old, 9876)))
            self.assertTrue(spec["KeepAlive"] and spec["RunAtLoad"])
            self.assertEqual(set(spec["EnvironmentVariables"]), {"PATH"})
            self.assertEqual(spec["WorkingDirectory"], str(root))
            args = spec["ProgramArguments"]
            self.assertEqual(args[1:4], ["-u", "-m", "tribody"])
            with patch("tribody.__main__._configure_console_utf8"), patch("tribody.__main__.run_server") as run:
                self.assertEqual(main(args[4:]), 0)
            options = run.call_args.kwargs
            self.assertEqual(options["workflow_projects"], data / "workflow-projects.json")
            self.assertEqual(options["resume_workflows"], old)
            self.assertEqual((options["host"], options["port"]), ("127.0.0.1", 9876))
            self.assertNotIn("--resume-workflows", definition(root, None, 9876)["ProgramArguments"])
