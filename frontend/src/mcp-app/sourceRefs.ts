import type { ThinkingNode } from '../features/thinking/types.ts';

export interface SourceAnchor {
  /** 原始路径部分（如 server/lite_sync.py 或 /abs/path/app.tsx） */
  path: string;
  /** 文件名（如 lite_sync.py） */
  basename: string;
  /** 起始行号（1-based，可选） */
  line: number | null;
  /** 结束行号（1-based，可选） */
  endLine: number | null;
  /** 是否为绝对路径（Unix /... 或 Windows C:/...） */
  isAbsolute: boolean;
  /** 适合复制给 Coding Agent 或编辑器的规范表示（如 server/lite_sync.py:340-358） */
  canonical: string;
  /** 短胶囊文案（如 lite_sync.py:340-358） */
  shortDisplay: string;
}

const SOURCE_PATH_RE =
  /(?:^|[\s(`"'【\[（,，;；：、。｜|>])((?:\/|[A-Za-z]:[\\/])?[A-Za-z0-9_.-]+(?:[\\/][A-Za-z0-9_.-]+)*\.(?:tsx|ts|jsx|js|mjs|cjs|mts|cts|pyi|py|go|rs|java|kts|kt|swift|cxx|cpp|cc|c|hpp|h|cs|rb|php|vue|svelte|astro|sql|proto|graphql|gql|toml|yaml|yml|jsonc|json|scss|less|css|html|mdx|md|bash|zsh|sh|cmake)(?![A-Za-z0-9_]))(?::(\d+)(?:[-–](\d+))?|\((\d+)\)|#L(\d+)(?:-L?(\d+))?)?/g;

export function extractSourceAnchorsFromText(text: string): SourceAnchor[] {
  if (!text) return [];
  const results: SourceAnchor[] = [];
  const seen = new Set<string>();
  SOURCE_PATH_RE.lastIndex = 0;

  let match: RegExpExecArray | null;
  while ((match = SOURCE_PATH_RE.exec(text)) !== null) {
    const rawPath = (match[1] ?? '').replace(/\\/g, '/').trim();
    if (!rawPath || rawPath.startsWith('..') || /^\d+\.\d+$/.test(rawPath)) continue;
    // Exclude obvious domain names like github.com / web.dev when lacking slash and line numbers
    const rawLineStr = match[2] ?? match[4] ?? match[5] ?? null;
    const rawEndStr = match[3] ?? match[6] ?? null;
    if (!rawPath.includes('/') && !rawLineStr && /\.(?:com|org|net|io|dev|ai|xyz)$/i.test(rawPath)) {
      continue;
    }

    const line = rawLineStr ? Number.parseInt(rawLineStr, 10) : null;
    const parsedEnd = rawEndStr ? Number.parseInt(rawEndStr, 10) : null;
    const validLine = line !== null && Number.isFinite(line) && line > 0 ? line : null;
    const validEnd =
      validLine !== null && parsedEnd !== null && Number.isFinite(parsedEnd) && parsedEnd >= validLine
        ? parsedEnd
        : null;

    const lineSuffix =
      validLine !== null
        ? validEnd !== null && validEnd > validLine
          ? `:${validLine}-${validEnd}`
          : `:${validLine}`
        : '';
    const canonical = `${rawPath}${lineSuffix}`;
    if (seen.has(canonical)) continue;
    seen.add(canonical);

    const isAbsolute = rawPath.startsWith('/') || /^[A-Za-z]:\//.test(rawPath);
    const parts = rawPath.split('/').filter(Boolean);
    const basename = parts[parts.length - 1] ?? rawPath;

    results.push({
      path: rawPath,
      basename,
      line: validLine,
      endLine: validEnd,
      isAbsolute,
      canonical,
      shortDisplay: `${basename}${lineSuffix}`,
    });
  }
  return results;
}

export function extractNodeSourceAnchors(node: Pick<ThinkingNode, 'label' | 'note'> | null): SourceAnchor[] {
  if (!node) return [];
  return extractSourceAnchorsFromText(`${node.note ?? ''}\n${node.label ?? ''}`);
}

export function isLikelyPluginInstallRoot(rawRoot: string | null | undefined): boolean {
  if (!rawRoot) return false;
  const norm = rawRoot.replace(/\\/g, '/').replace(/\/+$/, '');
  return (
    norm.includes('/.gemini/config/plugins/') ||
    norm.endsWith('/plugins/antigravity') ||
    norm.endsWith('/plugins/codex')
  );
}

function buildFileUrisFromFullPath(
  fullPath: string,
  anchor: Pick<SourceAnchor, 'line' | 'endLine'>,
): { uriWithLine: string; plainFileUri: string; absPath: string } {
  const cleanFull = fullPath.replace(/\\/g, '/');
  const normalized = cleanFull.startsWith('/') ? cleanFull : `/${cleanFull}`;
  const plainFileUri = `file://${normalized}`;
  const fragment =
    anchor.line !== null
      ? anchor.endLine !== null && anchor.endLine > anchor.line
        ? `#L${anchor.line}-L${anchor.endLine}`
        : `#L${anchor.line}`
      : '';
  return {
    uriWithLine: `${plainFileUri}${fragment}`,
    plainFileUri,
    absPath: cleanFull,
  };
}

/**
 * 将源码锚点解析为标准 file:// URI；仅当锚点本身为绝对路径或提供了真实代码仓 workspaceRoot 时才构造 URI，
 * 绝不把相对路径 `server/lite_sync.py` 错拼到 `/` 或插件安装目录 `~/.gemini/config/plugins/...`。
 */
export function resolveAnchorFileUri(
  anchor: SourceAnchor,
  workspaceRoot?: string | null,
): string | null {
  let fullPath: string | null = null;
  if (anchor.isAbsolute) {
    fullPath = anchor.path;
  } else if (workspaceRoot && workspaceRoot.trim() && !isLikelyPluginInstallRoot(workspaceRoot)) {
    const cleanRoot = workspaceRoot.replace(/\\/g, '/').replace(/\/+$/, '');
    if (cleanRoot.startsWith('/') || /^[A-Za-z]:\//.test(cleanRoot)) {
      fullPath = `${cleanRoot}/${anchor.path.replace(/^\/+/, '')}`;
    }
  }
  if (!fullPath) return null;
  return buildFileUrisFromFullPath(fullPath, anchor).uriWithLine;
}

export type VerifiedAnchorResolution =
  | { status: 'missing' }
  | { status: 'unresolved' }
  | {
      status: 'resolved';
      uriWithLine: string;
      plainFileUri: string;
      absPath: string;
    };

export function resolveVerifiedAnchorUris(
  anchor: SourceAnchor,
  options?: {
    workspaceRoot?: string | null;
    resolvedAnchors?: Readonly<Record<string, string>>;
    missingAnchors?: ReadonlySet<string>;
  },
): VerifiedAnchorResolution {
  const preResolved = options?.resolvedAnchors?.[anchor.path];
  if (typeof preResolved === 'string' && preResolved.trim()) {
    return {
      status: 'resolved',
      ...buildFileUrisFromFullPath(preResolved.trim(), anchor),
    };
  }
  if (options?.missingAnchors?.has(anchor.path)) {
    return { status: 'missing' };
  }
  let fullPath: string | null = null;
  if (anchor.isAbsolute) {
    fullPath = anchor.path;
  } else if (
    options?.workspaceRoot &&
    options.workspaceRoot.trim() &&
    !isLikelyPluginInstallRoot(options.workspaceRoot)
  ) {
    const cleanRoot = options.workspaceRoot.replace(/\\/g, '/').replace(/\/+$/, '');
    if (cleanRoot.startsWith('/') || /^[A-Za-z]:\//.test(cleanRoot)) {
      fullPath = `${cleanRoot}/${anchor.path.replace(/^\/+/, '')}`;
    }
  }
  if (!fullPath) return { status: 'unresolved' };
  return {
    status: 'resolved',
    ...buildFileUrisFromFullPath(fullPath, anchor),
  };
}
