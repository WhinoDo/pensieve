import assert from 'node:assert/strict';
import test from 'node:test';
import { applyGraphDeletionUndo, diffGraphDeletion } from './deleteUndo.ts';
import { applyGraphOpClient, type ThinkingEdge, type ThinkingGraphState, type ThinkingNode } from './types.ts';

function node(id: string, parent: string | null, kind: ThinkingNode['kind'] = 'fact'): ThinkingNode {
  return { id, kind, label: `卡片 ${id}`, parent_id: parent };
}

function edge(from: string, to: string): ThinkingEdge {
  return { id: `e_${from}_${to}`, from, to, relation: '' };
}

// root → a → (a1, a2)；root → b
const GRAPH: ThinkingGraphState = {
  nodes: [node('root', null, 'issue'), node('a', 'root'), node('a1', 'a'), node('a2', 'a'), node('b', 'root')],
  edges: [edge('root', 'a'), edge('a', 'a1'), edge('a', 'a2'), edge('root', 'b')],
};

const sortEdges = (edges: ThinkingEdge[]) => [...edges].sort((x, y) => x.id.localeCompare(y.id));

test('非级联删除（子卡上移）撤销后父子关系与连线完全复原', () => {
  const next = applyGraphOpClient(GRAPH, { op: 'remove_node', id: 'a', cascade: false }, 0);
  assert.equal(next.nodes.find((n) => n.id === 'a1')?.parent_id, 'root');
  const patch = diffGraphDeletion(GRAPH, next);
  assert.deepEqual(patch.removedNodes.map((r) => r.node.id), ['a']);
  assert.equal(patch.reparented.length, 2);

  const restored = applyGraphDeletionUndo(next, patch);
  assert.deepEqual(restored.nodes, GRAPH.nodes);
  assert.deepEqual(sortEdges(restored.edges), sortEdges(GRAPH.edges));
});

test('级联删除撤销后整棵子树按原顺序放回', () => {
  const next = applyGraphOpClient(GRAPH, { op: 'remove_node', id: 'a', cascade: true }, 0);
  assert.deepEqual(next.nodes.map((n) => n.id), ['root', 'b']);
  const restored = applyGraphDeletionUndo(next, diffGraphDeletion(GRAPH, next));
  assert.deepEqual(restored.nodes.map((n) => n.id), ['root', 'a', 'a1', 'a2', 'b']);
  assert.deepEqual(sortEdges(restored.edges), sortEdges(GRAPH.edges));
});

test('撤销只反向套用删除差异，删除后新长出的卡片与连线保留', () => {
  const next = applyGraphOpClient(GRAPH, { op: 'remove_node', id: 'b', cascade: false }, 0);
  const patch = diffGraphDeletion(GRAPH, next);
  const grown: ThinkingGraphState = {
    nodes: [...next.nodes, node('c', 'root', 'option')],
    edges: [...next.edges, edge('root', 'c')],
  };
  const restored = applyGraphDeletionUndo(grown, patch);
  assert.deepEqual(restored.nodes.map((n) => n.id), ['root', 'a', 'a1', 'a2', 'b', 'c']);
  assert.ok(restored.edges.some((e) => e.id === 'e_root_c'));
  assert.ok(restored.edges.some((e) => e.id === 'e_root_b'));
});

test('删除后父节点已被其他操作改挂时，撤销不覆盖新的父子关系；悬空连线不恢复', () => {
  const next = applyGraphOpClient(GRAPH, { op: 'remove_node', id: 'a', cascade: false }, 0);
  const patch = diffGraphDeletion(GRAPH, next);
  const moved: ThinkingGraphState = {
    nodes: next.nodes.filter((n) => n.id !== 'a2').map((n) => (n.id === 'a1' ? { ...n, parent_id: 'b' } : n)),
    edges: next.edges.filter((e) => e.to !== 'a2'),
  };
  const restored = applyGraphDeletionUndo(moved, patch);
  assert.equal(restored.nodes.find((n) => n.id === 'a1')?.parent_id, 'b');
  assert.ok(!restored.edges.some((e) => e.to === 'a2'));
});
