use pensieve_domain::{
    canonical_json, slice_by_codepoints, verify_evidence_quote, CodePointRange, NodeOrigin,
    Qwen4Effort, RagRelation, UnpinnedRagCandidate,
};
use proptest::prelude::*;
use serde_json::{json, Value};

use crate::*;

proptest! {
    #[test]
    fn prop_select_reasoning_profile_never_outputs_medium(
        complexity in -10i32..25i32,
        mass in -0.5f64..1.5f64,
        tier_idx in 0usize..4usize,
        hint in ".*",
    ) {
        let tier = [
            HardwareTier::Local12g,
            HardwareTier::RocmW7900d,
            HardwareTier::CloudApi,
            HardwareTier::Mock,
        ][tier_idx];
        let (effort, max_tokens, topo) = select_reasoning_profile(complexity, mass, tier, &hint);
        prop_assert!(matches!(
            effort,
            Qwen4Effort::Off | Qwen4Effort::Low | Qwen4Effort::High | Qwen4Effort::Xhigh
        ));
        prop_assert_ne!(effort.as_str(), "medium");
        prop_assert!(max_tokens >= 1024);
        prop_assert!(!topo.as_str().is_empty());
    }

    #[test]
    fn prop_prefix_bytes_remain_immutable_under_arbitrary_appends(
        sys in "[A-Za-z0-9_ ]{1,32}",
        d1 in "[^\\x00]{1,40}",
        d2 in "[^\\x00]{1,40}",
        d3 in "[^\\x00]{1,40}",
        live_a in "[^\\x00]{0,40}",
        live_b in "[^\\x00]{0,40}",
    ) {
        let g1 = json!({
            "nodes": [{ "id": "n1", "kind": "issue", "label": "Topic", "parent_id": null }],
            "edges": []
        });
        let c1 = FrozenCheckpointBlock::commit("c1", None, 1, &d1, &g1, &[]);
        let c2 = FrozenCheckpointBlock::commit("c2", Some("c1".to_string()), 2, &d2, &g1, &[]);
        let c3 = FrozenCheckpointBlock::commit("c3", Some("c2".to_string()), 3, &d3, &g1, &[]);

        let pin = UnpinnedRagCandidate::new("r1", "diary", "T", &d3, RagRelation::SimilarCase)
            .pin("tok", "2026-12-30T00:00:00Z")
            .expect("pin");

        let m_before = build_prefix_aligned_messages(&sys, &[c1.clone(), c2.clone()], &[], &live_a, Some("prof"));
        let m_after = build_prefix_aligned_messages(&sys, &[c1, c2, c3], &[pin], &live_b, Some("prof"));

        // Prefix messages 0 (system), 1..=2 (c1), 3..=4 (c2) MUST be byte-for-byte identical.
        for idx in 0..=4 {
            let b_before = canonical_json(&m_before[idx]).expect("json");
            let b_after = canonical_json(&m_after[idx]).expect("json");
            prop_assert_eq!(b_before, b_after);
        }
    }

    #[test]
    fn prop_zwj_unicode_evidence_validation_preserves_exact_codepoint_slice(
        prefix in "[A-Za-z\u{4e00}-\u{9fa5}🙂]{0,12}",
        mid in "[A-Za-z\u{4e00}-\u{9fa5}]{2,12}",
        suffix in "[A-Za-z\u{4e00}-\u{9fa5}🚀]{0,12}",
    ) {
        let quote = format!("👨‍👩‍👧‍👦{mid}🏳️‍🌈");
        let body = format!("{prefix}{quote}{suffix}");
        let ev = validate_evidence(Some(&body), &Value::String(quote.clone()), None)
            .expect("must locate ZWJ quote");
        let start = ev["start"].as_u64().expect("start") as usize;
        let end = ev["end"].as_u64().expect("end") as usize;
        let out_quote = ev["quote"].as_str().expect("quote");
        prop_assert_eq!(out_quote, quote.as_str());
        prop_assert!(verify_evidence_quote(&body, start, end, out_quote));
        let sliced = slice_by_codepoints(&body, CodePointRange::new(start, end)).expect("slice");
        prop_assert_eq!(sliced, quote.as_str());
    }

    #[test]
    fn prop_non_body_origins_never_pruned_for_any_body_edit(
        kept_body in "[\u{4e00}-\u{9fa5}A-Za-z]{0,20}",
        non_body_idx in 0usize..3usize,
    ) {
        let origin = [
            NodeOrigin::NodeInput,
            NodeOrigin::Reference,
            NodeOrigin::AiDiverged,
        ][non_body_idx];
        prop_assert!(!origin.is_prunable_by_body());

        let graph = json!({
            "nodes": [
                {
                    "id": "body_dead",
                    "kind": "fact",
                    "label": "已删除的正文旧句子节点",
                    "parent_id": null,
                    "origin": "body",
                    "stage": "committed",
                    "evidence": { "start": 0, "end": 11, "quote": "彻底不存在的旧正文引文" }
                },
                {
                    "id": "protected_root",
                    "kind": "option",
                    "label": "非正文保护节点",
                    "parent_id": "body_dead",
                    "origin": origin.as_str(),
                    "stage": "committed"
                },
                {
                    "id": "protected_child",
                    "kind": "pro",
                    "label": "非正文子树后代",
                    "parent_id": "protected_root",
                    "origin": "body",
                    "stage": "committed"
                }
            ],
            "edges": []
        });

        let removed = reconcile_deletion_lexical(&kept_body, &graph);
        prop_assert!(!removed.contains(&"protected_root".to_string()));
        prop_assert!(!removed.contains(&"protected_child".to_string()));

        let pruned = prune_deleted_body_nodes(&kept_body, &graph);
        let ids: Vec<String> = pruned["nodes"]
            .as_array()
            .expect("nodes")
            .iter()
            .filter_map(|n| n["id"].as_str().map(str::to_string))
            .collect();
        prop_assert!(ids.contains(&"protected_root".to_string()));
        prop_assert!(ids.contains(&"protected_child".to_string()));
    }

    #[test]
    fn prop_ndjson_parser_invariant_across_arbitrary_chunk_splits(
        split_steps in prop::collection::vec(1usize..7usize, 1..60),
    ) {
        let payload = concat!(
            "<think>internal reasoning</think>```json\n",
            r#"{"op":"upsert_node","id":"n1","kind":"issue","tag":"主线","icon":"🎯","label":"核心议题","parent_id":null,"quote":"核心议题原文"}"#,
            "\nnoise commentary line\n",
            r#"{"op":"upsert_node","id":"n2","kind":"fact","tag":"约束","icon":"📌","label":"显存上限","parent_id":"n1","quote":"显存上限 12GB"}"#,
            "\n",
            r#"{"op":"upsert_edge","id":"e_n1_n2","from":"n1","to":"n2","relation":"约束"}"#,
            "\n```"
        );
        let body = "核心议题原文，显存上限 12GB。";

        let mut single_shot = NdjsonGraphOpParser::new(body);
        let mut expected = single_shot.feed(payload);
        expected.extend(single_shot.finish());

        let chars: Vec<char> = payload.chars().collect();
        let mut chunked = NdjsonGraphOpParser::new(body);
        let mut actual = Vec::new();
        let mut pos = 0usize;
        let mut step_idx = 0usize;
        while pos < chars.len() {
            let step = split_steps[step_idx % split_steps.len()];
            let end = (pos + step).min(chars.len());
            let piece: String = chars[pos..end].iter().collect();
            actual.extend(chunked.feed(&piece));
            pos = end;
            step_idx += 1;
        }
        actual.extend(chunked.finish());

        prop_assert_eq!(&actual, &expected);
        prop_assert_eq!(actual.len(), 3);
    }
}
