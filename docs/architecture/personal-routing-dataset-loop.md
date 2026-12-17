# Pensieve 思考图谱伴随式个人数据集收集与 0.6B 认知网关微调闭环 Spec

- **日期**：2026-12-16
- **状态**：Draft（待评审实施）
- **关联文档**：[实时辅助思考图谱 Spec](realtime-thinking-graph.md)、[节点发散与文献源深挖 Spec](node-divergent-thinking-graph.md)、[ADR 0001：冻结契约不作为重构对象](../adr/0001-frozen-contracts-are-not-refactor-targets.md)、[Build on SGLang 2027 指南](../hackathon/BUILD_ON_SGLANG_2027.md)、[赛前与赛期开发测试推进计划](../hackathon/DEVELOPMENT_PLAN.md)、[领域词表](../../GLOSSARY.md)

---

## 1. 背景、问题实证与核心目标

Pensieve 已具备两条各自完整的技术链路：
1. **实时思考图谱链路**（[thinking_graph.py](../../server/thinking_graph.py)）：以 `:30001` 上的 `Qwen3-0.6B`（`/v1/decisions` 零输出 Token 多题概率接口）作为毫秒级认知门控网关，驱动 `:30000` 主模型流式生成 IBIS 语义卡片、检查点分支与旁路参考（`📎`）。
2. **AgentJev 软标签训练链路**（[agentjev.py](../../server/agentjev.py)、[prepare_pensieve_data.py](../../tools/prepare_pensieve_data.py)）：支持 `choice`（多选）、`score`（多档打分）、`noul`/`boolean`（是非）三类题型与归一化软概率分布 `gold.probabilities`，并按 `group_id` 同源防泄漏切分为 `train / dev / calibration / test` 供 `text_jev_train` 用软交叉熵（soft cross entropy）训练 `Qwen3-0.6B`。

但核对现有代码后，**上游个人数据采集**与**下游 `0.6B` 网关微调**之间存在 4 处结构性断层，导致当前收集逻辑单薄、样本积攒慢、且训出的模型无法直接增强 `:30001` 的实时路由能力：

| 断层 | 代码实证位置 | 现存具体问题 |
| :--- | :--- | :--- |
| **1. 图谱结构在整理阶段被丢弃** | [thinking_graph.py#L3047](../../server/thinking_graph.py#L3047)、[compiler.py#L60-L106](../../server/judgments/compiler.py#L60-L106) | 思考图谱已构建出 `issue`（议题/目标）、`fact`（事实/约束）、并列 `option` 与 `pro`/`con`；但「汇编成篇」转纯文本后，`compiler.py` 重新盲抽并要求同一段 `quote` 逐字包含 `≥ 2` 个选项，且将 `context`（`goal`/`constraints`/`energy`）全部置空。跨段或节点发散出的备选方案被大量丢弃。 |
| **2. 题型与软标签退化为 0/1 硬单选** | [schema.py#L71-L92](../../server/judgments/schema.py#L71-L92)、[adapters.py#L18-L25](../../server/judgments/adapters.py#L18-L25)、[JudgmentReview.tsx#L96](../../frontend/src/features/dataset/JudgmentReview.tsx#L96) | 原生判断链路仅产出 `choice` 单选题，前端单选框经 `adapters.py` 编码为 `[1, 0]` one-hot 硬标签；`score` 与 `boolean` 题型闲置，未能利用软交叉熵学习用户的纠结程度与置信边界。 |
| **3. 采集任务与 `:30001` 线上路由错位** | [thinking_graph.py#L2178-L2226](../../server/thinking_graph.py#L2178-L2226)、[thinking_graph.py#L2362-L2384](../../server/thinking_graph.py#L2362-L2384) | 现有导出仅含 `workflow="personal_choice"`（事后选方案）；而 `:30001` 线上实际回答 `should_update`、`complexity`（决定 `off/low/high/xhigh`）、`thinking_move`、`need_rag` 及历史参考相关性 `rel` / 关系标签 `tag`（`similar_case / view_shift / archived_attempt`）。 |
| **4. 事后答题摩擦高、丢弃画布交互信号** | [JudgmentPanel.tsx](../../frontend/src/features/writing/JudgmentPanel.tsx)、[NodeActionWheel.tsx](../../frontend/src/features/thinking/NodeActionWheel.tsx)、[SidecarReferencePopover.tsx](../../frontend/src/features/thinking/SidecarReferencePopover.tsx) | 用户必须走完「写完 → 提交整理 → 等后台抽取 → 逐题单选」；而写作时在画布上删噪音卡、对关键节点触发深挖/反例挑战、引入或忽略 `📎` 旁路参考、回退检查点等高信噪比行为全部流失。 |

### 本 Spec 目标

构建**「思考图谱交互伴随采样 → 本人低摩擦软权重确认与独立训练授权 → 通用基线混合微调 `Qwen3-0.6B` → 热重载回灌 `:30001/v1/decisions`」**的端到端离线闭环：
1. **双通道数据收集**：同时采集**结构化方案权衡样本**（通道 A，含完整目标/约束与软倾向概率）与**认知网关路由纠偏样本**（通道 B，1:1 覆盖 `:30001` 线上 `boolean` / `score` / `choice` 全部题型）。
2. **零破坏冻结契约**：不改动 `pensieve-judgment/1` 与 `pensieve-mobile-sync/1` 既有结构，通过独立持久表存储并在 AgentJev 导出层按同源 `group_id` 合流。
3. **小样本稳态进化与热更新可演示**：混入通用 `typed-decisions` 基线锚定数据防止灾难性遗忘，经 `calibration` 分区温度校准与 `dev` 软交叉熵门禁验收后，一键热更新 `:30001` 权重并输出微调前后路由对比报告。

---

## 2. 六条核心工程不变量（红线）

1. **冻结契约零触碰（ADR 0001 & ADR 0002）**：
   - 不修改 [server/judgments/schema.py](../../server/judgments/schema.py)（`pensieve-judgment/1`）、`judgment_case_versions` 表、`judgment-export/1` 快照协议及 [server/sync/schema.py](../../server/sync/schema.py) 移动同步契约。
   - 新增持久表归入本地思考图谱域（与 `thought_checkpoints`、`thinking_node_references` 同级），单调追加 SQLite 迁移 `22` 并同步升级 [server/backup.py](../../server/backup.py) 至 `VERSION = 14`（保留 `v2–v13` 空库恢复兼容）。
   - 所有新增后端路由同步更新 `frontend/openapi.json`、`frontend/src/api/schema.d.ts` 及 [test_mobile_sync_write_coverage.py](../../tests/test_mobile_sync_write_coverage.py) 路由分类清单。
2. **本人审核与训练授权物理分离（严禁静默入训）**：
   - 画布交互期仅生成 `status IN ('draft', 'needs_review')` 且 `training_authorized = 0` 的待审记录，绝不打断打字心流，也绝不在后台静默转为训练数据。
   - 仅当本人在整理校准抽屉显式批准（`status = 'approved'`）且单独开启**训练授权**（`training_authorized = 1`），同时所属日记未被来源撤回（`withdrawn_at IS NULL`）或永久清除时，方可进入训练导出。日记撤回或清除时，关联记录同步标为 `source_stale` 或级联清除。
3. **多源证据隔离与防外部文献污染**：
   - 凡 `kind === 'source'`（文献源节点）、`origin === 'reference'` 且 `personal_eligible !== true` 的文献派生卡片、以及 `stage === 'candidate'` 未采纳卡片，硬性禁止生成个人方案偏好或正向路由样本。
   - 所有绑定日记正文的证据切片必须通过 Unicode code point 半开区间强校验（`raw[start:end] == quote`）。
4. **同源 `group_id` 强制锁区防泄漏**：
   - 同一篇日记产出的所有样本（既有 `JudgmentCase`、通道 A 图谱方案题、通道 B 网关路由题）导出时统一共享 `group_id = f"diary-{diary_id}"`。
   - 切分阶段确保同一 `diary_id` 的全部题型 100% 落入同一 `train / dev / calibration / test` 分区，叠加 `state` 规范化 JSON 哈希去重，严防同篇上下文跨区泄漏。
5. **训推提示词与题型定义逐字同构**：
   - 离线路由样本的 `questions_json` 与线上 [DecisionGateClient](../../server/thinking_graph.py#L2121) 发送给 `:30001/v1/decisions` 的问题文案、选项键名、评分档位描述必须抽取为**同一组服务端共享常量**，杜绝训推措辞漂移。
   - 导出前逐条校验 `to_agentjev_case` 契约与 `<= 2048` UTF-8 字节路径上限。
6. **双算力档位零退化与微调门禁回退**：
   - 同时兼容 `rocm-w7900d`（48GB W7900D）与 `local-12g`（12GB 消费级 CUDA）；`:30001` 严禁附加 `--enable-mis`、`--dllm-algorithm` 或自定义 chat template。
   - 微调产物必须同时通过 **「`dev` 集软交叉熵不劣于基线容差」** 与 **「`/v1/decisions` 零输出契约自检」** 双门禁，任一未通过则自动保留原权重并给出可读诊断，绝不把损坏或极化模型挂上 `:30001`。

---

## 3. 总体架构与双通道收集流水线

```mermaid
flowchart LR
  subgraph 画布实时层["1. 思考图谱实时交互层（零打断心流）"]
    IBIS["IBIS 决策子树<br/>issue + fact + ≥2 option + pro/con"]
    CKPT["检查点回退归档<br/>rollback + archive_note"]
    WHEEL["节点轮盘动作<br/>深挖 / 反例挑战 / 删噪音卡"]
    RAG["旁路参考 📎 浮层<br/>引入当前思考 / 修正关系 / 忽略"]
  end

  subgraph 暂存与校准层["2. 路由偏好暂存与本人校准层"]
    UPSERT["语义幂等去重暂存<br/>thinking_routing_cases<br/>(status=needs_review, training=0)"]
    DRAWER["整理与认知校准抽屉<br/>按「网关纠偏幅度」优先排序<br/>软倾向滑块 + 一键批量批准与训练授权"]
  end

  subgraph 合流导出与微调层["3. 防泄漏合流导出与 W7900D 微调热重载"]
    MERGE["合流导出器<br/>已授权 JudgmentCase + thinking_routing_cases<br/>统一 group_id = diary-{id}"]
    SPLIT["prepare_pensieve_data.py<br/>按组切分 70/10/10/10 + 混入 3:1 通用基线锚点"]
    TRAIN["finetune_decision_gateway.py<br/>Qwen3-0.6B 软交叉熵微调 + calibration 温度校准"]
    RELOAD["门禁验收通过后热重载 :30001<br/>POST /update_weights_from_disk<br/>输出 Before/After 路由校准对比"]
  end

  IBIS --> UPSERT
  CKPT --> UPSERT
  WHEEL --> UPSERT
  RAG --> UPSERT
  UPSERT --> DRAWER
  DRAWER -->|"approved + training_authorized=1"| MERGE
  MERGE --> SPLIT
  SPLIT --> TRAIN
  TRAIN --> RELOAD
```

---

## 4. 双通道样本采集与软概率编码规范

### 4.1 通道 A：IBIS 决策子树直编译与软倾向滑块（`workflow = "graph_choice"`）

当画布满足以下任一结构条件，且相关节点均为已确认个人节点（`stage === 'committed'`，非 `source`、非未授权 `reference`）时，自动生成或增量更新一条 `ibis_option_weighing` 待审案例（幂等键：`diary_id + issue_node_id`）：
1. 同一 `issue` 根节点或子议题节点下挂载了 $K \ge 2$ 个 `option` 子节点；
2. 用户执行检查点回退（`/api/thinking/rollback`）并填写了 `archive_note`，且被归档分支与当前活跃分支在同一父 `issue` 下存在不同 `option` 节点。

#### 上下文自动富化（严格决策前白名单）
不再丢弃图谱语义结构，直接由子树装配 `state`（绝不混入事后 `outcome` 或最终答案）：
```json
{
  "task": "predict_endorsed_action",
  "context": {
    "energy": "专注",
    "goal": "7天赛期内做出高体感的实时思考与个人网关闭环",
    "constraints": ["单卡 W7900D 48GB 离线运行", "不破坏冻结移动同步契约"]
  },
  "options": [
    {
      "option_id": "opt_n2",
      "text": "微调 0.6B 决策网关并热重载进 :30001",
      "pros_summary": ["几分钟训完且不伤 35B 通用能力"],
      "cons_summary": ["需补齐路由题采集与防遗忘混训"]
    },
    {
      "option_id": "opt_n3",
      "text": "直接 LoRA 微调 35B 主生成模型",
      "pros_summary": ["生成风格也可微调"],
      "cons_summary": ["显存与耗时高，易破坏 JSON Schema 稳定性"]
    }
  ]
}
```
> **长度裁剪保护**：`goal`、`constraints`（最多取 4 条）、`options`（最多取 6 项）及每项 `pros_summary`/`cons_summary`（各最多 2 条短标签）按字符预算确定性截断，确保编码后单路径严格 `<= 2048` UTF-8 字节。

#### 软倾向滑块与概率分布计算
在校准抽屉（或议题收敛气泡）中，用户选定主认可方案 $o^*$，并通过 4 档预设胶囊（支持连续微调主选质量 $\alpha$）表达把握度：

| 档位名称 | 主选概率质量 $\alpha$ | 适用心境 |
| :--- | :--- | :--- |
| **难分高下** | $\max\bigl(0.52,\ \frac{1}{K} + 0.04\bigr)$ | 两个方案都合理，仅微弱倾向首选（保留高熵不确定性，不丢弃样本） |
| **略微倾向** | $0.70$ | 有倾向，但备选方案仍有明显吸引力（七三开） |
| **明确倾向**（默认） | $0.85$ | 权衡利弊后已有清晰主次（八五开） |
| **果断拍板** | $0.95$ | 备选方案已被证伪或通过检查点回退明确放弃 |

其余备选方案 $o_j\ (j \neq o^*)$ 按画布上已确认支撑卡数 $n^{\text{pro}}_j$ 与顾虑卡数 $n^{\text{con}}_j$（若该方案来自已回退归档分支，附加惩罚项 $-1$）分配剩余概率质量 $1 - \alpha$：

$$p(o^*) = \alpha, \qquad p(o_j) = (1 - \alpha) \cdot \frac{\exp\bigl(0.35 \cdot (n^{\text{pro}}_j - n^{\text{con}}_j - \mathbb{I}_{\text{archived}}(o_j))\bigr)}{\sum_{m \neq o^*} \exp\bigl(0.35 \cdot (n^{\text{pro}}_m - n^{\text{con}}_m - \mathbb{I}_{\text{archived}}(o_m))\bigr)}$$

若 $K \ge 3$ 时某次优方案分得概率 $\ge \alpha - 0.01$，则对其上限截断并重归一化，恒保证 $\sum_{k=1}^K p(o_k) = 1$ 且唯一最大值键等于 `gold.answer`，100% 通过 [schema.py::validate_gold](../../server/schema.py#L98-L137) 校验。

---

### 4.2 通道 B：画布微交互伴随采样（`workflow = "thinking_gate" | "sidecar_rag"`）

为消除用户额外做题负担，在 4 类高意图画布动作发生时，后端或前端会话自动捕获当时的输入快照与 `:30001` 原始预测，映射为与线上 `/v1/decisions` 同构的三题型软标签样本（注意 `agentjev` 格式中 `noul` 概率键固定为 `"false"` / `"true"`，`score` 概率键固定为 0 基字符串 `"0".."4"`）：

| 信号类型 `signal_kind` | 画布触发条件 | 目标 `workflow` 与题目 | 软概率分布 `gold.probabilities` | 幂等去重键 `dedup_key` |
| :--- | :--- | :--- | :--- | :--- |
| **`wheel_noise_prune`** | 用户通过轮盘 `delete_only` 删除 `origin === 'body'` 的实线卡片，且删除后 3 秒内左侧正文对应原句**未被删除**（证明文字保留但用户认为不该出卡）；**防呆**：30 秒内若针对同句/同议题手动新建卡片、编辑同级节点或触发重生成则自动撤销草稿 | `thinking_gate`：<br/>`should_update` (`noul`) | `answer: false`<br/>`{"false": 0.90, "true": 0.10}` | `prune:{diary_id}:{quote_hash}` |
| **`wheel_diverge_escalation`** | 当轮或该节点生成时 `:30001` 判定的 `complexity <= 3`（`off`/`low` 档），但用户主动对该节点触发轮盘发散（`diverge_challenge` / `diverge_drill` / `diverge_action` / `broad_explore`） | `thinking_gate`：<br/>① `complexity` (`score` 5 档)<br/>② `thinking_move` (`choice`) | ① **挑战/广域深推**：`answer: 4`，`{"0":0.02,"1":0.05,"2":0.13,"3":0.32,"4":0.48}`；<br/>**深挖/拆行动**：`answer: 3`，`{"0":0.03,"1":0.09,"2":0.22,"3":0.46,"4":0.20}`<br/>② 对应动作（`weighing` / `branching` / `concluding`）取 `0.82`，其余 3 项各 `0.06` | `esc:{diary_id}:{node_id}:{diverge_mode}` |
| **`sidecar_pin`** | 用户在 `📎` 浮层点击「引入当前思考」（`/api/thinking/pin-reference`），可选点选修正关系胶囊（`similar_case` / `view_shift` / `archived_attempt`） | ① `thinking_gate`：`need_rag` (`noul`)<br/>② `sidecar_rag`：`rel` (`noul`) + `tag` (`choice`) | ① `need_rag`：`{"false": 0.06, "true": 0.94}`<br/>② `rel`：`{"false": 0.05, "true": 0.95}`；`tag`：用户确认项 `0.88`（手动改选纠偏时 `0.92`），其余两项平分剩余概率 | `pin:{diary_id}:{node_id}:{ref_id}` |
| **`sidecar_dismiss`** | 用户在 `📎` 浮层点击忽略某条旁路提示（形成字面相似但当前无需参考的**困难负样本**） | `sidecar_rag`：<br/>`rel` (`noul`，不附带伪 `tag` 题) | `answer: false`<br/>`{"false": 0.92, "true": 0.08}` | `dismiss:{diary_id}:{node_id}:{ref_id}` |

#### 删废卡防误训机制（区分「无需出卡」与「弱模型写差了」）
开发阶段使用 `Qwen3-4B` 等轻量主模型时，用户删除卡片可能源于**主模型提炼质量差**，而非该句不需要出卡；若直接批准为 `should_update = false` 会导致 `:30001` 漏触发。为此强制实施双层防呆：
1. **30 秒交互自抵消**：`wheel_noise_prune` 暂存后 30 秒内，若用户在同篇日记针对同一原句或同一父议题手动新建卡片、修改同级节点、触发发散或重新生成（经 `POST /api/thinking/routing-cases/retract-prune` 或后端 `stream`/`diverge`/`adopt`/`capture` 自动钩子），系统自动将刚暂存的未审 `wheel_noise_prune` 草稿撤销（置为 `revoked` 并记入 `review_events`），绝不进入待审或导出。
2. **弱模型来源标记 + 抽屉默认不参与一键全选**：每条案例附带脱敏后的 `generator_model`（仅保留模型短名/仓库标识，严禁写本机绝对路径）与 `generator_tier`（`weak` / `strong` / `unknown`）；`wheel_noise_prune` 恒标为 `default_batch_selected = false` 与 `review_mode = "prune_disambiguate"`，默认**禁止**经一键全选批量批准（除非显式确认），整理抽屉强制展示二选一：**「确实不用出卡（采纳，`confirm_no_card`）」** 或 **「只是模型写差了（忽略，`bad_model_output`）」**。

#### 纠偏价值分（Disagreement Priority Score）
每条路由样本在捕获时计算与当前 `:30001` 预测概率 $\hat{p}$ 的一范数偏差（无原始预测时默认 `0.50`）：

$$d(p, \hat{p}) = \frac{1}{2} \sum_{k} \bigl| p_k - \hat{p}_k \bigr| \in [0, 1]$$

整理校准抽屉默认按 $d(p, \hat{p})$ **降序排列**：把 `:30001` 判断失准最严重的样本（例如网关判了 `off` 档而你点开深挖、网关判了 `similar_case` 而你改成 `view_shift`）排在最顶部供本人一眼确认；而 $d < 0.15$ 的已对齐样本折叠在「模型已猜准的常规样本」分组内，可一键成批勾选或略过。

---

## 5. 数据模型、备份升级与 API 契约

### 5.1 SQLite 迁移 `22` 与完整备份 `v14`

在 [server/migrations.py](../../server/migrations.py) 末尾（当前最高为 `21`）单调追加迁移 `22`：

```sql
CREATE TABLE IF NOT EXISTS thinking_routing_cases (
    case_id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL DEFAULT 'pensieve',
    diary_id TEXT NOT NULL,
    revision_id TEXT,
    ckpt_id TEXT,
    group_id TEXT NOT NULL,
    dedup_key TEXT NOT NULL,
    workflow TEXT NOT NULL CHECK(workflow IN ('graph_choice', 'thinking_gate', 'sidecar_rag')),
    signal_kind TEXT NOT NULL CHECK(signal_kind IN (
        'ibis_option_weighing',
        'wheel_diverge_escalation',
        'wheel_noise_prune',
        'sidecar_pin',
        'sidecar_dismiss'
    )),
    title TEXT NOT NULL,
    source_node_ids_json TEXT NOT NULL DEFAULT '[]',
    evidence_json TEXT NOT NULL DEFAULT '[]',
    state_json TEXT NOT NULL,
    questions_json TEXT NOT NULL,
    gold_json TEXT NOT NULL,
    gate_prediction_json TEXT,
    generator_model TEXT,
    context_meta_json TEXT NOT NULL DEFAULT '{}',
    disagreement_score REAL NOT NULL DEFAULT 0.5 CHECK(disagreement_score >= 0.0 AND disagreement_score <= 1.0),
    status TEXT NOT NULL DEFAULT 'needs_review' CHECK(status IN (
        'draft', 'needs_review', 'approved', 'rejected', 'revoked', 'source_stale'
    )),
    training_authorized INTEGER NOT NULL DEFAULT 0 CHECK(training_authorized IN (0, 1)),
    case_version INTEGER NOT NULL DEFAULT 1 CHECK(case_version >= 1),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(owner_id, dedup_key)
);
CREATE INDEX IF NOT EXISTS idx_thinking_routing_diary ON thinking_routing_cases(diary_id, status);
CREATE INDEX IF NOT EXISTS idx_thinking_routing_export ON thinking_routing_cases(owner_id, status, training_authorized);
```

同步更新 [server/backup.py](../../server/backup.py)：
- `VERSION = 14`，新增 `ROUTING_DATASET_TABLES = ('thinking_routing_cases',)`，`TABLES = V13_TABLES + ROUTING_DATASET_TABLES`。
- 补充 `thinking_routing_cases` 行级结构与 JSON 列（`source_node_ids_json`、`evidence_json`、`state_json`、`questions_json`、`gold_json`）备份恢复校验。
- `v2–v13` 旧备份包恢复至空库时，`thinking_routing_cases` 自动置空表，零兼容回退。
- 本机微调运行日志与本地权重目录清单保存在 Git 已忽略的 `data/models/personal-gateway/runs.json`，**绝不将任何本机绝对路径写入 SQLite 或便携完整备份包**。

### 5.2 新增后端 API（挂载于 `server/plugins/thinking.py` 或独立子模块 `server/plugins/routing_dataset.py`）

| 路由 | 方法 | 职责与移动同步契约分类 |
| :--- | :--- | :--- |
| `/api/thinking/routing-cases/capture` | `POST` | 接收前端画布微交互信号（删噪音卡、轮盘深挖、忽略旁路参考、IBIS 子树拍板草案），经防文献污染与长度校验后按 `dedup_key` 幂等写入 `thinking_routing_cases`（默认 `training_authorized=0`，并记录脱敏 `generator_model`）。`pin-reference` 与 `rollback` 接口内部也可直接调用同一服务函数落盘草稿。登记入 `WRITE_ROUTE_EXCLUSIONS`。 |
| `/api/thinking/routing-cases/retract-prune` | `POST` | 交互自抵消入口：当删卡后 30 秒内用户针对同原句或同议题新建卡片、修改同级节点或触发重生成时，自动撤销刚暂存的未审 `wheel_noise_prune` 草稿（置 `revoked`）。登记入 `WRITE_ROUTE_EXCLUSIONS`。 |
| `/api/thinking/routing-cases` | `GET` | 按 `diary_id`（可选）与 `status` 查询待审/已审路由与图谱方案样本，按 `disagreement_score DESC, updated_at DESC` 排序，附带题型覆盖度统计、`generator_tier`、`default_batch_selected` 与 `review_mode`。登记入 `READ_ONLY_ROUTE_CASES`。 |
| `/api/thinking/routing-cases/{case_id}` | `PATCH` | 本人调整软倾向滑块（重算归一化 `gold_json`）、修正 `tag` 关系分类、提交删废卡二选一（`confirm_no_card` / `bad_model_output`），或单条审核/撤回（乐观锁校验 `expected_case_version`）。登记入 `WRITE_ROUTE_EXCLUSIONS`。 |
| `/api/thinking/routing-cases/batch-review` | `POST` | 提交整理抽屉的一键批量批准/驳回与**独立训练授权开关**（`approve` + `training_authorized: bool`）；默认拦截未显式确认的 `wheel_noise_prune` 样本防止一键误批。登记入 `WRITE_ROUTE_EXCLUSIONS`。 |
| `/api/thinking/routing-cases/export` | `POST` | **双通道合流导出**：在单事务内读取全部符合资格（`status='approved'`、未撤回、允许训练）的原生 `JudgmentCase` 与 `thinking_routing_cases`，统一通过 `to_agentjev_case` 校验并按 `group_id = diary-{diary_id}` 输出 `agentjev_cases.jsonl` 及 `manifest.json`。登记入 `WRITE_ROUTE_EXCLUSIONS`（或无持久副作用流式下载）。 |
| `/api/thinking/gateway-tuning/status` | `GET` | 查询当前 `:30001` 网关挂载版本、已授权个人样本统计（总案例数、独立来源组数、三题型分布）、最近一次微调指标（基线 vs 微调后 `dev_soft_ce`、校准温度 $T$、延迟 ms）。登记入 `READ_ONLY_ROUTE_CASES`。 |
| `/api/thinking/gateway-tuning/run` | `POST` | 桌面端/本地管理动作（仅允许本地环回或已认证会话触发）：异步启动 `tools/finetune_decision_gateway.py` 执行混合微调、门禁评估与 `:30001` 热重载（支持回退基线动作 `POST /api/thinking/gateway-tuning/rollback`）。登记入 `WRITE_ROUTE_EXCLUSIONS`。 |

---

## 6. W7900D / 12GB 双档微调防遗忘与 `:30001` 热重载方案

### 6.1 通用底座混合防遗忘（Anchor Mixing）与分组切分

个人早期精标样本通常为 `30–300` 条，若单独微调 `Qwen3-0.6B` 易引发两类退化：① 未覆盖领域的输出分布坍缩；② 稀缺类别（如 `view_shift`）过拟合。微调数据准备脚本按以下确定性策略组装训练集：

1. **个人数据防泄漏切分**：先对合流后的个人 `agentjev_cases.jsonl` 调用 [prepare_pensieve_data.py](../../tools/prepare_pensieve_data.py) 按 `group_id`（`diary-{diary_id}`）切出 `personal_{train,dev,calibration,test}`（当独立日记组 `< 10` 时，自动保底留出至少 1 组 `dev` 与 1 组 `calibration` 用于门禁校准，并标注 `small_sample_mode=true`）。
2. **通用锚定基线集混入（3:1 稳态配比）**：
   - 仓库内置一套离线免联网的高质量合成通用路由与类型化决策锚定集 `data/seed/gateway_anchor_cases.jsonl`（约 `240` 条，覆盖通用日常随笔、技术权衡、多档复杂度及正负旁路检索，不涉及任何个人隐私；若本地同时存在上游 `typed-decisions` 训练集也可通过 `--anchor-cases` 指定）。
   - 训练阶段将**通用锚定集**与**个人 `train` 分区**按有效样本权重 **`3 : 1`**（即每 step 约 75% 通用锚定梯度保持基础指令与校准几何、25% 个人偏好梯度塑形专属路由边界）混合采样。
3. **验证与校准双指标评估**：
   - 在 `personal_dev` 上评估**个人偏好拟合度**（`personal_dev_soft_ce` 须显著下降）；
   - 在 `anchor_dev` 上评估**通用路由保持度**（`anchor_dev_soft_ce` 劣化不得超过 `+0.03` nats）；
   - 在 `calibration` 分区上采用一维 L-BFGS 拟合最优温度系数 $T^* \in [0.5, 2.5]$，消除微调后的置信度虚高，确保 `:30001` 返回的 `label_mass` / `probabilities` 与 `select_reasoning_profile` 的 `0.80` 阈值平滑衔接。

### 6.2 显存预算与热重载机制（双档位自适应）

新增离线可执行脚本 `tools/finetune_decision_gateway.py`，与 `text_jev_train` 候选路径评分逻辑同构，按运行环境自动适配：

| 算力档位 | 在线服务显存占用 | 微调执行策略 | 预计耗时（200 步） | `:30001` 热重载方式 |
| :--- | :--- | :--- | :--- | :--- |
| **`rocm-w7900d`**（48GB W7900D · 大赛卡） | `:30000` (~35.5GB) + `:30001` (~3.8GB)，剩余 **~8.5GB** | **双服务零停机后台直训**：`bf16` + LoRA ($r=16, \alpha=32$，保存时自动 `merge_and_unload` 为完整 HF 权重目录)，峰值显存 `~3.6GB` | **45 – 90 秒** | 优先调用 SGLang 原生 `POST http://127.0.0.1:30001/update_weights_from_disk` 零停机热替换（`< 2s`）；若当前 SGLang 构建未开放该端点，仅按自有 PID 安全重启 `:30001` 子进程（`< 12s`）。 |
| **`local-12g`**（12GB 消费级 CUDA） | `:30000` (~7.8GB) + `:30001` (~1.8GB)，剩余 **~2.4GB** | 自动探测空闲显存 `< 5GB`：先按自有托管 PID 临时挂起 `:30001`（释放 1.8GB 显存，或开启梯度检查点 `micro_batch=1`），微调合并完成后以新权重路径拉起 `:30001` | **90 – 150 秒** | 按自有 PID 重启 `:30001` 并执行 `/v1/decisions` 健康自检；全程不触碰 `:30000` 主模型与非托管进程。 |

### 6.3 热重载后的可验证门禁与回退策略

每次权重切换后立即执行 3 项自动校验：
1. **协议自检**：向 `:30001/v1/decisions` 发送包含 `yes_no`、`choice`、`score` 的标准探针请求，验证 HTTP 200、延迟 `< 100ms`、返回概率合法且未误开 `--enable-mis`。
2. **个人纠偏回放对比（Before / After Replay）**：对 `personal_dev`（或演示集）中的 Top-5 历史纠偏样本重新请求 `:30001/v1/decisions`，生成微调前后概率与路由档位对比摘要（供前端展示，如：`「架构取舍」complexity: off (2) → high (5)`、`「三个月前笔记」tag: similar_case (0.61) → view_shift (0.89)`）。
3. **一键原子回退**：若上述自检失败，或用户点击「回退至通用基线 `Qwen3-0.6B`」，立即调用同一 `update_weights_from_disk`（或重启自有 `:30001` PID）切回初始 `PENSIEVE_DECISION_MODEL`，整个回退在数秒内完成且不影响任何日记与图谱数据。

---

## 7. 前端交互设计要点（低打扰、顺手采、可视化验收）

1. **`📎` 旁路参考浮层微升级（[SidecarReferencePopover.tsx](../../frontend/src/features/thinking/SidecarReferencePopover.tsx)）**：
   - 保持现有悬停/点击展开的轻量体积不变；当用户点击「引入当前思考」后，浮层内的关系标签（`相似经验` / `观点演进` / `曾放弃尝试`）变为**可一键切换的 3 枚微型胶囊**（应用 `Motion v12` `layoutId` 滑块，遵循 `prefers-reduced-motion`）。用户若保持默认即确认网关判断；若顺手点切为 `观点演进`，即刻捕获一条高权重 `view_shift` 纠偏样本。
2. **IBIS 多方案拍板微交互（[ThinkingCardNode.tsx](../../frontend/src/features/thinking/ThinkingCardNode.tsx) / [NodeFocusBar.tsx](../../frontend/src/features/thinking/NodeFocusBar.tsx)）**：
   - 当选中含有 `≥ 2` 个已确认 `option` 子节点的 `issue` 卡片（或下属某个 `option` 卡片）时，底部焦点栏出现轻量「拍板倾向」入口：点选认可的 `option` 后滑出 4 档倾向胶囊（`难分高下 / 略微倾向 / 明确倾向 / 果断拍板`），一键暂存进本篇待审池，不弹窗遮挡画布。
3. **整理与认知校准面板（扩展 [JudgmentPanel.tsx](../../frontend/src/features/writing/JudgmentPanel.tsx) 与数据集页）**：
   - 在写作页底部的整理抽屉中，将本篇收集的「方案权衡判断」与「认知网关纠偏（共 N 条）」分区展示：
     - 顶部优先展示高纠偏度样本，每张小卡直观显示 **「网关原判 → 你的实际动作（软权重条）」** 与生成模型来源角标（如 `4B` 弱模型提示）；
     - `wheel_noise_prune` 删废卡默认**不参与一键全选**，显式展示二选一按钮：**「确实不用出卡（采纳）」** 或 **「只是模型写差了（忽略）」**；
     - 其余样本提供 **「全选核对无误」+ 独立的「允许用于微调个人 0.6B 网关」开关 + 「一键确认入库」**，3 秒内即可完成一整篇思考的软标签确认与训练授权。
4. **个人认知网关进化舱（数据集页 / 模型设置抽屉）**：
   - 展示当前三类题型（`choice` / `score` / `boolean`）已授权样本进度条、独立日记组数与「一键微调并热重载 `:30001`」按钮；微调完成后直接展示 **微调前 vs 微调后 `:30001` 路由决策实测对比卡**。

---

## 8. 分阶段实施与验收计划（S1 – S3）

遵循「一次只推进一个可验收结果」原则，拆分为 3 个独立里程碑：

### S1：路由偏好持久表、训推同构常量与合流导出底座（后端 + 单测）
- **改动范围**：
  - 抽取 [thinking_graph.py](../../server/thinking_graph.py) 中 `:30001` 门控与旁路筛选的问题定义为共享常量；
  - 新增 SQLite 迁移 `22`（`thinking_routing_cases`）与 [backup.py](../../server/backup.py) 完整备份 `v14`（含 `v2–v13` 恢复兼容）；
  - 实现 `server/routing_dataset.py`（通道 A/B 软概率计算、防外部文献污染围栏、幂等 `dedup_key` 暂存、日记撤回/清除联动失效、与原生 `JudgmentCase` 按 `diary-{id}` 合流导出 `agentjev`）及配套 CRUD/批量授权 API；
  - 同步 `npm run api --prefix frontend` 与 `test_mobile_sync_write_coverage.py` 路由登记。
- **必跑验证**：
  - `.venv/bin/python -m pytest tests/test_routing_dataset.py tests/test_backup_restore.py tests/test_schema_compatibility.py tests/test_mobile_sync_write_coverage.py tests/test_agentjev.py -q`
  - 验证合流导出的三题型 JSONL 100% 通过 `to_agentjev_case` 与 `tools/prepare_pensieve_data.py::convert()` 切分且零跨区泄漏。

### S2：思考图谱 4 类伴随采样交互、软倾向滑块与批量授权面板（前端 + E2E）
- **改动范围**：
  - 在 `useThinkingSession.ts`、`SidecarReferencePopover.tsx`、`NodeActionWheel.tsx`、`NodeFocusBar.tsx` 接入删废卡（3s 正文保留确认）、轮盘发散升级、`📎` 引入/关系胶囊切换/忽略、检查点回退对比与 IBIS 多方案 4 档软倾向拍板；
  - 在整理面板与数据集页接入高纠偏优先排序、软概率微调与「一键批量审核 + 独立训练授权」交互。
- **必跑验证**：
  - `npm run check --prefix frontend`（零显式 `any` 门禁）与 `npm run build --prefix frontend`；
  - Playwright E2E / 前端组件测试覆盖：外部 `source` 节点不触发采样、未勾选训练授权不进入导出、以及 `prefers-reduced-motion` 降级。

### S3：离线防遗忘混合微调、`calibration` 温度校准与 `:30001` 热重载闭环（工具链 + 真卡实测）
- **改动范围**：
  - 预置合成通用锚定基线集 `data/seed/gateway_anchor_cases.jsonl`（或生成器脚本 `tools/build_gateway_anchor_seed.py`，不含任何隐私数据）；
  - 实现 `tools/finetune_decision_gateway.py`（3:1 锚定混合软交叉熵训练、`calibration` 温度校准、`dev` 双门禁校验、`POST :30001/update_weights_from_disk` 热重载与自有 PID 安全重启回退、Before/After 路由回放报告）及后端触发/状态/回退接口；
  - 在前端进化舱展示微调进度与 Before/After 实测路由对比卡。
- **必跑验证**：
  - **Mock / CPU 单元测试**：在无 GPU 环境下用微型随机初始化因果模型跑通「导出 → 切分混训 → 门禁拒绝坏权重 / 放行好权重 → Mock `:30001` `update_weights_from_disk` 热切换与回退」全链路 `pytest`；
  - **真模型离线实测（`local-12g` 与大赛 `rocm-w7900d` 48GB）**：断网环境（`HF_HUB_OFFLINE=1`）实测微调耗时、显存峰值、`:30001/v1/decisions` 热重载后首帧延迟 `< 35ms`，以及个人高频议题上 `complexity` / `need_rag` / `view_shift` 的真实翻转证据。
