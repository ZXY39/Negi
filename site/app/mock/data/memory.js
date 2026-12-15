/* 演示用记忆三列数据：全部虚构，不取自任何真实项目数据。 */
(() => {
  const DATA = (window.__MOCK_DATA__ = window.__MOCK_DATA__ || {});

  // 时间按「相对现在」生成并带本地时区偏移：同日只显示时分秒，不出现写死的日期。
  const pad2 = (n) => String(n).padStart(2, '0');
  const localIso = (date) => {
    const offset = -date.getTimezoneOffset();
    const sign = offset >= 0 ? '+' : '-';
    const abs = Math.abs(offset);
    return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())}T${pad2(date.getHours())}:${pad2(date.getMinutes())}:${pad2(date.getSeconds())}${sign}${pad2(Math.floor(abs / 60))}:${pad2(abs % 60)}`;
  };
  const BASE_NOW = Date.now();
  const ago = (minutes, extraSeconds = 0) => localIso(new Date(BASE_NOW - minutes * 60_000 - extraSeconds * 1000));

  const queueItem = (requestId, text, createdAt, decisionSource) => ({
    request_id: requestId,
    status: 'pending',
    cancel_requested: false,
    created_at: createdAt,
    processing_started_at: '',
    payload_text: text,
    payload_char_count: text.length,
    decision_source: decisionSource,
    trigger_source: '',
    op: 'write',
    source_op: 'write',
    session_key: 'web:demo-decide',
    retry_after: '',
    last_error_text: '',
  });

  const change = (type, memoryId, content, original) => {
    const row = { type, memory_id: memoryId, content, applied: true, status: 'applied' };
    if (original !== undefined) {
      row.original_content = original;
      row.original_missing = false;
    }
    return row;
  };

  const processedBatch = (batchId, row) => ({
    batch_id: batchId,
    op: row.op || 'write',
    source_op: row.op || 'write',
    status: row.status || 'applied',
    processed_at: row.processed_at,
    started_at: row.started_at,
    processing_duration_ms: row.duration_ms,
    request_ids: row.request_ids,
    request_count: row.request_ids.length,
    decision_sources: row.decision_sources || ['self'],
    session_keys: row.session_keys || ['web:demo-decide'],
    node_ids: [],
    task_ids: [],
    memory_domains: ['global'],
    domain_keys: ['global'],
    payload_texts: row.payload_texts,
    payload_char_counts: row.payload_texts.map((text) => text.length),
    usage: row.usage,
    model_chain: row.chain,
    attempted_model_chain: row.chain,
    attempt_count: row.chain.length,
    provider_request_ids: [],
    request_artifact_paths: [],
    usage_counted_requests: row.chain.length,
    trigger_sources: row.trigger_sources || ['stale_buffer'],
    memory_chars_after: row.chars_after,
    document_preview: '',
    change_preview: row.change_preview || '',
    noop_reason: row.noop_reason || '',
    changes: row.changes,
    inspired_memory_ids: [],
    compression_triggered: false,
    compressed_memory_ids: [],
    deleted_by_compression_ids: [],
    write_mode: row.write_mode,
    domain: 'global',
    domain_key: 'global',
    domain_kind: 'global',
    domain_label: '全局记忆',
    domain_session_key: '',
    domain_task_id: '',
  });

  const QUEUE = [
    queueItem('write_demo_0001', '格式规范：标题只用一级和二级；正文每段不超过三行；引用统一放段末。', ago(6), 'user'),
    queueItem('write_demo_0002', '交付口径：先给结论，再给依据；每条依据都要标出处。', ago(4), 'user'),
    queueItem('write_demo_0003', '流程规则：选题由人定，其余环节自动闭环。', ago(2), 'self'),
  ];

  /* 队列每条处理完落到已处理列的批次 */
  const RESULTS = {
    write_demo_0001: {
      changes: [change('add', 'm-demo-11', '格式规范：标题只用一级和二级；正文每段不超过三行；引用统一放段末。')],
      write_mode: 'add',
      usage: { input_tokens: 18_400, output_tokens: 1_260, cache_read_tokens: 12_800 },
      chain: ['demo-memory'],
      duration_ms: 5_400,
      change_preview: '新增：格式规范：标题只用一级和二级；正文每段不超过三行；引用统一放段末。',
      chars_after: 46_200,
    },
    write_demo_0002: {
      changes: [change('add', 'm-demo-12', '交付口径：先给结论，再给依据；每条依据都要标出处。')],
      write_mode: 'add',
      usage: { input_tokens: 19_100, output_tokens: 1_340, cache_read_tokens: 13_400 },
      chain: ['demo-memory'],
      duration_ms: 4_900,
      change_preview: '新增：交付口径：先给结论，再给依据；每条依据都要标出处。',
      chars_after: 46_320,
    },
    write_demo_0003: {
      changes: [change('rewrite', 'm-demo-03', '流程规则：选题由人定，其余环节自动闭环；遇到需要拍板的事再回来问。', '流程规则：选题由人定，其余自动闭环。')],
      write_mode: 'rewrite',
      usage: { input_tokens: 20_600, output_tokens: 1_520, cache_read_tokens: 14_100 },
      chain: ['demo-memory'],
      duration_ms: 6_200,
      change_preview: '修改：流程规则：选题由人定，其余环节自动闭环；遇到需要拍板的事再回来问。',
      chars_after: 46_410,
    },
  };

  DATA.__memory = {
    makeBatch: processedBatch,
    queue: QUEUE,
    results: RESULTS,
    processed: [
      processedBatch('write_demo_batch_01', {
        processed_at: ago(22),
        started_at: ago(22, 12),
        duration_ms: 12_000,
        request_ids: ['write_demo_0000'],
        payload_texts: ['排期规则：按既定时间点交付，做完回待命。'],
        usage: { input_tokens: 21_800, output_tokens: 1_480, cache_read_tokens: 15_200 },
        chain: ['demo-memory'],
        changes: [change('add', 'm-demo-01', '排期规则：按既定时间点交付，做完回待命。')],
        write_mode: 'add',
        change_preview: '新增：排期规则：按既定时间点交付，做完回待命。',
        chars_after: 45_900,
        decision_sources: ['user'],
        trigger_sources: ['user'],
      }),
      processedBatch('write_demo_batch_02', {
        processed_at: ago(50),
        started_at: ago(50, 19),
        duration_ms: 19_000,
        request_ids: ['write_demo_0000b'],
        payload_texts: ['复核规则：交付前先自检一遍口径和引用。'],
        usage: { input_tokens: 24_300, output_tokens: 1_910, cache_read_tokens: 16_600 },
        chain: ['demo-memory', 'demo-main'],
        changes: [change('rewrite', 'm-demo-02', '复核规则：交付前先自检一遍口径和引用，核不过就退回一次。', '复核规则：交付前先自检一遍。')],
        write_mode: 'rewrite',
        change_preview: '修改：复核规则：交付前先自检一遍口径和引用，核不过就退回一次。',
        chars_after: 45_700,
      }),
      processedBatch('write_demo_batch_03', {
        processed_at: ago(80),
        started_at: ago(80, 8),
        duration_ms: 8_000,
        request_ids: ['write_demo_0000c'],
        payload_texts: ['音色定版：统一用同一种音色。'],
        usage: { input_tokens: 17_200, output_tokens: 980, cache_read_tokens: 11_900 },
        chain: ['demo-memory'],
        changes: [],
        write_mode: '',
        noop_reason: '库里已有同一条规则，这次不重复写。',
        chars_after: 45_600,
      }),
    ],
    failed: [],
  };
})();
