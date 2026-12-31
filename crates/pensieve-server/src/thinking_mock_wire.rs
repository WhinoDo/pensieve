//! Wire-JSON adapters between offline [`pensieve_llm::MockThinkingEngine`] types and graph JSON.

use pensieve_domain::{CardKind, NodeOrigin, NodeStage};
use pensieve_llm::{EvidenceSpan as MockEvidenceSpan, ExistingGraphNode, MockGraphOp};
use serde_json::{json, Value};

pub(crate) fn mock_op_to_wire_json(op: &MockGraphOp) -> Value {
    match op {
        MockGraphOp::RemoveNode { id } => json!({ "op": "remove_node", "id": id }),
        MockGraphOp::UpsertEdge {
            id,
            from,
            to,
            relation,
        } => json!({
            "op": "upsert_edge",
            "id": id,
            "from": from,
            "to": to,
            "relation": relation,
            "edge_kind": "tree",
        }),
        MockGraphOp::UpsertNode {
            id,
            kind,
            tag,
            icon,
            label,
            parent_id,
            origin,
            stage,
            evidence,
            ai_review,
            insert_skeleton,
            note,
        } => {
            let mut obj = json!({
                "op": "upsert_node",
                "id": id,
                "kind": kind,
                "tag": tag,
                "icon": icon,
                "label": label,
                "parent_id": parent_id,
                "origin": origin,
                "stage": stage,
            });
            if let Some(map) = obj.as_object_mut() {
                if let Some(ev) = evidence {
                    map.insert(
                        "evidence".to_owned(),
                        json!({
                            "start": ev.start,
                            "end": ev.end,
                            "quote": ev.quote,
                            "source_type": ev.source_type.as_deref().unwrap_or("diary_body"),
                        }),
                    );
                }
                if let Some(rev) = ai_review {
                    map.insert("ai_review".to_owned(), Value::String(rev.clone()));
                }
                if let Some(skel) = insert_skeleton {
                    map.insert("insert_skeleton".to_owned(), Value::String(skel.clone()));
                }
                if let Some(nt) = note {
                    map.insert("note".to_owned(), Value::String(nt.clone()));
                }
            }
            obj
        }
    }
}

pub(crate) fn graph_to_existing_mock_nodes(graph: &Value) -> Vec<ExistingGraphNode> {
    let mut out = Vec::new();
    for n in graph
        .get("nodes")
        .and_then(Value::as_array)
        .into_iter()
        .flatten()
    {
        let Some(id) = n
            .get("id")
            .and_then(Value::as_str)
            .filter(|s| !s.is_empty())
        else {
            continue;
        };
        let kind = n
            .get("kind")
            .cloned()
            .and_then(|v| serde_json::from_value::<CardKind>(v).ok())
            .unwrap_or(CardKind::Fact);
        let origin = n
            .get("origin")
            .cloned()
            .and_then(|v| serde_json::from_value::<NodeOrigin>(v).ok())
            .unwrap_or(NodeOrigin::Body);
        let stage = n
            .get("stage")
            .cloned()
            .and_then(|v| serde_json::from_value::<NodeStage>(v).ok())
            .unwrap_or(NodeStage::Committed);
        let evidence = n.get("evidence").and_then(Value::as_object).and_then(|ev| {
            let s = usize::try_from(ev.get("start")?.as_i64()?).ok()?;
            let e = usize::try_from(ev.get("end")?.as_i64()?).ok()?;
            let q = ev.get("quote")?.as_str()?.to_owned();
            Some(MockEvidenceSpan {
                start: s,
                end: e,
                quote: q,
                source_type: ev
                    .get("source_type")
                    .and_then(Value::as_str)
                    .map(str::to_owned),
            })
        });
        out.push(ExistingGraphNode {
            id: id.to_owned(),
            kind,
            label: n
                .get("label")
                .and_then(Value::as_str)
                .unwrap_or("")
                .to_owned(),
            parent_id: n
                .get("parent_id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
            origin,
            stage,
            evidence,
        });
    }
    out
}
