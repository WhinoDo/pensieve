"""T04：校验 Android 同步契约与跨端 fixture。

- 用标准 ``jsonschema``（Draft 2020-12 + ``FormatChecker``）校验
  ``docs/contracts/android-sync-v1.openapi.json`` 的 JSON Schema 与
  ``tests/fixtures/android/sync-contract.json`` 的全部请求/响应样例。
  日期时间必须带显式时区；非法日历值（如 2026-99-99T99:99:99+99:99）与
  naive 时间由标准校验器拒绝，不再使用自制 Schema 子集引擎。
- 校验 ``tests/fixtures/android/text-offsets.json``：accepted_spans 是 UTF-16
  code unit 半开区间，Evidence 是 Unicode code point 半开区间，含 emoji 与代理对。
- 校验事务组分页不拆组、离线新建 ID 映射、日期 generation、永久墓碑、
  快照墓碑水位不变量（`committed_seq <= high_water`，含越过 H 的负例）、
  已提交操作在目标删除后的重试证明，以及超大案例本体的 bytes 分块重建、
  每页预算、末页与缺页/篡改拒绝。
- 超大详情配方是**案例本体超页预算**：`pensieve.synthetic-detail/4` 生成的完整
  `JudgmentCase` payload（255 个选项 = 既有模型上限，每选项一条证据）自身
  canonical UTF-8 超过 512 KiB；详情按 `mode=bytes` 分块传输该 canonical JSON，
  重建字节必须与 canonical JSON 逐字节相同。
- 重建 payload 必须通过 `server/judgments/schema.py` 的 `JudgmentCase` 与
  `judgment-v1` 契约 schema；测试独立复算每条证据的修订引用、code point 区间、
  quote 与全文完整 SHA256（修订正文只作合成配方中的校验来源，不进入详情聚合）。
- 变化页带 `page_bytes`（≤512 KiB 预算可观测）且 `next_cursor` 永远非空（终页也返回
  检查点）；`from_cursor` 原样回显请求游标；快照完成返回绑定 H/H2 的不透明
  `catch_up_cursor`，不得由客户端拼 `c-<H>`，同一窗口游标重试不得偷偷开新窗口。
- 九类 wire 投影（含 `judgment_answer` 严格分支与 candidate 真实 `invalidated`）
  都有合法样例，且外层 `entity_type` 与非 null `projection.entity_type` 必须匹配；
  active 项投影置 null 时必须给出 detail_ref/detail_bytes，`projection_hash` 仍是
  省略前完整逻辑投影的 canonical hash（不是 hash(null)、不是详情 hash）。
- 九类 `EntityDetail` 详情值可校验：`judgment_answer` 只带实体/时间元数据和直接复用冻结 `AnswerRequest.answer` 的 `answer` 子值（五动作）；`judgment_case` 详情用离线 `referencing.Registry` 真正 `$ref` 到 judgment-v1 的完整 payload 本体；详情按外部 `(entity_type, value)` 对分派；`DiaryDetail` 接受 20,001/50,000/拒绝 50,001 的 capture 正文；`PersonalItemDetail` 的 16 hex `content_hash`/`display_text`/evidence 用真实业务函数核对；超 64 KiB 内联预算的合法长草稿可由详情重建并重算投影 hash/UTF-16 span/device_id。
- 版本与投影：revision 的 outer 版本不等同于 `revision_no`（新 revision no2 首次 outer=1）；同 `item_version` 不同 outerV 的冻结状态不可串用；逐类从同版本详情 + 冻结状态重建投影，独立 helper 拒绝 hash(null)、详情 hash 与状态串用。
- 固定 H2 双握手：A/B 同 H 不同 H2 各有完整 complete→changes 链，终页/retry upper 固定、seq 在窗口内、空 H=H2 检查点可开新窗口；纯 helper 拒绝交换初始游标与 upper 漂移。
- 机器契约的 `invalid_samples` 给出标准 Schema 必须拒绝的负例（缺/空
  `catch_up_cursor`、`ChangesPage.next_cursor=null`、内外 entity_type 错配、
  active 项投影 null 且无详情、diary/draft 无固定版本详情、judgment_answer 缺字段或
  invalidated 仍带 ref、typed 详情动作越界/空白 free_text/额外字段、answer_version≠1、
  candidate 状态用内部字面量、personal 32 hex hash、案例宽松壳/带 entity_type 等）；
  身份/墓碑/窗口/状态串用等跨字段负例本身通过 Schema，由共享纯 helper 拒绝。
- 校验生产 OpenAPI 与契约 `x-pensieve-status` 一致（已实施路径必须在、拟实施路径不在），并保留旧漂移路径检查。

- 第二轮独审修正（2026-10-17）：candidate 使用真实业务状态集合（`server/sync/schema.py`
  `ENTITY_LIFECYCLES['candidate']`，无伪造 `active`），尚有效状态必须有自身固定版本详情、
  `accepted` 的 `item_ref` 不得冒充详情；typed answer 改为真正 `$ref` 冻结
  `AnswerRequest/properties/answer`（保留 `\\S` 空白拒绝）；合法长草稿 out-of-line
  正控走共享重建 helper（省略条件按真实 canonical 预算），再分别只换 hash(null)/详情
  hash/另一个 outerV 的捕获状态而失败；H=H2 空追赶页也绑定 C 的 cursor/H2/H 并带只漂
  upper 的 Schema 合法反例；导入存量与用户可见字段（缺 source/display_text/
  statement_type、`source_stale`、occurred_at/time_precision/uncertainty_reasons）可表示；
  revision 的 span/segment 来源固定在同一个 revision_id；旧回答用真实选项原文原样往返
  （历史 JSON 仍允许，但不强制所有旧回答 JSON）；个人/判断两个导出域分别用真实分区/
  配方/下载入口对账；失效 answer 必须带安全无正文状态投影（不能 projection=null 绕过
  状态 guard），解码后的本体业务 ID/版本与墓碑 type/ID/V/seq/epoch 都要与外壳上下文一致。

- 第三轮独审修正（2026-10-17）：业务发生时间 `occurred_at` 是**业务原文**（真实
  `validate_candidate`/`validate_dataset_item` 原样保存 `2026-09-28`+`time_precision=day`，
  也允许存量月/半日表达与带时区时间），同步契约不再用 `format=date-time` 单方面收紧，
  也绝不替客户端补午夜/时区；只有 created_at/committed_at 等技术时间戳保留严格时区规则。
  个人导出按真实三个 format（personal-jsonl/fact-qa-jsonl/decision-v2）分派：前两者总是
  train/val/test 三文件（空分区也有文件），decision-v2 才是单 train/单文件；共享
  `export_domain_violations` 拒绝“联动删 val/test”与“detail/manifest 同改 made-up”这类
  Schema 合法但真实 `build_export` 会拒绝的输入。真实 `build_export` 与同一合成输入生成的
  fixture 逐文件 bytes/hash/UTF-8 size 及 manifest 冻结字段对账，只把真实动态时钟/导出 ID
  明确排除。`ChangeRecord` 的外层 seq 必须等于墓碑 `committed_seq`（快照项没有 seq，不硬添）。
  `RevisionDetail.segments[].content_hash` 是**同一固定正文 code point 切片**的完整 SHA256
  （`server/judgments/repository.py map_segment` 口径），不是整篇 body hash；`body_hash` 另验，
  `revision_spans[].text` 也绑定同一切片。
边界口径对照 ``tests/test_judgment_schema.py``：额外字段拒绝、版本为正整数、
时间必须带时区、未知枚举拒绝；本文件不访问真实数据库或日记。
"""

import base64
import hashlib
import json
import re
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, FormatChecker
from pydantic import ValidationError
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

from server.judgments.adapters import ADAPTER as JUDGMENT_ADAPTER
from server.judgments.api_schema import CaptureRequest
from server.judgments.exports import PARTITIONS as JUDGMENT_PARTITIONS
from server.judgments.exports import RECIPE as JUDGMENT_RECIPE
from server.judgments.schema import AnswerEvidence, AnswerRequest, Evidence, JudgmentCase
from server.datasets.export import (
    EXPORT_FORMAT_DECISION_V2,
    EXPORT_FORMAT_PERSONAL,
    EXPORT_FORMAT_QA,
    build_export,
)
from server.personal import (
    REVIEW_STATUSES,
    TIME_PRECISIONS,
    _default_display,
    content_hash as personal_content_hash,
    validate_candidate,
    validate_dataset_item,
    validate_payload,
)
from server.sync.schema import ENTITY_LIFECYCLES
from tools.android.sync_fixture_bodies import (
    generate_case_bytes,
    generate_case_payload,
    generate_option_text,
    generate_revision_bodies,
    revision_body,
)

ROOT = Path(__file__).resolve().parents[1]
OPENAPI = json.loads((ROOT / 'docs/contracts/android-sync-v1.openapi.json').read_text(encoding='utf-8'))
JUDGMENT_OPENAPI = json.loads((ROOT / 'docs/contracts/judgment-v1.openapi.json').read_text(encoding='utf-8'))
SCHEMAS = OPENAPI['components']['schemas']
FIXTURES = json.loads((ROOT / 'tests/fixtures/android/sync-contract.json').read_text(encoding='utf-8'))
TEXT_OFFSETS = json.loads((ROOT / 'tests/fixtures/android/text-offsets.json').read_text(encoding='utf-8'))
PRODUCTION_OPENAPI = json.loads((ROOT / 'frontend/openapi.json').read_text(encoding='utf-8'))

# 两份文档离线预载到固定 base URI：judgment-v1 的 $ref 真正参与校验，未知 URI 明确失败，
# 没有任何 retrieval 回调（禁止网络回退）。
BASE_URI = 'https://pensieve.local/contracts/android-sync-v1.openapi.json'
JUDGMENT_BASE_URI = 'https://pensieve.local/contracts/judgment-v1.openapi.json'
REGISTRY = Registry().with_resources([
    (BASE_URI, Resource.from_contents(OPENAPI, default_specification=DRAFT202012)),
    (JUDGMENT_BASE_URI, Resource.from_contents(JUDGMENT_OPENAPI, default_specification=DRAFT202012)),
])

TIMEZONE = re.compile(r'(Z|[+-]\d{2}:\d{2})$')
DATETIME_KEYS = {'completed_at', 'committed_at', 'created_at', 'expires_at'}
DETAIL_SCHEMAS = {
    'diary': 'DiaryDetail',
    'draft': 'DraftDetail',
    'revision': 'RevisionDetail',
    'judgment_answer': 'JudgmentAnswerDetail',
    'personal_item': 'PersonalItemDetail',
    'question': 'QuestionDetail',
    'candidate': 'CandidateDetail',
    'export_file': 'ExportFileDetail',
}
REAL_QUESTION_TYPES = {
    'extraction_verify', 'missing_info', 'preference_confirm', 'conflict_clarify', 'decision_review',
}
REAL_QUESTION_STATUSES = {'open', 'answered', 'resolved', 'deferred', 'dismissed', 'stale'}
QUESTION_TASK_BY_PHASE = {
    'observed_action': 'predict_observed_action',
    'endorsed_preference': 'predict_endorsed_action',
}
# candidate 的真实业务状态来自 server/sync/schema.py 的冻结集合（deleted 是 tombstone 生命周期，
# 不是 candidate 自身状态），外层 active/upsert 不是 candidate 业务状态。
CANDIDATE_STATES = sorted(ENTITY_LIFECYCLES['candidate'] - {'deleted'})
CANDIDATE_LIVE_STATES = sorted(ENTITY_LIFECYCLES['candidate'] - {'deleted', 'invalidated'})
PERSONAL_PARTITIONS = {'train', 'val', 'test'}
# 真实 server/datasets/export.py 只实现这三个个人导出格式；decision-v2 是单 train 例外。
PERSONAL_EXPORT_FORMATS = {
    EXPORT_FORMAT_PERSONAL, EXPORT_FORMAT_QA, EXPORT_FORMAT_DECISION_V2,
}


# 真实提取 RAW（tests/test_refactor_regressions.py 的同一形状）：occurred_at 是日期原文 +
# time_precision=day，真实 validate_candidate/validate_dataset_item 原样保存它。
REAL_EXTRACT_RAW = {
    'kind': 'preference',
    'payload': {'topic': '工作环境', 'preferred': '安静'},
    'statement_type': 'explicit_statement',
    'evidence': [{'block': '内容', 'quote': '我平时喜欢安静的工作环境。'}],
    'occurred_at': '2026-09-28',
    'time_precision': 'day',
}


def canon(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def sha256(value):
    if isinstance(value, bytes):
        payload = value
    elif isinstance(value, str):
        payload = value.encode('utf-8')
    else:
        payload = canon(value).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()


def validator_for(schema_name):
    return Draft202012Validator(
        {'$ref': f'{BASE_URI}#/components/schemas/{schema_name}'},
        registry=REGISTRY,
        format_checker=FormatChecker(),
    )


def schema_errors(value, schema_name):
    return list(validator_for(schema_name).iter_errors(value))


def assert_valid(value, schema_name, path='$'):
    errors = schema_errors(value, schema_name)
    assert not errors, f'{path} 校验失败：\n' + '\n'.join(error.message for error in errors)


def assert_invalid(value, schema_name, path='$'):
    errors = schema_errors(value, schema_name)
    assert errors, f'{path}: 期望校验失败但通过了'


def iter_checks():
    for name, case in FIXTURES['cases'].items():
        if 'request_schema' in case and 'request' in case:
            yield name, 'request', case['request_schema'], case['request']
        if 'response_schema' in case and 'response' in case:
            yield name, 'response', case['response_schema'], case['response']
        for step in case.get('steps', []):
            if 'request_schema' in step:
                yield f'{name}.{step["name"]}', 'request', step['request_schema'], step['request']
            if 'response_schema' in step:
                yield f'{name}.{step["name"]}', 'response', step['response_schema'], step['response']


def iter_ops_and_receipts():
    for name, case in FIXTURES['cases'].items():
        for suffix, step in [('', case)] + [(f'.{item["name"]}', item) for item in case.get('steps', [])]:
            request = step.get('request')
            response = step.get('response') or {}
            operations = request.get('operations', []) if request else []
            ops = {op['op_id']: op for op in operations}
            results = list(response.get('results', []))
            if response.get('op_id'):
                results.append(response)
            for result in results:
                if result.get('receipt'):
                    yield f'{name}{suffix}', ops.get(result['op_id']), result['receipt']


def iter_change_pages():
    for name, case in FIXTURES['cases'].items():
        if 'changes' in case.get('response', {}):
            yield name, case['response']
        for step in case.get('steps', []):
            if 'changes' in step.get('response', {}):
                yield f'{name}.{step["name"]}', step['response']


def iter_change_page_steps():
    """变化页样例连同其请求侧（用于 from_cursor 回显与窗口重试断言）。"""
    for name, case in FIXTURES['cases'].items():
        if 'changes' in case.get('response', {}) and 'request' in case:
            yield name, case['request'], case['response']
        for step in case.get('steps', []):
            if 'changes' in step.get('response', {}) and 'request' in step:
                yield f'{name}.{step["name"]}', step['request'], step['response']


def iter_snapshot_pages():
    for name, case in FIXTURES['cases'].items():
        if 'items' in case.get('response', {}) and case['response'].get('items') and \
                'entity_type' in case['response']['items'][0]:
            yield name, case['response']
        for step in case.get('steps', []):
            response = step.get('response', {})
            if response.get('items') and 'entity_type' in response['items'][0]:
                yield f'{name}.{step["name"]}', response


def snapshot_watermark_violations(page):
    """跨字段不变量（计划 §7.4(1)(2)）：快照在固定水位 H 的时点物化，
    快照内墓碑的 ``committed_seq`` 不得越过 ``high_water``；H 之后的删除/失效
    只能经 H→H2 增量传播。JSON Schema 无法比较 items 与页级字段，
    消费同一 fixture 的 Android/后端必须独立执行该检查。

    返回越界墓碑的 entity_id 列表；空列表表示合法快照页。
    """
    return [
        item['entity_id'] for item in page['items']
        if item.get('tombstone') is not None
        and item['tombstone']['committed_seq'] > page['high_water']
    ]


def changes_window_violations(page, *, expected_from, expected_upper, lower_exclusive):
    """固定窗口纯不变量（Schema 无法比较这些跨字段值）。

    - ``from_cursor`` 必须原样回显本次请求游标（交换 A/B 初始游标会被发现）；
    - 页上界必须固定为本次完成签发的 H2（终页/重试漂移会被发现）；
    - 页内每条 seq 必须在 ``(lower_exclusive, expected_upper]`` 内。
    不要求客户端解析 opaque token：expected 值来自服务端链，而不是游标内容。
    """
    violations = []
    if page['from_cursor'] != expected_from:
        violations.append(f"from_cursor {page['from_cursor']!r} != {expected_from!r}")
    if page['high_water'] != expected_upper:
        violations.append(f"window upper {page['high_water']} != {expected_upper}")
    for change in page['changes']:
        if not lower_exclusive < change['seq'] <= expected_upper:
            violations.append(
                f"seq {change['seq']} outside ({lower_exclusive}, {expected_upper}]")
    return violations


# 每类实体的“真实业务身份”来源（不能把外层 entity_version 与业务版本混同）。
# JSON Schema 无法比较这些跨字段值，所以由共享纯不变量按类核对：
#   diary: diary_date/diary_version/diary_generation/withdrawn（diaries 无独立业务 ID 列）
#   draft: draft_version（草稿行 ID 就是日记 ID，业务身份是版本）
#   revision: revision_id + revision_no + body_hash（revision_no ≠ outer entity_version）
#   judgment_case: case_id + case_version（payload 本体没有 entity_type）
#   judgment_answer: answer_id + answer_version + case/question/options 绑定
#   personal_item: item_version（外层 entity_id 是 dataset_items 行 ID，logical_id 不是实体 ID）
#   question/candidate/export_file: 各自业务版本或 export_id + kind/status
DETAIL_IDENTITY_BINDINGS = {
    'revision': 'body_ref',
    'judgment_case': 'record_ref',
    'personal_item': 'payload_ref',
    'question': 'prompt_ref',
}


def revision_slice_violations(detail):
    """`RevisionDetail` 的 span/segment 必须绑定同一固定正文的 code point 切片。

    真实读路径：`server/db.py` 把 `revision_spans.text` 与区间一起插入（同区间原文），
    `server/judgments/repository.py` 的 `map_segment` 计算
    ``sha256(revision.raw_text[start:end])``（片段自身的完整 SHA256，不是整篇正文 hash），
    并保证同一 revision 的片段区间不重叠、同一 `segment_id` 不会映射到两个范围。整篇正文用 `body_hash` 单独核对。
    单片段覆盖全文的样例本身合法，但不能用来证明口径：首片段必须被真正切片校验。
    """
    violations = []
    body = detail.get('body') or ''
    if detail.get('body_hash') != sha256(body):
        violations.append('body_hash != sha256(whole body)')

    def slice_ok(entry, label):
        start, end = entry.get('range_start'), entry.get('range_end')
        if not (isinstance(start, int) and isinstance(end, int)
                and 0 <= start < end <= len(body)):
            violations.append(f'{label} range outside the fixed body')
            return None
        return body[start:end]

    for index, span in enumerate(detail.get('revision_spans') or []):
        selected = slice_ok(span, f'revision_spans[{index}]')
        if selected is not None and span.get('text') != selected:
            violations.append(
                f'revision_spans[{index}].text != body[range_start:range_end]')
    ranges = []
    seen_segment_ids = set()
    for index, segment in enumerate(detail.get('segments') or []):
        segment_id = segment.get('segment_id')
        if segment_id in seen_segment_ids:
            violations.append(
                f'segments[{index}].segment_id duplicates another range in the same revision')
        seen_segment_ids.add(segment_id)
        selected = slice_ok(segment, f'segments[{index}]')
        if selected is None:
            continue
        if segment.get('content_hash') != sha256(selected):
            violations.append(
                f'segments[{index}].content_hash != sha256(body[range_start:range_end])')
        ranges.append((segment['range_start'], segment['range_end'], index))
    ranges.sort()
    for previous, current in zip(ranges, ranges[1:]):
        if previous[1] > current[0]:
            violations.append(
                f'segments[{previous[2]}] and segments[{current[2]}] overlap '
                '(map_segment forbids overlapping ranges)')
    return violations


def detail_identity_mismatches(item, projection, detail):
    """解码详情本体的身份 vs 外层记录/外壳与冻结投影（逐类真实来源）。"""
    violations = []
    entity_type = item['entity_type']
    if entity_type == 'diary':
        for key in ('diary_date', 'diary_version', 'diary_generation', 'withdrawn'):
            if detail.get(key) != projection.get(key):
                violations.append(f'detail.{key} != projection.{key}')
    elif entity_type == 'draft':
        if detail.get('draft_version') != projection.get('draft_version'):
            violations.append('detail.draft_version != projection.draft_version')
    elif entity_type == 'revision':
        if detail.get('revision_id') != item['entity_id']:
            violations.append('detail.revision_id != record entity_id')
        if detail.get('revision_no') != projection.get('revision_no'):
            violations.append('detail.revision_no != projection.revision_no')
        if detail.get('body_hash') != projection.get('body_hash'):
            violations.append('detail.body_hash != projection.body_hash')
        violations.extend(revision_slice_violations(detail))
    elif entity_type == 'judgment_case':
        if detail.get('case_id') != item['entity_id']:
            violations.append('detail.case_id != record entity_id')
        if detail.get('case_version') != projection.get('case_version'):
            violations.append('detail.case_version != projection.case_version')
    elif entity_type == 'judgment_answer':
        answer = detail.get('answer') or {}
        if detail.get('answer_id') != item['entity_id']:
            violations.append('detail.answer_id != record entity_id')
        if detail.get('answer_version') != projection.get('answer_version'):
            violations.append('detail.answer_version != projection.answer_version')
        if detail.get('case_id') != projection.get('case_id'):
            violations.append('detail.case_id != projection.case_id')
        for key in ('expected_case_version', 'question_id', 'question_version', 'options_version'):
            if answer.get(key) != projection.get(key):
                violations.append(f'detail.answer.{key} != projection.{key}')
    elif entity_type == 'personal_item':
        if detail.get('item_version') != projection.get('item_version'):
            violations.append('detail.item_version != projection.item_version')
    elif entity_type == 'question':
        if detail.get('question_version') != projection.get('question_version'):
            violations.append('detail.question_version != projection.question_version')
    elif entity_type == 'candidate':
        if detail.get('candidate_version') != projection.get('candidate_version'):
            violations.append('detail.candidate_version != projection.candidate_version')
    elif entity_type == 'export_file':
        if detail.get('export_id') != item['entity_id']:
            violations.append('detail.export_id != record entity_id')
        if detail.get('kind') != projection.get('kind'):
            violations.append('detail.kind != projection.kind')
        if detail.get('status') != projection.get('status'):
            violations.append('detail.status != projection.status')
    return violations


def detail_identity_violations(item, chunk=None, page_high_water=None, detail=None, page_epoch=None):
    """外层记录/详情/墓碑身份与正文可达性纯不变量（Schema 无法比较这些跨字段值）。

    ``detail`` 是解码后的本体值：只比对已有的业务 ID/版本与外壳，不混同 outerV
    与 revision_no，也不为没有实体 ID 字段的类伪造额外标签。

    墓碑的 `committed_seq` 必须是该删除/失效记录自身的 `seq`（`ChangeRecord`
    有外层 seq；`SnapshotItem` 没有，不硬添字段，只校验 `<= page_high_water`）：
    Schema 无法比较两个整数，只能由这个共享纯不变量拒绝“少一”的墓碑。
    """
    violations = []
    projection = item.get('projection')
    if projection is not None and projection.get('entity_type') != item['entity_type']:
        violations.append('projection.entity_type != outer entity_type')
    tombstone = item.get('tombstone')
    if tombstone is not None:
        if tombstone.get('entity_type') != item['entity_type']:
            violations.append('tombstone.entity_type != record entity_type')
        if tombstone.get('entity_id') != item['entity_id']:
            violations.append('tombstone.entity_id != record entity_id')
        if tombstone.get('entity_version') != item['entity_version']:
            violations.append('tombstone.entity_version != record entity_version')
        seq = item.get('seq')
        if seq is not None and tombstone.get('committed_seq') != seq:
            violations.append('tombstone.committed_seq != record seq')
        if page_high_water is not None and tombstone.get('committed_seq', 0) > page_high_water:
            violations.append('tombstone.committed_seq > page high_water')
        if page_epoch is not None and tombstone.get('epoch') != page_epoch:
            violations.append('tombstone.epoch != page epoch')
    if chunk is not None:
        for key in ('entity_type', 'entity_id', 'entity_version', 'detail_ref'):
            if chunk.get(key) != item.get(key):
                violations.append(f'chunk.{key} != item.{key}')
    if item['entity_type'] == 'judgment_answer' and projection is not None:
        if projection.get('state') == 'active':
            if item.get('detail_ref') is None:
                violations.append('active answer needs outer detail_ref')
            elif projection.get('answer_ref') != item.get('detail_ref'):
                violations.append('active answer inner answer_ref != outer detail_ref')
        elif projection.get('state') == 'invalidated':
            if item.get('detail_ref') is not None:
                violations.append('invalidated answer must not publish outer detail_ref')
            if projection.get('answer_ref') is not None:
                violations.append('invalidated answer must not carry inner answer_ref')
    binding_key = DETAIL_IDENTITY_BINDINGS.get(item['entity_type'])
    if binding_key and projection is not None and item.get('detail_ref') is not None \
            and projection.get(binding_key) != item['detail_ref']:
        violations.append(f'projection.{binding_key} != outer detail_ref')
    if item.get('lifecycle') in {'active', 'upsert'}:
        if item['entity_type'] in {'diary', 'draft'} and item.get('detail_ref') is None:
            violations.append('active diary/draft body is only reachable through detail_ref')
        if item['entity_type'] == 'candidate' and projection is not None:
            if projection.get('state') in CANDIDATE_LIVE_STATES:
                if item.get('detail_ref') is None:
                    violations.append('live candidate must use its own fixed-version detail')
                elif projection.get('item_ref') is not None \
                        and item.get('detail_ref') == projection.get('item_ref'):
                    violations.append('live candidate detail_ref must not be the confirmed item_ref')
            elif projection.get('state') == 'invalidated' and item.get('detail_ref') is not None:
                violations.append('invalidated candidate must not publish detail_ref')
    if detail is not None and projection is not None:
        violations.extend(detail_identity_mismatches(item, projection, detail))
    return violations


def detail_chunk_for(value, *, entity_type, entity_id, entity_version, detail_ref):
    """把详情值编成真实 bytes 分页的第一页（身份外壳由调用方给定）。"""
    chunk_limit = SCHEMAS['CapabilitiesLimits']['properties']['detail_chunk_max_bytes']['const']
    pages = bytes_pages_from_raw(
        {'detail_ref': detail_ref, 'entity_type': entity_type,
         'entity_id': entity_id, 'entity_version': entity_version},
        canon(value).encode('utf-8'), chunk_limit)
    return pages[0]


def accepted_span_valid(text, span):
    raw = text.encode('utf-16-le', 'surrogatepass')
    units = len(raw) // 2
    if not (0 <= span['start'] < span['end'] <= units):
        return False
    try:
        selected = raw[span['start'] * 2:span['end'] * 2].decode('utf-16-le', 'surrogatepass')
    except UnicodeDecodeError:
        return False
    if any(0xD800 <= ord(ch) <= 0xDFFF for ch in selected):
        return False
    return selected == span['text']


def evidence_valid(text, start, end, quote):
    if not (0 <= start < end <= len(text)):
        return False
    return text[start:end] == quote


# 1.7 MB 案例本体的确定性生成函数移到工具侧纯模块，benchmark 的真实七页
# 业务 seed 复用同一规则（不导入 pytest/整个测试文件，避免第二套配方）。
# 生成逻辑与字节保持不变，跨端契约/分页负控仍在这里消费同一函数。
def bytes_pages_from_raw(recipe, raw, chunk_limit):
    """把规范字节切成 bytes 模式分页（连续、不重叠；除末页外定长）。"""
    chunks = [raw[index:index + chunk_limit] for index in range(0, len(raw), chunk_limit)]
    total_bytes = len(raw)
    total_hash = hashlib.sha256(raw).hexdigest()
    offset = 0
    pages = []
    for index, chunk in enumerate(chunks):
        pages.append({
            'detail_ref': recipe['detail_ref'],
            'entity_type': recipe['entity_type'],
            'entity_id': recipe['entity_id'],
            'entity_version': recipe['entity_version'],
            'total_bytes': total_bytes,
            'total_hash': total_hash,
            'mode': 'bytes',
            'page_index': index,
            'page_count': len(chunks),
            'offset': offset,
            'length': len(chunk),
            'data_b64': base64.b64encode(chunk).decode('ascii'),
            'items': None,
            'page_hash': hashlib.sha256(chunk).hexdigest(),
        })
        offset += len(chunk)
    return pages


def bytes_pages_from_recipe(recipe, chunk_limit):
    return bytes_pages_from_raw(recipe, generate_case_bytes(recipe), chunk_limit)


def rebuild_bytes_detail(pages, chunk_limit):
    """bytes 模式客户端参考重建：缺页、预算/offset/hash/总 hash 不符都拒绝。

    ``data_b64`` 解码后是规范字节的连续切片；重建结果必须与 canonical JSON
    逐字节相同（调用方再反序列化并做业务校验）。
    """
    pages = sorted(pages, key=lambda page: page['page_index'])
    if not pages:
        raise ValueError('空分页')
    page_count = pages[0]['page_count']
    if [page['page_index'] for page in pages] != list(range(page_count)):
        raise ValueError('分页不连续或缺页')
    raw = b''
    offset = 0
    for page in pages:
        if page['mode'] != 'bytes' or page['items'] is not None:
            raise ValueError('bytes 模式必须是 data_b64 + items=null')
        chunk = base64.b64decode(page['data_b64'], validate=True)
        if len(chunk) > chunk_limit:
            raise ValueError('单页超过 256 KiB 预算')
        if len(chunk) != page['length'] or offset != page['offset']:
            raise ValueError('页长度或 offset 不符')
        if hashlib.sha256(chunk).hexdigest() != page['page_hash']:
            raise ValueError('page_hash 不符')
        raw += chunk
        offset += len(chunk)
    if len(raw) != pages[0]['total_bytes']:
        raise ValueError('total_bytes 不符')
    if hashlib.sha256(raw).hexdigest() != pages[0]['total_hash']:
        raise ValueError('total_hash 不符')
    return raw


def validate_case_payload(payload, recipe):
    """用既有业务模型验证重建 payload，并独立复算每条证据引用的修订正文。

    - 完整 payload 必须通过 ``server.judgments.schema.JudgmentCase``（含字段、
      选项、label 与 Evidence 范围校验）；
    - 每条 Evidence 的 ``revision_id`` 必须命中配方合成修订；
    - 正文 ≤ ``body_max_code_points``；``start``/``end`` 是正文 code point 半开
      区间且 ``quote == body[start:end]``、``end - start == len(quote)``；
    - ``content_hash`` 必须是正文全文 UTF-8 的完整 SHA256；
    - ``segment_id`` 必须与修订一致。
    """
    case = JudgmentCase.model_validate(payload)
    bodies = generate_revision_bodies(recipe)
    revisions = {
        recipe['revision_id_format'] % index: index
        for index in range(recipe['revision_count'])
    }
    referenced = 0
    for field, refs in case.field_evidence.items():
        for ref in refs:
            if isinstance(ref, AnswerEvidence):
                continue  # 本配方只用原文 Evidence
            index = revisions.get(ref.revision_id)
            if index is None:
                raise ValueError(f'{field}: 证据引用配方中不存在的修订 {ref.revision_id}')
            body = bodies[index]
            if len(body) > recipe['body_max_code_points']:
                raise ValueError(f'{ref.revision_id}: 正文超过 capture 冻结上限')
            if ref.segment_id != recipe['segment_id_format'] % index:
                raise ValueError(f'{field}: segment_id 与修订不一致')
            if not 0 <= ref.start < ref.end <= len(body):
                raise ValueError(f'{field}: 证据范围越界')
            if ref.end - ref.start != len(ref.quote):
                raise ValueError(f'{field}: quote 长度与 code point 区间不符')
            if body[ref.start:ref.end] != ref.quote:
                raise ValueError(f'{field}: quote 与正文切片不符')
            if hashlib.sha256(body.encode('utf-8')).hexdigest() != ref.content_hash:
                raise ValueError(f'{field}: content_hash 不是正文全文 SHA256')
            referenced += 1
    return case, referenced


def test_fixture_metadata_and_canonical_hashes():
    assert FIXTURES['schema'] == 'pensieve.android-sync-fixtures/1'
    assert FIXTURES['contract_version'] == 'pensieve-mobile-sync/1'
    assert FIXTURES['server']['epoch'] == FIXTURES['cases']['capabilities']['response']['epoch']
    checked = 0
    for where, op, receipt in iter_ops_and_receipts():
        if op is None:
            continue
        assert receipt['request_hash'] == sha256(op), f'{where}: request_hash 必须由请求重算'
        checked += 1
    assert checked >= 9, f'应覆盖全部带请求的操作回执，实际 {checked}'
    first = FIXTURES['cases']['same_key_retry']['steps'][0]
    assert sha256(first['request']['operations'][0]) == first['response']['results'][0]['receipt']['request_hash']
    assert FIXTURES['cases']['operation_key_reused']['original_request_hash'] == \
        first['response']['results'][0]['receipt']['request_hash']


def test_all_fixture_requests_and_responses_match_schema():
    for label, kind, schema_name, value in iter_checks():
        assert schema_name in SCHEMAS, f'{label}: 未知 schema {schema_name}'
        assert_valid(value, schema_name, path=label)


def test_operation_payload_is_bound_to_type():
    base = FIXTURES['cases']['same_key_retry']['steps'][0]['request']['operations'][0]
    assert_valid({'contract_version': 'pensieve-mobile-sync/1', 'epoch': 'ep', 'operations': [base]}, 'OperationsRequest')
    purge_payload = {'scope': 'diary', 'confirm': True}
    # ① 复现旧缺陷：save_draft + purge payload 不得再被接受
    bound = json.loads(json.dumps(base))
    bound['payload'] = purge_payload
    assert_invalid(bound, 'Operation')
    purge_op = json.loads(json.dumps(base))
    purge_op.update(type='diary_purge', payload=purge_payload)
    assert_valid(purge_op, 'Operation')
    swapped = json.loads(json.dumps(purge_op))
    swapped['payload'] = base['payload']
    assert_invalid(swapped, 'Operation')
    capture = json.loads(json.dumps(base))
    capture.update(type='capture', payload={'body': 'x', 'capture_mode': 'freeform', 'accepted_spans': []})
    assert_valid(capture, 'Operation')
    # item_supersede 只接受真实 kind payload 对象 + nullable display_text，不能
    # 再用旧 planned 的 statement 字符串；payload 也不能与 revoke 互换。
    supersede = FIXTURES['cases']['item_supersede']['steps'][0]['request']['operations'][0]
    assert_valid(supersede, 'Operation')
    assert_invalid({**supersede, 'payload': {'statement': '更喜欢安静'}}, 'Operation')
    supersede_missing_display = {**supersede, 'payload': {
        key: value for key, value in supersede['payload'].items() if key != 'display_text'
    }}
    assert_invalid(supersede_missing_display, 'Operation')
    revoke = json.loads(json.dumps(base))
    revoke.update(type='item_revoke', payload={'reason': None})
    assert_valid(revoke, 'Operation')
    assert_invalid({**revoke, 'payload': supersede['payload']}, 'Operation')
    swapped_capture = json.loads(json.dumps(capture))
    swapped_capture['payload'] = base['payload']
    assert_invalid(swapped_capture, 'Operation')
    revoke = json.loads(json.dumps(base))
    revoke.update(type='item_revoke', payload={'reason': None})
    assert_valid(revoke, 'Operation')
    swapped_revoke = json.loads(json.dumps(revoke))
    swapped_revoke['payload'] = base['payload']
    assert_invalid(swapped_revoke, 'Operation')


def test_operation_creation_requires_client_entity_id_and_generation():
    create = FIXTURES['cases']['offline_create_mapping']['steps'][0]['request']['operations'][0]
    assert_valid(create, 'Operation')
    missing_generation = json.loads(json.dumps(create))
    del missing_generation['diary_generation']
    assert_invalid(missing_generation, 'Operation')
    missing_client_id = json.loads(json.dumps(create))
    missing_client_id['client_entity_id'] = None
    assert_invalid(missing_client_id, 'Operation')
    missing_diary_date = json.loads(json.dumps(create))
    missing_diary_date['diary_date'] = None
    assert_invalid(missing_diary_date, 'Operation')
    server_id_on_create = json.loads(json.dumps(create))
    server_id_on_create['entity_id'] = 'd-2026-10-17'
    assert_invalid(server_id_on_create, 'Operation')
    client_id_on_update = json.loads(json.dumps(FIXTURES['cases']['same_key_retry']['steps'][0]
                                                 ['request']['operations'][0]))
    client_id_on_update['client_entity_id'] = 'cli-x'
    assert_invalid(client_id_on_update, 'Operation')
    assert FIXTURES['cases']['offline_create_mapping']['steps'][0]['response']['results'][0]['receipt']['applied'] is True


def test_same_key_retry_replays_identical_receipt():
    first, replay = FIXTURES['cases']['same_key_retry']['steps']
    assert first['request'] == replay['request']
    first_result = first['response']['results'][0]
    replay_result = replay['response']['results'][0]
    assert first_result['state'] == replay_result['state'] == 'applied'
    assert first_result['receipt'] == replay_result['receipt']
    assert first_result['error'] is None and replay_result['error'] is None


def test_operation_key_reused_requires_manual_reconciliation():
    case = FIXTURES['cases']['operation_key_reused']
    result = case['response']['results'][0]
    original_op = FIXTURES['cases']['same_key_retry']['steps'][0]['request']['operations'][0]
    reused_op = case['request']['operations'][0]
    assert result['state'] == 'rejected'
    assert result['receipt'] is None
    assert result['error']['code'] == 'operation_key_reused'
    assert result['error']['retryable'] is False
    # 服务端按 op_id 判重：只有复用已提交的同一 op_id 才可能返回 operation_key_reused
    assert reused_op['op_id'] == original_op['op_id']
    assert result['op_id'] == reused_op['op_id']
    assert reused_op['payload'] != original_op['payload']
    assert case['original_request_hash'] == sha256(original_op)
    assert case['reused_request_hash'] == sha256(reused_op)
    assert case['original_request_hash'] != case['reused_request_hash']


def test_version_conflict_reports_server_version_without_receipt():
    case = FIXTURES['cases']['version_conflict']
    operation = case['request']['operations'][0]
    result = case['response']['results'][0]
    assert result['state'] == 'conflict'
    assert result['receipt'] is None
    assert result['error']['code'] == 'version_conflict'
    assert result['error']['current_version'] > operation['expected_version']
    assert case['conflict_versions'] == {'base': 7, 'local': 7, 'remote': result['error']['current_version']}


def test_delete_tombstone_carries_proof_but_no_body():
    case = FIXTURES['cases']['delete_tombstone']
    result = case['response']['results'][0]
    assert result['state'] == 'deleted'
    assert result['error']['code'] == 'entity_deleted'
    assert result['receipt']['deleted'] is True
    assert result['receipt']['applied'] is False, '未执行的操作只能是墓碑证明'
    assert result['receipt']['revision_id'] is None and result['receipt']['run_id'] is None
    assert 'body' not in json.dumps(result, ensure_ascii=False)


def test_source_invalidated_blocks_offline_confirmation():
    case = FIXTURES['cases']['source_invalidated']
    result = case['response']['results'][0]
    assert result['state'] == 'invalidated'
    assert result['receipt'] is None
    assert result['error']['code'] == 'source_invalidated'
    assert result['error']['current_state'] == 'invalidated'


def test_epoch_change_is_request_level_error():
    case = FIXTURES['cases']['epoch_changed']
    assert case['http_status'] == 409
    assert case['response_schema'] == 'MobileSyncError'
    assert case['response']['code'] == 'epoch_changed'
    assert case['response']['retryable'] is False
    assert case['response']['current_state'] == FIXTURES['server']['epoch']


def test_snapshot_last_page_is_terminal():
    page = FIXTURES['cases']['snapshot_last_page']['response']
    assert page['complete'] is True
    assert page['next_cursor'] is None
    assert page['page_bytes'] <= SCHEMAS['CapabilitiesLimits']['properties']['snapshot_page_max_bytes']['const']
    assert len(page['items']) <= SCHEMAS['CapabilitiesLimits']['properties']['snapshot_page_max_items']['const']
    for item in page['items']:
        assert item['lifecycle'] == 'active'
        assert item['tombstone'] is None
        assert item['detail_ref'] is None or item['detail_bytes'] > 0


def test_snapshot_page_bytes_and_projection_hashes_are_recomputable():
    for where, page in iter_snapshot_pages():
        assert page['page_bytes'] == len(canon(page['items']).encode('utf-8')), where
        for item in page['items']:
            if item['projection'] is not None:
                assert item['projection_hash'] == sha256(item['projection']), f'{where}: projection_hash 必须可复算'


def test_snapshot_carries_permanent_tombstone_without_body():
    case = FIXTURES['cases']['snapshot_with_tombstone']
    item = case['response']['items'][0]
    assert item['lifecycle'] == 'deleted'
    assert item['projection'] is None and item['projection_hash'] is None
    assert item['tombstone']['generation'] == 1
    assert item['tombstone']['diary_date'] == '2026-10-14'
    assert item['tombstone']['entity_id'] == item['entity_id']
    assert item['tombstone']['entity_version'] == item['entity_version']
    assert item['tombstone']['committed_seq'] == 1040
    assert item['tombstone']['committed_seq'] <= case['response']['high_water'], \
        '正例墓碑必须在快照固定水位 H 之内'
    assert 'body' not in json.dumps(item, ensure_ascii=False)
    assert_valid(case['response'], 'SnapshotPage')


def test_all_snapshot_tombstones_stay_within_high_water():
    """对所有快照页独立检查墓碑水位，而不只校验被点名的样例。"""
    checked_pages = 0
    checked_tombstones = 0
    for where, page in iter_snapshot_pages():
        case = FIXTURES['cases'][where.split('.')[0]]
        if case.get('expect') == 'rejected':
            continue  # 负例由 test_snapshot_tombstone_beyond_high_water_is_rejected 断言
        violations = snapshot_watermark_violations(page)
        assert not violations, \
            f'{where}: 快照墓碑 committed_seq 越过 high_water（H 后删除不得进入 H 快照）: {violations}'
        checked_pages += 1
        checked_tombstones += sum(1 for item in page['items'] if item.get('tombstone') is not None)
    assert checked_pages >= 3, '应覆盖全部正例快照页'
    assert checked_tombstones >= 1, '正例必须实际覆盖至少一个快照墓碑'


def test_snapshot_tombstone_beyond_high_water_is_rejected():
    case = FIXTURES['cases']['snapshot_tombstone_beyond_high_water']
    assert case['expect'] == 'rejected'
    assert case['invariant'] == 'snapshot_tombstone_within_high_water'
    page = case['response']
    # 标准 Schema 无法表达跨字段水位比较：负例本身是 schema 合法响应，
    # 必须由独立的水位不变量拒绝，否则 H 之后的删除会被悄悄塞回 H 快照。
    assert_valid(page, 'SnapshotPage')
    tombstone = page['items'][0]['tombstone']
    assert tombstone['committed_seq'] == 1050
    assert page['high_water'] == 1042
    assert tombstone['committed_seq'] > page['high_water']
    assert snapshot_watermark_violations(page) == [tombstone['entity_id']], \
        '跨字段水位检查必须拒绝越过 H 的快照墓碑'
    # 越界墓碑与真实增量一致：同一删除在 changes 中经 H→H2 传播
    recreate = FIXTURES['cases']['date_generation_recreate']['steps'][0]['response']
    assert recreate['high_water'] >= tombstone['committed_seq']
    assert recreate['changes'][0]['tombstone'] == tombstone


def test_changes_pages_never_split_transaction_groups():
    seen_groups = {}
    seen_replays = set()
    pages_seen = 0
    for where, request, page in iter_change_page_steps():
        case_name = where.split('.')[0]
        # 独立快照链（A/B）可以各自重放同一事务组；链内不得跨页拆组。
        chain = 'b' if '.changes_b_' in where else 'a'
        replay_key = (case_name, chain, canon(request), canon(page))
        if replay_key in seen_replays:
            continue  # 同一请求的确定性重放不算跨页拆组
        seen_replays.add(replay_key)
        pages_seen += 1
        seqs = [change['seq'] for change in page['changes']]
        assert seqs == sorted(seqs) and len(seqs) == len(set(seqs)), f'{where}: seq 必须严格递增'
        groups = []
        for change in page['changes']:
            if not groups or groups[-1] != change['group_id']:
                groups.append(change['group_id'])
        assert len(groups) == len(set(groups)), f'{where}: 同组记录必须连续，不得交错'
        counts = {}
        for change in page['changes']:
            counts[change['group_id']] = counts.get(change['group_id'], 0) + 1
        for group_id, count in counts.items():
            sizes = {change['group_size'] for change in page['changes'] if change['group_id'] == group_id}
            assert sizes == {count}, f'{where}: 组 {group_id} 在本页必须完整（group_size={count}）'
        for group_id in counts:
            assert group_id not in seen_groups.get((case_name, chain), set()), \
                f'{where}: 组 {group_id} 跨页拆分了'
        seen_groups.setdefault((case_name, chain), set()).update(counts)
    assert pages_seen >= 4


def test_oversized_change_group_requires_resnapshot():
    case = FIXTURES['cases']['change_group_too_large']
    max_items = SCHEMAS['CapabilitiesLimits']['properties']['changes_page_max_items']['const']
    assert case['oversized_group']['group_size'] > max_items
    assert case['http_status'] == 422
    assert case['response']['code'] == 'change_group_too_large'
    assert case['response']['retryable'] is False
    assert case['response']['current_state'] == 'rebuild_snapshot'


def test_offline_create_maps_client_entity_id():
    create, replay = FIXTURES['cases']['offline_create_mapping']['steps']
    first_receipt = create['response']['results'][0]['receipt']
    replay_receipt = replay['response']['results'][0]['receipt']
    assert create['request']['operations'][0]['client_entity_id'] == 'cli-d-2026-10-17-a1'
    assert first_receipt['applied'] is True
    assert replay_receipt['applied'] is False, '同 client_entity_id 的第二个 op 不得重复创建'
    assert first_receipt['entity_ref'] == replay_receipt['entity_ref']
    assert first_receipt['client_entity_id'] == replay_receipt['client_entity_id'] == 'cli-d-2026-10-17-a1'
    assert first_receipt['entity_generation'] == replay_receipt['entity_generation'] == 1
    assert create['request']['operations'][0]['op_id'] != replay['request']['operations'][0]['op_id']


def test_date_generation_recreate_uses_new_entity_id():
    case = FIXTURES['cases']['date_generation_recreate']
    tombstone = case['steps'][0]['response']['changes'][0]['tombstone']
    recreate_op = case['steps'][1]['request']['operations'][0]
    receipt = case['steps'][1]['response']['results'][0]['receipt']
    assert tombstone['generation'] == 1
    assert recreate_op['expected_version'] == 0 and recreate_op['diary_generation'] == 2
    assert recreate_op['client_entity_id'] != 'cli-d-2026-10-15-a1'
    assert receipt['entity_ref']['entity_id'] != tombstone['entity_id'], '同日期重建必须使用新实体 ID'
    assert receipt['entity_generation'] == 2 and receipt['applied'] is True


def test_old_ensure_and_old_requests_cannot_resurrect():
    case = FIXTURES['cases']['old_ensure_cannot_resurrect']
    stale, replay, old_write = case['steps']
    stale_error = stale['response']['results'][0]['error']
    assert stale['response']['results'][0]['state'] == 'conflict'
    assert stale_error['code'] == 'generation_stale'
    assert stale_error['current_generation'] == 2
    assert stale_error['current_state'] == 'active'
    assert stale['response'] == replay['response'], '被拒结果也必须可重放（永久去重）'
    old_result = old_write['response']['results'][0]
    assert old_result['state'] == 'deleted'
    assert old_result['receipt']['applied'] is False
    assert old_result['receipt']['deleted'] is True
    assert old_result['error']['code'] == 'entity_deleted'
    assert 'body' not in json.dumps(old_result, ensure_ascii=False)


def test_retry_after_target_deleted_returns_commit_proof_without_body():
    apply_step, delete_step, retry_step, status_step = FIXTURES['cases']['retry_after_target_deleted']['steps']
    applied = apply_step['response']['results'][0]
    retried = retry_step['response']['results'][0]
    assert apply_step['request'] == retry_step['request'], '同 op_id 重试必须发送同一请求'
    assert retried['state'] == 'deleted'
    assert retried['receipt']['applied'] is True, '已提交操作的证明必须区分于未执行的墓碑'
    assert retried['receipt']['committed_seq'] == applied['receipt']['committed_seq'] == 1042
    assert retried['receipt']['result_version'] == applied['receipt']['result_version'] == 8
    assert retried['receipt']['deleted'] is True
    assert retried['error']['code'] == 'entity_deleted'
    assert retried['error']['current_state'] == 'deleted'
    assert retried['error']['current_version'] == delete_step['response']['changes'][0]['tombstone']['entity_version']
    assert 'body' not in json.dumps(retried, ensure_ascii=False)
    assert '今天的记录' not in json.dumps(retried, ensure_ascii=False)
    status = status_step['response']
    assert status['state'] == 'deleted'
    assert status['receipt']['applied'] is True


def test_operation_status_query_matches_original_operation_envelope():
    path = '/api/mobile-sync/operations/{op_id}'
    operation = OPENAPI['paths'][path]['get']
    assert operation['x-pensieve-status'] == 'implemented'
    assert OPENAPI['paths']['/api/mobile-sync/operations']['post']['x-pensieve-status'] == 'implemented'
    parameters = {(item['in'], item['name']): item for item in operation['parameters']}
    assert set(parameters) == {('path', 'op_id'), ('query', 'contract_version'), ('query', 'epoch')}
    assert all(item['required'] is True for item in parameters.values())
    apply_step, _, _, status_step = FIXTURES['cases']['retry_after_target_deleted']['steps']
    envelope = apply_step['request']
    expected_query = {name: envelope[name] for name in ('contract_version', 'epoch')}
    op_id = envelope['operations'][0]['op_id']
    assert status_step['request'] == {
        'method': 'GET', 'path': path.replace('{op_id}', op_id), 'query': expected_query,
    }
    for name, value in expected_query.items():
        validator = Draft202012Validator(parameters[('query', name)]['schema'])
        assert validator.is_valid(value)
        assert not validator.is_valid('')
    assert not Draft202012Validator(parameters[('query', 'contract_version')]['schema']).is_valid(
        'pensieve-mobile-sync/2'
    )
    identifier = Draft202012Validator(parameters[('path', 'op_id')]['schema'])
    assert identifier.is_valid(op_id)
    assert identifier.is_valid('x' * 8) and identifier.is_valid('x' * 64)
    assert not identifier.is_valid('x' * 7) and not identifier.is_valid('x' * 65)
    assert operation['responses']['200']['content']['application/json']['schema'] == {
        '$ref': '#/components/schemas/OperationStatusResponse',
    }
    assert set(operation['responses']) == {'200', '400', '401', '409', '500'}
    for code in ('400', '401', '409', '500'):
        assert operation['responses'][code] == {'$ref': '#/components/responses/MobileSyncError'}


def test_snapshot_receipt_race_keeps_receipt_overlay_until_catch_up():
    case = FIXTURES['cases']['snapshot_receipt_race']
    first_page, complete, changes = case['steps']
    high_water = first_page['response']['high_water']
    assert first_page['response']['complete'] is False
    assert complete['response']['high_water'] == high_water
    assert complete['response']['catch_up_high_water'] > high_water
    cursor = complete['response']['catch_up_cursor']
    assert isinstance(cursor, str) and cursor, 'complete 必须返回非空的追赶游标'
    assert changes['request']['query']['cursor'] == cursor, '后续 changes 必须原样使用 complete 的游标'
    assert changes['response']['from_cursor'] == cursor, 'from_cursor 必须回显完成的追赶游标'
    assert not re.fullmatch(r'c-\d+', cursor), '游标是不透明检查点，不是客户端拼接的 c-<H>'
    assert changes['response']['high_water'] == complete['response']['catch_up_high_water']
    committed = case['in_flight_receipt']['committed_seq']
    assert committed in {change['seq'] for change in changes['response']['changes']}
    assert case['in_flight_receipt']['request_hash'] == \
        FIXTURES['cases']['same_key_retry']['steps'][0]['response']['results'][0]['receipt']['request_hash']


def test_oversized_detail_recipe_rebuilds_bytes_identical_payload():
    """案例本体本身超过 512 KiB：详情以 mode=bytes 分块传输 canonical JSON，
    重建字节必须与 canonical JSON 逐字节相同（不是别的列表或聚合包装）。"""
    case = FIXTURES['cases']['detail_over_512kib']
    recipe = case['recipe']
    limits = SCHEMAS['CapabilitiesLimits']['properties']
    chunk_limit = limits['detail_chunk_max_bytes']['const']
    expected = case['expected']
    raw = generate_case_bytes(recipe)
    pages = bytes_pages_from_recipe(recipe, chunk_limit)
    assert len(raw) == expected['case_payload_bytes'] == expected['total_bytes']
    assert len(raw) > limits['snapshot_page_max_bytes']['const'], '必须由案例本体实际字节超过 512 KiB'
    assert len(raw) <= limits['detail_total_max_bytes']['const']
    assert hashlib.sha256(raw).hexdigest() == expected['total_hash']
    assert len(pages) == expected['page_count']
    assert [page['length'] for page in pages] == expected['page_lengths']
    assert [page['page_hash'] for page in pages] == expected['page_hashes']
    assert pages[-1]['length'] == expected['last_page_length']
    assert [page['page_index'] for page in pages] == list(range(len(pages)))
    offset = 0
    for page in pages:
        assert 0 < page['length'] <= chunk_limit, '每页必须落在 256 KiB 预算内'
        assert page['offset'] == offset
        assert page['mode'] == 'bytes' and page['items'] is None
        assert page['page_hash'] == sha256(base64.b64decode(page['data_b64'], validate=True))
        assert page['total_bytes'] == len(raw)
        assert_valid(page, 'DetailChunk', path=f'detail page {page["page_index"]}')
        offset += page['length']
    last = pages[-1]
    assert last['offset'] + last['length'] == len(raw), '末页必须恰好结束完整详情'
    rebuilt = rebuild_bytes_detail(pages, chunk_limit)
    assert rebuilt == raw, '重建字节必须与案例 canonical JSON 逐字节相同'
    assert canon(json.loads(rebuilt.decode('utf-8'))) == rebuilt.decode('utf-8'), \
        'payload 必须可 canonical 往返'


def test_bytes_mode_fixture_sample_uses_canonical_bytes():
    """fixture 内联 bytes 样例：data_b64 是 canonical UTF-8 原始字节的 base64，
    length/offset/hash 都按原始字节计算，items 必须为 null。"""
    case = FIXTURES['cases']['detail_bytes_mode']
    page = case['response']
    assert_valid(page, 'DetailChunk', path='detail_bytes_mode')
    raw = base64.b64decode(page['data_b64'], validate=True)
    assert raw == canon(case['detail_value']).encode('utf-8')
    assert page['mode'] == 'bytes' and page['items'] is None
    assert page['length'] == len(raw) == page['total_bytes']
    assert (page['page_index'], page['page_count'], page['offset']) == (0, 1, 0)
    assert page['page_hash'] == page['total_hash'] == sha256(raw)
    assert rebuild_bytes_detail([page], 262144) == raw


def test_oversized_detail_recipe_rebuilds_valid_judgment_case():
    """>512 KiB 样例必须重建出产品中可合法产生的案例本体（原计划 §11.1）：
    完整 ``JudgmentCase`` payload 通过既有业务模型与 judgment-v1 schema，选项
    数量在既有上限内，每条证据都能对配方修订正文独立复算范围、quote 与全文
    SHA256；修订正文只作配方校验来源，不进入详情聚合。"""
    case = FIXTURES['cases']['detail_over_512kib']
    recipe = case['recipe']
    limits = SCHEMAS['CapabilitiesLimits']['properties']
    chunk_limit = limits['detail_chunk_max_bytes']['const']
    assert recipe['entity_type'] == 'judgment_case'
    assert recipe['body_max_code_points'] == limits['body_max_code_points']['const']
    assert recipe['option_count'] == recipe['option_count_max'] == 255
    raw = rebuild_bytes_detail(bytes_pages_from_recipe(recipe, chunk_limit), chunk_limit)
    assert len(raw) > limits['snapshot_page_max_bytes']['const']
    payload = json.loads(raw.decode('utf-8'))
    model, referenced = validate_case_payload(payload, recipe)
    assert model.status == 'approved'
    assert 2 <= len(model.options) == recipe['option_count'] <= 255, '选项数量必须在模型 2–255 上限内'
    # 冻结的 judgment-v1 契约文档同样接受该 payload（离线 Registry 真正解析 $ref）
    case_validator = Draft202012Validator(
        {'$ref': f'{JUDGMENT_BASE_URI}#/components/schemas/JudgmentCase'},
        registry=REGISTRY, format_checker=FormatChecker())
    errors = list(case_validator.iter_errors(payload))
    assert not errors, '\n'.join(error.message for error in errors)
    # 每个选项都有一条证据引用；固定规则也保留
    assert {f'options.{option.option_id}' for option in model.options} <= set(model.field_evidence)
    assert referenced == recipe['option_count'] + len(recipe['evidence_rules'])
    for option in model.options:
        assert len(option.text) == recipe['option_text_code_points']
    quotes = [ref.quote for refs in model.field_evidence.values()
              for ref in refs if isinstance(ref, Evidence)]
    assert all(len(quote) <= recipe['body_max_code_points'] for quote in quotes), \
        '引用正文不得超过 capture 上限'
    assert any(len(quote) == recipe['evidence_quote_code_points'] for quote in quotes)
    # 证据同时覆盖普通引用与 emoji（code point，而非 UTF-16）
    assert '合成段落0000' in quotes and '🙂' in quotes


def test_oversized_detail_case_rejects_invalid_payload_and_tampered_bytes():
    """业务校验必须能拒绝：模型非法的 payload，以及重算了全部分页 hash 的
    篡改字节（分页校验通过但模型/证据复算失败）。"""
    case = FIXTURES['cases']['detail_over_512kib']
    recipe = case['recipe']
    chunk_limit = SCHEMAS['CapabilitiesLimits']['properties']['detail_chunk_max_bytes']['const']
    raw = rebuild_bytes_detail(bytes_pages_from_recipe(recipe, chunk_limit), chunk_limit)
    # ① payload 违反既有模型：选项 ID 重复
    broken = json.loads(raw.decode('utf-8'))
    broken['options'][1]['option_id'] = broken['options'][0]['option_id']
    with pytest.raises(ValidationError):
        JudgmentCase.model_validate(broken)
    # ② 篡改一条证据 quote 并重算全部分页字节/hash：分页重建通过，证据复算必须失败
    tampered = json.loads(raw.decode('utf-8'))
    ref = tampered['field_evidence']['options.opt-000'][0]
    ref['quote'] = ref['quote'][:100] + 'X' + ref['quote'][101:]
    tampered_raw = canon(tampered).encode('utf-8')
    tampered_pages = bytes_pages_from_raw(recipe, tampered_raw, chunk_limit)
    rebuilt = rebuild_bytes_detail(tampered_pages, chunk_limit)
    assert rebuilt == tampered_raw
    with pytest.raises(ValueError):
        validate_case_payload(json.loads(rebuilt.decode('utf-8')), recipe)


def test_changes_page_bytes_are_recomputable():
    """变化页冻结 ≤512 KiB（F3）：响应必须让该预算可观测，不能只有 maxItems。"""
    limits = SCHEMAS['CapabilitiesLimits']['properties']
    max_bytes = limits['changes_page_max_bytes']['const']
    max_items = limits['changes_page_max_items']['const']
    checked = 0
    for where, page in iter_change_pages():
        assert page['page_bytes'] == len(canon(page['changes']).encode('utf-8')), where
        assert page['page_bytes'] <= max_bytes, where
        assert len(page['changes']) <= max_items, where
        checked += 1
    assert checked >= 5, f'应覆盖全部变化页样例，实际 {checked}'


def test_export_create_uses_expected_version_zero_without_client_entity_id():
    """F7：dataset_export_create 也是 expected_version=0，但它是 online-only，
    没有离线身份映射，不得被创建分支强制要求 client_entity_id。"""
    case = FIXTURES['cases']['dataset_export_create']
    operation = case['request']['operations'][0]
    assert operation['type'] == 'dataset_export_create'
    assert operation['expected_version'] == 0 and operation['entity_id'] is None
    assert operation['client_entity_id'] is None
    assert operation['diary_date'] is None and operation['diary_generation'] is None
    assert_valid(case['request'], 'OperationsRequest')
    with_client_id = json.loads(json.dumps(operation))
    with_client_id['client_entity_id'] = 'cli-export-1'
    assert_invalid(with_client_id, 'Operation')
    with_server_id = json.loads(json.dumps(operation))
    with_server_id['entity_id'] = 'exp-1'
    assert_invalid(with_server_id, 'Operation')


def test_save_draft_update_rejects_creation_fields():
    """F8：diary_date/diary_generation 只在 save_draft 创建时携带；
    更新已有草稿或非 save_draft 操作必须为 null。"""
    update = FIXTURES['cases']['same_key_retry']['steps'][0]['request']['operations'][0]
    assert update['type'] == 'save_draft' and update['expected_version'] > 0
    polluted = json.loads(json.dumps(update))
    polluted['diary_date'] = '2026-10-16'
    polluted['diary_generation'] = 1
    assert_invalid(polluted, 'Operation')
    answer = FIXTURES['cases']['source_invalidated']['request']['operations'][0]
    assert answer['type'] != 'save_draft'
    polluted_answer = json.loads(json.dumps(answer))
    polluted_answer['diary_date'] = '2026-10-16'
    assert_invalid(polluted_answer, 'Operation')


def test_oversized_detail_rejects_missing_and_tampered_pages():
    case = FIXTURES['cases']['detail_over_512kib']
    chunk_limit = SCHEMAS['CapabilitiesLimits']['properties']['detail_chunk_max_bytes']['const']
    pages = bytes_pages_from_recipe(case['recipe'], chunk_limit)
    with pytest.raises(ValueError):
        rebuild_bytes_detail(pages[:-1], chunk_limit)
    with pytest.raises(ValueError):
        rebuild_bytes_detail(pages[1:], chunk_limit)
    tampered_items = json.loads(json.dumps(pages))
    tampered_items[1]['data_b64'] = base64.b64encode(
        b'X' + base64.b64decode(tampered_items[1]['data_b64'], validate=True)[1:]).decode('ascii')
    with pytest.raises(ValueError):
        rebuild_bytes_detail(tampered_items, chunk_limit)
    tampered_hash = json.loads(json.dumps(pages))
    tampered_hash[1]['data_b64'] = base64.b64encode(
        b'X' + base64.b64decode(tampered_hash[1]['data_b64'], validate=True)[1:]).decode('ascii')
    tampered_hash[1]['page_hash'] = sha256(
        base64.b64decode(tampered_hash[1]['data_b64'], validate=True))
    with pytest.raises(ValueError):
        rebuild_bytes_detail(tampered_hash, chunk_limit)
    wrong_offset = json.loads(json.dumps(pages))
    wrong_offset[1]['offset'] += 1
    with pytest.raises(ValueError):
        rebuild_bytes_detail(wrong_offset, chunk_limit)
    over_budget = json.loads(json.dumps(pages))
    over_budget[0]['length'] = chunk_limit + 1
    with pytest.raises(ValueError):
        rebuild_bytes_detail(over_budget, chunk_limit)
    wrong_total = json.loads(json.dumps(pages))
    wrong_total[0]['total_hash'] = '0' * 64
    with pytest.raises(ValueError):
        rebuild_bytes_detail(wrong_total, chunk_limit)
    for name in case['tamper_cases']:
        assert name in {'missing_page', 'tampered_chunk', 'tampered_page_hash', 'wrong_total_hash',
                        'over_budget_page'}


def test_text_offsets_conventions_and_valid_cases():
    conventions = TEXT_OFFSETS['conventions']
    assert conventions['accepted_spans']['unit'] == 'utf16_code_unit'
    assert conventions['evidence']['unit'] == 'unicode_code_point'
    for case in TEXT_OFFSETS['valid_cases']:
        text = case['text']
        assert case['code_points'] == len(text)
        assert case['utf16_units'] == len(text.encode('utf-16-le')) // 2
        assert case['content_hash'] == sha256(text)
        span = case['accepted_span']
        assert accepted_span_valid(text, span), case['name']
        assert span['end'] - span['start'] == len(span['text'].encode('utf-16-le')) // 2
        evidence = case['evidence_range']
        assert evidence_valid(text, evidence['start'], evidence['end'], evidence['quote']), case['name']


def test_text_offsets_emoji_and_surrogate_pair_boundaries():
    case = next(c for c in TEXT_OFFSETS['valid_cases'] if c['name'] == 'emoji_surrogate_pair')
    assert case['text'] == 'A\U0001F642\u4E2D'
    assert (case['accepted_span']['start'], case['accepted_span']['end']) == (1, 3)
    assert (case['evidence_range']['start'], case['evidence_range']['end']) == (1, 2)
    family = next(c for c in TEXT_OFFSETS['valid_cases'] if c['name'] == 'zwj_family_emoji')
    assert (family['accepted_span']['start'], family['accepted_span']['end']) == (0, 11)
    assert (family['evidence_range']['start'], family['evidence_range']['end']) == (0, 7)
    assert family['code_points'] == 8 and family['utf16_units'] == 12
    assert family['accepted_span']['end'] - family['accepted_span']['start'] == 11
    assert family['evidence_range']['end'] - family['evidence_range']['start'] == 7


def test_text_offsets_invalid_cases_are_rejected():
    for case in TEXT_OFFSETS['invalid_cases']:
        kind = case['kind']
        if kind == 'accepted_span':
            assert not accepted_span_valid(case['text'], {'start': case['start'], 'end': case['end'],
                                                          'text': case.get('quote', case['text'][case['start']:case['end']])}), case['name']
        elif kind == 'evidence':
            assert not evidence_valid(case['text'], case['start'], case['end'], case.get('quote', '')), case['name']
        elif kind == 'source_encoding':
            text = ''.join(chr(unit) for unit in case['text_utf16_units'])
            assert not accepted_span_valid(text, {'start': 1, 'end': 2, 'text': '\ud83d'}), case['name']
        else:
            pytest.fail(f'未知 invalid case kind: {kind}')


def test_schema_rejects_boundary_violations():
    request = json.loads(json.dumps(FIXTURES['cases']['same_key_retry']['steps'][0]['request']))
    assert_valid(request, 'OperationsRequest')
    two_ops = json.loads(json.dumps(request))
    two_ops['operations'].append(json.loads(json.dumps(request['operations'][0])))
    assert_invalid(two_ops, 'OperationsRequest')
    wrong_version = json.loads(json.dumps(request))
    wrong_version['contract_version'] = 'pensieve-mobile-sync/2'
    assert_invalid(wrong_version, 'OperationsRequest')
    missing_epoch = json.loads(json.dumps(request))
    del missing_epoch['epoch']
    assert_invalid(missing_epoch, 'OperationsRequest')
    extra_field = json.loads(json.dumps(request))
    extra_field['operations'][0]['owner_id'] = 'other-user'
    assert_invalid(extra_field, 'OperationsRequest')
    unknown_code = {'code': 'not_a_code', 'message': 'x', 'retryable': False}
    assert_invalid(unknown_code, 'MobileSyncError')
    over_page = json.loads(json.dumps(FIXTURES['cases']['snapshot_last_page']['response']))
    over_page['page_bytes'] = 524289
    assert_invalid(over_page, 'SnapshotPage')
    bad_time = json.loads(json.dumps(FIXTURES['cases']['snapshot_receipt_race']['steps'][1]['response']))
    bad_time['completed_at'] = '2026-10-16T07:12:00'
    assert_invalid(bad_time, 'SnapshotCompleteResponse')
    invalid_calendar = json.loads(json.dumps(FIXTURES['cases']['snapshot_receipt_race']['steps'][1]['response']))
    invalid_calendar['completed_at'] = '2026-99-99T99:99:99+99:99'
    assert_invalid(invalid_calendar, 'SnapshotCompleteResponse')
    negative_version = json.loads(json.dumps(request))
    negative_version['operations'][0]['expected_version'] = -1
    assert_invalid(negative_version, 'OperationsRequest')
    boolean_version = json.loads(json.dumps(request))
    boolean_version['operations'][0]['expected_version'] = True
    assert_invalid(boolean_version, 'OperationsRequest')


def test_datetime_strings_require_explicit_timezone():
    found = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in DATETIME_KEYS and isinstance(value, str):
                    found.append((key, value))
                walk(value)
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(FIXTURES)
    assert found, 'fixture 应包含带时区的日期时间样例'
    for key, value in found:
        assert TIMEZONE.search(value), f'{key}={value} 必须带显式时区'
    naive = json.loads(json.dumps(FIXTURES['cases']['snapshot_receipt_race']['steps'][1]['response']))
    naive['completed_at'] = '2026-10-16T07:12:00'
    assert_invalid(naive, 'SnapshotCompleteResponse')


def test_business_occurred_time_keeps_real_precision():
    """occurred_at 是业务原文：真实提取的日期+精度必须可表示，不得被同步契约的
    date-time 单方面收紧，也不得替客户端补午夜/时区；技术时间戳的时区规则不变。"""
    assert SCHEMAS['BusinessEventTime']['anyOf'] == [{'type': 'string'}, {'type': 'null'}], \
        '业务发生时间不能被 format=date-time 收紧，也不能只允许 null'
    assert SCHEMAS['PersonalItemDetail']['properties']['occurred_at']['$ref'] == \
        '#/components/schemas/BusinessEventTime'
    assert SCHEMAS['CandidateDetail']['properties']['metadata']['properties']['occurred_at']['$ref'] == \
        '#/components/schemas/BusinessEventTime'

    candidate = validate_candidate(REAL_EXTRACT_RAW)
    assert candidate['occurred_at'] == '2026-09-28', '真实候选原样保留发生时间'
    assert candidate['time_precision'] == 'day'
    row = {
        'schema_version': 'personal-dataset/1',
        'id': 'item-raw-9c1d',
        'logical_id': 'preference-cand-2a5e',
        'owner_id': 'pensieve',
        'item_version': 1,
        'kind': candidate['kind'],
        'payload': candidate['payload'],
        'display_text': candidate['display_text'],
        'statement_type': candidate['statement_type'],
        'evidence': candidate['evidence'],
        'source': {'revision_id': 'rev-2026-09-28-1', 'diary_id': 'd-2026-09-28',
                   'diary_date': '2026-09-28'},
        'review_status': 'approved',
        'occurred_at': candidate['occurred_at'],
        'time_precision': candidate['time_precision'],
        'uncertainty_reasons': candidate['uncertainty_reasons'],
    }
    validated = validate_dataset_item(row)
    assert validated['occurred_at'] == '2026-09-28', '正式条目也保留原文，不重写成午夜'
    assert validated['time_precision'] == 'day'

    candidate_detail = next(
        entry['value'] for entry in FIXTURES['cases']['entity_detail_values']['details']
        if entry['detail_type'] == 'candidate')
    raw_detail = next(
        entry['value'] for entry in FIXTURES['cases']['entity_detail_variants']['details']
        if entry.get('name') == 'personal_day_precision_from_raw')
    assert raw_detail['occurred_at'] == '2026-09-28'
    assert raw_detail['time_precision'] == 'day'
    assert raw_detail['content_hash'] == personal_content_hash(validated['payload'])
    assert_valid(raw_detail, 'EntityDetail', path='personal_day_precision')

    # 真实提取/存量的日期、月、半日与带时区时间都可表示；null 仍是记录缺失。
    for value, precision in (('2026-09-28', 'day'), ('2026-09', 'month'),
                             ('2026-09-28 下午', 'half_day'),
                             ('2026-09-28T20:30:00+08:00', 'minute'), (None, 'unknown')):
        assert_valid(dict(raw_detail, occurred_at=value, time_precision=precision),
                     'EntityDetail', path=f'personal_occurred_at_{value}')
        assert_valid(dict(candidate_detail, metadata={
            **candidate_detail['metadata'], 'occurred_at': value,
            'time_precision': precision}), 'EntityDetail',
            path=f'candidate_occurred_at_{value}')
    # 现有的带时区正例与 null 正例仍保留。
    personal_existing = next(
        entry['value'] for entry in FIXTURES['cases']['entity_detail_values']['details']
        if entry['detail_type'] == 'personal_item')
    assert personal_existing['occurred_at'].endswith('+08:00')
    assert personal_existing['time_precision'] == 'minute'
    imported = next(
        entry['value'] for entry in FIXTURES['cases']['entity_detail_variants']['details']
        if entry.get('name') == 'imported_item_without_source')
    assert imported['occurred_at'] is None and imported['time_precision'] is None
    assert_valid(imported, 'EntityDetail', path='imported_occurred_at_null')

    # 数字/对象不是可记录的发生时间；但“合法时间字符串”不被格式白名单拒绝。
    assert_invalid(dict(raw_detail, occurred_at=20260928), 'EntityDetail',
                   path='personal_occurred_at_number')
    assert_invalid(dict(candidate_detail, metadata={
        **candidate_detail['metadata'], 'occurred_at': {'date': '2026-09-28'}}),
        'EntityDetail', path='candidate_occurred_at_object')

    # 技术时间戳仍必须带显式时区：不能拿 widened occurred_at 顺手放宽它们。
    answer_detail = _answer_detail_value(FIXTURES['cases']['judgment_answer_details']['steps'][0])
    assert TIMEZONE.search(answer_detail['created_at'])
    assert_invalid(dict(answer_detail, created_at='2026-09-28'), 'JudgmentAnswerDetail',
                   path='technical_created_at_date_only')
    complete = FIXTURES['cases']['snapshot_receipt_race']['steps'][1]['response']
    assert_invalid(dict(complete, completed_at='2026-09-28'), 'SnapshotCompleteResponse',
                   path='technical_completed_at_date_only')


def test_validator_enforces_ref_siblings_and_anyof_branches():
    """标准校验器必须同时应用 $ref 与同级关键字（旧自制引擎会提前 return 跳过）。"""
    receipt = FIXTURES['cases']['same_key_retry']['steps'][0]['response']['results'][0]['receipt']
    sibling = Draft202012Validator(
        {'$ref': f'{BASE_URI}#/components/schemas/OperationReceipt', 'maxProperties': 1},
        registry=REGISTRY)
    errors = list(sibling.iter_errors(receipt))
    assert errors, '$ref 的同级约束必须生效'
    wrong_type = json.loads(json.dumps(receipt))
    wrong_type['entity_ref'] = {'entity_type': 'not_a_type', 'entity_id': 'd-1'}
    assert_invalid(wrong_type, 'OperationReceipt')
    assert_valid(receipt, 'OperationReceipt')
    projection = FIXTURES['cases']['snapshot_last_page']['response']['items'][0]['projection']
    assert_valid(projection, 'EntityProjection')
    unknown_projection = json.loads(json.dumps(projection))
    unknown_projection['entity_type'] = 'unknown'
    assert_invalid(unknown_projection, 'EntityProjection')


def test_capabilities_features_match_operation_types():
    features = FIXTURES['cases']['capabilities']['response']['features']
    operation_types = SCHEMAS['Operation']['properties']['type']['enum']
    assert set(features) == set(operation_types)
    assert len(features) == len(set(features))


def test_openapi_is_a_valid_draft_2020_12_schema():
    """机器契约本身必须通过标准 Draft 2020-12 metaschema 自检。"""
    Draft202012Validator.check_schema(OPENAPI)


def test_contract_status_matches_production_openapi():
    """已实施路径必须进入生产 OpenAPI，拟实施路径必须尚未注册（LAYA-21 F3）。"""
    implemented: list[str] = []
    planned: list[str] = []
    for path, operations in OPENAPI['paths'].items():
        for method, operation in operations.items():
            status = operation.get('x-pensieve-status')
            assert status in {'planned', 'implemented'}, f'{method} {path} 状态非法：{status!r}'
            (implemented if status == 'implemented' else planned).append(path)
    # 本批后 android-sync 契约没有 planned 路径；保留循环，未来新增拟实施路径时
    # 仍强制它不得提前进入生产 OpenAPI。
    assert implemented, 'android-sync 契约应至少有一条已实施路径（T12 capabilities）'
    production_paths = set(PRODUCTION_OPENAPI['paths'])
    for path in planned:
        assert path not in production_paths, f'{path} 尚未注册，不能进入生产 OpenAPI'
    for path in implemented:
        assert path in production_paths, f'{path} 已注册，必须出现在生产 OpenAPI'
    mobile_production = {path for path in production_paths if path.startswith('/api/mobile-sync')}
    assert mobile_production == set(implemented), (
        f'生产 OpenAPI 的移动路由必须与契约 implemented 一致：{sorted(mobile_production)}'
    )
    assert '/api/imports/{preview_id}/apply' not in production_paths, 'T01 发现的生成漂移必须清理'


def test_all_contract_refs_resolve():
    """每个 $ref 都必须由离线 Registry 真正解析（包括跨文档 judgment-v1）。"""
    unresolved = []
    seen = set()

    def walk(node, where, resolver):
        if isinstance(node, dict):
            ref = node.get('$ref')
            if isinstance(ref, str):
                try:
                    resolved = resolver.lookup(ref)
                except Exception as exc:  # NoSuchResource/Unresolvable/PointerToNowhere
                    unresolved.append(f'{where}: {ref} ({exc.__class__.__name__})')
                else:
                    key = (ref, id(resolved.contents))
                    if key not in seen:
                        seen.add(key)
                        walk(resolved.contents, f'{where} -> {ref}', resolved.resolver)
            for key, child in node.items():
                if key != '$ref':
                    walk(child, f'{where}.{key}', resolver)
        elif isinstance(node, list):
            for index, child in enumerate(node):
                walk(child, f'{where}[{index}]', resolver)

    walk(OPENAPI, 'android-sync-v1.openapi.json', REGISTRY.resolver(BASE_URI))
    walk(JUDGMENT_OPENAPI, 'judgment-v1.openapi.json', REGISTRY.resolver(JUDGMENT_BASE_URI))
    assert not unresolved, '\n'.join(unresolved)
    # 跨文档引用真的指向冻结文档，而不是注解字符串。
    assert SCHEMAS['JudgmentCaseDetail']['$ref'] == 'judgment-v1.openapi.json#/components/schemas/JudgmentCase'
    assert 'x-pensieve-detail-schema' not in SCHEMAS['JudgmentCaseDetail']
    # typed answer 必须是真 $ref（不是手抄的动作副本），且能解析出真实 oneOf/判别器。
    typed_answer = SCHEMAS['JudgmentTypedAnswer']
    assert typed_answer['$ref'] == \
        'judgment-v1.openapi.json#/components/schemas/AnswerRequest/properties/answer'
    assert 'properties' not in typed_answer and 'allOf' not in typed_answer, \
        'typed answer 不得再展开一份动作模型'
    resolved_answer = REGISTRY.resolver(BASE_URI).lookup(typed_answer['$ref'])
    assert resolved_answer.contents['discriminator']['propertyName'] == 'action'
    assert {'#/components/schemas/SelectAnswer', '#/components/schemas/DeferAnswer',
            '#/components/schemas/ClarifyAnswer'} <= set(resolved_answer.contents['discriminator']['mapping'].values()), \
        '五个动作必须来自冻结 AnswerRequest.answer 的 Select/Defer/Clarify 联合'
    # 固定 base URI 之外没有注册任何资源，也没有网络回退。
    with pytest.raises(Exception):
        REGISTRY.resolver(BASE_URI).lookup('https://unknown.example/contracts/other.json#/a')


def test_snapshot_complete_mints_opaque_catch_up_cursor():
    """complete 必须返回绑定本快照 H/H2 的不透明追赶游标（T14 读侧补齐）。"""
    race = FIXTURES['cases']['snapshot_receipt_race']
    complete = race['steps'][1]['response']
    cursor = complete['catch_up_cursor']
    assert_valid(complete, 'SnapshotCompleteResponse', path='snapshot_receipt_race.complete')
    assert isinstance(cursor, str) and cursor
    assert not re.fullmatch(r'c-\d+', cursor), '不得把 c-<H> 当游标'
    assert 'catch_up_high_water' in complete and complete['catch_up_high_water'] >= complete['high_water']
    # 同一 H、不同 H2 的两份快照必须拿到不同游标，且各自绑定自己的 H2。
    window = {step['name']: step for step in FIXTURES['cases']['catch_up_cursor_window']['steps']}
    complete_a = window['snapshot_a_complete']['response']
    complete_b = window['snapshot_b_same_high_water_complete']['response']
    assert complete_a['high_water'] == complete_b['high_water'] == 1042
    assert complete_a['catch_up_high_water'] != complete_b['catch_up_high_water']
    assert complete_a['catch_up_cursor'] != complete_b['catch_up_cursor']
    complete_c = window['snapshot_c_empty_catch_up_complete']['response']
    assert complete_c['high_water'] == complete_c['catch_up_high_water'], 'H=H2 是合法的空追赶'
    assert complete_c['catch_up_cursor']


def test_changes_cursor_windows_are_checkpoint_bound():
    """A/B 同 H 不同 H2 各有完整 complete→changes 链；每页（含终页/重试）upper 固定。"""
    window = {step['name']: step for step in FIXTURES['cases']['catch_up_cursor_window']['steps']}
    complete_a = window['snapshot_a_complete']['response']
    complete_b = window['snapshot_b_same_high_water_complete']['response']
    first = window['changes_first_window_page']
    terminal = window['changes_terminal_checkpoint']
    retry = window['changes_terminal_checkpoint_retry']
    assert first['request']['query']['cursor'] == complete_a['catch_up_cursor']
    assert terminal['request']['query']['cursor'] == first['response']['next_cursor']
    assert retry['request'] == terminal['request']
    assert retry['response'] == terminal['response'], '同一窗口重试必须确定性重放'
    assert terminal['response']['has_more'] is False
    assert terminal['response']['next_cursor'], '终页 has_more=false 仍必须返回非空检查点'
    assert terminal['response']['next_cursor'] != terminal['response']['from_cursor']
    for where, page in [
        ('A first', first['response']),
        ('A terminal', terminal['response']),
        ('A retry', retry['response']),
    ]:
        assert not changes_window_violations(
            page, expected_from=page['from_cursor'],
            expected_upper=complete_a['catch_up_high_water'],
            lower_exclusive=complete_a['high_water']), where

    # B 链：同一 H=1042、不同 H2=1055，各自完整的 complete→changes 链。
    assert complete_a['high_water'] == complete_b['high_water'] == 1042
    assert complete_b['catch_up_high_water'] != complete_a['catch_up_high_water']
    assert complete_b['catch_up_cursor'] != complete_a['catch_up_cursor']
    b_first = window['changes_b_first_window_page']
    b_terminal = window['changes_b_terminal_checkpoint']
    b_retry = window['changes_b_terminal_checkpoint_retry']
    assert b_first['request']['query']['cursor'] == complete_b['catch_up_cursor']
    assert b_terminal['request']['query']['cursor'] == b_first['response']['next_cursor']
    assert b_retry['response'] == b_terminal['response']
    for where, page in [
        ('B first', b_first['response']),
        ('B terminal', b_terminal['response']),
        ('B retry', b_retry['response']),
    ]:
        assert not changes_window_violations(
            page, expected_from=page['from_cursor'],
            expected_upper=complete_b['catch_up_high_water'],
            lower_exclusive=complete_b['high_water']), where

    # 负例 1：把 B 的初始游标放到 A 链上（交换 A/B 初始 cursor）必须被发现。
    swapped = dict(first['response'], from_cursor=complete_b['catch_up_cursor'])
    assert changes_window_violations(
        swapped, expected_from=complete_a['catch_up_cursor'],
        expected_upper=complete_a['catch_up_high_water'],
        lower_exclusive=complete_a['high_water']), '交换 A/B 初始游标必须被发现'
    # 负例 2：A 终页/重试的 upper 漂移到 B 的 H2。
    drifted = dict(terminal['response'], high_water=complete_b['catch_up_high_water'])
    assert changes_window_violations(
        drifted, expected_from=terminal['response']['from_cursor'],
        expected_upper=complete_a['catch_up_high_water'],
        lower_exclusive=complete_a['high_water'])
    drifted_retry = dict(retry['response'], high_water=complete_b['catch_up_high_water'])
    assert changes_window_violations(
        drifted_retry, expected_from=retry['response']['from_cursor'],
        expected_upper=complete_a['catch_up_high_water'],
        lower_exclusive=complete_a['high_water'])
    # 负例 3：B 终页 upper 漂移到 A 的 H2。
    b_drift = dict(b_terminal['response'], high_water=complete_a['catch_up_high_water'])
    assert changes_window_violations(
        b_drift, expected_from=b_terminal['response']['from_cursor'],
        expected_upper=complete_b['catch_up_high_water'],
        lower_exclusive=complete_b['high_water'])
    # 负例 4：seq 越出当前窗口范围（低于水位下界或高于 upper）。
    out_of_window = json.loads(json.dumps(terminal['response']))
    out_of_window['changes'][0]['seq'] = complete_a['high_water']
    assert changes_window_violations(
        out_of_window, expected_from=terminal['response']['from_cursor'],
        expected_upper=complete_a['catch_up_high_water'],
        lower_exclusive=complete_a['high_water'])

    # 只有用终页检查点才能开下一个窗口。
    next_window = window['changes_next_window_from_checkpoint']
    assert next_window['request']['query']['cursor'] == terminal['response']['next_cursor']
    assert not changes_window_violations(
        next_window['response'], expected_from=terminal['response']['next_cursor'],
        expected_upper=next_window['response']['high_water'],
        lower_exclusive=complete_a['catch_up_high_water'])
    first_seq = min(change['seq'] for change in next_window['response']['changes'])
    assert first_seq > complete_a['catch_up_high_water'], '检查点之后才出现下一窗口的变化'

    # H=H2 空追赶：终页检查点非空，并能用它开后来新窗口；空页的 upper 同样绑定 C 的 H/H2。
    empty = window['changes_empty_catch_up_page']
    complete_c = window['snapshot_c_empty_catch_up_complete']['response']
    assert complete_c['high_water'] == complete_c['catch_up_high_water'], 'H=H2 是合法的空追赶'
    assert empty['request']['query']['cursor'] == complete_c['catch_up_cursor']
    assert empty['response']['changes'] == [] and empty['response']['has_more'] is False
    assert empty['response']['next_cursor']
    assert empty['response']['page_bytes'] == len(canon([]).encode('utf-8'))
    assert not changes_window_violations(
        empty['response'], expected_from=complete_c['catch_up_cursor'],
        expected_upper=complete_c['catch_up_high_water'],
        lower_exclusive=complete_c['high_water']), 'C 空追赶页必须绑定 C.cursor/C.H2/C.H'
    # 只漂空页 upper 的负例本身通过 Schema，必须由共享 helper 拒绝。
    drifted_empty = dict(json.loads(json.dumps(empty['response'])),
                         high_water=complete_c['catch_up_high_water'] + 1)
    assert_valid(drifted_empty, 'ChangesPage', path='empty_catch_up_upper_drift')
    assert changes_window_violations(
        drifted_empty, expected_from=complete_c['catch_up_cursor'],
        expected_upper=complete_c['catch_up_high_water'],
        lower_exclusive=complete_c['high_water']), '空追赶页 upper 漂移必须被发现'
    later = window['changes_later_window_from_empty_checkpoint']
    assert later['request']['query']['cursor'] == empty['response']['next_cursor']
    assert later['response']['from_cursor'] == empty['response']['next_cursor']
    assert not changes_window_violations(
        later['response'], expected_from=empty['response']['next_cursor'],
        expected_upper=later['response']['high_water'],
        lower_exclusive=complete_c['catch_up_high_water'])


def test_changes_pages_echo_request_cursor_and_always_return_checkpoint():
    checked = 0
    for where, request, page in iter_change_page_steps():
        assert page['from_cursor'] == request['query']['cursor'], f'{where}: from_cursor 必须回显请求游标'
        assert isinstance(page['next_cursor'], str) and page['next_cursor'], \
            f'{where}: next_cursor 已收紧为非空，终页也是检查点'
        assert page['next_cursor'] != page['from_cursor'], f'{where}: 检查点必须前进，不能原地打转'
        checked += 1
    assert checked >= 6, f'应覆盖全部变化页请求/响应样例，实际 {checked}'


def test_change_records_carry_recomputable_projection_hash():
    checked = 0
    for where, page in iter_change_pages():
        for record in page['changes']:
            if record['lifecycle'] == 'delete':
                assert record['projection'] is None
                assert record['projection_hash'] is None, f'{where}: 删除记录没有投影 hash'
                assert record['tombstone']['committed_seq'] == record['seq'], where
                continue
            assert record['projection'] is not None, f'{where}: 内联变化样例应带投影'
            assert record['projection']['entity_type'] == record['entity_type'], \
                f'{where}: 外层 entity_type 必须与 projection.entity_type 一致'
            assert record['projection_hash'] == sha256(record['projection']), \
                f'{where}: projection_hash 必须由投影重算'
            checked += 1
    assert checked >= 5, f'应覆盖足够的内联变化记录，实际 {checked}'


def test_nine_projection_classes_are_strict():
    """九类 wire 投影各一个严格合法样例，含严格 answer 分支与真实 candidate invalidated。"""
    page = FIXTURES['cases']['nine_class_snapshot_page']['response']
    items = page['items']
    assert sorted(item['entity_type'] for item in items) == sorted(SCHEMAS['EntityType']['enum'])
    assert page['complete'] is True and page['next_cursor'] is None
    assert page['page_bytes'] == len(canon(items).encode('utf-8'))
    for item in items:
        assert_valid(item, 'SnapshotItem', path=f'nine_class.{item["entity_type"]}')
        assert item['projection'] is not None
        assert item['projection']['entity_type'] == item['entity_type']
        assert item['projection_hash'] == sha256(item['projection'])
        assert item['tombstone'] is None
        if item['detail_ref'] is not None:
            assert item['detail_bytes'] > 0
        assert not detail_identity_violations(item, detail=_detail_for_item(item)), item['entity_type']
    answer_item = next(item for item in items if item['entity_type'] == 'judgment_answer')
    answer = answer_item['projection']
    assert answer['answer_version'] == 1
    assert answer['state'] == 'active' and answer['answer_ref'] == answer_item['detail_ref']
    assert answer['case_id'] == 'case-2026-10-16-9f2c' and answer['expected_case_version'] == 3
    candidate_item = next(item for item in items if item['entity_type'] == 'candidate')
    candidate = candidate_item['projection']
    assert candidate['state'] == 'invalidated', 'candidate 的来源失效必须用真实 invalidated'
    assert candidate['item_ref'] is None
    # 同一失效也经增量传播：invalidate 变化不伪装 rejected，版本字段保持精确映射。
    changes = FIXTURES['cases']['catch_up_cursor_window']
    invalidate_step = next(step for step in changes['steps']
                           if step['name'] == 'changes_next_window_from_checkpoint')
    invalidate = next(change for change in invalidate_step['response']['changes']
                      if change['entity_type'] == 'candidate')
    assert invalidate['lifecycle'] == 'invalidate'
    assert invalidate['projection'] == candidate
    assert invalidate['projection_hash'] == candidate_item['projection_hash']
    assert invalidate['entity_version'] == candidate['candidate_version']
    assert invalidate['projection']['state'] != 'rejected'


def _answer_detail_value(step):
    chunk_limit = SCHEMAS['CapabilitiesLimits']['properties']['detail_chunk_max_bytes']['const']
    return json.loads(rebuild_bytes_detail([step['response']], chunk_limit).decode('utf-8'))


def _case_detail_value():
    chunk_limit = SCHEMAS['CapabilitiesLimits']['properties']['detail_chunk_max_bytes']['const']
    recipe = FIXTURES['cases']['detail_over_512kib']['recipe']
    return json.loads(
        rebuild_bytes_detail(bytes_pages_from_recipe(recipe, chunk_limit), chunk_limit).decode('utf-8'))


def test_judgment_answer_typed_detail_actions():
    """五种 typed 回答动作：详情元数据 + 直接复用冻结 AnswerRequest.answer 的 answer 子值。"""
    steps = FIXTURES['cases']['judgment_answer_details']['steps']
    actions = []
    for step in steps:
        chunk = step['response']
        assert_valid(chunk, 'DetailChunk', path=step['name'])
        assert chunk['entity_type'] == 'judgment_answer'
        value = _answer_detail_value(step)
        assert_valid(value, 'JudgmentAnswerDetail', path=step['name'])
        assert set(value) == {'entity_type', 'answer_id', 'answer_version', 'created_at', 'case_id', 'answer'}, \
            '详情只带小的实体/时间元数据 + answer 子值，不造第二套扁平动作模型'
        assert chunk['entity_id'] == value['answer_id']
        assert chunk['detail_ref'] == 'det-' + value['answer_id']
        assert value['answer_version'] == 1, 'answer 行不可变，业务 answer_version 固定 1'
        assert value['created_at'], '作答时间必须保留'
        assert value['case_id'] == 'case-2026-10-16-9f2c'
        # answer 子值直接交给真实冻结模型，而不是让本契约重新解释动作。
        request = AnswerRequest.model_validate({'answer': value['answer']})
        typed = request.answer
        assert typed.expected_case_version == 3
        assert (typed.question_id, typed.question_version, typed.options_version) == ('endorsed', 3, 3)
        actions.append(typed.action)
        if typed.action == 'select':
            assert typed.option_id and not hasattr(typed, 'free_text')
        elif typed.action in {'skip', 'uncertain', 'need_more_information'}:
            assert not hasattr(typed, 'option_id') and not hasattr(typed, 'free_text')
        else:
            assert typed.action == 'clarify'
            assert typed.free_text.strip() and not hasattr(typed, 'option_id')
        assert 'metadata' not in canon(value), '内部 T13 metadata 不是 wire payload'
    assert actions == ['select', 'skip', 'uncertain', 'need_more_information', 'clarify']

    # 真实模型负例：空白 free_text、错字段、额外字段。（计划 404/缺方法不当业务负控）
    clarify = _answer_detail_value(steps[4])['answer']
    with pytest.raises(ValidationError):
        AnswerRequest.model_validate({'answer': {**clarify, 'free_text': ' '}})
    with pytest.raises(ValidationError):
        AnswerRequest.model_validate({'answer': {**clarify, 'option_id': 'opt-004'}})
    with pytest.raises(ValidationError):
        AnswerRequest.model_validate({'answer': {**clarify, 'comment': 'x'}})
    select = _answer_detail_value(steps[0])['answer']
    with pytest.raises(ValidationError):
        AnswerRequest.model_validate({'answer': {**select, 'free_text': 'x'}})
    with pytest.raises(ValidationError):
        AnswerRequest.model_validate({'answer': {k: v for k, v in select.items() if k != 'option_id'}})


def _all_detail_pairs():
    """外部 (entity_type, value) 对；judgment_case 本体没有 entity_type，不靠值自证。"""
    pairs = [(entry['detail_type'], entry['value'])
             for entry in FIXTURES['cases']['entity_detail_values']['details']]
    pairs.extend(('judgment_answer', _answer_detail_value(step))
                 for step in FIXTURES['cases']['judgment_answer_details']['steps'])
    pairs.append(('judgment_case', _case_detail_value()))
    return pairs


def test_entity_detail_union_covers_nine_classes():
    """EntityDetail 联合覆盖九类实体：外部 (entity_type, value) 对分派 + 案例本体配方。"""
    pairs = _all_detail_pairs()
    assert {entity_type for entity_type, _ in pairs} == set(SCHEMAS['EntityType']['enum'])
    by_type = {}
    for entity_type, value in pairs:
        assert_valid(value, 'EntityDetail', path=entity_type)
        if entity_type == 'judgment_case':
            assert 'entity_type' not in value, '案例本体没有 entity_type，必须按外部类型分派'
            JudgmentCase.model_validate(value)
        else:
            assert_valid(value, DETAIL_SCHEMAS[entity_type], path=entity_type)
            assert value['entity_type'] == entity_type
            by_type.setdefault(entity_type, value)
    by_type['judgment_answer'] = _answer_detail_value(
        FIXTURES['cases']['judgment_answer_details']['steps'][0])
    projections = {item['entity_type']: item['projection']
                   for item in FIXTURES['cases']['nine_class_snapshot_page']['response']['items']}
    assert by_type['revision']['body_hash'] == projections['revision']['body_hash']
    assert by_type['revision']['revision_no'] == projections['revision']['revision_no']
    assert by_type['revision']['revision_id'] and by_type['revision']['diary_id']
    assert by_type['revision']['submitted_at'], '固定 revision_id/父日记/提交时间必须可读'
    assert by_type['revision']['revision_spans'] and by_type['revision']['segments'], \
        'revision 的 span/segment 来源必须固定在同一个 revision_id'
    revision_detail = by_type['revision']
    revision_body = revision_detail['body']
    assert len(revision_detail['segments']) >= 2, '正例至少两片段，不能让单一全文片段掩盖口径'
    first_segment = revision_detail['segments'][0]
    assert (first_segment['range_start'], first_segment['range_end']) != (0, len(revision_body)), \
        '首片段不得覆盖全文，否则整篇 hash 与切片 hash 无法区分'
    # span/segment 的切片口径由 test_revision_segments_bind_body_slices 逐片段核对。
    assert not revision_slice_violations(revision_detail), revision_slice_violations(revision_detail)
    assert not detail_identity_violations(
        next(item for item in FIXTURES['cases']['nine_class_snapshot_page']['response']['items']
             if item['entity_type'] == 'revision'), detail=revision_detail)
    for item in FIXTURES['cases']['nine_class_snapshot_page']['response']['items']:
        detail = _detail_for_item(item)
        if detail is not None:
            assert item['detail_bytes'] == len(canon(detail).encode('utf-8')), \
                f'{item["entity_type"]}: detail_bytes 必须是该固定版本详情值的 canonical 字节数'
    # 旧草稿 device_id 的现存空串/null/值语义都要保留，不编造来源。
    for device_id in ('', None, 'dev-pixel-7a'):
        assert_valid(dict(by_type['draft'], device_id=device_id), 'DraftDetail', path=f'device_id_{device_id!r}')
    assert by_type['draft']['draft_version'] == projections['draft']['draft_version']
    assert by_type['personal_item']['item_version'] == projections['personal_item']['item_version']
    assert by_type['question']['question_version'] == projections['question']['question_version']
    assert by_type['question']['status'] == projections['question']['state']
    assert by_type['candidate']['candidate_version'] == projections['candidate']['candidate_version']
    assert by_type['export_file']['export_id'] == projections['export_file']['export_id']
    assert by_type['diary']['diary_version'] == projections['diary']['diary_version']
    # 详情分支按 DetailChunk.entity_type 严格分派，错标必须拒绝。
    mismatched = dict(by_type['draft'], entity_type='diary')
    assert_invalid(mismatched, 'EntityDetail', path='detail_tag_mismatch')
    assert_invalid(dict(by_type['revision'], entity_type='diary'), 'DiaryDetail', path='revision_as_diary')
    # judgment_case 详情是 payload 本体：带 entity_type 的对象不能冒充。
    with_entity_type = dict(_case_detail_value(), entity_type='judgment_case')
    assert_invalid(with_entity_type, 'EntityDetail', path='case_detail_with_entity_type')
    assert SCHEMAS['JudgmentCaseDetail']['$ref'] == 'judgment-v1.openapi.json#/components/schemas/JudgmentCase'
    detail_path = OPENAPI['paths']['/api/mobile-sync/details/{ref}']['get']
    assert detail_path['x-pensieve-detail-value-schema'] == '#/components/schemas/EntityDetail'


def test_revision_segments_bind_body_slices():
    """RevisionDetail.segments[].content_hash 是同一固定正文 code point 切片的完整
    SHA256（server/judgments/repository.py map_segment: sha256(raw_text[start:end])），
    不是整篇 body hash；body_hash 另验，span.text 也绑定同一切片。"""
    revision_item = next(
        item for item in FIXTURES['cases']['nine_class_snapshot_page']['response']['items']
        if item['entity_type'] == 'revision')
    details = [
        next(entry['value'] for entry in FIXTURES['cases']['entity_detail_values']['details']
             if entry['detail_type'] == 'revision'),
        FIXTURES['cases']['version_and_projection_invariants'][
            'revision_new_id_outer_version_one']['detail'],
    ]
    for detail in details:
        body = detail['body']
        assert not revision_slice_violations(detail), revision_slice_violations(detail)
        assert detail['body_hash'] == sha256(body), '整篇正文仍用 body_hash 独立核对'
        for span in detail['revision_spans']:
            assert span['text'] == body[span['range_start']:span['range_end']]
        for segment in detail['segments']:
            assert segment['content_hash'] == \
                sha256(body[segment['range_start']:segment['range_end']])

    primary = details[0]
    body = primary['body']
    segments = primary['segments']
    assert len(segments) >= 2, '正例至少两片段'
    assert (segments[0]['range_start'], segments[0]['range_end']) != (0, len(body)), \
        '首片段不得覆盖全文，否则整篇 hash 与切片 hash 无法区分'
    assert segments[0]['range_end'] < len(body)
    assert all(segment['content_hash'] != sha256(body) for segment in segments), \
        '片段 hash 不是整篇 body hash'
    assert not detail_identity_violations(revision_item, detail=primary)

    # 负控都是 Schema 合法值：整篇 hash 冒充分片 hash、换区间不换 hash、span.text
    # 漂移、区间越过正文，都必须由同一共享 helper 拒绝。
    whole_body_caliber = json.loads(json.dumps(primary))
    whole_body_caliber['segments'][0]['content_hash'] = sha256(body)
    assert_valid(whole_body_caliber, 'RevisionDetail', path='segment_whole_body_hash')
    assert any('sha256(body[range_start:range_end])' in item
               for item in revision_slice_violations(whole_body_caliber)), \
        '整篇 hash 冒充首片段 hash 是错误口径'
    assert any('sha256(body[range_start:range_end])' in item
               for item in detail_identity_violations(revision_item, detail=whole_body_caliber))
    shifted_range = json.loads(json.dumps(primary))
    shifted_range['segments'][0].update(range_start=1, range_end=3)
    assert_valid(shifted_range, 'RevisionDetail', path='segment_shifted_range')
    assert any('segments[0].content_hash' in item
               for item in revision_slice_violations(shifted_range))
    drifted_text = json.loads(json.dumps(primary))
    drifted_text['revision_spans'][0]['text'] = body[2:5]
    assert_valid(drifted_text, 'RevisionDetail', path='span_text_drift')
    assert any('revision_spans[0].text' in item
               for item in revision_slice_violations(drifted_text))
    out_of_body = json.loads(json.dumps(primary))
    out_of_body['segments'][1].update(range_start=len(body), range_end=len(body) + 1)
    assert_valid(out_of_body, 'RevisionDetail', path='segment_range_outside_body')
    assert any('range outside the fixed body' in item
               for item in revision_slice_violations(out_of_body))


def _reachability_samples():
    return {
        (sample['entity_type'], sample['entity_id'], sample['entity_version'], sample['detail_ref']): sample
        for sample in FIXTURES['cases']['detail_reachability']['samples']
    }


def test_detail_reachability_requires_fixed_version_detail():
    """diary/draft 正文与 device_id 只在详情：成功页/变化必须带固定版本 detail_ref。"""
    samples = _reachability_samples()
    checked = 0
    for where, page in iter_snapshot_pages():
        if FIXTURES['cases'][where.split('.')[0]].get('expect') == 'rejected':
            continue
        for item in page['items']:
            assert not detail_identity_violations(item, page_high_water=page['high_water']), where
            if item['lifecycle'] != 'active':
                continue
            key = (item['entity_type'], item['entity_id'], item['entity_version'], item['detail_ref'])
            long_case = FIXTURES['cases']['long_draft_out_of_line']
            if item['detail_ref'] == long_case['recipe']['detail_ref']:
                # 超 64 KiB 长草稿的固定版本详情由同一配方生成（不重复塞入 fixture）。
                recipe = long_case['recipe']
                long_detail = {
                    'entity_type': 'draft',
                    'draft_version': recipe['draft_version'],
                    'body': recipe['body_segment'] * recipe['repeat'],
                    'accepted_spans': [recipe['accepted_span']],
                    'device_id': recipe['device_id'],
                }
                assert item['detail_bytes'] == len(canon(long_detail).encode('utf-8')), where
                checked += 1
                continue
            if item['entity_type'] in {'diary', 'draft'}:
                assert key in samples, f'{where}: {item["entity_type"]} 缺少固定版本详情样例 {key}'
                assert item['detail_bytes'] == len(canon(samples[key]['detail']).encode('utf-8')), where
                checked += 1
            elif item['entity_type'] == 'candidate' \
                    and item['projection']['state'] in CANDIDATE_LIVE_STATES:
                assert key in samples, f'{where}: 尚有效 candidate 必须用自己的详情，不能用 item_ref'
                checked += 1
    for where, page in iter_change_pages():
        for change in page['changes']:
            assert not detail_identity_violations(change)
            if change['lifecycle'] != 'upsert':
                continue
            key = (change['entity_type'], change['entity_id'], change['entity_version'], change['detail_ref'])
            if change['entity_type'] in {'diary', 'draft'}:
                assert key in samples, f'{where}: {change["entity_type"]} 变化缺固定版本详情 {key}'
                checked += 1
            elif change['entity_type'] == 'candidate' \
                    and change['projection']['state'] in CANDIDATE_LIVE_STATES:
                assert key in samples, f'{where}: 尚有效 candidate 变化必须用自己的详情'
                checked += 1
    assert checked >= 8, f'应覆盖全部需要正文的 active 项，实际 {checked}'

    # candidate 的真实状态集合来自 server/sync/schema.py；外层 active/upsert 不是业务状态。
    assert set(SCHEMAS['CandidateProjection']['properties']['state']['enum']) == set(CANDIDATE_STATES)
    assert set(CANDIDATE_LIVE_STATES) == set(CANDIDATE_STATES) - {'invalidated'}
    candidate_sample = next(sample for sample in samples.values()
                            if sample['entity_type'] == 'candidate')
    candidate_detail = candidate_sample['detail']
    candidate_detail_bytes = len(canon(candidate_detail).encode('utf-8'))

    def candidate_item(state, item_ref, detail_ref='det-cand-7b3d', detail_bytes=candidate_detail_bytes):
        projection = {'entity_type': 'candidate', 'candidate_version': 3,
                      'state': state, 'item_ref': item_ref}
        return {'entity_type': 'candidate', 'entity_id': 'cand-7b3d', 'entity_version': 3,
                'lifecycle': 'active', 'projection': projection,
                'projection_hash': sha256(projection), 'tombstone': None,
                'detail_ref': detail_ref, 'detail_bytes': detail_bytes}

    # 尚有效 candidate（accepted+item_ref / proposed+null）必须用自己的固定版本详情，
    # item_ref 只是确认后的条目引用，不是 candidate 自身详情。
    for state, item_ref in [('accepted', 'item-5e1a'), ('proposed', None),
                            ('ready_for_review', None), ('rejected', None)]:
        candidate = candidate_item(state, item_ref)
        assert_valid(candidate, 'SnapshotItem', path=f'candidate_{state}')
        assert not detail_identity_violations(candidate, detail=candidate_detail), state
        assert not projection_hash_violations(candidate, candidate_detail,
                                             {'state': state, 'item_ref': item_ref}), state
    missing_own_detail = candidate_item('proposed', None, detail_ref=None, detail_bytes=0)
    assert_invalid(missing_own_detail, 'SnapshotItem', path='candidate_live_without_own_detail')
    assert any('candidate' in item for item in detail_identity_violations(missing_own_detail))
    by_item_ref = candidate_item('accepted', 'item-5e1a', detail_ref='item-5e1a', detail_bytes=1)
    assert_valid(by_item_ref, 'SnapshotItem', path='candidate_detail_ref_is_item_ref')
    assert any('item_ref' in item for item in detail_identity_violations(by_item_ref)), \
        '尚有效 candidate 不能用确认后的 item_ref 代替自身详情'
    # 伪 active 不是 candidate 状态：机器契约与纯不变量都必须拒绝。
    assert_invalid({'entity_type': 'candidate', 'candidate_version': 3,
                    'state': 'active', 'item_ref': None}, 'CandidateProjection',
                   path='candidate_fake_active')
    assert_invalid(candidate_item('active', None), 'SnapshotItem', path='candidate_fake_active_item')

    # invalidated answer 不得经外层 detail_ref 继续发布旧回答。
    identity = FIXTURES['cases']['identity_invariants']
    invalidated = identity['invalidated_answer_item']
    assert_valid(invalidated, 'SnapshotItem')
    assert not detail_identity_violations(invalidated)
    leaked = dict(json.loads(json.dumps(invalidated)), detail_ref='det-answer-2f4c9a1b6d3e')
    assert_invalid(leaked, 'SnapshotItem', path='invalidated_answer_with_detail')
    assert detail_identity_violations(leaked)

    # 外层/详情身份错配（两个各自合法的 payload/envelope）。
    answer_item = next(item for item in FIXTURES['cases']['nine_class_snapshot_page']['response']['items']
                       if item['entity_type'] == 'judgment_answer')
    select_chunk = FIXTURES['cases']['judgment_answer_details']['steps'][0]['response']
    assert not detail_identity_violations(answer_item, chunk=select_chunk)
    assert detail_identity_violations(answer_item, chunk=identity['mismatched_answer_chunk'])
    # 墓碑身份错配。
    tombstone_change = identity['tombstone_mismatch']
    assert detail_identity_violations(tombstone_change)


def test_diary_detail_accepts_capture_limit_without_truncation():
    """DiaryDetail 必须接受现有 capture 的 50,000 CP 正文（旧 20,000 不能截断），超限才拒绝。"""
    sample = _reachability_samples()[('diary', 'd-2026-10-16', 4, 'det-diary-2026-10-16-v4')]['detail']
    for size in (20_000, 20_001, 50_000):
        body = ('字' * size)
        request = CaptureRequest.model_validate({
            'body': body, 'capture_mode': 'freeform', 'expected_version': 0,
            'idempotency_key': f'cap-limit-{size}', 'accepted_spans': [],
        })
        assert len(request.body) == size
        value = dict(sample, body=body)
        assert_valid(value, 'DiaryDetail', path=f'diary_body_{size}')
    with pytest.raises(ValidationError):
        CaptureRequest.model_validate({
            'body': '字' * 50_001, 'capture_mode': 'freeform', 'expected_version': 0,
            'idempotency_key': 'cap-limit-over', 'accepted_spans': [],
        })
    assert_invalid(dict(sample, body='字' * 50_001), 'DiaryDetail', path='diary_body_over')


def test_personal_item_detail_matches_real_business_functions():
    """personal content_hash 是真实 16 hex 业务值；payload/display_text 用真实函数核对。"""
    detail = next(entry['value'] for entry in FIXTURES['cases']['entity_detail_values']['details']
                  if entry['detail_type'] == 'personal_item')
    assert detail['kind'] == 'preference'
    validate_payload(detail['kind'], detail['payload'])
    assert detail['payload']['topic'] and detail['payload']['preferred'], 'preference 必须含真实 topic/preferred'
    assert detail['content_hash'] == personal_content_hash(detail['payload'])
    assert re.fullmatch(r'(?:[0-9a-f]{16}|[0-9a-f]{64})', detail['content_hash'])
    assert len(detail['content_hash']) == 16
    assert detail['display_text'] == _default_display(detail['kind'], detail['payload']), \
        'display_text 必须来自已定义的业务映射，不能拿 statement 冒充'
    assert 'statement' not in detail
    assert detail['source']['revision_id'], '来源 revision_id 不能丢'
    assert detail['evidence'] and all(
        {'block', 'quote', 'span'} <= set(item) for item in detail['evidence']), 'evidence 保留 block/quote/span 形状'
    assert detail['lineage']['supersedes_id'] is not None or detail['item_version'] == 2, \
        '更正关系字段必须如实记录（可为 null）'
    # 用户可见的时间/精度/不确定原因不能被四字段 lineage 丢掉（server/db.py 存入 lineage_json）。
    for key in ('occurred_at', 'time_precision', 'uncertainty_reasons'):
        assert key in detail, f'{key} 是用户可见字段，不能丢'
    assert detail['occurred_at'] is not None and detail['time_precision'] in TIME_PRECISIONS
    assert isinstance(detail['uncertainty_reasons'], list)
    # status 枚举就是真实 REVIEW_STATUSES，而不是手抄子集。
    assert set(SCHEMAS['PersonalItemDetail']['properties']['status']['enum']) == REVIEW_STATUSES
    assert detail['status'] in REVIEW_STATUSES


def test_personal_import_without_local_source_is_representable():
    """导入存量：validate_dataset_item 允许缺 source/display_text/statement_type；
    imports apply 把缺本地来源的行保留可见、记为 source_stale 且不可导出。"""
    entry = next(entry for entry in FIXTURES['cases']['entity_detail_variants']['details']
                 if entry.get('name') == 'imported_item_without_source')
    detail = entry['value']
    assert_valid(detail, 'EntityDetail', path='imported_item_without_source')
    assert 'source' not in detail and 'display_text' not in detail and 'statement_type' not in detail, \
        '缺失语义必须保留，不编造来源/展示文本/类别'
    assert detail['status'] in REVIEW_STATUSES and detail['status'] == 'source_stale'
    assert detail['export_eligible'] is False, '缺本地来源的导入行不可导出'
    assert detail['uncertainty_reasons'] == ['no_local_source']
    assert detail['occurred_at'] is None and detail['time_precision'] is None

    # 真实 validator 接受同形状的合成导入行（导出行常省字段）。
    row = {
        'schema_version': 'personal-dataset/1',
        'id': 'item-import-2f4c',
        'logical_id': detail['logical_id'],
        'owner_id': 'pensieve',
        'item_version': detail['item_version'],
        'kind': detail['kind'],
        'payload': detail['payload'],
        'evidence': detail['evidence'],
        'review_status': 'approved',
        'occurred_at': detail['occurred_at'],
        'time_precision': detail['time_precision'],
        'uncertainty_reasons': detail['uncertainty_reasons'],
    }
    validated = validate_dataset_item(row)
    assert validated['content_hash'] == personal_content_hash(detail['payload']) == detail['content_hash']
    assert 'source' not in validated and 'display_text' not in validated and 'statement_type' not in validated
    # server/plugins/imports.py:190-195：缺本地来源仍可见，但 status/source_stale 且资格为假。
    source = validated.get('source') or {}
    current = bool(source.get('revision_id'))
    assert current is False
    assert detail['status'] == 'source_stale'
    assert detail['export_eligible'] == bool(current and validated.get('export_eligible'))
    # 显式 null 与缺席都保留；wire 不收紧既有导入接口。
    assert_valid(dict(detail, source=None), 'EntityDetail', path='imported_source_null')
    assert_valid(dict(detail, display_text=None, statement_type=None), 'EntityDetail',
                 path='imported_null_display_and_statement')
    assert_valid(dict(detail, source={'revision_id': None}), 'EntityDetail',
                 path='imported_source_without_revision')


def question_task(type_, phase):
    """真实 type→judgment task 映射：只有 decision_review 的 phase 对应冻结 Task。"""
    if type_ != 'decision_review':
        return None
    if phase is None:
        return None
    return QUESTION_TASK_BY_PHASE[phase]


def _export_variant_details():
    entries = [entry for entry in FIXTURES['cases']['entity_detail_values']['details']
               if entry['detail_type'] == 'export_file']
    entries.extend(entry for entry in FIXTURES['cases']['entity_detail_variants']['details']
                   if entry['detail_type'] == 'export_file')
    return entries


def export_domain_violations(detail):
    """同一导出域的 kind/format/recipe/manifest/files/download 绑定。

    这些是跨字段事实（JSON Schema 不能比较两个字段），所以由共享纯不变量检查：
    错误域（judgment 分区 vs personal train/val/test）、清单配方/格式不一致、
    下载入口 ID 不一致、成员 hash 充当整包 hash 都必须被发现，而不是只对自己的
    fixture 重复检查 truthy。
    """
    violations = []
    manifest = detail.get('manifest') or {}
    recipe = detail.get('recipe_version') or ''
    fmt = detail.get('format') or ''
    export_id = detail.get('export_id')
    if manifest.get('recipe_version') != recipe:
        violations.append('manifest.recipe_version != detail.recipe_version')
    if manifest.get('format') != fmt:
        violations.append('manifest.format != detail.format')
    names = [item['name'] for item in detail.get('files') or []]
    if len(names) != len(set(names)):
        violations.append('duplicate file names')
    hashes = manifest.get('file_hashes') or {}
    if set(hashes) != set(names):
        violations.append('manifest.file_hashes keys != files names')
    for item in detail.get('files') or []:
        if hashes.get(item['name']) != item['content_hash']:
            violations.append(f'file {item["name"]} hash != manifest hash')
    member_hashes = {member.get('content_hash') for member in manifest.get('members') or []}
    if detail.get('package_content_hash') is not None and detail['package_content_hash'] in member_hashes:
        violations.append('package hash must not be a member hash')
    kind = detail.get('kind')
    if kind == 'judgment_package':
        if not recipe.startswith('judgment-export/'):
            violations.append('judgment package needs a judgment-export/ recipe')
        if fmt not in {'pensieve-judgment/1', 'decision-v2', 'agentjev'}:
            violations.append('unknown judgment package format')
        expected = {partition + '.jsonl' for partition in JUDGMENT_PARTITIONS}
        if set(names) != expected or set(hashes) != expected:
            violations.append(
                'judgment build always writes one file per partition (train/dev/calibration/test), even when empty')
        partitions = set(JUDGMENT_PARTITIONS)
        if any(member.get('partition') not in partitions
               for member in manifest.get('members') or []):
            violations.append('judgment member partition is not a judgment partition')
        if not manifest.get('membership_hash'):
            violations.append('judgment manifest needs membership_hash')
        if detail.get('download_ref') != f'/api/dataset-exports/{export_id}/download':
            violations.append('judgment download entry is /api/dataset-exports/{id}/download')
    elif kind == 'personal_data':
        if not recipe.startswith('export-v2:'):
            violations.append('personal export needs an export-v2: recipe')
        if recipe != f'export-v2:{fmt}':
            violations.append('personal recipe_version must be export-v2:<format>')
        if fmt not in PERSONAL_EXPORT_FORMATS:
            violations.append(
                'unknown personal export format: only personal-jsonl/fact-qa-jsonl/decision-v2 exist')
        splits = set(manifest.get('splits') or {})
        refs = manifest.get('split_item_refs')
        if not isinstance(refs, dict):
            violations.append('personal manifest must record split_item_refs')
            ref_names = set()
        else:
            ref_names = set(refs)
        if splits - PERSONAL_PARTITIONS:
            violations.append('personal splits must be train/val/test, never judgment partitions')
        if fmt == EXPORT_FORMAT_DECISION_V2:
            expected = {'decision_v2.jsonl'}
            if splits != {'train'}:
                violations.append('decision-v2 personal recipe only has the train partition')
            if ref_names != {'train'}:
                violations.append('decision-v2 split_item_refs only has the train partition')
        else:
            expected = {f'{name}.jsonl' for name in PERSONAL_PARTITIONS}
            if splits != PERSONAL_PARTITIONS:
                violations.append(
                    'personal-jsonl/fact-qa-jsonl always write train/val/test, even when empty')
            if ref_names != PERSONAL_PARTITIONS:
                violations.append('personal split_item_refs must keep the frozen train/val/test')
        if set(names) != expected:
            violations.append('personal files must match the frozen splits')
        if set(hashes) != expected:
            violations.append('personal file_hashes must cover exactly the frozen files')
        if detail.get('download_ref') != f'/api/datasets/exports/{export_id}':
            violations.append('personal download entry is /api/datasets/exports/{id}')
    else:
        violations.append('no real server_backup export is fabricated here')
    return violations


def _personal_export_items():
    """真实 dataset_items 行为形状的合成条目，交给 server/datasets/export.py 的 build_export。

    必须带真实发生/记录时间：`to_personal_record` 把 `occurred_at` 与
    `created_at or recorded_at` 写进导出行，缺了它们真实输出就不等于 fixture（先前的
    705 B vs 751 B 差异）。这两个值是业务数据，不是可以扔掉的时钟。
    """
    payload = {'topic': '记录顺序', 'preferred': '先写事实再写感受'}
    return [{
        'schema_version': 'personal-dataset/1',
        'id': 'item-5e1a',
        'logical_id': 'preference-cand-7b3d',
        'owner_id': 'pensieve',
        'item_version': 2,
        'kind': 'preference',
        'payload': payload,
        'display_text': _default_display('preference', payload),
        'statement_type': 'endorsed_preference',
        'status': 'approved',
        'review_status': 'approved',
        'evidence': [{'block': '内容', 'quote': '今天的记录', 'span': [0, 5]}],
        'source': {'revision_id': 'rev-2026-10-16-2', 'diary_id': 'd-2026-10-16',
                   'diary_date': '2026-10-16', 'answer_id': None},
        'content_hash': personal_content_hash(payload),
        'memory_eligible': True,
        'export_eligible': True,
        'occurred_at': '2026-10-16T20:30:00+08:00',
        'created_at': '2026-10-16T21:05:00+08:00',
    }]


def test_question_detail_keeps_type_phase_and_legacy_answers():
    detail = next(value for entry in FIXTURES['cases']['entity_detail_values']['details']
                  if entry['detail_type'] == 'question' for value in [entry['value']])
    assert_valid(detail, 'QuestionDetail', path='question_detail')
    assert detail['type'] in REAL_QUESTION_TYPES
    assert detail['status'] in REAL_QUESTION_STATUSES
    assert detail['status'] == 'answered', 'insert_answer 会登记 question 变化（同事务）'
    assert detail['metadata']['phase'] in {None, 'observed_action', 'endorsed_preference'}
    assert detail['task'] == question_task(detail['type'], detail['metadata']['phase'])
    assert detail['task'] == 'predict_observed_action'
    assert detail['answers'], '同版本旧 answers_v2/raw_response 必须保留'
    for answer in detail['answers']:
        assert answer['answer_id'] and answer['created_at']
        assert isinstance(answer['raw_response'], str) and answer['raw_response'].strip(), \
            '旧 raw_response 原样保留，不重新解释'
    # 真实路由 server/plugins/review.py:542-545 要求 response 属于该题 options 并
    # 原样 insert_answer：真实选项原文必须是合法正例，不能规定所有旧回答都是 JSON。
    options = detail['options']
    chosen = [answer['raw_response'] for answer in detail['answers']
              if answer['raw_response'] in options]
    assert chosen, '至少一条旧回答是该题真实选项原文（原样往返）'
    assert chosen[0] == '先写记录'
    assert not re.fullmatch(r'\{.*\}', chosen[0]), '选项原文不得被强制成 JSON 动作对象'
    # 历史 JSON 字符串仍可存在，但只是历史行，不是所有旧回答的格式要求。
    historical = [answer['raw_response'] for answer in detail['answers']
                  if answer['raw_response'] not in options]
    assert historical and all(raw.startswith('{') for raw in historical)
    # 映射错配必须被纯不变量发现。
    wrong = dict(detail, task='predict_endorsed_action')
    assert wrong['task'] != question_task(wrong['type'], wrong['metadata']['phase'])


def test_export_detail_uses_one_real_export_domain():
    """三个真实个人导出 format 与 judgment 训练包各自自洽：personal-jsonl/
    fact-qa-jsonl 的 train/val/test 三文件、decision-v2 单文件；不把成员 hash
    当整包 hash、不伪造 server_backup。"""
    entries = _export_variant_details()
    details = [entry['value'] for entry in entries]
    assert len(details) == 4, \
        '应覆盖 judgment_package 与 personal-jsonl/fact-qa-jsonl/decision-v2 三个真实个人导出 format'
    for detail in details:
        assert_valid(detail, 'ExportFileDetail', path=detail['export_id'])
        assert not export_domain_violations(detail), (detail['kind'], detail['format'],
                                                     export_domain_violations(detail))
        assert detail['kind'] != 'server_backup', '没有真实备份注册时不得凭空登记 server_backup'

    # judgment 训练包：真实 server/judgments/exports.py build 总是写四个分区文件，空分区也有空文件与 hash。
    judgment = next(detail for detail in details if detail['kind'] == 'judgment_package')
    assert judgment['recipe_version'] == JUDGMENT_RECIPE
    assert judgment['format'] in {'pensieve-judgment/1', 'decision-v2', 'agentjev'}
    assert judgment['manifest']['adapter_version'] == JUDGMENT_ADAPTER
    judgment_files = {item['name'] for item in judgment['files']}
    assert judgment_files == {partition + '.jsonl' for partition in JUDGMENT_PARTITIONS}
    assert set(judgment['manifest']['file_hashes']) == judgment_files
    assert judgment['manifest']['members'], '训练包必须保留冻结成员'
    assert all(member['partition'] in set(JUDGMENT_PARTITIONS)
               for member in judgment['manifest']['members'])
    for item in judgment['files']:
        if item['byte_size'] == 0:
            assert item['content_hash'] == sha256(b''), '空分区也是真实空文件，hash 不是占位值'
    assert judgment['download_ref'] == f"/api/dataset-exports/{judgment['export_id']}/download"

    # personal 导出按真实三个 format 分派：personal-jsonl 与 fact-qa-jsonl 总是
    # train/val/test 三文件（空分区也有 0 字节文件并记账），decision-v2 才是单 train/单文件。
    items = _personal_export_items()
    for fmt in (EXPORT_FORMAT_PERSONAL, EXPORT_FORMAT_QA, EXPORT_FORMAT_DECISION_V2):
        result = build_export(items, fmt=fmt)
        detail = next(detail for detail in details
                      if detail['kind'] == 'personal_data' and detail['format'] == fmt)
        stored = next(entry['file_contents'] for entry in entries
                      if entry.get('value') is detail)
        expected_names = {'decision_v2.jsonl'} if fmt == EXPORT_FORMAT_DECISION_V2 \
            else {f'{partition}.jsonl' for partition in PERSONAL_PARTITIONS}
        assert set(result['files']) == set(stored) == expected_names, fmt
        # 同一合成输入的真实输出必须与 fixture 逐文件 bytes/hash/UTF-8 size 相等；
        # “调用过真实函数”或只比较文件名不算对账。
        for name, content in result['files'].items():
            assert stored[name] == content, f'{fmt}: fixture 与真实 build_export 的 {name} 字节不同'
            declared = next(item for item in detail['files'] if item['name'] == name)
            assert declared['byte_size'] == len(content.encode('utf-8'))
            assert declared['byte_size'] == len(stored[name].encode('utf-8'))
            assert declared['content_hash'] == sha256(content) == sha256(stored[name])
            assert result['manifest']['file_hashes'][name] == sha256(content)
        # manifest 只有 created_at（真实 now_iso 时钟）与导出 ID（真实 uuid）是动态的。
        real_manifest = {key: value for key, value in result['manifest'].items()
                         if key != 'created_at'}
        frozen_manifest = {key: value for key, value in detail['manifest'].items()
                           if key != 'created_at'}
        assert real_manifest == frozen_manifest, f'{fmt}: manifest 冻结字段与真实输出不一致'
        for key in ('splits', 'split_item_refs', 'items', 'source_groups', 'file_hashes',
                    'item_count', 'excluded_count', 'output_rows', 'recipe_skipped'):
            assert detail['manifest'][key] == result['manifest'][key], f'{fmt}: manifest.{key}'
        assert detail['format'] == result['format'] == fmt
        assert detail['recipe_version'] == result['manifest']['recipe_version'] == f'export-v2:{fmt}'
        assert detail['download_ref'] == f"/api/datasets/exports/{detail['export_id']}"
        assert re.fullmatch(r'exp-[0-9a-f]{12}', result['id']), '真实 build_export 的导出 ID 是动态 uuid'
        if fmt == EXPORT_FORMAT_DECISION_V2:
            assert detail['manifest']['splits'] == result['manifest']['splits'] == {'train': 1}
            assert set(detail['manifest']['split_item_refs']) == {'train'}
        else:
            assert detail['manifest']['splits'] == result['manifest']['splits'] == \
                {'train': 1, 'val': 0, 'test': 0}, f'{fmt}: 空分区也必须写文件并记账'
            assert set(detail['manifest']['split_item_refs']) == PERSONAL_PARTITIONS
    personal = next(detail for detail in details
                    if detail['kind'] == 'personal_data' and detail['format'] == EXPORT_FORMAT_PERSONAL)
    fact_qa = next(detail for detail in details
                   if detail['kind'] == 'personal_data' and detail['format'] == EXPORT_FORMAT_QA)

    # 负例都是 schema 合法值，必须由共享纯不变量拒绝。
    linked_missing_val_test = json.loads(json.dumps(personal))
    for key in ('splits', 'split_item_refs', 'file_hashes'):
        linked_missing_val_test['manifest'][key] = {
            name: value for name, value in linked_missing_val_test['manifest'][key].items()
            if name == ('train.jsonl' if key == 'file_hashes' else 'train')}
    linked_missing_val_test['files'] = [
        item for item in linked_missing_val_test['files'] if item['name'] == 'train.jsonl']
    assert_valid(linked_missing_val_test, 'ExportFileDetail',
                 path='personal_linked_delete_val_test_partitions')
    linked_violations = export_domain_violations(linked_missing_val_test)
    assert any('train/val/test' in item for item in linked_violations), linked_violations
    assert any('frozen files' in item for item in linked_violations), \
        '联动删 file_hashes/files 也必须被发现'
    made_up_domain = json.loads(json.dumps(fact_qa))
    made_up_domain.update(format='made-up', recipe_version='export-v2:made-up')
    made_up_domain['manifest'].update(format='made-up', recipe_version='export-v2:made-up')
    assert_valid(made_up_domain, 'ExportFileDetail', path='personal_made_up_format_and_recipe')
    assert any('unknown personal export format' in item
               for item in export_domain_violations(made_up_domain)), \
        'detail/manifest 同改 made-up 且 recipe 一致也必须是未知格式'
    wrong_file_set = json.loads(json.dumps(fact_qa))
    decision_detail_for_swap = next(detail for detail in details
                                    if detail['format'] == EXPORT_FORMAT_DECISION_V2)
    wrong_file_set['files'] = json.loads(json.dumps(decision_detail_for_swap['files']))
    wrong_file_set['manifest']['file_hashes'] = json.loads(
        json.dumps(decision_detail_for_swap['manifest']['file_hashes']))
    assert_valid(wrong_file_set, 'ExportFileDetail', path='fact_qa_with_decision_v2_files')
    assert any('frozen files' in item for item in export_domain_violations(wrong_file_set))
    wrong_partitions = json.loads(json.dumps(personal))
    wrong_partitions['manifest']['splits'] = {partition: 0 for partition in JUDGMENT_PARTITIONS}
    assert_valid(wrong_partitions, 'ExportFileDetail', path='personal_with_judgment_partitions')
    assert any('personal' in item for item in export_domain_violations(wrong_partitions))
    bad_recipe = json.loads(json.dumps(personal))
    bad_recipe['manifest']['recipe_version'] = f'export-v2:{EXPORT_FORMAT_DECISION_V2}'
    assert_valid(bad_recipe, 'ExportFileDetail', path='personal_manifest_recipe_mismatch')
    assert export_domain_violations(bad_recipe)
    bad_download = json.loads(json.dumps(personal))
    bad_download['download_ref'] = f"/api/dataset-exports/{personal['export_id']}/download"
    assert_valid(bad_download, 'ExportFileDetail', path='personal_wrong_download_entry')
    assert export_domain_violations(bad_download)
    judgment_as_personal = json.loads(json.dumps(judgment))
    judgment_as_personal['kind'] = 'personal_data'
    assert_valid(judgment_as_personal, 'ExportFileDetail', path='judgment_as_personal')
    assert any('export-v2' in item for item in export_domain_violations(judgment_as_personal))
    member_hash = json.loads(json.dumps(judgment))
    member_hash['package_content_hash'] = judgment['manifest']['members'][0]['content_hash']
    assert any('member hash' in item for item in export_domain_violations(member_hash))


def reconstruct_projection(entity_type, entity_id, entity_version, detail_ref, detail, frozen):
    """从同版本详情 + 登记时冻结的可变状态重建逻辑 wire 投影（逐类真实映射）。"""
    if entity_type == 'diary':
        return {'entity_type': 'diary', 'diary_date': detail['diary_date'],
                'diary_version': entity_version, 'diary_generation': detail['diary_generation'],
                'withdrawn': frozen['withdrawn']}
    if entity_type == 'draft':
        return {'entity_type': 'draft', 'body': detail['body'],
                'draft_version': detail['draft_version'], 'accepted_spans': detail['accepted_spans']}
    if entity_type == 'revision':
        return {'entity_type': 'revision', 'revision_no': detail['revision_no'],
                'body_hash': detail['body_hash'], 'template_version': detail['template_version'],
                'body_ref': detail_ref}
    if entity_type == 'judgment_case':
        # source_state 来自冻结外壳状态，不能从 case 自然体的 status 猜测。
        return {'entity_type': 'judgment_case', 'case_version': detail['case_version'],
                'source_state': frozen['source_state'], 'record_ref': detail_ref}
    if entity_type == 'judgment_answer':
        answer = detail['answer']
        return {'entity_type': 'judgment_answer', 'answer_version': detail['answer_version'],
                'case_id': detail['case_id'],
                'expected_case_version': answer['expected_case_version'],
                'question_id': answer['question_id'], 'question_version': answer['question_version'],
                'options_version': answer['options_version'], 'state': frozen['state'],
                'answer_ref': detail_ref if frozen['state'] == 'active' else None}
    if entity_type == 'personal_item':
        return {'entity_type': 'personal_item', 'item_version': detail['item_version'],
                'source_state': frozen['source_state'], 'payload_ref': detail_ref,
                'export_eligible': frozen['export_eligible']}
    if entity_type == 'question':
        return {'entity_type': 'question', 'question_version': detail['question_version'],
                'state': frozen['state'], 'prompt_ref': detail_ref}
    if entity_type == 'candidate':
        return {'entity_type': 'candidate', 'candidate_version': entity_version,
                'state': frozen['state'], 'item_ref': frozen['item_ref']}
    if entity_type == 'export_file':
        return {'entity_type': 'export_file', 'export_id': detail['export_id'],
                'kind': frozen['kind'], 'status': frozen['status'],
                'content_hash': frozen['content_hash'], 'byte_size': frozen['byte_size']}
    raise AssertionError(f'unknown entity_type {entity_type}')


def projection_hash_violations(item, detail, frozen):
    """独立 helper：从同版本详情 + 登记时冻结状态重建完整逻辑投影，拒绝
    hash(null)、详情 hash、out-of-line 省略条件不成立，以及用另一个 outerV 捕获的详情。

    与 Schema 的分工：Schema 只能校验字段形状与枚举；这里校验“投影内容、省略预算、
    固定版本绑定、hash 对象”四个跨字段事实，因此合法长草稿必须在这个 helper 里返回无错，
    而不是靠一个不相关的错误输入反证。
    """
    violations = []
    entity_type = item['entity_type']
    reconstructed = reconstruct_projection(
        entity_type, item['entity_id'], item['entity_version'], item.get('detail_ref'),
        detail, frozen)
    inline_limit = SCHEMAS['CapabilitiesLimits']['properties']['projection_inline_max_bytes']['const']
    if item.get('projection') is None:
        if item.get('lifecycle') not in {'active', 'upsert'}:
            violations.append('only a live record may omit the projection')
        if item.get('detail_ref') is None:
            violations.append('out-of-line projection must bind the fixed-version detail_ref')
        if entity_type in {'judgment_answer', 'candidate'}:
            violations.append('a body-less state projection must stay inline; null hides state/invalidation')
        if len(canon(reconstructed).encode('utf-8')) <= inline_limit:
            violations.append('projection omitted although the full logical projection fits the inline budget')
    elif item['projection'] != reconstructed:
        violations.append('projection != reconstructed from same-version detail + frozen state')
    expected = sha256(reconstructed)
    if item.get('projection_hash') != expected:
        violations.append('projection_hash != sha256(full logical projection)')
    if item.get('projection_hash') == sha256(None):
        violations.append('projection_hash is sha256(null)')
    if detail is not None and item.get('projection_hash') == sha256(detail):
        violations.append('projection_hash is the detail hash')
    if entity_type == 'draft' and 'draft_version' in frozen \
            and frozen['draft_version'] != detail.get('draft_version'):
        violations.append('fixed-version detail was captured at another draft version')
    return violations


def _detail_by_type():
    return {entry['detail_type']: entry['value']
            for entry in FIXTURES['cases']['entity_detail_values']['details']}


def _detail_for_item(item):
    """九类快照项对应的同版本详情（candidate 失效态不发布详情）。"""
    entity_type = item['entity_type']
    if entity_type == 'judgment_answer':
        return _answer_detail_value(FIXTURES['cases']['judgment_answer_details']['steps'][0])
    if entity_type == 'judgment_case':
        return _case_detail_value()
    if entity_type == 'candidate':
        return None
    return _detail_by_type()[entity_type]


def test_projection_rebuilds_from_same_version_detail_and_frozen_state():
    nine = FIXTURES['cases']['nine_class_snapshot_page']
    frozen = nine['frozen_state']
    for item in nine['response']['items']:
        entity_type = item['entity_type']
        detail = _detail_for_item(item)
        assert not projection_hash_violations(item, detail, frozen[entity_type]), entity_type

    # 相同业务版本不同 outerV 的状态不可串用：用 outerV=4 的冻结状态重建 outerV=3 的投影必须被发现。
    variants = FIXTURES['cases']['version_and_projection_invariants']['personal_item_outer_versions']
    outer3, outer4 = variants
    assert outer3['detail']['item_version'] == outer4['detail']['item_version'] == 2

    def personal_item_at(entry):
        return {'entity_type': 'personal_item', 'entity_id': 'item-5e1a',
                'entity_version': entry['entity_version'], 'lifecycle': 'active',
                'projection': entry['projection'], 'projection_hash': entry['projection_hash'],
                'tombstone': None, 'detail_ref': entry['detail_ref'], 'detail_bytes': 1}

    assert not projection_hash_violations(personal_item_at(outer3), outer3['detail'], outer3['frozen'])
    assert not projection_hash_violations(personal_item_at(outer4), outer4['detail'], outer4['frozen'])
    assert outer3['projection_hash'] != outer4['projection_hash'], '同业务版本不同 outerV 的状态必须区分'
    crossed = projection_hash_violations(personal_item_at(outer3), outer3['detail'], outer4['frozen'])
    assert any('reconstructed' in item for item in crossed), '串用另一个 outerV 的冻结状态必须被拒绝'
    detail_hash_item = dict(personal_item_at(outer3), projection_hash=sha256(outer3['detail']))
    assert any('detail hash' in item for item in
               projection_hash_violations(detail_hash_item, outer3['detail'], outer3['frozen']))
    null_hash_item = dict(personal_item_at(outer3), projection_hash=sha256(None))
    assert any('sha256(null)' in item for item in
               projection_hash_violations(null_hash_item, outer3['detail'], outer3['frozen']))

    # 新 revision_id/revision_no=2 首次 outerV 可以为 1，不等同于 revision_no。
    sample = FIXTURES['cases']['version_and_projection_invariants']['revision_new_id_outer_version_one']
    revision_projection = reconstruct_projection(
        'revision', sample['entity_id'], sample['entity_version'], sample['detail_ref'],
        sample['detail'], sample['frozen'])
    assert revision_projection['revision_no'] == 2
    assert revision_projection['revision_no'] != sample['entity_version']
    assert revision_projection['body_hash'] == sha256(sample['detail']['body'])


def test_identity_invariants_are_schema_valid_but_rejected_by_pure_helpers():
    identity = FIXTURES['cases']['identity_invariants']
    # 负例本身是合法 Schema 响应，必须由共享纯不变量拒绝。
    chunk = identity['mismatched_answer_chunk']
    assert_valid(chunk, 'DetailChunk', path='mismatched_answer_chunk')
    answer_item = next(item for item in FIXTURES['cases']['nine_class_snapshot_page']['response']['items']
                       if item['entity_type'] == 'judgment_answer')
    violations = detail_identity_violations(answer_item, chunk=chunk)
    assert any('entity_id' in item for item in violations), violations
    broken = dict(json.loads(json.dumps(answer_item)),
                  projection=dict(json.loads(json.dumps(answer_item['projection'])),
                                  answer_ref='det-answer-other'))
    assert detail_identity_violations(broken)
    tombstone_change = identity['tombstone_mismatch']
    assert_valid(tombstone_change, 'ChangeRecord', path='tombstone_mismatch')
    assert any('tombstone.entity_id' in item for item in detail_identity_violations(tombstone_change))
    # 投影内 ref（payload_ref/body_ref/record_ref/prompt_ref）必须绑定外层 detail_ref。
    mismatched_ref = identity['mismatched_ref_item']
    assert_valid(mismatched_ref, 'SnapshotItem', path='mismatched_ref_item')
    assert any('payload_ref' in item for item in detail_identity_violations(mismatched_ref))

    # 解码后的本体身份：item/chunk 外壳都匹配，只把本体业务 ID 换成另一个合法 ID，
    # 重算页/总 hash 后仍然必须被拒绝（不能只看外壳）。
    steps = FIXTURES['cases']['judgment_answer_details']['steps']
    answer_detail = _answer_detail_value(steps[0])
    tampered_answer = dict(answer_detail, answer_id='answer-other-row')
    tampered_answer_chunk = detail_chunk_for(
        tampered_answer, entity_type='judgment_answer', entity_id=answer_item['entity_id'],
        entity_version=answer_item['entity_version'], detail_ref=answer_item['detail_ref'])
    assert_valid(tampered_answer_chunk, 'DetailChunk', path='tampered_answer_chunk')
    assert not detail_identity_violations(answer_item, chunk=tampered_answer_chunk, detail=answer_detail)
    assert any('answer_id' in item for item in detail_identity_violations(
        answer_item, chunk=tampered_answer_chunk, detail=tampered_answer))
    tampered_question = dict(answer_detail, answer=dict(answer_detail['answer'], question_version=4))
    assert any('question_version' in item for item in detail_identity_violations(
        answer_item, detail=tampered_question))

    nine_items = FIXTURES['cases']['nine_class_snapshot_page']['response']['items']
    case_item = next(item for item in nine_items if item['entity_type'] == 'judgment_case')
    case_detail = _case_detail_value()
    assert not detail_identity_violations(case_item, detail=case_detail)
    tampered_case = dict(case_detail, case_id='case-2026-10-16-0000')
    tampered_case_chunk = detail_chunk_for(
        tampered_case, entity_type='judgment_case', entity_id=case_item['entity_id'],
        entity_version=case_item['entity_version'], detail_ref=case_item['detail_ref'])
    assert_valid(tampered_case_chunk, 'DetailChunk', path='tampered_case_chunk')
    assert any('case_id' in item for item in detail_identity_violations(
        case_item, chunk=tampered_case_chunk, detail=tampered_case))

    revision_item = next(item for item in nine_items if item['entity_type'] == 'revision')
    revision_detail = _detail_by_type()['revision']
    assert not detail_identity_violations(revision_item, detail=revision_detail)
    # revision_no（业务版本）与 outer entity_version 不同不是错；换一个合法 revision_id 才是。
    assert revision_item['entity_version'] != revision_detail['revision_no']
    tampered_revision = dict(revision_detail, revision_id='rev-2026-10-16-9',
                             revision_no=9)
    tampered_revision_chunk = detail_chunk_for(
        tampered_revision, entity_type='revision', entity_id=revision_item['entity_id'],
        entity_version=revision_item['entity_version'], detail_ref=revision_item['detail_ref'])
    assert_valid(tampered_revision_chunk, 'DetailChunk', path='tampered_revision_chunk')
    assert any('revision_id' in item for item in detail_identity_violations(
        revision_item, chunk=tampered_revision_chunk, detail=tampered_revision))

    # 墓碑还核对 type/ID/V/seq/epoch 与页上下文。
    page = FIXTURES['cases']['date_generation_recreate']['steps'][0]['response']
    tombstone_change = page['changes'][0]
    assert not detail_identity_violations(tombstone_change, page_high_water=page['high_water'],
                                          page_epoch=page['epoch'])
    wrong_epoch = dict(json.loads(json.dumps(tombstone_change)),
                       tombstone=dict(tombstone_change['tombstone'], epoch='ep-another-epoch'))
    assert_valid(wrong_epoch, 'ChangeRecord', path='wrong_tombstone_epoch')
    assert any('epoch' in item for item in detail_identity_violations(
        wrong_epoch, page_high_water=page['high_water'], page_epoch=page['epoch']))
    wrong_type = dict(json.loads(json.dumps(tombstone_change)),
                      tombstone=dict(tombstone_change['tombstone'], entity_type='draft'))
    assert_valid(wrong_type, 'ChangeRecord', path='wrong_tombstone_type')
    assert any('tombstone.entity_type' in item for item in detail_identity_violations(wrong_type))
    beyond = FIXTURES['cases']['snapshot_tombstone_beyond_high_water']['response']
    assert any('high_water' in item for item in detail_identity_violations(
        beyond['items'][0], page_high_water=beyond['high_water']))

    # 墓碑 seq：外层 ChangeRecord 的 seq 必须等于 tombstone.committed_seq。负例只把
    # 合法墓碑的 1050 改成 1049，其余全同且仍 <= H，本身是 Schema 合法响应。
    seq_page = FIXTURES['cases']['date_generation_recreate']['steps'][0]['response']
    legal_tombstone = seq_page['changes'][0]
    seq_drift = identity['tombstone_seq_mismatch']
    assert_valid(seq_drift, 'ChangeRecord', path='tombstone_seq_mismatch')
    assert {key: value for key, value in seq_drift.items() if key != 'tombstone'} == \
        {key: value for key, value in legal_tombstone.items() if key != 'tombstone'}
    assert {key: value for key, value in seq_drift['tombstone'].items()
            if key != 'committed_seq'} == \
        {key: value for key, value in legal_tombstone['tombstone'].items()
         if key != 'committed_seq'}
    assert seq_drift['seq'] == 1050 and seq_drift['tombstone']['committed_seq'] == 1049
    assert seq_drift['tombstone']['committed_seq'] <= seq_page['high_water']
    assert not detail_identity_violations(
        legal_tombstone, page_high_water=seq_page['high_water'], page_epoch=seq_page['epoch'])
    seq_violations = detail_identity_violations(
        seq_drift, page_high_water=seq_page['high_water'], page_epoch=seq_page['epoch'])
    assert seq_violations == ['tombstone.committed_seq != record seq'], seq_violations
    # 快照项没有外层 seq，不硬添该字段，只保留 <= high_water 的页上下文规则。
    snapshot_case = FIXTURES['cases']['snapshot_with_tombstone']
    snapshot_tombstone = snapshot_case['response']['items'][0]
    assert 'seq' not in snapshot_tombstone
    assert not detail_identity_violations(
        snapshot_tombstone, page_high_water=snapshot_case['response']['high_water'])


def test_out_of_line_projection_hash_and_long_draft_detail():
    """超 64 KiB 内联预算的合法长草稿：投影置 null，但 hash 是完整逻辑投影的 hash。"""
    case = FIXTURES['cases']['long_draft_out_of_line']
    recipe = case['recipe']
    expected = case['expected']
    limits = SCHEMAS['CapabilitiesLimits']['properties']
    chunk_limit = limits['detail_chunk_max_bytes']['const']
    item = case['response']['items'][0]
    assert item['lifecycle'] == 'active' and item['projection'] is None
    assert item['projection_hash'] is not None
    assert item['detail_ref'] == recipe['detail_ref']
    assert item['detail_bytes'] == expected['detail_total_bytes'] > 0
    body = recipe['body_segment'] * recipe['repeat']
    assert len(body) == expected['body_code_points'] <= limits['body_max_code_points']['const']
    span = recipe['accepted_span']
    assert accepted_span_valid(body, span), 'accepted_spans 仍是 UTF-16 code unit 区间'
    full_projection = {
        'entity_type': 'draft',
        'body': body,
        'draft_version': recipe['draft_version'],
        'accepted_spans': [span],
    }
    full_bytes = len(canon(full_projection).encode('utf-8'))
    assert full_bytes == expected['projection_bytes'] > limits['projection_inline_max_bytes']['const'], \
        '必须是逻辑投影本身越过 64 KiB 内联预算'
    assert item['projection_hash'] == sha256(full_projection) == expected['projection_hash']
    assert item['projection_hash'] != sha256(None), 'out-of-line hash 不是 hash(null)'
    detail_value = {
        'entity_type': 'draft',
        'draft_version': recipe['draft_version'],
        'body': body,
        'accepted_spans': [span],
        'device_id': recipe['device_id'],
    }
    assert_valid(detail_value, 'DraftDetail', path='long_draft_detail')
    assert detail_value['device_id'] == 'dev-pixel-7a'
    raw = canon(detail_value).encode('utf-8')
    assert len(raw) == expected['detail_total_bytes']
    assert sha256(detail_value) == expected['detail_total_hash']
    assert item['projection_hash'] != expected['detail_total_hash'], '投影 hash 不是详情 hash'
    # 合法长草稿正控必须走同一个共享 helper 并返回无错（不再用一个不相关 body='x' 代替）。
    frozen = case['frozen']
    assert not projection_hash_violations(item, detail_value, frozen)
    assert not detail_identity_violations(item, detail=detail_value)
    # 只换 hash(null) / 详情 hash / 错误 outerV 捕获的状态，都必须失败。
    null_hash = dict(item, projection_hash=sha256(None))
    assert any('sha256(null)' in message for message in
               projection_hash_violations(null_hash, detail_value, frozen))
    detail_hash = dict(item, projection_hash=expected['detail_total_hash'])
    assert any('detail hash' in message for message in
               projection_hash_violations(detail_hash, detail_value, frozen))
    other_version = dict(frozen, draft_version=recipe['draft_version'] - 1)
    assert any('another draft version' in message for message in
               projection_hash_violations(item, detail_value, other_version)), \
        '用另一个 outerV 捕获的详情重建必须失败'
    fits_inline = dict(item, projection=None, detail_ref=item['detail_ref'],
                       projection_hash=sha256(full_projection))
    small_detail = dict(detail_value, body='短正文', accepted_spans=[])
    assert any('fits the inline budget' in message for message in
               projection_hash_violations(fits_inline, small_detail, frozen)), \
        '能内联的投影不得以 out-of-line 省略'
    pages = bytes_pages_from_raw(
        {'detail_ref': recipe['detail_ref'], 'entity_type': 'draft', 'entity_id': recipe['entity_id'],
         'entity_version': recipe['entity_version']}, raw, chunk_limit)
    assert len(pages) == expected['detail_page_count']
    assert [page['length'] for page in pages] == expected['detail_page_lengths']
    assert [page['page_hash'] for page in pages] == expected['detail_page_hashes']
    assert rebuild_bytes_detail(pages, chunk_limit) == raw
    # 没有可证明 span 来源的旧草稿只能 accepted_spans=[]，不得从 latest revision 反推。
    legacy = case['legacy_draft_without_span_source']
    assert legacy['span_source'] is None
    assert legacy['detail']['accepted_spans'] == []
    assert_valid(legacy['detail'], 'DraftDetail', path='legacy_draft_detail')
    dumped = json.dumps(legacy['detail'], ensure_ascii=False)
    assert 'revision_ref' not in dumped and 'source_revision_id' not in dumped


def test_invalid_samples_are_rejected_by_the_machine_contract():
    """负例必须是标准 Schema 可判定的拒绝，而不是靠缺方法/依赖/夹具错误。"""
    samples = FIXTURES['invalid_samples']
    expected = {
        'complete_missing_catch_up_cursor',
        'complete_empty_catch_up_cursor',
        'changes_next_cursor_null',
        'snapshot_item_outer_answer_inner_diary',
        'change_record_outer_diary_inner_candidate',
        'snapshot_item_projection_null_without_detail',
        'answer_projection_missing_answer_version',
        'candidate_state_source_stale',
        'candidate_state_active',
        'candidate_live_state_without_detail',
        'candidate_invalidated_with_detail_ref',
        'answer_projection_invalidated_with_ref',
        'draft_detail_tagged_diary',
        'answer_detail_select_with_free_text',
        'answer_detail_clarify_without_free_text',
        'answer_detail_skip_with_option_id',
        'answer_detail_blank_free_text',
        'answer_detail_extra_field',
        'answer_detail_answer_version_2',
        'typed_answer_select_missing_option_id',
        'typed_answer_blank_option_id',
        'typed_answer_blank_question_id',
        'judgment_case_detail_with_entity_type',
        'judgment_case_detail_loose_shell',
        'question_detail_task_mismatch',
        'export_detail_bad_file_hash',
        'diary_detail_over_capture_limit',
        'personal_content_hash_bad_length',
        'change_upsert_null_projection_hash',
        'change_out_of_line_null_projection_hash',
        'change_delete_with_projection_hash',
        'answer_invalidate_projection_omitted',
        'answer_snapshot_projection_omitted',
        'active_diary_without_detail_ref',
        'active_draft_without_detail_ref',
        'invalidated_answer_with_outer_detail_ref',
        'item_supersede_statement_only',
        'item_supersede_display_text_over_500',
    }
    assert set(samples) == expected
    for name, sample in samples.items():
        assert sample['schema'] in SCHEMAS, f'{name}: 未知 schema {sample["schema"]}'
        assert sample['reason'].strip(), f'{name}: 负例必须说明拒绝理由'
        assert_invalid(sample['value'], sample['schema'], path=name)
