// All three monitors read the same task snapshot. A workflow can be blocked
// even when the separate human decision list is empty.
(() => {
  'use strict';
  const needsResponse = w => ['blocked', 'interrupted', 'advisor', 'owner_wait', 'owner_active'].includes(w?.state);
  function list(state) {
    if (!state || state.is_demo) return [];
    return (state.tasks || []).filter(task => task.workflow
      ? needsResponse(task.workflow) || ['quota', 'stopped'].includes(task.workflow.state)
      : task.status === 'blocked');
  }

  function count(n, zh) {
    return zh ? `${n} 项阻塞` : `${n} blocked`;
  }

  function step(task, zh) {
    const w = task.workflow;
    const id = w?.linked_task || task.task_id;
    if (!w) return id;
    if (w.stage === 'execute' && w.count < w.total) {
      return id + ' · ' + (zh ? `第 ${w.count + 1} 步，共 ${w.total} 步` : `Step ${w.count + 1} of ${w.total}`);
    }
    const stage = { advise: ['Opus 评审', 'Opus review'], plan: ['规划', 'Planning'], verify: ['验证', 'Testing'], review: ['复核', 'Review'] }[w.stage];
    return stage ? id + ' · ' + stage[zh ? 0 : 1] : id;
  }

  function summary(state, task, zh) {
    const w = task.workflow;
    if (state.read_only_client || (w && !state.workflow_controls && !w.reason)) {
      return zh ? '请在运行服务的电脑上打开本机监工台处理。' : 'Open the local Cockpit on the host to respond.';
    }
    if (!w) return task.notes || (zh ? '任务已标记为阻塞，请查看任务记录。' : 'Marked blocked. Check the task record.');
    if (!state.workflow_controls) return zh ? '调度器已停止，请检查服务日志并重启。' : 'Restart the stopped workflow worker.';
    const wake = w.wake;
    if (wake?.status === 'pending' || wake?.status === 'sending') return zh
      ? '请求已保存，正在唤醒主会话。' : 'Request saved. Waking the owner.';
    if (wake?.status === 'queued') return wake.retry
      ? (zh ? '消息已排队，主会话尚未接单。请确认 Codex 已打开，必要时可重新唤醒。'
        : 'Still waiting. Check that Codex is open, or retry the wake request.')
      : (zh ? '唤醒消息已排入原对话，等待主会话接单。' : 'Wake message queued in the original chat. Awaiting claim.');
    if (wake?.status === 'failed' || wake?.status === 'unknown') return zh
      ? '未能确认唤醒。请求仍保留，请检查本机 Codex 后重新唤醒。'
      : 'Could not confirm delivery. Check Codex and retry. Your request is saved.';
    if (w.work?.check === 'requested') return zh ? '核对请求已登记，等待在线主会话接单。外部操作尚未放行。'
      : 'Request saved. Waiting for an online owner. The operation is still blocked.';
    if (w.work?.check === 'claimed') return zh ? '主会话已领取核对请求，等待回报。外部操作尚未放行。'
      : 'Owner claimed the check. Waiting for an update. The operation is still blocked.';
    if (w.work?.detail) return w.work.detail;
    if (w.work?.status === 'preparing') return zh ? '正在核对工作目录、版本与本地服务。' : 'Checking local prerequisites.';
    if (w.state === 'owner_active') return zh ? '主会话已接单，收到结果后会自动复核当前步骤。'
      : 'The owner claimed this step. Results will trigger a recheck.';
    if (w.state === 'owner_wait') return zh ? '已授权，等待主会话接单。若原会话离线，请回到原对话继续。'
      : 'Approved. Waiting for the owner. Return to the original chat if it is offline.';
    if (w.blocker?.decision === 'withdraw') return zh ? '授权已撤回，进度已保留。' : 'Approval withdrawn. Progress saved.';
    if (w.blocker?.decision === 'decline') return zh ? '未授权，进度已保留。' : 'Not approved. Progress saved.';
    return w.handoff?.summary || w.reason || w.blocker?.hint || (zh ? '请查看任务详情。' : 'Check task details.');
  }

  // Persistent links on the secondary displays. Never copy local details into URLs.
  function renderLink(link, state, zh) {
    const tasks = list(state);
    link.hidden = tasks.length === 0;
    if (!tasks.length) {
      link.textContent = '';
      return 0;
    }
    const first = tasks[0];
    const headline = count(tasks.length, zh) + ' · ' + step(first, zh);
    const reason = summary(state, first, zh);
    const action = zh ? '查看阻塞详情 →' : 'View blockers →';
    const lines = [headline, reason, action];
    if (link.children.length !== lines.length) {
      link.replaceChildren(...['strong', 'span', 'b'].map(tag => document.createElement(tag)));
    }
    lines.forEach((value, i) => {
      if (link.children[i].textContent !== value) link.children[i].textContent = value;
    });
    return tasks.length;
  }

  window.TriBodyBlockers = { needsResponse, list, count, step, summary, renderLink };
})();
