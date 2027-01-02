import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import vm from 'node:vm';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ASSETS_DIR = path.resolve(__dirname, '../crates/pensieve-desktop/assets');

test('desktop subwindow HTML/JS assets stay CSP-safe and expose curated provider presets', async () => {
  const presetsSource = await fs.readFile(path.join(ASSETS_DIR, 'provider-presets.js'), 'utf8');
  const sandbox = {};
  sandbox.globalThis = sandbox;
  vm.runInNewContext(presetsSource, sandbox, { filename: 'provider-presets.js' });
  const {
    PROVIDER_PRESET_GROUPS,
    PROVIDER_PRESETS,
    findProviderPresetById,
    matchProviderPresetByUrl,
  } = sandbox.pensieveProviderPresets;

  const modelHtml = await fs.readFile(path.join(ASSETS_DIR, 'model-settings.html'), 'utf8');
  const modelScript = await fs.readFile(path.join(ASSETS_DIR, 'model-settings-window.js'), 'utf8');
  const firstRunHtml = await fs.readFile(path.join(ASSETS_DIR, 'first-run.html'), 'utf8');
  const firstRunScript = await fs.readFile(path.join(ASSETS_DIR, 'first-run.js'), 'utf8');

  assert.match(modelHtml, /id="preset-local"/);
  assert.match(modelHtml, /id="preset-hybrid"/);
  assert.match(modelHtml, /id="preset-cloud"/);
  assert.match(modelHtml, /id="provider-preset"/);
  assert.match(modelHtml, /id="decision-api-key"/);
  assert.match(modelHtml, /id="deep-provider-preset"/);
  assert.match(modelHtml, /id="close-window"/);
  assert.match(modelHtml, /id="cancel"/);
  assert.match(modelHtml, /src="provider-presets\.js"/);
  assert.match(modelHtml, /src="model-settings-window\.js"/);
  assert.doesNotMatch(modelHtml, /\son(click|change|input|submit)=/i);
  assert.doesNotMatch(modelHtml, /border-radius:\s*[1-9]/i);
  assert.match(modelScript, /applyPreset/);
  assert.match(modelScript, /inferPreset/);
  assert.match(modelScript, /applyProviderPreset/);
  assert.match(modelScript, /closeModelSettings/);

  assert.match(firstRunHtml, /src="first-run\.js"/);
  assert.doesNotMatch(firstRunHtml, /\son(click|change|input|submit)=/i);
  assert.ok(firstRunScript.trim().length > 0);

  assert.ok(PROVIDER_PRESET_GROUPS.length >= 3);
  assert.ok(PROVIDER_PRESETS.length >= 14);
  const ids = new Set();
  for (const preset of PROVIDER_PRESETS) {
    assert.ok(!ids.has(preset.id), `duplicate preset id: ${preset.id}`);
    ids.add(preset.id);
    assert.equal(findProviderPresetById(preset.id)?.id, preset.id);
    assert.ok(preset.defaultModel && preset.models.includes(preset.defaultModel));
    if (preset.category === 'cloud') {
      assert.ok(preset.baseUrl.startsWith('https://'), `${preset.id} must use HTTPS`);
    }
  }

  assert.equal(matchProviderPresetByUrl('https://api.deepseek.com/v1')?.id, 'deepseek');
  assert.equal(matchProviderPresetByUrl('https://api.deepseek.com')?.id, 'deepseek');
  assert.equal(matchProviderPresetByUrl('https://dashscope.aliyuncs.com/compatible-mode/v1/')?.id, 'dashscope');
  assert.equal(matchProviderPresetByUrl('https://ark.cn-beijing.volces.com/api/v3')?.id, 'volcengine-ark');
  assert.equal(matchProviderPresetByUrl('https://open.bigmodel.cn/api/paas/v4')?.id, 'zhipu');
  assert.equal(matchProviderPresetByUrl('https://generativelanguage.googleapis.com/v1beta/openai')?.id, 'gemini');
  assert.equal(matchProviderPresetByUrl('http://127.0.0.1:11434/v1')?.id, 'ollama');
  assert.equal(matchProviderPresetByUrl('https://custom.example.com/v1'), null);
});
