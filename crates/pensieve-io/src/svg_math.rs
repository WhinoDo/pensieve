//! Zero-dependency 2D geometric TeX math parser and SVG vector layout engine.

use crate::common::{escape_xml, escape_xml_attr};

/// Maximum recursion depth allowed during TeX parsing and AST layout.
pub const MAX_TEX_DEPTH: usize = 64;
/// Maximum token count allowed per TeX math line before falling back to escaped plain text.
pub const MAX_TEX_TOKENS: usize = 2048;

const MATH_SERIF_FONT: &str = "'STIX Two Math', 'Cambria Math', 'Times New Roman', Georgia, serif";
const MATH_TEXT_FONT: &str =
    "-apple-system, BlinkMacSystemFont, 'PingFang SC', 'Microsoft YaHei', sans-serif";
const MAX_FALLBACK_CHARS: usize = 240;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MathFont {
    Serif,
    Sans,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MathSpacing {
    Ord,
    Bin,
    Rel,
    Op,
    Punct,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AccentKind {
    Hat,
    Bar,
    Overline,
    Underline,
    Vec,
    Tilde,
    Dot,
    Ddot,
}

#[derive(Debug, Clone, PartialEq)]
pub enum MathAst {
    Space {
        em: f64,
    },
    Atom {
        text: String,
        font: MathFont,
        italic: bool,
        bold: bool,
        spacing: MathSpacing,
        scale: f64,
        limits: bool,
    },
    Row {
        items: Vec<MathAst>,
    },
    Frac {
        num: Box<MathAst>,
        den: Box<MathAst>,
    },
    Sqrt {
        body: Box<MathAst>,
        index: Option<Box<MathAst>>,
    },
    Script {
        base: Box<MathAst>,
        sup: Option<Box<MathAst>>,
        sub: Option<Box<MathAst>>,
        limits: bool,
    },
    Delim {
        left: String,
        right: String,
        body: Box<MathAst>,
    },
    Accent {
        kind: AccentKind,
        body: Box<MathAst>,
    },
    Matrix {
        env: String,
        rows: Vec<Vec<MathAst>>,
    },
}

impl MathAst {
    fn empty_row() -> Self {
        Self::Row { items: Vec::new() }
    }

    fn plain_atom(text: impl Into<String>, font: MathFont, italic: bool) -> Self {
        Self::Atom {
            text: text.into(),
            font,
            italic,
            bold: false,
            spacing: MathSpacing::Ord,
            scale: 1.0,
            limits: false,
        }
    }
}

type RenderBoxFn = Box<dyn Fn(f64, f64, &str) -> String>;

pub struct SvgMathBox {
    pub width: f64,
    pub ascent: f64,
    pub descent: f64,
    render_fn: RenderBoxFn,
}

impl SvgMathBox {
    pub fn new<F>(width: f64, ascent: f64, descent: f64, render_fn: F) -> Self
    where
        F: Fn(f64, f64, &str) -> String + 'static,
    {
        Self {
            width: if width.is_finite() {
                width.max(0.0)
            } else {
                0.0
            },
            ascent: if ascent.is_finite() {
                ascent.max(0.0)
            } else {
                0.0
            },
            descent: if descent.is_finite() {
                descent.max(0.0)
            } else {
                0.0
            },
            render_fn: Box::new(render_fn),
        }
    }

    pub fn empty(font_size: f64) -> Self {
        Self::new(0.0, font_size * 0.72, font_size * 0.2, |_x, _y, _c| {
            String::new()
        })
    }

    pub fn render(&self, x: f64, baseline_y: f64, color: &str) -> String {
        (self.render_fn)(x, baseline_y, color)
    }
}

pub struct SvgMathBlockPlan {
    pub raw_latex: String,
    pub height: f64,
    pub lines: Vec<(SvgMathBox, f64, f64, f64)>,
}

fn lookup_math_space(cmd: &str) -> Option<f64> {
    match cmd {
        "," | "thinspace" => Some(0.17),
        ":" => Some(0.22),
        ";" | " " => Some(0.28),
        "!" => Some(-0.1),
        "enspace" => Some(0.45),
        "quad" => Some(0.85),
        "qquad" => Some(1.6),
        _ => None,
    }
}

const MATH_BIG_OPS: &[(&str, &str, bool, f64)] = &[
    ("sum", "∑", true, 1.42),
    ("prod", "∏", true, 1.42),
    ("coprod", "∐", true, 1.42),
    ("int", "∫", false, 1.48),
    ("iint", "∬", false, 1.48),
    ("iiint", "∭", false, 1.48),
    ("oint", "∮", false, 1.48),
    ("bigcup", "⋃", true, 1.38),
    ("bigcap", "⋂", true, 1.38),
    ("bigoplus", "⨁", true, 1.38),
    ("bigotimes", "⨂", true, 1.38),
];

fn lookup_math_big_op(cmd: &str) -> Option<(&'static str, bool, f64)> {
    MATH_BIG_OPS
        .iter()
        .find(|&&(k, _, _, _)| k == cmd)
        .map(|&(_, sym, lim, sc)| (sym, lim, sc))
}

const MATH_FUNCS: &[(&str, &str, bool)] = &[
    ("sin", "sin", false),
    ("cos", "cos", false),
    ("tan", "tan", false),
    ("cot", "cot", false),
    ("sec", "sec", false),
    ("csc", "csc", false),
    ("arcsin", "arcsin", false),
    ("arccos", "arccos", false),
    ("arctan", "arctan", false),
    ("sinh", "sinh", false),
    ("cosh", "cosh", false),
    ("tanh", "tanh", false),
    ("log", "log", false),
    ("ln", "ln", false),
    ("lg", "lg", false),
    ("exp", "exp", false),
    ("lim", "lim", true),
    ("limsup", "lim sup", true),
    ("liminf", "lim inf", true),
    ("max", "max", true),
    ("min", "min", true),
    ("sup", "sup", true),
    ("inf", "inf", true),
    ("arg", "arg", false),
    ("argmax", "arg max", true),
    ("argmin", "arg min", true),
    ("det", "det", false),
    ("dim", "dim", false),
    ("ker", "ker", false),
    ("deg", "deg", false),
    ("gcd", "gcd", false),
    ("Pr", "Pr", false),
    ("softmax", "softmax", false),
    ("sigmoid", "sigmoid", false),
    ("mod", "mod", false),
    ("pmod", "mod", false),
];

fn lookup_math_func(cmd: &str) -> Option<(&'static str, bool)> {
    MATH_FUNCS
        .iter()
        .find(|&&(k, _, _)| k == cmd)
        .map(|&(_, txt, lim)| (txt, lim))
}

const MATH_SYMBOLS: &[(&str, &str, bool, MathSpacing)] = &[
    ("alpha", "α", true, MathSpacing::Ord),
    ("beta", "β", true, MathSpacing::Ord),
    ("gamma", "γ", true, MathSpacing::Ord),
    ("delta", "δ", true, MathSpacing::Ord),
    ("epsilon", "ε", true, MathSpacing::Ord),
    ("varepsilon", "ε", true, MathSpacing::Ord),
    ("zeta", "ζ", true, MathSpacing::Ord),
    ("eta", "η", true, MathSpacing::Ord),
    ("theta", "θ", true, MathSpacing::Ord),
    ("vartheta", "ϑ", true, MathSpacing::Ord),
    ("iota", "ι", true, MathSpacing::Ord),
    ("kappa", "κ", true, MathSpacing::Ord),
    ("lambda", "λ", true, MathSpacing::Ord),
    ("mu", "μ", true, MathSpacing::Ord),
    ("nu", "ν", true, MathSpacing::Ord),
    ("xi", "ξ", true, MathSpacing::Ord),
    ("pi", "π", true, MathSpacing::Ord),
    ("varpi", "ϖ", true, MathSpacing::Ord),
    ("rho", "ρ", true, MathSpacing::Ord),
    ("varrho", "ϱ", true, MathSpacing::Ord),
    ("sigma", "σ", true, MathSpacing::Ord),
    ("varsigma", "ς", true, MathSpacing::Ord),
    ("tau", "τ", true, MathSpacing::Ord),
    ("upsilon", "υ", true, MathSpacing::Ord),
    ("phi", "ϕ", true, MathSpacing::Ord),
    ("varphi", "φ", true, MathSpacing::Ord),
    ("chi", "χ", true, MathSpacing::Ord),
    ("psi", "ψ", true, MathSpacing::Ord),
    ("omega", "ω", true, MathSpacing::Ord),
    ("Gamma", "Γ", false, MathSpacing::Ord),
    ("Delta", "Δ", false, MathSpacing::Ord),
    ("Theta", "Θ", false, MathSpacing::Ord),
    ("Lambda", "Λ", false, MathSpacing::Ord),
    ("Xi", "Ξ", false, MathSpacing::Ord),
    ("Pi", "Π", false, MathSpacing::Ord),
    ("Sigma", "Σ", false, MathSpacing::Ord),
    ("Upsilon", "Υ", false, MathSpacing::Ord),
    ("Phi", "Φ", false, MathSpacing::Ord),
    ("Psi", "Ψ", false, MathSpacing::Ord),
    ("Omega", "Ω", false, MathSpacing::Ord),
    ("pm", "±", false, MathSpacing::Bin),
    ("mp", "∓", false, MathSpacing::Bin),
    ("times", "×", false, MathSpacing::Bin),
    ("cdot", "·", false, MathSpacing::Bin),
    ("div", "÷", false, MathSpacing::Bin),
    ("ast", "∗", false, MathSpacing::Bin),
    ("star", "⋆", false, MathSpacing::Bin),
    ("circ", "∘", false, MathSpacing::Bin),
    ("bullet", "•", false, MathSpacing::Bin),
    ("oplus", "⊕", false, MathSpacing::Bin),
    ("ominus", "⊖", false, MathSpacing::Bin),
    ("otimes", "⊗", false, MathSpacing::Bin),
    ("odot", "⊙", false, MathSpacing::Bin),
    ("cup", "∪", false, MathSpacing::Bin),
    ("cap", "∩", false, MathSpacing::Bin),
    ("land", "∧", false, MathSpacing::Bin),
    ("wedge", "∧", false, MathSpacing::Bin),
    ("lor", "∨", false, MathSpacing::Bin),
    ("vee", "∨", false, MathSpacing::Bin),
    ("setminus", "∖", false, MathSpacing::Bin),
    ("le", "≤", false, MathSpacing::Rel),
    ("leq", "≤", false, MathSpacing::Rel),
    ("leqslant", "≤", false, MathSpacing::Rel),
    ("ge", "≥", false, MathSpacing::Rel),
    ("geq", "≥", false, MathSpacing::Rel),
    ("geqslant", "≥", false, MathSpacing::Rel),
    ("ne", "≠", false, MathSpacing::Rel),
    ("neq", "≠", false, MathSpacing::Rel),
    ("approx", "≈", false, MathSpacing::Rel),
    ("equiv", "≡", false, MathSpacing::Rel),
    ("sim", "∼", false, MathSpacing::Rel),
    ("simeq", "≃", false, MathSpacing::Rel),
    ("cong", "≅", false, MathSpacing::Rel),
    ("propto", "∝", false, MathSpacing::Rel),
    ("ll", "≪", false, MathSpacing::Rel),
    ("gg", "≫", false, MathSpacing::Rel),
    ("in", "∈", false, MathSpacing::Rel),
    ("notin", "∉", false, MathSpacing::Rel),
    ("ni", "∋", false, MathSpacing::Rel),
    ("subset", "⊂", false, MathSpacing::Rel),
    ("subseteq", "⊆", false, MathSpacing::Rel),
    ("supset", "⊃", false, MathSpacing::Rel),
    ("supseteq", "⊇", false, MathSpacing::Rel),
    ("to", "→", false, MathSpacing::Rel),
    ("rightarrow", "→", false, MathSpacing::Rel),
    ("leftarrow", "←", false, MathSpacing::Rel),
    ("leftrightarrow", "↔", false, MathSpacing::Rel),
    ("Rightarrow", "⇒", false, MathSpacing::Rel),
    ("implies", "⇒", false, MathSpacing::Rel),
    ("Leftarrow", "⇐", false, MathSpacing::Rel),
    ("Leftrightarrow", "⇔", false, MathSpacing::Rel),
    ("iff", "⇔", false, MathSpacing::Rel),
    ("mapsto", "↦", false, MathSpacing::Rel),
    ("perp", "⊥", false, MathSpacing::Rel),
    ("parallel", "∥", false, MathSpacing::Rel),
    ("mid", "∣", false, MathSpacing::Rel),
    ("therefore", "∴", false, MathSpacing::Rel),
    ("because", "∵", false, MathSpacing::Rel),
    ("infty", "∞", false, MathSpacing::Ord),
    ("partial", "∂", false, MathSpacing::Ord),
    ("nabla", "∇", false, MathSpacing::Ord),
    ("forall", "∀", false, MathSpacing::Ord),
    ("exists", "∃", false, MathSpacing::Ord),
    ("nexists", "∄", false, MathSpacing::Ord),
    ("neg", "¬", false, MathSpacing::Ord),
    ("lnot", "¬", false, MathSpacing::Ord),
    ("emptyset", "∅", false, MathSpacing::Ord),
    ("varnothing", "∅", false, MathSpacing::Ord),
    ("dots", "…", false, MathSpacing::Ord),
    ("ldots", "…", false, MathSpacing::Ord),
    ("cdots", "⋯", false, MathSpacing::Ord),
    ("vdots", "⋮", false, MathSpacing::Ord),
    ("ddots", "⋱", false, MathSpacing::Ord),
    ("angle", "∠", false, MathSpacing::Ord),
    ("triangle", "△", false, MathSpacing::Ord),
    ("prime", "′", false, MathSpacing::Ord),
    ("ell", "ℓ", true, MathSpacing::Ord),
    ("hbar", "ℏ", true, MathSpacing::Ord),
    ("Re", "ℜ", false, MathSpacing::Ord),
    ("Im", "ℑ", false, MathSpacing::Ord),
    ("aleph", "ℵ", false, MathSpacing::Ord),
    ("%", "%", false, MathSpacing::Ord),
    ("#", "#", false, MathSpacing::Ord),
    ("&", "&", false, MathSpacing::Ord),
    ("_", "_", false, MathSpacing::Ord),
    ("$", "$", false, MathSpacing::Ord),
    ("{", "{", false, MathSpacing::Ord),
    ("}", "}", false, MathSpacing::Ord),
    ("|", "‖", false, MathSpacing::Ord),
    ("langle", "⟨", false, MathSpacing::Ord),
    ("rangle", "⟩", false, MathSpacing::Ord),
    ("lfloor", "⌊", false, MathSpacing::Ord),
    ("rfloor", "⌋", false, MathSpacing::Ord),
    ("lceil", "⌈", false, MathSpacing::Ord),
    ("rceil", "⌉", false, MathSpacing::Ord),
    ("backslash", "\\", false, MathSpacing::Ord),
];

fn lookup_math_symbol(cmd: &str) -> Option<(&'static str, bool, MathSpacing)> {
    MATH_SYMBOLS
        .iter()
        .find(|&&(k, _, _, _)| k == cmd)
        .map(|&(_, sym, it, sp)| (sym, it, sp))
}

const BB_UPPER: [char; 26] = [
    '𝔸', '𝔹', 'ℂ', '𝔻', '𝔼', '𝔽', '𝔾', 'ℍ', '𝕀', '𝕁', '𝕂', '𝕃', '𝕄', 'ℕ', '𝕆', 'ℙ', 'ℚ', 'ℝ', '𝕊',
    '𝕋', '𝕌', '𝕍', '𝕎', '𝕏', '𝕐', 'ℤ',
];
const CAL_UPPER: [char; 26] = [
    '𝒜', 'ℬ', '𝒞', '𝒟', 'ℰ', 'ℱ', '𝒢', 'ℋ', 'ℐ', '𝒥', '𝒦', 'ℒ', 'ℳ', '𝒩', '𝒪', '𝒫', '𝒬', 'ℛ', '𝒮',
    '𝒯', '𝒰', '𝒱', '𝒲', '𝒳', '𝒴', '𝒵',
];

fn map_blackboard_bold(ch: char) -> char {
    if ch == '1' {
        '𝟙'
    } else if ch.is_ascii_uppercase() {
        BB_UPPER[(ch as usize) - ('A' as usize)]
    } else {
        ch
    }
}

fn map_calligraphic(ch: char) -> char {
    if ch.is_ascii_uppercase() {
        CAL_UPPER[(ch as usize) - ('A' as usize)]
    } else {
        ch
    }
}

fn unescape_raw_brace_text(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\\' {
            if let Some(&nxt) = chars.peek() {
                if matches!(nxt, '%' | '&' | '#' | '_' | '{' | '}' | '$') {
                    out.push(nxt);
                    chars.next();
                    continue;
                }
            }
        }
        out.push(ch);
    }
    out
}

pub struct TexParser {
    raw_src: String,
    chars: Vec<char>,
    pos: usize,
    tokens: usize,
    limit_exceeded: bool,
}

impl TexParser {
    pub fn new(src: &str) -> Self {
        let max_chars = MAX_TEX_TOKENS * 16;
        let mut chars = Vec::new();
        let mut overflow = false;
        for ch in src.chars() {
            if chars.len() >= max_chars {
                overflow = true;
                break;
            }
            chars.push(ch);
        }
        Self {
            raw_src: src.chars().take(MAX_FALLBACK_CHARS).collect(),
            chars,
            pos: 0,
            tokens: 0,
            limit_exceeded: overflow,
        }
    }

    pub fn limit_exceeded(&self) -> bool {
        self.limit_exceeded
    }

    fn fallback_atom(&self) -> MathAst {
        let collapsed = self
            .raw_src
            .split_whitespace()
            .collect::<Vec<_>>()
            .join(" ");
        MathAst::plain_atom(collapsed, MathFont::Serif, false)
    }

    pub fn parse(&mut self) -> MathAst {
        if self.limit_exceeded {
            return self.fallback_atom();
        }
        let ast = self.parse_until(&[], 0);
        if self.limit_exceeded {
            self.fallback_atom()
        } else {
            ast
        }
    }

    fn bump_token(&mut self) -> bool {
        self.tokens = self.tokens.saturating_add(1);
        if self.tokens > MAX_TEX_TOKENS {
            self.limit_exceeded = true;
            return false;
        }
        true
    }

    fn check_depth(&mut self, depth: usize) -> bool {
        if depth > MAX_TEX_DEPTH {
            self.limit_exceeded = true;
            return false;
        }
        !self.limit_exceeded
    }

    fn skip_ws(&mut self) {
        while self.pos < self.chars.len() && self.chars[self.pos].is_whitespace() {
            self.pos += 1;
        }
    }

    fn starts_with_at(&self, pat: &str, at: usize) -> Option<usize> {
        let mut idx = at;
        for pch in pat.chars() {
            if idx >= self.chars.len() || self.chars[idx] != pch {
                return None;
            }
            idx += 1;
        }
        Some(idx - at)
    }

    fn matches_cmd_at(&self, cmd_with_slash: &str, at: usize) -> Option<usize> {
        let len = self.starts_with_at(cmd_with_slash, at)?;
        if cmd_with_slash.starts_with('\\')
            && cmd_with_slash
                .chars()
                .last()
                .is_some_and(|c| c.is_ascii_alphabetic())
        {
            if let Some(&nxt) = self.chars.get(at + len) {
                if nxt.is_ascii_alphabetic() {
                    return None;
                }
            }
        }
        Some(len)
    }

    fn matches_stop(&self, stop_tokens: &[&str]) -> bool {
        for &tok in stop_tokens {
            if self.matches_cmd_at(tok, self.pos).is_some() {
                return true;
            }
        }
        false
    }

    fn parse_until(&mut self, stop_tokens: &[&str], depth: usize) -> MathAst {
        if !self.check_depth(depth) {
            return MathAst::empty_row();
        }
        let mut items = Vec::new();
        let n = self.chars.len();
        while self.pos < n && !self.limit_exceeded {
            self.skip_ws();
            if self.pos >= n {
                break;
            }
            if !stop_tokens.is_empty() && self.matches_stop(stop_tokens) {
                break;
            }
            if self.chars[self.pos] == '}' {
                break;
            }
            let before = self.pos;
            if let Some(atom) = self.parse_scripted(depth) {
                items.push(atom);
            } else if self.pos == before {
                break;
            }
        }
        if items.len() == 1 {
            items.pop().unwrap_or_else(MathAst::empty_row)
        } else {
            MathAst::Row { items }
        }
    }

    fn parse_scripted(&mut self, depth: usize) -> Option<MathAst> {
        if !self.check_depth(depth) {
            return None;
        }
        let base = self.parse_primary(depth)?;
        let mut sup: Option<MathAst> = None;
        let mut sub: Option<MathAst> = None;
        let mut explicit_limits: Option<bool> = None;
        let n = self.chars.len();

        while self.pos < n && !self.limit_exceeded {
            self.skip_ws();
            if self.pos >= n {
                break;
            }
            if let Some(len) = self.matches_cmd_at("\\limits", self.pos) {
                if !self.bump_token() {
                    break;
                }
                self.pos += len;
                explicit_limits = Some(true);
                continue;
            }
            if let Some(len) = self.matches_cmd_at("\\nolimits", self.pos) {
                if !self.bump_token() {
                    break;
                }
                self.pos += len;
                explicit_limits = Some(false);
                continue;
            }
            let ch = self.chars[self.pos];
            if ch == '^' {
                if !self.bump_token() {
                    break;
                }
                self.pos += 1;
                sup = Some(self.parse_group_or_atom(depth + 1));
            } else if ch == '_' {
                if !self.bump_token() {
                    break;
                }
                self.pos += 1;
                sub = Some(self.parse_group_or_atom(depth + 1));
            } else if ch == '\'' {
                if !self.bump_token() {
                    break;
                }
                let mut primes = String::new();
                while self.pos < n && self.chars[self.pos] == '\'' {
                    primes.push('′');
                    self.pos += 1;
                }
                let pnode = MathAst::plain_atom(primes, MathFont::Serif, false);
                sup = Some(match sup.take() {
                    Some(prev) => MathAst::Row {
                        items: vec![prev, pnode],
                    },
                    None => pnode,
                });
            } else {
                break;
            }
        }

        if sup.is_none() && sub.is_none() {
            return Some(base);
        }
        let base_limits = match &base {
            MathAst::Atom { limits, .. } => *limits,
            _ => false,
        };
        Some(MathAst::Script {
            base: Box::new(base),
            sup: sup.map(Box::new),
            sub: sub.map(Box::new),
            limits: explicit_limits.unwrap_or(base_limits),
        })
    }

    fn parse_group_or_atom(&mut self, depth: usize) -> MathAst {
        if !self.check_depth(depth) {
            return MathAst::empty_row();
        }
        self.skip_ws();
        if self.pos >= self.chars.len() {
            return MathAst::empty_row();
        }
        if self.chars[self.pos] == '{' {
            if !self.bump_token() {
                return MathAst::empty_row();
            }
            self.pos += 1;
            let inner = self.parse_until(&["}"], depth + 1);
            if self.pos < self.chars.len() && self.chars[self.pos] == '}' {
                self.pos += 1;
            }
            return inner;
        }
        self.parse_primary(depth).unwrap_or_else(MathAst::empty_row)
    }

    fn parse_raw_brace_text(&mut self) -> String {
        self.skip_ws();
        let n = self.chars.len();
        if self.pos >= n {
            return String::new();
        }
        if self.chars[self.pos] != '{' {
            let ch = self.chars[self.pos];
            self.pos += 1;
            return ch.to_string();
        }
        self.pos += 1;
        let mut brace_depth = 1usize;
        let start = self.pos;
        while self.pos < n && brace_depth > 0 {
            let ch = self.chars[self.pos];
            if ch == '\\' && self.pos + 1 < n {
                self.pos += 2;
                continue;
            }
            if ch == '{' {
                brace_depth = brace_depth.saturating_add(1);
                if brace_depth > MAX_TEX_DEPTH {
                    self.limit_exceeded = true;
                    return String::new();
                }
            } else if ch == '}' {
                brace_depth -= 1;
            }
            if brace_depth > 0 {
                self.pos += 1;
            }
        }
        let raw: String = self.chars[start..self.pos].iter().collect();
        if self.pos < n && self.chars[self.pos] == '}' {
            self.pos += 1;
        }
        unescape_raw_brace_text(&raw)
    }

    fn read_cmd(&mut self) -> String {
        let n = self.chars.len();
        if self.pos >= n {
            return String::new();
        }
        if !self.chars[self.pos].is_ascii_alphabetic() {
            let ch = self.chars[self.pos];
            self.pos += 1;
            return ch.to_string();
        }
        let start = self.pos;
        while self.pos < n && self.chars[self.pos].is_ascii_alphabetic() {
            self.pos += 1;
        }
        self.chars[start..self.pos].iter().collect()
    }

    fn parse_delim(&mut self) -> String {
        self.skip_ws();
        if self.pos >= self.chars.len() {
            return ".".to_string();
        }
        let ch = self.chars[self.pos];
        if ch == '\\' {
            self.pos += 1;
            let cmd = self.read_cmd();
            let mapped = match cmd.as_str() {
                "{" => Some("{"),
                "}" => Some("}"),
                "|" | "lVert" | "rVert" => Some("‖"),
                "lvert" | "rvert" => Some("|"),
                "langle" => Some("⟨"),
                "rangle" => Some("⟩"),
                "lfloor" => Some("⌊"),
                "rfloor" => Some("⌋"),
                "lceil" => Some("⌈"),
                "rceil" => Some("⌉"),
                _ => lookup_math_symbol(&cmd).map(|(sym, _, _)| sym),
            };
            return mapped.unwrap_or(&cmd).to_string();
        }
        self.pos += 1;
        ch.to_string()
    }

    fn parse_primary(&mut self, depth: usize) -> Option<MathAst> {
        if !self.check_depth(depth) {
            return None;
        }
        self.skip_ws();
        let n = self.chars.len();
        if self.pos >= n {
            return None;
        }
        if !self.bump_token() {
            return None;
        }
        let ch = self.chars[self.pos];
        if ch == '{' {
            self.pos += 1;
            let inner = self.parse_until(&["}"], depth + 1);
            if self.pos < n && self.chars[self.pos] == '}' {
                self.pos += 1;
            }
            return Some(inner);
        }
        if ch == '\\' {
            self.pos += 1;
            let cmd = self.read_cmd();
            return self.handle_cmd(&cmd, depth);
        }
        if ch.is_ascii_digit() {
            let start = self.pos;
            while self.pos < n
                && (self.chars[self.pos].is_ascii_digit() || self.chars[self.pos] == '.')
            {
                self.pos += 1;
            }
            let num_txt: String = self.chars[start..self.pos].iter().collect();
            return Some(MathAst::plain_atom(num_txt, MathFont::Serif, false));
        }
        if ch.is_ascii_alphabetic() {
            self.pos += 1;
            return Some(MathAst::plain_atom(ch.to_string(), MathFont::Serif, true));
        }
        self.pos += 1;
        if matches!(ch, '+' | '-' | '*') {
            let txt = if ch == '-' {
                "−".to_string()
            } else {
                ch.to_string()
            };
            return Some(MathAst::Atom {
                text: txt,
                font: MathFont::Serif,
                italic: false,
                bold: false,
                spacing: MathSpacing::Bin,
                scale: 1.0,
                limits: false,
            });
        }
        if matches!(ch, '=' | '<' | '>' | ':') {
            return Some(MathAst::Atom {
                text: ch.to_string(),
                font: MathFont::Serif,
                italic: false,
                bold: false,
                spacing: MathSpacing::Rel,
                scale: 1.0,
                limits: false,
            });
        }
        if matches!(ch, ',' | ';') {
            return Some(MathAst::Atom {
                text: ch.to_string(),
                font: MathFont::Serif,
                italic: false,
                bold: false,
                spacing: MathSpacing::Punct,
                scale: 1.0,
                limits: false,
            });
        }
        if (ch as u32) >= 0x2E80 {
            return Some(MathAst::plain_atom(ch.to_string(), MathFont::Sans, false));
        }
        Some(MathAst::plain_atom(ch.to_string(), MathFont::Serif, false))
    }

    fn handle_cmd(&mut self, cmd: &str, depth: usize) -> Option<MathAst> {
        if cmd.is_empty() || !self.check_depth(depth) {
            return None;
        }
        if cmd == "\\" {
            return Some(MathAst::Space { em: 0.4 });
        }
        if matches!(
            cmd,
            "displaystyle"
                | "textstyle"
                | "scriptstyle"
                | "scriptscriptstyle"
                | "big"
                | "Big"
                | "bigg"
                | "Bigg"
                | "bigl"
                | "bigr"
                | "Bigl"
                | "Bigr"
        ) {
            return None;
        }
        if let Some(em) = lookup_math_space(cmd) {
            return Some(MathAst::Space { em });
        }
        if matches!(cmd, "frac" | "dfrac" | "tfrac" | "cfrac") {
            let num = self.parse_group_or_atom(depth + 1);
            let den = self.parse_group_or_atom(depth + 1);
            return Some(MathAst::Frac {
                num: Box::new(num),
                den: Box::new(den),
            });
        }
        if cmd == "sqrt" {
            self.skip_ws();
            let mut idx_node = None;
            if self.pos < self.chars.len() && self.chars[self.pos] == '[' {
                self.pos += 1;
                let parsed_idx = self.parse_until(&["]"], depth + 1);
                if self.pos < self.chars.len() && self.chars[self.pos] == ']' {
                    self.pos += 1;
                }
                idx_node = Some(Box::new(parsed_idx));
            }
            let body = self.parse_group_or_atom(depth + 1);
            return Some(MathAst::Sqrt {
                body: Box::new(body),
                index: idx_node,
            });
        }
        if cmd == "left" {
            let left_d = self.parse_delim();
            let body = self.parse_until(&["\\right"], depth + 1);
            let mut right_d = ".".to_string();
            if let Some(len) = self.matches_cmd_at("\\right", self.pos) {
                self.pos += len;
                right_d = self.parse_delim();
            }
            return Some(MathAst::Delim {
                left: left_d,
                right: right_d,
                body: Box::new(body),
            });
        }
        if cmd == "right" || cmd == "middle" {
            let d = self.parse_delim();
            return if d == "." {
                None
            } else {
                Some(MathAst::plain_atom(d, MathFont::Serif, false))
            };
        }
        if cmd == "begin" {
            let env = self.parse_raw_brace_text().trim().to_string();
            return Some(self.parse_env(&env, depth + 1));
        }
        let accent_kind = match cmd {
            "hat" | "widehat" => Some(AccentKind::Hat),
            "bar" => Some(AccentKind::Bar),
            "overline" => Some(AccentKind::Overline),
            "underline" => Some(AccentKind::Underline),
            "vec" => Some(AccentKind::Vec),
            "tilde" | "widetilde" => Some(AccentKind::Tilde),
            "dot" => Some(AccentKind::Dot),
            "ddot" => Some(AccentKind::Ddot),
            _ => None,
        };
        if let Some(kind) = accent_kind {
            let body = self.parse_group_or_atom(depth + 1);
            return Some(MathAst::Accent {
                kind,
                body: Box::new(body),
            });
        }
        if matches!(cmd, "text" | "textrm" | "textsf" | "mbox" | "hbox") {
            let txt = self.parse_raw_brace_text();
            return Some(MathAst::plain_atom(txt, MathFont::Sans, false));
        }
        if matches!(cmd, "mathrm" | "operatorname" | "rm") {
            let txt = self.parse_raw_brace_text();
            return Some(MathAst::Atom {
                text: txt,
                font: MathFont::Serif,
                italic: false,
                bold: false,
                spacing: MathSpacing::Op,
                scale: 1.0,
                limits: false,
            });
        }
        if matches!(cmd, "mathbf" | "boldsymbol" | "bm" | "textbf") {
            let target = self.parse_group_or_atom(depth + 1);
            let is_italic = matches!(cmd, "boldsymbol" | "bm");
            return Some(apply_math_style(target, Some(true), Some(is_italic)));
        }
        if matches!(cmd, "mathit" | "textit") {
            let target = self.parse_group_or_atom(depth + 1);
            return Some(apply_math_style(target, None, Some(true)));
        }
        if cmd == "mathbb" {
            let raw = self.parse_raw_brace_text();
            let mapped: String = raw.chars().map(map_blackboard_bold).collect();
            return Some(MathAst::plain_atom(mapped, MathFont::Serif, false));
        }
        if matches!(cmd, "mathcal" | "mathscr") {
            let raw = self.parse_raw_brace_text();
            let mapped: String = raw.chars().map(map_calligraphic).collect();
            return Some(MathAst::plain_atom(mapped, MathFont::Serif, false));
        }
        if matches!(cmd, "color" | "textcolor") {
            let _ = self.parse_raw_brace_text();
            return if cmd == "textcolor" {
                Some(self.parse_group_or_atom(depth + 1))
            } else {
                None
            };
        }
        if let Some((ch_op, lims, sc)) = lookup_math_big_op(cmd) {
            return Some(MathAst::Atom {
                text: ch_op.to_string(),
                font: MathFont::Serif,
                italic: false,
                bold: false,
                spacing: MathSpacing::Op,
                scale: sc,
                limits: lims,
            });
        }
        if let Some((txt, lims)) = lookup_math_func(cmd) {
            return Some(MathAst::Atom {
                text: txt.to_string(),
                font: MathFont::Serif,
                italic: false,
                bold: false,
                spacing: MathSpacing::Op,
                scale: 1.0,
                limits: lims,
            });
        }
        if let Some((ch_sym, it, sp)) = lookup_math_symbol(cmd) {
            return Some(MathAst::Atom {
                text: ch_sym.to_string(),
                font: MathFont::Serif,
                italic: it,
                bold: false,
                spacing: sp,
                scale: 1.0,
                limits: false,
            });
        }
        Some(MathAst::plain_atom(cmd.to_string(), MathFont::Serif, false))
    }

    fn maybe_skip_array_colspec(&mut self) {
        self.skip_ws();
        if self.pos + 2 < self.chars.len()
            && self.chars[self.pos] == '['
            && matches!(self.chars[self.pos + 1], 't' | 'b' | 'c')
            && self.chars[self.pos + 2] == ']'
        {
            self.pos += 3;
            self.skip_ws();
        }
        if self.pos < self.chars.len() && self.chars[self.pos] == '{' {
            let mut idx = self.pos + 1;
            let mut valid = false;
            while idx < self.chars.len() && self.chars[idx] != '}' {
                let c = self.chars[idx];
                if matches!(c, 'l' | 'c' | 'r' | '|' | ' ') {
                    if matches!(c, 'l' | 'c' | 'r') {
                        valid = true;
                    }
                    idx += 1;
                } else {
                    valid = false;
                    break;
                }
            }
            if valid && idx < self.chars.len() && self.chars[idx] == '}' {
                self.pos = idx + 1;
            }
        }
    }

    fn parse_env(&mut self, env: &str, depth: usize) -> MathAst {
        if !self.check_depth(depth) {
            return MathAst::empty_row();
        }
        if env == "array" {
            self.maybe_skip_array_colspec();
        }
        let end_tok = format!("\\end{{{env}}}");
        let mut rows: Vec<Vec<MathAst>> = Vec::new();
        let mut cur_row: Vec<MathAst> = Vec::new();
        let n = self.chars.len();

        while self.pos < n && !self.limit_exceeded {
            let cell = self.parse_until(&["&", "\\\\", &end_tok], depth + 1);
            cur_row.push(cell);
            self.skip_ws();
            if self.starts_with_at("&", self.pos).is_some() {
                if !self.bump_token() {
                    break;
                }
                self.pos += 1;
                continue;
            }
            if self.starts_with_at("\\\\", self.pos).is_some() {
                if !self.bump_token() {
                    break;
                }
                self.pos += 2;
                self.skip_ws();
                if self.pos < n && self.chars[self.pos] == '[' {
                    let mut end_b = self.pos + 1;
                    while end_b < n && self.chars[end_b] != ']' {
                        end_b += 1;
                    }
                    if end_b < n {
                        self.pos = end_b + 1;
                    }
                }
                rows.push(cur_row);
                cur_row = Vec::new();
                continue;
            }
            if let Some(len) = self.starts_with_at(&end_tok, self.pos) {
                self.pos += len;
                break;
            }
            break;
        }

        let is_trailing_empty =
            cur_row.len() == 1 && matches!(&cur_row[0], MathAst::Row { items } if items.is_empty());
        if !cur_row.is_empty() && !is_trailing_empty {
            rows.push(cur_row);
        }
        MathAst::Matrix {
            env: env.to_string(),
            rows,
        }
    }
}

pub fn apply_math_style(ast: MathAst, bold: Option<bool>, italic: Option<bool>) -> MathAst {
    apply_math_style_bounded(ast, bold, italic, 0)
}

fn apply_math_style_bounded(
    ast: MathAst,
    bold: Option<bool>,
    italic: Option<bool>,
    depth: usize,
) -> MathAst {
    if depth > MAX_TEX_DEPTH {
        return ast;
    }
    match ast {
        MathAst::Atom {
            text,
            font,
            italic: cur_it,
            bold: cur_b,
            spacing,
            scale,
            limits,
        } => MathAst::Atom {
            text,
            font,
            italic: italic.unwrap_or(cur_it),
            bold: bold.unwrap_or(cur_b),
            spacing,
            scale,
            limits,
        },
        MathAst::Row { items } => MathAst::Row {
            items: items
                .into_iter()
                .map(|it| apply_math_style_bounded(it, bold, italic, depth + 1))
                .collect(),
        },
        MathAst::Script {
            base,
            sup,
            sub,
            limits,
        } => MathAst::Script {
            base: Box::new(apply_math_style_bounded(*base, bold, italic, depth + 1)),
            sup,
            sub,
            limits,
        },
        other => other,
    }
}

pub fn measure_math_str(text: &str, font_size: f64, italic: bool, bold: bool) -> f64 {
    let mut em = 0.0;
    for ch in text.chars() {
        let cp = ch as u32;
        if cp <= 0x20 {
            em += 0.28;
        } else if "ilI1|.,:;!'′".contains(ch) {
            em += 0.34;
        } else if "()[]{}⟨⟩⌊⌋⌈⌉".contains(ch) {
            em += 0.38;
        } else if "frtj".contains(ch) {
            em += 0.42;
        } else if "mwMW∑∏⋃⋂⨁⨂".contains(ch) {
            em += 0.88;
        } else if "∫∬∭∮".contains(ch) {
            em += if ch == '∫' {
                0.56
            } else if ch == '∬' {
                0.85
            } else {
                1.05
            };
        } else if "·•∘".contains(ch) {
            em += 0.34;
        } else if "−+×÷=<>≤≥≠≈≡∼≃≅∝±∓→←↔⇒⇐⇔↦∈∉⊂⊆⊃⊇∧∨∪∩".contains(ch)
        {
            em += 0.66;
        } else if "≪≫".contains(ch) {
            em += 0.92;
        } else if (0x1D400..=0x1D7FF).contains(&cp) {
            em += 0.78;
        } else if cp >= 0x2E80 {
            em += 1.02;
        } else if ch.is_ascii_uppercase() {
            em += 0.70;
        } else if ch.is_ascii_digit() {
            em += 0.54;
        } else {
            em += 0.56;
        }
    }
    let it_mul = if italic { 1.04 } else { 1.0 };
    let bd_mul = if bold { 1.06 } else { 1.0 };
    em * font_size * it_mul * bd_mul
}

pub fn render_math_delim(
    delim: &str,
    x: f64,
    top_y: f64,
    bot_y: f64,
    font_size: f64,
    color: &str,
) -> (f64, String) {
    if delim.is_empty() || delim == "." {
        return (0.0, String::new());
    }
    let h = (font_size * 1.15).max(bot_y - top_y);
    let mid_y = (top_y + bot_y) / 2.0;
    if h <= font_size * 1.42 {
        let w = measure_math_str(delim, font_size, false, false);
        let bl = mid_y + font_size * 0.32;
        let esc = escape_xml(delim);
        return (
            w,
            format!(
                "<text x=\"{:.2}\" y=\"{bl:.2}\" text-anchor=\"middle\" font-size=\"{font_size:.1}\" font-family=\"{MATH_SERIF_FONT}\" fill=\"{color}\">{esc}</text>",
                x + w / 2.0
            ),
        );
    }
    let sw = (font_size * 0.085).max(1.0);
    let y0 = top_y + 1.0;
    let y1 = bot_y - 1.0;

    if matches!(delim, "(" | ")") {
        let w = (font_size * 0.44 + h * 0.05).clamp(5.2, 9.5);
        let bow = w * 0.68;
        let d = if delim == "(" {
            format!(
                "M {:.2} {y0:.2} Q {:.2} {mid_y:.2}, {:.2} {y1:.2}",
                x + w - 1.0,
                x + w - 1.0 - bow,
                x + w - 1.0
            )
        } else {
            format!(
                "M {:.2} {y0:.2} Q {:.2} {mid_y:.2}, {:.2} {y1:.2}",
                x + 1.0,
                x + 1.0 + bow,
                x + 1.0
            )
        };
        return (
            w,
            format!(
                "<path d=\"{d}\" fill=\"none\" stroke=\"{color}\" stroke-width=\"{sw:.2}\" stroke-linecap=\"round\" />"
            ),
        );
    }

    if matches!(delim, "[" | "]" | "⌊" | "⌋" | "⌈" | "⌉") {
        let w = (font_size * 0.42).max(5.0);
        let is_left = matches!(delim, "[" | "⌊" | "⌈");
        let has_top = matches!(delim, "[" | "]" | "⌈" | "⌉");
        let has_bot = matches!(delim, "[" | "]" | "⌊" | "⌋");
        let spine_x = if is_left { x + 1.4 } else { x + w - 1.4 };
        let tip_x = if is_left { x + w - 0.8 } else { x + 0.8 };
        let mut parts = Vec::with_capacity(3);
        if has_top {
            parts.push(format!("M {tip_x:.2} {y0:.2} H {spine_x:.2}"));
        } else {
            parts.push(format!("M {spine_x:.2} {y0:.2}"));
        }
        parts.push(format!("V {y1:.2}"));
        if has_bot {
            parts.push(format!("H {tip_x:.2}"));
        }
        return (
            w,
            format!(
                "<path d=\"{}\" fill=\"none\" stroke=\"{color}\" stroke-width=\"{sw:.2}\" stroke-linecap=\"square\" stroke-linejoin=\"miter\" />",
                parts.join(" ")
            ),
        );
    }

    if matches!(delim, "{" | "}") {
        let w = (font_size * 0.56).max(6.8);
        let r = ((y1 - y0) * 0.16).clamp(0.0, 4.5);
        let mid_x = x + w * 0.52;
        let outer_x = if delim == "{" { x + 1.0 } else { x + w - 1.0 };
        let inner_x = if delim == "{" { x + w - 0.8 } else { x + 0.8 };
        let d = format!(
            "M {inner_x:.2} {y0:.2} Q {mid_x:.2} {y0:.2}, {mid_x:.2} {:.2} V {:.2} Q {mid_x:.2} {mid_y:.2}, {outer_x:.2} {mid_y:.2} Q {mid_x:.2} {mid_y:.2}, {mid_x:.2} {:.2} V {:.2} Q {mid_x:.2} {y1:.2}, {inner_x:.2} {y1:.2}",
            y0 + r,
            mid_y - r,
            mid_y + r,
            y1 - r
        );
        return (
            w,
            format!(
                "<path d=\"{d}\" fill=\"none\" stroke=\"{color}\" stroke-width=\"{sw:.2}\" stroke-linecap=\"round\" />"
            ),
        );
    }

    if matches!(delim, "|" | "‖") {
        let is_dbl = delim == "‖";
        let w = if is_dbl {
            (font_size * 0.48).max(6.0)
        } else {
            (font_size * 0.32).max(4.0)
        };
        if is_dbl {
            let x_a = x + w * 0.32;
            let x_b = x + w * 0.68;
            return (
                w,
                format!(
                    "<line x1=\"{x_a:.2}\" y1=\"{y0:.2}\" x2=\"{x_a:.2}\" y2=\"{y1:.2}\" stroke=\"{color}\" stroke-width=\"{sw:.2}\" /><line x1=\"{x_b:.2}\" y1=\"{y0:.2}\" x2=\"{x_b:.2}\" y2=\"{y1:.2}\" stroke=\"{color}\" stroke-width=\"{sw:.2}\" />"
                ),
            );
        }
        let cx = x + w / 2.0;
        return (
            w,
            format!(
                "<line x1=\"{cx:.2}\" y1=\"{y0:.2}\" x2=\"{cx:.2}\" y2=\"{y1:.2}\" stroke=\"{color}\" stroke-width=\"{sw:.2}\" />"
            ),
        );
    }

    if matches!(delim, "⟨" | "⟩") {
        let w = (font_size * 0.46).max(5.5);
        let d = if delim == "⟨" {
            format!(
                "M {:.2} {y0:.2} L {:.2} {mid_y:.2} L {:.2} {y1:.2}",
                x + w - 1.0,
                x + 1.2,
                x + w - 1.0
            )
        } else {
            format!(
                "M {:.2} {y0:.2} L {:.2} {mid_y:.2} L {:.2} {y1:.2}",
                x + 1.0,
                x + w - 1.2,
                x + 1.0
            )
        };
        return (
            w,
            format!(
                "<path d=\"{d}\" fill=\"none\" stroke=\"{color}\" stroke-width=\"{sw:.2}\" stroke-linecap=\"round\" stroke-linejoin=\"round\" />"
            ),
        );
    }

    let w = measure_math_str(delim, font_size, false, false);
    let esc = escape_xml(delim);
    (
        w,
        format!(
            "<text x=\"{:.2}\" y=\"{:.2}\" text-anchor=\"middle\" font-size=\"{font_size:.1}\" font-family=\"{MATH_SERIF_FONT}\" fill=\"{color}\">{esc}</text>",
            x + w / 2.0,
            mid_y + font_size * 0.32
        ),
    )
}

pub fn layout_math_ast(ast: &MathAst, font_size: f64, display_style: bool) -> SvgMathBox {
    layout_math_ast_bounded(ast, font_size, display_style, 0)
}

fn layout_math_ast_bounded(
    ast: &MathAst,
    font_size: f64,
    display_style: bool,
    depth: usize,
) -> SvgMathBox {
    if depth > MAX_TEX_DEPTH {
        return SvgMathBox::empty(font_size);
    }
    match ast {
        MathAst::Space { em } => SvgMathBox::new(
            (em * font_size).max(0.0),
            font_size * 0.72,
            font_size * 0.2,
            |_x, _y, _c| String::new(),
        ),
        MathAst::Atom {
            text,
            font,
            italic,
            bold,
            spacing,
            scale,
            ..
        } => {
            let sc = if scale.is_finite() && *scale > 0.0 {
                *scale
            } else {
                1.0
            };
            let eff = font_size * sc;
            let tw = measure_math_str(text, eff, *italic, *bold);
            let pad_l = match spacing {
                MathSpacing::Bin => font_size * 0.18,
                MathSpacing::Rel => font_size * 0.24,
                MathSpacing::Op => font_size * if sc > 1.0 { 0.10 } else { 0.14 },
                MathSpacing::Ord | MathSpacing::Punct => 0.0,
            };
            let pad_r = match spacing {
                MathSpacing::Bin => font_size * 0.18,
                MathSpacing::Rel => font_size * 0.24,
                MathSpacing::Op | MathSpacing::Punct => font_size * 0.16,
                MathSpacing::Ord => 0.0,
            };
            let y_shift = if sc > 1.2 { eff * 0.08 } else { 0.0 };
            let asc = (font_size * 0.74).max(eff * 0.76 - y_shift);
            let desc = (font_size * 0.22).max(eff * 0.24 + y_shift);
            let ff = match font {
                MathFont::Sans => MATH_TEXT_FONT,
                MathFont::Serif => MATH_SERIF_FONT,
            };
            let st_attr = if *italic {
                " font-style=\"italic\""
            } else {
                ""
            };
            let wt_attr = if *bold { " font-weight=\"700\"" } else { "" };
            let esc = escape_xml(text);
            SvgMathBox::new(pad_l + tw + pad_r, asc, desc, move |x, by, col| {
                format!(
                    "<text x=\"{:.2}\" y=\"{:.2}\" font-size=\"{eff:.1}\" font-family=\"{ff}\"{st_attr}{wt_attr} fill=\"{col}\">{esc}</text>",
                    x + pad_l,
                    by + y_shift
                )
            })
        }
        MathAst::Row { items } => {
            if items.is_empty() {
                return SvgMathBox::empty(font_size);
            }
            let mut boxes = Vec::with_capacity(items.len());
            let mut offsets = Vec::with_capacity(items.len());
            let mut w = 0.0;
            let mut asc = font_size * 0.72;
            let mut desc = font_size * 0.2;
            for item in items {
                let b = layout_math_ast_bounded(item, font_size, display_style, depth + 1);
                offsets.push(w);
                w += b.width;
                asc = asc.max(b.ascent);
                desc = desc.max(b.descent);
                boxes.push(b);
            }
            SvgMathBox::new(w, asc, desc, move |x, by, col| {
                let mut out = String::new();
                for (b, off) in boxes.iter().zip(offsets.iter()) {
                    out.push_str(&b.render(x + *off, by, col));
                }
                out
            })
        }
        MathAst::Frac { num, den } => {
            let cs = (font_size * if display_style { 0.84 } else { 0.78 }).max(7.2);
            let nb = layout_math_ast_bounded(num, cs, false, depth + 1);
            let db = layout_math_ast_bounded(den, cs, false, depth + 1);
            let inner_w = nb.width.max(db.width);
            let hpad = (font_size * 0.2).max(2.5);
            let w = inner_w + hpad * 2.0;
            let axis = font_size * 0.29;
            let gap_a = (font_size * 0.16).max(1.8);
            let gap_b = (font_size * 0.18).max(2.0);
            let bar_t = (font_size * 0.072).max(0.85);
            let n_rel = -(axis + bar_t / 2.0 + gap_a + nb.descent);
            let d_rel = -(axis - bar_t / 2.0 - gap_b - db.ascent);
            let asc = (font_size * 0.78).max(-n_rel + nb.ascent);
            let desc = (font_size * 0.28).max(d_rel + db.descent);
            let outer_pad = font_size * 0.06;

            SvgMathBox::new(w + font_size * 0.12, asc, desc, move |x, by, col| {
                let left = x + outer_pad;
                let bar_y = by - axis;
                format!(
                    "{}<line x1=\"{left:.2}\" y1=\"{bar_y:.2}\" x2=\"{:.2}\" y2=\"{bar_y:.2}\" stroke=\"{col}\" stroke-width=\"{bar_t:.2}\" />{}",
                    nb.render(left + (w - nb.width) / 2.0, by + n_rel, col),
                    left + w,
                    db.render(left + (w - db.width) / 2.0, by + d_rel, col)
                )
            })
        }
        MathAst::Sqrt { body, index } => {
            let bb = layout_math_ast_bounded(body, font_size, display_style, depth + 1);
            let ib = index.as_ref().map(|idx| {
                layout_math_ast_bounded(idx, (font_size * 0.62).max(6.8), false, depth + 1)
            });
            let rt = (font_size * 0.072).max(0.85);
            let tc = (font_size * 0.19).max(2.2);
            let hw = (font_size * 0.58).max(6.8);
            let idx_w = ib.as_ref().map_or(0.0, |b| (b.width - hw * 0.42).max(0.0));
            let rpad = (font_size * 0.14).max(2.0);
            let asc = bb.ascent + tc + rt;
            let desc = bb.descent.max(font_size * 0.22);
            let w = idx_w + hw + bb.width + rpad;

            SvgMathBox::new(w, asc, desc, move |x, by, col| {
                let top_y = by - asc + rt / 2.0;
                let bot_y = by + desc * 0.85;
                let bx = x + idx_w + hw;
                let knee_y = by - bb.ascent * 0.36;
                let pd = format!(
                    "M {:.2} {:.2} L {:.2} {knee_y:.2} L {:.2} {bot_y:.2} L {:.2} {top_y:.2} H {:.2}",
                    x + idx_w + 0.6,
                    knee_y + 1.4,
                    x + idx_w + hw * 0.36,
                    x + idx_w + hw * 0.58,
                    bx - 0.8,
                    bx + bb.width + rpad * 0.5
                );
                let imk = ib.as_ref().map_or_else(String::new, |idx_box| {
                    idx_box.render(x + idx_w + hw * 0.38 - idx_box.width, knee_y - 2.0, col)
                });
                format!(
                    "{imk}<path d=\"{pd}\" fill=\"none\" stroke=\"{col}\" stroke-width=\"{rt:.2}\" stroke-linecap=\"round\" stroke-linejoin=\"round\" />{}",
                    bb.render(bx, by, col)
                )
            })
        }
        MathAst::Script {
            base,
            sup,
            sub,
            limits,
        } => {
            let bb = layout_math_ast_bounded(base, font_size, display_style, depth + 1);
            let ss = (font_size * 0.72).max(6.8);
            let sup_b = sup
                .as_ref()
                .map(|s| layout_math_ast_bounded(s, ss, false, depth + 1));
            let sub_b = sub
                .as_ref()
                .map(|s| layout_math_ast_bounded(s, ss, false, depth + 1));

            if *limits && display_style {
                let col_w = bb
                    .width
                    .max(sup_b.as_ref().map_or(0.0, |b| b.width))
                    .max(sub_b.as_ref().map_or(0.0, |b| b.width));
                let gap = (font_size * 0.12).max(1.4);
                let sup_rel = sup_b
                    .as_ref()
                    .map_or(0.0, |b| -(bb.ascent + gap + b.descent));
                let sub_rel = sub_b.as_ref().map_or(0.0, |b| bb.descent + gap + b.ascent);
                let asc = sup_b.as_ref().map_or(bb.ascent, |b| -sup_rel + b.ascent);
                let desc = sub_b.as_ref().map_or(bb.descent, |b| sub_rel + b.descent);
                let lead = font_size * 0.04;

                return SvgMathBox::new(col_w + font_size * 0.14, asc, desc, move |x, by, col| {
                    let cx = x + lead + col_w / 2.0;
                    let mut out = bb.render(cx - bb.width / 2.0, by, col);
                    if let Some(ref sb) = sup_b {
                        out.push_str(&sb.render(cx - sb.width / 2.0, by + sup_rel, col));
                    }
                    if let Some(ref sb) = sub_b {
                        out.push_str(&sb.render(cx - sb.width / 2.0, by + sub_rel, col));
                    }
                    out
                });
            }

            let sup_s = (bb.ascent * 0.56).max(font_size * 0.42);
            let sub_s = (bb.descent + font_size * 0.16).max(font_size * 0.24);
            let sw = sup_b
                .as_ref()
                .map_or(0.0, |b| b.width)
                .max(sub_b.as_ref().map_or(0.0, |b| b.width));
            let asc = sup_b
                .as_ref()
                .map_or(bb.ascent, |b| bb.ascent.max(sup_s + b.ascent));
            let desc = sub_b
                .as_ref()
                .map_or(bb.descent, |b| bb.descent.max(sub_s + b.descent));
            let gx = (font_size * 0.05).max(0.6);

            SvgMathBox::new(bb.width + gx + sw, asc, desc, move |x, by, col| {
                let sx = x + bb.width + gx;
                let mut out = bb.render(x, by, col);
                if let Some(ref sb) = sup_b {
                    out.push_str(&sb.render(sx, by - sup_s, col));
                }
                if let Some(ref sb) = sub_b {
                    out.push_str(&sb.render(sx, by + sub_s, col));
                }
                out
            })
        }
        MathAst::Delim { left, right, body } => {
            let bb = layout_math_ast_bounded(body, font_size, display_style, depth + 1);
            let top_r = -(bb.ascent + 1.0);
            let bot_r = bb.descent + 1.0;
            let (lw, _) = render_math_delim(left, 0.0, top_r, bot_r, font_size, "currentColor");
            let (rw, _) = render_math_delim(right, 0.0, top_r, bot_r, font_size, "currentColor");
            let pad = 1.2;
            let left_s = left.clone();
            let right_s = right.clone();

            SvgMathBox::new(
                lw + pad + bb.width + pad + rw,
                (bb.ascent + 1.0).max(font_size * 0.78),
                (bb.descent + 1.0).max(font_size * 0.24),
                move |x, by, col| {
                    let (l_w, l_m) =
                        render_math_delim(&left_s, x, by + top_r, by + bot_r, font_size, col);
                    let bx = x + l_w + pad;
                    let (_, r_m) = render_math_delim(
                        &right_s,
                        bx + bb.width + pad,
                        by + top_r,
                        by + bot_r,
                        font_size,
                        col,
                    );
                    format!("{l_m}{}{r_m}", bb.render(bx, by, col))
                },
            )
        }
        MathAst::Accent { kind, body } => {
            let bb = layout_math_ast_bounded(body, font_size, display_style, depth + 1);
            let sw = (font_size * 0.072).max(0.85);
            let acc_kind = *kind;
            if acc_kind == AccentKind::Underline {
                let ed = (font_size * 0.22).max(2.6);
                let bw = bb.width;
                let bdesc = bb.descent;
                return SvgMathBox::new(bw, bb.ascent, bdesc + ed, move |x, by, col| {
                    let ly = by + bdesc + ed * 0.55;
                    format!(
                        "{}<line x1=\"{x:.2}\" y1=\"{ly:.2}\" x2=\"{:.2}\" y2=\"{ly:.2}\" stroke=\"{col}\" stroke-width=\"{sw:.2}\" />",
                        bb.render(x, by, col),
                        x + bw
                    )
                });
            }

            let ea = (font_size * 0.3).max(3.6);
            let bw = bb.width;
            let basc = bb.ascent;
            SvgMathBox::new(bw, basc + ea, bb.descent, move |x, by, col| {
                let cx = x + bw / 2.0;
                let ay = by - basc - ea * 0.45;
                let mk = match acc_kind {
                    AccentKind::Hat => {
                        let hw = (bw * 0.5).min(font_size * 0.34);
                        format!(
                            "<path d=\"M {:.2} {:.2} L {cx:.2} {:.2} L {:.2} {:.2}\" fill=\"none\" stroke=\"{col}\" stroke-width=\"{sw:.2}\" stroke-linecap=\"round\" stroke-linejoin=\"round\" />",
                            cx - hw,
                            ay + 1.6,
                            ay - 1.2,
                            cx + hw,
                            ay + 1.6
                        )
                    }
                    AccentKind::Bar | AccentKind::Overline => format!(
                        "<line x1=\"{x:.2}\" y1=\"{ay:.2}\" x2=\"{:.2}\" y2=\"{ay:.2}\" stroke=\"{col}\" stroke-width=\"{sw:.2}\" />",
                        x + bw
                    ),
                    AccentKind::Vec => {
                        let x0 = x + 0.5;
                        let x1 = x + (bw - 0.5).max(4.0);
                        format!(
                            "<path d=\"M {x0:.2} {ay:.2} H {x1:.2} M {:.2} {:.2} L {x1:.2} {ay:.2} L {:.2} {:.2}\" fill=\"none\" stroke=\"{col}\" stroke-width=\"{sw:.2}\" stroke-linecap=\"round\" stroke-linejoin=\"round\" />",
                            x1 - 2.4,
                            ay - 1.5,
                            x1 - 2.4,
                            ay + 1.5
                        )
                    }
                    AccentKind::Tilde => {
                        let hw = (bw * 0.48).min(font_size * 0.36);
                        format!(
                            "<path d=\"M {:.2} {:.2} Q {:.2} {:.2}, {cx:.2} {ay:.2} Q {:.2} {:.2}, {:.2} {:.2}\" fill=\"none\" stroke=\"{col}\" stroke-width=\"{sw:.2}\" stroke-linecap=\"round\" />",
                            cx - hw,
                            ay + 0.6,
                            cx - hw * 0.5,
                            ay - 1.6,
                            cx + hw * 0.5,
                            ay + 1.6,
                            cx + hw,
                            ay - 0.6
                        )
                    }
                    AccentKind::Dot => {
                        let r = (font_size * 0.08).max(0.95);
                        format!("<circle cx=\"{cx:.2}\" cy=\"{ay:.2}\" r=\"{r:.2}\" fill=\"{col}\" />")
                    }
                    AccentKind::Ddot | AccentKind::Underline => {
                        let dx = (font_size * 0.14).max(1.8);
                        let r = (font_size * 0.075).max(0.9);
                        format!(
                            "<circle cx=\"{:.2}\" cy=\"{ay:.2}\" r=\"{r:.2}\" fill=\"{col}\" /><circle cx=\"{:.2}\" cy=\"{ay:.2}\" r=\"{r:.2}\" fill=\"{col}\" />",
                            cx - dx,
                            cx + dx
                        )
                    }
                };
                format!("{}{mk}", bb.render(x, by, col))
            })
        }
        MathAst::Matrix { env, rows } => {
            let cs = (font_size * 0.88).max(8.0);
            let cboxes: Vec<Vec<SvgMathBox>> = rows
                .iter()
                .map(|row| {
                    row.iter()
                        .map(|cell| layout_math_ast_bounded(cell, cs, false, depth + 1))
                        .collect()
                })
                .collect();
            let ncols = cboxes.iter().map(Vec::len).max().unwrap_or(0);
            if cboxes.is_empty() || ncols == 0 {
                return SvgMathBox::empty(font_size);
            }

            let mut col_w = vec![0.0_f64; ncols];
            let mut r_asc = Vec::with_capacity(cboxes.len());
            let mut r_desc = Vec::with_capacity(cboxes.len());
            for row in &cboxes {
                let mut ra = cs * 0.72;
                let mut rd = cs * 0.22;
                for (ci, b) in row.iter().enumerate() {
                    col_w[ci] = col_w[ci].max(b.width);
                    ra = ra.max(b.ascent);
                    rd = rd.max(b.descent);
                }
                r_asc.push(ra);
                r_desc.push(rd);
            }

            let cgap = font_size * 0.55;
            let rgap = font_size * 0.28;
            let in_w = col_w.iter().sum::<f64>() + (ncols.saturating_sub(1) as f64) * cgap;
            let in_h = r_asc.iter().sum::<f64>()
                + r_desc.iter().sum::<f64>()
                + (cboxes.len().saturating_sub(1) as f64) * rgap;

            let (ld, rd_sym) = match env.as_str() {
                "cases" => ("{", "."),
                "pmatrix" => ("(", ")"),
                "bmatrix" => ("[", "]"),
                "Bmatrix" => ("{", "}"),
                "vmatrix" => ("|", "|"),
                "Vmatrix" => ("‖", "‖"),
                _ => (".", "."),
            };
            let axis = font_size * 0.29;
            let asc = in_h / 2.0 + axis;
            let desc = (in_h / 2.0 - axis).max(0.0);
            let (lw, _) = render_math_delim(ld, 0.0, -asc, desc, font_size, "currentColor");
            let (rw, _) = render_math_delim(rd_sym, 0.0, -asc, desc, font_size, "currentColor");
            let pad = if ld != "." || rd_sym != "." { 2.5 } else { 0.0 };
            let left_align = env == "cases" || env.starts_with("align");

            SvgMathBox::new(lw + pad + in_w + pad + rw, asc, desc, move |x, by, col| {
                let ty = by - asc;
                let bty = by + desc;
                let (l_w, l_m) = render_math_delim(ld, x, ty, bty, font_size, col);
                let gx = x + l_w + pad;
                let (_, r_m) = render_math_delim(rd_sym, gx + in_w + pad, ty, bty, font_size, col);
                let mut out = String::new();
                out.push_str(&l_m);
                out.push_str(&r_m);
                let mut cy = ty;
                for (ri, row) in cboxes.iter().enumerate() {
                    let rb = cy + r_asc[ri];
                    let mut cx = gx;
                    for (ci, b) in row.iter().enumerate() {
                        let ax = if left_align {
                            cx
                        } else {
                            cx + (col_w[ci] - b.width) / 2.0
                        };
                        out.push_str(&b.render(ax, rb, col));
                        cx += col_w[ci] + cgap;
                    }
                    cy += r_asc[ri] + r_desc[ri] + rgap;
                }
                out
            })
        }
    }
}

pub fn split_top_level_latex_lines(raw_latex: &str) -> Vec<String> {
    let norm = raw_latex.replace("\r\n", "\n").replace('\r', "\n");
    let norm = norm.trim();
    if norm.is_empty() {
        return Vec::new();
    }

    let chars: Vec<char> = norm.chars().collect();
    let n = chars.len();
    let mut lines = Vec::new();
    let mut buf = String::new();
    let mut env_d = 0usize;
    let mut brace_d = 0usize;
    let mut i = 0usize;

    let starts_with_chars = |pat: &[char], at: usize| -> bool {
        at + pat.len() <= n && chars[at..at + pat.len()] == *pat
    };
    let begin_pat = ['\\', 'b', 'e', 'g', 'i', 'n', '{'];
    let end_pat = ['\\', 'e', 'n', 'd', '{'];

    while i < n {
        if starts_with_chars(&begin_pat, i) {
            env_d = env_d.saturating_add(1);
            buf.push_str("\\begin{");
            i += 7;
            continue;
        }
        if starts_with_chars(&end_pat, i) {
            env_d = env_d.saturating_sub(1);
            buf.push_str("\\end{");
            i += 5;
            continue;
        }
        let ch = chars[i];
        if ch == '{' {
            brace_d = brace_d.saturating_add(1);
        } else if ch == '}' {
            brace_d = brace_d.saturating_sub(1);
        }
        if env_d == 0 && brace_d == 0 {
            if ch == '\n' {
                let seg = buf.trim();
                if !seg.is_empty() {
                    lines.push(seg.to_string());
                }
                buf.clear();
                i += 1;
                continue;
            }
            if ch == '\\' && i + 1 < n && chars[i + 1] == '\\' {
                let seg = buf.trim();
                if !seg.is_empty() {
                    lines.push(seg.to_string());
                }
                buf.clear();
                i += 2;
                if i < n && chars[i] == '[' {
                    let mut end_b = i + 1;
                    while end_b < n && chars[end_b] != ']' {
                        end_b += 1;
                    }
                    if end_b < n {
                        i = end_b + 1;
                    }
                }
                continue;
            }
        }
        buf.push(ch);
        i += 1;
    }

    let tail = buf.trim();
    if !tail.is_empty() {
        lines.push(tail.to_string());
    }
    lines
}

fn is_clean_math_break(node: &MathAst) -> bool {
    matches!(
        node,
        MathAst::Atom {
            spacing: MathSpacing::Rel | MathSpacing::Bin | MathSpacing::Punct,
            ..
        }
    )
}

fn split_wide_math_row(items: &[MathAst], max_width: f64, font_size: f64) -> Vec<MathAst> {
    if items.len() <= 1 {
        return vec![MathAst::Row {
            items: items.to_vec(),
        }];
    }
    let mut lines = Vec::new();
    let mut cur: Vec<MathAst> = Vec::new();
    let mut cur_w = 0.0;
    let mut last_brk: Option<usize> = None;

    for item in items {
        let bw = layout_math_ast(item, font_size, true).width;
        if cur_w + bw > max_width && !cur.is_empty() {
            if let Some(brk_idx) = last_brk {
                let left = cur[..=brk_idx].to_vec();
                let mut rest = cur[brk_idx + 1..].to_vec();
                rest.push(item.clone());
                lines.push(MathAst::Row { items: left });
                cur = rest;
                cur_w = cur
                    .iter()
                    .map(|nd| layout_math_ast(nd, font_size, true).width)
                    .sum();
                last_brk = cur
                    .iter()
                    .enumerate()
                    .filter(|(_, nd)| is_clean_math_break(nd))
                    .map(|(k, _)| k)
                    .next_back();
                continue;
            }
        }
        cur.push(item.clone());
        cur_w += bw;
        if is_clean_math_break(item) {
            last_brk = Some(cur.len() - 1);
        }
    }
    if !cur.is_empty() {
        lines.push(MathAst::Row { items: cur });
    }
    lines
}

pub fn plan_svg_math_block(
    raw_latex: &str,
    max_width: f64,
    font_size: f64,
) -> Option<SvgMathBlockPlan> {
    let cleaned = raw_latex.replace("\r\n", "\n").replace('\r', "\n");
    let cleaned = cleaned.trim();
    if cleaned.is_empty() {
        return None;
    }
    let raw_lines = split_top_level_latex_lines(cleaned);
    if raw_lines.is_empty() {
        return None;
    }

    let mut planned: Vec<(SvgMathBox, f64, f64, f64)> = Vec::new();
    let line_gap = 6.0;
    let mut total_h = 0.0;

    for rl in raw_lines {
        let ast = TexParser::new(&rl).parse();
        let whole = layout_math_ast(&ast, font_size, true);
        let segs = match &ast {
            MathAst::Row { items } if whole.width > max_width / 0.78 => {
                split_wide_math_row(items, max_width / 0.84, font_size)
            }
            _ => vec![ast],
        };

        for (s_idx, seg) in segs.iter().enumerate() {
            let math_box = layout_math_ast(seg, font_size, true);
            let indent = if s_idx > 0 { 10.0 } else { 0.0 };
            let avail = (max_width - indent).max(40.0);
            let sc = if math_box.width > avail && math_box.width > 0.0 {
                (avail / math_box.width).max(0.56)
            } else {
                1.0
            };
            if !planned.is_empty() {
                total_h += line_gap;
            }
            let bl_off = total_h + math_box.ascent * sc;
            total_h += (math_box.ascent + math_box.descent) * sc;
            planned.push((math_box, sc, indent, bl_off));
        }
    }

    Some(SvgMathBlockPlan {
        raw_latex: cleaned.to_string(),
        height: total_h.ceil().max(16.0),
        lines: planned,
    })
}

pub fn render_svg_math_block(plan: &SvgMathBlockPlan, x: f64, y: f64, color: &str) -> String {
    let mut parts = String::new();
    for (math_box, sc, indent, bl_off) in &plan.lines {
        let lx = x + *indent;
        let ly = y + *bl_off;
        if (*sc - 1.0).abs() < 0.005 {
            parts.push_str(&math_box.render(lx, ly, color));
        } else {
            parts.push_str(&format!(
                "<g transform=\"translate({lx:.2} {ly:.2}) scale({sc:.3})\">{}</g>",
                math_box.render(0.0, 0.0, color)
            ));
        }
    }
    let esc_attr = escape_xml_attr(&plan.raw_latex);
    format!(
        "<g class=\"ps-math\" data-latex=\"{esc_attr}\" aria-label=\"{esc_attr}\"><g class=\"math-expr\">{parts}</g></g>"
    )
}
