# Pensieve 后端架构复评 · 第四轮

2026-12-24 · `main` · HEAD `770f030` 及评审时的本地工作区

[第一轮](backend-architecture-review.md) · [第二轮](backend-architecture-review-round-2.md) · [第三轮](backend-architecture-review-round-3.md)

## 一、验收意见

**第三轮的八组专项回归均通过。建议先解决以下四项数据一致性问题，再验收 Lite 双端冲突处理。** 最重要的是保留桌面已作出的样本排除决定。其次要保证用户接受的版本就是他看过的版本，不能让普通回滚提前激活尚未确认的副库图。

| 优先级 | 编号 | 已观察到的行为 | 建议的验收条件 |
| --- | --- | --- | --- |
| P1 | D1 | 桌面明确排除的节点，在副库仅改标题后重新符合个人样本条件 | 来源和样本资格得到保留，差异需要显式解决 |
| P1 | D2 | 升级旧库或恢复 v18 后，首次同步未识别桌面单独编辑过的图 | 与同内容的新库得到相同冲突结果 |
| P1 | D3 | 读到 v2 后按旧冲突 ID 提交，接受了后来同步进来的 v3 | 过期选择被拒绝，重新确认前不改业务数据 |
| P1 | D4 | 普通回滚能激活待解决分支，冲突仍为 open | 只有解决冲突的入口能提升待处理分支 |
| P2 | D5 | 副库修改图但未生成新检查点时，新正文和旧图同时成为当前结果 | 对无快照变更规定明确的保存与导入语义 |
| P2 | D6 | 文献解析重试与双端冲突交错，接受副库后仍能读到临时引用 | 接受成功即能读到正式引用，或明确返回未就绪 |
| P2 | D7 | 迁移 29 对同一画板逐条统计历史，单板数据翻倍时工作量约为四倍 | 长历史夹具对照结果相同，工作量不再呈平方增长 |

优先级按影响和可恢复性判断。P1 建议在交付相关功能前解决，P2 可按使用频率排期。实验全部使用临时数据库和合成内容。前三轮和本轮均含未提交文件，报告描述当前工作区的可观察行为，无法仅凭 HEAD 确定问题由哪一次修改引入。

## 二、四项优先处理的问题

### D1 · 冲突判断漏掉会影响个人样本资格的字段

**影响。** 一张卡片能否参与个人样本，可能因另一端保存标题而改变。已复核到 [is_personal_eligible_node](../../server/routing_dataset.py#L249) 的真实返回值。本实验没有执行数据集导出或模型训练，不据此推断已生成或发送了样本。

**复现。** 每组使用全新主库和副库。建立一块画板，包含一张 `fact` 卡，初始来源为 `node_input`，同步一次。桌面使用 `create_checkpoint` 保存只改表中一个字段的图，正文和标题保持不变。副库仅调用 `save_board(board_id=bid, title="renamed")`，保留默认的生成检查点行为。同步后从 Agent 当前画板快照取回同 ID 卡片，再调用资格函数。

| 桌面单独改动 | 图摘要是否变化 | 同步冲突数 | 同步后活动节点 | 资格变化 |
| --- | --- | ---: | --- | --- |
| `personal_eligible=false` | 否 | 0 | 排除字段缺失 | **不符合 → 符合** |
| `origin=reference` | 否 | 0 | 来源回到 `node_input` | **不符合 → 符合** |
| `pinned=true` | 否 | 0 | 固定标志缺失 | 符合 → 符合 |
| 对照组，改 `note` | 是 | 1 | 保留桌面备注 | 符合 → 符合 |

**定位。** [节点模型](../../server/thinking_service.py#L325)包含这些字段。[图摘要](../../server/lite_sync_conflicts.py#L53)选取了标签、备注、证据和引用等字段，未纳入来源和样本资格。[双端判断](../../server/lite_sync_conflicts.py#L123)据此认定桌面图未变，同时将副库新检查点算作来源变化。[写入分支](../../server/lite_sync.py#L2144)因此允许副库图成为活动图。旧检查点仍在。

**建议。** 把影响来源、采纳、资格的字段纳入统一的语义比较，并明确缺失值与显式 false 的区别。对仅更名且图未改变的副库快照，保留桌面图。双方确实修改同一节点时进入冲突分支。单独决定坐标、折叠和固定等界面字段的所有权。切换摘要算法时增加版本标识，兼容已有摘要，避免全量误报。

**验收。** 复测上表，增加副库改正文、改其他节点、接受合并、备份恢复四种变体。既要断言冲突状态，也要检查最终活动节点和资格函数。只要没有明确的重新授权动作，排除状态就不能消失。

### D2 · 旧库缺少图摘要，首次同步把未知状态当成未编辑

**对照实验。** 先同步 v1。桌面只把节点标签改为 `local-graph`，创建子检查点，标题和正文仍为 v1。副库随后写入 v2。三组完全相同的业务数据得到不同结果。

| 主库进入方式 | 桌面编辑后的图 | 同步冲突 | 同步后活动图 |
| --- | --- | ---: | --- |
| 当前结构新库 | local-graph | 1 | local-graph |
| 用前 28 项迁移建库，重开应用迁移 29 | local-graph | 0 | **v2** |
| 按仓库夹具构造 v18 备份，恢复到当前结构 | local-graph | 0 | **v2** |

旧结构实验按仓库迁移代码和 [v18 夹具口径](../../tests/test_architecture_review_round3.py#L153)构造，未使用历史安装包。后两组桌面原图仍可从历史找到，但活动图被切换，且没有待解决冲突。

[迁移 29](../../server/migrations.py#L774)和[旧备份默认值](../../server/backup.py#L139)把两个图摘要初始化为空字符串。[合并判断](../../server/lite_sync_conflicts.py#L137)要求已有非空目标摘要才比较桌面图。正文未动时，缺失的基线绕过了图编辑判断。

**建议。** 使用账本中上次成功导入的检查点及来源映射还原共同版本，比较它与当前活动叶的差异。如果无法证明共同版本，保留双方、标记基线待确认。直接把当前活动图登记成上次同步图，同样会掩盖已发生的本地编辑。

**验收。** 新库、v28 升级、v18 恢复、v19 恢复四组分别测桌面未改、只改图、只改正文、同时改动。相同输入应得到一致的冲突决定。确认后继续同步 v3，不能反复提示同一冲突。

### D3 · 用户看到的版本和实际接受的版本可能不同

使用临时应用 TestClient 和模拟登录，通过实际 HTTP 路由完成读取与解决。该实验不依赖线程竞争，按以下顺序即可复现。

1. 桌面编辑正文，副库保存 v2，产生双端冲突。GET `/api/thinking/lite-conflicts` 返回来源正文 v2，保存这次响应的冲突 ID。
2. 副库保存 v3 并再次同步。相同 ID 对应的来源正文已经变成 v3。
3. 继续使用第一步拿到的 ID，POST `/api/thinking/lite-conflicts/{conflict_id}/resolve`，选择 `accept_lite`。HTTP 200，正文、活动检查点和节点都变成 **v3**。
4. 另一独立组保持副库 v2 不变，在读取冲突后再修改桌面正文。旧请求仍返回 200，刚修改的桌面正文被 v2 替换。

[冲突更新](../../server/lite_sync_conflicts.py#L272)复用同一条记录。[解决请求](../../server/plugins/thinking.py#L1581)未携带用户看到的版本。[事务内校验](../../server/lite_sync_conflicts.py#L516)检查了状态和原因，未比对来源版本以及读取后桌面的变化。原有[正常解决测试](../../tests/test_architecture_review_round3.py#L548)在来源更新后重新查询，因而不会触发此情况。

**建议。** 查询时返回可用于比较的冲突修订号和桌面状态标识。提交时携带预期值，在写事务内同时核对当前冲突修订、目标正文摘要和活动图版本。任一过期返回 409 并要求刷新，不更新画板、分支、账本或冲突状态。单独核对冲突记录更新时间无法覆盖第四步。

**验收。** 两个客户端分别读到同一旧状态，然后交错执行来源更新、桌面编辑、接受与合并。旧选择应无副作用，刷新后明确确认才能提交。重复提交同一解决动作不能追加第二个合并检查点。

### D4 · 普通回滚和冲突解决分别控制活动分支

桌面正文为 `desktop`，活动图为 v1，副库 v2 正在等待解决。取得冲突的 `source_ckpt_id`，通过 POST `/api/thinking/rollback` 指定同一画板和该检查点。实测 HTTP 200，正文仍为 `desktop`，快照和节点变成 v2，未解决冲突数仍是 1。接着选择 `keep_desktop`，返回 200 并保留已经切换过的 v2 图。

**定位。** [副库提交](../../server/lite_sync.py#L2189)用普通 archived 状态和分支标记保存待处理图。[常规回滚](../../server/thinking_graph.py#L3885)允许重新激活归档路径。[冲突解决](../../server/lite_sync_conflicts.py#L457)另有一套分支激活实现。两处都能改变活动图，只有后一条路径维护冲突记录。客户端的[归档分组](../../frontend/src/features/thinking/checkpointBranches.ts#L259)也从通用归档集合起步，未实测桌面点击流程。

**建议。** 先明确产品语义。若普通回滚不能选择待处理分支，后端应在变更前检查整个目标路径并返回 409，界面提供解决入口。若允许把回滚作为接受操作，应与来源正文、图、基线和冲突状态一起提交。共用事务内的分支切换实现，普通回滚的归档原因和伴随采样仍由原用例负责。

**验收。** 覆盖待处理分支末端、中间节点、普通历史分支，以及接受、保留和合并后的历史回滚。不能在冲突仍待确认时把副库图无提示地设为当前图。

## 三、另外三个值得补测的边界

### D5 · 没有新检查点时，正文和图可能来自不同版本

[副库写入接口](../../tools/pensieve_lite_store.py#L476)支持 `create_ckpt=False`，仍允许传正文和图。对已同步过 v1 的画板执行以下对照。这里直接调用 Python 存储接口，已检查的 CLI 保存入口使用默认生成检查点，不能据此判断每次界面保存都会出现问题。

| 操作 | 真实读回结果 |
| --- | --- |
| 副库同时提交 v2 正文和图，关闭检查点，桌面未改 | 画板正文 v2，活动快照和节点仍为 v1，再同步无变化 |
| 桌面改正文，副库提交上述 v2，出现冲突后通过 HTTP 接受副库 | `source_ckpt_id` 为空，HTTP 200，正文 v2、快照及节点 v1 |
| 桌面已有独立图编辑，副库仅改标题且关闭检查点，再选择接受副库 | 标题更新，副库正文与本地检查点正文不同，实际图仍为桌面图 |

[同步计算来源摘要](../../server/lite_sync.py#L2061)可以直接读取画板图，但[建立冲突记录](../../server/lite_sync.py#L2286)使用的是新导入或已有待处理检查点。无对应检查点时，[接受分支](../../server/lite_sync_conflicts.py#L558)可更新正文却没有可提升的图。单纯改标题且两端图一致的场景仍应保持零新增检查点。

**建议。** 若无检查点模式只用于标题等元数据，写入时拒绝会改变图或正文版本的调用。若允许无快照图变更，就在合入前保存可重放的完整来源状态，按需追加一次检查点。接受时必须明确哪一版图将生效。验收同时检查再次重放不增加重复快照。

### D6 · 先补入文献再接受冲突，当前图仍短暂保留离线 ID

1. 同步 v1 后，桌面编辑正文。副库使用 `attach_reference` 挂入一篇纯文本资料，建立来源节点。
2. 让解析函数仅在第一次同步抛出异常。副库图进入待处理分支，文献尚未入库。恢复正常实现后再次同步，文献导入数为 1，检查点修复数为 0。
3. 通过 HTTP 选择接受副库，返回 200。立刻读取当前图，来源节点仍持有 `litedoc-…`。再运行一次同步后追加了 1 个修复检查点，引用才变成 `src-…`。

[待处理分支跳过当前图修复](../../server/lite_sync.py#L2353)保护了桌面图，但[提升分支](../../server/lite_sync_conflicts.py#L568)时没有补做对待处理图的修复。另一个对照组里，选择保留桌面前后都能查到一条新文献绑定，活动图没有对应来源节点。该绑定是否应保留属于产品语义，需要区分资料入库和节点挂载。

**建议。** 接受前解析该分支依赖，在同一事务内追加修复子检查点并激活它，保留原历史和冻结前缀。无法解析的依赖须返回明确状态。选择保留桌面时，按最终活动图核对挂载关系，同时保留独立入库资料。验收检查解决请求返回后立即读取、重启、备份恢复以及下一次零增量同步。

### D7 · 迁移 29 在单块长历史画板上有平方级开销

[逻辑序号回填](../../server/migrations.py#L761)对每行执行相关计数，计算同一画板里有多少记录排在它前面。实验使用建立到 v28 的临时库，插入不同数量的检查点，只计时迁移 29 的实际回填 UPDATE。SQLite 每执行约 1,000 条虚拟机指令触发一次回调。

| 检查点总数 | 画板数 | 回调次数 | 单次耗时 |
| ---: | ---: | ---: | ---: |
| 500 | 1 | 1,770 | 0.011 秒 |
| 1,000 | 1 | 7,040 | 0.043 秒 |
| 2,000 | 1 | 28,080 | 0.171 秒 |
| 4,000 | 1 | 112,160 | 0.685 秒 |
| 4,000 | 400 | 443 | 0.005 秒 |

工作量取决于记录在各画板上的集中度。这是本机合成数据单次值，不代表完整升级时长。建议用按画板分区并按 `created_at, rowid` 排序的一次性排名结果做对照，固定看同秒、归档、时钟回拨和父链读取结果。发布前确认迁移是否已经分发。已经发布的迁移保持原文，追加后续迁移无法消除首次经过 29 时的耗时，可在升级前给出大库提示和进度，并单独设计兼容升级路径。

## 四、前三轮复核与本轮改进

### 4.1 第三轮 C1 至 C8

| 编号 | 结论与验证证据 | 仍需关注 |
| --- | --- | --- |
| [C1 来源身份](../../tests/test_architecture_review_round3.py#L182) | 原实验保留组仍为 1 块、删除组仍为 0 块。当前 v19 恢复并去掉 JSON 后结果相同，仓库另有 v18 夹具 | [身份判断](../../server/lite_sync_identity.py#L121)与[迁移](../../server/lite_sync_identity.py#L346)已分离。归属不明的人工处置见第五节 |
| [C2 时钟回拨](../../tests/test_architecture_review_round3.py#L335) | 重新执行回拨实验，正文、快照和节点均为 v2。已有[活动末端选择](../../server/thinking_graph.py#L3337) | 迁移成本见 D7 |
| [C3 双端冲突](../../tests/test_architecture_review_round3.py#L477) | 冲突时原桌面正文和活动图受保护。正常接受、保留、合并与完整趋同测试通过 | 只把正文改成相同值时保留冲突符合当前规则。旧基线、并发确认、回滚和引用见 D1 至 D6 |
| [C4 交错删除](../../tests/test_architecture_review_round3.py#L667) | 在准备阶段删除目标，恢复后画板数仍为 0，未创建空板 | 继续保留[事务前置条件](../../server/lite_sync.py#L580) |
| [C5 长链](../../tests/test_architecture_review_round3.py#L743) | 513、514 条实测返回完整数量，首条都是 hi-0。专项另测 1,024 层、缺父、成环和跨日记 | 可选的上下文分段与完整查询分开验收 |
| [C6 MCP](../../tests/test_architecture_review_round3.py#L874) | 模拟首个操作后报错，HTTP 200，外层 ok 为 false、is_error 为 true，内层 failed 且未保存，检查点为 0 | 继续对照[错误映射](../../server/plugins/agent_api.py#L1592)与桥接结果 |
| [C7 启动与释放](../../tests/test_architecture_review_round3.py#L1081) | 返回闭包与普通关闭钩子的三种组合，均逆序且每项只释放一次 | [共享生命周期](../../server/pensieve/modules.py#L51)保留原始异常 |
| [C8 增量](../../tests/test_architecture_review_round3.py#L1187) | 只读取一个待处理检查点，历史 0、1,000、3,000 条时每 100 指令回调由 0、90、270 降至 0、0、0 | 0 表示未达回调间隔。只测[大字段读取](../../server/lite_sync.py#L1506)，全量身份扫描仍有成本 |

### 4.2 第二轮 A1 至 B5 和第一轮 R01 至 R15

| 复核项 | 本轮结果 |
| --- | --- |
| A1、A4 · R04 | 已删画板重试、已有固定身份后移动文件、旧 JSON 进度补录通过。v26 测试库应用 27、28、29 后账本 1 行，删除画板并移除镜像后仍为零画板 |
| A2、A3 · R04 | 无冲突时，文献重试补入 1 篇、修复 1 个检查点，两节点得到正式 ID。第三次零新增。同秒两次保存读到第二版。D5、D6 是新增组合条件 |
| B1、B2 · R01 | 合成旧残留升级后修订、单元、FTS 均为 0。慢对账后修订、单元、FTS 均为 2，未删新数据 |
| B3 · R05、R06、R07 | 主流与 Agent 无环导入、正常结果对照、取消、总结线程池和错误分类通过。中途失败未补存，MCP 标记已修复 |
| B4 · R12 | 同一空板加入 0、1,000、3,000 条无关日记检查点，列表查询进度回调为 1、2、1，未随无关记录数线性增加 |
| B5 · R14 | 独立和增量装配中第二个启动钩子失败时，已取得资源均有释放记录 |
| R02、R03 | [任务终态及租约](../../tests/test_architecture_review_fixes.py#L257)、[Pin 旧分支字节不变](../../tests/test_architecture_review_fixes.py#L375)专项通过 |
| R08、R09 | 旧布局升级、写路由覆盖、OpenAPI 和文本挂载回滚通过。真实文件工作进程仍有失败，见第六节 |
| R10、R11、R13、R15 | 插件 SQL、重复入库、事件类型、CI 触发有明显改善。长函数、重复的分支控制和工作区交付风险见第五节 |

## 五、架构和代码规范

### 5.1 四轮同口径对照

统计 `git ls-files -co --exclude-standard server` 中全部 Python 文件。物理行含空行、注释、提示词和 SQL。Python 3.12 AST 统计函数定义到末行的跨度，含方法和嵌套函数，父子定义可能重叠。重复统计比较至少 6 行函数体去除位置后的 AST。宽捕获包含裸 except、Exception 和 BaseException。连接次数为 `_conn` 属性访问，不等于实际执行的 SQL 次数。

| 指标 | 第一轮 | 第二轮 | 第三轮 | 第四轮 |
| --- | ---: | ---: | ---: | ---: |
| 文件数 | 88 | 89 | 89 | 91 |
| 物理行 | 50,444 | 51,883 | 53,894 | 56,718 |
| 至少 500 行文件 | 25 | 26 | 27 | 28 |
| 至少 1,000 / 2,000 行文件 | 11 / 6 | 15 / 5 | 15 / 6 | 15 / 6 |
| 千行文件占总行数 | 55.0% | 60.3% | 61.3% | 60.8% |
| 函数定义 | 1,381 | 1,414 | 1,454 | 1,510 |
| 至少 100 / 200 行函数 | 79 / 18 | 80 / 16 | 85 / 16 | 95 / 19 |
| 思考流主函数跨度 | 1,001 | 946 | 672 | 651 |
| 完全重复函数体组数 | 2 | 0 | 0 | 1 |
| 插件直接访问连接 | 18 | 14 | 10 | **0** |
| db.py 外连接访问 | 388 | 390 | 406 | 460 |
| Any 名称引用 | 1,247 | 1,277 | 1,315 | 1,377 |
| 宽捕获 / 首句 pass | 75 / 10 | 82 / 12 | 82 / 1 | 82 / 1 |
| 超过 120 字符的行 | 273 | 271 | 270 | 274 |

**本轮净增 2,824 行，其中 Lite 相关净增 2,085 行，占 73.8%。** [同步主文件](../../server/lite_sync.py) 2,227 → 3,098 行，增加 [来源身份模块](../../server/lite_sync_identity.py) 487 行和[冲突模块](../../server/lite_sync_conflicts.py) 727 行，共 4,312 行。这三个文件合计 81 次连接属性访问，第三轮对应文件为 30 次。插件层边界已经清楚，下一步应让涉及同一状态的业务规则有共同实现。增加 SQL 的新功能本身不等于设计错误。

### 5.2 下一次拆分应当解决什么

| 对象 | 证据 | 可独立验收的第一步 |
| --- | --- | --- |
| [Lite 单板提交](../../server/lite_sync.py#L1854) | 441 → 554 行，决定正文覆盖、分支、文献、冲突和账本 | 提取一个不写库的变更计划，明确要保留的目标版本、活动检查点、待处理分支和文献依赖。先以 D1、D2、D5 作为行为对照。附件准备留在事务外，数据库写入和账本仍由一个事务提交 |
| [Lite 循环及重新规划](../../server/lite_sync.py#L2582) | 一个入口处理来源变化、旧记录补录、删除推进、重试和镜像 | 将旧进度兼容处理与日常增量分开，保留提交前重验。让跳过、冲突、重试、提交各有明确返回状态，避免多个分支自行拼接镜像字段 |
| [图谱](../../server/thinking_graph.py) | 8,011 行、191 个函数，包含模型、提示词、图变换、SQLite 和模拟引擎 | 先共用 D4 的分支切换规则，再迁出[模拟引擎](../../server/thinking_graph.py#L7060)。保留旧导入和前缀字节对照，模拟模式仍可独立启动 |
| [思考服务](../../server/thinking_service.py#L938) | 文件 1,869 行，主函数 651 行 | 已有输入快照、门控和事件构造器。下一步分开上下文准备、主流与修补流、保存和终态，逐步验证事件顺序、首帧和取消 |
| [备份校验](../../server/backup.py#L327) | 连续三轮从 462 → 487 → 536 行 | 按画板与检查点、Lite 账本与冲突、其他业务实体分别校验，共用临时验证库。先补 D2 老版本对照，再移动代码 |
| [Database](../../server/db.py) | 3,079 行，108 个函数。写作任务已迁出插件 | 保留连接、锁、嵌套事务、提交后通知。先按任务与条目划出同连接查询函数，避免复制提交逻辑 |
| [Agent 插件](../../server/plugins/agent_api.py#L1679) | 1,866 行，最长 185 行，分发同时做请求校验、选择工具和包装结果 | 用现有工具清单校验执行方式和返回契约，保留按输入变化的写权限校验，不能用统一成功标志覆盖失败 |
| [路由数据集](../../server/routing_dataset.py#L249)、[移动同步](../../server/sync/service.py#L365)、[同步详情](../../server/sync/details.py#L210) | 2,659、2,130、2,076 行，本轮行数未变 | 优先保护来源资格与导出结果，移动同步继续共用准入、幂等和事务。可先抽取纯投影，保持冻结契约和独立基准不变 |

### 5.3 冗余、类型和检查门槛

**建议保留。** 写作任务已由[数据库方法](../../server/db.py#L1709)承接，引用和切片查询进入[文献仓储](../../server/memory/reference_store.py#L724)。批量和单份入库共用[批次写入](../../server/inbox.py#L148)。[事件模型](../../server/thinking_service.py#L185)已有载荷联合类型及关键事件运行时检查，主流程实际使用了 [MemoryService](../../server/thinking_service.py#L1221)。[工作流](../../.github/workflows/desktop.yml#L21)扩充了触发路径，并把两份架构回归、记忆、备份、迁移和写入口检查纳入[测试步骤](../../.github/workflows/desktop.yml#L131)。

**按风险排序处理以下五项。**

1. **分支激活规则。** 冲突解决与普通回滚的父链遍历、归档、恢复各有实现。共用一套允许切换的条件和事务内执行器。保留普通回滚的采样、备注和冲突解决的版本核验。D4 已有行为差异，优先级最高。
2. **冲突的查询与处置。** [查询接口](../../server/plugins/thinking.py#L1596)会返回三类冲突，[解决服务](../../server/lite_sync_conflicts.py#L528)目前只允许 both_modified。identity_ambiguous 和 legacy_ownership_conflict 不能走同一正文合并入口。建议为这两类提供核对依据与独立处置方式，无法确定归属时维持隔离。检索前端源码只找到生成契约，未找到实际调用新冲突路由的界面。当前确认的是 API、[启动日志和应用内状态](../../server/desktop.py#L129)，未确认用户能在桌面完成操作。
3. **去重范围。** AST 唯一完全相同的一组是 [`_parse_str_set`](../../server/lite_sync.py#L228) 与 [`_parse_id_set`](../../server/lite_sync_identity.py#L29)。可由一个无数据库依赖的解析函数承担，并测缺值、损坏 JSON 和重复 ID。相比这段短重复，更重要的是消除活动分支和身份归属的重复判断。
4. **列表成本。** [冲突列表路由](../../server/plugins/thinking.py#L1604)按画板过滤时，为取得全局未解决数量还会再次读取全部未解决记录。已有[计数查询](../../server/lite_sync_conflicts.py#L447)可直接复用。列表考虑分页与按需取正文，避免冲突增多后重复解码全文。此项来自静态审查，未压测真实数据规模。
5. **交付完整性。** 本轮 server 中 79 个 Python 文件已跟踪、12 个未跟踪。两个评审回归文件共 3,816 行，另有记忆回归也未跟踪。只提交现有跟踪文件会漏掉导入依赖和 CI 指向的测试。合并前应从干净检出执行同一套检查。测试可按来源升级、冲突、生命周期、思考流拆分，保留统一的收集入口和验收断言。

## 六、验证记录与下一轮验收顺序

### 实际执行

| 检查 | 结果 | 说明 |
| --- | --- | --- |
| Python 3.12.13 全量 | **1,999 通过，13 失败，45 跳过** | 共 2,057 项，221.11 秒。与第三轮逐一比对，失败用例 ID 完全相同 |
| 架构回归、旧布局、写路由、OpenAPI | **86 通过** | 10.60 秒，包含新增的第三轮回归。计入全量的用例不重复累加 |
| Node | Agent Runtime 2/2、桌面 60/60 通过 | JS 内核和框架测试也通过 |
| 接口契约 | 129 条路径、142 个操作 | 较上轮新增 GET 和 POST 各 1 个。检查了 OpenAPI 一致性，未对所有接口逐一发请求 |
| 分发与冻结副本 | 6 份 Python 插件副本一致，Android 冻结契约两份一致 | 按字节比较。并未运行成品安装包 |
| 本轮补充实验 | D1 至 D7 | 使用隔离临时库、TestClient、指定保存顺序和故障注入，未把临时实验写入业务仓库测试目录 |

**剩余 13 个失败。** [文档解析](../../tests/test_inbox_extract.py) 9 项、[Agent API](../../tests/test_agent_api.py) 2 项、[MCP CLI](../../tests/test_pensieve_mcp_cli.py) 2 项。12 项包含或关联到解析进程启动和监控异常，其中环境隔离用例的完整堆栈显示 [psutil 子进程枚举](../../server/inbox_extract.py#L371)在 macOS sysctl 处被拒绝。另 1 项为[桌面自动合入](../../tests/test_pensieve_mcp_cli.py#L925)仍读到临时文献 ID。最后一项与 D6 触发条件不同，不能仅凭临时 ID 相同就认定根因相同。另有 1 条 Starlette TestClient 的 httpx 弃用警告。

**验证限制。** 未访问个人业务库。未执行真实模型、真实网络断连、前端全链路、正式安装包或生产负载测试。当前限制下无法证明全部真实解析场景正常，需在允许监控测试子进程的环境保留原有内存和超时断言复跑。本次仅增加评审文档，未编辑业务代码、测试、前三轮报告或 Git 暂存区。

### 复跑入口

以下命令重跑已入库或当前工作区中的测试。D1 至 D7 按前文章节另加夹具，不计入 86 项通过数。

```bash
review_tmp="$(mktemp -d)"
mkdir -p "$review_tmp/home" "$review_tmp/data"
export HOME="$review_tmp/home"
export PENSIEVE_DATA_DIR="$review_tmp/data"
export PENSIEVE_DB="$review_tmp/data/default.db"
.venv/bin/python -m pytest -q --tb=short -p no:cacheprovider \
  tests/test_architecture_review_fixes.py \
  tests/test_architecture_review_round3.py \
  tests/test_t14_existing_layout_upgrade.py \
  tests/test_mobile_sync_write_coverage.py::test_every_registered_write_route_has_a_real_case \
  tests/test_mobile_sync_write_coverage.py::test_live_openapi_matches_committed_spec
.venv/bin/python -m pytest -q --tb=short -p no:cacheprovider
node tests/test-core.mjs
node tests/test-framework.mjs
npm test --prefix agent-runtime
npm test --prefix clients/desktop
```

### 建议提交顺序

1. **资格保护和升级基线。** 先加入 D1、D2 对照夹具，建立新旧摘要兼容策略。已有库不确定时优先保留本地图和原始历史，禁止自动批量覆盖。
2. **统一冲突入口。** 先实现 D3 的版本条件，再共用 D4 的分支操作。过期请求、越过待处理分支的回滚和提交中途异常均不得留下部分写入。同步更新 OpenAPI、客户端类型和写路由覆盖。
3. **解决后立即可读。** 将 D5、D6 的快照、文献引用、账本和活动分支一起验证。用读回结果判定成功，不能只看导入计数。备份恢复后重复这些检查。
4. **性能与文件治理。** 固定 D7 的单板和多板两个规模组，再比较候选查询。保持已发布迁移可复现。按用例逐个迁移长函数内部职责，保留现有入口和可独立回退的提交。

## 附录 · 91 个 Python 文件逐项对照

按目录分组，组内依物理行数降序排列。★ 表示当前尚未跟踪。较三轮一列基于上轮本地清单，0 只表示长度相同。最长函数名链接至本次工作区的定义。

### 根层 · 34 个文件

| 文件 | 行 | 较三轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/thinking_graph.py](../../server/thinking_graph.py) | 8,011 | +213 | 191 | [`stream_graph_ops`](../../server/thinking_graph.py#L7150) · 379 | 47 | 4 |
| [server/lite_sync.py](../../server/lite_sync.py) ★ | 3,098 | +871 | 48 | [`_commit_single_board`](../../server/lite_sync.py#L1854) · 554 | 50 | 7 |
| [server/db.py](../../server/db.py) | 3,079 | +46 | 108 | [`purge_source`](../../server/db.py#L2844) · 226 | 203 | 12 |
| [server/routing_dataset.py](../../server/routing_dataset.py) | 2,659 | 0 | 41 | [`build_ibis_option_weighing_record`](../../server/routing_dataset.py#L749) · 245 | 21 | 0 |
| [server/thinking_service.py](../../server/thinking_service.py) ★ | 1,869 | +159 | 30 | [`iter_thinking_stream_events`](../../server/thinking_service.py#L938) · 651 | 0 | 9 |
| [server/thinking_io.py](../../server/thinking_io.py) | 1,834 | 0 | 44 | [`render_board_svg`](../../server/thinking_io.py#L1584) · 181 | 0 | 0 |
| [server/backup.py](../../server/backup.py) | 1,123 | +72 | 16 | [`validate_references`](../../server/backup.py#L327) · 536 | 16 | 0 |
| [server/dataset_service.py](../../server/dataset_service.py) | 968 | 0 | 17 | [`answer_question`](../../server/dataset_service.py#L223) · 163 | 8 | 0 |
| [server/migrations.py](../../server/migrations.py) | 928 | +47 | 6 | [`run_migrations`](../../server/migrations.py#L892) · 37 | 0 | 1 |
| [server/agent_service.py](../../server/agent_service.py) | 804 | +12 | 16 | [`summarize_with_runtime`](../../server/agent_service.py#L628) · 177 | 0 | 2 |
| [server/lite_sync_conflicts.py](../../server/lite_sync_conflicts.py) ★ | 727 | 新增 | 12 | [`resolve_lite_sync_conflict`](../../server/lite_sync_conflicts.py#L498) · 230 | 18 | 0 |
| [server/questions.py](../../server/questions.py) | 516 | 0 | 15 | [`generate_llm_cases`](../../server/questions.py#L379) · 91 | 0 | 1 |
| [server/gateway_tuning.py](../../server/gateway_tuning.py) | 500 | 0 | 12 | [`trigger_gateway_tuning_run`](../../server/gateway_tuning.py#L330) · 106 | 0 | 2 |
| [server/lite_sync_identity.py](../../server/lite_sync_identity.py) ★ | 487 | 新增 | 9 | [`evaluate_legacy_identity_migration`](../../server/lite_sync_identity.py#L121) · 127 | 13 | 0 |
| [server/inbox_extract.py](../../server/inbox_extract.py) | 467 | 0 | 20 | [`_check_package`](../../server/inbox_extract.py#L121) · 64 | 0 | 2 |
| [server/mcp_registry.py](../../server/mcp_registry.py) | 464 | 0 | 5 | [`locate_mcp_app_html`](../../server/mcp_registry.py#L394) · 21 | 0 | 0 |
| [server/main.py](../../server/main.py) | 451 | 0 | 28 | [`create_app`](../../server/main.py#L87) · 350 | 0 | 1 |
| [server/events.py](../../server/events.py) | 435 | 0 | 25 | [`_stage_locked`](../../server/events.py#L280) · 33 | 0 | 0 |
| [server/agent_runtime.py](../../server/agent_runtime.py) | 403 | 0 | 9 | [`complete`](../../server/agent_runtime.py#L229) · 175 | 0 | 1 |
| [server/capture.py](../../server/capture.py) | 355 | 0 | 13 | [`reconcile`](../../server/capture.py#L213) · 83 | 11 | 0 |
| [server/template.py](../../server/template.py) | 339 | 0 | 10 | [`parse_template`](../../server/template.py#L104) · 122 | 0 | 0 |
| [server/inbox.py](../../server/inbox.py) | 326 | +2 | 13 | [`find_or_ingest_document`](../../server/inbox.py#L210) · 61 | 13 | 0 |
| [server/evidence.py](../../server/evidence.py) | 316 | 0 | 6 | [`validate_evidence_list`](../../server/evidence.py#L111) · 88 | 0 | 0 |
| [server/personal.py](../../server/personal.py) | 290 | 0 | 10 | [`to_dataset_item`](../../server/personal.py#L206) · 45 | 0 | 0 |
| [server/schema.py](../../server/schema.py) | 263 | 0 | 8 | [`validate_row`](../../server/schema.py#L139) · 84 | 0 | 0 |
| [server/extract_personal.py](../../server/extract_personal.py) | 261 | 0 | 5 | [`extract_personal_handler`](../../server/extract_personal.py#L189) · 73 | 0 | 0 |
| [server/desktop.py](../../server/desktop.py) | 224 | +21 | 9 | [`main`](../../server/desktop.py#L157) · 64 | 0 | 4 |
| [server/jobs.py](../../server/jobs.py) | 213 | 0 | 10 | [`run_once`](../../server/jobs.py#L108) · 77 | 0 | 2 |
| [server/question_gen.py](../../server/question_gen.py) | 212 | 0 | 7 | [`generate_confirmation_group`](../../server/question_gen.py#L48) · 52 | 0 | 0 |
| [server/auth.py](../../server/auth.py) | 147 | 0 | 12 | [`client_key`](../../server/auth.py#L109) · 18 | 0 | 0 |
| [server/spans.py](../../server/spans.py) | 147 | 0 | 6 | [`validate_wire_spans`](../../server/spans.py#L39) · 42 | 0 | 0 |
| [server/agentjev.py](../../server/agentjev.py) | 84 | 0 | 3 | [`to_agentjev_case`](../../server/agentjev.py#L27) · 54 | 0 | 0 |
| [server/paths.py](../../server/paths.py) | 24 | 0 | 1 | [`_env_path`](../../server/paths.py#L11) · 8 | 0 | 0 |
| [server/__init__.py](../../server/__init__.py) | 0 | 0 | 0 | — | 0 | 0 |

### plugins · 14 个文件

| 文件 | 行 | 较三轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/plugins/agent_api.py](../../server/plugins/agent_api.py) | 1,866 | -23 | 31 | [`agent_mcp_call`](../../server/plugins/agent_api.py#L1679) · 185 | 0 | 1 |
| [server/plugins/thinking.py](../../server/plugins/thinking.py) | 1,644 | +117 | 36 | [`stream_thinking_card_chat`](../../server/plugins/thinking.py#L1116) · 183 | 0 | 7 |
| [server/plugins/diary.py](../../server/plugins/diary.py) | 1,001 | 0 | 34 | [`_claim_extract`](../../server/plugins/diary.py#L475) · 104 | 0 | 5 |
| [server/plugins/routing_dataset.py](../../server/plugins/routing_dataset.py) | 768 | 0 | 11 | [`capture_thinking_routing_case`](../../server/plugins/routing_dataset.py#L346) · 148 | 0 | 1 |
| [server/plugins/writing.py](../../server/plugins/writing.py) | 698 | 0 | 24 | [`submit_diary`](../../server/plugins/writing.py#L328) · 90 | 0 | 1 |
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

| 文件 | 行 | 较三轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/memory/index/cascade.py](../../server/memory/index/cascade.py) ★ | 1,337 | 0 | 42 | [`hybrid_search`](../../server/memory/index/cascade.py#L1153) · 185 | 27 | 1 |
| [server/memory/reference_store.py](../../server/memory/reference_store.py) | 771 | +50 | 14 | [`split_document_chunks_with_offsets`](../../server/memory/reference_store.py#L79) · 135 | 17 | 1 |
| [server/memory/profile_kb.py](../../server/memory/profile_kb.py) | 431 | 0 | 10 | [`retrieve_knowledge_context`](../../server/memory/profile_kb.py#L355) · 77 | 7 | 0 |
| [server/memory/adapter.py](../../server/memory/adapter.py) | 388 | 0 | 14 | [`recall`](../../server/memory/adapter.py#L152) · 129 | 8 | 0 |
| [server/memory/sidecar_rag.py](../../server/memory/sidecar_rag.py) | 262 | +3 | 5 | [`retrieve`](../../server/memory/sidecar_rag.py#L114) · 149 | 0 | 0 |
| [server/memory/index/tokenizer.py](../../server/memory/index/tokenizer.py) ★ | 187 | 0 | 9 | [`split_markdown_chunks`](../../server/memory/index/tokenizer.py#L131) · 57 | 0 | 0 |
| [server/memory/tracks/guard.py](../../server/memory/tracks/guard.py) ★ | 177 | 0 | 3 | [`filter_dataset_items`](../../server/memory/tracks/guard.py#L20) · 66 | 3 | 0 |
| [server/memory/index/quant1bit.py](../../server/memory/index/quant1bit.py) ★ | 153 | 0 | 11 | [`hybrid_fuse_score`](../../server/memory/index/quant1bit.py#L124) · 30 | 0 | 0 |
| [server/memory/index/embedder.py](../../server/memory/index/embedder.py) ★ | 150 | 0 | 5 | [`__init__`](../../server/memory/index/embedder.py#L40) · 58 | 0 | 3 |
| [server/memory/service.py](../../server/memory/service.py) ★ | 88 | +2 | 6 | [`retrieve_sidecar`](../../server/memory/service.py#L55) · 19 | 2 | 0 |
| [server/memory/index/__init__.py](../../server/memory/index/__init__.py) ★ | 54 | 0 | 0 | — | 0 | 0 |
| [server/memory/tracks/__init__.py](../../server/memory/tracks/__init__.py) ★ | 5 | 0 | 0 | — | 0 | 0 |
| [server/memory/__init__.py](../../server/memory/__init__.py) | 1 | 0 | 0 | — | 0 | 0 |

### sync · 13 个文件

| 文件 | 行 | 较三轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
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

| 文件 | 行 | 较三轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/judgments/repository.py](../../server/judgments/repository.py) | 352 | +13 | 16 | [`save_case`](../../server/judgments/repository.py#L162) · 58 | 33 | 0 |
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

| 文件 | 行 | 较三轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/datasets/export.py](../../server/datasets/export.py) | 308 | 0 | 12 | [`split_by_source_group`](../../server/datasets/export.py#L60) · 83 | 0 | 0 |
| [server/datasets/export_service.py](../../server/datasets/export_service.py) | 148 | 0 | 4 | [`publish_personal_export`](../../server/datasets/export_service.py#L100) · 49 | 1 | 0 |
| [server/datasets/__init__.py](../../server/datasets/__init__.py) | 1 | 0 | 0 | — | 0 | 0 |

### pensieve · 4 个文件

| 文件 | 行 | 较三轮 | 函数 | 最长函数与行数 | 连接 | 宽捕获 |
| --- | ---: | ---: | ---: | --- | ---: | ---: |
| [server/pensieve/modules.py](../../server/pensieve/modules.py) | 190 | +5 | 6 | [`attach_modules`](../../server/pensieve/modules.py#L138) · 53 | 0 | 2 |
| [server/pensieve/container.py](../../server/pensieve/container.py) | 51 | 0 | 6 | [`resolve`](../../server/pensieve/container.py#L23) · 14 | 0 | 0 |
| [server/pensieve/deps.py](../../server/pensieve/deps.py) | 19 | 0 | 2 | [`service_dep`](../../server/pensieve/deps.py#L13) · 7 | 0 | 0 |
| [server/pensieve/__init__.py](../../server/pensieve/__init__.py) | 10 | 0 | 0 | — | 0 | 0 |
