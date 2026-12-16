// Run the actual mini monitor poll with a small, offline DOM.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const web = path.resolve(__dirname, '../web');
for (const file of ['index.html', 'orbit.html', 'widget.html']) {
  assert.match(fs.readFileSync(path.join(web, file), 'utf8'), /src="\/blockers\.js"/);
}

const elements = {};
function element() {
  return {
    children: [],
    replaceChildren(...children) { this.children = children; },
    set textContent(value) { this.children = []; this.text = value; },
    get textContent() { return this.text || this.children.map(c => c.textContent).join(' '); },
  };
}
global.document = {
  getElementById: id => elements[id] ||= element(),
  createElement: element, addEventListener() {}, querySelectorAll: () => [],
};
global.window = { TriBodyI18n: { getLang: () => 'zh', t: key => key } };
global.localStorage = { getItem: () => null };
global.setInterval = () => {};
const workflow = {
  linked_task: 'T-123456', state: 'blocked', stage: 'execute', count: 2, total: 8,
  work: { status: 'permission', detail: 'External operation rejected' }, reason: 'Earlier evidence check',
};
const task = { task_id: 'WF-test', status: 'blocked', workflow };
const state = { tasks: [task], decisions: [], workflow_controls: true };
global.fetch = async () => ({ ok: true, json: async () => state });
require('../web/blockers.js');
require('../web/widget.js');

async function test() {
  const { list, summary, step } = window.TriBodyBlockers;
  const refresh = elements.widgetRefresh.onclick;
  await refresh();
  assert.equal(elements.widgetStatus.textContent, '1 项阻塞');
  assert.equal(elements.widgetBlocker.hidden, false);
  assert.match(elements.widgetBlocker.textContent, /T-123456 · 第 3 步，共 8 步/);
  assert.match(elements.widgetBlocker.textContent, /External operation rejected/);
  assert.doesNotMatch(elements.widgetBlocker.textContent, /Earlier evidence/);
  assert.equal(elements.widgetTasks.innerHTML, '');
  assert.equal(step(task, false), 'T-123456 · Step 3 of 8');
  workflow.wake = {status: 'pending'};
  assert.match(summary(state, task, true), /正在唤醒/);
  workflow.wake = {status: 'queued', retry: false};
  assert.match(summary(state, task, true), /等待主会话接单/);
  workflow.wake.retry = true;
  assert.match(summary(state, task, true), /重新唤醒/);
  workflow.wake = {status: 'unknown', retry: true};
  assert.match(summary(state, task, true), /未能确认/);
  assert.doesNotMatch(summary({...state, read_only_client: true}, task, true), /未能确认/);
  delete workflow.wake;
  assert.equal(list({ ...state, is_demo: true }).length, 0);
  assert.equal(list({ tasks: [{ status: 'blocked' }, task] }).length, 2);
  for (const next of ['interrupted', 'advisor', 'owner_wait', 'owner_active', 'quota', 'stopped']) {
    assert.equal(list({ tasks: [{ workflow: { state: next } }] }).length, 1);
  }
  assert.match(summary({ ...state, read_only_client: true }, task, false), /on the host/);
  state.read_only_client = true;
  await refresh();
  assert.doesNotMatch(elements.widgetBlocker.textContent, /External operation rejected/);
  workflow.state = 'running';
  task.status = 'in_progress';
  await refresh();
  assert.equal(elements.widgetBlocker.hidden, true);
  assert.equal(elements.widgetBlocker.textContent, '');
  assert.equal(elements.widgetStatus.textContent, 'popoverRunning');
  state.tasks = [];
  await refresh();
  assert.equal(elements.widgetStatus.textContent, 'popoverReady');
}
test().catch(err => { console.error(err); process.exitCode = 1; });
