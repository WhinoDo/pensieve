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

1. **打开/刷新右侧栏画板**：`pensieve_open_board`（空参打开最近活跃画板，传入 `board_id` 打开或刷新指定画板；完成 `pensieve_push_cards` / `pensieve_attach_reference` 后调用一次即可在右侧副栏呈现最新图谱）。
2. **无需本地 SGLang 直接推演建图（首选）**：`pensieve_push_cards`。将你分析出的结构化节点与边以 `ops` 数组提交：
   - 根节点用 `kind: "issue"`（`parent_id: null`）；
   - 论文 PDF / 本地文档精读先调用 `pensieve_attach_reference`（传 `file_path`，默认 `kb_mode: "sidecar"`）自动提取分块并生成 `source` **文献源节点**，再在 `fact` / `formula` 卡片上传入 `ref_doc_ids: [doc_id]` 与逐字 `quote` 以联动侧边原文阅读器高亮；
   - 客观事实/证据/源码位置用 `kind: "fact"`，把 `文件:行号`（支持多处 `path/to/file.py:120-145`）写进 `note` 字段以便右侧栏一键打开或复制源码锚点（推卡或打开画板时建议同时传入当前仓库绝对路径 `workspace_root`，使画板跨会话精准绑定对应项目源码）；
   - **代码开发卡点与踩坑追踪**：当遇到报错堆栈（Python Traceback / JS 栈 / tsc / rustc / pytest）或审查 `git diff` 补丁时，可优先调用零模型确定性工具 `pensieve_triage_diagnostic`（毫秒级拆出金字塔排障子树、提取 `file:line` 源码锚点并自动召回历史踩坑虚线候选，无需本地 SGLang）；也可在 `pensieve_push_cards` 中为节点附上 `dev_status`（`"open"` 待排查、`"investigating"` 排查中、`"located"` 已定位、`"verified"` 已验证、`"pitfall"` 踩坑点），右侧副栏「≡ 大纲 ⇄ ⬡ 图谱」双视图可按 `🔴 卡点` / `🕳️ 踩坑` 一键分诊、点击相对路径 `file:line` 直接打开源码行，并以 `sidecar` 旁路模式沉淀至资料收件箱；
   - 核心数学定义与目标函数用 `kind: "formula"`（传纯 `latex` 字段，不含外层 `$`）；
   - 竞争备选方案用 `kind: "option"`，利弊分别用 `pro` / `con`；
   - 最终判断用 `kind: "conclusion"`（可附 `ai_review` 点明隐含前提与风险）；
   - 具体执行步骤用 `kind: "action"`，启发用户自测的追问盲点用 `kind: "ghost_question"`；
   - 每张卡片可结合具体领域传入贴合主题的动态短标签 `tag`（2–6 字，如 `故障现象` / `根因假设` / `核心定义` / `显存预算`）与单个视觉图标 `icon`（如 `🩺` / `🔬` / `🧱` / `∑`），缺省自动回退至 `kind` 默认徽标；
   - **金字塔清爽走线准则**：单个父节点下的直接子卡片控制在 **2–4 张**以内（超过 4 张时按逻辑子模块多拆一层，例如将多张 `formula` 归入对应架构模块下，避免单层一字平铺过宽）；专属某条分支的 `source` 文献源节点直接挂在该分支下，配合 `ref_doc_ids` 即可溯源，无需额外画同层跨列冗余 `reference_link` 虚线。
3. **省流回读与全库检索**：在长排障会话中调用 `pensieve_read_board` 可传 `view: "outline"`（紧凑树状大纲）或 `view: "open_blockers"`（仅提取未闭环卡点及祖先链，节省 70%+ 上下文 Token）；调用 `pensieve_search_knowledge` 可按错误码、文件名或公式秒级跨画板与收件箱检索历史踩坑记录。
4. **离线副库自动回流桌面端主库**：未启动桌面端时卡片、文献与收件箱沉淀均暂存于离线副库，可在桌面端「数据 → Agent 接入 → 立即同步插件副库」一键合入或随下次启动自动合入；若桌面端已启动并配置 `PENSIEVE_AGENT_TOKEN`，也可调用 `pensieve_generate_cards`、`pensieve_diverge_card`、`pensieve_add_inbox`、`pensieve_append_diary` 与 `pensieve_capture_screenshot`（`target: "window"` 截取当前主窗口需 `screen` 权限；`target: "board"` + `format: "svg"` 仅需 `read` 权限，离线轻量模式下同样支持导出画板矢量图）。
