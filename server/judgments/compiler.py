"""Conservative source-only compilation: propose choices, never user labels."""
import hashlib
import json

from pydantic import Field

from .schema import Contract, JudgmentCase, Text

RECIPE = 'judgment-decompose/1'


class Episode(Contract):
    quote: Text
    options: list[Text] = Field(max_length=20)
    observed: Text | None = None
    observed_quote: Text | None = None


class Decomposition(Contract):
    episodes: list[Episode] = Field(max_length=20)


class Compilation(Contract):
    cases: list[JudgmentCase]
    unknowns: list[Text]


def compile_cases(db, job, value):
    decomposition = Decomposition.model_validate(value)
    revision = db.get_revision(job['input_ref'])
    if not revision:
        raise ValueError('来源修订不存在')
    text = revision['raw_text']
    with db._lock:
        run = db._conn.execute('SELECT capture_mode FROM processing_runs WHERE id=?', (job['run_id'],)).fetchone()
        if not run:
            raise ValueError('处理运行不存在')
        mode = run[0]
        mappings = [dict(r) for r in db._conn.execute(
            'SELECT m.*,s.origin,s.content_hash FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id WHERE m.revision_id=? ORDER BY range_start', (revision['id'],))]

    def evidence(start, end):
        refs = []
        cursor = start
        for m in mappings:
            a, b = max(start, m['range_start']), min(end, m['range_end'])
            if a >= b:
                continue
            if text[cursor:a].strip():
                raise ValueError('unmapped evidence')
            refs.append(dict(revision_id=revision['id'], segment_id=m['segment_id'], content_hash=m['content_hash'],
                             start=a, end=b, quote=text[a:b], origin=m['origin']))
            cursor = b
        if not refs or text[cursor:end].strip():
            raise ValueError('unmapped evidence')
        return refs

    cases, unknowns, seen = [], [], set()
    for episode in decomposition.episodes:
        # ponytail: ambiguous/repeated quotes are skipped; explicit source offsets belong to T11 follow-up.
        if text.count(episode.quote) != 1:
            unknowns.append('事件引用不唯一或不在原文中，需本人核对')
            continue
        options = episode.options
        if len(options) < 2 or len(set(options)) != len(options) or any(episode.quote.count(o) != 1 for o in options):
            unknowns.append('缺少至少两个独立、逐字记录的真实选项，暂不生成选择题')
            continue
        if any(a in b or b in a for i, a in enumerate(options) for b in options[i + 1:]):
            unknowns.append('选项互相包含导致边界歧义，暂不生成选择题')
            continue
        start = text.index(episode.quote)
        identity = hashlib.sha256(json.dumps([job['owner_id'], revision['id'], RECIPE, mode, start, episode.quote, sorted(options), episode.observed, episode.observed_quote], ensure_ascii=False).encode()).hexdigest()[:24]
        if identity in seen:
            continue
        seen.add(identity)
        options = sorted(options, key=episode.quote.index)
        ids = {o: 'option-' + hashlib.sha256(o.encode()).hexdigest()[:16] for o in options}
        observed = ids.get(episode.observed)
        try:
            refs = {'episode': evidence(start, start + len(episode.quote))}
            for option in options:
                a = start + episode.quote.index(option)
                refs[f'options.{ids[option]}'] = evidence(a, a + len(option))
            if observed:
                quote = episode.observed_quote
                if quote and text.count(quote) == 1 and episode.observed in quote:
                    a = text.index(quote)
                    refs['observed_option_id'] = evidence(a, a + len(quote))
                else:
                    observed = None
        except ValueError:
            # 单个事件证据跨越未映射区域时跳过，不放弃整个编译。
            unknowns.append('事件证据跨越未映射原文区域，需本人核对')
            continue
        # No free-text situation is copied into training context: it may reveal the answer.
        case = JudgmentCase.model_validate(dict(
            schema_version='pensieve-judgment/1', case_id=f'case-{identity}', case_version=1,
            owner_id=job['owner_id'], episode_id=f'episode-{identity}', lineage_group_id=f"diary-{revision['diary_id']}",
            recorded_at=revision['submitted_at'], occurred_at=None, information_cutoff=None, time_precision='unknown',
            context=dict(time_of_day=None, available_minutes=None, energy=None, goal=None, constraints=[]),
            options=[dict(option_id=ids[o], text=o, duration_minutes=None, origin='source', confirmed=False) for o in options],
            question=dict(question_id=f'question-{identity}', question_version=1, options_version=1,
                          type='choice', task='predict_endorsed_action', prompt='现在回看，你更认可哪个选择？'),
            observed_option_id=observed, outcome=None, label=None, field_evidence=refs,
            status='needs_clarification', usage=dict(assistance=False, training=False),
            blocking_reasons=['needs_user_label'], memory_context='none'))
        cases.append(case)
    if cases:
        unknowns.append('决策前情境和选项尚待本人核对，未生成认可标签')
    return Compilation(cases=cases, unknowns=list(dict.fromkeys(unknowns))).model_dump(mode='json')
