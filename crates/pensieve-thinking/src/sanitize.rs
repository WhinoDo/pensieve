//! Visual card icon, short role tag, and LaTeX expression sanitizers.

use std::collections::HashSet;
use std::sync::OnceLock;

use pensieve_io::{MAX_ICON_CHARS, MAX_LATEX_CHARS, MAX_TAG_CHARS};
use regex::Regex;

pub(crate) fn slice_chars(s: &str, max_chars: usize) -> String {
    s.chars().take(max_chars).collect()
}

pub(crate) fn is_cjk_or_kana_hangul(ch: char) -> bool {
    let cp = ch as u32;
    (0x3040..=0x30FF).contains(&cp)
        || (0x3400..=0x9FFF).contains(&cp)
        || (0xF900..=0xFAFF).contains(&cp)
        || (0xAC00..=0xD7AF).contains(&cp)
}

fn is_combining_mark(ch: char) -> bool {
    let cp = ch as u32;
    (0x0300..=0x036F).contains(&cp)
        || (0x1AB0..=0x1AFF).contains(&cp)
        || (0x1DC0..=0x1DFF).contains(&cp)
        || (0x20D0..=0x20FF).contains(&cp)
        || (0xFE20..=0xFE2F).contains(&cp)
}

/// Extracts and validates a single visual card icon (Emoji / ZWJ cluster / math symbol).
/// Rejects plain ASCII letters/digits (unless keycap `\u{20E3}`) and CJK characters.
#[must_use]
pub fn clean_card_icon(raw: &str) -> String {
    let Some(token) = raw.split_whitespace().next() else {
        return String::new();
    };
    if token.is_empty() {
        return String::new();
    }
    let chars: Vec<char> = token.chars().collect();
    let n = chars.len();
    let mut end = 1usize;
    let first_cp = chars[0] as u32;
    if (0x1F1E6..=0x1F1FF).contains(&first_cp)
        && n >= 2
        && (0x1F1E6..=0x1F1FF).contains(&(chars[1] as u32))
    {
        end = 2;
    } else {
        while end < n {
            let cp = chars[end] as u32;
            if matches!(cp, 0xFE0E | 0xFE0F | 0x20E3)
                || (0x1F3FB..=0x1F3FF).contains(&cp)
                || (0xE0020..=0xE007F).contains(&cp)
                || is_combining_mark(chars[end])
            {
                end += 1;
                continue;
            }
            if cp == 0x200D && end + 1 < n {
                end += 2;
                continue;
            }
            break;
        }
    }
    let cluster = &chars[..end];
    if cluster.is_empty() || cluster.len() > MAX_ICON_CHARS {
        return String::new();
    }
    if cluster.iter().copied().any(is_cjk_or_kana_hangul) {
        return String::new();
    }
    let has_keycap = cluster.contains(&'\u{20e3}');
    if !has_keycap && cluster.iter().any(|&c| (0x21..=0x7E).contains(&(c as u32))) {
        return String::new();
    }
    if cluster.iter().all(|c| c.is_control()) {
        return String::new();
    }
    cluster.iter().collect()
}

fn is_tag_wrap_char(c: char) -> bool {
    matches!(
        c,
        ' ' | '\t'
            | '\r'
            | '\n'
            | '['
            | ']'
            | '【'
            | '】'
            | '「'
            | '」'
            | '『'
            | '』'
            | '（'
            | '）'
            | '('
            | ')'
            | '<'
            | '>'
            | '《'
            | '》'
            | ':'
            | '：'
            | '·'
            | '-'
            | '—'
            | '_'
    )
}

/// Sanitizes a short dynamic card role tag (max 12 chars, stripping wrappers, emojis, and placeholders).
#[must_use]
pub fn clean_card_tag(raw: &str) -> String {
    let collapsed = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut text = collapsed.trim_matches(is_tag_wrap_char).to_string();
    if text.is_empty() {
        return String::new();
    }
    let lead_icon = clean_card_icon(&text);
    if !lead_icon.is_empty() && text.starts_with(&lead_icon) {
        let rest = text[lead_icon.len()..].trim_matches(is_tag_wrap_char);
        if rest.is_empty() {
            return String::new();
        }
        text = rest.to_string();
    }
    let filtered: String = text
        .chars()
        .filter(|&ch| ch.is_alphanumeric() || matches!(ch, ' ' | '-' | '/' | '+' | '&' | '·'))
        .collect();
    let ws = filtered.split_whitespace().collect::<Vec<_>>().join(" ");
    let trimmed = ws.trim_matches([' ', '-', '/', '+', '&', '·']);
    let cleaned = slice_chars(trimmed, MAX_TAG_CHARS).trim().to_string();
    if cleaned.is_empty() {
        return String::new();
    }
    if matches!(
        cleaned.to_lowercase().as_str(),
        "卡片"
            | "节点"
            | "语义卡片"
            | "思考卡片"
            | "内容"
            | "条目"
            | "标签"
            | "card"
            | "node"
            | "tag"
            | "null"
            | "none"
            | "n/a"
    ) {
        return String::new();
    }
    cleaned
}

fn restore_json_escaped_latex(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len() + 8);
    let chars: Vec<char> = raw.chars().collect();
    for (idx, &ch) in chars.iter().enumerate() {
        match ch {
            '\u{0008}' => out.push_str("\\b"),
            '\u{000c}' => out.push_str("\\f"),
            '\t' => {
                if chars.get(idx + 1).is_some_and(char::is_ascii_alphabetic) {
                    out.push_str("\\t");
                } else {
                    out.push(' ');
                }
            }
            '\r' => {
                if chars
                    .get(idx + 1)
                    .is_some_and(|c| matches!(c, 'h' | 'i' | 'a'))
                {
                    out.push_str("\\r");
                } else if chars.get(idx + 1) != Some(&'\n') {
                    out.push('\n');
                }
            }
            '\0' => {}
            _ => out.push(ch),
        }
    }
    out
}

fn has_balanced_latex_braces(expr: &str) -> bool {
    let mut depth = 0i32;
    let mut escaped = false;
    for ch in expr.chars() {
        if escaped {
            escaped = false;
            continue;
        }
        if ch == '\\' {
            escaped = true;
            continue;
        }
        if ch == '{' {
            depth += 1;
        } else if ch == '}' {
            depth -= 1;
            if depth < 0 {
                return false;
            }
        }
    }
    depth == 0
}

fn strip_latex_text_spans(expr: &str) -> String {
    static TEXT_SPAN_RE: OnceLock<Regex> = OnceLock::new();
    let re = TEXT_SPAN_RE.get_or_init(|| {
        Regex::new(r"\\(?:text|textbf|textit|textrm|mathrm|operatorname)\s*\{[^{}]*\}")
            .expect("static regex")
    });
    re.replace_all(expr, " ").into_owned()
}

/// Sanitizes LaTeX expressions: restores swallowed JSON escapes, strips outer `$`/`$$`/`\[` delimiters,
/// normalizes Unicode math symbols, rejects unbalanced braces or bare CJK prose, and truncates safely.
#[must_use]
pub fn clean_latex_expression(raw: &str) -> String {
    let mut text = restore_json_escaped_latex(raw).trim().to_string();
    if text.is_empty() {
        return String::new();
    }
    for _ in 0..2 {
        if text.len() >= 4
            && ((text.starts_with("$$") && text.ends_with("$$"))
                || (text.starts_with("\\[") && text.ends_with("\\]"))
                || (text.starts_with("\\(") && text.ends_with("\\)")))
        {
            text = text[2..text.len() - 2].trim().to_string();
        } else if text.len() >= 2
            && text.starts_with('$')
            && text.ends_with('$')
            && !text.contains('\n')
            && !text[1..text.len() - 1].contains('$')
        {
            text = text[1..text.len() - 1].trim().to_string();
        } else {
            break;
        }
    }
    if text.is_empty() {
        return String::new();
    }

    let unicode_replacements: [(char, &str); 22] = [
        ('≤', "\\le"),
        ('≥', "\\ge"),
        ('≠', "\\ne"),
        ('≈', "\\approx"),
        ('×', "\\times"),
        ('·', "\\cdot"),
        ('±', "\\pm"),
        ('∞', "\\infty"),
        ('∑', "\\sum"),
        ('∏', "\\prod"),
        ('∈', "\\in"),
        ('∂', "\\partial"),
        ('→', "\\to"),
        ('α', "\\alpha"),
        ('β', "\\beta"),
        ('γ', "\\gamma"),
        ('δ', "\\delta"),
        ('θ', "\\theta"),
        ('λ', "\\lambda"),
        ('μ', "\\mu"),
        ('σ', "\\sigma"),
        ('ω', "\\omega"),
    ];
    let chars: Vec<char> = text.chars().collect();
    let mut replaced = String::with_capacity(text.len() + 16);
    for (idx, &ch) in chars.iter().enumerate() {
        if let Some((_, macro_str)) = unicode_replacements.iter().find(|(u, _)| *u == ch) {
            replaced.push_str(macro_str);
            if chars.get(idx + 1).is_some_and(char::is_ascii_alphabetic) {
                replaced.push(' ');
            }
        } else {
            replaced.push(ch);
        }
    }

    let normalized = if replaced.contains("\\begin{") {
        replaced
            .lines()
            .map(str::trim_end)
            .collect::<Vec<_>>()
            .join("\n")
            .trim()
            .to_string()
    } else {
        replaced.split_whitespace().collect::<Vec<_>>().join(" ")
    };
    if normalized.is_empty() || !has_balanced_latex_braces(&normalized) {
        return String::new();
    }
    if strip_latex_text_spans(&normalized)
        .chars()
        .any(is_cjk_or_kana_hangul)
    {
        return String::new();
    }
    let eq_parts: Vec<&str> = normalized
        .split('=')
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect();
    if eq_parts.len() >= 4
        && normalized.len() >= 16
        && eq_parts.iter().collect::<HashSet<_>>().len() <= 2
    {
        return String::new();
    }

    if normalized.chars().count() <= MAX_LATEX_CHARS {
        return normalized;
    }
    let mut clipped = slice_chars(&normalized, MAX_LATEX_CHARS);
    let next_is_alpha = normalized
        .chars()
        .nth(MAX_LATEX_CHARS)
        .is_some_and(|c| c.is_ascii_alphabetic());
    if next_is_alpha || clipped.ends_with('\\') {
        while clipped.ends_with(|c: char| c.is_ascii_alphabetic()) {
            clipped.pop();
        }
        if clipped.ends_with('\\') {
            clipped.pop();
        }
    }
    clipped.trim_end().to_string()
}
