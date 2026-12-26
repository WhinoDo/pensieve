import assert from 'node:assert/strict';
import test from 'node:test';
import {
  extractNodeSourceAnchors,
  extractSourceAnchorsFromText,
  resolveAnchorFileUri,
  resolveVerifiedAnchorUris,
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

  // 绝不把插件安装目录 ~/.gemini/config/plugins/pensieve 误当作代码仓根路径
  assert.equal(
    resolveAnchorFileUri(rel, '/Users/demo/.gemini/config/plugins/pensieve'),
    null,
  );

  // 预核验存在字典优先生成带行号 URI 与纯文件保底 URI；明确缺失文件返回 status='missing'
  const verifiedHit = resolveVerifiedAnchorUris(rel, {
    workspaceRoot: '/Users/demo/.gemini/config/plugins/pensieve',
    resolvedAnchors: { 'server/db.py': '/workspace/pensieve/server/db.py' },
  });
  assert.deepEqual(verifiedHit, {
    status: 'resolved',
    uriWithLine: 'file:///workspace/pensieve/server/db.py#L142',
    plainFileUri: 'file:///workspace/pensieve/server/db.py',
    absPath: '/workspace/pensieve/server/db.py',
  });

  const [missingRef] = extractSourceAnchorsFromText('TrendChartViewModel.cs:552-554');
  assert.ok(missingRef);
  assert.deepEqual(
    resolveVerifiedAnchorUris(missingRef, {
      workspaceRoot: '/workspace/pensieve',
      missingAnchors: new Set(['TrendChartViewModel.cs']),
    }),
    { status: 'missing' },
  );
});
