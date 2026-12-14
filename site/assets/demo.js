(() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };

  const HINT = '点图上的青色圆点，看这一块在做什么。';

  const SHOTS = {
    d1: [
      {
        img: 'assets/shots/s01_tasks.webp', alt: '任务大厅', label: '任务大厅', w: 1580, h: 872,
        pins: [
          { x: 38.0, y: 60.1, t: '任务卡', d: '一句话交办的事；点开这张卡就是它的节点树。' },
          { x: 18.7, y: 51.4, t: '状态', d: '每一块都有状态：排队、进行中、等待、已完成、失败。' },
          { x: 43.7, y: 76.1, t: '节点数', d: '这条任务用了几个节点、占了多少磁盘，直接写在卡上。' },
        ],
      },
      {
        img: 'assets/shots/s01_tree.webp', alt: '节点树', label: '节点树', w: 2200, h: 890,
        pins: [
          { x: 83.6, y: 7.9, t: '根节点', d: '它先把任务拆成几块，再分给下面的节点。' },
          { x: 13.8, y: 54.8, t: '子节点', d: '几块同时做；父节点做一部分，子节点做一部分。' },
          { x: 72.5, y: 40.4, t: '验收', d: '子节点做完，父节点验收通过，这一块才算完成。' },
        ],
      },
    ],
    d2: [
      {
        img: 'assets/shots/s02_longterm.webp', alt: '长期任务', label: '长期任务', w: 2060, h: 1170,
        pins: [
          { x: 14.1, y: 5.6, t: '长期任务', d: '长期任务按组放在一起，排期和状态都在这一页。' },
          { x: 8.7, y: 15.4, t: '待命', d: '待命：这条线在等下一个时间点，到点自己醒。' },
          { x: 27.7, y: 29.1, t: '最近', d: '最近一次醒来的时间；没动静的时候它不占着。' },
          { x: 8.7, y: 58.5, t: '暂停', d: '随时可以停，停了之后还能接着做。' },
        ],
      },
    ],
    d3: [
      {
        img: 'assets/shots/s03_sessions.webp', alt: '会话列表与会话内容', label: '会话', w: 1720, h: 1400,
        pins: [
          { x: 10.2, y: 45.7, t: '写稿会话', d: '一个会话只管一件事：写稿的只写稿。' },
          { x: 10.2, y: 60.4, t: '评审会话', d: '评审的只挑毛病；会话之间可以互相叫醒。' },
          { x: 45.3, y: 23.3, t: '会话消息', d: '交接只传结论，不传整段历史。' },
        ],
      },
    ],
    d4: [
      {
        img: 'assets/shots/s04_memory.webp', alt: '记忆管理', label: '记忆', w: 1640, h: 964,
        pins: [
          { x: 7.1, y: 16.0, t: '增加', d: '刚写进记忆库的规则，所有会话下次开工就带着。' },
          { x: 17.4, y: 57.1, t: '修改', d: '已有规则被更新，所有会话跟着变。' },
          { x: 84.8, y: 16.0, t: '时间', d: '每条都记着写入时间；记忆按域分，全局一份、会话一份。' },
        ],
      },
    ],
    d5: [
      {
        img: 'assets/shots/s05_external.webp', alt: '外部接入', label: '外部接入', w: 1996, h: 676,
        pins: [
          { x: 24.0, y: 5.9, t: '官方 QQ 机器人', d: '订阅由它自己建：接上账号之后，有新事件才醒。' },
          { x: 92.7, y: 28.7, t: '已连接', d: '这一路的评论和互动会推过来，醒了只处理这一条。' },
          { x: 95.2, y: 68.0, t: '本号已停用', d: '停用之后，这一路不再唤醒它。' },
        ],
      },
    ],
    d6: [
      {
        img: 'assets/shots/s06_cost.webp', alt: '任务卡上的输入输出缓存', label: '任务卡', w: 1570, h: 744,
        pins: [
          { x: 53.5, y: 81.2, t: '缓存', d: '缓存命中直接显示在任务卡上。' },
          { x: 27.4, y: 81.2, t: '输入 / 输出', d: '三格并排，省下多少可以自己核对。' },
          { x: 20.4, y: 62.4, t: '占用大小', d: '这一条任务占了多少磁盘。' },
        ],
      },
    ],
    d7: [
      {
        img: 'assets/shots/s07_stickers.webp', alt: '表情包管理', label: '表情包', w: 1682, h: 920,
        pins: [
          { x: 30.9, y: 16.1, t: '描述', d: '每个分类只写一句「什么时候用」，它就照这句话挑图。' },
          { x: 25.1, y: 9.3, t: '分类', d: '一个分类里注册了几张图，直接显示。' },
          { x: 13.1, y: 36.5, t: '图', d: '同一个分类里的图可以随时上传、停用、删除。' },
        ],
      },
    ],
    d8: [
      {
        img: 'assets/shots/s08_voice.webp', alt: '会话输入框与麦克风', label: '输入框', w: 2080, h: 350,
        pins: [
          { x: 16.3, y: 54.3, t: '麦克风', d: '按住说话：转写在本机完成，音频不上传。' },
          { x: 56.7, y: 28.6, t: '输入框', d: '转写出来的文字直接进会话，和打字一样。' },
          { x: 92.8, y: 54.3, t: '发送', d: '也可以上传图片或文件作为补充。' },
        ],
      },
    ],
    d9: [
      {
        img: 'assets/shots/s09_sandbox.webp', alt: '沙箱环境与会话档位', label: '沙箱', w: 1632, h: 1180,
        pins: [
          { x: 12.9, y: 35.9, t: '受限', d: '受限档：可读写本会话工作目录内的文件，默认不能执行命令。' },
          { x: 63.7, y: 35.9, t: '全权限', d: '全权限：按现有权限执行；档位随时可改。' },
          { x: 40.4, y: 51.7, t: '额外可写目录', d: '受限档也可以额外放行几个目录。' },
          { x: 14.1, y: 67.8, t: '沙箱文件', d: '文件写在会话工作目录里。' },
        ],
      },
    ],
  };

  function render(box) {
    const shots = SHOTS[box.id];
    if (!shots) return;
    let index = 0;
    const tabs = el('div', 'shot-tabs');
    const frame = el('div', 'shot');
    const note = el('div', 'shot-note');
    if (shots.length > 1) box.appendChild(tabs);
    box.appendChild(frame);
    box.appendChild(note);

    function select(button, pin) {
      frame.querySelectorAll('.pin').forEach((node) => node.classList.toggle('on', node === button));
      note.textContent = '';
      note.appendChild(el('b', '', pin.t));
      note.appendChild(el('span', '', pin.d));
    }

    function draw() {
      const shot = shots[index];
      tabs.textContent = '';
      shots.forEach((item, i) => {
        const tab = el('button', i === index ? 'on' : '', item.label);
        tab.type = 'button';
        tab.addEventListener('click', () => { index = i; draw(); });
        tabs.appendChild(tab);
      });

      frame.textContent = '';
      const image = el('img');
      image.src = shot.img;
      image.alt = shot.alt;
      image.width = shot.w;
      image.height = shot.h;
      image.loading = 'lazy';
      frame.appendChild(image);

      shot.pins.forEach((pin) => {
        const button = el('button', 'pin' + (pin.x > 60 ? ' left' : '') + (pin.y > 70 ? ' up' : ''));
        button.type = 'button';
        button.style.left = pin.x + '%';
        button.style.top = pin.y + '%';
        button.setAttribute('aria-label', `${pin.t}：${pin.d}`);
        button.appendChild(el('span', 'tip', `${pin.t}：${pin.d}`));
        button.addEventListener('click', () => select(button, pin));
        frame.appendChild(button);
      });

      note.textContent = HINT;
    }

    draw();
  }

  document.querySelectorAll('.shot-demo').forEach(render);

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
})();
