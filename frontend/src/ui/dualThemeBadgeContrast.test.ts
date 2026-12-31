import assert from 'node:assert/strict';
import fs from 'node:fs';
import { describe, it } from 'node:test';

type Rgba = readonly [number, number, number, number];

function stripComments(css: string): string {
  return css.replace(/\/\*[\s\S]*?\*\//g, '').replace(/@import\s+[^;]+;/g, '');
}

function extractRuleDeclarations(css: string, selectorRegex: RegExp): string {
  const clean = stripComments(css);
  const blockRegex = /([^{}]+)\{([^{}]*)\}/g;
  const bodies: string[] = [];
  let match: RegExpExecArray | null;
  while ((match = blockRegex.exec(clean)) !== null) {
    const rawSelectors = match[1]!.trim();
    const parts = rawSelectors.split(',').map((s) => s.trim());
    if (parts.some((part) => selectorRegex.test(part))) {
      bodies.push(match[2]!);
    }
  }
  return bodies.join('\n');
}

function extractTokens(block: string): Record<string, string> {
  const tokens: Record<string, string> = {};
  const tokenRegex = /(--[a-zA-Z0-9-]+)\s*:\s*([^;]+);/g;
  let match: RegExpExecArray | null;
  while ((match = tokenRegex.exec(block)) !== null) {
    tokens[match[1]!] = match[2]!.trim();
  }
  return tokens;
}

function readProp(block: string, prop: string): string {
  const regex = new RegExp(`(?:^|[;\\s])${prop}\\s*:\\s*([^;]+);`, 'g');
  let last: string | null = null;
  let match: RegExpExecArray | null;
  while ((match = regex.exec(block)) !== null) {
    last = match[1]!.trim();
  }
  assert.ok(last !== null, `missing CSS property "${prop}" in block:\n${block}`);
  return last;
}

function resolveCssValue(raw: string, tokens: Record<string, string>, depth = 0): string {
  assert.ok(depth < 8, `cyclic CSS var reference: ${raw}`);
  const trimmed = raw.trim();
  const varMatch = trimmed.match(/^var\(\s*(--[a-zA-Z0-9-]+)(?:\s*,\s*(.+))?\s*\)$/);
  if (!varMatch) return trimmed;
  const tokenName = varMatch[1]!;
  const fallback = varMatch[2]?.trim();
  const resolved = tokens[tokenName];
  if (resolved !== undefined) {
    return resolveCssValue(resolved, tokens, depth + 1);
  }
  if (fallback !== undefined) {
    return resolveCssValue(fallback, tokens, depth + 1);
  }
  assert.fail(`unresolved CSS token ${tokenName}`);
}

function splitTopLevelCommas(input: string): string[] {
  const parts: string[] = [];
  let depth = 0;
  let start = 0;
  for (let i = 0; i < input.length; i += 1) {
    const ch = input[i];
    if (ch === '(') depth += 1;
    else if (ch === ')') depth -= 1;
    else if (ch === ',' && depth === 0) {
      parts.push(input.slice(start, i).trim());
      start = i + 1;
    }
  }
  parts.push(input.slice(start).trim());
  return parts;
}

function parseColor(raw: string, tokens: Record<string, string> = {}): Rgba {
  const value = resolveCssValue(raw, tokens).trim().toLowerCase();
  if (value === 'transparent') return [0, 0, 0, 0];
  if (value.startsWith('color-mix(') && value.endsWith(')')) {
    const inner = value.slice('color-mix('.length, -1);
    const args = splitTopLevelCommas(inner);
    assert.ok(args.length === 3 && args[0] === 'in srgb', `unsupported color-mix format: ${raw}`);
    const parseStop = (stop: string): { color: Rgba; weight: number | null } => {
      const pctMatch = stop.match(/^(.*?)\s+([0-9.]+)%$/);
      if (!pctMatch) return { color: parseColor(stop, tokens), weight: null };
      return {
        color: parseColor(pctMatch[1]!.trim(), tokens),
        weight: Number.parseFloat(pctMatch[2]!) / 100,
      };
    };
    const first = parseStop(args[1]!);
    const second = parseStop(args[2]!);
    const p1 = first.weight ?? (second.weight !== null ? 1 - second.weight : 0.5);
    const p2 = second.weight ?? 1 - p1;
    const alpha = first.color[3] * p1 + second.color[3] * p2;
    if (alpha === 0) return [0, 0, 0, 0];
    return [
      (first.color[0] * first.color[3] * p1 + second.color[0] * second.color[3] * p2) / alpha,
      (first.color[1] * first.color[3] * p1 + second.color[1] * second.color[3] * p2) / alpha,
      (first.color[2] * first.color[3] * p1 + second.color[2] * second.color[3] * p2) / alpha,
      alpha,
    ];
  }
  if (value.startsWith('#')) {
    const hex = value.slice(1);
    if (hex.length === 3) {
      return [
        Number.parseInt(hex[0]! + hex[0]!, 16),
        Number.parseInt(hex[1]! + hex[1]!, 16),
        Number.parseInt(hex[2]! + hex[2]!, 16),
        1,
      ];
    }
    if (hex.length === 6) {
      return [
        Number.parseInt(hex.slice(0, 2), 16),
        Number.parseInt(hex.slice(2, 4), 16),
        Number.parseInt(hex.slice(4, 6), 16),
        1,
      ];
    }
  }
  const rgbMatch = value.match(/^rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)(?:\s*,\s*([0-9.]+))?\s*\)$/);
  if (rgbMatch) {
    return [
      Number.parseFloat(rgbMatch[1]!),
      Number.parseFloat(rgbMatch[2]!),
      Number.parseFloat(rgbMatch[3]!),
      rgbMatch[4] !== undefined ? Number.parseFloat(rgbMatch[4]) : 1,
    ];
  }
  assert.fail(`unsupported CSS color format: ${raw}`);
}

function composite(fg: Rgba, bg: Rgba): Rgba {
  const a = fg[3];
  return [
    fg[0] * a + bg[0] * (1 - a),
    fg[1] * a + bg[1] * (1 - a),
    fg[2] * a + bg[2] * (1 - a),
    1,
  ];
}

function relativeLuminance(color: Rgba): number {
  const toLinear = (channel: number) => {
    const normalized = channel / 255;
    return normalized <= 0.03928 ? normalized / 12.92 : ((normalized + 0.055) / 1.055) ** 2.4;
  };
  return 0.2126 * toLinear(color[0]) + 0.7152 * toLinear(color[1]) + 0.0722 * toLinear(color[2]);
}

function contrastRatio(fg: Rgba, bg: Rgba): number {
  const l1 = relativeLuminance(fg);
  const l2 = relativeLuminance(bg);
  return (Math.max(l1, l2) + 0.05) / (Math.min(l1, l2) + 0.05);
}

function assertAaContrast(
  label: string,
  fgRaw: string,
  bgLayersRaw: ReadonlyArray<string>,
  tokens: Record<string, string>,
  minRatio = 4.5,
  elementOpacity = 1,
): void {
  const layers = bgLayersRaw.map((layer) => parseColor(layer, tokens));
  let bg = layers[0]!;
  for (let i = 1; i < layers.length; i += 1) {
    bg = composite(layers[i]!, bg);
  }
  let fg = parseColor(fgRaw, tokens);
  if (elementOpacity < 1) {
    fg = composite([fg[0], fg[1], fg[2], elementOpacity], bg);
  }
  const ratio = contrastRatio(fg, bg);
  assert.ok(
    ratio >= minRatio,
    `${label}: contrast ${ratio.toFixed(2)}:1 < ${minRatio}:1 (fg=${resolveCssValue(fgRaw, tokens)}, bgLayers=${bgLayersRaw.map((l) => resolveCssValue(l, tokens)).join(' + ')}, opacity=${elementOpacity})`,
  );
}

const stylesCss = fs.readFileSync(new URL('../styles.css', import.meta.url), 'utf8');
const workspaceCss = fs.readFileSync(new URL('./workspace.css', import.meta.url), 'utf8');
const atlasCss = fs.readFileSync(new URL('../features/thinking/knowledge-atlas.css', import.meta.url), 'utf8');
const thinkingCss = fs.readFileSync(new URL('../features/thinking/thinking-graph.css', import.meta.url), 'utf8');
const mcpAppCss = fs.readFileSync(new URL('../mcp-app/mcp-app.css', import.meta.url), 'utf8');
const thinkingCardTsx = fs.readFileSync(new URL('../features/thinking/ThinkingCardNode.tsx', import.meta.url), 'utf8');
const inboxTsx = fs.readFileSync(new URL('../features/imports/InboxPage.tsx', import.meta.url), 'utf8');

const lightGlobalTokens: Record<string, string> = {
  ...extractTokens(extractRuleDeclarations(stylesCss, /^:root$/)),
  ...extractTokens(extractRuleDeclarations(workspaceCss, /^:root$/)),
};
const darkGlobalTokens: Record<string, string> = {
  ...lightGlobalTokens,
  ...extractTokens(extractRuleDeclarations(stylesCss, /^\[data-theme='dark'\]$/)),
  ...extractTokens(extractRuleDeclarations(workspaceCss, /^\[data-theme='dark'\]$/)),
};

const lightAtlasTokens: Record<string, string> = {
  ...lightGlobalTokens,
  ...extractTokens(extractRuleDeclarations(atlasCss, /^\.ka-modal$/)),
};
const darkAtlasTokens: Record<string, string> = {
  ...darkGlobalTokens,
  ...lightAtlasTokens,
  ...extractTokens(extractRuleDeclarations(atlasCss, /^\[data-theme='dark'\]\s+\.ka-modal$/)),
};

const lightTgOwnTokens = extractTokens(extractRuleDeclarations(thinkingCss, /^\.tg-pane$/));
const lightTgTokens: Record<string, string> = {
  ...lightGlobalTokens,
  ...lightTgOwnTokens,
};
const darkTgTokens: Record<string, string> = {
  ...darkGlobalTokens,
  ...lightTgOwnTokens,
  ...extractTokens(extractRuleDeclarations(thinkingCss, /^\[data-theme='dark'\]\s+\.tg-pane$/)),
};

const lightMcpOwnTokens = extractTokens(
  extractRuleDeclarations(mcpAppCss, /^(?::root|\.mcp-shell\[data-theme='light'\])$/),
);
const lightMcpTokens: Record<string, string> = {
  ...lightGlobalTokens,
  ...lightMcpOwnTokens,
};
const darkMcpTokens: Record<string, string> = {
  ...darkGlobalTokens,
  ...lightMcpOwnTokens,
  ...extractTokens(extractRuleDeclarations(mcpAppCss, /^(?:\[data-theme='dark'\]|\.mcp-shell\[data-theme='dark'\])$/)),
};

describe('BUG-oop3wb-R1-6: KnowledgeAtlasModal 双主题统计胶囊与徽章对比度 >= 4.5:1', () => {
  for (const [themeName, tokens] of [
    ['light', lightAtlasTokens],
    ['dark', darkAtlasTokens],
  ] as const) {
    it(`${themeName} 主题下金/红/青/紫徽章与统计胶囊、公式标签及 SVG caption 均满足 WCAG AA`, () => {
      const goldChip = extractRuleDeclarations(atlasCss, /^\.ka-stat-chip--gold$/);
      const goldChipStrong = extractRuleDeclarations(atlasCss, /^\.ka-stat-chip--gold\s+strong$/);
      const goldBadge = extractRuleDeclarations(atlasCss, /^\.ka-badge--gold$/);
      const dangerChip = extractRuleDeclarations(atlasCss, /^\.ka-stat-chip--danger$/);
      const dangerChipStrong = extractRuleDeclarations(atlasCss, /^\.ka-stat-chip--danger\s+strong$/);
      const dangerBadge = extractRuleDeclarations(atlasCss, /^\.ka-badge--danger$/);
      const tealBadge = extractRuleDeclarations(atlasCss, /^\.ka-badge--teal$/);
      const accentBadge = extractRuleDeclarations(atlasCss, /^\.ka-badge$/);
      const formulaBadge = extractRuleDeclarations(atlasCss, /^\.ka-formula-badge$/);
      const latexCode = extractRuleDeclarations(atlasCss, /^\.ka-latex-code$/);
      const docCaption = extractRuleDeclarations(atlasCss, /^\.ka-doc-caption$/);

      assertAaContrast(`atlas ${themeName} stat-chip--gold on panel`, readProp(goldChip, 'color'), ['var(--ka-panel)', readProp(goldChip, 'background')], tokens);
      assertAaContrast(`atlas ${themeName} stat-chip--gold strong on panel`, readProp(goldChipStrong, 'color'), ['var(--ka-panel)', readProp(goldChip, 'background')], tokens);
      assertAaContrast(`atlas ${themeName} badge--gold on card`, readProp(goldBadge, 'color'), ['var(--ka-card)', readProp(goldBadge, 'background')], tokens);
      assertAaContrast(`atlas ${themeName} badge--gold on panel`, readProp(goldBadge, 'color'), ['var(--ka-panel)', readProp(goldBadge, 'background')], tokens);

      assertAaContrast(`atlas ${themeName} stat-chip--danger on panel`, readProp(dangerChip, 'color'), ['var(--ka-panel)', readProp(dangerChip, 'background')], tokens);
      assertAaContrast(`atlas ${themeName} stat-chip--danger strong on panel`, readProp(dangerChipStrong, 'color'), ['var(--ka-panel)', readProp(dangerChip, 'background')], tokens);
      assertAaContrast(`atlas ${themeName} badge--danger on card`, readProp(dangerBadge, 'color'), ['var(--ka-card)', readProp(dangerBadge, 'background')], tokens);

      assertAaContrast(`atlas ${themeName} badge--teal on card`, readProp(tealBadge, 'color'), ['var(--ka-card)', readProp(tealBadge, 'background')], tokens);
      assertAaContrast(`atlas ${themeName} badge--teal on panel`, readProp(tealBadge, 'color'), ['var(--ka-panel)', readProp(tealBadge, 'background')], tokens);
      assertAaContrast(`atlas ${themeName} badge--accent on panel`, readProp(accentBadge, 'color'), ['var(--ka-panel)', readProp(accentBadge, 'background')], tokens);

      assertAaContrast(`atlas ${themeName} formula-badge on card`, readProp(formulaBadge, 'fill'), ['var(--ka-card)'], tokens);
      assertAaContrast(`atlas ${themeName} latex-code on panel`, readProp(latexCode, 'color'), [readProp(latexCode, 'background')], tokens);
      assertAaContrast(`atlas ${themeName} doc-caption on caption-bg`, readProp(docCaption, 'fill'), ['var(--ka-caption-bg)'], tokens);
    });
  }
});

describe('BUG-oop3wb-R1-6: /inbox 与共享 .ps-badge 双主题语义徽章对比度 >= 4.5:1', () => {
  it('InboxPage 旁路统计与切换胶囊复用 .ps-badge--option 语义类名', () => {
    assert.match(inboxTsx, /className="ps-badge ps-badge--option">\{KB_MODE_LABELS\.sidecar\} \{modeCounts\.sidecar\}/);
    assert.match(inboxTsx, /sidecar:\s*\{\s*tone:\s*'ps-badge--option'/);
  });

  const badgeVariants = ['issue', 'fact', 'option', 'pro', 'con', 'action', 'danger'] as const;
  for (const [themeName, tokens] of [
    ['light', lightGlobalTokens],
    ['dark', darkGlobalTokens],
  ] as const) {
    it(`${themeName} 主题下所有 .ps-badge--* 在页面底色、卡片底色与浅衬底上均满足 WCAG AA`, () => {
      for (const variant of badgeVariants) {
        const decl = extractRuleDeclarations(workspaceCss, new RegExp(`^\\.ps-badge--${variant}$`));
        const fg = readProp(decl, 'color');
        const bg = readProp(decl, 'background');
        for (const baseSurface of ['var(--bg)', 'var(--ps-surface)', 'var(--ps-surface-muted)', 'var(--ps-surface-subtle)']) {
          assertAaContrast(`ps-badge--${variant} (${themeName}) on ${baseSurface}`, fg, [baseSurface, bg], tokens);
        }
      }
    });
  }
});

describe('BUG-oop3wb-R1-6: CardQaPanel 双主题徽章与按钮对比度 >= 4.5:1', () => {
  it('light 与 dark 主题下纯对话胶囊、提问按钮（启用/禁用/停止）、用户气泡与已转入按钮均清晰可读', () => {
    const qaPanelLight = extractRuleDeclarations(thinkingCss, /^\.tg-qa-panel$/);
    const qaPanelDark = extractRuleDeclarations(thinkingCss, /^\[data-theme='dark'\]\s+\.tg-qa-panel$/);
    const lightPanelBg = readProp(qaPanelLight, 'background');
    const darkPanelBg = readProp(qaPanelDark, 'background');

    const pillLight = extractRuleDeclarations(thinkingCss, /^\.tg-qa-readonly-pill$/);
    const pillDark = extractRuleDeclarations(thinkingCss, /^\[data-theme='dark'\]\s+\.tg-qa-readonly-pill$/);
    assertAaContrast(
      'CardQaPanel light readonly-pill',
      readProp(pillLight, 'color'),
      ['var(--bg)', lightPanelBg, readProp(pillLight, 'background')],
      lightGlobalTokens,
    );
    assertAaContrast(
      'CardQaPanel dark readonly-pill',
      readProp(pillDark, 'color'),
      ['var(--bg)', darkPanelBg, readProp(pillLight, 'background')],
      darkGlobalTokens,
    );

    const sendLight = extractRuleDeclarations(thinkingCss, /^\.tg-qa-send-btn$/);
    const sendDark = extractRuleDeclarations(thinkingCss, /^\[data-theme='dark'\]\s+\.tg-qa-send-btn$/);
    assertAaContrast(
      'CardQaPanel light send-btn enabled',
      readProp(sendLight, 'color'),
      [readProp(sendLight, 'background')],
      lightGlobalTokens,
    );
    assert.ok(sendDark.trim().length > 0, 'expected dark-theme color override for .tg-qa-send-btn');
    assertAaContrast(
      'CardQaPanel dark send-btn enabled',
      readProp(sendDark, 'color'),
      [readProp(sendLight, 'background')],
      darkGlobalTokens,
    );

    const sendDisabledLight = extractRuleDeclarations(thinkingCss, /^\.tg-qa-send-btn:disabled$/);
    const sendDisabledDark = extractRuleDeclarations(thinkingCss, /^\[data-theme='dark'\]\s+\.tg-qa-send-btn:disabled$/);
    const disabledOpacity = /opacity\s*:\s*([0-9.]+);/.exec(sendDisabledLight)?.[1];
    assertAaContrast(
      'CardQaPanel light send-btn disabled',
      /color\s*:/.test(sendDisabledLight) ? readProp(sendDisabledLight, 'color') : readProp(sendLight, 'color'),
      [/background\s*:/.test(sendDisabledLight) ? readProp(sendDisabledLight, 'background') : readProp(sendLight, 'background')],
      lightGlobalTokens,
      4.5,
      disabledOpacity ? Number.parseFloat(disabledOpacity) : 1,
    );
    assert.ok(sendDisabledDark.trim().length > 0, 'expected dark-theme override for .tg-qa-send-btn:disabled');
    assertAaContrast(
      'CardQaPanel dark send-btn disabled',
      readProp(sendDisabledDark, 'color'),
      [readProp(sendDisabledDark, 'background')],
      darkGlobalTokens,
    );

    const stopLight = extractRuleDeclarations(thinkingCss, /^\.tg-qa-send-btn\.is-stop$/);
    const stopDark = extractRuleDeclarations(thinkingCss, /^\[data-theme='dark'\]\s+\.tg-qa-send-btn\.is-stop$/);
    assertAaContrast(
      'CardQaPanel light send-btn stop',
      /color\s*:/.test(stopLight) ? readProp(stopLight, 'color') : readProp(sendLight, 'color'),
      [readProp(stopLight, 'background')],
      lightGlobalTokens,
    );
    assert.ok(stopDark.trim().length > 0, 'expected dark-theme override for .tg-qa-send-btn.is-stop');
    assertAaContrast(
      'CardQaPanel dark send-btn stop',
      readProp(stopDark, 'color'),
      [readProp(stopDark, 'background')],
      darkGlobalTokens,
    );

    const userBubbleLight = extractRuleDeclarations(thinkingCss, /^\.tg-qa-msg--user\s+\.tg-qa-msg-bubble$/);
    const userBubbleDark = extractRuleDeclarations(
      thinkingCss,
      /^\[data-theme='dark'\]\s+\.tg-qa-msg--user\s+\.tg-qa-msg-bubble$/,
    );
    assert.ok(userBubbleDark.trim().length > 0, 'expected dark-theme override for .tg-qa-msg--user .tg-qa-msg-bubble');
    assertAaContrast(
      'CardQaPanel dark user bubble',
      readProp(userBubbleDark, 'color'),
      [readProp(userBubbleLight, 'background')],
      darkGlobalTokens,
    );

    const distillDoneLight = extractRuleDeclarations(thinkingCss, /^\.tg-qa-distill-btn\.is-done$/);
    const distillDoneDark = extractRuleDeclarations(thinkingCss, /^\[data-theme='dark'\]\s+\.tg-qa-distill-btn\.is-done$/);
    assertAaContrast(
      'CardQaPanel light distill-btn done',
      readProp(distillDoneLight, 'color'),
      ['var(--bg)', lightPanelBg],
      lightGlobalTokens,
    );
    assert.ok(distillDoneDark.trim().length > 0, 'expected dark-theme override for .tg-qa-distill-btn.is-done');
    assertAaContrast(
      'CardQaPanel dark distill-btn done',
      readProp(distillDoneDark, 'color'),
      ['var(--bg)', darkPanelBg],
      darkGlobalTokens,
    );
  });
});

describe('BUG-oop3wb-R2-10-938132: 路由数据集工作台 .rc-* 语义徽章、状态胶囊与横幅双主题对比度 >= 4.5:1', () => {
  const rcTargets = [
    { name: '.rc-banner--ok', selectorSource: '\\.rc-banner--ok', checkPruneCard: false },
    { name: '.rc-banner--err', selectorSource: '\\.rc-banner--err', checkPruneCard: false },
    { name: '.rc-badge--auth', selectorSource: '\\.rc-badge--auth', checkPruneCard: false },
    { name: '.rc-badge--weak-model', selectorSource: '\\.rc-badge--weak-model', checkPruneCard: true },
    { name: '.rc-disagreement.is-high', selectorSource: '\\.rc-disagreement\\.is-high', checkPruneCard: true },
    { name: '.rc-status-pill.is-approved', selectorSource: '\\.rc-status-pill\\.is-approved', checkPruneCard: true },
    { name: '.rc-status-pill.is-warn', selectorSource: '\\.rc-status-pill\\.is-warn', checkPruneCard: true },
  ] as const;

  const pruneCardDecl = extractRuleDeclarations(workspaceCss, /^\.rc-card--prune$/);
  const pruneCardBg = readProp(pruneCardDecl, 'background');

  for (const [themeName, tokens] of [
    ['light', lightGlobalTokens],
    ['dark', darkGlobalTokens],
  ] as const) {
    it(`${themeName} 主题下绿/琥珀/红徽章、状态胶囊与通知横幅在卡片底色与删废卡衬底上均满足 WCAG AA`, () => {
      for (const target of rcTargets) {
        const baseDecl = extractRuleDeclarations(workspaceCss, new RegExp(`^${target.selectorSource}$`));
        const darkOverride =
          themeName === 'dark'
            ? extractRuleDeclarations(
                workspaceCss,
                new RegExp(`^\\[data-theme='dark'\\]\\s+${target.selectorSource}$`),
              )
            : '';
        const fg = /color\s*:/.test(darkOverride)
          ? readProp(darkOverride, 'color')
          : readProp(baseDecl, 'color');
        const bg = /background\s*:/.test(darkOverride)
          ? readProp(darkOverride, 'background')
          : readProp(baseDecl, 'background');

        for (const baseSurface of ['var(--ps-surface)', 'var(--ps-surface-muted)']) {
          assertAaContrast(
            `${target.name} (${themeName}) on ${baseSurface}`,
            fg,
            [baseSurface, bg],
            tokens,
          );
        }

        if (target.checkPruneCard) {
          assertAaContrast(
            `${target.name} (${themeName}) on .rc-card--prune over var(--ps-surface)`,
            fg,
            ['var(--ps-surface)', pruneCardBg, bg],
            tokens,
          );
          assertAaContrast(
            `${target.name} (${themeName}) on .rc-card--prune over var(--bg)`,
            fg,
            ['var(--bg)', pruneCardBg, bg],
            tokens,
          );
        }
      }
    });
  }
});

describe('BUG-oop3wb-R2-14-b629b9: MCP 画板与思考图谱双主题状态徽章、类型标题及候选按钮对比度 >= 4.5:1', () => {
  const devStatuses = ['open', 'investigating', 'located', 'verified', 'pitfall'] as const;
  const cardKinds = [
    'issue',
    'conclusion',
    'formula',
    'source',
    'fact',
    'action',
    'option',
    'pro',
    'con',
    'ghost_question',
  ] as const;
  const candidateAccentVars = [
    '--tg-pro',
    '--tg-option',
    '--tg-issue',
    '--tg-action',
    '--tg-con',
    '--tg-fact',
    '--tg-source',
    '--tg-formula',
  ] as const;

  it('ThinkingCardNode 向候选操作按钮传递 --cand-accent-text 语义前景 token', () => {
    assert.match(thinkingCardTsx, /'--cand-accent-text':\s*`var\(\$\{act\.accentVar\}-text, var\(\$\{act\.accentVar\}\)\)`/);
  });

  for (const [themeName, tgTokens, mcpTokens] of [
    ['light', lightTgTokens, lightMcpTokens],
    ['dark', darkTgTokens, darkMcpTokens],
  ] as const) {
    it(`${themeName} 主题下图谱状态徽章、候选按钮与卡片定位标题均满足 WCAG AA`, () => {
      for (const status of devStatuses) {
        const baseDecl = extractRuleDeclarations(thinkingCss, new RegExp(`^\\.tg-dev-status-pill--${status}$`));
        const darkDecl =
          themeName === 'dark'
            ? extractRuleDeclarations(thinkingCss, new RegExp(`^\\[data-theme='dark'\\]\\s+\\.tg-dev-status-pill--${status}$`))
            : '';
        const fg = /(?:^|[;\s])color\s*:/.test(darkDecl) ? readProp(darkDecl, 'color') : readProp(baseDecl, 'color');
        const bg = /(?:^|[;\s])background\s*:/.test(darkDecl) ? readProp(darkDecl, 'background') : readProp(baseDecl, 'background');
        for (const surface of ['var(--tg-surface)', 'var(--tg-surface-muted)']) {
          assertAaContrast(`tg-dev-status-pill--${status} (${themeName}) on ${surface}`, fg, [surface, bg], tgTokens);
        }
      }

      const adoptDecl = extractRuleDeclarations(thinkingCss, /^\.tg-cand-btn--adopt$/);
      const adoptHoverDecl = extractRuleDeclarations(thinkingCss, /^\.tg-cand-btn--adopt:hover$/);
      assertAaContrast('tg-cand-btn--adopt', readProp(adoptDecl, 'color'), ['var(--tg-surface)'], tgTokens);
      assertAaContrast(
        'tg-cand-btn--adopt:hover',
        readProp(adoptDecl, 'color'),
        ['var(--tg-surface)', readProp(adoptHoverDecl, 'background')],
        tgTokens,
      );

      const primaryDecl = extractRuleDeclarations(thinkingCss, /^\.tg-cand-btn--primary$/);
      const primaryHoverDecl = extractRuleDeclarations(thinkingCss, /^\.tg-cand-btn--primary:hover$/);
      const utilityDecl = extractRuleDeclarations(thinkingCss, /^\.tg-cand-btn--utility$/);
      const utilityHoverDecl = extractRuleDeclarations(thinkingCss, /^\.tg-cand-btn--utility:hover$/);
      for (const accentVar of candidateAccentVars) {
        const textVar = `${accentVar}-text`;
        const scopedTokens: Record<string, string> = {
          ...tgTokens,
          '--cand-accent': `var(${accentVar})`,
          '--cand-accent-text': tgTokens[textVar] ? `var(${textVar})` : `var(${accentVar})`,
        };
        assertAaContrast(
          `tg-cand-btn--primary (${themeName}, ${accentVar})`,
          readProp(primaryDecl, 'color'),
          ['var(--tg-surface)'],
          scopedTokens,
        );
        assertAaContrast(
          `tg-cand-btn--primary:hover (${themeName}, ${accentVar})`,
          readProp(primaryDecl, 'color'),
          ['var(--tg-surface)', readProp(primaryHoverDecl, 'background')],
          scopedTokens,
        );
        assertAaContrast(
          `tg-cand-btn--utility (${themeName}, ${accentVar})`,
          readProp(utilityDecl, 'color'),
          ['var(--tg-surface)'],
          scopedTokens,
        );
        assertAaContrast(
          `tg-cand-btn--utility:hover (${themeName}, ${accentVar})`,
          readProp(utilityDecl, 'color'),
          ['var(--tg-surface)', readProp(utilityHoverDecl, 'background')],
          scopedTokens,
        );
      }

      const dismissDecl = extractRuleDeclarations(thinkingCss, /^\.tg-cand-btn--dismiss$/);
      assertAaContrast(`tg-cand-btn--dismiss (${themeName})`, readProp(dismissDecl, 'color'), ['var(--tg-surface)'], tgTokens);

      for (const kind of cardKinds) {
        const baseDecl = extractRuleDeclarations(thinkingCss, new RegExp(`^\\.tg-card-kind--${kind}$`));
        const darkTgDecl =
          themeName === 'dark'
            ? extractRuleDeclarations(thinkingCss, new RegExp(`^\\[data-theme='dark'\\]\\s+\\.tg-card-kind--${kind}$`))
            : '';
        const mcpDarkOverride =
          themeName === 'dark'
            ? extractRuleDeclarations(
                mcpAppCss,
                new RegExp(`^\\.mcp-shell\\[data-theme='dark'\\]\\s+\\.mcp-canvas-host\\s+\\.tg-card\\s+\\.tg-card-kind--${kind}$`),
              )
            : '';
        const mcpBaseOverride = extractRuleDeclarations(
          mcpAppCss,
          new RegExp(`^\\.mcp-canvas-host\\s+\\.tg-card\\s+\\.tg-card-kind--${kind}$`),
        );
        const fg = /(?:^|[;\s])color\s*:/.test(mcpDarkOverride)
          ? readProp(mcpDarkOverride, 'color')
          : /(?:^|[;\s])color\s*:/.test(mcpBaseOverride)
            ? readProp(mcpBaseOverride, 'color')
            : /(?:^|[;\s])color\s*:/.test(darkTgDecl)
              ? readProp(darkTgDecl, 'color')
              : readProp(baseDecl, 'color');
        const combinedTokens: Record<string, string> = { ...mcpTokens, ...tgTokens };
        assertAaContrast(`tg-card-kind--${kind} (${themeName}) on tg-surface`, fg, ['var(--tg-surface)'], combinedTokens);
        if (/background\s*:/.test(darkTgDecl) || /background\s*:/.test(baseDecl)) {
          const bg = /background\s*:/.test(darkTgDecl)
            ? readProp(darkTgDecl, 'background')
            : readProp(baseDecl, 'background');
          assertAaContrast(
            `tg-card-kind--${kind} (${themeName}) on tinted bg`,
            fg,
            ['var(--tg-surface)', bg],
            combinedTokens,
          );
        }
      }
    });

    it(`${themeName} 主题下 MCP 顶栏、分诊条、大纲状态徽章、文献胶囊与类型标题均满足 WCAG AA`, () => {
      const modeDesktop = extractRuleDeclarations(mcpAppCss, /^\.mcp-mode-pill\.is-desktop$/);
      assertAaContrast(
        `mcp-mode-pill.is-desktop (${themeName}) on header-bg`,
        readProp(modeDesktop, 'color'),
        ['var(--paper)', 'var(--header-bg)', readProp(modeDesktop, 'background')],
        mcpTokens,
      );

      const modeStreaming = extractRuleDeclarations(mcpAppCss, /^\.mcp-mode-pill\.is-streaming$/);
      assertAaContrast(
        `mcp-mode-pill.is-streaming (${themeName}) on header-bg`,
        readProp(modeStreaming, 'color'),
        ['var(--paper)', 'var(--header-bg)', readProp(modeStreaming, 'background')],
        mcpTokens,
      );

      const allClear = extractRuleDeclarations(mcpAppCss, /^\.mcp-all-clear-pill$/);
      assertAaContrast(
        `mcp-all-clear-pill (${themeName}) on bg-accent`,
        readProp(allClear, 'color'),
        ['var(--bg-accent)', readProp(allClear, 'background')],
        mcpTokens,
      );

      const nextBlocker = extractRuleDeclarations(mcpAppCss, /^\.mcp-next-blocker-btn$/);
      const nextBlockerHover = extractRuleDeclarations(mcpAppCss, /^\.mcp-next-blocker-btn:hover$/);
      assertAaContrast(
        `mcp-next-blocker-btn (${themeName}) on bg-accent`,
        readProp(nextBlocker, 'color'),
        ['var(--bg-accent)', readProp(nextBlocker, 'background')],
        mcpTokens,
      );
      assertAaContrast(
        `mcp-next-blocker-btn:hover (${themeName}) on bg-accent`,
        readProp(nextBlocker, 'color'),
        ['var(--bg-accent)', readProp(nextBlockerHover, 'background')],
        mcpTokens,
      );

      const dangerBtn = extractRuleDeclarations(mcpAppCss, /^\.mcp-btn--danger$/);
      assertAaContrast(`mcp-btn--danger (${themeName})`, readProp(dangerBtn, 'color'), ['var(--panel)'], mcpTokens);

      const primaryBtn = extractRuleDeclarations(mcpAppCss, /^\.mcp-btn\.is-primary$/);
      assertAaContrast(
        `mcp-btn.is-primary (${themeName})`,
        readProp(primaryBtn, 'color'),
        [readProp(primaryBtn, 'background')],
        mcpTokens,
      );

      for (const status of devStatuses) {
        const decl = extractRuleDeclarations(mcpAppCss, new RegExp(`^\\.mcp-status-pill--${status}$`));
        for (const surface of ['var(--panel)', 'var(--paper)']) {
          assertAaContrast(
            `mcp-status-pill--${status} (${themeName}) on ${surface}`,
            readProp(decl, 'color'),
            [surface, readProp(decl, 'background')],
            mcpTokens,
          );
        }
      }

      const baseStatusPill = extractRuleDeclarations(mcpAppCss, /^\.mcp-status-pill$/);
      const unsetStatusPill = extractRuleDeclarations(mcpAppCss, /^\.mcp-status-pill\.is-unset$/);
      const unsetOpacityRaw = /opacity\s*:\s*([0-9.]+);/.exec(unsetStatusPill)?.[1];
      assertAaContrast(
        `mcp-status-pill.is-unset (${themeName})`,
        readProp(baseStatusPill, 'color'),
        ['var(--panel)', readProp(baseStatusPill, 'background')],
        mcpTokens,
        4.5,
        unsetOpacityRaw ? Number.parseFloat(unsetOpacityRaw) : 1,
      );

      const candTag = extractRuleDeclarations(mcpAppCss, /^\.mcp-cand-tag$/);
      assertAaContrast(
        `mcp-cand-tag (${themeName})`,
        readProp(candTag, 'color'),
        ['var(--panel)', readProp(candTag, 'background')],
        mcpTokens,
      );

      const refChip = extractRuleDeclarations(mcpAppCss, /^\.mcp-ref-chip$/);
      const refChipHover = extractRuleDeclarations(mcpAppCss, /^\.mcp-ref-chip:hover$/);
      assertAaContrast(
        `mcp-ref-chip (${themeName})`,
        readProp(refChip, 'color'),
        ['var(--panel)', readProp(refChip, 'background')],
        mcpTokens,
      );
      assertAaContrast(
        `mcp-ref-chip:hover (${themeName})`,
        readProp(refChip, 'color'),
        ['var(--panel)', readProp(refChipHover, 'background').replace(/\s*!important$/, '')],
        mcpTokens,
      );

      const triageRisk = extractRuleDeclarations(mcpAppCss, /^\.mcp-triage-risk-badge$/);
      assertAaContrast(
        `mcp-triage-risk-badge (${themeName})`,
        readProp(triageRisk, 'color'),
        ['var(--paper)', readProp(triageRisk, 'background')],
        mcpTokens,
      );

      const kindBadgeBase = extractRuleDeclarations(mcpAppCss, /^\.mcp-kind-badge$/);
      for (const kind of cardKinds) {
        const kindDecl = extractRuleDeclarations(mcpAppCss, new RegExp(`^\\.mcp-kind-badge--${kind}$`));
        const scopedTokens: Record<string, string> = {
          ...mcpTokens,
          ...extractTokens(kindDecl),
        };
        assertAaContrast(
          `mcp-kind-badge--${kind} (${themeName}) on panel`,
          readProp(kindBadgeBase, 'color'),
          ['var(--panel)'],
          scopedTokens,
        );
      }
    });
  }
});

describe('UI 去 AI 味收口守卫：空画布双主题对比度、零霓虹描边、瑞士索引块与去装饰扫光', () => {
  const thinkingPaneTsx = fs.readFileSync(
    new URL('../features/thinking/ThinkingGraphPane.tsx', import.meta.url),
    'utf8',
  );

  it('空画布主/次 CTA 在浅深双主题下均满足 WCAG AA >= 4.5:1 且无渐变发光球', () => {
    assert.doesNotMatch(thinkingCss, /\.tg-empty-orb\b/);
    assert.doesNotMatch(thinkingPaneTsx, /tg-empty-orb/);
    assert.match(thinkingPaneTsx, /<BrandMark\s+size=\{38\}\s*\/>/);

    const sampleBase = extractRuleDeclarations(thinkingCss, /^\.tg-pane\s+\.tg-empty-sample-cta$/);
    const sampleDark = extractRuleDeclarations(
      thinkingCss,
      /^\[data-theme='dark'\]\s+\.tg-pane\s+\.tg-empty-sample-cta$/,
    );
    assertAaContrast(
      'empty sample CTA (light)',
      readProp(sampleBase, 'color'),
      [readProp(sampleBase, 'background')],
      lightTgTokens,
    );
    assertAaContrast(
      'empty sample CTA (dark)',
      readProp(sampleDark, 'color'),
      [readProp(sampleBase, 'background')],
      darkTgTokens,
    );

    for (const [label, sel] of [
      ['empty primary CTA', /^\.tg-pane\s+\.tg-empty-primary-cta$/],
      ['empty ref CTA', /^\.tg-empty-ref-cta$/],
      ['empty model CTA', /^\.tg-pane\s+\.tg-empty-model-cta$/],
    ] as const) {
      const decl = extractRuleDeclarations(thinkingCss, sel);
      assertAaContrast(`${label} (light)`, readProp(decl, 'color'), [readProp(decl, 'background')], lightTgTokens);
      assertAaContrast(`${label} (dark)`, readProp(decl, 'color'), [readProp(decl, 'background')], darkTgTokens);
    }
  });

  it('Web 暗色 .glass-surface 移除多色渐变边框与紫晕，进度条单色化，卡片索引块收敛为 4×13px 且撤除扫光', () => {
    const darkGlass = extractRuleDeclarations(stylesCss, /^\[data-theme='dark'\]\s+\.glass-surface$/);
    assert.doesNotMatch(darkGlass, /linear-gradient\(/);
    assert.doesNotMatch(darkGlass, /#9c83ef/i);

    const progressFill = extractRuleDeclarations(workspaceCss, /^\.ps-progress-fill$/);
    assert.doesNotMatch(progressFill, /linear-gradient\(/);

    const cardRail = extractRuleDeclarations(workspaceCss, /^\.ps-card-rail$/);
    assert.match(cardRail, /\bwidth\s*:\s*4px\s*;/);
    assert.match(cardRail, /\bheight\s*:\s*13px\s*;/);
    assert.doesNotMatch(cardRail, /\bposition\s*:\s*absolute\s*;/);

    assert.doesNotMatch(thinkingCss, /\.tg-aurora-sweep\b/);
    assert.doesNotMatch(thinkingPaneTsx, /tg-aurora-sweep/);
    assert.match(thinkingPaneTsx, /hideEmojiIcons\s*=\s*true/);
    assert.match(thinkingCardTsx, /hideEmojiIcons\s*=\s*true/);
  });
});
