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

  // 演示页是九份真实前端，滚动到附近才加载、离远了就释放，避免一次开九份。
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

  document.querySelectorAll('[data-action]').forEach((button) => {
    button.addEventListener('click', () => {
      const frame = button.closest('.demo').querySelector('.demo-frame');
      const iframe = frame.querySelector('iframe');
      load(frame);
      const action = button.dataset.action;
      const attempt = (tries) => {
        const api = iframe.contentWindow && iframe.contentWindow.__demo;
        if (api) {
          if (!action.startsWith('send:')) { api.run(action); return; }
          if (api.send(action.slice(5))) return;
        }
        if (tries > 0) setTimeout(() => attempt(tries - 1), 500);
      };
      attempt(12);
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
