# pensieve-mobile-sync/1：Android 同步协议契约（T04 冻结）

- 任务：[LAYA-9] T04「冻结 Android 同步协议与跨端 fixture」，父单 LAYA-5；计划 `docs/plans/2026-10-15-android-native-performance-development-plan.md` §6–§7、§10 T04。
- 基线：`bdff47c615b2e2fc1caa65cdf34c9b0ffb5f13e7`。本 worktree 从该基线创建。
- 输入：T01 `c631ea4`（`docs/reviews/android-native/scope-and-baseline.md`、`write-path-inventory.md`）、T02 `6d6e715`（`tools/android/generate_fixtures.py`、`tests/fixtures/android/manifest.json`、`docs/reviews/android-native/device-matrix.md`）。两者在各自分支，本分支不包含其文件；本契约只引用其结论与 fixture 约定。
- **状态：契约冻结；`capabilities` 由 T12 注册，T14 的五条读路由（创建快照、快照分页、complete、changes、版本详情）已在生产注册；T15 增加 `GET /operations/{op_id}`（回执/生命周期读取）与 `POST /operations`（真实写入、永久回执、离线身份映射），两条都标 `implemented`，`FEATURES=('save_draft', 'capture', 'judgment_answer', 'judgment_review', 'question_answer', 'candidate_review', 'item_supersede', 'item_revoke', 'diary_withdraw', 'diary_purge', 'dataset_export_create')`，目标枚举里的 11 类全部接入（`dataset_export_create` 含个人/判断两个真实域）。**机器契约版本见 `android-sync-v1.openapi.json` 的 `info.version`；`contract_version` 仍为 `pensieve-mobile-sync/1`。本批源码与测试已编写但未由作者执行，状态标记不等于功能验收。本文件与机器契约描述 `/api/mobile-sync/*` 的行为；生产 API 以运行中 FastAPI 生成的 `frontend/openapi.json` 为准，未实现路由不得进入生产 OpenAPI。
- **本次修订（T04 缺口修订）**：① `Operation.type` 与 `payload` 在 schema 中用 `if/then` 绑定（`save_draft` 不再可能接受 `diary_purge` payload）；② 变化记录增加事务组边界 `group_id`/`group_size`，变化页不拆组，超大组返回 `change_group_too_large` 要求重建快照；③ 冻结日期 `diary_generation`、`client_entity_id` 映射、永久墓碑与最小去重保留；④ 已提交操作在目标删除后的同键重试返回 `receipt.applied=true` 的提交证明加删除状态；⑤ 测试改用标准 `jsonschema`（`FormatChecker` + 显式时区），删除约 140 行自制 Schema 子集引擎；⑥ 超大详情改为确定性合成配方，测试复算全部分页、实际总字节与总 hash，并覆盖缺页/篡改拒绝。
- **本次修订（LAYA-20 复验修订）**：① `operation_key_reused` 样例改为复用已提交的同一 `op_id`（`op-2f4c9a1b…`）+ 不同正文，测试断言 op_id 相同且两个请求哈希都由请求本身复算；② 超大详情配方改为**合法的 case 级聚合**（`pensieve.synthetic-detail/2`：多个各自 ≤50,000 code points 的 revision + 证据/选项），不再用超过正文上限的单个 revision 冒充合法大案例；③ `ChangesPage` 增加 `page_bytes`，冻结的 512 KiB 变化页预算可观测；④ 只读样例补齐请求侧（`RequestSample`），不再只有响应；⑤ 同一 `d-2026-10-15`@seq1050 墓碑统一为 `entity_version=3`；⑥ `save_draft` 回执的 `entity_ref.entity_type` 统一为 `draft`；⑦ `expected_version=0` 的 `client_entity_id` 约束只对 `save_draft` 离线创建生效，`dataset_export_create`（online-only）不要求并补完整样例；⑧ `save_draft` 更新与其它操作不得携带 `diary_date`/`diary_generation`。
- **本次修订（案例本体超页预算的最小纠正）**：超大详情配方改为 `pensieve.synthetic-detail/4`——不再用「case + 所有 revision 正文」聚合凑体积；案例本体（完整 `JudgmentCase`，255 个选项 = 既有模型上限，每选项一条证据）canonical UTF-8 自身 1,762,945 B > 512 KiB，经既有 `mode=bytes` 按 256 KiB 分块传输该 canonical JSON，重建字节与 canonical JSON 逐字节相同；测试用既有 `JudgmentCase` 模型与 `judgment-v1` schema 校验重建 payload，独立复算每条证据的修订引用/范围/quote/全文 SHA256，并保留逐页预算/连续 offset/末页/总 hash 与缺页/篡改拒绝。bytes 模式的规范字节与分块/hash 定义补入 §10。
- 机器契约：`docs/contracts/android-sync-v1.openapi.json`（含 paths；`capabilities` 六条读路由加 `GET /operations/{op_id}` 与 `POST /operations` 都标 `x-pensieve-status: implemented`，本批没有 planned 的移动路由）。生产声明接入的随包副本是 `server/contracts/android-sync-v1.openapi.json`，测试逐字节约束它等于本冻结文档。
- **本次修订（LAYA-23 T14 读侧补齐，2026-10-17）**：只补**尚 planned、从未注册**的读侧约定，root 已明确批准三项：① `SnapshotCompleteResponse` 新增必填非空 `catch_up_cursor`（绑定本快照 H/H2，客户端原样使用，不拼 `c-<H>`），`ChangesPage.next_cursor` 从 nullable 收紧为非空 string（终页 `has_more=false` 也返回检查点），`SnapshotPage` 终页 `next_cursor=null` 保持不变；② 新增严格 `JudgmentAnswerProjection`（含 `answer_version=1`）并补 candidate 真实失效态 `invalidated`，typed 详情逐动作复用冻结的 `AnswerRequest.answer` 规则；③ 冻结 out-of-line `projection_hash` 为**省略前完整逻辑 wire 投影**的 canonical hash（不是 `hash(null)`、不是详情 hash），外层 `entity_type` 与非 null `projection.entity_type` 必须匹配，变化记录同样带 `projection_hash`；九类实体各给最少、严格、真实可构造的详情 schema（`EntityDetail`）。版本纪律：`info.version` 1.0.0→1.0.1、`contract_version` 保持 `pensieve-mobile-sync/1`（已实施面语义无变），严格 1.0.0 消费者会拒绝新增必填字段，所有 fixture/消费者必须同批接收本契约修订；这不是对已发布客户端的兼容承诺，未来已实施面语义变化仍按原版本升级规则。详见 §13 与 ADR `docs/plans/2026-10-17-mobile-sync-read-contract-design.md`。
- **本次修订（首轮独审修正，2026-10-17）**：按 `docs/reviews/android-native/t14-read-contract-independent-bccc4d4.md` 七组最小要求修正同一契约范围：详情按外部 `(entity_type, value)` 分派，`JudgmentCaseDetail` 用离线 `referencing.Registry` 真正 `$ref` 冻结 `judgment-v1`；`JudgmentAnswerDetail` 改为元数据 + 直接复用 `AnswerRequest.answer` 的 `answer` 子值；`DiaryDetail` 接受 50,000 CP，personal `content_hash` 允许真实 16/64 hex；question/candidate/personal/export 详情保留真实来源与更正关系；删除 revision outer==revision_no、personal_item 行不可变的错误假定，补固定版本正文可达、invalidated answer 不发布 detail、投影 hash 由详情+冻结状态重建的纯不变量；A/B 同 H 不同 H2 双握手与 upper 漂移反例。原 `pensieve.synthetic-detail/4` 案例本体 1,762,945 B/7 页/总 hash 与 recipe/expected 逐值未变。
- **本次修订（第二轮独审修正，2026-10-17）**：按 `docs/reviews/android-native/t14-read-contract-independent-67ffbd3.md` 七组剩余边界修正同一契约范围，不新增同步业务目标：① candidate 统一使用真实业务状态集合（`proposed/needs_clarification/ready_for_review/accepted/rejected/invalidated`，来自 `server/sync/schema.py`；外层 `active`/`upsert` 不是候选状态），尚有效状态必须有自身固定版本详情、`accepted` 的 `item_ref` 不得顶替自身详情、`invalidated` 不发布详情；② `JudgmentTypedAnswer` 不再是手抄副本，改为真正 `$ref` 冻结 `judgment-v1` 的 `AnswerRequest/properties/answer`（含 `\S` 空白拒绝）；③ 合法长草稿的 out-of-line 正控由共享重建 helper 验证省略条件（canonical 预算）、ref 与完整逻辑 hash，再分别只换 hash(null)/详情 hash/另一个 outerV 捕获的详情而失败；④ H=H2 的空追赶页同样绑定该快照 cursor/H2/H，并补只漂空页 upper 的 Schema 合法反例；⑤ 导入存量与用户可见字段可表示（缺 `source`/`display_text`/`statement_type`、`source_stale`/不可导出、`occurred_at`/`time_precision`/`uncertainty_reasons`），revision 的 `revision_spans`/`segments` 固定在同一个 `revision_id`；⑥ 旧回答使用真实选项原文原样往返（历史 JSON 字符串允许但不强制），判断/个人两个导出域各自用真实分区、配方、下载入口与完整文件清单对账；⑦ 失效 answer 必须带安全无正文状态投影（不得以 `projection=null` 跳过状态 guard 或继续携带旧私密 ref），解码后的本体业务 ID/版本与墓碑 `type/ID/V/seq/epoch` 都要与外壳和页上下文一致。
- **本次修订（第三轮独审修正，2026-10-17）**：按 `docs/reviews/android-native/t14-read-contract-independent-547015f.md` 五组剩余边界修正同一契约范围，不新增同步业务目标、不改生产实现：① `occurred_at` 是**业务发生时间原文**（真实 `validate_candidate`/`validate_dataset_item` 原样保存 `2026-09-28`+`time_precision=day`，存量月/半日表达与带时区时间同样合法），机器契约改由共享 `BusinessEventTime`（string|null）承载，不再用 `format=date-time` 单方面收紧、也不替客户端补午夜/时区；`created_at`/`committed_at`/`completed_at`/`expires_at` 等技术时间戳的强制时区规则不变；② 个人导出按真实三个 format （`personal-jsonl`/`fact-qa-jsonl`/`decision-v2`）分派：前两者**总是** train/val/test 三文件（空分区也有 0 字节文件并记账），decision-v2 才是单 train/单文件；共享 `export_domain_violations` 拒绝“联动删 val/test 的 splits/split_item_refs/file_hashes/files”与“detail/manifest 同改 made-up + matching recipe”两个 Schema 合法反例；③ 真实 `build_export` 输出与同一合成输入的 fixture 逐文件 bytes/hash/UTF-8 size 对账，只把真实动态 `created_at`（now_iso）与新导出 ID（uuid）明确排除，manifest 的 splits/split_item_refs/items/source_groups/file_hashes/counts 逐值相等；④ `ChangeRecord` 的外层 `seq` 必须等于墓碑 `committed_seq`（快照项没有 seq，不硬添，只保留 `<= high_water`），新增只把 1050 改成 1049 的 Schema 合法负例；⑤ `RevisionDetail.segments[].content_hash` 是同一固定正文 code point 切片 `body[range_start:range_end]` 的完整 SHA256（`server/judgments/repository.py map_segment` 口径），不是整篇 `body_hash`；它与判断证据 `Evidence.content_hash` 同口径（`server/judgments/compiler.py` 取映射到的 `source_segments` 摘要，单片段覆盖全文时才等于全文 SHA256）；`revision_spans[].text` 同样绑定该切片，片段区间不重叠，正例至少两片段且首片段不覆盖全文。
- 跨端 fixture：`tests/fixtures/android/sync-contract.json`（请求/响应样例）、`tests/fixtures/android/text-offsets.json`（UTF-16 / code point 样例）。Android 与后端消费同一份文件；验证测试 `tests/test_android_sync_contract.py`。
- 边界：只用合成资料；不读真实 `data/pensieve.db`、真实日记、`.env`、备份或导出数据。T15 目标枚举的 11 类写能力已全部公告（含 `dataset_export_create` 的个人/判断两个域）；旧 extract 任务键已按 §9.2 在独立 `diary_extract` 任务 kind 下实现（不属于 OperationsType，见下条）；T16 备份 epoch 与完整性能资格仍属后续批次，公告 11 类不等于 T15 完成。
- **本次修订（T15 旧 extract 任务键，2026-10-18）**：§9.2 的旧 `/extract` 任务键落地为**独立持久任务**，不新增 OperationsType、不改已公告 11 类：① `ExtractBody` 增可选 `idempotency_key`（1–128）；请求身份 = `{diary_id, expected_version, content_sha256, idempotency_key}`，`request_hash = sha256(canonical_json(身份))`，只存无正文身份（`jobs.result_json.request` 与 `jobs.input_hash`）；② 任务 `kind=diary_extract`，键 `sha256(canonical_json(["pensieve-legacy-extract", diary_id, client_key]))`（64 hex），与 `extract`、`capture_receipt`/`op_capture_receipt` 的 `(kind,key)` 空间隔离，不交给 revision→candidates handler；③ 领取组合既有 `create_job/lease_job/job_lease_is_current/finish_job`，先取得真实跨连接写准入再查/领；`succeeded`/稳定失败先按存储身份重放（不重新 hash 当前正文），服务端版本/正文 CAS 只在首次领取与发布事务内执行；活跃租约返回 202 `{job_id,status:'running'}` 且不调模型，过期租约可由同键请求或已注册 worker 恢复，attempts 上限 3；④ 发布事务内复核租约归属、来源存在/未撤回、outer 版本与正文哈希后，`insert_if_absent` + `set_diary_extracted` + `record_generation` + `journal` + `finish_job(succeeded, result)` 原子提交；迟到删除/撤回/改版只终结任务为稳定失败，不写 records/日记状态/generation/journal；未知内部失败与 finish 故障保留请求身份并按可重试 5xx 处理，不变成永久业务拒绝；⑤ 任务结果只存计数与 `record_ids`（无正文/quote/候选），重放按真实仍存在且属于目标日记的记录重建；purge 把任务结果清成无正文 `source_deleted` 并终结，迟到的模型结果因租约被清空不能复活，`GET /api/jobs/{id}` 不再返回已清除的 `record_ids`；⑥ 无键旧路径的响应/错误优先级不变；网页/原生键控调用方必须发送稳定键（同一意图、丢响应或 202 重试复用，明确新意图才换键），202 后用既有 `GET /api/jobs/{id}` 有界轮询，卸载即停止；⑦ 不新增按客户端的永久查询 API，也没有新增数据库列/版本迁移，`jobs` 的备份行形状与 schema 13/backup v8 不变。动态验证（pytest/HTTP/Node/浏览器）待 Root 串行执行，不能把本说明当验收。
- **本次修订（T15 POST 与完整 save_draft，2026-10-18）**：① `POST /operations` 标 `implemented`、只公告 `save_draft`；同键异文返回 operation 级 `state=rejected` + `operation_key_reused`（HTTP 200），不覆盖原行；② 写路径在真实 SQLite 写边界内重查 metadata/epoch/回执/hash/依赖/映射/CAS，业务 + `journal` + applied 回执同事务；拒绝在内层回滚后写 `receipt=null` 的稳定结果，未知异常/提交失败整体回滚为 `internal_error`；③ `SaveDraftPayload.body.minLength` 改为 0（清空草稿需 `accepted_spans=[]`），`capture` 正文仍 ≥1；④ 无写去重证明（ensure、no-op）为 `applied=false`，`committed_seq` 取本事务已确认的 `published_seq`（新库可为 0）；⑤ 迁移 13 只把回执 `committed_seq` 的 CHECK 放宽到 `≥0`，列/主键/索引/已有行与备份 v8 不变。生成物 `frontend/openapi.json`/`schema.d.ts` 未手改，须由仓库脚本从运行中服务重新生成。
- **本次修订（T15 capture 共享领域入口，2026-10-18）**：旧 `POST /api/diaries/{id}/capture` 的业务块抽成唯一领域函数 `server/capture.py::save_capture`，旧路由与 `Operation.type=capture` 复用同一实现；旧路由保持原认证、404/410/422/409、结构错误 `detail`、业务键与响应形状，正常重试不会因重构变 409。机器契约不换 wire 类型（`info.version` 仍 1.0.1），只公告 `capture` 并修正 `info.x-pensieve-note` 对已实施写路径的过期描述。capture 回执口径见 §5；旧 `capture_receipt` 与 ops `op_capture_receipt` 两套 kind 不混用；`frontend/openapi.json`/`schema.d.ts` 未手改。
- **本次修订（T15 判断作答/审核，2026-10-18）**：`Operation.type=judgment_answer|judgment_review` 接入同一 POST：复用 `server/judgments/review.py` 的 `answer_case`/`review_case`（领域规则不改，旧 HTTP 认证、409/422 与 `detail` 形状不变），只增加 ops 边界：wire `option_id`/`free_text` 必填可空但按动作显式核对（`select` 只允许 `option_id`，`skip`/`uncertain`/`need_more_information` 都不允许，`clarify` 只允许 `free_text`），不把不合法字段静默丢弃；`expected_version` 是 `case_version`，`0` 不创建判断案例。成功回执 `entity_ref=judgment_case`、`result_version` 是本次真实 `case_version`、`entity_generation=1`、`client_entity_id/revision_id/run_id=null`；拒绝先落 `receipt=null`，`source_changed→invalidated/source_invalidated`、`case_version_conflict→conflict/version_conflict`（带真实 `current_version`）、不存在/异 owner 不泄露、其余→`invalid_request`。本批 `FEATURES` 增加两项（共 4 类公告），`Operation.type` 冻结枚举仍 11 项，其余 7 类提交时明确拒绝；机器契约无 wire 变化（`info.version` 仍 1.0.1），`frontend/openapi.json`/`schema.d.ts` 未手改。
- **本次修订（T15 条目撤回/日记撤回，2026-10-18）**：`Operation.type=item_revoke|diary_withdraw` 接入同一 POST：旧 `POST /api/items/{id}/revoke`、旧通用 `POST /api/items/{id}/review` 的 revoke 分支与旧 `POST /api/diaries/{id}/withdraw` 抽成唯一领域函数 `server/dataset_service.py::revoke_item` / `withdraw_diary`（旧路由保持原认证、400/404/409 与 `detail` 形状、专用撤回的重复撤回幂等、通用 review 的版本围栏、日记存量 `expected_version=0` CAS）。回执口径见 §5；两类型复用既有 `WithdrawPayload`，机器契约无 wire 变化（`info.version` 仍 1.0.1），`frontend/openapi.json`/`schema.d.ts` 未手改。本批 `FEATURES` 增加两项（共 8 类公告），`Operation.type` 冻结枚举仍 11 项。
- **本次修订（T15 日记永久清除，2026-10-18）**：`Operation.type=diary_purge` 接入同一 POST：旧 `POST /api/diaries/{id}/purge` 的确认/归属/版本围栏与删除闭包抽成唯一领域函数 `server/dataset_service.py::purge_diary`（内部仍是唯一的 `Database.purge_source`），旧路由保持原认证、400/404/409 优先级与 `detail` 形状，以及只属于旧 wire 的 `all`/`with_derived` scope；wire 只接受冻结的 `DiaryPurgePayload.scope=diary|content_only` 与 `confirm=true`，`diary` 映射旧 `all`，不把旧 `all` 当成合法 wire 值。两个 scope 按真实墓碑给出回执：`scope=diary` 删除日记行与派生内容，本 op 的提交证明**就是**无正文删除证明（`state=deleted`、`receipt.applied=true/deleted=true`、`error=entity_deleted`、`entity_ref=diary`、`result_version` 是删除登记后的真实 outer 版本、`entity_generation` 是真实日期代数、`committed_seq` 是本组真实末 seq、`revision_id/run_id/client_entity_id=null`）；`scope=content_only` 只清正文并把日记保留为 `withdrawn` 日记，目标没有被删除，本 op 回执仍是真实 `applied`（不谎报 deleted）。清除回执在真实 purge 之后同一外层事务内保存，第一响应与 GET/同键重放逐字段一致；被清正文的旧 applied 回执仍走既有 rewrite 变删除证明，false ensure 保留 `applied=false`，原拒绝不升级。新 op 对已删目标是 `entity_deleted`（`receipt=null`，无伪造 applied/seq）。本批 `FEATURES` 增加一项（共 9 类公告），`Operation.type` 冻结枚举仍 11 项；机器契约无 wire 变化（`info.version` 仍 1.0.1），`frontend/openapi.json`/`schema.d.ts` 未手改、本批不触发重新生成。
- **本次修订（T15 候选审核，2026-10-18）**：`Operation.type=candidate_review` 接入同一 POST：旧 `POST /api/candidates/{id}/review` 的审核块抽成唯一领域函数 `server/dataset_service.py::review_candidate`（旧单条、旧 `batch-review` 与 ops 共用；旧路由保持原认证、400/404/409/422 与 `detail` 形状、合法 `expected_entity_version=0` 存量 CAS、逐项 savepoint 与整批 group）。decision 固定映射 `accept→approve`、`reject→reject`、`needs_clarification→旧 skip`；accept 保留真实更正路径（按 kind 校验 `correction`、写 `correction-{candidate}` 题目与答案、正式条目、memory job、关闭已解题目与 `review_events`）。**`CandidateReviewPayload` 新增可选 `correction: object|null`，只允许 accept 携带非 null；`reason` 仍 nullable 并明确 500 字符上限**。三个动作都按真实候选→修订→日记归属与证据段当前性授权（撤回/替换 `source_invalidated`，悬空/异 owner `invalid_request`，追加原文保留有效证据）。成功回执 `entity_ref=candidate`、`result_version` 是本事务后的候选 outer `entity_version`、`entity_generation=1`、`client_entity_id/revision_id/run_id=null`。本批 `FEATURES` 增加一项（共 6 类公告），`Operation.type` 冻结枚举仍 11 项；机器契约只改 `CandidateReviewPayload`（`info.version` 仍 1.0.1），`frontend/openapi.json`/`schema.d.ts` 必须由 Root 用仓库脚本从运行中服务重新生成，作者未手改。
- **本次修订（T15 题目作答，2026-10-18）**：`Operation.type=question_answer` 接入同一 POST：旧 `POST /api/questions/{id}/answers` 的作答块与旧 `/skip` 路由抽成唯一领域函数 `server/dataset_service.py::answer_question`（旧路由保持原认证、400/404/409/422 与 `detail` 形状、合法 `expected_entity_version=0` 存量 CAS）；ops 只做信封→领域调用、领域事实→稳定错误、回执组装。**`QuestionAnswerPayload` 是已公告 payload，不再 planned**：必需 `action=answer|skip|dismiss`，`raw_response` 仍需存在但可为 null（answer 非空且保留 2000 字符上限与当前选项校验；skip/dismiss 必须 null，非 null 直接拒绝，不静默丢弃），`question_version` 是题目业务版本。信封 `expected_version` 是题目 outer `entity_version`，`0` 不用于作答；成功回执 `entity_ref=question`、`result_version` 是本事务后的真实 outer `entity_version`、`entity_generation=1`、`client_entity_id/revision_id/run_id=null`，同业务同答案的 no-op 为 `applied=false` 且取已确认 `published_seq`。本批 `FEATURES` 增加一项（共 5 类公告），`Operation.type` 冻结枚举仍 11 项；机器契约只改 `QuestionAnswerPayload`（`info.version` 仍 1.0.1，wire 信封/回执/错误类型不变），`frontend/openapi.json`/`schema.d.ts` 必须由 Root 用仓库脚本从运行中服务重新生成，作者未手改。
- **本次修订（T15 条目更正，2026-10-18）**：`Operation.type=item_supersede` 接入同一 POST：旧 `POST /api/items/{id}/supersede` 的准入与同事务派生写入抽成唯一领域函数 `server/dataset_service.py::supersede_item`（新正式条目仍由 `Database.supersede_item` 创建；旧路由保持原认证、404/409/400/422 与 `detail` 优先级及响应）。**`ItemSupersedePayload` 从旧 planned 的 `statement` 改为真实业务形状**：必需 `payload`（对象，按旧条目真实 kind 校验）、`display_text`（可空，非空 ≤500）、`reason`（非空）、`supersedes_item_version`；外层 `additionalProperties=false`。信封 `expected_version` 与 payload 版本都表示旧条目当前 `item_version`，必须相等并通过真实 CAS，`0` 不能创建目标；旧条目 `revoked`/`superseded`、非法 kind payload、来源失效与 owner 无法证明都在写前拒绝，导入条目没有本地 revision 不误拒。成功回执指向**新** personal_item，`result_version` 是新 `item_version`、`entity_generation=1`、`committed_seq` 是本组真实末 seq，旧/新 ID 不混用；同键重放不创建第二个新条目/问答/任务。本批 `FEATURES` 增加一项（共 10 类公告），`Operation.type` 冻结枚举仍 11 项，仅 `dataset_export_create` 未公告；机器契约只改 `ItemSupersedePayload`（`info.version` 仍 1.0.1），`frontend/openapi.json`/`schema.d.ts` 必须由 Root 用仓库脚本从运行中服务重新生成，作者未手改。

- **本次修订（T15 两域导出创建，2026-10-18）**：`Operation.type=dataset_export_create` 接入同一 POST，覆盖个人与判断两个真实域。**`DatasetExportCreatePayload` 从旧 planned 改为 P8 已批准形状**：必需 `export_domain=personal|judgment`、`format`、`membership_hash`、`expected_eligibility_version`，`additionalProperties=false`。个人域 `format=personal-jsonl|fact-qa-jsonl|decision-v2`、`membership_hash=null`，资格版本允许 0（新库无 personal_item 变化）；判断域 `format=pensieve-judgment/1|decision-v2|agentjev`、`membership_hash` 必须是真实 preview 返回的 64 位十六进制键，资格版本沿 preview（当前 1）。共同 `decision-v2` 名称不能被用来猜域，域必须显式声明。信封固定 `expected_version=0`、`entity_id=null`、`client_entity_id=null`、`diary_date/diary_generation=null`（online-only，无离线身份映射）。领域实现只一份：个人域把旧 `POST /api/datasets/exports` 的资格校验/快照、`build_export`、发布抽成 `server/datasets/export_service.py` 的最小共享函数，判断域复用 `server/judgments/exports.py` 的 `prepare_build/compose_build/publish_build`（preview membership/valid_members 行为不变）。**锁边界**：准备阶段只读预检并冻结输入，纯构建在写锁外执行；发布事务重查 epoch/owner/op_id+request_hash/feature/依赖、资格、成员与来源后，把真实 `dataset_exports` 行、`export_file` 变化日志与永久回执原子提交。已存 op 直接重放不重新构建；两个连接即使都完成构建也只发布一次；判断域 `preview` 的真实写入只存在于旧 preview 路由与发布事务内（准备阶段不写 preview/分区/业务行）。成功回执 `entity_ref=export_file`（真实新导出行 ID，不是 preview 行）、`result_version` 是首次登记的真实同步版本（通常 1）、`entity_generation=1`、`committed_seq` 是本组真实末 seq、`revision_id/run_id/client_entity_id=null`；缺行/异 owner/预览行冒充 ready 一律失败关闭。本批 `FEATURES` 增加一项（共 11 类公告，目标枚举全接入），机器契约改 `DatasetExportCreatePayload` 并给 `Operation` 增加 `dataset_export_create → expected_version=0` 绑定（`info.version` 仍 1.0.1）；`frontend/openapi.json`/`schema.d.ts` 必须由 Root 用仓库脚本从运行中服务重新生成，作者未手改。

- **本次修订（T14 B2 稀疏快照存储，2026-10-18）**：只改服务端存储与页游标内部形状，**wire 响应字段与 Schema 不变**（`SnapshotPage`/`SnapshotCompleteResponse` 不变，`info.version` 仍 1.0.1）。`POST /snapshots` 默认登记稀疏父：固定 H 与 `page_count`（当前投影+永久墓碑条数）但不复制正文；H 之后第一次触达某身份时由 `sync_snapshot_preimages` 冻结其 H 时旧状态（active/absent/deleted）。分页把 current 与写前副本按身份键集有界合并（每来源每窗≤200 行，每页仍≤200 项/512 KiB 实际 UTF-8）；稀疏页游标内部为 `phase/type/id/H`，旧物化 `position` 游标与新格式互不解释，串用/篡改一律 `cursor_expired`。`complete` 逐窗校验固定视图后以短写事务重验状态/TTL/epoch/floor 并首次 CAS 固定 H2。迁移 14 与 15 只追加服务端存储（迁移 15 的 `sync_detail_expectations` 是 runtime 派生事实，保存 current 版本注册时的详情字节，用于区分“H 时没有详情”与“注册后丢失”；缺失/版本错配失败关闭，合法零详情保留），backup v8 形状不变，旧物化快照继续可读；机器契约与生成物须由仓库脚本从运行中服务重新生成，作者未手改。

- **本次修订（LAYA-188 T19 处理状态只读接口，2026-10-23）**：新增**独立只读子资源** `GET /api/mobile-sync/operations/{op_id}/processing`，标 `x-pensieve-status: implemented`。响应恰为六字段（`contract_version`、`epoch`、`op_id`、`request_hash`、`status`、`processing`），`status` 只有 `available/unavailable/source_invalidated/entity_deleted` 四值：只有 `available` 带 `processing`，其余必须为 null，且不返回回执、正文、片段、建议、案例或原始错误。`processing` 复用冻结 `judgment-v1` 的完整 `ProcessingResponse`（真实 `$ref`，不复制、不放宽），九态原样透传，`error` 复用 `ContractError`。请求必须带原操作的 `contract_version`、原 `epoch` 与原 `request_hash`（64 位小写 hex）；epoch 不等于当前世代仍是 `epoch_changed`，已知同世代行的 `request_hash` 错配是 `invalid_request` 且绝不重执行，未知 op 不泄露其它记录。`unavailable` 表示同世代没有已知的成功 capture 证明（未知 op、非 capture、拒绝/冲突或旧世代行），不能解释成“未执行”。已删除/已失效的原生命周期分别返回 `entity_deleted`/`source_invalidated` 且不返回 run；损坏、缺失、异 owner 或错配的证明一律脱敏 `internal_error`，不降级成 available/null 成功。读取复用既有会话、epoch 与生命周期判定，并在**同一读快照**内完成，不 bootstrap、不维护、不写事务、不结算、不改原回执、不触发模型或 worker。**旧 8 条路由、既有组件语义、`FEATURES`/`LIMITS`、旧 GET/POST 字节形状全部不变**，`info.version` 1.0.1→1.1.0（仅新增只读路由），`contract_version` 仍 `pensieve-mobile-sync/1`；`frontend/openapi.json`/`schema.d.ts` 必须由 Root 用仓库脚本从运行中服务重新生成，作者未手改。

## 1. 能力范围

契约覆盖计划 §7 的新增接口，并复用已有业务语义（`capture` 回执、判断回答/审核 CAS、导入哈希校验、任务幂等键与租约）。

纳入：

- 能力发现、一致性初始快照、增量变化、大对象详情分页、操作信封与回执查询。
- 写操作：草稿保存、整理提交（capture）、本人回答、案例审核/用途授权、事实/偏好问答与候选审核、条目更正/撤回、日记撤回/清除、导出创建。
- 错误、大小限制、版本/生命周期、epoch、删除墓碑、旧写围栏、迁移与备份升级。

不纳入（首版）：多用户 SaaS、CRDT、端到端加密、任意实体全表返回、按客户端 ID 批量读取、长轮询/无限 SSE 作为持久同步日志、客户端自定 owner。

## 2. 协议标识与空间

| 字段 | 语义 |
| --- | --- |
| `contract_version` | 固定 `pensieve-mobile-sync/1`。语义变更必须升级版本，不静默重释已发送操作。 |
| `server_id` | 服务端实例身份；endpoint 或 base path 不是身份。 |
| `owner_id` | 由会话/服务端生成，客户端不得指定。首版固定单用户空间。 |
| `epoch` | 服务端为当前数据库世代签发的标识；恢复备份、替换数据库、purge 大范围失效都会产生新 epoch。旧 epoch 的请求明确失败，不静默应用到新库。 |

客户端按 `server_id + epoch` 隔离本地库/游标/队列。切换服务器或 epoch 变化后，未发送草稿进入隔离区，禁止自动回放旧请求。

## 3. 实体范围与生命周期

同步投影只包含 UI 读取所需字段；正文/长选项/证据用版本化 `detail_ref` 分页读取。`entity_version` 独立于 `case_version`，用于覆盖“案例版本不变但来源状态失效”的变化。

| 实体 | 版本字段 | 生命周期 | 投影/详情 |
| --- | --- | --- | --- |
| `diary` | `diary_version` | `active` / `withdrawn` / `deleted` | 日期、撤回状态、当前修订引用；正文走 detail |
| `draft` | `draft_version` | `active` / `deleted` | 正文（≤50,000 code points）、`accepted_spans`、`device_id` |
| `revision` | `revision_no`（不可变） | `active` / `invalidated` | `body_hash`、模板版本/日期；正文走 detail，缺失正文不得伪造证据 |
| `judgment_case` | `case_version` + `source_state` | `current` / `invalidated` / `deleted` | 案例 payload 引用；回答/审核必须绑定看到的版本 |
| `judgment_answer` | `answer_version`（不可变行固定 1） | `active` / `invalidated` | 与 case/question/options 版本绑定；typed 详情逐动作沿用 `AnswerRequest.answer` |
| `personal_item` | `item_version` | `active` / `superseded` / `revoked` / `deleted` | `source_state`、导出资格 |
| `question` | `question_version` | `open` / `answered` / `skipped` / `deleted` | 题目引用；旧 `raw_response` 与新 typed 回答分开 |
| `candidate` | 候选 outer `entity_version`（即 `candidate_version`，同步登记版本） | `proposed` / `needs_clarification` / `ready_for_review` / `accepted` / `rejected` / `invalidated` | 审核状态；不把模型输出当本人确认；来源失效用真实 `invalidated`，不伪装 `rejected` |
| `export_file` | 无业务 CAS | `ready` / `expired` / `invalidated` | 训练包/个人数据/服务器备份三类不混用 |

外层 `entity_version` 是同步登记的单调版本，与上表的业务版本**独立**（来源失效等场景即使业务版本不变也推进外层版本）。九类实体的 wire 投影/详情字段与真实业务列映射见 §13；登记时的内部 T13 metadata 不是 wire payload。

生命周期规则：

- 删除只产生永久轻量墓碑（`entity_id`、`entity_version`、`generation`、`diary_date`、`committed_seq`、`epoch`），不保留原文；实体 ID 永不复用。
- 来源失效（`source_state != current`、撤回、purge）使关联离线副本与未发送操作立即标记 `invalidated`，不得用旧回执伪装成功。
- purge 使相关快照失效并推进游标下限；后续读取返回 `cursor_expired`/`invalidated`，不静默跳过抹去的历史。
- 本地 dirty 草稿不被远端 upsert 覆盖；先保存 `base/remote` 再进入冲突流程。未解决冲突只暂停该实体队列。

### 3.1 离线新建、日期 generation 与永久墓碑

- 每个日期槽位（`diary_date`）有单调递增的 `diary_generation`，属于日记/草稿身份而不是业务版本。槽位从未存在时下一个 generation 为 `1`；删除不回收 generation；同日期重建必须 `generation + 1`。
- 离线新建是 `save_draft` + `expected_version=0`：`entity_id=null`，`client_entity_id` 非空且跨重试稳定，`diary_date` 与 `diary_generation` 必填。服务端在同一事务内分配规范实体 ID、登记 `client_entity_id → entity_id` 永久去重映射，并在回执返回 `entity_ref`、`entity_generation`、`client_entity_id`。该要求只适用于 `save_draft` 的离线创建：`dataset_export_create` 等 online-only 操作也用 `expected_version=0`，但没有客户端身份映射，`client_entity_id` 必须为 null。创建时 `body` 可为空串（清空意图），`accepted_spans` 必须为 `[]`；服务端只创建一次首稿（`draft_version=1`），不先插空稿再二次保存。
- 同 `client_entity_id` 的另一个 op（不同 `op_id`）重放不重复创建：返回同一 `entity_ref`，回执 `applied=false`，表示“创建意图已由既有实体满足”。
- 同日期删除后**显式重建**：用户明确动作，使用新的 `client_entity_id` 和 `diary_generation = 墓碑 generation + 1`；服务端创建新实体 ID。旧 `ensure`/旧 generation 创建返回 `generation_stale`（含 `current_generation`）；旧实体 ID 的写入返回 `entity_deleted` 的无正文墓碑证明。两者都不得复活旧内容。
- **本次修订（生产 OpenAPI 类型接入，2026-10-17，语义不变）**：已注册六条读路由在 FastAPI 声明中接入本契约的冻结请求/成功/错误 schema（`CapabilitiesResponse`、`SnapshotCreateRequest`、`SnapshotCreateResponse`/`SnapshotPage`、`SnapshotCompleteResponse`、`ChangesPage`、`DetailChunk`，错误统一 `#/components/responses/MobileSyncError`），避免 live 文档只留 `additionalProperties=true` 宽字典与默认 `HTTPValidationError`。schema 输入以 `server/contracts/android-sync-v1.openapi.json` 随服务端发布，测试要求它与本冻结文档逐字节一致；`judgment-v1` 的两条跨文档 `$ref` 在加载时本地化为生产已发布的同值组件，不整份复制 judgment DTO。`operation.requestBody`/`responses` 是文档声明，运行时仍是现有业务构造与纯不变量校验，不等价于 JSON Schema 拒绝全部非法请求。
- `client_entity_id` 映射与墓碑属于最小去重元数据，**不随 90 天变化日志淘汰**；被拒结果也按 `op_id` 永久去重（同 `op_id` 重放得到同一拒绝结果）。
- 快照与增量都携带墓碑（`SnapshotItem.tombstone` / `ChangeRecord.tombstone`）；新设备无需猜测日期槽位 generation 即可知道已删日期及其 generation。快照墓碑必须满足 `committed_seq ≤ high_water`（固定 H 物化）；H 之后的删除只出现在增量中。

## 4. 接口

所有路径在 `android-sync-v1.openapi.json` 中定义；T15 已注册 `POST /api/mobile-sync/operations` 与 `GET /api/mobile-sync/operations/{op_id}`，两条都标 `x-pensieve-status: implemented`。POST 只公告 `capabilities.features` 里的类型（当前 11 类全部公告：`save_draft`、`capture`、`judgment_answer`、`judgment_review`、`question_answer`、`candidate_review`、`item_supersede`、`item_revoke`、`diary_withdraw`、`diary_purge`、`dataset_export_create`）；撤下公告后新类型仍按请求级拒绝且不写回执。已注册读路由的请求体、成功响应与请求级错误在 FastAPI 声明中直接引用本契约的冻结 schema（`server/contracts` 随服务端发布的同一文档副本，两条 `judgment-v1` 外部 `$ref` 在加载时本地化为生产已存在的同名组件指针，不复制第二套 DTO）。

| 接口 | 目的与约束 |
| --- | --- |
| `GET /api/mobile-sync/capabilities` | 返回 `contract_version`、`server_id`、`owner_id`、`epoch`、全部上限与支持操作；不返回密钥、不返回正文。 |
| `POST /api/mobile-sync/snapshots` | 在单一 SQLite 事务内固定 `high_water` H 并登记快照父行（默认稀疏：不复制正文，H 之后第一次变化由写前副本冻结旧状态；旧物化快照继续可读）；返回首页。同步屏障：暂停该空间 outbox drainer，排空/核对在途操作；本地编辑继续落盘但不新发网络写。 |
| `GET /api/mobile-sync/snapshots/{snapshot_id}?cursor=` | 只读固定逻辑视图（当前投影/永久墓碑 + 写前副本）分页；过期/失效返回 `snapshot_expired`，不能混入新时点数据。 |
| `POST /api/mobile-sync/snapshots/{snapshot_id}/complete` | 校验完整性与有效性，返回第一次完成时固定的追赶水位 `catch_up_high_water` H2 与绑定本快照 server/owner/epoch/H/H2 的不透明 `catch_up_cursor`；重复调用返回相同 H2 与游标，H=H2 的空追赶也返回非空游标。 |
| `GET /api/mobile-sync/changes?cursor=&limit=` | 返回 `upsert`/`delete`/`invalidate` 与不透明 `next_cursor`（**永远非空**，终页也返回检查点）；重复变化允许、漏变化不允许；响应携带 `page_bytes`（与快照页同口径，使冻结的 512 KiB 预算可观测）。客户端只回传服务端给的游标，不拼 `c-<H>`、不解析、不跨 owner/snapshot 借用。 |
| `GET /api/mobile-sync/details/{ref}?chunk=` | 按固定实体版本读取大正文/选项/证据，最大 256 KiB/块；重建后的详情值必须符合 §13 的九类 `EntityDetail`；权限、hash、删除检查同普通读取，缺失/已删除是 404/410，不是 null 成功。 |
| `POST /api/mobile-sync/operations` | `implemented`：操作信封，首版 `operations` 上限固定为 1；每项独立原子回执，同实体按序发送。当前执行已公告的 `save_draft`（草稿创建/更新/清空、离线身份映射、永久回执）、`capture`（草稿 CAS + 冻结修订 + 排队，不调模型）、`judgment_answer`/`judgment_review`（复用既有判断作答/审核领域函数，回执指向 `judgment_case`）、`question_answer`、`candidate_review`、`item_supersede`/`item_revoke`、`diary_withdraw`/`diary_purge`、`dataset_export_create`（个人/判断两个真实域，唯一的两阶段操作）；撤下公告的类型返回请求级 `invalid_request`，不执行、不写回执。 |
| `GET /api/mobile-sync/operations/{op_id}?contract_version=&epoch=` | `implemented`：`op_id` 长度 8–64；两个 query 必填非空，epoch 使用原操作的世代。只读已存回执与当前生命周期；`unknown` 不等于未执行，详见 §4.2。 |
| `GET /api/mobile-sync/operations/{op_id}/processing?contract_version=&epoch=&request_hash=` | `implemented`：独立只读子资源，读取一个**已知 capture 操作**的处理状态。三个 query 必填非空，`request_hash` 为 64 位小写 hex 且必须等于原回执摘要。响应恰六字段、`status` 四值；只有 `available` 带 `processing`（冻结 `judgment-v1` 的 `ProcessingResponse`），详见 §4.3。 |

任务结果首版复用 `GET /api/diaries/{id}/insights?revision_id=` 与 `GET /api/judgment-cases/{id}`；不新增按任意客户端 ID 的全表读取。

### 4.1 服务端事务顺序

以下为 `POST /operations` 的事务顺序（当前接通 `save_draft`、`capture`、`judgment_answer`、`judgment_review`、`question_answer`、`candidate_review`、`item_supersede`、`item_revoke`、`diary_withdraw`、`diary_purge` 与 `dataset_export_create` 两个真实域；导出是唯一的两阶段操作，见 §4 的 `dataset_export_create` 行与本次修订说明）；GET 只执行 §4.2 的读取流程。

1. 校验会话、`contract_version`、空间与 `epoch`：协议不兼容返回 `invalid_request`，epoch 不匹配直接返回 `epoch_changed`，不查回执、不落库。信封、`type`↔`payload` 绑定与 `operations` 上限用冻结 schema 校验；失败同样是请求级错误。
2. 进入真实 SQLite 写边界（外层事务内先 `UPDATE sync_metadata` 取得写准入）后，重查 metadata/epoch 与已知 `op_id`：同键同请求返回已存回执/结果，并叠加当前生命周期。只有原 `state=applied` 的目标后来被删除/失效时才叠加 `state=deleted`/`invalidated`，始终保留原 `receipt.applied`（包括 ensure 的 false）、`result_version`、`committed_seq` 与 `request_hash`，不重新执行、不返回正文；原拒绝不升级为成功或 deleted。同键不同请求返回 operation 级 `state=rejected` + `operation_key_reused`（HTTP 200，原行不变、不写第二行）。行 owner 不一致返回脱敏 `internal_error`；行属于旧 epoch 返回请求级 `epoch_changed`。`RLock` 或 ready 时只读的 `ensure_read_model` 不能替代这条跨连接写边界。
3. 新 op 先检查 `type ∈ features`（未公告即拒绝），再解析一次 `depends_on`：每个依赖必须是当前 owner/epoch 且带完整历史成功证明（`state=applied`，含 false ensure；purge 后完整删除证明与读时失效叠加也算“提交过”）；未知、旧 epoch 或原拒绝都不算满足，返回请求级 `invalid_request`，不执行、不写本 op 回执。
4. 写边界内校验实体存在/未删除、日期槽位 generation、离线映射及 `expected_version`（CAS）；旧 generation 的创建返回 `generation_stale`，旧映射指向已删除实体返回 `entity_deleted`，不能复活。领域拒绝在内层 SAVEPOINT 回滚业务与变化日志后、外层提交前写入 `receipt=null` 的稳定结果；内层清理失败或 rollback-only 时不补写拒绝。
5. 调用已有共享业务函数（不通过 HTTP 调用同进程旧路由、不复制业务逻辑）。
6. 业务更新、变更日志（同事务 `group_id`/`group_size`）、操作回执写在同一事务；外层 `RELEASE` 是唯一提交点，提交后才算成功。未预期异常不持久化为领域拒绝，外层整体回滚并返回脱敏 `internal_error`（retryable）。

回执与实体映射只保存 `op_id`、请求摘要、结果/实体/版本/`committed_seq`/epoch 与最小去重元数据，不复制正文。变化日志按 90 天或 256 MiB 淘汰（按完整事务组；字节按投影/墓碑的真实 UTF-8 字节计费，不是字符数或数据库磁盘大小），回执与映射的最小去重元数据不随变化日志淘汰。维护在新建快照前、**真实业务写入提交并释放业务锁之后**、HTTP 读侧进入（`state`/`changes`）以及应用启动恢复时执行，不要求客户端再建快照才能回收；只看 changes 或无新业务写时也会真实物理回收，不以“读时拒绝 TTL”代替清理。字节门槛直接读同事务触发器维护的精确账本（`sync_log_accounting`，变化行插入/墓碑回填/删除的 O(1) 增减），不在物理库变大后每次提交 `SUM` 全部日志；单轮维护有明确的扫描/整组淘汰/无引用详情回收上限，未收敛时门槛保持为真、下一次继续，不静默放宽容量。

### 4.2 操作状态查询

GET 必须携带 `contract_version=pensieve-mobile-sync/1` 和原操作的 `epoch`，不能在恢复后悄悄替换成新 epoch 继续查询旧操作。`op_id` 长度必须为 8–64；path 不合法、query 缺失/为空或协议不兼容返回顶层 400 `invalid_request`；未登录返回 401 `auth_required`。请求 epoch 与当前世代不符时，在查找回执前返回 409 `epoch_changed`；缺少 sync metadata 也返回该错误，GET 不触发初始化。

请求有效后，在同一 SQLite 读快照中核对当前主体、回执及目标生命周期。查到行后先检查 owner；异 owner 返回顶层 500 `internal_error`，绝不返回其内容，也不因行 epoch 旧而改成 unknown。没有该行，或 owner 相同但行 epoch 属于旧世代时，返回 200 `OperationStatusResponse(state=unknown, receipt=null, error=null)`；`unknown` 不能解释为“未执行”。v1 回执没有 TTL，不产生 `expired`。

只接受符合完整 `OperationResult`/`OperationReceipt` 形状且与存储列一致的结果；非法 JSON、非对象、旧三字段 proof、缺字段或身份/状态冲突返回顶层 500 `internal_error`。响应不携带原始内容，不靠当前实体猜测缺失的历史证明，也不把坏数据伪装成 unknown。

- 原 `state=applied` 的目标当前已删除：叠加 `state=deleted`、`receipt.deleted=true` 与 `entity_deleted`；当前失效则叠加 `state=invalidated`、`receipt.deleted=false` 与 `source_invalidated`。两者均保留原 `receipt.applied`，包括 false ensure，以及原 hash、版本和提交 seq；叠加错误确定性生成，重复读取保持稳定。
- 原 `deleted` 结果及 `rejected/conflict/invalidated` 拒绝结果保留原状态、回执与错误；目标后来删除不把原拒绝改写为成功或删除证明。其余合法 applied 结果原样返回，旧回执不产生新授权。
- GET 不执行业务、不创建或改写回执/身份映射、不推进写入或调用模型。撤下某项 feature 后仍允许查询已有回执；当前 `FEATURES=('save_draft', 'capture', 'judgment_answer', 'judgment_review', 'question_answer', 'candidate_review', 'item_supersede', 'item_revoke', 'diary_withdraw', 'diary_purge', 'dataset_export_create')` 只公告真实接入的草稿保存、整理提交、判断作答/审核、题目作答、候选审核、条目更正、条目撤回、日记来源撤回、日记永久清除与两域导出创建，GET 与已知 op 重放不查 feature。
- capture 回执的来源叠加：草稿 registry 只记录草稿自身的删除/失效，撤回日记或后续修订不会改写它；GET（与实际 POST 重放）对带 `revision_id`/`run_id` 的回执按真实来源补最小判定。revision 或 run 缺失、异 owner、run 与 revision 不匹配一律 fail-closed（脱敏 500）；日记已撤回或该 revision 已不是 `latest_revision_id` 时叠加 `state=invalidated` 与 `source_invalidated`，保留原 `receipt.applied`（true）、`result_version`、`committed_seq` 与 `request_hash`，不返回正文。完整历史成功证明仍满足 `depends_on`；本 op 自己的来源/CAS 独立拒绝，拒绝与 `unknown` 从不改写成成功。

purge 与查询使用一致的完整回执规则：优先复用合法已存字段保存无正文删除证明，保留原 hash、版本、提交 seq 与身份；完整拒绝和 false ensure 不被缩成三字段 proof。旧或畸形 proof 仍须清除正文、保留去重行，但不能补猜为合法回执；GET 对其返回上述 internal_error。`save_draft`、`capture`、`judgment_answer`、`judgment_review`、`question_answer`、`candidate_review`、`item_supersede`、`item_revoke`、`diary_withdraw` 与 `diary_purge` 都已接入 POST 作为真实回执写入者；其成功、拒绝、重放与 purge 后的读取仍须由真实业务行、journal 与完整回执同事务验收，存储夹具不能替代。capture 的 applied 证明在 purge（`diary`/`content_only`）后清空 `revision_id`/`run_id`、保留原 `applied`/`result_version`/`committed_seq`，不重新排队。

### 4.3 处理状态读取（LAYA-188）

`GET /api/mobile-sync/operations/{op_id}/processing` 是**独立只读子资源**，不是旧操作状态响应的一个新字段：`OperationStatusResponse` 与 `OperationResult` 仍严格拒绝新增字段，回执格式、`FEATURES`、`LIMITS` 与旧 GET/POST 字节形状都不变。可变 run 状态因此只出现在本接口，不写进任何固定回执。

请求：`op_id` 长度 8–64；`contract_version=pensieve-mobile-sync/1`；`epoch` 用原操作世代；`request_hash` 为 64 位小写 hex。四者任一不合法都是顶层 400 `invalid_request`，未登录是 401 `auth_required`。请求 epoch 与当前世代不符时，在查找回执前返回 409 `epoch_changed`；缺 sync metadata 同样返回该错误，读取不触发初始化。

响应恰六字段：`contract_version`、`epoch`、`op_id`、`request_hash`、`status`、`processing`。`status` 只有四个取值：

| `status` | 含义 | `processing` |
| --- | --- | --- |
| `available` | 同世代存在该 capture 的真实 applied 提交证明 | 冻结 `judgment-v1` 的完整 `ProcessingResponse` |
| `unavailable` | 同世代没有已知的成功 capture 证明：未知 op、非 capture 操作、拒绝/冲突、旧世代行 | `null` |
| `source_invalidated` | 原提交证明仍成立，但来源已失效（日记撤回或后续修订） | `null` |
| `entity_deleted` | 原提交目标已删除 | `null` |

判定顺序与边界：

- 已知同世代行的 `request_hash` 必须等于该行已存回执的原摘要，不等时返回顶层 400 `invalid_request`，**绝不重执行**、绝不改写原行。未知 op 不查询也不泄露任何其它记录的事实。
- `unavailable` 不等于“未执行”，也不允许客户端据此自动重提；客户端必须保留本机已提交事实。
- `available` 只来自真实 applied capture 证明：run 的 `owner_id`、revision 归属、`run.revision_id` 与回执一致，且 `run.input_hash == revision.body_hash`（均为 64 位小写 hex）。run/revision 只来自原回执，客户端不能指定。
- 原生命周期叠加为 invalidated/deleted 时分别返回 `source_invalidated`/`entity_deleted`，**不返回 run**。
- 损坏、缺失、异 owner 或错配的本应有效的证明一律脱敏 `internal_error`（fail-closed），不降级成 `available` 或 null 成功。
- 读取复用既有会话、epoch 与生命周期判定，并在**同一读快照**内完成身份、回执、run 与 revision 的读取；不 bootstrap metadata、不跑维护、不开写事务、不结算、不修改原 `result_json`、不触发模型或 worker。
- `processing.state` 保 `judgment-v1` 的原九态（`saved`/`queued`/`extracting`/`validating`/`preview_ready`/`retryable_failed`/`terminal_failed`/`cancelled`/`stale`），不新增 success。`available` 不等于模型完成，唯一成功态是 `preview_ready`。远端错误原文不进日志，也不进客户端状态对象。


## 5. 写操作与幂等边界

`expected_version` 必填（不接受 `null` 强制覆盖）：`0` 表示“服务端必须新建，尚不存在”（此时 `entity_id=null`、`client_entity_id` 必填，见 §3.1），正整数表示对当前版本 CAS。操作类型：

| `type` | 目标 | 基准版本 | 可合并 |
| --- | --- | --- | --- |
| `save_draft` | draft | 当前 `draft_version` | 同一实体未发送的连续草稿可合并为最新快照 |
| `capture` | draft→revision | 当前 `draft_version` | 不可与其它操作合并；冻结独立快照 |
| `judgment_answer` | judgment_case | `case_version` + question/options 版本 | 不可合并 |
| `judgment_review` | judgment_case | `case_version` | 不可合并；`usage.training` 独立授权 |
| `question_answer` | question | 题目 outer `entity_version`；payload `question_version` 另核业务版本 | 不可合并 |
| `candidate_review` | candidate | 候选 outer `entity_version`（即 `candidate_version`；`0` 不用于审核已有候选） | 不可合并；更正 payload 不能丢 |
| `item_supersede` | personal_item | `item_version`；payload `supersedes_item_version` 必须等于信封版本 | 不可合并；kind payload 不能丢 |
| `item_revoke` | personal_item | `item_version` | 不可合并 |
| `diary_withdraw` / `diary_purge` | diary | `diary_version`；`diary_purge` 必须 `confirm=true` | 不可合并、不可逆 |
| `dataset_export_create` | export（`export_domain=personal|judgment`） | `expected_version=0`；payload `expected_eligibility_version` 个人域允许 0、判断域沿 preview（当前 1） | 不可合并；两域格式/成员键不能互相顶替 |

- `save_draft` 载荷：已公告的更新/创建都要求 `body`（0–50,000 code points）与 `accepted_spans`（≤100）。`body` 允许空串表示“清空草稿”，此时 `accepted_spans` 必须为 `[]`；`capture` 正文仍 ≥1。无变化保存（正文与 spans 都相同）返回 `applied=false` 的去重证明，不推进 `draft_version`、不登记新 journal；已由既有实体满足的 `client_entity_id` ensure 同样 `applied=false`。这两种无写证明的 `committed_seq` 取本事务已确认的 `published_seq`（新库可为 0），不得把 NULL 猜成 0，也不得为新证明伪造写入来填 seq；有写入的 applied 结果取本次事务组真实末 seq。
- 正文变了、版本冲突后用户合并了、授权选择变了，都必须新建 `op_id`；不得悄悄替换已发送操作的 payload。
- `expected_version=0` 表示目标尚不存在：`entity_id` 必须为 null。只有 `save_draft` 的离线创建要求 `client_entity_id`（永久去重键，见 §3.1）；`dataset_export_create` 等 online-only 操作同样用 `expected_version=0`，但不生成客户端身份映射，`client_entity_id` 必须为 null。
- **本节信封的 `expected_version=0` 与旧 HTTP 路由的 `expected_entity_version=0` 不是同一个字段，也不可互相引用为证据**：`expected_entity_version` 只出现在旧 HTTP 的候选/题目接口（`POST /api/candidates/{id}/review`、`POST /api/candidates/batch-review` 的 `items[]`、`POST /api/questions/{id}/answers`、`POST /api/questions/{id}/skip`），校验的是**已存在实体**的版本；其中 `0` 只表示该实体尚未在同步登记表 `sync_entity_registry` 登记（例如从旧库升级的存量行），是合法初始 CAS 令牌：`GET` 原样返回该 0，首次写后版本即递增（作答 `0→1`；候选审核同时登记状态变化与审核日志，故为 `≥1`），用旧 `0` 重放返回 409 `version_conflict`，缺字段仍返回 400 `version_required`。它表示“实体已存在、只是还没登记同步版本”，与本信封 `0` 的“目标尚不存在、服务端必须新建”、`entity_id=null` 语义相反；本节冻结的操作语义不因旧 HTTP 的下界调整而改变。（其它旧 HTTP 字段如日记/导出的 `expected_version`、个人条目的 `expected_item_version` 各有自己的语义与下界，同样不适用本信封规则。）
- `diary_date`/`diary_generation` 只在 `save_draft` 创建时携带；更新已有草稿或其它操作必须为 null，不能用创建字段改日期槽位。
- 回执 `applied` 区分“本操作执行了写入”（true）与“墓碑/去重证明”（false）；同键重试保留存储结果的原 `applied`。原 applied 状态的目标后来被删除时，返回原证明（含 false ensure，原 `result_version`/`committed_seq`/`request_hash`）加当前删除状态（`deleted=true`、`entity_deleted`、`current_state=deleted`），不重新执行、不返回正文；原拒绝结果不升级。
- 失败结果同样按 `op_id` 永久去重：同键同请求的拒绝/冲突必须可重放得到同一结果，不因重试改变语义。
- 不预填 `expected_version + 1`；上一项回执确认后才确定下一项基准。
- `capture` 复用现有 `CaptureRequest`/`CaptureResponse` 语义：`idempotency_key` + 请求哈希回执、`expected_version` 必填、`accepted_spans` ≤100、正文 ≤50,000 code points。原生同步的 `op_id` 与业务 `idempotency_key` 分开保存。
- **capture 回执口径（澄清，不换 wire 类型）**：wire `expected_version` 是当前 `draft_version`，不是外层的 sync `entity_version`；`0` 不支持 capture 创建（创建走 `save_draft`）。成功回执 `entity_ref` 指向 `draft`（`entity_id` 是原 `diary_id`）、`result_version` 是本次完成后的 `draft_version`、`entity_generation` 是真实日期代数、`client_entity_id=null`、`revision_id`/`run_id` 取本次真实领域返回，`applied=true` 用本组真实末 seq。拒绝先落 `receipt=null`，不留 revision/run/job/journal。同一 `op_id` 重放不重新执行；不同 `op_id` 是新意图，允许复用最近 revision/run（`create_revision` 同正文复用、`start_run` 按 revision/mode/recipe/input_hash 复用），但不强造新行。
- **judgment_answer / judgment_review 回执口径（澄清，不换 wire 类型）**：`entity_ref` 指向 `judgment_case`（`entity_id` 是 `case_id`），`result_version` 是本次提交后的真实 `case_version`，`entity_generation=1`（非日期实体，契约约定），`client_entity_id`/`revision_id`/`run_id` 为 null，`applied=true` 用本组真实末 seq；`expected_version=0` 不支持创建判断案例（稳定拒绝为 `invalid_request`）。拒绝结果为 `receipt=null` 且永久可重放；同 `op_id` 重放不重新执行，因此旧 approve 回执不会在后续 revoke/撤回/purge 后重新授予 `usage.training`，只返回原提交证明与当前生命周期。
- **question_answer 回执口径（澄清，不换 wire 类型）**：`entity_ref` 指向 `question`（`entity_id` 是 `question_id`），`result_version` 是本次提交后的题目 outer `entity_version`（与信封 `expected_version` 同口径），`entity_generation=1`，`client_entity_id`/`revision_id`/`run_id` 为 null，`applied=true` 用本组真实末 seq。`action=answer` 写真实答案并按旧流程确认/否决/待审候选与关闭已解题目；`skip` 写 `deferred`、`dismiss` 写 `dismissed`，都不造答案。已是同一答案的业务重放不新增写入，返回 `applied=false`，`committed_seq` 取已确认的 `published_seq`。`expected_version=0` 不支持题目作答（题目只能基于已存在的正版本写；稳定拒绝为 `invalid_request`）。旧 HTTP `POST /api/questions/{id}/answers` 的 `expected_entity_version=0`（存量未登记题目）语义不变，两者不可互相引用为证据。
- **item_supersede 回执口径（澄清，不换 wire 类型）**：`ItemSupersedePayload` 为 `payload`（对象，按旧条目真实 kind 校验）、`display_text`（可空，非空 ≤500 字符）、`reason`（非空，审核事件备注）与 `supersedes_item_version`（旧条目当前 `item_version`）。信封 `expected_version` 与 payload 版本必须相等，并共同通过真实 CAS；两者不等稳定返回 `version_conflict`，`expected_version=0` 不能创建目标。旧条目 `revoked`/`superseded`、真实 kind payload 非法、来源已失效（导入条目没有本地 `revision_id` 时不做该检查）或 owner 无法证明都在写前拒绝。成功时旧条目变 `superseded`、新条目 `approved` 且 `lineage.supersedes_id` 指向旧条目，同一事务写更正题目/答案、`display_text`、`memory_sync` 任务与审核事件；回执 `entity_ref` 指向**新** personal_item，`result_version` 是新条目的 `item_version`（不是旧条目或 outer 版本），`entity_generation=1`、`committed_seq` 是本组真实末 seq、`revision_id/run_id/client_entity_id=null`。旧 ID 与新 ID 不得混用；同键重放不创建第二个新条目/问答/任务，后续新目标撤回仍保留原 applied 证明，真实失效/删除按 §4.2 以新目标叠加且不重新执行。

- **item_revoke / diary_withdraw 回执口径（澄清，不换 wire 类型）**：两者复用既有 `WithdrawPayload`（`reason` 必填可空、≤500 字符，沿用旧 note；`review_events` 只记动作，不保存备注正文）。`item_revoke` 的信封 `expected_version` 与回执 `result_version` 都是真实 `item_version`（不是 outer `entity_version`），回执 `entity_ref=personal_item`、`entity_generation=1`（非日期实体）、`client_entity_id/revision_id/run_id=null`；目标已是 `revoked` 时先核正版本，再返回 `applied=false` 的真实去重证明（`committed_seq` 取已确认 `published_seq`，不重复写状态/日志/审核事件），专用旧路由“重复撤回不带版本也成功”的既有幂等只保留在该路由；旧通用review在版本匹配后仍记录每次审核。`diary_withdraw` 的信封 `expected_version` 与回执 `result_version` 是日记 outer `entity_version`（wire `diary_version`，不能与 `draft_version` 混用），回执 `entity_ref=diary`、`entity_generation` 是真实日期代数，同一事务内级联条目 `source_stale`、绑定判断案例与 typed answer、候选与题目登记，并失效导出；重复撤回沿用旧领域真实行为（再登记一条 `withdrawn` 变化、版本递增），不为 ops 另造 no-op。两类撤回都是**收紧**资格：不照搬候选确认的“来源必须当前”，`source_stale`/导入条目仍可撤回；只按真实业务行核对 owner、存在/墓碑、状态与版本。`expected_version=0` 不支持撤回已有目标（稳定拒绝为 `invalid_request`）。撤回成功后目标 `revoked`/`withdrawn` 是本操作目的，读取不叠加 `invalidated`；GET/POST重放仍核对真实目标存在与owner，无法证明时脱敏500，已登记墓碑优先保留删除证明；后续真实失效/删除仍按 §4.2 叠加。
- **diary_purge 回执口径（澄清，不换 wire 类型）**：payload 是既有冻结的 `DiaryPurgePayload`（`scope=diary|content_only`、`confirm=true`），`diary` 映射旧 HTTP 的 `all`（旧 `with_derived` 只保留在旧路由）。信封 `expected_version` 是日记 outer `entity_version`（wire `diary_version`），`0` 不支持清除已有日记（稳定拒绝为 `invalid_request`）。`scope=diary` 的回执是**无正文删除证明**：`state=deleted`、`receipt.applied=true`/`deleted=true`、`error=entity_deleted`、`entity_ref=diary`、`result_version` 是删除登记后的真实 outer 版本（不是清除前的版本）、`entity_generation` 是真实日期代数、`committed_seq` 是本组真实末 seq、`client_entity_id/revision_id/run_id=null`；它与读时生命周期叠加使用同一个确定性结构，所以第一响应、GET 与同键重放逐字段一致，不重新执行清除。`scope=content_only` 清空正文并把日记保留为 正文已清空的 `withdrawn` 日记（可再按真实版本做完整清除），目标没有被删除，因此本 op 回执保持 `state=applied`、`receipt.deleted=false`，不能谎报 `deleted`；被清正文的**旧** applied 回执仍由既有 purge 重写路径变成无正文删除证明，false ensure 原样保留 `applied=false`，原拒绝不升级。新 op 对已删目标是 `entity_deleted`（`receipt=null`，无伪造 `applied`/`committed_seq`）；旧离线映射与旧回执都不能复活被清除的实体，同日重建需要新 `client_entity_id` 与墓碑 generation+1。
- **candidate_review 回执口径（澄清，不换 wire 类型）**：`entity_ref` 指向 `candidate`（`entity_id` 是 `candidate_id`），`result_version` 是本次提交后的候选 outer `entity_version`（与信封 `expected_version` 同口径），`entity_generation=1`，`client_entity_id`/`revision_id`/`run_id` 为 null，`applied=true` 用本组真实末 seq。`accept` 走真实确认（正式条目、memory job、关闭已解题目与 `review_events`），`correction` 非 null 时先按候选 kind 校验并写真实更正题目/答案；`reject` 只否决并关闭题目；`needs_clarification` 对应旧 `skip`，只改状态、不写审核事件。三个动作的 `reason` 都沿用旧 `note` 参数：现有审核事件表没有备注列，审核业务不保存备注正文；accept/reject 的动作事件仍正常写入。三个动作都按真实来源授权：撤回/替换为 `source_invalidated`，悬空引用/异 owner 为 `invalid_request`，追加原文只在证据段仍有效时保留。`expected_version=0` 不支持审核已有候选（稳定拒绝为 `invalid_request`）；旧 HTTP 的 `expected_entity_version=0`（存量未登记候选）语义不变，两者不可互相引用为证据。
- capture 的两套业务键：旧 HTTP 用 `capture_receipt`，键是 `sha256(json(['pensieve', diary_id, idempotency_key]))`（字节口径未变）；ops 用独立 kind `op_capture_receipt`，合成业务键为 `sha256(canonical_json(['pensieve-mobile-op-capture', op_id]))`（64 hex），再由领域函数按旧口径与 `diary_id` 一起哈希。`(kind, idempotency_key)` 唯一约束使两套键空间不可能互相命中；不靠字符串前缀复用旧 kind。领域回执在同一业务事务内 `create_job` + `finish_job`，提交可见时已经 `succeeded`，worker 领不到 queued 行。
- 在线审核、导出创建等有副作用请求也走本信封，同样有幂等回执；“只在线”不等于不会丢响应。

## 6. 错误

错误对象 `code`、`message`、`retryable`，可选 `request_id`、`current_version`、`current_state`。HTTP 映射与客户端处理：

- **请求级失败**（会话、epoch、解析、限流、服务器错误）返回 HTTP 4xx/5xx，响应体为 `MobileSyncError`。
- **操作级失败**（版本冲突、删除、来源失效、同键不同内容、大小超限）返回 HTTP 200 + `OperationsResponse`，逐项在 `result.state`/`result.error` 中给出同一 code；客户端按结果出队/对账，不得因 HTTP 200 把失败当成功。

| code | HTTP（请求级） | retryable | 处理 |
| --- | --- | --- | --- |
| `auth_required` | 401 | 否 | 暂停队列，重新登录后同 `op_id` 重放 |
| `epoch_changed` | 409 | 否 | 隔离未发送草稿，重建快照，禁止回放旧请求 |
| `version_conflict` | 409 | 否 | 对账，保留 base/local/remote 三版本，用户合并后新建 op |
| `generation_stale` | 409 | 否 | 日期槽位已有更新 generation：刷新槽位后由用户明确重建，禁止自动 ensure |
| `entity_deleted` | 410 | 否 | 停止该实体队列，应用墓碑，不复活 |
| `source_invalidated` | 409 | 否 | 刷新案例/来源，旧离线确认作废 |
| `operation_key_reused` | 409 | 否 | 同 `op_id` 不同内容：人工对账，不自动换 key 重发 |
| `snapshot_expired` | 410 | 是 | 重新创建快照；不得继续拼页 |
| `cursor_expired` | 410 | 是 | 重建快照/增量；旧 outbox 暂停对账 |
| `change_group_too_large` | 422 | 否 | 单个事务组超过变化页预算：重建快照，不拆组、不无限重试同一过大组 |
| `entity_detail_too_large` | 422 | 否 | 该实体走在线读取并标“需联网”，不无限重快照 |
| `body_too_large` | 422 | 否 | 不截断，保留本地，暂停同步并说明原因 |
| `invalid_request` | 400/422 | 否 | 客户端缺陷 |
| `rate_limited` | 429 | 是 | 尊重 `Retry-After` |
| `provider_unavailable` | 503 | 是 | 有上限退避 |
| `internal_error` | 500 | 是 | 有上限退避，保留 op 待对账 |

版本冲突不得以空 `expected_version` 重试，也不得解析中文错误字符串决定状态；所有 code 在机器契约中枚举。

## 7. 大小与容量上限（冻结）

| 项 | 上限 | 说明 |
| --- | --- | --- |
| 草稿/capture 正文 | 50,000 code points | 与 `server/plugins/writing.py` `CONTENT_MAX` 一致；旧日记接口 20,000 |
| `accepted_spans` | 100 条 | 与现有 `CaptureRequest` 一致 |
| 每请求操作数 | 1 | 批量扩展另行验证，不得默认放宽 |
| 快照页 | ≤200 实体且 ≤512 KiB | 单实体投影 >64 KiB 时投影置 null、只给 `detail_ref`，因此单实体不会撑爆页 |
| 投影内联 | 64 KiB | 超过即走详情引用 |
| 详情分块 | 256 KiB/页 | 返回 `mode`（`bytes`/`structure`）、`page_index`/`page_count`、`offset`、`length`、`page_hash`、`total_bytes`、`total_hash`；`bytes` 模式承载 canonical JSON 原始字节（见 §10） |
| 单实体详情总量 | 8 MiB | 超过返回 `entity_detail_too_large`，该实体在线读取，不阻断其它实体 |
| 快照 TTL | 30 分钟 | 每空间同时最多 2 个**仍可读取**的快照（`open` 与 `complete` 都占名额）；过期/被淘汰副本连同固定副本行物理删除，不只改 status |
| 变化日志保留 | 90 天或每空间 256 MiB | 先到者按完整事务组淘汰，不留下半个组；单组也遵守该上限（不存在“最新一组永久豁免”），允许把日志整组清空——`published_seq` 不下降、`cursor_floor` 推进到被删整组末尾、变化序号继续单调；旧游标 `cursor_expired`。 |
| 变化页 | ≤200 条且 ≤512 KiB | 只含完整事务组；重复变化允许，漏变化不允许。单组超预算返回 `change_group_too_large`（重建快照），页边界只在组边界切分；`ChangesPage.page_bytes` 使该字节预算可观测 |
| 投影 hash | — | 内联项 `sha256(canon(projection))`；out-of-line 项（逻辑投影超 64 KiB 而置 null）为**省略前完整逻辑投影**的 canonical hash，可由版本化详情重建后重算；变化记录的 `projection_hash` 同口径（删除时为 null） |
| 详情值 | 九类 `EntityDetail` | v1 九类详情统一用 `mode=bytes`（值都是单个 JSON 对象），`mode=structure` 保留未用；详情缺失/已失效返回 404/410，不得用 null/空值当成功。`DiaryDetail.body` 与 capture 同为 50,000 code points 上限（20,001/50,000 合法，50,001 拒绝），旧 20,000 路由上限不得截断已存正文。`PersonalItemDetail.content_hash` 是真实业务 hash（`sha256(payload)` 前 16 hex，旧数据可为 64 hex），`projection_hash`、`DetailChunk.total_hash` 始终是完整 64 hex，三者不得混用或重算成别的形状。`PersonalItemDetail` 的 `display_text`/`statement_type`/`source` 与真实导入语义一致地允许缺失或 null（缺本地来源的导入行仍可见但 `source_stale`/不可导出），用户可见的 `occurred_at`/`time_precision`/`uncertainty_reasons` 在详情顶层保留（`server/db.py` 把它们并入 `lineage_json`，四字段 lineage 不能丢）。`occurred_at` 是业务原文（共享 `BusinessEventTime`，可为 `2026-09-28`+`day`、存量月/半日表达、带时区时间或 null），不是技术时间戳：契约不替客户端补午夜/时区，客户端必须结合 `time_precision` 解释；`created_at`/`committed_at`/`completed_at`/`expires_at` 仍强制显式时区。`RevisionDetail.revision_spans`/`segments` 是固定 `revision_id` 的 span/segment 来源，不从 latest 草稿/修订反推；`segments[].content_hash` 是**该正文 code point 切片** `body[range_start:range_end]` 的完整 SHA256（`server/judgments/repository.py` `map_segment` 口径），不是整篇 `body_hash`（后者单独核对）；它与判断证据 `Evidence.content_hash` 是同一口径（`server/judgments/compiler.py` 从 JOIN 到的 `source_segments` 取该 hash，即映射区间的摘要，单片段覆盖全文时才等于全文 SHA256——既有大案例配方正是这种单片段情形）；`revision_spans[].text == body[range_start:range_end]`，片段区间不重叠，整篇正文由 `body_hash` 单独核对。`QuestionDetail.answers[].raw_response` 原样保留（真实选项原文与历史 JSON 字符串都合法）。 |

## 8. 文本坐标：`accepted_spans`（UTF-16）与 Evidence（code point）

两个单位不同，不得互转后混用：

- **`accepted_spans`**：浏览器/Kotlin `String` 下标，UTF-16 code unit 半开区间 `[start, end)`；`end - start == text.encode('utf-16-le').length / 2`。用于 `CaptureRequest.accepted_spans` 与 `save_draft`/`capture` payload。
- **Evidence**：服务器存储的 `revision_id` + `segment_id` + `start`/`end`，Unicode code point 半开区间；`content_hash` 是被映射的 **source segment** 的 `content_hash`（`server/judgments/compiler.py` 从 `revision_segments JOIN source_segments` 取，`map_segment` 按 `sha256(raw_text[start:end])` 计算该区间摘要；单片段覆盖全文时才等于全文 SHA256），`quote` 必须等于原文该区间切片。用于判断案例证据与高亮。
- 显示 Evidence 高亮时把 code point 区间转成 UTF-16；提交 `accepted_spans` 时不做二次转换（见计划 §6.4 的 `codePointRangeToUtf16`）。
- 示例 `A🙂中`：emoji 的 UTF-16 区间 `[1,3)`，code point 区间 `[1,2)`。组合字符、ZWJ 家庭 emoji、行尾、空引用、越界和不完整代理对样例见 `tests/fixtures/android/text-offsets.json`。
- 禁止 Unicode 规范化、自动替换换行或 trim 原文；视觉字符簇、code point、UTF-16 是三个概念，不能按 emoji 图像数量推断长度。
- 旧 evidence 的短哈希不隐式冒充完整 SHA256。

## 9. 与网页共存的迁移顺序、旧写围栏与备份升级

### 9.1 迁移顺序（拟记为 v6；执行时若已有新迁移则重新编号）

1. 一次迁移加入同步元信息、变更日志、操作回执、删除标记、快照登记表；业务更新与变更登记必须同事务（网页、旧 API、后台 AI、审核、撤回、purge、恢复都登记，不能只登记新接口）。
2. 在同一批次为 §9.2 的无版本写路径加围栏；围栏先于原生客户端上线。
3. 旧只读接口继续可用；网页写调用升级为携带版本后再放行原生同步。
4. 完整备份升级为 v6：新增同步表进入备份白名单；会话不导入；临时快照表按运行时排除并清理；未登记表继续拒绝生成备份，避免静默遗漏实体。
5. 恢复 v2–v5 时生成新的同步元信息；恢复 v6 也更换 epoch，使源设备队列不能误写恢复后的数据库。恢复旧备份可能带回备份后已删除的正文，epoch 只阻止盲重放，界面必须显示备份时间与这项影响。

### 9.2 旧写围栏（T12–T16 实施；本契约冻结语义）

| 无版本写路径 | 围栏 |
| --- | --- |
| `PUT /api/diaries/{id}` | 必须携带 `expected_version`；缺失或旧版客户端返回明确升级错误（`invalid_request`/升级提示），不得直接改正文并冻结修订 |
| `POST /api/diaries/{id}/submit` 省略版本 | 省略 `expected_version` 不再按当前正文冻结；要求携带版本或改用 `/capture` |
| `PUT /api/records/{id}`、`/api/records*` 状态写 | 旧标注入口加围栏或版本条件；多端并发不得互相覆盖 |
| `POST /api/diaries/{id}/extract` | 按来源版本与任务幂等键保护，不无版本写 `records` 与日记状态 |
| `POST /api/items/{id}/supersede`、`revoke`、`review` | 增加 `expected_item_version` |
| `POST /api/questions/{id}/answers`、`/api/candidates/*/review` | 增加实体版本条件；状态型并发写不得静默覆盖 |
| `POST /api/datasets/exports` | 绑定资格版本/`expected_version`；与判断训练包 `membership_hash` 语义分开 |
| `POST /api/diaries/{id}/purge`、`withdraw`、`DELETE /api/diaries/{id}` | 增加 `expected_version`；purge 保留 `confirm`，不可逆操作不得无版本 |
| `GET /api/diaries/today` 补建草稿 | 视为写入口：同步对账按幂等（正文相同返回现有草稿），不得产生版本跳变 |
| `tools/migrate_legacy_diaries.py --apply` | 运维写路径计入审计；演练必须覆盖，不作为在线同步入口 |

T13 已实现的部分（2026-10-17 状态）：`/extract` 以日记 `entity_version` 作为
**来源版本 CAS**（缺 400、陈旧/已撤回 409），耗时模型在写事务外，发布事务内
重查来源存在/未撤回/版本与正文未变；`GET /api/diaries/today` 的补建在同一事务内
重查草稿与来源日记，已删除/已清空的来源不得写草稿或复活 active 投影。

仍未实现的部分（T13 时点）：`/extract` 的**任务幂等键/同结果回执**没有在 T13 引入。
同一任务键、同一请求重试须复用已存结果/提交证明，同键异文须拒绝；来源版本
与任务键分别校验，来源版本本身不是任务键。CAS 只能阻止重复或迟到的写入，
不等价于任务键去重或同结果回执。该语义明确交接 T15 的操作回执/重试方案，
不得因新 operations 类型未列旧 extract 而遗漏；保留撤回/删除保护，不据此新增
未经冻结的客户端回执系统。T13 时点该能力未公告为完整任务键或同结果回执，
T15 的落地边界见下段。

T15 已实现的部分（2026-10-18，旧 extract 任务键）：键控 `idempotency_key`
（1–128）派生独立 `diary_extract` 任务（64 hex 键）；同键同版本重放已提交结果
或稳定拒绝，不重新 hash 当前正文；同键异版本拒绝且不覆盖原任务；活跃租约返回
202 `{job_id,status:'running'}` 且不重复调模型；过期租约可由同键请求或已注册
worker 恢复；发布事务内复核租约/来源/版本/正文，业务写入与成功结果同事务；
迟到删除/撤回/改版不写 records/日记状态/记账/journal；purge 把结果清成无正文
`source_deleted` 并终结；无键旧路径保持原同步形状。此项**不是** OperationsType，
不公告为 11 类之外的写能力，也不保证外部模型恰好一次调用（崩溃/过期租约可能
再次调用并计费，业务只提交一次）。真实执行结果由 Root 独立复测，静态说明不是
验收。

围栏上线前的原生客户端不得通过旧路径写入；契约冻结后由 T12–T16 按批实施，网页同步升级调用。

## 10. 快照、增量与回执竞态

1. 快照是固定时点数据集：同一事务内读取 H 并 `INSERT…SELECT` 物化投影；分页只读固定副本，不跨请求持锁。快照内每个墓碑的 `committed_seq` 必须 ≤ H：H 之后提交的删除/失效不得回填进 H 快照，只能经 H→H2 增量传播；客户端读到 `committed_seq > high_water` 的快照墓碑必须拒绝该页。该跨字段比较无法由 JSON Schema 表达，Android 与后端都要独立检查。
2. 每页先落地暂存区，页游标与数据同事务；`complete` 固定 H2 ≥ H 后，从 H 追赶到 H2，再原子切换远端镜像、核对 dirty 覆盖层、释放同步屏障。
3. 无法确认在途操作时保留回执覆盖层，直到 `committed_seq` 被新镜像包含；不能先清 dirty 再切旧镜像。
4. 所有回执/增量按 epoch、`entity_version`、lifecycle、本地 `edit_seq` 单调应用；旧回执不能覆盖更高版本、墓碑或更新的本地编辑。变化记录带事务组 `group_id`/`group_size`：同一事务的记录连续且始终整组下发，客户端整页原子应用；页边界只在组边界，淘汰也只按完整组。
5. 断线可重放；失效快照不能继续拼页；超大合法案例走详情分块，不通过“重新快照”无限循环。单个事务组超过变化页预算时返回 `change_group_too_large`，客户端重建快照，不能把组拆开或无限重试。
6. **游标与窗口**：`complete` 返回的 `catch_up_cursor`、快照页的 `cursor`/`next_cursor`、变化页的 `next_cursor` 都是服务端签发的不透明值（限长、可校验），绑定 `server_id + owner_id + epoch`（变化窗口游标另绑定固定上界）。客户端必须原样回传，不得拼 `c-<H>`、解析字段或找同 owner“最近一次 complete”代替；来自其他 owner/epoch/snapshot 的游标明确失败（`cursor_expired`/`epoch_changed`），不得静默换基。窗口有固定 upper：同一窗口的游标重复请求必须重放同一窗口（确定性），终页 `has_more=false` 仍给检查点，只有带该检查点的请求才固定新窗口（新 upper = 请求时已提交水位，不越过首次持久 H2 的追赶逻辑）。H=H2 的空追赶也返回非空游标，续接后得到空页与新的检查点。
7. **投影内联与哈希边界**：逻辑投影 ≤ `projection_inline_max_bytes`（64 KiB）时内联下发；超过时投影置 null、只给 `detail_ref`/`detail_bytes`，`projection_hash` 仍是**省略前完整逻辑投影**的 canonical hash（绝不是 `sha256(null)` 或详情 hash）；变化记录同样携带 `projection_hash` 以便校验被省略的投影。外层 `entity_type` 与非 null `projection.entity_type` 必须一致（快照项与变化记录都由机器契约的 9 条 `if/then` 绑定），客户端还需独立检查。active 项投影 null 必须有详情引用；不得把 null 当“未实现实体”的成功响应。

`tests/fixtures/android/sync-contract.json` 的 `snapshot_receipt_race` 给出完整样例：快照 H=1042、complete 返回 H2=1050、随后用 complete 返回的 `catch_up_cursor` 请求 changes 得到含在途操作实体的变化；客户端在 H2 镜像包含该 `committed_seq` 前不得清除覆盖层。`changes_group_boundaries` 给出跨页但不拆组的样例；`change_group_too_large` 给出超预算组要求重建快照的错误样例。`snapshot_with_tombstone` 给出 H 内墓碑的正例（`committed_seq=1040 ≤ H=1042`，日期槽位独立于增量中的 1050 删除）；`snapshot_tombstone_beyond_high_water` 给出越过 H 的负例（1050 > 1042，`expect=rejected`）：该响应仍通过标准 Schema，必须由水位不变量拒绝，同一删除在 `date_generation_recreate` 的 changes 中经 H→H2 传播。

超大详情不再用常量声明：`detail_over_512kib` 只携带确定性配方 `pensieve.synthetic-detail/4`（字段与生成规则见 fixture），分页传输的**就是案例本体**：`judgment_case` 详情 = 完整 `JudgmentCase` payload 的 canonical JSON，不再拼接相关修订正文。payload 必须通过 `server/judgments/schema.py` 的 `JudgmentCase`（含字段、选项、label 与 Evidence 范围），并与 `judgment-v1.openapi.json` 的 `JudgmentCase` schema 一致。配方用既有上限内的合法数据把案例本体实际推过页预算：`options` 数量 = 模型上限 255（`judgment-v1.md`：2–255），每个选项一条 `Evidence` 引用配方合成修订的正文切片；修订正文与证据规则只作合成配方中的范围/hash 校验来源，沿用修订各自的独立读取语义，不进入详情聚合。所有引用正文 ≤ `body_max_code_points`=50,000（与 `server/plugins/writing.py` 的 `CONTENT_MAX` 一致），`quote == body[start:end]`、`end - start == len(quote)`、`content_hash` = 正文全文 UTF-8 完整 SHA256、`segment_id` 与修订一致；payload 实际字节 > 512 KiB 且 ≤ `detail_total_max_bytes`=8 MiB。测试按配方重建全部分页、复算实际字节与 hash，并用既有模型与上述对应关系独立校验（含非法 payload 与重算分页 hash 的篡改拒绝）；`expected` 中的值必须能被重算得到：

- **bytes 模式规范字节**：完整详情值的 canonical UTF-8，即 `json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")`；客户端重建后必须与该字节序列**逐字节相同**，再反序列化并做模型/schema 校验。
- **bytes 模式分块**：把规范字节按 `page_index` 顺序切成连续、不重叠的切片，除末页外每片 `length` = `detail_chunk_max_bytes`（256 KiB），末页为余量；`offset` = Σ 前片 `length`；`data_b64` = 该片原始字节的标准 base64；`length` 是原始字节数（不是 base64 长度）；`items` 必须为 `null`。`page_hash = sha256(该片原始字节)`、`total_bytes = Σ length`、`total_hash = sha256(各片原始字节按序拼接)`。缺页、非连续 `page_index`、`offset`/`length`、`page_hash`/`total_bytes`/`total_hash` 任一不符都拒绝。
- 结构模式（`mode=structure`）：`items` 是页内结构数组，完整详情是各页 `items` 的按序逻辑拼接；`length = len(canon(items).utf8)`、`offset = Σ 前页 length`、`page_hash = sha256(canon(items))`、`total_bytes = Σ length`、`total_hash = sha256(各页 canonical 字节按序拼接)`；每页 ≤ 256 KiB 且不拆 item，最后一页为余量。
- **v1 模式固定（LAYA-20 独审 O1 澄清）**：v1 的 `judgment_case` 详情固定使用上文的 `mode=bytes`（规范字节、连续分块、逐页与总 hash）；相关修订正文只作证据的范围/hash 校验来源，沿用各自的独立读取语义，不重新进入详情聚合。`mode=structure` 保留给其它已明确定义的形状，客户端不得在 structure 模式下自行拼装 `judgment_case` 条目。
- 当前配方实际生成 7 页、`total_bytes=1762945`、`total_hash=49305ef14cdb00cd7a7b28bf652332e89caa558949abd0a7d20a97e2f243f36f`，页长度 `[262144, 262144, 262144, 262144, 262144, 262144, 190081]`；255 个选项各带一条 6,000 code point 引用（另有 10 条固定字段证据）。fixture 不提交大文件，Android 与后端消费同一配方。投影始终不超过 64 KiB。

## 11. 与判定契约的边界

- 判断案例/回答/审核沿用 `docs/contracts/judgment-v1.md` 与 `judgment-v1.openapi.json`：本人确认与 `usage.training` 独立授权，`approved`/模型输出/客户端字段不得推定；回答绑定 `case_version` 与 question/options 版本；`evidence` 用 code point。
- 原生同步只负责搬运已存在的业务语义，不新增第二套整理规则；`capture` 冻结的修订与后续编辑分开。
- `usage.training` 变化必须新建操作并进入 CAS，不能在离线端自行改写。

## 12. 消费与校验

```bash
.venv/bin/python -m pytest tests/test_android_sync_contract.py -q
```

- 测试按 `android-sync-v1.openapi.json` 的 JSON Schema 校验 `sync-contract.json` 的全部请求/响应样例（只读端点也带 `RequestSample` 请求侧），并检查 UTF-16 / code point fixture 自洽（含 emoji 与代理对）。校验器使用标准 `jsonschema`（Draft 2020-12 + `FormatChecker`，日期时间额外要求显式时区），不再维护自制 Schema 子集引擎；`jsonschema[format]` 是测试依赖，已声明在 `requirements.txt`。
- 业务不变量小测试独立于 Schema：快照墓碑水位、变化页 `page_bytes`、事务组不拆页、`operation_key_reused` 同一 `op_id`、离线新建 ID 映射与 generation、案例本体超页预算的 bytes 分块重建（逐字节等于 canonical JSON）与既有 `JudgmentCase` 模型/证据全文 hash 复算；以及本轮新增的 A/B 双握手窗口检查点与 upper 漂移负例（含 H=H2 空追赶页）、`next_cursor` 非空、外层/内层 `entity_type` 绑定、out-of-line 投影 hash 重算与同业务版本不同 outerV 状态串用负例、九类投影与外部 `(entity_type, value)` 详情分派、真实 `AnswerRequest.answer` 五动作与空白 `question_id`/`option_id`/`free_text` 拒绝、`DiaryDetail` 50,000 CP 与 `PersonalItemDetail` 真实 16 hex/content_hash/display_text、capture 真实模型负例、身份/墓碑错配纯不变量、`invalid_samples` 负例。第二轮补充：candidate 真实状态集合（机器枚举与 `ENTITY_LIFECYCLES['candidate']` 一致，伪 `active` 拒绝）、尚有效 candidate 自详情 / `invalidated` 不发布详情的正反向、合法长草稿 out-of-line 经共享 helper 返回无错再分别只换 hash(null)/详情 hash/错误 outerV 捕获状态而失败、导入存量（缺 source/display_text/statement_type、`source_stale`）与用户可见 occurred_at/time_precision/uncertainty_reasons、revision 固定 span/segment 来源、旧回答真实选项原文原样往返（历史 JSON 仍允许）、判断/个人两导出域用真实 `build_export` 同域对账（空分区也有文件与 hash）、完整文件清单/配方/下载 ID/成员 hash 负控、失效 answer 不得省略状态投影、解码后的本体 ID/版本与墓碑 type/ID/V/seq/epoch 与页上下文核对。第三轮补充：业务 `occurred_at` 的真实日期/月/半日/带时区/null 形状可表示（真实 `validate_candidate`/`validate_dataset_item` 正控），技术时间戳仍拒绝无时区；个人导出三个 format 的分派与“联动删 val/test”“made-up 格式”负控；真实 `build_export` 与 fixture 逐文件 bytes/hash/UTF-8 size 及 manifest 冻结字段对账；`ChangeRecord` 的 `seq == tombstone.committed_seq` 及其 1050→1049 负例；`RevisionDetail` 两片段切片 hash/range/`span.text` 正控与整篇 hash 冒充分片 hash 的负控。`judgment_case` 与 typed `answer` 的 `$ref` 用标准 `referencing.Registry` 离线预载两份文档并真正解析，未知 URI 明确失败，无网络回退。
- `frontend/openapi.json` 只能由仓库脚本生成：`npm run api:fetch`（运行中的 FastAPI `/openapi.json`）→ `npm run api:generate`；禁止手改。T04 用它清理 `/api/imports/{preview_id}/apply` 漂移，并确认其中没有未注册的 `/api/mobile-sync/*`。
- 契约变更需同时更新本文、机器契约、fixture 与验证测试；Android 侧以同一 fixture 做 JVM 协议测试，后端以同一 fixture 做 schema 测试。
- **版本纪律（本次 1.0.1）**：本轮只改尚 planned、从未注册的读侧部分，`info.version` 1.0.0→1.0.1，`contract_version` 保持 `pensieve-mobile-sync/1`，已实施面（capabilities、T13 写围栏、Operations/回执语义、FEATURES）语义无变。严格按 1.0.0 校验的消费者会拒绝新增必填字段（`catch_up_cursor`、变化记录 `projection_hash`）与收紧的 `next_cursor`，因此所有 fixture/消费者必须同批接收本契约修订；这不是对已发布客户端的兼容承诺，也不能推广成“任意冻结语义可暗改”的通例。未来已实施面语义变化仍按原版本升级规则处理。

## 13. 九类 wire 投影/详情映射与版本边界（T14 读侧补齐，2026-10-17）

本节是 T14 完整实现（固定 H 物化/complete H2/固定窗口增量/墓碑与 generation/删除传播/purge 与 D3 锁/磁盘/TTL 测量）**开工前的契约准备**，不代表 T14/T15/T16 或原 35 项已完成；路由仍是 `planned`。

### 13.1 版本字段映射（业务版本 vs 外层 `entity_version`）

外层 `entity_version` 是同步登记的单调版本（`sync_entity_registry`，每个 `entity_id` 从 1 递增），与业务版本独立：来源失效/撤回/eligibility 变化即使业务版本不变也推进外层版本；不得假定两者相等。内部 T13 registry/journal metadata（如 `status`、`logical_id`、`recipe`、`memory_eligible`）**不是 wire payload**，下发时必须按本表映射，不能原样透传，也不能在分页或 outer flush 时回读 latest 冒充历史；可变状态（diary/draft/personal_item/question/candidate/export）必须在**登记当时的业务事务内**捕获。

| 实体 | 业务版本 | wire 投影要点 | 详情值 schema | 真实业务来源 |
| --- | --- | --- | --- | --- |
| `diary` | 无独立业务版本列，`diary_version` 取同步登记版本 | `diary_date`、`diary_version`、`diary_generation`、`withdrawn` | `DiaryDetail`（含 `body`、`latest_revision_id`；正文只在详情） | `diaries` |
| `draft` | `draft_version`（`diary_drafts`） | `body`（内联时）、`draft_version`、`accepted_spans` | `DraftDetail`（`body`、UTF-16 `accepted_spans`、`device_id`；device_id 只在详情） | `diary_drafts` |
| `revision` | `revision_no`（行不可变，但外层版本独立） | `revision_no`、`body_hash`、`template_version`、`body_ref` | `RevisionDetail`（精确 `revision_id`、父 `diary_id`、`body`、`body_hash`、`template_date`、`submitted_at`、固定在该 revision 的 `revision_spans`（`text == body[start:end]`）与 `segments`（`content_hash == sha256(body[start:end])`）） | `diary_revisions`/`revision_spans`/`revision_segments`/`source_segments` |
| `judgment_case` | `case_version`（`judgment_case_versions`） | `case_version`、`source_state`、`record_ref` | `JudgmentCaseDetail`＝真正 `$ref` 冻结 `judgment-v1` 的完整 `JudgmentCase` 本体（离线 Registry） | `judgment_case_versions` + `judgment-v1` |
| `judgment_answer` | `answer_version`，不可变行固定 1 | `answer_version=1`、`case_id`、`expected_case_version`、question/options 版本、`state`、`answer_ref` | `JudgmentAnswerDetail`＝小实体/时间元数据 + 真正 `$ref` 冻结 `AnswerRequest/properties/answer` 的 `answer` 子值（五动作，含 `\S` 空白拒绝） | `judgment_answers.payload_json` + 作答绑定的案例版本 |
| `personal_item` | `item_version`（`dataset_items`；同 item_version 可被更新，行不是只读） | `item_version`、`source_state`、`payload_ref`、`export_eligible` | `PersonalItemDetail`（`logical_id`、可缺失/为 null 的 `display_text`/`statement_type`/`source`、`payload`、`evidence`、`lineage`（含 supersedes_id）、真实 `content_hash`、真实 `status`、用户可见 `occurred_at`/`time_precision`/`uncertainty_reasons`） | `dataset_items`（直接导入存量仍可见但 `source_stale`） |
| `question` | `question_version`（`questions_v2`） | `question_version`、`state`、`prompt_ref` | `QuestionDetail`（`type`、`task`、真实 `status`、`prompt`、`options`、`metadata.phase`、同版本旧 `answers_v2`/`raw_response`（真实选项原文或历史 JSON 字符串均原样保留）） | `questions_v2`/`answers_v2` |
| `candidate` | 无业务版本列，`candidate_version` 即同步登记版本 | `candidate_version`、`state`、`item_ref` | `CandidateDetail`（`revision_id`、`kind`、`statement_type`、`payload`、`evidence`（block/quote/span）、`display_text`、`source`、`quality`、记录 metadata） | `candidates`（状态集合来自 `server/sync/schema.py` `ENTITY_LIFECYCLES['candidate']`） |
| `export_file` | 无业务 CAS，用同步登记版本 | `export_id`、`kind`、`status`、`content_hash`、`byte_size` | `ExportFileDetail`（冻结 manifest、members/分区、`download_ref`、`files`、可为 null 的整包 hash/size；判断包与个人数据分域） | `dataset_exports`（判断包 `judgment-export/*` 四分区文件；个人 `export-v2:*` train/val/test 或 decision-v2 单文件） |

### 13.2 边界规则

- **版本独立性**：`revision_no` 是业务版本，外层 `entity_version` 是同步登记版本，二者不要求相等；新建 `revision_id`（例如同一日记的 `revision_no=2`）首次登记可以是 outer=1。`personal_item` 同 `item_version` 的更新是**可变行**，每次更新在自己的业务事务里冻结当时的 outer 版本与状态，不能把 latest 状态塞给旧 outerV。
- **外层/内层身份**：外层 `entity_type` 与非 null `projection.entity_type` 必须一致（机器契约 9 条 `if/then`）。记录 ID/版本、`detail_ref`、`DetailChunk` 身份与墓碑 ID/版本无法由 JSON Schema 比较，必须由共享纯不变量检查：`payload_ref`/`body_ref`/`record_ref`/`prompt_ref` 必须绑定外层 `detail_ref`，active answer 的 `answer_ref` 同理；两个各自合法但身份不同的 payload/envelope 不是成功读取。**解码后的本体也要核对**：`judgment_answer` 的 `answer_id`/`answer_version`/`case_id` 与 `answer` 的 case/question/options 绑定、`revision` 的 `revision_id`/`revision_no`/`body_hash`（`revision_no` 不等于 outer `entity_version`，不强行相等）、`judgment_case` 的 `case_id`/`case_version`、`diary` 的日期/版本/generation、`draft` 的 `draft_version`、`personal_item` 的 `item_version`、`question`/`candidate` 的业务版本、`export_file` 的 `export_id`/`kind`/`status`；本契约对没有实体 ID 字段的类明确该业务身份来源，不伪造额外标签。墓碑除 ID/版本/水位、`entity_type`、页 `epoch` 外，`ChangeRecord` 的外层 `seq` 必须**等于**墓碑 `committed_seq`（“少一”的墓碑仍是 Schema 合法值，只能由共享纯不变量拒绝）；快照项没有外层 seq，不硬添字段，仍只校验 `committed_seq <= high_water`。解码后的 `RevisionDetail` 还要逐片段核对范围/切片 hash/`span.text` 绑定同一固定正文，不能以单一全文片段或整篇 hash 掩盖口径。
- **正文可达**：active `diary` 的正文、active `draft` 的 `device_id`、candidate 的 evidence/quality 只在详情里，快照页必须带固定版本 `detail_ref`/`detail_bytes`，变化记录必须带固定版本 `detail_ref`。candidate 使用真实业务状态集合（`proposed/needs_clarification/ready_for_review/accepted/rejected` 为尚有效，`invalidated` 单列），尚有效状态必须有自身详情，`accepted` 的 `item_ref` 只是确认后的条目引用，不得顶替自身详情；`invalidated` candidate 不发布详情。
- **回答边界**：`JudgmentAnswerDetail` 只带 `entity_type/answer_id/answer_version/created_at/case_id/answer`，`answer` 子值真正 `$ref` 冻结 `AnswerRequest/properties/answer`（字段缺失就是缺失，不是 nullable 第二套模型，空白 `question_id`/`option_id`/`free_text` 由真实 `\S` 规则拒绝）。active 回答的内层 `answer_ref` 必须等于外层 `detail_ref`；`invalidated` 回答作废，`answer_ref=null` 且外层 `detail_ref=null`，不得经外层引用继续发布旧私密回答。**失效 answer 必须保留安全无正文状态投影**（`state=invalidated` 的 `JudgmentAnswerProjection`）：快照项与 upsert/invalidate 变化记录都不得用 `projection=null` 省略该投影（否则状态 guard 被跳过、旧 ref 可被继续携带），而无需先读取旧私密回答才能判定失效。
- **投影 hash**：投影 ≤ `projection_inline_max_bytes`（64 KiB）才内联；超过时投影置 null、只给 `detail_ref`/`detail_bytes`，`projection_hash` 是**省略前完整逻辑投影**的 canonical hash（不是 `hash(null)`、不是详情 hash），可由同版本详情 + 登记时冻结的可变状态重建后重算。变化记录 upsert/invalidate 必须是 64 hex 非空 hash，delete 为 null。逐类重建输入见 13.1：可变态（diary `withdrawn`、question `status`、candidate `state/item_ref`、personal `source_state/export_eligible`、export `kind/status/content_hash/byte_size`）来自冻结登记状态，不能从旧 case 本体猜测；不可变正文/hash 来自同版本详情。相同业务版本不同 outerV 的冻结状态不得串用；hash(null)、详情 hash、以及用错 outerV 状态重建都必须被独立 helper 拒绝。**out-of-line 正控必须经过同一个 helper 返回无错**，再分别只换上述错误值而失败；省略条件按真实 canonical 字节预算判定（能内联的投影不得省略），case 本体不加 wrapper。
- **固定 H2 双握手**：complete 只在本快照第一次完成时固定 H2 并签发绑定 server/owner/epoch/H/H2 的不透明 `catch_up_cursor`。同 H 不同 H2 的两份快照各自有完整 complete→changes 链，每页（含终页与重试）upper 固定为各自 H2，seq 落在 `(H, H2]`；同一窗口重试逐字节重放，不得偷换下一轮；`has_more=false` 仍返回非空检查点，只有该检查点能开下一窗口；H=H2 的空追赶页同样绑定该快照的 cursor/H2/H（空页只漂 upper 的 Schema 合法反例必须被纯 helper 拒绝），并能用该检查点开后来新窗口。纯 helper 拒绝交换 A/B 初始游标、终页/重试 upper 漂移和越窗 seq；不要求客户端解析 opaque token。
- **导出域不混用**：`judgment_package`（`judgment-export/*`）与 `personal_data`（`export-v2:*`）各有自己的分区与配方：判断包 `build` 总是写 `train/dev/calibration/test` 四个文件（空分区也是 0 字节文件并有 hash，manifest 分区/`membership_hash`/`adapter_version` 同域），个人导出只承认真实三个 format：`personal-jsonl` 与 `fact-qa-jsonl` **总是**写 `train/val/test` 三个文件（空分区同样有 0 字节文件、`splits`/`split_item_refs`/`file_hashes` 三个键齐全），`decision-v2` 才是单 `train` + `decision_v2.jsonl`；链接删掉 val/test 的四个位置、或把 detail/manifest 一起改成 `made-up`+`export-v2:made-up`（Schema 合法但真实 `build_export` 拒绝）都必须被共享纯不变量拒绝；真实 `build_export` 与同一合成输入的 fixture 还要逐文件 bytes/hash/UTF-8 size 及 manifest 冻结字段对账（只排除真实动态时钟 `created_at` 与 uuid 导出 ID，不拿“只比较文件名”冒充对账）；`manifest.recipe_version`/`manifest.format` 必须等于详情自身的 `recipe_version`/`format`，`manifest.file_hashes` 的键与 `files` 名完全一致且逐文件 hash 相等，下载入口分别为 `/api/dataset-exports/{id}/download`（判断包）与 `/api/datasets/exports/{id}`（个人），不能用成员 hash 充当整包 hash，也不凭空登记 `server_backup`。
- **固定顺序**：`SnapshotPage` 终页 `next_cursor=null` 保持不变；`ChangesPage.next_cursor` 非空。`judgment_case` 详情固定 `mode=bytes`，值就是完整 `JudgmentCase` payload 的 canonical JSON（1,762,945 B / 7 页配方不变），由离线 `referencing.Registry` 真正解析 `judgment-v1` 文档，不使用注解或七字段宽松壳代替校验。九类详情在 v1 都走 `mode=bytes`。
- 删除只有无正文墓碑；详情缺失/已删除/已失效返回 404/410，不得用 null 或空对象冒充“成功”。没有可证明 span 来源的旧草稿只能 `accepted_spans=[]`，不得从 latest revision 反推区间、quote 或 hash。

### 13.3 本轮 fixture 覆盖（只书写，未执行）

`tests/fixtures/android/sync-contract.json` 新增/更新：`catch_up_cursor_window`（A/B 同 H 不同 H2 各自完整 complete→changes 链、窗口分页固定 upper、终页检查点、同窗口重试、H=H2 空检查点再开新窗口且空页绑定 C 的 cursor/H2/H）、`nine_class_snapshot_page`（九类投影合法样例，含严格 answer 分支、candidate `invalidated`、`frozen_state`、diary/draft 固定版本 detail_ref 与逐项 `detail_bytes`）、`judgment_answer_details`（五动作 typed 详情，bytes 模式，元数据 + 真正 `$ref` 的 `answer` 子值）、`entity_detail_values`（7 类外部 `(detail_type, value)` 对；revision 带**两段**固定 span/segment 来源（首段不覆盖全文，`content_hash` 是切片 hash），revision 正文 50k 边界、personal 真实 16/64 hex content_hash、question 旧回答用真实选项原文 + 历史 JSON 字符串）、`entity_detail_variants`（缺本地来源的导入 personal_item；真实提取 RAW 形状的 date-only+`day` personal_item；personal-jsonl/fact-qa-jsonl 的 train/val/test 三文件与 decision-v2 单文件，含 `file_contents` 供与真实 `build_export` 逐字节对账）、`detail_reachability`（diary/draft/candidate 的固定版本详情与 detail_bytes 对账）、`identity_invariants`（schema 合法但身份/墓碑错配的负例，含只漂 `tombstone.committed_seq` 1050→1049 且仍 `<= H` 的 seq 负例）、`version_and_projection_invariants`（revision outer 独立、同 item_version 不同 outerV 状态与投影 hash）、`long_draft_out_of_line`（带冻结登记版本以验证固定版本捕获）、`invalid_samples`（36 个必须被标准 Schema 拒绝的负例，含伪 candidate `active`、空白 question/option ID、失效 answer 省略投影、快照 answer 省略投影、candidate 失效/尚有效详情的正反向）。这些只证明契约与 fixture 自洽，不证明服务端已实现；实现后的业务测试仍属 T14 必需。


- **T14 B2 Root修订（schema15 / backupv8）**：current固定版本预期详情字节由窄runtime表与投影同事务维护，缺失/错配不能当0。complete对内联/外置投影关联详情都逐份读实际正文并在锁外验证bytes/hash，最后CAS保持状态围栏。restore继续只支持空数据库，竞争恢复被拒绝不得覆盖活跃读模型；合法新目录恢复清runtime并原子重建派生事实。公共接口无新增存储选项。动态验收结果集中在CURRENT及所链接的Spec，历史失败证据保留。
