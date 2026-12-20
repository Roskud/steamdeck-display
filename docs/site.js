document.documentElement.classList.add('js');
const demo = document.querySelector('.demo');
const nav = document.querySelector('#nav');
const menu = document.querySelector('.menu');

function showMenu(open) {
  nav.classList.toggle('open', open);
  menu.setAttribute('aria-expanded', String(open));
  menu.setAttribute('aria-label', open ? 'Закрыть меню' : 'Открыть меню');
}
menu.addEventListener('click', () => showMenu(!nav.classList.contains('open')));
document.addEventListener('click', e => {
  if (!menu.contains(e.target) && !nav.contains(e.target)) showMenu(false);
});
nav.addEventListener('click', e => {
  const link = e.target.closest('a[href^="#"]');
  if (!link || !nav.classList.contains('open')) return;
  const destination = document.getElementById(link.hash.slice(1));
  if (destination) {
    destination.setAttribute('tabindex', '-1');
    destination.focus({preventScroll: true});
  }
  showMenu(false);
});
matchMedia('(max-width: 760px)').addEventListener('change', () => showMenu(false));
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && nav.classList.contains('open')) {
    showMenu(false);
    menu.focus();
  }
});

function choice(key, change) {
  const options = document.querySelectorAll('[data-' + key + ']');
  options.forEach(button => button.addEventListener('click', () => {
    if (button.getAttribute('aria-pressed') === 'true') return;
    options.forEach(item => item.setAttribute('aria-pressed', String(item === button)));
    change(button.dataset[key]);
  }));
}
choice('mode', mode => {
  const mirror = mode === 'mirror';
  demo.classList.toggle('mirror', mirror);
  document.querySelector('#demo-text').textContent = mirror
    ? 'В режиме дублирования оба экрана показывают рабочий стол Windows.'
    : 'В режиме расширения на Deck открыто отдельное окно с музыкой.';
});
choice('link', method => {
  document.querySelectorAll('[data-view]').forEach(node => {
    node.hidden = node.dataset.view !== method;
  });
});

const motion = matchMedia('(hover: hover) and (prefers-reduced-motion: no-preference)');
const art = document.querySelector('.art');
demo.addEventListener('pointermove', e => {
  if (!motion.matches) return;
  const box = demo.getBoundingClientRect();
  art.style.setProperty('--ry', ((e.clientX - box.left) / box.width - 0.5) * 9 + 'deg');
  art.style.setProperty('--rx', (0.5 - (e.clientY - box.top) / box.height) * 7 + 'deg');
});
function resetTilt() {
  art.style.removeProperty('--ry');
  art.style.removeProperty('--rx');
}
demo.addEventListener('pointerleave', resetTilt);
motion.addEventListener('change', resetTilt);

// Downloads always point to GitHub's latest stable release, even if the API is offline.
async function releaseLabel() {
  const version = document.querySelector('#version');
  const valid = tag => /^v\d+\.\d+\.\d+$/.test(tag);
  try {
    const cached = JSON.parse(sessionStorage.getItem('dd-version'));
    if (cached && valid(cached.tag) && Date.now() - cached.at < 900000) {
      version.textContent = cached.tag;
      return;
    }
  } catch {}
  try {
    const res = await fetch('https://api.github.com/repos/Roskud/steamdeck-display/releases/latest',
                            {credentials: 'omit', referrerPolicy: 'no-referrer',
                             signal: AbortSignal.timeout ? AbortSignal.timeout(4500) : undefined});
    if (!res.ok) return;
    const {tag_name: tag} = await res.json();
    if (valid(tag)) {
      version.textContent = tag;
      sessionStorage.setItem('dd-version', JSON.stringify({tag, at: Date.now()}));
    }
  } catch {}
}
releaseLabel();