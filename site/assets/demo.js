(() => {
  const $ = (id) => document.getElementById(id);
  const frames = [...document.querySelectorAll('.demo-frame')];

  function load(frame) {
    if (frame.dataset.loaded) return;
    const iframe = frame.querySelector('iframe');
    frame.dataset.loaded = '1';
    iframe.addEventListener('load', () => {
      if (iframe.getAttribute('src') !== 'about:blank') frame.classList.add('ready');
    });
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

  function demoApi(button) {
    const frame = button.closest('.demo').querySelector('.demo-frame');
    load(frame);
    return frame.querySelector('iframe');
  }

  // 前端起得比一次点击慢：动作重试到接口真的在。
  function withApi(button, run) {
    const iframe = demoApi(button);
    const attempt = (tries) => {
      const api = iframe.contentWindow && iframe.contentWindow.__demo;
      if (api) { run(api); return; }
      if (tries > 0) setTimeout(() => attempt(tries - 1), 500);
    };
    attempt(12);
  }

  const NEW_FILE = '选题清单.csv';

  function dropFile(button) {
    const list = button.closest('.folder-sim').querySelector('[data-folder-files]');
    if (!list) return;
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
      withApi(button, (api) => api.run(action));
    });
  });

  document.querySelectorAll('[data-view]').forEach((button) => {
    button.addEventListener('click', () => {
      withApi(button, (api) => {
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
