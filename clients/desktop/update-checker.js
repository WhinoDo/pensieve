'use strict';

const DEFAULT_REPO = 'WhinoDo/pensieve';
const DEFAULT_API_URL = `https://api.github.com/repos/${DEFAULT_REPO}/releases/latest`;
const DEFAULT_RELEASE_PAGE = `https://github.com/${DEFAULT_REPO}/releases/latest`;
const MAX_RELEASE_JSON_BYTES = 512 * 1024;
const DEFAULT_TIMEOUT_MS = 8000;

const TRUSTED_ASSET_HOSTS = new Set([
  'github.com',
  'objects.githubusercontent.com',
  'release-assets.githubusercontent.com',
]);

function isOfflineEnv(env = process.env) {
  const raw = String(env.PENSIEVE_OFFLINE || '').trim().toLowerCase();
  return raw === '1' || raw === 'true' || raw === 'yes' || raw === 'on';
}

function parseSemver(raw) {
  const cleaned = String(raw || '').trim().replace(/^v/i, '');
  const match = cleaned.match(/^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/);
  if (!match) return null;
  return {
    major: Number(match[1]),
    minor: Number(match[2]),
    patch: Number(match[3]),
    prerelease: match[4] || '',
    normalized: `${Number(match[1])}.${Number(match[2])}.${Number(match[3])}${match[4] ? `-${match[4]}` : ''}`,
  };
}

function compareVersions(a, b) {
  const pa = parseSemver(a);
  const pb = parseSemver(b);
  if (!pa || !pb) return null;
  for (const field of ['major', 'minor', 'patch']) {
    if (pa[field] !== pb[field]) return pa[field] > pb[field] ? 1 : -1;
  }
  if (pa.prerelease === pb.prerelease) return 0;
  if (!pa.prerelease) return 1;
  if (!pb.prerelease) return -1;
  return pa.prerelease > pb.prerelease ? 1 : -1;
}

function isTrustedReleasePageUrl(raw, repo = DEFAULT_REPO) {
  try {
    const url = new URL(String(raw || '').trim());
    if (url.protocol !== 'https:' || url.username || url.password) return false;
    if (url.hostname.toLowerCase() !== 'github.com') return false;
    return url.pathname.toLowerCase().startsWith(`/${repo.toLowerCase()}/releases`);
  } catch {
    return false;
  }
}

function isTrustedDownloadUrl(raw, repo = DEFAULT_REPO) {
  try {
    const url = new URL(String(raw || '').trim());
    if (url.protocol !== 'https:' || url.username || url.password) return false;
    const host = url.hostname.toLowerCase();
    if (!TRUSTED_ASSET_HOSTS.has(host)) return false;
    if (host === 'github.com') {
      return url.pathname.toLowerCase().startsWith(`/${repo.toLowerCase()}/releases/download/`);
    }
    return true;
  } catch {
    return false;
  }
}

function selectDownloadAsset(assets, { platform = process.platform, arch = process.arch || 'x64', repo = DEFAULT_REPO } = {}) {
  if (!Array.isArray(assets)) return null;
  const valid = assets
    .filter(item => item && typeof item.name === 'string' && typeof item.browser_download_url === 'string')
    .filter(item => isTrustedDownloadUrl(item.browser_download_url, repo));
  if (!valid.length) return null;

  const lowerName = item => item.name.toLowerCase();
  const findFirst = predicates => {
    for (const test of predicates) {
      const hit = valid.find(item => test(lowerName(item)));
      if (hit) return { name: hit.name, url: hit.browser_download_url };
    }
    return null;
  };

  if (platform === 'darwin') {
    const targetArch = arch === 'arm64' ? 'arm64' : 'x64';
    return findFirst([
      name => name.endsWith('.dmg') && name.includes(targetArch),
      name => name.endsWith('.zip') && name.includes(targetArch),
    ]);
  }
  if (platform === 'win32') {
    const targetArch = arch === 'arm64' ? 'arm64' : 'x64';
    return findFirst([
      name => name.endsWith('.exe') && name.includes(targetArch),
      name => name.endsWith('.exe') && name.includes('x64'),
      name => name.endsWith('.exe'),
    ]);
  }
  return null;
}

function summarizeReleaseNotes(raw, maxChars = 420) {
  const cleaned = String(raw || '')
    .replace(/\r\n?/g, '\n')
    .replace(/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]/g, '')
    .trim();
  if (!cleaned) return '';
  if (cleaned.length <= maxChars) return cleaned;
  return `${cleaned.slice(0, maxChars - 1).trimEnd()}…`;
}

async function readBoundedJson(response, maxBytes = MAX_RELEASE_JSON_BYTES) {
  const reader = response.body?.getReader();
  try {
    if (!reader) {
      const text = await response.text();
      if (Buffer.byteLength(text, 'utf8') > maxBytes) throw new Error('更新元数据过大');
      return JSON.parse(text);
    }
    const chunks = [];
    let size = 0;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.length;
      if (size > maxBytes) throw new Error('更新元数据过大');
      chunks.push(Buffer.from(value));
    }
    return JSON.parse(Buffer.concat(chunks).toString('utf8'));
  } finally {
    await reader?.cancel().catch(() => {});
  }
}

async function checkForUpdates({
  currentVersion,
  platform = process.platform,
  arch = process.arch || 'x64',
  env = process.env,
  fetchImpl = globalThis.fetch,
  apiUrl = DEFAULT_API_URL,
  repo = DEFAULT_REPO,
  timeoutMs = DEFAULT_TIMEOUT_MS,
} = {}) {
  const current = parseSemver(currentVersion);
  if (!current) throw new Error('无法解析当前应用版本号');
  if (isOfflineEnv(env)) {
    return { status: 'offline', currentVersion: current.normalized, releaseUrl: DEFAULT_RELEASE_PAGE };
  }
  if (typeof fetchImpl !== 'function') throw new Error('当前环境不支持网络请求');

  const response = await fetchImpl(apiUrl, {
    method: 'GET',
    redirect: 'follow',
    signal: AbortSignal.timeout(timeoutMs),
    headers: {
      accept: 'application/vnd.github+json',
      'user-agent': `Pensieve-Desktop/${current.normalized}`,
    },
  });
  if (!response.ok) {
    await response.body?.cancel().catch(() => {});
    if (response.status === 404) {
      return { status: 'up-to-date', currentVersion: current.normalized, latestVersion: current.normalized, tagName: `v${current.normalized}`, releaseUrl: DEFAULT_RELEASE_PAGE };
    }
    throw new Error(`更新服务器返回 HTTP ${response.status}`);
  }

  const payload = await readBoundedJson(response);
  if (!payload || typeof payload !== 'object' || payload.draft === true || payload.prerelease === true) {
    return { status: 'up-to-date', currentVersion: current.normalized, latestVersion: current.normalized, tagName: `v${current.normalized}`, releaseUrl: DEFAULT_RELEASE_PAGE };
  }

  const tagName = String(payload.tag_name || '').trim();
  const latest = parseSemver(tagName);
  if (!latest) throw new Error('发布版本号格式无效');

  const releaseUrl = isTrustedReleasePageUrl(payload.html_url, repo) ? payload.html_url : DEFAULT_RELEASE_PAGE;
  const cmp = compareVersions(latest.normalized, current.normalized);
  if (cmp === null || cmp <= 0) {
    return {
      status: 'up-to-date',
      currentVersion: current.normalized,
      latestVersion: latest.normalized,
      tagName: tagName || `v${latest.normalized}`,
      releaseUrl,
    };
  }

  const asset = selectDownloadAsset(payload.assets, { platform, arch, repo });
  return {
    status: 'available',
    currentVersion: current.normalized,
    latestVersion: latest.normalized,
    tagName: tagName || `v${latest.normalized}`,
    releaseUrl,
    downloadUrl: asset ? asset.url : null,
    assetName: asset ? asset.name : null,
    notes: summarizeReleaseNotes(payload.body),
  };
}

module.exports = {
  DEFAULT_REPO,
  DEFAULT_API_URL,
  DEFAULT_RELEASE_PAGE,
  isOfflineEnv,
  parseSemver,
  compareVersions,
  isTrustedReleasePageUrl,
  isTrustedDownloadUrl,
  selectDownloadAsset,
  summarizeReleaseNotes,
  checkForUpdates,
};
