"""Bounded Pi decomposition and deterministic compilation for native draft cases."""
import json
import uuid

from ..agent_runtime import ModelCallError, complete
from ..extract_personal import _llm_config, MODEL_NOT_CONFIGURED_MESSAGE, resolve_extract_timeout
from ..personal import now_iso
from ..questions import extract_json_object
from .compiler import RECIPE, Decomposition, Compilation, compile_cases

PROMPT = '''从日记中提取本人面对的决策事件，只输出 JSON：{"episodes":[{"quote":"逐字事件引用","options":["逐字选项"],"observed":null,"observed_quote":null}]}。
只提取本人的事件；他人引语不归本人。不同事件分开，不混合原因和结果。允许零事件。
quote 必须是原文中唯一出现的一段；options 必须逐字出现在 quote 中，且只包含当时真实存在的备选，不补造。
没有备选可返回空 options；observed 仅填明确实际选择的选项原文，否则 null。observed_quote 必须逐字引用明确实际选择的原句，不能只有选项列表；没有则 observed 与 observed_quote 均为 null。实际选择不是本人认可标签。
最多 20 个事件，每个最多 20 个选项；不输出解释、标签、人格推断、工具调用。'''


def register_processing(worker, db):
    def extract(job, previous):
        config = _llm_config()
        if not config:
            raise ModelCallError(MODEL_NOT_CONFIGURED_MESSAGE)
        base, key, model = config
        call_id = 'call-' + uuid.uuid4().hex
        with db.transaction():
            if not db.job_lease_is_current(job) or not db.source_is_current(job['input_ref']):
                raise ValueError('source_changed')
            count = db._conn.execute('SELECT count(*) FROM model_calls WHERE run_id=?', (job['run_id'],)).fetchone()[0]
            if count >= 3:
                raise ValueError('model_call_budget_exhausted')
            # A reclaimed lease cannot know whether the previous provider request was billed.
            db._conn.execute("UPDATE model_calls SET status='unknown',finished_at=? WHERE run_id=? AND status='started'", (now_iso(), job['run_id']))
            db._conn.execute('INSERT INTO model_calls VALUES (?,?,?,?,?,?,?,?,?,?)',
                             (call_id, job['run_id'], job['id'], 'decompose', job['attempts'], 'started', None, None, now_iso(), None))
            raw = db.get_revision(job['input_ref'])['raw_text']
        try:
            response = complete(dict(model=model, temperature=0, max_tokens=4096, messages=[
                dict(role='system', content=PROMPT), dict(role='user', content=raw)]), base, key, kind='extract', timeout=resolve_extract_timeout())
        except Exception:
            with db.transaction():
                db._conn.execute("UPDATE model_calls SET status='unknown',finished_at=? WHERE id=?", (now_iso(), call_id))
            raise
        usage = response.get('usage') or {}
        def tokens(name):
            value = usage.get(name)
            return value if type(value) is int and value >= 0 else None
        with db.transaction():
            # UPDATE only: purge during the request must never recreate its audit row.
            db._conn.execute("UPDATE model_calls SET status='succeeded',input_tokens=?,output_tokens=?,finished_at=? WHERE id=?",
                             (tokens('prompt_tokens'), tokens('completion_tokens'), now_iso(), call_id))
        choice = (response.get('choices') or [{}])[0]
        message = choice.get('message') or {}
        if choice.get('finish_reason') not in {None, 'stop'} or message.get('tool_calls'):
            raise ValueError('model_output_incomplete')
        content = message.get('content')
        if not isinstance(content, str):
            raise ValueError('model_output_invalid')
        parsed = extract_json_object(content)
        return Decomposition.model_validate(parsed).model_dump(mode='json')

    worker.register_stage('extract', extract, lambda v: Decomposition.model_validate(v).model_dump(mode='json'), recipe_version=RECIPE)
    worker.register_stage('validate', lambda job, previous: compile_cases(db, job, previous),
                          lambda v: Compilation.model_validate(v).model_dump(mode='json'), recipe_version=RECIPE)
