'use strict';
const error = document.getElementById('error');
const buttons = [...document.querySelectorAll('button')];
error.textContent = new URLSearchParams(location.search).get('error') || '';
window.pensieveDesktop.getConfig().then(config => {
  document.getElementById('server').value = config.serverUrl || '';
}).catch(() => { error.textContent = '无法读取设置，请重新启动应用。'; });
async function connect(selection) {
  buttons.forEach(button => { button.disabled = true; });
  error.textContent = '正在打开…';
  try {
    const result = await window.pensieveDesktop.connect(selection);
    if (result && result.ok) return;
    error.textContent = result?.error || '打开失败，请重试';
  } catch { error.textContent = '打开失败，请重试'; }
  buttons.forEach(button => { button.disabled = false; });
}
document.getElementById('local').addEventListener('click', () => connect({ mode: 'local' }));
document.getElementById('form').addEventListener('submit', event => {
  event.preventDefault();
  void connect({ mode: 'remote', serverUrl: document.getElementById('server').value });
});
