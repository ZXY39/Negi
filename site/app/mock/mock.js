/* 离线演示层：拦掉 fetch 与 WebSocket，用一份手写演示状态驱动真实前端。
 *
 * - 静态视图（配置、资源、表情包、审计、沙箱…）走 data/*.js 里手写的虚构数据。
 * - 会话、任务、节点树、记忆三列、模型链由下面的演示状态实时生成，并按时间推帧：
 *   发消息 → 工具行逐步出现 → 回复流式出来；注入消息 → 会话被唤醒；模型链降级 → 重试浮标 + 徽标切换。
 * - window.__demo 给外层页面用：run(动作) 触发脚本，send(文字) 走真实输入框，openView(板块) 切视图。
 */
(() => {
  const DATA = window.__MOCK_DATA__ || {};
  const params = new URLSearchParams(location.search);
  // 内嵌的沙箱页没有自己的 demo 参数：跟着外层那一块的模式走。
  const outerMode = (() => {
    try {
      const host = window.parent && window.parent !== window ? window.parent : null;
      return host ? String(host.__demo?.mode || '') : '';
    } catch (error) {
      return '';
    }
  })();
  const MODE = params.get('demo') || outerMode || 'ceo';
  const AUTO = params.get('auto') !== '0';
  const MISSES = (window.__MOCK_MISSES__ = []);
  const SESSIONS = DATA.__sessions || { list: [], scripts: {}, active: '', activeByMode: {} };
  const TASKS = DATA.__tasks || { list: [], tree: [], trace: {}, demoTaskId: '', longTermTaskId: '' };
  const MEMORY = DATA.__memory || { queue: [], processed: [], failed: [], results: {}, makeBatch: null };
  const MODELS = DATA.__models || { chain: [], items: {} };
  const DEMO_TASK = TASKS.demoTaskId;
  const SEED_TIME = '2026-12-14T15:00:00';
  const IS_SANDBOX_PAGE = /sandbox\.html$/.test(location.pathname);

  // 本地时区带偏移的 ISO 时间：演示页按本地时间显示，用 UTC 会差 8 小时。
  const localIso = (date = new Date()) => {
    const pad = (n) => String(n).padStart(2, '0');
    const offset = -date.getTimezoneOffset();
    const sign = offset >= 0 ? '+' : '-';
    const abs = Math.abs(offset);
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`;
  };
  const nowIso = () => localIso(new Date());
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

  /* 多个 iframe 同源，共用 localStorage 会互相串视图：每个 iframe 用自己的内存存储。 */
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
    sessions: SESSIONS.list.map((session) => ({
      ...session,
      running: false,
      messages: session.messages.map((message, index) => ({
        ...message,
        turn_id: `seed-${index}`,
        timestamp: SEED_TIME,
      })),
    })),
    tasks: TASKS.list.map((task) => ({ ...task, tokens: { ...task.tokens } })),
    nodes: {},
    snapshotVersion: 1,
    activeSessionId: SESSIONS.activeByMode[MODE] || SESSIONS.active || (SESSIONS.list[0] || {}).session_id || '',
    turnSeq: 0,
    taskSeq: 0,
    memory: {
      queue: MEMORY.queue.map((item) => ({ ...item })),
      processed: MEMORY.processed.map((item) => ({ ...item })),
      failed: MEMORY.failed.map((item) => ({ ...item })),
      batchSeq: 0,
    },
    chain: MODELS.chain.slice(),
    modelIndex: 0,
  };

  TASKS.tree.forEach(([nodeId, parent, title, goal]) => {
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

  /* 表情包图片走 <img>，不经过 fetch：把图片地址换成本地占位图。 */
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
      trust: session.trust || 'owner',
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
    const items = state.sessions.map(sessionItem);
    if (IS_SANDBOX_PAGE) {
      // 沙箱页自己挑列表里的第一个会话：把本块要演示的那个排到最前。
      const index = items.findIndex((item) => item.session_id === active.session_id);
      if (index > 0) items.unshift(items.splice(index, 1)[0]);
    }
    return {
      ok: true,
      items,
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
      sender_label: message.sender_label || (message.role === 'user' ? '你' : 'Negi'),
      sender_id: message.role === 'user' ? 'demo-user' : 'demo-agent',
      timestamp: message.timestamp,
      ...(message.silent_reply ? { silent_reply: true, silent_reason: message.silent_reason || '' } : {}),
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
    const steps = (TASKS.trace[node.node_id] || []).map(([tool, args, out], index) => ({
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

  /* ------------------------------------------------------------ 模型链 */

  const currentModel = () => MODELS.items[state.chain[state.modelIndex]] || MODELS.items[state.chain[0]] || {
    key: 'demo-main',
    name: '示例主模型',
    provider_model: 'demo:main-v1',
    context_window_tokens: 200000,
  };

  function diagnostics() {
    const item = currentModel();
    return {
      final_request_tokens: 48200,
      max_context_tokens: item.context_window_tokens,
      trigger_tokens: 160000,
      effective_trigger_tokens: 160000,
      effective_input_tokens: 46800,
      estimate_source: 'frontdoor_preflight',
      provider_model: item.provider_model,
      resolved_model_key: item.key,
      observed_provider_model: item.provider_model,
      observed_input_truth: { provider_model: item.provider_model },
      applied: true,
    };
  }

  function preflightItem() {
    const item = currentModel();
    const estimated = 48200;
    return {
      context_window_tokens: item.context_window_tokens,
      estimated_total_tokens: estimated,
      provider_model: item.provider_model,
      ratio: estimated / item.context_window_tokens,
      resolved_model_key: item.key,
      trigger_tokens: 160000,
      would_trigger_token_compression: false,
      would_exceed_context_window: false,
      missing_context_window: false,
    };
  }

  /* ------------------------------------------------------------ fetch */

  const shapeOf = (path) =>
    path
      .replace(/task(?::|%3A)[0-9a-f]+/gi, 'task:{t}')
      .replace(/node(?::|%3A)[0-9a-f]+/gi, 'node:{n}')
      .replace(/(?:web|ext|internal)(?::|%3A)[^/]+/gi, '{s}');

  function memoryPage(items, extra = {}) {
    return { ok: true, items, total: items.length, has_more: false, ...extra };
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
    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/links$/))) {
      return jsonResponse({ ok: true, session_id: match[1], linked: [match[1]], short_ids: { [match[1]]: 'demo0001' } });
    }
    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/model-selection$/))) {
      return jsonResponse({
        ok: true,
        session_id: match[1],
        mode: 'chain',
        model_key: '',
        pinned_available: true,
        model_keys: [],
        route_entries: [],
        is_session_chain: true,
        chain_unavailable_keys: [],
      });
    }
    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/composer-preflight$/))) {
      return jsonResponse({ ok: true, session_id: match[1], item: preflightItem() });
    }
    if ((match = decoded.match(/^\/api\/ceo\/sessions\/(.+?)\/sandbox$/))) {
      const session = sessionById(match[1]);
      const owner = !session || session.trust === 'owner';
      const build = owner ? DATA.__sessionSandbox?.owner : DATA.__sessionSandbox?.restricted;
      return jsonResponse({ ok: true, item: build ? build(match[1]) : null });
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

    if (path === '/api/memory/queue') return jsonResponse(memoryPage(state.memory.queue));
    if (path === '/api/memory/processed') return jsonResponse(memoryPage(state.memory.processed));
    if (path === '/api/memory/failed') return jsonResponse(memoryPage(state.memory.failed, { mutations_enabled: true }));
    if (path === '/api/memory/payload') return jsonResponse({ ok: true, item: { text: '', end_char: 0, start_char: 1 } });

    if (path === '/api/audit/events') {
      const events = DATA.__auditEvents || [];
      if (search.includes('since=')) return jsonResponse({ ok: true, items: [], total: events.length, has_more: false });
      const limit = Number(new URLSearchParams(search).get('limit') || events.length) || events.length;
      return jsonResponse({ ok: true, items: events.slice(0, limit), total: events.length, has_more: false });
    }

    if ((match = decoded.match(/^\/api\/resources\/stickers\/packs\/([^/]+)$/))) {
      const pack = (DATA.__stickerPacks || {})[match[1]];
      return pack ? jsonResponse({ ok: true, item: pack }) : jsonResponse({ ok: false, error: 'not_found' }, 404);
    }
    if (path.startsWith('/api/resources/stickers/image')) {
      const gif = 'R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7';
      const binary = atob(gif);
      const bytes = new Uint8Array(binary.length);
      for (let i = 0; i < binary.length; i += 1) bytes[i] = binary.charCodeAt(i);
      return new Response(bytes, { status: 200, headers: { 'Content-Type': 'image/gif' } });
    }

    const entry = DATA[`${method} ${path}${search ? `?${search}` : ''}`] || DATA[`${method} ${path}`] || DATA[`${method} ${shapeOf(path)}`];
    if (entry) return jsonResponse(entry);

    MISSES.push(`${method} ${path}${search ? `?${search}` : ''}`);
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
        const text = texts.filter(Boolean).join('\n');
        // 前端是「先发 WS、再画气泡、再起回合」：同步回帧会赶在气泡前面，多插出一个回合。
        setTimeout(() => {
          const plan = pendingPlan || planFor(text);
          pendingPlan = null;
          runTurn(session, plan, { degrade: !!plan.degrade });
        }, 60);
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

  function stateFrame(session, running, turnId = '', source = 'user') {
    return {
      state: {
        status: running ? 'running' : 'idle',
        is_running: running,
        paused: false,
        source,
        turn_id: turnId,
        compression: null,
        pending_tool_calls: [],
        pending_interrupts: [],
        queued_follow_up_messages: [],
      },
      source,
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
    // 会话列表是全局的：补丁要广播给所有会话连接，别的会话才会按 reply_seq 差值亮未读角标。
    const payload = {
      item: sessionItem(session),
      active_session_id: state.activeSessionId,
      active_session_family: activeSession().family,
    };
    socketsOf('ceo').forEach((socket) =>
      emit(socket, 'ceo.sessions.patch', payload, { channel: 'ceo', session_id: socket.sessionId || session.session_id }));
  }

  function toolFrame(session, turnId, tool, status, index, source) {
    const errored = status === 'error';
    return {
      kind: 'tool_start',
      tool_name: tool.name,
      tool_call_id: `${turnId}-tool-${index + 1}`,
      status,
      text: errored ? JSON.stringify({ error: tool.error || '工具调用被拒绝' }) : (status === 'success' ? '完成' : '运行中'),
      arguments_text: tool.args,
      output_text: status === 'success' ? tool.out : '',
      output_preview_text: status === 'success' ? tool.out : '',
      turn_seq: index + 1,
      timestamp: nowIso(),
      elapsed_seconds: status === 'running' ? null : tool.seconds,
      source,
      turn_id: turnId,
    };
  }

  function inflightTurn(turnId, plan, source, senderLabel, injected = false, extra = {}) {
    return {
      turn_id: turnId,
      source,
      status: 'running',
      assistant_text: '',
      // 用户自己发的消息前端已经画了气泡：这里再带一份会被当成补充消息提升，把气泡挪到回合后面。
      user_messages: injected ? [{
        content: plan.text,
        timestamp: nowIso(),
        attachments: [],
        sender_label: senderLabel,
        sender_id: 'demo-sender',
        turn_id: turnId,
      }] : [],
      user_message: injected ? plan.text : '',
      turns: [],
      compression: null,
      model_retry_status: null,
      last_error: null,
      frontdoor_token_preflight_diagnostics: diagnostics(),
      usage: null,
      actual_request_message_count: 0,
      interrupts: [],
      reasoning: null,
      ...extra,
    };
  }

  const genericPlan = (text) => ({
    text,
    tools: [{ name: 'read_file', args: '读取 会话目录', out: '已读 3 个文件', seconds: 0.8 }],
    reply: '收到，我在做，做完把结果发回会话。',
  });

  function planFor(text) {
    const scripts = SESSIONS.scripts || {};
    if (MODE === 'chain' && scripts.chain) return scripts.chain;
    if (MODE === 'restricted' && scripts.restricted) return scripts.restricted;
    if (MODE === 'ceo' && scripts.exchange) {
      if (/初稿|整理|派|交付/.test(text)) return scripts.exchange.send;
    }
    return genericPlan(text);
  }

  let pendingPlan = null;

  function runTurn(session, plan, { source = 'user', senderLabel = '你', injected = false, systemLine = false, degrade = false } = {}) {
    if (!session || !plan || !plan.text) return;
    state.turnSeq += 1;
    const turnId = `turn-${state.turnSeq}`;
    session.running = true;
    // 事件唤醒不是用户打的字：写成系统行，不画成用户发送气泡。
    if (systemLine) {
      session.messages.push({ role: 'system', content: plan.text, turn_id: turnId, timestamp: nowIso() });
    } else {
      session.messages.push({ role: 'user', content: plan.text, sender_label: senderLabel, turn_id: turnId, timestamp: nowIso() });
    }
    session.preview_text = plan.text;
    pushSessions(session);
    emitCeo(session.session_id, 'ceo.state', stateFrame(session, true, turnId, source));
    if (injected) {
      // 注入的消息不是用户打的：重推一帧快照，让它按真实路径画进会话并起回合。
      emitCeo(session.session_id, 'snapshot.ceo', {
        messages: snapshotMessages(session),
        partial: false,
        inflight_turn: inflightTurn(turnId, plan, source, senderLabel, !systemLine),
        preserved_turn: null,
        compression: null,
      });
    }

    let clock = 500;
    if (degrade) {
      emitCeo(session.session_id, 'ceo.turn.patch', { inflight_turn: inflightTurn(turnId, plan, source, senderLabel), preserved_turn: null, compression: null });
      at(700, () => {
        const last = new Date();
        const next = new Date(last.getTime() + 2000);
        emitCeo(session.session_id, 'ceo.turn.patch', {
          inflight_turn: inflightTurn(turnId, plan, source, senderLabel, false, {
            model_retry_status: {
              state: 'retrying',
              retry_count: 1,
              chain_round: 1,
              delay_seconds: 2,
              error_message: plan.error || '上游超时',
              model_refs: state.chain.slice(),
              last_retry_at: localIso(last),
              next_retry_at: localIso(next),
            },
          }),
          preserved_turn: null,
          compression: null,
        });
      });
      at(2600, () => {
        state.modelIndex = Math.min(state.modelIndex + 1, state.chain.length - 1);
        emitCeo(session.session_id, 'ceo.turn.patch', { inflight_turn: inflightTurn(turnId, plan, source, senderLabel), preserved_turn: null, compression: null });
      });
      clock = 3000;
    }

    (plan.tools || []).forEach((tool, index) => {
      at(clock, () => emitCeo(session.session_id, 'ceo.agent.tool', toolFrame(session, turnId, tool, 'running', index, source)));
      at(clock + 1300, () => emitCeo(session.session_id, 'ceo.agent.tool', toolFrame(session, turnId, tool, tool.error ? 'error' : 'success', index, source)));
      clock += 1600;
    });

    const chunks = String(plan.reply || '').match(/.{1,12}/gs) || [plan.reply];
    const start = clock + 250;
    chunks.forEach((chunk, index) => {
      at(start + index * 80, () =>
        emitCeo(session.session_id, 'ceo.reply.delta', { seq: index + 1, turn_id: turnId, source, text: chunk }));
    });

    at(start + chunks.length * 80 + 250, () => {
      emitCeo(session.session_id, 'ceo.reply.final', {
        text: plan.reply,
        turn_id: turnId,
        source,
        silent_reply: false,
        follow_up_interrupt: false,
        user_messages: [],
        turns: [],
        timestamp: nowIso(),
      });
      session.messages.push({ role: 'assistant', content: plan.reply, turn_id: turnId, timestamp: nowIso() });
      session.preview_text = plan.reply;
      session.running = false;
      emitCeo(session.session_id, 'ceo.state', stateFrame(session, false, turnId, source));
      pushSessions(session);
      if (plan.dispatch) createTask(plan.text);
      at(700, expandToolRow);
    });
  }

  function runSilent(session, plan) {
    if (!session || session.running) return;
    state.turnSeq += 1;
    const turnId = `turn-${state.turnSeq}`;
    session.messages.push({ role: 'assistant', content: plan.text, turn_id: turnId, timestamp: nowIso(), silent_reply: true, silent_reason: '' });
    session.preview_text = plan.text;
    emitCeo(session.session_id, 'ceo.reply.final', {
      text: plan.text,
      turn_id: turnId,
      source: 'cron',
      silent_reply: true,
      silent_reason: '',
      follow_up_interrupt: false,
      user_messages: [],
      turns: [],
      timestamp: nowIso(),
    });
    pushSessions(session);
  }

  /* 会话协作导演：在当前会话发一条，其他会话安静地收到消息并亮未读角标。 */
  let collabToken = 0;

  function runCollab() {
    const collab = (SESSIONS.scripts || {}).collab;
    if (!collab || !collab.decide) return;
    collabToken += 1;
    const token = collabToken;
    const decide = sessionById(collab.decide.session);
    if (!decide) return;
    runTurn(decide, collab.decide.plan, {
      source: collab.decide.source || 'user',
      senderLabel: collab.decide.sender || '你',
      injected: true,
    });
    at(collab.decide.wait || 5200, () => {
      if (token !== collabToken) return;
      (collab.notify || []).forEach((step) => {
        const target = sessionById(step.session);
        if (!target) return;
        // 收到别的会话的消息按系统行进转录（不是用户发送气泡），再补一条回复把未读角标顶起来。
        target.messages.push({ role: 'system', content: step.inbox, turn_id: `seed-inbox-${target.messages.length}`, timestamp: nowIso() });
        target.messages.push({ role: 'assistant', content: step.reply, turn_id: `seed-reply-${target.messages.length}`, timestamp: nowIso() });
        target.preview_text = step.reply;
        pushSessions(target);
      });
    });
  }

  function expandToolRow() {
    // 收尾后执行流程框默认折叠：先展开这一轮的流程框，再点开最后一颗工具芯片，失败原因才看得见。
    const flows = [...document.querySelectorAll('details.interaction-flow')];
    const flow = flows[flows.length - 1];
    if (flow && !flow.open) flow.open = true;
    const chips = [...document.querySelectorAll('.task-trace-round-chip')];
    const chip = chips[chips.length - 1];
    if (chip && chip.dataset.outputExpanded !== 'true') chip.click();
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
      state.tasks
        .filter((task) => task.status === 'in_progress' && !task.paused)
        .forEach((task) => bumpTokens(task, 2600 + Math.floor(Math.random() * 2400), 180 + Math.floor(Math.random() * 260), 2200));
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
    task.finished = '';
    task.updated = nowIso();
    emitHall('task.summary.patch', { task: taskItem(task) });
    emitDetail(task.task_id, 'task.summary.patch', { task: taskItem(task) });

    children.forEach((node) => patchNode(node, 'queued'));
    patchNode(root, 'running');
    patchLive(task.task_id, ['node:demo-root'], 'before_model', []);

    let clock = 900;
    children.forEach((node) => {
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

  let wakeLoopToken = 0;

  function startWakeLoop() {
    const task = taskById(TASKS.longTermTaskId);
    if (!task) return;
    wakeLoopToken += 1;
    const token = wakeLoopToken;
    const wake = () => {
      if (token !== wakeLoopToken) return;
      task.standby = false;
      task.status = 'in_progress';
      task.last_run = nowIso();
      task.updated = nowIso();
      emitHall('task.summary.patch', { task: taskItem(task) });
      refreshHall();
      bumpTokens(task, 6400, 520, 5200);
      at(5200, () => {
        if (token !== wakeLoopToken) return;
        task.standby = true;
        task.updated = nowIso();
        emitHall('task.summary.patch', { task: taskItem(task) });
        refreshHall();
        at(4200, wake);
      });
    };
    at(1200, wake);
  }

  /* ------------------------------------------------------------ 脚本：记忆三列 */

  function refreshMemory() {
    if (typeof window.loadMemoryView === 'function') window.loadMemoryView({ force: true, quiet: true });
  }

  function settleQueueHead(head) {
    state.memory.queue.shift();
    const result = (MEMORY.results || {})[head.request_id];
    if (!result || typeof MEMORY.makeBatch !== 'function') return;
    state.memory.batchSeq += 1;
    const finished = new Date();
    const started = new Date(finished.getTime() - Number(result.duration_ms || 4000));
    state.memory.processed.unshift(MEMORY.makeBatch(`write_demo_batch_live_${state.memory.batchSeq}`, {
      ...result,
      processed_at: localIso(finished),
      started_at: localIso(started),
      request_ids: [head.request_id],
      payload_texts: [head.payload_text],
      decision_sources: [head.decision_source || 'self'],
      trigger_sources: ['user'],
    }));
  }

  let memoryLoopToken = 0;

  function startMemoryLoop() {
    memoryLoopToken += 1;
    const token = memoryLoopToken;
    const step = () => {
      if (token !== memoryLoopToken) return;
      const head = state.memory.queue[0];
      if (!head) {
        // 演示是循环的：队列跑空后隔几秒重放，滚到这块时总能看到处理过程。
        at(6000, () => { if (token === memoryLoopToken) replayMemory(); });
        return;
      }
      head.status = 'processing';
      head.processing_started_at = head.processing_started_at || nowIso();
      if (!head.live_progress) {
        head.live_progress = { rounds: 0, usage: { input_tokens: 0, output_tokens: 0, cache_read_tokens: 0 }, phase: 'apply', group_index: 0, group_total: 2 };
      }
      const progress = head.live_progress;
      progress.rounds += 1;
      progress.usage.input_tokens += 6200 + progress.rounds * 400;
      progress.usage.output_tokens += 380 + progress.rounds * 60;
      progress.usage.cache_read_tokens += 4300;
      progress.group_index = Math.min(progress.group_total, progress.rounds);
      if (progress.rounds >= 4) settleQueueHead(head);
      refreshMemory();
      at(1400, step);
    };
    at(1200, step);
  }

  function replayMemory() {
    state.memory.queue = MEMORY.queue.map((item) => ({ ...item, live_progress: null }));
    state.memory.processed = MEMORY.processed.map((item) => ({ ...item }));
    state.memory.batchSeq = 0;
    refreshMemory();
    startMemoryLoop();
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

  function send(text, plan = null, tries = 8) {
    const box = document.getElementById('ceo-input');
    if (!box) return false;
    const before = state.turnSeq;
    if (plan) pendingPlan = plan;
    const proto = box instanceof HTMLTextAreaElement ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
    Object.getOwnPropertyDescriptor(proto, 'value').set.call(box, text);
    box.dispatchEvent(new Event('input', { bubbles: true }));
    box.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true, cancelable: true }));
    // 前端还没接好发送时，输入框会留着字：隔一会儿再发一次，直到真的发出去。
    setTimeout(() => {
      if (state.turnSeq === before && box.value && tries > 0) send(text, plan, tries - 1);
    }, 500);
    return true;
  }

  const scripts = SESSIONS.scripts || {};

  window.__demo = {
    mode: MODE,
    send: (text) => send(text),
    openView,
    openTask,
    expandRail,
    expandLongTerm,
    run(action) {
      const session = activeSession();
      if (action === 'tree') {
        retry(() => {
          if (!openTask()) return false;
          setTimeout(runTree, 700);
          return true;
        });
      } else if (action === 'wake') {
        startWakeLoop();
      } else if (action === 'tokens') {
        state.tasks.forEach((task) => { if (task.status === 'in_progress') bumpTokens(task); });
      } else if (action === 'collab') {
        runCollab();
      } else if (action === 'inbound' && scripts.exchange) {
        runTurn(session, scripts.exchange.inbound, { source: 'session', senderLabel: scripts.exchange.inbound.sender_label, injected: true });
      } else if (action === 'send' && scripts.exchange) {
        send(scripts.exchange.send.text, scripts.exchange.send);
      } else if (action === 'silent' && scripts.exchange) {
        runSilent(session, scripts.exchange.silent);
      } else if (action === 'drop' && scripts.event) {
        runTurn(session, scripts.event, { source: 'event', systemLine: true, injected: true });
      } else if (action === 'degrade' && scripts.chain) {
        const plan = scripts.chain;
        state.modelIndex = 0;
        send(plan.text, { ...plan, degrade: true });
      } else if (action === 'attack' && scripts.restricted) {
        send(scripts.restricted.text, scripts.restricted);
      } else if (action === 'memory') {
        replayMemory();
      } else if (action === 'stickers') {
        retry(() => {
          const pack = document.querySelector('[data-sticker-pack]');
          if (!pack) return false;
          if (pack.classList.contains('selected')) return true;
          pack.click();
          return false;
        });
      }
      return action;
    },
    state: () => ({
      mode: MODE,
      activeSessionId: state.activeSessionId,
      sessions: state.sessions.length,
      tasks: state.tasks.length,
      turnSeq: state.turnSeq,
      model: currentModel().provider_model,
      nodes: Object.values(state.nodes).map((node) => ({ id: node.node_id, status: node.status })),
      memory: {
        queue: state.memory.queue.map((item) => ({ id: item.request_id, status: item.status, rounds: item.live_progress ? item.live_progress.rounds : 0 })),
        processed: state.memory.processed.length,
      },
      misses: MISSES.slice(),
    }),
  };

  const VIEW_BY_MODE = {
    ceo: 'ceo',
    tree: 'tasks',
    longterm: 'tasks',
    memory: 'memory',
    event: 'ceo',
    chain: 'ceo',
    restricted: 'ceo',
    stickers: 'stickers',
    sandbox: 'sandbox',
  };

  function boot() {
    const view = VIEW_BY_MODE[MODE];
    if (view && view !== 'ceo') retry(() => openView(view));
    if (MODE === 'ceo' || MODE === 'event' || MODE === 'chain' || MODE === 'restricted') retry(expandRail);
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
    if (MODE === 'memory') startMemoryLoop();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', () => setTimeout(boot, 400));
  else setTimeout(boot, 400);
})();
