"""One deterministic adapter for preview, frozen bytes and real trainer handoff."""
import json
from .schema import JudgmentCase

ADAPTER = 'judgment-agentjev/1'
TRAINER = '24277dc067e2c1809013068a559c6b273b202d5d'


def encode(payload):
    case = JudgmentCase.model_validate(payload)
    # Explicit whitelist: no journal, outcome, observed action, evidence or answer in state.
    state = dict(task=case.question.task, context=case.context.model_dump(mode='json'), occurred_at=case.occurred_at.isoformat() if case.occurred_at else None,
        options=[dict(option_id=o.option_id, text=o.text, duration_minutes=o.duration_minutes) for o in case.options])
    # 无 default=str 兜底：非 JSON 值应直接报错，避免静默改写语义签名。
    state_text = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
    q = case.question
    text = q.task + ': ' + q.prompt
    target = [int(o.option_id == case.label.option_id) for o in case.options] if case.label else None
    model = dict(state=state_text, questions=[dict(question_id=q.question_id, task=q.task, text=text,
        option_ids=[o.option_id for o in case.options], candidates=[o.text for o in case.options], target=target)],
        adapter_version=ADAPTER, trainer_revision=TRAINER)
    row = dict(id=case.case_id, group_id=case.lineage_group_id, workflow='personal_choice', state=state_text,
        questions=json.dumps({q.question_id: dict(type='choice', instructions=text,
            criteria={o.option_id:o.text for o in case.options})}, ensure_ascii=False),
        gold=json.dumps({q.question_id: dict(probabilities={o.option_id:target[i] for i,o in enumerate(case.options)})}, ensure_ascii=False) if target is not None else '{}')
    return model, row
