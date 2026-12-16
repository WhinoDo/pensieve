'use strict';

const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs/promises');
const os = require('node:os');
const path = require('node:path');
const { getFileMatchers, copyFiles } = require('app-builder-lib/out/fileMatcher');
const { build } = require('../package.json');

test('packaged Pi resources include direct and nested node_modules', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'pensieve-resource-copy-'));
  const destination = path.join(root, 'output');
  const files = ['runtime.mjs', 'node_modules/@earendil-works/pi-agent-core/package.json',
    'node_modules/@earendil-works/pi-ai/node_modules/dependency/index.js'];
  try {
    for (const file of files) {
      const source = path.join(root, 'resources/agent-runtime', file);
      await fs.mkdir(path.dirname(source), { recursive: true });
      await fs.writeFile(source, file);
    }
    const extraResources = build.extraResources.filter(item => item.from.startsWith('resources/agent-runtime'));
    const matchers = getFileMatchers({ extraResources }, 'extraResources', destination, {
      defaultSrc: root, globalOutDir: destination, customBuildOptions: {}, macroExpander: value => value,
    });
    await copyFiles(matchers);
    for (const file of files) assert.equal(await fs.readFile(path.join(destination, 'agent-runtime', file), 'utf8'), file);
  } finally { await fs.rm(root, { recursive: true, force: true }); }
});
