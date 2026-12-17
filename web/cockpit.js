/* TriBody Web App Cockpit controller:
 * Full-page Three-Body supervision + Web-App Menu-Bar Dropdown + iPad LAN modal + ⌘K palette.
 * Deliberately excludes per-agent direct-chat steering so supervision stays crisp and uncluttered.
 */
(() => {
  'use strict';

  const i18n = window.TriBodyI18n;
  const t = k => i18n.t(k);
  const $ = id => document.getElementById(id);
  const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const compact = n => Intl.NumberFormat('en', { notation: 'compact', maximumFractionDigits: 2 }).format(n || 0);

  let state = null;
  let tokenDays = 7;
  let filterStatus = 'all';
  let filterRole = '';
  let filterQuery = '';
  let activeTab = 'overview';
  let pollTimer = 0;
  let toastTimer = 0;
  let inspectedTask = null;
  let cmdItems = [];
  let requestedBlocker = new URLSearchParams(location.search).get('blocker');

  const savedTheme = localStorage.getItem('tribody-theme');
  if (savedTheme === 'light' || savedTheme === 'dark') {
    document.documentElement.dataset.theme = savedTheme;
  }

  const orbitScene = window.TriBodyOrbit.mount($('orbitMount'), { standalone: false });

  function showToast(msg) {
    const el = $('toast');
    el.textContent = msg;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 2600);
  }

  async function api(path, opts = {}) {
    const res = await fetch(path, {
      cache: 'no-store',
      headers: opts.body ? { 'Content-Type': 'application/json' } : undefined,
      ...opts,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
    return data;
  }

  function formatCountdown(iso) {
    if (!iso) return t('resetUnknown');
    const sec = Math.floor((Date.parse(iso) - Date.now()) / 1000);
    if (!Number.isFinite(sec)) return t('resetUnknown');
    if (sec <= 0) return t('resetDue');
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    if (h >= 24) return `${Math.floor(h / 24)}d ${h % 24}h`;
    return `${h}h ${String(m).padStart(2, '0')}m`;
  }

  function formatAgo(iso) {
    if (!iso) return '—';
    const sec = Math.max(0, Math.floor((Date.now() - Date.parse(iso)) / 1000));
    if (!Number.isFinite(sec)) return '—';
    if (sec < 60) return `${sec}s`;
    if (sec < 3600) return `${Math.floor(sec / 60)}m`;
    return `${Math.floor(sec / 3600)}h`;
  }

  function svgRing(pct, color, pressure) {
    const hasPct = typeof pct === 'number' && Number.isFinite(pct);
    const val = hasPct ? Math.max(0, Math.min(100, pct)) : 0;
    const offset = 100 - val;
    const label = hasPct ? `${val.toFixed(0)}%` : '—';
    return `
      <div class="ring-box" style="--card-accent:${esc(color)}">
        <svg viewBox="0 0 72 72" aria-hidden="true">
          <circle class="ring-track" cx="36" cy="36" r="30"/>
          <circle class="ring-arc" data-pressure="${esc(pressure)}" cx="36" cy="36" r="30" pathLength="100"
            style="stroke-dashoffset:${offset.toFixed(1)};opacity:${hasPct ? 1 : 0.15}"/>
        </svg>
        <span class="ring-center">${label}</span>
      </div>
    `;
  }

  function applyI18nStatic() {
    const lang = i18n.getLang();
    document.documentElement.lang = lang === 'zh' ? 'zh-CN' : 'en';
    document.querySelectorAll('[data-i18n]').forEach(el => {
      el.textContent = t(el.dataset.i18n);
    });
    document.querySelectorAll('[data-i18n-ph]').forEach(el => {
      el.placeholder = t(el.dataset.i18nPh);
    });
    document.querySelectorAll('[data-set-lang]').forEach(b => {
      b.setAttribute('aria-pressed', String(b.dataset.setLang === lang));
    });
    $('starterPromptBox').value = t('starterPrompt');
    if (state) renderAll();
  }

  function renderRouting() {
    const lang = i18n.getLang();
    const routing = state?.routing || {};
    $('routingText').textContent = lang === 'zh' ? (routing.summary_zh || '') : (routing.summary_en || '');
    $('routingTier').textContent = (routing.tier || 'standard').replace(/_/g, ' ');
  }

  function channelLabel(source) {
    return { gemini: 'Antigravity · Gemini', codex: 'Codex', claude_code: 'Claude Code',
      claude_gpt: 'Antigravity · ' + t('agyShared') }[source] || '';
  }

  function channelMessage(channel) {
    const zh = i18n.getLang() === 'zh';
    const provider = channel.source === 'codex' ? 'Codex' : 'agy';
    const claude = channel.source === 'claude_code';
    const messages = {
      ok: t('agyQuotaOk'), pending: t('agyQuotaPending'), partial: t('agyQuotaPartial'),
      missing_cli: t('agyMissing'), cli_error: t('agyCliError'), invalid_response: t('agyInvalid'),
      timeout: zh ? provider + ' 查询超时，等待下一次采集' : provider + ' timed out. Retrying automatically.',
      cli_not_found: zh ? '找不到 Codex，请检查 PATH' : 'Check Codex in PATH',
      no_quota_data: zh ? '未返回额度，请检查 Codex 登录状态' : 'No quota returned. Check Codex sign-in.',
      invalid_data: zh ? '无法读取 Claude Code 状态栏数据' : 'Invalid Claude Code status line',
      waiting_for_claude: zh ? '等待 Claude Code 状态栏上报额度' : 'Waiting for the Claude Code status line',
      stale: claude ? (zh ? '额度已过期，等待 Claude Code 会话更新' : 'Expired. Waiting for Claude Code.')
        : (zh ? '额度已过期，等待下一次采集' : 'Quota expired. Waiting for refresh.'),
      unavailable: zh ? provider + ' 暂不可用，请检查登录状态' : provider + ' unavailable. Check sign-in.',
    };
    return messages[channel.status] || t('agyQuotaUnavailable');
  }

  function renderCollectors() {
    const info = state.telemetry;
    const row = $('agySync');
    const zh = i18n.getLang() === 'zh';
    row.hidden = !!state.is_demo || !info;
    const canEdit = !row.hidden && state.can_configure_antigravity && !state.read_only_client;
    if (!canEdit && $('collectorDialog').open) $('collectorDialog').close();
    if (row.hidden) return;
    $('collectorTitle').textContent = zh ? '自动采集' : 'Auto-sync';
    $('agyToggle').hidden = !canEdit;
    $('agyToggle').textContent = zh ? '管理采集' : 'Manage sources';
    const enabled = Object.values(info.channels).filter(c => c.source !== 'manual');
    const ok = enabled.filter(c => c.status === 'ok').length;
    const parts = [enabled.length ? (zh ? `额度已同步 ${ok}/${enabled.length}` : `Quotas synced ${ok}/${enabled.length}`)
      : (zh ? '额度采集已关闭' : 'Quota sync off')];
    const ag = state.antigravity;
    if (info.settings.models) {
      const key = { ok: 'agyActivityOk', pending: 'agyActivityPending', partial: 'agyActivityPartial',
        unmapped: 'agyUnmapped' }[ag.activity_status];
      parts.push('Antigravity · ' + t(key || 'agyActivityUnavailable'));
      if (ag.unattributed > 0) parts.push(t('agyUnattributed').replace('{n}', ag.unattributed));
    }
    if (info.settings.tasks) parts.push(info.bindings
      ? (zh ? `已读取任务状态 ${info.available}/${info.bindings}` : `Task states read ${info.available}/${info.bindings}`)
      : (zh ? '暂无绑定任务' : 'No linked tasks'));
    $('agyStatus').textContent = parts.join('  ·  ');
  }

  function editCollectors() {
    if (!state?.can_configure_antigravity || state?.is_demo || state?.read_only_client) return;
    const cfg = state.telemetry.settings;
    const zh = i18n.getLang() === 'zh';
    const row = (key, label, hint) => `<label class="collector-row">
      <span>${esc(label)}<small>${esc(hint)}</small></span>
      <input type="checkbox" name="${key}" ${cfg[key] ? 'checked' : ''}></label>`;
    $('collectorHeading').textContent = zh ? '管理自动采集' : 'Manage auto-sync';
    $('saveCollectors').textContent = zh ? '保存并应用' : 'Save and apply';
    $('collectorError').hidden = true;
    $('collectorFields').innerHTML = `<fieldset><legend>${zh ? '额度来源' : 'Quota sources'}</legend>
      ${row('gemini', 'Gemini', zh ? '通过 Antigravity 每分钟更新' : 'Updated every minute by Antigravity')}
      ${row('codex', 'Codex', zh ? '使用本机登录的 Codex 订阅额度' : 'Use the signed-in Codex subscription')}
      ${row('claude', 'Claude', zh ? '单独选择订阅渠道，采集失败时不会切换来源' : 'Choose a subscription. No fallback between pools.')}
      <label>${zh ? 'Claude 额度来源' : 'Claude quota source'}
        <select name="claude_source">
          <option value="claude_code">${zh ? 'Claude Code 独立订阅 · 状态栏' : 'Claude Code subscription · status line'}</option>
          <option value="claude_gpt">Antigravity · ${t('agyShared')}</option>
        </select>
      </label>
    </fieldset><fieldset><legend>${zh ? '运行状态' : 'Activity'}</legend>
      ${row('models', zh ? 'Antigravity 模型活动' : 'Antigravity models', zh ? '从本机会话索引读取模型忙闲，不读取对话正文' : 'Check model activity from local session metadata.')}
      ${row('tasks', zh ? 'Paseo 任务追踪' : 'Paseo task activity', zh ? '仅检查已绑定的会话，保留工具动作摘要' : 'Only linked sessions and tool summaries.')}
    </fieldset>`;
    $('collectorForm').elements.namedItem('claude_source').value = cfg.claude_source;
    $('collectorDialog').showModal();
  }

  function renderQuotas() {
    const nodes = state?.orbit?.nodes || [];
    const lang = i18n.getLang();
    const ro = !!state?.read_only_client;
    const channels = state.telemetry?.channels || {};
    const auto = Object.fromEntries(Object.entries(channels).filter(([, c]) => c.source !== 'manual'));
    const roleSelect = $('quotaForm').elements.namedItem('role');
    for (const option of roleSelect.options) option.disabled = !!auto[option.value];
    if (!roleSelect.value || auto[roleSelect.value]) {
      roleSelect.value = Array.from(roleSelect.options).find(o => !o.disabled)?.value || '';
    }
    $('popoverCalibrate').hidden = ro || !roleSelect.value;
    $('quotaForm').querySelector('button[type=submit]').disabled = $('popoverCalibrate').hidden;
    $('quotaGrid').innerHTML = nodes.map(n => {
      const activity = i18n.activityLabel(n);
      const windowLabel = i18n.quotaWindow(n);
      const channel = auto[n.id];
      const quotaSource = channel ? channelLabel(channel.source) : windowLabel;
      const synced = n.synced_at ? t('agyUpdated').replace('{time}', formatAgo(n.synced_at)) : '';
      const burn = typeof n.burn_rate_pct_per_h === 'number' ? `−${n.burn_rate_pct_per_h.toFixed(1)}%/h` : '—';
      const eta = typeof n.eta_minutes === 'number' ? (n.eta_minutes >= 60 ? `${(n.eta_minutes / 60).toFixed(1)}h` : `${n.eta_minutes}m`) : '—';
      const resetTxt = formatCountdown(n.resets_at);
      const pKey = { normal: 'pressureNormal', warning: 'pressureWarning', critical: 'pressureCritical' }[n.pressure] || 'pressureUnknown';
      const quota = state?.quotas?.[n.id] || {};
      const windows = channel && n.remaining_pct != null ? (quota.windows || []) : [];
      const alert = channel && channel.status !== 'ok' ? channelMessage(channel) : '';
      return `
        <article class="quota-card" style="--card-accent:${esc(n.color)}">
          <div class="quota-head">
            <div class="quota-name">
              <span class="role-orb"></span>
              <strong>${esc(n.name)}</strong>
              <small>${esc(n.provider || (lang === 'zh' ? n.role_zh : n.role_en))}</small>
            </div>
            <span class="pressure-tag" data-pressure="${esc(n.pressure)}">${t(pKey)}</span>
          </div>
          <div class="quota-ring-layout">
            ${svgRing(n.remaining_pct, n.color, n.pressure)}
            <div class="quota-details">
              <div class="quota-stats">
                ${activity ? `
                  <div>${t('agyActivity')}<b data-activity="${esc(n.activity)}">${activity}</b></div>
                  <div>${t('agyWindow')}<b>${esc(windowLabel)}</b></div>
                ` : `
                  <div>${t('burnRate')}<b>${burn}</b></div>
                  <div>${t('eta')}<b>${eta}</b></div>
                `}
                <div>${t('resetIn')}<b>${esc(resetTxt)}</b></div>
                <div>${t('satellites')}<b>${i18n.sessionCount(n)}</b></div>
              </div>
            </div>
          </div>
          <div class="quota-foot">
            <span>${esc(quotaSource)}</span>
            ${channel ? `<span>${esc(synced)}</span>` : ro ? '' : `<button type="button" class="ghost" style="padding:3px 7px" data-edit-quota="${esc(n.id)}">${t('calibrateBtn')}</button>`}
            ${alert ? `<span class="channel-alert">${esc(alert)}</span>` : ''}
          </div>
          ${windows.length ? `<div class="collector-windows">${windows.map(w => `<span>${esc(w.window_label)} · ${esc(w.remaining_pct)}%</span>`).join('')}</div>` : ''}
        </article>
      `;
    }).join('');
  }

  function renderMenuBarPopover() {
    const nodes = state?.orbit?.nodes || [];
    const pending = (state?.decisions || []).filter(d => d.status === 'pending');
    const blockers = pendingBlockers();
    const running = (state?.tasks || []).filter(tk => tk.status === 'in_progress' || tk.status === 'review');
    const roles = state?.config?.roles || {};
    const ro = !!state?.read_only_client;

    // Compact 3-dot pill in the topbar
    $('menuBarSummary').innerHTML = nodes.map(n => {
      const pct = typeof n.remaining_pct === 'number' ? `${Math.round(n.remaining_pct)}%` : '—';
      return `<span class="menubar-mini-dot"><i style="background:${esc(n.color)}"></i>${pct}</span>`;
    }).join('');

    // Popover header
    $('popoverStatus').textContent = pending.length + blockers.length
      ? t('popoverPending').replace('{n}', pending.length + blockers.length)
      : running.length
        ? t('popoverRunning').replace('{n}', running.length)
        : t('popoverReady');
    $('popoverUpdated').textContent = state?.server_time
      ? new Date(state.server_time).toLocaleTimeString(i18n.getLang() === 'zh' ? 'zh-CN' : 'en-GB', { hour: '2-digit', minute: '2-digit' })
      : '';

    // 3 mini SVG rings
    $('popoverRings').innerHTML = nodes.map(n => {
      const burn = typeof n.burn_rate_pct_per_h === 'number' ? `−${n.burn_rate_pct_per_h.toFixed(1)}%/h` : formatCountdown(n.resets_at);
      return `
        <div class="popover-ring-item">
          ${svgRing(n.remaining_pct, n.color, n.pressure)}
          <strong>${esc(n.name)}</strong>
          <small>${esc(i18n.activityLabel(n) || burn)}</small>
          ${i18n.quotaPool(n) ? `<small>${esc(i18n.quotaPool(n))}</small>` : ''}
        </div>
      `;
    }).join('');

    // Top pending decision inside popover
    const decEl = $('popoverDecision');
    if (blockers.length) {
      const task = blockers[0];
      decEl.hidden = false;
      const zh = i18n.getLang() === 'zh';
      decEl.innerHTML = `<strong class="blocker-meta">${esc(blockedCount(blockers.length, zh))}</strong>
        <p>${esc(blockerStep(task, zh))}</p><p>${esc(blockerSummary(task, zh))}</p>${blockerAction(task, zh)}`;
    } else if (pending.length) {
      const top = pending[0];
      decEl.hidden = false;
      decEl.innerHTML = `
        <p style="margin:0 0 8px;font-size:12px;font-weight:600">${esc(top.question)}</p>
        <div class="decision-options">
          ${(top.options || []).slice(0, 3).map(opt => `
            <button type="button" ${ro || state.is_demo ? 'disabled' : ''} data-resolve-decision="${esc(top.decision_id)}" data-choice="${esc(opt)}" style="font-size:11px;padding:4px 8px">${esc(opt)}</button>
          `).join('')}
        </div>
      `;
    } else {
      decEl.hidden = true;
    }

    // Active running tasks with charge-bar background
    $('popoverTasks').innerHTML = running.length
      ? running.slice(0, 5).map(tk => {
          const color = roles[tk.owner]?.color || '#22d3ee';
          const pct = Math.max(8, Math.min(100, Number(tk.progress) || 50));
          return `
            <button type="button" class="popover-task-row" style="--row-color:${esc(color)}" data-inspect-task="${esc(tk.task_id)}">
              ${tk.workflow ? '' : `<i class="charge-bg" style="width:${pct}%"></i>`}
              <span class="popover-task-title">${esc(tk.title)}</span>
              <b class="popover-task-pct">${tk.workflow ? esc(workflowLabel(tk.workflow)) : pct + '%'}</b>
            </button>
          `;
        }).join('')
      : blockers.length ? '' : `<p class="empty-note" style="margin:0">${t('popoverNoTasks')}</p>`;
  }

  const { needsResponse, step: blockerStep, count: blockedCount } = window.TriBodyBlockers;
  const pendingBlockers = () => window.TriBodyBlockers.list(state);
  const blockerSummary = (task, zh) => window.TriBodyBlockers.summary(state, task, zh);
  const baseTitle = document.title;
  let lastNotice = '';

  function blockerAction(task, zh) {
    return workflowActions(task, zh) ||
      `<button type="button" data-inspect-task="${esc(task.task_id)}">${t('inspectBtn')}</button>`;
  }

  function renderBlockerNotice(blockers, zh) {
    const notice = $('blockerNotice');
    const jump = $('blockerJump');
    const count = blockedCount(blockers.length, zh);
    jump.hidden = notice.hidden = !blockers.length;
    const title = blockers.length ? count + ' · ' + baseTitle : baseTitle;
    if (document.title !== title) document.title = title;
    if (jump.textContent !== count) jump.textContent = count;
    const cards = blockers.map(task => {
      const w = task.workflow;
      const label = w && workflowLabel(w);
      const heading = zh ? '任务阻塞' : 'Blocked';
      const age = task.updated_at ? new Date(task.updated_at).toLocaleString(zh ? 'zh-CN' : 'en-GB',
        { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' }) : '';
      return `<div class="blocker-row">
        <div class="blocker-copy">
          <div class="blocker-meta"><strong>${heading}${label && label !== heading ? ' · ' + esc(label) : ''}</strong>
            <span>${esc(blockerStep(task, zh))}</span>
            ${age ? `<time>${zh ? '更新于' : 'Updated'} ${esc(age)}</time>` : ''}
          </div>
          <b>${esc(task.title)}</b>
          <p>${esc(blockerSummary(task, zh))}</p>
        </div>
        ${blockerAction(task, zh)}
      </div>`;
    });
    const more = cards.length > 1 ? `<details><summary>${zh ? '其余阻塞任务' : 'More blocked tasks'} · ${cards.length - 1}</summary>${cards.slice(1).join('')}</details>` : '';
    const html = (cards[0] || '') + more;
    // Keep keyboard focus and expanded rows intact on the five-second poll.
    if (html === lastNotice) return;
    const expanded = notice.querySelector('details')?.open;
    lastNotice = html;
    notice.innerHTML = html;
    if (expanded && more) notice.querySelector('details').open = true;
    $('blockerAnnouncement').textContent = blockers.length
      ? count + ' · ' + blockerStep(blockers[0], zh) + ' · ' + blockerSummary(blockers[0], zh)
      : (zh ? '当前无阻塞任务' : 'No blocked tasks');
  }

  $('blockerJump').onclick = () => {
    toggleMenuBar(false);
    const notice = $('blockerNotice');
    const more = notice.querySelector('details');
    if (more) more.open = true;
    notice.focus({ preventScroll: true });
    window.scrollTo(0, 0);
  };

  function renderDecisions() {
    const list = (state?.decisions || []).filter(d => d.status === 'pending');
    const ro = !!state?.read_only_client;
    const zh = i18n.getLang() === 'zh';
    const blockers = pendingBlockers();
    renderBlockerNotice(blockers, zh);
    if (!list.length && !blockers.length) {
      $('decisionsList').innerHTML = `<p class="empty-note">${t('decisionsEmpty')}</p>`;
      return;
    }
    $('decisionsList').innerHTML = blockers.map(task => `
      <div class="decision-card blocker-card">
        <div class="blocker-meta">${esc(blockerStep(task, zh))}</div>
        <p>${esc(task.title)}</p>
        <p>${esc(blockerSummary(task, zh))}</p>
        <div class="decision-options">${workflowActions(task, zh)}
          <button type="button" data-inspect-task="${esc(task.task_id)}">${t('inspectBtn')}</button>
        </div>
      </div>`).join('') + list.map(d => `
      <div class="decision-card">
        <p>${esc(d.question)}</p>
        <div class="decision-options">
          ${(d.options || []).map(opt => {
            const isRec = opt === d.recommended;
            return `<button type="button" ${ro || state.is_demo ? 'disabled' : ''} class="${isRec ? 'rec' : ''}" data-resolve-decision="${esc(d.decision_id)}" data-choice="${esc(opt)}">${esc(opt)}${isRec ? ` · ${t('recommended')}` : ''}</button>`;
          }).join('')}
        </div>
      </div>
    `).join('');
  }

  function renderFilters() {
    const tasks = state?.tasks || [];
    const counts = {
      all: tasks.length,
      in_progress: tasks.filter(x => x.status === 'in_progress').length,
      review: tasks.filter(x => x.status === 'review').length,
      done: tasks.filter(x => x.status === 'done').length,
      blocked: tasks.filter(x => x.status === 'blocked').length,
    };
    const statusSpecs = [
      ['all', `${t('filterAll')} ${counts.all}`],
      ['in_progress', `${state?.is_demo ? t('filterRunning') : (i18n.getLang() === 'zh' ? '任务进行中' : 'Tasks in progress')} ${counts.in_progress}`],
      ['review', `${t('filterReview')} ${counts.review}`],
      ...(counts.blocked ? [['blocked', `${t('statusBlocked')} ${counts.blocked}`]] : []),
      ['done', `${t('filterDone')} ${counts.done}`],
    ];
    $('statusFilters').innerHTML = statusSpecs.map(([val, lbl]) =>
      `<button type="button" data-status-chip="${val}" aria-pressed="${filterStatus === val}">${esc(lbl)}</button>`
    ).join('');

    const nodes = state?.orbit?.nodes || [];
    $('roleFilters').innerHTML = [
      `<button type="button" data-filter-chip="" aria-pressed="${filterRole === ''}">${t('filterAll')}</button>`,
      ...nodes.map(n => `<button type="button" data-filter-chip="${esc(n.id)}" aria-pressed="${filterRole === n.id}">${esc(n.name)}</button>`),
    ].join('');
  }

  function workflowLabel(w) {
    const zh = i18n.getLang() === 'zh';
    if (w.work?.status === 'permission') {
      if (w.work.check === 'requested') return zh ? '等待主会话核对权限' : 'Awaiting permission check';
      if (w.work.check === 'claimed') return zh ? '主会话已接单核对权限' : 'Permission check claimed';
      return zh ? '需要外部授权' : 'External approval required';
    }
    if (w.work) return zh ? w.work.label : ({
      environment: 'Environment unavailable', login: 'Waiting for login',
      pending: 'Work pending', preparing: 'Checking environment', waiting: 'Awaiting owner', active: 'Owner assigned',
    })[w.work.status];
    if (w.state === 'blocked' && w.blocker?.kind === 'approval') {
      if (w.blocker.decision === 'approve') return zh ? '已记录授权' : 'Approval recorded';
      return w.blocker.decision ? (zh ? '未授权' : 'Not approved') : (zh ? '待授权' : 'Approval required');
    }
    if (w.state === 'queued' && w.waiting_for?.length) {
      return zh ? `等待 ${w.waiting_for.length} 项前置验收` : `Waiting on ${w.waiting_for.length} prerequisites`;
    }
    if (w.state === 'queued' && w.retry) {
      const time = new Date(w.retry.at * 1000).toLocaleTimeString();
      if (Date.now() >= w.retry.at * 1000) return zh ? '已排队重试' : 'Retry queued';
      return zh ? `等待重试 · ${time} · 无需操作` : `Retry at ${time} · No action needed`;
    }
    const labels = {
      advise: ['Opus 评审中', 'Opus review'],
      queued: ['排队中', 'Queued'], planned: ['计划待确认', 'Plan ready'],
      owner_wait: ['等待主会话接单', 'Waiting for owner'], owner_active: ['主会话已接单', 'Claimed by owner'],
      paused: ['已暂停', 'Paused'], blocked: ['等待处理', 'Blocked'],
      interrupted: ['中断待核对', 'Interrupted'], advisor: ['等待顾问意见', 'Advisor required'],
      quota: ['等待额度恢复', 'Waiting for quota'], done: ['已验收', 'Accepted'],
      stopped: ['等待复盘', 'Rework limit reached'], plan: ['规划中', 'Planning'],
      execute: ['执行中', 'Executing'], verify: ['验证中', 'Testing'], review: ['复核中', 'Reviewing'],
      pausing: ['本步结束后暂停', 'Pausing after step'],
    };
    return labels[w.pause ? 'pausing' : w.state === 'running' ? w.stage : w.state][zh ? 0 : 1];
  }

  function workflowActions(task, zh) {
    const w = task.workflow;
    if (!w || !state.workflow_controls || w.pause || ['done', 'stopped'].includes(w.state)) return '';
    if (needsResponse(w)) {
      if (w.work?.status === 'preparing') return '';
      const label = w.work ? ({
        active: ['查看交接', 'View handoff'], waiting: ['查看交接', 'View handoff'],
        permission: w.work.check ? ['查看核对进度', 'View check'] : ['处理授权阻塞', 'Review approval issue'],
        environment: ['处理环境问题', 'Check environment'],
        login: ['核对登录', 'Check login'], pending: ['补充执行结果', 'Provide results'],
      }[w.work.status] || ['处理阻塞', 'Resolve blocker']) : {
        approval: w.blocker?.decision === 'approve' ? ['查看交接', 'View handoff'] : ['查看授权申请', 'Review request'],
        login: ['核对登录', 'Check login'], evidence: ['补充结果', 'Provide results'],
        advisor: ['提供顾问意见', 'Give advice'], interrupted: ['核对进度', 'Check progress'],
        verify: ['重新验收', 'Recheck'], clarify: ['补充要求', 'Clarify'],
      }[w.blocker?.kind] || ['处理阻塞', 'Resolve blocker'];
      const retry = w.wake?.retry ? `<button type="button" data-workflow-id="${esc(task.task_id)}"
        data-action="retry-wake">${zh ? '重新唤醒' : 'Retry wake'}</button>` : '';
      return `<button type="button" class="primary resolve-blocker" data-workflow-id="${esc(task.task_id)}" data-action="respond" aria-haspopup="dialog">${label[zh ? 0 : 1]}</button>` + retry;
    }
    const pause = ['running', 'queued', 'quota'].includes(w.state);
    const label = pause ? (zh ? '暂停' : 'Pause') : w.state === 'planned' ?
      (zh ? '确认执行' : 'Run plan') : (zh ? '继续' : 'Resume');
    const cancel = w.pending_request
      ? `<button type="button" data-workflow-id="${esc(task.task_id)}" data-action="withdraw">${zh ? '撤回授权' : 'Withdraw approval'}</button>` : '';
    return `<button type="button" data-workflow-id="${esc(task.task_id)}" data-action="${pause ? 'pause' : 'resume'}">${label}</button>` + cancel;
  }

  function workflowDetail(task, zh) {
    const w = task.workflow;
    const evidence = w.checks?.results || [];
    return `<section class="activity-section">
      <h3>${esc(workflowLabel(w))}${w.total ? ` · ${w.count}/${w.total} ${zh ? '步骤完成' : 'steps completed'}` : ''}</h3>
      ${w.source ? `<p class="activity-help">${esc(w.source.kind)} · ${esc(w.source.id)}</p>` : ''}
      ${w.worktree ? `<p class="activity-help" style="overflow-wrap:anywhere">${zh ? '独立工作树' : 'Worktree'} · ${esc(w.worktree.branch)}<br>${esc(w.worktree.path)}</p>` : ''}
      ${w.depends_on ? `<p class="activity-help">${zh ? '前置任务' : 'Prerequisites'} · ${w.depends_on.map(id => {
        const dep = state.tasks.find(x => x.task_id === id);
        const pending = w.waiting_for?.find(x => x.task_id === id);
        return esc([id, dep?.title, pending ? (dep ? workflowLabel(dep.workflow) : (zh ? '未接入' : 'Missing')) : '✓'].join(' '));
      }).join('<br>')}</p>` : ''}
      <div class="task-meta">${esc(w.linked_task)} ${esc(w.provider)} ${esc(w.run_id)}</div>
      ${w.hub_fallback ? `<p class="activity-help">${zh ? 'Antigravity 不可用，本任务由 Codex 接替中枢。' : 'Antigravity unavailable. Codex is coordinating this task.'}</p>` : ''}
      <div class="task-actions">${workflowActions(task, zh)}</div>
      ${(w.advice || []).map(a => `<p class="workflow-reason"><strong>${esc(a.model)} · ${esc(a.gate)}</strong><br>${esc(a.summary)}</p>`).join('')}
      ${[needsResponse(w) ? blockerSummary(task, zh) : w.reason, w.feedback, w.result].filter(Boolean).map(s => `<p class="workflow-reason">${esc(s)}</p>`).join('')}
      <ol class="workflow-steps">${(w.steps || []).map((s, i) =>
        `<li ${i === w.count ? 'aria-current="step"' : ''}>${i < w.count ? '✓ ' : ''}${w.routes ? (w.routes[i] === 'read' ? (zh ? '中枢只读 · ' : 'Hub read · ') : 'Codex · ') : ''}${esc(s)}
        ${w.completed[i] ? `<small>${esc(w.completed[i])}</small>` : ''}</li>`).join('')}</ol>
      ${evidence.map(r => `<p>${r.ok ? '✓' : '×'} ${esc(r.command)}</p>`).join('')}
    </section>`;
  }

  function runtimeInfo(task) {
    const activity = state?.task_activity?.[task.workflow?.linked_task || task.task_id];
    const zh = i18n.getLang() === 'zh';
    const status = activity?.runtime_status || 'unlinked';
    const labels = {
      unlinked: ['未接入运行事件', 'No runtime connection'],
      running: ['Agent 正在运行', 'Agent running'],
      idle: ['Agent 空闲', 'Agent idle'],
      closed: ['会话已关闭', 'Session closed'],
      stopped: ['Agent 已停止', 'Agent stopped'],
      waiting_permission: ['等待授权', 'Waiting for permission'],
      waiting: ['等待输入', 'Waiting for input'],
      initializing: ['会话启动中', 'Starting session'],
      error: ['会话出错', 'Session error'],
      disabled: ['运行观察已关闭', 'Observer disabled'],
      unknown: ['运行状态未知', 'Runtime state unknown'],
    };
    const observed = (labels[status] || labels.unknown)[zh ? 0 : 1];
    return { activity, status, observed, label: task.workflow ? workflowLabel(task.workflow) : observed };
  }

  function activitySummary(event) {
    const zh = i18n.getLang() === 'zh';
    const verbs = { read: ['读取文件', 'Read file'], write: ['写入文件', 'Write file'], edit: ['修改文件', 'Edit file'], shell: ['执行命令', 'Run command'], tool: ['调用工具', 'Use tool'] };
    return `${(verbs[event.action] || verbs.tool)[zh ? 0 : 1]} · ${event.target || event.tool}`;
  }

  function renderTasks() {
    const roles = state?.config?.roles || {};
    const q = filterQuery.trim().toLowerCase();
    const ro = !!state?.read_only_client;
    const tasks = (state?.tasks || []).filter(task => {
      if (filterStatus !== 'all' && task.status !== filterStatus) return false;
      if (filterRole && task.owner !== filterRole) return false;
      if (q && !`${task.title} ${task.project} ${task.notes} ${task.task_id} ${task.workflow?.linked_task || ''}`.toLowerCase().includes(q)) return false;
      return true;
    });
    $('taskCount').textContent = `${tasks.length}`;
    if (!tasks.length) {
      $('tasksList').innerHTML = `<p class="empty-note">${t('tasksEmpty')}</p>`;
      return;
    }

    const statusLabel = s => ({
      in_progress: t('statusInProgress'),
      review: t('statusReview'),
      done: t('statusDone'),
      blocked: t('statusBlocked'),
    }[s] || s);

    const stageLabel = s => ({
      intake: t('stageIntake'),
      plan: t('stagePlan'),
      execute: t('stageExecute'),
      review: t('stageReview'),
      done: t('stageDone'),
    }[s] || s || '');

    $('tasksList').innerHTML = tasks.map(task => {
      const rInfo = roles[task.owner] || {};
      const color = rInfo.color || '#22d3ee';
      const pct = Math.max(0, Math.min(100, Number(task.progress) || 0));
      const canMutate = !task.workflow && !ro && !state.is_demo && task.status !== 'done';
      const w = task.workflow;
      const runtime = runtimeInfo(task);
      const zh = i18n.getLang() === 'zh';
      const badge = task.status === 'blocked' && runtime.label !== t('statusBlocked')
        ? t('statusBlocked') + ' · ' + runtime.label : runtime.label;
      const activity = runtime.activity;
      const last = activity?.events?.slice(-1)[0];
      return `
        <article class="task-row" data-status="${esc(task.status)}" style="--task-color:${esc(color)}">
          ${w ? '' : `<div class="task-charge-strip" style="width:${pct}%"></div>`}
          <div class="task-top">
            <div class="task-title-wrap">
              <span class="task-dot"></span>
              <span class="task-title">${esc(task.title)}</span>
            </div>
            <span class="badge" data-status="${esc(task.status)}">${state.is_demo ? `${esc(statusLabel(task.status))} · ${pct}%` : esc(badge)}</span>
          </div>
          <div class="task-meta">
            ${w?.linked_task ? `<span>${esc(w.linked_task)}</span>` : ''}
            <span>${esc(task.task_id)}</span>
            ${w?.source ? `<span>${w.source.kind === 'jira' ? 'Jira' : (zh ? '飞书' : 'Feishu')} · ${esc(w.source.id)}</span>` : ''}
            <span>${esc(rInfo.name || task.owner)}</span>
            <span>${esc(task.project)}</span>
            <span>${esc(task.track)}</span>
            <span>${esc(stageLabel(task.stage))}</span>
            ${w && w.total ? `<span>${w.count}/${w.total} ${zh ? '步骤完成' : 'steps completed'}</span>` : ''}
            ${state.is_demo || w ? '' : `<span>${zh ? '任务上报' : 'Reported'}: ${esc(statusLabel(task.status))} · ${pct}%</span>`}
            <span>${formatAgo(task.updated_at)}</span>
            ${task.rework_count ? `<span>R${task.rework_count}</span>` : ''}
            ${task.receipt_verified === true ? '<span>SHA-256 ✓</span>' : ''}
          </div>
          ${w ? `<div class="task-runtime">${esc(needsResponse(w) ? blockerSummary(task, zh) : w.reason || w.result || w.steps?.[w.count] || w.provider)}</div>` : ''}
          ${state.is_demo || (w && !activity) ? '' : `<div class="task-runtime">
            ${activity ? `<strong>${w ? esc(runtime.observed) + ' · ' : ''}${esc(activity.provider || 'Paseo')} ${esc(activity.model || '')}</strong><span>${zh ? '状态检查' : 'Checked'}: ${formatAgo(activity.checked_at)}</span>` : `<span>${zh ? '尚未关联真实会话，上报进度不代表 Agent 正在执行。' : 'Reported progress does not confirm an active agent session.'}</span>`}
            ${last ? `<span>${zh ? '最近工具动作' : 'Latest tool action'}: ${esc(activitySummary(last))}</span>` : ''}
          </div>`}
          ${task.notes ? `<p class="task-notes">${esc(task.notes)}</p>` : ''}
          <div class="task-actions">
            <button type="button" data-inspect-task="${esc(task.task_id)}">${t('inspectBtn')}</button>
            ${workflowActions(task, zh)}
            ${canMutate && task.status === 'blocked' ? `<button type="button" data-task-status="${esc(task.task_id)}" data-next="in_progress">${zh ? '解除阻塞（仅更新记录）' : 'Unblock record only'}</button>` : ''}
            ${canMutate && task.status !== 'review' ? `<button type="button" data-task-status="${esc(task.task_id)}" data-next="review">${t('markReview')}</button>` : ''}
            ${canMutate ? `<button type="button" data-task-rework="${esc(task.task_id)}">${t('markRework')}</button>` : ''}
            ${canMutate ? `<button type="button" data-task-status="${esc(task.task_id)}" data-next="done">${t('markDone')}</button>` : ''}
          </div>
        </article>
      `;
    }).join('');
  }

  function openTaskDetail(taskId) {
    const task = (state?.tasks || []).find(x => x.task_id === taskId);
    if (!task) return;
    inspectedTask = task;
    const roles = state?.config?.roles || {};
    const zh = i18n.getLang() === 'zh';
    const runtime = runtimeInfo(task);
    const activity = runtime.activity;
    const statuses = { completed: ['已完成', 'Completed'], failed: ['失败', 'Failed'], running: ['执行中', 'Running'], pending: ['等待', 'Pending'], cancelled: ['已取消', 'Cancelled'], canceled: ['已取消', 'Cancelled'], unknown: ['未知', 'Unknown'] };
    const tools = activity?.events || [];
    const activityHtml = state.is_demo || (task.workflow && !activity) ? '' : `<section class="activity-section">
      <h3>${zh ? 'Agent 实际运行状态' : 'Actual agent state'}</h3>
      <p><strong>${esc(runtime.observed)}</strong>${activity ? ` · ${esc(activity.provider || 'Paseo')} ${esc(activity.model || '')}` : ''}</p>
      ${activity ? `<div class="task-meta"><span>${zh ? '来源' : 'Source'}: Paseo</span><span>${zh ? '会话' : 'Session'}: ${esc((activity.agent_id || '').slice(0, 8))}</span><span>${zh ? '状态检查' : 'Checked'}: ${formatAgo(activity.checked_at)}</span><span>${zh ? '会话最后活动' : 'Session last active'}: ${formatAgo(activity.last_activity_at)}</span></div>` : ''}
      <p class="activity-help">${activity ? (zh ? '这是关联会话的真实工具记录，可能包含同一会话中的其他工作。空闲或工具执行成功不等于任务已验收。' : 'Observed tools belong to the linked session, which may include other work. An idle agent or successful tool does not mean the task is verified.') : (zh ? '尚未关联真实 Agent 会话。任务阶段和百分比来自上报，不是实时执行证据。' : 'No agent session is linked. Reported stages and percentages are not runtime evidence.')}</p>
      ${activity?.enabled && (activity.stale || !activity.available) ? `<p class="activity-help">${zh ? '观察源暂不可用或数据已过期；下方仅显示最后保存的历史。' : 'Source unavailable or stale; showing saved history only.'}</p>` : ''}
      <h3>${zh ? '最近工具活动' : 'Recent tool activity'}</h3>
      <p class="activity-help">${zh ? '仅显示动作与目标摘要，不显示文件正文、完整参数和工具输出。来源未提供动作时间时，按原始顺序展示。' : 'Action and target summaries only; file contents, full arguments and outputs are omitted. Items without timestamps retain source order.'}</p>
      ${tools.length ? `<ol class="activity-list">${tools.slice().reverse().map((event, index) => `<li><div class="feed-meta"><span>${event.at ? esc(new Date(event.at).toLocaleTimeString()) : `#${tools.length-index}`}</span><span>${esc((statuses[event.status] || statuses.unknown)[zh ? 0 : 1])}</span></div><p>${esc(activitySummary(event))}</p><small>${esc(event.tool)}</small></li>`).join('')}</ol>` : `<p class="empty-note">${zh ? '尚无工具活动记录' : 'No tool activity observed'}</p>`}
    </section>`;
    $('detailHeading').textContent = `${task.task_id} · ${task.title}`;
    const evHtml = (task.events || []).length
      ? `<ul class="feed-list">${task.events.slice().reverse().map(ev => `<li><div class="feed-meta"><span>${esc((ev.at || '').slice(11, 19))}</span></div><p>${esc(ev.detail)}</p></li>`).join('')}</ul>`
      : '<p class="empty-note">—</p>';
    $('taskDetailBody').innerHTML = `
      <div class="task-meta" style="margin-bottom:10px">
        <span>${esc(roles[task.owner]?.name || task.owner)}</span>
        <span>${esc(task.project)}</span>
        <span>${esc(task.track)}</span>
        ${task.workflow ? '' : `<span>${task.progress ?? 0}%</span>`}
      </div>
      ${task.notes ? `<p style="font-size:13px;line-height:1.5;margin:0 0 12px">${esc(task.notes)}</p>` : ''}
      ${task.workflow ? workflowDetail(task, zh) : ''}
      ${activityHtml}
      <h3 style="font-size:12px;color:var(--ink-3);margin:0 0 8px">${t('detailEvents')}</h3>
      ${evHtml}
    `;
    if (!$('taskDetailDialog').open) {
      $('taskDetailDialog').showModal();
      $('detailHeading').focus({ preventScroll: true });
      $('taskDetailDialog').scrollTop = 0;
    }
  }

  function renderFeeds() {
    const roles = state?.config?.roles || {};
    const dispatches = state?.dispatches || [];
    $('dispatchesFeed').innerHTML = dispatches.length
      ? dispatches.slice(0, 10).map(ev => `
          <li>
            <div class="feed-meta">
              <span>${esc(roles[ev.source]?.name || ev.source)} → ${esc(roles[ev.target]?.name || ev.target)} · ${esc(ev.kind)}</span>
              <span>${esc((ev.at || '').slice(11, 19))}</span>
            </div>
            <p>${esc(ev.summary)}</p>
          </li>
        `).join('')
      : `<li class="empty-note">${t('dispatchesEmpty')}</li>`;

    const budget = state?.routing?.gate_budget || { remaining: 0, limit: 3 };
    $('gatesBudget').textContent = `${t('gatesBudget')}: ${budget.unlimited ? '∞' : `${budget.remaining}/${budget.limit}`}`;
    const gates = state?.gates || [];
    $('gatesFeed').innerHTML = gates.length
      ? gates.slice(0, 8).map(g => `
          <li>
            <div class="feed-meta">
              <span>${esc(g.gate)}</span>
              <span>${esc((g.at || '').slice(11, 19))}</span>
            </div>
            <p>${esc(g.reason || g.event_id)}</p>
          </li>
        `).join('')
      : `<li class="empty-note">${t('gatesEmpty')}</li>`;
  }

  function renderRoleCustomizer() {
    const roles = state?.config?.roles || {};
    const form = $('rolesForm');
    if (form.dataset.bound === '1' && document.activeElement?.closest('#rolesForm')) return;
    form.innerHTML = ['hub', 'executor', 'advisor'].map(id => {
      const r = roles[id] || {};
      return `
        <div class="role-edit-card">
          <div class="quota-name">
            <span class="role-orb" style="background:${esc(r.color || '#3B82F6')}"></span>
            <strong>${id.toUpperCase()}</strong>
          </div>
          <label>${t('fieldName')}<input name="${id}_name" value="${esc(r.name || id)}"></label>
          <label>${t('fieldProvider')}<input name="${id}_provider" value="${esc(r.provider || '')}"></label>
        </div>
      `;
    }).join('');
    form.dataset.bound = '1';
  }

  function renderStatusBar() {
    const pill = $('statusPill');
    const demoBtn = $('demoToggle');
    const isDemo = !!state?.is_demo;
    const ro = !!state?.read_only_client;
    pill.dataset.mode = isDemo ? 'demo' : 'live';
    $('statusText').textContent = isDemo ? t('statusDemo') : t('statusLive');
    $('readOnlyPill').hidden = !ro;
    $('newTaskBtn').hidden = ro;
    demoBtn.disabled = ro || !!state?.workflow_projects;
    demoBtn.setAttribute('aria-pressed', String(isDemo));
    demoBtn.textContent = isDemo ? t('btnDemoOn') : t('btnDemoOff');
  }

  function renderAll() {
    renderStatusBar();
    renderDecisions();
    if (requestedBlocker && state.workflow_controls && !state.is_demo) {
      const target = pendingBlockers().find(t => t.workflow?.blocker &&
        (t.task_id === requestedBlocker || t.workflow.linked_task === requestedBlocker));
      requestedBlocker = null;
      if (target && !document.querySelector('dialog[open]')) openBlocker(target);
    }
    renderRouting();
    renderCollectors();
    renderQuotas();
    renderMenuBarPopover();
    renderFilters();
    renderTasks();
    if ($('taskDetailDialog').open && inspectedTask) openTaskDetail(inspectedTask.task_id);
    renderFeeds();
    renderRoleCustomizer();
    orbitScene.update(state?.orbit);
  }

  async function loadTokens() {
    try {
      const data = await api(`/api/tokens?days=${tokenDays}`);
      const hasData = (data.series || []).length > 0 && (data.totals?.total || 0) > 0;
      $('usageEmpty').hidden = hasData;
      $('usageCharts').hidden = !hasData;
      if (!hasData) return;

      const roles = state?.config?.roles || {};
      const ids = ['hub', 'executor', 'advisor'];
      const colors = {
        hub: roles.hub?.color || '#3B82F6',
        executor: roles.executor?.color || '#10A37F',
        advisor: roles.advisor?.color || '#D97757',
      };
      const names = {
        hub: roles.hub?.name || 'Hub',
        executor: roles.executor?.name || 'Executor',
        advisor: roles.advisor?.name || 'Advisor',
      };

      let angle = -Math.PI / 2;
      const arcs = ids.map(id => {
        const sweep = 2 * Math.PI * (data.shares[id] || 0);
        const start = angle;
        angle += sweep;
        if (sweep < 0.01) return '';
        const trim = Math.min(sweep * 0.4, 0.05);
        const a0 = start + trim;
        const a1 = angle - trim;
        const pt = a => `${(100 + 80 * Math.cos(a)).toFixed(2)} ${(100 + 80 * Math.sin(a)).toFixed(2)}`;
        return `<path d="M ${pt(a0)} A 80 80 0 ${a1 - a0 > Math.PI ? 1 : 0} 1 ${pt(a1)}" fill="none" stroke="${colors[id]}" stroke-width="18" stroke-linecap="round"/>`;
      }).join('');

      $('donutWrap').innerHTML = `
        <h3>${t('usageShare')}</h3>
        <svg viewBox="0 0 200 200" width="200" height="200">
          ${arcs}
          <text x="100" y="96" class="sum">${compact(data.totals.total)}</text>
          <text x="100" y="118" class="sub">${data.days}d ${t('totalLabel')}</text>
        </svg>
        <div class="legend-list">
          ${ids.map(id => `
            <div class="legend-row">
              <span><i style="background:${colors[id]}"></i>${esc(names[id])}</span>
              <b>${compact(data.totals[id])} (${((data.shares[id] || 0) * 100).toFixed(1)}%)</b>
            </div>
          `).join('')}
        </div>
      `;

      const series = data.series || [];
      const w = Math.max(480, series.length * 36 + 60);
      const left = 48;
      const step = (w - left - 12) / Math.max(1, series.length);
      const maxVal = Math.max(1, ...series.map(r => r.total || 0));
      const grid = [0, 0.5, 1].map(f => `<path d="M ${left} ${190 - f * 170} H ${w - 10}"/><text x="4" y="${194 - f * 170}">${compact(maxVal * f)}</text>`).join('');
      const bars = series.map((r, idx) => {
        const x = left + (idx + 0.5) * step;
        const bw = Math.min(26, step * 0.58);
        let y = 190;
        const segs = ids.map(id => {
          const h = 170 * (r[id] || 0) / maxVal;
          y -= h;
          return h > 0.5 ? `<rect x="${(x - bw / 2).toFixed(1)}" y="${y.toFixed(1)}" width="${bw.toFixed(1)}" height="${Math.max(1, h - 1).toFixed(1)}" rx="2" fill="${colors[id]}"/>` : '';
        }).join('');
        return `<g>${segs}<text x="${x.toFixed(1)}" y="208" text-anchor="middle">${esc(r.label)}</text></g>`;
      }).join('');

      $('barsWrap').innerHTML = `
        <h3>${t('usageDaily')}</h3>
        <svg viewBox="0 0 ${w} 220" width="100%" height="220">
          <g class="grid">${grid}</g>
          ${bars}
        </svg>
      `;
    } catch {}
  }

  async function openLanModal() {
    $('lanBody').innerHTML = `<p class="empty-note">${t('statusConnecting')}</p>`;
    $('lanDialog').showModal();
    try {
      const info = await api('/api/remote-info');
      if (!info.lan_enabled) {
        $('lanBody').innerHTML = `
          <p style="font-size:13px;margin:8px 0">${t('lanLocalOnly')}</p>
          <code class="code-snippet">bash scripts/start.sh --lan --read-only-lan</code>
          <p class="empty-note">${t('lanFirewall')}</p>
          <code class="code-snippet">scripts\\start.cmd -Lan -ReadOnlyLan -Open</code>
        `;
        return;
      }
      const rows = [
        ...info.urls.map(u => ({ label: 'Cockpit', url: u })),
        ...info.orbit_urls.map(u => ({ label: '3D Orbit', url: u })),
      ];
      $('lanBody').innerHTML = `
        <p style="font-size:13px;margin:8px 0">${t('lanActiveNote')}</p>
        <p class="empty-note">${t('lanFirewall')}</p>
        ${rows.map(r => `
          <div class="lan-url-row">
            <span><strong>${r.label}</strong> · ${esc(r.url)}</span>
            <button type="button" data-copy-text="${esc(r.url)}">${t('lanCopy')}</button>
          </div>
        `).join('')}
        <p class="empty-note" style="margin-top:10px">${info.read_only_lan ? t('lanReadOnlyOn') : t('lanReadOnlyOff')}</p>
      `;
    } catch (e) {
      $('lanBody').innerHTML = `<p class="empty-note">${esc(e.message)}</p>`;
    }
  }

  function renderCmdResults() {
    const raw = $('cmdQuery').value.trim().toLowerCase();
    const isAction = raw.startsWith('>');
    const needle = (isAction ? raw.slice(1) : raw).trim();
    const actions = [
      ['> Toggle Menu-Bar HUD (M)', () => toggleMenuBar()],
      ['> Toggle Demo / Live Mode (D)', () => $('demoToggle').click()],
      ['> Switch Theme (T)', () => $('themeBtn').click()],
      ['> Open iPad / LAN Supervision', () => openLanModal()],
      ['> Open Fullscreen 3D Orbit', () => window.open('/orbit', '_blank')],
      ...($('popoverCalibrate').hidden ? [] : [['> Calibrate Role Quota', () => $('quotaDialog').showModal()]]),
      ['> New Task (N)', () => $('newTaskBtn').click()],
    ];
    const tasks = (state?.tasks || []).map(tk => [`${tk.task_id} · ${tk.title}`, () => openTaskDetail(tk.task_id)]);
    const pool = isAction ? actions : [...tasks, ...actions];
    cmdItems = pool.filter(([label]) => !needle || label.toLowerCase().includes(needle)).slice(0, 12);
    $('cmdResults').innerHTML = cmdItems.length
      ? cmdItems.map(([label], idx) => `<button type="button" data-cmd-idx="${idx}">${esc(label)}</button>`).join('')
      : `<p class="empty-note">${t('cmdNoMatch')}</p>`;
  }

  function toggleMenuBar(force) {
    const pop = $('menuBarPopover');
    const open = force !== undefined ? force : pop.hidden;
    pop.hidden = !open;
    $('menuBarBtn').setAttribute('aria-expanded', String(open));
  }

  async function refresh() {
    clearTimeout(pollTimer);
    if (document.hidden) return;
    try {
      state = await api(`/api/state?lang=${encodeURIComponent(i18n.getLang())}`);
      renderAll();
      if (activeTab === 'usage') loadTokens();
    } catch {
      $('statusPill').dataset.mode = 'offline';
      $('statusText').textContent = t('statusOffline');
      orbitScene.offline();
    } finally {
      if (!document.hidden) {
        pollTimer = setTimeout(refresh, state?.antigravity?.enabled ? 2000 : 5000);
      }
    }
  }

  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      clearTimeout(pollTimer);
    } else {
      refresh();
    }
  });

  // Event bindings
  $('menuBarBtn').onclick = e => { e.stopPropagation(); toggleMenuBar(); };
  document.addEventListener('click', e => {
    if (!$('menuBarPopover').hidden && !e.target.closest('.menubar-wrap')) toggleMenuBar(false);
  });
  $('popoverRefresh').onclick = () => { refresh(); showToast(t('statusLive')); };
  $('popoverCalibrate').onclick = () => { toggleMenuBar(false); $('quotaDialog').showModal(); };

  $('lanBtn').onclick = openLanModal;
  $('cmdBtn').onclick = () => { $('cmdQuery').value = ''; renderCmdResults(); $('cmdDialog').showModal(); $('cmdQuery').focus(); };
  $('cmdQuery').oninput = renderCmdResults;
  $('cmdResults').onclick = e => {
    const b = e.target.closest('[data-cmd-idx]');
    if (!b) return;
    $('cmdDialog').close();
    cmdItems[Number(b.dataset.cmdIdx)]?.[1]?.();
  };

  document.querySelectorAll('[data-set-lang]').forEach(btn => { btn.onclick = () => { i18n.setLang(btn.dataset.setLang); refresh(); }; });
  window.addEventListener('tribody-lang', applyI18nStatic);

  $('themeBtn').onclick = () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    document.documentElement.dataset.theme = next;
    localStorage.setItem('tribody-theme', next);
  };
  $('refreshBtn').onclick = () => refresh();
  $('agyToggle').onclick = editCollectors;
  $('collectorForm').onsubmit = async e => {
    e.preventDefault();
    if (!state.can_configure_antigravity || state.is_demo || state.read_only_client) return;
    const controls = e.currentTarget.elements;
    const settings = Object.fromEntries(['gemini', 'claude', 'codex', 'models', 'tasks']
      .map(k => [k, controls.namedItem(k).checked]));
    settings.claude_source = controls.namedItem('claude_source').value;
    $('saveCollectors').disabled = true;
    try {
      await api('/api/collectors', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-TriBody-Local': '1' },
        body: JSON.stringify(settings),
      });
      $('collectorDialog').close();
      await refresh();
    } catch {
      $('collectorError').hidden = false;
      $('collectorError').textContent = t('agyError');
    } finally {
      $('saveCollectors').disabled = false;
    }
  };
  $('demoToggle').onclick = async () => {
    try {
      await api('/api/demo/toggle', { method: 'POST', body: JSON.stringify({ enabled: !state?.is_demo }) });
      await refresh();
    } catch (e) { showToast(e.message); }
  };

  document.querySelectorAll('[data-tab]').forEach(btn => {
    btn.onclick = () => {
      activeTab = btn.dataset.tab;
      document.querySelectorAll('[data-tab]').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.tab === activeTab)));
      ['overview', 'usage', 'setup'].forEach(name => { $(`tab-${name}`).hidden = name !== activeTab; });
      if (activeTab === 'usage') loadTokens();
    };
  });

  $('usageRangeGroup').onclick = e => {
    const b = e.target.closest('[data-days]');
    if (!b) return;
    tokenDays = Number(b.dataset.days);
    $('usageRangeGroup').querySelectorAll('[data-days]').forEach(el => el.setAttribute('aria-pressed', String(el === b)));
    loadTokens();
  };

  $('statusFilters').onclick = e => {
    const b = e.target.closest('[data-status-chip]');
    if (!b) return;
    filterStatus = b.dataset.statusChip;
    renderFilters();
    renderTasks();
  };
  $('roleFilters').onclick = e => {
    const b = e.target.closest('[data-filter-chip]');
    if (!b) return;
    filterRole = b.dataset.filterChip;
    renderFilters();
    renderTasks();
  };
  window.addEventListener('tribody-filter-role', e => { filterRole = e.detail || ''; renderFilters(); renderTasks(); });
  $('taskSearch').oninput = e => { filterQuery = e.target.value; renderTasks(); };

  // Polls leave this form alone. A decision stays local. Only a retry submits guidance.
  let respondingTo = null;
  let responseOrigin = null;
  const decisions = ['approve', 'decline', 'withdraw'];
  function responseCopy({ kind, route }, zh, work) {
    const recheck = {
      advisor: ['提供顾问意见', 'Provide advisor guidance'],
      interrupted: ['已核对原进程和已有成果', 'Previous run and results checked'],
      verify: ['已检查验收环境，重新验证', 'Environment checked, rerun checks'],
    }[kind] || ['已解决问题，重新检查', 'Resolved, recheck'];
    // Label, consequence and submit action.
    return zh ? {
      approve: ['同意授权', route === 'owner'
        ? '由在线等待的主会话接单。收到操作结果后，系统会自动复核。'
        : '自动重试当前步骤。授权仅限本轮，仍需通过平台审批和验收。', '授权并继续'],
      decline: ['不授权', '保留当前进度，等待其他处理方式。', '确认不授权'],
      withdraw: ['撤回本次授权', '仅更新本机记录。如已交接，请同时通知主会话。', '确认撤回'],
      evidence: ['已有结果，提交复核', '先检查本地证据文件，不新增授权。', '检查并复核'],
      check_permission: ['请主会话核对授权', '还没有运行结果时选此项。无需提供项目 ID 或证据。', '提交核对请求'],
      cancel_check: ['取消核对请求', '保留原任务和阻塞原因。', '确认取消核对'],
      prepare: work?.frontend ? ['恢复环境并交给主会话', '核对前端版本，必要时启动本地服务。不会上传原件。', '恢复并交接']
        : ['交给主会话执行', '主会话在线等待时可接单，不会直接复核。', '请求执行'],
      pending: ['尚未执行，记录原因', '保留当前步骤，不调用模型。', '保存进度'],
      ready: ['已有结果，检查证据', '证据齐全后才启动复核。', '检查并复核'],
      login: ['我已在原应用完成登录', '重新检查登录状态，无需提供密码或验证码。', '重新检查登录'],
      clarify: ['补充要求', '', '按新要求重试'],
      resolved: [recheck[0], '', '提交并继续'],
    } : {
      approve: ['Approve this request', route === 'owner'
        ? 'A listening owner receives this step. The workflow resumes on receipt of results.'
        : 'Retry this step once within its existing permissions. Platform checks still apply.', 'Approve and resume'],
      decline: ['Decline', 'Keep progress and wait for another solution.', 'Confirm decline'],
      withdraw: ['Withdraw approval', 'Updates the local record only. Notify the owner if already shared.', 'Confirm withdrawal'],
      evidence: ['Submit existing results', 'Recheck evidence without granting permissions.', 'Submit for review'],
      check_permission: ['Ask the owner to check permissions', 'No project ID or evidence is needed.', 'Request check'],
      cancel_check: ['Cancel this request', 'Keep the task and its original blocker.', 'Cancel request'],
      prepare: work?.frontend ? ['Restore and hand off', 'Check the checkout and start the local frontend if needed. No upload.', 'Prepare handoff']
        : ['Hand off to owner', 'A listening owner can claim this step.', 'Request execution'],
      pending: ['Record unfinished work', 'Keep this step without calling a model.', 'Save progress'],
      ready: ['Check results', 'Only valid evidence triggers review.', 'Check and review'],
      login: ['I signed in', 'Recheck login without sharing passwords or codes.', 'Check login'],
      clarify: ['Provide instructions', '', 'Retry with instructions'],
      resolved: [recheck[1], '', 'Submit and resume'],
    };
  }

  function responseFields() {
    const zh = i18n.getLang() === 'zh';
    const b = respondingTo.workflow.blocker;
    const work = respondingTo.workflow.work;
    const choice = $('blockerForm').elements.response.value;
    const checking = choice === 'check_permission';
    const input = checking || ['evidence', 'clarify', 'resolved', 'pending'].includes(choice) || (choice === 'ready' && !work?.artifact);
    $('guidanceField').hidden = !input;
    const field = $('blockerGuidance');
    field.required = input && !checking;
    field.disabled = !input;
    field.setCustomValidity('');
    const labels = {
      advisor: ['顾问意见', 'Advisor guidance'], interrupted: ['原进程状态和已有成果', 'Previous run and results'],
      verify: ['验收环境核对结果', 'Verification environment'], clarify: ['补充要求', 'Additional instructions'],
      pending: ['尚未完成的原因', 'What remains to be done'],
      check_permission: ['给主会话的说明（可选）', 'Note for the owner (optional)'],
      evidence: ['项目内的证据文件相对路径', 'Relative evidence path'], ready: ['项目内的证据文件相对路径', 'Relative evidence path'],
    };
    $('guidanceLabel').textContent = (labels[choice === 'resolved' ? b.kind : choice] ||
      ['处理结果与依据', 'Resolution and evidence'])[zh ? 0 : 1];
    field.placeholder = ['ready', 'evidence'].includes(choice) ? 'results/summary.json'
      : checking ? (zh ? '例如，请核对原有授权和操作方式。' : 'Ask about the existing scope or tool.')
      : choice === 'pending' ? (zh ? '说明还需要完成的操作。' : 'Describe what remains.')
      : choice === 'clarify' ? (zh ? '说明需要调整的要求或限制。' : 'Describe the constraints.')
      : b.hint || (zh ? '请写明已核对的事实和证据位置。' : 'Describe the facts checked and evidence location.');
    $('blockerHelp').hidden = !input;
    $('blockerHelp').textContent = checking
      ? (zh ? '仅供本机主会话领取。请勿填写密码、原件或答案。' : 'Local owner only. Omit passwords, originals and answer keys.')
      : (zh ? '请勿填写密码、原件或答案。' : 'Omit passwords, originals and answer keys.');
    $('blockerSubmit').disabled = !choice;
    $('blockerSubmit').textContent = choice ? responseCopy(b, zh, work)[choice][2] : (zh ? '确认选择' : 'Confirm choice');
  }

  function openBlocker(task) {
    const zh = i18n.getLang() === 'zh';
    const w = task.workflow;
    const b = w.blocker;
    if (!b) return;
    respondingTo = task;
    toggleMenuBar(false);
    $('blockerForm').reset();
    $('blockerStep').textContent = blockerStep(task, zh);
    $('blockerHeading').textContent = task.title;
    $('blockerSummary').textContent = blockerSummary(task, zh);
    const approved = b.decision === 'approve';
    const external = w.work?.status === 'permission';
    const check = w.work?.check;
    $('blockerHint').textContent = external && w.wake ? (zh
      ? '已启用自动接单。提交后会通知原 Codex 对话，请保持应用运行。核对不授予权限，也不会代你上传。'
      : 'Auto-claim is enabled. Keep Codex open. A permission check never grants access or uploads files.')
      : external ? (zh
      ? '核对请求需要在线主会话接单，不会唤醒离线对话、授予权限或上传文件。'
      : 'An online owner must claim this request. It cannot wake a closed chat, grant access or upload files.')
      : b.scope || w.handoff?.hint || b.hint || '';
    $('blockerHint').hidden = !$('blockerHint').textContent;
    $('blockerEvidence').open = false;
    $('blockerEvidence').hidden = !w.handoff?.summary && !b.decision && !(w.auto_resumed && b.kind === 'evidence');
    $('blockerEvidenceLabel').textContent = zh ? '查看执行器原始说明' : 'View worker message';
    $('blockerReason').textContent = check ? [w.work.detail, w.work.note, w.reason].filter(Boolean).join('\n') : w.reason;
    $('approvalHandoff').hidden = w.wake ? !w.wake.retry : check !== 'requested' && w.state !== 'owner_wait';
    $('handoffMessage').textContent = external ? (zh
      ? '可复制任务编号和核对请求，发回原对话。复制不会授权或发送消息。'
      : 'Copy a reference for the original chat. This does not approve or send anything.')
      : (zh ? '仅在原会话未接单时使用下面的交接说明。' : 'Use this fallback only if the owner is offline.');
    $('copyHandoff').textContent = external ? (zh ? '复制核对请求' : 'Copy request') : (zh ? '复制交接说明' : 'Copy fallback');
    $('copyStatus').textContent = '';
    const choices = w.work?.permission_choices || w.work?.choices || b.choices;
    const single = choices.length === 1;
    $('responseLabel').textContent = zh ? '处理方式' : 'Response';
    const copy = responseCopy(b, zh, w.work);
    if (w.wake && b.route === 'owner') copy.approve[1] = zh
      ? '自动通知绑定的主会话。仅限本轮范围，仍需实际操作结果。'
      : 'The bound owner will be notified. Only this scope is approved. Actual results are still required.';
    if (w.wake && !w.work?.frontend) copy.prepare[1] = zh
      ? '将自动通知绑定的主会话接单。' : 'The bound owner will be notified automatically.';
    if (external) copy.prepare = zh
      ? ['外部授权已解决，重新交接', '只检查环境并请求主会话接单。实际操作仍需通过工具审批。']
      : ['Hand off after approval', 'Checks prerequisites and requests an owner. Tool checks still apply.'];
    if (w.work?.status === 'login') copy.prepare = zh
      ? ['已登录，交给主会话执行', '重新检查环境，不需要填写密码或验证码。']
      : ['Signed in, continue execution', 'Check prerequisites without submitting credentials.'];
    if (w.work?.artifact) copy.ready[1] = zh ? `核对 ${w.work.artifact} 中的 ${w.work.modes.join(' / ')} 运行记录，齐全后才复核。`
      : `Check ${w.work.artifact} before review.`;
    $('blockerResponse').innerHTML = choices.map(choice => {
      const [label, note] = copy[choice];
      return `<label class="response-choice"><input type="radio" name="response" value="${esc(choice)}"
        ${choice === 'check_permission' || (single && !external && !decisions.includes(choice)) ? 'checked' : ''} required>
        <span><strong>${esc(label)}</strong>${note ? `<small>${esc(note)}</small>` : ''}</span></label>`;
    }).join('');
    $('blockerCancel').textContent = approved ? (zh ? '关闭' : 'Close') : (zh ? '暂不处理' : 'Not now');
    $('blockerError').hidden = true;
    responseFields();
    if (!$('blockerDialog').open) $('blockerDialog').showModal();
    $('blockerDialog').scrollTop = 0;
    const focusTarget = b.kind === 'approval' || external
      ? $('blockerHeading') : $('blockerResponse').querySelector('input');
    focusTarget.focus({ preventScroll: true });
  }

  $('copyHandoff').onclick = async () => {
    const zh = i18n.getLang() === 'zh';
    try {
      const task = respondingTo;
      const key = `[${task.workflow.linked_task || task.task_id} · ${task.workflow.run_id}]`;
      const request = task.workflow.work?.status === 'permission'
        ? (zh ? ' 请核对这一步被拦截的原因和所需权限。此消息不授予新权限。' : ' Check the cause and required permissions. This grants no new permissions.')
        : (zh ? ' 请接收本轮主会话交接并核对本机授权范围。' : ' Claim this handoff and verify the approved scope locally.');
      await navigator.clipboard.writeText(key + request);
      $('copyStatus').textContent = zh ? '已复制，请发回原对话' : 'Copied. Send in the original chat.';
    } catch {
      $('copyStatus').textContent = zh ? '请手动选择上方文字复制' : 'Select and copy the text above.';
    }
  };
  $('blockerResponse').onchange = responseFields;
  $('blockerGuidance').oninput = e => e.target.setCustomValidity('');
  $('blockerDialog').oncancel = e => { if ($('blockerForm').getAttribute('aria-busy') === 'true') e.preventDefault(); };
  $('blockerDialog').onclose = () => {
    $('blockerGuidance').value = '';
    const inDetails = $('taskDetailDialog').open;
    const root = inDetails ? $('taskDetailDialog') : responseOrigin || document;
    const id = respondingTo?.task_id;
    const target = Array.from(root.querySelectorAll('[data-workflow-id]'))
      .find(b => b.dataset.workflowId === id && b.getClientRects().length);
    (target || $(inDetails ? 'detailHeading' : 'refreshBtn')).focus({ preventScroll: true });
    respondingTo = null;
    responseOrigin = null;
  };
  $('blockerForm').onsubmit = async e => {
    e.preventDefault();
    const task = respondingTo;
    const zh = i18n.getLang() === 'zh';
    if (!task || $('blockerSubmit').disabled) return;
    const response = e.target.elements.response.value;
    const decision = decisions.includes(response);
    const report = ['prepare', 'pending', 'ready', 'check_permission', 'cancel_check'].includes(response);
    const guidance = $('blockerGuidance').disabled ? '' : $('blockerGuidance').value.trim();
    if ($('blockerGuidance').required && !guidance) {
      $('blockerGuidance').setCustomValidity(zh ? '请填写处理结果或补充说明' : 'Enter your response');
      $('blockerGuidance').reportValidity();
      return;
    }
    e.target.setAttribute('aria-busy', 'true');
    const controls = Array.from(e.target.elements).filter(el => !el.disabled);
    controls.forEach(el => { el.disabled = true; });
    $('blockerError').hidden = true;
    $('blockerSubmit').textContent = zh ? '提交中…' : 'Submitting…';
    try {
      await postWorkflow('/api/workflows/control', {
        task_id: task.task_id, action: report ? 'report' : decision ? 'decide' : 'resume',
        ...(report ? { outcome: response, artifact: response === 'ready' ? guidance : undefined } : { response }),
        guidance: response === 'ready' ? '' : guidance,
        request: task.workflow.blocker.request, revision: task.workflow.revision,
      });
      await refresh();
      $('blockerDialog').close();
      const owner = response === 'approve' && task.workflow.blocker.route === 'owner';
      showToast(response === 'check_permission' && task.workflow.wake ? (zh ? '核对请求已登记，将自动唤醒主会话' : 'Request saved. Waking the owner.')
        : response === 'check_permission' ? (zh ? '核对请求已登记，等待主会话接单' : 'Waiting for the owner to check permissions.')
        : response === 'cancel_check' ? (zh ? '已取消核对，原进度保留' : 'Request cancelled. Progress kept.')
        : response === 'prepare' ? (zh ? '正在准备执行，不会启动复核' : 'Preparing execution.')
        : response === 'pending' ? (zh ? '进度已保存，尚未提交复核' : 'Progress saved. No review started.')
        : owner ? (zh ? '已授权，交接请求已发出' : 'Approved. Handoff queued.')
        : response === 'approve' ? (zh ? '已授权，当前步骤已自动排队' : 'Approved. Current step requeued.')
        : decision ? (zh ? '已记录决定，保留当前进度' : 'Decision saved. Progress kept.')
        : (zh ? '回复已提交，已从当前步骤重新排队' : 'Response saved. Current step requeued.'));
    } catch (err) {
      $('blockerError').textContent = (zh ? '提交未确认，请核对当前状态后重试。' : 'Check the task before retrying. ') + err.message;
      $('blockerError').hidden = false;
      $('blockerError').focus();
    } finally {
      controls.forEach(el => { el.disabled = false; });
      e.target.removeAttribute('aria-busy');
      if ($('blockerDialog').open) responseFields();
    }
  };

  document.addEventListener('click', async e => {
    const wf = e.target.closest('[data-workflow-id]');
    if (wf && state?.workflow_controls) {
      const task = state.tasks.find(item => item.task_id === wf.dataset.workflowId);
      if (!task?.workflow) return;
      if (wf.dataset.action === 'respond') {
        if (needsResponse(task.workflow)) {
          responseOrigin = wf.closest('#blockerNotice, #decisionsList, #tasksList');
          openBlocker(task);
        }
        return;
      }
      wf.disabled = true;
      try {
        const action = wf.dataset.action === 'withdraw'
          ? { action: 'decide', response: 'withdraw', request: task.workflow.pending_request }
          : { action: wf.dataset.action };
        await postWorkflow('/api/workflows/control', { task_id: task.task_id, ...action, revision: task.workflow.revision });
        await refresh();
      } catch (err) { wf.disabled = false; window.alert(err.message); }
      return;
    }
    const copyBtn = e.target.closest('[data-copy-text]');
    if (copyBtn) {
      try { await navigator.clipboard.writeText(copyBtn.dataset.copyText); showToast(t('copied')); } catch {}
      return;
    }
    const inspectBtn = e.target.closest('[data-inspect-task]');
    if (inspectBtn) {
      toggleMenuBar(false);
      openTaskDetail(inspectBtn.dataset.inspectTask);
      return;
    }
    const decBtn = e.target.closest('[data-resolve-decision]');
    if (decBtn && !state?.is_demo && !state?.read_only_client) {
      await api('/api/decisions/resolve', { method: 'POST', body: JSON.stringify({ decision_id: decBtn.dataset.resolveDecision, chosen: decBtn.dataset.choice }) });
      await refresh();
      return;
    }
    const stBtn = e.target.closest('[data-task-status]');
    if (stBtn && !state?.is_demo && !state?.read_only_client) {
      await api('/api/tasks/update', { method: 'POST', body: JSON.stringify({ task_id: stBtn.dataset.taskStatus, status: stBtn.dataset.next }) });
      await refresh();
      return;
    }
    const rwBtn = e.target.closest('[data-task-rework]');
    if (rwBtn && !state?.is_demo && !state?.read_only_client) {
      const tk = (state?.tasks || []).find(x => x.task_id === rwBtn.dataset.taskRework);
      await api('/api/tasks/update', { method: 'POST', body: JSON.stringify({ task_id: rwBtn.dataset.taskRework, status: 'in_progress', rework_count: (tk?.rework_count || 0) + 1 }) });
      await refresh();
      return;
    }
    const editQ = e.target.closest('[data-edit-quota]');
    if (editQ) {
      $('quotaForm').elements.namedItem('role').value = editQ.dataset.editQuota;
      $('quotaDialog').showModal();
    }
  });

  $('copyBriefBtn').onclick = async () => {
    if (!inspectedTask) return;
    const text = `[${inspectedTask.task_id}] ${inspectedTask.title}\nProject: ${inspectedTask.project} | Owner: ${inspectedTask.owner} | Stage: ${inspectedTask.stage}\n${inspectedTask.notes || ''}`;
    try { await navigator.clipboard.writeText(text); showToast(t('copied')); } catch {}
  };

  function postWorkflow(path, body) {
    return api(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-TriBody-Workflow': '1' },
      body: JSON.stringify(body) });
  }

  let sourceVersion = 0;
  let loadedSource = null;

  function resetSource() {
    sourceVersion++;
    loadedSource = null;
    const zh = i18n.getLang() === 'zh';
    const kind = $('taskSource').value;
    $('sourcePicker').hidden = !kind;
    $('sourceReference').value = '';
    $('sourceReference').placeholder = kind === 'jira' ? (zh ? '工单号或链接' : 'Issue key or link')
      : (zh ? '飞书任务链接或 GUID' : 'Task link or GUID');
    $('sourceReference').setAttribute('aria-label', $('sourceReference').placeholder);
    $('sourceItems').hidden = true;
    $('sourceItems').replaceChildren();
    $('sourcePreview').textContent = zh ? '预览' : 'Preview';
    $('sourceInbox').textContent = zh ? '我的待办' : 'My tasks';
    $('sourceStatus').textContent = zh ? '只读预览，提交后才会调用模型。' : 'Read-only preview. Submit to start.';
  }

  async function loadSource(list) {
    const zh = i18n.getLang() === 'zh';
    const kind = $('taskSource').value;
    const query = { kind };
    if (!list) query.reference = $('sourceReference').value.trim();
    const version = ++sourceVersion;
    loadedSource = null;
    $('sourceStatus').textContent = zh ? '正在读取…' : 'Loading…';
    try {
      const data = await postWorkflow('/api/workflows/source', query);
      if (version !== sourceVersion || !$('newTaskDialog').open) return;
      if (list) {
        const items = $('sourceItems');
        items.replaceChildren(new Option(zh ? '选择待办并预览' : 'Choose a task to preview', ''),
          ...data.items.map(item => new Option(item.title, item.source.id)));
        items.hidden = !data.items.length;
        items.setAttribute('aria-label', items.options[0].textContent);
        $('sourceStatus').textContent = zh ? `读取了 ${data.items.length} 项待办` : `${data.items.length} open tasks`;
      } else {
        const form = $('newTaskForm');
        form.elements.title.value = data.title;
        form.elements.notes.value = data.brief || data.title;
        loadedSource = data.source;
        $('sourceStatus').textContent = data.source.id + (zh ? ' · 请核对项目和正文，提交后才会入队。' : ' · Review the project and text before submitting.');
      }
    } catch (err) {
      if (version === sourceVersion) $('sourceStatus').textContent = err.message;
    }
  }

  $('taskSource').onchange = resetSource;
  $('sourceReference').oninput = () => {
    sourceVersion++;
    loadedSource = null;
    $('sourceStatus').textContent = '';
    $('sourceItems').hidden = true;
  };
  $('sourcePreview').onclick = () => loadSource(false);
  $('sourceInbox').onclick = () => loadSource(true);
  $('sourceItems').onchange = () => {
    $('sourceReference').value = $('sourceItems').value;
    if ($('sourceItems').value) loadSource(false);
    else { sourceVersion++; loadedSource = null; }
  };

  function dependencies() {
    return Array.from($('dependencyList').querySelectorAll('input:checked'), el => el.value);
  }
  function dependencySummary() {
    const count = dependencies().length;
    $('dependencySummary').textContent = i18n.getLang() === 'zh' ?
      `前置任务（已选 ${count}，全部验收后启动）` : `Prerequisites (${count} selected · wait for all)`;
  }
  $('dependencyList').onchange = dependencySummary;

  function updateWorkflowForm() {
    const form = $('newTaskForm');
    const mode = $('workflowMode').value;
    const manual = mode === 'manual';
    const zh = i18n.getLang() === 'zh';
    $('manualTaskFields').hidden = !manual;
    $('workflowProjectGroup').hidden = manual;
    $('workflowProject').required = !manual;
    const smart = state?.smart_projects?.includes($('workflowProject').value);
    $('workflowPriorityGroup').hidden = manual || !smart;
    $('workflowPriorityLabel').textContent = zh ? 'Opus 评审' : 'Opus review';
    $('workflowPriority').options[0].textContent = zh ? '自动判断' : 'Automatic';
    $('workflowPriority').options[1].textContent = zh ? '重要任务，执行前必须评审' : 'Critical · require review before execution';
    form.elements.notes.required = !manual;
    form.querySelector('button[type=submit]').textContent = manual ? t('btnSubmit') :
      $('workflowMode').selectedOptions[0].textContent;
    $('workflowWarning').textContent = mode === 'plan'
      ? (zh ? '调用模型生成计划，确认后才执行。' : 'Uses a model to plan. Execution requires confirmation.')
      : (zh ? '将调用模型、修改选定项目并运行验收命令。' : 'Starts agents, changes the selected project and runs checks.');
  }
  $('workflowMode').onchange = updateWorkflowForm;
  $('workflowProject').onchange = () => {
    $('workflowPriority').value = 'normal';
    updateWorkflowForm();
  };
  $('newTaskBtn').onclick = () => {
    if (state?.read_only_client) return;
    const zh = i18n.getLang() === 'zh';
    const projects = state?.workflow_projects || [];
    $('taskSourceLabel').textContent = zh ? '任务来源' : 'Source';
    $('taskSource').options[0].textContent = zh ? '手动填写' : 'Write a task';
    $('taskSource').options[2].textContent = zh ? '飞书任务' : 'Feishu task';
    $('taskSource').value = '';
    resetSource();
    const eligible = (state?.tasks || []).filter(t => t.workflow && t.workflow.state !== 'stopped');
    $('dependencyPicker').open = false;
    $('dependencyPicker').hidden = !eligible.length;
    $('dependencyList').replaceChildren(...eligible.map(t => {
      const label = document.createElement('label');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.value = t.task_id;
      label.append(input, `${t.project} · ${t.title} · ${t.task_id} · ${workflowLabel(t.workflow)}`);
      return label;
    }));
    dependencySummary();
    $('workflowModeLabel').textContent = zh ? '提交方式' : 'Submission';
    $('workflowOptions').hidden = !projects.length;
    const modes = zh ? ['仅登记任务', '仅生成计划', '规划并执行'] : ['Record only', 'Plan only', 'Plan and run'];
    Array.from($('workflowMode').options).forEach((o, i) => { o.textContent = modes[i]; });
    $('workflowPriority').value = 'normal';
    $('workflowMode').value = projects.length ? 'run' : 'manual';
    const options = projects.map(p => new Option(p, p));
    if (projects.length > 1) options.unshift(new Option(zh ? '请选择执行项目' : 'Choose a project', ''));
    $('workflowProject').replaceChildren(...options);
    $('taskSubmitError').hidden = true;
    updateWorkflowForm();
    $('newTaskDialog').showModal();
  };
  $('newTaskDialog').addEventListener('close', () => {
    if ($('taskSource').value) $('newTaskForm').reset();
    resetSource();
  });
  document.querySelectorAll('[data-close-modal]').forEach(btn => { btn.onclick = () => btn.closest('dialog').close(); });

  $('newTaskForm').onsubmit = async e => {
    e.preventDefault();
    const form = e.target;
    const button = form.querySelector('button[type=submit]');
    if (button.disabled) return;
    button.disabled = true;
    $('taskSubmitError').hidden = true;
    try {
      const fd = new FormData(form);
      const mode = $('workflowMode').value;
      if (mode !== 'manual') {
        const fields = { title: fd.get('title'), brief: fd.get('notes'), project: $('workflowProject').value, mode };
        if (!$('workflowPriorityGroup').hidden) fields.priority = $('workflowPriority').value;
        if ($('taskSource').value) {
          if (!loadedSource) throw new Error(i18n.getLang() === 'zh' ? '请先预览外部任务。' : 'Preview the external task first.');
          fields.source = loadedSource;
        }
        fields.depends_on = dependencies();
        const signature = JSON.stringify(fields);
        if (form.lastSubmission !== signature) {
          form.requestId = crypto.randomUUID();
          form.lastSubmission = signature;
        }
        const result = await postWorkflow('/api/workflows', { ...fields, request_id: form.requestId });
        showToast(result.task_id);
        form.lastSubmission = null;
      } else {
        if (state?.is_demo) await api('/api/demo/toggle', { method: 'POST', body: JSON.stringify({ enabled: false }) });
        await api('/api/tasks', { method: 'POST', body: JSON.stringify(Object.fromEntries(fd.entries())) });
      }
      form.reset();
      $('newTaskDialog').close();
      await refresh();
    } catch (err) {
      $('taskSubmitError').textContent = err.message;
      $('taskSubmitError').hidden = false;
    } finally { button.disabled = false; }
  };

  $('quotaForm').onsubmit = async e => {
    e.preventDefault();
    const fd = new FormData(e.target);
    const resetLocal = fd.get('resets_at');
    const payload = {
      role: fd.get('role'),
      remaining_pct: Number(fd.get('remaining_pct')),
      burn_rate_pct_per_h: fd.get('burn_rate_pct_per_h') ? Number(fd.get('burn_rate_pct_per_h')) : null,
      window_label: fd.get('window_label') || '5h window',
      resets_at: resetLocal ? new Date(String(resetLocal)).toISOString() : null,
      source: 'manual',
    };
    if (state?.is_demo) await api('/api/demo/toggle', { method: 'POST', body: JSON.stringify({ enabled: false }) });
    await api('/api/quotas', { method: 'POST', body: JSON.stringify(payload) });
    $('quotaDialog').close();
    await refresh();
  };

  $('copyPromptBtn').onclick = async () => {
    try {
      await navigator.clipboard.writeText($('starterPromptBox').value);
      $('copyPromptBtn').textContent = t('copied');
      setTimeout(() => { $('copyPromptBtn').textContent = t('copyPrompt'); }, 1800);
    } catch {}
  };

  $('saveRolesBtn').onclick = async () => {
    const fd = new FormData($('rolesForm'));
    const roles = {};
    for (const id of ['hub', 'executor', 'advisor']) {
      roles[id] = { name: String(fd.get(`${id}_name`) || id).trim(), provider: String(fd.get(`${id}_provider`) || '').trim() };
    }
    await api('/api/config', { method: 'POST', body: JSON.stringify({ roles }) });
    showToast(t('saved'));
    await refresh();
  };

  // Keyboard shortcuts
  document.addEventListener('keydown', e => {
    if (e.isComposing) return;
    const key = e.key.toLowerCase();
    if ((e.metaKey || e.ctrlKey) && key === 'k') {
      e.preventDefault();
      if (e.repeat) return;
      if ($('cmdDialog').open) $('cmdDialog').close();
      else $('cmdBtn').click();
      return;
    }
    if (key === 'escape') { toggleMenuBar(false); return; }
    if (document.querySelector('dialog[open]') || e.target.closest('input,textarea,select')) return;
    if (e.metaKey || e.ctrlKey || e.altKey) return;
    if (key === 'm') { e.preventDefault(); toggleMenuBar(); }
    else if (key === '1') document.querySelector('[data-tab="overview"]').click();
    else if (key === '2') document.querySelector('[data-tab="usage"]').click();
    else if (key === '3') document.querySelector('[data-tab="setup"]').click();
    else if (key === 'r') refresh();
    else if (key === 't') $('themeBtn').click();
    else if (key === 'd' && !$('demoToggle').disabled) $('demoToggle').click();
    else if (key === 'n' && !$('newTaskBtn').hidden) $('newTaskBtn').click();
    else if (key === '/') { e.preventDefault(); document.querySelector('[data-tab="overview"]').click(); $('taskSearch').focus(); }
    else if (e.key === '?') $('helpDialog').showModal();
  });

  applyI18nStatic();
  refresh();
})();
