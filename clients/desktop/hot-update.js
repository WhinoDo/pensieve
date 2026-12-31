'use strict';

const crypto = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const { pipeline } = require('node:stream/promises');
const zlib = require('node:zlib');

const HOT_UPDATE_SCHEMA = 'pensieve-hot-update/1';
const HOT_UPDATE_MANIFEST_NAME = 'pensieve-hot-update.json';
const CURRENT_SHELL_ABI = 1;
const ALL_COMPONENTS = ['frontend', 'backend', 'agent-runtime', 'seed'];
const UNIVERSAL_COMPONENTS = ['frontend', 'agent-runtime', 'seed'];
const ALLOWED_COMPONENT_SET = new Set(ALL_COMPONENTS);

const MAX_MANIFEST_BYTES = 256 * 1024;
const MAX_BUNDLE_BYTES = 350 * 1024 * 1024;
const MAX_EXTRACTED_BYTES = 900 * 1024 * 1024;
const MAX_EXTRACTED_ENTRIES = 25000;
const DEFAULT_DOWNLOAD_TIMEOUT_MS = 5 * 60 * 1000;
const DEFAULT_PUBLIC_KEY_FILE = path.join(__dirname, 'hot-update-public.pem');

function parseSemverLoose(raw) {
  const cleaned = String(raw || '').trim().replace(/^v/i, '');
  const match = cleaned.match(/^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/);
  if (!match) return null;
  const major = Number(match[1]);
  const minor = Number(match[2]);
  const patch = Number(match[3]);
  const prerelease = match[4] || '';
  return {
    major,
    minor,
    patch,
    prerelease,
    normalized: `${major}.${minor}.${patch}${prerelease ? `-${prerelease}` : ''}`,
  };
}

function compareSemver(a, b) {
  const pa = parseSemverLoose(a);
  const pb = parseSemverLoose(b);
  if (!pa || !pb) return null;
  for (const field of ['major', 'minor', 'patch']) {
    if (pa[field] !== pb[field]) return pa[field] > pb[field] ? 1 : -1;
  }
  if (pa.prerelease === pb.prerelease) return 0;
  if (!pa.prerelease) return 1;
  if (!pb.prerelease) return -1;
  return pa.prerelease > pb.prerelease ? 1 : -1;
}

function canonicalizeJson(value) {
  if (value === null || typeof value === 'boolean') return JSON.stringify(value);
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) throw new Error('清单包含非有限数值');
    return JSON.stringify(value);
  }
  if (typeof value === 'string') return JSON.stringify(value);
  if (Array.isArray(value)) {
    return `[${value.map(item => canonicalizeJson(item)).join(',')}]`;
  }
  if (typeof value === 'object') {
    const keys = Object.keys(value)
      .filter(key => value[key] !== undefined)
      .sort();
    const parts = keys.map(key => `${JSON.stringify(key)}:${canonicalizeJson(value[key])}`);
    return `{${parts.join(',')}}`;
  }
  throw new Error(`清单包含不支持的数据类型: ${typeof value}`);
}

function computePublicKeyId(keyInput) {
  const pubKey = keyInput instanceof crypto.KeyObject
    ? keyInput
    : crypto.createPublicKey(keyInput);
  if (pubKey.asymmetricKeyType !== 'ed25519') {
    throw new Error(`热更新公钥算法必须为 ed25519，实际为 ${pubKey.asymmetricKeyType}`);
  }
  const der = pubKey.export({ type: 'spki', format: 'der' });
  return crypto.createHash('sha256').update(der).digest('hex').slice(0, 16);
}

function generateHotUpdateKeyPair() {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('ed25519');
  const publicKeyPem = publicKey.export({ type: 'spki', format: 'pem' }).toString();
  const privateKeyPem = privateKey.export({ type: 'pkcs8', format: 'pem' }).toString();
  const keyId = computePublicKeyId(publicKey);
  return { keyId, publicKeyPem, privateKeyPem };
}

function loadTrustedPublicKeys({ env = process.env, publicKeyFile = DEFAULT_PUBLIC_KEY_FILE } = {}) {
  const keys = new Map();
  const addPem = raw => {
    const trimmed = String(raw || '').trim();
    if (!trimmed) return;
    const keyObj = crypto.createPublicKey(trimmed);
    const keyId = computePublicKeyId(keyObj);
    keys.set(keyId, keyObj);
  };

  const envValue = String(env.PENSIEVE_HOT_UPDATE_PUBLIC_KEY || '').trim();
  if (envValue) {
    try {
      if (envValue.includes('BEGIN PUBLIC KEY')) {
        addPem(envValue);
      } else if (fs.existsSync(envValue)) {
        addPem(fs.readFileSync(envValue, 'utf8'));
      }
    } catch {
      // 无效环境变量公钥将被忽略，交由后续无可用密钥分支安全拒绝热更新
    }
  }

  if (String(env.PENSIEVE_HOT_UPDATE_TRUST_ENV_ONLY || '').trim() !== '1' && publicKeyFile) {
    try {
      if (fs.existsSync(publicKeyFile)) {
        addPem(fs.readFileSync(publicKeyFile, 'utf8'));
      }
    } catch {
      // 未配置或损坏的默认公钥不阻塞应用启动
    }
  }
  return keys;
}

function validateUnsignedManifestShape(manifest) {
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)) {
    throw new Error('热更新清单格式无效');
  }
  if (manifest.schema !== HOT_UPDATE_SCHEMA) {
    throw new Error(`不支持的热更新清单版本: ${String(manifest.schema)}`);
  }
  const version = parseSemverLoose(manifest.version);
  if (!version) throw new Error('热更新清单 version 格式无效');
  const minShell = parseSemverLoose(manifest.minShellVersion);
  if (!minShell) throw new Error('热更新清单 minShellVersion 格式无效');
  if (!Number.isInteger(manifest.shellAbi) || manifest.shellAbi < 1) {
    throw new Error('热更新清单 shellAbi 无效');
  }
  if (!manifest.bundles || typeof manifest.bundles !== 'object' || Array.isArray(manifest.bundles)) {
    throw new Error('热更新清单缺少 bundles');
  }
  const entries = Object.entries(manifest.bundles);
  if (!entries.length) throw new Error('热更新清单 bundles 为空');

  for (const [bundleKey, bundle] of entries) {
    if (!/^(universal|(darwin|win32)-(arm64|x64))$/.test(bundleKey)) {
      throw new Error(`不支持的热更新目标平台键: ${bundleKey}`);
    }
    if (!bundle || typeof bundle !== 'object' || Array.isArray(bundle)) {
      throw new Error(`热更新分包 ${bundleKey} 定义无效`);
    }
    const assetName = String(bundle.assetName || '');
    if (!/^[A-Za-z0-9._-]+\.tar\.gz$/.test(assetName) || assetName.includes('..')) {
      throw new Error(`热更新分包 ${bundleKey} 文件名不合法`);
    }
    if (!/^[0-9a-f]{64}$/.test(String(bundle.sha256 || ''))) {
      throw new Error(`热更新分包 ${bundleKey} sha256 格式无效`);
    }
    if (!Number.isInteger(bundle.size) || bundle.size <= 0 || bundle.size > MAX_BUNDLE_BYTES) {
      throw new Error(`热更新分包 ${bundleKey} 文件大小超出安全范围`);
    }
    if (!Array.isArray(bundle.components) || !bundle.components.length) {
      throw new Error(`热更新分包 ${bundleKey} 组件列表为空`);
    }
    const seen = new Set();
    for (const comp of bundle.components) {
      if (!ALLOWED_COMPONENT_SET.has(comp) || seen.has(comp)) {
        throw new Error(`热更新分包 ${bundleKey} 包含非法或重复组件: ${String(comp)}`);
      }
      seen.add(comp);
    }
    if (bundleKey === 'universal' && seen.has('backend')) {
      throw new Error('universal 热更新包严禁包含平台相关的 backend 二进制');
    }
    if (!parseSemverLoose(bundle.minBackendVersion)) {
      throw new Error(`热更新分包 ${bundleKey} minBackendVersion 格式无效`);
    }
  }
  return { version: version.normalized, minShellVersion: minShell.normalized };
}

function stripSignatureFields(manifest) {
  const copy = {};
  for (const [key, value] of Object.entries(manifest)) {
    if (key === 'signature') continue;
    copy[key] = value;
  }
  return copy;
}

function signHotUpdateManifest(unsignedManifest, privateKeyPem) {
  validateUnsignedManifestShape(unsignedManifest);
  const privKey = crypto.createPrivateKey(privateKeyPem);
  if (privKey.asymmetricKeyType !== 'ed25519') {
    throw new Error(`热更新私钥算法必须为 ed25519，实际为 ${privKey.asymmetricKeyType}`);
  }
  const pubKey = crypto.createPublicKey(privKey);
  const keyId = computePublicKeyId(pubKey);
  const payloadObj = { ...stripSignatureFields(unsignedManifest), keyId };
  const canonical = canonicalizeJson(payloadObj);
  const signature = crypto.sign(null, Buffer.from(canonical, 'utf8'), privKey).toString('base64');
  return { ...payloadObj, signature };
}

function verifyHotUpdateManifest(manifest, trustedPublicKeys) {
  try {
    const keys = trustedPublicKeys instanceof Map ? trustedPublicKeys : new Map();
    if (!keys.size) return { valid: false, reason: 'no-trusted-public-key' };
    validateUnsignedManifestShape(manifest);
    const sigRaw = String(manifest.signature || '').trim();
    const keyId = String(manifest.keyId || '').trim();
    if (!sigRaw || !/^[0-9a-f]{16}$/.test(keyId)) {
      return { valid: false, reason: 'missing-signature-or-key-id' };
    }
    const pubKey = keys.get(keyId);
    if (!pubKey) return { valid: false, reason: 'untrusted-key-id' };
    const sigBytes = Buffer.from(sigRaw, 'base64');
    if (sigBytes.length !== 64) return { valid: false, reason: 'invalid-signature-length' };
    const canonical = canonicalizeJson(stripSignatureFields(manifest));
    const ok = crypto.verify(null, Buffer.from(canonical, 'utf8'), pubKey, sigBytes);
    if (!ok) return { valid: false, reason: 'signature-mismatch' };
    return { valid: true, manifest };
  } catch (error) {
    return { valid: false, reason: error && error.message ? error.message : 'invalid-manifest' };
  }
}

function selectHotUpdateBundle(manifest, releaseAssets, {
  expectedVersion,
  shellVersion,
  shellAbi = CURRENT_SHELL_ABI,
  effectiveVersion,
  effectiveBackendVersion,
  platform = process.platform,
  arch = process.arch || 'x64',
  isTrustedUrl,
} = {}) {
  if (!manifest || typeof manifest !== 'object') {
    return { eligible: false, reason: 'missing-manifest' };
  }
  if (expectedVersion && compareSemver(manifest.version, expectedVersion) !== 0) {
    return { eligible: false, reason: 'version-mismatch' };
  }
  if (effectiveVersion && compareSemver(manifest.version, effectiveVersion) <= 0) {
    return { eligible: false, reason: 'already-up-to-date' };
  }
  if (manifest.shellAbi !== shellAbi) {
    return { eligible: false, reason: 'shell-abi-incompatible' };
  }
  const shellCmp = compareSemver(shellVersion, manifest.minShellVersion);
  if (shellCmp === null || shellCmp < 0) {
    return { eligible: false, reason: 'shell-upgrade-required' };
  }

  const validAssets = new Map();
  if (Array.isArray(releaseAssets)) {
    for (const item of releaseAssets) {
      if (!item || typeof item.name !== 'string' || typeof item.browser_download_url !== 'string') continue;
      if (typeof isTrustedUrl === 'function' && !isTrustedUrl(item.browser_download_url)) continue;
      validAssets.set(item.name, item.browser_download_url);
    }
  }

  const backendVer = effectiveBackendVersion || shellVersion;
  const candidates = [];
  if (manifest.bundles?.universal) {
    candidates.push(['universal', manifest.bundles.universal]);
  }
  const platformKey = `${platform}-${arch}`;
  if (manifest.bundles?.[platformKey]) {
    candidates.push([platformKey, manifest.bundles[platformKey]]);
  }

  for (const [bundleKey, bundle] of candidates) {
    const downloadUrl = validAssets.get(bundle.assetName);
    if (!downloadUrl) continue;
    const includesBackend = Array.isArray(bundle.components) && bundle.components.includes('backend');
    if (!includesBackend) {
      const backendCmp = compareSemver(backendVer, bundle.minBackendVersion);
      if (backendCmp === null || backendCmp < 0) continue;
    }
    return {
      eligible: true,
      bundle: {
        key: bundleKey,
        assetName: bundle.assetName,
        downloadUrl,
        sha256: bundle.sha256,
        size: bundle.size,
        components: [...bundle.components],
        minBackendVersion: bundle.minBackendVersion,
      },
    };
  }
  return { eligible: false, reason: 'no-compatible-bundle-asset' };
}

function parseTarOctalOrBinary(buf) {
  if (!buf.length) return 0;
  if (buf[0] & 0x80) {
    let value = 0n;
    for (let i = 1; i < buf.length; i++) {
      value = (value << 8n) | BigInt(buf[i]);
    }
    const num = Number(value);
    if (!Number.isSafeInteger(num) || num < 0) throw new Error('TAR 数值字段溢出');
    return num;
  }
  const str = buf.toString('ascii').replace(/\0.*$/, '').trim();
  if (!str) return 0;
  if (!/^[0-7]+$/.test(str)) throw new Error(`TAR 八进制字段格式错误: ${str}`);
  return parseInt(str, 8);
}

function parseTarString(buf) {
  const zero = buf.indexOf(0);
  return (zero === -1 ? buf : buf.subarray(0, zero)).toString('utf8');
}

function isZeroBlock(block) {
  for (let i = 0; i < block.length; i++) {
    if (block[i] !== 0) return false;
  }
  return true;
}

function verifyTarChecksum(header) {
  const expected = parseTarOctalOrBinary(header.subarray(148, 156));
  let unsignedSum = 0;
  let signedSum = 0;
  for (let i = 0; i < 512; i++) {
    const byte = i >= 148 && i < 156 ? 0x20 : header[i];
    unsignedSum += byte;
    signedSum += byte > 127 ? byte - 256 : byte;
  }
  if (unsignedSum !== expected && signedSum !== expected) {
    throw new Error('归档文件头校验和不匹配，压缩包可能已损坏');
  }
}

function parsePaxRecords(buffer) {
  const result = {};
  let offset = 0;
  while (offset < buffer.length) {
    const spaceIdx = buffer.indexOf(0x20, offset);
    if (spaceIdx === -1) throw new Error('PAX 扩展头格式无效');
    const lenStr = buffer.subarray(offset, spaceIdx).toString('ascii');
    const recordLen = Number(lenStr);
    if (!Number.isInteger(recordLen) || recordLen <= spaceIdx - offset + 1 || offset + recordLen > buffer.length) {
      throw new Error('PAX 扩展头长度越界');
    }
    const content = buffer.subarray(spaceIdx + 1, offset + recordLen - 1).toString('utf8');
    const eqIdx = content.indexOf('=');
    if (eqIdx > 0) {
      result[content.slice(0, eqIdx)] = content.slice(eqIdx + 1);
    }
    offset += recordLen;
  }
  return result;
}

function sanitizeArchiveEntryPath(rawPath) {
  const normalized = String(rawPath || '').replace(/\\/g, '/').replace(/^\.\/+/, '').replace(/\/+$/, '');
  if (!normalized || normalized === '.') return null;
  if (normalized.startsWith('/') || normalized.includes('\0')) {
    throw new Error(`拒绝非法归档路径: ${rawPath}`);
  }
  const segments = normalized.split('/');
  for (const seg of segments) {
    if (!seg || seg === '.' || seg === '..') {
      throw new Error(`拒绝归档路径穿越: ${rawPath}`);
    }
  }
  const topComponent = segments[0];
  if (!ALLOWED_COMPONENT_SET.has(topComponent)) {
    throw new Error(`归档包含未授权的顶层目录或文件: ${topComponent}`);
  }
  return { topComponent, segments, relativePath: segments.join('/') };
}

function assertNoSymlinkAncestors(rootDir, segments, includeLast = false) {
  let current = rootDir;
  const limit = includeLast ? segments.length : segments.length - 1;
  for (let i = 0; i < limit; i++) {
    current = path.join(current, segments[i]);
    if (fs.existsSync(current)) {
      const stat = fs.lstatSync(current);
      if (stat.isSymbolicLink()) {
        throw new Error(`拒绝通过符号链接父目录写入归档条目: ${segments.slice(0, i + 1).join('/')}`);
      }
    }
  }
}

class StreamChunkReader {
  constructor(readable) {
    this.iterator = readable[Symbol.asyncIterator]();
    this.chunks = [];
    this.buffered = 0;
    this.eof = false;
  }

  async readExact(byteCount) {
    if (byteCount === 0) return Buffer.alloc(0);
    while (this.buffered < byteCount && !this.eof) {
      const { value, done } = await this.iterator.next();
      if (done) {
        this.eof = true;
        break;
      }
      const buf = Buffer.isBuffer(value) ? value : Buffer.from(value);
      if (buf.length) {
        this.chunks.push(buf);
        this.buffered += buf.length;
      }
    }
    if (this.buffered === 0 && this.eof) return null;
    if (this.buffered < byteCount) {
      throw new Error('归档流意外截断');
    }
    const out = Buffer.allocUnsafe(byteCount);
    let copied = 0;
    while (copied < byteCount) {
      const head = this.chunks[0];
      const need = byteCount - copied;
      if (head.length <= need) {
        head.copy(out, copied);
        copied += head.length;
        this.chunks.shift();
      } else {
        head.copy(out, copied, 0, need);
        this.chunks[0] = head.subarray(need);
        copied += need;
      }
    }
    this.buffered -= byteCount;
    return out;
  }

  async pipeExactToFile(byteCount, filePath, mode) {
    const handle = await fs.promises.open(filePath, 'wx', mode);
    let remaining = byteCount;
    try {
      while (remaining > 0) {
        const step = Math.min(remaining, 64 * 1024);
        const chunk = await this.readExact(step);
        if (!chunk) throw new Error('归档文件流意外截断');
        await handle.write(chunk, 0, chunk.length);
        remaining -= chunk.length;
      }
    } finally {
      await handle.close();
    }
  }
}

function verifyComponentIntegrity(baseDir, component, platform = process.platform) {
  const compDir = path.join(baseDir, component);
  if (!fs.existsSync(compDir) || fs.lstatSync(compDir).isSymbolicLink() || !fs.statSync(compDir).isDirectory()) {
    throw new Error(`组件目录缺失或非法: ${component}`);
  }
  let requiredFile = null;
  if (component === 'frontend') {
    requiredFile = path.join(compDir, 'index.html');
  } else if (component === 'agent-runtime') {
    requiredFile = path.join(compDir, 'runtime.mjs');
  } else if (component === 'seed') {
    requiredFile = path.join(compDir, 'demo_cases.json');
  } else if (component === 'backend') {
    const rustEntry = path.join(compDir, platform === 'win32' ? 'pensieve-server.exe' : 'pensieve-server');
    const pythonEntry = path.join(compDir, platform === 'win32' ? 'pensieve-backend.exe' : 'pensieve-backend');
    requiredFile = fs.existsSync(rustEntry) ? rustEntry : pythonEntry;
  }
  if (!requiredFile || !fs.existsSync(requiredFile)) {
    throw new Error(`组件 ${component} 缺少核心入口文件`);
  }
  const stat = fs.lstatSync(requiredFile);
  if (!stat.isFile()) {
    throw new Error(`组件 ${component} 核心入口文件不是普通文件`);
  }
  if (component === 'backend' && platform !== 'win32') {
    fs.chmodSync(requiredFile, 0o755);
    const cliEntry = path.join(compDir, 'pensieve-cli');
    if (fs.existsSync(cliEntry) && fs.lstatSync(cliEntry).isFile()) {
      fs.chmodSync(cliEntry, 0o755);
    }
  }
}

async function extractTarGzArchive(archiveFile, destDir, {
  expectedComponents = UNIVERSAL_COMPONENTS,
  platform = process.platform,
  maxExtractedBytes = MAX_EXTRACTED_BYTES,
  maxEntries = MAX_EXTRACTED_ENTRIES,
} = {}) {
  await fs.promises.mkdir(destDir, { recursive: true, mode: 0o700 });
  const resolvedDest = await fs.promises.realpath(destDir);
  const gunzip = zlib.createGunzip();
  const source = fs.createReadStream(archiveFile);
  source.on('error', err => gunzip.destroy(err));
  source.pipe(gunzip);

  const reader = new StreamChunkReader(gunzip);
  let globalPax = {};
  let nextPax = null;
  let gnuLongPath = null;
  let gnuLongLink = null;
  let totalBytes = 0;
  let totalEntries = 0;

  try {
    while (true) {
      const header = await reader.readExact(512);
      if (!header || isZeroBlock(header)) break;
      verifyTarChecksum(header);

      const typeFlag = header[156] === 0 ? '0' : String.fromCharCode(header[156]);
      let size = parseTarOctalOrBinary(header.subarray(124, 136));
      const mode = parseTarOctalOrBinary(header.subarray(100, 108));
      const name = parseTarString(header.subarray(0, 100));
      const prefix = parseTarString(header.subarray(345, 500));
      let rawPath = prefix ? `${prefix}/${name}` : name;
      let rawLink = parseTarString(header.subarray(157, 257));

      const consumePadding = async dataSize => {
        const remainder = dataSize % 512;
        if (remainder !== 0) await reader.readExact(512 - remainder);
      };

      if (typeFlag === 'g' || typeFlag === 'x') {
        if (size > 64 * 1024) throw new Error('PAX 扩展头过大');
        const paxBuf = await reader.readExact(size);
        await consumePadding(size);
        const parsed = parsePaxRecords(paxBuf);
        if (typeFlag === 'g') globalPax = { ...globalPax, ...parsed };
        else nextPax = { ...(nextPax || {}), ...parsed };
        continue;
      }

      if (typeFlag === 'L' || typeFlag === 'K') {
        if (size > 16 * 1024) throw new Error('GNU 长路径头过大');
        const strBuf = await reader.readExact(size);
        await consumePadding(size);
        const text = parseTarString(strBuf);
        if (typeFlag === 'L') gnuLongPath = text;
        else gnuLongLink = text;
        continue;
      }

      const effectivePax = { ...globalPax, ...(nextPax || {}) };
      nextPax = null;
      if (gnuLongPath !== null) {
        rawPath = gnuLongPath;
        gnuLongPath = null;
      } else if (typeof effectivePax.path === 'string') {
        rawPath = effectivePax.path;
      }
      if (gnuLongLink !== null) {
        rawLink = gnuLongLink;
        gnuLongLink = null;
      } else if (typeof effectivePax.linkpath === 'string') {
        rawLink = effectivePax.linkpath;
      }
      if (typeof effectivePax.size === 'string' && /^\d+$/.test(effectivePax.size)) {
        size = Number(effectivePax.size);
      }

      totalEntries += 1;
      if (totalEntries > maxEntries) {
        throw new Error('热更新包文件数量超出安全上限');
      }
      totalBytes += size;
      if (totalBytes > maxExtractedBytes) {
        throw new Error('热更新包解压体积超出安全上限');
      }

      const clean = sanitizeArchiveEntryPath(rawPath);
      if (!clean) {
        if (size > 0) {
          await reader.readExact(size);
          await consumePadding(size);
        }
        continue;
      }

      assertNoSymlinkAncestors(resolvedDest, clean.segments, false);
      const targetPath = path.join(resolvedDest, ...clean.segments);
      const relCheck = path.relative(resolvedDest, targetPath);
      if (!relCheck || relCheck.startsWith('..') || path.isAbsolute(relCheck)) {
        throw new Error(`归档路径逃逸目标目录: ${rawPath}`);
      }

      if (typeFlag === '5') {
        if (size > 0) {
          await reader.readExact(size);
          await consumePadding(size);
        }
        assertNoSymlinkAncestors(resolvedDest, clean.segments, true);
        await fs.promises.mkdir(targetPath, { recursive: true, mode: 0o755 });
      } else if (typeFlag === '0') {
        await fs.promises.mkdir(path.dirname(targetPath), { recursive: true, mode: 0o755 });
        assertNoSymlinkAncestors(resolvedDest, clean.segments, false);
        if (fs.existsSync(targetPath)) {
          throw new Error(`归档包含重复条目: ${clean.relativePath}`);
        }
        const fileMode = (mode & 0o111) !== 0 ? 0o755 : 0o644;
        await reader.pipeExactToFile(size, targetPath, fileMode);
        if (platform !== 'win32') {
          await fs.promises.chmod(targetPath, fileMode);
        }
        await consumePadding(size);
      } else if (typeFlag === '2') {
        if (size > 0) {
          await reader.readExact(size);
          await consumePadding(size);
        }
        const linkTarget = String(rawLink || '');
        if (!linkTarget || path.isAbsolute(linkTarget) || linkTarget.includes('\0') || linkTarget.includes('\\')) {
          throw new Error(`拒绝不安全的归档符号链接: ${clean.relativePath} -> ${linkTarget}`);
        }
        const componentRoot = path.join(resolvedDest, clean.topComponent);
        const resolvedTarget = path.resolve(path.dirname(targetPath), linkTarget);
        const relToComp = path.relative(componentRoot, resolvedTarget);
        if (!relToComp || relToComp.startsWith('..') || path.isAbsolute(relToComp)) {
          throw new Error(`拒绝跨出组件边界的符号链接: ${clean.relativePath} -> ${linkTarget}`);
        }
        await fs.promises.mkdir(path.dirname(targetPath), { recursive: true, mode: 0o755 });
        assertNoSymlinkAncestors(resolvedDest, clean.segments, false);
        if (fs.existsSync(targetPath)) {
          throw new Error(`归档包含重复符号链接条目: ${clean.relativePath}`);
        }
        await fs.promises.symlink(linkTarget, targetPath);
      } else {
        throw new Error(`归档包含不支持的条目类型 (${typeFlag}): ${clean.relativePath}`);
      }
    }
  } finally {
    source.destroy();
    gunzip.destroy();
  }

  for (const comp of expectedComponents) {
    verifyComponentIntegrity(resolvedDest, comp, platform);
  }
}

function hotUpdatesRoot(userDataDir) {
  return path.join(userDataDir, 'hot-updates');
}

function activeStatePath(userDataDir) {
  return path.join(hotUpdatesRoot(userDataDir), 'active.json');
}

function defaultResourcePaths(bundledResources, isPackaged) {
  return {
    frontend: path.join(bundledResources, isPackaged ? 'frontend' : 'frontend/dist'),
    backend: isPackaged ? path.join(bundledResources, 'backend') : null,
    agentRuntime: path.join(bundledResources, 'agent-runtime'),
    seed: path.join(bundledResources, 'seed'),
  };
}

function readActiveRecord(userDataDir) {
  const file = activeStatePath(userDataDir);
  try {
    if (!fs.existsSync(file)) return null;
    const data = JSON.parse(fs.readFileSync(file, 'utf8'));
    if (!data || typeof data !== 'object' || Array.isArray(data)) return null;
    return data;
  } catch {
    return null;
  }
}

function writeActiveRecord(userDataDir, record) {
  const root = hotUpdatesRoot(userDataDir);
  const file = activeStatePath(userDataDir);
  fs.mkdirSync(root, { recursive: true, mode: 0o700 });
  if (!record) {
    fs.rmSync(file, { force: true });
    return;
  }
  const tmp = `${file}.tmp-${process.pid}-${Date.now()}`;
  fs.writeFileSync(tmp, JSON.stringify(record, null, 2), { mode: 0o600 });
  fs.renameSync(tmp, file);
}

function resolveActiveResources({
  userDataDir,
  bundledResources,
  isPackaged = true,
  shellVersion,
  shellAbi = CURRENT_SHELL_ABI,
  platform = process.platform,
} = {}) {
  const defaults = defaultResourcePaths(bundledResources, isPackaged);
  const fallback = {
    version: parseSemverLoose(shellVersion)?.normalized || String(shellVersion || '0.0.0'),
    backendVersion: parseSemverLoose(shellVersion)?.normalized || String(shellVersion || '0.0.0'),
    hotUpdated: false,
    activeRecord: null,
    paths: defaults,
  };
  if (!userDataDir) return fallback;

  const active = readActiveRecord(userDataDir);
  if (!active) return fallback;

  const activeVer = parseSemverLoose(active.version);
  const minShellVer = parseSemverLoose(active.minShellVersion || shellVersion);
  const backendVer = parseSemverLoose(active.backendVersion || shellVersion);
  if (!activeVer || !minShellVer || !backendVer) {
    writeActiveRecord(userDataDir, null);
    return fallback;
  }

  // 用户手动覆盖安装了相同或更高版本的安装包后，内置资源优先接管并淘汰旧热更新
  if (compareSemver(fallback.version, activeVer.normalized) >= 0) {
    writeActiveRecord(userDataDir, null);
    return fallback;
  }
  if (active.shellAbi !== shellAbi || compareSemver(fallback.version, minShellVer.normalized) < 0) {
    writeActiveRecord(userDataDir, null);
    return fallback;
  }

  const versionsDir = path.join(hotUpdatesRoot(userDataDir), 'versions');
  if (!fs.existsSync(versionsDir) || fs.lstatSync(versionsDir).isSymbolicLink()) {
    writeActiveRecord(userDataDir, null);
    return fallback;
  }
  const realVersionsDir = fs.realpathSync(versionsDir);
  const resolvedPaths = { ...defaults };
  const components = active.components && typeof active.components === 'object' ? active.components : {};

  try {
    let appliedCount = 0;
    for (const [comp, relDir] of Object.entries(components)) {
      if (!ALLOWED_COMPONENT_SET.has(comp) || typeof relDir !== 'string') {
        throw new Error('非法组件映射');
      }
      const cleanRel = relDir.replace(/\\/g, '/');
      if (!/^v[0-9A-Za-z.-]+\/(frontend|backend|agent-runtime|seed)$/.test(cleanRel) || cleanRel.includes('..')) {
        throw new Error('组件目录路径无效');
      }
      const versionTag = cleanRel.split('/')[0];
      const versionBase = path.join(realVersionsDir, versionTag);
      if (!fs.existsSync(versionBase) || fs.lstatSync(versionBase).isSymbolicLink()) {
        throw new Error('热更新版本目录缺失');
      }
      verifyComponentIntegrity(versionBase, comp, platform);
      const compPath = path.join(versionBase, comp);
      if (comp === 'frontend') resolvedPaths.frontend = compPath;
      else if (comp === 'backend') resolvedPaths.backend = compPath;
      else if (comp === 'agent-runtime') resolvedPaths.agentRuntime = compPath;
      else if (comp === 'seed') resolvedPaths.seed = compPath;
      appliedCount += 1;
    }
    if (appliedCount === 0) {
      writeActiveRecord(userDataDir, null);
      return fallback;
    }
  } catch {
    writeActiveRecord(userDataDir, null);
    return fallback;
  }

  return {
    version: activeVer.normalized,
    backendVersion: components.backend ? backendVer.normalized : fallback.version,
    hotUpdated: true,
    activeRecord: active,
    paths: resolvedPaths,
  };
}

async function pruneUnusedHotUpdates(userDataDir) {
  if (!userDataDir) return;
  const root = hotUpdatesRoot(userDataDir);
  if (!fs.existsSync(root)) return;

  const keepVersions = new Set();
  const active = readActiveRecord(userDataDir);
  if (active && active.components && typeof active.components === 'object') {
    for (const rel of Object.values(active.components)) {
      if (typeof rel === 'string') {
        const top = rel.replace(/\\/g, '/').split('/')[0];
        if (top) keepVersions.add(top);
      }
    }
  }

  const versionsDir = path.join(root, 'versions');
  if (fs.existsSync(versionsDir) && !fs.lstatSync(versionsDir).isSymbolicLink()) {
    const entries = await fs.promises.readdir(versionsDir).catch(() => []);
    for (const name of entries) {
      if (!keepVersions.has(name)) {
        await fs.promises.rm(path.join(versionsDir, name), { recursive: true, force: true }).catch(() => {});
      }
    }
  }

  const stagingDir = path.join(root, 'staging');
  if (fs.existsSync(stagingDir) && !fs.lstatSync(stagingDir).isSymbolicLink()) {
    await fs.promises.rm(stagingDir, { recursive: true, force: true }).catch(() => {});
  }
}

async function downloadBundleToFile({
  url,
  expectedSha256,
  expectedSize,
  destFile,
  fetchImpl = globalThis.fetch,
  timeoutMs = DEFAULT_DOWNLOAD_TIMEOUT_MS,
  onProgress,
  signal,
} = {}) {
  if (typeof fetchImpl !== 'function') throw new Error('当前环境不支持网络下载');
  const timeoutSignal = AbortSignal.timeout(timeoutMs);
  const combinedSignal = signal ? AbortSignal.any([signal, timeoutSignal]) : timeoutSignal;

  const response = await fetchImpl(url, {
    method: 'GET',
    redirect: 'follow',
    signal: combinedSignal,
    headers: { 'user-agent': 'Pensieve-Desktop-HotUpdater' },
  });
  if (!response.ok) {
    await response.body?.cancel().catch(() => {});
    throw new Error(`下载热更新包失败（HTTP ${response.status}）`);
  }
  if (!response.body) {
    throw new Error('热更新包响应体为空');
  }

  const hash = crypto.createHash('sha256');
  let downloadedBytes = 0;
  const totalBytes = expectedSize;
  const out = fs.createWriteStream(destFile, { flags: 'wx', mode: 0o600 });

  async function* trackAndVerify(webStream) {
    const reader = webStream.getReader();
    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        const buf = Buffer.from(value);
        downloadedBytes += buf.length;
        if (downloadedBytes > expectedSize || downloadedBytes > MAX_BUNDLE_BYTES) {
          throw new Error('下载体积超出签名清单声明大小，已中止更新');
        }
        hash.update(buf);
        if (typeof onProgress === 'function') {
          const percent = totalBytes > 0 ? Math.min(99, Math.round((downloadedBytes / totalBytes) * 100)) : 0;
          onProgress({ downloadedBytes, totalBytes, percent });
        }
        yield buf;
      }
    } finally {
      reader.releaseLock();
    }
  }

  try {
    await pipeline(trackAndVerify(response.body), out);
  } catch (error) {
    await fs.promises.rm(destFile, { force: true }).catch(() => {});
    throw error;
  }

  if (downloadedBytes !== expectedSize) {
    await fs.promises.rm(destFile, { force: true }).catch(() => {});
    throw new Error(`热更新包字节数不完整（预期 ${expectedSize}，实际 ${downloadedBytes}）`);
  }
  const actualSha256 = hash.digest('hex');
  if (actualSha256 !== expectedSha256) {
    await fs.promises.rm(destFile, { force: true }).catch(() => {});
    throw new Error('热更新包 SHA-256 校验失败，已拒绝安装');
  }
  if (typeof onProgress === 'function') {
    onProgress({ downloadedBytes, totalBytes, percent: 100 });
  }
}

async function downloadAndStageHotUpdate({
  manifest,
  bundle,
  userDataDir,
  currentActiveRecord = null,
  shellVersion,
  platform = process.platform,
  fetchImpl = globalThis.fetch,
  onProgress,
  signal,
} = {}) {
  if (!userDataDir) throw new Error('未指定用户数据目录');
  const root = hotUpdatesRoot(userDataDir);
  const stagingRoot = path.join(root, 'staging');
  const versionsRoot = path.join(root, 'versions');
  await fs.promises.mkdir(stagingRoot, { recursive: true, mode: 0o700 });
  await fs.promises.mkdir(versionsRoot, { recursive: true, mode: 0o700 });

  const nonce = `${Date.now()}-${crypto.randomBytes(6).toString('hex')}`;
  const archiveFile = path.join(stagingRoot, `bundle-${nonce}.tar.gz`);
  const extractDir = path.join(stagingRoot, `extract-${nonce}`);
  const versionTag = `v${parseSemverLoose(manifest.version).normalized}`;
  const finalVersionDir = path.join(versionsRoot, versionTag);

  try {
    await downloadBundleToFile({
      url: bundle.downloadUrl,
      expectedSha256: bundle.sha256,
      expectedSize: bundle.size,
      destFile: archiveFile,
      fetchImpl,
      onProgress,
      signal,
    });

    await extractTarGzArchive(archiveFile, extractDir, {
      expectedComponents: bundle.components,
      platform,
    });

    if (fs.existsSync(finalVersionDir)) {
      await fs.promises.rm(finalVersionDir, { recursive: true, force: true });
    }
    await fs.promises.rename(extractDir, finalVersionDir);

    const prevComponents = currentActiveRecord && typeof currentActiveRecord.components === 'object'
      ? currentActiveRecord.components
      : {};
    const nextComponents = {};
    for (const comp of bundle.components) {
      nextComponents[comp] = `${versionTag}/${comp}`;
    }
    let backendVersion = parseSemverLoose(manifest.version).normalized;
    if (!nextComponents.backend) {
      if (typeof prevComponents.backend === 'string' && prevComponents.backend) {
        nextComponents.backend = prevComponents.backend;
        backendVersion = parseSemverLoose(currentActiveRecord.backendVersion || shellVersion)?.normalized || shellVersion;
      } else {
        backendVersion = parseSemverLoose(shellVersion)?.normalized || shellVersion;
      }
    }

    const nextRecord = {
      schema: HOT_UPDATE_SCHEMA,
      version: parseSemverLoose(manifest.version).normalized,
      backendVersion,
      shellAbi: manifest.shellAbi,
      minShellVersion: parseSemverLoose(manifest.minShellVersion).normalized,
      installedAt: new Date().toISOString(),
      bundleKey: bundle.key,
      bundleSha256: bundle.sha256,
      components: nextComponents,
    };
    writeActiveRecord(userDataDir, nextRecord);
    return nextRecord;
  } finally {
    await fs.promises.rm(archiveFile, { force: true }).catch(() => {});
    await fs.promises.rm(extractDir, { recursive: true, force: true }).catch(() => {});
  }
}

function rollbackActiveHotUpdate(userDataDir, previousRecord = null) {
  writeActiveRecord(userDataDir, previousRecord || null);
}

module.exports = {
  HOT_UPDATE_SCHEMA,
  HOT_UPDATE_MANIFEST_NAME,
  CURRENT_SHELL_ABI,
  ALL_COMPONENTS,
  UNIVERSAL_COMPONENTS,
  MAX_MANIFEST_BYTES,
  MAX_BUNDLE_BYTES,
  DEFAULT_PUBLIC_KEY_FILE,
  canonicalizeJson,
  computePublicKeyId,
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
};
