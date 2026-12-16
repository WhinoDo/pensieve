"""Exercise the real desktop subprocess, private API, and persistent database."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import httpx


ROOT = Path(__file__).resolve().parent.parent


def desktop_env(tmp_path):
    frontend = tmp_path / "frontend"
    frontend.mkdir(exist_ok=True)
    (frontend / "index.html").write_text("<title>Local Pensieve</title>", encoding="utf-8")
    return {**os.environ, "PENSIEVE_DATA_DIR": str(tmp_path), "PENSIEVE_DB": str(tmp_path / "pensieve.db"),
            "PENSIEVE_FRONTEND_DIST": str(frontend), "PENSIEVE_AUTH_PASSWORD": "inherited-password",
            "PENSIEVE_HOST": "0.0.0.0", "PENSIEVE_PORT": "1"}


@contextmanager
def running_desktop(tmp_path, *, stop="stop\n"):
    process = subprocess.Popen([sys.executable, "-m", "server.desktop"], cwd=ROOT,
                               env=desktop_env(tmp_path), stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, encoding="utf-8")
    try:
        lines = queue.Queue()
        threading.Thread(target=lambda: lines.put(process.stdout.readline()), daemon=True).start()
        line = lines.get(timeout=15)
        assert line, process.stderr.read()
        ready = json.loads(line)
        assert isinstance(ready["port"], int) and 1 < ready["port"] <= 65535
        assert len(ready["token"]) >= 43
        with httpx.Client(base_url=f'http://127.0.0.1:{ready["port"]}', timeout=5, trust_env=False,
                          headers={"x-pensieve-desktop-token": ready["token"]}) as client:
            deadline = time.monotonic() + 10
            while True:
                try:
                    response = client.get("/api/health")
                    response.raise_for_status()
                    break
                except httpx.ConnectError:
                    assert process.poll() is None
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
            yield client, ready
        if stop is not None:
            process.stdin.write(stop)
            process.stdin.flush()
        process.stdin.close()
        assert process.wait(timeout=15) == 0, process.stderr.read()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)
        for pipe in (process.stdin, process.stdout, process.stderr):
            pipe.close()


def test_desktop_private_api_persistence_and_parent_eof(tmp_path):
    with running_desktop(tmp_path) as (client, ready):
        assert client.get("/").text == "<title>Local Pensieve</title>"
        for endpoint in ("/api/health", "/api/me", "/"):
            assert client.get(endpoint, headers={"x-pensieve-desktop-token": "wrong"}).status_code == 403
        with httpx.Client(base_url=str(client.base_url), trust_env=False) as untrusted:
            assert untrusted.get("/api/me").status_code == 403
            assert untrusted.post("/api/login", json={"password": "inherited-password"}).status_code == 403
        assert client.post("/api/login", json={"password": "inherited-password"}).status_code == 403
        assert client.post("/api/logout").status_code == 403
        assert client.get("/api/me", headers={"cookie": "pensieve_session=bad"}).status_code == 200
        backup = client.get("/api/backup").json()
        assert client.post("/api/backups/restore", json={"confirm": True, "backup": backup}).status_code == 200
        assert client.get("/api/me").status_code == 200
        with sqlite3.connect(tmp_path / "pensieve.db") as database:
            assert database.execute("SELECT count(*) FROM sessions").fetchone()[0] == 1
        diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-10-19"}).json()
        saved = client.put(f'/api/diaries/{diary["id"]}/draft', json={
            "body": "离线桌面记录", "expected_version": diary["draft"]["draft_version"],
        })
        assert saved.status_code == 200
        with client.stream("GET", "/api/events") as stream:
            assert stream.status_code == 200
            # A new stream can replay events emitted before the subscription.
            assert any(line == ": connected" for line in stream.iter_lines())
        first_token = ready["token"]
    with sqlite3.connect(tmp_path / "pensieve.db") as database:
        assert database.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0
    with running_desktop(tmp_path, stop=None) as (client, ready):
        assert ready["token"] != first_token
        assert client.get("/api/me", headers={"x-pensieve-desktop-token": first_token}).status_code == 403
        diary = client.post("/api/diaries/ensure", json={"diary_date": "2026-10-19"}).json()
        assert diary["draft"]["body"] == "离线桌面记录"
    with sqlite3.connect(tmp_path / "pensieve.db") as database:
        assert database.execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


def test_desktop_startup_failure_is_nonzero_without_handshake(tmp_path):
    env = desktop_env(tmp_path)
    env["PENSIEVE_DB"] = str(tmp_path)
    result = subprocess.run([sys.executable, "-m", "server.desktop"], cwd=ROOT, env=env,
                            input="stop\n", capture_output=True, text=True, encoding="utf-8", timeout=15)
    assert result.returncode != 0
    assert result.stdout == ""
    assert "Desktop service failed" in result.stderr
    assert "inherited-password" not in result.stderr


def test_pi_uses_packaged_runtime_and_electron_node(monkeypatch, tmp_path):
    from server import agent_runtime

    captured = {}

    def run(command, **kwargs):
        captured.update(command=command, **kwargs)
        return subprocess.CompletedProcess(command, 0, stdout='{"choices": []}', stderr="")

    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME", "pi")
    monkeypatch.setenv("PENSIEVE_AGENT_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("PENSIEVE_NODE_BIN", "/applications/Pensieve")
    monkeypatch.setenv("ELECTRON_RUN_AS_NODE", "1")
    monkeypatch.setattr(agent_runtime.subprocess, "run", run)
    payload = {"messages": [{"role": "user", "content": "今天写了一篇日记 🌱"}]}
    assert agent_runtime.complete(payload, "https://model.invalid", "secret", kind="assist", timeout=1) == {"choices": []}
    assert captured["command"] == ["/applications/Pensieve", str(tmp_path / "runtime.mjs")]
    assert captured["cwd"] == tmp_path
    assert captured["env"]["ELECTRON_RUN_AS_NODE"] == "1"
    assert captured["encoding"] == "utf-8"
    assert "今天写了一篇日记 🌱" in captured["input"]


def test_desktop_waits_for_worker_before_session_and_database_cleanup(monkeypatch):
    from server import desktop, main
    from server.jobs import JobWorker
    import uvicorn

    finished = threading.Event()
    cleanup = []
    database = SimpleNamespace(create_session=lambda **kwargs: {"token": "session"})
    worker = JobWorker(database)

    def pending_work():
        worker._stop.wait(2)
        time.sleep(0.02)
        finished.set()

    def delete_session(token):
        assert finished.is_set() and not worker._thread.is_alive()
        cleanup.append("session")

    database.delete_session = delete_session
    database.close = lambda: cleanup.append("database")
    original_stop = worker.stop

    def stop(timeout=5):
        assert timeout is None
        original_stop(timeout)

    worker.stop = stop
    worker._thread = threading.Thread(target=pending_work, daemon=True)
    worker._thread.start()
    monkeypatch.setattr(main, "app", SimpleNamespace(state=SimpleNamespace(db=database, job_worker=worker)))
    monkeypatch.setattr(desktop, "_watch_parent", lambda server: None)
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, **kwargs: None)
    monkeypatch.setenv("PENSIEVE_AUTH_PASSWORD", "test-owned")
    desktop.main()
    assert cleanup == ["session", "database"]
