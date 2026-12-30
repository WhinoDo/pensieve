"""SGLang 双模型实时思考图谱引擎（:30001 零输出门控 + :30000 流式 NDJSON 图谱 + Checkpoint 分支树）。

核心工程不变量：
1. Qwen4 思考档位严格限定为 ``Literal["off", "low", "high", "xhigh"]``，严禁传入 ``"medium"``。
2. 主思考 Prompt 按 Checkpoint 祖先链追加构造，历史已固化块字节永不改写，实现
   SGLang RadixAttention 前缀树精确命中；未获用户主动 ``pin-reference`` 的旁路
   RAG 结果绝不写入主模型 Prompt。
3. 逐行流式校验 NDJSON Graph Ops：严格限定 IBIS 5 类语义卡（``issue`` / ``fact`` /
   ``option`` / ``pro`` / ``con`` / ``ghost_question``），全局 ``ghost_question <= 2``，
   原文证据采用 Unicode Code Point 精确切片核对，失配时降级隐藏高亮而不抛错。
"""

from __future__ import annotations

import asyncio
import copy
import difflib
import hashlib
import ipaddress
import json
import math
import os
import re
import threading
import time
import unicodedata
import uuid
from collections import Counter, OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import quote, urlparse

import httpx

from .memory.sidecar_rag import SidecarCandidate, SidecarHistoryRetriever
from .personal import now_iso

ReasoningEffort = Literal["off", "low", "high", "xhigh"]
ThinkingMove = Literal["framing", "branching", "weighing", "concluding"]
EntryMode = Literal["daily_plan", "decision", "reflection"]
ThinkingTopology = Literal[
    "concept_hierarchy",
    "causal_derivation",
    "tradeoff_decision",
    "action_breakdown",
    "free_reflection",
]
SiblingOrderMode = Literal["document_order", "semantic_kind"]
TopologySource = Literal["manual_override", "sglang_gate", "structural_heuristic", "fallback"]
CardKind = Literal["issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"]
NodeOrigin = Literal["body", "node_input", "reference", "ai_diverged"]
NodeStage = Literal["committed", "candidate"]
DevStatus = Literal["open", "investigating", "located", "verified", "pitfall"]
DivergeMode = Literal["free_prompt", "drill_down", "challenge", "actionize", "broad_explore"]
EngineTier = Literal["local", "deep_api", "auto"]
EdgeKind = Literal["tree", "reference_link"]
RagRelation = Literal["similar_case", "view_shift", "archived_attempt"]
LlmDialect = Literal["qwen4_sglang", "qwen3_sglang", "openai_cloud"]
RuntimeMode = Literal["local_sglang", "hybrid", "cloud_api", "mock"]
GateMode = Literal["sglang_decisions", "heuristic_only", "mock"]

VALID_REASONING_EFFORTS: frozenset[str] = frozenset({"off", "low", "high", "xhigh"})
VALID_THINKING_MOVES: frozenset[str] = frozenset({"framing", "branching", "weighing", "concluding"})
VALID_ENTRY_MODES: frozenset[str] = frozenset({"daily_plan", "decision", "reflection"})
VALID_THINKING_TOPOLOGIES: frozenset[str] = frozenset({
    "concept_hierarchy",
    "causal_derivation",
    "tradeoff_decision",
    "action_breakdown",
    "free_reflection",
})
VALID_SIBLING_ORDERS: frozenset[str] = frozenset({"document_order", "semantic_kind"})
VALID_CARD_KINDS: frozenset[str] = frozenset({"issue", "conclusion", "formula", "fact", "action", "option", "pro", "con", "ghost_question", "source"})
VALID_NODE_ORIGINS: frozenset[str] = frozenset({"body", "node_input", "reference", "ai_diverged"})
VALID_NODE_STAGES: frozenset[str] = frozenset({"committed", "candidate"})
VALID_DEV_STATUSES: frozenset[str] = frozenset({"open", "investigating", "located", "verified", "pitfall"})
VALID_DIVERGE_MODES: frozenset[str] = frozenset({"free_prompt", "drill_down", "challenge", "actionize", "broad_explore"})
VALID_ENGINE_TIERS: frozenset[str] = frozenset({"local", "deep_api", "auto"})
VALID_EDGE_KINDS: frozenset[str] = frozenset({"tree", "reference_link"})
VALID_RAG_RELATIONS: frozenset[str] = frozenset({"similar_case", "view_shift", "archived_attempt"})
VALID_CHECKPOINT_TRIGGERS: frozenset[str] = frozenset({"text_milestone", "node_diverge", "ref_attach", "manual"})
VALID_EVIDENCE_SOURCE_TYPES: frozenset[str] = frozenset({"diary_body", "node_note", "inbox_doc"})
MAX_GHOST_QUESTIONS = 2
MAX_DIVERGE_CARDS = 4
MAX_DIVERGE_CONTEXT_CHARS = 10_000
MAX_NODE_ID_CHARS = 64
MAX_TAG_CHARS = 12
MAX_ICON_CHARS = 8
MAX_LABEL_CHARS = 240
MAX_NOTE_CHARS = 8000
MAX_AI_REVIEW_CHARS = 2000
MAX_LATEX_CHARS = 600
MAX_EDGE_ID_CHARS = 80
MAX_EDGE_RELATION_CHARS = 40
MAX_EVIDENCE_ID_CHARS = 128
FANOUT_GUARD_THRESHOLD = 5

TOPOLOGY_TO_ENTRY_MODE: dict[ThinkingTopology, EntryMode] = {
    "concept_hierarchy": "reflection",
    "causal_derivation": "reflection",
    "tradeoff_decision": "decision",
    "action_breakdown": "daily_plan",
    "free_reflection": "reflection",
}
ENTRY_MODE_TO_TOPOLOGY: dict[EntryMode, ThinkingTopology] = {
    "daily_plan": "action_breakdown",
    "decision": "tradeoff_decision",
    "reflection": "free_reflection",
}

DEFAULT_LLM_BASE_URL = "http://127.0.0.1:30000/v1"
DEFAULT_LLM_MODEL = "Qwen4-35B-A3B"
DEFAULT_DECISION_BASE_URL = "http://127.0.0.1:30001"
DEFAULT_DECISION_MODEL = "Qwen/Qwen3-0.6B"
DEFAULT_LOCAL_DEBOUNCE_MS = 420
DEFAULT_CLOUD_DEBOUNCE_MS = 1200
DECISION_GATE_COOLDOWN_SECONDS = 30.0
_SCHEMA_CAPABILITY_CACHE_MAX = 64
_SCHEMA_UNSUPPORTED_ENDPOINTS: set[tuple[str, str]] = set()
_CLOUD_REASONING_EFFORT_PREFIXES: tuple[str, ...] = ("o1", "o3", "o4", "gpt-5")
_EXTENDED_REQUEST_FIELDS: tuple[str, ...] = (
    "response_format",
    "top_k",
    "presence_penalty",
    "reasoning_effort",
    "chat_template_kwargs",
    "custom_params",
)
QWEN4_MAX_TOKENS_BY_EFFORT: dict[ReasoningEffort, int] = {
    "off": 1536,
    "low": 2560,
    "high": 3584,
    "xhigh": 4096,
}
QWEN4_THINKING_BUDGET_BY_EFFORT: dict[ReasoningEffort, int] = {
    "low": 512,
    "high": 1024,
    "xhigh": 1536,
}
DEFAULT_STREAM_TIMEOUT = 45.0
QWEN4_STREAM_TIMEOUT = 120.0

THINKING_SYSTEM_PROMPT = (
    "你是 Pensieve 的实时语义推演助手。根据用户自由写作的思考内容，先判断本轮思维拓扑 topology、最贴切的父挂载锚点 anchor_parent_id、"
    "当前聚焦主题 active_topic 以及是否开启了独立新主题 is_new_topic，"
    "再按结构化 JSON Schema 输出增量图谱操作 {\"topology\":\"...\",\"anchor_parent_id\":null,\"active_topic\":\"...\",\"is_new_topic\":false,\"ops\":[...]}，禁止输出 Markdown 代码块或额外解释。\n"
    "核心规则：\n"
    "1. 卡片 kind 与多主题森林规则：\n"
    "   - issue：某条独立思考主线的核心主题/目标/待解议题（根节点优先选真正的工作或思考主线，绝不把「今天还蛮不错的」这类心情评价或日期当根节点）。\n"
    "   - 允许并列多根节点（多主题森林）：当本轮新段落或新句子与画布已有 issue 根节点属于完全无关的新话题（通常空行分段或主体彻底切换，无直接从属关系）时，"
    "必须设 is_new_topic=true，并用全新未占用 id 新建一张 parent_id=null 的并列 issue 根节点，严禁把无关新话题硬挂到旧树下，也不必捏造「今日汇总」虚拟总根，更不可复用旧根 id 覆盖原树。\n"
    "   - 日常随笔不静默丢弃：当本轮出现独立成段的日常随笔/生活记录（含具体生活场景、动作或状态变化，而非仅有两三个字的纯情绪寒暄如「今天还蛮不错的」）时，无论是否与技术/选型/公式段落并存，"
    "都必须保留为柔和的独立 fact 节点（tag=\"日常随笔\"、icon=\"🌿\"、parent_id=null，不附 ai_review 或盲点追问），严禁把带轻微放松自省语气的纯生活随笔标为 issue 主干议题。\n"
    "   - 克制建根防碎片化：同一主题下的多项并行待办、同议题的多个方案/论据，仍须挂在同一个 issue 根节点下（常规随笔一般 1-3 个根）。\n"
    "   - 多级父子归属原则（严禁无故扁平平铺）：同一主题内出现「总括句 + 分项细节」「模块/子主题 + 机制性质」「上游定义/公式 + 推导步/算例」或「方案 + 优缺点」时，"
    "必须把下位节点挂载到对应的中间父节点（子 issue / 上位 fact / option）下形成 2-3 层树结构；严禁把所有下位细节越级平铺直挂在总根节点下。\n"
    "   - conclusion：用户的个人判断、观点主张、对议题/盲点的回答结论或决策建议（如「我的判断是…」「我认为…」「结论是…」「结论建议…」「我建议…」「建议开启…」）；"
    "纯约束条件/硬性前提/指标红线（如「收敛约束：…」「必须保证…」「不低于…」「控制在…内」）须归为 fact（tag=\"约束事实\"），严禁在无拍板/建议措辞时抢跑推断为 conclusion；"
    "客观故障现象、中断时长/错误率等事故指标与事实性根因陈述（如「出现某时长写入黑洞」「从节点提升后未及时同步…」）须保持 fact（不附 ai_review），严禁在无个人判断/建议措辞时误标为 conclusion；"
    "同一故障复盘段若同时包含多个量化现象/根因与多条「建议…」具体配置或治理措施，请逐条拆分提取，勿遗漏关键指标或显式配置建议；"
    "单句内若以「并/并为/并且/同时/以及/与/、」连接多项并列治理、止损或参数调整措施，优先拆分为多张同级 action/conclusion 卡片（各有独立 quote），若合并为单卡则 label 与 ai_review 必须完整涵盖全部并列项，严禁只保留末尾措施而静默丢弃前序操作项；"
    "跨格推进同一选型结论时应复用原结论卡 id 原位更新，严禁并排新建逐字同名 conclusion 卡；"
    "每张 conclusion 卡片必须同时输出 ai_review 字段（25-80 字客观犀利评价：先用半句点出该判断的合理内核，再一针见血指出潜在漏洞、隐含前提假设、边界失效风险或反例盲区，严禁空泛夸奖）；"
    "若当前画布已有 conclusion 卡片尚缺 ai_review，请复用该卡片原 id 输出 upsert_node 补齐 ai_review。\n"
    "   - formula：正文出现核心数学公式、方程、定义式、损失函数、概率表达式或推导步骤时使用；"
    "label 仍提炼为 6-18 字短标题（如「核心定义公式」），必填单一纯 LaTeX 字段 latex（严禁保留 $ / $$ / \\[ \\] 定界符或夹杂中文散文，必须完整保留 \\frac/\\sqrt/\\cdot/\\le/\\alpha/\\lambda/\\mu/\\rho 等命令反斜杠与 \\text{ GB} 等单位包装，严禁将 \\frac{a}{b} 降级为斜杠 a/b；多公式拼接用 ; \\quad 分隔，严禁混入 when/where 等裸英文连接词；JSON 字符串中反斜杠双写为 \\\\，如 \\operatorname{softmax}\\left(\\frac{QK^T}{\\sqrt{d_k}}\\right)V），"
    "quote 仍必须逐字取自正文原文（严禁把转写后的 LaTeX 塞进 quote）。\n"
    "   - action：明确要做的具体计划、行动或待办项（如「打算跑通输入输出」「晚上学习 SGLang」）；同一句里的多项并行打算或治理措施必须拆成多张同级 action 卡片，绝不可标为 option，也不可只保留末尾操作项而静默丢弃前序措施。\n"
    "   - fact：纯客观背景、既有事实、故障现象、事故指标、客观根因陈述、日常状态心境或外部硬性约束（如当日状态、生活感悟、显存上限、核心定义、客观现状；勿把需要逻辑论证的主张建议标为 fact）。\n"
    "   - option：仅在存在多个竞争备选路径、需要比较或选择时使用（如方案 A vs 方案 B、候选根因 A vs 候选根因 B）。当原文以并列对比或枚举形式点出多个具名候选（如「A 还是 B」「A 或 B」「备选方案是 A 和 B」）时，必须为每个具名备选各建一张同级 option 卡片（各有独立逐字 quote），或在单张对比卡片标题中同时保留双方名称；严禁引用「A 还是 B」或「备选方案是 A 和 B」却在 label 中丢弃其中一方。\n"
    "   - pro / con：仅提炼正文已经明确写出的优势理由或担忧风险；严禁为未提及的内容脑补实线 pro/con 卡。凡含转折词（如「但/不过/然而」）后的负面短板表述（如「偏慢/偏大/开销高/不支持/繁琐」）必须归为 con（如 tag=\"风险短板\"），严禁归为 pro 或标注「优势」类标签。当同一方案句同时含正向优势与「但/不过/然而」后的依赖、代价或短板时，必须同时保留 pro 与 con，且 con 的 quote 须为连续逐字原文切片（如仅摘转折分句），严禁跳过中间文字拼合「方案名 + 短板」。凡含「还没决定/尚未决定/还未决定/尚未确定/还没摸清/待定」等未决选型/待拍板语境下的要求或开放项（如延迟预算、灰度回滚方案等），必须归为 fact（tag=\"待决事项\"）或 ghost_question，严禁反转为绿色 pro 或捏造原文未提及的「强一致性支持」「性能优势」等正向词；若同一分句以「和/与/及/、」并列多项独立待决事项（如「X 和 Y 还没摸清/待定」），须拆分为各自独立的 fact 卡片（各有对应 quote），严禁丢弃其中一项。凡含「需要评估/需要验证/重点关注/避免出现…」等尚未证实的风险或待验证句（以及紧随其后以「尤其是/特别是/此外」引出的补充句，或同句逗号后接「避免/防止…」的待防风险，如尾延迟表现、锁竞争、冷启动卡顿），必须归为 con（风险评估）或 fact（待验证项），严禁反转归类为 pro 或擅自补写「可控/稳定/优势」等正向结论词；且风险或验证卡必须挂在同段落所讨论的对应 option 分支下，严禁跨段落错挂到后文引入的另一竞争 option。\n"
    "   - ghost_question：待思考盲点（全图最多 2 张），必须附带第一人称写作骨架 insert_skeleton（以冒号结尾的干净引导前缀，如「关于「…」，我的判断是：」，勿附带 ______ 等下划线填空符，严禁直接填不带冒号的疑问句如「如何…？」），绝不替用户下结论；"
    "严禁对正文中已有实质回答或画布已有同主题实线卡片的问题重复输出 ghost_question；当用户围绕某已有 issue 子议题补充判断或结论时，将新生成的实线卡片挂载在该议题 parent_id 下。\n"
    "2. 动态主题标签 tag 与自选图标 icon（紧贴当前文章语境，拒绝千篇一律）：\n"
    "   - 每张卡片除底层原型 kind（控制配色与交互机制）外，必须输出最贴合当前话题领域的短标签 tag（2–6 字，如故障排查用「故障现象/根因假设/日志佐证/止损补丁」，论文算法用「研究问题/核心定义/目标函数/收敛边界」，日常随笔用「今日主线/当下心境/核心计划」）与单个视觉图标 icon（1 个贴切 Emoji 或学科符号如 🩺/🧱/∑/🌿/⚡，严禁填英文字母或汉字）。\n"
    "   - tag 点明卡片在当前主题中的角色定位，严禁复读 label 标题本身，严禁在 tag 内重复夹带 Emoji；同一父节点下并列比较的同类项（如多个候选方案或多项并行行动）应保持统一的 tag 词系，并与画布已有节点的标签风格衔接一致。\n"
    "3. 短标题提炼与原文定位：label 应精炼为 6-18 字核心短语（不要机械照抄整长句），并严格忠实于本卡 quote 证据切片，严禁借用其他段落参数偷换概念（例如原文写「会增加部署体积」不得歪写为「显存占用高」）；实线卡 quote 必须逐字取自用户当前日记正文（绝不可引用背景知识库、个人画像或元信息标签）。\n"
    "4. 半句忽略与续写原位合并：忽略句末尚未写完的悬空半句（如「包括如何借助」）；若本轮新增文字是对画布已有卡片（看其 quote）同一分句的续写补全，"
    "必须复用原卡片 id 输出 upsert_node 更新 label 与完整 quote，禁止把同一分句拆成两张平行卡。\n"
    "5. 删减对账：仅当本轮附带「本轮删减内容」时，对不再被正文支撑的卡片输出 remove_node。\n"
    "\n"
    "【对照范例 1 · 行动拆解（action_breakdown）：心情不作根，并行打算拆成同级 action，标签贴合开发日常】\n"
    "正文：今天状态挺好。开始做 Pensieve Demo 第一天，打算先把输入输出跑通，晚上再学习 SGLang 具体用法。\n"
    '输出：{"topology":"action_breakdown","anchor_parent_id":null,"active_topic":"开发 Pensieve Demo（第 1 天）","is_new_topic":true,"ops":['
    '{"op":"upsert_node","id":"n1","kind":"issue","tag":"今日主线","icon":"🚀","label":"开发 Pensieve Demo（第 1 天）","parent_id":null,"quote":"开始做 Pensieve Demo 第一天"},'
    '{"op":"upsert_node","id":"n2","kind":"action","tag":"开发待办","icon":"🔧","label":"跑通输入输出链路","parent_id":"n1","quote":"打算先把输入输出跑通"},'
    '{"op":"upsert_node","id":"n3","kind":"action","tag":"开发待办","icon":"📖","label":"晚上学习 SGLang 用法","parent_id":"n1","quote":"晚上再学习 SGLang 具体用法"},'
    '{"op":"upsert_node","id":"n4","kind":"fact","tag":"当下状态","icon":"🌿","label":"当日状态不错","parent_id":"n1","quote":"今天状态挺好"}'
    "]}\n"
    "\n"
    "【对照范例 2 · 方案对比权衡（tradeoff_decision）：同级候选共用统一 tag，明确利弊用 pro/con】\n"
    "正文：本地推理选方案 A（4B 直出）还是方案 B（35B 思考），A 延迟低但容易漏细节。\n"
    '输出：{"topology":"tradeoff_decision","anchor_parent_id":null,"active_topic":"本地推理模型选型","is_new_topic":true,"ops":['
    '{"op":"upsert_node","id":"n1","kind":"issue","tag":"架构选型","icon":"🧭","label":"本地推理模型选型","parent_id":null,"quote":"本地推理选方案 A（4B 直出）还是方案 B（35B 思考）"},'
    '{"op":"upsert_node","id":"n2","kind":"option","tag":"候选路线","icon":"⚡","label":"方案 A：4B 直出","parent_id":"n1","quote":"方案 A（4B 直出）"},'
    '{"op":"upsert_node","id":"n3","kind":"option","tag":"候选路线","icon":"🧠","label":"方案 B：35B 思考","parent_id":"n1","quote":"方案 B（35B 思考）"},'
    '{"op":"upsert_node","id":"n4","kind":"pro","tag":"性能优势","icon":"⏱️","label":"延迟低","parent_id":"n2","quote":"A 延迟低"},'
    '{"op":"upsert_node","id":"n5","kind":"con","tag":"质量短板","icon":"⚠️","label":"容易漏细节","parent_id":"n2","quote":"容易漏细节"}'
    "]}\n"
    "\n"
    "【对照范例 3 · 多主题并行（已有画布含 n1「开发 Pensieve Demo」，空行新增无关话题 → 新建并列根）】\n"
    "已有画布含根：n1(issue, 开发 Pensieve Demo（第 1 天）)\n"
    "本轮新增段落：Antigravity 的好用程度我还没完全和 Codex、Claude 对比清楚，各自擅长场景不一样。\n"
    '输出：{"topology":"free_reflection","anchor_parent_id":null,"active_topic":"对比 Antigravity 与 Codex/Claude","is_new_topic":true,"ops":['
    '{"op":"upsert_node","id":"n5","kind":"issue","tag":"工具评测","icon":"🔍","label":"对比 Antigravity 与 Codex/Claude","parent_id":null,"quote":"Antigravity 的好用程度我还没完全和 Codex、Claude 对比清楚"},'
    '{"op":"upsert_node","id":"n6","kind":"fact","tag":"场景观察","icon":"🧩","label":"各工具擅长场景不同","parent_id":"n5","quote":"各自擅长场景不一样"}'
    "]}\n"
    "\n"
    "【对照范例 4 · 个人判断建议与 AI 客观评价（conclusion 必带直指盲区与前提假设的 ai_review）】\n"
    "已有画布含子议题：n4(issue, FDE 与产品团队的边界划分, parent_id=n1)\n"
    "正文：关于「FDE 与产品团队的边界划分」，我的判断是：FDE 应该能够促进产品团队的产品数据回流和迭代优化。\n"
    '输出：{"topology":"free_reflection","anchor_parent_id":"n4","active_topic":"FDE 与产品团队边界","is_new_topic":false,"ops":['
    '{"op":"upsert_node","id":"n2","kind":"conclusion","tag":"边界主张","icon":"💡","label":"FDE 促进产品数据回流与迭代","parent_id":"n4","quote":"FDE 应该能够促进产品团队的产品数据回流和迭代优化。","ai_review":"抓住了前线反哺标准产品的正向飞轮，但尚未界定驻场定制代码与通用产品特性的拆分准入标准，交付高压下易退化为单向项目外包。"}'
    "]}\n"
    "\n"
    "【对照范例 5 · 数学公式与推导（formula 必填纯 latex 且不含 $/$$，quote 逐字取自原文）】\n"
    "正文：缩放点积注意力要除以根号 d_k，否则点积方差等于 d_k 会导致 softmax 饱和。\n"
    '输出：{"topology":"causal_derivation","anchor_parent_id":null,"active_topic":"缩放点积注意力公式","is_new_topic":true,"ops":['
    '{"op":"upsert_node","id":"n1","kind":"issue","tag":"机制推导","icon":"📐","label":"缩放点积注意力推导","parent_id":null,"quote":"缩放点积注意力要除以根号 d_k"},'
    '{"op":"upsert_node","id":"n2","kind":"formula","tag":"注意力定义","icon":"∑","label":"缩放点积注意力公式","parent_id":"n1","quote":"缩放点积注意力要除以根号 d_k","latex":"\\\\operatorname{Attention}(Q,K,V)=\\\\operatorname{softmax}\\\\left(\\\\frac{QK^T}{\\\\sqrt{d_k}}\\\\right)V"},'
    '{"op":"upsert_node","id":"n3","kind":"fact","tag":"饱和机理","icon":"📊","label":"点积方差随 d_k 线性增长","parent_id":"n2","quote":"点积方差等于 d_k 会导致 softmax 饱和"}'
    "]}"
)


def build_thinking_ops_json_schema(*, allow_remove: bool = False) -> dict[str, Any]:
    """构造 SGLang XGrammar 强约束 JSON Schema（前置 intent/active_topic/is_new_topic 思维锚点 + ops 流式数组）。"""
    # 常规生成轮强制非空 quote，防止小模型在复合 Emoji / 多格 / 方括号场景下懒填 null；
    # 删减对账轮允许 null，避免更新无 quote 归纳卡时被迫伪造引用。
    quote_schema: dict[str, Any] = (
        {"type": ["string", "null"]} if allow_remove else {"type": "string", "minLength": 1}
    )
    op_variants: list[dict[str, Any]] = [
        {
            "type": "object",
            "properties": {
                "op": {"const": "upsert_node"},
                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                "kind": {"enum": ["issue", "fact", "action", "option", "pro", "con"]},
                "tag": {"type": "string", "minLength": 1, "maxLength": MAX_TAG_CHARS},
                "icon": {"type": "string", "minLength": 1, "maxLength": MAX_ICON_CHARS},
                "label": {"type": "string", "minLength": 1, "maxLength": 240},
                "parent_id": {"type": ["string", "null"]},
                "quote": quote_schema,
            },
            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id", "quote"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "op": {"const": "upsert_node"},
                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                "kind": {"const": "conclusion"},
                "tag": {"type": "string", "minLength": 1, "maxLength": MAX_TAG_CHARS},
                "icon": {"type": "string", "minLength": 1, "maxLength": MAX_ICON_CHARS},
                "label": {"type": "string", "minLength": 1, "maxLength": 240},
                "parent_id": {"type": ["string", "null"]},
                "quote": quote_schema,
                "ai_review": {"type": "string", "minLength": 1, "maxLength": 280},
            },
            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id", "quote", "ai_review"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "op": {"const": "upsert_node"},
                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                "kind": {"const": "formula"},
                "tag": {"type": "string", "minLength": 1, "maxLength": MAX_TAG_CHARS},
                "icon": {"type": "string", "minLength": 1, "maxLength": MAX_ICON_CHARS},
                "label": {"type": "string", "minLength": 1, "maxLength": 240},
                "parent_id": {"type": ["string", "null"]},
                "quote": quote_schema,
                "latex": {"type": "string", "minLength": 1, "maxLength": MAX_LATEX_CHARS},
            },
            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id", "quote", "latex"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "op": {"const": "upsert_node"},
                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                "kind": {"const": "ghost_question"},
                "tag": {"type": "string", "minLength": 1, "maxLength": MAX_TAG_CHARS},
                "icon": {"type": "string", "minLength": 1, "maxLength": MAX_ICON_CHARS},
                "label": {"type": "string", "minLength": 1, "maxLength": 240},
                "parent_id": {"type": ["string", "null"]},
                "insert_skeleton": {"type": "string", "minLength": 1, "maxLength": 360},
            },
            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id", "insert_skeleton"],
            "additionalProperties": False,
        },
        {
            "type": "object",
            "properties": {
                "op": {"const": "upsert_edge"},
                "id": {"type": "string", "minLength": 1, "maxLength": 80},
                "from": {"type": "string", "minLength": 1, "maxLength": 64},
                "to": {"type": "string", "minLength": 1, "maxLength": 64},
                "relation": {"type": "string", "maxLength": 40},
            },
            "required": ["op", "id", "from", "to", "relation"],
            "additionalProperties": False,
        },
    ]
    if allow_remove:
        op_variants.append(
            {
                "type": "object",
                "properties": {
                    "op": {"const": "remove_node"},
                    "id": {"type": "string", "minLength": 1, "maxLength": 64},
                },
                "required": ["op", "id"],
                "additionalProperties": False,
            }
        )
    return {
        "type": "object",
        "properties": {
            "topology": {
                "enum": [
                    "concept_hierarchy",
                    "causal_derivation",
                    "tradeoff_decision",
                    "action_breakdown",
                    "free_reflection",
                ]
            },
            "anchor_parent_id": {"type": ["string", "null"]},
            "active_topic": {"type": "string", "maxLength": 48},
            "is_new_topic": {"type": "boolean"},
            "ops": {
                "type": "array",
                "maxItems": 12,
                "items": {"oneOf": op_variants},
            },
        },
        "required": ["topology", "anchor_parent_id", "active_topic", "is_new_topic", "ops"],
        "additionalProperties": False,
    }


THINKING_OPS_SCHEMA_NORMAL: dict[str, Any] = build_thinking_ops_json_schema(allow_remove=False)
THINKING_OPS_SCHEMA_RECONCILE: dict[str, Any] = build_thinking_ops_json_schema(allow_remove=True)


def build_thinking_response_format(*, allow_remove: bool = False) -> dict[str, Any]:
    """返回 SGLang OpenAI 兼容的 XGrammar response_format 载荷（双名固定以命中 FSM 缓存）。"""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "thinking_graph_ops_reconcile" if allow_remove else "thinking_graph_ops",
            "strict": True,
            "schema": THINKING_OPS_SCHEMA_RECONCILE if allow_remove else THINKING_OPS_SCHEMA_NORMAL,
        },
    }


@dataclass(frozen=True)
class ReasoningProfile:
    """Qwen4 思考档位与采样参数（Spec §2.2）。"""

    effort: ReasoningEffort
    temperature: float
    top_p: float
    top_k: int
    presence_penalty: float

    def __post_init__(self) -> None:
        if self.effort not in VALID_REASONING_EFFORTS:
            raise ValueError(f"不支持的 Qwen4 reasoning_effort 档位：{self.effort!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "effort": self.effort,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "top_k": self.top_k,
            "presence_penalty": self.presence_penalty,
        }


def select_reasoning_profile(
    complexity_score: int,
    label_mass: float,
    *,
    allow_xhigh: bool = False,
) -> ReasoningProfile:
    """按 0.6B 复杂度评分与置信度质量映射 Qwen4 动态思考档位（严禁输出 medium）。"""
    score = max(1, min(5, int(complexity_score)))
    mass = max(0.0, min(1.0, float(label_mass)))
    if score in (1, 2) and mass >= 0.80:
        return ReasoningProfile(
            effort="off",
            temperature=0.7,
            top_p=0.80,
            top_k=20,
            presence_penalty=1.5,
        )
    if score in (3, 4) and mass >= 0.80:
        return ReasoningProfile(
            effort="low",
            temperature=1.0,
            top_p=0.95,
            top_k=20,
            presence_penalty=0.0,
        )
    effort: ReasoningEffort = "xhigh" if (allow_xhigh and score >= 5 and mass < 0.55) else "high"
    return ReasoningProfile(
        effort=effort,
        temperature=1.0,
        top_p=0.95,
        top_k=20,
        presence_penalty=0.0,
    )


@dataclass(frozen=True)
class TopologyPolicy:
    """思维拓扑声明式策略对象（仅注入末尾 LIVE_TURN 与排版/排序元数据，严禁改写固化前缀）。"""

    topology: ThinkingTopology
    label: str
    entry_mode: EntryMode
    sibling_order: SiblingOrderMode
    guidance: str
    micro_example: str
    encourage_relation_label: bool = False


TOPOLOGY_POLICIES: dict[ThinkingTopology, TopologyPolicy] = {
    "concept_hierarchy": TopologyPolicy(
        topology="concept_hierarchy",
        label="概念拆解",
        entry_mode="reflection",
        sibling_order="document_order",
        guidance=(
            "当前思维拓扑为【概念总分拆解（concept_hierarchy）】：按「总议题 issue → 模块/子概念 issue → 具体机制/性质 fact」建立 2-3 层树结构。"
            "遇到“总括句 + 多条分项”（如“三大结构性瓶颈”“7 个数学积木”“核心组件”）时，总括句必须建为中间子 issue（或父 fact），"
            "各分项 parent_id 必须指向该中间节点，严禁越级全部平铺挂在总根节点下；涉及多个编号子点时尽量展开成子节点而非压成单张总括卡。"
        ),
        micro_example=(
            "【本轮 3 层拓扑微范例 · concept_hierarchy】（仅示父子层级结构，严禁照抄占位词，label 与 quote 必须源自本轮正文）"
            "总根 n1(issue, <本轮核心议题>, parent_id=null) → "
            "中间子根 n2(issue, <总括子主题>, parent_id=n1) → "
            "分项 n3(fact, <正文分项1>, parent_id=n2)、n4(fact, <正文分项2>, parent_id=n2)、n5(fact, <正文分项3>, parent_id=n2)；"
            "连线 relation 可填简短结构词如“组成部分”“前置概念”。"
        ),
        encourage_relation_label=False,
    ),
    "causal_derivation": TopologyPolicy(
        topology="causal_derivation",
        label="公式推导",
        entry_mode="reflection",
        sibling_order="document_order",
        guidance=(
            "当前思维拓扑为【公理/公式推导链（causal_derivation）】：按「前提/定义 formula或fact → 中间推导步 formula → 核心推论 conclusion」建立纵深链。"
            "凡出现明确数学表达式、方程、定义式或推导结果，优先产出 kind=formula 卡片并在 latex 字段填写纯 LaTeX（不含 $/$$）；"
            "后一步骤、因果后果或具体手算/对比算例必须挂在它所推导或验证的上游节点 parent_id 下（形成 2-3 层），禁止全挂总根；"
            "请尽量在 upsert_edge 中填写 ≤12 字的简短推导关系 relation（如“方差齐次推出”“导致梯度饱和”“特例验证”）。"
        ),
        micro_example=(
            "【本轮 3 层拓扑微范例 · causal_derivation】（仅示父子层级结构，严禁照抄占位词，label、quote 与 latex 必须源自本轮正文）"
            "总根 n1(issue, <本轮推导主题>, parent_id=null) → "
            "前提 n2(formula, <正文定义或前提公式>, parent_id=n1, latex=\"<对应纯 LaTeX>\") → "
            "推论 n3(conclusion, <基于该前提的推论，无则改 fact>, parent_id=n2) → "
            "算例 n4(fact, <正文特例或现象，无则略>, parent_id=n3)；"
            "对应边 relation 可填简短推导词如“前提推出”“特例验证”。"
        ),
        encourage_relation_label=True,
    ),
    "tradeoff_decision": TopologyPolicy(
        topology="tradeoff_decision",
        label="方案权衡",
        entry_mode="decision",
        sibling_order="semantic_kind",
        guidance=(
            "当前思维拓扑为【多方案权衡（tradeoff_decision）】：围绕对应议题 issue 拆出各竞争备选 option 分支（遇到「A 还是 B」并列备选时必须同时保留双方名称或拆成两张同级 option），"
            "仅对正文明确写出的优势或风险挂 pro/con 到对应 option 下，尚处「还没决定/待定」的未决要求归为 fact（待决事项）或 ghost_question，严禁反转标为 pro；"
            "有拍板结论时标为 conclusion（必附客观犀利 ai_review），严禁脑补未提及的优缺点；"
            "若本轮是与画布已有根无关的新选型议题，请用新 id 创建 parent_id=null 的并列 issue 根节点。"
        ),
        micro_example=(
            "【本轮 3 层拓扑微范例 · tradeoff_decision】（仅示父子层级结构，严禁照抄占位词，label 与 quote 必须源自本轮正文）"
            "总根 n1(issue, <本轮选型议题>, parent_id=null) → "
            "方案 n2(option, <正文备选方案1>, parent_id=n1)、n3(option, <正文备选方案2>, parent_id=n1) → "
            "利弊 n4(con, <方案1风险，无则略>, parent_id=n2)、n5(pro, <方案2优势，无则略>, parent_id=n3)。"
        ),
        encourage_relation_label=False,
    ),
    "action_breakdown": TopologyPolicy(
        topology="action_breakdown",
        label="行动拆解",
        entry_mode="daily_plan",
        sibling_order="semantic_kind",
        guidance=(
            "当前思维拓扑为【目标行动拆解（action_breakdown）】：围绕本轮核心工作/学习主线建或续接 issue 节点，"
            "必须逐条把“上午/下午/晚上/明天/打算/计划/安排”等多项并行任务拆成多张独立 action（行动计划）卡片"
            "（跨天或跨阶段时建议先建阶段子 issue，再挂对应 action），状态/心情仅作旁侧 fact；"
            "严禁只输出 1 张总根 issue 就提前结束；不要把并行计划错标成 option（备选方案），不要编造未提及的优缺点；"
            "若本轮开启了与画布已有根无关的新话题，请用新 id 创建 parent_id=null 的并列 issue 根节点。"
        ),
        micro_example=(
            "【本轮 3 层拓扑微范例 · action_breakdown】（仅示父子层级结构，严禁照抄占位词，label 与 quote 必须源自本轮正文）"
            "总根 n1(issue, <本轮核心主线>, parent_id=null) → "
            "状态 n2(fact, <正文背景或状态，无则略>, parent_id=n1)、"
            "阶段 n3(issue, <阶段1>, parent_id=n1) → "
            "n4(action, <正文行动1>, parent_id=n3)、n5(action, <正文行动2>, parent_id=n3)、"
            "阶段 n6(issue, <阶段2，无跨阶段则略>, parent_id=n1) → n7(action, <正文行动3>, parent_id=n6)。"
        ),
        encourage_relation_label=False,
    ),
    "free_reflection": TopologyPolicy(
        topology="free_reflection",
        label="复盘梳理",
        entry_mode="reflection",
        sibling_order="semantic_kind",
        guidance=(
            "当前思维拓扑为【复盘与梳理（free_reflection）】：提炼本轮核心主题建或续接 issue 节点，将用户的个人判断/观点/回答建议归为 conclusion（必附客观犀利的 ai_review），"
            "客观故障现象、事故指标、事实性根因陈述与纯背景归为 fact（不附 ai_review）、具体行动归为 action、竞争备选路径归为 option，下位细节尽量挂在对应的上位子议题或机制节点下，未提及的延伸问题仅放虚线 ghost_question；"
            "若本轮切入与画布已有根无关的新话题，请用新 id 创建 parent_id=null 的并列 issue 根节点。"
        ),
        micro_example="",
        encourage_relation_label=False,
    ),
}


def resolve_topology_policy(topology: ThinkingTopology | str | None, entry_mode: EntryMode = "reflection") -> TopologyPolicy:
    if isinstance(topology, str) and topology in TOPOLOGY_POLICIES:
        return TOPOLOGY_POLICIES[topology]  # type: ignore[index]
    mapped = ENTRY_MODE_TO_TOPOLOGY.get(entry_mode, "free_reflection")
    return TOPOLOGY_POLICIES[mapped]


def topology_to_entry_mode(topology: ThinkingTopology | str | None) -> EntryMode:
    if isinstance(topology, str) and topology in TOPOLOGY_TO_ENTRY_MODE:
        return TOPOLOGY_TO_ENTRY_MODE[topology]  # type: ignore[index]
    return "reflection"


@dataclass(frozen=True)
class GateDecision:
    should_update: bool
    thinking_move: ThinkingMove
    complexity: int
    label_mass: float
    need_rag: bool
    profile: ReasoningProfile
    gate_ms: float
    fallback: bool = False
    entry_mode: EntryMode = "reflection"
    topology: ThinkingTopology | None = None
    topology_source: TopologySource = "structural_heuristic"

    @property
    def resolved_topology(self) -> ThinkingTopology:
        if self.topology in VALID_THINKING_TOPOLOGIES:
            return self.topology  # type: ignore[return-value]
        return ENTRY_MODE_TO_TOPOLOGY.get(self.entry_mode, "free_reflection")

    @property
    def sibling_order(self) -> SiblingOrderMode:
        return TOPOLOGY_POLICIES[self.resolved_topology].sibling_order

    def to_event_dict(self, *, seq: int) -> dict[str, Any]:
        resolved = self.resolved_topology
        return {
            "seq": seq,
            "should_update": self.should_update,
            "thinking_move": self.thinking_move,
            "entry_mode": self.entry_mode,
            "topology": resolved,
            "topology_source": self.topology_source,
            "sibling_order": TOPOLOGY_POLICIES[resolved].sibling_order,
            "complexity": self.complexity,
            "label_mass": round(self.label_mass, 4),
            "need_rag": self.need_rag,
            "effort": self.profile.effort,
            "gate_ms": round(self.gate_ms, 1),
            "fallback": self.fallback,
        }


@dataclass(frozen=True)
class SidecarHint:
    ref_id: str
    source_type: str
    source_id: str
    title: str
    snippet: str
    relation: RagRelation
    confidence: float
    target_node_id: str | None = None
    created_at: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref_id": self.ref_id,
            "source_type": self.source_type,
            "source_id": self.source_id,
            "title": self.title,
            "snippet": self.snippet,
            "relation": self.relation,
            "confidence": round(float(self.confidence), 4),
            "target_node_id": self.target_node_id,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }


def compute_edit_focus_range(prev_text: str, curr_text: str) -> tuple[int, int] | None:
    """对比上轮与本轮正文，计算本轮新增或修改片段在 curr_text 中的 Unicode Code Point 半开区间。"""
    if not prev_text or not curr_text or prev_text == curr_text:
        return None
    n_prev = len(prev_text)
    n_curr = len(curr_text)
    lcp = 0
    min_len = min(n_prev, n_curr)
    while lcp < min_len and prev_text[lcp] == curr_text[lcp]:
        lcp += 1
    lcs = 0
    max_lcs = min(n_prev - lcp, n_curr - lcp)
    while lcs < max_lcs and prev_text[n_prev - 1 - lcs] == curr_text[n_curr - 1 - lcs]:
        lcs += 1
    focus_start = lcp
    focus_end = n_curr - lcs
    while focus_start < focus_end and curr_text[focus_start].isspace():
        focus_start += 1
    if focus_start >= focus_end:
        return None
    return (focus_start, focus_end)


_OUTER_QUOTE_PAIRS: tuple[tuple[str, str], ...] = (
    ("「", "」"),
    ("“", "”"),
    ('"', '"'),
    ("《", "》"),
    ("'", "'"),
)
_BLANK_CELL_SEP_RE = re.compile(r"\n[ \t]*\n")


def _strip_outer_quotes(text: str) -> str:
    cur = text.strip()
    if len(cur) >= 2:
        for left, right in _OUTER_QUOTE_PAIRS:
            if cur.startswith(left) and cur.endswith(right):
                return cur[len(left) : len(cur) - len(right)].strip()
    return cur


def _collapse_ws_with_index_map(text: str) -> tuple[str, list[int]]:
    """将连续空白折叠为单个空格，同时保留每个字符在原始字符串中的 Unicode Code Point 下标。"""
    chars: list[str] = []
    idx_map: list[int] = []
    in_ws = False
    for i, ch in enumerate(text):
        if ch.isspace():
            if chars and not in_ws:
                chars.append(" ")
                idx_map.append(i)
                in_ws = True
        else:
            chars.append(ch)
            idx_map.append(i)
            in_ws = False
    if chars and chars[-1] == " ":
        chars.pop()
        idx_map.pop()
    return "".join(chars), idx_map


def _find_exact_quote_span(
    raw_text: str,
    frag: str,
    *,
    hint_start: int | None = None,
    prefer_range: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    best_idx = -1
    best_tier = 2
    best_dist = len(raw_text) + 1
    anchor = hint_start if hint_start is not None else (prefer_range[0] if prefer_range is not None else None)
    search_from = 0
    frag_len = len(frag)
    while search_from <= len(raw_text) - frag_len:
        idx = raw_text.find(frag, search_from)
        if idx < 0:
            break
        if anchor is None and prefer_range is None:
            best_idx = idx
            break
        end_idx = idx + frag_len
        in_prefer = (
            prefer_range is not None
            and max(idx, prefer_range[0]) < min(end_idx, max(prefer_range[0] + 1, prefer_range[1]))
        )
        tier = 0 if in_prefer else 1
        dist = abs(idx - anchor) if anchor is not None else 0
        if (tier, dist) < (best_tier, best_dist):
            best_tier = tier
            best_dist = dist
            best_idx = idx
        search_from = idx + (1 if (anchor is not None or prefer_range is not None) else max(1, frag_len))
    if best_idx < 0:
        return None
    return {"start": best_idx, "end": best_idx + frag_len, "quote": frag}


def _find_ws_collapsed_quote_span(
    raw_text: str,
    frag: str,
    *,
    hint_start: int | None = None,
    prefer_range: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """在严格保持非空白字符顺序一致的前提下，容忍空白/换行折行差异并映射回逐字原文切片（拒绝跨空行拼合）。"""
    norm_frag, _ = _collapse_ws_with_index_map(frag)
    if not norm_frag:
        return None
    norm_raw, idx_map = _collapse_ws_with_index_map(raw_text)
    if not norm_raw or len(norm_frag) > len(norm_raw):
        return None
    anchor = hint_start if hint_start is not None else (prefer_range[0] if prefer_range is not None else None)
    best_span: tuple[int, int] | None = None
    best_tier = 2
    best_dist = len(raw_text) + 1
    frag_len = len(norm_frag)
    search_from = 0
    while search_from <= len(norm_raw) - frag_len:
        idx = norm_raw.find(norm_frag, search_from)
        if idx < 0:
            break
        orig_start = idx_map[idx]
        orig_end = idx_map[idx + frag_len - 1] + 1
        raw_slice = raw_text[orig_start:orig_end]
        if not _BLANK_CELL_SEP_RE.search(raw_slice):
            in_prefer = (
                prefer_range is not None
                and max(orig_start, prefer_range[0]) < min(orig_end, max(prefer_range[0] + 1, prefer_range[1]))
            )
            tier = 0 if in_prefer else 1
            dist = abs(orig_start - anchor) if anchor is not None else 0
            if (tier, dist) < (best_tier, best_dist):
                best_tier = tier
                best_dist = dist
                best_span = (orig_start, orig_end)
            if anchor is None and prefer_range is None:
                break
        search_from = idx + 1
    if best_span is None:
        return None
    s, e = best_span
    return {"start": s, "end": e, "quote": raw_text[s:e]}


def _locate_quote_slice(
    raw_text: str,
    quote: str,
    *,
    hint_start: int | None = None,
    prefer_range: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """在正文中精确定位 quote 的 Unicode Code Point 切片；重复出现时优先命中 prefer_range 并就近对齐 hint_start。"""
    frag = (quote or "").strip()
    if not raw_text or not frag:
        return None
    hit = _find_exact_quote_span(raw_text, frag, hint_start=hint_start, prefer_range=prefer_range)
    if hit is not None:
        return hit
    stripped = _strip_outer_quotes(frag)
    if stripped and stripped != frag:
        hit = _find_exact_quote_span(raw_text, stripped, hint_start=hint_start, prefer_range=prefer_range)
        if hit is not None:
            return hit
    candidate = stripped or frag
    return _find_ws_collapsed_quote_span(
        raw_text,
        candidate,
        hint_start=hint_start,
        prefer_range=prefer_range,
    )


def validate_evidence(
    raw_text: str,
    evidence: Any,
    *,
    reference_docs: dict[str, str] | None = None,
    default_hint_start: int | None = None,
    prefer_evidence_range: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """多源 Unicode Code Point 精确切片校验与自动定位；失配时降级为 None，永不中断图谱渲染。

    支持：
    - 日记正文切片（默认 ``source_type='diary_body'``）；
    - 挂载参考文献切片（``source_type='inbox_doc'`` 且传入 ``reference_docs`` 时精确反查文献原文偏移）。
    """
    if isinstance(evidence, str):
        frag = evidence.strip()
        if not frag:
            return None
        if raw_text:
            body_hit = _locate_quote_slice(
                raw_text,
                frag,
                hint_start=default_hint_start,
                prefer_range=prefer_evidence_range,
            )
            if body_hit is not None:
                return body_hit
        if reference_docs:
            for doc_id, doc_content in reference_docs.items():
                doc_hit = _locate_quote_slice(doc_content, frag)
                if doc_hit is not None:
                    return {**doc_hit, "source_type": "inbox_doc", "source_id": doc_id}
        return None

    if not isinstance(evidence, dict):
        return None
    quote = evidence.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        return None
    source_type = evidence.get("source_type")
    source_id = evidence.get("source_id")
    chunk_id = evidence.get("chunk_id")
    start = evidence.get("start")
    end = evidence.get("end")
    hint = start if type(start) is int else None
    body_hint = hint if hint is not None else default_hint_start
    body_prefer = prefer_evidence_range if hint is None else None

    if source_type == "inbox_doc" and reference_docs:
        target_doc_id = str(source_id or "").strip()
        target_content = reference_docs.get(target_doc_id) if target_doc_id else None
        if target_content is not None:
            if (
                type(start) is int
                and type(end) is int
                and 0 <= start < end <= len(target_content)
                and target_content[start:end] == quote
            ):
                res: dict[str, Any] = {
                    "start": start,
                    "end": end,
                    "quote": quote,
                    "source_type": "inbox_doc",
                    "source_id": target_doc_id,
                }
                if isinstance(chunk_id, str) and chunk_id.strip():
                    res["chunk_id"] = chunk_id.strip()
                return res
            located = _locate_quote_slice(target_content, quote, hint_start=hint)
            if located is not None:
                res = {**located, "source_type": "inbox_doc", "source_id": target_doc_id}
                if isinstance(chunk_id, str) and chunk_id.strip():
                    res["chunk_id"] = chunk_id.strip()
                return res
        # 指定 doc_id 未命中时，在已挂载文献池内跨文档精确反查
        for doc_id, doc_content in reference_docs.items():
            located = _locate_quote_slice(doc_content, quote)
            if located is not None:
                return {**located, "source_type": "inbox_doc", "source_id": doc_id}
        return None

    if raw_text:
        if (
            type(start) is int
            and type(end) is int
            and 0 <= start < end <= len(raw_text)
            and raw_text[start:end] == quote
        ):
            res = {"start": start, "end": end, "quote": quote}
            if source_type in ("diary_body", "node_note"):
                res["source_type"] = source_type
            if isinstance(source_id, str) and source_id.strip():
                res["source_id"] = source_id.strip()
            return res
        located = _locate_quote_slice(
            raw_text,
            quote,
            hint_start=body_hint,
            prefer_range=body_prefer,
        )
        if located is not None:
            if source_type in ("diary_body", "node_note"):
                located["source_type"] = source_type
            if isinstance(source_id, str) and source_id.strip():
                located["source_id"] = source_id.strip()
            return located

    if reference_docs:
        for doc_id, doc_content in reference_docs.items():
            located = _locate_quote_slice(doc_content, quote)
            if located is not None:
                return {**located, "source_type": "inbox_doc", "source_id": doc_id}
    return None


_ASCII_SQRT_RE = re.compile(r"(?<!\\)\bsqrt\s*\(([^()]+)\)")
_ASCII_MATH_OP_RE = re.compile(r"(?<!\\)\b(softmax|argmax|argmin)\s*\(")
_LATEX_TEXT_SPAN_RE = re.compile(r"(\\(?:text|textrm|texttt|textbf|textit)\s*\{[^{}]*\})")
_LATEX_PROTECTED_SPAN_RE = re.compile(
    r"(\\(?:text|textrm|texttt|textbf|textit|mathrm|operatorname)\s*\{[^{}]*\})"
)
_LATEX_WRAPPED_CMD_RE = re.compile(
    r"\\(?:text|textrm|texttt|textbf|textit|mathrm|operatorname|mathbf|mathit|mathsf|mathtt)\s*$"
)
_SNAKE_IDENT_TOKEN_RE = re.compile(
    r"(?<![\\A-Za-z0-9_])[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)+(?![A-Za-z0-9_])"
)
_BARE_UNIT_TOKEN_RE = re.compile(
    r"(?<![A-Za-z_])(\d+(?:\.\d+)?)\s*(GiB|MiB|KiB|TiB|PiB|GB/s|MB/s|KB/s|tok/s|GB|MB|KB|TB|PB|kHz|MHz|GHz|Hz|ms|us|ns|fps|QPS|TPS)(?![A-Za-z0-9_])"
)
_BARE_ENGLISH_CONNECTOR_RE = re.compile(
    r"(?:\s*[,;]\s*(?:[Ww]hen|[Ww]here|otherwise|given|then|if|and)|\s+(?:when|where|otherwise|given|then|if|and))(?:\s*[,;]\s*|\s+)"
)
_SIMPLE_DENOM_ATOM_RE = re.compile(
    r"^(?:\d+(?:\.\d+)?(?:\s*\\sqrt\{[^{}]+\})?|\\[A-Za-z]+(?:\{[^{}]*\}|_[A-Za-z0-9]+|_\{[^{}]*\})*|[A-Za-z](?:_[A-Za-z0-9]+|_\{[^{}]*\})?|\d+(?:\.\d+)?)(?:\^(?:\{[^{}]*\}|[A-Za-z0-9]+))?$"
)
_DAILY_NOTE_NON_FACT_CUE_RE = re.compile(
    r"(?:打算|安排|待办|任务|清单|计划|目标|项目|工作|读研|跳槽|开发|上线|重构|学习|复习|备考|评审|开会|汇报|需求|排查|调试|测试|压测|决定|纠结|权衡|比较|对比|怎么选|如何选|应该选|是否要|是不是|该不该|要不要|或者|还是|bug|Bug)"
)
_NEGATED_PLAN_PHRASE_RE = re.compile(
    r"(?:不想|不打算|不做|没有|没|无需|不必)[^。！？!?；;\n]{0,12}计划"
)
_TRAILING_PARTIAL_CMD_RE = re.compile(r"\\[A-Za-z]*$")
_CTRL_LATEX_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\x0c(?=[A-Za-z])"), r"\\f"),
    (re.compile(r"\x08(?=[A-Za-z])"), r"\\b"),
    (re.compile(r"\t(?=(?:ext|extrm|extbf|extit|exttt|imes|heta|au|an|o|riangle|ilde|frac)\b)"), r"\\t"),
    (re.compile(r"\r(?=(?:ho|ight|ightarrow|angle|eal|m)\b)"), r"\\r"),
    (re.compile(r"\n(?=(?:eq|e|abla|u|otin|eg|ewline|i)\b)"), r"\\n"),
)
_UNICODE_SUP_MAP: dict[str, str] = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻", "0123456789+-")
_UNICODE_SUB_MAP: dict[str, str] = str.maketrans("₀₁₂₃₄₅₆₇₈₉", "0123456789")
_UNICODE_SUP_RUN_RE = re.compile(r"[⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻]+")
_UNICODE_SUB_RUN_RE = re.compile(r"[₀₁₂₃₄₅₆₇₈₉]+")
_UNICODE_MATH_TO_LATEX: dict[str, str] = {
    "α": r"\alpha", "β": r"\beta", "γ": r"\gamma", "δ": r"\delta",
    "ε": r"\epsilon", "ϵ": r"\epsilon", "ζ": r"\zeta", "η": r"\eta",
    "θ": r"\theta", "ϑ": r"\vartheta", "ι": r"\iota", "κ": r"\kappa",
    "λ": r"\lambda", "μ": r"\mu", "ν": r"\nu", "ξ": r"\xi",
    "π": r"\pi", "ϖ": r"\varpi", "ρ": r"\rho", "ϱ": r"\varrho",
    "σ": r"\sigma", "ς": r"\varsigma", "τ": r"\tau", "υ": r"\upsilon",
    "φ": r"\phi", "ϕ": r"\varphi", "χ": r"\chi", "ψ": r"\psi", "ω": r"\omega",
    "Γ": r"\Gamma", "Δ": r"\Delta", "Θ": r"\Theta", "Λ": r"\Lambda",
    "Ξ": r"\Xi", "Π": r"\Pi", "Σ": r"\Sigma", "Υ": r"\Upsilon",
    "Φ": r"\Phi", "Ψ": r"\Psi", "Ω": r"\Omega",
    "∑": r"\sum", "∏": r"\prod", "∫": r"\int", "∞": r"\infty",
    "∂": r"\partial", "∇": r"\nabla", "∀": r"\forall", "∃": r"\exists",
    "∈": r"\in", "∉": r"\notin", "⊆": r"\subseteq", "⊇": r"\supseteq",
    "⊂": r"\subset", "⊃": r"\supset", "∪": r"\cup", "∩": r"\cap",
    "→": r"\rightarrow", "←": r"\leftarrow", "⇒": r"\Rightarrow",
    "⇐": r"\Leftarrow", "⇔": r"\Leftrightarrow", "↦": r"\mapsto",
    "÷": r"\div", "−": "-", "⋅": r"\cdot", "⋯": r"\cdots", "…": r"\ldots",
    "∼": r"\sim", "≃": r"\simeq", "≡": r"\equiv", "∝": r"\propto",
    "⊥": r"\perp", "∥": r"\parallel", "⟨": r"\langle", "⟩": r"\rangle",
}
_UNICODE_MATH_CHAR_RE = re.compile(
    "[" + "".join(re.escape(ch) for ch in _UNICODE_MATH_TO_LATEX) + "]"
)
_TEXT_BRACE_CMDS: frozenset[str] = frozenset(
    {"text", "textrm", "textbf", "textit", "texttt", "textsf", "textup", "textsl", "textnormal", "operatorname"}
)
_KNOWN_LATEX_COMMANDS: frozenset[str] = frozenset(
    {
        # Greek lowercase/uppercase & variants
        "alpha", "beta", "gamma", "delta", "epsilon", "varepsilon", "zeta", "eta",
        "theta", "vartheta", "iota", "kappa", "varkappa", "lambda", "mu", "nu", "xi",
        "omicron", "pi", "varpi", "rho", "varrho", "sigma", "varsigma", "tau", "upsilon",
        "phi", "varphi", "chi", "psi", "omega", "Gamma", "Delta", "Theta", "Lambda",
        "Xi", "Pi", "Sigma", "Upsilon", "Phi", "Psi", "Omega", "digamma",
        "varGamma", "varDelta", "varTheta", "varLambda", "varXi", "varPi", "varSigma",
        "varUpsilon", "varPhi", "varPsi", "varOmega",
        # Structure, fractions, roots, binomials, environments
        "frac", "dfrac", "tfrac", "cfrac", "sqrt", "binom", "dbinom", "tbinom", "choose",
        "atop", "over", "begin", "end", "left", "right", "middle", "big", "Big", "bigg",
        "Bigg", "bigl", "bigr", "bigm", "Bigr", "Bigl", "Bigm", "biggl", "biggr", "biggm",
        "Biggl", "Biggr", "Biggm", "newline", "cr", "hline", "substack", "boxed",
        # Text, fonts, operators
        "text", "textrm", "textbf", "textit", "texttt", "textsf", "textup", "textsl",
        "textmd", "textnormal", "emph", "mathrm", "mathbf", "mathcal", "mathbb", "mathfrak",
        "mathsf", "mathtt", "mathit", "mathnormal", "boldsymbol", "bm", "pmb", "rm", "bf",
        "it", "sf", "tt", "cal", "operatorname", "operatornamewithlimits", "limits",
        "nolimits", "displaylimits", "displaystyle", "textstyle", "scriptstyle",
        "scriptscriptstyle", "color", "textcolor", "cancel", "bcancel", "xcancel",
        # Large operators & functions
        "sum", "prod", "coprod", "int", "iint", "iiint", "oint", "bigcup", "bigcap",
        "bigoplus", "bigotimes", "bigvee", "bigwedge", "bigsqcup", "bigodot", "biguplus",
        "lim", "liminf", "limsup", "log", "ln", "lg", "exp", "sin", "cos", "tan", "cot",
        "sec", "csc", "arcsin", "arccos", "arctan", "sinh", "cosh", "tanh", "coth",
        "max", "min", "sup", "inf", "arg", "det", "dim", "deg", "gcd", "hom", "ker",
        "Pr", "mod", "bmod", "pmod", "pod", "erf", "erfc",
        # Relations & logic
        "le", "leq", "leqslant", "leqq", "ge", "geq", "geqslant", "geqq", "ne", "neq",
        "approx", "equiv", "sim", "simeq", "cong", "propto", "doteq", "triangleq",
        "asymp", "prec", "succ", "preceq", "succeq", "ll", "gg", "lesssim", "gtrsim",
        "in", "notin", "ni", "subset", "subseteq", "subsetneq", "supset", "supseteq",
        "supsetneq", "sqsubset", "sqsubseteq", "sqsupset", "sqsupseteq", "cup", "cap",
        "setminus", "smallsetminus", "uplus", "sqcup", "sqcap", "emptyset", "varnothing",
        "forall", "exists", "nexists", "not", "neg", "lnot", "land", "lor", "wedge", "vee",
        "mid", "nmid", "perp", "parallel", "models", "vdash", "dashv",
        # Binary ops & symbols
        "cdot", "cdots", "ldots", "vdots", "ddots", "dots", "dotsb", "dotsc", "dotsi",
        "dotsm", "dotso", "times", "div", "pm", "mp", "oplus", "otimes", "odot", "circ",
        "bullet", "star", "dagger", "ddagger", "diamond", "bigcirc", "nabla", "partial",
        "infty", "ell", "hbar", "hslash", "Re", "Im", "aleph", "wp", "prime", "imath",
        "jmath", "top", "bot", "surd", "angle", "triangle", "triangledown", "triangleleft",
        "triangleright", "square", "blacksquare", "Box", "Diamond", "lozenge", "checkmark",
        "flat", "natural", "sharp", "degree", "bowtie", "frown", "smile", "wr", "colon",
        # Arrows
        "to", "mapsto", "longmapsto", "rightarrow", "leftarrow", "leftrightarrow",
        "Rightarrow", "Leftarrow", "Leftrightarrow", "implies", "iff", "impliedby",
        "longleftarrow", "longrightarrow", "longleftrightarrow", "Longleftarrow",
        "Longrightarrow", "Longleftrightarrow", "uparrow", "downarrow", "updownarrow",
        "Uparrow", "Downarrow", "Updownarrow", "hookrightarrow", "hookleftarrow",
        "xrightarrow", "xleftarrow", "nearrow", "searrow", "swarrow", "nwarrow",
        # Delimiters & accents
        "lfloor", "rfloor", "lceil", "rceil", "langle", "rangle", "lvert", "rvert",
        "lVert", "rVert", "vert", "Vert", "backslash", "overline", "underline",
        "overbrace", "underbrace", "overset", "underset", "stackrel", "hat", "widehat",
        "tilde", "widetilde", "bar", "vec", "dot", "ddot", "dddot", "check", "acute",
        "grave", "breve", "mathring", "overrightarrow", "overleftarrow",
        "underrightarrow", "underleftarrow",
        # Spacing & sizing
        "quad", "qquad", "enspace", "thinspace", "medspace", "thickspace", "negthinspace",
        "hspace", "vspace", "kern", "mkern", "phantom", "hphantom", "vphantom", "tag",
        "tiny", "scriptsize", "footnotesize", "small", "normalsize", "large", "Large",
        "LARGE", "huge", "Huge", "mathclap", "mathllap", "mathrlap", "llap", "rlap", "clap",
    }
)
_BARE_BRACE_CMD_RE = re.compile(
    r"(?<![\\A-Za-z])"
    r"(text|textrm|textbf|textit|texttt|mathrm|mathbf|mathcal|mathbb|operatorname|frac|dfrac|tfrac|sqrt|overline|underline|widehat|hat|bar|tilde|vec)"
    r"\s*\{"
)
_BARE_LATEX_COMMANDS: tuple[str, ...] = (
    "subseteq", "supseteq", "subset", "supset",
    "rightarrow", "leftarrow", "Rightarrow", "Leftarrow", "implies", "iff", "mapsto",
    "varepsilon", "vartheta", "varpi", "varrho", "varsigma", "varphi",
    "epsilon", "lambda", "partial", "approx", "propto", "forall", "exists",
    "cdots", "ldots", "nabla", "infty", "equiv", "simeq", "times", "notin",
    "qquad", "quad", "cdot", "dots", "leq", "geq", "neq", "pm", "mp",
    "Gamma", "Delta", "Theta", "Lambda", "Sigma", "Upsilon", "Phi", "Psi", "Omega",
    "alpha", "gamma", "delta", "theta", "kappa", "sigma", "omega",
    "beta", "zeta", "iota", "upsilon", "eta", "rho", "tau", "phi", "chi", "psi", "mu", "nu", "xi", "pi",
    "le", "ge", "ne",
)
_CONTEXTUAL_BARE_REL_COMMANDS: frozenset[str] = frozenset({"le", "ge", "ne"})
_NON_OPERAND_LATEX_CMDS: frozenset[str] = frozenset(
    {
        "quad", "qquad", "enspace", "thinspace", "medspace", "thickspace",
        "frac", "dfrac", "tfrac", "cfrac", "sqrt",
        "text", "textrm", "textbf", "textit", "texttt", "operatorname",
        "left", "right", "le", "leq", "ge", "geq", "ne", "neq",
        "approx", "equiv", "sim", "simeq", "propto",
        "to", "mapsto", "rightarrow", "leftarrow", "Rightarrow", "Leftarrow", "implies", "iff",
        "in", "notin", "subset", "subseteq", "supset", "supseteq",
        "cdot", "times", "div", "pm", "mp", "sum", "prod", "int", "lim",
    }
)
_BARE_LATEX_CMD_RE = re.compile(
    r"(?<![\\A-Za-z])(" + "|".join(_BARE_LATEX_COMMANDS) + r")(?![A-Za-z])"
)
_CANONICAL_GREEK_MACROS: dict[str, str] = {
    "alpha": "alpha", "beta": "beta", "gamma": "gamma", "delta": "delta",
    "epsilon": "epsilon", "varepsilon": "epsilon", "zeta": "zeta", "eta": "eta",
    "theta": "theta", "vartheta": "theta", "iota": "iota", "kappa": "kappa", "varkappa": "kappa",
    "lambda": "lambda", "mu": "mu", "nu": "nu", "xi": "xi",
    "pi": "pi", "varpi": "pi", "rho": "rho", "varrho": "rho",
    "sigma": "sigma", "varsigma": "sigma", "tau": "tau", "upsilon": "upsilon",
    "phi": "phi", "varphi": "phi", "chi": "chi", "psi": "psi", "omega": "omega",
    "Gamma": "Gamma", "Delta": "Delta", "Theta": "Theta", "Lambda": "Lambda",
    "Xi": "Xi", "Pi": "Pi", "Sigma": "Sigma", "Upsilon": "Upsilon",
    "Phi": "Phi", "Psi": "Psi", "Omega": "Omega",
}
_GREEK_UNICODE_TO_CANON: dict[str, str] = {
    ch: _CANONICAL_GREEK_MACROS[cmd[1:]]
    for ch, cmd in _UNICODE_MATH_TO_LATEX.items()
    if cmd.startswith("\\") and cmd[1:] in _CANONICAL_GREEK_MACROS
}
_LATEX_MACRO_SCAN_RE = re.compile(r"\\([A-Za-z]+)")
_PURE_OPERATOR_SEG_RE = re.compile(r"^(?:[=<>+\-*/]|\\(?:le|leq|ge|geq|ne|neq|approx|equiv|propto))$")
_DANGLING_OPERATOR_END_RE = re.compile(r"(?:[=<>+\-*/]|\\(?:le|leq|ge|geq|ne|neq|approx|equiv|propto))$")
_INLINE_DELIMITED_MATH_RE = re.compile(
    r"\$\$([\s\S]+?)\$\$|\\\[([\s\S]+?)\\\]|\\\(([\s\S]+?)\\\)|(?<!\\)(?<!\$)\$([^$\n]{1,600}?)(?<!\\)\$(?!\$)"
)
_MATH_LIKE_CONTENT_RE = re.compile(r"[=<>+\-*/^_\\]|(?<![A-Za-z])[A-Za-z](?![A-Za-z])")
_PURE_MATH_GAP_RE = re.compile(r"^[=+\-*/<>≤≥≠≈→⇒↔]+$")
_HAS_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_TRIVIAL_SYMBOL_LATEX_RE = re.compile(
    r"^(?:\\[A-Za-z]+|[A-Za-z])(?:_(?:\{[A-Za-z0-9,\s]+\}|[A-Za-z0-9])|\^(?:\{[A-Za-z0-9,\s]+\}|[A-Za-z0-9]))*$"
)
_MALFORMED_FORMULA_LABEL_HINTS: tuple[str, ...] = (
    "空公式", "缺失", "未闭合", "异常", "损坏", "非法", "报错", "错误", "残缺", "截断", "未知宏", "无效宏",
)
_EMPTY_MATH_DELIM_RE = re.compile(
    r"\$\$\s*\$\$|\\\[\s*\\\]|\\\(\s*\\\)|(?<!\\)(?<!\$)\$(?!\$)\s*(?<!\\)(?<!\$)\$(?!\$)"
)
_BLOCK_REVIEW_MATH_RE = re.compile(r"(?<!\\)\$\$([\s\S]{0,240}?)(?<!\\)\$\$")
_INLINE_REVIEW_MATH_UNWRAP_RE = re.compile(
    r"(?<!\\)(?<!\$)\$(?!\$)([^$\n\u4e00-\u9fff]{0,120}?)(?<!\\)(?<!\$)\$(?!\$)"
)
_INLINE_REVIEW_MATH_RE = re.compile(r"(?<!\\)(?<!\$)\$([^$\n]{1,120}?)(?<!\\)\$(?!\$)")
_PURE_CURRENCY_RE = re.compile(r"^\d+(?:[.,]\d+)?$")
_PURE_NUMERIC_CONST_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_FRAC_CMD_RE = re.compile(r"\\(?:frac|dfrac|tfrac)(?![A-Za-z])")
_SQRT_CMD_RE = re.compile(r"\\sqrt(?![A-Za-z])")
_REL_OP_AFTER_SYMBOL_RE = re.compile(
    r"^(?:=|\\le(?:q)?(?![A-Za-z])|\\ge(?:q)?(?![A-Za-z])|\\approx(?![A-Za-z])|\\ne(?:q)?(?![A-Za-z])|<|>|\\equiv(?![A-Za-z])|\\propto(?![A-Za-z]))"
)
_FORMULA_GENUINE_OP_RE = re.compile(
    r"(?:=|\\le(?:q)?(?![A-Za-z])|\\ge(?:q)?(?![A-Za-z])|\\approx(?![A-Za-z])|\\ne(?:q)?(?![A-Za-z])|<|>|"
    r"\\frac|\\dfrac|\\tfrac|\\sqrt|\\sum|\\prod|\\int|\\cdot|\\times)"
)
_LEADING_FORMULA_FILLER_RE = re.compile(
    r"^(?:另外(?:检验|验证|检查)?|以及|并且|且|当|若|如果|其中|满足|还有|同时|再如|例如|比如|已知|假设|令|设|求|推导)+"
)
_DOMAIN_GENERIC_BIGRAMS: frozenset[str] = frozenset(
    {
        "今天", "今日", "当前", "进行", "一个", "相关", "内容", "主要", "情况", "方面", "问题",
        "可以", "需要", "建议", "原因", "方案", "分析", "通过", "出现", "导致", "满足", "计算",
        "上限", "推导", "时间", "系统", "环境", "模型", "参数", "结果", "影响", "约束", "条件",
        "生产", "设计", "工程", "复盘", "梳理", "觉得", "感觉", "时候", "比较", "非常", "有点",
        "一下", "自己", "整个人", "整个",
    }
)
_CROSS_PARA_CONTINUATION_RE = re.compile(
    r"^(?:因此|所以|综上|基于此|上述|结合上文|对应上面|由此|接着|其次|此外|同时|另外)"
)
_EXTENDED_TECH_HINTS: tuple[str, ...] = (
    "故障", "共识", "租约", "集群", "数据库", "内核", "网关", "节点", "主从", "双主",
    "心跳", "选举", "时钟", "脏读", "停顿", "机房", "链路", "部署", "索引",
)
_ASCII_REL_REPLACEMENTS: tuple[tuple[str, str], ...] = (
    ("<=", r" \le "),
    (">=", r" \ge "),
    ("!=", r" \ne "),
    ("≤", r" \le "),
    ("≥", r" \ge "),
    ("≠", r" \ne "),
    ("≈", r" \approx "),
    ("·", r" \cdot "),
    ("×", r" \times "),
    ("±", r" \pm "),
)
_FORMULA_LABEL_SUFFIX_RE = re.compile(
    r"(?:核心|主要|平均|系统|数学|关键)?(?:公式|方程|不等式|表达式|关系式|关系|条件|约束|定义|推导|模型|计算式|计算)+$"
)
_FORMULA_GENERIC_TERMS: frozenset[str] = frozenset(
    {"公式", "方程", "不等式", "表达式", "条件", "约束", "关系", "定义", "推导", "模型", "计算", "满足", "保证", "核心", "系统", "数学", "主要"}
)
_CLAUSE_BOUNDARY_CHARS: frozenset[str] = frozenset("\n。！？!?；;，,")
_DAILY_NOTE_SCENE_HINTS: tuple[str, ...] = (
    "冰美式", "咖啡", "奶茶", "散步", "遛弯", "慢走", "小雨", "下雨", "阳光", "微风", "天气",
    "路面", "湿漉漉", "早上", "清晨", "傍晚", "早餐", "午饭", "午餐", "晚饭", "晚餐",
    "出门", "回家", "公园", "河边", "路边", "晒太阳", "缓过来", "买了一杯", "发呆", "放空", "松弛", "舒缓",
    "桂花", "打盹",
)
_TECH_OR_DECISION_HINTS: tuple[str, ...] = (
    "选型", "架构", "方案", "LRU", "LFU", "Redis", "Raft", "Kafka", "SQL", "HTTP", "API",
    "KV", "Cache", "缓存", "淘汰", "事务", "分片", "算法", "推导", "公式", "方程", "不等式",
    "延迟", "吞吐", "报错", "崩溃", "故障", "并发", "内存", "显存", "字节", "排队论",
)


def _restore_json_escaped_latex(raw: str) -> str:
    text = raw
    for pat, repl in _CTRL_LATEX_PATTERNS:
        text = pat.sub(repl, text)
    text = text.replace("\x0c", " ").replace("\x08", "")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _is_unescaped(text: str, pos: int) -> bool:
    backslashes = 0
    k = pos - 1
    while k >= 0 and text[k] == "\\":
        backslashes += 1
        k -= 1
    return (backslashes % 2) == 0


def _strip_latex_text_spans(expr: str) -> str:
    return _LATEX_TEXT_SPAN_RE.sub(" ", expr)


def _has_balanced_braces(expr: str) -> bool:
    depth = 0
    for i, ch in enumerate(expr):
        if not _is_unescaped(expr, i):
            continue
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _consume_brace_group(text: str, start: int) -> tuple[str, int] | None:
    n = len(text)
    pos = start
    while pos < n and text[pos].isspace():
        pos += 1
    if pos >= n or text[pos] != "{":
        return None
    depth = 1
    scan = pos + 1
    while scan < n and depth > 0:
        ch = text[scan]
        if _is_unescaped(text, scan):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
        scan += 1
    if depth != 0:
        return None
    return text[pos + 1 : scan - 1], scan


def _has_empty_required_math_arg(expr: str) -> bool:
    for m in _FRAC_CMD_RE.finditer(expr):
        first = _consume_brace_group(expr, m.end())
        if first is None:
            continue
        if not first[0].strip():
            return True
        second = _consume_brace_group(expr, first[1])
        if second is not None and not second[0].strip():
            return True
    for m in _SQRT_CMD_RE.finditer(expr):
        pos = m.end()
        while pos < len(expr) and expr[pos].isspace():
            pos += 1
        if pos < len(expr) and expr[pos] == "[":
            close_b = expr.find("]", pos + 1)
            if close_b >= 0:
                pos = close_b + 1
        radicand = _consume_brace_group(expr, pos)
        if radicand is not None and not radicand[0].strip():
            return True
    return False


def _has_unknown_latex_command(expr: str) -> bool:
    """扫描数学表达式中的控制序列，拒绝未知/截断宏（如 \\fr、\\sq、\\al）与悬空单反斜杠。"""
    n = len(expr)
    i = 0
    while i < n:
        ch = expr[i]
        if ch != "\\":
            i += 1
            continue
        if i + 1 >= n:
            return True
        nxt = expr[i + 1]
        if nxt == "\\":
            i += 2
            continue
        if nxt.isalpha():
            j = i + 2
            while j < n and expr[j].isalpha():
                j += 1
            cmd = expr[i + 1 : j]
            if cmd not in _KNOWN_LATEX_COMMANDS:
                return True
            if cmd in _TEXT_BRACE_CMDS:
                group = _consume_brace_group(expr, j)
                if group is not None:
                    i = group[1]
                    continue
            i = j
            continue
        i += 2
    return False


def _extract_raw_delimited_math_inners(text: str) -> list[str]:
    """扫描原始定界符内的数学切片（不过滤非法宏），用于识别模型吞反斜杠的截断宏。"""
    inners: list[str] = []
    n = len(text)
    i = 0
    while i < n:
        if text.startswith("$$", i) and _is_unescaped(text, i):
            close_idx = text.find("$$", i + 2)
            while close_idx >= 0 and not _is_unescaped(text, close_idx):
                close_idx = text.find("$$", close_idx + 2)
            if close_idx < 0:
                i += 2
                continue
            inner = text[i + 2 : close_idx].strip()
            if inner and not _HAS_CJK_RE.search(_strip_latex_text_spans(inner)):
                inners.append(inner)
            i = close_idx + 2
            continue
        if text.startswith("\\[", i) and _is_unescaped(text, i):
            close_idx = text.find("\\]", i + 2)
            if close_idx < 0:
                i += 2
                continue
            inner = text[i + 2 : close_idx].strip()
            if inner:
                inners.append(inner)
            i = close_idx + 2
            continue
        if text.startswith("\\(", i) and _is_unescaped(text, i):
            close_idx = text.find("\\)", i + 2)
            if close_idx < 0:
                i += 2
                continue
            inner = text[i + 2 : close_idx].strip()
            if inner:
                inners.append(inner)
            i = close_idx + 2
            continue
        if text[i] == "$" and _is_unescaped(text, i) and not (i + 1 < n and text[i + 1] == "$"):
            j = i + 1
            close_idx = -1
            while j < min(n, i + 1 + MAX_LATEX_CHARS + 1):
                if text[j] == "\n":
                    break
                if text[j] == "$" and _is_unescaped(text, j):
                    if j + 1 < n and text[j + 1] == "$":
                        break
                    close_idx = j
                    break
                j += 1
            if close_idx < 0:
                i += 1
                continue
            inner = text[i + 1 : close_idx].strip()
            if inner and not _HAS_CJK_RE.search(_strip_latex_text_spans(inner)):
                inners.append(inner)
            i = close_idx + 1
            continue
        i += 1
    return inners


def _matches_stripped_invalid_macro_in_quote(
    raw_latex: str,
    quote_texts: list[str],
    *,
    raw_text: str = "",
) -> bool:
    """若 quote（或正文且无同名合法公式）中的原始定界符公式含截断/未知宏（如 $E = \\fr$），拦截模型静默吞反斜杠后的 E = fr。"""
    norm_latex = re.sub(r"[\\\s]+", "", raw_latex or "")
    if not norm_latex:
        return False
    compact_latex = re.sub(r"\s+", "", raw_latex or "")

    def _scan_texts(texts: list[str]) -> bool:
        for q in texts:
            if not q or "\\" not in q:
                continue
            for inner in _extract_raw_delimited_math_inners(q):
                if "\\" not in inner or not _has_unknown_latex_command(inner):
                    continue
                if re.sub(r"\s+", "", inner) == compact_latex:
                    return True
                if re.sub(r"[\\\s]+", "", inner) == norm_latex:
                    return True
        return False

    if _scan_texts(quote_texts):
        return True
    if raw_text and "\\" in raw_text:
        has_valid_match = any(
            not _has_unknown_latex_command(inner)
            and re.sub(r"[\\\s]+", "", inner) == norm_latex
            for inner in _extract_raw_delimited_math_inners(raw_text)
        )
        if not has_valid_match and _scan_texts([raw_text]):
            return True
    return False


def _is_degenerate_formula_latex(expr: str) -> bool:
    """识别模型解码退化导致的重复循环公式（如 'T_{p99}=0; T_{p99}=0'、'B = B = B = B' 或 599 字符残缺 '= ; =' 循环）。"""
    cleaned = (expr or "").strip()
    if not cleaned or "\\begin{" in cleaned:
        return False
    segments = _split_top_level_formula_segments(cleaned)
    norm_segs = [re.sub(r"\s+", "", seg) for seg in segments if seg.strip()]
    if len(norm_segs) >= 2:
        counts = Counter(norm_segs)
        most_common_count = counts.most_common(1)[0][1]
        if len(counts) == 1:
            return True
        if most_common_count >= 3:
            return True
        if len(norm_segs) >= 4 and (len(counts) / len(norm_segs)) <= 0.5:
            return True
        if len(norm_segs) >= 3:
            dangling_or_bare = sum(
                1
                for ns in norm_segs
                if _PURE_OPERATOR_SEG_RE.fullmatch(ns) or _DANGLING_OPERATOR_END_RE.search(ns)
            )
            if dangling_or_bare >= 2:
                return True
    eq_parts = [re.sub(r"\s+", "", part) for part in cleaned.split("=") if part.strip()]
    if len(eq_parts) >= 4 and len(cleaned) >= 16 and len(set(eq_parts)) <= 2:
        return True
    return False


def _extract_canonical_greek_symbols(text: str, *, include_unicode: bool = False) -> set[str]:
    """提取公式或正文中的规范化希腊字母集合（统一 \\varphi->phi 等变体），用于拦截幻觉符号。"""
    if not text:
        return set()
    outside = _strip_latex_text_spans(text)
    symbols: set[str] = set()
    for match in _LATEX_MACRO_SCAN_RE.finditer(outside):
        canon = _CANONICAL_GREEK_MACROS.get(match.group(1))
        if canon:
            symbols.add(canon)
    if include_unicode:
        for ch in outside:
            canon = _GREEK_UNICODE_TO_CANON.get(ch)
            if canon:
                symbols.add(canon)
    return symbols


def _has_hallucinated_formula_symbols(expr: str, raw_text: str) -> bool:
    """若公式包含正文完全不存在的希腊符号宏（如捏造 \\phi），判定为幻觉公式。"""
    if not expr or not raw_text:
        return False
    expr_syms = _extract_canonical_greek_symbols(expr, include_unicode=True)
    if not expr_syms:
        return False
    body_syms = _extract_canonical_greek_symbols(raw_text, include_unicode=True)
    return not expr_syms.issubset(body_syms)


def _is_standalone_bare_rel_op(before_all: str, seg: str, start: int, end: int, after_all: str) -> bool:
    """仅在独立二元关系上下文边界内还原缺失反斜杠的 le/ge/ne，避开 M_{le}、le_1、x = le 等非关系符写法。"""
    if start > 0 and seg[start - 1] in ("_", "^"):
        return False
    if end < len(seg) and (seg[end].isdigit() or seg[end] == "_"):
        return False
    left_all = (before_all + seg[:start]).rstrip()
    if not left_all:
        return False
    last_ch = left_all[-1]
    if last_ch not in ")]}'" and not last_ch.isalnum():
        return False
    prev_cmd = re.search(r"\\([A-Za-z]+)$", left_all)
    if prev_cmd and prev_cmd.group(1) in _NON_OPERAND_LATEX_CMDS:
        return False
    right_all = (seg[end:] + after_all).lstrip()
    if not right_all:
        return False
    first_r = right_all[0]
    return first_r.isalnum() or first_r in "\\({[+-|√"


def _replace_bare_latex_commands(before_all: str, seg: str, after_all: str) -> str:
    def _repl(match: re.Match[str]) -> str:
        cmd = match.group(1)
        if cmd in _CONTEXTUAL_BARE_REL_COMMANDS:
            if not _is_standalone_bare_rel_op(before_all, seg, match.start(), match.end(), after_all):
                return cmd
        return f"\\{cmd}"

    return _BARE_LATEX_CMD_RE.sub(_repl, seg)


def _is_valid_formula_latex(expr: str, *, allow_unbalanced: bool = False) -> bool:
    """校验表达式是否为合法纯 LaTeX 数学式（拒绝纯中文/裸中文混排、未知或截断宏、空宏参数、失衡花括号与退化重复循环）。"""
    cleaned = (expr or "").strip()
    if not cleaned:
        return False
    outside = _strip_latex_text_spans(cleaned)
    if _HAS_CJK_RE.search(outside):
        return False
    if not _MATH_LIKE_CONTENT_RE.search(outside) and not _PURE_NUMERIC_CONST_RE.fullmatch(outside.strip()):
        return False
    if _has_unknown_latex_command(cleaned):
        return False
    if _has_empty_required_math_arg(cleaned):
        return False
    if not allow_unbalanced and not _has_balanced_braces(cleaned):
        return False
    if _is_degenerate_formula_latex(cleaned):
        return False
    return True


def _is_trivial_symbol_latex(latex: str) -> bool:
    """判定 LaTeX 是否仅为孤立变量/单符号（如 d_k、T_{p99}、\\gamma），不含算符或关系式。"""
    cleaned = (latex or "").strip()
    if not cleaned or len(cleaned) > 24:
        return False
    return bool(_TRIVIAL_SYMBOL_LATEX_RE.fullmatch(cleaned))


def _extract_explicit_math_spans(text: str) -> list[tuple[int, int, str]]:
    """确定性扫描显式数学定界符：消费空 $ $ 防跨段错配，失衡/含裸中文的未闭合 $ 不吞掉后续合法公式。"""
    spans: list[tuple[int, int, str]] = []
    n = len(text)
    i = 0
    while i < n:
        if text.startswith("$$", i) and _is_unescaped(text, i):
            j = i + 2
            close_idx = -1
            while j < n - 1:
                if text.startswith("$$", j) and _is_unescaped(text, j):
                    close_idx = j
                    break
                j += 1
            if close_idx < 0:
                i += 2
                continue
            inner = text[i + 2 : close_idx].strip()
            if not inner:
                i = close_idx + 2
                continue
            if _HAS_CJK_RE.search(_strip_latex_text_spans(inner)) or not _has_balanced_braces(inner):
                i += 2
                continue
            if _is_valid_formula_latex(inner):
                spans.append((i, close_idx + 2, inner))
            i = close_idx + 2
            continue

        if text.startswith("\\[", i) and _is_unescaped(text, i):
            close_idx = -1
            j = i + 2
            while j < n - 1:
                if text.startswith("\\]", j) and _is_unescaped(text, j):
                    close_idx = j
                    break
                j += 1
            if close_idx < 0:
                i += 2
                continue
            inner = text[i + 2 : close_idx].strip()
            if inner and _is_valid_formula_latex(inner):
                spans.append((i, close_idx + 2, inner))
            i = close_idx + 2
            continue

        if text.startswith("\\(", i) and _is_unescaped(text, i):
            close_idx = -1
            j = i + 2
            while j < n - 1:
                if text.startswith("\\)", j) and _is_unescaped(text, j):
                    close_idx = j
                    break
                j += 1
            if close_idx < 0:
                i += 2
                continue
            inner = text[i + 2 : close_idx].strip()
            if inner and _is_valid_formula_latex(inner):
                spans.append((i, close_idx + 2, inner))
            i = close_idx + 2
            continue

        if text[i] == "$" and _is_unescaped(text, i) and not (i + 1 < n and text[i + 1] == "$"):
            max_end = min(n, i + 1 + MAX_LATEX_CHARS + 1)
            j = i + 1
            close_idx = -1
            while j < max_end:
                ch = text[j]
                if ch == "\n":
                    break
                if ch == "$" and _is_unescaped(text, j):
                    if j + 1 < n and text[j + 1] == "$":
                        break
                    close_idx = j
                    break
                j += 1
            if close_idx < 0:
                i += 1
                continue
            raw_inner = text[i + 1 : close_idx]
            inner = raw_inner.strip()
            if not inner:
                # 消费空公式 $ $ 的成对定界符，防止右 $ 与下一段公式左 $ 跨段错配
                i = close_idx + 1
                continue
            if _HAS_CJK_RE.search(_strip_latex_text_spans(inner)) or not _has_balanced_braces(inner):
                # 视为前一个未闭合 $ 撞上下一段公式的左 $，仅跳过左 $ 保留右 $ 给后续合法公式
                i += 1
                continue
            if _is_valid_formula_latex(inner):
                spans.append((i, close_idx + 1, inner))
            i = close_idx + 1
            continue

        i += 1
    return spans


def _strip_outer_latex_delimiters(text: str) -> str:
    cur = text.strip()
    for _ in range(2):
        if len(cur) >= 4 and cur.startswith("$$") and cur.endswith("$$"):
            cur = cur[2:-2].strip()
        elif len(cur) >= 4 and cur.startswith("\\[") and cur.endswith("\\]"):
            cur = cur[2:-2].strip()
        elif len(cur) >= 4 and cur.startswith("\\(") and cur.endswith("\\)"):
            cur = cur[2:-2].strip()
        elif (
            len(cur) >= 2
            and cur.startswith("$")
            and cur.endswith("$")
            and "\n" not in cur
            and cur[1:-1].count("$") == 0
        ):
            cur = cur[1:-1].strip()
        else:
            break
    return cur


def _strip_mixed_latex_delimiters(text: str) -> str:
    outer = _strip_outer_latex_delimiters(text)
    if not outer:
        return ""
    has_unescaped_dollar = bool(re.search(r"(?<!\\)\$", outer))
    has_delim = has_unescaped_dollar or any(tok in outer for tok in ("\\[", "\\(", "\\]", "\\)"))
    if not has_delim:
        return outer
    spans = _extract_explicit_math_spans(outer)
    if len(spans) == 1:
        s_idx, e_idx, inner = spans[0]
        outside = (outer[:s_idx] + outer[e_idx:]).strip()
        if not outside or _HAS_CJK_RE.search(outside) or all(ch in "。！？!?；;，,:.： " for ch in outside):
            return inner
    if len(spans) >= 2:
        pieces: list[str] = []
        prev_end: int | None = None
        for s_idx, e_idx, inner in spans:
            if prev_end is not None:
                gap = outer[prev_end:s_idx].strip()
                if gap and not _HAS_CJK_RE.search(gap) and _PURE_MATH_GAP_RE.fullmatch(gap):
                    pieces.append(f" {gap} ")
                else:
                    pieces.append(r" \quad ")
            pieces.append(inner)
            prev_end = e_idx
        return "".join(pieces).strip()
    fallback = re.sub(r"(?<!\\)\$", "", outer).strip()
    if fallback and _is_valid_formula_latex(fallback):
        return fallback
    return ""


def _convert_nested_ascii_sqrt(seg: str) -> str:
    out: list[str] = []
    pos = 0
    n = len(seg)
    pat = re.compile(r"(?<![\\A-Za-z])sqrt\s*\(")
    while pos < n:
        match = pat.search(seg, pos)
        if not match:
            out.append(seg[pos:])
            break
        out.append(seg[pos : match.start()])
        depth = 1
        scan = match.end()
        while scan < n and depth > 0:
            ch = seg[scan]
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            scan += 1
        if depth == 0:
            inner = _convert_nested_ascii_sqrt(seg[match.end() : scan - 1])
            out.append(f"\\sqrt{{{inner}}}")
            pos = scan
        else:
            out.append(seg[match.start() : match.end()])
            pos = match.end()
    return "".join(out)


def _replace_bare_english_connector(match: re.Match[str]) -> str:
    token = match.group(0)
    return r"; \quad " if ("," in token or ";" in token) else r" \quad "


def _replace_unicode_math_chars(seg: str) -> str:
    def _sup_repl(match: re.Match[str]) -> str:
        converted = match.group(0).translate(_UNICODE_SUP_MAP)
        return f"^{converted}" if len(converted) == 1 else f"^{{{converted}}}"

    def _sub_repl(match: re.Match[str]) -> str:
        converted = match.group(0).translate(_UNICODE_SUB_MAP)
        return f"_{converted}" if len(converted) == 1 else f"_{{{converted}}}"

    def _sym_repl(match: re.Match[str]) -> str:
        cmd = _UNICODE_MATH_TO_LATEX[match.group(0)]
        end_pos = match.end()
        if cmd.startswith("\\") and end_pos < len(seg) and seg[end_pos].isalpha():
            return f"{cmd} "
        return cmd

    cur = _UNICODE_SUP_RUN_RE.sub(_sup_repl, seg)
    cur = _UNICODE_SUB_RUN_RE.sub(_sub_repl, cur)
    return _UNICODE_MATH_CHAR_RE.sub(_sym_repl, cur)


def _convert_unicode_sqrt(seg: str) -> str:
    if "√" not in seg:
        return seg
    out: list[str] = []
    pos = 0
    n = len(seg)
    while pos < n:
        idx = seg.find("√", pos)
        if idx < 0:
            out.append(seg[pos:])
            break
        out.append(seg[pos:idx])
        scan = idx + 1
        while scan < n and seg[scan].isspace():
            scan += 1
        if scan < n and seg[scan] == "(":
            depth = 1
            j = scan + 1
            while j < n and depth > 0:
                if seg[j] == "(":
                    depth += 1
                elif seg[j] == ")":
                    depth -= 1
                j += 1
            if depth == 0:
                inner = _convert_unicode_sqrt(seg[scan + 1 : j - 1])
                out.append(f"\\sqrt{{{inner}}}")
                pos = j
                continue
        if scan < n and seg[scan] == "{":
            group = _consume_brace_group(seg, scan)
            if group is not None:
                inner = _convert_unicode_sqrt(group[0])
                out.append(f"\\sqrt{{{inner}}}")
                pos = group[1]
                continue
        atom_m = re.match(
            r"(\\[A-Za-z]+|[A-Za-z0-9]+)(?:(_(?:\{[^{}]*\}|[A-Za-z0-9])|\^(?:\{[^{}]*\}|[A-Za-z0-9])))*",
            seg[scan:],
        )
        if atom_m:
            out.append(f"\\sqrt{{{atom_m.group(0)}}}")
            pos = scan + atom_m.end()
            continue
        out.append("√")
        pos = idx + 1
    return "".join(out)


def _is_multi_word_underscore_identifier(token: str) -> bool:
    """判定裸下划线英文 token 是否为多词标识符（避免误伤 d_k、M_kv、T_p99、step_2 等常规下标变量）。"""
    parts = token.split("_")
    if len(parts) < 2 or any(not p for p in parts):
        return False
    if len(parts) >= 3:
        alpha_multi = sum(1 for p in parts if len(p) >= 2 and any(ch.isalpha() for ch in p))
        return alpha_multi >= 2
    head, tail = parts
    return (
        len(head) >= 2
        and len(tail) >= 2
        and any(ch.isalpha() for ch in head)
        and any(ch.isalpha() for ch in tail)
    )


def _wrap_underscore_identifiers_outside_protected(expr: str) -> str:
    """将数学模式裸露的多词下划线标识符包裹为 \\text{...} 并转义 \\_，跳过已有文本命令与上下标花括号组。"""
    if "_" not in expr:
        return expr
    out: list[str] = []
    n = len(expr)
    pos = 0
    buf_start = 0

    def _flush_plain(end_idx: int) -> None:
        if end_idx <= buf_start:
            return
        seg = expr[buf_start:end_idx]

        def _repl(match: re.Match[str]) -> str:
            tok = match.group(0)
            if not _is_multi_word_underscore_identifier(tok):
                return tok
            return f"\\text{{{tok.replace('_', r'\_')}}}"

        out.append(_SNAKE_IDENT_TOKEN_RE.sub(_repl, seg))

    while pos < n:
        ch = expr[pos]
        if ch in ("_", "^") and pos + 1 < n and expr[pos + 1] == "{":
            group = _consume_brace_group(expr, pos + 1)
            if group is not None:
                _flush_plain(pos)
                out.append(expr[pos : group[1]])
                pos = group[1]
                buf_start = pos
                continue
        if ch == "{":
            prefix = expr[max(0, pos - 24) : pos]
            if _LATEX_WRAPPED_CMD_RE.search(prefix):
                group = _consume_brace_group(expr, pos)
                if group is not None:
                    _flush_plain(pos)
                    out.append(expr[pos : group[1]])
                    pos = group[1]
                    buf_start = pos
                    continue
        if ch == "\\" and pos + 1 < n and expr[pos + 1] == "_":
            _flush_plain(pos)
            out.append(r"\_")
            pos += 2
            buf_start = pos
            continue
        pos += 1
    _flush_plain(n)
    return "".join(out)


def _normalize_ascii_math_outside_text(expr: str) -> str:
    with_braces = _BARE_BRACE_CMD_RE.sub(r"\\\1{", expr)
    parts = _LATEX_PROTECTED_SPAN_RE.split(with_braces)
    out: list[str] = []
    for idx, seg in enumerate(parts):
        if idx % 2 == 1 or not seg:
            out.append(seg)
            continue
        cur = _replace_unicode_math_chars(seg)
        cur = _convert_unicode_sqrt(cur)
        cur = _convert_nested_ascii_sqrt(cur)
        cur = _ASCII_MATH_OP_RE.sub(r"\\operatorname{\1}(", cur)
        for src, dst in _ASCII_REL_REPLACEMENTS:
            cur = cur.replace(src, dst)
        cur = _BARE_ENGLISH_CONNECTOR_RE.sub(_replace_bare_english_connector, cur)
        before_all = "".join(out)
        after_all = "".join(parts[idx + 1 :])
        cur = _replace_bare_latex_commands(before_all, cur, after_all)
        cur = _BARE_UNIT_TOKEN_RE.sub(r"\1\\text{ \2}", cur)
        out.append(cur)
    return _wrap_underscore_identifiers_outside_protected("".join(out))


def clean_latex_expression(raw: Any, *, max_len: int = MAX_LATEX_CHARS) -> str:
    """清洗模型或用户输入生成的 LaTeX 表达式：还原控制转义、剥离单/多段定界符、补全缺失反斜杠命令并安全截断。"""
    if not isinstance(raw, str):
        return ""
    text = _restore_json_escaped_latex(raw).strip()
    if not text:
        return ""
    text = _strip_mixed_latex_delimiters(text)
    if not text:
        return ""
    text = _normalize_ascii_math_outside_text(text)
    if "\\begin{" in text:
        lines = [line.rstrip() for line in text.split("\n")]
        text = "\n".join(lines).strip()
    else:
        text = re.sub(r"\s+", " ", text).strip()
    if not _is_valid_formula_latex(text):
        return ""
    if len(text) <= max_len:
        return text
    clipped = text[:max_len]
    if text[max_len].isalpha() or clipped.endswith("\\"):
        clipped = _TRAILING_PARTIAL_CMD_RE.sub("", clipped).rstrip()
    return clipped


def clean_ai_review_text(raw: Any, *, max_len: int = 280) -> str:
    """清洗 conclusion.ai_review：移除破损/空公式 $ $ 与多余连词，解包简单数学定界符并保留合法金额（如 $100）。"""
    if not isinstance(raw, str):
        return ""
    text = _restore_json_escaped_latex(raw).replace("\x00", "")
    text = re.sub(r"\s+", " ", text.strip())
    if not text:
        return ""
    sentinel = "\x00"

    def _unwrap_math(match: re.Match[str]) -> str:
        inner = match.group(1).strip()
        if not inner:
            return sentinel
        if _PURE_CURRENCY_RE.fullmatch(inner):
            return match.group(0)
        if _HAS_CJK_RE.search(_strip_latex_text_spans(inner)):
            # 不跨中文散文把合法金额 $100 与后续数学定界符错配成一段
            return match.group(0)
        if _MATH_LIKE_CONTENT_RE.search(inner):
            return inner
        return match.group(0)

    # 先单遍解包成对块级 $$...$$ 与不含裸中文的独立内联 $...$，避免相邻公式定界符错配为空公式
    text = _BLOCK_REVIEW_MATH_RE.sub(_unwrap_math, text)
    text = _INLINE_REVIEW_MATH_UNWRAP_RE.sub(_unwrap_math, text)
    text = _EMPTY_MATH_DELIM_RE.sub(sentinel, text)
    if sentinel in text:
        text = re.sub(rf"\s*(?:与|和|及|或|、)\s*{sentinel}", "", text)
        text = re.sub(rf"{sentinel}\s*(?:与|和|及|或|、)\s*", "", text)
        text = text.replace(sentinel, "")
    # 清除孤立未闭合的 $（保留 \$ 与紧跟数字的合法货币金额如 $100）
    text = re.sub(r"(?<!\\)\$(?!\d)", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[的，。！？；：、])", "", text)
    text = re.sub(r"\s+([，。！？；：、])", r"\1", text)
    return text[:max_len]


def extract_explicit_formula_candidates(raw_text: str) -> list[dict[str, Any]]:
    """提取正文中所有显式定界符数学公式及其所在分句的 Unicode Code Point 区间。"""
    if not raw_text:
        return []
    spans = _extract_explicit_math_spans(raw_text)
    if not spans:
        return []

    def _inside_any_math(pos: int) -> bool:
        return any(s <= pos < e for s, e, _ in spans)

    _local_boundaries = frozenset(_CLAUSE_BOUNDARY_CHARS) | frozenset("：:")
    candidates: list[dict[str, Any]] = []
    n = len(raw_text)
    for idx, (f_start, f_end, inner) in enumerate(spans):
        latex = clean_latex_expression(inner)
        if not latex:
            continue
        prev_math_end = spans[idx - 1][1] if idx > 0 else 0
        next_math_start = spans[idx + 1][0] if idx + 1 < len(spans) else n
        c_start = f_start
        while c_start > prev_math_end:
            prev_idx = c_start - 1
            if not _inside_any_math(prev_idx) and raw_text[prev_idx] in _local_boundaries:
                break
            c_start -= 1
        c_end = f_end
        while c_end < next_math_start:
            if not _inside_any_math(c_end) and raw_text[c_end] in _local_boundaries:
                break
            c_end += 1
        while c_start < c_end and raw_text[c_start].isspace():
            c_start += 1
        while c_end > c_start and raw_text[c_end - 1].isspace():
            c_end -= 1
        clause_text = raw_text[c_start:c_end]
        p_start = raw_text.rfind("\n\n", 0, f_start)
        p_start = 0 if p_start < 0 else p_start + 2
        p_end = raw_text.find("\n\n", f_end)
        p_end = n if p_end < 0 else p_end
        candidates.append(
            {
                "span": (f_start, f_end),
                "latex": latex,
                "clause_start": c_start,
                "clause_end": c_end,
                "clause_text": clause_text,
                "para_text": raw_text[p_start:p_end],
            }
        )
    return candidates


def _formula_label_core(label: str) -> str:
    clean = re.sub(r"[\s：:，,。！？!?（）()\[\]「」『』]+", "", label or "")
    stripped = _FORMULA_LABEL_SUFFIX_RE.sub("", clean).strip()
    return stripped or clean


_FORMULA_TAG_HINT_TOKENS: tuple[str, ...] = ("公式", "推导", "不等式", "方程", "表达式")
_FORMULA_LABEL_PROMOTION_TOKENS: tuple[str, ...] = ("公式", "不等式", "方程", "表达式")
_PLAIN_TEXT_FORMULA_CUE_RE = re.compile(
    r"(?:公式|方程|表达式|计算式|评分函数|损失函数|目标函数)\s*(?:记为|定义为|写作|如下|为|是|[:：])"
)
_PLAIN_FORMULA_EQ_RE = re.compile(r"(?:=|\\approx|\\le|\\ge)")
_PLAIN_FORMULA_RHS_OP_RE = re.compile(
    r"(?:[+\-*/·×÷√^]|\\frac|\\sqrt|\\sum|\\prod|\\cdot|\\times|\\operatorname)"
)


def _has_formula_semantic_hint(label: str) -> bool:
    return any(tok in (label or "") for tok in ("公式", "方程", "不等式", "表达式", "条件", "关系", "定义", "推导"))


def _has_plain_text_formula_equation(
    ev_quote: str,
    *,
    tag: str,
    label: str,
) -> bool:
    if not ev_quote:
        return False
    has_cue = (
        bool(_PLAIN_TEXT_FORMULA_CUE_RE.search(ev_quote))
        or any(tok in tag for tok in _FORMULA_LABEL_PROMOTION_TOKENS)
        or any(tok in label for tok in _FORMULA_LABEL_PROMOTION_TOKENS)
    )
    if not has_cue:
        return False
    cand_latex = _extract_mock_latex(ev_quote)
    if not cand_latex or _is_trivial_symbol_latex(cand_latex):
        return False
    return bool(_PLAIN_FORMULA_EQ_RE.search(cand_latex) and _PLAIN_FORMULA_RHS_OP_RE.search(cand_latex))


def should_attempt_fact_formula_promotion(
    *,
    kind: Any,
    origin: Any,
    tag: Any,
    icon: Any,
    label: Any,
    latex: Any,
    evidence: Any,
) -> bool:
    """判定被小模型降格为 fact 的卡片是否携带明确公式线索、值得尝试从正文恢复公式。"""
    if kind != "fact" or origin not in (None, "body"):
        return False
    if isinstance(latex, str) and latex.strip():
        return False
    if isinstance(evidence, dict) and evidence.get("source_type") in ("inbox_doc", "node_note"):
        return False
    tag_s = tag if isinstance(tag, str) else ""
    icon_s = icon if isinstance(icon, str) else ""
    label_s = label if isinstance(label, str) else ""
    ev_quote = evidence.get("quote") if isinstance(evidence, dict) else None
    has_math_in_ev = isinstance(ev_quote, str) and (
        bool(_extract_explicit_math_spans(ev_quote))
        or _has_plain_text_formula_equation(ev_quote, tag=tag_s, label=label_s)
    )
    if evidence is not None and not has_math_in_ev:
        return False
    return (
        icon_s == "∑"
        or any(tok in tag_s for tok in _FORMULA_TAG_HINT_TOKENS)
        or any(tok in label_s for tok in _FORMULA_LABEL_PROMOTION_TOKENS)
        or has_math_in_ev
    )


def recover_formula_fields_from_body(
    label: str,
    raw_text: str,
    *,
    evidence: dict[str, Any] | None = None,
    raw_evidence: Any = None,
    claimed_spans: set[tuple[int, int]] | None = None,
    reference_docs: dict[str, str] | None = None,
    allow_single_fallback: bool = False,
    symbol_hint: str = "",
) -> tuple[str, dict[str, Any] | None, tuple[int, int] | None]:
    """当 formula 节点缺少 latex 或仅含孤立单符号（如 d_k / T_{p99}）时，从证据或正文显式公式池中精确恢复完整公式。"""
    clean_hint = symbol_hint.strip()
    sym_compact = re.sub(r"\s+", "", clean_hint) if clean_hint else ""
    sym_rel_pat = (
        re.compile(rf"^{re.escape(sym_compact)}")
        if sym_compact
        else None
    )

    def _matches_non_trivial_hint(candidate_latex: str) -> bool:
        if not candidate_latex or _is_trivial_symbol_latex(candidate_latex):
            return False
        if not sym_compact:
            return True
        cand_compact = re.sub(r"\s+", "", candidate_latex)
        if not sym_rel_pat or not sym_rel_pat.match(cand_compact):
            return False
        rest = cand_compact[len(sym_compact) :]
        return bool(_REL_OP_AFTER_SYMBOL_RE.match(rest))

    if evidence and isinstance(evidence.get("quote"), str):
        from_ev = _extract_mock_latex(evidence["quote"])
        if from_ev and (not sym_compact or _matches_non_trivial_hint(from_ev)):
            span = (
                (int(evidence["start"]), int(evidence["end"]))
                if type(evidence.get("start")) is int and type(evidence.get("end")) is int
                else None
            )
            return (from_ev, evidence, span)

    raw_quote = (
        raw_evidence.get("quote")
        if isinstance(raw_evidence, dict)
        else (raw_evidence if isinstance(raw_evidence, str) else "")
    )
    if isinstance(raw_quote, str) and raw_quote.strip():
        restored_q = _restore_json_escaped_latex(raw_quote).strip()
        from_raw_q = _extract_mock_latex(restored_q)
        revalidated = validate_evidence(raw_text, restored_q, reference_docs=reference_docs)
        if from_raw_q and (not sym_compact or _matches_non_trivial_hint(from_raw_q)):
            span = (
                (int(revalidated["start"]), int(revalidated["end"]))
                if revalidated and type(revalidated.get("start")) is int and type(revalidated.get("end")) is int
                else None
            )
            return (from_raw_q, revalidated or evidence, span)

    candidates = extract_explicit_formula_candidates(raw_text)
    if not candidates:
        return ("", evidence, None)
    used = claimed_spans if claimed_spans is not None else set()
    available = [c for c in candidates if c["span"] not in used]
    if not available:
        return ("", evidence, None)

    core = _formula_label_core(label)
    is_malformed_desc = any(tok in (label or "") for tok in _MALFORMED_FORMULA_LABEL_HINTS)
    if is_malformed_desc and not sym_compact:
        return ("", evidence, None)
    para_formula_counts: Counter[str] = Counter(c["para_text"] for c in candidates)
    bigrams = {
        core[i : i + 2]
        for i in range(len(core) - 1)
        if core[i : i + 2] not in _FORMULA_GENERIC_TERMS
    }
    best_cand: dict[str, Any] | None = None
    best_score = 0
    for cand in available:
        cand_latex = cand["latex"]
        if sym_compact:
            if _is_trivial_symbol_latex(cand_latex):
                continue
            cand_compact = re.sub(r"\s+", "", cand_latex)
            score = 0
            if _matches_non_trivial_hint(cand_latex):
                score = 200
            elif re.search(rf"(?<![A-Za-z0-9_]){re.escape(sym_compact)}(?![A-Za-z0-9_{{])", cand_compact):
                score = 60
            else:
                continue
            clause = cand["clause_text"]
            if len(core) >= 2 and core in clause:
                score += 40
            else:
                score += sum(1 for bg in bigrams if bg in clause) * 6
            if isinstance(evidence, dict) and type(evidence.get("start")) is int and type(evidence.get("end")) is int:
                if max(evidence["start"], cand["clause_start"]) < min(evidence["end"], cand["clause_end"]):
                    score += 30
            if score > best_score:
                best_score = score
                best_cand = cand
            continue

        clause = cand["clause_text"]
        para = cand["para_text"]
        ev_overlaps_clause = (
            evidence is None
            or (
                isinstance(evidence, dict)
                and type(evidence.get("start")) is int
                and type(evidence.get("end")) is int
                and max(evidence["start"], cand["clause_start"]) < min(evidence["end"], cand["clause_end"])
            )
        )
        allow_para_fallback = ev_overlaps_clause and para_formula_counts[para] <= 1
        score = 0
        if len(core) >= 2 and core in clause:
            score = 100 + len(core)
        else:
            bg_hits = sum(1 for bg in bigrams if bg in clause)
            if bg_hits > 0:
                score = bg_hits * 12
            elif allow_para_fallback and len(core) >= 2 and core in para:
                score = 6
            elif allow_para_fallback:
                para_hits = sum(1 for bg in bigrams if bg in para)
                if para_hits > 0:
                    score = para_hits * 4
        if score > best_score:
            best_score = score
            best_cand = cand

    ev_overlaps_single = (
        evidence is None
        or (
            isinstance(evidence, dict)
            and type(evidence.get("start")) is int
            and type(evidence.get("end")) is int
            and max(evidence["start"], available[0]["clause_start"]) < min(evidence["end"], available[0]["clause_end"])
        )
    )
    if (
        best_cand is None
        and not sym_compact
        and not is_malformed_desc
        and len(available) == 1
        and ev_overlaps_single
        and (allow_single_fallback or _has_formula_semantic_hint(label))
    ):
        best_cand = available[0]
        best_score = 1
    if best_cand is None or best_score <= 0:
        return ("", evidence, None)

    if (claimed_spans is not None):
        claimed_spans.add(best_cand["span"])
    recovered_ev = evidence
    if best_cand["clause_text"] and (
        recovered_ev is None or not _evidence_fully_covers_span(recovered_ev, best_cand["span"])
    ):
        recovered_ev = {
            "start": best_cand["clause_start"],
            "end": best_cand["clause_end"],
            "quote": best_cand["clause_text"],
        }
    return (best_cand["latex"], recovered_ev, best_cand["span"])


def _normalize_for_frac_match(expr: str) -> str:
    cur = re.sub(r"\\(?:left|right)(?![A-Za-z])", "", expr or "")
    cur = re.sub(r"\\(?:text|textrm|texttt|textbf|textit)\s*\{([^{}]*)\}", r"\1", cur)
    cur = re.sub(r"\\(?:dfrac|tfrac)(?![A-Za-z])", r"\\frac", cur)
    cur = re.sub(r"\\leq(?![A-Za-z])", r"\\le", cur)
    cur = re.sub(r"\\geq(?![A-Za-z])", r"\\ge", cur)
    cur = re.sub(r"\\neq(?![A-Za-z])", r"\\ne", cur)
    cur = re.sub(r"\\varepsilon(?![A-Za-z])", r"\\epsilon", cur)
    cur = re.sub(r"\\varphi(?![A-Za-z])", r"\\phi", cur)
    cur = re.sub(r"\\varrho(?![A-Za-z])", r"\\rho", cur)
    cur = re.sub(r"\\vartheta(?![A-Za-z])", r"\\theta", cur)
    cur = re.sub(r"([\^_])\{([A-Za-z0-9])\}", r"\1\2", cur)
    return re.sub(r"\s+", "", cur)


def _has_top_level_add_sub(expr: str) -> bool:
    brace_d = 0
    paren_d = 0
    for i, ch in enumerate(expr):
        if ch == "{" and _is_unescaped(expr, i):
            brace_d += 1
        elif ch == "}" and _is_unescaped(expr, i):
            brace_d = max(0, brace_d - 1)
        elif ch == "(":
            paren_d += 1
        elif ch == ")":
            paren_d = max(0, paren_d - 1)
        elif brace_d == 0 and paren_d == 0 and ch in "+-":
            if i == 0 and ch == "-":
                continue
            return True
    return False


def _is_simple_denom_expr(expr: str) -> bool:
    if _SIMPLE_DENOM_ATOM_RE.fullmatch(expr):
        return True
    if expr.startswith(r"\sqrt{") and expr.endswith("}"):
        inner = _consume_brace_group(expr, 5)
        return inner is not None and inner[1] == len(expr)
    return False


def _parse_frac_nodes(expr: str, *, depth: int = 0) -> list[tuple[Any, ...]] | None:
    if depth > 6:
        return None
    nodes: list[tuple[Any, ...]] = []
    lit_start = 0
    i = 0
    n = len(expr)
    while i < n:
        if expr.startswith(r"\frac", i) and (i + 5 >= n or not expr[i + 5].isalpha()):
            first = _consume_brace_group(expr, i + 5)
            second = _consume_brace_group(expr, first[1]) if first is not None else None
            if first is not None and second is not None:
                if i > lit_start:
                    nodes.append(("lit", expr[lit_start:i]))
                num_nodes = _parse_frac_nodes(first[0], depth=depth + 1)
                den_nodes = _parse_frac_nodes(second[0], depth=depth + 1)
                if num_nodes is None or den_nodes is None:
                    return None
                nodes.append(("frac", first[0], second[0], num_nodes, den_nodes))
                i = second[1]
                lit_start = i
                continue
        i += 1
    if lit_start < n:
        nodes.append(("lit", expr[lit_start:]))
    return nodes


def _consume_frac_nodes(
    nodes: list[tuple[Any, ...]],
    target: str,
    pos: int,
    *,
    budget: list[int],
) -> frozenset[int]:
    positions: set[int] = {pos}
    for node in nodes:
        if not positions:
            break
        next_positions: set[int] = set()
        if node[0] == "lit":
            lit: str = node[1]
            for cur in positions:
                budget[0] -= 1
                if budget[0] <= 0:
                    return frozenset()
                if target.startswith(lit, cur):
                    next_positions.add(cur + len(lit))
        else:
            _, n_raw, d_raw, n_nodes, d_nodes = node
            allow_bare_num = not _has_top_level_add_sub(n_raw)
            allow_bare_den = _is_simple_denom_expr(d_raw)
            for cur in positions:
                budget[0] -= 1
                if budget[0] <= 0:
                    return frozenset()
                # 1) 保留原始 \frac{N}{D}
                if target.startswith(r"\frac{", cur):
                    for p1 in _consume_frac_nodes(n_nodes, target, cur + 6, budget=budget):
                        if target.startswith("}{", p1):
                            for p2 in _consume_frac_nodes(d_nodes, target, p1 + 2, budget=budget):
                                if target.startswith("}", p2):
                                    next_positions.add(p2 + 1)
                # 2) 退化斜杠形式 N/D 或 (N)/(D)，对含顶层加减号的分子强制要求括号防止歧义误配
                num_ends: set[int] = set()
                if target.startswith("(", cur):
                    for p1 in _consume_frac_nodes(n_nodes, target, cur + 1, budget=budget):
                        if target.startswith(")", p1):
                            num_ends.add(p1 + 1)
                if allow_bare_num:
                    num_ends.update(_consume_frac_nodes(n_nodes, target, cur, budget=budget))
                for p_num in num_ends:
                    if not target.startswith("/", p_num):
                        continue
                    d_start = p_num + 1
                    if target.startswith("(", d_start):
                        for p2 in _consume_frac_nodes(d_nodes, target, d_start + 1, budget=budget):
                            if target.startswith(")", p2):
                                next_positions.add(p2 + 1)
                    if allow_bare_den:
                        next_positions.update(_consume_frac_nodes(d_nodes, target, d_start, budget=budget))
        positions = next_positions
    return frozenset(positions)


def _formula_matches_degraded_variant(body_latex: str, raw_seg: str) -> bool:
    norm_body = _normalize_for_frac_match(body_latex)
    norm_seg = _normalize_for_frac_match(raw_seg)
    if not norm_body or not norm_seg:
        return False
    if norm_body == norm_seg:
        return True
    if r"\frac" not in norm_body:
        return False
    parsed_nodes = _parse_frac_nodes(norm_body)
    if not parsed_nodes:
        return False
    budget = [2000]
    ends = _consume_frac_nodes(parsed_nodes, norm_seg, 0, budget=budget)
    return len(norm_seg) in ends


def _split_top_level_formula_segments(expr: str) -> list[str]:
    segments: list[str] = []
    start = 0
    brace_d = 0
    paren_d = 0
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch == "{" and _is_unescaped(expr, i):
            brace_d += 1
        elif ch == "}" and _is_unescaped(expr, i):
            brace_d = max(0, brace_d - 1)
        elif ch == "(":
            paren_d += 1
        elif ch == ")":
            paren_d = max(0, paren_d - 1)
        elif brace_d == 0 and paren_d == 0:
            if ch in ",;":
                seg = expr[start:i].strip()
                if seg:
                    segments.append(seg)
                start = i + 1
                i += 1
                continue
            for sep in (r"\qquad", r"\quad"):
                if expr.startswith(sep, i) and (i + len(sep) >= n or not expr[i + len(sep)].isalpha()):
                    seg = expr[start:i].strip()
                    if seg:
                        segments.append(seg)
                    i += len(sep)
                    start = i
                    break
            else:
                i += 1
                continue
            continue
        i += 1
    tail = expr[start:].strip()
    if tail:
        segments.append(tail)
    return segments


def restore_degraded_formula_latex_from_body(
    raw_latex: str,
    raw_text: str,
    *,
    evidence: dict[str, Any] | None = None,
    claimed_spans: set[tuple[int, int]] | None = None,
    matched_cands_out: list[dict[str, Any]] | None = None,
) -> str:
    """当模型把正文中的显式 $...$ 公式降级为斜杠分式或丢失 \\text{} 单位时，精确还原原文 LaTeX 并回传命中候选。"""
    if not raw_latex or not raw_text:
        return raw_latex
    if isinstance(evidence, dict) and evidence.get("source_type") in ("inbox_doc", "node_note"):
        return raw_latex
    candidates = extract_explicit_formula_candidates(raw_text)
    if not candidates:
        return raw_latex
    segments = _split_top_level_formula_segments(raw_latex)
    if not segments:
        return raw_latex

    para_cands: list[dict[str, Any]] = candidates
    if isinstance(evidence, dict) and type(evidence.get("start")) is int and type(evidence.get("end")) is int:
        ev_s, ev_e = evidence["start"], evidence["end"]
        for ps, pe, _ in _iter_trimmed_paragraphs(raw_text):
            if max(ev_s, ps) < min(ev_e, pe):
                scoped = [c for c in candidates if ps <= c["span"][0] and c["span"][1] <= pe]
                if scoped:
                    para_cands = scoped
                break

    matched: list[dict[str, Any]] = []
    used_indices: set[int] = set()
    for seg in segments:
        hit_idx = -1
        for idx, cand in enumerate(para_cands):
            if idx in used_indices:
                continue
            if _formula_matches_degraded_variant(cand["latex"], seg):
                hit_idx = idx
                break
        if hit_idx < 0:
            return raw_latex
        used_indices.add(hit_idx)
        matched.append(para_cands[hit_idx])

    if matched_cands_out is not None:
        matched_cands_out.extend(matched)
    if claimed_spans is not None:
        for cand in matched:
            claimed_spans.add(cand["span"])

    restored = r"; \quad ".join(c["latex"] for c in matched) if len(matched) > 1 else matched[0]["latex"]
    if len(restored) > MAX_LATEX_CHARS:
        return raw_latex
    if re.sub(r"\s+", "", restored) == re.sub(r"\s+", "", raw_latex):
        return raw_latex
    return restored


def _repair_malformed_json_escapes(raw: str) -> str:
    """在 json.loads 失败时仅对字符串内部的非法单反斜杠 LaTeX 转义（如 \\sqrt/\\cdot/\\lambda）双写转义。"""
    out: list[str] = []
    in_str = False
    i = 0
    n = len(raw)
    hex_chars = frozenset("0123456789abcdefABCDEF")
    while i < n:
        ch = raw[i]
        if not in_str:
            out.append(ch)
            if ch == '"':
                in_str = True
            i += 1
            continue
        if ch == '"':
            out.append(ch)
            in_str = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            nxt = raw[i + 1]
            if nxt in ('"', "\\", "/", "b", "f", "n", "r", "t"):
                out.append(ch)
                out.append(nxt)
                i += 2
                continue
            if nxt == "u" and i + 5 < n and all(c in hex_chars for c in raw[i + 2 : i + 6]):
                out.append(raw[i : i + 6])
                i += 6
                continue
            out.append("\\\\")
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _derive_daily_note_label(seg: str) -> str:
    first_clause = re.split(r"[，,。！？!?；;\n]", seg.strip(), maxsplit=1)[0].strip()
    candidate = first_clause or seg.strip().rstrip("。！？!?；;，,")
    if len(candidate) > 18:
        candidate = candidate[:18].rstrip()
    return candidate


def _has_lexical_overlap(label: str, text: str) -> bool:
    clean_label = re.sub(r"[\s，,。！？!?；;：:（）()]+", "", label or "")
    if len(clean_label) < 2:
        return False
    hits = 0
    seen: set[str] = set()
    for i in range(len(clean_label) - 1):
        bg = clean_label[i : i + 2]
        if bg in seen or bg in _FORMULA_GENERIC_TERMS:
            continue
        seen.add(bg)
        if bg in text:
            hits += 1
            if hits >= 2:
                return True
    return False


_PROMPT_EXAMPLE_LABELS: frozenset[str] = frozenset(
    {
        "推进新模块重构",
        "今日状态不错",
        "今日任务",
        "今日任务规划",
        "明日任务",
        "上午跑通加载与缓存",
        "下午补齐超时重试",
        "晚上整理基准表评审",
        "新指标接入ci回归",
        "开发pensievedemo第1天",
        "跑通输入输出链路",
        "晚上学习sglang用法",
        "本地推理模型选型",
        "方案a4b直出",
        "方案b35b思考",
        "对比antigravity与codexclaude",
        "fde促进产品数据回流与迭代",
        "缩放点积注意力推导",
        "缩放点积注意力公式",
        "缩放点积注意力",
        "理解注意力机制",
        "注意力定义",
        "前代模型三大瓶颈",
        "rnn串行难并行",
        "lstm仍有容量瓶颈",
        "cnn感受野受限",
        "缩放因子推导",
        "点积方差等于dk",
        "点积方差随dk线性增长",
        "除以dk稳定梯度",
        "dk64未缩放梯度归零",
        "注意力头数路线",
        "注意力头数路线选型",
        "单头注意力",
        "多头注意力",
        "易信息稀释",
        "多子空间并行",
    }
)
_PROMPT_EXAMPLE_BLENDED_PATTERNS: tuple[tuple[re.Pattern[str], tuple[str, ...]], ...] = (
    (re.compile(r"理解注意力机制"), ("注意力",)),
    (re.compile(r"缩放点积注意力(?:公式|推导)?"), ("注意力",)),
    (re.compile(r"注意力头数(?:路线(?:选型)?)?"), ("注意力",)),
    (re.compile(r"(?:单头|多头)注意力"), ("注意力",)),
    (re.compile(r"注意力机制"), ("注意力",)),
    (re.compile(r"注意力定义"), ("注意力",)),
    (re.compile(r"前代模型三大瓶颈"), ("前代模型",)),
    (re.compile(r"缩放因子推导"), ("缩放因子",)),
    (re.compile(r"点积方差(?:等于\s*d_?k|随\s*d_?k\s*线性增长)?", re.IGNORECASE), ("点积方差",)),
    (re.compile(r"d_?k\s*=\s*64\s*未缩放梯度归零", re.IGNORECASE), ("梯度归零", "未缩放")),
    (re.compile(r"RNN\s*串行难并行", re.IGNORECASE), ("rnn",)),
    (re.compile(r"LSTM\s*仍有容量瓶颈", re.IGNORECASE), ("lstm",)),
    (re.compile(r"CNN\s*感受野受限", re.IGNORECASE), ("cnn",)),
)
_LABEL_GENERIC_FILLER_BIGRAMS: frozenset[str] = frozenset(
    {"今天", "今日", "当前", "进行", "一个", "相关", "内容", "主要", "情况", "方面", "问题"}
)
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_CLAUSE_SPLIT_RE = re.compile(r"[\n。！？!?；;]+")
_LEADING_EMOJI_PREFIX_RE = re.compile(r"^[^\w\[\u4e00-\u9fff]+(?=\s)")


def _iter_bracket_safe_sub_clauses(raw_text: str, seg_s: int, seg_e: int) -> list[tuple[int, int]]:
    """按逗号切分子句时跳过 [...] 与 (...) 内部逗号，避免把 [0, 1] 等区间前缀拦腰截断。"""
    spans: list[tuple[int, int]] = []
    bracket_depth = 0
    paren_depth = 0
    cur_start = seg_s
    for idx in range(seg_s, seg_e):
        ch = raw_text[idx]
        if ch == "[":
            bracket_depth += 1
        elif ch == "]" and bracket_depth > 0:
            bracket_depth -= 1
        elif ch == "(":
            paren_depth += 1
        elif ch == ")" and paren_depth > 0:
            paren_depth -= 1
        elif ch in ("，", ",") and bracket_depth == 0 and paren_depth == 0:
            spans.append((cur_start, idx))
            cur_start = idx + 1
    spans.append((cur_start, seg_e))
    return spans


def _extract_label_match_tokens(text: str) -> tuple[list[str], int]:
    """提取用于标题与原文对齐的实质词元（ASCII 词 >=2 与中文 2-gram）及有效字符数。"""
    lowered = (text or "").lower()
    seen: set[str] = set()
    tokens: list[str] = []
    for tok in _ASCII_TOKEN_RE.findall(lowered):
        if tok not in seen:
            seen.add(tok)
            tokens.append(tok)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) == 1:
            continue
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg in _LABEL_GENERIC_FILLER_BIGRAMS or bg in _FORMULA_GENERIC_TERMS or bg in seen:
                continue
            seen.add(bg)
            tokens.append(bg)
    compact_len = len(re.sub(r"[\s\W_]+", "", lowered))
    return tokens, compact_len


def _score_label_against_segment(label: str, segment: str) -> tuple[int, float, bool]:
    norm_label = _normalize_for_quote_match(label)
    if not norm_label or not segment:
        return (0, 0.0, False)
    norm_seg = _normalize_for_quote_match(segment)
    if not norm_seg:
        return (0, 0.0, False)
    if len(norm_label) >= 4 and norm_label in norm_seg:
        return (max(2, len(norm_label) // 2), 1.0, True)

    tokens, compact_len = _extract_label_match_tokens(label)
    if not tokens or compact_len <= 0:
        return (0, 0.0, False)
    seg_lower = segment.lower()
    norm_label_lower = re.sub(r"\s+", "", label.lower())
    matched_mask = [False] * len(norm_label_lower)
    hits = 0
    for tok in tokens:
        if tok in seg_lower or tok in norm_seg:
            hits += 1
            pos = norm_label_lower.find(tok)
            while pos >= 0:
                for k in range(pos, min(len(matched_mask), pos + len(tok))):
                    matched_mask[k] = True
                pos = norm_label_lower.find(tok, pos + 1)
    covered = sum(
        1 for idx, ch in enumerate(norm_label_lower) if matched_mask[idx] and (ch.isalnum() or "\u4e00" <= ch <= "\u9fff")
    )
    coverage = covered / compact_len
    return (hits, coverage, False)


def _is_example_label_grounded_in_text(label: str, raw_text: str) -> bool:
    if not raw_text or not label:
        return False
    norm_label = _normalize_for_quote_match(label)
    norm_raw = _normalize_for_quote_match(raw_text)
    if len(norm_label) >= 2 and norm_label in norm_raw:
        return True
    tokens, _ = _extract_label_match_tokens(label)
    raw_lower = raw_text.lower()
    hits = sum(1 for tok in tokens if tok in raw_lower or tok in norm_raw)
    if not tokens:
        return False
    if len(tokens) == 1:
        return hits == 1
    return hits >= 2


def _matches_ungrounded_blended_example(text: str, raw_text: str) -> bool:
    """检查标题或标签是否夹杂 Prompt 范例专属术语且在正文中无对应词元支撑。"""
    if not text:
        return False
    norm_raw = _normalize_for_quote_match(raw_text)
    for pattern, grounding_tokens in _PROMPT_EXAMPLE_BLENDED_PATTERNS:
        if pattern.search(text) and not any(tok in norm_raw for tok in grounding_tokens):
            return True
    return False


def _strip_ungrounded_blended_example_terms(label: str, raw_text: str) -> str:
    """剥离标题中未获正文支撑的 Prompt 范例专属术语片段，保留与正文相关的其余部分。"""
    cleaned = label or ""
    norm_raw = _normalize_for_quote_match(raw_text)
    for pattern, grounding_tokens in _PROMPT_EXAMPLE_BLENDED_PATTERNS:
        if not any(tok in norm_raw for tok in grounding_tokens):
            cleaned = pattern.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip("：:·—-、，,；;（）() ")


def is_hallucinated_prompt_example_node(node: dict[str, Any], raw_text: str) -> bool:
    """识别模型复读或混合 Prompt/micro_example 术语且在正文中毫无词法支撑的幻觉正文卡。"""
    if node.get("kind") == "ghost_question" or is_non_body_origin_node(node):
        return False
    label = str(node.get("label") or "").strip()
    if not label:
        return False
    norm_label = _normalize_for_quote_match(label)
    if norm_label in _PROMPT_EXAMPLE_LABELS:
        return not _is_example_label_grounded_in_text(label, raw_text)
    return _matches_ungrounded_blended_example(label, raw_text)


def sanitize_hallucinated_prompt_example_label(label: str, raw_text: str, quote: str) -> str:
    """清洗混入范例术语的正文卡标题；剩余文本仍与正文有词法交集则保留，否则回退至 quote 提炼。"""
    stripped = _strip_ungrounded_blended_example_terms(label, raw_text)
    if len(stripped) >= 4 and _has_lexical_overlap(stripped, raw_text):
        return stripped
    return derive_grounded_label_from_quote(quote)


def derive_grounded_label_from_quote(quote: str, *, max_len: int = 22) -> str:
    """当节点标题为未获正文支撑的范例复读但携带真实原文 quote 时，从 quote 提炼安全标题。"""
    clean = re.sub(r"\s+", " ", (quote or "").strip()).strip("。！？!?；;，,：:")
    if not clean:
        return "正文核心要点"
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip("，,；;、 ") + "…"


def is_body_label_grounded_in_text(label: str, raw_text: str) -> bool:
    """判断正文卡标题是否与当前正文具备明确词法支撑（用于拦截整组无依据幻觉）。"""
    if not label or not raw_text:
        return False
    hits, coverage, exact_sub = _score_label_against_segment(label, raw_text)
    if exact_sub:
        return True
    norm_label = _normalize_for_quote_match(label)
    if len(norm_label) >= 2 and norm_label in _normalize_for_quote_match(raw_text):
        return True
    return hits >= 2 and coverage >= 0.40


def _trim_recovered_segment(raw_text: str, start: int, end: int, *, label_starts_with_emoji: bool) -> tuple[int, int]:
    while start < end and raw_text[start].isspace():
        start += 1
    while end > start and (raw_text[end - 1].isspace() or raw_text[end - 1] in "。！？!?；;，,"):
        end -= 1
    if not label_starts_with_emoji and start < end:
        seg = raw_text[start:end]
        m = _LEADING_EMOJI_PREFIX_RE.match(seg)
        if m:
            candidate_start = start + m.end()
            while candidate_start < end and raw_text[candidate_start].isspace():
                candidate_start += 1
            if candidate_start < end:
                start = candidate_start
    return start, end


def recover_body_evidence_from_label(
    label: str,
    raw_text: str,
    *,
    prefer_range: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """当正文卡缺少 quote（如小模型在复合 Emoji / 多格 / 方括号场景填 null）时，按高置信词法覆盖恢复精确原文切片。"""
    clean_label = (label or "").strip()
    if not clean_label or not (raw_text or "").strip():
        return None
    label_starts_with_emoji = bool(clean_label and ord(clean_label[0]) > 0x2000 and not ("\u4e00" <= clean_label[0] <= "\u9fff"))

    candidates: list[tuple[int, int]] = []
    pos = 0
    for match in _CLAUSE_SPLIT_RE.finditer(raw_text):
        seg_s, seg_e = _trim_recovered_segment(
            raw_text, pos, match.start(), label_starts_with_emoji=label_starts_with_emoji
        )
        if seg_e > seg_s:
            candidates.append((seg_s, seg_e))
            if seg_e - seg_s > 24:
                for raw_sub_s, raw_sub_e in _iter_bracket_safe_sub_clauses(raw_text, seg_s, seg_e):
                    sub_s, sub_e = _trim_recovered_segment(
                        raw_text, raw_sub_s, raw_sub_e, label_starts_with_emoji=label_starts_with_emoji
                    )
                    if sub_e - sub_s >= 4:
                        candidates.append((sub_s, sub_e))
        pos = match.end()
    if pos < len(raw_text):
        seg_s, seg_e = _trim_recovered_segment(
            raw_text, pos, len(raw_text), label_starts_with_emoji=label_starts_with_emoji
        )
        if seg_e > seg_s:
            candidates.append((seg_s, seg_e))

    best_key: tuple[int, int, int, int, int] | None = None
    best_span: tuple[int, int] | None = None
    seen_spans: set[tuple[int, int]] = set()
    for s, e in candidates:
        if (s, e) in seen_spans:
            continue
        seen_spans.add((s, e))
        seg_text = raw_text[s:e]
        hits, coverage, exact_sub = _score_label_against_segment(clean_label, seg_text)
        if not exact_sub and (hits < 2 or coverage < 0.40):
            continue
        in_prefer = (
            1
            if (
                prefer_range is not None
                and max(s, prefer_range[0]) < min(e, max(prefer_range[0] + 1, prefer_range[1]))
            )
            else 0
        )
        key = (1 if exact_sub else 0, hits, int(round(coverage * 1000)), in_prefer, -(e - s))
        if best_key is None or key > best_key:
            best_key = key
            best_span = (s, e)

    if best_span is None:
        return None
    s, e = best_span
    return {"start": s, "end": e, "quote": raw_text[s:e]}


_TRAILING_CONTRAST_BEFORE_TAIL_RE = re.compile(r"(?:但是|然而|不过|但|却)\s*$")


def _normalize_alnum_with_index_map(text: str) -> tuple[str, list[int]]:
    """提取小写字母数字/CJK 字符序列，并保留每个归一化字符对应的原字符串 Unicode Code Point 下标。"""
    chars: list[str] = []
    idx_map: list[int] = []
    for idx, ch in enumerate(text):
        for low_ch in ch.lower():
            if low_ch.isalnum():
                chars.append(low_ch)
                idx_map.append(idx)
    return "".join(chars), idx_map


def _match_ordered_elided_tail(
    norm_q: str,
    norm_seg: str,
    *,
    max_parts: int = 3,
) -> tuple[int, int] | None:
    """将 norm_q 切分为 2..max_parts 个长度 >=2 的连续段并在 norm_seg 中严格按序全量命中，返回末段区间。"""
    q_len = len(norm_q)
    if q_len < 4 or q_len > 120 or not norm_seg:
        return None
    for split_idx in range(q_len - 2, 1, -1):
        prefix = norm_q[:split_idx]
        tail = norm_q[split_idx:]
        p_pos = norm_seg.find(prefix)
        if p_pos < 0:
            continue
        p_end = p_pos + len(prefix)
        t_pos = norm_seg.find(tail, p_end)
        if t_pos >= 0:
            return (t_pos, t_pos + len(tail))
        if max_parts > 2 and len(tail) >= 4:
            nested = _match_ordered_elided_tail(tail, norm_seg[p_end:], max_parts=max_parts - 1)
            if nested is not None:
                return (p_end + nested[0], p_end + nested[1])
    return None


def recover_elided_polarity_evidence(
    label: str,
    raw_quote: str,
    raw_text: str,
    *,
    default_hint_start: int | None = None,
    prefer_range: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """恢复同一分句内跳过中间文字的 pro/con 连续性引文（如「方案A 依赖时钟同步」→「依赖时钟同步」）。

    严格要求 raw_quote 全部归一化字符按序命中同一句段且恢复切片与 label 存在词法重合，严禁跨方案拼合或放行幻觉。
    """
    if not label or not raw_quote or not raw_text:
        return None
    norm_q, _ = _normalize_alnum_with_index_map(raw_quote)
    if len(norm_q) < 4 or len(norm_q) > 120:
        return None

    anchor = default_hint_start if default_hint_start is not None else (prefer_range[0] if prefer_range is not None else None)
    best_rank: tuple[int, int, int] | None = None
    best_span: tuple[int, int] | None = None
    seg_start = 0
    raw_len = len(raw_text)

    for match in list(_CLAUSE_SPLIT_RE.finditer(raw_text)) + [None]:
        seg_end = match.start() if match is not None else raw_len
        if seg_end > seg_start:
            seg = raw_text[seg_start:seg_end]
            norm_seg, idx_map = _normalize_alnum_with_index_map(seg)
            tail_range = _match_ordered_elided_tail(norm_q, norm_seg)
            if tail_range is not None:
                orig_s = seg_start + idx_map[tail_range[0]]
                orig_e = seg_start + idx_map[tail_range[1] - 1] + 1
                tail_slice = raw_text[orig_s:orig_e]
                if _non_ws_len(tail_slice) < 4:
                    cm = _TRAILING_CONTRAST_BEFORE_TAIL_RE.search(raw_text[seg_start:orig_s])
                    if cm is not None:
                        orig_s = seg_start + cm.start()
                        tail_slice = raw_text[orig_s:orig_e]
                if _has_label_quote_overlap(label, tail_slice):
                    in_prefer = (
                        prefer_range is not None
                        and max(orig_s, prefer_range[0]) < min(orig_e, max(prefer_range[0] + 1, prefer_range[1]))
                    )
                    tier = 0 if in_prefer else 1
                    dist = abs(orig_s - anchor) if anchor is not None else 0
                    rank = (tier, dist, orig_s)
                    if best_rank is None or rank < best_rank:
                        best_rank = rank
                        best_span = (orig_s, orig_e)
        if match is not None:
            seg_start = match.end()

    if best_span is None:
        return None
    s, e = best_span
    return {"start": s, "end": e, "quote": raw_text[s:e]}


def build_missing_daily_note_fallback_ops(
    raw_body: str,
    working_graph: dict[str, Any],
    *,
    focus_delta: str = "",
) -> list[dict[str, Any]]:
    """当单轮多段混合粘贴（含 \\n\\n）已产出其它卡片却彻底漏掉日常随笔段落时，补出柔和独立 fact 节点。"""
    if not raw_body or "\n\n" not in (focus_delta or ""):
        return []
    nodes = working_graph.get("nodes") or []
    solid_nodes = [n for n in nodes if isinstance(n, dict) and n.get("kind") != "ghost_question"]
    if not solid_nodes:
        return []

    existing_ids = {str(n.get("id")) for n in nodes if n.get("id")}
    ops: list[dict[str, Any]] = []
    seq = 0
    for match in re.finditer(r"[^\n]+(?:\n(?!\n)[^\n]*)*", raw_body):
        raw_para = match.group(0)
        lead_ws = len(raw_para) - len(raw_para.lstrip())
        trail_ws = len(raw_para) - len(raw_para.rstrip())
        p_start = match.start() + lead_ws
        p_end = match.end() - trail_ws
        if p_end <= p_start:
            continue
        seg = raw_body[p_start:p_end]
        if len(seg) < 12 or seg[-1] not in "。！？!?":
            continue
        if seg not in focus_delta:
            continue
        if _extract_explicit_math_spans(seg):
            continue
        if any(tok in seg for tok in _TECH_OR_DECISION_HINTS):
            continue
        if not any(tok in seg for tok in _DAILY_NOTE_SCENE_HINTS):
            continue
        if is_incomplete_clause_text(seg):
            continue

        covered = False
        for node in solid_nodes:
            ev = node.get("evidence")
            if isinstance(ev, dict) and type(ev.get("start")) is int and type(ev.get("end")) is int:
                if max(p_start, ev["start"]) < min(p_end, ev["end"]):
                    covered = True
                    break
            if _has_lexical_overlap(str(node.get("label") or ""), seg):
                covered = True
                break
        if covered:
            continue

        label = _derive_daily_note_label(seg)
        if not label:
            continue
        while True:
            seq += 1
            cid = f"f_daily_{seq}"
            if cid not in existing_ids:
                existing_ids.add(cid)
                break
        ops.append(
            {
                "op": "upsert_node",
                "id": cid,
                "kind": "fact",
                "tag": "日常随笔",
                "icon": "🌿",
                "label": label,
                "parent_id": None,
                "origin": "body",
                "evidence": {"start": p_start, "end": p_end, "quote": seg},
            }
        )
    return ops


def _derive_formula_fallback_label(raw_text: str, f_start: int, c_start: int) -> str:
    prefix = raw_text[c_start:f_start].strip("：:，,；;。 \t\n")
    prefix = _LEADING_FORMULA_FILLER_RE.sub("", prefix).strip("：:，,；;。 \t\n")
    if len(prefix) >= 2:
        return prefix[:18].rstrip("，,；;、 ")
    return "核心公式"


def _iter_trimmed_paragraphs(raw_text: str) -> list[tuple[int, int, str]]:
    if not raw_text:
        return []
    result: list[tuple[int, int, str]] = []
    for match in re.finditer(r"[^\n]+(?:\n(?!\n)[^\n]*)*", raw_text):
        raw_para = match.group(0)
        lead_ws = len(raw_para) - len(raw_para.lstrip())
        trail_ws = len(raw_para) - len(raw_para.rstrip())
        p_start = match.start() + lead_ws
        p_end = match.end() - trail_ws
        if p_end > p_start:
            result.append((p_start, p_end, raw_text[p_start:p_end]))
    return result


def _is_daily_note_paragraph(seg: str) -> bool:
    clean = (seg or "").strip()
    if len(clean) < 12:
        return False
    if _extract_explicit_math_spans(clean):
        return False
    if any(tok in clean for tok in _TECH_OR_DECISION_HINTS) or any(tok in clean for tok in _EXTENDED_TECH_HINTS):
        return False
    return any(tok in clean for tok in _DAILY_NOTE_SCENE_HINTS)


def _classify_paragraph_domain(seg: str) -> Literal["daily", "formula", "tech", "other"]:
    if _is_daily_note_paragraph(seg):
        return "daily"
    if _extract_explicit_math_spans(seg):
        return "formula"
    if any(tok in seg for tok in _TECH_OR_DECISION_HINTS) or any(tok in seg for tok in _EXTENDED_TECH_HINTS):
        return "tech"
    return "other"


def _extract_domain_tokens(text: str) -> set[str]:
    lowered = (text or "").lower()
    tokens: set[str] = set()
    for tok in _ASCII_TOKEN_RE.findall(lowered):
        if tok not in ("http", "https", "www", "the", "and", "for", "with"):
            tokens.add(tok)
    for run in _CJK_RUN_RE.findall(lowered):
        if len(run) < 2:
            continue
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg not in _DOMAIN_GENERIC_BIGRAMS and bg not in _FORMULA_GENERIC_TERMS:
                tokens.add(bg)
    return tokens


_MATH_ISSUE_TAG_HINTS: tuple[str, ...] = ("数学", "推导", "公式", "方程", "定理", "不等式")


def _build_clause_evidence_for_cands(
    raw_text: str,
    matched_cands: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not raw_text or not matched_cands:
        return None
    if len(matched_cands) == 1:
        only = matched_cands[0]
        return {
            "start": only["clause_start"],
            "end": only["clause_end"],
            "quote": only["clause_text"],
        }
    min_s = min(c["clause_start"] for c in matched_cands)
    max_e = max(c["clause_end"] for c in matched_cands)
    if (
        0 <= min_s < max_e <= len(raw_text)
        and max_e - min_s <= 320
        and not _PARAGRAPH_SPLIT_RE.search(raw_text[min_s:max_e])
    ):
        return {"start": min_s, "end": max_e, "quote": raw_text[min_s:max_e]}
    first_cand = matched_cands[0]
    return {
        "start": first_cand["clause_start"],
        "end": first_cand["clause_end"],
        "quote": first_cand["clause_text"],
    }


_ZEROED_FORMULA_RE = re.compile(r"^[A-Za-z\\][A-Za-z0-9_{}\\]*\s*=\s*0(?:\.0+)?$")
_NON_ZERO_COMPLEX_BODY_RE = re.compile(r"(?:\\frac|\\dfrac|\\tfrac|\\sqrt|\\sum|\\prod|\\int|\\le|\\ge)")


def _is_zeroed_formula_hallucination(
    raw_latex: str,
    body_cands: list[dict[str, Any]],
    evidence: dict[str, Any] | None,
) -> bool:
    """拦截将正文复杂公式毁损归零为 `X = 0` 的幻觉写法（如 `T_{p99} = 0` 替代含分式/根号的不等式）。"""
    compact = (raw_latex or "").strip()
    if not _ZEROED_FORMULA_RE.fullmatch(compact):
        return False
    for cand in body_cands:
        if not _evidence_fully_covers_span(evidence, cand["span"]):
            continue
        if _NON_ZERO_COMPLEX_BODY_RE.search(cand["latex"]) and not _ZEROED_FORMULA_RE.fullmatch(cand["latex"].strip()):
            return True
    return False


def _evidence_fully_covers_span(evidence: dict[str, Any] | None, span: tuple[int, int] | None) -> bool:
    if not isinstance(evidence, dict) or span is None:
        return False
    ev_s = evidence.get("start")
    ev_e = evidence.get("end")
    if type(ev_s) is not int or type(ev_e) is not int:
        return False
    return ev_s <= span[0] and span[1] <= ev_e


def _collect_formula_dedup_segments(
    nodes: list[dict[str, Any]],
    *,
    raw_text: str = "",
) -> list[str]:
    segments: list[str] = []
    seen: set[str] = set()
    for node in nodes:
        if node.get("kind") != "formula":
            continue
        raw_lx = str(node.get("latex") or "").strip()
        if not raw_lx:
            continue
        cleaned_lx = clean_latex_expression(raw_lx)
        if not cleaned_lx:
            continue
        if raw_text and _has_hallucinated_formula_symbols(cleaned_lx, raw_text):
            continue
        parts = [cleaned_lx, *_split_top_level_formula_segments(cleaned_lx)]
        for part in parts:
            norm_p = _normalize_for_frac_match(part)
            if norm_p and norm_p not in seen:
                seen.add(norm_p)
                segments.append(part)
    return segments


def _is_formula_covered_by_segments(cand_latex: str, existing_segments: list[str]) -> bool:
    norm_cand = _normalize_for_frac_match(cand_latex)
    if not norm_cand:
        return True
    for ex_seg in existing_segments:
        norm_ex = _normalize_for_frac_match(ex_seg)
        if not norm_ex:
            continue
        if norm_cand == norm_ex:
            return True
        shorter_len = min(len(norm_cand), len(norm_ex))
        if shorter_len >= 6 and (norm_cand in norm_ex or norm_ex in norm_cand):
            return True
        if _formula_matches_degraded_variant(cand_latex, ex_seg):
            return True
        if _formula_matches_degraded_variant(ex_seg, cand_latex):
            return True
    return False


def _resolve_formula_fallback_parent_id(
    solid_nodes: list[dict[str, Any]],
    *,
    cand_para: int | None,
    para_spans: list[tuple[int, int, str]],
    para_domains: list[str],
    para_index_of: Any,
) -> str | None:
    if cand_para is None:
        return None
    # 优先级 1：同段落、非日常随笔且带精确 evidence 的 issue 节点
    for node in solid_nodes:
        if node.get("kind") != "issue" or node.get("tag") == "日常随笔":
            continue
        ev = node.get("evidence")
        if isinstance(ev, dict) and type(ev.get("start")) is int:
            if para_index_of(ev["start"]) == cand_para:
                return str(node["id"])
    # 优先级 2：缺失 evidence 的非日常 issue 节点，按标题/标签与当前公式段落的领域词元重合度匹配
    para_text = para_spans[cand_para][2]
    para_tokens = _extract_domain_tokens(para_text)
    formula_para_count = sum(1 for dom in para_domains if dom == "formula")
    unanchored_math_issues: list[str] = []
    best_id: str | None = None
    best_score: tuple[int, int] = (0, 0)
    for node in solid_nodes:
        if node.get("kind") != "issue" or node.get("tag") == "日常随笔":
            continue
        ev = node.get("evidence")
        if isinstance(ev, dict) and type(ev.get("start")) is int:
            continue
        nid = str(node.get("id") or "")
        if not nid:
            continue
        tag_s = str(node.get("tag") or "")
        label_s = str(node.get("label") or "")
        if any(tok in tag_s for tok in _MATH_ISSUE_TAG_HINTS):
            unanchored_math_issues.append(nid)
        node_tokens = _extract_domain_tokens(f"{label_s} {tag_s}")
        shared_count = len(node_tokens & para_tokens)
        ratio_pct = int(round((shared_count / max(1, len(node_tokens))) * 100))
        if shared_count >= 2 or (shared_count >= 1 and ratio_pct >= 40):
            score = (shared_count, ratio_pct)
            if score > best_score:
                best_score = score
                best_id = nid
    if best_id is not None:
        return best_id
    if formula_para_count == 1 and len(unanchored_math_issues) == 1:
        return unanchored_math_issues[0]
    return None


def build_missing_formula_fallback_ops(
    raw_body: str,
    working_graph: dict[str, Any],
    *,
    focus_delta: str = "",
) -> list[dict[str, Any]]:
    """当本轮正文中包含合法显式数学公式（含操作符/关系式）但流式推演遗漏时，补出独立或同段挂接的 formula 节点。"""
    if not raw_body:
        return []
    candidates = extract_explicit_formula_candidates(raw_body)
    if not candidates:
        return []
    nodes = working_graph.get("nodes") or []
    solid_nodes = [n for n in nodes if isinstance(n, dict) and n.get("kind") != "ghost_question"]
    if not solid_nodes:
        return []

    existing_ids = {str(n.get("id")) for n in nodes if n.get("id")}
    existing_formula_segments = _collect_formula_dedup_segments(solid_nodes, raw_text=raw_body)
    para_spans = _iter_trimmed_paragraphs(raw_body)
    para_domains = [_classify_paragraph_domain(p[2]) for p in para_spans]

    def _para_index_of(pos: int) -> int | None:
        for idx, (ps, pe, _) in enumerate(para_spans):
            if ps <= pos < pe:
                return idx
        return None

    ops: list[dict[str, Any]] = []
    seq = 0
    for cand in candidates:
        f_start, f_end = cand["span"]
        latex = cand["latex"]
        if _is_trivial_symbol_latex(latex) or not _FORMULA_GENUINE_OP_RE.search(latex):
            continue
        formula_raw = raw_body[f_start:f_end]
        if focus_delta and formula_raw not in focus_delta and cand["clause_text"] not in focus_delta:
            continue
        if _is_formula_covered_by_segments(latex, existing_formula_segments):
            continue
        covered = False
        for node in solid_nodes:
            if node.get("kind") != "formula":
                continue
            node_lx = clean_latex_expression(str(node.get("latex") or ""))
            if not node_lx or _has_hallucinated_formula_symbols(node_lx, raw_body):
                continue
            ev = node.get("evidence")
            if _evidence_fully_covers_span(ev, (f_start, f_end)):
                covered = True
                break
        if covered:
            continue

        cand_para = _para_index_of(f_start)
        parent_id = _resolve_formula_fallback_parent_id(
            solid_nodes,
            cand_para=cand_para,
            para_spans=para_spans,
            para_domains=para_domains,
            para_index_of=_para_index_of,
        )

        while True:
            seq += 1
            fid = f"f_formula_{seq}"
            if fid not in existing_ids:
                existing_ids.add(fid)
                break
        existing_formula_segments.append(latex)
        label = _derive_formula_fallback_label(raw_body, f_start, cand["clause_start"])
        ops.append(
            {
                "op": "upsert_node",
                "id": fid,
                "kind": "formula",
                "tag": "核心公式",
                "icon": "∑",
                "label": label,
                "parent_id": parent_id,
                "origin": "body",
                "latex": latex,
                "evidence": {
                    "start": cand["clause_start"],
                    "end": cand["clause_end"],
                    "quote": cand["clause_text"],
                },
            }
        )
    return ops


_EXPLICIT_JUDGMENT_CELL_RE = re.compile(
    r"(?:^|[。！？!?\n])\s*(?:我的判断(?:是)?|我的结论(?:是)?|结论(?:是|建议)|最终(?:决定|拍板|结论|改判)(?:是)?|拍板结论|正式拍板|最终判断)\s*[:：]\s*"
)
_REJECTED_OPTION_VERB_RE = re.compile(
    r"(?:彻底放弃|坚决放弃|决定放弃|直接放弃|明确放弃|放弃|"
    r"彻底推翻|坚决推翻|推翻|彻底否定|否定并放弃|"
    r"坚决排除|直接排除|排除|舍弃|弃用|摒弃|不再考虑|不再引入|不再采用|不再使用)"
)
_REJECTED_OPTION_PREFIX_RE = re.compile(
    r"(?P<verb>彻底放弃|坚决放弃|决定放弃|直接放弃|明确放弃|放弃|"
    r"彻底推翻|坚决推翻|推翻|彻底否定|否定并放弃|"
    r"坚决排除|直接排除|排除|舍弃|弃用|摒弃|不再考虑|不再引入|不再采用|不再使用)"
    r"(?:了|此前|之前|先前|原有|原|任何|引入|采用|使用|选用|选择|部署|叠加|考虑){0,4}$"
)
_REJECTED_OPTION_HYPOTHETICAL_OR_NEG_RE = re.compile(
    r"(?:如果|假如|要是|倘若|若|是否|能否|还没决定|尚未决定|还未决定|尚未确定|待定|"
    r"不能|不要|不应|不宜|不可|没打算|不打算|并未|并没有|不会|未|不)$"
)
_REJECTED_OPTION_PIVOT_RE = re.compile(
    r"(?:改为|改用|转而|而是|改成|切换为|切换到|切换至|保留|但是|不过|然而|却|，|,|；|;)"
)
_REJECTED_OPTION_QUOTE_START_RE = re.compile(
    r"^(?:(?:我们|我|本期|本次|最终)?(?:彻底放弃|坚决放弃|决定放弃|直接放弃|明确放弃|放弃|"
    r"彻底推翻|坚决推翻|推翻|彻底否定|否定并放弃|"
    r"坚决排除|直接排除|排除|舍弃|弃用|摒弃|不再考虑|不再引入|不再采用|不再使用))"
)
_UNPUNCTUATED_CONTRAST_RE = re.compile(r"(?<!不)(?:但是|然而|不过|但|却|可惜|缺点是|短板是)")
_LEADING_CONTRAST_PREFIX_RE = re.compile(r"^(?:但是|然而|不过|但|却|可惜|缺点是|短板是)")
_DANGLING_CONTRAST_SUFFIX_RE = re.compile(r"(?:但是|然而|不过|但|却|可惜|缺点是|短板是)$")
_UNPUNCTUATED_COORD_CONJ_RE = re.compile(r"(?:并且|而且|同时|此外|另外|以及|(?<![暂况权尚并])且)")
_LEADING_COORD_CONJ_PREFIX_RE = re.compile(r"^(?:并且|而且|同时|此外|另外|以及|且)")
_DANGLING_COORD_CONJ_SUFFIX_RE = re.compile(r"(?:并且|而且|同时|此外|另外|以及|且)$")
_PAIR_SEP_EXACT_RE = re.compile(r"^\s*(?:或者|还是|和|与|及|或|、)\s*$")
_LEADING_PAIR_SEP_RE = re.compile(r"^\s*(?:或者|还是|和|与|及|或|、)\s*")
_TRAILING_PAIR_SEP_RE = re.compile(r"\s*(?:或者|还是|和|与|及|或|、)\s*$")
_DANGLING_PAIR_SEP_SUFFIX_RE = re.compile(r"(?:或者|还是|和|与|及|或|、)$")
_PAIR_SEP_SPLIT_RE = re.compile(r"\s*(?:或者|还是|以及|和|与|及|或|、)\s*")
_PAIR_SEP_LEX_PREV_BAD: frozenset[str] = frozenset({
    "饱和", "温和", "柔和", "总和", "平和", "共和", "附和",
    "参与", "给予", "授予", "赋予",
    "涉及", "提及", "波及", "顾及", "危及", "触及", "普及", "埃及",
})
_PAIR_SEP_LEX_NEXT_BAD: frozenset[str] = frozenset({
    "和谐", "和平", "和解", "和气", "与其", "及时", "以及", "或许", "有时", "或者",
})


_ADOPTED_OPTION_CUE_RE = re.compile(
    r"(?:改为保留|改为采用|改为使用|改为选用|改为选择|改用|转而采用|转而保留|转而使用|转而选择|"
    r"坚持留在|坚决留在|留在|保留|继续使用|继续采用|切换为|切换到|切换至)"
)
_CAUSAL_JUSTIFICATION_RE = re.compile(r"(?:因为|由于|鉴于|毕竟)")
_CAUSAL_CONTRAST_BREAK_RE = re.compile(
    r"(?:但是|然而|不过|可是|只是|却|但|缺点是|缺点在于|短板是|短板在于|代价是|代价在于|"
    r"风险是|风险在于|局限是|隐患是|问题是|问题在于)"
)
_COUNTER_EXPECTATION_DEFECT_RE = re.compile(
    r"(?:反而|更糟|拖垮|拖累|压垮|冗余|多余|过重|浪费|适得其反)"
)
_COMPARATIVE_AGAINST_RE = re.compile(r"(?:相比|比起|不如|弱于|落后于|逊于|差于)")
_GENERIC_CON_RISK_TAG_RE = re.compile(r"(?:风险|短板|缺陷|劣势|痛点|隐患|瓶颈|问题)")
_NAMED_OPTION_MARKER_RE = re.compile(
    r"(?P<prefix>备选方案|候选方案|可选方案|方案|路线|路径)\s*(?P<id>[A-Za-z0-9一二三四五六七八九十甲乙丙丁]+)"
)
_OPTION_ASCII_TOKEN_RE = re.compile(r"[a-z][a-z0-9_+-]{1,}")
_OPTION_GENERIC_CJK_RE = re.compile(
    r"(?:方案|备选|候选|路线|架构|集群|迁移|保留|采用|优先|策略|模式|设计|优化|替换|升级|改用|引入|继续|折中|本地|核心|到|和|与|加|及|或|的|在|为|对|把|将)"
)
_REJECTION_NOISE_CJK_RE = re.compile(
    r"(?:彻底|坚决|明确|直接|推翻|放弃|否定|排除|舍弃|弃用|摒弃|此前|之前|先前|原有|原|错误|正确|数据库|中间件|组件|系统|问题|风险|代价|原因)"
)
_OPTION_LEAD_SEPS = "，,、；;：:。！？!? \t\r\n"
_OPTION_TRAIL_SEPS = "，,、；;：: \t\r\n"
_OPTION_LEADING_CONN_RE = re.compile(r"(?:而|但|不过|另外|同时|相比之下|另一方面|再如|至于|以及|或者|或|则)\s*$")
_PARAGRAPH_SPLIT_RE = re.compile(r"\n[ \t]*\n")


def locate_paragraph_index(raw_body: str, start: int, end: int) -> int | None:
    """定位精确原文区间所属的空行分隔段落序号（跨空行时返回 None）。"""
    if not raw_body or not (0 <= start < end <= len(raw_body)):
        return None
    if _PARAGRAPH_SPLIT_RE.search(raw_body[start:end]):
        return None
    return len(_PARAGRAPH_SPLIT_RE.findall(raw_body[:start]))


def extract_distinctive_option_tokens(
    target_label: str,
    other_label: str,
    *,
    strip_rejection_noise: bool = False,
) -> tuple[set[str], set[str]]:
    """提取目标 option 标签/引文中区别于对比方的英文专有名词与中文实词片段。"""
    target_ascii = {tok for tok in _OPTION_ASCII_TOKEN_RE.findall((target_label or "").lower())}
    other_ascii = {tok for tok in _OPTION_ASCII_TOKEN_RE.findall((other_label or "").lower())}
    unique_ascii = target_ascii - other_ascii

    def _cjk_chunks(text: str) -> set[str]:
        cleaned = _OPTION_ASCII_TOKEN_RE.sub(" ", (text or "").lower())
        cleaned = _OPTION_GENERIC_CJK_RE.sub(" ", cleaned)
        if strip_rejection_noise:
            cleaned = _REJECTION_NOISE_CJK_RE.sub(" ", cleaned)
        return {
            part.strip()
            for part in re.split(r"[\s，。！？、；：（）()【】\[\]·\-—/]+", cleaned)
            if len(part.strip()) >= 2 and any("\u4e00" <= ch <= "\u9fff" for ch in part)
        }

    unique_cjk = _cjk_chunks(target_label) - _cjk_chunks(other_label)
    return unique_ascii, unique_cjk


def node_has_distinctive_option_mention(
    op: dict[str, Any],
    quote: str,
    unique_ascii: set[str],
    unique_cjk: set[str],
) -> bool:
    haystack = f"{op.get('label') or ''} {quote}".lower()
    for tok in unique_ascii:
        if re.search(rf"(?<![a-z0-9]){re.escape(tok)}(?![a-z0-9])", haystack):
            return True
    return any(chunk in haystack for chunk in unique_cjk)


def _extract_option_marker_keys(text: str) -> list[tuple[int, int, str]]:
    """提取文本中的具名方案标记并归一化键（如「候选方案 B」->「方案b」）。"""
    keys: list[tuple[int, int, str]] = []
    for m in _NAMED_OPTION_MARKER_RE.finditer(text or ""):
        prefix = m.group("prefix")
        canon_prefix = "方案" if "方案" in prefix else prefix
        keys.append((m.start(), m.end(), f"{canon_prefix}{m.group('id').lower()}"))
    return keys


def _find_paragraph_bounds(raw_body: str, start: int, end: int) -> tuple[int, int]:
    para_start = 0
    for m in _PARAGRAPH_SPLIT_RE.finditer(raw_body):
        if m.end() <= start:
            para_start = m.end()
        elif m.start() >= end:
            return para_start, m.start()
    return para_start, len(raw_body)


def _find_sentence_bounds(raw_body: str, start: int, end: int, para_start: int, para_end: int) -> tuple[int, int]:
    sent_start = max(para_start, start)
    while sent_start > para_start and raw_body[sent_start - 1] not in _SENTENCE_BOUNDARY_CHARS:
        sent_start -= 1
    sent_end = min(para_end, end)
    while sent_end < para_end and raw_body[sent_end] not in _SENTENCE_BOUNDARY_CHARS:
        sent_end += 1
    return sent_start, sent_end


def _extract_rejected_clauses_in_paragraph(raw_body: str, para_start: int, para_end: int) -> list[str]:
    """提取同一段落中非假设/非否定的推翻或放弃子句文本。"""
    para_text = raw_body[para_start:para_end]
    rejected_parts: list[str] = []
    for seg_m in re.finditer(r"[^。！？!?；;\n]+", para_text):
        seg = seg_m.group(0).strip()
        if not seg:
            continue
        rej_match = None
        for m in _REJECTED_OPTION_VERB_RE.finditer(seg):
            if not _REJECTED_OPTION_HYPOTHETICAL_OR_NEG_RE.search(seg[: m.start()].rstrip()):
                rej_match = m
                break
        if rej_match is None:
            continue
        adopt_after = _ADOPTED_OPTION_CUE_RE.search(seg[rej_match.end() :])
        if adopt_after is not None:
            cut_pos = rej_match.end() + adopt_after.start()
            part = seg[:cut_pos].strip(" ，,、；;")
            if part:
                rejected_parts.append(part)
        else:
            rejected_parts.append(seg)
    return rejected_parts


def _is_retained_option_in_paragraph(
    raw_body: str,
    opt_node: dict[str, Any],
    opt_span: tuple[int, int, str],
    para_start: int,
    para_end: int,
) -> bool:
    if str(opt_node.get("tag") or "").strip() == "已否决":
        return False
    opt_s, opt_e, opt_quote = opt_span
    if _REJECTED_OPTION_QUOTE_START_RE.match(opt_quote.strip()) and not _ADOPTED_OPTION_CUE_RE.search(opt_quote):
        return False
    sent_s, _sent_e = _find_sentence_bounds(raw_body, opt_s, opt_e, para_start, para_end)
    context_before_end = raw_body[sent_s:opt_e]
    for m in _ADOPTED_OPTION_CUE_RE.finditer(context_before_end):
        if not _REJECTED_OPTION_HYPOTHETICAL_OR_NEG_RE.search(context_before_end[: m.start()].rstrip()):
            return True
    return False


def _is_rejected_option_sibling(
    opt_node: dict[str, Any],
    opt_span: tuple[int, int, str],
    rejected_text: str,
    retained_context: str,
) -> bool:
    if str(opt_node.get("tag") or "").strip() == "已否决":
        return True
    if _REJECTED_OPTION_QUOTE_START_RE.match(opt_span[2].strip()) and not _ADOPTED_OPTION_CUE_RE.search(opt_span[2]):
        return True
    rej_ascii, rej_cjk = extract_distinctive_option_tokens(
        rejected_text, retained_context, strip_rejection_noise=True
    )
    ret_ascii, ret_cjk = extract_distinctive_option_tokens(
        retained_context, rejected_text, strip_rejection_noise=True
    )
    has_rej = node_has_distinctive_option_mention(opt_node, opt_span[2], rej_ascii, rej_cjk)
    has_ret = node_has_distinctive_option_mention(opt_node, opt_span[2], ret_ascii, ret_cjk)
    return has_rej and not has_ret


def resolve_overturned_option_con_reparent(
    con_node: dict[str, Any],
    working_graph: dict[str, Any],
    raw_body: str,
) -> tuple[str, bool] | None:
    """判定挂在保留/采纳方案 option 下的 con 是否实为已推翻旧方案的缺陷原因。

    返回 ``(target_parent_id, moved_to_parent_issue)``；无需改挂时返回 ``None``。
    """
    if con_node.get("kind") != "con" or is_non_body_origin_node(con_node):
        return None
    raw_parent = con_node.get("parent_id")
    if not isinstance(raw_parent, str) or not raw_parent.strip():
        return None
    parent_id = raw_parent.strip()
    nodes = working_graph.get("nodes") or []
    parent_node = next((n for n in nodes if str(n.get("id") or "") == parent_id), None)
    if parent_node is None or parent_node.get("kind") != "option" or is_non_body_origin_node(parent_node):
        return None
    child_span = _valid_body_node_span(raw_body, con_node)
    parent_span = _valid_body_node_span(raw_body, parent_node)
    if child_span is None or parent_span is None:
        return None
    child_para = locate_paragraph_index(raw_body, child_span[0], child_span[1])
    parent_para = locate_paragraph_index(raw_body, parent_span[0], parent_span[1])
    if child_para is None or parent_para is None or child_para != parent_para:
        return None

    para_start, para_end = _find_paragraph_bounds(raw_body, parent_span[0], parent_span[1])
    rejected_parts = _extract_rejected_clauses_in_paragraph(raw_body, para_start, para_end)
    if not rejected_parts:
        return None
    if not _is_retained_option_in_paragraph(raw_body, parent_node, parent_span, para_start, para_end):
        return None

    rejected_text = "；".join(rejected_parts)
    retained_context = f"{parent_node.get('label') or ''} {parent_span[2]}"
    rej_ascii, rej_cjk = extract_distinctive_option_tokens(
        rejected_text, retained_context, strip_rejection_noise=True
    )
    ret_ascii, ret_cjk = extract_distinctive_option_tokens(
        retained_context, rejected_text, strip_rejection_noise=True
    )
    c_quote = child_span[2]
    if _COMPARATIVE_AGAINST_RE.search(c_quote):
        return None
    if node_has_distinctive_option_mention(con_node, c_quote, ret_ascii, ret_cjk):
        return None

    mentions_rejected = node_has_distinctive_option_mention(con_node, c_quote, rej_ascii, rej_cjk)
    c_sent_s, _c_sent_e = _find_sentence_bounds(raw_body, child_span[0], child_span[1], para_start, para_end)
    p_sent_s, p_sent_e = _find_sentence_bounds(raw_body, parent_span[0], parent_span[1], para_start, para_end)
    same_sentence = c_sent_s == p_sent_s and child_span[0] >= parent_span[0]
    in_causal_reason_clause = False
    if same_sentence:
        between = raw_body[p_sent_s : child_span[0]]
        causal_matches = list(_CAUSAL_JUSTIFICATION_RE.finditer(between))
        if causal_matches:
            after_causal = between[causal_matches[-1].end() :]
            if (
                not _CAUSAL_CONTRAST_BREAK_RE.search(after_causal)
                and not _CAUSAL_CONTRAST_BREAK_RE.search(c_quote)
            ):
                in_causal_reason_clause = True
    has_counter_defect = bool(_COUNTER_EXPECTATION_DEFECT_RE.search(c_quote))
    if not mentions_rejected and not (in_causal_reason_clause and (has_counter_defect or child_span[0] >= parent_span[1])):
        return None

    grandparent_id = parent_node.get("parent_id")
    rejected_siblings: list[str] = []
    for cand in nodes:
        cid = str(cand.get("id") or "")
        if (
            not cid
            or cid == parent_id
            or cand.get("kind") != "option"
            or is_non_body_origin_node(cand)
            or cand.get("parent_id") != grandparent_id
        ):
            continue
        c_span = _valid_body_node_span(raw_body, cand)
        if c_span is None or locate_paragraph_index(raw_body, c_span[0], c_span[1]) != child_para:
            continue
        if _is_rejected_option_sibling(cand, c_span, rejected_text, retained_context):
            rejected_siblings.append(cid)
    if len(rejected_siblings) == 1:
        return (rejected_siblings[0], False)
    if isinstance(grandparent_id, str) and grandparent_id.strip():
        return (grandparent_id.strip(), True)
    return None


_REJECTED_OPTION_EXPLICIT_VETO_START_RE = re.compile(
    r"^(?:现|已|如今|最终)?(?:正式|明确|直接|坚决|彻底)?否决"
)


def _is_rejected_option_node(node: dict[str, Any], raw_body: str) -> bool:
    """判定正文 option 节点是否为已否决/已放弃的旧方案。"""
    if node.get("kind") != "option" or is_non_body_origin_node(node):
        return False
    if str(node.get("tag") or "").strip() == "已否决":
        return True
    span = _valid_body_node_span(raw_body, node)
    if span is None:
        return False
    quote_stripped = span[2].strip()
    if _ADOPTED_OPTION_CUE_RE.search(quote_stripped):
        return False
    return bool(
        _REJECTED_OPTION_QUOTE_START_RE.match(quote_stripped)
        or _REJECTED_OPTION_EXPLICIT_VETO_START_RE.match(quote_stripped)
    )


def _find_safe_ancestor_for_conclusion(
    parent_node: dict[str, Any],
    nodes_by_id: dict[str, dict[str, Any]],
    raw_body: str,
    node_id: str,
) -> str | None:
    """沿着父链向上寻找第一个非已否决 option 的安全祖先（无则返回 None）。"""
    cursor = parent_node.get("parent_id")
    seen: set[str] = {node_id, str(parent_node.get("id") or "")}
    while isinstance(cursor, str) and cursor.strip():
        cid = cursor.strip()
        if cid in seen:
            return None
        seen.add(cid)
        anc = nodes_by_id.get(cid)
        if anc is None:
            return None
        if not _is_rejected_option_node(anc, raw_body):
            return cid
        cursor = anc.get("parent_id")
    return None


def resolve_rejected_option_conclusion_reparent(
    op_or_node: dict[str, Any],
    working_graph: dict[str, Any],
    raw_body: str,
) -> tuple[bool, str | None]:
    """防止未推翻的正文 conclusion（如改判胜出决策）被挂在「已否决」option 名下。

    返回 ``(needs_reparent, target_parent_id)``。
    """
    if op_or_node.get("kind") != "conclusion" or is_non_body_origin_node(op_or_node):
        return (False, None)
    if str(op_or_node.get("tag") or "").strip() == "已被推翻":
        return (False, None)
    raw_parent = op_or_node.get("parent_id")
    if not isinstance(raw_parent, str) or not raw_parent.strip():
        return (False, None)
    parent_id = raw_parent.strip()
    nodes = working_graph.get("nodes") or []
    nodes_by_id = {str(n.get("id") or ""): n for n in nodes if n.get("id")}
    parent_node = nodes_by_id.get(parent_id)
    if parent_node is None or not _is_rejected_option_node(parent_node, raw_body):
        return (False, None)

    node_id = str(op_or_node.get("id") or "")
    existing_node = nodes_by_id.get(node_id) if node_id else None
    if existing_node is not None:
        if is_non_body_origin_node(existing_node):
            return (False, None)
        prev_parent = existing_node.get("parent_id")
        if prev_parent != parent_id:
            if prev_parent is None:
                return (True, None)
            if isinstance(prev_parent, str) and prev_parent.strip():
                prev_pid = prev_parent.strip()
                prev_parent_node = nodes_by_id.get(prev_pid)
                if prev_parent_node is not None and not _is_rejected_option_node(prev_parent_node, raw_body):
                    return (True, prev_pid)

    safe_ancestor = _find_safe_ancestor_for_conclusion(parent_node, nodes_by_id, raw_body, node_id)
    return (True, safe_ancestor)


def build_rejected_option_conclusion_reparent_ops(
    raw_body: str,
    working_graph: dict[str, Any],
) -> list[dict[str, Any]]:
    """幂等纠偏挂在已否决 option 下的未推翻正文 conclusion（兜底乱序建卡/改标）。"""
    nodes = working_graph.get("nodes") or []
    if not nodes:
        return []
    ops: list[dict[str, Any]] = []
    for node in nodes:
        nid = str(node.get("id") or "")
        if not nid:
            continue
        needs_reparent, target_parent_id = resolve_rejected_option_conclusion_reparent(
            node, working_graph, raw_body
        )
        if not needs_reparent:
            continue
        ops.append(_copy_node_upsert_op(node, parent_id=target_parent_id))
        if target_parent_id:
            ops.append(
                {
                    "op": "upsert_edge",
                    "id": f"e_{target_parent_id}_{nid}"[:MAX_EDGE_ID_CHARS],
                    "from": target_parent_id,
                    "to": nid,
                    "relation": "",
                    "edge_kind": "tree",
                }
            )
    return ops


def build_overturned_option_con_reparent_ops(
    raw_body: str,
    working_graph: dict[str, Any],
) -> list[dict[str, Any]]:
    """幂等修复同段推翻改写中错挂在保留方案 option 下的已否决方案缺陷 con 卡。"""
    if not raw_body:
        return []
    nodes = working_graph.get("nodes") or []
    ops: list[dict[str, Any]] = []
    for node in nodes:
        nid = str(node.get("id") or "")
        if not nid:
            continue
        resolved = resolve_overturned_option_con_reparent(node, working_graph, raw_body)
        if resolved is None:
            continue
        target_parent_id, moved_to_issue = resolved
        overrides: dict[str, Any] = {"parent_id": target_parent_id}
        if moved_to_issue:
            cur_tag = str(node.get("tag") or "").strip()
            if not cur_tag or _GENERIC_CON_RISK_TAG_RE.search(cur_tag):
                overrides["tag"] = "推翻原因"
                overrides["icon"] = "↩️"
        ops.append(_copy_node_upsert_op(node, **overrides))
        ops.append(
            {
                "op": "upsert_edge",
                "id": f"e_{target_parent_id}_{nid}"[:MAX_EDGE_ID_CHARS],
                "from": target_parent_id,
                "to": nid,
                "relation": "推翻原因" if moved_to_issue else "",
                "edge_kind": "tree",
            }
        )
    return ops


def _trim_shared_option_intro_span(
    raw_body: str,
    node: dict[str, Any],
    span: tuple[int, int],
    other_labels_text: str,
) -> tuple[int, int] | None:
    s, e = span
    quote = raw_body[s:e]
    col_pos = -1
    for idx, ch in enumerate(quote):
        if ch in ("：", ":"):
            col_pos = idx
            break
    if col_pos <= 0 or col_pos >= len(quote) - 4:
        return None
    prefix = quote[:col_pos].strip()
    if not prefix or _REJECTED_OPTION_VERB_RE.search(prefix) or _NAMED_OPTION_MARKER_RE.search(prefix):
        return None
    raw_suffix = quote[col_pos + 1 :]
    lead_ws = len(raw_suffix) - len(raw_suffix.lstrip())
    suffix_start = s + col_pos + 1 + lead_ws
    suffix = raw_body[suffix_start:e]
    if _non_ws_len(suffix) < 4:
        return None
    suffix_match = _NAMED_OPTION_MARKER_RE.match(suffix)
    if suffix_match is None:
        return None
    node_label = str(node.get("label") or "")
    label_keys = {k for _ms, _me, k in _extract_option_marker_keys(node_label)}
    suf_key = (
        f"{'方案' if '方案' in suffix_match.group('prefix') else suffix_match.group('prefix')}"
        f"{suffix_match.group('id').lower()}"
    )
    if label_keys and suf_key not in label_keys:
        return None
    if not label_keys and not is_body_label_grounded_in_text(node_label, suffix):
        return None
    own_ascii, own_cjk = extract_distinctive_option_tokens(node_label, other_labels_text)
    if node_has_distinctive_option_mention({"label": ""}, prefix, own_ascii, own_cjk):
        return None
    return (suffix_start, e)


def _advance_past_seps(raw_body: str, pos: int, limit: int, seps: str) -> int:
    while pos < limit and raw_body[pos] in seps:
        pos += 1
    return pos


def _step_back_past_seps(raw_body: str, pos: int, floor: int, seps: str) -> int:
    while pos > floor and raw_body[pos - 1] in seps:
        pos -= 1
    return pos


def _try_trim_sibling_option_pair(
    raw_body: str,
    prev_node: dict[str, Any],
    prev_span: tuple[int, int],
    curr_node: dict[str, Any],
    curr_span: tuple[int, int],
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """裁剪兄弟 option 间的前缀吞并重叠，返回 ``(new_prev_span, new_curr_span)``（无需修改则对应项为 None）。"""
    p_s, p_e = prev_span
    c_s, c_e = curr_span
    if c_s >= p_e or p_s >= c_e:
        return None, None
    if p_s == c_s and p_e == c_e and _extract_binary_alternative_pair(raw_body[p_s:p_e]) is not None:
        return None, None

    prev_label = str(prev_node.get("label") or "")
    curr_label = str(curr_node.get("label") or "")
    norm_prev = _normalize_for_quote_match(prev_label)
    norm_curr = _normalize_for_quote_match(curr_label)
    if norm_prev and norm_curr and (norm_prev in norm_curr or norm_curr in norm_prev):
        return None, None

    prev_keys = {k for _ms, _me, k in _extract_option_marker_keys(prev_label)}
    curr_keys = {k for _ms, _me, k in _extract_option_marker_keys(curr_label)}
    disjoint_named_keys = bool(curr_keys) and not (curr_keys & prev_keys)

    # 场景 1：curr 吞并了 prev 的前缀并向右延伸至自身独立句段（p_e < c_e）
    if c_s < p_e < c_e:
        cand_s = _advance_past_seps(raw_body, p_e, c_e, _OPTION_LEAD_SEPS)
        if cand_s < c_e and _non_ws_len(raw_body[cand_s:c_e]) >= 4:
            tail = raw_body[cand_s:c_e]
            prefix_lead = raw_body[c_s:cand_s]
            preserve_reject = (
                str(curr_node.get("tag") or "").strip() == "已否决"
                and bool(_REJECTED_OPTION_QUOTE_START_RE.match(prefix_lead.strip()))
                and not _REJECTED_OPTION_QUOTE_START_RE.match(tail.strip())
            )
            if not preserve_reject:
                if disjoint_named_keys:
                    tail_keys = {k for _ms, _me, k in _extract_option_marker_keys(tail)}
                    if curr_keys & tail_keys and not (prev_keys & {k for _ms, _me, k in _extract_option_marker_keys(tail[:12])}):
                        return None, (cand_s, c_e)
                else:
                    gap = raw_body[p_e:cand_s]
                    has_sep_or_conn = bool(gap) or bool(_OPTION_LEADING_CONN_RE.search(tail[:4]))
                    curr_ascii, curr_cjk = extract_distinctive_option_tokens(curr_label, prev_label)
                    if has_sep_or_conn and (
                        node_has_distinctive_option_mention(curr_node, tail, curr_ascii, curr_cjk)
                        or is_body_label_grounded_in_text(curr_label, tail)
                    ):
                        return None, (cand_s, c_e)

    # 场景 2：完全同区间或 prev 自身也越界吞入了 curr 的具名方案标记
    if disjoint_named_keys:
        search_slice = raw_body[c_s:c_e]
        prev_marker_end = 0
        if prev_keys:
            for ms, me, k in _extract_option_marker_keys(search_slice):
                if k in prev_keys:
                    prev_marker_end = max(prev_marker_end, me)
        curr_hit = next(
            (
                (ms, me)
                for ms, me, k in _extract_option_marker_keys(search_slice)
                if k in curr_keys and ms > max(0, prev_marker_end)
            ),
            None,
        )
        if curr_hit is not None:
            split_s = c_s + curr_hit[0]
            before_marker = raw_body[c_s:split_s]
            conn_match = _OPTION_LEADING_CONN_RE.search(before_marker)
            if conn_match is not None and conn_match.start() > 0:
                prev_char = before_marker[conn_match.start() - 1]
                if prev_char in _OPTION_LEAD_SEPS:
                    split_s = c_s + conn_match.start()
            new_prev_e = _step_back_past_seps(raw_body, min(p_e, split_s), p_s, _OPTION_TRAIL_SEPS)
            if _non_ws_len(raw_body[split_s:c_e]) >= 4 and _non_ws_len(raw_body[p_s:new_prev_e]) >= 4:
                next_prev = (p_s, new_prev_e) if new_prev_e < p_e else None
                next_curr = (split_s, c_e) if split_s > c_s else None
                return next_prev, next_curr

    return None, None


def trim_sibling_option_evidence_against_existing(
    op: dict[str, Any],
    working_graph: dict[str, Any],
    raw_body: str,
) -> dict[str, Any]:
    """流式到达时对新建/更新的并行 option 卡即时裁剪吞并的兄弟前缀或共享导语。"""
    if op.get("op") != "upsert_node" or op.get("kind") != "option" or is_non_body_origin_node(op):
        return op
    span_info = _valid_body_node_span(raw_body, op)
    if span_info is None:
        return op
    node_id = str(op.get("id") or "")
    parent_id = op.get("parent_id")
    para_idx = locate_paragraph_index(raw_body, span_info[0], span_info[1])
    if para_idx is None:
        return op
    siblings: list[tuple[dict[str, Any], tuple[int, int]]] = []
    for cand in working_graph.get("nodes") or []:
        cid = str(cand.get("id") or "")
        if (
            not cid
            or cid == node_id
            or cand.get("kind") != "option"
            or is_non_body_origin_node(cand)
            or cand.get("parent_id") != parent_id
        ):
            continue
        c_span = _valid_body_node_span(raw_body, cand)
        if c_span is not None and locate_paragraph_index(raw_body, c_span[0], c_span[1]) == para_idx:
            siblings.append((cand, (c_span[0], c_span[1])))
    if not siblings:
        return op

    cur_span = (span_info[0], span_info[1])
    other_labels = " ".join(str(s[0].get("label") or "") for s in siblings)
    intro_trimmed = _trim_shared_option_intro_span(raw_body, op, cur_span, other_labels)
    if intro_trimmed is not None:
        cur_span = intro_trimmed
    siblings.sort(key=lambda item: (item[1][1], item[1][0], str(item[0].get("id") or "")))
    for sib_node, sib_span in siblings:
        _next_prev, next_curr = _try_trim_sibling_option_pair(raw_body, sib_node, sib_span, op, cur_span)
        if next_curr is not None:
            cur_span = next_curr
    if cur_span == (span_info[0], span_info[1]):
        return op
    return {
        **op,
        "evidence": {"start": cur_span[0], "end": cur_span[1], "quote": raw_body[cur_span[0] : cur_span[1]]},
    }


def build_sibling_option_evidence_trim_ops(
    raw_body: str,
    working_graph: dict[str, Any],
) -> list[dict[str, Any]]:
    """幂等裁剪同父同段并行 option 卡间的吞并前缀与共享导语，保持 Unicode 切片恒等。"""
    if not raw_body:
        return []
    groups: dict[tuple[Any, int], list[tuple[dict[str, Any], tuple[int, int]]]] = {}
    for node in working_graph.get("nodes") or []:
        if node.get("kind") != "option" or is_non_body_origin_node(node) or not node.get("id"):
            continue
        span = _valid_body_node_span(raw_body, node)
        if span is None:
            continue
        para_idx = locate_paragraph_index(raw_body, span[0], span[1])
        if para_idx is None:
            continue
        groups.setdefault((node.get("parent_id"), para_idx), []).append((node, (span[0], span[1])))

    ops: list[dict[str, Any]] = []
    for members in groups.values():
        if len(members) < 2:
            continue
        orig_spans = {str(n["id"]): sp for n, sp in members}
        cur_spans = dict(orig_spans)
        by_id = {str(n["id"]): n for n, _sp in members}

        for node, _sp in members:
            nid = str(node["id"])
            other_labels = " ".join(str(m.get("label") or "") for m, _m_sp in members if str(m["id"]) != nid)
            trimmed = _trim_shared_option_intro_span(raw_body, node, cur_spans[nid], other_labels)
            if trimmed is not None:
                cur_spans[nid] = trimmed

        ordered_ids = sorted(by_id.keys(), key=lambda oid: (cur_spans[oid][1], cur_spans[oid][0], oid))
        for j in range(1, len(ordered_ids)):
            curr_id = ordered_ids[j]
            for i in range(j):
                prev_id = ordered_ids[i]
                next_prev, next_curr = _try_trim_sibling_option_pair(
                    raw_body,
                    by_id[prev_id],
                    cur_spans[prev_id],
                    by_id[curr_id],
                    cur_spans[curr_id],
                )
                if next_prev is not None:
                    cur_spans[prev_id] = next_prev
                if next_curr is not None:
                    cur_spans[curr_id] = next_curr

        for nid in ordered_ids:
            new_s, new_e = cur_spans[nid]
            if (new_s, new_e) != orig_spans[nid]:
                ops.append(
                    _copy_node_upsert_op(
                        by_id[nid],
                        evidence={"start": new_s, "end": new_e, "quote": raw_body[new_s:new_e]},
                    )
                )
    return ops


def _guard_rejected_option_node(
    *,
    kind: str,
    tag: str,
    icon: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
) -> tuple[str, str, dict[str, Any] | None]:
    """保留被明确否决/放弃方案的否定语境：回扩前导放弃动词并纠正中性「候选路线」标签为「已否决」。"""
    if kind != "option" or origin not in (None, "body") or not isinstance(evidence, dict):
        return tag, icon, evidence
    if evidence.get("source_type") in ("inbox_doc", "node_note"):
        return tag, icon, evidence
    start = evidence.get("start")
    end = evidence.get("end")
    quote = evidence.get("quote")
    if (
        type(start) is not int
        or type(end) is not int
        or not isinstance(quote, str)
        or not quote.strip()
        or not (0 <= start < end <= len(raw_text))
        or raw_text[start:end] != quote
    ):
        return tag, icon, evidence

    next_evidence = evidence
    rejected = False

    if _REJECTED_OPTION_QUOTE_START_RE.match(quote) and not _REJECTED_OPTION_PIVOT_RE.search(quote):
        rejected = True
    else:
        sent_start = start
        while sent_start > 0 and raw_text[sent_start - 1] not in _SENTENCE_BOUNDARY_CHARS:
            sent_start -= 1
        raw_prefix = raw_text[sent_start:start]
        trimmed_prefix = raw_prefix.rstrip()
        match = _REJECTED_OPTION_PREFIX_RE.search(trimmed_prefix)
        if match and (start - (sent_start + match.start())) <= 18:
            before_verb = trimmed_prefix[: match.start()].rstrip()
            after_verb = trimmed_prefix[match.end() :]
            if (
                not _REJECTED_OPTION_HYPOTHETICAL_OR_NEG_RE.search(before_verb)
                and not _REJECTED_OPTION_PIVOT_RE.search(after_verb)
            ):
                rejected = True
                new_start = sent_start + match.start()
                if 0 <= new_start < start:
                    next_evidence = {
                        **evidence,
                        "start": new_start,
                        "end": end,
                        "quote": raw_text[new_start:end],
                    }

    if not rejected:
        return tag, icon, evidence
    next_tag = tag
    next_icon = icon
    if not next_tag or _OPTION_GENERIC_TAG_RE.search(next_tag):
        next_tag = "已否决"
        next_icon = "🚫"
    return next_tag, next_icon, next_evidence


def build_missing_conclusion_fallback_ops(
    raw_body: str,
    working_graph: dict[str, Any],
    *,
    focus_delta: str = "",
    answered_ghost_spans: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """当正文包含明确判断/结论思考格（如「我的判断是：…」）但流式推演完全遗漏时，补出 conclusion 卡片与 ai_review。"""
    if not raw_body:
        return []
    nodes = working_graph.get("nodes") or []
    solid_nodes = [n for n in nodes if isinstance(n, dict) and n.get("kind") != "ghost_question"]
    if not solid_nodes:
        return []

    existing_ids = {str(n.get("id")) for n in nodes if n.get("id")}
    top_issues = [
        n
        for n in solid_nodes
        if n.get("kind") == "issue"
        and not n.get("parent_id")
        and not is_non_body_origin_node(n)
        and str(n.get("tag") or "") != "日常随笔"
    ]
    ghost_ranges = [
        (int(span.line_start), int(span.line_end))
        for span in (answered_ghost_spans or {}).values()
        if hasattr(span, "line_start") and hasattr(span, "line_end")
    ]

    ops: list[dict[str, Any]] = []
    seq = 0
    for c_start, c_end in _split_cell_spans(raw_body):
        cell_text = raw_body[c_start:c_end]
        if not cell_text.strip():
            continue
        if _CONSTRAINT_CELL_PREFIX_RE.search(cell_text) or is_unanswered_skeleton_only_text(cell_text, working_graph):
            continue
        match = _EXPLICIT_JUDGMENT_CELL_RE.search(cell_text)
        if not match:
            continue
        ans_start = c_start + match.end()
        ans_end = c_end
        while ans_end > ans_start and raw_body[ans_end - 1].isspace():
            ans_end -= 1
        while ans_start < ans_end and raw_body[ans_start].isspace():
            ans_start += 1
        if ans_end <= ans_start:
            continue
        ans_text = raw_body[ans_start:ans_end]
        if ans_text.endswith(("？", "?")) or _OPEN_SELECTION_QUESTION_RE.search(ans_text):
            continue
        ans_core = ans_text.rstrip("。！？!?")
        if len(re.sub(r"\s+", "", ans_core)) < 6 or is_incomplete_clause_text(ans_core):
            continue
        if focus_delta and ans_text not in focus_delta and cell_text.strip() not in focus_delta:
            continue
        if any(max(ans_start, gs) < min(ans_end, ge) for gs, ge in ghost_ranges):
            continue

        covered = False
        for node in solid_nodes:
            ev = node.get("evidence")
            if not isinstance(ev, dict) or type(ev.get("start")) is not int or type(ev.get("end")) is not int:
                continue
            ev_s, ev_e = ev["start"], ev["end"]
            if node.get("kind") == "conclusion" and max(c_start, ev_s) < min(c_end, ev_e):
                covered = True
                break
            if max(ans_start, ev_s) < min(ans_end, ev_e):
                covered = True
                break
        if covered:
            continue

        parent_id: str | None = None
        parent_label = ""
        if len(top_issues) == 1:
            parent_id = str(top_issues[0]["id"])
            parent_label = str(top_issues[0].get("label") or "")
        elif len(top_issues) > 1:
            ans_tokens = _extract_domain_tokens(ans_text)
            scored = [
                (len(ans_tokens & _extract_domain_tokens(str(iss.get("label") or ""))), iss)
                for iss in top_issues
            ]
            scored.sort(key=lambda item: item[0], reverse=True)
            if scored and scored[0][0] > 0 and (len(scored) == 1 or scored[0][0] > scored[1][0]):
                parent_id = str(scored[0][1]["id"])
                parent_label = str(scored[0][1].get("label") or "")

        while True:
            seq += 1
            cid = f"c_auto_{seq}"
            if cid not in existing_ids:
                existing_ids.add(cid)
                break
        label = derive_grounded_label_from_quote(ans_core, max_len=22)
        ops.append(
            {
                "op": "upsert_node",
                "id": cid,
                "kind": "conclusion",
                "tag": "判断结论",
                "icon": "💡",
                "label": label,
                "parent_id": parent_id,
                "origin": "body",
                "stage": "committed",
                "evidence": {"start": ans_start, "end": ans_end, "quote": ans_text},
                "ai_review": build_fallback_conclusion_ai_review(
                    label,
                    answer_quote=ans_text,
                    topic_label=parent_label,
                ),
            }
        )
        if parent_id:
            ops.append(
                {
                    "op": "upsert_edge",
                    "id": f"e_{parent_id}_{cid}"[:MAX_EDGE_ID_CHARS],
                    "from": parent_id,
                    "to": cid,
                    "relation": "判断结论",
                    "edge_kind": "tree",
                }
            )
    return ops


def build_heterogeneous_forest_split_ops(
    raw_body: str,
    working_graph: dict[str, Any],
    *,
    split_non_daily_domains: bool = False,
) -> list[dict[str, Any]]:
    """解耦被错误合并到单一根节点下的异构段落子树：
    1) 始终将混挂在非日常根节点下的「日常随笔」节点独立为 parent_id=None；
    2) 在首轮全量推演（split_non_daily_domains=True）中，将彼此零词法重叠且域类型不同的
       多段落子树（如 Raft 故障 vs KV Cache 显存公式）拆分为并列多根森林。
    """
    para_spans = _iter_trimmed_paragraphs(raw_body)
    if len(para_spans) < 2:
        return []
    nodes = working_graph.get("nodes") or []
    if not nodes:
        return []

    para_texts = [p[2] for p in para_spans]
    para_domains = [_classify_paragraph_domain(t) for t in para_texts]
    para_tokens = [_extract_domain_tokens(t) for t in para_texts]

    def _node_para_index(node: dict[str, Any]) -> int | None:
        ev = node.get("evidence")
        if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
            return None
        s = ev.get("start")
        e = ev.get("end")
        if type(s) is not int or type(e) is not int or not (0 <= s < e <= len(raw_body)):
            return None
        for idx, (ps, pe, _) in enumerate(para_spans):
            if max(s, ps) < min(e, pe):
                return idx
        return None

    def _is_heterogeneous_pair(idx_a: int, idx_b: int) -> bool:
        if idx_a == idx_b:
            return False
        if _CROSS_PARA_CONTINUATION_RE.search(para_texts[idx_b].strip()):
            return False
        if _CROSS_PARA_CONTINUATION_RE.search(para_texts[idx_a].strip()) and idx_a > idx_b:
            return False
        dom_a = para_domains[idx_a]
        dom_b = para_domains[idx_b]
        shared = para_tokens[idx_a] & para_tokens[idx_b]
        min_tok_count = max(1, min(len(para_tokens[idx_a]), len(para_tokens[idx_b])))
        overlap_ratio = len(shared) / min_tok_count
        if (dom_a == "daily") != (dom_b == "daily"):
            return len(shared) < 2 and overlap_ratio < 0.15
        if split_non_daily_domains and dom_a != dom_b and dom_a in ("tech", "formula") and dom_b in ("tech", "formula"):
            return len(shared) < 2 and overlap_ratio < 0.15
        return False

    by_id = {str(n.get("id") or ""): n for n in nodes if n.get("id")}
    ops: list[dict[str, Any]] = []
    detached_ids: set[str] = set()

    # 1) 优先解绑误挂在非日常父节点下的「日常随笔」节点
    def _is_daily_card(node: dict[str, Any], n_para: int | None) -> bool:
        return node.get("tag") == "日常随笔" or (
            node.get("kind") in ("fact", "issue") and n_para is not None and para_domains[n_para] == "daily"
        )

    for node in nodes:
        if node.get("kind") == "ghost_question" or is_non_body_origin_node(node):
            continue
        pid = node.get("parent_id")
        if not isinstance(pid, str) or pid not in by_id:
            continue
        n_para = _node_para_index(node)
        if not _is_daily_card(node, n_para):
            continue
        parent = by_id[pid]
        p_para = _node_para_index(parent)
        if p_para is not None and n_para is not None and p_para == n_para:
            continue
        if p_para is None and parent.get("tag") == "日常随笔":
            continue
        nid = str(node.get("id") or "")
        if nid:
            detached_ids.add(nid)
            ops.append(_copy_node_upsert_op(node, parent_id=None))

    # 1b) 无论是否首轮：纯生活随笔节点（fact/issue）严禁作为技术选型、方案对比、结论或公式节点的父节点
    _PROMOTE_RANK = {"issue": 0, "formula": 1, "conclusion": 2, "option": 3, "fact": 4, "action": 5, "pro": 6, "con": 7}
    for parent in nodes:
        if parent.get("kind") == "ghost_question" or is_non_body_origin_node(parent):
            continue
        parent_id = str(parent.get("id") or "")
        if not parent_id:
            continue
        p_para = _node_para_index(parent)
        if not _is_daily_card(parent, p_para):
            continue
        alien_groups: dict[tuple[int | None, str], list[dict[str, Any]]] = {}
        for child in nodes:
            cid = str(child.get("id") or "")
            if (
                not cid
                or cid in detached_ids
                or child.get("parent_id") != parent_id
                or child.get("kind") == "ghost_question"
                or is_non_body_origin_node(child)
            ):
                continue
            c_para = _node_para_index(child)
            if _is_daily_card(child, c_para) and (c_para is None or p_para is None or c_para == p_para):
                continue
            c_kind = str(child.get("kind") or "fact")
            is_foreign_para = c_para is not None and c_para != p_para and para_domains[c_para] != "daily"
            is_foreign_kind = c_kind in ("formula", "option", "conclusion", "action", "issue")
            if not is_foreign_para and not is_foreign_kind:
                continue
            group_key = (c_para, "para") if c_para is not None else (None, c_kind)
            alien_groups.setdefault(group_key, []).append(child)

        for group in alien_groups.values():
            has_issue = any(item.get("kind") == "issue" for item in group)
            if has_issue:
                ranked = sorted(group, key=lambda n: _PROMOTE_RANK.get(str(n.get("kind") or "fact"), 9))
                promoted = ranked[0]
                promoted_id = str(promoted["id"])
                detached_ids.add(promoted_id)
                ops.append(_copy_node_upsert_op(promoted, parent_id=None))
                for sibling in ranked[1:]:
                    sid = str(sibling["id"])
                    detached_ids.add(sid)
                    ops.append(_copy_node_upsert_op(sibling, parent_id=promoted_id))
                continue
            # 无 issue 的并列 option/action/formula 组全部独立成根，避免方案 B 误挂在方案 A 下
            for item in group:
                sid = str(item["id"])
                detached_ids.add(sid)
                ops.append(_copy_node_upsert_op(item, parent_id=None))

    if not split_non_daily_domains:
        return ops

    # 2) 首轮全量推演：拆分挂在同一个合成总根下的无关异构领域段落子树
    for root in nodes:
        if root.get("parent_id") is not None or root.get("kind") != "issue" or is_non_body_origin_node(root):
            continue
        root_id = str(root.get("id") or "")
        if not root_id:
            continue
        children_by_para: dict[int, list[dict[str, Any]]] = {}
        for child in nodes:
            cid = str(child.get("id") or "")
            if (
                not cid
                or cid in detached_ids
                or child.get("parent_id") != root_id
                or child.get("kind") == "ghost_question"
                or is_non_body_origin_node(child)
            ):
                continue
            c_para = _node_para_index(child)
            if c_para is not None:
                children_by_para.setdefault(c_para, []).append(child)
        if len(children_by_para) < 2:
            continue

        root_para = _node_para_index(root)
        if root_para is not None and para_domains[root_para] != "daily":
            home_para = root_para
        else:
            root_tokens = _extract_domain_tokens(str(root.get("label") or ""))
            non_daily_candidates = [p for p in children_by_para if para_domains[p] != "daily"]
            pool = non_daily_candidates or list(children_by_para.keys())
            home_para = max(
                pool,
                key=lambda p: (len(root_tokens & para_tokens[p]), len(children_by_para[p]), -p),
            )

        for p_idx, group in children_by_para.items():
            if p_idx == home_para or not _is_heterogeneous_pair(home_para, p_idx):
                continue
            if para_domains[p_idx] == "daily":
                for item in group:
                    cid = str(item["id"])
                    detached_ids.add(cid)
                    ops.append(_copy_node_upsert_op(item, parent_id=None))
                continue
            ranked = sorted(group, key=lambda n: _PROMOTE_RANK.get(str(n.get("kind") or "fact"), 9))
            promoted = ranked[0]
            promoted_id = str(promoted["id"])
            detached_ids.add(promoted_id)
            ops.append(_copy_node_upsert_op(promoted, parent_id=None))
            for sibling in ranked[1:]:
                sid = str(sibling["id"])
                detached_ids.add(sid)
                ops.append(_copy_node_upsert_op(sibling, parent_id=promoted_id))
    return ops


def _clean_text(value: Any, *, max_len: int = 240) -> str:
    if not isinstance(value, str):
        return ""
    return re.sub(r"\s+", " ", value.strip())[:max_len]


_GENERIC_EMPTY_TAGS: frozenset[str] = frozenset(
    {
        "卡片",
        "节点",
        "语义卡片",
        "思考卡片",
        "内容",
        "条目",
        "标签",
        "card",
        "node",
        "tag",
        "null",
        "none",
        "n/a",
    }
)
_TAG_WRAP_CHARS = " \t\r\n[]【】「」『』（）()<>《》:：·-—_"
_CJK_OR_HANGUL_KANA_RE = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uf900-\ufaff\uac00-\ud7af]")


def _is_regional_indicator(cp: int) -> bool:
    return 0x1F1E6 <= cp <= 0x1F1FF


def _is_icon_continuation(ch: str) -> bool:
    cp = ord(ch)
    if cp in (0xFE0E, 0xFE0F, 0x20E3):
        return True
    if 0x1F3FB <= cp <= 0x1F3FF:
        return True
    if 0xE0020 <= cp <= 0xE007F:
        return True
    return unicodedata.combining(ch) > 0


def clean_card_icon(value: Any, *, max_len: int = MAX_ICON_CHARS) -> str:
    """提取并校验单个视觉图标（Emoji 或学科符号）；若误填普通文字/字母或过长则安全回退为空串。"""
    if not isinstance(value, str):
        return ""
    parts = value.strip().split()
    if not parts:
        return ""
    token = parts[0]
    if not token:
        return ""

    # 提取首个完整字素簇（支持变体选择符、肤色修饰、Keycap、国旗对与 ZWJ 组合 Emoji）
    n = len(token)
    end = 1
    if _is_regional_indicator(ord(token[0])) and n >= 2 and _is_regional_indicator(ord(token[1])):
        end = 2
    else:
        while end < n:
            ch = token[end]
            if _is_icon_continuation(ch):
                end += 1
                continue
            if ord(ch) == 0x200D and end + 1 < n:
                end += 2
                continue
            break

    cluster = token[:end]
    if not cluster or len(cluster) > max_len:
        return ""
    if _CJK_OR_HANGUL_KANA_RE.search(cluster):
        return ""
    # 拒绝无 Keycap(\u20e3) 的纯 ASCII 字母/数字/标点充当图标（允许 1️⃣ 等 Keycap Emoji 与 ∑/∆/⚡/🔬）
    has_keycap = "\u20e3" in cluster
    if not has_keycap and any(0x21 <= ord(ch) <= 0x7E for ch in cluster):
        return ""
    if all(unicodedata.category(ch).startswith("C") for ch in cluster):
        return ""
    return cluster


def clean_card_tag(value: Any, *, max_len: int = MAX_TAG_CHARS) -> str:
    """清洗动态卡片角色标签（剥离包裹括号、混入的前后 Emoji 与泛化废词，上限 12 字符）。"""
    if not isinstance(value, str):
        return ""
    text = re.sub(r"\s+", " ", value.strip()).strip(_TAG_WRAP_CHARS)
    if not text:
        return ""
    # 剥离模型偶发混入 tag 首部的 Emoji（避免与 icon 重复渲染）
    leading_icon = clean_card_icon(text)
    if leading_icon and text.startswith(leading_icon):
        rest = text[len(leading_icon) :].strip(_TAG_WRAP_CHARS)
        if rest:
            text = rest
        else:
            return ""
    # 过滤残留的变体选择符与零宽连接符，仅保留文字、数字、常见连字符/斜杠/空格
    cleaned_chars: list[str] = []
    for ch in text:
        cat = unicodedata.category(ch)
        if cat.startswith(("L", "N")) or ch in (" ", "-", "/", "+", "&", "·"):
            cleaned_chars.append(ch)
    cleaned = re.sub(r"\s+", " ", "".join(cleaned_chars)).strip(" -/+&·")
    if not cleaned:
        return ""
    cleaned = cleaned[:max_len].strip()
    if not cleaned or cleaned.lower() in _GENERIC_EMPTY_TAGS:
        return ""
    return cleaned


_MALFORMED_OFFSET_KEY_RE = re.compile(r'"(start|end):(\d+)"')


_GRAPH_OP_ALIASES: dict[str, str] = {
    "upsert_node": "upsert_node",
    "add_node": "upsert_node",
    "create_node": "upsert_node",
    "insert_node": "upsert_node",
    "update_node": "upsert_node",
    "new_node": "upsert_node",
    "upsert_edge": "upsert_edge",
    "add_edge": "upsert_edge",
    "create_edge": "upsert_edge",
    "link_node": "upsert_edge",
    "remove_node": "remove_node",
    "delete_node": "remove_node",
    "drop_node": "remove_node",
}


_PENDING_EVAL_RE = re.compile(
    r"(?:需要评估|需评估|待评估|需要验证|需验证|待验证|需要关注|重点关注|亟待评估|亟待验证|是否可控|表现如何)"
)
_HARD_CONSTRAINT_SLA_RE = re.compile(
    r"(?:不得(?:超过|高于|低于|少于)|不能(?:超过|高于|低于|少于)|"
    r"必须(?:在.{1,20}(?:内|以内|完成)|保证|满足|达到|低于|高于|不超过|不低于)|"
    r"须在.{1,20}(?:内|以内|完成)|严禁|禁止|绝不能|绝对不能|不允许|"
    r"硬性(?:约束|要求|前提)|硬约束|强制(?:前提|约束|要求)|红线)"
)
_UNRESOLVED_DECISION_PREFIX_RE = re.compile(
    r"(?:还没(?:有)?(?:决定|确定|定下来|定好|想好|想清楚|拍板)|"
    r"尚未(?:决定|确定|明确|定下来|拍板)|"
    r"还未(?:决定|确定|明确|拍板)|"
    r"没(?:有)?(?:决定|确定|定下来|拍板)|"
    r"未(?:决定|确定|明确|拍板)|"
    r"待(?:决定|确定|明确|确认|拍板|定)|不确定|尚无定论)"
)
_BINARY_ALT_SEP_RE = re.compile(r"\s*(?:还是|或者|\bvs\.?\b|\bversus\b)\s*", re.IGNORECASE)
_EXPLICIT_ALT_INTRO_RE = re.compile(
    r"^(?:(?:目前|当前|现有|初步)?\s*(?:备选方案|候选方案|可选方案|备选路线|候选路线|方案)\s*(?:是|为|有|包括|包含)\s*[:：]?\s*)"
)
_EXPLICIT_ALT_PAIR_SEP_RE = re.compile(r"\s*(?:和|与|及|以及|或|、)\s*")
_BINARY_ALT_INVALID_PUNCT_RE = re.compile(r"[，,。！？!?；;\n：:]")
_COORD_PAIR_PENDING_RE = re.compile(
    r"[^。！？!?；;\n，,]{2,28}\s*(?:和|与|及|以及|、)\s*[^。！？!?；;\n，,]{2,28}\s*(?:还没(?:有)?(?:摸清|决定|确定|理清|定下来|搞清楚|想清楚)|尚未(?:摸清|决定|确定|明确|理清)|待(?:定|决定|确定|明确|确认|摸清))"
)
_UNRESOLVED_POSITIVE_CONTRAST_RE = re.compile(r"(?:但是|然而|不过|但|却|好在|优点是|优势是|好处是)")
_RISK_METRIC_RE = re.compile(
    r"(?:尾延迟|长尾延迟|锁竞争|持久化抖动|抖动|卡顿|冷启动|瓶颈|隐患|风险|开销大|代价|阻塞|死锁|雪崩|超时|丢数据|数据丢失|崩溃|OOM|泄漏|故障|失效|退化|冲突|突发写入|翻倍)"
)
_CONTINUATION_CLAUSE_RE = re.compile(
    r"^(?:尤其是|特别是|尤其|特别|甚至|并且|以及|同时|另外|此外|包括|加上|还有|而且)"
)
_AVOID_PREVENT_CLAUSE_RE = re.compile(r"^(?:避免|防止|预防|规避|谨防|杜绝|严防|以免|以防)")
_ACHIEVED_BENEFIT_PREV_RE = re.compile(r"(?:已(?:经)?|成功|有效|彻底|既能|能够|可以|从而|进而|显著|大幅|顺利)$")
_EXPLICIT_POSITIVE_CLAIM_RE = re.compile(
    r"(?:降低|减少|缩短|消除|免去|省去|节省|提升|提高|加快|加速|更快|更低|更少|更稳|很稳|依然稳|优化|改善|解决|缓解|克服|可控|优势|好处|收益|亮点|零重算|零拷贝|零开销|低延迟|高吞吐|高可用|命中率高|丝滑|无需|不用|显著下降|明显下降|大幅下降|保持稳定|运行稳定|已验证通过|验证通过)"
)
_NEGATIVE_DRAWBACK_RE = re.compile(
    r"(?:偏慢|较慢|很慢|太慢|过慢|变慢|更慢|"
    r"偏高|较高|过高|飙升|暴涨|"
    r"偏大|较大|过大|偏低|较低|过低|变低|更差|更重|更脆弱|"
    r"容易漏|容易出错|容易崩溃|容易超时|容易卡顿|容易丢|容易冲突|容易阻塞|容易退化|"
    r"易漏|易出错|易崩溃|易超时|易卡顿|易退化|"
    r"性能差|效率低|效率差|吞吐低|吞吐偏低|并发差|扩展性差|可维护性差|兼容性差|"
    r"稳定性差|可靠性差|安全性差|可用性差|精度差|精度低|命中率低|"
    r"延迟高|延迟偏高|耗时长|耗时高|开销大|开销高|开销偏大|"
    r"代价大|代价高|成本高|成本偏高|占用高|占用偏高|内存大|内存偏大|"
    r"不支持|不兼容|不稳定|不可靠|不安全|不适合|不成熟|不够稳|不够快|"
    r"难以维护|难维护|难扩展|难调试|难部署|难上手|"
    r"部署复杂|配置繁琐|维护繁琐|维护困难|繁琐|"
    r"短板|缺陷|局限|弊端|劣势|痛点|隐患|风险偏高|严重不足|明显不足|功能不足)"
)
_DRAWBACK_NEGATION_PREFIX_RE = re.compile(
    r"(?:没有|不再|不会|并未|并不|不是|无需|避免|防止|预防|消除|解决|克服|修复|缓解|降低|减少|压低|杜绝|不|没|无|未|非)$"
)
_DRAWBACK_CLAUSE_REMEDY_RE = re.compile(
    r"(?:解决|消除|克服|修复|缓解|避免|防止|预防|杜绝|不再|不会|并未|并不|没有)"
)
_CONTRAST_CLAUSE_SPLIT_RE = re.compile(r"(?:但是|然而|不过|但|却|可惜|缺点是|短板是)")
_LEADING_CONTRAST_RE = re.compile(r"^(?:但是|然而|不过|但|却|可惜)\s*")
_POSITIVE_TAG_RE = re.compile(
    r"(?:优势|收益|亮点|长处|强项|稳定(?:性高)?|可控|可靠(?:性高)?|安全(?:性高)?|高可用|低延迟|优异|优秀|出色|良好|保障|正向)"
)
_UNGROUNDED_POSITIVE_LABEL_RE = re.compile(
    r"(?:可控|无忧|稳健|稳定|优异|优秀|出色|强大|优势|亮点|收益|显著提升|大幅提升|已保障|有保障|完美)"
)
_SENTENCE_BOUNDARY_CHARS = "。！？!?；;\n"
_CLAUSE_BOUNDARY_CHARS = "，,、"


def _extract_previous_sentence(raw_text: str, start: int) -> str:
    """提取证据起始偏移之前的紧邻上一句，用于判定「尤其是/特别是」风险延续语境。"""
    if not raw_text or start <= 0:
        return ""
    pos = min(len(raw_text), start)
    while pos > 0 and (raw_text[pos - 1].isspace() or raw_text[pos - 1] in _SENTENCE_BOUNDARY_CHARS):
        pos -= 1
    if pos <= 0:
        return ""
    end = pos
    while pos > 0 and raw_text[pos - 1] not in _SENTENCE_BOUNDARY_CHARS:
        pos -= 1
    return raw_text[pos:end].strip()


def _extract_previous_clause(raw_text: str, start: int) -> str:
    """提取同一句内紧邻逗号之前的上一分句，用于判定「需要验证…，避免…冷启动卡顿」类风险延续语境。"""
    if not raw_text or start <= 0:
        return ""
    pos = min(len(raw_text), start)
    while pos > 0 and raw_text[pos - 1].isspace():
        pos -= 1
    if pos <= 0 or raw_text[pos - 1] not in _CLAUSE_BOUNDARY_CHARS:
        return ""
    while pos > 0 and (raw_text[pos - 1].isspace() or raw_text[pos - 1] in _CLAUSE_BOUNDARY_CHARS):
        pos -= 1
    if pos <= 0 or raw_text[pos - 1] in _SENTENCE_BOUNDARY_CHARS:
        return ""
    end = pos
    while pos > 0 and raw_text[pos - 1] not in _SENTENCE_BOUNDARY_CHARS:
        pos -= 1
    return raw_text[pos:end].strip()


_CONCESSION_COST_PREFIX_RE = re.compile(
    r"(?:只能|被迫|不得不|暂且|暂时|甘愿|愿意)?(?:接受|容忍|承受|忍受|承担|牺牲|舍弃|妥协|让步|付出|换取)"
)
_CONCESSION_TRADEOFF_OBJ_RE = re.compile(
    r"(?:最终一致|弱一致|短暂.{0,4}不一致|异步滞后|秒级.{0,6}一致|分钟级.{0,6}一致|"
    r"延迟(?:上升|飙升|增加|偏高|变高|变慢)|吞吐(?:下降|降低|偏低|变低)|"
    r"内存.{0,4}(?:增加|开销|上升|偏高)|额外.{0,4}(?:开销|成本|延迟|复杂)|"
    r"开销|代价|成本|滞后|误差|精度损失|冷启动|卡顿|抖动|短板|缺陷|局限)"
)
_CONCESSION_TAG_RE = re.compile(r"(?:接受|让步|妥协)")
_DECISION_DIRECTIVE_QUOTE_RE = re.compile(
    r"(?:全面改用|彻底改用|正式改用|决定改用|确定改用|最终改判|改判(?:相反)?(?:结论|为|成)|"
    r"最终拍板|最终决定|正式拍板|决定采用|确定采用)"
)
_DECISION_DIRECTIVE_PREFIX_RE = re.compile(
    r"(?<!怎么)(?<!如何)(?<!怎样)(?<!是否)(?<!待)"
    r"(?:最终改判|改判(?:相反)?结论|最终拍板|最终决定|拍板结论)(?:[^。！？!?；;\n:：]{0,10}[:：])"
)
_CANDIDATE_OPTION_MARKER_RE = re.compile(
    r"(?:候选方案|备选方案|可选方案|候选路线|备选路线|方案\s*[A-Za-z0-9一二三四五]\s*[:：]|还是|或者)"
)
_REVERSAL_CUE_RE = re.compile(r"(?:改判|推翻|相反|彻底否定|放弃)")
_OPTION_GENERIC_TAG_RE = re.compile(r"(?:候选|备选|可选|路线|方案|选项)")
_AFFIRMATIVE_DECISION_MARKER_RE = re.compile(
    r"(?<!怎么)(?<!如何)(?<!怎样)(?<!是否)(?<!待)(?<!要)(?<!该)(?<!先)"
    r"(?:最终拍板|最终决定|最终改判|拍板结论|拍板|改判|定稿|定案|"
    r"决定(?:采用|使用|选择|选用|选定|走|切|改用|放弃)?|"
    r"明确选择|确定采用|确定选用|默认主方案|全面改用|彻底改用|正式改用|"
    r"彻底否定|彻底放弃|推翻(?:之前|先前|前面|原|上述)?|"
    r"我的判断(?:是)?|我认为|结论是|结论建议|我建议|建议(?:先|优先|上线|采用|选用|使用|走|切)|总结来说|综上|"
    r"(?:我|我们|最终|直接|正式)(?:选择|选用|采用))"
)
_OPEN_SELECTION_QUESTION_RE = re.compile(
    r"(?:怎么选型|如何选型|怎么拍板|如何拍板|怎样选型|选型[？?]|怎么选|如何选|如何取舍|怎么取舍)"
)
_DECISION_TAG_RE = re.compile(r"(?:选型决策|最终决策|最终拍板|拍板结论|架构决策|决策结论|改判决策)")
_CANDIDATE_SENTENCE_PREFIX_RE = re.compile(
    r"^\s*(?:候选方案|备选方案|可选方案|候选路线|备选路线|方案\s*[A-Za-z0-9一二三四五])\s*[:：]"
)
_REVERSAL_CELL_RE = re.compile(
    r"(?:推翻(?:了)?(?:刚才|刚刚|方才|此前|之前|先前|前面|以上|上面|前文|原有|原来|原|上述|该)?(?:的)?(?:结论|方案|决定|拍板|决策|判断)|"
    r"彻底否定|否定并放弃|"
    r"放弃(?:了)?(?:刚才|刚刚|方才|此前|之前|先前|前面|以上|上面|前文|原有|原来|原|上述|该)?(?:的)?(?:结论|方案|决定|拍板|决策|判断)|"
    r"(?:正式|彻底|坚决|明确)否决[^。！？!?；;\n]{0,24}(?:改为|改用|改拍板|转用|转而)|"
    r"改判(?:相反)?(?:结论|为|成)?|推翻原判|"
    r"撤回(?:了)?(?:刚才|刚刚|方才|此前|之前|先前|前面|原有|原来|原|上述|该)?(?:的)?(?:结论|方案|决定|拍板|决策|判断))"
)
_REFUTE_STRONG_RE = re.compile(r"(?:推翻|彻底否定|否定并放弃|撤回|否决)")
_CONCLUSION_LABEL_TAG_RE = re.compile(r"(?:结论|方案)\s*([A-Za-z0-9一二三四五])")
_AFFIRMATIVE_CONCLUSION_TAG_RE = re.compile(
    r"(?:最终决策|最终拍板|拍板结论|拍板决策|正式拍板|正式决策|改判决策|选型决策|选型结论|核心决策|核心结论|最终结论|当前决策|已定稿|定稿|架构决策|决策结论|决策拍板)"
)
_OVERTURNED_ASCII_STOP: frozenset[str] = frozenset({"the", "and", "for", "with"})
_OVERTURNED_CJK_STOP: frozenset[str] = frozenset(
    {
        "结论", "方案", "架构", "系统", "采用", "作为", "默认", "主方案", "确保",
        "之前", "先前", "彻底", "否定", "放弃", "推翻", "最终", "拍板", "决定",
        "改判", "相反", "问题", "硬约束", "核心", "议题", "实测", "导致", "并且",
    }
)


def _extract_same_sentence_prefix(raw_text: str, start: int) -> str:
    """提取证据起始偏移所在句中位于证据之前的同句前缀。"""
    if not raw_text or start <= 0:
        return ""
    pos = min(len(raw_text), start)
    while pos > 0 and raw_text[pos - 1] not in _SENTENCE_BOUNDARY_CHARS:
        pos -= 1
    return raw_text[pos:start].strip()


def _is_concession_cost_quote(quote: str) -> bool:
    """识别明确表达权衡妥协/让步代价的引文（如「接受秒级最终一致性」「牺牲吞吐」）。"""
    clean = (quote or "").strip()
    if not clean or _EXPLICIT_POSITIVE_CLAIM_RE.search(clean):
        return False
    return bool(
        _CONCESSION_COST_PREFIX_RE.search(clean)
        and _CONCESSION_TRADEOFF_OBJ_RE.search(clean)
    )


def _has_explicit_negative_drawback(text: str) -> bool:
    """识别显式负面短板/劣势表述，并排除同分句内已被否定或解决的正向表述。"""
    clean = (text or "").strip()
    if not clean:
        return False
    for match in _NEGATIVE_DRAWBACK_RE.finditer(clean):
        prefix = clean[: match.start()]
        # 仅在当前分句（最后一次标点/转折词之后）内判定否定或修复语义
        seg_start = 0
        for delim in _CLAUSE_BOUNDARY_CHARS + _SENTENCE_BOUNDARY_CHARS:
            pos = prefix.rfind(delim)
            if pos >= seg_start:
                seg_start = pos + 1
        for contrast_match in _CONTRAST_CLAUSE_SPLIT_RE.finditer(prefix):
            if contrast_match.end() > seg_start:
                seg_start = contrast_match.end()
        local_prefix = prefix[seg_start:]
        if _DRAWBACK_NEGATION_PREFIX_RE.search(local_prefix):
            continue
        if _DRAWBACK_CLAUSE_REMEDY_RE.search(local_prefix):
            continue
        return True
    return False


def _is_pure_negative_drawback_quote(quote: str) -> bool:
    """判定引文是否整体聚焦负面短板（排除「部署简单，但前缀检索偏慢」类正负混合整句）。"""
    clean = (quote or "").strip()
    if not clean:
        return False
    contrast_match = _CONTRAST_CLAUSE_SPLIT_RE.search(clean)
    if contrast_match:
        before = clean[: contrast_match.start()].strip(" ，,、；;")
        after = clean[contrast_match.end() :].strip(" ，,、；;")
        if before and not _has_explicit_negative_drawback(before):
            return False
        return _has_explicit_negative_drawback(after)
    return _has_explicit_negative_drawback(clean)


def _guard_inverted_risk_pro_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
) -> tuple[str, str, str, str]:
    """纠正小模型将显式负面短板、待评估/待验证风险句（及其续句）与让步代价句反转标为正向 pro 的幻觉极性。"""
    if kind != "pro" or origin not in (None, "body") or not isinstance(evidence, dict):
        return kind, label, tag, icon
    if evidence.get("source_type") == "inbox_doc":
        return kind, label, tag, icon
    quote = str(evidence.get("quote") or "").strip()
    if not quote:
        return kind, label, tag, icon
    is_negative_label = _has_explicit_negative_drawback(label)
    if is_negative_label:
        next_tag = "风险短板" if (not tag or _POSITIVE_TAG_RE.search(tag)) else tag
        next_icon = "⚠️" if (not tag or _POSITIVE_TAG_RE.search(tag)) else icon
        return "con", label, next_tag, next_icon
    if _EXPLICIT_POSITIVE_CLAIM_RE.search(quote):
        return kind, label, tag, icon
    is_negative_drawback_quote = _is_pure_negative_drawback_quote(quote)
    ev_start = evidence.get("start")
    prev_sentence = (
        _extract_previous_sentence(raw_text, ev_start)
        if type(ev_start) is int
        else ""
    )
    prev_clause = (
        _extract_previous_clause(raw_text, ev_start)
        if type(ev_start) is int
        else ""
    )
    quote_pending = bool(_PENDING_EVAL_RE.search(quote))
    quote_risk = bool(_RISK_METRIC_RE.search(quote))
    is_risk_continuation = bool(
        _CONTINUATION_CLAUSE_RE.search(quote)
        and prev_sentence
        and (_PENDING_EVAL_RE.search(prev_sentence) or _RISK_METRIC_RE.search(prev_sentence))
        and quote_risk
    )
    is_same_sentence_pending_risk = bool(
        prev_clause
        and _PENDING_EVAL_RE.search(prev_clause)
        and not _ACHIEVED_BENEFIT_PREV_RE.search(prev_clause)
        and (_AVOID_PREVENT_CLAUSE_RE.search(quote) or quote_risk)
    )
    is_concession_cost = _is_concession_cost_quote(quote)
    same_sent_prefix = _extract_same_sentence_prefix(raw_text, ev_start) if type(ev_start) is int else ""
    is_hard_constraint_item = bool(
        not _LEADING_CONTRAST_RE.search(quote)
        and not _ACHIEVED_BENEFIT_PREV_RE.search(prev_clause)
        and (
            _HARD_CONSTRAINT_SLA_RE.search(quote)
            or _CONSTRAINT_CELL_PREFIX_RE.search(same_sent_prefix)
            or _CONSTRAINT_CELL_PREFIX_RE.search(quote)
        )
    )
    unresolved_matches = list(_UNRESOLVED_DECISION_PREFIX_RE.finditer(same_sent_prefix))
    is_unresolved_decision_item = bool(
        not _LEADING_CONTRAST_RE.search(quote)
        and (
            _UNRESOLVED_DECISION_PREFIX_RE.search(quote)
            or (
                unresolved_matches
                and not _UNRESOLVED_POSITIVE_CONTRAST_RE.search(same_sent_prefix[unresolved_matches[-1].end() :])
            )
        )
    )
    if (
        not is_negative_drawback_quote
        and not quote_pending
        and not is_risk_continuation
        and not is_same_sentence_pending_risk
        and not is_concession_cost
        and not is_hard_constraint_item
        and not is_unresolved_decision_item
    ):
        return kind, label, tag, icon

    next_kind = (
        "con"
        if (
            is_negative_drawback_quote
            or is_concession_cost
            or is_risk_continuation
            or (quote_risk and not is_hard_constraint_item)
        )
        else "fact"
    )
    next_label = label
    positive_match = _UNGROUNDED_POSITIVE_LABEL_RE.search(label)
    label_ungrounded = (
        (is_unresolved_decision_item and not is_body_label_grounded_in_text(label, raw_text))
        or (is_hard_constraint_item and not is_body_label_grounded_in_text(label, quote))
    )
    if label_ungrounded or (positive_match and positive_match.group(0) not in quote):
        label_source = _LEADING_CONTRAST_RE.sub("", quote) if is_negative_drawback_quote else quote
        next_label = derive_grounded_label_from_quote(label_source)
    next_tag = tag
    next_icon = icon
    if is_concession_cost:
        if not next_tag or _POSITIVE_TAG_RE.search(next_tag) or _CONCESSION_TAG_RE.search(next_tag):
            next_tag = "代价让步"
            next_icon = "⚖️"
    elif not next_tag or _POSITIVE_TAG_RE.search(next_tag):
        if is_negative_drawback_quote:
            next_tag = "风险短板"
            next_icon = "⚠️"
        elif next_kind == "con":
            next_tag = "风险评估"
            next_icon = "⚠️"
        elif is_unresolved_decision_item:
            next_tag = "待决事项"
            next_icon = "📌"
        elif is_hard_constraint_item:
            next_tag = "约束事实"
            next_icon = "📌"
        else:
            next_tag = "待验证项"
            next_icon = "🧪"
    return next_kind, next_label, next_tag, next_icon


def _extract_binary_alternative_pair(quote: str) -> tuple[str, str] | None:
    """从「A 还是 B」或「备选方案是 A 和 B」类精简二元对比引文中提取并列双方名称。"""
    clean = _strip_outer_quotes(quote).strip("（）()[]【】 ")
    if not clean or len(clean) > 64 or _BINARY_ALT_INVALID_PUNCT_RE.search(clean):
        return None
    parts = [p.strip("（）()[]【】 ") for p in _BINARY_ALT_SEP_RE.split(clean)]
    if len(parts) != 2:
        intro_match = _EXPLICIT_ALT_INTRO_RE.match(clean)
        if not intro_match:
            return None
        tail = clean[intro_match.end() :].strip("（）()[]【】 ")
        parts = [p.strip("（）()[]【】 ") for p in _EXPLICIT_ALT_PAIR_SEP_RE.split(tail)]
        if len(parts) != 2:
            return None
    left, right = parts[0], parts[1]
    if not (2 <= len(left) <= 28 and 2 <= len(right) <= 28):
        return None
    if left.lower() == right.lower():
        return None
    if not any(ch.isalnum() for ch in left) or not any(ch.isalnum() for ch in right):
        return None
    return (left, right)


def _label_mentions_alternative(label: str, alt: str) -> bool:
    norm_label = _normalize_for_quote_match(label)
    norm_alt = _normalize_for_quote_match(alt)
    return bool(norm_alt) and norm_alt in norm_label


_COORD_MEASURE_HEADER_RE = re.compile(r"^[^。！？!?\n]{1,36}[:：]\s*")
_COORD_MEASURE_LEAD_RE = re.compile(
    r"^(?:(?:我们|我|目前|当前|短期|长期|后续|下一步|本次|此次|这边|线上|因此|所以|故而|综上|最终|复盘)?\s*"
    r"(?:建议|推荐|需要|需|必须|务必|应当|应该|请|计划|打算|考虑|尝试|优先|先|还要|还需|可|可以)\s*[:：]?\s*)+"
)
_COORD_BARE_BING_SEP = r"(?<![合归兼并吞一相])并(?![行列发非不重存购联排网入机且])"
_COORD_WORD_SEP = r"(?:并且|同时|以及|而且|另外|此外|还要|还需)"
_COORD_COMMA_QIE_SEP = r"(?<![暂况权尚并而])且(?![仅只])"
_COORD_CLAUSE_SEP_RE = re.compile(
    rf"(?:[；;，,]\s*(?:{_COORD_WORD_SEP}|{_COORD_COMMA_QIE_SEP}|{_COORD_BARE_BING_SEP})|[；;]|{_COORD_WORD_SEP}|{_COORD_BARE_BING_SEP})"
)
_COORD_SUB_ITEM_SEP_RE = re.compile(r"(?:\s*[、]\s*|\s*(?:与|和|及)\s*)")
_COORD_TECH_ID_RE = re.compile(r"(?<![A-Za-z0-9._-])[A-Za-z][A-Za-z0-9._-]{1,}(?![A-Za-z0-9._-])")
_COORD_TECH_ID_STOPWORDS: frozenset[str] = frozenset(
    {"the", "and", "for", "with", "from", "into", "that", "this", "when", "where", "no", "yes", "on", "off", "to", "in", "of", "ms", "kb", "mb", "gb", "tb", "hz"}
)
_COORD_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?\n]+")
_COORD_GENERIC_CJK_BIGRAMS: frozenset[str] = frozenset(
    {"建议", "推荐", "需要", "应当", "应该", "必须", "务必", "打算", "计划", "调整", "修改", "配置", "设置", "参数", "系统", "服务", "我们", "进行", "通过", "支持", "使用", "采用", "启用", "开启", "关闭", "优化"}
)


def _strip_coord_measure_lead(sentence: str) -> tuple[str, bool]:
    clean = _strip_outer_quotes(sentence).strip(" 。！？!?；;，,")
    if not clean:
        return "", False
    match = _COORD_MEASURE_LEAD_RE.match(clean)
    if match:
        return clean[match.end() :].strip(" ，,；;"), True
    header = _COORD_MEASURE_HEADER_RE.match(clean)
    if header:
        after = clean[header.end() :].strip(" ，,；;")
        sub_match = _COORD_MEASURE_LEAD_RE.match(after)
        if sub_match:
            return after[sub_match.end() :].strip(" ，,；;"), True
    return clean, False


def _extract_coord_tech_ids(text: str) -> list[str]:
    seen: set[str] = set()
    ids: list[str] = []
    for raw in _COORD_TECH_ID_RE.findall(text or ""):
        low = raw.lower().rstrip("._-")
        if len(low) < 2 or low in _COORD_TECH_ID_STOPWORDS or low in seen:
            continue
        seen.add(low)
        ids.append(low)
    return ids


def _extract_coord_cjk_bigrams(text: str) -> set[str]:
    bgs: set[str] = set()
    for run in _CJK_RUN_RE.findall(text or ""):
        for idx in range(len(run) - 1):
            bg = run[idx : idx + 2]
            if bg not in _DOMAIN_GENERIC_BIGRAMS and bg not in _COORD_GENERIC_CJK_BIGRAMS:
                bgs.add(bg)
    return bgs


def _is_coord_identifier_in_text(ident: str, text: str) -> bool:
    if not ident or not text:
        return False
    pattern = rf"(?<![a-z0-9._-]){re.escape(ident.lower())}(?![a-z0-9._-])"
    return bool(re.search(pattern, text.lower()))


def _split_coord_tech_sub_items(segment: str) -> list[str]:
    parts = [p.strip(" ，,；;、") for p in _COORD_SUB_ITEM_SEP_RE.split(segment or "")]
    parts = [p for p in parts if _non_ws_len(p) >= 3]
    if len(parts) < 2:
        return [segment]
    id_parts = sum(1 for p in parts if _extract_coord_tech_ids(p))
    return parts if id_parts >= 2 else [segment]


def _extract_coordinated_segments_from_sentence(sentence: str, *, require_lead: bool) -> list[str]:
    body, has_lead = _strip_coord_measure_lead(sentence)
    if not body or (require_lead and not has_lead):
        return []
    raw_parts = [p.strip(" ，,；;、") for p in _COORD_CLAUSE_SEP_RE.split(body)]
    parts = [p for p in raw_parts if _non_ws_len(p) >= 4]
    if len(parts) >= 2:
        return parts
    if len(_split_coord_tech_sub_items(body)) >= 2:
        return [body]
    return []


def _extract_coordinated_measure_segments(quote: str) -> list[str]:
    sentences = [s.strip() for s in _COORD_SENTENCE_SPLIT_RE.split(quote or "") if s.strip()]
    for sent in sentences:
        segs = _extract_coordinated_segments_from_sentence(sent, require_lead=True)
        if segs:
            return segs
    if len(sentences) == 1:
        return _extract_coordinated_segments_from_sentence(sentences[0], require_lead=False)
    return []


def has_coordinated_measure_sentence(text: str) -> bool:
    """判断正文片段是否包含带建议/行动引导词的单句多项并列治理或参数调整措施。"""
    if not text:
        return False
    return any(
        bool(_extract_coordinated_segments_from_sentence(sent, require_lead=True))
        for sent in _COORD_SENTENCE_SPLIT_RE.split(text)
        if sent.strip()
    )


def _is_coord_unit_covered_in_text(unit: str, text: str, other_units: list[str]) -> bool:
    if not text or not unit:
        return False
    other_ids = {i for o in other_units for i in _extract_coord_tech_ids(o)}
    unique_ids = [i for i in _extract_coord_tech_ids(unit) if i not in other_ids]
    other_bgs = {bg for o in other_units for bg in _extract_coord_cjk_bigrams(o)}
    unique_bgs = _extract_coord_cjk_bigrams(unit) - other_bgs
    if unique_ids:
        if any(_is_coord_identifier_in_text(uid, text) for uid in unique_ids):
            return True
        if len(unique_ids) == 1 and len(unique_bgs) >= 2:
            text_lower = text.lower()
            return sum(1 for bg in unique_bgs if bg in text_lower) >= 2
        return False
    norm_unit = _normalize_for_quote_match(unit)
    norm_text = _normalize_for_quote_match(text)
    if len(norm_unit) >= 4 and norm_unit in norm_text:
        return True
    text_lower = text.lower()
    return any(bg in text_lower for bg in unique_bgs)


def _quotes_overlap_for_coord_sibling(node: dict[str, Any], other: dict[str, Any]) -> bool:
    ev_a = node.get("evidence")
    ev_b = other.get("evidence")
    if not isinstance(ev_a, dict) or not isinstance(ev_b, dict):
        return False
    qa = str(ev_a.get("quote") or "").strip()
    qb = str(ev_b.get("quote") or "").strip()
    if qa and qa == qb:
        return True
    sa, ea = ev_a.get("start"), ev_a.get("end")
    sb, eb = ev_b.get("start"), ev_b.get("end")
    return (
        type(sa) is int and type(ea) is int and type(sb) is int and type(eb) is int
        and max(sa, sb) < min(ea, eb)
    )


def _build_coord_review_addon(missing_units: list[str]) -> str:
    joined = "；".join(missing_units)
    if len(joined) > 80:
        joined = joined[:79].rstrip("，,；;、 ") + "…"
    return f"此外未评估「{joined}」的边界影响，建议同步核验其参数副作用与生效窗口。"


def build_dropped_coordinated_measure_ops(working_graph: dict[str, Any]) -> list[dict[str, Any]]:
    """当 action/conclusion 引用单句多项并列治理或参数调整措施却仅保留部分操作项且无同级卡片补齐时，幂等补全标题与 conclusion 评价。"""
    nodes = working_graph.get("nodes") or []
    candidate_nodes = [
        n
        for n in nodes
        if isinstance(n, dict)
        and n.get("kind") in ("action", "conclusion")
        and not is_non_body_origin_node(n)
    ]
    if not candidate_nodes:
        return []
    nodes_by_id = {str(n.get("id") or ""): n for n in nodes if isinstance(n, dict) and n.get("id")}
    claimed_orphan_segs: set[tuple[tuple[str, ...], int]] = set()
    ops: list[dict[str, Any]] = []

    for node in candidate_nodes:
        ev = node.get("evidence")
        if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
            continue
        quote = str(ev.get("quote") or "").strip()
        segments = _extract_coordinated_measure_segments(quote)
        if not segments:
            continue
        seg_units = [_split_coord_tech_sub_items(seg) for seg in segments]
        all_units = [u for units in seg_units for u in units]
        if len(all_units) < 2:
            continue

        node_id = str(node.get("id") or "")
        parent_id = node.get("parent_id")
        label = str(node.get("label") or "").strip()
        # 同级兄弟与直接子节点（例如跨格结论文拆出子 action 卡）均视为已覆盖该操作项的关联节点
        related_nodes = [
            other
            for other in candidate_nodes
            if str(other.get("id") or "") != node_id
            and (
                other.get("parent_id") == parent_id
                or other.get("parent_id") == node_id
                or _quotes_overlap_for_coord_sibling(node, other)
            )
        ]
        self_cov = [
            _is_coord_unit_covered_in_text(u, label, [x for j, x in enumerate(all_units) if j != i])
            for i, u in enumerate(all_units)
        ]
        rel_cov = [
            any(
                _is_coord_unit_covered_in_text(
                    u, str(other.get("label") or ""), [x for j, x in enumerate(all_units) if j != i]
                )
                for other in related_nodes
            )
            for i, u in enumerate(all_units)
        ]
        missing_idx = {i for i in range(len(all_units)) if not self_cov[i] and not rel_cov[i]}
        covered_by_self = any(self_cov)

        next_label = label
        relevant_indices: list[int] = []
        relevant_segments: list[str] = []
        seg_key_base = tuple(segments)
        cursor = 0
        has_assigned_missing = False
        for seg_idx, (seg, units) in enumerate(zip(segments, seg_units)):
            idxs = list(range(cursor, cursor + len(units)))
            cursor += len(units)
            seg_self_hit = any(self_cov[i] for i in idxs)
            seg_rel_hit = any(rel_cov[i] for i in idxs)
            seg_missing = [i for i in idxs if i in missing_idx]
            absorb_orphan = (
                covered_by_self
                and bool(seg_missing)
                and not seg_self_hit
                and not seg_rel_hit
                and (seg_key_base, seg_idx) not in claimed_orphan_segs
            )
            if seg_self_hit or absorb_orphan:
                if absorb_orphan:
                    claimed_orphan_segs.add((seg_key_base, seg_idx))
                    relevant_indices.extend(idxs)
                else:
                    relevant_indices.extend(i for i in idxs if self_cov[i] or i in missing_idx)
                if seg_missing:
                    has_assigned_missing = True
                relevant_segments.append(seg)

        if covered_by_self and has_assigned_missing and relevant_segments:
            merged_label = "；".join(relevant_segments)
            if len(merged_label) > MAX_LABEL_CHARS:
                merged_label = merged_label[: MAX_LABEL_CHARS - 1].rstrip("，,；;、 ") + "…"
            if merged_label and merged_label != label:
                next_label = merged_label

        overrides: dict[str, Any] = {}
        if next_label != label:
            overrides["label"] = next_label

        if node.get("kind") == "conclusion" and relevant_indices:
            raw_review = str(node.get("ai_review") or "").strip()
            parent = nodes_by_id.get(str(parent_id or ""))
            base_review = raw_review or build_fallback_conclusion_ai_review(
                next_label,
                answer_quote=quote,
                topic_label=str(parent.get("label") or "") if parent else "",
                tag=str(node.get("tag") or ""),
            )
            missing_for_review: list[str] = []
            for i in relevant_indices:
                unit = all_units[i]
                others = [x for j, x in enumerate(all_units) if j != i]
                if not _is_coord_unit_covered_in_text(unit, base_review, others):
                    if i in missing_idx or _extract_coord_tech_ids(unit):
                        missing_for_review.append(unit)
            if missing_for_review:
                prefix = base_review if base_review.endswith(("。", "！", "？", "!", "?")) else f"{base_review}。"
                addon = _build_coord_review_addon(missing_for_review)
                next_review = clean_ai_review_text(f"{prefix} {addon}", max_len=MAX_AI_REVIEW_CHARS)
                if next_review and next_review != raw_review:
                    overrides["ai_review"] = next_review

        if overrides:
            ops.append(_copy_node_upsert_op(node, **overrides))
    return ops


def build_dropped_alternative_option_ops(working_graph: dict[str, Any]) -> list[dict[str, Any]]:
    """当 option 节点引用「A 还是 B」二元对比引文却仅保留单一候选且无兄弟节点补齐另一方时，幂等补全双方对比标题。"""
    nodes = working_graph.get("nodes") or []
    option_nodes = [
        n for n in nodes
        if isinstance(n, dict) and n.get("kind") == "option" and not is_non_body_origin_node(n)
    ]
    if not option_nodes:
        return []

    ops: list[dict[str, Any]] = []
    for node in option_nodes:
        ev = node.get("evidence")
        if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
            continue
        quote = str(ev.get("quote") or "").strip()
        pair = _extract_binary_alternative_pair(quote)
        if pair is None:
            continue
        alt_a, alt_b = pair
        label = str(node.get("label") or "").strip()
        has_a = _label_mentions_alternative(label, alt_a)
        has_b = _label_mentions_alternative(label, alt_b)
        if has_a == has_b:
            continue
        missing_alt = alt_b if has_a else alt_a
        node_id = str(node.get("id") or "")
        parent_id = node.get("parent_id")
        covered_by_sibling = any(
            str(other.get("id") or "") != node_id
            and (
                other.get("parent_id") == parent_id
                or (
                    isinstance(other.get("evidence"), dict)
                    and str(other["evidence"].get("quote") or "").strip() == quote
                )
            )
            and _label_mentions_alternative(str(other.get("label") or ""), missing_alt)
            for other in option_nodes
        )
        if covered_by_sibling:
            continue
        merged_label = f"{alt_a} / {alt_b}"
        if len(merged_label) > 60:
            merged_label = derive_grounded_label_from_quote(quote, max_len=36)
        ops.append(_copy_node_upsert_op(node, label=merged_label))
    return ops


def _guard_downgraded_conclusion_option_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
) -> tuple[str, str, str, str]:
    """将带有明确最终拍板或反转改判指令却被误标为 option 的正文卡片升格为 conclusion。"""
    if kind != "option" or origin not in (None, "body") or not isinstance(evidence, dict):
        return kind, label, tag, icon
    if evidence.get("source_type") == "inbox_doc":
        return kind, label, tag, icon
    quote = str(evidence.get("quote") or "").strip()
    if not quote or quote.endswith(("？", "?")) or _CANDIDATE_OPTION_MARKER_RE.search(quote):
        return kind, label, tag, icon
    ev_start = evidence.get("start")
    same_sent_prefix = _extract_same_sentence_prefix(raw_text, ev_start) if type(ev_start) is int else ""
    if "？" in same_sent_prefix or "?" in same_sent_prefix or _CANDIDATE_OPTION_MARKER_RE.search(same_sent_prefix):
        return kind, label, tag, icon
    if not (
        _DECISION_DIRECTIVE_QUOTE_RE.search(quote)
        or _DECISION_DIRECTIVE_PREFIX_RE.search(same_sent_prefix)
    ):
        return kind, label, tag, icon
    is_reversal = bool(_REVERSAL_CUE_RE.search(same_sent_prefix) or _REVERSAL_CUE_RE.search(quote))
    next_tag = tag
    next_icon = icon
    if not next_tag or _OPTION_GENERIC_TAG_RE.search(next_tag):
        next_tag = "改判决策" if is_reversal else "最终决策"
        next_icon = "💡"
    return "conclusion", label, next_tag, next_icon


_FABRICATED_OPTION_PREFIX_RE = re.compile(
    r"^(?:备选方案|候选方案|方案|备选|候选|路线)\s*[A-Za-z0-9一二三四五]\s*[:：]\s*"
)
_TRADEOFF_OPTION_TEXT_MARKER_RE = re.compile(r"(?:方案|备选|候选|路线(?!图))")
_FABRICATED_TRADEOFF_ISSUE_SUFFIX_RE = re.compile(
    r"(?:方案选型|架构选型|路线选型|方案对比|方案权衡|路线对比|路线权衡)$"
)
_EXTRA_CON_RISK_CUE_RE = re.compile(
    r"(?:缺点|缺陷|漏洞|隐患|风险|短板|瓶颈|代价|牺牲|损耗|成本|开销|崩溃|超时|失败|报错|异常|卡顿|阻塞|冲突|污染|退化|溢出|泄漏|丢失|不够|不足|不支持|无法|难以|太慢|太高|太贵|过大|过高|偏慢|偏高|偏大|偏弱|繁琐|复杂|昂贵|"
    r"增加.{0,6}(?:体积|开销|成本|延迟|耗时|内存|显存|依赖|复杂)|体积.{0,4}(?:变大|增大|膨胀|增加|偏大|过大))"
)
_CONSTRAINT_QUOTE_CUE_RE = re.compile(r"(?:约束|必须|仅允许|只允许|严禁|禁止|不得|红线|硬性)")
_CONSTRAINT_CELL_PREFIX_RE = re.compile(
    r"(?:^\s*|[。！？!?；;\n]\s*)(?:收敛约束|硬性约束|硬约束|强制约束|核心约束|前提约束|约束条件|边界约束|技术约束|性能约束|资源约束|约束|硬性前提|强制前提|核心前提|硬性要求|强制要求|前提条件|验收指标|红线)\s*[:：]"
)
_CONSTRAINT_METRIC_RE = re.compile(
    r"(?:必须(?:保证|满足|控制|达到|压在|在.{1,20}(?:内|以内|完成))|须在.{1,20}(?:内|以内|完成)|优先保障|不低于|不超过|不得(?:超过|高于|低于|少于)|不能(?:超过|高于|低于|少于)|控制在.{1,20}(?:内|以内)|硬性(?:约束|要求|前提)|硬约束|强制(?:前提|约束|要求)|红线)"
)
_RESOURCE_DIM_GROUPS: tuple[tuple[str, ...], ...] = (
    ("显存", "vram"),
    ("内存", "ram"),
    ("磁盘", "硬盘", "存储空间", "disk"),
    ("体积", "包大小", "安装包大小", "部署包", "bundle"),
    ("带宽", "流量", "bandwidth"),
    ("吞吐", "qps", "tps", "throughput"),
    ("延迟", "延时", "耗时", "latency"),
    ("cpu",),
    ("gpu",),
    ("npu",),
    ("功耗", "电量", "能耗", "耗电"),
    ("冷启动",),
    ("锁竞争", "死锁"),
    ("脑裂",),
    ("丢数据", "数据丢失"),
)
_LEADING_CON_MODAL_RE = re.compile(
    r"^会(?=(?:增加|导致|造成|降低|拖慢|占用|带来|增大|提高|上升|变慢|变大|变高|变差|引发|引入|产生|加重|加剧|消耗))"
)
_LABEL_QUOTE_STOP_CHARS: frozenset[str] = frozenset(
    "的了会在是有和与及或但而且更很太较偏高低大小多少长短快慢强弱着过也还都就"
)


def _has_label_quote_overlap(label: str, quote: str) -> bool:
    clean_label = "".join(
        ch for ch in _normalize_for_quote_match(label) if ch not in _LABEL_QUOTE_STOP_CHARS
    )
    clean_quote = "".join(
        ch for ch in _normalize_for_quote_match(quote) if ch not in _LABEL_QUOTE_STOP_CHARS
    )
    if len(clean_label) < 2 or len(clean_quote) < 2:
        return True
    for i in range(len(clean_label) - 1):
        if clean_label[i : i + 2] in clean_quote:
            return True
    return False


def _derive_grounded_polarity_label(quote: str, *, kind: str) -> str:
    clean = (quote or "").strip()
    if kind == "con":
        matches = list(_CONTRAST_CLAUSE_SPLIT_RE.finditer(clean))
        if matches:
            tail = clean[matches[-1].end() :].strip(" ，,。！？!?；;")
            if len(tail) >= 3:
                clean = tail
        clean = _LEADING_CONTRAST_RE.sub("", clean).strip()
        clean = _LEADING_CON_MODAL_RE.sub("", clean).strip()
    return derive_grounded_label_from_quote(clean)


def _guard_distorted_polarity_label_node(
    *,
    kind: str,
    label: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
) -> str:
    """拦截 pro/con 正文卡脱离自身 quote 偷换具体硬件/性能/部署维度词（如将「部署体积」歪写为「显存占用高」）。"""
    if kind not in ("pro", "con") or origin not in (None, "body") or not isinstance(evidence, dict):
        return label
    if evidence.get("source_type") in ("inbox_doc", "node_note"):
        return label
    quote = str(evidence.get("quote") or "").strip()
    if len(quote) < 4:
        return label
    label_lower = label.lower()
    quote_lower = quote.lower()
    label_groups = {
        idx for idx, grp in enumerate(_RESOURCE_DIM_GROUPS) if any(tok in label_lower for tok in grp)
    }
    if not label_groups:
        return label
    quote_groups = {
        idx for idx, grp in enumerate(_RESOURCE_DIM_GROUPS) if any(tok in quote_lower for tok in grp)
    }
    has_unmentioned_dim = bool(label_groups - quote_groups)
    if not has_unmentioned_dim:
        return label
    has_shared_dim = bool(label_groups & quote_groups)
    no_overlap = not _has_label_quote_overlap(label, quote)
    mutually_exclusive_dim = bool(quote_groups) and not has_shared_dim
    if no_overlap or mutually_exclusive_dim:
        return _derive_grounded_polarity_label(quote, kind=kind)
    return label


def _guard_ungrounded_constraint_conclusion_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    ai_review: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
) -> tuple[str, str, str, str, str]:
    """将纯约束条件/指标红线格中无拍板措辞却抢跑生成的 conclusion 降级为忠实于原文的 fact 约束卡。"""
    if kind != "conclusion" or origin not in (None, "body") or not isinstance(evidence, dict):
        return kind, label, tag, icon, ai_review
    if evidence.get("source_type") in ("inbox_doc", "node_note"):
        return kind, label, tag, icon, ai_review
    start = evidence.get("start")
    end = evidence.get("end")
    quote = evidence.get("quote")
    if (
        type(start) is not int
        or type(end) is not int
        or not isinstance(quote, str)
        or not quote.strip()
        or not (0 <= start < end <= len(raw_text))
        or raw_text[start:end] != quote
    ):
        return kind, label, tag, icon, ai_review
    cell_spans = _split_cell_spans(raw_text)
    covering = _find_cell_span_covering(cell_spans, start, end)
    cell_text = raw_text[covering[0] : covering[1]] if covering is not None else raw_text
    if _AFFIRMATIVE_DECISION_MARKER_RE.search(cell_text):
        return kind, label, tag, icon, ai_review
    same_sent_prefix = _extract_same_sentence_prefix(raw_text, start)
    is_constraint_prefixed = bool(
        _CONSTRAINT_CELL_PREFIX_RE.search(cell_text)
        or _CONSTRAINT_CELL_PREFIX_RE.search(same_sent_prefix)
        or _CONSTRAINT_CELL_PREFIX_RE.search(quote)
    )
    label_grounded_in_cell = is_body_label_grounded_in_text(label, cell_text)
    is_metric_with_borrowed_label = bool(
        _CONSTRAINT_METRIC_RE.search(quote) and not label_grounded_in_cell
    )
    if not is_constraint_prefixed and not is_metric_with_borrowed_label:
        return kind, label, tag, icon, ai_review
    next_label = label if label_grounded_in_cell else derive_grounded_label_from_quote(quote)
    return "fact", next_label, "约束事实", "📌", ""


_INCIDENT_REVIEW_PROMPT_RE = re.compile(
    r"(?:故障|事故|复盘|Failover|OOM|雪崩|写入黑洞|根因|宕机|崩溃)"
)
_INCIDENT_FACT_TAG_RE = re.compile(
    r"^(?:故障(?:现象|根因|原因|记录|表现|症状|事实|细节|过程)|"
    r"事故(?:现象|根因|原因|记录|事实)|"
    r"根因(?:事实|分析|定位|假设|判断|原因)?|"
    r"异常(?:现象|原因|表现|记录)|"
    r"问题(?:现象|根因|原因)|"
    r"报错(?:现象|原因|信息)|"
    r"现象(?:描述|记录|事实)?|"
    r"触发原因|直接原因|根本原因|直接诱因|客观事实)$"
)
_INCIDENT_FACT_CUE_RE = re.compile(
    r"(?:故障|事故|崩溃|宕机|\bOOM\b|\bFailover\b|写入黑洞|雪崩|死锁|脑裂|丢包|丢数据|数据丢失|"
    r"主从切换|从节点提升|未及时同步|未同步|同步延迟|分片槽位|连接池.{0,8}重试|"
    r"服务不可用|接口超时|请求超时|连接超时|内存溢出|磁盘打满|端口耗尽|进程退出|失联)",
    re.IGNORECASE,
)
_SUBJECTIVE_CONCLUSION_CUE_RE = re.compile(
    r"(?<!按)(?<!照)(?:建议(?:\s*[:：]|先|优先|立刻|立即|开启|关闭|调整|收紧|放宽|增加|降低|迁移|升级|回滚|改为|改成|使用|采用|引入|移除|配置|限制|上线|优化|补充|添加|设置|保留|禁用|启用|我|我们|尽快|后续|将|把)?|"
    r"我认为|我觉得|我们认为|我的判断|我的结论|我的观点|个人判断|个人认为|"
    r"(?:复盘|最终|核心|优化)?(?:结论|判断|主张|观点|决策|拍板|定论|提议)\s*[:：]|"
    r"结论是|结论建议|应当|应该|推荐|主张|认定|推断|决定|拍板|改判|定稿|定案|"
    r"必须(?:保证|改造|修复|上线|开启|关闭|收紧|回滚|迁移|升级))"
)


def _guard_objective_incident_conclusion_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    ai_review: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
) -> tuple[str, str, str, str, str]:
    """将无主观判断/建议措辞的客观故障现象与根因陈述从 conclusion 降级为 fact 并清空 ai_review。"""
    if kind != "conclusion" or origin not in (None, "body") or not isinstance(evidence, dict):
        return kind, label, tag, icon, ai_review
    if evidence.get("source_type") in ("inbox_doc", "node_note"):
        return kind, label, tag, icon, ai_review
    if tag and "推翻" in tag:
        return kind, label, tag, icon, ai_review
    quote = str(evidence.get("quote") or "").strip()
    if not quote:
        return kind, label, tag, icon, ai_review
    start = evidence.get("start")
    same_sent_prefix = _extract_same_sentence_prefix(raw_text, start) if type(start) is int else ""
    for span_text in (same_sent_prefix, quote, label):
        if span_text and (
            _AFFIRMATIVE_DECISION_MARKER_RE.search(span_text)
            or _SUBJECTIVE_CONCLUSION_CUE_RE.search(span_text)
        ):
            return kind, label, tag, icon, ai_review
    has_incident_tag = bool(tag and _INCIDENT_FACT_TAG_RE.match(tag))
    combined = f"{same_sent_prefix} {quote} {label}"
    has_incident_cue = bool(_INCIDENT_FACT_CUE_RE.search(combined))
    if not has_incident_tag and not has_incident_cue:
        return kind, label, tag, icon, ai_review
    next_tag = tag if has_incident_tag else "故障事实"
    next_icon = icon if (icon and icon != "💡") else "🩺"
    return "fact", label, next_tag, next_icon, ""


_TRADEOFF_ISSUE_TAG_RE = re.compile(r"(?:选型|对比|权衡|方案)")


def _is_symbol_only_text(text: str) -> bool:
    """判断文本是否仅由 Emoji / 复合 ZWJ / 标点符号 / 空白组成（不含任何字母、数字或汉字）。"""
    clean = (text or "").strip()
    return bool(clean) and not any(ch.isalnum() for ch in clean)


def _has_con_or_risk_signal(quote: str) -> bool:
    clean = (quote or "").strip()
    if not clean:
        return False
    return bool(
        _has_explicit_negative_drawback(clean)
        or _is_concession_cost_quote(clean)
        or _PENDING_EVAL_RE.search(clean)
        or _RISK_METRIC_RE.search(clean)
        or _AVOID_PREVENT_CLAUSE_RE.search(clean)
        or _NEGATIVE_DRAWBACK_RE.search(clean)
        or _EXTRA_CON_RISK_CUE_RE.search(clean)
    )


def _guard_ungrounded_tradeoff_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
    had_symbol_only_evidence: bool = False,
) -> tuple[str, str, str, str] | None:
    """拦截无方案对比依据时模型强套 tradeoff_decision 编造的方案 A/B、无风险语义的 con 幻觉及纯符号引文触发的选型议题标题。"""
    if origin not in (None, "body"):
        return kind, label, tag, icon
    if isinstance(evidence, dict) and evidence.get("source_type") in ("inbox_doc", "node_note"):
        return kind, label, tag, icon
    if kind not in ("issue", "option", "con"):
        return kind, label, tag, icon

    quote = str(evidence.get("quote") or "").strip() if isinstance(evidence, dict) else ""
    has_tradeoff = has_tradeoff_decision_signal(raw_text)

    if kind == "issue":
        if not has_tradeoff and _FABRICATED_TRADEOFF_ISSUE_SUFFIX_RE.search(label):
            if quote:
                next_label = derive_grounded_label_from_quote(quote)
            elif had_symbol_only_evidence:
                next_label = _FABRICATED_TRADEOFF_ISSUE_SUFFIX_RE.sub("", label).strip(" -·：:、") or "核心议题"
            else:
                return kind, label, tag, icon
            next_tag = "核心议题" if (not tag or _TRADEOFF_ISSUE_TAG_RE.search(tag)) else tag
            next_icon = "📌" if (not tag or _TRADEOFF_ISSUE_TAG_RE.search(tag)) else icon
            return kind, next_label, next_tag, next_icon
        return kind, label, tag, icon

    if kind == "option":
        if has_tradeoff:
            return kind, label, tag, icon
        has_fab_prefix = bool(_FABRICATED_OPTION_PREFIX_RE.match(label)) and not _TRADEOFF_OPTION_TEXT_MARKER_RE.search(raw_text)
        label_ungrounded = not is_body_label_grounded_in_text(label, raw_text)
        if not has_fab_prefix and not label_ungrounded:
            return kind, label, tag, icon
        if not quote:
            return None if (has_fab_prefix and label_ungrounded) else (kind, label, tag, icon)
        next_label = _FABRICATED_OPTION_PREFIX_RE.sub("", label).strip() if has_fab_prefix else label
        if not next_label or not is_body_label_grounded_in_text(next_label, raw_text):
            next_label = derive_grounded_label_from_quote(quote)
        replace_tag = not tag or bool(_OPTION_GENERIC_TAG_RE.search(tag))
        next_tag = ("约束事实" if _CONSTRAINT_QUOTE_CUE_RE.search(quote) else "客观事实") if replace_tag else tag
        next_icon = "📌" if replace_tag else icon
        return "fact", next_label, next_tag, next_icon

    # kind == "con"
    if quote and not is_body_label_grounded_in_text(label, raw_text) and not _has_con_or_risk_signal(quote):
        next_label = derive_grounded_label_from_quote(quote)
        next_tag = "约束事实" if _CONSTRAINT_QUOTE_CUE_RE.search(quote) else "客观事实"
        return "fact", next_label, next_tag, "📌"
    return kind, label, tag, icon


_EXPLICIT_NAMED_OPTION_PREFIX_RE = re.compile(
    r"^(?:备选方案|候选方案|可选方案|方案|备选|候选|路线|路径)\s*[A-Za-z0-9一二三四五甲乙丙丁]\s*[:：]"
)
_GENERIC_ISSUE_TAG_RE = re.compile(r"^(?:核心议题|核心问题|核心主线|议题|问题)$")
_EXPLICIT_PRO_QUOTE_PREFIX_RE = re.compile(
    r"^(?:优点|优势|好处|长处|亮点)\s*(?:是|在于|包括|有|[:：])"
)
_EXPLICIT_CON_QUOTE_PREFIX_RE = re.compile(
    r"^(?:缺点|劣势|短板|不足|局限|隐患|风险|痛点|弊端)\s*(?:是|在于|包括|有|[:：])"
)
_CON_NEGATED_VALUE_RE = re.compile(
    r"^(?:缺点|劣势|短板|不足|局限|隐患|风险|痛点|弊端)\s*(?:是|在于|包括|有|[:：])\s*(?:没有|不存在|为零|极低|几乎没有|已消除|已解决|可控|可忽略)"
)
_GENERIC_FACT_TAG_RE = re.compile(r"^(?:客观事实|事实约束|约束事实|背景脉络|背景事实|事实)$")
_POSITIVE_CONTRAST_SPLIT_RE = re.compile(r"(?:但是|然而|不过|但|却|好在|优点是|优势是|好处是)")


def _guard_downgraded_option_issue_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    parent_id: str | None,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
) -> tuple[str, str, str, str]:
    """将多方案权衡语境下明确以「方案A：/方案B：」开头的子议题节点纠偏回 option（绝不改写根节点）。"""
    if (
        kind != "issue"
        or parent_id is None
        or origin not in (None, "body")
        or not isinstance(evidence, dict)
        or evidence.get("source_type") in ("inbox_doc", "node_note")
    ):
        return kind, label, tag, icon
    if not has_tradeoff_decision_signal(raw_text):
        return kind, label, tag, icon
    quote = str(evidence.get("quote") or "").strip()
    if not (
        _EXPLICIT_NAMED_OPTION_PREFIX_RE.match(label.strip())
        or _EXPLICIT_NAMED_OPTION_PREFIX_RE.match(quote)
    ):
        return kind, label, tag, icon
    if (
        _AFFIRMATIVE_DECISION_MARKER_RE.search(label)
        or _OPEN_SELECTION_QUESTION_RE.search(label)
        or label.endswith(("？", "?"))
    ):
        return kind, label, tag, icon
    next_tag = "候选方案" if (not tag or _GENERIC_ISSUE_TAG_RE.match(tag)) else tag
    next_icon = "⚡" if (not icon or icon in ("🎯", "📌")) else icon
    return "option", label, next_tag, next_icon


def _guard_downgraded_pro_con_fact_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
) -> tuple[str, str, str, str]:
    """将多方案权衡语境下明确以「优点是/缺点是」起句且单极性纯净的 fact 节点纠偏回 pro / con。"""
    if (
        kind != "fact"
        or origin not in (None, "body")
        or not isinstance(evidence, dict)
        or evidence.get("source_type") in ("inbox_doc", "node_note")
    ):
        return kind, label, tag, icon
    if not has_tradeoff_decision_signal(raw_text):
        return kind, label, tag, icon
    quote = str(evidence.get("quote") or "").strip()
    if not quote:
        return kind, label, tag, icon
    if _EXPLICIT_PRO_QUOTE_PREFIX_RE.match(quote):
        if (
            _CONTRAST_CLAUSE_SPLIT_RE.search(quote)
            or _has_explicit_negative_drawback(quote)
            or _PENDING_EVAL_RE.search(quote)
        ):
            return kind, label, tag, icon
        next_tag = "方案优势" if (not tag or _GENERIC_FACT_TAG_RE.match(tag)) else tag
        next_icon = "✅" if (not icon or icon == "📌") else icon
        return "pro", label, next_tag, next_icon
    if _EXPLICIT_CON_QUOTE_PREFIX_RE.match(quote):
        if _CON_NEGATED_VALUE_RE.match(quote) or _POSITIVE_CONTRAST_SPLIT_RE.search(quote):
            return kind, label, tag, icon
        next_tag = "方案风险" if (not tag or _GENERIC_FACT_TAG_RE.match(tag)) else tag
        next_icon = "⚠️" if (not icon or icon == "📌") else icon
        return "con", label, next_tag, next_icon
    return kind, label, tag, icon


_QUESTION_FACT_GUARD_RE = re.compile(
    r"(?:选哪|采用哪|用哪|走哪|哪款|哪种|哪个|哪家|哪些|"
    r"怎么选|如何选|怎样选|怎么拍板|如何拍板|如何取舍|怎么取舍|是否应该|要不要|该不该)"
)
_BACKGROUND_OR_FACT_TAG_RE = re.compile(
    r"^(?:客观事实|事实约束|约束事实|背景脉络|背景事实|场景背景|场景描述|问题背景|背景信息|背景|事实)$"
)


def _guard_downgraded_question_fact_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    parent_id: str | None,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
) -> tuple[str, str, str, str]:
    """防止明确以「？」结尾的开放选型/核心问句被降级标为 fact（如「场景背景」）。"""
    if (
        kind != "fact"
        or origin not in (None, "body")
        or not isinstance(evidence, dict)
        or evidence.get("source_type") in ("inbox_doc", "node_note")
    ):
        return kind, label, tag, icon
    quote = str(evidence.get("quote") or "").strip()
    if not quote or not quote.endswith(("？", "?")):
        return kind, label, tag, icon
    if not _QUESTION_FACT_GUARD_RE.search(quote):
        return kind, label, tag, icon
    if (
        _HARD_CONSTRAINT_SLA_RE.search(quote)
        or _CONSTRAINT_CELL_PREFIX_RE.search(quote)
        or _AFFIRMATIVE_DECISION_MARKER_RE.search(quote)
        or _is_daily_note_paragraph(quote)
    ):
        return kind, label, tag, icon
    if not tag or _BACKGROUND_OR_FACT_TAG_RE.match(tag):
        next_tag = "核心议题" if parent_id is None else "关联议题"
    else:
        next_tag = tag
    next_icon = "🎯" if (not icon or icon in ("📌", "📄", "ℹ️", "🧭")) else icon
    return "issue", label, next_tag, next_icon


def _guard_daily_note_issue_node(
    *,
    kind: str,
    label: str,
    tag: str,
    icon: str,
    evidence: dict[str, Any] | None,
    origin: NodeOrigin | None,
    raw_text: str,
) -> tuple[str, str, str, str]:
    """防止带轻微放松自省语气的纯生活随笔段落被误标为紫色 issue 主干议题，统一保留为柔和 fact 卡片。"""
    if kind != "issue" or origin not in (None, "body"):
        return kind, label, tag, icon
    if isinstance(evidence, dict) and evidence.get("source_type") in ("inbox_doc", "node_note"):
        return kind, label, tag, icon
    para_text = ""
    if isinstance(evidence, dict) and type(evidence.get("start")) is int and type(evidence.get("end")) is int:
        ev_s, ev_e = evidence["start"], evidence["end"]
        for ps, pe, p_seg in _iter_trimmed_paragraphs(raw_text):
            if max(ev_s, ps) < min(ev_e, pe):
                para_text = p_seg
                break
    if not para_text and isinstance(evidence, dict) and isinstance(evidence.get("quote"), str):
        para_text = evidence["quote"].strip()
    if not para_text:
        return kind, label, tag, icon
    if _extract_explicit_math_spans(para_text):
        return kind, label, tag, icon
    if any(tok in para_text for tok in _TECH_OR_DECISION_HINTS) or any(tok in para_text for tok in _EXTENDED_TECH_HINTS):
        return kind, label, tag, icon
    cleaned_for_cues = _NEGATED_PLAN_PHRASE_RE.sub("", para_text)
    if _DAILY_NOTE_NON_FACT_CUE_RE.search(cleaned_for_cues):
        return kind, label, tag, icon
    if tag != "日常随笔" and not _is_daily_note_paragraph(para_text):
        return kind, label, tag, icon
    return "fact", label, "日常随笔", "🌿"


def _normalize_cell_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def find_verbatim_duplicate_source_cell(
    prev_body: str,
    curr_body: str,
    graph: dict[str, Any],
) -> tuple[int, int] | None:
    """识别仅新增了一个或多个与既有已建卡思考格逐字完全相同（忽略空白折行）的思考格。

    使用思考格多重集差值（而非纯字符 LCP/LCS），确保共享前缀（如均为「核心议题：」开头）
    的中间插入、尾部追加或顶部前置均能准确识别，且绝不误伤单句重复或含修改的编辑轮次。
    """
    if not prev_body or not curr_body or prev_body == curr_body:
        return None
    prev_cells = [
        norm
        for s, e in _split_cell_spans(prev_body)
        if (norm := _normalize_cell_text(prev_body[s:e]))
    ]
    curr_entries = [
        (s, e, norm)
        for s, e in _split_cell_spans(curr_body)
        if (norm := _normalize_cell_text(curr_body[s:e]))
    ]
    if len(curr_entries) <= len(prev_cells):
        return None
    prev_counts = Counter(prev_cells)
    curr_counts = Counter(norm for _s, _e, norm in curr_entries)
    # 只要有任意既有思考格被删改，立即交由正常流/对账处理
    for text, count in prev_counts.items():
        if curr_counts.get(text, 0) < count:
            return None
    added_texts = [text for text, count in curr_counts.items() if count > prev_counts.get(text, 0)]
    if not added_texts:
        return None
    nodes = graph.get("nodes") or []
    first_matched_span: tuple[int, int] | None = None
    for added in added_texts:
        if prev_counts.get(added, 0) < 1 or len(added) < 8:
            return None
        matching_spans = [(s, e) for s, e, norm in curr_entries if norm == added]
        backed_span: tuple[int, int] | None = None
        for ms, me in matching_spans:
            for node in nodes:
                if node.get("kind") == "ghost_question" or is_non_body_origin_node(node):
                    continue
                ev = node.get("evidence")
                if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
                    continue
                es, ee = ev.get("start"), ev.get("end")
                eq = ev.get("quote")
                if (
                    type(es) is int
                    and type(ee) is int
                    and isinstance(eq, str)
                    and eq.strip()
                    and 0 <= es < ee <= len(curr_body)
                    and curr_body[es:ee] == eq
                    and min(ee, me) > max(es, ms)
                ):
                    backed_span = (ms, me)
                    break
            if backed_span is not None:
                break
        if backed_span is None:
            return None
        if first_matched_span is None:
            first_matched_span = backed_span
    return first_matched_span


def is_ungrounded_candidate_conclusion(
    op: dict[str, Any],
    raw_text: str,
    existing_nodes: list[dict[str, Any]],
) -> bool:
    """拦截开放选型/候选方案语境下缺乏任何拍板决定措辞却强行捏造的 conclusion 卡片。"""
    if op.get("op") != "upsert_node" or op.get("kind") != "conclusion" or is_non_body_origin_node(op):
        return False
    ev = op.get("evidence")
    if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
        return False
    start = ev.get("start")
    end = ev.get("end")
    quote = ev.get("quote")
    if (
        type(start) is not int
        or type(end) is not int
        or not isinstance(quote, str)
        or not quote.strip()
        or not (0 <= start < end <= len(raw_text))
        or raw_text[start:end] != quote
    ):
        return False
    cell_spans = _split_cell_spans(raw_text)
    covering = _find_cell_span_covering(cell_spans, start, end)
    cell_text = raw_text[covering[0] : covering[1]] if covering is not None else raw_text
    if _AFFIRMATIVE_DECISION_MARKER_RE.search(cell_text):
        return False
    same_sent_prefix = _extract_same_sentence_prefix(raw_text, start)
    enclosing_sentence = f"{same_sent_prefix}{quote}"
    is_candidate_framed = bool(
        _CANDIDATE_SENTENCE_PREFIX_RE.search(enclosing_sentence)
        or _CANDIDATE_SENTENCE_PREFIX_RE.search(quote)
    )
    has_open_q = bool(_OPEN_SELECTION_QUESTION_RE.search(cell_text))
    has_decision_tag = bool(_DECISION_TAG_RE.search(str(op.get("tag") or "")))
    norm_q = _normalize_for_quote_match(quote)
    matches_existing_option = bool(norm_q) and any(
        n.get("kind") == "option"
        and not is_non_body_origin_node(n)
        and isinstance(n.get("evidence"), dict)
        and _normalize_for_quote_match(str(n["evidence"].get("quote") or "")) == norm_q
        for n in existing_nodes
    )
    return is_candidate_framed or (has_open_q and (has_decision_tag or matches_existing_option))


def _valid_body_node_span(raw_body: str, node: dict[str, Any]) -> tuple[int, int, str] | None:
    ev = node.get("evidence")
    if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
        return None
    start, end, quote = ev.get("start"), ev.get("end"), ev.get("quote")
    if (
        type(start) is int
        and type(end) is int
        and isinstance(quote, str)
        and bool(quote.strip())
        and 0 <= start < end <= len(raw_body)
        and raw_body[start:end] == quote
    ):
        return (start, end, quote)
    return None


def _extract_reversal_entity_tokens(text: str) -> tuple[set[str], set[str]]:
    ascii_tokens = {
        tok
        for tok in re.findall(r"[a-z][a-z0-9_+-]{1,}", (text or "").lower())
        if tok not in _OVERTURNED_ASCII_STOP
    }
    cleaned = re.sub(r"[a-z0-9_+-]+", " ", (text or "").lower())
    cjk_bigrams: set[str] = set()
    for part in re.split(r"[\s，。！？、；：（）()【】\[\]·\-—/]+", cleaned):
        if len(part) < 2 or part in _OVERTURNED_CJK_STOP:
            continue
        if not any("\u4e00" <= ch <= "\u9fff" for ch in part):
            continue
        stripped = part
        for stop in _OVERTURNED_CJK_STOP:
            stripped = stripped.replace(stop, " ")
        for seg in stripped.split():
            if len(seg) >= 2:
                for i in range(len(seg) - 1):
                    cjk_bigrams.add(seg[i : i + 2])
    return ascii_tokens, cjk_bigrams


def _copy_node_upsert_op(node: dict[str, Any], **overrides: Any) -> dict[str, Any]:
    op: dict[str, Any] = {
        "op": "upsert_node",
        "id": str(node["id"]),
        "kind": node["kind"],
        "label": str(node.get("label") or ""),
        "parent_id": node.get("parent_id"),
    }
    for key in (
        "tag", "icon", "evidence", "insert_skeleton", "pinned", "x", "y",
        "origin", "stage", "dev_status", "collapsed", "note", "ai_review",
        "latex", "ref_doc_ids", "personal_eligible",
    ):
        if key in node and node[key] is not None:
            op[key] = node[key]
    op.update(overrides)
    return op


def _match_overturned_conclusion(
    raw_body: str,
    rc_start: int,
    rc_text: str,
    prior_conclusions: list[dict[str, Any]],
    new_conclusions: list[dict[str, Any]],
    cell_spans: list[tuple[int, int]],
) -> dict[str, Any] | None:
    if not prior_conclusions:
        return None
    if len(prior_conclusions) == 1:
        return prior_conclusions[0]
    rev_tags = set(_CONCLUSION_LABEL_TAG_RE.findall(rc_text))
    if rev_tags:
        tag_hits: list[dict[str, Any]] = []
        for cand in prior_conclusions:
            span = _valid_body_node_span(raw_body, cand)
            if span is None:
                continue
            cov = _find_cell_span_covering(cell_spans, span[0], span[1])
            cand_ctx = raw_body[cov[0] : span[1]] if cov is not None else span[2]
            if rev_tags & set(_CONCLUSION_LABEL_TAG_RE.findall(cand_ctx)):
                tag_hits.append(cand)
        if len(tag_hits) == 1:
            return tag_hits[0]
    neg_sentences = " ".join(
        s for s in re.split(r"[。！？!?；;\n]+", rc_text)
        if _REVERSAL_CELL_RE.search(s) or any(k in s for k in ("否定", "否决", "放弃", "推翻", "导致"))
    ) or rc_text
    neg_ascii, neg_cjk = _extract_reversal_entity_tokens(neg_sentences)
    scored: list[tuple[int, dict[str, Any]]] = []
    for cand in prior_conclusions:
        span = _valid_body_node_span(raw_body, cand)
        cand_ascii, cand_cjk = _extract_reversal_entity_tokens(f"{cand.get('label') or ''} {span[2] if span else ''}")
        score = len(cand_ascii & neg_ascii) * 2 + len(cand_cjk & neg_cjk)
        if score > 0:
            scored.append((score, cand))
    if scored:
        scored.sort(key=lambda item: item[0], reverse=True)
        top_score = scored[0][0]
        top_cands = [cand for sc, cand in scored if sc == top_score]
        if len(top_cands) == 1:
            return top_cands[0]
    new_parents = {nc.get("parent_id") for nc in new_conclusions}
    same_parent = [c for c in prior_conclusions if c.get("parent_id") in new_parents]
    if len(same_parent) == 1:
        return same_parent[0]
    return None


def build_conclusion_reversal_ops(
    raw_body: str,
    working_graph: dict[str, Any],
    *,
    prev_node_ids: set[str],
) -> list[dict[str, Any]]:
    """当后序思考格明确推翻前序结论并改判新结论时，幂等补齐反驳归属、替代跨边与「已被推翻」状态标签。"""
    cell_spans = _split_cell_spans(raw_body)
    if len(cell_spans) < 2:
        return []
    nodes = working_graph.get("nodes") or []
    edges = working_graph.get("edges") or []
    body_conclusions = [
        n
        for n in nodes
        if n.get("kind") == "conclusion"
        and not is_non_body_origin_node(n)
        and _valid_body_node_span(raw_body, n) is not None
    ]
    if not body_conclusions:
        return []

    ops: list[dict[str, Any]] = []
    for rc_start, rc_end in cell_spans:
        rc_text = raw_body[rc_start:rc_end]
        if not _REVERSAL_CELL_RE.search(rc_text):
            continue
        prior_all = [
            c
            for c in body_conclusions
            if (span := _valid_body_node_span(raw_body, c)) is not None and span[1] <= rc_start
        ]
        prior_prev = [c for c in prior_all if str(c.get("id") or "") in prev_node_ids]
        prior_pool = prior_prev if prior_prev else prior_all
        new_conclusions = [
            c
            for c in body_conclusions
            if (span := _valid_body_node_span(raw_body, c)) is not None
            and rc_start <= span[0]
            and span[1] <= rc_end
        ]
        old_c = _match_overturned_conclusion(raw_body, rc_start, rc_text, prior_pool, new_conclusions, cell_spans)
        if old_c is None:
            continue
        old_id = str(old_c["id"])
        old_parent = old_c.get("parent_id")
        new_conclusions = [c for c in new_conclusions if str(c.get("id") or "") != old_id]

        # 1) 将挂在共同父议题下的反驳论据 con 挂到被推翻结论 A 下，并标注推翻/反驳关系
        for node in nodes:
            if node.get("kind") != "con" or is_non_body_origin_node(node):
                continue
            nid = str(node.get("id") or "")
            if not nid or nid == old_id or nid in prev_node_ids:
                continue
            span = _valid_body_node_span(raw_body, node)
            if span is None or not (rc_start <= span[0] and span[1] <= rc_end):
                continue
            if _is_concession_cost_quote(span[2]):
                continue
            rel = "推翻" if _REFUTE_STRONG_RE.search(span[2]) else "反驳"
            if node.get("parent_id") == old_parent:
                ops.append(_copy_node_upsert_op(node, parent_id=old_id))
                ops.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_{old_id}_{nid}"[:MAX_EDGE_ID_CHARS],
                        "from": old_id,
                        "to": nid,
                        "relation": rel,
                        "edge_kind": "tree",
                    }
                )
            elif node.get("parent_id") == old_id:
                existing_tree_edge = next(
                    (
                        e
                        for e in edges
                        if e.get("from") == old_id
                        and e.get("to") == nid
                        and e.get("edge_kind") != "reference_link"
                    ),
                    None,
                )
                if existing_tree_edge is None or not str(existing_tree_edge.get("relation") or "").strip():
                    ops.append(
                        {
                            "op": "upsert_edge",
                            "id": str(existing_tree_edge.get("id") or f"e_{old_id}_{nid}")[:MAX_EDGE_ID_CHARS]
                            if existing_tree_edge
                            else f"e_{old_id}_{nid}"[:MAX_EDGE_ID_CHARS],
                            "from": old_id,
                            "to": nid,
                            "relation": rel,
                            "edge_kind": "tree",
                        }
                    )

        # 2) 新结论 B 与旧结论 A 建立 reference_link 替代边，并将旧结论 A 标签更新为「已被推翻」
        if new_conclusions:
            new_id = str(new_conclusions[0]["id"])
            has_ref_link = any(
                e.get("edge_kind") == "reference_link"
                and {str(e.get("from") or ""), str(e.get("to") or "")} == {new_id, old_id}
                for e in edges
            )
            if not has_ref_link:
                ops.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_ref_{new_id}_{old_id}"[:MAX_EDGE_ID_CHARS],
                        "from": new_id,
                        "to": old_id,
                        "relation": "推翻并替代",
                        "edge_kind": "reference_link",
                    }
                )
            old_tag = str(old_c.get("tag") or "").strip()
            old_review = str(old_c.get("ai_review") or "").strip()
            old_icon = str(old_c.get("icon") or "").strip()
            needs_overturn_tag = old_tag != "已被推翻" and (
                not old_tag or bool(_AFFIRMATIVE_CONCLUSION_TAG_RE.search(old_tag))
            )
            is_overturned = needs_overturn_tag or old_tag == "已被推翻"
            needs_overturn_review = (
                is_overturned and old_review != _OVERTURNED_CONCLUSION_AI_REVIEW
            )
            needs_overturn_icon = (
                is_overturned and old_icon != _OVERTURNED_CONCLUSION_ICON
            )
            if needs_overturn_tag or needs_overturn_review or needs_overturn_icon:
                overrides: dict[str, Any] = {}
                if needs_overturn_tag:
                    overrides["tag"] = "已被推翻"
                if needs_overturn_icon:
                    overrides["icon"] = _OVERTURNED_CONCLUSION_ICON
                if needs_overturn_review:
                    overrides["ai_review"] = _OVERTURNED_CONCLUSION_AI_REVIEW
                ops.append(_copy_node_upsert_op(old_c, **overrides))

    return ops


def parse_and_validate_graph_op(
    line: str,
    raw_text: str,
    *,
    existing_ghost_ids: set[str],
    reference_docs: dict[str, str] | None = None,
    default_origin: NodeOrigin | None = None,
    default_stage: NodeStage | None = None,
    default_hint_start: int | None = None,
    prefer_evidence_range: tuple[int, int] | None = None,
    claimed_formula_spans: set[tuple[int, int]] | None = None,
    rewritten_example_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    """解析并校验单条 Graph Op JSON 对象；非法行安全忽略，返回规范化 op 字典或 None。"""
    stripped = (line or "").strip()
    if not stripped or stripped.startswith("```"):
        return None
    if not (stripped.startswith("{") and stripped.endswith("}")):
        return None
    try:
        payload = json.loads(stripped)
    except (TypeError, ValueError):
        # 兼容非 XGrammar 场景下小模型把 "end":32 漏引号写成 "end:32" 及未双写反斜杠的 LaTeX 命令（如 \sqrt/\lambda）
        repaired = _MALFORMED_OFFSET_KEY_RE.sub(r'"\1":\2', stripped)
        try:
            payload = json.loads(repaired)
        except (TypeError, ValueError):
            esc_repaired = _repair_malformed_json_escapes(repaired)
            if esc_repaired == repaired:
                return None
            try:
                payload = json.loads(esc_repaired)
            except (TypeError, ValueError):
                return None
    if not isinstance(payload, dict):
        return None

    raw_op = payload.get("op")
    op = _GRAPH_OP_ALIASES.get(raw_op.strip().lower(), "") if isinstance(raw_op, str) else ""
    if op == "upsert_node":
        node_id = _clean_text(payload.get("id"), max_len=64)
        kind = payload.get("kind")
        label = _clean_text(payload.get("label"), max_len=240)
        if not node_id or kind not in VALID_CARD_KINDS or not label:
            return None
        parent_raw = payload.get("parent_id")
        parent_id = _clean_text(parent_raw, max_len=64) if isinstance(parent_raw, str) and parent_raw.strip() else None
        if parent_id == node_id:
            parent_id = None

        raw_origin = payload.get("origin")
        origin: NodeOrigin | None = (
            raw_origin if isinstance(raw_origin, str) and raw_origin in VALID_NODE_ORIGINS else default_origin
        )  # type: ignore[assignment]
        raw_stage = payload.get("stage")
        stage: NodeStage | None = (
            raw_stage if isinstance(raw_stage, str) and raw_stage in VALID_NODE_STAGES else default_stage
        )  # type: ignore[assignment]
        orig_kind = kind
        raw_note = _clean_text(payload.get("note"), max_len=360)
        raw_ai_review = clean_ai_review_text(payload.get("ai_review"), max_len=280)
        raw_latex_payload = payload.get("latex")
        raw_latex_was_degenerate = (
            isinstance(raw_latex_payload, str)
            and _is_degenerate_formula_latex(
                _strip_outer_latex_delimiters(_restore_json_escaped_latex(raw_latex_payload))
            )
        )
        raw_latex = clean_latex_expression(raw_latex_payload)
        raw_tag = clean_card_tag(payload.get("tag"))
        raw_icon = clean_card_icon(payload.get("icon"))
        raw_ref_ids = payload.get("ref_doc_ids")
        ref_doc_ids = (
            [str(x).strip() for x in raw_ref_ids if isinstance(x, str) and x.strip()][:8]
            if isinstance(raw_ref_ids, list)
            else []
        )

        if kind == "ghost_question":
            if node_id not in existing_ghost_ids and len(existing_ghost_ids) >= MAX_GHOST_QUESTIONS:
                return None
            existing_ghost_ids.add(node_id)
            raw_skeleton = _clean_text(payload.get("insert_skeleton"), max_len=360)
            clean_label = _clean_ghost_question_label(label, raw_skeleton) or label
            skeleton = (
                extract_ghost_skeleton_prefix({"label": clean_label, "insert_skeleton": raw_skeleton})
                if raw_skeleton
                else ""
            )
            result: dict[str, Any] = {
                "op": "upsert_node",
                "id": node_id,
                "kind": kind,
                "label": clean_label,
                "parent_id": parent_id,
            }
            if raw_tag:
                result["tag"] = raw_tag
            if raw_icon:
                result["icon"] = raw_icon
            if skeleton:
                result["insert_skeleton"] = skeleton
            if origin:
                result["origin"] = origin
            if stage:
                result["stage"] = stage
            return result

        # 若某节点从 ghost_question 转为实线卡片，释放盲点名额
        existing_ghost_ids.discard(node_id)
        if kind == "formula" and not raw_latex:
            for alt_key in ("formula", "expression", "equation"):
                alt_latex = clean_latex_expression(payload.get(alt_key))
                if alt_latex:
                    raw_latex = alt_latex
                    break
        raw_evidence = payload.get("evidence") if payload.get("evidence") is not None else payload.get("quote")
        raw_evidence_is_empty = (
            raw_evidence is None
            or (isinstance(raw_evidence, str) and not raw_evidence.strip())
            or (isinstance(raw_evidence, dict) and not str(raw_evidence.get("quote") or "").strip())
        )
        if (
            isinstance(raw_evidence, str)
            and payload.get("source_doc_id")
            and isinstance(payload.get("source_doc_id"), str)
        ):
            raw_evidence = {
                "quote": raw_evidence,
                "source_type": "inbox_doc",
                "source_id": str(payload["source_doc_id"]).strip(),
            }
        evidence = validate_evidence(
            raw_text,
            raw_evidence,
            reference_docs=reference_docs,
            default_hint_start=default_hint_start,
            prefer_evidence_range=prefer_evidence_range,
        )
        # 拒绝将纯 Emoji / 符号串作为含文字标题的正文证据引文
        had_symbol_only_evidence = False
        if (
            origin in (None, "body")
            and isinstance(evidence, dict)
            and evidence.get("source_type") not in ("inbox_doc", "node_note")
            and _is_symbol_only_text(str(evidence.get("quote") or ""))
            and not _is_symbol_only_text(label)
        ):
            evidence = None
            had_symbol_only_evidence = True
        raw_quote_candidate = (
            raw_evidence.get("quote") if isinstance(raw_evidence, dict) else raw_evidence
        )
        quote_texts_for_macro_check = [
            q
            for q in (
                evidence.get("quote") if isinstance(evidence, dict) else None,
                raw_quote_candidate,
            )
            if isinstance(q, str) and q.strip()
        ]
        stripped_invalid_macro = (
            kind == "formula"
            and bool(raw_latex)
            and origin in (None, "body")
            and _matches_stripped_invalid_macro_in_quote(
                raw_latex,
                quote_texts_for_macro_check,
                raw_text=raw_text,
            )
        )
        if stripped_invalid_macro:
            raw_latex = ""

        if (
            kind == "formula"
            and origin in (None, "body")
            and raw_latex_was_degenerate
        ):
            return None
        if (
            kind == "formula"
            and raw_latex
            and origin in (None, "body")
            and _has_hallucinated_formula_symbols(raw_latex, raw_text)
        ):
            return None
        if kind == "formula" and raw_latex and _is_trivial_symbol_latex(raw_latex):
            upgraded_latex, upgraded_ev, upgraded_span = recover_formula_fields_from_body(
                label,
                raw_text,
                evidence=evidence,
                raw_evidence=raw_evidence,
                claimed_spans=claimed_formula_spans,
                reference_docs=reference_docs,
                symbol_hint=raw_latex,
            )
            if upgraded_latex:
                raw_latex = upgraded_latex
                if upgraded_ev is not None and (
                    evidence is None or not _evidence_fully_covers_span(evidence, upgraded_span)
                ):
                    evidence = upgraded_ev
        elif kind == "formula" and not raw_latex and not stripped_invalid_macro:
            recovered_latex, recovered_ev, recovered_span = recover_formula_fields_from_body(
                label,
                raw_text,
                evidence=evidence,
                raw_evidence=raw_evidence,
                claimed_spans=claimed_formula_spans,
                reference_docs=reference_docs,
                allow_single_fallback=(raw_icon == "∑" or any(tok in raw_tag for tok in _FORMULA_TAG_HINT_TOKENS)),
            )
            if recovered_latex:
                raw_latex = recovered_latex
                if recovered_ev is not None and (
                    evidence is None or not _evidence_fully_covers_span(evidence, recovered_span)
                ):
                    evidence = recovered_ev
        elif should_attempt_fact_formula_promotion(
            kind=kind,
            origin=origin,
            tag=raw_tag,
            icon=raw_icon,
            label=label,
            latex=raw_latex,
            evidence=evidence,
        ):
            recovered_latex, recovered_ev, recovered_span = recover_formula_fields_from_body(
                label,
                raw_text,
                evidence=evidence,
                raw_evidence=raw_evidence,
                claimed_spans=claimed_formula_spans,
                reference_docs=reference_docs,
                allow_single_fallback=(raw_icon == "∑" or any(tok in raw_tag for tok in _FORMULA_TAG_HINT_TOKENS)),
            )
            if recovered_latex:
                kind = "formula"
                raw_latex = recovered_latex
                if recovered_ev is not None and (
                    evidence is None or not _evidence_fully_covers_span(evidence, recovered_span)
                ):
                    evidence = recovered_ev
        elif (
            kind == "formula"
            and raw_latex
            and claimed_formula_spans is not None
            and isinstance(evidence, dict)
            and type(evidence.get("start")) is int
            and type(evidence.get("end")) is int
        ):
            ev_s, ev_e = evidence["start"], evidence["end"]
            for cand in extract_explicit_formula_candidates(raw_text):
                cs, ce = cand["span"]
                if ev_s <= cs and ce <= ev_e:
                    claimed_formula_spans.add(cand["span"])
        if kind == "formula" and raw_latex and origin in (None, "body") and not _is_trivial_symbol_latex(raw_latex):
            matched_formula_cands: list[dict[str, Any]] = []
            raw_latex = restore_degraded_formula_latex_from_body(
                raw_latex,
                raw_text,
                evidence=evidence,
                claimed_spans=claimed_formula_spans,
                matched_cands_out=matched_formula_cands,
            )
            if matched_formula_cands:
                covers_all = all(
                    _evidence_fully_covers_span(evidence, cand["span"])
                    for cand in matched_formula_cands
                )
                if evidence is None or not covers_all:
                    rebuilt_ev = _build_clause_evidence_for_cands(raw_text, matched_formula_cands)
                    if rebuilt_ev is not None:
                        evidence = rebuilt_ev
            else:
                body_cands = extract_explicit_formula_candidates(raw_text)
                if body_cands:
                    ev_para_has_explicit = False
                    if isinstance(evidence, dict) and type(evidence.get("start")) is int and type(evidence.get("end")) is int:
                        ev_s, ev_e = evidence["start"], evidence["end"]
                        for ps, pe, _ in _iter_trimmed_paragraphs(raw_text):
                            if max(ev_s, ps) < min(ev_e, pe):
                                ev_para_has_explicit = any(
                                    ps <= cand["span"][0] and cand["span"][1] <= pe
                                    for cand in body_cands
                                )
                                break
                    covers_explicit_in_ev = isinstance(evidence, dict) and any(
                        _evidence_fully_covers_span(evidence, cand["span"])
                        for cand in body_cands
                    )
                    if (
                        evidence is None
                        or (ev_para_has_explicit and not covers_explicit_in_ev)
                        or _is_zeroed_formula_hallucination(raw_latex, body_cands, evidence)
                    ):
                        return None
        if kind == "formula" and not raw_latex:
            kind = "fact"
        allow_paraphrased_decision_recovery = (
            kind in ("option", "conclusion")
            and not (isinstance(raw_evidence, dict) and raw_evidence.get("source_type") == "inbox_doc")
            and isinstance(raw_quote_candidate, str)
            and is_body_label_grounded_in_text(raw_quote_candidate, raw_text)
        )
        is_non_inbox_body_polarity = (
            kind in ("pro", "con")
            and origin in (None, "body")
            and not (isinstance(raw_evidence, dict) and raw_evidence.get("source_type") == "inbox_doc")
            and isinstance(raw_quote_candidate, str)
            and bool(raw_quote_candidate.strip())
        )
        if (
            origin in (None, "body")
            and kind != "ghost_question"
            and raw_tag
            and _matches_ungrounded_blended_example(raw_tag, raw_text)
        ):
            raw_tag = "核心公式" if kind == "formula" else "核心要点"
        if origin in (None, "body") and is_hallucinated_prompt_example_node(
            {"kind": kind, "origin": origin, "label": label, "evidence": evidence},
            raw_text,
        ):
            if evidence is None:
                return None
            label = sanitize_hallucinated_prompt_example_label(
                label,
                raw_text,
                str(evidence.get("quote") or ""),
            )
            if rewritten_example_ids is not None:
                rewritten_example_ids.add(node_id)
        elif (
            evidence is None
            and (raw_evidence_is_empty or allow_paraphrased_decision_recovery or had_symbol_only_evidence)
            and origin in (None, "body")
            and kind != "source"
        ):
            evidence = recover_body_evidence_from_label(
                label,
                raw_text,
                prefer_range=prefer_evidence_range,
            )
        elif evidence is None and is_non_inbox_body_polarity:
            evidence = recover_elided_polarity_evidence(
                label,
                raw_quote_candidate,
                raw_text,
                default_hint_start=default_hint_start,
                prefer_range=prefer_evidence_range,
            )
        if orig_kind == "formula" and not raw_latex and evidence is None and not raw_note:
            return None
        if evidence and evidence.get("source_type") == "inbox_doc" and origin in (None, "ai_diverged"):
            origin = "reference"
        label = _guard_distorted_polarity_label_node(
            kind=kind,
            label=label,
            evidence=evidence,
            origin=origin,
        )
        kind, label, raw_tag, raw_icon = _guard_inverted_risk_pro_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
        )
        kind, label, raw_tag, raw_icon = _guard_downgraded_conclusion_option_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
        )
        kind, label, raw_tag, raw_icon = _guard_daily_note_issue_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
        )
        kind, label, raw_tag, raw_icon = _guard_downgraded_option_issue_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            parent_id=parent_id,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
        )
        kind, label, raw_tag, raw_icon = _guard_downgraded_pro_con_fact_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
        )
        kind, label, raw_tag, raw_icon = _guard_downgraded_question_fact_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            parent_id=parent_id,
            evidence=evidence,
            origin=origin,
        )
        guarded_tradeoff = _guard_ungrounded_tradeoff_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
            had_symbol_only_evidence=had_symbol_only_evidence,
        )
        if guarded_tradeoff is None:
            return None
        kind, label, raw_tag, raw_icon = guarded_tradeoff
        raw_tag, raw_icon, evidence = _guard_rejected_option_node(
            kind=kind,
            tag=raw_tag,
            icon=raw_icon,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
        )
        kind, label, raw_tag, raw_icon, raw_ai_review = _guard_ungrounded_constraint_conclusion_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            ai_review=raw_ai_review,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
        )
        kind, label, raw_tag, raw_icon, raw_ai_review = _guard_objective_incident_conclusion_node(
            kind=kind,
            label=label,
            tag=raw_tag,
            icon=raw_icon,
            ai_review=raw_ai_review,
            evidence=evidence,
            origin=origin,
            raw_text=raw_text,
        )
        result = {
            "op": "upsert_node",
            "id": node_id,
            "kind": kind,
            "label": label,
            "parent_id": parent_id,
        }
        if raw_tag:
            result["tag"] = raw_tag
        if raw_icon:
            result["icon"] = raw_icon
        if evidence is not None:
            result["evidence"] = evidence
        if origin:
            result["origin"] = origin
        if stage:
            result["stage"] = stage
        if raw_note:
            result["note"] = raw_note
        if raw_ai_review:
            result["ai_review"] = raw_ai_review
        if raw_latex:
            result["latex"] = raw_latex
        if ref_doc_ids:
            result["ref_doc_ids"] = ref_doc_ids
        return result

    if op == "upsert_edge":
        src = _clean_text(payload.get("from"), max_len=64)
        dst = _clean_text(payload.get("to"), max_len=64)
        if not src or not dst or src == dst:
            return None
        edge_id = _clean_text(payload.get("id"), max_len=80) or f"e_{src}_{dst}"
        relation = _clean_text(payload.get("relation"), max_len=40)
        raw_edge_kind = payload.get("edge_kind")
        edge_result: dict[str, Any] = {
            "op": "upsert_edge",
            "id": edge_id,
            "from": src,
            "to": dst,
            "relation": relation,
        }
        if isinstance(raw_edge_kind, str) and raw_edge_kind in VALID_EDGE_KINDS:
            edge_result["edge_kind"] = raw_edge_kind
        return edge_result

    if op == "remove_node":
        node_id = _clean_text(payload.get("id"), max_len=64)
        if not node_id:
            return None
        existing_ghost_ids.discard(node_id)
        return {"op": "remove_node", "id": node_id}

    return None


def _find_top_level_ops_array_start(buf: str) -> int:
    """在流式 JSON 缓冲区中扫描顶层 ``"ops":[`` 的起始位置（兼容前置 intent/active_topic/is_new_topic 或旧 core_topic 锚点）。

    返回值：
    - ``>= 0``：已命中顶层 ``"ops":[``，返回 ``[`` 之后的字符下标；
    - ``-1``：首字符不是 ``{``（如 Markdown 围栏），明确切入 NDJSON；
    - ``-2``：命中顶层 ``"op":`` 键（单条 op JSON 行），明确切入 NDJSON；
    - ``-3``：尚在接收前置字段（如 ``{"intent":...,"active_topic":...,"is_new_topic":...``），继续缓冲。
    """
    n = len(buf)
    i = 0
    while i < n and buf[i].isspace():
        i += 1
    if i >= n:
        return -3
    # 兼容外部云端 API 忽略禁用围栏指令、在 JSON 外包裹 ```json ... ``` 的场景
    if buf[i] == "`":
        if buf[i : i + 3] == "```":
            nl = buf.find("\n", i + 3)
            if nl < 0:
                return -3
            i = nl + 1
            while i < n and buf[i].isspace():
                i += 1
            if i >= n:
                return -3
        elif n - i < 3 and "```".startswith(buf[i:]):
            return -3
    if buf[i] != "{":
        return -1

    depth = 0
    in_string = False
    escape = False
    str_start = -1
    while i < n:
        ch = buf[i]
        if in_string:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_string = False
                if depth == 1 and str_start >= 0:
                    key_text = buf[str_start + 1 : i]
                    j = i + 1
                    while j < n and buf[j].isspace():
                        j += 1
                    if j < n and buf[j] == ":":
                        if key_text == "op":
                            return -2
                        if key_text == "ops":
                            k = j + 1
                            while k < n and buf[k].isspace():
                                k += 1
                            if k < n and buf[k] == "[":
                                return k + 1
                            if k >= n:
                                return -3
                str_start = -1
        else:
            if ch == '"':
                in_string = True
                str_start = i
            elif ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return -1
        i += 1
    return -3


def _extract_header_active_topic(prefix_text: str) -> str | None:
    """从 XGrammar 结构化输出 ``"ops":[`` 之前的头部文本中安全提取 ``active_topic`` 字符串。"""
    if not prefix_text:
        return None
    brace_idx = prefix_text.find("{")
    if brace_idx < 0:
        return None
    body = prefix_text[brace_idx:]
    try:
        parsed = json.loads(f"{body}]}}")
        if isinstance(parsed, dict):
            raw = parsed.get("active_topic")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    except (TypeError, ValueError):
        pass
    m = re.search(r'"active_topic"\s*:\s*("(?:\\.|[^"\\])*")', body)
    if m:
        try:
            decoded = json.loads(m.group(1))
            if isinstance(decoded, str) and decoded.strip():
                return decoded.strip()
        except (TypeError, ValueError):
            pass
    return None


class NdjsonGraphOpParser:
    """双模增量流式图谱操作解析器：
    1. SGLang XGrammar 结构化输出 ``{"intent":...,"active_topic":...,"is_new_topic":...,"ops":[{...}]}`` 或 ``{"ops":[...]}``：
       跳过前置短锚点后，每闭合一个 ops 数组元素立即产出，零整包等待；
    2. 传统逐行 NDJSON（兼容测试夹具与降级端点）；
    同时有状态剥离可能内联在 content 中的 ``<think>...</think>`` 推理块。
    """

    def __init__(
        self,
        raw_text: str,
        *,
        initial_ghost_ids: set[str] | None = None,
        reference_docs: dict[str, str] | None = None,
        default_origin: NodeOrigin | None = None,
        default_stage: NodeStage | None = None,
        default_hint_start: int | None = None,
        prefer_evidence_range: tuple[int, int] | None = None,
    ) -> None:
        self._raw_text = raw_text
        self._reference_docs = reference_docs
        self._default_origin = default_origin
        self._default_stage = default_stage
        self._default_hint_start = default_hint_start
        self._prefer_evidence_range = prefer_evidence_range
        self._buffer = ""
        self._in_think = False
        self._tag_carry = ""
        self._ghost_ids: set[str] = set(initial_ghost_ids or set())
        self._claimed_formula_spans: set[tuple[int, int]] = set()
        self.last_op_rewritten_flags: list[bool] = []
        self._mode: Literal["auto", "ops_array", "ndjson"] = "auto"
        self.active_topic: str | None = None
        # ops_array 模式下的增量对象扫描状态
        self._array_done = False
        self._obj_depth = 0
        self._in_string = False
        self._escape = False
        self._obj_chars: list[str] = []

    def _parse_op(self, raw_line: str) -> dict[str, Any] | None:
        rewritten_ids: set[str] = set()
        op = parse_and_validate_graph_op(
            raw_line,
            self._raw_text,
            existing_ghost_ids=self._ghost_ids,
            reference_docs=self._reference_docs,
            default_origin=self._default_origin,
            default_stage=self._default_stage,
            default_hint_start=self._default_hint_start,
            prefer_evidence_range=self._prefer_evidence_range,
            claimed_formula_spans=self._claimed_formula_spans,
            rewritten_example_ids=rewritten_ids,
        )
        if op is not None:
            self.last_op_rewritten_flags.append(str(op.get("id") or "") in rewritten_ids)
        return op

    @staticmethod
    def _trailing_tag_prefix_len(text: str, tag: str) -> int:
        max_k = min(len(text), len(tag) - 1)
        for k in range(max_k, 0, -1):
            if text.endswith(tag[:k]):
                return k
        return 0

    def _strip_think_segments(self, text: str) -> str:
        """有状态剥离可能内联在 content 中的 <think>...</think> 推理块（支持标签跨任意分片边界）。"""
        out: list[str] = []
        cursor = self._tag_carry + text
        self._tag_carry = ""
        while cursor:
            if self._in_think:
                end_idx = cursor.find("</think>")
                if end_idx < 0:
                    keep = self._trailing_tag_prefix_len(cursor, "</think>")
                    self._tag_carry = cursor[-keep:] if keep else ""
                    return "".join(out)
                cursor = cursor[end_idx + len("</think>") :]
                self._in_think = False
            else:
                start_idx = cursor.find("<think>")
                if start_idx < 0:
                    keep = self._trailing_tag_prefix_len(cursor, "<think>")
                    if keep:
                        out.append(cursor[:-keep])
                        self._tag_carry = cursor[-keep:]
                    else:
                        out.append(cursor)
                    break
                out.append(cursor[:start_idx])
                cursor = cursor[start_idx + len("<think>") :]
                self._in_think = True
        return "".join(out)

    def _consume_ops_array_text(self, text: str) -> list[dict[str, Any]]:
        """逐字符扫描 ops 数组，每遇到深度归零的完整 {...} 对象立即校验产出。"""
        ops: list[dict[str, Any]] = []
        if self._array_done or not text:
            return ops
        for ch in text:
            if self._array_done:
                break
            if self._obj_depth == 0:
                if ch == "{":
                    self._obj_depth = 1
                    self._in_string = False
                    self._escape = False
                    self._obj_chars = ["{"]
                elif ch == "]":
                    self._array_done = True
                continue

            self._obj_chars.append(ch)
            if self._in_string:
                if self._escape:
                    self._escape = False
                elif ch == "\\":
                    self._escape = True
                elif ch == '"':
                    self._in_string = False
            else:
                if ch == '"':
                    self._in_string = True
                elif ch == "{":
                    self._obj_depth += 1
                elif ch == "}":
                    self._obj_depth -= 1
                    if self._obj_depth == 0:
                        raw_obj = "".join(self._obj_chars)
                        self._obj_chars = []
                        op = self._parse_op(raw_obj)
                        if op is not None:
                            ops.append(op)
        return ops

    def _consume_ndjson_buffer(self) -> list[dict[str, Any]]:
        ops: list[dict[str, Any]] = []
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            op = self._parse_op(line)
            if op is not None:
                ops.append(op)
        return ops

    def _detect_mode_from_buffer(self) -> list[dict[str, Any]]:
        """识别流格式是 XGrammar ``{...,"ops":[...]}`` 还是逐行 NDJSON。"""
        probe = _find_top_level_ops_array_start(self._buffer)
        if probe >= 0:
            header_topic = _extract_header_active_topic(self._buffer[:probe])
            if header_topic:
                self.active_topic = header_topic
            self._mode = "ops_array"
            rest = self._buffer[probe:]
            self._buffer = ""
            return self._consume_ops_array_text(rest)
        if probe == -3 and len(self._buffer) < 1200:
            return []
        self._mode = "ndjson"
        return self._consume_ndjson_buffer()

    def feed(self, chunk: str) -> list[dict[str, Any]]:
        self.last_op_rewritten_flags = []
        if not chunk:
            return []
        cleaned = self._strip_think_segments(chunk)
        if not cleaned:
            return []
        if self._mode == "ops_array":
            return self._consume_ops_array_text(cleaned)
        self._buffer += cleaned
        if self._mode == "auto":
            return self._detect_mode_from_buffer()
        return self._consume_ndjson_buffer()

    def flush(self) -> list[dict[str, Any]]:
        self.last_op_rewritten_flags = []
        if self._in_think:
            self._tag_carry = ""
            self._buffer = ""
            return []
        ops_from_carry: list[dict[str, Any]] = []
        if self._tag_carry:
            carry = self._tag_carry
            self._tag_carry = ""
            if self._mode == "ops_array":
                ops_from_carry.extend(self._consume_ops_array_text(carry))
            else:
                self._buffer += carry
                if self._mode == "auto":
                    ops_from_carry.extend(self._detect_mode_from_buffer())
                else:
                    ops_from_carry.extend(self._consume_ndjson_buffer())
        if self._mode == "ops_array":
            self._obj_chars = []
            self._obj_depth = 0
            return ops_from_carry
        if not self._buffer.strip():
            self._buffer = ""
            return ops_from_carry
        tail = self._buffer
        self._buffer = ""
        if self._mode == "auto":
            if _find_top_level_ops_array_start(tail) >= 0:
                self._buffer = tail
                return ops_from_carry + self._detect_mode_from_buffer()
            try:
                parsed = json.loads(tail.strip())
                if isinstance(parsed, dict) and isinstance(parsed.get("ops"), list):
                    raw_topic = parsed.get("active_topic")
                    if isinstance(raw_topic, str) and raw_topic.strip():
                        self.active_topic = raw_topic.strip()
                    collected: list[dict[str, Any]] = list(ops_from_carry)
                    for item in parsed["ops"]:
                        if isinstance(item, dict):
                            op = self._parse_op(json.dumps(item, ensure_ascii=False))
                            if op is not None:
                                collected.append(op)
                    return collected
            except (TypeError, ValueError):
                pass
        op = self._parse_op(tail)
        return ops_from_carry + ([op] if op is not None else [])


def _is_finite_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


def _normalize_evidence_dict(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    start = raw.get("start")
    end = raw.get("end")
    quote = raw.get("quote")
    if (
        type(start) is not int
        or type(end) is not int
        or start < 0
        or end <= 0
        or not isinstance(quote, str)
        or not quote
    ):
        return None
    normalized: dict[str, Any] = {
        "start": start,
        "end": end,
        "quote": quote,
    }
    source_type = raw.get("source_type")
    if isinstance(source_type, str) and source_type in VALID_EVIDENCE_SOURCE_TYPES:
        normalized["source_type"] = source_type
    source_id = raw.get("source_id")
    if isinstance(source_id, str) and source_id:
        normalized["source_id"] = source_id[:MAX_EVIDENCE_ID_CHARS]
    chunk_id = raw.get("chunk_id")
    if isinstance(chunk_id, str) and chunk_id:
        normalized["chunk_id"] = chunk_id[:MAX_EVIDENCE_ID_CHARS]
    return normalized


def _normalize_node_dict(raw: dict[str, Any]) -> dict[str, Any] | None:
    raw_id = raw.get("id")
    if not isinstance(raw_id, str):
        raw_id = str(raw_id) if raw_id is not None else ""
    node_id = raw_id.strip()[:MAX_NODE_ID_CHARS]
    if not node_id:
        return None

    node = dict(raw)
    node["id"] = node_id

    raw_kind = node.get("kind")
    node["kind"] = raw_kind if isinstance(raw_kind, str) and raw_kind in VALID_CARD_KINDS else "fact"

    if "tag" in node:
        cleaned_tag = clean_card_tag(node.get("tag"))
        if cleaned_tag:
            node["tag"] = cleaned_tag
        else:
            node.pop("tag", None)

    if "icon" in node:
        cleaned_icon = clean_card_icon(node.get("icon"))
        if cleaned_icon:
            node["icon"] = cleaned_icon
        else:
            node.pop("icon", None)

    raw_label = node.get("label")
    if isinstance(raw_label, str) and raw_label.strip():
        node["label"] = raw_label[:MAX_LABEL_CHARS]
    else:
        node["label"] = "未命名节点"

    raw_parent = node.get("parent_id")
    if raw_parent is None:
        node["parent_id"] = None
    elif isinstance(raw_parent, str) and raw_parent.strip():
        clean_parent = raw_parent.strip()[:MAX_NODE_ID_CHARS]
        node["parent_id"] = None if clean_parent == node_id else clean_parent
    else:
        node["parent_id"] = None

    if "origin" in node and node["origin"] is not None:
        if not isinstance(node["origin"], str) or node["origin"] not in VALID_NODE_ORIGINS:
            node["origin"] = "reference" if node["kind"] == "source" else "body"

    if "stage" in node and node["stage"] is not None:
        if not isinstance(node["stage"], str) or node["stage"] not in VALID_NODE_STAGES:
            node["stage"] = "committed"

    if "dev_status" in node:
        raw_ds = node.get("dev_status")
        if isinstance(raw_ds, str) and raw_ds in VALID_DEV_STATUSES:
            node["dev_status"] = raw_ds
        else:
            node.pop("dev_status", None)

    if "note" in node and node["note"] is not None:
        note_str = node["note"] if isinstance(node["note"], str) else str(node["note"])
        node["note"] = note_str[:MAX_NOTE_CHARS]

    if "ai_review" in node and node["ai_review"] is not None:
        review_str = node["ai_review"] if isinstance(node["ai_review"], str) else str(node["ai_review"])
        cleaned_review = clean_ai_review_text(review_str, max_len=MAX_AI_REVIEW_CHARS)
        if cleaned_review:
            node["ai_review"] = cleaned_review
        else:
            node.pop("ai_review", None)

    if "latex" in node and node["latex"] is not None:
        latex_str = node["latex"] if isinstance(node["latex"], str) else str(node["latex"])
        node["latex"] = latex_str[:MAX_LATEX_CHARS]

    if "evidence" in node and node["evidence"] is not None:
        clean_ev = _normalize_evidence_dict(node["evidence"])
        if clean_ev is not None:
            node["evidence"] = clean_ev
        else:
            node.pop("evidence", None)

    if "insert_skeleton" in node and node["insert_skeleton"] is not None and not isinstance(node["insert_skeleton"], str):
        node.pop("insert_skeleton", None)

    for bool_key in ("pinned", "collapsed", "personal_eligible"):
        if bool_key in node and node[bool_key] is not None and not isinstance(node[bool_key], bool):
            node.pop(bool_key, None)

    for coord_key in ("x", "y"):
        if coord_key in node and node[coord_key] is not None:
            if not _is_finite_number(node[coord_key]):
                node.pop(coord_key, None)

    if "ref_doc_ids" in node and node["ref_doc_ids"] is not None:
        if isinstance(node["ref_doc_ids"], list):
            node["ref_doc_ids"] = [
                str(x).strip() for x in node["ref_doc_ids"] if isinstance(x, str) and x.strip()
            ]
        else:
            node.pop("ref_doc_ids", None)

    return node


def _normalize_edge_dict(raw: dict[str, Any]) -> dict[str, Any] | None:
    raw_from = raw.get("from")
    raw_to = raw.get("to")
    src = (raw_from if isinstance(raw_from, str) else str(raw_from or "")).strip()[:MAX_NODE_ID_CHARS]
    dst = (raw_to if isinstance(raw_to, str) else str(raw_to or "")).strip()[:MAX_NODE_ID_CHARS]
    if not src or not dst:
        return None
    edge = dict(raw)
    raw_id = edge.get("id")
    eid = (raw_id if isinstance(raw_id, str) else str(raw_id or "")).strip()[:MAX_EDGE_ID_CHARS]
    edge["id"] = eid or f"e_{src}_{dst}"[:MAX_EDGE_ID_CHARS]
    edge["from"] = src
    edge["to"] = dst
    raw_rel = edge.get("relation")
    if raw_rel is None:
        edge["relation"] = ""
    else:
        rel_str = raw_rel if isinstance(raw_rel, str) else str(raw_rel)
        edge["relation"] = rel_str[:MAX_EDGE_RELATION_CHARS]
    if "edge_kind" in edge and edge["edge_kind"] is not None:
        if not isinstance(edge["edge_kind"], str) or edge["edge_kind"] not in VALID_EDGE_KINDS:
            edge["edge_kind"] = "tree"
    return edge


def normalize_graph_state(graph: dict[str, Any] | None) -> dict[str, Any]:
    raw = graph if isinstance(graph, dict) else {}
    nodes: list[dict[str, Any]] = []
    for n in raw.get("nodes") or []:
        if isinstance(n, dict) and n.get("id"):
            clean_node = _normalize_node_dict(n)
            if clean_node is not None:
                nodes.append(clean_node)
    edges: list[dict[str, Any]] = []
    for e in raw.get("edges") or []:
        if isinstance(e, dict) and e.get("from") and e.get("to"):
            clean_edge = _normalize_edge_dict(e)
            if clean_edge is not None:
                edges.append(clean_edge)
    return {"nodes": nodes, "edges": edges}


def update_checkpoint_graph_in_place(
    db: Any,
    ckpt_id: str,
    graph: dict[str, Any],
) -> None:
    """原地更新已有活跃检查点的图谱坐标/折叠态（用于插件纯拖拽排版，避免产生冗余检查点膨胀）。"""
    normalized = normalize_graph_state(graph)
    encoded = json.dumps(normalized, ensure_ascii=False)
    with db._lock:
        db._conn.execute(
            "UPDATE thought_checkpoints SET graph_json = ? WHERE ckpt_id = ? AND status = 'active'",
            (encoded, ckpt_id),
        )
        db._conn.commit()
    _invalidate_checkpoint_digest_cache(db, ckpt_id=ckpt_id)


def apply_graph_ops_batch(
    graph: dict[str, Any],
    ops: list[dict[str, Any]] | tuple[dict[str, Any], ...],
) -> dict[str, Any]:
    """O(V + E + M) 批量图谱操作合并：仅在入口执行一次全图规范化，单步按 O(1) 哈希索引增量更新。"""
    state = normalize_graph_state(graph)
    if not ops:
        return state
    nodes: list[dict[str, Any]] = state["nodes"]
    edges: list[dict[str, Any]] = state["edges"]
    node_idx_by_id: dict[str, int] = {
        str(n["id"]): i for i, n in enumerate(nodes) if n.get("id")
    }
    tree_edge_pairs: set[tuple[str, str]] = {
        (str(e["from"]), str(e["to"]))
        for e in edges
        if e.get("from") and e.get("to") and e.get("edge_kind") != "reference_link"
    }

    for op in ops:
        if not isinstance(op, dict):
            continue
        raw_op = str(op.get("op") or "").strip()
        if raw_op in ("upsert_node", "add_node", "create_node", "update_node"):
            kind: str | None = "upsert_node"
        elif raw_op in ("upsert_edge", "add_edge", "create_edge", "update_edge"):
            kind = "upsert_edge"
        elif raw_op in ("remove_node", "delete_node"):
            kind = "remove_node"
        elif not raw_op:
            if op.get("from") and op.get("to"):
                kind = "upsert_edge"
            elif op.get("id") and any(
                k in op for k in ("label", "kind", "latex", "note", "dev_status", "tag")
            ):
                kind = "upsert_node"
            else:
                kind = None
        else:
            kind = raw_op
        if kind == "upsert_node":
            raw_node_id = op.get("id")
            node_id = (raw_node_id if isinstance(raw_node_id, str) else str(raw_node_id or "")).strip()[:MAX_NODE_ID_CHARS]
            if not node_id:
                continue
            idx = node_idx_by_id.get(node_id, -1)
            raw_kind = op.get("kind")
            resolved_kind = raw_kind if isinstance(raw_kind, str) and raw_kind in VALID_CARD_KINDS else "fact"
            raw_label = op.get("label")
            resolved_label = (
                raw_label[:MAX_LABEL_CHARS]
                if isinstance(raw_label, str) and raw_label.strip()
                else "未命名节点"
            )
            raw_parent = op.get("parent_id")
            resolved_parent = (
                raw_parent.strip()[:MAX_NODE_ID_CHARS]
                if isinstance(raw_parent, str) and raw_parent.strip()
                else None
            )
            if resolved_parent == node_id:
                resolved_parent = None
            next_node: dict[str, Any] = {
                "id": node_id,
                "kind": resolved_kind,
                "label": resolved_label,
                "parent_id": resolved_parent,
            }
            explicitly_cleared_tag = False
            if "tag" in op:
                cleaned_tag = clean_card_tag(op.get("tag"))
                if cleaned_tag:
                    next_node["tag"] = cleaned_tag
                else:
                    explicitly_cleared_tag = True
            explicitly_cleared_icon = False
            if "icon" in op:
                cleaned_icon = clean_card_icon(op.get("icon"))
                if cleaned_icon:
                    next_node["icon"] = cleaned_icon
                else:
                    explicitly_cleared_icon = True
            if "evidence" in op and op["evidence"] is not None:
                clean_ev = _normalize_evidence_dict(op["evidence"])
                if clean_ev is not None:
                    next_node["evidence"] = clean_ev
            if "insert_skeleton" in op and isinstance(op["insert_skeleton"], str) and op["insert_skeleton"]:
                next_node["insert_skeleton"] = op["insert_skeleton"]
            if "origin" in op and op["origin"] is not None:
                raw_origin = op["origin"]
                next_node["origin"] = (
                    raw_origin
                    if isinstance(raw_origin, str) and raw_origin in VALID_NODE_ORIGINS
                    else ("reference" if resolved_kind == "source" else "body")
                )
            if "stage" in op and op["stage"] is not None:
                raw_stage = op["stage"]
                next_node["stage"] = (
                    raw_stage
                    if isinstance(raw_stage, str) and raw_stage in VALID_NODE_STAGES
                    else "committed"
                )
            explicitly_cleared_dev_status = False
            if "dev_status" in op:
                raw_ds = op["dev_status"]
                if raw_ds is None or (isinstance(raw_ds, str) and not raw_ds.strip()):
                    explicitly_cleared_dev_status = True
                elif isinstance(raw_ds, str) and raw_ds in VALID_DEV_STATUSES:
                    next_node["dev_status"] = raw_ds
                else:
                    explicitly_cleared_dev_status = True
            explicitly_cleared_note = False
            if "note" in op:
                if op["note"] is None:
                    explicitly_cleared_note = True
                else:
                    note_val = op["note"] if isinstance(op["note"], str) else str(op["note"])
                    if note_val:
                        next_node["note"] = note_val[:MAX_NOTE_CHARS]
                    else:
                        explicitly_cleared_note = True
            if "ai_review" in op and op["ai_review"] is not None:
                review_val = op["ai_review"] if isinstance(op["ai_review"], str) else str(op["ai_review"])
                cleaned_review = clean_ai_review_text(review_val, max_len=MAX_AI_REVIEW_CHARS)
                if cleaned_review:
                    next_node["ai_review"] = cleaned_review
            explicitly_cleared_latex = False
            if "latex" in op:
                if op["latex"] is None:
                    explicitly_cleared_latex = True
                else:
                    latex_raw = op["latex"] if isinstance(op["latex"], str) else str(op["latex"])
                    cleaned_latex = clean_latex_expression(latex_raw, max_len=MAX_LATEX_CHARS)
                    if cleaned_latex:
                        next_node["latex"] = cleaned_latex
                    else:
                        explicitly_cleared_latex = True
            if "ref_doc_ids" in op and isinstance(op["ref_doc_ids"], list):
                next_node["ref_doc_ids"] = [
                    str(x).strip() for x in op["ref_doc_ids"] if isinstance(x, str) and x.strip()
                ]
            for bool_key in ("collapsed", "personal_eligible", "pinned"):
                if bool_key in op and isinstance(op[bool_key], bool):
                    next_node[bool_key] = op[bool_key]
            if "x" in op and _is_finite_number(op["x"]):
                next_node["x"] = float(op["x"])
            if "y" in op and _is_finite_number(op["y"]):
                next_node["y"] = float(op["y"])
            old_parent_id: Any = None
            if idx >= 0:
                prev = nodes[idx]
                old_parent_id = prev.get("parent_id")
                explicitly_unpinned = next_node.get("pinned") is False
                for keep_key in ("pinned", "x", "y", "collapsed", "origin", "stage", "dev_status", "ref_doc_ids", "note", "personal_eligible"):
                    if explicitly_unpinned and keep_key in ("x", "y"):
                        continue
                    if explicitly_cleared_note and keep_key == "note":
                        continue
                    if explicitly_cleared_dev_status and keep_key == "dev_status":
                        continue
                    if keep_key in prev and keep_key not in next_node:
                        next_node[keep_key] = prev[keep_key]
                if prev.get("kind") == next_node.get("kind"):
                    if not explicitly_cleared_tag and "tag" in prev and "tag" not in next_node:
                        next_node["tag"] = prev["tag"]
                    if not explicitly_cleared_icon and "icon" in prev and "icon" not in next_node:
                        next_node["icon"] = prev["icon"]
                    if not explicitly_cleared_latex and "latex" in prev and "latex" not in next_node:
                        next_node["latex"] = prev["latex"]
                if (
                    next_node.get("kind") == "conclusion"
                    and "ai_review" in prev
                    and "ai_review" not in next_node
                ):
                    next_node["ai_review"] = prev["ai_review"]
                if (
                    next_node.get("kind") == "formula"
                    and not explicitly_cleared_latex
                    and "latex" in prev
                    and "latex" not in next_node
                ):
                    next_node["latex"] = prev["latex"]
                if next_node.get("kind") == "formula" and not str(next_node.get("latex") or "").strip():
                    next_node["kind"] = "fact"
                nodes[idx] = next_node
            else:
                if next_node.get("kind") == "formula" and not str(next_node.get("latex") or "").strip():
                    next_node["kind"] = "fact"
                node_idx_by_id[node_id] = len(nodes)
                nodes.append(next_node)

            parent_id = next_node.get("parent_id")
            if idx >= 0 and old_parent_id != parent_id:
                kept_edges: list[dict[str, Any]] = []
                for e in edges:
                    if (
                        e.get("to") == node_id
                        and e.get("edge_kind") != "reference_link"
                        and e.get("from") != parent_id
                    ):
                        tree_edge_pairs.discard((str(e.get("from") or ""), node_id))
                        continue
                    kept_edges.append(e)
                edges = kept_edges
            elif idx < 0:
                # 新插入节点若此前已有悬空 tree 入边且与当前 parent_id 不同，同步清理
                if any(
                    e.get("to") == node_id
                    and e.get("edge_kind") != "reference_link"
                    and e.get("from") != parent_id
                    for e in edges
                ):
                    edges = [
                        e
                        for e in edges
                        if not (
                            e.get("to") == node_id
                            and e.get("edge_kind") != "reference_link"
                            and e.get("from") != parent_id
                        )
                    ]
                    tree_edge_pairs = {
                        (str(e["from"]), str(e["to"]))
                        for e in edges
                        if e.get("from") and e.get("to") and e.get("edge_kind") != "reference_link"
                    }
            if parent_id and (parent_id, node_id) not in tree_edge_pairs:
                edges.append(
                    {
                        "id": f"e_{parent_id}_{node_id}"[:MAX_EDGE_ID_CHARS],
                        "from": parent_id,
                        "to": node_id,
                        "relation": "",
                    }
                )
                tree_edge_pairs.add((parent_id, node_id))
        elif kind == "upsert_edge":
            src = str(op.get("from") or "").strip()[:MAX_NODE_ID_CHARS]
            dst = str(op.get("to") or "").strip()[:MAX_NODE_ID_CHARS]
            if not src or not dst or src == dst:
                continue
            edge_id = str(op.get("id") or f"e_{src}_{dst}").strip()[:MAX_EDGE_ID_CHARS] or f"e_{src}_{dst}"[:MAX_EDGE_ID_CHARS]
            is_ref_link = op.get("edge_kind") == "reference_link"
            flipped_from_reverse = False
            if not is_ref_link:
                dst_idx = node_idx_by_id.get(dst, -1)
                dst_node = nodes[dst_idx] if dst_idx >= 0 else None
                if dst_node is not None and dst_node.get("parent_id") != src:
                    src_idx = node_idx_by_id.get(src, -1)
                    src_node = nodes[src_idx] if src_idx >= 0 else None
                    if src_node is not None and src_node.get("parent_id") == dst:
                        src, dst = dst, src
                        edge_id = f"e_{src}_{dst}"[:MAX_EDGE_ID_CHARS]
                        flipped_from_reverse = True
                    else:
                        continue
            idx = next(
                (i for i, e in enumerate(edges) if e.get("id") == edge_id or (e.get("from") == src and e.get("to") == dst)),
                -1,
            )
            raw_rel = op.get("relation", "")
            relation = (raw_rel if isinstance(raw_rel, str) else str(raw_rel or ""))[:MAX_EDGE_RELATION_CHARS]
            if flipped_from_reverse and not relation and idx >= 0 and edges[idx].get("relation"):
                relation = str(edges[idx]["relation"])[:MAX_EDGE_RELATION_CHARS]
            next_edge: dict[str, Any] = {"id": edge_id, "from": src, "to": dst, "relation": relation}
            if op.get("edge_kind") in VALID_EDGE_KINDS:
                next_edge["edge_kind"] = op["edge_kind"]
            if idx >= 0:
                if "edge_kind" not in next_edge and edges[idx].get("edge_kind"):
                    next_edge["edge_kind"] = edges[idx]["edge_kind"]
                edges[idx] = next_edge
            else:
                edges.append(next_edge)
            if next_edge.get("edge_kind") != "reference_link":
                tree_edge_pairs.add((src, dst))
        elif kind == "remove_node":
            node_id = op.get("id")
            if not isinstance(node_id, str) or not node_id:
                continue
            cascade = bool(op.get("cascade"))
            by_id = {str(n["id"]): n for n in nodes if n.get("id")}
            removed_ids: set[str] = {node_id}
            changed = True
            while changed:
                changed = False
                for n in nodes:
                    nid = str(n.get("id") or "")
                    if not nid or nid in removed_ids:
                        continue
                    should_cascade = (
                        cascade
                        or n.get("kind") == "ghost_question"
                        or n.get("stage") == "candidate"
                    )
                    if should_cascade and n.get("parent_id") in removed_ids:
                        removed_ids.add(nid)
                        changed = True

            def _surviving_ancestor(pid: Any) -> str | None:
                cursor = pid if isinstance(pid, str) and pid else None
                seen: set[str] = set()
                while cursor and cursor not in seen:
                    seen.add(cursor)
                    if cursor not in removed_ids and cursor in by_id:
                        return cursor
                    parent_node = by_id.get(cursor)
                    cursor = parent_node.get("parent_id") if parent_node else None
                return None

            next_nodes: list[dict[str, Any]] = []
            reparented: list[tuple[str, str]] = []
            for n in nodes:
                nid = str(n.get("id") or "")
                if nid in removed_ids:
                    continue
                updated_node = dict(n)
                if updated_node.get("parent_id") in removed_ids:
                    promoted = _surviving_ancestor(updated_node.get("parent_id"))
                    updated_node["parent_id"] = promoted
                    if promoted:
                        reparented.append((promoted, nid))
                next_nodes.append(updated_node)

            next_edges = [
                e
                for e in edges
                if e.get("from") not in removed_ids and e.get("to") not in removed_ids
            ]
            for anc_id, child_id in reparented:
                if not any(e.get("from") == anc_id and e.get("to") == child_id for e in next_edges):
                    next_edges.append({"id": f"e_{anc_id}_{child_id}", "from": anc_id, "to": child_id, "relation": ""})
            nodes = next_nodes
            edges = next_edges
            node_idx_by_id = {
                str(n["id"]): i for i, n in enumerate(nodes) if n.get("id")
            }
            tree_edge_pairs = {
                (str(e["from"]), str(e["to"]))
                for e in edges
                if e.get("from") and e.get("to") and e.get("edge_kind") != "reference_link"
            }

    return {"nodes": nodes, "edges": edges}


def apply_graph_op(graph: dict[str, Any], op: dict[str, Any]) -> dict[str, Any]:
    """将单条校验过的 Graph Op 合并到图谱快照，保留用户手动拖拽锚定坐标。"""
    return apply_graph_ops_batch(graph, (op,))


@dataclass(frozen=True)
class BodyDeletionAnalysis:
    """对比上轮与本轮正文，识别显著删减或原地替换，并提取被删片段与新增片段。"""

    is_significant: bool
    deleted_text: str
    added_text: str
    prev_non_ws_len: int
    curr_non_ws_len: int
    net_removed_chars: int
    removed_chars: int = 0
    is_replacement: bool = False


def _non_ws_len(text: str) -> int:
    if not text:
        return 0
    return sum(1 for ch in text if not ch.isspace())


def _normalize_for_quote_match(text: str) -> str:
    if not text:
        return ""
    return re.sub(r"[\s\W_]+", "", text.lower())


def is_non_body_origin_node(node: dict[str, Any]) -> bool:
    """判断节点是否属于非主正文来源（节点发散、手写笔记、文献源/派生或未采纳候选）。

    受 Spec v2 不变量 #1 保护，严禁被正文删减对账自动移除。
    """
    if node.get("kind") == "source":
        return True
    if node.get("stage") == "candidate":
        return True
    origin = node.get("origin")
    if isinstance(origin, str) and origin and origin != "body":
        return True
    ev = node.get("evidence")
    if isinstance(ev, dict) and ev.get("source_type") in ("inbox_doc", "node_note"):
        return True
    return False


def collect_protected_ancestor_ids(graph: dict[str, Any] | None) -> set[str]:
    """收集承接非文献源（non-source）受保护子节点的最小结构祖先集合。

    清空或删减对账时保留此类祖先占位以维持父子方案语境；遇到 ``kind == 'source'``
    独立文献源节点即停止上溯，避免把外部文献子树误绑死到已清空正文议题。
    """
    if not isinstance(graph, dict):
        return set()
    nodes = [n for n in (graph.get("nodes") or []) if isinstance(n, dict) and n.get("id")]
    if not nodes:
        return set()
    by_id = {str(n["id"]): n for n in nodes}
    ancestors: set[str] = set()
    for node in nodes:
        if not is_non_body_origin_node(node) or node.get("kind") == "source":
            continue
        cursor = node.get("parent_id")
        seen: set[str] = {str(node["id"])}
        while isinstance(cursor, str) and cursor and cursor not in seen:
            seen.add(cursor)
            parent = by_id.get(cursor)
            if parent is None or parent.get("kind") == "source":
                break
            ancestors.add(cursor)
            cursor = parent.get("parent_id")
    return ancestors


def has_live_body_cards(graph: dict[str, Any] | None) -> bool:
    """判断当前图谱中是否仍存在至少一张实线正文来源卡片（排除 ghost_question 与非正文来源）。"""
    if not isinstance(graph, dict):
        return False
    return any(
        isinstance(n, dict)
        and n.get("kind") != "ghost_question"
        and not is_non_body_origin_node(n)
        for n in (graph.get("nodes") or [])
    )


def needs_body_rebuild_from_live_text(raw_body: str, graph: dict[str, Any] | None) -> bool:
    """判断画布已无任何正文卡片但正文仍含实质有效内容（>=6 个非空白/非表情字符且非未答骨架），需重新出图。"""
    if has_live_body_cards(graph):
        return False
    compact_live = strip_emoji_and_whitespace(raw_body or "")
    if len(compact_live) < 6:
        return False
    if is_unanswered_skeleton_only_text(raw_body or "", graph):
        return False
    return True


def _is_body_quote_supported(
    raw_text: str,
    quote: str,
    *,
    precomputed_norm_text: str | None = None,
) -> bool:
    """判断带正文 evidence.quote 的卡片是否仍被当前正文明确支撑（与前端 prune.ts 对齐）。"""
    if not (raw_text or "").strip():
        return False
    if not quote:
        return True
    if quote in raw_text:
        return True
    # 纯 Emoji / 复合 ZWJ（U+200D）/ 符号引文不含字母或数字，优先按去空白精确匹配核验，避免纯 Emoji 正文或删减表情时误判。
    if not any(ch.isalnum() for ch in quote):
        quote_no_ws = re.sub(r"\s+", "", quote)
        if not quote_no_ws:
            return False
        return quote_no_ws in re.sub(r"\s+", "", raw_text)
    norm_text = (
        precomputed_norm_text
        if precomputed_norm_text is not None
        else _normalize_for_quote_match(raw_text)
    )
    norm_quote = _normalize_for_quote_match(quote)
    if not norm_text or not norm_quote:
        return False
    if norm_quote in norm_text:
        return True
    q_len = len(norm_quote)
    if q_len >= 6:
        core_len = min(8, max(5, (q_len + 1) // 2))
        for idx in range(0, q_len - core_len + 1):
            if norm_quote[idx : idx + core_len] in norm_text:
                return True
    return False


def _is_edge_emoji_decorator(ch: str) -> bool:
    if ch.isspace():
        return True
    cp = ord(ch)
    if cp in (0x200D, 0xFE0E, 0xFE0F, 0x20E3):
        return True
    if 0x1F1E6 <= cp <= 0x1F1FF or 0x1F3FB <= cp <= 0x1F3FF or 0xE0020 <= cp <= 0xE007F:
        return True
    return cp >= 0x2190 and unicodedata.category(ch) == "So"


_KEYCAP_EMOJI_RE = re.compile(r"[0-9#*]\uFE0F?\u20E3")


def strip_emoji_and_whitespace(text: str) -> str:
    """剥离空白与装饰性 Emoji（含 ZWJ 复合序列、旗帜、肤色修饰、变体选择符与键帽 Emoji），保留实际文字、数字与标点。"""
    if not text:
        return ""
    without_keycaps = _KEYCAP_EMOJI_RE.sub("", text)
    return "".join(ch for ch in without_keycaps if not _is_edge_emoji_decorator(ch))


def _strip_edge_emoji_decorators(quote: str) -> str:
    """剥离引文首尾的装饰性 Emoji / ZWJ / 变体选择符与空白（保留方括号、标点与文字），供前导表情被删时安全重锚。"""
    if not quote:
        return ""
    start = 0
    end = len(quote)
    while start < end and _is_edge_emoji_decorator(quote[start]):
        start += 1
    while end > start and _is_edge_emoji_decorator(quote[end - 1]):
        end -= 1
    if start == 0 and end == len(quote):
        return ""
    core = quote[start:end]
    if len(core) < 4 or not any(ch.isalnum() for ch in core):
        return ""
    return core


def realign_graph_evidence_offsets(
    graph: dict[str, Any],
    raw_text: str,
) -> dict[str, Any]:
    """维护正文证据切片恒等不变量：精确命中则保留，漂移则重锚（含跨空白/折行与首尾装饰 Emoji 剥离），彻底失配则清除过期 evidence。"""
    nodes = graph.get("nodes")
    if not raw_text or not isinstance(nodes, list) or not nodes:
        return graph
    raw_len = len(raw_text)
    changed = False
    next_nodes: list[dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, dict) or is_non_body_origin_node(node) or node.get("kind") == "ghost_question":
            next_nodes.append(node)
            continue
        ev = node.get("evidence")
        if not isinstance(ev, dict):
            next_nodes.append(node)
            continue
        if ev.get("source_type") in ("inbox_doc", "node_note"):
            next_nodes.append(node)
            continue
        quote = ev.get("quote")
        if not isinstance(quote, str) or not quote:
            changed = True
            next_nodes.append({k: v for k, v in node.items() if k != "evidence"})
            continue
        start = ev.get("start")
        end = ev.get("end")
        if (
            type(start) is int
            and type(end) is int
            and 0 <= start < end <= raw_len
            and raw_text[start:end] == quote
        ):
            next_nodes.append(node)
            continue
        hint = start if type(start) is int else None
        located = _find_exact_quote_span(raw_text, quote, hint_start=hint)
        if located is None:
            located = _find_ws_collapsed_quote_span(raw_text, quote, hint_start=hint)
        if located is None:
            core = _strip_edge_emoji_decorators(quote)
            if core:
                located = _find_exact_quote_span(raw_text, core, hint_start=hint)
                if located is None:
                    located = _find_ws_collapsed_quote_span(raw_text, core, hint_start=hint)
        if located is None:
            # 原文已被句中插入或改写破坏且无法精确重锚，清除过期 evidence 以守住 raw[start:end] == quote
            changed = True
            next_nodes.append({k: v for k, v in node.items() if k != "evidence"})
            continue
        changed = True
        updated_ev = {**ev, "start": located["start"], "end": located["end"], "quote": located["quote"]}
        next_nodes.append({**node, "evidence": updated_ev})
    if not changed:
        return graph
    return {"nodes": next_nodes, "edges": graph.get("edges") or []}


def collect_reconcile_candidate_nodes(
    graph: dict[str, Any],
    current_body: str,
    *,
    deleted_text: str = "",
) -> list[dict[str, Any]]:
    """筛出正文删改后仍需语义对账的 body 节点（排除非正文节点、盲点卡、仍被原文强支撑的带引用卡及未改动段无引用卡）。"""
    state = normalize_graph_state(graph)
    nodes_by_id = {str(n["id"]): n for n in state["nodes"] if n.get("id")}
    candidates: list[dict[str, Any]] = []
    cached_norm_body: str | None = None
    cached_norm_del: str | None = (
        _normalize_for_quote_match(deleted_text) if (deleted_text or "").strip() else None
    )

    def _has_intact_parent_evidence(node: dict[str, Any]) -> bool:
        pid = node.get("parent_id")
        seen: set[str] = set()
        while isinstance(pid, str) and pid and pid not in seen:
            seen.add(pid)
            parent = nodes_by_id.get(pid)
            if not parent:
                return False
            p_ev = parent.get("evidence")
            p_quote = str(p_ev.get("quote") or "").strip() if isinstance(p_ev, dict) else ""
            if p_quote and p_quote in current_body:
                return True
            pid = parent.get("parent_id")
        return False

    for node in state["nodes"]:
        if is_non_body_origin_node(node):
            continue
        if node.get("kind") == "ghost_question":
            continue
        ev = node.get("evidence")
        quote = str(ev.get("quote") or "").strip() if isinstance(ev, dict) else ""
        if quote:
            if quote in current_body:
                continue
            if cached_norm_body is None:
                cached_norm_body = _normalize_for_quote_match(current_body)
            if _is_body_quote_supported(
                current_body,
                quote,
                precomputed_norm_text=cached_norm_body,
            ):
                continue
        elif cached_norm_del is not None:
            norm_label = _normalize_for_quote_match(str(node.get("label") or ""))
            if norm_label:
                if cached_norm_body is None:
                    cached_norm_body = _normalize_for_quote_match(current_body)
                grams = [norm_label[i : i + 2] for i in range(max(1, len(norm_label) - 1))]
                raw_ratio = sum(1 for g in grams if g in cached_norm_body) / len(grams)
                del_ratio = sum(1 for g in grams if g in cached_norm_del) / len(grams)
                if (
                    (len(norm_label) >= 4 and norm_label in cached_norm_body and del_ratio < 0.25)
                    or (raw_ratio >= 0.70 and del_ratio < 0.25)
                    or (_has_intact_parent_evidence(node) and raw_ratio >= 0.50 and del_ratio < 0.20)
                ):
                    continue
        candidates.append(node)
    return candidates


def _graph_summary_has_nodes(graph_summary: str) -> bool:
    if not graph_summary:
        return False
    return '"nodes":[]' not in graph_summary and '"nodes": []' not in graph_summary


def analyze_body_deletion(previous_text: str, current_text: str) -> BodyDeletionAnalysis:
    """检测正文相对上轮是否存在显著删减或原地替换，并精确提取「本轮删减内容」与「本轮新增片段」。

    判定阈值（基于真实被删/被替换的非空白字符数 ``removed_chars``，同时覆盖「净缩短」与「删 A 写 B 等长/变长替换」）：
    - ``removed_chars >= 8``（覆盖长文档中删掉或整句替换单个论点）；或
    - ``removed_chars >= 4`` 且 ``removed_chars / prev_non_ws_len >= 0.15``（覆盖短随笔删改关键半句）；
    同时确保仅修改 1-3 个错字或纯排版空格不会误触发删减对账。
    """
    prev = previous_text or ""
    curr = current_text or ""
    if not prev or prev == curr:
        curr_len = _non_ws_len(curr) if not prev else _non_ws_len(prev)
        return BodyDeletionAnalysis(
            is_significant=False,
            deleted_text="",
            added_text=curr.strip() if (not prev and curr.strip()) else "",
            prev_non_ws_len=0 if not prev else curr_len,
            curr_non_ws_len=curr_len,
            net_removed_chars=0,
            removed_chars=0,
            is_replacement=False,
        )
    prev_len = _non_ws_len(prev)
    curr_len = _non_ws_len(curr)
    net_removed = max(0, prev_len - curr_len)

    # 先线性剥离公共前后缀，单处删除/插入零 SequenceMatcher 开销
    start = 0
    limit = min(len(prev), len(curr))
    while start < limit and prev[start] == curr[start]:
        start += 1
    end_prev = len(prev)
    end_curr = len(curr)
    while end_prev > start and end_curr > start and prev[end_prev - 1] == curr[end_curr - 1]:
        end_prev -= 1
        end_curr -= 1

    prev_mid = prev[start:end_prev]
    curr_mid = curr[start:end_curr]
    deleted_chunks: list[str] = []
    added_chunks: list[str] = []

    if prev_mid and not curr_mid:
        seg = prev_mid.strip()
        if seg:
            deleted_chunks.append(seg)
    elif curr_mid and not prev_mid:
        seg = curr_mid.strip()
        if seg:
            added_chunks.append(seg)
    elif prev_mid and curr_mid:
        if len(prev_mid) <= 4000 and len(curr_mid) <= 4000:
            matcher = difflib.SequenceMatcher(None, prev_mid, curr_mid, autojunk=False)
            if matcher.ratio() < 0.45 and _non_ws_len(prev_mid) >= 4:
                # 整句/整段大幅原地改写：避免因单个汉字偶然碰撞（如「用」「端」）把旧句与新句切碎
                old_whole = prev_mid.strip()
                new_whole = curr_mid.strip()
                if old_whole:
                    deleted_chunks.append(old_whole)
                if new_whole:
                    added_chunks.append(new_whole)
            else:
                for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                    if tag == "delete":
                        seg = prev_mid[i1:i2].strip()
                        if seg:
                            deleted_chunks.append(seg)
                    elif tag == "insert":
                        seg = curr_mid[j1:j2].strip()
                        if seg:
                            added_chunks.append(seg)
                    elif tag == "replace":
                        old_seg = prev_mid[i1:i2].strip()
                        new_seg = curr_mid[j1:j2].strip()
                        if old_seg and (_non_ws_len(old_seg) > _non_ws_len(new_seg) or _non_ws_len(old_seg) >= 4):
                            deleted_chunks.append(old_seg)
                        if new_seg:
                            added_chunks.append(new_seg)
        else:
            prev_lines = prev_mid.splitlines()
            curr_lines = curr_mid.splitlines()
            matcher = difflib.SequenceMatcher(None, prev_lines, curr_lines, autojunk=False)
            for tag, i1, i2, j1, j2 in matcher.get_opcodes():
                if tag in ("delete", "replace"):
                    seg = "\n".join(prev_lines[i1:i2]).strip()
                    if seg:
                        deleted_chunks.append(seg)
                if tag in ("insert", "replace"):
                    seg = "\n".join(curr_lines[j1:j2]).strip()
                    if seg:
                        added_chunks.append(seg)

    deleted_text = "\n".join(deleted_chunks)[:1200]
    added_text = "\n".join(added_chunks)[:1200]
    removed_chars = _non_ws_len("".join(deleted_chunks))
    added_chars = _non_ws_len("".join(added_chunks))
    is_significant = (
        prev_len > 0
        and removed_chars > 0
        and bool(deleted_text.strip())
        and (
            removed_chars >= 8
            or (removed_chars >= 4 and (removed_chars / prev_len) >= 0.15)
        )
    )
    return BodyDeletionAnalysis(
        is_significant=is_significant,
        deleted_text=deleted_text,
        added_text=added_text,
        prev_non_ws_len=prev_len,
        curr_non_ws_len=curr_len,
        net_removed_chars=net_removed,
        removed_chars=removed_chars,
        is_replacement=is_significant and added_chars > 0,
    )


_SENTENCE_END_CHARS: frozenset[str] = frozenset("。！？!?；;\n")
_CLAUSE_BOUNDARY_RE = re.compile(r"[，,、。！？!?；;\n]+")
_SENTENCE_BOUNDARY_RE = re.compile(r"[。！？!?；;\n]+")
_OPEN_TRAIL_PHRASES: tuple[str, ...] = (
    "包括", "如何", "怎么", "怎样", "借助", "通过", "利用", "使用", "采用",
    "关于", "对于", "针对", "围绕", "基于", "以及", "并且", "或者", "还是",
    "如果", "假如", "要是", "虽然", "尽管", "因为", "由于", "所以", "因此",
    "但是", "然而", "不过", "比如", "例如", "像是", "是否", "能否",
    "准备", "打算", "正在", "需要", "想要", "希望", "以便", "为了", "从而", "进而", "导致", "使得",
    "来自", "成为", "直至", "乃至", "甚至",
)
_OPEN_TRAIL_SINGLE_CHARS: frozenset[str] = frozenset("把将与和及对向从在被让由或且的地得")
_OPEN_TRAIL_VERB_COMP_RE = re.compile(
    r"(?:"
    r"(?:迁移|切换|转移|回退|回滚|降级|升级|扩展|缩放|路由|映射|写入|同步|推送|发布|部署|加载|"
    r"绑定|挂载|关联|整合|合并|接入|收敛|下沉|提取|抽离|持久化|落盘|转换|转化|调整|变更|替换|"
    r"归属|分配|划分|定位|锚定|拉|推|引|加|并|合|拆|分|调|配|升|降|搬|挪|"
    r"切|迁|移|转|改|换|放|连|接|导|存|写|传|退|回|落|沉)[到至]"
    r"|"
    r"(?:改|换|变|转|设|定|视|列|选|升级|降级|替换|切换|重构|拆分|合并|定义|配置|修改|调整|"
    r"设置|指定|归类|划分|转换|转化|抽象|封装|演变|演进|退化|优化|重写|改写|简化)[为成]"
    r"|"
    r"(?<![有无所])作为"
    r"|"
    r"(?:发|传|交|留|转|还|分|配|提供|分配|推送|发送|返回|暴露|委托|授权|下发|同步|转发|透传|移交)给"
    r"|"
    r"(?:用|属|源|位|处|关|对|基|限|归|倾向|等同|相当|优|劣|大|小|等|高|低|来自|借助|依赖|受限|归因|立足|着眼|致力)于"
    r")$"
)
_COMPLETE_TRAILING_WORDS_ON_SINGLE_CHAR: tuple[str, ...] = (
    "落地", "本地", "场地", "基地", "目的地", "实地", "原地", "土地", "当地", "各地", "异地", "余地",
    "目的", "标的", "存在", "饱和", "总和", "理由", "自由", "方向", "倾向", "导向", "走向",
    "反对", "应对", "核对", "比对", "校对", "配对", "参与", "普及", "心得", "所得",
)
_OPEN_BRACKETS: frozenset[str] = frozenset("（([【「『《“\"")
_LEAD_IN_PREFIX_RE = re.compile(
    r"^(?:包括|还有|另外|以及|或者|并且|而且|但是|然而|不过|如果|虽然|因为|所以|关于|对于|比如|例如|如何|怎么|怎样|借助|通过|利用|使用|采用|是否|能否)+\s*"
)
_FRAMING_CLAUSE_PREFIX_RE = re.compile(
    r"^(?:此外|另外|同时|而且|并且|不过|但是|然而|虽然|尽管|即使|哪怕|如果|假如|要是|倘若|只要|只有|除非|"
    r"因为|由于|既然|为了|以便|关于|对于|至于|针对|围绕|基于|按照|根据|依据|随着|除了|鉴于|考虑到|结合|相比|对比|面向|从|在|当|据|按|就|论)"
)
_FRAMING_CLAUSE_SUFFIX_RE = re.compile(
    r"(?:环境下|情况下|条件下|背景下|前提下|场景下|模式下|架构下|方案下|角度下|基础上|"
    r"过程中|过程里|期间|之时|的时候|来说|来看|而言|来讲|方面|的话|之下|之中|之上|之内|之后|之前|里|中|下|上|时|后|前)$"
)


def extract_active_clause(text: str) -> str:
    """提取正文末尾最后一个分句（最后一个中英文逗号/句末标点之后的片段）。"""
    stripped = (text or "").rstrip()
    if not stripped:
        return ""
    if stripped[-1] in _SENTENCE_END_CHARS or stripped[-1] in (",", "，", "、"):
        return ""
    parts = _CLAUSE_BOUNDARY_RE.split(stripped)
    return parts[-1].strip() if parts else stripped


def extract_active_sentence(text: str, *, max_len: int = 320) -> str:
    """提取正文末尾当前正在书写的完整句（最后一个句末标点或换行之后的整句）。"""
    stripped = (text or "").rstrip()
    if not stripped:
        return ""
    # 末尾刚好以句末标点结束时，回退取刚写完的那一整句
    trimmed_end = stripped.rstrip("。！？!?；;\n ")
    if not trimmed_end:
        return ""
    parts = _SENTENCE_BOUNDARY_RE.split(trimmed_end)
    last_sentence = parts[-1].strip() if parts else trimmed_end
    return last_sentence[-max_len:]


def is_incomplete_clause_text(fragment: str) -> bool:
    """判断单个分句片段是否属于动宾未闭合、仅含引导词或过短的悬空半句。"""
    clean = (fragment or "").strip()
    if not clean:
        return True
    non_ws = re.sub(r"\s+", "", clean)
    if len(non_ws) < 4:
        return True
    if non_ws[-1] in _OPEN_BRACKETS:
        return True
    if non_ws[-1] in _OPEN_TRAIL_SINGLE_CHARS and not non_ws.endswith(_COMPLETE_TRAILING_WORDS_ON_SINGLE_CHAR):
        return True
    if _OPEN_TRAIL_VERB_COMP_RE.search(non_ws):
        return True
    for phrase in _OPEN_TRAIL_PHRASES:
        if non_ws.endswith(phrase):
            return True
    remainder = _LEAD_IN_PREFIX_RE.sub("", non_ws)
    if len(remainder) < 3:
        return True
    return False


def _is_substantive_delta_prefix_clause(seg: str) -> bool:
    """判断未闭合句中逗号前的分句是否为独立实质陈述，而非引导/条件/介词框架短语。"""
    clean = (seg or "").strip()
    if not clean or is_incomplete_clause_text(clean):
        return False
    non_ws = re.sub(r"\s+", "", clean)
    if len(non_ws) < 12:
        return False
    if _FRAMING_CLAUSE_PREFIX_RE.match(non_ws) or _FRAMING_CLAUSE_SUFFIX_RE.search(non_ws):
        return False
    return True


def is_incomplete_stream_node_evidence(raw_text: str, evidence: Any) -> bool:
    """判断流式新增卡片的正文 evidence.quote 是否仅为悬空未闭合半句残片（如「包括如何借助」）。"""
    if not isinstance(evidence, dict):
        return False
    if evidence.get("source_type") in ("inbox_doc", "node_note"):
        return False
    quote = evidence.get("quote")
    if not isinstance(quote, str) or not quote.strip():
        return False
    clean_quote = quote.strip()
    if is_incomplete_clause_text(clean_quote):
        return True
    if not _SENTENCE_BOUNDARY_RE.search(clean_quote):
        tail_clause = extract_active_clause(clean_quote)
        if tail_clause and is_incomplete_clause_text(tail_clause):
            return True
        stripped_raw = (raw_text or "").rstrip()
        if stripped_raw and stripped_raw[-1] not in _SENTENCE_END_CHARS:
            trailing_active = extract_active_clause(stripped_raw)
            if trailing_active and is_incomplete_clause_text(trailing_active):
                ev_end = evidence.get("end")
                active_sentence = extract_active_sentence(stripped_raw)
                if (
                    type(ev_end) is int
                    and active_sentence
                    and ev_end >= len(stripped_raw) - len(active_sentence)
                    and not _is_substantive_delta_prefix_clause(clean_quote)
                ):
                    return True
    return False


def is_incomplete_trailing_clause(prev_body: str, body: str) -> bool:
    """判断本轮纯尾部追字是否仅新增了一个尚未闭合的悬空半句（如「包括如何借助」或「此外在弱网环境下，包括如何借助」）。

    仅当新增增量跨过句末标点且前面已有 >= 6 非空白字完整句，
    或在未跨句末标点时逗号前已有独立实质陈述分句（非短语/介词/条件引导框架）时才放行；
    否则若末尾活跃分句仍属未闭合半句，一律拦截本轮更新。
    """
    curr = (body or "").rstrip()
    if not curr:
        return False
    if curr[-1] in _SENTENCE_END_CHARS:
        return False
    prev = (prev_body or "").rstrip()
    if prev and not curr.startswith(prev):
        return False
    delta = compute_text_delta(prev_body, body).strip()
    if not delta:
        return False
    trailing_comma = curr[-1] in (",", "，", "、")
    active_clause = extract_active_clause(curr)
    if not trailing_comma and (not active_clause or not is_incomplete_clause_text(active_clause)):
        return False
    # 1) 若本轮新增文本跨过了至少一个句末标点（。！？!?；;\n）且前面已有 >= 6 字完整句，放行主模型处理前置完整句
    sentence_parts = [p.strip() for p in _SENTENCE_BOUNDARY_RE.split(delta)]
    if len(sentence_parts) > 1 and any(_non_ws_len(seg) >= 6 for seg in sentence_parts[:-1]):
        return False
    # 2) 未跨句末标点时，仅当已有足够多独立实质陈述分句（>= 2 个，排除单句前置逗号 + 悬空半句）才放行
    delta_parts = [p.strip() for p in _CLAUSE_BOUNDARY_RE.split(delta)]
    if len(delta_parts) > 2 and sum(1 for seg in delta_parts[:-1] if _is_substantive_delta_prefix_clause(seg)) >= 2:
        return False
    return True


def heal_incomplete_node_evidence_ops(raw_body: str, graph: dict[str, Any]) -> list[dict[str, Any]]:
    """当既有正文卡片仍引用未闭合悬空半句，或 formula 卡的引文截断/仅含导语排除公式本体时，原位补全其 evidence 区间。"""
    if not raw_body:
        return []
    ops: list[dict[str, Any]] = []
    for node in graph.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        node_id = str(node.get("id") or "").strip()
        if not node_id or node.get("kind") == "ghost_question" or is_non_body_origin_node(node):
            continue
        ev = node.get("evidence")
        if not isinstance(ev, dict):
            continue
        p_start = ev.get("start")
        p_end = ev.get("end")
        p_quote = ev.get("quote")
        if (
            type(p_start) is not int
            or type(p_end) is not int
            or not isinstance(p_quote, str)
            or not (0 <= p_start < p_end <= len(raw_body))
            or raw_body[p_start:p_end] != p_quote
        ):
            continue
        if node.get("kind") == "formula":
            node_lx = clean_latex_expression(str(node.get("latex") or ""))
            if node_lx and not _is_trivial_symbol_latex(node_lx):
                matched_cands: list[dict[str, Any]] = []
                restore_degraded_formula_latex_from_body(
                    node_lx,
                    raw_body,
                    evidence=ev,
                    matched_cands_out=matched_cands,
                )
                if matched_cands and not all(
                    _evidence_fully_covers_span(ev, cand["span"]) for cand in matched_cands
                ):
                    rebuilt_ev = _build_clause_evidence_for_cands(raw_body, matched_cands)
                    if rebuilt_ev is not None:
                        ops.append(_copy_node_upsert_op(node, evidence=rebuilt_ev))
                        continue
        if p_end >= len(raw_body) or _non_ws_len(p_quote) < 4 or not is_incomplete_clause_text(p_quote):
            continue
        sent_match = _SENTENCE_BOUNDARY_RE.search(raw_body, pos=p_end)
        if sent_match is None:
            continue
        raw_sent_end = sent_match.start()
        trimmed_quote = raw_body[p_start:raw_sent_end].rstrip()
        trimmed_end = p_start + len(trimmed_quote)
        if trimmed_end <= p_end or is_incomplete_clause_text(trimmed_quote):
            continue
        ops.append(
            _copy_node_upsert_op(
                node,
                evidence={
                    "start": p_start,
                    "end": trimmed_end,
                    "quote": trimmed_quote,
                },
            )
        )
    return ops


def should_auto_checkpoint(
    prev_snapshot: str,
    body: str,
    *,
    force_deletion_reconcile: bool,
    has_existing_checkpoints: bool,
) -> bool:
    """仅在句末闭合、换行换格闭合或足够大的稳定里程碑时自动落 Checkpoint，避免半句检查点切碎后续增量。"""
    if force_deletion_reconcile:
        return True
    raw_body = body or ""
    stripped = raw_body.rstrip()
    if not stripped:
        return False
    has_trailing_newline_boundary = raw_body.rstrip(" \t\r").endswith("\n")
    if stripped[-1] in _SENTENCE_END_CHARS:
        return True
    active_clause = extract_active_clause(stripped)
    if active_clause and is_incomplete_clause_text(active_clause):
        return False
    if is_incomplete_trailing_clause(prev_snapshot, stripped if has_trailing_newline_boundary else body):
        return False
    delta_len = _non_ws_len(compute_text_delta(prev_snapshot, body))
    if has_trailing_newline_boundary and delta_len >= 6:
        return True
    if not has_existing_checkpoints and _non_ws_len(stripped) >= 12:
        return True
    return delta_len >= 24


_DISJOINT_SENTENCE_SEP_RE = re.compile(r"[\n。！？!?；;]")
_CELL_SEPARATOR_RE = re.compile(r"\n[ \t\r]*\n")


def _split_cell_spans(raw_text: str) -> list[tuple[int, int]]:
    """按思考格空行分隔符（\\n\\n）将全文切分为 Unicode Code Point 区间列表。"""
    if not raw_text:
        return []
    spans: list[tuple[int, int]] = []
    cursor = 0
    for match in _CELL_SEPARATOR_RE.finditer(raw_text):
        spans.append((cursor, match.start()))
        cursor = match.end()
    spans.append((cursor, len(raw_text)))
    return spans


def _find_cell_span_covering(spans: list[tuple[int, int]], start: int, end: int) -> tuple[int, int] | None:
    best_span: tuple[int, int] | None = None
    best_overlap = 0
    for c_start, c_end in spans:
        if c_start <= start and end <= c_end:
            return (c_start, c_end)
        overlap = min(end, c_end) - max(start, c_start)
        if overlap > best_overlap:
            best_overlap = overlap
            best_span = (c_start, c_end)
    return best_span


class DisjointNodeCollisionGuard:
    """跨段落/跨思考格节点 ID 冲突防覆写守卫与新增节点编辑区间就近重锚。

    解决两类真实流式边界问题：
    1. 前序思考格原句完好未删（如首格随笔已建 ``n1``），后方思考格开启新话题时小模型复用 ``id="n1"``：
       自动分配全新不冲突节点 ID，并在本轮流内同步重写其子卡 ``parent_id`` 与连线端点，绝不覆盖首格卡片；
    2. 后方思考格输入与前序格逐字相同的句子并产出新卡片时，将新卡片 ``evidence`` 优先锚定至本轮编辑区间 ``edit_focus_range``，
       保证新卡归属新思考格、删格时零残留。
    """

    def __init__(
        self,
        raw_text: str,
        *,
        edit_focus_range: tuple[int, int] | None = None,
    ) -> None:
        self._raw_text = raw_text
        self._edit_focus_range = edit_focus_range
        self._collision_remap: dict[str, str] = {}
        self._allocated_ids: set[str] = set()
        self._remapped_children: set[str] = set()
        self._last_effective_id: dict[str, str] = {}
        self._seq = 0

    def _is_disjoint_from_focus(self, start: int, end: int) -> bool:
        focus = self._edit_focus_range
        if focus is None:
            return False
        f_start, f_end = focus
        if not (end <= f_start or start >= f_end):
            return False
        gap_lo = min(end, f_end)
        gap_hi = max(start, f_start)
        return bool(_CELL_SEPARATOR_RE.search(self._raw_text[gap_lo:gap_hi]))

    def _is_same_node_refinement_without_evidence(
        self,
        prev: dict[str, Any],
        op: dict[str, Any],
        prev_start: int,
        prev_end: int,
        prev_quote: str,
    ) -> bool:
        """判定缺失/无效 evidence 的同 ID 更新是否确为对原节点的标题微调或评价补齐（而非跨格覆写/缝合根）。"""
        prev_label = str(prev.get("label") or "")
        curr_label = str(op.get("label") or "")
        norm_prev = _normalize_for_quote_match(prev_label)
        norm_curr = _normalize_for_quote_match(curr_label)
        if not norm_prev or not norm_curr:
            return False
        if norm_prev == norm_curr or norm_curr in norm_prev:
            return True
        if norm_prev in norm_curr and len(norm_prev) * 2 >= len(norm_curr):
            return True
        if is_body_label_grounded_in_text(curr_label, prev_quote):
            return True
        if self._is_disjoint_from_focus(prev_start, prev_end):
            return False
        hits_l, cov_l, _ = _score_label_against_segment(curr_label, prev_label)
        return hits_l >= 2 and cov_l >= 0.40

    def _alloc_fresh_id(self, base_id: str, existing_ids: set[str]) -> str:
        clean_base = re.sub(r"_t\d+$", "", base_id or "n")[:48] or "n"
        while True:
            self._seq += 1
            cand = f"{clean_base}_t{self._seq}"[:MAX_NODE_ID_CHARS]
            if cand not in existing_ids and cand not in self._allocated_ids:
                self._allocated_ids.add(cand)
                return cand

    @staticmethod
    def _is_intact_body_evidence(raw_text: str, ev: Any) -> tuple[bool, int, int, str]:
        if not isinstance(ev, dict) or ev.get("source_type") in ("inbox_doc", "node_note"):
            return (False, 0, 0, "")
        start = ev.get("start")
        end = ev.get("end")
        quote = ev.get("quote")
        if (
            type(start) is int
            and type(end) is int
            and isinstance(quote, str)
            and bool(quote.strip())
            and 0 <= start < end <= len(raw_text)
            and raw_text[start:end] == quote
        ):
            return (True, start, end, quote)
        return (False, 0, 0, "")

    def _is_cross_cell_borrowed_evidence(
        self,
        reanchored: dict[str, Any],
        existing_nodes: list[dict[str, Any]],
    ) -> bool:
        """判定新建 body 节点的定位结果是否跨思考格借用了其他已同步格的原句。"""
        focus = self._edit_focus_range
        if focus is None:
            return False
        r_start = int(reanchored["start"])
        r_end = int(reanchored["end"])
        f_start, f_end = focus
        if not (r_end <= f_start or r_start >= f_end):
            return False
        gap_lo = min(r_end, f_end)
        gap_hi = max(r_start, f_start)
        if not _CELL_SEPARATOR_RE.search(self._raw_text[gap_lo:gap_hi]):
            return False
        cell_spans = _split_cell_spans(self._raw_text)
        target_span = _find_cell_span_covering(cell_spans, r_start, r_end)
        if target_span is None:
            return False
        t_start, t_end = target_span
        for node in existing_nodes:
            if node.get("kind") == "ghost_question" or is_non_body_origin_node(node):
                continue
            ok, n_start, n_end, _ = self._is_intact_body_evidence(self._raw_text, node.get("evidence"))
            if ok and min(n_end, t_end) > max(n_start, t_start):
                return True
        return False

    def process(self, op: dict[str, Any], working_graph: dict[str, Any]) -> dict[str, Any] | None:
        kind = op.get("op")
        nodes = working_graph.get("nodes") or []
        existing_by_id = {str(n.get("id")): n for n in nodes if n.get("id")}

        if kind == "upsert_edge":
            raw_src = str(op.get("from") or "")
            raw_dst = str(op.get("to") or "")
            dst = self._last_effective_id.get(raw_dst, self._collision_remap.get(raw_dst, raw_dst))
            dst_node = existing_by_id.get(raw_dst)
            preserve_orig_edge = (
                raw_src in self._collision_remap
                and dst == raw_dst
                and dst_node is not None
                and raw_dst not in self._allocated_ids
                and raw_dst not in self._remapped_children
                and dst_node.get("parent_id") == raw_src
            )
            src = raw_src if preserve_orig_edge else self._collision_remap.get(raw_src, raw_src)
            if not src or not dst or src == dst:
                return None
            if src != raw_src or dst != raw_dst:
                return {
                    **op,
                    "id": f"e_{src}_{dst}"[:MAX_EDGE_ID_CHARS],
                    "from": src,
                    "to": dst,
                }
            return op

        if kind != "upsert_node":
            return op

        out = dict(op)
        raw_node_id = str(out.get("id") or "")
        raw_parent = out.get("parent_id")

        if out.get("kind") == "ghost_question":
            if isinstance(raw_parent, str) and raw_parent in self._collision_remap:
                existing_self = existing_by_id.get(raw_node_id)
                keep_orig_parent = (
                    existing_self is not None
                    and raw_node_id not in self._collision_remap
                    and existing_self.get("parent_id") == raw_parent
                )
                if not keep_orig_parent:
                    out["parent_id"] = self._collision_remap[raw_parent]
            if out.get("parent_id") == raw_node_id:
                out["parent_id"] = None
            if out.get("parent_id") in self._allocated_ids and raw_node_id:
                self._remapped_children.add(raw_node_id)
            if raw_node_id:
                self._last_effective_id[raw_node_id] = raw_node_id
            return out

        node_id = raw_node_id
        if node_id in self._collision_remap:
            orig_prev = existing_by_id.get(node_id)
            orig_ok, o_start, o_end, o_quote = (
                self._is_intact_body_evidence(self._raw_text, orig_prev.get("evidence"))
                if isinstance(orig_prev, dict)
                else (False, 0, 0, "")
            )
            cur_ok, c_start, c_end, _ = self._is_intact_body_evidence(self._raw_text, out.get("evidence"))
            matches_orig = (
                orig_ok
                and (
                    (cur_ok and max(o_start, c_start) < min(o_end, c_end))
                    or (
                        not cur_ok
                        and isinstance(orig_prev, dict)
                        and self._is_same_node_refinement_without_evidence(orig_prev, out, o_start, o_end, o_quote)
                    )
                )
            )
            if not matches_orig:
                node_id = self._collision_remap[node_id]
                out["id"] = node_id

        ev = out.get("evidence")
        if (
            self._edit_focus_range is not None
            and isinstance(ev, dict)
            and ev.get("source_type") not in ("inbox_doc", "node_note")
        ):
            quote = ev.get("quote")
            if isinstance(quote, str) and quote.strip():
                if node_id not in existing_by_id:
                    reanchored = _locate_quote_slice(
                        self._raw_text,
                        quote,
                        hint_start=self._edit_focus_range[0],
                        prefer_range=self._edit_focus_range,
                    )
                    if reanchored is not None:
                        if self._is_cross_cell_borrowed_evidence(reanchored, nodes):
                            out.pop("evidence", None)
                            ev = None
                        else:
                            ev = {
                                **ev,
                                "start": reanchored["start"],
                                "end": reanchored["end"],
                                "quote": reanchored["quote"],
                            }
                            out["evidence"] = ev

        if node_id in existing_by_id:
            prev = existing_by_id[node_id]
            if prev.get("kind") != "ghost_question" and not is_non_body_origin_node(prev):
                prev_ok, p_start, p_end, p_quote = self._is_intact_body_evidence(
                    self._raw_text, prev.get("evidence")
                )
                curr_ok, n_start, n_end, n_quote = self._is_intact_body_evidence(self._raw_text, ev)
                if prev_ok and curr_ok:
                    norm_p = _normalize_for_quote_match(p_quote)
                    norm_n = _normalize_for_quote_match(n_quote)
                    if norm_p and norm_p == norm_n and (p_start != n_start or p_end != n_end):
                        out["evidence"] = dict(prev["evidence"])
                    elif (
                        (n_end <= p_start or n_start >= p_end)
                        and norm_p
                        and norm_n
                        and norm_p != norm_n
                        and norm_p not in norm_n
                        and norm_n not in norm_p
                    ):
                        gap_lo = min(p_end, n_end)
                        gap_hi = max(p_start, n_start)
                        if _DISJOINT_SENTENCE_SEP_RE.search(self._raw_text[gap_lo:gap_hi]):
                            fresh_id = self._alloc_fresh_id(raw_node_id or node_id, set(existing_by_id.keys()))
                            self._collision_remap[raw_node_id or node_id] = fresh_id
                            out["id"] = fresh_id
                elif prev_ok and not curr_ok:
                    if self._is_same_node_refinement_without_evidence(prev, out, p_start, p_end, p_quote):
                        out["evidence"] = dict(prev["evidence"])
                    else:
                        fresh_id = self._alloc_fresh_id(raw_node_id or node_id, set(existing_by_id.keys()))
                        self._collision_remap[raw_node_id or node_id] = fresh_id
                        out["id"] = fresh_id

        final_id = str(out.get("id") or "")
        is_remapped = final_id != raw_node_id or final_id in self._allocated_ids
        if isinstance(raw_parent, str) and raw_parent in self._collision_remap:
            existing_self = existing_by_id.get(raw_node_id)
            keep_orig_parent = (
                not is_remapped
                and existing_self is not None
                and existing_self.get("parent_id") == raw_parent
            )
            if not keep_orig_parent:
                out["parent_id"] = self._collision_remap[raw_parent]
        if out.get("parent_id") == final_id:
            out["parent_id"] = None
        if out.get("parent_id") in self._allocated_ids and final_id:
            self._remapped_children.add(final_id)
        if raw_node_id and final_id:
            self._last_effective_id[raw_node_id] = final_id

        return out


class ClauseContinuationCoalescer:
    """流式连续分句合并守卫：防止同一分句前后两截被模型拆成两张平行卡片。

    当模型对同一无标点分句内紧邻已有短残片卡片的新增后缀创建新节点 id 时，
    自动将其重写为复用前卡 id 的原位 upsert_node，并同步映射后续边与子节点的引用。
    """

    def __init__(self, raw_text: str, *, protected_node_ids: set[str] | None = None) -> None:
        self._raw_text = raw_text
        self._id_remap: dict[str, str] = {}
        self._noop_suppressed_ids: set[str] = set()
        self._protected_ids: set[str] = set(protected_node_ids or set())

    def _remap(self, node_id: str | None) -> str | None:
        if not node_id:
            return node_id
        seen: set[str] = set()
        cursor = node_id
        while cursor in self._id_remap and cursor not in seen:
            seen.add(cursor)
            cursor = self._id_remap[cursor]
        return cursor

    def _try_narrow_unpunctuated_split(
        self,
        p_start: int,
        p_end: int,
        start: int,
        end: int,
        leading_re: re.Pattern[str],
    ) -> dict[str, Any] | None:
        merged_span_check = self._raw_text[min(p_start, start) : max(p_end, end)]
        if _CLAUSE_BOUNDARY_RE.search(merged_span_check):
            return None
        if p_start == start < p_end < end:
            raw_tail = self._raw_text[p_end:end]
            lead_ws = len(raw_tail) - len(raw_tail.lstrip())
            tail = raw_tail.lstrip()
            tail_start = p_end + lead_ws
            if (
                leading_re.match(tail)
                and _non_ws_len(tail) >= 4
                and not is_incomplete_clause_text(tail)
            ):
                return {
                    "start": tail_start,
                    "end": end,
                    "quote": self._raw_text[tail_start:end],
                }
        elif start < p_start < end == p_end:
            raw_head = self._raw_text[start:p_start]
            trail_ws = len(raw_head) - len(raw_head.rstrip())
            head = raw_head.rstrip()
            head_end = p_start - trail_ws
            if (
                leading_re.match(self._raw_text[p_start:p_end].lstrip())
                and _non_ws_len(head) >= 4
                and not is_incomplete_clause_text(head)
            ):
                return {
                    "start": start,
                    "end": head_end,
                    "quote": self._raw_text[start:head_end],
                }
        return None

    @staticmethod
    def _are_coord_labels_independent(prev_label: str, out_label: str) -> bool:
        prev_norm = _normalize_topic_key(prev_label)
        out_norm = _normalize_topic_key(out_label)
        if not prev_norm or not out_norm:
            return False
        if prev_norm in out_norm or out_norm in prev_norm:
            return False
        prev_bigrams = _extract_topic_bigrams(prev_label)
        out_bigrams = _extract_topic_bigrams(out_label)
        if not prev_bigrams or not out_bigrams:
            return False
        overlap = len(prev_bigrams & out_bigrams)
        return overlap / min(len(prev_bigrams), len(out_bigrams)) < 0.5

    def _is_valid_pair_sep_at(self, sep_start: int, sep_end: int) -> bool:
        sep = self._raw_text[sep_start:sep_end].strip()
        if not sep:
            return False
        if len(sep) == 1 and sep in ("和", "与", "及", "或"):
            prev_ch = self._raw_text[sep_start - 1] if sep_start > 0 else ""
            next_ch = self._raw_text[sep_end] if sep_end < len(self._raw_text) else ""
            if prev_ch and (prev_ch + sep) in _PAIR_SEP_LEX_PREV_BAD:
                return False
            if next_ch and (sep + next_ch) in _PAIR_SEP_LEX_NEXT_BAD:
                return False
        return True

    def _try_narrow_pair_sep_split(
        self,
        p_start: int,
        p_end: int,
        start: int,
        end: int,
    ) -> dict[str, Any] | None:
        merged_span_check = self._raw_text[min(p_start, start) : max(p_end, end)]
        if _CLAUSE_BOUNDARY_RE.search(merged_span_check):
            return None
        if p_start == start < p_end < end:
            raw_tail = self._raw_text[p_end:end]
            match = _LEADING_PAIR_SEP_RE.match(raw_tail)
            if match:
                sep_s = p_end + len(match.group(0)) - len(match.group(0).lstrip())
                sep_e = p_end + len(match.group(0).rstrip())
                if not self._is_valid_pair_sep_at(sep_s, sep_e):
                    return None
                tail_start = p_end + match.end()
                tail = self._raw_text[tail_start:end]
                if _non_ws_len(tail) >= 2 and not is_incomplete_clause_text(tail):
                    return {"start": tail_start, "end": end, "quote": tail}
        elif start < p_start < end == p_end:
            raw_head = self._raw_text[start:p_start]
            match = _TRAILING_PAIR_SEP_RE.search(raw_head)
            if match:
                sep_s = start + match.start() + len(match.group(0)) - len(match.group(0).lstrip())
                sep_e = start + match.start() + len(match.group(0).rstrip())
                if not self._is_valid_pair_sep_at(sep_s, sep_e):
                    return None
                head_end = start + match.start()
                head = self._raw_text[start:head_end]
                if _non_ws_len(head) >= 2 and not is_incomplete_clause_text(head):
                    return {"start": start, "end": head_end, "quote": head}
        return None

    def _is_independent_coord_pair(
        self,
        *,
        prev_label: str,
        out_label: str,
        prev_quote: str,
        out_quote: str,
        p_start: int,
        p_end: int,
        start: int,
        end: int,
    ) -> bool:
        """判定两条同父节点是否为「和/与/及/或/还是/或者/、」分隔的独立并列候选或待决项。"""
        if not self._are_coord_labels_independent(prev_label, out_label):
            return False
        if is_incomplete_clause_text(prev_quote) or is_incomplete_clause_text(out_quote):
            return False
        if _non_ws_len(prev_quote) < 2 or _non_ws_len(out_quote) < 2:
            return False
        if _DANGLING_PAIR_SEP_SUFFIX_RE.search(prev_quote.strip()) or _DANGLING_PAIR_SEP_SUFFIX_RE.search(out_quote.strip()):
            return False
        if p_end <= start <= p_end + 4:
            gap = self._raw_text[p_end:start]
            if _PAIR_SEP_EXACT_RE.match(gap):
                gs = p_end + len(gap) - len(gap.lstrip())
                ge = p_end + len(gap.rstrip())
                return self._is_valid_pair_sep_at(gs, ge)
            lead_m = _LEADING_PAIR_SEP_RE.match(out_quote)
            if lead_m:
                ls = start + len(lead_m.group(0)) - len(lead_m.group(0).lstrip())
                le = start + len(lead_m.group(0).rstrip())
                return self._is_valid_pair_sep_at(ls, le) and _non_ws_len(out_quote[lead_m.end() :]) >= 2
        if end <= p_start <= end + 4:
            gap = self._raw_text[end:p_start]
            if _PAIR_SEP_EXACT_RE.match(gap):
                gs = end + len(gap) - len(gap.lstrip())
                ge = end + len(gap.rstrip())
                return self._is_valid_pair_sep_at(gs, ge)
            lead_m = _LEADING_PAIR_SEP_RE.match(prev_quote)
            if lead_m:
                ls = p_start + len(lead_m.group(0)) - len(lead_m.group(0).lstrip())
                le = p_start + len(lead_m.group(0).rstrip())
                return self._is_valid_pair_sep_at(ls, le) and _non_ws_len(prev_quote[lead_m.end() :]) >= 2
        if p_start <= start < end <= p_end or start <= p_start < p_end <= end:
            outer_s, outer_e = min(p_start, start), max(p_end, end)
            inner_s, inner_e = (start, end) if p_start <= start and end <= p_end else (p_start, p_end)
            after_seg = self._raw_text[inner_e:outer_e]
            after_m = _LEADING_PAIR_SEP_RE.match(after_seg)
            if after_m:
                as_ = inner_e + len(after_m.group(0)) - len(after_m.group(0).lstrip())
                ae_ = inner_e + len(after_m.group(0).rstrip())
                if self._is_valid_pair_sep_at(as_, ae_) and _non_ws_len(after_seg[after_m.end() :]) >= 2:
                    return True
            before_seg = self._raw_text[outer_s:inner_s]
            before_m = _TRAILING_PAIR_SEP_RE.search(before_seg)
            if before_m:
                bs_ = outer_s + before_m.start() + len(before_m.group(0)) - len(before_m.group(0).lstrip())
                be_ = outer_s + before_m.start() + len(before_m.group(0).rstrip())
                if self._is_valid_pair_sep_at(bs_, be_) and _non_ws_len(before_seg[: before_m.start()]) >= 2:
                    return True
        return False

    def _is_distinct_coord_pair_in_quote(
        self,
        quote: str,
        prev_label: str,
        out_label: str,
    ) -> bool:
        """判定两条共享同一整句引文的同父节点是否分别锚定了并列分隔符两侧的独立项目。"""
        if not self._are_coord_labels_independent(prev_label, out_label):
            return False
        for match in _PAIR_SEP_SPLIT_RE.finditer(quote):
            sep = match.group(0).strip()
            if len(sep) == 1 and sep in ("和", "与", "及", "或"):
                prev_ch = quote[match.start() - 1] if match.start() > 0 else ""
                next_ch = quote[match.end()] if match.end() < len(quote) else ""
                if prev_ch and (prev_ch + sep) in _PAIR_SEP_LEX_PREV_BAD:
                    continue
                if next_ch and (sep + next_ch) in _PAIR_SEP_LEX_NEXT_BAD:
                    continue
            left = quote[: match.start()].strip()
            right = quote[match.end() :].strip()
            if _non_ws_len(left) < 2 or _non_ws_len(right) < 2:
                continue
            prev_in_l = _has_label_quote_overlap(prev_label, left)
            prev_in_r = _has_label_quote_overlap(prev_label, right)
            out_in_l = _has_label_quote_overlap(out_label, left)
            out_in_r = _has_label_quote_overlap(out_label, right)
            if (prev_in_l and out_in_r and not (prev_in_r and out_in_l)) or (
                prev_in_r and out_in_l and not (prev_in_l and out_in_r)
            ):
                return True
        return False

    def _is_independent_coord_clause(
        self,
        *,
        prev_label: str,
        out_label: str,
        prev_quote: str,
        out_quote: str,
        p_start: int,
        p_end: int,
        start: int,
        end: int,
    ) -> bool:
        if not self._are_coord_labels_independent(prev_label, out_label):
            return False
        if end > p_end and not _DANGLING_COORD_CONJ_SUFFIX_RE.search(prev_quote.strip()):
            added_tail = self._raw_text[p_end:end].lstrip()
            match = _UNPUNCTUATED_COORD_CONJ_RE.search(added_tail)
            if match:
                after_conj = added_tail[match.end() :].strip()
                if _non_ws_len(after_conj) >= 4 and not is_incomplete_clause_text(after_conj):
                    return True
        if start < p_start and not _DANGLING_COORD_CONJ_SUFFIX_RE.search(out_quote.strip()):
            added_head = self._raw_text[start:p_start].rstrip()
            prev_lstrip = prev_quote.lstrip()
            if _UNPUNCTUATED_COORD_CONJ_RE.search(added_head) or (
                _LEADING_COORD_CONJ_PREFIX_RE.match(prev_lstrip)
                and _non_ws_len(added_head) >= 4
                and not is_incomplete_clause_text(added_head)
            ):
                return True
        return False

    def process(self, op: dict[str, Any], working_graph: dict[str, Any]) -> dict[str, Any] | None:
        kind = op.get("op")
        if kind == "upsert_edge":
            raw_src = str(op.get("from") or "")
            raw_dst = str(op.get("to") or "")
            src = self._remap(raw_src) or ""
            dst = self._remap(raw_dst) or ""
            if not src or not dst or src == dst:
                return None
            edge_id = str(op.get("id") or "")
            if src != raw_src or dst != raw_dst:
                rel = str(op.get("relation") or "")
                ek = op.get("edge_kind")
                existing_edge = next(
                    (
                        e
                        for e in (working_graph.get("edges") or [])
                        if e.get("from") == src
                        and e.get("to") == dst
                        and str(e.get("relation") or "") == rel
                        and (e.get("edge_kind") or None) == (ek or None)
                    ),
                    None,
                )
                if existing_edge is not None:
                    if raw_src in self._noop_suppressed_ids or raw_dst in self._noop_suppressed_ids:
                        return None
                    edge_id = str(existing_edge.get("id") or f"e_{src}_{dst}")
                else:
                    edge_id = f"e_{src}_{dst}"
            return {**op, "id": edge_id, "from": src, "to": dst}

        if kind == "remove_node":
            target = self._remap(str(op.get("id") or "")) or ""
            return {**op, "id": target} if target else None

        if kind != "upsert_node":
            return op

        out = dict(op)
        raw_parent = out.get("parent_id")
        if isinstance(raw_parent, str) and raw_parent:
            out["parent_id"] = self._remap(raw_parent)

        if out.get("kind") == "ghost_question":
            return out

        nodes = working_graph.get("nodes") or []
        node_id = str(out.get("id") or "")
        existing_ids = {str(n.get("id")) for n in nodes if n.get("id")}
        if node_id in existing_ids:
            return out

        ev = out.get("evidence")
        if not isinstance(ev, dict):
            return out
        start = ev.get("start")
        end = ev.get("end")
        if type(start) is not int or type(end) is not int or not (0 <= start < end <= len(self._raw_text)):
            return out

        # 统计已有节点的实线子节点数，优先合并无实线子树的短前缀/同分句续写节点
        solid_children_count: dict[str, int] = {}
        for n in nodes:
            pid = n.get("parent_id")
            if isinstance(pid, str) and pid and n.get("kind") != "ghost_question":
                solid_children_count[pid] = solid_children_count.get(pid, 0) + 1

        candidate: dict[str, Any] | None = None
        narrowed_evidence: dict[str, Any] | None = None
        out_parent = out.get("parent_id")
        out_kind = out.get("kind")
        out_norm_label = _normalize_topic_key(str(out.get("label") or ""))
        for prev in reversed(nodes):
            prev_id = str(prev.get("id") or "")
            prev_kind = prev.get("kind")
            if (
                not prev_id
                or prev_id in self._protected_ids
                or prev_kind == "ghost_question"
                or is_non_body_origin_node(prev)
            ):
                continue
            prev_ev = prev.get("evidence")
            if not isinstance(prev_ev, dict):
                continue
            p_start = prev_ev.get("start")
            p_end = prev_ev.get("end")
            p_quote = prev_ev.get("quote")
            if (
                type(p_start) is not int
                or type(p_end) is not int
                or not isinstance(p_quote, str)
                or not (0 <= p_start < p_end <= len(self._raw_text))
            ):
                continue

            same_parent = prev.get("parent_id") == out_parent
            formula_mismatch = (prev_kind == "formula") != (out_kind == "formula")
            polarity_conflict = (
                (prev_kind == "pro" and out_kind == "con")
                or (prev_kind == "con" and out_kind == "pro")
            )
            if polarity_conflict:
                # 极性冲突（pro vs con）严禁原位吞并；若后发卡把已落卡的前/后缀一并框进无标点转折句，仅做干净切片裁剪。
                if narrowed_evidence is None and same_parent:
                    narrowed_evidence = self._try_narrow_unpunctuated_split(
                        p_start, p_end, start, end, _LEADING_CONTRAST_PREFIX_RE
                    )
                continue

            # 1) 同父节点下引用完全相同原文区间的重复建卡（含带逗号整句重放）：原位归并复用旧卡 id
            #    例外：同极性并列项共享同一整句「A 和 B」引文且分别锚定两侧独立条目时，保留双卡不吞并。
            if (
                same_parent
                and start == p_start
                and end == p_end
                and not formula_mismatch
                and (
                    solid_children_count.get(prev_id, 0) == 0
                    or prev_kind == out_kind
                    or (bool(out_norm_label) and _normalize_topic_key(str(prev.get("label") or "")) == out_norm_label)
                )
            ):
                if (
                    prev_kind == out_kind
                    and prev_kind in ("option", "fact", "action", "pro", "con")
                    and self._is_distinct_coord_pair_in_quote(
                        p_quote,
                        str(prev.get("label") or ""),
                        str(out.get("label") or ""),
                    )
                ):
                    continue
                candidate = prev
                break

            if prev_kind == "issue" and solid_children_count.get(prev_id, 0) > 0:
                continue

            # 2) 同一无标点分句内的直接紧邻续写、前后重叠扩展或同父同分句重复子切片
            out_quote_str = str(ev.get("quote") or "")
            adjacent_continuation = p_end <= start <= p_end + 2
            overlapping_extension = (
                p_start <= start < p_end < end
                or start < p_start < end <= p_end
            )
            same_clause_contained = (
                same_parent
                and not formula_mismatch
                and max(p_start, start) < min(p_end, end)
            )
            if not (adjacent_continuation or overlapping_extension or same_clause_contained):
                continue

            merged_start = min(p_start, start)
            merged_end = max(p_end, end)
            merged_span = self._raw_text[merged_start:merged_end]
            if _CLAUSE_BOUNDARY_RE.search(merged_span):
                continue

            if end > p_end and not _DANGLING_CONTRAST_SUFFIX_RE.search(p_quote.strip()):
                if _UNPUNCTUATED_CONTRAST_RE.search(self._raw_text[p_end:end]):
                    continue
            if start < p_start and not _DANGLING_CONTRAST_SUFFIX_RE.search(out_quote_str.strip()):
                if _UNPUNCTUATED_CONTRAST_RE.search(self._raw_text[start:p_start]):
                    continue

            if (
                same_parent
                and prev_kind == out_kind
                and prev_kind in ("option", "fact", "action", "pro", "con")
                and self._is_independent_coord_pair(
                    prev_label=str(prev.get("label") or ""),
                    out_label=str(out.get("label") or ""),
                    prev_quote=p_quote,
                    out_quote=out_quote_str,
                    p_start=p_start,
                    p_end=p_end,
                    start=start,
                    end=end,
                )
            ):
                if narrowed_evidence is None:
                    narrowed_evidence = self._try_narrow_pair_sep_split(p_start, p_end, start, end)
                continue

            prev_is_short_fragment = _non_ws_len(p_quote) < 10 or is_incomplete_clause_text(p_quote)
            if not prev_is_short_fragment and self._is_independent_coord_clause(
                prev_label=str(prev.get("label") or ""),
                out_label=str(out.get("label") or ""),
                prev_quote=p_quote,
                out_quote=out_quote_str,
                p_start=p_start,
                p_end=p_end,
                start=start,
                end=end,
            ):
                if narrowed_evidence is None and same_parent:
                    narrowed_evidence = self._try_narrow_unpunctuated_split(
                        p_start, p_end, start, end, _LEADING_COORD_CONJ_PREFIX_RE
                    )
                continue
            if (
                out_parent == prev_id
                and prev_kind == "issue"
                and out_kind != "issue"
                and not prev_is_short_fragment
            ):
                continue

            same_parent_leaf = (
                same_parent
                and solid_children_count.get(prev_id, 0) == 0
            )
            same_parent_same_kind_dup = (
                same_clause_contained
                and (
                    prev_kind == out_kind
                    or (bool(out_norm_label) and _normalize_topic_key(str(prev.get("label") or "")) == out_norm_label)
                )
            )
            if prev_is_short_fragment or overlapping_extension or same_parent_leaf or same_parent_same_kind_dup:
                candidate = prev
                break

        if candidate is None:
            if narrowed_evidence is not None:
                out["evidence"] = narrowed_evidence
            return out

        target_id = str(candidate["id"])
        self._id_remap[node_id] = target_id
        c_ev = candidate["evidence"]
        merged_start = min(int(c_ev["start"]), start)
        merged_end = max(int(c_ev["end"]), end)
        out["id"] = target_id
        if out.get("parent_id") == target_id:
            out["parent_id"] = candidate.get("parent_id")
        out["evidence"] = {
            "start": merged_start,
            "end": merged_end,
            "quote": self._raw_text[merged_start:merged_end],
        }
        if (
            out.get("kind") == candidate.get("kind")
            and out.get("label") == candidate.get("label")
            and out.get("parent_id") == candidate.get("parent_id")
            and merged_start == int(c_ev["start"])
            and merged_end == int(c_ev["end"])
            and (not out.get("tag") or out.get("tag") == candidate.get("tag"))
            and (not out.get("icon") or out.get("icon") == candidate.get("icon"))
            and (not out.get("ai_review") or out.get("ai_review") == candidate.get("ai_review"))
            and (not out.get("latex") or out.get("latex") == candidate.get("latex"))
        ):
            if node_id:
                self._noop_suppressed_ids.add(node_id)
            return None
        return out


_GHOST_PREFIX_STRIP_RE = re.compile(r"^(?:待思考|待追问|盲点|追问|问题)[:：\s]+")
_GHOST_QUESTION_NOISE_RE = re.compile(r"(?:如何|怎么|怎样|哪些|什么|为何|为什么|是否|能否|应该|需要|具体|一下|关于|对于)")
_QUESTION_OR_BLANK_SENTENCE_RE = re.compile(r"[？?]|_{2,}|＿{2,}")
_QUESTION_WORD_RE = re.compile(r"(?:如何|怎么|怎样|哪些|什么|为何|为什么|吗|呢)")
_STATEMENT_INDICATOR_RE = re.compile(r"(?:判断是|认为|应该|应当|负责|承担|通过|采用|决定|结论是|核心是|关键是|在于|能够|可以)")


@dataclass(frozen=True)
class GhostAnswerSpan:
    """描述某张待思考盲点卡片在草稿正文中已被实质回答的定位切片。"""

    ghost_id: str
    topic_label: str
    line_start: int
    line_end: int
    prefix_end: int
    answer_start: int
    answer_end: int
    answer_quote: str


def clean_ghost_topic(label: str) -> str:
    """剥离待思考盲点标题的前缀标签与首尾空白，保留可作为实线子议题展示的干净短语。"""
    cleaned = _GHOST_PREFIX_STRIP_RE.sub("", (label or "").strip()).strip()
    return cleaned or (label or "").strip()


def _normalize_topic_key(text: str) -> str:
    cleaned = clean_ghost_topic(text).lower()
    cleaned = re.sub(r"[\s\W_＿]+", "", cleaned, flags=re.UNICODE)
    return cleaned


def _extract_topic_bigrams(topic: str) -> set[str]:
    core = _GHOST_QUESTION_NOISE_RE.sub("", clean_ghost_topic(topic))
    core = re.sub(r"[\s\W_＿]+", "", core, flags=re.UNICODE).lower()
    if len(core) < 2:
        return {core} if core else set()
    return {core[i : i + 2] for i in range(len(core) - 1)}


_FIRST_PERSON_SKELETON_PREFIX_RE = re.compile(
    r"^(?:关于|针对|对于|围绕|如果|假如|我认为|我的|我打算|我准备|我觉得)"
)


def _strip_raw_ghost_skeleton(ghost_node: dict[str, Any]) -> str:
    raw_skel = str(ghost_node.get("insert_skeleton") or "").strip()
    if not raw_skel:
        return ""
    blank_match = re.search(r"[_＿]{2,}", raw_skel)
    if blank_match and blank_match.start() > 0:
        candidate = raw_skel[: blank_match.start()].rstrip()
        if candidate:
            return candidate
    return re.sub(r"[_＿\s…]+$", "", raw_skel)


def _clean_ghost_question_label(label: str, raw_skeleton: str = "") -> str:
    """将误填为续写骨架（含「关于「…」，我的判断是：」或末尾冒号）的盲点标题还原为简洁问题短语。"""
    text = (label or "").strip()
    if not text:
        return ""
    stripped_skel = _strip_raw_ghost_skeleton({"insert_skeleton": raw_skeleton}) if raw_skeleton else ""
    looks_like_skeleton = (
        text.endswith(("：", ":"))
        or bool(stripped_skel and text.rstrip("：: ") == stripped_skel.rstrip("：: "))
        or bool(re.match(r"^(?:关于|对于|针对)[「『\"“]", text))
    )
    if not looks_like_skeleton:
        return text
    quoted = re.search(r"[「『\"“]([^」』\"”]{2,80})[」』\"”]", text)
    if quoted:
        inner = clean_ghost_topic(quoted.group(1)).rstrip("：: ").strip()
        if len(inner) >= 2:
            return inner
    cleaned = re.sub(
        r"[，,\s]*(?:我的判断|我认为|我的结论|我倾向于?|我打算|我的想法|我的决定|这里我觉得|对此我)[^：:]{0,12}[：:\s]*$",
        "",
        text,
    )
    cleaned = re.sub(r"^(?:关于|对于|针对)", "", cleaned).strip()
    cleaned = cleaned.strip("「」『』\"“”：:_＿ ").strip()
    cleaned = clean_ghost_topic(cleaned)
    return cleaned if len(cleaned) >= 2 else text.rstrip("：: ").strip()


def extract_ghost_skeleton_prefix(ghost_node: dict[str, Any]) -> str:
    """提取盲点卡片对应的干净引导前缀（自动剥离末尾 ______ 占位符，并归一化为冒号结尾的第一人称引导句）。"""
    topic = clean_ghost_topic(str(ghost_node.get("label") or ""))
    stripped = _strip_raw_ghost_skeleton(ghost_node)
    if stripped:
        if stripped.endswith(("：", ":")):
            return stripped
        if _FIRST_PERSON_SKELETON_PREFIX_RE.match(stripped) and not stripped.endswith(("？", "?")):
            return f"{stripped}："
        clean_q = stripped.rstrip("？?。!！；; ").strip()
        if clean_q:
            return f"关于「{clean_q}」，我的判断是："
    return f"关于「{topic}」，我的判断是：" if topic else ""


_GENERIC_GHOST_SKELETON_LINE_RE = re.compile(
    r"^(?:"
    r"(?:关于|针对|对于|围绕|如果|假如)[^\n]{2,100}[，,]\s*"
    r"(?:我的判断是|我认为|我打算[^\n：:]{0,20}|我准备[^\n：:]{0,20}|我的结论是|我的想法是)"
    r"|"
    r"(?:我认为|我的判断是|我打算|我准备)[^\n：:]{2,80}"
    r")[：:]$"
)


def is_unanswered_skeleton_only_text(text: str, graph: dict[str, Any] | None = None) -> bool:
    """判断文本片段是否仅由尚未填写答案的盲点引导骨架行组成（兼容存量无冒号疑问骨架）。"""
    if not text or not text.strip():
        return False
    known_prefixes: set[str] = set()
    raw_known_skeletons: set[str] = set()
    if isinstance(graph, dict):
        for n in graph.get("nodes") or []:
            if isinstance(n, dict) and n.get("kind") == "ghost_question":
                pfx = extract_ghost_skeleton_prefix(n)
                if pfx:
                    known_prefixes.add(pfx)
                raw_pfx = _strip_raw_ghost_skeleton(n)
                if raw_pfx:
                    raw_known_skeletons.add(raw_pfx)
    non_empty_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not non_empty_lines:
        return False
    for ln in non_empty_lines:
        cleaned = re.sub(r"[_＿\s…]+$", "", ln)
        if cleaned in raw_known_skeletons:
            continue
        if not cleaned.endswith(("：", ":")):
            return False
        if cleaned not in known_prefixes and not _GENERIC_GHOST_SKELETON_LINE_RE.match(cleaned):
            return False
    return True


def _candidate_ghost_prefixes(ghost_node: dict[str, Any]) -> list[str]:
    topic = clean_ghost_topic(str(ghost_node.get("label") or ""))
    topic_no_q = topic.rstrip("？?").strip()
    prefixes: list[str] = []
    primary = extract_ghost_skeleton_prefix(ghost_node)
    if primary:
        prefixes.append(primary)
    raw_stripped = _strip_raw_ghost_skeleton(ghost_node)
    if raw_stripped and raw_stripped not in prefixes:
        prefixes.append(raw_stripped)
    for t in (topic, topic_no_q):
        if not t:
            continue
        for candidate in (
            f"关于「{t}」，我的判断是：",
            f"关于「{t}」,我的判断是:",
            f"关于“{t}”，我的判断是：",
            f"关于「{t}」",
        ):
            if candidate not in prefixes:
                prefixes.append(candidate)
    return prefixes


def _iter_lines_with_spans(raw_text: str) -> list[tuple[int, int, str]]:
    lines: list[tuple[int, int, str]] = []
    pos = 0
    n = len(raw_text)
    while pos <= n:
        nl = raw_text.find("\n", pos)
        if nl < 0:
            lines.append((pos, n, raw_text[pos:n]))
            break
        lines.append((pos, nl, raw_text[pos:nl]))
        pos = nl + 1
    return lines


def _validate_substantive_answer_slice(
    raw_text: str,
    ans_raw_start: int,
    ans_raw_end: int,
) -> tuple[int, int, str] | None:
    if ans_raw_end <= ans_raw_start:
        return None
    segment = raw_text[ans_raw_start:ans_raw_end]
    lead_ws = len(segment) - len(segment.lstrip())
    trail_ws = len(segment) - len(segment.rstrip())
    start = ans_raw_start + lead_ws
    end = ans_raw_end - trail_ws
    if end <= start:
        return None
    quote = raw_text[start:end]
    substantive = re.sub(r"[_＿\s…—\-]+", "", quote)
    if len(substantive) < 4:
        return None
    if re.fullmatch(r"[_＿\s…？?。，,：:]+", quote):
        return None
    if is_incomplete_clause_text(quote):
        return None
    return start, end, quote


def detect_ghost_answer_span(raw_text: str, ghost_node: dict[str, Any]) -> GhostAnswerSpan | None:
    """确定性检测某张虚线盲点卡是否已在草稿正文中获得实质回答。

    - 通道 A：匹配引导骨架（如 ``关于「…」，我的判断是：`` 或自定义 ``insert_skeleton``），
      校验冒号后是否已写出 >= 4 个实质字符且非未完半句/非下划线占位；
    - 通道 B：若正文中尚无该盲点的未答引导骨架行，则扫描非疑问、非填空的陈述判断句，
      检查是否高重合覆盖了该盲点的核心主题词并给出实质论述。
    """
    if not raw_text or not raw_text.strip():
        return None
    ghost_id = str(ghost_node.get("id") or "").strip()
    topic_label = clean_ghost_topic(str(ghost_node.get("label") or ""))
    if not topic_label:
        return None

    prefixes = _candidate_ghost_prefixes(ghost_node)
    raw_stripped_skel = _strip_raw_ghost_skeleton(ghost_node)
    lines = _iter_lines_with_spans(raw_text)
    has_unanswered_skeleton_line = False

    # 通道 A：逐行匹配引导骨架前缀（倒序扫描以便优先命中最新作答行）
    for idx in range(len(lines) - 1, -1, -1):
        line_start, line_end, line_text = lines[idx]
        if not line_text.strip():
            continue
        for prefix in prefixes:
            rel_idx = line_text.find(prefix)
            if rel_idx < 0:
                continue
            prefix_abs_start = line_start + rel_idx
            prefix_abs_end = prefix_abs_start + len(prefix)
            # 若匹配的是短前缀 ``关于「topic」``，继续跨过紧随其后的冒号引导词；
            # 若匹配的是存量裸疑问句 ``insert_skeleton``（句尾为 ？/?），允许直接读取问号后的实质回答。
            if not prefix.endswith(("：", ":")):
                is_legacy_raw_question = bool(
                    raw_stripped_skel and prefix == raw_stripped_skel and prefix.endswith(("？", "?"))
                )
                if not is_legacy_raw_question:
                    colon_match = re.match(r"^[^。\n]{0,16}[：:]", raw_text[prefix_abs_end:line_end])
                    if not colon_match:
                        continue
                    prefix_abs_end += colon_match.end()

            same_line_ans = _validate_substantive_answer_slice(raw_text, prefix_abs_end, line_end)
            if same_line_ans is not None:
                ans_start, ans_end, ans_quote = same_line_ans
                return GhostAnswerSpan(
                    ghost_id=ghost_id,
                    topic_label=topic_label,
                    line_start=prefix_abs_start,
                    line_end=ans_end,
                    prefix_end=prefix_abs_end,
                    answer_start=ans_start,
                    answer_end=ans_end,
                    answer_quote=ans_quote,
                )

            # 兼容用户在引导冒号后按回车换到紧邻下一行作答的习惯
            tail_after_prefix = re.sub(r"[_＿\s]+", "", raw_text[prefix_abs_end:line_end])
            if not tail_after_prefix and idx + 1 < len(lines):
                next_start, next_end, next_text = lines[idx + 1]
                next_stripped = next_text.strip()
                if (
                    next_stripped
                    and not next_stripped.startswith(("关于「", "关于“"))
                    and "我的判断是：" not in next_stripped
                    and not _QUESTION_OR_BLANK_SENTENCE_RE.search(next_stripped)
                ):
                    next_ans = _validate_substantive_answer_slice(raw_text, next_start, next_end)
                    if next_ans is not None:
                        ans_start, ans_end, ans_quote = next_ans
                        return GhostAnswerSpan(
                            ghost_id=ghost_id,
                            topic_label=topic_label,
                            line_start=prefix_abs_start,
                            line_end=ans_end,
                            prefix_end=prefix_abs_end,
                            answer_start=ans_start,
                            answer_end=ans_end,
                            answer_quote=ans_quote,
                        )

            has_unanswered_skeleton_line = True

    if has_unanswered_skeleton_line:
        return None

    # 通道 B：未插入引导骨架时，扫描已落地的非疑问陈述句是否直接回答了该盲点主题
    topic_bigrams = _extract_topic_bigrams(topic_label)
    if len(topic_bigrams) < 2:
        return None
    topic_norm = _normalize_topic_key(topic_label)

    for line_start, line_end, line_text in lines:
        if not line_text.strip():
            continue
        # 按句号/分号切分自然句，逐句判断是否为非填空陈述回答
        cursor = 0
        for sent_match in re.finditer(r"[^。！？!?；;\n]+[。！？!?；;]?", line_text):
            s_rel_start, s_rel_end = sent_match.span()
            cursor = s_rel_end
            sent = line_text[s_rel_start:s_rel_end].strip()
            if not sent:
                continue
            if _QUESTION_OR_BLANK_SENTENCE_RE.search(sent):
                continue
            if _QUESTION_WORD_RE.search(sent) and not _STATEMENT_INDICATOR_RE.search(sent):
                continue
            sent_norm = _normalize_topic_key(sent)
            if len(sent_norm) < len(topic_norm) + 4:
                continue
            hit_count = sum(1 for bg in topic_bigrams if bg in sent_norm)
            if hit_count < max(2, int(len(topic_bigrams) * 0.6 + 0.999)):
                continue
            validated = _validate_substantive_answer_slice(
                raw_text,
                line_start + s_rel_start,
                line_start + s_rel_end,
            )
            if validated is not None:
                ans_start, ans_end, ans_quote = validated
                return GhostAnswerSpan(
                    ghost_id=ghost_id,
                    topic_label=topic_label,
                    line_start=ans_start,
                    line_end=ans_end,
                    prefix_end=ans_start,
                    answer_start=ans_start,
                    answer_end=ans_end,
                    answer_quote=ans_quote,
                )
        _ = cursor
    return None


def collect_answered_ghost_spans(
    raw_text: str,
    graph: dict[str, Any],
) -> dict[str, GhostAnswerSpan]:
    """扫描画布中全部待思考盲点节点，返回已在当前正文中被实质回答的 {ghost_id: GhostAnswerSpan}。"""
    state = normalize_graph_state(graph)
    answered: dict[str, GhostAnswerSpan] = {}
    for node in state["nodes"]:
        if node.get("kind") != "ghost_question":
            continue
        gid = str(node.get("id") or "").strip()
        if not gid:
            continue
        span = detect_ghost_answer_span(raw_text, node)
        if span is not None:
            answered[gid] = span
    return answered


def is_ghost_topic_already_resolved(
    raw_text: str,
    ghost_op: dict[str, Any],
    working_graph: dict[str, Any],
) -> bool:
    """判断模型欲输出的 ghost_question 是否已在正文中被回答，或画布已存在同主题实线卡片（防盲点复活）。"""
    if detect_ghost_answer_span(raw_text, ghost_op) is not None:
        return True

    cand_norm = _normalize_topic_key(str(ghost_op.get("label") or ""))
    if not cand_norm:
        return False
    cand_bigrams = _extract_topic_bigrams(str(ghost_op.get("label") or ""))

    for node in working_graph.get("nodes") or []:
        if node.get("kind") == "ghost_question":
            continue
        existing_norm = _normalize_topic_key(str(node.get("label") or ""))
        if not existing_norm:
            continue
        if cand_norm == existing_norm:
            return True
        if len(cand_norm) >= 4 and len(existing_norm) >= 4 and (
            cand_norm in existing_norm or existing_norm in cand_norm
        ):
            return True
        if len(cand_bigrams) >= 2:
            existing_bigrams = _extract_topic_bigrams(str(node.get("label") or ""))
            if existing_bigrams:
                overlap = len(cand_bigrams & existing_bigrams) / max(1, min(len(cand_bigrams), len(existing_bigrams)))
                if overlap >= 0.8:
                    return True
    return False


def _is_node_ancestor_or_same(graph: dict[str, Any], candidate_ancestor_id: str, target_id: str | None) -> bool:
    if not candidate_ancestor_id or not target_id:
        return False
    if candidate_ancestor_id == target_id:
        return True
    by_id = {str(n.get("id") or ""): n for n in (graph.get("nodes") or []) if n.get("id")}
    cursor: str | None = target_id
    seen: set[str] = set()
    while cursor and cursor not in seen:
        seen.add(cursor)
        if cursor == candidate_ancestor_id:
            return True
        node = by_id.get(cursor)
        parent = node.get("parent_id") if node else None
        cursor = str(parent) if isinstance(parent, str) and parent else None
    return False


def _allocate_ghost_answer_child_id(ghost_id: str, graph: dict[str, Any]) -> str:
    existing_ids = {str(n.get("id") or "") for n in (graph.get("nodes") or []) if n.get("id")}
    base = f"{ghost_id}_ans"
    if base not in existing_ids:
        return base
    idx = 2
    while f"{base}_{idx}" in existing_ids:
        idx += 1
    return f"{base}_{idx}"


def _summarize_answer_card_label(answer_quote: str) -> str:
    cleaned = re.sub(r"\s+", " ", (answer_quote or "").strip())
    cleaned = cleaned.strip("。！？!?；;，,：: ")
    if len(cleaned) <= 24:
        return cleaned or "已补充判断"
    first_clause = re.split(r"[。！？!?；;，,]", cleaned)[0].strip()
    if 6 <= len(first_clause) <= 26:
        return first_clause
    return f"{cleaned[:22]}…"


_JUDGMENT_ANSWER_CUE_RE = re.compile(
    r"(?:判断是|认为|看法是|主张是|结论是|建议|应当|应该|核心是|关键是|在于|定位是)"
)


_OVERTURNED_CONCLUSION_ICON = "↩️"
_OVERTURNED_CONCLUSION_AI_REVIEW = (
    "该结论已被后续推演推翻，原前提假设在当前约束下不再成立；建议保留作对照复盘，并以改判后的新结论为准。"
)
_FALLBACK_AI_REVIEW_COLLAB_KEYWORDS: tuple[str, ...] = (
    "数据回流",
    "前线",
    "驻场",
    "定制需求",
    "标准产品",
    "产品团队",
    "迭代优化",
    "职责边界",
    "职责分工",
    "跨团队协同",
)
_FALLBACK_AI_REVIEW_TECH_KEYWORDS: tuple[str, ...] = (
    "本地",
    "离线",
    "部署",
    "显存",
    "模型",
    "延迟",
    "架构",
    "接口",
    "数据库",
    "分布式",
    "一致性",
    "吞吐",
    "租约",
)
_FALLBACK_AI_REVIEW_PRIORITY_KEYWORDS: tuple[str, ...] = (
    "优先",
    "聚焦",
    "切入",
    "收敛",
    "放弃",
)


def build_fallback_conclusion_ai_review(
    label: str,
    answer_quote: str = "",
    topic_label: str = "",
    tag: str = "",
) -> str:
    """在离线、Mock 或模型漏填 ai_review 时，为个人判断结论卡片生成建设性边界审视提示。"""
    if (tag or "").strip() == "已被推翻":
        return _OVERTURNED_CONCLUSION_AI_REVIEW
    combined = f"{topic_label} {label} {answer_quote}"
    if any(k in combined for k in _FALLBACK_AI_REVIEW_COLLAB_KEYWORDS):
        return "点出了前线经验反哺迭代的正向价值，但建议进一步界定定制需求与标准产品的准入边界，防止在交付压力下模糊职责。"
    if any(k in combined for k in _FALLBACK_AI_REVIEW_TECH_KEYWORDS):
        return "明确了技术主路径，建议同步核验峰值资源约束、极端弱网回退与长期维护耦合度等隐含前提。"
    if any(k in combined for k in _FALLBACK_AI_REVIEW_PRIORITY_KEYWORDS):
        return "给出了清晰的取舍优先级，但需明确触发方向切换的量化阈值，避免阶段性权宜策略固化为长期路径依赖。"
    return "该判断明确了核心主张，建议补充这一结论成立的前置假设与潜在反例边界，确保后续验证有据可依。"


def build_answered_ghost_pre_ops(
    raw_text: str,
    working_graph: dict[str, Any],
    answered_ghosts: dict[str, GhostAnswerSpan],
) -> list[dict[str, Any]]:
    """形态 A（问答父子生长）流前收编：
    1. 将已获得实质回答的虚线盲点卡原地转正为实线 issue 子议题卡（保留原坐标与父连接）；
    2. 自动将画布中已有的、原文切片落在同一问答行内的平级散落回答卡归拢重挂到该子议题卡下方。
    """
    if not answered_ghosts:
        return []
    ops: list[dict[str, Any]] = []
    nodes = working_graph.get("nodes") or []
    by_id = {str(n.get("id") or ""): n for n in nodes if n.get("id")}

    for ghost_id, span in answered_ghosts.items():
        ghost_node = by_id.get(ghost_id)
        if not ghost_node:
            continue
        parent_id = ghost_node.get("parent_id")
        ev_end = span.prefix_end if span.prefix_end > span.line_start else span.line_end
        ev_quote = raw_text[span.line_start : ev_end]
        promote_op: dict[str, Any] = {
            "op": "upsert_node",
            "id": ghost_id,
            "kind": "issue",
            "label": span.topic_label[:240],
            "parent_id": parent_id,
            "origin": "body",
            "stage": "committed",
        }
        if ev_quote:
            promote_op["evidence"] = {
                "start": span.line_start,
                "end": ev_end,
                "quote": ev_quote,
                "source_type": "diary_body",
            }
        ops.append(promote_op)
        if isinstance(parent_id, str) and parent_id:
            ops.append(
                {
                    "op": "upsert_edge",
                    "id": f"e_{parent_id}_{ghost_id}",
                    "from": parent_id,
                    "to": ghost_id,
                    "relation": "拆解子问题",
                }
            )

        # 自愈归拢：将上一轮已生成在画布中、原文证据落在该问答区间内的平级回答实线卡重挂到 ghost_id 下
        for other in nodes:
            other_id = str(other.get("id") or "")
            if (
                not other_id
                or other_id == ghost_id
                or other_id in answered_ghosts
                or other.get("kind") in ("ghost_question", "source")
                or other.get("parent_id") == ghost_id
            ):
                continue
            if _is_node_ancestor_or_same(working_graph, other_id, ghost_id):
                continue
            ev = other.get("evidence")
            if not isinstance(ev, dict) or ev.get("source_type") == "inbox_doc":
                continue
            ev_s = ev.get("start")
            ev_e = ev.get("end")
            if (
                type(ev_s) is int
                and type(ev_e) is int
                and ev_s >= span.line_start
                and ev_e <= span.line_end + 1
            ):
                qa_line_text = raw_text[span.line_start : span.line_end]
                upgraded_kind = (
                    "conclusion"
                    if other.get("kind") == "fact" and _JUDGMENT_ANSWER_CUE_RE.search(qa_line_text)
                    else other["kind"]
                )
                reparent_op: dict[str, Any] = {
                    "op": "upsert_node",
                    "id": other_id,
                    "kind": upgraded_kind,
                    "label": other["label"],
                    "parent_id": ghost_id,
                    "evidence": ev,
                }
                for keep in ("origin", "stage", "note", "ai_review", "latex", "ref_doc_ids"):
                    if keep in other and other[keep] is not None:
                        reparent_op[keep] = other[keep]
                if upgraded_kind == other.get("kind"):
                    for style_keep in ("tag", "icon"):
                        if style_keep in other and other[style_keep] is not None:
                            reparent_op[style_keep] = other[style_keep]
                ops.append(reparent_op)
                ops.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_{ghost_id}_{other_id}",
                        "from": ghost_id,
                        "to": other_id,
                        "relation": "回答判断",
                    }
                )
    return ops


def route_stream_op_for_answered_ghosts(
    op: dict[str, Any],
    *,
    raw_text: str,
    working_graph: dict[str, Any],
    answered_ghosts: dict[str, GhostAnswerSpan],
    dropped_ghost_ids: set[str],
    redirected_child_to_ghost: dict[str, str],
) -> dict[str, Any] | None:
    """流中处理已答盲点的子节点自动归属与防盲点复活：
    - 拦截任何针对已回答议题重复生成的 ghost_question；
    - 将模型针对回答区间产出的实线卡片自动挂载在对应已转正子议题 parent_id 下。
    """
    op_type = op.get("op")
    if op_type == "upsert_edge":
        src = str(op.get("from") or "")
        dst = str(op.get("to") or "")
        if src in dropped_ghost_ids or dst in dropped_ghost_ids:
            return None
        if dst in redirected_child_to_ghost and op.get("edge_kind") != "reference_link":
            target_ghost_id = redirected_child_to_ghost[dst]
            return {
                **op,
                "id": f"e_{target_ghost_id}_{dst}",
                "from": target_ghost_id,
                "to": dst,
            }
        return op

    if op_type != "upsert_node":
        return op

    node_id = str(op.get("id") or "")
    node_kind = str(op.get("kind") or "")

    if node_kind == "ghost_question":
        if node_id in answered_ghosts or is_ghost_topic_already_resolved(raw_text, op, working_graph):
            if node_id:
                dropped_ghost_ids.add(node_id)
            return None
        return op

    # 拦截模型对尚未作答的空引导骨架行（如「关于…，我的判断是：」）抢跑生成的伪实线卡
    ev_for_check = op.get("evidence")
    ev_quote_for_check = ev_for_check.get("quote") if isinstance(ev_for_check, dict) else None
    if (
        node_id not in answered_ghosts
        and isinstance(ev_quote_for_check, str)
        and is_unanswered_skeleton_only_text(ev_quote_for_check, working_graph)
    ):
        if node_id:
            dropped_ghost_ids.add(node_id)
        return None

    # 若模型把回答卡片直接复用了刚转正的子议题 id：保留父子议题卡，将该回答拆为它的子卡片
    if node_id in answered_ghosts:
        span = answered_ghosts[node_id]
        if node_kind == "issue" and _normalize_topic_key(str(op.get("label") or "")) == _normalize_topic_key(
            span.topic_label
        ):
            return None
        child_id = _allocate_ghost_answer_child_id(node_id, working_graph)
        redirected_child_to_ghost[child_id] = node_id
        qa_line_text = raw_text[span.line_start : span.line_end]
        upgraded_kind = (
            "conclusion"
            if node_kind == "fact" and _JUDGMENT_ANSWER_CUE_RE.search(qa_line_text)
            else node_kind
        )
        return {
            **op,
            "id": child_id,
            "kind": upgraded_kind,
            "parent_id": node_id,
        }

    # 检查新生成的实线卡片原文证据是否落在某个已答盲点的问答区间内
    if answered_ghosts:
        ev = op.get("evidence")
        ev_s = ev.get("start") if isinstance(ev, dict) else None
        ev_e = ev.get("end") if isinstance(ev, dict) else None
        if type(ev_s) is int and type(ev_e) is int:
            for ghost_id, span in answered_ghosts.items():
                if ev_s >= span.line_start and ev_e <= span.line_end + 1:
                    if _is_node_ancestor_or_same(working_graph, node_id, ghost_id):
                        break
                    cur_parent = op.get("parent_id")
                    qa_line_text = raw_text[span.line_start : span.line_end]
                    upgraded_kind = (
                        "conclusion"
                        if node_kind == "fact" and _JUDGMENT_ANSWER_CUE_RE.search(qa_line_text)
                        else node_kind
                    )
                    if isinstance(cur_parent, str) and _is_node_ancestor_or_same(working_graph, ghost_id, cur_parent):
                        # 已经挂在 ghost_id 或其更深层子孙下，保持模型的细粒度层级不拍扁
                        if upgraded_kind != node_kind:
                            return {**op, "kind": upgraded_kind}
                        break
                    redirected_child_to_ghost[node_id] = ghost_id
                    return {
                        **op,
                        "kind": upgraded_kind,
                        "parent_id": ghost_id,
                    }
    return op


def build_answered_ghost_fallback_child_ops(
    working_graph: dict[str, Any],
    answered_ghosts: dict[str, GhostAnswerSpan],
) -> list[dict[str, Any]]:
    """流末保底：若某张已转正子议题下尚未长出任何实线回答子卡片（如模型漏提或门控短路），自动补齐回答子卡。"""
    if not answered_ghosts:
        return []
    nodes = working_graph.get("nodes") or []
    ops: list[dict[str, Any]] = []
    for ghost_id, span in answered_ghosts.items():
        has_solid_child = any(
            n.get("parent_id") == ghost_id and n.get("kind") != "ghost_question"
            for n in nodes
        )
        if has_solid_child:
            continue
        child_id = _allocate_ghost_answer_child_id(ghost_id, working_graph)
        is_action = bool(re.search(r"(?:打算|准备|计划|先去|先核对|下一步|落地|执行)", span.answer_quote))
        child_kind: CardKind = "action" if is_action else "conclusion"
        child_label = _summarize_answer_card_label(span.answer_quote)
        child_op: dict[str, Any] = {
            "op": "upsert_node",
            "id": child_id,
            "kind": child_kind,
            "label": child_label,
            "parent_id": ghost_id,
            "origin": "body",
            "stage": "committed",
            "evidence": {
                "start": span.answer_start,
                "end": span.answer_end,
                "quote": span.answer_quote,
                "source_type": "diary_body",
            },
        }
        if child_kind == "conclusion":
            child_op["ai_review"] = build_fallback_conclusion_ai_review(
                child_label,
                answer_quote=span.answer_quote,
                topic_label=span.topic_label,
            )
        ops.append(child_op)
        ops.append(
            {
                "op": "upsert_edge",
                "id": f"e_{ghost_id}_{child_id}",
                "from": ghost_id,
                "to": child_id,
                "relation": "回答判断",
            }
        )
    return ops


def build_missing_conclusion_review_ops(working_graph: dict[str, Any]) -> list[dict[str, Any]]:
    """流末保底：若画布中存在尚无 ai_review 的 conclusion 判断卡片（如自愈升级或模型漏填），补齐评价。"""
    nodes = working_graph.get("nodes") or []
    by_id = {str(n.get("id") or ""): n for n in nodes if n.get("id")}
    ops: list[dict[str, Any]] = []
    for node in nodes:
        if node.get("kind") != "conclusion":
            continue
        existing_review = str(node.get("ai_review") or "").strip()
        if existing_review:
            continue
        nid = str(node.get("id") or "")
        if not nid:
            continue
        parent = by_id.get(str(node.get("parent_id") or ""))
        topic_lbl = str(parent.get("label") or "") if parent else ""
        ev = node.get("evidence")
        ev_quote = str(ev.get("quote") or "") if isinstance(ev, dict) else ""
        fill_op: dict[str, Any] = {
            "op": "upsert_node",
            "id": nid,
            "kind": "conclusion",
            "label": str(node.get("label") or ""),
            "parent_id": node.get("parent_id"),
            "ai_review": build_fallback_conclusion_ai_review(
                str(node.get("label") or ""),
                answer_quote=ev_quote,
                topic_label=topic_lbl,
                tag=str(node.get("tag") or ""),
            ),
        }
        for keep in ("evidence", "origin", "stage", "note", "ref_doc_ids"):
            if keep in node and node[keep] is not None:
                fill_op[keep] = node[keep]
        ops.append(fill_op)
    return ops


def compute_text_delta(previous_text: str, current_text: str) -> str:
    """计算相对前序 Checkpoint 的追加增量；非前缀追加时返回当前完整文本。"""
    prev = previous_text or ""
    curr = current_text or ""
    if prev and curr.startswith(prev):
        return curr[len(prev) :]
    return curr


def _canonical_graph_summary(graph: dict[str, Any]) -> str:
    """生成用于 RadixAttention 前缀对齐的确定性图谱摘要（保留简短 quote 以支持续写原位合并）。"""
    normalized = normalize_graph_state(graph)
    compact_nodes: list[dict[str, Any]] = []
    for n in normalized["nodes"]:
        item: dict[str, Any] = {
            "id": str(n.get("id", "")),
            "kind": str(n.get("kind", "")),
            "label": str(n.get("label", "")),
            "parent_id": n.get("parent_id"),
        }
        if isinstance(n.get("tag"), str) and n["tag"].strip():
            item["tag"] = n["tag"].strip()[:MAX_TAG_CHARS]
        if isinstance(n.get("icon"), str) and n["icon"].strip():
            item["icon"] = n["icon"].strip()[:MAX_ICON_CHARS]
        ev = n.get("evidence")
        if isinstance(ev, dict) and isinstance(ev.get("quote"), str) and ev["quote"].strip():
            item["quote"] = ev["quote"].strip()[:64]
        if is_non_body_origin_node(n):
            item["origin"] = str(n.get("origin") or ("reference" if n.get("kind") == "source" else "node_input"))
        compact_nodes.append(item)
    compact_edges = [
        {
            "id": str(e.get("id", "")),
            "from": str(e.get("from", "")),
            "to": str(e.get("to", "")),
            "relation": str(e.get("relation", "")),
        }
        for e in normalized["edges"]
    ]
    return json.dumps(
        {"nodes": compact_nodes, "edges": compact_edges},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _canonical_pinned_item(item: dict[str, Any]) -> dict[str, str]:
    return {
        "ref_id": str(item.get("ref_id", "")),
        "title": str(item.get("title", "")),
        "snippet": str(item.get("snippet", "")),
        "relation": str(item.get("relation", "")),
    }


def _canonical_pinned_rag(pinned_rag: list[dict[str, Any]]) -> str:
    if not pinned_rag:
        return ""
    compact = [
        _canonical_pinned_item(item)
        for item in pinned_rag
        if isinstance(item, dict) and item.get("ref_id")
    ]
    if not compact:
        return ""
    return json.dumps(compact, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _effective_checkpoint_prefix_pinned(ckpt: dict[str, Any]) -> list[dict[str, Any]]:
    """返回该检查点在历史前缀中已冻结的 Pin 快照；旧行未独立冻结时回退其 pinned_rag 基线。"""
    frozen = ckpt.get("prefix_pinned_rag")
    if isinstance(frozen, list):
        return frozen
    raw = ckpt.get("pinned_rag")
    return raw if isinstance(raw, list) else []


def _pending_leaf_pinned_updates(checkpoint_chain: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """提取叶节点在冻结前缀之后新增或更新的已授权 Pin，仅注入当轮 [LIVE_TURN]。"""
    if not checkpoint_chain:
        return []
    leaf = checkpoint_chain[-1]
    frozen = leaf.get("prefix_pinned_rag")
    if not isinstance(frozen, list):
        return []
    current = leaf.get("pinned_rag")
    if not isinstance(current, list) or not current:
        return []
    frozen_sigs = {
        json.dumps(_canonical_pinned_item(item), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        for item in frozen
        if isinstance(item, dict) and item.get("ref_id")
    }
    pending: list[dict[str, Any]] = []
    seen_ref_ids: set[str] = set()
    for item in current:
        if not isinstance(item, dict) or not item.get("ref_id"):
            continue
        rid = str(item["ref_id"])
        if rid in seen_ref_ids:
            continue
        sig = json.dumps(_canonical_pinned_item(item), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if sig not in frozen_sigs:
            seen_ref_ids.add(rid)
            pending.append(item)
    return pending


_TEMPLATE_BLOCK_DETECT_RE = re.compile(r"(?:^|\n)[ \t]*【(?:开头|状态|内容)】")
_INLINE_CONTENT_HEADER_RE = re.compile(r"【内容】[ \t]*")


def sanitize_thinking_input(body: str) -> tuple[str, dict[str, str]]:
    """剥离旧版【开头/状态/内容】日记模板中的日期元数据与空白占位行，避免把情绪短语错当核心议题根。

    返回 ``(clean_body, ambient_meta)``：
    - 若输入为纯自由正文，原样返回 ``(body, {})``；
    - 若输入含旧模板块，抽取有效正文内容（兼容 ``【内容】正文`` 同行写法）与非空情绪/一句话背景。
    注：``validate_evidence`` 仍对照原始未改写的 ``raw_text`` 校验 Unicode 切片，不影响双向高亮。
    """
    raw = body or ""
    if not _TEMPLATE_BLOCK_DETECT_RE.search(raw):
        return raw, {}

    meta: dict[str, str] = {}
    section: str | None = None
    content_lines: list[str] = []
    for raw_line in raw.splitlines():
        stripped = raw_line.strip()
        if stripped.startswith("【开头】"):
            section = "开头"
            tail = stripped[4:].strip()
            if tail:
                content_lines.append(tail)
            continue
        if stripped.startswith("【状态】"):
            section = "状态"
            continue
        if stripped.startswith("【内容】"):
            section = "内容"
            tail = _INLINE_CONTENT_HEADER_RE.sub("", stripped, count=1).strip()
            if tail:
                content_lines.append(tail)
            continue

        if section in ("开头", "状态"):
            m = re.match(r"^(日期|date|一句话|summary|精力|energy|心情|mood)[ \t]*[：:][ \t]*(.*)$", stripped, re.IGNORECASE)
            if m:
                key_raw = m.group(1).lower()
                val = m.group(2).strip()
                if key_raw in ("日期", "date") or not val:
                    continue
                if key_raw in ("一句话", "summary"):
                    meta["一句话"] = val[:120]
                elif key_raw in ("精力", "energy"):
                    meta["精力"] = val[:40]
                elif key_raw in ("心情", "mood"):
                    meta["心情"] = val[:40]
                continue
            if stripped:
                content_lines.append(raw_line)
        else:
            content_lines.append(raw_line)

    clean_body = "\n".join(content_lines).strip()
    if not clean_body:
        # 若用户只在旧模板的【开头】里写了一句话还没写【内容】，仍保留原始可读内容而不退为空
        fallback = meta.get("一句话", "")
        return fallback or raw, meta
    return clean_body, meta


_OUTLINE_HEADING_RE = re.compile(r"(?:^|\n)[ \t]*(?:#{1,4}\s+|【[^】]{2,36}】)")
_NUMBERED_ITEM_RE = re.compile(r"(?:^|\n)[ \t]*(?:\d+[\.、）)]|[-*•]\s+)")
_DIVIDED_STEPS_RE = re.compile(r"(?:分为|分成|包括)\s*[一二三四五六七八九十\d]+\s*(?:步|个|类|块|层|点)")
_MATH_SYMBOL_RE = re.compile(r"(?:[=≈∑∏∈√∂→⊙ℝ≤≥≠±]|O\([^)]{1,18}\)|\^T|\[\[|∂L/|softmax\(|exp\(|Var\(|E\[)")


def _score_topology_structural(text: str) -> dict[ThinkingTopology, float]:
    """基于结构特征（而非易误判的泛化动词词频）计算 5 类思维拓扑得分。"""
    clean = (text or "").strip()
    scores: dict[ThinkingTopology, float] = {
        "concept_hierarchy": 0.0,
        "causal_derivation": 0.0,
        "tradeoff_decision": 0.0,
        "action_breakdown": 0.0,
        "free_reflection": 0.5,
    }
    if not clean:
        return scores

    # 1. 公理/公式推导链（causal_derivation）
    math_hits = len(_MATH_SYMBOL_RE.findall(clean))
    if math_hits >= 2:
        scores["causal_derivation"] += min(6.0, 1.5 + math_hits * 0.6)
    elif math_hits == 1:
        scores["causal_derivation"] += 1.0
    derivation_kw_hits = sum(
        1
        for k in (
            "推导", "代入", "化简", "求导", "链式法则", "由此推出", "等价于", "手算",
            "方差", "梯度", "证明", "雅可比", "正交", "旋转矩阵", "递推", "缩放因子",
            "饱和", "上溢", "凸组合", "等变", "齐次", "定理", "引理", "误差", "复杂度",
        )
        if k in clean
    )
    scores["causal_derivation"] += min(5.0, derivation_kw_hits * 0.9)

    # 2. 概念总分拆解（concept_hierarchy）
    if _OUTLINE_HEADING_RE.search(clean):
        scores["concept_hierarchy"] += 2.2
    numbered_hits = len(_NUMBERED_ITEM_RE.findall(clean))
    if numbered_hits >= 2:
        scores["concept_hierarchy"] += min(3.6, 1.2 + numbered_hits * 0.5)
    if _DIVIDED_STEPS_RE.search(clean):
        scores["concept_hierarchy"] += 1.4
    concept_kw_hits = sum(
        1
        for k in (
            "核心问题是", "前置知识", "必备前置", "定义为", "积木", "组成部分",
            "三大", "四大", "五大", "架构", "局限", "瓶颈", "总纲", "子空间",
            "机制", "原理", "概念", "模块", "拼图", "支撑组件", "演进", "本质是",
        )
        if k in clean
    )
    scores["concept_hierarchy"] += min(5.0, concept_kw_hits * 0.85)

    # 3. 多方案权衡（tradeoff_decision）
    clean_lower = clean.lower()
    decision_hits = sum(
        1
        for k in (
            "方案", "备选", "候选", "对比", "权衡", "选型", "二选一", "利弊", "取舍", "抉择",
            "缺点", "代价", "优缺点", "还是", "或者", "vs", "versus", "两条路线", "两条路径", "多种路径", "优势", "折中",
        )
        if k in clean_lower
    )
    if decision_hits >= 2 or (
        "方案" in clean and any(k in clean for k in ("缺点", "风险", "优势", "代价", "对比", "或者"))
    ):
        scores["tradeoff_decision"] += 2.0 + decision_hits * 0.9
    elif decision_hits == 1:
        scores["tradeoff_decision"] += 0.7

    # 4. 目标行动拆解（action_breakdown）——剔除泛化词“先/再/学习/准备”的单独误触发
    strong_plan_hits = sum(
        1
        for k in ("今天", "明天", "今晚", "上午", "下午", "晚上", "第一天", "打算", "计划", "待办", "排期", "跑通", "安排", "开发", "下一步验证", "行动清单")
        if k in clean
    )
    weak_plan_hits = sum(1 for k in ("学习", "准备", "顺便", "晚上再", "先", "再") if k in clean)
    if strong_plan_hits >= 2:
        scores["action_breakdown"] += 1.6 + strong_plan_hits * 1.1 + min(1.0, weak_plan_hits * 0.25)
    elif strong_plan_hits == 1 and weak_plan_hits >= 2:
        scores["action_breakdown"] += 1.5 + weak_plan_hits * 0.3

    # 抑制规则：当推导或概念结构特征显著时，压制因“先/再/学习/准备”误命中的行动计划分数
    explicit_todo_header = any(k in clean for k in ("待办", "排期", "下一步验证行动", "打算先", "计划明天", "今晚打算"))
    if not explicit_todo_header and max(scores["causal_derivation"], scores["concept_hierarchy"]) >= 2.0:
        scores["action_breakdown"] *= 0.35

    # 显式第一人称复盘/观点信号微调
    if any(k in clean for k in ("我的判断是", "我认为", "我的结论是", "复盘", "感觉比", "整体体验")):
        scores["free_reflection"] += 1.6

    return scores


def has_tradeoff_decision_signal(text: str) -> bool:
    """判断文本是否包含明确的多方案对比、备选路径或利弊权衡信号。"""
    return _score_topology_structural(text)["tradeoff_decision"] > 0.0


def _infer_topology_heuristic(text: str) -> ThinkingTopology:
    """启发式识别 5 类思维拓扑。"""
    clean = (text or "").strip()
    if not clean:
        return "free_reflection"
    scores = _score_topology_structural(clean)
    # 明确存在多方案对比且压过单一概念描述时优先判为 tradeoff_decision
    best: ThinkingTopology = "free_reflection"
    best_score = scores["free_reflection"]
    priority: tuple[ThinkingTopology, ...] = (
        "tradeoff_decision",
        "causal_derivation",
        "concept_hierarchy",
        "action_breakdown",
        "free_reflection",
    )
    for topo in priority:
        if scores[topo] > best_score:
            best = topo
            best_score = scores[topo]
    return best


def _starts_new_paragraph(prev_body: str, body: str, delta: str) -> bool:
    """判断本轮新增片段是否通过空行另起了独立新段落。"""
    if not prev_body or not delta:
        return False
    if re.search(r"\n[ \t]*\n", delta):
        return True
    if body.startswith(prev_body):
        boundary = prev_body[-2:] + delta[:2]
        return bool(re.search(r"\n[ \t]*\n", boundary))
    return False


def _resolve_topology_heuristic(body: str, delta: str = "", *, prev_body: str = "") -> ThinkingTopology:
    """优先依据本轮新增段落判断思维拓扑，避免首段类型锁定后续切换的新话题。"""
    clean_delta = (delta or "").strip()
    if _non_ws_len(clean_delta) >= 8:
        delta_topo = _infer_topology_heuristic(clean_delta)
        if delta_topo != "free_reflection" or _starts_new_paragraph(prev_body, body, delta):
            return delta_topo
    return _infer_topology_heuristic(body)


def _infer_entry_mode_heuristic(text: str) -> EntryMode:
    """兼容入口：由思维拓扑确定性映射至历史 3 类 entry_mode。"""
    return topology_to_entry_mode(_infer_topology_heuristic(text))


def _resolve_entry_mode_heuristic(body: str, delta: str = "", *, prev_body: str = "") -> EntryMode:
    """兼容入口：优先依据本轮新增段落判断场景，映射至历史 3 类 entry_mode。"""
    return topology_to_entry_mode(_resolve_topology_heuristic(body, delta, prev_body=prev_body))


_ENTRY_MODE_GUIDANCE: dict[EntryMode, str] = {
    "daily_plan": TOPOLOGY_POLICIES["action_breakdown"].guidance,
    "decision": TOPOLOGY_POLICIES["tradeoff_decision"].guidance,
    "reflection": TOPOLOGY_POLICIES["free_reflection"].guidance,
}


_ACTION_CLAUSE_MARKERS: tuple[str, ...] = (
    "上午", "下午", "晚上", "今晚", "明天", "后天", "周一", "周二", "周三", "周四", "周五",
    "打算", "计划", "安排", "待办", "排期", "跑通", "补齐", "整理", "接入", "完成", "实现", "验证",
)


def is_action_breakdown_under_split(text: str, graph: dict[str, Any]) -> bool:
    """判定行动拆解首轮是否异常欠拆（多段计划仅产出 <=1 张实线卡且无任何 action 子节点）。"""
    clean = (text or "").strip()
    if len(clean) < 28:
        return False
    marker_hits = sum(1 for m in _ACTION_CLAUSE_MARKERS if m in clean)
    if marker_hits < 2:
        return False
    nodes = normalize_graph_state(graph)["nodes"]
    solid_nodes = [n for n in nodes if n.get("kind") != "ghost_question"]
    action_nodes = [n for n in solid_nodes if n.get("kind") == "action"]
    return len(solid_nodes) <= 1 and len(action_nodes) == 0


def build_fanout_guard_hint(
    current_graph: dict[str, Any],
    *,
    threshold: int = FANOUT_GUARD_THRESHOLD,
) -> str:
    """扫描画布中直挂实线子节点过载（>= threshold）的父节点，生成仅用于当轮 LIVE_TURN 的深挂提示。"""
    normalized = normalize_graph_state(current_graph)
    nodes = normalized["nodes"]
    if len(nodes) < threshold + 1:
        return ""
    by_id = {str(n["id"]): n for n in nodes if n.get("id")}
    solid_children: dict[str, list[dict[str, Any]]] = {}
    for n in nodes:
        if n.get("kind") == "ghost_question":
            continue
        pid = n.get("parent_id")
        if isinstance(pid, str) and pid in by_id:
            solid_children.setdefault(pid, []).append(n)
    overloaded = [
        (pid, kids)
        for pid, kids in solid_children.items()
        if len(kids) >= max(2, threshold)
    ]
    if not overloaded:
        return ""
    overloaded.sort(key=lambda item: len(item[1]), reverse=True)
    parts: list[str] = []
    for pid, kids in overloaded[:2]:
        parent_label = str(by_id[pid].get("label") or pid)[:24]
        candidates = "、".join(
            f"{k['id']}({str(k.get('label') or '')[:14]})" for k in kids[:6]
        )
        parts.append(
            f"节点 {pid}({parent_label}) 下已直挂 {len(kids)} 张同级实线卡片；"
            f"若本轮新增内容属于其中某个子主题的下位细节、推导步骤或算例，请把 parent_id 挂载到对应子节点（候选：{candidates}）下，"
            "或先提炼中间子 issue 卡片分组，禁止全部平铺在根节点。"
        )
    return "结构护栏提示：" + " ".join(parts)


DEFAULT_PREFIX_SEGMENT_SIZE = 12


def resolve_default_prefix_segment_size() -> int | None:
    raw = os.environ.get("PENSIEVE_PREFIX_SEGMENT_SIZE", "").strip()
    if not raw:
        return DEFAULT_PREFIX_SEGMENT_SIZE
    try:
        parsed = int(raw)
        return parsed if parsed > 0 else None
    except ValueError:
        return DEFAULT_PREFIX_SEGMENT_SIZE


def build_prefix_aligned_messages(
    checkpoint_chain: list[dict[str, Any]],
    *,
    current_body: str,
    current_graph: dict[str, Any],
    prev_body: str = "",
    thinking_move: ThinkingMove = "framing",
    entry_mode: EntryMode = "reflection",
    topology: ThinkingTopology | None = None,
    deleted_text: str = "",
    profile_snapshot: str = "",
    kb_context_blocks: list[dict[str, str]] | None = None,
    ambient_meta: dict[str, str] | None = None,
    segment_size: int | None = None,
    context_meta: dict[str, Any] | None = None,
    rebuild_from_live_body: bool = False,
) -> list[dict[str, str]]:
    """构造严格对齐 SGLang RadixAttention 前缀树的消息序列。

    - System 消息字节恒定（含本篇会话锁定的个人画像前缀块）；
    - 祖先链中每个已固化 Checkpoint 产生确定性的 (user, assistant) 对，
      仅包含当时正文增量、图谱摘要与用户显式 Pin 的参考；
    - 绝不将未确认的旁路 RAG 写入前缀；知识库背景与场景路由仅附于最末尾的 [LIVE_TURN]；
    - 回退至父 Checkpoint 后分叉续写，前序消息字节与原分支完全一致；
    - 默认完整重放合法祖先链（绝不在底层静默丢弃根节点）；当显式指定 ``segment_size`` 时，
      按固定段边界显式切分并插入 ``[CONTEXT_BOUNDARY]`` 锚点，段内前缀字节保持稳定。
    """
    resolved_profile = (profile_snapshot or "").strip()
    if not resolved_profile and checkpoint_chain:
        first_snap = checkpoint_chain[0].get("profile_snapshot")
        if isinstance(first_snap, str) and first_snap.strip():
            resolved_profile = first_snap.strip()

    system_content = THINKING_SYSTEM_PROMPT
    if resolved_profile:
        system_content = (
            f"{THINKING_SYSTEM_PROMPT}\n\n"
            "[PERSONAL_PROFILE]\n"
            "以下是用户的个人认知画像与常用术语（仅用于准确理解语境、术语含义与拆解角度，严禁当作用户本篇正文原文引用到 quote）：\n"
            f"{resolved_profile}"
        )

    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_content},
    ]

    total_ckpts = len(checkpoint_chain)
    start_idx = 0
    segment_index = 0
    if segment_size is not None and segment_size > 0 and total_ckpts > segment_size:
        segment_index = (total_ckpts - 1) // segment_size
        start_idx = segment_index * segment_size

    prev_snapshot = ""
    if start_idx > 0:
        boundary_ckpt = checkpoint_chain[start_idx - 1]
        boundary_ckpt_id = str(boundary_ckpt.get("ckpt_id") or "")
        prev_snapshot = str(boundary_ckpt.get("diary_body_snapshot") or "")
        boundary_pinned_json = _canonical_pinned_rag(_effective_checkpoint_prefix_pinned(boundary_ckpt))
        boundary_user_lines = [
            f"[CONTEXT_BOUNDARY segment={segment_index} omitted={start_idx} before={boundary_ckpt_id}]",
            "截断起点正文基线：",
            prev_snapshot,
        ]
        if boundary_pinned_json:
            boundary_user_lines.extend(["截断起点参考锚点：", boundary_pinned_json])
        messages.append({"role": "user", "content": "\n".join(boundary_user_lines)})
        messages.append(
            {
                "role": "assistant",
                "content": f"[GRAPH_STATE #{start_idx}]\n{_canonical_graph_summary(boundary_ckpt.get('graph') or {})}",
            }
        )

    if context_meta is not None:
        context_meta.clear()
        context_meta.update(
            {
                "truncated": start_idx > 0,
                "omitted_checkpoints": start_idx,
                "segment_index": segment_index,
                "total_checkpoints": total_ckpts,
                "boundary_ckpt_id": str(checkpoint_chain[start_idx - 1].get("ckpt_id") or "")
                if start_idx > 0
                else None,
                "first_included_ckpt_id": str(checkpoint_chain[start_idx].get("ckpt_id") or "")
                if start_idx < total_ckpts
                else None,
            }
        )

    for idx, ckpt in enumerate(checkpoint_chain[start_idx:], start=start_idx + 1):
        snapshot = str(ckpt.get("diary_body_snapshot") or "")
        delta = compute_text_delta(prev_snapshot, snapshot)
        pinned_json = _canonical_pinned_rag(_effective_checkpoint_prefix_pinned(ckpt))
        user_lines = [f"[CHECKPOINT #{idx}]", "正文增量：", delta]
        if pinned_json:
            user_lines.extend(["用户显式引入的参考锚点：", pinned_json])
        messages.append({"role": "user", "content": "\n".join(user_lines)})
        messages.append(
            {
                "role": "assistant",
                "content": f"[GRAPH_STATE #{idx}]\n{_canonical_graph_summary(ckpt.get('graph') or {})}",
            }
        )
        prev_snapshot = snapshot

    pending_pinned_json = _canonical_pinned_rag(_pending_leaf_pinned_updates(checkpoint_chain))
    pending_pinned_lines = (
        ["用户显式引入的参考锚点（本轮更新）：", pending_pinned_json]
        if pending_pinned_json
        else []
    )

    kb_lines: list[str] = []
    if kb_context_blocks:
        formatted_blocks = [
            f"- [{str(b.get('title') or '知识库').strip()}] {str(b.get('snippet') or '').strip()}"
            for b in kb_context_blocks
            if isinstance(b, dict) and str(b.get("snippet") or "").strip()
        ]
        if formatted_blocks:
            kb_lines = [
                "关联知识库背景（仅供理解专有名词与业务关系，严禁当作用户正文写入 quote）：",
                *formatted_blocks,
            ]

    meta_lines: list[str] = []
    if ambient_meta:
        pairs = [f"{k}：{v}" for k, v in ambient_meta.items() if str(v or "").strip()]
        if pairs:
            meta_lines = [
                f"背景状态参考（非核心议题，绝不当根节点，仅作参考或旁侧 fact）：{'；'.join(pairs)}"
            ]

    resolved_mode: EntryMode = entry_mode if entry_mode in VALID_ENTRY_MODES else "reflection"
    policy = resolve_topology_policy(topology, entry_mode=resolved_mode)
    effective_mode: EntryMode = policy.entry_mode if topology in VALID_THINKING_TOPOLOGIES else resolved_mode
    fanout_guard = build_fanout_guard_hint(current_graph)

    clean_deleted = (deleted_text or "").strip()
    has_body_cards = has_live_body_cards(current_graph)
    has_rejected_opt_in_graph = any(
        isinstance(n, dict) and _is_rejected_option_node(n, current_body)
        for n in (current_graph.get("nodes") or [])
    )
    if clean_deleted:
        live_lines = [
            f"[LIVE_TURN move={thinking_move} scene={effective_mode} topology={policy.topology} mode=deletion_reconcile]",
            "当前最新正文：",
            current_body,
            "本轮删减内容：",
            clean_deleted,
            "当前画布状态：",
            _canonical_graph_summary(current_graph),
        ]
        if meta_lines:
            live_lines.extend(meta_lines)
        if pending_pinned_lines:
            live_lines.extend(pending_pinned_lines)
        if kb_lines:
            live_lines.extend(kb_lines)
        if rebuild_from_live_body or (not has_body_cards and current_body.strip()):
            live_lines.append(
                "正文重建模式：当前画布已无任何正文卡片，但上方仍保留有效正文。请保留所有非正文来源（origin 为 node_input/reference/ai_diverged 或 kind=source）的卡片，"
                "并按结构化 Schema 基于当前完整正文重新提取核心卡片，严禁输出空 ops=[]。"
            )
        else:
            live_lines.append(
                "本轮检测到正文相对上轮存在显著删减或原地替换。请按结构化 Schema 输出 "
                "{\"topology\":\"...\",\"anchor_parent_id\":null,\"active_topic\":\"...\",\"is_new_topic\":false,\"ops\":[...]}，"
                "逐一核对当前画布中源自正文的已有卡片（尤其是没有原文引用的归纳/总结型卡片及虚线盲点），对不再被当前最新正文支撑的卡片输出 "
                "{\"op\":\"remove_node\",\"id\":\"...\"}；仍被正文支撑的卡片保持不变，严禁移除标记为非正文来源（origin 为 node_input/reference/ai_diverged 或 kind=source）的卡片。"
                "若同时有新增或改写后的实质思考内容，可一并增量输出 upsert_node / upsert_edge；若无需任何变更则输出空 ops。"
            )
        if _REJECTED_OPTION_VERB_RE.search(current_body) or has_rejected_opt_in_graph:
            live_lines.append(
                "推翻归属提示：若同一段落推翻/放弃旧方案并改为保留新方案，解释为何推翻旧方案的缺陷或原因"
                "严禁作为 con 挂到被保留/采纳的新方案 option 下；应挂在对应的已否决旧方案 option 下或父 issue 下（tag=\"推翻原因\"）。"
                "已否决方案（tag=\"已否决\" 的 option）名下仅挂载否决/推翻它的原因（con/fact），严禁把改判采纳的胜出 conclusion 或其子约束重挂到已否决方案的 parent_id 下；若胜出 conclusion 原为根节点，应保持 parent_id=null 或挂回父 issue。"
            )
        live_prompt = "\n".join(live_lines)
    else:
        sanitized_prev_snap, _ = sanitize_thinking_input(prev_snapshot)
        baseline_snap = sanitized_prev_snap if current_body.startswith(sanitized_prev_snap) else prev_snapshot
        tail_delta = compute_text_delta(baseline_snap, current_body)
        uncheckpointed_seg = ""
        turn_delta = tail_delta
        if (
            prev_body
            and current_body.startswith(prev_body)
            and current_body != prev_body
            and (not baseline_snap or prev_body.startswith(baseline_snap))
        ):
            cand_unckpt = compute_text_delta(baseline_snap, prev_body)
            cand_turn = compute_text_delta(prev_body, current_body)
            if cand_unckpt.strip() and cand_turn.strip():
                ckpt_node_ids = (
                    {
                        str(n.get("id"))
                        for n in ((checkpoint_chain[-1].get("graph") or {}).get("nodes") or [])
                        if isinstance(n, dict) and n.get("id")
                    }
                    if checkpoint_chain
                    else set()
                )
                solid_body_nodes = [
                    n
                    for n in (current_graph.get("nodes") or [])
                    if isinstance(n, dict)
                    and n.get("kind") != "ghost_question"
                    and not is_non_body_origin_node(n)
                ]
                has_uncheckpointed_cards = any(
                    str(n.get("id") or "") not in ckpt_node_ids
                    or (
                        isinstance(n.get("evidence"), dict)
                        and isinstance(n["evidence"].get("quote"), str)
                        and n["evidence"]["quote"].strip()
                        and n["evidence"]["quote"].strip() in cand_unckpt
                    )
                    for n in solid_body_nodes
                )
                if has_uncheckpointed_cards:
                    uncheckpointed_seg = cand_unckpt
                    turn_delta = cand_turn

        active_sentence = extract_active_sentence(current_body)
        raw_focus_delta = turn_delta if uncheckpointed_seg else tail_delta
        effective_rebuild = bool(
            rebuild_from_live_body
            or (
                not has_body_cards
                and current_body.strip()
                and (
                    not raw_focus_delta.strip()
                    or bool(baseline_snap and not current_body.startswith(baseline_snap))
                )
            )
        )
        focus_delta = current_body if effective_rebuild else raw_focus_delta
        clean_delta_core = focus_delta.strip().rstrip("。！？!?；;\n ")
        live_lines = [
            f"[LIVE_TURN move={thinking_move} scene={effective_mode} topology={policy.topology}]",
        ]
        if uncheckpointed_seg and not effective_rebuild:
            live_lines.extend(
                [
                    "检查点后已出图前文（对应卡片已在当前画布状态中，严禁换新 id 重复建卡；仅在续写补全未完半句时复用原 id 更新）：",
                    uncheckpointed_seg,
                ]
            )
        live_lines.extend(
            [
                "当前最新正文（重建模式全量提取）：" if effective_rebuild else "当前最新正文增量：",
                focus_delta,
            ]
        )
        if (
            not effective_rebuild
            and active_sentence
            and clean_delta_core
            and active_sentence != clean_delta_core
            and clean_delta_core in active_sentence
        ):
            live_lines.extend(["当前所在完整句（判断续写合并用）：", active_sentence])
        if meta_lines:
            live_lines.extend(meta_lines)
        live_lines.extend(["当前画布状态：", _canonical_graph_summary(current_graph)])
        if fanout_guard:
            live_lines.append(fanout_guard)
        unreviewed_conclusions = [
            f"{n.get('id')}({str(n.get('label') or '')[:32]})"
            for n in (current_graph.get("nodes") or [])
            if isinstance(n, dict)
            and n.get("kind") == "conclusion"
            and not str(n.get("ai_review") or "").strip()
        ]
        if unreviewed_conclusions:
            live_lines.append(
                "待补齐 AI 评价的个人判断节点（请复用原 id 输出 upsert_node 补上客观犀利、指出隐含前提或潜在漏洞的 ai_review）："
                + "、".join(unreviewed_conclusions)
            )
        if pending_pinned_lines:
            live_lines.extend(pending_pinned_lines)
        if kb_lines:
            live_lines.extend(kb_lines)
        live_lines.append(policy.guidance)
        if policy.micro_example:
            live_lines.append(policy.micro_example)
            live_lines.append(
                "（以上微范例仅示父子层级结构，严禁照抄范例示例标题；每张实线卡必须填写逐字取自本轮正文的非空 quote，遇到多格、复合 Emoji 或方括号前缀时也不可填 null。）"
            )
        if "\n\n" in focus_delta and len([p for p in focus_delta.split("\n\n") if p.strip()]) >= 2:
            live_lines.append(
                "多段混合覆盖提示：本轮增量含空行分隔的多个独立段落，请逐段覆盖形成多根异构森林；"
                "严禁捏造「复盘与梳理 A 与 B」类合成总根强行合并无关领域，严禁将日常随笔挂到技术故障/选型/公式根节点下，"
                "也严禁将日常随笔（tag=\"日常随笔\"）作为父节点挂载任何技术选型、方案对比、故障或数学公式子节点；"
                "日常随笔段落须保留为柔和独立 fact 节点（tag=\"日常随笔\"、parent_id=null，不附 ai_review），"
                "含显式 $...$ 的数学公式段落须产出 formula 节点，完整保留 \\frac/\\sqrt 与希腊字母宏、严禁降级为 Unicode（√/α/ε/η/³）或斜杠分式，并填写不含 $ 与中文夹杂、反斜杠双写的纯 latex 及逐字非空 quote。"
            )
            if _EXPLICIT_JUDGMENT_CELL_RE.search(focus_delta):
                live_lines.append(
                    "结论格完整性提示：本轮多格正文中含有明确的个人判断/结论格（如「我的判断是：…」「结论是：…」），"
                    "即使首格已产出多个方案与利弊卡，也必须同步为该判断格生成 kind=\"conclusion\" 卡片并附带客观犀利的 ai_review，严禁遗漏。"
                )
        if effective_rebuild:
            live_lines.append(
                "正文重建模式：当前画布已无任何正文卡片（历史正文卡片可能已被清空或尚未提取），但上方仍保留有效正文。"
                "请忽略历史检查点中已移除的旧正文卡片与重复跳过倾向，直接基于当前完整正文重新提取核心卡片"
                "（现有非正文来源卡片 origin=node_input/ai_diverged/reference 或 kind=source 保持原样，严禁移除或重复建卡），严禁返回空 ops=[]。"
                "若正文含多个非空思考格：优先以首个有效思考格作为主议题与硬约束的锚点，完整提取该格内全部约束与核心指标（严禁只取首格问句却漏掉首格约束）；"
                "后续逐字相同或同义改写的思考格直接合并去重，仅补充真正新增的约束、方案或结论；"
                "各格中以「？」结尾的疑问选型句（如「选哪种/采用哪款/如何…」）严禁降级标为 fact（如「场景背景」）。"
            )
        if _REJECTED_OPTION_VERB_RE.search(focus_delta) or has_rejected_opt_in_graph:
            live_lines.append(
                "否决语义保真提示：正文中若明确写有「彻底放弃/放弃/推翻/否定/排除…」某方案，"
                "严禁剥离前导否定词并将其标为中性「候选路线」；必须在 quote 中完整保留该否定动词并将 tag 标为「已否决」。"
                "若同时改为保留另一新方案，解释为何推翻旧方案的缺陷或原因严禁作为 con 挂到被保留/采纳的新方案 option 下，"
                "应挂在已否决旧方案 option 下或父 issue 下（tag=\"推翻原因\"）。"
                "已否决方案（tag=\"已否决\" 的 option）名下仅挂载否决/推翻它的原因（con/fact），严禁把改判采纳的胜出 conclusion 或其子约束重挂到已否决方案的 parent_id 下；若胜出 conclusion 原为根节点，应保持 parent_id=null 或挂回父 issue。"
            )
        if _HARD_CONSTRAINT_SLA_RE.search(focus_delta) or _CONSTRAINT_CELL_PREFIX_RE.search(focus_delta):
            live_lines.append(
                "硬约束语义保真提示：正文中以「硬约束/强制前提/硬性要求/红线」引出或含「不得超过/不能超过/必须在…内/严禁/禁止」的 SLA 上限与前提条件，"
                "属于尚未验证的约束边界（kind=\"fact\"、tag=\"约束事实\"），严禁反转为绿色 pro（如「性能优势」「故障切换快」）。"
            )
        if len(_extract_option_marker_keys(focus_delta)) >= 2:
            live_lines.append(
                "并行方案引文隔离提示：同一段出现多个并行方案（如方案一/方案二、方案三/方案四）时，"
                "每张 option 卡的 quote 必须仅锚定各自对应的方案句段（如「而方案二…」「方案四则…」），严禁吞并前序兄弟方案前缀或共享导语。"
            )
        if has_tradeoff_decision_signal(focus_delta) and _CONTRAST_CLAUSE_SPLIT_RE.search(focus_delta):
            live_lines.append(
                "正反权衡完整性与连续引文提示：候选方案句中若以「但/不过/然而/却」引出约束、依赖或短板，"
                "必须在保留 pro 优势卡的同时逐一产出对应的 con 风险短板卡（挂在对应 option 下），"
                "且 pro/con 的 quote 必须为连续逐字原文切片（如只摘转折分句本身），严禁跳过中间文字拼合「方案名 + 短板」。"
            )
        if _INCIDENT_REVIEW_PROMPT_RE.search(focus_delta):
            live_lines.append(
                "故障复盘保真提示：客观故障现象、触发条件、量化中断指标与事实性根因陈述必须保持 kind=\"fact\"（严禁标为 conclusion 或附带 ai_review）；"
                "同段若同时含多个现象/指标与多条「建议…」具体配置或治理措施，请逐条拆分提取，勿遗漏量化故障现象或显式配置建议。"
            )
        if has_coordinated_measure_sentence(focus_delta):
            live_lines.append(
                "并列措施完整性提示：本轮含单句多项并列治理/止损/参数调整措施，请拆分为多张同级 action/conclusion 卡片（各有独立 quote）；"
                "若合并为单卡，label 与 ai_review（conclusion 必含）必须完整涵盖全部并列项，严禁只保留末尾措施而遗漏前序操作项。"
            )
        if _EXPLICIT_ALT_INTRO_RE.search(focus_delta) or any(
            _EXPLICIT_ALT_INTRO_RE.match(seg.strip())
            for seg in _CLAUSE_BOUNDARY_RE.split(focus_delta)
            if seg.strip()
        ):
            live_lines.append(
                "并列备选完整性提示：本轮以「备选方案/候选路线是 A 和 B」枚举多个具名备选，请为每个具名备选各建一张同级 option 卡片（各自锚定对应方案的独立逐字 quote），严禁丢弃其中任一备选。"
            )
        if _COORD_PAIR_PENDING_RE.search(focus_delta):
            live_lines.append(
                "并列待决事项完整性提示：本轮含「X 和 Y 还没摸清/待定」类并列待决项，请拆分为各自独立的 fact 卡片（tag=\"待决事项\"、各有独立逐字 quote），严禁仅保留其中一项。"
            )
        live_lines.append(
            "先在 topology、anchor_parent_id、active_topic 与 is_new_topic 中显式确认本轮思维拓扑、最贴切的挂载父节点 ID（新建并列根时为 null）、聚焦主题以及是否独立新话题，"
            "再在 ops 中输出简洁的 6-18 字短标题卡片；"
            "若 is_new_topic=true，务必用全新 id 新建 parent_id=null 的并列 issue 根节点（绝不覆盖旧根）；"
            "当前画布状态中已有卡片覆盖的句子严禁换新 id 重复建卡；"
            "若本轮是对已有卡片 quote 同一分句的续写补全，务必复用原卡片 id 原位更新而非新建平行卡。"
        )
        if not effective_rebuild and prev_body and current_body != prev_body and _CELL_SEPARATOR_RE.search(current_body):
            live_lines[-1] += (
                "若本轮在独立新思考格中新增内容，新卡片的 quote 必须逐字取自本轮新增/修改片段，不得借用前序未改动思考格的原句；"
                "若本轮新增思考格与前序已有思考格内容重复、或仅包含开放提问/候选方案/纯约束条件而无拍板决定措辞，严禁捏造 kind=\"conclusion\"（「选型决策」）卡片（纯约束条件提为 fact），无新增信息时直接输出空 ops=[]；"
                "跨格推进同一结论时复用原结论卡 id 原位更新，严禁并排生成逐字同名 conclusion 卡；"
                "pro/con 标题须忠实于本卡 quote 切片，严禁借用他处参数偷换概念；"
                "若本轮明确推翻/否定/否决前序结论并改判相反新结论，请复用被推翻的原结论 id 将其 tag 改为「已被推翻」、icon 改为「↩️」（不得保留「✅」），"
                "将反驳/否决论据挂到被推翻的原结论 parent_id 下并在 edge relation 填「推翻/反驳」，"
                "将改判新结论标为 kind=\"conclusion\"（勿降级为 option）并与原结论建立 reference_link（relation=\"推翻并替代\"），"
                "将「接受最终一致性/牺牲吞吐」等代价让步标为 kind=\"con\"（勿误标为 pro）。"
            )
        live_prompt = "\n".join(live_lines)
    messages.append({"role": "user", "content": live_prompt})
    return messages


def serialize_prefix_bytes(
    checkpoint_chain: list[dict[str, Any]],
    *,
    profile_snapshot: str = "",
) -> bytes:
    """序列化除最后一个实时轮之外的固化前缀字节（用于 RadixAttention 命中验证）。"""
    messages = build_prefix_aligned_messages(
        checkpoint_chain,
        current_body="",
        current_graph={"nodes": [], "edges": []},
        profile_snapshot=profile_snapshot,
    )[:-1]
    return json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


# ———————————————————— Checkpoint SQLite 存储层 ————————————————————


class ThinkingCheckpointError(ValueError):
    """思考图谱检查点领域异常。"""


class ThinkingCheckpointConflict(ThinkingCheckpointError):
    """检查点分支切换与当前未解决冲突状态不兼容（应映射为 HTTP 409）。"""


class ThinkingCheckpointNotFound(LookupError):
    """目标检查点不存在。"""


class ThinkingBoardError(ValueError):
    """独立思维导图画布领域异常。"""


class ThinkingBoardNotFound(LookupError):
    """目标思考画板不存在。"""


BOARD_TITLE_MAX = 120
AUTO_BOARD_TITLE_MAX = 48
BOARD_BODY_MAX = 50_000
DEFAULT_BOARD_TITLE = "未命名思考画板"
_AUTO_TITLE_PREFIX_RE = re.compile(r"^(?:核心议题|核心主题|主题|议题|问题|待解议题|思考主题)[:：\s]+")
_AUTO_TITLE_TRAILING_PUNCT_RE = re.compile(r"[。！？；，、:：.!?,\s]+$")


def _clean_auto_board_title(raw: Any) -> str | None:
    if not isinstance(raw, str):
        return None
    compact = " ".join(raw.replace("\0", "").split()).strip()
    if not compact:
        return None
    stripped = _AUTO_TITLE_PREFIX_RE.sub("", compact).strip()
    compact = stripped or compact
    compact = _AUTO_TITLE_TRAILING_PUNCT_RE.sub("", compact).strip()
    if not compact or compact == DEFAULT_BOARD_TITLE:
        return None
    if len(compact) > AUTO_BOARD_TITLE_MAX:
        compact = compact[:AUTO_BOARD_TITLE_MAX].rstrip()
    return compact or None


def derive_first_board_title(
    *,
    active_topic: str | None = None,
    graph: dict[str, Any] | None = None,
) -> str | None:
    """从模型第一版结构化输出中推导思考画板标题：优先 active_topic，其次顶层 issue / 首个实线卡片标题。"""
    from_topic = _clean_auto_board_title(active_topic)
    if from_topic:
        return from_topic

    nodes = normalize_graph_state(graph)["nodes"]
    for node in nodes:
        if node.get("kind") == "issue" and not node.get("parent_id"):
            cleaned = _clean_auto_board_title(node.get("label"))
            if cleaned:
                return cleaned
    for node in nodes:
        if node.get("kind") == "issue":
            cleaned = _clean_auto_board_title(node.get("label"))
            if cleaned:
                return cleaned
    for node in nodes:
        if node.get("kind") != "ghost_question":
            cleaned = _clean_auto_board_title(node.get("label"))
            if cleaned:
                return cleaned
    return None


def auto_title_thinking_board_if_untitled(
    db: Any,
    board_id: str,
    suggested_title: str | None,
) -> str | None:
    """仅在思考画板仍处于默认未命名状态时，原子写入模型第一版推导的标题，绝不覆盖用户手改标题。"""
    clean_id = (board_id or "").strip()
    if not clean_id.startswith("board-"):
        return None
    clean_title = _clean_auto_board_title(suggested_title)
    if not clean_title:
        return None
    ts = now_iso()
    with db.transaction():
        cursor = db._conn.execute(
            """
            UPDATE thinking_boards
            SET title = ?, updated_at = ?
            WHERE board_id = ? AND (title IS NULL OR trim(title) = '' OR title = ?)
            """,
            (clean_title, ts, clean_id, DEFAULT_BOARD_TITLE),
        )
        updated = cursor.rowcount > 0
    return clean_title if updated else None


def _normalize_board_title(raw: str | None) -> str:
    clean = (raw or "").replace("\0", "").strip()
    if not clean:
        return DEFAULT_BOARD_TITLE
    if len(clean) > BOARD_TITLE_MAX:
        raise ThinkingBoardError(f"思考画板标题不能超过 {BOARD_TITLE_MAX} 字")
    return clean


def _normalize_board_body(raw: str | None) -> str:
    body = (raw or "").replace("\0", "")
    if len(body) > BOARD_BODY_MAX:
        raise ThinkingBoardError(f"思考画板正文不能超过 {BOARD_BODY_MAX} 字")
    return body


def _normalize_optional_tag(raw: str | None, label: str) -> str | None:
    if raw is None:
        return None
    clean = raw.replace("\0", "").strip()
    if not clean:
        return None
    if len(clean) > 40:
        raise ThinkingBoardError(f"{label}不能超过 40 字")
    return clean


def _board_preview(body: str) -> str:
    compact = " ".join(body.split())
    return compact[:80]


def _count_graph_nodes_json(raw_graph_json: Any) -> int:
    try:
        graph = json.loads(raw_graph_json or "{}")
        nodes = graph.get("nodes") if isinstance(graph, dict) else None
        return len(nodes) if isinstance(nodes, list) else 0
    except Exception:
        return 0


_ACTIVE_CHECKPOINT_ORDER_SQL = """
    CASE WHEN NOT EXISTS (
        SELECT 1 FROM thought_checkpoints ch
        WHERE ch.diary_id = tc.diary_id
          AND ch.status = 'active'
          AND ch.parent_ckpt_id = tc.ckpt_id
    ) THEN 1 ELSE 0 END DESC,
    tc.logical_seq DESC,
    tc.created_at DESC,
    tc.rowid DESC
"""


def _has_logical_seq_column(conn: Any) -> bool:
    return any(
        str(r[1]) == "logical_seq"
        for r in conn.execute("PRAGMA table_info(thought_checkpoints)").fetchall()
    )


def next_checkpoint_logical_seq(conn: Any, diary_id: str, *, min_seq: int = 0) -> int:
    """为同一 diary_id/board_id 生成严格递增的逻辑顺序号，免疫时钟回拨与同秒写入。"""
    if not _has_logical_seq_column(conn):
        return max(1, min_seq + 1)
    row = conn.execute(
        "SELECT COALESCE(MAX(logical_seq), 0) FROM thought_checkpoints WHERE diary_id = ?",
        (diary_id,),
    ).fetchone()
    current_max = int(row[0] or 0) if row is not None else 0
    return max(current_max, min_seq) + 1


def select_latest_active_checkpoint_id(
    conn: Any,
    diary_id: str,
    *,
    has_logical_seq: bool | None = None,
) -> str | None:
    """仅投影 17 字节标量 ``ckpt_id`` 定位活动分支末端，彻底避免临时排序 B-tree 拉取全部历史 ``graph_json`` / ``diary_body_snapshot`` 溢出页。"""
    resolved_has_lseq = _has_logical_seq_column(conn) if has_logical_seq is None else has_logical_seq
    if resolved_has_lseq:
        row = conn.execute(
            f"""
            SELECT tc.ckpt_id FROM thought_checkpoints tc
            WHERE tc.diary_id = ? AND tc.status = 'active'
            ORDER BY {_ACTIVE_CHECKPOINT_ORDER_SQL}
            LIMIT 1
            """,
            (diary_id,),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT tc.ckpt_id FROM thought_checkpoints tc
            WHERE tc.diary_id = ? AND tc.status = 'active'
            ORDER BY
                CASE WHEN NOT EXISTS (
                    SELECT 1 FROM thought_checkpoints ch
                    WHERE ch.diary_id = tc.diary_id
                      AND ch.status = 'active'
                      AND ch.parent_ckpt_id = tc.ckpt_id
                ) THEN 1 ELSE 0 END DESC,
                tc.created_at DESC,
                tc.rowid DESC
            LIMIT 1
            """,
            (diary_id,),
        ).fetchone()
    return str(row[0]) if row is not None and row[0] else None


def select_latest_active_checkpoint_row(
    conn: Any,
    diary_id: str,
    *,
    has_logical_seq: bool | None = None,
) -> Any | None:
    """统一选择指定画板/日记的唯一活动分支末端（两段式标量主键定位，仅读取单条命中行溢出页）。"""
    tip_id = select_latest_active_checkpoint_id(
        conn,
        diary_id,
        has_logical_seq=has_logical_seq,
    )
    if tip_id is None:
        return None
    return conn.execute(
        "SELECT * FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
        (tip_id,),
    ).fetchone()


def _count_board_active_nodes(conn: Any, board_id: str) -> int:
    tip_id = select_latest_active_checkpoint_id(conn, board_id)
    if tip_id is None:
        return 0
    row = conn.execute(
        """
        SELECT CASE
            WHEN graph_json IS NOT NULL AND json_valid(graph_json)
            THEN COALESCE(json_array_length(graph_json, '$.nodes'), 0)
            ELSE 0
        END
        FROM thought_checkpoints
        WHERE ckpt_id = ?
        LIMIT 1
        """,
        (tip_id,),
    ).fetchone()
    return int(row[0] or 0) if row is not None else 0


def _row_to_board_detail(row: Any, node_count: int = 0) -> dict[str, Any]:
    body = row["body"] or ""
    keys = row.keys() if hasattr(row, "keys") else ()
    return {
        "board_id": row["board_id"],
        "title": row["title"] or DEFAULT_BOARD_TITLE,
        "body": body,
        "preview": _board_preview(body),
        "mood": row["mood"],
        "energy": row["energy"],
        "node_count": node_count,
        "archived_at": row["archived_at"] if "archived_at" in keys else None,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _tg_read_ctx(db: Any) -> Any:
    return db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock


_LOGICAL_SEQ_SCOPE_MEMO: dict[str, bool] = {}


def _db_has_logical_seq(db: Any) -> bool:
    scope = f"{id(db)}:{getattr(db, 'path', '')}"
    if _LOGICAL_SEQ_SCOPE_MEMO.get(scope):
        return True
    with _tg_read_ctx(db):
        ok = _has_logical_seq_column(db._conn)
    if ok:
        if len(_LOGICAL_SEQ_SCOPE_MEMO) > 256:
            _LOGICAL_SEQ_SCOPE_MEMO.clear()
        _LOGICAL_SEQ_SCOPE_MEMO[scope] = True
    return ok


def list_thinking_boards(db: Any, *, limit: int | None = None) -> list[dict[str, Any]]:
    """按目标画板范围的单条标量关联子查询读取思考画板与最新活跃检查点节点数。

    优先命中不可变检查点节点计数缓存 ``_BOARD_TIP_COUNT_CACHE``（零 ``graph_json`` 溢出页读取、零写锁占用），
    仅对首次见到的末端 ``ckpt_id`` 按主键批量计算 ``json_array_length``。
    """
    has_lseq = _db_has_logical_seq(db)
    order_sql = (
        _ACTIVE_CHECKPOINT_ORDER_SQL
        if has_lseq
        else """
            CASE WHEN NOT EXISTS (
                SELECT 1 FROM thought_checkpoints ch
                WHERE ch.diary_id = tc.diary_id
                  AND ch.status = 'active'
                  AND ch.parent_ckpt_id = tc.ckpt_id
            ) THEN 1 ELSE 0 END DESC,
            tc.created_at DESC,
            tc.rowid DESC
        """
    )
    sql = f"""
        SELECT b.board_id, b.title, substr(b.body, 1, 512) AS body_head, b.archived_at,
               b.created_at, b.updated_at,
               (
                   SELECT tc.ckpt_id
                   FROM thought_checkpoints tc
                   WHERE tc.diary_id = b.board_id AND tc.status = 'active'
                   ORDER BY {order_sql}
                   LIMIT 1
               ) AS tip_ckpt_id
        FROM thinking_boards b
        ORDER BY b.updated_at DESC, b.rowid DESC
    """
    params: tuple[Any, ...] = ()
    if limit is not None:
        sql += " LIMIT ?"
        params = (max(0, int(limit)),)
    with _tg_read_ctx(db):
        rows = db._conn.execute(sql, params).fetchall()

    if not rows:
        return []

    scope = _db_digest_cache_scope(db)
    counts_by_ckpt: dict[str, int] = {}
    missing_ckpts: list[str] = []
    with _CKPT_DIGEST_CACHE_LOCK:
        for row in rows:
            cid = row["tip_ckpt_id"]
            if not cid:
                continue
            cid_s = str(cid)
            if cid_s in counts_by_ckpt:
                continue
            ckey = (scope, cid_s)
            hit = _BOARD_TIP_COUNT_CACHE.get(ckey)
            if hit is not None:
                _BOARD_TIP_COUNT_CACHE.move_to_end(ckey)
                counts_by_ckpt[cid_s] = hit[1]
            else:
                missing_ckpts.append(cid_s)

    if missing_ckpts:
        fetched: list[tuple[str, str, int]] = []
        with _tg_read_ctx(db):
            for off in range(0, len(missing_ckpts), 200):
                batch = missing_ckpts[off : off + 200]
                placeholders = ",".join("?" for _ in batch)
                c_rows = db._conn.execute(
                    f"""
                    SELECT ckpt_id, diary_id,
                           CASE
                               WHEN graph_json IS NOT NULL AND json_valid(graph_json)
                               THEN COALESCE(json_array_length(graph_json, '$.nodes'), 0)
                               ELSE 0
                           END AS node_cnt
                    FROM thought_checkpoints
                    WHERE ckpt_id IN ({placeholders})
                    """,
                    batch,
                ).fetchall()
                for cr in c_rows:
                    fetched.append((str(cr["ckpt_id"]), str(cr["diary_id"] or ""), int(cr["node_cnt"] or 0)))

        with _CKPT_DIGEST_CACHE_LOCK:
            for cid_s, did_s, cnt in fetched:
                counts_by_ckpt[cid_s] = cnt
                ckey = (scope, cid_s)
                _BOARD_TIP_COUNT_CACHE[ckey] = (did_s, cnt)
                _BOARD_TIP_COUNT_CACHE.move_to_end(ckey)
                while len(_BOARD_TIP_COUNT_CACHE) > _CKPT_DIGEST_CACHE_MAX:
                    _BOARD_TIP_COUNT_CACHE.popitem(last=False)

    items: list[dict[str, Any]] = []
    for row in rows:
        tip_id = str(row["tip_ckpt_id"]) if row["tip_ckpt_id"] else None
        node_cnt = counts_by_ckpt.get(tip_id, 0) if tip_id else 0
        updated = row["updated_at"]
        items.append(
            {
                "board_id": row["board_id"],
                "title": row["title"] or DEFAULT_BOARD_TITLE,
                "preview": _board_preview(row["body_head"] or ""),
                "node_count": node_cnt,
                "active_ckpt_id": tip_id,
                "revision_token": f"{updated or ''}:{tip_id or ''}:{node_cnt}",
                "archived_at": row["archived_at"],
                "created_at": row["created_at"],
                "updated_at": updated,
            }
        )
    return items


def create_thinking_board(
    db: Any,
    *,
    title: str | None = None,
    body: str | None = None,
) -> dict[str, Any]:
    clean_title = _normalize_board_title(title)
    clean_body = _normalize_board_body(body)
    board_id = f"board-{uuid.uuid4().hex[:12]}"
    ts = now_iso()
    with db.transaction():
        db._conn.execute(
            """
            INSERT INTO thinking_boards(board_id, title, body, mood, energy, archived_at, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (board_id, clean_title, clean_body, None, None, None, ts, ts),
        )
    return get_thinking_board(db, board_id)


def get_thinking_board(db: Any, board_id: str) -> dict[str, Any]:
    clean_id = (board_id or "").strip()
    if not clean_id:
        raise ThinkingBoardNotFound("思考画板不存在")
    with db._lock:
        row = db._conn.execute(
            """
            SELECT board_id, title, body, mood, energy, archived_at, created_at, updated_at
            FROM thinking_boards
            WHERE board_id = ?
            LIMIT 1
            """,
            (clean_id,),
        ).fetchone()
        if row is None:
            raise ThinkingBoardNotFound(f"思考画板 {clean_id} 不存在")
        node_count = _count_board_active_nodes(db._conn, clean_id)
    return _row_to_board_detail(row, node_count=node_count)


def update_thinking_board(
    db: Any,
    board_id: str,
    *,
    title: str | None = None,
    body: str | None = None,
    mood: str | None = None,
    energy: str | None = None,
    archived: bool | None = None,
    update_mood: bool = False,
    update_energy: bool = False,
    update_archived: bool = False,
) -> dict[str, Any]:
    clean_id = (board_id or "").strip()
    if not clean_id:
        raise ThinkingBoardNotFound("思考画板不存在")
    with db.transaction():
        row = db._conn.execute(
            """
            SELECT board_id, title, body, mood, energy, archived_at, created_at, updated_at
            FROM thinking_boards
            WHERE board_id = ?
            LIMIT 1
            """,
            (clean_id,),
        ).fetchone()
        if row is None:
            raise ThinkingBoardNotFound(f"思考画板 {clean_id} 不存在")
        next_title = _normalize_board_title(title) if title is not None else (row["title"] or DEFAULT_BOARD_TITLE)
        next_body = _normalize_board_body(body) if body is not None else (row["body"] or "")
        next_mood = _normalize_optional_tag(mood, "心情") if update_mood else row["mood"]
        next_energy = _normalize_optional_tag(energy, "精力") if update_energy else row["energy"]
        ts = now_iso()
        if update_archived:
            next_archived_at = (row["archived_at"] or ts) if archived else None
        else:
            next_archived_at = row["archived_at"]
        content_touched = (
            title is not None or body is not None or update_mood or update_energy
        )
        next_updated_at = ts if content_touched else row["updated_at"]
        db._conn.execute(
            """
            UPDATE thinking_boards
            SET title = ?, body = ?, mood = ?, energy = ?, archived_at = ?, updated_at = ?
            WHERE board_id = ?
            """,
            (next_title, next_body, next_mood, next_energy, next_archived_at, next_updated_at, clean_id),
        )
    return get_thinking_board(db, clean_id)


def delete_thinking_board(db: Any, board_id: str) -> bool:
    clean_id = (board_id or "").strip()
    if not clean_id:
        raise ThinkingBoardNotFound("思考画板不存在")
    with db.transaction():
        exists = db._conn.execute(
            "SELECT 1 FROM thinking_boards WHERE board_id = ? LIMIT 1",
            (clean_id,),
        ).fetchone()
        if exists is None:
            raise ThinkingBoardNotFound(f"思考画板 {clean_id} 不存在")
        # 先断开 parent_ckpt_id 自引用再删除检查点、文献挂载与伴随路由样本，避免遗留孤儿数据
        db._conn.execute(
            "UPDATE thought_checkpoints SET parent_ckpt_id = NULL WHERE diary_id = ?",
            (clean_id,),
        )
        db._conn.execute("DELETE FROM thought_checkpoints WHERE diary_id = ?", (clean_id,))
        db._conn.execute("DELETE FROM thinking_node_references WHERE diary_id = ?", (clean_id,))
        db._conn.execute("DELETE FROM thinking_routing_cases WHERE diary_id = ?", (clean_id,))
        db._conn.execute("DELETE FROM thinking_boards WHERE board_id = ?", (clean_id,))
        has_ledger = db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_ledger'"
        ).fetchone()
        if has_ledger is not None:
            deleted_ts = now_iso()
            ledger_cols = {
                str(r[1])
                for r in db._conn.execute("PRAGMA table_info(lite_sync_ledger)").fetchall()
            }
            if {
                "observed_ckpt_ids_json",
                "observed_ref_ids_json",
                "suppressed_ckpt_ids_json",
                "suppressed_ref_ids_json",
            } <= ledger_cols:
                db._conn.execute(
                    """
                    UPDATE lite_sync_ledger
                    SET deleted_at = COALESCE(deleted_at, ?),
                        suppressed_ckpt_ids_json = observed_ckpt_ids_json,
                        suppressed_ref_ids_json = observed_ref_ids_json,
                        updated_at = ?
                    WHERE target_board_id = ?
                    """,
                    (deleted_ts, deleted_ts, clean_id),
                )
            else:
                db._conn.execute(
                    """
                    UPDATE lite_sync_ledger
                    SET deleted_at = COALESCE(deleted_at, ?), updated_at = ?
                    WHERE target_board_id = ?
                    """,
                    (deleted_ts, deleted_ts, clean_id),
                )
        has_unresolved = db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_unresolved_refs'"
        ).fetchone()
        if has_unresolved is not None:
            db._conn.execute(
                "DELETE FROM lite_sync_unresolved_refs WHERE target_board_id = ?",
                (clean_id,),
            )
        has_conflicts = db._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_conflicts'"
        ).fetchone()
        if has_conflicts is not None:
            db._conn.execute(
                "DELETE FROM lite_sync_conflicts WHERE target_board_id = ?",
                (clean_id,),
            )
    _invalidate_checkpoint_digest_cache(db, diary_id=clean_id)
    return True


def _row_to_checkpoint(row: Any) -> dict[str, Any]:
    keys = row.keys() if hasattr(row, "keys") else ()
    raw_prefix_pinned = row["prefix_pinned_rag_json"] if "prefix_pinned_rag_json" in keys else None
    return {
        "ckpt_id": row["ckpt_id"],
        "diary_id": row["diary_id"],
        "parent_ckpt_id": row["parent_ckpt_id"],
        "branch_name": row["branch_name"],
        "status": row["status"],
        "diary_body_snapshot": row["diary_body_snapshot"],
        "graph": normalize_graph_state(json.loads(row["graph_json"])),
        "pinned_rag": json.loads(row["pinned_rag_json"]),
        "prefix_pinned_rag": json.loads(raw_prefix_pinned) if raw_prefix_pinned is not None else None,
        "archive_note": row["archive_note"],
        "metrics": json.loads(row["metrics_json"]),
        "profile_snapshot": row["profile_snapshot"] if "profile_snapshot" in keys else None,
        "trigger_kind": row["trigger_kind"] if "trigger_kind" in keys and row["trigger_kind"] else "text_milestone",
        "focus_node_id": row["focus_node_id"] if "focus_node_id" in keys else None,
        "created_at": row["created_at"],
    }


def _order_checkpoints_topologically(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """保证同日记/画板内父检查点始终排在子检查点之前，且保持既定逻辑顺序。"""
    if len(items) <= 1:
        return items
    by_id = {item["ckpt_id"]: item for item in items}
    emitted: set[str] = set()
    ordered: list[dict[str, Any]] = []
    remaining = list(items)
    while remaining:
        progressed: list[dict[str, Any]] = []
        next_remaining: list[dict[str, Any]] = []
        for item in remaining:
            pid = item.get("parent_ckpt_id")
            if not pid or pid in emitted or pid not in by_id:
                progressed.append(item)
                emitted.add(item["ckpt_id"])
            else:
                next_remaining.append(item)
        if not progressed:
            ordered.extend(next_remaining)
            break
        ordered.extend(progressed)
        remaining = next_remaining
    return ordered


_DELTA_KIND_PRIORITY: dict[str, int] = {
    "option": 1,
    "conclusion": 2,
    "formula": 3,
    "issue": 4,
    "action": 5,
    "pro": 6,
    "con": 7,
    "fact": 8,
    "source": 9,
    "ghost_question": 10,
}

_CKPT_DIGEST_CACHE_LOCK = threading.Lock()
_CKPT_DIGEST_CACHE: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_CKPT_PAIR_DELTA_CACHE: OrderedDict[tuple[str, str, str, str], dict[str, Any]] = OrderedDict()
_CKPT_PAYLOAD_CACHE: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_ATLAS_CKPT_CACHE: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_SEARCH_CKPT_NODE_CACHE: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
_BOARD_TIP_COUNT_CACHE: OrderedDict[tuple[str, str], tuple[str, int]] = OrderedDict()
_CKPT_DIGEST_CACHE_MAX = 2048
_CKPT_PAIR_DELTA_CACHE_MAX = 4096
_CKPT_PAYLOAD_CACHE_MAX = 1536
_ATLAS_CKPT_CACHE_MAX = 2048
_SEARCH_CKPT_NODE_CACHE_MAX = 2048


def _fast_parse_json_list(raw: Any) -> list[Any]:
    if not raw or raw == "[]":
        return []
    parsed = json.loads(raw) if isinstance(raw, str) else raw
    return list(parsed) if isinstance(parsed, list) else []


def _fast_parse_json_obj(raw: Any) -> dict[str, Any]:
    if not raw or raw == "{}":
        return {}
    parsed = json.loads(raw) if isinstance(raw, str) else raw
    return dict(parsed) if isinstance(parsed, dict) else {}


def _clone_cached_graph(graph: dict[str, Any]) -> dict[str, Any]:
    cloned_nodes: list[dict[str, Any]] = []
    for n in graph.get("nodes") or ():
        nd = dict(n)
        ev = nd.get("evidence")
        if isinstance(ev, dict):
            nd["evidence"] = dict(ev)
        refs = nd.get("ref_doc_ids")
        if isinstance(refs, list):
            nd["ref_doc_ids"] = list(refs)
        cloned_nodes.append(nd)
    cloned_edges = [dict(e) for e in (graph.get("edges") or ())]
    return {"nodes": cloned_nodes, "edges": cloned_edges}


def _db_digest_cache_scope(db: Any) -> str:
    db_path = getattr(db, "path", None) or getattr(db, "_path", None) or ""
    return f"{id(db)}:{db_path}"


def _invalidate_checkpoint_digest_cache(
    db: Any,
    *,
    diary_id: str | None = None,
    ckpt_id: str | None = None,
) -> None:
    scope = _db_digest_cache_scope(db)
    with _CKPT_DIGEST_CACHE_LOCK:
        if ckpt_id is not None:
            _CKPT_DIGEST_CACHE.pop((scope, ckpt_id), None)
            _CKPT_PAYLOAD_CACHE.pop((scope, ckpt_id), None)
            _ATLAS_CKPT_CACHE.pop((scope, ckpt_id), None)
            _SEARCH_CKPT_NODE_CACHE.pop((scope, ckpt_id), None)
            _BOARD_TIP_COUNT_CACHE.pop((scope, ckpt_id), None)
            stale_pairs = [
                k for k in _CKPT_PAIR_DELTA_CACHE
                if k[0] == scope and (k[1] == ckpt_id or k[2] == ckpt_id)
            ]
            for k in stale_pairs:
                _CKPT_PAIR_DELTA_CACHE.pop(k, None)
        elif diary_id is not None:
            stale_digests = [
                k for k, v in _CKPT_DIGEST_CACHE.items()
                if k[0] == scope and v.get("diary_id") == diary_id
            ]
            stale_payloads = [
                k for k, v in _CKPT_PAYLOAD_CACHE.items()
                if k[0] == scope and v.get("diary_id") == diary_id
            ]
            stale_atlas = [
                k for k, v in _ATLAS_CKPT_CACHE.items()
                if k[0] == scope and v.get("diary_id") == diary_id
            ]
            stale_search = [
                k for k, v in _SEARCH_CKPT_NODE_CACHE.items()
                if k[0] == scope and v.get("diary_id") == diary_id
            ]
            stale_tips = [
                k for k, v in _BOARD_TIP_COUNT_CACHE.items()
                if k[0] == scope and v[0] == diary_id
            ]
            stale_ids = (
                {k[1] for k in stale_digests}
                | {k[1] for k in stale_payloads}
                | {k[1] for k in stale_atlas}
                | {k[1] for k in stale_search}
                | {k[1] for k in stale_tips}
            )
            for k in stale_digests:
                _CKPT_DIGEST_CACHE.pop(k, None)
            for k in stale_payloads:
                _CKPT_PAYLOAD_CACHE.pop(k, None)
            for k in stale_atlas:
                _ATLAS_CKPT_CACHE.pop(k, None)
            for k in stale_search:
                _SEARCH_CKPT_NODE_CACHE.pop(k, None)
            for k in stale_tips:
                _BOARD_TIP_COUNT_CACHE.pop(k, None)
            if stale_ids:
                stale_pairs = [
                    k for k in _CKPT_PAIR_DELTA_CACHE
                    if k[0] == scope and (k[1] in stale_ids or k[2] in stale_ids)
                ]
                for k in stale_pairs:
                    _CKPT_PAIR_DELTA_CACHE.pop(k, None)


def _truncate_delta_snippet(raw: str, max_chars: int = 108) -> str:
    normalized = " ".join((raw or "").split())
    if len(normalized) <= max_chars:
        return normalized
    return f"{normalized[: max(1, max_chars - 1)].rstrip()}…"


def _compute_body_text_diff_summary(
    prev_body: str,
    curr_body: str,
    max_chars: int = 108,
) -> tuple[str, str]:
    if curr_body == prev_body:
        return ("unchanged", "")
    min_len = min(len(prev_body), len(curr_body))
    prefix = 0
    while prefix < min_len and prev_body[prefix] == curr_body[prefix]:
        prefix += 1
    suffix = 0
    max_suffix = min_len - prefix
    while (
        suffix < max_suffix
        and prev_body[len(prev_body) - 1 - suffix] == curr_body[len(curr_body) - 1 - suffix]
    ):
        suffix += 1
    inserted = curr_body[prefix : len(curr_body) - suffix].strip()
    removed = prev_body[prefix : len(prev_body) - suffix].strip()
    if inserted:
        return ("modified" if removed else "added", _truncate_delta_snippet(inserted, max_chars))
    if removed:
        return ("deleted", _truncate_delta_snippet(removed, max_chars))
    return ("unchanged", "")


def _build_checkpoint_digest_entry(
    diary_id: str,
    raw_body: Any,
    raw_graph_json: Any,
) -> dict[str, Any]:
    body_str = str(raw_body or "")
    parsed: Any = None
    if isinstance(raw_graph_json, str) and raw_graph_json:
        try:
            parsed = json.loads(raw_graph_json)
        except (TypeError, ValueError):
            parsed = None
    elif isinstance(raw_graph_json, dict):
        parsed = raw_graph_json

    raw_nodes = parsed.get("nodes") if isinstance(parsed, dict) else None
    raw_edges = parsed.get("edges") if isinstance(parsed, dict) else None
    node_list = raw_nodes if isinstance(raw_nodes, list) else []
    edge_list = raw_edges if isinstance(raw_edges, list) else []

    node_sigs: dict[str, tuple[str, str, str, str, str, str, str]] = {}
    node_order: list[str] = []
    for item in node_list:
        if not isinstance(item, dict):
            continue
        nid = str(item.get("id") or "").strip()
        if not nid or nid in node_sigs:
            continue
        kind = str(item.get("kind") or "fact").strip() or "fact"
        label = str(item.get("label") or "").strip()
        tag = str(item.get("tag") or "").strip()
        icon = str(item.get("icon") or "").strip()
        stage = str(item.get("stage") or "committed").strip() or "committed"
        latex = str(item.get("latex") or "").strip()
        parent_id = str(item.get("parent_id") or "").strip()
        node_sigs[nid] = (kind, label, tag, icon, stage, latex, parent_id)
        node_order.append(nid)

    edge_count = sum(1 for e in edge_list if isinstance(e, dict))
    return {
        "diary_id": diary_id,
        "node_count": len(node_order),
        "edge_count": edge_count,
        "body_text": body_str,
        "node_sigs": node_sigs,
        "node_order": node_order,
    }


def _compute_checkpoint_delta_summary_from_digests(
    curr_digest: dict[str, Any],
    parent_digest: dict[str, Any] | None,
    focus_node_id: str | None,
) -> dict[str, Any]:
    curr_sigs: dict[str, tuple[str, str, str, str, str, str, str]] = curr_digest["node_sigs"]
    curr_order: list[str] = curr_digest["node_order"]
    parent_sigs: dict[str, tuple[str, str, str, str, str, str, str]] = (
        parent_digest["node_sigs"] if parent_digest is not None else {}
    )

    added_ids: list[str] = []
    updated_ids: list[str] = []
    reparented_count = 0

    for nid in curr_order:
        sig = curr_sigs[nid]
        prev = parent_sigs.get(nid)
        if prev is None:
            added_ids.append(nid)
        else:
            content_changed = (
                prev[0] != sig[0]
                or prev[1] != sig[1]
                or prev[2] != sig[2]
                or prev[3] != sig[3]
                or prev[4] != sig[4]
                or prev[5] != sig[5]
            )
            parent_changed = prev[6] != sig[6]
            if parent_changed:
                reparented_count += 1
            if content_changed or parent_changed:
                updated_ids.append(nid)

    removed_count = sum(1 for pid in parent_sigs if pid not in curr_sigs)

    def _sort_key(nid: str) -> tuple[int, int, int]:
        kind, _label, _tag, _icon, stage, _latex, _pid = curr_sigs[nid]
        is_focus = 0 if (focus_node_id and nid == focus_node_id) else 1
        is_committed = 0 if stage != "candidate" else 1
        return (is_focus, is_committed, _DELTA_KIND_PRIORITY.get(kind, 99))

    added_sorted = sorted(added_ids, key=_sort_key)
    updated_sorted = sorted(updated_ids, key=_sort_key)

    def _to_digest_node(nid: str) -> dict[str, Any]:
        kind, label, tag, icon, stage, _latex, _pid = curr_sigs[nid]
        out: dict[str, Any] = {
            "id": nid,
            "kind": kind,
            "label": label[:96],
        }
        if tag:
            out["tag"] = tag[:32]
        if icon:
            out["icon"] = icon[:16]
        if stage:
            out["stage"] = stage
        return out

    curr_body = str(curr_digest.get("body_text") or "")
    if parent_digest is not None:
        prev_body = str(parent_digest.get("body_text") or "")
        text_kind, text_snippet = _compute_body_text_diff_summary(prev_body, curr_body, 108)
    else:
        trimmed = curr_body.strip()
        text_kind = "added" if trimmed else "unchanged"
        text_snippet = _truncate_delta_snippet(curr_body, 108) if trimmed else ""

    return {
        "added_count": len(added_ids),
        "updated_count": len(updated_ids),
        "removed_count": removed_count,
        "reparented_count": reparented_count,
        "added_nodes": [_to_digest_node(nid) for nid in added_sorted[:4]],
        "updated_nodes": [_to_digest_node(nid) for nid in updated_sorted[:4]],
        "text_diff_kind": text_kind,
        "text_snippet": text_snippet,
    }


def _row_to_checkpoint_summary(
    row: Any,
    *,
    node_count: int = 0,
    edge_count: int = 0,
    delta_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    keys = row.keys() if hasattr(row, "keys") else ()
    raw_prefix_pinned = row["prefix_pinned_rag_json"] if "prefix_pinned_rag_json" in keys else None
    body_preview = row["body_preview"] if "body_preview" in keys else _board_preview(str(row["diary_body_snapshot"] or ""))
    resolved_nodes = int(row["node_count"] or 0) if "node_count" in keys else int(node_count)
    resolved_edges = int(row["edge_count"] or 0) if "edge_count" in keys else int(edge_count)
    return {
        "ckpt_id": row["ckpt_id"],
        "diary_id": row["diary_id"],
        "parent_ckpt_id": row["parent_ckpt_id"],
        "branch_name": row["branch_name"],
        "status": row["status"],
        "diary_body_snapshot": "",
        "body_preview": _board_preview(str(body_preview or "")),
        "graph": {"nodes": [], "edges": []},
        "summary_only": True,
        "node_count": resolved_nodes,
        "edge_count": resolved_edges,
        "delta_summary": delta_summary,
        "pinned_rag": _fast_parse_json_list(row["pinned_rag_json"]),
        "prefix_pinned_rag": _fast_parse_json_list(raw_prefix_pinned) if raw_prefix_pinned is not None else None,
        "archive_note": row["archive_note"],
        "metrics": _fast_parse_json_obj(row["metrics_json"]),
        "profile_snapshot": row["profile_snapshot"] if "profile_snapshot" in keys else None,
        "trigger_kind": row["trigger_kind"] if "trigger_kind" in keys and row["trigger_kind"] else "text_milestone",
        "focus_node_id": row["focus_node_id"] if "focus_node_id" in keys else None,
        "created_at": row["created_at"],
    }


def _build_search_checkpoint_nodes_entry(diary_id: str, raw_graph_json: Any) -> dict[str, Any]:
    """将不可变活跃末端检查点的 graph_json 一次性解码为紧凑内存检索元组（避免重复溢出页读取与 JSON 反序列化）。"""
    try:
        parsed = json.loads(raw_graph_json or "{}") if isinstance(raw_graph_json, str) else raw_graph_json
    except (TypeError, ValueError):
        parsed = {}
    raw_nodes = parsed.get("nodes") if isinstance(parsed, dict) and isinstance(parsed.get("nodes"), list) else []
    records: list[tuple[str, str, str, str, str, str, str, str | None, tuple[str, ...], str]] = []
    for nd in raw_nodes:
        if not isinstance(nd, dict):
            continue
        nid = str(nd.get("id") or "").strip()
        label = str(nd.get("label") or "").strip()
        if not nid or not label:
            continue
        kind = str(nd.get("kind") or "fact").strip()
        tag = str(nd.get("tag") or "").strip()
        icon = str(nd.get("icon") or "").strip()
        note = str(nd.get("note") or "").strip()
        latex = str(nd.get("latex") or "").strip()
        raw_ds = nd.get("dev_status")
        dev_status = str(raw_ds).strip() if isinstance(raw_ds, str) and raw_ds in VALID_DEV_STATUSES else None
        raw_refs = nd.get("ref_doc_ids")
        ref_ids = (
            tuple(str(r).strip() for r in raw_refs if isinstance(r, str) and str(r).strip())
            if isinstance(raw_refs, list)
            else ()
        )
        haystack_lower = f"{label}\n{tag}\n{note}\n{latex}\n{dev_status or ''}".lower()
        records.append((nid, kind, tag, icon, label, note, latex, dev_status, ref_ids, haystack_lower))
    return {"diary_id": diary_id, "nodes": tuple(records)}


def query_workspace_cards_and_boards(
    db: Any,
    *,
    like_pat: str,
    raw_json_like_pat: str,
    include_cards: bool,
    include_boards: bool,
    card_limit: int,
    board_limit: int,
    needle_lower: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """标量窗口函数定位活跃末端 ckpt_id + 不可变检查点 LRU 索引检索全工作区语义卡片与思考画板。"""
    card_items: list[dict[str, Any]] = []
    board_items: list[dict[str, Any]] = []

    resolved_needle = (needle_lower or "").strip().lower()
    if not resolved_needle:
        stripped = like_pat[1:-1] if len(like_pat) >= 2 and like_pat.startswith("%") and like_pat.endswith("%") else like_pat
        resolved_needle = (
            stripped.replace("\\%", "%").replace("\\_", "_").replace("\\\\", "\\").lower()
        )

    scope = _db_digest_cache_scope(db)
    snap_ctx = db.read_snapshot() if hasattr(db, "read_snapshot") else db._lock

    with snap_ctx:
        if include_cards and card_limit > 0 and resolved_needle:
            has_seq = _has_logical_seq_column(db._conn)
            seq_clause = "tc.logical_seq DESC," if has_seq else ""
            head_rows = db._conn.execute(
                f"""
                WITH active_parents AS (
                    SELECT DISTINCT diary_id, parent_ckpt_id
                    FROM thought_checkpoints
                    WHERE status = 'active' AND parent_ckpt_id IS NOT NULL
                ),
                ranked_heads AS (
                    SELECT tc.diary_id,
                           tc.ckpt_id,
                           ROW_NUMBER() OVER (
                               PARTITION BY tc.diary_id
                               ORDER BY
                                   CASE WHEN ap.parent_ckpt_id IS NULL THEN 1 ELSE 0 END DESC,
                                   {seq_clause}
                                   tc.created_at DESC,
                                   tc.rowid DESC
                           ) AS rn
                    FROM thought_checkpoints tc
                    LEFT JOIN active_parents ap
                      ON ap.diary_id = tc.diary_id AND ap.parent_ckpt_id = tc.ckpt_id
                    WHERE tc.status = 'active'
                )
                SELECT rh.diary_id,
                       rh.ckpt_id,
                       b.board_id AS matched_board_id,
                       b.title AS board_title,
                       COALESCE(
                           d.diary_date,
                           CASE
                               WHEN b.board_id IS NULL
                                AND rh.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                               THEN substr(rh.diary_id, 7)
                               ELSE NULL
                           END
                       ) AS matched_diary_date,
                       d.withdrawn AS diary_withdrawn
                FROM ranked_heads rh
                LEFT JOIN thinking_boards b ON b.board_id = rh.diary_id
                LEFT JOIN diaries d ON (
                    d.id = rh.diary_id
                    OR (
                        rh.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                        AND d.diary_date = substr(rh.diary_id, 7)
                    )
                )
                WHERE rh.rn = 1
                  AND (
                      b.board_id IS NOT NULL
                      OR (d.id IS NOT NULL AND COALESCE(d.withdrawn, 0) = 0)
                      OR (
                          d.id IS NULL
                          AND b.board_id IS NULL
                          AND rh.diary_id GLOB 'diary-[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
                      )
                  )
                ORDER BY COALESCE(b.updated_at, d.updated_at, rh.diary_id) DESC
                """
            ).fetchall()

            ckpt_ids_needed = [str(r["ckpt_id"]) for r in head_rows]
            with _CKPT_DIGEST_CACHE_LOCK:
                missing_ckpts = [
                    cid for cid in ckpt_ids_needed if (scope, cid) not in _SEARCH_CKPT_NODE_CACHE
                ]

            if missing_ckpts:
                fetched: list[tuple[str, str, Any]] = []
                for start in range(0, len(missing_ckpts), 400):
                    chunk = missing_ckpts[start : start + 400]
                    placeholders = ",".join("?" for _ in chunk)
                    for grow in db._conn.execute(
                        f"SELECT ckpt_id, diary_id, graph_json FROM thought_checkpoints WHERE ckpt_id IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall():
                        fetched.append((str(grow["ckpt_id"]), str(grow["diary_id"]), grow["graph_json"]))
                built_entries = {
                    cid: _build_search_checkpoint_nodes_entry(did, gjson)
                    for cid, did, gjson in fetched
                }
                with _CKPT_DIGEST_CACHE_LOCK:
                    for cid, entry in built_entries.items():
                        key = (scope, cid)
                        _SEARCH_CKPT_NODE_CACHE.pop(key, None)
                        _SEARCH_CKPT_NODE_CACHE[key] = entry
                        while len(_SEARCH_CKPT_NODE_CACHE) > _SEARCH_CKPT_NODE_CACHE_MAX:
                            _SEARCH_CKPT_NODE_CACHE.popitem(last=False)

            cached_by_ckpt: dict[str, dict[str, Any]] = {}
            with _CKPT_DIGEST_CACHE_LOCK:
                for cid in ckpt_ids_needed:
                    key = (scope, cid)
                    entry = _SEARCH_CKPT_NODE_CACHE.get(key)
                    if entry is not None:
                        _SEARCH_CKPT_NODE_CACHE.move_to_end(key)
                        cached_by_ckpt[cid] = entry

            for hrow in head_rows:
                if len(card_items) >= card_limit:
                    break
                cid = str(hrow["ckpt_id"])
                entry = cached_by_ckpt.get(cid)
                if entry is None:
                    continue
                for (
                    nid,
                    nkind,
                    ntag,
                    nicon,
                    nlabel,
                    nnote,
                    nlatex,
                    ndev,
                    nrefs,
                    haystack,
                ) in entry["nodes"]:
                    if resolved_needle in haystack:
                        card_items.append(
                            {
                                "diary_id": str(hrow["diary_id"]),
                                "matched_board_id": hrow["matched_board_id"],
                                "board_title": hrow["board_title"],
                                "matched_diary_date": hrow["matched_diary_date"],
                                "diary_withdrawn": hrow["diary_withdrawn"],
                                "node_id": nid,
                                "node_kind": nkind,
                                "node_tag": ntag or None,
                                "node_icon": nicon or None,
                                "node_label": nlabel,
                                "node_note": nnote or None,
                                "node_latex": nlatex or None,
                                "node_dev_status": ndev,
                                "node_ref_doc_ids": list(nrefs),
                            }
                        )
                        if len(card_items) >= card_limit:
                            break

        if include_boards and board_limit > 0:
            board_rows = db._conn.execute(
                """
                SELECT board_id, title, substr(body, 1, 400) AS body_head
                FROM thinking_boards
                WHERE LOWER(title) LIKE LOWER(?) ESCAPE '\\'
                   OR LOWER(body) LIKE LOWER(?) ESCAPE '\\'
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (like_pat, like_pat, board_limit),
            ).fetchall()
            board_items = [dict(r) for r in board_rows]

    return card_items, board_items


_ATLAS_DEFAULT_TAG_STOPWORDS: frozenset[str] = frozenset(
    {
        "事实",
        "问题",
        "核心问题",
        "子问题",
        "结论",
        "核心结论",
        "方案",
        "备选方案",
        "优势",
        "正向论据",
        "风险",
        "反方论据",
        "公式",
        "数学公式",
        "行动",
        "下一步",
        "追问",
        "文献",
        "参考文献",
        "参考",
        "候选",
        "推理",
        "思考",
        "笔记",
        "总结",
        "思考画板",
        "未命名思考画板",
        "未命名画板",
        "日记图谱",
        "问题分析",
        "方案对比",
        "学习笔记",
        "fact",
        "issue",
        "conclusion",
        "option",
        "pro",
        "con",
        "formula",
        "action",
        "source",
        "ghost_question",
    }
)

_ATLAS_EN_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "under",
        "when",
        "where",
        "what",
        "which",
        "while",
        "have",
        "has",
        "had",
        "will",
        "would",
        "could",
        "should",
        "true",
        "false",
        "null",
        "none",
        "todo",
        "note",
        "test",
        "data",
        "item",
        "list",
        "node",
        "nodes",
        "card",
        "cards",
        "board",
        "boards",
        "graph",
        "diary",
        "http",
        "https",
        "json",
        "text",
        "file",
        "line",
        "code",
        "step",
        "mode",
        "type",
        "kind",
        "frac",
        "sqrt",
        "left",
        "right",
        "cdot",
        "times",
        "sum",
        "prod",
        "int",
        "alpha",
        "beta",
        "gamma",
        "delta",
        "theta",
        "lambda",
        "sigma",
        "omega",
        "begin",
        "end",
        "mathrm",
        "mathbf",
        "mathcal",
    }
)

_ATLAS_BRACKET_CONCEPT_RE = re.compile(
    r"`([^`\n]{2,28})`|《([^》\n]{2,28})》|「([^」\n]{2,28})」|\[\[([^\]\n]{2,28})\]\]|#([A-Za-z0-9_\u4e00-\u9fff-]{2,24})"
)
_ATLAS_EN_TERM_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_+.-]{2,25})\b")
_ATLAS_ID_NOISE_RE = re.compile(
    r"^(?:board|ckpt|diary|doc|batch|node|edge|cell|run|case|item|rev|bind)-[0-9a-z_-]+$|^[nv]\d+$|^[0-9a-f]{8,}$",
    re.IGNORECASE,
)
_ATLAS_CJK_TITLE_SPLIT_RE = re.compile(
    r"[：:、，,。；;！？!?·/|—\-()\uff08\uff09\[\]【】《》「」\s]+|(?:与|及|和|的|之|在|从|对|向|关于|基于|面向)"
)
_ATLAS_PURE_CJK_RE = re.compile(r"^[\u4e00-\u9fff]{3,10}$")
_ATLAS_ISO_DIARY_KEY_RE = re.compile(r"^diary-(\d{4}-\d{2}-\d{2})$")
_ATLAS_PORTAL_CHILD_RE = re.compile(r"\[↗\s*子画板\s+board:(board-[A-Za-z0-9_-]{4,64})\]")
_ATLAS_PORTAL_SOURCE_RE = re.compile(r"\[portal:source=([A-Za-z0-9_:-]{4,80})")


def _normalize_atlas_concept_token(raw: str) -> tuple[str, str] | None:
    clean = " ".join((raw or "").strip().split()).strip(".,;:!?()[]{}'\"/\\")
    if len(clean) < 2 or len(clean) > 28:
        return None
    lower = clean.lower()
    if lower in _ATLAS_DEFAULT_TAG_STOPWORDS or clean in _ATLAS_DEFAULT_TAG_STOPWORDS:
        return None
    if lower in _ATLAS_EN_STOPWORDS:
        return None
    if _ATLAS_ID_NOISE_RE.match(clean):
        return None
    if clean.isdigit():
        return None
    return (lower, clean)


def _accumulate_text_concepts(
    text: str,
    scores: dict[str, float],
    display_by_norm: dict[str, str],
    *,
    bracket_weight: float = 2.2,
    term_weight: float = 1.2,
) -> None:
    if not text:
        return
    for match in _ATLAS_BRACKET_CONCEPT_RE.finditer(text):
        token = next((g for g in match.groups() if g), "")
        normed = _normalize_atlas_concept_token(token)
        if normed is not None:
            nk, disp = normed
            scores[nk] = scores.get(nk, 0.0) + bracket_weight
            display_by_norm.setdefault(nk, disp)
    for match in _ATLAS_EN_TERM_RE.finditer(text):
        normed = _normalize_atlas_concept_token(match.group(1))
        if normed is not None:
            nk, disp = normed
            scores[nk] = scores.get(nk, 0.0) + term_weight
            # 优先保留含大写字母的专有名词写法（如 RadixAttention / SGLang）
            prev = display_by_norm.get(nk)
            if prev is None or (any(c.isupper() for c in disp) and not any(c.isupper() for c in prev)):
                display_by_norm[nk] = disp


def _extract_title_cjk_phrases(title: str) -> list[tuple[str, str]]:
    if not title:
        return []
    out: list[tuple[str, str]] = []
    for part in _ATLAS_CJK_TITLE_SPLIT_RE.split(title):
        cand = part.strip()
        if not _ATLAS_PURE_CJK_RE.match(cand):
            continue
        normed = _normalize_atlas_concept_token(cand)
        if normed is not None:
            out.append(normed)
    return out


def _build_atlas_checkpoint_digest(
    diary_id: str,
    raw_graph_json: Any,
) -> dict[str, Any]:
    """对不可变检查点快照执行单遍 O(V+E) 拓扑摘要，提取结论/公式/未闭环问题、内联文献与领域概念。"""
    parsed: Any = None
    if isinstance(raw_graph_json, str) and raw_graph_json:
        try:
            parsed = json.loads(raw_graph_json)
        except (TypeError, ValueError):
            parsed = None
    elif isinstance(raw_graph_json, dict):
        parsed = raw_graph_json

    raw_nodes = parsed.get("nodes") if isinstance(parsed, dict) else None
    raw_edges = parsed.get("edges") if isinstance(parsed, dict) else None
    node_list = raw_nodes if isinstance(raw_nodes, list) else []
    edge_list = raw_edges if isinstance(raw_edges, list) else []

    active_nodes: list[dict[str, Any]] = []
    node_by_id: dict[str, dict[str, Any]] = {}
    downstream: dict[str, list[str]] = {}
    inline_doc_nodes: dict[str, list[str]] = {}

    conclusion_count = 0
    formula_count = 0
    issue_count = 0
    source_count = 0
    candidate_count = 0

    concept_scores: dict[str, float] = {}
    concept_display: dict[str, str] = {}
    portal_targets: set[str] = set()

    for raw_item in node_list:
        if not isinstance(raw_item, dict):
            continue
        nid = str(raw_item.get("id") or "").strip()
        if not nid or nid in node_by_id:
            continue
        stage = str(raw_item.get("stage") or "committed").strip() or "committed"
        if stage == "dismissed":
            continue
        kind = str(raw_item.get("kind") or "fact").strip() or "fact"
        label = " ".join(str(raw_item.get("label") or "").split())
        tag = " ".join(str(raw_item.get("tag") or "").split())
        latex = " ".join(str(raw_item.get("latex") or "").split())
        note_raw = str(raw_item.get("note") or "")
        parent_id = str(raw_item.get("parent_id") or "").strip()

        for m_child in _ATLAS_PORTAL_CHILD_RE.finditer(note_raw):
            portal_targets.add(m_child.group(1))
        for m_src in _ATLAS_PORTAL_SOURCE_RE.finditer(note_raw):
            portal_targets.add(m_src.group(1))

        item_norm = {
            "id": nid,
            "kind": kind,
            "stage": stage,
            "label": label,
            "tag": tag,
            "latex": latex,
            "parent_id": parent_id,
        }
        node_by_id[nid] = item_norm
        active_nodes.append(item_norm)
        if parent_id:
            downstream.setdefault(parent_id, []).append(nid)

        if stage == "candidate":
            candidate_count += 1
        else:
            if kind == "conclusion":
                conclusion_count += 1
            elif kind == "formula":
                formula_count += 1
            elif kind == "issue":
                issue_count += 1
            elif kind == "source":
                source_count += 1

        if latex and kind != "formula" and stage != "candidate":
            formula_count += 1

        # 收集节点内联的参考文献 ID（与 thinking_node_references 表绑定互补）
        raw_refs = raw_item.get("ref_doc_ids")
        if isinstance(raw_refs, list):
            for rdoc in raw_refs:
                doc_id = str(rdoc or "").strip()
                if doc_id:
                    bucket = inline_doc_nodes.setdefault(doc_id, [])
                    if nid not in bucket:
                        bucket.append(nid)
        single_doc = str(raw_item.get("doc_id") or "").strip()
        if single_doc:
            bucket = inline_doc_nodes.setdefault(single_doc, [])
            if nid not in bucket:
                bucket.append(nid)

        # 提取节点领域概念（自定义 tag 权重最高，其次为核心语义卡里的专有技术术语）
        if tag:
            normed_tag = _normalize_atlas_concept_token(tag)
            if normed_tag is not None:
                nk, disp = normed_tag
                concept_scores[nk] = concept_scores.get(nk, 0.0) + 3.2
                concept_display.setdefault(nk, disp)
        if kind in ("issue", "conclusion", "option", "formula", "fact", "action"):
            weight_mul = 1.25 if kind in ("issue", "conclusion", "formula", "option") else 0.85
            _accumulate_text_concepts(
                label,
                concept_scores,
                concept_display,
                bracket_weight=2.2 * weight_mul,
                term_weight=1.15 * weight_mul,
            )

    valid_edge_count = 0
    for edge in edge_list:
        if not isinstance(edge, dict):
            continue
        src = str(edge.get("from") or edge.get("source") or "").strip()
        dst = str(edge.get("to") or edge.get("target") or "").strip()
        if src in node_by_id and dst in node_by_id:
            valid_edge_count += 1
            if src != dst:
                downstream.setdefault(src, []).append(dst)

    # 判定每个已确认 issue 是否已闭环（其下游子树/支持链中是否存在已确认的 conclusion 或 action）
    open_issue_ids: set[str] = set()
    for item in active_nodes:
        if item["stage"] == "candidate" or item["kind"] != "issue":
            continue
        start_id = item["id"]
        visited: set[str] = {start_id}
        queue: list[str] = list(downstream.get(start_id, ()))
        resolved = False
        while queue:
            curr_id = queue.pop()
            if curr_id in visited:
                continue
            visited.add(curr_id)
            curr_node = node_by_id.get(curr_id)
            if curr_node is None:
                continue
            if curr_node["stage"] != "candidate" and curr_node["kind"] in ("conclusion", "action"):
                resolved = True
                break
            for nxt in downstream.get(curr_id, ()):
                if nxt not in visited:
                    queue.append(nxt)
        if not resolved:
            open_issue_ids.add(start_id)

    def _highlight_priority(item: dict[str, Any]) -> tuple[int, int]:
        nid = item["id"]
        kind = item["kind"]
        is_cand = 1 if item["stage"] == "candidate" else 0
        if nid in open_issue_ids:
            rank = 0
        elif kind == "conclusion":
            rank = 1
        elif kind == "formula" or item["latex"]:
            rank = 2
        elif kind == "action":
            rank = 3
        elif kind == "option":
            rank = 4
        elif kind == "issue":
            rank = 5
        else:
            rank = 9
        return (is_cand, rank)

    highlight_candidates = [
        item
        for item in active_nodes
        if item["label"]
        and (
            item["id"] in open_issue_ids
            or item["kind"] in ("conclusion", "formula", "action", "option", "issue")
            or bool(item["latex"])
        )
    ]
    highlight_candidates.sort(key=_highlight_priority)

    highlights: list[dict[str, Any]] = []
    for item in highlight_candidates[:8]:
        highlights.append(
            {
                "node_id": item["id"],
                "kind": item["kind"],
                "label": item["label"][:140],
                "tag": item["tag"][:32] if item["tag"] else None,
                "latex": item["latex"][:140] if item["latex"] else None,
                "is_open_issue": item["id"] in open_issue_ids,
            }
        )

    node_meta_by_id: dict[str, tuple[str, str]] = {
        item["id"]: (item["kind"], item["label"][:110])
        for item in active_nodes
    }

    ranked_concepts = sorted(
        concept_scores.items(),
        key=lambda kv: (-kv[1], kv[0]),
    )[:16]
    concept_pairs = [
        (nk, concept_display.get(nk, nk), round(score, 3))
        for nk, score in ranked_concepts
    ]

    return {
        "diary_id": diary_id,
        "node_count": len(active_nodes),
        "edge_count": valid_edge_count,
        "conclusion_count": conclusion_count,
        "formula_count": formula_count,
        "issue_count": issue_count,
        "open_issue_count": len(open_issue_ids),
        "source_count": source_count,
        "candidate_count": candidate_count,
        "highlights": highlights,
        "inline_doc_nodes": inline_doc_nodes,
        "node_meta_by_id": node_meta_by_id,
        "concept_pairs": concept_pairs,
        "portal_targets": tuple(sorted(portal_targets)),
        "corpus_sample": " ".join(
            f"{item['tag']} {item['label']}" for item in active_nodes[:80]
        )[:2400],
    }


def build_workspace_knowledge_atlas(
    db: Any,
    *,
    include_archived: bool = False,
    include_diaries: bool = True,
    limit: int = 120,
) -> dict[str, Any]:
    """单次只读快照构建全工作区跨画板宏观知识谱系、共引文献网络与高特异度概念桥接。

    性能与隔离不变量：
    1. 全程运行于 ``db.read_snapshot()`` 只读快照，零数据库写入、零模型调用、零个人数据集污染；
    2. 窗口函数单扫 ``thought_checkpoints`` 标量列定位每个画板/日记的活跃末端 ``ckpt_id``，
       命中 ``_ATLAS_CKPT_CACHE`` 时零 ``graph_json`` 溢出页读取与零 JSON 反序列化；
    3. 跨画板桥接边权重综合共享文献共引（权重 3.0）与逆文档频率概念重叠（IDF 加权），确定性无抖动。
    """
    max_hubs = max(1, min(int(limit), 240))
    scope = _db_digest_cache_scope(db)

    with db.read_snapshot():
        has_seq = _has_logical_seq_column(db._conn)
        seq_clause = "tc.logical_seq DESC," if has_seq else ""
        active_head_rows = db._conn.execute(
            f"""
            WITH active_parents AS (
                SELECT DISTINCT diary_id, parent_ckpt_id
                FROM thought_checkpoints
                WHERE status = 'active' AND parent_ckpt_id IS NOT NULL
            ),
            ranked_active AS (
                SELECT tc.diary_id,
                       tc.ckpt_id,
                       tc.created_at,
                       ROW_NUMBER() OVER (
                           PARTITION BY tc.diary_id
                           ORDER BY
                               CASE WHEN ap.parent_ckpt_id IS NULL THEN 1 ELSE 0 END DESC,
                               {seq_clause}
                               tc.created_at DESC,
                               tc.rowid DESC
                       ) AS rn
                FROM thought_checkpoints tc
                LEFT JOIN active_parents ap
                  ON ap.diary_id = tc.diary_id AND ap.parent_ckpt_id = tc.ckpt_id
                WHERE tc.status = 'active'
            )
            SELECT diary_id, ckpt_id, created_at
            FROM ranked_active
            WHERE rn = 1
            """
        ).fetchall()
        active_head_by_key: dict[str, tuple[str, str]] = {
            str(r["diary_id"]): (str(r["ckpt_id"]), str(r["created_at"] or ""))
            for r in active_head_rows
        }

        board_sql = """
            SELECT board_id, title, substr(body, 1, 200) AS body_head, archived_at, updated_at
            FROM thinking_boards
        """
        if not include_archived:
            board_sql += " WHERE archived_at IS NULL"
        board_sql += " ORDER BY updated_at DESC, rowid DESC"
        board_rows = db._conn.execute(board_sql).fetchall()

        diary_rows: list[Any] = []
        withdrawn_dates: set[str] = set()
        if include_diaries:
            diary_rows = db._conn.execute(
                """
                SELECT d.id,
                       d.diary_date,
                       substr(d.content, 1, 200) AS content_head,
                       COALESCE(d.withdrawn, 0) AS withdrawn,
                       ds.archived_at AS archived_at,
                       d.updated_at
                FROM diaries d
                LEFT JOIN diary_states ds ON ds.diary_id = d.id
                ORDER BY d.diary_date DESC
                """
            ).fetchall()
            for drow in diary_rows:
                if int(drow["withdrawn"] or 0) != 0:
                    withdrawn_dates.add(str(drow["diary_date"]))

        raw_hubs: list[dict[str, Any]] = []
        seen_diary_dates: set[str] = set()

        for brow in board_rows:
            bid = str(brow["board_id"])
            head = active_head_by_key.get(bid)
            raw_hubs.append(
                {
                    "hub_id": bid,
                    "hub_kind": "board",
                    "board_id": bid,
                    "diary_date": None,
                    "title": str(brow["title"] or DEFAULT_BOARD_TITLE),
                    "preview": _board_preview(str(brow["body_head"] or "")),
                    "archived": bool(brow["archived_at"]),
                    "updated_at": str(brow["updated_at"] or ""),
                    "latest_ckpt_id": head[0] if head else None,
                    "graph_keys": (bid,),
                }
            )

        if include_diaries:
            for drow in diary_rows:
                if int(drow["withdrawn"] or 0) != 0:
                    continue
                if not include_archived and drow["archived_at"]:
                    seen_diary_dates.add(str(drow["diary_date"]))
                    continue
                ddate = str(drow["diary_date"])
                did = str(drow["id"])
                seen_diary_dates.add(ddate)
                date_key = f"diary-{ddate}"
                cand_heads: list[tuple[str, str]] = []
                if date_key in active_head_by_key:
                    cand_heads.append(active_head_by_key[date_key])
                if did != date_key and did in active_head_by_key:
                    cand_heads.append(active_head_by_key[did])
                if not cand_heads:
                    continue
                best_ckpt_id, best_ts = max(cand_heads, key=lambda pair: pair[1])
                raw_hubs.append(
                    {
                        "hub_id": f"diary:{ddate}",
                        "hub_kind": "diary",
                        "board_id": None,
                        "diary_date": ddate,
                        "title": f"{ddate} 日记图谱",
                        "preview": _board_preview(str(drow["content_head"] or "")),
                        "archived": bool(drow["archived_at"]),
                        "updated_at": str(drow["updated_at"] or best_ts or ddate),
                        "latest_ckpt_id": best_ckpt_id,
                        "graph_keys": (date_key, did) if did != date_key else (date_key,),
                    }
                )

            # 兼顾尚未提交正文、但已在当日画布上建立思考检查点的 diary-YYYY-MM-DD 草稿图谱
            for gkey, (ckpt_id, ckpt_ts) in active_head_by_key.items():
                m = _ATLAS_ISO_DIARY_KEY_RE.match(gkey)
                if not m:
                    continue
                ddate = m.group(1)
                if ddate in seen_diary_dates or ddate in withdrawn_dates:
                    continue
                seen_diary_dates.add(ddate)
                raw_hubs.append(
                    {
                        "hub_id": f"diary:{ddate}",
                        "hub_kind": "diary",
                        "board_id": None,
                        "diary_date": ddate,
                        "title": f"{ddate} 日记图谱",
                        "preview": "",
                        "archived": False,
                        "updated_at": ckpt_ts or ddate,
                        "latest_ckpt_id": ckpt_id,
                        "graph_keys": (gkey,),
                    }
                )

        raw_hubs.sort(key=lambda h: h["updated_at"], reverse=True)
        selected_hubs = raw_hubs[:max_hubs]

        ckpt_ids_needed = [
            str(h["latest_ckpt_id"])
            for h in selected_hubs
            if h["latest_ckpt_id"]
        ]
        with _CKPT_DIGEST_CACHE_LOCK:
            missing_ckpts = [
                cid for cid in ckpt_ids_needed if (scope, cid) not in _ATLAS_CKPT_CACHE
            ]

        fetched_graphs: list[tuple[str, str, Any]] = []
        if missing_ckpts:
            for start in range(0, len(missing_ckpts), 400):
                chunk = missing_ckpts[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = db._conn.execute(
                    f"""
                    SELECT ckpt_id, diary_id, graph_json
                    FROM thought_checkpoints
                    WHERE ckpt_id IN ({placeholders})
                    """,
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    fetched_graphs.append(
                        (str(r["ckpt_id"]), str(r["diary_id"]), r["graph_json"])
                    )

        if fetched_graphs:
            built = {
                cid: _build_atlas_checkpoint_digest(did, raw_json)
                for cid, did, raw_json in fetched_graphs
            }
            with _CKPT_DIGEST_CACHE_LOCK:
                for cid, entry in built.items():
                    key = (scope, cid)
                    _ATLAS_CKPT_CACHE.pop(key, None)
                    _ATLAS_CKPT_CACHE[key] = entry
                    while len(_ATLAS_CKPT_CACHE) > _ATLAS_CKPT_CACHE_MAX:
                        _ATLAS_CKPT_CACHE.popitem(last=False)

        digests_by_ckpt: dict[str, dict[str, Any]] = {}
        with _CKPT_DIGEST_CACHE_LOCK:
            for cid in ckpt_ids_needed:
                key = (scope, cid)
                entry = _ATLAS_CKPT_CACHE.get(key)
                if entry is not None:
                    _ATLAS_CKPT_CACHE.move_to_end(key)
                    digests_by_ckpt[cid] = entry

        # 读取选定图谱关联的所有节点文献绑定与文档元数据
        key_to_hub_id: dict[str, str] = {}
        for h in selected_hubs:
            for gk in h["graph_keys"]:
                key_to_hub_id[gk] = h["hub_id"]

        all_graph_keys = list(key_to_hub_id.keys())
        ref_rows: list[Any] = []
        if all_graph_keys:
            for start in range(0, len(all_graph_keys), 400):
                chunk = all_graph_keys[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                ref_rows.extend(
                    db._conn.execute(
                        f"""
                        SELECT r.diary_id,
                               r.node_id,
                               r.doc_id,
                               r.role,
                               r.anchor_quote,
                               d.title AS doc_title,
                               d.source_kind AS source_kind,
                               COALESCE(m.kb_mode, 'context') AS kb_mode
                        FROM thinking_node_references r
                        JOIN inbox_documents d ON d.id = r.doc_id
                        LEFT JOIN knowledge_document_meta m ON m.doc_id = d.id
                        WHERE r.diary_id IN ({placeholders})
                        ORDER BY r.created_at ASC
                        """,
                        tuple(chunk),
                    ).fetchall()
                )

        # 补充仅出现在节点 inline ref_doc_ids 中的收件箱文献元数据
        known_doc_meta: dict[str, dict[str, str]] = {}
        for rr in ref_rows:
            doc_id = str(rr["doc_id"])
            known_doc_meta[doc_id] = {
                "doc_id": doc_id,
                "title": str(rr["doc_title"] or doc_id),
                "source_kind": str(rr["source_kind"] or "paste"),
                "kb_mode": str(rr["kb_mode"] or "context"),
            }

        extra_inline_doc_ids: set[str] = set()
        for h in selected_hubs:
            cid = h["latest_ckpt_id"]
            digest = digests_by_ckpt.get(cid) if cid else None
            if digest:
                for doc_id in digest["inline_doc_nodes"]:
                    if doc_id not in known_doc_meta:
                        extra_inline_doc_ids.add(doc_id)

        if extra_inline_doc_ids:
            extra_list = sorted(extra_inline_doc_ids)
            for start in range(0, len(extra_list), 400):
                chunk = extra_list[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                doc_rows = db._conn.execute(
                    f"""
                    SELECT d.id AS doc_id,
                           d.title AS doc_title,
                           d.source_kind AS source_kind,
                           COALESCE(m.kb_mode, 'context') AS kb_mode
                    FROM inbox_documents d
                    LEFT JOIN knowledge_document_meta m ON m.doc_id = d.id
                    WHERE d.id IN ({placeholders})
                    """,
                    tuple(chunk),
                ).fetchall()
                for dr in doc_rows:
                    doc_id = str(dr["doc_id"])
                    known_doc_meta[doc_id] = {
                        "doc_id": doc_id,
                        "title": str(dr["doc_title"] or doc_id),
                        "source_kind": str(dr["source_kind"] or "paste"),
                        "kb_mode": str(dr["kb_mode"] or "context"),
                    }

    # 快照外纯内存聚合：组装 Hub、共引文献节点与跨画板桥接网络
    empty_digest: dict[str, Any] = {
        "node_count": 0,
        "edge_count": 0,
        "conclusion_count": 0,
        "formula_count": 0,
        "issue_count": 0,
        "open_issue_count": 0,
        "source_count": 0,
        "candidate_count": 0,
        "highlights": [],
        "inline_doc_nodes": {},
        "node_meta_by_id": {},
        "concept_pairs": [],
        "portal_targets": (),
        "corpus_sample": "",
    }

    # 收集全局标题中文领域短语，以便在多张中文画板正文/卡片中交叉识别共享主题
    global_cjk_phrases: dict[str, str] = {}
    for h in selected_hubs:
        for nk, disp in _extract_title_cjk_phrases(h["title"]):
            global_cjk_phrases.setdefault(nk, disp)

    hub_by_id: dict[str, dict[str, Any]] = {}
    hub_doc_citations: dict[str, dict[str, list[tuple[str | None, str | None]]]] = {}
    hub_concepts_map: dict[str, dict[str, str]] = {}
    hub_portals_map: dict[str, set[str]] = {}
    hubs_out: list[dict[str, Any]] = []

    for h in selected_hubs:
        hub_id = h["hub_id"]
        cid = h["latest_ckpt_id"]
        digest = digests_by_ckpt.get(cid, empty_digest) if cid else empty_digest
        # 过滤完全没有语义卡片的空日记（独立思考画板即使为空也保留在谱系中）
        if h["hub_kind"] == "diary" and int(digest["node_count"]) == 0:
            continue
        raw_portals = digest.get("portal_targets") or ()
        if raw_portals:
            hub_portals_map[hub_id] = {key_to_hub_id.get(str(pt), str(pt)) for pt in raw_portals}

        if h["hub_kind"] == "board" and h["board_id"]:
            base_route = f"/write?board={quote(str(h['board_id']), safe='')}"
        else:
            base_route = f"/write?date={quote(str(h['diary_date']), safe='')}"

        c_scores: dict[str, float] = {}
        c_disp: dict[str, str] = {}
        for nk, disp, sc in digest["concept_pairs"]:
            c_scores[nk] = c_scores.get(nk, 0.0) + float(sc)
            c_disp.setdefault(nk, disp)
        _accumulate_text_concepts(
            h["title"],
            c_scores,
            c_disp,
            bracket_weight=2.8,
            term_weight=1.8,
        )
        for nk, disp in _extract_title_cjk_phrases(h["title"]):
            c_scores[nk] = c_scores.get(nk, 0.0) + 2.4
            c_disp.setdefault(nk, disp)
        corpus_haystack = f"{h['title']} {digest['corpus_sample']}"
        for nk, disp in global_cjk_phrases.items():
            if nk not in c_scores and disp in corpus_haystack:
                c_scores[nk] = 1.8
                c_disp.setdefault(nk, disp)

        top_concepts = sorted(c_scores.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        hub_concepts_map[hub_id] = {nk: c_disp.get(nk, nk) for nk, _ in top_concepts}

        # 初始化内联文献引用
        doc_map = hub_doc_citations.setdefault(hub_id, {})
        for doc_id, node_ids in digest["inline_doc_nodes"].items():
            if doc_id not in known_doc_meta:
                continue
            bucket = doc_map.setdefault(doc_id, [])
            for nid in node_ids:
                pair = (nid, None)
                if pair not in bucket:
                    bucket.append(pair)

        highlights_with_routes = [
            {
                **hl,
                "route": f"{base_route}&focus_node={quote(str(hl['node_id']), safe='')}",
            }
            for hl in digest["highlights"]
        ]

        hub_entry = {
            "hub_id": hub_id,
            "hub_kind": h["hub_kind"],
            "board_id": h["board_id"],
            "diary_date": h["diary_date"],
            "title": h["title"],
            "preview": h["preview"],
            "route": base_route,
            "archived": h["archived"],
            "updated_at": h["updated_at"],
            "latest_ckpt_id": cid,
            "node_count": int(digest["node_count"]),
            "edge_count": int(digest["edge_count"]),
            "conclusion_count": int(digest["conclusion_count"]),
            "formula_count": int(digest["formula_count"]),
            "issue_count": int(digest["issue_count"]),
            "open_issue_count": int(digest["open_issue_count"]),
            "cited_doc_count": 0,
            "shared_bridge_count": 0,
            "concepts": [c_disp.get(nk, nk) for nk, _ in top_concepts],
            "highlights": highlights_with_routes,
            "cited_docs": [],
            "_node_meta": digest["node_meta_by_id"],
        }
        hub_by_id[hub_id] = hub_entry
        hubs_out.append(hub_entry)

    # 合并 thinking_node_references 表级文献绑定（带原文引用锚点 quote）
    for rr in ref_rows:
        hub_id = key_to_hub_id.get(str(rr["diary_id"]))
        if not hub_id or hub_id not in hub_by_id:
            continue
        doc_id = str(rr["doc_id"])
        node_id = str(rr["node_id"] or "").strip() or None
        quote_text = " ".join(str(rr["anchor_quote"] or "").split())[:140] or None
        bucket = hub_doc_citations.setdefault(hub_id, {}).setdefault(doc_id, [])
        # 若已有无 quote 的同节点内联记录，升级为带 quote 的记录
        replaced = False
        for idx, (existing_nid, existing_quote) in enumerate(bucket):
            if existing_nid == node_id:
                if quote_text and not existing_quote:
                    bucket[idx] = (node_id, quote_text)
                replaced = True
                break
        if not replaced:
            bucket.append((node_id, quote_text))

    # 构建文献共引节点与每个 Hub 的 cited_docs 摘要
    doc_citations_index: dict[str, list[dict[str, Any]]] = {}
    for hub in hubs_out:
        hub_id = hub["hub_id"]
        node_meta: dict[str, tuple[str, str]] = hub["_node_meta"]
        doc_map = hub_doc_citations.get(hub_id, {})
        cited_docs_list: list[dict[str, Any]] = []
        for doc_id, pairs in doc_map.items():
            meta = known_doc_meta.get(doc_id)
            if not meta:
                continue
            # 优先保留当前活跃检查点中仍存活的节点引用；若节点已被重构，回退到画板根路由
            live_pairs = [(nid, qt) for nid, qt in pairs if not nid or nid in node_meta]
            effective_pairs = live_pairs if live_pairs else pairs[:1]
            first_nid = next((nid for nid, _ in effective_pairs if nid and nid in node_meta), None)
            jump_route = (
                f"{hub['route']}&focus_node={quote(first_nid, safe='')}"
                if first_nid
                else hub["route"]
            )
            cited_docs_list.append(
                {
                    "doc_id": doc_id,
                    "title": meta["title"],
                    "kb_mode": meta["kb_mode"],
                    "node_id": first_nid,
                    "route": jump_route,
                }
            )
            for nid, qt in effective_pairs[:4]:
                n_label = node_meta[nid][1] if (nid and nid in node_meta) else None
                c_route = (
                    f"{hub['route']}&focus_node={quote(nid, safe='')}"
                    if (nid and nid in node_meta)
                    else hub["route"]
                )
                doc_citations_index.setdefault(doc_id, []).append(
                    {
                        "hub_id": hub_id,
                        "hub_title": hub["title"],
                        "hub_kind": hub["hub_kind"],
                        "node_id": nid if (nid and nid in node_meta) else None,
                        "node_label": n_label,
                        "anchor_quote": qt,
                        "route": c_route,
                    }
                )
        hub["cited_docs"] = cited_docs_list
        hub["cited_doc_count"] = len(cited_docs_list)

    documents_out: list[dict[str, Any]] = []
    for doc_id, citations in doc_citations_index.items():
        meta = known_doc_meta.get(doc_id)
        if not meta:
            continue
        distinct_hubs = {c["hub_id"] for c in citations}
        documents_out.append(
            {
                "doc_id": doc_id,
                "title": meta["title"],
                "source_kind": meta["source_kind"],
                "kb_mode": meta["kb_mode"],
                "cited_hub_count": len(distinct_hubs),
                "is_co_cited": len(distinct_hubs) >= 2,
                "citations": citations,
            }
        )
    documents_out.sort(
        key=lambda d: (-int(d["cited_hub_count"]), -len(d["citations"]), d["title"])
    )

    # 计算概念文档频率（DF）并抑制过于泛化的高频词
    total_active_hubs = len(hubs_out)
    concept_df: dict[str, int] = {}
    for hub_id, cmap in hub_concepts_map.items():
        for nk in cmap:
            concept_df[nk] = concept_df.get(nk, 0) + 1
    max_allowed_df = (
        max(3, int(math.ceil(total_active_hubs * 0.65)))
        if total_active_hubs >= 6
        else total_active_hubs
    )

    # 构建跨画板父子专题拆分 + 共引文献 + 概念桥接边
    raw_bridges: list[dict[str, Any]] = []
    for i in range(total_active_hubs):
        hu = hubs_out[i]
        uid = hu["hub_id"]
        u_docs = set(hub_doc_citations.get(uid, {}).keys()) & set(known_doc_meta.keys())
        u_concepts = hub_concepts_map.get(uid, {})
        u_portals = hub_portals_map.get(uid, set())
        for j in range(i + 1, total_active_hubs):
            hv = hubs_out[j]
            vid = hv["hub_id"]
            v_docs = set(hub_doc_citations.get(vid, {}).keys()) & set(known_doc_meta.keys())
            v_concepts = hub_concepts_map.get(vid, {})
            v_portals = hub_portals_map.get(vid, set())
            is_subboard_portal = (vid in u_portals) or (uid in v_portals)

            shared_doc_ids = sorted(u_docs & v_docs)
            shared_concept_keys = [
                nk
                for nk in u_concepts
                if nk in v_concepts and concept_df.get(nk, 0) <= max_allowed_df
            ]
            if not is_subboard_portal and not shared_doc_ids and not shared_concept_keys:
                continue

            concept_idf_sum = sum(
                1.0 / math.log(1.0 + max(2, concept_df.get(nk, 2)))
                for nk in shared_concept_keys
            )
            weight = (
                (4.5 if is_subboard_portal else 0.0)
                + 3.0 * len(shared_doc_ids)
                + 1.25 * concept_idf_sum
            )
            # 纯概念桥接需至少具备足够特异度，防止单字缩写造成弱噪声连线
            if not is_subboard_portal and not shared_doc_ids and len(shared_concept_keys) == 1:
                only_disp = u_concepts[shared_concept_keys[0]]
                if len(only_disp) < 3 or weight < 0.95:
                    continue

            if is_subboard_portal:
                b_kind = "subboard"
            elif shared_doc_ids and shared_concept_keys:
                b_kind = "hybrid"
            elif shared_doc_ids:
                b_kind = "co_citation"
            else:
                b_kind = "concept"

            raw_bridges.append(
                {
                    "edge_id": f"{uid}::{vid}",
                    "source_hub_id": uid,
                    "target_hub_id": vid,
                    "bridge_kind": b_kind,
                    "weight": round(weight, 3),
                    "shared_doc_ids": shared_doc_ids,
                    "shared_doc_titles": [
                        known_doc_meta[did]["title"] for did in shared_doc_ids[:4]
                    ],
                    "shared_concepts": [
                        u_concepts[nk] for nk in shared_concept_keys[:5]
                    ],
                }
            )

    raw_bridges.sort(
        key=lambda e: (
            0 if (e["bridge_kind"] == "subboard" or e["shared_doc_ids"]) else 1,
            -float(e["weight"]),
            e["edge_id"],
        )
    )
    max_bridges = max(80, total_active_hubs * 4)
    bridges_out = raw_bridges[:max_bridges]

    bridge_degree: dict[str, int] = {}
    for br in bridges_out:
        bridge_degree[br["source_hub_id"]] = bridge_degree.get(br["source_hub_id"], 0) + 1
        bridge_degree[br["target_hub_id"]] = bridge_degree.get(br["target_hub_id"], 0) + 1

    for hub in hubs_out:
        hub["shared_bridge_count"] = bridge_degree.get(hub["hub_id"], 0)
        hub.pop("_node_meta", None)

    summary = {
        "total_hubs": total_active_hubs,
        "board_hubs": sum(1 for h in hubs_out if h["hub_kind"] == "board"),
        "diary_hubs": sum(1 for h in hubs_out if h["hub_kind"] == "diary"),
        "total_cards": sum(int(h["node_count"]) for h in hubs_out),
        "total_conclusions": sum(int(h["conclusion_count"]) for h in hubs_out),
        "total_formulas": sum(int(h["formula_count"]) for h in hubs_out),
        "total_open_issues": sum(int(h["open_issue_count"]) for h in hubs_out),
        "cited_doc_count": len(documents_out),
        "co_cited_doc_count": sum(1 for d in documents_out if d["is_co_cited"]),
        "bridge_edge_count": len(bridges_out),
        "isolated_hub_count": sum(
            1 for h in hubs_out if h["shared_bridge_count"] == 0 and h["cited_doc_count"] == 0
        ),
    }

    return {
        "summary": summary,
        "hubs": hubs_out,
        "documents": documents_out,
        "bridges": bridges_out,
    }


def list_checkpoints(db: Any, diary_id: str, *, summary_only: bool = False) -> list[dict[str, Any]]:
    if not summary_only:
        with db._lock:
            if _has_logical_seq_column(db._conn):
                rows = db._conn.execute(
                    """
                    SELECT * FROM thought_checkpoints
                    WHERE diary_id = ?
                    ORDER BY
                        CASE WHEN logical_seq > 0 THEN 0 ELSE 1 END ASC,
                        logical_seq ASC,
                        created_at ASC,
                        rowid ASC
                    """,
                    (diary_id,),
                ).fetchall()
            else:
                rows = db._conn.execute(
                    """
                    SELECT * FROM thought_checkpoints
                    WHERE diary_id = ?
                    ORDER BY created_at ASC, rowid ASC
                    """,
                    (diary_id,),
                ).fetchall()
        return _order_checkpoints_topologically([_row_to_checkpoint(row) for row in rows])

    scope = _db_digest_cache_scope(db)
    has_lseq = _db_has_logical_seq(db)
    order_clause = (
        "CASE WHEN logical_seq > 0 THEN 0 ELSE 1 END ASC, logical_seq ASC, created_at ASC, rowid ASC"
        if has_lseq
        else "created_at ASC, rowid ASC"
    )
    with _tg_read_ctx(db):
        active_id = select_latest_active_checkpoint_id(
            db._conn,
            diary_id,
            has_logical_seq=has_lseq,
        )
        # 仅扫描标量元数据列，彻底绕过已缓存检查点在 SQLite 溢出页上的大体积 graph_json / 全文解析
        summary_rows = db._conn.execute(
            f"""
            SELECT ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                   substr(diary_body_snapshot, 1, 240) AS body_preview,
                   pinned_rag_json, prefix_pinned_rag_json, archive_note,
                   metrics_json, profile_snapshot, trigger_kind, focus_node_id, created_at
            FROM thought_checkpoints
            WHERE diary_id = ?
            ORDER BY {order_clause}
            """,
            (diary_id,),
        ).fetchall()

        all_ids = [str(r["ckpt_id"]) for r in summary_rows]
        cached_active_payload: dict[str, Any] | None = None
        with _CKPT_DIGEST_CACHE_LOCK:
            missing_digest_ids = [cid for cid in all_ids if (scope, cid) not in _CKPT_DIGEST_CACHE]
            if active_id is not None:
                hit_payload = _CKPT_PAYLOAD_CACHE.get((scope, active_id))
                if hit_payload is not None:
                    _CKPT_PAYLOAD_CACHE.move_to_end((scope, active_id))
                    cached_active_payload = hit_payload

        need_payload_set = set(missing_digest_ids)
        if active_id is not None and cached_active_payload is None:
            need_payload_set.add(active_id)
        to_query = [cid for cid in all_ids if cid in need_payload_set]

        fetched_payloads: dict[str, tuple[Any, Any]] = {}
        if to_query:
            # SQLite 变量上限安全分批（<= 400 / 批）
            for start in range(0, len(to_query), 400):
                chunk = to_query[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                payload_rows = db._conn.execute(
                    f"""
                    SELECT ckpt_id, diary_body_snapshot, graph_json
                    FROM thought_checkpoints
                    WHERE diary_id = ? AND ckpt_id IN ({placeholders})
                    """,
                    (diary_id, *chunk),
                ).fetchall()
                for pr in payload_rows:
                    fetched_payloads[str(pr["ckpt_id"])] = (
                        pr["diary_body_snapshot"],
                        pr["graph_json"],
                    )

    if fetched_payloads:
        missing_digest_set = set(missing_digest_ids)
        built_entries: dict[str, dict[str, Any]] = {
            cid: _build_checkpoint_digest_entry(diary_id, raw_body, raw_graph)
            for cid, (raw_body, raw_graph) in fetched_payloads.items()
            if cid in missing_digest_set
        }
        newly_cached_active: dict[str, Any] | None = None
        if active_id is not None and active_id in fetched_payloads and cached_active_payload is None:
            raw_act_body, raw_act_graph = fetched_payloads[active_id]
            newly_cached_active = {
                "diary_id": diary_id,
                "body": str(raw_act_body or ""),
                "graph": normalize_graph_state(json.loads(raw_act_graph or "{}")),
            }
            cached_active_payload = newly_cached_active

        with _CKPT_DIGEST_CACHE_LOCK:
            for cid, digest_entry in built_entries.items():
                key = (scope, cid)
                _CKPT_DIGEST_CACHE.pop(key, None)
                _CKPT_DIGEST_CACHE[key] = digest_entry
                while len(_CKPT_DIGEST_CACHE) > _CKPT_DIGEST_CACHE_MAX:
                    _CKPT_DIGEST_CACHE.popitem(last=False)
            if active_id is not None and newly_cached_active is not None:
                pkey = (scope, active_id)
                _CKPT_PAYLOAD_CACHE.pop(pkey, None)
                _CKPT_PAYLOAD_CACHE[pkey] = newly_cached_active
                while len(_CKPT_PAYLOAD_CACHE) > _CKPT_PAYLOAD_CACHE_MAX:
                    _CKPT_PAYLOAD_CACHE.popitem(last=False)

    empty_digest = {
        "diary_id": diary_id,
        "node_count": 0,
        "edge_count": 0,
        "body_text": "",
        "node_sigs": {},
        "node_order": [],
    }

    digests_by_id: dict[str, dict[str, Any]] = {}
    delta_by_cid: dict[str, dict[str, Any]] = {}
    pending_deltas: list[tuple[str, tuple[str, str, str, str], dict[str, Any], dict[str, Any] | None, str | None]] = []

    with _CKPT_DIGEST_CACHE_LOCK:
        for cid in all_ids:
            key = (scope, cid)
            entry = _CKPT_DIGEST_CACHE.get(key)
            if entry is not None:
                _CKPT_DIGEST_CACHE.move_to_end(key)
                digests_by_id[cid] = entry
        for row in summary_rows:
            cid = str(row["ckpt_id"])
            pid = str(row["parent_ckpt_id"]) if row["parent_ckpt_id"] else ""
            focus_id = str(row["focus_node_id"]) if row["focus_node_id"] else ""
            pair_key = (scope, cid, pid, focus_id)
            hit_delta = _CKPT_PAIR_DELTA_CACHE.get(pair_key)
            if hit_delta is not None:
                _CKPT_PAIR_DELTA_CACHE.move_to_end(pair_key)
                delta_by_cid[cid] = hit_delta
            else:
                pending_deltas.append(
                    (
                        cid,
                        pair_key,
                        digests_by_id.get(cid, empty_digest),
                        digests_by_id.get(pid) if pid else None,
                        focus_id or None,
                    )
                )

    if pending_deltas:
        computed_deltas: list[tuple[tuple[str, str, str, str], dict[str, Any]]] = []
        for cid, pair_key, c_dig, p_dig, foc in pending_deltas:
            d_val = _compute_checkpoint_delta_summary_from_digests(c_dig, p_dig, foc)
            delta_by_cid[cid] = d_val
            computed_deltas.append((pair_key, d_val))
        with _CKPT_DIGEST_CACHE_LOCK:
            for pair_key, d_val in computed_deltas:
                _CKPT_PAIR_DELTA_CACHE[pair_key] = d_val
                while len(_CKPT_PAIR_DELTA_CACHE) > _CKPT_PAIR_DELTA_CACHE_MAX:
                    _CKPT_PAIR_DELTA_CACHE.popitem(last=False)

    items: list[dict[str, Any]] = []
    for row in summary_rows:
        cid = str(row["ckpt_id"])
        curr_digest = digests_by_id.get(cid, empty_digest)
        cached_delta = delta_by_cid[cid]

        if active_id is not None and cid == active_id and cached_active_payload is not None:
            keys = row.keys() if hasattr(row, "keys") else ()
            raw_prefix_pinned = row["prefix_pinned_rag_json"] if "prefix_pinned_rag_json" in keys else None
            act_graph = _clone_cached_graph(cached_active_payload["graph"])
            act_body = cached_active_payload["body"]
            items.append(
                {
                    "ckpt_id": row["ckpt_id"],
                    "diary_id": row["diary_id"],
                    "parent_ckpt_id": row["parent_ckpt_id"],
                    "branch_name": row["branch_name"],
                    "status": row["status"],
                    "diary_body_snapshot": act_body,
                    "body_preview": _board_preview(act_body),
                    "graph": act_graph,
                    "summary_only": False,
                    "node_count": len(act_graph["nodes"]),
                    "edge_count": len(act_graph["edges"]),
                    "delta_summary": cached_delta,
                    "pinned_rag": _fast_parse_json_list(row["pinned_rag_json"]),
                    "prefix_pinned_rag": _fast_parse_json_list(raw_prefix_pinned) if raw_prefix_pinned is not None else None,
                    "archive_note": row["archive_note"],
                    "metrics": _fast_parse_json_obj(row["metrics_json"]),
                    "profile_snapshot": row["profile_snapshot"] if "profile_snapshot" in keys else None,
                    "trigger_kind": row["trigger_kind"] if "trigger_kind" in keys and row["trigger_kind"] else "text_milestone",
                    "focus_node_id": row["focus_node_id"] if "focus_node_id" in keys else None,
                    "created_at": row["created_at"],
                }
            )
        else:
            items.append(
                _row_to_checkpoint_summary(
                    row,
                    node_count=int(curr_digest["node_count"]),
                    edge_count=int(curr_digest["edge_count"]),
                    delta_summary=cached_delta,
                )
            )
    return _order_checkpoints_topologically(items)


def get_checkpoint(db: Any, ckpt_id: str) -> dict[str, Any] | None:
    with db._lock:
        row = db._conn.execute(
            "SELECT * FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
            (ckpt_id,),
        ).fetchone()
    return _row_to_checkpoint(row) if row else None


def get_latest_active_checkpoint_summary(db: Any, diary_id: str) -> tuple[dict[str, Any] | None, int]:
    """单次读快照内仅解码最新一条 active 检查点并返回该日记/画板的检查点总数（命中 _CKPT_PAYLOAD_CACHE 零溢出页读取）。"""
    scope = _db_digest_cache_scope(db)
    has_lseq = _db_has_logical_seq(db)
    with db.read_snapshot():
        total = int(
            db._conn.execute(
                "SELECT COUNT(*) FROM thought_checkpoints WHERE diary_id = ?",
                (diary_id,),
            ).fetchone()[0]
        )
        tip_id = select_latest_active_checkpoint_id(
            db._conn,
            diary_id,
            has_logical_seq=has_lseq,
        )
        if tip_id is None:
            return None, total
        meta_row = db._conn.execute(
            """
            SELECT ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                   pinned_rag_json, prefix_pinned_rag_json, archive_note,
                   metrics_json, profile_snapshot, trigger_kind, focus_node_id, created_at
            FROM thought_checkpoints
            WHERE ckpt_id = ?
            LIMIT 1
            """,
            (tip_id,),
        ).fetchone()
        if meta_row is None:
            return None, total
        with _CKPT_DIGEST_CACHE_LOCK:
            payload = _CKPT_PAYLOAD_CACHE.get((scope, tip_id))
            if payload is not None:
                _CKPT_PAYLOAD_CACHE.move_to_end((scope, tip_id))
        if payload is None:
            raw_row = db._conn.execute(
                "SELECT diary_body_snapshot, graph_json FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
                (tip_id,),
            ).fetchone()
            if raw_row is None:
                return None, total
            payload = {
                "diary_id": diary_id,
                "body": str(raw_row["diary_body_snapshot"] or ""),
                "graph": normalize_graph_state(json.loads(raw_row["graph_json"] or "{}")),
            }
            with _CKPT_DIGEST_CACHE_LOCK:
                _CKPT_PAYLOAD_CACHE[(scope, tip_id)] = payload
                _CKPT_PAYLOAD_CACHE.move_to_end((scope, tip_id))
                while len(_CKPT_PAYLOAD_CACHE) > _CKPT_PAYLOAD_CACHE_MAX:
                    _CKPT_PAYLOAD_CACHE.popitem(last=False)

    keys = meta_row.keys() if hasattr(meta_row, "keys") else ()
    raw_prefix = meta_row["prefix_pinned_rag_json"] if "prefix_pinned_rag_json" in keys else None
    return (
        {
            "ckpt_id": meta_row["ckpt_id"],
            "diary_id": meta_row["diary_id"],
            "parent_ckpt_id": meta_row["parent_ckpt_id"],
            "branch_name": meta_row["branch_name"],
            "status": meta_row["status"],
            "diary_body_snapshot": payload["body"],
            "graph": _clone_cached_graph(payload["graph"]),
            "pinned_rag": _fast_parse_json_list(meta_row["pinned_rag_json"]),
            "prefix_pinned_rag": _fast_parse_json_list(raw_prefix) if raw_prefix is not None else None,
            "archive_note": meta_row["archive_note"],
            "metrics": _fast_parse_json_obj(meta_row["metrics_json"]),
            "profile_snapshot": meta_row["profile_snapshot"] if "profile_snapshot" in keys else None,
            "trigger_kind": meta_row["trigger_kind"] if "trigger_kind" in keys and meta_row["trigger_kind"] else "text_milestone",
            "focus_node_id": meta_row["focus_node_id"] if "focus_node_id" in keys else None,
            "created_at": meta_row["created_at"],
        },
        total,
    )


def get_ancestor_chain(
    db: Any,
    ckpt_id: str | None,
    *,
    diary_id: str | None = None,
    max_depth: int | None = None,
) -> list[dict[str, Any]]:
    """按根 → 叶顺序返回从根检查点到 ``ckpt_id`` 的完整祖先链（单快照单条递归 CTE + 已缓存检查点零溢出页跳过）。"""
    if not ckpt_id:
        return []
    depth_clause = "AND c.depth < ?" if max_depth is not None else ""
    cte_params: tuple[Any, ...] = (ckpt_id, max(0, int(max_depth))) if max_depth is not None else (ckpt_id,)
    scope = _db_digest_cache_scope(db)

    with _CKPT_DIGEST_CACHE_LOCK:
        local_payload_snap: dict[str, dict[str, Any]] = {
            cid: entry
            for (sc, cid), entry in _CKPT_PAYLOAD_CACHE.items()
            if sc == scope
        }

    cached_cids = tuple(local_payload_snap.keys())
    if cached_cids:
        in_placeholders = ",".join("?" for _ in cached_cids)
        sql = f"""
            WITH RECURSIVE chain(ckpt_id, parent_ckpt_id, diary_id, depth, visited) AS (
                SELECT ckpt_id, parent_ckpt_id, diary_id, 0, ',' || ckpt_id || ','
                FROM thought_checkpoints
                WHERE ckpt_id = ?
                UNION ALL
                SELECT p.ckpt_id, p.parent_ckpt_id, p.diary_id, c.depth + 1, c.visited || p.ckpt_id || ','
                FROM thought_checkpoints p
                JOIN chain c ON p.ckpt_id = c.parent_ckpt_id
                WHERE c.parent_ckpt_id IS NOT NULL
                  {depth_clause}
                  AND instr(c.visited, ',' || p.ckpt_id || ',') = 0
            )
            SELECT tc.ckpt_id, tc.diary_id, tc.parent_ckpt_id, tc.branch_name, tc.status,
                   CASE WHEN base.is_cached THEN NULL ELSE tc.diary_body_snapshot END AS raw_body,
                   CASE WHEN base.is_cached THEN NULL ELSE tc.graph_json END AS raw_graph,
                   tc.pinned_rag_json, tc.prefix_pinned_rag_json, tc.archive_note,
                   tc.metrics_json, tc.profile_snapshot, tc.trigger_kind, tc.focus_node_id, tc.created_at
            FROM (
                SELECT ckpt_id, depth, (ckpt_id IN ({in_placeholders})) AS is_cached
                FROM chain
            ) base
            JOIN thought_checkpoints tc ON tc.ckpt_id = base.ckpt_id
            ORDER BY base.depth DESC
        """
        full_params: tuple[Any, ...] = (*cte_params, *cached_cids)
    else:
        sql = f"""
            WITH RECURSIVE chain(ckpt_id, parent_ckpt_id, diary_id, depth, visited) AS (
                SELECT ckpt_id, parent_ckpt_id, diary_id, 0, ',' || ckpt_id || ','
                FROM thought_checkpoints
                WHERE ckpt_id = ?
                UNION ALL
                SELECT p.ckpt_id, p.parent_ckpt_id, p.diary_id, c.depth + 1, c.visited || p.ckpt_id || ','
                FROM thought_checkpoints p
                JOIN chain c ON p.ckpt_id = c.parent_ckpt_id
                WHERE c.parent_ckpt_id IS NOT NULL
                  {depth_clause}
                  AND instr(c.visited, ',' || p.ckpt_id || ',') = 0
            )
            SELECT tc.ckpt_id, tc.diary_id, tc.parent_ckpt_id, tc.branch_name, tc.status,
                   tc.diary_body_snapshot AS raw_body,
                   tc.graph_json AS raw_graph,
                   tc.pinned_rag_json, tc.prefix_pinned_rag_json, tc.archive_note,
                   tc.metrics_json, tc.profile_snapshot, tc.trigger_kind, tc.focus_node_id, tc.created_at
            FROM chain c
            JOIN thought_checkpoints tc ON tc.ckpt_id = c.ckpt_id
            ORDER BY c.depth DESC
        """
        full_params = cte_params

    with db.read_snapshot():
        rows = db._conn.execute(sql, full_params).fetchall()

    if not rows:
        return []
    if diary_id and any(str(r["diary_id"]) != diary_id for r in rows):
        return []

    newly_built: dict[str, dict[str, Any]] = {}
    touched_cids: list[str] = []
    items: list[dict[str, Any]] = []

    for row in rows:
        cid = str(row["ckpt_id"])
        pl = local_payload_snap.get(cid)
        if pl is not None and row["raw_graph"] is None:
            touched_cids.append(cid)
        else:
            pl = {
                "diary_id": str(row["diary_id"] or ""),
                "body": str(row["raw_body"] or ""),
                "graph": normalize_graph_state(json.loads(row["raw_graph"] or "{}")),
            }
            local_payload_snap[cid] = pl
            newly_built[cid] = pl

        keys = row.keys() if hasattr(row, "keys") else ()
        raw_prefix = row["prefix_pinned_rag_json"] if "prefix_pinned_rag_json" in keys else None
        items.append(
            {
                "ckpt_id": row["ckpt_id"],
                "diary_id": row["diary_id"],
                "parent_ckpt_id": row["parent_ckpt_id"],
                "branch_name": row["branch_name"],
                "status": row["status"],
                "diary_body_snapshot": pl["body"],
                "graph": _clone_cached_graph(pl["graph"]),
                "pinned_rag": _fast_parse_json_list(row["pinned_rag_json"]),
                "prefix_pinned_rag": _fast_parse_json_list(raw_prefix) if raw_prefix is not None else None,
                "archive_note": row["archive_note"],
                "metrics": _fast_parse_json_obj(row["metrics_json"]),
                "profile_snapshot": row["profile_snapshot"] if "profile_snapshot" in keys else None,
                "trigger_kind": row["trigger_kind"] if "trigger_kind" in keys and row["trigger_kind"] else "text_milestone",
                "focus_node_id": row["focus_node_id"] if "focus_node_id" in keys else None,
                "created_at": row["created_at"],
            }
        )

    if newly_built or touched_cids:
        with _CKPT_DIGEST_CACHE_LOCK:
            for cid in touched_cids:
                pkey = (scope, cid)
                if pkey in _CKPT_PAYLOAD_CACHE:
                    _CKPT_PAYLOAD_CACHE.move_to_end(pkey)
            for cid, entry in newly_built.items():
                pkey = (scope, cid)
                _CKPT_PAYLOAD_CACHE.pop(pkey, None)
                _CKPT_PAYLOAD_CACHE[pkey] = entry
                while len(_CKPT_PAYLOAD_CACHE) > _CKPT_PAYLOAD_CACHE_MAX:
                    _CKPT_PAYLOAD_CACHE.popitem(last=False)

    return items


def split_subtree_to_board(
    db: Any,
    *,
    source_diary_id: str,
    root_node_id: str,
    ckpt_id: str | None = None,
    title: str | None = None,
    replace_with_portal: bool = True,
) -> dict[str, Any]:
    """将庞大思考图谱中的指定节点子树原子拆分为独立专题子画板，可选将父画板原子树折叠为单张双向穿梭传送门卡。

    数据完整性与隔离红线：
    1. 完整继承子树全部节点、内部连线、LaTeX 公式、``origin``/``stage``/``personal_eligible`` 数据围栏；
    2. 同事务克隆子树涉及的全部 ``thinking_node_references`` 文献绑定与原文引用区间；
    3. 对 ``origin == 'body'`` 原文切片重新锚定到子画板合成正文的精确 Unicode 码点区间 ``[start, end)``；
    4. 仅写入 ``thinking_boards`` / ``thought_checkpoints`` / ``thinking_node_references``，零污染 ``diaries``、``dataset_items`` 与 ``thinking_routing_cases``。
    """
    clean_source_id = (source_diary_id or "").replace("\0", "").strip()
    clean_root_id = (root_node_id or "").replace("\0", "").strip()
    if not clean_source_id:
        raise ThinkingBoardError("source_diary_id 不能为空")
    if not clean_root_id:
        raise ThinkingBoardError("root_node_id 不能为空")

    with db.transaction():
        if ckpt_id and ckpt_id.strip():
            src_ckpt_row = db._conn.execute(
                "SELECT * FROM thought_checkpoints WHERE ckpt_id = ? AND diary_id = ? LIMIT 1",
                (ckpt_id.strip(), clean_source_id),
            ).fetchone()
        else:
            src_ckpt_row = select_latest_active_checkpoint_row(db._conn, clean_source_id)

        if src_ckpt_row is None:
            raise ThinkingCheckpointNotFound(f"源画板 {clean_source_id} 尚未包含可拆分的活跃检查点")

        src_board_row = db._conn.execute(
            "SELECT board_id, title, mood, energy FROM thinking_boards WHERE board_id = ? LIMIT 1",
            (clean_source_id,),
        ).fetchone()
        if src_board_row is not None:
            source_title = str(src_board_row["title"] or DEFAULT_BOARD_TITLE)
            source_mood = src_board_row["mood"]
            source_energy = src_board_row["energy"]
        elif clean_source_id.startswith("diary-"):
            source_title = f"{clean_source_id[6:]} 日记图谱"
            source_mood = None
            source_energy = None
        else:
            source_title = clean_source_id
            source_mood = None
            source_energy = None

        source_body = str(src_ckpt_row["diary_body_snapshot"] or "")
        src_graph = normalize_graph_state(json.loads(src_ckpt_row["graph_json"] or "{}"))
        nodes_by_id: dict[str, dict[str, Any]] = {
            str(n["id"]): n for n in src_graph["nodes"] if isinstance(n, dict) and n.get("id")
        }
        root_orig = nodes_by_id.get(clean_root_id)
        if root_orig is None:
            raise ThinkingBoardError(f"目标节点 {clean_root_id} 不存在于当前思考图谱")

        # 构建防环树邻接表（与前端 layout.ts buildForestTrees 语义严格一致）
        parent_by_id: dict[str, str | None] = {}
        for nid, nd in nodes_by_id.items():
            pid = str(nd.get("parent_id") or "").strip() or None
            parent_by_id[nid] = pid if (pid and pid != nid and pid in nodes_by_id) else None
        for edge in src_graph["edges"]:
            if edge.get("edge_kind") == "reference_link":
                continue
            efrom = str(edge.get("from") or "").strip()
            eto = str(edge.get("to") or "").strip()
            t_node = nodes_by_id.get(eto)
            if (
                efrom
                and eto
                and efrom != eto
                and efrom in nodes_by_id
                and t_node is not None
                and t_node.get("kind") not in ("issue", "source")
                and parent_by_id.get(eto) is None
            ):
                parent_by_id[eto] = efrom

        children_map: dict[str, list[str]] = {}
        for nid, pid in parent_by_id.items():
            if pid is not None:
                children_map.setdefault(pid, []).append(nid)

        subtree_ids: list[str] = []
        subtree_set: set[str] = set()
        stack: list[str] = [clean_root_id]
        while stack:
            curr = stack.pop(0)
            if curr in subtree_set:
                continue
            subtree_set.add(curr)
            subtree_ids.append(curr)
            kids = children_map.get(curr) or []
            stack[0:0] = kids

        resolved_sub_title = _normalize_board_title(
            (title or "").strip() or str(root_orig.get("label") or "")[:80]
        )

        # 合成子画板正文并重锚定所有非文献原文证据切片，确保 sub_body[start:end] == quote 100% 成立
        header_lines = [
            f"# {resolved_sub_title}",
            "",
            f"> 源自《{source_title}》模块化拆分的专题子画板（共收纳 {len(subtree_ids)} 张卡片）。",
        ]
        sub_body = "\n".join(header_lines)
        quote_spans: dict[str, tuple[int, int]] = {}
        extracted_nodes: list[dict[str, Any]] = []

        for nid in subtree_ids:
            nd_copy = dict(nodes_by_id[nid])
            # 清除原父画板上的绝对锁定坐标，使新专题子画板以自身根节点为中心自动舒展排版
            nd_copy.pop("position", None)
            if isinstance(nd_copy.get("ref_doc_ids"), list):
                nd_copy["ref_doc_ids"] = list(nd_copy["ref_doc_ids"])
            ev = nd_copy.get("evidence")
            if isinstance(ev, dict):
                ev_copy = dict(ev)
                src_type = str(ev_copy.get("source_type") or "").strip()
                qt = str(ev_copy.get("quote") or "")
                if src_type != "inbox_doc" and qt:
                    span = quote_spans.get(qt)
                    if span is None:
                        sep = "\n\n" if sub_body else ""
                        start_idx = len(sub_body) + len(sep)
                        sub_body = f"{sub_body}{sep}{qt}"
                        span = (start_idx, start_idx + len(qt))
                        quote_spans[qt] = span
                    ev_copy["start"] = span[0]
                    ev_copy["end"] = span[1]
                nd_copy["evidence"] = ev_copy

            if nid == clean_root_id:
                nd_copy["parent_id"] = None
                back_marker = f"[portal:source={clean_source_id}&focus={clean_root_id}] ↖ 源自父画板《{source_title[:42]}》"
                prev_note = str(nd_copy.get("note") or "").strip()
                combined_note = f"{back_marker}\n{prev_note}".strip() if prev_note else back_marker
                nd_copy["note"] = combined_note[:MAX_NOTE_CHARS]
            extracted_nodes.append(nd_copy)

        sub_body = _normalize_board_body(sub_body)
        extracted_edges = [
            dict(e)
            for e in src_graph["edges"]
            if str(e.get("from") or "") in subtree_set and str(e.get("to") or "") in subtree_set
        ]
        child_graph = normalize_graph_state({"nodes": extracted_nodes, "edges": extracted_edges})

        new_board_id = f"board-{uuid.uuid4().hex[:12]}"
        ts = now_iso()
        db._conn.execute(
            """
            INSERT INTO thinking_boards(board_id, title, body, mood, energy, archived_at, created_at, updated_at)
            VALUES (?,?,?,?,?,?,?,?)
            """,
            (
                new_board_id,
                resolved_sub_title,
                sub_body,
                source_mood,
                source_energy,
                None,
                ts,
                ts,
            ),
        )

        # 同事务克隆子树内所有节点的参考文献挂载记录
        placeholders = ",".join("?" for _ in subtree_ids)
        ref_rows = db._conn.execute(
            f"""
            SELECT node_id, doc_id, role, anchor_quote, anchor_start, anchor_end
            FROM thinking_node_references
            WHERE diary_id = ? AND node_id IN ({placeholders})
            ORDER BY created_at ASC, rowid ASC
            """,
            (clean_source_id, *subtree_ids),
        ).fetchall()
        copied_doc_ids: set[str] = set()
        copied_ref_count = 0
        for rrow in ref_rows:
            doc_id_s = str(rrow["doc_id"])
            copied_doc_ids.add(doc_id_s)
            copied_ref_count += 1
            db._conn.execute(
                """
                INSERT INTO thinking_node_references(
                    bind_id, diary_id, node_id, doc_id, role,
                    anchor_quote, anchor_start, anchor_end, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    f"nref-{uuid.uuid4().hex[:12]}",
                    new_board_id,
                    str(rrow["node_id"]),
                    doc_id_s,
                    str(rrow["role"] or "attached_ref"),
                    rrow["anchor_quote"],
                    rrow["anchor_start"],
                    rrow["anchor_end"],
                    ts,
                ),
            )
        for nd in extracted_nodes:
            for rdoc in nd.get("ref_doc_ids") or ():
                if isinstance(rdoc, str) and rdoc.strip():
                    copied_doc_ids.add(rdoc.strip())

        child_ckpt = create_checkpoint(
            db,
            diary_id=new_board_id,
            parent_ckpt_id=None,
            diary_body_snapshot=sub_body,
            graph=child_graph,
            metrics={
                "source": "subtree_split_child",
                "parent_diary_id": clean_source_id,
                "origin_node_id": clean_root_id,
                "extracted_nodes": len(subtree_ids),
            },
            trigger_kind="manual",
            focus_node_id=clean_root_id,
        )

        updated_source_ckpt: dict[str, Any] | None = None
        strict_descendants = subtree_set - {clean_root_id}
        if replace_with_portal:
            portal_summary = (
                f"[↗ 子画板 board:{new_board_id}] 已收纳 {len(subtree_ids)} 张卡片"
                + (f" · {len(copied_doc_ids)} 篇文献" if copied_doc_ids else "")
            )
            compacted_nodes: list[dict[str, Any]] = []
            for nd in src_graph["nodes"]:
                nid = str(nd.get("id") or "")
                if nid in strict_descendants:
                    continue
                if nid == clean_root_id:
                    portal_nd = dict(nd)
                    portal_nd["stage"] = "committed"
                    portal_nd["tag"] = "专题子板"
                    portal_nd["icon"] = "🧭"
                    old_note = str(portal_nd.get("note") or "").strip()
                    # 移除旧的同方向子画板标记，避免重复叠加
                    cleaned_old = _ATLAS_PORTAL_CHILD_RE.sub("", old_note).strip()
                    portal_nd["note"] = (
                        f"{portal_summary}\n{cleaned_old}".strip()[:MAX_NOTE_CHARS]
                        if cleaned_old
                        else portal_summary[:MAX_NOTE_CHARS]
                    )
                    compacted_nodes.append(portal_nd)
                else:
                    compacted_nodes.append(dict(nd))

            compacted_edges = [
                dict(e)
                for e in src_graph["edges"]
                if str(e.get("from") or "") not in strict_descendants
                and str(e.get("to") or "") not in strict_descendants
            ]
            updated_source_ckpt = create_checkpoint(
                db,
                diary_id=clean_source_id,
                parent_ckpt_id=str(src_ckpt_row["ckpt_id"]),
                diary_body_snapshot=source_body,
                graph={"nodes": compacted_nodes, "edges": compacted_edges},
                metrics={
                    "source": "subtree_split_portal",
                    "child_board_id": new_board_id,
                    "compacted_descendants": len(strict_descendants),
                },
                trigger_kind="manual",
                focus_node_id=clean_root_id,
            )

    _invalidate_checkpoint_digest_cache(db, diary_id=clean_source_id)
    _invalidate_checkpoint_digest_cache(db, diary_id=new_board_id)
    child_board = get_thinking_board(db, new_board_id)
    return {
        "child_board": child_board,
        "child_checkpoint": child_ckpt,
        "source_checkpoint": updated_source_ckpt,
        "extracted_node_count": len(subtree_ids),
        "compacted_descendant_count": len(strict_descendants) if replace_with_portal else 0,
        "copied_reference_count": copied_ref_count,
        "replace_with_portal": bool(replace_with_portal),
        "portal_node_id": clean_root_id,
    }


def create_checkpoint(
    db: Any,
    *,
    diary_id: str,
    parent_ckpt_id: str | None,
    diary_body_snapshot: str,
    graph: dict[str, Any],
    pinned_rag: list[dict[str, Any]] | None = None,
    branch_name: str | None = None,
    metrics: dict[str, Any] | None = None,
    profile_snapshot: str | None = None,
    trigger_kind: str = "text_milestone",
    focus_node_id: str | None = None,
) -> dict[str, Any]:
    if not isinstance(diary_id, str) or "\0" in diary_id or not diary_id.strip():
        raise ThinkingCheckpointError("diary_id 不能为空或包含空字符")
    clean_diary_id = diary_id.strip()
    if parent_ckpt_id is not None:
        if not isinstance(parent_ckpt_id, str) or "\0" in parent_ckpt_id:
            raise ThinkingCheckpointError("parent_ckpt_id 不合法")
        parent_ckpt_id = parent_ckpt_id.strip() or None
    resolved_trigger = trigger_kind if trigger_kind in VALID_CHECKPOINT_TRIGGERS else "text_milestone"
    resolved_focus = (
        focus_node_id.replace("\0", "").strip() or None
        if isinstance(focus_node_id, str)
        else None
    )
    clean_branch_input = (
        branch_name.replace("\0", "").strip()
        if isinstance(branch_name, str)
        else ""
    )
    normalized_graph = normalize_graph_state(graph)
    ckpt_id = f"ckpt-{uuid.uuid4().hex[:12]}"
    created_at = now_iso()

    archived_previous_root = False
    with db.transaction():
        resolved_branch = clean_branch_input or "main"
        inherited_pinned: list[dict[str, Any]] = list(pinned_rag or [])
        resolved_profile_snapshot: str | None = (
            profile_snapshot.strip() if isinstance(profile_snapshot, str) and profile_snapshot.strip() else None
        )
        parent_logical_seq = 0
        has_logical_seq = _has_logical_seq_column(db._conn)
        if parent_ckpt_id is None:
            # 重置或全删重写开启新根链时，将同日记旧活动检查点原子归档并分配独立分支名，杜绝同名 main 孤儿根链
            prior_active = db._conn.execute(
                "SELECT 1 FROM thought_checkpoints WHERE diary_id = ? AND status = 'active' LIMIT 1",
                (clean_diary_id,),
            ).fetchone()
            if prior_active is not None:
                archived_previous_root = True
                if not clean_branch_input:
                    existing_branches = {
                        str(r[0] or "").strip()
                        for r in db._conn.execute(
                            "SELECT DISTINCT branch_name FROM thought_checkpoints WHERE diary_id = ?",
                            (clean_diary_id,),
                        ).fetchall()
                    }
                    seq = max(2, len(existing_branches) + 1)
                    while f"branch-{seq}" in existing_branches:
                        seq += 1
                    resolved_branch = f"branch-{seq}"
                db._conn.execute(
                    """
                    UPDATE thought_checkpoints
                    SET status = 'archived',
                        archive_note = COALESCE(archive_note, ?)
                    WHERE diary_id = ? AND status = 'active'
                    """,
                    ("重置或重写前自动归档", clean_diary_id),
                )
        if parent_ckpt_id:
            if has_logical_seq:
                parent_row = db._conn.execute(
                    "SELECT diary_id, branch_name, pinned_rag_json, profile_snapshot, logical_seq FROM thought_checkpoints WHERE ckpt_id = ?",
                    (parent_ckpt_id,),
                ).fetchone()
            else:
                parent_row = db._conn.execute(
                    "SELECT diary_id, branch_name, pinned_rag_json, profile_snapshot FROM thought_checkpoints WHERE ckpt_id = ?",
                    (parent_ckpt_id,),
                ).fetchone()
            if parent_row is None:
                raise ThinkingCheckpointNotFound(f"父检查点 {parent_ckpt_id} 不存在")
            if parent_row["diary_id"] != clean_diary_id:
                raise ThinkingCheckpointError("父检查点不属于当前日记")
            if has_logical_seq:
                parent_logical_seq = int(parent_row["logical_seq"] or 0)
            if not clean_branch_input:
                # 若父节点已有子节点（说明是回退后的新分叉），自动分配分支名
                sibling_count = db._conn.execute(
                    "SELECT count(*) FROM thought_checkpoints WHERE parent_ckpt_id = ?",
                    (parent_ckpt_id,),
                ).fetchone()[0]
                if sibling_count > 0:
                    existing_branches = db._conn.execute(
                        "SELECT count(DISTINCT branch_name) FROM thought_checkpoints WHERE diary_id = ?",
                        (clean_diary_id,),
                    ).fetchone()[0]
                    resolved_branch = f"branch-{existing_branches + 1}"
                else:
                    resolved_branch = str(parent_row["branch_name"] or "").replace("\0", "").strip() or "main"
            if pinned_rag is None:
                inherited_pinned = json.loads(parent_row["pinned_rag_json"] or "[]")
            if resolved_profile_snapshot is None and parent_row["profile_snapshot"]:
                resolved_profile_snapshot = str(parent_row["profile_snapshot"])

        pinned_json_str = json.dumps(inherited_pinned, ensure_ascii=False)
        if has_logical_seq:
            logical_seq = next_checkpoint_logical_seq(db._conn, clean_diary_id, min_seq=parent_logical_seq)
            db._conn.execute(
                """
                INSERT INTO thought_checkpoints(
                    ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                    diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                    archive_note, metrics_json, profile_snapshot,
                    trigger_kind, focus_node_id, logical_seq, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    ckpt_id,
                    clean_diary_id,
                    parent_ckpt_id,
                    resolved_branch,
                    "active",
                    diary_body_snapshot,
                    json.dumps(normalized_graph, ensure_ascii=False),
                    pinned_json_str,
                    pinned_json_str,
                    None,
                    json.dumps(metrics or {}, ensure_ascii=False),
                    resolved_profile_snapshot,
                    resolved_trigger,
                    resolved_focus,
                    logical_seq,
                    created_at,
                ),
            )
        else:
            db._conn.execute(
                """
                INSERT INTO thought_checkpoints(
                    ckpt_id, diary_id, parent_ckpt_id, branch_name, status,
                    diary_body_snapshot, graph_json, pinned_rag_json, prefix_pinned_rag_json,
                    archive_note, metrics_json, profile_snapshot,
                    trigger_kind, focus_node_id, created_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    ckpt_id,
                    clean_diary_id,
                    parent_ckpt_id,
                    resolved_branch,
                    "active",
                    diary_body_snapshot,
                    json.dumps(normalized_graph, ensure_ascii=False),
                    pinned_json_str,
                    pinned_json_str,
                    None,
                    json.dumps(metrics or {}, ensure_ascii=False),
                    resolved_profile_snapshot,
                    resolved_trigger,
                    resolved_focus,
                    created_at,
                ),
            )
        if clean_diary_id.startswith("board-"):
            db._conn.execute(
                "UPDATE thinking_boards SET updated_at = MAX(updated_at, ?) WHERE board_id = ?",
                (created_at, clean_diary_id),
            )
    if archived_previous_root:
        _invalidate_checkpoint_digest_cache(db, diary_id=clean_diary_id)
    created = get_checkpoint(db, ckpt_id)
    assert created is not None
    return created


def _load_checkpoints_ordered_in_tx(conn: Any, diary_id: str) -> list[Any]:
    if _has_logical_seq_column(conn):
        return conn.execute(
            """
            SELECT * FROM thought_checkpoints
            WHERE diary_id = ?
            ORDER BY
                CASE WHEN logical_seq > 0 THEN 0 ELSE 1 END ASC,
                logical_seq ASC,
                created_at ASC,
                rowid ASC
            """,
            (diary_id,),
        ).fetchall()
    return conn.execute(
        """
        SELECT * FROM thought_checkpoints
        WHERE diary_id = ?
        ORDER BY created_at ASC, rowid ASC
        """,
        (diary_id,),
    ).fetchall()


def _parse_checkpoint_metrics_safe(raw: Any) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def find_open_conflict_pending_ckpt_ids_in_tx(
    conn: Any,
    diary_id: str,
    by_id: dict[str, Any],
) -> set[str]:
    """收集该画板所有尚未解决的离线冲突待处理分支检查点 ID（含末端与中间节点，不含桌面公共祖先）。"""
    has_conflicts = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lite_sync_conflicts'"
        ).fetchone()
        is not None
    )
    if not has_conflicts:
        return set()

    open_rows = conn.execute(
        """
        SELECT conflict_id, source_ckpt_id, details_json
        FROM lite_sync_conflicts
        WHERE target_board_id = ? AND status = 'open'
        """,
        (diary_id,),
    ).fetchall()
    if not open_rows:
        return set()

    open_branch_names: set[str] = set()
    open_source_ckpts: set[str] = set()
    for crow in open_rows:
        if crow["source_ckpt_id"]:
            open_source_ckpts.add(str(crow["source_ckpt_id"]))
        details = _parse_checkpoint_metrics_safe(crow["details_json"])
        bname = details.get("branch_name")
        if isinstance(bname, str) and bname.strip():
            open_branch_names.add(bname.strip())

    def _is_pending_row(row: Any) -> bool:
        cid = str(row["ckpt_id"])
        branch = str(row["branch_name"] or "")
        metrics = _parse_checkpoint_metrics_safe(row["metrics_json"])
        if cid in open_source_ckpts:
            return True
        if branch in open_branch_names:
            return True
        if branch.startswith("lite-conflict-") and row["status"] == "archived":
            return True
        if metrics.get("conflict_pending") is True and row["status"] == "archived":
            return True
        return False

    pending_ids: set[str] = set()
    # 1. 所有直接标记为待处理分支的归档检查点（含 source_ckpt_id 及其待处理祖先/中间节点）
    for cid, row in by_id.items():
        if row["status"] == "archived" and _is_pending_row(row):
            pending_ids.add(cid)

    # 2. 沿每个 open conflict 的 source_ckpt_id 向上回溯，确保链上未激活的待处理中间节点全部受保护
    for tip_id in open_source_ckpts:
        cursor: str | None = tip_id
        seen: set[str] = set()
        while cursor and cursor not in seen:
            seen.add(cursor)
            row = by_id.get(cursor)
            if row is None:
                break
            if row["status"] != "archived":
                break
            if _is_pending_row(row):
                pending_ids.add(cursor)
                cursor = str(row["parent_ckpt_id"]) if row["parent_ckpt_id"] else None
            else:
                break

    # 3. 任何挂在待处理节点之下的派生子节点（如修复快照等）在冲突解决前同样不可经普通回滚激活
    changed = True
    while changed:
        changed = False
        for cid, row in by_id.items():
            if cid in pending_ids or row["status"] != "archived":
                continue
            pid = str(row["parent_ckpt_id"]) if row["parent_ckpt_id"] else None
            if pid and pid in pending_ids:
                pending_ids.add(cid)
                changed = True

    return pending_ids


def activate_checkpoint_branch_in_tx(
    conn: Any,
    *,
    diary_id: str,
    target_ckpt_id: str,
    allow_pending_conflict_branch: bool = False,
    archive_note: str | None = None,
) -> tuple[Any, list[str], list[Any]]:
    """统一事务内分支激活器：校验目标整条祖先路径，原子归档旧活动分支并激活目标路径。

    普通回滚（``allow_pending_conflict_branch=False``）在落库前检查目标整条路径，
    若包含任一未解决离线冲突的待处理检查点，直接抛出 ``ThinkingCheckpointConflict``（HTTP 409），
    确保只有显式冲突解决入口能提升待处理分支。
    """
    rows = _load_checkpoints_ordered_in_tx(conn, diary_id)
    by_id = {str(row["ckpt_id"]): row for row in rows}
    target = by_id.get(target_ckpt_id)
    if target is None:
        raise ThinkingCheckpointNotFound(f"检查点 {target_ckpt_id} 不存在")

    # 收集目标节点的完整祖先路径（含目标本身）
    keep_active: set[str] = set()
    cursor: str | None = target_ckpt_id
    while cursor and cursor not in keep_active:
        keep_active.add(cursor)
        row = by_id.get(cursor)
        cursor = str(row["parent_ckpt_id"]) if (row is not None and row["parent_ckpt_id"]) else None

    if not allow_pending_conflict_branch:
        pending_ids = find_open_conflict_pending_ckpt_ids_in_tx(conn, diary_id, by_id)
        blocked = keep_active & pending_ids
        if blocked:
            raise ThinkingCheckpointConflict(
                "目标检查点位于未解决离线同步冲突的待处理分支，不能通过普通回滚激活，请先在冲突解决入口确认"
            )

    cleaned_note = (
        archive_note.strip()
        if isinstance(archive_note, str) and archive_note.strip()
        else None
    )

    # 所有不属于目标祖先链的当前活动节点一律归档（包含目标子孙与原兄弟活动分支），
    # 保证活动链严格保持单条根 → 目标的线性路径，绝不物理删除。
    archived_ids: list[str] = []
    for row in rows:
        cid = str(row["ckpt_id"])
        if cid not in keep_active and row["status"] == "active":
            archived_ids.append(cid)
            conn.execute(
                """
                UPDATE thought_checkpoints
                SET status = 'archived',
                    archive_note = COALESCE(?, archive_note)
                WHERE ckpt_id = ?
                """,
                (cleaned_note, cid),
            )

    for aid in keep_active:
        conn.execute(
            "UPDATE thought_checkpoints SET status = 'active' WHERE ckpt_id = ?",
            (aid,),
        )

    activated = conn.execute(
        "SELECT * FROM thought_checkpoints WHERE ckpt_id = ? LIMIT 1",
        (target_ckpt_id,),
    ).fetchone()
    assert activated is not None
    return activated, archived_ids, rows


def rollback_to_checkpoint(
    db: Any,
    *,
    diary_id: str,
    target_ckpt_id: str,
    archive_note: str | None = None,
) -> dict[str, Any]:
    """回退至目标 Checkpoint：将目标之后的活动子链标为 archived（不物理删除）。"""
    cleaned_note = (
        archive_note.strip()
        if isinstance(archive_note, str) and archive_note.strip()
        else None
    )
    with db.transaction():
        _, archived_ids, rows = activate_checkpoint_branch_in_tx(
            db._conn,
            diary_id=diary_id,
            target_ckpt_id=target_ckpt_id,
            allow_pending_conflict_branch=False,
            archive_note=cleaned_note,
        )

        # 支持滑动实时归档后补填放弃原因：若目标已是当前活跃末端且传入非空 archive_note，
        # 将备注写入挂在该目标节点下的最新一条已归档子链，并返回对应 ID 供伴随采样钩子使用。
        if not archived_ids and cleaned_note:
            by_id = {str(row["ckpt_id"]): row for row in rows}
            keep_active: set[str] = set()
            cursor: str | None = target_ckpt_id
            while cursor and cursor not in keep_active:
                keep_active.add(cursor)
                row = by_id.get(cursor)
                cursor = str(row["parent_ckpt_id"]) if (row is not None and row["parent_ckpt_id"]) else None
            pending_ids = find_open_conflict_pending_ckpt_ids_in_tx(db._conn, diary_id, by_id)
            archived_children: dict[str, list[Any]] = {}
            for row in rows:
                cid = str(row["ckpt_id"])
                pid = str(row["parent_ckpt_id"]) if row["parent_ckpt_id"] else None
                if cid not in keep_active and cid not in pending_ids and row["status"] == "archived" and pid:
                    archived_children.setdefault(pid, []).append(row)
            direct_kids = archived_children.get(target_ckpt_id) or []
            if direct_kids:
                note_chain_ids: list[str] = []
                cursor_row: Any | None = direct_kids[-1]
                seen_note: set[str] = set()
                while cursor_row is not None and str(cursor_row["ckpt_id"]) not in seen_note:
                    cid = str(cursor_row["ckpt_id"])
                    seen_note.add(cid)
                    note_chain_ids.append(cid)
                    next_kids = archived_children.get(cid) or []
                    cursor_row = next_kids[-1] if next_kids else None
                for cid in note_chain_ids:
                    db._conn.execute(
                        "UPDATE thought_checkpoints SET archive_note = ? WHERE ckpt_id = ?",
                        (cleaned_note, cid),
                    )
                archived_ids = note_chain_ids

    updated = list_checkpoints(db, diary_id)
    active_target = next(c for c in updated if c["ckpt_id"] == target_ckpt_id)
    return {
        "active_checkpoint": active_target,
        "archived_ckpt_ids": archived_ids,
        "checkpoints": updated,
    }


def pin_reference_to_checkpoint(
    db: Any,
    *,
    ckpt_id: str,
    reference: dict[str, Any],
) -> dict[str, Any]:
    """仅当用户主动点击「引入当前思考」时，将旁路参考写入指定 Checkpoint 的 pinned_rag_json。"""
    ref_id = _clean_text(reference.get("ref_id"), max_len=128)
    if not ref_id:
        raise ThinkingCheckpointError("reference.ref_id 不能为空")
    normalized_ref = {
        "ref_id": ref_id,
        "source_type": _clean_text(reference.get("source_type"), max_len=32) or "dataset_item",
        "title": _clean_text(reference.get("title"), max_len=160),
        "snippet": _clean_text(reference.get("snippet"), max_len=400),
        "relation": _clean_text(reference.get("relation"), max_len=32) or "similar_case",
        "pinned_at": now_iso(),
    }
    with db.transaction():
        row = db._conn.execute(
            "SELECT pinned_rag_json, prefix_pinned_rag_json FROM thought_checkpoints WHERE ckpt_id = ?",
            (ckpt_id,),
        ).fetchone()
        if row is None:
            raise ThinkingCheckpointNotFound(f"检查点 {ckpt_id} 不存在")
        raw_existing_pinned = row["pinned_rag_json"] or "[]"
        # 若为升级前或旧备份恢复行（prefix_pinned_rag_json 为 NULL），首次改写前冻结原前缀快照，
        # 确保已使用该祖先的旧分支逐字节不变。
        frozen_prefix_json = (
            row["prefix_pinned_rag_json"]
            if row["prefix_pinned_rag_json"] is not None
            else raw_existing_pinned
        )
        pinned: list[dict[str, Any]] = json.loads(raw_existing_pinned)
        existing_idx = next(
            (i for i, item in enumerate(pinned) if isinstance(item, dict) and item.get("ref_id") == ref_id),
            None,
        )
        if existing_idx is None:
            pinned.append(normalized_ref)
            db._conn.execute(
                """
                UPDATE thought_checkpoints
                SET pinned_rag_json = ?,
                    prefix_pinned_rag_json = COALESCE(prefix_pinned_rag_json, ?)
                WHERE ckpt_id = ?
                """,
                (json.dumps(pinned, ensure_ascii=False), frozen_prefix_json, ckpt_id),
            )
        elif (
            pinned[existing_idx].get("relation") != normalized_ref["relation"]
            or pinned[existing_idx].get("title") != normalized_ref["title"]
            or pinned[existing_idx].get("snippet") != normalized_ref["snippet"]
        ):
            pinned[existing_idx] = {**pinned[existing_idx], **normalized_ref}
            db._conn.execute(
                """
                UPDATE thought_checkpoints
                SET pinned_rag_json = ?,
                    prefix_pinned_rag_json = COALESCE(prefix_pinned_rag_json, ?)
                WHERE ckpt_id = ?
                """,
                (json.dumps(pinned, ensure_ascii=False), frozen_prefix_json, ckpt_id),
            )
    updated = get_checkpoint(db, ckpt_id)
    assert updated is not None
    return updated


# ———————————————————— SGLang 双引擎客户端 ————————————————————


def _heuristic_gate_decision(body: str, prev_body: str, graph_summary: str, *, gate_ms: float) -> GateDecision:
    """单端点或 :30001 暂不可用时的本地轻量启发式兜底，确保写作零阻塞。"""
    deletion = analyze_body_deletion(prev_body, body)
    has_nodes = _graph_summary_has_nodes(graph_summary)
    if has_nodes and deletion.is_significant:
        # 检测到正文明显缩短且画布仍有卡片：自动放行门控，交由主模型对无 evidence 归纳卡做语义对账
        added = deletion.added_text.strip()
        if len(added) >= 6:
            complexity = 3 if len(added) > 60 else 2
            need_rag = any(
                k in added
                for k in ("之前", "以前", "过去", "经验", "习惯", "偏好", "部署", "方案", "架构", "历史", "上次", "参考", "复盘", "优化")
            )
            move: ThinkingMove = "weighing"
        else:
            effective_removed = max(deletion.net_removed_chars, deletion.removed_chars)
            complexity = 2 if effective_removed <= 60 else 3
            need_rag = False
            move = "weighing"
        mass = 0.88
        profile = select_reasoning_profile(complexity, mass)
        resolved_topo = _resolve_topology_heuristic(body, added, prev_body=prev_body)
        return GateDecision(
            should_update=True,
            thinking_move=move,
            complexity=complexity,
            label_mass=mass,
            need_rag=need_rag,
            profile=profile,
            gate_ms=gate_ms,
            fallback=True,
            entry_mode=topology_to_entry_mode(resolved_topo),
            topology=resolved_topo,
            topology_source="structural_heuristic",
        )

    raw_delta = compute_text_delta(prev_body, body)
    delta = raw_delta.strip()
    if (
        has_nodes
        and prev_body
        and not deletion.is_significant
        and not deletion.deleted_text.strip()
        and strip_emoji_and_whitespace(body) == strip_emoji_and_whitespace(prev_body)
    ):
        profile = select_reasoning_profile(1, 0.95)
        resolved_topo = _resolve_topology_heuristic(body, raw_delta, prev_body=prev_body)
        return GateDecision(
            should_update=False,
            thinking_move="framing",
            complexity=1,
            label_mass=0.95,
            need_rag=False,
            profile=profile,
            gate_ms=gate_ms,
            fallback=True,
            entry_mode=topology_to_entry_mode(resolved_topo),
            topology=resolved_topo,
            topology_source="structural_heuristic",
        )
    if len(body.strip()) < 6 or (has_nodes and len(delta) < 6):
        profile = select_reasoning_profile(1, 0.95)
        resolved_topo = _resolve_topology_heuristic(body, raw_delta, prev_body=prev_body)
        return GateDecision(
            should_update=False,
            thinking_move="framing",
            complexity=1,
            label_mass=0.95,
            need_rag=False,
            profile=profile,
            gate_ms=gate_ms,
            fallback=True,
            entry_mode=topology_to_entry_mode(resolved_topo),
            topology=resolved_topo,
            topology_source="structural_heuristic",
        )

    move: ThinkingMove = "framing"
    if any(k in delta for k in ("方案", "或者", "备选", "路线", "option", "versus", "vs")):
        move = "branching"
    elif any(k in delta for k in ("但是", "风险", "缺点", "代价", "优势", "好处", "支撑", "不过", "然而")):
        move = "weighing"
    elif any(k in delta for k in ("结论", "决定", "最终", "综上", "因此", "选择")):
        move = "concluding"

    complexity = 2
    if len(delta) > 80 or move in ("branching", "weighing"):
        complexity = 3
    if len(delta) > 180 or ("但是" in delta and "方案" in delta):
        complexity = 5

    need_rag = any(
        k in body
        for k in ("之前", "以前", "过去", "经验", "习惯", "偏好", "部署", "方案", "架构", "历史", "上次", "参考", "复盘", "优化")
    ) or len(body) >= 24

    mass = 0.88 if complexity <= 4 else 0.76
    profile = select_reasoning_profile(complexity, mass)
    resolved_topo = _resolve_topology_heuristic(body, raw_delta, prev_body=prev_body)
    return GateDecision(
        should_update=True,
        thinking_move=move,
        complexity=complexity,
        label_mass=mass,
        need_rag=need_rag,
        profile=profile,
        gate_ms=gate_ms,
        fallback=True,
        entry_mode=topology_to_entry_mode(resolved_topo),
        topology=resolved_topo,
        topology_source="structural_heuristic",
    )


def _extract_decision_entry(payload: dict[str, Any], key: str, index: int) -> dict[str, Any]:
    """兼容 SGLang 1.0 /v1/decisions 的 answers(dict) 及旧式 list（decisions/results/outputs）。"""
    decisions = (
        payload.get("answers")
        or payload.get("decisions")
        or payload.get("results")
        or payload.get("outputs")
    )
    if isinstance(decisions, dict):
        entry = decisions.get(key)
        return entry if isinstance(entry, dict) else {}
    if isinstance(decisions, list):
        for item in decisions:
            if isinstance(item, dict) and (item.get("name") == key or item.get("id") == key):
                return item
        if 0 <= index < len(decisions) and isinstance(decisions[index], dict):
            return decisions[index]
    return {}


def _extract_decision_entry_strict(payload: dict[str, Any], key: str) -> dict[str, Any] | None:
    """严格按键名提取 SGLang /v1/decisions 条目（不做下标兜底，避免误读无关门控响应）。"""
    decisions = (
        payload.get("answers")
        or payload.get("decisions")
        or payload.get("results")
        or payload.get("outputs")
    )
    if isinstance(decisions, dict):
        entry = decisions.get(key)
        return entry if isinstance(entry, dict) else None
    if isinstance(decisions, list):
        for item in decisions:
            if isinstance(item, dict) and (item.get("id") == key or item.get("name") == key):
                return item
    return None


def _parse_yes_no_entry(entry: dict[str, Any], *, default: bool) -> tuple[bool, float]:
    """解析 SGLang yes_no 决策条目，返回 (判定布尔值, 正向置信度)。"""
    if "value" in entry or "answer" in entry:
        raw = entry.get("value", entry.get("answer", default))
        flag = raw.strip().lower() in ("yes", "true", "1", "是") if isinstance(raw, str) else bool(raw)
        conf_raw = entry.get("confidence", entry.get("label_mass", 1.0 if flag else 0.0))
        try:
            return flag, max(0.0, min(1.0, float(conf_raw)))
        except (TypeError, ValueError):
            return flag, 1.0 if flag else 0.0
    probs = entry.get("probabilities")
    if isinstance(probs, dict):
        yes_p = float(probs.get("yes", probs.get("Yes", 0.0)) or 0.0)
        no_p = float(probs.get("no", probs.get("No", 0.0)) or 0.0)
        return yes_p >= no_p, max(0.0, min(1.0, yes_p))
    return default, 1.0 if default else 0.0


def _should_trust_env(base_url: str) -> bool:
    """本机、局域网、Tailscale 与离线模式默认直连，统一复用 agent_runtime 代理绕过判定。"""
    from .agent_runtime import should_trust_env

    return should_trust_env(base_url)


# ———————————————————— 训推共享 :30001 认知门控与旁路参考题型常量 ————————————————————
# 线上 DecisionGateClient 发给 :30001/v1/decisions 的问题文案、选项键名与评分档位描述，
# 与离线个人数据集（thinking_routing_cases / AgentJev 导出）严格共用本组常量，杜绝训推漂移。

GATE_QUESTION_ORDER: tuple[str, ...] = (
    "should_update",
    "thinking_move",
    "complexity",
    "need_rag",
    "topology",
)

GATE_THINKING_MOVE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("framing", "界定核心议题或摆事实约束"),
    ("branching", "展开新的备选方案或路径分叉"),
    ("weighing", "权衡方案的支撑理由或潜在风险代价"),
    ("concluding", "收敛取舍或形成阶段性结论"),
)

GATE_COMPLEXITY_LEVELS: tuple[str, ...] = (
    "极简短句、闲聊、单一日常记录或顺延补充（1-2张卡即可，无需深度思考）",
    "清晰的单点想法、简单计划或局部事实补充",
    "包含多个备选方案对比或明确优缺点分析",
    "多维约束条件与较复杂的利弊权衡",
    "高度复杂的系统性决策，含多重隐含前提与尖锐价值冲突",
)

GATE_TOPOLOGY_OPTIONS: tuple[tuple[str, str], ...] = (
    ("concept_hierarchy", "概念总分拆解：学习新概念、模块综述、总括+分项列举（如前置知识、架构组成、三大瓶颈）"),
    ("causal_derivation", "公理/公式推导链：数学定义、符号推导、求导证明、手算算例或源码因果追踪"),
    ("tradeoff_decision", "多方案权衡：多个竞争备选路径对比、架构选型或明确优缺点取舍"),
    ("action_breakdown", "目标行动拆解：日常工作进展、开发记录、打算或待办排期（如今天做什么、晚上学什么）"),
    ("free_reflection", "复盘梳理：日常随笔、会议纪要、经历复盘或个人观点判断"),
)

# 兼容保留历史 3 类 entry_mode 选项常量（仅用于旧训练夹具兼容，线上门控使用 GATE_TOPOLOGY_OPTIONS）。
GATE_ENTRY_MODE_OPTIONS: tuple[tuple[str, str], ...] = (
    ("daily_plan", "日常工作进展、开发记录、打算或待办计划（如今天做什么、晚上学什么）"),
    ("decision", "多方案对比、架构选型或明确的优缺点权衡取舍"),
    ("reflection", "会议纪要、流程梳理、概念思考或经历复盘"),
)

GATE_QUESTION_SPECS: dict[str, dict[str, Any]] = {
    "should_update": {
        "id": "should_update",
        "sglang_type": "yes_no",
        "agentjev_type": "noul",
        "question": "新增或删减文本是否引入了新的完整事实、议题、备选方案、利弊论据、明显转折，或删去了既有论点（若仅为措辞微调、引导词或未写完半句如“包括如何借助”则选 no）？",
        "yes": "引入了新的完整实质思考内容或删去了既有观点，需要增量更新或对账思考图谱",
        "no": "仅措辞微调、引导词停顿或未写完半句，无需更新图谱",
    },
    "thinking_move": {
        "id": "thinking_move",
        "sglang_type": "choice",
        "agentjev_type": "choice",
        "question": "识别当前思考推进动作：",
        "options": GATE_THINKING_MOVE_OPTIONS,
    },
    "complexity": {
        "id": "complexity",
        "sglang_type": "score",
        "agentjev_type": "score",
        "question": "这段新增文本的思维推理复杂度有多高？短句和日常随笔选低分，多方案冲突与隐含前提选高分。",
        "levels": GATE_COMPLEXITY_LEVELS,
    },
    "need_rag": {
        "id": "need_rag",
        "sglang_type": "yes_no",
        "agentjev_type": "noul",
        "question": "当前段落是否涉及个人过往经验、长期约束或需要对照历史资料？",
        "yes": "需要检索历史日记、复盘经验或已收集资料作旁路参考",
        "no": "纯当下新话题，无需检索历史资料",
    },
    "topology": {
        "id": "topology",
        "sglang_type": "choice",
        "agentjev_type": "choice",
        "question": "优先根据【本轮新增片段】（无新增时看当前正文）判断最适合表达这段思考的思维拓扑类型：",
        "options": GATE_TOPOLOGY_OPTIONS,
    },
    "entry_mode": {
        "id": "entry_mode",
        "sglang_type": "choice",
        "agentjev_type": "choice",
        "question": "优先根据【本轮新增片段】（无新增时看当前正文）判断当前这一段的写作场景类型：",
        "options": GATE_ENTRY_MODE_OPTIONS,
    },
}

SIDECAR_SNIPPET_MAX_CHARS = 160
SIDECAR_REL_QUESTION_TEMPLATE = "历史记录「{title}：{snippet}」对当前思考是否具备直接参考价值？"
SIDECAR_REL_YES_DESC = "与当前议题、方案或约束直接相关，值得做旁路参考"
SIDECAR_REL_NO_DESC = "无关或参考价值低"
SIDECAR_TAG_QUESTION_TEMPLATE = "判断历史记录「{title}」与当前思考的关系类型："
SIDECAR_TAG_OPTIONS: tuple[tuple[str, str], ...] = (
    ("similar_case", "相似经历或同类经验"),
    ("view_shift", "与过往观点或偏好发生变化"),
    ("archived_attempt", "曾放弃或归档过的尝试"),
)


def build_sglang_gate_questions() -> list[dict[str, Any]]:
    """构造发送给 :30001/v1/decisions 的标准门控问题列表（与离线训练共享常量）。"""
    result: list[dict[str, Any]] = []
    for qid in GATE_QUESTION_ORDER:
        spec = GATE_QUESTION_SPECS[qid]
        qtype = spec["sglang_type"]
        if qtype == "yes_no":
            result.append(
                {
                    "id": qid,
                    "type": "yes_no",
                    "question": spec["question"],
                    "yes": spec["yes"],
                    "no": spec["no"],
                }
            )
        elif qtype == "choice":
            result.append(
                {
                    "id": qid,
                    "type": "choice",
                    "question": spec["question"],
                    "options": [
                        {"name": name, "description": desc}
                        for name, desc in spec["options"]
                    ],
                }
            )
        elif qtype == "score":
            result.append(
                {
                    "id": qid,
                    "type": "score",
                    "question": spec["question"],
                    "levels": list(spec["levels"]),
                }
            )
    return result


def build_agentjev_gate_question(question_id: str) -> dict[str, Any]:
    """按训推共享常量构造 AgentJev 离线训练问题定义（choice / score / noul）。"""
    spec = GATE_QUESTION_SPECS.get(question_id)
    if spec is None:
        raise ValueError(f"未知的思考网关问题标识：{question_id!r}")
    qtype = spec["agentjev_type"]
    if qtype == "noul":
        return {
            "type": "noul",
            "instructions": spec["question"],
        }
    if qtype == "choice":
        return {
            "type": "choice",
            "instructions": spec["question"],
            "criteria": {name: desc for name, desc in spec["options"]},
        }
    if qtype == "score":
        return {
            "type": "score",
            "instructions": spec["question"],
            "criteria": list(spec["levels"]),
        }
    raise ValueError(f"不支持的门控问题类型：{qtype!r}")


RECONCILE_KEEP_QUESTION_TEMPLATE = (
    "思考卡片「[{kind}] {label}」是否仍被【当前剩余正文】实质支撑"
    "（若其依据已出现在【本轮删减内容】中且当前剩余正文不再提及，则选 no）？"
)
RECONCILE_KEEP_YES_DESC = "当前剩余正文仍实质支撑该卡片内容，应保留"
RECONCILE_KEEP_NO_DESC = "支撑依据已删改且当前剩余正文不再提及，应移除"


@dataclass(frozen=True)
class ReconcileDecisionResult:
    """0.6B 决策网关零输出逐卡删减对账结果。"""

    remove_node_ids: list[str]
    reconcile_ms: float
    checked_count: int
    source: Literal["decision_gate", "mock_lexical"] = "decision_gate"


def build_sglang_deletion_reconcile_questions(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """构造发送给 :30001/v1/decisions 的逐卡保留判别问题（共享正文前缀，单次 Prefill 零输出）。"""
    questions: list[dict[str, Any]] = []
    for idx, node in enumerate(nodes):
        kind = str(node.get("kind") or "fact")
        label = str(node.get("label") or "").strip()[:120]
        ev = node.get("evidence")
        quote = str(ev.get("quote") or "").strip()[:80] if isinstance(ev, dict) else ""
        desc = f"{label}（原引用：{quote}）" if quote else label
        questions.append(
            {
                "id": f"keep_{idx}",
                "type": "yes_no",
                "question": RECONCILE_KEEP_QUESTION_TEMPLATE.format(kind=kind, label=desc),
                "yes": RECONCILE_KEEP_YES_DESC,
                "no": RECONCILE_KEEP_NO_DESC,
            }
        )
    return questions


def _lexical_should_remove_node(
    node: dict[str, Any],
    *,
    raw_text: str,
    deleted_text: str,
) -> bool:
    """本地词法 2-gram 支撑度判别（供 MockThinkingEngine 与离线回退使用，严格跳过非正文节点）。"""
    if is_non_body_origin_node(node) or node.get("kind") == "ghost_question":
        return False
    ev = node.get("evidence")
    probe = (
        str(ev.get("quote") or "")
        if isinstance(ev, dict) and ev.get("quote")
        else str(node.get("label") or "")
    )
    norm_probe = _normalize_for_quote_match(probe)
    if not norm_probe:
        probe_no_ws = re.sub(r"\s+", "", probe)
        if not probe_no_ws:
            return False
        raw_no_ws = re.sub(r"\s+", "", raw_text)
        return probe_no_ws not in raw_no_ws
    norm_raw = _normalize_for_quote_match(raw_text)
    if not norm_raw:
        return True
    if norm_probe in norm_raw:
        return False
    norm_del = _normalize_for_quote_match(deleted_text)
    grams = [norm_probe[i : i + 2] for i in range(max(1, len(norm_probe) - 1))]
    raw_hits = sum(1 for g in grams if g in norm_raw)
    del_hits = sum(1 for g in grams if g in norm_del)
    raw_ratio = raw_hits / len(grams)
    del_ratio = del_hits / len(grams)
    return raw_ratio < 0.35 and (del_ratio >= 0.35 or len(norm_raw) < 6)


def reconcile_deletion_lexical(
    graph: dict[str, Any],
    *,
    raw_text: str,
    deleted_text: str,
    candidates: list[dict[str, Any]] | None = None,
) -> list[str]:
    """在无 :30001 决策网关（云端/代理模式）或网关超时时，确定性筛出失效 body 节点及悬空盲点 ID。

    严格遵守 Spec v2 不变量 #1：绝不移除任何非正文来源节点（node_input / reference / ai_diverged / source / candidate）。
    """
    state = normalize_graph_state(graph)
    nodes = state["nodes"]
    if not nodes:
        return []
    by_id = {str(n.get("id") or ""): n for n in nodes if n.get("id")}

    protected_ancestors = collect_protected_ancestor_ids(state)

    if not (raw_text or "").strip():
        return [
            str(n["id"])
            for n in nodes
            if n.get("id")
            and not is_non_body_origin_node(n)
            and str(n["id"]) not in protected_ancestors
        ]

    pool = (
        candidates
        if candidates is not None
        else collect_reconcile_candidate_nodes(state, raw_text)
    )
    remove_ids: list[str] = []
    removed_set: set[str] = set()
    for node in pool:
        nid = str(node.get("id") or "")
        if not nid or nid in removed_set:
            continue
        if is_non_body_origin_node(node) or nid in protected_ancestors:
            continue
        if _lexical_should_remove_node(node, raw_text=raw_text, deleted_text=deleted_text):
            remove_ids.append(nid)
            removed_set.add(nid)

    # 级联回收挂在待删父节点下的 body 盲点卡（以及正文几乎全删且父节点已消失的悬空盲点）
    expanded = True
    while expanded:
        expanded = False
        for node in nodes:
            nid = str(node.get("id") or "")
            if not nid or nid in removed_set or is_non_body_origin_node(node):
                continue
            if node.get("kind") != "ghost_question":
                continue
            parent_id = node.get("parent_id")
            if isinstance(parent_id, str) and parent_id in removed_set:
                remove_ids.append(nid)
                removed_set.add(nid)
                expanded = True
                continue
            if (not parent_id or parent_id not in by_id) and len(_normalize_for_quote_match(raw_text)) < 6:
                remove_ids.append(nid)
                removed_set.add(nid)
                expanded = True

    return remove_ids


def build_sglang_sidecar_questions(candidates: list[SidecarCandidate]) -> list[dict[str, Any]]:
    """构造发送给 :30001/v1/decisions 的旁路参考相关性与关系标签问题列表。"""
    questions: list[dict[str, Any]] = []
    for idx, cand in enumerate(candidates):
        questions.append(
            {
                "id": f"rel_{idx}",
                "type": "yes_no",
                "question": SIDECAR_REL_QUESTION_TEMPLATE.format(
                    title=cand.title,
                    snippet=cand.snippet[:SIDECAR_SNIPPET_MAX_CHARS],
                ),
                "yes": SIDECAR_REL_YES_DESC,
                "no": SIDECAR_REL_NO_DESC,
            }
        )
        questions.append(
            {
                "id": f"tag_{idx}",
                "type": "choice",
                "question": SIDECAR_TAG_QUESTION_TEMPLATE.format(title=cand.title),
                "options": [
                    {"name": name, "description": desc}
                    for name, desc in SIDECAR_TAG_OPTIONS
                ],
            }
        )
    return questions


def build_agentjev_sidecar_rel_question(title: str, snippet: str) -> dict[str, Any]:
    """按训推共享常量构造旁路参考相关性（rel）AgentJev 是非题定义。"""
    return {
        "type": "noul",
        "instructions": SIDECAR_REL_QUESTION_TEMPLATE.format(
            title=title,
            snippet=snippet[:SIDECAR_SNIPPET_MAX_CHARS],
        ),
    }


def build_agentjev_sidecar_tag_question(title: str) -> dict[str, Any]:
    """按训推共享常量构造旁路参考关系类型（tag）AgentJev 选择题定义。"""
    return {
        "type": "choice",
        "instructions": SIDECAR_TAG_QUESTION_TEMPLATE.format(title=title),
        "criteria": {name: desc for name, desc in SIDECAR_TAG_OPTIONS},
    }


class DecisionGateClient:
    """SGLang :30001 /v1/decisions 零输出 Token 毫秒级决策网关客户端。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout: float = 2.5,
        transport: httpx.AsyncBaseTransport | None = None,
        enabled: bool = True,
        cooldown_seconds: float = DECISION_GATE_COOLDOWN_SECONDS,
    ) -> None:
        env_decision_url = (os.environ.get("PENSIEVE_DECISION_BASE_URL") or "").strip()
        self.explicitly_configured = bool((base_url or "").strip() or env_decision_url)
        raw_base = (base_url or env_decision_url or DEFAULT_DECISION_BASE_URL).rstrip("/")
        if raw_base.endswith("/v1"):
            raw_base = raw_base[:-3]
        self.base_url = raw_base
        self.model = model or os.environ.get("PENSIEVE_DECISION_MODEL") or DEFAULT_DECISION_MODEL
        self.api_key = api_key if api_key is not None else os.environ.get("PENSIEVE_DECISION_API_KEY", "")
        self.timeout = timeout
        self._transport = transport
        self.enabled = enabled
        self._cooldown_seconds = max(0.0, float(cooldown_seconds))
        self._unreachable_until: float = 0.0

    def _headers(self) -> dict[str, str]:
        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"
        return headers

    def _should_short_circuit(self) -> bool:
        if not self.enabled:
            return True
        if self._transport is None and self._unreachable_until > 0.0 and time.monotonic() < self._unreachable_until:
            return True
        return False

    def _record_connect_failure(self) -> None:
        if self._transport is None and self._cooldown_seconds > 0.0:
            self._unreachable_until = time.monotonic() + self._cooldown_seconds

    def _record_reachable(self) -> None:
        self._unreachable_until = 0.0

    async def evaluate_turn(
        self,
        *,
        body: str,
        prev_body: str,
        graph_summary: str,
    ) -> GateDecision:
        if self._should_short_circuit():
            return _heuristic_gate_decision(body, prev_body, graph_summary, gate_ms=0.0)
        started = time.perf_counter()
        deletion = analyze_body_deletion(prev_body, body)
        has_nodes = _graph_summary_has_nodes(graph_summary)
        force_deletion_pass = has_nodes and deletion.is_significant
        delta = deletion.added_text if deletion.is_significant else compute_text_delta(prev_body, body)
        if deletion.is_significant:
            input_parts = [
                f"当前正文全貌（截断）：{body[-1200:]}",
                f"本轮删减内容：{deletion.deleted_text[-500:]}",
            ]
            if delta.strip():
                input_parts.append(f"本轮新增片段：{delta[-500:]}")
            input_parts.append(f"已有图谱摘要：{graph_summary[:600]}")
            gate_input = "\n".join(input_parts)
        else:
            gate_input = (
                f"当前正文全貌（截断）：{body[-1200:]}\n"
                f"本轮新增片段：{delta[-500:]}\n"
                f"已有图谱摘要：{graph_summary[:600]}"
            )
        request_payload = {
            "model": self.model,
            "input": gate_input,
            "questions": build_sglang_gate_questions(),
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
                trust_env=_should_trust_env(self.base_url),
            ) as client:
                response = await client.post(
                    f"{self.base_url}/v1/decisions",
                    headers=self._headers(),
                    json=request_payload,
                )
            gate_ms = (time.perf_counter() - started) * 1000.0
            if response.status_code != 200:
                return _heuristic_gate_decision(body, prev_body, graph_summary, gate_ms=gate_ms)
            data = response.json()
            if not isinstance(data, dict):
                return _heuristic_gate_decision(body, prev_body, graph_summary, gate_ms=gate_ms)
            self._record_reachable()
            decision = self._parse_turn_response(
                data,
                gate_ms=gate_ms,
                delta=delta,
                full_body=body,
                prev_body=prev_body,
                graph_summary=graph_summary,
            )
            if force_deletion_pass:
                # 正文相对上轮明显缩短且画布仍有节点：自动放行门控进行语义对账；纯删减时避免误触发旁路 RAG
                pure_deletion = not delta.strip()
                return GateDecision(
                    should_update=True,
                    thinking_move=decision.thinking_move,
                    complexity=decision.complexity,
                    label_mass=decision.label_mass,
                    need_rag=False if pure_deletion else decision.need_rag,
                    profile=decision.profile,
                    gate_ms=decision.gate_ms,
                    fallback=decision.fallback,
                    entry_mode=decision.entry_mode,
                    topology=decision.topology,
                    topology_source=decision.topology_source,
                )
            return decision
        except httpx.ConnectError:
            self._record_connect_failure()
            gate_ms = (time.perf_counter() - started) * 1000.0
            return _heuristic_gate_decision(body, prev_body, graph_summary, gate_ms=gate_ms)
        except Exception:
            gate_ms = (time.perf_counter() - started) * 1000.0
            return _heuristic_gate_decision(body, prev_body, graph_summary, gate_ms=gate_ms)

    def _parse_turn_response(
        self,
        data: dict[str, Any],
        *,
        gate_ms: float,
        delta: str = "",
        full_body: str = "",
        prev_body: str = "",
        graph_summary: str = "",
    ) -> GateDecision:
        q_update = _extract_decision_entry(data, "should_update", 0)
        q_move = _extract_decision_entry(data, "thinking_move", 1)
        q_comp = _extract_decision_entry(data, "complexity", 2)
        q_rag = _extract_decision_entry(data, "need_rag", 3)
        q_topology = _extract_decision_entry_strict(data, "topology")
        q_mode = _extract_decision_entry_strict(data, "entry_mode")
        if q_topology is None and q_mode is None:
            q_topology = _extract_decision_entry(data, "topology", 4)

        should_update, _ = _parse_yes_no_entry(q_update, default=True)

        raw_move_val = q_move.get("choice", q_move.get("value", q_move.get("answer")))
        if not raw_move_val and isinstance(q_move.get("probabilities"), dict) and q_move["probabilities"]:
            raw_move_val = max(q_move["probabilities"].items(), key=lambda kv: float(kv[1] or 0.0))[0]
        raw_move = str(raw_move_val or "framing").strip().lower()
        thinking_move: ThinkingMove = raw_move if raw_move in VALID_THINKING_MOVES else "framing"  # type: ignore[assignment]

        topology: ThinkingTopology
        topology_source: TopologySource
        raw_topo_val = (
            q_topology.get("choice", q_topology.get("value", q_topology.get("answer")))
            if isinstance(q_topology, dict)
            else None
        )
        if not raw_topo_val and isinstance(q_topology, dict) and isinstance(q_topology.get("probabilities"), dict) and q_topology["probabilities"]:
            raw_topo_val = max(q_topology["probabilities"].items(), key=lambda kv: float(kv[1] or 0.0))[0]
        raw_topo = str(raw_topo_val or "").strip().lower()

        raw_mode_val = (
            q_mode.get("choice", q_mode.get("value", q_mode.get("answer")))
            if isinstance(q_mode, dict)
            else None
        )
        if not raw_mode_val and isinstance(q_mode, dict) and isinstance(q_mode.get("probabilities"), dict) and q_mode["probabilities"]:
            raw_mode_val = max(q_mode["probabilities"].items(), key=lambda kv: float(kv[1] or 0.0))[0]
        raw_mode = str(raw_mode_val or "").strip().lower()

        if raw_topo in VALID_THINKING_TOPOLOGIES:
            topology = raw_topo  # type: ignore[assignment]
            topology_source = "sglang_gate"
            entry_mode = topology_to_entry_mode(topology)
        elif raw_topo in VALID_ENTRY_MODES:
            entry_mode = raw_topo  # type: ignore[assignment]
            topology = ENTRY_MODE_TO_TOPOLOGY[entry_mode]
            topology_source = "sglang_gate"
        elif raw_mode in VALID_ENTRY_MODES:
            entry_mode = raw_mode  # type: ignore[assignment]
            topology = ENTRY_MODE_TO_TOPOLOGY[entry_mode]
            topology_source = "sglang_gate"
        else:
            topology = _resolve_topology_heuristic(full_body or delta, delta, prev_body=prev_body)
            topology_source = "structural_heuristic"
            entry_mode = topology_to_entry_mode(topology)

        # 纠偏 0.6B 对无对比信号约束文本的 tradeoff_decision 过度先验偏置
        has_existing_options = (
            '"kind":"option"' in graph_summary or '"kind": "option"' in graph_summary
        )
        if (
            topology == "tradeoff_decision"
            and topology_source == "sglang_gate"
            and not has_existing_options
            and not has_tradeoff_decision_signal(full_body or delta)
        ):
            topology = _resolve_topology_heuristic(full_body or delta, delta, prev_body=prev_body)
            if topology == "tradeoff_decision":
                topology = "free_reflection"
            topology_source = "structural_heuristic"
            entry_mode = topology_to_entry_mode(topology)

        # SGLang 1.0 DecisionScoreQuestion 的 levels 索引为 0..4（score 期望值在 0.0..4.0），需 +1 映射到 1..5 档
        if "value" in q_comp or "answer" in q_comp:
            raw_score = q_comp.get("value", q_comp.get("answer", 2))
            zero_based = False
        elif "score" in q_comp and q_comp["score"] is not None:
            raw_score = q_comp["score"]
            probs = q_comp.get("probabilities")
            zero_based = q_comp.get("type") == "score" or (isinstance(probs, dict) and "0" in probs)
        else:
            raw_score = 2
            zero_based = False
        try:
            numeric_score = int(round(float(raw_score))) + (1 if zero_based else 0)
            complexity = max(1, min(5, numeric_score))
        except (TypeError, ValueError):
            complexity = 2

        # 纠偏 0.6B 对短句的中间档先验偏置：简短无对比/权衡关键词的单句增量优先走极速直出（effort="off"）
        clean_delta = delta.strip()
        has_tradeoff_signal = any(
            k in clean_delta
            for k in ("方案", "对比", "备选", "权衡", "利弊", "缺点", "风险", "代价", "但是", "然而", "纠结", "冲突", "vs", "versus")
        )
        if zero_based and clean_delta and len(clean_delta) < 40 and not has_tradeoff_signal:
            complexity = min(complexity, 2)

        raw_mass = q_comp.get("label_mass", data.get("label_mass", 0.90))
        try:
            label_mass = max(0.0, min(1.0, float(raw_mass)))
        except (TypeError, ValueError):
            label_mass = 0.90

        need_rag, _ = _parse_yes_no_entry(q_rag, default=False)

        profile = select_reasoning_profile(complexity, label_mass)
        return GateDecision(
            should_update=should_update,
            thinking_move=thinking_move,
            complexity=complexity,
            label_mass=label_mass,
            need_rag=need_rag,
            profile=profile,
            gate_ms=gate_ms,
            fallback=False,
            entry_mode=entry_mode,
            topology=topology,
            topology_source=topology_source,
        )

    async def filter_sidecar_candidates(
        self,
        *,
        query: str,
        candidates: list[SidecarCandidate],
        target_node_id: str | None = None,
    ) -> list[SidecarHint]:
        """用 :30001 /v1/decisions 对 Top-5 旁路候选打相关性分与关系标签，保留 <= 2 条。"""
        if not candidates:
            return []
        top5 = candidates[:5]
        if self._should_short_circuit():
            return self._fallback_sidecar_hints(top5, target_node_id=target_node_id)
        questions = build_sglang_sidecar_questions(top5)
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
                trust_env=_should_trust_env(self.base_url),
            ) as client:
                response = await client.post(
                    f"{self.base_url}/v1/decisions",
                    headers=self._headers(),
                    json={
                        "model": self.model,
                        "input": f"当前思考片段：{query[-800:]}",
                        "questions": questions,
                    },
                )
            if response.status_code != 200:
                return self._fallback_sidecar_hints(top5, target_node_id=target_node_id)
            data = response.json()
            if not isinstance(data, dict):
                return self._fallback_sidecar_hints(top5, target_node_id=target_node_id)
            self._record_reachable()
            hints: list[SidecarHint] = []
            for idx, cand in enumerate(top5):
                rel_entry = _extract_decision_entry(data, f"rel_{idx}", idx * 2)
                tag_entry = _extract_decision_entry(data, f"tag_{idx}", idx * 2 + 1)
                is_rel, yes_conf = _parse_yes_no_entry(rel_entry, default=False)
                conf = float(rel_entry.get("confidence", yes_conf if "probabilities" in rel_entry else rel_entry.get("label_mass", cand.score)))
                if not is_rel or conf < 0.65:
                    continue
                raw_tag_val = tag_entry.get("choice", tag_entry.get("value", tag_entry.get("answer", "similar_case")))
                raw_tag = str(raw_tag_val or "similar_case").strip().lower()
                relation: RagRelation = raw_tag if raw_tag in VALID_RAG_RELATIONS else "similar_case"  # type: ignore[assignment]
                hints.append(
                    SidecarHint(
                        ref_id=cand.ref_id,
                        source_type=cand.source_type,
                        source_id=cand.source_id,
                        title=cand.title,
                        snippet=cand.snippet,
                        relation=relation,
                        confidence=min(1.0, max(0.0, conf)),
                        target_node_id=target_node_id,
                        created_at=cand.created_at,
                        metadata=cand.metadata,
                    )
                )
            hints.sort(key=lambda h: h.confidence, reverse=True)
            return hints[:2]
        except httpx.ConnectError:
            self._record_connect_failure()
            return self._fallback_sidecar_hints(top5, target_node_id=target_node_id)
        except Exception:
            return self._fallback_sidecar_hints(top5, target_node_id=target_node_id)

    def _fallback_sidecar_hints(
        self,
        candidates: list[SidecarCandidate],
        *,
        target_node_id: str | None,
    ) -> list[SidecarHint]:
        hints: list[SidecarHint] = []
        for cand in candidates[:2]:
            if cand.score < 0.15:
                continue
            relation: RagRelation = "similar_case"
            if any(k in cand.snippet for k in ("放弃", "废弃", "回退", "不采纳")):
                relation = "archived_attempt"
            elif any(k in cand.snippet for k in ("改变", "不同", "以前认为", "调整")):
                relation = "view_shift"
            hints.append(
                SidecarHint(
                    ref_id=cand.ref_id,
                    source_type=cand.source_type,
                    source_id=cand.source_id,
                    title=cand.title,
                    snippet=cand.snippet,
                    relation=relation,
                    confidence=min(0.95, max(0.5, float(cand.score))),
                    target_node_id=target_node_id,
                    created_at=cand.created_at,
                    metadata=cand.metadata,
                )
            )
        return hints

    async def reconcile_deletion_candidates(
        self,
        *,
        body: str,
        deleted_text: str,
        candidates: list[dict[str, Any]],
    ) -> ReconcileDecisionResult | None:
        """用 :30001 /v1/decisions 对受删改影响的 body 归纳/失配卡做单次 Prefill 零输出逐卡判别。

        若网关不可用或响应未包含预期的 ``keep_*`` 题目，返回 ``None`` 以便上层无缝回退至 :30000 主模型。
        """
        eligible = [n for n in candidates if not is_non_body_origin_node(n) and n.get("id")][:12]
        if not eligible:
            return ReconcileDecisionResult(remove_node_ids=[], reconcile_ms=0.0, checked_count=0)
        if self._should_short_circuit():
            return None
        started = time.perf_counter()
        questions = build_sglang_deletion_reconcile_questions(eligible)
        input_text = (
            f"【当前剩余正文】\n{(body or '')[-2000:]}\n\n"
            f"【本轮删减内容】\n{(deleted_text or '')[-800:]}"
        )
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
                trust_env=_should_trust_env(self.base_url),
            ) as client:
                response = await client.post(
                    f"{self.base_url}/v1/decisions",
                    headers=self._headers(),
                    json={
                        "model": self.model,
                        "input": input_text,
                        "questions": questions,
                    },
                )
            reconcile_ms = (time.perf_counter() - started) * 1000.0
            if response.status_code != 200:
                return None
            data = response.json()
            if not isinstance(data, dict):
                return None
            self._record_reachable()
            remove_ids: list[str] = []
            for idx, node in enumerate(eligible):
                entry = _extract_decision_entry_strict(data, f"keep_{idx}")
                if entry is None:
                    return None
                probs = entry.get("probabilities")
                if isinstance(probs, dict) and any(k in probs for k in ("yes", "Yes", "no", "No")):
                    yes_p = float(probs.get("yes", probs.get("Yes", 0.0)) or 0.0)
                    no_p = float(probs.get("no", probs.get("No", max(0.0, 1.0 - yes_p))) or 0.0)
                    still_supported = yes_p >= no_p
                    no_conf = no_p
                else:
                    still_supported, conf = _parse_yes_no_entry(entry, default=True)
                    no_conf = conf if not still_supported else max(0.0, 1.0 - conf)
                if not still_supported and no_conf >= 0.55:
                    remove_ids.append(str(node["id"]))
            return ReconcileDecisionResult(
                remove_node_ids=remove_ids,
                reconcile_ms=reconcile_ms,
                checked_count=len(eligible),
                source="decision_gate",
            )
        except (httpx.ConnectError, OSError):
            self._record_connect_failure()
            return None
        except Exception:
            return None

    async def predict_graph_choice(
        self,
        *,
        state_obj: dict[str, Any],
        questions: dict[str, Any],
    ) -> dict[str, Any] | None:
        """在用户完成本人分支拍板后，调用 :30001 /v1/decisions (0 输出 Token) 探测 0.6B 个人方案预判分布。

        严格与 tools/finetune_decision_gateway.py::query_replay_predictions 共享逐字节同构的
        canonical JSON state[:800] 与 choice options 结构，杜绝训推漂移；不可达时平滑返回 None。
        """
        if self._should_short_circuit():
            return None
        built = build_sglang_graph_choice_payload(self.model, state_obj, questions)
        if built is None:
            return None
        qid, option_keys, request_payload = built
        started = time.perf_counter()
        try:
            async with httpx.AsyncClient(
                timeout=min(self.timeout, 1.5),
                transport=self._transport,
                trust_env=_should_trust_env(self.base_url),
            ) as client:
                response = await client.post(
                    f"{self.base_url}/v1/decisions",
                    headers=self._headers(),
                    json=request_payload,
                )
            gate_ms = (time.perf_counter() - started) * 1000.0
            if response.status_code != 200:
                return None
            data = response.json()
            if not isinstance(data, dict):
                return None
            self._record_reachable()
            entry = _extract_decision_entry_strict(data, qid)
            if entry is None:
                entry = _extract_decision_entry(data, qid, 0)
            if not entry:
                return None
            norm_probs = _parse_choice_probabilities(entry, option_keys)
            if norm_probs is None:
                return None
            top_oid = max(option_keys, key=lambda k: norm_probs[k])
            return {
                "question_id": qid,
                "predicted_option_id": top_oid,
                "predicted_prob": round(norm_probs[top_oid], 4),
                "probabilities": {k: round(norm_probs[k], 6) for k in option_keys},
                "gate_ms": round(gate_ms, 2),
                "source": "sglang_decisions",
            }
        except (httpx.ConnectError, OSError):
            self._record_connect_failure()
            return None
        except Exception:
            return None


def build_sglang_graph_choice_payload(
    model: str,
    state_obj: dict[str, Any],
    questions: dict[str, Any],
) -> tuple[str, list[str], dict[str, Any]] | None:
    """将 graph_choice 样本的 state 与 questions 编译为与 0.6B 微调回放逐字同构的 /v1/decisions 请求体。"""
    if not isinstance(state_obj, dict) or not isinstance(questions, dict):
        return None
    for qid, q in questions.items():
        if not isinstance(q, dict) or q.get("type") != "choice":
            continue
        criteria = q.get("criteria")
        if not isinstance(criteria, dict) or len(criteria) < 2:
            continue
        option_keys = [str(k) for k in criteria.keys()]
        state_text = json.dumps(
            state_obj,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )[:800]
        payload = {
            "model": model,
            "input": state_text,
            "questions": [
                {
                    "id": str(qid),
                    "type": "choice",
                    "question": str(q.get("instructions") or ""),
                    "options": [
                        {"name": str(k), "description": str(desc)}
                        for k, desc in criteria.items()
                    ],
                }
            ],
        }
        return str(qid), option_keys, payload
    return None


def _parse_choice_probabilities(
    entry: dict[str, Any],
    option_keys: list[str],
) -> dict[str, float] | None:
    """从 SGLang /v1/decisions choice 条目提取并归一化合法概率分布。"""
    if len(option_keys) < 2:
        return None
    raw_probs = entry.get("probabilities")
    if isinstance(raw_probs, dict):
        mapped: dict[str, float] = {}
        for k in option_keys:
            val = raw_probs.get(k)
            if (
                val is not None
                and not isinstance(val, bool)
                and isinstance(val, (int, float))
                and math.isfinite(float(val))
                and float(val) >= 0.0
            ):
                mapped[k] = float(val)
        total = sum(mapped.values())
        if len(mapped) == len(option_keys) and total > 0.0:
            return {k: mapped[k] / total for k in option_keys}
    raw_choice = entry.get("choice", entry.get("value", entry.get("answer")))
    if isinstance(raw_choice, str) and raw_choice.strip() in option_keys:
        chosen = raw_choice.strip()
        conf_raw = entry.get("confidence", entry.get("label_mass", 0.78))
        try:
            conf = float(conf_raw)
        except (TypeError, ValueError):
            conf = 0.78
        conf = max(1.0 / len(option_keys) + 0.02, min(0.98, conf))
        other = (1.0 - conf) / max(1, len(option_keys) - 1)
        return {k: (conf if k == chosen else other) for k in option_keys}
    return None


_CLOUD_GATEWAY_MODEL_PREFIXES: tuple[str, ...] = (
    "auto/",
    "group/",
    "openai/",
    "anthropic/",
    "google/",
    "gemini/",
    "deepseek/",
    "openrouter/",
    "xai/",
    "volcengine/",
    "doubao/",
    "dashscope/",
    "bailian/",
    "zhipu/",
    "moonshot/",
    "minimax/",
)


def is_qwen3_model(model_name: str) -> bool:
    """判断模型标识或路径是否属于 Qwen3 / Qwen3.8 衍生系列（含 DaisyRose-27B，不区分大小写，排除 Qwen4）。"""
    lowered = (model_name or "").strip().lower()
    if "qwen4" in lowered:
        return False
    return "qwen3" in lowered or "daisyrose" in lowered


def is_qwen4_model(model_name: str) -> bool:
    """判断模型标识或路径是否属于 Qwen4 系列（不区分大小写）。"""
    lowered = (model_name or "").strip().lower()
    return "qwen4" in lowered


def _has_cloud_gateway_prefix(model_name: str) -> bool:
    """判断模型标识是否带本机多模型代理网关（LiteLLM / One-API / OpenRouter 等）的云端路由前缀。"""
    lowered = (model_name or "").strip().lower()
    return any(lowered.startswith(prefix) for prefix in _CLOUD_GATEWAY_MODEL_PREFIXES)


def classify_llm_dialect(base_url: str, model_name: str) -> LlmDialect:
    """按目标端点与模型系列判定请求体方言：
    仅本地/内网原生 SGLang 的 Qwen4/Qwen3 走满血协议；
    公网商业 API 或经本机代理网关转发的外部模型一律走标准 OpenAI 协议。
    """
    from .agent_runtime import is_local_or_private_url

    if is_local_or_private_url(base_url) and not _has_cloud_gateway_prefix(model_name):
        if is_qwen3_model(model_name):
            return "qwen3_sglang"
        if is_qwen4_model(model_name):
            return "qwen4_sglang"
    return "openai_cloud"


def _schema_cache_key(base_url: str, model: str) -> tuple[str, str]:
    return (base_url.rstrip("/").lower(), model.strip().lower())


def is_schema_unsupported(base_url: str, model: str) -> bool:
    """查询指定 (base_url, model) 是否已被记忆为不支持复杂 oneOf json_schema。"""
    return _schema_cache_key(base_url, model) in _SCHEMA_UNSUPPORTED_ENDPOINTS


def mark_schema_unsupported(base_url: str, model: str) -> None:
    """将不支持 json_schema 的端点记入进程级有界缓存，避免后续每次停笔都白费一次 400/422 往返。"""
    if len(_SCHEMA_UNSUPPORTED_ENDPOINTS) >= _SCHEMA_CAPABILITY_CACHE_MAX:
        _SCHEMA_UNSUPPORTED_ENDPOINTS.clear()
    _SCHEMA_UNSUPPORTED_ENDPOINTS.add(_schema_cache_key(base_url, model))


def clear_schema_capability_cache() -> None:
    """清空 json_schema 端点兼容记忆缓存（主要用于单测隔离与配置热切换）。"""
    _SCHEMA_UNSUPPORTED_ENDPOINTS.clear()


def _supports_cloud_reasoning_effort(model_name: str) -> bool:
    """判断公网云端模型是否明确支持标准 OpenAI reasoning_effort 字段。"""
    lowered = (model_name or "").strip().lower()
    if not lowered:
        return False
    return any(lowered.startswith(prefix) or f"/{prefix}" in lowered for prefix in _CLOUD_REASONING_EFFORT_PREFIXES)


def _build_fallback_attempts(request_payload: dict[str, Any]) -> list[dict[str, Any]]:
    """构造 400/422 多级降级重试队列：先剥离 json_schema，若仍被拒再剥离全部非标准扩展采样/思考字段。"""
    attempts: list[dict[str, Any]] = [request_payload]
    if "response_format" in request_payload:
        without_schema = copy.deepcopy(request_payload)
        without_schema.pop("response_format", None)
        attempts.append(without_schema)
    last_attempt = attempts[-1]
    if any(field in last_attempt for field in _EXTENDED_REQUEST_FIELDS):
        minimal = copy.deepcopy(last_attempt)
        for field in _EXTENDED_REQUEST_FIELDS:
            minimal.pop(field, None)
        if minimal != last_attempt:
            attempts.append(minimal)
    return attempts


def _normalize_chat_base_url(raw_base: str) -> str:
    """归一化 OpenAI 兼容主生成基础地址：
    仅当 URL 路径为空（如 http://127.0.0.1:30000 或 https://api.deepseek.com）时自动补齐 /v1；
    已包含明确 API 路径（如 /v1、/api/v3、/api/paas/v4、/v1beta/openai）时原样保留，避免误拼 /v1 导致 404。
    """
    cleaned = (raw_base or "").strip().rstrip("/")
    if not cleaned:
        return cleaned
    parsed = urlparse(cleaned)
    path = (parsed.path or "").rstrip("/")
    if not path:
        return f"{cleaned}/v1"
    return cleaned


class ThinkingStreamClient:
    """实时思考图谱流式 NDJSON 生成客户端（原生支持本地 SGLang Qwen4/Qwen3，自动兼容公网 OpenAI 协议 API）。"""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        model: str | None = None,
        api_key: str | None = None,
        timeout: float | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        from .agent_runtime import is_local_or_private_url

        raw_base = (
            base_url
            or os.environ.get("PENSIEVE_LLM_BASE_URL")
            or os.environ.get("LLM_BASE_URL")
            or DEFAULT_LLM_BASE_URL
        )
        self.base_url = _normalize_chat_base_url(raw_base)
        self.model = (
            model
            or os.environ.get("PENSIEVE_LLM_MODEL")
            or os.environ.get("LLM_MODEL")
            or DEFAULT_LLM_MODEL
        )
        self.api_key = (
            api_key
            if api_key is not None
            else (os.environ.get("PENSIEVE_LLM_API_KEY") or os.environ.get("LLM_API_KEY") or "EMPTY")
        )
        self._transport = transport
        self.is_local_endpoint = is_local_or_private_url(self.base_url)
        self.dialect: LlmDialect = classify_llm_dialect(self.base_url, self.model)
        if timeout is not None:
            self.timeout = float(timeout)
        else:
            env_timeout_raw = (os.environ.get("PENSIEVE_STREAM_TIMEOUT") or "").strip()
            resolved_timeout: float | None = None
            if env_timeout_raw:
                try:
                    cand = float(env_timeout_raw)
                    if math.isfinite(cand) and cand >= 5.0:
                        resolved_timeout = cand
                except ValueError:
                    resolved_timeout = None
            if resolved_timeout is not None:
                self.timeout = resolved_timeout
            else:
                self.timeout = QWEN4_STREAM_TIMEOUT if self.dialect == "qwen4_sglang" else DEFAULT_STREAM_TIMEOUT
        self.use_structured_output = os.environ.get("PENSIEVE_STRUCTURED_OUTPUT", "1").strip().lower() not in (
            "0",
            "false",
            "off",
            "no",
        )
        self.last_request_payload: dict[str, Any] | None = None
        self.last_cache_hit: bool | None = None
        self.last_finish_reason: str | None = None
        self.last_active_topic: str | None = None

    def build_request_payload(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        allow_remove: bool = False,
        structured_output: bool | None = None,
    ) -> dict[str, Any]:
        """构造 /v1/chat/completions 请求体：本地 SGLang 保留 XGrammar 与 Qwen4/Qwen3 专属字段，公网云端点自动清洗非标字段。"""
        if profile.effort not in VALID_REASONING_EFFORTS:
            raise ValueError(f"非法 reasoning_effort：{profile.effort!r}")

        dialect = classify_llm_dialect(self.base_url, self.model)
        request_payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": True,
            "temperature": profile.temperature,
            "top_p": profile.top_p,
            "max_tokens": 1024,
        }
        enable_schema = (
            (self.use_structured_output and not is_schema_unsupported(self.base_url, self.model))
            if structured_output is None
            else structured_output
        )
        if enable_schema:
            request_payload["response_format"] = build_thinking_response_format(allow_remove=allow_remove)

        if dialect == "qwen3_sglang":
            request_payload["top_k"] = profile.top_k
            request_payload["presence_penalty"] = profile.presence_penalty
            # Qwen3 平替模型仅有布尔开关 enable_thinking，没有 Qwen4 的短思考 "low" 预算：
            # off / low 均关闭 <think> 保持 ~1s 极速直出，仅 high / xhigh 开启深度思考；
            # 且不传 Qwen4 的 reasoning_effort（避免 "off"/"xhigh" 在 Qwen3 模板下触发 400/422）。
            enable_thinking = profile.effort in ("high", "xhigh")
            request_payload["chat_template_kwargs"] = {
                "enable_thinking": enable_thinking
            }
            if enable_thinking:
                # Qwen3 开启深度思考时会先产出数百 token 的 <think>，预留充足输出预算避免截断 JSON
                request_payload["max_tokens"] = 2048
        elif dialect == "qwen4_sglang":
            request_payload["top_k"] = profile.top_k
            request_payload["presence_penalty"] = profile.presence_penalty
            request_payload["reasoning_effort"] = profile.effort
            request_payload["max_tokens"] = QWEN4_MAX_TOKENS_BY_EFFORT[profile.effort]
            think_budget = QWEN4_THINKING_BUDGET_BY_EFFORT.get(profile.effort)
            if think_budget is not None:
                request_payload["custom_params"] = {"thinking_budget": think_budget}
        else:
            # 公网 OpenAI 兼容商业 API（含本机代理转发的外部模型）：严禁传非标准 top_k / presence_penalty=1.5 / Qwen4 专属 "off"/"xhigh"
            lowered_model = self.model.strip().lower()
            base_model = lowered_model.rsplit("/", 1)[-1]
            if base_model.startswith("glm-5.3"):
                request_payload["reasoning_effort"] = "high" if profile.effort in ("high", "xhigh") else "low"
                if profile.effort in ("high", "xhigh"):
                    request_payload["max_tokens"] = 2048
            elif profile.effort in ("high", "xhigh"):
                # 深度档位统一预留 2048 tokens 输出预算，防止云端推理模型的思考链挤爆 JSON 截断
                request_payload["max_tokens"] = 2048
                if _supports_cloud_reasoning_effort(self.model):
                    request_payload["reasoning_effort"] = "high"
            else:
                # 常规/低档位预留 1536 tokens，防止带思考链的外部模型在拆解多条并行行动时中途截断 JSON
                request_payload["max_tokens"] = 1536
        return request_payload

    async def stream_graph_ops(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        raw_text: str,
        current_graph: dict[str, Any],
        allow_remove: bool = False,
    ) -> AsyncIterator[tuple[dict[str, Any], float]]:
        """流式输出 (validated_graph_op, tok_per_sec)；优先使用 SGLang XGrammar 强约束，不兼容端点自动降级并记忆。"""
        request_payload = self.build_request_payload(
            messages=messages,
            profile=profile,
            allow_remove=allow_remove,
        )
        self.last_request_payload = copy.deepcopy(request_payload)

        initial_ghosts = {
            str(n["id"])
            for n in normalize_graph_state(current_graph)["nodes"]
            if n.get("kind") == "ghost_question" and n.get("id")
        }

        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"

        self.last_cache_hit = None
        self.last_finish_reason = None
        self.last_active_topic = None
        self.last_op_example_rewritten = False
        had_schema_initially = "response_format" in request_payload
        attempts = _build_fallback_attempts(request_payload)

        async with httpx.AsyncClient(
                timeout=self.timeout,
                transport=self._transport,
                trust_env=_should_trust_env(self.base_url),
            ) as client:
            for attempt_idx, payload in enumerate(attempts):
                parser = NdjsonGraphOpParser(raw_text, initial_ghost_ids=initial_ghosts)
                started = time.perf_counter()
                approx_tokens = 0
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                ) as response:
                    if response.status_code in (400, 422) and attempt_idx + 1 < len(attempts):
                        # 第三方 OpenAI 兼容服务若暂不支持 json_schema 或扩展字段，静默逐级降级重试
                        await response.aread()
                        self.last_request_payload = copy.deepcopy(attempts[attempt_idx + 1])
                        continue
                    response.raise_for_status()
                    if had_schema_initially and "response_format" not in payload:
                        mark_schema_unsupported(self.base_url, self.model)
                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk_json = json.loads(data_str)
                        except (TypeError, ValueError):
                            continue
                        usage = chunk_json.get("usage")
                        if isinstance(usage, dict):
                            prompt_details = usage.get("prompt_tokens_details")
                            if isinstance(prompt_details, dict) and isinstance(prompt_details.get("cached_tokens"), int):
                                self.last_cache_hit = prompt_details["cached_tokens"] > 0
                        choices = chunk_json.get("choices") or []
                        if not choices or not isinstance(choices[0], dict):
                            continue
                        finish_reason = choices[0].get("finish_reason")
                        if isinstance(finish_reason, str) and finish_reason:
                            self.last_finish_reason = finish_reason
                        delta = choices[0].get("delta") or {}
                        reasoning_part = delta.get("reasoning_content")
                        if isinstance(reasoning_part, str) and reasoning_part:
                            approx_tokens += max(1, len(reasoning_part) // 2)
                        content = delta.get("content")
                        if not isinstance(content, str) or not content:
                            continue
                        approx_tokens += max(1, len(content) // 2)
                        elapsed = max(0.01, time.perf_counter() - started)
                        tok_per_sec = approx_tokens / elapsed
                        for idx, op in enumerate(parser.feed(content)):
                            if parser.active_topic and not self.last_active_topic:
                                self.last_active_topic = parser.active_topic
                            self.last_op_example_rewritten = (
                                parser.last_op_rewritten_flags[idx]
                                if idx < len(parser.last_op_rewritten_flags)
                                else False
                            )
                            yield op, tok_per_sec

                elapsed = max(0.01, time.perf_counter() - started)
                final_tps = approx_tokens / elapsed
                for idx, op in enumerate(parser.flush()):
                    if parser.active_topic and not self.last_active_topic:
                        self.last_active_topic = parser.active_topic
                    self.last_op_example_rewritten = (
                        parser.last_op_rewritten_flags[idx]
                        if idx < len(parser.last_op_rewritten_flags)
                        else False
                    )
                    yield op, final_tps
                self.last_op_example_rewritten = False
                if parser.active_topic and not self.last_active_topic:
                    self.last_active_topic = parser.active_topic
                return

    async def stream_diverge_ops(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        target_node_id: str,
        raw_text: str = "",
        reference_docs: dict[str, str] | None = None,
        default_origin: NodeOrigin = "ai_diverged",
        default_stage: NodeStage = "candidate",
        max_cards: int = MAX_DIVERGE_CARDS,
    ) -> AsyncIterator[tuple[dict[str, Any], float]]:
        """流式生成围绕单个目标节点的发散子节点（严格限制张数与原文/文献切片校验）。"""
        request_payload = self.build_request_payload(
            messages=messages,
            profile=profile,
            allow_remove=False,
            structured_output=False,
        )
        # 节点发散含 focus_angle + 2-4 张带 note 依据的卡片，且外部模型可能附带思考链，确保至少 2048 tokens 防截断
        request_payload["max_tokens"] = max(int(request_payload.get("max_tokens") or 1024), 2048)
        if self.use_structured_output and not is_schema_unsupported(self.base_url, self.model):
            request_payload["response_format"] = build_divergence_response_format(max_items=max_cards * 2)
        self.last_request_payload = copy.deepcopy(request_payload)

        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"

        had_schema_initially = "response_format" in request_payload
        attempts = _build_fallback_attempts(request_payload)

        emitted_nodes = 0
        batch_prefix = f"d_{uuid.uuid4().hex[:6]}"
        id_remap: dict[str, str] = {}
        emitted_child_ids: set[str] = set()

        def _sanitize_diverge_op(raw_op: dict[str, Any]) -> dict[str, Any] | None:
            nonlocal emitted_nodes
            op_kind = raw_op.get("op")
            if op_kind == "upsert_node":
                if emitted_nodes >= max_cards:
                    return None
                raw_id = str(raw_op.get("id") or "").strip()
                if not raw_id:
                    return None
                scoped_id = id_remap.get(raw_id)
                if scoped_id is None:
                    scoped_id = f"{batch_prefix}_{emitted_nodes + 1}"
                    id_remap[raw_id] = scoped_id
                if scoped_id not in emitted_child_ids:
                    emitted_nodes += 1
                    emitted_child_ids.add(scoped_id)
                sanitized = dict(raw_op)
                sanitized["id"] = scoped_id
                # 节点发散严格挂载在当前选中的 target_node_id 下，防止跨分支抢父节点或串联成多父顺序图
                sanitized["parent_id"] = target_node_id
                return sanitized

            if op_kind == "upsert_edge":
                raw_from = str(raw_op.get("from") or "").strip()
                raw_to = str(raw_op.get("to") or "").strip()
                src = id_remap.get(raw_from, raw_from)
                dst = id_remap.get(raw_to, raw_to)
                if not src or not dst or src == dst or dst not in emitted_child_ids:
                    return None
                if raw_op.get("edge_kind") == "reference_link":
                    return {
                        **raw_op,
                        "id": f"e_ref_{src}_{dst}",
                        "from": src,
                        "to": dst,
                        "edge_kind": "reference_link",
                    }
                if src == target_node_id:
                    return {
                        **raw_op,
                        "id": f"e_{src}_{dst}",
                        "from": src,
                        "to": dst,
                    }
                return None

            return None

        async with httpx.AsyncClient(
            timeout=self.timeout,
            transport=self._transport,
            trust_env=_should_trust_env(self.base_url),
        ) as client:
            for attempt_idx, payload in enumerate(attempts):
                emitted_nodes = 0
                id_remap.clear()
                emitted_child_ids.clear()
                parser = NdjsonGraphOpParser(
                    raw_text,
                    reference_docs=reference_docs,
                    default_origin=default_origin,
                    default_stage=default_stage,
                )
                started = time.perf_counter()
                approx_tokens = 0
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                ) as response:
                    if response.status_code in (400, 422) and attempt_idx + 1 < len(attempts):
                        await response.aread()
                        self.last_request_payload = copy.deepcopy(attempts[attempt_idx + 1])
                        continue
                    response.raise_for_status()
                    if had_schema_initially and "response_format" not in payload:
                        mark_schema_unsupported(self.base_url, self.model)
                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk_json = json.loads(data_str)
                        except (TypeError, ValueError):
                            continue
                        choices = chunk_json.get("choices") or []
                        if not choices or not isinstance(choices[0], dict):
                            continue
                        finish_reason = choices[0].get("finish_reason")
                        if isinstance(finish_reason, str) and finish_reason:
                            self.last_finish_reason = finish_reason
                        delta = choices[0].get("delta") or {}
                        reasoning_part = delta.get("reasoning_content")
                        if isinstance(reasoning_part, str) and reasoning_part:
                            approx_tokens += max(1, len(reasoning_part) // 2)
                        content = delta.get("content")
                        if not isinstance(content, str) or not content:
                            continue
                        approx_tokens += max(1, len(content) // 2)
                        elapsed = max(0.01, time.perf_counter() - started)
                        tok_per_sec = approx_tokens / elapsed
                        for op in parser.feed(content):
                            sanitized_op = _sanitize_diverge_op(op)
                            if sanitized_op is not None:
                                yield sanitized_op, tok_per_sec

                elapsed = max(0.01, time.perf_counter() - started)
                final_tps = approx_tokens / elapsed
                for op in parser.flush():
                    sanitized_op = _sanitize_diverge_op(op)
                    if sanitized_op is not None:
                        yield sanitized_op, final_tps
                return

    async def stream_text_completion(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        max_tokens: int = 2048,
    ) -> AsyncIterator[tuple[str, float]]:
        """通用流式纯文本输出（自动清洗模型内联 <think> 思考块与非兼容扩展字段，供 AI 导读与选卡对话共用）。"""
        request_payload = self.build_request_payload(
            messages=messages,
            profile=profile,
            allow_remove=False,
            structured_output=False,
        )
        request_payload["max_tokens"] = max(int(request_payload.get("max_tokens") or 1024), int(max_tokens))
        self.last_request_payload = copy.deepcopy(request_payload)

        headers = {"content-type": "application/json"}
        if self.api_key:
            headers["authorization"] = f"Bearer {self.api_key}"

        self.last_cache_hit = None
        self.last_finish_reason = None
        attempts = _build_fallback_attempts(request_payload)

        async with httpx.AsyncClient(
            timeout=self.timeout,
            transport=self._transport,
            trust_env=_should_trust_env(self.base_url),
        ) as client:
            for attempt_idx, payload in enumerate(attempts):
                think_filter = StripThinkTagFilter()
                started = time.perf_counter()
                approx_tokens = 0
                async with client.stream(
                    "POST",
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                ) as response:
                    if response.status_code in (400, 422) and attempt_idx + 1 < len(attempts):
                        await response.aread()
                        self.last_request_payload = copy.deepcopy(attempts[attempt_idx + 1])
                        continue
                    response.raise_for_status()
                    async for raw_line in response.aiter_lines():
                        line = raw_line.strip()
                        if not line or not line.startswith("data:"):
                            continue
                        data_str = line[5:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk_json = json.loads(data_str)
                        except (TypeError, ValueError):
                            continue
                        usage = chunk_json.get("usage")
                        if isinstance(usage, dict):
                            prompt_details = usage.get("prompt_tokens_details")
                            if isinstance(prompt_details, dict) and isinstance(prompt_details.get("cached_tokens"), int):
                                self.last_cache_hit = prompt_details["cached_tokens"] > 0
                        choices = chunk_json.get("choices") or []
                        if not choices or not isinstance(choices[0], dict):
                            continue
                        finish_reason = choices[0].get("finish_reason")
                        if isinstance(finish_reason, str) and finish_reason:
                            self.last_finish_reason = finish_reason
                        delta = choices[0].get("delta") or {}
                        reasoning_part = delta.get("reasoning_content")
                        if isinstance(reasoning_part, str) and reasoning_part:
                            approx_tokens += max(1, len(reasoning_part) // 2)
                        content = delta.get("content")
                        if not isinstance(content, str) or not content:
                            continue
                        approx_tokens += max(1, len(content) // 2)
                        elapsed = max(0.01, time.perf_counter() - started)
                        tok_per_sec = approx_tokens / elapsed
                        clean_piece = think_filter.feed(content)
                        if clean_piece:
                            yield clean_piece, tok_per_sec

                elapsed = max(0.01, time.perf_counter() - started)
                final_tps = approx_tokens / elapsed
                tail_piece = think_filter.flush()
                if tail_piece:
                    yield tail_piece, final_tps
                return

    async def stream_tour(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        planned_stops: list[dict[str, Any]],
        valid_node_ids: list[str],
    ) -> AsyncIterator[tuple[str, dict[str, Any], float]]:
        """流式解析 AI 全局导读站点与实时讲解增量（逐站触发镜头推进 + 逐块输出讲解）。"""
        parser = TourStreamParser(valid_node_ids=valid_node_ids, planned_stops=planned_stops)
        latest_tps = 0.0
        async for chunk, tok_per_sec in self.stream_text_completion(
            messages=messages,
            profile=profile,
            max_tokens=2048,
        ):
            latest_tps = tok_per_sec
            for ev_type, ev_payload in parser.feed(chunk):
                yield ev_type, ev_payload, tok_per_sec
        for ev_type, ev_payload in parser.flush():
            yield ev_type, ev_payload, latest_tps

    async def stream_card_chat(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
    ) -> AsyncIterator[tuple[str, float]]:
        """围绕选中卡片结合全文脉络流式输出纯对话回答（不生成或修改任何图谱节点）。"""
        async for chunk, tok_per_sec in self.stream_text_completion(
            messages=messages,
            profile=profile,
            max_tokens=2048,
        ):
            yield chunk, tok_per_sec


# ———————————————————— 节点级发散、局部路径上下文与笔记汇编 ————————————————————


DIVERGENCE_SYSTEM_PROMPT = (
    "你是 Pensieve 的深度节点发散助手。用户选中了思考图谱上的一个目标节点，希望围绕它向更深层次、更细颗粒度发散。\n"
    "请严格按 JSON Schema 输出 {\"focus_angle\":\"...\",\"ops\":[...]}，禁止输出 Markdown 代码块或额外解释。\n"
    "核心规则：\n"
    "1. 每次严格只生成 2–4 张聚焦的直接子节点（防画布过载），每条节点操作必须使用 \"op\":\"upsert_node\"，全部用全新唯一 id（以 d_ 开头），parent_id 必须严格等于当前目标节点 id，严禁挂载到其他节点下，也严禁在同级子节点或跨分支节点之间输出顺序/依赖连线 upsert_edge（父子树边由系统自动建立）。\n"
    "2. 卡片 kind 仅限 issue / conclusion / formula / fact / action / option / pro / con / ghost_question，同时每张卡片必须结合当前探讨主题自选精准的短标签 tag（2–6 字角色定位，如「根因假设」「收敛边界」「止损预案」「实验佐证」，同级同类项共用统一 tag，勿含 Emoji 或复读标题）与单个视觉图标 icon（1 个贴切 Emoji 或学科符号如 🩺 / ∑ / 🛡️ / 📊，严禁填字母或汉字）；标题 label 精炼为 8–22 字高信息密度结论/细分机制/关键追问，杜绝空泛套话；可在 note 补充 1 句 30–80 字具体依据（若输出核心观点或高风险方案可附上客观审视 ai_review；若涉及数学公式、方程或定量不等式，可附带不含 $/$$ 的纯 LaTeX 字段 latex，多词英文标识符严禁直接写裸下划线以免被拆成畸形单字母下标，须包裹 \\text{...} 并转义 \\_ 如 \\text{total\\_rate} 或 P(\\text{ok\\_flag})）。\n"
    "3. 若上下文提供了【参考文献原文片段】：优先基于文献原文进行开卷深挖，quote 必须逐字摘自所提供文献段落并填对应 source_doc_id，绝不可编造文献未写的数据或结论。\n"
    "4. 若当前处于 challenge 模式，重点揭示隐含前提、边界失效条件与潜在代价（优先 con / fact）；"
    "actionize 模式重点拆出可验证的落地步骤（优先 action）；drill_down 模式逐层拆解核心机制与细分子议题（issue / fact / option）；"
    "broad_explore 模式补充跨领域视角、替代路线或建议查阅方向（option / fact / ghost_question）。\n"
    "\n"
    "【输出格式示例】\n"
    '{"focus_angle":"审视核心前提与边界失效条件","ops":['
    '{"op":"upsert_node","id":"d_1","kind":"con","tag":"离线风险","icon":"📡","label":"弱网与断网场景缺乏本地兜底","parent_id":"n2","note":"仅依赖云端接口在高铁或 API 波动时会直接中断，应补充本地回退验证。"},'
    '{"op":"upsert_node","id":"d_2","kind":"fact","tag":"合规边界","icon":"🔒","label":"敏感私密正文需明确脱敏边界","parent_id":"n2","note":"隔离测试库验证不了真实日记上传公网的隐私顾虑，需在选型前界定适用范围。"}'
    "]}"
)


_DIVERGE_MODE_HINTS: dict[DivergeMode, str] = {
    "free_prompt": "围绕用户的局部追问或补充笔记，在目标节点下展开紧扣语境的子节点。",
    "drill_down": "向更深层、更细颗粒度拆解目标节点的核心机制、组成要素或文献中的技术细节。",
    "challenge": "审视目标节点的隐含前提、边界条件、反例场景与潜在风险代价。",
    "actionize": "将目标节点拆解为可执行、可验证的具体行动步骤与验收指标。",
    "broad_explore": "跳出局部细节，补充跨领域对照方案、主流流派或值得进一步查证的新方向。",
}


_TARGET_KIND_DIVERGE_HINTS: dict[tuple[str, DivergeMode], str] = {
    ("issue", "broad_explore"): "目标节点为【核心议题】，请生成 2–3 个方向互异、取舍清晰的备选方案（option），必要时配 1 条关键判定约束（fact）。",
    ("issue", "drill_down"): "目标节点为【核心议题】，请拆解出关键子问题（issue）与必须先厘清的前置约束（fact）。",
    ("issue", "challenge"): "目标节点为【核心议题】，请审视该议题背后的隐含假设、伪问题风险或适用边界（con / fact）。",
    ("issue", "actionize"): "目标节点为【核心议题】，请转化为快速收集关键信息或破局验证的调研行动项（action）。",
    ("option", "challenge"): "目标节点为【备选方案】，请重点反向挑刺：揭示潜在短板、隐性成本与失效边界（优先 con / fact）。",
    ("option", "actionize"): "目标节点为【备选方案】，请拆解为最小闭环验证步骤与落地行动项（优先 action）。",
    ("option", "drill_down"): "目标节点为【备选方案】，请均衡补齐其支撑论据（pro）、核心实现机制（fact）与关键顾虑（con）。",
    ("option", "broad_explore"): "目标节点为【备选方案】，请提出可与该方案形成对照或互补的替代路线（option）。",
    ("con", "actionize"): "目标节点为【潜在顾虑】，请针对该风险推导可落地的规避措施、兜底预案或缓解方案（优先 action / option）。",
    ("con", "drill_down"): "目标节点为【潜在顾虑】，请拆解其具体触发条件、影响范围与根因机制（fact / con）。",
    ("con", "challenge"): "目标节点为【潜在顾虑】，请客观审视该顾虑被高估的可能、反例条件或可承受边界（pro / fact）。",
    ("con", "broad_explore"): "目标节点为【潜在顾虑】，请探索从架构或路线上绕开该风险的替代思路（option）。",
    ("pro", "challenge"): "目标节点为【支撑论据】，请检验该论据成立的隐含前提、反例场景与收益上限（con / fact）。",
    ("pro", "drill_down"): "目标节点为【支撑论据】，请补充支撑该论据的底层机制细节、实证依据或衡量指标（fact / pro）。",
    ("pro", "actionize"): "目标节点为【支撑论据】，请设计能快速验证该优势是否成立的对照实验步骤（action）。",
    ("action", "actionize"): "目标节点为【行动计划】，请细化为按序执行的最小子步骤与明确验收标准（action / fact）。",
    ("action", "challenge"): "目标节点为【行动计划】，请预判执行阻力、潜在卡点与失败回退预案（con / action）。",
    ("action", "drill_down"): "目标节点为【行动计划】，请梳理执行该行动所需的前置条件、资源依赖与验收指标（fact）。",
    ("fact", "drill_down"): "目标节点为【事实约束】，请深挖底层原理、组成要素或文献技术细节（fact）。",
    ("fact", "broad_explore"): "目标节点为【事实约束】，请推演该约束对决策选型带来的影响、限制或衍生方案机会（option / pro / con）。",
    ("fact", "challenge"): "目标节点为【事实约束】，请核验该事实的适用范围、时效边界与例外场景（con / fact）。",
    ("source", "drill_down"): "目标节点为【文献源】，请严格依据文献原文提炼核心论点、关键证据与技术机制（fact / pro / option）。",
    ("source", "challenge"): "目标节点为【文献源】，请剖析文献方法的假设局限、未覆盖场景与迁移风险（con / fact）。",
    ("source", "actionize"): "目标节点为【文献源】，请提取可迁移到当前课题的具体实验或落地步骤（action）。",
    ("conclusion", "challenge"): "目标节点为【判断结论】，请重点反向挑刺：揭示该判断成立的隐含前提、潜在漏洞、反例场景与边界失效风险（优先 con / fact）。",
    ("conclusion", "drill_down"): "目标节点为【判断结论】，请补齐支撑该判断所需的实证论据（pro）、底层机制与关键约束指标（fact）。",
    ("conclusion", "actionize"): "目标节点为【判断结论】，请设计能以最小成本验证或证伪该判断的具体行动步骤（action）。",
    ("conclusion", "broad_explore"): "目标节点为【判断结论】，请提出与该判断视角不同或可替代的备选方案（option）。",
    ("formula", "drill_down"): "目标节点为【数学公式】，请向下拆解推导步骤、等效变形或关键子式（优先 formula 附纯 latex），并解释各符号角色（fact）。",
    ("formula", "challenge"): "目标节点为【数学公式】，请重点审视成立前提、定义域/收敛边界、量纲隐患或数值溢出风险（优先 con / fact）。",
    ("formula", "actionize"): "目标节点为【数学公式】，请设计具体的手算代入算例、边界测试或代码数值验证步骤（action / fact）。",
    ("formula", "broad_explore"): "目标节点为【数学公式】，请补充推广形式、近似替代式或跨领域同构公式（option / formula）。",
}


def resolve_diverge_target_hint(target_kind: str, mode: DivergeMode) -> str:
    """按 (目标卡片类型, 发散模式) 返回针对性的子图生成策略提示。"""
    clean_kind = (target_kind or "fact").strip()
    return _TARGET_KIND_DIVERGE_HINTS.get((clean_kind, mode), "")


def build_divergence_ops_json_schema(*, max_items: int = 8) -> dict[str, Any]:
    """构造节点定向发散的 XGrammar JSON Schema。"""
    return {
        "type": "object",
        "properties": {
            "focus_angle": {"type": "string", "maxLength": 64},
            "ops": {
                "type": "array",
                "maxItems": max_items,
                "items": {
                    "oneOf": [
                        {
                            "type": "object",
                            "properties": {
                                "op": {"const": "upsert_node"},
                                "id": {"type": "string", "minLength": 1, "maxLength": 64},
                                "kind": {"enum": ["issue", "conclusion", "formula", "fact", "action", "option", "pro", "con"]},
                                "tag": {"type": "string", "minLength": 1, "maxLength": MAX_TAG_CHARS},
                                "icon": {"type": "string", "minLength": 1, "maxLength": MAX_ICON_CHARS},
                                "label": {"type": "string", "minLength": 1, "maxLength": 240},
                                "parent_id": {"type": "string", "minLength": 1, "maxLength": 64},
                                "note": {"type": ["string", "null"], "maxLength": 360},
                                "ai_review": {"type": ["string", "null"], "maxLength": 280},
                                "latex": {"type": ["string", "null"], "maxLength": MAX_LATEX_CHARS},
                                "quote": {"type": ["string", "null"]},
                                "source_doc_id": {"type": ["string", "null"]},
                            },
                            "required": ["op", "id", "kind", "tag", "icon", "label", "parent_id"],
                            "additionalProperties": False,
                        },
                        {
                            "type": "object",
                            "properties": {
                                "op": {"const": "upsert_edge"},
                                "id": {"type": "string", "minLength": 1, "maxLength": 80},
                                "from": {"type": "string", "minLength": 1, "maxLength": 64},
                                "to": {"type": "string", "minLength": 1, "maxLength": 64},
                                "relation": {"type": "string", "maxLength": 40},
                                "edge_kind": {"enum": ["tree", "reference_link"]},
                            },
                            "required": ["op", "id", "from", "to", "relation"],
                            "additionalProperties": False,
                        },
                    ]
                },
            },
        },
        "required": ["focus_angle", "ops"],
        "additionalProperties": False,
    }


def build_divergence_response_format(*, max_items: int = 8) -> dict[str, Any]:
    return {
        "type": "json_schema",
        "json_schema": {
            "name": "thinking_node_divergence_ops",
            "strict": True,
            "schema": build_divergence_ops_json_schema(max_items=max_items),
        },
    }


def extract_node_ancestor_path(
    graph: dict[str, Any],
    target_node_id: str,
    *,
    max_hops: int = 6,
) -> list[dict[str, Any]]:
    """按 根 → 目标节点 顺序返回祖先路径链（不变量 #3：局部路径上下文裁剪）。"""
    state = normalize_graph_state(graph)
    by_id = {str(n["id"]): n for n in state["nodes"] if n.get("id")}
    if target_node_id not in by_id:
        return []
    path: list[dict[str, Any]] = []
    seen: set[str] = set()
    cursor: str | None = target_node_id
    while cursor and cursor not in seen and cursor in by_id and len(path) < max_hops:
        seen.add(cursor)
        node = by_id[cursor]
        path.append(node)
        parent = node.get("parent_id")
        cursor = str(parent) if isinstance(parent, str) and parent else None
    path.reverse()
    return path


def collect_inherited_ref_doc_ids(
    ancestor_path: list[dict[str, Any]],
    bound_refs: list[dict[str, Any]],
) -> list[str]:
    """收集目标节点及其祖先节点上挂载的全部文献 ID（按由近及远去重）。"""
    doc_ids: list[str] = []
    seen: set[str] = set()

    def _add(did: Any) -> None:
        if isinstance(did, str) and did.strip() and did.strip() not in seen:
            seen.add(did.strip())
            doc_ids.append(did.strip())

    # 优先目标节点自身挂载的文献，再向上继承父祖先文献池
    refs_by_node: dict[str, list[str]] = {}
    for ref in bound_refs:
        nid = str(ref.get("node_id") or "")
        did = str(ref.get("doc_id") or "")
        if nid and did:
            refs_by_node.setdefault(nid, []).append(did)

    for node in reversed(ancestor_path):
        nid = str(node.get("id") or "")
        for did in refs_by_node.get(nid, []):
            _add(did)
        raw_ids = node.get("ref_doc_ids")
        if isinstance(raw_ids, list):
            for did in raw_ids:
                _add(did)
        ev = node.get("evidence")
        if isinstance(ev, dict) and ev.get("source_type") == "inbox_doc":
            _add(ev.get("source_id"))
    return doc_ids


def build_node_divergence_messages(
    *,
    graph: dict[str, Any],
    target_node_id: str,
    mode: DivergeMode,
    user_prompt: str = "",
    profile_snapshot: str = "",
    reference_summaries: list[dict[str, Any]] | None = None,
    reference_chunks: list[dict[str, Any]] | None = None,
    max_context_chars: int = MAX_DIVERGE_CONTEXT_CHARS,
) -> list[dict[str, str]]:
    """构造严格受限于 16K 显存预算的局部子图发散 Prompt（严禁拼入整图无关分支或整篇文献全文）。"""
    state = normalize_graph_state(graph)
    ancestor_path = extract_node_ancestor_path(state, target_node_id)
    if not ancestor_path:
        raise ValueError(f"目标节点 {target_node_id} 不存在于当前画布")
    target_node = ancestor_path[-1]

    # 收集目标节点下已存在的实线子节点，避免重复发散
    existing_children = [
        n
        for n in state["nodes"]
        if n.get("parent_id") == target_node_id and n.get("stage", "committed") != "candidate"
    ]

    system_content = DIVERGENCE_SYSTEM_PROMPT
    if profile_snapshot.strip():
        system_content = (
            f"{DIVERGENCE_SYSTEM_PROMPT}\n\n"
            "[PERSONAL_PROFILE]\n"
            f"{profile_snapshot.strip()[:650]}"
        )

    target_kind = str(target_node.get("kind") or "fact")
    kind_strategy = resolve_diverge_target_hint(target_kind, mode)
    lines: list[str] = [
        f"[NODE_DIVERGE mode={mode} target_id={target_node_id} target_kind={target_kind}]",
        f"发散目标：{_DIVERGE_MODE_HINTS.get(mode, _DIVERGE_MODE_HINTS['drill_down'])}",
    ]
    if kind_strategy:
        lines.append(f"卡片策略：{kind_strategy}")
    lines.extend(
        [
            "",
            "【思维祖先路径（根 → 当前目标节点）】",
        ]
    )
    for depth, node in enumerate(ancestor_path, start=1):
        marker = "★ 当前目标" if node["id"] == target_node_id else f"L{depth}"
        line = f"- ({marker}) [{node['id']} | {node.get('kind', 'fact')}] {node.get('label', '')}"
        if node.get("latex"):
            line += f" | LaTeX: {str(node['latex'])[:160]}"
        if node.get("note"):
            line += f"（补充：{str(node['note'])[:120]}）"
        ev = node.get("evidence")
        if isinstance(ev, dict) and ev.get("quote"):
            line += f" | 引文：“{str(ev['quote'])[:100]}”"
        lines.append(line)

    if existing_children:
        lines.append("")
        lines.append("【目标节点已有子节点（勿重复生成）】")
        for child in existing_children[:10]:
            child_line = f"- [{child['id']} | {child.get('kind', 'fact')}] {child.get('label', '')}"
            if child.get("latex"):
                child_line += f" | LaTeX: {str(child['latex'])[:120]}"
            lines.append(child_line)

    if user_prompt.strip():
        lines.append("")
        lines.append("【用户围绕当前节点的补充输入 / 追问】")
        lines.append(user_prompt.strip()[:1200])

    if reference_summaries:
        lines.append("")
        lines.append("【挂载参考文献概览】")
        for ref in reference_summaries[:4]:
            title = str(ref.get("title") or "未命名文献")
            did = str(ref.get("doc_id") or "")
            summary = str(ref.get("summary_text") or "").strip()[:260]
            anchor = str(ref.get("anchor_quote") or "").strip()[:180]
            item_line = f"- doc_id={did} 《{title}》：{summary}"
            if anchor:
                item_line += f" | 划词焦点：“{anchor}”"
            lines.append(item_line)

    if reference_chunks:
        lines.append("")
        lines.append("【参考文献原文片段（quote 请逐字摘自以下段落并填 source_doc_id）】")
        used_chars = sum(len(x) for x in lines)
        for chunk in reference_chunks[:6]:
            doc_id = str(chunk.get("doc_id") or "")
            doc_title = str(chunk.get("doc_title") or "")
            heading = str(chunk.get("heading") or "")
            chunk_text = str(chunk.get("chunk_text") or "").strip()
            block = f"[source_doc_id={doc_id} | 《{doc_title}》 - {heading}]\n{chunk_text}"
            if used_chars + len(block) + 400 > max_context_chars:
                remaining = max(0, max_context_chars - used_chars - 420)
                if remaining >= 120:
                    lines.append(block[:remaining] + "…")
                break
            lines.append(block)
            used_chars += len(block)

    lines.append("")
    lines.append(
        f"请为目标节点 {target_node_id}（{target_node.get('label', '')}）生成 2–4 张深入且互不重复的子节点操作。"
    )

    user_content = "\n".join(lines)
    if len(user_content) > max_context_chars:
        user_content = user_content[: max_context_chars - 1] + "…"
    return [
        {"role": "system", "content": system_content},
        {"role": "user", "content": user_content},
    ]


def synthesize_graph_to_markdown(
    graph: dict[str, Any],
    *,
    include_reference_footnotes: bool = True,
) -> dict[str, Any]:
    """按拓扑顺序将已采纳的个人思考节点汇编为结构化正文，严格隔离纯外部文献摘录（不变量 #5）。"""
    state = normalize_graph_state(graph)
    nodes = state["nodes"]
    by_id: dict[str, dict[str, Any]] = {}
    excluded_reference_count = 0
    excluded_candidate_count = 0
    reference_titles: list[str] = []

    for node in nodes:
        nid = str(node.get("id") or "")
        if not nid:
            continue
        stage = node.get("stage", "committed")
        kind = str(node.get("kind") or "fact")
        origin = str(node.get("origin") or "body")
        if stage == "candidate":
            excluded_candidate_count += 1
            continue
        if kind == "ghost_question":
            continue
        if kind == "source":
            excluded_reference_count += 1
            label = str(node.get("label") or "").strip()
            if label and label not in reference_titles:
                reference_titles.append(label)
            continue
        if origin == "reference" and not node.get("personal_eligible"):
            excluded_reference_count += 1
            continue
        by_id[nid] = node

    if not by_id:
        return {
            "markdown": "",
            "included_node_ids": [],
            "excluded_reference_count": excluded_reference_count,
            "excluded_candidate_count": excluded_candidate_count,
        }

    all_by_id: dict[str, dict[str, Any]] = {str(n.get("id")): n for n in nodes if n.get("id")}
    resolved_parent_cache: dict[str, str | None] = {}
    children_map: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []

    def _resolve_nearest_kept_ancestor(raw_pid: Any) -> str | None:
        cursor = str(raw_pid) if isinstance(raw_pid, str) and raw_pid else None
        if not cursor:
            return None
        trail: list[str] = []
        seen: set[str] = set()
        resolved: str | None = None
        while cursor and cursor not in seen:
            if cursor in resolved_parent_cache:
                resolved = resolved_parent_cache[cursor]
                break
            seen.add(cursor)
            if cursor in by_id:
                resolved = cursor
                break
            trail.append(cursor)
            parent_obj = all_by_id.get(cursor)
            raw_next = parent_obj.get("parent_id") if parent_obj else None
            cursor = str(raw_next) if isinstance(raw_next, str) and raw_next else None
        for intermediate in trail:
            resolved_parent_cache[intermediate] = resolved
        return resolved

    for node in by_id.values():
        resolved_parent = _resolve_nearest_kept_ancestor(node.get("parent_id"))
        if resolved_parent is None:
            roots.append(node)
        else:
            children_map.setdefault(resolved_parent, []).append(node)

    kind_prefix = {
        "issue": "议题",
        "conclusion": "判断",
        "formula": "公式",
        "fact": "事实",
        "action": "行动",
        "option": "方案",
        "pro": "优势",
        "con": "顾虑",
    }
    included_ids: list[str] = []
    md_lines: list[str] = []
    visited: set[str] = set()

    def _visit(node: dict[str, Any], depth: int) -> None:
        nid = str(node["id"])
        if nid in visited:
            return
        visited.add(nid)
        included_ids.append(nid)
        label = str(node.get("label") or "").strip()
        note = str(node.get("note") or "").strip()
        latex = clean_latex_expression(node.get("latex"))
        kind = str(node.get("kind") or "fact")
        if depth == 0:
            if md_lines:
                md_lines.append("")
            md_lines.append(f"## {label}")
            if latex:
                md_lines.append(f"$$\n{latex}\n$$")
            if note:
                md_lines.append(note)
        else:
            indent = "  " * (depth - 1)
            tag = kind_prefix.get(kind, "要点")
            bullet = f"{indent}- 【{tag}】{label}"
            if note:
                bullet += f"：{note}"
            md_lines.append(bullet)
            if latex:
                md_lines.append(f"{indent}  $$\n{indent}  {latex}\n{indent}  $$")
        for child in children_map.get(nid, []):
            _visit(child, depth + 1)

    for root in roots:
        _visit(root, 0)

    if include_reference_footnotes and reference_titles:
        md_lines.append("")
        md_lines.append(f"> 参考出处（不作为个人亲历事实）：{'；'.join(reference_titles)}")

    return {
        "markdown": "\n".join(md_lines).strip(),
        "included_node_ids": included_ids,
        "excluded_reference_count": excluded_reference_count,
        "excluded_candidate_count": excluded_candidate_count,
    }


# ———————————————————— AI 全局镜头导读与选卡全文问答引擎 ————————————————————

MAX_TOUR_CONTEXT_CHARS = 12_000
MAX_CARD_CHAT_CONTEXT_CHARS = 12_000

CARD_KIND_CN_LABELS: dict[str, str] = {
    "issue": "核心议题",
    "conclusion": "判断结论",
    "formula": "数学公式",
    "fact": "事实约束",
    "action": "行动计划",
    "option": "备选方案",
    "pro": "支撑论据",
    "con": "潜在顾虑",
    "source": "参考文献",
    "ghost_question": "待思考盲点",
}

TOUR_SYSTEM_PROMPT = (
    "你是 Pensieve 的思考图谱全局导读助手。面对一棵结构庞大、层级较多的思考图谱，请先帮用户建立宏观全局视野，再像专业讲解员一样按逻辑顺序逐个重点推进运镜并讲解。\n"
    "请严格按以下分段流式标记格式输出（不要使用 Markdown 代码块，不要输出额外前言）：\n"
    "@@STEP|overview|ALL|全局脉络总览\n"
    "用 2–4 句精炼自然语言概括整棵树（或多棵主题树）的核心主旨、整体拆解结构、主要分叉权衡以及最终收敛方向，帮用户一眼看懂大图全貌。\n"
    "@@STEP|milestone|主焦点ID,同框关联ID1,同框关联ID2|4到12字重点标题\n"
    "用 2–4 句自然语言深入浅出地讲解这一重点节点簇在整棵树中的承上启下作用、关键论据对比、隐含风险或核心判断结论。\n"
    "核心规则：\n"
    "1. 第 1 站必须固定为 `@@STEP|overview|ALL|<标题>`；随后输出 2–6 个最具代表性的 `@@STEP|milestone|<节点ID列表>|<标题>` 重点站（切忌机械逐张复读所有细碎叶子节点，必须提炼真正的结构重镇：核心议题与前提、方案分叉对比、关键风险/文献支撑、核心判断与落地行动）。\n"
    "2. `milestone` 的节点 ID 必须严格取自输入图谱中真实存在的 `[node_id]`（首个 ID 为镜头主焦点，最多附带 3 个紧密关联的同框节点 ID，用英文逗号分隔，不加方括号）。\n"
    "3. 讲解正文直接写自然流畅的中文句子，不要在讲解正文中暴露内部 `n1`、`d_xxx` 等机器节点 ID，改用「“卡片标题”」自然指代。"
)

CARD_CHAT_SYSTEM_PROMPT = (
    "你是 Pensieve 的卡片锚定全文问答助手。用户在思考图谱上选中了一张具体的语义卡片并向你提问。\n"
    "核心职责与规则：\n"
    "1. 先以该【当前选中卡片】为支点，简明归纳它在整篇正文与整棵思考图谱中的全局位置（上游核心议题与前置约束、横向并列方案或论据对比、下游推演结论或行动项），帮用户把局部卡片放回全文脉络中理解。\n"
    "2. 紧扣这张卡片的内容、备注、原文引文、AI 评价及已挂载参考文献，针对用户的问题给出直接、清晰、有深度的回答。\n"
    "3. 严守事实边界：严格区分「全文与图谱已明确写出的内容」与「基于现有脉络的延伸分析或建议」，不编造原文没有的事实。\n"
    "4. 本回答仅作为独立对话参考，绝不修改卡片内容，也绝不输出 JSON GraphOp 图谱操作指令。"
)


class StripThinkTagFilter:
    """流式剥离模型可能内联输出的 ``<think>...</think>`` 思考块，确保前端实时讲解与问答零标签泄漏。"""

    _OPEN = "<think>"
    _CLOSE = "</think>"

    def __init__(self) -> None:
        self._buf = ""
        self._in_think = False
        self._started_output = False

    def feed(self, piece: str) -> str:
        if not piece:
            return ""
        self._buf += piece
        out: list[str] = []
        while self._buf:
            if self._in_think:
                end_idx = self._buf.find(self._CLOSE)
                if end_idx >= 0:
                    self._buf = self._buf[end_idx + len(self._CLOSE) :]
                    self._in_think = False
                    if not self._started_output:
                        self._buf = self._buf.lstrip("\r\n ")
                    continue
                keep = len(self._CLOSE) - 1
                if len(self._buf) > keep:
                    self._buf = self._buf[-keep:]
                break

            open_idx = self._buf.find(self._OPEN)
            if open_idx >= 0:
                if open_idx > 0:
                    emit = self._buf[:open_idx]
                    if not self._started_output:
                        emit = emit.lstrip("\r\n")
                    if emit:
                        self._started_output = True
                        out.append(emit)
                self._buf = self._buf[open_idx + len(self._OPEN) :]
                self._in_think = True
                continue

            tail_hold = 0
            max_prefix = min(len(self._buf), len(self._OPEN) - 1)
            for k in range(max_prefix, 0, -1):
                if self._OPEN.startswith(self._buf[-k:]):
                    tail_hold = k
                    break
            emit_len = len(self._buf) - tail_hold
            if emit_len > 0:
                emit = self._buf[:emit_len]
                if not self._started_output:
                    emit = emit.lstrip("\r\n")
                if emit:
                    self._started_output = True
                    out.append(emit)
                self._buf = self._buf[emit_len:]
            break
        return "".join(out)

    def flush(self) -> str:
        if self._in_think:
            self._buf = ""
            self._in_think = False
            return ""
        rem = self._buf
        self._buf = ""
        if not self._started_output:
            rem = rem.lstrip("\r\n")
        return rem


def _collect_tour_scope_nodes(
    graph: dict[str, Any],
    *,
    root_node_id: str | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """提取用于导读与全局大纲的实线节点树（优先已确认实线节点；若全为候选卡则回退包含候选实线卡）。"""
    state = normalize_graph_state(graph)
    all_nodes = state["nodes"]
    ghost_nodes = [n for n in all_nodes if n.get("kind") == "ghost_question" and n.get("id")]
    committed_solid = [
        n
        for n in all_nodes
        if n.get("id")
        and n.get("kind") != "ghost_question"
        and n.get("stage", "committed") != "candidate"
    ]
    solid_nodes = committed_solid or [
        n for n in all_nodes if n.get("id") and n.get("kind") != "ghost_question"
    ]
    by_id = {str(n["id"]): n for n in solid_nodes}
    children_map: dict[str, list[dict[str, Any]]] = {}
    roots: list[dict[str, Any]] = []

    for node in solid_nodes:
        nid = str(node["id"])
        raw_pid = node.get("parent_id")
        pid = str(raw_pid) if isinstance(raw_pid, str) and raw_pid in by_id and raw_pid != nid else None
        seen = {nid}
        cur = pid
        while cur is not None:
            if cur in seen:
                pid = None
                break
            seen.add(cur)
            nxt = by_id[cur].get("parent_id") if cur in by_id else None
            cur = str(nxt) if isinstance(nxt, str) and nxt in by_id else None
        if pid is None:
            roots.append(node)
        else:
            children_map.setdefault(pid, []).append(node)

    clean_root = (root_node_id or "").strip()
    if clean_root and clean_root in by_id:
        scoped_nodes: list[dict[str, Any]] = []
        visited: set[str] = set()

        def _collect_sub(n: dict[str, Any]) -> None:
            nid = str(n["id"])
            if nid in visited:
                return
            visited.add(nid)
            scoped_nodes.append(n)
            for child in children_map.get(nid, []):
                _collect_sub(child)

        _collect_sub(by_id[clean_root])
        scoped_ids = {str(n["id"]) for n in scoped_nodes}
        scoped_children = {
            k: [c for c in v if str(c["id"]) in scoped_ids]
            for k, v in children_map.items()
            if k in scoped_ids
        }
        return scoped_nodes, [by_id[clean_root]], scoped_children, ghost_nodes

    return solid_nodes, roots, children_map, ghost_nodes


def plan_structural_tour_stops(
    graph: dict[str, Any],
    *,
    body: str = "",
    root_node_id: str | None = None,
    max_milestones: int = 6,
) -> list[dict[str, Any]]:
    """对思考图谱执行确定性拓扑重点提取，生成「全局总览 + 关键节点簇」导读基线（兼作 LLM 规划蓝图与离线回退）。"""
    solid_nodes, roots, children_map, ghost_nodes = _collect_tour_scope_nodes(
        graph,
        root_node_id=root_node_id,
    )
    if not solid_nodes:
        return []

    by_id = {str(n["id"]): n for n in solid_nodes}
    all_solid_ids = [str(n["id"]) for n in solid_nodes]

    depth_by_id: dict[str, int] = {}
    subtree_size: dict[str, int] = {}

    def _measure(nid: str, depth: int) -> int:
        depth_by_id[nid] = depth
        total = 1
        for child in children_map.get(nid, []):
            cid = str(child["id"])
            if cid not in depth_by_id:
                total += _measure(cid, depth + 1)
        subtree_size[nid] = total
        return total

    for r in roots:
        _measure(str(r["id"]), 1)
    for n in solid_nodes:
        nid = str(n["id"])
        if nid not in depth_by_id:
            _measure(nid, 1)

    max_depth = max(depth_by_id.values(), default=1)
    kind_counts: dict[str, int] = {}
    for n in solid_nodes:
        k = str(n.get("kind") or "fact")
        kind_counts[k] = kind_counts.get(k, 0) + 1

    root_titles = "、".join(f"“{str(r.get('label') or '')[:24]}”" for r in roots[:3])
    extra_roots = f"等 {len(roots)} 条主题主线" if len(roots) > 3 else (
        f"共 {len(roots)} 条并行主线" if len(roots) > 1 else "单条主干脉络"
    )
    structure_parts: list[str] = []
    if kind_counts.get("option"):
        structure_parts.append(f"{kind_counts['option']} 项备选方案对比")
    if kind_counts.get("pro") or kind_counts.get("con"):
        structure_parts.append(
            f"{kind_counts.get('pro', 0)} 条支撑论据与 {kind_counts.get('con', 0)} 条风险顾虑"
        )
    if kind_counts.get("conclusion"):
        structure_parts.append(f"{kind_counts['conclusion']} 条判断结论")
    if kind_counts.get("action"):
        structure_parts.append(f"{kind_counts['action']} 项落地行动")
    if kind_counts.get("source"):
        structure_parts.append(f"{kind_counts['source']} 处挂载文献")
    detail_summary = "，包含" + "、".join(structure_parts) if structure_parts else ""
    ghost_tail = (
        f"；末端还留有 {len(ghost_nodes)} 处待思考追问可供补全。"
        if ghost_nodes
        else "。下面我们按核心议题、关键分叉与收敛结论逐站推进。"
    )

    first_root_id = str(roots[0]["id"]) if roots else all_solid_ids[0]
    stops: list[dict[str, Any]] = [
        {
            "kind": "overview",
            "title": "全局脉络总览",
            "primary_node_id": first_root_id,
            "focus_node_ids": all_solid_ids,
            "narration": (
                f"整幅思考图谱围绕{root_titles}展开（{extra_roots}），"
                f"共沉淀 {len(solid_nodes)} 张实线卡片、纵深 {max_depth} 层{detail_summary}{ghost_tail}"
            ),
        }
    ]

    covered_primary: set[str] = set()
    milestones: list[dict[str, Any]] = []

    def _add_milestone(
        primary_id: str,
        related_ids: list[str],
        title: str,
        narration: str,
    ) -> None:
        if primary_id in covered_primary or primary_id not in by_id or len(milestones) >= max_milestones:
            return
        covered_primary.add(primary_id)
        focus_ids = [primary_id]
        for rid in related_ids:
            if rid in by_id and rid not in focus_ids and len(focus_ids) < 4:
                focus_ids.append(rid)
        milestones.append(
            {
                "kind": "milestone",
                "title": title[:22],
                "primary_node_id": primary_id,
                "focus_node_ids": focus_ids,
                "narration": narration,
            }
        )

    for r_idx, root in enumerate(roots[:2]):
        rid = str(root["id"])
        r_label = str(root.get("label") or "")
        kids = children_map.get(rid, [])
        facts = [c for c in kids if c.get("kind") in ("fact", "source")]
        options = [c for c in kids if c.get("kind") == "option"]
        related = [str(c["id"]) for c in (facts[:2] + kids[:2])]
        fact_hint = (
            f"，并锚定了“{str(facts[0].get('label') or '')[:24]}”等关键前置约束"
            if facts
            else ""
        )
        branch_hint = (
            f"，向下拆解出 {len(options)} 条备选路线与 {subtree_size.get(rid, 1) - 1} 张推演子卡。"
            if options
            else f"，向下延伸出 {max(0, subtree_size.get(rid, 1) - 1)} 张下位推演卡片。"
        )
        title_prefix = f"主线 {r_idx + 1}：" if len(roots) > 1 else "核心议题："
        _add_milestone(
            rid,
            related,
            f"{title_prefix}{r_label[:12]}",
            f"这里确立了思考起点“{r_label}”{fact_hint}{branch_hint}",
        )

    for node in solid_nodes:
        if len(milestones) >= max_milestones - 1:
            break
        nid = str(node["id"])
        kids = children_map.get(nid, [])
        opt_kids = [c for c in kids if c.get("kind") == "option"]
        if len(opt_kids) >= 2:
            opt_names = " 与 ".join(f"“{str(o.get('label') or '')[:20]}”" for o in opt_kids[:3])
            anchor_opt_id = str(opt_kids[0]["id"])
            eval_kids = [
                c
                for o in opt_kids[:2]
                for c in children_map.get(str(o["id"]), [])
                if c.get("kind") in ("pro", "con")
            ]
            eval_hint = (
                f"；围绕分叉进一步权衡了“{str(eval_kids[0].get('label') or '')[:22]}”等利弊论据。"
                if eval_kids
                else "，将模糊纠结转化为可横向比对的竞争路径。"
            )
            _add_milestone(
                anchor_opt_id,
                [nid, *[str(o["id"]) for o in opt_kids[1:3]], *[str(e["id"]) for e in eval_kids[:1]]],
                "关键方案分叉对比",
                f"在“{str(node.get('label') or '')[:22]}”下分化出 {opt_names} 等备选方案{eval_hint}",
            )

    mid_branches = sorted(
        [
            n
            for n in solid_nodes
            if depth_by_id.get(str(n["id"]), 1) >= 2
            and len(children_map.get(str(n["id"]), [])) >= 2
            and str(n["id"]) not in covered_primary
        ],
        key=lambda item: (subtree_size.get(str(item["id"]), 1), depth_by_id.get(str(item["id"]), 1)),
        reverse=True,
    )
    for branch in mid_branches[:2]:
        if len(milestones) >= max_milestones - 1:
            break
        bid = str(branch["id"])
        b_kids = children_map.get(bid, [])
        b_kind_cn = CARD_KIND_CN_LABELS.get(str(branch.get("kind") or "fact"), "核心节点")
        kid_preview = "、".join(f"“{str(c.get('label') or '')[:18]}”" for c in b_kids[:2])
        _add_milestone(
            bid,
            [str(c["id"]) for c in b_kids[:3]],
            f"纵深拆解：{str(branch.get('label') or '')[:12]}",
            f"推进到第 {depth_by_id.get(bid, 2)} 层的{b_kind_cn}“{str(branch.get('label') or '')}”，"
            f"此处向下细拆出 {kid_preview} 等 {len(b_kids)} 项具体支撑与边界分析。",
        )

    con_or_src = [
        n
        for n in solid_nodes
        if n.get("kind") in ("con", "source") and str(n["id"]) not in covered_primary
    ]
    if con_or_src and len(milestones) < max_milestones - 1:
        focus_n = con_or_src[0]
        fid = str(focus_n["id"])
        pid = str(focus_n.get("parent_id") or "")
        if focus_n.get("kind") == "con":
            note_part = f"（{str(focus_n.get('note') or '')[:60]}）" if focus_n.get("note") else ""
            _add_milestone(
                fid,
                [pid, *[str(c["id"]) for c in children_map.get(fid, [])[:2]]],
                "关键风险与边界审视",
                f"需要重点留意此处的潜在顾虑：“{str(focus_n.get('label') or '')}”{note_part}，它是决定方案能否稳健落地的关键约束。",
            )
        else:
            _add_milestone(
                fid,
                [pid, *[str(c["id"]) for c in children_map.get(fid, [])[:2]]],
                "外部文献证据支撑",
                f"此处挂载了参考文献源“{str(focus_n.get('label') or '')}”，为当前分支提供了可溯源的客观材料支撑。",
            )

    conclusions = [n for n in solid_nodes if n.get("kind") == "conclusion" and str(n["id"]) not in covered_primary]
    actions = [n for n in solid_nodes if n.get("kind") == "action" and str(n["id"]) not in covered_primary]
    if conclusions:
        c_node = conclusions[-1]
        cid = str(c_node["id"])
        review = str(c_node.get("ai_review") or "").strip()
        review_sentence = f" 审视提示：{review[:90]}" if review else ""
        related_acts = [str(a["id"]) for a in actions[:2]]
        if c_node.get("parent_id"):
            related_acts.insert(0, str(c_node["parent_id"]))
        _add_milestone(
            cid,
            related_acts,
            "核心判断与盲区审视",
            f"推演收敛至判断结论：“{str(c_node.get('label') or '')}”。{review_sentence}",
        )
    if actions and len(milestones) < max_milestones:
        a_node = actions[0]
        aid = str(a_node["id"])
        sibling_acts = [str(a["id"]) for a in actions[1:3]]
        if a_node.get("parent_id"):
            sibling_acts.insert(0, str(a_node["parent_id"]))
        act_list = "、".join(f"“{str(a.get('label') or '')[:18]}”" for a in actions[:3])
        _add_milestone(
            aid,
            sibling_acts,
            "可执行落地行动",
            f"最后落回具体执行面，明确了 {act_list} 等 {len(actions)} 项行动计划，形成从思考推演到下一步验证的闭环。",
        )

    if len(milestones) == 1 and len(solid_nodes) >= 2:
        for candidate in solid_nodes[1:]:
            cid = str(candidate["id"])
            if cid not in covered_primary:
                c_kind_cn = CARD_KIND_CN_LABELS.get(str(candidate.get("kind") or "fact"), "关键要点")
                _add_milestone(
                    cid,
                    [str(candidate.get("parent_id") or first_root_id)],
                    f"{c_kind_cn}：{str(candidate.get('label') or '')[:12]}",
                    f"顺着主干向下看，这张{c_kind_cn}卡片聚焦于“{str(candidate.get('label') or '')}”"
                    + (f"：{str(candidate.get('note') or '')[:80]}" if candidate.get("note") else "，补充了当前推演的具体细节。"),
                )
                break

    stops.extend(milestones[:max_milestones])
    return stops


def _render_indented_tree_outline(
    roots: list[dict[str, Any]],
    children_map: dict[str, list[dict[str, Any]]],
    *,
    max_chars: int = 7200,
    highlight_node_id: str | None = None,
) -> str:
    """将思考图谱渲染为带节点 ID、语义类型与关键备注的层级缩进树大纲，受字符预算严格保护。"""
    lines: list[str] = []
    used = 0
    visited: set[str] = set()

    def _walk(node: dict[str, Any], depth: int) -> bool:
        nonlocal used
        nid = str(node["id"])
        if nid in visited:
            return True
        visited.add(nid)
        indent = "  " * min(depth, 8)
        kind = str(node.get("kind") or "fact")
        kind_cn = CARD_KIND_CN_LABELS.get(kind, kind)
        label = str(node.get("label") or "").strip()
        star = " ★[当前选中卡片]" if highlight_node_id and nid == highlight_node_id else ""
        entry = f"{indent}- [{nid} | {kind_cn}] {label}{star}"
        note = str(node.get("note") or "").strip()
        review = str(node.get("ai_review") or "").strip()
        if note:
            entry += f"（备注：{note[:72]}）"
        if review:
            entry += f"（AI审视：{review[:72]}）"
        if used + len(entry) + 2 > max_chars:
            lines.append(f"{indent}  …（其余旁支节点已按上下文预算折叠）")
            return False
        lines.append(entry)
        used += len(entry) + 1
        for child in children_map.get(nid, []):
            if not _walk(child, depth + 1):
                return False
        return True

    for root in roots:
        if not _walk(root, 0):
            break
    return "\n".join(lines)


def build_thinking_tour_messages(
    *,
    graph: dict[str, Any],
    body: str = "",
    root_node_id: str | None = None,
    profile_snapshot: str = "",
    reference_summaries: list[dict[str, Any]] | None = None,
    max_context_chars: int = MAX_TOUR_CONTEXT_CHARS,
) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """构造 AI 全局导读 Prompt 与拓扑兜底站点列表。"""
    solid_nodes, roots, children_map, ghost_nodes = _collect_tour_scope_nodes(
        graph,
        root_node_id=root_node_id,
    )
    planned_stops = plan_structural_tour_stops(
        graph,
        body=body,
        root_node_id=root_node_id,
    )
    system_content = TOUR_SYSTEM_PROMPT
    if profile_snapshot.strip():
        system_content = (
            f"{TOUR_SYSTEM_PROMPT}\n\n"
            "[PERSONAL_PROFILE]\n"
            f"{profile_snapshot.strip()[:500]}"
        )

    tree_outline = _render_indented_tree_outline(roots, children_map, max_chars=6800)
    target_milestone_count = max(1, min(6, len(planned_stops) - 1))

    lines: list[str] = [
        f"[THINKING_GRAPH_TOUR total_solid_cards={len(solid_nodes)} root_trees={len(roots)} recommended_milestones={target_milestone_count}]",
        "",
        "【完整思考图谱层级结构（括号内为真实 node_id 与卡片类型）】",
        tree_outline,
    ]

    if ghost_nodes:
        lines.append("")
        lines.append("【待思考盲点（可作为收尾提示，勿作为 milestone 主焦点 ID）】")
        for g in ghost_nodes[:3]:
            lines.append(f"- {str(g.get('label') or '').strip()}")

    if planned_stops and len(planned_stops) > 1:
        lines.append("")
        lines.append("【拓扑重点候选参考（可据此优化串联顺序与深层洞察讲解）】")
        for idx, stop in enumerate(planned_stops[1:], start=1):
            ids_str = ",".join(stop["focus_node_ids"])
            lines.append(f"- 候选重点 {idx}（IDs: {ids_str}）：{stop['title']}")

    clean_body = (body or "").strip()
    if clean_body:
        lines.append("")
        lines.append("【关联正文草稿摘录】")
        lines.append(clean_body[:2400])

    if reference_summaries:
        lines.append("")
        lines.append("【已挂载参考文献概览】")
        for ref in reference_summaries[:4]:
            lines.append(
                f"- 《{str(ref.get('title') or '未命名文献')}》：{str(ref.get('summary_text') or '').strip()[:180]}"
            )

    lines.append("")
    lines.append(
        f"请立即开始输出导读：先输出 1 站 `@@STEP|overview|ALL|全局脉络总览`，再输出 {target_milestone_count} 站左右关键重点 `@@STEP|milestone|...|...`。"
    )
    user_content = "\n".join(lines)
    if len(user_content) > max_context_chars:
        user_content = user_content[: max_context_chars - 1] + "…"
    return (
        [
            {"role": "system", "content": system_content},
            {"role": "user", "content": user_content},
        ],
        planned_stops,
    )


class TourStreamParser:
    """增量解析 ``@@STEP|<kind>|<node_ids>|<title>`` 导读流，确保任意分块边界下实时输出镜头站点与讲解文本。"""

    def __init__(
        self,
        *,
        valid_node_ids: list[str],
        planned_stops: list[dict[str, Any]],
    ) -> None:
        self._all_ids = [nid for nid in valid_node_ids if nid]
        self._valid_set = set(self._all_ids)
        self._planned = planned_stops
        self._line_buf = ""
        self._current_step_idx = -1
        self._emitted_steps = 0
        self._step_chars: dict[int, int] = {}
        self._covered_primary: set[str] = set()

    def _parse_header_line(self, raw_line: str) -> dict[str, Any] | None:
        clean = raw_line.strip().lstrip("#*- ")
        if not clean.startswith("@@STEP|"):
            return None
        parts = clean[len("@@STEP|") :].split("|", 2)
        if len(parts) < 3:
            return None
        raw_kind, raw_ids, raw_title = parts[0].strip().lower(), parts[1].strip(), parts[2].strip()
        is_overview = raw_kind == "overview" or raw_ids.upper() == "ALL" or self._emitted_steps == 0
        kind: Literal["overview", "milestone"] = "overview" if is_overview else "milestone"
        title = (raw_title or ("全局脉络总览" if kind == "overview" else f"重点脉络 {self._emitted_steps}"))[:28]

        if kind == "overview":
            primary_id = self._all_ids[0] if self._all_ids else ""
            focus_ids = list(self._all_ids)
        else:
            tokens = [
                tok.strip().strip("[]()\"' ")
                for tok in re.split(r"[,，\s]+", raw_ids)
                if tok.strip()
            ]
            valid = [t for t in tokens if t in self._valid_set]
            if not valid:
                fallback_idx = min(len(self._planned) - 1, max(1, self._emitted_steps))
                if 0 <= fallback_idx < len(self._planned):
                    valid = [
                        nid
                        for nid in self._planned[fallback_idx].get("focus_node_ids", [])
                        if nid in self._valid_set
                    ]
            if not valid and self._all_ids:
                valid = [self._all_ids[min(self._emitted_steps, len(self._all_ids) - 1)]]
            dedup: list[str] = []
            for nid in valid:
                if nid not in dedup and len(dedup) < 4:
                    dedup.append(nid)
            primary_id = dedup[0] if dedup else (self._all_ids[0] if self._all_ids else "")
            focus_ids = dedup

        step_index = self._emitted_steps
        self._emitted_steps += 1
        self._current_step_idx = step_index
        self._step_chars[step_index] = 0
        if kind == "milestone" and primary_id:
            self._covered_primary.add(primary_id)
        return {
            "step_index": step_index,
            "kind": kind,
            "title": title,
            "primary_node_id": primary_id,
            "focus_node_ids": focus_ids,
        }

    def _ensure_fallback_overview(self) -> list[tuple[str, dict[str, Any]]]:
        if self._current_step_idx >= 0:
            return []
        primary_id = self._all_ids[0] if self._all_ids else ""
        step_payload = {
            "step_index": 0,
            "kind": "overview",
            "title": "全局脉络总览",
            "primary_node_id": primary_id,
            "focus_node_ids": list(self._all_ids),
        }
        self._emitted_steps = 1
        self._current_step_idx = 0
        self._step_chars[0] = 0
        return [("step", step_payload)]

    def _emit_narration_piece(self, text: str) -> list[tuple[str, dict[str, Any]]]:
        if not text:
            return []
        events: list[tuple[str, dict[str, Any]]] = []
        if self._current_step_idx < 0:
            if not text.strip():
                return []
            events.extend(self._ensure_fallback_overview())
        idx = self._current_step_idx
        prev_len = self._step_chars.get(idx, 0)
        piece = text.lstrip("\r\n ") if prev_len == 0 else text
        if not piece:
            return events
        self._step_chars[idx] = prev_len + len(piece)
        events.append(("delta", {"step_index": idx, "delta": piece}))
        return events

    def feed(self, chunk: str) -> list[tuple[str, dict[str, Any]]]:
        if not chunk:
            return []
        self._line_buf += chunk
        events: list[tuple[str, dict[str, Any]]] = []

        while self._line_buf:
            nl_idx = self._line_buf.find("\n")
            probe = self._line_buf.lstrip("#*- \t")
            if probe.startswith("@@") or "@@STEP|".startswith(probe[:7]):
                if nl_idx < 0:
                    break
                line = self._line_buf[:nl_idx]
                self._line_buf = self._line_buf[nl_idx + 1 :]
                parsed_step = self._parse_header_line(line)
                if parsed_step is not None:
                    events.append(("step", parsed_step))
                else:
                    events.extend(self._emit_narration_piece(line + "\n"))
                continue

            marker_pos = self._line_buf.find("\n@@")
            if marker_pos >= 0:
                before = self._line_buf[:marker_pos]
                self._line_buf = self._line_buf[marker_pos + 1 :]
                events.extend(self._emit_narration_piece(before))
                continue

            if nl_idx >= 0:
                line_with_nl = self._line_buf[: nl_idx + 1]
                self._line_buf = self._line_buf[nl_idx + 1 :]
                events.extend(self._emit_narration_piece(line_with_nl))
                continue

            if self._current_step_idx >= 0:
                hold = 1 if self._line_buf.endswith(("\n", "@")) else 0
                emit_len = len(self._line_buf) - hold
                if emit_len > 0:
                    piece = self._line_buf[:emit_len]
                    self._line_buf = self._line_buf[emit_len:]
                    events.extend(self._emit_narration_piece(piece))
            break

        return events

    def flush(self) -> list[tuple[str, dict[str, Any]]]:
        events: list[tuple[str, dict[str, Any]]] = []
        if self._line_buf:
            rem = self._line_buf
            self._line_buf = ""
            parsed = self._parse_header_line(rem)
            if parsed is not None:
                events.append(("step", parsed))
            else:
                events.extend(self._emit_narration_piece(rem))

        for idx in range(self._emitted_steps):
            if self._step_chars.get(idx, 0) == 0 and idx < len(self._planned):
                fallback_text = str(self._planned[idx].get("narration") or "").strip()
                if fallback_text:
                    self._step_chars[idx] = len(fallback_text)
                    events.append(("delta", {"step_index": idx, "delta": fallback_text}))

        if self._emitted_steps == 0 and self._planned:
            for stop in self._planned:
                idx = self._emitted_steps
                self._emitted_steps += 1
                events.append(
                    (
                        "step",
                        {
                            "step_index": idx,
                            "kind": stop["kind"],
                            "title": stop["title"],
                            "primary_node_id": stop["primary_node_id"],
                            "focus_node_ids": stop["focus_node_ids"],
                        },
                    )
                )
                events.append(("delta", {"step_index": idx, "delta": stop["narration"]}))
        elif self._emitted_steps == 1 and len(self._planned) > 1:
            for stop in self._planned[1:4]:
                if stop["primary_node_id"] in self._covered_primary:
                    continue
                idx = self._emitted_steps
                self._emitted_steps += 1
                events.append(
                    (
                        "step",
                        {
                            "step_index": idx,
                            "kind": "milestone",
                            "title": stop["title"],
                            "primary_node_id": stop["primary_node_id"],
                            "focus_node_ids": stop["focus_node_ids"],
                        },
                    )
                )
                events.append(("delta", {"step_index": idx, "delta": stop["narration"]}))

        return events


def build_card_chat_messages(
    *,
    graph: dict[str, Any],
    target_node_id: str,
    question: str,
    body: str = "",
    history: list[dict[str, str]] | None = None,
    profile_snapshot: str = "",
    reference_summaries: list[dict[str, Any]] | None = None,
    reference_chunks: list[dict[str, Any]] | None = None,
    max_context_chars: int = MAX_CARD_CHAT_CONTEXT_CHARS,
) -> list[dict[str, str]]:
    """构造「选卡提问 · 基于卡片锚点总结全文并作答」的完整上下文 Prompt（纯对话只读，不修改图谱）。"""
    state = normalize_graph_state(graph)
    by_id = {str(n["id"]): n for n in state["nodes"] if n.get("id")}
    if target_node_id not in by_id:
        raise ValueError(f"目标节点 {target_node_id} 不存在于当前画布")
    target_node = by_id[target_node_id]
    ancestor_path = extract_node_ancestor_path(state, target_node_id, max_hops=12)

    solid_nodes, roots, children_map, _ = _collect_tour_scope_nodes(state)
    parent_id = str(target_node.get("parent_id") or "") or None
    siblings = [
        n
        for n in solid_nodes
        if (str(n.get("parent_id") or "") or None) == parent_id and str(n["id"]) != target_node_id
    ]
    direct_children = [
        n
        for n in state["nodes"]
        if str(n.get("parent_id") or "") == target_node_id and n.get("kind") != "ghost_question"
    ]

    system_content = CARD_CHAT_SYSTEM_PROMPT
    if profile_snapshot.strip():
        system_content = (
            f"{CARD_CHAT_SYSTEM_PROMPT}\n\n"
            "[PERSONAL_PROFILE]\n"
            f"{profile_snapshot.strip()[:550]}"
        )

    target_kind = str(target_node.get("kind") or "fact")
    target_kind_cn = CARD_KIND_CN_LABELS.get(target_kind, target_kind)
    lines: list[str] = [
        f"[CARD_ANCHORED_QA target_id={target_node_id} kind={target_kind}]",
        "",
        "【当前选中的锚点卡片】",
        f"- 类型：{target_kind_cn}",
        f"- 卡片内容：{str(target_node.get('label') or '').strip()}",
    ]
    target_latex = clean_latex_expression(target_node.get("latex"))
    if target_latex:
        lines.append(f"- 公式 LaTeX：$${target_latex}$$")
    if target_node.get("note"):
        lines.append(f"- 卡片备注：{str(target_node['note']).strip()}")
    ev = target_node.get("evidence")
    if isinstance(ev, dict) and ev.get("quote"):
        lines.append(f"- 对应原文切片：“{str(ev['quote']).strip()[:240]}”")
    if target_node.get("ai_review"):
        lines.append(f"- 既有 AI 评价：{str(target_node['ai_review']).strip()}")

    if ancestor_path:
        lines.append("")
        lines.append("【该卡片在树中的上游推理路径（根 → 当前卡片）】")
        for depth, anc in enumerate(ancestor_path, start=1):
            anc_kind_cn = CARD_KIND_CN_LABELS.get(str(anc.get("kind") or "fact"), "节点")
            tag = "★ 当前卡片" if str(anc["id"]) == target_node_id else f"第 {depth} 层"
            lines.append(f"- ({tag} · {anc_kind_cn}) {str(anc.get('label') or '').strip()}")

    if siblings:
        lines.append("")
        lines.append("【同级并列/竞争卡片（横向对照）】")
        for sib in siblings[:8]:
            sib_kind_cn = CARD_KIND_CN_LABELS.get(str(sib.get("kind") or "fact"), "节点")
            lines.append(f"- [{sib_kind_cn}] {str(sib.get('label') or '').strip()}")

    if direct_children:
        lines.append("")
        lines.append("【该卡片下属子卡片（下游推演）】")
        for child in direct_children[:10]:
            c_kind_cn = CARD_KIND_CN_LABELS.get(str(child.get("kind") or "fact"), "节点")
            c_line = f"- [{c_kind_cn}] {str(child.get('label') or '').strip()}"
            c_latex = clean_latex_expression(child.get("latex"))
            if c_latex:
                c_line += f" | LaTeX: {c_latex[:120]}"
            if child.get("note"):
                c_line += f"（{str(child['note']).strip()[:80]}）"
            lines.append(c_line)

    root_of_target = str(ancestor_path[0]["id"]) if ancestor_path else None
    ordered_roots = sorted(
        roots,
        key=lambda r: 0 if (root_of_target and str(r["id"]) == root_of_target) else 1,
    )
    tree_outline = _render_indented_tree_outline(
        ordered_roots,
        children_map,
        max_chars=4200,
        highlight_node_id=target_node_id,
    )
    if tree_outline:
        lines.append("")
        lines.append("【整棵思考图谱全局脉络大纲】")
        lines.append(tree_outline)

    clean_body = (body or "").strip()
    synthesized_md = str(
        synthesize_graph_to_markdown(state, include_reference_footnotes=True).get("markdown") or ""
    ).strip()
    lines.append("")
    lines.append("【全文内容（日记/画板正文与图谱全量合流）】")
    if clean_body:
        lines.append(clean_body[:3600])
        if synthesized_md and len(clean_body) < 1200:
            lines.append("\n[图谱非正文扩展卡片合流补充]\n" + synthesized_md[:1800])
    elif synthesized_md:
        lines.append(synthesized_md[:4200])
    else:
        lines.append("（当前无独立线性正文，全部内容已体现在上方思考图谱卡片中）")

    if reference_summaries:
        lines.append("")
        lines.append("【关联参考文献概览】")
        for ref in reference_summaries[:4]:
            lines.append(
                f"- 《{str(ref.get('title') or '未命名文献')}》：{str(ref.get('summary_text') or '').strip()[:220]}"
            )

    if reference_chunks:
        lines.append("")
        lines.append("【命中的参考文献原文片段】")
        used_now = sum(len(x) for x in lines)
        for chunk in reference_chunks[:4]:
            block = (
                f"[《{chunk.get('doc_title', '')}》 · {chunk.get('heading', '')}]\n"
                f"{str(chunk.get('chunk_text') or '').strip()}"
            )
            if used_now + len(block) + 900 > max_context_chars:
                break
            lines.append(block)
            used_now += len(block)

    context_block = "\n".join(lines)
    if len(context_block) > max_context_chars:
        context_block = context_block[: max_context_chars - 1] + "…"

    messages: list[dict[str, str]] = [
        {"role": "system", "content": system_content},
    ]
    cleaned_history: list[dict[str, str]] = []
    for turn in (history or [])[-10:]:
        role = str(turn.get("role") or "").strip()
        content = str(turn.get("content") or "").strip()
        if role in ("user", "assistant") and content:
            cleaned_history.append({"role": role, "content": content[:1600]})

    clean_question = question.strip()[:2000]
    if not cleaned_history:
        messages.append(
            {
                "role": "user",
                "content": f"{context_block}\n\n【用户围绕该卡片的提问】\n{clean_question}",
            }
        )
    else:
        first_user_inserted = False
        for turn in cleaned_history:
            if turn["role"] == "user" and not first_user_inserted:
                messages.append(
                    {
                        "role": "user",
                        "content": f"{context_block}\n\n【对话历史 - 用户首问】\n{turn['content']}",
                    }
                )
                first_user_inserted = True
            else:
                messages.append(turn)
        if not first_user_inserted:
            messages.append({"role": "user", "content": f"{context_block}\n\n【用户围绕该卡片的提问】\n{clean_question}"})
        else:
            messages.append({"role": "user", "content": f"【用户继续围绕该卡片追问】\n{clean_question}"})

    return messages


# ———————————————————— 内置 MockThinkingEngine（无卡开发/E2E 联调） ————————————————————


_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;\n]+")


def _locate_slice(raw_text: str, fragment: str) -> dict[str, Any] | None:
    frag = fragment.strip()
    if not frag:
        return None
    idx = raw_text.find(frag)
    if idx < 0:
        return None
    return {"start": idx, "end": idx + len(frag), "quote": frag}


_EXPLICIT_LATEX_BLOCK_RE = re.compile(
    r"\$\$([^$]+?)\$\$|\\\[(.+?)\\\]|\\\((.+?)\\\)|(?<!\$)\$([^$\n]{2,200})\$(?!\$)",
    re.DOTALL,
)
_SIMPLE_EQUATION_RE = re.compile(
    r"([A-Za-z][A-Za-z0-9_^{}()\\]{0,28}\s*(?:=|≈|≤|≥)\s*[A-Za-z0-9_^{}()\\+\-*/·×÷√∑∏∂\s.]{1,64})"
)


def _extract_mock_latex(sentence: str) -> str:
    """从句子中提取显式 LaTeX 定界符公式或简单等式，供 Mock 引擎产出 formula 卡片。"""
    raw = (sentence or "").strip()
    if not raw:
        return ""
    spans = _extract_explicit_math_spans(raw)
    if spans:
        cleaned = clean_latex_expression(spans[0][2])
        if cleaned:
            return cleaned
    if "\\" in raw and any(tok in raw for tok in ("\\frac", "\\sqrt", "\\sum", "\\int", "\\prod", "\\partial", "\\operatorname", "\\alpha", "\\beta", "\\sigma", "\\lambda", "\\nabla")):
        return clean_latex_expression(raw)
    eq_match = _SIMPLE_EQUATION_RE.search(raw)
    if eq_match:
        expr = eq_match.group(1).strip()
        expr = expr.replace("·", r"\cdot ").replace("×", r"\times ").replace("≈", r"\approx ").replace("≤", r"\le ").replace("≥", r"\ge ")
        if "√" in expr:
            expr = re.sub(r"√\(([^)]+)\)", r"\\sqrt{\1}", expr)
            expr = re.sub(r"√([A-Za-z0-9_]+)", r"\\sqrt{\1}", expr)
        return clean_latex_expression(expr)
    return ""


def _infer_mock_tag_and_icon(sentence: str, kind: CardKind) -> tuple[str, str]:
    """为离线 Mock 引擎推断贴合主题语境的动态短标签与视觉图标。"""
    if kind == "formula":
        return "核心公式", "∑"
    if kind == "conclusion":
        if any(k in sentence for k in ("架构", "方案", "选型", "路线")):
            return "选型拍板", "🧭"
        return "核心主张", "💡"
    if kind == "issue":
        if any(k in sentence for k in ("报错", "崩溃", "异常", "超时", "故障", "bug", "Bug")):
            return "故障现象", "🩺"
        if any(k in sentence for k in ("论文", "定理", "推导", "公式", "能量", "注意力")):
            return "核心课题", "📐"
        if any(k in sentence for k in ("选", "对比", "方案", "架构")):
            return "选型议题", "🧭"
        return "核心主线", "🎯"
    if kind == "option":
        if any(k in sentence for k in ("根因", "排查", "怀疑", "泄漏")):
            return "根因假设", "🔬"
        return "候选路线", "⚡"
    if kind == "pro":
        if any(k in sentence for k in ("延迟", "快", "吞吐", "命中", "零重算", "性能")):
            return "性能收益", "⏱️"
        return "支撑依据", "📈"
    if kind == "con":
        if any(k in sentence for k in ("显存", "OOM", "溢出", "内存")):
            return "资源隐患", "🧱"
        return "边界风险", "⚠️"
    if kind == "action":
        if any(k in sentence for k in ("验证", "测试", "压测", "跑通", "实验")):
            return "验证步骤", "🧪"
        return "推进计划", "🔧"
    if any(k in sentence for k in ("状态", "心情", "放松", "开心", "不错", "疲惫")):
        return "当下状态", "🌿"
    if any(k in sentence for k in ("显存", "GB", "上限", "预算", "离线", "断网")):
        return "硬性约束", "🧱"
    if any(k in sentence for k in ("定义", "方程", "方差", "饱和", "收敛")):
        return "机制原理", "📊"
    return "背景脉络", "📌"


def _classify_sentence(sentence: str, *, is_first: bool) -> CardKind:
    if is_first:
        return "issue"
    if any(k in sentence for k in ("我的判断是", "我认为", "我的结论是", "结论是", "我的建议是", "建议是", "我的看法是")):
        return "conclusion"
    if _extract_mock_latex(sentence):
        return "formula"
    if any(k in sentence for k in ("方案", "路径", "或者", "备选", "对比", "选择", "采用", "option")):
        return "option"
    if any(k in sentence for k in ("打算", "计划", "准备", "晚上", "明天", "跑通", "学习", "待办")):
        return "action"
    if any(k in sentence for k in ("优势", "好处", "快", "命中", "零重算", "丝滑", "支持", "提升", "解决")):
        return "pro"
    if any(k in sentence for k in ("风险", "缺点", "代价", "担心", "但是", "不过", "瓶颈", "卡顿", "抖动", "顾虑")):
        return "con"
    if any(k in sentence for k in ("如何", "怎么", "目标", "问题", "思考", "?", "？")):
        return "option"
    return "fact"


class MockThinkingEngine:
    """无 GPU 环境内置双模型 Mock 引擎，保留真实前缀对齐、门控判定与分段流式体感。"""

    def __init__(self, *, step_delay_ms: float = 45.0) -> None:
        self.step_delay_ms = max(0.0, float(step_delay_ms))
        self.recorded_prompts: list[dict[str, Any]] = []
        self.last_active_topic: str | None = None

    async def evaluate_turn(
        self,
        *,
        body: str,
        prev_body: str,
        graph_summary: str,
    ) -> GateDecision:
        started = time.perf_counter()
        if self.step_delay_ms > 0:
            await asyncio.sleep(min(0.025, self.step_delay_ms / 1000.0))
        gate_ms = max(12.0, (time.perf_counter() - started) * 1000.0)
        decision = _heuristic_gate_decision(body, prev_body, graph_summary, gate_ms=gate_ms)
        return GateDecision(
            should_update=decision.should_update,
            thinking_move=decision.thinking_move,
            complexity=decision.complexity,
            label_mass=decision.label_mass,
            need_rag=decision.need_rag,
            profile=decision.profile,
            gate_ms=gate_ms,
            fallback=False,
            entry_mode=decision.entry_mode,
            topology=decision.topology,
            topology_source=decision.topology_source,
        )

    async def filter_sidecar_candidates(
        self,
        *,
        query: str,
        candidates: list[SidecarCandidate],
        target_node_id: str | None = None,
    ) -> list[SidecarHint]:
        if self.step_delay_ms > 0:
            await asyncio.sleep(min(0.06, self.step_delay_ms / 1000.0))
        hints: list[SidecarHint] = []
        for cand in candidates[:2]:
            relation: RagRelation = "similar_case"
            if any(k in cand.snippet for k in ("放弃", "回退", "旧方案")):
                relation = "archived_attempt"
            elif any(k in cand.snippet for k in ("调整", "改变", "不同")):
                relation = "view_shift"
            hints.append(
                SidecarHint(
                    ref_id=cand.ref_id,
                    source_type=cand.source_type,
                    source_id=cand.source_id,
                    title=cand.title,
                    snippet=cand.snippet,
                    relation=relation,
                    confidence=min(0.96, max(0.72, float(cand.score))),
                    target_node_id=target_node_id,
                    created_at=cand.created_at,
                    metadata=cand.metadata,
                )
            )
        return hints

    async def reconcile_deletion_candidates(
        self,
        *,
        body: str,
        deleted_text: str,
        candidates: list[dict[str, Any]],
    ) -> ReconcileDecisionResult:
        started = time.perf_counter()
        if self.step_delay_ms > 0:
            await asyncio.sleep(min(0.02, self.step_delay_ms / 1000.0))
        eligible = [n for n in candidates if not is_non_body_origin_node(n) and n.get("id")]
        remove_ids = [
            str(node["id"])
            for node in eligible
            if _lexical_should_remove_node(node, raw_text=body, deleted_text=deleted_text)
        ]
        reconcile_ms = max(8.0, (time.perf_counter() - started) * 1000.0)
        return ReconcileDecisionResult(
            remove_node_ids=remove_ids,
            reconcile_ms=reconcile_ms,
            checked_count=len(eligible),
            source="mock_lexical",
        )

    async def predict_graph_choice(
        self,
        *,
        state_obj: dict[str, Any],
        questions: dict[str, Any],
    ) -> dict[str, Any] | None:
        built = build_sglang_graph_choice_payload("mock-decision-0.6b", state_obj, questions)
        if built is None:
            return None
        qid, option_keys, _ = built
        if self.step_delay_ms > 0:
            await asyncio.sleep(min(0.015, self.step_delay_ms / 1000.0))
        opts_meta: dict[str, dict[str, Any]] = {}
        raw_opts = state_obj.get("options")
        if isinstance(raw_opts, list):
            for item in raw_opts:
                if isinstance(item, dict) and item.get("option_id"):
                    opts_meta[str(item["option_id"])] = item
        logits: dict[str, float] = {}
        for idx, oid in enumerate(option_keys):
            meta = opts_meta.get(oid) or {}
            pros = meta.get("pros_summary") if isinstance(meta.get("pros_summary"), list) else []
            cons = meta.get("cons_summary") if isinstance(meta.get("cons_summary"), list) else []
            logits[oid] = 0.42 * (len(pros) - len(cons)) + (0.34 if idx == 0 else -0.06 * idx)
        max_l = max(logits.values())
        exps = {k: math.exp(logits[k] - max_l) for k in option_keys}
        tot = sum(exps.values()) or 1.0
        probs = {k: round(exps[k] / tot, 6) for k in option_keys}
        top_oid = max(option_keys, key=lambda k: probs[k])
        return {
            "question_id": qid,
            "predicted_option_id": top_oid,
            "predicted_prob": round(probs[top_oid], 4),
            "probabilities": probs,
            "gate_ms": 4.2,
            "source": "mock",
        }

    async def stream_graph_ops(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        raw_text: str,
        current_graph: dict[str, Any],
        allow_remove: bool = False,
    ) -> AsyncIterator[tuple[dict[str, Any], float]]:
        self.recorded_prompts.append(
            {
                "messages": copy.deepcopy(messages),
                "profile": profile.to_dict(),
            }
        )
        state = normalize_graph_state(current_graph)
        existing_nodes = state["nodes"]
        existing_by_id = {str(n["id"]): n for n in existing_nodes}
        existing_by_label = {
            str(n.get("label", "")): str(n["id"])
            for n in existing_nodes
            if n.get("kind") != "ghost_question" and n.get("label")
        }
        existing_ghost_ids = {
            str(n["id"]) for n in existing_nodes if n.get("kind") == "ghost_question"
        }

        ops_to_emit: list[dict[str, Any]] = []

        # 语义对账兜底：若 Prompt 附带「本轮删减内容」，对不再被当前正文支撑的已有卡片输出 remove_node
        deleted_section = ""
        if messages:
            last_content = str(messages[-1].get("content") or "")
            marker = "本轮删减内容：\n"
            end_marker = "\n当前画布状态："
            m_idx = last_content.find(marker)
            if m_idx >= 0:
                e_idx = last_content.find(end_marker, m_idx + len(marker))
                deleted_section = (
                    last_content[m_idx + len(marker) : e_idx]
                    if e_idx >= 0
                    else last_content[m_idx + len(marker) :]
                ).strip()

        removed_node_ids: set[str] = set()
        if deleted_section:
            for node in existing_nodes:
                nid = str(node.get("id") or "")
                if not nid or is_non_body_origin_node(node) or node.get("kind") == "ghost_question":
                    continue
                if _lexical_should_remove_node(node, raw_text=raw_text, deleted_text=deleted_section):
                    removed_node_ids.add(nid)
                    ops_to_emit.append({"op": "remove_node", "id": nid})

        surviving_nodes = [n for n in existing_nodes if str(n.get("id")) not in removed_node_ids]
        sanitized_text, _ = sanitize_thinking_input(raw_text)
        paragraph_blocks = [
            block.strip()
            for block in re.split(r"\n[ \t]*\n+", sanitized_text)
            if block.strip()
        ]
        paragraph_segments: list[list[str]] = [
            [seg.strip() for seg in _SENTENCE_SPLIT_RE.split(block) if seg.strip()]
            for block in paragraph_blocks
        ]
        paragraph_segments = [segs for segs in paragraph_segments if segs]
        if not paragraph_segments:
            parser_ghosts = set(existing_ghost_ids)
            for step_idx, raw_op in enumerate(ops_to_emit, start=1):
                if self.step_delay_ms > 0:
                    await asyncio.sleep(self.step_delay_ms / 1000.0)
                validated = parse_and_validate_graph_op(
                    json.dumps(raw_op, ensure_ascii=False),
                    raw_text,
                    existing_ghost_ids=parser_ghosts,
                )
                if validated is not None:
                    simulated_tps = 132.0 + (step_idx * 4.5) % 24.0
                    yield validated, simulated_tps
            return

        first_root_id = next(
            (str(n["id"]) for n in surviving_nodes if n.get("kind") == "issue" and n.get("parent_id") is None),
            None,
        ) or next((str(n["id"]) for n in surviving_nodes if n.get("kind") == "issue"), "n_root")
        active_anchor_id = first_root_id

        for p_idx, segments in enumerate(paragraph_segments):
            para_root_id: str | None = first_root_id if p_idx == 0 else None
            para_last_option_id: str | None = (
                next(
                    (
                        str(n["id"])
                        for n in reversed(surviving_nodes)
                        if n.get("kind") == "option" and n.get("parent_id") == first_root_id
                    ),
                    None,
                )
                if p_idx == 0
                else None
            )

            for s_idx, seg in enumerate(segments):
                # 忽略尚未填写答案的盲点引导骨架空行（如「关于…，我的判断是：」）
                if is_unanswered_skeleton_only_text(seg, state):
                    continue
                # 忽略全文最末尾的悬空未写完半句（如「包括如何借助」）
                is_last_overall = p_idx == len(paragraph_segments) - 1 and s_idx == len(segments) - 1
                if is_last_overall and raw_text.rstrip() and raw_text.rstrip()[-1] not in _SENTENCE_END_CHARS:
                    if is_incomplete_clause_text(extract_active_clause(seg)):
                        continue
                # 若本行属于已转正子议题（issue 的 evidence.quote 为以冒号结尾的引导骨架前缀），将冒号后回答挂为该子议题的子卡片
                matched_subissue = next(
                    (
                        n
                        for n in reversed(surviving_nodes)
                        if n.get("kind") == "issue"
                        and isinstance(n.get("evidence"), dict)
                        and isinstance(n["evidence"].get("quote"), str)
                        and n["evidence"]["quote"].rstrip().endswith(("：", ":"))
                        and seg.startswith(n["evidence"]["quote"])
                        and len(seg) > len(n["evidence"]["quote"])
                    ),
                    None,
                )
                if matched_subissue is not None:
                    sub_id = str(matched_subissue["id"])
                    sub_prefix = str(matched_subissue["evidence"]["quote"])
                    ans_seg = seg[len(sub_prefix) :].strip()
                    if not ans_seg or is_incomplete_clause_text(ans_seg):
                        continue
                    if s_idx == 0:
                        para_root_id = sub_id
                    kind = _classify_sentence(seg, is_first=False)
                    label = ans_seg[:80]
                    if label in existing_by_label and existing_by_label[label] not in removed_node_ids:
                        if kind == "option":
                            para_last_option_id = existing_by_label[label]
                        continue
                    continued_ans = next(
                        (
                            n
                            for n in reversed(surviving_nodes)
                            if n.get("parent_id") == sub_id
                            and n.get("kind") != "ghost_question"
                            and isinstance(n.get("evidence"), dict)
                            and isinstance(n["evidence"].get("quote"), str)
                            and n["evidence"]["quote"]
                            and ans_seg.startswith(n["evidence"]["quote"])
                            and len(ans_seg) > len(n["evidence"]["quote"])
                        ),
                        None,
                    )
                    if continued_ans is not None:
                        node_id = str(continued_ans["id"])
                    else:
                        digest = hashlib.sha1(f"ans:{sub_id}:{ans_seg[:18]}".encode("utf-8")).hexdigest()[:6]
                        node_id = f"n_{kind}_{digest}"
                    parent_id = sub_id
                    if kind == "option":
                        para_last_option_id = node_id
                    if (
                        node_id in existing_by_id
                        and node_id not in removed_node_ids
                        and existing_by_id[node_id].get("label") == label
                    ):
                        continue
                    ev = _locate_slice(raw_text, ans_seg)
                    op = {
                        "op": "upsert_node",
                        "id": node_id,
                        "kind": kind,
                        "label": label,
                        "parent_id": parent_id,
                    }
                    if ev is not None:
                        op["evidence"] = ev
                    if kind == "conclusion":
                        op["ai_review"] = build_fallback_conclusion_ai_review(
                            label,
                            answer_quote=ans_seg,
                            topic_label=str(matched_subissue.get("label") or ""),
                        )
                    ops_to_emit.append(op)
                    ops_to_emit.append(
                        {
                            "op": "upsert_edge",
                            "id": f"e_{parent_id}_{node_id}",
                            "from": parent_id,
                            "to": node_id,
                            "relation": "回答判断",
                        }
                    )
                    continue
                kind = _classify_sentence(seg, is_first=(s_idx == 0))
                label = seg[:80]
                if label in existing_by_label and existing_by_label[label] not in removed_node_ids:
                    existing_match_id = existing_by_label[label]
                    if s_idx == 0:
                        para_root_id = existing_match_id
                    elif kind == "option":
                        para_last_option_id = existing_match_id
                    continue

                continued_node = next(
                    (
                        n
                        for n in reversed(surviving_nodes)
                        if n.get("kind") != "ghost_question"
                        and isinstance(n.get("evidence"), dict)
                        and isinstance(n["evidence"].get("quote"), str)
                        and n["evidence"]["quote"]
                        and seg.startswith(n["evidence"]["quote"])
                        and len(seg) > len(n["evidence"]["quote"])
                    ),
                    None,
                )

                if s_idx == 0:
                    if p_idx == 0:
                        node_id = para_root_id or first_root_id
                    elif continued_node is not None and continued_node.get("parent_id") is None:
                        node_id = str(continued_node["id"])
                    else:
                        root_digest = hashlib.sha1(f"p{p_idx}:{seg[:18]}".encode("utf-8")).hexdigest()[:6]
                        node_id = f"n_root_{root_digest}"
                    para_root_id = node_id
                    parent_id = None
                else:
                    if continued_node is not None:
                        node_id = str(continued_node["id"])
                        parent_id = continued_node.get("parent_id")
                    else:
                        hash_seed = f"{s_idx}:{seg[:18]}" if p_idx == 0 else f"p{p_idx}:{s_idx}:{seg[:18]}"
                        digest = hashlib.sha1(hash_seed.encode("utf-8")).hexdigest()[:6]
                        node_id = f"n_{kind}_{digest}"
                        if kind in ("pro", "con") and para_last_option_id:
                            parent_id = para_last_option_id
                        else:
                            parent_id = para_root_id or first_root_id
                    if kind == "option":
                        para_last_option_id = node_id

                if node_id in existing_by_id and node_id not in removed_node_ids and existing_by_id[node_id].get("label") == label:
                    continue

                ev = _locate_slice(raw_text, seg)
                mock_tag, mock_icon = _infer_mock_tag_and_icon(seg, kind)
                op: dict[str, Any] = {
                    "op": "upsert_node",
                    "id": node_id,
                    "kind": kind,
                    "tag": mock_tag,
                    "icon": mock_icon,
                    "label": label,
                    "parent_id": parent_id,
                }
                if ev is not None:
                    op["evidence"] = ev
                if kind == "conclusion":
                    op["ai_review"] = build_fallback_conclusion_ai_review(label, answer_quote=seg)
                elif kind == "formula":
                    mock_latex = _extract_mock_latex(seg)
                    if mock_latex:
                        op["latex"] = mock_latex
                ops_to_emit.append(op)
                if parent_id:
                    rel = {
                        "conclusion": "核心判断",
                        "formula": "公式推导",
                        "action": "行动计划",
                        "option": "备选路径",
                        "pro": "支撑论据",
                        "con": "潜在顾虑",
                        "fact": "前提约束",
                    }.get(kind, "推演")
                    ops_to_emit.append(
                        {
                            "op": "upsert_edge",
                            "id": f"e_{parent_id}_{node_id}",
                            "from": parent_id,
                            "to": node_id,
                            "relation": rel,
                        }
                    )

            if para_last_option_id or para_root_id:
                active_anchor_id = para_last_option_id or para_root_id or active_anchor_id

        # 若本轮属于纯删减对账且未产生新内容，不强行再挂新的待思考盲点
        if deleted_section and not any(op.get("op") == "upsert_node" for op in ops_to_emit):
            parser_ghosts = set(existing_ghost_ids)
            for step_idx, raw_op in enumerate(ops_to_emit, start=1):
                if self.step_delay_ms > 0:
                    await asyncio.sleep(self.step_delay_ms / 1000.0)
                validated = parse_and_validate_graph_op(
                    json.dumps(raw_op, ensure_ascii=False),
                    raw_text,
                    existing_ghost_ids=parser_ghosts,
                )
                if validated is not None:
                    simulated_tps = 132.0 + (step_idx * 4.5) % 24.0
                    yield validated, simulated_tps
            return

        # 生成最多 1 条紧扣语境的待思考盲点（确保全图 ghost_question <= 2 且不与已有盲点或已转正议题重复）
        existing_all_ids = {str(n.get("id", "")) for n in existing_nodes if n.get("id")}
        existing_topic_labels: set[str] = set()
        for n in existing_nodes:
            raw_lbl = str(n.get("label", "")).strip()
            if not raw_lbl:
                continue
            existing_topic_labels.add(raw_lbl)
            stripped_lbl = raw_lbl.removeprefix("待思考：").removeprefix("待思考:").strip()
            if stripped_lbl:
                existing_topic_labels.add(stripped_lbl)
                existing_topic_labels.add(f"待思考：{stripped_lbl}")
        ghost_templates = [
            (
                "待思考：这个方向最容易忽略的边界条件或验证指标是什么？",
                "关于这个方向的边界条件和验证标准，我打算先核对：",
            ),
            (
                "待思考：如果前提发生变化，最小代价的回退或替代方案是什么？",
                "如果关键前提出现变化，我准备这样最小代价切换：",
            ),
        ]
        chosen_ghost = next(
            (
                tpl
                for tpl in ghost_templates
                if tpl[0] not in existing_topic_labels
                and not is_ghost_topic_already_resolved(
                    raw_text,
                    {"label": tpl[0], "insert_skeleton": tpl[1]},
                    {"nodes": existing_nodes},
                )
            ),
            None,
        )
        anchor_id = active_anchor_id
        ghost_id = f"g_{hashlib.sha1(raw_text[-40:].encode('utf-8')).hexdigest()[:6]}"
        if chosen_ghost is not None and ghost_id in existing_all_ids:
            ghost_id = f"g_{hashlib.sha1((raw_text[-40:] + chosen_ghost[0]).encode('utf-8')).hexdigest()[:6]}"
        if (
            chosen_ghost is not None
            and len(existing_ghost_ids) < MAX_GHOST_QUESTIONS
            and ghost_id not in existing_all_ids
        ):
            ops_to_emit.append(
                {
                    "op": "upsert_node",
                    "id": ghost_id,
                    "kind": "ghost_question",
                    "label": chosen_ghost[0],
                    "parent_id": anchor_id,
                    "insert_skeleton": chosen_ghost[1],
                }
            )
            ops_to_emit.append(
                {
                    "op": "upsert_edge",
                    "id": f"e_{anchor_id}_{ghost_id}",
                    "from": anchor_id,
                    "to": ghost_id,
                    "relation": "待追问",
                }
            )

        parser_ghosts = set(existing_ghost_ids)
        for step_idx, raw_op in enumerate(ops_to_emit, start=1):
            if self.step_delay_ms > 0:
                await asyncio.sleep(self.step_delay_ms / 1000.0)
            validated = parse_and_validate_graph_op(
                json.dumps(raw_op, ensure_ascii=False),
                raw_text,
                existing_ghost_ids=parser_ghosts,
            )
            if validated is not None:
                # 模拟 MTP 吞吐读数（W7900D 目标 110–160 tok/s）
                simulated_tps = 132.0 + (step_idx * 4.5) % 24.0
                yield validated, simulated_tps

    async def stream_diverge_ops(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        target_node_id: str,
        raw_text: str = "",
        reference_docs: dict[str, str] | None = None,
        default_origin: NodeOrigin = "ai_diverged",
        default_stage: NodeStage = "candidate",
        max_cards: int = MAX_DIVERGE_CARDS,
        mode: DivergeMode = "drill_down",
        user_prompt: str = "",
        reference_chunks: list[dict[str, Any]] | None = None,
        target_label: str = "",
        target_kind: str = "fact",
    ) -> AsyncIterator[tuple[dict[str, Any], float]]:
        self.recorded_prompts.append(
            {
                "kind": "diverge",
                "target_node_id": target_node_id,
                "mode": mode,
                "messages": copy.deepcopy(messages),
                "profile": profile.to_dict(),
            }
        )
        ops_to_emit: list[dict[str, Any]] = []
        clean_prompt = (user_prompt or "").strip()
        seed_base = f"{target_node_id}:{mode}:{clean_prompt[:32]}:{len(reference_chunks or [])}"
        prefix_hash = hashlib.sha1(seed_base.encode("utf-8")).hexdigest()[:6]

        if mode == "free_prompt" and clean_prompt and default_stage == "committed":
            segments = [s.strip() for s in _SENTENCE_SPLIT_RE.split(clean_prompt) if s.strip()][:max_cards]
            if not segments:
                segments = [clean_prompt[:80]]
            for idx, seg in enumerate(segments, start=1):
                nid = f"d_{prefix_hash}_{idx}"
                kind = _classify_sentence(seg, is_first=False)
                ops_to_emit.append(
                    {
                        "op": "upsert_node",
                        "id": nid,
                        "kind": kind,
                        "label": seg[:64],
                        "parent_id": target_node_id,
                        "origin": "node_input",
                        "stage": "committed",
                    }
                )
                ops_to_emit.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_{target_node_id}_{nid}",
                        "from": target_node_id,
                        "to": nid,
                        "relation": "延伸补充",
                    }
                )
        elif reference_chunks:
            for idx, chunk in enumerate(reference_chunks[: min(3, max_cards)], start=1):
                nid = f"d_ref_{prefix_hash}_{idx}"
                heading = str(chunk.get("heading") or "").strip()
                chunk_text = str(chunk.get("chunk_text") or "").strip()
                doc_id = str(chunk.get("doc_id") or "")
                chunk_id = str(chunk.get("chunk_id") or "")
                first_sent = next((s.strip() for s in _SENTENCE_SPLIT_RE.split(chunk_text) if len(s.strip()) >= 6), chunk_text[:36])
                quote = first_sent[:48]
                label_prefix = f"{heading}：" if heading and heading not in first_sent[:16] else ""
                label = f"{label_prefix}{first_sent[:26]}"[:48]
                kind: CardKind = "con" if mode == "challenge" else ("action" if mode == "actionize" else "fact")
                ops_to_emit.append(
                    {
                        "op": "upsert_node",
                        "id": nid,
                        "kind": kind,
                        "label": label,
                        "parent_id": target_node_id,
                        "origin": "reference",
                        "stage": default_stage,
                        "note": f"依据文献《{chunk.get('doc_title', '')}》{heading or '正文'}片段展开。",
                        "evidence": {
                            "quote": quote,
                            "source_type": "inbox_doc",
                            "source_id": doc_id,
                            "chunk_id": chunk_id,
                        },
                    }
                )
                ops_to_emit.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_{target_node_id}_{nid}",
                        "from": target_node_id,
                        "to": nid,
                        "relation": "文献细化" if mode != "challenge" else "边界质疑",
                    }
                )
        else:
            focus = (clean_prompt or target_label or "当前节点")[:18]
            kind_specific: dict[tuple[str, DivergeMode], list[tuple[CardKind, str, str]]] = {
                ("issue", "broad_explore"): [
                    ("option", f"路线 A：渐进式落地「{focus}」", "优先复用现有模块，降低冷启动成本"),
                    ("option", f"路线 B：彻底解耦重构「{focus}」", "一次性理清边界，换取长期演进弹性"),
                    ("fact", f"选型判定标尺：延迟、维护成本与离线可用性", "在两条路线间拍板前需对齐的核心指标"),
                ],
                ("con", "actionize"): [
                    ("action", f"规避预案：为「{focus}」增加降级兜底开关", "触发异常阈值时自动回退安全路径"),
                    ("action", f"前置压测：在隔离环境复现「{focus}」极端边界", "上线前用合成夹具量化真实影响面"),
                    ("option", f"替代绕行：通过局部裁剪减少暴露面", "从源头收敛风险波及半径"),
                ],
                ("option", "challenge"): [
                    ("con", f"短板审视：「{focus}」在资源受限时的退化风险", "核验高负载或弱网条件下的稳定性"),
                    ("con", f"隐性迁移与维护成本可能超出预期", "检查与既有契约、状态同步的耦合度"),
                    ("fact", f"证伪测试：验证该方案成立的最小门槛", "用小样本对照测试快速排除盲目投入"),
                ],
                ("pro", "challenge"): [
                    ("con", f"前提限定：「{focus}」依赖特定分布假设", "输入分布偏移时收益可能明显衰减"),
                    ("fact", f"反例核验：寻找该优势不成立的边界样本", "避免把局部收益外推为全局结论"),
                ],
                ("conclusion", "challenge"): [
                    ("con", f"盲区审视：「{focus}」依赖的隐含前提可能不成立", "核验高压或异常场景下的职责与边界偏移"),
                    ("fact", f"证伪指标：界定「{focus}」失效的观测阈值", "补充量化准入线以防执行走形"),
                ],
                ("formula", "drill_down"): [
                    ("formula", f"推导展开：「{focus}」变量分解", "将原表达式拆解为可逐项检查的子项"),
                    ("fact", f"符号释义：明确「{focus}」各变量单位与取值范围", "核对输入向量维度与常数假设"),
                ],
                ("formula", "challenge"): [
                    ("con", f"边界风险：「{focus}」在零分母或极大输入时可能失效", "检查定义域限制与数值稳定性"),
                    ("fact", f"成立前提：核验「{focus}」依赖的独立性或线性假设", "标注近似失效时的误差上界"),
                ],
                ("formula", "actionize"): [
                    ("action", f"算例验证：代入两组极端边界值手算「{focus}」", "比对输出量级与直觉趋势"),
                    ("fact", f"量纲检查：验证等式两侧物理单位或矩阵形状一致", "防止维度错配引发隐蔽错误"),
                ],
            }
            templates: dict[DivergeMode, list[tuple[CardKind, str, str]]] = {
                "drill_down": [
                    ("fact", f"拆解「{focus}」的核心前置条件", "明确成立前提与关键输入变量"),
                    ("option", f"路径 A：最小闭环验证「{focus}」", "优先小样本实测以降低返工成本"),
                    ("option", f"路径 B：系统重构「{focus}」底层约束", "适合需要长期演进的复用结构"),
                ],
                "challenge": [
                    ("con", f"隐含假设风险：「{focus}」在极端规模下是否失效", "核验边界条件与资源上限"),
                    ("con", f"忽略的维护代价与耦合面", "检查跨模块依赖是否带来后续演进阻力"),
                    ("fact", f"最小反例测试：如何快速证伪当前判断", "设计一条能推翻假设的对照实验"),
                ],
                "actionize": [
                    ("action", f"步骤 1：界定「{focus}」的量化验收指标", "避免模糊推进导致目标漂移"),
                    ("action", f"步骤 2：搭建最小可复现实验样本", "先跑通端到端链路再扩展范围"),
                    ("action", f"步骤 3：记录结果并决定是否分叉回退", "以实测数据为依据收敛下一步"),
                ],
                "broad_explore": [
                    ("option", f"跨领域对照：借鉴同类系统的分层解耦思路", "对比成熟方案在延迟与精度间的取舍"),
                    ("fact", f"建议查阅方向：围绕「{focus}」补充实证文献", "挂载原始资料后可进一步开卷细拆"),
                    ("pro", f"长期复利视角：抽象为可复用模块的价值", "评估一次性解决与沉淀工具的收益差"),
                ],
                "free_prompt": [
                    ("fact", f"围绕「{focus}」提炼关键约束", "梳理必须满足的硬边界"),
                    ("option", f"备选展开方向：沿着「{focus}」细化执行路径", "对比不同推进粒度的成本"),
                    ("action", f"下一步验证动作：针对「{focus}」做一次快速核验", "用明确反馈替代纯脑内推演"),
                ],
            }
            chosen = kind_specific.get((target_kind, mode), templates.get(mode, templates["drill_down"]))[:max_cards]
            for idx, (kind, label, note) in enumerate(chosen, start=1):
                nid = f"d_{prefix_hash}_{idx}"
                node_op: dict[str, Any] = {
                    "op": "upsert_node",
                    "id": nid,
                    "kind": kind,
                    "label": label,
                    "parent_id": target_node_id,
                    "origin": default_origin,
                    "stage": default_stage,
                    "note": note,
                }
                if kind == "formula":
                    node_op["latex"] = (
                        clean_latex_expression(target_node.get("latex"))
                        or r"f(x) = g(x) + \varepsilon"
                    )
                ops_to_emit.append(node_op)
                ops_to_emit.append(
                    {
                        "op": "upsert_edge",
                        "id": f"e_{target_node_id}_{nid}",
                        "from": target_node_id,
                        "to": nid,
                        "relation": "发散探索" if mode == "broad_explore" else "深入拆解",
                    }
                )

        parser_ghosts: set[str] = set()
        for step_idx, raw_op in enumerate(ops_to_emit, start=1):
            if self.step_delay_ms > 0:
                await asyncio.sleep(self.step_delay_ms / 1000.0)
            validated = parse_and_validate_graph_op(
                json.dumps(raw_op, ensure_ascii=False),
                raw_text,
                existing_ghost_ids=parser_ghosts,
                reference_docs=reference_docs,
                default_origin=default_origin,
                default_stage=default_stage,
            )
            if validated is not None:
                simulated_tps = 128.0 + (step_idx * 5.0) % 26.0
                yield validated, simulated_tps

    async def stream_tour(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        planned_stops: list[dict[str, Any]],
        valid_node_ids: list[str],
    ) -> AsyncIterator[tuple[str, dict[str, Any], float]]:
        self.recorded_prompts.append(
            {
                "kind": "tour",
                "messages": copy.deepcopy(messages),
                "profile": profile.to_dict(),
            }
        )
        for step_idx, stop in enumerate(planned_stops):
            if self.step_delay_ms > 0:
                await asyncio.sleep(min(0.03, self.step_delay_ms / 1000.0))
            simulated_tps = 136.0 + (step_idx * 6.0) % 22.0
            yield (
                "step",
                {
                    "step_index": step_idx,
                    "kind": stop["kind"],
                    "title": stop["title"],
                    "primary_node_id": stop["primary_node_id"],
                    "focus_node_ids": list(stop["focus_node_ids"]),
                },
                simulated_tps,
            )
            narration = str(stop.get("narration") or "")
            chunk_size = 18
            for offset in range(0, len(narration), chunk_size):
                if self.step_delay_ms > 0:
                    await asyncio.sleep(min(0.02, self.step_delay_ms / 1000.0))
                yield (
                    "delta",
                    {
                        "step_index": step_idx,
                        "delta": narration[offset : offset + chunk_size],
                    },
                    simulated_tps,
                )

    async def stream_card_chat(
        self,
        *,
        messages: list[dict[str, str]],
        profile: ReasoningProfile,
        graph: dict[str, Any] | None = None,
        target_node_id: str = "",
        question: str = "",
        body: str = "",
        reference_chunks: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[tuple[str, float]]:
        self.recorded_prompts.append(
            {
                "kind": "card_chat",
                "target_node_id": target_node_id,
                "question": question,
                "messages": copy.deepcopy(messages),
                "profile": profile.to_dict(),
            }
        )
        state = normalize_graph_state(graph or {"nodes": [], "edges": []})
        by_id = {str(n["id"]): n for n in state["nodes"] if n.get("id")}
        target = by_id.get(target_node_id, {})
        t_label = str(target.get("label") or target_node_id or "当前卡片").strip()
        t_kind = CARD_KIND_CN_LABELS.get(str(target.get("kind") or "fact"), "语义卡片")
        ancestor_path = extract_node_ancestor_path(state, target_node_id, max_hops=10) if target_node_id in by_id else []
        root_label = str(ancestor_path[0].get("label") or t_label).strip() if ancestor_path else t_label
        solid_nodes = [n for n in state["nodes"] if n.get("kind") != "ghost_question"]
        children = [
            n
            for n in solid_nodes
            if str(n.get("parent_id") or "") == target_node_id
        ]
        parent_id = str(target.get("parent_id") or "") or None
        siblings = [
            n
            for n in solid_nodes
            if (str(n.get("parent_id") or "") or None) == parent_id and str(n.get("id") or "") != target_node_id
        ]

        path_str = " → ".join(f"“{str(n.get('label') or '')[:20]}”" for n in ancestor_path) or f"“{t_label}”"
        summary_lines = [
            f"**全文脉络定位**：当前选中的{t_kind}卡“{t_label}”位于主线“{root_label}”下（整幅图谱共 {len(solid_nodes)} 张卡片，推导路径：{path_str}）。"
        ]
        if siblings:
            sib_preview = "、".join(f"“{str(s.get('label') or '')[:18]}”" for s in siblings[:3])
            summary_lines.append(f"横向对照同级的 {sib_preview}，它承担着当前层级的分支论点与对比锚点。")
        if children:
            child_preview = "、".join(f"“{str(c.get('label') or '')[:18]}”" for c in children[:3])
            summary_lines.append(f"向下已进一步延伸出 {child_preview} 等 {len(children)} 项具体细化。")
        if body.strip():
            first_line = next((ln.strip() for ln in body.splitlines() if ln.strip()), "")[:56]
            if first_line:
                summary_lines.append(f"结合正文草稿（“{first_line}…”），全篇核心围绕“{root_label}”的约束权衡与落地展开。")

        answer_parts = ["".join(summary_lines), ""]
        clean_q = question.strip()
        note_text = str(target.get("note") or "").strip()
        review_text = str(target.get("ai_review") or "").strip()
        detail_basis: list[str] = []
        if note_text:
            detail_basis.append(f"卡片备注指出：{note_text}")
        if review_text:
            detail_basis.append(f"既有审视提示：{review_text}")
        if reference_chunks:
            top_chunk = reference_chunks[0]
            detail_basis.append(
                f"挂载文献《{top_chunk.get('doc_title', '')}》相关段落提到：“{str(top_chunk.get('chunk_text') or '').strip()[:72]}”"
            )

        basis_str = f"（{'；'.join(detail_basis)}）" if detail_basis else ""
        answer_parts.append(
            f"**针对提问「{clean_q[:48]}」的解答**：围绕“{t_label}”来看{basis_str}，"
            f"它在整篇推演中的关键价值是把上游“{root_label}”的目标收敛为可检验的判断支点；"
            + (
                f"建议优先对照下游 {len(children)} 张子卡逐项核验前提条件。"
                if children
                else "若希望继续推进，可重点核查其成立的边界条件与最小验证动作（本回答仅作对话参考，未修改原卡片）。"
            )
        )
        full_reply = "\n".join(answer_parts)
        chunk_size = 20
        for idx, offset in enumerate(range(0, len(full_reply), chunk_size), start=1):
            if self.step_delay_ms > 0:
                await asyncio.sleep(min(0.02, self.step_delay_ms / 1000.0))
            simulated_tps = 138.0 + (idx * 3.5) % 18.0
            yield full_reply[offset : offset + chunk_size], simulated_tps


# ———————————————————— 双轨编排器与三层模型路由 ————————————————————


def build_deep_stream_client() -> ThinkingStreamClient | None:
    """构造可选的外部广域知识大模型 API 客户端（未配置或离线外网时返回 None，严格保证纯离线零报错）。"""
    from .agent_runtime import is_local_or_private_url, is_offline_mode

    base_url = (os.environ.get("PENSIEVE_DEEP_LLM_BASE_URL") or "").strip()
    model = (os.environ.get("PENSIEVE_DEEP_LLM_MODEL") or "").strip()
    if not base_url or not model:
        return None
    if is_offline_mode() and not is_local_or_private_url(base_url):
        # 断网离线模式下外部公网 API 不可达，直接平滑回退本地主模型，不抛错阻断思考。
        return None
    api_key = (os.environ.get("PENSIEVE_DEEP_LLM_API_KEY") or "").strip()
    return ThinkingStreamClient(
        base_url=base_url,
        model=model,
        api_key=api_key,
        timeout=60.0,
    )


@dataclass
class ThinkingEngineBundle:
    """封装门控、本地主生成流、可选外部广域大模型与旁路检索器的编排对象（支持单测注入覆盖）。"""

    gate_client: Any
    stream_client: Any
    rag_retriever_factory: Callable[[Any], SidecarHistoryRetriever] = SidecarHistoryRetriever
    deep_stream_client: Any = None


def resolve_divergence_client(
    engine: ThinkingEngineBundle,
    *,
    engine_tier: EngineTier = "local",
    mode: DivergeMode = "drill_down",
) -> tuple[Any, Literal["local", "deep_api"], bool]:
    """按用户显式档位选择发散执行客户端：未配置外部 API 或离线断网时自动无缝回退本地引擎（fallback=True）。"""
    from .agent_runtime import is_local_or_private_url, is_offline_mode

    wants_deep = engine_tier == "deep_api" or (engine_tier == "auto" and mode == "broad_explore")
    if wants_deep:
        deep_client = engine.deep_stream_client
        if deep_client is not None:
            deep_base = str(getattr(deep_client, "base_url", "") or "").strip()
            if not (is_offline_mode() and deep_base and not is_local_or_private_url(deep_base)):
                return deep_client, "deep_api", False
        return engine.stream_client, "local", True
    return engine.stream_client, "local", False


def describe_engine_runtime(engine: ThinkingEngineBundle) -> dict[str, Any]:
    """综合离线开关、主端点归属与决策网关配置，判定当前思考引擎运行态与推荐停笔防抖时长。"""
    from .agent_runtime import is_local_or_private_url, is_offline_mode

    mock_mode = os.environ.get("PENSIEVE_THINKING_MOCK") == "1" or isinstance(
        engine.stream_client, MockThinkingEngine
    )
    if mock_mode:
        return {
            "runtime_mode": "mock",
            "gate_mode": "mock",
            "primary_is_local": True,
            "recommended_debounce_ms": DEFAULT_LOCAL_DEBOUNCE_MS,
            "deep_api_active": engine.deep_stream_client is not None,
        }

    offline = is_offline_mode()
    primary_base = str(getattr(engine.stream_client, "base_url", "") or "").strip()
    primary_model = str(getattr(engine.stream_client, "model", "") or "").strip()
    primary_dialect = getattr(engine.stream_client, "dialect", None) or (
        classify_llm_dialect(primary_base, primary_model) if primary_base else "qwen4_sglang"
    )
    primary_is_local = (
        is_local_or_private_url(primary_base) and primary_dialect != "openai_cloud"
        if primary_base
        else True
    )

    gate_enabled = bool(getattr(engine.gate_client, "enabled", True))
    gate_short_circuit = bool(
        getattr(engine.gate_client, "_should_short_circuit", lambda: not gate_enabled)()
    )
    gate_mode: GateMode = (
        "sglang_decisions" if (gate_enabled and not gate_short_circuit) else "heuristic_only"
    )

    deep_client = getattr(engine, "deep_stream_client", None)
    deep_base = str(getattr(deep_client, "base_url", "") or "").strip() if deep_client is not None else ""
    deep_api_active = deep_client is not None and not (
        offline and deep_base and not is_local_or_private_url(deep_base)
    )

    if offline:
        runtime_mode: RuntimeMode = "local_sglang"
    elif primary_is_local:
        runtime_mode = "hybrid" if deep_api_active else "local_sglang"
    else:
        runtime_mode = "hybrid" if gate_enabled else "cloud_api"

    recommended_debounce_ms = (
        DEFAULT_LOCAL_DEBOUNCE_MS if (primary_is_local or offline) else DEFAULT_CLOUD_DEBOUNCE_MS
    )
    return {
        "runtime_mode": runtime_mode,
        "gate_mode": gate_mode,
        "primary_is_local": primary_is_local,
        "recommended_debounce_ms": recommended_debounce_ms,
        "deep_api_active": deep_api_active,
    }


def build_default_thinking_engine() -> ThinkingEngineBundle:
    deep_client = build_deep_stream_client()
    if os.environ.get("PENSIEVE_THINKING_MOCK") == "1":
        delay_ms = float(os.environ.get("PENSIEVE_THINKING_MOCK_DELAY_MS", "45"))
        mock = MockThinkingEngine(step_delay_ms=delay_ms)
        return ThinkingEngineBundle(
            gate_client=mock,
            stream_client=mock,
            deep_stream_client=deep_client,
        )
    from .agent_runtime import is_offline_mode

    stream_client = ThinkingStreamClient()
    gate_client = DecisionGateClient()
    if (
        not is_offline_mode()
        and (not stream_client.is_local_endpoint or stream_client.dialect == "openai_cloud")
        and not gate_client.explicitly_configured
    ):
        # 纯云端 API Key 或经本机代理网关（LiteLLM / One-API 等）转发云端模型，且未显式配置本地 :30001 网关：
        # 直接 0ms 短路启发式门控，避免每轮空连 127.0.0.1:30001
        gate_client.enabled = False
    return ThinkingEngineBundle(
        gate_client=gate_client,
        stream_client=stream_client,
        deep_stream_client=deep_client,
    )


def recall_desktop_pitfalls(
    db: Any,
    keywords: list[str],
    *,
    exclude_board_id: str | None = None,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """从主库历史思考画板最新检查点踩坑/根因卡与旁路收件箱召回高相关经验（严禁扫描个人日记或数据集）。"""
    from tools.pensieve_lite_store import has_specific_recall_match, is_noisy_diagnostic_card_text

    raw_kws = [k.strip() for k in keywords if isinstance(k, str) and len(k.strip()) >= 2]
    cleaned_kws = [(k, k.lower()) for k in raw_kws]
    if not cleaned_kws:
        return []
    cap = max(1, min(limit, 5))
    scored: list[tuple[int, dict[str, Any]]] = []
    seen_labels: set[str] = set()

    with db.read_snapshot():
        board_rows = db._conn.execute(
            """
            SELECT b.board_id, b.title, c.graph_json
            FROM thinking_boards b
            JOIN thought_checkpoints c ON c.ckpt_id = (
                SELECT c2.ckpt_id
                FROM thought_checkpoints c2
                WHERE c2.diary_id = b.board_id
                ORDER BY c2.created_at DESC, c2.rowid DESC
                LIMIT 1
            )
            WHERE b.archived_at IS NULL
            ORDER BY b.updated_at DESC
            LIMIT 60
            """
        ).fetchall()
        inbox_rows = db._conn.execute(
            """
            SELECT d.id AS doc_id, d.title, d.content, d.source_path,
                   COALESCE(m.kb_mode, 'context') AS kb_mode
            FROM inbox_documents d
            LEFT JOIN knowledge_document_meta m ON m.doc_id = d.id
            WHERE COALESCE(m.kb_mode, 'context') != 'off'
            ORDER BY d.created_at DESC, d.rowid DESC
            LIMIT 60
            """
        ).fetchall()

    for row in board_rows:
        bid = str(row["board_id"])
        if exclude_board_id and bid == exclude_board_id:
            continue
        btitle = str(row["title"] or "思考画板")
        try:
            graph = json.loads(row["graph_json"] or "{}")
        except ValueError:
            continue
        for node in (graph.get("nodes") or []) if isinstance(graph, dict) else []:
            if not isinstance(node, dict) or node.get("stage") == "candidate":
                continue
            ds = str(node.get("dev_status") or "")
            kind = str(node.get("kind") or "")
            if ds not in ("pitfall", "verified", "located") and kind not in ("con", "conclusion"):
                continue
            label = str(node.get("label") or "").strip()
            if not label or label.lower() in seen_labels or is_noisy_diagnostic_card_text(label):
                continue
            hay = f"{label} {node.get('tag') or ''} {node.get('note') or ''} {btitle}".lower()
            matched = [orig for orig, low in cleaned_kws if low in hay]
            if not has_specific_recall_match(matched):
                continue
            score = sum(3 if len(kw) >= 5 else 1 for kw in matched) + (2 if ds == "pitfall" else 1)
            seen_labels.add(label.lower())
            scored.append(
                (
                    score,
                    {
                        "source_kind": "card",
                        "board_id": bid,
                        "board_title": btitle,
                        "node_id": str(node.get("id") or ""),
                        "label": label,
                        "note": str(node.get("note") or ""),
                        "dev_status": "pitfall" if (ds == "pitfall" or kind == "con") else "verified",
                        "matched_keywords": [m.lower() for m in matched[:4]],
                    },
                )
            )

    for r in inbox_rows:
        rtitle = str(r["title"] or "资料收件箱").strip()
        if not rtitle or rtitle.lower() in seen_labels or is_noisy_diagnostic_card_text(rtitle):
            continue
        rcontent = str(r["content"] or "")
        src_path = str(r["source_path"] or "")
        hay = f"{rtitle} {src_path} {rcontent[:1500]}".lower()
        matched = [orig for orig, low in cleaned_kws if low in hay]
        if not has_specific_recall_match(matched):
            continue
        score = sum(3 if len(kw) >= 5 else 1 for kw in matched)
        pos = rcontent.lower().find(matched[0].lower())
        snippet = (
            rcontent[max(0, pos - 20) : pos + 120].replace("\n", " ").strip()
            if pos >= 0
            else rcontent[:120].replace("\n", " ").strip()
        )
        seen_labels.add(rtitle.lower())
        scored.append(
            (
                score,
                {
                    "source_kind": "inbox",
                    "doc_id": str(r["doc_id"]),
                    "board_title": "资料收件箱",
                    "label": rtitle,
                    "note": (f"{src_path} · " if src_path else "") + snippet,
                    "dev_status": "pitfall" if ("踩坑" in hay or "pitfall" in hay) else "verified",
                    "matched_keywords": [m.lower() for m in matched[:4]],
                },
            )
        )

    scored.sort(key=lambda item: item[0], reverse=True)
    return [item[1] for item in scored[:cap]]
