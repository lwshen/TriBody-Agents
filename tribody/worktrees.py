"""Opt-in, per-workflow Git checkouts. The registered checkout is never a fallback."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
from pathlib import Path

_ADD_LOCK = threading.Lock()


class WorktreeError(ValueError):
    """An actionable local error, without raw Git or installer output."""


def validate_profile(spec):
    if "worktree" not in spec:
        return
    policy = spec["worktree"]
    if not isinstance(policy, dict) or set(policy) - {"base", "setup"}:
        raise ValueError("Invalid worktree policy")
    base = policy.get("base")
    if not isinstance(base, str) or not re.fullmatch(r"origin/[A-Za-z0-9_][A-Za-z0-9._/-]*", base):
        raise ValueError("Expected an origin branch for worktree.base")
    if ".." in base or "//" in base or base.endswith(("/", ".", ".lock")):
        raise ValueError("Invalid worktree base")
    if "setup" in policy:
        if not isinstance(policy["setup"], str):
            raise ValueError("Expected worktree.setup to be a local script path")
        hook = Path(policy["setup"]).expanduser()
        if not hook.is_absolute() or hook.suffix != ".py" or not hook.is_file():
            raise ValueError("Expected a trusted local Python worktree setup script")
        policy["setup"] = str(hook.resolve())


def binding(spec, group):
    if not isinstance(group, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}", group):
        raise ValueError("Invalid worktree group")
    repo = Path(spec["workspace"])
    root = Path.home() / ".codex" / "worktrees"
    path = root / group / repo.name
    if path.is_relative_to(repo) or repo.is_relative_to(path):
        raise ValueError("Worktree and registered checkout overlap")
    return {"path": str(path), "branch": "codex/" + group}


def bound_spec(spec, job):
    """Recompute the destination from trusted configuration on every use."""
    if "worktree" not in spec:
        if job.get("worktree"):
            raise WorktreeError("工作树配置缺失，请核对项目")
        return spec
    expected = binding(spec, job.get("worktree_group", job["task_id"]))
    tree = job.get("worktree", {})
    if any(tree.get(k) != v for k, v in expected.items()):
        raise WorktreeError("任务工作树记录不匹配，请核对目录和分支")
    return dict(spec, workspace=expected["path"])


def _git(repo, *args):
    result = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True,
                            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"}, timeout=90)
    if result.returncode:
        raise WorktreeError(f"git {args[0]} 失败，请检查仓库权限、基线、磁盘和工作树记录")
    return result.stdout.strip()


def check_tree(spec, job):
    """Reject missing, switched or substituted checkouts, including symlink aliases."""
    path = Path(bound_spec(spec, job)["workspace"])
    repo = Path(spec["workspace"])
    tree = job["worktree"]
    if (not tree.get("base_commit") or repo.resolve() != repo or path.resolve() != path
            or not (path / ".git").is_file()
            or (path / ".git").is_symlink() or _git(path, "rev-parse", "--show-toplevel") != str(path)
            or _git(path, "rev-parse", "--absolute-git-dir") != tree.get("git_dir")
            or _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
            != _git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
            or _git(path, "branch", "--show-current") != tree["branch"]):
        raise WorktreeError("工作树已移动、缺失或分支不匹配，请恢复本任务的检出")
    _git(path, "merge-base", "--is-ancestor", tree["base_commit"], "HEAD")


def prepare(spec, job):
    """Create only on first dispatch. Retry a failed installer in the same checkout."""
    scoped = bound_spec(spec, job)
    if "worktree" not in spec:
        return scoped
    policy = spec["worktree"]
    tree = job["worktree"]
    path = Path(scoped["workspace"])
    repo = Path(spec["workspace"])
    if "base_commit" not in tree:
        if job["stage"] != "plan":
            raise WorktreeError("工作树缺少已登记的基线，停止执行")
        with _ADD_LOCK:
            if (repo.resolve() != repo or _git(repo, "rev-parse", "--show-toplevel") != str(repo)
                    or path.resolve() != path or path.exists() or path.is_symlink()
                    or _git(repo, "branch", "--list", tree["branch"])):
                raise WorktreeError("源仓库不匹配或工作树目录、分支已存在，不接管已有改动")
            ref = policy["base"]
            _git(repo, "check-ref-format", "refs/heads/" + ref.split("/", 1)[1])
            _git(repo, "fetch", "--no-write-fetch-head", "--no-tags", "--no-recurse-submodules",
                 "origin", "refs/heads/" + ref.split("/", 1)[1] + ":refs/remotes/" + ref)
            sha = _git(repo, "rev-parse", "--verify", "refs/remotes/" + ref + "^{commit}")
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _git(repo, "worktree", "add", "--no-track", "-b", tree["branch"], str(path), sha)
            tree.update(base_commit=sha, git_dir=_git(path, "rev-parse", "--absolute-git-dir"))
    check_tree(spec, job)
    if policy.get("setup") and not tree.get("prepared") and job["stage"] == "execute":
        result = subprocess.run([sys.executable, "-I", policy["setup"]], cwd=path, capture_output=True,
                                timeout=min(spec["timeout"], 600))
        if result.returncode:
            raise WorktreeError("工作树初始化失败，请检查本机准备脚本及依赖，修复后继续原任务")
        check_tree(spec, job)
        tree["prepared"] = True
    return scoped
