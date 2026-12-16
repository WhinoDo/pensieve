# pensieve-judgment/1：M0 契约

2026-09-28。T03 核心案例/回答/审核及提交、处理、insights、预览、导出请求响应组件已实现；原生 capture、insights 和案例读取 API 已在本地开发版接入；预览、版本绑定的本人回答、审核与固定快照导出现已接入并随 judgment-confirm-20260928-r1 部署。

权威结构：`server/judgments/schema.py` 和 `api_schema.py`；机器契约：`judgment-v1.openapi.json`（只有 components，没有 paths）；前端类型：`frontend/src/types/judgment-schema.d.ts`。Python 与 TypeScript 使用同一份 `tests/fixtures/judgment/native-choice.json`，通过生成的 `judgment-fixture.ts` 做编译校验。额外字段拒绝，版本必须为正整数，时间必须含时区。

## 字段与语义

| 字段 | 约束 |
|---|---|
| schema_version | 固定 `pensieve-judgment/1`；不经过旧 decision-v2 校验器 |
| case_id / case_version | 同一逻辑案例的新版本递增；审核及回答必须绑定看到的版本 |
| owner_id | 仅服务端身份生成，不能接受客户端指定；任何查询都必须按 owner 过滤 |
| episode_id / lineage_group_id | 分别表示事件与同源分区组；不能由模型自由合并 |
| occurred_at / information_cutoff | 未知为 null，记录时间不能自动填入；截止时间未知时首版不引入历史记忆 |
| time_precision | unknown/minute/hour/half_day/day/month；仅说明证据精度，不推断精确时间 |
| context | time_of_day、available_minutes、energy、goal 可为 null；constraints 无已知项时为空数组 |
| options | 2–255 个（训练器上限）；稳定 ID 与文案分离，时长可 null；model_proposal 必须本人确认后才可批准 |
| observed_option_id / outcome | 实际行为和事后结果；均不得进入行动预测的情境输入 |
| question.task | predict_observed_action 与 predict_endorsed_action 分别监督；问题文字必须进入模型输入，不能只存在元数据 |
| label | 未回答为 null；只能来自本人。label_mode 区分 reported_behavior、retrospective_endorsement、prospective_choice |
| field_evidence | 键为字段路径（例如 context.energy、options.walk）；值为不可变修订的证据列表 |
| evidence | revision_id、segment_id、完整 SHA256、原文范围、quote、origin；范围采用 Unicode code point 半开区间 |
| usage | assistance/training 分别授权；approved 不代表默认训练许可 |
| memory_context | 当前固定 none；加入背景特征需显式升级编译配方并验证时点 |
| blocking_reasons | 稳定机器码数组；approved 不代表训练器及来源资格检查已通过 |

案例结构验证不是来源真实性验证。T05/T11 必须核对实际修订、片段 hash、quote 与原文范围；T16 必须验证 answer_id 属于本人且内容/版本一致。不能仅凭客户端提交 approved、confirmed 或 source=user 创建标签。回答来源证据使用 AnswerEvidence：source_type=answer、answer_id、answer_version、question_id、question_version、quote、content_hash；T16 必须实际核对回答文本与版本。历史记忆契约随 T13 完善，当前案例 fixture 使用原文选项。

前端 UTF-16 范围须在请求边界转换，不能直接存入本契约。原始文本不得做 Unicode 规范化。旧 evidence 的短哈希不隐式冒充本契约的完整 SHA256。

## 请求边界（核心模型已实现）

回答请求包装为 `{ "answer": ... }`。共同字段为 expected_case_version、question_id、question_version、options_version：

- select：只增加 option_id；不能传显示文案当 ID。
- skip / uncertain / need_more_information：不允许 option_id，不生成 gold。
- clarify：只增加 free_text，后续局部复核，不自动批准。

审核请求：expected_version、action（approve/reject/revoke）、usage。本人确认案例必须生成新版本，不能修改历史标签；CAS 失败返回 case_version_conflict。

错误对象统一为 code、message、retryable；源变化和版本冲突须刷新，provider_timeout/provider_unavailable 可重试整理，upstream_contract_unverified 阻止导出但不阻止保存。所有 code 在机器契约中枚举；不得向 UI 透出模型原始响应、凭据或堆栈。

## 后续 HTTP 接入约定

以下列出已接入与后续接口；实际已支持端点以 frontend/openapi.json 为准：

| 接口 | 要求 |
|---|---|
| POST /api/diaries/{id}/capture | 已接入 CaptureRequest/CaptureResponse，版本检查与持久幂等；原 /submit 保持旧语义 |
| GET /api/diaries/{id}/insights?revision_id=… | 已接入；返回处理状态、案例相关 events、case_refs、unknowns、source_version；summary/question 暂为空 |
| GET /api/judgment-cases/{id} | 已接入，返回当前且来源有效的 JudgmentCase；不等同训练输入 preview |
| GET /api/judgment-cases/{id}/preview | case_version、target_format 必传；返回 human_view、model_input、target、provenance、blocking_reasons；实际输入由最终 adapter 生成 |
| POST /api/questions/{id}/answers | 原有 raw_response 调用不改变语义；新 typed answer 需显式版本入口，T16 接入时冻结路径/完整 OpenAPI |
| POST /api/judgment-cases/{id}/review | 使用 ReviewRequest；owner 来源于会话 |
| POST /api/dataset-exports/preview | 冻结 filters、target_format、partition_protocol；返回 membership_hash、计数、排除原因与预览 |
| POST /api/dataset-exports | 绑定 membership_hash 与 eligibility version；变化返回 export_preview_stale |

不能把本组件目录合并成“已支持端点”的生产 OpenAPI。对应任务真正注册路由时再更新 frontend/openapi.json 与 src/api/schema.d.ts。

## 再生成与版本规则

```bash
.venv/bin/python tools/build_judgment_contract.py
frontend/node_modules/.bin/openapi-typescript docs/contracts/judgment-v1.openapi.json -o frontend/src/types/judgment-schema.d.ts
npm run check --prefix frontend
```

改变标签含义、未知编码、来源单位或模型输入都必须升级相应 schema/recipe/adapter 版本；不能静默重释已经确认的 case/label。M1 第一批已同批交付来源/处理基础表与备份 v3；尚未创建持久案例。后续案例、依赖和分区表也必须同步加入备份。


## M1 补齐的响应组件

- ProcessingResponse：run_id、revision_id、recipe_version、input_hash、state、结构化 error；CaptureResponse 和 InsightsResponse 均校验对应修订一致。
- InsightsResponse：source_version、summary、events（来源证据）、case_refs、question（可空）、question_case（必须成对绑定）、unknowns。
- CasePreviewResponse：case、target_format、model_input、blocking_reasons；缺真实输入必须明确阻断原因，不能填占位模型输入。
- ModelInput：适配器实际序列化的 state 和题目/候选/option_id/target 映射；包含 adapter_version/trainer_revision，分布长度与归一化必须正确。
- ExportPreviewRequest/Response：过滤、协议、membership_hash、eligibility_version、四分区 case/question/lineage_group 计数、排除与样例。
- ExportRequest/Response：冻结 membership_hash 与期望资格版本；返回 export_id、状态、可空 manifest_ref 和错误。

新增共享响应 fixture 为 tests/fixtures/judgment/api-responses.json，由生成器输出 judgment-api-fixtures.ts；Python 验证和 TypeScript 编译消费同一内容。例子明确阻断尚未接入的生产 adapter，不意味着 T02 真实读取验证失败。

CaptureRequest 的 accepted_spans 是浏览器 UTF-16 半开区间；存储 Evidence 是 Python Unicode code point 半开区间，二者不可混用。包含 emoji 的边界已测试。原有 SubmitBody 没有被替换；新协议使用独立 /capture 入口。提交回执按 owner/diary/idempotency_key 保存于现有 jobs，完全相同的请求重放原回执，参数变化返回 409。当前状态用 insights 对账，原文清除时一并清理回执。

## 已接入的确认与导出（2026-09-28）

原生回答使用独立 POST `/api/judgment-cases/{case_id}/answers`，不改变旧问题 API。select 保存本人标签并进入 needs_review；approve 表示明确核对选项与认可选择，用途独立保存。skip/uncertain/need_more_information 不生成标签；clarify 保存原始补充但不会自动确认。

GET `/api/judgment-cases` 分页；preview、review 与 `/api/dataset-exports/preview`、POST `/api/dataset-exports` 均已注册。ZIP 下载路径为 `/api/dataset-exports/{id}/download`。training_input_too_long 表示保守长度上界超限，需要缩短输入再整理。生产 API 以 frontend/openapi.json 为准。迁移／备份 v5 与正式标签同批发布，备份恢复校验独立答案和快照资格。

## 固定版本批量读取（T21-B，2026-10-21）

新增认证接口 `POST /api/processing/{run_id}/cases/batch`。请求模型为 `JudgmentBatchRequest`：必填 `revision_id`、`recipe_version`、`input_hash`、完整有序 `case_refs`、`offset` 和可空的 `read_instance`。服务端固定 owner 为 `pensieve`。禁止额外字段和重复 case_id；版本为严格正整数；offset 为严格非负整数且为 20 的倍数。非空清单要求 offset 小于清单长度；空清单仅允许 offset=0。首个 offset=0 请求必须携带 read_instance=null，后续页须携带首响应身份；没有客户端 limit。

`JudgmentBatchResponse` 返回 processing、manifest_hash、read_instance、offset、total_count、next_offset、complete、cases。每页严格按清单切片顺序返回最多 20 个完整案例；末页 complete=true、next_offset=null，否则 next_offset=offset+cases.length。空清单服务响应为空且 complete=true；网页没有案例时应省略请求。

manifest_hash 是 `[run_id,revision_id,recipe_version,input_hash,[[case_id,case_version],…]]` 使用 `json.dumps(ensure_ascii=False,separators=(',',':'),allow_nan=False)` 得到的 UTF-8 SHA256。它仅核对请求清单，不是认证、同步水位或服务端完整 run 清单证明。read_instance 在每次 app 装配时随机生成并绑定具体 Database 对象；新 app 或对象替换使旧批次失效。它不依赖持久 epoch，不读取或创建 sync_metadata；不保证检测绕过应用管理的同对象底层文件替换。

每页的 run→revision→diary 归属与当前案例检查在一个真实 SQLite 读取事务内完成。末页先按每组最多 20 个 ID 复核**完整清单**的最新版本与来源状态，再在同一快照读取末页正文。前页案例已更新或失效时，末页整体失败。读取不回退历史版本，不调用模型、排队或写同步日志；仍有效的旧修订案例和非 preview_ready 的 run 不增加额外读取权限门，processing 如实返回。原始 payload 字符串的 SHA256、JudgmentCase 结构和索引 ID/version/owner 均需匹配。

稳定业务错误实际包装为 `{"detail":{"code":…, "message":…, "retryable":false}}`：not_found/404、source_changed/409、case_version_conflict/409、read_identity_changed/409、stored_result_invalid/500。内层是独立 `JudgmentBatchError`，外层为 `JudgmentBatchErrorEnvelope`，不扩大既有模型或审核 ErrorCode。401 沿用会话校验；请求结构错误保留 FastAPI 标准 422 detail 数组，客户端统一映射 invalid_request。错误不含正文、其他 owner 身份、SQL 或原始异常。版本/实例冲突后的重新获取 insights 属于重新对账，不是重试同一个业务请求。

complete 仅证明本次完整请求清单在末页快照上有效；后续写入仍可能改变结果。20 限制每页案例数，不限制总案例数或字节；合法单案例超过 512KiB、21/41 项历史结果均须完整返回。完整 refs 每页重复传输与摘要的累计成本为 `O(N×ceil(N/20))`；末页元数据与客户端缓存随 N 增长，不承诺硬字节、总内存或恒定延迟上限。
