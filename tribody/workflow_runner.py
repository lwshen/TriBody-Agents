"""Trusted project profiles and structured, single-turn workflow calls."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

from .verify import DEFAULT_ALLOWED_PREFIXES, create_receipt, verify_receipt


class AgentFailure(Exception):
    """Actionable text safe to show locally, without raw agent output."""


def load_projects(path: Path) -> dict:
    profiles = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(profiles, dict) or not profiles:
        raise ValueError("Expected a non-empty workflow project map")
    for name, spec in profiles.items():
        if not re.fullmatch(r"[\w.-]{1,80}", name) or not isinstance(spec, dict):
            raise ValueError("Invalid workflow project")
        folder = Path(spec.get("workspace") or "").expanduser()
        commands = spec.get("verify_commands")
        if not folder.is_absolute() or not folder.is_dir() or folder.resolve() == Path(folder.anchor):
            raise ValueError(f"{name}: expected an existing absolute workspace")
        if not isinstance(commands, list) or not commands or not all(
            isinstance(c, str) and any(c == prefix or c.startswith(prefix + " ")
                                       or (prefix.endswith("scripts/verify") and c.startswith(prefix))
                                       for prefix in DEFAULT_ALLOWED_PREFIXES) for c in commands
        ):
            raise ValueError(f"{name}: configure nonempty allowlisted verify_commands")
        if spec.get("hub", "auto") not in ("auto", "agy", "codex"):
            raise ValueError(f"{name}: unknown hub")
        spec["workspace"] = str(folder.resolve())
        spec["timeout"] = int(spec.get("timeout", 1800))
        if not 1 <= spec["timeout"] <= 86400:
            raise ValueError(f"{name}: invalid timeout")
        spec["digest"] = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    return profiles


def hub_for(spec: dict, routing: dict) -> str:
    hub = spec.get("hub", "auto")
    if hub != "auto":
        return hub
    if routing["recommended_hub"] == "executor" or not shutil.which("agy"):
        return "codex"
    return "agy"


def prompt_for(job: dict) -> str:
    stage = job["stage"]
    instructions = {
        "plan": '只读规划，拆成 1 到 8 个按依赖排序的单目标步骤，写明每步验收条件。'
                '返回 {"status":"planned","steps":["步骤与验收条件"]}。',
        "execute": '只执行 current 指定的步骤。先检查已有成果，避免重复操作。'
                   '完成后返回 {"status":"completed","summary":"交付物、改动与验证证据"}。',
        "review": '只读验收。按原需求检查实际工作区、交付物和测试证据。证据不足时阻塞。'
                  '返回 {"status":"accepted","summary":"验收结论及依据"} 或 '
                  '{"status":"rework","summary":"失败依据和具体修复目标"}。',
    }
    context = {k: job[k] for k in ("task_id", "title", "brief", "steps", "completed", "feedback", "guidance")}
    if "step_approval" in job:
        context["step_approval"] = job["step_approval"]
    if stage == "execute":
        context["current"] = job["steps"][len(job["completed"])]
    if stage == "review":
        context["checks"] = job["checks"]
    return (
        f"TriBody {stage}。你已被派单，禁止再派单或启动其他 Agent。遵守项目规则和用户授权。"
        "不得删除文件、对外发送消息、绕过审批或交互验证。若需这些操作、遇到权限/重大决策或其他阻塞，"
        '立即停止并返回 {"status":"blocked","summary":"原因、已完成工作和所需操作",'
        '"blocker":{"kind":"类型","hint":"解除阻塞需要提供什么"}}。'
        'kind 选 approval（等待明确授权）、login（等待登录）、evidence（缺核验结果）或 clarify（需要用户说明）。'
        '申请授权时还须在 blocker.scope 内写明本次具体操作、对象、目标环境和限制，最多 500 字。'
        '若操作必须由主会话完成（如持有登录态的浏览器），设置 blocker.requires_owner 为 true。'
        '若有 step_approval，仅本次重试可在其明确范围和原任务已有权限内继续。授权不是完成证据，'
        '不能覆盖沙箱、审批、主会话专属操作或原任务限制。仍缺结果时返回 evidence，不得重复申请同一权限。'
        "只输出一个 JSON 对象，不要代码围栏。用中文，摘要不超过 1000 字，不包含密钥或原始材料。"
        + instructions[stage] + "\n" + json.dumps(context, ensure_ascii=False)
    )


def run_agent(provider: str, job: dict, spec: dict) -> dict:
    """Workflow commands never come from the web-editable executor configuration."""
    binary = shutil.which(provider)
    if not binary:
        raise AgentFailure(f"找不到 {provider}，请检查启动服务时的 PATH")
    prompt = prompt_for(job)
    if provider == "agy":
        argv = [binary, "--mode", "plan", "--sandbox", "--disable-slash-commands", "--print", prompt]
        prompt = ""
    else:
        sandbox = "workspace-write" if job["stage"] == "execute" else "read-only"
        argv = [binary, "exec", "--sandbox", sandbox, "-"]
    proc = subprocess.run(argv, input=prompt, cwd=spec["workspace"], timeout=spec["timeout"],
                          text=True, encoding="utf-8", errors="replace", capture_output=True)
    if proc.returncode:
        raise AgentFailure(f"{provider} 退出码 {proc.returncode}，请检查登录状态、额度及项目访问权限")
    text = proc.stdout.strip()
    if text.startswith("```json\n") and text.endswith("```"):
        text = text[8:-3].strip()
    reply = json.loads(text)
    if not isinstance(reply, dict):
        raise ValueError("Expected JSON object")
    return reply


def check_work(job: dict, spec: dict, directory: Path) -> dict:
    path = directory / (job["run_id"] + ".json")
    create_receipt(Path(spec["workspace"]), job["task_id"], spec["verify_commands"], output_path=path)
    verdict = verify_receipt(path)
    return {
        "verdict": verdict["verdict"],
        "stable": verdict["hash_matches_before"] and verdict["clean_tree_after"],
        "hash": verdict["expected_hash"],
        "receipt": path.name,
        "results": [{"command": r["command"], "ok": r["ok"], "returncode": r.get("returncode")}
                    for r in verdict["results"]],
    }
