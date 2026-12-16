# Pensieve 实时辅助思考图谱与 Checkpoint 分支引擎 Spec（SGLang 双模型 + 旁路 RAG）

- **日期**：2026-12-14
- **状态**：Approved（形态与动效技术栈已敲定 · 待实施）
- **关联文档**：[桌面与客户端指南](../clients.md)、[节点发散与文献源深挖 Spec](node-divergent-thinking-graph.md)

---

## 1. 背景、目标与核心不变量

在日常深度写作与复杂决策记录中，纯文本线性书写容易陷入局部细节、遗漏隐含前提，而传统的“写完再点生成思维导图”既滞后又割裂；若简单在每次停笔时调用单个大模型重绘 Mermaid 图表，则会出现**频繁无效重绘、全图跳动闪烁、流式语法报错崩溃、以及强行塞入历史记忆打断当下思路**四大体感硬伤。

本 Spec 设计一套运行于 Pensieve 桌面端（同时支持 Linux 离线一键拉起以供赛事评审）的**实时同步辅助思考图谱工具**：用 SGLang 双模型协同（`Qwen3-0.6B` `/v1/decisions` 毫秒级门控 + `Qwen4-35B-A3B` 极速流式结构化出图）配合**思考检查点（Checkpoint）回滚分支**与**旁路历史 RAG 微提示**，把思考过程变成像模型训练一样可观测、可打点、可无损回退分叉的丝滑交互体验。

### 四条产品与工程不变量

1. **正文为唯一事实源，画布仅允许位置微调**：AI 仅在右侧画布增量长出语义卡片与虚线追问盲点，卡片文字不开放手改（避免图改文未改的双源冲突），但**允许用户手动拖拽微调卡片位置并锁定坐标**；未经用户主动点击虚线盲点，永不自动改写编辑器正文、永不抢夺输入框光标焦点。
2. **统一语义推演图（一图到底，不切视图） + 主链与旁路 RAG 解耦**：全图统一采用 **IBIS 5 类语义卡片流**连续演进，不在写作中途切换图表种类破坏空间记忆；主图谱生成**仅输入当前这篇思考的正文与图谱状态**，历史 RAG 仅在旁路异步检索并以中性参考角标（`📎`）呈现，是否采纳或回滚 100% 由用户自主决定。
3. **输入零掉帧、全图零乱跳**：打字与中文输入法组合（`isComposing`）期间主线程零重排；图谱更新采用 **`@xyflow/react` + `d3-hierarchy` 坐标弹簧插值 + `Motion v12` 微交互**，对已存在与已手动微调的卡片实施坐标锚定，彻底杜绝每次更新全图重新洗牌。
4. **断网离线一键可复现**：全部推理与检索通过本地自建 SGLang 服务与本地 SQLite/CPU 向量完成，零外部商业 API 依赖，适配大赛官方 **AMD Radeon PRO W7900D（48GB）** 算力环境。

---

## 2. 双模型 SGLang + 旁路离线 RAG 总体架构

### 2.1 双轨并行流水线

```mermaid
flowchart LR
  U["桌面编辑器输入<br/>!isComposing 且停笔 600ms"] --> GATE["决策网关 Qwen3-0.6B<br/>POST :30001/v1/decisions<br/>(单次 Prefill · 0 输出 Token · <30ms)"]
  GATE -->|"should_update = no"| SKIP["静默跳过 · 保持当前图谱静止"]

  subgraph 主思考轨["主思考轨（流式增量 · 零干扰）"]
    direction LR
    PULSE["SSE 帧 #1: gate_ack (<30ms)<br/>顶栏感知脉冲 + 思考动作/档位胶囊切换"] --> GEN["主生成模型 Qwen4-35B-A3B (:30000)<br/>仅输入当前 Checkpoint 链 + 动态 reasoning_effort<br/>RadixAttention + MTP + NDJSON Graph Ops"]
    GEN --> STREAM["SSE 帧 #2..N: graph_op (每 80-120ms)<br/>逐节点萌发 + SVG 连线生长 + FLIP 阻尼排布"]
    STREAM --> CKPT["SSE 终帧: checkpoint_saved<br/>时间轴落入 Checkpoint #k"]
  end

  subgraph 旁路参考轨["旁路历史参考轨（异步并行 · 仅做参考）"]
    direction LR
    RAG["本地三源混合检索 (0 显存)<br/>SQLite FTS5 + CPU ONNX Embedding"] --> FILTER["0.6B 二次 /v1/decisions 筛选<br/>标注: 相似经验 / 观点演进 / 曾放弃尝试"]
    FILTER --> BADGE["SSE 旁路帧: rag_reference<br/>对应节点静默浮现 📎 参考角标（不触发布局重排）"]
  end

  GATE -->|"should_update = yes"| PULSE
  GATE -.->|"need_rag = yes (并行异步)"| RAG
  BADGE -.->|"可选：用户主动点击「引入当前思考」"| PIN["作为显式参考锚点挂载至当前 Checkpoint"]
  CKPT -.->|"可选：用户审视后主动点击历史节点回退"| ROLL["回退至父 Checkpoint 并分叉<br/>原分支折叠为灰色「已归档分支」<br/>SGLang 命中父节点 KV Cache 零重算"]
```

### 2.2 双模型分工与动态路由规则

1. **前端决策模型（`Qwen/Qwen3-0.6B` @ SGLang `:30001`）**
   - 单次 `POST /v1/decisions` 并行打包 4 个类型化问题（0 Output Token）：
     - `should_update` (`yes_no`)：新增文本是否引入了新的事实、议题、备选方案、利弊论据或转折？（过滤纯措辞微调与未写完半句）
     - `thinking_move` (`choice`)：识别当前思考推进动作——`framing`（界定议题/摆事实约束）/ `branching`（展开备选方案分叉）/ `weighing`（补充支撑或顾虑论据）/ `concluding`（收敛取舍），用于顶栏状态反馈并引导主模型优先生成的卡片语义类型
     - `complexity` (`score`, `1..5` 档)：结合返回的 `label_mass`（置信度总质量）动态决定 `:30000` 主模型请求参数：

       | 判定条件 | 下发 `reasoning_effort` | 采样参数（`Qwen4` 规范） | 适用场景与预期体感 |
       | --- | --- | --- | --- |
       | `score ∈ {1, 2}` 且 `label_mass ≥ 0.80` | `"off"` | `temp=0.7, top_p=0.80, top_k=20, presence_penalty=1.5` | 常规顺延新增 1–2 个节点，首节点 `<200ms` 极速弹出 |
       | `score ∈ {3, 4}` 且 `label_mass ≥ 0.80` | `"low"` | `temp=1.0, top_p=0.95, top_k=20, presence_penalty=0.0` | 出现方案对比或结构归纳，兼顾速度与关系准确度 |
       | `score == 5` 或 `label_mass < 0.80` | `"high"`（复杂兜底可选 `"xhigh"`） | `temp=1.0, top_p=0.95, top_k=20, presence_penalty=0.0` | 多重隐含假设或纠结权衡，深度推演虚线盲点节点 |

       > **硬约束**：`Qwen4` 不存在 `"medium"` 档位，服务端类型定义为 `Literal["off", "low", "high", "xhigh"]`，严禁透传 `"medium"`。
     - `need_rag` (`yes_no`)：当前段落是否涉及经验判断、长期约束或外部资料查询，决定是否唤醒旁路 RAG。

2. **主生成模型（`Qwen4-35B-A3B` @ SGLang `:30000`）与 `RadixAttention` 前缀树对齐**
   - **前缀树缓存（RadixAttention）对齐策略**：Prompt 严格按 Checkpoint 树路径从根到叶追加构造：
     `[固定 System 指令与 Schema] → [ckpt-1 正文增量 + ckpt-1 图谱摘要 (+ 用户显式 Pin 的参考)] → [ckpt-2 正文增量 + ckpt-2 图谱摘要] → [当前未打点增量]`。
   - 旁路未确认的 RAG 结果**绝不写入该 Prompt**；前序已固化的 Checkpoint 块字节永不改写。当用户从 `ckpt-3` 回退到 `ckpt-1` 并分叉写出 `ckpt-2b` 时，请求前缀精确命中 SGLang 显存 Radix Tree 中的 `ckpt-1` 节点，**实现 0 重复 Prefill 的瞬时分支推演**。

### 2.3 大赛算力环境（AMD W7900D 48GB / NVIDIA 通用）启动基线

启动脚本 `scripts/start_local_sglang.sh`（同时保留 `scripts/hackathon_start.sh` 兼容入口）自动探测 GPU 架构（ROCm vs CUDA）与主机可用内存（`free -g`）：

| 环境项 | AMD Radeon PRO W7900D (48GB · 大赛官方卡) | NVIDIA RTX 5090 (32GB) / H100 (80GB) |
| --- | --- | --- |
| **主模型权重推荐** | 首选 `Qwen4-35B-A3B` INT4/AWQ（~21GB 显存，余量充足）；或 `FP8`（收紧上下文至 `16384`） | 32GB 选 `RadixArk/Qwen4-35B-A3B-NVFP4`；80GB 选 `FP8` |
| **主模型 `:30000` 参数** | 去掉 `--qsa-indexer-dtype` 与 `flashinfer`；`--speculative-algorithm EAGLE --speculative-num-steps 3 --speculative-eagle-topk 1 --speculative-num-draft-tokens 4 --mem-fraction-static 0.74 --max-running-requests 8` | 保留 `--qsa-indexer-dtype fp8_e4m3` 与 `flashinfer`；投机选 `NEXTN`（或 5090 `DFLASH` + `bf16` draft KV） |
| **PLE 主机内存保护** | 可用 RAM `< 36GB` 时自动追加 `--ple-offload-backend file`（NVMe 映射，常驻 ~8GB） | 同左；单卡显存 `> 96GB` 时追加 `--no-ple-offload-embedding` |
| **决策模型 `:30001` 参数** | `Qwen/Qwen3-0.6B --tp 1 --context-length 8192 --mem-fraction-static 0.08`（禁开 `--enable-mis` / `--dllm-algorithm` / 自定义 chat template） | 同左（`--mem-fraction-static 0.10~0.12`） |
| **本地 RAG 向量模型** | CPU `onnxruntime` 运行轻量 INT8 中文 Embedding（0 显存占用） | 同左 |

---

## 3. 实时流式生成协议与低延迟体感设计（重点优化一）

为了消除“停笔后干等 1–2 秒才突然蹦出一整张图”的割裂感，将生成链路拆为 **4 阶段毫秒级渐进反馈流（`POST /api/thinking/stream`，`text/event-stream`）**。

### 3.1 端到端感知延迟时间轴（目标体感）

| 时间点 | SSE 事件类型 | 界面即时体感反馈 |
| --- | --- | --- |
| `T + 0ms`（停笔达 `600ms` 且 `!isComposing`） | 客户端发起流式请求（携带递增 `seq` 与 `AbortSignal`） | 图谱面板右上角状态点由静态转为柔和微光预备态 |
| `T + 15~35ms` | `event: gate`（`0.6B` `/v1/decisions` 返回） | 若 `should_update=false` 立即静默收起；若 `true`，顶栏状态胶囊平滑切换思考档位（如 `极速直出 · 因果图`）并掠过一道轻量极光扫光 |
| `T + 120~260ms` | `event: graph_op`（首个节点生成完毕） | 第一个新节点从父节点连线末端平滑萌发（无需等待整轮结束） |
| `T + 260~900ms` | `event: graph_op` × N（逐行流式增量操作） | 实线节点、连线与虚线追问盲点按拓扑顺序依次生长；实时刷新 `tok/s` 吞吐读数 |
| `T + 200~600ms`（并行独立到达） | `event: rag_hint`（旁路检索完成） | 匹配节点右上角柔和淡入 `📎` 参考角标，底栏计数 `+1`，不抖动任何节点位置 |
| `T + 结束` | `event: checkpoint`（满足里程碑阈值时落库） | 顶部 Checkpoint 分支轨向右长出一枚新圆点并轻弹定格 |

### 3.2 统一语义推演图（IBIS 卡片流）与增量操作流（Streaming NDJSON Graph Ops）

图谱形态固定为 **统一语义推演图（IBIS 卡片流）**，全程不切换图表种类，与 Pensieve 既有的判断与个人数据集模型（问题 / 约束 / 选项 / 证据 / 未知项）1:1 同构。全图仅包含 **5 类语义卡片**：

| 卡片 `kind` | 视觉标识 | 语义定位 | 排布行为 |
| --- | --- | --- | --- |
| `issue` | 🎯 靛蓝左侧色条 | 核心议题 / 当前思考目标 | 作为推演树/子树的顶层汇聚锚点 |
| `fact` | 📌 中性灰青色条 | 客观事实 / 硬性前提与约束 | 连接至受其约束的议题或方案，强绑定正文原文切片 |
| `option` | 🔀 青碧色条 | 备选方案 / 可能路径 | 同一议题下的多个 `option` 自动**横向并排分叉**以便直观比对 |
| `pro` / `con` | ⚖️ 翠绿（支撑）/ 琥珀（顾虑） | 支持某方案的理由或潜在风险代价 | 纵向挂载于对应 `option` 或 `issue` 下方 |
| `ghost_question` | 💭 半透明虚线框 | AI 识别的待思考盲点（全局最多保留 2 张） | 轻挂在推演末端；点击飞入左侧编辑器光标处化为第一人称句式骨架 |

主模型通过结构化约束按行输出**原子图谱操作（每行一个独立闭合 JSON 对象）**，后端边读 SGLang Token 流边逐行校验并立刻向前端推送 `graph_op`：

```jsonc
{"op": "upsert_node", "id": "n1", "kind": "issue", "label": "7天赛期内如何做出高体感的实时思考工具？", "parent_id": null, "evidence": {"start": 0, "end": 26, "quote": "黑客松只有七天，想把实时思考图谱的体感做透"}}
{"op": "upsert_node", "id": "n2", "kind": "option", "label": "方案 B：0.6B 门控 + 35B 流式增量卡片", "parent_id": "n1", "evidence": {"start": 42, "end": 68, "quote": "用小模型做零输出门控，大模型流式出增量卡片"}}
{"op": "upsert_edge", "id": "e1_2", "from": "n1", "to": "n2", "relation": "备选路径"}
{"op": "upsert_node", "id": "n3", "kind": "pro", "label": "命中 RadixAttention 前缀树，回退 Checkpoint 零重算", "parent_id": "n2", "evidence": {"start": 70, "end": 101, "quote": "回退检查点时还能直接命中前缀缓存"}}
{"op": "upsert_node", "id": "g1", "kind": "ghost_question", "label": "待思考：用户在流式出图中途继续打字如何平滑抢占？", "parent_id": "n2", "insert_skeleton": "关于流式生成中途继续输入的情况，我打算这样处理：……"}
```

- **原文证据强校验**：后端与前端复用 `JudgmentAnimation.tsx` 同款的 Unicode Code Point 切片核对（`raw.slice(start, end) === quote`）；切片失配时仅降级隐藏定位高亮，绝不抛错中断图谱渲染。

### 3.3 输入优先与流式竞态围栏

- **IME 绝对保护**：监听 `compositionstart` / `compositionend`，拼音选词期间严禁触发请求、严禁触碰编辑器 DOM。
- **续写即让路（Graceful Preemption）**：若流式生长中途用户继续敲击键盘：
  1. 立即 `abort()` 当前在飞 SSE 请求，释放 `:30000` 生成槽位（避免在 `--max-running-requests 8` 下堆积废请求）；
  2. **保留已完整渲染到画布上的合法节点**（不回退闪烁成空白），将其作为下一轮停笔的起始图谱状态平滑续接；
  3. 所有响应严格校验递增序号 `seq === latestSeq.current`，迟到包一律丢弃。

---

## 4. 交互动效、可延展布局与桌面视觉规范（重点优化二）

前端动效与画布技术栈确定为 **`Motion v12`（`motion/react`）+ `@xyflow/react` + `d3-hierarchy` 坐标弹簧插值**（仅新增此 3 个纯前端静态依赖，编入 `frontend/dist` 后离线零外网请求、符合零显式 `any` 门禁）：

- **职责严格分离（规避画布缩放矩阵冲突）**：
  1. **`@xyflow/react` 管画布视口与连线**：负责触控板双指无级缩放、拖拽平移、平滑贝塞尔连线（`BezierEdge`）与镜头平滑追踪（`fitView`），**不在自定义节点外框上直接开启 `Motion layout` CSS FLIP**（避免与画布缩放 `transform` 矩阵打架）；
  2. **坐标阻尼插值管节点与连线平滑位移**：目标坐标变更时，由 `requestAnimationFrame` 物理阻尼插值器逐帧推进 `node.position: { x, y }`，确保连线锚点与卡片每一帧严丝合缝同步摆动；
  3. **`Motion v12` 管卡片内部进退场与外围 UI 变形**：负责节点初生缩放淡入、`AnimatePresence` 回退折叠收缩、`📎` 历史角标弹出、以及顶栏思考档位胶囊与 Checkpoint 时间轴的 `layoutId` 共享滑块过渡。

### 4.1 桌面工作区分栏布局与可插拔生长方向

- **三段弹性工作区**：在 [DesktopWorkspace.tsx](../../frontend/src/desktop/DesktopWorkspace.tsx) 写作模式下构成 `[可收起左导航栏] + [中央高可读性正文编辑区] + [右侧可调宽「思考图谱」玻璃面板]`（快捷键 `Cmd/Ctrl+\` 一键开关右侧图谱栏）。
- **首版自上而下（Top-to-Bottom）+ 预留点状放射状（Radial）扩展口**：
  - **首版默认 `vertical`（自上而下纵向推演流）**：顺应桌面右侧窄高竖向分栏（宽 `~420px`、高 `800px+`）与左侧文章自上而下的阅读视线；父子推演纵向向下生长，同级备选方案（`option`）横向并排展开对比。
  - **可插拔布局策略接口（`LayoutMode = 'vertical' | 'radial'`）**：布局层统一基于 `d3-hierarchy` 树结构封装 `computeTargetPositions(graph, mode, pinnedPositions)`。首版实现笛卡尔纵向树 `d3.tree().nodeSize([w, h])`；后续扩展**点状放射状布局**时，仅需在同一接口下切换极坐标映射 `d3.tree().size([2 * Math.PI, radius])`（`(θ, r) → (r·cosθ, r·sinθ)`），后端协议与节点组件零改动，且坐标插值器可直接驱动画布从纵向树丝滑变形展开为放射星图。
- **仅允许手动拖拽微调卡片位置（`pinnedPositions` 锚定保护）**：
  - 用户可在画布上直接拖拽任意卡片微调构图，卡片记录 `pinned: true` 与用户设定坐标（随 `Checkpoint` 的 `graph_json` 一起持久化；双击卡片位置锁图标可恢复自动排版）。
  - **增量不回弹保证**：后续流式新增节点重算布局时，所有 `pinned: true` 的卡片**保持用户微调后的绝对坐标纹丝不动**；新长出的子节点自动以父卡片当前的实际坐标为基准向下偏移萌发。
- **专注模式（`Cmd/Ctrl+Shift+F`）协同**：支持「纯文本专注」与「写作+图谱双栏专注」（收起左侧目录栏，仅留正文与思考图谱并排居中，背景 Aurora 粒子按既有规则静止）。
- **视觉克制**：右侧面板沿用轻量毛玻璃顶栏与高对比度节点实底卡片，**不在每个图谱节点上叠加嵌套 `backdrop-filter`**，确保 50+ 节点同屏缩放平移与拖拽微调时满帧 60/120fps。

### 4.2 核心动效分镜表

| 交互场景 | 动效实现机制 | 时长与物理参数 | 体感目的 |
| --- | --- | --- | --- |
| **1. 决策门控唤醒** | `Motion` `layoutId` 滑块在顶栏状态胶囊间弹性滑动，附带微光扫过 | `spring(stiffness: 420, damping: 34)` | 停笔 30ms 内立刻告知“AI 已感知当前思考动作”，消除等待空白 |
| **2. 新卡片流式萌发** | ① 连线 SVG `stroke-dashoffset` 从父卡片底部锚点向目标位生长；<br/>② 卡片内部 `<motion.div>` 从 `scale(0.92) + translateY(-8px) + opacity: 0` 弹性浮现 | 连线 `180ms`；卡片 `spring(stiffness: 380, damping: 28)`（延迟 `50ms`） | 呈现“顺着刚才那句话自然长出一个新念头”的有机生长感 |
| **3. 既有未锁定卡片腾位** | `rAF` 阻尼速度继承插值器推进 `XYFlow` `node.position`（已手动拖拽微调的卡片固定不动），连线实时随动 | 阻尼时间常数 `τ ≈ 75ms`（约 `260ms` 收敛，中途来新帧保留瞬时速度平滑转向） | 高频流式连发时零顿挫、零瞬移，保护用户亲手微调过的卡片位置 |
| **4. 虚线盲点卡飞入补全** | 点击 `💭` 虚线卡时测量卡片与左侧光标 `DOMRect`，沿平滑轨迹飞向编辑器插入点，落地插入第一人称句式骨架并柔光渐隐 600ms | `240ms`, `cubic-bezier(0.22, 1, 0.36, 1)` | 让“采纳 AI 追问”具有从图谱落回纸面的空间连续性，且支持一键撤销 |
| **5. 原文 ↔ 卡片双向微光定位** | 悬停/点击卡片 → 左侧正文对应句子左侧浮现柔和指示竖条与微光底衬；光标停在某段正文 → 对应卡片外圈亮起微弱呼吸描边 | `160ms`, `ease-out` | 建立文字与推演卡的即时空间映射，完全不抢夺 `<textarea>` 焦点 |
| **6. 旁路历史参考（`📎`）浮现** | 卡片右上角 `📎` 徽标通过 `Motion` 缩放淡入（`scale(0.8) → 1`）；悬停展开中性历史对照浮层，移开即收 | `180ms`, `ease-out` | 做到“余光可见、心流不断、按需查阅” |
| **7. Checkpoint 悬停对比与回滚分叉** | ① **悬停历史圆点**：将被回退的后续节点降至 `opacity: 0.3` 并显露虚线预览；<br/>② **确认回滚分叉**：`AnimatePresence` + `layoutId` 将被放弃子树平滑收拢变形为灰色「已归档分支胶囊」，视口 `fitView({ duration: 420 })` 平滑回焦父节点 | 预览 `140ms`；回滚收拢 `spring(stiffness: 340, damping: 30)` | 赋予时间倒流与保留实验记录的掌控感，不产生“删丢了心血”的恐惧 |

### 4.3 无障碍与性能降级红线

- **`prefers-reduced-motion: reduce`**：禁用位移、缩放、连线生长和呼吸光效，所有节点更新、回滚与定位均降级为 `120ms` 纯透明度变化或瞬时切换（`scrollIntoView({ behavior: 'instant' })`）。
- **窗口失焦 / 隐藏暂停**：复用 `DesktopWorkspace` 的 `data-active={active}` 状态，窗口失焦或最小化时暂停所有装饰性微光与过渡动画，零后台 GPU 空转。

---

## 5. 数据契约与模块改动边界

### 5.1 SQLite 新增表（`server/migrations.py` 迁移 `18` + `server/backup.py` 备份 `v10`）

不改动既有 `diaries`、`dataset_items`、`judgment_cases` 表结构，在 `MIGRATIONS` 末尾（当前最高为 `17`）新增迁移 `18` 建表 `thought_checkpoints`，并在 `server/backup.py` 升级完整备份至 `VERSION = 10`（保留 `v2–v9` 旧备份恢复兼容）：

```sql
CREATE TABLE IF NOT EXISTS thought_checkpoints (
    ckpt_id TEXT PRIMARY KEY,
    diary_id TEXT NOT NULL,
    parent_ckpt_id TEXT REFERENCES thought_checkpoints(ckpt_id),
    branch_name TEXT NOT NULL DEFAULT 'main',
    status TEXT NOT NULL DEFAULT 'active', -- 'active' | 'archived'（用户回退后保留为已归档分支）
    diary_body_snapshot TEXT NOT NULL,
    graph_json TEXT NOT NULL,              -- 完整节点与边状态 JSON
    pinned_rag_json TEXT NOT NULL DEFAULT '[]', -- 仅存用户显式点击「引入」的历史参考 ID 与快照
    archive_note TEXT,                     -- 用户回退时可选记录的放弃原因（仅作本篇与未来参考）
    metrics_json TEXT NOT NULL DEFAULT '{}',    -- 记录当步 gate_ms / effort / tok_per_sec / cache_hit
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thought_ckpts_diary ON thought_checkpoints(diary_id, created_at);
```

### 5.2 旁路离线 RAG 扩展（`server/memory/adapter.py`）

- 保持既有 `SQLiteMemoryAdapter` 的核心安全保证：**每条召回结果回查 SQLite 主表状态**（已撤回、已失效或非 `approved` 的条目一律剔除）。
- 新增 `SidecarHistoryRetriever`（只读查询，不写业务表）：
  1. 混合检索三类本地数据：`dataset_items`（已确认事实/偏好/判断及事后结果）、`diary_revisions`（非当天的历史日记定稿段落）、`inbox`（已确认收集的参考资料文本）；
  2. CPU 向量粗排（本地离线 ONNX INT8 模型；若未放置向量权重则自动无缝退化为 SQLite FTS5 / 2-gram 关键词检索，确保任何环境下零报错可运行）；
  3. 调用 `:30001/v1/decisions` 对 Top-5 候选并行打相关性分与关系分类（`similar_case` 相似经历 / `view_shift` 与过往观点不同 / `archived_attempt` 曾归档的尝试），仅保留高置信度（`≤ 2` 条）推送到前端旁路角标。

### 5.3 新增后端路由（`server/plugins/thinking.py`，注册为 `PensieveModule`）

| 路由 | 方法 | 用途 |
| --- | --- | --- |
| `/api/thinking/stream` | `POST` (SSE) | 接收当前 `diary_id`、`parent_ckpt_id`、正文与当前图谱；并行驱动 `:30001` 门控、`:30000` 增量图谱流与旁路 RAG 微提示 |
| `/api/thinking/checkpoints` | `GET` / `POST` | 获取某篇日记的完整 Checkpoint 分支树；或用户按快捷键（`Cmd/Ctrl+Shift+S`）手动打一个里程碑 Checkpoint |
| `/api/thinking/rollback` | `POST` | 将当前活动指针回退至指定 `ckpt_id`，把被回退子链状态标为 `archived`（不物理删除），返回恢复后的正文与图谱 |
| `/api/thinking/pin-reference` | `POST` | 仅当用户主动点击某条旁路历史参考的「引入当前思考」时，将其写入当前 `Checkpoint` 的 `pinned_rag_json` |

---

## 6. 分阶段实施与验收计划（M1–M4）

按「每次只推进一个可验收结果」原则拆为 4 个阶段：

1. **M1：SGLang 双引擎客户端与流式图谱协议底座（后端 + 单测）**
   - 实现 `thought_checkpoints` 表迁移、`/v1/decisions` 门控客户端、`Qwen4` 动态档位路由、流式 NDJSON Graph Ops 解析器与本地离线旁路检索器（附带本地 Mock SGLang 双端口夹具，保证无 GPU 开发机也能跑通全套 `pytest`）。
2. **M2：桌面端同步思考图谱画布与 60fps 动效（前端桌面工作区）**
   - 实现写作页右侧可折叠图谱面板、父锚定增量布局、FLIP 位移与连线生长动效、原文↔节点双向微光定位、虚线盲点飞入补全、以及顶栏实时性能遥测条（`0.6B 门控 ms · 思考档位 · MTP tok/s`）。
3. **M3：Checkpoint 分支时间轴、悬停预览回滚与旁路 `📎` 历史参考卡**
   - 实现顶部交互分支轨、悬停半透明差异预览、一键回退折叠为「已归档分支胶囊」、旁路历史参考浮层与可选「引入当前思考」，以及桌面端「模型设置」双端口配置支持。
4. **M4：大赛 AMD W7900D 离线一键启动脚本与端到端性能/体感验收**
   - 交付 `scripts/hackathon_start.sh`（自动识别 ROCm/CUDA 与 Host RAM 保护参数，断网一键拉起 `:30000` + `:30001` + `:8095`），补齐 Electron 冒烟测试、无障碍降级测试与 90 秒演示脚本。

### 验收门槛

- **延迟与流畅度**：`:30001` 门控阶段首帧反馈 `< 50ms`；打字与中文拼音组合期间编辑器零丢字、零失焦；新增节点时既有节点不发生无过渡瞬移，动画全程仅触发合成层（`transform` / `opacity` / `stroke-dashoffset`）。
- **零干扰验证**：旁路 RAG 慢响应、无命中或报错时，主思考图谱生成与 Checkpoint 保存完全不受影响；未经用户点击确认，主模型请求载荷中不含任何历史 RAG 文本。
- **离线复现验证**：在拔除公网访问的环境中执行一键脚本，可完整走通「边写边长出图谱 → 浮现过往参考角标 → 手动/自动保存 Checkpoint → 悬停预览并一键回滚分叉」。
