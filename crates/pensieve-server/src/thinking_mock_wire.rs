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
            latex,
            ref_doc_ids,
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
                    let mut ev_val = json!({
                        "start": ev.start,
                        "end": ev.end,
                        "quote": ev.quote,
                        "source_type": ev.source_type.as_deref().unwrap_or("diary_body"),
                    });
                    if let Some(ev_map) = ev_val.as_object_mut() {
                        if let Some(ref sid) = ev.source_id {
                            ev_map.insert("source_id".to_owned(), Value::String(sid.clone()));
                        }
                        if let Some(ref cid) = ev.chunk_id {
                            ev_map.insert("chunk_id".to_owned(), Value::String(cid.clone()));
                        }
                    }
                    map.insert("evidence".to_owned(), ev_val);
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
                if let Some(lx) = latex {
                    map.insert("latex".to_owned(), Value::String(lx.clone()));
                }
                if !ref_doc_ids.is_empty() {
                    map.insert("ref_doc_ids".to_owned(), json!(ref_doc_ids));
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
                source_id: ev
                    .get("source_id")
                    .and_then(Value::as_str)
                    .map(str::to_owned),
                chunk_id: ev
                    .get("chunk_id")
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
            insert_skeleton: n
                .get("insert_skeleton")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
                .map(str::to_owned),
        });
    }
    out
}

fn card_kind_cn_label(kind: &str) -> &'static str {
    match kind {
        "issue" => "核心议题",
        "option" => "备选方案",
        "pro" => "支撑论据",
        "con" => "潜在顾虑",
        "fact" => "背景事实",
        "action" => "行动计划",
        "conclusion" => "判断结论",
        "source" => "文献源",
        "ghost_question" => "思考盲点",
        _ => "语义卡片",
    }
}

fn truncate_chars(text: &str, max_chars: usize) -> String {
    text.chars().take(max_chars).collect()
}

pub(crate) fn build_mock_card_chat_reply(
    graph: &Value,
    ancestor_path: &[Value],
    target_node: &Value,
    question: &str,
    body: &str,
    citations: &[Value],
) -> String {
    let target_id = target_node.get("id").and_then(Value::as_str).unwrap_or("");
    let t_label = target_node
        .get("label")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or("当前卡片");
    let t_kind = card_kind_cn_label(
        target_node
            .get("kind")
            .and_then(Value::as_str)
            .unwrap_or("fact"),
    );
    let root_label = ancestor_path
        .first()
        .and_then(|n| n.get("label"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .unwrap_or(t_label);

    let nodes = graph
        .get("nodes")
        .and_then(Value::as_array)
        .map(Vec::as_slice)
        .unwrap_or(&[]);
    let solid_nodes: Vec<&Value> = nodes
        .iter()
        .filter(|n| n.get("kind").and_then(Value::as_str) != Some("ghost_question"))
        .collect();
    let children: Vec<&Value> = solid_nodes
        .iter()
        .copied()
        .filter(|n| n.get("parent_id").and_then(Value::as_str) == Some(target_id))
        .collect();
    let parent_id = target_node
        .get("parent_id")
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty());
    let siblings: Vec<&Value> = solid_nodes
        .iter()
        .copied()
        .filter(|n| {
            let nid = n.get("id").and_then(Value::as_str).unwrap_or("");
            let pid = n
                .get("parent_id")
                .and_then(Value::as_str)
                .filter(|s| !s.is_empty());
            nid != target_id && pid == parent_id
        })
        .collect();

    let path_str = if ancestor_path.is_empty() {
        format!("“{t_label}”")
    } else {
        ancestor_path
            .iter()
            .map(|n| {
                let lbl = n.get("label").and_then(Value::as_str).unwrap_or("");
                format!("“{}”", truncate_chars(lbl, 20))
            })
            .collect::<Vec<_>>()
            .join(" → ")
    };

    let mut summary_lines = vec![format!(
        "**全文脉络定位**：当前选中的{t_kind}卡“{t_label}”位于主线“{root_label}”下（整幅图谱共 {} 张卡片，推导路径：{path_str}）。",
        solid_nodes.len()
    )];
    if !siblings.is_empty() {
        let sib_preview = siblings
            .iter()
            .take(3)
            .map(|s| {
                format!(
                    "“{}”",
                    truncate_chars(s.get("label").and_then(Value::as_str).unwrap_or(""), 18)
                )
            })
            .collect::<Vec<_>>()
            .join("、");
        summary_lines.push(format!(
            "横向对照同级的 {sib_preview}，它承担着当前层级的分支论点与对比锚点。"
        ));
    }
    if !children.is_empty() {
        let child_preview = children
            .iter()
            .take(3)
            .map(|c| {
                format!(
                    "“{}”",
                    truncate_chars(c.get("label").and_then(Value::as_str).unwrap_or(""), 18)
                )
            })
            .collect::<Vec<_>>()
            .join("、");
        summary_lines.push(format!(
            "向下已进一步延伸出 {child_preview} 等 {} 项具体细化。",
            children.len()
        ));
    }
    if let Some(first_line) = body.lines().map(str::trim).find(|ln| !ln.is_empty()) {
        summary_lines.push(format!(
            "结合正文草稿（“{}…”），全篇核心围绕“{root_label}”的约束权衡与落地展开。",
            truncate_chars(first_line, 56)
        ));
    }

    let mut detail_basis = Vec::new();
    if let Some(note) = target_node
        .get("note")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        detail_basis.push(format!("卡片备注指出：{note}"));
    }
    if let Some(review) = target_node
        .get("ai_review")
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        detail_basis.push(format!("既有审视提示：{review}"));
    }
    if let Some(top) = citations.first() {
        let doc_title = top
            .get("doc_title")
            .and_then(Value::as_str)
            .unwrap_or("挂载文献");
        let snippet = top
            .get("snippet")
            .and_then(Value::as_str)
            .map(str::trim)
            .unwrap_or("");
        detail_basis.push(format!(
            "挂载文献《{doc_title}》相关段落提到：“{}”",
            truncate_chars(snippet, 72)
        ));
    }
    let basis_str = if detail_basis.is_empty() {
        String::new()
    } else {
        format!("（{}）", detail_basis.join("；"))
    };
    let tail = if children.is_empty() {
        "建议继续补充验证指标与反例边界。".to_owned()
    } else {
        format!("建议优先对照下游 {} 张子卡逐项核验前提条件。", children.len())
    };
    let clean_q = truncate_chars(question.trim(), 48);
    format!(
        "{}\n\n**针对提问「{clean_q}」的解答**：围绕“{t_label}”来看{basis_str}，它在整篇推演中的关键价值是把上游“{root_label}”的目标收敛为可检验的判断支点；{tail}",
        summary_lines.join("")
    )
}
