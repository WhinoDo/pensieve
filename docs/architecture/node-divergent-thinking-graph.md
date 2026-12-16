# Pensieve 自由节点发散与文献源深挖 Spec（v2）

- **日期**：2026-12-15
- **状态**：Approved（融合升级写作主界面 / 本地文件+粘贴+收件箱文献 / 外部大模型 API 用户显式点选触发）
- **关联文档**：[实时辅助思考图谱 Spec](realtime-thinking-graph.md)、[桌面与客户端指南](../clients.md)

---

## 1. 背景与目标

v1 实时思考图谱将「左侧单一线性正文」作为唯一事实源，适合线性书写自动结构化；但在复杂课题探索中，用户往往希望：
1. **起步无约束**：通过自由输入框输入初始想法（或直接拖入文献），快速生成首批种子节点；
2. **任意节点向外发散**：选中画布任意节点，在局部聚焦输入舱补充子笔记或触发定向发散（深挖细化 / 找反例边界 / 拆行动步骤 / 广域探索）；
3. **节点级挂载参考文献并作为源节点深挖**：为任意节点挂载本地 PDF / DOCX / XLSX / CSV / MD / TXT 文献或收件箱资料，生成可溯源的 `source` 文献源节点，支持原文阅读器划词转子源节点，沿文献原文逐层深挖。

---

## 2. 五条工程不变量

1. **多源证据归属隔离（防剪枝误杀）**：节点增加 `origin: 'body' | 'node_input' | 'reference' | 'ai_diverged'` 与 `stage: 'committed' | 'candidate'`，`evidence` 扩展 `source_type: 'diary_body' | 'node_note' | 'inbox_doc'`、`source_id`、`chunk_id`。前端 [prune.ts](../../frontend/src/features/thinking/prune.ts) 仅对 `origin === 'body'` 的节点按主输入框文本剪枝，永不误删节点发散与文献派生子树。
2. **主树单父排版 + 跨分支虚线引用边分离**：`parent_id` 唯一决定 [layout.ts](../../frontend/src/features/thinking/layout.ts) 的 `d3-hierarchy` 树坐标并支持 `collapsed: boolean` 子树折叠；同一文献源节点支撑多分支时用 `edge_kind: 'reference_link'` 虚线引用边绘制，不参与树排版。
3. **局部路径上下文裁剪（Subgraph-Scoped Prompt，严守 16K 上下文预算）**：节点发散只拼装 `[System + 个人画像] + [根 → 目标节点祖先链 + 直接兄弟摘要] + [目标节点及祖先挂载文献的结构摘要 + 语义检索 Top-K 原文块]`，单轮 Prompt 严格封顶 `6000` tokens（本地 `Qwen3-4B-FP8` 12GB 零爆显存）。
4. **三层模型路由与离线无损回退**：
   - `Tier 0`：本地 CPU INT8 ONNX 中文向量模型（`bge-small-zh-v1.5`，0 显存，缺权重自动退化 2-gram 词法检索）+ SGLang `:30001` `Qwen3-0.6B` `/v1/decisions`；
   - `Tier 1`（默认 90% 流量）：本地 `:30000` `Qwen3-4B-FP8`（12GB）或 `Qwen4-35B-A3B`（48GB），承接自由建图、常规发散与开卷文献拆解；
   - `Tier 2`（可选 10% 流量）：外部 OpenAI 兼容大模型 API（`PENSIEVE_DEEP_LLM_*`），仅当用户显式开启「🌐 广域深推」时调用；未配置或断网时自动平滑回退至本地 `Tier 1`（`high` 档），保障 100% 离线可用。
5. **个人数据集防污染围栏**：文献源节点（`source`）、文献派生客观卡与未确认的 `candidate` 候选卡默认不进入个人数据集与记忆库；仅当用户采纳并通过「汇编成篇」将个人判断写入日记草稿后，才进入既有「提交整理 → 答题确认」闭环。

---

## 3. 数据契约（SQLite 迁移 `21` + 备份 `v13`）

- **`knowledge_document_chunks`（持久表，进备份 `v13`）**：`(chunk_id, doc_id, chunk_index, heading, char_start, char_end, chunk_text, created_at)`；`knowledge_document_meta` 追加 `summary_text` 与 `outline_json`。
- **`thinking_node_references`（持久表，进备份 `v13`）**：`(bind_id, diary_id, node_id, doc_id, role, anchor_quote, anchor_start, anchor_end, created_at)`。
- **`knowledge_chunk_embeddings`（运行时派生缓存表，归入 `RUNTIME_TABLES` 不进备份）**：`(chunk_id, model_id, dim, vector_blob, updated_at)`。
- **`thought_checkpoints` 追加列**：`trigger_kind TEXT NOT NULL DEFAULT 'text_milestone'`、`focus_node_id TEXT`。

---

## 4. 新增后端接口（`server/plugins/thinking.py`）

- `POST /api/thinking/references/attach`：上传文件（复用 `inbox_extract.py` 沙箱子进程）/ 粘贴文本 / 绑定已有收件箱文档到指定节点，完成带字符偏移分块与结构摘要，可选直接返回 `source` 源节点 `GraphOp`。
- `GET /api/thinking/references/{doc_id}`：返回文献全文、章节目录与分块索引，支撑侧边文献阅读器与划词深挖。
- `POST /api/thinking/diverge`（SSE）：基于目标节点组装局部路径与挂载文献 Top-K 原文块，按 `free_prompt | drill_down | challenge | actionize | broad_explore` 与 `local | deep_api | auto` 档位流式产出候选子节点并校验原文切片。
- `POST /api/thinking/nodes/adopt`：采纳选定 `candidate` 节点转实线、清理同批未采纳候选并落 `trigger_kind='node_diverge'` 检查点。
- `POST /api/thinking/synthesize`：按拓扑顺序汇编已采纳个人思考节点（排除纯外部文献摘录）为结构化正文，兼容既有整理答题流程。

---

## 5. 分阶段实施清单（P0–P5）

- **P0**：Spec 落盘、本地 ONNX 向量模型下载助手与自动发现/会话缓存；
- **P1**：SQLite 迁移 `21` + 备份 `v13` + `server/memory/reference_store.py` 文献偏移分块与祖先继承检索；
- **P2**：局部路径上下文构造 + `/api/thinking/diverge` 等 5 项 API + 双层 `ThinkingStreamClient` 路由 + OpenAPI 类型生成；
- **P3**：前端双模自由/焦点输入舱 + 节点悬停发散工具栏 + 候选态采纳/收起 + 子树折叠与 `reference_link` 虚线引用边；
- **P4**：节点挂文献弹窗 + 侧边文献阅读与划词转子源节点深挖 + 拓扑汇编回写日记；
- **P5**：Electron 桌面端三端点加密设置 + Playwright E2E 与全量回归验收。
