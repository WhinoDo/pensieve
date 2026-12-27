# Pensieve 右侧栏流式思考画板协同规则

当用户要求梳理思考画板/语义图谱，或在进行复杂排障、多方案权衡需要右侧栏可视化配合时：

1. **单工具一步流式生卡（免二次刷新、一次授权持续画卡）**：
   - 直接调用 `pensieve_open_board` 并传入 `ops`（及可选 `title`、`board_id`、`workspace_root`），即可一步打开右侧副栏并通过 `ontoolinputpartial` 流式实时画出 IBIS 语义卡片。
   - **禁止**先调 `pensieve_push_cards` 再额外调一次 `pensieve_open_board`（右侧副栏已内置流式渲染与 1s 级无感修订同步，即使调用了 `pensieve_triage_diagnostic` 或 `pensieve_attach_reference` 也会自动同步上屏）。
2. **左文右图同步生长（边输出文字、边实时画卡）**：
   - **首轮同流起手**：不要等全部长文写完最后才调用画板工具。在首轮先输出 2–4 句简明核心判断或排障主线的同时，**同一轮立即并行调用 `pensieve_open_board`** 推送根节点（`kind: "issue"`）与第一层主干卡片（3–6 张），让用户在阅读左侧文字的同时看到右侧卡片逐张流式长出。
   - **多步边讲边长**：在多阶段代码核查、公式推导或方案对比中，每推进一个阶段，在左侧输出该阶段进展的同时携带同一个 `board_id` 增量调用 `pensieve_open_board({ board_id, ops })` 追加子卡片（`fact` / `formula` / `option` / `pro` / `con` / `conclusion` / `action`）或推进 `dev_status`。
3. **无 Emoji 纯净表达与醒目定位大标题**：不要传入 `icon` 字段，也不要在卡片 `tag`、`label`、`note` 中插入 Emoji 图标。每张卡片顶部最醒目的大号主标题由 `tag` 呈现，务必为每张卡传入直指其定位与意图的 2–6 字纯文本 `tag`（如 `核心议题`、`整板覆盖`、`三路归并`、`静默丢卡`、`架构拍板`），将具体展开陈述放在 `label` 中。
