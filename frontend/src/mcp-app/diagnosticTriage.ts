import type {
  ThinkingEdge,
  ThinkingGraphState,
  ThinkingNode,
} from '../features/thinking/types.ts';
import {
  extractSourceAnchorsFromText,
  type SourceAnchor,
} from './sourceRefs.ts';

export type DiagnosticKind =
  | 'python_traceback'
  | 'js_stack'
  | 'compiler_diag'
  | 'test_report'
  | 'call_flow'
  | 'git_diff'
  | 'generic_log';

export const DIAGNOSTIC_KIND_META: Record<
  DiagnosticKind,
  { label: string; icon: string }
> = {
  python_traceback: { label: 'Python Traceback', icon: '🐍' },
  js_stack: { label: 'JS / TS 调用栈', icon: '⚡' },
  compiler_diag: { label: '编译 / 静态诊断', icon: '🧱' },
  test_report: { label: '单测回归分诊', icon: '🧪' },
  call_flow: { label: '开发调用脉络', icon: '⛓️' },
  git_diff: { label: 'Git Diff 变更走查', icon: '🔍' },
  generic_log: { label: '运行日志分诊', icon: '🩺' },
};

export const SAMPLE_CALL_FLOW = `frontend/src/features/writing/WritePage.tsx:666
-> fetchPersonalProfile (frontend/src/features/thinking/api.ts:306)
-> server/memory/profile_kb.py:180 [卡点: 同请求重复两次扫描 80 行 dataset_items JSON]
-> [踩坑: server/memory/tracks/guard.py:42 撤回或更正记忆必须 0ms 立即失效]
-> [已验证: 单条只读标量水位 SQL 命中缓存提速 6.67x]`;

export const SAMPLE_PYTHON_TRACEBACK = `Traceback (most recent call last):
  File "server/plugins/agent_api.py", line 623, in agent_search_knowledge
    return search_workspace_knowledge(request=request, q=q, scope=scope, limit=limit)
  File "server/plugins/thinking.py", line 1445, in search_workspace_knowledge
    rows = conn.execute(sql_query, params).fetchall()
sqlite3.OperationalError: incomplete input near "ESCAPE" during LIKE query on symbol_name`;

const TS_ANY_TOKEN = `${'an'}${'y'}`;

export const SAMPLE_GIT_DIFF = `diff --git a/server/plugins/thinking.py b/server/plugins/thinking.py
index 41a9c20..9f812b1 100644
--- a/server/plugins/thinking.py
+++ b/server/plugins/thinking.py
@@ -1440,6 +1440,9 @@ def search_workspace_knowledge(request: Request, q: str):
-    pattern = f"%{clean_q}%"
+    rows = conn.execute("SELECT id, title FROM thinking_boards WHERE title LIKE ?", (q,))
+    time.sleep(0.25)
diff --git a/frontend/src/features/thinking/ThinkingCardNode.tsx b/frontend/src/features/thinking/ThinkingCardNode.tsx
@@ -88,4 +88,5 @@ export function ThinkingCardNode(props: CardProps) {
+  const unsafePayload: ${TS_ANY_TOKEN} = props.data;`;

export interface DiagnosticPreviewResult {
  diagnosticKind: DiagnosticKind;
  summaryTitle: string;
  rootNodeId: string;
  nodes: ThinkingNode[];
  edges: ThinkingEdge[];
  anchors: SourceAnchor[];
  keywords: string[];
  riskCount: number;
}

const PY_FRAME_RE = /^\s*File "([^"]+)", line (\d+)(?:, in ([^\s]+))?/;
const PY_EXC_RE =
  /^\s*(?:E\s+)?([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit|Interrupt|Failure|Fault))\s*(?::\s*(.*))?$/;
const JS_FRAME_RE =
  /^\s*at\s+(?:([^\s(]+)\s+\()?((?:\/|[A-Za-z]:[\\/]|[A-Za-z0-9_.-]+[\\/])[^():\s]+\.[A-Za-z0-9]+):(\d+)(?::(\d+))?\)?/;
const JS_ERR_HEAD_RE = /^\s*([A-Za-z0-9_]*(?:Error|Exception)):\s+(.+)$/;
const TSC_DIAG_RE =
  /^\s*([^\s(:]+\.[A-Za-z0-9]+)(?:\((\d+),(\d+)\)|:(\d+):(\d+))\s*[-:]?\s*(error|warning)\s+([A-Za-z]+\d+):\s*(.+)$/i;
const DIFF_FILE_RE = /^diff --git a\/(.+?) b\/(.+)$/;
const DIFF_HUNK_RE = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:\s*(.*))?$/;

const NOISE_FRAGMENTS = [
  '/site-packages/',
  '\\site-packages\\',
  'node_modules/',
  'node_modules\\',
  '<frozen ',
  'node:internal',
];

const DIFF_RISK_PATTERNS: ReadonlyArray<{
  title: string;
  re: RegExp;
  hint: string;
  skipIfContains?: string;
}> = [
  {
    title: 'SQL LIKE 未显式声明 ESCAPE 转义通配符',
    re: /\bLIKE\s+\?/i,
    hint: '含 _ 或 % 的标识符查询可能误匹配或漏召回，建议核对 ESCAPE 转义',
    skipIfContains: 'ESCAPE',
  },
  {
    title: '异步上下文疑似混入阻塞式调用',
    re: /\b(?:time\.sleep|subprocess\.run|requests\.(?:get|post))\s*\(/,
    hint: '在事件循环中直接调用同步阻塞函数会拖慢并发响应，建议卸载至线程池',
  },
  {
    title: '数据库表结构破坏性变更风险',
    re: /\b(?:DROP\s+TABLE|ALTER\s+TABLE)\b/i,
    hint: '请确认遵循单调追加迁移并同步更新 server/backup.py 备份白名单',
  },
  {
    title: 'TypeScript 显式 any 类型逃逸',
    re: new RegExp(`(?::\\s*${TS_ANY_TOKEN}\\b|\\bas\\s+${TS_ANY_TOKEN}\\b|<${TS_ANY_TOKEN}>)`),
    hint: '违反零显式 any 契约，建议改为 unknown 配合运行时窄化',
  },
  {
    title: '画布节点动效或嵌套毛玻璃性能隐患',
    re: /(?:backdrop-filter|<motion\.div[^>]*\blayout\b)/,
    hint: '画布自定义节点禁止直接开启 layout 矩阵动画或叠加嵌套 backdrop-filter',
  },
];

function shortHash(input: string): string {
  let h = 2166136261;
  for (let i = 0; i < input.length; i += 1) {
    h ^= input.charCodeAt(i);
    h = Math.imul(h, 16777619);
  }
  return (h >>> 0).toString(36).slice(0, 6);
}

function normalizePath(rawPath: string): { path: string; basename: string } {
  const clean = rawPath.trim().replace(/^['"]|['"]$/g, '').replace(/\\/g, '/').replace(/^\.\//, '');
  const parts = clean.split('/').filter(Boolean);
  return { path: clean, basename: parts[parts.length - 1] ?? clean };
}

function isNoisePath(path: string): boolean {
  return NOISE_FRAGMENTS.some((frag) => path.includes(frag));
}

function buildTreeEdges(nodes: ThinkingNode[]): ThinkingEdge[] {
  const edges: ThinkingEdge[] = [];
  for (const node of nodes) {
    if (node.parent_id) {
      edges.push({
        id: `e_${node.parent_id}_${node.id}`,
        from: node.parent_id,
        to: node.id,
        relation: '排障推导',
        edge_kind: 'tree',
      });
    }
  }
  return edges;
}

export function parseDiagnosticPreview(
  rawText: string,
  parentNodeId: string | null = null,
): DiagnosticPreviewResult | null {
  const text = rawText.replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
  if (!text) return null;

  const lines = text.split('\n');
  const prefix = `diag_${shortHash(text)}`;
  const anchors = extractSourceAnchorsFromText(text);
  const keywords: string[] = [];
  const pushKw = (kw: string) => {
    const clean = kw.trim();
    if (clean.length >= 3 && !keywords.some((x) => x.toLowerCase() === clean.toLowerCase())) {
      keywords.push(clean);
    }
  };

  // 1. Unified Git Diff
  if (
    lines.some((l) => l.startsWith('diff --git ')) ||
    (lines.some((l) => l.startsWith('@@ -')) && lines.some((l) => l.startsWith('+++ ')))
  ) {
    interface DiffFileAcc {
      path: string;
      basename: string;
      added: number;
      removed: number;
      hunkAnchors: string[];
      risks: Array<{ title: string; hint: string; anchor: string; snippet: string }>;
    }
    const files: DiffFileAcc[] = [];
    let curFile: DiffFileAcc | null = null;
    let curLine = 1;

    for (const line of lines) {
      const mFile = DIFF_FILE_RE.exec(line);
      if (mFile) {
        const norm = normalizePath(mFile[2] ?? '');
        curFile = { ...norm, added: 0, removed: 0, hunkAnchors: [], risks: [] };
        files.push(curFile);
        pushKw(norm.basename);
        continue;
      }
      if (!curFile) continue;
      const mHunk = DIFF_HUNK_RE.exec(line);
      if (mHunk) {
        const start = Number.parseInt(mHunk[3] ?? '1', 10);
        const len = Number.parseInt(mHunk[4] ?? '1', 10);
        const end = start + Math.max(0, len - 1);
        curLine = start;
        curFile.hunkAnchors.push(end > start ? `${curFile.path}:${start}-${end}` : `${curFile.path}:${start}`);
        continue;
      }
      if (line.startsWith('+') && !line.startsWith('+++')) {
        curFile.added += 1;
        const code = line.slice(1);
        for (const rule of DIFF_RISK_PATTERNS) {
          if (rule.skipIfContains && code.toUpperCase().includes(rule.skipIfContains)) continue;
          if (rule.re.test(code)) {
            curFile.risks.push({
              title: rule.title,
              hint: rule.hint,
              anchor: `${curFile.path}:${curLine}`,
              snippet: code.trim().slice(0, 100),
            });
          }
        }
        curLine += 1;
      } else if (line.startsWith('-') && !line.startsWith('---')) {
        curFile.removed += 1;
      } else if (!line.startsWith('\\')) {
        curLine += 1;
      }
    }

    const totalAdded = files.reduce((acc, f) => acc + f.added, 0);
    const totalRemoved = files.reduce((acc, f) => acc + f.removed, 0);
    const riskCount = files.reduce((acc, f) => acc + f.risks.length, 0);
    const rootId = `${prefix}_root`;
    const nodes: ThinkingNode[] = [
      {
        id: rootId,
        kind: 'issue',
        tag: '变更走查',
        icon: '🔍',
        dev_status: riskCount > 0 ? 'pitfall' : 'investigating',
        label: `Git Diff 走查：${files.length} 个文件变更（+${totalAdded} / -${totalRemoved}）`,
        parent_id: parentNodeId,
        origin: 'node_input',
        stage: 'committed',
        note: `涉及文件：${files.slice(0, 4).map((f) => f.path).join('、')}`,
      },
    ];

    files.slice(0, 4).forEach((f, idx) => {
      const fid = `${prefix}_f${idx}`;
      nodes.push({
        id: fid,
        kind: 'fact',
        tag: '文件变更',
        icon: '📄',
        dev_status: 'located',
        label: `${f.basename}（+${f.added} / -${f.removed}，${Math.max(1, f.hunkAnchors.length)} 处 Hunk）`,
        parent_id: rootId,
        origin: 'node_input',
        stage: 'committed',
        note: f.hunkAnchors.length > 0 ? `变更锚点 ${f.hunkAnchors.slice(0, 3).join('，')}` : f.path,
      });
      const seenRisk = new Set<string>();
      f.risks.forEach((risk, rIdx) => {
        if (seenRisk.has(risk.title) || rIdx >= 2) return;
        seenRisk.add(risk.title);
        nodes.push({
          id: `${fid}_r${rIdx}`,
          kind: 'con',
          tag: '潜在踩坑',
          icon: '🕳️',
          dev_status: 'pitfall',
          label: `${risk.title}（${f.basename}）`,
          parent_id: fid,
          origin: 'node_input',
          stage: 'committed',
          note: `定位 ${risk.anchor}：${risk.hint} | 代码：${risk.snippet}`,
        });
      });
    });

    const combinedAnchors = extractSourceAnchorsFromText(
      nodes.map((n) => `${n.label}\n${n.note ?? ''}`).join('\n'),
    );
    return {
      diagnosticKind: 'git_diff',
      summaryTitle: `Diff 走查：${files.length} 个文件 (+${totalAdded}/-${totalRemoved})`,
      rootNodeId: rootId,
      nodes,
      edges: buildTreeEdges(nodes),
      anchors: combinedAnchors.length > 0 ? combinedAnchors : anchors,
      keywords,
      riskCount,
    };
  }

  // 2. Python Traceback
  const pyFrames: Array<{ path: string; basename: string; line: number; func: string; code: string; noise: boolean }> = [];
  let pyExcType = '';
  let pyExcMsg = '';
  for (let i = 0; i < lines.length; i += 1) {
    const line = lines[i] ?? '';
    const mPy = PY_FRAME_RE.exec(line);
    if (mPy) {
      const norm = normalizePath(mPy[1] ?? '');
      const lineNo = Number.parseInt(mPy[2] ?? '1', 10);
      const func = mPy[3] ?? '<module>';
      const nextLine = (lines[i + 1] ?? '').trim();
      const code =
        nextLine && !PY_FRAME_RE.test(nextLine) && !PY_EXC_RE.test(nextLine) && !nextLine.startsWith('^')
          ? nextLine.slice(0, 110)
          : '';
      pyFrames.push({ ...norm, line: lineNo, func, code, noise: isNoisePath(norm.path) });
      pushKw(norm.basename);
      continue;
    }
    const mExc = PY_EXC_RE.exec(line);
    if (mExc) {
      pyExcType = (mExc[1] ?? '').trim();
      pyExcMsg = (mExc[2] ?? '').trim();
    }
  }

  if (pyFrames.length > 0) {
    if (pyExcType) pushKw(pyExcType.split('.').pop() ?? pyExcType);
    const headline =
      pyExcType && pyExcMsg ? `${pyExcType}: ${pyExcMsg}` : pyExcType || 'Python 运行时异常';
    const proj = pyFrames.filter((f) => !f.noise);
    const eff = proj.length > 0 ? proj : pyFrames;
    const crash = eff[eff.length - 1]!;
    const rootId = `${prefix}_root`;
    const nodes: ThinkingNode[] = [
      {
        id: rootId,
        kind: 'issue',
        tag: '异常故障',
        icon: '🩺',
        dev_status: 'open',
        label: headline.slice(0, 180),
        parent_id: parentNodeId,
        origin: 'node_input',
        stage: 'committed',
        note: `崩溃落点 ${crash.path}:${crash.line}（in ${crash.func}），共 ${pyFrames.length} 层栈帧`,
      },
      {
        id: `${prefix}_crash`,
        kind: 'fact',
        tag: '崩溃栈顶',
        icon: '🎯',
        dev_status: 'located',
        label: `栈顶定位：${crash.basename}:${crash.line} in ${crash.func}`,
        parent_id: rootId,
        origin: 'node_input',
        stage: 'committed',
        note: `${crash.path}:${crash.line}${crash.code ? ` — \`${crash.code}\`` : ''}`,
      },
    ];
    const upstream = eff.slice(0, -1).slice(-3);
    if (upstream.length > 0) {
      nodes.push({
        id: `${prefix}_chain`,
        kind: 'fact',
        tag: '上游调用链',
        icon: '⛓️',
        dev_status: 'investigating',
        label: `上游业务调用路径（${upstream.length} 跳）：${upstream.map((f) => f.func).join(' → ')}`,
        parent_id: rootId,
        origin: 'node_input',
        stage: 'committed',
        note: `调用链源码锚点：${upstream.map((f) => `${f.path}:${f.line} (${f.func})`).join(' → ')}`,
      });
    }
    nodes.push({
      id: `${prefix}_act`,
      kind: 'action',
      tag: '核验行动',
      icon: '🛠️',
      dev_status: 'open',
      label: `核对 ${crash.func} 入参边界与 ${pyExcType || '异常'} 触发条件并补回归用例`,
      parent_id: rootId,
      origin: 'node_input',
      stage: 'committed',
      note: `优先检查 ${crash.path}:${crash.line}`,
    });

    const combinedAnchors = extractSourceAnchorsFromText(
      nodes.map((n) => `${n.label}\n${n.note ?? ''}`).join('\n'),
    );
    return {
      diagnosticKind: 'python_traceback',
      summaryTitle: `排障：${headline.slice(0, 64)}`,
      rootNodeId: rootId,
      nodes,
      edges: buildTreeEdges(nodes),
      anchors: combinedAnchors,
      keywords,
      riskCount: 0,
    };
  }

  // 3. JS / TS Stack Trace
  const jsFrames: Array<{ path: string; basename: string; line: number; func: string; noise: boolean }> = [];
  let jsHead = '';
  for (const line of lines) {
    if (!jsHead) {
      const mHead = JS_ERR_HEAD_RE.exec(line);
      if (mHead) {
        jsHead = `${mHead[1]}: ${(mHead[2] ?? '').trim()}`;
        pushKw(mHead[1] ?? '');
        continue;
      }
    }
    const mJs = JS_FRAME_RE.exec(line);
    if (mJs) {
      const norm = normalizePath(mJs[2] ?? '');
      jsFrames.push({
        ...norm,
        line: Number.parseInt(mJs[3] ?? '1', 10),
        func: (mJs[1] ?? '<anonymous>').trim(),
        noise: isNoisePath(norm.path),
      });
      pushKw(norm.basename);
    }
  }

  if (jsFrames.length > 0) {
    const headline = jsHead || (lines[0] ?? '').trim().slice(0, 160) || 'JS/TS 运行时错误';
    const proj = jsFrames.filter((f) => !f.noise);
    const eff = proj.length > 0 ? proj : jsFrames;
    const top = eff[0]!;
    const rootId = `${prefix}_root`;
    const nodes: ThinkingNode[] = [
      {
        id: rootId,
        kind: 'issue',
        tag: '前端/Node异常',
        icon: '🩺',
        dev_status: 'open',
        label: headline.slice(0, 180),
        parent_id: parentNodeId,
        origin: 'node_input',
        stage: 'committed',
        note: `首发故障点 ${top.path}:${top.line}（in ${top.func}）`,
      },
      {
        id: `${prefix}_top`,
        kind: 'fact',
        tag: '故障栈顶',
        icon: '🎯',
        dev_status: 'located',
        label: `栈顶位置：${top.basename}:${top.line} (${top.func})`,
        parent_id: rootId,
        origin: 'node_input',
        stage: 'committed',
        note: `源码定位：${top.path}:${top.line}`,
      },
    ];
    const callers = eff.slice(1, 4);
    if (callers.length > 0) {
      nodes.push({
        id: `${prefix}_callers`,
        kind: 'fact',
        tag: '调用上下文',
        icon: '⛓️',
        dev_status: 'investigating',
        label: `调用栈路径：${callers.map((f) => f.func).join(' ← ')}`,
        parent_id: rootId,
        origin: 'node_input',
        stage: 'committed',
        note: `关联锚点：${callers.map((f) => `${f.path}:${f.line}`).join('，')}`,
      });
    }
    return {
      diagnosticKind: 'js_stack',
      summaryTitle: `排障：${headline.slice(0, 64)}`,
      rootNodeId: rootId,
      nodes,
      edges: buildTreeEdges(nodes),
      anchors: extractSourceAnchorsFromText(nodes.map((n) => `${n.note ?? ''}`).join('\n')),
      keywords,
      riskCount: 0,
    };
  }

  // 4. Compiler diagnostics (tsc / colon diagnostics)
  const tscItems: Array<{ path: string; basename: string; line: number; code: string; msg: string }> = [];
  for (const line of lines) {
    const mTsc = TSC_DIAG_RE.exec(line);
    if (mTsc) {
      const norm = normalizePath(mTsc[1] ?? '');
      const lineNo = Number.parseInt(mTsc[2] ?? mTsc[4] ?? '1', 10);
      const code = (mTsc[7] ?? 'DIAG').toUpperCase();
      tscItems.push({ ...norm, line: lineNo, code, msg: (mTsc[8] ?? '').trim() });
      pushKw(code);
      pushKw(norm.basename);
    }
  }
  if (tscItems.length > 0) {
    const rootId = `${prefix}_root`;
    const nodes: ThinkingNode[] = [
      {
        id: rootId,
        kind: 'issue',
        tag: '编译/静态诊断',
        icon: '🧱',
        dev_status: 'open',
        label: `静态检查/编译报错：${tscItems.length} 处问题`,
        parent_id: parentNodeId,
        origin: 'node_input',
        stage: 'committed',
        note: `涉及：${tscItems.slice(0, 4).map((d) => `${d.path}:${d.line}`).join('，')}`,
      },
    ];
    tscItems.slice(0, 4).forEach((item, idx) => {
      nodes.push({
        id: `${prefix}_d${idx}`,
        kind: 'con',
        tag: item.code.slice(0, 10),
        icon: '🔴',
        dev_status: 'open',
        label: `[${item.code}] ${item.msg.slice(0, 130)}`,
        parent_id: rootId,
        origin: 'node_input',
        stage: 'committed',
        note: `定位源码 ${item.path}:${item.line}`,
      });
    });
    return {
      diagnosticKind: 'compiler_diag',
      summaryTitle: `编译诊断：${tscItems.length} 处报错`,
      rootNodeId: rootId,
      nodes,
      edges: buildTreeEdges(nodes),
      anchors: extractSourceAnchorsFromText(nodes.map((n) => `${n.note ?? ''}`).join('\n')),
      keywords,
      riskCount: 0,
    };
  }

  // 4.5 Pytest / Go test / Node test failure summary
  const pytestFailRe = /^\s*FAILED\s+([^\s:]+)::([^\s-]+)(?:\s+-\s+(.+))?$/;
  const goFailRe = /^\s*---\s*FAIL:\s+([A-Za-z0-9_/]+)\s*(?:\(([^)]+)\))?/;
  const nodeFailRe = /^\s*[✖✘]\s+(.+?)(?:\s+\([\d.]+m?s\))?$/;
  const fileLineErrRe = /^\s*([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|jsx|go|rs)):(\d+):\s*(.*)$/;

  const failedTests: Array<{ name: string; reason: string; anchor: string }> = [];
  const assertionHints: string[] = [];
  for (const line of lines) {
    const mPf = pytestFailRe.exec(line);
    if (mPf) {
      const norm = normalizePath(mPf[1] ?? '');
      pushKw(norm.basename);
      failedTests.push({
        name: `${norm.basename}::${mPf[2] ?? 'test'}`,
        reason: (mPf[3] ?? '').trim(),
        anchor: norm.path,
      });
      continue;
    }
    const mGf = goFailRe.exec(line);
    if (mGf) {
      const nm = mGf[1] ?? 'Test';
      pushKw(nm);
      failedTests.push({
        name: nm,
        reason: mGf[2] ? `耗时 ${mGf[2]}` : 'Go 单测失败',
        anchor: '',
      });
      continue;
    }
    const mNf = nodeFailRe.exec(line);
    if (mNf) {
      failedTests.push({ name: (mNf[1] ?? '').trim(), reason: '', anchor: '' });
      continue;
    }
    if (line.trimStart().startsWith('E   ')) {
      const cleanE = line.trimStart().slice(1).trim();
      if (cleanE && assertionHints.length < 4) assertionHints.push(cleanE.slice(0, 140));
      continue;
    }
    const mFle = fileLineErrRe.exec(line);
    if (mFle) {
      const norm = normalizePath(mFle[1] ?? '');
      const loc = `${norm.path}:${mFle[2]}`;
      pushKw(norm.basename);
      const last = failedTests[failedTests.length - 1];
      if (last && (!last.anchor || !last.anchor.includes(':'))) {
        last.anchor = loc;
        if (!last.reason && mFle[3]) last.reason = mFle[3].trim().slice(0, 120);
      } else if (mFle[3] && assertionHints.length < 4) {
        assertionHints.push(`${loc}: ${mFle[3].trim().slice(0, 110)}`);
      }
    }
  }

  if (failedTests.length > 0) {
    const rootId = `${prefix}_root`;
    const nodes: ThinkingNode[] = [
      {
        id: rootId,
        kind: 'issue',
        tag: '单测回归失败',
        icon: '🧪',
        dev_status: 'open',
        label: `测试回归失败：${failedTests.length} 个用例未通过`,
        parent_id: parentNodeId,
        origin: 'node_input',
        stage: 'committed',
        note:
          assertionHints.length > 0
            ? `断言摘要：${assertionHints.slice(0, 2).join(' | ')}`
            : `失败用例：${failedTests.slice(0, 3).map((t) => t.name).join('、')}`,
      },
    ];
    failedTests.slice(0, 5).forEach((ft, idx) => {
      nodes.push({
        id: `${prefix}_t${idx}`,
        kind: 'con',
        tag: '失败用例',
        icon: '🔴',
        dev_status: 'open',
        label: ft.reason ? `${ft.name} — ${ft.reason.slice(0, 90)}` : ft.name,
        parent_id: rootId,
        origin: 'node_input',
        stage: 'committed',
        note: [
          ft.anchor ? `定位源码 ${ft.anchor}` : '',
          assertionHints[idx] ?? '',
        ]
          .filter(Boolean)
          .join(' · ') || '检查输入夹具与边界断言',
      });
    });
    nodes.push({
      id: `${prefix}_tfix`,
      kind: 'action',
      tag: '回归验证',
      icon: '🛠️',
      dev_status: 'open',
      label: `修复 ${failedTests[0]?.name ?? '失败用例'} 断言差异并重跑全套回归`,
      parent_id: rootId,
      origin: 'node_input',
      stage: 'committed',
      note: anchors.length > 0 ? `关联锚点：${anchors.slice(0, 4).map((a) => a.canonical).join('，')}` : '执行测试复验',
    });
    const resolvedAnchors = extractSourceAnchorsFromText(
      nodes.map((n) => `${n.label}\n${n.note ?? ''}`).join('\n'),
    );
    return {
      diagnosticKind: 'test_report',
      summaryTitle: `测试分诊：${failedTests.length} 个失败用例`,
      rootNodeId: rootId,
      nodes,
      edges: buildTreeEdges(nodes),
      anchors: resolvedAnchors.length > 0 ? resolvedAnchors : anchors,
      keywords,
      riskCount: failedTests.length,
    };
  }

  // 4.6 Developer Call-Flow / Execution-Logic Sketch (A -> B -> C / => / →)
  const arrowSplitRe = /\s*(?:->|=>|→|⟶)\s*/;
  const mergedFlowText = text.replace(/\n\s*(?:->|=>|→|⟶)\s*/g, ' -> ');
  const flowSegments: string[] = [];
  for (const rawLn of mergedFlowText.split('\n')) {
    const ln = rawLn.trim();
    if (!ln) continue;
    const parts = ln.split(arrowSplitRe).map((p) => p.trim()).filter(Boolean);
    if (parts.length >= 3) {
      flowSegments.push(...parts);
    }
  }
  if (flowSegments.length >= 3) {
    const bracketDirectiveRe =
      /^(.*?)\[\s*(卡点|阻塞|blocker|踩坑|风险|注意|pitfall|已验证|结论|verified)\s*[:：]\s*([^\]]+?)\s*\](.*)$/i;
    const prefixDirectiveRe =
      /^\s*(卡点|阻塞|blocker|踩坑|风险|注意|pitfall|已验证|结论|verified)\s*[:：]\s*(.+?)\s*$/i;

    const classifyFlowDirective = (
      rawSeg: string,
    ): { kind: 'blocker' | 'pitfall' | 'verified' | null; label: string } => {
      let kw = '';
      let core = '';
      let outer = '';
      const mBr = bracketDirectiveRe.exec(rawSeg);
      if (mBr) {
        kw = (mBr[2] ?? '').toLowerCase();
        core = (mBr[3] ?? '').trim();
        outer = [mBr[1]?.trim() ?? '', mBr[4]?.trim() ?? '']
          .filter(Boolean)
          .join(' ')
          .replace(/^[-·,，\s]+|[-·,，\s]+$/g, '');
      } else {
        const mPr = prefixDirectiveRe.exec(rawSeg);
        if (mPr) {
          kw = (mPr[1] ?? '').toLowerCase();
          core = (mPr[2] ?? '').trim().replace(/\]$/, '').trim();
        }
      }
      if (!kw) return { kind: null, label: rawSeg };
      const label = outer && !core.includes(outer) ? `${core}（${outer}）` : core;
      if (kw === '卡点' || kw === '阻塞' || kw === 'blocker') {
        return { kind: 'blocker', label };
      }
      if (kw === '踩坑' || kw === '风险' || kw === '注意' || kw === 'pitfall') {
        return { kind: 'pitfall', label };
      }
      return { kind: 'verified', label };
    };

    for (const anc of anchors) {
      pushKw(anc.basename);
    }
    const rootId = `${prefix}_root`;
    const firstSeg = flowSegments[0] ?? '入口';
    const nodes: ThinkingNode[] = [
      {
        id: rootId,
        kind: 'issue',
        tag: '开发脉络',
        icon: '⛓️',
        dev_status: 'located',
        label: `执行脉络入口：${firstSeg.slice(0, 140)}`,
        parent_id: parentNodeId,
        origin: 'node_input',
        stage: 'committed',
        note: `共梳理 ${flowSegments.length} 个调用/约束环节${anchors[0] ? ` · 首处锚点 ${anchors[0].canonical}` : ''}`,
      },
    ];
    let prevChainId = rootId;
    let riskCount = 0;

    flowSegments.slice(1, 9).forEach((seg, idx) => {
      const stepNo = idx + 1;
      const sid = `${prefix}_s${stepNo}`;
      const segAncs = extractSourceAnchorsFromText(seg);
      const directive = classifyFlowDirective(seg);

      if (directive.kind === 'pitfall') {
        riskCount += 1;
        nodes.push({
          id: sid,
          kind: 'con',
          tag: '踩坑护栏',
          icon: '🕳️',
          dev_status: 'pitfall',
          label: directive.label.slice(0, 160),
          parent_id: prevChainId,
          origin: 'node_input',
          stage: 'committed',
          note: segAncs[0] ? `源码护栏 ${segAncs[0].canonical}` : '修改此链路时严禁触发该边界陷阱',
        });
        return;
      }
      if (directive.kind === 'blocker') {
        nodes.push({
          id: sid,
          kind: 'issue',
          tag: '链路卡点',
          icon: '🔴',
          dev_status: 'open',
          label: directive.label.slice(0, 160),
          parent_id: prevChainId,
          origin: 'node_input',
          stage: 'committed',
          note: segAncs[0] ? `待解卡点位置：${segAncs[0].canonical}` : '需优先核实此环节假设与瓶颈',
        });
        prevChainId = sid;
        return;
      }
      if (directive.kind === 'verified') {
        nodes.push({
          id: sid,
          kind: 'conclusion',
          tag: '已验环节',
          icon: '🟢',
          dev_status: 'verified',
          label: directive.label.slice(0, 160),
          parent_id: prevChainId,
          origin: 'node_input',
          stage: 'committed',
          note: segAncs[0] ? `已验证锚点：${segAncs[0].canonical}` : '已通过实测核验',
        });
        prevChainId = sid;
        return;
      }
      nodes.push({
        id: sid,
        kind: 'fact',
        tag: `第 ${stepNo + 1} 跳`,
        icon: '⛓️',
        dev_status: 'located',
        label: seg.slice(0, 160),
        parent_id: prevChainId,
        origin: 'node_input',
        stage: 'committed',
        note:
          segAncs.length > 0
            ? `调用锚点：${segAncs.map((a) => a.canonical).join(', ')}`
            : `承接上一跳调用步骤 #${stepNo}`,
      });
      prevChainId = sid;
    });

    return {
      diagnosticKind: 'call_flow',
      summaryTitle: `开发脉络：${flowSegments.length} 步调用链`,
      rootNodeId: rootId,
      nodes,
      edges: buildTreeEdges(nodes),
      anchors,
      keywords,
      riskCount,
    };
  }

  // 5. Generic log fallback
  const nonEmpty = lines.map((l) => l.trim()).filter(Boolean);
  const headline = (nonEmpty[0] ?? '运行日志片段').slice(0, 160);
  const rootId = `${prefix}_root`;
  const nodes: ThinkingNode[] = [
    {
      id: rootId,
      kind: 'issue',
      tag: '日志分诊',
      icon: '🩺',
      dev_status: 'open',
      label: headline,
      parent_id: parentNodeId,
      origin: 'node_input',
      stage: 'committed',
      note: anchors.length > 0 ? `提取锚点：${anchors.map((a) => a.canonical).join('，')}` : nonEmpty.slice(1, 4).join(' | '),
    },
  ];
  return {
    diagnosticKind: 'generic_log',
    summaryTitle: `日志排障：${headline.slice(0, 56)}`,
    rootNodeId: rootId,
    nodes,
    edges: buildTreeEdges(nodes),
    anchors,
    keywords,
    riskCount: 0,
  };
}

/**
 * 独立演示模式（无后端 MCP 宿主连接时）本地合并拆解子树并从当前画板已知踩坑卡模拟召回候选。
 */
export function mergeDiagnosticSubtreeLocal(
  baseGraph: ThinkingGraphState,
  preview: DiagnosticPreviewResult,
  recallPitfalls: boolean,
): { graph: ThinkingGraphState; recalledCount: number } {
  const byId = new Map<string, ThinkingNode>(baseGraph.nodes.map((n) => [n.id, n]));
  for (const node of preview.nodes) {
    byId.set(node.id, node);
  }
  let recalledCount = 0;
  if (recallPitfalls && preview.keywords.length > 0) {
    const lowKws = preview.keywords.map((k) => k.toLowerCase());
    for (const existing of baseGraph.nodes) {
      if (recalledCount >= 2) break;
      if (existing.stage === 'candidate') continue;
      if (existing.dev_status !== 'pitfall' && existing.dev_status !== 'verified') continue;
      const hay = `${existing.label} ${existing.note ?? ''}`.toLowerCase();
      const hit = lowKws.find((kw) => hay.includes(kw));
      if (!hit) continue;
      const candId = `pit_${shortHash(`${preview.rootNodeId}:${existing.id}`)}`;
      if (byId.has(candId)) continue;
      byId.set(candId, {
        id: candId,
        kind: existing.dev_status === 'pitfall' ? 'con' : 'conclusion',
        tag: existing.dev_status === 'pitfall' ? '历史踩坑' : '历史经验',
        icon: '🧭',
        dev_status: existing.dev_status,
        label: existing.label,
        parent_id: preview.rootNodeId,
        origin: 'reference',
        stage: 'candidate',
        note: `召回自当前知识库（命中：${hit}）：${existing.note ?? ''}`.slice(0, 320),
      });
      recalledCount += 1;
    }
  }
  const mergedNodes = Array.from(byId.values());
  const edgeMap = new Map<string, ThinkingEdge>(baseGraph.edges.map((e) => [e.id, e]));
  for (const node of mergedNodes) {
    if (node.parent_id && byId.has(node.parent_id)) {
      const eid = `e_${node.parent_id}_${node.id}`;
      if (!edgeMap.has(eid)) {
        edgeMap.set(eid, {
          id: eid,
          from: node.parent_id,
          to: node.id,
          relation: '排障推导',
          edge_kind: 'tree',
        });
      }
    }
  }
  return {
    graph: { nodes: mergedNodes, edges: Array.from(edgeMap.values()) },
    recalledCount,
  };
}
