"""Real upstream smoke: prepare -> both converters -> reader/tokenizer/collator.

Run in an isolated environment with the locked torch/transformers versions.
Requires a pinned upstream checkout with the bundled device patch applied and a
local, pinned Qwen tokenizer. Never imports a replacement/mock upstream module.
This is a contract probe, not the production native adapter (T22).
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import subprocess
import sys
import tempfile
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.prepare_pensieve_data import convert as local_convert, prepare_snapshot


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


def probe_rows():
    native = json.loads((ROOT / 'tests/fixtures/judgment/native-choice.json').read_text())
    # Deliberate whitelist: evidence, answers, behavior and outcome never enter state.
    state = {'task': native['question']['task'], 'context': native['context'],
             'occurred_at': native['occurred_at'],
             'options': [{'option_id': o['option_id'], 'text': o['text'],
                          'duration_minutes': o['duration_minutes']} for o in native['options']]}
    q = native['question']
    row = {'id': 'native-choice', 'workflow': 'personal_choice', 'state': json.dumps(state, ensure_ascii=False),
           'questions': json.dumps({q['question_id']: {'type': 'choice',
                        'instructions': q['task'] + ': ' + q['prompt'],
                        'criteria': {o['option_id']: o['text'] for o in native['options']}}}, ensure_ascii=False),
           'gold': json.dumps({q['question_id']: {'probabilities': {
                        o['option_id']: int(o['option_id'] == native['label']['option_id']) for o in native['options']}}})}
    legacy = json.loads((ROOT / 'tests/fixtures/judgment/legacy-complete.json').read_text())
    rows = [legacy, row]
    for name in ['unknown-time', 'unknown-goal', 'unknown-duration']:
        variant = copy.deepcopy(legacy)
        variant['id'] = name
        context = json.loads(variant['state'])
        if name == 'unknown-time':
            context['datetime'] = None
        elif name == 'unknown-goal':
            context['current_goal'] = None
        else:
            for option in context['tasks']:
                option['duration_minutes'] = None
        variant['state'] = json.dumps(context, ensure_ascii=False)
        rows.append(variant)
    reordered = copy.deepcopy(row)
    reordered['id'] = 'reordered-options'
    questions = json.loads(reordered['questions'])
    questions['endorsed']['criteria'] = dict(reversed(list(questions['endorsed']['criteria'].items())))
    reordered['questions'] = json.dumps(questions, ensure_ascii=False)
    rows.append(reordered)
    multiple = copy.deepcopy(row)
    multiple['id'] = 'multi-question'
    questions = json.loads(multiple['questions'])
    questions['observed'] = {'type': 'choice', 'instructions': 'predict_observed_action: 当时实际做了哪项？',
                             'criteria': {'walk': '散步', 'revise': '改方案'}}
    gold = json.loads(multiple['gold'])
    gold['observed'] = {'probabilities': {'walk': 1, 'revise': 0}}
    multiple['questions'], multiple['gold'] = json.dumps(questions, ensure_ascii=False), json.dumps(gold)
    # Each question must carry its own task, rather than inheriting endorsement.
    multi_state = json.loads(multiple['state'])
    del multi_state['task']
    multiple['state'] = json.dumps(multi_state, ensure_ascii=False)
    rows.append(multiple)
    return rows


def check(args):
    lock = json.loads((ROOT / 'docs/contracts/judgment-trainer.lock.json').read_text())
    root = args.root.resolve()
    commit = subprocess.check_output(['git', '-C', str(root), 'rev-parse', 'HEAD'], text=True).strip()
    require(commit == lock['commit'], 'upstream commit differs from lock')
    for name, expected in lock['files'].items():
        require(digest(root / name) == expected, f'upstream file changed: {name}')
    for name, expected in lock['tokenizer']['files'].items():
        require(digest(args.tokenizer / name) == expected, f'tokenizer file changed: {name}')
    # append 而非 insert(0)：上游 checkout 不能遮蔽 stdlib / site-packages，
    # 否则 checkout 里一个同名 torch.py 就会替换真实依赖并执行任意代码。
    sys.path.append(str(root))
    from jev_service.contract import prepare, encode_paths
    import torch
    import transformers
    require(torch.__version__.split('+')[0] == lock['dependencies']['torch'], 'torch version differs')
    require(transformers.__version__ == lock['dependencies']['transformers'], 'transformers version differs')
    upstream = module('upstream_prepare', root / 'scripts/prepare_data.py')
    train = module('upstream_train', root / 'scripts/train.py')
    tok = transformers.AutoTokenizer.from_pretrained(args.tokenizer, local_files_only=True)
    results = []
    with tempfile.TemporaryDirectory(prefix='pensieve-contract-') as directory:
        dest = Path(directory)
        for row in probe_rows():
            request, items = upstream.convert(row)
            local_request, local_items = local_convert(row, prepare)
            require(request == local_request, 'local request differs from upstream')
            for actual, local in zip(items, local_items, strict=True):
                # Existing descriptive metadata differs; it is NOT a model feature.
                require({k: v for k, v in actual.items() if k != 'label_semantics'} ==
                        {k: v for k, v in local.items() if k != 'label_semantics'}, 'conversion mismatch')
            path = dest / 'train_questions.jsonl'
            path.write_text(''.join(json.dumps(item, ensure_ascii=False) + '\n' for item in items))
            loaded = train.load('train', dest)
            require(loaded == items, 'reader changed data')
            encoded = train.tokenize(loaded, tok)
            batch = train.batch(encoded, tok.pad_token_id, device='cpu')
            targets = []
            for index, item in enumerate(encoded):
                q = item['question']
                expected = json.loads(row['gold'])[q['id']]['probabilities']
                selected = q['keys'][batch['target'][index, :len(q['keys'])].argmax().item()]
                require(selected == max(expected, key=expected.get), 'target/option mismatch')
                require(batch['cand_mask'][index].sum().item() == len(q['keys']), 'candidate mask mismatch')
                for candidate_index, candidate in enumerate(q['candidates']):
                    actual_tokens = batch['input_ids'][batch['q_index'] == index][candidate_index]
                    length = batch['attention_mask'][batch['q_index'] == index][candidate_index].sum().item()
                    require(actual_tokens[:length].tolist() == item['paths'][candidate_index], 'collator token mismatch')
                    require(candidate in tok.decode(actual_tokens[:length]), 'candidate absent from model input')
                    require(q['text'] in tok.decode(actual_tokens[:length]), 'task question absent from model input')
                targets.append({'question_id': q['id'], 'keys': q['keys'], 'selected': selected,
                                'target': item['target'], 'max_tokens': max(map(len, item['paths']))})
            require(json.loads(items[0]['state']) == json.loads(row['state']), 'state or unknown values changed')
            if row['id'] in {'native-choice', 'reordered-options', 'multi-question'}:
                state = json.loads(items[0]['state'])
                require(state['occurred_at'] is None and state['context']['goal'] is None, 'unknown filled')
                require(all(o['duration_minutes'] is None for o in state['options']), 'duration filled')
                require('observed_option_id' not in state and 'outcome' not in state and 'label' not in state, 'label leakage')
            results.append({'id': row['id'], 'questions': targets})
        # 与正常路径同一请求 schema：用 local_convert 构造合法请求，再把 current_goal
        # 撑爆以触发截断检查；此前缺 id 且 state 传裸字符串，prepare 校验会先炸。
        long_row = next(row for row in probe_rows() if row['id'] == 'legacy-complete')
        long_request, _ = local_convert(long_row, prepare)
        long_request['state']['current_goal'] = '很长的记录' * 3000
        oversized = prepare(long_request)
        try:
            encode_paths(oversized, tok, max_tokens=2048)
        except ValueError as exc:
            require('nothing was truncated' in str(exc), 'unexpected length rejection')
        else:
            raise ValueError('overlong input silently accepted')
    snapshot_result = None
    if args.snapshot:
        with tempfile.TemporaryDirectory(prefix='pensieve-native-reader-') as directory:
            dest = Path(directory)/'prepared'
            manifest = prepare_snapshot(args.snapshot, dest, prepare)
            snapshot_result = []
            for split in ('train', 'dev', 'calibration', 'test'):
                rows = train.load(split, dest)
                expected = {m['case_id'] for m in manifest['members'] if m['partition']==split}
                require({r['case_id'] for r in rows} == expected, 'snapshot partition changed')
                if not rows:
                    require((dest/f'{split}_questions.jsonl').read_bytes()==b'', 'empty partition contains stale data')
                    continue
                encoded = train.tokenize(rows, tok)
                batch = train.batch(encoded, tok.pad_token_id, device='cpu')
                for i, row in enumerate(rows):
                    require(batch['target'][i,:len(row['target'])].tolist()==row['target'], 'snapshot target changed')
                    for ci, candidate in enumerate(row['question']['candidates']):
                        path = batch['input_ids'][batch['q_index']==i][ci]
                        text = tok.decode(path)
                        require(candidate in text and row['question']['text'] in text, 'snapshot semantics missing from tokens')
                snapshot_result.append({'partition': split, 'cases': len(expected), 'questions': len(rows), 'max_tokens': max(len(p) for r in encoded for p in r['paths'])})
    return {'status': 'passed', 'commit': commit, 'scope': 'real prepare/convert/reader/tokenizer/CPU collator; no model training',
            'device_patch': 'tools/patches/agentjev-collator-device.patch', 'results': results,
            'length_limit_rejected': True, 'native_production_export_enabled': bool(args.snapshot), 'frozen_snapshot': snapshot_result}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--tokenizer', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--snapshot', type=Path)
    args = parser.parse_args()
    try:
        report = check(args)
    except Exception as exc:
        report = {'status': 'failed', 'error': str(exc), 'traceback': traceback.format_exc(),
                  'native_production_export_enabled': False}
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report['status'] == 'passed' else 1


if __name__ == '__main__':
    raise SystemExit(main())
