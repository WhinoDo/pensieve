"""后台任务处理器：从 jobs 表领取任务并执行。

第一版作为 FastAPI 生命周期内受管理的工作循环（计划 §11.2）。
执行阶段至少一次，最终写入靠 jobs 幂等键与事务保证业务幂等。
模型网络调用发生在数据库事务之外。
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import uuid
from typing import Any

from .events import EventBus, get_default_bus
from .extract_personal import MODEL_NOT_CONFIGURED_MESSAGE

logger = logging.getLogger(__name__)

POLL_INTERVAL = float(os.environ.get("PENSIEVE_JOB_POLL_SECONDS", "2"))
LEASE_TTL = int(os.environ.get("PENSIEVE_JOB_LEASE_TTL", "300"))


class JobWorker:
    """串行任务循环：一次只处理一个任务，避免本地 SQLite 写冲突。"""

    def __init__(
        self,
        database: Any,
        handlers: dict[str, Any] | None = None,
        event_bus: EventBus | None = None,
    ):
        self.db = database
        self.handlers = handlers or {}
        self.stage_handlers: dict[tuple[str, str], tuple[Any, Any]] = {}
        # 这些 handler 在业务事务内自行写任务终态（业务与成功结果同事务提交）。
        # worker 不能再 finish：重复写会把已提交的结果/请求身份覆盖成空。
        self.finalizing_handlers: set[str] = set()
        # 需要保留冻结请求身份的特殊终态处理器（如旧 diary_extract）：不由通用
        # max_attempts 分支用 result=None 覆盖其 result_json。
        self.preserve_identity_kinds: set[str] = set()
        self.event_bus = event_bus or get_default_bus()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.worker_id = f"worker-{uuid.uuid4().hex[:8]}"

    def register(
        self,
        kind: str,
        handler: Any,
        *,
        finalizes: bool = False,
        enforce_max_attempts: bool = True,
    ) -> None:
        """注册处理器；``finalizes`` 表示 handler 已自行在业务事务内写终态。"""
        self.handlers[kind] = handler
        if finalizes:
            self.finalizing_handlers.add(kind)
        else:
            self.finalizing_handlers.discard(kind)
        if enforce_max_attempts:
            self.preserve_identity_kinds.discard(kind)
        else:
            self.preserve_identity_kinds.add(kind)

    def register_stage(self, step: str, handler: Any, validate: Any, *, recipe_version: str) -> None:
        """Opt in only when a stage implementation and its output validator exist."""
        if step not in {'extract', 'validate'} or not recipe_version.strip() or not callable(handler) or not callable(validate):
            raise ValueError('未知处理阶段')
        self.stage_handlers[(recipe_version, step)] = (handler, validate)

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="pensieve-jobs", daemon=True)
        self._thread.start()
        logger.info("job worker started: %s", self.worker_id)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=timeout)

    def _emit(self, job: dict[str, Any], status: str, error_code: str | None = None) -> None:
        revision_id = job.get("input_ref")
        self.event_bus.publish(
            job_id=job.get("id", ""),
            kind=job.get("kind", ""),
            status=status,
            revision_id=revision_id if isinstance(revision_id, str) else None,
            error_code=error_code,
        )

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                processed = self.run_once()
            except Exception:  # noqa: BLE001 - worker 不能因单次异常退出
                logger.exception("job worker iteration failed")
                processed = False
            if not processed:
                self._stop.wait(POLL_INTERVAL)

    def run_once(self) -> bool:
        """处理一个可执行任务；返回是否处理了任务。"""
        job = self._next_job()
        if not job:
            return False
        if job['attempts'] > job['max_attempts'] and job['kind'] not in self.preserve_identity_kinds:
            changed = self.db.finish_job(job['id'], 'failed', lease=job, error_code='max_attempts')
            if changed:
                self._emit(job, 'failed', error_code='max_attempts')
            return True
        self._emit(job, "running")
        handler = self.handlers.get(job["kind"])
        if not handler and not job["run_id"]:
            finished = self.db.finish_job(job['id'], 'failed', lease=job, error_code='no_handler')
            if finished:
                self._emit(job, 'failed', error_code='no_handler')
            return True
        try:
            if job['run_id']:
                from .judgments.repository import JudgmentRepository
                stage_handler, validate = self.stage_handlers[(job['recipe_version'], job['step'])]
                previous = None
                if job['step'] == 'validate':
                    prior = self.db.find_job('judgment_stage', f"{job['run_id']}:extract")
                    previous = json.loads(prior['result_json'])
                # Network calls and output validation stay outside the commit transaction.
                result = validate(stage_handler(job, previous))
                finished = JudgmentRepository(self.db).complete_stage(job, result)
            else:
                result = handler(job)
                if job["kind"] in self.finalizing_handlers:
                    # handler 与业务写入同事务写终态；这里只读回真实终态，绝不重复 finish。
                    current = self.db.get_job(job["id"])
                    finished = (
                        current
                        if current and current["status"] not in {"queued", "running"}
                        else None
                    )
                else:
                    finished = self.db.finish_job(
                        job['id'], 'succeeded', lease=job,
                        result_ref=(result or {}).get('result_ref') if isinstance(result, dict) else None,
                        result=result if isinstance(result, dict) else None,
                    )
            # Extraction commits its business writes and success atomically.
            if finished is None:
                if job["kind"] in self.finalizing_handlers:
                    # 自行收尾的 handler 保留冻结身份；收尾故障由原租约过期后恢复。
                    return True
                # complete_stage 返回 None 有两种含义，不能一律静默：
                #   1) 租约已丢 —— 另一个 worker 正在处理，绝不能碰这条 job
                #   2) 该 run 已进终态（stale/cancelled/...）—— job 会永远停在
                #      running，直到租约清扫器回收。必须显式收尾并发终态事件。
                if self.db.job_lease_is_current(job):
                    changed = self.db.finish_job(
                        job['id'], 'cancelled', lease=job,
                        error_code='run_terminal', error_detail='处理链已进入终态，阶段未写入',
                    )
                    if changed:
                        self._emit(job, 'cancelled')
            elif finished.get('lease_generation') == job['lease_generation']:
                # 只在本次终态写入真正生效时才发事件：写入失败再回读 job，
                # 会把过期租约下的旧状态（如 running）当成结果重播。
                self._emit(job, finished.get('status', 'succeeded'), error_code=finished.get('error_code'))
        except Exception as exc:  # noqa: BLE001
            retryable = _is_retryable(exc)
            detail = MODEL_NOT_CONFIGURED_MESSAGE if str(exc) == MODEL_NOT_CONFIGURED_MESSAGE else ('连接暂时失败，请稍后重试' if retryable else '处理失败，请重试')
            if retryable and job['attempts'] < job['max_attempts']:
                changed = self.db.requeue_job(job['id'], error_code='retryable', error_detail=detail, lease=job)
            else:
                changed = self.db.finish_job(job['id'], 'failed', lease=job,
                                             error_code='max_attempts' if retryable else 'permanent', error_detail=detail)
            if changed:
                self._emit(job, changed['status'], error_code=changed['error_code'])
            # Model/provider errors may contain diary text; retain the category only.
            logger.warning('job %s failed: %s', job['id'], type(exc).__name__)
        return True

    def _next_job(self) -> dict[str, Any] | None:
        candidates = self.db.runnable_jobs(limit=30, stage_keys=tuple(self.stage_handlers))
        for job in candidates:
            if job["status"] not in {"queued", "running"}:
                continue
            leased = self.db.lease_job(job["id"], self.worker_id, ttl_seconds=LEASE_TTL, stage_keys=tuple(self.stage_handlers))
            if leased:
                return leased
        return None


HTTP_STATUS_TOKEN_RE = re.compile(r"\b(?:429|502|503)\b")


def _is_retryable(exc: Exception) -> bool:
    # 结构化标记优先：ModelCallError 直接给出可重试性，agent_runtime 归一化时
    # 不会把它抹平。只有没有标记的旧异常才回退到文案猜测。
    marker = getattr(exc, "retryable", None)
    if isinstance(marker, bool):
        return marker
    name = type(exc).__name__
    if name in {"TimeoutError", "ConnectError", "ReadTimeout", "ConnectTimeout", "RemoteProtocolError"}:
        return True
    text = str(exc).lower()
    if any(token in text for token in ("timeout", "connection", "temporarily")):
        return True
    # 状态码按整词匹配：否则 "rev-4290" 这类标识里的数字会被当成 429 误判可重试
    return bool(HTTP_STATUS_TOKEN_RE.search(text))
