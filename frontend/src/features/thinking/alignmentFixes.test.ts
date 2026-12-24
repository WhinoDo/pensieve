import assert from 'node:assert/strict';
import test from 'node:test';
import { extractApiErrorDetail } from '../../api/errorDetail.ts';
import { buildGraphSvgMarkup, buildSelectedNodesContextText } from './boardIo.ts';
import { computeAutoForestLayout } from './layout.ts';
import {
  CARD_CHAT_MAX_HISTORY_TURNS,
  CARD_CHAT_MAX_QUESTION_CHARS,
  CARD_CHAT_MAX_TURN_CHARS,
  CARD_META,
  getCardMeta,
  truncateCodePoints,
  type CardKind,
  type ThinkingGraphState,
} from './types.ts';

test('V02: getCardMeta safely resolves all valid kinds and falls back to fact for dirty or prototype keys', () => {
  for (const kind of Object.keys(CARD_META) as CardKind[]) {
    assert.equal(getCardMeta(kind), CARD_META[kind]);
  }
  for (const dirty of ['summary', 'question', 'note', '', null, undefined, 42, 'toString', 'constructor', '__proto__']) {
    assert.equal(getCardMeta(dirty), CARD_META.fact);
  }
});

test('V02: SVG export, context summary, and layout never throw on dirty node.kind values', () => {
  const dirtyGraph: ThinkingGraphState = {
    nodes: [
      { id: 'n1', kind: 'summary' as CardKind, label: '历史脏节点', parent_id: null },
      { id: 'n2', kind: 'question' as CardKind, label: '未知子节点', parent_id: 'n1' },
      { id: 'n3', kind: 'toString' as CardKind, label: '原型键节点', parent_id: 'n1' },
    ],
    edges: [
      { id: 'e1', from: 'n1', to: 'n2', relation: '展开' },
      { id: 'e2', from: 'n1', to: 'n3', relation: '展开' },
    ],
  };

  const svg = buildGraphSvgMarkup({
    graph: dirtyGraph,
    title: '脏数据容错',
    pinnedPositions: {},
  });
  assert.match(svg.svg, /事实约束/);
  assert.match(svg.svg, /历史脏节点/);

  const summary = buildSelectedNodesContextText(dirtyGraph.nodes, '脏数据容错');
  assert.match(summary, /\[事实约束\] 历史脏节点/);
  assert.match(summary, /\[事实约束\] 原型键节点/);

  const forest = computeAutoForestLayout(dirtyGraph, 'vertical', undefined, 'semantic_kind');
  assert.equal(forest.autoCoords.size, 3);
  for (const pos of forest.autoCoords.values()) {
    assert.ok(Number.isFinite(pos.x) && Number.isFinite(pos.y));
  }
});

test('V06: card-chat limits and truncateCodePoints align with Python max_length without splitting surrogate pairs', () => {
  assert.equal(CARD_CHAT_MAX_HISTORY_TURNS, 20);
  assert.equal(CARD_CHAT_MAX_TURN_CHARS, 8000);
  assert.equal(CARD_CHAT_MAX_QUESTION_CHARS, 4000);

  const emojiStr = '🚀'.repeat(4005);
  const clamped = truncateCodePoints(emojiStr, CARD_CHAT_MAX_QUESTION_CHARS);
  assert.equal(Array.from(clamped).length, 4000);
  assert.equal(clamped.includes('\uFFFD'), false);
  // 末位不得为截断后的孤立高代理码元
  const lastCode = clamped.charCodeAt(clamped.length - 1);
  assert.ok(!(lastCode >= 0xd800 && lastCode <= 0xdbff));

  assert.equal(truncateCodePoints('短问题', 4000), '短问题');
});

test('V09: extractApiErrorDetail unpacks string and object {code, message, current_version} details', () => {
  assert.equal(extractApiErrorDetail({ detail: '纯字符串错误' }), '纯字符串错误');
  assert.equal(
    extractApiErrorDetail({
      detail: { code: 'version_conflict', message: '版本已过期，请刷新后重试', current_version: 5 },
    }),
    '版本已过期，请刷新后重试',
  );
  assert.equal(
    extractApiErrorDetail({ detail: { code: 'version_required', message: '   ' } }),
    'version_required',
  );
  assert.equal(extractApiErrorDetail({ detail: '' }), null);
  assert.equal(extractApiErrorDetail(null), null);
  assert.equal(extractApiErrorDetail('not-an-object'), null);
});
