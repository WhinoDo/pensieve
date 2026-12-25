import assert from 'node:assert/strict';
import { describe, it } from 'node:test';
import { EMPTY_GRAPH } from '../features/thinking/types.ts';
import {
  mergeDiagnosticSubtreeLocal,
  parseDiagnosticPreview,
  SAMPLE_CALL_FLOW,
  SAMPLE_GIT_DIFF,
  SAMPLE_PYTHON_TRACEBACK,
} from './diagnosticTriage.ts';
import { extractSnapshot } from './snapshot.ts';
import { extractSourceAnchorsFromText, resolveAnchorFileUri } from './sourceRefs.ts';

describe('diagnosticTriage & workspaceRoot source anchor resolution', () => {
  it('parses Python tracebacks into a pyramid subtree with exact file:line anchors', () => {
    const res = parseDiagnosticPreview(SAMPLE_PYTHON_TRACEBACK, null);
    assert.ok(res);
    assert.equal(res.diagnosticKind, 'python_traceback');
    assert.equal(res.nodes.length, 4);
    assert.equal(res.edges.length, 3);
    assert.ok(res.anchors.some((a) => a.canonical === 'server/plugins/thinking.py:1445'));
    assert.ok(res.anchors.some((a) => a.canonical === 'server/plugins/agent_api.py:623'));
  });

  it('parses unified git diffs and detects SQL LIKE / blocking / explicit any risks', () => {
    const res = parseDiagnosticPreview(SAMPLE_GIT_DIFF, 'parent_1');
    assert.ok(res);
    assert.equal(res.diagnosticKind, 'git_diff');
    assert.ok(res.riskCount >= 3);
    const root = res.nodes.find((n) => n.id === res.rootNodeId);
    assert.ok(root);
    assert.equal(root.parent_id, 'parent_1');
    assert.equal(root.dev_status, 'pitfall');
    const pitfallNodes = res.nodes.filter((n) => n.dev_status === 'pitfall' && n.id !== res.rootNodeId);
    assert.ok(pitfallNodes.length >= 2);
  });

  it('parses V8 JS stack traces and TypeScript compiler errors', () => {
    const jsRes = parseDiagnosticPreview(
      `TypeError: Cannot read properties of undefined (reading 'nodes')\n    at renderBoard (frontend/src/mcp-app/McpThinkingApp.tsx:412:19)\n    at Object.run (node_modules/react-dom/index.js:10:2)`,
    );
    assert.ok(jsRes);
    assert.equal(jsRes.diagnosticKind, 'js_stack');
    assert.ok(jsRes.anchors.some((a) => a.canonical === 'frontend/src/mcp-app/McpThinkingApp.tsx:412'));

    const tscRes = parseDiagnosticPreview(
      `frontend/src/features/thinking/checkpointBranches.ts(951,14): error TS2339: Property 'position' does not exist on type 'ThinkingNode'.`,
    );
    assert.ok(tscRes);
    assert.equal(tscRes.diagnosticKind, 'compiler_diag');
    assert.ok(tscRes.keywords.includes('TS2339'));
    assert.ok(tscRes.anchors.some((a) => a.canonical === 'frontend/src/features/thinking/checkpointBranches.ts:951'));
  });

  it('recalls matching historical pitfall cards as dashed stage=candidate nodes in local merge', () => {
    const base = {
      nodes: [
        {
          id: 'old_pit',
          kind: 'con' as const,
          dev_status: 'pitfall' as const,
          label: 'SQLite LIKE 漏加 ESCAPE 引发下划线通配符踩坑',
          parent_id: null,
          origin: 'node_input' as const,
          stage: 'committed' as const,
          note: 'server/plugins/thinking.py:1445',
        },
      ],
      edges: [],
    };
    const preview = parseDiagnosticPreview(SAMPLE_PYTHON_TRACEBACK, null)!;
    const merged = mergeDiagnosticSubtreeLocal(base, preview, true);
    assert.equal(merged.recalledCount, 1);
    const cands = merged.graph.nodes.filter((n) => n.stage === 'candidate');
    assert.equal(cands.length, 1);
    assert.equal(cands[0]?.parent_id, preview.rootNodeId);
    assert.equal(cands[0]?.origin, 'reference');
  });

  it('extracts workspace_root from snapshot and resolves relative file:line anchors to file:// URIs', () => {
    const snap = extractSnapshot({
      mode: 'desktop',
      workspace_root: '/Users/dev/Pensieve-OSS',
      graph: EMPTY_GRAPH,
    });
    assert.ok(snap);
    assert.equal(snap.workspace_root, '/Users/dev/Pensieve-OSS');

    const [anchor] = extractSourceAnchorsFromText('定位 server/plugins/thinking.py:1445-1452');
    assert.ok(anchor);
    assert.equal(resolveAnchorFileUri(anchor, null), null);
    assert.equal(
      resolveAnchorFileUri(anchor, snap.workspace_root),
      'file:///Users/dev/Pensieve-OSS/server/plugins/thinking.py#L1445-L1452',
    );
  });

  it('parses developer execution call-flow sketches into sequential causal steps, blockers, and pitfall guardrails', () => {
    const flow = parseDiagnosticPreview(SAMPLE_CALL_FLOW, null);
    assert.ok(flow);
    assert.equal(flow.diagnosticKind, 'call_flow');
    assert.ok(flow.nodes.length >= 5);
    assert.equal(flow.riskCount, 1);
    const blocker = flow.nodes.find((n) => n.dev_status === 'open');
    const pitfall = flow.nodes.find((n) => n.dev_status === 'pitfall');
    const verified = flow.nodes.find((n) => n.dev_status === 'verified');
    assert.ok(blocker && blocker.label.includes('同请求重复两次扫描'));
    assert.ok(pitfall && pitfall.label.includes('撤回或更正记忆必须 0ms'));
    assert.ok(verified && verified.label.includes('提速 6.67x'));
  });

  it('parses pytest / node test failure reports into structured failed-case blocker cards', () => {
    const pytestOut = [
      'FAILED tests/test_lite_sync.py::test_null_node_count_fallback - AssertionError: assert 0 == 7',
      'E   AssertionError: legacy board row returned 0 instead of json_array_length 7',
      'tests/test_lite_sync.py:142: AssertionError',
    ].join('\n');
    const parsed = parseDiagnosticPreview(pytestOut, null);
    assert.ok(parsed);
    assert.equal(parsed.diagnosticKind, 'test_report');
    assert.equal(parsed.riskCount, 1);
    assert.ok(parsed.anchors.some((a) => a.canonical === 'tests/test_lite_sync.py:142'));
  });
});
