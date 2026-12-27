#!/usr/bin/env python3
"""一键打包 Pensieve 的 Antigravity 与 Codex 双宿主 MCP App 插件。

用法：
    python3 tools/build_plugins.py
    python3 tools/build_plugins.py --install-antigravity
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil

ROOT = Path(__file__).resolve().parents[1]

LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" fill="none">
  <rect width="64" height="64" rx="16" fill="#4F46E5"/>
  <circle cx="32" cy="18" r="6" fill="#FFFFFF"/>
  <circle cx="18" cy="44" r="6" fill="#A5B4FC"/>
  <circle cx="46" cy="44" r="6" fill="#6EE7B7"/>
  <path d="M29 23L21 39M35 23L43 39M24 44H40" stroke="#FFFFFF" stroke-width="3" stroke-linecap="round"/>
</svg>
"""

PLUGIN_RULES_MD = """# Pensieve 右侧栏流式思考画板协同规则

当用户要求梳理思考画板/语义图谱，或在进行复杂排障、多方案权衡需要右侧栏可视化配合时：

1. **单工具一步流式生卡（免二次刷新、一次授权持续画卡）**：
   - 直接调用 `pensieve_open_board` 并传入 `ops`（及可选 `title`、`board_id`、`workspace_root`），即可一步打开右侧副栏并通过 `ontoolinputpartial` 流式实时画出 IBIS 语义卡片。
   - **禁止**先调 `pensieve_push_cards` 再额外调一次 `pensieve_open_board`（右侧副栏已内置流式渲染与 1s 级无感修订同步，即使调用了 `pensieve_triage_diagnostic` 或 `pensieve_attach_reference` 也会自动同步上屏）。
2. **左文右图同步生长（边输出文字、边实时画卡）**：
   - **首轮同流起手**：不要等全部长文写完最后才调用画板工具。在首轮先输出 2–4 句简明核心判断或排障主线的同时，**同一轮立即并行调用 `pensieve_open_board`** 推送根节点（`kind: "issue"`）与第一层主干卡片（3–6 张），让用户在阅读左侧文字的同时看到右侧卡片逐张流式长出。
   - **多步边讲边长**：在多阶段代码核查、公式推导或方案对比中，每推进一个阶段，在左侧输出该阶段进展的同时携带同一个 `board_id` 增量调用 `pensieve_open_board({ board_id, ops })` 追加子卡片（`fact` / `formula` / `option` / `pro` / `con` / `conclusion` / `action`）或推进 `dev_status`。
3. **无 Emoji 纯净表达与醒目定位大标题**：不要传入 `icon` 字段，也不要在卡片 `tag`、`label`、`note` 中插入 Emoji 图标。每张卡片顶部最醒目的大号主标题由 `tag` 呈现，务必为每张卡传入直指其定位与意图的 2–6 字纯文本 `tag`（如 `核心议题`、`整板覆盖`、`三路归并`、`静默丢卡`、`架构拍板`），将具体展开陈述放在 `label` 中。
"""

PLUGIN_SKILL_MD = """---
name: pensieve
description: 在右侧副栏打开并流式实时生成 Pensieve IBIS 思考画板，支持左文右图同步出卡、复杂排查因果链与架构权衡可视化，并支持导入导出 .md/.xmind/.canvas/.opml/.mmd。
---

# Pensieve 思考画板联动指南

## 何时主动调用

- 用户要求把问题排查因果链、多方案对比、需求拆解或会议纪要沉淀成「思考画板 / 思维导图 / 语义图谱」时；
- 复杂任务需要边在左侧输出推演结论、边在右侧栏同步长出结构化卡片（`issue` → `option` → `pro` / `con` → `conclusion` → `action`）供用户审视时；
- 用户要求导出 `.md` / `.xmind` / `.canvas` / `.opml` / `.mmd` 或打开已有思考画板时。

## 左文右图同步流式范式（核心体验准则）

1. **首轮同流起手**：不要攒到整篇长文写完最后才画图。在首轮先用 2–4 句简明输出核心框架或初步判断的同时，**同一轮立即并行调用 `pensieve_open_board({ title, ops, workspace_root })`** 推送根节点与主干卡片（3–6 张）；右侧副栏会借由 `ontoolinputpartial` 在模型输出参数的同时将卡片逐张实时画出来。
2. **多步边讲边长**：在多步排查或深层拆解中，每推进一个阶段，在左侧输出该阶段进展的同时携带 `board_id` 增量调用 `pensieve_open_board({ board_id, ops })` 追加子卡片或更新 `dev_status`，实现左侧讲到哪、右侧卡片长到哪。
3. **单工具免重复弹窗**：全程优先复用 `pensieve_open_board` 一步完成「打开 + 流式推卡 + 刷新」，禁止先调 `pensieve_push_cards` 再重复调 `pensieve_open_board`（右侧副栏已内置 1s 级无感心跳，调用 `pensieve_triage_diagnostic` 或 `pensieve_attach_reference` 后也会自动上屏，无需二次刷新）。

## 核心工具路由

1. **一步打开并流式生卡（首选，无需本地 SGLang）**：`pensieve_open_board`（空参打开最近活跃画板；传入 `ops` / `title` / `board_id` 直接流式新建或增量更新卡片；`pensieve_push_cards` 保留兼容 CLI 与纯后台写入）：
   - 根节点用 `kind: "issue"`（`parent_id: null`）；
   - 论文 PDF / 本地文档精读先调用 `pensieve_attach_reference`（传 `file_path`，默认 `kb_mode: "sidecar"`）自动提取分块并生成 `source` **文献源节点**，再在 `fact` / `formula` 卡片上传入 `ref_doc_ids: [doc_id]` 与逐字 `quote` 以联动侧边原文阅读器高亮；
   - 客观事实/证据/源码位置用 `kind: "fact"`，把 `文件:行号`（支持多处 `path/to/file.py:120-145`）写进 `note` 字段以便右侧栏一键打开或复制源码锚点（推卡或打开画板时建议同时传入当前仓库绝对路径 `workspace_root`，使画板跨会话精准绑定对应项目源码）；
   - **代码开发卡点与踩坑追踪**：当遇到报错堆栈（Python Traceback / JS 栈 / tsc / rustc / pytest）或审查 `git diff` 补丁时，可优先调用零模型确定性工具 `pensieve_triage_diagnostic`（毫秒级拆出金字塔排障子树、提取 `file:line` 源码锚点并自动召回历史踩坑虚线候选，无需本地 SGLang）；也可在 `ops` 中为节点附上 `dev_status`（`"open"` 待排查、`"investigating"` 排查中、`"located"` 已定位、`"verified"` 已验证、`"pitfall"` 踩坑点），右侧副栏「大纲 / 图谱」双视图可按 `卡点` / `踩坑` 一键分诊、点击相对路径 `file:line` 直接打开源码行，并以 `sidecar` 旁路模式沉淀至资料收件箱；
   - 核心数学定义与目标函数用 `kind: "formula"`（传纯 `latex` 字段，不含外层 `$`）；
   - 竞争备选方案用 `kind: "option"`，利弊分别用 `pro` / `con`；
   - 最终判断用 `kind: "conclusion"`（可附 `ai_review` 点明隐含前提与风险）；
   - 具体执行步骤用 `kind: "action"`，启发用户自测的追问盲点用 `kind: "ghost_question"`；
   - 每张卡片务必传入贴合主题的纯文本定位大标题 `tag`（2–6 字，如 `核心议题` / `整板覆盖` / `三路归并` / `静默丢卡` / `架构拍板`，在卡片顶部以最大号醒目字重展示，让人一眼看出该卡的定位与意图），将具体主张正文写入 `label`；不要传入 `icon` 字段，也不要在卡片文本中使用 Emoji 图标；
   - **金字塔清爽走线准则**：单个父节点下的直接子卡片控制在 **2–4 张**以内（超过 4 张时按逻辑子模块多拆一层，例如将多张 `formula` 归入对应架构模块下，避免单层一字平铺过宽）；专属某条分支的 `source` 文献源节点直接挂在该分支下，配合 `ref_doc_ids` 即可溯源，无需额外画同层跨列冗余 `reference_link` 虚线。
2. **省流回读与全库检索**：在长排障会话中调用 `pensieve_read_board` 可传 `view: "outline"`（紧凑树状大纲）或 `view: "open_blockers"`（仅提取未闭环卡点及祖先链，节省 70%+ 上下文 Token）；调用 `pensieve_search_knowledge` 可按错误码、文件名或公式秒级跨画板与收件箱检索历史踩坑记录。
3. **离线副库自动回流桌面端主库**：未启动桌面端时卡片、文献与收件箱沉淀均暂存于离线副库，可在桌面端「数据 → Agent 接入 → 立即同步插件副库」一键合入或随下次启动自动合入；若桌面端已启动并配置 `PENSIEVE_AGENT_TOKEN`，也可调用 `pensieve_generate_cards`、`pensieve_diverge_card`、`pensieve_add_inbox`、`pensieve_append_diary` 与 `pensieve_capture_screenshot`（`target: "window"` 截取当前主窗口需 `screen` 权限；`target: "board"` + `format: "svg"` 仅需 `read` 权限，离线轻量模式下同样支持导出画板矢量图）。
"""


def _copy_shared_bin(target_bin: Path) -> None:
    target_bin.mkdir(parents=True, exist_ok=True)
    copies = [
        (ROOT / "tools" / "pensieve_agent.py", target_bin / "pensieve_agent.py"),
        (ROOT / "tools" / "pensieve_lite_store.py", target_bin / "pensieve_lite_store.py"),
        (ROOT / "server" / "thinking_io.py", target_bin / "thinking_io.py"),
        (ROOT / "tools" / "mcp-app" / "pensieve-app.html", target_bin / "pensieve-app.html"),
    ]
    missing = [str(src) for src, _ in copies if not src.is_file()]
    if missing:
        raise FileNotFoundError(
            "缺少打包产物：\n- "
            + "\n- ".join(missing)
            + "\n请先执行 npm run build:mcp-app --prefix frontend。"
        )
    for src, dst in copies:
        shutil.copy2(src, dst)
        if dst.name == "pensieve_agent.py":
            dst.chmod(0o755)


def _write_common_assets(plugin_dir: Path) -> None:
    assets_dir = plugin_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (assets_dir / "logo.svg").write_text(LOGO_SVG, encoding="utf-8")

    skill_dir = plugin_dir / "skills" / "pensieve"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(PLUGIN_SKILL_MD, encoding="utf-8")

    rules_dir = plugin_dir / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / "AGENTS.md").write_text(PLUGIN_RULES_MD, encoding="utf-8")


def build_antigravity_plugin(out_root: Path) -> Path:
    plugin_dir = out_root / "antigravity"
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)
    plugin_dir.mkdir(parents=True, exist_ok=True)

    _copy_shared_bin(plugin_dir / "bin")
    _write_common_assets(plugin_dir)

    manifest = {
        "name": "pensieve",
        "version": "0.3.0",
        "description": "在右侧副栏实时渲染 IBIS 思考画板，支持对话推演出图、选卡挂载上下文、窗口截屏/矢量导出与桌面端无感热更新。",
        "logo": "assets/logo.svg",
    }
    (plugin_dir / "plugin.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    mcp_cfg = {
        "mcpServers": {
            "pensieve": {
                "command": "python3",
                "args": [
                    "${PLUGIN_ROOT}/bin/pensieve_agent.py",
                    "mcp",
                    "--data-dir",
                    "${PLUGIN_DATA}",
                ],
            }
        }
    }
    (plugin_dir / "mcp_config.json").write_text(
        json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return plugin_dir


def build_codex_plugin(out_root: Path) -> Path:
    plugin_dir = out_root / "codex"
    if plugin_dir.exists():
        shutil.rmtree(plugin_dir)
    plugin_dir.mkdir(parents=True, exist_ok=True)

    _copy_shared_bin(plugin_dir / "bin")
    _write_common_assets(plugin_dir)

    manifest = {
        "name": "pensieve",
        "version": "0.3.0",
        "description": "Pensieve IBIS thinking board, screenshot/SVG snapshot, and dynamic MCP manifest bridge for Codex Desktop.",
        "mcpServers": {
            "pensieve": {
                "command": "python3",
                "args": ["bin/pensieve_agent.py", "mcp"],
            }
        },
        "ui": {
            "resourceUri": "ui://pensieve/board.html",
            "surfaces": ["conversation_panel", "sidebar"],
        },
        "skills": ["skills/pensieve"],
    }
    (plugin_dir / "plugin.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return plugin_dir


def _install_antigravity_preserving_env(agy_dir: Path, dst: Path) -> None:
    """同步安装 Antigravity 插件目录，自动保留用户已在 mcp_config.json 中配置的 env（如 PENSIEVE_AGENT_TOKEN）。"""
    preserved_env: dict[str, str] = {}
    old_mcp_cfg = dst / "mcp_config.json"
    if old_mcp_cfg.is_file():
        try:
            old_data = json.loads(old_mcp_cfg.read_text(encoding="utf-8"))
            raw_env = ((old_data.get("mcpServers") or {}).get("pensieve") or {}).get("env")
            if isinstance(raw_env, dict):
                preserved_env = {
                    str(k): str(v)
                    for k, v in raw_env.items()
                    if isinstance(k, str) and isinstance(v, str) and k.strip()
                }
        except (OSError, ValueError):
            preserved_env = {}

    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(agy_dir, dst)

    if preserved_env:
        new_mcp_path = dst / "mcp_config.json"
        new_data = json.loads(new_mcp_path.read_text(encoding="utf-8"))
        new_data.setdefault("mcpServers", {}).setdefault("pensieve", {})["env"] = preserved_env
        new_mcp_path.write_text(json.dumps(new_data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            new_mcp_path.chmod(0o600)
        except OSError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description="构建 Pensieve 双宿主 MCP App 插件包")
    parser.add_argument(
        "--out",
        default=str(ROOT / "plugins"),
        help="输出根目录（默认仓库根目录 plugins/）",
    )
    parser.add_argument(
        "--install-antigravity",
        action="store_true",
        help="同时将 Antigravity 插件同步安装到 ~/.gemini/config/plugins/pensieve/",
    )
    args = parser.parse_args()

    out_root = Path(args.out).resolve()
    agy_dir = build_antigravity_plugin(out_root)
    codex_dir = build_codex_plugin(out_root)
    print(f"已生成 Antigravity 插件包：{agy_dir}")
    print(f"已生成 Codex 插件包：{codex_dir}")

    if args.install_antigravity:
        dst = Path.home() / ".gemini" / "config" / "plugins" / "pensieve"
        _install_antigravity_preserving_env(agy_dir, dst)
        print(f"已安装到 Antigravity 插件目录：{dst}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
