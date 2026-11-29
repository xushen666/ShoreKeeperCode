const root = document.documentElement;
const themeButton = document.querySelector('#theme-toggle');
const themeColor = document.querySelector('meta[name="theme-color"]');
const systemTheme = window.matchMedia('(prefers-color-scheme: dark)');

function setTheme(theme) {
  root.dataset.theme = theme;
  themeColor.content = getComputedStyle(root).getPropertyValue('--paper').trim();
  themeButton.setAttribute('aria-pressed', String(theme === 'dark'));
  themeButton.title = theme === 'dark' ? '切换到浅色模式' : '切换到深色模式';
}

setTheme(root.dataset.themePreference ?? (systemTheme.matches ? 'dark' : 'light'));

themeButton.addEventListener('click', () => {
  const theme = root.dataset.theme === 'dark' ? 'light' : 'dark';
  window.localStorage.setItem('shorekeeper-site-theme', theme);
  root.dataset.themePreference = theme;
  setTheme(theme);
});

systemTheme.addEventListener('change', (event) => {
  if (!root.dataset.themePreference) setTheme(event.matches ? 'dark' : 'light');
});

const nav = document.querySelector('#site-nav');
const menuButton = document.querySelector('#menu-button');
const mobileLayout = window.matchMedia('(max-width: 700px)');

function setMenuOpen(open) {
  nav.toggleAttribute('data-open', open);
  menuButton.setAttribute('aria-expanded', String(open));
}

menuButton.addEventListener('click', () => {
  const open = !nav.hasAttribute('data-open');
  setMenuOpen(open);
  if (open) nav.querySelector('a').focus();
});

document.addEventListener('focusin', (event) => {
  if (nav.hasAttribute('data-open') && event.target !== menuButton && !nav.contains(event.target)) {
    setMenuOpen(false);
  }
});

document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && nav.hasAttribute('data-open')) {
    setMenuOpen(false);
    menuButton.focus();
  }
});

nav.addEventListener('click', (event) => {
  if (event.target.closest('a')) setMenuOpen(false);
});

mobileLayout.addEventListener('change', (event) => {
  if (!event.matches) setMenuOpen(false);
});

const motionButton = document.querySelector('#motion-button');

if (motionButton) {
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  const motionImages = Array.from(document.querySelectorAll('[data-motion-src]'), (image) => ({
    image,
    still: image.getAttribute('src'),
    animation: image.dataset.motionSrc,
  }));
  let playing;

  function setMotion(isPlaying) {
    playing = isPlaying;
    motionButton.textContent = isPlaying ? '暂停动图' : '播放动图';

    for (const { image, still, animation } of motionImages) {
      const source = isPlaying ? animation : still;
      if (image.getAttribute('src') !== source) image.src = source;
    }
  }

  setMotion(!reducedMotion.matches);
  motionButton.addEventListener('click', () => setMotion(!playing));
  reducedMotion.addEventListener('change', (event) => setMotion(!event.matches));
}

for (const copyButton of document.querySelectorAll('[data-copy]')) {
  const command = document.getElementById(copyButton.dataset.copy);
  const status = copyButton.parentElement.querySelector('[data-copy-status]');

  copyButton.addEventListener('click', async () => {
    const text = command.textContent.trim();
    status.textContent = '';

    try {
      await navigator.clipboard.writeText(text);
    } catch {
      status.textContent = '复制失败，请选中命令后复制。';
      return;
    }

    status.textContent = '已复制';
  });
}
