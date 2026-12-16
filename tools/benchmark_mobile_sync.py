#!/usr/bin/env python3
"""T14 D3 专用执行入口：合法种子 → 真实协议快照/增量/详情 → 独立完整对账。

这不是通用 benchmark 框架，也不是 T14/T15/T16 完成证明。它只做四件事，全部
复用既有生产入口与标准库（不新增依赖、不起监听服务、不叫 HTTP）：

``seed``
    把 ``tools/android/generate_fixtures.py`` 的 D3 中间格式按冻结配方
    ``d3-unconfirmed-v2`` 适配成**真实领域行**：``Database.insert_diary`` /
    ``create_revision`` 后复用 ``create_revision`` 已冻结的 revision segments
    逐段构造合法 Evidence，再经 ``JudgmentRepository.save_case`` 保存
    ``label=None``、``usage.training=false``、``confirmed=false`` 的待确认案例。
    真实业务写按固定 32 条（``SEED_BATCH_SIZE``）有界小批共用一次事务，不改预算/校验/验收。
    纯空白原引用（7 条）按 v2 配方另取**真实相邻上下文片段**承载，原 ID/范围/
    UTF-16/count/quote hash/完整正文全部保留，原空白与补充上下文在 manifest 里
    分列，不 strip/不丢记录/不伪造 label。九类补充旅程用真实领域入口准备，
    1,762,945B 七页大 case 只做配方级别的另列核对（不冒充 D3 轮次）。

``run``
    冷 bootstrap（可选真实 legacy 形状备份恢复）+ N 个 ready 新服务进程轮：
    每轮用**独立自有库 + 新 PID**（源库一致复制成预热副本，ready 轮再各自复制；
    冷轮从冻结旧形状备份恢复），无快照基线真实写 → 独立写者进程（go 在 create
    之前释放、5Hz、真实提交回执、冻结 300 次）→ 全量快照分页（逐块真实
    ``read_detail``）→ 固定 H2 complete → (H,H2] 整组增量 → 独立一致读参考影像 →
    完整 wire 投影/详情/生命周期/墓碑/generation 逐类计数+hash 与总 hash 对账。
    镜像只消费协议响应（生命周期从 wire 业务字段派生，快照外壳 active 不作业务
    状态）；参考只读真实业务行、不可变版本与登记元数据，两边都不调用生产
    ``build_wire_projection`` / ``capture_detail``，也不抄 ``sync_projection``。

``self-check``
    三个必须被真实消费路径识别的反例：(1) (H,H2] 里一条真实更新没被应用、
    镜像保留 H 的旧状态；(2) 真实协议页少一行（半组）被同一消费路径拒绝；
    (3) 合法真实正文被改写并把自身详情 hash 一并重签。三者全部 True 才算通过，
    缺样本（None）一律按不合格处理，不允许 ``all()`` 过滤掉空集合。

``cold-prepare``
    把一份**尚未 ready**（read_model_version=0）的合法种子库按**明确旧备份
    shape**（默认 v6，只导出迁移 6 冻结的列集合 + 真实 checksum）导出为真实
    备份 JSON，导出后立即恢复到临时库核 integrity/领域引用，供
    ``run --cold-from-backup`` 作为冷 bootstrap 来源。v7 包不算冻结旧形状冷源。

计量口径（全部是观察值，不是 Root 冻结门槛的替代品）：Linux PID
``/proc/<pid>/status`` 的 VmRSS/VmHWM、至少 50ms 的同刻采样（逐次原始样本落盘，
含真实起止时戳/间隔/读数失败/进程已退出）、自有目录+DB/journal+仍打开已 unlink
文件的磁盘峰值与最低空闲，以及区分「同一连接 RLock 连续占用（重入不覆盖外层
起点）」「首条真实写语句到外层 commit/release 的连续写区（含等待，只作上界）」
「SAVEPOINT 进入」的最小专用接缝。生产轮采样跑在**独立采样子进程**里（最小
有界控制通道），采样进程自身 RSS 与已 unlink FD 也计入 total，service VmHWM
仍单独看服务 PID。冷备份解析/恢复与 ready 预热基线跑在**独立准备子进程**，
只交小 JSON 回执，避免受测服务/采样/writer 继承准备阶段内存与 SQLite 句柄。
缺少证据的项在 qualification 里明确不合格，不输出默认
ok=true，也不把配置的 50ms 或 0 读数当成已观察。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import math
import multiprocessing
import os
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from server.db import Database  # noqa: E402
from server.judgments.repository import JudgmentRepository  # noqa: E402
from server.sync import bootstrap, details, service, snapshots  # noqa: E402
from server.sync.repository import SyncRepository  # noqa: E402
from server.sync.schema import ENTITY_TYPES, canonical_json  # noqa: E402

RECIPE_V1 = "d3-unconfirmed-v1"
RECIPE = "d3-unconfirmed-v2"
OWNER = "pensieve"
READ_MODEL_VERSION = 1

# Root 冻结的 D3 工程门槛（docs/reviews/android-native/t14-d3-qualification-budget.md）。
READY_ROUNDS = 3
MIN_WRITER_OPS = 300
WRITER_HZ = 5.0
BASELINE_WRITES = 100
ROUND_MAX_SECONDS = 120.0
COLD_MAX_SECONDS = 300.0
SERVICE_VMHWM_MAX_BYTES = 512 * 1024 * 1024
TOTAL_RSS_MAX_BYTES = 1024 * 1024 * 1024
DISK_PEAK_MAX_BYTES = 8 * 1024 * 1024 * 1024
DISK_FREE_MIN_BYTES = 2 * 1024 * 1024 * 1024
MEM_AVAILABLE_MIN_BYTES = 2 * 1024 * 1024 * 1024
SAMPLE_INTERVAL_SECONDS = 0.05
LOCK_BLOCK_MAX_MS = 250.0
# 冷写者持续覆盖（2026-10-19 §31）：持续循环的**调度保护**上界＝冷轮预算的
# 两倍。正式冷轮 300s 预算不变，这里只是防止子进程永远不退出。
COLD_WRITER_MAX_SECONDS = COLD_MAX_SECONDS * 2
# 5Hz 覆盖检查用的最大无写入间隙上限：沿用当前写阻塞上限，明确只用于冷写者
# 覆盖判定，不放宽任何原时延/锁门槛。
COLD_COVERAGE_MAX_GAP_MS = LOCK_BLOCK_MAX_MS
RECEIPT_P95_MAX_MS = 100.0
RECEIPT_WORST_MAX_MS = 1000.0
# 写者握手/真实 admission 的有界等待（不是预算，是调度超时）。
WRITER_READY_TIMEOUT_SECONDS = 120.0
WRITER_ADMISSION_TIMEOUT_SECONDS = 15.0
# 独立采样进程的有界控制等待（不是预算，是调度超时）：进入 ready 前必须
# 完成至少一次真实采样；逐命令 ACK、stop ACK 与子进程自己退出的收尾也都有界。
SAMPLER_READY_TIMEOUT_SECONDS = 60.0
SAMPLER_CONTROL_TIMEOUT_SECONDS = 30.0
SAMPLER_STOP_TIMEOUT_SECONDS = 120.0
SAMPLER_EXIT_TIMEOUT_SECONDS = 10.0
# 准备阶段（旧备份解析/恢复、预热基线）跑在独立子进程：完整 C 证据显示编排
# 父进程做完准备后 fork 出的受测服务/采样/writer 一开局就带着约 1.56GiB 继承
# 内存。准备进程退出后其大对象与 SQLite 句柄随之消失，父进程只收小 JSON
# 回执。下面是有界等待（调度超时，不是预算），不是对准备耗时的验收门槛。
PREPARE_CHILD_TIMEOUT_SECONDS = 1800.0
PREPARE_EXIT_TIMEOUT_SECONDS = 10.0
PREPARE_RECEIPT_NAME = "prepare.json"
PREPARE_CHILD_RECEIPT_NAME = "prepare-child.json"
# 磁盘读取失败归因：每次真实读取失败都要能分辨阶段/errno/异常类型/自有路径或
# PID-FD，但失败样本必须有界。总量仍以 ``disk_read_failures`` 计数为准，样本
# 只留前 8 条并在报告里显式标出截断；路径按固定长度截断，不写异常消息正文。
MAX_DISK_FAILURE_SAMPLES = 8
MAX_DISK_FAILURE_PATH_CHARS = 256

# 冻结大 case（契约 §7 / t14-read-contract）：只做事后另列核对。
SEVEN_PAGE_BYTES = 1_762_949
SEVEN_PAGE_HASH = "08b5b7516594afe316d48688f594e2bd01eeb2cc76d4903cc22f47b36e5ec0d0"
SEVEN_PAGE_COUNT = 7
SEVEN_PAGE_FIXTURE_PATH = "tests/fixtures/android/sync-contract.json"
SEVEN_PAGE_SCENARIO = "detail_over_512kib"

# 九类参考来源（docs/reviews/android-native/t14-d3-independent-reference-audit）。
NINE_CLASSES = tuple(ENTITY_TYPES)
# 两个真实导出域：名字取自参考影像的真实 detail.kind（个人导出 / 判断训练包）。
EXPORT_DOMAINS = ("personal_data", "judgment_package")
JUDGMENT_EXPORT_RECIPE = "judgment-export/1"
# 合成补充旅程的日记/案例明确标记：不冒称真实用户判断或模型输出。
SUPPLEMENT_JOURNEY_PROVENANCE = (
    "synthetic_supplement_journey_not_real_user_judgment"
)
SUPPLEMENT_JOURNEY_BODY = "合成补充旅程正文：我选择先散步，再回来写方案。"
# 纯空白原引用的 v2 补充说明（不得让读者以为原空白含判断）。
SUPPLEMENT_PROMPT = (
    "合成占位案例：原引用只有空白，以下引用为另取的原文上下文，"
    "不表示该空白包含判断或本人选择。"
)
SUPPLEMENT_ROLE = "supplementary_context_not_original_reference_or_observed_choice"

# 七页业务大案例：原 v4 协议样例（pensieve.synthetic-detail/4）保持全部冻结
# hash 与跨端负控；业务入口另建同等形状的**明确合成**案例。期望由 seed 时
# 真实业务行的 canonical 字节算出并冻结进 manifest，执行期只读、不重建基线。
SEVEN_PAGE_BUSINESS_MANIFEST_KIND = "pensieve.t14-seven-page-business/1"
SEVEN_PAGE_BUSINESS_PROVENANCE = (
    "synthetic_seven_page_business_journey_not_real_user_judgment"
)
SEVEN_PAGE_BUSINESS_TEMPLATE_VERSION = "synthetic-seven-page-business"
SEVEN_PAGE_BUSINESS_RECIPE = "synthetic-seven-page-business/1"
SEVEN_PAGE_BUSINESS_MIN_BYTES = 1_762_945
SEVEN_PAGE_BUSINESS_MAX_BYTES = 8 * 1024 * 1024
SEVEN_PAGE_CHUNK_BYTES = 256 * 1024
SEVEN_PAGE_BUSINESS_OPTIONS = 255
SEVEN_PAGE_BUSINESS_EVIDENCE = 265
SEVEN_PAGE_BUSINESS_REVISIONS = 12
SEVEN_PAGE_BUSINESS_CASE_VERSION = 3
SEVEN_PAGE_BUSINESS_BODY_MAX_CODE_POINTS = 50_000
SEVEN_PAGE_IDENTITY_FIELDS = (
    "provenance",
    "case_id",
    "case_version",
    "business_version",
    "outer_version",
    "detail_ref",
    "owner_id",
    "option_count",
    "evidence_count",
    "revision_count",
    "revisions",
    "case_status",
    "label_source_type",
    "training",
    "fixture",
    "fixture_sha256",
    "recipe",
    "synthetic",
    "real_user_judgment",
    "real_model_output",
)


class SeedError(RuntimeError):
    """输入/适配/领域入口不合法：明确失败，不跳过、不降级。"""


class Mismatch(RuntimeError):
    """参考影像与镜像不一致；由调用方决定退出码。"""


# —— 基础工具 ————————————————————————————————————————————————


def _canonical_bytes(value) -> bytes:
    return canonical_json(value).encode("utf-8")


def _sha(value) -> str:
    if isinstance(value, bytes):
        return hashlib.sha256(value).hexdigest()
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _sha_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _has_nonwhitespace(text: str) -> bool:
    return any(character not in "\r\n" and not character.isspace() for character in text)


def _read_jsonl(path: Path):
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            yield json.loads(line)


def _append_jsonl(path: Path, record: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")


def _write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, ensure_ascii=False, sort_keys=True, indent=1) + "\n",
        encoding="utf-8",
    )


def _file_fingerprint(path: Path) -> dict:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return {"bytes": size, "sha256": digest.hexdigest()}


def _proc_observation(pid: int) -> dict:
    """失败分类之后读取状态和身份；事后观测不参与退出/失败判定。"""
    observation = {
        "state": None, "starttime_ticks": None,
        "read_started_monotonic": time.monotonic(),
        "read_finished_monotonic": None, "read_error": None,
    }
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
        # comm 可含括号与空格；第 22 列是最后右括号之后的第 20 项。
        _, paren, tail = raw.rpartition(")")
        fields = tail.split() if paren else []
        if fields and fields[0] in {"R", "S", "D", "Z", "T", "t", "W", "X", "x", "K", "P", "I"}:
            observation["state"] = fields[0]
        if len(fields) > 19 and fields[19].isascii() and fields[19].isdigit():
            observation["starttime_ticks"] = int(fields[19])
        if observation["state"] is None or observation["starttime_ticks"] is None:
            observation["read_error"] = "malformed"
    except FileNotFoundError:
        observation["read_error"] = "missing"
    except PermissionError:
        observation["read_error"] = "permission"
    except OSError:
        observation["read_error"] = "unreadable"
    finally:
        observation["read_finished_monotonic"] = time.monotonic()
    return observation


def _disk_failure_sample(stage: str, error: BaseException, *, path=None,
                         pid=None, fd=None) -> dict:
    """一次真实读取失败的最小可归因证据：阶段、异常类型/errno、自有来源。

    ``path`` 是本轮自有目录/显式文件/空闲量路径，``pid``/``fd`` 是采样 PID 与
    ``/proc/<pid>/fd`` 项。不带异常消息正文，路径按上限截断，避免失败样本无界
    积累；调用方另按总数判定资格。

    带 PID 的样本额外带一个 ``proc_observation``（见 ``_proc_observation``）：
    那是失败分类之后才取的诊断观测，**不**参与分类，也不改变 stage/error/
    errno/pid/fd 这些原有字段；没有 PID 的失败（目录/显式文件/空闲量）不读
    ``/proc``，形状保持原样。
    """
    detail = {
        "stage": stage,
        "error": type(error).__name__,
        "errno": getattr(error, "errno", None),
    }
    if pid is not None:
        detail["pid"] = int(pid)
        try:
            detail["proc_observation"] = _proc_observation(int(pid))
        except Exception:
            # 观测本身出错也必须退回空壳：原失败计数、阶段计数与 stage/
            # error/errno/pid/fd 这些原字段都不能因此丢失。
            detail["proc_observation"] = {
                "state": None, "starttime_ticks": None,
                "read_started_monotonic": None, "read_finished_monotonic": None,
                "read_error": "unavailable",
            }
    if fd is not None:
        detail["fd"] = str(fd)[:64]
    if path is not None:
        text = str(path)
        detail["path"] = text[:MAX_DISK_FAILURE_PATH_CHARS]
        detail["path_truncated"] = len(text) > MAX_DISK_FAILURE_PATH_CHARS
    return detail


def _report_disk_failure(on_failure, stage: str, error: OSError, **source) -> None:
    if on_failure is None:
        return
    try:
        on_failure(_disk_failure_sample(stage, error, **source))
    except Exception:
        # 原读取失败已计数；诊断缺失由 samples_truncated 暴露，不能中断采样。
        pass


def _dir_scan(path: Path, seen: set | None = None, on_failure=None) -> tuple[int, int]:
    """遍历自有目录，返回 ``(字节数, 读取失败数)``；失败数不能被当成 0 字节。

    ``seen`` 收集已计过的 ``(st_dev, st_ino)``，让随后显式文件列表能按真实
    路径/inode 去重，而不是把同一文件（例如本轮自有 DB 及其 -wal/-shm）在
    目录递归与显式清单里各算一遍。``on_failure`` 收到每次真实读取失败的最小
    归因样本（见 ``_disk_failure_sample``）；字节/失败计数口径不变，失败也不会
    被诊断吞掉。
    """
    total = 0
    failures = 0
    if not path.exists():
        return 0, 0

    try:
        for child in path.rglob("*"):
            try:
                if child.is_file():
                    stat = child.stat()
                    total += stat.st_size
                    if seen is not None:
                        seen.add((stat.st_dev, stat.st_ino))
            except OSError as exc:
                # ``is_file`` 与 ``stat`` 是两次探测：退出时 proc 可能变化，
                # 这里只记录是哪一阶段失败，不把它解释成无害或清零。
                failures += 1
                _report_disk_failure(on_failure, "dir_entry_stat", exc, path=child)
                continue
    except OSError as exc:
        # 目录枚举本身失败（父目录在遍历中消失等）同样是真实读取失败，
        # 不能静默当成「扫到 0 字节」。
        failures += 1
        _report_disk_failure(on_failure, "dir_iterate", exc, path=path)
    return total, failures


def _dir_bytes(path: Path) -> int:
    return _dir_scan(path)[0]


def _disk_free(path: Path) -> int:
    stat = os.statvfs(str(path))
    return stat.f_bavail * stat.f_frsize


def _mem_available() -> int | None:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        return None
    return None


def _proc_status(pid: int) -> dict:
    """读取进程 VmRSS/VmHWM（Linux 读 /proc/<pid>/status；非 Linux 回退 psutil）。"""
    result: dict = {"pid": int(pid)}
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith(("VmRSS:", "VmHWM:")):
                    key, _, rest = line.partition(":")
                    result[key.strip()] = int(rest.split()[0]) * 1024
        return result
    except (OSError, ValueError, IndexError):
        if sys.platform == "linux":
            result["unavailable"] = True
            return result
    try:
        import psutil
        rss = int(psutil.Process(int(pid)).memory_info().rss)
        result["VmRSS"] = rss
        result["VmHWM"] = rss
    except Exception:
        result["unavailable"] = True
    return result


def _self_memory() -> dict:
    return _proc_status(os.getpid())


# 进程终态字母：``Z`` 僵尸、``X``/``x`` 已死亡。此时进程已释放全部 FD，但父进程
# 未 ``wait`` 回收前 ``/proc/<pid>`` 目录仍在，不能只看目录是否存在。
TERMINATED_PROC_STATES = frozenset({"Z", "X", "x"})


def _proc_state(pid: int) -> str | None:
    """``/proc/<pid>/stat`` 的状态字母；不可读/不可解析时返回 ``None``。

    第 2 列 comm 用括号包住且**可能含空格与括号**，所以状态取最后一个 ``)``
    之后的第一列，不能按空格切分；内容不可信时返回 ``None`` 而不是猜。
    """
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
    except OSError:
        return None
    _, paren, tail = raw.rpartition(")")
    if not paren:
        return None
    fields = tail.split()
    if not fields or len(fields[0]) != 1:
        return None
    return fields[0]


def _proc_terminated(pid: int) -> bool:
    """当前调用能否**证明**进程已终止（因而已释放全部 FD）。

    只有两类可验证证据：``/proc/<pid>`` 已不存在，或状态是 ``Z``/``X``/``x``
    （已退出、父进程尚未 ``wait`` 回收）。仍活跃（R/S/D/T/…）、状态不可读、
    状态不可解析，一律返回 ``False``：身份与终态都不可证时 fail-closed，FD 读取
    失败必须继续算真失败，不能仅凭「PID 还在」推断进程仍持有 FD。
    """
    state = _proc_state(pid)
    if state is None:
        return not Path(f"/proc/{pid}").exists()
    return state in TERMINATED_PROC_STATES


def _deleted_open_scan(pid: int, *, seen: set | None = None,
                       on_failure=None) -> dict:
    """仍打开但已 unlink 的文件：普通目录遍历看不到，必须单独计入磁盘峰值。

    返回逐项可观察结果，而不是把「这次没读到」都算成磁盘读取失败：

    - ``bytes``：已 unlink 但仍占空间的真实文件字节；按 ``(st_dev, st_ino)``
      跨 FD / 跨 PID 只算一次（同一 inode 被 dup 两个 FD 不会重复相加）；
    - ``unreadable``：真正的读取失败（PermissionError 等），缺证必须让资格不合格；
    - ``raced``：枚举与 readlink/stat 之间该 FD 已被关闭（ENOENT）。这是采样
      局限（区间采样看不到已关闭的 FD），不是磁盘读取故障；
    - ``exited``：可证明进程已终止（``/proc/<pid>`` 已不存在，或状态为 ``Z``/
      ``X``/``x`` 的已退出未回收进程），同样不是读取失败；
    - ``duplicates``：同一 inode 的额外 FD / 另一 PID 的同一文件被去重的次数。

    自身进程也会出现在列举结果里：``os.listdir`` 返回时枚举用的目录 FD 已关闭，
    随后 readlink 得到 ENOENT，会被误报成读取失败。这里保持 ``os.scandir``
    迭代器在整次 readlink/stat 期间打开，因此枚举 FD 自身仍有效。已 unlink 但
    仍 open 的文件照样计入，不清零、不忽略这一类。

    ``exited`` 只在本次调用能拿到可验证的终态证据时成立（见 ``_proc_terminated``）；
    活进程、身份不明或状态不可读的 PermissionError 仍是 ``unreadable``，不能被
    当成退出吞掉。非 ENOENT 的读取失败允许**整次扫描至多一次** 1ms 等待后复核
    终态（退出过渡期，见 ``_terminated``）：只有复核拿到明确终态证据才改判
    exited，等待或复核自身出错时原 errno/阶段/计数一律保留。

    ``on_failure`` 收到每次真实读取失败的最小归因样本（阶段/PID/FD/errno），
    只作证据，不改变 ``unreadable`` 计数或竞态/退出去重分类。
    """
    result = {"bytes": 0, "unreadable": 0, "raced": 0, "exited": 0, "duplicates": 0}
    keys = seen if seen is not None else set()
    fd_dir = f"/proc/{pid}/fd"
    waited = False

    def _terminated() -> bool:
        # FD 拒绝可能先于终态出现；每次扫描最多等 1ms，未知或出错仍保留原失败。
        nonlocal waited
        try:
            if _proc_terminated(pid):
                return True
            if waited:
                return False
            waited = True
            time.sleep(0.001)
            return _proc_terminated(pid)
        except Exception:
            return False

    try:
        iterator = os.scandir(fd_dir)
    except FileNotFoundError:
        result["exited"] = 1
        return result
    except OSError as exc:
        if _terminated():
            # 已终止但未回收：FD 表已释放，列举失败不是磁盘读取失败。
            result["exited"] = 1
            return result
        result["unreadable"] = 1
        _report_disk_failure(on_failure, "unlinked_fd_listing", exc, pid=pid)
        return result

    with iterator:
        try:
            for entry in iterator:
                try:
                    target = os.readlink(entry.path)
                except FileNotFoundError:
                    if _proc_terminated(pid):
                        result["exited"] = 1
                        break
                    result["raced"] += 1
                    continue
                except OSError as exc:
                    if _terminated():
                        result["exited"] = 1
                        break
                    result["unreadable"] += 1
                    _report_disk_failure(on_failure, "unlinked_readlink", exc, pid=pid, fd=entry.name)
                    continue
                if " (deleted)" not in target:
                    continue
                try:
                    stat = os.stat(entry.path)
                except FileNotFoundError:
                    if _proc_terminated(pid):
                        result["exited"] = 1
                        break
                    result["raced"] += 1
                    continue
                except OSError as exc:
                    if _terminated():
                        result["exited"] = 1
                        break
                    result["unreadable"] += 1
                    _report_disk_failure(on_failure, "unlinked_stat", exc, pid=pid, fd=entry.name)
                    continue
                key = (stat.st_dev, stat.st_ino)
                if key in keys:
                    result["duplicates"] += 1
                    continue
                keys.add(key)
                result["bytes"] += int(stat.st_size)
        except OSError as exc:
            # FD 目录迭代本身失败同样是一次真实读取失败，不能当成已扫完；
            # 已终止但未回收的进程除外（它已没有 FD 表可读）。
            if _terminated():
                result["exited"] = 1
            else:
                result["unreadable"] += 1
                _report_disk_failure(on_failure, "unlinked_fd_iterate", exc, pid=pid)
    return result


def _deleted_open_bytes(pid: int, *, seen: set | None = None) -> int:
    return _deleted_open_scan(pid, seen=seen)["bytes"]


class _Sampler(threading.Thread):
    """至少 50ms 一次的同步 RSS/磁盘/空闲采样（保留逐次原始样本）。

    按**目标时刻**调度（不是「跑完一次遍历再睡 50ms」）：落后时不累计漂移，
    只把目标时刻对齐到最近的未来周期，并把 overrun/跳过的目标时刻真实记下。
    只记录「观察到的」最大值；漏掉的短峰由 ``missed_intervals``/
    ``max_interval_ms``/``deadline_overruns`` 明确报出，不把区间采样 max 说成
    精确峰值。每次采样记录真实起止单调时戳、间隔、逐 PID 读数是否成功、进程
    是否已退出，并把原始样本逐条写入 JSONL，失败轮也留证。

    磁盘口径只遍历本轮自有证据目录、run_dir 之外的显式文件（含 -wal/-shm/
    -journal）与采样 PID 仍打开但已 unlink 的文件；目录/显式文件/已 unlink
    文件统一按 ``(dev, ino)`` 去重，同一文件不会因既在目录里又在清单里、或被
    dup 成多个 FD、或出现在多个 PID 里而被算两次，也绝不递归整个共享父目录。
    只有真正的读取失败计入 ``disk_read_failures``；采样竞态（FD 在枚举后被
    关闭）与进程退出单独计数上报，不冒充磁盘故障。每次真实读取失败另外留下
    **有上限**的归因样本：阶段（目录项 stat/显式文件 stat/FD 列举/readlink/
    stat/空闲量）、异常类型与 errno、自有路径或 PID/FD；总量仍以计数为准，
    样本只留前 ``MAX_DISK_FAILURE_SAMPLES`` 条并显式标出截断。带 PID 的样本
    另带一次**失败分类之后**的进程状态观测（state/starttime/读取前后单调
    时刻），该观测只是补充证据，不参与分类，也不改变失败计数。

    资源观测窗口（``started_monotonic``→``finished_monotonic``、``duration_ms``）
    只覆盖**读数采集**本身：原始样本随后才被写入 JSONL，写盘区间在 ``finished``
    之后，与采集窗口是两段不同的区间。因此 summary 里 ``max_sample_duration_ms``
    仍是采集窗口的最大值，``max_raw_write_ms`` 是写盘尝试（含失败）的最大耗时，
    ``max_sample_cycle_ms`` 是从 sample 入口到本次记录组织与写盘尝试结束的最大
    整次耗时；后两项分别测量，不把不同样本的最大值相加。
    """

    def __init__(self, *, dirs=(), files=(), free_path: Path,
                 interval: float = SAMPLE_INTERVAL_SECONDS,
                 raw_path: Path | None = None):
        super().__init__(daemon=True)
        self.dirs = [Path(item) for item in dirs]
        self.files = [Path(item) for item in files]
        self.free_path = Path(free_path)
        self.interval = float(interval)
        # ``Thread`` 在 Python≤3.12 的 join/is_alive 收尾链里会调用 ``_stop()``：
        # 事件必须另起名字，不能覆盖线程内部方法。
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._pids: list[int] = []
        self.raw_path = Path(raw_path) if raw_path is not None else None
        self.raw_written = 0
        self.raw_write_failures = 0
        self.samples = 0
        self.missed_intervals = 0
        self.read_failures = 0
        self.exited_pid_samples = 0
        self.zero_rss_samples = 0
        self.disk_read_failures = 0
        # 读取失败的最小归因证据：阶段计数保留全部失败，样本只留前 8 条。
        self.disk_failure_stages: dict[str, int] = {}
        self.disk_failure_samples: list[dict] = []
        self.unlinked_fd_races = 0
        self.unlinked_exited_scans = 0
        self.unlinked_duplicate_fds = 0
        self.max_rss_by_pid: dict[int, int] = {}
        self.max_rss_total = 0
        self.max_rss_total_at: str | None = None
        self.max_disk = 0
        self.max_disk_at: str | None = None
        self.min_free: int | None = None
        self.max_unlinked = 0
        self.max_interval = 0.0
        self.total_interval = 0.0
        self.interval_count = 0
        self.deadline_overruns = 0
        self.missed_deadlines = 0
        self.overrun_total = 0.0
        self.max_overrun = 0.0
        self.max_sample_duration = 0.0
        # None means no write attempt; failed attempts still count.
        self.max_raw_write: float | None = None
        self.max_sample_cycle = 0.0
        self.first_sample_mono: float | None = None
        self.last_sample_mono: float | None = None
        self.first_sample_at: str | None = None
        self.last_sample_at: str | None = None
        self.started_at = _now_iso()

    def add_pid(self, pid: int) -> None:
        with self._lock:
            if int(pid) not in self._pids:
                self._pids.append(int(pid))

    def remove_pid(self, pid: int) -> None:
        with self._lock:
            if int(pid) in self._pids:
                self._pids.remove(int(pid))

    def pids(self) -> list[int]:
        """当前被采样 PID 的只读快照（控制 ACK 与证据用）。"""
        with self._lock:
            return list(self._pids)

    def sample(self) -> dict:
        started = time.monotonic()
        with self._lock:
            previous = self.last_sample_mono
            gap = None if previous is None else started - previous
            if gap is not None:
                self.interval_count += 1
                self.total_interval += gap
                self.max_interval = max(self.max_interval, gap)
                if gap > 2 * self.interval:
                    self.missed_intervals += 1
            if self.first_sample_mono is None:
                self.first_sample_mono = started
                self.first_sample_at = _now_iso()
            self.last_sample_mono = started
            self.last_sample_at = _now_iso()
            pids = list(self._pids)
        rss_by_pid: dict[str, int | None] = {}
        total = 0
        read_failures = 0
        exited = 0
        zero_rss = 0
        for pid in pids:
            status = _proc_status(pid)
            rss = int(status.get("VmRSS") or 0)
            if not status or status.get("unavailable"):
                if Path(f"/proc/{pid}").exists():
                    read_failures += 1
                    rss_by_pid[str(pid)] = None
                    continue
                exited += 1
                rss_by_pid[str(pid)] = None
                continue
            if rss <= 0:
                zero_rss += 1
            rss_by_pid[str(pid)] = rss
            total += rss
            self.max_rss_by_pid[pid] = max(self.max_rss_by_pid.get(pid, 0), rss)
        if pids and total > self.max_rss_total:
            self.max_rss_total = total
            self.max_rss_total_at = _now_iso()
        disk = 0
        disk_failures = 0
        failure_stages: dict[str, int] = {}
        failure_samples: list[dict] = []
        seen: set = set()

        def _record_failure(detail: dict) -> None:
            stage = str(detail["stage"])
            failure_stages[stage] = failure_stages.get(stage, 0) + 1
            if len(failure_samples) < MAX_DISK_FAILURE_SAMPLES:
                failure_samples.append(detail)

        for directory in self.dirs:
            part, failures = _dir_scan(directory, seen, on_failure=_record_failure)
            disk += part
            disk_failures += failures
        for path in self.files:
            try:
                if not path.is_file():
                    continue
                stat = path.stat()
                key = (stat.st_dev, stat.st_ino)
                if key in seen:
                    # 已在目录递归里计过（本轮 DB 家族就在 run_dir/db 下）：
                    # 不能重复相加，否则小轮次也会把 8GiB 门槛报成假超限。
                    continue
                seen.add(key)
                disk += stat.st_size
            except OSError as exc:
                disk_failures += 1
                _report_disk_failure(_record_failure, "explicit_file_stat", exc, path=path)
                continue
        unlinked = 0
        unlinked_races = 0
        unlinked_exits = 0
        unlinked_duplicates = 0
        for pid in pids:
            scan = _deleted_open_scan(pid, seen=seen, on_failure=_record_failure)
            unlinked += scan["bytes"]
            # 只有真实读取失败进入 disk_read_failures；竞态/退出单独上报。
            disk_failures += scan["unreadable"]
            unlinked_races += scan["raced"]
            unlinked_exits += scan["exited"]
            unlinked_duplicates += scan["duplicates"]
        if unlinked > self.max_unlinked:
            self.max_unlinked = unlinked
        disk += unlinked
        if disk > self.max_disk:
            self.max_disk = disk
            self.max_disk_at = _now_iso()
        free = None
        try:
            free = _disk_free(self.free_path)
        except OSError as exc:
            disk_failures += 1
            _report_disk_failure(_record_failure, "free_statvfs", exc, path=self.free_path)
        if free is not None and (self.min_free is None or free < self.min_free):
            self.min_free = free
        finished = time.monotonic()
        duration = finished - started
        with self._lock:
            self.samples += 1
            seq = self.samples
            self.read_failures += read_failures
            self.exited_pid_samples += exited
            self.zero_rss_samples += zero_rss
            self.disk_read_failures += disk_failures
            for stage, count in failure_stages.items():
                self.disk_failure_stages[stage] = (
                    self.disk_failure_stages.get(stage, 0) + count
                )
            for detail in failure_samples:
                if len(self.disk_failure_samples) < MAX_DISK_FAILURE_SAMPLES:
                    self.disk_failure_samples.append(detail)
            self.unlinked_fd_races += unlinked_races
            self.unlinked_exited_scans += unlinked_exits
            self.unlinked_duplicate_fds += unlinked_duplicates
            self.max_sample_duration = max(self.max_sample_duration, duration)
        record = {
            "kind": "resource",
            "seq": seq,
            "at": _now_iso(),
            "started_monotonic": round(started, 6),
            "finished_monotonic": round(finished, 6),
            "duration_ms": round(duration * 1000.0, 3),
            "interval_ms": None if gap is None else round(gap * 1000.0, 3),
            "pids": rss_by_pid,
            "rss_total": total,
            "read_failures": read_failures,
            "exited_pids": exited,
            "zero_rss": zero_rss,
            "disk_bytes": disk,
            "unlinked_open_bytes": unlinked,
            "unlinked_fd_races": unlinked_races,
            "unlinked_exited_scans": unlinked_exits,
            "unlinked_duplicate_fds": unlinked_duplicates,
            "free_bytes": free,
            "disk_read_failures": disk_failures,
            "disk_read_failure_stages": dict(sorted(failure_stages.items())),
            "disk_read_failure_samples": failure_samples,
            "disk_read_failure_samples_truncated": disk_failures > len(failure_samples),
        }
        if self.raw_path is not None:
            write_started = time.monotonic()
            try:
                _append_jsonl(self.raw_path, record)
                self.raw_written += 1
            except OSError:
                self.raw_write_failures += 1
            finally:
                write_elapsed = time.monotonic() - write_started
                with self._lock:
                    if self.max_raw_write is None or write_elapsed > self.max_raw_write:
                        self.max_raw_write = write_elapsed
        cycle_elapsed = time.monotonic() - started
        with self._lock:
            if cycle_elapsed > self.max_sample_cycle:
                self.max_sample_cycle = cycle_elapsed
        return record

    def run(self) -> None:  # pragma: no cover - 线程循环
        """按**目标时刻**调度：不是「跑完一次遍历再睡 50ms」。

        采样结束未超期时等待到下一个目标时刻；超期时跳过已经跨过的周期，
        立即再采一次，随后回到原目标栅格，并真实记录 overrun/跳过的目标时刻。
        即时样本是真实观测，不能补回被跳过的漏峰。
        """
        next_deadline = time.monotonic()
        while not self._stop_event.is_set():
            self.sample()
            next_deadline += self.interval
            now = time.monotonic()
            if now > next_deadline:
                overrun = now - next_deadline
                with self._lock:
                    self.deadline_overruns += 1
                    self.overrun_total += overrun
                    self.max_overrun = max(self.max_overrun, overrun)
                skipped = int(overrun // self.interval)
                if skipped:
                    with self._lock:
                        self.missed_deadlines += skipped
                    next_deadline += skipped * self.interval
                remaining = next_deadline - time.monotonic()
            else:
                remaining = next_deadline - now
            if remaining > 0:
                self._stop_event.wait(remaining)

    def stop(self) -> dict:
        self._stop_event.set()
        if self.is_alive():
            self.join(timeout=max(5.0, 10 * self.interval))
        self.sample()
        observed = 0.0
        if self.first_sample_mono is not None and self.last_sample_mono is not None:
            observed = max(0.0, self.last_sample_mono - self.first_sample_mono)
        return {
            "interval_seconds": self.interval,
            "samples": self.samples,
            "missed_intervals": self.missed_intervals,
            "max_interval_ms": round(self.max_interval * 1000.0, 3),
            "mean_interval_ms": (
                round(self.total_interval / self.interval_count * 1000.0, 3)
                if self.interval_count
                else None
            ),
            "deadline_overruns": self.deadline_overruns,
            "missed_deadlines": self.missed_deadlines,
            "overrun_total_ms": round(self.overrun_total * 1000.0, 3),
            "max_overrun_ms": round(self.max_overrun * 1000.0, 3),
            "max_sample_duration_ms": round(self.max_sample_duration * 1000.0, 3),
            "max_raw_write_ms": (
                None
                if self.max_raw_write is None
                else round(self.max_raw_write * 1000.0, 3)
            ),
            "max_sample_cycle_ms": round(self.max_sample_cycle * 1000.0, 3),
            "observed_seconds": round(observed, 3),
            "first_sample_at": self.first_sample_at,
            "last_sample_at": self.last_sample_at,
            "read_failures": self.read_failures,
            "exited_pid_samples": self.exited_pid_samples,
            "zero_rss_samples": self.zero_rss_samples,
            "disk_read_failures": self.disk_read_failures,
            # 失败归因：阶段计数保留全部，样本有上限；两者都以真实失败次数为准。
            "disk_read_failure_stages": dict(sorted(self.disk_failure_stages.items())),
            "disk_read_failure_samples": list(self.disk_failure_samples),
            "disk_read_failure_samples_truncated": (
                self.disk_read_failures > len(self.disk_failure_samples)
            ),
            # 采样局限：FD 竞态/进程退出不是磁盘故障，但必须可见，不能被
            # 「没有读取失败」掩盖成「扫到了全部已 unlink 文件」。
            "unlinked_fd_races": self.unlinked_fd_races,
            "unlinked_exited_scans": self.unlinked_exited_scans,
            "unlinked_duplicate_fds": self.unlinked_duplicate_fds,
            "raw_path": str(self.raw_path) if self.raw_path is not None else None,
            "raw_samples": self.raw_written,
            "raw_write_failures": self.raw_write_failures,
            "thread_alive_after_stop": self.is_alive(),
            "max_rss_by_pid": {str(pid): value for pid, value in sorted(self.max_rss_by_pid.items())},
            "max_rss_total": self.max_rss_total,
            "max_rss_total_at": self.max_rss_total_at,
            "max_disk": self.max_disk,
            "max_disk_at": self.max_disk_at,
            "max_unlinked_open_bytes": self.max_unlinked,
            "min_free": self.min_free,
            "started_at": self.started_at,
            "finished_at": _now_iso(),
        }


# —— 独立采样进程：最小有界控制通道（复用 _Sampler，不重写采样算法）————


class _SamplerProcessError(RuntimeError):
    """独立采样进程的控制通道/生命周期失败（不是采样算法判断）。"""

    def __init__(self, message: str, *, evidence: dict | None = None):
        super().__init__(message)
        self.evidence = dict(evidence or {})


def _sampler_child(conn, config: dict, ready_timeout: float, parent_conn) -> None:
    """独立采样子进程：只跑 ``_Sampler``，不打开本轮 Database。

    父进程通过一个 duplex ``Connection`` 发最小命令（add_pid/remove_pid/stop），
    每条命令都有 ACK。ready 只在**至少一次真实采样完成**后才发："已经 fork"
    不等于"已经在观测"。任何控制/采样异常都回 ``ok=False`` 并非零退出，不用
    默认值冒充成功。
    """
    # fork复制两端描述符；子进程保留父端会让父端关闭后永远收不到EOF。
    parent_conn.close()
    sampler = None
    exitcode = 0
    try:
        sampler = _Sampler(
            dirs=[Path(item) for item in config.get("dirs") or ()],
            files=[Path(item) for item in config.get("files") or ()],
            free_path=Path(config["free_path"]),
            interval=float(config.get("interval") or SAMPLE_INTERVAL_SECONDS),
            raw_path=(Path(config["raw_path"]) if config.get("raw_path") else None),
        )
        # 采样进程自身也是本轮资源：自己的 RSS 与仍打开的已 unlink 文件都
        # 计入 total（不排除、不少算），service VmHWM 仍单独看服务 PID。
        sampler.add_pid(os.getpid())
        sampler.start()
        deadline = time.monotonic() + float(ready_timeout)
        while sampler.samples < 1:
            if not sampler.is_alive():
                raise RuntimeError("sampler_thread_exited_before_ready")
            if time.monotonic() > deadline:
                raise RuntimeError("sampler_ready_timeout")
            time.sleep(0.005)
        conn.send(
            {
                "ok": True,
                "kind": "ready",
                "pid": os.getpid(),
                "samples": sampler.samples,
                "raw_samples": sampler.raw_written,
                "raw_write_failures": sampler.raw_write_failures,
                "first_sample_monotonic": sampler.first_sample_mono,
                "ready_monotonic": time.monotonic(),
            }
        )
        while True:
            try:
                if not conn.poll(0.5):
                    # 采样线程提前死掉时不再无限等命令：明确回错并非零退出。
                    if not sampler.is_alive():
                        raise RuntimeError("sampler_thread_exited")
                    continue
                command = conn.recv()
            except EOFError:
                # 父进程已关闭通道（正常收尾或已退出）：子进程自行结束。
                break
            if not isinstance(command, dict):
                conn.send({"ok": False, "kind": "error", "error": "command_not_dict"})
                continue
            cmd = command.get("cmd")
            if cmd in ("add_pid", "remove_pid"):
                pid = int(command.get("pid") or 0)
                if cmd == "add_pid":
                    sampler.add_pid(pid)
                else:
                    sampler.remove_pid(pid)
                conn.send(
                    {
                        "ok": True,
                        "kind": "ack",
                        "cmd": cmd,
                        "pid": pid,
                        "pids": sampler.pids(),
                        "ack_monotonic": time.monotonic(),
                    }
                )
            elif cmd == "stop":
                summary = sampler.stop()
                conn.send(
                    {
                        "ok": True,
                        "kind": "ack",
                        "cmd": "stop",
                        "summary": summary,
                        "pids": sampler.pids(),
                        "ack_monotonic": time.monotonic(),
                    }
                )
                break
            else:
                conn.send(
                    {"ok": False, "kind": "error", "error": f"unknown_command:{cmd}"}
                )
    except BaseException as exc:  # noqa: BLE001 - 子进程必须把真实失败报给父进程
        exitcode = 1
        try:
            conn.send(
                {
                    "ok": False,
                    "kind": "error",
                    "phase": "sampler_child",
                    "pid": os.getpid(),
                    "error": f"{type(exc).__name__}: {exc}"[:500],
                }
            )
        except BaseException:  # noqa: BLE001 - 通道已断时只能以退出码失败
            pass
    finally:
        if sampler is not None and sampler.is_alive():
            try:
                sampler.stop()
            except BaseException:  # noqa: BLE001
                pass
        try:
            conn.close()
        except BaseException:  # noqa: BLE001
            pass
        if exitcode:
            sys.exit(exitcode)


class _SamplerProcess:
    """把生产轮采样放到**独立进程**，用最小有界控制通道管理。

    复用 ``_Sampler`` 的采样/统计/JSONL/inode 去重算法，只把线程所在进程换成
    fork 出的采样进程：父进程只发 ready/add_pid/remove_pid/stop 有界命令并等
    ACK，不重写采样算法、不加依赖/CLI 开关/通用 RPC。

    采样进程必须在本轮打开任何 Database 连接或启动线程**之前**启动：fork 只
    复制当时的手柄，晚启动就会继承 SQLite 连接/锁。采样进程自己也登记在被采样
    PID 里，其 RSS 与已 unlink FD 同样计入本轮 total；service VmHWM 仍单独看
    服务 PID。

    任何等待都有界；子进程崩溃（EOF）、ACK 超时、summary 缺失、退出码非零都
    记为失败并保留 evidence，不退回到同进程线程，也不填默认成功。
    """

    def __init__(self, *, dirs=(), files=(), free_path: Path,
                 interval: float = SAMPLE_INTERVAL_SECONDS,
                 raw_path: Path | None = None, context=None,
                 ready_timeout: float = SAMPLER_READY_TIMEOUT_SECONDS,
                 control_timeout: float = SAMPLER_CONTROL_TIMEOUT_SECONDS,
                 stop_timeout: float = SAMPLER_STOP_TIMEOUT_SECONDS):
        self.config = {
            "dirs": [str(Path(item)) for item in dirs],
            "files": [str(Path(item)) for item in files],
            "free_path": str(Path(free_path)),
            "interval": float(interval),
            "raw_path": str(Path(raw_path)) if raw_path is not None else None,
        }
        self.ready_timeout = float(ready_timeout)
        self.control_timeout = float(control_timeout)
        self.stop_timeout = float(stop_timeout)
        self._ctx = context if context is not None else multiprocessing.get_context("fork")
        self._process = None
        self._conn = None
        self._ready: dict | None = None
        self._summary: dict | None = None
        self._stop_started = False
        self._stop_error: str | None = None
        self._finalized = False
        self._process_alive_after_stop: bool | None = None
        self._exitcode: int | None = None
        self._terminated = False
        self._killed = False
        self._reaped: bool | None = None
        self._connection_closed = False
        self._control_errors: list[str] = []
        self.started_at = _now_iso()

    # —— 状态 ——
    @property
    def pid(self) -> int | None:
        process = self._process
        return None if process is None else process.pid

    @property
    def connection_closed(self) -> bool:
        return self._connection_closed

    def is_alive(self) -> bool:
        process = self._process
        return bool(process is not None and process.is_alive())

    def identity(self) -> dict:
        return {
            "sampler_pid": self.pid,
            "host_service_pid": os.getpid(),
            "started_at": self.started_at,
        }

    def evidence(self) -> dict:
        info = {
            "pid": self.pid,
            "started_at": self.started_at,
            "ready": self._ready,
            "stop_started": self._stop_started,
            "summary_present": isinstance(self._summary, dict),
        }
        info.update(self._lifecycle())
        info["control_errors"] = list(self._control_errors)
        return info

    def _lifecycle(self) -> dict:
        return {
            "sampler_pid": self.pid,
            "sampler_started": self._process is not None,
            "process_alive_after_stop": self._process_alive_after_stop,
            "exitcode": self._exitcode,
            "terminated": self._terminated,
            "killed": self._killed,
            "reaped": self._reaped,
            "connection_closed": self._connection_closed,
        }

    # —— 控制通道 ——
    def start(self) -> dict:
        if self._process is not None or self._conn is not None:
            raise _SamplerProcessError("sampler_start_duplicate")
        parent_conn, child_conn = self._ctx.Pipe(duplex=True)
        process = self._ctx.Process(
            target=_sampler_child,
            args=(child_conn, self.config, self.ready_timeout, parent_conn),
            name=f"pensieve-sampler-{os.getpid()}",
        )
        try:
            process.start()
        except BaseException:
            child_conn.close()
            parent_conn.close()
            raise
        # fork 后子端已由子进程持有：父进程留着它会让「子进程退出」永远等不到
        # EOF，控制等待就不再是有界的。
        self._process = process
        self._conn = parent_conn
        child_conn.close()
        reply = self._wait("sampler_ready", self.ready_timeout)
        if not reply.get("ok"):
            error = str(reply.get("error") or "unknown")[:300]
            self._control_errors.append(f"sampler_ready_rejected:{error}")
            raise _SamplerProcessError(f"sampler_ready_rejected:{error}")
        if int(reply.get("pid") or 0) != int(process.pid or 0):
            raise _SamplerProcessError("sampler_ready_pid_mismatch")
        if int(reply.get("samples") or 0) < 1:
            raise _SamplerProcessError("sampler_ready_without_sample")
        if int(reply.get("raw_write_failures") or 0):
            raise _SamplerProcessError(
                f"sampler_raw_write_failed:{reply.get('raw_write_failures')}"
            )
        self._ready = reply
        return reply

    def add_pid(self, pid: int) -> dict:
        return self._command(
            {"cmd": "add_pid", "pid": int(pid)}, "sampler_add_pid", expect_pid=pid
        )

    def remove_pid(self, pid: int) -> dict:
        return self._command(
            {"cmd": "remove_pid", "pid": int(pid)}, "sampler_remove_pid", expect_pid=pid
        )

    def stop(self) -> dict:
        if self._stop_started:
            # 清理路径允许重复调用：不重复清理，也不掩盖原失败（同一个失败重抛，
            # 证据随异常带走；成功过则直接回最终证据）。
            if self._stop_error is not None:
                raise _SamplerProcessError(
                    self._stop_error, evidence=dict(self._summary or {})
                )
            return self._summary if isinstance(self._summary, dict) else self.evidence()
        self._stop_started = True
        summary: dict = {}
        error: _SamplerProcessError | None = None
        reply: dict | None = None
        try:
            try:
                reply = self._command({"cmd": "stop"}, "sampler_stop", self.stop_timeout)
            except _SamplerProcessError as exc:
                error = exc
            else:
                if reply.get("kind") != "ack" or reply.get("cmd") != "stop":
                    error = _SamplerProcessError("sampler_stop_ack_invalid")
                elif not isinstance(reply.get("summary"), dict):
                    error = _SamplerProcessError("sampler_summary_missing")
                elif not reply["summary"].get("samples"):
                    error = _SamplerProcessError("sampler_summary_without_samples")
                else:
                    summary = dict(reply["summary"])
                    summary["stop_ack"] = True
                    summary["stop_ack_monotonic"] = reply.get("ack_monotonic")
                    summary["pids_at_stop"] = reply.get("pids")
        finally:
            # stop ACK 之后子进程就该自己退出；没等到 ACK 时给同样有界的收尾。
            self._finalize(SAMPLER_EXIT_TIMEOUT_SECONDS)
        evidence = dict(summary)
        evidence.setdefault("stop_ack", False)
        evidence.update(self._lifecycle())
        evidence["control_errors"] = list(self._control_errors)
        evidence["summary_present"] = bool(summary)
        self._summary = evidence
        failure = None
        if error is not None:
            failure = str(error)
        elif self._control_errors:
            failure = "sampler_control_errors:" + ",".join(self._control_errors)[:300]
        elif evidence.get("process_alive_after_stop"):
            failure = "sampler_process_alive_after_stop"
        elif evidence.get("exitcode") != 0:
            failure = f"sampler_process_exit_failed:{evidence.get('exitcode')}"
        if failure is not None:
            self._stop_error = failure
            raise _SamplerProcessError(failure, evidence=evidence)
        return evidence

    def close(self) -> None:
        """只回收自有进程/管道（不改写失败原因；给 finally 兜底用）。"""
        self._stop_started = True
        self._finalize(SAMPLER_EXIT_TIMEOUT_SECONDS)

    # —— 内部 ——
    def _command(self, command: dict, phase: str,
                 timeout: float | None = None, expect_pid: int | None = None) -> dict:
        if self._conn is None:
            raise _SamplerProcessError(f"{phase}_channel_missing")
        try:
            self._conn.send(command)
        except (OSError, EOFError) as exc:
            self._control_errors.append(f"{phase}_send_failed:{type(exc).__name__}")
            raise _SamplerProcessError(f"{phase}_send_failed") from exc
        reply = self._wait(
            phase, self.control_timeout if timeout is None else timeout
        )
        if not reply.get("ok"):
            error = str(reply.get("error") or "unknown")[:300]
            self._control_errors.append(f"{phase}_rejected:{error}")
            raise _SamplerProcessError(f"{phase}_rejected:{error}")
        if expect_pid is not None and int(reply.get("pid") or 0) != int(expect_pid):
            self._control_errors.append(f"{phase}_pid_mismatch")
            raise _SamplerProcessError(f"{phase}_pid_mismatch")
        return reply

    def _wait(self, phase: str, timeout: float) -> dict:
        deadline = time.monotonic() + float(timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._control_errors.append(f"{phase}_timeout")
                raise _SamplerProcessError(f"{phase}_timeout")
            if self._conn.poll(min(remaining, 0.1)):
                break
        try:
            reply = self._conn.recv()
        except EOFError as exc:
            exitcode = self._process.exitcode if self._process is not None else None
            self._control_errors.append(f"{phase}_eof:exitcode={exitcode}")
            raise _SamplerProcessError(f"{phase}_eof:exitcode={exitcode}") from exc
        except OSError as exc:
            self._control_errors.append(f"{phase}_recv_failed:{type(exc).__name__}")
            raise _SamplerProcessError(f"{phase}_recv_failed") from exc
        if not isinstance(reply, dict):
            self._control_errors.append(f"{phase}_reply_invalid")
            raise _SamplerProcessError(f"{phase}_reply_invalid")
        return reply

    def _finalize(self, join_timeout: float) -> None:
        if self._finalized:
            return
        self._finalized = True
        process = self._process
        if process is not None:
            try:
                process.join(timeout=max(0.1, float(join_timeout)))
            except BaseException:  # noqa: BLE001 - 收尾失败不覆盖原失败
                pass
            self._process_alive_after_stop = bool(process.is_alive())
            if process.is_alive():
                try:
                    process.terminate()
                except BaseException:  # noqa: BLE001
                    pass
                process.join(timeout=SAMPLER_EXIT_TIMEOUT_SECONDS)
                self._terminated = True
            if process.is_alive():
                try:
                    process.kill()
                    self._killed = True
                except ProcessLookupError:
                    pass
                process.join(timeout=SAMPLER_EXIT_TIMEOUT_SECONDS)
            self._exitcode = process.exitcode
            self._reaped = not process.is_alive()
            self._finalized = self._reaped
        if self._conn is not None:
            try:
                self._conn.close()
            except BaseException:  # noqa: BLE001
                pass
        self._conn = None
        self._connection_closed = True


# —— 最小专用计量接缝：RLock / SQL 写区 / SAVEPOINT ——————————————


_WRITE_STATEMENTS = ("INSERT", "UPDATE", "DELETE", "REPLACE", "CREATE", "DROP", "ALTER")
_FAILURE_SQL_VERBS = frozenset(_WRITE_STATEMENTS + (
    "SELECT", "WITH", "PRAGMA", "EXPLAIN", "BEGIN", "SAVEPOINT", "RELEASE",
    "COMMIT", "ROLLBACK", "VACUUM", "ATTACH", "DETACH", "ANALYZE", "REINDEX", "SCRIPT",
))


def _failure_location(exc: BaseException, *, phase: str | None = None) -> dict:
    """只保留有界项目位置与类型；不格式化异常、源码行或局部变量。"""
    frames = []
    trace = exc.__traceback__
    while trace is not None:
        code = trace.tb_frame.f_code
        try:
            relative = Path(code.co_filename).resolve().relative_to(ROOT)
        except (ValueError, OSError):
            pass
        else:
            if not code.co_filename.startswith("<"):
                frames.append({
                    "file": relative.as_posix()[:256],
                    "function": code.co_name[:128],
                    "line": trace.tb_lineno,
                })
                frames = frames[-8:]
        trace = trace.tb_next
    errorcode = getattr(exc, "sqlite_errorcode", None)
    errorname = getattr(exc, "sqlite_errorname", None)
    return {
        "exception_type": type(exc).__name__,
        "sqlite_errorcode": errorcode if isinstance(errorcode, int) else None,
        "sqlite_errorname": (
            errorname if isinstance(errorname, str) and errorname.startswith("SQLITE_")
            and len(errorname) <= 64 and all(c.isupper() or c.isdigit() or c == "_"
                                           for c in errorname) else None
        ),
        "phase": phase,
        "frames": frames,
    }


class _Meter:
    """同一进程内区分「RLock 占用」「连续 SQLite 写区」「SAVEPOINT 进入」。

    连续写区从**首条真实写语句开始**（含该语句自己的 busy 等待，因此只是上界）
    到**真实外层 RELEASE/COMMIT/ROLLBACK 返回**为止，而不是单条 SQL 的耗时：
    多个短语句 + 语句间 Python 处理可以连续持同一写事务，只比单条 SQL 会漏掉。
    SAVEPOINT 进入不是写锁，单独记录，不冒充写区。

    RLock 记录按线程重入深度累计：只有最外层 acquire 建立起点，最外层 release
    才结算，内层重入不会覆盖外层起点。
    """

    def __init__(self) -> None:
        self.lock_acquires = 0
        self.lock_reentries = 0
        self.lock_blocked_ms: list[float] = []
        self.lock_held_ms: list[float] = []
        self._lock_depth: dict[int, int] = {}
        self._lock_enter: dict[int, float] = {}
        self.savepoints = 0
        self.releases = 0
        self.write_statements = 0
        self.write_statement_ms: list[float] = []
        self.read_statements = 0
        self.first_write_latency_ms: list[float] = []
        self.write_regions_ms: list[float] = []
        self._savepoint_depth: dict[int, int] = {}
        self._savepoint_at: dict[int, float] = {}
        self._first_write_done: dict[int, bool] = {}
        self._write_region_start: dict[int, float] = {}
        self.failed_statement_count = 0
        self.failed_statement_samples: list[dict] = []
        self.installed = False

    # RLock ————————————————————————————————
    def lock_acquired(self, blocked_seconds: float) -> None:
        thread = threading.get_ident()
        self.lock_acquires += 1
        self.lock_blocked_ms.append(round(blocked_seconds * 1000.0, 3))
        depth = self._lock_depth.get(thread, 0)
        if depth == 0:
            self._lock_enter[thread] = time.monotonic()
        else:
            self.lock_reentries += 1
        self._lock_depth[thread] = depth + 1

    def lock_released(self) -> None:
        thread = threading.get_ident()
        depth = self._lock_depth.get(thread, 0)
        if depth <= 1:
            self._lock_depth.pop(thread, None)
            started = self._lock_enter.pop(thread, None)
            if started is not None:
                self.lock_held_ms.append(round((time.monotonic() - started) * 1000.0, 3))
        else:
            self._lock_depth[thread] = depth - 1

    # SQL ——————————————————————————————————
    def _close_write_region(self, thread: int) -> None:
        started = self._write_region_start.pop(thread, None)
        if started is not None:
            self.write_regions_ms.append(round((time.monotonic() - started) * 1000.0, 3))

    def statement(self, sql: str, seconds: float) -> None:
        head = (sql or "").lstrip().split(" ", 1)[0].upper()
        thread = threading.get_ident()
        if head in ("SAVEPOINT",):
            self.savepoints += 1
            depth = self._savepoint_depth.get(thread, 0)
            if depth == 0:
                self._savepoint_at[thread] = time.monotonic()
                self._first_write_done[thread] = False
            self._savepoint_depth[thread] = depth + 1
            return
        if head in ("RELEASE", "COMMIT", "ROLLBACK"):
            self.releases += 1
            if head == "ROLLBACK" and (sql or "").lstrip().upper().startswith("ROLLBACK TO"):
                # ``ROLLBACK TO savepoint`` 不结束事务（后面还会 RELEASE）：
                # 不能在这里把连续写区提前截断。
                return
            depth = self._savepoint_depth.get(thread, 0)
            if depth <= 1:
                self._savepoint_depth.pop(thread, None)
                # 外层提交/释放返回即写区结束（含保存点嵌套的最外层）。
                self._close_write_region(thread)
            else:
                self._savepoint_depth[thread] = depth - 1
            return
        if head in _WRITE_STATEMENTS:
            self.write_statements += 1
            self.write_statement_ms.append(round(seconds * 1000.0, 3))
            if thread not in self._write_region_start:
                # 首条写语句的开始时刻（含它自己的等锁时间）。
                self._write_region_start[thread] = time.monotonic() - seconds
            started = self._savepoint_at.get(thread)
            if started is not None and not self._first_write_done.get(thread):
                self._first_write_done[thread] = True
                self.first_write_latency_ms.append(
                    round((time.monotonic() - started) * 1000.0, 3)
                )
            return
        self.read_statements += 1

    def statement_failed(self, sql, seconds: float, *, method: str,
                         error: sqlite3.Error, in_transaction: bool | None) -> None:
        """失败独立计数；SCRIPT 不声称知道脚本内哪条 SQL 失败。"""
        self.failed_statement_count += 1
        if len(self.failed_statement_samples) >= 16:
            return
        tokens = sql[:64].lstrip().split(None, 1) if isinstance(sql, str) else []
        verb = tokens[0].upper() if tokens else "UNKNOWN"
        failure = _failure_location(error)
        self.failed_statement_samples.append({
            "method": method if method in ("execute", "executemany", "executescript") else "UNKNOWN",
            "verb": verb if verb in _FAILURE_SQL_VERBS else "UNKNOWN",
            "pid": os.getpid(),
            "elapsed_ms": round(seconds * 1000.0, 3),
            "sqlite_errorcode": failure["sqlite_errorcode"],
            "sqlite_errorname": failure["sqlite_errorname"],
            "in_transaction": in_transaction,
        })

    def drain_open_regions(self) -> None:
        """收尾时把仍未闭合的写区按当前时刻结算（不丢证据，也不补假值）。"""
        for thread in list(self._write_region_start):
            self._close_write_region(thread)

    def report(self) -> dict:
        def _stats(values: list[float]) -> dict:
            if not values:
                return {"count": 0, "max_ms": None, "p95_ms": None}
            ordered = sorted(values)
            return {
                "count": len(ordered),
                "max_ms": ordered[-1],
                "p95_ms": ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))],
            }

        return {
            "installed": self.installed,
            "lock_acquires": self.lock_acquires,
            "lock_reentries": self.lock_reentries,
            "lock_blocked": _stats(self.lock_blocked_ms),
            "lock_held_continuous": _stats(self.lock_held_ms),
            "write_statements": self.write_statements,
            "write_statement_seconds_includes_busy_wait": _stats(self.write_statement_ms),
            "write_regions_includes_busy_wait": _stats(self.write_regions_ms),
            "read_statements": self.read_statements,
            "savepoints": self.savepoints,
            "releases": self.releases,
            "savepoint_to_first_write": _stats(self.first_write_latency_ms),
            "failed_statements": {
                "count": self.failed_statement_count,
                "sample_limit": 16,
                "samples": list(self.failed_statement_samples),
            },
            "notes": (
                "RLock 连续占用按重入深度计外层区间；写区=首条真实写语句（含其 busy "
                "等待）到外层 RELEASE/COMMIT 返回，只作上界，不冒充纯锁时间；"
                "SAVEPOINT 进入不是写锁。跨进程阻塞仍只能由 SQL 等待给上界。"
            ),
        }


class _LockProbe:
    """替换 ``Database._lock`` 的可重入锁代理（只在本专用执行器里安装）。"""

    def __init__(self, inner, meter: _Meter):
        self._inner = inner
        self._meter = meter

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        started = time.monotonic()
        if timeout is not None and timeout >= 0:
            acquired = self._inner.acquire(blocking, timeout)
        else:
            acquired = self._inner.acquire(blocking)
        if acquired:
            self._meter.lock_acquired(time.monotonic() - started)
        return acquired

    def release(self) -> None:
        self._meter.lock_released()
        self._inner.release()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.release()
        return None


class _ConnProbe:
    """``sqlite3.Connection`` 代理：记录真实写语句与 SAVEPOINT 边界。"""

    def __init__(self, inner, meter: _Meter):
        object.__setattr__(self, "_inner", inner)
        object.__setattr__(self, "_meter", meter)

    def __getattr__(self, name):
        return getattr(object.__getattribute__(self, "_inner"), name)

    def __setattr__(self, name, value):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
        else:
            setattr(object.__getattribute__(self, "_inner"), name, value)

    def execute(self, sql, parameters=()):
        started = time.monotonic()
        try:
            cursor = object.__getattribute__(self, "_inner").execute(sql, parameters)
        except sqlite3.Error as exc:
            self._record_failure(sql, started, "execute", exc)
            raise
        object.__getattribute__(self, "_meter").statement(sql, time.monotonic() - started)
        return cursor

    def executemany(self, sql, seq_of_parameters):
        started = time.monotonic()
        try:
            cursor = object.__getattribute__(self, "_inner").executemany(sql, seq_of_parameters)
        except sqlite3.Error as exc:
            self._record_failure(sql, started, "executemany", exc)
            raise
        object.__getattribute__(self, "_meter").statement(sql, time.monotonic() - started)
        return cursor

    def executescript(self, script):
        started = time.monotonic()
        try:
            cursor = object.__getattribute__(self, "_inner").executescript(script)
        except sqlite3.Error as exc:
            self._record_failure("SCRIPT", started, "executescript", exc)
            raise
        object.__getattribute__(self, "_meter").statement("SCRIPT", time.monotonic() - started)
        return cursor

    def _record_failure(self, sql, started, method, error) -> None:
        # 诊断故障（包括已关闭连接的属性读取）不得替换原 SQLite 异常。
        elapsed = time.monotonic() - started
        try:
            try:
                in_transaction = object.__getattribute__(self, "_inner").in_transaction
            except sqlite3.Error:
                in_transaction = None
            object.__getattribute__(self, "_meter").statement_failed(
                sql, elapsed, method=method, error=error, in_transaction=in_transaction,
            )
        except Exception:  # noqa: BLE001 - 调用方继续 bare raise 原异常
            pass

    def close(self):
        return object.__getattribute__(self, "_inner").close()


def _install_metering(database) -> _Meter:
    meter = _Meter()
    try:
        database._lock = _LockProbe(database._lock, meter)
        database._conn = _ConnProbe(database._conn, meter)
    except Exception:  # noqa: BLE001 - 计量接缝不可用时要明确报告，不能伪造
        meter.installed = False
        return meter
    meter.installed = True
    return meter


# —— 输入合同核对 ————————————————————————————————————————————


def _verify_diary_record(entry: dict, failures: list) -> str:
    body = entry.get("body")
    if not isinstance(body, str) or not isinstance(entry.get("id"), str) or not entry.get("id"):
        failures.append({"input_id": entry.get("id"), "field": "body/id", "reason": "missing"})
        return ""
    if entry.get("sha256") and _sha_text(body) != entry["sha256"]:
        failures.append({"input_id": entry["id"], "field": "sha256", "reason": "mismatch"})
    if "code_points" in entry and int(entry.get("code_points") or 0) != len(body):
        failures.append({"input_id": entry["id"], "field": "code_points", "reason": "mismatch"})
    if "utf16_units" in entry and int(entry.get("utf16_units") or 0) != _utf16_units(body):
        failures.append({"input_id": entry["id"], "field": "utf16_units", "reason": "mismatch"})
    return body


def _verify_case_record(entry: dict, body: str, failures: list) -> bool:
    """核对单条案例的原始范围/hash/UTF-16；返回范围本身是否可用。"""
    start = entry.get("start_cp")
    end = entry.get("end_cp")
    if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(body):
        failures.append({"input_id": entry.get("id"), "field": "range", "reason": "invalid"})
        return False
    quote = body[start:end]
    if _sha_text(quote) != entry.get("quote_sha256"):
        failures.append({"input_id": entry["id"], "field": "quote_sha256", "reason": "mismatch"})
    if "quote_code_points" in entry and int(entry.get("quote_code_points") or 0) != (end - start):
        failures.append({"input_id": entry["id"], "field": "quote_code_points", "reason": "mismatch"})
    expected_utf16_start = _utf16_units(body[:start])
    expected_utf16_end = expected_utf16_start + _utf16_units(quote)
    declared_start = entry.get("utf16_start")
    declared_end = entry.get("utf16_end")
    if declared_start is not None and int(declared_start) != expected_utf16_start:
        failures.append({"input_id": entry["id"], "field": "utf16_start", "reason": "mismatch"})
    if declared_end is not None and int(declared_end) != expected_utf16_end:
        failures.append({"input_id": entry["id"], "field": "utf16_end", "reason": "mismatch"})
    if "quote_utf16_units" in entry and int(entry.get("quote_utf16_units") or 0) != (
        expected_utf16_end - expected_utf16_start
    ):
        failures.append(
            {"input_id": entry["id"], "field": "quote_utf16_units", "reason": "mismatch"}
        )
    return True


# —— 种子：合法 D3 适配 ————————————————————————————————————


def _segment_rows(conn, revision_id: str):
    return conn.execute(
        "SELECT m.segment_id, m.range_start, m.range_end, s.origin, s.suggestion_id"
        " FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id"
        " WHERE m.revision_id=? ORDER BY m.range_start",
        (revision_id,),
    ).fetchall()


def _segment_evidence(conn, *, revision_id: str, body: str, row) -> dict:
    start, end = int(row["range_start"]), int(row["range_end"])
    return {
        "revision_id": revision_id,
        "segment_id": row["segment_id"],
        "content_hash": _sha_text(body[start:end]),
        "start": start,
        "end": end,
        "quote": body[start:end],
        "origin": row["origin"],
    }


def _evidence_for_span(conn, *, revision_id: str, body: str, start: int, end: int):
    """把输入的一个完整原文范围按**已有** revision segments 拆成合法 Evidence。

    ``create_revision`` 已经按行冻结了 segments；再 map 一个覆盖全文的段会因
    重叠被领域层拒绝。这里只做区间求交：每段证据都落在单个已登记 segment
    内。冻结的 segments 不包含换行符本身（``capture.lines`` 只取非换行片段），
    因此跨行引用的换行间隙**不塞进任何证据**，而是原样保留在固定正文与
    manifest 的 gap 记录里，绝不拼接后声称与整段原文相同。

    交集本身只有空白（例如 ``a \\nb`` 中原范围从空格开始）时，该片段不能变成
    需要非空白正文的 Evidence，也不当成已覆盖：它作为「不可承载 Evidence 的
    空白」在 manifest 中与跨行的换行缺口分开登记。只有空白字符允许出现在
    未覆盖区间；任何非空白正文缺失仍然明确失败。

    返回 ``(evidence, gaps, whitespace_only_spans)``。
    """
    if start < 0 or end <= start or end > len(body):
        raise SeedError("输入案例范围无效")
    rows = _segment_rows(conn, revision_id)
    if not rows:
        raise SeedError("修订没有冻结 segments，无法构造证据")
    evidence = []
    covered: list[tuple[int, int]] = []
    whitespace_only: list[dict] = []
    for row in rows:
        seg_start, seg_end = int(row["range_start"]), int(row["range_end"])
        left = max(seg_start, start)
        right = min(seg_end, end)
        if left >= right:
            continue
        if not _has_nonwhitespace(body[left:right]):
            # 交集本身只有空白：不能变成需要 \S 的 Evidence，也不能当成已覆盖。
            whitespace_only.append(
                {
                    "start": left,
                    "end": right,
                    "chars": right - left,
                    "sha256": _sha_text(body[left:right]),
                    "segment_id": row["segment_id"],
                }
            )
            continue
        evidence.append(_segment_evidence(conn, revision_id=revision_id, body=body, row=row)
                        | {"start": left, "end": right, "quote": body[left:right]})
        covered.append((left, right))

    def _gap(left: int, right: int) -> dict:
        text = body[left:right]
        if all(character in "\r\n" for character in text):
            kind = "line_break_gap"
        elif not text.strip():
            kind = "whitespace_only_gap"
        else:
            raise SeedError("原始范围出现了未被片段覆盖的正文")
        return {
            "start": left,
            "end": right,
            "chars": right - left,
            "kind": kind,
            "sha256": _sha_text(text),
            "utf16_units": _utf16_units(text),
        }

    gaps = []
    cursor = start
    for left, right in covered:
        if left < cursor:
            raise SeedError("证据区间重叠")
        if left > cursor:
            gaps.append(_gap(cursor, left))
        cursor = right
    if cursor < end:
        gaps.append(_gap(cursor, end))
    if not evidence:
        raise SeedError("输入范围没有任何非空白真实片段")
    return evidence, gaps, whitespace_only


def _supplementary_context(conn, *, revision_id: str, body: str, start: int, end: int) -> dict:
    """v2：纯空白原引用另取真实相邻上下文片段（不伪造额外来源片段）。

    优先取「包含原 range 且正文非空白」的已冻结片段；没有就取距离原 range
    最近的合法片段，距离 = ``max(orig_start - seg_end, seg_start - orig_end, 0)``，
    并列取较小 range_start。
    """
    rows = _segment_rows(conn, revision_id)
    if not rows:
        raise SeedError("修订没有冻结 segments，无法取补充上下文")
    candidates = []
    for row in rows:
        seg_start, seg_end = int(row["range_start"]), int(row["range_end"])
        if not _has_nonwhitespace(body[seg_start:seg_end]):
            continue
        contains = seg_start <= start and end <= seg_end
        distance = max(start - seg_end, seg_start - end, 0)
        # 排序键首位是「不包含」：先取包含原范围的非空白片段，再按距离/起点。
        candidates.append((not contains, distance, seg_start, seg_end, row))
    if not candidates:
        raise SeedError("没有可用作补充上下文的非空白真实片段")
    candidates.sort(key=lambda item: (item[0], item[1], item[2]))
    not_containing, distance, seg_start, seg_end, row = candidates[0]
    # 包含关系按**选中的真实片段与原范围**重新计算，不从排序键反推布尔语义。
    contains = seg_start <= start and end <= seg_end
    if contains == not_containing:  # 自证：两个独立计算结果必须互补
        raise SeedError("补充上下文包含关系自相矛盾")
    evidence = _segment_evidence(conn, revision_id=revision_id, body=body, row=row)
    return {
        "evidence": evidence,
        "selection_rule": (
            "containing_nonwhitespace_segment" if contains
            else "nearest_nonwhitespace_segment"
        ),
        "distance": int(distance),
        "contains_original_range": bool(contains),
        "segment_id": row["segment_id"],
        "range": [seg_start, seg_end],
        "segment_sha256": _sha_text(body[seg_start:seg_end]),
    }


def _case_payload(*, input_id: str, evidence: list[dict], recorded_at: str,
                  blank_original: bool = False) -> dict:
    """冻结的合成待确认案例：无 label、无训练授权、选项是明示模型提议。"""
    return {
        "schema_version": "pensieve-judgment/1",
        "case_id": f"d3-{input_id}",
        "case_version": 1,
        "owner_id": OWNER,
        "episode_id": f"d3-episode-{input_id}",
        "lineage_group_id": f"d3-lin-{input_id}",
        "recorded_at": recorded_at,
        "occurred_at": None,
        "information_cutoff": None,
        "time_precision": "day",
        "context": {
            "time_of_day": None,
            "available_minutes": None,
            "energy": None,
            "goal": None,
            "constraints": [],
        },
        "options": [
            {
                "option_id": "d3-option-a",
                "text": "合成选项 A",
                "duration_minutes": None,
                "origin": "model_proposal",
                "confirmed": False,
            },
            {
                "option_id": "d3-option-b",
                "text": "合成选项 B",
                "duration_minutes": None,
                "origin": "model_proposal",
                "confirmed": False,
            },
        ],
        "question": {
            "question_id": "d3-question",
            "question_version": 1,
            "options_version": 1,
            "type": "choice",
            "task": "predict_endorsed_action",
            "prompt": (
                SUPPLEMENT_PROMPT if blank_original
                else "合成待确认问题：如果只按当时知道的信息，你希望选择哪项？"
            ),
        },
        "observed_option_id": None,
        "outcome": None,
        "label": None,
        "field_evidence": {"episode": evidence},
        "status": "needs_clarification",
        "usage": {"assistance": False, "training": False},
        "blocking_reasons": [],
        "memory_context": "none",
    }


def _diary_recorded_at(db: Database, diary_id: str) -> str:
    row = db._conn.execute(
        "SELECT diary_date FROM diaries WHERE id=?", (diary_id,)
    ).fetchone()
    if row is None:
        return "2000-01-01T12:00:00+00:00"
    return f"{row['diary_date']}T12:00:00+00:00"


# —— 种子准备的有界小批事务 ————————————————————————————
# 逐条日记/案例各开一次业务事务时，10k/100k 规模的准备阶段被逐条提交（以及
# 每次提交后的有界维护）拖住：Root 实测前约 460s 只完成日记/修订，1020s 才
# 建立 15.1MB 映射。这里只把**种子准备**的写入合并成有界小批；批内仍然逐条
# 调用真实业务入口（insert_diary/create_revision/create_run/save_case），共用
# 一个既有 ``Database.transaction`` 边界，不改预算、校验或验收，也不做 SQL
# 级 bulk 写入。
#
# 批大小受冻结的变化页硬预算约束：一个外层事务就是同步日志的一个 group，
# ``changes_page_max_items=200``（超过即 ``change_group_too_large``，客户端
# 无法整组原子应用）。一条种子日记行会登记 5 条变化（日记 1 + 首草稿/日记
# 版本 2 + 修订/日记 2），所以 32 条/批最多 160 条变化，仍在 200 以内；一条
# 案例行只登记 1 条，32 条/批同样安全。
SEED_BATCH_SIZE = 32


class SeedBatchError(SeedError):
    """某个种子小批失败：本批真实业务写已整体回滚，已提交批的映射与计数保持。"""

    def __init__(self, progress: "_SeedBatchProgress", batch_index: int,
                 input_id, cause: BaseException) -> None:
        super().__init__(
            f"种子{progress.stage}第 {batch_index} 批失败（批次大小 {progress.batch_size}，"
            f"本批真实业务写已整体回滚，未提交行不写入映射与 manifest）："
            f"{type(cause).__name__}: {cause}；失败输入={input_id}；"
            f"已提交 {progress.committed_batches} 批共 {progress.committed_records} 条，"
            f"最后完整批最后一条={progress.last_committed_input_id}"
        )
        self.stage = progress.stage
        self.batch_index = batch_index
        self.batch_size = progress.batch_size
        self.input_id = input_id
        self.cause_type = type(cause).__name__
        self.committed_batches = progress.committed_batches
        self.committed_records = progress.committed_records
        self.last_committed_input_id = progress.last_committed_input_id


class _SeedBatchProgress:
    """已提交小批的计数与最后一条已提交输入；只统计真正提交的批。"""

    def __init__(self, stage: str) -> None:
        self.stage = stage
        self.batch_size = SEED_BATCH_SIZE
        self.committed_batches = 0
        self.committed_records = 0
        self.last_committed_input_id = None

    def commit(self, rows: list) -> None:
        if not rows:
            return
        self.committed_batches += 1
        self.committed_records += len(rows)
        self.last_committed_input_id = rows[-1]["input_id"]

    def report(self) -> dict:
        return {
            "stage": self.stage,
            "batch_size": self.batch_size,
            "committed_batches": self.committed_batches,
            "committed_records": self.committed_records,
            "last_committed_input_id": self.last_committed_input_id,
        }


def _bounded_batches(records, size: int = SEED_BATCH_SIZE):
    """把流式输入切成固定小批；内存中最多驻留 ``size`` 条原始记录。"""
    batch: list = []
    for record in records:
        batch.append(record)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _apply_seed_increments(summary: dict, increments: dict) -> None:
    """批提交成功后才把该批计数并入 summary；回滚批不产生任何计数。"""
    for key, value in increments.items():
        if isinstance(value, dict):
            bucket = summary.setdefault(key, {})
            for name, count in value.items():
                bucket[name] = int(bucket.get(name, 0)) + int(count)
        else:
            summary[key] = int(summary.get(key, 0)) + int(value)


def _seed_diary_row(database: Database, entry: dict, failures: list) -> dict:
    """一条日记的真实业务写（``insert_diary`` + ``create_revision``）。

    返回待确认信息；映射哈希与计数由调用方在本批提交成功后才采用。
    """
    body = _verify_diary_record(entry, failures)
    if not body:
        # 没有正文就不可能适配成真实领域行：直接失败，不跳过记录。
        raise SeedError(f"输入日记缺少合法正文：{entry.get('id')}")
    created = database.insert_diary(entry["date"], body)
    revision = database.create_revision(
        created["id"],
        body,
        template_version=RECIPE,
        template_date=entry["date"],
    )
    return {
        "input_id": entry["id"],
        "diary_id": created["id"],
        "revision_id": revision["id"],
        "body": body,
        "input_hash": _canonical_bytes(
            {
                "input_id": entry["id"],
                "diary_id": created["id"],
                "revision_id": revision["id"],
                "sha256": _sha_text(body),
            }
        ),
    }


def _seed_case_row(database: Database, repo: JudgmentRepository, entry: dict, *,
                   failures: list, revision_by_diary: dict, bodies: dict) -> dict:
    """一条案例的真实业务写（``create_run`` + ``save_case``）与待确认映射。"""
    mapped = revision_by_diary.get(entry.get("diary_id"))
    if mapped is None:
        # 全量输入绝不允许静默跳过：缺映射就是适配失败。
        raise SeedError(f"案例 {entry.get('id')} 的日记没有映射")
    body = bodies[entry["diary_id"]]
    if not _verify_case_record(entry, body, failures):
        raise SeedError(f"输入案例原始范围无效：{entry.get('id')}")
    start, end = int(entry["start_cp"]), int(entry["end_cp"])
    quote = body[start:end]
    if _sha_text(quote) != entry["quote_sha256"]:
        raise SeedError(f"输入 quote hash 与原文不一致：{entry['id']}")
    blank_original = not _has_nonwhitespace(quote)
    supplementary = None
    counts: dict = {}
    if blank_original:
        supplementary = _supplementary_context(
            database._conn,
            revision_id=mapped["revision_id"],
            body=body,
            start=start,
            end=end,
        )
        evidence = [supplementary["evidence"]]
        gaps = []
        whitespace_only: list = []
        counts["blank_original_cases"] = 1
        counts["supplementary_cases"] = 1
        if supplementary["contains_original_range"]:
            counts["supplementary_containing_original"] = 1
        else:
            counts["supplementary_nearest"] = 1
            counts["supplementary_not_containing_original"] = 1
    else:
        evidence, gaps, whitespace_only = _evidence_for_span(
            database._conn,
            revision_id=mapped["revision_id"],
            body=body,
            start=start,
            end=end,
        )
    run = repo.create_run(
        owner_id=OWNER,
        revision_id=mapped["revision_id"],
        capture_mode="freeform",
        recipe_version=RECIPE,
    )
    payload = _case_payload(
        input_id=entry["id"],
        evidence=evidence,
        recorded_at=_diary_recorded_at(database, mapped["diary_id"]),
        blank_original=blank_original,
    )
    saved = repo.save_case(
        payload, owner_id=OWNER, run_id=run["id"], expected_version=0
    )
    gaps_by_kind: dict = {}
    for gap in gaps:
        gap_kind = gap.get("kind") or "unknown"
        gaps_by_kind[gap_kind] = gaps_by_kind.get(gap_kind, 0) + 1
    record_kind = entry.get("kind") or "unknown"
    increments = {
        **counts,
        "cases": 1,
        "evidence_segments": len(evidence),
        "gaps": len(gaps),
        "gaps_by_kind": gaps_by_kind,
        "whitespace_only_spans_skipped": len(whitespace_only),
        "split_evidence_cases": 1 if len(evidence) > 1 else 0,
        "per_kind": {record_kind: 1},
    }
    mapping = {
        "input_id": entry["id"],
        "kind": entry.get("kind"),
        "input_diary_id": entry.get("diary_id"),
        "case_id": saved["case"]["case_id"],
        "revision_id": mapped["revision_id"],
        "diary_id": mapped["diary_id"],
        "original": {
            "start_cp": start,
            "end_cp": end,
            "code_points": end - start,
            "utf16_start": _utf16_units(body[:start]),
            "utf16_end": _utf16_units(body[:start]) + _utf16_units(quote),
            "utf16_units": _utf16_units(quote),
            "quote_sha256": entry["quote_sha256"],
            "has_nonwhitespace": _has_nonwhitespace(quote),
        },
        "blank_original": blank_original,
        "evidence": [
            {
                "segment_id": item["segment_id"],
                "start": item["start"],
                "end": item["end"],
                "sha256": _sha_text(item["quote"]),
                "origin": item["origin"],
            }
            for item in evidence
        ],
        "gaps": gaps,
        "whitespace_only_spans_skipped": len(whitespace_only),
        "whitespace_only_spans": whitespace_only,
        "supplementary": (
            {
                "role": SUPPLEMENT_ROLE,
                "selection_rule": supplementary["selection_rule"],
                "distance": supplementary["distance"],
                "contains_original_range": supplementary["contains_original_range"],
                "segment_id": supplementary["segment_id"],
                "range": supplementary["range"],
                "segment_sha256": supplementary["segment_sha256"],
                "original_reference_has_no_nonwhitespace_evidence": True,
            }
            if supplementary is not None
            else None
        ),
    }
    return {
        "input_id": entry["id"],
        "mapping": mapping,
        "input_hash": _canonical_bytes(mapping),
        "increments": increments,
    }


def seed_d3(*, fixtures: Path, db_path: Path, manifest_path: Path,
            limit: int | None = None, quiet: bool = False,
            verify_input_contract: bool = False,
            strict_supplements: bool = False) -> dict:
    """按 ``d3-unconfirmed-v2`` 把 D3 中间格式适配成真实业务库。

    ``verify_input_contract``/``strict_supplements`` 默认关闭只为让库内最小冒烟
    调用可跑通：关闭时 manifest 会明确写 ``verified=false``/``supplements.failed``，
    ``run`` 的 qualification 会因此不合格。CLI（Root 真正执行 D3 的入口）默认
    打开这两项，任何输入/领域失配都直接失败，不跳过记录。

    写入按 ``SEED_BATCH_SIZE`` 条有界小批提交：批内仍逐条走真实业务入口，只是
    共用一次 ``Database.transaction``；任一行失败则整批回滚，该批不写映射、不计
    数，已提交批的映射/计数保持，并由 ``SeedBatchError`` 保留阶段、失败输入与
    最后完整批证据。不缓存全量输入，不做 SQL bulk，也不自动重跑或 resume。
    批大小同时受同步变化页硬预算约束（见 ``SEED_BATCH_SIZE``）。
    """
    fixtures = Path(fixtures)
    manifest_path = Path(manifest_path)
    diaries_path = fixtures / "diaries.jsonl"
    cases_path = fixtures / "cases.jsonl"
    if not diaries_path.exists() or not cases_path.exists():
        raise SeedError(f"缺少 D3 输入文件：{fixtures}")
    started = time.monotonic()
    mappings_path = manifest_path.with_suffix(".mappings.jsonl")
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    mappings_path.unlink(missing_ok=True)
    db = Database(db_path)
    repo = JudgmentRepository(db)
    failures: list = []
    summary: dict = {
        "recipe": RECIPE,
        "previous_recipe": RECIPE_V1,
        "fixtures": {
            "diaries": _file_fingerprint(diaries_path),
            "cases": _file_fingerprint(cases_path),
        },
        "diaries": 0,
        "cases": 0,
        "evidence_segments": 0,
        "split_evidence_cases": 0,
        "limited_out": 0,
        "blank_original_cases": 0,
        "supplementary_cases": 0,
        "supplementary_containing_original": 0,
        "supplementary_nearest": 0,
        "supplementary_not_containing_original": 0,
        "gaps": 0,
        "gaps_by_kind": {},
        "whitespace_only_spans_skipped": 0,
        "per_kind": {},
        "mapping_file": mappings_path.name,
        "started_at": _now_iso(),
    }
    total_input_hash = hashlib.sha256()
    try:
        # —— 日记与修订：真实业务入口，重复日期明确失败 —————————————
        revision_by_diary: dict[str, dict] = {}
        bodies: dict[str, str] = {}
        diary_progress = _SeedBatchProgress("日记/修订")
        case_progress = _SeedBatchProgress("案例")
        index = 0
        for batch_index, chunk in enumerate(_bounded_batches(_read_jsonl(diaries_path))):
            selected = []
            for entry in chunk:
                over_limit = limit is not None and index >= limit
                index += 1
                if over_limit:
                    summary["limited_out"] += 1
                    continue
                selected.append(entry)
            if not selected:
                continue
            rows: list = []
            current = None
            try:
                with db.transaction():
                    for entry in selected:
                        current = entry
                        rows.append(_seed_diary_row(db, entry, failures))
            except Exception as exc:  # noqa: BLE001 - 整批回滚后如实留痕
                raise SeedBatchError(
                    diary_progress,
                    batch_index,
                    current.get("id") if isinstance(current, dict) else None,
                    exc,
                ) from exc
            for row in rows:
                revision_by_diary[row["input_id"]] = {
                    "diary_id": row["diary_id"],
                    "revision_id": row["revision_id"],
                }
                bodies[row["input_id"]] = row["body"]
                summary["diaries"] += 1
                total_input_hash.update(row["input_hash"])
            diary_progress.commit(rows)
        # —— 案例：逐条核 hash → 逐段证据 → save_case ———————————
        index = 0
        for batch_index, chunk in enumerate(_bounded_batches(_read_jsonl(cases_path))):
            selected = []
            for entry in chunk:
                over_limit = limit is not None and index >= limit
                index += 1
                if over_limit:
                    summary["limited_out"] += 1
                    continue
                if limit is not None and revision_by_diary.get(entry.get("diary_id")) is None:
                    # --limit 小档允许跳过未映射的日记；全量输入仍由
                    # _seed_case_row 缺映射失败，不静默跳过。
                    summary["limited_out"] += 1
                    continue
                selected.append(entry)
            if not selected:
                continue
            rows = []
            current = None
            try:
                with db.transaction():
                    for entry in selected:
                        current = entry
                        rows.append(
                            _seed_case_row(
                                db,
                                repo,
                                entry,
                                failures=failures,
                                revision_by_diary=revision_by_diary,
                                bodies=bodies,
                            )
                        )
            except Exception as exc:  # noqa: BLE001 - 整批回滚后如实留痕
                raise SeedBatchError(
                    case_progress,
                    batch_index,
                    current.get("id") if isinstance(current, dict) else None,
                    exc,
                ) from exc
            for row in rows:
                # 只有本批真正提交才确认映射与计数：回滚批不得冒充已提交。
                _append_jsonl(mappings_path, row["mapping"])
                _apply_seed_increments(summary, row["increments"])
                total_input_hash.update(row["input_hash"])
            case_progress.commit(rows)
        summary["batches"] = {
            "size": SEED_BATCH_SIZE,
            "diaries": diary_progress.report(),
            "cases": case_progress.report(),
        }
        # —— 九类补充旅程：真实领域入口准备 —————————————————
        supplements = _seed_supplements(db, repo)
        summary["supplements"] = supplements
        # 无法从业务行反推、但由**真实写输入/返回**提供的登记 hint（例如草稿
        # accepted_spans、接受的 personal_item 版本绑定）。没有来源的字段仍会在
        # 参考端被明确标未证，不能靠这里补答案。
        summary["detail_hints"] = supplements.get("hints") or []
        summary["domain_validation"] = _validate_seed(db)
        summary["input_contract"] = {
            "verified": bool(verify_input_contract) and not failures,
            "mode": "strict" if verify_input_contract else "smoke",
            "failures": failures[:50],
            "failure_count": len(failures),
            "checks": [
                "diary body/sha256/code_points/utf16_units",
                "case start_cp/end_cp/quote_sha256/quote_code_points",
                "case utf16_start/utf16_end/quote_utf16_units",
            ],
        }
        summary["hashes"] = {
            "mapping_sha256": total_input_hash.hexdigest(),
            "mapping_file": _file_fingerprint(mappings_path) if mappings_path.exists() else None,
        }
        # 七页大 case 另列：wire 冻结声明（只核未被改写）与真实业务旅程分开记。
        # 业务期望已由 _seed_seven_page_business 从写入后的业务行算出并冻结，
        # 这里只把两者放进 manifest；seed 本身不声称读过协议详情。
        wire_fixture = _seven_page_block(None, None)
        summary["seven_page_case"] = {
            "role": "separate_fixture_and_business_journey_not_d3_input",
            "manifest_kind": SEVEN_PAGE_BUSINESS_MANIFEST_KIND,
            "wire_fixture": {
                "fixture": str(SEVEN_PAGE_FIXTURE_PATH),
                "scenario": SEVEN_PAGE_SCENARIO,
                "expected_bytes": SEVEN_PAGE_BYTES,
                "expected_total_hash": SEVEN_PAGE_HASH,
                "expected_page_count": SEVEN_PAGE_COUNT,
                "declared": wire_fixture.get("declared"),
                "declared_matches_frozen": wire_fixture.get("declared_matches_frozen"),
                "read_in_this_run": False,
            },
            "business_journey": supplements.get("seven_page_business")
            or {
                "role": "business_journey",
                "verified": False,
                "reason": "business_journey_not_seeded",
            },
            "verified": False,
            "reason": "not_read_during_seed",
        }
        summary["finished_at"] = _now_iso()
        summary["elapsed_seconds"] = round(time.monotonic() - started, 3)
        summary["memory"] = _self_memory()
        _write_json(manifest_path, summary)
        if failures and verify_input_contract:
            raise SeedError(
                f"输入合同核对失败 {len(failures)} 项（见 {manifest_path}）"
            )
        if supplements.get("failed") and strict_supplements:
            raise SeedError(
                "九类补充旅程失败："
                + json.dumps(supplements["failed"], ensure_ascii=False)[:400]
            )
        if not quiet:
            print(
                json.dumps(
                    {
                        "diaries": summary["diaries"],
                        "cases": summary["cases"],
                        "evidence_segments": summary["evidence_segments"],
                        "split_evidence_cases": summary["split_evidence_cases"],
                        "limited_out": summary["limited_out"],
                        "blank_original_cases": summary["blank_original_cases"],
                        "input_contract_verified": summary["input_contract"]["verified"],
                        "elapsed_seconds": summary["elapsed_seconds"],
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                )
            )
        return summary
    finally:
        db.close()


def _validate_seed(db: Database) -> dict:
    """种子必须通过与真实导出/恢复同域的领域与备份校验，不能只看条数。"""
    result: dict = {}
    try:
        from server.backup import validate_references

        # 完整备份校验已经覆盖案例和回答；成功时无需重复扫描。
        validate_references(db)
        return {"stored_cases": "ok", "answers": "ok", "backup_references": "ok", "ok": True}
    except Exception as exc:  # noqa: BLE001 - 保留原失败，分项检查仅补诊断
        result["backup_references"] = f"{type(exc).__name__}: {exc}"[:400]
    try:
        from server.judgments.repository import validate_stored_cases

        validate_stored_cases(db)
        result["stored_cases"] = "ok"
    except Exception as exc:  # noqa: BLE001 - 真实失败要进报告
        result["stored_cases"] = f"{type(exc).__name__}: {exc}"[:400]
    try:
        from server.judgments.review import validate_answers

        validate_answers(db)
        result["answers"] = "ok"
    except Exception as exc:  # noqa: BLE001
        result["answers"] = f"{type(exc).__name__}: {exc}"[:400]
    result["ok"] = all(value == "ok" for value in result.values())
    return result


def _registry_outer_version(db: Database, entity_type: str, entity_id: str) -> int | None:
    """登记 outerV（只用于给 hint 绑定 key，不拿来补业务答案）。"""
    row = db._conn.execute(
        "SELECT entity_version FROM sync_entity_registry"
        " WHERE owner_id=? AND entity_type=? AND entity_id=?",
        (OWNER, entity_type, entity_id),
    ).fetchone()
    return int(row["entity_version"]) if row is not None else None


def _seed_supplements(db: Database, repo: JudgmentRepository) -> dict:
    """九类补充状态：用真实领域入口准备，失败逐项记录（不伪造、不跳过）。

    同时从**真实写输入/返回**采集无法从业务行反推的登记 hint：
    - 草稿 accepted_spans：``save_draft`` 的输入本身不带 span 来源（冻结口径 []）；
    - 正式条目 export_eligible / statement_type：``dataset_service.approve`` 的输入；
    - accepted candidate 的 item_ref：``approve`` 返回的真实条目版本绑定。
    hint 只记录来源，不补造业务正文，不改对账判定。
    """
    result: dict = {"started": [], "failed": [], "counts": {}, "hints": []}
    hints: list = result["hints"]
    # 这里只保留旅程真正消费的清单：不再为「占位表达式」做无用的全表读。
    cases = [row["case_id"] for row in db._conn.execute(
        "SELECT DISTINCT case_id FROM judgment_case_versions ORDER BY case_id"
    ).fetchall()]

    # draft：真实 save_draft（accepted_spans 无来源 → 冻结为 []）
    diary_row = db._conn.execute(
        "SELECT id FROM diaries ORDER BY diary_date LIMIT 1"
    ).fetchone()
    if diary_row is not None:
        try:
            db.save_draft(diary_row["id"], "补充旅程合成草稿正文。", device_id="dev-d3-supp")
            result["started"].append("draft")
            draft_version = _registry_outer_version(db, "draft", diary_row["id"])
            if draft_version is not None:
                hints.append(
                    {
                        "entity_type": "draft",
                        "entity_id": diary_row["id"],
                        "entity_version": draft_version,
                        "accepted_spans": [],
                        "source": "save_draft_input_has_no_span_source",
                    }
                )
        except Exception as exc:  # noqa: BLE001 - 明确记录真实失败
            result["failed"].append({"class": "draft", "error": f"{type(exc).__name__}: {exc}"[:300]})

    # candidate + personal_item：真实 insert_candidates → dataset_service.approve
    if diary_row is not None:
        try:
            revision = db._conn.execute(
                "SELECT id, raw_text FROM diary_revisions WHERE diary_id=?"
                " ORDER BY revision_no DESC LIMIT 1",
                (diary_row["id"],),
            ).fetchone()
            if revision is not None:
                segment = db._conn.execute(
                    "SELECT range_start, range_end FROM revision_segments"
                    " WHERE revision_id=? ORDER BY range_start LIMIT 1",
                    (revision["id"],),
                ).fetchone()
                if segment is not None:
                    start, end = int(segment["range_start"]), int(segment["range_end"])
                    quote = revision["raw_text"][start:end]
                    inserted = db.insert_candidates(
                        revision["id"],
                        [
                            {
                                "id": "cand-d3-supp-1",
                                "kind": "fact",
                                "statement_type": "explicit_statement",
                                "payload": {"statement": quote},
                                "evidence": [{"quote": quote, "span": [start, end]}],
                                "display_text": quote,
                                "status": "proposed",
                            }
                        ],
                    )
                    result["started"].append("candidate")
                    if inserted:
                        from server import dataset_service

                        candidate = next(
                            (item for item in db.list_candidates() if item["id"] == inserted[0]["id"]),
                            None,
                        )
                        if candidate is not None:
                            item = dataset_service.approve(db, candidate)
                            result["started"].append("personal_item")
                            candidate_version = _registry_outer_version(
                                db, "candidate", candidate["id"]
                            )
                            item_outer = _registry_outer_version(
                                db, "personal_item", item["id"]
                            )
                            if candidate_version is not None and item_outer is not None:
                                hints.append(
                                    {
                                        "entity_type": "candidate",
                                        "entity_id": candidate["id"],
                                        "entity_version": candidate_version,
                                        # 真实接受返回的条目 outerV：冻结绑定，不是 latest。
                                        "promoted_item_ref": {
                                            "entity_type": "personal_item",
                                            "entity_id": item["id"],
                                            "entity_version": int(item_outer),
                                        },
                                        "source": "dataset_service.approve_return_value",
                                    }
                                )
                            if item_outer is not None:
                                hints.append(
                                    {
                                        "entity_type": "personal_item",
                                        "entity_id": item["id"],
                                        "entity_version": int(item_outer),
                                        "export_eligible": bool(item.get("export_eligible")),
                                        "statement_type": item.get("statement_type"),
                                        "source": "dataset_service.approve_input",
                                    }
                                )
        except Exception as exc:  # noqa: BLE001
            result["failed"].append(
                {"class": "candidate/personal_item", "error": f"{type(exc).__name__}: {exc}"[:300]}
            )

    # question + legacy answers_v2：真实 insert_question / insert_answer
    try:
        db.insert_question(
            {
                "id": "q-d3-supp-1",
                "type": "decision_review",
                "prompt": "补充旅程合成问题：这条记录更接近哪类？",
                "options": ["合成选项 A", "合成选项 B"],
                "metadata": {"phase": "endorsed_preference", "topic": "d3-supp"},
                "status": "open",
            }
        )
        result["started"].append("question")
        db.insert_answer("q-d3-supp-1", "合成选项 A")
        result["started"].append("question_answer_v2")
    except Exception as exc:  # noqa: BLE001
        result["failed"].append(
            {"class": "question", "error": f"{type(exc).__name__}: {exc}"[:300]}
        )

    # judgment_answer：真实 review.answer_case（clarify，不产生 label）
    if cases:
        try:
            from server.judgments.review import answer_case
            from server.judgments.schema import AnswerRequest, ClarifyAnswer

            case = repo.get_case(cases[0], owner_id=OWNER)
            if case is not None:
                question = case["case"]["question"]
                body = AnswerRequest(
                    answer=ClarifyAnswer(
                        expected_case_version=case["case"]["case_version"],
                        question_id=question["question_id"],
                        question_version=question["question_version"],
                        options_version=question["options_version"],
                        action="clarify",
                        free_text="补充旅程合成澄清，不含本人判断。",
                    )
                )
                answer_case(db, cases[0], OWNER, body)
                result["started"].append("judgment_answer")
        except Exception as exc:  # noqa: BLE001
            result["failed"].append(
                {"class": "judgment_answer", "error": f"{type(exc).__name__}: {exc}"[:300]}
            )

    # export_file：真实 build_export + dataset_exports 冻结清单（与 HTTP 路由同域）
    items = list(db.list_dataset_items())
    if items:
        try:
            from server.datasets.export import EXPORT_FORMAT_PERSONAL, build_export
            from server.personal import now_iso
            from server.sync.journal import record_change

            built = build_export(items, fmt=EXPORT_FORMAT_PERSONAL, seed="d3-synthetic")
            with db.transaction():
                db._conn.execute(
                    "INSERT INTO dataset_exports(id, format, recipe, snapshot_ref,"
                    " manifest_json, status, created_at, finished_at, files_json)"
                    " VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        built["id"],
                        built["format"],
                        built["manifest"].get("recipe_version", ""),
                        built["id"],
                        json.dumps(built["manifest"], ensure_ascii=False),
                        "succeeded",
                        now_iso(),
                        now_iso(),
                        json.dumps(built["files"], ensure_ascii=False),
                    ),
                )
                record_change(
                    db,
                    entity_type="export_file",
                    entity_id=built["id"],
                    lifecycle="ready",
                    projection={
                        "entity_type": "export_file",
                        "recipe": built["manifest"].get("recipe_version", ""),
                        "status": "succeeded",
                        "format": built["format"],
                    },
                )
                db._commit()
            result["started"].append("export_file")
        except Exception as exc:  # noqa: BLE001
            result["failed"].append(
                {"class": "export_file", "error": f"{type(exc).__name__}: {exc}"[:300]}
            )

    # judgment_package：真实 judgment 回答/审核/导出旅程。
    # 原 D3 输入案例没有 label/训练许可，不能改它们凑导出；这里另建明确标记的
    # 合成补充日记/案例，只走真实 answer_case → review_case → preview → build。
    try:
        result["judgment_export"] = _seed_judgment_export(db, repo)
        result["started"].append("judgment_package")
    except Exception as exc:  # noqa: BLE001 - 真实失败要进报告
        result["failed"].append(
            {"class": "judgment_package", "error": f"{type(exc).__name__}: {exc}"[:300]}
        )

    # 七页业务大案例：原 v4 协议样例保持冻结；另建真实业务旅程并把写入后的
    # 业务行 canonical 字节/分页/规模冻结进 manifest（执行期只读）。
    try:
        result["seven_page_business"] = _seed_seven_page_business(db, repo)
        result["started"].append("seven_page_business")
    except Exception as exc:  # noqa: BLE001 - 真实失败要进报告
        result["failed"].append(
            {"class": "seven_page_business", "error": f"{type(exc).__name__}: {exc}"[:300]}
        )

    result["counts"] = {
        "candidates": int(
            db._conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
        ),
        "dataset_items": int(
            db._conn.execute("SELECT COUNT(*) FROM dataset_items").fetchone()[0]
        ),
        "questions": int(
            db._conn.execute("SELECT COUNT(*) FROM questions_v2").fetchone()[0]
        ),
        "legacy_answers": int(
            db._conn.execute("SELECT COUNT(*) FROM answers_v2").fetchone()[0]
        ),
        "judgment_answers": int(
            db._conn.execute("SELECT COUNT(*) FROM judgment_answers").fetchone()[0]
        ),
        "exports": int(
            db._conn.execute("SELECT COUNT(*) FROM dataset_exports").fetchone()[0]
        ),
        "judgment_exports": int(
            db._conn.execute(
                "SELECT COUNT(*) FROM dataset_exports"
                " WHERE recipe LIKE 'judgment-export/%' AND status='succeeded'"
            ).fetchone()[0]
        ),
        "drafts": int(
            db._conn.execute("SELECT COUNT(*) FROM diary_drafts").fetchone()[0]
        ),
        "registered_classes": sorted(
            {
                row["entity_type"]
                for row in db._conn.execute(
                    "SELECT DISTINCT entity_type FROM sync_entity_registry"
                ).fetchall()
            }
        ),
    }
    result["missing_classes"] = [
        name for name in NINE_CLASSES if name not in result["counts"]["registered_classes"]
    ]
    return result


def _supplement_free_date(db: Database) -> str:
    """给合成补充日记挑一个真实可用的日期（不覆写任何已有日记）。"""
    base = datetime(1990, 1, 1)
    for offset in range(3650):
        value = (base + timedelta(days=offset)).strftime("%Y-%m-%d")
        if db._conn.execute("SELECT 1 FROM diaries WHERE diary_date=?", (value,)).fetchone() is None:
            return value
    raise SeedError("没有可用的合成补充日记日期")


def _seed_judgment_export(db: Database, repo: JudgmentRepository) -> dict:
    """真实 judgment 回答/审核/导出旅程：生成至少一个非空 judgment_package 导出。

    原 D3 输入案例固定为未确认 ``model_proposal``、无 label/训练许可，不能改
    它们来凑导出。这里另建一份**明确标记为合成**的补充日记/修订/案例（前缀
    ``d3-supp-``、manifest 记 ``provenance``），然后只走产品自己的真实入口：
    ``create_revision`` → ``save_case``（未确认）→ ``answer_case``（本人选答；
    此处是合意模拟输入，不冒称真实用户判断）→ ``review_case``（approve，合成
    训练许可）→ ``exports.preview`` → ``exports.build``。

    返回的是**实际构建出来**的导出行（recipe/status/逐文件 hash 与 manifest
    对账），不是 domain 计数字段。失败直接抛出，由调用方记入 supplements.failed。
    """
    from server.judgments import exports as judgment_exports
    from server.judgments.api_schema import ExportFilters, ExportPreviewRequest, ExportRequest
    from server.judgments.review import answer_case, review_case
    from server.judgments.schema import AnswerRequest, ReviewRequest, SelectAnswer, Usage

    diary_date = _supplement_free_date(db)
    created = db.insert_diary(diary_date, SUPPLEMENT_JOURNEY_BODY)
    diary_id = created["id"]
    revision = db.create_revision(
        diary_id,
        SUPPLEMENT_JOURNEY_BODY,
        template_version="d3-supplement-journey",
        template_date=diary_date,
    )
    evidence, gaps, whitespace = _evidence_for_span(
        db._conn,
        revision_id=revision["id"],
        body=SUPPLEMENT_JOURNEY_BODY,
        start=0,
        end=len(SUPPLEMENT_JOURNEY_BODY),
    )
    if whitespace or gaps:
        raise SeedError("合成补充正文没有完整承载为真实证据片段")
    run = repo.create_run(
        owner_id=OWNER,
        revision_id=revision["id"],
        capture_mode="freeform",
        recipe_version=RECIPE,
    )
    saved = repo.save_case(
        _case_payload(
            input_id="supp-journey-1",
            evidence=evidence,
            recorded_at=_diary_recorded_at(db, diary_id),
        ),
        owner_id=OWNER,
        run_id=run["id"],
        expected_version=0,
    )
    case = saved["case"]
    case_id = case["case_id"]
    question = case["question"]
    answered = answer_case(
        db,
        case_id,
        OWNER,
        AnswerRequest(
            answer=SelectAnswer(
                expected_case_version=int(case["case_version"]),
                question_id=question["question_id"],
                question_version=int(question["question_version"]),
                options_version=int(question["options_version"]),
                action="select",
                option_id=case["options"][0]["option_id"],
            )
        ),
    )
    approved = review_case(
        db,
        case_id,
        OWNER,
        ReviewRequest(
            expected_version=int(answered.case_version),
            action="approve",
            # 合成补充旅程的训练许可，明确不是真实本人授权。
            usage=Usage(assistance=False, training=True),
        ),
    )
    if approved.status != "approved" or not approved.usage.training:
        raise SeedError("合成补充案例未进入真实 approve 状态")
    request = ExportPreviewRequest(
        filters=ExportFilters(case_ids=[case_id], task=None),
        target_format="agentjev",
        partition_protocol=judgment_exports.PROTOCOL,
    )
    previewed = judgment_exports.preview(db, OWNER, request)
    if previewed["exclusions"]:
        raise SeedError(
            "合成补充案例被真实导出资格拒绝："
            + json.dumps(previewed["exclusions"][:2], ensure_ascii=False)[:200]
        )
    built = judgment_exports.build(
        db,
        OWNER,
        ExportRequest(
            membership_hash=previewed["membership_hash"],
            expected_eligibility_version=1,
        ),
    )
    export_id = built["export_id"]
    row = db._conn.execute(
        "SELECT recipe, status, files_json, manifest_json FROM dataset_exports WHERE id=?",
        (export_id,),
    ).fetchone()
    if row is None or row["status"] != "succeeded":
        raise SeedError(f"judgment 导出行不是真实 succeeded：{export_id}")
    if not str(row["recipe"] or "").startswith(JUDGMENT_EXPORT_RECIPE):
        raise SeedError(f"judgment 导出配方不符：{row['recipe']}")
    files = _json_obj(row["files_json"])
    manifest = _json_obj(row["manifest_json"])
    actual_hashes = {
        name: _sha_text(text) for name, text in files.items() if isinstance(text, str)
    }
    if not actual_hashes or manifest.get("file_hashes") != actual_hashes:
        raise SeedError("judgment 导出 manifest 文件 hash 与实际 UTF-8 字节不一致")
    nonempty = sorted(
        name for name, text in files.items() if isinstance(text, str) and text
    )
    if not nonempty:
        raise SeedError("judgment 导出没有任何非空文件")
    entries = [
        {
            "name": name,
            "byte_size": len(files[name].encode("utf-8")),
            "content_hash": actual_hashes[name],
        }
        for name in sorted(actual_hashes)
    ]
    return {
        "domain": "judgment_package",
        "provenance": SUPPLEMENT_JOURNEY_PROVENANCE,
        "synthetic": True,
        "real_user_judgment": False,
        "real_model_output": False,
        "diary_id": diary_id,
        "diary_date": diary_date,
        "revision_id": revision["id"],
        "case_id": case_id,
        "case_version": int(approved.case_version),
        "case_status": approved.status,
        "training_grant": "synthetic_supplement",
        "export_id": export_id,
        "export_recipe": row["recipe"],
        "export_status": row["status"],
        "nonempty_files": nonempty,
        "files": entries,
        "file_hashes": actual_hashes,
        "content_sha256": _sha({"export_id": export_id, "files": entries}),
        "nonempty_bytes": sum(item["byte_size"] for item in entries),
    }


def _seed_seven_page_business(db: Database, repo: JudgmentRepository) -> dict:
    """真实七页业务旅程：合成日记/修订 → V1 保存 → 真实回答 → 审核 → 冻结期望。

    原 v4 协议样例的 payload 已 approved 且带 SourceEvidence 标签，直接进
    ``save_case`` 会被真实产品 guard 拒绝；也不该为凑 hash 放宽产品规则。
    这里复用同一正文/选项/证据生成规则，另建**明确合成**的大案例，只走产品
    自己的真实入口，再把写入后业务行的 canonical 字节/hash/分页冻结进 manifest。

    合成回答不是真实本人判断：``training=False``、manifest 记 provenance；执行
    期的期望只读这份 manifest，不看本次响应。失败直接抛出，由调用方记入
    ``supplements.failed``（严格 seed 会因此失败）。
    """
    from server.judgments.review import answer_case, review_case
    from server.judgments.schema import (
        AnswerRequest,
        ReviewRequest,
        SelectAnswer,
        Usage,
    )
    from tools.android.sync_fixture_bodies import (
        generate_case_payload,
        generate_revision_bodies,
    )

    fixture_path = ROOT / SEVEN_PAGE_FIXTURE_PATH
    try:
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        recipe = fixture["cases"][SEVEN_PAGE_SCENARIO]["recipe"]
    except (OSError, KeyError, ValueError) as exc:
        raise SeedError(f"七页配方不可读：{type(exc).__name__}: {exc}") from exc
    fixture_sha256 = _file_fingerprint(fixture_path)["sha256"]
    bodies = generate_revision_bodies(recipe)
    if len(bodies) != SEVEN_PAGE_BUSINESS_REVISIONS:
        raise SeedError(f"七页配方修订数不符：{len(bodies)}")
    body_budget = int(recipe.get("body_max_code_points") or 0)
    if int(details.DETAIL_CHUNK_MAX_BYTES) != SEVEN_PAGE_CHUNK_BYTES:
        raise SeedError(
            "生产详情分页预算已变，不能拿旧 256 KiB 声明冒充："
            f"{details.DETAIL_CHUNK_MAX_BYTES}"
        )
    revisions: dict[str, tuple[str, str]] = {}
    revision_rows: list = []
    for index, body in enumerate(bodies):
        code_points = len(body)
        if code_points <= 0 or code_points > SEVEN_PAGE_BUSINESS_BODY_MAX_CODE_POINTS:
            raise SeedError(f"七页修订 {index} 超出正文 code point 上限：{code_points}")
        if body_budget < code_points:
            raise SeedError(f"七页配方正文上限 {body_budget} 小于实际 {code_points}")
        diary_date = _supplement_free_date(db)
        diary = db.insert_diary(diary_date, body)
        revision = db.create_revision(
            diary["id"],
            body,
            template_version=SEVEN_PAGE_BUSINESS_TEMPLATE_VERSION,
            template_date=diary_date,
        )
        segments = db._conn.execute(
            "SELECT m.segment_id, m.range_start, m.range_end, s.content_hash, s.origin"
            " FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id"
            " WHERE m.revision_id=?",
            (revision["id"],),
        ).fetchall()
        if len(segments) != 1:
            raise SeedError(f"七页修订 {index} 的真实片段数不是 1：{len(segments)}")
        segment = segments[0]
        body_hash = _sha_text(body)
        if (
            int(segment["range_start"]) != 0
            or int(segment["range_end"]) != code_points
            or segment["content_hash"] != body_hash
            or segment["origin"] != "user"
        ):
            raise SeedError(f"七页修订 {index} 的真实片段与正文/hash 不符")
        recipe_revision_id = recipe["revision_id_format"] % index
        revisions[recipe_revision_id] = (revision["id"], segment["segment_id"])
        revision_rows.append(
            {
                "index": index,
                "recipe_revision_id": recipe_revision_id,
                "diary_id": diary["id"],
                "diary_date": diary_date,
                "revision_id": revision["id"],
                "segment_id": segment["segment_id"],
                "body_sha256": body_hash,
                "code_points": code_points,
            }
        )
    payload = generate_case_payload(recipe)
    # 只改「进真实业务入口必须改」的部分：owner、版本、未确认、无标签/training。
    payload["owner_id"] = OWNER
    payload["case_version"] = 1
    payload["label"] = None
    payload["status"] = "needs_review"
    payload["usage"] = {"assistance": False, "training": False}
    payload["field_evidence"].pop("label", None)
    for option in payload["options"]:
        option["confirmed"] = False
    for refs in payload["field_evidence"].values():
        for ref in refs:
            mapped = revisions.get(ref["revision_id"])
            if mapped is None:
                raise SeedError(f"七页证据引用了配方外修订：{ref['revision_id']}")
            ref["revision_id"], ref["segment_id"] = mapped
    run = repo.create_run(
        owner_id=OWNER,
        revision_id=next(iter(revisions.values()))[0],
        capture_mode="freeform",
        recipe_version=SEVEN_PAGE_BUSINESS_RECIPE,
    )
    saved = repo.save_case(
        payload, owner_id=OWNER, run_id=run["id"], expected_version=0
    )["case"]
    if int(saved["case_version"]) != 1 or saved.get("status") != "needs_review":
        raise SeedError("七页业务案例没有以 V1 未确认状态保存")
    question = saved["question"]
    answered = answer_case(
        db,
        saved["case_id"],
        OWNER,
        AnswerRequest(
            answer=SelectAnswer(
                expected_case_version=int(saved["case_version"]),
                question_id=question["question_id"],
                question_version=int(question["question_version"]),
                options_version=int(question["options_version"]),
                action="select",
                option_id=saved["options"][0]["option_id"],
            )
        ),
    )
    approved = review_case(
        db,
        saved["case_id"],
        OWNER,
        ReviewRequest(
            expected_version=int(answered.case_version),
            action="approve",
            # 合成回答，不是本人判断；也不授予训练许可。
            usage=Usage(assistance=False, training=False),
        ),
    )
    case_id = approved.case_id
    if int(approved.case_version) != SEVEN_PAGE_BUSINESS_CASE_VERSION:
        raise SeedError(f"七页业务案例版本不是 V3：{approved.case_version}")
    if approved.status != "approved" or approved.usage.training:
        raise SeedError("七页业务案例没有停在未授权的 approved 状态")
    stored = db._conn.execute(
        "SELECT payload_json FROM judgment_case_versions"
        " WHERE case_id=? AND case_version=?",
        (case_id, int(approved.case_version)),
    ).fetchone()
    if stored is None:
        raise SeedError("七页业务案例的已保存版本不存在")
    value = _json_obj(stored["payload_json"])
    if not value:
        raise SeedError("七页业务案例 payload 不是 JSON 对象")
    # 期望来自写入后的业务行（协议读之前），不是本次待验证响应。
    raw = _canonical_bytes(value)
    declared = _seven_page_declared(raw)
    options = value.get("options") or []
    evidence = value.get("field_evidence") or {}
    labels = evidence.get("label") or []
    evidence_count = sum(
        len(refs) for refs in evidence.values() if isinstance(refs, list)
    )
    if declared["page_count"] != SEVEN_PAGE_COUNT:
        raise SeedError(f"七页业务案例分页数不是 {SEVEN_PAGE_COUNT}：{declared['page_count']}")
    if declared["total_bytes"] < SEVEN_PAGE_BUSINESS_MIN_BYTES:
        raise SeedError(
            f"七页业务案例本体小于原冻结下限：{declared['total_bytes']}"
        )
    if declared["total_bytes"] > SEVEN_PAGE_BUSINESS_MAX_BYTES:
        raise SeedError(f"七页业务案例本体超过详情预算：{declared['total_bytes']}")
    if len(options) != SEVEN_PAGE_BUSINESS_OPTIONS:
        raise SeedError(f"七页业务案例选项数不符：{len(options)}")
    if evidence_count != SEVEN_PAGE_BUSINESS_EVIDENCE:
        raise SeedError(f"七页业务案例证据数不符：{evidence_count}")
    if len(labels) != 1 or labels[0].get("source_type") != "answer":
        raise SeedError("七页业务案例的标签不是真实回答证据")
    outer_version = _registry_outer_version(db, "judgment_case", case_id)
    if outer_version is None:
        raise SeedError("七页业务案例没有登记 outer 版本")
    detail_ref = details.make_detail_ref("judgment_case", case_id, outer_version)
    return {
        "role": "business_journey",
        "provenance": SEVEN_PAGE_BUSINESS_PROVENANCE,
        "synthetic": True,
        "real_user_judgment": False,
        "real_model_output": False,
        "owner_id": OWNER,
        "fixture": str(SEVEN_PAGE_FIXTURE_PATH),
        "fixture_sha256": fixture_sha256,
        "recipe": recipe.get("id"),
        "case_id": case_id,
        "case_version": int(approved.case_version),
        "business_version": int(approved.case_version),
        "outer_version": int(outer_version),
        "detail_ref": detail_ref,
        "case_status": approved.status,
        "label_source_type": "answer",
        "training": False,
        "option_count": len(options),
        "evidence_count": evidence_count,
        "revision_count": len(revision_rows),
        "revisions": revision_rows,
        "declared": declared,
        "seeded_at": _now_iso(),
        "verified": False,
        "reason": "not_read_during_seed",
    }


# —— 七页大 case：另列（不是 D3 轮次） ——————————————————————


def _seven_page_block(fixture_path: Path | None, ref: str | None) -> dict:
    """读取冻结配方声明的 7 页大 case 数值；有真实 detail ref 时才真的读块。"""
    block = {
        "role": "separate_fixture_not_d3_input",
        "expected_bytes": SEVEN_PAGE_BYTES,
        "expected_total_hash": SEVEN_PAGE_HASH,
        "expected_page_count": SEVEN_PAGE_COUNT,
        "fixture": str(fixture_path or SEVEN_PAGE_FIXTURE_PATH),
        "verified": False,
        "reason": None,
    }
    path = Path(fixture_path or SEVEN_PAGE_FIXTURE_PATH)
    if not path.is_absolute():
        path = ROOT / path
    try:
        fixture = json.loads(path.read_text(encoding="utf-8"))
        expected = fixture["cases"][SEVEN_PAGE_SCENARIO]["expected"]
        block["declared"] = {
            "case_payload_bytes": expected.get("case_payload_bytes"),
            "total_bytes": expected.get("total_bytes"),
            "total_hash": expected.get("total_hash"),
            "page_count": expected.get("page_count"),
            "page_lengths": expected.get("page_lengths"),
            "page_hashes": expected.get("page_hashes"),
        }
    except (OSError, KeyError, ValueError) as exc:
        block["reason"] = f"fixture_unavailable: {type(exc).__name__}"
        return block
    declared_ok = (
        block["declared"]["total_bytes"] == SEVEN_PAGE_BYTES
        and block["declared"]["total_hash"] == SEVEN_PAGE_HASH
        and block["declared"]["page_count"] == SEVEN_PAGE_COUNT
    )
    block["declared_matches_frozen"] = declared_ok
    if not declared_ok:
        block["reason"] = "declared_values_differ_from_frozen_numbers"
        return block
    if ref is None:
        block["reason"] = "case_not_present_in_this_database"
        return block
    block["detail_ref"] = ref
    return block


def _seven_page_declared(raw: bytes) -> dict:
    """按生产冻结 bytes 分页规则（除末页外各 256 KiB）算出声明值。"""
    page_bytes = int(details.DETAIL_CHUNK_MAX_BYTES)
    pages = [
        raw[index:index + page_bytes]
        for index in range(0, len(raw), page_bytes)
    ]
    return {
        "case_payload_bytes": len(raw),
        "total_bytes": len(raw),
        "total_hash": hashlib.sha256(raw).hexdigest(),
        "page_count": len(pages),
        "page_lengths": [len(page) for page in pages],
        "page_hashes": [hashlib.sha256(page).hexdigest() for page in pages],
        "last_page_length": len(pages[-1]) if pages else 0,
    }


def _seven_page_business_identity(stored: dict) -> dict:
    """manifest 里与身份/规模绑定的字段（不含逐页字节声明）。"""
    return {key: stored[key] for key in SEVEN_PAGE_IDENTITY_FIELDS if key in stored}


def _seven_page_business_violations(declared: dict, identity: dict) -> list[str]:
    """manifest 冻结下限：缩小规模/页数、页 hash 或字节声明不合规都显式不合格。"""
    problems: list[str] = []
    total = declared.get("total_bytes")
    if not isinstance(total, int) or isinstance(total, bool) or total < SEVEN_PAGE_BUSINESS_MIN_BYTES:
        problems.append("total_bytes_below_frozen_min")
    elif total > SEVEN_PAGE_BUSINESS_MAX_BYTES:
        problems.append("total_bytes_above_detail_budget")
    lengths = declared.get("page_lengths")
    if not isinstance(lengths, list) or not all(
        isinstance(value, int) and not isinstance(value, bool) for value in lengths
    ):
        problems.append("page_lengths_invalid")
    else:
        if declared.get("page_count") != SEVEN_PAGE_COUNT or len(lengths) != SEVEN_PAGE_COUNT:
            problems.append("page_count_not_frozen_seven")
        if any(value <= 0 or value > SEVEN_PAGE_CHUNK_BYTES for value in lengths):
            problems.append("page_length_beyond_chunk_budget")
        if any(value != SEVEN_PAGE_CHUNK_BYTES for value in lengths[:-1]):
            problems.append("page_lengths_not_full_chunks")
        if isinstance(total, int) and not isinstance(total, bool) and sum(lengths) != total:
            problems.append("page_lengths_do_not_sum_to_total")
    hashes = declared.get("page_hashes")
    if not isinstance(hashes, list) or not all(
        isinstance(value, str) and len(value) == 64 for value in hashes
    ):
        problems.append("page_hashes_invalid")
    elif isinstance(lengths, list) and len(hashes) != len(lengths):
        problems.append("page_hashes_count_mismatch")
    total_hash = declared.get("total_hash")
    if not isinstance(total_hash, str) or len(total_hash) != 64:
        problems.append("total_hash_invalid")
    if identity.get("option_count") != SEVEN_PAGE_BUSINESS_OPTIONS:
        problems.append("option_count_not_frozen")
    if identity.get("evidence_count") != SEVEN_PAGE_BUSINESS_EVIDENCE:
        problems.append("evidence_count_not_frozen")
    revisions = identity.get("revisions")
    if (
        identity.get("revision_count") != SEVEN_PAGE_BUSINESS_REVISIONS
        or not isinstance(revisions, list)
        or len(revisions) != SEVEN_PAGE_BUSINESS_REVISIONS
    ):
        problems.append("revision_count_not_frozen")
    else:
        for item in revisions:
            code_points = item.get("code_points") if isinstance(item, dict) else None
            if (
                not isinstance(code_points, int)
                or isinstance(code_points, bool)
                or not 0 < code_points <= SEVEN_PAGE_BUSINESS_BODY_MAX_CODE_POINTS
            ):
                problems.append("revision_body_over_code_point_budget")
                break
    return problems


def _seven_page_manifest_kind(path: Path) -> str | None:
    """manifest 是否带业务七页声明（旧 manifest 只有冻结 wire 声明）。"""
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    block = value.get("seven_page_case") if isinstance(value, dict) else None
    if not isinstance(block, dict):
        return None
    return block.get("manifest_kind")


def _seven_page_wire_fixture_block() -> dict:
    """wire 冻结声明（本轮不读该 payload）：只核声明值本身没有被改写。"""
    block = _seven_page_block(None, None)
    return {
        "fixture": block.get("fixture"),
        "scenario": SEVEN_PAGE_SCENARIO,
        "expected_bytes": SEVEN_PAGE_BYTES,
        "expected_total_hash": SEVEN_PAGE_HASH,
        "expected_page_count": SEVEN_PAGE_COUNT,
        "declared": block.get("declared"),
        "declared_matches_frozen": block.get("declared_matches_frozen"),
        "read_in_this_run": False,
    }


def _seven_page_business_block(
    manifest_path,
    ref,
    *,
    expected_manifest_sha256: str | None = None,
) -> dict:
    """业务七页：期望只来自 seed 时冻结的 manifest，执行期不重建基线。

    manifest 文件 hash 在 run 开始时固定并逐轮复核；显式 ref 与 manifest 不一致、
    manifest 缺失/无效/被缩小/被改写、ref 与 (case_id, outerV) 不符都明确不合格。
    """
    block = {
        "role": "business_journey",
        "manifest": str(manifest_path) if manifest_path is not None else None,
        "manifest_sha256": None,
        "expected_manifest_sha256": expected_manifest_sha256,
        "detail_ref": ref,
        "verified": False,
        "reason": None,
    }
    if manifest_path is None:
        block["reason"] = "business_manifest_missing"
        return block
    path = Path(manifest_path)
    try:
        block["manifest_sha256"] = _file_fingerprint(path)["sha256"]
    except OSError as exc:
        block["reason"] = f"business_manifest_missing: {type(exc).__name__}"
        return block
    if (
        expected_manifest_sha256 is not None
        and block["manifest_sha256"] != expected_manifest_sha256
    ):
        # run 开始时固定的 baseline 被重建/改写：整轮七页证据作废。
        block["reason"] = "business_manifest_changed"
        return block
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        container = manifest["seven_page_case"]
        if container.get("manifest_kind") != SEVEN_PAGE_BUSINESS_MANIFEST_KIND:
            block["reason"] = "business_manifest_invalid: manifest_kind"
            return block
        stored = container["business_journey"]
        declared = stored["declared"]
        identity = _seven_page_business_identity(stored)
    except (OSError, AttributeError, KeyError, TypeError, ValueError) as exc:
        block["reason"] = f"business_manifest_invalid: {type(exc).__name__}"
        return block
    if not isinstance(declared, dict) or not isinstance(identity, dict):
        block["reason"] = "business_manifest_invalid: declared"
        return block
    block["identity"] = identity
    block["wire_fixture"] = container.get("wire_fixture") or {}
    if (
        stored.get("role") != "business_journey"
        or identity.get("provenance") != SEVEN_PAGE_BUSINESS_PROVENANCE
    ):
        block["reason"] = "business_manifest_provenance_invalid"
        return block
    problems = _seven_page_business_violations(declared, identity)
    if problems:
        block["reason"] = "business_manifest_scale_invalid: " + ",".join(problems)
        return block
    manifest_ref = identity.get("detail_ref")
    try:
        expected_ref = details.make_detail_ref(
            "judgment_case", identity["case_id"], int(identity["outer_version"])
        )
    except (KeyError, TypeError, ValueError):
        block["reason"] = "business_manifest_provenance_invalid: detail_ref"
        return block
    if manifest_ref != expected_ref:
        block["reason"] = "business_manifest_ref_inconsistent"
        return block
    if ref is not None and ref != manifest_ref:
        # 显式 --seven-page-ref 与 manifest 冻结的 ref 不一致：不能混用两个基线。
        block["reason"] = "seven_page_ref_mismatch"
        return block
    block["detail_ref"] = manifest_ref
    block["declared"] = {
        "case_payload_bytes": declared.get("case_payload_bytes"),
        "total_bytes": declared.get("total_bytes"),
        "total_hash": declared.get("total_hash"),
        "page_count": declared.get("page_count"),
        "page_lengths": declared.get("page_lengths"),
        "page_hashes": declared.get("page_hashes"),
    }
    return block


def _seven_page_verify(database: Database, block: dict, *, samples=None) -> dict:
    """真实分块读取一个 7 页大 case，并按声明逐页长度/hash 核对（真 chunk 计数）。"""
    ref = block.get("detail_ref")
    if not ref:
        return block
    if block.get("reason"):
        # 读之前已判定不可用（manifest 缺失/期间被改写/缩小/ref 错配）：
        # 保留这条真实原因，不再读，也不把它盖成「观察值不符」。
        return block
    try:
        value, raw, chunks = _read_detail(database, ref)
    except (DetailError, details.DetailUnavailable) as exc:
        # 详情缺失/已被清除/分页记录不一致：保留真实失败原因，不当通过。
        block["reason"] = f"detail_unreadable: {exc}"
        return block
    declared = block.get("declared") or {}
    lengths = [item["length"] for item in chunks]
    hashes = [item["page_hash"] for item in chunks]
    block["observed"] = {
        "total_bytes": len(raw),
        "total_hash": hashlib.sha256(raw).hexdigest(),
        "page_count": len(chunks),
        "page_lengths": lengths,
        "page_hashes": hashes,
        "chunk_requests": len(chunks),
        "detail_value_type": type(value).__name__,
    }
    block["verified"] = (
        len(raw) == declared.get("total_bytes")
        and hashlib.sha256(raw).hexdigest() == declared.get("total_hash")
        and len(chunks) == declared.get("page_count")
        and lengths == declared.get("page_lengths")
        and hashes == declared.get("page_hashes")
    )
    identity = block.get("identity") or {}
    identity_reason = None
    if identity:
        # 业务路径还要核对读到的是 manifest 冻结的那个案例/业务版本/所有者，
        # 不把「另有一个字节数相同的案例」或「换了 owner 的同一份字节」当通过。
        observed_id = value.get("case_id") if isinstance(value, dict) else None
        try:
            observed_version = int(value.get("case_version"))
        except (TypeError, ValueError):
            observed_version = None
        observed_owner = value.get("owner_id") if isinstance(value, dict) else None
        try:
            expected_version = int(identity.get("business_version") or -1)
        except (TypeError, ValueError):
            expected_version = -1
        block["observed"]["case_id"] = observed_id
        block["observed"]["business_version"] = observed_version
        block["observed"]["owner_id"] = observed_owner
        identity_problems: list[str] = []
        if observed_id != identity.get("case_id"):
            identity_problems.append("case_id")
        if observed_version != expected_version:
            identity_problems.append("business_version")
        if not isinstance(observed_owner, str) or not observed_owner.strip():
            # 实际 payload 缺 owner/空 owner 本身就是不合格，不能靠 manifest 也缺
            # owner 而互相抵消成通过。
            identity_problems.append("owner_missing_or_invalid")
        elif observed_owner != identity.get("owner_id"):
            identity_problems.append("owner")
        if block["verified"] and identity_problems:
            block["verified"] = False
            identity_reason = (
                "observed_identity_differs_from_manifest: "
                + ",".join(identity_problems)
            )
    if not block["verified"]:
        block["reason"] = identity_reason or "observed_values_differ_from_declared"
    if samples is not None:
        _append_jsonl(samples, {"kind": "seven_page", **block, "at": _now_iso()})
    return block


# —— 镜像：只消费协议响应 ————————————————————————————————


class DetailError(RuntimeError):
    """详情读取失败（分页身份/长度/hash/不可达）。"""


def _logical_projection(entity_type: str, detail: dict, *, lifecycle: str,
                        entity_version: int, entity_id: str):
    """独立重建「省略投影前」的完整逻辑 wire 投影。

    只覆盖投影不依赖额外登记状态的 diary/draft/revision（其余类的投影都很小，
    一定内联；内联分支由 ``_record_from_item`` 直接从协议投影重建并校验）。
    """
    ref = details.make_detail_ref(entity_type, entity_id, int(entity_version))
    if entity_type == "diary":
        return {
            "entity_type": "diary",
            "diary_date": detail.get("diary_date"),
            "diary_version": int(entity_version),
            "diary_generation": int(detail.get("diary_generation") or 1),
            "withdrawn": bool(detail.get("withdrawn")),
        }
    if entity_type == "draft":
        return {
            "entity_type": "draft",
            "body": detail.get("body") or "",
            "draft_version": int(detail.get("draft_version") or 0),
            "accepted_spans": list(detail.get("accepted_spans") or []),
        }
    if entity_type == "revision":
        return {
            "entity_type": "revision",
            "revision_no": int(detail.get("revision_no") or 0),
            "body_hash": detail.get("body_hash"),
            "template_version": detail.get("template_version"),
            "body_ref": ref,
        }
    return None


def _read_detail(database: Database, ref: str) -> tuple[dict, bytes, list[dict]]:
    """逐块真实读取详情；返回 (值, 原始字节, 逐页元数据)。

    分页次数来自真实 ``read_detail`` 调用，不是「每个 ref 记 1 页」。
    """
    first = service.read_detail(database, ref=ref, chunk=0)
    expected = {
        key: first[key]
        for key in (
            "detail_ref",
            "entity_type",
            "entity_id",
            "entity_version",
            "total_bytes",
            "total_hash",
            "page_count",
        )
    }
    if expected["detail_ref"] != ref or details.make_detail_ref(
        expected["entity_type"], expected["entity_id"], expected["entity_version"]
    ) != ref:
        raise DetailError("详情首块 ref 漂移")
    collected = bytearray()
    pages: list[dict] = []
    for index in range(first["page_count"]):
        page = first if index == 0 else service.read_detail(database, ref=ref, chunk=index)
        if any(page[key] != value for key, value in expected.items()):
            raise DetailError("详情分页身份/总长/总 hash 漂移")
        if page["page_index"] != index or page["offset"] != len(collected):
            raise DetailError("详情分页序号/offset 不连续")
        raw = base64.b64decode(page["data_b64"], validate=True)
        if len(raw) != page["length"] or hashlib.sha256(raw).hexdigest() != page["page_hash"]:
            raise DetailError("详情分页长度/hash 不符")
        collected.extend(raw)
        pages.append(
            {
                "page_index": index,
                "offset": page["offset"],
                "length": page["length"],
                "page_hash": page["page_hash"],
            }
        )
    data = bytes(collected)
    if len(data) != first["total_bytes"] or hashlib.sha256(data).hexdigest() != first["total_hash"]:
        raise DetailError("详情重组后总长/总 hash 不符")
    value = json.loads(data.decode("utf-8"))
    if not isinstance(value, dict):
        raise DetailError("详情不是 JSON 对象")
    return value, data, pages


def _require_known_shell(shell: str) -> str:
    """快照外壳只允许 ``active``/``deleted``；别的值是未知历史，不能猜。

    ``_record_from_item`` 与 ``_derive_snapshot_lifecycle`` 共用同一信任边界：
    真实入口和 helper 不能一个拒绝、另一个默默当 upsert。
    """
    if shell not in ("active", "deleted"):
        raise Mismatch(f"快照项外壳生命周期未知：{shell!r}")
    return shell


def _record_from_item(database: Database, item: dict, high_water: int, stats: dict) -> dict:
    # 快照副本对非墓碑行只写副本状态 active；别的值是未知历史，不能猜。
    shell_lifecycle = _require_known_shell(item["lifecycle"])
    record = {
        "entity_type": item["entity_type"],
        "entity_id": item["entity_id"],
        "entity_version": int(item["entity_version"]),
        "lifecycle": "deleted" if shell_lifecycle == "deleted" else None,
        "projection_hash": item.get("projection_hash"),
        "projection": item.get("projection"),
        "tombstone": item.get("tombstone"),
        "detail_ref": item.get("detail_ref"),
        "detail_bytes": int(item.get("detail_bytes") or 0),
        "detail": None,
        "detail_raw": None,
        "detail_hash": None,
        "detail_pages": 0,
        "shell_lifecycle": shell_lifecycle,
    }
    if record["tombstone"] is not None:
        tomb = record["tombstone"]
        if (
            tomb.get("entity_type") != record["entity_type"]
            or tomb.get("entity_id") != record["entity_id"]
            or int(tomb.get("entity_version", 0)) != record["entity_version"]
            or int(tomb.get("committed_seq", 0)) > high_water
        ):
            raise Mismatch("墓碑身份/水位不符")
        if record["projection"] is not None or record["detail_ref"]:
            raise Mismatch("墓碑携带正文/详情引用")
        return _compact_record(record)
    if record["projection"] is not None:
        if _sha(record["projection"]) != record["projection_hash"]:
            raise Mismatch("内联投影 hash 与内容不符")
        if record["projection"].get("entity_type") != record["entity_type"]:
            raise Mismatch("内联投影内外层实体类型不一致")
    if record["detail_ref"]:
        if record["detail_ref"] != details.make_detail_ref(
            record["entity_type"], record["entity_id"], record["entity_version"]
        ):
            raise Mismatch("详情引用没有绑定固定 (type,id,version)")
        previous_phase = stats.get("active_phase")
        stats["active_phase"] = "detail"
        detail, raw, pages = _read_detail(database, record["detail_ref"])
        stats["active_phase"] = previous_phase
        stats["chunk_requests"] = stats.get("chunk_requests", 0) + len(pages)
        stats["pages_by_ref"] = stats.get("pages_by_ref", {})
        stats["pages_by_ref"][record["detail_ref"]] = len(pages)
        if int(item.get("detail_bytes") or 0) != len(raw):
            raise Mismatch("快照 detail_bytes 与实际详情字节不一致")
        if detail.get("entity_type") not in (None, record["entity_type"]):
            raise Mismatch("详情内外层实体类型不一致")
        record["detail"] = detail
        record["detail_raw"] = raw
        record["detail_hash"] = hashlib.sha256(raw).hexdigest()
        record["detail_pages"] = len(pages)
    elif record["projection"] is None:
        raise Mismatch(
            "活动实体既无投影也无详情："
            f"{record['entity_type']}/{record['entity_id']}"
        )
    # 快照外壳 active 只表示「这是一条活跃记录」，不是业务生命周期：真实状态
    # 必须从 wire 业务字段（投影）或省略投影时的固定详情独立推出。不读
    # registry、不补假状态；推不出就明确失败。
    record["lifecycle"] = _derive_snapshot_lifecycle(
        entity_type=record["entity_type"],
        projection=record["projection"],
        detail=record["detail"],
        shell=shell_lifecycle,
    )
    if record["projection"] is None:
        rebuilt = _logical_projection(
            record["entity_type"],
            record["detail"],
            lifecycle=record["lifecycle"],
            entity_version=record["entity_version"],
            entity_id=record["entity_id"],
        )
        if rebuilt is None:
            raise Mismatch(
                "省略投影的实体类型无法独立重建完整逻辑投影："
                f"{record['entity_type']}/{record['entity_id']}"
            )
        if _sha(rebuilt) != record["projection_hash"]:
            raise Mismatch("省略投影的逻辑 hash 与固定详情不符")
    return _compact_record(record)


def _derive_snapshot_lifecycle(*, entity_type: str, projection, detail,
                               shell: str) -> str:
    """快照项的业务生命周期：从 wire 字段推出，外壳 active 不作业务状态。

    与增量记录用同一套 ``_derive_lifecycle`` 推导，不读 registry 补答案。
    未知外壳值（例如 ``invalidated``）与真实入口同样拒绝，不当作 upsert 派生。
    """
    if _require_known_shell(shell) == "deleted":
        return "deleted"
    derived = _derive_lifecycle(
        operation="upsert",
        entity_type=entity_type,
        projection=projection,
        detail=detail,
    )
    if derived is None:
        raise Mismatch(
            f"快照项无法从 wire 字段判定业务生命周期：{entity_type}"
        )
    return derived


def _derive_lifecycle(*, operation: str, entity_type: str, projection,
                      detail) -> str | None:
    """变更记录的 ``lifecycle`` 字段是**操作**（upsert/delete/invalidate）。

    实体生命周期必须从 wire 字段独立推出：``invalidate`` 只由 invalidated 登记
    产生，``delete`` 是墓碑；``upsert`` 的实体状态在投影（或省略投影时的固定
    详情）里。不能回读 registry 猜。
    """
    if operation == "delete":
        return "deleted"
    if operation == "invalidate":
        return "invalidated"
    if operation != "upsert":
        raise Mismatch(f"未知变化操作：{operation!r}")
    if isinstance(projection, dict):
        if entity_type == "diary":
            return "withdrawn" if projection.get("withdrawn") else "active"
        if entity_type == "personal_item":
            state = projection.get("source_state")
            if state == "stale":
                return "invalidated"
            if state in ("superseded", "revoked"):
                return state
            if state == "current":
                return "active"
        if entity_type == "question":
            state = projection.get("state")
            if state in ("open", "answered", "skipped"):
                return state
        if entity_type == "candidate":
            state = projection.get("state")
            if state in (
                "proposed", "needs_clarification", "ready_for_review",
                "accepted", "rejected",
            ):
                return state
            if state == "invalidated":
                return "invalidated"
            if state == "active":
                # 伪 active 不是合法 candidate 生命周期：宁可失败也不猜。
                raise Mismatch("candidate 变化携带非契约状态 active")
        if entity_type == "judgment_case":
            state = projection.get("source_state")
            if state == "current":
                return "current"
            if state == "invalidated":
                return "invalidated"
        if entity_type == "judgment_answer":
            state = projection.get("state")
            if state == "active":
                return "active"
            if state == "invalidated":
                return "invalidated"
        if entity_type == "export_file":
            state = projection.get("status")
            if state == "ready":
                return "ready"
            if state == "invalidated":
                return "invalidated"
            if state == "expired":
                return "expired"
    if entity_type == "draft":
        return "active"
    if entity_type == "revision":
        return "active"
    if entity_type == "diary":
        if isinstance(detail, dict):
            return "withdrawn" if detail.get("withdrawn") else "active"
        # 省略投影的日记详情还没读到：先留空，补读详情后再判定。
        return None
    raise Mismatch(
        f"无法从 wire 字段判定 {entity_type} 的实体生命周期（projection={projection!r}）"
    )


def _apply_change(database: Database, record_map: dict, change: dict, *,
                  high_water: int, stats: dict | None = None) -> None:
    key = (change["entity_type"], change["entity_id"])
    operation = change["lifecycle"]
    if operation == "delete":
        tomb = change.get("tombstone") or {}
        if int(change["seq"]) != int(tomb.get("committed_seq", -1)):
            raise Mismatch("delete 变化的外层 seq 必须等于墓碑 committed_seq")
        if int(tomb.get("committed_seq", 0)) > high_water:
            raise Mismatch("增量墓碑越过固定 H2")
        if change.get("projection") is not None or change.get("detail_ref"):
            raise Mismatch("delete 变化携带正文/详情引用")
        record_map[key] = _compact_record({
            "entity_type": change["entity_type"],
            "entity_id": change["entity_id"],
            "entity_version": int(change["entity_version"]),
            "lifecycle": "deleted",
            "projection_hash": None,
            "projection": None,
            "tombstone": tomb,
            "detail_ref": None,
            "detail_bytes": 0,
            "detail": None,
            "detail_raw": None,
            "detail_hash": None,
            "detail_pages": 0,
        })
        return
    if not change.get("projection_hash") or len(change["projection_hash"]) != 64:
        raise Mismatch("upsert/invalidate 变化缺少完整投影 hash")
    ref = change.get("detail_ref")
    if ref is not None and ref != details.make_detail_ref(
        change["entity_type"], change["entity_id"], int(change["entity_version"])
    ):
        raise Mismatch("变化记录详情引用没有绑定固定 (type,id,version)")
    if (
        operation == "invalidate"
        and change["entity_type"] in _PRIVATE_INVALIDATED_TYPES
        and ref is not None
    ):
        raise Mismatch("失效私密实体的变化记录不得继续携带旧详情引用")
    record = {
        "entity_type": change["entity_type"],
        "entity_id": change["entity_id"],
        "entity_version": int(change["entity_version"]),
        "lifecycle": _derive_lifecycle(
            operation=operation,
            entity_type=change["entity_type"],
            projection=change.get("projection"),
            detail=None,
        ),
        "projection_hash": change["projection_hash"],
        "projection": change.get("projection"),
        "tombstone": None,
        "detail_ref": ref,
        "detail_bytes": 0,
        "detail": None,
        "detail_raw": None,
        "detail_hash": None,
        "detail_pages": 0,
    }
    if record["projection"] is not None and _sha(record["projection"]) != record["projection_hash"]:
        raise Mismatch("增量内联投影 hash 与内容不符")
    if record["projection"] is None and ref is None:
        raise Mismatch("省略投影的变化记录缺少 detail_ref，无法重建逻辑投影")
    record_map[key] = record if ref else _compact_record(record)


def _consume_change_page(database: Database, mirror: dict, page: dict, *,
                         high_water: int, changed_keys: list, stats: dict) -> int:
    """按真实协议页消费整组；页内任何半组/断裂都必须被同一路径拒绝。"""
    if int(page["high_water"]) > high_water:
        raise Mismatch("增量窗口越过固定 H2")
    changes = page["changes"]
    groups = 0
    index = 0
    while index < len(changes):
        group_id = changes[index]["group_id"]
        group_rows = []
        while index < len(changes) and changes[index]["group_id"] == group_id:
            group_rows.append(changes[index])
            index += 1
        if len(group_rows) != int(group_rows[0]["group_size"]):
            raise Mismatch("变化页含半个事务组")
        seqs = [int(item["seq"]) for item in group_rows]
        if seqs != list(range(seqs[0], seqs[0] + len(seqs))):
            raise Mismatch("事务组内 seq 不连续")
        for change in group_rows:
            _apply_change(database, mirror, change, high_water=high_water, stats=stats)
            changed_keys.append((change["entity_type"], change["entity_id"]))
        groups += 1
    return groups


def _apply_changes_window(database: Database, mirror: dict, cursor: str, *,
                          high_water: int, stats: dict,
                          max_pages: int = 1_000_000) -> tuple[int, list]:
    pages = 0
    groups = 0
    changed_keys: list = []
    while True:
        page = service.read_changes(database, cursor=cursor)
        pages += 1
        stats["change_pages"] = stats.get("change_pages", 0) + 1
        if pages > max_pages:
            raise Mismatch("增量分页超过安全页数上限（疑似游标不前进）")
        groups += _consume_change_page(
            database, mirror, page, high_water=high_water,
            changed_keys=changed_keys, stats=stats,
        )
        if not page["has_more"]:
            return groups, changed_keys
        cursor = page["next_cursor"]


def _fill_details(database: Database, mirror: dict, stats: dict) -> None:
    """补齐增量记录里固定版本的详情（逐块真实读，计数来自真实调用）。"""
    for key, record in mirror.items():
        if record.get("detail_hash") is None and record.get("detail_ref"):
            detail, raw, pages_meta = _read_detail(database, record["detail_ref"])
            stats["chunk_requests"] = stats.get("chunk_requests", 0) + len(pages_meta)
            stats.setdefault("pages_by_ref", {})[record["detail_ref"]] = len(pages_meta)
            if detail.get("entity_type") not in (None, record["entity_type"]):
                raise Mismatch("增量详情内外层实体类型不一致")
            loaded = {
                **record,
                "detail": detail,
                "detail_hash": hashlib.sha256(raw).hexdigest(),
                "detail_bytes": len(raw),
                "detail_pages": len(pages_meta),
            }
            if loaded.get("lifecycle") is None:
                loaded["lifecycle"] = _derive_lifecycle(
                    operation="upsert",
                    entity_type=record["entity_type"],
                    projection=record.get("projection"),
                    detail=detail,
                )
            if loaded.get("projection") is None:
                rebuilt = _logical_projection(
                    loaded["entity_type"], detail,
                    lifecycle=loaded["lifecycle"],
                    entity_version=loaded["entity_version"],
                    entity_id=loaded["entity_id"],
                )
                if rebuilt is None or _sha(rebuilt) != loaded["projection_hash"]:
                    raise Mismatch("增量省略投影的逻辑 hash 与固定详情不符")
            mirror[key] = _compact_record(loaded)


def _build_mirror(database: Database, *, samples, phase: str, stats: dict,
                  on_before_complete=None, on_before_create=None,
                  on_wait_writer=None) -> dict:
    stats["active_phase"] = "create"
    repo = SyncRepository(database)
    subject = repo.subject()
    if on_before_create is not None:
        # 写者的 go/首提交握手必须在 create 开始前完成，否则创建物化阶段没有
        # 周期写者，无法证明并发写与快照创建重叠。
        on_before_create()
    stats["create_started_at_wall"] = time.time()
    created_started = time.monotonic()
    stats["create_started_monotonic"] = created_started
    created = snapshots.create_snapshot(
        database, epoch=subject["epoch"], reason="initial"
    )
    stats["create_ended_monotonic"] = time.monotonic()
    stats["create_seconds"] = round(stats["create_ended_monotonic"] - created_started, 3)
    stats["created_at_wall"] = time.time()
    high_water = int(created["high_water"])
    mirror: dict = {}
    cursor = None
    pages = 0
    page_started = time.monotonic()
    while True:
        stats["active_phase"] = "pagination"
        page = snapshots.read_page(database, snapshot_id=created["snapshot_id"],
                                   cursor=cursor)
        pages += 1
        stats["snapshot_pages"] = pages
        if int(page["high_water"]) != high_water:
            raise Mismatch("快照分页混入了 H 之后的状态")
        if page["page_bytes"] != len(_canonical_bytes(page["items"])):
            raise Mismatch("快照页字节数与实际 canonical JSON 不符")
        for item in page["items"]:
            key = (item["entity_type"], item["entity_id"])
            if key in mirror:
                raise Mismatch("快照页出现重复实体")
            mirror[key] = _record_from_item(database, item, high_water, stats)
        if page["complete"]:
            if page["next_cursor"]:
                raise Mismatch("终页不应再给快照游标")
            break
        cursor = page["next_cursor"]
    stats["page_seconds"] = round(time.monotonic() - page_started, 3)
    stats["page_ended_at_wall"] = time.time()
    stats["page_ended_monotonic"] = time.monotonic()
    stats["snapshot_pages"] = pages
    if on_wait_writer is not None:
        # 冻结预算要求至少 300 次真实写并覆盖创建/分页窗口：分页先结束时
        # 等待写者写完剩余次数是 complete 之前的等待，计入整轮与快照区间，
        # 不是事后补写（后者的 ops 会落在 complete/H2 之后）。
        wait_started = time.monotonic()
        stats["active_phase"] = "writer_wait"
        on_wait_writer()
        stats["writer_wait_seconds"] = round(time.monotonic() - wait_started, 3)
    if on_before_complete is not None:
        # 写者必须在 complete 固定 H2 之前停在明确提交边界；等待时间计入整轮。
        stop_started = time.monotonic()
        stats["active_phase"] = "stop_wait"
        on_before_complete()
        stats["stop_wait_seconds"] = round(time.monotonic() - stop_started, 3)
    stats["stopped_at_wall"] = time.time()
    completed_started = time.monotonic()
    stats["active_phase"] = "complete"
    completed = snapshots.complete_snapshot(database, snapshot_id=created["snapshot_id"])
    stats["complete_seconds"] = round(time.monotonic() - completed_started, 3)
    high_water_catch_up = int(completed["catch_up_high_water"])
    change_started = time.monotonic()
    stats["active_phase"] = "catch_up"
    groups, changed_keys = _apply_changes_window(
        database,
        mirror,
        completed["catch_up_cursor"],
        high_water=high_water_catch_up,
        stats=stats,
    )
    stats["change_seconds"] = round(time.monotonic() - change_started, 3)
    detail_started = time.monotonic()
    stats["active_phase"] = "detail"
    _fill_details(database, mirror, stats)
    stats["detail_seconds"] = round(time.monotonic() - detail_started, 3)
    stats["change_groups"] = groups
    stats["high_water"] = high_water
    stats["catch_up_high_water"] = high_water_catch_up
    stats["entities"] = len(mirror)
    stats["phase"] = phase
    summary = {
        "phase": phase,
        "snapshot_id": created["snapshot_id"],
        "high_water": high_water,
        "catch_up_high_water": high_water_catch_up,
        "snapshot_pages": pages,
        "change_groups": groups,
        "change_pages": stats.get("change_pages", 0),
        "chunk_requests": stats.get("chunk_requests", 0),
        "detail_refs": len(stats.get("pages_by_ref") or {}),
        "detail_pages_total": sum((stats.get("pages_by_ref") or {}).values()),
        "entities": len(mirror),
        "seconds": {
            key: stats.get(key)
            for key in (
                "create_seconds",
                "page_seconds",
                "writer_wait_seconds",
                "stop_wait_seconds",
                "complete_seconds",
                "change_seconds",
                "detail_seconds",
            )
        },
        "published_seq": subject.get("published_seq"),
    }
    if samples is not None:
        _append_jsonl(samples, {"kind": "snapshot", **summary, "at": _now_iso()})
    return {
        "mirror": mirror,
        "summary": summary,
        "snapshot_id": created["snapshot_id"],
        "high_water": high_water_catch_up,
        "changed_keys": changed_keys,
    }


# —— 完整独立参考：业务行 + 不可变版本 + 登记元数据 ————————————


_PRIVATE_INVALIDATED_TYPES = frozenset(
    {"judgment_answer", "judgment_case", "candidate", "export_file"}
)
_NO_DETAIL_LIFECYCLES = {
    "judgment_answer": {"invalidated"},
    "judgment_case": {"invalidated"},
    "candidate": {"invalidated"},
    "revision": {"invalidated"},
    "export_file": {"invalidated"},
}
_BUSINESS_ID_QUERIES = {
    "diary": "SELECT id FROM diaries",
    "draft": "SELECT diary_id AS id FROM diary_drafts",
    "revision": "SELECT id FROM diary_revisions",
    "judgment_case": "SELECT DISTINCT case_id AS id FROM judgment_case_versions",
    "judgment_answer": "SELECT id FROM judgment_answers",
    "personal_item": "SELECT id FROM dataset_items",
    "question": "SELECT id FROM questions_v2",
    "candidate": "SELECT id FROM candidates",
    # 预览行（status='previewed'）由真实预览入口创建，产品从不为它写同步登记：
    # 它不是已发布导出实体，不能当成「业务行存在但登记缺失」。如果它真的被
    # 登记成导出实体，那才是漂移，单独在 _reference_image 里报未证。
    "export_file": "SELECT id FROM dataset_exports WHERE status <> 'previewed'",
}
_PREVIEWED_EXPORT_SQL = "SELECT id FROM dataset_exports WHERE status='previewed'"


def _json_obj(value) -> dict:
    if isinstance(value, dict):
        return value
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _json_list(value) -> list:
    if isinstance(value, list):
        return value
    if not value:
        return []
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


def _evidence_shape(value) -> list[dict]:
    """与冻结详情口径一致的证据形状（只保留 block/quote/span，不补造来源）。"""
    items = []
    for entry in value or []:
        if not isinstance(entry, dict):
            continue
        span = entry.get("span")
        if not (
            isinstance(span, list)
            and len(span) == 2
            and all(type(part) is int and part >= 0 for part in span)
        ):
            span = None
        block = entry.get("block")
        quote = entry.get("quote")
        items.append(
            {
                "block": block if isinstance(block, str) else None,
                "quote": quote if isinstance(quote, str) else None,
                "span": span,
            }
        )
    return items


def _date_generation_value(conn, owner_id: str, diary_date) -> int:
    if not diary_date:
        return 1
    row = conn.execute(
        "SELECT generation FROM sync_date_generations WHERE owner_id=? AND diary_date=?",
        (owner_id, diary_date),
    ).fetchone()
    return int(row["generation"]) if row else 1


def _question_task(question_type: str, metadata: dict):
    if question_type != "decision_review":
        return None
    phase = metadata.get("phase")
    if phase == "observed_action":
        return "predict_observed_action"
    if phase == "endorsed_preference":
        return "predict_endorsed_action"
    return None


def _business_row(conn, entity_type: str, entity_id: str):
    if entity_type == "diary":
        return conn.execute(
            "SELECT id, diary_date, content, latest_revision_id, withdrawn"
            " FROM diaries WHERE id=?",
            (entity_id,),
        ).fetchone()
    if entity_type == "draft":
        return conn.execute(
            "SELECT diary_id, body, draft_version, device_id FROM diary_drafts WHERE diary_id=?",
            (entity_id,),
        ).fetchone()
    if entity_type == "revision":
        return conn.execute(
            "SELECT id, diary_id, revision_no, raw_text, body_hash, template_version,"
            " template_date, submitted_at FROM diary_revisions WHERE id=?",
            (entity_id,),
        ).fetchone()
    if entity_type == "judgment_case":
        return conn.execute(
            "SELECT case_id, case_version, payload_json FROM judgment_case_versions"
            " WHERE case_id=? ORDER BY case_version DESC LIMIT 1",
            (entity_id,),
        ).fetchone()
    if entity_type == "judgment_answer":
        return conn.execute(
            "SELECT id, case_id, expected_case_version, payload_json, created_at"
            " FROM judgment_answers WHERE id=?",
            (entity_id,),
        ).fetchone()
    if entity_type == "personal_item":
        return conn.execute("SELECT * FROM dataset_items WHERE id=?", (entity_id,)).fetchone()
    if entity_type == "question":
        return conn.execute("SELECT * FROM questions_v2 WHERE id=?", (entity_id,)).fetchone()
    if entity_type == "candidate":
        return conn.execute("SELECT * FROM candidates WHERE id=?", (entity_id,)).fetchone()
    if entity_type == "export_file":
        return conn.execute("SELECT * FROM dataset_exports WHERE id=?", (entity_id,)).fetchone()
    return None


def _draft_accepted_spans(hints: dict, entity_id: str, entity_version: int,
                         unproven: list, limitations: list | None) -> list:
    """草稿 accepted_spans：只用真实写输入来源，缺来源时按冻结口径记限制。"""
    hint = hints.get(("draft", entity_id, int(entity_version)))
    if hint is not None:
        spans = hint.get("accepted_spans")
        if isinstance(spans, list):
            return list(spans)
        unproven.append(
            f"draft.{entity_id}@{entity_version}: 登记 hint 没有可证的 accepted_spans 输入"
        )
        return []
    # 契约 §13.1：无来源的旧草稿 accepted_spans 为 []，不得从 latest revision
    # 反推。这是冻结默认值，不是已证事实，所以在报告里显式记限制。
    if limitations is not None:
        limitations.append(
            f"draft.{entity_id}@{entity_version}: accepted_spans 无独立写输入，按冻结默认 []"
        )
    return []


def _personal_eligibility(hints: dict, lineage: dict, source: dict, status: str,
                          entity_id: str, entity_version: int, unproven: list) -> bool:
    """正式条目 export_eligible：优先真实写输入/登记 hint，缺来源就机器标未证。"""
    hint = hints.get(("personal_item", entity_id, int(entity_version))) or {}
    if "export_eligible" in hint:
        return bool(hint["export_eligible"])
    if "export_eligible" in lineage:
        # ``upsert_dataset_item`` 把批准确认时的输入写进 lineage：可独立复算。
        return bool(lineage["export_eligible"])
    derived = bool(source) and status == "approved"
    # 没有任何真实输入时只能靠 status/source 推导，该推导不是独立来源：
    # 这条分支必须真实可达且不合格，不能只写在文档里。
    unproven.append(
        f"personal_item.{entity_id}@{entity_version}: export_eligible 缺独立输入"
        f"（仅能从 status/source 推导）"
    )
    return derived


def _personal_statement_type(hints: dict, lineage: dict, entity_id: str,
                            entity_version: int, unproven: list):
    hint = hints.get(("personal_item", entity_id, int(entity_version))) or {}
    if "statement_type" in hint:
        return hint["statement_type"]
    if lineage.get("statement_type") is not None:
        return lineage.get("statement_type")
    unproven.append(
        f"personal_item.{entity_id}@{entity_version}: statement_type 缺独立输入"
    )
    return None


def _export_files(conn, row, manifest: dict, unproven: list) -> tuple[dict, dict]:
    """从**实际 files_json 的 UTF-8 字节**独立算每文件 hash/size，并与 manifest 对账。

    manifest 自报 hash 不作为预期值：等长内容变动、少文件、多文件都必须被独立
    发现，而不能因两边都读同一个陈旧 manifest 就相等。
    """
    export_id = row["id"]
    raw_files = _json_obj(row["files_json"])
    computed: dict = {}
    for name, content in raw_files.items():
        if not isinstance(name, str) or not isinstance(content, str):
            unproven.append(f"export_file.{export_id}: files_json 成员不是文本：{name!r}")
            continue
        text = content.encode("utf-8")
        computed[name] = {
            "name": name,
            "byte_size": len(text),
            "content_hash": hashlib.sha256(text).hexdigest(),
        }
    declared = manifest.get("file_hashes")
    declared = declared if isinstance(declared, dict) else {}
    if set(declared) != set(computed):
        unproven.append(
            f"export_file.{export_id}: manifest 文件集合与实际 files_json 不一致"
        )
    for name, value in computed.items():
        reported = declared.get(name)
        if reported is None:
            unproven.append(f"export_file.{export_id}: manifest 缺少文件 {name} 的 hash")
        elif reported != value["content_hash"]:
            unproven.append(
                f"export_file.{export_id}: 文件 {name} 的 manifest 自报 hash 与实际 UTF-8"
                " 字节不一致"
            )
    return computed, declared


def _expected_detail(conn, *, entity_type: str, entity_id: str,
                     entity_version: int, lifecycle: str, generation,
                     hints: dict, limitations: list | None = None) -> tuple[dict | None, list]:
    """从真实业务行/不可变版本独立构造该版本的完整 wire 详情。

    返回 ``(detail, unproven)``；``unproven`` 是非空字符串列表表示「该字段没有
    独立来源、无法证明」，调用方必须把它变成资格不合格，不能静默省略。
    """
    unproven: list[str] = []
    if lifecycle == "deleted":
        return None, unproven
    if lifecycle in _NO_DETAIL_LIFECYCLES.get(entity_type, set()):
        return None, unproven
    row = _business_row(conn, entity_type, entity_id)
    if row is None:
        return None, [f"{entity_type}.{entity_id}: 业务行缺失但有活动登记"]
    if entity_type == "diary":
        detail = {
            "entity_type": "diary",
            "diary_date": row["diary_date"],
            "diary_version": int(entity_version),
            "diary_generation": (
                int(generation)
                if generation is not None
                else _date_generation_value(conn, OWNER, row["diary_date"])
            ),
            "withdrawn": bool(row["withdrawn"]),
            "body": row["content"] or "",
            "latest_revision_id": row["latest_revision_id"],
        }
        return detail, unproven
    if entity_type == "draft":
        spans = _draft_accepted_spans(
            hints, entity_id, entity_version, unproven, limitations
        )
        return (
            {
                "entity_type": "draft",
                "draft_version": int(row["draft_version"]),
                "body": row["body"] or "",
                "accepted_spans": list(spans),
                "device_id": row["device_id"],
            },
            unproven,
        )
    if entity_type == "revision":
        body = row["raw_text"] or ""
        spans = [
            {
                "range_start": int(item["range_start"]),
                "range_end": int(item["range_end"]),
                "origin": item["origin"],
                "suggestion_id": item["suggestion_id"],
                "text": item["text"],
            }
            for item in conn.execute(
                "SELECT range_start, range_end, origin, suggestion_id, text FROM revision_spans"
                " WHERE revision_id=? ORDER BY range_start",
                (entity_id,),
            ).fetchall()
        ]
        segments = []
        for item in conn.execute(
            "SELECT m.segment_id, m.range_start, m.range_end, s.origin, s.suggestion_id"
            " FROM revision_segments m JOIN source_segments s ON s.id=m.segment_id"
            " WHERE m.revision_id=? ORDER BY m.range_start",
            (entity_id,),
        ).fetchall():
            start, end = int(item["range_start"]), int(item["range_end"])
            segments.append(
                {
                    "segment_id": item["segment_id"],
                    "range_start": start,
                    "range_end": end,
                    "content_hash": _sha_text(body[start:end]),
                    "origin": item["origin"],
                    "suggestion_id": item["suggestion_id"],
                }
            )
        return (
            {
                "entity_type": "revision",
                "revision_id": row["id"],
                "diary_id": row["diary_id"],
                "revision_no": int(row["revision_no"]),
                "body": body,
                "body_hash": row["body_hash"],
                "template_version": row["template_version"],
                "template_date": row["template_date"],
                "submitted_at": row["submitted_at"],
                "revision_spans": spans,
                "segments": segments,
            },
            unproven,
        )
    if entity_type == "judgment_case":
        payload = _json_obj(row["payload_json"])
        if not payload:
            return None, [f"judgment_case.{entity_id}: payload_json 不可解析"]
        return payload, unproven
    if entity_type == "judgment_answer":
        payload = _json_obj(row["payload_json"])
        answer = payload.get("answer")
        if not isinstance(answer, dict):
            return None, [f"judgment_answer.{entity_id}: payload.answer 缺失"]
        return (
            {
                "entity_type": "judgment_answer",
                "answer_id": row["id"],
                "answer_version": 1,
                "created_at": row["created_at"],
                "case_id": row["case_id"],
                "answer": answer,
            },
            unproven,
        )
    if entity_type == "personal_item":
        lineage = _json_obj(row["lineage_json"])
        source = _json_obj(row["source_json"])
        payload = _json_obj(row["payload_json"])
        evidence = _evidence_shape(lineage.get("evidence") or source.get("evidence"))
        origin = source.get("source") if isinstance(source.get("source"), dict) else source
        clean_source = None
        if origin:
            clean_source = {
                "revision_id": origin.get("revision_id"),
                "diary_id": origin.get("diary_id"),
                "diary_date": origin.get("diary_date"),
                "answer_id": origin.get("answer_id"),
            }
        hint_eligible = hints.get(("personal_item", entity_id, int(entity_version)), {}).get(
            "export_eligible"
        )
        _ = hint_eligible
        export_eligible = _personal_eligibility(
            hints, lineage, source, row["status"], entity_id, entity_version, unproven
        )
        statement_type = _personal_statement_type(
            hints, lineage, entity_id, entity_version, unproven
        )
        return (
            {
                "entity_type": "personal_item",
                "logical_id": row["logical_id"],
                "item_version": int(row["item_version"]),
                "kind": row["kind"],
                "payload": payload,
                "evidence": evidence,
                "lineage": {
                    "supersedes_id": lineage.get("supersedes_id"),
                    "valid_from": lineage.get("valid_from"),
                    "valid_to": lineage.get("valid_to"),
                    "recorded_at": lineage.get("recorded_at") or row["created_at"],
                },
                "content_hash": row["content_hash"],
                "status": row["status"],
                "export_eligible": bool(export_eligible),
                "display_text": row["display_text"],
                "statement_type": statement_type,
                "source": clean_source,
                "occurred_at": lineage.get("occurred_at"),
                "time_precision": lineage.get("time_precision"),
                "uncertainty_reasons": list(lineage.get("uncertainty_reasons") or []),
            },
            unproven,
        )
    if entity_type == "question":
        metadata_all = _json_obj(row["metadata_json"])
        metadata = {
            key: metadata_all.get(key)
            for key in ("phase", "topic", "group_size")
            if key in metadata_all
        }
        answers = [
            {
                "answer_id": item["id"],
                "answer_version": int(item["answer_version"]),
                "raw_response": item["raw_response"],
                "created_at": item["created_at"],
            }
            for item in conn.execute(
                "SELECT id, answer_version, raw_response, created_at FROM answers_v2"
                " WHERE question_id=? ORDER BY created_at, id",
                (entity_id,),
            ).fetchall()
        ]
        return (
            {
                "entity_type": "question",
                "question_version": int(row["question_version"]),
                "type": row["type"],
                "task": _question_task(row["type"], metadata),
                "status": row["status"],
                "prompt": row["prompt"],
                "options": [item for item in _json_list(row["options_json"]) if isinstance(item, str)],
                "source_refs": [item for item in _json_list(row["source_refs"]) if isinstance(item, str)],
                "candidate_refs": [item for item in _json_list(row["candidate_refs"]) if isinstance(item, str)],
                "metadata": metadata,
                "answers": answers,
            },
            unproven,
        )
    if entity_type == "candidate":
        quality = _json_obj(row["quality_json"])
        metadata = _json_obj(row["metadata_json"])
        revision = conn.execute(
            "SELECT r.diary_id, d.diary_date FROM diary_revisions r"
            " LEFT JOIN diaries d ON d.id=r.diary_id WHERE r.id=?",
            (row["revision_id"],),
        ).fetchone()
        return (
            {
                "entity_type": "candidate",
                "candidate_version": int(entity_version),
                "revision_id": row["revision_id"],
                "kind": row["kind"],
                "statement_type": row["statement_type"],
                "payload": _json_obj(row["payload_json"]),
                "evidence": _evidence_shape(_json_list(row["evidence_json"])),
                "display_text": row["display_text"],
                "source": {
                    "revision_id": row["revision_id"],
                    "diary_id": revision["diary_id"] if revision else None,
                    "diary_date": revision["diary_date"] if revision else None,
                },
                "quality": {
                    "statement_type": quality.get("statement_type") or row["statement_type"],
                    "uncertainty_reasons": list(quality.get("uncertainty_reasons") or []),
                    "memory_eligible": bool(quality.get("memory_eligible", False)),
                    "export_eligible": bool(quality.get("export_eligible", False)),
                },
                "metadata": {
                    "time_precision": metadata.get("time_precision"),
                    "occurred_at": metadata.get("occurred_at"),
                    "uncertainty_reasons": list(metadata.get("uncertainty_reasons") or []),
                },
            },
            unproven,
        )
    if entity_type == "export_file":
        manifest = _json_obj(row["manifest_json"])
        recipe = row["recipe"] or ""
        kind = "judgment_package" if recipe.startswith("judgment-export/") else "personal_data"
        manifest = {key: value for key, value in manifest.items() if key != "preview_samples"}
        computed, declared = _export_files(conn, row, manifest, unproven)
        if not computed or not (manifest.get("recipe_version") or recipe):
            return None, unproven
        return (
            {
                "entity_type": "export_file",
                "export_id": row["id"],
                "kind": kind,
                "status": "ready" if row["status"] == "succeeded" else "invalidated",
                "format": row["format"],
                "recipe_version": manifest.get("recipe_version") or recipe,
                "download_ref": (
                    f"/api/dataset-exports/{row['id']}/download"
                    if kind == "judgment_package"
                    else f"/api/datasets/exports/{row['id']}"
                ),
                "manifest": manifest,
                # 与真实 files_json 的成员顺序一致（规范 hash 对列表顺序敏感）。
                "files": [computed[name] for name in computed],
                "package_content_hash": None,
                "package_size": None,
            },
            unproven,
        )
    return None, [f"{entity_type}: 未知实体类型"]


def _candidate_item_binding(conn, hints: dict, entity_id: str, entity_version: int,
                           unproven: list) -> str | None:
    """accepted candidate 的 ``item_ref``：真实接受时的目标版本绑定。

    不能拿 personal_item 当前 outerV 代替：条目在候选接受后被更新时，冻结
    candidate 仍指向接受时的版本，用 latest 会误拒正确读模型（也会与跟随
    latest 的错误实现互相吻合）。**只**接受真实接受/写者输入记录的绑定；
    ``dataset_items.item_version`` 是业务版本，同一业务版本可以被 upsert 多次
    并各自登记不同的 outerV（``server/db.py`` ``upsert_dataset_item`` 的
    ``ON CONFLICT(logical_id,item_version)`` + ``server/sync/journal.py``），
    因此即使业务表只有 ``item_version=1`` 也不能证明接受时 outerV=1。没有
    独立绑定时明确未证（资格不合格），不猜、不跟随 latest。
    """
    hint = (hints.get(("candidate", entity_id, int(entity_version))) or {}).get(
        "promoted_item_ref"
    )
    if isinstance(hint, dict):
        target = hint.get("entity_id")
        version = hint.get("entity_version")
        if (
            hint.get("entity_type", "personal_item") == "personal_item"
            and isinstance(target, str)
            and type(version) is int
            and version >= 1
        ):
            return details.make_detail_ref("personal_item", target, version)
        unproven.append(
            f"candidate.{entity_id}@{entity_version}: 接受的 item_ref hint 不合法"
        )
    # 只为诊断信息读业务版本：它不能证明 outerV（同业务版本可被多次 upsert）。
    versions = sorted(
        {
            int(row["item_version"])
            for row in conn.execute(
                "SELECT item_version FROM dataset_items WHERE id=?", (entity_id,)
            ).fetchall()
        }
    )
    unproven.append(
        f"candidate.{entity_id}@{entity_version}: accepted 的 item_ref 缺独立绑定"
        f"（业务条目现有版本 {versions}；业务版本不能推定 outerV）"
    )
    return None


def _expected_projection(conn, *, entity_type: str, entity_id: str,
                         entity_version: int, lifecycle: str, generation,
                         detail: dict | None, hints: dict,
                         unproven: list | None = None,
                         limitations: list | None = None) -> dict | None:
    """按 §13.1 独立构造完整逻辑 wire 投影（不读 sync_projection）。"""
    if lifecycle == "deleted":
        return None
    ref = details.make_detail_ref(entity_type, entity_id, int(entity_version))
    if entity_type == "diary":
        row = _business_row(conn, "diary", entity_id)
        if row is None:
            return None
        return {
            "entity_type": "diary",
            "diary_date": row["diary_date"],
            "diary_version": int(entity_version),
            "diary_generation": (
                int(generation)
                if generation is not None
                else _date_generation_value(conn, OWNER, row["diary_date"])
            ),
            "withdrawn": bool(row["withdrawn"]),
        }
    if entity_type == "draft":
        row = _business_row(conn, "draft", entity_id)
        if row is None:
            return None
        spans = _draft_accepted_spans(
            hints, entity_id, entity_version, unproven if unproven is not None else [],
            limitations,
        )
        return {
            "entity_type": "draft",
            "body": row["body"] or "",
            "draft_version": int(row["draft_version"]),
            "accepted_spans": list(spans),
        }
    if entity_type == "revision":
        row = _business_row(conn, "revision", entity_id)
        if row is None:
            return None
        return {
            "entity_type": "revision",
            "revision_no": int(row["revision_no"]),
            "body_hash": row["body_hash"],
            "template_version": row["template_version"],
            "body_ref": ref,
        }
    if entity_type == "judgment_case":
        # 失效登记不发布详情，但状态投影仍必须存在，版本来自真实不可变行。
        row = _business_row(conn, "judgment_case", entity_id)
        case_version = int(row["case_version"]) if row is not None else (
            int(detail.get("case_version") or 0) if isinstance(detail, dict) else 0
        )
        if not case_version:
            return None
        return {
            "entity_type": "judgment_case",
            "case_version": case_version,
            "source_state": "current" if lifecycle == "current" else "invalidated",
            "record_ref": ref,
        }
    if entity_type == "judgment_answer":
        row = _business_row(conn, "judgment_answer", entity_id)
        if row is None:
            return None
        answer = _json_obj(row["payload_json"]).get("answer")
        if not isinstance(answer, dict):
            return None
        active = lifecycle not in ("invalidated", "deleted")
        return {
            "entity_type": "judgment_answer",
            "answer_version": 1,
            "case_id": row["case_id"],
            "expected_case_version": int(row["expected_case_version"]),
            "question_id": answer.get("question_id"),
            "question_version": answer.get("question_version"),
            "options_version": answer.get("options_version"),
            "state": "active" if active else "invalidated",
            "answer_ref": ref if active else None,
        }
    if entity_type == "personal_item":
        row = _business_row(conn, "personal_item", entity_id)
        if row is None:
            return None
        lineage = _json_obj(row["lineage_json"])
        source = _json_obj(row["source_json"])
        eligible = _personal_eligibility(
            hints, lineage, source, row["status"], entity_id, entity_version,
            unproven if unproven is not None else [],
        )
        if lifecycle == "invalidated":
            source_state = "stale"
        elif lifecycle in ("superseded", "revoked"):
            source_state = lifecycle
        else:
            source_state = "current"
        return {
            "entity_type": "personal_item",
            "item_version": int(row["item_version"]),
            "source_state": source_state,
            "payload_ref": ref,
            "export_eligible": bool(eligible),
        }
    if entity_type == "question":
        row = _business_row(conn, "question", entity_id)
        if row is None:
            return None
        state = lifecycle if lifecycle in ("open", "answered", "skipped") else "skipped"
        return {
            "entity_type": "question",
            "question_version": int(row["question_version"]),
            "state": state,
            "prompt_ref": ref,
        }
    if entity_type == "candidate":
        item_ref = None
        if lifecycle == "accepted":
            item_ref = _candidate_item_binding(
                conn, hints, entity_id, entity_version,
                unproven if unproven is not None else [],
            )
        return {
            "entity_type": "candidate",
            "candidate_version": int(entity_version),
            "state": lifecycle,
            "item_ref": item_ref,
        }
    if entity_type == "export_file":
        row = _business_row(conn, "export_file", entity_id)
        if row is None:
            return None
        manifest = _json_obj(row["manifest_json"])
        manifest = {key: value for key, value in manifest.items() if key != "preview_samples"}
        computed, _declared = _export_files(
            conn, row, manifest, unproven if unproven is not None else []
        )
        content_hash = None
        byte_size = None
        if len(computed) == 1:
            only = next(iter(computed.values()))
            content_hash = only["content_hash"]
            byte_size = only["byte_size"]
        recipe = row["recipe"] or ""
        kind = "judgment_package" if recipe.startswith("judgment-export/") else "personal_data"
        return {
            "entity_type": "export_file",
            "export_id": entity_id,
            "kind": kind,
            "status": (
                "ready"
                if lifecycle != "invalidated" and row["status"] == "succeeded"
                else "invalidated"
            ),
            "content_hash": content_hash,
            "byte_size": byte_size,
        }
    return None


def _load_detail_hints(manifest_path: Path | None) -> dict:
    """从种子 manifest 读「无法从业务行反推」的登记 hint（没有就明确未证）。"""
    hints: dict = {}
    if manifest_path is None or not Path(manifest_path).exists():
        return hints
    data = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    for entry in data.get("detail_hints") or []:
        hints[(entry["entity_type"], entry["entity_id"], int(entry["entity_version"]))] = entry
    return hints


def _read_reference(db_path: Path, *, high_water: int, hints: dict) -> dict:
    """参考验收使用独立一致读，不占用被计量的服务连接/RLock。"""
    conn = sqlite3.connect(Path(db_path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        return _reference_image(conn, high_water=high_water, hints=hints)
    finally:
        conn.close()


def _reference_image(conn, *, high_water: int, hints: dict) -> dict:
    """独立一致读里的完整参考影像：真实业务存在性 + 登记元数据。"""
    meta = conn.execute(
        "SELECT published_seq, cursor_floor, owner_id FROM sync_metadata WHERE id=1"
    ).fetchone()
    if meta is None:
        raise Mismatch("参考读缺少 sync_metadata")
    if int(meta["published_seq"]) != high_water:
        raise Mismatch(
            "参考读的 published_seq 与固定 H2 不一致："
            f"{meta['published_seq']} != {high_water}（写者必须停在提交边界）"
        )
    owner_id = meta["owner_id"]
    registry = {
        (row["entity_type"], row["entity_id"]): row
        for row in conn.execute(
            "SELECT entity_type, entity_id, entity_version, lifecycle, diary_generation,"
            " diary_date, tombstone_json FROM sync_entity_registry WHERE owner_id=?",
            (owner_id,),
        )
    }
    records: dict = {}
    unproven: list = []
    limitations: list = []
    # 预期存在性只看真实业务行与永久墓碑；不能拿 sync_projection 是否存在筛集合，
    # 否则「业务实体还在、投影行缺失」会被镜像和参考同时漏掉。
    for entity_type, query in _BUSINESS_ID_QUERIES.items():
        for row in conn.execute(query):
            entity_id = row["id"]
            registry_row = registry.get((entity_type, entity_id))
            if registry_row is None:
                unproven.append(f"{entity_type}.{entity_id}: 业务行存在但登记缺失")
                continue
            if registry_row["tombstone_json"]:
                unproven.append(f"{entity_type}.{entity_id}: 业务行仍存在但登记已是墓碑")
                continue
            records[(entity_type, entity_id)] = _reference_record(
                conn,
                entity_type=entity_type,
                entity_id=entity_id,
                entity_version=int(registry_row["entity_version"]),
                lifecycle=registry_row["lifecycle"],
                generation=registry_row["diary_generation"],
                tombstone=None,
                hints=hints,
                unproven=unproven,
                limitations=limitations,
            )
    # 永久墓碑：业务行已删除但必须留下无正文证明。
    for (entity_type, entity_id), registry_row in sorted(registry.items()):
        if not registry_row["tombstone_json"]:
            continue
        tomb = _json_obj(registry_row["tombstone_json"])
        records[(entity_type, entity_id)] = _compact_record({
            "entity_type": entity_type,
            "entity_id": entity_id,
            "entity_version": int(tomb.get("entity_version", registry_row["entity_version"])),
            "lifecycle": "deleted",
            "generation": int(
                tomb.get("generation") or registry_row["diary_generation"] or 1
            ),
            "projection_hash": None,
            "detail_hash": None,
            "detail_bytes": 0,
            "detail": None,
            "tombstone": {
                "generation": int(tomb.get("generation") or 1),
                "diary_date": tomb.get("diary_date"),
                "entity_version": int(tomb.get("entity_version", registry_row["entity_version"])),
            },
            "unproven": [],
        })
    # 预览行必须保持未发布：被登记成导出实体就是「预览冒充正式导出」。
    for row in conn.execute(_PREVIEWED_EXPORT_SQL).fetchall():
        if ("export_file", row["id"]) in registry:
            unproven.append(
                f"export_file.{row['id']}: 未构建的预览行被登记为已发布导出"
            )
    # 登记仍在、既无墓碑又无业务行：不能靠「业务行缺失」静默丢实体。
    for key, registry_row in sorted(registry.items()):
        if registry_row["tombstone_json"] or key in records:
            continue
        unproven.append(
            f"{key[0]}.{key[1]}: 登记存在但业务行/墓碑都缺失"
        )
    return {
        "records": records,
        "unproven": unproven,
        "limitations": limitations,
    }


def _reference_record(conn, *, entity_type: str, entity_id: str, entity_version: int,
                      lifecycle: str, generation, tombstone, hints: dict,
                      unproven: list, limitations: list | None = None) -> dict:
    detail, gaps = _expected_detail(
        conn,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_version=entity_version,
        lifecycle=lifecycle,
        generation=generation,
        hints=hints,
        limitations=limitations,
    )
    unproven.extend(gaps)
    projection = _expected_projection(
        conn,
        entity_type=entity_type,
        entity_id=entity_id,
        entity_version=entity_version,
        lifecycle=lifecycle,
        generation=generation,
        detail=detail,
        hints=hints,
        unproven=unproven,
        limitations=limitations,
    )
    detail_raw = _canonical_bytes(detail) if detail is not None else None
    return _compact_record({
        "entity_type": entity_type,
        "entity_id": entity_id,
        "entity_version": int(entity_version),
        "lifecycle": lifecycle,
        "generation": int(generation) if generation is not None else None,
        "projection_hash": _sha(projection) if projection is not None else None,
        "detail_hash": hashlib.sha256(detail_raw).hexdigest() if detail_raw is not None else None,
        "detail_bytes": len(detail_raw) if detail_raw is not None else 0,
        "detail": detail,
        "tombstone": tombstone,
        "unproven": list(gaps),
    })


# —— 对账 ——————————————————————————————————————————————————


_NO_DETAIL_EXPECTED_LIFECYCLES = frozenset({"invalidated"})


def _image_record(record: dict) -> dict:
    """统一成对账单位：outerV / lifecycle / generation / 完整投影 hash / 详情 hash。"""
    tombstone = record.get("tombstone")
    generation = record.get("generation")
    if generation is None and isinstance(tombstone, dict):
        generation = tombstone.get("generation")
    if generation is None and record.get("detail"):
        value = record["detail"].get("diary_generation")
        generation = int(value) if value is not None else None
    return {
        "entity_type": record["entity_type"],
        "entity_id": record["entity_id"],
        "entity_version": int(record["entity_version"]),
        "lifecycle": record["lifecycle"],
        "generation": int(generation) if generation is not None else None,
        "projection_hash": record.get("projection_hash"),
        "detail_hash": record.get("detail_hash"),
        "detail_bytes": int(record.get("detail_bytes") or 0),
        "tombstone": (
            {
                "generation": int(tombstone.get("generation") or 1),
                "diary_date": tombstone.get("diary_date"),
                "entity_version": int(tombstone.get("entity_version") or 0),
            }
            if isinstance(tombstone, dict)
            else None
        ),
    }


def _compact_record(record: dict) -> dict:
    """完整校验后只留对账字段；导出域证明还需要真实文件清单。"""
    compact = _image_record(record)
    compact["detail_ref"] = record.get("detail_ref")
    compact["detail_pages"] = int(record.get("detail_pages") or 0)
    if record["entity_type"] == "export_file":
        compact["detail"] = record.get("detail")
    if "unproven" in record:
        compact["unproven"] = record["unproven"]
    return compact


def _reconcile(mirror: dict, reference: dict) -> dict:
    """按 (entity_type, entity_id) 排序做完整对账（逐类计数/hash + 总 hash）。"""
    reference_records = reference["records"]
    mirror_keys = set(mirror)
    reference_keys = set(reference_records)
    if mirror_keys != reference_keys:
        missing = sorted(reference_keys - mirror_keys)[:5]
        extra = sorted(mirror_keys - reference_keys)[:5]
        raise Mismatch(f"实体集合不一致 missing={missing} extra={extra}")
    per_class: dict = {}
    total = hashlib.sha256()
    mismatched = []
    for key in sorted(mirror_keys):
        left = _image_record(mirror[key])
        right = _image_record(reference_records[key])
        if left["detail_bytes"] == 0:
            left["detail_bytes"] = 0
        if left != right:
            mismatched.append(
                {
                    "entity_type": key[0],
                    "entity_id": key[1],
                    "mirror": left,
                    "reference": right,
                }
            )
            continue
        entry = {
            "entity_type": key[0],
            "entity_id": key[1],
            "entity_version": left["entity_version"],
            "lifecycle": left["lifecycle"],
            "generation": left["generation"],
            "projection_hash": left["projection_hash"],
            "detail_hash": left["detail_hash"],
            "detail_bytes": left["detail_bytes"],
            "tombstone": left["tombstone"],
        }
        total.update(_canonical_bytes(entry))
        bucket = per_class.setdefault(key[0], {"count": 0, "hash": hashlib.sha256()})
        bucket["count"] += 1
        bucket["hash"].update(_canonical_bytes(entry))
    if mismatched:
        raise Mismatch(
            "逐实体完整对账失败：" + json.dumps(mismatched[:3], ensure_ascii=False)
        )
    return {
        "entities": len(mirror_keys),
        "total_sha256": total.hexdigest(),
        "per_class": {
            name: {"count": value["count"], "sha256": value["hash"].hexdigest()}
            for name, value in sorted(per_class.items())
        },
        "classes": sorted({key[0] for key in mirror_keys}),
        "export_domains": _export_domains(reference_records),
        "unproven": list(reference.get("unproven") or [])[:50],
        "unproven_count": len(reference.get("unproven") or []),
        "limitations": list(reference.get("limitations") or [])[:50],
        "limitations_count": len(reference.get("limitations") or []),
    }


def _export_domains(reference_records: dict) -> dict:
    """实际观察到的导出域：每域真实条数 + 独立内容 hash。

    域名字来自真实参考影像的 ``detail.kind``（``personal_data`` /
    ``judgment_package``），不按类名或配方字符串猜。只有带真实详情的导出行
    才计入；没有 file hash/size 的行不能凑出「该域有正控」。内容 hash 只覆盖
    该域真实导出行的冻结清单（export_id/状态/配方/逐文件 hash），不是自报值。
    """
    buckets: dict = {}
    for key in sorted(reference_records):
        record = reference_records[key]
        if record.get("entity_type") != "export_file":
            continue
        detail = record.get("detail")
        if not isinstance(detail, dict):
            # 没有可读详情（例如预览行）不构成该域的真实导出。
            continue
        kind = detail.get("kind") or "unknown"
        files = [
            {
                "name": item.get("name"),
                "byte_size": int(item.get("byte_size") or 0),
                "content_hash": item.get("content_hash"),
            }
            for item in (detail.get("files") or [])
            if isinstance(item, dict)
        ]
        entry = {
            "export_id": detail.get("export_id") or key[1],
            "status": detail.get("status"),
            "recipe_version": detail.get("recipe_version"),
            "files": files,
        }
        bucket = buckets.setdefault(kind, {"count": 0, "hash": hashlib.sha256(), "ids": []})
        bucket["count"] += 1
        bucket["hash"].update(_canonical_bytes(entry))
        bucket["ids"].append(str(entry["export_id"]))
    return {
        name: {
            "count": int(value["count"]),
            "content_sha256": value["hash"].hexdigest(),
            "export_ids": value["ids"][:20],
        }
        for name, value in sorted(buckets.items())
    }


# —— 写者进程：独立 Database/连接，5Hz 真实业务写 ——————————————


def _percentile(values: list[float], ratio: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(len(ordered) * ratio))], 3)


def _writer_main(db_path: str, diary_id: str, ops: int, hz: float,
                 out_path: str, stop_path: str, go_path: str,
                 started_path: str, *, continuous: bool = False) -> None:
    """独立进程/连接的真实业务写者：ready → 首提交握手 → 等待 go → 5Hz 写。

    冷轮用**持续模式**：父进程在 ``ensure_read_model`` 返回后才发 stop，写者
    自己记录循环的真实起止与退出原因（父进程的 join/stop 标志不能补造子进程
    活跃时间）。常规轮仍是固定 ``ops`` 次的有限模式。
    """
    started_at = _now_iso()
    db = None
    meter = None
    phase = "writer_init"
    exit_reason = "unknown"
    loop_start_monotonic = None
    loop_end_monotonic = None
    try:
        db = Database(db_path)
        meter = _install_metering(db)
        _append_jsonl(
            Path(out_path),
            {"kind": "ready", "pid": os.getpid(), "at": started_at},
        )
        handshake_started = time.monotonic()
        phase = "writer_handshake"
        handshake = db.save_draft(diary_id, "写者握手合成正文。")
        handshake_ms = round((time.monotonic() - handshake_started) * 1000.0, 3)
        _append_jsonl(
            Path(out_path),
            {
                "kind": "handshake",
                "pid": os.getpid(),
                "draft_version": int(handshake.get("draft_version") or 0),
                "receipt_ms": handshake_ms,
                "at": _now_iso(),
            },
        )
        Path(started_path).write_text(str(os.getpid()), encoding="utf-8")
        deadline = time.monotonic() + 600.0
        while not Path(go_path).exists():
            if time.monotonic() > deadline:
                exit_reason = "go_timeout"
                break
            time.sleep(0.01)
        interval = 1.0 / max(hz, 0.01)
        goal = time.monotonic()
        loop_start_monotonic = goal
        if exit_reason != "go_timeout":
            # 真实 admission 回执：写者已经退出 go 轮询并进入 op 循环。
            # 父进程写 go 文件不等于写者已在运行，只有这条回执才算。
            _append_jsonl(
                Path(out_path),
                {
                    "kind": "admission",
                    "pid": os.getpid(),
                    "monotonic": time.monotonic(),
                    "ops_target": ops,
                    "mode": "continuous" if continuous else "finite",
                    "stop_condition": "parent_stop" if continuous else "ops",
                    "at": _now_iso(),
                },
            )

            index = 0
            while continuous or index < ops:
                if Path(stop_path).exists():
                    exit_reason = "stopped"
                    break
                if continuous and time.monotonic() >= loop_start_monotonic + COLD_WRITER_MAX_SECONDS:
                    exit_reason = "max_seconds_reached"
                    break
                started = time.monotonic()
                lock_before = len(meter.lock_blocked_ms)
                write_before = len(meter.write_statement_ms)
                savepoint_before = len(meter.first_write_latency_ms)
                region_before = len(meter.write_regions_ms)
                held_before = len(meter.lock_held_ms)
                error = None
                failure = None
                phase = "writer_op"
                try:
                    db.save_draft(diary_id, f"并发合成写者第 {index + 1} 次正文。")
                except Exception as exc:  # noqa: BLE001 - 记录真实失败，不静默吞掉
                    error = f"{type(exc).__name__}: {exc}"[:200]
                    failure = _failure_location(exc, phase=phase)
                finished = time.monotonic()
                _append_jsonl(
                    Path(out_path),
                    {
                        "kind": "op",
                        "index": index,
                        "started_at": _now_iso(),
                        "started_monotonic": started,
                        "finished_monotonic": finished,
                        "receipt_ms": round((finished - started) * 1000.0, 3),
                        "target_monotonic": goal,
                        "rhythm_drift_ms": round((started - goal) * 1000.0, 3),
                        "lock_blocked_ms": meter.lock_blocked_ms[lock_before:],
                        "write_statement_ms": meter.write_statement_ms[write_before:],
                        "write_regions_ms": meter.write_regions_ms[region_before:],
                        "lock_held_ms": meter.lock_held_ms[held_before:],
                        "savepoint_to_first_write_ms": meter.first_write_latency_ms[
                            savepoint_before:
                        ],
                        "error": error,
                        "failure": failure,
                    },
                )
                index += 1
                goal += interval
                remaining = goal - time.monotonic()
                if remaining > 0:
                    time.sleep(remaining)
            else:
                exit_reason = "ops_completed"
            # 真实终点由子进程自己记：父进程的 join/stop 标志不能补造。
            loop_end_monotonic = time.monotonic()
        meter.drain_open_regions()
        _append_jsonl(
            Path(out_path),
            {
                "kind": "writer_summary",
                "pid": os.getpid(),
                "exit_reason": exit_reason,
                "mode": "continuous" if continuous else "finite",
                "loop_start_monotonic": loop_start_monotonic,
                "loop_end_monotonic": loop_end_monotonic,
                "max_seconds": COLD_WRITER_MAX_SECONDS if continuous else None,
                "meter": meter.report(),
                "vhwm": _self_memory().get("VmHWM"),
                "rwss": _self_memory().get("VmRSS"),
                "at": _now_iso(),
            },
        )
    except BaseException as exc:  # noqa: BLE001 - 子进程异常必须如实上报
        crash_meter = None
        diagnostic_errors = []
        if meter is not None:
            try:
                crash_meter = meter.report()
            except BaseException as diagnostic_exc:  # noqa: BLE001 - 保留原始异常
                diagnostic_errors.append(
                    _failure_location(diagnostic_exc, phase="writer_crash_meter")
                )
        _append_jsonl(
            Path(out_path),
            {
                "kind": "writer_crash",
                "pid": os.getpid(),
                "exit_reason": "crash",
                "mode": "continuous" if continuous else "finite",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                "failure": _failure_location(exc, phase=phase),
                "meter": crash_meter,
                "diagnostic_errors": diagnostic_errors,
                "at": _now_iso(),
            },
        )
        raise
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


def _writer_baseline(database: Database, *, diary_id: str, ops: int) -> dict:
    """无快照基线的真实业务写回执（只叫“业务提交回执”，不叫 HTTP 时延）。"""
    latencies = []
    errors = []
    for index in range(max(0, ops)):
        started = time.monotonic()
        error = None
        try:
            database.save_draft(diary_id, f"基线合成写 {index + 1}。")
        except Exception as exc:  # noqa: BLE001 - 真实失败要计数，不静默忽略
            error = f"{type(exc).__name__}: {exc}"[:200]
            errors.append({"index": index, "error": error,
                           "failure": _failure_location(exc, phase="baseline")})
        latencies.append((time.monotonic() - started) * 1000.0)
    return {
        "ops": len(latencies),
        "errors": len(errors),
        "error_samples": errors[:5],
        "p95_ms": _percentile(latencies, 0.95),
        "max_ms": round(max(latencies), 3) if latencies else None,
    }


# —— 自检：三个必须被真实消费路径识别的反例 ——————————————————


def _self_check(database: Database, *, hints: dict,
                seed_diary_id: str | None) -> dict:
    """漏一条真实更新 / 真实协议页半组 / 改正文并重签自身 hash。

    三个反例都走与生产消费一致的路径：
    1. 在固定 H 之后用**真实业务写**产生一个 (H,H2] 事务组，镜像保留 H 的旧状态
       → 完整对账必须失败；
    2. 把该真实协议页少一行送进同一 ``_consume_change_page`` → 必须被拒绝；
    3. 改一条真实详情里的合法正文字段并把 ``detail_hash`` 一起重签 → 独立对账
       仍必须失败（自证不成立）。
    """
    results: dict = {
        "missing_change_detected": None,
        "half_group_detected": None,
        "resigned_body_detected": None,
        "samples": {},
    }
    if seed_diary_id is None:
        results["ok"] = False
        results["reason"] = "缺少可写的真实日记样本"
        return results
    repo = SyncRepository(database)
    subject = repo.subject()
    snapshot = snapshots.create_snapshot(
        database, epoch=subject["epoch"], reason="self-check"
    )
    high_water = int(snapshot["high_water"])
    snapshot_mirror: dict = {}
    stats: dict = {}
    cursor = None
    while True:
        page = snapshots.read_page(
            database, snapshot_id=snapshot["snapshot_id"], cursor=cursor
        )
        for item in page["items"]:
            snapshot_mirror[(item["entity_type"], item["entity_id"])] = _record_from_item(
                database, item, high_water, stats
            )
        if page["complete"]:
            break
        cursor = page["next_cursor"]
    # 自检不报告逐ref统计，翻页完成后释放它，镜像仍保留用于全量负控。
    stats.clear()
    # (H,H2] 必须有真实更新：save_draft 在一个事务里写 draft + diary 两条变化。
    before = database.get_draft(seed_diary_id) or {}
    database.save_draft(
        seed_diary_id,
        f"自检真实更新 {int(before.get('draft_version') or 0) + 1} 代正文。",
    )
    completed = snapshots.complete_snapshot(database, snapshot_id=snapshot["snapshot_id"])
    window_mirror = dict(snapshot_mirror)
    changed_keys: list = []
    page_stats: dict = {}
    groups, changed_keys = _apply_changes_window(
        database,
        window_mirror,
        completed["catch_up_cursor"],
        high_water=int(completed["catch_up_high_water"]),
        stats=page_stats,
    )
    _fill_details(database, window_mirror, page_stats)
    high_water_after = int(completed["catch_up_high_water"])
    reference = _read_reference(
        database.path, high_water=high_water_after, hints=hints
    )
    results["samples"]["window_groups"] = groups
    results["samples"]["window_changed_keys"] = [list(key) for key in changed_keys][:10]
    # 正常正控：完整窗口应用后必须对账通过。
    try:
        _reconcile(window_mirror, reference)
        results["samples"]["window_positive_control"] = True
        positive_ok = True
    except Mismatch as exc:
        results["samples"]["window_positive_control"] = False
        results["samples"]["window_positive_error"] = str(exc)[:400]
        positive_ok = False
    # 反例 1：真实更新没有被应用，镜像保留 H 的旧状态。
    if changed_keys:
        try:
            _reconcile(snapshot_mirror, reference)
        except Mismatch:
            results["missing_change_detected"] = True
        else:
            results["missing_change_detected"] = False
    del snapshot_mirror
    # 反例 2：真实协议页少最后一行（半个事务组），必须由同一消费路径拒绝。
    page = service.read_changes(database, cursor=completed["catch_up_cursor"])
    changes = page["changes"]
    if len(changes) >= 2 and int(changes[-1]["group_size"]) >= 2:
        half = {
            **page,
            "changes": changes[:-1],
        }
        try:
            _consume_change_page(
                database, {}, half, high_water=high_water_after,
                changed_keys=[], stats={},
            )
        except Mismatch:
            results["half_group_detected"] = True
        else:
            results["half_group_detected"] = False
        stats_full: dict = {}
        try:
            consumed = _consume_change_page(
                database, {}, page, high_water=high_water_after,
                changed_keys=[], stats=stats_full,
            )
            results["samples"]["full_page_positive_control"] = consumed >= 1
        except Mismatch as exc:
            results["samples"]["full_page_positive_control"] = False
            results["samples"]["full_page_positive_error"] = str(exc)[:400]
    # 反例 3：在**同一 H2 状态**上改一条真实详情的合法正文并重签自身 hash。
    # 基准用窗口应用后的 ``window_mirror``，否则版本差异本身就会让对账失败，
    # 无法证明是「正文改写」被识别。
    victim = next((
        key for key in sorted(window_mirror)
        if key[0] in ("diary", "draft", "revision")
        and window_mirror[key].get("detail_ref")
        and window_mirror[key].get("detail_hash") is not None
    ), None)
    results["samples"]["resigned_body_positive_control"] = False
    if victim is not None:
        record = window_mirror[victim]
        detail, raw, _pages = _read_detail(database, record["detail_ref"])
        reread = {
            **record,
            "generation": None,
            "detail": detail,
            "detail_hash": hashlib.sha256(raw).hexdigest(),
            "detail_bytes": len(raw),
        }
        try:
            if "body" not in detail or _image_record(reread) != _image_record(record):
                raise Mismatch("重签负控的固定详情重读与原镜像不一致")
            window_mirror[victim] = _compact_record(reread)
            _reconcile(window_mirror, reference)
        except Mismatch as exc:
            results["samples"]["resigned_body_positive_error"] = str(exc)[:400]
        else:
            results["samples"]["resigned_body_positive_control"] = True
            detail["body"] = f"{detail.get('body') or ''}【自检改写正文】"
            raw = _canonical_bytes(detail)
            window_mirror[victim] = {
                **record,
                "detail_hash": hashlib.sha256(raw).hexdigest(),  # 重签自身 hash
                "detail_bytes": len(raw),
            }
            try:
                _reconcile(window_mirror, reference)
            except Mismatch:
                results["resigned_body_detected"] = True
            else:
                results["resigned_body_detected"] = False
        finally:
            window_mirror[victim] = record
        results["samples"]["resigned_body_victim"] = {
            "entity_type": victim[0],
            "entity_id": victim[1],
        }
    checked = (
        results["missing_change_detected"],
        results["half_group_detected"],
        results["resigned_body_detected"],
    )
    # None（没有可用样本）按不合格处理，不允许被 all() 过滤成 True。
    results["ok"] = (
        bool(positive_ok)
        and results["samples"]["resigned_body_positive_control"]
        and all(value is True for value in checked)
    )
    return results


# —— run 编排 ————————————————————————————————————————————————


def _round_payload(*, db_path, run_dir, round_index, writer_ops, writer_hz,
                   baseline_writes, self_check, hints_path, seven_page_ref,
                   seven_page_manifest=None, seven_page_manifest_sha256=None,
                   cold, extra_files=()) -> dict:
    return {
        "db_path": str(db_path),
        "run_dir": str(run_dir),
        "round_index": int(round_index),
        "writer_ops": int(writer_ops),
        "writer_hz": float(writer_hz),
        "baseline_writes": int(baseline_writes),
        "self_check": bool(self_check),
        "hints_path": str(hints_path) if hints_path else None,
        "seven_page_ref": seven_page_ref,
        "seven_page_manifest": (
            str(seven_page_manifest) if seven_page_manifest else None
        ),
        "seven_page_manifest_sha256": seven_page_manifest_sha256,
        "cold": bool(cold),
        "extra_files": [str(item) for item in extra_files],
    }


def _count_committed_ops(path: Path) -> int:
    """写者 JSONL 里**真实提交成功**的次数（失败的尝试不算提交）。"""
    total = 0
    try:
        for entry in _read_jsonl(path):
            if entry.get("kind") == "op" and not entry.get("error"):
                total += 1
    except (OSError, ValueError):
        return total
    return total


def _writer_receipt(path: Path, kind: str) -> dict | None:
    """写者 JSONL 里指定类型的最后一条回执（不推造缺失回执）。"""
    found = None
    try:
        for entry in _read_jsonl(path):
            if entry.get("kind") == kind:
                found = entry
    except (OSError, ValueError):
        return None
    return found


def _writer_entries(path: Path) -> tuple[list, dict | None, dict | None, dict | None, bool]:
    ops: list = []
    summary = None
    handshake = None
    admission = None
    ready_seen = False
    try:
        # 逐条读：写者可能在写下第一条回执前退出，或最后一行正在写；
        # 已读到的真实回执保留，缺的部分由资格拒绝，不掩盖也不补造。
        for entry in _read_jsonl(path):
            kind = entry.get("kind")
            if kind == "op":
                ops.append(entry)
            elif kind in ("writer_summary", "writer_crash"):
                summary = entry
            elif kind == "handshake":
                handshake = entry
            elif kind == "admission":
                admission = entry
            elif kind == "ready":
                ready_seen = True
    except (OSError, ValueError):
        pass
    return ops, summary, handshake, admission, ready_seen


def _finite_number(value) -> bool:
    """有限实数判定：bool、None、NaN、无穷都不是可用的时间证据。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _bootstrap_coverage(ops: list, window) -> dict:
    """bootstrap 窗口内的真实写入覆盖：首/中/尾最大无写入间隙。

    只用**成功** op 的真实 [started_monotonic, finished_monotonic] 区间与窗口
    求交集，合并重叠区间后算首、中、尾的无写入间隙。握手/admission 不是 op，
    失败 op 不充成功覆盖。窗口或 op 区间缺失/非有限/倒序一律显式缺证，
    不取 0、不按配置估计。
    """
    if window is None:
        return {"evidence": "missing", "reason": "bootstrap_window_missing"}
    if len(window) != 2:
        return {"evidence": "missing", "reason": "bootstrap_window_invalid"}
    window_start, window_end = window
    if not _finite_number(window_start) or not _finite_number(window_end):
        return {"evidence": "missing", "reason": "bootstrap_window_not_finite"}
    if window_end <= window_start:
        return {"evidence": "missing", "reason": "bootstrap_window_inverted"}
    intervals: list[tuple[float, float]] = []
    invalid = 0
    for item in ops:
        if item.get("error"):
            # 失败 op 不充成功覆盖；它的区间也不参与覆盖计算。
            continue
        started = item.get("started_monotonic")
        finished = item.get("finished_monotonic")
        if not _finite_number(started) or not _finite_number(finished):
            invalid += 1
            continue
        if finished < started:
            invalid += 1
            continue
        low = max(started, window_start)
        high = min(finished, window_end)
        if high > low:
            intervals.append((low, high))
    if invalid:
        return {
            "evidence": "missing",
            "reason": "op_interval_invalid",
            "invalid_intervals": invalid,
        }
    if not intervals:
        return {"evidence": "missing", "reason": "no_successful_op_in_window"}
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    head_gap = (merged[0][0] - window_start) * 1000.0
    tail_gap = (window_end - merged[-1][1]) * 1000.0
    middle_gaps = [
        (current[0] - previous[1]) * 1000.0
        for previous, current in zip(merged, merged[1:])
    ]
    gaps = {
        "head": head_gap,
        "middle": max(middle_gaps, default=0.0),
        "tail": tail_gap,
    }
    max_gap_at = max(gaps, key=lambda name: gaps[name])
    return {
        "evidence": "ok",
        "window": [window_start, window_end],
        "head_gap_ms": round(head_gap, 3),
        "middle_gap_ms": round(gaps["middle"], 3),
        "tail_gap_ms": round(tail_gap, 3),
        "max_gap_ms": gaps[max_gap_at],
        "max_gap_at": max_gap_at,
        "covered_ops": len(intervals),
        "covered_seconds": round(sum(end - start for start, end in merged), 3),
    }


def _writer_report(state: dict | None, *, created_start_mono: float | None = None,
                   created_mono: float | None = None,
                   page_end_mono: float | None = None,
                   stopped_mono: float | None = None,
                   bootstrap_window: tuple | None = None) -> dict | None:
    """把写者原始回执汇总成可核对的分段/区间证据。

    ``during_create`` 按**操作真实起止区间**与 ``[create_start, create_end]`` 的
    重叠判定（包括起于 create 内、阻塞到 create 之后才完成的写），不再用
    ``during_create OR during_pagination`` 互相顶替；``bootstrap_window`` 同理
    用于冷期写者。
    """
    if state is None:
        return None
    ops, summary, handshake, admission, ready_seen = _writer_entries(state["paths"]["out"])
    stop_info = state.get("stop") or {}
    go_mono = stop_info.get("go_written_monotonic")
    create_window = (
        created_start_mono,
        created_mono,
    )

    def _overlaps(item, window) -> bool:
        if window is None:
            return False
        started_at, ended_at = window
        if started_at is None or ended_at is None:
            return False
        item_start = item.get("started_monotonic")
        item_end = item.get("finished_monotonic")
        # 区间缺失/非有限/倒序都是**缺证**：不当作重叠，也不抛异常掩盖事实。
        if not _finite_number(item_start) or not _finite_number(item_end):
            return False
        if float(item_end) < float(item_start):
            return False
        return (
            float(item_start) <= float(ended_at)
            and float(item_end) >= float(started_at)
        )

    committed = [item for item in ops if not item.get("error")]

    def _phase(item) -> str:
        finished = item.get("finished_monotonic")
        if not _finite_number(finished):
            return "unknown_interval"
        if _overlaps(item, create_window):
            return "during_create"
        if go_mono is not None and finished < (
            created_start_mono if created_start_mono is not None else go_mono
        ):
            return "before_create"
        if page_end_mono is not None and finished <= page_end_mono:
            return "during_pagination"
        if stopped_mono is not None and finished <= stopped_mono:
            return "after_pagination_before_stop"
        return "after_stop"

    by_phase: dict = {}
    for item in ops:
        phase = _phase(item)
        by_phase[phase] = int(by_phase.get(phase, 0)) + 1
    # 子进程自己的循环终态：父进程的 join/stop 标志不能补造子进程活跃时间。
    loop_summary = summary or {}
    return {
        "tag": state.get("tag"),
        "stop": stop_info,
        "summary": summary,
        "ready_seen": ready_seen,
        "handshake": handshake,
        "admission": admission,
        "admission_wait_seconds": state.get("admission_wait_seconds"),
        "ops": len(ops),
        "committed_ops": len(committed),
        "errors": sum(1 for item in ops if item.get("error")),
        "ops_by_phase": by_phase,
        "loop": {
            "mode": loop_summary.get("mode"),
            "exit_reason": loop_summary.get("exit_reason"),
            "loop_start_monotonic": loop_summary.get("loop_start_monotonic"),
            "loop_end_monotonic": loop_summary.get("loop_end_monotonic"),
            "summary_present": summary is not None,
        },
        "coverage": (
            _bootstrap_coverage(committed, bootstrap_window)
            if bootstrap_window
            else None
        ),
        "windows": {
            "create_start": created_start_mono,
            "create_end": created_mono,
            "page_end": page_end_mono,
            "stopped": stopped_mono,
            "bootstrap": list(bootstrap_window) if bootstrap_window else None,
        },
        # 真实区间重叠：起于 create 内、阻塞到 create 之后的写也算重叠。
        "ops_overlapping_create": sum(
            1 for item in committed if _overlaps(item, create_window)
        ),
        "ops_overlapping_bootstrap": sum(
            1 for item in committed if _overlaps(item, bootstrap_window)
        ),
        "receipt_p95_ms": _percentile([item["receipt_ms"] for item in ops], 0.95),
        "receipt_max_ms": round(max((item["receipt_ms"] for item in ops), default=0.0), 3),
        "max_lock_blocked_ms": round(
            max(
                (max(item.get("lock_blocked_ms") or [0.0]) for item in ops),
                default=0.0,
            ),
            3,
        ),
        "max_write_statement_ms": round(
            max(
                (max(item.get("write_statement_ms") or [0.0]) for item in ops),
                default=0.0,
            ),
            3,
        ),
        "max_write_region_ms": round(
            max(
                (max(item.get("write_regions_ms") or [0.0]) for item in ops),
                default=0.0,
            ),
            3,
        ),
        "max_lock_held_ms": round(
            max(
                (max(item.get("lock_held_ms") or [0.0]) for item in ops),
                default=0.0,
            ),
            3,
        ),
        "max_savepoint_to_first_write_ms": round(
            max(
                (max(item.get("savepoint_to_first_write_ms") or [0.0]) for item in ops),
                default=0.0,
            ),
            3,
        ),
        "max_rhythm_drift_ms": round(
            max((abs(item.get("rhythm_drift_ms") or 0.0) for item in ops), default=0.0),
            3,
        ),
        "phase_wall": {
            "go_written_at": stop_info.get("go_written_at"),
            "stop_signaled_at": stop_info.get("stop_signaled_at"),
            "stopped_monotonic": stopped_mono,
        },
        "ops_between_create_and_page_end": (
            sum(
                1
                for item in ops
                if created_mono is not None
                and page_end_mono is not None
                and created_mono <= item["finished_monotonic"] <= page_end_mono
            )
            if created_mono is not None and page_end_mono is not None
            else None
        ),
        "first_op_after_go": bool(
            ops and go_mono is not None and ops[0]["started_monotonic"] >= go_mono
        ),
        "first_op_before_create": bool(
            ops
            and created_start_mono is not None
            and ops[0]["started_monotonic"] <= created_start_mono
        ),
        "last_op_after_stop": bool(
            ops
            and stopped_mono is not None
            and ops[-1]["finished_monotonic"] > stopped_mono
        ),
        "receipts_sample": [
            {
                "index": item["index"],
                "receipt_ms": item["receipt_ms"],
                "rhythm_drift_ms": item["rhythm_drift_ms"],
                "error": item.get("error"),
                "failure": item.get("failure"),
            }
            for item in ops[:5]
        ],
    }


def _round_child(payload: dict) -> None:
    """一个独立服务进程跑一轮（含 bootstrap/写者/快照/对账/自检）。

    资源采样由另一个独立采样子进程完成（在本轮打开任何 Database 连接之前
    启动），通过有界控制通道接收 add_pid/remove_pid/stop 并回传最终汇总。
    """
    out_path = Path(payload["run_dir"]) / f"round-{payload['round_index']}.json"
    samples = Path(payload["run_dir"]) / f"samples-{payload['round_index']}.jsonl"
    resources = Path(payload["run_dir"]) / f"resources-{payload['round_index']}.jsonl"
    db_path = Path(payload["db_path"])
    run_dir = Path(payload["run_dir"])
    result: dict = {
        "round": payload["round_index"],
        "cold": bool(payload["cold"]),
        "started_at": _now_iso(),
        "ok": False,
        "errors": [],
        "db": str(db_path),
        "cleanup": {},
        "diagnostic_errors": [],
        "cleanup_errors": [],
        "cold_workers": [],
    }
    database = None
    sampler = None
    sampler_clean_stop = False
    meter = None
    stats: dict = {"chunk_requests": 0, "pages_by_ref": {}, "active_phase": "init"}
    writer_state = None
    cold_writer_state = None
    bootstrap_started_monotonic = None
    bootstrap_ended_monotonic = None
    # writer_states 必须与其他资源句柄一起在 try 之前建立：Database 初始化、
    # PRAGMA 读取和 ready/cold 前置 guard 都可能提前失败，而 except/finally
    # 会无条件遍历它。晚初始化会让原异常被 UnboundLocalError 覆盖，并跳过
    # 采样器停止与 round 报告落盘，清理证据也就没有了。
    writer_states: list[dict] = []
    cold_workers: list[dict] = []
    original_spawn = bootstrap._spawn_worker
    service_pid = os.getpid()

    def _forget_cold_worker(state):
        process, info = state["process"], state["info"]
        try:
            info["returncode"] = process.poll()
            info["reaped"] = info["returncode"] is not None
            if info["reaped"] and not state["remove_attempted"]:
                state["remove_attempted"] = True
                info["remove_ack"] = sampler.remove_pid(process.pid)
        except BaseException as exc:  # 退出观察/控制错误不能替换原worker异常。
            info["control_errors"].append(_failure_location(exc, phase="cold_worker_remove"))

    def _close_cold_workers():
        for state in cold_workers:
            process, info = state["process"], state["info"]
            try:
                bootstrap._terminate_child(process)
            except BaseException as exc:
                result["cleanup_errors"].append(_failure_location(exc, phase="cold_worker_reap"))
            finally:
                _forget_cold_worker(state)
                for pipe in (process.stdout, process.stderr):
                    if pipe is not None:
                        try:
                            pipe.close()
                        except BaseException as exc:
                            result["cleanup_errors"].append(_failure_location(exc, phase="cold_worker_pipe"))
                info["pipes_closed"] = all(
                    pipe is None or pipe.closed for pipe in (process.stdout, process.stderr)
                )
                process.wait = state["wait"]

    def _spawn_cold_worker(*args, **kwargs):
        # fork写者不能共用父服务的采样控制通道。
        if os.getpid() != service_pid:
            raise Mismatch("cold_worker_spawn_outside_service")
        process = original_spawn(*args, **kwargs)
        info = {"pid": process.pid, "add_ack": None, "remove_ack": None,
                "returncode": None, "reaped": None, "pipes_closed": None,
                "control_errors": []}
        state = {"process": process, "info": info, "wait": process.wait,
                 "remove_attempted": False}
        # add_pid可能已送达但ACK丢失；句柄必须先登记才能回收。
        cold_workers.append(state)
        result["cold_workers"].append(info)

        def observed_wait(*args, **kwargs):
            try:
                return state["wait"](*args, **kwargs)
            finally:
                _forget_cold_worker(state)

        process.wait = observed_wait
        info["add_ack"] = sampler.add_pid(process.pid)
        return process

    try:
        # 本轮证据目录必须先存在：采样进程的 raw JSONL 就写在这里，缺目录会在
        # ready 前变成真实 raw 写失败，盖住本应属实的 Database/guard 失败。
        run_dir.mkdir(parents=True, exist_ok=True)
        resources.unlink(missing_ok=True)
        # 计量覆盖本轮自有 DB 家族 + run_dir 之外的源库/备份文件（不递归共享父目录）。
        def _outside_run_dir(path: Path) -> bool:
            try:
                path.resolve().relative_to(run_dir.resolve())
                return False
            except (ValueError, OSError):
                return True

        extra_files = [
            Path(item) for item in (payload.get("extra_files") or [])
            if _outside_run_dir(Path(item))
        ]
        # 目录递归已经包含 run_dir/db/<round>.db 及 -wal/-shm：显式文件清单只保
        # run_dir 之外的文件，避免同一 DB 家族被重复累计（假超8GiB）。
        metered_files = [
            item for item in _db_family(db_path) if _outside_run_dir(item)
        ] + extra_files
        # 独立采样进程必须在本轮打开任何 Database 连接或启动线程**之前**启动：
        # fork 只复制当时的手柄，晚启动就会让采样进程继承 SQLite 连接与锁，
        # 且本轮开始阶段没有任何观察。ready 只在子进程完成首条真实采样后确认。
        sampler = _SamplerProcess(
            dirs=[run_dir],
            files=metered_files,
            free_path=db_path.parent,
            raw_path=resources,
        )
        result["sampler_process"] = sampler.identity()
        ready = sampler.start()
        # ready 之后才有真实子进程 PID：identity 再取一次，失败路径也留证据。
        result["sampler_process"].update(sampler.identity())
        result["sampler_process"]["ready_samples"] = ready.get("samples")
        result["sampler_process"]["ready_monotonic"] = ready.get("ready_monotonic")
        sampler.add_pid(os.getpid())
        bootstrap._spawn_worker = _spawn_cold_worker
        database = Database(db_path)
        meter = _install_metering(database)
        result["env"] = {
            "python": sys.version.split()[0],
            "sqlite": sqlite3.sqlite_version,
            "pid": os.getpid(),
            "tool_sha256": _file_fingerprint(Path(__file__))["sha256"],
            "db": str(db_path),
            "source_sha256": _source_fingerprints(),
            "mem_available_before": _mem_available(),
            "journal_mode": database._conn.execute("PRAGMA journal_mode").fetchone()[0],
            "synchronous": database._conn.execute("PRAGMA synchronous").fetchone()[0],
            "busy_timeout": database._conn.execute("PRAGMA busy_timeout").fetchone()[0],
            "cpu_count": os.cpu_count(),
            "extra_metered_files": [str(item) for item in extra_files],
        }
        round_started = time.monotonic()
        before = database._conn.execute(
            "SELECT read_model_version, published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()
        result["read_model_version_before"] = (
            int(before["read_model_version"]) if before is not None else None
        )
        result["published_seq_before"] = (
            int(before["published_seq"]) if before is not None else None
        )
        if not payload["cold"] and (result["read_model_version_before"] or 0) < READ_MODEL_VERSION:
            # ready 轮必须从已预热库的独立副本起步：现造基线就不是 ready 轮。
            raise Mismatch("ready 轮的库尚未 ready（read_model_version<1）")
        if payload["cold"] and (result["read_model_version_before"] or 0) >= READ_MODEL_VERSION:
            # 冷 bootstrap 只能来自未 ready 的真实旧形状库（恢复后 read_model_version=0）。
            raise Mismatch("冷轮的库已经 ready，不能冒充冷 bootstrap")
        stats["active_phase"] = "prepare"
        hints = _load_detail_hints(
            Path(payload["hints_path"]) if payload.get("hints_path") else None
        )
        diary_row = database._conn.execute(
            "SELECT id FROM diaries ORDER BY diary_date LIMIT 1"
        ).fetchone()
        seed_diary_id = diary_row["id"] if diary_row is not None else None
        target_ops = int(payload["writer_ops"])
        ctx = multiprocessing.get_context("fork")

        def _start_writer(tag: str, *, continuous: bool = False) -> dict | None:
            """fork 独立连接的真实业务写者，等它的 ready + 首提交握手回执。

            冷轮用持续模式（``continuous=True``）：ops 不再是结束条件，写者写
            到父进程 stop 为止；常规轮仍按固定 ops 写完。
            """
            if not target_ops or seed_diary_id is None:
                return None
            paths = {
                "out": run_dir / f"writer-{tag}.jsonl",
                "stop": run_dir / f"writer-{tag}.stop",
                "go": run_dir / f"writer-{tag}.go",
                "started": run_dir / f"writer-{tag}.started",
            }
            for path in paths.values():
                path.unlink(missing_ok=True)
            process = ctx.Process(
                target=_writer_main,
                args=(
                    str(db_path),
                    seed_diary_id,
                    target_ops,
                    payload["writer_hz"],
                    str(paths["out"]),
                    str(paths["stop"]),
                    str(paths["go"]),
                    str(paths["started"]),
                ),
                kwargs={"continuous": continuous},
            )
            process.start()
            state = {
                "tag": tag,
                "process": process,
                "paths": paths,
                "ready_seen": False,
                "admission": None,
                "admission_wait_seconds": None,
                "stop": {"exitcode": None, "signaled_stop": False, "target_ops": target_ops},
            }
            # process/state 必须先登记，再发可能失败/超时的 sampler.add_pid：
            # 否则 ACK 失败时父进程会漏掉这个已启动的真实 writer，清理不到。
            writer_states.append(state)
            sampler.add_pid(process.pid)
            deadline = time.monotonic() + WRITER_READY_TIMEOUT_SECONDS
            while not paths["started"].exists():
                if time.monotonic() > deadline:
                    result["errors"].append(f"writer_ready_timeout:{tag}")
                    break
                if not process.is_alive():
                    break
                time.sleep(0.01)
            state["ready_seen"] = paths["started"].exists()
            return state

        def _release_go(state: dict | None) -> None:
            """释放 go，并等写者自己写下 admission 回执。

            go 文件存在只证明父进程写过它：写者可能仍在 10ms 轮询睡眠里。
            只有写者进程退出轮询、进入 op 循环时写下的 admission 回执才算
            真实 admission；否则「创建期已有写者」只是父进程的假设。
            """
            if state is None:
                return
            stop_info = state["stop"]
            stop_info["go_written_at"] = _now_iso()
            stop_info["go_written_monotonic"] = time.monotonic()
            state["paths"]["go"].write_text("go", encoding="utf-8")
            deadline = time.monotonic() + WRITER_ADMISSION_TIMEOUT_SECONDS
            waiting_started = time.monotonic()
            while time.monotonic() < deadline:
                admission = _writer_receipt(state["paths"]["out"], "admission")
                if admission is not None:
                    state["admission"] = admission
                    break
                if not state["process"].is_alive():
                    break
                time.sleep(0.005)
            state["admission_wait_seconds"] = round(
                time.monotonic() - waiting_started, 3
            )

        def _stop_writer(state: dict | None) -> None:
            if state is None:
                return
            process = state["process"]
            stop_info = state["stop"]
            if stop_info.get("signaled_stop"):
                return
            stop_info["signaled_stop"] = True
            stop_info["stop_signaled_at"] = _now_iso()
            stop_info["stop_signaled_monotonic"] = time.monotonic()
            state["paths"]["stop"].write_text("stop", encoding="utf-8")
            process.join(timeout=120)
            if process.is_alive():
                process.terminate()
                process.join(timeout=10)
                stop_info["killed"] = True
            stop_info["exitcode"] = process.exitcode
            stop_info["joined"] = not process.is_alive()
            stop_info["stopped_monotonic"] = time.monotonic()
            sampler.remove_pid(process.pid)

        # 冷轮的写者必须在 bootstrap **之前** admission：冻结冷写者门槛要求
        # 冷 bootstrap 期间的真实写回执与阻塞区间，不能等冷期结束后补测。
        stats["active_phase"] = "bootstrap"
        if payload["cold"]:
            cold_writer_state = _start_writer("cold", continuous=True)
            _release_go(cold_writer_state)
        bootstrap_started = time.monotonic()
        bootstrap_started_monotonic = bootstrap_started
        model = SyncRepository(database).ensure_read_model()
        bootstrap_ended_monotonic = time.monotonic()
        result["bootstrap_seconds"] = round(time.monotonic() - bootstrap_started, 3)
        result["ready_after_bootstrap"] = bool(model["ready"])
        if payload["cold"]:
            result["cold_bootstrap"] = {
                "seconds": result["bootstrap_seconds"],
                "already_ready": bool(
                    result["read_model_version_before"] is not None
                    and result["read_model_version_before"] >= READ_MODEL_VERSION
                ),
                "effective": bool(
                    (result["read_model_version_before"] or 0) < READ_MODEL_VERSION
                    and model["ready"]
                ),
            }
            _stop_writer(cold_writer_state)
            result["cold_writer"] = _writer_report(
                cold_writer_state,
                bootstrap_window=(bootstrap_started_monotonic, bootstrap_ended_monotonic),
            )
        baseline = None
        stats["active_phase"] = "baseline"
        if payload["baseline_writes"] and seed_diary_id is not None:
            baseline = _writer_baseline(
                database, diary_id=seed_diary_id, ops=payload["baseline_writes"]
            )
        result["baseline"] = baseline
        stats["active_phase"] = "writer_start"
        writer_state = _start_writer(str(payload["round_index"]))

        def on_before_create() -> None:
            """create 之前释放 go，并等写者真实的 admission 回执。"""
            _release_go(writer_state)

        def wait_for_writer_ops() -> None:
            """complete 之前等写者写完冻结的 300 次（等待计入快照区间，不是补写）。"""
            if writer_state is None:
                return
            writer_path = writer_state["paths"]["out"]
            stop_info = writer_state["stop"]
            deadline = time.monotonic() + ROUND_MAX_SECONDS * 2
            while time.monotonic() < deadline:
                committed = _count_committed_ops(writer_path)
                stop_info["ops_seen_before_stop"] = committed
                if committed >= target_ops:
                    break
                if not writer_state["process"].is_alive():
                    break
                time.sleep(0.02)
            stop_info["ops_seen_before_stop"] = _count_committed_ops(writer_path)

        def stop_writer() -> None:
            _stop_writer(writer_state)

        try:
            built = _build_mirror(
                database,
                samples=samples,
                phase=f"round-{payload['round_index']}",
                stats=stats,
                on_before_create=on_before_create if writer_state is not None else None,
                on_wait_writer=wait_for_writer_ops if writer_state is not None else None,
                on_before_complete=stop_writer,
            )
        except BaseException:
            try:
                stop_writer()
            except BaseException as cleanup_exc:  # noqa: BLE001 - 保留原始业务失败
                result["cleanup_errors"].append(
                    _failure_location(cleanup_exc, phase="stop_writer")
                )
            raise
        else:
            stop_writer()
        high_water = built["high_water"]
        stats["active_phase"] = "reference"
        reference_started = time.monotonic()
        reference = _read_reference(database.path, high_water=high_water, hints=hints)
        result["reference_connection"] = "separate_read_only"
        result["reference_seconds"] = round(time.monotonic() - reference_started, 3)
        stats["active_phase"] = "reconcile"
        reconcile_started = time.monotonic()
        reconciled = _reconcile(built["mirror"], reference)
        result["reconcile_seconds"] = round(time.monotonic() - reconcile_started, 3)
        result["reconcile"] = reconciled
        del built, reference
        round_seconds = time.monotonic() - round_started
        result["round_seconds"] = round(round_seconds, 3)
        create_started = stats.get("create_started_monotonic")
        result["snapshot_ready_seconds"] = (
            round(time.monotonic() - create_started, 3) if create_started else None
        )
        result["round_includes"] = [
            "bootstrap", "baseline", "create", "pagination", "writer_wait",
            "detail", "stop_wait", "complete", "catch_up", "reference_read", "reconcile",
        ]
        result["stats"] = _stats_summary(stats)
        # 后续自检不再消费主轮逐ref明细，保留汇总即可。
        stats["pages_by_ref"].clear()
        if meter is not None:
            meter.drain_open_regions()
            result["meter"] = meter.report()
        result["writer"] = _writer_report(
            writer_state,
            created_start_mono=stats.get("create_started_monotonic"),
            created_mono=stats.get("create_ended_monotonic"),
            page_end_mono=stats.get("page_ended_monotonic"),
            stopped_mono=(
                (writer_state.get("stop") or {}).get("stop_signaled_monotonic")
                if writer_state is not None
                else None
            ),
        )
        result["writers"] = [
            {
                "tag": state["tag"],
                "pid": state["process"].pid,
                "exitcode": state["process"].exitcode,
                "admission_seen": state["admission"] is not None,
            }
            for state in writer_states
        ]
        if payload["self_check"]:
            stats["active_phase"] = "self_check"
            result["self_check"] = _self_check(
                database,
                hints=hints,
                seed_diary_id=seed_diary_id,
            )
        stats["active_phase"] = "seven_page"
        seven_page_manifest = payload.get("seven_page_manifest")
        if seven_page_manifest:
            # 业务 manifest 是唯一期望来源；显式 ref 只在它与 manifest 一致时生效。
            seven_page = _seven_page_business_block(
                Path(seven_page_manifest),
                payload.get("seven_page_ref"),
                expected_manifest_sha256=payload.get("seven_page_manifest_sha256"),
            )
            result["seven_page_wire_fixture"] = _seven_page_wire_fixture_block()
        else:
            # 旧路径（无业务 manifest）：保留原冻结 wire 语义，只按原 hash 核。
            seven_page = _seven_page_block(None, payload.get("seven_page_ref"))
        result["seven_page_case"] = _seven_page_verify(database, seven_page, samples=samples)
        stats["active_phase"] = "report"
        if payload["cold"] and not cold_workers:
            raise Mismatch("cold_worker_missing")
        for state in cold_workers:
            _forget_cold_worker(state)
            info, process = state["info"], state["process"]
            info["pipes_closed"] = all(
                pipe is None or pipe.closed for pipe in (process.stdout, process.stderr)
            )
            if (info["reaped"] is not True or info["returncode"] != 0
                    or not info["add_ack"] or not info["remove_ack"]
                    or not info["pipes_closed"] or info["control_errors"]):
                raise Mismatch("cold_worker_observation_incomplete")
        result["memory"] = {
            "service_pid": os.getpid(),
            "reducer_pid": os.getpid(),
            "writer_pid": (
                writer_state["process"].pid if writer_state is not None else None
            ),
            "pids_role": (
                "mirror/reducer 与协议服务同一进程：同步协议是内存调用，不是 HTTP；"
                "同时 RSS 包含服务、写者、独立采样器及实际冷构建worker PID。"
            ),
            "self": _self_memory(),
            "sampler": sampler.stop(),
        }
        sampler_clean_stop = True
        sampler = None
        result["disk"] = {
            "run_dir_bytes": _dir_bytes(run_dir),
            "db_family_bytes": _db_family_bytes(db_path),
            "free_now": _disk_free(db_path.parent),
        }
        result["finished_at"] = _now_iso()
        result["ok"] = True
    except BaseException as exc:  # noqa: BLE001 - 失败轮也必须留下完整报告
        result["failure"] = _failure_location(exc, phase=stats.get("active_phase"))
        result["errors"].append(f"{type(exc).__name__}: {exc}"[:1000])
        result["finished_at"] = _now_iso()
        _close_cold_workers()
        if meter is not None:
            try:
                meter.drain_open_regions()
                result["meter"] = meter.report()
            except Exception as diagnostic_exc:  # noqa: BLE001
                result["diagnostic_errors"].append(
                    _failure_location(diagnostic_exc, phase="meter_report")
                )
        if writer_states:
            # 失败轮也必须清掉自己启动的所有写者进程，并留下退出码作为清理证明。
            for state in writer_states:
                process = state["process"]
                try:
                    if process.is_alive():
                        try:
                            state["paths"]["stop"].write_text("stop", encoding="utf-8")
                        except OSError as cleanup_exc:
                            result["cleanup_errors"].append(
                                _failure_location(cleanup_exc, phase="signal_writer")
                            )
                        process.join(timeout=30)
                        if process.is_alive():
                            process.terminate()
                            process.join(timeout=10)
                            result["cleanup"]["writer_killed_on_failure"] = True
                except BaseException as cleanup_exc:  # noqa: BLE001
                    result["cleanup_errors"].append(
                        _failure_location(cleanup_exc, phase="reap_writer")
                    )
                writer_status = {
                    "tag": state["tag"],
                    "pid": None,
                    "exitcode": None,
                    "joined": None,
                    "admission_seen": state.get("admission") is not None,
                }
                try:
                    writer_status["pid"] = process.pid
                    writer_status["exitcode"] = process.exitcode
                    writer_status["joined"] = not process.is_alive()
                except BaseException as cleanup_exc:  # noqa: BLE001 - 未知状态不冒充已清理
                    result["cleanup_errors"].append(
                        _failure_location(cleanup_exc, phase="writer_cleanup_status")
                    )
                result["cleanup"].setdefault("writers", []).append(writer_status)
                if state.get("tag") == str(payload["round_index"]):
                    result["cleanup"]["writer_exitcode"] = writer_status["exitcode"]
                    result["cleanup"]["writer_joined"] = writer_status["joined"]
        # 先回收写者，再读取已经落盘的回执；诊断失败不能覆盖首个业务失败。
        try:
            result["partial_stats"] = {
                **(result.get("stats") or _stats_summary(stats)),
                "active_phase": stats.get("active_phase"),
            }
        except Exception as diagnostic_exc:  # noqa: BLE001
            result["diagnostic_errors"].append(
                _failure_location(diagnostic_exc, phase="partial_stats")
            )
        for state in writer_states:
            try:
                key = "cold_writer" if state["tag"] == "cold" else "writer"
                result[key] = _writer_report(
                    state,
                    created_start_mono=stats.get("create_started_monotonic"),
                    created_mono=stats.get("create_ended_monotonic"),
                    page_end_mono=stats.get("page_ended_monotonic"),
                    stopped_mono=(state.get("stop") or {}).get("stop_signaled_monotonic"),
                    bootstrap_window=(bootstrap_started_monotonic, bootstrap_ended_monotonic)
                    if key == "cold_writer" else None,
                )
            except Exception as diagnostic_exc:  # noqa: BLE001
                result["diagnostic_errors"].append(
                    _failure_location(diagnostic_exc, phase="writer_report")
                )
        if sampler is not None:
            try:
                summary = sampler.stop()
            except BaseException as cleanup_exc:  # noqa: BLE001 - 不能覆盖首个业务失败
                result["cleanup_errors"].append(
                    _failure_location(cleanup_exc, phase="sampler_stop")
                )
                evidence = getattr(cleanup_exc, "evidence", None)
                result["cleanup"]["sampler"] = (
                    evidence if isinstance(evidence, dict) and evidence
                    else sampler.evidence()
                )
            else:
                result.setdefault("memory", {})["sampler"] = summary
                result["cleanup"]["sampler"] = sampler.evidence()
                sampler_clean_stop = True
                sampler = None
    finally:
        bootstrap._spawn_worker = original_spawn
        _close_cold_workers()
        if database is not None:
            try:
                database.close()
                result["cleanup"]["database_closed"] = True
            except Exception as cleanup_exc:  # noqa: BLE001
                result["cleanup"]["database_closed"] = False
                result["cleanup_errors"].append(
                    _failure_location(cleanup_exc, phase="database_close")
                )
        if writer_states:
            for state in writer_states:
                process = state["process"]
                if state.get("tag") == str(payload["round_index"]):
                    if ("writer_exitcode" not in result["cleanup"]
                            or "writer_joined" not in result["cleanup"]):
                        exitcode = None
                        joined = None
                        try:
                            exitcode = process.exitcode
                            joined = not process.is_alive()
                        except BaseException as cleanup_exc:  # noqa: BLE001
                            result["cleanup_errors"].append(
                                _failure_location(cleanup_exc, phase="writer_final_status")
                            )
                        result["cleanup"].setdefault("writer_exitcode", exitcode)
                        result["cleanup"].setdefault("writer_joined", joined)
        result["cleanup"]["sampler_stopped"] = sampler_clean_stop
        if sampler is not None:
            result.setdefault("sampler_process", {}).update(sampler.identity())
            # stop 未成功也不能把自有采样进程/管道留给下一轮：有界回收，
            # 但不改写首个业务失败；sampler_stopped 保持 False 表示没有干净收尾。
            try:
                sampler.close()
            except BaseException as cleanup_exc:  # noqa: BLE001
                result["cleanup_errors"].append(
                    _failure_location(cleanup_exc, phase="sampler_close")
                )
            result["cleanup"].setdefault("sampler", sampler.evidence())
        result["cleanup"]["resources_file"] = (
            str(resources) if resources.exists() else None
        )
        _write_json(out_path, result)


def _db_family(path: Path) -> list:
    """本轮自有 DB 及其 SQLite 家族文件（-wal/-shm/-journal）。"""
    path = Path(path)
    return [path] + [Path(f"{path}{suffix}") for suffix in ("-wal", "-shm", "-journal")]


def _db_family_bytes(path: Path) -> int:
    total = 0
    for item in _db_family(path):
        try:
            if item.is_file():
                total += item.stat().st_size
        except OSError:
            continue
    return total


def _source_fingerprints() -> dict:
    """记录本轮消费的固定源码/契约文件 hash，便于跨机核对。"""
    targets = {
        "server/db.py": None,
        "server/sync/details.py": None,
        "server/sync/bootstrap.py": None,
        "server/sync/_bootstrap_worker.py": None,
        "server/sync/snapshots.py": None,
        "server/sync/service.py": None,
        "server/sync/journal.py": None,
        "server/sync/repository.py": None,
        "server/judgments/repository.py": None,
        "docs/contracts/android-sync-v1.md": None,
    }
    result = {}
    for relative in targets:
        path = ROOT / relative
        try:
            result[relative] = _file_fingerprint(path)["sha256"]
        except OSError:
            result[relative] = None
    return result


def _stats_summary(stats: dict) -> dict:
    """只保留可解释的计数/分段，不把 10 万个逐 ref 明细塞进报告。"""
    pages_by_ref = stats.get("pages_by_ref") or {}
    histogram: dict = {}
    for value in pages_by_ref.values():
        histogram[str(value)] = histogram.get(str(value), 0) + 1
    return {
        "phase": stats.get("phase"),
        "active_phase": stats.get("active_phase"),
        "high_water": stats.get("high_water"),
        "catch_up_high_water": stats.get("catch_up_high_water"),
        "snapshot_pages": stats.get("snapshot_pages"),
        "change_pages": stats.get("change_pages", 0),
        "change_groups": stats.get("change_groups", 0),
        "chunk_requests": stats.get("chunk_requests", 0),
        "detail_refs": len(pages_by_ref),
        "detail_pages_total": sum(pages_by_ref.values()),
        "detail_pages_histogram": histogram,
        "detail_pages_sample": dict(list(sorted(pages_by_ref.items()))[:5]),
        "entities": stats.get("entities"),
        "seconds": {
            key: stats.get(key)
            for key in (
                "create_seconds",
                "page_seconds",
                "writer_wait_seconds",
                "stop_wait_seconds",
                "complete_seconds",
                "change_seconds",
                "detail_seconds",
            )
        },
    }


def _qualify(report: dict, *, manifest_path: Path | None) -> dict:
    """机器资格判定：任何缺证/超预算都明确不合格，不输出默认 ok。"""
    failures: list = []

    def fail(code: str, detail) -> None:
        failures.append({"code": code, "detail": detail})

    manifest = None
    if manifest_path is None or not Path(manifest_path).exists():
        fail("manifest_missing", "资格判定需要种子 manifest 证明输入合同与条数")
    else:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        if manifest.get("recipe") != RECIPE:
            fail("recipe_version_mismatch", manifest.get("recipe"))
        contract = manifest.get("input_contract") or {}
        if not contract.get("verified"):
            fail(
                "input_contract_unverified",
                {
                    "mode": contract.get("mode"),
                    "failure_count": contract.get("failure_count"),
                    "failures": (contract.get("failures") or [])[:3],
                },
            )
        if manifest.get("limited_out"):
            fail("input_records_limited_out", manifest.get("limited_out"))
        if (manifest.get("cases") or 0) < 100000 and (manifest.get("input_contract") or {}).get("mode") == "strict":
            fail("d3_case_count_below_full", manifest.get("cases"))
        supplements = manifest.get("supplements") or {}
        if supplements.get("failed"):
            fail("nine_class_supplements_failed", supplements.get("failed"))
        if supplements.get("missing_classes"):
            fail("nine_class_missing", supplements.get("missing_classes"))
        # 两个真实导出域：个人导出与 judgment 训练包都要有真实非空文件证据。
        # 只报一个域，或只加 domain 计数字段而没实际导出，都不算完整正控。
        judgment_export = supplements.get("judgment_export") or {}
        if (
            not judgment_export.get("export_id")
            or judgment_export.get("domain") != "judgment_package"
            or not judgment_export.get("nonempty_files")
            or not judgment_export.get("nonempty_bytes")
        ):
            fail(
                "supplement_judgment_export_missing",
                {
                    "export_id": judgment_export.get("export_id"),
                    "domain": judgment_export.get("domain"),
                    "nonempty_files": judgment_export.get("nonempty_files"),
                    "nonempty_bytes": judgment_export.get("nonempty_bytes"),
                },
            )
        domain = manifest.get("domain_validation") or {}
        if domain.get("ok") is not True:
            fail("seed_domain_validation_failed", domain)
        # 七页业务 manifest：wire 冻结声明不能代替真实业务旅程。
        seven_manifest = manifest.get("seven_page_case") or {}
        business = seven_manifest.get("business_journey") or {}
        if (
            seven_manifest.get("manifest_kind") != SEVEN_PAGE_BUSINESS_MANIFEST_KIND
            or business.get("role") != "business_journey"
            or not business.get("declared")
            or not business.get("detail_ref")
            or business.get("provenance") != SEVEN_PAGE_BUSINESS_PROVENANCE
        ):
            fail(
                "seven_page_business_manifest_missing",
                {
                    "manifest_kind": seven_manifest.get("manifest_kind"),
                    "role": business.get("role"),
                    "detail_ref": business.get("detail_ref"),
                    "provenance": business.get("provenance"),
                },
            )
        # 执行期固定的 manifest hash 必须与结束时一致：基线不得被重建。
        fixed_sha = ((report.get("seven_page_manifest") or {}).get("sha256"))
        if fixed_sha:
            try:
                actual_sha = _file_fingerprint(Path(manifest_path))["sha256"]
            except OSError:
                actual_sha = None
            if actual_sha != fixed_sha:
                fail(
                    "seven_page_manifest_changed",
                    {"expected": fixed_sha, "actual": actual_sha},
                )
    rounds = report.get("rounds") or []
    ready_round_reports = [item for item in rounds if not item.get("cold")]
    # 每轮必须是独立自有库：ready 轮由预热副本复制，冷轮由旧形状备份恢复。
    seen_db: dict = {}
    for round_report in rounds:
        db_name = str(round_report.get("db") or "")
        if not db_name:
            fail("round_db_missing", round_report.get("round"))
            continue
        if db_name in seen_db:
            fail(
                "round_db_shared",
                {"rounds": [seen_db[db_name], round_report.get("round")], "db": db_name},
            )
        seen_db[db_name] = round_report.get("round")
        if round_report.get("cold") is False:
            try:
                Path(db_name).resolve().relative_to((Path(report.get("run_dir") or "")).resolve())
            except (ValueError, OSError):
                fail("round_db_outside_run_dir", {"round": round_report.get("round"), "db": db_name})
    copies = ((report.get("sources") or {}).get("copies")) or []
    if len(copies) < len(ready_round_reports) + 1:
        fail(
            "round_db_copies_missing",
            {"copies": len(copies), "expected": len(ready_round_reports) + 1},
        )
    prewarm = report.get("ready_prewarm") or {}
    if prewarm.get("ready") is not True or (
        (prewarm.get("read_model_version_after") or 0) < READ_MODEL_VERSION
    ):
        fail("ready_prewarm_failed", prewarm)
    cold_source = report.get("cold_source") or {}
    if cold_source:
        if cold_source.get("legacy_shape") is not True:
            fail(
                "cold_source_not_legacy_shape",
                {
                    "envelope_version": cold_source.get("envelope_version"),
                    "reason": "read_model_version=0 的 v7 包不是冻结旧形状",
                },
            )
        if cold_source.get("declared_checksum") != cold_source.get("recomputed_checksum"):
            fail("cold_source_checksum_mismatch", cold_source.get("backup"))
        if cold_source.get("read_model_version") not in (0, None):
            fail("cold_source_already_ready", cold_source.get("read_model_version"))
        if cold_source.get("domain_validation") != "ok":
            fail("cold_source_domain_validation_failed", cold_source.get("domain_validation"))
        if cold_source.get("integrity_check") != "ok":
            fail("cold_source_integrity_failed", cold_source.get("integrity_check"))
        if not cold_source.get("table_counts"):
            fail("cold_source_tables_missing", cold_source.get("tables"))
    if report.get("cold") is not None:
        cold = report["cold"]
        if not cold.get("effective"):
            fail("cold_bootstrap_not_effective", cold)
        elif (cold.get("seconds") or 0) > COLD_MAX_SECONDS:
            fail("cold_bootstrap_over_budget", cold.get("seconds"))
    if len(ready_round_reports) < READY_ROUNDS:
        fail(
            "ready_rounds_below_budget",
            {"rounds": len(ready_round_reports), "required": READY_ROUNDS},
        )
    for round_report in rounds:
        index = round_report.get("round")
        if not round_report.get("ok"):
            fail("round_failed", {"round": index, "errors": round_report.get("errors")})
            continue
        if not round_report.get("ready_after_bootstrap"):
            fail("round_not_ready", index)
        env = round_report.get("env") or {}
        mem_available = env.get("mem_available_before")
        if mem_available is None or mem_available < MEM_AVAILABLE_MIN_BYTES:
            fail("mem_available_below_margin", {"round": index, "bytes": mem_available})
        baseline = round_report.get("baseline") or {}
        if baseline.get("ops") != BASELINE_WRITES:
            fail("baseline_writes_incomplete", {"round": index, "ops": baseline.get("ops")})
        if baseline.get("errors"):
            fail("baseline_errors", {"round": index, "errors": baseline.get("errors")})
        writer = round_report.get("writer") or {}
        if not writer.get("ready_seen") or not writer.get("handshake"):
            fail(
                "writer_handshake_missing",
                {
                    "round": index,
                    "ready_seen": writer.get("ready_seen"),
                    "handshake": writer.get("handshake"),
                },
            )
        if not writer.get("admission"):
            # 父进程写 go 文件不等于写者已经运行（写者可能仍在 10ms 轮询里）：
            # 必须有写者自己进入 op 循环时写下的 admission 回执。
            fail(
                "writer_admission_missing",
                {
                    "round": index,
                    "admission": writer.get("admission"),
                    "admission_wait_seconds": writer.get("admission_wait_seconds"),
                },
            )
        if (writer.get("committed_ops") or 0) < MIN_WRITER_OPS:
            fail(
                "writer_committed_ops_below_budget",
                {"round": index, "committed_ops": writer.get("committed_ops")},
            )
        if (writer.get("ops") or 0) < MIN_WRITER_OPS:
            fail("writer_ops_below_budget", {"round": index, "ops": writer.get("ops")})
        if writer.get("errors"):
            fail("writer_errors", {"round": index, "errors": writer.get("errors")})
        stop = writer.get("stop") or {}
        if stop.get("exitcode") != 0:
            fail("writer_not_clean_exit", {"round": index, "stop": stop})
        writer_summary = writer.get("summary") or {}
        if writer_summary.get("exit_reason") not in ("stopped", "ops_completed"):
            fail(
                "writer_exit_reason_invalid",
                {"round": index, "exit_reason": writer_summary.get("exit_reason")},
            )
        if not writer_summary.get("vhwm") and not writer_summary.get("rwss"):
            fail("writer_memory_evidence_missing", index)
        if not writer.get("ops_between_create_and_page_end"):
            fail("writer_did_not_cover_creation_and_pagination", {"round": index})
        # 创建期覆盖必须由**操作真实起止区间**与 create 窗口的重叠证明：
        # 「写者文件已放行」或「分页期有写」都不能代替创建期 admission+重叠。
        if not writer.get("ops_overlapping_create"):
            fail(
                "writer_no_real_overlap_with_creation",
                {
                    "round": index,
                    "windows": writer.get("windows"),
                    "ops_by_phase": writer.get("ops_by_phase"),
                },
            )
        if not writer.get("first_op_after_go"):
            fail("writer_started_before_go", {"round": index})
        if writer.get("last_op_after_stop"):
            fail("writer_wrote_after_stop", {"round": index})
        stop = writer.get("stop") or {}
        if stop.get("target_ops") and (writer.get("committed_ops") or 0) < stop.get("target_ops"):
            fail(
                "writer_target_ops_not_reached",
                {"round": index, "committed": writer.get("committed_ops"), "target": stop.get("target_ops")},
            )
        if (writer.get("receipt_p95_ms") or 0) > RECEIPT_P95_MAX_MS:
            fail("writer_receipt_p95_over_budget", {"round": index, "value": writer.get("receipt_p95_ms")})
        if (writer.get("receipt_max_ms") or 0) > RECEIPT_WORST_MAX_MS:
            fail("writer_receipt_worst_over_budget", {"round": index, "value": writer.get("receipt_max_ms")})
        if (writer.get("max_write_statement_ms") or 0) > LOCK_BLOCK_MAX_MS:
            fail(
                "write_statement_upper_bound_over_budget",
                {"round": index, "value": writer.get("max_write_statement_ms")},
            )
        if (writer.get("max_write_region_ms") or 0) > LOCK_BLOCK_MAX_MS:
            fail(
                "writer_write_region_over_budget",
                {"round": index, "value": writer.get("max_write_region_ms"), "note": "含 busy 等待的上界"},
            )
        if (writer.get("max_lock_held_ms") or 0) > LOCK_BLOCK_MAX_MS:
            fail(
                "writer_rlock_region_over_budget",
                {"round": index, "value": writer.get("max_lock_held_ms")},
            )
        meter = round_report.get("meter") or {}
        if not meter.get("installed"):
            fail("metering_not_installed", index)
        # 连续写区/连续 RLock 占用才是冻结的锁区间口径：单条 SQL 最大耗时
        # 只能当上界，多个短语句连写 >250ms 必须能被发现。
        regions = meter.get("write_regions_includes_busy_wait") or {}
        if not regions.get("count"):
            fail("write_region_evidence_missing", index)
        elif (regions.get("max_ms") or 0) > LOCK_BLOCK_MAX_MS:
            fail(
                "write_region_over_budget",
                {"round": index, "value": regions.get("max_ms"), "note": "含 busy 等待的上界"},
            )
        held = meter.get("lock_held_continuous") or {}
        if (held.get("max_ms") or 0) > LOCK_BLOCK_MAX_MS:
            fail(
                "rlock_region_over_budget",
                {"round": index, "value": held.get("max_ms")},
            )
        writer_regions = (writer.get("summary") or {}).get("meter", {}).get(
            "write_regions_includes_busy_wait"
        ) or {}
        if writer and not writer_regions.get("count"):
            fail("writer_write_region_evidence_missing", index)
        reconcile = round_report.get("reconcile") or {}
        if reconcile.get("unproven_count"):
            fail("reference_unproven", {"round": index, "samples": reconcile.get("unproven")})
        classes = set(reconcile.get("classes") or [])
        missing = [name for name in NINE_CLASSES if name not in classes]
        if missing:
            fail("reconcile_missing_classes", {"round": index, "missing": missing})
        # 两域正控必须在**本轮实际对账**里出现：每域真实条数与独立内容 hash
        # 都要有，缺任一域（例如只有 personal_data）就不能当完整资格。
        domains = reconcile.get("export_domains") or {}
        for name in EXPORT_DOMAINS:
            entry = domains.get(name) if isinstance(domains, dict) else None
            count = entry.get("count") if isinstance(entry, dict) else None
            if (
                type(count) is not int
                or count < 1
                or not entry.get("content_sha256")
            ):
                fail(
                    "reconcile_export_domain_missing",
                    {
                        "round": index,
                        "domain": name,
                        "observed": sorted(domains) if isinstance(domains, dict) else domains,
                        "entry": entry,
                    },
                )
        memory = (round_report.get("memory") or {}).get("sampler") or {}
        self_status = (round_report.get("memory") or {}).get("self") or {}
        if "reducer_pid" not in (round_report.get("memory") or {}):
            fail("reducer_pid_missing", index)
        vhwm = self_status.get("VmHWM")
        if vhwm is None or vhwm > SERVICE_VMHWM_MAX_BYTES:
            fail("service_vmhwm_over_budget", {"round": index, "bytes": vhwm})
        if (memory.get("max_rss_total") or 0) > TOTAL_RSS_MAX_BYTES:
            fail("combined_rss_over_budget", {"round": index, "bytes": memory.get("max_rss_total")})
        if (memory.get("interval_seconds") or 1) > SAMPLE_INTERVAL_SECONDS:
            fail("sample_interval_over_budget", {"round": index})
        # 采样进程生命周期证据：缺项不能当 0/成功。sampler 必须与协议服务
        # 分离、有真实 stop ACK、无控制错误、退出码为 0。
        for field in ("sampler_pid", "exitcode", "raw_write_failures"):
            value = memory.get(field)
            valid = type(value) is int
            if valid and field == "sampler_pid":
                valid = value > 0
            if valid and field == "raw_write_failures":
                valid = value >= 0
            if not valid:
                fail("sampling_process_evidence_missing", {"round": index, "field": field})
        for field in ("process_alive_after_stop", "stop_ack", "reaped", "connection_closed"):
            if type(memory.get(field)) is not bool:
                fail("sampling_process_evidence_missing", {"round": index, "field": field})
        if not isinstance(memory.get("control_errors"), list):
            fail("sampling_process_evidence_missing", {"round": index, "field": "control_errors"})
        service_pid = (round_report.get("memory") or {}).get("service_pid")
        if type(service_pid) is not int or service_pid <= 0:
            fail("sampling_process_evidence_missing", {"round": index, "field": "service_pid"})
        if memory.get("stop_ack") is not True:
            fail("sampling_stop_ack_missing", {"round": index})
        if memory.get("reaped") is not True or memory.get("connection_closed") is not True:
            fail("sampling_process_cleanup_unproven", {"round": index})
        if memory.get("sampler_pid") is not None:
            if memory.get("sampler_pid") == (round_report.get("memory") or {}).get("service_pid"):
                fail(
                    "sampling_process_not_isolated",
                    {"round": index, "pid": memory.get("sampler_pid")},
                )
        if memory.get("process_alive_after_stop"):
            fail(
                "sampling_process_alive_after_stop",
                {"round": index, "pid": memory.get("sampler_pid")},
            )
        if memory.get("exitcode") is not None and memory.get("exitcode") != 0:
            fail(
                "sampling_process_exit_failed",
                {"round": index, "exitcode": memory.get("exitcode")},
            )
        if memory.get("control_errors"):
            fail(
                "sampling_control_errors",
                {"round": index, "errors": memory.get("control_errors")},
            )
        if memory.get("raw_write_failures"):
            fail(
                "sampling_raw_write_failures",
                {"round": index, "count": memory.get("raw_write_failures")},
            )
        workers = round_report.get("cold_workers", [])
        if not isinstance(workers, list) or (round_report.get("cold") and not workers):
            fail("cold_worker_evidence_missing", {"round": index})
            workers = []
        seen_workers = set()
        rss_by_pid = memory.get("max_rss_by_pid") or {}
        for worker in workers:
            if not isinstance(worker, dict):
                fail("cold_worker_evidence_missing", {"round": index})
                continue
            pid = worker.get("pid")
            if (type(pid) is not int or pid <= 0 or pid in seen_workers
                    or pid in (service_pid, memory.get("sampler_pid"))):
                fail("cold_worker_pid_invalid", {"round": index, "pid": pid})
                continue
            seen_workers.add(pid)
            for field, command in (("add_ack", "add_pid"), ("remove_ack", "remove_pid")):
                ack = worker.get(field)
                if (not isinstance(ack, dict) or ack.get("ok") is not True
                        or ack.get("kind") != "ack" or ack.get("cmd") != command
                        or type(ack.get("pid")) is not int or ack["pid"] != pid):
                    fail("cold_worker_control_unproven", {"round": index, "pid": pid, "field": field})
            if (worker.get("reaped") is not True or type(worker.get("returncode")) is not int
                    or worker["returncode"] != 0 or worker.get("pipes_closed") is not True):
                fail("cold_worker_cleanup_unproven", {"round": index, "pid": pid})
            if not isinstance(worker.get("control_errors"), list) or worker["control_errors"]:
                fail("cold_worker_control_failed", {"round": index, "pid": pid})
            rss = rss_by_pid.get(str(pid)) if isinstance(rss_by_pid, dict) else None
            if type(rss) is not int or rss <= 0:
                fail("cold_worker_rss_unobserved", {"round": index, "pid": pid})
        # 采样证据必须是「实际观察到」的：样本数/覆盖时长/最大间隔/读数失败
        # 都要过关，不能用配置值或 0 读数洗绿。
        if not memory.get("samples"):
            fail("sampling_no_samples", index)
        else:
            if (memory.get("observed_seconds") or 0) < 1.0:
                fail("sampling_coverage_too_short", {"round": index, "seconds": memory.get("observed_seconds")})
            # 原冻结预算只给 50ms 采样目标并要求报告真实观察间隔/漏峰，没有
            # 授权把 4×50ms=200ms 自动当放行线。这里只判「采样密度是否真的
            # 达到目标周期」（目标时刻调度，落后只对齐目标时刻，不累计漂移）：
            # 样本数明显少于目标周期数就按未达预算失败，并把真实间隔/overrun/
            # 漏峰原样留在报告里给 Root 判读，不另立「绝无抖动」的新口径。
            target_seconds = memory.get("observed_seconds") or 0.0
            expected_samples = int(target_seconds / SAMPLE_INTERVAL_SECONDS)
            if expected_samples > 0 and (memory.get("samples") or 0) < expected_samples:
                fail(
                    "sampling_coverage_below_target",
                    {
                        "round": index,
                        "samples": memory.get("samples"),
                        "expected_samples": expected_samples,
                        "observed_seconds": target_seconds,
                        "max_interval_ms": memory.get("max_interval_ms"),
                        "mean_interval_ms": memory.get("mean_interval_ms"),
                        "deadline_overruns": memory.get("deadline_overruns"),
                        "missed_deadlines": memory.get("missed_deadlines"),
                        "max_overrun_ms": memory.get("max_overrun_ms"),
                    },
                )
            if memory.get("read_failures"):
                fail("sampling_read_failures", {"round": index, "count": memory.get("read_failures")})
            if memory.get("disk_read_failures"):
                fail(
                    "sampling_disk_read_failures",
                    {"round": index, "count": memory.get("disk_read_failures")},
                )
            if memory.get("raw_samples") != memory.get("samples"):
                fail(
                    "sampling_raw_samples_missing",
                    {"round": index, "raw": memory.get("raw_samples"), "samples": memory.get("samples")},
                )
            if memory.get("thread_alive_after_stop"):
                fail("sampling_thread_not_stopped", index)
            if not memory.get("max_rss_total"):
                fail("sampling_rss_zero", index)
            if not memory.get("max_disk"):
                fail("sampling_disk_zero", index)
        if (memory.get("max_disk") or 0) > DISK_PEAK_MAX_BYTES:
            fail("disk_peak_over_budget", {"round": index, "bytes": memory.get("max_disk")})
        if memory.get("min_free") is None or memory["min_free"] < DISK_FREE_MIN_BYTES:
            fail("disk_free_below_margin", {"round": index, "bytes": memory.get("min_free")})
        budget_seconds = (
            COLD_MAX_SECONDS if round_report.get("cold") else ROUND_MAX_SECONDS
        )
        if round_report.get("cold"):
            if (round_report.get("round_seconds") or 0) > budget_seconds:
                fail(
                    "cold_round_over_budget",
                    {
                        "round": index,
                        "seconds": round_report.get("round_seconds"),
                        "budget": budget_seconds,
                    },
                )
            # 冷写者门槛：冷 bootstrap 期间必须有真实写回执与重叠区间，
            # 不能在 bootstrap 之后才启动写者然后声称冷期已测。
            cold_writer = round_report.get("cold_writer") or {}
            if not cold_writer:
                fail("cold_writer_missing", index)
            else:
                if not cold_writer.get("ready_seen") or not cold_writer.get("handshake"):
                    fail("cold_writer_handshake_missing", {
                        "round": index,
                        "ready_seen": cold_writer.get("ready_seen"),
                        "handshake": cold_writer.get("handshake"),
                    })
                if not cold_writer.get("admission"):
                    fail("cold_writer_admission_missing", {
                        "round": index,
                        "admission_wait_seconds": cold_writer.get("admission_wait_seconds"),
                    })
                if not cold_writer.get("committed_ops"):
                    fail("cold_writer_no_committed_ops", index)
                if cold_writer.get("errors"):
                    fail("cold_writer_errors", {"round": index, "errors": cold_writer.get("errors")})
                if not cold_writer.get("ops_overlapping_bootstrap"):
                    fail("cold_writer_no_bootstrap_overlap", {
                        "round": index,
                        "windows": cold_writer.get("windows"),
                        "ops_by_phase": cold_writer.get("ops_by_phase"),
                    })
                cold_stop = cold_writer.get("stop") or {}
                if cold_stop.get("exitcode") != 0:
                    fail("cold_writer_not_clean_exit", {"round": index, "stop": cold_stop})
                # 2026-10-19 §31：冷写者必须**持续写到父 stop**，且真实覆盖整个
                # bootstrap 窗口。原来只要求「至少一笔重叠」：300 次 5Hz 约 60s
                # 就写完退出，173.854s 的 bootstrap 末段根本没有写入也能放行。
                cold_loop = cold_writer.get("loop") or {}
                cold_coverage = cold_writer.get("coverage") or {}
                if cold_loop.get("mode") != "continuous":
                    fail("cold_writer_not_continuous", {
                        "round": index,
                        "mode": cold_loop.get("mode"),
                        "exit_reason": cold_loop.get("exit_reason"),
                    })
                else:
                    cold_exit_reason = cold_loop.get("exit_reason")
                    if cold_exit_reason == "ops_completed":
                        fail("cold_writer_ops_exhausted", {
                            "round": index,
                            "exit_reason": cold_exit_reason,
                        })
                    elif cold_exit_reason == "max_seconds_reached":
                        fail("cold_writer_max_seconds_reached", {
                            "round": index,
                            "exit_reason": cold_exit_reason,
                        })
                    elif cold_exit_reason != "stopped":
                        fail("cold_writer_abnormal_stop", {
                            "round": index,
                            "exit_reason": cold_exit_reason,
                        })
                cold_window = (cold_writer.get("windows") or {}).get("bootstrap") or []
                bootstrap_end = cold_window[1] if len(cold_window) == 2 else None
                loop_end = cold_loop.get("loop_end_monotonic")
                if not _finite_number(loop_end) or not _finite_number(bootstrap_end):
                    fail("cold_writer_loop_end_evidence_missing", {
                        "round": index,
                        "loop_end_monotonic": loop_end,
                        "bootstrap_end": bootstrap_end,
                    })
                elif float(loop_end) < float(bootstrap_end):
                    # 子进程循环在 bootstrap 终点之前就结束：冷期末段没写。
                    fail("cold_writer_loop_ended_before_bootstrap", {
                        "round": index,
                        "loop_end_monotonic": loop_end,
                        "bootstrap_end": bootstrap_end,
                    })
                if cold_coverage.get("evidence") != "ok":
                    fail("cold_writer_coverage_evidence_missing", {
                        "round": index,
                        "coverage": cold_coverage,
                    })
                else:
                    coverage_gap = cold_coverage.get("max_gap_ms")
                    if not _finite_number(coverage_gap):
                        fail("cold_writer_coverage_gap_missing", {
                            "round": index,
                            "coverage": cold_coverage,
                        })
                    elif float(coverage_gap) > COLD_COVERAGE_MAX_GAP_MS:
                        fail("cold_writer_coverage_gap_over_budget", {
                            "round": index,
                            "max_gap_ms": coverage_gap,
                            "max_gap_at": cold_coverage.get("max_gap_at"),
                            "limit_ms": COLD_COVERAGE_MAX_GAP_MS,
                            "note": "5Hz 覆盖检查的最大无写入间隙；不放宽任何时延门槛",
                        })
                for metric, limit, code in (
                    ("receipt_p95_ms", RECEIPT_P95_MAX_MS, "cold_writer_receipt_p95"),
                    ("receipt_max_ms", RECEIPT_WORST_MAX_MS, "cold_writer_receipt_worst"),
                ):
                    value = cold_writer.get(metric)
                    if not _finite_number(value) or value < 0:
                        fail(code + "_evidence_missing", {"round": index, "value": value})
                    elif value > limit:
                        fail(code + "_over_budget", {"round": index, "value": value})
                if (cold_writer.get("max_write_region_ms") or 0) > LOCK_BLOCK_MAX_MS:
                    fail("cold_writer_write_region_over_budget", {
                        "round": index,
                        "value": cold_writer.get("max_write_region_ms"),
                        "note": "含 busy 等待的上界",
                    })
                if (cold_writer.get("max_lock_held_ms") or 0) > LOCK_BLOCK_MAX_MS:
                    fail("cold_writer_rlock_region_over_budget", {
                        "round": index,
                        "value": cold_writer.get("max_lock_held_ms"),
                    })
        else:
            # ready 轮 120s 按真实 create 开始 → 核验完成（不含 bootstrap/基线），
            # 整轮墙钟仍保留在 round_seconds。
            snapshot_seconds = round_report.get("snapshot_ready_seconds")
            if snapshot_seconds is None:
                fail("snapshot_ready_seconds_missing", index)
            elif snapshot_seconds > budget_seconds:
                fail(
                    "snapshot_ready_over_budget",
                    {"round": index, "seconds": snapshot_seconds, "budget": budget_seconds},
                )
            if (round_report.get("round_seconds") or 0) < (snapshot_seconds or 0):
                fail("round_seconds_inconsistent", index)
        self_check = round_report.get("self_check")
        if self_check is None:
            fail("self_check_missing", index)
        else:
            for name in ("missing_change_detected", "half_group_detected", "resigned_body_detected"):
                if self_check.get(name) is not True:
                    fail("self_check_not_discriminating", {"round": index, "check": name,
                                                           "value": self_check.get(name)})
            if not self_check.get("ok"):
                fail("self_check_failed", {"round": index})
        seven = round_report.get("seven_page_case") or {}
        if not seven.get("verified"):
            fail("seven_page_case_unverified", seven.get("reason"))
        elif seven.get("role") != "business_journey":
            # wire 冻结声明只证协议形状，不能当作业务七页验收。
            fail("seven_page_case_not_business_journey", seven.get("role"))
        if seven.get("role") == "business_journey":
            wire_fixture = round_report.get("seven_page_wire_fixture")
            if (
                not isinstance(wire_fixture, dict)
                or wire_fixture.get("declared_matches_frozen") is not True
            ):
                fail("seven_page_wire_fixture_changed", wire_fixture)
        cleanup = round_report.get("cleanup") or {}
        if cleanup.get("database_closed") is not True:
            fail("round_database_not_closed", index)
        if round_report.get("writer") and cleanup.get("writer_joined") is not True:
            fail("round_writer_not_joined", index)
    if not any(item.get("cold") for item in rounds):
        # 冻结轮数要求「一次真实 legacy 冷 bootstrap」；没要求 cold 就不能算完成。
        fail("cold_bootstrap_missing", "资格轮必须包含一次冷 bootstrap")
    ok = not failures
    return {"ok": ok, "failures": failures, "checked": len(failures) == 0}


def _copy_database(source: Path, target: Path, report: dict) -> dict:
    """用标准库 sqlite3 一致备份把合法源库复制成**新的自有库**（不覆盖已有文件）。

    每轮一个自有 DB：保留源库与预热库，不让 3 个 PID 在同一个累积库上跑。
    """
    if target.exists():
        raise Mismatch(f"自有库已存在，拒绝覆盖：{target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    handle = sqlite3.connect(str(source))
    try:
        out = sqlite3.connect(str(target))
        try:
            handle.backup(out)
            out.commit()
        finally:
            out.close()
    finally:
        handle.close()
    meta = {
        "source": str(source),
        "target": str(target),
        "source_bytes": sum(
            item.stat().st_size for item in _db_family(source) if item.exists()
        ),
        "target_bytes": _db_family_bytes(target),
    }
    report.setdefault("sources", {}).setdefault("copies", []).append(meta)
    return meta


def _prewarm_ready(path: Path) -> dict:
    """预热库：在自己的独立副本上做一次真实基线（单独计时，不是轮次）。

    它只用于让 ready 轮从「已 ready 的库」起步；冷 bootstrap 仍必须来自真实
    旧形状备份恢复的库，不能用这个预热库冒充。
    """
    database = Database(path)
    try:
        before = database._conn.execute(
            "SELECT read_model_version, published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()
        started = time.monotonic()
        model = SyncRepository(database).ensure_read_model()
        after = database._conn.execute(
            "SELECT read_model_version, published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()
        return {
            "db": str(path),
            "pid": os.getpid(),
            "role": "ready_prewarm_not_a_round",
            "seconds": round(time.monotonic() - started, 3),
            "ready": bool(model["ready"]),
            "read_model_version_before": (
                int(before["read_model_version"]) if before is not None else None
            ),
            "read_model_version_after": (
                int(after["read_model_version"]) if after is not None else None
            ),
            "published_seq_after": (
                int(after["published_seq"]) if after is not None else None
            ),
        }
    finally:
        database.close()


class _PrepareProcessError(RuntimeError):
    """准备阶段进程边界失败（超时/退出码/回执缺失），不是影像不一致。

    失败已经在 ``prepare.json`` 落盘生命周期与子进程错误；调用方不得回落到
    在编排父进程里重做准备，否则受测进程又会继承准备阶段内存。
    """


def _peak_rss_bytes() -> int | None:
    """本进程峰值 RSS（Linux ``ru_maxrss`` 单位 KiB）；缺能力时回 None。"""
    try:
        import resource

        return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) * 1024
    except (ImportError, OSError, ValueError, AttributeError):
        return None


def _prepare_child(payload: dict) -> None:
    """准备阶段子进程：冷备份恢复 + ready 预热基线，只写小 JSON 回执。

    备份 JSON、恢复后的数据库对象、``ensure_read_model`` 的读模型都在本进程
    分配，随后随进程退出释放。父进程只读回执，不持有这些对象，也不会把
    SQLite 句柄/准备阶段内存带进之后 fork 的受测服务、采样与 writer。
    """
    receipt_path = Path(payload["receipt_path"])
    receipt: dict = {
        "ok": False,
        "pid": os.getpid(),
        "started_at": _now_iso(),
        "finished_at": None,
        "seconds": None,
        "errors": [],
        "cold_source": None,
        "ready_prewarm": None,
        "copies": [],
        "python": sys.version.split()[0],
        "peak_rss_bytes": None,
        "targets": {},
    }
    started = time.monotonic()
    exitcode = 0
    try:
        # 只收集小 JSON 元数据；真正的业务对象不跨进程序列化。
        report: dict = {"sources": {"copies": []}}
        cold_backup = payload.get("cold_backup")
        if cold_backup:
            _prepare_cold_db(
                Path(cold_backup), Path(payload["cold_target"]), report
            )
            receipt["cold_source"] = report.get("cold_source")
        _copy_database(
            Path(payload["source_db"]), Path(payload["warm_base"]), report
        )
        receipt["ready_prewarm"] = _prewarm_ready(Path(payload["warm_base"]))
        receipt["copies"] = list(report["sources"]["copies"])
        receipt["ok"] = True
    except BaseException as exc:  # noqa: BLE001 - 真实失败必须由父进程判定
        receipt["errors"].append(f"{type(exc).__name__}: {exc}"[:400])
        exitcode = 1
    finally:
        receipt["seconds"] = round(time.monotonic() - started, 3)
        receipt["finished_at"] = _now_iso()
        receipt["peak_rss_bytes"] = _peak_rss_bytes()
        receipt["targets"] = {
            "cold": (
                bool(payload.get("cold_target"))
                and Path(payload["cold_target"]).exists()
            ),
            "warm_base": Path(payload["warm_base"]).exists(),
        }
        _write_json(receipt_path, receipt)
        if exitcode:
            sys.exit(exitcode)


def _prepare_isolated(*, source_db: Path, warm_base: Path,
                      cold_backup: Path | None = None,
                      cold_target: Path | None = None,
                      evidence_dir: Path, context=None,
                      timeout: float = PREPARE_CHILD_TIMEOUT_SECONDS,
                      exit_timeout: float = PREPARE_EXIT_TIMEOUT_SECONDS) -> dict:
    """在独立子进程里完成准备阶段，编排父进程只合并小 JSON 回执。

    复用现有 ``fork`` 上下文（与采样进程一致）：子进程目标/参数来自真实模块，
    不需要 spawn 的重新导入，故不改变 importlib 加载方式、CLI 与测试用法。
    等待有界：超时先 terminate、仍未退出再 kill，记录 exitcode/reaped；任何
    失败都抛 ``_PrepareProcessError`` 并把证据写进 ``prepare.json``，绝不回落
    到父进程内重做（那会把准备阶段对象带进受测进程）。
    """
    context = context if context is not None else multiprocessing.get_context("fork")
    evidence_dir = Path(evidence_dir)
    evidence_dir.mkdir(parents=True, exist_ok=True)
    receipt_path = evidence_dir / PREPARE_CHILD_RECEIPT_NAME
    evidence_path = evidence_dir / PREPARE_RECEIPT_NAME
    if receipt_path.exists() or evidence_path.exists():
        raise Mismatch(f"准备阶段回执已存在，拒绝覆盖：{evidence_path}")
    payload = {
        "source_db": str(source_db),
        "warm_base": str(warm_base),
        "cold_backup": str(cold_backup) if cold_backup is not None else None,
        "cold_target": str(cold_target) if cold_target is not None else None,
        "receipt_path": str(receipt_path),
    }
    process = context.Process(
        target=_prepare_child,
        args=(payload,),
        name=f"pensieve-prepare-{os.getpid()}",
    )
    started_at = _now_iso()
    before = _self_memory()
    started = time.monotonic()
    try:
        process.start()
    except BaseException:
        # fork 没成功就没有自有进程要回收；失败仍要留下明确证据。
        _write_json(
            evidence_path,
            {
                "ok": False,
                "error": "prepare_process_start_failed",
                "lifecycle": {
                    "prepare_pid": None,
                    "orchestrator_pid": os.getpid(),
                    "started_at": started_at,
                    "reaped": True,
                },
                "child": None,
            },
        )
        raise _PrepareProcessError("prepare_process_start_failed")
    wait_error: BaseException | None = None
    try:
        process.join(timeout=max(0.0, float(timeout)))
    except BaseException as exc:
        wait_error = exc
    timed_out = wait_error is None and process.is_alive()
    terminated = False
    killed = False
    # An interrupted wait still owns the child; finish cleanup before re-raising.
    for action in ("terminate", "kill"):
        if not process.is_alive():
            break
        if action == "terminate":
            terminated = True
        else:
            killed = True
        try:
            getattr(process, action)()
            process.join(timeout=max(0.0, float(exit_timeout)))
        except BaseException as exc:
            if wait_error is None:
                wait_error = exc
    reaped = not process.is_alive()
    after = _self_memory()
    lifecycle = {
        "prepare_pid": process.pid,
        "orchestrator_pid": os.getpid(),
        "started_at": started_at,
        "seconds": round(time.monotonic() - started, 3),
        "timeout_seconds": float(timeout),
        "timed_out": timed_out,
        "terminated": terminated,
        "killed": killed,
        "exitcode": process.exitcode,
        "reaped": reaped,
        "process_alive_after": not reaped,
        # 准备阶段内存单报：子进程峰值与编排父进程当时的 RSS/VmHWM 都记录；
        # 不从受测进程 RSS 里减任何估计值。
        "orchestrator_rss_before_bytes": before.get("VmRSS"),
        "orchestrator_rss_after_bytes": after.get("VmRSS"),
        "orchestrator_vmhwm_bytes": after.get("VmHWM"),
        "cold_db_exists": bool(cold_target is not None and Path(cold_target).exists()),
        "warm_base_exists": Path(warm_base).exists(),
    }
    child_receipt: dict | None = None
    if receipt_path.is_file():
        try:
            child_receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            child_receipt = {
                "ok": False,
                "errors": [f"prepare_receipt_unreadable:{type(exc).__name__}"],
            }
    evidence = {"ok": False, "lifecycle": lifecycle, "child": child_receipt}
    failure: str | None = None
    if wait_error is not None:
        failure = f"prepare_process_wait_failed:{type(wait_error).__name__}"
    elif timed_out:
        failure = "prepare_process_timeout"
    elif not reaped:
        failure = "prepare_process_not_reaped"
    elif process.exitcode != 0:
        failure = f"prepare_process_exit_failed:{process.exitcode}"
    elif not isinstance(child_receipt, dict):
        failure = "prepare_receipt_missing"
    elif not child_receipt.get("ok"):
        failure = "prepare_receipt_failed"
    if failure is not None:
        evidence["error"] = failure
        evidence["child_errors"] = list(
            (child_receipt or {}).get("errors") or []
        ) if isinstance(child_receipt, dict) else []
        try:
            _write_json(evidence_path, evidence)
        finally:
            if wait_error is not None:
                raise wait_error
        raise _PrepareProcessError(
            f"{failure} (prepare_pid={lifecycle['prepare_pid']}, "
            f"exitcode={lifecycle['exitcode']}, reaped={lifecycle['reaped']}, "
            f"timed_out={timed_out})"
        )
    evidence["ok"] = True
    _write_json(evidence_path, evidence)
    return {
        "lifecycle": lifecycle,
        "child": child_receipt,
        "cold_source": child_receipt.get("cold_source"),
        "ready_prewarm": child_receipt.get("ready_prewarm"),
        "copies": list(child_receipt.get("copies") or []),
    }


def run_d3(*, db_path: Path, run_dir: Path, writer_ops: int = 0,
           writer_hz: float = WRITER_HZ, baseline_writes: int = 0,
           ready_rounds: int = 1, self_check: bool = False, cold: bool = False,
           cold_from_backup: Path | None = None, manifest_path: Path | None = None,
           seven_page_ref: str | None = None, evidence_dir_must_be_new: bool = True) -> dict:
    """D3 轮次编排：冷 bootstrap + N 个 ready 新服务进程轮 + 独立完整对账。

    ``writer_ops``/``baseline_writes`` 由调用方按冻结预算给足（Root 用 300/100）；
    库内冒烟调用可以给 0，此时 ``qualification`` 会明确不合格。

    每轮都用**独立自有库 + 新 PID**：源库先一致复制成预热副本并完成一次基线，
    然后每个 ready 轮再从预热副本复制一份自己的库；冷轮从真实旧形状备份恢复
    到自己的库。源库与备份保持不动，也不删除读模型行假装冷库。

    冷备份解析/恢复与预热基线在**独立准备子进程**完成（小 JSON 回执，编排父
    进程只合并字段）；该进程退出后，受测服务/采样/writer 不会继承准备阶段
    内存与 SQLite 句柄。准备失败/超时明确报错并回收自有进程，不回落到父进程。
    """
    run_dir = Path(run_dir)
    if evidence_dir_must_be_new and run_dir.exists():
        leftovers = [
            name
            for name in (
                "samples.jsonl",
                "report.json",
                PREPARE_RECEIPT_NAME,
                PREPARE_CHILD_RECEIPT_NAME,
            )
            if (run_dir / name).exists()
        ]
        rounds = list(run_dir.glob("round-*.json"))
        writers = list(run_dir.glob("writer-*.jsonl"))
        if leftovers or rounds or writers:
            raise Mismatch(
                f"evidence 目录已有旧样本，拒绝 append/复用：{run_dir}"
            )
    run_dir.mkdir(parents=True, exist_ok=True)
    # SQLite 临时文件必须落进本轮自有证据目录，否则磁盘峰值会漏掉它们。
    tmp_dir = run_dir / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    os.environ["SQLITE_TMPDIR"] = str(tmp_dir)
    os.environ["TMPDIR"] = str(tmp_dir)
    db_root = run_dir / "db"
    db_root.mkdir(parents=True, exist_ok=True)
    report: dict = {
        "recipe": RECIPE,
        "db": str(db_path),
        "started_at": _now_iso(),
        "tool_sha256": _file_fingerprint(Path(__file__))["sha256"],
        "run_dir": str(run_dir),
        "rounds": [],
        "self_check": None,
        "cold": None,
        "sources": {"seed": str(db_path), "copies": []},
        "env": {
            "python": sys.version.split()[0],
            "cpu_count": os.cpu_count(),
            "mem_available_before": _mem_available(),
            "free_before": _disk_free(run_dir),
            "tmpdir": str(tmp_dir),
            "db_root": str(db_root),
        },
        "budget": {
            "ready_rounds": READY_ROUNDS,
            "min_writer_ops": MIN_WRITER_OPS,
            "writer_hz": WRITER_HZ,
            "baseline_writes": BASELINE_WRITES,
            "round_max_seconds": ROUND_MAX_SECONDS,
            "cold_max_seconds": COLD_MAX_SECONDS,
            "service_vmhwm_max": SERVICE_VMHWM_MAX_BYTES,
            "combined_rss_max": TOTAL_RSS_MAX_BYTES,
            "disk_peak_max": DISK_PEAK_MAX_BYTES,
            "disk_free_min": DISK_FREE_MIN_BYTES,
            "sample_interval_seconds": SAMPLE_INTERVAL_SECONDS,
            "write_statement_upper_bound_ms": LOCK_BLOCK_MAX_MS,
            "receipt_p95_ms": RECEIPT_P95_MAX_MS,
            "receipt_worst_ms": RECEIPT_WORST_MAX_MS,
        },
    }
    source_db = Path(db_path)
    if not source_db.is_file():
        raise Mismatch(f"源库不存在，无法复制出每轮自有库：{source_db}")
    # 七页业务 manifest：期望来自 seed 时冻结的业务行 canonical 字节。run 开始时
    # 固定文件 hash、逐轮复核，期间不得重建基线；同一 ref/manifest 传给所有
    # 冷/ready 副本。没有业务 manifest（旧 seed/显式无 manifest）时保留原冻结
    # wire 语义，不冒充业务可达。
    seven_page_manifest: Path | None = None
    seven_page_manifest_sha256: str | None = None
    seven_page_precheck: dict | None = None
    seven_page_source = Path(manifest_path) if manifest_path is not None else None
    if seven_page_source is None:
        sibling = source_db.parent / "manifest.json"
        if sibling.is_file():
            seven_page_source = sibling
    if (
        seven_page_source is not None
        and seven_page_source.is_file()
        and _seven_page_manifest_kind(seven_page_source) == SEVEN_PAGE_BUSINESS_MANIFEST_KIND
    ):
        seven_page_manifest = seven_page_source
        seven_page_manifest_sha256 = _file_fingerprint(seven_page_source)["sha256"]
        seven_page_precheck = _seven_page_business_block(
            seven_page_source,
            seven_page_ref,
            expected_manifest_sha256=seven_page_manifest_sha256,
        )
        if seven_page_precheck.get("reason") == "seven_page_ref_mismatch":
            # 显式 ref 与 manifest 冻结的 ref 不一致是配置错误：不跑完一轮才报。
            raise Mismatch(
                "显式 --seven-page-ref 与 seed manifest 冻结的 detail_ref 不一致："
                f"{seven_page_ref} != "
                f"{(seven_page_precheck.get('identity') or {}).get('detail_ref')}"
            )
    report["seven_page_manifest"] = {
        "path": str(seven_page_manifest) if seven_page_manifest is not None else None,
        "sha256": seven_page_manifest_sha256,
        "requested_ref": seven_page_ref,
        "resolved_ref": (
            seven_page_precheck.get("detail_ref")
            if seven_page_precheck is not None
            else seven_page_ref
        ),
        "declared": (
            seven_page_precheck.get("declared")
            if seven_page_precheck is not None
            else None
        ),
    }
    # run_dir 之外的源库/备份文件也要进磁盘计量（不递归共享父目录）。
    extra_files: list[Path] = [
        item for item in _db_family(source_db) if item.exists()
    ]
    if cold_from_backup is not None and Path(cold_from_backup).is_file():
        extra_files.append(Path(cold_from_backup))
    # 准备阶段（旧备份解析/恢复 + 预热基线）在**独立子进程**完成：编排父进程
    # 不持有备份 JSON/数据库对象，随后 fork 的服务、采样与 writer 就不会继承
    # 准备阶段内存与 SQLite 句柄。失败一律显式报错，不回落到父进程重做。
    ctx = multiprocessing.get_context("fork")
    cold_db: Path | None = None
    cold_backup_path: Path | None = None
    if cold:
        if cold_from_backup is None:
            report["cold"] = {
                "effective": False,
                "reason": "cold_from_backup_missing",
                "seconds": None,
            }
        else:
            cold_backup_path = Path(cold_from_backup)
            cold_db = db_root / "cold.db"
    warm_base = db_root / "warm-base.db"
    prepared = _prepare_isolated(
        source_db=source_db,
        warm_base=warm_base,
        cold_backup=cold_backup_path,
        cold_target=cold_db,
        evidence_dir=run_dir,
        context=ctx,
    )
    child_prepare = prepared["child"] or {}
    report["prepare_process"] = dict(prepared["lifecycle"])
    report["prepare_process"].update(
        {
            "child_pid": child_prepare.get("pid"),
            "child_seconds": child_prepare.get("seconds"),
            "child_peak_rss_bytes": child_prepare.get("peak_rss_bytes"),
            "receipt": PREPARE_CHILD_RECEIPT_NAME,
            "evidence": PREPARE_RECEIPT_NAME,
        }
    )
    if prepared["cold_source"] is not None:
        report["cold_source"] = prepared["cold_source"]
    report["ready_prewarm"] = prepared["ready_prewarm"]
    report["sources"]["copies"].extend(prepared["copies"])
    # 调用方没给 manifest 时，真实种子已在其旁边写下同一个 recipe 的 manifest：
    # 它记录的「接受时的条目绑定」是唯一可证的 item_ref 来源，不能靠业务版本推定。
    # 只用于 hint 读取，不改变资格判定输入（manifest_path 仍按调用方给的值）。
    hints_path = manifest_path
    if hints_path is None:
        sibling = source_db.parent / "manifest.json"
        if sibling.is_file():
            hints_path = sibling
    report["hints_source"] = str(hints_path) if hints_path is not None else None
    specs: list[bool] = ([True] if cold_db is not None else []) + [
        False
    ] * max(1, int(ready_rounds))
    for index, is_cold in enumerate(specs):
        if is_cold:
            round_db = cold_db
        else:
            round_db = db_root / f"round-{index}.db"
            _copy_database(warm_base, round_db, report)
        payload = _round_payload(
            db_path=round_db,
            run_dir=run_dir,
            round_index=index,
            writer_ops=writer_ops,
            writer_hz=writer_hz,
            baseline_writes=baseline_writes,
            self_check=self_check,
            hints_path=hints_path,
            seven_page_ref=seven_page_ref,
            seven_page_manifest=seven_page_manifest,
            seven_page_manifest_sha256=seven_page_manifest_sha256,
            cold=is_cold,
            extra_files=extra_files,
        )
        child = ctx.Process(target=_round_child, args=(payload,))
        child.start()
        child.join()
        out_path = run_dir / f"round-{index}.json"
        if not out_path.exists():
            round_report = {
                "round": index,
                "ok": False,
                "errors": [f"round_report_missing (exitcode={child.exitcode})"],
            }
        else:
            round_report = json.loads(out_path.read_text(encoding="utf-8"))
            round_report["exitcode"] = child.exitcode
            if child.exitcode != 0 and round_report.get("ok"):
                round_report["ok"] = False
                round_report["errors"].append(f"child_exitcode={child.exitcode}")
        report["rounds"].append(round_report)
        if is_cold:
            report["cold"] = round_report.get("cold_bootstrap") or {
                "effective": False,
                "reason": "cold_round_failed",
                "errors": round_report.get("errors"),
            }
        if round_report.get("self_check") is not None:
            report["self_check"] = round_report["self_check"]
    report["finished_at"] = _now_iso()
    report["disk"] = {
        "run_dir_bytes": _dir_bytes(run_dir),
        "free_after": _disk_free(run_dir),
    }
    report["memory_after"] = _self_memory()
    report["qualification"] = _qualify(report, manifest_path=manifest_path)
    report["ok"] = bool(report["qualification"]["ok"])
    _write_json(run_dir / "report.json", report)
    return report


def _prepare_cold_db(backup_path: Path, target: Path, report: dict) -> Path:
    """从真实 legacy 形状备份恢复出一个新的自有库，并记录真实版本/条数/校验。

    恢复本身走生产 ``restore_backup``（会按备份版本做真实的 envelope/行校验与
    迁移）；这里额外记录 envelope version/schema/checksum、实际恢复后的条数、
    integrity 与领域引用校验，并且要求它是 **旧形状**（version≤6，优先 v6）：
    read_model_version=0 的 v7 包不是冻结的旧形状，不能冒充冷源。
    """
    if target.exists():
        raise Mismatch(f"冷 bootstrap 目标库已存在，拒绝覆盖：{target}")
    backup = json.loads(backup_path.read_text(encoding="utf-8"))
    from server.backup import (
        TABLES,
        V2_TABLES,
        V3_TABLES,
        V4_TABLES,
        V5_TABLES,
        V6_TABLES,
        checksum,
        validate_references,
    )

    version = backup.get("version")
    table_sets = {
        2: (*V2_TABLES, "records"),
        3: V3_TABLES,
        4: V4_TABLES,
        5: V5_TABLES,
        6: V6_TABLES,
        7: TABLES,
    }
    tables = table_sets.get(version)
    source: dict = {
        "backup": str(backup_path),
        "fingerprint": _file_fingerprint(backup_path),
        "envelope_version": version,
        "envelope_schema_version": backup.get("schema_version"),
        "declared_checksum": backup.get("checksum"),
        "recomputed_checksum": checksum(
            {key: value for key, value in backup.items() if key != "checksum"}
        ),
        "tables": list(tables) if tables else None,
        "table_counts": {
            name: len(backup[name]) for name in tables or () if isinstance(backup.get(name), list)
        },
        "legacy_shape": bool(type(version) is int and version <= 6),
    }
    report["cold_source"] = source
    database = Database(target)
    try:
        restored = database.restore_backup(backup)
        source["restored"] = restored
        meta = database._conn.execute(
            "SELECT read_model_version, published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()
        source["read_model_version"] = (
            int(meta["read_model_version"]) if meta is not None else None
        )
        source["published_seq"] = int(meta["published_seq"]) if meta is not None else None
        source["integrity_check"] = database._conn.execute("PRAGMA integrity_check").fetchone()[0]
        source["actual_table_counts"] = {
            row["name"]: int(
                database._conn.execute(f'SELECT COUNT(*) FROM "{row["name"]}"').fetchone()[0]
            )
            for row in database._conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        }
        try:
            validate_references(database)
            source["domain_validation"] = "ok"
        except Exception as exc:  # noqa: BLE001 - 真实失败进报告，不伪造通过
            source["domain_validation"] = f"{type(exc).__name__}: {exc}"[:400]
        source["database_bytes"] = _db_family_bytes(target)
        source["verified_at"] = _now_iso()
    finally:
        database.close()
    return target


# 迁移 7 才加入的持久列：导出冻结 v6 shape 时不能写进旧包（恢复时由真实的
# v7 默认值补齐，见 server/backup.py 的 SYNC_V7_DEFAULTS）。
V7_ADDED_COLUMNS = {
    "sync_metadata": ("read_model_version", "published_seq", "cursor_floor", "ready_at"),
    "sync_entity_registry": ("tombstone_json",),
}
# 迁移 11 才加入的草稿来源列：v6/v7 冻结包都不能带；v7 包恢复时由
# server/backup.py 的 V8_DEFAULTS 补 NULL（旧来源未知）。
V8_ADDED_COLUMNS = {
    "diary_drafts": ("accepted_spans_json",),
}


def _verify_cold_backup(backup_path: Path, workdir: Path) -> dict:
    """把刚导出的备份真实恢复到一个临时自有库并核验，然后删除该临时库。"""
    from server.backup import validate_references

    backup = json.loads(backup_path.read_text(encoding="utf-8"))
    target = workdir / f".cold-verify-{os.getpid()}-{int(time.time() * 1000)}.db"
    result: dict = {"target": str(target)}
    try:
        database = Database(target)
        try:
            database.restore_backup(backup)
            meta = database._conn.execute(
                "SELECT read_model_version, published_seq FROM sync_metadata WHERE id=1"
            ).fetchone()
            result["read_model_version"] = (
                int(meta["read_model_version"]) if meta is not None else None
            )
            result["published_seq"] = int(meta["published_seq"]) if meta is not None else None
            result["integrity_check"] = database._conn.execute(
                "PRAGMA integrity_check"
            ).fetchone()[0]
            try:
                validate_references(database)
                result["domain_validation"] = "ok"
            except Exception as exc:  # noqa: BLE001
                result["domain_validation"] = f"{type(exc).__name__}: {exc}"[:400]
        finally:
            database.close()
        result["restored"] = True
    finally:
        for item in _db_family(target):
            try:
                item.unlink(missing_ok=True)
            except OSError:
                pass
        result["cleanup_ok"] = not target.exists()
    return result


def cold_prepare(*, db_path: Path, out_path: Path, shape: str = "v6",
                 verify: bool = True) -> dict:
    """把尚未 ready 的合法种子库导出为**明确旧形状**的真实备份 JSON。

    ``shape='v6'``（默认、优先）：按迁移 6 冻结的 ``V6_TABLES`` 与列集合导出，
    version/schema_version=6，checksum 用真实 ``server.backup.checksum`` 重算；
    迁移 7/11 才有的列不写进旧包。``shape='v7'`` 冻结迁移 7 的表集与列形状
    （version/schema_version=7，不带迁移 11 的草稿来源列），只作对照
    （v7 包不算冻结旧形状冷源）。

    导出后（``verify``）立即把同一份 JSON 真实恢复到临时自有库，核 integrity、
    领域引用与 read_model_version，并记录实际 version/schema/checksum/条数。
    """
    if shape not in ("v6", "v7"):
        raise SeedError(f"未知冷源 shape：{shape!r}")
    database = Database(db_path)
    try:
        meta = database._conn.execute(
            "SELECT read_model_version, published_seq FROM sync_metadata WHERE id=1"
        ).fetchone()
        if meta is None:
            raise SeedError("种子库缺少 sync_metadata，无法作为 legacy 形状来源")
        if int(meta["read_model_version"] or 0) >= READ_MODEL_VERSION:
            raise SeedError(
                "该库已经 ready（read_model_version>=1），不能冒充冷 bootstrap 来源"
            )
        backup = database.full_backup()
    finally:
        database.close()
    if shape == "v6":
        from server.backup import V6_TABLES, checksum

        payload: dict = {
            "format": backup["format"],
            "version": 6,
            "schema_version": 6,
            "created_at": backup["created_at"],
            "editorDraft": None,
        }
        for table in V6_TABLES:
            drop = tuple(V7_ADDED_COLUMNS.get(table, ())) + tuple(
                V8_ADDED_COLUMNS.get(table, ())
            )
            payload[table] = [
                {key: value for key, value in row.items() if key not in drop}
                for row in backup[table]
            ]
        payload["checksum"] = checksum(payload)
        dropped = {
            table: list(columns)
            for table, columns in V7_ADDED_COLUMNS.items()
            if table in V6_TABLES
        }
        dropped_v8 = {
            table: list(columns)
            for table, columns in V8_ADDED_COLUMNS.items()
            if table in V6_TABLES
        }
    else:
        # 冻结 v7 形状：同表集，但不写迁移 11 才加入的列。
        from server.backup import V7_TABLES, checksum as backup_checksum

        payload = {
            "format": backup["format"],
            "version": 7,
            "schema_version": 7,
            "created_at": backup["created_at"],
            "editorDraft": None,
        }
        for table in V7_TABLES:
            drop = tuple(V8_ADDED_COLUMNS.get(table, ()))
            payload[table] = [
                {key: value for key, value in row.items() if key not in drop}
                for row in backup[table]
            ]
        payload["checksum"] = backup_checksum(payload)
        dropped = {}
        dropped_v8 = {
            table: list(columns)
            for table, columns in V8_ADDED_COLUMNS.items()
            if table in V7_TABLES
        }
    _write_json(out_path, payload)
    result = {
        "out": str(out_path),
        "shape": shape,
        "fingerprint": _file_fingerprint(out_path),
        "envelope_version": payload["version"],
        "envelope_schema_version": payload.get("schema_version"),
        "checksum": payload["checksum"],
        "tables": sorted(
            key
            for key, value in payload.items()
            if isinstance(value, list)
        ),
        "table_counts": {
            key: len(value) for key, value in payload.items() if isinstance(value, list)
        },
        "dropped_v7_columns": dropped,
        "dropped_v8_columns": dropped_v8,
        "read_model_version": int(meta["read_model_version"] or 0),
        "published_seq": int(meta["published_seq"] or 0),
        "legacy_shape": payload["version"] <= 6,
    }
    if verify:
        result["verification"] = _verify_cold_backup(Path(out_path), Path(out_path).parent)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="T14 D3 专用执行入口（合成数据）")
    sub = parser.add_subparsers(dest="command", required=True)

    seed = sub.add_parser("seed", help="按 d3-unconfirmed-v2 适配 D3 输入到真实业务库")
    seed.add_argument("--fixtures", type=Path, required=True)
    seed.add_argument("--db", type=Path, required=True)
    seed.add_argument("--manifest", type=Path, required=True)
    seed.add_argument("--limit", type=int, default=None)
    seed.add_argument("--quiet", action="store_true")

    run = sub.add_parser("run", help="冷 bootstrap + ready 轮 + 快照/H2/增量/详情/独立对账")
    run.add_argument("--db", type=Path, required=True)
    run.add_argument("--run-dir", type=Path, required=True)
    run.add_argument("--manifest", type=Path, default=None)
    run.add_argument("--writer-ops", type=int, default=MIN_WRITER_OPS)
    run.add_argument("--writer-hz", type=float, default=WRITER_HZ)
    run.add_argument("--baseline-writes", type=int, default=BASELINE_WRITES)
    run.add_argument("--ready-rounds", type=int, default=READY_ROUNDS)
    run.add_argument("--cold", action="store_true")
    run.add_argument("--cold-from-backup", type=Path, default=None)
    run.add_argument("--self-check", action="store_true")
    run.add_argument(
        "--seven-page-ref",
        type=str,
        default=None,
        help=(
            "七页业务案例的固定 detail ref；给了业务 seed manifest 时必须与"
            "manifest 冻结值一致，否则明确失败"
        ),
    )
    run.add_argument("--allow-mismatch", action="store_true")

    cold = sub.add_parser(
        "cold-prepare",
        help="按冻结旧备份 shape 导出尚未 ready 的种子库，供冷 bootstrap 使用",
    )
    cold.add_argument("--db", type=Path, required=True)
    cold.add_argument("--out", type=Path, required=True)
    cold.add_argument(
        "--shape",
        choices=("v6", "v7"),
        default="v6",
        help="导出 shape：v6（默认、冻结旧形状）或 v7（仅对照，不算旧形状冷源）",
    )
    cold.add_argument(
        "--no-verify",
        action="store_true",
        help="跳过导出后的真实恢复验证（默认会恢复到临时库核 integrity/领域引用）",
    )

    args = parser.parse_args(argv)
    if args.command == "seed":
        summary = seed_d3(
            fixtures=args.fixtures,
            db_path=args.db,
            manifest_path=args.manifest,
            limit=args.limit,
            quiet=args.quiet,
            verify_input_contract=True,
            strict_supplements=True,
        )
        if args.limit is not None:
            print(json.dumps({"limited_out": summary["limited_out"]}, ensure_ascii=False))
        return 0
    if args.command == "cold-prepare":
        print(
            json.dumps(
                cold_prepare(
                    db_path=args.db,
                    out_path=args.out,
                    shape=args.shape,
                    verify=not args.no_verify,
                ),
                ensure_ascii=False,
            )
        )
        return 0
    try:
        report = run_d3(
            db_path=args.db,
            run_dir=args.run_dir,
            writer_ops=args.writer_ops,
            writer_hz=args.writer_hz,
            baseline_writes=args.baseline_writes,
            ready_rounds=args.ready_rounds,
            cold=args.cold,
            cold_from_backup=args.cold_from_backup,
            manifest_path=args.manifest,
            self_check=args.self_check,
            seven_page_ref=args.seven_page_ref,
        )
    except (Mismatch, _PrepareProcessError) as exc:
        # 失败轮也必须留下完整报告；``--allow-mismatch`` 只用于诊断，永不返回成功。
        # 准备阶段失败的生命周期/子进程错误已由 ``prepare.json`` 落盘；这里只区分
        # 失败来源，不把进程边界失败写成数据不一致。
        failure_code = (
            "prepare_process_failed"
            if isinstance(exc, _PrepareProcessError)
            else "mismatch"
        )
        report = {
            "ok": False,
            "error": str(exc),
            "started_at": _now_iso(),
            "finished_at": _now_iso(),
            "prepare_evidence": (
                PREPARE_RECEIPT_NAME
                if isinstance(exc, _PrepareProcessError)
                else None
            ),
            "qualification": {
                "ok": False,
                "failures": [{"code": failure_code, "detail": str(exc)}],
            },
        }
        _write_json(Path(args.run_dir) / "report.json", report)
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 3 if args.allow_mismatch else 2
    print(
        json.dumps(
            {
                "ok": report["ok"],
                "report": str(Path(args.run_dir) / "report.json"),
                "qualification": report["qualification"],
            },
            ensure_ascii=False,
        )
    )
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
