import assert from 'node:assert/strict';
import test from 'node:test';
import {
  extractNodeSourceAnchors,
  extractSourceAnchorsFromText,
  resolveAnchorFileUri,
} from './sourceRefs.ts';

test('extractSourceAnchorsFromText parses multiple file:line-endLine anchors across mainstream extensions', () => {
  const anchors = extractSourceAnchorsFromText(
    '排查路径：先看 `server/lite_sync.py:340-358`，再核对 frontend/src/mcp-app/McpThinkingApp.tsx#L72-L88 与 config/settings.toml:19，去重重复 server/lite_sync.py:340-358。',
  );
  assert.equal(anchors.length, 3);
  assert.deepEqual(
    anchors.map((a) => a.canonical),
    [
      'server/lite_sync.py:340-358',
      'frontend/src/mcp-app/McpThinkingApp.tsx:72-88',
      'config/settings.toml:19',
    ],
  );
  assert.equal(anchors[0]!.shortDisplay, 'lite_sync.py:340-358');
  assert.equal(anchors[0]!.isAbsolute, false);
});

test('resolveAnchorFileUri never turns relative path into broken root /server/... URI unless workspaceRoot is given', () => {
  const [rel] = extractNodeSourceAnchors({
    label: '锁竞争卡点',
    note: '定位在 server/db.py:142',
  });
  assert.ok(rel);
  assert.equal(resolveAnchorFileUri(rel), null);
  assert.equal(
    resolveAnchorFileUri(rel, '/workspace/pensieve'),
    'file:///workspace/pensieve/server/db.py#L142',
  );

  const [abs] = extractSourceAnchorsFromText('/opt/app/worker.rs:88-92');
  assert.ok(abs);
  assert.equal(abs.isAbsolute, true);
  assert.equal(resolveAnchorFileUri(abs), 'file:///opt/app/worker.rs#L88-L92');
});
