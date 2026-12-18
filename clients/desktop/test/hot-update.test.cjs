'use strict';

const assert = require('node:assert/strict');
const crypto = require('node:crypto');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { test } = require('node:test');
const zlib = require('node:zlib');

const {
  HOT_UPDATE_SCHEMA,
  HOT_UPDATE_MANIFEST_NAME,
  generateHotUpdateKeyPair,
  loadTrustedPublicKeys,
  signHotUpdateManifest,
  verifyHotUpdateManifest,
  selectHotUpdateBundle,
  extractTarGzArchive,
  resolveActiveResources,
  downloadAndStageHotUpdate,
  rollbackActiveHotUpdate,
  pruneUnusedHotUpdates,
} = require('../hot-update');
const { checkForUpdates } = require('../update-checker');

function makeTarHeader({ name, mode = 0o644, size = 0, typeFlag = '0', linkname = '', prefix = '' }) {
  const buf = Buffer.alloc(512, 0);
  buf.write(name, 0, Math.min(100, Buffer.byteLength(name)), 'utf8');
  buf.write(`${mode.toString(8).padStart(7, '0')}\0`, 100, 8, 'ascii');
  buf.write('0000000\0', 108, 8, 'ascii');
  buf.write('0000000\0', 116, 8, 'ascii');
  buf.write(`${size.toString(8).padStart(11, '0')}\0`, 124, 12, 'ascii');
  buf.write('00000000000\0', 136, 12, 'ascii');
  buf.fill(0x20, 148, 156);
  buf[156] = typeFlag.charCodeAt(0);
  if (linkname) buf.write(linkname, 157, Math.min(100, Buffer.byteLength(linkname)), 'utf8');
  buf.write('ustar\0', 257, 6, 'ascii');
  buf.write('00', 263, 2, 'ascii');
  if (prefix) buf.write(prefix, 345, Math.min(155, Buffer.byteLength(prefix)), 'utf8');

  let sum = 0;
  for (let i = 0; i < 512; i++) sum += buf[i];
  buf.write(`${sum.toString(8).padStart(6, '0')}\0 `, 148, 8, 'ascii');
  return buf;
}

function buildPaxRecord(key, val) {
  const body = ` ${key}=${val}\n`;
  let len = Buffer.byteLength(body) + 1;
  while (Buffer.byteLength(`${len}${body}`) !== len) {
    len = Buffer.byteLength(`${len}${body}`);
  }
  return Buffer.from(`${len}${body}`, 'utf8');
}

function buildTestTarGz(entries) {
  const blocks = [];
  for (const entry of entries) {
    const data = entry.content ? Buffer.from(entry.content) : Buffer.alloc(0);
    if (entry.usePax || Buffer.byteLength(entry.name) > 99) {
      const paxPayload = Buffer.concat([
        buildPaxRecord('path', entry.name),
        ...(entry.linkname ? [buildPaxRecord('linkpath', entry.linkname)] : []),
      ]);
      blocks.push(makeTarHeader({ name: 'PaxHeader/entry', mode: 0o644, size: paxPayload.length, typeFlag: 'x' }));
      blocks.push(paxPayload);
      if (paxPayload.length % 512 !== 0) blocks.push(Buffer.alloc(512 - (paxPayload.length % 512), 0));
    }
    blocks.push(makeTarHeader({
      name: entry.name.slice(0, 99),
      mode: entry.mode ?? (entry.typeFlag === '5' ? 0o755 : 0o644),
      size: entry.typeFlag === '0' || !entry.typeFlag ? data.length : 0,
      typeFlag: entry.typeFlag || '0',
      linkname: (entry.linkname || '').slice(0, 99),
    }));
    if (data.length > 0) {
      blocks.push(data);
      if (data.length % 512 !== 0) blocks.push(Buffer.alloc(512 - (data.length % 512), 0));
    }
  }
  blocks.push(Buffer.alloc(1024, 0));
  return zlib.gzipSync(Buffer.concat(blocks));
}

test('Ed25519 manifest signature verifies authentic payload and rejects any tampering or untrusted key', () => {
  const trusted = generateHotUpdateKeyPair();
  const attacker = generateHotUpdateKeyPair();
  const keys = loadTrustedPublicKeys({
    env: {
      PENSIEVE_HOT_UPDATE_PUBLIC_KEY: trusted.publicKeyPem,
      PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY: '1',
    },
  });

  const unsigned = {
    schema: HOT_UPDATE_SCHEMA,
    version: '0.2.5',
    tagName: 'v0.2.5',
    shellAbi: 1,
    minShellVersion: '0.2.4',
    publishedAt: '2026-12-17T15:00:00Z',
    bundles: {
      universal: {
        assetName: 'Pensieve-HotUpdate-0.2.5-universal.tar.gz',
        sha256: 'a'.repeat(64),
        size: 10240,
        components: ['frontend', 'agent-runtime', 'seed'],
        minBackendVersion: '0.2.4',
      },
    },
  };

  const signed = signHotUpdateManifest(unsigned, trusted.privateKeyPem);
  assert.equal(signed.keyId, trusted.keyId);
  assert.equal(verifyHotUpdateManifest(signed, keys).valid, true);

  // Tampering with sha256 or minShellVersion must invalidate signature
  const tamperedHash = {
    ...signed,
    bundles: { universal: { ...signed.bundles.universal, sha256: 'b'.repeat(64) } },
  };
  assert.equal(verifyHotUpdateManifest(tamperedHash, keys).valid, false);
  assert.equal(verifyHotUpdateManifest({ ...signed, minShellVersion: '0.1.0' }, keys).valid, false);

  // Signed by attacker key must be rejected
  const attackerSigned = signHotUpdateManifest(unsigned, attacker.privateKeyPem);
  const attackerRes = verifyHotUpdateManifest(attackerSigned, keys);
  assert.equal(attackerRes.valid, false);
  assert.equal(attackerRes.reason, 'untrusted-key-id');
});

test('selectHotUpdateBundle prefers lightweight universal bundle and falls back safely on backend/shell requirements', () => {
  const manifest = {
    schema: HOT_UPDATE_SCHEMA,
    version: '0.2.6',
    shellAbi: 1,
    minShellVersion: '0.2.4',
    bundles: {
      universal: {
        assetName: 'Pensieve-HotUpdate-0.2.6-universal.tar.gz',
        sha256: '1'.repeat(64),
        size: 2048,
        components: ['frontend', 'agent-runtime', 'seed'],
        minBackendVersion: '0.2.5',
      },
      'darwin-arm64': {
        assetName: 'Pensieve-HotUpdate-0.2.6-darwin-arm64.tar.gz',
        sha256: '2'.repeat(64),
        size: 50000,
        components: ['frontend', 'backend', 'agent-runtime', 'seed'],
        minBackendVersion: '0.2.6',
      },
    },
  };
  const assets = [
    { name: 'Pensieve-HotUpdate-0.2.6-universal.tar.gz', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.6/Pensieve-HotUpdate-0.2.6-universal.tar.gz' },
    { name: 'Pensieve-HotUpdate-0.2.6-darwin-arm64.tar.gz', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.6/Pensieve-HotUpdate-0.2.6-darwin-arm64.tar.gz' },
  ];

  // When backend is already >= 0.2.5, universal is preferred
  const preferUniversal = selectHotUpdateBundle(manifest, assets, {
    expectedVersion: '0.2.6',
    shellVersion: '0.2.4',
    effectiveVersion: '0.2.5',
    effectiveBackendVersion: '0.2.5',
    platform: 'darwin',
    arch: 'arm64',
    isTrustedUrl: () => true,
  });
  assert.equal(preferUniversal.eligible, true);
  assert.equal(preferUniversal.bundle.key, 'universal');

  // When backend is still 0.2.4 (< universal.minBackendVersion 0.2.5), falls through to full platform bundle
  const pickFull = selectHotUpdateBundle(manifest, assets, {
    expectedVersion: '0.2.6',
    shellVersion: '0.2.4',
    effectiveVersion: '0.2.4',
    effectiveBackendVersion: '0.2.4',
    platform: 'darwin',
    arch: 'arm64',
    isTrustedUrl: () => true,
  });
  assert.equal(pickFull.eligible, true);
  assert.equal(pickFull.bundle.key, 'darwin-arm64');

  // When shellVersion < minShellVersion, refuses hot-update so client downloads full installer
  const shellTooOld = selectHotUpdateBundle(manifest, assets, {
    expectedVersion: '0.2.6',
    shellVersion: '0.2.3',
    effectiveVersion: '0.2.3',
    effectiveBackendVersion: '0.2.3',
    platform: 'darwin',
    arch: 'arm64',
    isTrustedUrl: () => true,
  });
  assert.equal(shellTooOld.eligible, false);
  assert.equal(shellTooOld.reason, 'shell-upgrade-required');
});

test('extractTarGzArchive handles PAX long paths and blocks path traversal and escaping symlinks', async () => {
  const tmp = await fs.promises.mkdtemp(path.join(os.tmpdir(), 'pensieve-tar-test-'));
  try {
    const longSubpath = `agent-runtime/node_modules/@earendil-works/${'nested-package-dir/'.repeat(6)}index.js`;
    const validGz = buildTestTarGz([
      { name: 'frontend/index.html', content: '<!doctype html><title>Hot v0.2.5</title>' },
      { name: 'agent-runtime/runtime.mjs', content: 'export const ok = true;\n' },
      { name: longSubpath, content: 'module.exports = 42;\n', usePax: true },
      { name: 'seed/demo_cases.json', content: '[]' },
      ...(process.platform !== 'win32'
        ? [{ name: 'agent-runtime/current-runtime.mjs', typeFlag: '2', linkname: 'runtime.mjs' }]
        : []),
    ]);
    const archiveFile = path.join(tmp, 'valid.tar.gz');
    const extractDir = path.join(tmp, 'extracted');
    await fs.promises.writeFile(archiveFile, validGz);
    await extractTarGzArchive(archiveFile, extractDir, {
      expectedComponents: ['frontend', 'agent-runtime', 'seed'],
    });
    assert.match(await fs.promises.readFile(path.join(extractDir, 'frontend/index.html'), 'utf8'), /Hot v0\.2\.5/);
    assert.equal(await fs.promises.readFile(path.join(extractDir, longSubpath), 'utf8'), 'module.exports = 42;\n');

    // Attack 1: Path traversal (`../evil.txt`)
    const traversalFile = path.join(tmp, 'traversal.tar.gz');
    await fs.promises.writeFile(traversalFile, buildTestTarGz([
      { name: 'frontend/../../evil.txt', content: 'pwned' },
    ]));
    await assert.rejects(
      extractTarGzArchive(traversalFile, path.join(tmp, 'out-traversal')),
      /路径穿越/,
    );

    // Attack 2: Unauthorized top-level folder
    const badTopFile = path.join(tmp, 'badtop.tar.gz');
    await fs.promises.writeFile(badTopFile, buildTestTarGz([
      { name: 'main.js', content: 'evil shell override' },
    ]));
    await assert.rejects(
      extractTarGzArchive(badTopFile, path.join(tmp, 'out-badtop')),
      /未授权的顶层目录或文件/,
    );

    // Attack 3: Symlink escaping component boundary (`frontend/leak -> ../seed/demo_cases.json` or `../../etc/passwd`)
    const badLinkFile = path.join(tmp, 'badlink.tar.gz');
    await fs.promises.writeFile(badLinkFile, buildTestTarGz([
      { name: 'frontend/escape', typeFlag: '2', linkname: '../../outside' },
    ]));
    await assert.rejects(
      extractTarGzArchive(badLinkFile, path.join(tmp, 'out-badlink')),
      /跨出组件边界的符号链接/,
    );
  } finally {
    await fs.promises.rm(tmp, { recursive: true, force: true });
  }
});

test('end-to-end checkForUpdates + downloadAndStageHotUpdate + resolveActiveResources + rollback & shell upgrade', async () => {
  const tmp = await fs.promises.mkdtemp(path.join(os.tmpdir(), 'pensieve-hot-e2e-'));
  try {
    const userData = path.join(tmp, 'userData');
    const bundled = path.join(tmp, 'bundled');
    await fs.promises.mkdir(path.join(bundled, 'frontend'), { recursive: true });
    await fs.promises.writeFile(path.join(bundled, 'frontend/index.html'), 'bundled-0.2.4');

    const kp = generateHotUpdateKeyPair();
    const gzBytes = buildTestTarGz([
      { name: 'frontend/index.html', content: 'hot-0.2.5' },
      { name: 'agent-runtime/runtime.mjs', content: '// 0.2.5' },
      { name: 'seed/demo_cases.json', content: '[1]' },
    ]);
    const sha256 = crypto.createHash('sha256').update(gzBytes).digest('hex');
    const assetName = 'Pensieve-HotUpdate-0.2.5-universal.tar.gz';
    const bundleUrl = `https://github.com/WhinoDo/pensieve/releases/download/v0.2.5/${assetName}`;
    const manifestUrl = `https://github.com/WhinoDo/pensieve/releases/download/v0.2.5/${HOT_UPDATE_MANIFEST_NAME}`;

    const signedManifest = signHotUpdateManifest({
      schema: HOT_UPDATE_SCHEMA,
      version: '0.2.5',
      tagName: 'v0.2.5',
      shellAbi: 1,
      minShellVersion: '0.2.4',
      publishedAt: '2026-12-17T16:00:00Z',
      bundles: {
        universal: {
          assetName,
          sha256,
          size: gzBytes.length,
          components: ['frontend', 'agent-runtime', 'seed'],
          minBackendVersion: '0.2.4',
        },
      },
    }, kp.privateKeyPem);

    const releasePayload = {
      tag_name: 'v0.2.5',
      html_url: 'https://github.com/WhinoDo/pensieve/releases/tag/v0.2.5',
      body: 'Hot update release notes',
      draft: false,
      prerelease: false,
      assets: [
        { name: HOT_UPDATE_MANIFEST_NAME, browser_download_url: manifestUrl },
        { name: assetName, browser_download_url: bundleUrl },
        { name: 'Pensieve-0.2.5-arm64.dmg', browser_download_url: 'https://github.com/WhinoDo/pensieve/releases/download/v0.2.5/Pensieve-0.2.5-arm64.dmg' },
      ],
    };

    const fakeFetch = async url => {
      if (url.endsWith('/releases/latest')) {
        return new Response(JSON.stringify(releasePayload), { status: 200 });
      }
      if (url === manifestUrl) {
        return new Response(JSON.stringify(signedManifest), { status: 200 });
      }
      if (url === bundleUrl) {
        return new Response(gzBytes, { status: 200 });
      }
      return new Response('not found', { status: 404 });
    };

    const checkRes = await checkForUpdates({
      currentVersion: '0.2.4',
      shellVersion: '0.2.4',
      platform: 'darwin',
      arch: 'arm64',
      env: {
        PENSIEVE_HOT_UPDATE_PUBLIC_KEY: kp.publicKeyPem,
        PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY: '1',
      },
      fetchImpl: fakeFetch,
    });
    assert.equal(checkRes.status, 'available');
    assert.equal(checkRes.updateMode, 'hot');
    assert.equal(checkRes.hotUpdate.bundle.key, 'universal');

    const progressMarks = [];
    await downloadAndStageHotUpdate({
      manifest: checkRes.hotUpdate.manifest,
      bundle: checkRes.hotUpdate.bundle,
      userDataDir: userData,
      shellVersion: '0.2.4',
      fetchImpl: fakeFetch,
      onProgress: p => progressMarks.push(p.percent),
    });
    assert.equal(progressMarks.at(-1), 100);

    const active = resolveActiveResources({
      userDataDir: userData,
      bundledResources: bundled,
      isPackaged: true,
      shellVersion: '0.2.4',
    });
    assert.equal(active.hotUpdated, true);
    assert.equal(active.version, '0.2.5');
    assert.equal(active.backendVersion, '0.2.4');
    assert.equal(await fs.promises.readFile(path.join(active.paths.frontend, 'index.html'), 'utf8'), 'hot-0.2.5');
    assert.equal(active.paths.backend, path.join(bundled, 'backend'), 'Universal hot-update keeps bundled backend');

    // Subsequent update check using active.version ('0.2.5') reports up-to-date!
    const afterCheck = await checkForUpdates({
      currentVersion: active.version,
      shellVersion: '0.2.4',
      platform: 'darwin',
      arch: 'arm64',
      env: {
        PENSIEVE_HOT_UPDATE_PUBLIC_KEY: kp.publicKeyPem,
        PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY: '1',
      },
      fetchImpl: fakeFetch,
    });
    assert.equal(afterCheck.status, 'up-to-date');

    // If user later installs full installer v0.3.0, bundled resources automatically supersede v0.2.5 hot-update
    const superseded = resolveActiveResources({
      userDataDir: userData,
      bundledResources: bundled,
      isPackaged: true,
      shellVersion: '0.3.0',
    });
    assert.equal(superseded.hotUpdated, false);
    assert.equal(superseded.version, '0.3.0');
    assert.equal(superseded.paths.frontend, path.join(bundled, 'frontend'));
    await pruneUnusedHotUpdates(userData);
    assert.deepEqual(await fs.promises.readdir(path.join(userData, 'hot-updates/versions')), []);

    // Rollback helper clears broken active pointer immediately
    rollbackActiveHotUpdate(userData, null);
    assert.equal(resolveActiveResources({ userDataDir: userData, bundledResources: bundled, shellVersion: '0.2.4' }).hotUpdated, false);
  } finally {
    await fs.promises.rm(tmp, { recursive: true, force: true });
  }
});
