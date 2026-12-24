"""Bounded text extraction. Untrusted parsers only run in a disposable process."""

from __future__ import annotations

import csv
from contextlib import contextmanager
import io
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

import psutil

from .inbox import MAX_CONTENT
from .schema import SchemaError

MAX_UPLOAD = 20 * 1024 * 1024
MAX_ZIP_SIZE = 64 * 1024 * 1024
MAX_MEMBER_SIZE = 16 * 1024 * 1024
MAX_PDF_STREAM = 8 * 1024 * 1024
MAX_PAGES = 200
MAX_SHEETS = 32
MAX_ROWS = 50_000
MAX_COLUMNS = 256
MAX_CELLS = 200_000
MAX_SECONDS = 20
MAX_RSS = 512 * 1024 * 1024
MAX_OUTPUT = MAX_CONTENT * 6 + 8192
EXTENSIONS = {".csv", ".tsv", ".xlsx", ".docx", ".pdf"}
_SLOT = threading.BoundedSemaphore(1)


class ExtractionError(SchemaError):
    pass


class ExtractionBusy(ExtractionError):
    pass


def validate_filename(filename: str) -> str:
    if (not filename or len(filename) > 300 or filename in (".", "..")
            or any(c in filename for c in "/\\:\0") or any(ord(c) < 32 for c in filename)):
        raise ExtractionError("请提供文件名，不要包含目录或特殊字符")
    try:
        filename.encode("utf-8")
    except UnicodeError as exc:
        raise ExtractionError("文件名包含无效字符") from exc
    extension = Path(filename).suffix.lower()
    if extension not in EXTENSIONS:
        raise ExtractionError("仅支持 CSV、TSV、XLSX、DOCX 和 PDF 文本提取")
    return extension


class _Text:
    def __init__(self):
        self.parts = []
        self.length = 0

    def write(self, text: str) -> int:
        self.length += len(text)
        if self.length > MAX_CONTENT:
            raise ExtractionError(f"提取后的正文超过 {MAX_CONTENT:,} 个字符，请拆分文件")
        self.parts.append(text)
        return len(text)

    def value(self) -> str:
        return "".join(self.parts)


def _table_row(output: _Text, values) -> bool:
    values = ["" if value is None else str(value) for value in values]
    if len(values) > MAX_COLUMNS:
        raise ExtractionError(f"表格超过 {MAX_COLUMNS} 列，请拆分文件")
    csv.writer(output, delimiter="\t", lineterminator="\n").writerow(values)
    return any(value.strip() for value in values)


def _delimited(data: bytes, extension: str) -> dict:
    try:
        encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
        text = data.decode(encoding)
    except UnicodeError as exc:
        raise ExtractionError("表格编码无法识别，请另存为 UTF-8 或带 BOM 的 UTF-16 文件") from exc
    if "\0" in text:
        raise ExtractionError("表格包含 NUL，无法作为文本导入")
    if any(ord(char) < 32 and char not in "\t\r\n" or ord(char) == 127 for char in text):
        raise ExtractionError("表格包含二进制控制字符，无法作为文本导入")
    csv.field_size_limit(MAX_CONTENT)
    output, cells, has_text = _Text(), 0, False
    for row_number, row in enumerate(csv.reader(
            io.StringIO(text, newline=""), delimiter="," if extension == ".csv" else "\t", strict=True), 1):
        cells += len(row)
        if row_number > MAX_ROWS or cells > MAX_CELLS:
            raise ExtractionError("表格行数或单元格数超限，请拆分文件")
        has_text = _table_row(output, row) or has_text
    if not has_text:
        raise ExtractionError("文件中没有可提取的文字")
    return {"content": output.value(), "warnings": ["已转换为制表符分列文本；引号保留单元格内的换行，不保存原文件。"]}


def _coordinate(value: str):
    match = re.fullmatch(r"([A-Z]{1,3})([1-9][0-9]{0,6})", value)
    if not match:
        raise ExtractionError("Excel 单元格坐标无效")
    column = 0
    for letter in match[1]:
        column = column * 26 + ord(letter) - 64
    if column > MAX_COLUMNS or int(match[2]) > MAX_ROWS:
        raise ExtractionError("Excel 工作表行列范围超限，请缩小使用区域或拆分文件")


def _check_package(data: bytes, extension: str):
    from defusedxml.ElementTree import iterparse
    from defusedxml.common import DefusedXmlException

    if data.startswith(b"\xd0\xcf\x11\xe0"):
        raise ExtractionError("文件已加密或使用旧版 Office 格式，请另存为未加密的 XLSX 或 DOCX")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > 2000 or sum(entry.file_size for entry in entries) > MAX_ZIP_SIZE:
            raise ExtractionError("Office 文件解压大小或内部文件数量超限")
        seen, elements, cells, sheets = set(), 0, 0, 0
        for entry in entries:
            name = entry.filename
            if (name in seen or name.startswith(("/", "\\")) or "\\" in name or ":" in name
                    or any(part in (".", "..") for part in name.split("/"))):
                raise ExtractionError("Office 文件内部路径无效")
            seen.add(name)
            if entry.flag_bits & 1:
                raise ExtractionError("不支持加密的 Office 文件，请先解除密码")
            if (entry.file_size > MAX_MEMBER_SIZE
                    or entry.file_size > max(1024 * 1024, entry.compress_size * 200)):
                raise ExtractionError("Office 文件解压大小或压缩比例超限")
            if not name.lower().endswith((".xml", ".rels")):
                continue
            is_sheet = extension == ".xlsx" and name.startswith("xl/worksheets/") and name.endswith(".xml")
            sheets += is_sheet
            if sheets > MAX_SHEETS:
                raise ExtractionError(f"Excel 超过 {MAX_SHEETS} 张工作表，请拆分文件")
            depth, row_cells = 0, 0
            try:
                with archive.open(entry) as source:
                    for event, element in iterparse(source, events=("start", "end"), forbid_dtd=True):
                        if event == "end":
                            depth -= 1
                            element.clear()
                            continue
                        depth += 1
                        elements += 1
                        if depth > 128 or elements > 300_000:
                            raise ExtractionError("Office 文件结构过于复杂，请拆分文件")
                        tag = element.tag.rsplit("}", 1)[-1]
                        if is_sheet:
                            if tag == "dimension":
                                for coordinate in element.get("ref", "").split(":"):
                                    _coordinate(coordinate)
                            elif tag == "row":
                                row_cells = 0
                                if "r" in element.attrib:
                                    value = element.attrib["r"]
                                    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= MAX_ROWS:
                                        raise ExtractionError("Excel 行号超限或无效")
                            elif tag == "c":
                                cells += 1
                                row_cells += 1
                                if cells > MAX_CELLS or row_cells > MAX_COLUMNS:
                                    raise ExtractionError("Excel 单元格数量超限")
                                if "r" in element.attrib:
                                    _coordinate(element.attrib["r"])
                        if extension == ".docx" and tag in ("gridSpan", "gridBefore", "gridAfter"):
                            value = element.get("{http://schemas.openxmlformats.org/wordprocessingml/2006/main}val", "")
                            if not value.isascii() or not value.isdigit() or int(value) > MAX_COLUMNS:
                                raise ExtractionError("Word 表格列范围超限或无效")
            except DefusedXmlException as exc:
                raise ExtractionError("Office 文件包含不允许的 DTD 或 XML 实体") from exc


def _xlsx(data: bytes) -> dict:
    # Force defusedxml even if the server's surrounding environment disabled it.
    os.environ["OPENPYXL_DEFUSEDXML"] = "True"
    import openpyxl

    if not openpyxl.DEFUSEDXML:
        raise ExtractionError("安全 XML 解析器未启用")
    output, has_text, cells = _Text(), False, 0
    workbook = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    try:
        if len(workbook.worksheets) > MAX_SHEETS:
            raise ExtractionError(f"Excel 超过 {MAX_SHEETS} 张工作表，请拆分文件")
        for sheet in workbook.worksheets:
            output.write(f"## 工作表：{sheet.title}\n")
            # Declared dimensions can hide later cells; inspect all actual rows.
            sheet.reset_dimensions()
            sheet.calculate_dimension(force=True)
            for row_number, row in enumerate(sheet.iter_rows(values_only=True), 1):
                cells += len(row)
                if row_number > MAX_ROWS or cells > MAX_CELLS:
                    raise ExtractionError("Excel 行数或单元格数超限，请拆分文件")
                has_text = _table_row(output, row) or has_text
            output.write("\n")
    finally:
        workbook.close()
    if not has_text:
        raise ExtractionError("Excel 中没有可提取的文字或数值")
    return {"content": output.value(), "warnings": [
        "仅提取各工作表的单元格文本，不保存原文件、格式、图片或图表；合并单元格只保留原有值。",
        "公式保留为公式文本，不执行计算，也不使用可能过期的缓存结果。",
    ]}


def _docx(data: bytes) -> dict:
    from docx import Document
    from docx.table import Table

    cells, has_text = 0, False

    def blocks(container, depth=0) -> str:
        nonlocal cells, has_text
        if depth > 8:
            raise ExtractionError("Word 嵌套表格过深")
        output = _Text()
        for block in container.iter_inner_content():
            if isinstance(block, Table):
                if len(block.columns) > MAX_COLUMNS or len(block.rows) > MAX_ROWS:
                    raise ExtractionError("Word 表格行列范围超限")
                for row in block.rows:
                    values = [""] * row.grid_cols_before
                    for cell in row.cells:
                        cells += 1
                        if cells > MAX_CELLS:
                            raise ExtractionError("Word 表格单元格数超限")
                        values.append(blocks(cell, depth + 1).removesuffix("\n"))
                    values.extend([""] * row.grid_cols_after)
                    has_text = _table_row(output, values) or has_text
            else:
                text = block.text
                has_text = bool(text.strip()) or has_text
                output.write(text + "\n")
        return output.value()

    content = blocks(Document(io.BytesIO(data)))
    if not has_text:
        raise ExtractionError("Word 正文中没有可提取的文字")
    return {"content": content, "warnings": [
        "仅提取正文段落与表格文本，不保存原文件、排版、图片、修订、文本框、页眉页脚或脚注。"
    ]}


@contextmanager
def _pdf_warnings():
    class Notice(logging.Handler):
        seen = False

        def emit(self, record):
            self.seen = True

    logger = logging.getLogger("pypdf")
    notice = Notice(level=logging.WARNING)
    logger.addHandler(notice)
    try:
        yield
        # pypdf can swallow malformed/over-budget XForms and merely log a warning.
        if notice.seen:
            raise ExtractionError("PDF 含有无法完整解析的内容，请重新导出或拆分文件")
    finally:
        logger.removeHandler(notice)


def _pdf(data: bytes) -> dict:
    from pypdf import PdfReader, apply_configuration

    output, has_text, empty_pages = _Text(), False, []
    with _pdf_warnings(), apply_configuration(
        maximum_declared_stream_length=MAX_PDF_STREAM,
        array_based_stream_maximum_output_length=MAX_PDF_STREAM,
        zlib_maximum_output_length=MAX_PDF_STREAM,
        lzw_maximum_output_length=MAX_PDF_STREAM,
        run_length_maximum_output_length=MAX_PDF_STREAM,
        brotli_maximum_output_length=MAX_PDF_STREAM,
        stream_decoding_work_maximum_length=MAX_ZIP_SIZE,
        stream_parsing_work_maximum_count=200_000,
        page_tree_maximum_entries=MAX_PAGES * 3,
        page_tree_maximum_depth=32,
        xform_maximum_invocations_per_extraction=256,
        jbig2dec_binary=None,
    ):
        reader = PdfReader(io.BytesIO(data), strict=True)
        if reader.is_encrypted:
            raise ExtractionError("不支持加密的 PDF，请先解除密码")
        if len(reader.pages) > MAX_PAGES:
            raise ExtractionError(f"PDF 超过 {MAX_PAGES} 页，请拆分文件")
        stream_bytes = 0
        stripped_nul_glyphs = False
        for number, page in enumerate(reader.pages, 1):
            stream = page.get_contents()
            if stream is not None:
                stream_bytes += len(stream.get_data())
                if stream_bytes > MAX_ZIP_SIZE:
                    raise ExtractionError("PDF 解压后的内容流总大小超限")
            text = page.extract_text() or ""
            if "\0" in text:
                # LaTeX/Type1 数学字体未映射字形在 pypdf 中常解码为 \x00，剔除空字形并记录提示以支持真实学术论文导入
                stripped_nul_glyphs = True
                text = text.replace("\0", "")
            if text.strip():
                has_text = True
            else:
                empty_pages.append(str(number))
            output.write(f"## 第 {number} 页\n{text}\n\n")
    if not has_text:
        raise ExtractionError("PDF 中没有可提取的文字；扫描件或图片 PDF 请先进行 OCR 文字识别")
    warnings = ["仅提取 PDF 文字并标注页码，不保存原文件、图片或原版式；复杂排版的阅读顺序可能不同。"]
    if stripped_nul_glyphs:
        warnings.append("已自动剔除 PDF 数学或特殊字体中未映射的空字形字符。")
    if empty_pages:
        warnings.append(f"第 {', '.join(empty_pages)} 页没有可提取文字，可能需要 OCR 文字识别。")
    return {"content": output.value(), "warnings": warnings}


def parse_document(data: bytes, extension: str) -> dict:
    if len(data) > MAX_UPLOAD:
        raise ExtractionError("文件超过 20 MiB，请拆分文件")
    if not data:
        raise ExtractionError("文件为空")
    if extension not in EXTENSIONS:
        raise ExtractionError("不支持的文件格式")
    try:
        if extension in (".xlsx", ".docx"):
            _check_package(data, extension)
        parser = {".xlsx": _xlsx, ".docx": _docx, ".pdf": _pdf}.get(extension)
        result = parser(data) if parser else _delimited(data, extension)
        if "\0" in result["content"]:
            raise ExtractionError("提取文字包含 NUL，无法导入")
        result["content"].encode("utf-8")
        return result
    except ExtractionError:
        raise
    except csv.Error as exc:
        if "field larger than field limit" in str(exc):
            raise ExtractionError(f"表格单元格超过 {MAX_CONTENT:,} 个字符，请拆分文件") from exc
        raise ExtractionError("表格格式损坏，请检查分隔符和引号后重新导出") from exc
    except MemoryError as exc:
        raise ExtractionError("文件解析内存超限，请拆分文件") from exc
    except Exception as exc:
        from pypdf.errors import LimitReachedError

        if isinstance(exc, LimitReachedError):
            raise ExtractionError("PDF 解析资源或内容流大小超限，请拆分文件") from exc
        raise ExtractionError("文件损坏、格式不匹配或无法提取文字，请重新导出后再试") from exc


def _worker_command(path: str, extension: str) -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--inbox-extract-worker", path, extension]
    return [sys.executable, "-m", "server.inbox_extract", path, extension]


def _worker_memory(process: psutil.Process) -> int:
    # Windows virtualenv python.exe can be a launcher. Account for the parser
    # below it as well, otherwise only the small launcher is subject to the cap.
    total = 0
    for child in [process, *process.children(recursive=True)]:
        try:
            total += child.memory_info().rss
        except psutil.NoSuchProcess:
            pass
    return total


def _stop_worker(process: subprocess.Popen) -> None:
    if process.poll() is None:
        if sys.platform == "win32":
            # Killing the virtualenv launcher alone leaves its parser running.
            # The PID belongs to this invocation; never kill by executable name.
            result = subprocess.run(
                ["taskkill.exe", "/PID", str(process.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, timeout=10,
            )
            if result.returncode and process.poll() is None:
                raise ExtractionError("无法停止文件解析进程，请关闭应用后重试")
        else:
            process.kill()
    process.wait(timeout=10)


def extract_file(path: str, extension: str) -> dict:
    if not _SLOT.acquire(blocking=False):
        raise ExtractionBusy("正在提取另一个文件，请稍后重试")
    try:
        # Do not pass server/model credentials to the parser.
        env = {key: value for key, value in os.environ.items()
               if key in ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "TMPDIR",
                          "HOME", "LANG", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH")
               or key.startswith(("_PYI_", "LC_"))}
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONNOUSERSITE"] = "1"
        with tempfile.TemporaryFile() as output:
            process = subprocess.Popen(
                _worker_command(path, extension), stdin=subprocess.DEVNULL, stdout=output,
                stderr=subprocess.DEVNULL, env=env, cwd=Path(__file__).resolve().parent.parent,
                creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
            deadline = time.monotonic() + MAX_SECONDS
            try:
                try:
                    monitored = psutil.Process(process.pid)
                except psutil.NoSuchProcess:
                    monitored = None
                while process.poll() is None:
                    if time.monotonic() >= deadline:
                        raise ExtractionError("文件解析超过 20 秒，请拆分文件后重试")
                    try:
                        if monitored is not None and _worker_memory(monitored) > MAX_RSS:
                            raise ExtractionError("文件解析内存超过 512 MiB，请拆分文件")
                    except psutil.NoSuchProcess:
                        pass
                    if os.fstat(output.fileno()).st_size > MAX_OUTPUT:
                        raise ExtractionError("提取结果大小超限")
                    time.sleep(0.05)
                if process.returncode != 0:
                    raise ExtractionError("文件解析失败或资源超限，请重新导出或拆分文件")
                output.seek(0)
                raw = output.read(MAX_OUTPUT + 1)
                if len(raw) > MAX_OUTPUT:
                    raise ExtractionError("提取结果大小超限")
                try:
                    result = json.loads(raw)
                except (ValueError, UnicodeError) as exc:
                    raise ExtractionError("文件解析未返回有效结果") from exc
                if "error" in result:
                    raise ExtractionError(result["error"])
                return result
            finally:
                _stop_worker(process)
    except (OSError, psutil.Error, subprocess.TimeoutExpired) as exc:
        raise ExtractionError("无法启动或监控文件解析进程，请稍后重试") from exc
    finally:
        _SLOT.release()


def worker_main(args: list[str]) -> None:
    logging.getLogger().addHandler(logging.NullHandler())
    try:
        if len(args) != 2 or args[1] not in EXTENSIONS:
            raise ExtractionError("无效的文件解析请求")
        with open(args[0], "rb") as source:
            data = source.read(MAX_UPLOAD + 1)
        result = parse_document(data, args[1])
    except ExtractionError as exc:
        result = {"error": str(exc)}
    except Exception:
        result = {"error": "文件读取或解析失败"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False).encode("utf-8"))


if __name__ == "__main__":
    worker_main(sys.argv[1:])
