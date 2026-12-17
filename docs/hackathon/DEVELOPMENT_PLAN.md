# Pensieve × Build on SGLang 2027 开发与分级测试推进计划

- **制定日期**：2026-12-16
- **覆盖周期**：赛前备战期（`2026-12-17` – `2027-01-10`）与正式赛期（`2027-01-11` – `2027-01-15`）
- **关联文档**：[黑客松开源基线与离线评测指南](BUILD_ON_SGLANG_2027.md)、[个人数据集与 0.6B 认知网关微调闭环 Spec](../architecture/personal-routing-dataset-loop.md)、[实时辅助思考图谱 Spec](../architecture/realtime-thinking-graph.md)、[节点发散与文献源深挖 Spec](../architecture/node-divergent-thinking-graph.md)

---

## 1. 三阵地算力分工与额度预算

将本地开发机、云端大显存演练实例（总预算 `2,500 Compute Units`，约合 `160–250` 小时 A100/G4 时长）与赛场 AMD W7900D 按各自比较优势严格分工，**赛前云端演练总预算控制在 `110–150 CU`（`< 7%` 总额度）**，预留 `> 2,300 CU` 作为大规模对比验证与应急缓冲：

| 演练阵地 | 硬件规格与成本 | 核心承担职责 | 跨平台迁移边界（能平移 vs 不浪费精力） |
| :--- | :--- | :--- | :--- |
| **阵地 1：本地开发机 + WSL2 4070S** | 12GB 显存 · `0 CU` | 日常全天候开发、桌面端 60fps 动效打磨、离线断网排雷、`0.6B + 4B` 协议联调、压测与 Profiler 抓包脚本预演、每日真实写作攒个人数据集 | **100% 平移**：前后端代码、SQLite 迁移/备份、断网脚本逻辑、压测/抓包工具链、本人真实软标签数据集 |
| **阵地 2：Google Colab 大显存实例** | A100 (40/80GB, ~11–15 CU/h) / G4 (96GB, ~10 CU/h) / L4 | 模拟 48GB + Triton 路径摸底 `35B / 27B` INT4 真模型、跑 `sgl-eval` 千题精度、寻优 EAGLE 投机步数、抓 XGrammar 调度火焰图去 CPU 空泡、定标 `0.6B` 混训热重载脚本 | **100% 平移**：模型出图质量、`sgl-eval` 量化精度、EAGLE 接受率、Python 调度去空泡补丁、`.safetensors` 微调权重。<br/>**禁止耗费精力**：不调优 FlashInfer / FA3 / FP8 / NVFP4 等 NVIDIA 专属算子（W7900D 不可用） |
| **阵地 3：赛场 AMD W7900D** | 48GB 显存 ROCm (`gfx1100`) · `01.11–01.15` 赛期独占 | 切换官方 ROCm 镜像、验证 RDNA3 专属 `@triton.autotune` 分块参数、联调 W7900D 后台零停机 90s 微调 `:30001` 热重载进化舱、最终拔网线纯净打包与演示 | 专注最后 10% 与 RDNA3 硬件强相关的算子分块调优及赛期增量特性闭环 |

### Colab 省额度与防空烧 SOP
1. **代码与脚本本地全绿再开卡**：任何压测、抓包或微调脚本未在本地单测和 WSL2 4070S 跑通前，严禁启动 Colab GPU Runtime。
2. **Drive 持久化 + `/content` 本地盘加载**：首次下载的 ~20GB INT4 主模型权重存入 Google Drive 固定目录；每次新开实例先高速拷入 `/content/models/` 本地 NVMe 再启动 SGLang（避免跨网络挂载反复卡死拖长计费时间）。
3. **自动化执行与用完即焚**：优先使用命令行自动化（`colab` CLI）同步任务包与拉回评测产物；每次实验结束立即执行 `Disconnect and delete runtime` 彻底销毁实例，杜绝空闲挂机按分钟扣费。

---

## 2. 四阶段开发与演练排期（2026.12.17 – 2027.01.15）

```mermaid
flowchart LR
  S1["阶段一 (12.17–12.23)<br/>本地 + 4070S · 0 CU<br/>落地 S1+S2 伴随采集<br/>开启 3 周真实写作攒数"] --> S2["阶段二 (12.24–12.29)<br/>WSL2 4070S · 0 CU<br/>科目 1：离线闭环排雷<br/>固化压测与火焰图脚本"]
  S2 --> S3["阶段三 (12.30–01.08)<br/>Colab 大卡 · 110–150 CU<br/>科目 2/3/4：35B 定标<br/>EAGLE 去空泡 + 0.6B 微调"]
  S3 --> S4["阶段四 (01.09–01.15)<br/>基线封版 + W7900D 决战<br/>RDNA3 Triton 分块调优<br/>现场热重载进化舱演示"]
```

### 阶段一：落地伴随式个人数据集采集闭环并启动真实攒数（`12.17 – 12.23` · `0 CU`）

> **为什么排在第一周**：真实个人认知偏好（尤其是跨周的 `view_shift` 观点演进与个人高频技术议题敏感度）无法在赛期 5 天凭空编造。第一周上线采集器，即可获得连续 3 周的真实日常思考样本沉淀。

- [x] **完成 Spec S1（后端底座与合流导出）**：
  - 抽取 [thinking_graph.py](../../server/thinking_graph.py) 中 `:30001` 门控与旁路参考筛选问题为训推共享常量；
  - 新增 SQLite 迁移 `22`（`thinking_routing_cases`）与 [backup.py](../../server/backup.py) 完整备份 `v14`（兼容 `v2–v13` 恢复）；
  - 实现通道 A/B 软概率计算、防外部 `source` 文献污染校验、删废卡 30s 交互自抵消与弱模型/批量防呆（`generator_model` + `retract-prune` + `prune_resolution`）、幂等 `dedup_key` 暂存、以及与已授权 `JudgmentCase` 按 `group_id = diary-{id}` 合流导出 `agentjev_cases.jsonl`；
  - 同步 `npm run api --prefix frontend` 与 [test_mobile_sync_write_coverage.py](../../tests/test_mobile_sync_write_coverage.py) 路由分类。
- [x] **完成 Spec S2（前端画布伴随采样与校准抽屉）**：
  - 接入轮盘删废卡（3s 正文保留校验 + 30s 新建/改卡/重生成自动自抵消 → `should_update=false`）、轮盘深挖/反例挑战（→ `complexity` + `thinking_move`）、`📎` 旁路浮层引入/关系胶囊切换/忽略（→ `need_rag` + `rel` + `tag`）、检查点回退对比与 IBIS 多方案 4 档软倾向滑块；
  - 在整理面板接入「按网关纠偏幅度降序置顶」、弱模型来源标识与删废卡默认不参与一键全选二选一（「确实不用出卡」vs「只是模型写差了」），以及「一键批量审核 + 独立**训练授权**」开关。
- [x] **完成双轨开源云端 API 自适配与自适应防抖（`c9806ce`）**：
  - 在 [thinking_graph.py](../../server/thinking_graph.py) 实现 `classify_llm_dialect`（本地 `qwen4_sglang`/`qwen3_sglang` 零变化，公网 `openai_cloud` 自动剔除 `top_k`、`presence_penalty=1.5` 与非标 `"off"/"xhigh"`）、进程级 `json_schema` 能力记忆（1 RTT）、三级 400/422 降级、纯云端 0ms 短路 `:30001` 与单端口断连 30s 冷却；
  - 扩展 `/api/thinking/capabilities` 下发 `runtime_mode / gate_mode / primary_is_local / recommended_debounce_ms`（`PENSIEVE_OFFLINE=1` 物理锁死 `local_sglang`），前端 [debounce.ts](../../frontend/src/features/thinking/debounce.ts) 在纯云端态自动放宽至 `1200ms / 2000ms` 并节流 `< 4` 字碎包，桌面端提供三模式一键预设并净化残留环境变量；
  - 在 [routing_dataset.py](../../server/routing_dataset.py) 对 `gate_prediction.fallback=True` 样本回归默认纠偏分 `0.50`，保障无独显 Mac 日常采集的真人 `gold` 软标签也可无污染合流进入 `0.6B` 微调闭环。
- [ ] **启动每日真实使用攒数（`12.17 – 01.10` 持续进行）**：
  - 每日使用桌面端进行真实技术方案推演与日常复盘（主力 `4070S` 用混合态，便携 Mac 用纯云端态），开赛前积累 **`200+` 条**经本人确认与训练授权的三题型软标签样本（覆盖至少 `15+` 个独立日记来源组；`12.24` 达 `60+`，`01.02` 达 `140+` 进 Colab 专场 3C）。

---

### 阶段二：本地 4070S 离线排雷、压测与火焰图预演（`12.24 – 12.29` · `0 CU` · 实战科目 1）

- [x] **科目 1A：WSL2 4070S 断网离线全链路排雷**：
  - 加固 [setup_wsl_4070s.sh](../../scripts/setup_wsl_4070s.sh)（默认 `PENSIEVE_MAIN_MEM_FRACTION=0.62`、`--noproxy '*'`、`trust_env=False` 与 `[验证 4/5]` 离线 `/capture` + `/submit` 闭环验收）与 [start_local_sglang.sh](../../scripts/start_local_sglang.sh)（`--noproxy '*'`、`--enable-cache-report`、`--admin-api-key`、`SGLANG_TORCH_PROFILER_DIR`）；
  - 调顺 [agent_runtime.py](../../server/agent_runtime.py)、[runtime.mjs](../../agent-runtime/runtime.mjs)、[processing.py](../../server/judgments/processing.py)、[questions.py](../../server/questions.py)、[diary.py](../../server/plugins/diary.py) 在本地 Qwen3/Qwen4 模型下的思考参数适配、`<think>`/围栏 JSON 容错、内网/离线代理绕过与超时边界，在 4070S `Qwen3-4B-FP8` + `PENSIEVE_OFFLINE=1` 下实测全通（`/capture` 拆解由 7.1s 降至 2.2s）。
- [x] **科目 1B：固化压测回放集与 PyTorch Profiler 抓包工具**：
  - 固化 40 条无隐私多分支思考图谱回放集 [thinking_benchmark_replay.jsonl](../../seed/thinking_benchmark_replay.jsonl)（生成器 [build_thinking_benchmark_replay.py](../../tools/build_thinking_benchmark_replay.py)，覆盖首次建图、Checkpoint 回退命中 RadixAttention、多主题切换、删减对账与旁路检索）；
  - 落地 [benchmark_thinking_sglang.py](../../tools/benchmark_thinking_sglang.py) 与 [benchmark_sglang_profile.sh](../../scripts/benchmark_sglang_profile.sh)，在 4070S 上实测跑通双端口回放压测（XGrammar JSON 100% 合规）、`sglang.benchmark.serving --dataset-name openai` 离线驱动与 PyTorch 2.14 Chrome/Perfetto Trace CPU 空泡判读器（并补齐 SGLang 1.0 `--admin-api-key` 透传）。
- [x] **科目 1C：完成 Spec S3 微调与热重载脚本的本地 CPU/Mock 闭环**：
  - 预置 240 条免联网通用锚定基线集 [gateway_anchor_cases.jsonl](../../data/seed/gateway_anchor_cases.jsonl)（生成器 [build_gateway_anchor_seed.py](../../tools/build_gateway_anchor_seed.py)）；
  - 实现 [finetune_decision_gateway.py](../../tools/finetune_decision_gateway.py)（含零 `peft` 依赖内置纯 PyTorch LoRA + `merge_and_unload` safetensors 导出与纯 Python `toy` 闭环后端）、进化舱后端服务 [gateway_tuning.py](../../server/gateway_tuning.py) 与前端组件 [GatewayTuningCard.tsx](../../frontend/src/features/dataset/GatewayTuningCard.tsx)，在本地 `pytest` 与 4070S 真 PyTorch 2.14 环境均跑通全闭环。

---

### 阶段三：Colab 大显存实例三大定标战役（`12.30 – 01.08` · 预计 `110–150 CU`）

分 3 个独立专场集中开卡，每次带着阶段二验证好的脚本上去直接出数据：

- [ ] **专场 3A（科目 2 · 预计 `40–60 CU` · A100 40/80GB 或 G4 96GB）：48GB + Triton 模拟环境主模型选型**
  - 下载 `Qwen4-35B-A3B` 与 `DaisyRose-27B` 的 INT4（AWQ/GPTQ）权重并归档至 Google Drive；
  - 启动时通过 `--mem-fraction-static` 将总显存严格限制在 `48GB` 以内，并显式附加 `--attention-backend triton --disable-cuda-graph` 模拟赛场 W7900D 执行路径；
  - 同场完成两项硬指标对比并**定死唯一参赛主模型**：
    1. `sgl-eval` 1000 题量化精度基线分；
    2. Pensieve 真实请求集下的 XGrammar JSON Schema 100% 合规率、节点提炼质量与首节点 TTFT。
- [ ] **专场 3B（科目 3 · 预计 `30–50 CU` · A100）：EAGLE 投机参数寻优与 Python 调度去空泡**
  - 基于选定的主模型压测对比不同 EAGLE 投机配置（如 `steps=3, topk=1, draft_tokens=4` vs `steps=4, topk=1, draft_tokens=6`）在 Pensieve 结构化 JSON 输出下的草稿接受率与端到端 tok/s；
  - 抓取并发开启 `XGrammar` + `:30001/v1/decisions` 时的 Trace 火焰图，排查 SGLang Python 调度层阻塞 GPU 的 CPU 空泡，形成与显卡品牌无关的调度优化方案。
- [ ] **专场 3C（科目 4 · 预计 `20–40 CU` · Colab L4 或 A100）：跑通 `0.6B` 个人数据微调与热重载飞轮**
  - 使用阶段一积攒的真实个人判断与路由导出包 + `3:1` 通用锚定集，在 Colab 实测 `tools/finetune_decision_gateway.py`；
  - 验证 10 分钟内全自动走完「防泄漏切分 → 软交叉熵微调 `Qwen3-0.6B` → `calibration` 温度校准 → 热加载回 `:30001/v1/decisions` → 输出微调前后 `label_mass` 校准度与个人议题路由翻转报告」；
  - 将验证通过的 `.safetensors` 产物结构与超参（学习率、步数、混训比、温度系数范围）锁定为赛期默认配方。

---

### 阶段四：赛前合规封版与 W7900D 赛场 5 天决战（`01.09 – 01.15`）

#### 赛前封版（`01.09 – 01.10` · `0 CU`）
- [ ] **开源基线与隐私审计**：核对 `git status` / `git diff`（确保零私密配置、零个人数据库、零本机路径入库），封版赛前公开基线 Tag 并如实更新 [BUILD_ON_SGLANG_2027.md](BUILD_ON_SGLANG_2027.md) 第 1 节基线能力表，确保赛期 `git diff <baseline>..HEAD` 清晰透明。

#### 赛场 W7900D (48GB ROCm) 5 天冲刺（`01.11 – 01.15`）
- [ ] **Day 1 (`01.11`) · ROCm 真卡首航与基线复核**：切换官方 ROCm 统一镜像，用 `./scripts/hackathon_start.sh` 离线拉起 `:30001 + :30000 + :8095`，跑通首轮 `sgl-eval` 与延迟基线并记录 Day 1 Commit。
- [ ] **Day 2–3 (`01.12 – 01.13`) · RDNA3 (`gfx1100`) 算子调优与调度去空泡**：针对 W7900D 执行 `@triton.autotune` 分块参数寻优，合入阶段三验证的 Python 调度去空泡优化与最优 EAGLE 参数，提交前后火焰图与吞吐/TTFT 量化提升证据。
- [ ] **Day 4 (`01.14`) · W7900D 零停机微调热重载进化舱**：利用 W7900D 剩余 ~8.5GB 显存打通桌面端「一键后台微调 `0.6B`（45–90s）→ `POST :30001/update_weights_from_disk` 零停机热重载（<2s）→ Before/After 个人路由翻转可视化对比卡」。
- [ ] **Day 5 (`01.15`) · 纯净离线复现验收与路演交付**：在全新断网环境完整重跑一键启动与微调闭环，填妥 [BUILD_ON_SGLANG_2027.md](BUILD_ON_SGLANG_2027.md) 第 3 节逐日 Commit 实测对照表，完成 90 秒高密度实测演示录制。

---

## 3. 五级分层测试门禁矩阵

所有迭代严格按以下 L1 → L5 顺序逐级放行，禁止跳过低成本本地测试直接上云端大卡：

| 级别 | 验证层级 | 执行环境与成本 | 必跑命令与通过标准 |
| :--- | :--- | :--- | :--- |
| **L1** | 静态类型、语法与契约一致性 | 本地 Mac (`0 CU`) | `npm run check --prefix frontend`（零显式 `any`）、`npm run api --prefix frontend`、`bash -n scripts/start_local_sglang.sh scripts/hackathon_start.sh scripts/setup_wsl_4070s.sh` |
| **L2** | 单元测试、迁移备份与防泄漏切分 | 本地 Mac (`0 CU`) | `.venv/bin/python -m pytest -q`、`node tests/test-core.mjs`、`node tests/test-framework.mjs`、`npm test --prefix agent-runtime`、`npm test --prefix clients/desktop` |
| **L3** | Mock 双引擎 E2E 与桌面安装包冒烟 | 本地 Mac (`0 CU`) | `npm run build --prefix frontend`、`npm run e2e --prefix frontend`、`node clients/desktop/test/smoke.cjs` |
| **L4** | 真 SGLang 双端口离线联调与抓包 | WSL2 4070S (`0 CU`) | `./scripts/setup_wsl_4070s.sh --skip-download --verify-only`（`PENSIEVE_OFFLINE=1` 下 `:30001` 门控、`:30000` 流式 NDJSON、旁路检索、提取导出全通） |
| **L5** | 大模型量化精度、吞吐火焰图与微调热重载 | Colab A100/G4 (`~130 CU`) → 赛场 W7900D | `sgl-eval` 1000 题精度不退化、`:30001` 首帧 `< 35ms`、微调后 `personal_dev_soft_ce` 下降且 `anchor_dev_soft_ce` 劣化 `<= +0.03`、热重载 `< 2s` |

---

## 4. 三条支线与 GitHub 仓库维护步骤（`2026.12.17 – 2027.01.16`）

为同时兼顾**开源社区开箱即用**与 **Build on SGLang 2027 纯离线冲奖**，仓库采用 **「单长期主干 `main` + 短生命周期特性分支 + 赛期独占分支 `hackathon/sglang-2027`」** 策略，严禁拆分为长期平行的开源分支与比赛分支。

### 4.1 Git 分支与版本标签拓扑

```mermaid
flowchart LR
  V1["v0.1.0 (已发布历史基线)"] --> MAIN["main (唯一长期主干)"]
  MAIN --> B_OSS["短分支 docs/oss-* 或 fix/* (12.18-12.29)"]
  B_OSS --> MAIN
  MAIN --> B_EXP["短分支 exp/sglang-* (12.24-01.08)"]
  B_EXP --> V2["赛前公开封版 Tag: v0.2.0 (01.10)"]
  V2 --> HACK["赛期独占分支 hackathon/sglang-2027 (01.11-01.15)"]
  HACK --> V3["赛后合回 main 并发布 v0.3.0 (01.16)"]
```

- **Tag 不可变纪律**：已发布的 `v0.1.0` 永不移动或覆盖；赛前 `01.10` 打新公开基线 Tag **`v0.2.0`**，确保赛期 `git diff v0.2.0..HEAD` 清晰呈现 `01.11 – 01.15` 全部 W7900D 增量成果。

### 4.2 三条支线职责、冻结节点与越界红线

| 支线 | 周期与精力配比 | GitHub 分支约定 | 核心目标与验收里程碑 | 明确红线（禁止越界） |
| :--- | :--- | :--- | :--- | :--- |
| **支线 A：日常数据飞轮** | `12.17 – 01.10`（每日 15–20 分钟，`0 CU`） | **不改仓库代码**（数据仅留本机 SQLite，严禁入库） | 累计 `200+` 条本人确认且授权训练的三题型软标签样本（`12.24` 达 `60+`，`01.02` 达 `140+`） | 禁止将个人日记、`.db` 或导出训练包提交至 GitHub；不伪造个人样本 |
| **支线 B：开源易用性收口** | `12.17 – 12.21` 收口；`12.30` 起**功能冻结**；`01.09 – 01.10` 封版 | `docs/oss-*`、`fix/*` 短分支 PR 合入 `main`，合并即删分支 | 完成真机双模冒烟（Mac 云 API + 4070S 零退化）、补全文档与 `v0.2.0` Release Notes | `12.30` 后不再新增云端特性，不逐家内卷各商业厂商私有协议参数 |
| **支线 C：SGLang 性能冲奖** | `12.24 – 01.08` 演练定标；`01.11 – 01.15` 赛场冲刺 | 赛前用 `exp/sglang-*` 合入 `v0.2.0`；赛期独占 `hackathon/sglang-2027` | 完成 Colab 3A/3B/3C 定标，并在 W7900D 上交付 RDNA3 算子调优、火焰图去空泡与 90s 热重载进化舱 | 赛期 5 天不混入与 SGLang 无关的 UI/云 API 杂项改动；离线评测默认 `PENSIEVE_OFFLINE=1` |

### 4.3 GitHub 仓库分阶段维护操作手册

#### 步骤 1：日常同步与短分支合并（`12.17 – 01.08`）
1. **推送前隐私与 L1–L3 必检**：
   ```bash
   git status -sb
   git diff --stat origin/main..HEAD
   # 确认零 .env / .local / *.db / 本机路径 / 密钥残留，且 L1–L3 门禁全绿后推送：
   git push origin main
   ```
2. **开短分支开发并回合并**：
   ```bash
   # 例：支线 C 合入 Colab 通用去空泡补丁
   git checkout main && git pull --ff-only origin main
   git checkout -b exp/sglang-scheduler-bubble
   # ...编码并通过 L1–L4 门禁，原子提交...
   git push -u origin exp/sglang-scheduler-bubble
   # 在 GitHub 发起 PR（或本地 fast-forward / squash 合入 main），合并后立即删除远端与本地短分支：
   git checkout main && git pull --ff-only origin main
   git branch -d exp/sglang-scheduler-bubble
   git push origin --delete exp/sglang-scheduler-bubble
   ```

#### 步骤 2：赛前公开封版 `v0.2.0`（`01.09 – 01.10`）
1. 在 `main` 上将 [CHANGELOG.md](../../CHANGELOG.md) 中的 `[Unreleased]` 定版为 `[0.2.0] - 2027-01-10`，并同步更新 [BUILD_ON_SGLANG_2027.md](BUILD_ON_SGLANG_2027.md) 第 1 节基线声明表与基线标签。
2. 跑通全量 L1–L4 门禁并完成一次全仓隐私正则扫描。
3. 打附注标签并推送，在 GitHub Releases 创建 `v0.2.0` 公开赛前基线发行版：
   ```bash
   git tag -a v0.2.0 -m "Pensieve v0.2.0 - Dual-Track OSS Release & Pre-Hackathon SGLang Baseline"
   git push origin main --follow-tags
   ```

#### 步骤 3：赛期 5 天独占分支维护（`01.11 – 01.15`）
1. 从 `v0.2.0` 切出赛期独占分支并推送到远端备份：
   ```bash
   git checkout -b hackathon/sglang-2027 v0.2.0
   git push -u origin hackathon/sglang-2027
   ```
2. 每日结束前在 `hackathon/sglang-2027` 提交当日可复现原子 Commit，并将 SHA、改动摘要与实测指标写入 [BUILD_ON_SGLANG_2027.md](BUILD_ON_SGLANG_2027.md) 第 3 节对照表。
3. 路演前在断网环境用评委视角自检完整赛期增量：
   ```bash
   git log v0.2.0..HEAD --oneline
   git diff --stat v0.2.0..HEAD
   ```

#### 步骤 4：赛后回合并与开源迭代重启（`01.16+`）
1. 赛后通过 PR 将 `hackathon/sglang-2027` 合回 `main`（保留清晰的赛期 Commit 历史，不做破坏性 rebase）。
2. 更新 `CHANGELOG.md` 发布 `v0.3.0`，解除支线 B 冻结并恢复社区常规 `feat/*` / `fix/*` PR 接收节奏。
