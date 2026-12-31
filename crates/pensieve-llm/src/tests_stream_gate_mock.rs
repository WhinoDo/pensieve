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
        },
        ExistingGraphNode {
            id: "d_ai_keep".to_owned(),
            kind: CardKind::Option,
            label: "已删除的旧正文事实".to_owned(),
            parent_id: Some("n_root".to_owned()),
            origin: NodeOrigin::AiDiverged,
            stage: NodeStage::Candidate,
            evidence: None,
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
