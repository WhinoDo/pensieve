---
name: pensieve
description: 在右侧副栏打开 Pensieve IBIS 思考画板，把复杂排查因果链、架构权衡与行动计划可视化推送为语义卡片，并支持导入导出 .md/.xmind/.canvas/.opml/.mmd。
---

# Pensieve 思考画板联动指南

## 何时主动调用

- 用户要求把问题排查因果链、多方案对比、需求拆解或会议纪要沉淀成「思考画板 / 思维导图 / 语义图谱」时；
- 复杂任务需要让用户先在右侧栏审视结构化方案（`issue` → `option` → `pro` / `con` → `conclusion` → `action`），再拍板改代码时；
- 用户要求导出 `.md` / `.xmind` / `.canvas` / `.opml` / `.mmd` 或打开已有思考画板时。

## 核心工具路由

1. **打开右侧栏画板**：`pensieve_open_board`（空参打开最近活跃画板，传入 `board_id` 切换指定画板）。
2. **无需本地 SGLang 直接推演建图（首选）**：`pensieve_push_cards`。将你分析出的结构化节点与边以 `ops` 数组提交：
   - 根节点用 `kind: "issue"`（`parent_id: null`）；
   - 论文 PDF / 本地文档精读先调用 `pensieve_attach_reference`（传 `file_path`，默认 `kb_mode: "sidecar"`）自动提取分块并生成 `source` **文献源节点**，再在 `fact` / `formula` 卡片上传入 `ref_doc_ids: [doc_id]` 与逐字 `quote` 以联动侧边原文阅读器高亮；
   - 客观事实/证据/源码位置用 `kind: "fact"`，把 `文件:行号` 写进 `note` 字段以便右侧栏一键打开源码；
   - 核心数学定义与目标函数用 `kind: "formula"`（传纯 `latex` 字段，不含外层 `$`）；
   - 竞争备选方案用 `kind: "option"`，利弊分别用 `pro` / `con`；
   - 最终判断用 `kind: "conclusion"`（可附 `ai_review` 点明隐含前提与风险）；
   - 具体执行步骤用 `kind: "action"`，启发用户自测的追问盲点用 `kind: "ghost_question"`；
   - **金字塔清爽走线准则**：单个父节点下的直接子卡片控制在 **2–4 张**以内（超过 4 张时按逻辑子模块多拆一层，例如将多张 `formula` 归入对应架构模块下，避免单层一字平铺过宽）；专属某条分支的 `source` 文献源节点直接挂在该分支下，配合 `ref_doc_ids` 即可溯源，无需额外画同层跨列冗余 `reference_link` 虚线。
3. **离线副库自动回流桌面端主库**：未启动桌面端时卡片与文献暂存于离线副库，下次启动 Pensieve 桌面端会自动静默合入主库；若桌面端已启动并配置 `PENSIEVE_AGENT_TOKEN`，也可调用 `pensieve_generate_cards`、`pensieve_diverge_card`、`pensieve_add_inbox`、`pensieve_append_diary` 与 `pensieve_capture_screenshot`（`target: "window"` 截取当前主窗口需 `screen` 权限；`target: "board"` + `format: "svg"` 仅需 `read` 权限，离线轻量模式下同样支持导出画板矢量图）。
