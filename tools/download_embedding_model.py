#!/usr/bin/env python3
"""下载可选的本地 CPU INT8 ONNX 中文向量模型（bge-small-zh-v1.5），供 Pensieve 零显存文献语义检索使用。

用法示例：
    .venv/bin/python tools/download_embedding_model.py --dry-run
    .venv/bin/python tools/download_embedding_model.py --source auto
    .venv/bin/python tools/download_embedding_model.py --output-dir data/models/bge-small-zh-v1.5-onnx
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_REPO = "Xenova/bge-small-zh-v1.5"
DEFAULT_SUBDIR = Path("data/models/bge-small-zh-v1.5-onnx")
REQUIRED_FILES: tuple[tuple[str, str], ...] = (
    ("onnx/model_quantized.onnx", "model_quantized.onnx"),
    ("tokenizer.json", "tokenizer.json"),
)


def build_download_urls(source: str, repo: str, remote_path: str) -> list[str]:
    hf_endpoint = os.environ.get("HF_ENDPOINT", "https://huggingface.co").rstrip("/")
    hf_mirror = "https://hf-mirror.com"
    urls: list[str] = []
    if source in ("auto", "modelscope"):
        # ModelScope 镜像优先，失败自动回退 hf-mirror / HuggingFace
        urls.append(f"https://www.modelscope.cn/models/{repo}/resolve/master/{remote_path}")
        urls.append(f"{hf_mirror}/{repo}/resolve/main/{remote_path}")
    if source in ("auto", "huggingface"):
        urls.append(f"{hf_endpoint}/{repo}/resolve/main/{remote_path}")
        if hf_endpoint != hf_mirror:
            urls.append(f"{hf_mirror}/{repo}/resolve/main/{remote_path}")
    deduped: list[str] = []
    for u in urls:
        if u not in deduped:
            deduped.append(u)
    return deduped


def download_file(urls: list[str], dest: Path, *, timeout: float = 60.0) -> str:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_error: Exception | None = None
    for url in urls:
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Pensieve-Model-Downloader/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp, tmp.open("wb") as out:
                while True:
                    chunk = resp.read(1024 * 256)
                    if not chunk:
                        break
                    out.write(chunk)
            if tmp.stat().st_size < 1024:
                raise RuntimeError(f"下载文件过小（{tmp.stat().st_size} 字节）：{url}")
            tmp.replace(dest)
            return url
        except Exception as exc:
            last_error = exc
            if tmp.exists():
                tmp.unlink(missing_ok=True)
    raise RuntimeError(f"全部下载源均失败：{last_error}")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="下载 Pensieve 离线 CPU ONNX 中文语义向量模型")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=DEFAULT_SUBDIR,
        help=f"输出目录（默认：{DEFAULT_SUBDIR}）",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"模型仓库名（默认：{DEFAULT_REPO}）",
    )
    parser.add_argument(
        "--source",
        choices=("auto", "modelscope", "huggingface"),
        default="auto",
        help="下载源策略（默认：auto）",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="忽略已存在文件并重新下载",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅打印计划与目标路径，不发起网络下载",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    out_dir: Path = args.output_dir.resolve()
    print(f"目标目录：{out_dir}")
    print(f"模型仓库：{args.repo}（源策略：{args.source}）")

    for remote_path, local_name in REQUIRED_FILES:
        dest = out_dir / local_name
        urls = build_download_urls(args.source, args.repo, remote_path)
        if args.dry_run:
            exists_flag = "已存在" if dest.is_file() else "待下载"
            print(f"  [DRY-RUN] {local_name} ({exists_flag}) <- {urls[0]}")
            continue
        if dest.is_file() and not args.force:
            print(f"  ✓ 已存在，跳过：{dest}")
            continue
        print(f"  -> 正在下载 {local_name} …")
        used_url = download_file(urls, dest)
        size_mb = dest.stat().st_size / (1024 * 1024)
        print(f"  ✓ 完成：{dest.name}（{size_mb:.1f} MiB，来源：{used_url}）")

    print("")
    print("启用方式（无需 GPU 显存）：")
    print(f'  export PENSIEVE_EMBEDDING_MODEL_PATH="{out_dir}"')
    print("若放在仓库默认 data/models/bge-small-zh-v1.5-onnx 下，Pensieve 启动时会自动识别。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
