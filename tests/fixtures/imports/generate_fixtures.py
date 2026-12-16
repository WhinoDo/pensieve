"""Rebuild these tiny, synthetic import files using only the Python standard library.

Run ``python tests/fixtures/imports/generate_fixtures.py [destination]``.
No fixture contains personal data, macros, embedded files or external references.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


def _zip(entries: dict[str, str]) -> bytes:
    result = io.BytesIO()
    with ZipFile(result, "w") as archive:
        for name, xml in entries.items():
            entry = ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            entry.compress_type = ZIP_DEFLATED
            archive.writestr(entry, xml.encode("utf-8"))
    return result.getvalue()


_RELATIONSHIPS = "http://schemas.openxmlformats.org/package/2006/relationships"
_OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_CONTENT_TYPES = "http://schemas.openxmlformats.org/package/2006/content-types"
_SHEET = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_WORD = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def xlsx_bytes() -> bytes:
    return _zip({
        "[Content_Types].xml": f"""<Types xmlns="{_CONTENT_TYPES}">
          <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
          <Default Extension="xml" ContentType="application/xml"/>
          <Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>
          <Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
          <Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>
        </Types>""",
        "_rels/.rels": f'<Relationships xmlns="{_RELATIONSHIPS}"><Relationship Id="rId1" Type="{_OFFICE}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f"""<workbook xmlns="{_SHEET}" xmlns:r="{_OFFICE}"><sheets>
          <sheet name="收集记录" sheetId="1" r:id="rId1"/>
          <sheet name="Second sheet" sheetId="2" r:id="rId2"/>
        </sheets></workbook>""",
        "xl/_rels/workbook.xml.rels": f"""<Relationships xmlns="{_RELATIONSHIPS}">
          <Relationship Id="rId1" Type="{_OFFICE}/worksheet" Target="worksheets/sheet1.xml"/>
          <Relationship Id="rId2" Type="{_OFFICE}/worksheet" Target="worksheets/sheet2.xml"/>
        </Relationships>""",
        "xl/worksheets/sheet1.xml": f"""<worksheet xmlns="{_SHEET}"><dimension ref="A1:C2"/><sheetData>
          <row r="1"><c r="A1" t="inlineStr"><is><t>XLSX first sheet</t></is></c><c r="B1" t="inlineStr"><is><t>人工样例🙂</t></is></c></row>
          <row r="2"><c r="A2" t="inlineStr"><is><t xml:space="preserve">  preserved spaces  </t></is></c><c r="C2"><v>42</v></c></row>
        </sheetData></worksheet>""",
        "xl/worksheets/sheet2.xml": f"""<worksheet xmlns="{_SHEET}"><dimension ref="A1:B2"/><sheetData>
          <row r="1"><c r="A1" t="inlineStr"><is><t>XLSX second sheet</t></is></c></row>
          <row r="2"><c r="A2" t="inlineStr"><is><t>Cached formula</t></is></c><c r="B2"><f>20+22</f><v>42</v></c></row>
        </sheetData></worksheet>""",
    })


def docx_bytes() -> bytes:
    return _zip({
        "[Content_Types].xml": f"""<Types xmlns="{_CONTENT_TYPES}">
          <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
          <Default Extension="xml" ContentType="application/xml"/>
          <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
        </Types>""",
        "_rels/.rels": f'<Relationships xmlns="{_RELATIONSHIPS}"><Relationship Id="rId1" Type="{_OFFICE}/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": f"""<w:document xmlns:w="{_WORD}"><w:body>
          <w:p><w:r><w:t>DOCX opening paragraph 人工样例🙂</w:t></w:r></w:p>
          <w:tbl><w:tblPr/><w:tblGrid><w:gridCol w:w="2400"/><w:gridCol w:w="2400"/></w:tblGrid>
            <w:tr><w:tc><w:tcPr/><w:p><w:r><w:t>DOCX table cell</w:t></w:r></w:p></w:tc>
              <w:tc><w:tcPr/><w:p><w:r><w:t>Table value 42</w:t></w:r></w:p></w:tc></w:tr>
          </w:tbl>
          <w:p><w:r><w:t xml:space="preserve">DOCX closing paragraph  </w:t></w:r></w:p>
          <w:sectPr><w:pgSz w:w="12240" w:h="15840"/></w:sectPr>
        </w:body></w:document>""",
    })


def pdf_bytes() -> bytes:
    streams = [
        b"BT /F1 12 Tf 72 720 Td (PDF first page synthetic source) Tj ET\n",
        b"BT /F1 12 Tf 72 720 Td (PDF second page synthetic source) Tj ET\n",
    ]
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        *[f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"endstream" for stream in streams],
    ]
    result = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, content in enumerate(objects, 1):
        offsets.append(len(result))
        result.extend(f"{number} 0 obj\n".encode() + content + b"\nendobj\n")
    xref = len(result)
    result.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        result.extend(f"{offset:010d} 00000 n \n".encode())
    result.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(result)


def fixture_files() -> dict[str, bytes]:
    return {
        "sample.csv": 'topic,detail\r\nCSV synthetic source,"逗号,保留"\r\nmultiline,"first line\r\nsecond line"\r\n'.encode("utf-8"),
        "sample.tsv": "topic\tdetail\r\nTSV synthetic source\t制表符样例🙂\r\namount\t42\r\n".encode("utf-8"),
        "sample.xlsx": xlsx_bytes(),
        "sample.docx": docx_bytes(),
        "sample.pdf": pdf_bytes(),
    }


def write_fixtures(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for name, content in fixture_files().items():
        (destination / name).write_bytes(content)


if __name__ == "__main__":
    write_fixtures(Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).parent)
