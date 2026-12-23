'use strict';

const fs = require('node:fs');
const path = require('node:path');
const {
  HOT_UPDATE_MANIFEST_NAME,
  CURRENT_SHELL_ABI,
  MAX_MANIFEST_BYTES,
  loadTrustedPublicKeys,
  verifyHotUpdateManifest,
  selectHotUpdateBundle,
} = require('./hot-update');

const DEFAULT_REPO = 'WhinoDo/pensieve';
const DEFAULT_API_URL = `https://api.github.com/repos/${DEFAULT_REPO}/releases/latest`;
const DEFAULT_RELEASE_PAGE = `https://github.com/${DEFAULT_REPO}/releases/latest`;
const UPDATE_MIRROR_CONFIG_NAME = 'update-mirror.json';
const DOWNLOAD_MANIFEST_SCHEMA = 'pensieve-download-manifest/1';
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

function isDisabledMirrorToken(raw) {
  const lower = String(raw || '').trim().toLowerCase();
  return lower === 'none' || lower === 'off' || lower === 'false' || lower === '0' || lower === 'disabled';
}

function normalizeMirrorBaseUrl(raw) {
  const trimmed = String(raw || '').trim();
  if (!trimmed || isDisabledMirrorToken(trimmed)) return '';
  try {
    const url = new URL(trimmed);
    if (url.protocol !== 'https:' || url.username || url.password || url.search || url.hash) return '';
    let pathname = url.pathname.replace(/\/+$/, '');
    if (pathname.endsWith('/latest.json')) {
      pathname = pathname.slice(0, -'/latest.json'.length);
    }
    return `${url.origin}${pathname}`;
  } catch {
    return '';
  }
}

function normalizeHttpsPageUrl(raw) {
  const trimmed = String(raw || '').trim();
  if (!trimmed) return '';
  try {
    const url = new URL(trimmed);
    if (url.protocol !== 'https:' || url.username || url.password) return '';
    return url.href;
  } catch {
    return '';
  }
}

function defaultMirrorConfigPaths() {
  const candidates = [];
  if (typeof process.resourcesPath === 'string' && process.resourcesPath) {
    candidates.push(path.join(process.resourcesPath, UPDATE_MIRROR_CONFIG_NAME));
  }
  return candidates;
}

function loadUpdateMirrorConfig({ env = process.env, configPath, mirrorBaseUrl, mirrorReleasePageUrl } = {}) {
  if (mirrorBaseUrl !== undefined) {
    return {
      mirrorBaseUrl: normalizeMirrorBaseUrl(mirrorBaseUrl),
      releasePageUrl: normalizeHttpsPageUrl(mirrorReleasePageUrl || ''),
    };
  }
  const envMirrorRaw = String(env.PENSIEVE_UPDATE_MIRROR_URL || '').trim();
  const envReleasePage = normalizeHttpsPageUrl(env.PENSIEVE_UPDATE_RELEASE_PAGE_URL || '');
  if (envMirrorRaw) {
    if (isDisabledMirrorToken(envMirrorRaw)) {
      return { mirrorBaseUrl: '', releasePageUrl: '' };
    }
    return {
      mirrorBaseUrl: normalizeMirrorBaseUrl(envMirrorRaw),
      releasePageUrl: envReleasePage,
    };
  }

  const pathsToCheck = configPath === null
    ? []
    : (typeof configPath === 'string' && configPath ? [configPath] : defaultMirrorConfigPaths());
  for (const filePath of pathsToCheck) {
    try {
      if (!fs.existsSync(filePath)) continue;
      const raw = JSON.parse(fs.readFileSync(filePath, 'utf8'));
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) continue;
      const base = normalizeMirrorBaseUrl(raw.mirrorBaseUrl || '');
      const page = envReleasePage || normalizeHttpsPageUrl(raw.releasePageUrl || '');
      if (base) return { mirrorBaseUrl: base, releasePageUrl: page };
    } catch {
      // Malformed or unreadable optional mirror config falls back cleanly to GitHub Releases.
    }
  }
  return { mirrorBaseUrl: '', releasePageUrl: envReleasePage };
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

function isTrustedReleasePageUrl(raw, repo = DEFAULT_REPO, { trustedReleasePageUrl = '' } = {}) {
  try {
    const url = new URL(String(raw || '').trim());
    if (url.protocol !== 'https:' || url.username || url.password) return false;
    if (url.hostname.toLowerCase() === 'github.com') {
      return url.pathname.toLowerCase().startsWith(`/${repo.toLowerCase()}/releases`);
    }
    const cleanTrusted = normalizeHttpsPageUrl(trustedReleasePageUrl);
    if (cleanTrusted) {
      const trustedUrl = new URL(cleanTrusted);
      return url.origin === trustedUrl.origin;
    }
    return false;
  } catch {
    return false;
  }
}

function isTrustedDownloadUrl(raw, repo = DEFAULT_REPO, { mirrorBaseUrl = '' } = {}) {
  try {
    const url = new URL(String(raw || '').trim());
    if (url.protocol !== 'https:' || url.username || url.password) return false;
    const host = url.hostname.toLowerCase();
    if (TRUSTED_ASSET_HOSTS.has(host)) {
      if (host === 'github.com') {
        return url.pathname.toLowerCase().startsWith(`/${repo.toLowerCase()}/releases/download/`);
      }
      return true;
    }
    const cleanMirror = normalizeMirrorBaseUrl(mirrorBaseUrl);
    if (cleanMirror) {
      const mirrorUrl = new URL(cleanMirror);
      if (url.origin !== mirrorUrl.origin) return false;
      const basePath = mirrorUrl.pathname.replace(/\/+$/, '');
      const expectedPrefix = `${basePath}/releases/`;
      if (!url.pathname.startsWith(expectedPrefix) || url.pathname.includes('..')) return false;
      return true;
    }
    return false;
  } catch {
    return false;
  }
}

function selectDownloadAsset(assets, { platform = process.platform, arch = process.arch || 'x64', repo = DEFAULT_REPO, mirrorBaseUrl = '' } = {}) {
  if (!Array.isArray(assets)) return null;
  const valid = assets
    .filter(item => item && typeof item.name === 'string' && typeof item.browser_download_url === 'string')
    .filter(item => isTrustedDownloadUrl(item.browser_download_url, repo, { mirrorBaseUrl }));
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

async function resolveHotUpdateOption(payload, {
  latestVersion,
  currentVersion,
  shellVersion,
  shellAbi = CURRENT_SHELL_ABI,
  effectiveBackendVersion,
  platform,
  arch,
  repo,
  mirrorBaseUrl = '',
  mirrorReleaseBaseUrl = '',
  env,
  trustedPublicKeys,
  publicKeyFile,
  fetchImpl,
  timeoutMs,
}) {
  const isTrusted = url => isTrustedDownloadUrl(url, repo, { mirrorBaseUrl });
  let manifestUrl = '';
  if (Array.isArray(payload.assets)) {
    const manifestAsset = payload.assets.find(
      item => item && item.name === HOT_UPDATE_MANIFEST_NAME &&
        typeof item.browser_download_url === 'string' &&
        isTrusted(item.browser_download_url),
    );
    if (manifestAsset) manifestUrl = manifestAsset.browser_download_url;
  }
  if (!manifestUrl && mirrorReleaseBaseUrl) {
    const candidate = `${mirrorReleaseBaseUrl}/${HOT_UPDATE_MANIFEST_NAME}`;
    if (isTrusted(candidate)) manifestUrl = candidate;
  }
  if (!manifestUrl) {
    return { updateMode: 'installer', hotUpdate: null, hotUpdateFallbackReason: 'no-manifest-asset' };
  }

  const keys = trustedPublicKeys instanceof Map
    ? trustedPublicKeys
    : loadTrustedPublicKeys({ env, ...(publicKeyFile !== undefined ? { publicKeyFile } : {}) });
  if (!keys.size) {
    return { updateMode: 'installer', hotUpdate: null, hotUpdateFallbackReason: 'no-trusted-public-key' };
  }

  try {
    const manifestResp = await fetchImpl(manifestUrl, {
      method: 'GET',
      redirect: 'follow',
      signal: AbortSignal.timeout(timeoutMs),
      headers: {
        accept: 'application/json',
        'user-agent': `Pensieve-Desktop/${currentVersion}`,
      },
    });
    if (!manifestResp.ok) {
      await manifestResp.body?.cancel().catch(() => {});
      return { updateMode: 'installer', hotUpdate: null, hotUpdateFallbackReason: `manifest-http-${manifestResp.status}` };
    }
    const rawManifest = await readBoundedJson(manifestResp, MAX_MANIFEST_BYTES);
    const verified = verifyHotUpdateManifest(rawManifest, keys);
    if (!verified.valid) {
      return { updateMode: 'installer', hotUpdate: null, hotUpdateFallbackReason: verified.reason };
    }
    const effectiveAssets = Array.isArray(payload.assets) ? [...payload.assets] : [];
    if (mirrorReleaseBaseUrl && verified.manifest && verified.manifest.bundles) {
      const existingNames = new Set(effectiveAssets.map(item => item && item.name).filter(Boolean));
      for (const bundle of Object.values(verified.manifest.bundles)) {
        if (!bundle || typeof bundle.assetName !== 'string' || existingNames.has(bundle.assetName)) continue;
        const candidateUrl = `${mirrorReleaseBaseUrl}/${encodeURIComponent(bundle.assetName)}`;
        if (isTrusted(candidateUrl)) {
          effectiveAssets.push({ name: bundle.assetName, browser_download_url: candidateUrl });
          existingNames.add(bundle.assetName);
        }
      }
    }
    const selection = selectHotUpdateBundle(verified.manifest, effectiveAssets, {
      expectedVersion: latestVersion,
      shellVersion: shellVersion || currentVersion,
      shellAbi,
      effectiveVersion: currentVersion,
      effectiveBackendVersion: effectiveBackendVersion || shellVersion || currentVersion,
      platform,
      arch,
      isTrustedUrl: isTrusted,
    });
    if (!selection.eligible) {
      return { updateMode: 'installer', hotUpdate: null, hotUpdateFallbackReason: selection.reason };
    }
    return {
      updateMode: 'hot',
      hotUpdate: {
        manifest: verified.manifest,
        bundle: selection.bundle,
      },
      hotUpdateFallbackReason: null,
    };
  } catch (error) {
    return {
      updateMode: 'installer',
      hotUpdate: null,
      hotUpdateFallbackReason: error && error.message ? error.message : 'manifest-fetch-failed',
    };
  }
}

function selectMirrorPlatformAsset(platforms, { platform, arch, repo, mirrorBaseUrl }) {
  if (!platforms || typeof platforms !== 'object') return null;
  let key = null;
  if (platform === 'darwin') key = arch === 'arm64' ? 'mac-arm64' : 'mac-x64';
  else if (platform === 'win32') key = 'win-x64';
  if (!key) return null;
  const entry = platforms[key];
  if (!entry || typeof entry !== 'object') return null;
  const candidates = [
    { name: entry.filename, url: entry.url },
    { name: entry.filename, url: entry.fallback_url },
    { name: entry.zip_filename, url: entry.zip_url },
    { name: entry.zip_filename, url: entry.zip_fallback_url },
  ];
  for (const item of candidates) {
    if (typeof item.name === 'string' && item.name && typeof item.url === 'string' && isTrustedDownloadUrl(item.url, repo, { mirrorBaseUrl })) {
      return { name: item.name, url: item.url };
    }
  }
  return null;
}

async function checkMirrorUpdates({
  mirrorBaseUrl,
  mirrorReleasePageUrl = '',
  current,
  shellVersion,
  shellAbi,
  effectiveBackendVersion,
  platform,
  arch,
  repo,
  env,
  trustedPublicKeys,
  publicKeyFile,
  fetchImpl,
  timeoutMs,
}) {
  const manifestUrl = `${mirrorBaseUrl}/latest.json`;
  const response = await fetchImpl(manifestUrl, {
    method: 'GET',
    redirect: 'follow',
    signal: AbortSignal.timeout(timeoutMs),
    headers: {
      accept: 'application/json',
      'user-agent': `Pensieve-Desktop/${current.normalized}`,
    },
  });
  if (!response.ok) {
    await response.body?.cancel().catch(() => {});
    throw new Error(`镜像更新服务器返回 HTTP ${response.status}`);
  }
  const manifest = await readBoundedJson(response);
  if (!manifest || typeof manifest !== 'object' || manifest.schema !== DOWNLOAD_MANIFEST_SCHEMA) {
    throw new Error('镜像更新清单格式无效');
  }
  const tagName = String(manifest.tag || (manifest.version ? `v${manifest.version}` : '')).trim();
  const latest = parseSemver(manifest.version || tagName);
  if (!latest) throw new Error('镜像发布版本号格式无效');

  const resolvedTag = tagName || `v${latest.normalized}`;
  const trustedPage = normalizeHttpsPageUrl(mirrorReleasePageUrl);
  const releaseUrl = isTrustedReleasePageUrl(manifest.release_page_url, repo, { trustedReleasePageUrl: trustedPage })
    ? manifest.release_page_url
    : (trustedPage || DEFAULT_RELEASE_PAGE);

  const cmp = compareVersions(latest.normalized, current.normalized);
  if (cmp === null || cmp <= 0) {
    return {
      status: 'up-to-date',
      currentVersion: current.normalized,
      latestVersion: latest.normalized,
      tagName: resolvedTag,
      releaseUrl,
      source: 'mirror',
    };
  }

  const asset = selectMirrorPlatformAsset(manifest.platforms, { platform, arch, repo, mirrorBaseUrl });
  const mirrorReleaseBaseUrl = `${mirrorBaseUrl}/releases/${encodeURIComponent(resolvedTag)}`;
  const hotOption = await resolveHotUpdateOption(
    { assets: [] },
    {
      latestVersion: latest.normalized,
      currentVersion: current.normalized,
      shellVersion: shellVersion ? (parseSemver(shellVersion)?.normalized || current.normalized) : current.normalized,
      shellAbi,
      effectiveBackendVersion: effectiveBackendVersion ? (parseSemver(effectiveBackendVersion)?.normalized || current.normalized) : undefined,
      platform,
      arch,
      repo,
      mirrorBaseUrl,
      mirrorReleaseBaseUrl,
      env,
      trustedPublicKeys,
      publicKeyFile,
      fetchImpl,
      timeoutMs,
    },
  );

  return {
    status: 'available',
    currentVersion: current.normalized,
    latestVersion: latest.normalized,
    tagName: resolvedTag,
    releaseUrl,
    downloadUrl: asset ? asset.url : null,
    assetName: asset ? asset.name : null,
    notes: summarizeReleaseNotes(manifest.notes || ''),
    updateMode: hotOption.updateMode,
    hotUpdate: hotOption.hotUpdate,
    hotUpdateFallbackReason: hotOption.hotUpdateFallbackReason,
    source: 'mirror',
  };
}

async function checkForUpdates({
  currentVersion,
  shellVersion,
  shellAbi = CURRENT_SHELL_ABI,
  effectiveBackendVersion,
  platform = process.platform,
  arch = process.arch || 'x64',
  env = process.env,
  trustedPublicKeys,
  publicKeyFile,
  fetchImpl = globalThis.fetch,
  apiUrl = DEFAULT_API_URL,
  repo = DEFAULT_REPO,
  mirrorBaseUrl,
  mirrorReleasePageUrl,
  mirrorConfigPath,
  timeoutMs = DEFAULT_TIMEOUT_MS,
} = {}) {
  const current = parseSemver(currentVersion);
  if (!current) throw new Error('无法解析当前应用版本号');
  const mirrorConfig = loadUpdateMirrorConfig({ env, configPath: mirrorConfigPath, mirrorBaseUrl, mirrorReleasePageUrl });
  const fallbackReleasePage = mirrorConfig.releasePageUrl || DEFAULT_RELEASE_PAGE;
  if (isOfflineEnv(env)) {
    return { status: 'offline', currentVersion: current.normalized, releaseUrl: fallbackReleasePage };
  }
  if (typeof fetchImpl !== 'function') throw new Error('当前环境不支持网络请求');

  let mirrorError = null;
  if (mirrorConfig.mirrorBaseUrl) {
    try {
      return await checkMirrorUpdates({
        mirrorBaseUrl: mirrorConfig.mirrorBaseUrl,
        mirrorReleasePageUrl: mirrorConfig.releasePageUrl,
        current,
        shellVersion,
        shellAbi,
        effectiveBackendVersion,
        platform,
        arch,
        repo,
        env,
        trustedPublicKeys,
        publicKeyFile,
        fetchImpl,
        timeoutMs,
      });
    } catch (error) {
      mirrorError = error;
    }
  }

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
      if (mirrorError) throw mirrorError;
      return { status: 'up-to-date', currentVersion: current.normalized, latestVersion: current.normalized, tagName: `v${current.normalized}`, releaseUrl: fallbackReleasePage };
    }
    throw new Error(`更新服务器返回 HTTP ${response.status}`);
  }

  const payload = await readBoundedJson(response);
  if (!payload || typeof payload !== 'object' || payload.draft === true || payload.prerelease === true) {
    return { status: 'up-to-date', currentVersion: current.normalized, latestVersion: current.normalized, tagName: `v${current.normalized}`, releaseUrl: fallbackReleasePage };
  }

  const tagName = String(payload.tag_name || '').trim();
  const latest = parseSemver(tagName);
  if (!latest) throw new Error('发布版本号格式无效');

  const releaseUrl = isTrustedReleasePageUrl(payload.html_url, repo, { trustedReleasePageUrl: mirrorConfig.releasePageUrl })
    ? payload.html_url
    : fallbackReleasePage;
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
  const hotOption = await resolveHotUpdateOption(payload, {
    latestVersion: latest.normalized,
    currentVersion: current.normalized,
    shellVersion: shellVersion ? (parseSemver(shellVersion)?.normalized || current.normalized) : current.normalized,
    shellAbi,
    effectiveBackendVersion: effectiveBackendVersion ? (parseSemver(effectiveBackendVersion)?.normalized || current.normalized) : undefined,
    platform,
    arch,
    repo,
    env,
    trustedPublicKeys,
    publicKeyFile,
    fetchImpl,
    timeoutMs,
  });

  return {
    status: 'available',
    currentVersion: current.normalized,
    latestVersion: latest.normalized,
    tagName: tagName || `v${latest.normalized}`,
    releaseUrl,
    downloadUrl: asset ? asset.url : null,
    assetName: asset ? asset.name : null,
    notes: summarizeReleaseNotes(payload.body),
    updateMode: hotOption.updateMode,
    hotUpdate: hotOption.hotUpdate,
    hotUpdateFallbackReason: hotOption.hotUpdateFallbackReason,
  };
}

module.exports = {
  DEFAULT_REPO,
  DEFAULT_API_URL,
  DEFAULT_RELEASE_PAGE,
  UPDATE_MIRROR_CONFIG_NAME,
  DOWNLOAD_MANIFEST_SCHEMA,
  isOfflineEnv,
  normalizeMirrorBaseUrl,
  normalizeHttpsPageUrl,
  loadUpdateMirrorConfig,
  parseSemver,
  compareVersions,
  isTrustedReleasePageUrl,
  isTrustedDownloadUrl,
  selectDownloadAsset,
  summarizeReleaseNotes,
  checkForUpdates,
};
