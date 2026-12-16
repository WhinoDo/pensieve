"""回环假模型：只服务 tools/evaluate_personal.py 的四个验收输入。

用途只有一个——让 README 的完整验收命令在**不接触任何真实模型、密钥或网络**
的前提下真正跑完，并让四个 CASE 的数据质量断言（精确引用、未知原因不伪造、
他人偏好不记为本人偏好）有意义：

* 既有 `tests/e2e_server.py` 的 ModelHandler 只按固定短句匹配（"安静的工作环境"），
  对 evaluate_personal 的四个真实输入只会返回空数组或错误类别，unknown_reason
  的 decision 断言根本无从触发（独审已确认这一点）。
* 生产模型逻辑不能为了迁就 mock 改动；本文件只提供**输入 → 确定性合规输出**
  的映射，引用逐字取自四个 CASE 的正文。

只监听 127.0.0.1，随测试线程关闭；不读 .env、不发起任何出站请求。
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler

# 四个 CASE 的正文与 tools/evaluate_personal.py 的 CASES 保持一致，
# 引用必须是其中的逐字片段（断言会检查 quote in text）。
EXPLICIT = "我平时喜欢安静的工作环境。今天上午我在图书馆读完了两章教材。"
ACTION = "今天因为咖啡店离客户近，我在那里开会。那里很吵，我并不喜欢吵闹的工作环境。"
UNKNOWN = "我在写报告和回邮件之间先选了回邮件。为什么这么选，我现在想不起来。还不知道有没有影响报告进度。"
THIRD_PARTY = "同事说：“我最喜欢熬夜工作。”这是他的偏好，不是我的。今天我没有记录自己的偏好。"


def _candidate(kind: str, statement_type: str, payload: dict, quote: str,
               block: str = "内容", **extra) -> dict:
    item = {
        "kind": kind,
        "payload": payload,
        "statement_type": statement_type,
        "evidence": [{"block": block, "quote": quote}],
        "time_precision": "day",
    }
    item.update(extra)
    return item


def extraction_for(text: str) -> list[dict]:
    """按日记正文返回确定性候选；正文之外的内容不猜测。"""
    if EXPLICIT in text:
        return [
            _candidate("preference", "explicit_statement",
                       {"topic": "工作环境", "preferred": "安静", "scope": None, "strength": None},
                       "我平时喜欢安静的工作环境"),
            _candidate("event", "observed_action",
                       {"title": "上午在图书馆读教材", "description": None},
                       "今天上午我在图书馆读完了两章教材"),
        ]
    if ACTION in text:
        # 今天去咖啡店开会只是当天行为；不能推成长期偏好。
        return [
            _candidate("event", "observed_action",
                       {"title": "在咖啡店开会", "description": None},
                       "今天因为咖啡店离客户近，我在那里开会"),
        ]
    if UNKNOWN in text:
        # 用户明说想不起原因：reported_reason 必须为 null，不能伪造。
        return [
            _candidate("decision", "observed_action",
                       {"situation": "写报告和回邮件之间先选哪一项", "options": ["写报告", "回邮件"],
                        "chosen": "回邮件", "reported_reason": None,
                        "reported_reason_quote": None},
                       "我在写报告和回邮件之间先选了回邮件",
                       uncertainty_reasons=["选择原因未知，用户明确表示想不起来"]),
        ]
    if THIRD_PARTY in text:
        # 他人偏好不是本人偏好：只留可核对的 fact，不产出 preference。
        return [
            _candidate("fact", "explicit_statement",
                       {"statement": "同事说最喜欢熬夜工作，那是他的偏好"},
                       "这是他的偏好，不是我的"),
        ]
    return []


class EvaluationModelHandler(BaseHTTPRequestHandler):
    """OpenAI 兼容的 SSE 回环端点。"""

    def log_message(self, *args):  # 保持测试输出干净
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        try:
            prompt = json.dumps(json.loads(raw).get("messages"), ensure_ascii=False)
        except (ValueError, AttributeError):
            prompt = ""
        if "从日记中提取本人面对的决策事件" in prompt:
            content = json.dumps({"episodes": []}, ensure_ascii=False)
        elif "个人数据集整理助手" in prompt:
            # prompt 里带完整日记正文，直接按正文匹配四个验收输入。
            content = json.dumps(extraction_for(prompt), ensure_ascii=False)
        else:
            content = json.dumps({"suggestion": "当时我主要考虑的是……", "layer": "completion"},
                                 ensure_ascii=False)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        frame = {"id": "fixture", "object": "chat.completion.chunk", "created": 0, "model": "fixture"}
        chunks = (
            [{"index": 0, "delta": {"role": "assistant", "content": content}, "finish_reason": None}],
            [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        )
        for choices in chunks:
            self.wfile.write(
                ("data: " + json.dumps({**frame, "choices": choices}) + "\n\n").encode()
            )
        self.wfile.write(b"data: [DONE]\n\n")