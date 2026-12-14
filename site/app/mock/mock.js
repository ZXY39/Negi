/* 离线演示层：拦掉 fetch 与 WebSocket，用一份演示状态驱动真实前端。
 *
 * - 静态视图（记忆、表情包、外部、沙箱、模型、Skill、Tool、日志…）走 fixtures.js 里裁剪过的录制响应。
 * - 会话、任务、节点树由下面这份演示状态实时生成，并按时间推帧：
 *   发消息 → 工具行逐步出现 → 回复流式出来 → 任务卡更新；节点树逐个节点跑完。
 * - window.__demo 给外层页面用：send(文字) 走真实输入框，run(动作) 触发脚本，openView(板块) 切视图。
 */
(() => {
  const FIXTURES = window.__MOCK_FIXTURES__ || {};
  const DEMO = window.__DEMO__ || { sessions: [], tasks: [], tree: [], node_trace: {} };
  const params = new URLSearchParams(location.search);
  const MODE = params.get('demo') || 'ceo';
  const AUTO = params.get('auto') !== '0';
  const MISSES = (window.__MOCK_MISSES__ = []);
  const DEMO_TASK = 'task:demo0001';

  const nowIso = () => new Date().toISOString();
  const jsonResponse = (data, status = 200) =>
    new Response(JSON.stringify(data), { status, headers: { 'Content-Type': 'application/json; charset=utf-8' } });

  /* 演示页不该碰真实麦克风：直接拒绝，前端会自己提示。 */
  try {
    if (navigator.mediaDevices) {
      navigator.mediaDevices.getUserMedia = () =>
        Promise.reject(new DOMException('演示不录音', 'NotAllowedError'));
    }
  } catch (error) {
    /* 没有 mediaDevices 时前端本来就不录音 */
  }

  /* 九个 iframe 同源，共用 localStorage 会互相串视图：每个 iframe 用自己的内存存储。 */
  const memoryStorage = () => {
    const data = new Map();
    return {
      getItem: (key) => (data.has(key) ? data.get(key) : null),
      setItem: (key, value) => { data.set(key, String(value)); },
      removeItem: (key) => { data.delete(key); },
      clear: () => { data.clear(); },
      key: (index) => [...data.keys()][index] ?? null,
      get length() { return data.size; },
    };
  };
  try {
    Object.defineProperty(window, 'localStorage', { value: memoryStorage(), configurable: true });
    Object.defineProperty(window, 'sessionStorage', { value: memoryStorage(), configurable: true });
  } catch (error) {
    /* 存储被禁用时前端会自己退回内存态 */
  }

  /* ------------------------------------------------------------ 状态 */

  const state = {
    sessions: DEMO.sessions.map((session) => ({
      ...session,
      running: false,
      messages: session.messages.map(([role, content], index) => ({
        role,
        content,
        turn_id: `seed-${index}`,
        timestamp: '2026-12-14T15:00:00',
      })),
    })),
    tasks: DEMO.tasks.map((task) => ({
      ...task,
      tokens: { input: task.tokens[0], output: task.tokens[1], cache: task.tokens[2], calls: task.tokens[3] },
    })),
    nodes: {},
    snapshotVersion: 1,
    activeSessionId: DEMO.active_session_id,
    turnSeq: 0,
    taskSeq: 0,
  };

  DEMO.tree.forEach(([nodeId, parent, title, goal]) => {
    state.nodes[nodeId] = {
      node_id: nodeId,
      task_id: DEMO_TASK,
      parent_node_id: parent,
      title,
      goal,
      status: parent ? 'queued' : 'running',
    };
  });

  const sessionById = (id) => state.sessions.find((item) => item.session_id === id);
  const activeSession = () => sessionById(state.activeSessionId) || state.sessions[0];
  const taskById = (id) => state.tasks.find((item) => item.task_id === id);

  /* 表情包图片走 <img>，不经过 fetch：把真实图片地址换成本地占位图。 */
  const STICKER_PLACEHOLDER = `data:image/svg+xml;utf8,${encodeURIComponent(
    "<svg xmlns='http://www.w3.org/2000/svg' width='96' height='96'><rect width='96' height='96' rx='12' fill='#eef1f3'/><circle cx='48' cy='42' r='17' fill='#cfd6db'/><rect x='28' y='68' width='40' height='6' rx='3' fill='#cfd6db'/></svg>",
  )}`;

  function patchStickerImages() {
    document.querySelectorAll('img[src*="/api/resources/stickers/image"]').forEach((image) => {
      image.src = STICKER_PLACEHOLDER;
    });
  }

  let stickerPatchQueued = false;
  new MutationObserver(() => {
    if (stickerPatchQueued) return;
    stickerPatchQueued = true;
    requestAnimationFrame(() => {
      stickerPatchQueued = false;
      patchStickerImages();
    });
  }).observe(document.documentElement, { childList: true, subtree: true, attributes: true, attributeFilter: ['src'] });

  /* ------------------------------------------------------------ 序列化 */

  function sessionItem(session) {
    const replies = session.messages.filter((item) => item.role === 'assistant').length;
    return {
      session_id: session.session_id,
      title: session.title,
      rename_title: session.title,
      preview_text: session.preview_text,
      message_count: session.messages.length,
      reply_seq: replies,
      created_at: '2026-12-10T09:00:00',
      updated_at: nowIso(),
      last_llm_output_at: nowIso(),
      is_active: session.session_id === state.activeSessionId,
      is_running: !!session.running,
      status: session.running ? 'running' : '',
      task_defaults: {},
      session_family: session.family,
      session_origin: session.origin,
      channel_id: session.channel,
      chat_type: session.family === 'channel' ? 'group' : 'direct',
      trust: 'owner',
      is_readonly: false,
      can_message: true,
      can_rename: true,
      can_delete: true,
      hides_on_delete: false,
      pending_interrupt_count: 0,
      has_pending_interrupts: false,
    };
  }

  function channelGroups() {
    const groups = new Map();
    state.sessions.forEach((session) => {
      if (session.family !== 'channel') return;
      if (!groups.has(session.channel)) {
        groups.set(session.channel, { channel_id: session.channel, label: 'QQ 群', items: [] });
      }
      groups.get(session.channel).items.push(sessionItem(session));
    });
    return [...groups.values()];
  }

  function sessionsResponse() {
    const active = activeSession();
    return {
      ok: true,
      items: state.sessions.map(sessionItem),
      channel_groups: channelGroups(),
      active_session_id: active.session_id,
      active_session_family: active.family,
    };
  }

  function snapshotMessages(session) {
    return session.messages.map((message) => ({
      role: message.role,
      content: message.content,
      turn_id: message.turn_id,
      sender_label: message.role === 'user' ? '你' : 'Negi',
      sender_id: message.role === 'user' ? 'demo-user' : 'demo-agent',
      timestamp: message.timestamp,
    }));
  }

  function taskItem(task) {
    return {
      task_id: task.task_id,
      session_id: state.activeSessionId,
      title: task.title,
      brief: task.brief,
      user_request: task.brief,
      status: task.status,
      failure_class: task.status === 'failed' ? 'tool_error' : '',
      final_acceptance: { required: false, prompt: '', node_id: '', status: 'pending' },
      retry_count: 0,
      retry_history: [],
      recovery_notice: '',
      is_unread: false,
      is_paused: !!task.paused,
      standby: !!task.standby,
      continuous: !!task.continuous,
      created_at: task.created,
      updated_at: task.updated,
      finished_at: task.finished,
      last_run_at: task.last_run,
      max_depth: 20,
      token_usage: {
        tracked: true,
        input_tokens: task.tokens.input,
        output_tokens: task.tokens.output,
        cache_hit_tokens: task.tokens.cache,
        effective_input_tokens: task.tokens.input,
        call_count: task.tokens.calls,
        calls_with_usage: task.tokens.calls,
        calls_without_usage: 0,
        is_partial: task.status === 'in_progress',
      },
      disk_usage_bytes: task.disk,
      node_count: task.node_count,
      error_count: 0,
      error_node_count: 0,
      metadata: {},
    };
  }

  function workerBlock() {
    const payload = {
      pressure_sample_at: nowIso(),
      tool_pressure_sample_at: nowIso(),
      pressure_sample_age_ms: 120,
      machine_pressure_available: true,
      machine_pressure_cpu_percent: 23.4,
      machine_pressure_memory_percent: 61.2,
      machine_pressure_disk_busy_percent: 0.4,
      machine_pressure_disk_busy_available: true,
      machine_disk_free_bytes: 128000000000,
      budget_state: 'normal',
      tool_pressure_state: 'normal',
      worker_execution_state: 'normal',
      disk_emergency_active: false,
      disk_emergency_since: '',
      tool_queue_running_count: 0,
      tool_queue_waiting_count: 0,
      entry_gate_running_total: 0,
      entry_gate_limits_total: 12,
      entry_gate_queued_total: 0,
    };
    return { worker_id: 'worker-demo', role: 'main', status: 'online', updated_at: nowIso(), payload };
  }

  function workerStatus() {
    const worker = workerBlock();
    return {
      ok: true,
      worker,
      worker_online: true,
      worker_state: 'online',
      worker_last_seen_at: nowIso(),
      worker_control_available: true,
      worker_stale_after_seconds: 15,
      ...worker.payload,
    };
  }

  function tasksResponse() {
    const status = workerStatus();
    return { ...status, session_id: 'all', scope: 1, items: state.tasks.map(taskItem) };
  }

  function nodeChildren(nodeId) {
    return Object.values(state.nodes).filter((node) => node.parent_node_id === nodeId).map((node) => node.node_id);
  }

  function nodeEntry(node) {
    const children = nodeChildren(node.node_id);
    return {
      node_id: node.node_id,
      task_id: node.task_id,
      parent_node_id: node.parent_node_id,
      depth: node.parent_node_id ? 1 : 0,
      node_kind: 'execution',
      status: node.status,
      is_paused: false,
      pause_requested: false,
      pause_reason: '',
      pause_remark: '',
      title: node.title,
      goal: node.goal,
      detail_level: 'summary',
      prompt_summary: node.goal,
      updated_at: nowIso(),
      children_fingerprint: JSON.stringify({ auxiliary_child_ids: children, default_round_id: '', rounds: [] }),
      default_round_id: '',
      rounds: [],
      auxiliary_child_ids: children,
      pending_notice_count: 0,
      distribution_status: '',
      parent_visible: true,
      acceptance_handshake_state: node.status === 'success' ? 'accepted' : '',
      continuous: false,
      wait_external: false,
    };
  }

  function nodesById() {
    const out = {};
    Object.values(state.nodes).forEach((node) => { out[node.node_id] = nodeEntry(node); });
    return out;
  }

  function runtimeSummary(activeIds = []) {
    return {
      active_node_ids: activeIds,
      runnable_node_ids: [],
      waiting_node_ids: [],
      stale_node_ids: [],
      dispatch_limits: { max_parallel: 3 },
      dispatch_running: {},
      dispatch_queued: {},
      dispatch_pool: 3,
      distribution: {},
      frames: activeIds.map((nodeId) => liveFrame(nodeId, 'tool_running')),
      frames_partial: false,
    };
  }

  function liveFrame(nodeId, phase, toolCalls = []) {
    return {
      node_id: nodeId,
      stale: false,
      phase,
      await_marker: '',
      tool_calls: toolCalls,
      child_pipelines: [],
      model_retry_status: null,
    };
  }

  function taskDetail(task) {
    const root = state.nodes['node:demo-root'];
    const active = Object.values(state.nodes).filter((node) => node.status === 'running').map((node) => node.node_id);
    return {
      ok: true,
      task: taskItem(task),
      summary: {
        task_id: task.task_id,
        status: task.status,
        brief: task.brief,
        updated_at: task.updated,
        total_nodes: Object.keys(state.nodes).length,
        total_rounds: 0,
        total_model_calls: task.tokens.calls,
        active_node_count: active.length,
        runnable_node_count: 0,
        waiting_node_count: 0,
        token_usage_by_model: [],
      },
      runtime_summary: runtimeSummary(active),
      root_node: root ? nodeEntry(root) : null,
      frontier: [],
      counts: {
        total_nodes: Object.keys(state.nodes).length,
        total_rounds: 0,
        total_model_calls: task.tokens.calls,
        active_node_count: active.length,
        runnable_node_count: 0,
        waiting_node_count: 0,
      },
      recent_model_calls: [],
    };
  }

  function nodeDetail(node) {
    const steps = (DEMO.node_trace[node.node_id] || []).map(([tool, args, out], index) => ({
      tool_call_id: `${node.node_id}-call-${index + 1}`,
      tool_name: tool,
      arguments_text: args,
      output_text: out,
      output_ref: '',
      started_at: '2026-12-14T16:20:00',
      finished_at: '2026-12-14T16:20:02',
      elapsed_seconds: 1.4,
      status: 'success',
    }));
    const finalOutput = steps.length ? steps[steps.length - 1].output_text : '';
    return {
      node_id: node.node_id,
      task_id: node.task_id,
      parent_node_id: node.parent_node_id,
      node_kind: 'execution',
      status: node.status,
      title: node.title,
      goal: node.goal,
      prompt: node.goal,
      final_output: finalOutput,
      final_output_preview: finalOutput,
      failure_reason: '',
      check_result: '',
      detail_level: 'full',
      is_paused: false,
      pause_reason: '',
      execution_trace: {
        initial_prompt: node.goal,
        turns: [
          {
            seq: 1,
            text: node.goal,
            text_ref: '',
            created_at: '2026-12-14T16:20:00',
            status: 'success',
            thinking: { seconds: 2, chars: 60, est_tokens: 20, tokens: 0, text: '', text_truncated: false },
            tools: steps,
          },
        ],
        tool_steps: steps,
        final_output: finalOutput,
        acceptance_result: '',
      },
      execution_trace_summary: finalOutput,
      execution_trace_total_turns: 1,
      execution_trace_window: { total_turns: 1 },
      message_list: [],
      sent_message_list: [],
      submission_history: [],
      verdict_history: [],
      token_usage: { input_tokens: 18400, output_tokens: 2100, cache_hit_tokens: 15200, call_count: 3 },
      model_retry_status: null,
      updated_at: nowIso(),
    };
  }

  /* ------------------------------------------------------------ fetch */

  const shapeOf = (path) =>
    path
      .replace(/task(?::|%3A)[0-9a-f]+/gi, 'task:{t}')
      .replace(/node(?::|%3A)[0-9a-f]+/gi, 'node:{n}')
      .replace(/(?:web|ext|internal)(?::|%3A)[^/]+/gi, '{s}');

  function applyIds(entry, path) {
    let body = entry.body;
    const wanted = (path.match(/(?:web|ext|internal)(?::|%3A)[^/]+/i) || [])[0];
    if (wanted) {
      const decoded = decodeURIComponent(wanted);
      ['ext', 'web', 'internal'].forEach((prefix) => {
        body = body.split(`${prefix}:示例会话示例编号`).join(decoded);
      });
    }
    return new Response(body, { status: entry.status || 200, headers: { 'Content-Type': entry.contentType || 'application/json' } });
  }

  function route(method, path, search) {
    const decoded = decodeURIComponent(path);
    let match;

    if (path === '/api/ceo/sessions' && method === 'GET') return jsonResponse(sessionsResponse());
    if (path === '/api/ceo/uploads') return jsonResponse({ ok: true, items: [] });

    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/activate$/))) {
      const session = sessionById(match[1]) || activeSession();
      state.activeSessionId = session.session_id;
      return jsonResponse({ ok: true, session_id: session.session_id, item: sessionItem(session) });
    }
    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/tool-jobs$/))) {
      return jsonResponse({ ok: true, session_id: match[1], count: 0, items: [], finished: [] });
    }
    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/pending-interrupts$/))) {
      return jsonResponse({ ok: true, items: [] });
    }
    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/compress-context$/))) {
      return jsonResponse({ ok: true, item: { status: 'idle', state: 'idle' } });
    }
    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/tool-arguments$/))) {
      return jsonResponse({ ok: true, item: { arguments_text: '', arguments_path: '' } });
    }

    if (path === '/api/tasks' || path === '/api/tasks/worker-status') {
      return jsonResponse(path === '/api/tasks' ? tasksResponse() : workerStatus());
    }
    if ((match = decoded.match(/^\/api\/tasks\/([^/]+)$/))) {
      const task = taskById(match[1]);
      return task ? jsonResponse(taskDetail(task)) : jsonResponse({ ok: false, error: 'not_found' }, 404);
    }
    if ((match = decoded.match(/^\/api\/tasks\/([^/]+)\/tree-snapshot$/))) {
      return jsonResponse({
        ok: true,
        task_id: match[1],
        root_node_id: 'node:demo-root',
        generated_at: nowIso(),
        snapshot_version: String(state.snapshotVersion),
        nodes_by_id: nodesById(),
        truncated: false,
        total_node_count: Object.keys(state.nodes).length,
        next_after_node_id: '',
      });
    }
    if ((match = decoded.match(/^\/api\/tasks\/([^/]+)\/tree-reconciliation$/))) {
      const task = taskById(match[1]);
      return jsonResponse({
        ok: true,
        task_id: match[1],
        nodes_by_id: nodesById(),
        task_updated_at: task ? task.updated : nowIso(),
        task_status: task ? task.status : 'in_progress',
        snapshot_version: String(state.snapshotVersion),
      });
    }
    if ((match = decoded.match(/^\/api\/tasks\/([^/]+)\/(processes|tool-jobs|artifacts)$/))) {
      return jsonResponse({ ok: true, task_id: match[1], count: 0, items: [] });
    }
    if ((match = decoded.match(/^\/api\/tasks\/([^/]+)\/pause-state$/))) {
      const task = taskById(match[1]);
      return jsonResponse({
        ok: true,
        task_id: match[1],
        is_paused: task ? !!task.paused : false,
        pause_requested: false,
        worker_state: 'online',
        draining: false,
      });
    }
    if ((match = decoded.match(/^\/api\/tasks\/([^/]+)\/nodes\/([^/]+)$/))) {
      const node = state.nodes[match[2]];
      return node ? jsonResponse({ ok: true, item: nodeDetail(node) }) : jsonResponse({ ok: false, error: 'not_found' }, 404);
    }
    if ((match = decoded.match(/^\/api\/tasks\/([^/]+)\/nodes\/([^/]+)\/(chatbox|error-log|spawn-rounds|messages|message-page|trace-turns|tool-arguments|latest-context|tree-subtree)$/))) {
      const [, taskId, nodeId, kind] = match;
      if (kind === 'chatbox') return jsonResponse({ ok: true, messages: [], unread_count: 0 });
      if (kind === 'error-log') return jsonResponse({ ok: true, task_id: taskId, node_id: nodeId, items: [] });
      if (kind === 'spawn-rounds') {
        return jsonResponse({ ok: true, node_id: nodeId, task_id: taskId, spawn_review_rounds: [], spawn_review_rounds_total: 0 });
      }
      if (kind === 'tree-subtree') {
        return jsonResponse({ ok: true, task_id: taskId, node_id: nodeId, nodes_by_id: {}, rounds: [], snapshot_version: String(state.snapshotVersion) });
      }
      if (kind === 'tool-arguments' || kind === 'latest-context') return jsonResponse({ ok: true, item: null });
      if (kind === 'trace-turns' || kind === 'message-page') return jsonResponse({ ok: true, turns: [], items: [], has_more: false });
      return jsonResponse({ ok: true, message_list: [], sent_message_list: [] });
    }

    if (path.startsWith('/api/resources/stickers/image')) {
      const gif = 'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
      const binary = atob(gif);
      const bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
      return new Response(bytes, { status: 200, headers: { 'Content-Type': 'image/gif' } });
    }

    const key = `${method} ${path}${search ? `?${search}` : ''}`;
    const entry = FIXTURES[key] || FIXTURES[`${method} ${path}`] || FIXTURES[`${method} ${shapeOf(path)}`];
    if (entry) return applyIds(entry, path);

    MISSES.push(key);
    return jsonResponse({ ok: true, items: [], item: null });
  }

  window.fetch = (input, init = {}) => {
    const raw = typeof input === 'string' ? input : (input && input.url) || '';
    const url = new URL(raw, location.href);
    const method = String(init.method || (input && input.method) || 'GET').toUpperCase();
    return Promise.resolve(route(method, url.pathname, url.search.replace(/^\?/, '')));
  };

  /* ------------------------------------------------------------ WebSocket */

  const sockets = new Set();
  let seq = 0;

  class MockSocket {
    constructor(url) {
      this.url = String(url);
      this.readyState = 0;
      this.onopen = null;
      this.onmessage = null;
      this.onclose = null;
      this.onerror = null;
      this.listeners = { open: [], message: [], close: [], error: [] };
      const parsed = new URL(this.url, location.href);
      this.kind = parsed.pathname.endsWith('/api/ws/ceo')
        ? 'ceo'
        : /\/api\/ws\/tasks\/[^/]+$/.test(parsed.pathname)
          ? 'detail'
          : 'hall';
      this.sessionId = parsed.searchParams.get('session_id') || '';
      this.taskId = this.kind === 'detail' ? decodeURIComponent(parsed.pathname.split('/').pop()) : '';
      sockets.add(this);
      setTimeout(() => {
        if (this.readyState !== 0) return;
        this.readyState = 1;
        this.fire('open', {});
        this.hello();
      }, 40);
    }

    addEventListener(type, handler) { (this.listeners[type] || []).push(handler); }

    removeEventListener(type, handler) {
      this.listeners[type] = (this.listeners[type] || []).filter((item) => item !== handler);
    }

    send(raw) {
      let message = null;
      try { message = JSON.parse(raw); } catch (error) { return; }
      if (message && message.type === 'client.user_message') {
        const session = sessionById(message.session_id || this.sessionId) || activeSession();
        const texts = Array.isArray(message.messages)
          ? message.messages.map((item) => item && item.text)
          : [message.text];
        runTurn(session, texts.filter(Boolean).join('\n'));
      }
    }

    close() {
      if (this.readyState === 3) return;
      this.readyState = 3;
      sockets.delete(this);
      this.fire('close', {});
    }

    fire(type, event) {
      const handler = this[`on${type}`];
      if (typeof handler === 'function') handler(event);
      (this.listeners[type] || []).forEach((item) => item(event));
    }

    deliver(payload) { this.fire('message', { data: JSON.stringify(payload) }); }

    hello() {
      if (this.kind === 'ceo') {
        const session = sessionById(this.sessionId) || activeSession();
        emit(this, 'ceo.sessions.snapshot', sessionsResponse(), { channel: 'ceo', session_id: session.session_id });
        emit(this, 'ceo.state', stateFrame(session, false), { channel: 'ceo', session_id: session.session_id });
        emit(this, 'snapshot.ceo', {
          messages: snapshotMessages(session),
          partial: false,
          inflight_turn: null,
          preserved_turn: null,
          compression: null,
        }, { channel: 'ceo', session_id: session.session_id });
        emit(this, 'ceo.tool_jobs', { count: 0, items: [], finished: [] }, { channel: 'ceo', session_id: session.session_id });
        return;
      }
      emit(this, 'hello', this.kind === 'detail' ? { task_id: this.taskId, session_id: this.sessionId } : { session_id: 'all' }, { channel: 'task' });
      if (this.kind === 'hall') emit(this, 'task.worker.status', workerStatus(), { channel: 'task' });
    }
  }
  MockSocket.CONNECTING = 0;
  MockSocket.OPEN = 1;
  MockSocket.CLOSING = 2;
  MockSocket.CLOSED = 3;
  window.WebSocket = MockSocket;

  function emit(socket, type, data, extra = {}) {
    if (!socket || socket.readyState !== 1) return;
    socket.deliver({
      protocol_version: 1,
      channel: extra.channel || 'ceo',
      session_id: extra.session_id || '',
      task_id: extra.task_id || '',
      seq: (seq += 1),
      timestamp: nowIso(),
      type,
      data,
    });
  }

  const socketsOf = (kind, filter) => [...sockets].filter((socket) => socket.kind === kind && (!filter || filter(socket)));

  function emitHall(type, data) {
    socketsOf('hall').forEach((socket) => emit(socket, type, data, { channel: 'task' }));
  }

  function emitDetail(taskId, type, data) {
    socketsOf('detail', (socket) => socket.taskId === taskId).forEach((socket) => emit(socket, type, data, { channel: 'task', task_id: taskId }));
  }

  function emitCeo(sessionId, type, data) {
    socketsOf('ceo', (socket) => !socket.sessionId || socket.sessionId === sessionId).forEach((socket) =>
      emit(socket, type, data, { channel: 'ceo', session_id: sessionId }));
  }

  function stateFrame(session, running, turnId = '') {
    return {
      state: {
        status: running ? 'running' : 'idle',
        is_running: running,
        paused: false,
        source: 'user',
        turn_id: turnId,
        compression: null,
        pending_tool_calls: [],
        pending_interrupts: [],
        queued_follow_up_messages: [],
      },
      source: 'user',
      turn_id: turnId,
    };
  }

  /* ------------------------------------------------------------ 脚本：会话回合 */

  const timers = new Set();
  const at = (delay, fn) => {
    const timer = setTimeout(() => { timers.delete(timer); fn(); }, delay);
    timers.add(timer);
  };

  function pushSessions(session) {
    emitCeo(session.session_id, 'ceo.sessions.patch', {
      item: sessionItem(session),
      active_session_id: state.activeSessionId,
      active_session_family: activeSession().family,
    });
  }

  function toolFrame(session, turnId, tool, status, index) {
    return {
      kind: 'tool_start',
      tool_name: tool.name,
      tool_call_id: `${turnId}-tool-${index + 1}`,
      status,
      text: status === 'success' ? '完成' : '运行中',
      arguments_text: tool.args,
      output_text: status === 'success' ? tool.out : '',
      output_preview_text: status === 'success' ? tool.out : '',
      turn_seq: index + 1,
      timestamp: nowIso(),
      elapsed_seconds: status === 'success' ? tool.seconds : null,
      source: 'user',
      turn_id: turnId,
    };
  }

  function planFor(text) {
    if (/派|任务|整理|初稿|周报|交付/.test(text)) {
      return {
        tools: [
          { name: 'create_async_task', args: `交办：${text.slice(0, 24)}`, out: '已派出，任务号已生成，拆成 3 个节点并行做', seconds: 1.3 },
          { name: 'read_file', args: '读取 资料一.md', out: '已读 1 份，提取 5 条要点', seconds: 0.9 },
        ],
        reply: '收到，已派出：拆成 3 个节点并行做，做完会主动回你。任务卡已经出现在任务大厅里，点开就是节点树。',
        dispatch: true,
      };
    }
    if (/记忆|规则|口径|记住/.test(text)) {
      return {
        tools: [{ name: 'memory_write', args: `写入规则：${text.slice(0, 20)}`, out: '已写入记忆库，所有会话同步', seconds: 1.1 }],
        reply: '收到，这条写进规则了，以后每个会话开工都带着它。',
      };
    }
    return {
      tools: [{ name: 'read_file', args: '读取 会话目录', out: '已读 3 个文件', seconds: 0.8 }],
      reply: '收到，我在做，做完把结果发回会话。',
    };
  }

  function runTurn(session, text) {
    if (!session || !text) return;
    state.turnSeq += 1;
    const turnId = `turn-${state.turnSeq}`;
    const plan = planFor(text);
    session.running = true;
    session.messages.push({ role: 'user', content: text, turn_id: turnId, timestamp: nowIso() });
    session.preview_text = text;
    pushSessions(session);
    emitCeo(session.session_id, 'ceo.state', stateFrame(session, true, turnId));

    let clock = 500;
    plan.tools.forEach((tool, index) => {
      at(clock, () => emitCeo(session.session_id, 'ceo.agent.tool', toolFrame(session, turnId, tool, 'running', index)));
      at(clock + 1300, () => emitCeo(session.session_id, 'ceo.agent.tool', toolFrame(session, turnId, tool, 'success', index)));
      clock += 1600;
    });

    const chunks = plan.reply.match(/.{1,12}/gs) || [plan.reply];
    const start = clock + 250;
    chunks.forEach((chunk, index) => {
      at(start + index * 80, () =>
        emitCeo(session.session_id, 'ceo.reply.delta', { seq: index + 1, turn_id: turnId, source: 'user', text: chunk }));
    });

    at(start + chunks.length * 80 + 250, () => {
      emitCeo(session.session_id, 'ceo.reply.final', {
        text: plan.reply,
        turn_id: turnId,
        source: 'user',
        silent_reply: false,
        follow_up_interrupt: false,
        user_messages: [],
        turns: [],
        timestamp: nowIso(),
      });
      session.messages.push({ role: 'assistant', content: plan.reply, turn_id: turnId, timestamp: nowIso() });
      session.preview_text = plan.reply;
      session.running = false;
      emitCeo(session.session_id, 'ceo.state', stateFrame(session, false, turnId));
      pushSessions(session);
      if (plan.dispatch) createTask(text);
      at(700, expandToolRow);
    });
  }

  function expandToolRow() {
    const rows = [...document.querySelectorAll('.interaction-step')];
    const row = rows[rows.length - 1];
    if (row && row.getAttribute('aria-expanded') !== 'true' && !row.querySelector('.interaction-step-detail')) row.click();
  }

  /* ------------------------------------------------------------ 脚本：任务与节点树 */

  function createTask(text) {
    state.taskSeq += 1;
    const task = {
      task_id: `task:demo${String(1000 + state.taskSeq).slice(1)}`,
      title: text.slice(0, 18),
      brief: text,
      status: 'in_progress',
      standby: false,
      paused: false,
      continuous: false,
      node_count: 3,
      disk: 2_400_000,
      tokens: { input: 12_000, output: 900, cache: 9_600, calls: 2 },
      created: nowIso(),
      updated: nowIso(),
      finished: '',
      last_run: nowIso(),
    };
    state.tasks.unshift(task);
    emitHall('task.summary.patch', { task: taskItem(task) });
    return task;
  }

  function bumpTokens(task, input = 4200, output = 380, cache = 3600) {
    task.tokens.input += input;
    task.tokens.output += output;
    task.tokens.cache += cache;
    task.tokens.calls += 1;
    task.updated = nowIso();
    emitHall('task.token.patch', {
      task_id: task.task_id,
      updated_at: task.updated,
      token_usage: taskItem(task).token_usage,
    });
  }

  function startTokenTicker() {
    const tick = () => {
      const running = state.tasks.filter((task) => task.status === 'in_progress' && !task.paused);
      running.forEach((task) => bumpTokens(task, 2600 + Math.floor(Math.random() * 2400), 180 + Math.floor(Math.random() * 260), 2200));
      at(1800, tick);
    };
    at(1500, tick);
  }

  function patchNode(node, status) {
    node.status = status;
    state.snapshotVersion += 1;
    emitDetail(node.task_id, 'task.node.patch', { node: nodeEntry(node) });
  }

  function patchLive(taskId, nodeIds, phase, toolCalls) {
    const frames = nodeIds.map((nodeId) => liveFrame(nodeId, phase, toolCalls));
    emitDetail(taskId, 'task.live.patch', {
      runtime_summary: { ...runtimeSummary(nodeIds), frames },
      frame: frames[0],
    });
  }

  function runTree() {
    const task = taskById(DEMO_TASK);
    if (!task) return;
    const root = state.nodes['node:demo-root'];
    const children = ['node:demo-a', 'node:demo-b', 'node:demo-c'].map((id) => state.nodes[id]);
    task.status = 'in_progress';
    task.updated = nowIso();
    emitHall('task.summary.patch', { task: taskItem(task) });
    emitDetail(task.task_id, 'task.summary.patch', { task: taskItem(task) });

    children.forEach((node) => patchNode(node, 'queued'));
    patchNode(root, 'running');
    patchLive(task.task_id, ['node:demo-root'], 'before_model', []);

    let clock = 900;
    children.forEach((node, index) => {
      at(clock, () => {
        patchNode(node, 'running');
        patchLive(task.task_id, [node.node_id], 'tool_running', [
          { tool_call_id: `${node.node_id}-live`, tool_name: 'read_file', status: 'running', started_at: nowIso(), finished_at: '', elapsed_seconds: null },
        ]);
      });
      at(clock + 900, () => bumpTokens(task, 5200, 410, 4300));
      at(clock + 2600, () => {
        patchLive(task.task_id, [node.node_id], 'after_model', []);
        patchNode(node, 'success');
        bumpTokens(task, 3800, 260, 3100);
      });
      clock += 700;
    });

    at(clock + 2600, () => {
      patchNode(state.nodes['node:demo-b1'], 'success');
      patchNode(root, 'success');
      patchLive(task.task_id, [], 'waiting_children', []);
      task.status = 'success';
      task.finished = nowIso();
      task.updated = nowIso();
      emitHall('task.summary.patch', { task: taskItem(task) });
      emitDetail(task.task_id, 'task.summary.patch', { task: taskItem(task) });
    });
  }

  function refreshHall() {
    // 状态类改动（待命↔运行）不会被卡片补丁重画，断开大厅连接让前端重连并整体重取。
    socketsOf('hall').forEach((socket) => socket.close());
  }

  function startWakeLoop() {
    const task = taskById('task:demo0004');
    if (!task) return;
    const wake = () => {
      task.standby = false;
      task.status = 'in_progress';
      task.last_run = nowIso();
      task.updated = nowIso();
      emitHall('task.summary.patch', { task: taskItem(task) });
      refreshHall();
      bumpTokens(task, 6400, 520, 5200);
      at(5200, () => {
        task.standby = true;
        task.updated = nowIso();
        emitHall('task.summary.patch', { task: taskItem(task) });
        refreshHall();
        at(4200, wake);
      });
    };
    at(2000, wake);
  }

  /* ------------------------------------------------------------ 对外接口 */

  function openView(view) {
    const nav = document.querySelector(`.nav-item[data-view="${view}"]`);
    if (!nav) return false;
    if (nav.classList.contains('active')) return true;
    nav.click();
    return false; // 下一次重试时确认它真的切过去了
  }

  function openTask(taskId = DEMO_TASK) {
    if (document.querySelector('.execution-tree-node')) return true;
    const card = document.querySelector(`.project-card[data-task-id="${taskId}"]`);
    if (card) card.click();
    return false;
  }

  function expandRail() {
    const panel = document.getElementById('ceo-session-panel');
    const toggle = document.getElementById('ceo-session-panel-toggle');
    if (!panel || !toggle) return false;
    if (panel.getAttribute('data-panel-state') !== 'collapsed') return true;
    toggle.click();
    return false;
  }

  function expandLongTerm() {
    const bar = document.querySelector('.task-long-term-bar[data-task-long-term-toggle]');
    if (!bar) return false;
    if (bar.getAttribute('aria-expanded') === 'true') return true;
    bar.click();
    return false;
  }

  // 前端起得比 500ms 慢，动作都重试到生效为止。
  function retry(fn, tries = 40, delay = 300) {
    if (fn()) return;
    if (tries > 0) setTimeout(() => retry(fn, tries - 1, delay), delay);
  }

  function send(text, tries = 8) {
    const box = document.getElementById('ceo-input');
    if (!box) return false;
    const before = state.turnSeq;
    const proto = box instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(box, text);
    box.dispatchEvent(new Event('input', { bubbles: true }));
    box.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }));
    // 前端还没接好发送时，输入框会留着字：隔一会儿再发一次，直到真的发出去。
    setTimeout(() => {
      if (state.turnSeq === before && box.value && tries > 0) send(text, tries - 1);
    }, 500);
    return true;
  }

  window.__demo = {
    mode: MODE,
    send,
    openView,
    openTask,
    expandRail,
    expandLongTerm,
    run(action) {
      if (action === 'tree') {
        retry(() => {
          if (!openTask()) return false;
          setTimeout(runTree, 700);
          return true;
        });
      }
      else if (action === 'dispatch') send('把这三份资料整理成一版初稿');
      else if (action === 'tokens') state.tasks.forEach((task) => { if (task.status === 'in_progress') bumpTokens(task); });
      else if (action === 'wake') startWakeLoop();
      return action;
    },
    state: () => ({
      sessions: state.sessions.length,
      tasks: state.tasks.length,
      nodes: Object.values(state.nodes).map((node) => ({ id: node.node_id, status: node.status })),
      misses: MISSES.slice(),
    }),
  };

  const VIEW_BY_MODE = {
    ceo: 'ceo',
    tree: 'tasks',
    hall: 'tasks',
    longterm: 'tasks',
    memory: 'memory',
    external: 'external',
    stickers: 'stickers',
    sandbox: 'sandbox',
    models: 'models',
  };

  function boot() {
    const view = VIEW_BY_MODE[MODE];
    if (view && view !== 'ceo') retry(() => openView(view));
    if (MODE === 'ceo') retry(expandRail);
    if (MODE === 'longterm') retry(expandLongTerm);
    if (!AUTO) return;
    if (MODE === 'tree') {
      retry(() => {
        if (!openTask()) return false;
        setTimeout(runTree, 900);
        return true;
      });
    }
    if (MODE === 'hall' || MODE === 'ceo') startTokenTicker();
    if (MODE === 'longterm') startWakeLoop();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => setTimeout(boot, 400));
  else setTimeout(boot, 400);
})();
