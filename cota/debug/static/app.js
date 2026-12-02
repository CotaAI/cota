/* Read-only projections. Full facts are fetched only when a detail is opened. */
export function hasModelDiagnostics(event) {
  const p = event.payload;
  if (!['bot_utter', 'tool_started'].includes(event.type)) return false;
  return !!(p.llm?.request_id || p.llm_event_id || (event.type === 'bot_utter' && p.tool_event_id));
}

export function debugRequestURL(path, base, sessionId = null) {
  const url = new URL('api/' + path, base);
  const delegation = new URL(base).searchParams.get('delegation');
  if (sessionId && !url.pathname.endsWith('/sessions')) url.searchParams.set('session_id', sessionId);
  if (delegation) url.searchParams.set('delegation', delegation);
  return url;
}

export function modelRequestSummary(record, now = Date.now() / 1000) {
  const seconds = record.status === 'running' ? Math.max(0, now - record.started_at) : record.duration_ms / 1000;
  const duration = Number.isFinite(seconds) ? `${seconds.toFixed(1)}s` : '';
  const usage = record.usage;
  return [record.purpose || 'model', record.status === 'running' ? 'waiting for model' : record.status, duration,
    record.transport?.attempts?.length && `HTTP attempt ${record.transport.attempts.length}`,
    usage && `input ${usage.prompt_tokens ?? '?'} · cache ${usage.cached_tokens ?? '?'} · output ${usage.completion_tokens ?? '?'} · reasoning ${usage.reasoning_tokens ?? '?'}`,
  ].filter(Boolean).join(' · ');
}

export function executionProgressSummary(progress, now = Date.now() / 1000) {
  if (!progress) return 'Idle';
  const labels = {idle: 'Idle', preparing: 'Preparing next request', model: 'Waiting for model',
    compaction: 'Compacting context', tool: `Tool: ${progress.tool || '?'}`,
    completed: 'Completed', limited: 'Limit reached · continue in this conversation',
    failed: progress.error_type === 'TimeoutError' ? 'Timed out' : 'Failed', interrupted: 'Interrupted'};
  const label = labels[progress.phase] || progress.status;
  const seconds = progress.status === 'running' || ['model', 'tool', 'compaction', 'preparing'].includes(progress.phase)
    ? now - progress.since : progress.duration_seconds;
  return [label, Number.isFinite(seconds) ? `${Math.max(0, seconds).toFixed(1)}s` : ''].filter(Boolean).join(' · ');
}

function boot() {
  const $ = id => document.getElementById(id);
  const headers = [], byID = new Map();
  let cursor = 0, selectedSequence = null, activeTab = 'events', metadataRun = null;
  let visibleCount = 100, busy = false, pending = null, paused = false, timer;
  let copyValue = null, stateSource = 'stored', detailVersion = 0;
  let selectedSession = new URL(location.href).searchParams.get('session_id');
  let multiSession = false, sessionsLoaded = false, sessionCursor = null;
  const sessionRows = new Map();
  let currentRow = null;
  const sessionDate = new Intl.DateTimeFormat('zh-CN', {year:'numeric', month:'2-digit', day:'2-digit', hour:'2-digit', minute:'2-digit', hour12:false});
  let sessionVersion = 0, selectedRequest = null, requestRecord = null, requestStatusNode = null;
  const startsByCall = new Map();
  const callKey = e => JSON.stringify([e.run_id, e.summary.tool_call_id]);
  const pageURL = new URL(location.href);
  const messages = [], selectedRuns = new Set();
  let dialogueRevision = -1, hasEarlier = false;
  let traceRun = null, traceRows = [], traceRevision = -1;
  let returnEvent = pageURL.hash.startsWith('#event-') ? pageURL.hash.slice(7) : null;
  const typeClasses = {user_utter:'type-user', bot_utter:'type-bot', run_started:'type-run',
    run_finished:'type-run', tool_started:'type-tool', tool_result:'type-tool',
    user_context_updated:'type-meta', context_compaction:'type-meta'};
  const element = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const button = (text, action, className) => {
    const node = element('button', text, className);
    node.addEventListener('click', action); return node;
  };
  const notice = text => element('p', text, 'notice');
  function updateDraftLinks() {
    const url = debugRequestURL('annotation', pageURL, selectedSession);
    $('annotation').href = url.href;
    $('annotation').hidden = !messages.length;
    for (const id of selectedRuns) url.searchParams.append('run_id', id);
    const link = $('selected-draft');
    link.href = url.href; link.hidden = !selectedRuns.size;
    link.textContent = '导出所选 ' + selectedRuns.size + ' 轮';
  }
  function renderDialogue() {
    const list = $('messages'), seen = new Set();
    list.replaceChildren();
    if (!messages.length) list.append(notice('暂无对话。Bot 收到的消息和发出的回复会显示在这里。'));
    for (const m of messages) {
      const row = element('article', undefined, 'utterance');
      const head = element('div', undefined, 'utterance-head');
      head.append(element('strong', m.role === 'bot' ? 'Bot' : (m.sender_name || m.sender_id || '用户')),
        element('time', new Date(m.timestamp * 1000).toLocaleString()));
      if (m.role === 'bot' && m.run_id) {
        if (!seen.has(m.run_id)) {
          const label = element('label'), check = element('input');
          check.type = 'checkbox'; check.checked = selectedRuns.has(m.run_id);
          check.addEventListener('change', () => {
            if (check.checked && selectedRuns.size >= 30) { check.checked = false; error('一次最多可导出 30 轮。'); return; }
            if (check.checked) selectedRuns.add(m.run_id); else selectedRuns.delete(m.run_id);
            updateDraftLinks();
          });
          label.append(check, ' 选择本轮'); head.append(label); seen.add(m.run_id);
        }
        head.append(button('查看本轮 Trace', () => openRun(m.run_id)));
      }
      row.append(head, element('p', m.text));
      for (const file of m.attachments || []) row.append(element('small', '附件：' + file.name));
      list.append(row);
    }
    $('earlier-dialogue').hidden = !hasEarlier;
    updateDraftLinks();
  }
  async function loadDialogue(revision, earlier = false) {
    const version = sessionVersion;
    const query = earlier ? '?before=' + messages[0].sequence : messages.length ? '?after=' + messages.at(-1).sequence : '';
    const data = await api('dialogue' + query);
    if (version !== sessionVersion) return;
    if (earlier || !messages.length) hasEarlier = data.has_more;
    if (!earlier) dialogueRevision = query && data.has_more ? -1 : revision;
    if (earlier) messages.unshift(...data.messages); else messages.push(...data.messages);
    if (data.messages.length || earlier) renderDialogue();
  }
  async function loadRun(revision) {
    const version = sessionVersion, run = traceRun;
    const data = await api('events?run_id=' + encodeURIComponent(run) + '&after=' + (traceRows.at(-1)?.sequence || 0));
    if (version !== sessionVersion || run !== traceRun) return;
    traceRows.push(...data.events); traceRevision = data.has_more ? -1 : revision;
    renderEvents();
  }
  function openRun(id) {
    traceRun = id; traceRows = []; traceRevision = -1; selectedSequence = null;
    $('trace-filter').hidden = !id; $('trace-run').textContent = id ? '本轮 Trace · ' + id : '';
    $('search').value = ''; visibleCount = 100;
    selectTab('events'); renderEvents();
    if (id) exclusive(() => loadRun(-1));
  }
  function childLink(start, label = '打开子 Trace') {
    const url = new URL(location.href);
    url.hash = '';
    url.searchParams.set('delegation', start.event_id);
    if (selectedSession) url.searchParams.set('session_id', selectedSession);
    const link = element('a', label, 'trace-link');
    link.href = url.href;
    return link;
  }
  function renderTraceNav() {
    startsByCall.clear();
    const inputs = new Map(), links = [];
    for (const e of headers) {
      if (e.type === 'run_started') inputs.set(e.run_id, byID.get(e.summary.input_event_id)?.summary.text);
      if (e.type !== 'tool_started' || !e.summary.delegation_bot) continue;
      startsByCall.set(callKey(e), e);
      const link = childLink(e, '');
      link.append(element('strong', e.summary.delegation_bot), element('span', '#' + e.sequence, 'entry-seq'));
      const question = inputs.get(e.run_id);
      if (question) link.append(element('small', question));
      links.push(link);
    }
    $('trace-list').replaceChildren(...links.reverse());
    $('child-traces').hidden = !links.length;
  }
  function delegatedStart(event) {
    if (event.type === 'tool_started' && event.summary.delegation_bot) return event;
    return event.type === 'tool_result' ? startsByCall.get(callKey(event)) : null;
  }
  const error = message => {
    $('error').textContent = message; $('error').hidden = !message;
    if (message) { $('connection').textContent = '连接 / 查询异常'; $('connection-dot').classList.add('off'); }
  };
  async function api(path) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 30000);
    try {
      const response = await fetch(debugRequestURL(path, location.href, selectedSession), {signal:controller.signal, cache:'no-store', credentials:'same-origin'});
      const data = await response.json();
      if (!response.ok) {
        const failure = new Error(data.error || `HTTP ${response.status}`);
        failure.code = data.code;
        throw failure;
      }
      return data;
    } finally { clearTimeout(timeout); }
  }
  async function exclusive(job, interactive = true) {
    if (busy) { if (interactive) pending = job; return; }
    busy = true;
    try { await job(); error(''); }
    catch (err) { error(`${err.message}。Bot 执行不受影响；可重试或检查服务是否仍在运行。`); }
    finally {
      busy = false;
      if (pending) { const next = pending; pending = null; exclusive(next); }
    }
  }
  function section(title, value, open = false, messages = false) {
    const details = element('details');
    details.append(element('summary', title));
    let rendered = false;
    const render = () => {
      if (rendered || !details.open) return;
      rendered = true;
      if (messages && Array.isArray(value)) {
        for (const [index, message] of value.entries()) {
          if (!message || typeof message !== 'object') { details.append(element('pre', JSON.stringify(message))); continue; }
          const toolResult = message.type === 'function_call_output';
          const content = toolResult ? message.output : message.content;
          details.append(element('div', `${index + 1} · ${toolResult ? 'tool' : message.role || message.type || 'message'}`, 'message-role'));
          details.append(element('pre', typeof content === 'string' ? content : JSON.stringify(content ?? message, null, 2)));
          if (content === undefined) continue;
          const bodyKey = toolResult ? 'output' : 'content';
          const extras = Object.fromEntries(Object.entries(message).filter(([key]) => key !== 'role' && key !== bodyKey));
          if (Object.keys(extras).length) details.append(element('pre', JSON.stringify(extras, null, 2)));
        }
      } else details.append(element('pre', typeof value === 'string' ? value : JSON.stringify(value, null, 2)));
    };
    details.addEventListener('toggle', render);
    details.open = open;
    render(); return details;
  }
  // A single JSON tree: no extracted payload cards, no altered/copied data.
  function jsonView(value, expanded = true) {
    const view = element('div', undefined, 'json-view');
    const controls = element('div', undefined, 'json-controls');
    const tree = element('div', undefined, 'json-tree');
    const literal = value => element('span', JSON.stringify(value),
      'json-' + (value === null ? 'null' : typeof value));
    function prefix(parent, key) {
      if (key === null) return;
      parent.append(element('span', JSON.stringify(key), 'json-key'), document.createTextNode(': '));
    }
    function node(value, key, path, comma) {
      const container = value !== null && typeof value === 'object';
      if (!container) {
        const row = element('div', undefined, 'json-line');
        prefix(row, key);
        if (typeof value === 'string' && (value.length > 180 || value.includes('\n'))) {
          const text = element('details', undefined, 'json-text');
          const summary = element('summary');
          const preview = value.length > 120 ? value.slice(0, 120) : value;
          summary.append(literal(preview), element('span',
            ` ${value.length > 120 ? '… · ' : ''}${value.length} 字符 · 点击展开`, 'json-hint'));
          text.append(summary);
          let rendered = false;
          text.addEventListener('toggle', () => {
            if (!text.open || rendered) return;
            rendered = true;
            text.append(element('div', '字符串原文 · 按原换行显示；复制 JSON 时保留转义', 'json-hint'),
              element('pre', value, 'json-string-body'));
          });
          row.append(text);
        } else row.append(literal(value));
        if (comma) row.append(document.createTextNode(','));
        return row;
      }
      const array = Array.isArray(value), entries = Object.entries(value);
      const open = array ? '[' : '{', close = array ? ']' : '}';
      if (!entries.length) {
        const row = element('div', undefined, 'json-line');
        prefix(row, key); row.append(document.createTextNode(open + close + (comma ? ',' : '')));
        return row;
      }
      const group = element('details', undefined, 'json-node');
      const summary = element('summary');
      prefix(summary, key); summary.append(document.createTextNode(open));
      const preview = element('span', ` … ${close}${comma ? ',' : ''}`, 'json-collapsed');
      summary.append(preview);
      const role = !array && typeof value.role === 'string' ? ` · role: ${JSON.stringify(value.role)}` : '';
      summary.append(element('span', ` ${entries.length} ${array ? 'items' : 'fields'}${role}`, 'json-hint'));
      group.append(summary);
      const children = element('div', undefined, 'json-children');
      let position = 0;
      function more() {
        const end = Math.min(position + 50, entries.length);
        for (; position < end; position++) {
          const [childKey, child] = entries[position];
          children.append(node(child, array ? null : childKey, [...path, childKey], position < entries.length - 1));
        }
        if (position < entries.length) {
          const next = button(`展开后续 ${Math.min(50, entries.length - position)} 项（剩余 ${entries.length - position}）`,
            () => { next.remove(); more(); }, 'json-more');
          children.append(next);
        }
      }
      let rendered = false;
      const reveal = () => {
        if (!group.open || rendered) return;
        rendered = true; more(); group.append(children, element('div', close + (comma ? ',' : ''), 'json-close'));
      };
      group.addEventListener('toggle', reveal);
      group.open = path.length ? path[0] !== 'debug' && ((!array && path.length <= 2) || path.at(-1) === 'messages') : expanded;
      reveal(); return group;
    }
    function reset() { tree.replaceChildren(node(value, null, [], false)); }
    controls.append(element('span', 'JSON · 点击括号折叠，点击长字符串阅读原文', 'json-hint'),
      button('折叠嵌套内容', () => {
        for (const item of tree.querySelectorAll('details')) item.open = false;
        const root = tree.querySelector('details'); if (root) root.open = true;
      }), button('重置展开', reset));
    reset(); view.append(controls, tree); return view;
  }
  function setDetail(title, value) {
    $('detail-title').textContent = title;
    $('detail-body').replaceChildren(); $('detail-body').scrollTop = 0;
    copyValue = value; $('copy').hidden = value === null;
  }
  function eventLinks(event) {
    const ids = new Set();
    for (const [key, value] of Object.entries(event.payload)) {
      if (key.endsWith('_event_id')) {
        if (typeof value === 'string') ids.add(value);
      } else if (key.endsWith('_event_ids') && Array.isArray(value)) value.forEach(id => ids.add(id));
    }
    const p = event.payload;
    for (const h of traceRun ? traceRows : headers) {
      if (h.run_id !== event.run_id) continue;
      if ((p.tool_call_id && h.summary.tool_call_id === p.tool_call_id) ||
          (p.request_id && h.summary.request_id === p.request_id)) ids.add(h.event_id);
    }
    ids.delete(event.event_id);
    if (!ids.size) return;
    const links = element('div', undefined, 'links');
    links.append(element('span', '关联事件', 'notice'));
    for (const id of ids) {
      const header = byID.get(id) || traceRows.find(h => h.event_id === id);
      if (header) links.append(button(`#${header.sequence} ${header.type}`, () => selectEvent(header.sequence)));
      else links.append(element('span', `尚未加载 ${id}`, 'notice'));
    }
    $('detail-body').append(links);
  }
  async function showEvent(sequence, version) {
    const event = await api('event/' + sequence);
    if (version !== detailVersion) return;
    setDetail(`#${event.sequence} · ${event.type}`, event);
    const body = $('detail-body');
    const header = byID.get(event.event_id);
    const start = event.type === 'tool_started' && event.payload.delegation ? event : header && delegatedStart(header);
    if (start) body.append(childLink(start, '打开子 Trace · ' + (start.payload?.delegation?.bot || start.summary.delegation_bot)));
    eventLinks(event);
    if (hasModelDiagnostics(event) && !event.debug) body.append(notice(
      '没有模型请求详情。该次调用可能未开启 Debug，或关联记录尚未保存。'));
    body.append(jsonView(event));
  }

  function selectModelDebug(requestId = null) {
    selectedRequest = requestId;
    const version = ++detailVersion;
    exclusive(async () => {
      const detail = requestId !== null;
      const query = detail ? '?request_id=' + encodeURIComponent(requestId) : '';
      let data;
      try { data = await api('model-debug' + query); }
      catch (err) {
        if (version !== detailVersion) return;
        if (err.code !== 'model_diagnostics_unavailable') throw err;
        setDetail('Model request · Debug', null);
        $('detail-body').append(notice(err.message), button('返回请求列表', () => selectModelDebug()));
        return;
      }
      if (version !== detailVersion) return;
      setDetail(detail ? 'Model request · Debug' : 'Model requests · Debug', detail ? data : null);
      const body = $('detail-body');
      if (detail) {
        requestRecord = data;
        requestStatusNode = element('div', modelRequestSummary(data), 'meta');
        body.append(button('返回请求列表', () => selectModelDebug()),
          button('刷新请求', () => selectModelDebug(requestId)),
          requestStatusNode);
        const messages = data.request?.messages ?? data.request?.input;
        if (Array.isArray(messages)) body.append(section('请求消息 · ' + messages.length, messages, false, true));
        if (data.response) body.append(section('模型回复', data.response));
        body.append(jsonView(data, false));
      } else {
        body.append(button('刷新请求', () => selectModelDebug()), element('div', '最近 100 次模型调用（包括尚未结束的请求）', 'meta'));
        for (const row of data.records) body.append(button(
          `${modelRequestSummary(row)} · ${row.request_id}`, () => selectModelDebug(row.request_id), 'entry'));
        if (!data.records.length) body.append(notice('没有模型请求详情。非 Debug 模式不采集完整 prompt。'));
      }
    });
  }

  function selectRunMetadata() {
    const version = ++detailVersion;
    const runs = headers.filter(e => e.type === 'run_started').reverse();
    const run = metadataRun || runs[0]?.run_id;
    if (!run) {
      setDetail('Skills & Tools', null);
      $('detail-body').append(notice('等待首次运行加载 Skill 与工具清单。'), button('刷新目录', selectRunMetadata));
      return;
    }
    exclusive(async () => {
      const data = await api('run-metadata?run_id=' + encodeURIComponent(run));
      if (version !== detailVersion) return;
      setDetail('Skills & Tools', data);
      const controls = element('div', undefined, 'state-controls');
      const select = element('select'); select.setAttribute('aria-label', 'Skill 目录所属运行');
      for (const item of runs) {
        const option = element('option', `#${item.sequence} · ${item.run_id}`);
        option.value = item.run_id; select.append(option);
      }
      select.value = run;
      select.addEventListener('change', () => { metadataRun = select.value; selectRunMetadata(); });
      controls.append(select, button('刷新目录', selectRunMetadata));
      const body = $('detail-body');
      body.append(controls,
        element('div', '本轮开始时的 Skill 与工具清单。环境见下方 JSON；运行中权限变化后的实际工具，以 Model Requests 中对应请求为准。', 'source-note'));
      for (const tool of data.discovery?.tools || []) {
        body.append(element('div', `${tool.name} · ${tool.source} · ${tool.available ? 'Available' : tool.reason}`, 'meta'));
      }
      body.append(jsonView(data));
    });
  }

  function selectEvent(sequence) {
    if (activeTab !== 'events') { selectedSequence = sequence; selectTab('events'); return; }
    selectedSequence = sequence; const version = ++detailVersion;
    renderEvents();
    exclusive(() => showEvent(sequence, version));
  }
  function resetSession(id) {
    selectedRequest = null;
    requestRecord = null; requestStatusNode = null;
    selectedSession = id;
    currentRow = id ? {...sessionRows.get(id), session_id:id} : null;
    ++sessionVersion;
    messages.length = 0; selectedRuns.clear(); dialogueRevision = -1; hasEarlier = false;
    traceRun = null; traceRows = []; traceRevision = -1; $('trace-filter').hidden = true;
    renderDialogue();
    headers.length = 0; byID.clear(); cursor = 0; selectedSequence = null; metadataRun = null;
    visibleCount = 100; ++detailVersion; pending = null;
    renderTraceNav(); renderEvents();
    setDetail('Event details', null);
    $('detail-body').append(notice(id ? '选择事件查看完整 JSON。' : '暂无会话，发送消息后刷新会话列表。'));
  }
  const shortID = id => id.length > 32 ? id.slice(0, 14) + '…' + id.slice(-12) : id;
  const excerpt = row => row?.preview?.trim().replace(/\s+/g, ' ') || (row?.seenOpening ? '首条消息无文字' : '暂无用户发言');
  const activity = row => Number.isFinite(row?.updated_at) ? sessionDate.format(row.updated_at * 1000) : '';
  function showCurrentSession() {
    const id = currentRow?.session_id || selectedSession;
    const label = id ? excerpt(currentRow) : '暂无会话';
    $('session-preview').textContent = label;
    $('session-time').textContent = activity(currentRow) || (id ? shortID(id) : '');
    $('session-select').title = id || '';
    $('session').hidden = multiSession;
    if (!multiSession) {
      $('session').textContent = [label, activity(currentRow) || (id && shortID(id))].filter(Boolean).join(' · ');
      $('session').title = id || '';
    }
  }
  function chooseSession(id) {
    $('session-picker').hidePopover();
    $('session-select').focus();
    if (id === selectedSession) return;
    const url = new URL(location.href); url.hash = ''; url.searchParams.set('session_id', id);
    if (typeof history !== 'undefined') history.replaceState(null, '', url);
    returnEvent = null;
    // In-flight reads keep their old URL but their results are discarded.
    resetSession(id);
    selectTab('events'); showCurrentSession();
  }
  function renderSessionOptions() {
    const list = $('session-options'), today = new Date(), yesterday = new Date(today);
    yesterday.setDate(today.getDate() - 1);
    list.replaceChildren();
    function add(row, current) {
      const id = row.session_id, option = button('', () => chooseSession(id), 'session-option');
      option.value = id; option.title = id;
      option.setAttribute('aria-current', String(current));
      option.append(element('strong', excerpt(row)), element('small', [activity(row), shortID(id)].filter(Boolean).join(' · ')));
      list.append(option);
    }
    if (selectedSession && !sessionRows.has(selectedSession)) {
      list.append(element('h3', '当前会话')); add(currentRow || {session_id:selectedSession}, true);
    }
    let group;
    for (const row of sessionRows.values()) {
      const day = new Date(row.updated_at * 1000).toDateString();
      const label = day === today.toDateString() ? '今天' : day === yesterday.toDateString() ? '昨天' : '更早';
      if (label !== group) { group = label; list.append(element('h3', group)); }
      add(row, row.session_id === selectedSession);
    }
    if (!selectedSession && !sessionRows.size) list.append(notice('暂无会话。发送消息后可刷新列表。'));
  }
  async function loadSessions(after = null) {
    const data = await api('sessions?order=recent&limit=30' + (after ? '&after=' + encodeURIComponent(after) : ''));
    sessionsLoaded = true; sessionCursor = data.cursor;
    if (!after) sessionRows.clear();
    for (const row of data.sessions) sessionRows.set(row.session_id, row);
    if (!selectedSession && data.sessions.length) resetSession(data.sessions[0].session_id);
    if (sessionRows.has(selectedSession)) currentRow = {...sessionRows.get(selectedSession)};
    showCurrentSession(); renderSessionOptions();
    $('session-next').hidden = !data.has_more;
    if (after && data.sessions.length) {
      Array.from($('session-options').querySelectorAll('button')).find(b => b.value === data.sessions[0].session_id)?.focus();
    }
  }
  function showStateControls() {
    const controls = element('div', undefined, 'state-controls');
    const select = element('select'); select.setAttribute('aria-label', 'DST 数据来源');
    for (const [value, label] of Object.entries({stored:'Store 恢复状态', live:'当前进程内存状态', snapshot:'数据库物理快照'})) {
      const option = element('option', label); option.value = value; select.append(option);
    }
    select.value = stateSource;
    select.addEventListener('change', () => { stateSource = select.value; selectState(); });
    controls.append(select, button('刷新状态', selectState)); $('detail-body').append(controls);
  }
  function selectState() {
    const version = ++detailVersion, source = stateSource;
    exclusive(async () => {
      const data = await api('state?source=' + source);
      if (version !== detailVersion) return;
      setDetail('DST · 状态查看', data); showStateControls();
      const notes = {
        stored:'由 Store 中的快照及事件恢复。表示已提交、可恢复的状态，不代表进程中尚未保存的变化。',
        live:'当前或最近一次 Processor 的内存副本，可能包含未提交变化。revision 是最近一次成功保存的版本。',
        snapshot:'数据库中实际保存的缓存快照，可能落后于最新事件。本视图展示原始缓存，不将其视为已校验的最新 DST。',
      };
      $('detail-body').append(element('div', notes[source], 'source-note'));
      if (!data.available) { $('detail-body').append(notice('当前没有这个来源的状态。会话尚未保存、执行尚未开始或快照尚未生成时，这是正常情况。')); return; }
      $('detail-body').append(element('div', `事件位置 #${data.last_sequence ?? '未知'} · revision ${data.revision ?? '不适用'} · 手动刷新`, 'meta'));
      for (const [key, value] of Object.entries(data.state || {})) {
        if (key === 'context_messages') {
          $('detail-body').append(element('div', 'context_messages · 事件推导上下文', 'detail-label'), jsonView(value));
        } else $('detail-body').append(section(key, value, ['execution','active_skill'].includes(key)));
      }
      $('detail-body').append(section('完整数据 JSON', data));
    });
  }
  function renderEvents() {
    let events = traceRun ? traceRows : headers;
    const search = $('search').value.toLowerCase().trim();
    if (search) events = events.filter(event => JSON.stringify(event).toLowerCase().includes(search));
    $('count').textContent = events.length > visibleCount ? `最近 ${visibleCount} / 共 ${events.length} 项` : `${events.length} 项`;
    const container = $('events'); container.replaceChildren();
    const displayed = events.slice(-visibleCount);
    if (!displayed.length) container.append(notice(headers.length ? '当前筛选条件下没有事件。' : '等待当前会话的第一条消息……'));
    for (const event of displayed) {
      const s = event.summary;
      const failed = ['error', 'blocked', 'failed'].includes(s.status);
      const tCls = event.type === 'bot_utter' ? (s.tool && !s.text ? 'type-tool' : 'type-bot')
        : (typeClasses[event.type] || 'type-meta');
      const item = button('', () => selectEvent(event.sequence), 'entry' +
        (event.sequence === selectedSequence ? ' selected' : '') +
        (failed ? ' error' : '') + (['user_utter','bot_utter'].includes(event.type) ? ' message' : ''));
      item.id = 'event-' + event.event_id;
      const top = element('div', undefined, 'entry-top');
      top.append(element('span', '#' + event.sequence, 'entry-seq'),
        element('span', event.type, 'entry-label ' + tCls),
        element('span', s.status || '', 'entry-status'),
        element('time', new Date(event.timestamp * 1000).toLocaleTimeString()));
      item.append(top);
      const sub = s.text || (s.tool
        ? s.tool + (s.skill && s.skill !== s.tool ? ' · ' + s.skill : '')
          + (s.resource_kind ? ' · ' + s.resource_kind + ': ' + (s.resource_skill || '') : '')
        : s.skill || s.purpose || s.error_type || '');
      if (sub) item.append(element('span', sub, 'entry-sub'));
      const start = delegatedStart(event) || (event.type === 'tool_result' && traceRun &&
        traceRows.find(h => h.type === 'tool_started' && h.summary.delegation_bot && callKey(h) === callKey(event)));
      if (start) {
        const row = element('div', undefined, 'delegated-row');
        row.append(item, childLink(start));
        container.append(row);
      } else container.append(item);
    }
    $('more').hidden = events.length <= visibleCount;
  }
  async function poll() {
    clearTimeout(timer);
    let requestCompleted = false;
    if (!document.hidden && !paused && !busy) {
      await exclusive(async () => {
        let version = sessionVersion;
        let info = await api('info');
        if (version !== sessionVersion) return;
        multiSession = !!info.multi_session;
        $('session-controls').hidden = !multiSession;
        if (multiSession && !sessionsLoaded) {
          await loadSessions(); version = sessionVersion;
          info = await api('info');
          if (version !== sessionVersion) return;
        }
        const revision = info.metadata?.last_sequence || 0;
        const data = revision > cursor ? await api('events?after=' + cursor + '&limit=100')
          : {events:[], after_sequence:cursor};
        if (version !== sessionVersion) return;
        for (const header of data.events) { if (!byID.has(header.event_id)) { headers.push(header); byID.set(header.event_id, header); } }
        cursor = data.after_sequence;
        $('bot-name').textContent = info.bot;
        if (info.session_id) {
          currentRow = currentRow?.session_id === info.session_id ? currentRow : {session_id:info.session_id};
          if (!currentRow.preview && !currentRow.seenOpening) {
            const first = data.events.find(e => e.type === 'user_utter');
            if (first) { currentRow.preview = first.summary.text; currentRow.seenOpening = true; }
          }
          if (info.metadata) currentRow.updated_at = info.metadata.updated_at;
        }
        showCurrentSession();
        $('cursor').textContent = `已读取至 #${cursor} / 已提交 #${info.metadata?.last_sequence || 0}`;
        $('execution-progress').textContent = executionProgressSummary(info.progress);
        $('connection').textContent = paused ? '已暂停 · 可继续查详情' : '已连接 · 增量刷新'; $('connection-dot').classList.toggle('off', paused);
        if (data.events.length) {
          renderTraceNav(); renderEvents();
          const target = byID.get(returnEvent);
          if (target) {
            returnEvent = null;
            visibleCount = Math.max(visibleCount, headers.length - headers.indexOf(target));
            selectEvent(target.sequence);
            $(`event-${target.event_id}`)?.scrollIntoView({block:'nearest'});
          }
        }
        if (info.session_id && activeTab === 'dialogue' && dialogueRevision !== revision) await loadDialogue(revision);
        if (info.session_id && activeTab === 'events' && traceRun && traceRevision !== revision) await loadRun(revision);
        if (activeTab === 'requests' && selectedRequest && requestRecord?.status === 'running') {
          // Poll small headers while waiting, not multi-megabyte prompt bodies.
          const records = await api('model-debug');
          if (version !== sessionVersion) return;
          const row = records.records.find(r => r.request_id === selectedRequest);
          requestCompleted = !!row && row.status !== 'running';
          if (!requestCompleted && requestStatusNode) requestStatusNode.textContent = modelRequestSummary(requestRecord);
        }
      }, false);
    }
    if (activeTab === 'requests' && !paused && !busy && !document.hidden && (!selectedRequest || requestCompleted))
      selectModelDebug(selectedRequest);
    clearTimeout(timer); timer = setTimeout(poll, 1000);
  }
  $('pause').addEventListener('click', () => {
    paused = !paused; $('pause').textContent = paused ? '继续刷新' : '暂停刷新';
    $('connection').textContent = paused ? '已暂停 · 可继续查详情' : '正在连接';
    $('connection-dot').classList.toggle('off', paused); if (!paused) poll();
  });
  if (pageURL.searchParams.has('delegation')) {
    const parentURL = new URL(pageURL);
    parentURL.hash = 'event-' + parentURL.searchParams.get('delegation');
    parentURL.searchParams.delete('delegation');
    $('parent-trace').href = parentURL.href;
    $('parent-trace').hidden = false;
  }
  $('earlier-dialogue').addEventListener('click', () => exclusive(() => loadDialogue(dialogueRevision, true)));
  $('all-events').addEventListener('click', () => openRun(null));
  $('search').addEventListener('input', renderEvents);
  const picker = $('session-picker');
  function placePicker() {
    const rect = $('session-select').getBoundingClientRect();
    const below = innerHeight - rect.bottom - 12, above = rect.top - 12;
    const up = below < 200 && above > below;
    picker.style.left = Math.max(12, Math.min(rect.left, innerWidth - Math.min(420, innerWidth - 24) - 12)) + 'px';
    picker.style.top = up ? 'auto' : rect.bottom + 4 + 'px';
    picker.style.bottom = up ? innerHeight - rect.top + 4 + 'px' : 'auto';
    picker.style.maxHeight = Math.max(0, Math.min(480, (up ? above : below) - 4)) + 'px';
  }
  picker.addEventListener('beforetoggle', e => {
    if (e.newState === 'open') { renderSessionOptions(); placePicker(); }
  });
  picker.addEventListener('toggle', e => {
    if (e.newState === 'open') (picker.querySelector('[aria-current="true"]')
      || picker.querySelector('.session-option') || $('session-refresh')).focus();
  });
  function reposition() { if (picker.matches(':popover-open')) placePicker(); }
  window.addEventListener('resize', reposition);
  window.addEventListener('scroll', reposition);
  document.querySelector('.sidebar').addEventListener('scroll', reposition);
  picker.addEventListener('keydown', event => {
    if (!['ArrowDown','ArrowUp','Home','End'].includes(event.key)) return;
    const options = [...$('session-options').querySelectorAll('button')];
    if (!options.length) return;
    event.preventDefault();
    const index = options.indexOf(document.activeElement);
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? options.length - 1
      : Math.max(0, Math.min(options.length - 1, index + (event.key === 'ArrowDown' ? 1 : -1)));
    options[next].focus();
  });
  $('session-refresh').addEventListener('click', () => exclusive(() => loadSessions()));
  $('session-next').addEventListener('click', () => exclusive(() => loadSessions(sessionCursor)));
  $('more').addEventListener('click', () => { visibleCount += 100; renderEvents(); });
  function selectTab(tab) {
    activeTab = tab; ++detailVersion;
    expandDetail(false);
    setDetail(tab === 'events' ? 'Event details' : tab, null);
    $('detail-body').append(notice('加载中…'));
    document.querySelector('.workspace').classList.toggle('single-view', tab !== 'events');
    $('dialogue-panel').hidden = tab !== 'dialogue'; $('detail-panel').hidden = tab === 'dialogue';
    for (const name of tabs) {
      const node = $('tab-' + name), selected = name === tab;
      node.classList.toggle('selected', selected);
      node.setAttribute('aria-selected', String(selected));
      node.tabIndex = selected ? 0 : -1;
    }
    $('detail-panel').setAttribute('aria-label', tab === 'events' ? 'Event details' : tab);
    if (tab === 'dialogue') renderDialogue();
    else if (tab === 'events') {
      if (selectedSequence !== null) selectEvent(selectedSequence);
      else { setDetail('Event details', null); $('detail-body').append(notice('选择事件查看完整 JSON。')); }
    } else if (tab === 'skills') selectRunMetadata();
    else if (tab === 'requests') selectModelDebug();
    else if (tab === 'dst') selectState();
  }
  const tabs = ['events', 'dialogue', 'skills', 'requests', 'dst'];
  for (const [index, tab] of tabs.entries()) {
    $('tab-' + tab).addEventListener('click', () => selectTab(tab));
    $('tab-' + tab).addEventListener('keydown', event => {
      if (!['ArrowUp', 'ArrowDown', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
        : (index + (event.key === 'ArrowDown' ? 1 : -1) + tabs.length) % tabs.length;
      $('tab-' + tabs[next]).focus(); selectTab(tabs[next]);
    });
  }
  function expandDetail(expanded) {
    document.querySelector('.workspace').classList.toggle('detail-expanded', expanded);
    $('expand-detail').textContent = expanded ? '还原布局' : '放大详情';
    $('expand-detail').setAttribute('aria-expanded', String(expanded));
  }
  $('expand-detail').addEventListener('click', () => {
    expandDetail(!document.querySelector('.workspace').classList.contains('detail-expanded'));
  });
  document.addEventListener('keydown', event => { if (event.key === 'Escape') expandDetail(false); });
  $('copy').addEventListener('click', async () => {
    try { await navigator.clipboard.writeText(JSON.stringify(copyValue, null, 2)); $('copy').textContent = '已复制'; setTimeout(() => { $('copy').textContent = '复制 JSON'; }, 1200); }
    catch { error('浏览器未允许复制，请在原始 JSON 中选取文本。'); }
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) poll(); });
  selectTab('events'); renderEvents(); poll();
}
if (typeof document !== 'undefined') boot();
