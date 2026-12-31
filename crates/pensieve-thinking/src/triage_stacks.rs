//! Runtime stack-trace parsers (Rust `panic!`, Python `Traceback`, V8 JS/TS stack traces)
//! supporting `triage::parse_diagnostic_to_graph_ops`.

use std::collections::HashSet;
use std::sync::OnceLock;

use regex::Regex;
use serde_json::{json, Value};

use crate::sanitize::slice_chars;
use crate::triage::{DiagnosticAnchor, DiagnosticTriagePlan};

pub(crate) fn normalize_diag_path(raw_path: &str) -> (String, String) {
    let mut cleaned = raw_path.trim().trim_matches(['"', '\'']).replace('\\', "/");
    if let Some(stripped) = cleaned.strip_prefix("./") {
        cleaned = stripped.to_string();
    }
    let basename = cleaned
        .rsplit('/')
        .find(|p| !p.is_empty())
        .unwrap_or(&cleaned)
        .to_string();
    (cleaned, basename)
}

pub(crate) fn is_noise_frame_path(path: &str) -> bool {
    [
        "/site-packages/",
        "node_modules/",
        "<frozen ",
        "node:internal",
        "/rustc/",
        "/cargo/registry/",
        "/usr/lib/python",
    ]
    .iter()
    .any(|frag| path.contains(frag))
}

pub(crate) fn record_anchor(
    raw_path: &str,
    line: Option<usize>,
    end_line: Option<usize>,
    seen: &mut HashSet<String>,
    anchors: &mut Vec<DiagnosticAnchor>,
) -> DiagnosticAnchor {
    let (path, basename) = normalize_diag_path(raw_path);
    let valid_end = match (line, end_line) {
        (Some(l), Some(e)) if e > l => Some(e),
        _ => None,
    };
    let suffix = match (line, valid_end) {
        (Some(l), Some(e)) => format!(":{l}-{e}"),
        (Some(l), None) => format!(":{l}"),
        _ => String::new(),
    };
    let canonical = format!("{path}{suffix}");
    let item = DiagnosticAnchor {
        path,
        basename,
        line,
        end_line: valid_end,
        canonical: canonical.clone(),
    };
    if seen.insert(canonical) {
        anchors.push(item.clone());
    }
    item
}

pub(crate) fn extract_diag_keywords(
    error_codes: &[String],
    anchors: &[DiagnosticAnchor],
    headline: &str,
) -> Vec<String> {
    static TOK_RE: OnceLock<Regex> = OnceLock::new();
    const STOPWORDS: [&str; 22] = [
        "error",
        "errors",
        "exception",
        "traceback",
        "file",
        "line",
        "from",
        "import",
        "none",
        "true",
        "false",
        "failed",
        "failure",
        "warning",
        "status",
        "thread",
        "panicked",
        "main",
        "note",
        "with",
        "this",
        "that",
    ];
    let mut seen = HashSet::new();
    let mut out = Vec::new();
    let mut push = |tok: &str| {
        if out.len() >= 10 {
            return;
        }
        let clean = tok.trim();
        let low = clean.to_lowercase();
        if clean.chars().count() < 3
            || clean.chars().all(|c| c.is_ascii_digit())
            || STOPWORDS.contains(&low.as_str())
            || !seen.insert(low)
        {
            return;
        }
        out.push(clean.to_string());
    };
    for code in error_codes {
        push(code);
    }
    for anc in anchors {
        push(&anc.basename);
        if let Some((stem, _)) = anc.basename.rsplit_once('.') {
            if stem.len() >= 4 {
                push(stem);
            }
        }
    }
    let re = TOK_RE.get_or_init(|| {
        Regex::new(r"[A-Za-z_][A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{2,8}").expect("static regex")
    });
    for m in re.find_iter(headline) {
        push(m.as_str());
    }
    out
}

pub(crate) fn try_parse_rust_panic(
    lines: &[&str],
    prefix: &str,
    parent_val: &Value,
) -> Option<DiagnosticTriagePlan> {
    static RUST_PANIC_MOD_RE: OnceLock<Regex> = OnceLock::new();
    static RUST_PANIC_OLD_RE: OnceLock<Regex> = OnceLock::new();
    static RUST_BT_AT_RE: OnceLock<Regex> = OnceLock::new();

    let panic_mod_re = RUST_PANIC_MOD_RE.get_or_init(|| {
        Regex::new(r"^\s*thread '([^']+)' panicked at ([^\s:]+\.rs):(\d+):(\d+):?\s*(.*)$")
            .expect("static regex")
    });
    let panic_old_re = RUST_PANIC_OLD_RE.get_or_init(|| {
        Regex::new(r"^\s*thread '([^']+)' panicked at '([^']*)',\s*([^\s:]+\.rs):(\d+):(\d+)")
            .expect("static regex")
    });
    let bt_at_re = RUST_BT_AT_RE
        .get_or_init(|| Regex::new(r"^\s*at\s+([^\s:]+\.rs):(\d+)").expect("static regex"));

    for (idx, &line) in lines.iter().enumerate() {
        let matched = panic_mod_re
            .captures(line)
            .map(|c| {
                let thread = c.get(1).map_or("main", |m| m.as_str()).to_string();
                let file = c.get(2).map_or("", |m| m.as_str()).to_string();
                let ln = c
                    .get(3)
                    .and_then(|m| m.as_str().parse::<usize>().ok())
                    .unwrap_or(1);
                let inline_msg = c.get(5).map_or("", |m| m.as_str()).trim().to_string();
                let msg = if inline_msg.is_empty() {
                    lines
                        .get(idx + 1)
                        .map(|s| s.trim().to_string())
                        .filter(|s| !s.is_empty() && !s.starts_with("note:"))
                        .unwrap_or_else(|| "Rust thread panic".to_string())
                } else {
                    inline_msg
                };
                (thread, file, ln, msg)
            })
            .or_else(|| {
                panic_old_re.captures(line).map(|c| {
                    (
                        c.get(1).map_or("main", |m| m.as_str()).to_string(),
                        c.get(3).map_or("", |m| m.as_str()).to_string(),
                        c.get(4)
                            .and_then(|m| m.as_str().parse::<usize>().ok())
                            .unwrap_or(1),
                        c.get(2).map_or("Rust panic", |m| m.as_str()).to_string(),
                    )
                })
            });

        if let Some((thread_name, file, line_no, msg)) = matched {
            let mut anchors = Vec::new();
            let mut seen_anchors = HashSet::new();
            let panic_anc =
                record_anchor(&file, Some(line_no), None, &mut seen_anchors, &mut anchors);
            for &bt_ln in &lines[idx + 1..] {
                if let Some(bc) = bt_at_re.captures(bt_ln) {
                    let bp = bc.get(1).map_or("", |m| m.as_str());
                    if !is_noise_frame_path(bp) {
                        let bl = bc.get(2).and_then(|m| m.as_str().parse::<usize>().ok());
                        record_anchor(bp, bl, None, &mut seen_anchors, &mut anchors);
                    }
                }
            }
            let error_codes = vec!["PANIC".to_string()];
            let headline = format!("Rust panic ({thread_name}): {}", slice_chars(&msg, 120));
            let root_id = format!("{prefix}_root");
            let ops = vec![
                json!({
                    "op": "upsert_node",
                    "id": root_id,
                    "kind": "issue",
                    "tag": "Rust恐慌崩溃",
                    "dev_status": "open",
                    "label": slice_chars(&headline, 180),
                    "parent_id": parent_val,
                    "note": format!("崩溃锚点 {}（thread '{thread_name}'）", panic_anc.canonical),
                }),
                json!({
                    "op": "upsert_node",
                    "id": format!("{prefix}_panic_loc"),
                    "kind": "fact",
                    "tag": "崩溃落点",
                    "dev_status": "located",
                    "label": format!("Panic 位置：{}:{line_no}", panic_anc.basename),
                    "parent_id": root_id,
                    "note": format!("{} — {}", panic_anc.canonical, slice_chars(&msg, 140)),
                }),
                json!({
                    "op": "upsert_node",
                    "id": format!("{prefix}_act"),
                    "kind": "action",
                    "tag": "边界加固",
                    "dev_status": "open",
                    "label": format!("消除 {} 恐慌路径并补充无 panic 回归测试", panic_anc.basename),
                    "parent_id": root_id,
                    "note": format!("核对 {}", panic_anc.canonical),
                }),
            ];
            return Some(DiagnosticTriagePlan {
                diagnostic_kind: "rust_panic".to_string(),
                summary_title: format!("排障：{}", slice_chars(&headline, 64)),
                root_node_id: root_id,
                ops,
                keywords: extract_diag_keywords(&error_codes, &anchors, &headline),
                anchors,
                risk_count: 1,
            });
        }
    }
    None
}

pub(crate) fn try_parse_python_traceback(
    lines: &[&str],
    prefix: &str,
    parent_val: &Value,
) -> Option<DiagnosticTriagePlan> {
    static PY_FRAME_RE: OnceLock<Regex> = OnceLock::new();
    static PY_EXC_RE: OnceLock<Regex> = OnceLock::new();

    let py_re = PY_FRAME_RE.get_or_init(|| {
        Regex::new(r#"^\s*File "([^"]+)", line (\d+)(?:, in ([^\s]+))?"#).expect("static regex")
    });
    let py_exc_re = PY_EXC_RE.get_or_init(|| {
        Regex::new(r"^\s*(?:E\s+)?([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Warning|Exit|Interrupt|Failure|Fault))\s*(?::\s*(.*))?$")
            .expect("static regex")
    });

    let mut anchors = Vec::new();
    let mut seen_anchors = HashSet::new();
    let mut error_codes = Vec::new();
    let mut py_frames: Vec<(DiagnosticAnchor, String, bool)> = Vec::new();
    let mut py_exc_type = String::new();
    let mut py_exc_msg = String::new();

    for &line in lines {
        if let Some(c) = py_re.captures(line) {
            let raw_p = c.get(1).map_or("", |m| m.as_str());
            let line_no = c
                .get(2)
                .and_then(|m| m.as_str().parse::<usize>().ok())
                .unwrap_or(1);
            let func = c.get(3).map_or("<module>", |m| m.as_str()).to_string();
            let anc = record_anchor(raw_p, Some(line_no), None, &mut seen_anchors, &mut anchors);
            let noisy = is_noise_frame_path(&anc.path);
            py_frames.push((anc, func, noisy));
        } else if let Some(c) = py_exc_re.captures(line) {
            py_exc_type = c.get(1).map_or("", |m| m.as_str()).trim().to_string();
            py_exc_msg = c.get(2).map_or("", |m| m.as_str()).trim().to_string();
        }
    }
    if py_frames.is_empty() {
        return None;
    }

    if let Some(short) = (!py_exc_type.is_empty())
        .then(|| py_exc_type.rsplit('.').next())
        .flatten()
    {
        error_codes.push(short.to_string());
    }
    let exc_title = if !py_exc_type.is_empty() && !py_exc_msg.is_empty() {
        format!("{py_exc_type}: {py_exc_msg}")
    } else if !py_exc_type.is_empty() {
        py_exc_type
    } else {
        "Python 运行时异常".to_string()
    };
    let proj: Vec<&(DiagnosticAnchor, String, bool)> = py_frames.iter().filter(|f| !f.2).collect();
    let crash = proj
        .last()
        .copied()
        .unwrap_or_else(|| &py_frames[py_frames.len() - 1]);
    let root_id = format!("{prefix}_root");
    let ops = vec![
        json!({
            "op": "upsert_node",
            "id": root_id,
            "kind": "issue",
            "tag": "异常故障",
            "dev_status": "open",
            "label": slice_chars(&exc_title, 180),
            "parent_id": parent_val,
            "note": format!("崩溃落点 {}（in {}），共 {} 层栈帧", crash.0.canonical, crash.1, py_frames.len()),
        }),
        json!({
            "op": "upsert_node",
            "id": format!("{prefix}_crash"),
            "kind": "fact",
            "tag": "崩溃栈顶",
            "dev_status": "located",
            "label": format!("栈顶定位：{}:{} in {}", crash.0.basename, crash.0.line.unwrap_or(1), crash.1),
            "parent_id": root_id,
            "note": crash.0.canonical,
        }),
        json!({
            "op": "upsert_node",
            "id": format!("{prefix}_act"),
            "kind": "action",
            "tag": "核验行动",
            "dev_status": "open",
            "label": format!("核对 {} 入参边界并补回归用例", crash.1),
            "parent_id": root_id,
            "note": format!("优先检查 {}", crash.0.canonical),
        }),
    ];
    Some(DiagnosticTriagePlan {
        diagnostic_kind: "python_traceback".to_string(),
        summary_title: format!("排障：{}", slice_chars(&exc_title, 64)),
        root_node_id: root_id,
        ops,
        keywords: extract_diag_keywords(&error_codes, &anchors, &exc_title),
        anchors,
        risk_count: 0,
    })
}

pub(crate) fn try_parse_js_stack(
    lines: &[&str],
    prefix: &str,
    parent_val: &Value,
) -> Option<DiagnosticTriagePlan> {
    static JS_ERR_HEAD_RE: OnceLock<Regex> = OnceLock::new();
    static JS_FRAME_RE: OnceLock<Regex> = OnceLock::new();

    let js_head_re = JS_ERR_HEAD_RE.get_or_init(|| {
        Regex::new(r"^\s*([A-Za-z0-9_]*(?:Error|Exception)):\s+(.+)$").expect("static regex")
    });
    let js_frame_re = JS_FRAME_RE.get_or_init(|| {
        Regex::new(r"^\s*at\s+(?:([^\s(]+)\s+\()?((?:/|[A-Za-z]:[\\/]|[A-Za-z0-9_.-]+[\\/])[^():\s]+\.[A-Za-z0-9]+):(\d+)(?::(\d+))?\)?")
            .expect("static regex")
    });

    let mut anchors = Vec::new();
    let mut seen_anchors = HashSet::new();
    let mut error_codes = Vec::new();
    let mut js_head = String::new();
    let mut js_frames: Vec<(DiagnosticAnchor, String, bool)> = Vec::new();

    for &line in lines {
        if js_head.is_empty() {
            if let Some(c) = js_head_re.captures(line) {
                let code = c.get(1).map_or("", |m| m.as_str()).to_string();
                let msg = c.get(2).map_or("", |m| m.as_str()).trim();
                error_codes.push(code.clone());
                js_head = format!("{code}: {msg}");
                continue;
            }
        }
        if let Some(c) = js_frame_re.captures(line) {
            let fn_name = c.get(1).map_or("<anonymous>", |m| m.as_str()).to_string();
            let raw_p = c.get(2).map_or("", |m| m.as_str());
            let ln = c
                .get(3)
                .and_then(|m| m.as_str().parse::<usize>().ok())
                .unwrap_or(1);
            let anc = record_anchor(raw_p, Some(ln), None, &mut seen_anchors, &mut anchors);
            let noisy = is_noise_frame_path(&anc.path);
            js_frames.push((anc, fn_name, noisy));
        }
    }
    if js_frames.is_empty() {
        return None;
    }

    let headline = if js_head.is_empty() {
        slice_chars(lines[0].trim(), 160)
    } else {
        js_head
    };
    let top = js_frames.iter().find(|f| !f.2).unwrap_or(&js_frames[0]);
    let root_id = format!("{prefix}_root");
    let ops = vec![
        json!({
            "op": "upsert_node",
            "id": root_id,
            "kind": "issue",
            "tag": "前端/Node异常",
            "dev_status": "open",
            "label": slice_chars(&headline, 180),
            "parent_id": parent_val,
            "note": format!("首发故障点 {}（in {}）", top.0.canonical, top.1),
        }),
        json!({
            "op": "upsert_node",
            "id": format!("{prefix}_top"),
            "kind": "fact",
            "tag": "故障栈顶",
            "dev_status": "located",
            "label": format!("栈顶位置：{}:{} ({})", top.0.basename, top.0.line.unwrap_or(1), top.1),
            "parent_id": root_id,
            "note": format!("源码定位：{}", top.0.canonical),
        }),
        json!({
            "op": "upsert_node",
            "id": format!("{prefix}_fix"),
            "kind": "action",
            "tag": "修复验证",
            "dev_status": "open",
            "label": format!("修复 {}:{} 类型/空值守卫并补充单测", top.0.basename, top.0.line.unwrap_or(1)),
            "parent_id": root_id,
            "note": format!("核验 {}", top.0.canonical),
        }),
    ];
    Some(DiagnosticTriagePlan {
        diagnostic_kind: "js_stack".to_string(),
        summary_title: format!("排障：{}", slice_chars(&headline, 64)),
        root_node_id: root_id,
        ops,
        keywords: extract_diag_keywords(&error_codes, &anchors, &headline),
        anchors,
        risk_count: 0,
    })
}
