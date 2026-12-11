#!/usr/bin/env python3
"""Capture native rate_limits, then preserve the user's existing statusline output."""
from __future__ import annotations
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from tribody.config import resolve_data_dir, load_config
from tribody.quota_collectors import save_claude_snapshot


def main():
    raw = sys.stdin.buffer.read()
    data_dir = resolve_data_dir()
    try:
        cfg = load_config(data_dir).get('collectors', {}).get('quotas', {})
        if cfg.get('enabled') and cfg.get('claude', True):
            save_claude_snapshot(data_dir, json.loads(raw))
    except (ValueError, OSError, TypeError, AttributeError):
        pass
    # This trusted local shell command is the exact existing user configuration,
    # not a command constructed from model output or statusline input.
    try:
        previous = json.loads((data_dir/'claude-statusline-original.json').read_text())
        command = previous.get('command') if isinstance(previous, dict) else None
        if command:
            subprocess.run(command, shell=True, input=raw, timeout=15)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
