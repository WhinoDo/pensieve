"""Phase 2 cross-language parity & adversarial verification suite for `crates/pensieve-ingest`.

Generates real `.xlsx` (openpyxl), `.docx` (python-docx), `.pdf` (pypdf), and `.csv`/`.tsv`
documents in disposable `tmp_path` directories and cross-checks the pure-Rust engine against
`server/inbox_extract.py` and `server/inbox.py`.
"""

from __future__ import annotations

import base64
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import zipfile
import zlib

from docx import Document
import openpyxl
from pypdf import PdfReader, PdfWriter
from pypdf.generic import DecodedStreamObject, NameObject
import pytest

from server import inbox, inbox_extract
from server.schema import SchemaError

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "imports"
CARGO_TARGET_DIR = Path(
    os.environ.get("CARGO_TARGET_DIR") or (REPO_ROOT / "target")
)


def _latest_ingest_mtime() -> float:
    latest = 0.0
    for root_file in (REPO_ROOT / "Cargo.toml", REPO_ROOT / "Cargo.lock"):
        if root_file.is_file():
            latest = max(latest, root_file.stat().st_mtime)
    for crate_name in ("pensieve-domain", "pensieve-ingest"):
        for dirpath, _, filenames in os.walk(REPO_ROOT / "crates" / crate_name):
            for fname in filenames:
                if fname == "Cargo.toml" or fname.endswith(".rs"):
                    latest = max(latest, (Path(dirpath) / fname).stat().st_mtime)
    return latest


def _rust_env() -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PENSIEVE_", "PLUGIN_"))
    }
    home = env.get("HOME", str(Path.home()))
    path_parts = [
        str(Path(home) / ".cargo" / "bin"),
        "/opt/homebrew/bin",
        env.get("PATH", ""),
    ]
    env["PATH"] = os.pathsep.join(part for part in path_parts if part)
    env["CARGO_TARGET_DIR"] = str(CARGO_TARGET_DIR)
    return env


@pytest.fixture(scope="module")
def rust_worker() -> Path:
    exe = "pensieve-ingest-worker.exe" if os.name == "nt" else "pensieve-ingest-worker"
    src_mtime = _latest_ingest_mtime()
    for profile in ("release", "debug"):
        cand = CARGO_TARGET_DIR / profile / exe
        if cand.is_file() and cand.stat().st_mtime >= src_mtime:
            return cand
    subprocess.run(
        ["cargo", "build", "-p", "pensieve-ingest", "--bin", "pensieve-ingest-worker"],
        cwd=REPO_ROOT,
        env=_rust_env(),
        check=True,
        timeout=180,
    )
    worker_path = CARGO_TARGET_DIR / "debug" / exe
    assert worker_path.is_file()
    return worker_path


def _run_rust_extract(worker: Path, file_path: Path, extension: str) -> dict:
    proc = subprocess.run(
        [str(worker), str(file_path), extension],
        cwd=REPO_ROOT,
        env=_rust_env(),
        capture_output=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout.decode("utf-8"))


def _run_rust_cmd(worker: Path, args: list[str], stdin_bytes: bytes | None = None) -> dict:
    proc = subprocess.run(
        [str(worker), *args],
        cwd=REPO_ROOT,
        env=_rust_env(),
        input=stdin_bytes,
        capture_output=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout.decode("utf-8"))


def _rewrite_zip(data: bytes, changes: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(
        buf, "w", zipfile.ZIP_DEFLATED
    ) as dst:
        for info in src.infolist():
            dst.writestr(info.filename, changes.get(info.filename, src.read(info)))
        for name, body in changes.items():
            if name not in src.namelist():
                dst.writestr(name, body)
    return buf.getvalue()


def _build_filtered_pdf(filter_expr: str, stream_data: bytes) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>"
        ),
        (
            f"<< /Length {len(stream_data)} /Filter {filter_expr} >>\nstream\n".encode("ascii")
            + stream_data
            + b"\nendstream"
        ),
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for idx, body in enumerate(objects, 1):
        offsets.append(len(out))
        out.extend(f"{idx} 0 obj\n".encode("ascii"))
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode(
            "ascii"
        )
    )
    return bytes(out)


def test_cargo_unit_tests_pass():
    res = subprocess.run(
        ["cargo", "test", "-p", "pensieve-ingest"],
        cwd=REPO_ROOT,
        env=_rust_env(),
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert res.returncode == 0, f"cargo test failed:\n{res.stdout}\n{res.stderr}"


@pytest.mark.parametrize("extension", [".csv", ".tsv", ".xlsx", ".docx", ".pdf"])
def test_canonical_sample_fixtures_match_python_byte_for_byte(rust_worker: Path, extension: str):
    fixture_path = FIXTURES_DIR / f"sample{extension}"
    py_result = inbox_extract.parse_document(fixture_path.read_bytes(), extension)
    rs_result = _run_rust_extract(rust_worker, fixture_path, extension)
    assert rs_result == py_result


def test_real_openpyxl_xlsx_formulas_sparse_cells_and_multiple_sheets(
    rust_worker: Path, tmp_path: Path
):
    xlsx_path = tmp_path / "openpyxl_formula_sparse.xlsx"
    wb = openpyxl.Workbook()
    ws1 = wb.active
    ws1.title = "研发预算"
    ws1["A1"] = "条目"
    ws1["B1"] = "Q1"
    ws1["C1"] = "Q2"
    ws1["A2"] = "  本地算力  "
    ws1["B2"] = 128
    ws1["C2"] = 256
    ws1["A3"] = "总计"
    ws1["B3"] = "=SUM(B2:C2)"
    ws1["E2"] = "稀疏列E🙂"

    ws2 = wb.create_sheet("偏移工作表")
    ws2["C4"] = "从C4开始"
    ws2["D4"] = "=10+32"
    wb.save(xlsx_path)

    py_res = inbox_extract.parse_document(xlsx_path.read_bytes(), ".xlsx")
    rs_res = _run_rust_extract(rust_worker, xlsx_path, ".xlsx")
    assert rs_res == py_res
    assert "=SUM(B2:C2)" in rs_res["content"]
    assert "=10+32" in rs_res["content"]

    # Boolean formatting invariant (`t="b"` -> "TRUE"/"FALSE") cross-checked directly against Python
    bool_path = tmp_path / "openpyxl_booleans.xlsx"
    wb_bool = openpyxl.Workbook()
    ws_bool = wb_bool.active
    ws_bool.title = "Flags"
    ws_bool["A1"] = True
    ws_bool["B1"] = False
    wb_bool.save(bool_path)
    py_bool = inbox_extract.parse_document(bool_path.read_bytes(), ".xlsx")
    rs_bool = _run_rust_extract(rust_worker, bool_path, ".xlsx")
    assert rs_bool == py_bool
    assert "True\tFalse\n" in rs_bool["content"]


def test_real_python_docx_paragraphs_nested_tables_and_grid_offsets(
    rust_worker: Path, tmp_path: Path
):
    docx_path = tmp_path / "real_complex.docx"
    doc = Document()
    p = doc.add_paragraph()
    run = p.add_run("开篇段落🙂")
    run.add_tab()
    run.add_break()
    p.add_run("同段换行后文字")

    table = doc.add_table(rows=2, cols=3)
    table.cell(0, 0).text = "合并表头"
    table.cell(0, 0).merge(table.cell(0, 1))
    table.cell(0, 2).text = "右侧列"
    table.cell(1, 0).text = "多段首行"
    table.cell(1, 0).add_paragraph("多段次行")
    table.cell(1, 1).add_table(rows=1, cols=1).cell(0, 0).text = "内嵌表格内容"
    table.cell(1, 2).text = "普通末尾格"
    doc.add_paragraph("收尾保留尾部空格  ")
    doc.save(docx_path)

    py_res = inbox_extract.parse_document(docx_path.read_bytes(), ".docx")
    rs_res = _run_rust_extract(rust_worker, docx_path, ".docx")
    assert rs_res == py_res

    # Verify gridBefore / gridAfter column preservation parity (with context-managed ZipFile)
    sample_docx_bytes = (FIXTURES_DIR / "sample.docx").read_bytes()
    with zipfile.ZipFile(io.BytesIO(sample_docx_bytes)) as sample_zip:
        orig_document_xml = sample_zip.read("word/document.xml")

    grid_bytes = _rewrite_zip(
        sample_docx_bytes,
        {
            "word/document.xml": orig_document_xml.replace(
                b"<w:tr>",
                b'<w:tr><w:trPr><w:gridBefore w:val="1"/><w:gridAfter w:val="1"/></w:trPr>',
            )
        },
    )
    grid_path = tmp_path / "grid_offset.docx"
    grid_path.write_bytes(grid_bytes)
    assert _run_rust_extract(rust_worker, grid_path, ".docx") == inbox_extract.parse_document(
        grid_bytes, ".docx"
    )


def test_real_pypdf_multipage_encryption_page_cap_filters_and_stream_bomb(
    rust_worker: Path, tmp_path: Path
):
    # 1. Multi-page PDF with trailing blank page -> exact text + OCR warning parity
    multi_path = tmp_path / "multipage.pdf"
    writer = PdfWriter()
    sample_pdf_bytes = (FIXTURES_DIR / "sample.pdf").read_bytes()
    for page in PdfReader(io.BytesIO(sample_pdf_bytes)).pages:
        writer.add_page(page)
    writer.add_blank_page(width=200, height=200)
    with open(multi_path, "wb") as handle:
        writer.write(handle)

    py_multi = inbox_extract.parse_document(multi_path.read_bytes(), ".pdf")
    rs_multi = _run_rust_extract(rust_worker, multi_path, ".pdf")
    assert rs_multi == py_multi

    # 2. Encrypted PDF generated by pypdf -> cross-checked directly against Python parse_document
    enc_path = tmp_path / "encrypted.pdf"
    enc_writer = PdfWriter()
    enc_writer.add_blank_page(width=100, height=100)
    enc_writer.encrypt("synthetic-password")
    with open(enc_path, "wb") as handle:
        enc_writer.write(handle)
    with pytest.raises(inbox_extract.ExtractionError) as py_enc_err:
        inbox_extract.parse_document(enc_path.read_bytes(), ".pdf")
    rs_enc = _run_rust_extract(rust_worker, enc_path, ".pdf")
    assert rs_enc == {"error": "不支持加密的 PDF，请先解除密码"}
    assert rs_enc == {"error": str(py_enc_err.value)}

    # 3. >200-page PDF -> cross-checked directly against Python parse_document
    over_pages_path = tmp_path / "over_200_pages.pdf"
    many_writer = PdfWriter()
    for _ in range(201):
        many_writer.add_blank_page(width=72, height=72)
    with open(over_pages_path, "wb") as handle:
        many_writer.write(handle)
    with pytest.raises(inbox_extract.ExtractionError) as py_many_err:
        inbox_extract.parse_document(over_pages_path.read_bytes(), ".pdf")
    rs_many = _run_rust_extract(rust_worker, over_pages_path, ".pdf")
    assert rs_many == {"error": "PDF 超过 200 页，请拆分文件"}
    assert rs_many == {"error": str(py_many_err.value)}

    # 4. Compressed FlateDecode stream exceeding MAX_PDF_STREAM (8 MiB) -> rejected safely without OOM
    bomb_pdf_path = tmp_path / "stream_bomb.pdf"
    bomb_writer = PdfWriter()
    blank = bomb_writer.add_blank_page(width=100, height=100)
    huge_stream = DecodedStreamObject()
    huge_stream.set_data(b" " * (inbox_extract.MAX_PDF_STREAM + 4096))
    blank[NameObject("/Contents")] = bomb_writer._add_object(huge_stream.flate_encode())
    with open(bomb_pdf_path, "wb") as handle:
        bomb_writer.write(handle)
    with pytest.raises(inbox_extract.ExtractionError) as py_bomb_err:
        inbox_extract.parse_document(bomb_pdf_path.read_bytes(), ".pdf")
    rs_bomb = _run_rust_extract(rust_worker, bomb_pdf_path, ".pdf")
    assert rs_bomb == {"error": "PDF 解析资源或内容流大小超限，请拆分文件"}
    assert rs_bomb == {"error": str(py_bomb_err.value)}

    # 5. Bounded streaming filter pipeline parity (/ASCIIHexDecode, /ASCII85Decode, multi-filter chain)
    raw_content_ops = b"BT /F1 12 Tf 72 720 Td (Streaming filter parity OK) Tj ET"
    hex_pdf_bytes = _build_filtered_pdf("/ASCIIHexDecode", raw_content_ops.hex().encode("ascii") + b">")
    a85_pdf_bytes = _build_filtered_pdf("/ASCII85Decode", base64.a85encode(raw_content_ops, adobe=True))
    chain_pdf_bytes = _build_filtered_pdf(
        "[/ASCII85Decode /FlateDecode]",
        base64.a85encode(zlib.compress(raw_content_ops), adobe=True),
    )
    for label, pdf_bytes in [
        ("ascii_hex.pdf", hex_pdf_bytes),
        ("ascii_85.pdf", a85_pdf_bytes),
        ("chained_a85_flate.pdf", chain_pdf_bytes),
    ]:
        p = tmp_path / label
        p.write_bytes(pdf_bytes)
        assert _run_rust_extract(rust_worker, p, ".pdf") == inbox_extract.parse_document(
            pdf_bytes, ".pdf"
        )


def test_delimited_encodings_and_adversarial_office_rejections(
    rust_worker: Path, tmp_path: Path
):
    csv_path = tmp_path / "utf8_bom.csv"
    csv_bytes = '\ufeff名称,内容,空列\r\n"  前后空格  ","引号""和逗号,以及\r\n换行",\r\n'.encode(
        "utf-8"
    )
    csv_path.write_bytes(csv_bytes)
    assert _run_rust_extract(rust_worker, csv_path, ".csv") == inbox_extract.parse_document(
        csv_bytes, ".csv"
    )

    for enc in ("utf-16-le", "utf-16-be"):
        bom = b"\xff\xfe" if enc == "utf-16-le" else b"\xfe\xff"
        tsv_bytes = bom + "标题\t正文🙂\n第二行\t42".encode(enc)
        tsv_path = tmp_path / f"sample_{enc}.tsv"
        tsv_path.write_bytes(tsv_bytes)
        assert _run_rust_extract(rust_worker, tsv_path, ".tsv") == inbox_extract.parse_document(
            tsv_bytes, ".tsv"
        )

    bad_cases = [
        ("nul.csv", ".csv", b"a\0b", "表格包含 NUL，无法作为文本导入"),
        ("ctrl.tsv", ".tsv", b"a\x07b", "表格包含二进制控制字符，无法作为文本导入"),
        ("quote.csv", ".csv", b'"unterminated', "表格格式损坏，请检查分隔符和引号后重新导出"),
        (
            "ole2.docx",
            ".docx",
            b"\xd0\xcf\x11\xe0legacy",
            "文件已加密或使用旧版 Office 格式，请另存为未加密的 XLSX 或 DOCX",
        ),
        (
            "zip_bomb.docx",
            ".docx",
            _rewrite_zip(
                (FIXTURES_DIR / "sample.docx").read_bytes(),
                {"word/media/bomb.bin": b"A" * (2 * 1024 * 1024)},
            ),
            "Office 文件解压大小或压缩比例超限",
        ),
        (
            "xxe_utf16.xlsx",
            ".xlsx",
            _rewrite_zip(
                (FIXTURES_DIR / "sample.xlsx").read_bytes(),
                {
                    "xl/worksheets/sheet1.xml": (
                        '<?xml version="1.0" encoding="utf-16"?>'
                        '<!DOCTYPE x [<!ENTITY secret SYSTEM "file:///etc/passwd">]><x>&secret;</x>'
                    ).encode("utf-16")
                },
            ),
            "Office 文件包含不允许的 DTD 或 XML 实体",
        ),
        (
            "xxe_rels.docx",
            ".docx",
            _rewrite_zip(
                (FIXTURES_DIR / "sample.docx").read_bytes(),
                {
                    "_rels/.rels": (
                        b'<?xml version="1.0"?>'
                        b"<!DOCTYPE Relationships><Relationships/>"
                    )
                },
            ),
            "Office 文件包含不允许的 DTD 或 XML 实体",
        ),
    ]
    for name, ext, payload, expected_err in bad_cases:
        target = tmp_path / name
        target.write_bytes(payload)
        with pytest.raises(inbox_extract.ExtractionError) as py_err:
            inbox_extract.parse_document(payload, ext)
        assert str(py_err.value) == expected_err
        assert _run_rust_extract(rust_worker, target, ext) == {"error": str(py_err.value)}

    # Rust-hardened OOXML checks: non-.xml/.rels relationship Target and uppercase sheet path guard
    non_xml_rel_docx = _rewrite_zip(
        (FIXTURES_DIR / "sample.docx").read_bytes(),
        {
            "_rels/.rels": (
                b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                b'<Relationship Id="rId1" '
                b'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
                b'Target="word/media/evil.bin"/></Relationships>'
            ),
            "word/media/evil.bin": b"<w:document><w:body/></w:document>",
        },
    )
    non_xml_rel_path = tmp_path / "non_xml_rel.docx"
    non_xml_rel_path.write_bytes(non_xml_rel_docx)
    assert _run_rust_extract(rust_worker, non_xml_rel_path, ".docx") == {
        "error": "Office 文件内部路径无效"
    }

    upper_sheet_buf = io.BytesIO()
    with zipfile.ZipFile(upper_sheet_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "XL/Worksheets/Sheet1.XML",
            b'<worksheet><dimension ref="XFD1"/><sheetData/></worksheet>',
        )
    upper_sheet_path = tmp_path / "upper_sheet.xlsx"
    upper_sheet_path.write_bytes(upper_sheet_buf.getvalue())
    assert _run_rust_extract(rust_worker, upper_sheet_path, ".xlsx") == {
        "error": "Excel 工作表行列范围超限，请缩小使用区域或拆分文件"
    }


def test_inbox_doc_validation_privacy_stripping_and_batch_hash_parity(rust_worker: Path):
    # 1. Privacy source path normalization parity + fixed-point case-insensitive hardening
    raw_paths = [
        "/Users/alice/workspace/repo/server/main.py",
        "/home/bob/notes/paper.pdf",
        r"C:\Users\charlie\Documents\notes.md",
        "https://arxiv.org/abs/2501.01234?v=1#sec2",
        "file:///Users/alice/Desktop/draft.docx?x=1",
        "///../..",
        "  ",
    ]
    for raw in raw_paths:
        rs_norm = _run_rust_cmd(rust_worker, ["--normalize-path", raw])["normalized"]
        py_norm = inbox.normalize_safe_source_path(raw)
        assert rs_norm == py_norm, f"mismatch for {raw!r}: {rs_norm!r} != {py_norm!r}"

    for hardened_raw, expected_norm in [
        (r"C:\users\alice\note.md", "note.md"),
        ("file://localhost/Users/alice/note.md", "note.md"),
        ("file://localhost/C:/users/alice/note.md", "note.md"),
        ("//Users/alice/note.md", "note.md"),
        ("/./Users/alice/note.md", "note.md"),
        ("/Users/bob/home/alice/note.md", "note.md"),
        (r"C:\repo\src\..\app.ts", "repo/app.ts"),
        ("Users/../Users/alice/notes.md", "notes.md"),
        ("/home/bob/../alice/secret.md", "secret.md"),
        ("Users/alice/..", None),
        ("Users/alice/".rstrip("/") + "/" * 1 + ("Users/alice/" * 20) + "secret.md", None),
    ]:
        rs_hardened = _run_rust_cmd(rust_worker, ["--normalize-path", hardened_raw])["normalized"]
        assert rs_hardened == expected_norm, (
            f"hardened path mismatch for {hardened_raw!r}: {rs_hardened!r} != {expected_norm!r}"
        )

    # 2. Filename validation parity
    for fname in ["中文样例.CSV", "a.txt", "../a.csv", "C:a.csv", "a\\b.pdf"]:
        rs_fn = _run_rust_cmd(rust_worker, ["--validate-filename", fname])
        try:
            py_ext = inbox_extract.validate_filename(fname)
            assert rs_fn == {"extension": py_ext}
        except inbox_extract.ExtractionError as exc:
            assert rs_fn == {"error": str(exc)}

    # 3. Document validation, SHA-256 hash, and ASCII-escaped canonical batch hash parity
    valid_docs = [
        {
            "title": " 原标题 ",
            "content": " \r\n# 原始标题\r\n正文含 emoji🙂、制表符\t和末尾空格  \r\n",
            "source_kind": "file",
            "source_path": "资料/测试.md",
            "source_modified_at": "2026-10-20T12:34:56.789+08:00",
        },
        {
            "title": "粘贴资料",
            "content": "纯文本粘贴内容",
            "source_kind": "paste",
            "source_path": None,
            "source_modified_at": None,
        },
    ]
    for doc in valid_docs:
        py_doc = inbox.validate_document(doc)
        rs_doc = _run_rust_cmd(
            rust_worker, ["--validate-doc-stdin"], json.dumps(doc).encode("utf-8")
        )
        assert rs_doc == {
            "document": py_doc,
            "content_hash": inbox.document_hash(py_doc["content"]),
        }

    rs_batch = _run_rust_cmd(
        rust_worker, ["--batch-hash-stdin"], json.dumps(valid_docs).encode("utf-8")
    )
    assert rs_batch == {"content_hash": inbox._request_hash(valid_docs)}

    invalid_docs = [
        {"title": " ", "content": "ok", "source_kind": "paste"},
        {"title": "ok", "content": "   ", "source_kind": "paste"},
        {"title": "ok", "content": "x", "source_kind": "file", "source_path": None},
        {"title": "ok", "content": "x", "source_kind": "file", "source_path": "../escape.md"},
        {
            "title": "ok",
            "content": "x",
            "source_kind": "paste",
            "source_modified_at": "2026-02-30T12:00:00Z",
        },
    ]
    for bad in invalid_docs:
        with pytest.raises(SchemaError) as exc_info:
            inbox.validate_document(bad)
        rs_bad = _run_rust_cmd(
            rust_worker, ["--validate-doc-stdin"], json.dumps(bad).encode("utf-8")
        )
        assert rs_bad == {"error": str(exc_info.value)}
