"""生成并校验 Pensieve 思考图谱 40 条多分支压测回放集（科目 1B）。

覆盖 5 类典型线上负载（总计 40 条，100% 合成高质量中文场景，零个人隐私）：
1. initial_graph (10 条)：首次建图、复杂决策树与未完半句/短句过滤负控；
2. checkpoint_radix_hit (10 条)：共享父 Checkpoint 链前缀的分支续写与回退重开（验证 RadixAttention 命中）；
3. multi_topic_switch (8 条)：单篇日记内多主题切换与并行议题挂载；
4. deletion_reconcile (6 条)：删减既有观点后的增量对账与节点移除（allow_remove=true）；
5. sidecar_rag (6 条)：涉及历史经验/过往决策的旁路检索与关系标签判别。

用法：
  .venv/bin/python tools/build_thinking_benchmark_replay.py
  .venv/bin/python tools/build_thinking_benchmark_replay.py --check
"""

from __future__ import annotations

import argparse
import json
import sys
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
    }
)


def _node(
    node_id: str,
    kind: str,
    label: str,
    *,
    parent_id: str | None = None,
    quote: str | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "id": node_id,
        "kind": kind,
        "label": label,
        "parent_id": parent_id,
        "origin": "body",
        "stage": "committed",
    }
    if quote and body and quote in body:
        start = body.index(quote)
        item["evidence"] = {"start": start, "end": start + len(quote), "quote": quote}
    return item


def _edge(src: str, dst: str, relation: str = "sub") -> dict[str, Any]:
    return {"id": f"e_{src}_{dst}", "from": src, "to": dst, "relation": relation}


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
    # 1. initial_graph (10 条)：首次建图 + 复杂度梯度 + 负控过滤
    # ------------------------------------------------------------------
    initial_specs: list[tuple[str, str, bool, bool, int]] = [
        (
            "init_01_dual_model_arch",
            "核心议题：在 48GB 显存单卡上离线部署实时思考图谱，我对比了两套方案。方案 A 用单个 35B 模型同时承担门控和生成，优点是部署简单，缺点是停笔就触发大模型 prefill 延迟高。方案 B 用 0.6B 做零输出门控、35B 只在实质更新时流式出卡，优势是首帧极快且支持 RadixAttention 前缀复用。",
            True,
            False,
            4,
        ),
        (
            "init_02_sqlite_vs_pg",
            "本地桌面端持久化层选型：SQLite 零运维、单文件便携备份，但高并发写入受单写锁限制；嵌入式 PostgreSQL 查询能力强，但安装包体积暴增且 Windows 权限排障复杂。对于单人离线知识库，我倾向 SQLite 加 WAL 与事务乐观锁。",
            True,
            False,
            3,
        ),
        (
            "init_03_eagle_spec_decode",
            "主模型吞吐优化需要权衡投机解码步数：steps=3 接受率稳健但上限保守；steps=5 在长段自由文本收益高，但在 XGrammar 强约束 JSON 下可能因为草稿失配浪费算力，必须用真实思考图谱回放集实测 tok/s。",
            True,
            False,
            4,
        ),
        (
            "init_04_quantization_choice",
            "模型量化路线在 INT4 AWQ 与 FP8 之间纠结：48GB ROCm RDNA3 硬件不具备原生 FP8 Tensor Core，强跑 FP8 反而会触发软件反量化拖慢带宽；INT4 权重减半且能给 KV Cache 与后台 0.6B 微调留出 8GB 余量。",
            True,
            False,
            4,
        ),
        (
            "init_05_morning_plan",
            "今天上午精力不错，打算先把离线压测脚本和火焰图判读器写完，中午去操场跑五公里放松，下午集中复盘上周的模型校准实验记录。",
            True,
            False,
            2,
        ),
        (
            "init_06_ui_animation_budget",
            "思考画布动效设计约束：节点位移必须保持 60fps 且不能和 React Flow 的画布缩放 transform 冲突，因此节点外框禁止使用布局动画，改用 rAF 阻尼插值，只在卡片内部使用轻量缩放与胶囊滑块。",
            True,
            False,
            3,
        ),
        (
            "init_07_privacy_boundary",
            "开源发布前必须划清隐私红线：个人日记数据库、本机内网 IP 和 API 密钥一律放进 Git 忽略目录，测试用例和基准集全部采用脱敏合成样本，避免误提交私密配置。",
            True,
            False,
            2,
        ),
        (
            "init_08_team_hiring_tradeoff",
            "小组扩编面临两个选择：招一位熟悉 GPU Kernel 优化的资深工程师，见效快但薪资预算吃紧且招聘周期长；或者招两位工程基本功扎实的全栈新人内部培养，短期交付慢但长期梯队更稳。",
            True,
            False,
            4,
        ),
        (
            "init_09_incomplete_clause_neg",
            "关于接下来的模型热重载方案，我觉得可以考虑如何借助",
            False,
            False,
            1,
        ),
        (
            "init_10_trivial_filler_neg",
            "嗯，先喝口水想想。",
            False,
            False,
            1,
        ),
    ]
    for idx, (cid, body, exp_upd, exp_rag, exp_comp) in enumerate(initial_specs, start=1):
        cases.append(
            {
                "case_id": cid,
                "category": "initial_graph",
                "session_group": f"sess_init_{idx:02d}",
                "turn_index": 1,
                "expects_radix_hit": False,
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
    # 2. checkpoint_radix_hit (10 条)：2 组多轮 Checkpoint 树（含分支回退命中共享前缀）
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

    # Session 1 共 5 轮：冷建 -> 续写(命中ckpt1) -> 续写(命中ckpt1+2) -> 回退到ckpt1走分支B(命中ckpt1) -> 分支B续写(命中ckpt1+2b)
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
        ("radix_s1_t1_cold", 1, False, s1_b1, "", {"nodes": [], "edges": []}, [], 3),
        ("radix_s1_t2_cont", 2, True, s1_b2, s1_b1, s1_g1, [ckpt_s1_1], 3),
        ("radix_s1_t3_proscons", 3, True, s1_b3_main, s1_b2, s1_g2, [ckpt_s1_1, ckpt_s1_2], 4),
        (
            "radix_s1_t4_rollback_branch",
            4,
            True,
            s1_b2_alt,
            s1_b1,
            s1_g1,
            [ckpt_s1_1],
            3,
        ),
        (
            "radix_s1_t5_branch_mitigation",
            5,
            True,
            s1_b2_alt + "\n最终决定回到方案 A，并加入 3:1 通用锚定集混训和 calibration 温度校准双门禁兜底。",
            s1_b2_alt,
            s1_g2_alt,
            [ckpt_s1_1, ckpt_s1_2b],
            4,
        ),
    ]
    for cid, tidx, hit, body, prev, g, chain, comp in radix_s1:
        cases.append(
            {
                "case_id": cid,
                "category": "checkpoint_radix_hit",
                "session_group": "sess_radix_s1",
                "turn_index": tidx,
                "expects_radix_hit": hit,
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
        ("radix_s2_t1_cold", 1, False, s2_b1, "", {"nodes": [], "edges": []}, [], 3),
        ("radix_s2_t2_profile_path", 2, True, s2_b2, s2_b1, s2_g1, [ckpt_s2_1], 3),
        ("radix_s2_t3_async_bitmask", 3, True, s2_b3, s2_b2, s2_g2, [ckpt_s2_1, ckpt_s2_2], 4),
        ("radix_s2_t4_verify_metric", 4, True, s2_b3 + "\n验收标准：保持 XGrammar JSON 100% 合规，同时将 CPU 空泡占比压降 25% 以上。", s2_b3, s2_g3, [ckpt_s2_1, ckpt_s2_2, ckpt_s2_3], 3),
        ("radix_s2_t5_rollback_triton", 5, True, s2_b4_alt, s2_b1, s2_g1, [ckpt_s2_1], 4),
    ]
    for cid, tidx, hit, body, prev, g, chain, comp in radix_s2:
        cases.append(
            {
                "case_id": cid,
                "category": "checkpoint_radix_hit",
                "session_group": "sess_radix_s2",
                "turn_index": tidx,
                "expects_radix_hit": hit,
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
    # 3. multi_topic_switch (8 条)：多主题切换与多根议题并行挂树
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
    multi_specs = [
        (
            "multi_01_work_to_home",
            "sess_multi_01",
            1,
            mt_base_2,
            mt_base_1,
            mt_g1,
            3,
        ),
        (
            "multi_02_back_to_work",
            "sess_multi_01",
            2,
            mt_base_2 + "\n\n回到技术任务：代理修完后还要把 Qwen3 提取链路默认关闭思考模式，否则单次整理耗时超过七秒。",
            mt_base_2,
            mt_g2,
            3,
        ),
        (
            "multi_03_travel_and_reading",
            "sess_multi_02",
            1,
            "下周出差有两种交通选择：高铁四小时可以在车上稳定写代码，飞机两小时但往返机场折腾且容易延误。\n\n顺便记录一下读书计划：本月想精读《Designing Data-Intensive Applications》的复制与共识两章。",
            "",
            {"nodes": [], "edges": []},
            3,
        ),
        (
            "multi_04_fitness_to_diet",
            "sess_multi_03",
            1,
            "训练计划调整：膝盖最近轻微不适，把高强度间歇跑改为游泳或椭圆机以降低冲击。\n\n饮食上准备把晚餐碳水减半，改用鸡胸肉和西兰花保证蛋白质摄入。",
            "",
            {"nodes": [], "edges": []},
            2,
        ),
        (
            "multi_05_product_and_ops",
            "sess_multi_04",
            1,
            "产品迭代主题一：桌面端首次启动引导太长，考虑把模型测试折叠进设置页，先让用户直接进入写作画布。\n\n运维主题二：CI 流水线里 Playwright 偶发超时，需要给 SSE 流式 mock 增加确定性等待标记。",
            "",
            {"nodes": [], "edges": []},
            3,
        ),
        (
            "multi_06_study_switch_finance",
            "sess_multi_05",
            1,
            "学习计划：这周要把 Triton 的 tiled matmul 与 FlashAttention 分块推导彻底吃透。\n\n另一个待办：月底前需要对比两款云盘年费方案，本地 NAS 自建一次性投入高但长期无月费，商用网盘省心但带宽受限。",
            "",
            {"nodes": [], "edges": []},
            3,
        ),
        (
            "multi_07_research_and_demo",
            "sess_multi_06",
            1,
            "实验主题：验证 3:1 锚定混训对 0.6B 网关防止遗忘的效果，对照组是纯个人样本直训。\n\n路演主题：90 秒视频脚本不能堆概念，直接录屏展示实时出卡、回退分支和热重载前后概率翻转。",
            "",
            {"nodes": [], "edges": []},
            4,
        ),
        (
            "multi_08_coding_and_sleep",
            "sess_multi_07",
            1,
            "代码架构：路由样本表保持独立迁移，绝不触碰已冻结的移动同步协议字段。\n\n作息提醒：最近连续三天凌晨一点睡，白天专注度下滑明显，今晚十一点半前必须合上电脑。",
            "",
            {"nodes": [], "edges": []},
            2,
        ),
    ]
    for cid, grp, tidx, body, prev, g, comp in multi_specs:
        cases.append(
            {
                "case_id": cid,
                "category": "multi_topic_switch",
                "session_group": grp,
                "turn_index": tidx,
                "expects_radix_hit": False,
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
    # 4. deletion_reconcile (6 条)：删减正文既有观点/方案的对账
    # ------------------------------------------------------------------
    del_specs = [
        (
            "del_01_drop_option_c",
            "核心议题：评估本地向量检索方案。方案 A 用 SQLite 词法加 2-gram 零依赖；方案 B 加 CPU INT8 ONNX 向量融合；方案 C 单独部署重型 Milvus 集群。",
            "核心议题：评估本地向量检索方案。方案 A 用 SQLite 词法加 2-gram 零依赖；方案 B 加 CPU INT8 ONNX 向量融合。",
            [
                ("d1", "issue", "本地向量检索方案评估", None, "评估本地向量检索方案"),
                ("d2", "option", "SQLite 词法 2-gram 零依赖", "d1", "SQLite 词法加 2-gram 零依赖"),
                ("d3", "option", "CPU INT8 ONNX 向量融合", "d1", "CPU INT8 ONNX 向量融合"),
                ("d4", "option", "部署 Milvus 集群", "d1", "单独部署重型 Milvus 集群"),
            ],
        ),
        (
            "del_02_drop_stale_con",
            "考虑采用 LoRA 微调 0.6B 决策网关。优势是训练速度快、只需几分钟；顾虑是必须联网安装 peft 依赖包导致离线环境不可用。",
            "考虑采用 LoRA 微调 0.6B 决策网关。优势是训练速度快、只需几分钟，且已改为纯 PyTorch 内置 LoRA 实现。",
            [
                ("d1", "issue", "LoRA 微调 0.6B 决策网关", None, "采用 LoRA 微调 0.6B 决策网关"),
                ("d2", "pro", "训练速度快仅需数分钟", "d1", "训练速度快、只需几分钟"),
                ("d3", "con", "需联网安装 peft 导致离线不可用", "d1", "必须联网安装 peft 依赖包导致离线环境不可用"),
            ],
        ),
        (
            "del_03_remove_meeting_action",
            "今天待办：上午完成基准压测脚本；下午两点参加跨部门例会；晚上整理火焰图报告。",
            "今天待办：上午完成基准压测脚本；晚上整理火焰图报告。",
            [
                ("d1", "issue", "今日待办安排", None, "今天待办"),
                ("d2", "action", "上午完成基准压测脚本", "d1", "上午完成基准压测脚本"),
                ("d3", "action", "下午两点参加跨部门例会", "d1", "下午两点参加跨部门例会"),
                ("d4", "action", "晚上整理火焰图报告", "d1", "晚上整理火焰图报告"),
            ],
        ),
        (
            "del_04_replace_hardware_budget",
            "云端演练计划：在 Colab 申请 8 张 H100 跑三天全量网格搜索，预算预计消耗 2000 CU。",
            "云端演练计划：先在本地 4070S 跑通脚本，再按 3 个短专场在 Colab 单卡 A100 定标，总预算控制在 150 CU 以内。",
            [
                ("d1", "issue", "Colab 云端演练预算规划", None, "云端演练计划"),
                ("d2", "action", "申请 8 张 H100 跑三天网格搜索", "d1", "申请 8 张 H100 跑三天全量网格搜索"),
                ("d3", "fact", "预计消耗 2000 CU", "d1", "预算预计消耗 2000 CU"),
            ],
        ),
        (
            "del_05_prune_second_topic",
            "技术记录：保持 Qwen4 思考档位为 off/low/high/xhigh 四档。\n\n临时杂记：下午顺路去超市买咖啡豆和燕麦奶。",
            "技术记录：保持 Qwen4 思考档位为 off/low/high/xhigh 四档。",
            [
                ("d1", "issue", "Qwen4 思考档位枚举约束", None, "保持 Qwen4 思考档位为 off/low/high/xhigh 四档"),
                ("d2", "issue", "下午采购清单", None, "下午顺路去超市买咖啡豆和燕麦奶"),
            ],
        ),
        (
            "del_06_drop_wrong_assumption",
            "排障记录：怀疑是显卡驱动过旧导致提取接口报错，准备重装整个 Windows 系统和驱动。同时检查客户端是否走了系统 SOCKS 代理。",
            "排障记录：已确认是客户端未绕过本机 SOCKS 代理导致报错，不需要重装驱动。",
            [
                ("d1", "issue", "提取接口报错排障", None, "排障记录"),
                ("d2", "action", "重装 Windows 系统与显卡驱动", "d1", "准备重装整个 Windows 系统和驱动"),
                ("d3", "action", "排查系统 SOCKS 代理配置", "d1", "检查客户端是否走了系统 SOCKS 代理"),
            ],
        ),
    ]
    for idx, (cid, prev_body, new_body, node_defs) in enumerate(del_specs, start=1):
        nodes = [
            _node(nid, kind, label, parent_id=pid, quote=quote, body=prev_body)
            for nid, kind, label, pid, quote in node_defs
        ]
        edges = [_edge(pid, nid, kind) for nid, kind, _, pid, _ in node_defs if pid]
        cases.append(
            {
                "case_id": cid,
                "category": "deletion_reconcile",
                "session_group": f"sess_del_{idx:02d}",
                "turn_index": 2,
                "expects_radix_hit": False,
                "body": new_body,
                "prev_body": prev_body,
                "current_graph": {"nodes": nodes, "edges": edges},
                "ancestor_chain": [],
                "sidecar_candidates": [],
                "expected_should_update": True,
                "expected_need_rag": False,
                "expected_complexity": 2,
            }
        )

    # ------------------------------------------------------------------
    # 5. sidecar_rag (6 条)：涉及过往经验/观点演进/归档尝试的旁路检索
    # ------------------------------------------------------------------
    rag_specs = [
        (
            "rag_01_vram_oom_experience",
            "准备在 12GB 显存的 RTX 4070 Super 上同时拉起两个 SGLang 实例，回想之前踩过的显存 OOM 坑，不确定主模型 mem-fraction-static 设 0.65 会不会和 Windows 桌面冲突。",
            [
                {
                    "ref_id": "ref_vram_01",
                    "source_type": "dataset_item",
                    "title": "4070S 12GB 显存分配复盘",
                    "snippet": "实测 0.6B 设 0.15、4B-FP8 设 0.62，总计 10.75 GiB 稳态无 OOM；设 0.65 与 DWM 抢占偏紧。",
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
        ),
        (
            "rag_02_view_shift_monolith_vs_split",
            "以前我一直觉得小团队用单体架构最省心、绝不拆多进程；但做实时思考图谱之后想法变了，门控模型和主生成模型拆成双端口隔离反而比单进程更容易稳住首帧延迟。",
            [
                {
                    "ref_id": "ref_monolith_02",
                    "source_type": "diary_revision",
                    "title": "半年前架构原则笔记",
                    "snippet": "个人项目坚持单进程单模型原则，绝不拆多服务，免得运维和端口管理变复杂。",
                    "expected_relation": "view_shift",
                },
            ],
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
        ),
        (
            "rag_05_colab_budget_lesson",
            "下周要在 Colab A100 上做 35B 选型与 EAGLE 参数寻优，对照之前云端 GPU 额度烧太快的教训，这次必须先本地跑通脚本再开卡，并且把权重持久存到 Drive。",
            [
                {
                    "ref_id": "ref_colab_05",
                    "source_type": "diary_revision",
                    "title": "上月 Colab 额度消耗复盘",
                    "snippet": "直接在线调试脚本加上每次重下 20GB 权重，一晚白烧 80 CU；以后必须本地单测全绿并启用 Drive 缓存。",
                    "expected_relation": "similar_case",
                },
            ],
        ),
        (
            "rag_06_sleep_vs_overtime_shift",
            "以前赶项目截止日我总习惯熬夜硬扛到凌晨两点，但翻看近几个月的复盘记录，发现睡眠不足后第二天排障效率腰斩，现在更倾向十一点半停手、明早精力充沛再攻难关。",
            [
                {
                    "ref_id": "ref_sleep_06",
                    "source_type": "dataset_item",
                    "title": "旧习惯：截止日前通宵赶工",
                    "snippet": "临近发布前习惯连续熬夜赶完所有功能，把睡眠压缩到五小时以内。",
                    "expected_relation": "view_shift",
                },
            ],
        ),
    ]
    for idx, (cid, body, cands) in enumerate(rag_specs, start=1):
        cases.append(
            {
                "case_id": cid,
                "category": "sidecar_rag",
                "session_group": f"sess_rag_{idx:02d}",
                "turn_index": 1,
                "expects_radix_hit": False,
                "body": body,
                "prev_body": "",
                "current_graph": {"nodes": [], "edges": []},
                "ancestor_chain": [],
                "sidecar_candidates": cands,
                "expected_should_update": True,
                "expected_need_rag": True,
                "expected_complexity": 3,
            }
        )

    return cases


def validate_replay_cases(cases: list[dict[str, Any]]) -> dict[str, int]:
    if not (30 <= len(cases) <= 50):
        raise ValueError(f"回放集条数必须在 30–50 之间，当前 {len(cases)}")
    seen_ids: set[str] = set()
    counts: dict[str, int] = {k: 0 for k in sorted(VALID_CATEGORIES)}
    for row in cases:
        cid = str(row.get("case_id") or "").strip()
        if not cid or cid in seen_ids:
            raise ValueError(f"重复或缺失 case_id: {cid!r}")
        seen_ids.add(cid)
        cat = str(row.get("category") or "")
        if cat not in VALID_CATEGORIES:
            raise ValueError(f"非法 category: {cat!r}")
        counts[cat] += 1
        if not isinstance(row.get("body"), str) or not row["body"].strip():
            raise ValueError(f"{cid} 缺少 body")
        if not isinstance(row.get("current_graph"), dict):
            raise ValueError(f"{cid} current_graph 必须为对象")
        if not isinstance(row.get("ancestor_chain"), list):
            raise ValueError(f"{cid} ancestor_chain 必须为列表")
    missing_cats = [k for k, v in counts.items() if v == 0]
    if missing_cats:
        raise ValueError(f"缺少必需覆盖类别: {missing_cats}")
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
