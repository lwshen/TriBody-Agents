"""Read-only, explicitly bound Paseo tool activity. Never expose transcript text."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from pathlib import Path
import re
import shlex
import subprocess
import threading
import uuid

from .config import _atomic_write_json
from .store import TriBodyStore, utc_now


def _read(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def _time(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    except ValueError:
        return None


def _label(value, limit=80):
    value = str(value or '')
    if not re.fullmatch(r'[\w .:/()-]{1,120}', value) or re.search(r'(sk-|ghp_|token|secret|password)', value, re.I):
        return 'tool'
    return value[:limit]


def tool_summary(item):
    """Allowlisted metadata only; no output/content/message/arguments are retained."""
    detail = item.get('detail') or {}
    kind = detail.get('type')
    name = _label(item.get('name'))
    if kind in ('read', 'write', 'edit', 'file_read', 'file_write', 'file_edit'):
        filename = Path(str(detail.get('filePath') or '')).name
        # No home path, source content, or arbitrary free-text descriptions.
        if re.search(r'(credential|secret|token|password|\.env)', filename, re.I):
            filename = '[sensitive file]'
        else:
            filename = re.sub(r'[^\w. -]', '_', filename)[:80]
        return {'tool':name, 'action':kind.replace('file_', ''), 'target':filename or 'file'}
    if kind == 'shell':
        # Show program/subcommand only. Never copy inline scripts, env assignments,
        # URL queries, prompts or command output into the dashboard.
        command = str(detail.get('command') or '')
        programs = []
        for part in re.split(r'\n|&&|\|\||;', command)[:12]:
            try:
                words = shlex.split(part, comments=True)
            except ValueError:
                continue
            if not words:
                continue
            program = Path(words[0]).name
            if program not in ('git','python','python3','node','bun','npm','pnpm','yarn','pytest','rg','grep','cat','sed','ls','find','curl','bash','ego-browser'):
                continue
            label = program
            if program in ('git','npm','pnpm','yarn','ego-browser') and len(words)>1 and words[1] in ('status','diff','log','show','add','commit','push','test','build','dev','lint','nodejs'):
                label += ' '+words[1]
            if label not in programs:
                programs.append(label)
        return {'tool':name, 'action':'shell', 'target':' → '.join(programs[:4]) or 'shell script'}
    return {'tool':name, 'action':'tool', 'target':name}


def normalize_tools(payload, previous=()):
    old = {event['event_id']:event for event in previous}
    result = []
    items = payload.get('items', []) if isinstance(payload, dict) else []
    for item in items[-40:]:
        if not isinstance(item, dict) or item.get('type') != 'tool_call':
            continue
        # Ignore thinking/reasoning and user/assistant text even if the CLI returns it.
        identifier = str(item.get('callId') or '')
        if not identifier:
            continue
        event_id = hashlib.sha256(identifier.encode()).hexdigest()[:20]
        prior = old.get(event_id, {})
        status = item.get('status')
        if status not in ('running','pending','completed','failed','cancelled','canceled'):
            status = 'unknown'
        observed = prior.get('observed_at') or utc_now()
        result.append({'event_id':event_id, **tool_summary(item), 'status':status,
                       'at':_time(item.get('timestamp')), 'observed_at':observed})
    return result


def read_paseo(arguments):
    proc = subprocess.run(['paseo', *arguments, '--json'], capture_output=True, text=True, timeout=12)
    if proc.returncode:
        raise RuntimeError('paseo_unavailable')
    return json.loads(proc.stdout)


class ActivityObserver:
    def __init__(self, store: TriBodyStore):
        self.store = store
        self.bindings_path = store.data_dir/'activity-bindings.json'
        self.snapshot_path = store.data_dir/'task-activity.json'
        self.stop_event = threading.Event()
        self.thread = None
        self.lock = threading.RLock()

    def config(self):
        return self.store.get_config().get('collectors', {}).get('activity', {})

    def bind(self, task_id, agent_id):
        if not any(task['task_id'] == task_id for task in self.store.get_tasks()):
            raise ValueError('task_not_found')
        agent_id = str(uuid.UUID(agent_id))
        with self.lock:
            bindings = _read(self.bindings_path, {})
            bindings[task_id] = {'source':'paseo', 'agent_id':agent_id, 'bound_at':utc_now()}
            _atomic_write_json(self.bindings_path, bindings)
        return {'task_id':task_id, 'source':'paseo', 'agent_id':agent_id}

    def collect(self, stop=None):
        if not self.config().get('enabled'):
            return {'enabled':False}
        bindings = _read(self.bindings_path, {})
        snapshots = _read(self.snapshot_path, {})
        active_tasks = {task['task_id']: task for task in self.store.get_tasks()}
        for task_id, binding in list(bindings.items())[:20]:
            if stop and stop.is_set():
                return {'enabled':False}
            if task_id not in active_tasks:
                continue
            previous = snapshots.get(task_id, {})
            if previous.get('agent_id') != binding['agent_id']:
                previous = {}
            try:
                identifier = str(uuid.UUID(binding['agent_id']))
                info = read_paseo(['inspect', identifier])
                log_args = ['logs', identifier, '--tail', '40', '--filter', 'tools']
                since = _time(active_tasks[task_id].get('created_at'))
                if since:
                    log_args += ['--since', since]
                if stop and stop.is_set():
                    return {'enabled':False}
                logs = read_paseo(log_args)
                if info.get('Id') != identifier or logs.get('agentId') != identifier:
                    raise ValueError('session_mismatch')
                state = info.get('Status')
                if info.get('PendingPermissions'):
                    state = 'waiting_permission'
                if state not in ('running','idle','closed','error','waiting_permission','initializing','waiting','stopped'):
                    state = 'unknown'
                snapshots[task_id] = {'source':'paseo', 'agent_id':identifier,
                    'provider':_label(info.get('Provider')), 'model':_label(info.get('Model')),
                    'runtime_status':state, 'checked_at':utc_now(), 'available':True,
                    'last_activity_at':_time(info.get('UpdatedAt')),
                    'events':normalize_tools(logs, previous.get('events', []))}
            except Exception:
                snapshots[task_id] = {**previous, 'source':'paseo', 'agent_id':binding['agent_id'], 'available':False,
                                      'error':'source_unavailable', 'attempted_at':utc_now()}
        with self.lock:
            if not stop or not stop.is_set():
                _atomic_write_json(self.snapshot_path, snapshots)
        return {'enabled':True, 'observed_tasks':len(snapshots)}

    def snapshots(self):
        bindings = _read(self.bindings_path, {})
        stored = _read(self.snapshot_path, {})
        enabled = self.config().get('enabled', False)
        result = {}
        for task_id, binding in bindings.items():
            value = stored.get(task_id, {})
            if value.get('agent_id') != binding['agent_id']:
                value = {}
            checked = _time(value.get('checked_at'))
            age = (dt.datetime.now(dt.timezone.utc)-dt.datetime.fromisoformat(checked.replace('Z','+00:00'))).total_seconds() if checked else float('inf')
            stale = age > max(30, int(self.config().get('stale_after_seconds',45))) or age < -60
            state = value.get('runtime_status', 'unknown')
            if not enabled:
                value = {}
                state = 'disabled'
            elif not value or not value.get('available') or stale:
                state = 'unknown'
            result[task_id] = {**value, 'source':binding['source'], 'agent_id':binding['agent_id'],
                               'runtime_status':state, 'stale':stale, 'enabled':enabled}
        return result

    def configure(self, config, demo):
        with self.lock:
            if demo or not config['collectors']['activity']['enabled']:
                self.stop()
                return
            if self.thread and self.thread.is_alive():
                return
            self.stop_event = stop = threading.Event()
            def loop():
                while not stop.is_set():
                    try:
                        self.collect(stop=stop)
                    except (OSError, ValueError):
                        pass
                    stop.wait(max(5, int(self.config().get('interval_seconds', 10))))
            self.thread = threading.Thread(target=loop, daemon=True, name='tribody-activity')
            self.thread.start()

    def stop(self):
        with self.lock:
            self.stop_event.set()
            self.thread = None
