"""pensieve-judgment/1: structural contract, not a substitute for source/review checks.

No routes or storage are enabled by importing these models. Owner identity, evidence
validity, eligibility and version CAS must be enforced by the future service layer.
"""
from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Text = Annotated[str, Field(min_length=1, pattern=r"\S")]
Version = Annotated[int, Field(strict=True, ge=1)]
Minutes = Annotated[int, Field(strict=True, ge=0)]
Task = Literal['predict_observed_action', 'predict_endorsed_action']
CaseState = Literal['draft', 'needs_clarification', 'deferred', 'needs_review',
                    'approved', 'rejected', 'source_stale', 'revoked', 'superseded']
ErrorCode = Literal['draft_version_conflict', 'source_changed', 'case_version_conflict',
                    'needs_user_label', 'unknown_required_by_legacy',
                    'upstream_contract_unverified', 'partition_conflict',
                    'export_preview_stale', 'provider_timeout', 'provider_unavailable',
                    'model_output_invalid', 'training_input_too_long']


class Contract(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)


class Evidence(Contract):
    revision_id: Text
    segment_id: Text
    content_hash: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]
    start: Annotated[int, Field(strict=True, ge=0)]
    end: Annotated[int, Field(strict=True, ge=1)]
    quote: Text
    origin: Literal['user', 'ai_assisted', 'transcription']

    @model_validator(mode='after')
    def valid_range(self):
        if self.end <= self.start or len(self.quote) != self.end - self.start:
            raise ValueError('evidence offsets must match quote length in Unicode code points')
        return self


class AnswerEvidence(Contract):
    source_type: Literal['answer']
    answer_id: Text
    answer_version: Version
    question_id: Text
    question_version: Version
    quote: Text
    content_hash: Annotated[str, Field(pattern=r'^[0-9a-f]{64}$')]


class Context(Contract):
    time_of_day: Text | None
    available_minutes: Minutes | None
    energy: Text | None
    goal: Text | None
    constraints: list[Text]


class Option(Contract):
    option_id: Text
    text: Text
    duration_minutes: Minutes | None
    origin: Literal['source', 'answer', 'model_proposal']
    confirmed: bool


class Question(Contract):
    question_id: Text
    question_version: Version
    options_version: Version
    type: Literal['choice']
    task: Task
    prompt: Text


class Label(Contract):
    label_version: Version
    answer_id: Text
    # 必须携带 question_id：只靠 (question_version, options_version) 绑定时，
    # 另一个题目只要版本号相同就能冒充，标签会挂到错误的题目上。
    question_id: Text
    question_version: Version
    options_version: Version
    option_id: Text
    source: Literal['user']
    label_mode: Literal['reported_behavior', 'retrospective_endorsement', 'prospective_choice']
    label_observed_at: AwareDatetime


class Usage(Contract):
    assistance: bool
    training: bool


class JudgmentCase(Contract):
    schema_version: Literal['pensieve-judgment/1']
    case_id: Text
    case_version: Version
    owner_id: Text
    episode_id: Text
    lineage_group_id: Text
    recorded_at: AwareDatetime
    occurred_at: AwareDatetime | None
    information_cutoff: AwareDatetime | None
    time_precision: Literal['minute', 'hour', 'half_day', 'day', 'month', 'unknown']
    context: Context
    options: Annotated[list[Option], Field(min_length=2, max_length=255)]
    question: Question
    observed_option_id: Text | None
    outcome: Text | None
    label: Label | None
    field_evidence: dict[str, list[Evidence | AnswerEvidence]]
    status: CaseState
    usage: Usage
    blocking_reasons: list[ErrorCode]
    memory_context: Literal['none']  # R1 starts without historical memory in model input.

    @model_validator(mode='after')
    def consistent_choice(self):
        ids = [o.option_id for o in self.options]
        if len(set(ids)) != len(ids) or len({o.text for o in self.options}) != len(ids):
            raise ValueError('option IDs and descriptions must be distinct')
        if self.observed_option_id is not None and self.observed_option_id not in ids:
            raise ValueError('observed action must reference an option')
        if self.label:
            if self.label.option_id not in ids:
                raise ValueError('label must reference an option ID, never display text')
            if (self.label.question_version, self.label.options_version) != (
                self.question.question_version, self.question.options_version
            ):
                raise ValueError('label refers to a different question/options version')
            if self.label.question_id != self.question.question_id:
                raise ValueError('label must reference the same question ID')
            if self.question.task == 'predict_observed_action':
                if self.label.label_mode != 'reported_behavior' or self.label.option_id != self.observed_option_id:
                    raise ValueError('behavior labels must match independently reported behavior')
            elif self.label.label_mode == 'reported_behavior':
                raise ValueError('endorsement cannot reuse a behavior label')
        if self.status == 'approved':
            if self.label is None or not all(o.confirmed for o in self.options):
                raise ValueError('approval requires a user label and confirmed alternatives')
        if self.occurred_at is not None and self.information_cutoff is not None and self.occurred_at > self.information_cutoff:
            raise ValueError('information_cutoff cannot precede the observed event')
        return self

    @model_validator(mode='after')
    def known_evidence_fields(self):
        # 键必须是案例真实存在的字段：options.<option_id> 要对上本案例的选项，
        # context.<字段> 要对上 Context 的字段。只做前缀放行的话，拼错的键会被
        # 静默接受，证据挂在不存在的字段上还不报错。
        option_ids = {o.option_id for o in self.options}
        context_fields = set(Context.model_fields)
        plain = {'episode', 'observed_option_id', 'outcome', 'label'}
        for key, refs in self.field_evidence.items():
            if not refs:
                raise ValueError('field_evidence must map known case fields to non-empty evidence')
            if key in plain:
                continue
            if key.startswith('options.'):
                if key[len('options.'):] not in option_ids:
                    raise ValueError(f'field_evidence references an unknown option: {key}')
            elif key.startswith('context.'):
                if key[len('context.'):] not in context_fields:
                    raise ValueError(f'field_evidence references an unknown context field: {key}')
            else:
                raise ValueError('field_evidence must map known case fields to non-empty evidence')
        return self


class AnswerBase(Contract):
    expected_case_version: Version
    question_id: Text
    question_version: Version
    options_version: Version


class SelectAnswer(AnswerBase):
    action: Literal['select']
    option_id: Text


class DeferAnswer(AnswerBase):
    action: Literal['skip', 'uncertain', 'need_more_information']


class ClarifyAnswer(AnswerBase):
    action: Literal['clarify']
    free_text: Text


TypedAnswer = Annotated[SelectAnswer | DeferAnswer | ClarifyAnswer, Field(discriminator='action')]


class AnswerRequest(Contract):
    answer: TypedAnswer


class ReviewRequest(Contract):
    expected_version: Version
    action: Literal['approve', 'reject', 'revoke']
    usage: Usage


class ContractError(Contract):
    code: ErrorCode
    message: Text
    retryable: bool
