"""Pensieve 后端权威 MCP 工具清单、资源描述与版本哈希（供极薄安装端动态发现与热通知）。"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parent.parent

MCP_SERVER_VERSION = "0.3.0"
APP_RESOURCE_URI = "ui://pensieve/board.html"
APP_RESOURCE_MIME = "text/html;profile=mcp-app"

_UI_PANE_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_RESOURCE_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {"type": "aux_pane", "title": "Pensieve 思考画板", "hideFloatingComposer": True},
            {"type": "global", "title": "Pensieve"},
        ]
    },
}
_UI_APP_ONLY_META: dict[str, Any] = {
    "ui": {"visibility": ["app"]},
}

_ANNOTATIONS_READ_ONLY: dict[str, Any] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
_ANNOTATIONS_LOCAL_SAFE_WRITE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}
_ANNOTATIONS_LOCAL_IDEMPOTENT_WRITE: dict[str, Any] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

MCP_RESOURCES: list[dict[str, Any]] = [
    {
        "uri": APP_RESOURCE_URI,
        "name": "Pensieve 思考画板",
        "description": "IBIS 实时思考图谱交互画布（支持导入导出与对话上下文联动）",
        "mimeType": APP_RESOURCE_MIME,
        "_meta": {"ui": {"prefersBorder": False}},
    }
]

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "pensieve_open_board",
        "title": "Pensieve 思考画板",
        "description": "在右侧副栏打开或实时增量更新 Pensieve 思考画板。所有参数可选（空参打开最近活跃画板；传入 ops / title / body 可一步打开并在右侧栏流式实时生成语义卡片，无需再额外调用 pensieve_push_cards）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；指定要打开或增量更新的画板 ID（传入 ops 且不传 board_id 时新建画板）"},
                "title": {"type": "string", "description": "可选；新建或更新画板时的标题（最多 120 字）"},
                "body": {"type": "string", "description": "可选；画板正文说明"},
                "workspace_root": {"type": "string", "description": "可选；当前代码工作区根目录绝对路径，用于卡片源码锚点一键跳转打开文件"},
                "replace_graph": {"type": "boolean", "description": "可选；传入 ops 时是否清空原图谱后重建，默认 false"},
                "ops": {
                    "type": "array",
                    "description": "可选；图谱操作列表，支持流式渐进渲染，每项含 op(upsert_node|upsert_edge|remove_node)、id、kind(issue|conclusion|formula|fact|action|option|pro|con|source|ghost_question)、卡片顶部定位大标题 tag(2-6字纯文本，必填推荐，不含 Emoji)、可选排障状态 dev_status(open|investigating|located|verified|pitfall)、高可读性结论判断正文 label(15-60字清晰人话判断，严禁粘贴原始终端日志/时间戳/JSON)、parent_id、note(1-3条精炼依据与 file:line 锚点，严禁堆砌大段日志原文)、ai_review、latex、ref_doc_ids、quote 或 evidence",
                    "items": {"type": "object"},
                },
            },
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
        "_meta": _UI_PANE_META,
    },
    {
        "name": "pensieve_push_cards",
        "title": "推送思考图谱卡片",
        "description": "由当前 Agent 直接提交结构化 IBIS 语义卡片 ops（upsert_node / upsert_edge / remove_node）新建或增量刷新思考画板并在右侧栏实时呈现。无需本地 SGLang 服务。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；传则增量更新已有画板，不传则新建"},
                "title": {"type": "string", "description": "画板标题（最多 120 字）"},
                "body": {"type": "string", "description": "可选正文说明"},
                "replace_graph": {"type": "boolean", "description": "是否清空原图谱后重建，默认 false"},
                "ops": {
                    "type": "array",
                    "description": "图谱操作列表，每项含 op(upsert_node|upsert_edge|remove_node)、id、kind(issue|conclusion|formula|fact|action|option|pro|con|source|ghost_question)、卡片顶部定位大标题 tag(2-6字纯文本，必填推荐，不含 Emoji)、可选排障状态 dev_status(open|investigating|located|verified|pitfall)、高可读性结论判断正文 label(15-60字清晰人话判断，严禁粘贴原始终端日志/时间戳/JSON)、parent_id、note(1-3条精炼依据与 file:line 锚点，严禁堆砌大段日志原文)、ai_review、latex、ref_doc_ids、quote 或 evidence",
                    "items": {"type": "object"},
                },
            },
            "required": ["ops"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_triage_diagnostic",
        "title": "零模型拆解报错堆栈与 Diff 因果树",
        "description": "毫秒级（零 LLM / 零 SGLang 依赖）将 Python Traceback、JS/TS 堆栈、编译器报错（tsc/rustc/Go/pytest）或 git diff 拆解为带精确 file:line 源码锚点的金字塔排障卡片树，并自动从历史画板与旁路收件箱召回相似踩坑候选（虚线 candidate，零日记污染）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_text": {"type": "string", "description": "必填；原始报错堆栈、终端测试失败日志、编译器输出或 git diff 补丁文本"},
                "board_id": {"type": "string", "description": "可选；增量挂载到已有思考画板，不传则新建排障画板"},
                "title": {"type": "string", "description": "可选；新建画板时的自定义标题（最多 120 字）"},
                "parent_node_id": {"type": "string", "description": "可选；将生成的排障子树挂载到指定父卡片下方"},
                "recall_pitfalls": {"type": "boolean", "description": "是否自动从历史踩坑卡与旁路收件箱召回相似经验为待确认候选，默认 true"},
                "persist": {"type": "boolean", "description": "是否持久化保存到画板，默认 true"},
            },
            "required": ["raw_text"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_attach_reference",
        "title": "挂载论文或参考文献源节点",
        "description": "将本地 PDF/DOCX/XLSX/CSV/TSV/MD/TXT 文件（传 file_path）、已有收件箱 doc_id 或文本内容挂载到思考画板，沙箱提取原文并生成精确字符偏移分块与 source 文献源节点（支持侧边原文阅读器定位、划词深挖与卡片开卷追问）。不传 board_id 时自动新建思考画板。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；目标思考画板 ID，不传则自动新建思考画板"},
                "board_title": {"type": "string", "description": "可选；自动新建思考画板时的标题（最多 120 字）"},
                "file_path": {"type": "string", "description": "可选；本机文献文件路径（支持 .pdf/.docx/.xlsx/.csv/.tsv/.md/.txt/.tex，上限 20MiB），由本地桥接器读取后上传"},
                "doc_id": {"type": "string", "description": "可选；直接绑定资料收件箱中已有的文档 ID"},
                "title": {"type": "string", "description": "可选；文献显示标题（最多 300 字）"},
                "content": {"type": "string", "description": "可选；直接传入文献纯文本或 Markdown 正文"},
                "filename": {"type": "string", "description": "可选；配合 content_base64 使用的文件名（如 paper.pdf）"},
                "content_base64": {"type": "string", "description": "可选；二进制文献 Base64 编码内容"},
                "kb_mode": {
                    "type": "string",
                    "enum": ["sidecar", "context", "off"],
                    "description": "收件箱知识库模式，默认 sidecar（旁路隔离，避免外部文献污染个人数据集与全局常驻上下文）",
                },
                "source_path": {"type": "string", "description": "可选；来源标记或论文链接说明"},
                "node_id": {"type": "string", "description": "可选；create_source_node=true 时指定新 source 节点 ID，false 时指定要绑定文献的已有节点 ID"},
                "parent_node_id": {"type": "string", "description": "可选；将新生成的 source 文献源节点挂载到该父节点下方"},
                "create_source_node": {"type": "boolean", "description": "是否在图谱中生成独立 source 文献源节点，默认 true"},
                "anchor_quote": {"type": "string", "description": "可选；高亮锚定的原文精确摘录片段"},
                "anchor_start": {"type": "integer", "minimum": 0, "description": "可选；摘录起始字符偏移"},
                "anchor_end": {"type": "integer", "minimum": 1, "description": "可选；摘录结束字符偏移"},
            },
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_get_context",
        "description": "获取 Pensieve 当前运行状态、模型能力、今日日记摘要、近期思考画板列表与资料收件箱最近文档。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
    },
    {
        "name": "pensieve_read_board",
        "description": "读取指定思考画板的正文、最新检查点思考图谱（语义卡片与连线）以及挂载参考文献。支持 view='outline' 或 'open_blockers' 节省上下文 Token。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "思考画板 ID（如 board-xxxxxxxxxxxx）"},
                "view": {
                    "type": "string",
                    "enum": ["full", "outline", "open_blockers"],
                    "description": "可选视图粒度：full（默认完整图谱）、outline（紧凑层级 Markdown 大纲）、open_blockers（仅提取未闭环卡点/踩坑点及其祖先因果链）",
                },
            },
            "required": ["board_id"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
    },
    {
        "name": "pensieve_search_knowledge",
        "description": "按关键词秒级检索 Pensieve 全工作区语义卡片（含公式、源码锚点与踩坑备注）、思考画板、资料收件箱文献与历史记录（离线副库模式下自动检索本地插件库）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索关键词（如错误码、文件名、公式符号或概念名）"},
                "scope": {
                    "type": "string",
                    "enum": ["all", "cards", "boards", "diaries", "inbox", "items"],
                    "description": "可选检索范围，默认 all",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 50,
                    "description": "最大返回条数，默认 20",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
    },
    {
        "name": "pensieve_upsert_board",
        "description": "新建思考画板，或向已有思考画板追加/替换正文。最适合沉淀调研笔记、方案草稿与结构化思考内容。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "可选；传则更新已有画板，不传则新建"},
                "title": {"type": "string", "description": "画板标题（最多 120 字）"},
                "body": {"type": "string", "description": "画板正文内容（最多 50000 字）"},
                "mode": {
                    "type": "string",
                    "enum": ["append", "replace"],
                    "description": "更新已有画板时的写入模式，默认 append（末尾追加）",
                },
                "mood": {"type": "string", "description": "可选心情标签"},
                "energy": {"type": "string", "description": "可选精力标签"},
            },
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_add_inbox",
        "description": "将外部资料或参考文本一步去重入库到 Pensieve 资料收件箱，并设置知识库模式（context/sidecar/off）。返回支持撤销的 batch_id。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "资料标题（最多 300 字）"},
                "content": {"type": "string", "description": "资料正文（最多 200000 字）"},
                "kb_mode": {
                    "type": "string",
                    "enum": ["sidecar", "context", "off"],
                    "description": "知识库模式：sidecar（默认，旁路参考隔离，避免污染常驻检索上下文与个人数据集）、context（常驻检索上下文）、off（仅归档）",
                },
                "source_path": {"type": "string", "description": "可选原始文件路径或来源标记"},
            },
            "required": ["title", "content"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_append_diary",
        "description": "向今日或指定日期的日记草稿末尾安全追加内容（保留已有采纳片段偏移）。可选触发提交整理，产出待本人确认的候选（不会直接污染个人数据集）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "要追加的段落文本（最多 20000 字）"},
                "diary_date": {"type": "string", "description": "可选 YYYY-MM-DD 日期，默认今日"},
                "trigger_capture": {
                    "type": "boolean",
                    "description": "是否同时冻结修订并排队整理候选，默认 false",
                },
                "idempotency_key": {"type": "string", "description": "可选幂等键（trigger_capture=true 时使用）"},
            },
            "required": ["content"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_generate_cards",
        "description": "调用 Pensieve 思考图谱管线将文本或思考画板拆解为结构化 IBIS 语义卡片与连线（带原文证据切片与旁路参考提示）。传 persist_board_id 可同时保存为画板检查点。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "待拆解分析的文本"},
                "board_id": {"type": "string", "description": "可选；从指定画板读取正文与已有图谱"},
                "persist_board_id": {"type": "string", "description": "可选；将生成的卡片图谱作为新检查点落库到此画板（需要 write 权限）"},
                "topology_override": {
                    "type": "string",
                    "enum": [
                        "concept_hierarchy",
                        "causal_derivation",
                        "tradeoff_decision",
                        "action_breakdown",
                        "free_reflection",
                    ],
                    "description": "可选图谱拓扑覆盖（concept_hierarchy、causal_derivation、tradeoff_decision、action_breakdown、free_reflection）",
                },
                "mood": {"type": "string"},
                "energy": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_diverge_card",
        "description": "围绕思考图谱中的指定语义卡片进行定向发散推演，产出子卡片与连线。可选 persist=true 保存为新检查点。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string", "description": "思考画板 ID（与 current_graph 二选一）"},
                "target_node_id": {"type": "string", "description": "目标语义卡片 ID"},
                "prompt": {"type": "string", "description": "追问或发散方向说明"},
                "body": {"type": "string", "description": "可选正文上下文"},
                "current_graph": {"type": "object", "description": "可选内联图谱（未传 board_id 时必填）"},
                "mode": {
                    "type": "string",
                    "enum": ["free_prompt", "drill_down", "challenge", "actionize", "broad_explore"],
                    "description": "发散模式，默认 drill_down",
                },
                "engine_tier": {
                    "type": "string",
                    "enum": ["local", "deep_api", "auto"],
                    "description": "推理档位，默认 local",
                },
                "persist": {"type": "boolean", "description": "是否落库为画板检查点（需要 write 权限），默认 false"},
                "extra_doc_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选额外挂载的收件箱文档 ID",
                },
            },
            "required": ["target_node_id"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_summarize",
        "description": "对思考画板（先执行确定性图谱合流并隔离未确认候选与外部文献）或自由文本执行结构化 AI 总结，产出执行摘要、核心要点与行动项。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "要总结的自由文本"},
                "board_id": {"type": "string", "description": "要合流并总结的思考画板 ID"},
                "style": {
                    "type": "string",
                    "enum": ["concise", "detailed", "action_oriented"],
                    "description": "总结粒度，默认 concise",
                },
                "include_reference_footnotes": {
                    "type": "boolean",
                    "description": "画板合流时是否保留文献脚注，默认 true",
                },
                "save_to_board_title": {
                    "type": "string",
                    "description": "可选；传标题则把总结结果另存为一张新思考画板（需要 write 权限）",
                },
            },
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    {
        "name": "pensieve_capture_screenshot",
        "title": "Pensieve 截图与画板矢量快照",
        "description": "获取 Pensieve 桌面端主窗口实时截图（target='window'，需 screen 权限，返回 png/jpeg 图像块），或将指定思考画板渲染为矢量图（target='board', format='svg'，需 read 权限且离线可用）或高清位图（target='board', format='png'|'jpeg'）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {
                    "type": "string",
                    "enum": ["window", "board"],
                    "description": "抓取目标：window（当前桌面主窗口，默认）或 board（指定思考画板离屏渲染）",
                },
                "board_id": {
                    "type": "string",
                    "description": "target='board' 时必填的思考画板 ID",
                },
                "format": {
                    "type": "string",
                    "enum": ["png", "jpeg", "svg"],
                    "description": "输出格式：png（默认）、jpeg 或 svg（仅 target='board' 支持矢量图）",
                },
                "quality": {
                    "type": "integer",
                    "minimum": 50,
                    "maximum": 95,
                    "description": "JPEG 压缩质量（50–95，默认 85）",
                },
                "max_width": {
                    "type": "integer",
                    "minimum": 400,
                    "maximum": 2560,
                    "description": "位图最大宽度（像素，默认 1600）",
                },
                "scale": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 2,
                    "description": "画板位图光栅化倍率（1 或 2，默认 2）",
                },
                "theme": {
                    "type": "string",
                    "enum": ["light", "dark"],
                    "description": "target='board' 渲染主题，默认 light",
                },
                "layout_mode": {
                    "type": "string",
                    "enum": ["vertical", "horizontal"],
                    "description": "target='board' 图谱布局方向，默认 vertical",
                },
                "include_candidates": {
                    "type": "boolean",
                    "description": "target='board' 时是否包含未采纳候选与盲点卡片，默认 false",
                },
            },
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
    },
    # —— App-Only 工具（仅右侧栏 UI 调用，对大模型隐藏） ——————————
    {
        "name": "pensieve_app_list_boards",
        "description": "App-only: 列出当前思考画板与运行模式。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_read_board",
        "description": "App-only: 读取指定思考画板详情与图谱。",
        "inputSchema": {
            "type": "object",
            "properties": {"board_id": {"type": "string"}},
            "required": ["board_id"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_save_graph",
        "description": "App-only: 即时保存画板图谱与坐标锁定。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "graph": {"type": "object"},
                "layout_only": {"type": "boolean"},
            },
            "required": ["graph"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_IDEMPOTENT_WRITE,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_save_to_inbox",
        "description": "App-only: 将选中的踩坑复盘或新知识分支以 sidecar 模式沉淀至资料收件箱（不污染个人日记）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "content": {"type": "string"},
                "kb_mode": {"type": "string", "enum": ["sidecar", "context", "off"]},
                "source_path": {"type": "string"},
            },
            "required": ["title", "content"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_triage_diagnostic",
        "description": "App-only: 零模型即时拆解粘贴的报错堆栈或 git diff 并召回历史踩坑候选。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_text": {"type": "string"},
                "board_id": {"type": "string"},
                "title": {"type": "string"},
                "parent_node_id": {"type": "string"},
                "recall_pitfalls": {"type": "boolean"},
            },
            "required": ["raw_text"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_import_board",
        "description": "App-only: 导入外部文件生成思考画板。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "filename": {"type": "string"},
                "format": {"type": "string"},
                "content_text": {"type": "string"},
                "content_base64": {"type": "string"},
            },
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_SAFE_WRITE,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_export_board",
        "description": "App-only: 将思考画板导出为指定格式。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string"},
                "format": {"type": "string"},
                "include_candidates": {"type": "boolean"},
                "svg_theme": {"type": "string"},
            },
            "required": ["board_id", "format"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_search_knowledge",
        "description": "App-only: 跨工作区全部思考画板、历史踩坑卡片与资料收件箱执行秒级检索。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "scope": {"type": "string", "enum": ["all", "cards", "boards", "inbox"]},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_read_reference",
        "description": "App-only: 读取已挂载参考文献或收件箱资料的章节目录与精确字符偏移分块，供插件侧栏精读与摘录生卡。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doc_id": {"type": "string"},
            },
            "required": ["doc_id"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_get_parallel_status",
        "description": "App-only: 读取对话伴随并行生长卡片模式配置（smart / always / off）。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": _ANNOTATIONS_READ_ONLY,
        "_meta": _UI_APP_ONLY_META,
    },
    {
        "name": "pensieve_app_set_parallel_mode",
        "description": "App-only: 切换对话伴随并行生长卡片模式（smart / always / off）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["smart", "always", "off"]},
            },
            "required": ["mode"],
            "additionalProperties": False,
        },
        "annotations": _ANNOTATIONS_LOCAL_IDEMPOTENT_WRITE,
        "_meta": _UI_APP_ONLY_META,
    },
]


def locate_mcp_app_html() -> Path | None:
    """按优先级查找后端可分发的单文件 MCP App HTML。"""
    override = os.environ.get("PENSIEVE_APP_HTML", "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return path
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "agent_bridge" / "mcp-app" / "pensieve-app.html")
            candidates.append(Path(meipass) / "agent_bridge" / "pensieve-app.html")
    candidates.extend([
        ROOT / "tools" / "mcp-app" / "pensieve-app.html",
        ROOT / "plugins" / "antigravity" / "bin" / "pensieve-app.html",
    ])
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


_APP_HTML_CACHE: tuple[str, int, int, str, str] | None = None
_DEFAULT_MANIFEST_CACHE: tuple[str, str | None, str] | None = None


def read_mcp_app_html() -> tuple[str, str] | None:
    global _APP_HTML_CACHE
    path = locate_mcp_app_html()
    if path is None:
        return None
    try:
        st = path.stat()
        cache_key_path = str(path)
        if (
            _APP_HTML_CACHE is not None
            and _APP_HTML_CACHE[0] == cache_key_path
            and _APP_HTML_CACHE[1] == st.st_mtime_ns
            and _APP_HTML_CACHE[2] == st.st_size
        ):
            return _APP_HTML_CACHE[3], _APP_HTML_CACHE[4]
        raw = path.read_bytes()
    except OSError:
        return None
    html_text = raw.decode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()
    _APP_HTML_CACHE = (cache_key_path, st.st_mtime_ns, st.st_size, html_text, digest)
    return html_text, digest


def _read_mcp_app_html_sha256() -> str | None:
    path = locate_mcp_app_html()
    if path is None:
        return None
    if _APP_HTML_CACHE is not None:
        try:
            st = path.stat()
            if (
                _APP_HTML_CACHE[0] == str(path)
                and _APP_HTML_CACHE[1] == st.st_mtime_ns
                and _APP_HTML_CACHE[2] == st.st_size
            ):
                return _APP_HTML_CACHE[4]
        except OSError:
            return None
    loaded = read_mcp_app_html()
    return loaded[1] if loaded is not None else None


def compute_manifest_version(
    tools: list[dict[str, Any]],
    resources: list[dict[str, Any]],
    app_html_sha256: str | None,
) -> str:
    payload = {
        "server_version": MCP_SERVER_VERSION,
        "tools": tools,
        "resources": resources,
        "app_html_sha256": app_html_sha256 or "",
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def build_mcp_manifest(
    *,
    tools: list[dict[str, Any]] | None = None,
    resources: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    global _DEFAULT_MANIFEST_CACHE
    is_default = tools is None and resources is None
    active_tools = list(MCP_TOOLS if tools is None else tools)
    active_resources = list(MCP_RESOURCES if resources is None else resources)
    app_sha = _read_mcp_app_html_sha256()
    if (
        is_default
        and _DEFAULT_MANIFEST_CACHE is not None
        and _DEFAULT_MANIFEST_CACHE[0] == MCP_SERVER_VERSION
        and _DEFAULT_MANIFEST_CACHE[1] == app_sha
    ):
        version = _DEFAULT_MANIFEST_CACHE[2]
    else:
        version = compute_manifest_version(active_tools, active_resources, app_sha)
        if is_default:
            _DEFAULT_MANIFEST_CACHE = (MCP_SERVER_VERSION, app_sha, version)
    return {
        "ok": True,
        "manifest_version": version,
        "server_version": MCP_SERVER_VERSION,
        "tools": active_tools,
        "resources": active_resources,
        "app_html_available": app_sha is not None,
    }


def get_mcp_manifest_version() -> str:
    return str(build_mcp_manifest()["manifest_version"])
