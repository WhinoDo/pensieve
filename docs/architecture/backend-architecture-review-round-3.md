# Pensieve 后端架构复评 · 第三轮

2026-12-24 · `main` · HEAD `770f030` 及当前工作区 · [第一轮](backend-architecture-review.md) · [第二轮](backend-architecture-review-round-2.md)

## 一、验收意见

**第二轮的九个原始场景复测通过。建议暂缓验收旧副库升级和双端同步。** 本轮最重要的发现是，同一份旧副库仅被新版插件打开一次，就可能再次导入已删除的画板。即使使用 v18 完整备份恢复主库，仍能复现。建议优先保护已有数据，再继续拆分长文件。

| 优先级 | 编号 | 新增检查 | 建议的合并条件 |
| --- | --- | --- | --- |
| P1 | C1 | 旧副库首次获得固定 ID 后重复导入 | 未删除的画板始终只有一块，已删除的仍为零 |
| P1 | C2 | 时钟回拨后正文为新版，主图仍是旧版 | 画板正文、活动检查点和卡片来自同一版 |
| P1 | C3 | 双端冲突只保护了正文，副库图仍成为主图 | 当前图不被静默替换，冲突可查询、可解决 |
| P2 | C4 | 计划生成后发生删除，旧计划仍可创建空画板 | 写事务内重新核对删除和版本，失效计划不提交 |
| P2 | C5 | 第 514 个检查点开始静默丢失根节点 | 历史前缀稳定，或明确标注新上下文边界 |
| P2 | C6 | MCP 外层显示成功，内层明确生成失败 | 消费者无需解析自然语言即可区分失败和正常完成 |
| P2 | C7 | 混合注册两种清理方式时，执行顺序决定回收次数 | 每个资源恰好回收一次，异常时保留原始错误 |
| P2 | C8 | 一条增量触发读取整块画板的历史正文 | 只取待处理的大字段，测量取回行数和字节数 |

P1 建议在交付相关能力前解决。P2 可按触发条件排期。C4 和 C7 属于可控的框架或调用时序实验，尚未确认现有桌面流程自然触发。三轮评审都包含本地未提交代码，行数按上一轮保存的清单对照，不能由共同的 HEAD 推断问题首次出现的时间。

## 二、优先修复的数据一致性问题

### C1 · 旧副库换用稳定身份时失去原账本

**复现条件。** 用临时 SQLite 构造没有 `store_meta` 和 `content_version` 的旧副库。先让桌面同步一块包含一个检查点的画板。此时桌面只读副库，用绝对路径摘要识别来源。之后不改路径、不改正文、不保存新检查点，只通过新版 `LiteBoardStore(path).get_board(id)` 打开一次，再同步。

| 分支 | 打开前主库画板数 | 打开后再同步 | 主库最终画板数 |
| --- | ---: | --- | ---: |
| 保留画板 | 1 | 新建 1 块，导入 1 个检查点 | **2** |
| 桌面先删除画板 | 0 | 新建 1 块，导入 1 个检查点 | **1** |
| 完整备份 v18 恢复，移除 JSON，保留画板 | 1 | 打开前重放无变化，打开后又导入 | **2** |
| 完整备份 v18 恢复，移除 JSON，画板已删 | 0 | 打开前重放无变化，打开后又导入 | **1** |

**原因。** [新版副库初始化](../../tools/pensieve_lite_store.py#L345) 补列并生成随机的永久 ID。[来源解析](../../server/lite_sync.py#L319) 随之从 `store-…` 切换为 `meta:…`。[账本查询](../../server/lite_sync.py#L363) 只认当前键，[目标分配](../../server/lite_sync.py#L555) 把旧记录判为其他来源的同名画板，另分配一个目标。原账本的删除时间还在，新账本没有继承它。第二轮已解决“稳定 ID 建立后移动文件”，本次遗漏发生在从无 ID 到有 ID 的转换。

**建议。** 在旧副库首次生成稳定 ID 时保留可核验的旧来源标识。桌面端先比对旧来源键、画板 ID、已导入检查点集合及目标归属，唯一匹配后在同一主库事务迁移账本、文献映射、未解析引用与删除边界。证据不足时记录归属冲突，不能仅凭路径或画板 ID 合并。保留显式克隆重置身份的能力。

**验收。** 两种升级顺序都要测，包括桌面先同步和插件先打开。对上述四组分别重复同步两次，核对账本和映射归属。再测同一路径替换为另一份副库、主动克隆和两个来源同名画板，确保不会误合并。已产生的重复记录先给出候选和依据，避免自动删除有独立编辑的分支。

### C2 · 时钟回拨使正文与活动图分离

用同一副库连续保存两版，每次保存后同步一次。第一版时间为 12 月 23 日，第二版时钟回拨到 12 月 22 日。两版的正文和节点标签分别为 `v1`、`v2`。第二次返回更新画板 1、导入检查点 1、无冲突、无错误。通过 [Agent 实际快照读取函数](../../server/agent_service.py#L211) 得到以下结果。

| 主库正文 | 活动检查点正文 | 主图节点 | 检查点父子关系 | 再次重放 |
| --- | --- | --- | --- | --- |
| v2 | **v1** | **v1** | v2 的父节点是 v1 | 零更新，未自愈 |

[内容版本判断](../../server/lite_sync.py#L1034) 可以正确更新画板正文。[检查点写入](../../server/lite_sync.py#L1673) 仍使用来源时间，[活动检查点读取](../../server/thinking_graph.py#L3533) 优先取时间最大的行。父节点时间比子节点晚，读取端就选中了父节点。现有[回拨测试](../../tests/test_architecture_review_fixes.py#L1490)检查了正文和画板时间，未在回拨后检查图和活动 ID。

**建议。** 明确活动分支末端，以来源版本或显式活动指针维护逻辑先后，保留原时间用于展示。若短期沿用时间排序，提交前需保证同一活动分支的逻辑排序不逆转，批量导入也要按来源保存顺序重建。统一列表、详情、Agent、文献修复和下一次追加时的父节点选择。

**验收。** 除两次分开同步外，再测两版一起首次导入、同秒、回拨后继续写 v3 和备份恢复。每步比对当前正文、最新快照、图标签、活动 ID 和父链。v3 应接在 v2 后面。

### C3 · 冲突被上报一次，桌面仍可能使用混合版本

先同步 v1，桌面把正文改为 `desktop`，副库把正文和节点改为 `v2`，使用正常递增时间。同步返回 `both_modified`，画板更新数为 0，检查点导入数为 1。此时 Agent 读到正文 `desktop`，快照和节点均为 `v2`。原样重放的冲突列表为空。再让桌面标题和正文与 v2 对齐，空跑一次，随后仅副库写入 v3，仍再次报双端修改，结果为正文 v2、快照和节点 v3。

- [冲突分支](../../server/lite_sync.py#L1619) 保留桌面正文和上一个目标摘要，但后续仍把[副库检查点](../../server/lite_sync.py#L1677)写为活动状态。桌面可能在未明确选择前使用副库图。
- [桌面启动入口](../../server/desktop.py#L144) 只读取 errors。该实验的 conflicts 非空但 errors 为空，重放后也没有可供重新提示的同一条事件。
- [无变化跳过](../../server/lite_sync.py#L1092) 不重新确认已趋同的目标。下次仅来源变化时仍与旧目标基线比较。现有[冲突测试](../../tests/test_architecture_review_fixes.py#L1507)要求原样重放零重复冲突，建议保留这一要求，并独立提供待解决记录。

**建议。** 为未解决冲突保留双方版本，副库改动进入待处理分支，避免无提示地切换桌面活动图。用户接受、保留或合并后，在同一事务内更新活动分支与两侧基线。若产品支持内容自动趋同，需同时对照正文和图状态。验收应覆盖启动提示、重启仍可查询、解决后单端 v3 正常更新，以及重试不重复生成冲突。

### C4 · 提交前未重新核对删除状态

先导入一个画板，副库仅改标题并指定 `create_ckpt=False`。在[作出同步决定](../../server/lite_sync.py#L2052)后、[准备附件](../../server/lite_sync.py#L2155)时插入一次真实的桌面删除，再恢复原同步流程。结果是新建 1 块画板、0 个检查点、0 条文献、无错误。普通顺序下“删除后只改标题”已有测试，本次模拟的是读写交错。

[提交函数](../../server/lite_sync.py#L1351)沿用了旧账本和决策。[事务内发现目标缺失](../../server/lite_sync.py#L1544)后直接新建，先前生成的计划无法感知刚提交的删除。当前默认同步在桌面启动时运行，实际并发窗口取决于是否存在其他写入者。

**建议。** 在写事务内读取账本版本、删除标记和目标存在性。与计划所依据的状态不同就放弃该次提交并重新规划，保持文件解析在事务外。测试用事件闩锁固定交错顺序，核对画板仍为零、删除时间未清空、重试不重复建板。

## 三、思考、MCP、启动与性能

### C5 · 单次递归查询在深链上改变了前缀

[祖先链查询](../../server/thinking_graph.py#L3575) 用递归 CTE 把逐层查询降为一次，同时添加 `c.depth < 512`。叶节点深度从 0 起算，所以最多返回 513 个节点。使用真实 `create_checkpoint` 在临时库建立同一条连续父链，并调用 [消息构造器](../../server/thinking_graph.py#L2940)。

| 实际链长 | 返回长度 | 第一条正文 | 第一条是否仍有父节点 | 消息总数 |
| ---: | ---: | --- | --- | ---: |
| 513 | 513 | hi-0 | 否 | 1,028 |
| 514 | 513 | hi-1 | 是 | 1,028 |

新增一条记录后，原来的第二条被编号为第一条，首条消息已改变。[主流入口](../../server/thinking_service.py#L374)没有收到截断信号。该问题影响长链的历史重放和前缀复用，数据库里的根节点仍然存在。[现有回归](../../tests/test_architecture_review_fixes.py#L2134)检查了深度 8 的单次查询。

**验收建议。** 查询层保证合法父链可完整重放，保留防环和归属检查。若模型确需限制上下文，在提示词层显式分段并记录截断起点。测 512、513、514、1,024 个节点、缺父、环和跨日记边界，比较已有历史对的序列化字节，不能只测 SQL 次数。

### C6 · Agent 处理了半成品，MCP 调用方仍得到成功标志

使用临时应用和 TestClient，模拟模型在第一个正常图操作后抛错，调用 `POST /api/agent/v1/mcp/call` 中的 `pensieve_generate_cards`，指定持久化画板。实测收到 HTTP 200，外层 `ok=true, is_error=false`，内层 `ok=false, partial=true, completion_reason=failed, persisted=false`，检查点为 0。

[Agent 保存门槛](../../server/agent_service.py#L369)正确阻止了半成品写入。[MCP 封装](../../server/plugins/agent_api.py#L1656)固定填成功，[桥接脚本](../../tools/pensieve_agent.py#L1151)直接将外层字段转成 `isError`。仅依赖工具错误标记的调用者会把失败当成成功。HTTP 200 本身不构成问题。

**验收建议。** 明确区分请求送达和工具完成。让工具错误标志反映生成失败，保留部分结果、诊断 ID 和未保存状态。对取消、正常跳过、正常完成分别规定映射，覆盖生成、发散、MCP 包装和桥接后的最终字段。不要通过扫描错误文案推断状态。

### C7 · 同一资源同时配置两种清理方式时，顺序会改变行为

[共享生命周期](../../server/pensieve/modules.py#L63) 支持启动函数返回释放闭包，也支持同位置的 `on_shutdown`。只有后一分支更新了连续计数，随后按计数切片追加剩余钩子。临时模块有两个启动函数、两个对应的关闭函数，均正常启动，用数组记录退出顺序。

| 第一个启动函数 | 第二个启动函数 | 实际退出动作 |
| --- | --- | --- |
| 返回闭包 | 无返回值 | 关闭 2、闭包 1 |
| 无返回值 | 返回闭包 | 关闭 2、闭包 2、关闭 1 |
| 返回闭包 | 返回闭包 | 关闭 2、关闭 1、闭包 2、闭包 1 |

同一资源可能收到两次释放请求。建议明确选一种契约。若返回闭包优先，按索引标记已消费的位置，仅在所有启动成功后追加没有对应启动项的全局关闭钩子。若两者互斥，在注册时直接拒绝冲突。验证独立装配、增量挂载、正常退出、启动一半失败与清理本身抛错。未在真实插件中观察到重复释放事故。

### C8 · Lite 的增量过滤发生在取得全部历史大字段之后

[轻量扫描](../../server/lite_sync.py#L882) 能跳过不变画板。只要存在一个新检查点，[加载阶段](../../server/lite_sync.py#L1150) 就会取回该画板全部历史正文、图和指标，然后在 Python 筛选。文献分支同样对所有暂存引用执行 `SELECT *`。历史含大型附件时应特别关注启动阶段的内存使用。

固定一个待导入检查点，每个历史快照附 1,000 个字符。只在调用 `_load_board_full_work` 期间启用 SQLite 进度回调，每 100 条虚拟机指令触发一次。

| 已处理历史条数 | 返回的待导入条数 | 进度回调次数 |
| ---: | ---: | ---: |
| 0 | 1 | 0 |
| 1,000 | 1 | 90 |
| 3,000 | 1 | 270 |

建议按画板和待处理 ID 分批读取，批间按原定顺序归并。正文、图和二进制附件只对实际待处理对象解码。扫描与读取分两步时，核对来源版本是否一致，避免把两次保存混成一次。验收分别统计无变化重启、单条增量、大批量首次导入的读取字节、峰值内存与首个可用时间。回调次数仅反映 SQL 工作量，不等价于响应时间。

## 四、前两轮问题复核

### 第二轮九项原始实验

从第二轮保留的临时实验脚本重新执行。新增边界另计，避免把原场景修复和整个功能验收混为一谈。

| 编号 | 原始场景的实测结果 | 扩展检查 |
| --- | --- | --- |
| [A1](../../tests/test_architecture_review_fixes.py#L1236) | 旧文献重试未建板，删除时间保留 | 来源身份切换和交错删除见 C1、C4 |
| [A2](../../tests/test_architecture_review_fixes.py#L1331) | 一次解析失败后补入 1 篇文献，追加 1 个修复检查点，两节点均转为正式 ID，第三次零新增 | 真实 PDF 解析环境仍受限 |
| [A3](../../tests/test_architecture_review_fixes.py#L1460) | 同秒连续保存，正文和最新快照均为 second | 时间倒退和双端编辑见 C2、C3 |
| [A4](../../tests/test_architecture_review_fixes.py#L1568) | v26 升级应用 27、28，零增量时补齐账本 1 行。删板后移除 JSON 未重建，已有固定身份的副库改名后未重建 | 首次生成固定身份见 C1 |
| [B1](../../tests/test_architecture_review_fixes.py#L1728) | 旧残留夹具从 0 修订、1 单元变成 0 修订、0 单元、0 FTS | 只验证合成库 |
| [B2](../../tests/test_architecture_review_fixes.py#L1796) | 慢任务恢复后删除数为 0，修订、单元、FTS 均为 2 | 保留反向的永久删除回归 |
| [B3](../../tests/test_architecture_review_fixes.py#L1871) | 第一个操作后失败，Agent 返回失败且未保存，实际 0 检查点 | MCP 最外层见 C6 |
| [B4](../../tests/test_architecture_review_fixes.py#L2002) | 1 块空画板，0、1,000、3,000 条无关日记检查点，进度回调从上轮 0、761、2,281 降为本轮 0、1、0 | 用量较小可能不足回调间隔，深链另见 C5 |
| [B5](../../tests/test_architecture_review_fixes.py#L2156) | 两种装配入口在第二个钩子失败时均记录 start、release | 正常退出时混用清理方式见 C7 |

### 第一轮十五项追踪

| 编号 | 当前结论 | 依据或剩余工作 |
| --- | --- | --- |
| R01 永久清除 | 原故障通过 | [清除入口](../../server/db.py#L2862)、迁移清残留和对账并发测试均保留 |
| R02 任务终态 | 原故障通过 | [注册](../../server/plugins/writing.py#L79)和[租约回归](../../tests/test_architecture_review_fixes.py#L257)覆盖职责划分 |
| R03 Pin 前缀 | 普通分支通过 | [Agent 已按是否有持久化父节点刷新](../../server/agent_service.py#L316)，长链另见 C5 |
| R04 Lite 删除 | 部分通过 | 常规路径改善，C1 是交付前重点 |
| R05 HTTP 与 Agent | 核心通过 | [独立导入和同结果](../../tests/test_architecture_review_fixes.py#L618)通过，MCP 还有 C6 |
| R06 MCP 总结 | 原故障通过 | [慢调用与取消](../../tests/test_architecture_review_fixes.py#L692)通过，未模拟真实网络中断 |
| R07 错误分类 | 专项通过 | [未知码及当轮刷新](../../tests/test_architecture_review_fixes.py#L2234)通过，运行时用[显式注入](../../server/agent_runtime.py#L25)替代检查测试替身 |
| R08 迁移与接口 | 专项通过 | 布局升级、OpenAPI、写入口清单通过 |
| R09 挂载原子性 | 纯文本路径通过 | [附件准备](../../server/plugins/agent_api.py#L999)和[事务写入](../../server/plugins/agent_api.py#L1060)分离，真实文件相关失败见第六节 |
| R10 长文件 | 仍需改进 | 思考主函数缩短，Lite 文件增长最快 |
| R11 数据访问 | 部分通过 | 插件直接连接访问下降，服务层整体仍有扩散 |
| R12 读取成本 | 部分通过 | 列表和最新图读取改善，Lite 增量见 C8 |
| R13 重复实现 | 明显改善 | 会话、文献入库、SSE 编码与索引初始化已有共同入口 |
| R14 生命周期 | 部分通过 | 部分启动释放通过，混合方式见 C7 |
| R15 CI 与规范 | 部分通过 | 新增回归已进工作流，触发范围、未跟踪文件与载荷类型仍需确认 |

## 五、文件长度、冗余和工程规范

### 5.1 三轮使用同一口径

统计 `git ls-files -co --exclude-standard server` 下全部 Python 文件。物理行含空行、注释、SQL 和提示词。Python AST 函数跨度从定义到末行，含方法和嵌套函数，父子跨度可能重叠。至少 6 行的函数按去位置后的完整函数体 AST 比较。宽捕获含裸 except、Exception、BaseException。连接次数按 `_conn` 属性节点计数，并非 SQL 次数。

| 指标 | 第一轮 | 第二轮 | 本轮 |
| --- | ---: | ---: | ---: |
| Python 文件 | 88 | 89 | 89 |
| 物理行 | 50,444 | 51,883 | 53,894 |
| 至少 500 / 1,000 / 2,000 行的文件 | 25 / 11 / 6 | 26 / 15 / 5 | 27 / 15 / 6 |
| 千行文件行数占比 | 55.0% | 60.3% | 61.3% |
| 函数定义 | 1,381 | 1,414 | 1,454 |
| 至少 100 / 200 行的函数 | 79 / 18 | 80 / 16 | 85 / 16 |
| 完全相同的长函数体组数 | 2 | 0 | 0 |
| 除 db.py 外访问连接的文件 / 次数 | 35 / 388 | 33 / 390 | 31 / 406 |
| 插件访问连接次数 | 18 | 14 | 10 |
| Any 名称引用 | 1,247 | 1,277 | 1,315 |
| 宽捕获 / 以 pass 开始 | 75 / 10 | 82 / 12 | 82 / 1 |
| 超过 120 字符的行 | 273 | 271 | 270 |

后端净增 2,011 行，其中 Lite 同步净增 1,185 行，占约 59%。思考主函数减少 274 行，插件侧的数据库调用也更集中。总体仍有 16 个至少 200 行的函数。建议把评审重点放在同一处是否同时决定业务规则、执行 I/O 和处理失败补偿。

### 5.2 推荐的拆分顺序

| 目标 | 当前情况 | 最小可独立验收的改动 |
| --- | --- | --- |
| [Lite 同步](../../server/lite_sync.py#L1926) | 2,227 行。已分阶段，单板提交仍有 441 行，最外层入口 302 行 | 第一批先抽出来源身份兼容与归属判定，保护 C1。第二批将活动分支和冲突决定做成可直接对照输入输出的函数，覆盖 C2、C3。最后分离查询、附件准备和事务内写入，保证账本与主表同提交 |
| [思考服务](../../server/thinking_service.py#L739) | 文件 1,710 行，主函数 946 → 672 行。输入快照、门控和操作处理已提取 | 将多个提前结束路径的保存结果和终态事件集中到同一处。保留生成、修补、剪枝各自的策略。每次移动对照 SSE 序列、断连状态和保存次数 |
| [图谱](../../server/thinking_graph.py) | 7,798 行，187 个函数，最长 379 行 | 先将[模拟引擎](../../server/thinking_graph.py#L6847)移到独立模块并保留兼容导入。下一步分离操作解析、纯图变换、前缀构造和画板读写。先锁定 C5 的深链输出 |
| [备份](../../server/backup.py#L306) | 文件 1,051 行，跨实体校验函数 487 行 | 按业务分组提取只读校验器，入口保留版本识别、临时验证库与最终恢复事务。每次验证旧版本、损坏引用和失败空库 |
| [Agent API](../../server/plugins/agent_api.py#L1702) | 1,889 行，最长函数由 271 行的挂载入口换为 185 行的工具分发 | 先把结果转换集中到统一函数，补 C6。工具注册只描述参数和执行方式，保留保存、截图等依内容变化的权限检查 |
| [Cascade](../../server/memory/index/cascade.py#L481) | 1,337 行，来源构造、存活查询、对账、向量和检索仍同文件 | 按来源有差异的资格判断分别保留。共用事务内删除复核、向量失效和写入步骤。新增与撤回交错测试必须同时通过 |
| [数据库](../../server/db.py) 和 [路由数据集](../../server/routing_dataset.py#L2438) | 3,033 和 2,659 行，长度与上一轮相同 | 将写作任务查询及重试更新收回仓储，导出先测事务锁等待。保留租约、撤回、日志及回执在同一提交边界 |
| [移动同步](../../server/sync/service.py#L365) 与 [详情](../../server/sync/details.py#L210) | 2,130 和 2,076 行，前者最长函数仅 98 行 | 优先拆详情投影和副本构造，冻结准入、幂等回执及顺序语义。避免为降低行数引入跨连接提交 |

### 5.3 冗余、边界与代码规范

**已有实质改善。** [主应用](../../server/main.py#L23)和插件使用共同的会话依赖。四条文献入口已改用[单文档查找或入库](../../server/inbox.py#L190)。[记忆适配器](../../server/memory/adapter.py#L86)只检查表存在性，迁移统一负责建表。[SSE 编码](../../server/plugins/thinking.py#L257)已放回传输层。[思考流](../../server/thinking_service.py#L973)在正常路径共享一次收件箱刷新。宽捕获首句为 pass 的分支从 12 个降到 1 个，部分可选功能已记录匿名错误类型。

**还值得处理的六处。**

1. **事件类型尚未约束数据。** [四种 TypedDict](../../server/thinking_service.py#L93) 在服务端只找到了定义，[ThinkingEvent.data](../../server/thinking_service.py#L125)仍为普通字典。建议为高风险的 done、error、checkpoint 建带事件名的联合类型或带类型的构造函数。用静态检查验证漏填 completion_reason 或载荷错配会报错。
2. **把入库规则与入口语义分开。** [批量写入](../../server/inbox.py#L148)和[单份写入](../../server/inbox.py#L190)仍各写一套批次及文档 INSERT。可以共用事务内写行函数，保留批量预览校验、去重计数和单份复用既有 ID 的不同语义。
3. **集中剩余的插件 SQL。** 10 处中，7 处位于[写作插件](../../server/plugins/writing.py#L443)，3 处位于[Agent 引用查询](../../server/plugins/agent_api.py#L829)。先整理任务重试的条件更新，再整理引用与切片批量读取。保留调用方外层事务，避免为了层次整齐新增提交点。
4. **避免两套记忆调用入口并存。** 未在 server 中找到 [MemoryService](../../server/memory/service.py#L15) 的实例化。主流已有[公开 embedder 兼容入口](../../server/thinking_service.py#L233)，[卡片问答](../../server/plugins/thinking.py#L1144)仍直接读取私有字段。应选定生产入口，先迁一个用例，再决定是否保留未接入的服务类。
5. **把重复资格规则变成可验证的对照。** [迁移 28](../../server/migrations.py#L633)分别对全文索引、向量和单元执行相似的来源判断，运行时另有[孤儿清理](../../server/memory/index/cascade.py#L375)。已分发的迁移应保持原样。用同一组有效、撤回、被替代和已删除来源，验证迁移与运行时保留的对象一致。避免让历史迁移调用未来会变化的业务代码。
6. **工程检查要能从干净检出运行。** [现有 CI](../../.github/workflows/desktop.yml#L120)已加入架构、备份、布局和写路由回归，但 [PR 路径过滤](../../.github/workflows/desktop.yml#L13) 未涵盖只修改架构测试或 Lite 写入端的情况。当前 10 个 server Python 文件以及两个测试文件尚未跟踪。只交付已跟踪差异会漏掉服务及回归。另有 2,302 行的架构测试文件，可按 Lite、思考流、Cascade、生命周期拆分，保持收集到的用例与 CI 执行范围一致。

## 六、验证证据和后续验收

### 执行结果

| 项目 | 本轮结果 | 范围说明 |
| --- | --- | --- |
| Python 3.12.13 全量 | **1,971 通过，13 失败，45 跳过**，1 条警告，209.56 秒 | 共 2,029 项。与二轮失败标识逐一比较，13 项完全一致 |
| 架构回归、布局升级、写路由与 OpenAPI | **58 通过**，1 条警告，8.93 秒 | 上轮同组 48 项。已计入全量，不重复累加 |
| Node | Pi 2/2、桌面 60/60，共享内核和框架均通过 | 无成品安装包冒烟 |
| 契约与分发 | OpenAPI 127 条路径、140 个操作。Android 两份冻结规范一致，两个插件的六份 Python 副本与源文件一致 | 比较文件与接口快照，未对全部操作逐一发请求 |
| 新增边界 | C1 至 C8 按上述步骤在隔离环境复现 | 临时脚本和合成数据，未将失败用例加入用户仓库 |

**13 项失败的边界。** [文件解析](../../tests/test_inbox_extract.py) 9 项、[Agent API](../../tests/test_agent_api.py) 2 项、[MCP CLI](../../tests/test_pensieve_mcp_cli.py) 2 项。12 项涉及解析进程启动或监控失败。完整堆栈可见 [子进程统计](../../server/inbox_extract.py#L371) 中 psutil 枚举进程时遭到 macOS sysctl 权限拒绝。另 1 项为 [桌面自动合入](../../tests/test_pensieve_mcp_cli.py#L925)仍返回临时文献 ID。该项不能仅凭同组日志归为权限问题。保留原监控、超时和内存断言，在允许枚举测试子进程的环境重跑。警告来自 Starlette TestClient 的 httpx 弃用提示。

未访问个人业务库。未执行真实 SGLang 推理、整套浏览器端到端、真实网络断连、生产负载压测及安装包验证。未修改业务代码、测试、迁移或前两轮评审，未提交 Git。

### 建议的下一轮验收顺序

1. 先补旧副库身份转换的四组回归，再修 C1。保留原账本和原始数据，禁止未经核实批量去重。
2. 统一活动图的选择和冲突处理，再覆盖 C2、C3、C4。重点验证跨重启、跨恢复和交错提交后真实读出的内容。
3. 分别修深链、MCP 结果和生命周期，三项可独立验证、独立回退。新增断言覆盖外部可观察行为，保留原专项用例。
4. 对 C8 做增量读取对照后再迁移文件。提交前从干净检出复跑专项与全量，在受支持桌面环境确认剩余 13 项。

### 可重复执行的仓库测试

从仓库根目录运行。以下入口重跑已有的测试，新增 C1 至 C8 的场景尚需按正文固化。

```bash
review_tmp="$(mktemp -d)"
mkdir -p "$review_tmp/home" "$review_tmp/data"
export HOME="$review_tmp/home"
export PENSIEVE_DATA_DIR="$review_tmp/data"
export PENSIEVE_DB="$review_tmp/data/default.db"
.venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_architecture_review_fixes.py \
  tests/test_t14_existing_layout_upgrade.py \
  tests/test_mobile_sync_write_coverage.py::test_every_registered_write_route_has_a_real_case \
  tests/test_mobile_sync_write_coverage.py::test_live_openapi_matches_committed_spec
.venv/bin/python -m pytest -q --tb=short -p no:cacheprovider
node tests/test-core.mjs
node tests/test-framework.mjs
npm test --prefix agent-runtime
npm test --prefix clients/desktop
```

## 附录 · 全部 89 个后端 Python 文件

★ 表示复评时尚未跟踪。较二轮列为物理行差值，0 只表示总行数相同。表中最长函数可以跳转至定义。文件以目录分组，组内按行数降序排列。

### 根层 · 32 个文件

| 文件 | 行 | 较二轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/thinking_graph.py](../../server/thinking_graph.py) | 7,798 | +57 | 187 | [`stream_graph_ops`](../../server/thinking_graph.py#L6937) · 379 | 36 | 4 |
| [server/db.py](../../server/db.py) | 3,033 | 0 | 103 | [`purge_source`](../../server/db.py#L2808) · 226 | 198 | 12 |
| [server/routing_dataset.py](../../server/routing_dataset.py) | 2,659 | 0 | 41 | [`build_ibis_option_weighing_record`](../../server/routing_dataset.py#L749) · 245 | 21 | 0 |
| [server/lite_sync.py](../../server/lite_sync.py) ★ | 2,227 | +1,185 | 38 | [`_commit_single_board`](../../server/lite_sync.py#L1351) · 441 | 30 | 7 |
| [server/thinking_io.py](../../server/thinking_io.py) | 1,834 | 0 | 44 | [`render_board_svg`](../../server/thinking_io.py#L1584) · 181 | 0 | 0 |
| [server/thinking_service.py](../../server/thinking_service.py) ★ | 1,710 | +217 | 20 | [`iter_thinking_stream_events`](../../server/thinking_service.py#L739) · 672 | 0 | 9 |
| [server/backup.py](../../server/backup.py) | 1,051 | +51 | 16 | [`validate_references`](../../server/backup.py#L306) · 487 | 16 | 0 |
| [server/dataset_service.py](../../server/dataset_service.py) | 968 | +21 | 17 | [`answer_question`](../../server/dataset_service.py#L223) · 163 | 8 | 0 |
| [server/migrations.py](../../server/migrations.py) | 881 | +124 | 6 | [`run_migrations`](../../server/migrations.py#L845) · 37 | 0 | 1 |
| [server/agent_service.py](../../server/agent_service.py) | 792 | -12 | 16 | [`summarize_with_runtime`](../../server/agent_service.py#L616) · 177 | 0 | 2 |
| [server/questions.py](../../server/questions.py) | 516 | 0 | 15 | [`generate_llm_cases`](../../server/questions.py#L379) · 91 | 0 | 1 |
| [server/gateway_tuning.py](../../server/gateway_tuning.py) | 500 | +3 | 12 | [`trigger_gateway_tuning_run`](../../server/gateway_tuning.py#L330) · 106 | 0 | 2 |
| [server/inbox_extract.py](../../server/inbox_extract.py) | 467 | 0 | 20 | [`_check_package`](../../server/inbox_extract.py#L121) · 64 | 0 | 2 |
| [server/mcp_registry.py](../../server/mcp_registry.py) | 464 | 0 | 5 | [`locate_mcp_app_html`](../../server/mcp_registry.py#L394) · 21 | 0 | 0 |
| [server/main.py](../../server/main.py) | 451 | -4 | 28 | [`create_app`](../../server/main.py#L87) · 350 | 0 | 1 |
| [server/events.py](../../server/events.py) | 435 | 0 | 25 | [`_stage_locked`](../../server/events.py#L280) · 33 | 0 | 0 |
| [server/agent_runtime.py](../../server/agent_runtime.py) | 403 | +19 | 9 | [`complete`](../../server/agent_runtime.py#L229) · 175 | 0 | 1 |
| [server/capture.py](../../server/capture.py) | 355 | 0 | 13 | [`reconcile`](../../server/capture.py#L213) · 83 | 11 | 0 |
| [server/template.py](../../server/template.py) | 339 | 0 | 10 | [`parse_template`](../../server/template.py#L104) · 122 | 0 | 0 |
| [server/inbox.py](../../server/inbox.py) | 324 | +81 | 12 | [`find_or_ingest_document`](../../server/inbox.py#L190) · 79 | 15 | 0 |
| [server/evidence.py](../../server/evidence.py) | 316 | 0 | 6 | [`validate_evidence_list`](../../server/evidence.py#L111) · 88 | 0 | 0 |
| [server/personal.py](../../server/personal.py) | 290 | 0 | 10 | [`to_dataset_item`](../../server/personal.py#L206) · 45 | 0 | 0 |
| [server/schema.py](../../server/schema.py) | 263 | 0 | 8 | [`validate_row`](../../server/schema.py#L139) · 84 | 0 | 0 |
| [server/extract_personal.py](../../server/extract_personal.py) | 261 | 0 | 5 | [`extract_personal_handler`](../../server/extract_personal.py#L189) · 73 | 0 | 0 |
| [server/jobs.py](../../server/jobs.py) | 213 | 0 | 10 | [`run_once`](../../server/jobs.py#L108) · 77 | 0 | 2 |
| [server/question_gen.py](../../server/question_gen.py) | 212 | 0 | 7 | [`generate_confirmation_group`](../../server/question_gen.py#L48) · 52 | 0 | 0 |
| [server/desktop.py](../../server/desktop.py) | 203 | 0 | 8 | [`main`](../../server/desktop.py#L128) · 72 | 0 | 4 |
| [server/auth.py](../../server/auth.py) | 147 | 0 | 12 | [`client_key`](../../server/auth.py#L109) · 18 | 0 | 0 |
| [server/spans.py](../../server/spans.py) | 147 | 0 | 6 | [`validate_wire_spans`](../../server/spans.py#L39) · 42 | 0 | 0 |
| [server/agentjev.py](../../server/agentjev.py) | 84 | 0 | 3 | [`to_agentjev_case`](../../server/agentjev.py#L27) · 54 | 0 | 0 |
| [server/paths.py](../../server/paths.py) | 24 | 0 | 1 | [`_env_path`](../../server/paths.py#L11) · 8 | 0 | 0 |
| [server/__init__.py](../../server/__init__.py) | 0 | 0 | 0 | — | 0 | 0 |

### plugins · 14 个文件

| 文件 | 行 | 较二轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/plugins/agent_api.py](../../server/plugins/agent_api.py) | 1,889 | +55 | 31 | [`agent_mcp_call`](../../server/plugins/agent_api.py#L1702) · 185 | 3 | 1 |
| [server/plugins/thinking.py](../../server/plugins/thinking.py) | 1,527 | -68 | 34 | [`stream_thinking_card_chat`](../../server/plugins/thinking.py#L1106) · 183 | 0 | 7 |
| [server/plugins/diary.py](../../server/plugins/diary.py) | 1,001 | 0 | 34 | [`_claim_extract`](../../server/plugins/diary.py#L475) · 104 | 0 | 5 |
| [server/plugins/routing_dataset.py](../../server/plugins/routing_dataset.py) | 768 | +3 | 11 | [`capture_thinking_routing_case`](../../server/plugins/routing_dataset.py#L346) · 148 | 0 | 1 |
| [server/plugins/writing.py](../../server/plugins/writing.py) | 698 | 0 | 24 | [`submit_diary`](../../server/plugins/writing.py#L327) · 90 | 7 | 1 |
| [server/plugins/review.py](../../server/plugins/review.py) | 481 | 0 | 15 | [`review_item`](../../server/plugins/review.py#L238) · 40 | 0 | 0 |
| [server/plugins/mobile_sync.py](../../server/plugins/mobile_sync.py) | 384 | 0 | 20 | [`_install_openapi_contract`](../../server/plugins/mobile_sync.py#L320) · 38 | 0 | 2 |
| [server/plugins/imports.py](../../server/plugins/imports.py) | 289 | 0 | 7 | [`preview_import`](../../server/plugins/imports.py#L92) · 111 | 0 | 0 |
| [server/plugins/export.py](../../server/plugins/export.py) | 172 | 0 | 4 | [`get_export`](../../server/plugins/export.py#L105) · 41 | 0 | 0 |
| [server/plugins/inbox.py](../../server/plugins/inbox.py) | 107 | 0 | 7 | [`extract`](../../server/plugins/inbox.py#L55) · 23 | 0 | 0 |
| [server/plugins/judgments.py](../../server/plugins/judgments.py) | 103 | 0 | 10 | [`batch_cases`](../../server/plugins/judgments.py#L89) · 12 | 0 | 0 |
| [server/plugins/mobile_sync_contract.py](../../server/plugins/mobile_sync_contract.py) | 74 | 0 | 6 | [`_localize`](../../server/plugins/mobile_sync_contract.py#L42) · 8 | 0 | 0 |
| [server/plugins/__init__.py](../../server/plugins/__init__.py) | 33 | 0 | 0 | — | 0 | 0 |
| [server/plugins/meta.py](../../server/plugins/meta.py) | 28 | 0 | 1 | [`meta`](../../server/plugins/meta.py#L19) · 7 | 0 | 0 |

### memory · 13 个文件

| 文件 | 行 | 较二轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/memory/index/cascade.py](../../server/memory/index/cascade.py) ★ | 1,337 | +268 | 42 | [`hybrid_search`](../../server/memory/index/cascade.py#L1153) · 185 | 27 | 1 |
| [server/memory/reference_store.py](../../server/memory/reference_store.py) | 721 | +3 | 13 | [`split_document_chunks_with_offsets`](../../server/memory/reference_store.py#L79) · 135 | 14 | 1 |
| [server/memory/profile_kb.py](../../server/memory/profile_kb.py) | 431 | +2 | 10 | [`retrieve_knowledge_context`](../../server/memory/profile_kb.py#L355) · 77 | 7 | 0 |
| [server/memory/adapter.py](../../server/memory/adapter.py) | 388 | -14 | 14 | [`recall`](../../server/memory/adapter.py#L152) · 129 | 8 | 0 |
| [server/memory/sidecar_rag.py](../../server/memory/sidecar_rag.py) | 259 | +6 | 5 | [`retrieve`](../../server/memory/sidecar_rag.py#L111) · 149 | 0 | 0 |
| [server/memory/index/tokenizer.py](../../server/memory/index/tokenizer.py) ★ | 187 | 0 | 9 | [`split_markdown_chunks`](../../server/memory/index/tokenizer.py#L131) · 57 | 0 | 0 |
| [server/memory/tracks/guard.py](../../server/memory/tracks/guard.py) ★ | 177 | 0 | 3 | [`filter_dataset_items`](../../server/memory/tracks/guard.py#L20) · 66 | 3 | 0 |
| [server/memory/index/quant1bit.py](../../server/memory/index/quant1bit.py) ★ | 153 | 0 | 11 | [`hybrid_fuse_score`](../../server/memory/index/quant1bit.py#L124) · 30 | 0 | 0 |
| [server/memory/index/embedder.py](../../server/memory/index/embedder.py) ★ | 150 | 0 | 5 | [`__init__`](../../server/memory/index/embedder.py#L40) · 58 | 0 | 3 |
| [server/memory/service.py](../../server/memory/service.py) ★ | 86 | 0 | 6 | [`retrieve_sidecar`](../../server/memory/service.py#L55) · 19 | 2 | 0 |
| [server/memory/index/__init__.py](../../server/memory/index/__init__.py) ★ | 54 | 0 | 0 | — | 0 | 0 |
| [server/memory/tracks/__init__.py](../../server/memory/tracks/__init__.py) ★ | 5 | 0 | 0 | — | 0 | 0 |
| [server/memory/__init__.py](../../server/memory/__init__.py) | 1 | 0 | 0 | — | 0 | 0 |

### sync · 13 个文件

| 文件 | 行 | 较二轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/sync/service.py](../../server/sync/service.py) | 2,130 | 0 | 70 | [`_create_draft`](../../server/sync/service.py#L620) · 98 | 35 | 1 |
| [server/sync/details.py](../../server/sync/details.py) | 2,076 | 0 | 58 | [`capture_current`](../../server/sync/details.py#L210) · 356 | 0 | 0 |
| [server/sync/bootstrap.py](../../server/sync/bootstrap.py) | 1,602 | 0 | 70 | [`_run_read_model_worker`](../../server/sync/bootstrap.py#L1125) · 74 | 31 | 4 |
| [server/sync/snapshots.py](../../server/sync/snapshots.py) | 1,170 | 0 | 35 | [`_read_sparse_page`](../../server/sync/snapshots.py#L853) · 109 | 14 | 0 |
| [server/sync/schema.py](../../server/sync/schema.py) | 846 | 0 | 2 | [`canonical_json`](../../server/sync/schema.py#L212) · 7 | 0 | 0 |
| [server/sync/repository.py](../../server/sync/repository.py) | 773 | 0 | 24 | [`_bootstrap_read_model`](../../server/sync/repository.py#L324) · 417 | 7 | 0 |
| [server/sync/journal.py](../../server/sync/journal.py) | 737 | 0 | 25 | [`record`](../../server/sync/journal.py#L145) · 344 | 35 | 0 |
| [server/sync/retention.py](../../server/sync/retention.py) | 600 | 0 | 17 | [`sweep`](../../server/sync/retention.py#L243) · 107 | 8 | 1 |
| [server/sync/_bootstrap_worker.py](../../server/sync/_bootstrap_worker.py) | 288 | 0 | 9 | [`_build`](../../server/sync/_bootstrap_worker.py#L162) · 86 | 4 | 2 |
| [server/sync/cursors.py](../../server/sync/cursors.py) | 199 | 0 | 9 | [`_assert_payload`](../../server/sync/cursors.py#L80) · 60 | 3 | 1 |
| [server/sync/capture_processing.py](../../server/sync/capture_processing.py) | 186 | 0 | 5 | [`_resolve`](../../server/sync/capture_processing.py#L81) · 55 | 3 | 0 |
| [server/sync/receipts.py](../../server/sync/receipts.py) | 136 | 0 | 7 | [`stored_result`](../../server/sync/receipts.py#L66) · 35 | 0 | 0 |
| [server/sync/__init__.py](../../server/sync/__init__.py) | 36 | 0 | 0 | — | 0 | 0 |

### judgments · 10 个文件

| 文件 | 行 | 较二轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/judgments/repository.py](../../server/judgments/repository.py) | 339 | 0 | 15 | [`save_case`](../../server/judgments/repository.py#L162) · 58 | 32 | 0 |
| [server/judgments/exports.py](../../server/judgments/exports.py) | 247 | 0 | 15 | [`preview`](../../server/judgments/exports.py#L94) · 46 | 8 | 0 |
| [server/judgments/api_schema.py](../../server/judgments/api_schema.py) | 224 | 0 | 6 | [`bound_result`](../../server/judgments/api_schema.py#L125) · 8 | 0 | 0 |
| [server/judgments/schema.py](../../server/judgments/schema.py) | 211 | 0 | 3 | [`consistent_choice`](../../server/judgments/schema.py#L123) · 26 | 0 | 0 |
| [server/judgments/review.py](../../server/judgments/review.py) | 178 | 0 | 7 | [`answer_case`](../../server/judgments/review.py#L79) · 40 | 8 | 0 |
| [server/judgments/batch.py](../../server/judgments/batch.py) | 124 | 0 | 6 | [`read_batch`](../../server/judgments/batch.py#L72) · 53 | 2 | 0 |
| [server/judgments/compiler.py](../../server/judgments/compiler.py) | 110 | 0 | 2 | [`compile_cases`](../../server/judgments/compiler.py#L28) · 83 | 2 | 0 |
| [server/judgments/processing.py](../../server/judgments/processing.py) | 63 | 0 | 3 | [`register_processing`](../../server/judgments/processing.py#L18) · 46 | 5 | 1 |
| [server/judgments/adapters.py](../../server/judgments/adapters.py) | 26 | 0 | 1 | [`encode`](../../server/judgments/adapters.py#L9) · 18 | 0 | 0 |
| [server/judgments/__init__.py](../../server/judgments/__init__.py) | 1 | 0 | 0 | — | 0 | 0 |

### datasets · 3 个文件

| 文件 | 行 | 较二轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/datasets/export.py](../../server/datasets/export.py) | 308 | 0 | 12 | [`split_by_source_group`](../../server/datasets/export.py#L60) · 83 | 0 | 0 |
| [server/datasets/export_service.py](../../server/datasets/export_service.py) | 148 | 0 | 4 | [`publish_personal_export`](../../server/datasets/export_service.py#L100) · 49 | 1 | 0 |
| [server/datasets/__init__.py](../../server/datasets/__init__.py) | 1 | 0 | 0 | — | 0 | 0 |

### pensieve · 4 个文件

| 文件 | 行 | 较二轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/pensieve/modules.py](../../server/pensieve/modules.py) | 185 | +14 | 6 | [`attach_modules`](../../server/pensieve/modules.py#L133) · 53 | 0 | 2 |
| [server/pensieve/container.py](../../server/pensieve/container.py) | 51 | 0 | 6 | [`resolve`](../../server/pensieve/container.py#L23) · 14 | 0 | 0 |
| [server/pensieve/deps.py](../../server/pensieve/deps.py) | 19 | 0 | 2 | [`service_dep`](../../server/pensieve/deps.py#L13) · 7 | 0 | 0 |
| [server/pensieve/__init__.py](../../server/pensieve/__init__.py) | 10 | 0 | 0 | — | 0 | 0 |
