import test from 'node:test';
import assert from 'node:assert/strict';
import {readFile} from 'node:fs/promises';
import {runInNewContext} from 'node:vm';
const source = await readFile(new URL('../../cota/debug/static/app.js', import.meta.url), 'utf8');
const markup = await readFile(new URL('../../cota/debug/static/index.html', import.meta.url), 'utf8');
const elementIds = new Set([...markup.matchAll(/\bid="([^"]+)"/g)].map(match => match[1]));
const {hasModelDiagnostics, debugRequestURL, modelRequestSummary} = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
test('model request summaries distinguish waiting time from actual provider token usage', () => {
  assert.match(modelRequestSummary({status: 'running', started_at: 10}, 95), /waiting for model.*85.0s/);
  const text = modelRequestSummary({status: 'completed', duration_ms: 3000,
    usage: {prompt_tokens: 40000, cached_tokens: 39000, completion_tokens: 100, reasoning_tokens: 80}});
  assert.match(text, /3.0s.*input 40000.*cache 39000.*output 100.*reasoning 80/);
  assert.match(modelRequestSummary({status: 'running', started_at: 10,
    transport: {attempts: [{number: 1}, {number: 2}]}}, 15), /HTTP attempt 2/);
});
test('service debug scopes reads without changing query pagination or session discovery', () => {
  const base = 'http://127.0.0.1:1234/token/';
  assert.equal(typeof debugRequestURL, 'function');
  const request = debugRequestURL('events?after=4&limit=100', base, 'partner:app/a?b');
  assert.equal(request.pathname, '/token/api/events');
  assert.equal(request.searchParams.get('after'), '4');
  assert.equal(request.searchParams.get('session_id'), 'partner:app/a?b');
  assert.equal(debugRequestURL('sessions?after=a', base, 'selected').searchParams.has('session_id'), false);
  assert.equal(debugRequestURL('info', base).searchParams.has('session_id'), false);
});
test('the professional Bot view keeps its parent scope when reading events and exporting Policy', async () => {
  const ui = viewerHarness(source, 'http://127.0.0.1/token/?session_id=parent%3Aone&delegation=tool-42', 'parent:one');
  const poll = ui.viewer.poll();
  ui.requests[0].reply({...info, session_id: 'delegate:child', multi_session: false});
  await settle();
  ui.requests[1].reply({events: [], after_sequence: 0});
  await poll;

  const back = ui.node('parent-trace'), download = ui.node('annotation');
  assert.equal(new URL(back.href).hash, '#event-tool-42');
  assert.equal(new URL(back.href).searchParams.get('session_id'), 'parent:one');
  assert.equal(new URL(back.href).searchParams.has('delegation'), false);
  assert.equal(new URL(download.href).pathname, '/token/api/annotation');
  assert.equal(ui.requests[1].url.searchParams.get('after'), '0');
  for (const url of [...ui.requests.map(request => request.url), new URL(download.href)]) {
    assert.equal(url.searchParams.get('session_id'), 'parent:one');
    assert.equal(url.searchParams.get('delegation'), 'tool-42');
  }
});
test('diagnostic availability notices apply to model carriers and tool output', () => {
  const event = (type, payload) => ({type, payload});
  assert.equal(hasModelDiagnostics(event('bot_utter', {llm:{request_id:'q'}})), true);
  assert.equal(hasModelDiagnostics(event('tool_started', {llm:{request_id:'q'}})), true);
  assert.equal(hasModelDiagnostics(event('tool_started', {llm_event_id:'owner'})), true);
  assert.equal(hasModelDiagnostics(event('bot_utter', {tool_event_id:'tool'})), true);
  assert.equal(hasModelDiagnostics(event('run_finished', {status:'failed'})), false);
  assert.equal(hasModelDiagnostics(event('bot_utter', {text:'manual'})), false);
  assert.equal(hasModelDiagnostics(event('bot_utter', {request_id:'unrelated'})), false);
  assert.equal(hasModelDiagnostics(event('user_utter', {llm:{request_id:'q'}})), false);
  assert.equal(hasModelDiagnostics(event('tool_started', {tool_call_id:'c'})), false);
});

// Exercise the real event handlers and request serialization without a browser.
// Only the initial boot calls are replaced so tests can control each poll.
function viewerHarness(script = source, href = 'http://127.0.0.1/token/', session = 'A') {
  const nodes = new Map(), requests = [];
  const node = () => ({
    value: '', textContent: '', handlers: {}, children: [],
    classList: {add() {}, remove() {}, toggle() {}, contains() { return false; }},
    addEventListener(kind, handler) { this.handlers[kind] = handler; },
    setAttribute(key, value) { this[key] = value; },
    hidePopover() {}, focus() {},
    querySelectorAll() { return this.children.filter(node => node.className === 'session-option'); },
    append(...children) { this.children.push(...children); },
    replaceChildren(...children) { this.children = children; },
  });
  const document = {
    getElementById(id) {
      if (!elementIds.has(id)) return null;
      if (!nodes.has(id)) nodes.set(id, node()); return nodes.get(id);
    },
    querySelector: node, createElement: node, addEventListener() {},
  };
  const context = {
    document, window: {addEventListener() {}}, URL, AbortController, location: {href},
    setTimeout() { return 1; }, clearTimeout() {},
    fetch(url) {
      return new Promise(resolve => requests.push({url, reply(data) {
        resolve({ok: true, json: async () => data});
      }}));
    },
  };
  const instrumented = script.replaceAll('export function ', 'function ').replace(
    "selectTab('events'); renderEvents(); poll();",
    'selectTab("events"); globalThis.viewer = {poll, loadSessions, chooseSession, initialize(id) { sessionsLoaded = true; resetSession(id); }, ' +
    'state() { return {selectedSession, cursor, ids: headers.map(row => row.event_id)}; }};',
  );
  runInNewContext(instrumented, context);
  context.viewer.initialize(session);
  return {viewer: context.viewer, requests, changeSession: context.viewer.chooseSession,
  click(id) { document.getElementById(id).handlers.click(); },
  text(id) { return document.getElementById(id).textContent; },
  node(id) { return document.getElementById(id); }};
}

const settle = () => new Promise(resolve => setImmediate(resolve));
const info = {bot: 'test', session_id: 'A', multi_session: true, metadata: {last_sequence: 1}};

test('the picker shows dated opening messages, appends older sessions and opens their Events', async () => {
  const ui = viewerHarness(source, undefined, null);
  const row = (id, preview) => ({session_id:id, preview, updated_at:1700000000});
  const first = ui.viewer.loadSessions();
  assert.equal(ui.requests[0].url.searchParams.get('order'), 'recent');
  ui.requests[0].reply({sessions:[row('A', '第一句话')], cursor:'1700000000:A', has_more:true});
  await first;
  assert.equal(ui.text('session-preview'), '第一句话');
  assert.match(ui.text('session-time'), /2023/);
  const more = ui.viewer.loadSessions('1700000000:A');
  assert.equal(ui.requests[1].url.searchParams.get('after'), '1700000000:A');
  ui.requests[1].reply({sessions:[row('B', '分镜.pdf')], has_more:false});
  await more;
  const options = ui.node('session-options').querySelectorAll('button');
  assert.deepEqual(options.map(o => o.children[0].textContent), ['第一句话', '分镜.pdf']);
  assert.equal(options[0]['aria-current'], 'true');
  ui.click('tab-dialogue'); options[1].handlers.click();
  assert.equal(ui.node('tab-events')['aria-selected'], 'true');
  assert.equal(ui.text('session-preview'), '分镜.pdf');
  assert.equal(ui.node('session-select').title, 'B');
});

test('delegations are visible before inspecting details and remain linked to the right run across pages', async () => {
  const ui = viewerHarness();
  const event = (n, run, type, summary) => ({event_id: 'e' + n, sequence: n, run_id: run, type, summary, timestamp: 0});
  const call = {tool: 'report', tool_call_id: 'same'};
  const start = {...call, delegation_bot: 'report'};
  async function page(events) {
    const i = ui.requests.length, poll = ui.viewer.poll();
    ui.requests[i].reply({...info, metadata:{last_sequence:events.at(-1).sequence}}); await settle();
    ui.requests[i+1].reply({events, after_sequence: events.at(-1).sequence}); await poll;
    assert.equal(ui.requests.length, i + 2); // No per-row detail queries.
  }
  await page([event(1, null, 'user_utter', {text:'first'}), event(2, 'a', 'run_started', {input_event_id:'e1'}),
    event(3, 'a', 'tool_started', start)]);
  assert.equal(ui.node('child-traces').hidden, false);
  await page([event(4, 'a', 'tool_result', call), event(5, null, 'user_utter', {text:'follow up'}),
    event(6, 'b', 'run_started', {input_event_id:'e5'}), event(7, 'b', 'tool_started', start),
    event(8, 'b', 'tool_result', call), event(9, 'c', 'tool_started', call), event(10, 'c', 'tool_result', call)]);
  const links = ui.node('trace-list').children;
  assert.deepEqual(links.map(l => l.children.at(-1).textContent), ['follow up', 'first']);
  const linkedRows = ui.node('events').children.filter(row => row.className === 'delegated-row');
  assert.deepEqual(linkedRows.map(row => new URL(row.children[1].href).searchParams.get('delegation')), ['e3','e3','e7','e7']);
  assert.ok(links.every(l => new URL(l.href).searchParams.get('session_id') === 'A'));
  ui.changeSession('B');
  assert.equal(ui.node('child-traces').hidden, true);
  assert.equal(ui.node('trace-list').children.length, 0);
});

test('poll renders against the current HTML without referencing removed sidebar fields', async () => {
  async function check(script) {
    const ui = viewerHarness(script);
    const poll = ui.viewer.poll();
    ui.requests[0].reply(info);
    await settle();
    ui.requests[1].reply({events: [], after_sequence: 0});
    await poll; await settle();
    assert.match(ui.text('connection'), /已连接/);
  }
  await check(source);
  const oldSidebar = source.replace("        $('cursor').textContent", "        $('store').textContent = 'removed';\n        $('cursor').textContent");
  assert.notEqual(oldSidebar, source);
  await assert.rejects(check(oldSidebar), {name: 'AssertionError'});
});

async function checkSessionSwitch(script) {
  const ui = viewerHarness(script);
  const poll = ui.viewer.poll();
  ui.changeSession('B');
  ui.click('tab-requests');
  ui.requests[0].reply(info);
  await settle();
  // An old poll may issue its events read before the queued detail request.
  if (ui.requests[1]?.url.pathname.endsWith('/events')) {
    ui.requests[1].reply({events: [], after_sequence: 0});
    await settle();
  }
  const request = ui.requests.find(row => row.url.pathname.endsWith('/model-debug'));
  assert.ok(request, 'the queued Model Requests action runs');
  request.reply({records: []});
  await poll; await settle();
  assert.equal(ui.viewer.state().selectedSession, 'B');
  assert.equal(ui.node('session-select').title, 'B');
  assert.equal(request.url.searchParams.get('session_id'), 'B');
}

async function checkStaleEvents(script) {
  const ui = viewerHarness(script);
  const poll = ui.viewer.poll();
  ui.requests[0].reply(info);
  await settle();
  assert.equal(ui.requests[1].url.searchParams.get('session_id'), 'A');
  ui.changeSession('B');
  ui.requests[1].reply({events: [{event_id: 'A-event', sequence: 17,
    type: 'user_utter', summary: {text: 'old session'}, timestamp: 0}], after_sequence: 17});
  await settle();
  assert.equal(ui.requests.length, 2, 'a stale poll must not fetch dialogue for the replacement session');
  await poll; await settle();
  assert.equal(ui.viewer.state().selectedSession, 'B');
  assert.equal(ui.viewer.state().cursor, 0);
  assert.equal(ui.viewer.state().ids.length, 0);
}

test('switching sessions during a blocked poll survives a subsequent detail action', async () => {
  await checkSessionSwitch(source);
});

test('an in-flight old-session event response cannot populate the new session', async () => {
  await checkStaleEvents(source);
});

test('session interaction regressions detect the previous queued-switch and unguarded-poll behavior', async () => {
  const queuedSwitch = source.replace('    resetSession(id);\n', '    exclusive(async () => resetSession(id));\n');
  assert.notEqual(queuedSwitch, source);
  await assert.rejects(checkSessionSwitch(queuedSwitch), {name: 'AssertionError'});
  const unguardedPoll = source.replaceAll('        if (version !== sessionVersion) return;\n', '');
  assert.notEqual(unguardedPoll, source);
  await assert.rejects(checkStaleEvents(unguardedPoll), {name: 'AssertionError'});
});

test('execution summary separates tool/model/compaction waiting from terminal limits', async () => {
  const {executionProgressSummary} = await import('data:text/javascript;base64,' + Buffer.from(source).toString('base64'));
  assert.equal(typeof executionProgressSummary, 'function');
  assert.match(executionProgressSummary({phase: 'tool', tool: 'bash', since: 10}, 32), /Tool: bash.*22.0s/);
  assert.match(executionProgressSummary({phase: 'compaction', since: 10}, 32), /Compacting.*22.0s/);
  assert.match(executionProgressSummary({phase: 'model', since: 10}, 32), /Waiting for model/);
  assert.match(executionProgressSummary({phase: 'limited', status: 'limited'}), /Limit reached.*continue/);
  assert.match(executionProgressSummary({phase: 'failed', error_type: 'TimeoutError'}), /Timed out/);
});

test('conversation → selected run Trace → scoped draft, with selection cleared on session change', async () => {
  const ui = viewerHarness();
  ui.click('tab-dialogue');
  const poll = ui.viewer.poll();
  ui.requests[0].reply(info); await settle();
  ui.requests[1].reply({events: [], after_sequence: 0}); await settle();
  assert.equal(ui.requests[2].url.pathname, '/token/api/dialogue');
  ui.requests[2].reply({messages: [
    {role:'bot', text:'完整答复', run_id:'r:1', sequence:3, timestamp:1},
    {role:'bot', text:'同轮补充', run_id:'r:1', sequence:4, timestamp:2},
  ], has_more:false});
  await poll;
  const [first, second] = ui.node('messages').children;
  assert.equal(first.children[1].textContent, '完整答复');
  assert.equal(second.children[0].children.length, 3); // No second checkbox for the same run.
  const check = first.children[0].children[2].children[0];
  check.checked = true; check.handlers.change();
  const url = new URL(ui.node('selected-draft').href);
  assert.deepEqual(url.searchParams.getAll('run_id'), ['r:1']);
  assert.equal(url.searchParams.get('session_id'), 'A');
  first.children[0].children[3].handlers.click();
  assert.equal(ui.requests[3].url.searchParams.get('run_id'), 'r:1');
  ui.requests[3].reply({events:[], has_more:false}); await settle();
  ui.changeSession('B');
  assert.equal(ui.node('selected-draft').hidden, true);
  assert.equal(ui.node('annotation').hidden, true);
});
