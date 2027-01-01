//! Async unit tests for `:30001` `gate_client` payload purity & fallback and `mock_engine`
//! deterministic IBIS graph ops, Unicode code-point `evidence` verification, and divergence.

use std::collections::{BTreeMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::Duration;

use pensieve_domain::{verify_evidence_quote, CardKind, NodeOrigin, NodeStage, Qwen4Effort};
use serde_json::{json, Value};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpListener;
use tokio_util::sync::CancellationToken;

use crate::gate_client::{
    build_graph_choice_request, build_standard_gate_questions, parse_choice_probabilities,
    validate_gateway_cli_flags, DecisionGateClient, DecisionGateConfig, DecisionGatewayRequest,
    GateFallbackReason, GateOutcome,
};
use crate::mock_engine::{
    DivergeMode, DivergeRequest, ExistingGraphNode, MockGraphOp, MockThinkingEngine,
};

async fn read_raw_http_body(stream: &mut tokio::net::TcpStream) -> Value {
    let mut buf = Vec::with_capacity(4096);
    let mut tmp = [0u8; 2048];
    let header_end = loop {
        let n = stream.read(&mut tmp).await.expect("read");
        assert!(n > 0);
        buf.extend_from_slice(&tmp[..n]);
        if let Some(pos) = buf.windows(4).position(|w| w == b"\r\n\r\n") {
            break pos + 4;
        }
    };
    let head = String::from_utf8_lossy(&buf[..header_end]);
    let len = head
        .lines()
        .find_map(|l| {
            let (k, v) = l.split_once(':')?;
            k.trim()
                .eq_ignore_ascii_case("content-length")
                .then(|| v.trim().parse::<usize>().ok())
                .flatten()
        })
        .unwrap_or(0);
    while buf.len() < header_end + len {
        let n = stream.read(&mut tmp).await.expect("read body");
        if n == 0 {
            break;
        }
        buf.extend_from_slice(&tmp[..n]);
    }
    serde_json::from_slice(&buf[header_end..header_end + len]).expect("valid json body")
}

#[tokio::test]
async fn decision_gateway_30001_enforces_payload_purity_and_graceful_fallback() {
    assert!(
        validate_gateway_cli_flags(&["--port", "30001", "--mem-fraction-static", "0.08"]).is_ok()
    );
    for forbidden in ["--enable-mis", "--dllm-algorithm=foo", "--chat-template"] {
        assert!(validate_gateway_cli_flags(&["--port", "30001", forbidden]).is_err());
    }

    let dirty_val = json!({
        "model": "Qwen/Qwen3-0.6B",
        "input": "当前思考",
        "questions": build_standard_gate_questions(),
        "enable_mis": true,
        "dllm_algorithm": "block",
        "chat_template": "custom",
        "chat_template_kwargs": {"enable_thinking": true},
        "reasoning_effort": "low",
        "custom_params": {"thinking_budget": 512}
    });
    assert!(serde_json::from_value::<DecisionGatewayRequest>(dirty_val.clone()).is_err());

    let listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let addr = listener.local_addr().expect("addr");
    let captured: Arc<Mutex<Option<Value>>> = Arc::new(Mutex::new(None));
    let captured_clone = Arc::clone(&captured);

    let gate_server = tokio::spawn(async move {
        let (mut sock, _) = listener.accept().await.expect("accept");
        let wire_json = read_raw_http_body(&mut sock).await;
        *captured_clone.lock().expect("lock") = Some(wire_json);
        let reply = r#"{"answers":{"should_update":{"value":"yes","confidence":0.94}}}"#;
        let resp = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
            reply.len(),
            reply
        );
        sock.write_all(resp.as_bytes()).await.expect("write");
    });

    let gate = DecisionGateClient::new(DecisionGateConfig {
        base_url: format!("http://{addr}"),
        timeout: Duration::from_millis(500),
        cooldown: Duration::from_secs(5),
        ..DecisionGateConfig::default()
    })
    .expect("gate client");

    let outcome = gate
        .evaluate_questions(&dirty_val, &CancellationToken::new())
        .await
        .expect("evaluate_questions");
    assert!(!outcome.is_fallback());
    assert_eq!(
        outcome.decisions_data().expect("data")["answers"]["should_update"]["value"],
        json!("yes")
    );
    gate_server.await.expect("join");

    let wire = captured.lock().expect("lock").clone().expect("captured");
    let keys: HashSet<&str> = wire
        .as_object()
        .expect("obj")
        .keys()
        .map(String::as_str)
        .collect();
    assert_eq!(keys, HashSet::from(["model", "input", "questions"]));

    let choice_req = build_graph_choice_request(
        "Qwen/Qwen3-0.6B",
        &json!({"z": 1, "a": "状态🙂"}),
        "q_opt",
        "选哪个方案？",
        &[
            ("opt_a".to_owned(), "方案 A".to_owned()),
            ("opt_b".to_owned(), "方案 B".to_owned()),
        ],
    )
    .expect("choice req");
    assert_eq!(choice_req.input, r#"{"a":"状态🙂","z":1}"#);
    let probs = parse_choice_probabilities(
        &json!({"probabilities": {"opt_a": 3.0, "opt_b": 1.0}}),
        &["opt_a".to_owned(), "opt_b".to_owned()],
    )
    .expect("probs");
    assert!((probs["opt_a"] - 0.75).abs() < 1e-9);

    // Unreachable :30001 -> FallbackHeuristic::Unreachable, then CooldownShortCircuit
    let closed = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let closed_addr = closed.local_addr().expect("addr");
    drop(closed);

    let offline_gate = DecisionGateClient::new(DecisionGateConfig {
        base_url: format!("http://{closed_addr}"),
        timeout: Duration::from_millis(120),
        cooldown: Duration::from_secs(30),
        ..DecisionGateConfig::default()
    })
    .expect("offline gate");

    let fb1 = offline_gate
        .evaluate_questions(&dirty_val, &CancellationToken::new())
        .await
        .expect("graceful fallback");
    assert!(matches!(
        fb1,
        GateOutcome::FallbackHeuristic {
            reason: GateFallbackReason::Unreachable,
            ..
        }
    ));

    let fb2 = offline_gate
        .evaluate_questions(&dirty_val, &CancellationToken::new())
        .await
        .expect("cooldown fallback");
    assert!(matches!(
        fb2,
        GateOutcome::FallbackHeuristic {
            reason: GateFallbackReason::CooldownShortCircuit,
            ..
        }
    ));

    // Stalled :30001 -> fast timeout fallback
    let stall_gate_listener = TcpListener::bind("127.0.0.1:0").await.expect("bind");
    let stall_gate_addr = stall_gate_listener.local_addr().expect("addr");
    let stall_gate_task = tokio::spawn(async move {
        if let Ok((mut sock, _)) = stall_gate_listener.accept().await {
            let _ = read_raw_http_body(&mut sock).await;
            tokio::time::sleep(Duration::from_secs(5)).await;
        }
    });
    let slow_gate = DecisionGateClient::new(DecisionGateConfig {
        base_url: format!("http://{stall_gate_addr}"),
        timeout: Duration::from_millis(50),
        cooldown: Duration::from_secs(5),
        ..DecisionGateConfig::default()
    })
    .expect("slow gate");
    let fb_timeout = slow_gate
        .evaluate_questions(&dirty_val, &CancellationToken::new())
        .await
        .expect("timeout fallback");
    assert!(matches!(
        fb_timeout,
        GateOutcome::FallbackHeuristic {
            reason: GateFallbackReason::Timeout,
            ..
        }
    ));
    stall_gate_task.abort();
}

#[tokio::test]
async fn mock_thinking_engine_deterministic_ibis_unicode_evidence_and_divergence() {
    let engine = MockThinkingEngine::default();
    let diary = concat!(
        "今天排查双模型流式图谱👨‍👩‍👧‍👦延迟选型。",
        "本地 SGLang 驻留显存上限 12GB 🏳️‍🌈。",
        "备选方案 A 采用 4B 直出或者方案 B 走 35B 思考。",
        "我的判断是：优先启用 RadixAttention 固化前缀以稳定首卡延迟。",
        "晚上打算跑通端到端离线回归测试。"
    );

    let ops_first = engine.generate_body_ops(diary, &[], None);
    let ops_second = engine.generate_body_ops(diary, &[], None);
    assert_eq!(
        ops_first, ops_second,
        "MockThinkingEngine must be 100% deterministic"
    );

    let mut seen_kinds = HashSet::new();
    for op in &ops_first {
        if let MockGraphOp::UpsertNode {
            kind,
            evidence,
            ai_review,
            insert_skeleton,
            ..
        } = op
        {
            seen_kinds.insert(*kind);
            if *kind == CardKind::GhostQuestion {
                assert!(evidence.is_none());
                assert!(insert_skeleton
                    .as_deref()
                    .map(|s| s.ends_with('：'))
                    .unwrap_or(false));
            } else {
                let ev = evidence.as_ref().expect("solid node must carry evidence");
                assert!(
                    ev.verify(diary) && verify_evidence_quote(diary, ev.start, ev.end, &ev.quote),
                    "evidence slice {ev:?} failed Unicode code-point verification"
                );
            }
            if *kind == CardKind::Conclusion {
                assert!(ai_review.as_deref().map(|s| !s.is_empty()).unwrap_or(false));
            }
        }
    }

    for required in [
        CardKind::Issue,
        CardKind::Fact,
        CardKind::Option,
        CardKind::Conclusion,
        CardKind::Action,
        CardKind::GhostQuestion,
    ] {
        assert!(
            seen_kinds.contains(&required),
            "missing card kind {required:?}"
        );
    }

    let div_req = DivergeRequest {
        target_node_id: "n_root".to_owned(),
        target_kind: CardKind::Issue,
        target_label: "流式图谱延迟选型".to_owned(),
        mode: DivergeMode::BroadExplore,
        user_prompt: String::new(),
        default_stage: NodeStage::Candidate,
        max_cards: 3,
        reference_chunks: Vec::new(),
    };
    let div_ops_1 = engine.diverge_node(&div_req);
    let div_ops_2 = engine.diverge_node(&div_req);
    assert_eq!(div_ops_1, div_ops_2);
    assert!(!div_ops_1.is_empty());

    // Reference-grounded mock divergence attaches verified inbox_doc evidence + ref_doc_ids
    let ref_div = engine.diverge_node(&DivergeRequest {
        target_node_id: "src_doc1".to_owned(),
        target_kind: CardKind::Source,
        target_label: "本地轻量化向量检索方案".to_owned(),
        mode: DivergeMode::DrillDown,
        user_prompt: String::new(),
        default_stage: NodeStage::Candidate,
        max_cards: 2,
        reference_chunks: vec![crate::MockReferenceChunk {
            doc_id: "src-123".to_owned(),
            doc_title: "本地轻量化向量检索方案".to_owned(),
            chunk_id: "chk-1".to_owned(),
            heading: "零显存语义检索".to_owned(),
            char_start: 10,
            char_end: 60,
            chunk_text: "使用 CPU 上的 INT8 ONNX 中文向量模型对分块文献做离线语义召回。".to_owned(),
        }],
    });
    assert!(ref_div.iter().any(|op| matches!(
        op,
        MockGraphOp::UpsertNode {
            origin: NodeOrigin::Reference,
            evidence: Some(ev),
            ref_doc_ids,
            ..
        } if ev.source_type.as_deref() == Some("inbox_doc")
            && ev.source_id.as_deref() == Some("src-123")
            && ref_doc_ids.iter().any(|d| d == "src-123")
    )));

    // Risk sentence mentioning "快" classifies as Con (not Pro)
    let risk_ops = engine.generate_body_ops(
        "核心议题：镜头导读节奏。\n风险是镜头切换太快容易晃眼。",
        &[],
        None,
    );
    assert!(risk_ops.iter().any(|op| matches!(
        op,
        MockGraphOp::UpsertNode {
            kind: CardKind::Con,
            label,
            ..
        } if label.contains("镜头切换太快")
    )));

    let existing = vec![
        ExistingGraphNode {
            id: "n_body_old".to_owned(),
            kind: CardKind::Fact,
            label: "已删除的旧正文事实".to_owned(),
            parent_id: Some("n_root".to_owned()),
            origin: NodeOrigin::Body,
            stage: NodeStage::Committed,
            evidence: None,
            insert_skeleton: None,
        },
        ExistingGraphNode {
            id: "d_ai_keep".to_owned(),
            kind: CardKind::Option,
            label: "已删除的旧正文事实".to_owned(),
            parent_id: Some("n_root".to_owned()),
            origin: NodeOrigin::AiDiverged,
            stage: NodeStage::Candidate,
            evidence: None,
            insert_skeleton: None,
        },
    ];
    let pruned_ops =
        engine.generate_body_ops("全新的正文议题。", &existing, Some("已删除的旧正文事实"));
    assert!(pruned_ops.contains(&MockGraphOp::RemoveNode {
        id: "n_body_old".to_owned()
    }));
    assert!(!pruned_ops.contains(&MockGraphOp::RemoveNode {
        id: "d_ai_keep".to_owned()
    }));

    let gate_dec = engine.evaluate_turn(diary, "", false);
    assert!(gate_dec.should_update);
    assert!(matches!(
        gate_dec.effort,
        Qwen4Effort::Off | Qwen4Effort::Low | Qwen4Effort::High | Qwen4Effort::Xhigh
    ));
    let pred = engine
        .predict_graph_choice(
            "q1",
            &["opt_a".to_owned(), "opt_b".to_owned()],
            &BTreeMap::from([("opt_a".to_owned(), 2), ("opt_b".to_owned(), -1)]),
        )
        .expect("choice prediction");
    assert_eq!(pred.predicted_option_id, "opt_a");
}

#[test]
fn mock_first_sentence_conclusion_emits_dec_with_ai_review() {
    let engine = MockThinkingEngine::default();
    let diary = concat!(
        "我们推翻单机方案，改用全云端 Postgres 集群替代本地 SQLite。\n\n",
        "关于存储引擎最终拍板，我的判断是：放弃本地 SQLite 方案，一期直接上全云端托管 Postgres 集群并开启多活只读副本。"
    );

    let ops = engine.generate_body_ops(diary, &[], None);
    let second_root = ops
        .iter()
        .find_map(|op| match op {
            MockGraphOp::UpsertNode {
                id,
                kind,
                tag,
                label,
                parent_id,
                evidence,
                ai_review,
                ..
            } if label.contains("关于存储引擎最终拍板") => {
                Some((id, *kind, tag.as_str(), parent_id.as_deref(), evidence, ai_review.as_deref()))
            }
            _ => None,
        })
        .expect("second paragraph root card must exist");

    assert_eq!(second_root.1, CardKind::Conclusion);
    assert_eq!(second_root.2, "核心主张");
    assert_eq!(second_root.3, None);
    assert!(second_root.0.starts_with("n_conclusion_"));
    assert!(
        second_root.5.is_some_and(|r| !r.trim().is_empty()),
        "conclusion root must carry non-empty ai_review"
    );
    let ev = second_root.4.as_ref().expect("evidence must exist");
    assert!(ev.verify(diary));

    // Single-paragraph opening conclusion also classifies as Conclusion with ai_review
    let single = "我的判断是：一期优先保留本地 SQLite 降低运维复杂度。";
    let single_ops = engine.generate_body_ops(single, &[], None);
    let first_node = single_ops
        .iter()
        .find_map(|op| match op {
            MockGraphOp::UpsertNode {
                kind, ai_review, parent_id, ..
            } if *kind != CardKind::GhostQuestion => Some((*kind, ai_review.as_deref(), parent_id.as_deref())),
            _ => None,
        })
        .expect("first node");
    assert_eq!(first_node.0, CardKind::Conclusion);
    assert!(first_node.1.is_some_and(|r| !r.trim().is_empty()));
    assert_eq!(first_node.2, None);
}

#[test]
fn mock_second_paragraph_followup_attaches_to_own_para_root_and_last_option() {
    let engine = MockThinkingEngine::default();
    let para1 = "我们推翻单机方案，改用全云端 Postgres 集群替代本地 SQLite。";
    let para2_line1 = "关于存储引擎最终拍板的背景与前提条件梳理。";
    let para2_line2 =
        "我的判断是：综合跨端强一致与运维成本，最终选择全云端 Postgres 集群作为主存储。";
    let initial_body = format!("{para1}\n\n{para2_line1}");
    let updated_body = format!("{para1}\n\n{para2_line1}\n{para2_line2}");

    let p1_len = para1.chars().count();
    let p2_l1_start = p1_len + 2;
    let p2_l1_quote = para2_line1.trim_end_matches('。');
    let p2_l1_end = p2_l1_start + p2_l1_quote.chars().count();
    let p1_quote = para1.trim_end_matches('。');

    let existing = vec![
        ExistingGraphNode {
            id: "n_root".to_owned(),
            kind: CardKind::Issue,
            label: p1_quote.to_owned(),
            parent_id: None,
            origin: NodeOrigin::Body,
            stage: NodeStage::Committed,
            evidence: Some(crate::EvidenceSpan {
                start: 0,
                end: p1_quote.chars().count(),
                quote: p1_quote.to_owned(),
                source_type: Some("diary_body".to_owned()),
                source_id: None,
                chunk_id: None,
            }),
            insert_skeleton: None,
        },
        ExistingGraphNode {
            id: "n_root_b38ee3".to_owned(),
            kind: CardKind::Issue,
            label: p2_l1_quote.to_owned(),
            parent_id: None,
            origin: NodeOrigin::Body,
            stage: NodeStage::Committed,
            evidence: Some(crate::EvidenceSpan {
                start: p2_l1_start,
                end: p2_l1_end,
                quote: p2_l1_quote.to_owned(),
                source_type: Some("diary_body".to_owned()),
                source_id: None,
                chunk_id: None,
            }),
            insert_skeleton: None,
        },
    ];
    assert!(existing[1].evidence.as_ref().unwrap().verify(&initial_body));

    let ops = engine.generate_body_ops(&updated_body, &existing, None);
    let conclusion_op = ops
        .iter()
        .find_map(|op| match op {
            MockGraphOp::UpsertNode {
                id,
                kind: CardKind::Conclusion,
                parent_id,
                label,
                ..
            } if label.contains("综合跨端强一致") => Some((id.as_str(), parent_id.as_deref())),
            _ => None,
        })
        .expect("conclusion card for second paragraph follow-up");

    assert_eq!(
        conclusion_op.1,
        Some("n_root_b38ee3"),
        "follow-up conclusion in paragraph 2 must attach to paragraph 2 root, not n_root"
    );
    assert!(ops.iter().any(|op| matches!(
        op,
        MockGraphOp::UpsertEdge { from, to, .. }
            if from == "n_root_b38ee3" && to == conclusion_op.0
    )));

    // Existing option in paragraph 2 also anchors a subsequent risk (Con) card.
    let para2_opt = "备选方案：保留本地 SQLite 副本并做增量异步同步。";
    let para2_con = "但是异步同步存在跨端冲突合并的风险。";
    let with_opt_body = format!("{para1}\n\n{para2_line1}\n{para2_opt}\n{para2_con}");
    let opt_start = p2_l1_start + para2_line1.chars().count() + 1;
    let opt_quote = para2_opt.trim_end_matches('。');
    let mut existing_with_opt = existing;
    existing_with_opt.push(ExistingGraphNode {
        id: "n_option_p2".to_owned(),
        kind: CardKind::Option,
        label: opt_quote.to_owned(),
        parent_id: Some("n_root_b38ee3".to_owned()),
        origin: NodeOrigin::Body,
        stage: NodeStage::Committed,
        evidence: Some(crate::EvidenceSpan {
            start: opt_start,
            end: opt_start + opt_quote.chars().count(),
            quote: opt_quote.to_owned(),
            source_type: Some("diary_body".to_owned()),
            source_id: None,
            chunk_id: None,
        }),
        insert_skeleton: None,
    });
    let con_ops = engine.generate_body_ops(&with_opt_body, &existing_with_opt, None);
    let con_parent = con_ops.iter().find_map(|op| match op {
        MockGraphOp::UpsertNode {
            kind: CardKind::Con,
            parent_id,
            label,
            ..
        } if label.contains("跨端冲突合并") => parent_id.as_deref(),
        _ => None,
    });
    assert_eq!(con_parent, Some("n_option_p2"));
}

#[test]
fn mock_cross_cell_verbatim_duplicate_generates_independent_cards_and_own_root() {
    let engine = MockThinkingEngine::default();
    let cell1 = "核心议题：是否将本地缓存迁移至 SQLite WAL 模式？核心约束是单次写入延迟必须低于 5ms，且绝不能丢失未落盘数据。";
    let ops1 = engine.generate_body_ops(cell1, &[], None);
    let existing_cell1: Vec<ExistingGraphNode> = ops1
        .iter()
        .filter_map(|op| match op {
            MockGraphOp::UpsertNode {
                id,
                kind,
                label,
                parent_id,
                origin,
                stage,
                evidence,
                insert_skeleton,
                ..
            } => Some(ExistingGraphNode {
                id: id.clone(),
                kind: *kind,
                label: label.clone(),
                parent_id: parent_id.clone(),
                origin: *origin,
                stage: *stage,
                evidence: evidence.as_deref().cloned(),
                insert_skeleton: insert_skeleton.clone(),
            }),
            _ => None,
        })
        .collect();
    assert!(existing_cell1.len() >= 2);

    // Full verbatim duplicate in cell 2 (separated by blank line) must still generate independent cards in cell 2's span
    let full_dup_body = format!("{cell1}\n\n{cell1}");
    let cell2_cp_start = cell1.chars().count() + 2;
    let ops_dup = engine.generate_body_ops(&full_dup_body, &existing_cell1, None);
    let cell2_solid: Vec<(&str, Option<&str>, usize, usize)> = ops_dup
        .iter()
        .filter_map(|op| match op {
            MockGraphOp::UpsertNode {
                id,
                kind,
                parent_id,
                evidence: Some(ev),
                ..
            } if *kind != CardKind::GhostQuestion => {
                Some((id.as_str(), parent_id.as_deref(), ev.start, ev.end))
            }
            _ => None,
        })
        .collect();
    assert_eq!(
        cell2_solid.len(),
        2,
        "verbatim duplicate cell must produce 2 independent cards, got {cell2_solid:?}"
    );
    assert!(cell2_solid.iter().all(|(_, _, s, _)| *s >= cell2_cp_start));
    let cell2_root_id = cell2_solid[0].0;
    assert_eq!(cell2_solid[0].1, None, "cell 2 first sentence must be its own root");
    assert_eq!(
        cell2_solid[1].1,
        Some(cell2_root_id),
        "cell 2 second sentence must attach to cell 2 root, not cell 1 n_root"
    );
    assert_ne!(cell2_root_id, "n_root");

    // Partial duplicate: cell 2 shares identical opener with cell 1 + new second sentence
    let cell2_partial = "核心议题：是否将本地缓存迁移至 SQLite WAL 模式？补充决定：必须开启 synchronous=NORMAL 以防损坏。";
    let partial_body = format!("{cell1}\n\n{cell2_partial}");
    let ops_partial = engine.generate_body_ops(&partial_body, &existing_cell1, None);
    let partial_solid: Vec<(&str, Option<&str>, usize)> = ops_partial
        .iter()
        .filter_map(|op| match op {
            MockGraphOp::UpsertNode {
                id,
                kind,
                parent_id,
                evidence: Some(ev),
                ..
            } if *kind != CardKind::GhostQuestion => {
                Some((id.as_str(), parent_id.as_deref(), ev.start))
            }
            _ => None,
        })
        .collect();
    assert_eq!(partial_solid.len(), 2, "partial duplicate cell must emit both opener and follow-up");
    assert_ne!(partial_solid[0].0, "n_root");
    assert_eq!(partial_solid[1].1, Some(partial_solid[0].0));
}

#[test]
fn mock_rewrite_or_prepend_cell1_never_hijacks_later_cell_root() {
    let engine = MockThinkingEngine::default();
    let cell1 = "🚀👨‍💻🛠️✨👨‍👩‍👧‍👦";
    let cell4 = "[P0] 首屏渲染延迟必须稳定压到 200ms 以内。\n[0, 1] 实验组与对照组的流量配比维持均衡。\n[2027] 建议明年第一季度完成全量灰度上线。";
    let initial = format!("{cell1}\n\n\n\n   \n\n{cell4}");
    let ops1 = engine.generate_body_ops(&initial, &[], None);
    let existing: Vec<ExistingGraphNode> = ops1
        .iter()
        .filter_map(|op| match op {
            MockGraphOp::UpsertNode {
                id,
                kind,
                label,
                parent_id,
                origin,
                stage,
                evidence,
                insert_skeleton,
                ..
            } => Some(ExistingGraphNode {
                id: id.clone(),
                kind: *kind,
                label: label.clone(),
                parent_id: parent_id.clone(),
                origin: *origin,
                stage: *stage,
                evidence: evidence.as_deref().cloned(),
                insert_skeleton: insert_skeleton.clone(),
            }),
            _ => None,
        })
        .collect();
    let cell4_root = existing
        .iter()
        .find(|n| n.label.starts_with("[P0]"))
        .expect("cell 4 [P0] root");
    let cell4_root_id = cell4_root.id.clone();

    // Rewrite cell 1 completely: old cell 1 n_root deleted, cell 4 root MUST NOT be overwritten
    let rewritten_cell1 = "✨👨‍👩‍👧‍👦\n保留一行文字并删掉部分复合表情。";
    let rewritten = format!("{rewritten_cell1}\n\n\n\n   \n\n{cell4}");
    let ops_rw = engine.generate_body_ops(&rewritten, &existing, Some(cell1));
    for op in &ops_rw {
        if let MockGraphOp::UpsertNode { id, label, .. } = op {
            assert_ne!(
                id, &cell4_root_id,
                "rewriting cell 1 must NEVER overwrite cell 4 root {cell4_root_id} with {label:?}"
            );
        }
    }
    assert!(
        ops_rw.iter().any(|op| matches!(
            op,
            MockGraphOp::UpsertNode { label, .. } if label.contains("保留一行文字")
        )),
        "rewritten cell 1 content must still produce cards"
    );
}

#[test]
fn mock_life_essay_stays_gentle_fact_without_conclusion_review_or_ghost() {
    let engine = MockThinkingEngine::default();
    let essay1 = "傍晚沿着河岸散步半小时，秋风吹得很舒服，天边云层很薄，整个人放空了一会儿，感觉肩颈也松下来了。";
    let ops1 = engine.generate_body_ops(essay1, &[], None);
    let solid1: Vec<_> = ops1
        .iter()
        .filter_map(|op| match op {
            MockGraphOp::UpsertNode {
                kind,
                tag,
                parent_id,
                ai_review,
                ..
            } => Some((*kind, tag.as_str(), parent_id.as_deref(), ai_review.as_deref())),
            _ => None,
        })
        .collect();
    assert_eq!(solid1.len(), 1, "pure life essay must not spawn ghost_question: {solid1:?}");
    assert_eq!(solid1[0].0, CardKind::Fact);
    assert_eq!(solid1[0].1, "日常随笔");
    assert_eq!(solid1[0].2, None);
    assert_eq!(solid1[0].3, None);

    let essay2 = "今天秋风很凉爽，沿着湖边散步半小时后放空了许多。我觉得这样不赶时间地散步真的很舒服，我的建议是周末多留点时间去公园晒太阳。";
    let ops2 = engine.generate_body_ops(essay2, &[], None);
    for op in &ops2 {
        if let MockGraphOp::UpsertNode {
            kind, ai_review, ..
        } = op
        {
            assert_eq!(
                *kind,
                CardKind::Fact,
                "life essay must never become issue/conclusion/ghost: {op:?}"
            );
            assert!(ai_review.is_none(), "life essay must never trigger ai_review");
        }
    }
}

#[test]
fn mock_math_formula_emits_formula_kind_with_clean_latex_and_no_half_macro_label() {
    let engine = MockThinkingEngine::default();
    let text = concat!(
        "梯度裁剪与注意力缩放推导如下。\n",
        "$$\\operatorname{Attention}(Q,K,V)=\\operatorname{softmax}\\left(\\frac{QK^T}{\\sqrt{d_k}}\\right)V \\le \\mathcal{L}_{\\max}$$\n",
        "简单质能方程 E = mc^2 验证通过。"
    );
    let ops = engine.generate_body_ops(text, &[], None);
    let formulas: Vec<(&str, Option<&str>)> = ops
        .iter()
        .filter_map(|op| match op {
            MockGraphOp::UpsertNode {
                kind: CardKind::Formula,
                label,
                latex,
                ..
            } => Some((label.as_str(), latex.as_deref())),
            _ => None,
        })
        .collect();
    assert!(
        formulas.len() >= 2,
        "expected >=2 formula cards for explicit $$...$$ and E = mc^2, got {ops:?}"
    );
    for (lbl, lx) in &formulas {
        assert!(lx.is_some_and(|s| !s.is_empty() && !s.contains("$$")), "clean latex required: {lx:?}");
        assert!(!lbl.contains("$$"), "label must not expose raw $$ delimiters: {lbl:?}");
        assert!(!lbl.ends_with('\\') && !lbl.contains("\\opera") && !lbl.contains("\\sqrt{"), "label must not contain half-sliced LaTeX macros: {lbl:?}");
    }
}

#[test]
fn mock_in_place_continuation_does_not_spawn_duplicate_ghost_question() {
    let engine = MockThinkingEngine::default();
    let half = "关于高并发读写瓶颈，我们打算在下一阶段先通过";
    let full = "关于高并发读写瓶颈，我们打算在下一阶段先通过异步批量队列与连接池复用把 P99 延迟压到 30ms 以内。";
    let existing = vec![
        ExistingGraphNode {
            id: "n_root".to_owned(),
            kind: CardKind::Issue,
            label: half.to_owned(),
            parent_id: None,
            origin: NodeOrigin::Body,
            stage: NodeStage::Committed,
            evidence: Some(crate::EvidenceSpan {
                start: 0,
                end: half.chars().count(),
                quote: half.to_owned(),
                source_type: Some("diary_body".to_owned()),
                source_id: None,
                chunk_id: None,
            }),
            insert_skeleton: None,
        },
        ExistingGraphNode {
            id: "g_111111".to_owned(),
            kind: CardKind::GhostQuestion,
            label: "待思考：这个方向最容易忽略的边界条件或验证指标是什么？".to_owned(),
            parent_id: Some("n_root".to_owned()),
            origin: NodeOrigin::Body,
            stage: NodeStage::Committed,
            evidence: None,
            insert_skeleton: None,
        },
    ];
    let ops = engine.generate_body_ops(full, &existing, None);
    let ghost_ops: Vec<_> = ops
        .iter()
        .filter(|op| matches!(op, MockGraphOp::UpsertNode { kind: CardKind::GhostQuestion, .. }))
        .collect();
    assert!(
        ghost_ops.is_empty(),
        "in-place continuation with existing ghost must not spawn duplicate ghost_question: {ghost_ops:?}"
    );
}

#[test]
fn mock_unanswered_ghost_skeleton_is_ignored_and_promoted_topic_is_not_reasked() {
    let engine = MockThinkingEngine::default();
    let cell1 = "今天在评估缓存淘汰策略，到底选 LRU 还是 W-TinyLFU？我的判断是：先用 W-TinyLFU 保证热点命中率，但内存预算受限时它的统计维护开销还要验证。";
    let ops1 = engine.generate_body_ops(cell1, &[], None);
    let existing: Vec<ExistingGraphNode> = ops1
        .iter()
        .filter_map(|op| match op {
            MockGraphOp::UpsertNode {
                id,
                kind,
                label,
                parent_id,
                origin,
                stage,
                evidence,
                insert_skeleton,
                ..
            } => Some(ExistingGraphNode {
                id: id.clone(),
                kind: *kind,
                label: label.clone(),
                parent_id: parent_id.clone(),
                origin: *origin,
                stage: *stage,
                evidence: evidence.as_deref().cloned(),
                insert_skeleton: insert_skeleton.clone(),
            }),
            _ => None,
        })
        .collect();
    let ghost = existing
        .iter()
        .find(|n| n.kind == CardKind::GhostQuestion)
        .expect("initial ghost_question must exist");
    let skeleton = "关于这个方向的边界条件和验证标准，我打算先核对：";

    // Case 1: unanswered skeleton appended in Cell 2 produces zero orphan issues or extra ghosts
    let seeded_body = format!("{cell1}\n\n{skeleton}");
    let ops_seeded = engine.generate_body_ops(&seeded_body, &existing, None);
    assert!(
        ops_seeded.is_empty(),
        "unanswered ghost skeleton must not spawn orphan issue or extra ghost: {ops_seeded:?}"
    );

    // Case 2: even when Cell 1 is rewritten while Cell 2 still holds unanswered skeleton
    let rewritten_cell1 = "今天改用分段锁与多级缓存架构来评估吞吐上限。";
    let rewritten_seeded = format!("{rewritten_cell1}\n\n{skeleton}");
    let ops_rw = engine.generate_body_ops(&rewritten_seeded, &existing, Some(cell1));
    assert!(
        !ops_rw.iter().any(|op| matches!(
            op,
            MockGraphOp::UpsertNode { label, .. } if label.contains("边界条件和验证标准")
        )),
        "unanswered skeleton must stay ignored on non-prefix edit: {ops_rw:?}"
    );
    assert!(
        !ops_rw.iter().any(|op| matches!(
            op,
            MockGraphOp::UpsertNode {
                kind: CardKind::GhostQuestion,
                insert_skeleton: Some(skel),
                ..
            } if skel == skeleton
        )),
        "must not re-emit ghost whose skeleton is already seeded in body: {ops_rw:?}"
    );

    // Case 3: after ghost promoted in-place (with '待思考：' stripped), editing Cell 1 must not re-ask the same topic
    let ans_quote = "先在 4GB 内存上限下对比 99 分位延迟和驱逐命中率。";
    let answered_body = format!("{rewritten_cell1}\n\n{skeleton}{ans_quote}");
    let skel_start = rewritten_cell1.chars().count() + 2;
    let skel_end = skel_start + skeleton.chars().count();
    let ans_end = skel_end + ans_quote.chars().count();
    let promoted_existing = vec![
        ExistingGraphNode {
            id: ghost.id.clone(),
            kind: CardKind::Issue,
            label: "这个方向最容易忽略的边界条件或验证指标是什么？".to_owned(),
            parent_id: None,
            origin: NodeOrigin::Body,
            stage: NodeStage::Committed,
            evidence: Some(crate::EvidenceSpan {
                start: skel_start,
                end: skel_end,
                quote: skeleton.to_owned(),
                source_type: Some("diary_body".to_owned()),
                source_id: None,
                chunk_id: None,
            }),
            insert_skeleton: None,
        },
        ExistingGraphNode {
            id: format!("{}_ans", ghost.id),
            kind: CardKind::Fact,
            label: "先在 4GB 内存上限下对比 99 分位延迟和驱逐命中率".to_owned(),
            parent_id: Some(ghost.id.clone()),
            origin: NodeOrigin::Body,
            stage: NodeStage::Committed,
            evidence: Some(crate::EvidenceSpan {
                start: skel_end,
                end: ans_end,
                quote: ans_quote.to_owned(),
                source_type: Some("diary_body".to_owned()),
                source_id: None,
                chunk_id: None,
            }),
            insert_skeleton: None,
        },
    ];
    let ops_after_promo = engine.generate_body_ops(&answered_body, &promoted_existing, Some(cell1));
    assert!(
        !ops_after_promo.iter().any(|op| matches!(
            op,
            MockGraphOp::UpsertNode { id, .. } if id == &ghost.id
        )),
        "must not overwrite in-place promoted ghost issue: {ops_after_promo:?}"
    );
    assert!(
        !ops_after_promo.iter().any(|op| matches!(
            op,
            MockGraphOp::UpsertNode {
                kind: CardKind::GhostQuestion,
                label,
                ..
            } if label.contains("最容易忽略的边界条件")
        )),
        "must not re-emit already promoted ghost topic: {ops_after_promo:?}"
    );
}
