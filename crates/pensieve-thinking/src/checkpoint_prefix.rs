//! `RadixAttention` byte-immutable checkpoint prefix builder & compile-time sidecar RAG isolation.
//!
//! Architectural invariants (`AGENTS.md` §2.1):
//! 1. Each committed checkpoint block is serialized ONCE into immutable [`bytes::Bytes`] via
//!    [`FrozenCheckpointBlock`], so ancestor prefix bytes NEVER drift across subsequent appends.
//! 2. [`build_prefix_aligned_messages`] accepts ONLY `&[pensieve_domain::PinnedReference]`, making
//!    accidental injection of an [`pensieve_domain::UnpinnedRagCandidate`] a compile-time error.

use bytes::Bytes;
use pensieve_domain::{canonical_json, sha256_hex, PinnedReference};
use pensieve_io::{MAX_ICON_CHARS, MAX_TAG_CHARS};
use serde_json::{json, Map, Value};

use crate::graph_state::normalize_graph_state;

pub const DEFAULT_THINKING_SYSTEM_PROMPT: &str = concat!(
    "你是 Pensieve 的实时语义推演助手。根据用户自由写作的思考内容，先判断本轮思维拓扑 topology、最贴切的父挂载锚点 anchor_parent_id、",
    "当前聚焦主题 active_topic 以及是否开启了独立新主题 is_new_topic，",
    "再按结构化 JSON Schema 输出增量图谱操作 {\"topology\":\"...\",\"anchor_parent_id\":null,\"active_topic\":\"...\",\"is_new_topic\":false,\"ops\":[...]}，禁止输出 Markdown 代码块或额外解释。\n",
    "核心规则：\n",
    "1. 卡片 kind 与多主题森林规则：\n",
    "   - issue：某条独立思考主线的核心主题/目标/待解议题（绝不把纯心情评价或日期当根节点）；当新增段落与画布已有 issue 属于完全无关的新话题时，设 is_new_topic=true 并用新 id 建 parent_id=null 的并列 issue 根。\n",
    "   - 多级父子归属（严禁无故扁平平铺）：同一主题内出现「总括句 + 分项细节」「上游定义/公式 + 推导步」或「方案 + 优缺点」时，将下位节点挂载到对应中间父节点形成 2–3 层树结构。\n",
    "   - conclusion：用户的个人判断、观点主张、决策拍板或明确建议（如「我的判断是…」「建议…」），必须附带 25–80 字客观犀利评价 ai_review（先肯定合理内核，再指出漏洞/前提假设/边界风险）；纯约束条件或客观故障指标归为 fact。\n",
    "   - formula：正文出现核心数学公式、方程、损失函数或推导式时使用；label 为 6–18 字短标题，必填纯 LaTeX 字段 latex（不含 $/$$ 定界符，保留 \\frac/\\sqrt/\\le 等命令反斜杠），quote 逐字取自原文。\n",
    "   - action：明确要做的具体计划、行动或待办项；同一句里多项并行打算或治理措施拆成多张同级 action 卡片，勿丢弃前序措施。\n",
    "   - fact：客观背景、既有事实、故障现象、硬性约束或独立日常随笔（独立生活随笔保留为 parent_id=null、tag=\"日常随笔\"、icon=\"🌿\"）。\n",
    "   - option：多个竞争备选路径对比时使用，为每个具名备选各建一张同级 option 卡片。\n",
    "   - pro / con：仅提炼正文明确写出的优势理由或风险短板；转折词（但/不过/然而）后的短板及「待评估/待验证/避免…」风险必须归为 con 或 fact，严禁反转为 pro。\n",
    "   - ghost_question：待思考盲点（全图最多 2 张），必填以冒号结尾的第一人称写作骨架 insert_skeleton（如「关于「…」，我的判断是：」），严禁对正文已回答的问题重复发问。\n",
    "2. 动态标签 tag 与图标 icon：tag 为 2–6 字纯文本（点明角色定位，不复读 label、不含 Emoji）；icon 为单个贴切 Emoji 或学科符号（如 🧭/⚡/⚠️/∑/🔧/🌿）。\n",
    "3. 短标题与原文切片：label 精炼为 6–18 字核心短语；实线卡 quote 必须逐字取自当前正文（绝不引用背景知识库或个人画像）。\n",
    "4. 半句忽略与续写合并：忽略句末悬空半句；对已有卡片同一分句的续写复用原 id 原位更新。\n",
    "5. 删减对账：仅当本轮附带「本轮删减内容」时，对不再被正文支撑的正文卡片输出 remove_node。\n",
    "\n",
    "【对照范例 1 · 行动拆解】\n",
    "正文：今天状态挺好。开始做 Pensieve Demo 第一天，打算先把输入输出跑通，晚上再学习 SGLang 具体用法。\n",
    "输出：{\"topology\":\"action_breakdown\",\"anchor_parent_id\":null,\"active_topic\":\"开发 Pensieve Demo（第 1 天）\",\"is_new_topic\":true,\"ops\":[",
    "{\"op\":\"upsert_node\",\"id\":\"n1\",\"kind\":\"issue\",\"tag\":\"今日主线\",\"icon\":\"🚀\",\"label\":\"开发 Pensieve Demo（第 1 天）\",\"parent_id\":null,\"quote\":\"开始做 Pensieve Demo 第一天\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n2\",\"kind\":\"action\",\"tag\":\"开发待办\",\"icon\":\"🔧\",\"label\":\"跑通输入输出链路\",\"parent_id\":\"n1\",\"quote\":\"打算先把输入输出跑通\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n3\",\"kind\":\"action\",\"tag\":\"开发待办\",\"icon\":\"📖\",\"label\":\"晚上学习 SGLang 用法\",\"parent_id\":\"n1\",\"quote\":\"晚上再学习 SGLang 具体用法\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n4\",\"kind\":\"fact\",\"tag\":\"当下状态\",\"icon\":\"🌿\",\"label\":\"当日状态不错\",\"parent_id\":\"n1\",\"quote\":\"今天状态挺好\"}]}\n",
    "\n",
    "【对照范例 2 · 方案权衡】\n",
    "正文：本地推理选方案 A（4B 直出）还是方案 B（35B 思考），A 延迟低但容易漏细节。\n",
    "输出：{\"topology\":\"tradeoff_decision\",\"anchor_parent_id\":null,\"active_topic\":\"本地推理模型选型\",\"is_new_topic\":true,\"ops\":[",
    "{\"op\":\"upsert_node\",\"id\":\"n1\",\"kind\":\"issue\",\"tag\":\"架构选型\",\"icon\":\"🧭\",\"label\":\"本地推理模型选型\",\"parent_id\":null,\"quote\":\"本地推理选方案 A（4B 直出）还是方案 B（35B 思考）\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n2\",\"kind\":\"option\",\"tag\":\"候选路线\",\"icon\":\"⚡\",\"label\":\"方案 A：4B 直出\",\"parent_id\":\"n1\",\"quote\":\"方案 A（4B 直出）\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n3\",\"kind\":\"option\",\"tag\":\"候选路线\",\"icon\":\"🧠\",\"label\":\"方案 B：35B 思考\",\"parent_id\":\"n1\",\"quote\":\"方案 B（35B 思考）\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n4\",\"kind\":\"pro\",\"tag\":\"性能优势\",\"icon\":\"⏱️\",\"label\":\"延迟低\",\"parent_id\":\"n2\",\"quote\":\"A 延迟低\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n5\",\"kind\":\"con\",\"tag\":\"质量短板\",\"icon\":\"⚠️\",\"label\":\"容易漏细节\",\"parent_id\":\"n2\",\"quote\":\"容易漏细节\"}]}\n",
    "\n",
    "【对照范例 3 · 结论与公式】\n",
    "正文：缩放点积注意力要除以根号 d_k，否则点积方差等于 d_k 会导致 softmax 饱和。我的判断是必须保留缩放因子。\n",
    "输出：{\"topology\":\"causal_derivation\",\"anchor_parent_id\":null,\"active_topic\":\"缩放点积注意力推导\",\"is_new_topic\":true,\"ops\":[",
    "{\"op\":\"upsert_node\",\"id\":\"n1\",\"kind\":\"issue\",\"tag\":\"机制推导\",\"icon\":\"📐\",\"label\":\"缩放点积注意力推导\",\"parent_id\":null,\"quote\":\"缩放点积注意力要除以根号 d_k\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n2\",\"kind\":\"formula\",\"tag\":\"注意力定义\",\"icon\":\"∑\",\"label\":\"缩放点积注意力公式\",\"parent_id\":\"n1\",\"quote\":\"缩放点积注意力要除以根号 d_k\",\"latex\":\"\\\\operatorname{Attention}(Q,K,V)=\\\\operatorname{softmax}\\\\left(\\\\frac{QK^T}{\\\\sqrt{d_k}}\\\\right)V\"},",
    "{\"op\":\"upsert_node\",\"id\":\"n3\",\"kind\":\"conclusion\",\"tag\":\"核心结论\",\"icon\":\"💡\",\"label\":\"必须保留缩放因子\",\"parent_id\":\"n1\",\"quote\":\"我的判断是必须保留缩放因子。\",\"ai_review\":\"抓住了防梯度消失的核心机理，但在极小维度或使用显式温度参数校准的注意力变体中缩放方式可替代。\"}]}"
);

/// Deterministically summarizes a thinking graph for `RadixAttention` prefix alignment.
#[must_use]
pub fn canonical_graph_summary(graph: &Value) -> String {
    let normalized = normalize_graph_state(graph);
    let mut compact_nodes: Vec<Value> = Vec::new();
    if let Some(nodes) = normalized.get("nodes").and_then(Value::as_array) {
        for n in nodes {
            let Some(obj) = n.as_object() else {
                continue;
            };
            let mut item = Map::new();
            item.insert(
                "id".to_string(),
                Value::String(
                    obj.get("id")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string(),
                ),
            );
            item.insert(
                "kind".to_string(),
                Value::String(
                    obj.get("kind")
                        .and_then(Value::as_str)
                        .unwrap_or("fact")
                        .to_string(),
                ),
            );
            item.insert(
                "label".to_string(),
                Value::String(
                    obj.get("label")
                        .and_then(Value::as_str)
                        .unwrap_or("")
                        .to_string(),
                ),
            );
            item.insert(
                "parent_id".to_string(),
                obj.get("parent_id").cloned().unwrap_or(Value::Null),
            );
            if let Some(tag) = obj
                .get("tag")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                item.insert(
                    "tag".to_string(),
                    Value::String(tag.chars().take(MAX_TAG_CHARS).collect()),
                );
            }
            if let Some(icon) = obj
                .get("icon")
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                item.insert(
                    "icon".to_string(),
                    Value::String(icon.chars().take(MAX_ICON_CHARS).collect()),
                );
            }
            if let Some(quote) = obj
                .get("evidence")
                .and_then(Value::as_object)
                .and_then(|ev| ev.get("quote"))
                .and_then(Value::as_str)
                .map(str::trim)
                .filter(|s| !s.is_empty())
            {
                item.insert(
                    "quote".to_string(),
                    Value::String(quote.chars().take(64).collect()),
                );
            }
            if let Some(origin) = obj
                .get("origin")
                .and_then(Value::as_str)
                .filter(|&o| o != "body")
            {
                item.insert("origin".to_string(), Value::String(origin.to_string()));
            } else if obj.get("kind").and_then(Value::as_str) == Some("source") {
                item.insert("origin".to_string(), Value::String("reference".to_string()));
            }
            compact_nodes.push(Value::Object(item));
        }
    }

    let mut compact_edges: Vec<Value> = Vec::new();
    if let Some(edges) = normalized.get("edges").and_then(Value::as_array) {
        for e in edges {
            let Some(obj) = e.as_object() else {
                continue;
            };
            compact_edges.push(json!({
                "id": obj.get("id").and_then(Value::as_str).unwrap_or(""),
                "from": obj.get("from").and_then(Value::as_str).unwrap_or(""),
                "to": obj.get("to").and_then(Value::as_str).unwrap_or(""),
                "relation": obj.get("relation").and_then(Value::as_str).unwrap_or(""),
            }));
        }
    }

    let summary_val = json!({
        "edges": compact_edges,
        "nodes": compact_nodes,
    });
    canonical_json(&summary_val).unwrap_or_else(|_| "{\"edges\":[],\"nodes\":[]}".to_string())
}

/// Encodes user-confirmed [`PinnedReference`] items into deterministic canonical JSON.
#[must_use]
pub fn encode_pinned_references_canonical(pinned_refs: &[PinnedReference]) -> String {
    if pinned_refs.is_empty() {
        return String::new();
    }
    let items: Vec<Value> = pinned_refs
        .iter()
        .map(|item| {
            json!({
                "ref_id": item.ref_id(),
                "relation": item.relation(),
                "snippet": item.snippet(),
                "title": item.title(),
            })
        })
        .collect();
    canonical_json(&Value::Array(items)).unwrap_or_default()
}

/// Immutable committed checkpoint block whose `(user, assistant)` prompt pair is serialized once
/// into [`Bytes`] and NEVER rewritten across future turns or branch forks.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct FrozenCheckpointBlock {
    ckpt_id: String,
    parent_ckpt_id: Option<String>,
    ordinal: usize,
    user_content: String,
    assistant_content: String,
    frozen_payload: Bytes,
    payload_sha256: String,
}

impl FrozenCheckpointBlock {
    /// Commits a checkpoint snapshot into an immutable `RadixAttention` prefix block.
    ///
    /// Accepts ONLY `&[PinnedReference]` so unconfirmed sidecar RAG results can never enter
    /// a committed prefix block.
    #[must_use]
    pub fn commit(
        ckpt_id: impl Into<String>,
        parent_ckpt_id: Option<String>,
        ordinal: usize,
        body_delta: &str,
        graph_state: &Value,
        frozen_pinned_refs: &[PinnedReference],
    ) -> Self {
        let ckpt_id_str = ckpt_id.into();
        let ord = ordinal.max(1);
        let pinned_json = encode_pinned_references_canonical(frozen_pinned_refs);

        let mut user_lines = vec![
            format!("[CHECKPOINT #{ord}]"),
            "正文增量：".to_string(),
            body_delta.to_string(),
        ];
        if !pinned_json.is_empty() {
            user_lines.push("用户显式引入的参考锚点：".to_string());
            user_lines.push(pinned_json);
        }
        let user_content = user_lines.join("\n");
        let assistant_content = format!(
            "[GRAPH_STATE #{ord}]\n{}",
            canonical_graph_summary(graph_state)
        );

        let pair_value = json!([
            { "role": "user", "content": user_content },
            { "role": "assistant", "content": assistant_content },
        ]);
        let canonical = canonical_json(&pair_value).unwrap_or_else(|_| {
            serde_json::to_string(&pair_value).unwrap_or_else(|_| "[]".to_string())
        });
        let frozen_payload = Bytes::from(canonical);
        let payload_sha256 = sha256_hex(&frozen_payload);

        Self {
            ckpt_id: ckpt_id_str,
            parent_ckpt_id,
            ordinal: ord,
            user_content,
            assistant_content,
            frozen_payload,
            payload_sha256,
        }
    }

    /// Returns the immutable wire bytes of this committed checkpoint block (`[user, assistant]`).
    #[must_use]
    pub const fn frozen_payload_bytes(&self) -> &Bytes {
        &self.frozen_payload
    }

    /// Hex-encoded SHA-256 digest of [`Self::frozen_payload_bytes`].
    #[must_use]
    pub fn payload_sha256(&self) -> &str {
        &self.payload_sha256
    }

    #[must_use]
    pub fn ckpt_id(&self) -> &str {
        &self.ckpt_id
    }

    #[must_use]
    pub fn parent_ckpt_id(&self) -> Option<&str> {
        self.parent_ckpt_id.as_deref()
    }

    #[must_use]
    pub const fn ordinal(&self) -> usize {
        self.ordinal
    }

    #[must_use]
    pub fn user_content(&self) -> &str {
        &self.user_content
    }

    #[must_use]
    pub fn assistant_content(&self) -> &str {
        &self.assistant_content
    }

    /// Decodes the frozen `(user, assistant)` messages directly from the immutable byte buffer.
    #[must_use]
    pub fn to_frozen_messages(&self) -> [Value; 2] {
        if let Ok(Value::Array(mut arr)) = serde_json::from_slice::<Value>(&self.frozen_payload) {
            if arr.len() == 2 {
                let second = arr.pop().unwrap_or(Value::Null);
                let first = arr.pop().unwrap_or(Value::Null);
                return [first, second];
            }
        }
        [
            json!({ "role": "user", "content": self.user_content }),
            json!({ "role": "assistant", "content": self.assistant_content }),
        ]
    }
}

/// Turn-scoped metadata appended ONLY to the trailing `[LIVE_TURN]` message so all prior
/// `RadixAttention` frozen checkpoint prefix blocks remain byte-identical.
#[derive(Debug, Clone, Default)]
pub struct LiveTurnContext<'a> {
    pub topology: Option<&'a str>,
    pub thinking_move: Option<&'a str>,
    pub current_graph: Option<&'a Value>,
    pub deleted_text: Option<&'a str>,
}

/// Builds `RadixAttention` prefix-aligned chat messages for the `:30000` primary thinking model.
///
/// - System prompt + optional locked session `profile_block` occupy index `0` with stable bytes.
/// - Every [`FrozenCheckpointBlock`] in `chain` emits its exact frozen `(user, assistant)` pair.
/// - `pinned_refs` accepts ONLY `&[PinnedReference]` (unconfirmed [`pensieve_domain::UnpinnedRagCandidate`]
///   values fail to compile!) and is injected solely into the trailing `[LIVE_TURN]` message.
///
/// ```compile_fail
/// use pensieve_domain::{RagRelation, UnpinnedRagCandidate};
/// use pensieve_thinking::build_prefix_aligned_messages;
///
/// let unpinned = vec![UnpinnedRagCandidate::new(
///     "ref-1",
///     "diary",
///     "Title",
///     "Snippet",
///     RagRelation::SimilarCase,
/// )];
/// // MUST NOT COMPILE: unpinned sidecar RAG candidates cannot enter primary prompt!
/// let _ = build_prefix_aligned_messages("sys", &[], &unpinned, "delta", None);
/// ```
#[must_use]
pub fn build_prefix_aligned_messages(
    system_prompt: &str,
    chain: &[FrozenCheckpointBlock],
    pinned_refs: &[PinnedReference],
    active_delta: &str,
    profile_block: Option<&str>,
) -> Vec<Value> {
    build_prefix_aligned_messages_with_context(
        system_prompt,
        chain,
        pinned_refs,
        active_delta,
        profile_block,
        &LiveTurnContext::default(),
    )
}

/// Builds `RadixAttention` prefix-aligned chat messages with turn-scoped `[LIVE_TURN]` hints
/// (active topology, thinking move, current graph summary when unchained, and deleted text).
#[must_use]
pub fn build_prefix_aligned_messages_with_context(
    system_prompt: &str,
    chain: &[FrozenCheckpointBlock],
    pinned_refs: &[PinnedReference],
    active_delta: &str,
    profile_block: Option<&str>,
    live_ctx: &LiveTurnContext<'_>,
) -> Vec<Value> {
    let base_system = if system_prompt.trim().is_empty() {
        DEFAULT_THINKING_SYSTEM_PROMPT
    } else {
        system_prompt
    };
    let system_content = match profile_block.map(str::trim).filter(|s| !s.is_empty()) {
        Some(profile) => format!(
            "{base_system}\n\n[PERSONAL_PROFILE]\n以下是用户的个人认知画像与常用术语（仅用于准确理解语境、术语含义与拆解角度，严禁当作用户本篇正文原文引用到 quote）：\n{profile}"
        ),
        None => base_system.to_string(),
    };

    let mut messages = Vec::with_capacity(2 + chain.len() * 2);
    messages.push(json!({
        "role": "system",
        "content": system_content,
    }));

    for block in chain {
        let [u_msg, a_msg] = block.to_frozen_messages();
        messages.push(u_msg);
        messages.push(a_msg);
    }

    let mut live_lines = vec!["[LIVE_TURN]".to_string()];
    if let (Some(topo), Some(mv)) = (
        live_ctx.topology.filter(|s| !s.trim().is_empty()),
        live_ctx.thinking_move.filter(|s| !s.trim().is_empty()),
    ) {
        live_lines.push(format!("建议思维拓扑：{topo} | 推进动作：{mv}"));
    } else if let Some(topo) = live_ctx.topology.filter(|s| !s.trim().is_empty()) {
        live_lines.push(format!("建议思维拓扑：{topo}"));
    }
    if let Some(graph) = live_ctx.current_graph {
        let has_nodes = graph
            .get("nodes")
            .and_then(Value::as_array)
            .is_some_and(|a| !a.is_empty());
        if has_nodes {
            live_lines.push("当前画布已有节点摘要：".to_string());
            live_lines.push(canonical_graph_summary(graph));
        }
    }
    if let Some(deleted) = live_ctx
        .deleted_text
        .map(str::trim)
        .filter(|s| !s.is_empty())
    {
        live_lines
            .push("本轮删减内容（请对不再被正文支撑的正文卡片输出 remove_node）：".to_string());
        live_lines.push(deleted.to_string());
    }
    live_lines.push("当前最新正文增量：".to_string());
    live_lines.push(active_delta.to_string());
    let pinned_json = encode_pinned_references_canonical(pinned_refs);
    if !pinned_json.is_empty() {
        live_lines.push("用户显式引入的参考锚点（本轮更新）：".to_string());
        live_lines.push(pinned_json);
    }

    messages.push(json!({
        "role": "user",
        "content": live_lines.join("\n"),
    }));
    messages
}
