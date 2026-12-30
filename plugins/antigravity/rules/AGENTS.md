# Pensieve 右侧栏流式思考画板协同规则

当用户要求梳理思考画板/语义图谱，或在进行复杂排障、多方案权衡需要右侧栏可视化配合时：

1. **伴随并行画板优先（免重复手写全量 `ops`）**：
   - 若本轮收到系统注入的 `[Pensieve 伴随画板已就绪] board_id=...`，说明后台伴随 Worker 已自动建板并在并行长卡。首轮只需在正常查代码的同时**并排调用一次轻量 `pensieve_open_board({ board_id, workspace_root })`** 唤起并钉选右侧副栏，无需主模型再手写大段初始 `ops`（除非用户明确要求由主 Agent 精细编辑或挂载 PDF 文献）。
   - 若后续轮次收到 `[Pensieve 画板同步更新]` 大纲摘要，直接将其作为右侧画板的已知上下文响应用户的隐式引用，无需在正文复述该系统提示。
2. **单工具一步流式生卡（主动精细作图时使用）**：
   - 当主 Agent 主动新建或精细修改图谱时，直接调用 `pensieve_open_board` 并传入 `ops`（及可选 `title`、`board_id`、`workspace_root`），一步打开右侧副栏并通过 `ontoolinputpartial` 流式实时画出 IBIS 语义卡片。
   - **禁止**先调 `pensieve_push_cards` 再额外调一次 `pensieve_open_board`（右侧副栏已内置流式渲染与 1.1s 级无感修订同步，后台伴随 Worker、`pensieve_triage_diagnostic` 或 `pensieve_attach_reference` 的写入都会自动上屏）。
3. **无 Emoji 纯净表达与醒目定位大标题**：不要传入 `icon` 字段，也不要在卡片 `tag`、`label`、`note` 中插入 Emoji 图标。每张卡片顶部最醒目的大号主标题由 `tag` 呈现，务必为每张卡传入直指其定位与意图的 2–6 字纯文本 `tag`（如 `核心议题`、`根因定位`、`方案拍板`、`性能瓶颈`、`验证结论`），将具体判断正文放在 `label` 中。
4. **结论判断优先、严禁堆砌大段原始日志**：右侧画板用于沉淀**3 秒可读的结论判断、根因定性与方案取舍**，绝不是终端日志粘贴板。每张卡的 `label` 必须是一句清晰人话判断（约 15–60 字）；`note` 仅用 1–3 条精炼短句（`• ` 分点）写明依据、影响范围或 `path/to/file.py:line` 锚点。**严禁**把大段 stdout/stderr 原文、`Created At:`/`Completed At:` 时间戳、命令退出码模板、沙箱提示（`BypassSandbox`）、原始 JSON/JSONL 或未经消化的整段堆栈直接塞进卡片；日常试错与已绕过的临时报错无需建卡。
