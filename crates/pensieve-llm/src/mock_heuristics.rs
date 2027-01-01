//! Pure lexical segmentation, IBIS card classification, and deterministic ID helpers for [`MockThinkingEngine`].

use std::collections::BTreeMap;
use std::sync::OnceLock;

use pensieve_domain::{content_hash_32, CardKind};
use regex::Regex;

use crate::dialect::select_reasoning_profile;
use crate::gate_questions::ChoicePrediction;
use crate::mock_engine::{DivergeMode, MockGateDecision};

pub(crate) const GHOST_TEMPLATES: [(&str, &str); 2] = [
    (
        "待思考：这个方向最容易忽略的边界条件或验证指标是什么？",
        "关于这个方向的边界条件和验证标准，我打算先核对：",
    ),
    (
        "待思考：如果前提发生变化，最小代价的回退或替代方案是什么？",
        "如果关键前提出现变化，我准备这样最小代价切换：",
    ),
];

pub(crate) fn clean_ghost_topic(raw: &str) -> &str {
    let trimmed = raw.trim();
    for prefix in ["待思考：", "待思考:", "追问：", "追问:", "盲点：", "盲点:"] {
        if let Some(rest) = trimmed.strip_prefix(prefix) {
            return rest.trim();
        }
    }
    trimmed
}

pub(crate) fn trim_ghost_skeleton(raw: &str) -> &str {
    raw.trim().trim_end_matches(['_', '＿', ' '])
}

pub(crate) fn short_hash6(seed: &str) -> String {
    let full = content_hash_32(seed);
    full[..6].to_owned()
}

pub(crate) fn truncate_chars(text: &str, max_chars: usize) -> String {
    let raw: String = text.chars().take(max_chars).collect();
    if text.chars().count() <= max_chars {
        return raw;
    }
    // Never cut inside a trailing LaTeX macro (`\opera`, `\sqrt{`) or unmatched `$` delimiter.
    let mut trimmed = raw.as_str();
    if let Some(bs_idx) = trimmed.rfind('\\') {
        let tail = &trimmed[bs_idx + 1..];
        let looks_like_cut_macro = tail.is_empty()
            || tail
                .chars()
                .all(|c| c.is_ascii_alphabetic() || matches!(c, '{' | '}' | '_' | '^'));
        if looks_like_cut_macro {
            trimmed = trimmed[..bs_idx].trim_end();
        }
    }
    trimmed = trimmed.trim_end_matches(['$', '\\', '{', '_']).trim_end();
    if trimmed.is_empty() {
        raw
    } else {
        trimmed.to_owned()
    }
}

pub(crate) fn contains_any(haystack: &str, needles: &[&str]) -> bool {
    needles.iter().any(|k| haystack.contains(k))
}

const DAILY_NOTE_TECH_OR_DECISION_CUES: [&str; 42] = [
    "方案",
    "架构",
    "选型",
    "对比",
    "权衡",
    "延迟",
    "并发",
    "吞吐",
    "数据库",
    "SQLite",
    "Postgres",
    "Redis",
    "Kafka",
    "SGLang",
    "GPU",
    "VRAM",
    "显存",
    "推导",
    "公式",
    "定理",
    "复杂度",
    "梯度",
    "方差",
    "OOM",
    "报错",
    "故障",
    "崩溃",
    "根因",
    "排查",
    "部署",
    "接口",
    "API",
    "上线",
    "灰度",
    "回归",
    "测试",
    "缓存",
    "索引",
    "集群",
    "副本",
    "服务",
    "算法",
];

const DAILY_NOTE_LIFE_CUES: [&str; 36] = [
    "散步", "秋风", "晚风", "微风", "春风", "阳光", "晒太阳", "公园", "湖边", "河岸", "河边",
    "海边", "放空", "泡茶", "喝茶", "咖啡", "睡觉", "午睡", "天气", "云层", "夕阳", "日落",
    "肩颈", "舒服", "放松", "惬意", "心情", "发呆", "听歌", "做饭", "吃饭", "散心", "慢跑",
    "猫咪", "小狗", "凉爽",
];

/// Returns `true` when `para_text` is a pure life/mood reflection with no technical,
/// mathematical, or decision-tradeoff cues, so it stays a gentle `fact` (`日常随笔`) card.
pub(crate) fn is_daily_note_paragraph(para_text: &str) -> bool {
    let trimmed = para_text.trim();
    if trimmed.is_empty() {
        return false;
    }
    if extract_mock_latex(trimmed).is_some() {
        return false;
    }
    if contains_any(trimmed, &DAILY_NOTE_TECH_OR_DECISION_CUES) {
        return false;
    }
    let life_hits = DAILY_NOTE_LIFE_CUES
        .iter()
        .filter(|&&kw| trimmed.contains(kw))
        .count();
    life_hits >= 2
        || (life_hits >= 1
            && contains_any(trimmed, &["今天", "傍晚", "晚上", "下午", "上午", "周末", "刚才"]))
}

fn clean_extracted_latex(raw: &str) -> String {
    let mut s = raw.trim().to_owned();
    for (open, close) in [("$$", "$$"), ("\\[", "\\]"), ("\\(", "\\)"), ("$", "$")] {
        if s.starts_with(open) && s.ends_with(close) && s.len() > open.len() + close.len() {
            s = s[open.len()..s.len() - close.len()].trim().to_owned();
        }
    }
    s = s
        .replace('·', "\\cdot ")
        .replace('×', "\\times ")
        .replace('≈', "\\approx ")
        .replace('≤', "\\le ")
        .replace('≥', "\\ge ");
    if s.contains('√') {
        static SQRT_PAREN_RE: OnceLock<Regex> = OnceLock::new();
        static SQRT_ATOM_RE: OnceLock<Regex> = OnceLock::new();
        let re_p = SQRT_PAREN_RE.get_or_init(|| Regex::new(r"√\(([^)]+)\)").expect("regex"));
        let re_a = SQRT_ATOM_RE.get_or_init(|| Regex::new(r"√([A-Za-z0-9_]+)").expect("regex"));
        s = re_p.replace_all(&s, r"\sqrt{$1}").into_owned();
        s = re_a.replace_all(&s, r"\sqrt{$1}").into_owned();
    }
    s.trim().to_owned()
}

/// Extracts an explicit `$$...$$` / `$...$` / `\[...\]` / `\(...\)` LaTeX expression, raw LaTeX
/// command formula, or simple mathematical equation (`E = mc^2`, `T_{p99} <= ...`) for mock `formula` cards.
pub(crate) fn extract_mock_latex(sentence: &str) -> Option<String> {
    static EXPLICIT_MATH_RE: OnceLock<Regex> = OnceLock::new();
    static SIMPLE_EQ_RE: OnceLock<Regex> = OnceLock::new();
    static RAW_LATEX_RE: OnceLock<Regex> = OnceLock::new();

    let raw = sentence.trim();
    if raw.is_empty() {
        return None;
    }

    let explicit_re = EXPLICIT_MATH_RE.get_or_init(|| {
        Regex::new(r"(?s)\$\$([^$]+?)\$\$|\\\[(.+?)\\\]|\\\((.+?)\\\)|\$([^$\n]{2,240})\$")
            .expect("static math regex")
    });
    if let Some(caps) = explicit_re.captures(raw) {
        let inner = caps
            .get(1)
            .or_else(|| caps.get(2))
            .or_else(|| caps.get(3))
            .or_else(|| caps.get(4))
            .map(|m| m.as_str())
            .unwrap_or("");
        let cleaned = clean_extracted_latex(inner);
        if !cleaned.is_empty() {
            return Some(cleaned);
        }
    }

    const LATEX_MACROS: [&str; 16] = [
        "\\frac",
        "\\sqrt",
        "\\sum",
        "\\int",
        "\\prod",
        "\\partial",
        "\\operatorname",
        "\\alpha",
        "\\beta",
        "\\sigma",
        "\\lambda",
        "\\nabla",
        "\\le",
        "\\ge",
        "\\mathcal",
        "\\mathbb",
    ];
    if raw.contains('\\') && contains_any(raw, &LATEX_MACROS) {
        let raw_latex_re = RAW_LATEX_RE.get_or_init(|| {
            Regex::new(
                r"(?:[A-Za-z0-9_^{}()\\]+(?:\s*(?:=|≈|≤|≥|<|>|\+|-|\*|/|\\le|\\ge|\\cdot|\\times)\s*[A-Za-z0-9_^{}()\\.,\s+\-*/|]+)*|\\[A-Za-z]+[A-Za-z0-9_^{}()\\.,\s+\-*/|=<>]*)",
            )
            .expect("static raw latex regex")
        });
        let best = raw_latex_re
            .find_iter(raw)
            .map(|m| m.as_str().trim())
            .filter(|s| s.contains('\\') && s.len() >= 4)
            .max_by_key(|s| s.len());
        let cleaned = clean_extracted_latex(best.unwrap_or(raw));
        if !cleaned.is_empty() {
            return Some(cleaned);
        }
    }

    let eq_re = SIMPLE_EQ_RE.get_or_init(|| {
        Regex::new(r"([A-Za-z][A-Za-z0-9_^{}()\\]{0,28}\s*(?:=|≈|≤|≥|<=|>=)\s*[A-Za-z0-9_^{}()\\+\-*/·×÷√∑∏∂\s.]{1,64})")
            .expect("static eq regex")
    });
    if let Some(caps) = eq_re.captures(raw) {
        let candidate = caps.get(1).map(|m| m.as_str().trim()).unwrap_or("");
        // Avoid matching plain config assignments like `synchronous=NORMAL` unless math operators/exponents exist
        let has_math_shape = candidate.contains('^')
            || candidate.contains('_')
            || candidate.contains('\\')
            || candidate.contains('/')
            || candidate.contains('+')
            || candidate.contains('-')
            || candidate.contains('*')
            || candidate.contains('≈')
            || candidate.contains('≤')
            || candidate.contains('≥')
            || candidate.contains("<=")
            || candidate.contains(">=")
            || candidate.contains('√')
            || candidate.contains(" = ");
        if has_math_shape {
            let cleaned = clean_extracted_latex(candidate);
            if !cleaned.is_empty() {
                return Some(cleaned);
            }
        }
    }

    None
}

/// Derives a clean, readable prose label for a `CardKind::Formula` card without exposing raw `$$`
/// delimiters or half-sliced LaTeX macros.
pub(crate) fn derive_formula_label(sentence: &str, latex: &str) -> String {
    static STRIP_MATH_RE: OnceLock<Regex> = OnceLock::new();
    let strip_re = STRIP_MATH_RE.get_or_init(|| {
        Regex::new(r"(?s)\$\$[^$]+?\$\$|\\\[.+?\\\]|\\\(.+?\\\)|\$[^$\n]{1,240}\$").expect("regex")
    });
    let mut prose = strip_re.replace_all(sentence, " ").into_owned();
    if prose.contains('\\') {
        static STRIP_RAW_LATEX_RE: OnceLock<Regex> = OnceLock::new();
        let raw_re = STRIP_RAW_LATEX_RE
            .get_or_init(|| Regex::new(r"\\[A-Za-z]+(?:\{[^{}]*\}|\([^()]*\))*").expect("regex"));
        prose = raw_re.replace_all(&prose, " ").into_owned();
    }
    let collapsed = prose.split_whitespace().collect::<Vec<_>>().join(" ");
    let trimmed = collapsed
        .trim_matches(|c: char| {
            c.is_whitespace()
                || matches!(
                    c,
                    '：' | ':' | '，' | ',' | '。' | ';' | '；' | '$' | '\\' | '(' | ')' | '='
                )
        })
        .trim_end_matches(&['为', '则', '有'][..])
        .trim_end_matches("如下")
        .trim_end_matches("满足")
        .trim();
    let has_cjk_or_words = trimmed
        .chars()
        .filter(|c| !c.is_whitespace() && !matches!(c, '_' | '^' | '{' | '}' | '=' | '<' | '>'))
        .count()
        >= 4;
    if has_cjk_or_words && !trimmed.contains('\\') && !trimmed.contains("$$") {
        return truncate_chars(trimmed, 48);
    }
    let compact_plain: String = latex
        .chars()
        .filter(|c| !matches!(c, '\\' | '{' | '}'))
        .take(28)
        .collect();
    if !latex.contains('\\') && !compact_plain.trim().is_empty() {
        return format!("核心公式：{}", compact_plain.trim());
    }
    "核心公式推导".to_owned()
}

pub(crate) fn classify_sentence(sentence: &str, is_first: bool) -> CardKind {
    if contains_any(
        sentence,
        &[
            "我的判断是",
            "我认为",
            "我的结论是",
            "结论是",
            "我的建议是",
            "建议是",
            "我的看法是",
        ],
    ) {
        return CardKind::Conclusion;
    }
    if extract_mock_latex(sentence).is_some() {
        return CardKind::Formula;
    }
    if is_first {
        return CardKind::Issue;
    }
    if contains_any(
        sentence,
        &[
            "方案", "路径", "或者", "备选", "对比", "选择", "采用", "option",
        ],
    ) {
        return CardKind::Option;
    }
    if contains_any(
        sentence,
        &[
            "打算", "计划", "准备", "晚上", "明天", "跑通", "学习", "待办",
        ],
    ) {
        return CardKind::Action;
    }
    if contains_any(
        sentence,
        &[
            "风险", "缺点", "代价", "担心", "但是", "不过", "瓶颈", "顾虑",
        ],
    ) {
        return CardKind::Con;
    }
    if contains_any(
        sentence,
        &["优势", "好处", "快", "命中", "零重算", "丝滑", "提升"],
    ) {
        return CardKind::Pro;
    }
    CardKind::Fact
}

pub(crate) fn infer_topology(text: &str) -> &'static str {
    if contains_any(text, &["方案", "或者", "备选", "对比", "vs", "versus"]) {
        "tradeoff_decision"
    } else if contains_any(text, &["打算", "计划", "晚上", "明天", "待办"]) {
        "action_breakdown"
    } else {
        "free_reflection"
    }
}

pub(crate) fn infer_tag_and_icon(sentence: &str, kind: CardKind) -> (&'static str, &'static str) {
    match kind {
        CardKind::Formula => ("核心公式", "∑"),
        CardKind::Issue => {
            if contains_any(sentence, &["选", "对比", "方案", "架构"]) {
                ("选型议题", "🧭")
            } else {
                ("核心主线", "🎯")
            }
        }
        CardKind::Option => ("候选路线", "⚡"),
        CardKind::Conclusion => ("核心主张", "💡"),
        CardKind::Action => ("推进计划", "🔧"),
        CardKind::Pro => ("支撑依据", "📈"),
        CardKind::Con => ("边界风险", "⚠️"),
        _ => ("背景脉络", "📌"),
    }
}

pub(crate) const fn edge_relation_for(kind: CardKind) -> &'static str {
    match kind {
        CardKind::Formula => "公式推导",
        CardKind::Conclusion => "判断结论",
        CardKind::Action => "行动计划",
        CardKind::Option => "备选路径",
        CardKind::Pro => "支撑论据",
        CardKind::Con => "潜在顾虑",
        _ => "前提约束",
    }
}

pub(crate) fn diverge_templates_for(
    mode: DivergeMode,
    focus: &str,
) -> Vec<(CardKind, &'static str, &'static str, String, String)> {
    match mode {
        DivergeMode::Challenge => vec![
            (
                CardKind::Con,
                "风险审视",
                "⚠️",
                format!("短板审视：「{focus}」在极端边界下的退化风险"),
                "核验资源受限、高并发或断网条件下的稳定性边界。".to_owned(),
            ),
            (
                CardKind::Fact,
                "证伪门槛",
                "🧪",
                format!("证伪测试：验证「{focus}」成立的最小指标"),
                "用合成夹具快速量化真实影响面，避免局部假设外推。".to_owned(),
            ),
        ],
        DivergeMode::Actionize => vec![
            (
                CardKind::Action,
                "落地步骤",
                "🔧",
                format!("推进步骤 1：为「{focus}」建立最小可验收原型"),
                "隔离变更面并固定输入输出契约。".to_owned(),
            ),
            (
                CardKind::Action,
                "回归护栏",
                "🧪",
                format!("推进步骤 2：补齐「{focus}」的离线自动化回归"),
                "在无外网/无 GPU 环境下确保持续可复现。".to_owned(),
            ),
        ],
        DivergeMode::BroadExplore | DivergeMode::DrillDown | DivergeMode::FreePrompt => vec![
            (
                CardKind::Option,
                "候选路线",
                "⚡",
                format!("路线 A：渐进式演进「{focus}」"),
                "复用既有稳定契约，降低迁移半径。".to_owned(),
            ),
            (
                CardKind::Option,
                "候选路线",
                "🧭",
                format!("路线 B：模块化重构「{focus}」"),
                "一次性收敛耦合边界，换取长期可维护性。".to_owned(),
            ),
            (
                CardKind::Fact,
                "判定标尺",
                "📊",
                format!("评估标尺：「{focus}」的延迟、复杂度与离线兜底"),
                "拍板前优先核对核心工程不变量。".to_owned(),
            ),
        ],
    }
}

pub(crate) fn split_paragraphs_with_offsets(text: &str) -> Vec<Vec<(usize, usize)>> {
    let mut paragraphs = Vec::new();
    let mut current_para = Vec::new();
    let mut cursor = 0usize;

    for raw_line in text.split('\n') {
        let line_start = cursor;
        let line_end = cursor + raw_line.len();
        cursor = line_end + 1;

        if raw_line.trim().is_empty() {
            if !current_para.is_empty() {
                paragraphs.push(std::mem::take(&mut current_para));
            }
            continue;
        }
        for (rel_s, rel_e) in split_sentences_with_offsets(raw_line) {
            current_para.push((line_start + rel_s, line_start + rel_e));
        }
    }
    if !current_para.is_empty() {
        paragraphs.push(current_para);
    }
    paragraphs
}

pub(crate) fn split_sentences_with_offsets(line: &str) -> Vec<(usize, usize)> {
    let mut spans = Vec::new();
    let mut seg_start: Option<usize> = None;
    let bytes = line.as_bytes();
    let mut in_display_math = false;
    let mut in_inline_math = false;

    let mut iter = line.char_indices().peekable();
    while let Some((byte_idx, ch)) = iter.next() {
        if ch == '$' && (byte_idx == 0 || bytes[byte_idx - 1] != b'\\') {
            if seg_start.is_none() {
                seg_start = Some(byte_idx);
            }
            if iter.peek().is_some_and(|&(_, next_ch)| next_ch == '$') {
                let _ = iter.next();
                in_display_math = !in_display_math;
            } else if !in_display_math {
                in_inline_math = !in_inline_math;
            }
            continue;
        }
        let in_math = in_display_math || in_inline_math;
        let is_delim = !in_math && matches!(ch, '。' | '！' | '？' | '!' | '?' | '；' | ';');
        if seg_start.is_none() && !ch.is_whitespace() && !is_delim {
            seg_start = Some(byte_idx);
        }
        if is_delim {
            if let Some(start) = seg_start.take() {
                let trimmed_end = trim_end_offset(line, start, byte_idx);
                if start < trimmed_end {
                    spans.push((start, trimmed_end));
                }
            }
        }
    }
    if let Some(start) = seg_start {
        let trimmed_end = trim_end_offset(line, start, line.len());
        if start < trimmed_end {
            spans.push((start, trimmed_end));
        }
    }
    spans
}

fn trim_end_offset(text: &str, start: usize, end: usize) -> usize {
    let slice = &text[start..end];
    start + slice.trim_end().len()
}

pub(crate) fn compute_mock_gate_decision(
    body: &str,
    prev_body: &str,
    has_existing_nodes: bool,
) -> MockGateDecision {
    let trimmed_body = body.trim();
    let body_cp_len = trimmed_body.chars().count();
    let prev_cp_len = prev_body.trim().chars().count();
    let significant_deletion = has_existing_nodes && prev_cp_len > body_cp_len + 4;

    let delta = body.strip_prefix(prev_body).unwrap_or(body).trim();
    let delta_cp_len = delta.chars().count();

    if !significant_deletion && (body_cp_len < 6 || (has_existing_nodes && delta_cp_len < 4)) {
        let profile = select_reasoning_profile(1, 0.95, false);
        return MockGateDecision {
            should_update: false,
            thinking_move: "framing".to_owned(),
            complexity: 1,
            label_mass: 0.95,
            need_rag: false,
            effort: profile.effort,
            profile,
            topology: infer_topology(trimmed_body).to_owned(),
            gate_ms: 4.0,
            fallback: false,
        };
    }

    let probe = if delta.is_empty() {
        trimmed_body
    } else {
        delta
    };
    let move_name = if contains_any(
        probe,
        &["方案", "或者", "备选", "路线", "option", "vs", "versus"],
    ) {
        "branching"
    } else if contains_any(
        probe,
        &[
            "但是", "风险", "缺点", "代价", "优势", "好处", "不过", "然而",
        ],
    ) {
        "weighing"
    } else if contains_any(
        probe,
        &["结论", "决定", "最终", "综上", "因此", "判断是", "建议是"],
    ) {
        "concluding"
    } else {
        "framing"
    };

    let mut complexity = 2u8;
    if delta_cp_len > 80 || matches!(move_name, "branching" | "weighing") {
        complexity = 3;
    }
    if delta_cp_len > 180 || (probe.contains("但是") && probe.contains("方案")) {
        complexity = 5;
    }

    let need_rag = !significant_deletion
        && (body_cp_len >= 24
            || contains_any(
                trimmed_body,
                &[
                    "之前", "以前", "过去", "经验", "部署", "方案", "架构", "历史", "复盘",
                ],
            ));
    let label_mass = if complexity <= 4 { 0.88 } else { 0.76 };
    let profile = select_reasoning_profile(complexity, label_mass, false);

    MockGateDecision {
        should_update: true,
        thinking_move: move_name.to_owned(),
        complexity,
        label_mass,
        need_rag,
        effort: profile.effort,
        profile,
        topology: infer_topology(trimmed_body).to_owned(),
        gate_ms: 12.0,
        fallback: false,
    }
}

pub(crate) fn compute_mock_choice_prediction(
    question_id: &str,
    option_ids: &[String],
    pros_minus_cons: &BTreeMap<String, i32>,
) -> Option<ChoicePrediction> {
    if option_ids.len() < 2 {
        return None;
    }
    let mut logits = Vec::with_capacity(option_ids.len());
    let mut max_logit = f64::NEG_INFINITY;
    for (idx, oid) in option_ids.iter().enumerate() {
        let net = f64::from(pros_minus_cons.get(oid).copied().unwrap_or(0));
        #[allow(clippy::cast_precision_loss)]
        let pos_bias = if idx == 0 { 0.34 } else { -0.06 * (idx as f64) };
        let logit = 0.42 * net + pos_bias;
        if logit > max_logit {
            max_logit = logit;
        }
        logits.push(logit);
    }
    let exps: Vec<f64> = logits.iter().map(|l| (l - max_logit).exp()).collect();
    let sum_exp: f64 = exps.iter().sum::<f64>().max(f64::EPSILON);

    let mut probabilities = BTreeMap::new();
    let mut top_oid = option_ids[0].clone();
    let mut top_prob = -1.0f64;
    for (oid, e) in option_ids.iter().zip(exps) {
        let p = ((e / sum_exp) * 1_000_000.0).round() / 1_000_000.0;
        if p > top_prob {
            top_prob = p;
            top_oid = oid.clone();
        }
        probabilities.insert(oid.clone(), p);
    }
    Some(ChoicePrediction {
        question_id: question_id.to_owned(),
        predicted_option_id: top_oid,
        predicted_prob: (top_prob * 10_000.0).round() / 10_000.0,
        probabilities,
        gate_ms: 4.2,
    })
}
