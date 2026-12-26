#!/usr/bin/env python3
"""Explicit opt-in live evaluation. Uses authored examples and an isolated database."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import tempfile
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

CASES = {
    'explicit_preference': '我平时喜欢安静的工作环境。今天上午我在图书馆读完了两章教材。',
    'action_not_preference': '今天因为咖啡店离客户近，我在那里开会。那里很吵，我并不喜欢吵闹的工作环境。',
    'unknown_reason': '我在写报告和回邮件之间先选了回邮件。为什么这么选，我现在想不起来。还不知道有没有影响报告进度。',
    'quoted_third_party': '同事说：“我最喜欢熬夜工作。”这是他的偏好，不是我的。今天我没有记录自己的偏好。',
}


def require(condition, message):
    """显式校验，不用 assert：-O 下校验也必须生效。"""
    if not condition:
        raise ValueError(message)


def _load_env(path: Path) -> None:
    """逐行解析 KEY=VALUE；不走 shlex：值里常含 #（API key），且引号不平衡会直接崩溃。"""
    for raw in path.read_text(encoding='utf-8').splitlines():
        line = raw.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        key = key.strip()
        if key.startswith('export '):
            key = key[len('export '):].strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        else:
            # 未加引号时去掉行内注释；值本身含 # 需用引号包住
            value = value.split(' #', 1)[0].rstrip()
        if key.startswith(('PENSIEVE_LLM_', 'LLM_', 'PENSIEVE_AGENT_RUNTIME')):
            os.environ[key] = value


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, default=Path('.env'))
    parser.add_argument('--output', type=Path, default=Path('data/personal-evaluation.json'))
    args = parser.parse_args()
    _load_env(args.env_file)

    with tempfile.TemporaryDirectory(prefix='pensieve-live-eval-') as directory:
        # 与下方 create_app 的 db_path 保持一致，避免 PENSIEVE_DB 变成误导性的死配置
        os.environ['PENSIEVE_DB'] = str(Path(directory) / 'evaluation.db')
        from server.extract_personal import extract_personal_candidates
        import server.main as server_main
        from server.main import create_app
        from fastapi.testclient import TestClient

        def _close_app_handles(instance) -> None:
            if instance is None:
                return
            worker = getattr(instance.state, 'job_worker', None)
            if worker is not None:
                worker.stop()
            db_inst = getattr(instance.state, 'db', None)
            if db_inst is not None:
                db_inst.close()

        # server.main 导入时会以当前 PENSIEVE_DB 创建模块级默认 app，先行停用并关闭句柄以防 Windows 文件锁冲突
        _close_app_handles(getattr(server_main, 'app', None))

        report = {'model': os.environ.get('PENSIEVE_LLM_MODEL'), 'runtime': os.environ.get('PENSIEVE_AGENT_RUNTIME', 'pi'), 'reasoning_effort': 'low',
                  'synthetic_inputs_only': True, 'cases': []}
        app = create_app(db_path=Path(directory)/'evaluation.db', auth_password='evaluation-only')
        try:
            with TestClient(app) as client:
                app.state.job_worker.stop()
                client.post('/api/login', json={'password': 'evaluation-only'}).raise_for_status()
                for index, (name, content) in enumerate(CASES.items()):
                    date = f'2026-09-{20+index}'
                    text = f'【开头】\n日期：{date}\n一句话：验收示例\n【状态】\n精力：未记录\n心情：未记录\n【内容】\n{content}'
                    started = time.monotonic()
                    if index == 0:
                        diary = client.post('/api/diaries/ensure', json={'diary_date': date}).json()
                        # 写入口全部带 CAS 围栏（android-sync-v1 §3）：先用
                        # ensure/GET 响应里的实际版本，再传给 submit/answer/export。
                        draft_version = int((diary.get('draft') or {}).get('draft_version', 0))
                        submitted = client.post(f"/api/diaries/{diary['id']}/submit",
                                                json={'body': text, 'expected_version': draft_version})
                        submitted.raise_for_status()
                        app.state.job_worker.run_once()
                        job = app.state.db.get_job(submitted.json()['job_id'])
                        require(job['status'] == 'succeeded', f"任务失败：{job.get('error_detail')}")
                        candidates = app.state.db.list_candidates()
                        rejected = 0
                        require(bool(candidates), '明确自述不应丢失全部候选')
                        q = client.get('/api/questions/next').json()['question']
                        require(bool(q), '未生成确认问题')
                        client.post(f"/api/questions/{q['id']}/answers",
                                    json={'response': '全部准确',
                                          'expected_entity_version': int(q['entity_version'])}).raise_for_status()
                        while app.state.job_worker.run_once():
                            pass
                        # 导出绑定数据集资格版本：取 GET /api/items 的 dataset_version。
                        dataset_version = client.get('/api/items').json()['dataset_version']
                        export = client.post('/api/datasets/exports',
                                             json={'expected_version': dataset_version}).json()
                        require(export['manifest']['item_count'] > 0, '导出为空')
                        require(bool(app.state.memory_adapter.recall('安静的工作环境')), '记忆未召回')
                        download = client.get(f"/api/datasets/exports/{export['id']}?file=train.jsonl")
                        download.raise_for_status()
                        report['journey'] = {'job': job['status'], 'confirmed_items': export['manifest']['item_count'],
                            'memory_recall': True, 'export_rows': len(download.text.splitlines())}
                    else:
                        candidates, rejected = extract_personal_candidates(text, date, f'eval-{name}')
                    evidence = [ev for c in candidates for ev in c.get('evidence', [])]
                    matched = sum(bool(ev.get('quote')) and ev['quote'] in text for ev in evidence)
                    require(matched == len(evidence), f'{name}: 存在无法回溯原文的引用')
                    require(not any(c['kind'] == 'state' and c['payload'].get('value') in (None, '', '未记录') for c in candidates),
                            f'{name}: 存在未记录占位候选')
                    if name == 'unknown_reason':
                        require(any(c['kind'] == 'decision' for c in candidates), f'{name}: 未识别决策')
                        require(all(c['payload'].get('reported_reason') is None for c in candidates if c['kind'] == 'decision'),
                                f'{name}: 不应伪造原因')
                    if name == 'quoted_third_party':
                        require(not any(c['kind'] == 'preference' for c in candidates), '他人偏好不能记为用户偏好')
                    report['cases'].append({'name': name, 'input': text, 'seconds': round(time.monotonic()-started, 2),
                        'candidates': candidates, 'schema_rejected': rejected, 'evidence_total': len(evidence), 'exact_quotes': matched})
                    print(f'{name}: {len(candidates)} candidates, quotes {matched}/{len(evidence)}', flush=True)
        finally:
            _close_app_handles(app)
            _close_app_handles(getattr(server_main, 'app', None))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
        print(f'Report: {args.output}')


if __name__ == '__main__':
    main()
