"""Zero-dependency HTTP server for the TriBody Web App, 3D Orbital HUD, and LAN supervision."""

from __future__ import annotations

import json
import mimetypes
import socket
import threading
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from .antigravity import AntigravityMonitor
from .collectors import InboxCollector, collect_local_sessions_metadata
from .config import _configure_console_utf8, load_config, repo_root, resolve_data_dir, update_config
from .demo import build_demo_snapshot, build_demo_tokens
from .orbit import project_orbit
from .routing import evaluate_routing, reserve_advisor_gate
from .quota_collectors import QuotaCollector
from .task_activity import ActivityObserver
from .telemetry import health, settings_patch
from .store import TriBodyStore, utc_now
from .workflows import Workflows
from .workflow_sources import assigned, preview


def discover_lan_ips() -> list[str]:
    """Return non-loopback IPv4 LAN addresses using Python stdlib only."""
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 80))
            ip = s.getsockname()[0]
            if ip and not ip.startswith(("127.", "169.254.")):
                ips.append(ip)
    except OSError:
        pass
    resolved_ips: list[str] = []

    def resolve_hostname() -> None:
        try:
            host = socket.gethostname()
            for info in socket.getaddrinfo(host, None, socket.AF_INET):
                ip = info[4][0]
                if ip and not ip.startswith(("127.", "169.254.")) and ip not in resolved_ips:
                    resolved_ips.append(ip)
        except OSError:
            pass

    # Hostname/mDNS resolution can hang offline; never hold up the HTTP response.
    resolver = threading.Thread(target=resolve_hostname, daemon=True)
    resolver.start()
    resolver.join(timeout=0.5)
    if not resolver.is_alive():
        ips.extend(ip for ip in resolved_ips if ip not in ips)
    # A late resolver only touches its private list, not the returned snapshot.
    return ips


class TriBodyApp:
    """Shared application state for the HTTP server."""

    def __init__(
        self,
        data_dir: Path,
        demo_mode: bool = False,
        listen_host: str = "127.0.0.1",
        listen_port: int = 8765,
        read_only_lan: bool = False,
        workflow_projects: Path | None = None,
        resume_workflows: Path | None = None,
        workflow_workers: int = 2,
    ) -> None:
        self.data_dir = data_dir
        self.store = TriBodyStore(data_dir)
        self.inbox = InboxCollector(self.store)
        self.quota_collector = QuotaCollector(self.store)
        self.activity_observer = ActivityObserver(self.store)
        self.web_dir = repo_root() / "web"
        self.assets_dir = repo_root() / "assets"
        self.demo_mode = demo_mode
        self.listen_host = listen_host
        self.listen_port = listen_port
        self.read_only_lan = read_only_lan
        if (workflow_projects or resume_workflows) and (demo_mode or (listen_host not in ("localhost", "127.0.0.1", "::1") and not read_only_lan)):
            raise ValueError("Workflows require live mode and loopback or read-only LAN")
        self.workflows = None
        if workflow_projects:
            self.workflows = Workflows(self.store, workflow_projects, port=listen_port, workers=workflow_workers)
            if resume_workflows:
                try:
                    self.workflows.attach(resume_workflows)
                except Exception:
                    self.workflows.close()
                    raise
        elif resume_workflows:
            self.workflows = Workflows(self.store, resume_workflows / "projects.json",
                                       resume_from=resume_workflows, port=listen_port, workers=workflow_workers)

        self.monitor = AntigravityMonitor(data_dir)
        self._settings_lock = threading.Lock()

    def configure(self, *, patch: dict | None = None, demo: bool | None = None) -> dict:
        with self._settings_lock:
            if demo is not None:
                self.demo_mode = demo
            config = update_config(self.data_dir, patch) if patch else self.store.get_config()
            self.monitor.configure(config, self.demo_mode)
            self.quota_collector.configure(config, self.demo_mode)
            self.activity_observer.configure(config, self.demo_mode)
            return config

    def close(self) -> None:
        self.activity_observer.stop()
        self.quota_collector.stop()
        self.monitor.configure({}, demo=True)

    def snapshot(self, force_demo: bool | None = None, lang: str | None = None, *, local=False) -> dict[str, Any]:
        use_demo = self.demo_mode if force_demo is None else force_demo
        config = self.store.get_config()
        if use_demo:
            snap = build_demo_snapshot(config, lang=lang)
        else:
            self.inbox.poll()
            claude_status = self.quota_collector.refresh_claude() if not self.demo_mode else 'disabled'
            collect_local_sessions_metadata(self.store)
            quotas, agy = self.store.quota_snapshot(config)
            auto_sessions = self.monitor.sessions(agy) if not self.demo_mode else []
            if self.demo_mode and agy["enabled"]:
                agy["activity_status"] = "off"
            gates = self.store.get_gates(limit=100)
            routing = evaluate_routing(quotas, gates, config)
            snap = {
                "is_demo": False,
                "server_time": utc_now(),
                "config": config,
                "quotas": quotas,
                "routing": routing,
                "tasks": self.store.get_tasks(),
                "task_activity": self.activity_observer.snapshots(),
                "decisions": self.store.get_decisions(),
                "sessions": self.store.get_sessions() + auto_sessions,
                "antigravity": agy,
                "dispatches": self.store.get_dispatches(limit=24),
                "gates": list(reversed(gates[-20:])),
            }
            snap["telemetry"] = health(self.store, config, quotas, agy, claude_status, snap["task_activity"])
            if not local:
                snap["task_activity"] = {
                    key: {field: value.get(field) for field in ("runtime_status", "available", "stale", "enabled")}
                    for key, value in snap["task_activity"].items()
                }
            if self.workflows:
                rows = self.workflows.snapshot(local)
                originals = {t["task_id"]: t for t in snap["tasks"]}
                for row in rows:
                    linked = row["workflow"].get("linked_task")
                    if linked in originals and originals[linked]["project"] == row["project"]:
                        original = originals.pop(linked)
                        row.update(title=original["title"], track=original["track"])
                snap["tasks"] = rows + list(originals.values())
                if local:
                    snap["workflow_workers"] = self.workflows.workers
                    snap["workflow_sources"] = {kind: dict(rule, **self.workflows.sync_status.get(kind, {}))
                                                for kind, rule in self.workflows.sources.items()}
                    snap["workflow_controls"] = not self.workflows.failure
                    snap["workflow_legacy"] = self.workflows.legacy is not None
                    snap["smart_projects"] = [name for name, spec in self.workflows.projects.items()
                                              if spec.get("smart_routing") and not self.workflows.resume_only]
                    snap["workflow_projects"] = [] if self.workflows.resume_only else list(self.workflows.projects)
                    snap["worktree_projects"] = [name for name in snap["workflow_projects"]
                                                 if "worktree" in self.workflows.projects[name]]
        snap["orbit"] = project_orbit(snap)
        return snap

    def remote_info(self) -> dict[str, Any]:
        lan_enabled = self.listen_host in ("0.0.0.0", "::", "")
        ips = discover_lan_ips()
        urls = [f"http://{ip}:{self.listen_port}" for ip in ips] if lan_enabled else []
        orbit_urls = [f"http://{ip}:{self.listen_port}/orbit" for ip in ips] if lan_enabled else []
        return {
            "lan_enabled": lan_enabled,
            "read_only_lan": self.read_only_lan,
            "host": self.listen_host,
            "port": self.listen_port,
            "local_url": f"http://127.0.0.1:{self.listen_port}",
            "lan_ips": ips,
            "urls": urls,
            "orbit_urls": orbit_urls,
        }

    def tokens(self, days: int = 7, force_demo: bool | None = None) -> dict[str, Any]:
        days = max(1, min(90, int(days)))
        use_demo = self.demo_mode if force_demo is None else force_demo
        if use_demo:
            return build_demo_tokens(days)
        return self.store.get_tokens(days)


def make_handler(app: TriBodyApp) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:
            return

        def _is_loopback(self) -> bool:
            ip = (self.client_address[0] or "").strip()
            return ip in ("127.0.0.1", "::1", "::ffff:127.0.0.1")

        def _local_settings(self) -> bool:
            if not self._is_loopback():
                return False
            host = self.headers.get("Host", "").lower()
            port = self.server.server_address[1]
            allowed = {f"{name}:{port}" for name in ("localhost", "127.0.0.1", "[::1]")}
            if port == 80:
                allowed.update({"localhost", "127.0.0.1", "[::1]"})
            return host in allowed and self.headers.get("Origin", "http://" + host) == "http://" + host

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_file(self, path: Path) -> None:
            if not path.exists() or not path.is_file():
                self._send_json({"error": "not_found"}, HTTPStatus.NOT_FOUND)
                return
            mime, _ = mimetypes.guess_type(str(path))
            if path.suffix == ".svg":
                mime = "image/svg+xml"
            elif path.suffix == ".webmanifest":
                mime = "application/manifest+json; charset=utf-8"
            elif path.suffix == ".js":
                mime = "application/javascript; charset=utf-8"
            elif path.suffix == ".css":
                mime = "text/css; charset=utf-8"
            elif path.suffix == ".html":
                mime = "text/html; charset=utf-8"
            data = path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", mime or "application/octet-stream")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0 or length > 1_048_576:
                return {}
            raw = self.rfile.read(length)
            try:
                parsed = json.loads(raw.decode("utf-8"))
                return parsed if isinstance(parsed, dict) else {}
            except ValueError:
                return {}

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)
            demo_q = qs.get("demo", [None])[0]
            lang_q = qs.get("lang", [None])[0]
            force_demo = True if demo_q == "1" else (False if demo_q == "0" else None)

            if path == "/api/health":
                self._send_json({
                    "ok": True,
                    "demo_mode": app.demo_mode,
                    "workflow_status": ("disabled" if not app.workflows else
                                        "stopped" if app.workflows.failure else "enabled"),
                    "read_only_client": app.read_only_lan and not self._is_loopback(),
                    "server_time": utc_now(),
                })
                return
            if path == "/api/state":
                snap = app.snapshot(force_demo=force_demo, lang=lang_q, local=self._local_settings())
                snap["read_only_client"] = app.read_only_lan and not self._is_loopback()
                snap["can_configure_antigravity"] = self._local_settings() and not (app.demo_mode or snap["is_demo"])
                self._send_json(snap)
                return
            if path == "/api/orbit":
                self._send_json(app.snapshot(force_demo=force_demo, lang=lang_q)["orbit"])
                return
            if path == "/api/remote-info":
                self._send_json(app.remote_info())
                return
            if path == "/api/tokens":
                days = int(qs.get("days", ["7"])[0] or 7)
                self._send_json(app.tokens(days=days, force_demo=force_demo))
                return
            if path == "/api/config":
                self._send_json(load_config(app.data_dir))
                return
            if path == "/icon-512.png":
                self._send_file(app.assets_dir / "tribody-icon.png")
                return

            routes = {
                "/": "index.html",
                "/index.html": "index.html",
                "/orbit": "orbit.html",
                "/embed/orbit": "orbit.html",
                "/widget": "widget.html",
                "/manifest.webmanifest": "manifest.webmanifest",
                "/favicon.svg": "favicon.svg",
                "/favicon.ico": "favicon.svg",
            }
            if path in routes:
                self._send_file(app.web_dir / routes[path])
                return

            candidate = (app.web_dir / path.lstrip("/")).resolve()
            if candidate.is_relative_to(app.web_dir.resolve()) and candidate.is_file():
                self._send_file(candidate)
                return

            self._send_json({"error": "not_found", "path": path}, HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            # Optional read-only LAN supervision guard: remote devices (e.g., iPad) can monitor freely
            if app.read_only_lan and not self._is_loopback():
                self._send_json(
                    {"ok": False, "error": "read_only_lan_supervision"},
                    HTTPStatus.FORBIDDEN,
                )
                return

            body = self._read_json_body()
            try:
                if path in ("/api/workflows", "/api/workflows/control", "/api/workflows/source"):
                    if (not app.workflows or app.demo_mode or not self._local_settings()
                            or self.headers.get_content_type() != "application/json"
                            or self.headers.get("X-TriBody-Workflow") != "1"):
                        self._send_json({"error": "workflow_access_denied"}, HTTPStatus.FORBIDDEN)
                        return
                    if path != "/api/workflows/control":
                        if app.workflows.resume_only:
                            self._send_json({"error": "resume_only"}, HTTPStatus.FORBIDDEN)
                            return
                        if path == "/api/workflows/source":
                            if set(body) == {"kind"}:
                                data = {"items": assigned(body["kind"])}
                            elif set(body) == {"kind", "reference"}:
                                data = preview(body["kind"], body["reference"])
                            else:
                                raise ValueError("Invalid source query")
                            self._send_json(data, HTTPStatus.OK)
                            return
                        if set(body) - {"priority", "depends_on", "source", "worktree_group"} != {"project", "title", "brief", "mode", "request_id"}:
                            raise ValueError("Invalid submission fields")
                        task_id = app.workflows.submit(**body)
                    else:
                        task_id = body.get("task_id")
                        if body.get("action") == "claim-owner":
                            result = app.workflows.claim_owner(task_id, body.get("run_id"), body.get("revision"))
                            self._send_json(result, HTTPStatus.ACCEPTED)
                            return
                        app.workflows.control(task_id, body.get("action"), body.get("guidance", ""),
                                              revision=body.get("revision"), response=body.get("response"),
                                              request=body.get("request"), outcome=body.get("outcome"),
                                              artifact=body.get("artifact"))
                    self._send_json({"ok": True, "task_id": task_id}, HTTPStatus.ACCEPTED)
                    return
                if path == "/api/demo/toggle":
                    if app.workflows:
                        self._send_json({"error": "use_demo_preview_only"}, HTTPStatus.CONFLICT)
                        return
                    app.configure(demo=bool(body.get("enabled", not app.demo_mode)))
                    self._send_json({"ok": True, "demo_mode": app.demo_mode})
                    return
                if path == "/api/collectors":
                    if (not self._local_settings() or app.demo_mode
                            or self.headers.get("X-TriBody-Local") != "1"
                            or self.headers.get_content_type() != "application/json"):
                        self._send_json({"ok": False, "error": "local_live_only"}, HTTPStatus.FORBIDDEN)
                        return
                    app.configure(patch=settings_patch(body))
                    self._send_json({"ok": True})
                    return
                if path == "/api/antigravity":
                    if (not self._local_settings() or self.headers.get("X-TriBody-Local") != "1"
                            or app.demo_mode):
                        self._send_json({"ok": False, "error": "local_live_only"}, HTTPStatus.FORBIDDEN)
                        return
                    if type(body.get("enabled")) is not bool:
                        raise ValueError("enabled must be a boolean")
                    app.configure(patch={"collectors": {"antigravity": {"enabled": body["enabled"]}}})
                    self._send_json({"ok": True, "enabled": body["enabled"]})
                    return
                if path == "/api/config":
                    # Generic config writes cannot opt a host into local AG data access.
                    if "collectors" in body:
                        if not isinstance(body["collectors"], dict):
                            raise ValueError("collectors must be an object")
                        body.pop("collectors")
                    self._send_json({"ok": True, "config": app.configure(patch=body)})
                    return
                if path == "/api/quotas":
                    updated = app.store.set_quota(
                        role=str(body.get("role", "")),
                        remaining_pct=body.get("remaining_pct"),
                        burn_rate_pct_per_h=body.get("burn_rate_pct_per_h"),
                        window_label=str(body.get("window_label", "5h window")),
                        source=str(body.get("source", "api")),
                        eta_minutes=body.get("eta_minutes"),
                        resets_at=body.get("resets_at"),
                    )
                    self._send_json({"ok": True, "quota": updated})
                    return
                if path == "/api/tasks":
                    task = app.store.create_task(
                        title=str(body.get("title", "")),
                        owner=str(body.get("owner", "hub")),
                        project=str(body.get("project", "default")),
                        notes=str(body.get("notes", "")),
                        track=str(body.get("track", "track2")),
                        status=str(body.get("status", "in_progress")),
                        stage=body.get("stage"),
                        progress=body.get("progress"),
                    )
                    self._send_json({"ok": True, "task": task}, HTTPStatus.CREATED)
                    return
                if path == "/api/tasks/update":
                    task = app.store.update_task(
                        str(body.get("task_id", "")),
                        status=body.get("status"),
                        owner=body.get("owner"),
                        stage=body.get("stage"),
                        progress=body.get("progress"),
                        notes=body.get("notes"),
                        rework_count=body.get("rework_count"),
                        receipt_verified=body.get("receipt_verified"),
                    )
                    self._send_json({"ok": True, "task": task})
                    return
                if path == "/api/decisions":
                    dec = app.store.create_decision(
                        question=str(body.get("question", "")),
                        options=list(body.get("options", [])),
                        task_id=body.get("task_id"),
                        recommended=body.get("recommended"),
                    )
                    self._send_json({"ok": True, "decision": dec}, HTTPStatus.CREATED)
                    return
                if path == "/api/decisions/resolve":
                    dec = app.store.resolve_decision(
                        str(body.get("decision_id", "")),
                        str(body.get("chosen", "")),
                    )
                    self._send_json({"ok": True, "decision": dec})
                    return
                if path == "/api/sessions":
                    sess = app.store.upsert_session(
                        session_id=str(body.get("session_id", "")),
                        role=str(body.get("role", "executor")),
                        label=str(body.get("label", "")),
                        status=str(body.get("status", "running")),
                        task_id=body.get("task_id"),
                    )
                    self._send_json({"ok": True, "session": sess})
                    return
                if path == "/api/dispatches":
                    ev = app.store.record_dispatch(
                        source=str(body.get("source", "hub")),
                        target=str(body.get("target", "executor")),
                        summary=str(body.get("summary", "")),
                        kind=str(body.get("kind", "dispatch")),
                        status=str(body.get("status", "active")),
                        task_id=body.get("task_id"),
                        receipt_hash=body.get("receipt_hash"),
                    )
                    self._send_json({"ok": True, "event": ev}, HTTPStatus.CREATED)
                    return
                if path == "/api/gates/reserve":
                    res = reserve_advisor_gate(
                        app.store,
                        event_id=str(body.get("event_id", "")),
                        gate=str(body.get("gate", "")),
                        reason=str(body.get("reason", "")),
                        override=bool(body.get("override", False)),
                    )
                    status = HTTPStatus.OK if res.get("allowed") else HTTPStatus.CONFLICT
                    self._send_json(res, status)
                    return
                if path == "/api/tokens":
                    row = app.store.record_token_day(
                        date_str=str(body.get("date", "")),
                        hub=int(body.get("hub", 0)),
                        executor=int(body.get("executor", 0)),
                        advisor=int(body.get("advisor", 0)),
                    )
                    self._send_json({"ok": True, "row": row})
                    return
            except (ValueError, KeyError) as exc:
                self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return

            self._send_json({"error": "not_found", "path": path}, HTTPStatus.NOT_FOUND)

    return Handler


def run_server(
    host: str = "127.0.0.1",
    port: int = 8765,
    data_dir: Path | None = None,
    demo_mode: bool = False,
    read_only_lan: bool = False,
    workflow_projects: Path | None = None,
    resume_workflows: Path | None = None,
    workflow_workers: int = 2,
) -> None:
    _configure_console_utf8()
    resolved = resolve_data_dir(data_dir)
    app = TriBodyApp(
        resolved,
        demo_mode=demo_mode,
        listen_host=host,
        listen_port=port,
        read_only_lan=read_only_lan,
        workflow_projects=workflow_projects,
        resume_workflows=resume_workflows,
        workflow_workers=workflow_workers,
    )
    server = ThreadingHTTPServer((host, port), make_handler(app))
    if app.workflows:
        app.workflows.start()
    mode_tag = "DEMO" if demo_mode else "LIVE"
    lan_note = " · LAN READ-ONLY" if (host in ("0.0.0.0", "::") and read_only_lan) else (" · LAN" if host in ("0.0.0.0", "::") else "")
    print(f"TriBody Cockpit [{mode_tag}{lan_note}] listening on http://{host}:{port}")
    print(f"  Full Cockpit : http://127.0.0.1:{port}/")
    print(f"  3D Orbit HUD : http://127.0.0.1:{port}/orbit")
    print(f"  Mini Widget  : http://127.0.0.1:{port}/widget")
    if host in ("0.0.0.0", "::"):
        for ip in discover_lan_ips():
            print(f"  iPad / LAN   : http://{ip}:{port}/   (3D Orbit: http://{ip}:{port}/orbit)")
    print(f"  Workspace    : {resolved}")
    try:
        app.configure()
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down TriBody Cockpit.")
    finally:
        app.close()
        server.server_close()
        if app.workflows:
            app.workflows.close()
