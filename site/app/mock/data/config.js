/* 演示用配置类数据：全部虚构，不取自任何真实项目数据。
 * 键名与 mock.js 的查表约定一致：'METHOD /path'。 */
(() => {
  const DATA = (window.__MOCK_DATA__ = window.__MOCK_DATA__ || {});
  const ROOT = 'C:\\work\\示例目录';
  const BASE = 'https://api.example.com/v1';

  const avatar = (label, color) =>
    `data:image/svg+xml;utf8,${encodeURIComponent(
      `<svg xmlns='http://www.w3.org/2000/svg' width='96' height='96'><rect width='96' height='96' rx='18' fill='${color}'/><circle cx='48' cy='40' r='16' fill='#ffffff'/><rect x='26' y='64' width='44' height='8' rx='4' fill='#ffffff'/></svg>`,
    )}`;

  DATA['GET /api/bootstrap/status'] = {
    ok: true,
    item: {
      mode: 'unlocked',
      unlock_scope: 'global',
      legacy_detected: false,
      legacy_preview: null,
      auto_unlock: true,
      overlay_readable: true,
      overlay_entries: 0,
      key_store: { state: 'ok', backups: 0 },
      runtime: { agent_ready: true, main_runtime_ready: true, heartbeat_ready: true, bootstrapping: false, ready: true },
      runtime_ready: true,
      runtime_bootstrapping: false,
      data_root: { data_root: ROOT, source: 'default', default_root: ROOT, is_default: true, pointer_path: '', env_var: 'G3KU_DATA_DIR' },
      runtime_identity: { workspace: ROOT, data_root: ROOT, port: 18790, owner: 'self', owner_pid: 0, lock: '' },
      dir_picker: { available: true },
    },
  };

  DATA['GET /api/bootstrap/config-bundle/progress'] = { ok: true, item: { active: false, op: '', phase: '', total: 0, done: 0, started_at: 0, last_result: null } };

  DATA['GET /api/persona'] = {
    ok: true,
    description: '演示用角色：说话简短，先给结论再给依据。',
    photos: [{ name: '示例头像.png', path: '', size: 0, mtime: '2026-12-01T09:00:00+08:00', url: avatar('A', '#0d9488'), thumb_url: avatar('A', '#0d9488') }],
  };

  DATA['GET /api/onboarding/status'] = {
    ok: true,
    should_run: false,
    completed: true,
    persona_step_done: true,
    has_models: true,
    has_persona: true,
    has_persona_input: false,
    description: '演示用角色：说话简短，先给结论再给依据。',
    photos: [],
    photo_album: [],
  };

  DATA['GET /api/update/status'] = {
    ok: true,
    item: {
      has_ledger: true,
      newer: false,
      latest_tag: 'v1.0.0',
      release_url: '',
      current_version: '1.0.0',
      checked_at: '2026-12-14T09:00:00+08:00',
      source: 'auto',
      error: '',
      lane: 'git',
      detail: '',
      degraded: false,
      actionable: false,
      actionable_lane: '',
      enabled: true,
      interval_hours: 5,
      last_apply: { at: '', ref: '', outcome: '', detail: '', stage: '', stage_at: '', elapsed_seconds: 0 },
    },
  };

  DATA['GET /api/main-runtime/settings'] = {
    ok: true,
    task_defaults: { max_depth: 20 },
    main_runtime: { default_max_depth: 20, hard_max_depth: 20 },
    scope: '',
  };

  DATA['GET /api/llm/templates'] = {
    ok: true,
    items: [
      { provider_id: 'demo-provider', display_name: '示例服务商', protocol_adapter: 'openai', capability: 'chat', auth_mode: 'api_key', category: '通用', supports_custom_base_url: true, supports_api_key: true, default_model: 'demo:main-v1' },
    ],
  };

  const model = (key, name, providerModel, scopes, window) => ({
    key,
    llm_config_id: `cfg-${key}`,
    provider_model: providerModel,
    default_model: providerModel,
    api_key: '********',
    api_base: BASE,
    extra_headers: {},
    enabled: true,
    max_tokens: 32000,
    temperature: null,
    reasoning_effort: 'medium',
    retry_on: ['network', 'timeout', 'rate_limit', 'server_error'],
    retry_count: 3,
    single_api_key_max_concurrency: null,
    description: '',
    name,
    context_window_tokens: window,
    request_timeout_seconds: null,
    image_multimodal_enabled: true,
    quota_pool_key: null,
    capability: 'chat',
    auth_mode: 'api_key',
    config_id: `cfg-${key}`,
    record_missing: false,
    scopes,
  });

  const MAIN_GROUP = 'lb-main-backup';
  const MEMORY_GROUP = 'lb-memory';
  const group = (keys, rounds) => ({
    enabled: true,
    max_retry_rounds: rounds,
    maxRetryRounds: rounds,
    model_keys: keys,
    modelKeys: keys,
  });
  const entry = (groupKey) => ({ type: 'load_balance', group_key: groupKey, groupKey });
  const lane = (groupKey, keys) => ({ routes: keys, entries: [entry(groupKey)] });

  const ceo = lane(MAIN_GROUP, ['demo-main', 'demo-backup']);
  const memory = lane(MEMORY_GROUP, ['demo-memory']);

  DATA['GET /api/llm/bindings'] = {
    ok: true,
    items: [
      model('demo-main', '示例主模型', 'demo:main-v1', ['ceo', 'execution', 'inspection'], 200000),
      model('demo-backup', '示例备用模型', 'demo:backup-v1', ['ceo', 'execution', 'inspection'], 200000),
      model('demo-fast', '示例快速模型', 'demo:fast-v1', ['execution', 'inspection'], 128000),
      model('demo-memory', '示例记忆模型', 'demo:memory-v1', ['memory'], 200000),
    ],
    routes: { ceo: ceo.routes, execution: ceo.routes, inspection: ceo.routes, memory: memory.routes },
    route_entries: { ceo: ceo.entries, execution: ceo.entries, inspection: ceo.entries, memory: memory.entries },
    load_balance_groups: { [MAIN_GROUP]: group(['demo-main', 'demo-backup'], 3), [MEMORY_GROUP]: group(['demo-memory'], 2) },
    role_iterations: { ceo: null, execution: null, inspection: null, memory: null },
    role_concurrency: { ceo: null, execution: null, inspection: null, memory: 1 },
  };

  DATA.__models = {
    chain: ['demo-main', 'demo-backup'],
    items: {
      'demo-main': { key: 'demo-main', name: '示例主模型', provider_model: 'demo:main-v1', context_window_tokens: 200000 },
      'demo-backup': { key: 'demo-backup', name: '示例备用模型', provider_model: 'demo:backup-v1', context_window_tokens: 200000 },
      'demo-fast': { key: 'demo-fast', name: '示例快速模型', provider_model: 'demo:fast-v1', context_window_tokens: 128000 },
      'demo-memory': { key: 'demo-memory', name: '示例记忆模型', provider_model: 'demo:memory-v1', context_window_tokens: 200000 },
    },
  };
})();
