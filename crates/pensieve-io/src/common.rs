use crate::types::{
    ExportFormat, ImportFormat, ThinkingIoError, MAX_ABS_COORD, MAX_AI_REVIEW_CHARS,
    MAX_EDGE_ID_CHARS, MAX_EDGE_RELATION_CHARS, MAX_ICON_CHARS, MAX_IMPORT_NODES, MAX_LABEL_CHARS,
    MAX_LATEX_CHARS, MAX_NODE_ID_CHARS, MAX_NOTE_CHARS, MAX_TAG_CHARS, VALID_CARD_KINDS,
    VALID_DEV_STATUSES, VALID_ORIGINS, VALID_STAGES,
};
use chrono::{SecondsFormat, Utc};
use regex::Regex;
use serde_json::{json, Map, Value};
use std::collections::{HashMap, HashSet};
use std::sync::OnceLock;
use uuid::Uuid;

pub fn now_iso() -> String {
    Utc::now().to_rfc3339_opts(SecondsFormat::Secs, true)
}

pub fn slice_chars(text: &str, max_chars: usize) -> String {
    text.chars().take(max_chars).collect()
}

pub fn truncate_with_ellipsis(text: &str, limit: usize) -> String {
    let cleaned = text.trim();
    if limit == 0 {
        return String::new();
    }
    let count = cleaned.chars().count();
    if count <= limit {
        return cleaned.to_string();
    }
    let prefix: String = cleaned.chars().take(limit.saturating_sub(1)).collect();
    format!("{}…", prefix.trim_end())
}

pub fn strip_ext(filename: &str) -> String {
    let trimmed = filename.trim();
    if trimmed.is_empty() {
        return "导入思考画板".to_string();
    }
    let normalized = trimmed.replace('\\', "/");
    let name = normalized.rsplit('/').next().unwrap_or(trimmed);
    let base = if name.to_ascii_lowercase().ends_with(".pensieve-board.json") {
        &name[..name.len() - ".pensieve-board.json".len()]
    } else if let Some((stem, _)) = name.rsplit_once('.') {
        stem
    } else {
        name
    };
    let fallback = if base.is_empty() {
        "导入思考画板"
    } else {
        base
    };
    truncate_with_ellipsis(fallback, 120)
}

#[inline]
pub fn clamp_coord(val: f64) -> f64 {
    val.clamp(-MAX_ABS_COORD, MAX_ABS_COORD)
}

fn is_windows_reserved_device_name(name: &str) -> bool {
    let stem = name.split('.').next().unwrap_or(name).trim();
    matches!(
        stem.to_ascii_uppercase().as_str(),
        "CON"
            | "PRN"
            | "AUX"
            | "NUL"
            | "COM1"
            | "COM2"
            | "COM3"
            | "COM4"
            | "COM5"
            | "COM6"
            | "COM7"
            | "COM8"
            | "COM9"
            | "LPT1"
            | "LPT2"
            | "LPT3"
            | "LPT4"
            | "LPT5"
            | "LPT6"
            | "LPT7"
            | "LPT8"
            | "LPT9"
    )
}

pub fn sanitize_export_filename(title: &str, fmt: ExportFormat) -> String {
    let raw = if title.trim().is_empty() {
        "思考画板"
    } else {
        title.trim()
    };
    let mut replaced = String::with_capacity(raw.len());
    let mut prev_underscore = false;
    for ch in raw.chars() {
        let is_bad =
            matches!(ch, '\\' | '/' | ':' | '*' | '?' | '"' | '<' | '>' | '|') || ch.is_control();
        if is_bad {
            if !prev_underscore {
                replaced.push('_');
                prev_underscore = true;
            }
        } else {
            replaced.push(ch);
            prev_underscore = false;
        }
    }
    let collapsed = replaced.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut clean = collapsed.trim_matches([' ', '.']).to_string();
    if clean.is_empty() {
        clean = "pensieve-board".to_string();
    }
    if clean.chars().count() > 64 {
        clean = slice_chars(&clean, 64)
            .trim_end_matches([' ', '.'])
            .to_string();
        if clean.is_empty() {
            clean = "pensieve-board".to_string();
        }
    }
    if is_windows_reserved_device_name(&clean) {
        clean.insert(0, '_');
    }
    format!("{clean}{}", fmt.extension())
}

pub fn detect_import_format(
    filename: Option<&str>,
    content_text: Option<&str>,
) -> Result<ImportFormat, ThinkingIoError> {
    let lower = filename.unwrap_or("").trim().to_ascii_lowercase();
    if lower.ends_with(".pensieve-board.json") || lower.ends_with(".json") {
        return Ok(ImportFormat::Json);
    }
    if lower.ends_with(".xmind") {
        return Ok(ImportFormat::Xmind);
    }
    if lower.ends_with(".canvas") {
        return Ok(ImportFormat::Canvas);
    }
    if lower.ends_with(".opml") || lower.ends_with(".xml") {
        return Ok(ImportFormat::Opml);
    }
    if lower.ends_with(".md") || lower.ends_with(".markdown") || lower.ends_with(".txt") {
        return Ok(ImportFormat::Md);
    }

    let raw_sample = content_text.unwrap_or("");
    let sample = raw_sample
        .strip_prefix('\u{feff}')
        .unwrap_or(raw_sample)
        .trim_start();
    if sample.starts_with('{') || sample.starts_with('[') {
        if let Ok(Value::Object(parsed)) = serde_json::from_str::<Value>(sample) {
            if parsed.contains_key("nodes") && parsed.contains_key("edges") {
                if parsed.get("schema_version").is_some() || parsed.contains_key("graph") {
                    return Ok(ImportFormat::Json);
                }
                if let Some(Value::Array(raw_nodes)) = parsed.get("nodes") {
                    if let Some(Value::Object(first_node)) = raw_nodes.first() {
                        let edge_has_from_node = parsed
                            .get("edges")
                            .and_then(Value::as_array)
                            .and_then(|arr| arr.first())
                            .and_then(Value::as_object)
                            .is_some_and(|e| e.contains_key("fromNode"));
                        if edge_has_from_node
                            || (first_node.contains_key("text") && first_node.contains_key("x"))
                        {
                            return Ok(ImportFormat::Canvas);
                        }
                    }
                }
            }
        }
        return Ok(ImportFormat::Json);
    }
    let head: String = sample.chars().take(400).collect();
    if sample.starts_with("<?xml") || head.to_ascii_lowercase().contains("<opml") {
        return Ok(ImportFormat::Opml);
    }
    Ok(ImportFormat::Md)
}

pub fn kind_tag(kind: &str) -> &'static str {
    match kind {
        "issue" => "议题",
        "conclusion" => "结论",
        "formula" => "公式",
        "fact" => "事实",
        "action" => "行动",
        "option" => "方案",
        "pro" => "支撑",
        "con" => "顾虑",
        "ghost_question" => "盲点",
        "source" => "文献",
        _ => "事实",
    }
}

pub fn kind_emoji(kind: &str) -> &'static str {
    match kind {
        "issue" => "🎯",
        "conclusion" => "💡",
        "formula" => "∑",
        "fact" => "📌",
        "action" => "✅",
        "option" => "🔀",
        "pro" => "👍",
        "con" => "⚠️",
        "ghost_question" => "💭",
        "source" => "📚",
        _ => "",
    }
}

pub fn canvas_color_for_kind(kind: &str) -> &'static str {
    match kind {
        "issue" | "formula" | "source" => "5",
        "conclusion" | "pro" => "4",
        "action" => "6",
        "option" => "3",
        "con" => "1",
        "ghost_question" => "2",
        _ => "",
    }
}

pub fn dev_status_export_label(status: &str) -> Option<&'static str> {
    match status {
        "open" => Some("🔴 待排查"),
        "investigating" => Some("🟡 排查中"),
        "located" => Some("🔵 已定位"),
        "verified" => Some("✅ 已验证"),
        "pitfall" => Some("🕳️ 踩坑点"),
        _ => None,
    }
}

pub fn emoji_to_kind(emoji: &str) -> Option<&'static str> {
    match emoji {
        "🎯" => Some("issue"),
        "💡" => Some("conclusion"),
        "∑" => Some("formula"),
        "📌" => Some("fact"),
        "✅" | "☑" | "☑️" | "☐" => Some("action"),
        "🔀" => Some("option"),
        "👍" | "⚖️" | "⚖" => Some("pro"),
        "⚠️" | "⚠" => Some("con"),
        "💭" => Some("ghost_question"),
        "📚" => Some("source"),
        _ => None,
    }
}

pub fn tag_to_kind(tag_lower: &str) -> Option<&'static str> {
    match tag_lower {
        "issue" | "议题" | "问题" | "主题" => Some("issue"),
        "conclusion" | "结论" | "判断" | "主张" => Some("conclusion"),
        "formula" | "公式" | "数学公式" | "方程" => Some("formula"),
        "fact" | "事实" | "约束" | "背景" => Some("fact"),
        "action" | "行动" | "待办" | "todo" => Some("action"),
        "option" | "方案" | "备选" => Some("option"),
        "pro" | "支撑" | "利" | "优势" => Some("pro"),
        "con" | "顾虑" | "弊" | "风险" => Some("con"),
        "ghost_question" | "盲点" | "追问" | "待思考" => Some("ghost_question"),
        "source" | "文献" | "参考" => Some("source"),
        _ => None,
    }
}

pub fn is_cjk_char(ch: char) -> bool {
    let cp = ch as u32;
    (0x3040..=0x30FF).contains(&cp)
        || (0x3400..=0x9FFF).contains(&cp)
        || (0xF900..=0xFAFF).contains(&cp)
        || (0xAC00..=0xD7AF).contains(&cp)
}

pub fn has_cjk(s: &str) -> bool {
    s.chars().any(is_cjk_char)
}

pub fn is_combining_mark(ch: char) -> bool {
    let cp = ch as u32;
    (0x0300..=0x036F).contains(&cp)
        || (0x1AB0..=0x1AFF).contains(&cp)
        || (0x1DC0..=0x1DFF).contains(&cp)
        || (0x20D0..=0x20FF).contains(&cp)
        || (0xFE20..=0xFE2F).contains(&cp)
}

pub fn split_graphemes(text: &str) -> Vec<String> {
    let chars: Vec<char> = text.chars().collect();
    let n = chars.len();
    let mut clusters = Vec::new();
    let mut i = 0;
    while i < n {
        let start = i;
        let first_cp = chars[i] as u32;
        i += 1;
        if (0x1F1E6..=0x1F1FF).contains(&first_cp)
            && i < n
            && (0x1F1E6..=0x1F1FF).contains(&(chars[i] as u32))
        {
            i += 1;
        } else {
            while i < n {
                let cp = chars[i] as u32;
                if matches!(cp, 0xFE0E | 0xFE0F | 0x20E3)
                    || (0x1F3FB..=0x1F3FF).contains(&cp)
                    || (0xE0020..=0xE007F).contains(&cp)
                    || is_combining_mark(chars[i])
                {
                    i += 1;
                    continue;
                }
                if cp == 0x200D && i + 1 < n {
                    i += 2;
                    continue;
                }
                break;
            }
        }
        clusters.push(chars[start..i].iter().collect());
    }
    clusters
}

pub fn clean_io_icon(raw: Option<&str>) -> String {
    let Some(val) = raw else {
        return String::new();
    };
    let Some(token) = val.split_whitespace().next() else {
        return String::new();
    };
    if token.is_empty() {
        return String::new();
    }
    let chars: Vec<char> = token.chars().collect();
    let n = chars.len();
    let mut end = 1;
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
    let cluster_chars = &chars[..end];
    if cluster_chars.is_empty() || cluster_chars.len() > MAX_ICON_CHARS {
        return String::new();
    }
    if cluster_chars.iter().copied().any(is_cjk_char) {
        return String::new();
    }
    let has_keycap = cluster_chars.contains(&'\u{20e3}');
    if !has_keycap
        && cluster_chars
            .iter()
            .any(|&ch| (0x21..=0x7E).contains(&(ch as u32)))
    {
        return String::new();
    }
    if cluster_chars.iter().all(|c| c.is_control()) {
        return String::new();
    }
    cluster_chars.iter().collect()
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

fn is_empty_placeholder_tag(lower: &str) -> bool {
    matches!(
        lower,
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
    )
}

pub fn clean_io_tag(raw: Option<&str>) -> String {
    let Some(val) = raw else {
        return String::new();
    };
    let ws_collapsed = val.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut text = ws_collapsed.trim_matches(is_tag_wrap_char).to_string();
    if text.is_empty() {
        return String::new();
    }
    let lead_icon = clean_io_icon(Some(&text));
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
    let collapsed = filtered.split_whitespace().collect::<Vec<_>>().join(" ");
    let trimmed = collapsed.trim_matches([' ', '-', '/', '+', '&', '·']);
    let cleaned = slice_chars(trimmed, MAX_TAG_CHARS).trim().to_string();
    if cleaned.is_empty() || is_empty_placeholder_tag(&cleaned.to_lowercase()) {
        return String::new();
    }
    cleaned
}

pub fn resolve_node_tag(node: &Map<String, Value>) -> String {
    let custom = clean_io_tag(node.get("tag").and_then(Value::as_str));
    if !custom.is_empty() {
        return custom;
    }
    let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
    kind_tag(kind).to_string()
}

pub fn resolve_node_emoji(node: &Map<String, Value>) -> String {
    let custom = clean_io_icon(node.get("icon").and_then(Value::as_str));
    if !custom.is_empty() {
        return custom;
    }
    let kind = node.get("kind").and_then(Value::as_str).unwrap_or("fact");
    kind_emoji(kind).to_string()
}

pub fn clean_latex(raw: Option<&str>) -> String {
    let Some(val) = raw else {
        return String::new();
    };
    let mut text = val.replace("\r\n", "\n").replace('\r', "\n");
    text = text.trim().to_string();
    if text.is_empty() {
        return String::new();
    }
    for _ in 0..2 {
        if text.len() >= 4
            && ((text.starts_with("$$") && text.ends_with("$$"))
                || (text.starts_with("\\[") && text.ends_with("\\]")))
        {
            text = text[2..text.len() - 2].trim().to_string();
        } else if text.len() >= 2
            && text.starts_with('$')
            && text.ends_with('$')
            && !text.contains('\n')
        {
            text = text[1..text.len() - 1].trim().to_string();
        } else {
            break;
        }
    }
    slice_chars(&text, MAX_LATEX_CHARS)
}

fn ai_review_prefix_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^(?:💡\s*)?(?:AI\s*(?:评价|审视|点评)|评价)\s*[:：]\s*")
            .expect("valid regex")
    })
}

pub fn md_ai_review_quote_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)^(?:💡\s*)?(?:AI\s*(?:评价|审视|点评)|评价)\s*[:：]\s*(.+)$")
            .expect("valid regex")
    })
}

pub fn md_note_line_marker_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| Regex::new(r"(?i)\s*<!--\s*pensieve:note\s*-->\s*$").expect("valid regex"))
}

pub fn md_ai_review_line_marker_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"(?i)\s*<!--\s*pensieve:ai_review\s*-->\s*$").expect("valid regex")
    })
}

pub fn md_ref_edge_line_re() -> &'static Regex {
    static RE: OnceLock<Regex> = OnceLock::new();
    RE.get_or_init(|| {
        Regex::new(r"^[-*+]\s+(.+?)\s+—\(([^()\n]+)\)→\s+(.+)$").expect("valid regex")
    })
}

pub fn clean_ai_review_text(raw: Option<&str>) -> String {
    let mut text = raw.unwrap_or("").trim().to_string();
    if text.is_empty() {
        return String::new();
    }
    let re = ai_review_prefix_re();
    loop {
        let stripped = re.replace(&text, "").trim().to_string();
        if stripped == text {
            break;
        }
        text = stripped;
    }
    text
}

pub fn split_note_fields_for_export(node: &Map<String, Value>) -> (String, String, String) {
    let raw_note = node
        .get("note")
        .and_then(Value::as_str)
        .unwrap_or("")
        .replace("\r\n", "\n")
        .replace('\r', "\n")
        .trim()
        .to_string();
    let raw_latex = clean_latex(node.get("latex").and_then(Value::as_str));
    let ai_review_clean = clean_ai_review_text(node.get("ai_review").and_then(Value::as_str));
    (raw_note, raw_latex, ai_review_clean)
}

pub fn extract_note_latex_and_ai_review(
    raw_text: Option<&str>,
) -> (Option<String>, Option<String>, Option<String>) {
    static BLANK_SPLIT_RE: OnceLock<Regex> = OnceLock::new();
    static LATEX_BLOCK_RE: OnceLock<Regex> = OnceLock::new();
    static AI_BLOCK_RE: OnceLock<Regex> = OnceLock::new();
    static QUOTE_LEAD_RE: OnceLock<Regex> = OnceLock::new();

    let norm = raw_text
        .unwrap_or("")
        .replace("\r\n", "\n")
        .replace('\r', "\n");
    let norm = norm.trim();
    if norm.is_empty() {
        return (None, None, None);
    }

    let split_re = BLANK_SPLIT_RE.get_or_init(|| Regex::new(r"\n\s*\n").expect("valid regex"));
    let latex_re = LATEX_BLOCK_RE.get_or_init(|| {
        Regex::new(r"(?s)^(?:公式\s*[:：]\s*)?\$\$(.+?)\$\$$").expect("valid regex")
    });
    let ai_re = AI_BLOCK_RE.get_or_init(|| {
        Regex::new(r"(?is)^(?:>\s*)?(?:💡\s*)?(?:AI\s*(?:评价|审视|点评))\s*[:：]\s*(.+)$")
            .expect("valid regex")
    });
    let quote_re = QUOTE_LEAD_RE.get_or_init(|| Regex::new(r"^>\s?").expect("valid regex"));

    let mut note_parts = Vec::new();
    let mut extracted_latex: Option<String> = None;
    let mut extracted_ai_review: Option<String> = None;

    for raw_blk in split_re.split(norm) {
        let block = raw_blk.trim();
        if block.is_empty() {
            continue;
        }
        if extracted_latex.is_none() {
            if let Some(caps) = latex_re.captures(block) {
                let cleaned = clean_latex(caps.get(1).map(|m| m.as_str()));
                if !cleaned.is_empty() {
                    extracted_latex = Some(cleaned);
                    continue;
                }
            }
        }
        if extracted_ai_review.is_none() {
            if let Some(caps) = ai_re.captures(block) {
                if let Some(body) = caps.get(1) {
                    let unquoted: Vec<String> = body
                        .as_str()
                        .lines()
                        .enumerate()
                        .filter_map(|(idx, ln)| {
                            let s = if idx > 0 {
                                quote_re.replace(ln, "").trim().to_string()
                            } else {
                                ln.trim().to_string()
                            };
                            if s.is_empty() {
                                None
                            } else {
                                Some(s)
                            }
                        })
                        .collect();
                    let cleaned_rev = clean_ai_review_text(Some(&unquoted.join("\n")));
                    if !cleaned_rev.is_empty() {
                        extracted_ai_review = Some(cleaned_rev);
                        continue;
                    }
                }
            }
        }
        note_parts.push(block.to_string());
    }

    let note_joined = note_parts.join("\n\n");
    let note_out = if note_joined.trim().is_empty() {
        None
    } else {
        Some(note_joined)
    };
    (note_out, extracted_latex, extracted_ai_review)
}

pub fn strip_markdown_meta_comment(raw: &str) -> (String, Option<String>, Option<String>) {
    static META_RE: OnceLock<Regex> = OnceLock::new();
    static KV_RE: OnceLock<Regex> = OnceLock::new();

    let meta_re = META_RE.get_or_init(|| {
        Regex::new(r"(?i)\s*<!--\s*pensieve:([a-z0-9_=\s]+?)\s*-->\s*$").expect("valid regex")
    });
    let kv_re = KV_RE.get_or_init(|| Regex::new(r"(?i)([a-z_]+)=([a-z_]+)").expect("valid regex"));

    let Some(m) = meta_re.captures(raw) else {
        return (raw.to_string(), None, None);
    };
    let Some(full_match) = m.get(0) else {
        return (raw.to_string(), None, None);
    };
    let inner = m.get(1).map_or("", |g| g.as_str());
    let mut explicit_kind = None;
    let mut explicit_dev_status = None;
    let mut any_pair = false;
    for pair in kv_re.captures_iter(inner) {
        any_pair = true;
        let k = pair
            .get(1)
            .map_or("", |g| g.as_str())
            .trim()
            .to_ascii_lowercase();
        let v = pair
            .get(2)
            .map_or("", |g| g.as_str())
            .trim()
            .to_ascii_lowercase();
        if k == "kind" && VALID_CARD_KINDS.contains(&v.as_str()) {
            explicit_kind = Some(v);
        } else if k == "dev_status" && VALID_DEV_STATUSES.contains(&v.as_str()) {
            explicit_dev_status = Some(v);
        }
    }
    if !any_pair {
        return (raw.to_string(), None, None);
    }
    let cleaned = raw[..full_match.start()].trim_end().to_string();
    (cleaned, explicit_kind, explicit_dev_status)
}

pub fn apply_explicit_kind(
    parsed_kind: &str,
    custom_tag: Option<String>,
    custom_icon: Option<String>,
    explicit_kind: Option<&str>,
) -> (String, Option<String>, Option<String>) {
    let Some(ek) = explicit_kind else {
        return (parsed_kind.to_string(), custom_tag, custom_icon);
    };
    let next_tag = match custom_tag {
        Some(ref t) if t == kind_tag(ek) => None,
        other => other,
    };
    let next_icon = match custom_icon {
        Some(ref ic) if ic == kind_emoji(ek) => None,
        other => other,
    };
    (ek.to_string(), next_tag, next_icon)
}

pub fn has_pensieve_card_prefix(raw_heading_content: &str) -> bool {
    static CHECKBOX_RE: OnceLock<Regex> = OnceLock::new();
    static BRACKET_RE: OnceLock<Regex> = OnceLock::new();

    let (cleaned, explicit_kind, explicit_dev_status) =
        strip_markdown_meta_comment(raw_heading_content);
    if explicit_kind.is_some() || explicit_dev_status.is_some() {
        return true;
    }
    let mut text = cleaned.trim();
    if text.is_empty() {
        return false;
    }
    let cb_re = CHECKBOX_RE.get_or_init(|| Regex::new(r"^\[(?: |x|X)\]\s+(.*)$").expect("valid"));
    if let Some(caps) = cb_re.captures(text) {
        text = caps.get(1).map_or("", |m| m.as_str()).trim();
    }
    let lead_icon = clean_io_icon(Some(text));
    if !lead_icon.is_empty() && text.starts_with(&lead_icon) {
        let after = &text[lead_icon.len()..];
        if let Some(first_ch) = after.chars().next() {
            if first_ch.is_whitespace() || first_ch == '[' || first_ch == '【' {
                return true;
            }
        }
    }
    let br_re = BRACKET_RE.get_or_init(|| {
        Regex::new(r"^[\[【]\s*([^\]】\n]{1,16}?)\s*[\]】]\s*(.+)$").expect("valid")
    });
    if let Some(caps) = br_re.captures(text) {
        let inner = caps.get(1).map_or("", |m| m.as_str()).trim().to_lowercase();
        if tag_to_kind(&inner).is_some() {
            return true;
        }
    }
    false
}

pub fn parse_card_prefix_from_text(
    raw: &str,
    default_kind: &str,
) -> (String, String, Option<String>, Option<String>) {
    static CHECKBOX_RE: OnceLock<Regex> = OnceLock::new();
    static BOLD_HEAD_RE: OnceLock<Regex> = OnceLock::new();
    static BRACKET_RE: OnceLock<Regex> = OnceLock::new();
    static PRIO_BRACKET_RE: OnceLock<Regex> = OnceLock::new();

    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return (default_kind.to_string(), String::new(), None, None);
    }

    let mut kind = default_kind.to_string();
    let mut text = trimmed.to_string();
    let cb_re = CHECKBOX_RE.get_or_init(|| Regex::new(r"^\[(?: |x|X)\]\s+(.*)$").expect("valid"));
    let mut matched_checkbox = false;
    if let Some(caps) = cb_re.captures(&text) {
        kind = "action".to_string();
        matched_checkbox = true;
        text = caps.get(1).map_or("", |m| m.as_str()).trim().to_string();
    }

    let bold_re =
        BOLD_HEAD_RE.get_or_init(|| Regex::new(r"^\*\*([^*\n]{1,32})\*\*\s+(.+)$").expect("valid"));
    if let Some(caps) = bold_re.captures(&text) {
        let g1 = caps.get(1).map_or("", |m| m.as_str()).trim();
        let g2 = caps.get(2).map_or("", |m| m.as_str()).trim();
        text = format!("{g1} {g2}");
    }

    let mut parsed_icon: Option<String> = None;
    let lead_icon = clean_io_icon(Some(&text));
    if !lead_icon.is_empty() && text.starts_with(&lead_icon) {
        let after = &text[lead_icon.len()..];
        if let Some(first_ch) = after.chars().next() {
            if first_ch.is_whitespace() || first_ch == '[' || first_ch == '【' {
                if let Some(mapped) = emoji_to_kind(&lead_icon) {
                    if kind == default_kind && !matched_checkbox {
                        kind = mapped.to_string();
                    }
                }
                parsed_icon = Some(lead_icon.clone());
                text = after.trim().to_string();
            }
        }
    }

    let mut parsed_tag: Option<String> = None;
    let br_re = BRACKET_RE.get_or_init(|| {
        Regex::new(r"^[\[【]\s*([^\]】\n]{1,16}?)\s*[\]】]\s*(.+)$").expect("valid")
    });
    let prio_re = PRIO_BRACKET_RE
        .get_or_init(|| Regex::new(r"^(?:[A-Za-z]{1,4}\d+(?:[.\-_/:].*)?|\d+.*)$").expect("valid"));
    if let Some(caps) = br_re.captures(&text) {
        let raw_bracket = caps.get(1).map_or("", |m| m.as_str()).trim();
        let rest_label = caps.get(2).map_or("", |m| m.as_str()).trim();
        let lower_key = raw_bracket.to_lowercase();
        if let Some(mapped_kind) = tag_to_kind(&lower_key) {
            kind = mapped_kind.to_string();
            if !rest_label.is_empty() {
                text = rest_label.to_string();
            }
        } else if !raw_bracket.contains(',')
            && !raw_bracket.contains(';')
            && !raw_bracket.contains('=')
            && raw_bracket.chars().any(char::is_alphabetic)
            && !prio_re.is_match(raw_bracket)
        {
            let cleaned_tag = clean_io_tag(Some(raw_bracket));
            if !cleaned_tag.is_empty()
                && (parsed_icon.is_some()
                    || (cleaned_tag.chars().count() >= 2 && has_cjk(raw_bracket)))
            {
                parsed_tag = Some(cleaned_tag);
                if !rest_label.is_empty() {
                    text = rest_label.to_string();
                }
            }
        }
    }

    if let Some(ref t) = parsed_tag {
        if t == kind_tag(&kind) {
            parsed_tag = None;
        }
    }
    if let Some(ref ic) = parsed_icon {
        if ic == kind_emoji(&kind) {
            parsed_icon = None;
        }
    }
    let final_label = if text.is_empty() {
        trimmed.to_string()
    } else {
        text
    };
    (kind, final_label, parsed_tag, parsed_icon)
}

#[allow(clippy::too_many_arguments)]
pub fn make_node(
    node_id: &str,
    kind: &str,
    label: &str,
    parent_id: Option<&str>,
    tag: Option<&str>,
    icon: Option<&str>,
    note: Option<&str>,
    ai_review: Option<&str>,
    latex: Option<&str>,
    pinned: bool,
    x: Option<f64>,
    y: Option<f64>,
    origin: &str,
    stage: &str,
    dev_status: Option<&str>,
) -> Map<String, Value> {
    let mut node = Map::new();
    node.insert(
        "id".to_string(),
        Value::String(slice_chars(node_id, MAX_NODE_ID_CHARS)),
    );
    let safe_kind = if VALID_CARD_KINDS.contains(&kind) {
        kind
    } else {
        "fact"
    };
    node.insert("kind".to_string(), Value::String(safe_kind.to_string()));
    let lbl = if label.trim().is_empty() {
        "未命名节点"
    } else {
        label
    };
    node.insert(
        "label".to_string(),
        Value::String(truncate_with_ellipsis(lbl, MAX_LABEL_CHARS)),
    );
    match parent_id {
        Some(pid) if !pid.is_empty() => {
            node.insert(
                "parent_id".to_string(),
                Value::String(slice_chars(pid, MAX_NODE_ID_CHARS)),
            );
        }
        _ => {
            node.insert("parent_id".to_string(), Value::Null);
        }
    }
    let safe_origin = if VALID_ORIGINS.contains(&origin) {
        origin
    } else {
        "node_input"
    };
    let safe_stage = if VALID_STAGES.contains(&stage) {
        stage
    } else {
        "committed"
    };
    node.insert("origin".to_string(), Value::String(safe_origin.to_string()));
    node.insert("stage".to_string(), Value::String(safe_stage.to_string()));

    if let Some(ds) = dev_status {
        let ds_clean = ds.trim();
        if VALID_DEV_STATUSES.contains(&ds_clean) {
            node.insert(
                "dev_status".to_string(),
                Value::String(ds_clean.to_string()),
            );
        }
    }
    let cleaned_tag = clean_io_tag(tag);
    if !cleaned_tag.is_empty() {
        node.insert("tag".to_string(), Value::String(cleaned_tag));
    }
    let cleaned_icon = clean_io_icon(icon);
    if !cleaned_icon.is_empty() {
        node.insert("icon".to_string(), Value::String(cleaned_icon));
    }
    if let Some(n) = note {
        let nt = n.trim();
        if !nt.is_empty() {
            node.insert(
                "note".to_string(),
                Value::String(slice_chars(nt, MAX_NOTE_CHARS)),
            );
        }
    }
    if let Some(ar) = ai_review {
        let art = ar.trim();
        if !art.is_empty() {
            node.insert(
                "ai_review".to_string(),
                Value::String(slice_chars(art, MAX_AI_REVIEW_CHARS)),
            );
        }
    }
    let cleaned_ltx = clean_latex(latex);
    if !cleaned_ltx.is_empty() {
        node.insert("latex".to_string(), Value::String(cleaned_ltx));
    }
    if pinned {
        node.insert("pinned".to_string(), Value::Bool(true));
    }
    if let (Some(xv), Some(yv)) = (x, y) {
        if xv.is_finite() && yv.is_finite() {
            let cx = clamp_coord(xv);
            let cy = clamp_coord(yv);
            let rx = (cx * 100.0).round() / 100.0;
            let ry = (cy * 100.0).round() / 100.0;
            node.insert("x".to_string(), json!(rx));
            node.insert("y".to_string(), json!(ry));
        }
    }
    node
}

pub fn make_edge(
    from_id: &str,
    to_id: &str,
    relation: &str,
    edge_kind: &str,
    edge_id: Option<&str>,
) -> Map<String, Value> {
    let generated_id;
    let eid = match edge_id {
        Some(id) if !id.is_empty() => id,
        _ => {
            let short = &Uuid::new_v4().simple().to_string()[..4];
            generated_id = format!("e_{from_id}_{to_id}_{short}");
            &generated_id
        }
    };
    let rel = if relation.is_empty() {
        "衍生"
    } else {
        relation
    };
    let ek = if edge_kind == "reference_link" {
        "reference_link"
    } else {
        "tree"
    };
    let mut m = Map::new();
    m.insert(
        "id".to_string(),
        Value::String(slice_chars(eid, MAX_EDGE_ID_CHARS)),
    );
    m.insert(
        "from".to_string(),
        Value::String(slice_chars(from_id, MAX_NODE_ID_CHARS)),
    );
    m.insert(
        "to".to_string(),
        Value::String(slice_chars(to_id, MAX_NODE_ID_CHARS)),
    );
    m.insert(
        "relation".to_string(),
        Value::String(slice_chars(rel, MAX_EDGE_RELATION_CHARS)),
    );
    m.insert("edge_kind".to_string(), Value::String(ek.to_string()));
    m
}

pub fn dedupe_node_id(
    raw_id: Option<&str>,
    seen: &mut HashSet<String>,
    fallback_prefix: &str,
) -> String {
    let sanitized: String = raw_id
        .unwrap_or("")
        .trim()
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '_' || c == '-' {
                c
            } else {
                '_'
            }
        })
        .take(56)
        .collect();
    let candidate = if sanitized.is_empty() {
        format!("{fallback_prefix}_{}", seen.len() + 1)
    } else {
        sanitized
    };
    if seen.insert(candidate.clone()) {
        return candidate;
    }
    let mut idx = 2usize;
    loop {
        let unique = slice_chars(&format!("{candidate}_{idx}"), MAX_NODE_ID_CHARS);
        if seen.insert(unique.clone()) {
            return unique;
        }
        idx += 1;
    }
}

/// Breaks all self-loops (`A -> A`) and multi-node `parent_id` cycles (`A -> B -> C -> A`)
/// in `O(N)` time without detaching non-cycle descendant tails (`D -> A -> B -> C -> A`).
/// When `clear_dangling_parents` is `true`, any `parent_id` not present in `nodes` is also cleared.
pub fn break_parent_cycles(nodes: &mut [Map<String, Value>], clear_dangling_parents: bool) {
    let mut idx_by_id: HashMap<String, usize> = HashMap::with_capacity(nodes.len());
    for (idx, node) in nodes.iter().enumerate() {
        if let Some(nid) = node
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        {
            idx_by_id.entry(nid.to_string()).or_insert(idx);
        }
    }

    for node in nodes.iter_mut() {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        let clear = match node.get("parent_id").and_then(Value::as_str) {
            None | Some("") => true,
            Some(pid) if pid == nid => true,
            Some(pid) if clear_dangling_parents && !idx_by_id.contains_key(pid) => true,
            Some(_) => false,
        };
        if clear {
            node.insert("parent_id".to_string(), Value::Null);
        }
    }

    // 0 = unvisited, 1 = visiting on current path, 2 = verified acyclic
    let mut state = vec![0u8; nodes.len()];
    let mut path: Vec<usize> = Vec::new();

    for start_idx in 0..nodes.len() {
        if state[start_idx] == 2 {
            continue;
        }
        path.clear();
        let mut cur = start_idx;
        loop {
            state[cur] = 1;
            path.push(cur);
            let pid_opt = nodes[cur]
                .get("parent_id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty());
            let Some(pid) = pid_opt else {
                break;
            };
            let Some(&p_idx) = idx_by_id.get(pid) else {
                break;
            };
            if state[p_idx] == 2 {
                break;
            }
            if state[p_idx] == 1 {
                let cycle_pos = path.iter().position(|&u| u == p_idx).unwrap_or(0);
                let break_idx = path[cycle_pos..].iter().copied().min().unwrap_or(cur);
                nodes[break_idx].insert("parent_id".to_string(), Value::Null);
                break;
            }
            cur = p_idx;
        }
        for &u in &path {
            state[u] = 2;
        }
    }
}

pub fn enforce_single_tree_parent(
    mut nodes: Vec<Map<String, Value>>,
    edges: Vec<Map<String, Value>>,
) -> Value {
    if nodes.len() > MAX_IMPORT_NODES {
        nodes.truncate(MAX_IMPORT_NODES);
    }
    break_parent_cycles(&mut nodes, true);

    let valid_ids: HashSet<String> = nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str).map(str::to_string))
        .collect();

    let mut parent_pairs: Vec<(String, String)> = Vec::new();
    let mut parent_pair_set: HashSet<(String, String)> = HashSet::new();
    for node in &nodes {
        if let (Some(nid), Some(pid)) = (
            node.get("id").and_then(Value::as_str),
            node.get("parent_id").and_then(Value::as_str),
        ) {
            let pair = (pid.to_string(), nid.to_string());
            if parent_pair_set.insert(pair.clone()) {
                parent_pairs.push(pair);
            }
        }
    }

    let mut seen_edge_pairs: HashSet<(String, String, String)> = HashSet::new();
    let mut clean_edges: Vec<Value> = Vec::new();
    for edge in edges {
        let src = edge.get("from").and_then(Value::as_str).unwrap_or("");
        let dst = edge.get("to").and_then(Value::as_str).unwrap_or("");
        if src.is_empty()
            || dst.is_empty()
            || src == dst
            || !valid_ids.contains(src)
            || !valid_ids.contains(dst)
        {
            continue;
        }
        let mut ek = edge
            .get("edge_kind")
            .and_then(Value::as_str)
            .unwrap_or("tree");
        if ek == "tree" && !parent_pair_set.contains(&(src.to_string(), dst.to_string())) {
            ek = "reference_link";
        }
        let key = (src.to_string(), dst.to_string(), ek.to_string());
        if !seen_edge_pairs.insert(key) {
            continue;
        }
        let default_rel = if ek == "reference_link" {
            "关联引用"
        } else {
            "展开"
        };
        let rel = edge
            .get("relation")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
            .unwrap_or(default_rel);
        let eid = edge
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty());
        clean_edges.push(Value::Object(make_edge(src, dst, rel, ek, eid)));
    }

    for (src, dst) in parent_pairs {
        let key = (src.clone(), dst.clone(), "tree".to_string());
        if seen_edge_pairs.insert(key) {
            clean_edges.push(Value::Object(make_edge(&src, &dst, "展开", "tree", None)));
        }
    }

    let node_values: Vec<Value> = nodes.into_iter().map(Value::Object).collect();
    json!({
        "nodes": node_values,
        "edges": clean_edges,
    })
}

pub fn is_non_tree_report(text: &str) -> bool {
    static BULLET_RE: OnceLock<Regex> = OnceLock::new();
    static HEADING_RE: OnceLock<Regex> = OnceLock::new();

    let lines: Vec<&str> = text.lines().filter(|l| !l.trim().is_empty()).collect();
    if lines.len() < 12 {
        return false;
    }
    let bullet_re = BULLET_RE.get_or_init(|| Regex::new(r"^\s*(?:[-*+]|\d+\.)\s+").expect("valid"));
    let heading_re = HEADING_RE.get_or_init(|| Regex::new(r"^(#{1,6})\s+").expect("valid"));

    let table_lines = lines
        .iter()
        .filter(|l| l.trim_start().starts_with('|'))
        .count();
    let code_fences = lines
        .iter()
        .filter(|l| l.trim_start().starts_with("```"))
        .count();
    let bullet_lines = lines.iter().filter(|l| bullet_re.is_match(l)).count();
    let mut heading_depths = HashSet::new();
    for line in &lines {
        if let Some(caps) = heading_re.captures(line) {
            if let Some(h) = caps.get(1) {
                heading_depths.insert(h.as_str().len());
            }
        }
    }
    if (table_lines >= 4 || code_fences >= 2)
        && (bullet_lines as f64) < (lines.len() as f64) * 0.35
        && heading_depths.len() <= 2
    {
        return true;
    }
    if text.chars().count() > 1200 && heading_depths.is_empty() && bullet_lines < 3 {
        return true;
    }
    false
}

pub type JsonObjectList = Vec<Map<String, Value>>;

pub fn filter_graph_for_export(
    graph: &Value,
    include_candidates: bool,
) -> (JsonObjectList, JsonObjectList, JsonObjectList) {
    let raw_nodes = graph
        .get("nodes")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();
    let raw_edges = graph
        .get("edges")
        .and_then(Value::as_array)
        .cloned()
        .unwrap_or_default();

    let mut nodes = Vec::new();
    let mut allowed_ids = HashSet::new();
    for item in raw_nodes {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let Some(nid) = obj.get("id").and_then(Value::as_str) else {
            continue;
        };
        if nid.is_empty() {
            continue;
        }
        if !include_candidates {
            let is_cand = obj.get("stage").and_then(Value::as_str) == Some("candidate");
            let is_ghost = obj.get("kind").and_then(Value::as_str) == Some("ghost_question");
            if is_cand || is_ghost {
                continue;
            }
        }
        if !allowed_ids.insert(nid.to_string()) {
            continue;
        }
        let mut clean_node = obj.clone();
        for coord_key in ["x", "y"] {
            if clean_node.contains_key(coord_key) {
                match clean_node
                    .get(coord_key)
                    .and_then(Value::as_f64)
                    .filter(|n| n.is_finite())
                {
                    Some(v) => {
                        clean_node.insert(coord_key.to_string(), json!(clamp_coord(v)));
                    }
                    None => {
                        clean_node.remove(coord_key);
                    }
                }
            }
        }
        nodes.push(clean_node);
    }
    break_parent_cycles(&mut nodes, true);

    let mut tree_edges = Vec::new();
    let mut ref_edges = Vec::new();
    for item in raw_edges {
        let Some(obj) = item.as_object() else {
            continue;
        };
        let src = obj.get("from").and_then(Value::as_str).unwrap_or("");
        let dst = obj.get("to").and_then(Value::as_str).unwrap_or("");
        if !allowed_ids.contains(src) || !allowed_ids.contains(dst) {
            continue;
        }
        if obj.get("edge_kind").and_then(Value::as_str) == Some("reference_link") {
            ref_edges.push(obj.clone());
        } else {
            tree_edges.push(obj.clone());
        }
    }
    (nodes, tree_edges, ref_edges)
}

pub fn build_children_index(
    nodes: &[Map<String, Value>],
) -> (Vec<usize>, HashMap<String, Vec<usize>>) {
    let node_ids: HashSet<&str> = nodes
        .iter()
        .filter_map(|n| n.get("id").and_then(Value::as_str))
        .collect();
    let mut roots = Vec::new();
    let mut children_by_parent: HashMap<String, Vec<usize>> = HashMap::new();
    for (idx, node) in nodes.iter().enumerate() {
        let nid = node.get("id").and_then(Value::as_str).unwrap_or("");
        let pid = node.get("parent_id").and_then(Value::as_str).unwrap_or("");
        if !pid.is_empty() && node_ids.contains(pid) && pid != nid {
            children_by_parent
                .entry(pid.to_string())
                .or_default()
                .push(idx);
        } else {
            roots.push(idx);
        }
    }

    // Ensure every cyclic component still gets a deterministic entry root even if caller
    // invoked `build_children_index` directly without calling `break_parent_cycles` first.
    let mut reachable = vec![false; nodes.len()];
    let mut stack: Vec<usize> = roots.clone();
    while let Some(curr) = stack.pop() {
        if reachable[curr] {
            continue;
        }
        reachable[curr] = true;
        let nid = nodes[curr].get("id").and_then(Value::as_str).unwrap_or("");
        if let Some(kids) = children_by_parent.get(nid) {
            for &cidx in kids {
                if !reachable[cidx] {
                    stack.push(cidx);
                }
            }
        }
    }
    for idx in 0..nodes.len() {
        if !reachable[idx] {
            roots.push(idx);
            stack.push(idx);
            while let Some(curr) = stack.pop() {
                if reachable[curr] {
                    continue;
                }
                reachable[curr] = true;
                let nid = nodes[curr].get("id").and_then(Value::as_str).unwrap_or("");
                if let Some(kids) = children_by_parent.get(nid) {
                    for &cidx in kids {
                        if !reachable[cidx] {
                            stack.push(cidx);
                        }
                    }
                }
            }
        }
    }

    (roots, children_by_parent)
}

#[inline]
pub const fn is_illegal_xml10_char(ch: char) -> bool {
    matches!(
        ch as u32,
        0x00..=0x08 | 0x0B | 0x0C | 0x0E..=0x1F | 0xFFFE | 0xFFFF
    )
}

pub fn escape_xml(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for ch in raw.chars() {
        if is_illegal_xml10_char(ch) {
            continue;
        }
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&apos;"),
            _ => out.push(ch),
        }
    }
    out
}

pub fn escape_xml_attr(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    for ch in raw.chars() {
        if is_illegal_xml10_char(ch) {
            continue;
        }
        match ch {
            '&' => out.push_str("&amp;"),
            '<' => out.push_str("&lt;"),
            '>' => out.push_str("&gt;"),
            '"' => out.push_str("&quot;"),
            '\'' => out.push_str("&apos;"),
            '\n' => out.push_str("&#10;"),
            '\r' => out.push_str("&#13;"),
            '\t' => out.push_str("&#9;"),
            _ => out.push(ch),
        }
    }
    out
}
