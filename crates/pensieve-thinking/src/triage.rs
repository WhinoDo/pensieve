//! Zero-model deterministic diagnostic & diff triage parser (`parse_diagnostic_to_graph_ops`).
//!
//! Converts unified `git diff`, Rust `rustc` compiler errors & `panic!` backtraces,
//! Python `Traceback` stacks, TypeScript `tsc` / V8 JS stack traces, and generic error logs
//! into IBIS pyramid investigation card trees.

use std::collections::HashSet;
use std::sync::OnceLock;

use pensieve_domain::sha256_hex;
use pensieve_io::MAX_NODE_ID_CHARS;
use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};

use crate::sanitize::slice_chars;
use crate::triage_stacks::{
    extract_diag_keywords, normalize_diag_path, record_anchor, try_parse_js_stack,
    try_parse_python_traceback, try_parse_rust_panic,
};
use crate::ThinkingError;

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct DiagnosticAnchor {
    pub path: String,
    pub basename: String,
    pub line: Option<usize>,
    pub end_line: Option<usize>,
    pub canonical: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct DiagnosticTriagePlan {
    pub diagnostic_kind: String,
    pub summary_title: String,
    pub root_node_id: String,
    pub ops: Vec<Value>,
    pub anchors: Vec<DiagnosticAnchor>,
    pub keywords: Vec<String>,
    pub risk_count: usize,
}

impl DiagnosticTriagePlan {
    #[must_use]
    pub fn to_value(&self) -> Value {
        serde_json::to_value(self).unwrap_or_else(|_| json!({}))
    }
}

pub fn parse_diagnostic_to_graph_ops(
    raw_text: &str,
    parent_node_id: Option<&str>,
    id_prefix: Option<&str>,
) -> Result<DiagnosticTriagePlan, ThinkingError> {
    static DIFF_FILE_RE: OnceLock<Regex> = OnceLock::new();
    static DIFF_HUNK_RE: OnceLock<Regex> = OnceLock::new();
    static TSC_DIAG_RE: OnceLock<Regex> = OnceLock::new();
    static RUST_ERR_RE: OnceLock<Regex> = OnceLock::new();
    static RUST_LOC_RE: OnceLock<Regex> = OnceLock::new();
    static COLON_DIAG_RE: OnceLock<Regex> = OnceLock::new();

    let normalized = raw_text.replace("\r\n", "\n").replace('\r', "\n");
    let trimmed = normalized.trim();
    if trimmed.is_empty() {
        return Err(ThinkingError::EmptyDiagnosticInput);
    }
    let text = slice_chars(trimmed, 200_000);
    let lines: Vec<&str> = text.lines().collect();

    let digest = &sha256_hex(text.as_bytes())[..6];
    let default_prefix = format!("diag_{digest}");
    let prefix = slice_chars(
        id_prefix
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(&default_prefix),
        24,
    );
    let parent_val = parent_node_id
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .map(|s| Value::String(slice_chars(s, MAX_NODE_ID_CHARS)))
        .unwrap_or(Value::Null);

    let mut anchors = Vec::new();
    let mut seen_anchors = HashSet::new();
    let mut error_codes = Vec::new();

    // 1. Unified Git Diff
    let is_diff = lines.iter().any(|l| l.starts_with("diff --git "))
        || (lines.iter().any(|l| l.starts_with("@@ -"))
            && lines.iter().any(|l| l.starts_with("+++ ")));
    if is_diff {
        let file_re = DIFF_FILE_RE
            .get_or_init(|| Regex::new(r"^diff --git a/(.+?) b/(.+)$").expect("static regex"));
        let hunk_re = DIFF_HUNK_RE.get_or_init(|| {
            Regex::new(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?:\s*(.*))?$")
                .expect("static regex")
        });
        struct DiffFile {
            path: String,
            basename: String,
            added: usize,
            removed: usize,
            hunks: Vec<String>,
            risks: Vec<(String, String, String, String)>,
        }
        let mut files: Vec<DiffFile> = Vec::new();
        let mut cur_line = 0usize;

        for &line in &lines {
            if let Some(c) = file_re.captures(line) {
                let (path, basename) = normalize_diag_path(c.get(2).map_or("", |m| m.as_str()));
                files.push(DiffFile {
                    path,
                    basename,
                    added: 0,
                    removed: 0,
                    hunks: Vec::new(),
                    risks: Vec::new(),
                });
                continue;
            }
            if let Some(rest) = line.strip_prefix("+++ b/") {
                if files.is_empty() {
                    let (path, basename) = normalize_diag_path(rest);
                    files.push(DiffFile {
                        path,
                        basename,
                        added: 0,
                        removed: 0,
                        hunks: Vec::new(),
                        risks: Vec::new(),
                    });
                }
                continue;
            }
            let Some(cur_file) = files.last_mut() else {
                continue;
            };
            if let Some(c) = hunk_re.captures(line) {
                let new_start = c
                    .get(3)
                    .and_then(|m| m.as_str().parse::<usize>().ok())
                    .unwrap_or(1);
                let new_len = c
                    .get(4)
                    .and_then(|m| m.as_str().parse::<usize>().ok())
                    .unwrap_or(1);
                let new_end = new_start + new_len.saturating_sub(1);
                cur_line = new_start;
                let anc = record_anchor(
                    &cur_file.path,
                    Some(new_start),
                    (new_end > new_start).then_some(new_end),
                    &mut seen_anchors,
                    &mut anchors,
                );
                cur_file.hunks.push(anc.canonical);
                continue;
            }
            if let Some(added_code) = line.strip_prefix('+').filter(|_| !line.starts_with("+++")) {
                cur_file.added += 1;
                let upper = added_code.to_ascii_uppercase();
                let mut check_risk = |cond: bool, title: &str, hint: &str| {
                    if cond {
                        let anc = record_anchor(
                            &cur_file.path,
                            Some(cur_line.max(1)),
                            None,
                            &mut seen_anchors,
                            &mut anchors,
                        );
                        cur_file.risks.push((
                            title.to_string(),
                            hint.to_string(),
                            anc.canonical,
                            slice_chars(added_code.trim(), 110),
                        ));
                    }
                };
                check_risk(
                    upper.contains("LIKE ?") && !upper.contains("ESCAPE"),
                    "SQL LIKE 未显式声明 ESCAPE 转义通配符",
                    "建议核对 ESCAPE 转义",
                );
                check_risk(
                    upper.contains("DROP TABLE") || upper.contains("ALTER TABLE"),
                    "数据库表结构破坏性变更风险",
                    "遵循单调追加迁移并同步备份白名单",
                );
                check_risk(
                    added_code.contains(": any")
                        || added_code.contains(" as any")
                        || added_code.contains("<any>"),
                    "TypeScript 显式 any 类型逃逸",
                    "改为 unknown 配合运行时类型窄化",
                );
                check_risk(
                    added_code.contains("backdrop-filter")
                        || (added_code.contains("<motion.div") && added_code.contains("layout")),
                    "画布节点动效或嵌套毛玻璃性能隐患",
                    "禁止直接开启 layout 动画或嵌套 backdrop-filter",
                );
                cur_line += 1;
            } else if line.starts_with('-') && !line.starts_with("---") {
                cur_file.removed += 1;
            } else if !line.starts_with('\\') {
                cur_line += 1;
            }
        }

        let total_added: usize = files.iter().map(|f| f.added).sum();
        let total_removed: usize = files.iter().map(|f| f.removed).sum();
        let total_risks: usize = files.iter().map(|f| f.risks.len()).sum();
        let root_id = format!("{prefix}_root");
        let mut ops = vec![json!({
            "op": "upsert_node", "id": root_id, "kind": "issue", "tag": "变更走查",
            "dev_status": if total_risks > 0 { "pitfall" } else { "investigating" },
            "label": format!("Git Diff 走查：{} 个文件变更（+{total_added} / -{total_removed}）", files.len()),
            "parent_id": parent_val,
            "note": format!("涉及文件：{}", files.iter().take(5).map(|f| f.path.as_str()).collect::<Vec<_>>().join("、")),
        })];
        for (idx, f) in files.iter().take(4).enumerate() {
            let fid = format!("{prefix}_f{idx}");
            ops.push(json!({
                "op": "upsert_node", "id": fid, "kind": "fact", "tag": "文件变更", "dev_status": "located",
                "label": format!("{}（+{} / -{}，{} 处 Hunk）", f.basename, f.added, f.removed, f.hunks.len().max(1)),
                "parent_id": root_id,
                "note": if f.hunks.is_empty() { f.path.clone() } else { format!("变更锚点 {}", f.hunks.iter().take(3).cloned().collect::<Vec<_>>().join("，")) },
            }));
            for (r_idx, (title, hint, anc_str, snippet)) in f.risks.iter().take(2).enumerate() {
                ops.push(json!({
                    "op": "upsert_node", "id": format!("{fid}_r{r_idx}"), "kind": "con", "tag": "潜在踩坑", "dev_status": "pitfall",
                    "label": format!("{title}（{}）", f.basename), "parent_id": fid,
                    "note": format!("定位 {anc_str}：{hint} | 代码：{snippet}"),
                }));
            }
        }
        let headline = files
            .iter()
            .take(4)
            .map(|f| f.basename.as_str())
            .collect::<Vec<_>>()
            .join(" ");
        return Ok(DiagnosticTriagePlan {
            diagnostic_kind: "git_diff".to_string(),
            summary_title: format!(
                "Diff 走查：{} 个文件 (+{total_added}/-{total_removed})",
                files.len()
            ),
            root_node_id: root_id,
            ops,
            keywords: extract_diag_keywords(&error_codes, &anchors, &headline),
            anchors,
            risk_count: total_risks,
        });
    }

    // 2. Runtime stack traces (Rust panic!, Python Traceback, V8 JS/TS stack)
    if let Some(plan) = try_parse_rust_panic(&lines, &prefix, &parent_val) {
        return Ok(plan);
    }
    if let Some(plan) = try_parse_python_traceback(&lines, &prefix, &parent_val) {
        return Ok(plan);
    }
    if let Some(plan) = try_parse_js_stack(&lines, &prefix, &parent_val) {
        return Ok(plan);
    }

    // 3. Compiler diagnostics (TypeScript `tsc`, Rust `rustc`, generic `file:line:col`)
    let tsc_re = TSC_DIAG_RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*([^\s(:]+\.[A-Za-z0-9]+)(?:\((\d+),(\d+)\)|:(\d+):(\d+))\s*[-:]?\s*(error|warning)\s+([A-Za-z]+\d+):\s*(.+)$")
            .expect("static regex")
    });
    let rust_err_re = RUST_ERR_RE.get_or_init(|| {
        Regex::new(r"^\s*error(?:\[([A-Z]\d+)\])?:\s*(.+)$").expect("static regex")
    });
    let rust_loc_re = RUST_LOC_RE
        .get_or_init(|| Regex::new(r"^\s*-->\s*([^\s:]+\.rs):(\d+):(\d+)").expect("static regex"));
    let colon_re = COLON_DIAG_RE.get_or_init(|| {
        Regex::new(r"(?i)^\s*([^\s:]+\.(?:py|ts|tsx|js|jsx|go|rs|c|cc|cpp|h|hpp|sql)):(\d+)(?::(\d+))?:\s*(?:(error|warning|fatal)[\s:\[\]A-Za-z0-9_-]*:\s*)?(.+)$")
            .expect("static regex")
    });

    let mut diag_items: Vec<(DiagnosticAnchor, String, String)> = Vec::new();
    let mut pending_rust: Option<(String, String)> = None;
    for &line in &lines {
        if let Some(c) = tsc_re.captures(line) {
            let raw_p = c.get(1).map_or("", |m| m.as_str());
            let ln = c
                .get(2)
                .or_else(|| c.get(4))
                .and_then(|m| m.as_str().parse::<usize>().ok())
                .unwrap_or(1);
            let code = c.get(7).map_or("TS", |m| m.as_str()).to_ascii_uppercase();
            let msg = c.get(8).map_or("", |m| m.as_str()).trim().to_string();
            error_codes.push(code.clone());
            let anc = record_anchor(raw_p, Some(ln), None, &mut seen_anchors, &mut anchors);
            diag_items.push((anc, code, msg));
            continue;
        }
        if let Some(c) = rust_err_re.captures(line) {
            let code = c
                .get(1)
                .map_or("RUSTC", |m| m.as_str())
                .to_ascii_uppercase();
            let msg = c.get(2).map_or("", |m| m.as_str()).trim().to_string();
            error_codes.push(code.clone());
            pending_rust = Some((code, msg));
            continue;
        }
        if let Some(c) = rust_loc_re.captures(line) {
            if let Some((code, msg)) = pending_rust.take() {
                let raw_p = c.get(1).map_or("", |m| m.as_str());
                let ln = c
                    .get(2)
                    .and_then(|m| m.as_str().parse::<usize>().ok())
                    .unwrap_or(1);
                let anc = record_anchor(raw_p, Some(ln), None, &mut seen_anchors, &mut anchors);
                diag_items.push((anc, code, msg));
                continue;
            }
        }
        if let Some(c) = colon_re.captures(line) {
            let raw_p = c.get(1).map_or("", |m| m.as_str());
            let ln = c
                .get(2)
                .and_then(|m| m.as_str().parse::<usize>().ok())
                .unwrap_or(1);
            let code = c.get(4).map_or("DIAG", |m| m.as_str()).to_ascii_uppercase();
            let msg = c.get(5).map_or("", |m| m.as_str()).trim().to_string();
            let anc = record_anchor(raw_p, Some(ln), None, &mut seen_anchors, &mut anchors);
            diag_items.push((anc, code, msg));
        }
    }

    if !diag_items.is_empty() {
        let mut files_order: Vec<String> = Vec::new();
        for (anc, _, _) in &diag_items {
            if !files_order.contains(&anc.path) {
                files_order.push(anc.path.clone());
            }
        }
        let root_id = format!("{prefix}_root");
        let mut ops = vec![json!({
            "op": "upsert_node", "id": root_id, "kind": "issue", "tag": "编译/静态诊断", "dev_status": "open",
            "label": format!("静态检查/编译报错：{} 处问题（涉及 {} 个文件）", diag_items.len(), files_order.len()),
            "parent_id": parent_val,
            "note": format!("涉及：{}", files_order.iter().take(4).cloned().collect::<Vec<_>>().join("、")),
        })];
        for (f_idx, fpath) in files_order.iter().take(3).enumerate() {
            let f_diags: Vec<&(DiagnosticAnchor, String, String)> =
                diag_items.iter().filter(|d| &d.0.path == fpath).collect();
            let fid = format!("{prefix}_cf{f_idx}");
            ops.push(json!({
                "op": "upsert_node", "id": fid, "kind": "fact", "tag": "报错文件", "dev_status": "located",
                "label": format!("{}（{} 处报错）", f_diags[0].0.basename, f_diags.len()), "parent_id": root_id,
                "note": format!("锚点汇总：{}", f_diags.iter().take(4).map(|d| d.0.canonical.as_str()).collect::<Vec<_>>().join("，")),
            }));
            for (d_idx, (anc, code, msg)) in f_diags.iter().take(3).enumerate() {
                ops.push(json!({
                    "op": "upsert_node", "id": format!("{fid}_d{d_idx}"), "kind": "con", "tag": slice_chars(code, 10), "dev_status": "open",
                    "label": format!("[{code}] {}", slice_chars(msg, 130)), "parent_id": fid,
                    "note": format!("定位源码 {}", anc.canonical),
                }));
            }
        }
        let headline = diag_items
            .iter()
            .take(2)
            .map(|d| d.2.as_str())
            .collect::<Vec<_>>()
            .join(" ");
        return Ok(DiagnosticTriagePlan {
            diagnostic_kind: "compiler_diag".to_string(),
            summary_title: format!("编译诊断：{} 处报错", diag_items.len()),
            root_node_id: root_id,
            ops,
            keywords: extract_diag_keywords(&error_codes, &anchors, &headline),
            anchors,
            risk_count: 0,
        });
    }

    // 4. Generic log fallback
    let headline = lines
        .iter()
        .map(|l| l.trim())
        .find(|l| {
            !l.is_empty()
                && !l.starts_with("Created At:")
                && !l.starts_with("Completed At:")
                && !l.starts_with("Command exited with code")
                && !l.starts_with("Command output:")
        })
        .map(|l| slice_chars(l, 120))
        .unwrap_or_else(|| "命令执行异常".to_string());
    let root_id = format!("{prefix}_root");
    Ok(DiagnosticTriagePlan {
        diagnostic_kind: "generic_log".to_string(),
        summary_title: format!("异常判断：{}", slice_chars(&headline, 56)),
        root_node_id: root_id.clone(),
        ops: vec![json!({
            "op": "upsert_node", "id": root_id, "kind": "issue", "tag": "异常判断",
            "dev_status": "open", "label": headline, "parent_id": parent_val,
        })],
        keywords: extract_diag_keywords(&error_codes, &anchors, &headline),
        anchors,
        risk_count: 0,
    })
}
