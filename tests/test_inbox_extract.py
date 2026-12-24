"""Synthetic documents only; parser workers never open a database or call a model."""

import csv
import io
import json
import os
from pathlib import Path
import stat
import sys
import zipfile

from fastapi.testclient import TestClient
import psutil
import pytest

from server import inbox_extract as extract
from server.main import create_app
from server.plugins.inbox import module

FIXTURES = Path(__file__).parent / "fixtures" / "imports"


@pytest.fixture
def client(tmp_path):
    app = create_app(db_path=tmp_path / "extract.db", auth_password="pw", plugins=[module])
    with TestClient(app) as current:
        assert current.post("/api/login", json={"password": "pw"}).status_code == 200
        yield current


def upload(client, filename, content, **kwargs):
    return client.post("/api/inbox/extract", params={"filename": filename}, content=content,
                       headers={"content-type": "application/octet-stream", **kwargs})


def rewrite_zip(data, changes):
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            value = source.read(info)
            change = changes.get(info.filename)
            target.writestr(info.filename, change(value) if callable(change) else change if change is not None else value)
        for name, value in changes.items():
            if name not in source.namelist():
                target.writestr(name, value)
    return output.getvalue()


def pdf_bytes(*, pages=1, encrypted=False, source=False, compressed=None):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import DecodedStreamObject, NameObject

    writer = PdfWriter()
    if source:
        for page in PdfReader(FIXTURES / "sample.pdf").pages:
            writer.add_page(page)
    for _ in range(pages):
        page = writer.add_blank_page(width=100, height=100)
        if compressed is not None:
            stream = DecodedStreamObject()
            stream.set_data(compressed)
            page[NameObject("/Contents")] = writer._add_object(stream.flate_encode())
    if encrypted:
        writer.encrypt("synthetic password")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.mark.parametrize("extension", [".csv", ".tsv", ".xlsx", ".docx", ".pdf"])
def test_extract_real_formats_in_worker_is_read_only(client, extension):
    before = client.app.state.db._conn.total_changes
    response = upload(client, "中文样例" + extension.upper(), (FIXTURES / ("sample" + extension)).read_bytes())
    assert response.status_code == 200, response.text
    result = response.json()
    assert extension[1:].upper() in result["content"]
    assert result["warnings"] and all(isinstance(warning, str) for warning in result["warnings"])
    assert client.app.state.db._conn.total_changes == before
    assert client.get("/api/inbox").json() == {"documents": [], "batches": []}


def test_csv_preserves_cells_and_embedded_newlines():
    data = '\ufeff名称,内容,空列\r\n"  前后空格  ","引号""和逗号,以及\r\n换行",\r\n'.encode()
    actual = extract.parse_document(data, ".csv")
    rows = list(csv.reader(io.StringIO(actual["content"], newline=""), delimiter="\t"))
    assert rows == [["名称", "内容", "空列"], ["  前后空格  ", '引号"和逗号,以及\r\n换行', ""]]
    assert extract.parse_document("标题\t正文🙂".encode("utf-16"), ".tsv")["content"] == "标题\t正文🙂\n"


def test_xlsx_preserves_sheets_cells_and_formula_without_evaluation():
    result = extract.parse_document((FIXTURES / "sample.xlsx").read_bytes(), ".xlsx")
    text = result["content"]
    assert text.index("工作表：收集记录") < text.index("XLSX first sheet") < text.index("工作表：Second sheet")
    assert "  preserved spaces  \t\t42\n" in text
    assert "Cached formula\t=20+22" in text
    assert any("不执行" in warning for warning in result["warnings"])


def test_xlsx_false_dimensions_do_not_hide_cells():
    data = rewrite_zip((FIXTURES / "sample.xlsx").read_bytes(), {
        "xl/worksheets/sheet1.xml": lambda body: body.replace(b'A1:C2', b'A1:A1'),
    })
    assert "42" in extract.parse_document(data, ".xlsx")["content"]


def test_docx_preserves_paragraph_table_order_and_nested_tables():
    from docx import Document

    result = extract.parse_document((FIXTURES / "sample.docx").read_bytes(), ".docx")
    text = result["content"]
    assert text.index("opening paragraph") < text.index("table cell") < text.index("closing paragraph")
    assert "DOCX closing paragraph  \n" in text
    document = Document()
    table = document.add_table(rows=1, cols=1)
    table.cell(0, 0).add_table(rows=1, cols=1).cell(0, 0).text = "nested synthetic text"
    output = io.BytesIO()
    document.save(output)
    assert "nested synthetic text" in extract.parse_document(output.getvalue(), ".docx")["content"]


def test_docx_omitted_grid_cells_keep_column_positions():
    data = rewrite_zip((FIXTURES / "sample.docx").read_bytes(), {
        "word/document.xml": lambda body: body.replace(
            b"<w:tr>", b'<w:tr><w:trPr><w:gridBefore w:val="1"/><w:gridAfter w:val="1"/></w:trPr>'),
    })
    text = extract.parse_document(data, ".docx")["content"]
    assert "\n\tDOCX table cell\tTable value 42\t\n" in text


def test_pdf_keeps_page_numbers_and_warns_about_empty_pages():
    result = extract.parse_document(pdf_bytes(source=True), ".pdf")
    assert "## 第 1 页\nPDF first page" in result["content"]
    assert "## 第 2 页\nPDF second page" in result["content"]
    assert "## 第 3 页\n" in result["content"]
    assert any("第 3 页" in warning and "OCR" in warning for warning in result["warnings"])


def test_pdf_strips_latex_unmapped_nul_glyphs_with_warning(monkeypatch):
    from pypdf import PageObject

    original = PageObject.extract_text
    monkeypatch.setattr(PageObject, "extract_text", lambda self, *a, **kw: (original(self, *a, **kw) or "") + "\0π0.5")
    result = extract.parse_document((FIXTURES / "sample.pdf").read_bytes(), ".pdf")
    assert "\0" not in result["content"]
    assert "π0.5" in result["content"]
    assert any("空字形" in warning for warning in result["warnings"])


@pytest.mark.parametrize("extension,data,message", [
    (".csv", b"", "为空"), (".csv", b"\n, \n", "没有"),
    (".csv", b"\xffbad encoding", "编码"), (".csv", b"a\0b", "NUL"),
    (".csv", b"a\x01b", "控制字符"), (".tsv", b"a\x7fb", "控制字符"),
    (".csv", b'"unterminated', "损坏"),
    (".xlsx", b"not a zip", "损坏"), (".docx", b"not a zip", "损坏"),
    (".pdf", b"not a pdf", "损坏"),
    (".docx", b"\xd0\xcf\x11\xe0encrypted", "加密"),
])
def test_invalid_content_is_explicit(extension, data, message):
    with pytest.raises(extract.ExtractionError, match=message):
        extract.parse_document(data, extension)


@pytest.mark.parametrize("filename", ["a.txt", "../a.csv", "/a.csv", "C:a.csv", "a\\b.pdf", "a\0.csv", "a\ud800.csv"])
def test_invalid_filenames(filename):
    with pytest.raises(extract.ExtractionError):
        extract.validate_filename(filename)


def test_authenticated_binary_request_and_limits(client, monkeypatch):
    client.cookies.clear()
    assert upload(client, "sample.csv", b"test").status_code == 401
    client.post("/api/login", json={"password": "pw"})
    assert upload(client, "sample.csv", b"test", **{"content-type": "text/plain"}).status_code == 415
    assert upload(client, "sample.csv", b"x", **{"content-length": "9" * 5000}).status_code == 413
    assert upload(client, "sample.csv", b"x", **{"content-length": str(extract.MAX_UPLOAD + 1)}).status_code == 413
    monkeypatch.setattr(extract, "MAX_UPLOAD", 8)
    # No Content-Length: the streamed byte count must still enforce the limit.
    response = upload(client, "sample.csv", iter([b"1234", b"56789"]))
    assert response.status_code == 413
    assert client.get("/api/inbox").json() == {"documents": [], "batches": []}


def test_openapi_declares_binary_body_and_response(client):
    operation = client.get("/openapi.json").json()["paths"]["/api/inbox/extract"]["post"]
    assert operation["requestBody"]["content"]["application/octet-stream"]["schema"]["format"] == "binary"
    assert "ExtractResult" in operation["responses"]["200"]["content"]["application/json"]["schema"]["$ref"]


def test_temp_input_permissions_and_cleanup_on_error(client, monkeypatch):
    paths = []

    def failing(path, extension):
        paths.append(Path(path))
        if os.name != "nt":
            assert stat.S_IMODE(Path(path).stat().st_mode) == 0o600
        assert Path(path).read_bytes() == b"synthetic"
        raise extract.ExtractionError("模拟解析失败")

    monkeypatch.setattr(extract, "extract_file", failing)
    response = upload(client, "sample.csv", b"synthetic")
    assert response.status_code == 400
    assert response.json()["detail"] == "模拟解析失败"
    assert paths and not paths[0].exists() and not paths[0].parent.exists()


def test_busy_is_explicit_and_lock_recovers(client):
    assert extract._SLOT.acquire(blocking=False)
    try:
        assert upload(client, "sample.csv", b"synthetic").status_code == 429
    finally:
        extract._SLOT.release()
    assert upload(client, "sample.csv", b"synthetic").status_code == 200


@pytest.mark.parametrize("extension,member", [
    (".xlsx", "xl/worksheets/sheet1.xml"), (".docx", "word/document.xml"),
])
def test_office_rejects_dtd_entities_in_utf8_and_utf16(extension, member):
    source = (FIXTURES / ("sample" + extension)).read_bytes()
    for encoding in ("utf-8", "utf-16"):
        xml = '<?xml version="1.0" encoding="' + encoding + '"?><!DOCTYPE x [<!ENTITY secret SYSTEM "file:///not-read">]><x>&secret;</x>'
        data = rewrite_zip(source, {member: xml.encode(encoding)})
        with pytest.raises(extract.ExtractionError, match="DTD"):
            extract.parse_document(data, extension)


def test_zip_bomb_and_expanded_budget_are_rejected(monkeypatch):
    source = (FIXTURES / "sample.docx").read_bytes()
    bomb = rewrite_zip(source, {"word/media/bomb": b"A" * (2 * 1024 * 1024)})
    with pytest.raises(extract.ExtractionError, match="压缩比例"):
        extract.parse_document(bomb, ".docx")
    monkeypatch.setattr(extract, "MAX_ZIP_SIZE", 10)
    with pytest.raises(extract.ExtractionError, match="解压大小"):
        extract.parse_document(source, ".docx")


@pytest.mark.parametrize("replacement", [b"XFD1048576:XFD1048576", b"A0:C2", b"A1:ZZ2"])
def test_xlsx_declared_dimensions_are_bounded(replacement):
    data = rewrite_zip((FIXTURES / "sample.xlsx").read_bytes(), {
        "xl/worksheets/sheet1.xml": lambda body: body.replace(b"A1:C2", replacement),
    })
    with pytest.raises(extract.ExtractionError, match="超限|无效"):
        extract.parse_document(data, ".xlsx")


@pytest.mark.parametrize("old,new", [
    (b'r="C2"', b'r="XFD2"'), (b'<row r="2">', b'<row r="10000000000">'),
])
def test_xlsx_actual_coordinates_cannot_bypass_small_dimensions(old, new):
    data = rewrite_zip((FIXTURES / "sample.xlsx").read_bytes(), {
        "xl/worksheets/sheet1.xml": lambda body: body.replace(old, new),
    })
    with pytest.raises(extract.ExtractionError, match="超限"):
        extract.parse_document(data, ".xlsx")


def test_table_and_output_limits_do_not_truncate(monkeypatch):
    monkeypatch.setattr(extract, "MAX_COLUMNS", 2)
    with pytest.raises(extract.ExtractionError, match="列"):
        extract.parse_document(b"a,b,c", ".csv")
    monkeypatch.setattr(extract, "MAX_ROWS", 1)
    with pytest.raises(extract.ExtractionError, match="行数"):
        extract.parse_document(b"a\nb", ".csv")
    monkeypatch.setattr(extract, "MAX_CONTENT", 3)
    with pytest.raises(extract.ExtractionError, match="字符"):
        extract.parse_document(b"abcd", ".tsv")


def test_pdf_encryption_scan_page_and_stream_limits(monkeypatch):
    with pytest.raises(extract.ExtractionError, match="加密"):
        extract.parse_document(pdf_bytes(encrypted=True), ".pdf")
    with pytest.raises(extract.ExtractionError, match="OCR"):
        extract.parse_document(pdf_bytes(), ".pdf")
    monkeypatch.setattr(extract, "MAX_PAGES", 1)
    with pytest.raises(extract.ExtractionError, match="页|资源"):
        extract.parse_document(pdf_bytes(pages=2), ".pdf")
    monkeypatch.setattr(extract, "MAX_PDF_STREAM", 1024)
    with pytest.raises(extract.ExtractionError, match="超限"):
        extract.parse_document(pdf_bytes(compressed=b" " * 2048), ".pdf")


def test_pdf_parser_warnings_do_not_silently_drop_text(monkeypatch):
    import logging
    from pypdf import PageObject

    original = PageObject.extract_text

    def incomplete(self, *args, **kwargs):
        logging.getLogger("pypdf._page").warning("synthetic damaged XForm")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PageObject, "extract_text", incomplete)
    with pytest.raises(extract.ExtractionError, match="无法完整解析"):
        extract.parse_document((FIXTURES / "sample.pdf").read_bytes(), ".pdf")


@pytest.mark.parametrize("failure", ["timeout", "memory", "monitor"])
def test_real_worker_is_killed_and_reaped_on_resource_failure(tmp_path, monkeypatch, failure):
    pid_file = tmp_path / "pid"
    allocation = "data = bytearray(64 * 1024 * 1024); " if failure == "memory" else ""
    script = ("import os,pathlib,time; " + allocation
              + "pathlib.Path(%r).write_text(str(os.getpid())); time.sleep(60)") % str(pid_file)
    monkeypatch.setattr(extract, "_worker_command", lambda *_: [sys.executable, "-c", script])
    if failure == "timeout":
        monkeypatch.setattr(extract, "MAX_SECONDS", 0.4)
    elif failure == "memory":
        # Must detect the actual parser below Windows' small venv launcher.
        monkeypatch.setattr(extract, "MAX_RSS", 48 * 1024 * 1024)
        monkeypatch.setattr(extract, "MAX_SECONDS", 3)
    else:
        monkeypatch.setattr(extract.psutil, "Process", lambda *_: (_ for _ in ()).throw(psutil.AccessDenied()))
    expected = {"timeout": "秒", "memory": "内存", "monitor": "监控"}[failure]
    with pytest.raises(extract.ExtractionError, match=expected):
        extract.extract_file("unused", ".csv")
    if pid_file.exists():
        assert not psutil.pid_exists(int(pid_file.read_text()))
    assert extract._SLOT.acquire(blocking=False)
    extract._SLOT.release()


def test_worker_environment_has_no_server_or_model_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("PENSIEVE_AUTH_PASSWORD", "synthetic-private")
    monkeypatch.setenv("PENSIEVE_LLM_API_KEY", "synthetic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-other-key")
    script = ("import json,os; print(json.dumps({'content':','.join(sorted(k for k in os.environ "
              "if 'KEY' in k or 'PENSIEVE_' in k)), 'warnings':[]}))")
    monkeypatch.setattr(extract, "_worker_command", lambda *_: [sys.executable, "-c", script])
    assert extract.extract_file("unused", ".csv")["content"] == ""


def test_worker_failure_releases_lock_and_frozen_command(tmp_path, monkeypatch):
    monkeypatch.setattr(extract, "_worker_command", lambda *_: [str(tmp_path / "missing-program")])
    with pytest.raises(extract.ExtractionError, match="启动"):
        extract.extract_file("unused", ".csv")
    assert extract._SLOT.acquire(blocking=False)
    extract._SLOT.release()
    monkeypatch.undo()
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert extract._worker_command("input", ".pdf") == [sys.executable, "--inbox-extract-worker", "input", ".pdf"]
