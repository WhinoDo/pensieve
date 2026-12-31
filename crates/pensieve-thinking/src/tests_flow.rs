use pensieve_domain::{verify_evidence_quote, NodeOrigin, NodeStage};
use serde_json::{json, Value};

use crate::*;

#[test]
fn ndjson_stream_parser_and_clause_coalescer_handle_fences_and_splits() {
    let body = "开始做 Pensieve 内核，打算先把流式解析器跑通。";
    let stream = concat!(
        "<think>先分析句子结构，不应泄漏到输出</think>\n",
        "```json\n",
        " commentary line to ignore safely\n",
        r#"{"op":"upsert_node","id":"n1","kind":"issue","tag":"【🚀 今日主线】","icon":"🚀","label":"开发 Pensieve 内核","parent_id":null,"quote":"开始做 Pensieve 内核"}"#,
        "\n",
        "{malformed broken json line\n",
        r#"{"op":"upsert_node","id":"n2","kind":"action","tag":"开发待办","icon":"🔧","label":"跑通流式解析器","parent_id":"n1","quote":"打算先把流式解析器跑通"}"#,
        "\n",
        r#"{"op":"upsert_edge","id":"e_n1_n2","from":"n1","to":"n2","relation":"拆解"}"#,
        "\n```"
    );

    let mut parser = NdjsonGraphOpParser::new(body);
    let mut collected: Vec<Value> = Vec::new();
    for ch in stream.chars() {
        let mut buf = [0u8; 4];
        collected.extend(parser.feed(ch.encode_utf8(&mut buf)));
    }
    collected.extend(parser.finish());

    assert_eq!(collected.len(), 3);
    assert_eq!(collected[0]["id"], json!("n1"));
    assert_eq!(collected[0]["tag"], json!("今日主线"));
    assert_eq!(collected[1]["id"], json!("n2"));
    assert!(verify_evidence_quote(
        body,
        collected[1]["evidence"]["start"].as_u64().expect("s") as usize,
        collected[1]["evidence"]["end"].as_u64().expect("e") as usize,
        collected[1]["evidence"]["quote"].as_str().expect("q"),
    ));

    let xgrammar = r#"```json
{"topology":"action_breakdown","active_topic":"SGLang 流式引擎","is_new_topic":true,"ops":[{"op":"upsert_node","id":"n1","kind":"issue","tag":"主线","icon":"⚡","label":"SGLang 流式引擎","parent_id":null,"quote":"开始做 Pensieve 内核"}]}
```"#;
    let mut xg_parser = NdjsonGraphOpParser::new(body);
    let mut xg_ops = Vec::new();
    for ch in xgrammar.chars() {
        let mut buf = [0u8; 4];
        xg_ops.extend(xg_parser.feed(ch.encode_utf8(&mut buf)));
    }
    xg_ops.extend(xg_parser.finish());
    assert_eq!(xg_ops.len(), 1);
    assert_eq!(xg_parser.active_topic(), Some("SGLang 流式引擎"));

    let mut coalescer = ClauseContinuationCoalescer::new(body);
    assert!(coalescer.should_defer_pause("开始做 Pensieve 内核，包括如何借助"));
    let mut graph = json!({ "nodes": [], "edges": [] });
    let op_half = json!({
        "op": "upsert_node",
        "id": "c_half",
        "kind": "action",
        "label": "打算先把",
        "parent_id": null,
        "origin": "body",
        "evidence": { "start": 16, "end": 20, "quote": "打算先把" }
    });
    let first = coalescer.process(&op_half, &graph).expect("first op");
    graph = apply_graph_op(&graph, &first);

    let op_full = json!({
        "op": "upsert_node",
        "id": "c_full",
        "kind": "action",
        "label": "跑通流式解析器",
        "parent_id": null,
        "origin": "body",
        "evidence": { "start": 20, "end": 27, "quote": "流式解析器跑通" }
    });
    let merged = coalescer.process(&op_full, &graph).expect("coalesced op");
    assert_eq!(merged["id"], json!("c_half"));
    assert_eq!(merged["evidence"]["quote"], json!("打算先把流式解析器跑通"));
}

#[test]
fn body_only_pruning_protects_non_body_origins_and_subtrees() {
    let old_body = "第一段保留的核心架构结论。第二段将被彻底删除的临时旧方案描述。";
    let new_body = "第一段保留的核心架构结论。";

    let graph = json!({
        "nodes": [
            {
                "id": "b_keep",
                "kind": "issue",
                "label": "核心架构结论",
                "parent_id": null,
                "origin": "body",
                "stage": "committed",
                "evidence": { "start": 0, "end": 12, "quote": "第一段保留的核心架构结论" }
            },
            {
                "id": "b_del",
                "kind": "option",
                "label": "临时旧方案",
                "parent_id": "b_keep",
                "origin": "body",
                "stage": "committed",
                "evidence": { "start": 13, "end": 30, "quote": "第二段将被彻底删除的临时旧方案描述" }
            },
            {
                "id": "g_del",
                "kind": "ghost_question",
                "label": "临时旧方案的边界？",
                "parent_id": "b_del",
                "origin": "body"
            },
            {
                "id": "u_input",
                "kind": "fact",
                "label": "用户手写补充卡片",
                "parent_id": "b_del",
                "origin": "node_input",
                "stage": "committed"
            },
            {
                "id": "u_input_child",
                "kind": "action",
                "label": "手写卡下的子待办",
                "parent_id": "u_input",
                "origin": "body",
                "stage": "committed"
            },
            {
                "id": "r_ref",
                "kind": "source",
                "label": "SGLang 论文摘录",
                "parent_id": null,
                "origin": "reference",
                "stage": "committed"
            },
            {
                "id": "d_div",
                "kind": "con",
                "label": "AI 定向发散的风险卡片",
                "parent_id": "b_del",
                "origin": "ai_diverged",
                "stage": "candidate"
            }
        ],
        "edges": []
    });

    let analysis = analyze_body_deletion(old_body, new_body, &graph);
    assert!(analysis.is_significant);
    assert!(analysis.deleted_text.contains("临时旧方案"));

    let removed = reconcile_deletion_lexical(new_body, &graph);
    assert!(removed.contains(&"b_del".to_string()));
    assert!(removed.contains(&"g_del".to_string()));
    for protected in ["b_keep", "u_input", "u_input_child", "r_ref", "d_div"] {
        assert!(
            !removed.contains(&protected.to_string()),
            "protected node {protected} must NEVER be pruned"
        );
    }

    let pruned_graph = prune_deleted_body_nodes(new_body, &graph);
    let remaining_ids: Vec<&str> = pruned_graph["nodes"]
        .as_array()
        .expect("nodes")
        .iter()
        .filter_map(|n| n["id"].as_str())
        .collect();
    assert_eq!(
        remaining_ids,
        vec!["b_keep", "u_input", "u_input_child", "r_ref", "d_div"]
    );

    let wiped_removed = reconcile_deletion_lexical("", &pruned_graph);
    assert_eq!(wiped_removed, vec!["b_keep".to_string()]);
}

#[test]
fn divergence_tour_synthesis_and_diagnostic_triage_cover_all_formats() {
    let graph = json!({
        "nodes": [
            { "id": "n1", "kind": "issue", "label": "推理服务架构", "parent_id": null, "origin": "body", "stage": "committed" },
            { "id": "n2", "kind": "option", "label": "SGLang 本地双模型", "parent_id": "n1", "origin": "body", "stage": "committed" },
            { "id": "n3", "kind": "option", "label": "纯云端 API", "parent_id": "n1", "origin": "body", "stage": "committed" },
            { "id": "n4", "kind": "conclusion", "label": "采用本地双模型加离线兜底", "parent_id": "n1", "origin": "node_input", "stage": "committed" },
            { "id": "s1", "kind": "source", "label": "RadixAttention 论文", "parent_id": "n2", "origin": "reference", "stage": "committed" },
            { "id": "c1", "kind": "con", "label": "未确认候选顾虑", "parent_id": "n2", "origin": "ai_diverged", "stage": "candidate" }
        ],
        "edges": []
    });

    let div_msgs = build_node_divergence_messages(
        &graph,
        "n2",
        DivergeMode::Challenge,
        "重点关注 12GB 显存峰值",
        Some("系统工程师"),
        &[],
        &[],
    )
    .expect("divergence messages");
    assert_eq!(div_msgs.len(), 2);
    assert!(div_msgs[1]["content"]
        .as_str()
        .is_some_and(|c| c.contains("n2") && c.contains("12GB")));

    let fmt_schema = build_divergence_response_format(8);
    assert_eq!(
        fmt_schema["json_schema"]["name"],
        json!("thinking_node_divergence_ops")
    );

    let stops = plan_structural_tour_stops(&graph, None, 6);
    assert!(stops.len() >= 2);
    assert_eq!(stops[0]["kind"], json!("overview"));

    let chat_msgs = build_card_chat_messages(
        &graph,
        "n2",
        "为什么这个方案延迟更稳？",
        "正文背景",
        &[],
        None,
        &[],
        &[],
    )
    .expect("card chat");
    assert_eq!(chat_msgs.len(), 2);

    let synth = synthesize_graph_to_markdown(&graph, true);
    assert!(synth.included_node_ids.contains(&"n1".to_string()));
    assert!(synth.included_node_ids.contains(&"n4".to_string()));
    assert!(!synth.included_node_ids.contains(&"s1".to_string()));
    assert!(!synth.included_node_ids.contains(&"c1".to_string()));
    assert_eq!(synth.excluded_reference_count, 1);
    assert_eq!(synth.excluded_candidate_count, 1);
    assert!(synth.markdown.contains("RadixAttention 论文"));

    let rustc_log = "error[E0382]: borrow of moved value: `buf`\n  --> crates/pensieve-thinking/src/lib.rs:42:9\n   |\n42 |     use(buf);";
    let r_plan = parse_diagnostic_to_graph_ops(rustc_log, None, Some("t_rust")).expect("rustc");
    assert_eq!(r_plan.diagnostic_kind, "compiler_diag");
    assert_eq!(
        r_plan.anchors[0].canonical,
        "crates/pensieve-thinking/src/lib.rs:42"
    );

    let panic_log = "thread 'thinking::worker' panicked at crates/pensieve-thinking/src/ndjson_ops.rs:88:14:\nslice index starts at 5 but ends at 2";
    let p_plan = parse_diagnostic_to_graph_ops(panic_log, None, Some("t_panic")).expect("panic");
    assert_eq!(p_plan.diagnostic_kind, "rust_panic");
    assert_eq!(
        p_plan.anchors[0].canonical,
        "crates/pensieve-thinking/src/ndjson_ops.rs:88"
    );

    let py_log = "Traceback (most recent call last):\n  File \"server/thinking_graph.py\", line 812, in validate_evidence\n    return raw_text[start:end]\nValueError: slice mismatch";
    let py_plan = parse_diagnostic_to_graph_ops(py_log, None, Some("t_py")).expect("python");
    assert_eq!(py_plan.diagnostic_kind, "python_traceback");
    assert_eq!(py_plan.anchors[0].canonical, "server/thinking_graph.py:812");

    let tsc_log = "frontend/src/graph/prune.ts(27,11): error TS2322: Type 'string | null' is not assignable to type 'string'.";
    let ts_plan = parse_diagnostic_to_graph_ops(tsc_log, None, Some("t_ts")).expect("tsc");
    assert_eq!(ts_plan.diagnostic_kind, "compiler_diag");
    assert_eq!(
        ts_plan.anchors[0].canonical,
        "frontend/src/graph/prune.ts:27"
    );

    let js_log = "TypeError: Cannot read properties of undefined (reading 'nodes')\n    at renderGraph (frontend/src/Canvas.tsx:104:19)";
    let js_plan = parse_diagnostic_to_graph_ops(js_log, None, Some("t_js")).expect("js");
    assert_eq!(js_plan.diagnostic_kind, "js_stack");
    assert_eq!(js_plan.anchors[0].canonical, "frontend/src/Canvas.tsx:104");

    let diff_log = "diff --git a/frontend/src/Card.tsx b/frontend/src/Card.tsx\n--- a/frontend/src/Card.tsx\n+++ b/frontend/src/Card.tsx\n@@ -10,2 +10,3 @@\n+const payload: any = raw;\n+<div style={{ backdropFilter: 'blur(8px)' }} />";
    let d_plan = parse_diagnostic_to_graph_ops(diff_log, None, Some("t_diff")).expect("diff");
    assert_eq!(d_plan.diagnostic_kind, "git_diff");
    assert!(d_plan.risk_count >= 1);
    assert!(NodeOrigin::Body.is_prunable_by_body());
    assert_eq!(NodeStage::Candidate.as_str(), "candidate");
}
