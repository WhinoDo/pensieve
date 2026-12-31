//! Pure-Rust unit tests for filename validation, `BoundedTextWriter`, CSV/TSV delimited decoding,
//! and Office ZIP/XML security guards.

use std::io::Write;
use std::path::PathBuf;

use zip::write::SimpleFileOptions;
use zip::{CompressionMethod, ZipWriter};

use crate::delimited::{extract_delimited_with_limits, DelimitedLimits};
use crate::office_guard::{check_office_package_with_limits, OfficeGuardLimits};
use crate::{
    parse_document, parse_document_by_filename, validate_filename, BoundedTextWriter, DocExtension,
    ExtractionError, DELIMITED_WARNING, DOCX_WARNING, PDF_WARNING_BASE, XLSX_WARNING_CELLS,
    XLSX_WARNING_FORMULA,
};

pub(crate) fn fixtures_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/imports")
}

pub(crate) fn build_zip(entries: &[(&str, &[u8])]) -> Vec<u8> {
    let mut cursor = std::io::Cursor::new(Vec::new());
    {
        let mut writer = ZipWriter::new(&mut cursor);
        let opts = SimpleFileOptions::default().compression_method(CompressionMethod::Deflated);
        for &(name, body) in entries {
            writer.start_file(name, opts).expect("start zip entry");
            writer.write_all(body).expect("write zip entry");
        }
        writer.finish().expect("finish zip");
    }
    cursor.into_inner()
}

pub(crate) fn encode_utf16_with_bom(text: &str, little_endian: bool) -> Vec<u8> {
    let mut out = if little_endian {
        vec![0xFF, 0xFE]
    } else {
        vec![0xFE, 0xFF]
    };
    for unit in text.encode_utf16() {
        let bytes = if little_endian {
            unit.to_le_bytes()
        } else {
            unit.to_be_bytes()
        };
        out.extend_from_slice(&bytes);
    }
    out
}

#[test]
fn validate_filename_accepts_supported_and_rejects_unsafe() {
    assert_eq!(validate_filename("中文样例.CSV"), Ok(DocExtension::Csv));
    assert_eq!(validate_filename("data.Tsv"), Ok(DocExtension::Tsv));
    assert_eq!(validate_filename("sheet.XLSX"), Ok(DocExtension::Xlsx));
    assert_eq!(validate_filename("notes.Docx"), Ok(DocExtension::Docx));
    assert_eq!(validate_filename("paper.PDF"), Ok(DocExtension::Pdf));

    for bad in [
        "",
        ".",
        "..",
        "../a.csv",
        "/a.csv",
        "C:a.csv",
        "a\\b.pdf",
        "a\0.csv",
        "a\x1f.csv",
    ] {
        let err = validate_filename(bad).expect_err("must reject unsafe filename");
        assert_eq!(err.to_string(), "请提供文件名，不要包含目录或特殊字符");
    }

    let over_300 = format!("{}.csv", "汉".repeat(297));
    assert_eq!(
        validate_filename(&over_300).expect_err("301 chars"),
        ExtractionError::InvalidFilename
    );

    for bad_ext in ["a.txt", ".csv", "README", "archive.zip"] {
        let err = validate_filename(bad_ext).expect_err("unsupported ext");
        assert_eq!(
            err.to_string(),
            "仅支持 CSV、TSV、XLSX、DOCX 和 PDF 文本提取"
        );
    }
}

#[test]
fn bounded_text_writer_counts_unicode_chars_not_utf8_bytes() {
    let mut writer = BoundedTextWriter::with_limit(5);
    assert_eq!(writer.write_str("你好🙂世界"), Ok(5));
    assert_eq!(writer.char_len(), 5);
    let err = writer.write_str("!").expect_err("6th char must fail");
    assert!(err.to_string().contains("超过 5 个字符"));

    let mut full = BoundedTextWriter::new();
    let million = "中".repeat(1_000_000);
    assert_eq!(full.write_str(&million), Ok(1_000_000));
    let err = full.write_str("a").expect_err("1,000,001st char must fail");
    assert_eq!(
        err.to_string(),
        "提取后的正文超过 1,000,000 个字符，请拆分文件"
    );
}

#[test]
fn sample_fixtures_match_python_reference_outputs() {
    let dir = fixtures_dir();

    let csv_res = parse_document_by_filename(
        "sample.CSV",
        &std::fs::read(dir.join("sample.csv")).expect("read sample.csv"),
    )
    .expect("parse sample.csv");
    assert_eq!(
        csv_res.content,
        "topic\tdetail\nCSV synthetic source\t逗号,保留\nmultiline\t\"first line\r\nsecond line\"\n"
    );
    assert_eq!(csv_res.warnings, vec![DELIMITED_WARNING]);

    let tsv_res = parse_document(
        &std::fs::read(dir.join("sample.tsv")).expect("read sample.tsv"),
        DocExtension::Tsv,
    )
    .expect("parse sample.tsv");
    assert_eq!(
        tsv_res.content,
        "topic\tdetail\nTSV synthetic source\t制表符样例🙂\namount\t42\n"
    );

    let xlsx_res = parse_document(
        &std::fs::read(dir.join("sample.xlsx")).expect("read sample.xlsx"),
        DocExtension::Xlsx,
    )
    .expect("parse sample.xlsx");
    assert_eq!(
        xlsx_res.content,
        "## 工作表：收集记录\nXLSX first sheet\t人工样例🙂\t\n  preserved spaces  \t\t42\n\n## 工作表：Second sheet\nXLSX second sheet\t\nCached formula\t=20+22\n\n"
    );
    assert_eq!(
        xlsx_res.warnings,
        vec![XLSX_WARNING_CELLS, XLSX_WARNING_FORMULA]
    );

    let docx_res = parse_document(
        &std::fs::read(dir.join("sample.docx")).expect("read sample.docx"),
        DocExtension::Docx,
    )
    .expect("parse sample.docx");
    assert_eq!(
        docx_res.content,
        "DOCX opening paragraph 人工样例🙂\nDOCX table cell\tTable value 42\nDOCX closing paragraph  \n"
    );
    assert_eq!(docx_res.warnings, vec![DOCX_WARNING]);

    let pdf_res = parse_document(
        &std::fs::read(dir.join("sample.pdf")).expect("read sample.pdf"),
        DocExtension::Pdf,
    )
    .expect("parse sample.pdf");
    assert_eq!(
        pdf_res.content,
        "## 第 1 页\nPDF first page synthetic source\n\n## 第 2 页\nPDF second page synthetic source\n\n"
    );
    assert_eq!(pdf_res.warnings, vec![PDF_WARNING_BASE]);
}

#[test]
fn delimited_handles_utf16_bom_and_rejects_nul_control_and_corrupt_quotes() {
    let utf16_le = encode_utf16_with_bom("标题\t正文🙂", true);
    let utf16_be = encode_utf16_with_bom("标题\t正文🙂", false);
    assert_eq!(
        parse_document(&utf16_le, DocExtension::Tsv)
            .expect("utf16le")
            .content,
        "标题\t正文🙂\n"
    );
    assert_eq!(
        parse_document(&utf16_be, DocExtension::Tsv)
            .expect("utf16be")
            .content,
        "标题\t正文🙂\n"
    );

    let csv_bom = "\u{feff}名称,内容,空列\r\n\"  前后空格  \",\"引号\"\"和逗号,以及\r\n换行\",\r\n";
    let res = parse_document(csv_bom.as_bytes(), DocExtension::Csv).expect("csv bom");
    assert_eq!(
        res.content,
        "名称\t内容\t空列\n  前后空格  \t\"引号\"\"和逗号,以及\r\n换行\"\t\n"
    );

    assert_eq!(
        parse_document(b"", DocExtension::Csv).expect_err("empty"),
        ExtractionError::EmptyFile
    );
    assert_eq!(
        parse_document(b"\n, \n", DocExtension::Csv).expect_err("blank cells"),
        ExtractionError::EmptyExtractedText
    );
    assert_eq!(
        parse_document(b"\xffbad", DocExtension::Csv).expect_err("bad utf8"),
        ExtractionError::UnrecognizedTableEncoding
    );
    assert_eq!(
        parse_document(b"\xff\xfe\x00\xd8", DocExtension::Tsv).expect_err("unpaired surrogate"),
        ExtractionError::UnrecognizedTableEncoding
    );
    assert_eq!(
        parse_document(b"a\0b", DocExtension::Csv).expect_err("nul"),
        ExtractionError::TableContainsNul
    );
    assert_eq!(
        parse_document(b"a\x01b", DocExtension::Csv).expect_err("ctrl 0x01"),
        ExtractionError::TableContainsControlChars
    );
    assert_eq!(
        parse_document(b"a\x7fb", DocExtension::Tsv).expect_err("ctrl 0x7f"),
        ExtractionError::TableContainsControlChars
    );
    assert_eq!(
        parse_document(b"\"unterminated", DocExtension::Csv).expect_err("unterminated quote"),
        ExtractionError::CorruptTableFormat
    );
    assert_eq!(
        parse_document(b"\"a\"b,c", DocExtension::Csv).expect_err("trailing char after quote"),
        ExtractionError::CorruptTableFormat
    );

    assert_eq!(
        extract_delimited_with_limits(
            b"a,b,c",
            DocExtension::Csv,
            DelimitedLimits {
                max_columns: 2,
                ..DelimitedLimits::default()
            }
        )
        .expect_err("col cap")
        .to_string(),
        "表格超过 2 列，请拆分文件"
    );
    assert_eq!(
        extract_delimited_with_limits(
            b"a\nb",
            DocExtension::Csv,
            DelimitedLimits {
                max_rows: 1,
                ..DelimitedLimits::default()
            }
        )
        .expect_err("row cap"),
        ExtractionError::TableRowsOrCellsExceeded
    );
}

#[test]
fn office_guard_rejects_ole2_zip_bombs_xxe_dtd_and_path_traversal() {
    assert_eq!(
        parse_document(b"\xD0\xCF\x11\xE0legacy-or-encrypted", DocExtension::Docx)
            .expect_err("ole2"),
        ExtractionError::EncryptedOrLegacyOffice
    );
    assert_eq!(
        parse_document(b"not a zip", DocExtension::Xlsx).expect_err("not zip"),
        ExtractionError::CorruptOrUnreadableFile
    );

    let traversal = build_zip(&[("../evil.xml", b"<x/>")]);
    assert_eq!(
        parse_document(&traversal, DocExtension::Docx).expect_err("traversal"),
        ExtractionError::InvalidOfficeMemberPath
    );

    let bomb_payload = vec![b'A'; 2 * 1024 * 1024];
    let bomb_zip = build_zip(&[("word/media/bomb.bin", &bomb_payload)]);
    assert_eq!(
        parse_document(&bomb_zip, DocExtension::Docx).expect_err("zip bomb"),
        ExtractionError::OfficeMemberRatioOrSizeExceeded
    );

    let small_zip = build_zip(&[("word/document.xml", b"<w:document><w:body/></w:document>")]);
    assert_eq!(
        check_office_package_with_limits(
            &small_zip,
            DocExtension::Docx,
            OfficeGuardLimits {
                max_zip_size: 10,
                ..OfficeGuardLimits::default()
            }
        )
        .expect_err("zip budget"),
        ExtractionError::OfficeArchiveLimitExceeded
    );

    let xxe = "<?xml version=\"1.0\"?><!DOCTYPE x [<!ENTITY secret SYSTEM \"file:///etc/passwd\">]><x>&secret;</x>";
    for payload in [
        xxe.as_bytes().to_vec(),
        encode_utf16_with_bom(xxe, true),
        encode_utf16_with_bom(xxe, false),
    ] {
        let zip_xlsx = build_zip(&[("xl/worksheets/sheet1.xml", &payload)]);
        let zip_docx = build_zip(&[("word/document.xml", &payload)]);
        assert_eq!(
            parse_document(&zip_xlsx, DocExtension::Xlsx).expect_err("xlsx xxe"),
            ExtractionError::DisallowedXmlDtdOrEntity
        );
        assert_eq!(
            parse_document(&zip_docx, DocExtension::Docx).expect_err("docx xxe"),
            ExtractionError::DisallowedXmlDtdOrEntity
        );
    }
}
