#!/usr/bin/env python3
"""Build the per-user macOS LaunchAgent for a configured live Cockpit."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import plistlib
import shutil
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tribody.workflow_runner import load_projects

LABEL = "local.tribody.cockpit"


def definition(root: Path, legacy: Path | None, port: int) -> dict:
    data = root / "data"
    projects = data / "workflow-projects.json"
    load_projects(projects)
    python = shutil.which("python3") or sys.executable
    args = [python, "-u", "-m", "tribody", "--data-dir", str(data), "serve",
            "--host", "127.0.0.1", "--port", str(port), "--workflow-projects", str(projects)]
    if legacy:
        legacy = legacy.resolve()
        if legacy == data.resolve():
            raise ValueError("Choose a distinct legacy runtime")
        load_projects(legacy / "projects.json")
        jobs = json.loads((legacy / "workflows/queue.json").read_text(encoding="utf-8"))
        if not isinstance(jobs, dict):
            raise ValueError("Invalid legacy queue")
        args += ["--resume-workflows", str(legacy)]
    # launchd does not read shell startup files. Include CLI locations, never
    # copy credentials or the rest of the interactive environment into a plist.
    bins = [str(Path(binary).parent) for name in ("python3", "codex", "agy", "claude", "node", "paseo", "jira", "lark-cli")
            if (binary := shutil.which(name)) and Path(binary).is_absolute()]
    bins += ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
    return {
        "Label": LABEL, "ProgramArguments": args, "WorkingDirectory": str(root),
        "EnvironmentVariables": {"PATH": os.pathsep.join(dict.fromkeys(bins))},
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 15,
        "StandardOutPath": str(data / "cockpit.stdout.log"),
        "StandardErrorPath": str(data / "cockpit.stderr.log"),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resume-workflows", type=Path)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--install", action="store_true", help="Write a new plist instead of printing it")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Invalid TCP port")
    payload = plistlib.dumps(definition(ROOT, args.resume_workflows, args.port))
    if not args.install:
        sys.stdout.buffer.write(payload)
        return
    if sys.platform != "darwin":
        parser.error("Installation requires macOS")
    dest = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        if dest.read_bytes() != payload:
            parser.error(f"Existing LaunchAgent differs. Review it before replacing {dest}")
    else:
        with dest.open("xb") as file:
            file.write(payload)
    print(dest)


if __name__ == "__main__":
    main()
