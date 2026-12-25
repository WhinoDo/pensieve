import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import {
  extractBoardPortalLinks,
  inspectSubtreeStats,
  stripPortalMarkersFromNote,
} from './subtreePortal.ts';
import type { ThinkingGraphState } from './types.ts';

describe('subtreePortal — 桌面端大型知识图谱子树拆分统计与双向跨画板传送门解析', () => {
  it('inspectSubtreeStats counts reachable descendants, internal edges, formulas, and attached references accurately', () => {
    const graph: ThinkingGraphState = {
      nodes: [
        { id: 'root', kind: 'issue', label: '大型系统总架构', parent_id: null },
        { id: 'sub_root', kind: 'issue', label: 'RadixAttention 前缀缓存子专题', parent_id: 'root' },
        {
          id: 'sub_f1',
          kind: 'formula',
          label: '树状前缀命中率定理',
          latex: 'H = \\frac{|P \\cap T|}{|Q|}',
          parent_id: 'sub_root',
          ref_doc_ids: ['doc-radix'],
        },
        {
          id: 'sub_c1',
          kind: 'con',
          label: '旁路未确认 RAG 严禁拼入根提示词',
          parent_id: 'sub_root',
        },
        { id: 'other_branch', kind: 'fact', label: '另一条无关分支', parent_id: 'root' },
      ],
      edges: [
        { id: 'e1', from: 'root', to: 'sub_root', relation: '展开' },
        { id: 'e2', from: 'sub_root', to: 'sub_f1', relation: '定理' },
        { id: 'e3', from: 'sub_root', to: 'sub_c1', relation: '护栏' },
        { id: 'e4', from: 'root', to: 'other_branch', relation: '展开' },
      ],
    };

    const stats = inspectSubtreeStats(graph, 'sub_root', [
      {
        bind_id: 'b1',
        diary_id: 'board-main123',
        node_id: 'sub_c1',
        doc_id: 'doc-guard',
        role: 'attached_ref',
        title: '旁路隔离规范',
        chars: 1200,
        chunk_count: 4,
        summary_text: '',
        outline: [],
        anchor_quote: null,
        anchor_start: null,
        anchor_end: null,
        created_at: '2026-12-25T00:00:00Z',
      },
    ]);

    assert.equal(stats.nodeCount, 3);
    assert.equal(stats.descendantCount, 2);
    assert.equal(stats.edgeCount, 2);
    assert.equal(stats.formulaCount, 1);
    assert.equal(stats.refDocCount, 2);
    assert.equal(stats.openIssueCount, 1);
    assert.deepEqual(stats.subtreeIds, ['sub_root', 'sub_f1', 'sub_c1']);
  });

  it('extractBoardPortalLinks parses child-board and parent-board/diary back-portals and strips raw protocol tokens', () => {
    const childNote = '[↗ 子画板 board:board-abc123def456] 已收纳 14 张卡片 · 2 篇文献';
    const childLinks = extractBoardPortalLinks(childNote);
    assert.equal(childLinks.length, 1);
    assert.equal(childLinks[0]?.direction, 'to_child');
    assert.equal(childLinks[0]?.targetBoardId, 'board-abc123def456');
    assert.equal(childLinks[0]?.route, '/write?board=board-abc123def456');
    assert.equal(stripPortalMarkersFromNote(childNote), '已收纳 14 张卡片 · 2 篇文献');

    const backNote =
      '[portal:source=board-parent999&focus=sub_root] ↖ 源自父画板《大型系统总架构》\n原始卡片补充备注';
    const backLinks = extractBoardPortalLinks(backNote);
    assert.equal(backLinks.length, 1);
    assert.equal(backLinks[0]?.direction, 'to_parent');
    assert.equal(backLinks[0]?.route, '/write?board=board-parent999&focus_node=sub_root');
    assert.ok(stripPortalMarkersFromNote(backNote).includes('↖ 源自父画板《大型系统总架构》'));

    const diaryBack = '[portal:source=diary-2026-12-25&focus=n_42] ↖ 源自日记图谱';
    const diaryLinks = extractBoardPortalLinks(diaryBack);
    assert.equal(diaryLinks.length, 1);
    assert.equal(diaryLinks[0]?.route, '/write?date=2026-12-25&focus_node=n_42');
  });
});
