"""p8 分区（clients/tools）审查修复的回归测试。

clients 的 JS/HTML 改动 pytest 覆盖不到，这里覆盖可导入的 tools 侧行为：
迁移快照防呆、连接句柄关闭、env 解析、契约生成器防呆、CLI 参数组合校验。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from server.db import Database

TOOLS = Path(__file__).resolve().parents[1] / "tools"


# ———————— 模块可导入（语法/依赖自检） ————————


@pytest.mark.parametrize(
    "module_name",
    [
        "build_judgment_contract",
        "check_judgment_contract",
        "evaluate_personal",
        "export_agentjev",
        "migrate_legacy_diaries",
        "migration_dryrun",
        "prepare_pensieve_data",
    ],
)
def test_tool_modules_import(module_name):
    module = __import__(f"tools.{module_name}", fromlist=[module_name])
    assert module is not None


# ———————— migrate_legacy_diaries：--apply 快照 + 清理 + 口径 ————————


def _seed_legacy_db(path: Path) -> None:
    db = Database(path)
    with db._lock:
        for diary_id, date, content in (
            ("d1", "2026-09-20", "老日记内容，没有模板。"),
            ("d2", "2026-09-21", "另一篇老日记。"),
            ("d3", "2026-09-22", ""),  # 空正文：不会被迁移，也不该计入待迁移
        ):
            db._conn.execute(
                "INSERT INTO diaries(id, diary_date, content, created_at, updated_at) VALUES (?,?,?,?,?)",
                (diary_id, date, content, f"{date}T00:00:00Z", f"{date}T00:00:00Z"),
            )
        db._conn.commit()
    db.close()


def _revision_count(path: Path) -> int:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM diary_revisions").fetchone()[0]
    finally:
        conn.close()


def test_migrate_dryrun_reports_accurate_pending_and_leaves_db_untouched(tmp_path, capsys):
    db_path = tmp_path / "pensieve.db"
    _seed_legacy_db(db_path)

    from tools.migrate_legacy_diaries import run

    run(db_path, apply=False)
    out = capsys.readouterr().out
    # 待迁移只数「无 revision 且正文非空」的日记，与实际迁移口径一致
    assert "待迁移=2" in out
    assert "未修改原库" in out
    assert not (tmp_path / "pensieve.db.bak").exists()  # dry-run 不写备份
    assert _revision_count(db_path) == 0  # 原库未被修改


def test_migrate_apply_writes_snapshot_first(tmp_path, capsys):
    db_path = tmp_path / "pensieve.db"
    _seed_legacy_db(db_path)

    from tools.migrate_legacy_diaries import run

    run(db_path, apply=True)
    out = capsys.readouterr().out
    assert "migrated=2" in out
    # 备份名带时间戳：固定 .bak 会被下一次 --apply 静默覆盖，原始回滚点就没了
    backups = list(tmp_path.glob("pensieve.db.*.bak"))
    assert len(backups) == 1, backups
    backup = backups[0]
    # 备份是迁移前的状态：没有任何 revision
    assert _revision_count(backup) == 0
    assert _revision_count(db_path) == 2


def test_repeated_apply_keeps_each_snapshot(tmp_path, capsys):
    """连续两次 --apply 应留下两个独立回滚点，而不是覆盖同一个 .bak。"""
    db_path = tmp_path / "pensieve.db"
    _seed_legacy_db(db_path)

    from tools.migrate_legacy_diaries import run

    run(db_path, apply=True)
    first = capsys.readouterr().out
    assert "migrated=2" in first
    run(db_path, apply=True)  # 已迁移完，第二次是幂等的
    capsys.readouterr()
    backups = sorted(tmp_path.glob("pensieve.db.*.bak"))
    assert len(backups) == 2, backups


def test_migrate_failure_still_closes_db_and_removes_tmpdir(tmp_path, capsys, monkeypatch):
    db_path = tmp_path / "pensieve.db"
    _seed_legacy_db(db_path)

    from tools.migrate_legacy_diaries import run
    from server.db import Database as RealDatabase

    def boom(self):
        raise ValueError("迁移中途失败")

    monkeypatch.setattr(RealDatabase, "migrate_legacy_diaries", boom)
    with pytest.raises(ValueError, match="迁移中途失败"):
        run(db_path, apply=False)
    out = capsys.readouterr().out
    tmp_db = Path(out.split("[dry-run] 副本: ")[1].splitlines()[0].strip())
    assert not tmp_db.parent.exists()  # 异常时临时目录也必须被清理
    assert _revision_count(db_path) == 0  # dry-run 失败不碰原库


# ———————— export_agentjev：schema 兼容错误 + 句柄关闭 + 空库导出 ————————


def test_export_agentjev_rejects_non_sqlite_db(tmp_path, monkeypatch, capsys):
    from tools import export_agentjev

    bad = tmp_path / "not-a-db.db"
    bad.write_text("这明显不是 sqlite 文件", encoding="utf-8")
    out = tmp_path / "cases.jsonl"
    monkeypatch.setattr(sys, "argv", ["export_agentjev.py", "--db", str(bad), "--out", str(out)])
    assert export_agentjev.main() == 1
    assert "不是有效的标注库文件" in capsys.readouterr().err


def test_export_agentjev_rejects_unsupported_schema(tmp_path, monkeypatch, capsys):
    from tools import export_agentjev

    bad = tmp_path / "future.db"
    conn = sqlite3.connect(bad)
    try:
        conn.execute(
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT, applied_at TEXT)"
        )
        conn.execute("INSERT INTO schema_migrations VALUES (999, 'from-the-future', '2026-01-01')")
        conn.commit()
    finally:
        conn.close()
    out = tmp_path / "cases.jsonl"
    monkeypatch.setattr(sys, "argv", ["export_agentjev.py", "--db", str(bad), "--out", str(out)])
    assert export_agentjev.main() == 1
    assert "schema 不受支持" in capsys.readouterr().err


def test_export_agentjev_empty_db_writes_empty_file(tmp_path, monkeypatch):
    from tools import export_agentjev

    db_path = tmp_path / "pensieve.db"
    db = Database(db_path)
    db.close()
    out = tmp_path / "cases.jsonl"
    monkeypatch.setattr(sys, "argv", ["export_agentjev.py", "--db", str(db_path), "--out", str(out)])
    assert export_agentjev.main() == 0
    assert out.read_text(encoding="utf-8") == ""


# ———————— evaluate_personal：env 解析防 # 截断 + require ————————


def test_load_env_keeps_hash_in_values(tmp_path, monkeypatch):
    from tools.evaluate_personal import _load_env

    # 替换 os.environ 为副本：断言不污染真实进程环境
    monkeypatch.setattr(os, "environ", os.environ.copy())
    env_file = tmp_path / ".env"
    env_file.write_text(
        "# 整行注释\n"
        "\n"
        "PENSIEVE_LLM_API_KEY=abc#123\n"
        'export PENSIEVE_LLM_MODEL="glm #quoted"\n'
        "PENSIEVE_AGENT_RUNTIME=pi\n"
        "OTHER_KEY=不导入\n"
        "PENSIEVE_LLM_BASE_URL=https://api.example.com/v1 # 行内注释\n"
        "没有等号的行\n",
        encoding="utf-8",
    )
    _load_env(env_file)
    assert os.environ["PENSIEVE_LLM_API_KEY"] == "abc#123"  # # 不再被当成注释截断
    assert os.environ["PENSIEVE_LLM_MODEL"] == "glm #quoted"
    assert os.environ["PENSIEVE_AGENT_RUNTIME"] == "pi"
    assert os.environ["PENSIEVE_LLM_BASE_URL"] == "https://api.example.com/v1"
    assert "OTHER_KEY" not in os.environ  # 无关键不导入


def test_require_raises_instead_of_assert():
    from tools.evaluate_personal import require

    require(True, "不应触发")
    with pytest.raises(ValueError, match="校验失败"):
        require(False, "校验失败")


# ———————— prepare_pensieve_data：convert 校验不依赖 assert ————————


def _fake_prepare(request):
    """jev_service.contract.prepare 的最小替身：透传并补上 keys。"""
    out = dict(request)
    questions = []
    for q in request["questions"]:
        q = dict(q)
        q["keys"] = list(q["options"]) if q["type"] == "choice" else list(q.get("levels", {}))
        questions.append(q)
    out["questions"] = questions
    return [out]


def _agentjev_row(gold_probabilities):
    return {
        "id": "r1",
        "workflow": "personal_choice",
        "state": json.dumps({"current_goal": "g"}, ensure_ascii=False),
        "questions": json.dumps(
            {"q1": {"type": "choice", "instructions": "选一个", "criteria": {"A": "做 A", "B": "做 B"}}},
            ensure_ascii=False,
        ),
        "gold": json.dumps({"q1": {"probabilities": gold_probabilities}}),
    }


def test_convert_rejects_invalid_gold_without_assert():
    from tools.prepare_pensieve_data import convert

    request, items = convert(_agentjev_row({"A": 0.8, "B": 0.2}), _fake_prepare)
    assert items[0]["target"] == pytest.approx([0.8, 0.2])
    with pytest.raises(ValueError, match="gold 概率无效"):
        convert(_agentjev_row({"A": 0, "B": 0}), _fake_prepare)
    with pytest.raises(ValueError, match="gold 概率无效"):
        convert(_agentjev_row({"A": -0.5, "B": 1.5}), _fake_prepare)


# ———————— CLI 参数组合校验（parser.error → 退出码 2） ————————


def test_prepare_cli_rejects_output_with_cases():
    import subprocess

    proc = subprocess.run(
        [sys.executable, str(TOOLS / "prepare_pensieve_data.py"), "--cases", "x.jsonl", "--output", "out"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 2
    assert "--output" in proc.stderr


def test_migration_dryrun_cli_rejects_reserve_bytes_with_backup():
    import subprocess

    proc = subprocess.run(
        [sys.executable, str(TOOLS / "migration_dryrun.py"), "--backup", "whatever.json", "--reserve-bytes", "10"],
        capture_output=True, text=True,
    )
    assert proc.returncode == 2
    assert "--reserve-bytes" in proc.stderr


# ———————— build_judgment_contract：未知模型与标识符防呆 ————————


def test_build_contract_fails_loudly_on_unknown_model(tmp_path, monkeypatch):
    import tools.build_judgment_contract as builder

    # 把输出根指到临时目录，避免测试改写仓库内生成物
    (tmp_path / "docs/contracts").mkdir(parents=True)
    (tmp_path / "frontend/src/types").mkdir(parents=True)
    fixtures = tmp_path / "tests/fixtures/judgment"
    fixtures.mkdir(parents=True)
    for name in ("native-choice.json", "api-responses.json"):
        source = Path(__file__).parent / "fixtures/judgment" / name
        (fixtures / name).write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
    responses = json.loads((fixtures / "api-responses.json").read_text(encoding="utf-8"))
    responses["NotARealModel"] = {"unexpected": True}
    (fixtures / "api-responses.json").write_text(json.dumps(responses, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(builder, "ROOT", tmp_path)
    with pytest.raises(SystemExit, match="NotARealModel"):
        builder.main()
