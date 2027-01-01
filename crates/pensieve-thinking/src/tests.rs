use std::collections::BTreeMap;

use pensieve_domain::{
    canonical_json, verify_evidence_quote, LlmDialect, Qwen4Effort, RagRelation,
    UnpinnedRagCandidate,
};
use serde_json::json;

use crate::*;

#[test]
fn hardware_tiers_and_reasoning_profiles_keep_dual_tier_parity() {
    let local_spec = HardwareTier::Local12g.spec();
    assert_eq!(local_spec.primary_model, "Qwen/Qwen3-4B-FP8");
    assert_eq!(local_spec.decision_model, Some("Qwen/Qwen3-0.6B"));
    assert_eq!(local_spec.dialect, LlmDialect::Qwen3Sglang);

    let rocm_spec = HardwareTier::RocmW7900d.spec();
    assert_eq!(rocm_spec.primary_model, "Qwen4-35B-A3B");
    assert_eq!(rocm_spec.decision_model, Some("Qwen/Qwen3-0.6B"));
    assert_eq!(rocm_spec.dialect, LlmDialect::Qwen4Sglang);

    assert!(
        validate_decision_gateway_args(&["--port", "30001", "--mem-fraction-static", "0.12"])
            .is_ok()
    );
    for bad in ["--enable-mis", "--dllm-algorithm=block", "--chat-template"] {
        assert!(validate_decision_gateway_args(&[bad]).is_err());
    }

    let (eff_off, tok_12g, topo_plan) = select_reasoning_profile(
        1,
        0.92,
        HardwareTier::Local12g,
        "今天打算先把输入输出跑通，晚上安排联调计划。",
    );
    assert_eq!(eff_off, Qwen4Effort::Off);
    assert_eq!(tok_12g, 1024);
    assert_eq!(topo_plan, ThinkingTopology::ActionBreakdown);

    let (eff_low, tok_rocm_low, topo_trade) = select_reasoning_profile(
        3,
        0.85,
        HardwareTier::RocmW7900d,
        "本地选方案 A 还是方案 B，对比延迟与显存优缺点。",
    );
    assert_eq!(eff_low, Qwen4Effort::Low);
    assert_eq!(tok_rocm_low, 2560);
    assert_eq!(topo_trade, ThinkingTopology::TradeoffDecision);

    let (eff_xhigh, tok_xhigh, _) =
        select_reasoning_profile(5, 0.40, HardwareTier::RocmW7900d, "推导雅可比梯度 = 0");
    assert_eq!(eff_xhigh, Qwen4Effort::Xhigh);
    assert_eq!(tok_xhigh, 4096);

    let prof_12g = select_reasoning_profile_full(5, 0.40, HardwareTier::Local12g, "方案对比");
    assert_eq!(prof_12g.effort, Qwen4Effort::High);
    let payload_12g = build_tier_chat_request_payload(HardwareTier::Local12g, None, &[], &prof_12g);
    assert!(payload_12g.get("reasoning_effort").is_none());
    assert_eq!(
        payload_12g["chat_template_kwargs"]["enable_thinking"],
        json!(true)
    );

    let prof_rocm = select_reasoning_profile_full(4, 0.90, HardwareTier::RocmW7900d, "公式推导");
    let payload_rocm =
        build_tier_chat_request_payload(HardwareTier::RocmW7900d, None, &[], &prof_rocm);
    assert_eq!(payload_rocm["reasoning_effort"], json!("low"));
    assert_eq!(payload_rocm["custom_params"]["thinking_budget"], json!(512));
}

#[test]
fn sanitize_input_trailing_clause_and_delta_work() {
    let raw = "【开头】\n日期：2026-12-30\n一句话：专注图谱内核\n【状态】\n心情：平静\n【内容】先把 SGLang 门控协议对齐。";
    let (clean, meta) = sanitize_thinking_input_with_meta(raw);
    assert_eq!(clean, "先把 SGLang 门控协议对齐。");
    assert_eq!(meta.get("一句话").map(String::as_str), Some("专注图谱内核"));
    assert_eq!(meta.get("心情").map(String::as_str), Some("平静"));
    assert!(!meta.contains_key("日期"));
    assert_eq!(sanitize_thinking_input("自由写作无模板"), "自由写作无模板");

    assert!(is_incomplete_trailing_clause(
        "我们接下来重点探讨，包括如何借助"
    ));
    assert!(is_incomplete_trailing_clause("第一阶段已经验证，"));
    assert!(is_incomplete_trailing_clause("准备把核心状态迁移到"));
    assert!(is_incomplete_trailing_clause(
        "关于这个方向的边界条件和验证标准，我打算先核对："
    ));
    assert!(is_incomplete_trailing_clause("Next step to verify:"));
    assert!(!is_incomplete_trailing_clause("第一阶段已经完成验证。"));
    assert!(!is_incomplete_trailing_clause(""));

    assert_eq!(
        compute_text_delta("前缀文本", "前缀文本新增尾部"),
        "新增尾部"
    );
    assert_eq!(
        compute_text_delta("旧段落", "完全改写的新段落"),
        "完全改写的新段落"
    );
}

#[test]
fn zwj_emoji_evidence_slices_and_cycle_breaking() {
    let body = "思考👨‍👩‍👧‍👦图谱🏳️‍🌈架构选型采用本地 WAL 模式。";
    let ev = validate_evidence(Some(body), &json!("架构选型"), None).expect("locate quote");
    assert_eq!(ev["start"], json!(15));
    assert_eq!(ev["end"], json!(19));
    assert_eq!(ev["quote"], json!("架构选型"));
    assert!(verify_evidence_quote(body, 15, 19, "架构选型"));

    let zwj_ev = validate_evidence(
        Some(body),
        &json!({ "start": 0, "end": 99, "quote": "👨‍👩‍👧‍👦图谱🏳️‍🌈", "source_type": "diary_body" }),
        None,
    )
    .expect("relocated ZWJ quote");
    assert_eq!(zwj_ev["start"], json!(2));
    assert_eq!(zwj_ev["end"], json!(15));
    assert!(verify_evidence_quote(body, 2, 15, "👨‍👩‍👧‍👦图谱🏳️‍🌈"));

    assert!(validate_evidence(
        Some(body),
        &json!({ "start": 0, "end": 4, "quote": "不存在的幻觉引文", "source_type": "diary_body" }),
        None,
    )
    .is_none());

    let mut docs = BTreeMap::new();
    docs.insert(
        "doc_sglang".to_string(),
        "RadixAttention keeps prefix KV cache immutable.".to_string(),
    );
    let doc_ev = validate_evidence(
        Some(body),
        &json!({ "quote": "prefix KV cache immutable", "source_type": "inbox_doc", "source_id": "doc_sglang" }),
        Some(&docs),
    )
    .expect("inbox_doc evidence");
    assert_eq!(doc_ev["source_type"], json!("inbox_doc"));
    assert_eq!(doc_ev["start"], json!(21));
    assert_eq!(doc_ev["end"], json!(46));

    assert_eq!(clean_card_icon("👨‍👩‍👧‍👦 家庭"), "👨‍👩‍👧‍👦");
    assert_eq!(clean_card_icon("∑"), "∑");
    assert_eq!(clean_card_icon("A"), "");
    assert_eq!(clean_card_icon("议"), "");
    assert_eq!(clean_card_tag("【🚀 架构选型】"), "架构选型");
    assert_eq!(clean_card_tag("卡片"), "");
    assert_eq!(
        clean_latex_expression("$$\u{000c}rac{QK^T}{\\sqrt{d_k}} ≤ α$$"),
        "\\frac{QK^T}{\\sqrt{d_k}} \\le \\alpha"
    );
    assert_eq!(clean_latex_expression("\\frac{1}{2"), "");

    let cyclic = json!({
        "nodes": [
            { "id": "n_a", "kind": "issue", "label": "A", "parent_id": "n_c" },
            { "id": "n_b", "kind": "fact", "label": "B", "parent_id": "n_a" },
            { "id": "n_c", "kind": "fact", "label": "C", "parent_id": "n_b" },
            { "id": "n_d", "kind": "action", "label": "D", "parent_id": "n_a" },
        ],
        "edges": []
    });
    let norm = normalize_graph_state(&cyclic);
    let nodes = norm["nodes"].as_array().expect("nodes array");
    assert_eq!(nodes.iter().filter(|n| n["parent_id"].is_null()).count(), 1);
    let d_node = nodes.iter().find(|n| n["id"] == "n_d").expect("n_d");
    assert_eq!(d_node["parent_id"], json!("n_a"));
}

#[test]
fn radix_attention_checkpoint_prefix_bytes_never_mutate() {
    let pin1 = UnpinnedRagCandidate::new(
        "ref_01",
        "diary",
        "历史 WAL 调优",
        "SQLite WAL 下 checkpoint 宜异步触发",
        RagRelation::SimilarCase,
    )
    .pin("user-confirm-token-1", "2026-12-30T12:00:00Z")
    .expect("pin1");
    let pin2 = UnpinnedRagCandidate::new(
        "ref_02",
        "inbox_doc",
        "SGLang RadixAttention",
        "前缀树节点命中要求字节完全一致",
        RagRelation::ViewShift,
    )
    .pin("user-confirm-token-2", "2026-12-30T12:05:00Z")
    .expect("pin2");

    let g1 = json!({
        "nodes": [{ "id": "n1", "kind": "issue", "label": "实时思考引擎", "parent_id": null }],
        "edges": []
    });
    let ckpt1 = FrozenCheckpointBlock::commit(
        "ckpt_1",
        None,
        1,
        "开始设计实时思考引擎。",
        &g1,
        std::slice::from_ref(&pin1),
    );
    let ckpt1_bytes_before = ckpt1.frozen_payload_bytes().clone();
    let ckpt1_hash_before = ckpt1.payload_sha256().to_string();

    let g2 = apply_graph_op(
        &g1,
        &json!({ "op": "upsert_node", "id": "n2", "kind": "option", "label": "双模型协同", "parent_id": "n1" }),
    );
    let ckpt2 = FrozenCheckpointBlock::commit(
        "ckpt_2",
        Some("ckpt_1".to_string()),
        2,
        "引入 0.6B 零输出门控与 35B 主模型。",
        &g2,
        &[],
    );

    let msgs_turn2 = build_prefix_aligned_messages(
        "SYS_PROMPT",
        &[ckpt1.clone(), ckpt2.clone()],
        &[],
        "第三轮增量草稿",
        Some("偏好 Rust 强类型约束"),
    );

    let g3 = apply_graph_op(
        &g2,
        &json!({ "op": "upsert_node", "id": "n3", "kind": "pro", "label": "零前缀漂移", "parent_id": "n2" }),
    );
    let ckpt3 = FrozenCheckpointBlock::commit(
        "ckpt_3",
        Some("ckpt_2".to_string()),
        3,
        "第三轮增量草稿已落盘。",
        &g3,
        std::slice::from_ref(&pin2),
    );
    let msgs_turn3 = build_prefix_aligned_messages(
        "SYS_PROMPT",
        &[ckpt1.clone(), ckpt2, ckpt3],
        std::slice::from_ref(&pin2),
        "第四轮全新讨论与参考注入",
        Some("偏好 Rust 强类型约束"),
    );

    assert_eq!(ckpt1.frozen_payload_bytes(), &ckpt1_bytes_before);
    assert_eq!(ckpt1.payload_sha256(), ckpt1_hash_before);
    for i in 0..=4 {
        let b2 = canonical_json(&msgs_turn2[i]).expect("canonical turn2");
        let b3 = canonical_json(&msgs_turn3[i]).expect("canonical turn3");
        assert_eq!(b2, b3, "prefix message #{i} drifted across turns");
    }
    assert!(msgs_turn3
        .last()
        .and_then(|m| m["content"].as_str())
        .is_some_and(|c| c.contains("ref_02")));
}

#[test]
fn gate_questions_and_graph_choice_payload_match_sglang_schemas() {
    assert_eq!(GATE_QUESTION_SPECS.len(), 6);
    let gate_qs = build_sglang_gate_questions();
    assert_eq!(gate_qs.len(), 5);
    assert_eq!(gate_qs[0]["id"], json!("should_update"));
    assert_eq!(gate_qs[0]["type"], json!("yes_no"));
    assert_eq!(gate_qs[1]["id"], json!("thinking_move"));
    assert_eq!(gate_qs[1]["type"], json!("choice"));
    assert_eq!(gate_qs[2]["id"], json!("complexity"));
    assert_eq!(gate_qs[2]["type"], json!("score"));
    assert_eq!(gate_qs[2]["levels"].as_array().map(Vec::len), Some(5));
    assert_eq!(gate_qs[3]["id"], json!("need_rag"));
    assert_eq!(gate_qs[4]["id"], json!("topology"));
    assert!(find_gate_question_spec("entry_mode").is_some());

    let rec_qs = build_sglang_deletion_reconcile_questions(&[json!({
        "id": "n1", "kind": "option", "label": "方案 A",
        "evidence": { "start": 0, "end": 3, "quote": "方案 A" }
    })]);
    assert_eq!(rec_qs.len(), 1);
    assert_eq!(rec_qs[0]["id"], json!("keep_0"));

    let side_qs = build_sglang_sidecar_questions(&[SidecarCandidate::new(
        "r1",
        "diary",
        "d1",
        "过往选型",
        "曾对比过 SQLite 与 DuckDB",
        0.82,
    )]);
    assert_eq!(side_qs.len(), 2);
    assert_eq!(side_qs[0]["yes"], json!(SIDECAR_REL_YES_DESC));
    assert_eq!(side_qs[0]["no"], json!(SIDECAR_REL_NO_DESC));

    let choice_payload = build_sglang_graph_choice_payload(
        "Qwen/Qwen3-0.6B",
        &json!({ "z_key": 1, "a_topic": "选型" }),
        &[json!({
            "id": "pick_opt",
            "type": "choice",
            "instructions": "预判用户最终采纳路线：",
            "criteria": { "opt_a": "本地 SQLite", "opt_b": "远程服务" }
        })],
    );
    assert_eq!(choice_payload["model"], json!("Qwen/Qwen3-0.6B"));
    assert_eq!(
        choice_payload["input"],
        json!(r#"{"a_topic":"选型","z_key":1}"#)
    );

    let h_hold = evaluate_heuristic_gate(
        "我们已经确定核心架构。",
        "我们已经确定核心架构。包括如何借助",
        &json!({ "nodes": [{ "id": "n1" }], "edges": [] }),
        HardwareTier::Local12g,
    );
    assert!(!h_hold.should_update);

    let h_pass = evaluate_heuristic_gate(
        "",
        "本地推理准备对比方案 A 与方案 B，但是需要评估显存风险与延迟代价。",
        &json!({ "nodes": [], "edges": [] }),
        HardwareTier::RocmW7900d,
    );
    assert!(h_pass.should_update);
    assert_eq!(h_pass.topology, ThinkingTopology::TradeoffDecision);
}

#[test]
fn thinking_and_divergence_xgrammar_schemas_enforce_h1a_lean_contract() {
    use serde_json::Value;

    fn contains_key(v: &Value, key: &str) -> bool {
        match v {
            Value::Object(map) => {
                map.contains_key(key) || map.values().any(|child| contains_key(child, key))
            }
            Value::Array(arr) => arr.iter().any(|child| contains_key(child, key)),
            _ => false,
        }
    }

    let normal = build_thinking_response_format(false);
    assert_eq!(normal["type"], json!("json_schema"));
    assert_eq!(normal["json_schema"]["name"], json!("thinking_graph_ops"));
    assert_eq!(normal["json_schema"]["strict"], json!(true));
    assert!(
        !contains_key(&normal, "maxLength"),
        "H1-a lean schema must omit maxLength on 248K vocab"
    );
    let normal_variants = normal["json_schema"]["schema"]["properties"]["ops"]["items"]["oneOf"]
        .as_array()
        .expect("oneOf array");
    assert_eq!(normal_variants.len(), 5);
    assert_eq!(
        normal_variants[0]["properties"]["quote"],
        json!({ "type": "string", "minLength": 1 })
    );

    let reconcile = build_thinking_response_format(true);
    assert_eq!(
        reconcile["json_schema"]["name"],
        json!("thinking_graph_ops_reconcile")
    );
    assert!(!contains_key(&reconcile, "maxLength"));
    let rec_variants = reconcile["json_schema"]["schema"]["properties"]["ops"]["items"]["oneOf"]
        .as_array()
        .expect("oneOf array");
    assert_eq!(rec_variants.len(), 6);
    assert_eq!(
        rec_variants[5]["properties"]["op"]["const"],
        json!("remove_node")
    );
    assert_eq!(
        rec_variants[0]["properties"]["quote"],
        json!({ "type": ["string", "null"] })
    );

    let div = build_divergence_response_format(8);
    assert_eq!(
        div["json_schema"]["name"],
        json!("thinking_node_divergence_ops")
    );
    assert!(!contains_key(&div, "maxLength"));
    assert_eq!(
        div["json_schema"]["schema"]["properties"]["ops"]["minItems"],
        json!(1)
    );
    assert_eq!(
        div["json_schema"]["schema"]["properties"]["ops"]["maxItems"],
        json!(8)
    );
}

#[test]
fn tradeoff_signal_cosmetic_emoji_delta_and_live_context_prefix_invariance() {
    assert!(has_tradeoff_decision_signal("方案A vs 方案B 延迟风险权衡"));
    assert!(!has_tradeoff_decision_signal(
        "买了一杯美式咖啡，准备下午写代码。"
    ));

    assert!(is_whitespace_or_emoji_only_delta(
        "第一句完成。",
        "第一句完成。  🎉👨‍👩‍👧‍👦🏳️‍🌈1️⃣\n"
    ));
    assert!(!is_whitespace_or_emoji_only_delta("预算100元", "预算200元"));
    assert!(!is_whitespace_or_emoji_only_delta("公式 x", "公式 ⌊x⌋"));
    assert!(!is_whitespace_or_emoji_only_delta("上界 n", "上界 ⌈n⌉"));
    assert!(!is_whitespace_or_emoji_only_delta(
        "第一句完成。",
        "第一句完成。#1"
    ));
    assert!(!is_whitespace_or_emoji_only_delta(
        "第一句完成。",
        "第一句完成。新增内容"
    ));
    assert!(!is_whitespace_or_emoji_only_delta("", "🎉"));

    let g1 = json!({
        "nodes": [{ "id": "n1", "kind": "issue", "label": "核心议题", "parent_id": null }],
        "edges": []
    });
    let ckpt1 = FrozenCheckpointBlock::commit("ckpt_1", None, 1, "首轮正文", &g1, &[]);
    let ctx_a = LiveTurnContext {
        topology: Some("tradeoff_decision"),
        thinking_move: Some("weighing"),
        current_graph: None,
        deleted_text: None,
    };
    let ctx_b = LiveTurnContext {
        topology: Some("action_breakdown"),
        thinking_move: Some("concluding"),
        current_graph: None,
        deleted_text: Some("删掉的一句话"),
    };
    let msgs_a = build_prefix_aligned_messages_with_context(
        "",
        std::slice::from_ref(&ckpt1),
        &[],
        "新增增量 A",
        Some("画像"),
        &ctx_a,
    );
    let msgs_b = build_prefix_aligned_messages_with_context(
        "",
        std::slice::from_ref(&ckpt1),
        &[],
        "新增增量 B",
        Some("画像"),
        &ctx_b,
    );
    // System prompt + frozen checkpoint pair MUST remain byte-identical across turns.
    for idx in 0..=2 {
        assert_eq!(msgs_a[idx], msgs_b[idx]);
    }
    assert!(msgs_a[0]["content"]
        .as_str()
        .is_some_and(|s| s.contains("upsert_node") && s.contains("ai_review")));
    assert!(msgs_b[3]["content"]
        .as_str()
        .is_some_and(|s| s.contains("删掉的一句话") && s.contains("action_breakdown")));
}

#[test]
fn coalescer_preserves_evidence_free_and_non_body_ops_while_merging_clause_extension() {
    use crate::ClauseContinuationCoalescer;

    let body = "采用 Tokio 异步调度，确保低延迟。";
    let mut coalescer = ClauseContinuationCoalescer::new(body);
    let working = json!({
        "nodes": [{
            "id": "n1",
            "kind": "fact",
            "label": "采用 Tokio",
            "parent_id": null,
            "origin": "body",
            "evidence": { "start": 0, "end": 8, "quote": "采用 Tokio", "source_type": "diary_body" }
        }],
        "edges": []
    });

    // 1. Evidence-free upsert_node must pass through rather than being dropped.
    let no_ev = json!({
        "op": "upsert_node",
        "id": "n_free",
        "kind": "fact",
        "label": "无引文事实",
        "parent_id": null,
        "origin": "body"
    });
    assert_eq!(coalescer.process(&no_ev, &working), Some(no_ev));

    // 2. Adjacent unpunctuated continuation merges in-place onto `n1` and remaps children.
    let ext = json!({
        "op": "upsert_node",
        "id": "n_ext",
        "kind": "fact",
        "label": "采用 Tokio 异步调度",
        "parent_id": null,
        "origin": "body",
        "evidence": { "start": 9, "end": 13, "quote": "异步调度", "source_type": "diary_body" }
    });
    let merged = coalescer.process(&ext, &working).expect("merged op");
    assert_eq!(merged["id"], json!("n1"));
    assert_eq!(merged["evidence"]["quote"], json!("采用 Tokio 异步调度"));
    assert_eq!(merged["evidence"]["source_type"], json!("diary_body"));

    let child = json!({
        "op": "upsert_node",
        "id": "n_child",
        "kind": "pro",
        "label": "低延迟",
        "parent_id": "n_ext",
        "origin": "body"
    });
    let remapped_child = coalescer.process(&child, &working).expect("remapped child");
    assert_eq!(remapped_child["parent_id"], json!("n1"));
}

#[test]
fn derive_first_board_title_sanitizes_prefix_punctuation_and_falls_back_to_root_issue() {
    use crate::{clean_auto_board_title, derive_first_board_title};

    assert_eq!(
        clean_auto_board_title("核心议题：Rust 异步调度选型。"),
        Some("Rust 异步调度选型".to_string())
    );
    assert_eq!(clean_auto_board_title("未命名思考画板"), None);

    let g = json!({
        "nodes": [
            { "id": "n1", "kind": "issue", "label": "主题：本地双模型低延迟优化！", "parent_id": null },
            { "id": "n2", "kind": "fact", "label": "次级事实", "parent_id": "n1" }
        ],
        "edges": []
    });
    assert_eq!(
        derive_first_board_title(Some("  待解议题: 精简 XGrammar 加速方案； "), &g),
        Some("精简 XGrammar 加速方案".to_string())
    );
    assert_eq!(
        derive_first_board_title(None, &g),
        Some("本地双模型低延迟优化".to_string())
    );
}
