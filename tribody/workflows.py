"""Single-writer queues with dependency checks and workspace-exclusive dispatch."""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path

from .config import _atomic_write_json
from .routing import evaluate_routing, reserve_advisor_gate
from .store import TriBodyStore, utc_now
from .verify import snapshot_hash
from . import worktrees
from .workflow_sources import read_rules, request_key, source_id, sync_assigned
from .workflow_owner import needs_owner, notify_owner, owner_thread
from .workflow_recovery import ensure_frontend, evidence_receipt, execution_policy
from .workflow_policy import advisor_prompt, arbitrate, install_plan, retry_read, route
from .workflow_runner import (AgentFailure, HubUnavailable, TemporaryFailure, check_work,
                              load_projects, run_advisor, run_agent)

LOG = logging.getLogger(__name__)
OWNER_STATES = ("owner_wait", "owner_active")
WORK_LABELS = {"environment": "环境未就绪", "login": "等待登录", "permission": "等待平台放行",
               "pending": "尚未完成业务操作", "preparing": "正在检查执行环境",
               "waiting": "等待主会话执行", "active": "主会话正在处理"}


def _note(job, message):
    job["updated_at"] = utc_now()
    job["events"].append({"at": job["updated_at"], "detail": message})
    job["events"] = job["events"][-60:]


def _block(job, reason, state="blocked"):
    if state not in ("quota", "paused"):
        job.pop("work", None)
        job.pop("review_proof", None)
        job.pop("blocker", None)
        job.pop("pending_approval", None)
        job.pop("owner_returned", None)
    job.update(state=state, reason=reason)
    _note(job, reason)


def _blocker_spec(value):
    """Accept bounded descriptions only. Actions and permissions never come from model text."""
    if not isinstance(value, dict) or value.get("kind") not in ("approval", "evidence", "login", "clarify"):
        return {}
    spec = {"kind": value["kind"]}
    for key in ("hint", "scope"):
        text = value.get(key)
        if isinstance(text, str) and 0 < len(text.strip()) <= 500:
            spec[key] = text.strip()
    if spec["kind"] == "approval" and not spec.get("scope"):
        return {}
    if spec["kind"] == "approval" and value.get("requires_owner") is True:
        spec["requires_owner"] = True
    return spec


def _handoff(job, link):
    if (not link or job["state"] not in ("blocked", *OWNER_STATES) or job["stage"] != "execute"
            or link.get("step") != len(job["completed"]) + 1
            or link.get("run_id", job["run_id"]) != job["run_id"]):
        return {}
    return link


def _blocker(job, link):
    """One source of choices for the local UI and the control endpoint."""
    if job["state"] in ("advisor", "interrupted"):
        return {"kind": job["state"], "choices": ["resolved"]}
    handoff = _handoff(job, link)
    spec = _blocker_spec(handoff.get("blocker") or job.get("blocker"))
    kind = spec.get("kind", "verify" if job["stage"] == "verify" else "other")
    if kind == "approval":
        # Linked approval overrides were created as owner-only handoffs. Never
        # broaden those decisions to a worker, including on upgrade.
        owner = bool(handoff.get("blocker") or spec.get("requires_owner"))
        # A changed scope (even after restart) invalidates an open form and any old decision.
        identity = [job["task_id"], job["profile"], job["stage"], len(job["completed"]),
                    job["run_id"], spec, handoff.get("summary")]
        if not owner:
            # An old "save decision only" form cannot authorize automated dispatch.
            identity.append("retry-current-step-v1")
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        record = job.get("approval", {})
        decision = record.get("decision") if record.get("request") == key else None
        choices = ["approve", "decline"] if not decision else (
            ["withdraw"] if decision == "approve" else ["approve"])
        return dict(spec, request=key, decision=decision, choices=choices + ["evidence"],
                    route="owner" if owner else "worker")
    # Older tabs can submit comments only via "clarify". The controller
    # accepts this for open permission checks, never as a request to run.
    work = job.get("work", {})
    evidence = ["evidence"]
    if job["state"] == "blocked" and work.get("outcome") == "permission" and not work.get("check"):
        evidence.append("clarify")
    choices = {"login": ["login"], "evidence": evidence,
               "clarify": ["clarify"], "verify": ["resolved"]}
    return dict(spec, kind=kind, choices=choices.get(kind, ["resolved", "clarify"]))


def _needs_work(job):
    return (job["state"] in OWNER_STATES or
            (job["state"] == "blocked" and (job.get("work") or job.get("blocker", {}).get("kind") == "evidence")))


def _work_view(job, link):
    policy = execution_policy(job, link)
    default = {"owner_wait": "waiting", "owner_active": "active"}.get(job["state"], "pending")
    work = job.get("work", {})
    status = work.get("outcome", default)
    choices = ["pending", "ready"] if status == "active" else ["prepare", "pending", "ready"]
    view = dict(status=status, label=WORK_LABELS[status], choices=choices, **work,
                artifact=policy.get("evidence_file", ""), frontend=bool(policy.get("frontend")),
                modes=policy.get("required_modes", []))
    if status == "permission":
        # Keep new radio values out of the older clients' choices.
        phase = work.get("check")
        if phase:
            view["choices"] = ["ready"]
        label, options = {
            "requested": ("已请求核对权限，等待主会话接单", ["cancel_check", "ready"]),
            "claimed": ("主会话已接单，正在核对权限", ["ready"]),
        }.get(phase, ("需要外部授权", ["check_permission", "prepare", "ready"]))
        view.update(label=label, permission_choices=options)
    if job["state"] in OWNER_STATES:
        view["choices"].append("withdraw")
        if "permission_choices" in view:
            view["permission_choices"].append("withdraw")
    return view


def _work_update(job, outcome, detail):
    job["work"] = {"outcome": outcome, "detail": detail}
    _note(job, WORK_LABELS[outcome] + (" · " + detail if detail else ""))


def _approved(job, link, route):
    """Rebuild the original request before delivering it, including after restart."""
    record = job.get("approval", {})
    blocker = _blocker({**job, "state": "blocked"}, link)
    return (blocker.get("route") == route and blocker.get("decision") == "approve"
            and record.get("run_id") == job["run_id"] and record.get("scope") == blocker["scope"])


def _schedule_approval(job, route):
    job["pause"] = False
    if route == "owner":
        job["state"] = "owner_wait"
        _note(job, "授权已核对，等待主会话接单")
    else:
        job.update(state="queued", pending_approval=True, reason="")
        _note(job, "授权已核对，当前步骤已自动排队")


def _summary(reply):
    value = reply.get("summary")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing summary")
    return value.strip()[:1500]


def _rework(job, feedback, limit):
    job["feedback"] = feedback
    if job["rework_count"] >= limit:
        _block(job, "返工次数已达上限，请复盘后另建任务", "stopped")
        return
    job["rework_count"] += 1
    job["steps"].append("修复验收发现的问题，核对原需求，避免引入回归。")
    job.update(stage="execute", checks={})
    if job["rework_count"] == 3:
        if job.get("smart"):
            arbitrate(job)
            _note(job, "两轮返工未通过，等待 Opus 仲裁")
        else:
            _block(job, "两轮返工后仍未通过，请提供 Opus 仲裁意见", "advisor")
    else:
        _note(job, f"准备返工 R{job['rework_count']}")


def advance(job, reply, limit):
    """Accept one typed result, never interpret model output as a command or path."""
    stage = job["stage"]
    status = reply.get("status")
    job.update(state="queued", reason="")
    if stage == "advise":
        if status == "blocked":
            _block(job, _summary(reply), "advisor")
        elif status == "advised":
            job.setdefault("advice", []).append(dict(gate=job["consult"]["gate"],
                                                       model=reply["model"], summary=_summary(reply)))
            job.update(stage="execute", advisor_reviewed=True)
        else:
            raise ValueError("Expected an advisory opinion")
    elif status == "blocked":
        _block(job, _summary(reply))
        job["blocker"] = _blocker_spec(reply.get("blocker"))
    elif stage == "plan" and status == "planned":
        steps = reply.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 8 or not all(
            isinstance(s, str) and 0 < len(s.strip()) <= 1200 for s in steps
        ):
            raise ValueError("Invalid plan")
        job.update(steps=steps, stage="execute")
        if job.get("smart"):
            install_plan(job, reply)
        if job["mode"] == "plan":
            _block(job, "计划已生成，等待确认执行", "planned")
    elif stage == "execute" and status == "completed":
        job["completed"].append(_summary(reply))
        if len(job["completed"]) == len(job["steps"]):
            job["stage"] = "verify"
    elif stage == "verify":
        job["checks"] = reply
        if not reply["stable"] or not reply["results"] or any(
            r["returncode"] is None for r in reply["results"]
        ):
            _block(job, "验收环境变化或缺少检查结果，请核对后重新验收")
        elif reply["verdict"] == "PASS" and all(r["ok"] for r in reply["results"]):
            job["stage"] = "review"
        else:
            failed = [r["command"] for r in reply["results"] if not r["ok"]]
            _rework(job, "复现并修复失败的验收命令：" + "、".join(failed), limit)
    elif stage == "review" and status == "accepted":
        if job["checks"].get("verdict") != "PASS":
            raise ValueError("Missing verification")
        job.update(stage="done", state="done", feedback="", result=_summary(reply))
    elif stage == "review" and status == "rework":
        _rework(job, _summary(reply), limit)
    else:
        raise ValueError("Unexpected agent response")


class Workflows:
    def __init__(self, store: TriBodyStore, projects: Path, *, resume_from: Path | None = None,
                 port: int = 8765, workers: int = 2):
        if type(workers) is not int or not 1 <= workers <= 8:
            raise ValueError("Expected 1–8 workflow workers")
        self.workers = workers
        self.threads = []
        self.scheduler = self
        self.preparing = set()
        self.store = store
        self.projects = load_projects(projects)
        self.legacy: Workflows | None = None
        self.resume_only = resume_from is not None
        self.sources = {} if self.resume_only else read_rules(store.data_dir / "workflow-sources.json", self.projects)
        self.sync_status = {}
        self.poller = None
        self.directory = (resume_from or store.data_dir) / "workflows"
        if self.resume_only and not (self.directory / "queue.json").is_file():
            raise ValueError("Existing workflow queue required")
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self.path = self.directory / "queue.json"
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread = None
        self.failure = None
        self.owner = owner_thread(self.directory)
        self.port = port
        self.wake_event = threading.Event()
        self.notifier = None
        # Only the Cockpit holding this file lock may recover jobs or dispatch.
        self.guard = (self.directory / "worker.lock").open("a+b")
        try:
            if os.name == "nt":
                import msvcrt
                self.guard.seek(0)
                msvcrt.locking(self.guard.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.jobs = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
            # Explicit links only. Titles, notes and project names cannot identify a run.
            links = self.directory / "links.json"
            self.links = json.loads(links.read_text(encoding="utf-8")) if links.exists() else {}
            linked = set()
            for workflow_id, link in self.links.items():
                target = link.get("task_id", "")
                if (workflow_id not in self.jobs or not re.fullmatch(r"T-[0-9A-F]{6}", target)
                        or target in linked):
                    raise ValueError("Invalid or duplicate workflow link")
                linked.add(target)
                if "blocker" in link and (not _blocker_spec(link["blocker"]) or not link.get("run_id")):
                    raise ValueError("A blocker override requires a valid kind and an exact run_id")
                if "execution" in link:
                    policy = link["execution"]
                    if (not isinstance(policy, dict) or type(policy.get("step")) is not int
                            or policy["step"] < 1 or not isinstance(policy.get("match", {}), dict)
                            or not isinstance(policy.get("required_modes", []), list)
                            or not all(isinstance(m, str) and m for m in policy.get("required_modes", []))):
                        raise ValueError("Invalid execution policy")
            for job in list(self.jobs.values()):
                if job["state"] == "running":
                    paused = job.pop("pause", False)
                    job["pause"] = False
                    if (not paused and job["stage"] in ("plan", "review")
                            and retry_read(job, "服务中断，只读步骤等待恢复")):
                        _note(job, job["reason"])
                    else:
                        _block(job, "服务中断，先核对原进程和已有成果，再确认是否重试", "interrupted")
                    self._save(job)
                elif job["state"] in OWNER_STATES and not _approved(job, self.links.get(job["task_id"]), "owner"):
                    _block(job, "主会话申请已变化，请核对原操作和范围", "interrupted")
                    self._save(job)
                elif (job["state"] == "blocked" and job.get("approval")
                      and _approved(job, self.links.get(job["task_id"]), "owner")):
                    # Migrate only a matching legacy handoff. No external work
                    # can start until the owner claims this exact run.
                    _schedule_approval(job, "owner")
                    self._save(job)
                elif self.owner and needs_owner(job):
                    wake = job.get("owner_wake")
                    if not wake:
                        self._save(copy.deepcopy(job))
                    elif wake["target"] != self.owner or wake["status"] == "sending":
                        # Never replay an ambiguous send, or silently redirect it.
                        job = copy.deepcopy(job)
                        job["owner_wake"]["status"] = "unknown"
                        self._write(job)
                    elif wake["status"] == "pending":
                        self.wake_event.set()
        except Exception:
            self.guard.close()
            raise

    def attach(self, runtime: Path):
        """Mount an existing queue before starting the single dispatch thread."""
        if self.thread or self.resume_only or self.legacy or runtime.resolve() == self.directory.parent.resolve():
            raise ValueError("Expected a distinct legacy runtime and a stopped primary queue")
        legacy = Workflows(self.store, runtime / "projects.json", resume_from=runtime, port=self.port)
        try:
            if self.jobs.keys() & legacy.jobs.keys():
                raise ValueError("Duplicate workflow ID across queues")
            linked = [link["task_id"] for q in (self, legacy) for link in q.links.values()]
            if len(set(linked)) != len(linked):
                raise ValueError("Duplicate linked task across queues")
            # One lock for scheduling and controls. Each runtime retains its own
            # writer lock, project digests, receipts, permissions and owner.
            legacy.lock = self.lock
            legacy.scheduler = self
            self.legacy = legacy
        except Exception:
            legacy.close()
            raise

    def _queues(self):
        return (self.legacy, self) if self.legacy else (self,)

    def _lookup(self, task_id):
        for queue in self.scheduler._queues():
            if task_id in queue.jobs:
                return queue.jobs[task_id]
        return None

    def _dependencies(self, job):
        waiting = []
        for task_id in job.get("depends_on", []):
            parent = self._lookup(task_id)
            if (parent and parent["state"] == parent["stage"] == "done"
                    and parent.get("checks", {}).get("verdict") == "PASS"):
                continue
            waiting.append({"task_id": task_id, "state": parent["state"] if parent else "missing"})
        return waiting

    def _busy(self, job):
        """Called under the shared lock, including during legacy owner handoff."""
        project = job["project"]
        workspace = self.projects.get(project, {}).get("workspace")
        if not workspace:
            return False  # _try_claim reports the invalid profile
        tree = job.get("worktree", {})
        path = Path(tree.get("path", workspace))
        for q in self.scheduler._queues():
            for active in q.jobs.values():
                if active["task_id"] == job["task_id"] and active["task_id"] not in q.preparing:
                    continue
                if (active["state"] not in ("running", "owner_active")
                        and not (active["state"] == "interrupted" and active["stage"] in ("execute", "verify"))
                        and active.get("work", {}).get("outcome") != "active"
                        and active["task_id"] not in q.preparing):
                    continue
                name = active["project"]
                other = q.projects.get(name, {}).get("workspace")
                active_tree = active.get("worktree", {})
                other = active_tree.get("path", other)
                if ((name == project and not (tree and active_tree)) or not other or path.is_relative_to(other)
                        or Path(other).is_relative_to(path)):
                    return True
        return False

    def _write(self, job):
        updated = {**self.jobs, job["task_id"]: job}
        _atomic_write_json(self.path, updated)
        self.jobs = updated

    def _save(self, job):
        job["revision"] = uuid.uuid4().hex
        job.pop("owner_wake", None)
        if self.owner and needs_owner(job):
            job["owner_wake"] = dict(target=self.owner, status="pending", at=time.time())
        self._write(job)
        if job.get("owner_wake"):
            self.wake_event.set()

    def _notify_one(self):
        with self.lock:
            if self.stop_event.is_set() or self.failure or not self.owner:
                return False
            candidate = next((j for j in self.jobs.values()
                              if j.get("owner_wake", {}).get("status") == "pending" and needs_owner(j)), None)
            if not candidate:
                return False
            job = copy.deepcopy(candidate)
            task_id = job["task_id"]
            if (self.projects.get(job["project"], {}).get("digest") != job["profile"]
                    or job["owner_wake"]["target"] != self.owner):
                job["owner_wake"]["status"] = "failed"
                self._write(job)
                return True
            job["owner_wake"]["status"] = "sending"
            self._write(job)
        # Never hold the queue lock across the CLI. A withdrawal, new request
        # or direct owner claim invalidates this delivery's revision.
        result = notify_owner(self.owner, self.port, job)
        with self.lock:
            if self.jobs[task_id]["revision"] == job["revision"]:
                updated = copy.deepcopy(job)
                updated["owner_wake"].update(status=result, at=time.time())
                _note(updated, {"queued": "唤醒消息已排入主会话，等待接单",
                                "failed": "主会话通知失败，可重新唤醒",
                                "unknown": "唤醒消息送达情况未知，请核对后重试"}[result])
                self._write(updated)
        return True

    @staticmethod
    def _can_retry_wake(wake):
        return wake.get("status") in ("failed", "unknown") or (
            wake.get("status") == "queued" and time.time() - wake["at"] >= 120)

    def claim_owner(self, task_id, run_id, revision=None):
        """Deliver an approved step once to a waiting local owner, never to the model."""
        with self.lock:
            if self.failure or self.stop_event.is_set():
                raise ValueError("调度器已停止")
            if not isinstance(task_id, str):
                raise ValueError("Invalid task")
            if self.legacy and task_id in self.legacy.jobs:
                return self.legacy.claim_owner(task_id, run_id, revision)
            job = copy.deepcopy(self.jobs[task_id])
            if revision is not None and (not revision or job.get("revision") != revision or not needs_owner(job)
                                         or job.get("owner_wake", {}).get("target") != self.owner):
                raise ValueError("本次唤醒已失效或已接单，停止处理")
            link = self.links.get(task_id)
            blocker = _blocker(job, link)
            if self._busy(job) or self._dependencies(job):
                return {"ready": False}
            if run_id and run_id == job["run_id"] and _needs_work(job):
                work = job.get("work", {})
                outcome = work.get("outcome")
                if outcome == "permission":
                    if not work.get("check"):
                        return {"ready": False}
                    if work["check"] != "requested":
                        raise ValueError("本轮授权核对已接单")
                    if self.projects.get(job["project"], {}).get("digest") != job["profile"]:
                        raise ValueError("项目配置已变更，无法交接")
                    if job["state"] in OWNER_STATES and not _approved(job, link, "owner"):
                        raise ValueError("本轮主会话授权已失效")
                    work["check"] = "claimed"
                    _note(job, "主会话已领取权限核对请求，不新增授权")
                    self._save(job)
                    return dict(ready=True, task_id=task_id, run_id=run_id, revision=job["revision"],
                                step=len(job["completed"]) + 1, scope=None, request=None,
                                purpose="check_permission", note=work.get("note", ""))
                if outcome == "preparing":
                    return {"ready": False}
                if outcome and outcome != "waiting":
                    raise ValueError("本轮已接单或仍有未解决的前置条件")
                if outcome == "waiting" and job["state"] in ("blocked", "owner_active"):
                    # A request to execute missing work is not a new authorization.
                    if self.projects.get(job["project"], {}).get("digest") != job["profile"]:
                        raise ValueError("项目配置已变更，无法交接")
                    _work_update(job, "active", "主会话已领取执行请求，仍须遵守原权限")
                    self._save(job)
                    return dict(ready=True, task_id=task_id, run_id=run_id, revision=job["revision"],
                                step=len(job["completed"]) + 1, scope=None, request=None,
                                required_modes=execution_policy(job, link).get("required_modes", []))
            if not run_id or job["run_id"] != run_id or blocker.get("route") != "owner":
                raise ValueError("此轮次没有匹配的主会话申请")
            if job["state"] == "blocked" and not blocker["decision"]:
                return {"ready": False}
            if job["state"] != "owner_wait" or not _approved(job, link, "owner"):
                raise ValueError("授权未通过、已撤回或该轮次已接单")
            if self.projects.get(job["project"], {}).get("digest") != job["profile"]:
                raise ValueError("项目配置已变更，无法交接")
            job["state"] = "owner_active"
            job.pop("work", None)
            _note(job, "主会话已接单，等待本步操作结果")
            self._save(job)
            return dict(ready=True, task_id=task_id, run_id=run_id, revision=job["revision"],
                        step=len(job["completed"]) + 1, scope=blocker["scope"], request=blocker["request"])

    def submit(self, project, title, brief, mode, request_id, priority="normal",
               depends_on=None, source=None, worktree_group=None):
        if self.resume_only:
            raise ValueError("This queue only accepts existing workflows")
        if self.failure or self.stop_event.is_set():
            raise ValueError("调度器已停止，请检查服务日志")
        if not all(isinstance(v, str) for v in (project, title, brief, mode, request_id)):
            raise ValueError("Invalid workflow fields")
        if project not in self.projects or mode not in ("plan", "run"):
            raise ValueError("Unknown project or mode")
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,96}", request_id):
            raise ValueError("Invalid request_id")
        if not title.strip() or len(title) > 160 or not brief.strip() or len(brief.encode()) > 24000:
            raise ValueError("Expected title (1–160) and brief (1–24000 bytes)")
        if priority not in ("normal", "critical"):
            raise ValueError("Invalid priority")
        fields = dict(project=project, title=title.strip(), brief=brief.strip(), mode=mode)
        if worktree_group is not None:
            if "worktree" not in self.projects[project]:
                raise ValueError("Project does not support isolated worktrees")
            fields["worktree_group"] = worktree_group
        if priority == "critical":
            fields["priority"] = priority
        depends_on = [] if depends_on is None else depends_on
        if (not isinstance(depends_on, list) or len(depends_on) > 32
                or not all(isinstance(k, str) and re.fullmatch(r"WF-[A-F0-9]{12}", k) for k in depends_on)
                or len(set(depends_on)) != len(depends_on)):
            raise ValueError("前置任务必须为不重复的工作流编号，最多 32 项")
        if depends_on:
            fields["depends_on"] = sorted(depends_on)
        if source is not None:
            source = source_id(source)
            request_id = request_key(project, source)
            fields["source"] = source
        with self.lock:
            # Immutable edges to existing workflows only: cycles cannot be submitted.
            if any(self._lookup(k) is None for k in depends_on):
                raise ValueError("找不到前置工作流，请检查编号和已接入的队列")
            matches = [job for q in self._queues() for job in q.jobs.values()
                       if job.get("request_id") == request_id]
            if matches:
                old = matches[0]
                if (len(matches) != 1 or old["profile"] != self.projects[project]["digest"]
                        or old.get("worktree_group") != worktree_group
                        or old.get("priority", "normal") != priority
                        or old.get("depends_on", []) != sorted(depends_on) or old.get("source") != source
                        or not all(old.get(k) == v for k, v in fields.items())):
                    if source:
                        raise ValueError("该外部任务已导入，原工作流为 " + old["task_id"])
                    raise ValueError("Request ID already used for another submission")
                return old["task_id"]
            task_id = "WF-" + uuid.uuid4().hex[:12].upper()
            if "worktree" in self.projects[project]:
                tree = worktrees.binding(self.projects[project], fields.get("worktree_group", task_id))
                if any(j.get("worktree", {}).get("path", "").casefold() == tree["path"].casefold()
                       for q in self._queues() for j in q.jobs.values()):
                    raise ValueError("工作树已绑定其他任务，请使用新的需求编号")
                fields["worktree"] = tree
            job = dict(**fields, task_id=task_id, request_id=request_id, created_at=utc_now(),
                       profile=self.projects[project]["digest"], state="queued", stage="plan",
                       rework_count=0, steps=[], completed=[], events=[], pause=False, checks={},
                       reason="", feedback="", guidance="", result="", provider="", run_id="")
            if self.projects[project].get("smart_routing"):
                job["smart"] = True
            _note(job, "已提交，等待规划")
            self._save(job)
            return task_id

    def _report(self, job, outcome, guidance, artifact):
        link = self.links.get(job["task_id"])
        policy = execution_policy(job, link)
        project = self.projects.get(job["project"])
        if not project or project["digest"] != job["profile"]:
            raise ValueError("项目配置已变化，请先恢复原配置")
        if job["state"] in OWNER_STATES and not _approved(job, link, "owner"):
            raise ValueError("本轮主会话授权已失效")
        if job.get("work", {}).get("outcome") == "preparing":
            raise ValueError("环境检查尚未结束")
        work = job.get("work", {})
        if outcome in ("check_permission", "cancel_check"):
            if work.get("outcome") != "permission":
                raise ValueError("当前没有待核对的外部授权")
            if outcome == "cancel_check":
                if work.get("check") != "requested":
                    raise ValueError("仅能取消尚未接单的核对请求")
                work.pop("note", None)
                work.pop("check")
                _note(job, "已取消核对请求，原权限阻塞仍保留")
            else:
                if work.get("check"):
                    raise ValueError("本轮已请求核对，请勿重复提交")
                # Local handoff only. Neither the note nor the request is a grant,
                # execution evidence, or guidance for the model.
                work.update(check="requested", note=guidance.strip())
                _note(job, "已请求主会话核对权限，等待接单，未发起执行")
        elif outcome == "prepare":
            if self.owner and needs_owner(job):
                raise ValueError("已通知主会话。请等待接单或使用重新唤醒")
            if work.get("check") == "requested":
                raise ValueError("已有核对请求，请先核对接单状态")
            if job.get("work", {}).get("outcome") == "active" or (job["state"] == "owner_active" and not job.get("work")):
                raise ValueError("请先核对已接单的操作，避免重复执行")
            _work_update(job, "preparing", "")
        elif outcome in ("environment", "login", "permission", "pending"):
            if not guidance.strip():
                raise ValueError("请说明尚未完成的操作")
            _work_update(job, outcome, guidance.strip())
        elif outcome == "ready":
            proof = evidence_receipt(job, worktrees.bound_spec(project, job), policy, artifact)
            job["review_proof"] = proof
            job["guidance"] = "先检查本轮实际结果，不新增权限。证据文件：" + proof["artifact"]
            if guidance.strip():
                job["guidance"] += "。补充说明：" + guidance.strip()
            if job["state"] in OWNER_STATES:
                job["owner_returned"] = True
            job.pop("work", None)
            job.pop("blocker", None)
            job.update(state="queued", pause=False, reason="")
            _note(job, "已核对证据文件，当前步骤排队复核")
        else:
            raise ValueError("需要明确报告执行结果")

    def control(self, task_id, action, guidance="", *, revision=None, response=None, request=None,
                outcome=None, artifact=None):
        if self.failure or self.stop_event.is_set():
            raise ValueError("调度器已停止，请检查服务日志")
        if not isinstance(task_id, str) or not isinstance(guidance, str) or len(guidance) > 1500:
            raise ValueError("Invalid task or guidance")
        with self.lock:
            if self.legacy and task_id in self.legacy.jobs:
                return self.legacy.control(task_id, action, guidance, revision=revision, response=response,
                                           request=request, outcome=outcome, artifact=artifact)
            job = copy.deepcopy(self.jobs[task_id])
            state = job["state"]
            if revision is not None and revision != job.get("revision", job["run_id"]):
                raise ValueError("任务已更新。本次未提交，请保留输入，重新载入网页后核对最新状态")
            if action == "retry-wake":
                if (not self.owner or not revision or not needs_owner(job)
                        or not self._can_retry_wake(job.get("owner_wake", {}))):
                    raise ValueError("当前没有可以重新唤醒的请求")
                _note(job, "已重新申请唤醒，原消息失效")
                self._save(job)
                return
            # Older tabs offered resume/clarify even when evidence was missing.
            # Accept a current permission note only as a request for owner review.
            if (action == "resume" and response == "clarify" and state == "blocked"
                    and job.get("blocker", {}).get("kind") == "evidence"):
                if job.get("work", {}).get("outcome") != "permission" or not guidance.strip():
                    raise ValueError("旧版补充要求不能启动复核。请重新载入网页，选择交接执行或检查已有结果")
                action, response, outcome = "report", None, "check_permission"
            pending = job.get("pending_approval") and state in ("queued", "quota", "paused")
            if response is not None or action == "decide":
                blocker = _blocker(job, self.links.get(task_id))
                allowed = (state in ("blocked", "advisor", "interrupted", *OWNER_STATES)
                           or (pending and response == "withdraw"))
                if (not allowed or not revision
                        or response not in blocker["choices"] or action not in ("resume", "decide")):
                    raise ValueError("当前阻塞不支持此操作，请刷新后重试")
                if (response in ("approve", "decline", "withdraw")) != (action == "decide"):
                    raise ValueError("授权决定与恢复执行需分开提交")
                if blocker["kind"] == "approval" and request != blocker["request"]:
                    raise ValueError("授权范围已变化，请重新查看申请")
            if action == "report":
                if not revision or not _needs_work(job):
                    raise ValueError("当前任务不接受此执行回执")
                self._report(job, outcome, guidance, artifact)
            elif action == "decide":
                if guidance:
                    raise ValueError("授权范围不能通过回复更改")
                job["approval"] = dict(request=request, decision=response, scope=blocker["scope"],
                                       run_id=job["run_id"], at=utc_now())
                if response == "approve":
                    _schedule_approval(job, blocker["route"])
                    if blocker["route"] == "owner" and execution_policy(job, self.links.get(task_id)).get("frontend"):
                        _work_update(job, "preparing", "")
                else:
                    job.pop("work", None)
                    job.pop("pending_approval", None)
                    if pending:
                        job["reason"] = "已撤回本轮授权，执行器未接单。"
                    job["state"] = "blocked"
                    _note(job, "未授权，保留当前进度" if response == "decline" else "已撤回本次授权，保留当前进度")
            elif action == "pause" and state in ("running", "queued", "quota"):
                if state == "running":
                    job["pause"] = True
                    _note(job, "将在当前步骤结束后暂停")
                else:
                    _block(job, "已暂停", "paused")
            elif action == "resume" and response == "evidence" and state == "blocked":
                self._report(job, "ready", "", guidance.strip())
            elif action == "resume" and state in ("planned", "paused", "blocked", "advisor", "interrupted", *OWNER_STATES):
                if _needs_work(job) or (state == "blocked" and _blocker(job, self.links.get(task_id))["kind"] == "approval"):
                    raise ValueError("处理说明不能代替执行结果，请先报告进度或提交证据文件")
                if response == "login":
                    guidance = "已在原应用完成登录，请重新检查登录状态。"
                if state in ("advisor", "interrupted", "blocked") and not guidance.strip():
                    raise ValueError("请先核对阻塞原因，并填写处理结果或顾问意见")
                if state == "advisor":
                    job["advisor_reviewed"] = True
                    if job["stage"] == "advise":
                        job["stage"] = "execute"
                job.pop("retry", None)
                if guidance.strip():
                    label = {"resolved": "已处理，重新核对", "clarify": "补充说明", "login": "登录复查",
                             "evidence": "核对已有结果，不授予额外权限"}.get(response, "处理意见")
                    job["guidance"] = job["reason"] + " → " + label + "：" + guidance.strip()
                    _note(job, label + " · 已提交给执行器")
                job.update(state="queued", pause=False, reason="")
                if not job.get("pending_approval"):
                    job.pop("blocker", None)
                _note(job, "已确认继续")
            else:
                raise ValueError("Action unavailable for current state")
            self._save(job)

    def snapshot(self, local):
        with self.lock:
            rows = []
            for job in reversed(list(self.jobs.values())):
                state, stage = job["state"], job["stage"]
                if self.failure and state in ("running", "queued", "quota"):
                    state = "interrupted"
                total, count = len(job["steps"]), len(job["completed"])
                row = {k: job[k] for k in ("task_id", "title", "project", "created_at", "updated_at",
                                             "rework_count", "events")}
                workflow = {k: job[k] for k in ("pause", "stage", "provider", "run_id")}
                workflow.update(state=state, total=total, count=count)
                link = self.links.get(job["task_id"])
                if link:
                    workflow["linked_task"] = link["task_id"]
                if local:
                    workflow["revision"] = job.get("revision", job["run_id"])
                    if job.get("worktree"):
                        workflow["worktree"] = {k: v for k, v in job["worktree"].items() if k != "git_dir"}
                    if job.get("depends_on"):
                        workflow["depends_on"] = job["depends_on"]
                        workflow["waiting_for"] = self._dependencies(job)
                    for key in ("route", "routes", "advice", "retry", "priority", "hub_fallback", "source"):
                        if key in job:
                            workflow[key] = job[key]
                    if self.owner:
                        wake = job.get("owner_wake", {})
                        workflow["wake"] = dict(status=wake.get("status", "enabled"),
                                                retry=self._can_retry_wake(wake))
                    if _handoff(job, link):
                        workflow["handoff"] = {k: link[k] for k in ("summary", "hint") if k in link}
                    if state in ("blocked", "advisor", "interrupted", *OWNER_STATES):
                        workflow["blocker"] = _blocker(job, link)
                        if _needs_work(job):
                            work = workflow["work"] = _work_view(job, link)
                            if self.owner and needs_owner(job) and "prepare" in work["choices"]:
                                work["choices"].remove("prepare")
                            if work["status"] == "permission" and workflow["blocker"]["kind"] == "evidence":
                                workflow["handoff"] = {
                                    "summary": work["label"] + " · " + work["detail"],
                                    "hint": "旧版的补充要求只提交权限核对请求，不能授权。请重新载入网页查看最新选项。",
                                }
                    if job.get("pending_approval"):
                        workflow["pending_request"] = job["approval"]["request"]
                    if job.get("approval", {}).get("resumed_run") == job["run_id"] and job["run_id"]:
                        workflow["auto_resumed"] = True
                    workflow.update({k: job[k] for k in ("steps", "completed", "reason", "feedback",
                                                           "result", "checks")})
                    if self.failure and state == "interrupted":
                        workflow.update(reason="调度器已停止，请检查服务日志并重启", pause=False)
                # Events containing agent summaries stay on the local machine.
                else:
                    row["events"] = []
                status = "done" if state == "done" else (
                    "blocked" if state not in ("queued", "running") else
                    "review" if stage in ("verify", "review") else "in_progress")
                display_stage = "plan" if state == "planned" else "review" if stage == "verify" else stage
                owner = "executor" if display_stage == "execute" else "hub"
                if display_stage == "advise":
                    owner, display_stage = "advisor", "review"
                elif display_stage == "execute" and len(job.get("routes", [])) > count and job["routes"][count] == "read":
                    owner = "hub"
                row.update(workflow=workflow, status=status, stage=display_stage,
                           owner=owner, track="workflow",
                           receipt_verified=state == "done", notes="", progress=100 if state == "done" else 0)
                rows.append(row)
            if self.legacy:
                rows.extend(self.legacy.snapshot(local))
                rows.sort(key=lambda row: row["created_at"], reverse=True)
            return rows

    def _prepare_one(self):
        with self.lock:
            job = next((j for j in self.jobs.values() if j.get("work", {}).get("outcome") == "preparing"
                        and not self._busy(j) and not self._dependencies(j)), None)
            if not job or self.stop_event.is_set():
                return False
            task_id, version = job["task_id"], job["revision"]
            frontend = execution_policy(job, self.links.get(task_id)).get("frontend")
            self.preparing.add(task_id)
        try:
            return self._prepare(job, frontend, task_id, version)
        finally:
            with self.lock:
                self.preparing.discard(task_id)

    def _prepare(self, job, frontend, task_id, version):
        try:
            if self.projects.get(job["project"], {}).get("digest") != job["profile"]:
                raise ValueError("项目配置已变化，请先恢复原配置")
            message = ensure_frontend(frontend, self.directory / "frontend.log") if frontend else "执行请求已登记"
            outcome = "waiting"
        except ValueError as exc:
            outcome, message = "environment", str(exc)
        except (OSError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            outcome, message = "environment", f"无法恢复本机环境（{type(exc).__name__}），请检查配置和启动日志"
        with self.lock:
            if self.jobs[task_id]["revision"] == version:
                job = copy.deepcopy(job)
                _work_update(job, outcome, message)
                self._save(job)
        return True

    def _claim(self):
        with self.lock:
            queues = self._queues()
            if any(q.stop_event.is_set() or q.failure for q in queues):
                return None
            if sum(j["state"] == "running" for q in queues for j in q.jobs.values()) >= self.workers:
                return None
            candidates = [(q, j) for q in queues for j in q.jobs.values() if j["state"] in ("queued", "quota")]
            occupied = set()
            for queue, saved in sorted(candidates, key=lambda item: item[1]["created_at"]):
                project = (queue, saved["project"], saved.get("worktree", {}).get("path"))
                if project in occupied or queue._dependencies(saved):
                    continue
                if queue._busy(saved):
                    occupied.add(project)
                    continue
                claimed = queue._try_claim(saved)
                if claimed:
                    return queue, claimed
        return None

    def _try_claim(self, saved):
        if saved.get("retry", {}).get("at", 0) > time.time():
            return None
        job = copy.deepcopy(saved)
        spec = self.projects.get(job["project"])
        if not spec or spec["digest"] != job["profile"]:
            _block(job, "项目配置不匹配，请恢复原配置后继续")
            self._save(job)
            return None
        cfg = self.store.get_config()
        quotas = self.store.get_quotas()
        routing = evaluate_routing(quotas, [], cfg, priority=job.get("priority", "normal"), project=job["project"])
        stage = job["stage"]
        smart = job.get("smart") and spec.get("smart_routing")
        if (job.get("smart") or stage == "advise") and not smart:
            _block(job, "项目未启用智能调度")
            self._save(job)
            return None
        if routing["must_consult"] and not job.get("advisor_reviewed"):
            if smart and stage in ("plan", "advise"):
                job["critical"] = True
            else:
                _block(job, "重要项目，请先提供顾问意见", "advisor")
                self._save(job)
                return None
        provider, category = route(job, spec, routing)
        uses_executor = provider == "codex" if smart else stage != "verify"
        if uses_executor and routing["tier"] == "executor_recovery":
            if job["state"] != "quota":
                _block(job, "执行额度不足，等待恢复", "quota")
                self._save(job)
            return None
        if job["state"] == "quota" and uses_executor and quotas["executor"].get("remaining_pct") is None:
            return None
        if smart:
            job["route"] = category
        proof = job.pop("review_proof", None)
        policy = execution_policy(job, self.links.get(job["task_id"]))
        if proof or policy.get("evidence_file"):
            try:
                if not proof:
                    raise ValueError("需要主会话先执行当前步骤，收到本轮运行记录后再复核")
                if proof != evidence_receipt(job, worktrees.bound_spec(spec, job), policy, proof["artifact"]):
                    raise ValueError("排队期间证据或校验条件已变化，请重新核对")
            except ValueError as exc:
                _block(job, str(exc))
                job["blocker"] = {"kind": "evidence", "hint": str(exc)}
                self._save(job)
                return None
        deliver = job.pop("pending_approval", False)
        if deliver:
            if not _approved(job, self.links.get(job["task_id"]), "worker"):
                _block(job, "授权范围或运行编号已变化，请核对后重新申请", "interrupted")
                self._save(job)
                return None
            job.pop("blocker", None)
            job["guidance"] = ""
            _note(job, "已自动恢复当前步骤，本次授权仅用于这一轮")
        job.update(state="running", reason="", provider=provider, run_id="RUN-" + uuid.uuid4().hex[:12])
        if job.pop("owner_returned", False) or deliver:
            job["approval"]["resumed_run"] = job["run_id"]
        _note(job, f"{stage} · {provider} · {category} · {job['run_id']}")
        self._save(job)
        claimed = copy.deepcopy(job)
        if job.get("depends_on"):
            claimed["prerequisites"] = []
            for parent_id in job["depends_on"]:
                parent = self._lookup(parent_id)
                item = {"task_id": parent_id, "verified": True}
                if parent["profile"] == job["profile"] and parent["project"] == job["project"]:
                    item["summary"] = parent.get("result", "")[:400]
                claimed["prerequisites"].append(item)
        if deliver:
            # Ephemeral input to this single call. Never store it as guidance.
            claimed["step_approval"] = job["approval"]["scope"]
        return claimed

    def run_one(self):
        for queue in self._queues():
            if queue._prepare_one():
                return True
        claimed = self._claim()
        if not claimed:
            return False
        queue, job = claimed
        return queue._execute(job)

    def _consult(self, job, spec):
        prompt = advisor_prompt(job)
        gate = job["consult"]["gate"]
        with self.lock:
            decision = reserve_advisor_gate(self.store, job["run_id"], gate,
                                            reason=job["task_id"], override=bool(job.get("critical")))
        if not decision["allowed"]:
            raise AgentFailure("顾问关口暂不可用，请提供人工评审意见")
        self.store.record_dispatch("hub", "advisor", f"{job['run_id']} · {gate}", task_id=job["task_id"])
        return run_advisor(prompt, spec["timeout"])

    def _execute(self, job):
        task_id, stage = job["task_id"], job["stage"]
        spec = self.projects[job["project"]]
        dispatched = stage == "execute" and job.get("route") != "read"
        try:
            spec = worktrees.prepare(spec, job)
            if job.get("worktree"):
                # Persist the checkout identity before starting a long-running model.
                with self.lock:
                    current = self.jobs[task_id]
                    if current.get("worktree") != job["worktree"]:
                        self._write(dict(current, worktree=copy.deepcopy(job["worktree"])))
            if Path(spec["workspace"]).resolve(strict=True) != Path(spec["workspace"]):
                raise AgentFailure("工作目录变化，请检查项目配置")
            if stage == "verify":
                reply = check_work(job, spec, self.directory)
            elif stage == "advise":
                reply = self._consult(job, spec)
            else:
                if dispatched:
                    self.store.record_dispatch("hub", "executor", f"{job['run_id']} · {stage}", task_id=task_id)
                reply = run_agent(job["provider"], copy.deepcopy(job), spec)
            if job.get("worktree"):
                worktrees.check_tree(self.projects[job["project"]], job)
            if stage == "review" and snapshot_hash(Path(spec["workspace"]))[0] != job["checks"]["hash"]:
                job.update(state="queued", stage="verify", checks={})
                _block(job, "工作区在验收期间发生变化，请核对后重新验证")
            else:
                limit = int(self.store.get_config()["routing"]["rework_stop_limit"])
                # A malformed response must not partially advance a job before a retry.
                updated = copy.deepcopy(job)
                advance(updated, reply, max(0, min(3, limit)))
                job = updated
                _note(job, f"{stage} · {reply.get('status') or reply.get('verdict')}")
            job.pop("retry", None)
        except worktrees.WorktreeError as exc:
            _block(job, str(exc))
        except (TemporaryFailure, subprocess.TimeoutExpired, ValueError) as exc:
            timeout = isinstance(exc, subprocess.TimeoutExpired)
            reason = "步骤超时" if timeout else str(exc) if isinstance(exc, TemporaryFailure) else (
                f"{job['provider']} · {stage} 响应或配置无效")
            if retry_read(job, reason):
                _note(job, job["reason"])
            else:
                job.pop("retry", None)
                if stage == "advise":
                    _block(job, reason + "，请提供人工评审意见", "advisor")
                elif timeout or (stage == "execute" and isinstance(exc, TemporaryFailure)):
                    _block(job, reason + "，请先核对已有成果及子进程", "interrupted")
                else:
                    _block(job, reason + "，请核对后重试")
        except AgentFailure as exc:
            job.pop("retry", None)
            if (isinstance(exc, HubUnavailable) and job.get("smart") and spec.get("hub", "auto") == "auto"
                    and job["provider"] == "agy" and job.get("route") in ("read", "plan", "review")
                    and not job.get("step_approval") and not job.get("hub_fallback")):
                job.update(state="queued", hub_fallback="codex", reason=str(exc) + "，本任务切换到 Codex 中枢")
                _note(job, job["reason"])
            else:
                _block(job, str(exc), "advisor" if stage == "advise" else "blocked")
        except Exception as exc:
            # CLI output may contain confidential data. Never mirror it in telemetry.
            job.pop("retry", None)
            _block(job, f"步骤未确认完成（{type(exc).__name__}），请检查 CLI、响应格式及执行环境",
                   "advisor" if stage == "advise" else "blocked")
        job.pop("step_approval", None)
        job.pop("prerequisites", None)
        with self.lock:
            if self.jobs[task_id]["pause"] and job["state"] == "queued":
                job["events"] = self.jobs[task_id]["events"] + job["events"][-1:]
                _block(job, "步骤结束，已暂停", "paused")
            job["pause"] = False
            self._save(job)
        if stage == "advise" and job["stage"] == "execute":
            self.store.record_dispatch("advisor", "hub", job["run_id"] + " · advised",
                                       kind="receipt", status="advised", task_id=task_id)
        if dispatched or stage == "verify":
            outcome = job["checks"].get("verdict") or job["state"]
            self.store.record_dispatch("executor", "hub", f"{job['run_id']} · {stage} · {outcome}",
                                       kind="receipt", status=job["state"], task_id=task_id,
                                       receipt_hash=job["checks"].get("hash"))
        return True

    def _start_notifications(self):
        def notifications():
            try:
                while not self.stop_event.is_set():
                    self.wake_event.wait()
                    self.wake_event.clear()
                    while self._notify_one():
                        pass
            except Exception as exc:
                self.failure = type(exc).__name__
                LOG.error("Owner notification worker stopped (%s)", self.failure)

        if self.owner:
            self.notifier = threading.Thread(target=notifications, name="tribody-owner", daemon=True)
            self.notifier.start()

    def _poll_sources(self):
        while not self.stop_event.is_set() and not self.failure:
            for kind, rule in self.sources.items():
                if self.stop_event.is_set() or self.failure:
                    return
                try:
                    result = sync_assigned(self, kind, rule)
                except (ValueError, OSError) as exc:
                    result = {"error": type(exc).__name__}
                with self.lock:
                    self.sync_status[kind] = {"at": utc_now(), **result}
            self.stop_event.wait(300)

    def start(self):
        if self.threads:
            raise RuntimeError("Workflow scheduler already started")
        if self.sources:
            self.poller = threading.Thread(target=self._poll_sources, name="tribody-sources", daemon=True)
            self.poller.start()
        for queue in self._queues():
            queue._start_notifications()

        def loop():
            try:
                while not self.stop_event.is_set() and not self.failure:
                    if self.legacy and self.legacy.failure:
                        self.failure = self.legacy.failure
                        break
                    if not self.run_one():
                        self.stop_event.wait(2)
            except Exception as exc:
                # Fail closed on persistence failures. Never replay a possibly executed step.
                self.failure = type(exc).__name__
                LOG.error("Workflow worker stopped (%s). Check queue storage and restart.", self.failure)
        self.threads = [threading.Thread(target=loop, name=f"tribody-workflows-{i}", daemon=True)
                        for i in range(self.workers)]
        self.thread = self.threads[0]
        for worker in self.threads:
            worker.start()

    def close(self):
        self.stop_event.set()
        self.wake_event.set()
        if self.notifier:
            self.notifier.join()
        if self.poller:
            self.poller.join()
        for worker in self.threads:
            worker.join()
        if self.legacy:
            self.legacy.close()
        self.guard.close()
