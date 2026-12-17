"""Command-line interface for TriBody Agents."""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import time
import uuid
from pathlib import Path

from .collectors import collect_local_sessions_metadata
from .config import (
    DEFAULT_CONFIG, EXECUTOR_PROFILES, _configure_console_utf8, ensure_initialized,
    load_config, resolve_data_dir, update_config,
)
from .probe import probe_environment, recommend_executor_profile
from .quota_collectors import QuotaCollector, save_claude_snapshot
from .task_activity import ActivityObserver
from .telemetry import sources
from .executor import dispatch_to_executor
from .routing import evaluate_routing, reserve_advisor_gate
from .server import run_server
from .store import TriBodyStore
from .verify import create_receipt, verify_receipt
from .workflow_runner import load_projects


def _configure(args: argparse.Namespace) -> int:
    decision = recommend_executor_profile(args.codex_tier, args.gemini_tier, args.executor_profile)
    if decision["needs_choice"]:
        prompt = "Choose --executor-profile sol (save quota) or astra63 (contract, 3D and media checks)."
        print(json.dumps({"ok": False, **decision, "message": prompt}) if args.json else prompt)
        return 2

    profile = decision["executor_profile"]
    models = {role: settings["model"] for role, settings in DEFAULT_CONFIG["roles"].items()}
    models["executor"] = EXECUTOR_PROFILES[profile]["model"]
    patch = {
        "roles": {role: {"model": model} for role, model in models.items()},
        "routing": {"executor_profile": profile},
        "workflow_profile": {
            "subscriptions": {"codex": args.codex_tier, "gemini": args.gemini_tier},
            "interview_completed": True,
        },
    }
    if args.enable_antigravity:
        patch["collectors"] = {"antigravity": {"enabled": True}}
    try:
        update_config(resolve_data_dir(args.data_dir), patch, strict=True)
    except (OSError, ValueError):
        error = "Cannot read or update config.json. Check permissions and JSON format."
        print(json.dumps({"ok": False, "error": error}) if args.json else error)
        return 1

    tips = [
        "With the rules installed, give Gemini 4 Neon complex tasks in Antigravity for automatic TriBody routing.",
        "Ask Neo explicitly: Use TriBody multi-agent collaboration.",
        "Name the stage for Claude Opus review upfront or use --priority critical.",
    ]
    if args.json:
        print(json.dumps({"ok": True, **decision, "models": models, "tips": tips}))
    else:
        print(f"Configured {profile} · {models['executor']}")
        for index, tip in enumerate(tips, 1):
            print(f"{index}. {tip}")
    return 0


def workflow_request(args, port: int) -> int:
    """Use the local server as the sole writer, even for CLI submissions."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=35)
    try:
        action = "submit" if args.cmd == "task" else args.action
        if action in ("inbox", "import"):
            query = {"kind": args.source}
            if action == "import":
                query["reference"] = args.reference
            connection.request("POST", "/api/workflows/source", json.dumps(query).encode(),
                               {"Content-Type": "application/json", "X-TriBody-Workflow": "1"})
            response = connection.getresponse()
            data = json.loads(response.read())
            if response.status != 200 or action == "inbox" or args.mode == "preview":
                print(json.dumps(data, ensure_ascii=False, indent=2))
                return int(response.status != 200)
            if not args.project:
                raise ValueError("External submissions require --project")
            path = "/api/workflows"
            body = dict(project=args.project, title=data["title"], brief=data["brief"] or data["title"],
                        mode=args.mode, priority=args.priority, source=data["source"],
                        depends_on=args.depends_on, request_id=uuid.uuid4().hex)
        elif action == "submit":
            path = "/api/workflows"
            brief = (args.notes or args.title) if args.cmd == "task" else args.prompt_file.read_text(encoding="utf-8")
            body = dict(project=args.project, title=args.title, brief=brief,
                        mode=args.mode, priority=args.priority, depends_on=args.depends_on,
                        request_id=args.request_id or uuid.uuid4().hex)
            if getattr(args, "worktree_group", None) is not None:
                body["worktree_group"] = args.worktree_group
        elif action in ("pause", "resume"):
            path = "/api/workflows/control"
            body = dict(task_id=args.task_id, action=action, guidance=args.guidance, revision=args.revision)
        elif action == "report":
            path = "/api/workflows/control"
            body = dict(task_id=args.task_id, action="report", revision=args.revision, guidance=args.guidance,
                        outcome=args.outcome, artifact=args.artifact)
        elif action == "wait-owner":
            path = "/api/workflows/control"
            body = dict(task_id=args.task_id, action="claim-owner", run_id=args.run_id, revision=args.revision)
            deadline = time.monotonic() + args.timeout
        else:
            connection.request("GET", "/api/state")
            snapshot = json.loads(connection.getresponse().read())
            rows = [r for r in snapshot["tasks"] if r.get("workflow")
                    and (not args.task_id or r["task_id"] == args.task_id)]
            print(json.dumps(rows, ensure_ascii=False, indent=2))
            return int(bool(args.task_id and not rows))
        while True:
            connection.request("POST", path, json.dumps(body).encode(),
                               {"Content-Type": "application/json", "X-TriBody-Workflow": "1"})
            response = connection.getresponse()
            result = response.read().decode()
            if action != "wait-owner" or response.status != 202 or json.loads(result).get("ready"):
                print(result)
                return int(response.status != 202)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(result)
                return 2
            time.sleep(min(2, remaining))
    except (OSError, ValueError, KeyError, http.client.HTTPException) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1
    finally:
        connection.close()


def main(argv: list[str] | None = None) -> int:
    _configure_console_utf8()
    parser = argparse.ArgumentParser(
        prog="tribody",
        description="TriBody Agents: Three-body multi-agent orchestration cockpit & 3D orbital telemetry CLI.",
    )
    parser.add_argument("--data-dir", default=None, help="Workspace data directory (default: $TRIBODY_HOME or ./data)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    probe = sub.add_parser("probe", help="Check CLI availability and sign-in hints without writing")
    probe.add_argument("--json", action="store_true")
    configure = sub.add_parser("configure", help="Apply a subscription-based executor profile")
    configure.add_argument("--codex-tier", choices=("plus", "pro"), required=True)
    configure.add_argument("--gemini-tier", choices=("plus", "pro"), default="unknown")
    configure.add_argument("--executor-profile", choices=tuple(EXECUTOR_PROFILES))
    configure.add_argument("--enable-antigravity", action="store_true")
    configure.add_argument("--json", action="store_true")

    p_init = sub.add_parser("init", help="Initialize an empty TriBody workspace")
    p_init.set_defaults(cmd="init")

    p_serve = sub.add_parser("serve", help="Start the local Cockpit & 3D Orbital Web App server")
    p_serve.add_argument("--host", default=None)
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--demo", action="store_true", help="Start in synthetic Demo mode")
    p_serve.add_argument("--lan", action="store_true", help="Bind 0.0.0.0 for iPad / LAN supervision")
    p_serve.add_argument("--read-only-lan", action="store_true", help="Make non-localhost LAN viewers read-only")
    workflows = p_serve.add_argument_group("workflows")
    workflows.add_argument("--workflow-workers", type=int, choices=range(1, 9), default=2)
    workflows.add_argument("--workflow-projects", type=Path, help="Opt into real workflows with a trusted local project map")
    workflows.add_argument("--resume-workflows", type=Path, help="Attach existing jobs alongside the optional new submission queue")

    workflow = sub.add_parser("workflow", help="Submit or control a workflow on the local Cockpit")
    workflow.add_argument("--port", type=int)
    actions = workflow.add_subparsers(dest="action", required=True)
    inbox = actions.add_parser("inbox", help="List assigned open Jira or Feishu tasks")
    inbox.add_argument("source", choices=("jira", "feishu"))
    imported = actions.add_parser("import", help="Preview an issue or explicitly submit it")
    imported.add_argument("source", choices=("jira", "feishu"))
    imported.add_argument("reference")
    imported.add_argument("--project")
    imported.add_argument("--mode", default="preview", choices=("preview", "plan", "run"))
    imported.add_argument("--priority", default="normal", choices=("normal", "critical"))
    submit = actions.add_parser("submit")
    submit.add_argument("--project", required=True)
    submit.add_argument("--title", required=True)
    submit.add_argument("--prompt-file", required=True, type=Path)
    submit.add_argument("--mode", default="run", choices=("plan", "run"))
    submit.add_argument("--priority", default="normal", choices=("normal", "critical"))
    submit.add_argument("--request-id", help="Stable idempotency key for retries")
    submit.add_argument("--worktree-group", help="Shared checkout group across distinct repositories")
    actions.add_parser("status").add_argument("task_id", nargs="?")
    for action in ("pause", "resume"):
        command = actions.add_parser(action)
        command.add_argument("task_id")
        command.add_argument("--guidance", default="")
        command.add_argument("--revision", help="Receipt version returned by wait-owner")
    wait = actions.add_parser("wait-owner", help="Receive a local owner-only approval once, for this exact run")
    wait.add_argument("task_id")
    wait.add_argument("--run-id", required=True)
    wait.add_argument("--revision", help="Match this exact owner wake, including after cancellation and resubmission")
    wait.add_argument("--timeout", type=int, default=900, help="Seconds to await approval, 0 to check once")
    report = actions.add_parser("report", help="Report missing prerequisites or submit an existing result for review")
    report.add_argument("task_id")
    report.add_argument("--revision", required=True)
    report.add_argument("--outcome", required=True,
                        choices=("prepare", "environment", "permission", "check_permission", "cancel_check",
                                 "login", "pending", "ready"))
    report.add_argument("--guidance", default="")
    report.add_argument("--artifact", help="Relative evidence path in the registered workspace")

    p_status = sub.add_parser("status", help="Evaluate dynamic routing recommendation and gate budget")
    p_status.add_argument("--lang", choices=("en", "zh"), default="zh")
    p_status.add_argument("--priority", choices=("normal", "critical"), default="normal", help="Set critical for important projects that must consult Advisor")
    p_status.add_argument("--project", default=None, help="Project name to match against routing.must_consult_projects")
    p_status.add_argument("--hook", action="store_true", help="Output SessionStart hook JSON")
    p_status.add_argument("--json", action="store_true", help="Output structured JSON")

    p_quota = sub.add_parser("quota", help="Update observed quota telemetry for a role")
    p_quota.add_argument("role", choices=("hub", "executor", "advisor"))
    p_quota.add_argument("--remaining", type=float, required=True, help="Remaining quota percentage (0-100)")
    p_quota.add_argument("--burn", type=float, default=None, help="Estimated burn rate (pct/hour)")
    p_quota.add_argument("--window", default="5h window")
    p_quota.add_argument("--resets-at", default=None, help="ISO-8601 reset timestamp (optional)")
    p_quota.add_argument("--source", default="cli")

    p_task = sub.add_parser("task", help="Create or update tasks")
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)
    pt_new = task_sub.add_parser("create")
    pt_new.add_argument("title")
    pt_new.add_argument("--owner", choices=("hub", "executor", "advisor"), default="hub")
    pt_new.add_argument("--project")
    pt_new.add_argument("--mode", choices=("manual", "plan", "run"),
                        help="Defaults to run with workflow-projects.json, otherwise manual")
    pt_new.add_argument("--priority", default="normal", choices=("normal", "critical"))
    pt_new.add_argument("--request-id", help="Stable workflow idempotency key for retries")
    pt_new.add_argument("--port", type=int, help="Local workflow service port")
    pt_new.add_argument("--track", default="track2")
    pt_new.add_argument("--stage", choices=("intake", "plan", "execute", "review", "done"), default="execute")
    pt_new.add_argument("--progress", type=int, default=None)
    pt_new.add_argument("--notes", default="")
    for command in (imported, submit, pt_new):
        command.add_argument("--depends-on", action="append", default=[], metavar="WF-ID",
                             help="Wait for this verified workflow (repeat for multiple dependencies)")
    pt_upd = task_sub.add_parser("update")
    pt_upd.add_argument("task_id")
    pt_upd.add_argument("--status", choices=("in_progress", "review", "done", "blocked"), default=None)
    pt_upd.add_argument("--stage", choices=("intake", "plan", "execute", "review", "done"), default=None)
    pt_upd.add_argument("--progress", type=int, default=None)
    pt_upd.add_argument("--owner", choices=("hub", "executor", "advisor"), default=None)
    pt_upd.add_argument("--notes", default=None)

    p_disp = sub.add_parser("dispatch", help="Log a directed handoff or dispatch a real Executor command")
    p_disp.add_argument("--from", dest="source", choices=("hub", "executor", "advisor"), default="hub")
    p_disp.add_argument("--to", dest="target", choices=("hub", "executor", "advisor"), default="executor")
    p_disp.add_argument("--kind", choices=("dispatch", "receipt", "consult"), default="dispatch")
    p_disp.add_argument("--status", default="active")
    p_disp.add_argument("--task-id", default=None)
    p_disp.add_argument("--exec", dest="exec_name", default=None, help="Executor template name (e.g. codex). Dry-run unless --run is set.")
    p_disp.add_argument("--run", action="store_true", help="Actually spawn the configured executor (otherwise prints dry-run command)")
    p_disp.add_argument("--wait", action="store_true", help="Wait for executor completion and collect logs/receipt")
    p_disp.add_argument("--timeout", type=int, default=None, help="Execution timeout in seconds")
    p_disp.add_argument("--workspace", default=".", help="Working directory for --exec")
    p_disp.add_argument("--prompt-file", default=None, help="Read task brief from file instead of positional summary")
    p_disp.add_argument("--verify-cmd", action="append", default=[], help="Allowlisted verification command to run after --exec --run --wait")
    p_disp.add_argument("summary", nargs="?", default="")

    p_col = sub.add_parser("collect", help="Opt-in metadata-only local session collector (no transcript reads)")
    p_col.add_argument("--once", action="store_true", help="Run one metadata scan and exit")
    p_col.add_argument("--watch", action="store_true", help="Continuously poll session metadata")
    p_col.add_argument("--interval", type=float, default=10.0, help="Polling interval in seconds for --watch")
    p_col.add_argument("--enable", action="store_true", help="Explicitly opt in for this invocation even if disabled in config.json")
    p_col.add_argument("--sessions-dir", default=None, help="Override sessions directory (default: $CODEX_HOME/sessions or ~/.codex/sessions)")

    sub.add_parser("collect-quotas", help="Refresh opted-in provider quota sources once (no inference)")
    sub.add_parser("capture-claude-quota", help="Read Claude statusline stdin and save quota fields only")

    activity = sub.add_parser("activity", help="Observe explicitly linked agent activity (read-only)")
    activity_sub = activity.add_subparsers(dest="activity_cmd", required=True)
    bind = activity_sub.add_parser("bind", help="Link an existing task to a Paseo agent")
    bind.add_argument("--task-id", required=True)
    bind.add_argument("--agent-id", required=True)
    activity_sub.add_parser("collect", help="Refresh linked agents once")

    p_sess = sub.add_parser("session", help="Register or update an active session satellite")
    p_sess.add_argument("session_id")
    p_sess.add_argument("--role", choices=("hub", "executor", "advisor"), required=True)
    p_sess.add_argument("--label", required=True)
    p_sess.add_argument("--status", choices=("running", "idle", "done"), default="running")
    p_sess.add_argument("--task-id", default=None)

    p_gate = sub.add_parser("gate", help="Reserve a scarce Advisor gate slot")
    p_gate.add_argument("--event-id", required=True)
    p_gate.add_argument("--gate", required=True)
    p_gate.add_argument("--reason", default="")
    p_gate.add_argument("--override", action="store_true", help="Critical-project override (bypasses auto-saver cap, still recorded in 5h ledger)")

    p_ver = sub.add_parser("verify", help="Create or verify deterministic SHA-256 receipts")
    ver_sub = p_ver.add_subparsers(dest="ver_cmd", required=True)
    pv_mk = ver_sub.add_parser("create")
    pv_mk.add_argument("--workspace", required=True)
    pv_mk.add_argument("--task-id", required=True)
    pv_mk.add_argument("--out", required=True)
    pv_mk.add_argument("--command", action="append", default=[])
    pv_mk.add_argument("--summary", default="")
    pv_ck = ver_sub.add_parser("check")
    pv_ck.add_argument("receipt_path")

    args = parser.parse_args(argv)
    if args.cmd == "probe":
        result = probe_environment()
        if args.json:
            print(json.dumps(result))
        else:
            for name in ("gemini", "codex"):
                print(name, " ".join(f"{key}={value}" for key, value in result[name].items()))
            print("Ask the user for Gemini and Codex tiers (Plus or Pro).")
        return 0
    if args.cmd == "configure":
        return _configure(args)

    data_dir = resolve_data_dir(args.data_dir)

    if args.cmd == "init":
        cfg_path = ensure_initialized(data_dir)
        (data_dir / "inbox").mkdir(parents=True, exist_ok=True)
        print(json.dumps({"ok": True, "data_dir": str(data_dir), "config": str(cfg_path)}, ensure_ascii=False))
        return 0

    store = TriBodyStore(data_dir)

    if args.cmd == "workflow":
        return workflow_request(args, args.port or int(store.get_config()["server"]["port"]))

    if args.cmd == "activity":
        observer = ActivityObserver(store)
        try:
            result = observer.bind(args.task_id, args.agent_id) if args.activity_cmd == "bind" else observer.collect()
        except ValueError:
            print(json.dumps({"ok":False, "error":"Invalid task or agent identifier"}))
            return 1
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "collect-quotas":
        print(json.dumps(QuotaCollector(store).collect(), ensure_ascii=False, indent=2))
        return 0
    if args.cmd == "capture-claude-quota":
        try:
            if sources(store.get_config())['advisor'] == 'claude_code':
                save_claude_snapshot(data_dir, json.load(sys.stdin))
        except (ValueError, OSError, TypeError, AttributeError):
            pass
        return 0

    if args.cmd == "serve":
        cfg = load_config(data_dir)
        host = "0.0.0.0" if args.lan else (args.host or cfg["server"]["host"])
        port = args.port or int(cfg["server"]["port"])
        run_server(
            host=host,
            port=port,
            data_dir=data_dir,
            demo_mode=args.demo,
            read_only_lan=args.read_only_lan,
            workflow_projects=args.workflow_projects,
            resume_workflows=args.resume_workflows,
            workflow_workers=args.workflow_workers,
        )
        return 0

    if args.cmd == "status":
        routing = evaluate_routing(
            store.get_quotas(),
            store.get_gates(limit=100),
            store.get_config(),
            priority=args.priority,
            project=args.project,
        )
        if args.json:
            print(json.dumps(routing, indent=2, ensure_ascii=False))
        elif args.hook:
            msg = routing["summary_zh"] if args.lang == "zh" else routing["summary_en"]
            print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}, ensure_ascii=False))
        else:
            print(routing["summary_zh"] if args.lang == "zh" else routing["summary_en"])
        return 0

    if args.cmd == "quota":
        out = store.set_quota(
            role=args.role,
            remaining_pct=args.remaining,
            burn_rate_pct_per_h=args.burn,
            window_label=args.window,
            resets_at=args.resets_at,
            source=args.source,
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "task":
        if args.task_cmd == "create":
            profiles = data_dir / "workflow-projects.json"
            args.mode = args.mode or ("run" if profiles.is_file() else "manual")
            if args.mode == "manual" and args.depends_on:
                parser.error("--depends-on requires a workflow")
            if args.mode != "manual":
                if args.project is None:
                    try:
                        projects = load_projects(profiles)
                    except (OSError, ValueError, TypeError) as exc:
                        parser.error(f"Cannot determine workflow project: {exc}")
                    if len(projects) != 1:
                        parser.error("Choose a registered project with --project")
                    args.project = next(iter(projects))
                return workflow_request(args, args.port or int(store.get_config()["server"]["port"]))
            out = store.create_task(
                title=args.title,
                owner=args.owner,
                project=args.project or "default",
                track=args.track,
                stage=args.stage,
                progress=args.progress,
                notes=args.notes,
            )
        else:
            out = store.update_task(
                args.task_id,
                status=args.status,
                stage=args.stage,
                progress=args.progress,
                owner=args.owner,
                notes=args.notes,
            )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "dispatch":
        prompt_text = Path(args.prompt_file).read_text(encoding="utf-8") if args.prompt_file else args.summary
        if args.exec_name:
            out = dispatch_to_executor(
                store=store,
                executor_name=args.exec_name,
                prompt=prompt_text,
                workspace=Path(args.workspace),
                execute=args.run,
                wait=bool(args.wait or args.verify_cmd),
                timeout=args.timeout,
                task_id=args.task_id,
                verify_commands=args.verify_cmd or None,
            )
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0 if out.get("ok") else 1
        out = store.record_dispatch(
            source=args.source,
            target=args.target,
            summary=prompt_text,
            kind=args.kind,
            status=args.status,
            task_id=args.task_id,
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "collect":
        sdir = Path(args.sessions_dir) if args.sessions_dir else None
        enabled_ov = True if args.enable else None
        if args.watch:
            try:
                while True:
                    res = collect_local_sessions_metadata(store, enabled_override=enabled_ov, sessions_dir=sdir)
                    print(json.dumps(res, ensure_ascii=False), flush=True)
                    time.sleep(max(2.0, args.interval))
            except KeyboardInterrupt:
                return 0
        res = collect_local_sessions_metadata(store, enabled_override=enabled_ov, sessions_dir=sdir)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "session":
        out = store.upsert_session(
            session_id=args.session_id,
            role=args.role,
            label=args.label,
            status=args.status,
            task_id=args.task_id,
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "gate":
        out = reserve_advisor_gate(
            store,
            event_id=args.event_id,
            gate=args.gate,
            reason=args.reason,
            override=args.override,
        )
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if out.get("allowed") else 2

    if args.cmd == "verify":
        if args.ver_cmd == "create":
            out = create_receipt(
                workspace=Path(args.workspace),
                task_id=args.task_id,
                commands=args.command,
                summary=args.summary,
                output_path=Path(args.out),
            )
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        out = verify_receipt(Path(args.receipt_path))
        print(json.dumps(out, indent=2, ensure_ascii=False))
        return 0 if out.get("verdict") == "PASS" else 1

    return 1


if __name__ == "__main__":
    sys.exit(main())
