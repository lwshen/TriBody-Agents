"""Read-only, fixed-command adapters for the signed-in local Jira and Lark CLIs."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

KINDS = ("jira", "feishu")
JIRA_KEY = r"[A-Z][A-Z0-9_]{0,39}-[1-9][0-9]{0,15}"
GUID = r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}"


def identifier(kind, reference):
    """Only extract an ID. Never use a submitted hostname as a network destination."""
    if kind not in KINDS or not isinstance(reference, str) or not 1 <= len(reference) <= 2000:
        raise ValueError("请选择 Jira 或飞书任务，并填写任务编号或链接")
    value = reference.strip()
    if value.startswith(("https://", "http://")):
        url = urlsplit(value)
        if kind == "jira" and "/browse/" in url.path:
            value = url.path.rstrip("/").rsplit("/", 1)[-1]
        elif kind == "feishu" and url.path.rstrip("/") == "/client/todo/task":
            keys = parse_qs(url.query).get("guid", [])
            value = keys[0] if len(keys) == 1 else ""
    if kind == "jira" and re.fullmatch(JIRA_KEY, value.upper()):
        return value.upper()
    if kind == "feishu" and re.fullmatch(GUID, value.lower()):
        return value.lower()
    raise ValueError("需要 Jira 工单号、飞书任务 GUID 或对应的任务链接")


def source_id(source):
    if not isinstance(source, dict) or set(source) != {"kind", "id"}:
        raise ValueError("Invalid task source")
    kind = source["kind"]
    return {"kind": kind, "id": identifier(kind, source["id"])}


def request_key(project, source):
    return "import-" + hashlib.sha256(json.dumps([project, source["kind"], source["id"]]).encode()).hexdigest()


def _read(kind, args):
    name = "jira" if kind == "jira" else "lark-cli"
    binary = shutil.which(name)
    if not binary:
        raise ValueError(f"找不到 {name}，请检查后台服务的 PATH")
    cmd = [binary, *args]
    # On macOS launchd has no interactive environment. Let just this CLI use
    # the user's existing .zshenv. No interpolated command or secret in argv.
    if kind == "jira" and sys.platform == "darwin" and not os.environ.get("JIRA_API_TOKEN"):
        cmd = ["/bin/zsh", "-c", 'exec "$@"', "jira-read", *cmd]
    try:
        proc = subprocess.run(cmd, cwd=Path.home(), stdin=subprocess.DEVNULL, capture_output=True,
                              text=True, encoding="utf-8", timeout=25)
        if proc.returncode:
            raise ValueError(f"{name} 读取失败，请检查登录、任务编号和读取权限")
        data = json.loads(proc.stdout)
    except (OSError, subprocess.SubprocessError, UnicodeError, json.JSONDecodeError):
        raise ValueError(f"{name} 未返回有效数据，请检查连接和登录状态") from None
    if kind == "feishu":
        if not isinstance(data, dict) or data.get("ok") is not True or data.get("identity") != "user":
            raise ValueError("飞书用户身份或响应无效")
        data = data.get("data")
    return data


def _description(value, depth=0):
    if isinstance(value, str):
        return value
    if not isinstance(value, dict) or depth > 16:
        return ""
    if value.get("type") == "text" and isinstance(value.get("text"), str):
        return value["text"]
    if value.get("type") == "hardBreak":
        return "\n"
    children = value.get("content", [])
    if not isinstance(children, list):
        return ""
    sep = "" if value.get("type") == "paragraph" else "\n"
    return sep.join(_description(child, depth + 1) for child in children)


def _item(kind, raw):
    if not isinstance(raw, dict):
        raise ValueError("外部任务响应无效")
    fields = raw.get("fields") if kind == "jira" else raw
    if not isinstance(fields, dict) or not isinstance(fields.get("summary"), str):
        raise ValueError("外部任务缺少标题")
    key = identifier(kind, raw.get("key" if kind == "jira" else "guid"))
    status = fields.get("status")
    category = status.get("statusCategory") if isinstance(status, dict) else None
    if kind == "jira":
        resolution = fields.get("resolution")
        if isinstance(resolution, dict):
            resolution = resolution.get("name") or resolution.get("id")
        done = bool(resolution) or (isinstance(category, dict) and category.get("key") == "done")
    else:
        done = fields.get("completed") is True or fields.get("completed_at") not in (None, "", "0", 0)
    return {"source": {"kind": kind, "id": key}, "title": fields["summary"].strip(),
            "brief": _description(fields.get("description")).strip(), "done": bool(done)}


def preview(kind, reference):
    key = identifier(kind, reference)
    if kind == "jira":
        raw = _read(kind, ["issue", "view", key, "--raw"])
    else:
        raw = _read(kind, ["task", "tasks", "get", "--task-guid", key, "--as", "user"])
        if isinstance(raw, dict):
            raw = raw.get("task", raw)
    item = _item(kind, raw)
    if item["source"]["id"] != key:
        raise ValueError("返回任务编号不匹配")
    if item["done"]:
        raise ValueError("外部任务已完成，未导入")
    return item


def assigned(kind):
    """Return a bounded selection for the picker, never comments, members or raw fields."""
    if kind == "jira":
        rows = _read(kind, ["issue", "list", "--jql", "assignee = currentUser() AND statusCategory != Done",
                            "--paginate", "50", "--raw"])
        if isinstance(rows, dict):
            rows = rows.get("issues")
    elif kind == "feishu":
        result = _read(kind, ["task", "+get-my-tasks", "--complete=false", "--page-limit", "1", "--as", "user"])
        rows = result.get("items") if isinstance(result, dict) else None
    else:
        raise ValueError("Unknown source")
    if not isinstance(rows, list):
        raise ValueError("待办列表格式无效")
    items = [_item(kind, row) for row in rows[:50]]
    return [{"source": item["source"], "title": item["title"]} for item in items if not item["done"]]


def read_rules(path, projects):
    """Opt in only through a trusted local file, never through a submitted task."""
    if not path.is_file():
        return {}
    rules = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rules, dict):
        raise ValueError("Expected a source map")
    for kind, rule in rules.items():
        if (kind not in KINDS or not isinstance(rule, dict) or set(rule) != {"project", "prefix", "mode"}
                or not isinstance(rule["project"], str) or rule["project"] not in projects
                or not isinstance(rule["prefix"], str) or not 3 <= len(rule["prefix"].strip()) <= 80
                or rule["mode"] not in ("plan", "run")):
            raise ValueError("Invalid workflow source scope")
    return rules


def sync_assigned(queue, kind, rule):
    """Poll only assigned open tasks with a configured marker. Deduplicate across restarts."""
    project, prefix = rule["project"], rule["prefix"]
    imported = skipped = 0
    for item in assigned(kind):
        if queue.stop_event.is_set() or queue.failure:
            break
        if not item["title"].startswith(prefix):
            continue
        key = request_key(project, item["source"])
        with queue.lock:
            if any(job.get("request_id") == key for q in queue._queues() for job in q.jobs.values()):
                continue
        try:
            fresh = preview(kind, item["source"]["id"])
            if not fresh["title"].startswith(prefix) or queue.stop_event.is_set():
                continue
            queue.submit(project, fresh["title"], fresh["brief"] or fresh["title"],
                         rule["mode"], key, source=fresh["source"])
            imported += 1
        except ValueError:
            skipped += 1
    return {"imported": imported, "skipped": skipped}
