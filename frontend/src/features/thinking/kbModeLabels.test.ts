import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { describe, it } from 'node:test';
import { fileURLToPath } from 'node:url';
import {
  KB_MODE_LABELS,
  KB_MODE_OPTIONS,
  formatKbModeLabel,
} from './types.ts';
import { inspectSidecarProvenance, buildCandidateCardFromSidecarPreview } from './memoryGovernance.ts';

const dir = path.dirname(fileURLToPath(import.meta.url));
const frontendSrcRoot = path.resolve(dir, '../..');
const repoRoot = path.resolve(frontendSrcRoot, '../..');

const readSrc = (relPath: string): string =>
  readFileSync(path.join(frontendSrcRoot, relPath), 'utf8');

describe('BUG-oop3wb-R1-7: 全站 kb_mode 枚举统一中文术语与单一数据源', () => {
  it('types.ts 集中导出 KB_MODE_LABELS / KB_MODE_OPTIONS / formatKbModeLabel 且与 GLOSSARY 对齐', () => {
    assert.deepEqual(KB_MODE_LABELS, {
      context: '背景注入',
      sidecar: '仅旁路',
      off: '停用',
    });
    assert.deepEqual(
      KB_MODE_OPTIONS.map((opt) => [opt.value, opt.label]),
      [
        ['context', '背景注入'],
        ['sidecar', '仅旁路'],
        ['off', '停用'],
      ],
    );

    assert.equal(formatKbModeLabel('context'), '背景注入');
    assert.equal(formatKbModeLabel('sidecar'), '仅旁路');
    assert.equal(formatKbModeLabel('off'), '停用');
    assert.equal(formatKbModeLabel('unknown'), null);
    assert.equal(formatKbModeLabel(null), null);
    assert.equal(formatKbModeLabel(undefined), null);

    const glossary = readFileSync(path.join(repoRoot, 'GLOSSARY.md'), 'utf8');
    assert.match(glossary, /知识库参与模式/);
    assert.match(glossary, /背景注入/);
    assert.match(glossary, /仅旁路/);
    assert.match(glossary, /停用/);
  });

  it('memoryGovernance.ts 复用统一术语（off 为「停用」而非「已停用」）', () => {
    const ctx = inspectSidecarProvenance({
      source_type: 'inbox_document',
      source_id: 'doc_1',
      snippet: '示例切片',
      metadata: { kb_mode: 'context' },
    });
    const side = inspectSidecarProvenance({
      source_type: 'inbox_document',
      source_id: 'doc_2',
      snippet: '示例切片',
      metadata: { kb_mode: 'sidecar' },
    });
    const off = inspectSidecarProvenance({
      source_type: 'inbox_document',
      source_id: 'doc_3',
      snippet: '示例切片',
      metadata: { kb_mode: 'off' },
    });
    assert.equal(ctx.kbModeLabel, '背景注入');
    assert.equal(side.kbModeLabel, '仅旁路');
    assert.equal(off.kbModeLabel, '停用');

    const card = buildCandidateCardFromSidecarPreview({
      ref_id: 'inbox:doc_3',
      source_type: 'inbox_document',
      source_id: 'doc_3',
      title: '测试资料',
      snippet: '内容',
      full_excerpt: '完整内容',
      score: 0.7,
      created_at: '2026-12-01T00:00:00Z',
      kb_mode: 'sidecar',
    });
    assert.match(card.note, /（仅旁路）/);
  });

  it('InboxPage、KnowledgeAtlasModal、PersonalProfileDrawer 全部复用共享常量，无漂移文案', () => {
    const inbox = readSrc('features/imports/InboxPage.tsx');
    const atlas = readSrc('features/thinking/KnowledgeAtlasModal.tsx');
    const drawer = readSrc('features/thinking/PersonalProfileDrawer.tsx');
    const governance = readSrc('features/thinking/memoryGovernance.ts');

    const driftedTerms = ['全局常驻', '按需挂载', '仅存档', '知识库注入', '已停用'];
    for (const [name, src] of [
      ['InboxPage.tsx', inbox],
      ['KnowledgeAtlasModal.tsx', atlas],
      ['PersonalProfileDrawer.tsx', drawer],
      ['memoryGovernance.ts', governance],
    ] as const) {
      for (const term of driftedTerms) {
        assert.equal(src.includes(term), false, `${name} 不应再包含漂移术语「${term}」`);
      }
    }

    assert.equal(/const KB_MODES\s*[:=]/.test(inbox), false, 'InboxPage 不应私自维护 KB_MODES');
    assert.equal(/const KB_MODE_LABELS\s*[:=]/.test(atlas), false, 'KnowledgeAtlasModal 不应私自维护 KB_MODE_LABELS');
    assert.equal(/const KB_MODE_OPTIONS\s*[:=]/.test(drawer), false, 'PersonalProfileDrawer 不应私自维护 KB_MODE_OPTIONS');
    assert.equal(/short:\s*['"]注入['"]/.test(inbox), false, 'InboxPage 卡片胶囊不应缩写为「注入」');
    assert.equal(/label:\s*['"]注入['"]/.test(inbox), false, 'InboxPage 筛选栏不应缩写为「注入」');
    assert.equal(/label:\s*['"]旁路['"]/.test(inbox), false, 'InboxPage 筛选栏不应缩写为「旁路」');
    assert.equal(/>注入 \{modeCounts\.context\}/.test(inbox), false, 'InboxPage 顶栏徽章不应缩写为「注入」');
    assert.equal(/>旁路 \{modeCounts\.sidecar\}/.test(inbox), false, 'InboxPage 顶栏徽章不应缩写为「旁路」');

    assert.match(inbox, /KB_MODE_LABELS/);
    assert.match(inbox, /KB_MODE_OPTIONS/);
    assert.match(atlas, /formatKbModeLabel/);
    assert.match(drawer, /KB_MODE_LABELS/);
    assert.match(drawer, /KB_MODE_OPTIONS/);
    assert.match(governance, /formatKbModeLabel/);
  });
});
