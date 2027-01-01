'use strict';
const params = new URLSearchParams(location.search);
const initialTheme = params.get('theme');
if (!document.documentElement.dataset.theme && (initialTheme === 'light' || initialTheme === 'dark')) {
  document.documentElement.style.colorScheme = initialTheme;
  document.documentElement.dataset.theme = initialTheme;
}
const error = document.getElementById('error');
const buttons = [...document.querySelectorAll('button')];
function setStatus(msg, isError = false) {
  error.textContent = msg;
  error.classList.toggle('is-error', Boolean(msg && isError));
}
const initialError = params.get('error') || '';
setStatus(initialError, Boolean(initialError));
window.pensieveDesktop.getConfig().then(config => {
  document.getElementById('server').value = config.serverUrl || '';
}).catch(() => { setStatus('无法读取设置，请重新启动应用。', true); });
async function connect(selection) {
  buttons.forEach(button => { button.disabled = true; });
  setStatus('正在打开…', false);
  try {
    const result = await window.pensieveDesktop.connect(selection);
    if (result && result.ok) return;
    setStatus(result?.error || '打开失败，请重试', true);
  } catch { setStatus('打开失败，请重试', true); }
  buttons.forEach(button => { button.disabled = false; });
}
document.getElementById('local').addEventListener('click', () => connect({ mode: 'local' }));
document.getElementById('form').addEventListener('submit', event => {
  event.preventDefault();
  void connect({ mode: 'remote', serverUrl: document.getElementById('server').value });
});
window.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !event.isComposing && !event.defaultPrevented) {
    event.preventDefault();
    if (window.pensieveDesktop && typeof window.pensieveDesktop.closeSetup === 'function') {
      void window.pensieveDesktop.closeSetup();
    } else {
      window.close();
    }
  }
});
