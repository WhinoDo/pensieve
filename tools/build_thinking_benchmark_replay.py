"""生成并校验 Pensieve 思考图谱 56 条多分支压测回放集（Track A-2 / 阶段 2B）。

覆盖 6 类典型线上负载（总计 56 条，落在 52–60 条区间，100% 合成高质量中文场景，零个人隐私）：
1. initial_graph (12 条)：首次建图、公式推导（formula/latex）、判断结论（conclusion/ai_review）与未完半句/短句过滤负控；
2. checkpoint_radix_hit (11 条)：共享父 Checkpoint 链前缀的分支续写、公式/结论增量推演与回退重开（验证 RadixAttention 命中）；
3. multi_topic_switch (10 条)：单篇多主题切换、多根森林挂载与全部 5 种 topology 跨轮切换场景；
4. deletion_reconcile (7 条)：删减既有观点/公式假设后的增量对账与节点移除（allow_remove=true）；
5. sidecar_rag (7 条)：涉及历史经验/过往决策/定标阈值的旁路检索与关系标签判别；
6. node_diverge (9 条)：自由节点定向发散 Schema（覆盖 drill_down / challenge / actionize / broad_explore / free_prompt 及挂载文献切片）。

用法：
  .venv/bin/python tools/build_thinking_benchmark_replay.py
  .venv/bin/python tools/build_thinking_benchmark_replay.py --check
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = ROOT / "seed" / "thinking_benchmark_replay.jsonl"

VALID_CATEGORIES = frozenset(
    {
        "initial_graph",
        "checkpoint_radix_hit",
        "multi_topic_switch",
        "deletion_reconcile",
        "sidecar_rag",
        "node_diverge",
    }
)

VALID_TOPOLOGIES = frozenset(
    {
        "concept_hierarchy",
        "causal_derivation",
        "tradeoff_decision",
        "action_breakdown",
        "free_reflection",
    }
)

VALID_DIVERGE_MODES = frozenset(
    {
        "free_prompt",
        "drill_down",
        "challenge",
        "actionize",
        "broad_explore",
    }
)

_PRIVACY_GUARD_RE = re.compile(
    r"(?:100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d+\.\d+)|"
    r"(?:192\.168\.\d+\.\d+)|"
    r"(?:10\.\d+\.\d+\.\d+)|"
    r"(?:[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})|"
    r"(?:sk-[A-Za-z0-9]{16,})|"
    r"(?:ghp_[A-Za-z0-9]{20,})",
    re.IGNORECASE,
)


def _node(
    node_id: str,
    kind: str,
    label: str,
    *,
    parent_id: str | None = None,
    quote: str | None = None,
    body: str | None = None,
    origin: str = "body",
    stage: str = "committed",
    latex: str | None = None,
    ai_review: str | None = None,
    note: str | None = None,
    tag: str | None = None,
    icon: str | None = None,
    ref_doc_ids: list[str] | None = None,
    source_doc_id: str | None = None,
    source_doc_text: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": node_id,
        "kind": kind,
        "label": label,
        "parent_id": parent_id,
        "origin": origin,
        "stage": stage,
    }
    if tag:
        item["tag"] = tag
    if icon:
        item["icon"] = icon
    if latex:
        item["latex"] = latex
    if ai_review:
        item["ai_review"] = ai_review
    if note:
        item["note"] = note
    if ref_doc_ids:
        item["ref_doc_ids"] = list(ref_doc_ids)
    if quote and source_doc_id and source_doc_text and quote in source_doc_text:
        start = source_doc_text.index(quote)
        item["evidence"] = {
            "start": start,
            "end": start + len(quote),
            "quote": quote,
            "source_type": "inbox_doc",
            "source_id": source_doc_id,
        }
    elif quote and body and quote in body:
        start = body.index(quote)
        item["evidence"] = {"start": start, "end": start + len(quote), "quote": quote}
    return item


def _edge(src: str, dst: str, relation: str = "sub", *, edge_kind: str | None = None) -> dict[str, Any]:
    edge_obj: dict[str, Any] = {"id": f"e_{src}_{dst}", "from": src, "to": dst, "relation": relation}
    if edge_kind:
        edge_obj["edge_kind"] = edge_kind
    return edge_obj


def _ckpt(
    ckpt_id: str,
    diary_id: str,
    body_snapshot: str,
    graph: dict[str, Any],
    *,
    parent_ckpt_id: str | None = None,
    branch_name: str = "main",
    pinned_rag: list[dict[str, Any]] | None = None,
    profile_snapshot: str = "",
) -> dict[str, Any]:
    return {
        "ckpt_id": ckpt_id,
        "diary_id": diary_id,
        "parent_ckpt_id": parent_ckpt_id,
        "branch_name": branch_name,
        "status": "active",
        "diary_body_snapshot": body_snapshot,
        "graph": graph,
        "pinned_rag": list(pinned_rag or []),
        "profile_snapshot": profile_snapshot,
    }


def build_replay_cases() -> list[dict[str, Any]]:
    cases: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # 1. initial_graph (12 条)：首次建图 + 5 拓扑覆盖 + formula/conclusion + 负控过滤
    # ------------------------------------------------------------------
    initial_specs: list[tuple[str, str, bool, bool, int, str, list[str]]] = [
        (
            "init_01_dual_model_arch",
            "核心议题：在 48GB 显存单卡上离线部署实时思考图谱，我对比了两套方案。方案 A 用单个 35B 模型同时承担门控和生成，优点是部署简单，缺点是停笔就触发大模型 prefill 延迟高。方案 B 用 0.6B 做零输出门控、35B 只在实质更新时流式出卡，优势是首帧极快且支持 RadixAttention 前缀复用。",
            True,
            False,
            4,
            "tradeoff_decision",
            ["issue", "option", "pro", "con"],
        ),
        (
            "init_02_sqlite_vs_pg",
            "本地桌面端持久化层选型：SQLite 零运维、单文件便携备份，但高并发写入受单写锁限制；嵌入式 PostgreSQL 查询能力强，但安装包体积暴增且跨平台权限排障复杂。对于单人离线知识库，我的判断是：优先采用 SQLite 加 WAL 与事务乐观锁，结论最稳妥。",
            True,
            False,
            3,
            "tradeoff_decision",
            ["issue", "option", "conclusion"],
        ),
        (
            "init_03_eagle_spec_decode",
            "主模型吞吐优化需要权衡投机解码步数：steps=3 接受率稳健但上限保守；steps=5 在长段自由文本收益高，但在 XGrammar 强约束 JSON 下可能因为草稿失配浪费算力，必须用真实思考图谱回放集实测 tok/s。",
            True,
            False,
            4,
            "tradeoff_decision",
            ["issue", "option", "con"],
        ),
        (
            "init_04_quantization_choice",
            "模型量化路线在 INT4 AWQ 与 FP8 之间纠结：48GB ROCm RDNA3 硬件不具备原生 FP8 Tensor Core，强跑 FP8 反而会触发软件反量化拖慢带宽；INT4 权重减半且能给 KV Cache 与后台 0.6B 微调留出 8GB 余量。",
            True,
            False,
            4,
            "tradeoff_decision",
            ["issue", "option", "pro", "con"],
        ),
        (
            "init_05_morning_plan",
            "今天上午精力不错，打算先把离线压测脚本和火焰图判读器写完，中午去操场跑五公里放松，下午集中复盘上周的模型校准实验记录，晚上整理消融对比表。",
            True,
            False,
            2,
            "action_breakdown",
            ["issue", "action", "fact"],
        ),
        (
            "init_06_ui_animation_concepts",
            "思考画布渲染架构分为三大核心模块：1. 视口与贝塞尔连线层由 React Flow 统一托管缩放矩阵；2. 节点坐标位移层通过 rAF 物理阻尼插值逐帧推进；3. 卡片内部微交互层使用轻量弹性过渡并严禁叠加嵌套毛玻璃。",
            True,
            False,
            3,
            "concept_hierarchy",
            ["issue", "fact"],
        ),
        (
            "init_07_privacy_boundary",
            "开源发布前必须划清隐私红线：个人日记数据库、内网地址和 API 密钥一律放进版本忽略目录，测试用例和基准集全部采用脱敏合成样本，避免误提交私密配置。",
            True,
            False,
            2,
            "free_reflection",
            ["issue", "fact", "action"],
        ),
        (
            "init_08_team_hiring_tradeoff",
            "小组扩编面临两个选择：招一位熟悉 GPU Kernel 优化的资深工程师，见效快但薪资预算吃紧且招聘周期长；或者招两位工程基本功扎实的全栈新人内部培养，短期交付慢但长期梯队更稳。",
            True,
            False,
            4,
            "tradeoff_decision",
            ["issue", "option", "pro", "con"],
        ),
        (
            "init_09_incomplete_clause_neg",
            "关于接下来的模型热重载方案，我觉得可以考虑如何借助",
            False,
            False,
            1,
            "free_reflection",
            [],
        ),
        (
            "init_10_trivial_filler_neg",
            "嗯，先喝口水想想。",
            False,
            False,
            1,
            "free_reflection",
            [],
        ),
        (
            "init_11_formula_attention_scaling",
            "推导缩放点积注意力的方差稳定性：设查询向量 q 与键向量 k 各分量独立同分布且均值为 0、方差为 1，则点积 q·k 的方差 Var(q·k) = ∑_{i=1}^{d_k} Var(q_i k_i) = d_k；当维度 d_k=128 时未缩放点积进入 softmax(QK^T / √d_k)V 前若不除以 √d_k，指数项会迅速饱和使梯度趋近于 0。因此我的结论是：必须以 1/√d_k 归一化点积方差，使输入保持单位方差。",
            True,
            False,
            4,
            "causal_derivation",
            ["issue", "formula", "conclusion"],
        ),
        (
            "init_12_conclusion_gate_calibration",
            "复盘 0.6B 决策门控的上线门槛：单纯追求个人开发集交叉熵下降很容易在小样本上过拟合，导致日常通用指令判别失准。我的判断是：热重载发布前必须强制捆绑个人集软交叉熵下降与通用锚定集漂移不超过 0.03 的双门禁，任何一项越界都自动拒绝加载权重。",
            True,
            False,
            4,
            "free_reflection",
            ["issue", "fact", "conclusion"],
        ),
    ]
    for idx, (cid, body, exp_upd, exp_rag, exp_comp, exp_topo, exp_kinds) in enumerate(initial_specs, start=1):
        cases.append(
            {
                "case_id": cid,
                "category": "initial_graph",
                "session_group": f"sess_init_{idx:02d}",
                "turn_index": 1,
                "expects_radix_hit": False,
                "expected_topology": exp_topo,
                "expected_card_kinds": exp_kinds,
                "body": body,
                "prev_body": "",
                "current_graph": {"nodes": [], "edges": []},
                "ancestor_chain": [],
                "sidecar_candidates": [],
                "expected_should_update": exp_upd,
                "expected_need_rag": exp_rag,
                "expected_complexity": exp_comp,
            }
        )

    # ------------------------------------------------------------------
    # 2. checkpoint_radix_hit (11 条)：2 组多轮 Checkpoint 树（含公式/结论增量与分支回退命中共享前缀）
    # ------------------------------------------------------------------
    profile_s1 = "角色背景：本地离线 AI 系统工程师，关注 SGLang 推理性能与低延迟桌面交互。"
    s1_b1 = "核心议题：如何在 48GB W7900D 上给 0.6B 决策网关设计零停机个人微调闭环？硬约束是不能中断主生成模型的长会话体验。"
    s1_g1 = {
        "nodes": [
            _node("n1", "issue", "W7900D 0.6B 网关零停机微调闭环", quote="如何在 48GB W7900D 上给 0.6B 决策网关设计零停机个人微调闭环", body=s1_b1),
            _node("n2", "fact", "不能中断主生成模型长会话", parent_id="n1", quote="不能中断主生成模型的长会话体验", body=s1_b1),
        ],
        "edges": [_edge("n1", "n2", "constraint")],
    }
    ckpt_s1_1 = _ckpt("ckpt_s1_1", "bench-s1", s1_b1, s1_g1, profile_snapshot=profile_s1)

    s1_b2 = s1_b1 + "\n方案 A：在剩余 8.5GB 显存里后台 bf16 LoRA 微调 0.6B，合并为 safetensors 后调用 /update_weights_from_disk 原地热重载。"
    s1_g2 = {
        "nodes": [
            *s1_g1["nodes"],
            _node("n3", "option", "后台 LoRA 微调后热重载权重", parent_id="n1", quote="在剩余 8.5GB 显存里后台 bf16 LoRA 微调 0.6B", body=s1_b2),
        ],
        "edges": [*s1_g1["edges"], _edge("n1", "n3", "option")],
    }
    ckpt_s1_2 = _ckpt("ckpt_s1_2", "bench-s1", s1_b2, s1_g2, parent_ckpt_id="ckpt_s1_1", profile_snapshot=profile_s1)

    s1_b3_main = s1_b2 + "\n优势是整个热切换不到两秒且主模型 KV Cache 不受任何影响；风险是小样本微调可能破坏通用指令校准度。"
    s1_g3_main = {
        "nodes": [
            *s1_g2["nodes"],
            _node("n4", "pro", "热切换 <2s 且主模型零中断", parent_id="n3", quote="热切换不到两秒且主模型 KV Cache 不受任何影响", body=s1_b3_main),
            _node("n5", "con", "小样本微调易引发校准退化", parent_id="n3", quote="小样本微调可能破坏通用指令校准度", body=s1_b3_main),
        ],
        "edges": [*s1_g2["edges"], _edge("n3", "n4", "pro"), _edge("n3", "n5", "con")],
    }
    ckpt_s1_3 = _ckpt("ckpt_s1_3", "bench-s1", s1_b3_main, s1_g3_main, parent_ckpt_id="ckpt_s1_2", profile_snapshot=profile_s1)

    s1_b4_formula = (
        s1_b3_main
        + "\n为约束校准退化，混训目标函数定义为 L_total = L_CE(p_gold, softmax(z/T)) + λ·D_KL(p_anchor || softmax(z/T))，"
        "并在验证集搜索最优温度 T* ∈ [0.5, 2.5] 直接烘焙进 lm_head 权重。我的结论是：这套软标签混训加温度烘焙能在零额外推理开销下守住校准精度。"
    )

    s1_b2_alt = s1_b1 + "\n回退尝试方案 B：夜间空闲时段再离线重启整套双模型服务进行全量微调，显存更宽裕但无法做到现场演示级热更新。"
    s1_g2_alt = {
        "nodes": [
            *s1_g1["nodes"],
            _node("n3b", "option", "夜间离线重启全量微调", parent_id="n1", quote="夜间空闲时段再离线重启整套双模型服务进行全量微调", body=s1_b2_alt),
        ],
        "edges": [*s1_g1["edges"], _edge("n1", "n3b", "option")],
    }
    ckpt_s1_2b = _ckpt("ckpt_s1_2b", "bench-s1", s1_b2_alt, s1_g2_alt, parent_ckpt_id="ckpt_s1_1", branch_name="branch-b", profile_snapshot=profile_s1)

    radix_s1 = [
        ("radix_s1_t1_cold", 1, False, s1_b1, "", {"nodes": [], "edges": []}, [], 3, "tradeoff_decision", ["issue", "fact"]),
        ("radix_s1_t2_cont", 2, True, s1_b2, s1_b1, s1_g1, [ckpt_s1_1], 3, "tradeoff_decision", ["option"]),
        ("radix_s1_t3_proscons", 3, True, s1_b3_main, s1_b2, s1_g2, [ckpt_s1_1, ckpt_s1_2], 4, "tradeoff_decision", ["pro", "con"]),
        ("radix_s1_t4_loss_formula", 4, True, s1_b4_formula, s1_b3_main, s1_g3_main, [ckpt_s1_1, ckpt_s1_2, ckpt_s1_3], 4, "causal_derivation", ["formula", "conclusion"]),
        (
            "radix_s1_t5_rollback_branch",
            5,
            True,
            s1_b2_alt,
            s1_b1,
            s1_g1,
            [ckpt_s1_1],
            3,
            "tradeoff_decision",
            ["option"],
        ),
        (
            "radix_s1_t6_branch_mitigation",
            6,
            True,
            s1_b2_alt + "\n最终我的判断是：回到方案 A，并加入 3:1 通用锚定集混训和 calibration 温度校准双门禁兜底。",
            s1_b2_alt,
            s1_g2_alt,
            [ckpt_s1_1, ckpt_s1_2b],
            4,
            "tradeoff_decision",
            ["conclusion"],
        ),
    ]
    for cid, tidx, hit, body, prev, g, chain, comp, exp_topo, exp_kinds in radix_s1:
        cases.append(
            {
                "case_id": cid,
                "category": "checkpoint_radix_hit",
                "session_group": "sess_radix_s1",
                "turn_index": tidx,
                "expects_radix_hit": hit,
                "expected_topology": exp_topo,
                "expected_card_kinds": exp_kinds,
                "body": body,
                "prev_body": prev,
                "current_graph": g,
                "ancestor_chain": chain,
                "sidecar_candidates": [],
                "expected_should_update": True,
                "expected_need_rag": False,
                "expected_complexity": comp,
            }
        )

    # Session 2（另 5 轮）：XGrammar + Python 调度去空泡的分支推演
    profile_s2 = "角色背景：推理引擎性能调优工程师，习惯先抓 Profiler 火焰图定位瓶颈再改代码。"
    s2_b1 = "核心议题：并发开启 XGrammar JSON 约束与决策网关时，端到端吞吐下降明显，需要定位是 GPU 算子慢还是 Python 调度层 CPU 空泡。"
    s2_g1 = {
        "nodes": [
            _node("m1", "issue", "定位 XGrammar 并发吞吐下降根因", quote="定位是 GPU 算子慢还是 Python 调度层 CPU 空泡", body=s2_b1),
        ],
        "edges": [],
    }
    ckpt_s2_1 = _ckpt("ckpt_s2_1", "bench-s2", s2_b1, s2_g1, profile_snapshot=profile_s2)

    s2_b2 = s2_b1 + "\n路径一：通过 SGLANG_TORCH_PROFILER_DIR 抓 5 步 CPU+GPU 联合火焰图，直接量出 GPU 核间空隙和 bitmask 构造耗时。"
    s2_g2 = {
        "nodes": [
            *s2_g1["nodes"],
            _node("m2", "option", "抓取联合火焰图量化 CPU 空泡", parent_id="m1", quote="抓 5 步 CPU+GPU 联合火焰图", body=s2_b2),
        ],
        "edges": [_edge("m1", "m2", "option")],
    }
    ckpt_s2_2 = _ckpt("ckpt_s2_2", "bench-s2", s2_b2, s2_g2, parent_ckpt_id="ckpt_s2_1", profile_snapshot=profile_s2)

    s2_b3 = s2_b2 + "\n如果空泡集中在语法状态机更新，可以把 grammar compile 缓存命中率拉高并异步预计算下一批 bitmask。"
    s2_g3 = {
        "nodes": [
            *s2_g2["nodes"],
            _node("m3", "action", "缓存语法编译并异步预计算 bitmask", parent_id="m2", quote="把 grammar compile 缓存命中率拉高并异步预计算下一批 bitmask", body=s2_b3),
        ],
        "edges": [*s2_g2["edges"], _edge("m2", "m3", "action")],
    }
    ckpt_s2_3 = _ckpt("ckpt_s2_3", "bench-s2", s2_b3, s2_g3, parent_ckpt_id="ckpt_s2_2", profile_snapshot=profile_s2)

    s2_b4_alt = s2_b1 + "\n路径二：在 48GB W7900D 上针对 RDNA3 gfx1100 做 Triton Attention 分块参数 autotune，进一步压缩 decode 步耗时。"
    radix_s2 = [
        ("radix_s2_t1_cold", 1, False, s2_b1, "", {"nodes": [], "edges": []}, [], 3, "tradeoff_decision", ["issue"]),
        ("radix_s2_t2_profile_path", 2, True, s2_b2, s2_b1, s2_g1, [ckpt_s2_1], 3, "tradeoff_decision", ["option"]),
        ("radix_s2_t3_async_bitmask", 3, True, s2_b3, s2_b2, s2_g2, [ckpt_s2_1, ckpt_s2_2], 4, "action_breakdown", ["action"]),
        ("radix_s2_t4_verify_metric", 4, True, s2_b3 + "\n验收标准：保持 XGrammar JSON 100% 合规，同时将 CPU 空泡占比压降 25% 以上。", s2_b3, s2_g3, [ckpt_s2_1, ckpt_s2_2, ckpt_s2_3], 3, "free_reflection", ["fact"]),
        ("radix_s2_t5_rollback_triton", 5, True, s2_b4_alt, s2_b1, s2_g1, [ckpt_s2_1], 4, "tradeoff_decision", ["option"]),
    ]
    for cid, tidx, hit, body, prev, g, chain, comp, exp_topo, exp_kinds in radix_s2:
        cases.append(
            {
                "case_id": cid,
                "category": "checkpoint_radix_hit",
                "session_group": "sess_radix_s2",
                "turn_index": tidx,
                "expects_radix_hit": hit,
                "expected_topology": exp_topo,
                "expected_card_kinds": exp_kinds,
                "body": body,
                "prev_body": prev,
                "current_graph": g,
                "ancestor_chain": chain,
                "sidecar_candidates": [],
                "expected_should_update": True,
                "expected_need_rag": False,
                "expected_complexity": comp,
            }
        )

    # ------------------------------------------------------------------
    # 3. multi_topic_switch (10 条)：多主题森林 + 全 5 类 topology 动态切换场景
    # ------------------------------------------------------------------
    mt_base_1 = "上午先把 SGLang 离线脚本的代理绕过补齐了，避免 SOCKS 代理把本机环回请求拦住。"
    mt_g1 = {
        "nodes": [
            _node("t1", "issue", "SGLang 离线脚本代理绕过", quote="SGLang 离线脚本的代理绕过", body=mt_base_1),
            _node("t2", "action", "禁止本机环回请求走 SOCKS 代理", parent_id="t1", quote="避免 SOCKS 代理把本机环回请求拦住", body=mt_base_1),
        ],
        "edges": [_edge("t1", "t2", "action")],
    }
    mt_base_2 = mt_base_1 + "\n\n另外一件完全不同的事：周末家里装修要选客厅主灯，吸顶灯好打理且层高显大，吊灯氛围感强但积灰难擦。"
    mt_g2 = {
        "nodes": [
            *mt_g1["nodes"],
            _node("t3", "issue", "客厅主灯选型", quote="周末家里装修要选客厅主灯", body=mt_base_2),
            _node("t4", "option", "吸顶灯", parent_id="t3", quote="吸顶灯好打理且层高显大", body=mt_base_2),
            _node("t5", "option", "吊灯", parent_id="t3", quote="吊灯氛围感强但积灰难擦", body=mt_base_2),
        ],
        "edges": [*mt_g1["edges"], _edge("t3", "t4", "option"), _edge("t3", "t5", "option")],
    }

    # 5 拓扑连续切换专项会话（concept_hierarchy -> causal_derivation -> free_reflection -> action_breakdown，配合 sess_multi_01 的 tradeoff_decision）
    topo_sw_b1 = (
        "【RadixAttention 缓存体系总览】核心机制分为三个层次："
        "1. 前缀基数树索引层按 token 块切分共享祖先路径；"
        "2. LRU 叶节点淘汰层优先回收零引用计数的冷分支；"
        "3. 引用计数锁保护正在活跃解码的并发子树不被误驱逐。"
    )
    topo_sw_g1 = {
        "nodes": [
            _node("ts1", "issue", "RadixAttention 缓存体系总览", quote="核心机制分为三个层次", body=topo_sw_b1),
            _node("ts2", "fact", "前缀基数树按块索引祖先路径", parent_id="ts1", quote="前缀基数树索引层按 token 块切分共享祖先路径", body=topo_sw_b1),
            _node("ts3", "fact", "LRU 淘汰零引用冷分支", parent_id="ts1", quote="LRU 叶节点淘汰层优先回收零引用计数的冷分支", body=topo_sw_b1),
        ],
        "edges": [_edge("ts1", "ts2", "sub"), _edge("ts1", "ts3", "sub")],
    }
    topo_sw_b2 = (
        topo_sw_b1
        + "\n\n进一步推导前缀缓存对首字延迟 TTFT 的理论加速比：设总输入长度为 L、命中缓存前缀长度为 L_hit、命中率 r = L_hit / L，"
        "由于 Prefill 计算耗时近似满足 T_prefill(r) = T_0 + α·(1 - r)·L，由此推出加速比 S(r) = (T_0 + α·L) / (T_0 + α·(1 - r)·L)。"
        "我的结论是：只有当固定调度开销 T_0 远小于 α·L 时，高缓存命中率 r 才能转化为接近 1/(1-r) 的首字加速。"
    )
    topo_sw_g2 = {
        "nodes": [
            *topo_sw_g1["nodes"],
            _node(
                "ts4",
                "formula",
                "Prefill 前缀命中加速比公式",
                parent_id="ts1",
                quote="加速比 S(r) = (T_0 + α·L) / (T_0 + α·(1 - r)·L)",
                body=topo_sw_b2,
                latex=r"S(r)=\frac{T_0+\alpha L}{T_0+\alpha(1-r)L},\quad r=\frac{L_{\text{hit}}}{L}",
            ),
            _node(
                "ts5",
                "conclusion",
                "仅当调度开销远小于计算项时高命中率才显著加速",
                parent_id="ts4",
                quote="只有当固定调度开销 T_0 远小于 α·L 时，高缓存命中率 r 才能转化为接近 1/(1-r) 的首字加速。",
                body=topo_sw_b2,
                ai_review="准确运用了阿姆达尔定律刻画 Prefill 上限，但未计入超长上下文下 Attention 二次项 O(L^2) 带来的非线性收益放大。",
            ),
        ],
        "edges": [*topo_sw_g1["edges"], _edge("ts1", "ts4", "derives"), _edge("ts4", "ts5", "concludes")],
    }
    topo_sw_b3 = (
        topo_sw_b2
        + "\n\n今日下一步验证行动清单：上午在测试机跑 1/4/8 并发阶梯采样 `/metrics` 缓存命中率；"
        "下午抓取 PyTorch Profiler 火焰图测量固定调度开销 T_0；晚上输出 Markdown 消融对比表归档。"
    )

    multi_specs: list[tuple[str, str, int, str, str, dict[str, Any], int, str, list[str]]] = [
        (
            "multi_01_work_to_home",
            "sess_multi_01",
            1,
            mt_base_2,
            mt_base_1,
            mt_g1,
            3,
            "tradeoff_decision",
            ["issue", "option"],
        ),
        (
            "multi_02_back_to_work",
            "sess_multi_01",
            2,
            mt_base_2 + "\n\n回到技术复盘：代理修完后我的判断是必须把 Qwen3 提取链路默认关闭思考模式，否则单次整理耗时超过七秒会影响连贯写作体验。",
            mt_base_2,
            mt_g2,
            3,
            "free_reflection",
            ["conclusion"],
        ),
        (
            "multi_03_travel_and_reading",
            "sess_multi_02",
            1,
            "下周出差有两种交通选择：高铁四小时可以在车上稳定写代码，飞机两小时但往返机场折腾且容易延误。\n\n顺便记录一下读书计划：本月打算精读分布式系统教材的复制与共识两章。",
            "",
            {"nodes": [], "edges": []},
            3,
            "tradeoff_decision",
            ["issue", "option", "action"],
        ),
        (
            "multi_04_fitness_to_diet",
            "sess_multi_03",
            1,
            "训练计划调整：膝盖最近轻微不适，打算把高强度间歇跑改为游泳或椭圆机以降低冲击。\n\n饮食安排：今天起准备把晚餐碳水减半，改用鸡胸肉和西兰花保证蛋白质摄入。",
            "",
            {"nodes": [], "edges": []},
            2,
            "action_breakdown",
            ["issue", "action"],
        ),
        (
            "multi_05_product_and_ops",
            "sess_multi_04",
            1,
            "产品迭代主题一：桌面端首次启动引导太长，考虑把模型测试折叠进设置页，先让用户直接进入写作画布。\n\n运维主题二：CI 流水线里端到端测试偶发超时，需要给 SSE 流式 mock 增加确定性等待标记。",
            "",
            {"nodes": [], "edges": []},
            3,
            "free_reflection",
            ["issue", "action"],
        ),
        (
            "multi_06_study_switch_finance",
            "sess_multi_05",
            1,
            "学习计划：这周打算把 Triton 的 tiled matmul 与 FlashAttention 分块推导彻底吃透。\n\n另一个选型对比：月底前需要对比两款存储年费方案，本地 NAS 自建一次性投入高但长期无月费，商用云盘省心但上行带宽受限。",
            "",
            {"nodes": [], "edges": []},
            3,
            "tradeoff_decision",
            ["issue", "option", "action"],
        ),
        (
            "multi_07_research_and_demo",
            "sess_multi_06",
            1,
            "实验主题：验证 3:1 锚定混训对 0.6B 网关防止遗忘的效果，对照组是纯个人样本直训。\n\n路演主题：90 秒视频脚本不能堆概念，直接录屏展示实时出卡、回退分支和热重载前后概率翻转。",
            "",
            {"nodes": [], "edges": []},
            4,
            "tradeoff_decision",
            ["issue", "option", "action"],
        ),
        (
            "multi_08_coding_and_sleep",
            "sess_multi_07",
            1,
            "架构拆解包含两大铁律：1. 路由样本表保持单调追加独立迁移；2. 线上冻结的移动同步协议字段绝不作为重构合并对象。\n\n作息复盘：最近连续三天晚睡后白天专注度下滑明显，今晚十一点半前必须合上电脑。",
            "",
            {"nodes": [], "edges": []},
            3,
            "concept_hierarchy",
            ["issue", "fact", "action"],
        ),
        (
            "multi_09_topo_concept_to_formula",
            "sess_multi_08_topo_chain",
            1,
            topo_sw_b2,
            topo_sw_b1,
            topo_sw_g1,
            4,
            "causal_derivation",
            ["formula", "conclusion"],
        ),
        (
            "multi_10_topo_formula_to_actions",
            "sess_multi_08_topo_chain",
            2,
            topo_sw_b3,
            topo_sw_b2,
            topo_sw_g2,
            3,
            "action_breakdown",
            ["issue", "action"],
        ),
    ]
    for cid, grp, tidx, body, prev, g, comp, exp_topo, exp_kinds in multi_specs:
        cases.append(
            {
                "case_id": cid,
                "category": "multi_topic_switch",
                "session_group": grp,
                "turn_index": tidx,
                "expects_radix_hit": False,
                "expected_topology": exp_topo,
                "expected_card_kinds": exp_kinds,
                "body": body,
                "prev_body": prev,
                "current_graph": g,
                "ancestor_chain": [],
                "sidecar_candidates": [],
                "expected_should_update": True,
                "expected_need_rag": False,
                "expected_complexity": comp,
            }
        )

    # ------------------------------------------------------------------
    # 4. deletion_reconcile (7 条)：删减正文既有观点/方案/废弃公式的对账
    # ------------------------------------------------------------------
    del_specs = [
        (
            "del_01_drop_option_c",
            "核心议题：评估本地向量检索方案。方案 A 用 SQLite 词法加 2-gram 零依赖；方案 B 加 CPU INT8 ONNX 向量融合；方案 C 单独部署重型 Milvus 集群。",
            "核心议题：评估本地向量检索方案。方案 A 用 SQLite 词法加 2-gram 零依赖；方案 B 加 CPU INT8 ONNX 向量融合。",
            [
                ("d1", "issue", "本地向量检索方案评估", None, "评估本地向量检索方案", None, None),
                ("d2", "option", "SQLite 词法 2-gram 零依赖", "d1", "SQLite 词法加 2-gram 零依赖", None, None),
                ("d3", "option", "CPU INT8 ONNX 向量融合", "d1", "CPU INT8 ONNX 向量融合", None, None),
                ("d4", "option", "部署 Milvus 集群", "d1", "单独部署重型 Milvus 集群", None, None),
            ],
            "tradeoff_decision",
        ),
        (
            "del_02_drop_stale_con",
            "考虑采用 LoRA 微调 0.6B 决策网关。优势是训练速度快、只需几分钟；顾虑是必须联网安装 peft 依赖包导致离线环境不可用。",
            "考虑采用 LoRA 微调 0.6B 决策网关。优势是训练速度快、只需几分钟，且已改为纯 PyTorch 内置 LoRA 实现。",
            [
                ("d1", "issue", "LoRA 微调 0.6B 决策网关", None, "采用 LoRA 微调 0.6B 决策网关", None, None),
                ("d2", "pro", "训练速度快仅需数分钟", "d1", "训练速度快、只需几分钟", None, None),
                ("d3", "con", "需联网安装 peft 导致离线不可用", "d1", "必须联网安装 peft 依赖包导致离线环境不可用", None, None),
            ],
            "free_reflection",
        ),
        (
            "del_03_remove_meeting_action",
            "今天待办：上午完成基准压测脚本；下午两点参加跨部门例会；晚上整理火焰图报告。",
            "今天待办：上午完成基准压测脚本；晚上整理火焰图报告。",
            [
                ("d1", "issue", "今日待办安排", None, "今天待办", None, None),
                ("d2", "action", "上午完成基准压测脚本", "d1", "上午完成基准压测脚本", None, None),
                ("d3", "action", "下午两点参加跨部门例会", "d1", "下午两点参加跨部门例会", None, None),
                ("d4", "action", "晚上整理火焰图报告", "d1", "晚上整理火焰图报告", None, None),
            ],
            "action_breakdown",
        ),
        (
            "del_04_replace_hardware_budget",
            "云端演练计划：在 Colab 申请 8 张 H100 跑三天全量网格搜索，预算预计消耗 2000 CU。",
            "云端演练计划：先在本地 12GB 独显机跑通脚本，再按 3 个短专场在 Colab 单卡 A100 定标，总预算控制在 150 CU 以内。",
            [
                ("d1", "issue", "Colab 云端演练预算规划", None, "云端演练计划", None, None),
                ("d2", "action", "申请 8 张 H100 跑三天网格搜索", "d1", "申请 8 张 H100 跑三天全量网格搜索", None, None),
                ("d3", "fact", "预计消耗 2000 CU", "d1", "预算预计消耗 2000 CU", None, None),
            ],
            "action_breakdown",
        ),
        (
            "del_05_prune_second_topic",
            "技术记录：保持 Qwen4 思考档位为 off/low/high/xhigh 四档。\n\n临时杂记：下午顺路去超市买咖啡豆和燕麦奶。",
            "技术记录：保持 Qwen4 思考档位为 off/low/high/xhigh 四档。",
            [
                ("d1", "issue", "Qwen4 思考档位枚举约束", None, "保持 Qwen4 思考档位为 off/low/high/xhigh 四档", None, None),
                ("d2", "issue", "下午采购清单", None, "下午顺路去超市买咖啡豆和燕麦奶", None, None),
            ],
            "free_reflection",
        ),
        (
            "del_06_drop_wrong_assumption",
            "排障记录：怀疑是显卡驱动过旧导致提取接口报错，准备重装整个操作系统和驱动。同时检查客户端是否走了系统 SOCKS 代理。",
            "排障记录：已确认是客户端未绕过本机 SOCKS 代理导致报错，不需要重装驱动。",
            [
                ("d1", "issue", "提取接口报错排障", None, "排障记录", None, None),
                ("d2", "action", "重装操作系统与显卡驱动", "d1", "准备重装整个操作系统和驱动", None, None),
                ("d3", "action", "排查系统 SOCKS 代理配置", "d1", "检查客户端是否走了系统 SOCKS 代理", None, None),
            ],
            "free_reflection",
        ),
        (
            "del_07_revise_stale_formula_conclusion",
            "延迟建模记录：最初假设解码总耗时线性近似为 T_dec = N·t_step，并据此得出结论：开启 8 并发不会增加单请求 TPOT。复测后发现高并发下显存带宽饱和。",
            "延迟建模记录：实测高并发受显存带宽约束，单步解码耗时满足 t_step(B) = t_base·(1 + β·max(0, B - B_knee))，因此我的最新结论是：并发度超过拐点 B_knee=4 后单请求 TPOT 会线性抬头。",
            [
                ("d1", "issue", "并发解码延迟建模", None, "延迟建模记录", None, None),
                ("d2", "formula", "旧线性无膨胀解码公式", "d1", "T_dec = N·t_step", r"T_{\text{dec}} = N \cdot t_{\text{step}}", None),
                (
                    "d3",
                    "conclusion",
                    "旧结论：8 并发不增加 TPOT",
                    "d2",
                    "开启 8 并发不会增加单请求 TPOT",
                    None,
                    "忽略了 KV Cache 读取随并发 batch 增大触发的 HBM 带宽墙瓶颈，仅在 batch=1..2 小负载成立。",
                ),
            ],
            "causal_derivation",
        ),
    ]
    for idx, (cid, prev_body, new_body, node_defs, exp_topo) in enumerate(del_specs, start=1):
        nodes = [
            _node(
                nid,
                kind,
                label,
                parent_id=pid,
                quote=quote,
                body=prev_body,
                latex=latex,
                ai_review=ai_rev,
            )
            for nid, kind, label, pid, quote, latex, ai_rev in node_defs
        ]
        edges = [_edge(pid, nid, kind) for nid, kind, _, pid, _, _, _ in node_defs if pid]
        cases.append(
            {
                "case_id": cid,
                "category": "deletion_reconcile",
                "session_group": f"sess_del_{idx:02d}",
                "turn_index": 2,
                "expects_radix_hit": False,
                "expected_topology": exp_topo,
                "expected_card_kinds": ["formula", "conclusion"] if cid == "del_07_revise_stale_formula_conclusion" else [],
                "body": new_body,
                "prev_body": prev_body,
                "current_graph": {"nodes": nodes, "edges": edges},
                "ancestor_chain": [],
                "sidecar_candidates": [],
                "expected_should_update": True,
                "expected_need_rag": False,
                "expected_complexity": 3 if cid == "del_07_revise_stale_formula_conclusion" else 2,
            }
        )

    # ------------------------------------------------------------------
    # 5. sidecar_rag (7 条)：涉及过往经验/观点演进/归档尝试/校准公式的旁路检索
    # ------------------------------------------------------------------
    rag_specs = [
        (
            "rag_01_vram_oom_experience",
            "准备在 12GB 显存的消费级显卡上同时拉起两个 SGLang 实例，回想之前踩过的显存 OOM 坑，不确定主模型 mem-fraction-static 设 0.65 会不会和图形桌面冲突。",
            [
                {
                    "ref_id": "ref_vram_01",
                    "source_type": "dataset_item",
                    "title": "12GB 独显双模型显存分配复盘",
                    "snippet": "实测 0.6B 设 0.15、4B-FP8 设 0.62，总计 10.75 GiB 稳态无 OOM；设 0.65 与桌面图形进程抢占偏紧。",
                    "expected_relation": "similar_case",
                },
                {
                    "ref_id": "ref_unrelated_01",
                    "source_type": "diary_revision",
                    "title": "周末爬山装备清单",
                    "snippet": "带冲锋衣、登山杖和两升饮用水，早上七点出发。",
                    "expected_relation": None,
                },
            ],
            "free_reflection",
        ),
        (
            "rag_02_view_shift_monolith_vs_split",
            "以前我一直觉得小团队用单体架构最省心、绝不拆多进程；但做实时思考图谱之后我的判断变了，门控模型和主生成模型拆成双端口隔离反而比单进程更容易稳住首帧延迟。",
            [
                {
                    "ref_id": "ref_monolith_02",
                    "source_type": "diary_revision",
                    "title": "半年前架构原则笔记",
                    "snippet": "个人项目坚持单进程单模型原则，绝不拆多服务，免得运维和端口管理变复杂。",
                    "expected_relation": "view_shift",
                },
            ],
            "free_reflection",
        ),
        (
            "rag_03_archived_attempt_direct_35b_lora",
            "在讨论个人偏好微调时，要不要再试试直接对 35B 主生成模型做 LoRA 微调？记得之前好像尝试过类似路线但中途放弃了。",
            [
                {
                    "ref_id": "ref_arch_03",
                    "source_type": "dataset_item",
                    "title": "已归档尝试：直训大模型 LoRA",
                    "snippet": "此前尝试直接微调大生成模型，显存吃紧且破坏了 JSON Schema 稳定性，最终归档放弃，转而微调 0.6B 门控。",
                    "expected_relation": "archived_attempt",
                },
            ],
            "tradeoff_decision",
        ),
        (
            "rag_04_focus_environment_preference",
            "明天要赶一篇核心架构评审文档，照我以往高效写作的习惯，是留在工位戴降噪耳机还是去安静的独立会议室封闭两小时？",
            [
                {
                    "ref_id": "ref_env_04",
                    "source_type": "dataset_item",
                    "title": "长期偏好：深度写作环境",
                    "snippet": "写长架构文档时，完全安静且无即时消息打扰的独立空间产出效率最高。",
                    "expected_relation": "similar_case",
                },
            ],
            "tradeoff_decision",
        ),
        (
            "rag_05_colab_budget_lesson",
            "下周要在云端大显存实例上做 35B 选型与 EAGLE 参数寻优，对照之前云端 GPU 额度烧太快的教训，这次打算先本地跑通脚本再开卡，并且把权重持久存到云盘。",
            [
                {
                    "ref_id": "ref_colab_05",
                    "source_type": "diary_revision",
                    "title": "上月云端算力额度消耗复盘",
                    "snippet": "直接在线调试脚本加上每次重下 20GB 权重，一晚白烧 80 CU；以后必须本地单测全绿并启用持久化缓存。",
                    "expected_relation": "similar_case",
                },
            ],
            "action_breakdown",
        ),
        (
            "rag_06_sleep_vs_overtime_shift",
            "以前赶项目截止日我总习惯熬夜硬扛到凌晨两点，但翻看近几个月的复盘记录，发现睡眠不足后第二天排障效率腰斩，现在我的结论是十一点半停手、明早精力充沛再攻难关。",
            [
                {
                    "ref_id": "ref_sleep_06",
                    "source_type": "dataset_item",
                    "title": "旧习惯：截止日前通宵赶工",
                    "snippet": "临近发布前习惯连续熬夜赶完所有功能，把睡眠压缩到五小时以内。",
                    "expected_relation": "view_shift",
                },
            ],
            "free_reflection",
        ),
        (
            "rag_07_lora_rank_formula_recall",
            "重新核算 0.6B 网关 LoRA 微调的可训练参数占比公式 ΔW = (α / r)·B·A，对隐藏维 d=1024 取秩 r=16 时参数增量仅 2·d·r / d^2 = 3.125%，对照上次实验记录核实一下锚定集漂移阈值。",
            [
                {
                    "ref_id": "ref_lora_07",
                    "source_type": "dataset_item",
                    "title": "0.6B LoRA 秩与锚定漂移实测记录",
                    "snippet": "r=16、alpha=32 混训 60 步显存峰值 < 3.2GB，通用锚定集软交叉熵劣化门槛定为 <= +0.03 nats。",
                    "expected_relation": "similar_case",
                },
            ],
            "causal_derivation",
        ),
    ]
    for idx, (cid, body, cands, exp_topo) in enumerate(rag_specs, start=1):
        cases.append(
            {
                "case_id": cid,
                "category": "sidecar_rag",
                "session_group": f"sess_rag_{idx:02d}",
                "turn_index": 1,
                "expects_radix_hit": False,
                "expected_topology": exp_topo,
                "expected_card_kinds": ["formula"] if cid == "rag_07_lora_rank_formula_recall" else [],
                "body": body,
                "prev_body": "",
                "current_graph": {"nodes": [], "edges": []},
                "ancestor_chain": [],
                "sidecar_candidates": cands,
                "expected_should_update": True,
                "expected_need_rag": True,
                "expected_complexity": 4 if cid == "rag_07_lora_rank_formula_recall" else 3,
            }
        )

    # ------------------------------------------------------------------
    # 6. node_diverge (9 条)：自由节点定向发散 Schema（8–10 条区间，覆盖 5 种 DivergeMode + 多类目标卡 + 挂载文献）
    # ------------------------------------------------------------------
    ref_doc_rocm_id = "doc_rocm_rdna3_notes"
    ref_doc_rocm_text = (
        "RDNA3 架构（gfx1100）在 48GB 显存工作站卡上采用 Wave32 执行模型与 WMMA 矩阵指令，不包含 CDNA3 专属的原生 FP8 MFMA 单元。"
        "在 SGLang 推理部署中，显式关闭面向 CDNA 优化的 AITER 内核并切换 Triton Attention 后端，可避免算子回退抖动；"
        "同时 INT4 AWQ 权重量化可将 35B MoE 静态权重控制在约 21GB，为 RadixAttention KV 池与后台小模型微调保留超过 8GB 安全余量。"
    )

    div_b1 = "核心议题：在 48GB RDNA3 显卡上优化 XGrammar 结构化输出与多分支并发吞吐。"
    div_g_base = {
        "nodes": [
            _node("nd_root", "issue", "48GB RDNA3 结构化推理优化", quote="在 48GB RDNA3 显卡上优化 XGrammar 结构化输出与多分支并发吞吐", body=div_b1),
            _node(
                "nd_opt_schema",
                "option",
                "扁平化 JSON Schema 公共前缀并移除大跨度 maxLength",
                parent_id="nd_root",
                origin="node_input",
            ),
            _node(
                "nd_formula_tpot",
                "formula",
                "投机解码有效步耗时公式",
                parent_id="nd_root",
                origin="node_input",
                latex=r"\text{TPOT}_{\text{eff}} = \frac{T_{\text{verify}}(k) + k \cdot T_{\text{draft}}}{1 + \sum_{m=1}^{k} \alpha^m}",
            ),
            _node(
                "nd_conc_eagle",
                "conclusion",
                "强约束 JSON 下保守投机步数 steps=3 优于激进长草稿",
                parent_id="nd_formula_tpot",
                origin="node_input",
                ai_review="抓住了语法掩码收窄合法 token 集合后草稿拒绝率上升的机理，但尚未区分键名固定前缀段与自由文本值段的接受率差异。",
            ),
            _node(
                "nd_con_bubble",
                "con",
                "高并发下 Python 语法状态机同步可能制造 GPU 空泡",
                parent_id="nd_opt_schema",
                origin="ai_diverged",
            ),
            _node(
                "nd_act_bench",
                "action",
                "执行 1/4/8 并发阶梯回放并采集火焰图",
                parent_id="nd_root",
                origin="node_input",
            ),
        ],
        "edges": [
            _edge("nd_root", "nd_opt_schema", "option"),
            _edge("nd_root", "nd_formula_tpot", "derives"),
            _edge("nd_formula_tpot", "nd_conc_eagle", "concludes"),
            _edge("nd_opt_schema", "nd_con_bubble", "con"),
            _edge("nd_root", "nd_act_bench", "action"),
        ],
    }
    div_g_with_source = {
        "nodes": [
            *div_g_base["nodes"],
            _node(
                "nd_src_rocm",
                "source",
                "RDNA3 gfx1100 SGLang 算子适配技术备忘录",
                parent_id="nd_root",
                origin="reference",
                ref_doc_ids=[ref_doc_rocm_id],
                quote="显式关闭面向 CDNA 优化的 AITER 内核并切换 Triton Attention 后端，可避免算子回退抖动",
                source_doc_id=ref_doc_rocm_id,
                source_doc_text=ref_doc_rocm_text,
            ),
        ],
        "edges": [
            *div_g_base["edges"],
            _edge("nd_root", "nd_src_rocm", "reference"),
        ],
    }

    diverge_specs: list[dict[str, Any]] = [
        {
            "case_id": "diverge_01_issue_broad_explore",
            "target_node_id": "nd_root",
            "mode": "broad_explore",
            "user_prompt": "除了 Schema 瘦身和投机解码，还有哪些能显著压低多分支思考图谱首字延迟的引擎级方向？",
            "expected_topology": "tradeoff_decision",
            "expected_complexity": 5,
        },
        {
            "case_id": "diverge_02_option_challenge",
            "target_node_id": "nd_opt_schema",
            "mode": "challenge",
            "user_prompt": "如果彻底去掉 latex 和 label 的 maxLength 约束，在异常输入或循环退化时会带来什么边界风险？",
            "expected_topology": "tradeoff_decision",
            "expected_complexity": 5,
        },
        {
            "case_id": "diverge_03_formula_drill_down",
            "target_node_id": "nd_formula_tpot",
            "mode": "drill_down",
            "user_prompt": "请向下拆解当草稿接受率 α 低于临界值 α_crit 时投机解码反而劣于自回归解码的不等式判据（附纯 LaTeX 子公式）。",
            "expected_topology": "causal_derivation",
            "expected_complexity": 4,
            "expected_card_kinds": ["formula", "fact"],
        },
        {
            "case_id": "diverge_04_conclusion_challenge",
            "target_node_id": "nd_conc_eagle",
            "mode": "challenge",
            "user_prompt": "审视该判断在 JSON 固定键名序列（如 \"op\":\"upsert_node\"）高确定性片段上是否过于保守？",
            "expected_topology": "free_reflection",
            "expected_complexity": 5,
        },
        {
            "case_id": "diverge_05_con_actionize",
            "target_node_id": "nd_con_bubble",
            "mode": "actionize",
            "user_prompt": "把定位和消除 Python 语法状态机 CPU 空泡拆解为可量化验收的具体实验步骤。",
            "expected_topology": "action_breakdown",
            "expected_complexity": 3,
        },
        {
            "case_id": "diverge_06_action_drill_down",
            "target_node_id": "nd_act_bench",
            "mode": "drill_down",
            "user_prompt": "梳理并发阶梯压测前必须锁定的控制变量、预热轮次与防噪声观测指标。",
            "expected_topology": "concept_hierarchy",
            "expected_complexity": 3,
        },
        {
            "case_id": "diverge_07_source_open_book_drill",
            "target_node_id": "nd_src_rocm",
            "mode": "drill_down",
            "user_prompt": "依据挂载的技术备忘录原文，提炼 RDNA3 48GB 显卡上的算子后端选择与权重量化显存预算结论。",
            "expected_topology": "concept_hierarchy",
            "expected_complexity": 4,
            "reference_docs": {ref_doc_rocm_id: ref_doc_rocm_text},
            "reference_summaries": [
                {
                    "doc_id": ref_doc_rocm_id,
                    "title": "RDNA3 gfx1100 SGLang 算子适配技术备忘录",
                    "summary_text": "阐述 RDNA3 Wave32/WMMA 硬件边界、关闭 AITER 切 Triton Attention 及 INT4 AWQ 48GB 显存余量规划。",
                }
            ],
            "reference_chunks": [
                {
                    "doc_id": ref_doc_rocm_id,
                    "doc_title": "RDNA3 gfx1100 SGLang 算子适配技术备忘录",
                    "heading": "算子与量化建议",
                    "chunk_text": ref_doc_rocm_text,
                }
            ],
        },
        {
            "case_id": "diverge_08_free_prompt_auto_commit",
            "target_node_id": "nd_opt_schema",
            "mode": "free_prompt",
            "auto_commit": True,
            "user_prompt": "补充两条实操要点：一是保持 json_schema.name 恒定以复用编译缓存，二是用 compare 子命令拦截合法 Op 数退化。",
            "expected_topology": "action_breakdown",
            "expected_complexity": 2,
        },
        {
            "case_id": "diverge_09_conclusion_actionize",
            "target_node_id": "nd_conc_eagle",
            "mode": "actionize",
            "user_prompt": "设计对比 EAGLE off、steps=3/draft=4 与 steps=4/draft=6 三组配置的最小单变量实验动作。",
            "expected_topology": "action_breakdown",
            "expected_complexity": 3,
        },
    ]
    for idx, dspec in enumerate(diverge_specs, start=1):
        cases.append(
            {
                "case_id": dspec["case_id"],
                "category": "node_diverge",
                "session_group": f"sess_diverge_{idx:02d}",
                "turn_index": 1,
                "expects_radix_hit": False,
                "expected_topology": dspec["expected_topology"],
                "expected_card_kinds": dspec.get("expected_card_kinds", []),
                "body": div_b1,
                "prev_body": div_b1,
                "current_graph": div_g_with_source if dspec.get("reference_docs") else div_g_base,
                "ancestor_chain": [],
                "sidecar_candidates": [],
                "diverge": {
                    "target_node_id": dspec["target_node_id"],
                    "mode": dspec["mode"],
                    "user_prompt": dspec["user_prompt"],
                    "auto_commit": bool(dspec.get("auto_commit", False)),
                    "reference_summaries": dspec.get("reference_summaries", []),
                    "reference_chunks": dspec.get("reference_chunks", []),
                    "reference_docs": dspec.get("reference_docs", {}),
                },
                "expected_should_update": True,
                "expected_need_rag": False,
                "expected_complexity": dspec["expected_complexity"],
            }
        )

    return cases


def _verify_graph_evidence_integrity(
    cid: str,
    graph: dict[str, Any],
    body_text: str,
    reference_docs: dict[str, str] | None = None,
) -> tuple[bool, bool]:
    """校验预置图谱节点的 Unicode 切片精确对齐，并返回是否含合法 formula(latex) 与 conclusion(ai_review)。"""
    has_formula = False
    has_conclusion = False
    for node in graph.get("nodes") or []:
        kind = node.get("kind")
        if kind == "formula":
            latex = str(node.get("latex") or "").strip()
            if not latex:
                raise ValueError(f"{cid} 节点 {node.get('id')} kind=formula 缺少非空 latex")
            has_formula = True
        if kind == "conclusion":
            review = str(node.get("ai_review") or "").strip()
            if not review:
                raise ValueError(f"{cid} 节点 {node.get('id')} kind=conclusion 缺少非空 ai_review")
            has_conclusion = True
        ev = node.get("evidence")
        if isinstance(ev, dict):
            s = ev.get("start")
            e = ev.get("end")
            q = ev.get("quote")
            if not (isinstance(s, int) and isinstance(e, int) and isinstance(q, str) and 0 <= s < e):
                raise ValueError(f"{cid} 节点 {node.get('id')} evidence 字段非法: {ev!r}")
            if ev.get("source_type") == "inbox_doc":
                doc_id = str(ev.get("source_id") or "")
                doc_text = (reference_docs or {}).get(doc_id, "")
                if doc_text[s:e] != q:
                    raise ValueError(f"{cid} 节点 {node.get('id')} 文献 Unicode 切片失配: {doc_text[s:e]!r} != {q!r}")
            else:
                if body_text[s:e] != q:
                    raise ValueError(f"{cid} 节点 {node.get('id')} 正文 Unicode 切片失配: {body_text[s:e]!r} != {q!r}")
    return has_formula, has_conclusion


def validate_replay_cases(cases: list[dict[str, Any]]) -> dict[str, int]:
    if not (52 <= len(cases) <= 60):
        raise ValueError(f"回放集条数必须在 52–60 之间，当前 {len(cases)}")
    seen_ids: set[str] = set()
    counts: dict[str, int] = {k: 0 for k in sorted(VALID_CATEGORIES)}
    seen_topologies: set[str] = set()
    session_topologies: dict[str, list[str]] = {}
    seen_diverge_modes: set[str] = set()
    formula_cases = 0
    conclusion_cases = 0

    home_prefix = str(Path.home())
    for row in cases:
        raw_serialized = json.dumps(row, ensure_ascii=False)
        priv_hit = _PRIVACY_GUARD_RE.search(raw_serialized)
        if priv_hit:
            raise ValueError(f"回放集命中隐私禁用模式 {priv_hit.group(0)!r} (case={row.get('case_id')!r})")
        if home_prefix and len(home_prefix) > 3 and home_prefix in raw_serialized:
            raise ValueError(f"回放集命中本机主目录路径 (case={row.get('case_id')!r})")

        cid = str(row.get("case_id") or "").strip()
        if not cid or cid in seen_ids:
            raise ValueError(f"重复或缺失 case_id: {cid!r}")
        seen_ids.add(cid)
        cat = str(row.get("category") or "")
        if cat not in VALID_CATEGORIES:
            raise ValueError(f"非法 category: {cat!r}")
        counts[cat] += 1

        topo = str(row.get("expected_topology") or "")
        if topo not in VALID_TOPOLOGIES:
            raise ValueError(f"{cid} 缺少或含非法 expected_topology: {topo!r}")
        seen_topologies.add(topo)
        grp = str(row.get("session_group") or cid)
        session_topologies.setdefault(grp, []).append(topo)

        if not isinstance(row.get("body"), str) or not row["body"].strip():
            raise ValueError(f"{cid} 缺少 body")
        if not isinstance(row.get("current_graph"), dict):
            raise ValueError(f"{cid} current_graph 必须为对象")
        if not isinstance(row.get("ancestor_chain"), list):
            raise ValueError(f"{cid} ancestor_chain 必须为列表")

        ref_docs: dict[str, str] = {}
        if cat == "node_diverge":
            div = row.get("diverge")
            if not isinstance(div, dict):
                raise ValueError(f"{cid} node_diverge 用例缺少 diverge 配置对象")
            dmode = str(div.get("mode") or "")
            if dmode not in VALID_DIVERGE_MODES:
                raise ValueError(f"{cid} 非法 diverge.mode: {dmode!r}")
            seen_diverge_modes.add(dmode)
            target_id = str(div.get("target_node_id") or "").strip()
            graph_node_ids = {str(n.get("id") or "") for n in row["current_graph"].get("nodes") or []}
            if not target_id or target_id not in graph_node_ids:
                raise ValueError(f"{cid} target_node_id={target_id!r} 不存在于 current_graph")
            raw_ref_docs = div.get("reference_docs")
            if isinstance(raw_ref_docs, dict):
                ref_docs = {str(k): str(v) for k, v in raw_ref_docs.items()}

        graph_ref_text = str(row.get("prev_body") or "") if row.get("prev_body") else str(row["body"])
        g_has_f, g_has_c = _verify_graph_evidence_integrity(
            cid,
            row["current_graph"],
            graph_ref_text,
            reference_docs=ref_docs,
        )
        for ckpt in row["ancestor_chain"]:
            c_has_f, c_has_c = _verify_graph_evidence_integrity(
                f"{cid}:{ckpt.get('ckpt_id')}",
                ckpt.get("graph") or {},
                str(ckpt.get("diary_body_snapshot") or ""),
                reference_docs=ref_docs,
            )
            g_has_f = g_has_f or c_has_f
            g_has_c = g_has_c or c_has_c

        exp_kinds = set(row.get("expected_card_kinds") or [])
        if g_has_f or "formula" in exp_kinds:
            formula_cases += 1
        if g_has_c or "conclusion" in exp_kinds:
            conclusion_cases += 1

    missing_cats = [k for k, v in counts.items() if v == 0]
    if missing_cats:
        raise ValueError(f"缺少必需覆盖类别: {missing_cats}")
    if not (8 <= counts["node_diverge"] <= 10):
        raise ValueError(f"node_diverge 用例数必须在 8–10 之间，当前 {counts['node_diverge']}")
    missing_topos = VALID_TOPOLOGIES - seen_topologies
    if missing_topos:
        raise ValueError(f"未覆盖全部 5 种 topology，缺失: {sorted(missing_topos)}")
    has_topo_switch = any(len(set(seq)) >= 2 for seq in session_topologies.values())
    if not has_topo_switch:
        raise ValueError("缺少同会话跨轮次 topology 切换场景")
    missing_div_modes = VALID_DIVERGE_MODES - seen_diverge_modes
    if missing_div_modes:
        raise ValueError(f"node_diverge 未覆盖全部发散模式，缺失: {sorted(missing_div_modes)}")
    if formula_cases < 3:
        raise ValueError(f"formula(latex) 样本覆盖不足（当前 {formula_cases} 条，要求 >= 3）")
    if conclusion_cases < 3:
        raise ValueError(f"conclusion(ai_review) 样本覆盖不足（当前 {conclusion_cases} 条，要求 >= 3）")
    return counts


def main() -> None:
    parser = argparse.ArgumentParser(description="生成或校验 Pensieve 思考图谱压测回放集")
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT, help="输出 JSONL 路径")
    parser.add_argument("--check", action="store_true", help="仅校验现有文件与生成器一致")
    args = parser.parse_args()

    cases = build_replay_cases()
    counts = validate_replay_cases(cases)
    serialized = "".join(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n" for row in cases)

    if args.check:
        if not args.output.is_file():
            raise SystemExit(f"缺少回放集文件：{args.output}")
        existing = args.output.read_text(encoding="utf-8")
        if existing != serialized:
            raise SystemExit(f"回放集文件与生成器不一致：{args.output}")
        print(f"✓ 校验通过：{args.output} 共 {len(cases)} 条 | 分布={json.dumps(counts, ensure_ascii=False)}")
        return

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(serialized, encoding="utf-8")
    print(f"✓ 已生成压测回放集：{args.output} 共 {len(cases)} 条 | 分布={json.dumps(counts, ensure_ascii=False)}")


if __name__ == "__main__":
    main()
