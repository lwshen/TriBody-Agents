"""Local prerequisites and evidence for owner-operated steps. No model-supplied commands."""
from __future__ import annotations

import hashlib
import json
import re
import socket
import subprocess
import time
from pathlib import Path


def execution_policy(job, link):
    policy = (link or {}).get("execution", {})
    if job["stage"] == "execute" and policy.get("step") == len(job["completed"]) + 1:
        return policy
    return {}


def evidence_receipt(job, project, policy, artifact):
    """Check the artifact now and again at dispatch. Do not forward its contents."""
    if not project or project["digest"] != job["profile"]:
        raise ValueError("项目配置已变化，请先恢复原配置")
    name = policy.get("evidence_file") or artifact
    if not isinstance(name, str) or not name.strip() or len(name) > 240 or Path(name).is_absolute():
        raise ValueError("请提供项目内已有的证据文件相对路径")
    root = Path(project["workspace"])
    path = root / name
    try:
        if (not path.resolve().is_relative_to(root) or not path.is_file() or path.is_symlink()
                or not 0 < path.stat().st_size <= 1024 * 1024):
            raise ValueError("证据文件须在项目内，非空且不超过 1 MB")
        content = path.read_bytes()
    except (OSError, RuntimeError) as exc:
        raise ValueError("无法读取证据文件，请核对相对路径") from exc
    receipt = dict(artifact=name, digest=hashlib.sha256(content).hexdigest(),
                   policy=hashlib.sha256(json.dumps(policy, sort_keys=True).encode()).hexdigest())
    modes = policy.get("required_modes")
    if not modes:
        return receipt
    try:
        data = json.loads(content.decode("utf-8"))
    except (UnicodeError, ValueError) as exc:
        raise ValueError("运行记录必须是有效 JSON") from exc
    if not isinstance(data, dict) or data.get("workflow_id") != job["task_id"]:
        raise ValueError("运行记录与当前工作流不匹配")
    runs = data.get("business_runs")
    if not isinstance(runs, list) or not runs:
        raise ValueError("还没有实际运行记录，请先完成业务操作")
    if data.get("source_run") != job["run_id"] or data.get("step") != len(job["completed"]) + 1:
        raise ValueError("运行记录来自其他步骤或轮次，请核对本次交接编号")
    ids = set()
    for mode in modes:
        candidates = [r for r in runs if isinstance(r, dict) and r.get("mode") == mode]
        if len(candidates) != 1:
            raise ValueError(f"需要一份独立的 {mode} 运行记录")
        run = candidates[0]
        if any(run.get(key) != value for key, value in policy.get("match", {}).items()):
            raise ValueError(f"{mode} 的运行环境或执行器与任务要求不匹配")
        for key in ("project_id", "run_id", "result"):
            if not isinstance(run.get(key), str) or not run[key].strip():
                raise ValueError(f"{mode} 缺少 {key}")
        ids.add(run["run_id"].strip())
    if len(ids) != len(modes):
        raise ValueError("各组必须使用不同的运行编号")
    return receipt


def _listening(port):
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _listener_in(port, cwd):
    # Refuse to take over an unrelated service, even on the expected port.
    result = subprocess.run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
                            capture_output=True, timeout=5, text=True)
    pids = set(result.stdout.split())
    if len(pids) != 1:
        return False
    result = subprocess.run(["lsof", "-a", "-p", pids.pop(), "-d", "cwd", "-Fn"],
                            capture_output=True, timeout=5, text=True)
    return "n" + str(cwd) in result.stdout.splitlines()


def ensure_frontend(frontend, log_path):
    """Opt-in local Vite adapter. Only the trusted runtime file selects the checkout."""
    checkout = Path(frontend["checkout"])
    commit, port = frontend["commit"], frontend["port"]
    if (not checkout.is_absolute() or not re.fullmatch("[0-9a-f]{40}", commit)
            or type(port) is not int or not 1024 <= port <= 65535):
        raise ValueError("前端工作目录、版本或端口配置无效")
    if not (checkout / ".git").exists():
        raise ValueError("前端工作目录已失效，请先恢复指定提交")
    checkout = checkout.resolve()
    cwd = (checkout / "app").resolve()
    binary = cwd / "node_modules/.bin/vite"
    if cwd.parent != checkout or not binary.is_file():
        raise ValueError("前端依赖未就绪，请按锁文件恢复依赖")
    git = ["git", "-C", str(checkout)]
    head = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
    clean = subprocess.run([*git, "diff", "--quiet", "HEAD", "--"], capture_output=True, timeout=10)
    if head.stdout.strip() != commit or clean.returncode:
        raise ValueError("前端提交或已跟踪文件有变化，已停止自动启动")
    for relative in frontend.get("required_files", []):
        path = (checkout / relative).resolve()
        if not path.is_relative_to(checkout) or not path.is_file() or not path.stat().st_size:
            raise ValueError(f"缺少前端构建产物，请先恢复 {relative}")
    host = frontend.get("host", "127.0.0.1")
    if (not isinstance(host, str) or not re.fullmatch(r"[A-Za-z0-9.-]+", host)
            or {item[4][0] for item in socket.getaddrinfo(host, port)} != {"127.0.0.1"}):
        raise ValueError("前端地址必须解析到本机回环地址")
    if not _listening(port):
        with log_path.open("ab") as log:
            proc = subprocess.Popen([str(binary), "dev", "--host", host, "--port", str(port),
                                     "--strictPort"], cwd=cwd, stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log, start_new_session=True)
        for _ in range(80):
            if proc.poll() is not None:
                raise ValueError("前端启动失败，请检查本机启动日志")
            if _listening(port):
                break
            time.sleep(0.25)
        else:
            proc.terminate()
            raise ValueError("前端启动超时，请检查本机启动日志")
    if not _listener_in(port, cwd):
        raise ValueError("端口对应的工作目录不匹配，已保留原进程")
    return f"前端 {commit[:9]} 已在本机端口 {port} 监听"
