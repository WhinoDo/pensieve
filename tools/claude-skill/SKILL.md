---
name: pensieve
description: 与本机运行的 Pensieve 桌面端或 Web 服务交互：写入思考画板、投递资料收件箱、安全追加日记草稿，以及调用内置思考图谱 AI 生成语义卡片、局部发散与内容总结。
---

# Pensieve 本地思考图谱操作指南

当用户要求“记到 Pensieve”“沉淀到思考画板”“存进资料库”“拆成语义卡片”或“总结这个画板”时，按下列规则选用工具。

## 写入目标分流与左文右图增量同步规则

- **边输出边增量推卡**：不要等全部长文结束最后才一次性推卡。在首轮输出开篇分析的同时立即发起首次画板推卡（`pensieve_open_board` 或 `pensieve_push_cards`），后续每推进一个阶段携带同一 `board_id` 增量追加子卡片或更新 `dev_status`；已打开的右侧栏画板会自动流式或 1s 级无感同步最新卡片，无需重复调用 `pensieve_open_board` 刷新。

| 内容类型 | 选用工具 | 关键说明 |
| :--- | :--- | :--- |
| 调研笔记、方案草稿、任务推演、阶段复盘 | `pensieve_open_board`（带 `ops`）或 `pensieve_upsert_board` | 右侧栏交互推演优先用 `pensieve_open_board` 一步流式出卡；纯正文草稿用 `pensieve_upsert_board`（默认 `mode: "append"`）。 |
| 代码开发卡点排障、报错堆栈拆解、Git Diff 走查与踩坑复盘 | `pensieve_triage_diagnostic` + `pensieve_open_board`（或 `pensieve_push_cards`）+ `pensieve_read_board` | 报错堆栈、编译器输出或 `git diff` 优先传给 `pensieve_triage_diagnostic` 毫秒级零模型拆树并自动召回历史踩坑候选；在卡片上用 `dev_status`（`open`/`investigating`/`located`/`verified`/`pitfall`）标记生命周期，把 `path/to/file.py:120-145` 写入 `note`；回读时传 `view: "outline"` 或 `"open_blockers"`（自动保留祖先连通链）节省 Token。 |
| 论文 PDF、Office/表格或技术报告挂载学习图谱 | `pensieve_attach_reference` + `pensieve_open_board`（或 `pensieve_push_cards`） | 先传 `file_path`（默认 `kb_mode: "sidecar"`）沙箱提取并挂载 `source` **文献源节点**，再按金字塔分层（单父节点直接子卡控制在 2–4 张以内、文献源就近挂在对应分支下、少画冗余跨列虚线）推送 `issue` / `option` / `pro` / `con` / `fact` / `formula`（每张卡传入 2–6 字纯文本定位大标题 `tag`，具体陈述写入 `label`，支持任意卡片携带 `latex` 公式，不使用 Emoji 图标）/ `ghost_question` 学习卡片。 |
| 外部文章、文档摘录、参考材料（仅入库） | `pensieve_add_inbox` | 自动按内容哈希去重并返回可撤销的 `batch_id`；默认 `kb_mode: "sidecar"` 旁路隔离（需全局常驻检索时显式传 `"context"`）。 |
| 用户本人的当日经历或随笔 | `pensieve_append_diary` | 安全追加至日记草稿末尾；仅在用户明确要求整理候选时才设 `trigger_capture: true`。 |

> **禁止静默污染原则**：不要把外部调研结论伪装成用户个人事实写入日记；提交整理产出的也只是待用户本人审核的候选。

## AI 卡片生成与内容总结

1. **建立上下文**：先调用 `pensieve_get_context` 获取活跃思考画板 ID 与模型就绪状态。
2. **生成语义卡片**：调用 `pensieve_generate_cards`。若只需预览分析结果，不要传 `persist_board_id`；若要保存到用户画板，显式传入 `persist_board_id`。响应中的 `rag_hints` 是未经用户确认的旁路参考，向用户展示时应标注为“旁路参考”，勿当成正文证据。
3. **深化单个卡片**：先用 `pensieve_read_board` 确认目标 `node_id`，再调用 `pensieve_diverge_card`（支持 `drill_down` / `challenge` / `actionize` / `broad_explore` / `free_prompt`）。
4. **内容总结**：对已有画板总结优先传 `board_id` 给 `pensieve_summarize`，这样会自动复用确定性图谱合流并隔离未采纳候选与外部文献。

## 故障排查

- 若提示连接失败：确认 Pensieve 桌面端（或本地 Web 服务）正在运行。
- 若提示 `HTTP 401`：确认环境变量 `PENSIEVE_AGENT_TOKEN` 有效且未被吊销。
- 若提示 `HTTP 403`：当前令牌缺少所需权限（`read` / `write` / `ai` / `screen`），请在「数据 → Agent 接入」重新签发。

## 截图与画板矢量快照

- **截取桌面端当前主窗口**：调用 `pensieve_capture_screenshot`（`target: "window"`，默认 `format: "png"`，需令牌已勾选 `screen` 权限；系统不会自动弹出最小化窗口，也不会截取模型设置窗）。
- **获取指定画板矢量图或位图**：调用 `pensieve_capture_screenshot`（`target: "board"`, `board_id: "..."`，仅需 `read` 权限；支持 `format: "svg"` 离线直接返回自包含 SVG，或 `format: "png"` / `"jpeg"` 通过桌面端离屏光栅化返回位图）。
