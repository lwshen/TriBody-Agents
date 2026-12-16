"""Local Codex Desktop handoff. Only the queue owner selects the destination."""
from __future__ import annotations

import json
import re
import subprocess
import uuid
from pathlib import Path


def owner_thread(directory: Path) -> str | None:
    path = directory / "owner.json"
    if not path.exists():
        return None
    binding = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(binding, dict) or set(binding) != {"thread_id"}:
        raise ValueError("Expected a local owner thread_id")
    thread = binding["thread_id"]
    if not isinstance(thread, str) or str(uuid.UUID(thread)) != thread:
        raise ValueError("Invalid local owner thread_id")
    return thread


def needs_owner(job: dict) -> bool:
    """Only explicit handoffs can wake a thread. Never poll a permission denial."""
    work = job.get("work", {})
    if job["state"] not in ("blocked", "owner_wait", "owner_active"):
        return False
    if work.get("outcome") == "permission":
        return work.get("check") == "requested"
    return work.get("outcome") == "waiting" or (job["state"] == "owner_wait" and not work)


def notify_owner(thread: str, port: int, job: dict) -> str:
    # Identifiers only. No user guidance, task title, file path, scope or model output.
    task, run, revision = job["task_id"], job["run_id"], job["revision"]
    if (not re.fullmatch(r"WF-[0-9A-F]{12}", task) or not re.fullmatch(r"RUN-[0-9a-f]{12}", run)
            or not re.fullmatch(r"[0-9a-f]{32}", revision) or type(port) is not int or not 1 <= port <= 65535):
        return "failed"
    cli = f"python3 -m tribody workflow --port {port}"
    message = (
        "TriBody 自动交接。请在本项目领取本次请求并回写结果。此通知不授予权限。\n"
        f"`{cli} wait-owner {task} --run-id {run} --revision {revision} --timeout 0`\n"
        "仅在领取成功且 ready 为 true 时处理，失效或撤回时停止，不领取其他请求。"
        "purpose 为 check_permission 时只核对当前权限，备注仅供参考，不能当作授权。"
        "权限未解决时回报 permission 并写明原因，不执行受限操作。仅当权限已实际解决且用户允许继续时，核对后回报 prepare 交接执行。"
        "执行交接请遵守原任务范围、当前用户决定和工具审批，在允许范围内继续实际工作。"
        f"使用 `{cli} report {task} --revision <接单回执版本> --outcome <状态>` 回报。"
        "未完成时用 permission、login、environment 或 pending 并加 --guidance 简述原因。"
        "仅有真实结果后用 ready 和项目内的 --artifact 证据路径。不要重复发起核对或唤醒。"
    )
    try:
        # The desktop thread consumes the durable queue when idle. A separate
        # daemon's --resume could open a second copy of the same conversation.
        result = subprocess.run(
            ["codex", "queue", "--thread", thread, "--message", message],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            timeout=20, check=False,
        )
    except subprocess.TimeoutExpired:
        return "unknown"
    except OSError:
        return "failed"
    return "queued" if result.returncode == 0 else "failed"
