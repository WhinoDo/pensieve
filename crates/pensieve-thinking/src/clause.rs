//! Input template sanitization, text delta computation, and incomplete trailing clause detection.

use std::collections::BTreeMap;
use std::sync::OnceLock;

use regex::Regex;

/// Computes the appended suffix delta relative to `prev`; returns `curr` when not a pure prefix append.
#[must_use]
pub fn compute_text_delta<'a>(prev: &str, curr: &'a str) -> &'a str {
    if !prev.is_empty() && curr.starts_with(prev) {
        &curr[prev.len()..]
    } else {
        curr
    }
}

/// Strips legacy `【开头】/【状态】/【内容】` diary template headers and returns `(clean_body, ambient_meta)`.
#[must_use]
pub fn sanitize_thinking_input_with_meta(raw: &str) -> (String, BTreeMap<String, String>) {
    let has_template = raw.lines().any(|line| {
        let s = line.trim_start();
        s.starts_with("【开头】") || s.starts_with("【状态】") || s.starts_with("【内容】")
    });
    if !has_template {
        return (raw.to_string(), BTreeMap::new());
    }

    let mut meta = BTreeMap::new();
    let mut section: Option<&str> = None;
    let mut content_lines: Vec<String> = Vec::new();

    for raw_line in raw.lines() {
        let stripped = raw_line.trim();
        if let Some(rest) = stripped.strip_prefix("【开头】") {
            section = Some("开头");
            if !rest.trim().is_empty() {
                content_lines.push(rest.trim().to_string());
            }
            continue;
        }
        if stripped.starts_with("【状态】") {
            section = Some("状态");
            continue;
        }
        if let Some(rest) = stripped.strip_prefix("【内容】") {
            section = Some("内容");
            if !rest.trim().is_empty() {
                content_lines.push(rest.trim().to_string());
            }
            continue;
        }

        if matches!(section, Some("开头" | "状态")) {
            if let Some((k_raw, v_raw)) = stripped
                .split_once('：')
                .or_else(|| stripped.split_once(':'))
            {
                let key = k_raw.trim().to_lowercase();
                let val = v_raw.trim();
                if matches!(key.as_str(), "日期" | "date") {
                    continue;
                }
                if let Some((meta_key, limit)) = match key.as_str() {
                    "一句话" | "summary" => Some(("一句话", 120)),
                    "精力" | "energy" => Some(("精力", 40)),
                    "心情" | "mood" => Some(("心情", 40)),
                    _ => None,
                } {
                    if !val.is_empty() {
                        meta.insert(meta_key.to_string(), val.chars().take(limit).collect());
                    }
                    continue;
                }
            }
            if !stripped.is_empty() {
                content_lines.push(raw_line.to_string());
            }
        } else {
            content_lines.push(raw_line.to_string());
        }
    }

    let clean_body = content_lines.join("\n").trim().to_string();
    if clean_body.is_empty() {
        let fallback = meta
            .get("一句话")
            .cloned()
            .unwrap_or_else(|| raw.to_string());
        return (fallback, meta);
    }
    (clean_body, meta)
}

/// Strips legacy `【开头/状态/内容】` template metadata and returns clean free-form thinking input.
#[must_use]
pub fn sanitize_thinking_input(raw: &str) -> String {
    sanitize_thinking_input_with_meta(raw).0
}

fn is_sentence_end_char(ch: char) -> bool {
    matches!(ch, '。' | '！' | '？' | '!' | '?' | '；' | ';' | '\n')
}

/// Checks whether a single clause fragment is an unclosed lead-in or dangling half-clause.
#[must_use]
pub fn is_incomplete_clause_text(fragment: &str) -> bool {
    static LEAD_IN_RE: OnceLock<Regex> = OnceLock::new();
    let clean = fragment.trim();
    if clean.is_empty() {
        return true;
    }
    let non_ws: String = clean.chars().filter(|c| !c.is_whitespace()).collect();
    if non_ws.chars().count() < 4 {
        return true;
    }
    let Some(last_ch) = non_ws.chars().last() else {
        return true;
    };
    if matches!(
        last_ch,
        '：' | ':' | '（' | '(' | '[' | '【' | '「' | '『' | '《' | '“' | '"'
    ) {
        return true;
    }
    const COMPLETE_WORDS: [&str; 24] = [
        "落地",
        "本地",
        "场地",
        "基地",
        "目的地",
        "实地",
        "原地",
        "目的",
        "标的",
        "存在",
        "饱和",
        "总和",
        "理由",
        "自由",
        "方向",
        "倾向",
        "导向",
        "走向",
        "反对",
        "应对",
        "核对",
        "比对",
        "参与",
        "心得",
    ];
    if "把将与和及对向从在被让由或且的地得".contains(last_ch)
        && !COMPLETE_WORDS.iter().any(|w| non_ws.ends_with(w))
    {
        return true;
    }
    const OPEN_TRAIL_PHRASES: [&str; 36] = [
        "包括", "如何", "怎么", "怎样", "借助", "通过", "利用", "使用", "采用", "关于", "对于",
        "针对", "围绕", "基于", "以及", "并且", "或者", "还是", "如果", "假如", "虽然", "尽管",
        "因为", "由于", "所以", "因此", "但是", "然而", "不过", "比如", "例如", "是否", "能否",
        "准备", "打算", "需要",
    ];
    if OPEN_TRAIL_PHRASES.iter().any(|p| non_ws.ends_with(p)) {
        return true;
    }
    const VERB_COMP_SUFFIXES: [&str; 16] = [
        "迁移到",
        "切换到",
        "回退到",
        "升级到",
        "写入到",
        "绑定到",
        "挂载到",
        "接入到",
        "改为",
        "换成",
        "转为",
        "设为",
        "升级为",
        "替换为",
        "重构为",
        "传递给",
    ];
    if VERB_COMP_SUFFIXES.iter().any(|p| non_ws.ends_with(p)) {
        return true;
    }
    let lead_re = LEAD_IN_RE.get_or_init(|| {
        Regex::new(
            r"^(?:包括|还有|另外|以及|或者|并且|而且|但是|然而|不过|如果|虽然|因为|所以|关于|对于|比如|例如|如何|怎么|怎样|借助|通过|利用|使用|采用|是否|能否)+",
        )
        .expect("static regex")
    });
    lead_re.replace(&non_ws, "").chars().count() < 3
}

/// Returns `true` when `text` ends mid-thought on a trailing comma or unclosed dangling half-clause
/// (e.g. `"包括如何借助"`), so real-time streaming waits smoothly for the user to finish the clause.
#[must_use]
pub fn is_incomplete_trailing_clause(text: &str) -> bool {
    let stripped = text.trim_end();
    let Some(last_ch) = stripped.chars().last() else {
        return false;
    };
    if is_sentence_end_char(last_ch) {
        return false;
    }
    if matches!(last_ch, ',' | '，' | '、') {
        return true;
    }
    let active_clause = stripped
        .rsplit(|c: char| is_sentence_end_char(c) || matches!(c, ',' | '，' | '、'))
        .next()
        .unwrap_or(stripped)
        .trim();
    is_incomplete_clause_text(active_clause)
}

pub(crate) fn score_topology_heuristic(text: &str) -> crate::profile::ThinkingTopology {
    use crate::profile::ThinkingTopology;
    let clean = text.trim();
    if clean.is_empty() {
        return ThinkingTopology::FreeReflection;
    }
    let (mut concept, mut causal, mut tradeoff, mut action, mut reflection) =
        (0.0_f64, 0.0_f64, 0.0_f64, 0.0_f64, 0.5_f64);
    let math_hits = clean
        .chars()
        .filter(|c| {
            matches!(
                c,
                '=' | '≈' | '∑' | '∏' | '∈' | '√' | '∂' | '≤' | '≥' | '≠' | '±'
            )
        })
        .count()
        + usize::from(
            clean.contains("softmax(") || clean.contains("\\frac") || clean.contains("^T"),
        );
    if math_hits >= 2 {
        causal += (1.5 + (math_hits as f64) * 0.6).min(6.0);
    } else if math_hits == 1 {
        causal += 1.0;
    }
    let deriv_hits = [
        "推导",
        "代入",
        "化简",
        "求导",
        "链式法则",
        "等价于",
        "方差",
        "梯度",
        "证明",
        "正交",
        "递推",
        "缩放因子",
        "饱和",
        "定理",
        "引理",
        "误差",
        "复杂度",
    ]
    .iter()
    .filter(|&&kw| clean.contains(kw))
    .count();
    causal += ((deriv_hits as f64) * 0.9).min(5.0);

    let numbered = clean
        .lines()
        .map(str::trim_start)
        .filter(|l| {
            ["- ", "* ", "1.", "2.", "1、", "2、"]
                .iter()
                .any(|p| l.starts_with(p))
        })
        .count();
    if clean.contains("\n#") || clean.starts_with('#') {
        concept += 2.2;
    }
    if numbered >= 2 {
        concept += (1.2 + (numbered as f64) * 0.5).min(3.6);
    }
    let concept_hits = [
        "核心问题是",
        "前置知识",
        "定义为",
        "组成部分",
        "三大",
        "四大",
        "架构",
        "局限",
        "瓶颈",
        "总纲",
        "机制",
        "原理",
        "概念",
        "模块",
        "本质是",
    ]
    .iter()
    .filter(|&&kw| clean.contains(kw))
    .count();
    concept += ((concept_hits as f64) * 0.85).min(5.0);

    let lower = clean.to_lowercase();
    let dec_hits = [
        "方案",
        "备选",
        "候选",
        "对比",
        "权衡",
        "选型",
        "二选一",
        "利弊",
        "取舍",
        "抉择",
        "缺点",
        "代价",
        "优缺点",
        "还是",
        "或者",
        "vs",
        "versus",
        "优势",
        "折中",
    ]
    .iter()
    .filter(|&&kw| lower.contains(kw))
    .count();
    if dec_hits >= 2
        || (clean.contains("方案")
            && ["缺点", "风险", "优势", "代价", "对比", "或者"]
                .iter()
                .any(|&k| clean.contains(k)))
    {
        tradeoff += 2.0 + (dec_hits as f64) * 0.9;
    } else if dec_hits == 1 {
        tradeoff += 0.7;
    }

    let strong_plan = [
        "今天",
        "明天",
        "今晚",
        "上午",
        "下午",
        "晚上",
        "第一天",
        "打算",
        "计划",
        "待办",
        "排期",
        "跑通",
        "安排",
        "下一步验证",
        "行动清单",
    ]
    .iter()
    .filter(|&&kw| clean.contains(kw))
    .count();
    let weak_plan = ["学习", "准备", "顺便", "晚上再", "先", "再"]
        .iter()
        .filter(|&&kw| clean.contains(kw))
        .count();
    if strong_plan >= 2 {
        action += 1.6 + (strong_plan as f64) * 1.1 + ((weak_plan as f64) * 0.25).min(1.0);
    } else if strong_plan == 1 && weak_plan >= 2 {
        action += 1.5 + (weak_plan as f64) * 0.3;
    }
    let explicit_todo = [
        "待办",
        "排期",
        "下一步验证行动",
        "打算先",
        "计划明天",
        "今晚打算",
    ]
    .iter()
    .any(|&k| clean.contains(k));
    if !explicit_todo && causal.max(concept) >= 2.0 {
        action *= 0.35;
    }
    if ["我的判断是", "我认为", "我的结论是", "复盘", "整体体验"]
        .iter()
        .any(|&k| clean.contains(k))
    {
        reflection += 1.6;
    }

    let mut best = ThinkingTopology::FreeReflection;
    let mut best_score = reflection;
    for (topo, sc) in [
        (ThinkingTopology::TradeoffDecision, tradeoff),
        (ThinkingTopology::CausalDerivation, causal),
        (ThinkingTopology::ConceptHierarchy, concept),
        (ThinkingTopology::ActionBreakdown, action),
    ] {
        if sc > best_score {
            best = topo;
            best_score = sc;
        }
    }
    best
}

/// Returns `true` when `text` contains comparison, tradeoff, or risk/conflict cues that warrant
/// multi-branch reasoning instead of clamping short turns down to `effort = "off"`.
#[must_use]
pub fn has_tradeoff_decision_signal(text: &str) -> bool {
    let lower = text.trim().to_ascii_lowercase();
    if lower.is_empty() {
        return false;
    }
    const TRADEOFF_CUES: [&str; 14] = [
        "方案", "对比", "备选", "权衡", "利弊", "缺点", "风险", "代价", "但是", "然而", "纠结",
        "冲突", "vs", "versus",
    ];
    TRADEOFF_CUES.iter().any(|&cue| lower.contains(cue))
}

fn is_emoji_or_modifier_char(ch: char) -> bool {
    let cp = ch as u32;
    matches!(
        cp,
        0x200D                  // ZWJ
        | 0x20E3                // Combining Enclosing Keycap
        | 0xFE0E..=0xFE0F       // Variation Selectors
        | 0x231A..=0x231B       // Watch / Hourglass
        | 0x2328                // Keyboard
        | 0x23CF                // Eject
        | 0x23E9..=0x23F3       // Media / Timer Emoji (preserves math ⌈⌉⌊⌋ 0x2308..0x230B & 〈〉)
        | 0x23F8..=0x23FA       // Pause / Stop / Record Emoji
        | 0x2600..=0x27BF       // Misc Symbols & Dingbats
        | 0x1F1E6..=0x1F1FF     // Regional Indicator Flags
        | 0x1F300..=0x1FAFF     // Emoji & Pictographs (includes skin tones 1F3FB..1F3FF)
        | 0xE0020..=0xE007F     // Tag characters (subdivision flags)
    )
}

/// Removes whitespace and Emoji/ZWJ/keycap/modifier sequences to detect cosmetic-only edits
/// (Fast Path A0) without stripping ordinary ASCII digits or `#`/`*`.
#[must_use]
pub fn strip_emoji_and_whitespace(text: &str) -> String {
    let chars: Vec<char> = text.chars().collect();
    let mut out = String::with_capacity(text.len());
    let mut i = 0usize;
    while i < chars.len() {
        let ch = chars[i];
        if matches!(ch, '0'..='9' | '#' | '*') {
            if chars.get(i + 1) == Some(&'\u{20E3}') {
                i += 2;
                continue;
            }
            if chars.get(i + 1) == Some(&'\u{FE0F}') && chars.get(i + 2) == Some(&'\u{20E3}') {
                i += 3;
                continue;
            }
        }
        if !ch.is_whitespace() && !is_emoji_or_modifier_char(ch) {
            out.push(ch);
        }
        i += 1;
    }
    out
}

/// Returns `true` when `curr_body` differs from `prev_body` strictly by whitespace or Emoji/ZWJ
/// characters, allowing the stream pipeline to skip both `:30001` and `:30000`.
#[must_use]
pub fn is_whitespace_or_emoji_only_delta(prev_body: &str, curr_body: &str) -> bool {
    !prev_body.is_empty()
        && prev_body != curr_body
        && strip_emoji_and_whitespace(prev_body) == strip_emoji_and_whitespace(curr_body)
}
