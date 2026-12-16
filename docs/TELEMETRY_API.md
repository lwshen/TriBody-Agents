# Telemetry, LAN Supervision & Inbox API (`TELEMETRY_API.md`)

TriBody uses a vendor-neutral local HTTP API, CLI, and zero-permission JSON drop-in inbox so you can wire **any** agent, IDE hook, or custom quota script into the Web App Cockpit and 3D Orbital Visualizer.

<a id="antigravity"></a>

## Antigravity auto-sync / 自动采集

**升级**　旧版用户可停止服务后用 `git pull --ff-only` 更新。用 ZIP 安装的用户请解压到新目录，需要沿用设置时把 `TRIBODY_HOME` 指向原有的 `data` 目录，保留旧目录。Windows 双击 `scripts\start.cmd` 启动实盘，在本机首页选择「管理采集」，开启所需渠道并保存。演示模式和局域网查看端没有开关。

**排查**　先在启动监工台的同一账号下试 `agy usage --json`。若找不到命令，用 `where.exe agy`（Windows）或 `command -v agy`（macOS/Linux）确认路径。安装并登录支持 usage 的 Antigravity CLI，重启监工台。也可在启动前把环境变量 `TRIBODY_AGY_BIN` 设为可执行文件的绝对路径，Windows 需指向 `agy.exe`。仅有桌面应用未必能查询额度。无需向他人提供登录信息、原始 JSON 或聊天记录。

**如何看**　Gemini 取自 Antigravity。Claude 独立订阅应选 Claude Code，使用 Antigravity 时选 Claude/GPT 共享池。来源不随角色名称变化。星球显示正在运行且能确认模型的会话。模型尚未写入、版本不兼容或数据过期时，显示未知。短请求可能来不及显示。已接入模型的忙闲只看实际会话。旧任务仍在看板上，不会让星球一直亮着。派单连线与 Codex 采集器各有来源。关闭后恢复原有手动额度。只读本机索引、步号和模型标识，跳过对话内容。开启局域网访问后，同网访问者能看到额度和活跃数。

### Upgrade and verify

Stop the previous server. Update a clean Git checkout with `git pull --ff-only`, or extract the new ZIP separately and point `TRIBODY_HOME` at the original data directory to preserve settings. Start the live server, then choose **Manage sources** on localhost. Demo and LAN viewers have no switch.

- **Quota.** Run `agy usage --json` as the same OS user. Check `where.exe agy` on Windows or `command -v agy` elsewhere. Install and sign in to an Antigravity CLI with the usage command. Restart TriBody after changing PATH. An absolute executable path in `TRIBODY_AGY_BIN` overrides PATH (Windows requires an `.exe`). The desktop app alone may lack this command. Keep CLI output private.
- **Scope.** Choose quota sources in the local cockpit. Provider labels map Antigravity model activity independently. The minimum remaining fraction across 5h and weekly windows drives the ring, routing and advisor budget. Claude/GPT share a pool. No quota is inferred from session counts. Automatic readings take precedence for matched roles until disabled. Other roles retain their existing data.
- **Privacy.** The server runs the signed-in CLI about once a minute and caches only normalized quota fields in `data/antigravity-usage.json`. A failed query, elapsed reset time or snapshot older than 150 seconds yields unknown. Manual entries in `quotas.json` are kept separate. The local activity reader only inspects SQLite run state, step and model metadata in `~/.gemini/antigravity` and `~/.gemini/antigravity-cli`. It skips message bodies. Active satellites are anonymous and transient. LAN viewers can see quota and counts.
- **Limitations.** Session metadata is version-dependent. Only a fresh running record (within five minutes) with a model for the current turn lights up a model satellite. Short requests may end between polls or before metadata appears. An unknown model is counted separately. Open task cards remain on the board and cannot keep a tracked planet busy. Handoff arcs need an actual dispatch event. Neither a hook nor a daily manual update is required for Antigravity.
- **Health.** Inspect `GET /api/state` on localhost. Look for `antigravity.quota_status`, `activity_status` and `unattributed`. A healthy integration reports `ok` for both and `source: agy_usage` on mapped nodes. The original `POST /api/antigravity` switch remains available for older clients. It controls model activity when independent quota channels are configured.

## Base URL & iPad / LAN Supervision

- **Default (localhost only)**: `http://127.0.0.1:8765`
- **LAN / iPad Supervision Mode**:
  ```bash
  bash scripts/start.sh --lan --read-only-lan
  ```
  `--lan` binds `0.0.0.0` so an iPad or secondary screen on the same Wi-Fi can open `http://<LAN-IP>:8765/` or `http://<LAN-IP>:8765/orbit`. Adding `--read-only-lan` allows remote browsers to monitor freely while rejecting write/config mutations (`HTTP 403`) from non-loopback clients.

## Views & PWA

| Path                    | Purpose                                                                                                                                                   |
| ----------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `/`                     | Full bilingual AI Cockpit Web App (SVG Quota Rings, 3D Orbit, Web-App Menu-Bar Dropdown `M`, Decisions, Active Tasks, Feeds, Usage Analytics, Role Setup) |
| `/orbit`                | Standalone fullscreen 3D Orbital HUD + live quota sidebar (ideal for an iPad or secondary monitor)                                                        |
| `/widget`               | Compact pop-out HUD replicating the menu-bar dropdown                                                                                                     |
| `/manifest.webmanifest` | PWA manifest for Safari "Add to Dock", Chrome "Install App", and iPad "Add to Home Screen"                                                                |

## Zero-Permission JSON Drop-In Inbox (`data/inbox/`)

Any local script or agent hook can write a `.json` file into `data/inbox/` without needing HTTP requests or OS permissions. TriBody ingests and archives processed files into `data/inbox/processed/` automatically on poll.

Supported event objects (single JSON object or JSON array):

```json
[
  {
    "type": "quota",
    "role": "executor",
    "remaining_pct": 64.0,
    "burn_rate_pct_per_h": 7.5,
    "resets_at": "2026-12-09T14:00:00Z"
  },
  {
    "type": "session",
    "session_id": "S-01",
    "role": "executor",
    "label": "Run integration tests",
    "status": "running"
  },
  {
    "type": "dispatch",
    "source": "hub",
    "target": "executor",
    "kind": "dispatch",
    "status": "active",
    "summary": "Build CSV export + unit tests"
  },
  {
    "type": "task",
    "title": "Build CSV export",
    "owner": "executor",
    "stage": "execute",
    "progress": 65
  },
  {
    "type": "decision",
    "question": "Ship dark mode as default?",
    "options": ["Yes", "No"],
    "recommended": "Yes"
  }
]
```

## REST Endpoints

### Read State

- `GET /api/health` — Server health, active mode (`demo_mode`), and `read_only_client` flag.
- `GET /api/state` — Complete cockpit snapshot (`config`, `quotas`, `routing`, `tasks`, `decisions`, `sessions`, `dispatches`, `gates`, `orbit`). Append `?demo=1` or `?demo=0` to preview without mutating mode.
- `GET /api/orbit` — Bounded 3D orbit projection (`nodes`, `satellites`, `links`, `events`).
- `GET /api/remote-info` — LAN supervision status, local IPv4 addresses, and iPad-ready URLs.
- `GET /api/tokens?days=7` — Daily stacked token series and role shares (`days` 1–90).
- `GET /api/config` — Current `data/config.json`.

### Push Telemetry & Actions

- `POST /api/quotas` — Update role quota (`role`, `remaining_pct`, `burn_rate_pct_per_h`, `window_label`, `resets_at`).
- `POST /api/sessions` — Register/update a running **Session Satellite** orbiting a planet.
- `POST /api/dispatches` — Light up a directed **Light-Stream Arc** between two planets (`dispatch`, `receipt`, `consult`).
- `POST /api/tasks` / `POST /api/tasks/update` — Create or update tasks (`status`, `stage`, `progress`, `rework_count`, `receipt_verified`).
- `POST /api/decisions` / `POST /api/decisions/resolve` — Queue or resolve human-in-the-loop choices.
- `POST /api/gates/reserve` — Idempotently reserve an Advisor gate slot (`event_id`, `gate`, `reason`).
- `POST /api/tokens` — Push daily token totals (`date`, `hub`, `executor`, `advisor`).
- `POST /api/demo/toggle` — Switch between synthetic Demo Mode and clean Live Mode (`{"enabled": true}`).

## CLI Equivalents

These integration examples write to the selected workspace. Use a disposable `TRIBODY_HOME` for samples. They are optional for Antigravity auto-sync.

```bash
# Evaluate dynamic routing (supports --priority critical for high-stakes projects & --hook for SessionStart injection)
python3 -m tribody status --lang zh
python3 -m tribody status --priority critical --json
python3 -m tribody status --hook

# Dispatch a real Executor via configured template (dry-run by default; add --run --wait --verify-cmd to execute & verify)
python3 -m tribody dispatch --exec codex "Implement CSV exporter"
python3 -m tribody dispatch --exec codex --run --wait --workspace . --verify-cmd "python -m unittest discover -s tests" "Implement CSV exporter"

# Opt-in metadata-only local session collector (off by default; reads mtime/count only, zero transcript or path leaks)
python3 -m tribody collect --once --enable
python3 -m tribody collect --watch --enable --interval 15

# Reserve an Advisor gate slot (add --override for explicit critical-project consultations)
python3 -m tribody gate --event-id gate-001 --gate major_plan_fork --reason "Critical architecture review" --override

# Update observed quota (with optional reset timestamp)
python3 -m tribody quota executor --remaining 64.5 --burn 7.2 --window "5h window" --resets-at "2026-12-09T14:00:00Z"

# Spin up a 3D Session Satellite around Executor
python3 -m tribody session S-01 --role executor --label "Run test suite" --status running

# Emit a light-stream dispatch arc from Hub -> Executor
python3 -m tribody dispatch --from hub --to executor --kind dispatch "Build CSV exporter"

# Reserve an Advisor gate slot
python3 -m tribody gate --event-id gate-001 --gate visual_or_tone --reason "Approve color contrast"

# Create & verify a deterministic SHA-256 work receipt
python3 -m tribody verify create --workspace . --task-id T-01 --out data/receipt-T01.json --command "python3 -m unittest discover -s tests"
python3 -m tribody verify check data/receipt-T01.json
```

## Automatic quota collection (opt-in)

Open **Manage sources** on the local live dashboard. Each channel can be disabled independently. The same settings are available in `GET /api/state` under `telemetry.settings`. Send that complete object to `POST /api/collectors` with `Content-Type: application/json` and `X-TriBody-Local: 1` to apply changes without restarting. Only a same-origin loopback client can change them. The generic config endpoint ignores collector changes.

```json
{
  "gemini": true,
  "codex": true,
  "claude": true,
  "claude_source": "claude_code",
  "models": true,
  "tasks": false
}
```

`telemetry.channels` gives the selected source, status and last observation per role. Run `python3 -m tribody collect-quotas` for a one-time refresh. Existing native-collector configurations default to `claude_code`, including when the role is named Claude Opus. An upstream-only configuration retains its previous label mapping until saved through Manage sources.

- Codex uses `account/rateLimits/read` in the local app-server every `collectors.quotas.interval_seconds` (default 300, minimum 60). It starts no model turn.
- Antigravity polls once per minute for all selected pools, including `claude_gpt` when selected. A missing Claude Code reading never falls back to the shared pool.
- Claude Code: native statusline `rate_limits`, captured with
  `scripts/claude_quota_statusline.py`. Before pointing Claude's `statusLine.command`
  to this script with your Python executable, save the existing statusLine object to
  local `data/claude-statusline-original.json`. The wrapper captures only quota fields,
  then runs the original trusted statusline command with its original stdin.
  It waits for Claude Code to emit actual rate-limit fields; it neither polls credentials
  nor reads transcripts. A new Claude Code session may be needed to load the setting.
  This is subscription-wide data, not a separate balance for each model.

The dashboard shows all current windows. The card and routing use the window with the
lowest remaining percentage. Unknown windows are never fabricated. Provider CLI login
must already work. No tokens, credentials, account IDs, raw provider responses, or
statusline transcripts are persisted by these collectors.

`data/native-quotas.json` stores native observations separately from manual entries.
`data/quota-collection.json` records sanitized provider health, and
`data/claude-quota.json` holds only Claude quota windows and their observation time.
Failed polls don't renew observation timestamps. Automatic observations older than
`routing.quota_stale_after_seconds`, or whose limiting window has reset, are returned
as unknown with `stale: true`; the last measured value remains available as
`last_known_remaining_pct`. Session metadata collection is a separate opt-in setting.
The polling service runs while the Cockpit server is running.

Sources: [Codex app-server](https://learn.chatgpt.com/docs/app-server),
[Antigravity usage](https://antigravity.google/docs/cli/commands/usage/),
[Claude statusline data](https://code.claude.com/docs/en/statusline).

## Actual agent activity (explicit session binding)

A task's reported stage/progress is separate from its Agent's runtime state.
To observe an existing Paseo-managed session without sending it prompts:

```bash
python3 -m tribody activity bind --task-id T-EXAMPLE --agent-id <Paseo-agent-UUID>
python3 -m tribody activity collect
```

Enable `collectors.activity.enabled` in local config. While the Cockpit server is
running, it checks explicitly bound sessions every 10 seconds using read-only
`paseo inspect --json` and `paseo logs --filter tools --json`. Collection is off by
default. Bind only a session whose task/workspace identity you have verified;
assignment to a role alone does not establish an actual session connection.

The task list and details distinguish recorded task progress from real session
state, provider/model, last activity, observation age, and recent tool actions.
The open detail dialog refreshes with the dashboard. Idle/closed sessions do not
mark tasks verified. Failed or stale observations become unknown. Tool history is
session-level and can include other work in the same session. The query starts at
the task's creation time; events without source timestamps retain source order
and are not assigned invented execution timestamps.

Only allowlisted action metadata is persisted under gitignored `data/`: tool name,
status, file basename or shell program/subcommand, source timestamps and observed
state. File contents, raw command arguments, tool output, conversation text, and
reasoning are omitted. LAN clients receive state and freshness only. Session IDs and tool summaries stay local.
No agent is resumed, interrupted, prompted or otherwise controlled by the observer.
Standalone Codex/Claude/Antigravity sessions outside Paseo are not yet observed;
such tasks explicitly show that no runtime connection is available.
