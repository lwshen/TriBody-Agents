"""Opt-in native quota readers. Never read transcripts or persist credentials."""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from pathlib import Path
import queue
import subprocess
import threading
import time
from typing import Any

from . import antigravity
from .config import _atomic_write_json
from .store import TriBodyStore, utc_now


def percent(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and 0 <= value <= 100 else None


def timestamp(value: Any) -> str | None:
    try:
        stamp = dt.datetime.fromtimestamp(value, dt.timezone.utc) if isinstance(value, (int, float)) and not isinstance(value, bool) else dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
        if stamp.tzinfo is None or stamp.year < 2000:
            return None
        return stamp.astimezone(dt.timezone.utc).isoformat().replace('+00:00', 'Z')
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        return None


def window(label: str, remaining: Any, reset: Any) -> dict | None:
    value = percent(remaining)
    if value is None:
        return None
    return {'window_label': label, 'remaining_pct': round(value, 2), 'resets_at': timestamp(reset)}


def codex_windows(payload: dict) -> list[dict]:
    rate = payload.get('rateLimitsByLimitId', {}).get('codex') or payload.get('rateLimits') or {}
    result = []
    for name in ('primary', 'secondary'):
        data = rate.get(name) or {}
        used = percent(data.get('usedPercent'))
        minutes = data.get('windowDurationMins')
        label = f'{minutes / 1440:g}d' if isinstance(minutes, (int, float)) and minutes >= 1440 else (f'{minutes / 60:g}h' if isinstance(minutes, (int, float)) and minutes > 0 else name)
        item = window(label, 100-used if used is not None else None, data.get('resetsAt'))
        if item:
            result.append(item)
    return result


def antigravity_windows(payload: dict, group_name: str = 'Gemini Models') -> list[dict]:
    result = []
    for group in payload.get('command', {}).get('data', {}).get('groups', []):
        if group.get('name') != group_name:
            continue
        for bucket in group.get('buckets', []):
            fraction = bucket.get('remaining_fraction')
            remaining = fraction * 100 if isinstance(fraction, (int, float)) and not isinstance(fraction, bool) else None
            item = window(str(bucket.get('window', 'unknown'))[:40], remaining, bucket.get('reset_time'))
            if item:
                result.append(item)
    return result


def claude_windows(payload: dict) -> list[dict]:
    result = []
    rate = payload.get('rate_limits') or {}
    for name, label in (('five_hour', '5h'), ('seven_day', '7d'), ('spend_limit', 'spend')):
        value = rate.get(name) or {}
        used = percent(value.get('used_percentage'))
        item = window(label, 100-used if used is not None else None, value.get('resets_at'))
        if item:
            result.append(item)
    return result


def read_codex(timeout: float = 30) -> dict:
    # No thread/start or turn/start: this makes no inference request.
    proc = subprocess.Popen(['codex', 'app-server', '--stdio'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    messages: queue.Queue = queue.Queue()
    def read():
        for line in proc.stdout:
            try:
                messages.put(json.loads(line))
            except ValueError:
                continue
        messages.put(None)
    thread = threading.Thread(target=read, daemon=True)
    thread.start()
    deadline = time.monotonic() + timeout
    def send(data):
        proc.stdin.write(json.dumps(data)+'\n')
        proc.stdin.flush()
    def receive(identifier):
        while True:
            try:
                message = messages.get(timeout=max(.01, deadline-time.monotonic()))
            except queue.Empty:
                raise TimeoutError('codex_timeout') from None
            if message is None:
                raise RuntimeError('codex_unavailable')
            if message.get('id') == identifier:
                if 'error' in message:
                    raise RuntimeError('codex_rpc_error')
                return message.get('result') or {}
            if time.monotonic() >= deadline:
                raise TimeoutError('codex_timeout')
    try:
        send({'id':1,'method':'initialize','params':{'clientInfo':{'name':'tribody_quota','title':'TriBody Quota','version':'1.0'},'capabilities':{}}})
        receive(1)
        send({'method':'initialized'})
        send({'id':2,'method':'account/rateLimits/read','params':{}})
        return receive(2)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=3)
        thread.join(timeout=1)
        proc.stdin.close()
        proc.stdout.close()


def read_antigravity(timeout: float = 30) -> dict:
    proc = subprocess.run(['agy','usage','--json'], capture_output=True, text=True, timeout=timeout)
    if proc.returncode:
        raise RuntimeError('antigravity_unavailable')
    return json.loads(proc.stdout)


def save_claude_snapshot(data_dir: Path, payload: dict) -> bool:
    windows = claude_windows(payload)
    if not windows:
        return False
    # Persist only quota fields. Never store raw stdin (which can contain paths/session IDs).
    _atomic_write_json(data_dir/'claude-quota.json', {'observed_at':utc_now(), 'windows':windows})
    return True


class QuotaCollector:
    def __init__(self, store: TriBodyStore):
        self.store = store
        self.stop_event = threading.Event()
        self.lock = threading.RLock()
        self.thread = None

    def config(self):
        return self.store.get_config().get('collectors', {}).get('quotas', {})

    def apply(self, role, windows, source, observed_at=None):
        now = utc_now()
        valid = [w for w in windows if percent(w.get('remaining_pct')) is not None and (not w.get('resets_at') or w['resets_at'] > now)]
        if not valid:
            return False
        chosen = min(valid, key=lambda w:w['remaining_pct'])
        self.store.set_quota(role, **chosen, source=source, observed_at=observed_at, windows=valid)
        return True

    def refresh_claude(self):
        config = self.store.get_config()
        cfg = config.get('collectors', {}).get('quotas', {})
        if not cfg.get('enabled') or not cfg.get('claude', True):
            return 'disabled'
        if antigravity.enabled(config) and 'advisor' in antigravity.mapped_roles(config):
            return 'managed_by_antigravity'
        with self.lock:
            try:
                snapshot = json.loads((self.store.data_dir/'claude-quota.json').read_text())
                observed = timestamp(snapshot.get('observed_at'))
                if observed is None:
                    return 'invalid_data'
                age = (dt.datetime.now(dt.timezone.utc)-dt.datetime.fromisoformat(observed.replace('Z','+00:00'))).total_seconds()
                if age < -60 or age > self.store.get_config()['routing']['quota_stale_after_seconds']:
                    return 'stale'
                current = self.store.get_quotas()['advisor']
                if current.get('source') == 'auto:claude-statusline' and current.get('synced_at') == observed:
                    return 'ok'
                return 'ok' if self.apply('advisor', snapshot.get('windows', []), 'auto:claude-statusline', observed) else 'invalid_data'
            except FileNotFoundError:
                return 'waiting_for_claude'
            except (ValueError, OSError, TypeError, KeyError):
                return 'invalid_data'

    def collect(self):
        config = self.store.get_config()
        cfg = config.get('collectors', {}).get('quotas', {})
        if not cfg.get('enabled'):
            return {'enabled':False}
        managed = antigravity.mapped_roles(config) if antigravity.enabled(config) else {}
        report = {'enabled':True, 'checked_at':utc_now(), 'providers':{}}
        for provider, role, reader, parser in (
            ('codex','executor',read_codex,codex_windows),
            ('antigravity','hub',read_antigravity,lambda data:antigravity_windows(data, cfg.get('antigravity_group','Gemini Models'))),
        ):
            if not cfg.get(provider, True):
                report['providers'][provider] = 'disabled'
                continue
            # The live monitor already polls agy and owns all roles mapped to its pools.
            if role in managed or (provider == 'antigravity' and managed):
                report['providers'][provider] = 'managed_by_antigravity'
                continue
            try:
                windows = parser(reader(timeout=30))
                with self.lock:
                    ok = self.apply(role, windows, 'auto:'+provider)
                report['providers'][provider] = 'ok' if ok else 'no_quota_data'
            except (TimeoutError, subprocess.TimeoutExpired):
                report['providers'][provider] = 'timeout'
            except FileNotFoundError:
                report['providers'][provider] = 'cli_not_found'
            except Exception:
                # Do not expose arbitrary provider errors, auth data or stdout.
                report['providers'][provider] = 'unavailable'
        report['providers']['claude'] = self.refresh_claude()
        _atomic_write_json(self.store.data_dir/'quota-collection.json', report)
        return report

    def start(self):
        if not self.config().get('enabled') or self.thread:
            return
        def loop():
            while not self.stop_event.is_set():
                try:
                    self.collect()
                except Exception:
                    pass
                self.stop_event.wait(max(60, int(self.config().get('interval_seconds',300))))
        self.thread = threading.Thread(target=loop, name='tribody-quotas', daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
