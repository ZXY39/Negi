/* 演示用外部接入数据：全部虚构，不取自任何真实项目数据。 */
(() => {
  const DATA = (window.__MOCK_DATA__ = window.__MOCK_DATA__ || {});

  DATA['GET /api/external-api/settings'] = {
    ok: true,
    enabled: true,
    event_buffer_size: 512,
    items: [
      { bridge_id: 'bridge-demo-a', label: '示例接入 A', enabled: true, has_token: true, token_masked: 'demo…0001', cross_session: true, operator: true },
      { bridge_id: 'bridge-demo-b', label: '示例接入 B', enabled: false, has_token: true, token_masked: 'demo…0002', cross_session: false, operator: false },
    ],
  };

  DATA['GET /api/qq-bot/settings'] = {
    ok: true,
    enabled: true,
    accounts: [
      {
        app_id: '1000000001',
        bridge_id: 'qq-official-1000000001',
        app_secret_masked: 'demo…a001',
        has_secret: true,
        sandbox: false,
        enabled: true,
        label: '账号 A',
        owner_openids: ['openid_demo_0001'],
        history_bytes: 0,
        active_message_state: '',
        service: { state: 'connected', detail: '' },
      },
      {
        app_id: '1000000002',
        bridge_id: 'qq-official-1000000002',
        app_secret_masked: 'demo…a002',
        has_secret: true,
        sandbox: false,
        enabled: true,
        label: '账号 B',
        owner_openids: [],
        history_bytes: 0,
        active_message_state: '',
        service: { state: 'connected', detail: '' },
      },
    ],
  };
})();
