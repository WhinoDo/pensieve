import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { BoardIoMenu } from '../features/thinking/BoardIoMenu';
import {
  buildSelectedNodesContextText,
  exportGraphAsSvgOrPng,
  triggerBase64Download,
  type BoardExportFormat,
  type ReadImportFileResult,
} from '../features/thinking/boardIo';
import type { ManualAddNodeInput } from '../features/thinking/NodeActionWheel';
import { ThinkingGraphPane } from '../features/thinking/ThinkingGraphPane';
import {
  computeDeleteNodeImpact,
  EMPTY_GRAPH,
  extractPinnedPositions,
  type PinnedPositionMap,
  type Point2D,
  type ThinkingGraphState,
  type ThinkingNode,
  type ThinkingTelemetry,
} from '../features/thinking/types';

interface BoardSummaryItem {
  board_id: string;
  title: string;
  node_count: number;
  updated_at?: string;
}

interface BoardSnapshotPayload {
  mode?: 'desktop' | 'lite';
  board?: {
    board_id: string;
    title: string;
    body?: string;
  };
  boards?: BoardSummaryItem[];
  graph?: ThinkingGraphState;
  checkpoint_id?: string | null;
}

interface ExportToolPayload {
  ok?: boolean;
  filename?: string;
  mime_type?: string;
  content_base64?: string;
  content_text?: string;
}

interface ToolCallEnvelope {
  content?: Array<{ type: string; text?: string }>;
  structuredContent?: Record<string, unknown>;
  isError?: boolean;
}

const IDLE_TELEMETRY: ThinkingTelemetry = {
  phase: 'idle',
  gateMs: null,
  effort: 'low',
  thinkingMove: 'framing',
  entryMode: 'reflection',
  tokPerSec: null,
  cacheHit: false,
  fallback: false,
  gatePulseKey: 0,
  errorMessage: null,
  profileActive: false,
  activeKb: [],
};

const AUX_PANE_RESPONSE_SCHEMA = {
  '~standard': {
    version: 1 as const,
    vendor: 'pensieve',
    validate: (value: unknown) => ({ value }),
  },
};

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function parseGraph(raw: unknown): ThinkingGraphState {
  if (!isRecord(raw)) return EMPTY_GRAPH;
  const nodes = Array.isArray(raw.nodes) ? (raw.nodes as ThinkingNode[]) : [];
  const edges = Array.isArray(raw.edges) ? (raw.edges as ThinkingGraphState['edges']) : [];
  return { nodes, edges };
}

function parseBoardSummaries(raw: unknown): BoardSummaryItem[] {
  if (!Array.isArray(raw)) return [];
  const items: BoardSummaryItem[] = [];
  for (const item of raw) {
    if (!isRecord(item) || typeof item.board_id !== 'string') continue;
    items.push({
      board_id: item.board_id,
      title: typeof item.title === 'string' ? item.title : '未命名思考画板',
      node_count: typeof item.node_count === 'number' ? item.node_count : 0,
      updated_at: typeof item.updated_at === 'string' ? item.updated_at : undefined,
    });
  }
  return items;
}

function extractSnapshot(raw: unknown): BoardSnapshotPayload | null {
  if (!isRecord(raw)) return null;
  const payload: BoardSnapshotPayload = {};
  if (raw.mode === 'desktop' || raw.mode === 'lite') {
    payload.mode = raw.mode;
  }
  if (isRecord(raw.board) && typeof raw.board.board_id === 'string') {
    payload.board = {
      board_id: raw.board.board_id,
      title: typeof raw.board.title === 'string' ? raw.board.title : '未命名思考画板',
      body: typeof raw.board.body === 'string' ? raw.board.body : '',
    };
  }
  if (Array.isArray(raw.boards)) {
    payload.boards = parseBoardSummaries(raw.boards);
  }
  if (isRecord(raw.graph)) {
    payload.graph = parseGraph(raw.graph);
  }
  if (typeof raw.checkpoint_id === 'string' || raw.checkpoint_id === null) {
    payload.checkpoint_id = raw.checkpoint_id;
  }
  return payload;
}

function extractFirstSourcePath(node: ThinkingNode | null): string | null {
  if (!node) return null;
  const combined = `${node.note ?? ''}\n${node.label}`;
  const match = /(?:^|[\s(`"'【])([A-Za-z0-9_./-]+\.(?:ts|tsx|js|jsx|mjs|py|cs|go|rs|java|md|json|css|html|sql|sh))(?::(\d+))?/.exec(
    combined,
  );
  return match?.[1] ?? null;
}

function parseEnvelopeJson(result: ToolCallEnvelope): Record<string, unknown> | null {
  if (result.structuredContent && isRecord(result.structuredContent)) {
    return result.structuredContent;
  }
  const firstText = result.content?.find((block) => block.type === 'text' && typeof block.text === 'string')?.text;
  if (!firstText) return null;
  try {
    const parsed: unknown = JSON.parse(firstText);
    return isRecord(parsed) ? parsed : null;
  } catch {
    return null;
  }
}

export function McpThinkingApp() {
  const appRef = useRef<App | null>(null);
  const saveTimerRef = useRef<number | null>(null);
  const toastTimerRef = useRef<number | null>(null);

  const [connected, setConnected] = useState(false);
  const [darkTheme, setDarkTheme] = useState(false);
  const [runtimeMode, setRuntimeMode] = useState<'desktop' | 'lite'>('lite');
  const [boards, setBoards] = useState<BoardSummaryItem[]>([]);
  const [activeBoardId, setActiveBoardId] = useState<string | null>(null);
  const [activeTitle, setActiveTitle] = useState('思考画板');
  const [activeBody, setActiveBody] = useState('');
  const [graph, setGraph] = useState<ThinkingGraphState>(EMPTY_GRAPH);
  const [pinnedPositions, setPinnedPositions] = useState<PinnedPositionMap>({});
  const [hoveredNodeId, setHoveredNodeId] = useState<string | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const [collapsedNodeIds, setCollapsedNodeIds] = useState<Set<string>>(() => new Set());
  const [busy, setBusy] = useState(false);
  const [toast, setToast] = useState<string | null>(null);
  const [canUpdateContext, setCanUpdateContext] = useState(false);
  const [canSendMessage, setCanSendMessage] = useState(false);

  const graphRef = useRef<ThinkingGraphState>(graph);
  graphRef.current = graph;
  const activeBoardIdRef = useRef<string | null>(activeBoardId);
  activeBoardIdRef.current = activeBoardId;
  const activeTitleRef = useRef<string>(activeTitle);
  activeTitleRef.current = activeTitle;
  const activeBodyRef = useRef<string>(activeBody);
  activeBodyRef.current = activeBody;

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
    toastTimerRef.current = window.setTimeout(() => setToast(null), 2800);
  }, []);

  const callServerTool = useCallback(
    async (name: string, args: Record<string, unknown>): Promise<Record<string, unknown>> => {
      const app = appRef.current;
      if (!app) throw new Error('尚未连接到宿主 MCP 服务');
      const rawResult = (await app.callServerTool({
        name,
        arguments: args,
      })) as ToolCallEnvelope;
      if (rawResult.isError) {
        const errText =
          rawResult.content?.find((b) => b.type === 'text' && b.text)?.text ?? `调用 ${name} 失败`;
        throw new Error(errText);
      }
      return parseEnvelopeJson(rawResult) ?? {};
    },
    [],
  );

  const applySnapshot = useCallback((snap: BoardSnapshotPayload) => {
    if (snap.mode) setRuntimeMode(snap.mode);
    if (snap.boards) setBoards(snap.boards);
    if (snap.board) {
      activeBoardIdRef.current = snap.board.board_id;
      setActiveBoardId(snap.board.board_id);
      setActiveTitle(snap.board.title);
      if (typeof snap.board.body === 'string') setActiveBody(snap.board.body);
    }
    if (snap.graph) {
      setGraph(snap.graph);
      setPinnedPositions(extractPinnedPositions(snap.graph));
    }
  }, []);

  const refreshBoardList = useCallback(async () => {
    try {
      const res = await callServerTool('pensieve_app_list_boards', {});
      const snap = extractSnapshot(res);
      if (snap) {
        if (snap.mode) setRuntimeMode(snap.mode);
        if (snap.boards) {
          setBoards(snap.boards);
          // 首次打开且尚未收到 ontoolresult 时，优先自动加载最近有节点的画板。
          if (!activeBoardIdRef.current && snap.boards.length > 0) {
            const preferred = snap.boards.find((b) => b.node_count > 0) ?? snap.boards[0]!;
            const detailRes = await callServerTool('pensieve_app_read_board', {
              board_id: preferred.board_id,
            });
            const detailSnap = extractSnapshot(detailRes);
            if (detailSnap) applySnapshot(detailSnap);
          }
        }
      }
    } catch (err) {
      showToast(err instanceof Error ? err.message : '读取画板列表失败');
    }
  }, [applySnapshot, callServerTool, showToast]);

  const schedulePersistGraph = useCallback(
    (nextGraph: ThinkingGraphState) => {
      const bid = activeBoardIdRef.current;
      if (!bid) return;
      if (saveTimerRef.current !== null) window.clearTimeout(saveTimerRef.current);
      // Antigravity 关闭面板时不发 teardown，必须防抖即时落盘。
      saveTimerRef.current = window.setTimeout(() => {
        saveTimerRef.current = null;
        void callServerTool('pensieve_app_save_graph', {
          board_id: bid,
          title: activeTitleRef.current,
          body: activeBodyRef.current,
          graph: nextGraph,
        }).catch((err: unknown) => {
          showToast(err instanceof Error ? err.message : '自动保存失败');
        });
      }, 320);
    },
    [callServerTool, showToast],
  );

  useEffect(() => {
    const app = new App(
      { name: 'Pensieve Thinking Board', version: '0.1.0' },
      {},
    );
    appRef.current = app;

    // 必须在 connect() 之前注册通知处理器，避免丢失首帧结果。
    app.ontoolinput = () => {
      setBusy(true);
    };

    app.ontoolresult = (result) => {
      setBusy(false);
      const envelope = result as ToolCallEnvelope;
      const parsed = parseEnvelopeJson(envelope);
      const snap = extractSnapshot(parsed);
      if (snap) {
        applySnapshot(snap);
        if (!snap.boards) {
          void refreshBoardList();
        }
      }
    };

    app.onhostcontextchanged = (ctx) => {
      if (ctx.theme) {
        applyDocumentTheme(ctx.theme);
        setDarkTheme(ctx.theme === 'dark');
      }
      if (ctx.styles?.variables) {
        applyHostStyleVariables(ctx.styles.variables);
      }
    };

    void app
      .connect()
      .then(() => {
        setConnected(true);
        const ctx = app.getHostContext();
        if (ctx?.theme) {
          applyDocumentTheme(ctx.theme);
          setDarkTheme(ctx.theme === 'dark');
        }
        if (ctx?.styles?.variables) {
          applyHostStyleVariables(ctx.styles.variables);
        }
        const caps = app.getHostCapabilities();
        setCanUpdateContext(Boolean(caps?.updateModelContext));
        setCanSendMessage(Boolean(caps?.message));
        void refreshBoardList();
      })
      .catch((err: unknown) => {
        showToast(err instanceof Error ? err.message : '连接宿主失败');
      });

    return () => {
      if (saveTimerRef.current !== null) window.clearTimeout(saveTimerRef.current);
      if (toastTimerRef.current !== null) window.clearTimeout(toastTimerRef.current);
    };
  }, [applySnapshot, refreshBoardList, showToast]);

  const handleSelectBoard = useCallback(
    async (boardId: string) => {
      if (!boardId) return;
      setBusy(true);
      try {
        const res = await callServerTool('pensieve_app_read_board', { board_id: boardId });
        const snap = extractSnapshot(res);
        if (snap) applySnapshot(snap);
        setSelectedNodeId(null);
      } catch (err) {
        showToast(err instanceof Error ? err.message : '打开画板失败');
      } finally {
        setBusy(false);
      }
    },
    [applySnapshot, callServerTool, showToast],
  );

  const handleCreateBoard = useCallback(async () => {
    setBusy(true);
    try {
      const res = await callServerTool('pensieve_app_save_graph', {
        title: `思考画板 ${new Date().toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' })}`,
        body: '',
        graph: EMPTY_GRAPH,
      });
      const snap = extractSnapshot(res);
      if (snap) applySnapshot(snap);
      await refreshBoardList();
      showToast('已新建思考画板');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '新建画板失败');
    } finally {
      setBusy(false);
    }
  }, [applySnapshot, callServerTool, refreshBoardList, showToast]);

  const handlePinPosition = useCallback(
    (nodeId: string, pos: Point2D) => {
      setPinnedPositions((prev) => ({ ...prev, [nodeId]: pos }));
      setGraph((prev) => {
        const next: ThinkingGraphState = {
          nodes: prev.nodes.map((n) =>
            n.id === nodeId ? { ...n, pinned: true, x: Math.round(pos.x), y: Math.round(pos.y) } : n,
          ),
          edges: prev.edges,
        };
        schedulePersistGraph(next);
        return next;
      });
    },
    [schedulePersistGraph],
  );

  const handleUnlockPin = useCallback(
    (nodeId: string) => {
      setPinnedPositions((prev) => {
        const next = { ...prev };
        delete next[nodeId];
        return next;
      });
      setGraph((prev) => {
        const next: ThinkingGraphState = {
          nodes: prev.nodes.map((n) =>
            n.id === nodeId ? { ...n, pinned: false, x: undefined, y: undefined } : n,
          ),
          edges: prev.edges,
        };
        schedulePersistGraph(next);
        return next;
      });
    },
    [schedulePersistGraph],
  );

  const handleResetAllPins = useCallback(() => {
    setPinnedPositions({});
    setGraph((prev) => {
      if (!prev.nodes.some((n) => n.pinned)) return prev;
      const next: ThinkingGraphState = {
        nodes: prev.nodes.map((n) =>
          n.pinned ? { ...n, pinned: false, x: undefined, y: undefined } : n,
        ),
        edges: prev.edges,
      };
      schedulePersistGraph(next);
      return next;
    });
  }, [schedulePersistGraph]);

  const handleAddManualNode = useCallback(
    async (input: ManualAddNodeInput) => {
      const nid = `n_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 6)}`;
      const parentId = input.parentNodeId;
      const nextNode: ThinkingNode = {
        id: nid,
        kind: input.kind,
        label: input.label,
        parent_id: parentId,
        note: input.note,
        origin: 'node_input',
        stage: 'committed',
      };
      const nextGraph: ThinkingGraphState = {
        nodes: [...graphRef.current.nodes, nextNode],
        edges: parentId
          ? [
              ...graphRef.current.edges,
              {
                id: `e_${parentId}_${nid}`,
                from: parentId,
                to: nid,
                relation: '展开',
                edge_kind: 'tree',
              },
            ]
          : graphRef.current.edges,
      };
      setGraph(nextGraph);
      setSelectedNodeId(nid);
      schedulePersistGraph(nextGraph);
    },
    [schedulePersistGraph],
  );

  const handleDeleteNode = useCallback(
    (nodeId: string, options?: { cascade?: boolean }) => {
      const targetNode = graphRef.current.nodes.find((n) => n.id === nodeId);
      const promotedParentId = targetNode?.parent_id ?? null;
      const impact = computeDeleteNodeImpact(graphRef.current, nodeId, Boolean(options?.cascade));
      const nextNodes = graphRef.current.nodes
        .filter((n) => !impact.removedIds.has(n.id))
        .map((n) =>
          impact.promotedIds.has(n.id) ? { ...n, parent_id: promotedParentId } : n,
        );
      const nextEdges = graphRef.current.edges.filter(
        (e) => !impact.removedIds.has(e.from) && !impact.removedIds.has(e.to),
      );
      if (promotedParentId) {
        for (const pid of impact.promotedIds) {
          nextEdges.push({
            id: `e_${promotedParentId}_${pid}`,
            from: promotedParentId,
            to: pid,
            relation: '展开',
            edge_kind: 'tree',
          });
        }
      }
      const nextGraph: ThinkingGraphState = { nodes: nextNodes, edges: nextEdges };
      setGraph(nextGraph);
      setSelectedNodeId((prev) => (prev && impact.removedIds.has(prev) ? null : prev));
      schedulePersistGraph(nextGraph);
    },
    [schedulePersistGraph],
  );

  const handleImportFile = useCallback(
    async (filePayload: ReadImportFileResult) => {
      setBusy(true);
      try {
        const res = await callServerTool('pensieve_app_import_board', {
          filename: filePayload.filename,
          format: filePayload.format,
          content_text: filePayload.contentText,
          content_base64: filePayload.contentBase64,
        });
        const snap = extractSnapshot(res);
        if (snap) applySnapshot(snap);
        await refreshBoardList();
        showToast(`已导入画板「${snap?.board?.title ?? filePayload.filename}」`);
      } catch (err) {
        showToast(err instanceof Error ? err.message : '导入失败');
      } finally {
        setBusy(false);
      }
    },
    [applySnapshot, callServerTool, refreshBoardList, showToast],
  );

  const handleExportFormat = useCallback(
    async (format: BoardExportFormat, includeCandidates: boolean) => {
      if (format === 'svg' || format === 'png') {
        await exportGraphAsSvgOrPng(format, {
          graph: graphRef.current,
          title: activeTitleRef.current,
          pinnedPositions,
          includeCandidates,
          dark: darkTheme,
        });
        showToast(`已导出 ${format.toUpperCase()}`);
        return;
      }
      const bid = activeBoardIdRef.current;
      if (!bid) {
        showToast('请先保存或选择一个画板');
        return;
      }
      setBusy(true);
      try {
        const res = (await callServerTool('pensieve_app_export_board', {
          board_id: bid,
          format,
          include_candidates: includeCandidates,
        })) as ExportToolPayload;
        if (res.content_base64 && res.filename && res.mime_type) {
          triggerBase64Download(res.content_base64, res.mime_type, res.filename);
          showToast(`已导出 ${res.filename}`);
        }
      } catch (err) {
        showToast(err instanceof Error ? err.message : '导出失败');
      } finally {
        setBusy(false);
      }
    },
    [callServerTool, darkTheme, pinnedPositions, showToast],
  );

  const selectedNode = useMemo(
    () => graph.nodes.find((n) => n.id === selectedNodeId) ?? null,
    [graph.nodes, selectedNodeId],
  );

  const detectedFilePath = useMemo(() => extractFirstSourcePath(selectedNode), [selectedNode]);

  const handleAttachToConversation = useCallback(async () => {
    const app = appRef.current;
    if (!app || !canUpdateContext) return;
    const targetNodes = selectedNode ? [selectedNode] : graph.nodes.filter((n) => n.stage !== 'candidate');
    if (targetNodes.length === 0) {
      showToast('画板暂无可附加的语义卡片');
      return;
    }
    const text = buildSelectedNodesContextText(targetNodes, activeTitle);
    const label = selectedNode ? `Pensieve · ${selectedNode.label.slice(0, 18)}` : `Pensieve · ${activeTitle.slice(0, 16)}`;
    try {
      await app.updateModelContext({
        content: [
          {
            type: 'text',
            text,
            _meta: { 'com.google.antigravity/ui': { label } },
          },
        ],
      });
      showToast('已附加到对话输入框上下文');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '附加失败');
    }
  }, [activeTitle, canUpdateContext, graph.nodes, selectedNode, showToast]);

  const handleSendToAgent = useCallback(async () => {
    const app = appRef.current;
    if (!app || !canSendMessage || !selectedNode) return;
    try {
      await app.sendMessage({
        role: 'user',
        content: [
          {
            type: 'text',
            text: `请结合思考画板「${activeTitle}」中的卡片「${selectedNode.label}」继续展开推演或给出可执行方案${selectedNode.note ? `（备注：${selectedNode.note}）` : ''}。`,
          },
        ],
      });
      showToast('已发送给当前对话 Agent');
    } catch (err) {
      showToast(err instanceof Error ? err.message : '发送失败');
    }
  }, [activeTitle, canSendMessage, selectedNode, showToast]);

  const handleOpenSourceFile = useCallback(async () => {
    const app = appRef.current;
    if (!detectedFilePath) return;
    if (app) {
      try {
        await app.request(
          {
            method: 'com.google.antigravity/toggle-aux-pane',
            params: { tabType: 'fileView', uri: `file:///${detectedFilePath.replace(/^\/+/, '')}` },
          },
          AUX_PANE_RESPONSE_SCHEMA,
        );
        return;
      } catch {
        // 非 Antigravity 宿主（如 Codex）回退复制路径
      }
    }
    try {
      await navigator.clipboard.writeText(detectedFilePath);
      showToast(`已复制路径：${detectedFilePath}`);
    } catch {
      showToast(detectedFilePath);
    }
  }, [detectedFilePath, showToast]);

  return (
    <div className="mcp-shell" data-theme={darkTheme ? 'dark' : 'light'}>
      <header className="mcp-topbar">
        <div className="mcp-topbar-left">
          <select
            className="mcp-board-select"
            aria-label="切换思考画板"
            value={activeBoardId ?? ''}
            disabled={!connected || busy}
            onChange={(e) => void handleSelectBoard(e.target.value)}
          >
            {boards.length === 0 ? <option value="">{activeTitle}</option> : null}
            {boards.map((b) => (
              <option key={b.board_id} value={b.board_id}>
                {b.title} ({b.node_count})
              </option>
            ))}
          </select>
          <button
            type="button"
            className="mcp-btn"
            disabled={!connected || busy}
            title="新建独立思考画板"
            onClick={() => void handleCreateBoard()}
          >
            + 新建
          </button>
        </div>
        <div className="mcp-topbar-right">
          <BoardIoMenu
            hasNodes={graph.nodes.length > 0}
            busy={busy}
            onImportFile={connected ? handleImportFile : undefined}
            onExportFormat={connected ? handleExportFormat : undefined}
          />
          <span
            className={`mcp-mode-pill${runtimeMode === 'desktop' ? ' is-desktop' : ''}`}
            title={
              runtimeMode === 'desktop'
                ? '已连接到本地 Pensieve 桌面端主库与 SGLang 双模型'
                : '使用插件独立 SQLite 库运行，导出的 .pensieve-board.json 可随时导入桌面端'
            }
          >
            <span className="mcp-dot" />
            {runtimeMode === 'desktop' ? '桌面库' : '独立库'}
          </span>
        </div>
      </header>

      <main className="mcp-canvas-host">
        <ThinkingGraphPane
          graph={graph}
          rawText={activeBody}
          telemetry={IDLE_TELEMETRY}
          pinnedPositions={pinnedPositions}
          onPinPosition={handlePinPosition}
          onUnlockPin={handleUnlockPin}
          onResetAllPins={handleResetAllPins}
          hoveredNodeId={hoveredNodeId}
          onHoverNode={setHoveredNodeId}
          selectedNodeId={selectedNodeId}
          onClearSelection={() => setSelectedNodeId(null)}
          cursorMatchedNodeId={null}
          onSelectNode={(node) => setSelectedNodeId(node.id)}
          onAcceptGhost={(node) => setSelectedNodeId(node.id)}
          collapsedNodeIds={collapsedNodeIds}
          onToggleCollapse={(nodeId) => {
            setCollapsedNodeIds((prev) => {
              const next = new Set(prev);
              if (next.has(nodeId)) next.delete(nodeId);
              else next.add(nodeId);
              return next;
            });
          }}
          onAddManualNode={handleAddManualNode}
          onDeleteNode={handleDeleteNode}
          fullScreenStage
        />
      </main>

      {(canUpdateContext || canSendMessage || detectedFilePath) ? (
        <footer className="mcp-action-bar">
          <div className="mcp-action-bar-left">
            {selectedNode ? `已选：${selectedNode.label}` : `共 ${graph.nodes.length} 张语义卡片`}
          </div>
          <div className="mcp-topbar-right">
            {detectedFilePath ? (
              <button type="button" className="mcp-btn" onClick={() => void handleOpenSourceFile()}>
                打开 {detectedFilePath.split('/').pop()}
              </button>
            ) : null}
            {canSendMessage && selectedNode ? (
              <button type="button" className="mcp-btn" onClick={() => void handleSendToAgent()}>
                交给 Agent
              </button>
            ) : null}
            {canUpdateContext ? (
              <button
                type="button"
                className="mcp-btn is-primary"
                onClick={() => void handleAttachToConversation()}
              >
                {selectedNode ? '附加此卡到对话' : '附加图谱到对话'}
              </button>
            ) : null}
          </div>
        </footer>
      ) : null}

      {toast ? <div className="mcp-toast">{toast}</div> : null}
    </div>
  );
}
