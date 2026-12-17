'use strict';

const assert = require('node:assert/strict');
const { test } = require('node:test');
const {
  DEFAULT_RELEASE_PAGE,
  compareVersions,
  isTrustedReleasePageUrl,
  isTrustedDownloadUrl,
  selectDownloadAsset,
  checkForUpdates,
} = require('../update-checker');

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
