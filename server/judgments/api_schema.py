"""Frozen response/request shapes for subsequent route integration, not live routes."""
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .schema import (Contract, ContractError, ErrorCode, Evidence, JudgmentCase,
                     Question, Task, Text, Version)

Hash = Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
Count = Annotated[int, Field(strict=True, ge=0)]
RunState = Literal['saved', 'queued', 'extracting', 'validating', 'preview_ready',
                   'retryable_failed', 'terminal_failed', 'cancelled', 'stale']


class AcceptedSpan(Contract):
    start: Count
    end: Count
    text: Text
    suggestion_id: Text

    @model_validator(mode='after')
    def utf16_range(self):
        if self.end <= self.start or self.end - self.start != len(self.text.encode('utf-16-le')) // 2:
            raise ValueError('accepted span offsets use browser UTF-16 code units')
        return self


class CaptureRequest(Contract):
    body: Annotated[str, Field(min_length=1, max_length=50000)]
    capture_mode: Literal['freeform', 'template']
    expected_version: Count
    idempotency_key: Annotated[str, Field(min_length=1, max_length=128)]
    # 与旧合同（plugins/writing.py 的 max_length=100）保持同等严格：
    # 否则客户端可提交任意数量的 span，body 自身封顶也挡不住 payload 膨胀。
    accepted_spans: Annotated[list[AcceptedSpan], Field(max_length=100)]


class ProcessingResponse(Contract):
    run_id: Text
    revision_id: Text
    recipe_version: Text
    input_hash: Hash
    state: RunState
    error: ContractError | None


class CaptureResponse(Contract):
    revision_id: Text
    revision_no: Version
    draft_version: Version
    save_state: Literal['saved']
    processing: ProcessingResponse

    @model_validator(mode='after')
    def same_revision(self):
        if self.processing.revision_id != self.revision_id:
            raise ValueError('processing must refer to the saved revision')
        return self


class CaseRef(Contract):
    case_id: Text
    case_version: Version


class JudgmentBatchRequest(Contract):
    revision_id: Text
    recipe_version: Text
    input_hash: Hash
    case_refs: list[CaseRef]
    offset: Count
    read_instance: Text | None

    @model_validator(mode='after')
    def page_identity(self):
        if len({ref.case_id for ref in self.case_refs}) != len(self.case_refs):
            raise ValueError('case_refs must contain distinct case IDs')
        if self.offset % 20 or (self.offset >= len(self.case_refs) if self.case_refs else self.offset != 0):
            raise ValueError('offset must identify a page of the complete manifest')
        if (self.offset == 0) != (self.read_instance is None):
            raise ValueError('first page requires null read_instance; continuation requires an identity')
        return self


class JudgmentBatchResponse(Contract):
    processing: ProcessingResponse
    manifest_hash: Hash
    read_instance: Text
    offset: Count
    total_count: Count
    next_offset: Count | None
    complete: bool
    cases: Annotated[list[JudgmentCase], Field(max_length=20)]


class JudgmentBatchError(Contract):
    code: Literal['not_found', 'source_changed', 'case_version_conflict',
                  'read_identity_changed', 'invalid_request', 'stored_result_invalid']
    message: Text
    retryable: Literal[False]


class JudgmentBatchErrorEnvelope(Contract):
    detail: JudgmentBatchError


class InsightEvent(Contract):
    episode_id: Text
    summary: Text
    evidence: list[Evidence]


class InsightsResponse(Contract):
    revision_id: Text
    source_version: Version
    processing: ProcessingResponse
    summary: Text | None
    events: list[InsightEvent]
    case_refs: list[CaseRef]
    question: Question | None
    question_case: CaseRef | None
    unknowns: list[Text]

    @model_validator(mode='after')
    def bound_result(self):
        if self.processing.revision_id != self.revision_id:
            raise ValueError('insights must refer to the processing revision')
        if (self.question is None) != (self.question_case is None):
            raise ValueError('question must be bound to a case version')
        if self.question_case is not None and self.question_case not in self.case_refs:
            raise ValueError('question case must appear in result cases')
        return self


class EncodedQuestion(Contract):
    question_id: Text
    task: Task
    text: Text
    option_ids: list[Text]
    candidates: list[Text]
    target: list[float] | None

    @model_validator(mode='after')
    def align(self):
        if not 2 <= len(self.option_ids) <= 255 or len(set(self.option_ids)) != len(self.option_ids) or len(self.candidates) != len(self.option_ids):
            raise ValueError('candidate mapping must align')
        if self.target is not None and (len(self.target) != len(self.option_ids) or any(x < 0 for x in self.target) or abs(sum(self.target) - 1) > 1e-6):
            raise ValueError('target must be a probability distribution aligned to option IDs')
        return self


class ModelInput(Contract):
    state: Text  # Exact serialized state from adapter, not another UI serialization.
    questions: list[EncodedQuestion]
    adapter_version: Text
    trainer_revision: Text


class CasePreviewResponse(Contract):
    case: JudgmentCase
    target_format: Literal['pensieve-judgment/1', 'decision-v2', 'agentjev']
    model_input: ModelInput | None
    blocking_reasons: list[ErrorCode]

    @model_validator(mode='after')
    def unavailable_has_reason(self):
        if self.model_input is None and not self.blocking_reasons:
            raise ValueError('unavailable model input requires a blocking reason')
        return self


class ExportFilters(Contract):
    case_ids: list[Text] | None
    task: Task | None


class ExportPreviewRequest(Contract):
    filters: ExportFilters
    target_format: Literal['pensieve-judgment/1', 'decision-v2', 'agentjev']
    partition_protocol: Text


class PartitionCount(Contract):
    cases: Count
    questions: Count
    lineage_groups: Count


class PartitionCounts(Contract):
    train: PartitionCount
    dev: PartitionCount
    calibration: PartitionCount
    test: PartitionCount


class ExcludedCase(Contract):
    case: CaseRef
    reasons: Annotated[list[ErrorCode], Field(min_length=1)]


class ExportPreviewResponse(Contract):
    membership_hash: Hash
    eligibility_version: Version
    partition_protocol: Text
    counts: PartitionCounts
    exclusions: list[ExcludedCase]
    preview_samples: list[CasePreviewResponse]


class ExportRequest(Contract):
    membership_hash: Hash
    expected_eligibility_version: Version


class ExportResponse(Contract):
    export_id: Text
    state: Literal['validating', 'building', 'ready', 'failed', 'invalidated']
    manifest_ref: Text | None
    error: ContractError | None


API_MODELS = (CaptureRequest, CaptureResponse, ProcessingResponse, InsightsResponse,
              CasePreviewResponse, ExportPreviewRequest, ExportPreviewResponse, ExportRequest, ExportResponse,
              JudgmentBatchRequest, JudgmentBatchResponse, JudgmentBatchError, JudgmentBatchErrorEnvelope)
