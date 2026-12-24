# Pensieve 后端架构评审

2026-12-23 · `main` · HEAD `770f030`（v0.2.6）及评审时的工作区

## 结论与排期

**建议保留本地单体和 SQLite，先修复永久清除与两处集成检查。** 在拆分思考流与 Agent 的调用环之前，补齐任务终态、检查点前缀和 Lite 同步的行为测试。 过长文件集中在几个变化频繁的业务入口。最需要控制的是同一条规则由多处决定，例如提取任务有两处负责写成功状态，而索引清理没有接入统一删除入口。单纯按行数分文件会把这些问题带到更多模块里。

| 顺序 | 问题 | 证据 | 首个可验收结果 |
| --- | --- | --- | --- |
| P0 · R01 | 永久清除后派生表仍保留日记正文 | 两种清除模式均复现 | 提交后立即检查索引，正文分块、全文索引和关联向量均无目标行 |
| P1 · R02 | 提取成功却缺少成功事件 | 真实 worker 配合合成提取结果复现 | 有效租约一次终态写入、一次终态事件 |
| P1 · R03 | 更新祖先引用改变已使用的前缀 | 三次 Pin 前后逐字节比较 | 旧链可重放，引用更新仍可见且无重复 |
| P1 · R04 | Lite 同步进度丢失后删除的画板重现 | 临时主库及副库复现 | 失去进度时不静默恢复旧画板 |
| P1 · R05–R06 | Agent 存在导入环，MCP 总结阻塞事件循环 | 独立进程和模拟慢调用复现 | 服务可单独导入，等待模型时其他请求可推进 |
| P1 · R07 | 运行时错误详情穿过多层，重试分类不一致 | 静态调用链 | 对外只传稳定错误，明确可重试原因 |
| P1 · R08 | 布局工具与写入口清单未跟上新增代码 | 18 个现有测试失败 | 维护工具通过已知影子表检查，新增路由有真实写入分类 |
| P1 · R09 | 挂载失败后仍新增文档或画板 | 两次 HTTP 404 后查表复现 | 明确失败留存策略，回滚或返回可重试的部分结果 |
| P2 · R10–R15 | 长文件、重复规则、全量读、资源生命周期与测试盲区 | 全量统计、定向复现和代码审读 | 按下文分批收口，保留外部协议和既有门槛 |

P0 建议作为相关变更发布前的阻断项。P1 优先于大规模搬迁。P2 在修改相应模块时逐步推进。优先级为本次评审建议。本文未修改运行代码。

**阅读路径**　[规模与范围](#范围与计量) · [已定位问题](#优先修复的问题) · [拆分与复用](#结构与规范) · [逐链路核对](#逐链路核对) · [实施与回退](#实施与回退) · [验证记录](#验证记录) · [逐文件清单](#逐文件清单) · [接口索引](#接口索引)

## 范围与计量

- 以工作区可执行源码为准。扫描 `git ls-files -co --exclude-standard server` 中全部 **88 个 Python 文件**，其中 79 个受跟踪、9 个未跟踪。包含尚未提交的 Lite 同步和 Cascade 索引。只检出 HEAD 无法重现全部结论。逐文件清单中标出未跟踪源码。
- 统计使用 Python 3.12 AST，物理行含注释、空行、SQL、提示词和文档字符串。函数从定义行到结束行，含方法和嵌套函数，父子跨度有重叠。静态扫描覆盖每个文件，人工追踪重点放在跨层调用、事务、失败分支与外部入口。下文源码位置按本次工作区记录。
- 读取默认应用的 OpenAPI，得到 **127 个路径、140 个操作**（75 POST、53 GET、7 PUT、4 DELETE、1 PATCH）。静态有 142 个路由装饰器，另两处是互斥的静态页兜底且不进入 OpenAPI。默认加载 12 个插件。未对每个操作分别发起请求。
- 同时核对 Electron 启停、Pi 子进程、CLI 和 MCP 插件副本、双档启动脚本、构建入口、CI、契约与测试。外围模块按后端接口抽查，未对整个客户端、外部依赖或模型做逐行审计。

| 区域 | 文件 | 行 | 主要关注点 |
| --- | ---: | ---: | --- |
| server 根层 | 31 | 25,197 | 图谱、数据库、路由数据集等多类职责并列 |
| sync | 13 | 10,779 | 冻结契约之下的操作分发、快照、详情与回收 |
| plugins | 14 | 8,892 | HTTP、SSE 与业务编排交织 |
| memory 含子目录 | 13 | 3,414 | 记忆、文献、索引和实时状态校验 |
| judgments | 10 | 1,492 | 案例版本、审核、处理与授权 |
| datasets | 3 | 457 | 个人导出准备、构造、发布 |
| pensieve | 4 | 213 | 框架装配与资源释放 |
| **合计** | **88** | **50,444** | **1,381 个函数和方法定义** |

**集中度**　25 个文件至少 500 行，11 个至少 1,000 行，后者共 27,738 行，占 55.0%。6 个至少 2,000 行，共 20,351 行。79 个函数至少 100 行，18 个至少 200 行。最大两个函数是同一接口的外层和内层，统计时不能当作两千行独立实现。

### 当前依赖关系

下图只画主要业务依赖。虚线标出需优先移除的反向调用。SQLite 的事务、同步日志和提交后通知仍应由同一套提交逻辑维护。

```mermaid
flowchart TD
  Shell["Electron 与 Web"] --> App["应用装配与鉴权"]
  App --> Http["写作、审核、导入导出"]
  App --> Think["思考流路由"]
  App --> Agent["Agent 与 MCP 路由"]
  App --> Sync["移动同步"]
  Agent --> AS["Agent 聚合服务"]
  AS -. "调用路由并反解 SSE" .-> Think
  Think --> Graph["图谱规则、模型与检查点"]
  Think --> Memory["记忆与文献检索"]
  Http --> Domain["领域写入与任务"]
  Sync --> Domain
  Domain --> DB["Database 与同步日志"]
  Graph --> DB
  Memory --> DB
  DB --> Bus["提交后通知与事件流"]
```

## 优先修复的问题

### R01 · P0 · 永久清除遗漏派生正文（工作区新增索引）

**位置**　[领域清除入口](../../server/dataset_service.py#L819) → [删除闭包](../../server/db.py#L2711) → [索引建表](../../server/migrations.py#L568)、[日记分块](../../server/memory/index/cascade.py#L334)、[实时状态校验](../../server/memory/tracks/guard.py)。可对照 [收件箱撤销](../../server/inbox.py#L215)。

在临时库创建单篇合成日记和一条修订，调用 `CascadeIndexer.sync_diary_revisions`，再以当前实体版本和确认标记调用 `purge_diary`。两种模式使用独立空库。表中每列单位均为行数。

| 时点 | 修订行 | 含合成标识的索引正文行 | FTS 行 | 守卫允许该修订 |
| --- | ---: | ---: | ---: | --- |
| 清除前 | 1 | 1 | 1 | 是 |
| 完整清除刚提交 | 0 | 1 | 1 | 否 |
| 仅清正文刚提交 | 1 | 1 | 1 | 否 |
| 再次执行日记索引对账 | 完整 0 / 仅正文 1 | 0 | 0 | 否 |

`memory_cascade_units.body_text` 留有可读取的正文。保留无正文审计行的语义与派生正文残留要分开判断。当前守卫阻止该修订进入正常召回，备份也排除了这些运行时表。此次没有生成真实向量，也没有测试文件系统层面的物理擦除。

**改法**　在现有删除事务内复用已经算出的修订、条目与关联记忆身份，按来源批量清理对应分块和 FTS，核验向量外键级联。保留审计和同步墓碑。参照 `CascadeIndexer.delete_source` 的删除顺序，避免逐项新开独立事务。还需防止对账线程先读到旧正文，清除提交后又写回。发布索引前在同一写事务核验源版本和存活状态。升级现有库时安排一次可恢复的派生缓存清理。

**验收**　两种 scope × HTTP 与移动同步入口 × 有无向量。清除后在任何新搜索之前直接查三张派生表，重启再查。并行夹具暂停在读源之后，清除后恢复对账，不得重新写入。保留一篇无关日记作为对照。注入清理失败时主表、索引、日志共同回滚。补入 `test_memory_cascade.py` 和 `test_mobile_sync_purge_operations.py`。

### R02 · P1 · 同一提取任务由两处收尾，成功提示丢失

**位置**　[提交生成 extract](../../server/plugins/writing.py#L410) → [注册处理器](../../server/plugins/writing.py#L68) → [处理器提交](../../server/extract_personal.py#L189) → [Worker 再次收尾](../../server/jobs.py#L121) → [租约检查](../../server/db.py#L1658)。

默认应用注册 `extract` 时未声明 `finalizes=True`。处理器在业务事务中先写 `succeeded` 并释放租约。Worker 再次调用 `finish_job` 时旧租约已失效，返回空，终态事件分支没有执行。临时库使用真实应用注册、真实任务与 EventBus，仅将提取结果替换为 `([], 0)`。一次 `run_once()` 得到数据库 `succeeded`、两次 `finish_job` 调用、历史仅一条 `running`。客户端若依赖事件，可能一直显示处理中，重新读任务快照才能纠正。

**改法**　保留业务结果与成功终态同事务。明确普通、处理器自行收尾、分阶段三种职责，先把 `extract` 的所有返回分支列成表。**不能只改注册标记**。当前来源已过期分支仅返回 `result_ref="stale"`，并且自行收尾类型有不同的最大尝试次数处理。须在有效租约下按现有对外语义完成过期来源，丢租约的旧 worker 不得替新 worker 写或发事件。

**验收**　用默认注册入口覆盖零候选、有候选、来源变化、租约被替换、可重试异常、超过重试上限、提交失败。成功只发一次终态，事件对应同一 `lease_generation`，失败回滚不发成功。保留旧 `diary_extract` 的请求身份和原生判断阶段交接测试。

### R03 · P1 · 显式 Pin 的可编辑状态与历史前缀共用字段

**位置**　[序列化引用](../../server/thinking_graph.py#L2597)、[构造前缀](../../server/thinking_graph.py#L2896)、[更新 Pin](../../server/thinking_graph.py#L3632)、[关系更新测试](../../tests/test_thinking_checkpoints.py#L650)。

创建父 A 和子 B，用 `serialize_prefix_bytes(get_ancestor_chain(db, B))` 比较同一条链。给 A 新增显式引用、改同一引用的关系、重复同一关系，前缀长度依次为 **10,068 → 10,198 → 10,196 → 10,196** 字节。前三个状态内容各异，最后两次完全相同。原因是生成历史消息时读取当前的 `pinned_rag_json`，而 Pin 会原地更新祖先行。已确认引用也可能改变旧分支的重放内容。本次未发现未确认旁路结果自动进入前缀，也未测 GPU 缓存命中率。

**取舍**　现有测试明确要求修改关系不增加重复项。保留可编辑的引用展示和接口响应，将已参与推理的引用快照独立冻结。确认后的变化从下一次实时轮或新检查点生效。先写 Spec 决定何时冻结、旧链没有历史快照时采用什么基线、回退分支如何继承。不可推断旧值或静默重写历史。涉及持久化再追加迁移并同步备份。

**验收**　A → B 已使用后，更新 A 的关系并分叉到 C。旧 B 的逐条消息字节完全相同，C 只带已授权的新内容，重复 Pin 仍幂等。覆盖恢复备份、画像刷新、旁路空结果和知识库仅进入 `LIVE_TURN`。验证序列化字节时比较同一段消息，避免把整个 JSON 数组的结束符当作可追加前缀。

### R04 · P1 · Lite 同步的删除判断依赖库外状态（工作区新增）

**位置**　[启动合入](../../server/desktop.py#L140)、[进度读写](../../server/lite_sync.py#L146)、[扫描和合入](../../server/lite_sync.py#L309)、[画板删除](../../server/thinking_graph.py#L3351)。

用 `LiteBoardStore.save_board` 创建一块合成画板，指定临时状态文件同步一次，主库新增一块画板和一个检查点。主库删除后再次同步，新增数都是 0。仅移除临时目录下的同步进度文件，副库内容保持不变，再同步则两项新增数均为 1。测试覆盖了状态丢失场景，未观察到正常保留进度时复活。

**原因**　文件不存在、读取失败、JSON 破损均按首次同步处理，写入异常可被吞掉。文献入库、画板与检查点提交、节点绑定、JSON 进度落盘分成四步。摘要计数也在事务提交前递增。启动入口没有处理正常返回的 `summary.errors`。此外，进度按画板 ID 归档，跨副库同 ID 是否表示同一对象缺少显式约定。

**改法**　先让写进度失败和部分导入可诊断，计数只在提交后合并。明确首次导入、恢复旧备份、删除后副库确有新增的产品语义。若必须保证删除不复活，把最小消费凭据和删除记录与主库变更同事务持久化，按稳定来源身份和原始对象 ID 去重。JSON 只作可重建进度。旧库没有历史时不要凭空推断删除意图。新增持久业务表需要同步迁移和备份版本。

**验收**　同库重放两次、两库同 ID、状态丢失与损坏、进度写失败、提交后中断、文献绑定失败重试、删除后只有元数据变化及确有新检查点分别测试。断点续传不重复追加、不丢父链、不悄悄恢复旧内容。保留现有 [增量同步测试](../../tests/test_agent_api.py#L690)。

### R05 · P1 · Agent 服务导入环和 SSE 往返

**证据**　在项目根目录独立进程执行 `.venv/bin/python -c "import server.agent_service"`，触发部分初始化模块的 `ImportError`。正常从主应用先导入插件时可以成功，单靠主应用测试会漏掉这个顺序依赖。

1. [agent_service.py:21](../../server/agent_service.py#L21) 导入 `plugins.thinking`，Python 先执行 [plugins/__init__.py:6](../../server/plugins/__init__.py#L6)。
2. 包初始化抢先导入 [agent_api.py:40](../../server/plugins/agent_api.py#L40)，后者又从尚未初始化完成的服务读取异常和函数。
3. [生成](../../server/agent_service.py#L383) 和 [发散](../../server/agent_service.py#L512) 直接调用 FastAPI 路由，传入占位会话参数，再从 `StreamingResponse.body_iterator` 读回文本。[解析器](../../server/agent_service.py#L289) 遇到非法 JSON 会跳过，聚合端先把事件全部收进列表。更改事件格式会同时影响内部业务。

**改法**　先把请求模型、引擎解析和事件定义移出插件包，再让生成与发散服务产出类型明确的异步事件。HTTP 适配器负责 SSE 编码和断连，Agent 适配器直接消费事件并构建结果。模型调用、图更新和自动检查点各只有一个执行者，保留 Agent 独有的保存策略。只做延迟导入能缓解启动顺序，无法消除序列化往返。

**验收**　用两个全新解释器交换导入顺序。给两种入口喂相同的确定性模型流，比对操作顺序、最终图、保存次数、错误和取消行为。SSE 分块、末帧无换行等协议测试保留在 HTTP 层。无需启动真实模型。

### R06 · P1 · MCP 同步总结占用事件循环

**位置**　[异步统一分发](../../server/plugins/agent_api.py#L1596) 在 [总结分支](../../server/plugins/agent_api.py#L1687) 直接调用同步的 [agent_summarize](../../server/plugins/agent_api.py#L709)，经 [summarize_with_runtime](../../server/agent_service.py#L716) 进入 [同步 HTTP 或 subprocess.run](../../server/agent_runtime.py#L114)。模型超时参数为 60 秒，Pi 子进程还有额外的结束等待。

**复现**　直接调用 MCP 分发函数，只把总结服务替换为耗时 150 ms 的同步桩。先启动一个 10 ms 协程计时器并让它开始等待，单次实测约 **155 ms** 才返回。该实验验证阻塞机制，不代表生产 P95。普通同步 HTTP 端点由框架调度，问题在异步函数内直接调用同步函数的路径。

**改法与验收**　短期参照 [收件箱文件提取](../../server/plugins/inbox.py#L73) 将完整同步工作单元移入受限线程池。不要在持有数据库锁时等待线程。后续按工具注册执行方式和超时，统一 HTTP 与 MCP 的授权策略。测试用事件闩锁让慢模型停住，确认健康探测、其他 SSE 心跳在释放闩锁前能推进。取消、超时和失败不应留下重复画板。同步线程被取消等待后仍可能继续运行，必须验证提交前的取消策略。

### R07 · P1 · Pi 错误传播与重试规则分叉

[Node 入口](../../agent-runtime/runtime.mjs#L89) 将异常堆栈写到 stderr。[Python 适配器](../../server/agent_runtime.py#L154) 将 stderr 拼入 `ModelCallError`，[总结服务](../../server/agent_service.py#L723) 继续拼入业务异常，最终由 [Agent 路由](../../server/plugins/agent_api.py#L727) 写进 503。另见 [思考流错误帧](../../server/plugins/thinking.py#L1069) 直接插入异常文本。存在把运行环境细节返回调用者的风险，未用真实敏感数据做实验。

直接 HTTP 模式对瞬时状态设置 `retryable=True`，Pi 非零退出默认是 `False`。[Worker](../../server/jobs.py#L185) 优先读取布尔标记，因此额外拼接错误文案无法恢复正确的重试判断。建议在子进程边界传递有限的错误码、阶段和重试标记，未知原因保守处理。外部响应只含稳定文案和关联 ID，诊断记录采用允许字段清单。保留单次模型调用预算，避免已计费但结果不确定的请求被盲目重发。

**验收**　Direct 和 Pi 分别覆盖超时、限流、模型未配置、无效 JSON、输出截断。使用合成标记模拟异常正文和路径，断言 HTTP、SSE、任务错误详情及日志都不包含标记。核对实际尝试次数。

### R08 · P1 · 两处集成门槛已失败

**A. 数据库布局工具不认识新增 FTS 影子表，17 个失败。** [迁移 26](../../server/migrations.py#L568) 创建 FTS5 虚表。[备份分类](../../server/backup.py#L109) 列出了五张影子表，而 [compact_database._state](../../tools/compact_database.py#L35) 仅纳入常规派生表。预览和升级都可能先报未知表，空间、锁、备份一致性等测试因而没有走到目标分支。

- 提供统一的表分类定义，区分必需表、允许出现的已知影子表、可清理缓存、持久业务表和排除的会话表。维护工具与备份各自决定动作。禁止用前缀放行所有未知表，也不要把影子表加入逐表删除或备份集合。
- 复测 [布局升级套件](../../tests/test_t14_existing_layout_upgrade.py)，确认随机新增未知表仍被拒绝，非空 FTS 内容、指纹、备份和回退可用。解除首个阻断后还要检查后续分支，不能推定 17 项一定同时转绿。

**B. 新增写路由未覆盖，1 个失败。** [写入口清单断言](../../tests/test_mobile_sync_write_coverage.py#L2951) 报 `POST /api/agent/v1/references/attach` 缺项。当前涉及收件箱、本地知识库、画板和检查点。先通过真实写入用例列出变更表，与同步实体范围核对。若仅写本地表，按既有清单记录明确理由并保留实际端点测试。若写入同步实体，必须验证日志和版本。不能仅为了消除缺项就公告新的移动同步操作。OpenAPI 快照校验与写入口覆盖是不同的检查。

### R09 · P1 · 文献挂载返回 404 后仍有新增内容

**位置**　[文献入库](../../server/plugins/agent_api.py#L1050) 早于 [画板与父节点核对](../../server/plugins/agent_api.py#L1063)，[绑定](../../server/plugins/agent_api.py#L1096) 与 [检查点](../../server/plugins/agent_api.py#L1178) 也分别提交。

通过 TestClient 使用临时写权限和纯合成文本，连续提交两次。第一次指定不存在的画板，第二次新建画板但指定不存在的父节点。结果是同一空库的累计行数。

| 调用 | HTTP | 文档 | 画板 | 挂载关系 | 检查点 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 缺少目标画板 | 404 | 1 | 0 | 0 | 0 |
| 缺少父节点 | 404 | 2 | 1 | 0 | 0 |

**需要明确的语义**　如果“挂载”是一个原子操作，先在事务外解析文件，预检目标，再在短事务内复核目标版本并提交业务写入。耗时切块和模型计算不得在锁内执行。如果产品明确要在挂载失败时保留已收集资料，应返回可识别的部分成功信息及安全重试方式，不能由客户端猜测。现阶段不擅自改变失败留存策略。

**验收**　覆盖已有文档复用、新建文档、父节点缺失、锚点无效、检查点写失败、并发修改、重复提交。逐表断言最终状态，确认重试不会产生空画板或意外改变既有文献参与模式。HTTP 和 MCP 入口应一致。

## 结构与规范

### R10 · P2 · 长文件按职责和变化原因拆分

以下给出所有千行文件的拆分起点。命名是建议，现有模块继续保留公共导入和兼容包装。拆分第一步只移动行为完整、依赖少的单元，每次提交都能单独回退。

| 现有文件 | 行数 | 拆分依据和第一步 | 必须守住的边界 |
| --- | ---: | --- | --- |
| [thinking_graph.py](../../server/thinking_graph.py) | 7,630 | 182 个函数。先移出 6610–7489 的 Mock，再分出流式解析、图操作、前缀构造、画板存储、模型客户端、发散与导读 | Mock 仍可供无卡开发使用，公共导入、提示词字节和枚举不变 |
| [plugins/thinking.py](../../server/plugins/thinking.py#L366) | 2,937 | 26 个路由。先从主流中分离纯决策、事件输出和保存策略，再分组挂载画板、知识库、文献和问答 | 不改路径、帧顺序、断连语义、分支与授权 |
| [db.py](../../server/db.py#L99) | 2,919 | 97 个方法。先提会话、令牌和旧 records 查询，再迁出草稿、任务、条目仓储 | 原连接、事务和日志所有权单一，删除闭包最后处理 |
| [routing_dataset.py](../../server/routing_dataset.py#L749) | 2,659 | 规则与软标签、IBIS/旁路样本构造、持久化和审核、反向撤回、合流导出分层。先移纯样本构造 | 证据归属、分组防泄漏、预算、去重和已撤回样本排除 |
| [sync/service.py](../../server/sync/service.py#L365) | 2,130 | 70 个函数，最大 98 行。保留公共准入与回执重放，按草稿、capture、审核、删除、导出分开处理器，读取链单列 | 不在子处理器中另建提交点，不合并两套回执键 |
| [sync/details.py](../../server/sync/details.py#L210) | 2,076 | 先提纯投影构造，再按详情捕获、写前副本、嵌套引用、回收、分块读取拆分 | 相同输入时字节、哈希和失效原因一致 |
| [thinking_io.py](../../server/thinking_io.py#L963) | 1,834 | 导入适配器、树规范化、导出筛选、SVG 布局与绘制。先分离逻辑边界，再决定物理拆包 | 两个独立插件会复制单文件。未同步构建流程前不要改成依赖服务端包的多文件实现 |
| [plugins/agent_api.py](../../server/plugins/agent_api.py#L983) | 1,770 | 19 个路由。令牌管理、资料挂载、画板、截图桥和 MCP 分发分开。先处理 R05、R06、R09 | 不丢失附加写权限、截图范围和请求校验 |
| [sync/bootstrap.py](../../server/sync/bootstrap.py#L231) | 1,602 | 最大函数 74 行。按私有副本、构建、追赶与发布、清理区分职责。优先抽独立路径与身份检查 | 保留认领、取消、预算、尾部变化及清理范围 |
| [sync/snapshots.py](../../server/sync/snapshots.py#L853) | 1,170 | 按快照生命周期、完整副本、稀疏分页与完整性校验分组 | 同一高水位、历史可读性、游标和稀疏视图验证 |
| [plugins/diary.py](../../server/plugins/diary.py#L285) | 1,011 | 旧提取任务的请求身份、租约、重放和发布从 CRUD 路由迁出，供 writing 与 worker 共用 | 保留历史幂等键、撤回检查、结果重放和失败恢复 |

**低于千行仍需处理的函数**　[备份引用校验](../../server/backup.py#L250) 430 行、[读模型初始化](../../server/sync/repository.py#L324) 417 行、[Lite 合入](../../server/lite_sync.py#L309) 348 行、[SyncJournal.record](../../server/sync/journal.py#L145) 344 行。前两者可按实体提取带输入输出约束的校验器和投影器。Lite 按读取、计划、执行、提交后统计拆开。日志记录先固定操作顺序和异常回滚测试，再拆计算步骤。迁移历史、冻结表定义、静态提示词均不适合用行数要求强制改写。

#### 思考流拆分示例

[主入口 366–1366](../../server/plugins/thinking.py#L366) 包含 [内层生成器 378–1360](../../server/plugins/thinking.py#L378)，分别为 1,001 和 983 行。最容易出错的是提前结束、重试、后台旁路和最终保存交叉出现。

| 阶段 | 输入和输出 | 应由谁负责 | 回归样例 |
| --- | --- | --- | --- |
| 准备 | 正文、父链、初始图 → 本轮只读上下文 | 单独读取快照，再做纯计算 | 空正文、不同日记父链、跳过未完成句 |
| 门控与剪枝 | 增量、证据、已回答盲点 → 更新计划或提前结束原因 | 纯规则与决策客户端 | 纯删除、局部修剪、拒绝更新、非正文节点不误删 |
| 上下文 | 已冻结前缀、画像、知识库和独立旁路 → 主轨消息与旁路提示 | 上下文构造器，旁路独立运行 | 已 Pin、未 Pin、知识库关闭、向量缺失 |
| 生成与修补 | 模型分片 → 已验证图操作和统计 | 解析、归并、应用图操作共用一次实现 | 截断、自愈重试、半途断连、已有部分输出 |
| 保存与输出 | 工作图、保存策略 → 检查点、事件和完成原因 | 服务决定保存，传输层编码 SSE | 每轮预期保存次数、失败不假报保存、用户手改标题不覆盖 |

先记录现有各路径的事件序列再移动代码。特别检查 [旁路启动](../../server/plugins/thinking.py#L798)、[断连取消](../../server/plugins/thinking.py#L1065) 与 [末尾等待](../../server/plugins/thinking.py#L1299)。当前各分支分别取消任务，且 0.35 秒超时按每次从队列取值计算。建议由一个异步上下文统一负责取消并等待退出，覆盖准备期异常与消费者提前关闭。若约定的是总等待上限，用单调时钟的剩余预算，并把慢消费者与模型耗时分开测量。线程池中的检索不能靠取消协程强行中断。

### R11 · P2 · 数据访问边界与长事务

**统计**　除 `db.py` 外，35 个文件共 388 处 `._conn` 属性访问。25 个文件共 90 处 `._lock` 访问，后者还包括事件总线等组件自己的锁。插件目录含 18 处 `._conn`。这些计数用于定位耦合，不代表相同数量的线程安全错误。

**应保留的实现**　[Database.transaction](../../server/db.py#L199) 用嵌套保存点、日志标记和最外层提交维护一致性，成功释放后才通知和维护。[read_snapshot](../../server/db.py#L411) 负责读快照。业务代码应复用它们，尤其不能把一次业务写、日志和回执拆到不同连接。

**具体做法**

1. 从插件搬走直接 SQL，例如 [判断列表](../../server/plugins/judgments.py#L34)、[写作详情](../../server/plugins/writing.py#L626)、[导出下载](../../server/plugins/export.py#L115)。把数据库对象或事务内连接作为显式参数。多条查询要求同一视图时采用相同快照，不要在辅助方法内部私自提交。
2. [路由合流导出](../../server/routing_dataset.py#L2438) 在事务内遍历两类案例和构造结果，最终 JSONL 已在锁外。可借鉴 [个人导出](../../server/datasets/export_service.py#L54) 与 [判断导出](../../server/judgments/exports.py#L157) 的准备、构造、发布分段。锁外计算前冻结版本，返回前复核撤回和授权。先量锁持有时长，避免优化破坏读取一致性。
3. [完整备份](../../server/backup.py#L151) 锁内复制各表并校验，HTTP 再编码一遍。可先把纯校验和计算移到已脱离连接的快照上，保持相同格式与行序。不要用逐表独立查询削弱一致性。恢复阶段保留空库检查、临时库验证和最终事务。
4. [来源永久清除](../../server/db.py#L2711) 在事务中加载候选、条目、问题再求关联。先给来源闭包加结果对照测试，再改为精确查询或批量预取。要覆盖仅由来源边命中、多来源、同一事务中无关导出的保护条件。

### R12 · P2 · 读路径成本随总数据量增长

| 入口 | 证据和影响 | 优化与验收 |
| --- | --- | --- |
| [画板列表](../../server/thinking_graph.py#L3232) | 同一把锁内逐板查询最新活动检查点并解析图 JSON。临时 SQLite 通过 trace callback 统计，1、10、100 块无检查点画板分别执行 **2、11、101** 条 SELECT | 用一次集合查询按画板取最新活动行，保留 `created_at DESC, rowid DESC` 的平局顺序，或两次批量读取。验收查询次数不随画板数线性增长，空板、归档、坏 JSON 与同秒分支计数一致 |
| [祖先链](../../server/thinking_graph.py#L3416) | 每层单读并单独取锁，[异步流入口](../../server/plugins/thinking.py#L375) 直接调用。链越深查询越多，多次读取间可能发生更新 | 优先保证同一快照，再比较递归查询与批量读取。保留防环、归属隔离、缺父处理及根到叶顺序，测深链期间的心跳延迟 |
| [旁路](../../server/memory/sidecar_rag.py#L122) 和 [背景知识](../../server/memory/profile_kb.py#L365) | 同一轮可能两次对账收件箱。日记、已确认条目和资料先取全量候选再分块和比较哈希。内容未变可免写，读和切块成本仍在 | 先合并同轮相同来源的对账工作，再评估按发生变化的来源刷新。保留全量重建和最终实时守卫。分别采集冷启、热查、单条变更的读行、切块、向量编码、首帧时延 |
| [记忆任务](../../server/memory/adapter.py#L338) | 单条任务调用 `list_dataset_items()`，带版本的回退分支可再扫一次 | 增加按 ID、可选版本读取的方法，复用原有行解码。先精确查完整 ID，避免误拆含 @ 的标识 |
| [JSONL 导入](../../server/plugins/imports.py#L119) | 预览和提交各读一次全部条目，提交阶段在事务内。两次校验用于防止预览后冲突 | 保留提交复核，按本次 ID 和 logical_id 分批取全版本集合。断言重复、版本冲突、选择子集和并发插入的结果与之前一致 |
| [Lite 启动合入](../../server/lite_sync.py#L356) | 先读取全部画板及各自的历史检查点、暂存文献，之后才过滤已处理项，桌面端在发布就绪信息前执行 | 先取轻量身份，再为待处理项加载正文和引用。测冷启动与无变化重启，不能只依赖时间戳跳过新增检查点 |

**另一个索引一致性边界**　[CascadeUnit.hash](../../server/memory/index/cascade.py#L82) 未涵盖所有元数据，[upsert_units](../../server/memory/index/cascade.py#L124) 同哈希直接跳过。合成同一单元，仅把元数据 `seq` 从 1 改成 2，结果 `unchanged=1`，库中仍为 1。已复现底层行为，尚未证明业务入口允许所有这类变更。若同版本允许更新元数据，分开比较内容与元数据，单独更新后者且不重算向量。若禁止，明确约束并加断言。

### R13 · P2 · 重复实现与应保留的差异

对函数体移除位置属性后用 AST 比较，最短跨度设为 6 行。发现两组完全一致的函数体。其余为人工核对的语义重复，不能按字符串相似度直接合并。

| 类型 | 具体位置 | 处理建议与边界 |
| --- | --- | --- |
| 完全相同的会话依赖 | [diary:669](../../server/plugins/diary.py#L669)、[export:34](../../server/plugins/export.py#L34)、[imports:27](../../server/plugins/imports.py#L27)、[review:44](../../server/plugins/review.py#L44)、[writing:113](../../server/plugins/writing.py#L113) | 共用应用级 `require_session`，消除 inbox、thinking、agent_api 从 imports 导入鉴权和 judgments 从 writing 导入鉴权。main 另有闭包版本。保留 [移动同步错误外壳](../../server/plugins/mobile_sync.py#L82)、桌面令牌和 Agent Bearer 的不同语义 |
| 完全相同的拒绝异常构造器 | [dataset_service:73](../../server/dataset_service.py#L73)、[387](../../server/dataset_service.py#L387)、[636](../../server/dataset_service.py#L636) | 共用字段初始化，保留三种具体异常供现有 catch 区分。逐步把 `approve` 在 30–40 行抛出的 HTTPException 改成领域拒绝，在出口映射 HTTP 和同步回执 |
| 配置来源重复 | [paths:11](../../server/paths.py#L11)、[main:39](../../server/main.py#L39)、[现有测试](../../tests/test_fix_p1.py#L304) | paths 将空串视为未配置，相对路径锚定项目根。main 直接使用 Path，空串成为当前目录，相对路径依赖启动目录。测试只验证 paths。统一为无副作用的配置解析，测试不同工作目录和打包模式，已有库路径变更先明确提示，避免意外打开空库 |
| 重复 DDL | [迁移](../../server/migrations.py#L210) 与 [适配器初始化](../../server/memory/adapter.py#L86) 都创建 memory_index | 写作插件装配时适配器再次执行 DDL 并调用私有提交方法。核对所有独立夹具和适配器调用者后，让迁移负责结构，构造函数只检查前置条件。保留已发布迁移原文 |
| 复用入口没有真正落地 | [MemoryService](../../server/memory/service.py#L15)、[思考插件](../../server/plugins/thinking.py#L837)、[引擎工厂](../../server/thinking_graph.py#L7519) | server 生产路径未找到 MemoryService 实例化。插件从检索器读取私有 `_embedder`，服务也会改写该属性。统一公开检索依赖，保留工厂替换能力。若暂时不接入则不要继续扩展平行门面 |
| 最新案例查询 | [路由分页](../../server/plugins/judgments.py#L18) 与 [导出 latest](../../server/judgments/exports.py#L25) | 在判断仓储维护同一筛选条件，提供分页、计数与全量读取方法。列表继续使用 SQL 分页，导出仍独立校验训练授权 |
| 转换与去重 | [思考文献](../../server/plugins/thinking.py#L1734)、[Agent 入库](../../server/agent_service.py#L216)、[Lite 暂存](../../server/lite_sync.py#L188) | 入库返回新增或复用、文档 ID、批次。收口哈希查询与去重，保留各入口对既有参与模式、失败补偿和来源信息的显式策略 |
| 工具注册与分发 | [MCP 清单](../../server/mcp_registry.py#L46)、[调用分支](../../server/plugins/agent_api.py#L1596) | 目前静态名称各有 17 项。加集合一致性和参数模型对照测试，注册清单关联调用方法、执行方式与所需权限。保存、截图等依内容变化的授权仍在用例层检查 |
| 以测试替身决定生产分支 | [agent_runtime:22](../../server/agent_runtime.py#L22) 比较 `httpx.post` 是否被替换 | 改用显式注入的请求函数或 transport。测试要经过与真实调用相同的超时、代理、离线和错误映射逻辑 |

**不要合并的内容**

- [ADR 0001](../adr/0001-frozen-contracts-are-not-refactor-targets.md) 保护冻结协议、历史迁移、备份形状、目标与公告清单、两种 capture 回执身份。对照 [capture.py:59](../../server/capture.py#L59) 和 [sync/service.py:720](../../server/sync/service.py#L720)。内部共用业务行为仍要保留不同线上身份。
- [ADR 0002](../adr/0002-benchmark-oracle-stays-independent.md) 要求 [独立基准](../../tools/benchmark_mobile_sync.py) 自行复算。该文件虽有 7,923 行，不能引入产品计算函数来消除重复。若拆分，仅在基准内部移动代码并确认预期独立。
- [构建插件](../../tools/build_plugins.py#L56) 复制 CLI、Lite 和图谱 IO。当前两套插件共六个 Python 副本与来源逐字节一致。只编辑来源并验证生成物，避免各副本手工分叉。
- 草稿区间与模型证据使用不同坐标。前者经 [UTF-16 校验和转换](../../server/spans.py#L39)，后者以原文 code point 半开区间匹配。旁路提示、主动 Pin、知识库 context、外部文献引用也不能用单一“可注入”开关替代。

### R14 · P2 · 框架装配、生命周期与模块边界

[框架文档](../server-framework.md) 描述了容器、依赖和生命周期。当前 12 个默认插件提供的 `services` 合计为 0，主要使用 `app.state`，由 [writing 回调](../../server/plugins/writing.py#L68) 手工装配 worker、事件总线和记忆适配器。现有总线按应用隔离的做法应保留。建议统一资源所有权，无需为每个纯函数引入容器。

- **异常退出有缺口。** [build_app](../../server/pensieve/modules.py#L61) 和 [attach_modules](../../server/pensieve/modules.py#L120) 都在 `yield` 后顺序执行 shutdown。合成模块在 lifespan 内抛异常，记录只有 start。默认 writing 自己使用 finally，这个实验没有证明当前 worker 必然泄漏。框架可共用一个退出栈，先登记已成功启动资源的清理，再启动下一项。测试第二项启动失败、运行期异常、单个清理失败时其他资源仍逆序释放。
- **增量挂载的插件名称可能冲突。** [modules.py:94](../../server/pensieve/modules.py#L94) 仅检查本批，连续两次挂同名单模块得到两个相同名称。合并已有名称预检，冲突时不挂载任何新路由。保留服务名预检。容器明确按单事件循环设计，若推广惰性注入，避免在多个同步线程竞相首次解析。
- **应用入口有副作用。** [main.py:90](../../server/main.py#L90) 创建数据库并执行恢复，文件尾又直接创建默认实例。旧标注、出题、导出、备份、种子与静态页也都在工厂闭包内。优先分离纯工厂与默认 ASGI 入口，再按旧标注业务成组迁出。保留 `server.main:app`、桌面导入方式、插件次序、静态兜底和维护期错误形状。测试导入纯工厂不建库，多实例互不串事件。
- **框架保持零应用知识。** 会话、模型、记忆、数据库和任务装配均在业务侧处理。不要把 `server/pensieve/` 变为业务服务目录。沿用当前单进程形态，避免额外引入消息中间件及跨进程事务。

### R15 · P2 · 代码规范与持续集成

| 检查项 | 工作区基线 | 建议实施规则 |
| --- | --- | --- |
| 依赖方向 | R05 有可复现的反向导入。部分插件为会话和模型依赖互相导入 | 新增用例服务不得导入路由模块或直接调用路由函数。用 AST 守卫配合独立进程导入测试，覆盖包初始化隐式依赖 |
| 类型边界 | 1,247 个 AST 名称引用为 `Any`，含主图谱操作、数据库和模型载荷 | 前端的显式 any 限制不适用于 Python。优先为跨层事件、存储接口、拒绝结果建立 TypedDict、Protocol 或 dataclass。外部载荷仍需运行时校验 |
| 异常与日志 | 75 处宽泛捕获，10 处首条语句为 pass，包括清理和可选功能。见 [伴随采样](../../server/plugins/thinking.py#L1330) | 区分主写入、可选降级与清理。主写入有结构化失败，旁路可降级且有匿名计数，清理尽力执行。事务回滚后重抛的 BaseException 不应机械缩窄 |
| 风格 | 273 行超过 120 字符，judgments 占 75 行。部分路由把 SQL、状态转换和错误映射压在一起 | 先在新增代码启用未用导入、未定义名称和一致格式检查。历史迁移、提示词、契约快照、发布副本不做整库格式化。长 SQL 单独排版，保留字节敏感内容 |
| 文件与函数 | 25 个文件至少 500 行，79 个函数至少 100 行 | 可把这两个数作为新增代码触发人工复核的提示。先问是否跨越了两类变化原因或多处提交，再决定拆分。不对现有长文件一律阻断合并 |
| CI | [desktop.yml](../../.github/workflows/desktop.yml#L118) 里的 pytest 命令显式列出六个文件。[pyproject.toml](../../pyproject.toml) 只见项目与 pytest 基础配置 | 增加后端独立检查。PR 跑业务不变量、迁移、写入口清单、OpenAPI 和受影响套件，合并前保留全量回归。最低支持 Python 3.12 与打包所用 3.14 分别验证，发布打包和独立基准继续保留 |

建议先补**同时跨越两个模块的断言**。例如任务表与事件历史、删除闭包与索引、迁移和维护工具、声明清单与真实路由。单测分别通过时，这些组合仍可能失败。

## 逐链路核对

下表是按用户操作和运行阶段组织的检查清单。已复现的问题以 R 编号定位。其他验收项是下一次改动需要守住的行为，不代表本次逐项实测。

| 环节 | 现有实现和评审意见 | 建议回归证据 |
| --- | --- | --- |
| 进程启动、配置与关闭 | [local-service.js](../../clients/desktop/local-service.js#L21) 启动 [desktop.py](../../server/desktop.py#L131)，后者在启动服务前同步 Lite。把配置解析、数据准备、可服务和退出分别计时。R04、R13、R14 | 临时数据目录、无副库、多副库、父进程 EOF、慢任务退出、端点文件只由拥有者清理 |
| 桌面和 Web 鉴权 | [桌面中间件](../../server/desktop.py#L75) 与 [Web 会话](../../server/auth.py) 和 [Agent scope](../../server/plugins/agent_api.py#L122) 分工明确。保留回环随机端口、启动令牌、外部 Agent 不注入桌面会话与 [safeStorage](../../clients/desktop/model-settings.js#L100) | 登录限流、会话过期、不同 scope、撤销令牌、解密失败、备份不含会话或密钥。桌面端需在允许回环监听的主机复测 |
| 装配、维护与静态资源 | [main.py](../../server/main.py#L90) 混合应用工厂、核心业务和静态回退。meta 运行时间从模块加载开始，多实例时应明确表示进程还是实例时间 | 默认与精简插件集合，维护期健康检查和同步 503、Retry-After，未知 API 不应返回 SPA |
| 写作与草稿 | [writing.py](../../server/plugins/writing.py#L245) 和 [db.py](../../server/db.py#L1237) 需保留版本围栏。提交未传正文时 draft 读取可复用。模板、自由书写及旧标注数据模型分别保留 | 同版本并发保存只接受有效写入。草稿缺失、空正文、跨设备冲突，修订与其 span 同步落库 |
| 证据与来源 | [spans.py](../../server/spans.py#L83)、[evidence.py](../../server/evidence.py#L111)、[图操作校验](../../server/thinking_graph.py#L594)、[文献偏移](../../server/memory/reference_store.py#L78) 分属不同输入语义 | 表情、重复摘录、组合字符、代理对中点、半开区间。以原文切片校验，保留正文、发散、文献来源边界 |
| 提交、capture 与提取 | [submit](../../server/plugins/writing.py#L337) 与 [save_capture](../../server/capture.py#L135) 对应不同处理链。旧日记提取的租约与重放从路由迁出，保留同一执行实现 | 相同身份重放、同键不同载荷、调用中删除来源、处理超时与重试。R02 |
| Worker、事件与断线 | [jobs.py](../../server/jobs.py#L95)、[EventBus](../../server/events.py#L280)、[SSE](../../server/plugins/writing.py#L545) 已区分按应用隔离、历史补发和慢消费者恢复。保留锁内记录事实、锁外调度 | 任务终态与历史一致，旧租约不发成功。断线、历史缺口、队列溢出、提交失败和异常退出 |
| 候选、问题、条目 | [personal.py](../../server/personal.py#L144)、[question_gen.py](../../server/question_gen.py#L48)、[dataset_service.py](../../server/dataset_service.py#L203)、[review.py](../../server/plugins/review.py) 应由领域层决定来源和可提升状态 | 未确认候选、推测、过期证据不进入正式条目。撤回立即失效，审核失败不留下半条记录 |
| 原生判断 | [处理阶段](../../server/judgments/processing.py)、[编译](../../server/judgments/compiler.py#L28)、[仓储](../../server/judgments/repository.py)、[审核](../../server/judgments/review.py#L79)、[批量读取](../../server/judgments/batch.py#L72) 已有清晰分层，可作为其他模块的参考 | 旧修订结果拒绝、批量版本一致、处理成功不等于训练授权。模型调用审计与合法结构输出分别检查 |
| 双轨生成 | [门控客户端](../../server/thinking_graph.py#L4194)、[流客户端](../../server/thinking_graph.py#L4726)、[深推选择](../../server/thinking_graph.py#L7493) 与本地回退。不要把可变的单轮统计直接提升为跨请求共享状态 | 两档分别测。Qwen4 仅允许 off、low、high、xhigh。未 Pin 不进主轨，外部深推断网回本地，模型间统计不串轮。R03、R10 |
| 画板、发散、导读与问答 | [发散](../../server/plugins/thinking.py#L1964)、[采纳](../../server/plugins/thinking.py#L2239)、[合成](../../server/plugins/thinking.py#L2313)、[导读](../../server/plugins/thinking.py#L2349)、[问答](../../server/plugins/thinking.py#L2516) 共享上下文与流框架，保留各自的证据和保存策略 | 候选采纳前后、非正文子树、引用丢失、零输出和取消。单次失败不得重复追加节点或检查点 |
| 资料与知识库 | [提取进程](../../server/inbox_extract.py#L396)、[去重入库](../../server/inbox.py#L148)、[模式切换](../../server/memory/profile_kb.py#L310)、[文献检索](../../server/memory/reference_store.py#L605) 保留大小、资源、时间预算及精确偏移 | 内容重复、坏文件、解析进程超时和回收、整批撤销、模式从 context 切到 sidecar 或 off。R09 |
| 长期记忆与检索 | [适配器](../../server/memory/adapter.py#L161)、[混合检索](../../server/memory/index/cascade.py#L628)、[守卫](../../server/memory/tracks/guard.py) 分别管理业务资格、召回排序与实时复核。保留词法回退 | ONNX 缺失、同文本不同来源、当前日记排除、撤回与清除并发、索引损坏重建。R01、R12 |
| 路由样本与微调 | [样本资格](../../server/routing_dataset.py#L249)、[合流](../../server/routing_dataset.py#L2408)、[调优](../../server/gateway_tuning.py#L327) 和 [回退](../../server/gateway_tuning.py#L435)。训练涉及长时子进程，区分请求状态与实际训练状态，评估持久任务化的必要性 | 人工授权、样本分组不跨训练评估集、撤回失效、并行触发、子进程失败、热重载失败后原模型仍可用 |
| 个人导入与多种导出 | [旧记录](../../server/schema.py#L139)、[个人条目](../../server/personal.py#L253)、[原生判断](../../server/judgments/exports.py#L157) 与 [画板格式](../../server/thinking_io.py#L963) 语义各异。只复用无业务含义的格式处理 | 导入预览后发生冲突则整批中止。导出期间撤回、来源分组、下载时再次校验资格，画板格式往返不提升候选 |
| 同步写入 | [准入与回执](../../server/sync/service.py#L308)、[永久回执](../../server/sync/receipts.py#L66)、[日志](../../server/sync/journal.py#L145)、[处理状态](../../server/sync/capture_processing.py#L51) 已按阶段分工 | 依赖未满足、幂等键重放、同键异载荷、旧 epoch、回执生命周期覆盖、日志写失败整组回滚。R08 |
| 同步读取 | [快照](../../server/sync/snapshots.py)、[增量窗口](../../server/sync/service.py#L1883)、[详情](../../server/sync/details.py#L1927)、[游标](../../server/sync/cursors.py#L157) 共同保障固定版本读取 | 读写并发、分页边界、超大详情、旧游标、清除后引用与写前副本失效，完整提交组不拆分 |
| 冷启动与回收 | [构建](../../server/sync/bootstrap.py#L231)、[独立 worker](../../server/sync/_bootstrap_worker.py#L162)、[保留策略](../../server/sync/retention.py#L212) 保留副本隔离和有界清理，勿将耗时构建并入普通写事务 | 并发持续写入、崩溃重启、过期认领、磁盘不足、取消与清理边界。对照独立基准，跳过项需另复测 |
| 迁移、备份和维护 | [迁移](../../server/migrations.py#L710)、[备份恢复](../../server/backup.py#L865)、[迁移预演](../../tools/migration_dryrun.py#L92)、[布局升级](../../tools/compact_database.py#L35) 需一致识别表分类。当前迁移到 26，备份版本 16，两套版本号独立 | v2 到当前备份的空库恢复、未知表拒绝、未来库拒绝、旧布局预览无写入、非空缓存和恢复后重建。R08 |
| CLI、插件与发布 | [CLI](../../tools/pensieve_agent.py)、[Lite](../../tools/pensieve_lite_store.py#L286)、[构建](../../tools/build_desktop.py#L172)、[双模型脚本](../../scripts/start_local_sglang.sh#L303) 涉及多个部署形态 | 独立插件无服务端包时可运行、清单热更、离线再合入、资源打包、双档 dry-run、Windows 与 macOS 成品冒烟 |

## 实施与回退

| 批次 | 建议变更单位 | 合并条件 | 回退边界 |
| --- | --- | --- | --- |
| 1 | R01 独立修复，R08 的工具分类和写入口分别提交 | 清除后立即查表及并发测试通过。布局升级和写路由套件恢复，未知表仍拒绝 | 清理逻辑单独发布。已清除数据不得因回退重新生成，必要时暂时关闭受影响的派生索引写入 |
| 2 | R02 任务收尾、R06 慢调用隔离、R07 错误映射各自提交 | 一次提交一次终态事件，慢调用不阻塞并发，日志与外部输出符合允许字段 | 保持原任务表和协议。分别回退调度与适配器，不能重放已完成的外部调用 |
| 3 | R03、R04、R09 先单独明确业务语义，再分别落地 | 冻结时点、删除后合入条件、挂载失败副作用都有场景表。新增表按持久与派生分类 | 单调追加迁移。涉及新库版本时采用兼容读路径或前向修复，旧二进制不得直接接管未来库 |
| 4 | R05 和 R10 先提纯模型与事件，再迁一个用例，最后移除内部 SSE 解析 | 独立导入、事件序列、最终图和检查点逐项对照。HTTP 和 MCP 同结果 | 保留旧导入路径和薄适配器，按用例切回。不要把一次真实写入同时交给两套实现 |
| 5 | R11–R15 逐域迁出查询与重复规则。先处理会话、异常和画板列表 | 查询次数、结果、公开响应与契约快照对照。同步专项改动另跑独立基准 | 保留 Database 兼容方法，新旧查询对照只适用于只读路径。禁止为降行数修改冻结文件 |

**性能验收口径**　用相同合成数据、硬件和配置，分别记录冷启和热态。画板记录 SQL 次数与最大锁持有时间，检索记录重切片数和编码数，思考流记录首帧、首个有效图操作、取消后存活任务，备份记录峰值内存与写入等待。对比 P50、P95 和最坏样例，同时检查结果一致性。既有基准阈值和样本规模不变。这里没有用小样本推算生产提速比例。

## 验证记录

### 本次执行结果

| 类别 | 结果 | 解释 |
| --- | --- | --- |
| Python 全量 `.venv/bin/python -m pytest -q` | **1,915 通过，39 失败，45 跳过**，1 条警告，413.21 秒 | 共 1,999 项。临时 HOME、数据目录和测试库。未读写个人业务库。全量未通过 |
| 关键链路定向复跑 | **113 通过**，1 条警告 | 记忆、任务、事件、检查点、思考流、同步清除、OpenAPI、备份和结构兼容。计入全量的用例不重复累加 |
| 桌面、Agent、解析定向复跑 | **48 通过，15 失败** | 在相同受限环境复现端口和进程监控类失败 |
| 内核 | `node tests/test-core.mjs`、`node tests/test-framework.mjs` 均通过 | 仅覆盖共享 JS 内核 |
| Pi 和桌面 Node 测试 | `npm test --prefix agent-runtime` 1 通过、1 失败。 `npm test --prefix clients/desktop` 50 通过、10 失败 | 11 个失败均见回环监听 `EPERM`，没有据此判断真实服务行为 |
| 启动和发布副本 | 5 个 shell 文件分别通过 `bash -n`。两个档位 dry-run 均返回 0。6 个 Python 副本逐字节一致 | 决策端均为 Qwen3-0.6B，无禁止参数。主模型分别为 Qwen3-4B-FP8、Qwen4-35B-A3B。没有启动模型 |
| 定向实验 | R01–R06、R09、R12、R14 见各节 | 合成数据、临时库、替身或独立解释器。非持久化测试代码，建议按复现说明固化为回归用例 |

**39 个 Python 失败的归类**

| 文件 | 失败数 | 证据和后续判断 |
| --- | ---: | --- |
| test_t14_existing_layout_upgrade.py | 17 | FTS 影子表被识别为未知表，见 R08-A |
| test_mobile_sync_write_coverage.py | 2 | 写路由缺项 1 个，见 R08-B。另 1 个为评估用 HTTP 服务监听失败 |
| test_agent_api.py | 4 | 桌面启动、截图桥、PDF 提取和 Lite 文献合入 |
| test_desktop.py | 2 | 桌面进程启动出现 PermissionError，包括依赖启动成功的清理检查 |
| test_inbox_extract.py | 9 | 解析进程监测失败，堆栈可见 psutil 调用 sysctl 被拒绝；超时和内存分支未按预期到达 |
| test_pensieve_mcp_cli.py | 5 | 回环监听或桌面进程启动失败 |

合计 **18 个可直接定位的集成失败，21 个受环境权限影响的失败**。后者需在允许回环监听与子进程监控的隔离测试机复测，尚不能排除后续业务断言失败。45 个跳过不计通过。警告为 Starlette TestClient 与 httpx 的弃用提示。此次未进行真实 CUDA / ROCm 推理、真实外部深推、训练热重载、完整性能基准、前端 E2E 或安装包冒烟。

### 最小复核命令

从仓库根目录运行，测试数据库由 [conftest.py](../../tests/conftest.py) 隔离。另为 CLI 与 Lite 注册表提供临时 HOME。下列命令不会启动真实模型。首组用于复现已有失败，第二组为上面的 113 项，最后执行全量。复测结束后可移除本次创建的临时目录。

```bash
review_tmp="$(mktemp -d)"
mkdir -p "$review_tmp/home" "$review_tmp/data"
(
  export HOME="$review_tmp/home" PENSIEVE_DATA_DIR="$review_tmp/data"
  export PENSIEVE_DB="$review_tmp/data/review.db"
  .venv/bin/python -c 'import server.agent_service'
  .venv/bin/python -m pytest -q tests/test_t14_existing_layout_upgrade.py \
    tests/test_mobile_sync_write_coverage.py::test_every_registered_write_route_has_a_real_case
  .venv/bin/python -m pytest -q tests/test_memory_cascade.py tests/test_jobs.py \
    tests/test_events.py tests/test_thinking_checkpoints.py tests/test_thinking_stream.py \
    tests/test_mobile_sync_purge_operations.py tests/test_backup_restore.py \
    tests/test_schema_compatibility.py \
    tests/test_mobile_sync_write_coverage.py::test_live_openapi_matches_committed_spec
  .venv/bin/python -m pytest -q
)
bash scripts/start_local_sglang.sh --profile local-12g --dry-run
bash scripts/start_local_sglang.sh --profile rocm-w7900d --dry-run
```

本次仅新增评审文档。将来变更后端路由或 Pydantic Schema 时，执行 `npm run api --prefix frontend` 并核对生成的 OpenAPI 和 TypeScript。已比对 [服务端冻结副本](../../server/contracts/android-sync-v1.openapi.json) 与 [文档冻结副本](../contracts/android-sync-v1.openapi.json)，两者逐字节一致。同步、结构及桌面相关改动仍执行 [仓库验证清单](../../AGENTS.md) 中对应的完整命令。

## 逐文件清单

文件名相对仓库根目录。★ 表示评审时尚未跟踪，链接以当时的工作区为准。函数数含嵌套定义。最长项可以点击定位。连接列仅统计 AST 属性名 `_conn`，不含局部变量 `conn` 的 SQL。宽捕获指裸 except、Exception、BaseException，含重抛与清理。

### 根层（31 个文件）

| 文件 | 行 | 函数 | 最长函数（行） | 连接 | 宽捕获 |
| --- | ---: | ---: | --- | ---: | ---: |
| [server/thinking_graph.py](../../server/thinking_graph.py) | 7,630 | 182 | [`stream_graph_ops`](../../server/thinking_graph.py#L6769) · 379 | 28 | 4 |
| [server/db.py](../../server/db.py) | 2,919 | 97 | [`purge_source`](../../server/db.py#L2711) · 209 | 189 | 12 |
| [server/routing_dataset.py](../../server/routing_dataset.py) | 2,659 | 41 | [`build_ibis_option_weighing_record`](../../server/routing_dataset.py#L749) · 245 | 21 | 0 |
| [server/thinking_io.py](../../server/thinking_io.py) | 1,834 | 44 | [`render_board_svg`](../../server/thinking_io.py#L1584) · 181 | 0 | 0 |
| [server/dataset_service.py](../../server/dataset_service.py) | 994 | 19 | [`answer_question`](../../server/dataset_service.py#L203) · 164 | 8 | 0 |
| [server/backup.py](../../server/backup.py) | 934 | 14 | [`validate_references`](../../server/backup.py#L250) · 430 | 16 | 0 |
| [server/agent_service.py](../../server/agent_service.py) | 781 | 18 | [`summarize_with_runtime`](../../server/agent_service.py#L635) · 147 | 2 | 2 |
| [server/migrations.py](../../server/migrations.py) | 732 | 6 | [`run_migrations`](../../server/migrations.py#L696) · 37 | 0 | 1 |
| [server/lite_sync.py](../../server/lite_sync.py) ★ | 656 | 15 | [`sync_lite_stores_to_db`](../../server/lite_sync.py#L309) · 348 | 11 | 3 |
| [server/questions.py](../../server/questions.py) | 516 | 15 | [`generate_llm_cases`](../../server/questions.py#L379) · 91 | 0 | 1 |
| [server/gateway_tuning.py](../../server/gateway_tuning.py) | 497 | 12 | [`trigger_gateway_tuning_run`](../../server/gateway_tuning.py#L327) · 106 | 0 | 2 |
| [server/inbox_extract.py](../../server/inbox_extract.py) | 467 | 20 | [`_check_package`](../../server/inbox_extract.py#L121) · 64 | 0 | 2 |
| [server/mcp_registry.py](../../server/mcp_registry.py) | 464 | 5 | [`locate_mcp_app_html`](../../server/mcp_registry.py#L394) · 21 | 0 | 0 |
| [server/main.py](../../server/main.py) | 459 | 29 | [`create_app`](../../server/main.py#L90) · 355 | 0 | 1 |
| [server/events.py](../../server/events.py) | 435 | 25 | [`_stage_locked`](../../server/events.py#L280) · 33 | 0 | 0 |
| [server/capture.py](../../server/capture.py) | 355 | 13 | [`reconcile`](../../server/capture.py#L213) · 83 | 11 | 0 |
| [server/template.py](../../server/template.py) | 339 | 10 | [`parse_template`](../../server/template.py#L104) · 122 | 0 | 0 |
| [server/evidence.py](../../server/evidence.py) | 316 | 6 | [`validate_evidence_list`](../../server/evidence.py#L111) · 88 | 0 | 0 |
| [server/personal.py](../../server/personal.py) | 290 | 10 | [`to_dataset_item`](../../server/personal.py#L206) · 45 | 0 | 0 |
| [server/schema.py](../../server/schema.py) | 263 | 8 | [`validate_row`](../../server/schema.py#L139) · 84 | 0 | 0 |
| [server/extract_personal.py](../../server/extract_personal.py) | 245 | 5 | [`extract_personal_candidates`](../../server/extract_personal.py#L115) · 72 | 0 | 0 |
| [server/inbox.py](../../server/inbox.py) | 244 | 11 | [`apply_documents`](../../server/inbox.py#L148) · 40 | 11 | 0 |
| [server/question_gen.py](../../server/question_gen.py) | 212 | 7 | [`generate_confirmation_group`](../../server/question_gen.py#L48) · 52 | 0 | 0 |
| [server/jobs.py](../../server/jobs.py) | 199 | 10 | [`run_once`](../../server/jobs.py#L94) · 77 | 0 | 2 |
| [server/desktop.py](../../server/desktop.py) | 196 | 8 | [`main`](../../server/desktop.py#L128) · 65 | 0 | 4 |
| [server/agent_runtime.py](../../server/agent_runtime.py) | 171 | 7 | [`complete`](../../server/agent_runtime.py#L114) · 58 | 0 | 2 |
| [server/spans.py](../../server/spans.py) | 147 | 6 | [`validate_wire_spans`](../../server/spans.py#L39) · 42 | 0 | 0 |
| [server/auth.py](../../server/auth.py) | 136 | 11 | [`client_key`](../../server/auth.py#L98) · 18 | 0 | 0 |
| [server/agentjev.py](../../server/agentjev.py) | 84 | 3 | [`to_agentjev_case`](../../server/agentjev.py#L27) · 54 | 0 | 0 |
| [server/paths.py](../../server/paths.py) | 23 | 1 | [`_env_path`](../../server/paths.py#L11) · 8 | 0 | 0 |
| [server/__init__.py](../../server/__init__.py) | 0 | 0 | — | 0 | 0 |

### plugins（14 个文件）

| 文件 | 行 | 函数 | 最长函数（行） | 连接 | 宽捕获 |
| --- | ---: | ---: | --- | ---: | ---: |
| [server/plugins/thinking.py](../../server/plugins/thinking.py) | 2,937 | 42 | [`stream_thinking_graph`](../../server/plugins/thinking.py#L366) · 1001 | 4 | 15 |
| [server/plugins/agent_api.py](../../server/plugins/agent_api.py) | 1,770 | 29 | [`agent_attach_reference`](../../server/plugins/agent_api.py#L983) · 232 | 3 | 0 |
| [server/plugins/diary.py](../../server/plugins/diary.py) | 1,011 | 35 | [`_claim_extract`](../../server/plugins/diary.py#L475) · 104 | 0 | 5 |
| [server/plugins/routing_dataset.py](../../server/plugins/routing_dataset.py) | 765 | 11 | [`capture_thinking_routing_case`](../../server/plugins/routing_dataset.py#L343) · 148 | 0 | 1 |
| [server/plugins/writing.py](../../server/plugins/writing.py) | 708 | 25 | [`submit_diary`](../../server/plugins/writing.py#L337) · 90 | 7 | 1 |
| [server/plugins/review.py](../../server/plugins/review.py) | 491 | 16 | [`review_item`](../../server/plugins/review.py#L248) · 40 | 0 | 0 |
| [server/plugins/mobile_sync.py](../../server/plugins/mobile_sync.py) | 384 | 20 | [`_install_openapi_contract`](../../server/plugins/mobile_sync.py#L320) · 38 | 0 | 2 |
| [server/plugins/imports.py](../../server/plugins/imports.py) | 288 | 8 | [`preview_import`](../../server/plugins/imports.py#L102) · 108 | 0 | 0 |
| [server/plugins/export.py](../../server/plugins/export.py) | 190 | 5 | [`get_export`](../../server/plugins/export.py#L115) · 45 | 2 | 0 |
| [server/plugins/inbox.py](../../server/plugins/inbox.py) | 107 | 7 | [`extract`](../../server/plugins/inbox.py#L55) · 23 | 0 | 0 |
| [server/plugins/judgments.py](../../server/plugins/judgments.py) | 106 | 10 | [`batch_cases`](../../server/plugins/judgments.py#L92) · 12 | 2 | 0 |
| [server/plugins/mobile_sync_contract.py](../../server/plugins/mobile_sync_contract.py) | 74 | 6 | [`_localize`](../../server/plugins/mobile_sync_contract.py#L42) · 8 | 0 | 0 |
| [server/plugins/__init__.py](../../server/plugins/__init__.py) | 33 | 0 | — | 0 | 0 |
| [server/plugins/meta.py](../../server/plugins/meta.py) | 28 | 1 | [`meta`](../../server/plugins/meta.py#L19) · 7 | 0 | 0 |

### pensieve（4 个文件）

| 文件 | 行 | 函数 | 最长函数（行） | 连接 | 宽捕获 |
| --- | ---: | ---: | --- | ---: | ---: |
| [server/pensieve/modules.py](../../server/pensieve/modules.py) | 133 | 4 | [`attach_modules`](../../server/pensieve/modules.py#L82) · 52 | 0 | 0 |
| [server/pensieve/container.py](../../server/pensieve/container.py) | 51 | 6 | [`resolve`](../../server/pensieve/container.py#L23) · 14 | 0 | 0 |
| [server/pensieve/deps.py](../../server/pensieve/deps.py) | 19 | 2 | [`service_dep`](../../server/pensieve/deps.py#L13) · 7 | 0 | 0 |
| [server/pensieve/__init__.py](../../server/pensieve/__init__.py) | 10 | 0 | — | 0 | 0 |

### memory（13 个文件）

| 文件 | 行 | 函数 | 最长函数（行） | 连接 | 宽捕获 |
| --- | ---: | ---: | --- | ---: | ---: |
| [server/memory/index/cascade.py](../../server/memory/index/cascade.py) ★ | 812 | 18 | [`hybrid_search`](../../server/memory/index/cascade.py#L628) · 185 | 32 | 1 |
| [server/memory/reference_store.py](../../server/memory/reference_store.py) | 718 | 13 | [`split_document_chunks_with_offsets`](../../server/memory/reference_store.py#L78) · 135 | 14 | 1 |
| [server/memory/profile_kb.py](../../server/memory/profile_kb.py) | 422 | 10 | [`retrieve_knowledge_context`](../../server/memory/profile_kb.py#L348) · 75 | 7 | 0 |
| [server/memory/adapter.py](../../server/memory/adapter.py) | 396 | 14 | [`recall`](../../server/memory/adapter.py#L161) · 129 | 8 | 0 |
| [server/memory/sidecar_rag.py](../../server/memory/sidecar_rag.py) | 253 | 4 | [`retrieve`](../../server/memory/sidecar_rag.py#L107) · 147 | 0 | 0 |
| [server/memory/index/tokenizer.py](../../server/memory/index/tokenizer.py) ★ | 187 | 9 | [`split_markdown_chunks`](../../server/memory/index/tokenizer.py#L131) · 57 | 0 | 0 |
| [server/memory/tracks/guard.py](../../server/memory/tracks/guard.py) ★ | 177 | 3 | [`filter_dataset_items`](../../server/memory/tracks/guard.py#L20) · 66 | 3 | 0 |
| [server/memory/index/quant1bit.py](../../server/memory/index/quant1bit.py) ★ | 153 | 11 | [`hybrid_fuse_score`](../../server/memory/index/quant1bit.py#L124) · 30 | 0 | 0 |
| [server/memory/index/embedder.py](../../server/memory/index/embedder.py) ★ | 150 | 5 | [`__init__`](../../server/memory/index/embedder.py#L40) · 58 | 0 | 3 |
| [server/memory/service.py](../../server/memory/service.py) ★ | 86 | 6 | [`retrieve_sidecar`](../../server/memory/service.py#L55) · 19 | 2 | 0 |
| [server/memory/index/__init__.py](../../server/memory/index/__init__.py) ★ | 54 | 0 | — | 0 | 0 |
| [server/memory/tracks/__init__.py](../../server/memory/tracks/__init__.py) ★ | 5 | 0 | — | 0 | 0 |
| [server/memory/__init__.py](../../server/memory/__init__.py) | 1 | 0 | — | 0 | 0 |

### judgments（10 个文件）

| 文件 | 行 | 函数 | 最长函数（行） | 连接 | 宽捕获 |
| --- | ---: | ---: | --- | ---: | ---: |
| [server/judgments/repository.py](../../server/judgments/repository.py) | 307 | 13 | [`save_case`](../../server/judgments/repository.py#L162) · 58 | 29 | 0 |
| [server/judgments/exports.py](../../server/judgments/exports.py) | 248 | 15 | [`preview`](../../server/judgments/exports.py#L95) · 46 | 9 | 0 |
| [server/judgments/api_schema.py](../../server/judgments/api_schema.py) | 224 | 6 | [`bound_result`](../../server/judgments/api_schema.py#L125) · 8 | 0 | 0 |
| [server/judgments/schema.py](../../server/judgments/schema.py) | 211 | 3 | [`consistent_choice`](../../server/judgments/schema.py#L123) · 26 | 0 | 0 |
| [server/judgments/review.py](../../server/judgments/review.py) | 178 | 7 | [`answer_case`](../../server/judgments/review.py#L79) · 40 | 8 | 0 |
| [server/judgments/batch.py](../../server/judgments/batch.py) | 124 | 6 | [`read_batch`](../../server/judgments/batch.py#L72) · 53 | 2 | 0 |
| [server/judgments/compiler.py](../../server/judgments/compiler.py) | 110 | 2 | [`compile_cases`](../../server/judgments/compiler.py#L28) · 83 | 2 | 0 |
| [server/judgments/processing.py](../../server/judgments/processing.py) | 63 | 3 | [`register_processing`](../../server/judgments/processing.py#L18) · 46 | 5 | 1 |
| [server/judgments/adapters.py](../../server/judgments/adapters.py) | 26 | 1 | [`encode`](../../server/judgments/adapters.py#L9) · 18 | 0 | 0 |
| [server/judgments/__init__.py](../../server/judgments/__init__.py) | 1 | 0 | — | 0 | 0 |

### datasets（3 个文件）

| 文件 | 行 | 函数 | 最长函数（行） | 连接 | 宽捕获 |
| --- | ---: | ---: | --- | ---: | ---: |
| [server/datasets/export.py](../../server/datasets/export.py) | 308 | 12 | [`split_by_source_group`](../../server/datasets/export.py#L60) · 83 | 0 | 0 |
| [server/datasets/export_service.py](../../server/datasets/export_service.py) | 148 | 4 | [`publish_personal_export`](../../server/datasets/export_service.py#L100) · 49 | 1 | 0 |
| [server/datasets/__init__.py](../../server/datasets/__init__.py) | 1 | 0 | — | 0 | 0 |

### sync（13 个文件）

| 文件 | 行 | 函数 | 最长函数（行） | 连接 | 宽捕获 |
| --- | ---: | ---: | --- | ---: | ---: |
| [server/sync/service.py](../../server/sync/service.py) | 2,130 | 70 | [`_create_draft`](../../server/sync/service.py#L620) · 98 | 35 | 1 |
| [server/sync/details.py](../../server/sync/details.py) | 2,076 | 58 | [`capture_current`](../../server/sync/details.py#L210) · 356 | 0 | 0 |
| [server/sync/bootstrap.py](../../server/sync/bootstrap.py) | 1,602 | 70 | [`_run_read_model_worker`](../../server/sync/bootstrap.py#L1125) · 74 | 31 | 4 |
| [server/sync/snapshots.py](../../server/sync/snapshots.py) | 1,170 | 35 | [`_read_sparse_page`](../../server/sync/snapshots.py#L853) · 109 | 14 | 0 |
| [server/sync/schema.py](../../server/sync/schema.py) | 846 | 2 | [`canonical_json`](../../server/sync/schema.py#L212) · 7 | 0 | 0 |
| [server/sync/repository.py](../../server/sync/repository.py) | 773 | 24 | [`_bootstrap_read_model`](../../server/sync/repository.py#L324) · 417 | 7 | 0 |
| [server/sync/journal.py](../../server/sync/journal.py) | 737 | 25 | [`record`](../../server/sync/journal.py#L145) · 344 | 35 | 0 |
| [server/sync/retention.py](../../server/sync/retention.py) | 600 | 17 | [`sweep`](../../server/sync/retention.py#L243) · 107 | 8 | 1 |
| [server/sync/_bootstrap_worker.py](../../server/sync/_bootstrap_worker.py) | 288 | 9 | [`_build`](../../server/sync/_bootstrap_worker.py#L162) · 86 | 4 | 2 |
| [server/sync/cursors.py](../../server/sync/cursors.py) | 199 | 9 | [`_assert_payload`](../../server/sync/cursors.py#L80) · 60 | 3 | 1 |
| [server/sync/capture_processing.py](../../server/sync/capture_processing.py) | 186 | 5 | [`_resolve`](../../server/sync/capture_processing.py#L81) · 55 | 3 | 0 |
| [server/sync/receipts.py](../../server/sync/receipts.py) | 136 | 7 | [`stored_result`](../../server/sync/receipts.py#L66) · 35 | 0 | 0 |
| [server/sync/__init__.py](../../server/sync/__init__.py) | 36 | 0 | — | 0 | 0 |

## 接口索引

按声明位置从源码提取 HTTP 方法和路径，与 [工作区 OpenAPI](../../frontend/openapi.json) 的 140 个操作逐项比对，未发现缺项或多项。点击处理函数可定位路由。这里只验证声明集合，R08 的写操作业务覆盖需独立核验。

<details><summary>server/main.py · 19 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| GET | `/api/health` | [`health`](../../server/main.py#L141) |
| POST | `/api/login` | [`login`](../../server/main.py#L145) |
| POST | `/api/logout` | [`logout`](../../server/main.py#L166) |
| GET | `/api/me` | [`me`](../../server/main.py#L176) |
| GET | `/api/stats` | [`stats`](../../server/main.py#L180) |
| GET | `/api/records` | [`list_records`](../../server/main.py#L184) |
| GET | `/api/records/{record_id}` | [`get_record`](../../server/main.py#L190) |
| POST | `/api/records` | [`create_record`](../../server/main.py#L197) |
| PUT | `/api/records/{record_id}` | [`update_record`](../../server/main.py#L205) |
| POST | `/api/records/{record_id}/skip` | [`skip_record`](../../server/main.py#L225) |
| POST | `/api/records/{record_id}/unskip` | [`unskip_record`](../../server/main.py#L242) |
| DELETE | `/api/records/{record_id}` | [`delete_record`](../../server/main.py#L258) |
| POST | `/api/generate` | [`generate`](../../server/main.py#L276) |
| GET | `/api/coverage` | [`coverage`](../../server/main.py#L318) |
| GET | `/api/export` | [`export`](../../server/main.py#L325) |
| POST | `/api/import` | [`import_payload`](../../server/main.py#L354) |
| GET | `/api/backup` | [`backup`](../../server/main.py#L366) |
| POST | `/api/seed/life` | [`seed_life`](../../server/main.py#L391) |
| POST | `/api/seed/demo` | [`seed_demo`](../../server/main.py#L395) |

</details>

<details><summary>server/plugins/agent_api.py · 19 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| GET | `/api/agent-tokens` | [`list_agent_tokens_route`](../../server/plugins/agent_api.py#L208) |
| POST | `/api/agent-tokens` | [`create_agent_token_route`](../../server/plugins/agent_api.py#L218) |
| DELETE | `/api/agent-tokens/{token_id}` | [`revoke_agent_token_route`](../../server/plugins/agent_api.py#L243) |
| GET | `/api/agent/v1/context` | [`agent_get_context`](../../server/plugins/agent_api.py#L402) |
| GET | `/api/agent/v1/boards/{board_id}` | [`agent_read_board`](../../server/plugins/agent_api.py#L458) |
| POST | `/api/agent/v1/boards/upsert` | [`agent_upsert_board`](../../server/plugins/agent_api.py#L478) |
| POST | `/api/agent/v1/inbox/add` | [`agent_add_inbox`](../../server/plugins/agent_api.py#L544) |
| POST | `/api/agent/v1/diaries/append` | [`agent_append_diary`](../../server/plugins/agent_api.py#L562) |
| POST | `/api/agent/v1/thinking/generate-cards` | [`agent_generate_cards`](../../server/plugins/agent_api.py#L650) |
| POST | `/api/agent/v1/thinking/diverge-card` | [`agent_diverge_card`](../../server/plugins/agent_api.py#L677) |
| POST | `/api/agent/v1/thinking/summarize` | [`agent_summarize`](../../server/plugins/agent_api.py#L708) |
| POST | `/api/agent/v1/boards/push-cards` | [`agent_push_cards`](../../server/plugins/agent_api.py#L854) |
| POST | `/api/agent/v1/references/attach` | [`agent_attach_reference`](../../server/plugins/agent_api.py#L982) |
| POST | `/api/agent/v1/boards/import` | [`agent_import_board`](../../server/plugins/agent_api.py#L1217) |
| GET | `/api/agent/v1/boards/{board_id}/export` | [`agent_export_board`](../../server/plugins/agent_api.py#L1256) |
| POST | `/api/agent/v1/screenshot` | [`agent_capture_screenshot`](../../server/plugins/agent_api.py#L1381) |
| GET | `/api/agent/v1/mcp/manifest` | [`agent_mcp_manifest`](../../server/plugins/agent_api.py#L1559) |
| GET | `/api/agent/v1/mcp/resources/board-html` | [`agent_mcp_board_html`](../../server/plugins/agent_api.py#L1567) |
| POST | `/api/agent/v1/mcp/call` | [`agent_mcp_call`](../../server/plugins/agent_api.py#L1595) |

</details>

<details><summary>server/plugins/diary.py · 6 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| GET | `/api/diaries` | [`list_diaries`](../../server/plugins/diary.py#L768) |
| GET | `/api/diaries/{diary_id}` | [`get_diary`](../../server/plugins/diary.py#L773) |
| POST | `/api/diaries` | [`create_diary`](../../server/plugins/diary.py#L781) |
| PUT | `/api/diaries/{diary_id}` | [`update_diary`](../../server/plugins/diary.py#L792) |
| DELETE | `/api/diaries/{diary_id}` | [`delete_diary`](../../server/plugins/diary.py#L845) |
| POST | `/api/diaries/{diary_id}/extract` | [`extract_diary`](../../server/plugins/diary.py#L874) |

</details>

<details><summary>server/plugins/export.py · 3 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| POST | `/api/datasets/exports` | [`create_export`](../../server/plugins/export.py#L72) |
| GET | `/api/datasets/exports/{export_id}` | [`get_export`](../../server/plugins/export.py#L114) |
| GET | `/api/datasets/exports` | [`list_exports`](../../server/plugins/export.py#L162) |

</details>

<details><summary>server/plugins/imports.py · 3 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| POST | `/api/imports/preview` | [`preview_import`](../../server/plugins/imports.py#L101) |
| POST | `/api/imports/apply` | [`apply_import_full`](../../server/plugins/imports.py#L218) |
| POST | `/api/backups/restore` | [`restore_backup`](../../server/plugins/imports.py#L274) |

</details>

<details><summary>server/plugins/inbox.py · 6 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| POST | `/api/inbox/extract` | [`extract`](../../server/plugins/inbox.py#L49) |
| POST | `/api/inbox/preview` | [`preview`](../../server/plugins/inbox.py#L80) |
| POST | `/api/inbox/apply` | [`apply`](../../server/plugins/inbox.py#L85) |
| GET | `/api/inbox` | [`listing`](../../server/plugins/inbox.py#L90) |
| GET | `/api/inbox/{document_id}` | [`detail`](../../server/plugins/inbox.py#L95) |
| POST | `/api/inbox/batches/{batch_id}/undo` | [`undo`](../../server/plugins/inbox.py#L100) |

</details>

<details><summary>server/plugins/judgments.py · 8 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| GET | `/api/judgment-cases` | [`list_cases`](../../server/plugins/judgments.py#L33) |
| POST | `/api/judgment-cases/{case_id}/answers` | [`answer`](../../server/plugins/judgments.py#L45) |
| POST | `/api/judgment-cases/{case_id}/review` | [`review`](../../server/plugins/judgments.py#L50) |
| GET | `/api/judgment-cases/{case_id}/preview` | [`case_preview`](../../server/plugins/judgments.py#L55) |
| POST | `/api/dataset-exports/preview` | [`preview`](../../server/plugins/judgments.py#L65) |
| POST | `/api/dataset-exports` | [`create_export`](../../server/plugins/judgments.py#L70) |
| GET | `/api/dataset-exports/{export_id}/download` | [`download`](../../server/plugins/judgments.py#L75) |
| POST | `/api/processing/{run_id}/cases/batch` | [`batch_cases`](../../server/plugins/judgments.py#L90) |

</details>

<details><summary>server/plugins/meta.py · 1 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| GET | `/api/meta` | [`meta`](../../server/plugins/meta.py#L18) |

</details>

<details><summary>server/plugins/mobile_sync.py · 9 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| GET | `/api/mobile-sync/capabilities` | [`capabilities`](../../server/plugins/mobile_sync.py#L136) |
| POST | `/api/mobile-sync/operations` | [`submit_operations`](../../server/plugins/mobile_sync.py#L145) |
| GET | `/api/mobile-sync/operations/{op_id}` | [`operation_status`](../../server/plugins/mobile_sync.py#L157) |
| GET | `/api/mobile-sync/operations/{op_id}/processing` | [`capture_processing_status`](../../server/plugins/mobile_sync.py#L174) |
| POST | `/api/mobile-sync/snapshots` | [`create_snapshot`](../../server/plugins/mobile_sync.py#L202) |
| GET | `/api/mobile-sync/snapshots/{snapshot_id}` | [`read_snapshot_page`](../../server/plugins/mobile_sync.py#L229) |
| POST | `/api/mobile-sync/snapshots/{snapshot_id}/complete` | [`complete_snapshot`](../../server/plugins/mobile_sync.py#L249) |
| GET | `/api/mobile-sync/changes` | [`changes`](../../server/plugins/mobile_sync.py#L265) |
| GET | `/api/mobile-sync/details/{ref}` | [`detail_chunk`](../../server/plugins/mobile_sync.py#L283) |

</details>

<details><summary>server/plugins/review.py · 13 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| GET | `/api/candidates/pending` | [`list_pending_candidates`](../../server/plugins/review.py#L81) |
| POST | `/api/candidates/{candidate_id}/review` | [`review_candidate`](../../server/plugins/review.py#L99) |
| POST | `/api/candidates/batch-review` | [`batch_review`](../../server/plugins/review.py#L127) |
| GET | `/api/items` | [`list_items`](../../server/plugins/review.py#L161) |
| POST | `/api/items/{item_id}/supersede` | [`supersede_item`](../../server/plugins/review.py#L193) |
| POST | `/api/items/{item_id}/revoke` | [`revoke_item`](../../server/plugins/review.py#L222) |
| POST | `/api/items/{item_id}/review` | [`review_item`](../../server/plugins/review.py#L247) |
| POST | `/api/diaries/{diary_id}/withdraw` | [`withdraw_diary`](../../server/plugins/review.py#L311) |
| POST | `/api/diaries/{diary_id}/purge` | [`purge_diary`](../../server/plugins/review.py#L338) |
| POST | `/api/questions/generate` | [`generate_questions`](../../server/plugins/review.py#L390) |
| GET | `/api/questions/next` | [`next_question`](../../server/plugins/review.py#L425) |
| POST | `/api/questions/{question_id}/answers` | [`answer_question`](../../server/plugins/review.py#L434) |
| POST | `/api/questions/{question_id}/skip` | [`skip_question`](../../server/plugins/review.py#L460) |

</details>

<details><summary>server/plugins/routing_dataset.py · 9 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| POST | `/api/thinking/routing-cases/capture` | [`capture_thinking_routing_case`](../../server/plugins/routing_dataset.py#L342) |
| POST | `/api/thinking/routing-cases/retract-prune` | [`retract_thinking_noise_prune`](../../server/plugins/routing_dataset.py#L493) |
| GET | `/api/thinking/routing-cases` | [`get_thinking_routing_cases`](../../server/plugins/routing_dataset.py#L518) |
| PATCH | `/api/thinking/routing-cases/{case_id}` | [`patch_thinking_routing_case`](../../server/plugins/routing_dataset.py#L541) |
| POST | `/api/thinking/routing-cases/batch-review` | [`batch_review_thinking_routing_cases`](../../server/plugins/routing_dataset.py#L569) |
| POST | `/api/thinking/routing-cases/export` | [`export_thinking_routing_cases`](../../server/plugins/routing_dataset.py#L590) |
| GET | `/api/thinking/gateway-tuning/status` | [`read_gateway_tuning_status`](../../server/plugins/routing_dataset.py#L707) |
| POST | `/api/thinking/gateway-tuning/run` | [`run_gateway_tuning`](../../server/plugins/routing_dataset.py#L721) |
| POST | `/api/thinking/gateway-tuning/rollback` | [`rollback_gateway_tuning`](../../server/plugins/routing_dataset.py#L746) |

</details>

<details><summary>server/plugins/thinking.py · 26 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| POST | `/api/thinking/stream` | [`stream_thinking_graph`](../../server/plugins/thinking.py#L365) |
| GET | `/api/thinking/checkpoints` | [`get_thinking_checkpoints`](../../server/plugins/thinking.py#L1369) |
| POST | `/api/thinking/checkpoints` | [`create_thinking_checkpoint`](../../server/plugins/thinking.py#L1385) |
| POST | `/api/thinking/rollback` | [`rollback_thinking_checkpoint`](../../server/plugins/thinking.py#L1412) |
| POST | `/api/thinking/pin-reference` | [`pin_thinking_reference`](../../server/plugins/thinking.py#L1447) |
| GET | `/api/thinking/profile` | [`get_thinking_profile`](../../server/plugins/thinking.py#L1481) |
| PUT | `/api/thinking/profile` | [`update_thinking_profile`](../../server/plugins/thinking.py#L1489) |
| GET | `/api/thinking/knowledge` | [`get_thinking_knowledge`](../../server/plugins/thinking.py#L1505) |
| PUT | `/api/thinking/knowledge/{doc_id}` | [`update_thinking_knowledge_mode`](../../server/plugins/thinking.py#L1519) |
| POST | `/api/thinking/knowledge/quick-add` | [`quick_add_thinking_knowledge`](../../server/plugins/thinking.py#L1534) |
| GET | `/api/thinking/capabilities` | [`get_thinking_capabilities`](../../server/plugins/thinking.py#L1790) |
| GET | `/api/thinking/references` | [`get_thinking_references`](../../server/plugins/thinking.py#L1813) |
| GET | `/api/thinking/references/{doc_id}` | [`get_thinking_reference_detail`](../../server/plugins/thinking.py#L1828) |
| POST | `/api/thinking/references/attach` | [`attach_thinking_reference`](../../server/plugins/thinking.py#L1840) |
| POST | `/api/thinking/diverge` | [`diverge_thinking_node`](../../server/plugins/thinking.py#L1963) |
| POST | `/api/thinking/nodes/adopt` | [`adopt_thinking_nodes`](../../server/plugins/thinking.py#L2238) |
| POST | `/api/thinking/synthesize` | [`synthesize_thinking_graph`](../../server/plugins/thinking.py#L2312) |
| POST | `/api/thinking/tour` | [`stream_thinking_tour`](../../server/plugins/thinking.py#L2348) |
| POST | `/api/thinking/card-chat` | [`stream_thinking_card_chat`](../../server/plugins/thinking.py#L2515) |
| GET | `/api/thinking/boards` | [`get_thinking_boards`](../../server/plugins/thinking.py#L2758) |
| POST | `/api/thinking/boards/import` | [`import_thinking_board_route`](../../server/plugins/thinking.py#L2766) |
| GET | `/api/thinking/boards/{board_id}/export` | [`export_thinking_board_route`](../../server/plugins/thinking.py#L2823) |
| POST | `/api/thinking/boards` | [`post_thinking_board`](../../server/plugins/thinking.py#L2868) |
| GET | `/api/thinking/boards/{board_id}` | [`get_thinking_board_detail`](../../server/plugins/thinking.py#L2885) |
| PUT | `/api/thinking/boards/{board_id}` | [`put_thinking_board`](../../server/plugins/thinking.py#L2897) |
| DELETE | `/api/thinking/boards/{board_id}` | [`remove_thinking_board`](../../server/plugins/thinking.py#L2924) |

</details>

<details><summary>server/plugins/writing.py · 18 个操作</summary>

| 方法 | 路径 | 处理函数 |
| --- | --- | --- |
| GET | `/api/templates/diary` | [`get_template`](../../server/plugins/writing.py#L157) |
| POST | `/api/templates/parse` | [`parse_template_endpoint`](../../server/plugins/writing.py#L172) |
| POST | `/api/templates/repair` | [`repair_template_endpoint`](../../server/plugins/writing.py#L185) |
| GET | `/api/diaries/today` | [`get_today_diary`](../../server/plugins/writing.py#L194) |
| POST | `/api/diaries/ensure` | [`ensure_diary`](../../server/plugins/writing.py#L221) |
| PUT | `/api/diaries/{diary_id}/draft` | [`save_draft`](../../server/plugins/writing.py#L244) |
| PUT | `/api/diaries/{diary_id}/state` | [`update_diary_state`](../../server/plugins/writing.py#L289) |
| GET | `/api/diaries/{diary_id}/revisions` | [`list_revisions`](../../server/plugins/writing.py#L312) |
| GET | `/api/diaries/{diary_id}/revisions/{revision_id}` | [`get_revision_detail`](../../server/plugins/writing.py#L320) |
| POST | `/api/diaries/{diary_id}/submit` | [`submit_diary`](../../server/plugins/writing.py#L336) |
| GET | `/api/jobs/{job_id}` | [`get_job`](../../server/plugins/writing.py#L429) |
| POST | `/api/jobs/{job_id}/retry` | [`retry_job`](../../server/plugins/writing.py#L437) |
| GET | `/api/jobs` | [`list_jobs`](../../server/plugins/writing.py#L460) |
| GET | `/api/events` | [`job_events`](../../server/plugins/writing.py#L544) |
| POST | `/api/diaries/{diary_id}/capture` | [`capture_diary`](../../server/plugins/writing.py#L637) |
| GET | `/api/diaries/{diary_id}/insights` | [`diary_insights`](../../server/plugins/writing.py#L647) |
| GET | `/api/judgment-cases/{case_id}` | [`read_judgment_case`](../../server/plugins/writing.py#L679) |
| POST | `/api/processing/{run_id}/retry` | [`retry_processing`](../../server/plugins/writing.py#L691) |

</details>
