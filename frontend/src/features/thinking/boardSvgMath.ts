import { escapeXml } from './boardSvgText.ts';

const MATH_SERIF_FONT =
  "'STIX Two Math', 'Cambria Math', 'Times New Roman', Georgia, serif";
const MATH_TEXT_FONT =
  "-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif";

const GREEK_AND_SYMBOLS: Record<string, { ch: string; italic?: boolean; spacing?: 'bin' | 'rel' | 'ord' }> = {
  // Lowercase Greek (math italic by convention)
  alpha: { ch: 'α', italic: true },
  beta: { ch: 'β', italic: true },
  gamma: { ch: 'γ', italic: true },
  delta: { ch: 'δ', italic: true },
  epsilon: { ch: 'ε', italic: true },
  varepsilon: { ch: 'ε', italic: true },
  zeta: { ch: 'ζ', italic: true },
  eta: { ch: 'η', italic: true },
  theta: { ch: 'θ', italic: true },
  vartheta: { ch: 'ϑ', italic: true },
  iota: { ch: 'ι', italic: true },
  kappa: { ch: 'κ', italic: true },
  lambda: { ch: 'λ', italic: true },
  mu: { ch: 'μ', italic: true },
  nu: { ch: 'ν', italic: true },
  xi: { ch: 'ξ', italic: true },
  pi: { ch: 'π', italic: true },
  varpi: { ch: 'ϖ', italic: true },
  rho: { ch: 'ρ', italic: true },
  varrho: { ch: 'ϱ', italic: true },
  sigma: { ch: 'σ', italic: true },
  varsigma: { ch: 'ς', italic: true },
  tau: { ch: 'τ', italic: true },
  upsilon: { ch: 'υ', italic: true },
  phi: { ch: 'ϕ', italic: true },
  varphi: { ch: 'φ', italic: true },
  chi: { ch: 'χ', italic: true },
  psi: { ch: 'ψ', italic: true },
  omega: { ch: 'ω', italic: true },
  // Uppercase Greek (upright)
  Gamma: { ch: 'Γ' },
  Delta: { ch: 'Δ' },
  Theta: { ch: 'Θ' },
  Lambda: { ch: 'Λ' },
  Xi: { ch: 'Ξ' },
  Pi: { ch: 'Π' },
  Sigma: { ch: 'Σ' },
  Upsilon: { ch: 'Υ' },
  Phi: { ch: 'Φ' },
  Psi: { ch: 'Ψ' },
  Omega: { ch: 'Ω' },
  // Binary operators
  pm: { ch: '±', spacing: 'bin' },
  mp: { ch: '∓', spacing: 'bin' },
  times: { ch: '×', spacing: 'bin' },
  cdot: { ch: '·', spacing: 'bin' },
  div: { ch: '÷', spacing: 'bin' },
  ast: { ch: '∗', spacing: 'bin' },
  star: { ch: '⋆', spacing: 'bin' },
  circ: { ch: '∘', spacing: 'bin' },
  bullet: { ch: '•', spacing: 'bin' },
  oplus: { ch: '⊕', spacing: 'bin' },
  ominus: { ch: '⊖', spacing: 'bin' },
  otimes: { ch: '⊗', spacing: 'bin' },
  odot: { ch: '⊙', spacing: 'bin' },
  cup: { ch: '∪', spacing: 'bin' },
  cap: { ch: '∩', spacing: 'bin' },
  land: { ch: '∧', spacing: 'bin' },
  wedge: { ch: '∧', spacing: 'bin' },
  lor: { ch: '∨', spacing: 'bin' },
  vee: { ch: '∨', spacing: 'bin' },
  setminus: { ch: '∖', spacing: 'bin' },
  // Relations
  le: { ch: '≤', spacing: 'rel' },
  leq: { ch: '≤', spacing: 'rel' },
  leqslant: { ch: '≤', spacing: 'rel' },
  ge: { ch: '≥', spacing: 'rel' },
  geq: { ch: '≥', spacing: 'rel' },
  geqslant: { ch: '≥', spacing: 'rel' },
  ne: { ch: '≠', spacing: 'rel' },
  neq: { ch: '≠', spacing: 'rel' },
  approx: { ch: '≈', spacing: 'rel' },
  equiv: { ch: '≡', spacing: 'rel' },
  sim: { ch: '∼', spacing: 'rel' },
  simeq: { ch: '≃', spacing: 'rel' },
  cong: { ch: '≅', spacing: 'rel' },
  propto: { ch: '∝', spacing: 'rel' },
  ll: { ch: '≪', spacing: 'rel' },
  gg: { ch: '≫', spacing: 'rel' },
  in: { ch: '∈', spacing: 'rel' },
  notin: { ch: '∉', spacing: 'rel' },
  ni: { ch: '∋', spacing: 'rel' },
  subset: { ch: '⊂', spacing: 'rel' },
  subseteq: { ch: '⊆', spacing: 'rel' },
  supset: { ch: '⊃', spacing: 'rel' },
  supseteq: { ch: '⊇', spacing: 'rel' },
  to: { ch: '→', spacing: 'rel' },
  rightarrow: { ch: '→', spacing: 'rel' },
  leftarrow: { ch: '←', spacing: 'rel' },
  leftrightarrow: { ch: '↔', spacing: 'rel' },
  Rightarrow: { ch: '⇒', spacing: 'rel' },
  Leftarrow: { ch: '⇐', spacing: 'rel' },
  Leftrightarrow: { ch: '⇔', spacing: 'rel' },
  implies: { ch: '⇒', spacing: 'rel' },
  iff: { ch: '⇔', spacing: 'rel' },
  mapsto: { ch: '↦', spacing: 'rel' },
  perp: { ch: '⊥', spacing: 'rel' },
  parallel: { ch: '∥', spacing: 'rel' },
  mid: { ch: '∣', spacing: 'rel' },
  // Misc math symbols
  infty: { ch: '∞' },
  partial: { ch: '∂' },
  nabla: { ch: '∇' },
  forall: { ch: '∀' },
  exists: { ch: '∃' },
  nexists: { ch: '∄' },
  neg: { ch: '¬' },
  lnot: { ch: '¬' },
  emptyset: { ch: '∅' },
  varnothing: { ch: '∅' },
  dots: { ch: '…' },
  ldots: { ch: '…' },
  cdots: { ch: '⋯' },
  vdots: { ch: '⋮' },
  ddots: { ch: '⋱' },
  angle: { ch: '∠' },
  triangle: { ch: '△' },
  therefore: { ch: '∴', spacing: 'rel' },
  because: { ch: '∵', spacing: 'rel' },
  prime: { ch: '′' },
  ell: { ch: 'ℓ', italic: true },
  hbar: { ch: 'ℏ', italic: true },
  Re: { ch: 'ℜ' },
  Im: { ch: 'ℑ' },
  aleph: { ch: 'ℵ' },
  percent: { ch: '%' },
  '%': { ch: '%' },
  '#': { ch: '#' },
  '&': { ch: '&' },
  _: { ch: '_' },
  $: { ch: '$' },
  '{': { ch: '{' },
  '}': { ch: '}' },
  '|': { ch: '‖' },
  langle: { ch: '⟨' },
  rangle: { ch: '⟩' },
  lfloor: { ch: '⌊' },
  rfloor: { ch: '⌋' },
  lceil: { ch: '⌈' },
  rceil: { ch: '⌉' },
  backslash: { ch: '\\' },
};

const BIG_OPERATORS: Record<string, { ch: string; limits: boolean; scale: number }> = {
  sum: { ch: '∑', limits: true, scale: 1.42 },
  prod: { ch: '∏', limits: true, scale: 1.42 },
  coprod: { ch: '∐', limits: true, scale: 1.42 },
  int: { ch: '∫', limits: false, scale: 1.48 },
  iint: { ch: '∬', limits: false, scale: 1.48 },
  iiint: { ch: '∭', limits: false, scale: 1.48 },
  oint: { ch: '∮', limits: false, scale: 1.48 },
  bigcup: { ch: '⋃', limits: true, scale: 1.38 },
  bigcap: { ch: '⋂', limits: true, scale: 1.38 },
  bigoplus: { ch: '⨁', limits: true, scale: 1.38 },
  bigotimes: { ch: '⨂', limits: true, scale: 1.38 },
};

const NAMED_FUNCTIONS: Record<string, { text: string; limits?: boolean }> = {
  sin: { text: 'sin' },
  cos: { text: 'cos' },
  tan: { text: 'tan' },
  cot: { text: 'cot' },
  sec: { text: 'sec' },
  csc: { text: 'csc' },
  arcsin: { text: 'arcsin' },
  arccos: { text: 'arccos' },
  arctan: { text: 'arctan' },
  sinh: { text: 'sinh' },
  cosh: { text: 'cosh' },
  tanh: { text: 'tanh' },
  log: { text: 'log' },
  ln: { text: 'ln' },
  lg: { text: 'lg' },
  exp: { text: 'exp' },
  lim: { text: 'lim', limits: true },
  limsup: { text: 'lim sup', limits: true },
  liminf: { text: 'lim inf', limits: true },
  max: { text: 'max', limits: true },
  min: { text: 'min', limits: true },
  sup: { text: 'sup', limits: true },
  inf: { text: 'inf', limits: true },
  arg: { text: 'arg' },
  argmax: { text: 'arg max', limits: true },
  argmin: { text: 'arg min', limits: true },
  det: { text: 'det' },
  dim: { text: 'dim' },
  ker: { text: 'ker' },
  deg: { text: 'deg' },
  gcd: { text: 'gcd' },
  Pr: { text: 'Pr' },
  softmax: { text: 'softmax' },
  sigmoid: { text: 'sigmoid' },
  mod: { text: 'mod' },
  pmod: { text: 'mod' },
};

const BLACKBOARD_BOLD: Record<string, string> = {
  C: 'ℂ', E: '𝔼', F: '𝔽', H: 'ℍ', I: '𝕀', N: 'ℕ', P: 'ℙ', Q: 'ℚ', R: 'ℝ', Z: 'ℤ',
  '1': '𝟙',
};

const CALLIGRAPHIC: Record<string, string> = {
  A: '𝒜', B: 'ℬ', C: '𝒞', D: '𝒟', E: 'ℰ', F: 'ℱ', G: '𝒢', H: 'ℋ', I: 'ℐ',
  J: '𝒥', K: '𝒦', L: 'ℒ', M: 'ℳ', N: '𝒩', O: '𝒪', P: '𝒫', Q: '𝒬', R: 'ℛ',
  S: '𝒮', T: '𝒯', U: '𝒰', V: '𝒱', W: '𝒲', X: '𝒳', Y: '𝒴', Z: '𝒵',
};

const SPACE_COMMANDS: Record<string, number> = {
  ',': 0.17,
  ':': 0.22,
  ';': 0.28,
  '!': -0.1,
  ' ': 0.28,
  quad: 0.85,
  qquad: 1.6,
  enspace: 0.45,
  thinspace: 0.17,
};

type AccentKind = 'hat' | 'bar' | 'overline' | 'underline' | 'vec' | 'tilde' | 'dot' | 'ddot';

type MathAst =
  | { type: 'row'; items: MathAst[] }
  | {
      type: 'atom';
      text: string;
      font: 'serif' | 'sans';
      italic?: boolean;
      bold?: boolean;
      spacing?: 'bin' | 'rel' | 'op' | 'punct' | 'ord';
      scale?: number;
      limits?: boolean;
    }
  | { type: 'space'; em: number }
  | { type: 'frac'; num: MathAst; den: MathAst }
  | { type: 'sqrt'; body: MathAst; index?: MathAst }
  | { type: 'script'; base: MathAst; sup?: MathAst; sub?: MathAst; limits?: boolean }
  | { type: 'delim'; left: string; right: string; body: MathAst }
  | { type: 'accent'; kind: AccentKind; body: MathAst }
  | { type: 'matrix'; env: string; rows: MathAst[][] };

export interface MathBox {
  width: number;
  ascent: number;
  descent: number;
  render(x: number, baselineY: number, color: string): string;
}

class TexParser {
  private readonly src: string;
  private pos = 0;

  constructor(src: string) {
    this.src = src;
  }

  parse(stopTokens: readonly string[] = []): MathAst {
    const items: MathAst[] = [];
    while (this.pos < this.src.length) {
      this.skipWhitespace();
      if (this.pos >= this.src.length) break;
      if (stopTokens.length > 0 && this.matchesStop(stopTokens)) break;

      const ch = this.src[this.pos]!;
      if (ch === '}') break;

      const atom = this.parseScripted();
      if (atom) items.push(atom);
    }
    return items.length === 1 ? items[0]! : { type: 'row', items };
  }

  private skipWhitespace(): void {
    while (this.pos < this.src.length && /\s/.test(this.src[this.pos]!)) {
      this.pos += 1;
    }
  }

  private matchesStop(stopTokens: readonly string[]): boolean {
    for (const tok of stopTokens) {
      if (this.src.startsWith(tok, this.pos)) {
        if (tok.startsWith('\\') && /[a-zA-Z]$/.test(tok)) {
          const next = this.src[this.pos + tok.length] ?? '';
          if (/[a-zA-Z]/.test(next)) continue;
        }
        return true;
      }
    }
    return false;
  }

  private parseScripted(): MathAst | null {
    const base = this.parsePrimary();
    if (!base) return null;

    let sup: MathAst | undefined;
    let sub: MathAst | undefined;
    let explicitLimits: boolean | undefined;

    while (this.pos < this.src.length) {
      this.skipWhitespace();
      if (this.src.startsWith('\\limits', this.pos) && !/[a-zA-Z]/.test(this.src[this.pos + 7] ?? '')) {
        this.pos += 7;
        explicitLimits = true;
        continue;
      }
      if (this.src.startsWith('\\nolimits', this.pos) && !/[a-zA-Z]/.test(this.src[this.pos + 9] ?? '')) {
        this.pos += 9;
        explicitLimits = false;
        continue;
      }
      const ch = this.src[this.pos];
      if (ch === '^') {
        this.pos += 1;
        sup = this.parseGroupOrAtom();
      } else if (ch === '_') {
        this.pos += 1;
        sub = this.parseGroupOrAtom();
      } else if (ch === "'") {
        let primes = '';
        while (this.src[this.pos] === "'") {
          primes += '′';
          this.pos += 1;
        }
        const primeNode: MathAst = { type: 'atom', text: primes, font: 'serif' };
        sup = sup ? { type: 'row', items: [sup, primeNode] } : primeNode;
      } else {
        break;
      }
    }

    if (!sup && !sub) return base;
    const baseLimits = base.type === 'atom' ? Boolean(base.limits) : false;
    return {
      type: 'script',
      base,
      sup,
      sub,
      limits: explicitLimits ?? baseLimits,
    };
  }

  private parseGroupOrAtom(): MathAst {
    this.skipWhitespace();
    if (this.pos >= this.src.length) return { type: 'row', items: [] };
    if (this.src[this.pos] === '{') {
      this.pos += 1;
      const inner = this.parse(['}']);
      if (this.src[this.pos] === '}') this.pos += 1;
      return inner;
    }
    return this.parsePrimary() ?? { type: 'row', items: [] };
  }

  private parseRawBraceText(): string {
    this.skipWhitespace();
    if (this.pos >= this.src.length) return '';
    if (this.src[this.pos] !== '{') {
      const ch = this.src[this.pos]!;
      this.pos += 1;
      return ch;
    }
    this.pos += 1;
    let depth = 1;
    const start = this.pos;
    while (this.pos < this.src.length && depth > 0) {
      const ch = this.src[this.pos]!;
      if (ch === '\\' && this.pos + 1 < this.src.length) {
        this.pos += 2;
        continue;
      }
      if (ch === '{') depth += 1;
      else if (ch === '}') depth -= 1;
      if (depth > 0) this.pos += 1;
    }
    const text = this.src.slice(start, this.pos);
    if (this.src[this.pos] === '}') this.pos += 1;
    return text.replace(/\\([%&#_{}$])/g, '$1');
  }

  private parseDelimiterToken(): string {
    this.skipWhitespace();
    if (this.pos >= this.src.length) return '.';
    const ch = this.src[this.pos]!;
    if (ch === '\\') {
      this.pos += 1;
      const cmd = this.readCommandName();
      if (cmd === '{') return '{';
      if (cmd === '}') return '}';
      if (cmd === '|') return '‖';
      if (cmd === 'langle') return '⟨';
      if (cmd === 'rangle') return '⟩';
      if (cmd === 'lfloor') return '⌊';
      if (cmd === 'rfloor') return '⌋';
      if (cmd === 'lceil') return '⌈';
      if (cmd === 'rceil') return '⌉';
      if (cmd === 'lvert' || cmd === 'rvert') return '|';
      if (cmd === 'lVert' || cmd === 'rVert') return '‖';
      return GREEK_AND_SYMBOLS[cmd]?.ch ?? cmd;
    }
    this.pos += 1;
    return ch;
  }

  private readCommandName(): string {
    if (this.pos >= this.src.length) return '';
    const first = this.src[this.pos]!;
    if (!/[a-zA-Z]/.test(first)) {
      this.pos += 1;
      return first;
    }
    const start = this.pos;
    while (this.pos < this.src.length && /[a-zA-Z]/.test(this.src[this.pos]!)) {
      this.pos += 1;
    }
    return this.src.slice(start, this.pos);
  }

  private parsePrimary(): MathAst | null {
    this.skipWhitespace();
    if (this.pos >= this.src.length) return null;
    const ch = this.src[this.pos]!;

    if (ch === '{') {
      this.pos += 1;
      const inner = this.parse(['}']);
      if (this.src[this.pos] === '}') this.pos += 1;
      return inner;
    }

    if (ch === '\\') {
      this.pos += 1;
      const cmd = this.readCommandName();
      return this.handleCommand(cmd);
    }

    // Consume contiguous digits/decimal numbers as upright number token
    if (/[0-9]/.test(ch)) {
      const start = this.pos;
      while (this.pos < this.src.length && /[0-9.]/.test(this.src[this.pos]!)) {
        this.pos += 1;
      }
      return { type: 'atom', text: this.src.slice(start, this.pos), font: 'serif', italic: false };
    }

    // Single ASCII letter -> italic math variable
    if (/[a-zA-Z]/.test(ch)) {
      this.pos += 1;
      return { type: 'atom', text: ch, font: 'serif', italic: true };
    }

    this.pos += 1;
    if (ch === '+' || ch === '-' || ch === '*') {
      return { type: 'atom', text: ch === '-' ? '−' : ch, font: 'serif', spacing: 'bin' };
    }
    if (ch === '=' || ch === '<' || ch === '>' || ch === ':') {
      return { type: 'atom', text: ch, font: 'serif', spacing: 'rel' };
    }
    if (ch === ',' || ch === ';') {
      return { type: 'atom', text: ch, font: 'serif', spacing: 'punct' };
    }
    if (/[\u3000-\u9fff\uf900-\ufaff\uac00-\ud7af]/.test(ch)) {
      return { type: 'atom', text: ch, font: 'sans', italic: false };
    }
    return { type: 'atom', text: ch, font: 'serif' };
  }

  private handleCommand(cmd: string): MathAst | null {
    if (!cmd) return null;
    if (cmd === '\\') return { type: 'space', em: 0.4 };

    // Style sizing directives that wrap next atom or just ignore gracefully
    if (
      cmd === 'displaystyle' ||
      cmd === 'textstyle' ||
      cmd === 'scriptstyle' ||
      cmd === 'scriptscriptstyle' ||
      cmd === 'big' ||
      cmd === 'Big' ||
      cmd === 'bigg' ||
      cmd === 'Bigg' ||
      cmd === 'bigl' ||
      cmd === 'bigr' ||
      cmd === 'Bigl' ||
      cmd === 'Bigr'
    ) {
      return null;
    }

    if (Object.hasOwn(SPACE_COMMANDS, cmd)) {
      return { type: 'space', em: SPACE_COMMANDS[cmd]! };
    }

    if (cmd === 'frac' || cmd === 'dfrac' || cmd === 'tfrac' || cmd === 'cfrac') {
      const num = this.parseGroupOrAtom();
      const den = this.parseGroupOrAtom();
      return { type: 'frac', num, den };
    }

    if (cmd === 'sqrt') {
      this.skipWhitespace();
      let index: MathAst | undefined;
      if (this.src[this.pos] === '[') {
        this.pos += 1;
        index = this.parse([']']);
        if (this.src[this.pos] === ']') this.pos += 1;
      }
      const body = this.parseGroupOrAtom();
      return { type: 'sqrt', body, index };
    }

    if (cmd === 'left') {
      const left = this.parseDelimiterToken();
      const body = this.parse(['\\right']);
      let right = '.';
      if (this.src.startsWith('\\right', this.pos)) {
        this.pos += 6;
        right = this.parseDelimiterToken();
      }
      return { type: 'delim', left, right, body };
    }

    if (cmd === 'right') {
      // Unmatched \right fallback: consume delimiter cleanly
      const d = this.parseDelimiterToken();
      return d === '.' ? null : { type: 'atom', text: d, font: 'serif' };
    }

    if (cmd === 'begin') {
      const env = this.parseRawBraceText().trim();
      return this.parseEnvironment(env);
    }

    if (
      cmd === 'hat' ||
      cmd === 'widehat' ||
      cmd === 'bar' ||
      cmd === 'overline' ||
      cmd === 'underline' ||
      cmd === 'vec' ||
      cmd === 'tilde' ||
      cmd === 'widetilde' ||
      cmd === 'dot' ||
      cmd === 'ddot'
    ) {
      const normKind: AccentKind =
        cmd === 'widehat' ? 'hat' : cmd === 'widetilde' ? 'tilde' : (cmd as AccentKind);
      return { type: 'accent', kind: normKind, body: this.parseGroupOrAtom() };
    }

    if (cmd === 'text' || cmd === 'textrm' || cmd === 'textsf' || cmd === 'mbox' || cmd === 'hbox') {
      const raw = this.parseRawBraceText();
      return { type: 'atom', text: raw, font: 'sans', italic: false };
    }

    if (cmd === 'mathrm' || cmd === 'operatorname' || cmd === 'rm') {
      const raw = this.parseRawBraceText();
      return { type: 'atom', text: raw, font: 'serif', italic: false, spacing: 'op' };
    }

    if (cmd === 'mathbf' || cmd === 'boldsymbol' || cmd === 'bm' || cmd === 'textbf') {
      const inner = this.parseGroupOrAtom();
      return applyStyle(inner, { bold: true, italic: cmd === 'boldsymbol' || cmd === 'bm' });
    }

    if (cmd === 'mathit' || cmd === 'textit') {
      return applyStyle(this.parseGroupOrAtom(), { italic: true });
    }

    if (cmd === 'mathbb') {
      const raw = this.parseRawBraceText();
      const mapped = Array.from(raw)
        .map((c) => BLACKBOARD_BOLD[c] ?? c)
        .join('');
      return { type: 'atom', text: mapped, font: 'serif', italic: false };
    }

    if (cmd === 'mathcal' || cmd === 'mathscr') {
      const raw = this.parseRawBraceText();
      const mapped = Array.from(raw)
        .map((c) => CALLIGRAPHIC[c] ?? c)
        .join('');
      return { type: 'atom', text: mapped, font: 'serif', italic: false };
    }

    if (cmd === 'color' || cmd === 'textcolor') {
      this.parseRawBraceText(); // discard color arg to preserve theme contrast
      if (cmd === 'textcolor') return this.parseGroupOrAtom();
      return null;
    }

    if (Object.hasOwn(BIG_OPERATORS, cmd)) {
      const op = BIG_OPERATORS[cmd]!;
      return {
        type: 'atom',
        text: op.ch,
        font: 'serif',
        spacing: 'op',
        scale: op.scale,
        limits: op.limits,
      };
    }

    if (Object.hasOwn(NAMED_FUNCTIONS, cmd)) {
      const fn = NAMED_FUNCTIONS[cmd]!;
      return {
        type: 'atom',
        text: fn.text,
        font: 'serif',
        italic: false,
        spacing: 'op',
        limits: fn.limits,
      };
    }

    if (Object.hasOwn(GREEK_AND_SYMBOLS, cmd)) {
      const sym = GREEK_AND_SYMBOLS[cmd]!;
      return {
        type: 'atom',
        text: sym.ch,
        font: 'serif',
        italic: sym.italic,
        spacing: sym.spacing ?? 'ord',
      };
    }

    // Unknown command graceful fallback: render command text cleanly without leading slash crash
    return { type: 'atom', text: cmd, font: 'serif', italic: false };
  }

  private parseEnvironment(env: string): MathAst {
    const endTok = `\\end{${env}}`;
    const rows: MathAst[][] = [];
    let currentRow: MathAst[] = [];

    while (this.pos < this.src.length) {
      const cell = this.parse(['&', '\\\\', endTok]);
      currentRow.push(cell);
      this.skipWhitespace();
      if (this.src.startsWith('&', this.pos)) {
        this.pos += 1;
        continue;
      }
      if (this.src.startsWith('\\\\', this.pos)) {
        this.pos += 2;
        // Skip optional spacing argument like \\[4pt]
        this.skipWhitespace();
        if (this.src[this.pos] === '[') {
          const closeBracket = this.src.indexOf(']', this.pos);
          if (closeBracket >= 0) this.pos = closeBracket + 1;
        }
        rows.push(currentRow);
        currentRow = [];
        continue;
      }
      if (this.src.startsWith(endTok, this.pos)) {
        this.pos += endTok.length;
        break;
      }
      break;
    }
    if (currentRow.length > 0 && !(currentRow.length === 1 && isEmptyAst(currentRow[0]!))) {
      rows.push(currentRow);
    }
    return { type: 'matrix', env, rows };
  }
}

function isEmptyAst(ast: MathAst): boolean {
  return ast.type === 'row' && ast.items.length === 0;
}

function applyStyle(ast: MathAst, style: { bold?: boolean; italic?: boolean }): MathAst {
  if (ast.type === 'atom') {
    return {
      ...ast,
      bold: style.bold ?? ast.bold,
      italic: style.italic ?? ast.italic,
    };
  }
  if (ast.type === 'row') {
    return { type: 'row', items: ast.items.map((item) => applyStyle(item, style)) };
  }
  return ast;
}

function measureMathStringWidth(text: string, fontSize: number, italic = false, bold = false): number {
  let em = 0;
  for (const ch of Array.from(text)) {
    const cp = ch.codePointAt(0) ?? 0;
    if (cp <= 0x20) {
      em += 0.28;
    } else if ('ilI1|.,:;!\'′'.includes(ch)) {
      em += 0.34;
    } else if ('()[]{}⟨⟩⌊⌋⌈⌉'.includes(ch)) {
      em += 0.38;
    } else if ('frtj'.includes(ch)) {
      em += 0.42;
    } else if ('mwMW∑∏⋃⋂⨁⨂'.includes(ch)) {
      em += 0.88;
    } else if ('∫∬∭∮'.includes(ch)) {
      em += ch === '∫' ? 0.56 : ch === '∬' ? 0.85 : 1.05;
    } else if ('·•∘'.includes(ch)) {
      em += 0.34;
    } else if ('−+×÷=<>≤≥≠≈≡∼≃≅∝±∓→←↔⇒⇐⇔↦∈∉⊂⊆⊃⊇∧∨∪∩'.includes(ch)) {
      em += 0.66;
    } else if ('≪≫'.includes(ch)) {
      em += 0.92;
    } else if (cp >= 0x1d400 && cp <= 0x1d7ff) {
      // Mathematical Alphanumeric Symbols (e.g. 𝒪, ℝ, 𝔼)
      em += 0.78;
    } else if (cp >= 0x2e80) {
      em += 1.02;
    } else if (ch >= 'A' && ch <= 'Z') {
      em += 0.7;
    } else if (ch >= '0' && ch <= '9') {
      em += 0.54;
    } else {
      em += 0.56;
    }
  }
  const styleFactor = (italic ? 1.04 : 1.0) * (bold ? 1.06 : 1.0);
  return em * fontSize * styleFactor;
}

function emptyBox(fontSize: number): MathBox {
  return {
    width: 0,
    ascent: fontSize * 0.72,
    descent: fontSize * 0.2,
    render: () => '',
  };
}

function renderDelimiterSvg(
  delim: string,
  x: number,
  topY: number,
  bottomY: number,
  fontSize: number,
  color: string,
): { width: number; markup: string } {
  if (!delim || delim === '.') return { width: 0, markup: '' };
  const h = Math.max(fontSize * 1.15, bottomY - topY);
  const midY = (topY + bottomY) / 2;

  // Small delimiters render cleanly as serif glyphs
  if (h <= fontSize * 1.42) {
    const w = measureMathStringWidth(delim, fontSize);
    const baseline = midY + fontSize * 0.32;
    return {
      width: w,
      markup: `<text x="${(x + w / 2).toFixed(2)}" y="${baseline.toFixed(2)}" text-anchor="middle" font-size="${fontSize.toFixed(1)}" font-family="${MATH_SERIF_FONT}" fill="${color}">${escapeXml(delim)}</text>`,
    };
  }

  const sw = Math.max(1.0, fontSize * 0.085);
  const padY = 1;
  const y0 = topY + padY;
  const y1 = bottomY - padY;

  if (delim === '(' || delim === ')') {
    const w = Math.max(5.2, Math.min(9.5, fontSize * 0.44 + h * 0.05));
    const bow = w * 0.68;
    const d =
      delim === '('
        ? `M ${(x + w - 1).toFixed(2)} ${y0.toFixed(2)} Q ${(x + w - 1 - bow).toFixed(2)} ${midY.toFixed(2)}, ${(x + w - 1).toFixed(2)} ${y1.toFixed(2)}`
        : `M ${(x + 1).toFixed(2)} ${y0.toFixed(2)} Q ${(x + 1 + bow).toFixed(2)} ${midY.toFixed(2)}, ${(x + 1).toFixed(2)} ${y1.toFixed(2)}`;
    return {
      width: w,
      markup: `<path d="${d}" fill="none" stroke="${color}" stroke-width="${sw.toFixed(2)}" stroke-linecap="round" />`,
    };
  }

  if (delim === '[' || delim === ']' || delim === '⌊' || delim === '⌋' || delim === '⌈' || delim === '⌉') {
    const w = Math.max(5.0, fontSize * 0.42);
    const isLeft = delim === '[' || delim === '⌊' || delim === '⌈';
    const hasTop = delim === '[' || delim === ']' || delim === '⌈' || delim === '⌉';
    const hasBot = delim === '[' || delim === ']' || delim === '⌊' || delim === '⌋';
    const spineX = isLeft ? x + 1.4 : x + w - 1.4;
    const tipX = isLeft ? x + w - 0.8 : x + 0.8;
    const parts: string[] = [];
    if (hasTop) parts.push(`M ${tipX.toFixed(2)} ${y0.toFixed(2)} H ${spineX.toFixed(2)}`);
    else parts.push(`M ${spineX.toFixed(2)} ${y0.toFixed(2)}`);
    parts.push(`V ${y1.toFixed(2)}`);
    if (hasBot) parts.push(`H ${tipX.toFixed(2)}`);
    return {
      width: w,
      markup: `<path d="${parts.join(' ')}" fill="none" stroke="${color}" stroke-width="${sw.toFixed(2)}" stroke-linecap="square" stroke-linejoin="miter" />`,
    };
  }

  if (delim === '{' || delim === '}') {
    const w = Math.max(6.8, fontSize * 0.56);
    const r = Math.min(4.5, (y1 - y0) * 0.16);
    const midX = x + w * 0.52;
    const outerX = delim === '{' ? x + 1.0 : x + w - 1.0;
    const innerX = delim === '{' ? x + w - 0.8 : x + 0.8;
    const d =
      `M ${innerX.toFixed(2)} ${y0.toFixed(2)} ` +
      `Q ${midX.toFixed(2)} ${y0.toFixed(2)}, ${midX.toFixed(2)} ${(y0 + r).toFixed(2)} ` +
      `V ${(midY - r).toFixed(2)} ` +
      `Q ${midX.toFixed(2)} ${midY.toFixed(2)}, ${outerX.toFixed(2)} ${midY.toFixed(2)} ` +
      `Q ${midX.toFixed(2)} ${midY.toFixed(2)}, ${midX.toFixed(2)} ${(midY + r).toFixed(2)} ` +
      `V ${(y1 - r).toFixed(2)} ` +
      `Q ${midX.toFixed(2)} ${y1.toFixed(2)}, ${innerX.toFixed(2)} ${y1.toFixed(2)}`;
    return {
      width: w,
      markup: `<path d="${d}" fill="none" stroke="${color}" stroke-width="${sw.toFixed(2)}" stroke-linecap="round" />`,
    };
  }

  if (delim === '|' || delim === '‖') {
    const isDouble = delim === '‖';
    const w = isDouble ? Math.max(6.0, fontSize * 0.48) : Math.max(4.0, fontSize * 0.32);
    const markup = isDouble
      ? `<line x1="${(x + w * 0.32).toFixed(2)}" y1="${y0.toFixed(2)}" x2="${(x + w * 0.32).toFixed(2)}" y2="${y1.toFixed(2)}" stroke="${color}" stroke-width="${sw.toFixed(2)}" />` +
        `<line x1="${(x + w * 0.68).toFixed(2)}" y1="${y0.toFixed(2)}" x2="${(x + w * 0.68).toFixed(2)}" y2="${y1.toFixed(2)}" stroke="${color}" stroke-width="${sw.toFixed(2)}" />`
      : `<line x1="${(x + w / 2).toFixed(2)}" y1="${y0.toFixed(2)}" x2="${(x + w / 2).toFixed(2)}" y2="${y1.toFixed(2)}" stroke="${color}" stroke-width="${sw.toFixed(2)}" />`;
    return { width: w, markup };
  }

  if (delim === '⟨' || delim === '⟩') {
    const w = Math.max(5.5, fontSize * 0.46);
    const d =
      delim === '⟨'
        ? `M ${(x + w - 1).toFixed(2)} ${y0.toFixed(2)} L ${(x + 1.2).toFixed(2)} ${midY.toFixed(2)} L ${(x + w - 1).toFixed(2)} ${y1.toFixed(2)}`
        : `M ${(x + 1).toFixed(2)} ${y0.toFixed(2)} L ${(x + w - 1.2).toFixed(2)} ${midY.toFixed(2)} L ${(x + 1).toFixed(2)} ${y1.toFixed(2)}`;
    return {
      width: w,
      markup: `<path d="${d}" fill="none" stroke="${color}" stroke-width="${sw.toFixed(2)}" stroke-linecap="round" stroke-linejoin="round" />`,
    };
  }

  const w = measureMathStringWidth(delim, fontSize);
  const baseline = midY + fontSize * 0.32;
  return {
    width: w,
    markup: `<text x="${(x + w / 2).toFixed(2)}" y="${baseline.toFixed(2)}" text-anchor="middle" font-size="${fontSize.toFixed(1)}" font-family="${MATH_SERIF_FONT}" fill="${color}">${escapeXml(delim)}</text>`,
  };
}

function layoutMathAst(ast: MathAst, fontSize: number, displayStyle: boolean): MathBox {
  switch (ast.type) {
    case 'space':
      return {
        width: Math.max(0, ast.em * fontSize),
        ascent: fontSize * 0.72,
        descent: fontSize * 0.2,
        render: () => '',
      };

    case 'atom': {
      const effSize = fontSize * (ast.scale ?? 1);
      const textW = measureMathStringWidth(ast.text, effSize, ast.italic, ast.bold);
      const padL =
        ast.spacing === 'bin'
          ? fontSize * 0.18
          : ast.spacing === 'rel'
            ? fontSize * 0.24
            : ast.spacing === 'op'
              ? fontSize * (ast.scale ? 0.1 : 0.14)
              : 0;
      const padR =
        ast.spacing === 'bin'
          ? fontSize * 0.18
          : ast.spacing === 'rel'
            ? fontSize * 0.24
            : ast.spacing === 'punct'
              ? fontSize * 0.16
              : ast.spacing === 'op'
                ? fontSize * 0.16
                : 0;
      const totalW = padL + textW + padR;
      const yShift = ast.scale && ast.scale > 1.2 ? effSize * 0.08 : 0;
      const ascent = Math.max(fontSize * 0.74, effSize * 0.76 - yShift);
      const descent = Math.max(fontSize * 0.22, effSize * 0.24 + yShift);
      const fontFamily = ast.font === 'sans' ? MATH_TEXT_FONT : MATH_SERIF_FONT;
      const styleAttr = ast.italic ? ' font-style="italic"' : '';
      const weightAttr = ast.bold ? ' font-weight="700"' : '';
      return {
        width: totalW,
        ascent,
        descent,
        render: (x, baselineY, color) =>
          `<text x="${(x + padL).toFixed(2)}" y="${(baselineY + yShift).toFixed(2)}" font-size="${effSize.toFixed(1)}" font-family="${fontFamily}"${styleAttr}${weightAttr} fill="${color}">${escapeXml(ast.text)}</text>`,
      };
    }

    case 'row': {
      if (ast.items.length === 0) return emptyBox(fontSize);
      const boxes = ast.items.map((item) => layoutMathAst(item, fontSize, displayStyle));
      let width = 0;
      let ascent = fontSize * 0.72;
      let descent = fontSize * 0.2;
      const offsets: number[] = [];
      for (const box of boxes) {
        offsets.push(width);
        width += box.width;
        if (box.ascent > ascent) ascent = box.ascent;
        if (box.descent > descent) descent = box.descent;
      }
      return {
        width,
        ascent,
        descent,
        render: (x, baselineY, color) =>
          boxes.map((box, idx) => box.render(x + offsets[idx]!, baselineY, color)).join(''),
      };
    }

    case 'frac': {
      const childSize = Math.max(7.2, fontSize * (displayStyle ? 0.84 : 0.78));
      const numBox = layoutMathAst(ast.num, childSize, false);
      const denBox = layoutMathAst(ast.den, childSize, false);
      const innerW = Math.max(numBox.width, denBox.width);
      const hPad = Math.max(2.5, fontSize * 0.2);
      const width = innerW + hPad * 2;
      const axisOffset = fontSize * 0.29; // distance above baseline
      const gapAbove = Math.max(1.8, fontSize * 0.16);
      const gapBelow = Math.max(2.0, fontSize * 0.18);
      const barThick = Math.max(0.85, fontSize * 0.072);

      const numBaselineRel = -(axisOffset + barThick / 2 + gapAbove + numBox.descent);
      const denBaselineRel = -(axisOffset - barThick / 2 - gapBelow - denBox.ascent);
      const ascent = Math.max(fontSize * 0.78, -numBaselineRel + numBox.ascent);
      const descent = Math.max(fontSize * 0.28, denBaselineRel + denBox.descent);

      return {
        width: width + fontSize * 0.12,
        ascent,
        descent,
        render: (x, baselineY, color) => {
          const left = x + fontSize * 0.06;
          const barY = baselineY - axisOffset;
          const numX = left + (width - numBox.width) / 2;
          const denX = left + (width - denBox.width) / 2;
          return (
            numBox.render(numX, baselineY + numBaselineRel, color) +
            `<line x1="${left.toFixed(2)}" y1="${barY.toFixed(2)}" x2="${(left + width).toFixed(2)}" y2="${barY.toFixed(2)}" stroke="${color}" stroke-width="${barThick.toFixed(2)}" />` +
            denBox.render(denX, baselineY + denBaselineRel, color)
          );
        },
      };
    }

    case 'sqrt': {
      const bodyBox = layoutMathAst(ast.body, fontSize, displayStyle);
      const indexBox = ast.index
        ? layoutMathAst(ast.index, Math.max(6.8, fontSize * 0.62), false)
        : null;
      const ruleThick = Math.max(0.85, fontSize * 0.072);
      const topClear = Math.max(2.2, fontSize * 0.19);
      const hookW = Math.max(6.8, fontSize * 0.58);
      const indexExtraW = indexBox ? Math.max(0, indexBox.width - hookW * 0.42) : 0;
      const rightPad = Math.max(2.0, fontSize * 0.14);

      const ascent = bodyBox.ascent + topClear + ruleThick;
      const descent = Math.max(bodyBox.descent, fontSize * 0.22);
      const width = indexExtraW + hookW + bodyBox.width + rightPad;

      return {
        width,
        ascent,
        descent,
        render: (x, baselineY, color) => {
          const topY = baselineY - ascent + ruleThick / 2;
          const botY = baselineY + descent * 0.85;
          const bodyX = x + indexExtraW + hookW;
          const tickStartX = x + indexExtraW + 0.6;
          const tickMidX = x + indexExtraW + hookW * 0.36;
          const tickDipX = x + indexExtraW + hookW * 0.58;
          const tickKneeY = baselineY - bodyBox.ascent * 0.36;
          const pathD =
            `M ${tickStartX.toFixed(2)} ${(tickKneeY + 1.4).toFixed(2)} ` +
            `L ${tickMidX.toFixed(2)} ${tickKneeY.toFixed(2)} ` +
            `L ${tickDipX.toFixed(2)} ${botY.toFixed(2)} ` +
            `L ${(bodyX - 0.8).toFixed(2)} ${topY.toFixed(2)} ` +
            `H ${(bodyX + bodyBox.width + rightPad * 0.5).toFixed(2)}`;
          const idxMarkup = indexBox
            ? indexBox.render(
                x + indexExtraW + hookW * 0.38 - indexBox.width,
                tickKneeY - 2.0,
                color,
              )
            : '';
          return (
            idxMarkup +
            `<path d="${pathD}" fill="none" stroke="${color}" stroke-width="${ruleThick.toFixed(2)}" stroke-linecap="round" stroke-linejoin="round" />` +
            bodyBox.render(bodyX, baselineY, color)
          );
        },
      };
    }

    case 'script': {
      const baseBox = layoutMathAst(ast.base, fontSize, displayStyle);
      const scriptSize = Math.max(6.8, fontSize * 0.72);
      const supBox = ast.sup ? layoutMathAst(ast.sup, scriptSize, false) : null;
      const subBox = ast.sub ? layoutMathAst(ast.sub, scriptSize, false) : null;

      if (ast.limits && displayStyle) {
        const colW = Math.max(baseBox.width, supBox?.width ?? 0, subBox?.width ?? 0);
        const gap = Math.max(1.4, fontSize * 0.12);
        const supBaselineRel = supBox ? -(baseBox.ascent + gap + supBox.descent) : 0;
        const subBaselineRel = subBox ? baseBox.descent + gap + subBox.ascent : 0;
        const ascent = supBox ? -supBaselineRel + supBox.ascent : baseBox.ascent;
        const descent = subBox ? subBaselineRel + subBox.descent : baseBox.descent;
        return {
          width: colW + fontSize * 0.14,
          ascent,
          descent,
          render: (x, baselineY, color) => {
            const cx = x + fontSize * 0.04 + colW / 2;
            const out: string[] = [baseBox.render(cx - baseBox.width / 2, baselineY, color)];
            if (supBox) out.push(supBox.render(cx - supBox.width / 2, baselineY + supBaselineRel, color));
            if (subBox) out.push(subBox.render(cx - subBox.width / 2, baselineY + subBaselineRel, color));
            return out.join('');
          },
        };
      }

      const supShift = Math.max(baseBox.ascent * 0.56, fontSize * 0.42);
      const subShift = Math.max(baseBox.descent + fontSize * 0.16, fontSize * 0.24);
      const scriptsW = Math.max(supBox?.width ?? 0, subBox?.width ?? 0);
      const ascent = supBox ? Math.max(baseBox.ascent, supShift + supBox.ascent) : baseBox.ascent;
      const descent = subBox ? Math.max(baseBox.descent, subShift + subBox.descent) : baseBox.descent;
      const gapX = Math.max(0.6, fontSize * 0.05);

      return {
        width: baseBox.width + gapX + scriptsW,
        ascent,
        descent,
        render: (x, baselineY, color) => {
          const sx = x + baseBox.width + gapX;
          const out: string[] = [baseBox.render(x, baselineY, color)];
          if (supBox) out.push(supBox.render(sx, baselineY - supShift, color));
          if (subBox) out.push(subBox.render(sx, baselineY + subShift, color));
          return out.join('');
        },
      };
    }

    case 'delim': {
      const bodyBox = layoutMathAst(ast.body, fontSize, displayStyle);
      const topRel = -(bodyBox.ascent + 1.0);
      const botRel = bodyBox.descent + 1.0;
      const leftSample = renderDelimiterSvg(ast.left, 0, topRel, botRel, fontSize, 'currentColor');
      const rightSample = renderDelimiterSvg(ast.right, 0, topRel, botRel, fontSize, 'currentColor');
      const pad = 1.2;
      const width = leftSample.width + pad + bodyBox.width + pad + rightSample.width;
      return {
        width,
        ascent: Math.max(bodyBox.ascent + 1.0, fontSize * 0.78),
        descent: Math.max(bodyBox.descent + 1.0, fontSize * 0.24),
        render: (x, baselineY, color) => {
          const topY = baselineY + topRel;
          const botY = baselineY + botRel;
          const l = renderDelimiterSvg(ast.left, x, topY, botY, fontSize, color);
          const bodyX = x + l.width + pad;
          const r = renderDelimiterSvg(ast.right, bodyX + bodyBox.width + pad, topY, botY, fontSize, color);
          return l.markup + bodyBox.render(bodyX, baselineY, color) + r.markup;
        },
      };
    }

    case 'accent': {
      const bodyBox = layoutMathAst(ast.body, fontSize, displayStyle);
      const sw = Math.max(0.85, fontSize * 0.072);
      if (ast.kind === 'underline') {
        const extraD = Math.max(2.6, fontSize * 0.22);
        return {
          width: bodyBox.width,
          ascent: bodyBox.ascent,
          descent: bodyBox.descent + extraD,
          render: (x, baselineY, color) => {
            const ly = baselineY + bodyBox.descent + extraD * 0.55;
            return (
              bodyBox.render(x, baselineY, color) +
              `<line x1="${x.toFixed(2)}" y1="${ly.toFixed(2)}" x2="${(x + bodyBox.width).toFixed(2)}" y2="${ly.toFixed(2)}" stroke="${color}" stroke-width="${sw.toFixed(2)}" />`
            );
          },
        };
      }
      const extraA = Math.max(3.6, fontSize * 0.3);
      return {
        width: bodyBox.width,
        ascent: bodyBox.ascent + extraA,
        descent: bodyBox.descent,
        render: (x, baselineY, color) => {
          const cx = x + bodyBox.width / 2;
          const ay = baselineY - bodyBox.ascent - extraA * 0.45;
          let mark = '';
          if (ast.kind === 'hat') {
            const hw = Math.min(bodyBox.width * 0.5, fontSize * 0.34);
            mark = `<path d="M ${(cx - hw).toFixed(2)} ${(ay + 1.6).toFixed(2)} L ${cx.toFixed(2)} ${(ay - 1.2).toFixed(2)} L ${(cx + hw).toFixed(2)} ${(ay + 1.6).toFixed(2)}" fill="none" stroke="${color}" stroke-width="${sw.toFixed(2)}" stroke-linecap="round" stroke-linejoin="round" />`;
          } else if (ast.kind === 'bar' || ast.kind === 'overline') {
            mark = `<line x1="${x.toFixed(2)}" y1="${ay.toFixed(2)}" x2="${(x + bodyBox.width).toFixed(2)}" y2="${ay.toFixed(2)}" stroke="${color}" stroke-width="${sw.toFixed(2)}" />`;
          } else if (ast.kind === 'vec') {
            const x0 = x + 0.5;
            const x1 = x + Math.max(bodyBox.width - 0.5, 4);
            mark = `<path d="M ${x0.toFixed(2)} ${ay.toFixed(2)} H ${x1.toFixed(2)} M ${(x1 - 2.4).toFixed(2)} ${(ay - 1.5).toFixed(2)} L ${x1.toFixed(2)} ${ay.toFixed(2)} L ${(x1 - 2.4).toFixed(2)} ${(ay + 1.5).toFixed(2)}" fill="none" stroke="${color}" stroke-width="${sw.toFixed(2)}" stroke-linecap="round" stroke-linejoin="round" />`;
          } else if (ast.kind === 'tilde') {
            const hw = Math.min(bodyBox.width * 0.48, fontSize * 0.36);
            mark = `<path d="M ${(cx - hw).toFixed(2)} ${(ay + 0.6).toFixed(2)} Q ${(cx - hw * 0.5).toFixed(2)} ${(ay - 1.6).toFixed(2)}, ${cx.toFixed(2)} ${ay.toFixed(2)} Q ${(cx + hw * 0.5).toFixed(2)} ${(ay + 1.6).toFixed(2)}, ${(cx + hw).toFixed(2)} ${(ay - 0.6).toFixed(2)}" fill="none" stroke="${color}" stroke-width="${sw.toFixed(2)}" stroke-linecap="round" />`;
          } else if (ast.kind === 'dot') {
            mark = `<circle cx="${cx.toFixed(2)}" cy="${ay.toFixed(2)}" r="${Math.max(0.95, fontSize * 0.08).toFixed(2)}" fill="${color}" />`;
          } else if (ast.kind === 'ddot') {
            const dx = Math.max(1.8, fontSize * 0.14);
            const r = Math.max(0.9, fontSize * 0.075);
            mark =
              `<circle cx="${(cx - dx).toFixed(2)}" cy="${ay.toFixed(2)}" r="${r.toFixed(2)}" fill="${color}" />` +
              `<circle cx="${(cx + dx).toFixed(2)}" cy="${ay.toFixed(2)}" r="${r.toFixed(2)}" fill="${color}" />`;
          }
          return bodyBox.render(x, baselineY, color) + mark;
        },
      };
    }

    case 'matrix': {
      const cellSize = Math.max(8.0, fontSize * 0.88);
      const cellBoxes = ast.rows.map((r) => r.map((c) => layoutMathAst(c, cellSize, false)));
      const numCols = Math.max(0, ...cellBoxes.map((r) => r.length));
      if (numCols === 0 || cellBoxes.length === 0) return emptyBox(fontSize);

      const colWidths = Array.from({ length: numCols }, () => 0);
      const rowAscents: number[] = [];
      const rowDescents: number[] = [];
      for (const row of cellBoxes) {
        let ra = cellSize * 0.72;
        let rd = cellSize * 0.22;
        for (let c = 0; c < row.length; c += 1) {
          const box = row[c]!;
          if (box.width > colWidths[c]!) colWidths[c] = box.width;
          if (box.ascent > ra) ra = box.ascent;
          if (box.descent > rd) rd = box.descent;
        }
        rowAscents.push(ra);
        rowDescents.push(rd);
      }

      const colGap = fontSize * 0.55;
      const rowGap = fontSize * 0.28;
      const innerW = colWidths.reduce((a, b) => a + b, 0) + Math.max(0, numCols - 1) * colGap;
      const innerH =
        rowAscents.reduce((a, b) => a + b, 0) +
        rowDescents.reduce((a, b) => a + b, 0) +
        Math.max(0, cellBoxes.length - 1) * rowGap;

      const delimMap: Record<string, [string, string]> = {
        cases: ['{', '.'],
        pmatrix: ['(', ')'],
        bmatrix: ['[', ']'],
        Bmatrix: ['{', '}'],
        vmatrix: ['|', '|'],
        Vmatrix: ['‖', '‖'],
      };
      const [leftD, rightD] = delimMap[ast.env] ?? ['.', '.'];
      const axisOffset = fontSize * 0.29;
      const ascent = innerH / 2 + axisOffset;
      const descent = Math.max(0, innerH / 2 - axisOffset);
      const lSample = renderDelimiterSvg(leftD, 0, -ascent, descent, fontSize, 'currentColor');
      const rSample = renderDelimiterSvg(rightD, 0, -ascent, descent, fontSize, 'currentColor');
      const pad = leftD !== '.' || rightD !== '.' ? 2.5 : 0;
      const width = lSample.width + pad + innerW + pad + rSample.width;

      return {
        width,
        ascent,
        descent,
        render: (x, baselineY, color) => {
          const topY = baselineY - ascent;
          const botY = baselineY + descent;
          const l = renderDelimiterSvg(leftD, x, topY, botY, fontSize, color);
          const gridX = x + l.width + pad;
          const r = renderDelimiterSvg(rightD, gridX + innerW + pad, topY, botY, fontSize, color);
          const parts: string[] = [l.markup, r.markup];
          let cy = topY;
          for (let rIdx = 0; rIdx < cellBoxes.length; rIdx += 1) {
            const row = cellBoxes[rIdx]!;
            const rb = cy + rowAscents[rIdx]!;
            let cx = gridX;
            for (let cIdx = 0; cIdx < row.length; cIdx += 1) {
              const box = row[cIdx]!;
              const cw = colWidths[cIdx]!;
              const alignX = ast.env === 'cases' || ast.env.startsWith('align') ? cx : cx + (cw - box.width) / 2;
              parts.push(box.render(alignX, rb, color));
              cx += cw + colGap;
            }
            cy += rowAscents[rIdx]! + rowDescents[rIdx]! + rowGap;
          }
          return parts.join('');
        },
      };
    }
  }
}

function splitTopLevelLatexLines(rawLatex: string): string[] {
  const normalized = rawLatex.replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
  if (!normalized) return [];
  const lines: string[] = [];
  let buf = '';
  let envDepth = 0;
  let braceDepth = 0;
  let i = 0;
  while (i < normalized.length) {
    if (normalized.startsWith('\\begin{', i)) {
      envDepth += 1;
      buf += '\\begin{';
      i += 7;
      continue;
    }
    if (normalized.startsWith('\\end{', i)) {
      envDepth = Math.max(0, envDepth - 1);
      buf += '\\end{';
      i += 5;
      continue;
    }
    const ch = normalized[i]!;
    if (ch === '{') braceDepth += 1;
    else if (ch === '}') braceDepth = Math.max(0, braceDepth - 1);

    if (envDepth === 0 && braceDepth === 0) {
      if (ch === '\n') {
        if (buf.trim()) lines.push(buf.trim());
        buf = '';
        i += 1;
        continue;
      }
      if (ch === '\\' && normalized[i + 1] === '\\') {
        if (buf.trim()) lines.push(buf.trim());
        buf = '';
        i += 2;
        if (normalized[i] === '[') {
          const close = normalized.indexOf(']', i);
          if (close >= 0) i = close + 1;
        }
        continue;
      }
    }
    buf += ch;
    i += 1;
  }
  if (buf.trim()) lines.push(buf.trim());
  return lines;
}

function splitWideRowAst(items: readonly MathAst[], maxWidth: number, fontSize: number): MathAst[] {
  if (items.length <= 1) return [{ type: 'row', items: [...items] }];
  const lines: MathAst[] = [];
  let current: MathAst[] = [];
  let curW = 0;
  let lastBreakIdx = -1; // index inside `current` AFTER which we may break cleanly

  for (let i = 0; i < items.length; i += 1) {
    const item = items[i]!;
    const box = layoutMathAst(item, fontSize, true);
    if (curW + box.width > maxWidth && current.length > 0 && lastBreakIdx >= 0) {
      lines.push({ type: 'row', items: current.slice(0, lastBreakIdx + 1) });
      const remainder = current.slice(lastBreakIdx + 1);
      current = [...remainder, item];
      curW = current.reduce((acc, node) => acc + layoutMathAst(node, fontSize, true).width, 0);
      lastBreakIdx = -1;
      for (let k = 0; k < current.length; k += 1) {
        if (isCleanBreakAfter(current[k]!)) lastBreakIdx = k;
      }
    } else {
      current.push(item);
      curW += box.width;
      if (isCleanBreakAfter(item)) lastBreakIdx = current.length - 1;
    }
  }
  if (current.length > 0) lines.push({ type: 'row', items: current });
  return lines;
}

function isCleanBreakAfter(node: MathAst): boolean {
  if (node.type !== 'atom') return false;
  return node.spacing === 'rel' || node.spacing === 'bin' || node.spacing === 'punct';
}

export interface SvgMathLinePlan {
  box: MathBox;
  scale: number;
  indentX: number;
  baselineOffsetY: number;
}

export interface SvgMathPlan {
  rawLatex: string;
  width: number;
  height: number;
  lines: SvgMathLinePlan[];
}

export function planSvgMathBlock(
  rawLatex: string,
  maxWidth: number,
  fontSize = 12.2,
): SvgMathPlan | null {
  const cleaned = rawLatex.replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();
  if (!cleaned) return null;

  const rawLines = splitTopLevelLatexLines(cleaned);
  if (rawLines.length === 0) return null;

  const plannedLines: SvgMathLinePlan[] = [];
  const lineGap = 6;
  let totalHeight = 0;
  let maxUsedW = 0;

  for (const rawLine of rawLines) {
    const parser = new TexParser(rawLine);
    const ast = parser.parse();
    const wholeBox = layoutMathAst(ast, fontSize, true);

    const segments: MathAst[] =
      wholeBox.width <= maxWidth / 0.78 || ast.type !== 'row'
        ? [ast]
        : splitWideRowAst(ast.items, maxWidth / 0.84, fontSize);

    segments.forEach((seg, segIdx) => {
      const box = layoutMathAst(seg, fontSize, true);
      const indentX = segIdx > 0 ? 10 : 0;
      const availW = Math.max(40, maxWidth - indentX);
      const scale = box.width > availW ? Math.max(0.56, availW / box.width) : 1;
      const scaledAsc = box.ascent * scale;
      const scaledDesc = box.descent * scale;
      const scaledW = indentX + box.width * scale;
      if (plannedLines.length > 0) totalHeight += lineGap;
      const baselineOffsetY = totalHeight + scaledAsc;
      totalHeight += scaledAsc + scaledDesc;
      if (scaledW > maxUsedW) maxUsedW = scaledW;
      plannedLines.push({ box, scale, indentX, baselineOffsetY });
    });
  }

  return {
    rawLatex: cleaned,
    width: maxUsedW,
    height: Math.max(16, Math.ceil(totalHeight)),
    lines: plannedLines,
  };
}

export function renderSvgMathBlock(
  plan: SvgMathPlan,
  x: number,
  y: number,
  color: string,
): string {
  const parts = plan.lines.map((line) => {
    const lx = x + line.indentX;
    const ly = y + line.baselineOffsetY;
    if (Math.abs(line.scale - 1) < 0.005) {
      return line.box.render(lx, ly, color);
    }
    return (
      `<g transform="translate(${lx.toFixed(2)} ${ly.toFixed(2)}) scale(${line.scale.toFixed(3)})">` +
      line.box.render(0, 0, color) +
      `</g>`
    );
  });
  return (
    `<g class="ps-math" data-latex="${escapeXml(plan.rawLatex)}" aria-label="${escapeXml(plan.rawLatex)}">` +
    parts.join('') +
    `</g>`
  );
}
