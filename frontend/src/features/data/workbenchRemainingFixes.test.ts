import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import {
  ATLAS_DOC_PILL_CO_CITED,
  ATLAS_DOC_PILL_SINGLE,
  computeKnowledgeAtlasLayout,
} from '../thinking/knowledgeAtlasLayout.ts';
import type { WorkspaceKnowledgeAtlas } from '../thinking/api.ts';

test('BUG-oop3wb-R2-1/R2-3/R2-13: LiteConflictResolverModal dark-mode contrast tokens, KaTeX formula + ai_review, and initial focus management', () => {
  const css = fs.readFileSync(new URL('./lite-conflict-resolver.css', import.meta.url), 'utf8');
  const tsx = fs.readFileSync(new URL('./LiteConflictResolverModal.tsx', import.meta.url), 'utf8');

  assert.match(css, /\[data-theme='dark'\]\s*\.ps-conflict-dialog\s*\{[\s\S]*?--ps-text:/);
  assert.match(css, /\[data-theme='dark'\]\s*\.ps-conflict-dialog\s*\{[\s\S]*?--ps-text-muted:/);

  assert.match(tsx, /FormulaRenderer/);
  assert.match(tsx, /ai_review/);
  assert.match(tsx, /dialogRef/);
  assert.match(tsx, /\.focus\(/);
});

test('BUG-oop3wb-R2-15: AgentAccessPanel renders inline backtick code spans as <code> and shows explicit no-conflict empty state', () => {
  const tsx = fs.readFileSync(new URL('./AgentAccessPanel.tsx', import.meta.url), 'utf8');

  assert.match(tsx, /renderInlineCodeText/);
  assert.match(tsx, /lite-conflict-empty-state/);
  assert.match(tsx, /当前无待处理同步冲突/);
});

test('Loop 3 Atlas polish: KnowledgeAtlasModal renders FormulaRenderer in inspector and triangle co-cited doc captions do not overlap', () => {
  const atlasModalTsx = fs.readFileSync(
    new URL('../thinking/KnowledgeAtlasModal.tsx', import.meta.url),
    'utf8',
  );
  assert.match(atlasModalTsx, /FormulaRenderer/);
  assert.doesNotMatch(atlasModalTsx, /<code className="ka-latex-code">\{hl\.latex\}<\/code>/);

  const sampleAtlas: WorkspaceKnowledgeAtlas = {
    summary: {
      total_hubs: 3,
      board_hubs: 3,
      diary_hubs: 0,
      total_cards: 15,
      total_conclusions: 3,
      total_open_issues: 2,
      total_formulas: 2,
      cited_doc_count: 2,
      co_cited_doc_count: 2,
      bridge_edge_count: 2,
      isolated_hub_count: 0,
    },
    hubs: [
      {
        hub_id: 'b1',
        hub_kind: 'board',
        board_id: 'b1',
        diary_date: null,
        title: '前缀树缓存与淘汰边界推演',
        preview: '探索双模型 KV Cache 前缀对齐',
        route: '/write?board=b1',
        updated_at: '2026-12-27T00:00:00Z',
        archived: false,
        node_count: 5,
        edge_count: 4,
        conclusion_count: 1,
        issue_count: 1,
        open_issue_count: 1,
        formula_count: 1,
        cited_doc_count: 2,
        shared_bridge_count: 2,
        concepts: ['RadixAttention'],
        highlights: [],
        cited_docs: [
          { doc_id: 'doc-left', title: 'SGLang RadixAttention 前缀树缓存架构论文', kb_mode: 'context', node_id: 'n1', route: '/write?board=b1' },
          { doc_id: 'doc-right', title: '双模型显存边界与多源证据切片 Unicode 规范', kb_mode: 'context', node_id: 'n1', route: '/write?board=b1' },
        ],
      },
      {
        hub_id: 'b2',
        hub_kind: 'board',
        board_id: 'b2',
        diary_date: null,
        title: '显存驻留水位上界推导',
        preview: '推导双模型显存水位上界',
        route: '/write?board=b2',
        updated_at: '2026-12-27T00:00:00Z',
        archived: false,
        node_count: 5,
        edge_count: 4,
        conclusion_count: 1,
        issue_count: 0,
        open_issue_count: 0,
        formula_count: 1,
        cited_doc_count: 1,
        shared_bridge_count: 1,
        concepts: ['VRAM'],
        highlights: [],
        cited_docs: [
          { doc_id: 'doc-right', title: '双模型显存边界与多源证据切片 Unicode 规范', kb_mode: 'context', node_id: 'n2', route: '/write?board=b2' },
        ],
      },
      {
        hub_id: 'b3',
        hub_kind: 'board',
        board_id: 'b3',
        diary_date: null,
        title: '离线副库三路无损合流',
        preview: '无损合流离线副库画板',
        route: '/write?board=b3',
        updated_at: '2026-12-27T00:00:00Z',
        archived: false,
        node_count: 5,
        edge_count: 4,
        conclusion_count: 1,
        issue_count: 1,
        open_issue_count: 1,
        formula_count: 0,
        cited_doc_count: 1,
        shared_bridge_count: 1,
        concepts: ['CAS'],
        highlights: [],
        cited_docs: [
          { doc_id: 'doc-left', title: 'SGLang RadixAttention 前缀树缓存架构论文', kb_mode: 'context', node_id: 'n3', route: '/write?board=b3' },
        ],
      },
    ],
    documents: [
      {
        doc_id: 'doc-left',
        title: 'SGLang RadixAttention 前缀树缓存架构论文',
        source_kind: 'paste',
        kb_mode: 'context',
        cited_hub_count: 2,
        is_co_cited: true,
        citations: [
          { hub_id: 'b1', hub_kind: 'board', hub_title: '前缀树缓存与淘汰边界推演', node_id: 'n1', node_label: 'n1', anchor_quote: '', route: '/write?board=b1' },
          { hub_id: 'b3', hub_kind: 'board', hub_title: '离线副库三路无损合流', node_id: 'n3', node_label: 'n3', anchor_quote: '', route: '/write?board=b3' },
        ],
      },
      {
        doc_id: 'doc-right',
        title: '双模型显存边界与多源证据切片 Unicode 规范',
        source_kind: 'paste',
        kb_mode: 'context',
        cited_hub_count: 2,
        is_co_cited: true,
        citations: [
          { hub_id: 'b1', hub_kind: 'board', hub_title: '前缀树缓存与淘汰边界推演', node_id: 'n1', node_label: 'n1', anchor_quote: '', route: '/write?board=b1' },
          { hub_id: 'b2', hub_kind: 'board', hub_title: '显存驻留水位上界推导', node_id: 'n2', node_label: 'n2', anchor_quote: '', route: '/write?board=b2' },
        ],
      },
    ],
    bridges: [
      {
        edge_id: 'e-1-3',
        source_hub_id: 'b1',
        target_hub_id: 'b3',
        bridge_kind: 'co_citation',
        weight: 2,
        shared_doc_ids: ['doc-left'],
        shared_doc_titles: ['SGLang RadixAttention 前缀树缓存架构论文'],
        shared_concepts: [],
      },
      {
        edge_id: 'e-1-2',
        source_hub_id: 'b1',
        target_hub_id: 'b2',
        bridge_kind: 'co_citation',
        weight: 2,
        shared_doc_ids: ['doc-right'],
        shared_doc_titles: ['双模型显存边界与多源证据切片 Unicode 规范'],
        shared_concepts: [],
      },
    ],
  };

  const layout = computeKnowledgeAtlasLayout(sampleAtlas);
  assert.equal(layout.docs.length, 2);
  const [d1, d2] = layout.docs;
  assert.ok(d1 && d2);

  const captionBox = (d: typeof d1) => {
    const pill = d.doc.is_co_cited ? ATLAS_DOC_PILL_CO_CITED : ATLAS_DOC_PILL_SINGLE;
    const captionW = 168;
    const captionH = 16;
    const cy = d.y + (d.labelPlacement === 'above' ? -(pill.h / 2 + 12) : pill.h / 2 + 13);
    return {
      left: d.x - captionW / 2,
      right: d.x + captionW / 2,
      top: cy - captionH / 2,
      bottom: cy + captionH / 2,
    };
  };

  const box1 = captionBox(d1);
  const box2 = captionBox(d2);
  const overlapX = Math.min(box1.right, box2.right) - Math.max(box1.left, box2.left);
  const overlapY = Math.min(box1.bottom, box2.bottom) - Math.max(box1.top, box2.top);
  assert.equal(
    overlapX > 0 && overlapY > 0,
    false,
    `Expected zero caption overlap between co-cited docs, got overlapX=${overlapX}, overlapY=${overlapY}`,
  );
});
