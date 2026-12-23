'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const {
  DEFAULT_RELEASE_PAGE,
  loadUpdateMirrorConfig,
  compareVersions,
  isTrustedReleasePageUrl,
  isTrustedDownloadUrl,
  selectDownloadAsset,
  checkForUpdates,
} = require('../update-checker');
const {
  HOT_UPDATE_MANIFEST_NAME,
  generateHotUpdateKeyPair,
  signHotUpdateManifest,
  loadTrustedPublicKeys,
} = require('../hot-update');

test('compareVersions handles semver ordering and prereleases accurately', () => {
  assert.equal(compareVersions('v0.2.0', '0.1.0'), 1);
  assert.equal(compareVersions('0.2.0', 'v0.2.0'), 0);
  assert.equal(compareVersions('0.1.9', '0.2.0'), -1);
  assert.equal(compareVersions('0.2.0', '0.2.0-rc.1'), 1);
  assert.equal(compareVersions('0.2.0-rc.1', '0.2.0'), -1);
  assert.equal(compareVersions('not-a-version', '0.2.0'), null);
});

test('selectDownloadAsset matches macOS arm64/x64 and Windows x64 while rejecting untrusted hosts', () => {
  const assets = [
    { name: 'Pensieve-0.2.0-arm64.dmg', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.0/Pensieve-0.2.0-arm64.dmg' },
    { name: 'Pensieve-0.2.0-arm64.zip', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.0/Pensieve-0.2.0-arm64.zip' },
    { name: 'Pensieve-0.2.0-x64.dmg', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.0/Pensieve-0.2.0-x64.dmg' },
    { name: 'Pensieve-Setup-0.2.0-x64.exe', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.0/Pensieve-Setup-0.2.0-x64.exe' },
    { name: 'Pensieve-0.2.0-arm64.dmg', browser_download_url: 'https://evil.example/Pensieve-0.2.0-arm64.dmg' },
  ];

  assert.equal(selectDownloadAsset(assets, { platform: 'darwin', arch: 'arm64' })?.name, 'Pensieve-0.2.0-arm64.dmg');
  assert.equal(selectDownloadAsset(assets, { platform: 'darwin', arch: 'x64' })?.name, 'Pensieve-0.2.0-x64.dmg');
  assert.equal(selectDownloadAsset(assets, { platform: 'win32', arch: 'x64' })?.name, 'Pensieve-Setup-0.2.0-x64.exe');
  assert.equal(selectDownloadAsset([assets[4]], { platform: 'darwin', arch: 'arm64' }), null);

  assert.equal(isTrustedReleasePageUrl('https://github.com/WhinoDo/pensieve/releases/tag/v0.2.0'), true);
  assert.equal(isTrustedReleasePageUrl('https://github.com/other/repo/releases/tag/v0.2.0'), false);
  assert.equal(isTrustedDownloadUrl('http://github.com/WhinoDo/pensieve/releases/download/v0.2.0/a.dmg'), false);
  assert.equal(isTrustedDownloadUrl('https://objects.githubusercontent.com/github-production-release-asset/123'), true);
});

test('checkForUpdates short-circuits with zero network calls when PENSIEVE_OFFLINE=1', async () => {
  let called = 0;
  const result = await checkForUpdates({
    currentVersion: '0.1.0',
    platform: 'darwin',
    arch: 'arm64',
    env: { PENSIEVE_OFFLINE: '1' },
    fetchImpl: async () => {
      called++;
      throw new Error('offline mode must not make network calls');
    },
  });
  assert.equal(called, 0);
  assert.equal(result.status, 'offline');
});

test('checkForUpdates detects newer release, picks architecture asset, and ignores untrusted html_url', async () => {
  const fakePayload = {
    tag_name: 'v0.2.0',
    html_url: 'https://phishing.example/release',
    body: '## Highlights\n- Cloud API out-of-the-box\n- Node divergence fixes',
    draft: false,
    prerelease: false,
    assets: [
      { name: 'Pensieve-0.2.0-arm64.dmg', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.0/Pensieve-0.2.0-arm64.dmg' },
      { name: 'Pensieve-Setup-0.2.0-x64.exe', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.0/Pensieve-Setup-0.2.0-x64.exe' },
    ],
  };
  const fakeFetch = async () => new Response(JSON.stringify(fakePayload), { status: 200, headers: { 'content-type': 'application/json' } });

  const available = await checkForUpdates({
    currentVersion: '0.1.0',
    platform: 'darwin',
    arch: 'arm64',
    env: {},
    fetchImpl: fakeFetch,
  });
  assert.equal(available.status, 'available');
  assert.equal(available.latestVersion, '0.2.0');
  assert.equal(available.assetName, 'Pensieve-0.2.0-arm64.dmg');
  assert.equal(available.releaseUrl, DEFAULT_RELEASE_PAGE);
  assert.match(available.notes, /Cloud API out-of-the-box/);

  const upToDate = await checkForUpdates({
    currentVersion: '0.2.0',
    platform: 'win32',
    arch: 'x64',
    env: {},
    fetchImpl: fakeFetch,
  });
  assert.equal(upToDate.status, 'up-to-date');
});

test('loadUpdateMirrorConfig reads update-mirror.json, honors env override and rejects non-https URLs', () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'pensieve-mirror-cfg-'));
  const cfgPath = path.join(dir, 'update-mirror.json');
  try {
    fs.writeFileSync(cfgPath, JSON.stringify({
      mirrorBaseUrl: 'https://downloads.example.test/latest.json',
      releasePageUrl: 'https://site.example.test/pensieve.html',
    }));
    const fromFile = loadUpdateMirrorConfig({ env: {}, configPath: cfgPath });
    assert.equal(fromFile.mirrorBaseUrl, 'https://downloads.example.test');
    assert.equal(fromFile.releasePageUrl, 'https://site.example.test/pensieve.html');

    const disabled = loadUpdateMirrorConfig({ env: { PENSIEVE_UPDATE_MIRROR_URL: 'off' }, configPath: cfgPath });
    assert.equal(disabled.mirrorBaseUrl, '');

    const badHttp = loadUpdateMirrorConfig({ env: { PENSIEVE_UPDATE_MIRROR_URL: 'http://insecure.example.test' }, configPath: cfgPath });
    assert.equal(badHttp.mirrorBaseUrl, '');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('checkForUpdates resolves installer and Ed25519 hot-update bundles from public mirror manifest', async () => {
  const mirror = 'https://downloads.example.test';
  const releasePage = 'https://site.example.test/pensieve.html';
  const manifestPayload = {
    schema: 'pensieve-download-manifest/1',
    product: 'Pensieve',
    version: '0.2.7',
    tag: 'v0.2.7',
    published_at: '2026-12-24T00:00:00Z',
    mirror_active: true,
    platforms: {
      'mac-arm64': {
        filename: 'Pensieve-0.2.7-arm64.dmg',
        size_bytes: 180000000,
        sha256: 'a'.repeat(64),
        url: `${mirror}/releases/v0.2.7/Pensieve-0.2.7-arm64.dmg`,
      },
      'mac-x64': {
        filename: 'Pensieve-0.2.7-x64.dmg',
        size_bytes: 185000000,
        sha256: 'b'.repeat(64),
        url: `${mirror}/releases/v0.2.7/Pensieve-0.2.7-x64.dmg`,
      },
      'win-x64': {
        filename: 'Pensieve-Setup-0.2.7-x64.exe',
        size_bytes: 155000000,
        sha256: 'c'.repeat(64),
        url: `${mirror}/releases/v0.2.7/Pensieve-Setup-0.2.7-x64.exe`,
      },
    },
  };

  // Case 1: Mirror serves latest.json only (no hot-update manifest yet -> installer fallback)
  const installerFetch = async (url) => {
    if (url === `${mirror}/latest.json`) {
      return new Response(JSON.stringify(manifestPayload), { status: 200, headers: { 'content-type': 'application/json' } });
    }
    if (url === `${mirror}/releases/v0.2.7/${HOT_UPDATE_MANIFEST_NAME}`) {
      return new Response('Not Found', { status: 404 });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };
  const installerRes = await checkForUpdates({
    currentVersion: '0.2.6',
    shellVersion: '0.2.6',
    platform: 'darwin',
    arch: 'arm64',
    env: {},
    mirrorBaseUrl: mirror,
    mirrorReleasePageUrl: releasePage,
    fetchImpl: installerFetch,
  });
  assert.equal(installerRes.status, 'available');
  assert.equal(installerRes.source, 'mirror');
  assert.equal(installerRes.updateMode, 'installer');
  assert.equal(installerRes.assetName, 'Pensieve-0.2.7-arm64.dmg');
  assert.equal(installerRes.downloadUrl, `${mirror}/releases/v0.2.7/Pensieve-0.2.7-arm64.dmg`);
  assert.equal(installerRes.releaseUrl, releasePage);

  // Case 2: Mirror also serves Ed25519-signed hot-update manifest + archive -> hot update enabled
  const kp = generateHotUpdateKeyPair();
  const keys = loadTrustedPublicKeys({
    env: {
      PENSIEVE_HOT_UPDATE_PUBLIC_KEY: kp.publicKeyPem,
      PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY: '1',
    },
  });
  const signedHotManifest = signHotUpdateManifest({
    schema: 'pensieve-hot-update/1',
    version: '0.2.7',
    tagName: 'v0.2.7',
    shellAbi: 1,
    minShellVersion: '0.2.6',
    publishedAt: '2026-12-24T00:00:00Z',
    bundles: {
      universal: {
        assetName: 'Pensieve-HotUpdate-0.2.7-universal.tar.gz',
        sha256: 'd'.repeat(64),
        size: 1024 * 512,
        components: ['frontend', 'agent-runtime', 'seed'],
        minBackendVersion: '0.2.6',
      },
    },
  }, kp.privateKeyPem);

  const hotFetch = async (url) => {
    if (url === `${mirror}/latest.json`) {
      return new Response(JSON.stringify(manifestPayload), { status: 200, headers: { 'content-type': 'application/json' } });
    }
    if (url === `${mirror}/releases/v0.2.7/${HOT_UPDATE_MANIFEST_NAME}`) {
      return new Response(JSON.stringify(signedHotManifest), { status: 200, headers: { 'content-type': 'application/json' } });
    }
    throw new Error(`Unexpected URL: ${url}`);
  };
  const hotRes = await checkForUpdates({
    currentVersion: '0.2.6',
    shellVersion: '0.2.6',
    platform: 'darwin',
    arch: 'arm64',
    env: {},
    mirrorBaseUrl: mirror,
    mirrorReleasePageUrl: releasePage,
    trustedPublicKeys: keys,
    fetchImpl: hotFetch,
  });
  assert.equal(hotRes.status, 'available');
  assert.equal(hotRes.updateMode, 'hot');
  assert.equal(hotRes.hotUpdate.bundle.assetName, 'Pensieve-HotUpdate-0.2.7-universal.tar.gz');
  assert.equal(hotRes.hotUpdate.bundle.downloadUrl, `${mirror}/releases/v0.2.7/Pensieve-HotUpdate-0.2.7-universal.tar.gz`);

  // Case 3: Mirror rejects untrusted external host injected into manifest
  const evilManifest = structuredClone(manifestPayload);
  evilManifest.platforms['mac-arm64'].url = 'https://evil.example/Pensieve-0.2.7-arm64.dmg';
  const evilRes = await checkForUpdates({
    currentVersion: '0.2.6',
    shellVersion: '0.2.6',
    platform: 'darwin',
    arch: 'arm64',
    env: {},
    mirrorBaseUrl: mirror,
    fetchImpl: async (url) => {
      if (url === `${mirror}/latest.json`) {
        return new Response(JSON.stringify(evilManifest), { status: 200, headers: { 'content-type': 'application/json' } });
      }
      return new Response('Not Found', { status: 404 });
    },
  });
  assert.equal(evilRes.downloadUrl, null);
  assert.equal(isTrustedDownloadUrl(`${mirror}/releases/v0.2.7/a.dmg`, undefined, { mirrorBaseUrl: mirror }), true);
  assert.equal(isTrustedDownloadUrl(`${mirror}/other/a.dmg`, undefined, { mirrorBaseUrl: mirror }), false);
});

test('checkForUpdates falls back to GitHub Releases if mirror fails, and surfaces error on private-repo 404', async () => {
  const mirror = 'https://downloads.example.test';
  const fallbackFetch = async (url) => {
    if (url === `${mirror}/latest.json`) {
      return new Response('Service Unavailable', { status: 503 });
    }
    return new Response(JSON.stringify({
      tag_name: 'v0.2.7',
      html_url: 'https://github.com/WhinoDo/pensieve/releases/tag/v0.2.7',
      body: 'Fallback from GitHub',
      draft: false,
      prerelease: false,
      assets: [
        { name: 'Pensieve-Setup-0.2.7-x64.exe', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.7/Pensieve-Setup-0.2.7-x64.exe' },
      ],
    }), { status: 200, headers: { 'content-type': 'application/json' } });
  };
  const ok = await checkForUpdates({
    currentVersion: '0.2.6',
    platform: 'win32',
    arch: 'x64',
    env: {},
    mirrorBaseUrl: mirror,
    fetchImpl: fallbackFetch,
  });
  assert.equal(ok.status, 'available');
  assert.equal(ok.assetName, 'Pensieve-Setup-0.2.7-x64.exe');

  await assert.rejects(
    checkForUpdates({
      currentVersion: '0.2.6',
      platform: 'win32',
      arch: 'x64',
      env: {},
      mirrorBaseUrl: mirror,
      fetchImpl: async (url) => {
        if (url === `${mirror}/latest.json`) return new Response('Bad Gateway', { status: 502 });
        return new Response('Not Found', { status: 404 });
      },
    }),
    /HTTP 502/,
  );
});
