"""Translate local collection preferences into explicit quota sources and public health."""
from __future__ import annotations

import re

from .config import ROLE_IDS
from .store import _read_json

CLAUDE_SOURCES = ('claude_code', 'claude_gpt')
NATIVE = {'codex': 'auto:codex', 'claude_code': 'auto:claude-statusline'}
AGY = {'gemini': 'gemini', 'claude_gpt': 'claude'}


def enabled(config: dict) -> bool:
    return config.get("collectors", {}).get("antigravity", {}).get("enabled") is True


def mapped_roles(config: dict) -> dict[str, str]:
    """Follow provider labels when roles move. Never charge an unrelated provider."""
    roles = {}
    for role in ROLE_IDS:
        name = str(config.get("roles", {}).get(role, {}).get("provider", "")).strip().lower()
        if re.search(r"\bclaude[-_ ]+code\b", name):
            continue
        if re.search(r"\b(claude|opus|sonnet)\b", name):
            roles[role] = "claude"
        elif re.search(r"\b(gemini|antigravity)\b", name):
            roles[role] = "gemini"
    return roles


def sources(config):
    """Native subscriptions take precedence over ambiguous display names."""
    collectors = config['collectors']
    quotas = collectors['quotas']
    if quotas['enabled']:
        claude = quotas.get('claude_source', 'claude_code')
        return {
            'hub': 'gemini' if quotas['antigravity'] else 'manual',
            'executor': 'codex' if quotas['codex'] else 'manual',
            'advisor': claude if quotas['claude'] and claude in CLAUDE_SOURCES else 'manual',
        }
    # Backward compatibility for upstream-only configurations, including moved roles.
    roles = mapped_roles(config) if enabled(config) else {}
    return {role: {'gemini': 'gemini', 'claude': 'claude_gpt'}.get(roles.get(role), 'manual')
            for role in ROLE_IDS}


def agy_roles(config):
    return {role: AGY[src] for role, src in sources(config).items() if src in AGY}


def preferences(config):
    selected = sources(config)
    cfg = config['collectors']
    return {
        'gemini': selected['hub'] == 'gemini',
        'codex': selected['executor'] == 'codex',
        'claude': selected['advisor'] in CLAUDE_SOURCES,
        'claude_source': (selected['advisor'] if selected['advisor'] in CLAUDE_SOURCES
                          else cfg['quotas'].get('claude_source', 'claude_code')),
        'models': cfg['antigravity']['enabled'],
        'tasks': cfg['activity']['enabled'],
    }


def settings_patch(body):
    keys = {'gemini', 'codex', 'claude', 'claude_source', 'models', 'tasks'}
    if (set(body) != keys or body.get('claude_source') not in CLAUDE_SOURCES
            or any(type(body[k]) is not bool for k in keys - {'claude_source'})):
        raise ValueError('Invalid collector settings')
    return {'collectors': {
        'quotas': {'enabled': True, 'antigravity': body['gemini'], 'codex': body['codex'],
                   'claude': body['claude'], 'claude_source': body['claude_source']},
        'antigravity': {'enabled': body['models']},
        'activity': {'enabled': body['tasks']},
    }}


def health(store, config, quotas, agy, claude_status, tasks):
    report = _read_json(store.data_dir / 'quota-collection.json', {})
    results = report.get('providers') if isinstance(report, dict) else None
    if not isinstance(results, dict):
        results = {}
    channels = {}
    for role, src in sources(config).items():
        row = quotas.get(role, {})
        if src == 'manual':
            status = 'disabled'
        elif src in AGY:
            status = 'ok' if row.get('remaining_pct') is not None else agy['quota_status']
        elif src == 'claude_code':
            status = claude_status
        else:
            status = results.get('codex', 'pending')
            if status not in ('ok', 'timeout', 'cli_not_found', 'unavailable', 'no_quota_data'):
                status = 'pending'
        if status in ('ok', 'pending') and row.get('stale'):
            status = 'stale'
        elif status == 'ok' and row.get('remaining_pct') is None:
            status = 'unavailable'
        channels[role] = {'source': src, 'status': status, 'synced_at': row.get('synced_at')}
    return {'settings': preferences(config), 'channels': channels,
            'bindings': len(tasks), 'available': sum(t['runtime_status'] != 'unknown' and t['enabled']
                                                   for t in tasks.values())}
