'use strict';

function normalizeServerUrl(raw) {
  let value = typeof raw === 'string' ? raw.trim() : '';
  if (!value) throw new Error('请填写服务器地址');
  if (!/^https?:\/\//i.test(value)) {
    if (value.includes('://') || /^(file|data|javascript|mailto):/i.test(value)) throw new Error('仅支持 HTTP 或 HTTPS 服务器地址');
    value = `https://${value}`;
  }
  let url;
  try { url = new URL(value); } catch { throw new Error('服务器地址格式不正确'); }
  if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password || url.search || url.hash) {
    throw new Error('服务器地址不能包含账号、密码、查询参数或锚点');
  }
  url.pathname = `${url.pathname.replace(/\/+$/, '')}/`;
  return url.href;
}

function isLocalURL(raw) {
  try {
    const url = new URL(raw);
    return url.protocol === 'pensieve:' && url.hostname === 'app' && !url.port && !url.username && !url.password;
  } catch { return false; }
}

function sameAppURL(raw, base) {
  if (isLocalURL(base)) return isLocalURL(raw);
  try {
    const url = new URL(raw);
    return ['https:', 'http:'].includes(url.protocol) && !url.username && !url.password && url.origin === new URL(base).origin;
  } catch { return false; }
}

module.exports = { normalizeServerUrl, isLocalURL, sameAppURL };
