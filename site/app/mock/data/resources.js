/* 演示用资源类数据（Skill、Tool、表情包、审计）：全部虚构，不取自任何真实项目数据。 */
(() => {
  const DATA = (window.__MOCK_DATA__ = window.__MOCK_DATA__ || {});
  const ROOT = 'C:\\work\\示例目录';

  const skill = (id, name, description, risk, tools, keywords, enabled = true) => ({
    skill_id: id,
    resource_name: null,
    display_name: name,
    description,
    version: '1',
    legacy: false,
    enabled,
    available: enabled,
    allowed_roles: ['ceo', 'execution', 'inspection'],
    editable_files: ['SKILL.md'],
    risk_level: risk,
    requires_tools: tools,
    source_path: `${ROOT}\\skills\\${id}`,
    manifest_path: `${ROOT}\\skills\\${id}\\SKILL.md`,
    skill_doc_path: `${ROOT}\\skills\\${id}\\SKILL.md`,
    metadata: {
      trigger_keywords: keywords,
      content: { main: 'SKILL.md' },
      requires_bins: [],
      requires_env: [],
      warnings: [],
      errors: [],
    },
  });

  DATA['GET /api/resources/skills'] = {
    ok: true,
    items: [
      skill('demo-outline', '提纲生成', '把资料整理成三级提纲，结论先行。', 'low', ['read_file'], ['提纲', '大纲', '整理成稿']),
      skill('demo-factcheck', '引用核对', '逐条核对引用能不能对上原文，对不上就标出来。', 'low', ['read_file', 'search'], ['核对', '引用', '出处']),
      skill('demo-weekly', '周报生成', '按固定版式生成周报，附来源清单。', 'medium', ['read_file', 'write_file'], ['周报', '汇总']),
      skill('demo-schedule', '排期维护', '维护排期表：一行就是一条唤醒源。', 'medium', ['schedule_wake'], ['排期', '定时', '唤醒']),
      skill('demo-sticker', '表情包挑选', '按每个分类写的「什么时候用」挑图。', 'low', ['send_sticker'], ['表情包', '斗图']),
      skill('demo-archive', '归档整理', '把交付物归档到会话目录，保留原文件名。', 'high', ['filesystem_write'], ['归档', '整理目录'], false),
    ],
    total: 6,
    has_more: false,
  };

  const tool = (id, name, description, risk, options = {}) => ({
    tool_id: id,
    display_name: name,
    description,
    risk_level: risk,
    destructive: !!options.destructive,
    agent_visible: options.agent_visible !== false,
    admin_visible: true,
    admin_mode: 'editable',
    allowed_roles: options.roles || ['ceo', 'execution', 'inspection'],
    is_core: options.core !== false,
    enabled: options.enabled !== false,
    available: true,
    tool_type: 'internal',
    install_dir: null,
    callable: true,
    source_path: `${ROOT}\\tools\\${id}`,
    metadata: { warnings: [], errors: [], repair_required: false },
  });

  DATA['GET /api/resources/tools'] = {
    ok: true,
    items: [
      tool('read_file', 'Read File', '读取一个文件的内容。', 'low'),
      tool('write_file', 'Write File', '写入或覆盖一个文件。', 'medium'),
      tool('search', 'Search', '按关键词检索会话目录里的内容。', 'low'),
      tool('create_async_task', 'Create Async Task', '把一件事拆成节点、派给任务线去做。', 'medium'),
      tool('memory_write', 'Memory Write', '把一条规则写进记忆库，所有会话同步。', 'medium'),
      tool('schedule_wake', 'Schedule Wake', '给自己排一次到点的唤醒。', 'low'),
      tool('send_sticker', 'Send Sticker', '按分类描述挑一张表情包发出去。', 'low'),
      tool('exec', 'Exec', '执行一条命令行。', 'high', { destructive: true, core: false }),
    ],
    total: 8,
    has_more: false,
  };

  DATA['GET /api/resources/tools/exec-approvals'] = { ok: true, items: [], total: 0, has_more: false };

  DATA['GET /api/resources/tools/governance-mode'] = {
    ok: true,
    item: {
      enabled: false,
      mode: 'all_pass',
      whitelist_tools: ['read_file', 'search', 'memory_write', 'schedule_wake', 'send_sticker', 'write_file', 'create_async_task'],
      whitelist_customized: false,
      updated_at: '2026-12-08T14:46:21+08:00',
    },
  };

  /* ---------------- 表情包 ---------------- */

  const image = (pack, category, index) => ({
    name: `${String(index).padStart(2, '0')}.png`,
    size: 24_000,
    mtime: '2026-12-01T09:00:00+08:00',
    registered: true,
    url: `/api/resources/stickers/image?pack=${pack}&category=${category}&name=${String(index).padStart(2, '0')}.png`,
  });

  const category = (pack, key, description, count) => ({
    dir_name: key,
    key,
    description,
    enabled: true,
    count,
    registered: count,
    pending: 0,
    over_limit: false,
    images: Array.from({ length: count }, (_, index) => image(pack, key, index + 1)),
  });

  const pack = (dirName, theme, categories) => ({
    dir_name: dirName,
    key: dirName,
    theme,
    theme_source: '',
    source: {},
    enabled: true,
    total: categories.reduce((sum, item) => sum + item.count, 0),
    pending: 0,
    categories,
  });

  const daily = pack('demo-pack-daily', '日常表情包', [
    category('demo-pack-daily', 'greet', '对方打招呼时用', 4),
    category('demo-pack-daily', 'ack', '确认收到时用', 4),
    category('demo-pack-daily', 'thanks', '对方帮了忙时用', 4),
  ]);
  const work = pack('demo-pack-work', '工作表情包', [
    category('demo-pack-work', 'busy', '在忙、稍后回时用', 4),
    category('demo-pack-work', 'done', '交付完成时用', 4),
  ]);

  DATA['GET /api/resources/stickers/packs'] = {
    ok: true,
    items: [daily, work].map((item) => ({ ...item, categories: item.categories.map((entry) => ({ ...entry, images: [] })) })),
    total: 2,
    has_more: false,
  };
  DATA.__stickerPacks = { [daily.key]: daily, [work.key]: work };

  DATA['GET /api/resources/stickers/settings'] = {
    ok: true,
    max_per_reply: 1,
    max_per_reply_limit: 4,
    theme_max_chars: 60,
    description_max_chars: 120,
    max_upload_files: 20,
    max_image_bytes: 0,
    injected_chars: 96,
    injected_limit: 16000,
    over_injected_limit: false,
  };

  /* ---------------- 审计 ---------------- */

  const event = (id, at, subsystem, level, type, summary, detail) => ({
    event_id: id,
    timestamp: at,
    subsystem,
    level,
    event_type: type,
    summary,
    detail,
  });

  DATA.__auditEvents = [
    event('evt_demo_0001', '2026-12-14T16:31:00+08:00', 'memory', 'info', 'memory_batch_applied', '记忆批次已应用', { batch_id: 'write_demo_batch_01', changes: 1 }),
    event('evt_demo_0002', '2026-12-14T16:05:00+08:00', 'task', 'info', 'task_finished', '任务已完成', { task_id: 'task:demo0002', nodes: 3 }),
    event('evt_demo_0003', '2026-12-14T15:40:00+08:00', 'model', 'warning', 'model_chain_fallback', '模型链降级：主模型超时，已切备用模型', { from: 'demo-main', to: 'demo-backup', round: 1 }),
    event('evt_demo_0004', '2026-12-14T15:12:00+08:00', 'sandbox', 'warning', 'tool_denied', '受限档拒绝了一次工具调用', { session_key: 'ext:qq-demo-group', tool: 'read_file' }),
    event('evt_demo_0005', '2026-12-14T14:20:00+08:00', 'stickers', 'info', 'sticker_pack_registered', '表情包已登记', { pack: 'demo-pack-daily', images: 12 }),
  ];
})();
