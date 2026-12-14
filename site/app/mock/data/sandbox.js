/* 演示用沙箱数据：全部虚构，不取自任何真实项目数据。 */
(() => {
  const DATA = (window.__MOCK_DATA__ = window.__MOCK_DATA__ || {});
  const ROOT = 'C:\\work\\示例目录';

  const enforcement = { fs_read: 'missing', fs_write: 'missing', network: 'missing', process: 'missing', resource: 'missing' };
  const installDetail = { wsl: '', dedicated_distro: 'demo-sandbox', distros_rc: 0, distros: [] };

  DATA['GET /api/sandbox/status'] = {
    ok: true,
    item: {
      install_state: 'runtime_missing',
      backend: '',
      reason: 'wsl_distro_missing',
      enforcement,
      detail: installDetail,
      ui_labels: { restricted: '受限', unrestricted: '全权限' },
      install_available: false,
      install_plan_reason: 'wsl_distro_missing',
      file_management_available: false,
    },
  };

  DATA['GET /api/sandbox/install/plan'] = {
    ok: true,
    item: {
      platform: 'windows',
      install_state: 'runtime_missing',
      backend: '',
      steps: [
        {
          id: 'install-distro',
          title: '装一个可用的发行版',
          command: ['wsl', '--install', '--no-distribution'],
          elevated: false,
          manual: true,
          detail: '演示数据：这一步在真实机器上会给出可执行的命令。',
        },
      ],
      notes: ['演示数据：这台机器还没有任何可用的发行版。'],
      requires_elevation: false,
      may_need_reboot: false,
      uninstall_commands: [],
      installable: false,
      reason: 'wsl_distro_missing',
    },
    status: { running: false, phase: 'idle', action: '', steps: [], error: '', started_at: '', finished_at: '' },
  };

  const toolMetadata = {
    time: { display_name: '读取当前时间', risk_level: 'low' },
    silent: { display_name: '静默回复', risk_level: 'low' },
    schedule_wake: { display_name: '定时唤醒自己', risk_level: 'low' },
    mention_member: { display_name: '群内 @ 成员', risk_level: 'medium' },
  };

  const toolWarnings = {
    exec: '命令行执行会触达宿主；本档强制走形态守卫。',
    create_async_task: '受限档一律拒绝任务派发：任务在独立工作进程里跑，不受本会话目录约束。',
    'demo-archive': '会写会话目录以外的位置，不受本会话工作目录约束。',
    search: '仅操作员会话可检索转录；群聊会话调用会被工具内拒绝。',
  };

  const sessionItem = (sessionId, owner) => ({
    session_id: sessionId,
    trust: owner ? 'owner' : 'third_party',
    mode: owner ? 'unrestricted' : 'restricted',
    stored_mode: owner ? 'unrestricted' : 'restricted',
    default_mode: owner ? 'unrestricted' : 'restricted',
    resolved_tier: owner ? 'host_full' : 'host_restricted',
    tier_label: owner ? '宿主全权限' : '宿主受限',
    allowed_tools: [],
    allowed_tools_customized: false,
    default_allowed_tools: owner
      ? ['read_file', 'write_file', 'search', 'create_async_task', 'memory_write', 'schedule_wake', 'send_sticker', 'exec']
      : ['read_file', 'write_file', 'schedule_wake', 'send_sticker'],
    fixed_tools: ['load_skill_context', 'time', 'silent'],
    tool_warnings: toolWarnings,
    tool_metadata: toolMetadata,
    hard_denied_tools: { names: [], prefixes: [], reason: '' },
    exec_allowed: owner,
    exec_requires_governed: !owner,
    install_state: 'runtime_missing',
    backend: '',
    enforcement,
    install_detail: installDetail,
    ui_labels: { restricted: '受限', unrestricted: '全权限' },
    unlock_required: true,
    operator_unlock: {},
    tasks_allowed: owner,
    writable_roots: owner ? [`${ROOT}\\会话目录`] : [],
    runs_in_jail: false,
    session_workspace: `${ROOT}\\会话目录`,
    sandbox_enabled: false,
    sandbox_available: false,
    sandbox_failed: false,
  });

  DATA.__sessionSandbox = {
    owner: (sessionId) => sessionItem(sessionId, true),
    restricted: (sessionId) => sessionItem(sessionId, false),
  };
})();
