(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const seg = (box, onPick) => {
    box.addEventListener('click', (event) => {
      const button = event.target.closest('button[data-v]');
      if (!button || !box.contains(button)) return;
      [...box.children].forEach((child) => child.classList.toggle('on', child === button));
      onPick(button.dataset.v);
    });
  };

  /* 01 派活 */
  function initDispatch() {
    const req = $('d1-req');
    const tree = $('d1-tree');
    if (!req || !tree) return;

    const PLANS = [
      {
        req: '把这三份资料整理成一版初稿',
        nodes: [
          { t: '读取三份资料，提取要点', tool: 'read_file ×3', mid: '已读 2 份，还差 1 份', end: '提取 12 条要点' },
          { t: '按提纲写成初稿', tool: 'write_file', mid: '初稿写到一半', end: '初稿 1,800 字，已写入会话目录' },
          { t: '自检格式并回传', tool: 'check_format', mid: '核对标题与清单格式', end: '格式通过，已回传' },
        ],
      },
      {
        req: '收集本周资料并出一版周报',
        nodes: [
          { t: '分头收集四个来源', tool: 'search ×4', mid: '已收集 2 个来源', end: '四个来源共 26 条' },
          { t: '去重并归类', tool: 'dedupe', mid: '正在合并重复项', end: '去重后 19 条，分成 4 类' },
          { t: '写成周报', tool: 'write_file', mid: '周报写到一半', end: '周报已生成，待你确认' },
        ],
      },
      {
        req: '核对交付清单并汇报',
        nodes: [
          { t: '逐项核对交付清单', tool: 'checklist', mid: '已核对 5 项', end: '8 项里 7 项已交，1 项缺附件' },
          { t: '追查缺的那一项', tool: 'search', mid: '在会话目录里找附件', end: '附件在草稿目录，已补上' },
          { t: '汇总成一句结论', tool: 'summarize', mid: '正在整理结论', end: '结论：8 项全部交付' },
        ],
      },
    ];
    const GENERIC = [
      { t: '评估需求并拆成几块', tool: 'plan', mid: '已拆成 3 块', end: '拆解完成' },
      { t: '分头执行', tool: 'delegate ×3', mid: '并行执行中', end: '三块都已完成' },
      { t: '汇总并回传', tool: 'summarize', mid: '正在汇总结果', end: '已回传给你' },
    ];
    const TIMING = [[0.4, 4.2], [1.2, 5.6], [2.0, 3.6]];

    let plan = PLANS[0];
    let started = Date.now();
    let sel = -1;
    let timer = null;
    let view = null;

    function nodeRow(title, tool) {
      const row = el('div', 'node');
      const head = el('div', 'node-head');
      const tag = el('span', 'tag', '排队');
      head.appendChild(tag);
      head.appendChild(el('span', 'node-title', title));
      if (tool) head.appendChild(el('span', 'node-tool', tool));
      row.appendChild(head);
      return { row, tag };
    }

    function build() {
      tree.textContent = '';
      const root = nodeRow(plan.req, '');
      root.row.appendChild(el('div', 'node-sub', `已评估：拆成 ${plan.nodes.length} 个节点并行做`));
      root.row.addEventListener('click', () => { sel = -1; paint(); });
      tree.appendChild(root.row);
      const nodes = plan.nodes.map((node, i) => {
        const row = nodeRow(node.t, node.tool);
        const bar = el('div', 'bar');
        const fill = el('i');
        fill.style.width = '0%';
        bar.appendChild(fill);
        row.row.appendChild(bar);
        row.row.addEventListener('click', () => { sel = i; paint(); });
        tree.appendChild(row.row);
        return { row: row.row, tag: row.tag, fill, data: node };
      });
      view = { root, nodes };
    }

    function paint() {
      const t = (Date.now() - started) / 1000;
      const states = plan.nodes.map((_, i) => {
        const [delay, dur] = TIMING[i];
        const p = Math.max(0, Math.min(1, (t - delay) / dur));
        if (p <= 0) return { p, label: '排队', cls: '' };
        if (p < 1) return { p, label: '进行中', cls: 'run' };
        return { p, label: '已完成', cls: 'ok' };
      });
      const allDone = states.every((s) => s.p >= 1);

      view.root.tag.textContent = allDone ? '已完成' : t < 0.4 ? '评估中' : '进行中';
      view.root.tag.className = 'tag ' + (allDone ? 'ok' : 'run');
      view.root.row.className = 'node' + (sel === -1 ? ' sel' : '');
      view.nodes.forEach((node, i) => {
        node.tag.textContent = states[i].label;
        node.tag.className = 'tag ' + states[i].cls;
        node.fill.style.width = Math.round(states[i].p * 100) + '%';
        node.row.className = 'node' + (sel === i ? ' sel' : '');
      });

      const detail = $('d1-detail');
      detail.textContent = '';
      if (sel === -1) {
        detail.appendChild(el('b', '', '这一轮'));
        detail.appendChild(el('span', '', `已评估需求，拆成 ${plan.nodes.length} 个节点并行做；并发由机器负载实时决定。`));
      } else {
        const node = plan.nodes[sel];
        const p = states[sel].p;
        const used = Math.max(0, Math.min(t - TIMING[sel][0], TIMING[sel][1]));
        const note = p <= 0 ? '还没开始' : p < 0.6 ? node.mid : node.end;
        detail.appendChild(el('b', '', node.t));
        detail.appendChild(el('span', '', `${note} · 工具 ${node.tool} · 已用时 ${used.toFixed(1)}s`));
      }
      if (allDone && timer) { clearInterval(timer); timer = null; }
    }

    function start() {
      const text = req.value.trim();
      if (!text) { req.focus(); return; }
      plan = PLANS.find((p) => p.req === text) || { req: text, nodes: GENERIC };
      started = Date.now();
      sel = -1;
      build();
      paint();
      if (timer) clearInterval(timer);
      timer = setInterval(paint, 150);
    }

    PLANS.forEach((p) => {
      const button = el('button', '', p.req);
      button.type = 'button';
      button.addEventListener('click', () => { req.value = p.req; start(); });
      $('d1-presets').appendChild(button);
    });
    $('d1-send').addEventListener('click', start);
    req.addEventListener('keydown', (event) => { if (event.key === 'Enter') start(); });

    build();
    paint();
    timer = setInterval(paint, 150);
  }

  /* 02 自驱 */
  function initSchedule() {
    const box = $('d2-sched');
    if (!box) return;
    const what = $('d2-what');
    const fire = $('d2-fire');
    const next = $('d2-next');
    const flow = $('d2-flow');
    const result = $('d2-result');

    const ROWS = [
      { time: '每天 09:00', title: '收集当日资料', next: '明天 09:00', on: true, what: '到点自己醒来，分头收集当日资料，汇总成一份清单。' },
      { time: '每天 12:30', title: '整理候选清单', next: '明天 12:30', on: true, what: '把上午收集的资料去重、归类，挑出值得做的几条。' },
      { time: '每周一 08:00', title: '出一版周报', next: '下周一 08:00', on: true, what: '把这一周的结果和待办写成周报，发回会话等你确认。' },
      { time: '每晚 22:00', title: '汇总当日进度', next: '今晚 22:00', on: false, what: '把今天各条线的进度汇总成一句结论，顺带标出卡住的地方。' },
    ];
    const STEPS = ['醒来', '收集资料', '整理候选', '交付'];
    let sel = 0;
    let running = false;
    STEPS.forEach((step) => flow.appendChild(el('li', '', step)));

    function nextText() {
      const on = ROWS.filter((r) => r.on);
      next.textContent = on.length ? `下次唤醒：${on[0].next}（${on[0].title}）` : '没有启用中的排期';
    }

    function draw() {
      box.textContent = '';
      ROWS.forEach((row, i) => {
        const node = el('div', 'sched-row' + (i === sel ? ' sel' : '') + (row.on ? '' : ' off'));
        node.appendChild(el('span', 'sched-time', row.time));
        node.appendChild(el('span', 'sched-title', row.title));
        node.appendChild(el('span', 'sched-next', row.on ? `下次 ${row.next}` : '已停用'));
        const toggle = el('button', 'switch');
        toggle.type = 'button';
        toggle.setAttribute('role', 'switch');
        toggle.setAttribute('aria-checked', String(row.on));
        toggle.setAttribute('aria-label', `${row.title} 排期开关`);
        toggle.addEventListener('click', (event) => {
          event.stopPropagation();
          row.on = !row.on;
          draw();
          nextText();
        });
        node.appendChild(toggle);
        node.addEventListener('click', () => { sel = i; what.textContent = row.what; draw(); });
        box.appendChild(node);
      });
    }

    function setStep(index) {
      [...flow.children].forEach((item, j) => { item.className = j === index ? 'on' : j < index ? 'done' : ''; });
    }

    fire.addEventListener('click', () => {
      if (running) return;
      running = true;
      fire.disabled = true;
      setStep(-1);
      result.className = 'result';
      result.textContent = '醒来了，正在走这条工作线…';
      STEPS.forEach((_, i) => setTimeout(() => {
        setStep(i);
        if (i !== STEPS.length - 1) return;
        result.className = 'result ok';
        result.textContent = '已交付：今日资料 12 条，候选 3 个，结果已发回会话。';
        running = false;
        fire.disabled = false;
      }, 400 + i * 850));
    });

    draw();
    nextText();
    what.textContent = ROWS[0].what;
  }

  /* 03 分工 */
  function initLanes() {
    const box = $('d3-lanes');
    if (!box) return;
    const send = $('d3-send');
    const said = $('d3-said');
    const detail = $('d3-detail');

    const LANES = [
      { role: '决策', scope: '只定方向和口径，不写稿', lines: ['等你给需求'], on: false },
      { role: '写稿', scope: '只按提纲写稿，不改方向', lines: ['空闲'], on: false },
      { role: '评审', scope: '只挑毛病、核对口径', lines: ['空闲'], on: false },
    ];
    const REQS = [
      { req: '把这三份资料整理成一版初稿', steps: ['定方向：结论先行，三段式', '写成稿：1,800 字，已落盘', '通过：口径和格式都对'] },
      { req: '给下周排一版内容日历', steps: ['定方向：一天一条，先给结论', '写成稿：7 条日历已排好', '退回一次：缺一条排期依据'] },
      { req: '把上周的复盘改短一半', steps: ['定方向：留结论和待办，删过程', '改成稿：1,200 字', '通过：比上一版短一半'] },
    ];
    let sel = 0;
    let idx = 0;
    let busy = false;

    function draw() {
      box.textContent = '';
      LANES.forEach((lane, i) => {
        if (i) box.appendChild(el('div', 'lane-arrow', '→'));
        const card = el('div', 'lane' + (i === sel ? ' sel' : '') + (lane.on ? ' on' : ''));
        card.appendChild(el('div', 'lane-role', lane.role));
        card.appendChild(el('div', 'lane-name', `会话 ${'ABC'[i]}`));
        const lines = el('div', 'lane-lines');
        lane.lines.slice(-2).forEach((text) => lines.appendChild(el('div', '', text)));
        card.appendChild(lines);
        card.addEventListener('click', () => { sel = i; draw(); });
        box.appendChild(card);
      });
      detail.textContent = '';
      detail.appendChild(el('b', '', LANES[sel].role));
      detail.appendChild(el('span', '', `${LANES[sel].scope}。交接只传结论，不传整段历史。`));
    }

    send.addEventListener('click', () => {
      if (busy) return;
      busy = true;
      const item = REQS[idx++ % REQS.length];
      said.textContent = `你说：${item.req}`;
      LANES.forEach((lane) => { lane.on = false; });
      item.steps.forEach((line, i) => setTimeout(() => {
        LANES.forEach((lane, j) => { lane.on = j === i; });
        LANES[i].lines.push(line);
        if (LANES[i].lines.length > 2) LANES[i].lines.shift();
        sel = i;
        draw();
        if (i === item.steps.length - 1) {
          setTimeout(() => {
            LANES.forEach((lane) => { lane.on = false; });
            busy = false;
            draw();
          }, 900);
        }
      }, 350 + i * 1000));
    });

    draw();
  }

  /* 04 记忆 */
  function initMemory() {
    const lib = $('d4-lib');
    if (!lib) return;
    const listA = $('d4-listA');
    const listB = $('d4-listB');
    const input = $('d4-text');
    const add = $('d4-add');
    const detail = $('d4-detail');
    const flashA = $('d4-flashA');
    const flashB = $('d4-flashB');

    const ROWS = [
      { id: 1, text: '格式规范：内容落在安全区内', scope: 'global' },
      { id: 2, text: '流程规则：选题由人定，其余自动闭环', scope: 'global' },
    ];
    const PRESETS = ['交付口径：先给结论再给依据', '排期规则：按既定时间点交付', '复核规则：交付前先自检一遍', '音色定版：统一用同一种音色'];
    let seq = 2;
    let sel = 1;
    let scope = 'global';
    let flashId = 0;
    let pid = 0;
    let flashTimer = null;

    function rowNode(row, where) {
      const node = el('div', 'mem-row' + (row.id === sel ? ' sel' : '') + (row.id === flashId ? ' new' : ''));
      node.appendChild(el('div', '', row.text));
      if (where === 'lib') node.appendChild(el('span', 'scope', row.scope === 'global' ? '全局 · 所有会话' : '只给会话 A'));
      node.addEventListener('click', () => { sel = row.id; draw(); });
      return node;
    }

    function draw() {
      lib.textContent = '';
      listA.textContent = '';
      listB.textContent = '';
      ROWS.forEach((row) => lib.appendChild(rowNode(row, 'lib')));
      ROWS.forEach((row) => listA.appendChild(rowNode(row, 'a')));
      const globals = ROWS.filter((row) => row.scope === 'global');
      globals.forEach((row) => listB.appendChild(rowNode(row, 'b')));
      const hidden = ROWS.length - globals.length;
      if (hidden) listB.appendChild(el('div', 'small dim', `另有 ${hidden} 条只给会话 A`));

      detail.textContent = '';
      const row = ROWS.find((r) => r.id === sel);
      if (!row) {
        detail.appendChild(el('span', '', '点任意一条看详情，也可以删掉。'));
        return;
      }
      detail.appendChild(el('b', '', row.text));
      detail.appendChild(el('span', '', row.scope === 'global' ? '全局：所有会话下次开工都带着' : '只给会话 A：别的会话看不到'));
      const remove = el('button', 'btn-s', '删掉这条');
      remove.type = 'button';
      remove.addEventListener('click', () => {
        ROWS.splice(ROWS.indexOf(row), 1);
        sel = ROWS.length ? ROWS[ROWS.length - 1].id : 0;
        flashId = 0;
        draw();
      });
      detail.appendChild(remove);
    }

    add.addEventListener('click', () => {
      const text = input.value.trim();
      if (!text) { input.focus(); return; }
      const row = { id: ++seq, text, scope };
      ROWS.push(row);
      sel = row.id;
      flashId = row.id;
      flashA.textContent = '已写入';
      flashB.textContent = scope === 'global' ? '已同步 +1' : '看不到';
      flashB.className = 'tag ' + (scope === 'global' ? 'ok' : 'no');
      draw();
      input.value = PRESETS[pid++ % PRESETS.length];
      if (flashTimer) clearTimeout(flashTimer);
      flashTimer = setTimeout(() => {
        flashId = 0;
        flashA.textContent = '';
        flashB.textContent = '';
        draw();
      }, 1400);
    });

    seg($('d4-scope'), (value) => { scope = value; });
    draw();
  }

  /* 05 事件订阅 */
  function initEvents() {
    const list = $('d5-events');
    if (!list) return;
    const stateEl = $('d5-state');
    const wakesEl = $('d5-wakes');
    const tokensEl = $('d5-tokens');
    const logEl = $('d5-log');

    const POOL = ['评论：这条的排版可以再松一点', '互动：有人转发了第 3 条', '评论：链接打不开', '关注：新增 2 个关注', '评论：求下一期讲讲这个'];
    const items = [];
    const pending = [];
    let mode = 'sub';
    let wakes = 0;
    let tokens = 0;
    let pid = 0;
    let busy = false;
    let poll = null;

    function log(text) {
      logEl.prepend(el('div', '', text));
      while (logEl.children.length > 4) logEl.lastChild.remove();
    }

    function meters() {
      wakesEl.textContent = String(wakes);
      tokensEl.textContent = tokens.toLocaleString();
    }

    function draw() {
      list.textContent = '';
      items.slice(-4).forEach((item) => {
        const row = el('div', 'ev-item' + (item.done ? ' done' : ''));
        row.appendChild(el('span', '', item.text));
        row.appendChild(el('span', 'tag' + (item.done ? ' ok' : ''), item.done ? '已处理' : '待处理'));
        list.appendChild(row);
      });
      meters();
    }

    function wake(reason) {
      wakes += 1;
      tokens += 400;
      stateEl.textContent = '醒着';
      stateEl.className = 'agent-state awake';
      log(reason);
      meters();
    }

    function sleep() {
      stateEl.textContent = '睡着';
      stateEl.className = 'agent-state';
    }

    function pump() {
      if (busy) return;
      const item = pending.shift();
      if (!item) {
        if (mode !== 'poll') return;
        wake('醒一次：没有新事件');
        setTimeout(sleep, 450);
        return;
      }
      busy = true;
      wake(`处理一条：${item.text.slice(0, 12)}…`);
      setTimeout(() => {
        item.done = true;
        tokens += 1200;
        busy = false;
        draw();
        sleep();
        log('处理完，接着睡');
      }, 1000);
    }

    function setMode(value) {
      mode = value;
      if (poll) { clearInterval(poll); poll = null; }
      if (mode === 'poll') {
        log('改成轮询：每 1.8 秒醒一次');
        poll = setInterval(pump, 1800);
        pump();
      } else {
        log('改成订阅：有事件才醒');
        if (!busy) sleep();
      }
    }

    $('d5-event').addEventListener('click', () => {
      const item = { text: POOL[pid++ % POOL.length], done: false };
      items.push(item);
      pending.push(item);
      draw();
      if (mode === 'sub') pump();
    });

    seg($('d5-mode'), setMode);
    draw();
  }

  /* 06 成本 */
  function initCache() {
    const rateEl = $('d6-rate');
    if (!rateEl) return;
    const hitBar = $('d6-hitbar');
    const restBar = $('d6-restbar');
    const meta = $('d6-meta');
    const turnsEl = $('d6-turns');

    const INPUT = 12000;
    let mode = 'append';
    let turns = 5;

    const hit = (i) => (i === 1 ? 0 : mode === 'append' ? INPUT - 800 : 3700);
    const rate = (i) => Math.round((hit(i) / INPUT) * 100);

    function draw() {
      const now = rate(turns);
      rateEl.textContent = now + '%';
      hitBar.style.width = now + '%';
      restBar.style.width = (100 - now) + '%';
      meta.textContent = `本轮输入 ${INPUT.toLocaleString()} · 命中 ${hit(turns).toLocaleString()} · 新增 ${(INPUT - hit(turns)).toLocaleString()}`;
      turnsEl.textContent = '';
      for (let i = Math.max(1, turns - 5); i <= turns; i++) {
        const row = el('div', 'turn');
        row.appendChild(el('span', '', `第 ${i} 轮`));
        const bar = el('div', 'hit-bar');
        const fill = el('i');
        fill.style.width = rate(i) + '%';
        const rest = el('u');
        rest.style.width = (100 - rate(i)) + '%';
        bar.appendChild(fill);
        bar.appendChild(rest);
        row.appendChild(bar);
        row.appendChild(el('b', '', rate(i) + '%'));
        turnsEl.appendChild(row);
      }
    }

    seg($('d6-mode'), (value) => { mode = value; draw(); });
    $('d6-turn').addEventListener('click', () => { turns += 1; draw(); });
    draw();
  }

  /* 07 像人 */
  function initPersona() {
    const chat = $('d7-chat');
    if (!chat) return;
    const nameEl = $('d7-name');
    const avatar = $('d7-avatar');
    const shelf = $('d7-shelf');
    const say = $('d7-say');
    const SUGGEST = ['辛苦了', '好了没', '这也太离谱了', '早'];

    const KINDS = [
      { id: 'cheer', name: '鼓励', rule: '对方说辛苦了、夸你的时候', keys: ['辛苦', '谢', '棒', '厉害', '不错'], color: '#0d9488' },
      { id: 'hurry', name: '催办', rule: '被催进度、问做到哪了的时候', keys: ['催', '进度', '好了没', '到哪', '什么时候', '快'], color: '#b45309' },
      { id: 'speechless', name: '无语', rule: '被离谱要求噎住的时候', keys: ['离谱', '又', '再', '？？', '啊这', '无语'], color: '#6b7280' },
      { id: 'hello', name: '日常', rule: '打招呼和收尾的时候', keys: ['你好', '早', '晚安', '在吗', '拜', '嗨'], color: '#2563eb' },
    ];
    const LINES = {
      warm: { cheer: '不辛苦，交给我。', hurry: '在做了，进展我盯着。', speechless: '……行，我试试。', hello: '{name} 在的，你说。' },
      snark: { cheer: '这点活儿不算什么。', hurry: '催也没落下，放心。', speechless: '……你是认真的？', hello: '{name} 在，说吧。' },
      dry: { cheer: '收到。', hurry: '在做。', speechless: '……收到。', hello: '{name} 在。' },
    };
    const MOUTH = {
      cheer: 'M16 33 Q24 41 32 33',
      hurry: 'M17 36 L31 36',
      speechless: 'M16 37 Q24 33 32 37',
      hello: 'M17 32 Q24 38 31 32',
    };
    let mood = 'warm';
    let last = '';
    let said = 0;

    function sticker(id) {
      const kind = KINDS.find((k) => k.id === id) || KINDS[3];
      return `<svg viewBox="0 0 48 48" aria-hidden="true"><circle cx="24" cy="24" r="21" fill="${kind.color}" opacity="0.12"/><circle cx="24" cy="24" r="21" fill="none" stroke="${kind.color}" stroke-width="1.6"/><circle cx="17" cy="20" r="2.4" fill="${kind.color}"/><circle cx="31" cy="20" r="2.4" fill="${kind.color}"/><path d="${MOUTH[kind.id]}" fill="none" stroke="${kind.color}" stroke-width="2.4" stroke-linecap="round"/></svg>`;
    }

    function stickerNode(id) {
      const holder = el('span');
      holder.innerHTML = sticker(id);
      return holder.firstChild;
    }

    function pick(text) {
      return KINDS.find((kind) => kind.keys.some((key) => text.includes(key))) || KINDS[3];
    }

    function drawShelf() {
      shelf.textContent = '';
      KINDS.forEach((kind) => {
        const item = el('div', 'shelf-item' + (kind.id === last ? ' on' : ''));
        item.appendChild(stickerNode(kind.id));
        const text = el('span');
        text.appendChild(el('b', '', kind.name));
        text.appendChild(el('span', '', kind.rule));
        item.appendChild(text);
        shelf.appendChild(item);
      });
    }

    function me(text) {
      chat.appendChild(el('div', 'bubble me', text));
      chat.scrollTop = chat.scrollHeight;
    }

    function reply(text) {
      const kind = pick(text);
      last = kind.id;
      const name = nameEl.value.trim() || '它';
      const bubble = el('div', 'bubble');
      bubble.appendChild(el('div', '', LINES[mood][kind.id].replace('{name}', name)));
      const row = el('div', 'sticker');
      row.appendChild(stickerNode(kind.id));
      row.appendChild(el('span', '', `表情包 · ${kind.name}`));
      bubble.appendChild(row);
      bubble.appendChild(el('span', 'why', `挑图依据：${kind.rule}`));
      chat.appendChild(bubble);
      chat.scrollTop = chat.scrollHeight;
      drawShelf();
    }

    function send() {
      const text = say.value.trim();
      if (!text) { say.focus(); return; }
      me(text);
      setTimeout(() => reply(text), 350);
      say.value = SUGGEST[++said % SUGGEST.length];
    }

    $('d7-send').addEventListener('click', send);
    say.addEventListener('keydown', (event) => { if (event.key === 'Enter') send(); });
    nameEl.addEventListener('input', () => { avatar.textContent = (nameEl.value.trim()[0] || 'N').toUpperCase(); });
    seg($('d7-mood'), (value) => { mood = value; });

    me('辛苦了');
    reply('辛苦了');
  }

  /* 08 语音 */
  function initVoice() {
    const mic = $('d8-mic');
    const chat = $('d8-chat');
    if (!mic || !chat) return;

    const LINES = [
      { text: '把这三份资料整理成一版初稿', reply: '收到，已派出：拆成 3 个节点并行做，做完回你。' },
      { text: '今晚八点前把周报发我', reply: '好，排期已加：今晚 20:00 交付周报。' },
      { text: '先别发，等我确认', reply: '已停住，等你确认再发。' },
    ];
    let index = 0;
    let rec = null;

    function bubble(cls, text) {
      const node = el('div', 'bubble ' + cls, text);
      chat.appendChild(node);
      chat.scrollTop = chat.scrollHeight;
      return node;
    }

    function start() {
      if (rec) return;
      const line = LINES[index % LINES.length];
      const node = el('div', 'bubble me');
      const voice = el('div', 'voice');
      const bars = el('div', 'bars');
      for (let k = 0; k < 9; k++) bars.appendChild(el('i'));
      const dur = el('span', 'small dim', '0.0s');
      voice.appendChild(bars);
      voice.appendChild(dur);
      node.appendChild(voice);
      chat.appendChild(node);
      chat.scrollTop = chat.scrollHeight;
      const t0 = Date.now();
      const tick = setInterval(() => { dur.textContent = ((Date.now() - t0) / 1000).toFixed(1) + 's'; }, 100);
      rec = { line, node, bars, dur, t0, tick, closing: false };
      mic.classList.add('rec');
      mic.textContent = '正在听…';
    }

    function finish() {
      if (!rec || rec.closing) return;
      rec.closing = true;
      const held = (Date.now() - rec.t0) / 1000;
      clearInterval(rec.tick);
      rec.bars.remove();
      rec.dur.textContent = (held < 0.6 ? 1.6 : held).toFixed(1) + 's';
      const line = rec.line;
      rec.node.appendChild(el('div', '', `本机转写：${line.text}`));
      setTimeout(() => {
        bubble('', line.reply);
        mic.classList.remove('rec');
        mic.textContent = '按住说话';
        rec = null;
        index += 1;
      }, 800);
    }

    function stop() {
      if (!rec || rec.closing) return;
      const held = (Date.now() - rec.t0) / 1000;
      if (held < 0.6) { setTimeout(finish, 1600 - held * 1000); return; }
      finish();
    }

    mic.addEventListener('pointerdown', (event) => { event.preventDefault(); start(); });
    window.addEventListener('pointerup', () => { if (rec && !rec.closing) stop(); });
    mic.addEventListener('keydown', (event) => {
      if (event.key !== 'Enter' && event.key !== ' ') return;
      event.preventDefault();
      if (!rec) start();
      stop();
    });

    const seed = el('div', 'bubble me');
    seed.appendChild(el('div', 'small dim', '语音 1.8s'));
    seed.appendChild(el('div', '', `本机转写：${LINES[0].text}`));
    chat.appendChild(seed);
    bubble('', LINES[0].reply);
    index = 1;
  }

  /* 09 守得住 */
  function initSandbox() {
    const who = $('d9-who');
    if (!who) return;
    const matrix = $('d9-matrix');
    const result = $('d9-result');

    const TIERS = ['limited', 'normal', 'full'];
    const NAME = { limited: '受限', normal: '常规', full: '完全信任' };
    const WHO = [
      { name: '你自己', tier: 'full' },
      { name: '群成员', tier: 'limited' },
      { name: '陌生人', tier: 'limited' },
    ];
    const CAPS = [
      { name: '写自己的会话目录', ok: { limited: true, normal: true, full: true } },
      { name: '写工作目录', ok: { limited: false, normal: true, full: true } },
      { name: '写系统目录', ok: { limited: false, normal: false, full: true } },
      { name: '读全局记忆库', ok: { limited: false, normal: true, full: true } },
      { name: '执行命令这类高危工具', ok: { limited: false, normal: false, full: true } },
    ];
    const TARGET = { session: '会话目录', work: '工作目录', system: '系统目录' };
    const TARGET_CAP = { session: 0, work: 1, system: 2 };
    let sel = 1;
    let target = 'work';

    function draw() {
      who.textContent = '';
      WHO.forEach((person, i) => {
        const row = el('div', 'who-row' + (i === sel ? ' sel' : ''));
        row.appendChild(el('span', 'who-name', person.name));
        const box = el('div', 'seg');
        TIERS.forEach((tier) => {
          const button = el('button', tier === person.tier ? 'on' : '', NAME[tier]);
          button.type = 'button';
          button.addEventListener('click', (event) => {
            event.stopPropagation();
            person.tier = tier;
            sel = i;
            draw();
            verdict();
          });
          box.appendChild(button);
        });
        row.appendChild(box);
        row.addEventListener('click', () => { sel = i; draw(); verdict(); });
        who.appendChild(row);
      });

      const person = WHO[sel];
      matrix.textContent = '';
      CAPS.forEach((cap) => {
        const row = el('div', 'matrix-row');
        row.appendChild(el('span', '', cap.name));
        row.appendChild(el('span', 'tag ' + (cap.ok[person.tier] ? 'ok' : 'no'), cap.ok[person.tier] ? '允许' : '拒绝'));
        matrix.appendChild(row);
      });
      const memory = el('div', 'matrix-row');
      memory.appendChild(el('span', '', '记忆'));
      memory.appendChild(el('span', 'tag', person.tier === 'limited' ? '各用各的' : '共享同一份'));
      matrix.appendChild(memory);
    }

    function verdict() {
      const person = WHO[sel];
      const cap = CAPS[TARGET_CAP[target]];
      if (cap.ok[person.tier]) {
        result.className = 'result ok';
        result.textContent = `已写入${TARGET[target]}（${person.name} · ${NAME[person.tier]}档）。`;
        return;
      }
      result.className = 'result no';
      const tail = person.tier === 'limited' ? '受限档只放行自己的会话目录。' : '';
      result.textContent = `拒绝：${person.name} 在${NAME[person.tier]}档，不能写${TARGET[target]}。${tail}`;
    }

    seg($('d9-target'), (value) => { target = value; verdict(); });
    $('d9-try').addEventListener('click', verdict);
    draw();
    verdict();
  }

  document.querySelectorAll('.copy').forEach((button) => {
    button.addEventListener('click', async () => {
      const text = $(button.dataset.target).textContent;
      try {
        await navigator.clipboard.writeText(text);
        button.textContent = '已复制';
      } catch (error) {
        button.textContent = '请手动复制';
      }
      setTimeout(() => { button.textContent = '复制'; }, 1600);
    });
  });

  initDispatch();
  initSchedule();
  initLanes();
  initMemory();
  initEvents();
  initCache();
  initPersona();
  initVoice();
  initSandbox();
})();
