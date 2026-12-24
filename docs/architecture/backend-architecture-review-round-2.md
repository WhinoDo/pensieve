# Pensieve 后端架构复评 · 第二轮

2026-12-24 · `main` · HEAD `770f030` 加本地工作区 · 对照 [首轮评审](backend-architecture-review.md)

## 结论与合并建议

**建议先解决 Lite 同步的四种一致性问题，再验收离线合入。** 本轮已经修通首轮最关键的日记清除路径、提取任务终态和接口集成检查。HTTP 与 Agent 开始共用同一条思考流，插件之间的循环依赖也有了回归保护。下一步最值得做的是把“看见了什么、成功导入了什么、允许恢复什么”分开记录。目前它们都由同一组已导入 ID 推断，正常同步可用，解析失败、删除和升级交错时就会产生错误。

| 优先级 | 编号 | 复测结果 | 应达到的行为 |
| --- | --- | --- | --- |
| P1 | A1 | 解析失败后删除画板，再次失败仍重建空画板 | 旧任务重试不撤销用户删除 |
| P1 | A2 | 解析重试成功，两个节点仍持有临时文献 ID | 报成功后所有关联节点都能解析到正式文献 |
| P1 | A3 | 同一秒保存两版，主库正文停在第一版，检查点已到第二版 | 无桌面冲突时，正文和最新快照指向同一版 |
| P1 | A4 | 旧库已同步状态未转入新账本，丢失 JSON 后已删画板重现 | 升级后的无变化同步也建立可靠账本 |
| P1，适用于含旧残留的库 | B1 | 构造旧版残留后升级，派生表仍有已删正文 | 对可能使用过旧实现的库执行一次可重入清理 |
| P2 | B2、B3 | 慢对账删掉新索引，Agent 会把部分生成结果保存为活动检查点 | 防止过期覆盖，明确部分成功的保存语义 |
| P2 | B4、B5 | 画板列表受无关历史拖累，同一模块启动到一半缺少清理 | 限定查询范围，按已取得的资源回收 |

P1 表示建议在交付相关功能前处理，P2 表示在下一轮改造中纳入验收。B3 的业务取舍需要明确，不能仅凭一次故障模拟判定产品禁止部分保存。两轮都包含未提交文件，以下描述的是当前可观察行为，不能把全部问题归因于本次改动。

## A · 离线副库到桌面主库

[桌面启动](../../server/desktop.py#L137) 默认自动执行同步。下面均使用独立临时主库、副库和状态文件，普通文本即可复现，独立于真实 PDF 解析进程的环境限制。[已有测试](../../tests/test_architecture_review_fixes.py#L537) 已覆盖新库同名画板隔离、丢失或损坏镜像、只改时间戳以及新增检查点。以下场景补充失败重试和升级路径。

### A1 · 旧文献重试会清除画板删除标记

**触发过程**　使用 `LiteBoardStore.attach_reference` 创建含一篇文献的画板。让文献解析函数抛出一次可重试异常。首次同步成功写入画板和一个检查点，文献未导入。在桌面调用 `delete_thinking_board`，确认主库画板为 0 且账本有删除时间。副库完全不变，继续让解析失败，再同步一次。

| 时点 | 主库画板 | 检查点 | 账本 deleted_at | 本轮文献成功数 |
| --- | ---: | ---: | --- | ---: |
| 第一次同步 | 1 | 1 | 空 | 0 |
| 桌面删除 | 0 | 0 | 有值 | — |
| 原样重试 | 1 | 0 | 空 | 0 |

**原因**　[计算待处理 ID](../../server/lite_sync.py#L656) 只扣除成功项，失败的旧引用一直处于待处理状态。[删除判断](../../server/lite_sync.py#L686) 把待处理项当成了删除后新增的内容。[解析失败](../../server/lite_sync.py#L762) 仅记录错误，随后仍会[创建目标画板](../../server/lite_sync.py#L845)并[清空删除时间](../../server/lite_sync.py#L987)。

**修复与验收**　账本分开保存已观察的来源版本和成功导入的对象。删除时固定已观察边界，已有失败项不能单独触发恢复。仅当符合现有恢复规则的新内容成功提交时解除删除标记。补测同一旧文献持续失败、后来解析成功、删除后确有新检查点三组情况。前两组保持 0 块画板，第三组只创建一次，并核对被删除内容不会因重试一起回流。

### A2 · 文献成功补入后，已保存的图仍引用离线 ID

用纯文本挂载一篇资料，再通过 `push_cards` 增加一张引用同一资料的事实卡。只在第一次同步中让 [文献解析](../../server/lite_sync.py#L414) 抛出异常，之后恢复正常实现。读取 `list_checkpoints` 返回的最新图，分别核对文献节点与事实节点的 `ref_doc_ids`。

| 同步轮次 | 导入检查点 | 导入文献 | 错误数 | 主库映射与图中引用 |
| --- | ---: | ---: | ---: | --- |
| 首次失败 | 2 | 0 | 1 | 两节点保留 `litedoc-…`，暂无映射 |
| 恢复解析 | 0 | 1 | 0 | 映射表已有 `src-…`，两节点仍是 `litedoc-…` |
| 再次重放 | 0 | 0 | 0 | 旧引用未被修复 |

**原因**　[映射缺失时保留原 ID](../../server/lite_sync.py#L456)，[重写图引用](../../server/lite_sync.py#L915) 位于新增检查点循环内。补入文献只更新映射和绑定，已经计入进度的检查点不再进入循环。仅检查导入计数或映射表会得到错误的成功结论。

**修复与验收**　优先保存未解析依赖清单，按来源库、文献和检查点关联。缺资料时允许独立卡片继续导入，受影响的图暂缓发布或显式标为待解析。若历史已经对外可见，追加一次可去重的修复检查点，保留旧分支与冻结前缀。验收需核对最新图的来源节点、事实节点、证据来源、绑定表及备份恢复后的读取结果。第三轮重放不得新增文档或检查点。可扩展 [现有首轮成功用例](../../tests/test_agent_api.py#L751)。

### A3 · 同秒第二次保存被记为已消费，正文没有更新

[副库时间](../../tools/pensieve_lite_store.py#L28) 去掉微秒。把时钟固定到同一秒，对同一画板先保存正文 `first` 并同步，再保存 `second` 并同步。第二次返回 `boards_updated=0`、`checkpoints_imported=1`、`errors=[]`。副库正文是 `second`，主库正文是 `first`，两个快照依次为 `first` 和 `second`。第三次同步全部计数为 0。

[元数据比较](../../server/lite_sync.py#L669)和[更新现有画板](../../server/lite_sync.py#L864)均要求时间严格变大，而新检查点有独立 ID，写入后就被记作已处理。[Agent 读取快照](../../server/agent_service.py#L211) 会同时返回画板和最新图，后续生成有可能把旧正文与新图配在一起。

**修复与验收**　为副库保存动作分配单调递增的版本，同时保存上次合入后目标内容的摘要或版本。来源推进且桌面未改时整版更新，双端均改时显式保留冲突。直接放宽为 `>=` 可能覆盖桌面编辑。覆盖同秒写入、时间回拨、桌面同时编辑、仅修改标题和重复同步。旧副库可结合新检查点身份和内容摘要判断变化。

### A4 · 旧 JSON 进度没有在无变化同步时迁入 SQLite

用前 26 项迁移构造旧库，写入一块画板和一个已导入的活动检查点，配套旧版按画板 ID 索引的 JSON 进度。重开主库后实际应用了迁移 27。第一次同步没有增量，`lite_sync_ledger` 行数仍为 **0**。再删除画板、移走临时 JSON、同步未变化的副库，结果新增 **1 块画板和 1 个检查点**。这是合成的旧布局夹具，未运行历史安装包。

[兼容读取](../../server/lite_sync.py#L249) 标出了 `from_db=False`，但[无增量分支](../../server/lite_sync.py#L671)提前返回。[桌面删除](../../server/thinking_graph.py#L3449) 只能更新已经存在的账本行。即使 [v17 备份](../../server/backup.py#L86) 支持保存账本，也无法保存从未写进去的记录。

**修复与验收**　在跳过无变化对象之前，核对旧 ID、主库对象和来源归属，同事务补录进度、文献映射及可确定的已删除状态。两个副库都声称同一旧 ID 时应保留冲突记录，避免猜测归属。覆盖升级后立即备份恢复、删除镜像、损坏镜像、重复迁移和目标已不存在。无变化回放应保持业务表行数不变，账本首次补齐，之后稳定。

**来源移动也需要明确规则。** 另一次实验将已导入并在主库删除的副库文件原样改名，再指定新路径同步，重建 1 块画板、2 个检查点。[来源识别](../../server/lite_sync.py#L186) 优先读取 `store_meta.store_id`，但[当前副库建表](../../tools/pensieve_lite_store.py#L294)没有创建该身份，最终使用绝对路径。建议由副库写入端首次创建稳定 ID，主库继续只读副库。分别定义移动、备份还原和主动克隆的身份语义，再决定何时沿用旧账本。

## B · 数据生命周期、思考服务与性能

### B1 · 新删除路径已修，历史残留还需要处理

[永久清除](../../server/db.py#L2862) 已在业务事务内调用 [Cascade 清理](../../server/memory/index/cascade.py#L286)，按修订、日记元数据、派生条目及关联记忆清理。[即时清除](../../tests/test_architecture_review_fixes.py#L75)与[并发清除和回滚](../../tests/test_architecture_review_fixes.py#L180)回归通过。首轮 P0 对当前删除操作可以关闭。

**适用范围**　仅影响使用过旧索引实现、已经留下残留的数据库。用 v26 临时库建立一条日记索引，模拟旧清除路径未执行新增清理函数，得到 0 条修订、1 条索引单元。升级到 v27 后仍有 0 条修订、1 条单元、1 条 FTS 记录。[迁移 27](../../server/migrations.py#L608) 只处理 Pin 与 Lite 账本。此实验验证升级不会主动清理旧数据，未证明已发布版本或个人库一定存在残留，也未证明这些内容能通过正常查询返回。

**建议**　若旧实现已被实际使用，增加一次性派生数据修复，按来源复核后仅删除孤儿单元、FTS 与向量，或让可重建缓存失效。保留有效来源和业务表，不回改已发布迁移。应在首次可查询前完成或明确隔离旧索引。验收用一条孤儿和一条有效记录对照，覆盖中断重跑及尚未开启检索的启动流程。若旧实现从未分发，保留升级夹具即可，不必给所有用户增加全库重建成本。

### B2 · 先开始的索引对账可能删除后来新增的有效单元

[日记同步](../../server/memory/index/cascade.py#L490) 在写事务前读取并分块。[存活校验](../../server/memory/index/cascade.py#L537) 只查本轮候选，可以挡住已删除来源回写。[集合对账](../../server/memory/index/cascade.py#L387) 却用本次候选集合与事务开始时该用户的全部同类单元做差集。一个仍然有效的新来源可能仅仅因为旧任务没读到它而被清理。

1. 仅有日记 A，让线程一读完并在进入 `reconcile_kind` 前通过事件闩锁暂停。
2. 新建日记 B 和修订，线程二完成同步，主库中有 2 个索引单元。
3. 放行线程一，返回 `unchanged=1, deleted=1`。此时有 2 条修订、1 条索引单元、1 条 FTS 记录。再次全量同步补回 1 条。

影响是下次同步前可能漏召回、产生重复计算。源日记完整。建议给同一所有者、同类来源的对账引入版本校验，来源变更则重新计算，或在事务内按权威来源复核待删除集合。避免长时间持锁切块。验收同时覆盖新增、替换、撤回和永久删除，两个任务交换提交顺序，最终结果应等于最后一次权威快照。其他种类也调用同一对账函数，此次实际交错实验只覆盖日记。

### B3 · Agent 在生成中途报错后仍会补存

让 [MockThinkingEngine](../../server/thinking_graph.py#L6790) 的流式客户端转发第一个真实模拟操作，随后抛出 `RuntimeError`。在空画板上调用 [collect_thinking_cards](../../server/agent_service.py#L311)，传入 `persist_board_id` 和完整句子。得到 `ok=True, persisted=True, ops_count=1`，同时有一条错误警告，库中新增一个检查点。

[流服务异常分支](../../server/thinking_service.py#L951) 发送错误和结束事件，跳过正常保存。[Agent 补存](../../server/agent_service.py#L403) 只要求有目标、节点和操作且尚无检查点，并未区分“正常结束但未自动保存”和“生成失败”。[返回体](../../server/agent_service.py#L427) 将错误放进 warnings，依赖成功标记的调用方容易继续使用半成品。

建议由流服务明确返回完成原因，区分正常结束、跳过、失败和取消。默认只在正常完成时补存。若产品允许恢复半成品，给它独立的草稿状态和可识别的部分成功结果。HTTP 与 Agent 都应记录同样的终止原因，并分别断言零操作失败、一个操作后失败、消费者断连、正常但未达自动保存条件时的活动检查点数量。断连分支尚未做真实网络实测。

### B4 · 画板列表只查一次，仍会处理无关日记的历史

[列表 SQL](../../server/thinking_graph.py#L3290) 用窗口函数对全部活动检查点分组排序，然后关联画板。原先每块画板单查一次的问题已解决，[现有回归](../../tests/test_architecture_review_fixes.py#L1011) 验证了 SELECT 次数。下面固定只有一块空画板，向不同的非画板日记各写一个活动检查点，图为 `{}`。仅在调用列表期间启用 SQLite `set_progress_handler(callback, 100)`。

| 无关活动检查点 | 返回画板数 | 进度回调次数 |
| ---: | ---: | ---: |
| 0 | 1 | 0 |
| 1,000 | 1 | 761 |
| 3,000 | 1 | 2,281 |

回调反映虚拟机工作量，0 表示不足一次回调间隔。它不能换算成线上毫秒数。[MCP 列表](../../server/plugins/agent_api.py#L1764) 还会在异步分发里同步取完所有画板才切前 20 项。[Agent 详情](../../server/agent_service.py#L211) 为找最新图读取并解码全部历史。

**建议**　优先做两版查询对照。第一版先选目标画板，再通过[已有索引](../../server/migrations.py#L424)按画板取最新活动行。第二版先把目标画板集合限制在窗口查询内部。保留同秒时按 rowid 倒序的规则。MCP 将 limit 下推，详情按需读取最新图和总数。对空板、多分支、同秒、归档、坏 JSON 建结果对照，再比较查询计划、工作量和锁持有时间。

### B5 · 同一模块的第二个启动钩子失败，首个资源未释放

[独立装配](../../server/pensieve/modules.py#L84)和[增量挂载](../../server/pensieve/modules.py#L155)均在该模块全部启动钩子完成后才把它放入回收列表。[现有测试](../../tests/test_architecture_review_fixes.py#L1109) 已保护先前完整启动的模块。另用单个模块注册两个启动钩子，第一个记录 start，第二个抛错，关闭钩子记录 release。两种入口都只有 `['start']`。

建议用同一个生命周期辅助函数管理两种入口，让取得资源的钩子立即登记对应的释放动作，按逆序清理并保留原始异常。不宜把所有关闭钩子一律提前注册，尚未初始化的资源可能不能关闭。此项是框架边界实测，未确认当前插件已出现真实资源泄漏。

## C · 首轮 15 项逐项复核

“通过”只指首轮问题所列的主要复现条件。新增边界单独列出。下表区分结构改进和行为验收，避免用单个通过用例替代整个模块的验收。

| 编号 | 状态 | 本轮依据与剩余项 |
| --- | --- | --- |
| R01 清除 | 当前路径通过 | 事务内清索引、失败回滚、旧快照不复活已覆盖。历史残留见 B1，反向竞态见 B2 |
| R02 任务终态 | 通过 | [写作插件](../../server/plugins/writing.py#L79) 声明处理器负责终态，[Worker](../../server/jobs.py#L168) 核对租约后发事件。[分支回归](../../tests/test_architecture_review_fixes.py#L257)通过 |
| R03 Pin 前缀 | 核心通过 | [历史前缀](../../server/thinking_graph.py#L2619)与叶节点更新分开，旧行首次修改前冻结。[分支字节对比](../../tests/test_architecture_review_fixes.py#L375)通过。Agent [默认刷新画像](../../server/agent_service.py#L360) 会使[有效祖先链为空](../../server/thinking_service.py#L823)，建议再确认刷新时显式 Pin 是否应参与当轮 |
| R04 Lite 同步 | 未关闭 | 新主库的来源隔离、账本与常规删除测试通过。A1 至 A4 可独立复现 |
| R05 思考流 | 调用环已解决 | [HTTP](../../server/plugins/thinking.py#L272) 与 [Agent](../../server/agent_service.py#L374) 共用事件流。[独立导入](../../tests/test_architecture_review_fixes.py#L618)和正常结果对照通过，部分失败见 B3 |
| R06 MCP 总结 | 原阻塞通过 | [线程池和取消信号](../../server/plugins/agent_api.py#L1742) 已接入。[慢调用和任务取消](../../tests/test_architecture_review_fixes.py#L692)通过，真实断网和提交临界点尚未覆盖 |
| R07 运行时错误 | 主要路径通过 | [错误分类与输出测试](../../tests/test_architecture_review_fixes.py#L773)通过。未知结构化错误码仍可透传，见 D3 |
| R08 集成检查 | 通过 | [统一表分类](../../server/backup.py#L172)、[迁移演练](../../tests/test_architecture_review_fixes.py#L1210)、[写路由本地表说明](../../tests/test_mobile_sync_write_coverage.py#L2735)及 OpenAPI 一致性均通过。首轮 17 项布局失败和 1 项路由缺项未重现 |
| R09 文献挂载 | 原子性通过 | [HTTP 和 MCP 测试](../../tests/test_architecture_review_fixes.py#L889)覆盖缺画板、缺父节点、无效锚点、写失败与复用，原 404 残留未重现。真实 PDF 仍受执行环境影响 |
| R10 文件过长 | 部分改善 | 路由变薄，仍有 15 个千行文件和 946 行主函数。见 D1 |
| R11 数据访问 | 部分改善 | [导入批量查](../../server/plugins/imports.py#L109)、[记忆按 ID 查](../../server/memory/adapter.py#L347)、[判断仓储](../../server/plugins/judgments.py#L37)已落地。插件内仍有 14 处直接连接访问 |
| R12 读取成本 | 部分改善 | 画板 N+1 和同哈希元数据更新已修。[祖先链](../../server/thinking_graph.py#L3502)已有单快照，仍逐层查。B4 与同轮重复索引仍需处理 |
| R13 重复逻辑 | 部分改善 | 插件会话校验、拒绝异常初始化、路径来源、判断案例查询已收敛。文献入库、服务门面仍有重复，见 D2 |
| R14 生命周期 | 部分改善 | 已启动模块逆序释放及重复挂载检查通过。同一模块部分启动见 B5 |
| R15 工程门槛 | 部分改善 | [工具清单与分发名称对照](../../tests/test_architecture_review_fixes.py#L1186)通过。现有工作流还没有自动运行这组评审回归 |

## D · 文件长度、重复职责与代码规范

### D1 · 哪些文件值得先拆

计量使用 Python 3.12 AST，覆盖 `git ls-files -co --exclude-standard server` 中的全部 Python 文件。物理行含空行、注释、SQL、提示词和文档字符串。函数含方法和嵌套函数，从定义行计至结束行，父子跨度可能重叠。首轮数据来自当时保存的文档。阈值只用于定位，不能按行数直接推断质量。

| 指标 | 首轮 | 二轮 | 变化 |
| --- | ---: | ---: | ---: |
| Python 文件 / 物理行 | 88 / 50,444 | 89 / 51,883 | +1 / +1,439 |
| 至少 500 行的文件 | 25 | 26 | +1 |
| 至少 1,000 行的文件 | 11 | 15 | +4 |
| 千行文件总行数占比 | 55.0% | 60.3% | +5.3 个百分点 |
| 至少 2,000 行的文件 | 6 | 5 | −1 |
| 函数总数 | 1,381 | 1,414 | +33 |
| 至少 100 / 200 行的函数 | 79 / 18 | 80 / 16 | +1 / −2 |
| db.py 外直接访问 `_conn` 的文件 / 次数 | 35 / 388 | 33 / 390 | −2 / +2 |
| 插件直接访问 `_conn` | 18 | 14 | −4 |
| AST 中的 `Any` 名称 | 1,247 | 1,277 | +30 |
| 宽泛捕获 / 以 pass 开始 | 75 / 10 | 82 / 12 | +7 / +2 |
| 超过 120 字符的行 | 273 | 271 | −2 |

**最有价值的拆分是思考流的调用边界。** 原路由文件从 2,937 行减到 1,595 行，新增服务 1,493 行，两者合计 3,088 行。调用方向改善，核心流程仍集中在一个函数。新增四个千行文件分别是思考服务、Lite 同步、Cascade 和备份。备份刚好 1,000 行，其风险主要来自跨域校验集中在一处。

| 优先顺序 | 现状 | 先提取的职责 | 每次移动都要验证 |
| --- | --- | --- | --- |
| 1 | [lite_sync.py](../../server/lite_sync.py#L535) 656 → 1,042 行，主函数 348 → 508 行 | 将来源快照、增量判断、附件准备、单画板提交分开。先把 A1 至 A4 写成失败测试，再提取无副作用的同步决策 | 数据库和账本一起提交，失败后可重试，JSON 只作兼容镜像 |
| 2 | [thinking_service.py](../../server/thinking_service.py#L279) 主函数 946 行，约占文件 63% | 依次提取输入快照与剪枝决策、上下文构造、模型操作迭代、终态与保存。把首轮生成和修补流共用的操作处理抽出 | 旧前缀字节、事件顺序、保存次数、断连与失败。保留[旁路总预算](../../server/thinking_service.py#L1158)和最终清理 |
| 3 | [thinking_graph.py](../../server/thinking_graph.py#L6790) 7,630 → 7,741 行，186 个函数 | 先迁出 Mock 引擎，再分离[图操作解析](../../server/thinking_graph.py#L755)、[应用](../../server/thinking_graph.py#L1244)、[前缀](../../server/thinking_graph.py#L2940)与持久化 | 兼容原导入、模拟模式、枚举、图归一化及提示词字节 |
| 4 | [db.py](../../server/db.py) 2,919 → 3,033 行，103 个函数 | 先按会话、任务、条目建立小型查询模块。连接管理、嵌套事务和提交后通知继续集中，最后再迁清除闭包 | 使用同一事务连接，失败无部分日志或回执 |
| 5 | [agent_api.py](../../server/plugins/agent_api.py#L995) 1,834 行，挂载函数 271 行 | 将挂载用例提取为可被 HTTP 与 MCP 调用的服务，保留请求模型、权限检查、响应封装 | R09 原子性、复用模式和动态权限不退化 |
| 6 | [cascade.py](../../server/memory/index/cascade.py#L375) 812 → 1,069 行，[backup.py](../../server/backup.py#L282) 校验函数 462 行 | 前者分开来源构造和事务对账，后者按实体分组校验，共用一个恢复入口 | 交错同步、元数据更新不重算向量、坏备份拒绝、恢复后内容一致 |

**暂缓机械拆分的文件。** [sync/service.py](../../server/sync/service.py#L365) 有 2,130 行，最长函数 98 行。先保持准入、回执重放和写入日志边界稳定。[sync/details.py](../../server/sync/details.py#L210) 的 356 行捕获逻辑可先拆纯投影，[bootstrap](../../server/sync/bootstrap.py) 和 [snapshots](../../server/sync/snapshots.py) 按快照与恢复责任分工。[routing_dataset.py](../../server/routing_dataset.py#L2438) 优先量导出锁时长，参考[个人导出](../../server/datasets/export_service.py#L54)分准备、构造和发布，发布时复核授权与撤回。[thinking_io.py](../../server/thinking_io.py) 被两个插件独立分发，拆包需联动构建脚本。[diary.py](../../server/plugins/diary.py#L475) 先分离任务领取与 HTTP 映射。

### D2 · 重复功能的判断与取舍

移除源码位置后，按函数体 AST 完全相同且跨度至少 6 行统计，首轮两组，本轮 **0 组**。该算法看不到不同变量名、额外日志、短函数或同一业务流程的变体。人工核对后仍有以下重复。

| 位置 | 当前问题 | 建议与边界 |
| --- | --- | --- |
| [快捷知识](../../server/plugins/thinking.py#L452)、[思考引用](../../server/plugins/thinking.py#L637)、[Agent](../../server/agent_service.py#L233)、[Lite](../../server/lite_sync.py#L361) | 四处组合预览、哈希查重、批次写入与取回文档，失败重试语义不完全相同 | 共用按内容查找或创建的事务函数，返回文档 ID、是否新建、批次。复用时是否修改知识模式、是否建立绑定由各用例显式决定 |
| [思考路由](../../server/plugins/thinking.py#L257)、[思考服务](../../server/thinking_service.py#L91) | 两种签名做相同 SSE 文本拼接，导读与主流分开维护 | HTTP 层保留一个编码函数，服务只产事件。对中文、多行数据、终帧做字节对照 |
| [会话依赖](../../server/auth.py#L18)、[主应用](../../server/main.py#L124) | 插件已共用鉴权，旧路由还有闭包版本 | 旧路由也使用应用级依赖。移动端错误外壳、Agent 令牌和 Cookie 会话继续分开 |
| [旁路](../../server/memory/sidecar_rag.py#L122)、[背景资料](../../server/memory/profile_kb.py#L372)、[MemoryService](../../server/memory/service.py#L15) | 同轮两个检索入口都可能调用收件箱同步。生产路径未找到该门面的实例化，调用方仍读取私有 [`_embedder`](../../server/thinking_service.py#L743) | 先让同轮检索复用一次来源刷新，分别保留召回范围和最终[状态过滤](../../server/memory/tracks/guard.py#L16)。决定复用现有门面后再迁移调用者 |
| [适配器](../../server/memory/adapter.py#L86)、[迁移](../../server/migrations.py#L210) | 适配器已有存在性检查，缺表时仍自行建表并调用私有提交 | 统一由迁移负责建表，独立夹具显式初始化，避免普通构造函数持有提交权 |
| [Lite 文献映射](../../server/lite_sync.py#L269) | SQLite 按来源分区，但 JSON 映射先全量合入，又在[提交后](../../server/lite_sync.py#L1010)写回全局字典。还会[在事务内逐条读所有已映射正文](../../server/lite_sync.py#L832) | 旧镜像只在归属可确认时导入，按来源隔离，按本轮图实际需要的 ID 批量读取。双来源同文献 ID 的交叉引用风险为静态推断，需补夹具 |

### D3 · 规范与自动化检查

1. **缩小跨层数据的自由度。** [ThinkingEvent](../../server/thinking_service.py#L84) 已有只读外壳，但事件名仍是字符串，载荷为任意字典。优先为图操作、检查点、错误和结束事件定义可区分的类型，补终态原因。外部 JSON 入口保留运行时校验。
2. **统一错误码与业务错误。** [Node](../../agent-runtime/runtime.mjs#L190) 已输出结构化错误。[Python 解析](../../server/agent_runtime.py#L152) 对 code 只做字符格式检查。用合成的 `synthetic_marker` 试验，解析器原样返回该未知码，[总结服务](../../server/agent_service.py#L721) 会把 code 写入提示和日志。建议只对外呈现已登记码，其他归为统一错误并保留关联 ID。此次未观察到真实敏感信息泄漏。[候选审批](../../server/dataset_service.py#L30)仍直接抛 HTTPException，可沿用[领域拒绝基类](../../server/dataset_service.py#L65)并在边界转换。
3. **区分回滚、降级和静默忽略。** 宽泛捕获包含 69 个 Exception 和 13 个 BaseException。事务清理和生命周期中重抛的代码应保留。先核对 12 个以 pass 开头的分支，关键写入失败应能定位，可选降级记录匿名计数。避免通过更换捕获语法改善统计。
4. **让测试使用相同依赖入口。** [运行时请求](../../server/agent_runtime.py#L46) 仍根据 `httpx.post` 是否被替换选择请求路径。改为显式注入 transport，让测试和正式路径经过相同的超时、代理和离线策略。
5. **把已写好的回归接进 CI。** [桌面工作流](../../.github/workflows/desktop.yml#L120) 显式运行六个 Python 测试文件，其中不含此次架构回归。建议独立运行架构回归、迁移、完整备份、移动写入口和 OpenAPI 检查。全量回归使用允许监控测试子进程的环境，保留超时和内存限制断言。
6. **验证干净检出。** 本轮 89 个 Python 文件中 79 个已跟踪、10 个未跟踪。新服务、Lite、索引等文件和 [架构回归](../../tests/test_architecture_review_fixes.py) 均需纳入预期交付。仅提交已跟踪文件的差异会漏掉当前依赖。合并前从干净检出验证独立导入和定向测试。

## E · 验证记录和下一轮验收

### 范围与结果

静态扫描覆盖服务端全部 Python 文件。人工复核集中在启动与会话、任务与事件、日记和候选、判断及数据集导出、思考与引用、Agent 与 MCP、离线副库、检索、移动同步、迁移备份及 CI。默认 OpenAPI 仍为 127 个路径、140 个操作，其中 POST 75、GET 53、PUT 7、DELETE 4、PATCH 1。快照比对通过，未逐一向全部接口发请求。客户端只核对后端边界。

| 验证 | 本轮结果 | 解释 |
| --- | --- | --- |
| Python 3.12.13 全量 | **1,961 通过，13 失败，45 跳过，1 条警告** | 2,019 项，209.04 秒。首轮为 1,915 通过、39 失败、45 跳过。用例和环境均有变化，不能把差额全部计作修复数 |
| 架构、旧布局升级、写路由和 OpenAPI 定向 | **48 通过** | 8.54 秒，1 条警告。这些用例已包含在全量中 |
| Pi / 桌面 Node 测试 | **2 / 2、60 / 60 通过** | 首轮回环监听失败在此次未重现 |
| JS 内核和框架 | 两项均通过 | 共享契约和响应式框架 |
| 分发副本 | 6 份 Python 副本一致 | Codex 与 Antigravity 的 Agent、Lite 和 thinking_io 分别与源文件逐字节比较 |
| Android 同步契约 | 两份冻结副本逐字节一致 | 另有动态 OpenAPI 与已提交规范对照 |
| 临时库补充实验 | A1 至 A4、B1 至 B5 见各节 | 使用合成数据、故障注入、可控线程顺序和模拟模型，未纳入仓库正式测试 |

### 13 项失败如何判断

| 测试文件 | 数量 | 可确认的现象 |
| --- | ---: | --- |
| [test_inbox_extract.py](../../tests/test_inbox_extract.py) | 9 | CSV、TSV、XLSX、DOCX、PDF 五个格式，繁忙恢复、超时、内存、环境隔离。环境隔离用例的完整堆栈显示系统拒绝进程枚举 |
| [test_agent_api.py](../../tests/test_agent_api.py) | 2 | PDF 挂载、含 PDF 的 Lite 同步均出现解析进程启动或监控失败 |
| [test_pensieve_mcp_cli.py](../../tests/test_pensieve_mcp_cli.py) | 2 | 一项 PDF 请求返回 422，另一项桌面自动合入仍读到临时文献 ID |

[子进程统计](../../server/inbox_extract.py#L371) 调用 `psutil.Process.children(recursive=True)`，在 macOS 的 `sysctl` 处出现 `PermissionError: Operation not permitted`，上层转换为[抽取失败](../../server/inbox_extract.py#L445)。12 项显示相同一类监控错误，最后一项只有临时 ID 断言失败。需要在允许该监控的桌面环境复跑，不能据此宣布 13 项都由环境造成。A2 通过纯文本独立复现，修复后仍须复测真实文档。另有一条 Starlette TestClient 与 httpx 的弃用警告。

### 可重复的验证入口

从仓库根目录执行，使用新建的隔离目录。命令不涉及个人业务库。第一次全量失败后仍需单独看定向结果。

```bash
review_tmp="$(mktemp -d)"
mkdir -p "$review_tmp/home" "$review_tmp/data"
export HOME="$review_tmp/home"
export PENSIEVE_DATA_DIR="$review_tmp/data"
export PENSIEVE_DB="$review_tmp/data/default.db"
.venv/bin/python -m pytest -q --tb=short -p no:cacheprovider
.venv/bin/python -m pytest -q -p no:cacheprovider \
  tests/test_architecture_review_fixes.py \
  tests/test_t14_existing_layout_upgrade.py \
  tests/test_mobile_sync_write_coverage.py::test_every_registered_write_route_has_a_real_case \
  tests/test_mobile_sync_write_coverage.py::test_live_openapi_matches_committed_spec
npm test --prefix agent-runtime
npm test --prefix clients/desktop
node tests/test-core.mjs
node tests/test-framework.mjs
```

未进行真实 SGLang 模型测试、成品安装包冒烟、完整浏览器端到端测试或生产负载压测。没有修改业务代码、迁移、测试断言或既有评审文件，也没有提交工作区。

### 推荐的提交顺序

| 批次 | 交付内容 | 验收与回退边界 |
| --- | --- | --- |
| 1 | 把 A1 至 A4 的纯文本、同秒、旧库夹具加入自动化 | 在当前实现先观察失败。保留已有的真正新增检查点可恢复画板测试 |
| 2 | 分离同步决策与提交，完善来源身份、旧账本补录及引用补偿 | 重放零重复，无意外恢复。涉及新字段时只追加迁移并更新完整备份。回退前保留升级前备份，不用旧程序直接写新布局 |
| 3 | 清理旧派生残留，给索引对账加并发保护 | 同时守住“不复活旧来源”和“不删除新来源”。只重建派生表，禁止覆盖源表 |
| 4 | 明确生成终态，收敛保存入口，再拆思考流和文献入库 | 单次提交仅移动一个阶段，前后对照事件、引用及检查点，保留兼容入口便于独立回退 |
| 5 | 优化读取成本、补生命周期测试、接入 CI | 固定数据规模对比，完整环境复跑剩余 13 项，确保干净检出可运行 |

## 附录 · 89 个后端文件对照

★ 表示复评时尚未跟踪。行数差值来自首轮清单，同为 0 时只说明行数相同。最长函数可点击跳转。连接列统计 AST 中的 `_conn` 属性，宽捕获统计裸 except、Exception、BaseException。根层与子目录分别按行数降序排列。

### 根层 · 32 个文件

| 文件 | 行 | 较首轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/thinking_graph.py](../../server/thinking_graph.py) | 7,741 | +111 | 186 | [`stream_graph_ops`](../../server/thinking_graph.py#L6880) · 379 | 30 | 4 |
| [server/db.py](../../server/db.py) | 3,033 | +114 | 103 | [`purge_source`](../../server/db.py#L2808) · 226 | 198 | 12 |
| [server/routing_dataset.py](../../server/routing_dataset.py) | 2,659 | 0 | 41 | [`build_ibis_option_weighing_record`](../../server/routing_dataset.py#L749) · 245 | 21 | 0 |
| [server/thinking_io.py](../../server/thinking_io.py) | 1,834 | 0 | 44 | [`render_board_svg`](../../server/thinking_io.py#L1584) · 181 | 0 | 0 |
| [server/thinking_service.py](../../server/thinking_service.py) ★ | 1,493 | 新增 | 14 | [`iter_thinking_stream_events`](../../server/thinking_service.py#L279) · 946 | 0 | 8 |
| [server/lite_sync.py](../../server/lite_sync.py) ★ | 1,042 | +386 | 23 | [`sync_lite_stores_to_db`](../../server/lite_sync.py#L535) · 508 | 18 | 6 |
| [server/backup.py](../../server/backup.py) | 1,000 | +66 | 16 | [`validate_references`](../../server/backup.py#L282) · 462 | 16 | 0 |
| [server/dataset_service.py](../../server/dataset_service.py) | 947 | -47 | 17 | [`answer_question`](../../server/dataset_service.py#L202) · 164 | 8 | 0 |
| [server/agent_service.py](../../server/agent_service.py) | 804 | +23 | 16 | [`summarize_with_runtime`](../../server/agent_service.py#L628) · 177 | 2 | 2 |
| [server/migrations.py](../../server/migrations.py) | 757 | +25 | 6 | [`run_migrations`](../../server/migrations.py#L721) · 37 | 0 | 1 |
| [server/questions.py](../../server/questions.py) | 516 | 0 | 15 | [`generate_llm_cases`](../../server/questions.py#L379) · 91 | 0 | 1 |
| [server/gateway_tuning.py](../../server/gateway_tuning.py) | 497 | 0 | 12 | [`trigger_gateway_tuning_run`](../../server/gateway_tuning.py#L327) · 106 | 0 | 2 |
| [server/inbox_extract.py](../../server/inbox_extract.py) | 467 | 0 | 20 | [`_check_package`](../../server/inbox_extract.py#L121) · 64 | 0 | 2 |
| [server/mcp_registry.py](../../server/mcp_registry.py) | 464 | 0 | 5 | [`locate_mcp_app_html`](../../server/mcp_registry.py#L394) · 21 | 0 | 0 |
| [server/main.py](../../server/main.py) | 455 | -4 | 29 | [`create_app`](../../server/main.py#L86) · 355 | 0 | 1 |
| [server/events.py](../../server/events.py) | 435 | 0 | 25 | [`_stage_locked`](../../server/events.py#L280) · 33 | 0 | 0 |
| [server/agent_runtime.py](../../server/agent_runtime.py) | 384 | +213 | 9 | [`complete`](../../server/agent_runtime.py#L210) · 175 | 0 | 2 |
| [server/capture.py](../../server/capture.py) | 355 | 0 | 13 | [`reconcile`](../../server/capture.py#L213) · 83 | 11 | 0 |
| [server/template.py](../../server/template.py) | 339 | 0 | 10 | [`parse_template`](../../server/template.py#L104) · 122 | 0 | 0 |
| [server/evidence.py](../../server/evidence.py) | 316 | 0 | 6 | [`validate_evidence_list`](../../server/evidence.py#L111) · 88 | 0 | 0 |
| [server/personal.py](../../server/personal.py) | 290 | 0 | 10 | [`to_dataset_item`](../../server/personal.py#L206) · 45 | 0 | 0 |
| [server/schema.py](../../server/schema.py) | 263 | 0 | 8 | [`validate_row`](../../server/schema.py#L139) · 84 | 0 | 0 |
| [server/extract_personal.py](../../server/extract_personal.py) | 261 | +16 | 5 | [`extract_personal_handler`](../../server/extract_personal.py#L189) · 73 | 0 | 0 |
| [server/inbox.py](../../server/inbox.py) | 243 | -1 | 11 | [`apply_documents`](../../server/inbox.py#L148) · 40 | 12 | 0 |
| [server/jobs.py](../../server/jobs.py) | 213 | +14 | 10 | [`run_once`](../../server/jobs.py#L108) · 77 | 0 | 2 |
| [server/question_gen.py](../../server/question_gen.py) | 212 | 0 | 7 | [`generate_confirmation_group`](../../server/question_gen.py#L48) · 52 | 0 | 0 |
| [server/desktop.py](../../server/desktop.py) | 203 | +7 | 8 | [`main`](../../server/desktop.py#L128) · 72 | 0 | 4 |
| [server/auth.py](../../server/auth.py) | 147 | +11 | 12 | [`client_key`](../../server/auth.py#L109) · 18 | 0 | 0 |
| [server/spans.py](../../server/spans.py) | 147 | 0 | 6 | [`validate_wire_spans`](../../server/spans.py#L39) · 42 | 0 | 0 |
| [server/agentjev.py](../../server/agentjev.py) | 84 | 0 | 3 | [`to_agentjev_case`](../../server/agentjev.py#L27) · 54 | 0 | 0 |
| [server/paths.py](../../server/paths.py) | 24 | +1 | 1 | [`_env_path`](../../server/paths.py#L11) · 8 | 0 | 0 |
| [server/__init__.py](../../server/__init__.py) | 0 | 0 | 0 | — | 0 | 0 |

### plugins · 14 个文件

| 文件 | 行 | 较首轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/plugins/agent_api.py](../../server/plugins/agent_api.py) | 1,834 | +64 | 29 | [`agent_attach_reference`](../../server/plugins/agent_api.py#L995) · 271 | 3 | 1 |
| [server/plugins/thinking.py](../../server/plugins/thinking.py) | 1,595 | -1,342 | 34 | [`stream_thinking_card_chat`](../../server/plugins/thinking.py#L1174) · 183 | 4 | 7 |
| [server/plugins/diary.py](../../server/plugins/diary.py) | 1,001 | -10 | 34 | [`_claim_extract`](../../server/plugins/diary.py#L475) · 104 | 0 | 5 |
| [server/plugins/routing_dataset.py](../../server/plugins/routing_dataset.py) | 765 | 0 | 11 | [`capture_thinking_routing_case`](../../server/plugins/routing_dataset.py#L343) · 148 | 0 | 1 |
| [server/plugins/writing.py](../../server/plugins/writing.py) | 698 | -10 | 24 | [`submit_diary`](../../server/plugins/writing.py#L327) · 90 | 7 | 1 |
| [server/plugins/review.py](../../server/plugins/review.py) | 481 | -10 | 15 | [`review_item`](../../server/plugins/review.py#L238) · 40 | 0 | 0 |
| [server/plugins/mobile_sync.py](../../server/plugins/mobile_sync.py) | 384 | 0 | 20 | [`_install_openapi_contract`](../../server/plugins/mobile_sync.py#L320) · 38 | 0 | 2 |
| [server/plugins/imports.py](../../server/plugins/imports.py) | 289 | +1 | 7 | [`preview_import`](../../server/plugins/imports.py#L92) · 111 | 0 | 0 |
| [server/plugins/export.py](../../server/plugins/export.py) | 172 | -18 | 4 | [`get_export`](../../server/plugins/export.py#L105) · 41 | 0 | 0 |
| [server/plugins/inbox.py](../../server/plugins/inbox.py) | 107 | 0 | 7 | [`extract`](../../server/plugins/inbox.py#L55) · 23 | 0 | 0 |
| [server/plugins/judgments.py](../../server/plugins/judgments.py) | 103 | -3 | 10 | [`batch_cases`](../../server/plugins/judgments.py#L89) · 12 | 0 | 0 |
| [server/plugins/mobile_sync_contract.py](../../server/plugins/mobile_sync_contract.py) | 74 | 0 | 6 | [`_localize`](../../server/plugins/mobile_sync_contract.py#L42) · 8 | 0 | 0 |
| [server/plugins/__init__.py](../../server/plugins/__init__.py) | 33 | 0 | 0 | — | 0 | 0 |
| [server/plugins/meta.py](../../server/plugins/meta.py) | 28 | 0 | 1 | [`meta`](../../server/plugins/meta.py#L19) · 7 | 0 | 0 |

### memory · 13 个文件

| 文件 | 行 | 较首轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/memory/index/cascade.py](../../server/memory/index/cascade.py) ★ | 1,069 | +257 | 28 | [`hybrid_search`](../../server/memory/index/cascade.py#L885) · 185 | 25 | 1 |
| [server/memory/reference_store.py](../../server/memory/reference_store.py) | 718 | 0 | 13 | [`split_document_chunks_with_offsets`](../../server/memory/reference_store.py#L78) · 135 | 14 | 1 |
| [server/memory/profile_kb.py](../../server/memory/profile_kb.py) | 429 | +7 | 10 | [`retrieve_knowledge_context`](../../server/memory/profile_kb.py#L355) · 75 | 7 | 0 |
| [server/memory/adapter.py](../../server/memory/adapter.py) | 402 | +6 | 14 | [`recall`](../../server/memory/adapter.py#L166) · 129 | 9 | 0 |
| [server/memory/sidecar_rag.py](../../server/memory/sidecar_rag.py) | 253 | 0 | 4 | [`retrieve`](../../server/memory/sidecar_rag.py#L107) · 147 | 0 | 0 |
| [server/memory/index/tokenizer.py](../../server/memory/index/tokenizer.py) ★ | 187 | 0 | 9 | [`split_markdown_chunks`](../../server/memory/index/tokenizer.py#L131) · 57 | 0 | 0 |
| [server/memory/tracks/guard.py](../../server/memory/tracks/guard.py) ★ | 177 | 0 | 3 | [`filter_dataset_items`](../../server/memory/tracks/guard.py#L20) · 66 | 3 | 0 |
| [server/memory/index/quant1bit.py](../../server/memory/index/quant1bit.py) ★ | 153 | 0 | 11 | [`hybrid_fuse_score`](../../server/memory/index/quant1bit.py#L124) · 30 | 0 | 0 |
| [server/memory/index/embedder.py](../../server/memory/index/embedder.py) ★ | 150 | 0 | 5 | [`__init__`](../../server/memory/index/embedder.py#L40) · 58 | 0 | 3 |
| [server/memory/service.py](../../server/memory/service.py) ★ | 86 | 0 | 6 | [`retrieve_sidecar`](../../server/memory/service.py#L55) · 19 | 2 | 0 |
| [server/memory/index/__init__.py](../../server/memory/index/__init__.py) ★ | 54 | 0 | 0 | — | 0 | 0 |
| [server/memory/tracks/__init__.py](../../server/memory/tracks/__init__.py) ★ | 5 | 0 | 0 | — | 0 | 0 |
| [server/memory/__init__.py](../../server/memory/__init__.py) | 1 | 0 | 0 | — | 0 | 0 |

### sync · 13 个文件

| 文件 | 行 | 较首轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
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

| 文件 | 行 | 较首轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/judgments/repository.py](../../server/judgments/repository.py) | 339 | +32 | 15 | [`save_case`](../../server/judgments/repository.py#L162) · 58 | 32 | 0 |
| [server/judgments/exports.py](../../server/judgments/exports.py) | 247 | -1 | 15 | [`preview`](../../server/judgments/exports.py#L94) · 46 | 8 | 0 |
| [server/judgments/api_schema.py](../../server/judgments/api_schema.py) | 224 | 0 | 6 | [`bound_result`](../../server/judgments/api_schema.py#L125) · 8 | 0 | 0 |
| [server/judgments/schema.py](../../server/judgments/schema.py) | 211 | 0 | 3 | [`consistent_choice`](../../server/judgments/schema.py#L123) · 26 | 0 | 0 |
| [server/judgments/review.py](../../server/judgments/review.py) | 178 | 0 | 7 | [`answer_case`](../../server/judgments/review.py#L79) · 40 | 8 | 0 |
| [server/judgments/batch.py](../../server/judgments/batch.py) | 124 | 0 | 6 | [`read_batch`](../../server/judgments/batch.py#L72) · 53 | 2 | 0 |
| [server/judgments/compiler.py](../../server/judgments/compiler.py) | 110 | 0 | 2 | [`compile_cases`](../../server/judgments/compiler.py#L28) · 83 | 2 | 0 |
| [server/judgments/processing.py](../../server/judgments/processing.py) | 63 | 0 | 3 | [`register_processing`](../../server/judgments/processing.py#L18) · 46 | 5 | 1 |
| [server/judgments/adapters.py](../../server/judgments/adapters.py) | 26 | 0 | 1 | [`encode`](../../server/judgments/adapters.py#L9) · 18 | 0 | 0 |
| [server/judgments/__init__.py](../../server/judgments/__init__.py) | 1 | 0 | 0 | — | 0 | 0 |

### datasets · 3 个文件

| 文件 | 行 | 较首轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/datasets/export.py](../../server/datasets/export.py) | 308 | 0 | 12 | [`split_by_source_group`](../../server/datasets/export.py#L60) · 83 | 0 | 0 |
| [server/datasets/export_service.py](../../server/datasets/export_service.py) | 148 | 0 | 4 | [`publish_personal_export`](../../server/datasets/export_service.py#L100) · 49 | 1 | 0 |
| [server/datasets/__init__.py](../../server/datasets/__init__.py) | 1 | 0 | 0 | — | 0 | 0 |

### pensieve · 4 个文件

| 文件 | 行 | 较首轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/pensieve/modules.py](../../server/pensieve/modules.py) | 171 | +38 | 5 | [`attach_modules`](../../server/pensieve/modules.py#L108) · 64 | 0 | 3 |
| [server/pensieve/container.py](../../server/pensieve/container.py) | 51 | 0 | 6 | [`resolve`](../../server/pensieve/container.py#L23) · 14 | 0 | 0 |
| [server/pensieve/deps.py](../../server/pensieve/deps.py) | 19 | 0 | 2 | [`service_dep`](../../server/pensieve/deps.py#L13) · 7 | 0 | 0 |
| [server/pensieve/__init__.py](../../server/pensieve/__init__.py) | 10 | 0 | 0 | — | 0 | 0 |
