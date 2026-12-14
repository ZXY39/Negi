(() => {
  const $ = (id) => document.getElementById(id);
  const frames = [...document.querySelectorAll('.demo-frame')];
  // ?manual=1 关掉自动播放，只留按钮（验证脚本用）。
  const MANUAL = new URLSearchParams(location.search).has('manual');

  /* 滚到这一块就自动播一遍；按钮是「再播放一次」。
   * f1/f2/f4 由演示层自己循环，这里只管需要点一下才动的几块。
   * 每一步是 [动作, 播完这一步要等多久再播下一步]。 */
  const AUTOPLAY = {
    f3: [['inbound', 6000], ['send', 7500], ['silent', 0]],
    f5: [['drop', 0]],
    f6: [['degrade', 0]],
    f7: [['stickers', 0]],
    f8: [['attack', 0]],
  };

  function load(frame) {
    if (frame.dataset.loaded) return;
    const iframe = frame.querySelector('iframe');
    frame.dataset.loaded = '1';
    // 监听器只绑一次：卸载再加载时重复绑定会让一次加载触发多次自动播放。
    if (!iframe.dataset.bound) {
      iframe.dataset.bound = '1';
      iframe.addEventListener('load', () => {
        if (iframe.getAttribute('src') === 'about:blank') return;
        frame.classList.add('ready');
        autoplay(frame);
      });
    }
    iframe.src = iframe.dataset.src;
  }

  function unload(frame) {
    if (!frame.dataset.loaded) return;
    const iframe = frame.querySelector('iframe');
    delete frame.dataset.loaded;
    frame.classList.remove('ready');
    iframe.src = 'about:blank';
  }

  // 演示页是八份真实前端，滚动到附近才加载、离远了就释放，避免一次开八份。
  function update() {
    const height = window.innerHeight;
    frames.forEach((frame) => {
      const rect = frame.getBoundingClientRect();
      const near = rect.top < height + 900 && rect.bottom > -900;
      const far = rect.top > height + 2600 || rect.bottom < -2600;
      if (near) load(frame);
      else if (far) unload(frame);
    });
  }
  window.addEventListener('scroll', update, { passive: true });
  window.addEventListener('resize', update);
  update();

  function demoFrame(section) {
    const frame = section.querySelector('.demo-frame');
    load(frame);
    return frame.querySelector('iframe');
  }

  // 前端起得比一次点击慢：动作重试到接口真的在。
  function withApi(section, run) {
    const iframe = demoFrame(section);
    const attempt = (tries) => {
      const api = iframe.contentWindow && iframe.contentWindow.__demo;
      if (api) { run(api); return; }
      if (tries > 0) setTimeout(() => attempt(tries - 1), 500);
    };
    attempt(12);
  }

  function runAction(section, action) {
    const button = section.querySelector(`[data-action="${action}"]`);
    if (button) { button.click(); return; }
    withApi(section, (api) => api.run(action));
  }

  function autoplay(frame) {
    if (MANUAL) return;
    const section = frame.closest('section.feat');
    const steps = section ? AUTOPLAY[section.id] : null;
    if (!steps) return;
    let delay = 2000;
    steps.forEach(([action, wait]) => {
      setTimeout(() => runAction(section, action), delay);
      delay += wait;
    });
  }

  const NEW_FILE = '选题清单.csv';

  function dropFile(button) {
    const list = button.closest('.folder-sim').querySelector('[data-folder-files]');
    if (!list) return;
    if ([...list.children].some((item) => item.textContent === NEW_FILE)) return;
    const item = document.createElement('li');
    item.className = 'is-new';
    item.textContent = NEW_FILE;
    list.appendChild(item);
    item.scrollIntoView({ block: 'nearest' });
  }

  document.querySelectorAll('[data-action]').forEach((button) => {
    button.addEventListener('click', () => {
      const action = button.dataset.action;
      if (action === 'drop') dropFile(button);
      withApi(button.closest('.demo'), (api) => api.run(action));
    });
  });

  document.querySelectorAll('[data-view]').forEach((button) => {
    button.addEventListener('click', () => {
      withApi(button.closest('.demo'), (api) => {
        const view = button.dataset.view;
        const attempt = (tries) => {
          if (api.openView(view) || tries <= 0) return;
          setTimeout(() => attempt(tries - 1), 300);
        };
        attempt(40);
      });
    });
  });

  document.querySelectorAll('[data-zoom]').forEach((button) => {
    button.addEventListener('click', () => {
      const frame = button.closest('.demo').querySelector('.demo-frame');
      const zoomed = frame.classList.toggle('is-zoomed');
      button.textContent = zoomed ? '还原' : '放大';
    });
  });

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
