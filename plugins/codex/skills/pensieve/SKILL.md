---
name: pensieve
description: 在右侧副栏打开并流式实时生成 Pensieve IBIS 思考画板，支持对话开始后台并行生长卡片、左文右图同步出卡、复杂排查因果链与架构权衡可视化，并支持导入导出 .md/.xmind/.canvas/.opml/.mmd。
---

# Pensieve 思考画板联动指南

## 何时主动调用

- 当系统 Hook 自动注入 `[Pensieve 伴随画板已就绪] board_id=...` 时，首轮并排调一次空写 `pensieve_open_board({ board_id, workspace_root })` 唤起右侧副栏即可，后台伴随 Worker 会并行生长卡片；
- 用户要求把问题排查因果链、多方案对比、需求拆解或会议纪要沉淀成「思考画板 / 思维导图 / 语义图谱」时；
- 复杂任务需要边在左侧输出推演结论、边在右侧栏同步长出结构化卡片（`issue` → `option` → `pro` / `con` → `conclusion` → `action`）供用户审视时；
- 用户要求导出 `.md` / `.xmind` / `.canvas` / `.opml` / `.mmd` 或打开已有思考画板时。

## 左文右图同步流式范式（核心体验准则）

1. **伴随并行与首轮同流起手**：若已有伴随画板 `board_id`，直接轻量唤起并让后台 Worker 持续增量演进；若由主 Agent 主动起手建板，不要攒到整篇长文写完最后才画图，首轮输出简明核心判断的同时**同一轮立即并行调用 `pensieve_open_board({ title, ops, workspace_root })`** 推送根节点与主干卡片（3–6 张）；右侧副栏会借由 `ontoolinputpartial` 在模型输出参数的同时将卡片逐张实时画出来。
2. **多步边讲边长**：在多步排查或深层拆解中，每推进一个阶段，在左侧输出该阶段进展的同时携带 `board_id` 增量调用 `pensieve_open_board({ board_id, ops })` 追加子卡片或更新 `dev_status`，实现左侧讲到哪、右侧卡片长到哪。
3. **单工具免重复弹窗**：全程优先复用 `pensieve_open_board` 一步完成「打开 + 流式推卡 + 刷新」，禁止先调 `pensieve_push_cards` 再重复调 `pensieve_open_board`（右侧副栏已内置 1.1s 级无感心跳，调用 `pensieve_triage_diagnostic`、`pensieve_attach_reference` 或后台伴随 Worker 落库后都会自动上屏，无需二次刷新）。

## 核心工具路由

1. **一步打开并流式生卡（首选，无需本地 SGLang）**：`pensieve_open_board`（空参打开最近活跃画板；传入 `ops` / `title` / `board_id` 直接流式新建或增量更新卡片；`pensieve_push_cards` 保留兼容 CLI 与纯后台写入）：
   - 根节点用 `kind: "issue"`（`parent_id: null`）；
   - 论文 PDF / 本地文档精读先调用 `pensieve_attach_reference`（传 `file_path`，默认 `kb_mode: "sidecar"`）自动提取分块并生成 `source` **文献源节点**，再在 `fact` / `formula` 卡片上传入 `ref_doc_ids: [doc_id]` 与逐字 `quote` 以联动侧边原文阅读器高亮；
   - 客观事实/证据/源码位置用 `kind: "fact"`，把 `文件:行号`（支持多处 `path/to/file.py:120-145`）写进 `note` 字段以便右侧栏一键打开或复制源码锚点（推卡或打开画板时建议同时传入当前仓库绝对路径 `workspace_root`，使画板跨会话精准绑定对应项目源码）；
   - **代码开发卡点与踩坑追踪**：仅在需要拆解复杂多帧业务堆栈（Python Traceback / JS 栈 / tsc / rustc / pytest）或审查 `git diff` 风险补丁时调用 `pensieve_triage_diagnostic`；切勿把零散终端日志、无输出退出或沙箱提示原文直接喂给分诊工具。日常报错优先由 Agent 消化根因后，直接用 `pensieve_open_board` 写入 1 张高可读性的根因/结论卡并附上 `dev_status`（`"open"` 待排查、`"investigating"` 排查中、`"located"` 已定位、`"verified"` 已验证、`"pitfall"` 踩坑点）与 `file:line` 锚点；
   - **高可读性结论判断规范（拒绝日志粘贴）**：每张卡的 `label` 必须是经过消化的清晰判断（15–60 字，结论先行、主谓明确），`note` 仅放 1–3 条 `• ` 短句支撑依据或源码位置；严禁把大段终端回显、时间戳、沙箱提示原文或原始 JSON 贴进卡片；
   - 核心数学定义与目标函数用 `kind: "formula"`（传纯 `latex` 字段，不含外层 `$`）；
   - 竞争备选方案用 `kind: "option"`，利弊分别用 `pro` / `con`；
   - 最终判断用 `kind: "conclusion"`（可附 `ai_review` 点明隐含前提与风险）；
   - 具体执行步骤用 `kind: "action"`，启发用户自测的追问盲点用 `kind: "ghost_question"`；
   - 每张卡片务必传入贴合主题的纯文本定位大标题 `tag`（2–6 字，如 `核心议题` / `根因定位` / `方案拍板` / `风险护栏` / `验证结论`，在卡片顶部以最大号醒目字重展示，让人一眼看出该卡的定位与意图），将清晰结论判断写入 `label`；不要传入 `icon` 字段，也不要在卡片文本中使用 Emoji 图标；
   - **金字塔清爽走线准则**：单个父节点下的直接子卡片控制在 **2–4 张**以内（超过 4 张时按逻辑子模块多拆一层，例如将多张 `formula` 归入对应架构模块下，避免单层一字平铺过宽）；专属某条分支的 `source` 文献源节点直接挂在该分支下，配合 `ref_doc_ids` 即可溯源，无需额外画同层跨列冗余 `reference_link` 虚线。
2. **省流回读与全库检索**：在长排障会话中调用 `pensieve_read_board` 可传 `view: "outline"`（紧凑树状大纲）或 `view: "open_blockers"`（仅提取未闭环卡点及祖先链，节省 70%+ 上下文 Token）；调用 `pensieve_search_knowledge` 可按错误码、文件名或公式秒级跨画板与收件箱检索历史踩坑记录。
3. **离线副库自动回流桌面端主库**：未启动桌面端时卡片、文献与收件箱沉淀均暂存于离线副库，可在桌面端「数据 → Agent 接入 → 立即同步插件副库」一键合入或随下次启动自动合入；若桌面端已启动并配置 `PENSIEVE_AGENT_TOKEN`，也可调用 `pensieve_generate_cards`、`pensieve_diverge_card`、`pensieve_add_inbox`、`pensieve_append_diary` 与 `pensieve_capture_screenshot`（`target: "window"` 截取当前主窗口需 `screen` 权限；`target: "board"` + `format: "svg"` 仅需 `read` 权限，离线轻量模式下同样支持导出画板矢量图）。
