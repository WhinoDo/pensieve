"""Phase 1 parity gap-fill verification tests:
1. 2D geometric TeX math SVG layout (`crates/pensieve-io/src/svg_math.rs` + `svg.rs`)
2. Ultra-fast fail-open hook dispatcher (`pensieve-cli hook`)
3. Idempotent atomic MCP installer (`pensieve-cli install-mcp`)
"""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

import psutil
import pytest

from tools import pensieve_hook
from tools import pensieve_parallel_worker as worker
from tools.pensieve_lite_store import LiteBoardStore

ROOT = Path(__file__).resolve().parents[1]
ISOLATED_TARGET_DIR = Path(
    os.environ.get("CARGO_TARGET_DIR") or (ROOT / "target")
)
SVG_NS = "{http://www.w3.org/2000/svg}"


def _scrubbed_base_env() -> dict[str, str]:
    return {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PENSIEVE_", "PLUGIN_"))
        and k != "ANTIGRAVITY_IS_SUBAGENT"
    }


def _is_valid_cli(path: Path) -> bool:
    if not path.is_file() or not os.access(path, os.X_OK):
        return False
    try:
        proc = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=_scrubbed_base_env(),
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and proc.stdout.strip().startswith("pensieve-cli ")


def _latest_rust_src_mtime() -> float:
    latest = 0.0
    for root_file in (ROOT / "Cargo.toml", ROOT / "Cargo.lock"):
        if root_file.is_file():
            latest = max(latest, root_file.stat().st_mtime)
    for dirpath, _, filenames in os.walk(ROOT / "crates"):
        for fname in filenames:
            if fname == "Cargo.toml" or fname.endswith(".rs"):
                latest = max(latest, (Path(dirpath) / fname).stat().st_mtime)
    return latest


@pytest.fixture(scope="module")
def cli_bin() -> Path:
    exe_name = "pensieve-cli.exe" if os.name == "nt" else "pensieve-cli"
    explicit = os.environ.get("PENSIEVE_CLI_BIN", "").strip()
    if explicit:
        explicit_path = Path(explicit).expanduser()
        assert _is_valid_cli(explicit_path), f"Invalid PENSIEVE_CLI_BIN: {explicit_path}"
        return explicit_path

    latest_mtime = _latest_rust_src_mtime()
    for profile in ("debug", "release"):
        cand = ISOLATED_TARGET_DIR / profile / exe_name
        if cand.is_file() and cand.stat().st_mtime >= latest_mtime and _is_valid_cli(cand):
            return cand

    path_entries = [
        str(Path.home() / ".cargo" / "bin"),
        "/opt/homebrew/bin",
        os.environ.get("PATH", ""),
    ]
    cargo_env = {
        **_scrubbed_base_env(),
        "PATH": os.pathsep.join(entry for entry in path_entries if entry),
        "CARGO_TARGET_DIR": str(ISOLATED_TARGET_DIR),
    }
    proc = subprocess.run(
        ["cargo", "build", "-p", "pensieve-cli"],
        cwd=str(ROOT),
        env=cargo_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
    )
    assert proc.returncode == 0, f"cargo build -p pensieve-cli failed:\n{proc.stderr}"
    built = ISOLATED_TARGET_DIR / "debug" / exe_name
    assert _is_valid_cli(built), f"Built binary invalid: {built}"
    return built


def _isolated_env(tmp_path: Path) -> dict[str, str]:
    data_dir = tmp_path / "plugin-data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return {
        **_scrubbed_base_env(),
        "PENSIEVE_AGENT_TOKEN": "",
        "PENSIEVE_API_URL": "",
        "PENSIEVE_ENDPOINT_FILE": str(tmp_path / "nonexistent-endpoint.json"),
        "PENSIEVE_PLUGIN_DATA": str(data_dir),
        "PLUGIN_DATA": str(data_dir),
        "PENSIEVE_LITE_REGISTRY_PATH": str(tmp_path / "lite-stores.json"),
        "PENSIEVE_HOOK_DISABLE_SPAWN": "1",
        "PENSIEVE_PYTHON": sys.executable,
    }


def _collect_texts_with_coords(elem: ET.Element) -> list[tuple[str, float, float]]:
    out: list[tuple[str, float, float]] = []
    for t in elem.iter(f"{SVG_NS}text"):
        txt = "".join(t.itertext())
        x = float(t.attrib.get("x", "0"))
        y = float(t.attrib.get("y", "0"))
        out.append((txt, x, y))
    return out


def test_2d_tex_svg_layout_fractions_radicals_limits_matrices_and_deep_brace_safety(
    cli_bin: Path,
    tmp_path: Path,
) -> None:
    env = _isolated_env(tmp_path)
    data_dir = tmp_path / "plugin-data"

    deep_braces = ("{" * 150) + 'x < "1" & y' + ("}" * 150)
    ops = [
        {
            "op": "upsert_node",
            "id": "m_quad",
            "kind": "formula",
            "tag": "求根公式",
            "label": "一元二次方程求根公式",
            "latex": r"\frac{-b \pm \sqrt{b^2-4ac}}{2a}",
            "parent_id": None,
        },
        {
            "op": "upsert_node",
            "id": "m_sum",
            "kind": "formula",
            "tag": "级数求和",
            "label": "平方和上下限堆叠排版",
            "latex": r"\sum_{k=1}^{n} k^2",
            "parent_id": "m_quad",
        },
        {
            "op": "upsert_node",
            "id": "m_mat",
            "kind": "formula",
            "tag": "矩阵变换",
            "label": "二维矩阵单元格坐标排布",
            "latex": r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}",
            "parent_id": "m_quad",
        },
        {
            "op": "upsert_node",
            "id": "m_styles",
            "kind": "formula",
            "tag": "算子修饰",
            "label": "伸缩括号与重音字体样式",
            "latex": r"\left\{ \mathbf{W} \in \mathbb{R}^{d} \middle| \hat{y} \le \epsilon \right\}",
            "parent_id": "m_quad",
        },
        {
            "op": "upsert_node",
            "id": "m_deep",
            "kind": "fact",
            "tag": "深度护栏",
            "label": "150 层嵌套花括号安全降级与属性转义",
            "latex": deep_braces,
            "parent_id": "m_quad",
        },
    ]

    create_proc = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(data_dir),
            "open-board",
            "--board-id",
            "board-math-svg-test",
            "--title",
            "2D TeX 矢量公式验收",
            "--ops",
            json.dumps(ops, ensure_ascii=False),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert create_proc.returncode == 0, create_proc.stderr

    svg_file = tmp_path / "math-board.svg"
    export_proc = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(data_dir),
            "export-board",
            "board-math-svg-test",
            "--format",
            "svg",
            "-o",
            str(svg_file),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert export_proc.returncode == 0, export_proc.stderr
    svg_text = svg_file.read_text(encoding="utf-8")

    # 1) Must parse cleanly as strict XML 1.0 (verifies escape_xml & escape_xml_attr)
    root = ET.fromstring(svg_text)
    assert root.tag == f"{SVG_NS}svg"

    math_groups: dict[str, ET.Element] = {}
    for g in root.iter(f"{SVG_NS}g"):
        if "ps-math" in g.attrib.get("class", "").split():
            dl = g.attrib.get("data-latex", "")
            assert g.attrib.get("aria-label") == dl
            expr = g.find(f"{SVG_NS}g[@class='math-expr']")
            assert expr is not None, "Each ps-math block must wrap a <g class='math-expr'> box"
            math_groups[dl] = expr

    assert len(math_groups) == 5

    # 2) Quadratic formula: fraction <line> bar + <path> radical + 2D vertical num/den split
    quad_expr = math_groups[r"\frac{-b \pm \sqrt{b^2-4ac}}{2a}"]
    lines = list(quad_expr.iter(f"{SVG_NS}line"))
    assert len(lines) >= 1, "Expected horizontal <line> fraction bar"
    frac_bar = lines[0]
    bar_y = float(frac_bar.attrib["y1"])
    assert abs(bar_y - float(frac_bar.attrib["y2"])) < 1e-3
    assert float(frac_bar.attrib["x2"]) - float(frac_bar.attrib["x1"]) > 25.0

    paths = list(quad_expr.iter(f"{SVG_NS}path"))
    assert any("H " in p.attrib.get("d", "") and "L " in p.attrib.get("d", "") for p in paths), (
        "Expected <path> radical sign with vinculum overbar"
    )
    quad_texts = _collect_texts_with_coords(quad_expr)
    pm_y = next(y for txt, _, y in quad_texts if txt == "±")
    den_two_ys = [y for txt, _, y in quad_texts if txt == "2"]
    assert pm_y < bar_y, "Numerator ± must sit above fraction bar"
    assert any(y > bar_y for y in den_two_ys), "Denominator 2a must sit below fraction bar"

    # 3) Display-mode summation: upper limit n above ∑, lower limit k=1 below ∑
    sum_expr = math_groups[r"\sum_{k=1}^{n} k^2"]
    sum_texts = _collect_texts_with_coords(sum_expr)
    sum_sym_x, sum_sym_y = next((x, y) for txt, x, y in sum_texts if txt == "∑")
    lim_n_x, lim_n_y = next((x, y) for txt, x, y in sum_texts if txt == "n")
    lim_1_y = next(y for txt, _, y in sum_texts if txt == "1")
    assert lim_n_y < sum_sym_y < lim_1_y, "Display limits must stack vertically above and below ∑"
    assert abs(lim_n_x - sum_sym_x) < 12.0

    # 4) Matrix \begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}: 2x2 distinct cell coordinates + stretchy parens
    mat_expr = math_groups[r"\begin{pmatrix} 1 & 2 \\ 3 & 4 \end{pmatrix}"]
    mat_paths = list(mat_expr.iter(f"{SVG_NS}path"))
    assert len(mat_paths) >= 2, "Expected stretchy left and right parenthesis <path> elements"
    mat_coords = {txt: (x, y) for txt, x, y in _collect_texts_with_coords(mat_expr) if txt in {"1", "2", "3", "4"}}
    assert set(mat_coords.keys()) == {"1", "2", "3", "4"}
    assert mat_coords["1"][0] < mat_coords["2"][0]
    assert mat_coords["3"][0] < mat_coords["4"][0]
    assert abs(mat_coords["1"][0] - mat_coords["3"][0]) < 1.5
    assert abs(mat_coords["2"][0] - mat_coords["4"][0]) < 1.5
    assert abs(mat_coords["1"][1] - mat_coords["2"][1]) < 0.5
    assert abs(mat_coords["3"][1] - mat_coords["4"][1]) < 0.5
    assert mat_coords["3"][1] > mat_coords["1"][1] + 8.0

    # 5) 150-deep nested braces + special XML chars rendered safely without raw unescaped quotes/<
    deep_keys = [k for k in math_groups if 'x < "1" & y' in k]
    assert len(deep_keys) == 1
    assert '&lt; &quot;1&quot; &amp; y' in svg_text


def test_2d_tex_svg_comprehensive_constructs_and_token_limit_fallback(
    cli_bin: Path,
    tmp_path: Path,
) -> None:
    """Covers dfrac/tfrac, nth-root, big ops, all matrix envs, accents/styles, and >2048 token cap."""
    env = _isolated_env(tmp_path)
    data_dir = tmp_path / "plugin-data"

    many_tokens = " + ".join(["x_i"] * 1200)
    ops = [
        {
            "op": "upsert_node",
            "id": "c_ops",
            "kind": "formula",
            "tag": "积分极限",
            "label": "大算子与三次根式",
            "latex": r"\lim_{x \to 0} \dfrac{\sin x}{x} = \oint_C \sqrt[3]{z}\,dz + \bigcup_{i=1}^n A_i \cap \bigcap_{j=1}^m B_j",
            "parent_id": None,
        },
        {
            "op": "upsert_node",
            "id": "c_envs",
            "kind": "formula",
            "tag": "分段矩阵",
            "label": "cases 与 vmatrix/bmatrix/array 环境",
            "latex": r"f(x) = \begin{cases} \tfrac{1}{2} & x \ge 0 \\ 0 & x < 0 \end{cases}, \quad \begin{vmatrix} a & b \\ c & d \end{vmatrix}",
            "parent_id": "c_ops",
        },
        {
            "op": "upsert_node",
            "id": "c_acc",
            "kind": "formula",
            "tag": "重音样式",
            "label": "重音符号与字体族映射",
            "latex": r"\overline{AB} + \underline{CD} + \bar{x} + \tilde{y} + \vec{v} + \dot{q} + \ddot{q} + \mathrm{Tr}(\mathcal{H}) + \operatorname{softmax}(\mathit{z}) + \text{常量}",
            "parent_id": "c_ops",
        },
        {
            "op": "upsert_node",
            "id": "c_tokcap",
            "kind": "formula",
            "tag": "词法上限",
            "label": "超 2048 Token 安全降级",
            "latex": many_tokens,
            "parent_id": "c_ops",
        },
    ]

    open_res = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(data_dir),
            "open-board",
            "--board-id",
            "board-math-all",
            "--ops",
            json.dumps(ops, ensure_ascii=False),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert open_res.returncode == 0, open_res.stderr

    svg_out = tmp_path / "all-constructs.svg"
    exp_res = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(data_dir),
            "export-board",
            "board-math-all",
            "--format",
            "svg",
            "-o",
            str(svg_out),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert exp_res.returncode == 0, exp_res.stderr
    svg_txt = svg_out.read_text(encoding="utf-8")
    root = ET.fromstring(svg_txt)
    assert root.tag == f"{SVG_NS}svg"
    plain_text = "".join(root.itertext())
    for expected_sym in ("lim", "∮", "⋃", "⋂", "ℋ", "softmax", "常量"):
        assert expected_sym in plain_text
    assert len(list(root.iter(f"{SVG_NS}circle"))) >= 3, "Expected <circle> accents for dot/ddot"

    # Explicitly verify c_tokcap SVG fallback / bounded rendering
    ps_math_groups = [
        g for g in root.iter(f"{SVG_NS}g") if "ps-math" in g.attrib.get("class", "").split()
    ]
    assert len(ps_math_groups) == 4, "All 4 formula cards (including c_tokcap) must emit ps-math groups"
    tokcap_groups = [
        g for g in ps_math_groups if g.attrib.get("data-latex", "").startswith("x_i + x_i")
    ]
    assert len(tokcap_groups) == 1, "Expected c_tokcap ps-math group in exported SVG"
    tokcap_g = tokcap_groups[0]
    tokcap_latex = tokcap_g.attrib["data-latex"]
    assert 0 < len(tokcap_latex) <= 600, "c_tokcap data-latex must be safely bounded by MAX_LATEX_CHARS"
    assert tokcap_g.attrib.get("aria-label") == tokcap_latex
    tokcap_expr = tokcap_g.find(f"{SVG_NS}g[@class='math-expr']")
    assert tokcap_expr is not None
    tokcap_texts = _collect_texts_with_coords(tokcap_expr)
    assert len(tokcap_texts) > 0, "c_tokcap fallback/bounded math box must render visible SVG text"


def _run_hook(
    cli_bin: Path,
    data_dir: Path,
    stdin_payload: str | dict[str, object],
    env: dict[str, str],
) -> tuple[subprocess.CompletedProcess[str], float]:
    raw_in = (
        stdin_payload
        if isinstance(stdin_payload, str)
        else json.dumps(stdin_payload, ensure_ascii=False)
    )
    t0 = time.perf_counter()
    proc = subprocess.run(
        [str(cli_bin), "hook", "--data-dir", str(data_dir)],
        input=raw_in,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=5,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return proc, elapsed_ms


def test_cli_hook_lifecycle_dedup_throttle_fail_open_and_latency(
    cli_bin: Path,
    tmp_path: Path,
) -> None:
    env = _isolated_env(tmp_path)
    data_dir = tmp_path / "plugin-data"
    conv_id = "conv-phase1-gapfill-hook-001"
    expected_bid = worker.deterministic_session_board_id(conv_id)

    # 0) Trivial input in smart/auto mode skips creating a board
    proc_triv, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-trivial-skip",
            "invocationNum": 0,
            "lastUserInput": "好的",
        },
        env,
    )
    assert proc_triv.returncode == 0
    assert json.loads(proc_triv.stdout) == {"injectSteps": [], "terminationBehavior": ""}
    assert not worker.session_state_path(data_dir, "conv-trivial-skip").exists()

    # 1) PreInvocation turn 1 (invocationNum=0) injects [Pensieve 伴随画板已就绪]
    ws_root = str(tmp_path / "workspace")
    proc_t1, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "<USER_REQUEST>\n帮我分析为什么并行写 SQLite 会丢卡并给出修复方案\n</USER_REQUEST>",
            "workspacePaths": [ws_root],
        },
        env,
    )
    assert proc_t1.returncode == 0
    out_t1 = json.loads(proc_t1.stdout)
    assert set(out_t1.keys()) == {"injectSteps", "terminationBehavior"}
    assert len(out_t1["injectSteps"]) == 1
    msg_t1 = out_t1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[Pensieve 伴随画板已就绪]" in msg_t1
    assert expected_bid in msg_t1
    assert ws_root in msg_t1

    # Verify session state file schema matches Python worker's load_session_state
    state_t1 = worker.load_session_state(data_dir, conv_id)
    assert state_t1["board_id"] == expected_bid
    assert state_t1["use_desktop"] is False
    assert state_t1["workspace_root"] == ws_root
    assert state_t1["pane_opened"] is True
    assert state_t1["transcript_byte_offset"] == 0
    assert state_t1["last_step_index"] == -1
    assert float(state_t1["last_worker_trigger_epoch"]) > 0.0

    # 2) PreInvocation invocationNum=2 fast skip + wall-clock latency verification
    latencies_ms: list[float] = []
    for _ in range(3):
        proc_skip, dt_ms = _run_hook(
            cli_bin,
            data_dir,
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_id,
                "invocationNum": 2,
                "lastUserInput": "继续",
            },
            env,
        )
        assert proc_skip.returncode == 0
        assert json.loads(proc_skip.stdout) == {"injectSteps": [], "terminationBehavior": ""}
        latencies_ms.append(dt_ms)
    assert min(latencies_ms) < 50.0, f"Hook fast-skip subprocess latency too slow: {latencies_ms}ms"

    # 3) Mutate board in plugin-boards.db -> PreInvocation turn 2 injects [Pensieve 画板同步更新]
    with closing(LiteBoardStore(data_dir / "plugin-boards.db")) as store:
        store.push_cards(
            board_id=expected_bid,
            ops=[
                {
                    "op": "upsert_node",
                    "id": "p_root",
                    "kind": "issue",
                    "tag": "核心议题",
                    "label": "分析并行写 SQLite 丢卡根因与三方合并策略",
                    "parent_id": None,
                }
            ],
        )

    proc_t2, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "按右边画板继续改代码",
        },
        env,
    )
    assert proc_t2.returncode == 0
    out_t2 = json.loads(proc_t2.stdout)
    assert len(out_t2["injectSteps"]) == 1
    msg_t2 = out_t2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[Pensieve 画板同步更新]" in msg_t2
    assert "分析并行写 SQLite 丢卡根因与三方合并策略" in msg_t2
    assert "[Pensieve 伴随画板已就绪]" not in msg_t2

    # Repeat turn without board mutation -> revision deduplicated (empty injectSteps)
    proc_t2_dup, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "继续",
        },
        env,
    )
    assert json.loads(proc_t2_dup.stdout) == {"injectSteps": [], "terminationBehavior": ""}

    # Mutate board with >560 char outline -> confirms MAX_INJECT_OUTLINE_CHARS truncation
    with closing(LiteBoardStore(data_dir / "plugin-boards.db")) as store:
        long_ops = [
            {
                "op": "upsert_node",
                "id": f"n_long_{i}",
                "kind": "fact",
                "tag": f"线索{i}",
                "label": f"长文本大纲截断边界测试条目编号 {i} 验证五百六十字符封顶不破坏多字节编码",
                "parent_id": "p_root",
            }
            for i in range(16)
        ]
        store.push_cards(board_id=expected_bid, ops=long_ops)

    proc_trunc, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "查看最新大纲",
        },
        env,
    )
    msg_trunc = json.loads(proc_trunc.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "...(已截断，完整图谱可调 pensieve_read_board)" in msg_trunc

    # 4) PostToolUse: pensieve_open_board skip, 4.0s throttle, and non-empty error bypass
    epoch_before = float(worker.load_session_state(data_dir, conv_id)["last_worker_trigger_epoch"])

    proc_self_tool, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PostToolUse",
            "conversationId": conv_id,
            "toolCall": {"name": "pensieve_open_board"},
            "error": "ignored for pensieve_ self-call",
        },
        env,
    )
    assert json.loads(proc_self_tool.stdout) == {}
    assert float(worker.load_session_state(data_dir, conv_id)["last_worker_trigger_epoch"]) == epoch_before

    # Within 4.0s window without error -> throttled
    proc_throttled, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PostToolUse",
            "conversationId": conv_id,
            "toolCall": {"name": "run_command"},
            "error": "",
        },
        env,
    )
    assert json.loads(proc_throttled.stdout) == {}
    assert float(worker.load_session_state(data_dir, conv_id)["last_worker_trigger_epoch"]) == epoch_before

    # Within 4.0s window WITH non-empty error -> bypasses throttle!
    time.sleep(0.01)
    proc_err_bypass, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PostToolUse",
            "conversationId": conv_id,
            "toolCall": {"name": "run_command"},
            "error": "Command exited with code 1",
        },
        env,
    )
    assert json.loads(proc_err_bypass.stdout) == {}
    epoch_after_err = float(worker.load_session_state(data_dir, conv_id)["last_worker_trigger_epoch"])
    assert epoch_after_err > epoch_before

    # Backdate last_worker_trigger_epoch by 5.0s -> non-error PostToolUse passes throttle
    worker.update_session_state(
        data_dir,
        conv_id,
        lambda cur: {**cur, "last_worker_trigger_epoch": epoch_after_err - 5.0},
    )
    proc_unthrottled, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PostToolUse",
            "conversationId": conv_id,
            "toolCall": {"name": "edit_file"},
            "transcriptPath": str(tmp_path / "t.jsonl"),
        },
        env,
    )
    assert json.loads(proc_unthrottled.stdout) == {}
    st_after_edit = worker.load_session_state(data_dir, conv_id)
    assert float(st_after_edit["last_worker_trigger_epoch"]) >= epoch_after_err
    assert st_after_edit["transcript_path"] == str(tmp_path / "t.jsonl")

    # 5) Stop event returns {"decision": "stop"}
    proc_stop, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "Stop",
            "conversationId": conv_id,
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
        },
        env,
    )
    assert proc_stop.returncode == 0
    assert json.loads(proc_stop.stdout) == {"decision": "stop"}

    # 6) Malformed & oversized stdin fail-open (never panics, always exits 0)
    oversized_stop = '{"hookEventName": "Stop", "pad": "' + ("a" * (4 * 1024 * 1024 + 1024)) + '"}'
    oversized_other = '{"hookEventName": "PreInvocation", "pad": "' + ("a" * (4 * 1024 * 1024 + 1024)) + '"}'
    for bad_in, expected_out in [
        ("{malformed-json", {}),
        ("", {}),
        ("[1, 2, 3]", {}),
        ('{"hookEventName": "Stop", "broken": ', {"decision": "stop"}),
        (oversized_stop, {"decision": "stop"}),
        (oversized_other, {}),
    ]:
        bad_proc, _ = _run_hook(cli_bin, data_dir, bad_in, env)
        assert bad_proc.returncode == 0
        assert json.loads(bad_proc.stdout) == expected_out

    # 7) PENSIEVE_PARALLEL_BOARD=off & parallel_config.json mode resolution
    env_off = {**env, "PENSIEVE_PARALLEL_BOARD": "off"}
    proc_off_pre, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-off-mode",
            "invocationNum": 0,
            "lastUserInput": "为什么 SQLite 并发写会报 locked？",
        },
        env_off,
    )
    assert json.loads(proc_off_pre.stdout) == {}
    proc_off_stop, _ = _run_hook(
        cli_bin,
        data_dir,
        {"hookEventName": "Stop", "conversationId": "conv-off-mode"},
        env_off,
    )
    assert json.loads(proc_off_stop.stdout) == {"decision": "stop"}

    # parallel_config.json {"mode": "always"} starts board even on short input "好的"
    (data_dir / "parallel_config.json").write_text(
        json.dumps({"mode": "always"}), encoding="utf-8"
    )
    proc_always, _ = _run_hook(
        cli_bin,
        data_dir,
        {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-always-cfg",
            "invocationNum": 0,
            "lastUserInput": "好的",
        },
        env,
    )
    assert len(json.loads(proc_always.stdout)["injectSteps"]) == 1


def test_cli_hook_desktop_fast_probe_and_detached_worker_spawn(
    cli_bin: Path,
    tmp_path: Path,
) -> None:
    import http.server
    import threading

    state_holder: dict[str, object] = {
        "rev": "2026-12-30T00:00:01Z:ckpt-1",
        "outline": "- [核心议题] `p_root` 桌面端快速探针大纲",
    }

    class _FastDesktopHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            body = json.dumps({"ok": True, "board": {"board_id": "board-desktop-live-01"}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            body = json.dumps(
                {
                    "ok": True,
                    "board": {
                        "board_id": "board-desktop-live-01",
                        "revision_token": state_holder["rev"],
                    },
                    "outline_markdown": state_holder["outline"],
                },
                ensure_ascii=False,
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = http.server.HTTPServer(("127.0.0.1", 0), _FastDesktopHandler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()
    try:
        ep_file = tmp_path / "agent-endpoint.json"
        ep_file.write_text(
            json.dumps({"host": "127.0.0.1", "port": port, "pid": os.getpid()}),
            encoding="utf-8",
        )
        desk_data = tmp_path / "desk-data"
        desk_env = {
            **_isolated_env(tmp_path),
            "PENSIEVE_AGENT_TOKEN": "psv_fast_probe_tok",
            "PENSIEVE_ENDPOINT_FILE": str(ep_file),
        }
        p1, _ = _run_hook(
            cli_bin,
            desk_data,
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-desk-probe",
                "invocationNum": 0,
                "lastUserInput": "排查桌面端 API 同步延迟",
            },
            desk_env,
        )
        msg1 = json.loads(p1.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "board-desktop-live-01" in msg1
        assert worker.load_session_state(desk_data, "conv-desk-probe")["use_desktop"] is True

        p2, _ = _run_hook(
            cli_bin,
            desk_data,
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-desk-probe",
                "invocationNum": 0,
                "lastUserInput": "继续",
            },
            desk_env,
        )
        msg2 = json.loads(p2.stdout)["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "桌面端快速探针大纲" in msg2
    finally:
        httpd.shutdown()
        httpd.server_close()

    # Detached background worker spawn verification (PENSIEVE_HOOK_DISABLE_SPAWN=0, offline Tier 3)
    spawn_data = tmp_path / "spawn-data"
    pid_log = tmp_path / "spawned-worker-pids.txt"
    spawn_env = {
        **_isolated_env(tmp_path),
        "PENSIEVE_HOOK_DISABLE_SPAWN": "0",
        "PENSIEVE_PARALLEL_DISABLE_LOCAL_PROBE": "1",
    }
    if os.name != "nt":
        py_shim = tmp_path / "tracked_python_shim.py"
        py_shim.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            f"with open({str(pid_log)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(f'{os.getpid()}\\n')\n"
            f"os.execv({sys.executable!r}, [{sys.executable!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        py_shim.chmod(0o755)
        spawn_env["PENSIEVE_PYTHON"] = str(py_shim)

    conv_spawn = "conv-detached-spawn-01"
    bid_spawn = worker.deterministic_session_board_id(conv_spawn)
    try:
        p_spawn, _ = _run_hook(
            cli_bin,
            spawn_data,
            {
                "hookEventName": "PreInvocation",
                "conversationId": conv_spawn,
                "invocationNum": 0,
                "lastUserInput": "为什么 SQLite 并发写会出现 database is locked？",
            },
            spawn_env,
        )
        assert p_spawn.returncode == 0
        deadline = time.monotonic() + 8.0
        found_root = False
        while time.monotonic() < deadline:
            db_file = spawn_data / "plugin-boards.db"
            if db_file.is_file():
                with closing(LiteBoardStore(db_file)) as st:
                    b = st.get_board(bid_spawn)
                    if b and any(n.get("id") == "p_root" for n in b["graph"]["nodes"]):
                        found_root = True
                        break
            time.sleep(0.05)
        assert found_root, "Detached background python3 worker should populate Stage 1 p_root card"
    finally:
        tracked_pids: set[int] = set()
        if pid_log.is_file():
            for line in pid_log.read_text(encoding="utf-8").splitlines():
                if line.strip().isdigit():
                    tracked_pids.add(int(line.strip()))
        spawn_data_str = str(spawn_data)
        for proc_info in psutil.process_iter(["pid", "cmdline"]):
            try:
                cmdline = proc_info.info.get("cmdline") or []
                if any(spawn_data_str in arg for arg in cmdline):
                    tracked_pids.add(proc_info.info["pid"])
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue

        live_procs: list[psutil.Process] = []
        for pid in tracked_pids:
            if pid == os.getpid():
                continue
            try:
                live_procs.append(psutil.Process(pid))
            except psutil.NoSuchProcess:
                continue

        if live_procs:
            _, still_alive = psutil.wait_procs(live_procs, timeout=2.0)
            for alive in still_alive:
                if os.name != "nt":
                    try:
                        pgid = os.getpgid(alive.pid)
                        if pgid == alive.pid and pgid != os.getpgrp():
                            os.killpg(pgid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                try:
                    alive.terminate()
                except psutil.NoSuchProcess:
                    pass
            if still_alive:
                _, stubborn = psutil.wait_procs(still_alive, timeout=2.0)
                for proc_left in stubborn:
                    if os.name != "nt":
                        try:
                            pgid = os.getpgid(proc_left.pid)
                            if pgid == proc_left.pid and pgid != os.getpgrp():
                                os.killpg(pgid, signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
                    try:
                        proc_left.kill()
                    except psutil.NoSuchProcess:
                        pass
                psutil.wait_procs(stubborn, timeout=2.0)


def test_cli_hook_differential_parity_against_python_hook(
    cli_bin: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Side-by-side differential test comparing `pensieve-cli hook` JSON output directly against
    `tools/pensieve_hook.py::handle_hook_event` across the full lifecycle.
    """
    for key in list(os.environ.keys()):
        if key.startswith(("PENSIEVE_", "PLUGIN_")) or key == "ANTIGRAVITY_IS_SUBAGENT":
            monkeypatch.delenv(key, raising=False)

    rs_dir = tmp_path / "diff-rs-data"
    py_dir = tmp_path / "diff-py-data"
    rs_dir.mkdir(parents=True, exist_ok=True)
    py_dir.mkdir(parents=True, exist_ok=True)

    no_ep = str(tmp_path / "no-endpoint.json")
    reg_file = str(tmp_path / "diff-lite-stores.json")
    monkeypatch.setenv("PENSIEVE_AGENT_TOKEN", "")
    monkeypatch.setenv("PENSIEVE_API_URL", "")
    monkeypatch.setenv("PENSIEVE_ENDPOINT_FILE", no_ep)
    monkeypatch.setenv("PENSIEVE_LITE_REGISTRY_PATH", reg_file)
    monkeypatch.setenv("PENSIEVE_HOOK_DISABLE_SPAWN", "1")

    base_env = {
        **_scrubbed_base_env(),
        "PENSIEVE_AGENT_TOKEN": "",
        "PENSIEVE_API_URL": "",
        "PENSIEVE_ENDPOINT_FILE": no_ep,
        "PENSIEVE_LITE_REGISTRY_PATH": reg_file,
        "PENSIEVE_HOOK_DISABLE_SPAWN": "1",
        "PENSIEVE_PYTHON": sys.executable,
    }

    def compare_event(payload: dict[str, object], extra_env: dict[str, str] | None = None) -> dict:
        run_env = {**base_env, **(extra_env or {})}
        with monkeypatch.context() as mp:
            for k, v in (extra_env or {}).items():
                mp.setenv(k, v)
            py_out = pensieve_hook.handle_hook_event(dict(payload), data_dir=py_dir)
        proc, _ = _run_hook(cli_bin, rs_dir, payload, run_env)
        assert proc.returncode == 0, proc.stderr
        rs_out = json.loads(proc.stdout)
        assert rs_out == py_out, f"Hook mismatch for {payload!r}:\nRS={rs_out!r}\nPY={py_out!r}"
        return rs_out

    conv_id = "conv-differential-hook-parity-01"
    expected_bid = worker.deterministic_session_board_id(conv_id)
    ws_path = str(tmp_path / "diff-workspace")

    # 1) Unknown / empty / fast-skip / trivial events
    assert compare_event({}) == {}
    assert compare_event({"hookEventName": "UnknownLifecycleEvent"}) == {}
    assert compare_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 3,
            "lastUserInput": "排查并发问题",
        }
    ) == {"injectSteps": [], "terminationBehavior": ""}
    assert compare_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-diff-trivial",
            "invocationNum": 0,
            "lastUserInput": "收到",
        }
    ) == {"injectSteps": [], "terminationBehavior": ""}

    # 2) Turn 1 PreInvocation initialization
    t1 = compare_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "<USER_REQUEST>\n为什么 SQLite 并发写会出现锁冲突？请分析方案\n</USER_REQUEST>",
            "workspacePaths": [ws_path],
        }
    )
    assert len(t1["injectSteps"]) == 1

    # 3) Seed identical SQLite DB into both rs_dir and py_dir -> Turn 2 outline injection & Turn 3 dedup
    with closing(LiteBoardStore(py_dir / "plugin-boards.db")) as st:
        st.push_cards(
            board_id=expected_bid,
            ops=[
                {
                    "op": "upsert_node",
                    "id": "p_root",
                    "kind": "issue",
                    "tag": "核心议题",
                    "dev_status": "investigating",
                    "label": "分析 SQLite 写锁竞争与连接池收敛策略",
                    "parent_id": None,
                },
                *[
                    {
                        "op": "upsert_node",
                        "id": f"n_sub_{idx}",
                        "kind": "fact",
                        "tag": f"证据{idx}",
                        "label": f"长文本大纲差分对齐测试条目编号 {idx} 验证五百六十字符截断与格式一致",
                        "parent_id": "p_root",
                    }
                    for idx in range(14)
                ],
            ],
        )
    shutil.copy2(py_dir / "plugin-boards.db", rs_dir / "plugin-boards.db")

    t2 = compare_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "继续按右侧大纲推进",
        }
    )
    assert len(t2["injectSteps"]) == 1
    assert "...(已截断，完整图谱可调 pensieve_read_board)" in (
        t2["injectSteps"][0]["systemMessage"]["systemMessage"]
    )

    t3 = compare_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": conv_id,
            "invocationNum": 0,
            "lastUserInput": "继续",
        }
    )
    assert t3 == {"injectSteps": [], "terminationBehavior": ""}

    # 4) PostToolUse self-call skip, throttle skip, and error bypass
    assert compare_event(
        {
            "hookEventName": "PostToolUse",
            "conversationId": conv_id,
            "toolCall": {"name": "pensieve_open_board"},
        }
    ) == {}
    assert compare_event(
        {
            "hookEventName": "PostToolUse",
            "conversationId": conv_id,
            "toolCall": {"name": "run_command"},
            "error": "",
        }
    ) == {}
    assert compare_event(
        {
            "hookEventName": "PostToolUse",
            "conversationId": conv_id,
            "toolCall": {"name": "run_command"},
            "error": "exit status 1",
        }
    ) == {}

    # 5) Stop events & mode=off parity
    assert compare_event(
        {
            "hookEventName": "Stop",
            "conversationId": conv_id,
            "terminationReason": "NO_TOOL_CALL",
            "continuationActive": False,
        }
    ) == {"decision": "stop"}
    assert compare_event(
        {
            "hookEventName": "Stop",
            "conversationId": conv_id,
            "terminationReason": "MAX_TURNS",
            "continuationActive": True,
        }
    ) == {"decision": "stop"}
    assert compare_event(
        {
            "hookEventName": "PreInvocation",
            "conversationId": "conv-diff-off",
            "invocationNum": 0,
            "lastUserInput": "排查报错原因",
        },
        extra_env={"PENSIEVE_PARALLEL_MODE": "off"},
    ) == {}
    assert compare_event(
        {"hookEventName": "Stop", "conversationId": "conv-diff-off"},
        extra_env={"PENSIEVE_PARALLEL_MODE": "off"},
    ) == {"decision": "stop"}


def test_cli_install_mcp_idempotent_atomic_merge_and_permissions(
    cli_bin: Path,
    tmp_path: Path,
) -> None:
    env = _isolated_env(tmp_path)
    cfg_path = tmp_path / "mcp" / "mcp_config.json"
    claude_settings = tmp_path / "claude" / "settings.json"
    custom_data_dir = tmp_path / "custom-lite-dir"

    # 1) Create fresh MCP config + Claude permissions in tmp_path
    proc1 = subprocess.run(
        [
            str(cli_bin),
            "install-mcp",
            "--client",
            "claude",
            "--config-path",
            str(cfg_path),
            "--claude-settings",
            str(claude_settings),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc1.returncode == 0, proc1.stderr
    res1 = json.loads(proc1.stdout)
    assert res1["ok"] is True
    assert res1["changed"] is True
    assert cfg_path.is_file()
    assert claude_settings.is_file()

    if os.name != "nt":
        assert (cfg_path.stat().st_mode & 0o777) == 0o600
        assert (claude_settings.stat().st_mode & 0o777) == 0o600

    saved1 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert Path(saved1["mcpServers"]["pensieve"]["command"]).resolve() == cli_bin.resolve()
    assert saved1["mcpServers"]["pensieve"]["args"] == ["mcp"]

    perms1 = json.loads(claude_settings.read_text(encoding="utf-8"))
    assert perms1["permissions"]["allow"] == ["mcp__pensieve__*"]

    # 2) Idempotent re-run reports changed=False and keeps exact content
    proc2 = subprocess.run(
        [
            str(cli_bin),
            "install-mcp",
            "--client",
            "claude",
            "--config-path",
            str(cfg_path),
            "--claude-settings",
            str(claude_settings),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc2.returncode == 0, proc2.stderr
    res2 = json.loads(proc2.stdout)
    assert res2["ok"] is True
    assert res2["changed"] is False
    assert res2["claude_permissions"]["already_present"] is True

    # 3) Updating an existing config preserves sibling servers and pensieve.env tokens while updating command/args
    cfg_path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "github": {"command": "npx", "args": ["-y", "@modelcontextprotocol/server-github"]},
                    "pensieve": {
                        "command": "python3",
                        "args": ["tools/pensieve_agent.py", "mcp"],
                        "env": {"PENSIEVE_AGENT_TOKEN": "psv_preserved_token"},
                    },
                },
                "theme": "dark",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    proc3 = subprocess.run(
        [
            str(cli_bin),
            "--data-dir",
            str(custom_data_dir),
            "install-mcp",
            "--client",
            "antigravity",
            "--config-path",
            str(cfg_path),
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc3.returncode == 0, proc3.stderr
    res3 = json.loads(proc3.stdout)
    assert res3["ok"] is True
    assert res3["changed"] is True

    saved3 = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert saved3["theme"] == "dark"
    assert saved3["mcpServers"]["github"]["command"] == "npx"
    assert Path(saved3["mcpServers"]["pensieve"]["command"]).resolve() == cli_bin.resolve()
    assert saved3["mcpServers"]["pensieve"]["args"] == ["mcp", "--data-dir", str(custom_data_dir)]
    assert saved3["mcpServers"]["pensieve"]["env"]["PENSIEVE_AGENT_TOKEN"] == "psv_preserved_token"
    if os.name != "nt":
        assert (cfg_path.stat().st_mode & 0o777) == 0o600

    # 4) --client all with isolated HOME in tmp_path writes claude, antigravity, and codex configs idempotently
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir(parents=True, exist_ok=True)
    home_env = {**env, "HOME": str(fake_home), "USERPROFILE": str(fake_home)}
    proc_all_1 = subprocess.run(
        [str(cli_bin), "install-mcp", "--client", "all"],
        env=home_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc_all_1.returncode == 0, proc_all_1.stderr
    res_all_1 = json.loads(proc_all_1.stdout)
    assert res_all_1["ok"] is True
    assert res_all_1["changed"] is True
    assert len(res_all_1["targets"]) == 3
    for rel in (
        Path(".claude.json"),
        Path(".claude/settings.json"),
        Path(".gemini/antigravity/mcp_config.json"),
        Path(".codex/mcp_config.json"),
    ):
        target_file = fake_home / rel
        assert target_file.is_file(), f"Missing generated config: {target_file}"
        if os.name != "nt":
            assert (target_file.stat().st_mode & 0o777) == 0o600

    proc_all_2 = subprocess.run(
        [str(cli_bin), "install-mcp", "--client", "all"],
        env=home_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=15,
    )
    assert proc_all_2.returncode == 0
    assert json.loads(proc_all_2.stdout)["changed"] is False

