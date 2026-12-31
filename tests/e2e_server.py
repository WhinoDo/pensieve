"""Local-only browser fixture supporting both Python FastAPI and compiled Rust ``pensieve-server``.

可选环境变量（默认行为与 Playwright E2E 完全一致）：
- ``PENSIEVE_E2E_BACKEND``：后端实现，``python``（默认，保持既有 FastAPI 夹具）或 ``rust``
  （启动编译版 ``target/release/pensieve-server``，开启 ``PENSIEVE_THINKING_MOCK=1`` 与
  ``PENSIEVE_OFFLINE=1``，并在退出时优雅回收进程与临时目录）。
- ``PENSIEVE_E2E_LOG``：写入 JSONL 请求/模型事件（只记方法、路径、状态、耗时，不记请求体），
  便于离线分析网络/AI 时间线。
- ``PENSIEVE_E2E_DATA_DIR``：改用固定目录保存临时 SQLite（默认仍是一次性临时目录），
  方便复现同一份合成夹具。
- ``PENSIEVE_E2E_TLS_CERT`` / ``PENSIEVE_E2E_TLS_KEY``：同时设置时以 HTTPS 提供夹具
  （仅用于本机 loopback 自签名测试证书，仅 Python 夹具支持）。
- ``PENSIEVE_E2E_CLOCK_NONCE``：开启只读时钟端点 ``GET /__t03/clock?nonce=<hex>``，并把该
  nonce 写进 ``server_start`` 日志事件。该端点**只存在于本测试夹具**（不进生产 app/server），
  绑定本次校准 nonce，用于 T03 真实往返夹逼；未设置时端点返回 404，不做时钟交换。
"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ACCESS_LOG = Path(os.environ['PENSIEVE_E2E_LOG']) if os.environ.get('PENSIEVE_E2E_LOG') else None
# 只读时钟交换：仅隔离夹具、且必需与本次 T03 校准的 nonce 一致。
CLOCK_NONCE = os.environ.get('PENSIEVE_E2E_CLOCK_NONCE')
REPO_ROOT = Path(__file__).resolve().parent.parent
RUST_BINARY_NAME = 'pensieve-server.exe' if os.name == 'nt' else 'pensieve-server'


def _is_rust_binary_stale(repo_root: Path, binary_path: Path) -> bool:
    if not binary_path.is_file():
        return True
    bin_mtime = binary_path.stat().st_mtime
    for top_file in (repo_root / 'Cargo.toml', repo_root / 'Cargo.lock'):
        if top_file.is_file() and top_file.stat().st_mtime > bin_mtime:
            return True
    crates_dir = repo_root / 'crates'
    if crates_dir.is_dir():
        for root, dirs, files in os.walk(crates_dir):
            dirs[:] = [d for d in dirs if d not in ('target', '.git', 'node_modules', 'tests')]
            for name in files:
                if name.endswith('.rs') or name == 'Cargo.toml':
                    if (Path(root) / name).stat().st_mtime > bin_mtime:
                        return True
    return False


def _ensure_rust_binary(repo_root: Path) -> Path:
    binary_path = repo_root / 'target' / 'release' / RUST_BINARY_NAME
    if _is_rust_binary_stale(repo_root, binary_path):
        print(
            '[e2e_server] target/release/pensieve-server missing or stale; running cargo build --release -p pensieve-server',
            file=sys.stderr,
            flush=True,
        )
        subprocess.run(
            ['cargo', 'build', '--release', '-p', 'pensieve-server'],
            cwd=repo_root,
            check=True,
        )
    if not binary_path.is_file():
        raise SystemExit(f'Rust binary not found after build: {binary_path}')
    return binary_path


def _run_rust_server() -> None:
    if os.environ.get('PENSIEVE_E2E_TLS_CERT') or os.environ.get('PENSIEVE_E2E_TLS_KEY'):
        raise SystemExit('PENSIEVE_E2E_BACKEND=rust 暂不支持 TLS 夹具参数')
    binary_path = _ensure_rust_binary(REPO_ROOT)
    port = int(os.environ.get('PENSIEVE_TEST_PORT', '8096'))
    data_dir = os.environ.get('PENSIEVE_E2E_DATA_DIR')
    context = nullcontext(data_dir) if data_dir else tempfile.TemporaryDirectory(prefix='pensieve-rust-e2e-')

    with context as temp:
        temp_path = Path(temp)
        temp_path.mkdir(parents=True, exist_ok=True)
        db_path = temp_path / 'app.db'
        plugin_data = os.environ.get('PENSIEVE_PLUGIN_DATA') or str(temp_path / 'plugin-data')
        lite_registry = os.environ.get('PENSIEVE_LITE_REGISTRY_PATH') or str(Path(plugin_data) / 'lite-stores.json')
        Path(plugin_data).mkdir(parents=True, exist_ok=True)

        env = os.environ.copy()
        for external_key in (
            'PENSIEVE_LLM_BASE_URL',
            'PENSIEVE_LLM_API_KEY',
            'PENSIEVE_DEEP_API_BASE_URL',
            'PENSIEVE_DEEP_API_KEY',
            'PENSIEVE_DECISION_BASE_URL',
        ):
            env.pop(external_key, None)

        env.update(
            PENSIEVE_HOST='127.0.0.1',
            PENSIEVE_PORT=str(port),
            PENSIEVE_DATA_DIR=str(temp_path),
            PENSIEVE_DB=str(db_path),
            PENSIEVE_AUTH_PASSWORD=os.environ.get('PENSIEVE_AUTH_PASSWORD') or 'e2e-pass',
            PENSIEVE_THINKING_MOCK='1',
            PENSIEVE_OFFLINE='1',
            PENSIEVE_THINKING_MOCK_DELAY_MS=os.environ.get('PENSIEVE_THINKING_MOCK_DELAY_MS', '25'),
            PENSIEVE_PLUGIN_DATA=plugin_data,
            PENSIEVE_LITE_REGISTRY_PATH=lite_registry,
        )

        proc = subprocess.Popen(
            [
                str(binary_path),
                '--host',
                '127.0.0.1',
                '--port',
                str(port),
                '--data-dir',
                str(temp_path),
                '--db',
                str(db_path),
            ],
            cwd=REPO_ROOT,
            env=env,
        )
        stop_requested = threading.Event()

        def _handle_signal(_signum: int, _frame: object) -> None:
            stop_requested.set()
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_signal)
        prev_sigint = signal.signal(signal.SIGINT, _handle_signal)
        try:
            while proc.poll() is None and not stop_requested.is_set():
                try:
                    proc.wait(timeout=0.25)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                except OSError:
                    pass
        if not stop_requested.is_set() and proc.returncode not in (0, None):
            raise SystemExit(proc.returncode)


def log_event(record: dict) -> None:
    if ACCESS_LOG is None:
        return
    ACCESS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with ACCESS_LOG.open('a', encoding='utf-8') as fh:
        fh.write(json.dumps({'ts': time.time(), **record}, ensure_ascii=False) + '\n')


class ModelHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        started = time.monotonic()
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        prompt = json.dumps(body.get('messages'), ensure_ascii=False)
        quote = '我平时喜欢安静的工作环境。'
        if '从日记中提取本人面对的决策事件' in prompt:
            episodes = [{'quote': '改方案和散步之间', 'options': ['改方案', '散步'], 'observed': '散步', 'observed_quote': '我选了散步。'}] if '改方案和散步之间' in prompt else []
            if '读书和跑步之间' in prompt:
                episodes.append({'quote': '读书和跑步之间', 'options': ['读书', '跑步'], 'observed': '读书', 'observed_quote': '选了读书。'})
            content = json.dumps({'episodes': episodes}, ensure_ascii=False)
        elif '个人数据集整理助手' in prompt:
            content = json.dumps([{'kind': 'preference', 'payload': {'topic': '工作环境', 'preferred': '安静'},
                                 'statement_type': 'explicit_statement', 'evidence': [{'block': '内容', 'quote': quote}]}] if quote in prompt else [], ensure_ascii=False)
        else:
            content = json.dumps({'suggestion': '当时我主要考虑的是……', 'layer': 'completion'}, ensure_ascii=False)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.end_headers()
        frame = {'id': 'fixture', 'object': 'chat.completion.chunk', 'created': 0, 'model': 'fixture'}
        for choices in ([{'index': 0, 'delta': {'role': 'assistant', 'content': content}, 'finish_reason': None}], [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]):
            self.wfile.write(('data: '+json.dumps({**frame, 'choices': choices})+'\n\n').encode())
        self.wfile.write(b'data: [DONE]\n\n')
        log_event({'kind': 'model_call', 'path': self.path,
                   'duration_ms': round((time.monotonic() - started) * 1000, 3), 'prompt_chars': len(prompt)})


def main():
    backend = os.environ.get('PENSIEVE_E2E_BACKEND', 'python').strip().lower()
    if backend == 'rust':
        _run_rust_server()
        return
    if backend != 'python':
        raise SystemExit(f'Unsupported PENSIEVE_E2E_BACKEND={backend!r}; expected "python" or "rust"')

    import uvicorn
    from fastapi.responses import JSONResponse

    tls_cert = os.environ.get('PENSIEVE_E2E_TLS_CERT')
    tls_key = os.environ.get('PENSIEVE_E2E_TLS_KEY')
    if bool(tls_cert) != bool(tls_key):
        raise SystemExit('PENSIEVE_E2E_TLS_CERT 与 PENSIEVE_E2E_TLS_KEY 必须同时设置')
    tls_kwargs = {'ssl_certfile': tls_cert, 'ssl_keyfile': tls_key} if tls_cert else {}
    data_dir = os.environ.get('PENSIEVE_E2E_DATA_DIR')
    context = nullcontext(data_dir) if data_dir else tempfile.TemporaryDirectory(prefix='pensieve-browser-fixture-')
    with context as temp:
        model = ThreadingHTTPServer(('127.0.0.1', 0), ModelHandler)
        threading.Thread(target=model.serve_forever, daemon=True).start()
        os.environ.update(PENSIEVE_DB=str(Path(temp)/'app.db'), PENSIEVE_LLM_BASE_URL=f'http://127.0.0.1:{model.server_port}/v1',
                          PENSIEVE_LLM_API_KEY='test-only', PENSIEVE_LLM_MODEL='fixture', PENSIEVE_AGENT_RUNTIME='pi', PENSIEVE_AUTH_PASSWORD='e2e-pass', PENSIEVE_JOB_POLL_SECONDS='0.2')
        os.environ.setdefault('PENSIEVE_THINKING_MOCK', '1')
        os.environ.setdefault('PENSIEVE_THINKING_MOCK_DELAY_MS', '25')
        from server.main import create_app
        app = create_app()
        if ACCESS_LOG is not None:
            @app.middleware('http')
            async def _access_log(request, call_next):
                started = time.monotonic()
                response = await call_next(request)
                log_event({'kind': 'http', 'method': request.method, 'path': request.url.path,
                           'status': response.status_code, 'duration_ms': round((time.monotonic() - started) * 1000, 3)})
                return response
        log_event({'kind': 'server_start', 'model_port': model.server_port,
                   'frontend_dist': os.environ.get('PENSIEVE_FRONTEND_DIST') or 'frontend/dist (default)',
                   'tls': bool(tls_kwargs), 'clock_nonce': CLOCK_NONCE})
        # 测试夹具自带的只读时钟端点：不注册生产 API、不修改任何系统时钟，
        # 只把夹具进程当前的 wall/monotonic 读数原样返回，供真实 RTT 夹逼使用。
        # 最后注册 → 位于访问日志中间件之外，校准请求不会污染服务端网络时间线。
        @app.middleware('http')
        async def _clock_endpoint(request, call_next):
            if request.url.path != '/__t03/clock':
                return await call_next(request)
            if not CLOCK_NONCE:
                return JSONResponse({'error': 'clock_endpoint_disabled'}, status_code=404)
            if request.query_params.get('nonce', '') != CLOCK_NONCE:
                return JSONResponse({'error': 'nonce_mismatch'}, status_code=409)
            return JSONResponse({
                'kind': 't03_clock_read',
                'nonce': CLOCK_NONCE,
                'wall_ns': time.time_ns(),
                'mono_ns': time.monotonic_ns(),
                'precision_ns': 1,
            })
        try:
            uvicorn.run(app, host='127.0.0.1', port=int(os.environ.get('PENSIEVE_TEST_PORT', '8096')), **tls_kwargs)
        finally:
            model.shutdown()


if __name__ == '__main__':
    main()
