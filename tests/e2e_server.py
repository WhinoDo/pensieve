"""Local-only browser fixture using the real Pi transport with a deterministic model server.

可选环境变量（默认行为与 Playwright E2E 完全一致）：
- ``PENSIEVE_E2E_LOG``：写入 JSONL 请求/模型事件（只记方法、路径、状态、耗时，不记请求体），
  便于离线分析网络/AI 时间线。
- ``PENSIEVE_E2E_DATA_DIR``：改用固定目录保存临时 SQLite（默认仍是一次性临时目录），
  方便复现同一份合成夹具。
- ``PENSIEVE_E2E_TLS_CERT`` / ``PENSIEVE_E2E_TLS_KEY``：同时设置时以 HTTPS 提供夹具
  （仅用于本机 loopback 自签名测试证书）。
- ``PENSIEVE_E2E_CLOCK_NONCE``：开启只读时钟端点 ``GET /__t03/clock?nonce=<hex>``，并把该
  nonce 写进 ``server_start`` 日志事件。该端点**只存在于本测试夹具**（不进生产 app/server），
  绑定本次校准 nonce，用于 T03 真实往返夹逼；未设置时端点返回 404，不做时钟交换。
"""
import json
import os
import tempfile
import threading
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import uvicorn
from fastapi.responses import JSONResponse

ACCESS_LOG = Path(os.environ['PENSIEVE_E2E_LOG']) if os.environ.get('PENSIEVE_E2E_LOG') else None
# 只读时钟交换：仅隔离夹具、且必需与本次 T03 校准的 nonce 一致。
CLOCK_NONCE = os.environ.get('PENSIEVE_E2E_CLOCK_NONCE')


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
