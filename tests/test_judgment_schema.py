import hashlib
import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from server.judgments.schema import AnswerRequest, JudgmentCase, ReviewRequest

FIXTURES = Path(__file__).parent / 'fixtures/judgment'


@pytest.fixture
def example():
    return json.loads((FIXTURES / 'native-choice.json').read_text())


def test_native_choice_preserves_unknown_and_distinct_labels(example):
    case = JudgmentCase.model_validate(example)
    assert case.context.goal is None and case.occurred_at is None
    assert all(o.duration_minutes is None for o in case.options)
    assert case.observed_option_id == 'walk'
    assert case.label.option_id == 'revise'
    source = json.loads((FIXTURES / 'source.json').read_text())['raw_text']
    for refs in case.field_evidence.values():
        for ref in refs:
            assert source[ref.start:ref.end] == ref.quote
            assert hashlib.sha256(source.encode()).hexdigest() == ref.content_hash


@pytest.mark.parametrize('change', [
    lambda c: c.update(owner_id=''),
    lambda c: c.update(case_version=True),
    lambda c: c.update(label=None),
    lambda c: c['label'].update(option_id='改方案'),
    lambda c: c['label'].update(source='model'),
    lambda c: c['label'].update(question_version=2),
    lambda c: c['label'].update(options_version=2),
    lambda c: c['label'].update(label_mode='reported_behavior'),
    lambda c: c['options'][0].update(confirmed=False),
    lambda c: c['options'][1].update(option_id='revise'),
    lambda c: c['options'][1].update(text='改方案'),
    lambda c: c['context'].update(available_minutes=-1),
    lambda c: c['context'].update(available_minutes=True),
    lambda c: c['context'].update(outcome='回来轻松了一点'),
    lambda c: c.update(recorded_at='2026-09-28T21:00:00'),
    lambda c: c['field_evidence']['context.energy'][0].update(end=999),
])
def test_invalid_or_confused_contract_rejected(example, change):
    change(example)
    with pytest.raises(ValidationError):
        JudgmentCase.model_validate(example)


def test_observed_action_requires_its_own_matching_label(example):
    example['question']['task'] = 'predict_observed_action'
    example['label'].update(label_mode='reported_behavior', option_id='walk')
    assert JudgmentCase.model_validate(example).label.option_id == 'walk'
    example['label']['option_id'] = 'revise'
    with pytest.raises(ValidationError):
        JudgmentCase.model_validate(example)


def test_unanswered_case_is_valid_but_not_approved(example):
    example.update(status='needs_clarification', label=None, blocking_reasons=['needs_user_label'])
    assert JudgmentCase.model_validate(example).label is None


@pytest.mark.parametrize('action', ['skip', 'uncertain', 'need_more_information'])
def test_deferral_cannot_carry_a_label_or_owner(action):
    answer = dict(action=action, expected_case_version=1, question_id='endorsed', question_version=1, options_version=1)
    assert AnswerRequest.model_validate({'answer': answer}).answer.action == action
    for extra in ({'option_id': 'walk'}, {'owner_id': 'other-user'}):
        with pytest.raises(ValidationError):
            AnswerRequest.model_validate({'answer': answer | extra})


def test_review_cannot_set_owner():
    with pytest.raises(ValidationError):
        ReviewRequest.model_validate({'expected_version': 1, 'action': 'approve',
                                      'usage': {'assistance': True, 'training': True}, 'owner_id': 'other'})


def test_contract_document_matches_models():
    from server.judgments.schema import ContractError
    schemas = json.loads((FIXTURES.parents[2] / 'docs/contracts/judgment-v1.openapi.json').read_text())['components']['schemas']
    from server.judgments.api_schema import API_MODELS
    for model in (JudgmentCase, AnswerRequest, ReviewRequest, ContractError, *API_MODELS):
        expected = model.model_json_schema(ref_template='#/components/schemas/{model}')
        for name, schema in expected.pop('$defs', {}).items():
            assert schemas[name] == schema
        assert schemas[model.__name__] == expected


def test_shared_api_response_fixtures():
    from server.judgments.api_schema import API_MODELS
    models = {m.__name__: m for m in API_MODELS}
    for name, fixture in json.loads((FIXTURES / 'api-responses.json').read_text()).items():
        models[name].model_validate(fixture)


def test_processing_response_cannot_show_previous_revision():
    from server.judgments.api_schema import CaptureResponse
    fixture = json.loads((FIXTURES / 'api-responses.json').read_text())['CaptureResponse']
    fixture['processing']['revision_id'] = 'older-revision'
    with pytest.raises(ValidationError):
        CaptureResponse.model_validate(fixture)


def test_missing_preview_has_explicit_blocker():
    from server.judgments.api_schema import CasePreviewResponse
    fixture = json.loads((FIXTURES / 'api-responses.json').read_text())['CasePreviewResponse']
    fixture['blocking_reasons'] = []
    with pytest.raises(ValidationError):
        CasePreviewResponse.model_validate(fixture)


def test_capture_utf16_and_evidence_code_point_boundaries():
    from server.judgments.api_schema import AcceptedSpan
    from server.judgments.schema import Evidence
    assert AcceptedSpan(start=0, end=2, text='🙂', suggestion_id='s').end == 2
    assert Evidence(revision_id='r', segment_id='s', content_hash='a' * 64,
                    start=0, end=1, quote='🙂', origin='user').end == 1
    with pytest.raises(ValidationError):
        AcceptedSpan(start=0, end=1, text='🙂', suggestion_id='s')


def test_answer_evidence_has_independent_answer_version(example):
    example['field_evidence']['label'] = [{'source_type': 'answer', 'answer_id': 'answer-example-1',
                                          'answer_version': 1, 'question_id': 'endorsed',
                                          'question_version': 1, 'quote': '希望改方案', 'content_hash': 'a' * 64}]
    assert JudgmentCase.model_validate(example).field_evidence['label'][0].answer_version == 1


def test_encoded_target_must_match_option_order_shape():
    from server.judgments.api_schema import EncodedQuestion
    with pytest.raises(ValidationError):
        EncodedQuestion(question_id='q', task='predict_endorsed_action', text='请选择',
                        option_ids=['walk', 'revise'], candidates=['散步', '改方案'], target=[1.0])
