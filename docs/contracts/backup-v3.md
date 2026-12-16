# 完整备份 v9 与数据库迁移

当前（2026-10-25 合并主线：同步线 T12–T17 与桌面导入线汇合）数据库支持连续迁移 **1–17**，完整备份 **v9**，兼容恢复 v2–v8。迁移 1–16 为同步/判断主线（详见下文各节）；迁移 17 为桌面导入线的收件箱表（原该线内部编号 6，合并后顺延为 17，见文末“迁移 17 增量”），并使完整备份从 v8 升为 v9。备份版本与数据库迁移序号分别计数。以下旧版本章节保留历史边界。本文不代表完整 T14/T15/T16 或设备阶段验收完成。文件名沿用 v3，保留已有链接；发布背景见[本人确认与训练导出发布记录](../reviews/2026-09-28-judgment-confirm-release.md)。

## 数据库迁移

新增 source_segments、revision_segments、processing_runs、model_calls；jobs 增加 run_id/step/input_hash/recipe_version/result_json/lease_generation/next_attempt_at。所有 DDL 在迁移 3 的事务内完成；重复表等错误不再被新迁移忽略。旧迁移 1/2 的兼容路径保持。

片段仅存身份、来源和 hash，文本范围指向不可变修订；hash 不作唯一键，相同短句可拥有不同身份。repository 要求 owner 与日记一致、范围合法且不重叠；复用必须保持同一日记、内容与来源。提交修订已接入自动匹配：纯追加保留旧片段，其他编辑只复用唯一且完全相同的行；含糊重复和明确更正保守重核。

run 幂等键为 revision + capture_mode + recipe + input_hash；旧队列仍为唯一队列。新 run 关联任务仅由显式注册对应配方版本和阶段的 worker 领取；未注册配方仍保持隔离。现有提取 worker 已核对租约 owner/代次/有效期，成功结果与候选同事务提交；原生 extract 结果与 validate 任务同事务提交，校验完成进入 preview_ready 并释放租约；judgment-decompose/1 已注册真实处理器，原生 /capture API 已接入。提交幂等回执复用 jobs 的成功结果，随备份保存并随原文 purge 清除。阶段结果中的案例与阶段成功同事务持久化，model_calls 的未知用量继续保持 null。重试等待时间随备份保存，恢复仍清除运行租约。

## 备份信封

format=pensieve-personal-backup、version=9、schema_version=9、created_at、editorDraft=null、checksum 加全部表集合。checksum 是除自身外规范化 JSON 的完整 SHA256，校验语义保持 v2 规则。v2–v8 按各自原集合与列形状兼容恢复；v9 在 v8 表集上增加收件箱两张表。要求精确顶层集合和精确字段集合，不忽略未知表/列。

业务表全部原样保存，包括 records 的原始 SQL 行（row_json、创建/更新时间、审核状态等）。**v2 的 records 是 row/skipped 包装对象，v3 是原始行，不能混读。** v2 备份按原包装恢复，其不存在的新表为空；旧包装未保存记录时间戳，因此不能恢复不存在的时间戳。不会自动生成已确认判断案例。

sessions 与 schema_migrations 不作为可导入业务数据：保留目标当前会话和迁移状态。任何新增数据库表未纳入白名单时，完整备份拒绝生成，避免静默遗漏实体。

## 恢复流程

1. 校验版本、表集合、checksum；目标必须无业务记录。
2. 在临时数据库导入整包，校验列、主外键、完整性、片段范围/hash、日记关系、owner/run/job/call 引用、旧标签索引，以及收件箱原文/hash、来源路径、时间和批次数量一致性。
3. 清除所有旧租约；running job 变 queued，相关租约代次加一；已提交 result_json 保留。
4. extracting/validating run 回到 queued。started model_call 变 unknown；未知计费不填 0。
5. 再次检查目标为空，在一个事务内导入已验证数据，任何错误整包回滚。

新修订会把旧 run 和在途队列任务标为 stale，防止旧结果回写。既有确认和案例可通过稳定片段及精确引用继续有效；受影响的证据才撤销关联记忆与导出快照。恢复时允许证据仍有效的历史案例引用 stale run，仍拒绝撤回来源或取消/失败的 run。明确撤回仍整体失效；原文 purge（包含仅清正文）同时清理片段、run、关联 job 结果与 model_call。

## 演练

```bash
.venv/bin/python tools/migration_dryrun.py --db /path/to/copy.db --report /tmp/migration-report.json
.venv/bin/python tools/migration_dryrun.py --backup /path/to/backup.json --report /tmp/restore-report.json
```

工具通过 SQLite backup API 制作一致性临时副本，对原有表的原有字段做逐表 hash 对账，再做备份到空库的实际恢复。只有租约/在途请求恢复状态允许变化。临时副本自动清理。--reserve-bytes 可加入发布产物所需空间；默认磁盘估算覆盖副本/迁移/恢复开销，报告检查的是临时目录所在磁盘，不能替代实际发布目录预检。

已存 [隔离演练证据](../reviews/judgment-m1-storage-smoke.json)。该 JSON 为上一批迁移 3 证据；迁移 4 的升级/恢复/回滚与新表完整恢复由 tests/test_judgment_cases.py 实跑验证。


## 迁移 4 增量

新增 judgment_case_versions、judgment_dependencies、dataset_split_assignments，备份版本同步升为 4。案例原始 payload 不覆盖；source_state 独立标记失效。直接依赖使用 SQLite 外键与级联删除，原文 purge 清理引用它的案例历史；不含正文的分区登记保留。

迁移 4 批次最初仅持久化无标签案例；当前已接入迁移 5 的本人回答与审核。模型处理入口仍仅能创建无标签草稿，恢复必须校验标签的本人回答证据。分区冲突只隔离并保留原分区；当前自动分区和下载暴露登记见下节。

v4 备份包含所有 v3 原始行以及三张新表；恢复 v2/v3 时这三张表为空，不生成案例。

## 迁移 5 增量

新增 judgment_answers，完整备份升级为 v5；恢复 v2/v3/v4 时该表为空，不生成本人回答或标签。回答绑定案例、问题和选项版本，恢复验证归属、回答内容、标签版本、时间和证据哈希。已成功的原生训练快照还须通过当前成员资格和文件哈希校验。

本人回答、案例新版本、依赖复制、审核事件与旧快照失效同事务写入。原文永久清除同时移除原生案例及级联回答，并清除关联导出文件与预览正文；不含正文的分区登记保留。

原生判断使用 judgment-groups/1 协议按来源固定分区，同日记和完全相同输入合并；迟发现跨区重复则隔离并使旧包失效。下载保守登记训练分区暴露，不能推断外部是否已训练。语义改写去重和完整质量审计仍待完善。

迁移 5 批次中，schema≤4 的旧程序不得写 v5 库；上线后优先前向修复，回退前保全新增数据，不能直接恢复旧冷备丢弃上线后的回答。

## 迁移 6 增量（T12 同步底座）

新增同步表：sync_metadata（服务端主体 server_id/owner_id/epoch）、sync_entity_registry、sync_client_entity_ids、sync_date_generations、sync_projection、sync_changes、sync_operation_receipts、sync_snapshots、sync_snapshot_items。表结构、冻结上限与备份策略分类见 server/sync/schema.py 与 [Android 同步契约](android-sync-v1.md)。

完整备份升级为 v6：持久同步表（metadata/registry/映射/日期 generation/投影/变化/回执）进入白名单并随包保存；sync_snapshots 与 sync_snapshot_items 是运行时临时快照，登记为运行时排除表，不进入备份且恢复前清理。恢复 v2–v5 时同步表为空，不背填历史数据。未知表保护不变：出现未登记的表仍拒绝生成备份。

epoch 轮换、恢复后投影重建与旧设备队列暂停按计划由 T16 完成；迁移 6 发布时只保证 v5 升级、v6 备份/恢复、运行时快照排除与未知表拒绝。迁移 6 发布时程序支持连续迁移 1–6；迁移7发布时升至1–7（当前状态见本文开头），schema≤6 的旧程序不得写新库。

## 迁移 7：完整备份 v7（T14 读模型存储）

截至 LAYA-23 T14 生产实现，数据库支持连续迁移 1–7，完整备份 **v7**，兼容恢复 v2/v3/v4/v5/v6。文件名沿用 v3 契约，避免破坏既有链接。

- **v6 形状冻结**：迁移 6 的七个持久同步表（metadata/registry/映射/日期 generation/投影/变化/回执）按原集合与原列形状校验，不做改写。v6 包仍可读：缺失的迁移 7 列按“需 bootstrap”默认值补（`read_model_version=0`、`published_seq=0`、`cursor_floor=0`、`ready_at=null`、`tombstone_json=null`），恢复后首次读请求会重建读模型基线，不给旧版本伪造历史详情。
- **v7 新增持久表**：`sync_entity_details`（按 `owner/type/id/entity_version` 保存一次规范 JSON 详情字节与 hash）与 `sync_entity_sources`（无正文版本来源索引，不依赖会被业务 DELETE CASCADE 抹掉的外键）。两者保存不可重建的历史正文依据，必须随备份保存。
- **运行时排除**：`sync_snapshots`、`sync_snapshot_items` 与本地读游标签名私钥 `sync_read_keys` 属运行时副本：不进入备份，恢复前清理。清理 key 使旧读游标在 restore 后明确失效（`cursor_expired`），普通重启不轮换 key。
- **新增校验**：`sync_entity_details.detail_bytes/detail_hash` 必须与 `detail_json` 的规范 UTF-8 字节一致，且 `detail_json` 本身必须逐字节等于规范 JSON（`canonical_json`）；详情里的 `entity_type` 与本体身份/业务版本必须与 `(entity_type, entity_id, entity_version)` 外壳一致（answer/revision/case/export 的 ID，diary/candidate 的外层版本，draft/question/personal_item 的业务版本）；已删除、永久墓碑或失效私密实体的历史详情一律拒绝恢复（字节自洽不等于可读资格，恢复不能把已清正文带回来）。每条 `sync_entity_sources` 必须指向存在的版本详情且来源种类合法；`0 ≤ cursor_floor ≤ published_seq`。读侧另有纵深保护：永久墓碑/删除/失效私密实体的旧详情 ref 返回 410，不是 200。其余原有保护（精确表/列集合、未知表拒绝、checksum、stage 验证、空库二次检查、原子恢复）不变。
- **边界**：restore 清理读运行时并使旧 cursor 失效属于 T14 存储兼容与读侧围栏；完整恢复新 epoch、旧写队列隔离与旧备份演练仍属 T16，不在本批完成。

## 迁移 8：变化日志字节账本（备份形状不变）

截至本轮 T14 剩余资源闭环，数据库支持连续迁移 **1–8**，完整备份仍为 **v7**：

- 迁移 8 只新增运行时派生表 `sync_log_accounting`（每空间变化日志真实 UTF-8
  字节）与 `sync_changes` 上的插入/列级更新/删除触发器，不新增持久列/表，
  所以 v7 包形状、校验与恢复 v2–v7 的兼容性都不变。
- `sync_log_accounting` 登记在 `RUNTIME_SYNC_TABLES`：不进入完整备份，恢复前
  清理；恢复写入 `sync_changes` 的每一行都会再次触发记账，因此恢复后账本与
  真实日志字节精确一致，不需要信任包内累计值。
- 迁移本身按当时真实日志回填一次账本；之后准入 O(1)，不再在物理库变大后
  每次提交 `SUM` 全部日志。运行时表出现新增/缺失按原有未知表保护处理，未登记
  表仍然拒绝生成备份。

## 迁移 9–10：有界维护状态与初始化标记（备份形状不变）

截至本轮 T14 嵌套生命周期闭环，数据库支持连续迁移 **1–10**，完整备份仍为 **v7**：

- 迁移 9 只新增运行时派生表 `sync_gc_candidates`（可能失去引用的详情版本队列）
  与 `sync_detail_refs`（冻结投影里的跨实体详情引用，当前只有 accepted
  candidate 的 `item_ref`），以及 `(owner_id, group_id, seq)`、
  `(owner_id, entity_type, entity_id, entity_version)` 两条查询路径索引。它们
  都不进入完整备份，恢复前清空，恢复事务内从备份内联投影重建引用后再把现有
  详情整体登记为 GC 候选。
- 迁移 10 只新增运行时表 `sync_runtime_state`，用于记录“一次性 Python 回填
  已完成”。迁移 9 的版本号与回填不是同一个原子完成点：标记与重建在同一事务
  里写入，缺失就重试，存在就不再全库重扫；标记缺失期间维护不得做破坏性详情 GC。
- 两张/三张表都登记在 `RUNTIME_SYNC_TABLES`：v7 包形状、校验与恢复 v2–v7 的
  兼容性不变；未知表保护不变。


## 迁移11：草稿来源与完整备份v8

- `diary_drafts.accepted_spans_json` 保存草稿业务来源的wire UTF-16区间；修订中的码点区间仍按原规则保存。NULL表示历史来源未知，读为`[]`，不从修订反推或猜测；既有固定版本详情不改写。
- v8表集合与v7相同，只给草稿行增加这一列。旧v2–v7先按各自原列集合校验，再显式补NULL；旧包携带新列或v8缺列都须拒绝。v6/v7表集合与历史默认值保持冻结。
- v8恢复仍先在staging校验JSON形状、数量、UTF-16边界、代理对、文本匹配及不重叠；非法来源不能进入目标库。内容清除同时清空来源列，完全删除则删除草稿行，防止保留已清正文片段。
- 迁移前数据/失败回滚、真实旧v7恢复及新v8往返按[本批Spec](../plans/2026-10-18-t15-idempotent-operations-spec.md)留痕。schema≤10程序不得写迁移11后的库；完整恢复新epoch与旧写队列隔离仍由T16验收。

## 迁移12–13：查询索引与回执 seq 下界（备份形状不变）

当前数据库支持连续迁移 **1–13**，完整备份仍为 **v8**，兼容恢复 v2–v7：

- 迁移 12 只增加 `judgment_dependencies(case_id, case_version)` 索引。
- 迁移 13 用一次迁移内表重建把 `sync_operation_receipts.committed_seq` 的列约束从“NULL 或 ≥1”放宽为“NULL 或 ≥0”，供无写去重证明（同 `client_entity_id` ensure、无变化保存）记录本事务已确认的 `published_seq`（新库可为 0）。列集合、主键、`idx_sync_receipts_entity` 索引与已有行全部保留；迁移 6 的历史 DDL 不改写，回执表也不新增列，所以 v8 包形状、v7/v8 校验与恢复不变。
- 重建在迁移自身的单事务内完成：失败整体回滚、中断后从头重试；`schema_migrations` 记录 13，schema≤12 的旧程序必须拒绝写该库。回执的 wire 证明仍允许 `committed_seq ≥ 0`，GET 继续要求非 null 证明与存储列完全一致，不把 NULL 猜成 0。

## 迁移 17 增量（收件箱导入，桌面导入线）

> 该线分支上本迁移编号为 6、备份版本为 v6；与同步线合并后顺延为迁移 17、备份 v9。该线历史生成的 v6 包含收件箱表而非同步表，与本主线的 v6（同步底座）不兼容，恢复需先按本契约重导。


新增 `import_batches` 和 `inbox_documents`。批次保存原始导入数量、创建时间和撤销时间；文档保存不可编辑的原文、SHA-256、标题、来源类型、相对路径与来源修改时间。原文不并入日记，也不自动成为数据集记录。撤销批次删除该批文档，保留批次历史。

完整备份必须包含两张表，并按批次、文档顺序恢复。恢复 v2–v8 时两张表为空，不推断或生成收件箱内容。v9 校验原文完整 UTF-8 哈希、内容唯一性、批次引用、安全相对路径和带时区时间；活动批次的文档数量必须与原始数量一致，已撤销批次不得残留文档，撤销时间不得早于创建时间。粘贴文档可保留显式提供的相对来源路径和修改时间，校验规则与文件来源一致。只存在已撤销批次历史的数据库也不视为空库。

当前程序支持连续迁移 1–17；schema≤16 的旧程序不得写新库。上线后优先前向修复，回退前保全新增数据，不能直接恢复旧冷备丢弃新增的回答、收件箱原文或批次历史。
