//! Pure-Rust unit tests for XLSX formulas/sparse coordinates, DOCX nested tables & grid offsets,
//! PDF bounded extraction & `\0` math glyph stripping, and optional Pdfium helper discovery.

use std::io::Write;
use std::time::Duration;

use flate2::write::ZlibEncoder;
use flate2::Compression;

use lopdf::{dictionary, Document, Object, Stream};

use crate::ooxml::{parse_relationships, parse_shared_strings};
use crate::pdf::{extract_pdf_with_limits, PdfLimits};
use crate::pdf_filter::decode_pdf_stream_bounded;
use crate::pdf_plugin::extract_pdf_via_helper_with_limits;
use crate::tests_extract::build_zip;
use crate::{
    extract_docx, extract_pdf_via_helper, extract_xlsx, parse_document, parse_document_by_ext_str,
    probe_pdfium_plugin, DocExtension, ExtractionError, PdfiumDiscoverySource, PdfiumPluginStatus,
    PDF_WARNING_BASE, PDF_WARNING_STRIPPED_NUL,
};

fn build_minimal_pdf(page_streams: &[&[u8]], encrypted: bool) -> Vec<u8> {
    let mut objects: Vec<Vec<u8>> = vec![
        b"<< /Type /Catalog /Pages 2 0 R >>".to_vec(),
        Vec::new(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>".to_vec(),
    ];

    let mut kid_refs = Vec::new();
    for stream in page_streams {
        let page_obj_num = objects.len() + 1;
        let content_obj_num = objects.len() + 2;
        kid_refs.push(format!("{page_obj_num} 0 R"));
        let page_dict = if stream.is_empty() {
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] >>".to_vec()
        } else {
            format!(
                "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj_num} 0 R >>"
            )
            .into_bytes()
        };
        objects.push(page_dict);

        let mut stream_obj = format!("<< /Length {} >>\nstream\n", stream.len()).into_bytes();
        stream_obj.extend_from_slice(stream);
        stream_obj.extend_from_slice(b"\nendstream");
        objects.push(stream_obj);
    }

    objects[1] = format!(
        "<< /Type /Pages /Kids [{}] /Count {} >>",
        kid_refs.join(" "),
        page_streams.len()
    )
    .into_bytes();

    let encrypt_obj_num = if encrypted {
        let num = objects.len() + 1;
        objects.push(
            b"<< /Filter /Standard /V 1 /R 2 /O (00000000000000000000000000000000) /U (00000000000000000000000000000000) /P -4 >>".to_vec(),
        );
        Some(num)
    } else {
        None
    };

    let mut pdf = b"%PDF-1.4\n".to_vec();
    let mut offsets = vec![0usize];
    for (idx, body) in objects.iter().enumerate() {
        offsets.push(pdf.len());
        pdf.extend_from_slice(format!("{} 0 obj\n", idx + 1).as_bytes());
        pdf.extend_from_slice(body);
        pdf.extend_from_slice(b"\nendobj\n");
    }
    let xref_pos = pdf.len();
    pdf.extend_from_slice(format!("xref\n0 {}\n0000000000 65535 f \n", offsets.len()).as_bytes());
    for &off in &offsets[1..] {
        pdf.extend_from_slice(format!("{off:010} 00000 n \n").as_bytes());
    }
    let enc_entry = encrypt_obj_num
        .map(|n| format!(" /Encrypt {n} 0 R"))
        .unwrap_or_default();
    pdf.extend_from_slice(
        format!(
            "trailer\n<< /Size {} /Root 1 0 R{} >>\nstartxref\n{xref_pos}\n%%EOF\n",
            offsets.len(),
            enc_entry
        )
        .as_bytes(),
    );
    pdf
}

#[test]
fn xlsx_preserves_formulas_shared_strings_booleans_and_sparse_coordinates() {
    let xlsx = build_zip(&[
        (
            "xl/workbook.xml",
            r#"<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">
                <sheets>
                    <sheet name="预算 &amp; 公式" sheetId="1" r:id="rId1"/>
                    <sheet name="空表" sheetId="2" r:id="rId2"/>
                </sheets>
            </workbook>"#
                .as_bytes(),
        ),
        (
            "xl/_rels/workbook.xml.rels",
            br#"<Relationships>
                <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>
                <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet2.xml"/>
                <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>
            </Relationships>"#,
        ),
        (
            "xl/sharedStrings.xml",
            r#"<sst count="2" uniqueCount="2">
                <si><t>总计 &amp; 核对</t><rPh><t>ZONGJI</t></rPh></si>
                <si><r><t>富文本</t></r><r><t>拼接</t></r></si>
            </sst>"#
                .as_bytes(),
        ),
        (
            "xl/worksheets/sheet1.xml",
            br#"<worksheet><dimension ref="A1:A1"/><sheetData>
                <row r="1"><c r="A1"><v>10</v></c><c r="B1"><v>25</v></c><c r="C1" t="s"><v>0</v></c></row>
                <row r="3">
                    <c r="A3" t="b"><v>1</v></c>
                    <c r="B3" t="b"><v>0</v></c>
                    <c r="C3"><f>SUM(A1:B1)</f><v>999999</v></c>
                    <c r="D3" t="s"><v>1</v></c>
                </row>
            </sheetData></worksheet>"#,
        ),
        ("xl/worksheets/sheet2.xml", br#"<worksheet><sheetData/></worksheet>"#),
    ]);

    let res = parse_document(&xlsx, DocExtension::Xlsx).expect("parse synthetic xlsx");
    assert_eq!(
        res.content,
        "## 工作表：预算 & 公式\n10\t25\t总计 & 核对\t\n\t\t\t\nTrue\tFalse\t=SUM(A1:B1)\t富文本拼接\n\n## 工作表：空表\n\n"
    );

    let bad_coord = build_zip(&[(
        "xl/worksheets/sheet1.xml",
        br#"<worksheet><sheetData><row r="1"><c r="XFD1"><v>1</v></c></row></sheetData></worksheet>"#,
    )]);
    assert_eq!(
        parse_document(&bad_coord, DocExtension::Xlsx).expect_err("XFD1"),
        ExtractionError::ExcelDimensionOutOfRange
    );
}

#[test]
fn docx_handles_grid_before_after_nested_tables_and_depth_limit() {
    let docx = build_zip(&[(
        "word/document.xml",
        r#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
            <w:p><w:r><w:t>首段</w:t><w:tab/><w:br/><w:t>第二行</w:t></w:r><w:del><w:r><w:delText>已删除修订</w:delText></w:r></w:del></w:p>
            <w:tbl>
                <w:tblGrid><w:gridCol/><w:gridCol/><w:gridCol/><w:gridCol/></w:tblGrid>
                <w:tr>
                    <w:trPr><w:gridBefore w:val="1"/><w:gridAfter w:val="1"/></w:trPr>
                    <w:tc><w:p><w:r><w:t>单元格A</w:t></w:r></w:p><w:p><w:r><w:t>A第二段</w:t></w:r></w:p></w:tc>
                    <w:tc><w:tbl><w:tr><w:tc><w:p><w:r><w:t>内嵌表文字</w:t></w:r></w:p></w:tc></w:tr></w:tbl></w:tc>
                </w:tr>
            </w:tbl>
        </w:body></w:document>"#
            .as_bytes(),
    )]);

    let res = parse_document(&docx, DocExtension::Docx).expect("parse synthetic docx");
    assert_eq!(
        res.content,
        "首段\t\n第二行\n\t\"单元格A\nA第二段\"\t内嵌表文字\t\n"
    );
    assert!(!res.content.contains("已删除修订"));

    let mut deep_xml = String::from(
        r#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>"#,
    );
    for _ in 0..9 {
        deep_xml.push_str("<w:tbl><w:tr><w:tc>");
    }
    deep_xml.push_str("<w:p><w:r><w:t>too deep</w:t></w:r></w:p>");
    for _ in 0..9 {
        deep_xml.push_str("</w:tc></w:tr></w:tbl>");
    }
    deep_xml.push_str("</w:body></w:document>");
    let deep_docx = build_zip(&[("word/document.xml", deep_xml.as_bytes())]);
    assert_eq!(
        parse_document(&deep_docx, DocExtension::Docx).expect_err("depth 9"),
        ExtractionError::WordNestedTableTooDeep
    );
}

#[test]
fn pdf_strips_nul_glyphs_warns_empty_pages_and_enforces_security_limits() {
    let pdf = build_minimal_pdf(
        &[
            b"BT /F1 12 Tf 72 720 Td (Formula: a\\000+b=c) Tj (Second line via quote op) ' ET",
            b"",
        ],
        false,
    );
    let res = parse_document(&pdf, DocExtension::Pdf).expect("parse pdf with nul & empty page");
    assert!(!res.content.contains('\0'));
    assert!(res
        .content
        .contains("## 第 1 页\nFormula: a+b=c\nSecond line via quote op\n\n"));
    assert!(res.content.contains("## 第 2 页\n\n\n"));
    assert_eq!(
        res.warnings,
        vec![
            PDF_WARNING_BASE.to_string(),
            PDF_WARNING_STRIPPED_NUL.to_string(),
            "第 2 页没有可提取文字，可能需要 OCR 文字识别。".to_string(),
        ]
    );

    let blank_pdf = build_minimal_pdf(&[b""], false);
    assert_eq!(
        parse_document(&blank_pdf, DocExtension::Pdf).expect_err("blank pdf"),
        ExtractionError::EmptyPdfTextNeedsOcr
    );

    let encrypted_pdf = build_minimal_pdf(&[b"BT /F1 12 Tf (secret) Tj ET"], true);
    assert_eq!(
        parse_document(&encrypted_pdf, DocExtension::Pdf).expect_err("encrypted pdf"),
        ExtractionError::EncryptedPdf
    );

    let many_streams: Vec<&[u8]> = vec![b"BT /F1 12 Tf (p) Tj ET"; 201];
    let over_200_pdf = build_minimal_pdf(&many_streams, false);
    assert_eq!(
        parse_document(&over_200_pdf, DocExtension::Pdf).expect_err("201 pages"),
        ExtractionError::PdfTooManyPages
    );

    let stream_pdf = build_minimal_pdf(&[&vec![b' '; 2048]], false);
    assert_eq!(
        extract_pdf_with_limits(
            &stream_pdf,
            PdfLimits {
                max_pdf_stream: 1024,
                ..PdfLimits::default()
            }
        )
        .expect_err("stream > 1024"),
        ExtractionError::PdfResourceLimitExceeded
    );

    assert_eq!(
        parse_document_by_ext_str(b"hello", ".unknown").expect_err("bad ext"),
        ExtractionError::UnsupportedFormat
    );
}

#[test]
fn pdfium_plugin_discovery_is_safe_and_optional() {
    let temp = tempfile::tempdir().expect("tempdir");
    assert_eq!(
        probe_pdfium_plugin(Some(temp.path())),
        PdfiumPluginStatus::NotInstalled
    );

    let plugin_dir = temp.path().join("plugins").join("pdfium");
    std::fs::create_dir_all(&plugin_dir).expect("mkdir plugin_dir");
    let helper_name = if cfg!(windows) {
        "pensieve-pdfium-helper.exe"
    } else {
        "pensieve-pdfium-helper"
    };
    let helper_path = plugin_dir.join(helper_name);
    std::fs::create_dir(&helper_path).expect("create fake dir");
    assert!(matches!(
        probe_pdfium_plugin(Some(temp.path())),
        PdfiumPluginStatus::Invalid { .. }
    ));
    std::fs::remove_dir(&helper_path).expect("rmdir");

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::write(
            &helper_path,
            "#!/bin/sh\nprintf '{\"content\":\"## 第 1 页\\\\nPdfium helper text\\\\n\\\\n\",\"warnings\":[\"helper ok\"]}'\n",
        )
        .expect("write mock helper");
        let mut perms = std::fs::metadata(&helper_path).expect("meta").permissions();
        perms.set_mode(0o755);
        std::fs::set_permissions(&helper_path, perms).expect("chmod");

        assert_eq!(
            probe_pdfium_plugin(Some(temp.path())),
            PdfiumPluginStatus::Available {
                helper_path: helper_path.clone(),
                source: PdfiumDiscoverySource::DataDirPlugin,
            }
        );

        let delegated = extract_pdf_via_helper(&helper_path, b"%PDF-1.4 mock").expect("delegate");
        assert_eq!(delegated.content, "## 第 1 页\nPdfium helper text\n\n");
        assert_eq!(delegated.warnings, vec!["helper ok"]);

        // Wall-clock timeout kills hung helper cleanly
        let slow_helper = plugin_dir.join("slow-helper");
        std::fs::write(&slow_helper, "#!/bin/sh\nsleep 5\n").expect("write slow helper");
        let mut slow_perms = std::fs::metadata(&slow_helper).expect("meta").permissions();
        slow_perms.set_mode(0o755);
        std::fs::set_permissions(&slow_helper, slow_perms).expect("chmod slow");
        assert_eq!(
            extract_pdf_via_helper_with_limits(
                &slow_helper,
                b"%PDF-1.4 mock",
                Duration::from_millis(80),
                1024,
            )
            .expect_err("must time out"),
            ExtractionError::ParseTimeout
        );

        // Oversized stdout kills runaway helper immediately with OutputTooLarge
        let noisy_helper = plugin_dir.join("noisy-helper");
        std::fs::write(
            &noisy_helper,
            "#!/bin/sh\nhead -c 4096 /dev/zero | tr '\\0' 'x'\nsleep 5\n",
        )
        .expect("write noisy helper");
        let mut noisy_perms = std::fs::metadata(&noisy_helper)
            .expect("meta")
            .permissions();
        noisy_perms.set_mode(0o755);
        std::fs::set_permissions(&noisy_helper, noisy_perms).expect("chmod noisy");
        assert_eq!(
            extract_pdf_via_helper_with_limits(
                &noisy_helper,
                b"%PDF-1.4 mock",
                Duration::from_secs(3),
                512,
            )
            .expect_err("must cap output"),
            ExtractionError::OutputTooLarge
        );
    }
}

fn build_filtered_single_page_pdf(
    filter_expr: &str,
    encoded_stream: &[u8],
    declared_len: i64,
) -> Vec<u8> {
    let mut objects: Vec<Vec<u8>> = vec![
        b"<< /Type /Catalog /Pages 2 0 R >>".to_vec(),
        b"<< /Type /Pages /Kids [4 0 R] /Count 1 >>".to_vec(),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>".to_vec(),
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> /Contents 5 0 R >>".to_vec(),
    ];
    let filter_part = if filter_expr.is_empty() {
        String::new()
    } else {
        format!(" /Filter {filter_expr}")
    };
    let mut stream_obj =
        format!("<< /Length {declared_len}{filter_part} >>\nstream\n").into_bytes();
    stream_obj.extend_from_slice(encoded_stream);
    stream_obj.extend_from_slice(b"\nendstream");
    objects.push(stream_obj);

    let mut pdf = b"%PDF-1.4\n".to_vec();
    let mut offsets = vec![0usize];
    for (idx, body) in objects.iter().enumerate() {
        offsets.push(pdf.len());
        pdf.extend_from_slice(format!("{} 0 obj\n", idx + 1).as_bytes());
        pdf.extend_from_slice(body);
        pdf.extend_from_slice(b"\nendobj\n");
    }
    let xref_pos = pdf.len();
    pdf.extend_from_slice(format!("xref\n0 {}\n0000000000 65535 f \n", offsets.len()).as_bytes());
    for &off in &offsets[1..] {
        pdf.extend_from_slice(format!("{off:010} 00000 n \n").as_bytes());
    }
    pdf.extend_from_slice(
        format!(
            "trailer\n<< /Size {} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n",
            offsets.len()
        )
        .as_bytes(),
    );
    pdf
}

fn encode_ascii85(data: &[u8]) -> Vec<u8> {
    let mut out = Vec::new();
    for chunk in data.chunks(4) {
        if chunk.len() == 4 && chunk == [0, 0, 0, 0] {
            out.push(b'z');
            continue;
        }
        let mut buf = [0u8; 4];
        buf[..chunk.len()].copy_from_slice(chunk);
        let mut val = u32::from_be_bytes(buf) as u64;
        let mut digits = [0u8; 5];
        for slot in digits.iter_mut().rev() {
            *slot = (val % 85) as u8 + b'!';
            val /= 85;
        }
        out.extend_from_slice(&digits[..chunk.len() + 1]);
    }
    out.extend_from_slice(b"~>");
    out
}

#[test]
fn pdf_bounded_filter_pipeline_handles_flate_hex_ascii85_chains_and_rejects_bombs() {
    let raw_ops = b"BT /F1 12 Tf 72 720 Td (Bounded filter pipeline OK) Tj ET";

    // 1) /ASCIIHexDecode
    let mut hex_encoded = hex::encode(raw_ops).into_bytes();
    hex_encoded.push(b'>');
    let hex_pdf =
        build_filtered_single_page_pdf("/ASCIIHexDecode", &hex_encoded, hex_encoded.len() as i64);
    let hex_res = parse_document(&hex_pdf, DocExtension::Pdf).expect("ASCIIHexDecode");
    assert!(hex_res.content.contains("Bounded filter pipeline OK"));

    // 2) /ASCII85Decode (both raw `...~>` and Adobe-framed `<~...~>`)
    let a85_encoded = encode_ascii85(raw_ops);
    let a85_pdf =
        build_filtered_single_page_pdf("/ASCII85Decode", &a85_encoded, a85_encoded.len() as i64);
    let a85_res = parse_document(&a85_pdf, DocExtension::Pdf).expect("ASCII85Decode");
    assert!(a85_res.content.contains("Bounded filter pipeline OK"));
    let mut adobe_a85 = b"<~".to_vec();
    adobe_a85.extend_from_slice(&a85_encoded);
    let adobe_pdf =
        build_filtered_single_page_pdf("/ASCII85Decode", &adobe_a85, adobe_a85.len() as i64);
    assert!(parse_document(&adobe_pdf, DocExtension::Pdf)
        .expect("Adobe <~...~> ASCII85Decode")
        .content
        .contains("Bounded filter pipeline OK"));

    // 3) Multi-filter chain: [/ASCII85Decode /FlateDecode]
    let mut zlib_enc = ZlibEncoder::new(Vec::new(), Compression::default());
    zlib_enc.write_all(raw_ops).expect("zlib write");
    let deflated = zlib_enc.finish().expect("zlib finish");
    let chained = encode_ascii85(&deflated);
    let chain_pdf = build_filtered_single_page_pdf(
        "[/ASCII85Decode /FlateDecode]",
        &chained,
        chained.len() as i64,
    );
    let chain_res = parse_document(&chain_pdf, DocExtension::Pdf).expect("multi-filter chain");
    assert!(chain_res.content.contains("Bounded filter pipeline OK"));

    // 4) Unsupported filter rejected cleanly without uncapped fallthrough
    let unsup_pdf = build_filtered_single_page_pdf("/LZWDecode", b"1234", 4);
    assert_eq!(
        parse_document(&unsup_pdf, DocExtension::Pdf).expect_err("unsupported LZW"),
        ExtractionError::PdfIncompleteParse
    );

    // 5) Over-budget compressed stream rejected cleanly before RAM amplification
    let mut bomb_enc = ZlibEncoder::new(Vec::new(), Compression::best());
    bomb_enc.write_all(&vec![b' '; 8192]).expect("bomb write");
    let bomb_bytes = bomb_enc.finish().expect("bomb finish");
    let bomb_pdf =
        build_filtered_single_page_pdf("/FlateDecode", &bomb_bytes, bomb_bytes.len() as i64);
    assert_eq!(
        extract_pdf_with_limits(
            &bomb_pdf,
            PdfLimits {
                max_pdf_stream: 1024,
                ..PdfLimits::default()
            }
        )
        .expect_err("flate > 1024"),
        ExtractionError::PdfResourceLimitExceeded
    );

    // 6) Negative or oversized declared /Length rejected via usize::try_from
    let empty_doc = Document::with_version("1.4");
    let mut neg_stream = Stream::new(dictionary! {}, raw_ops.to_vec());
    neg_stream.dict.set("Length", Object::Integer(-5));
    assert_eq!(
        decode_pdf_stream_bounded(&empty_doc, &neg_stream, 1024).expect_err("negative length"),
        ExtractionError::PdfResourceLimitExceeded
    );
    let mut over_stream = Stream::new(dictionary! {}, raw_ops.to_vec());
    over_stream.dict.set("Length", Object::Integer(4096));
    assert_eq!(
        decode_pdf_stream_bounded(&empty_doc, &over_stream, 1024)
            .expect_err("declared Length > max_pdf_stream"),
        ExtractionError::PdfResourceLimitExceeded
    );
}

#[test]
fn ooxml_guards_uppercase_sheets_non_xml_rel_targets_doctype_and_grid_span_amplification() {
    // 1) Case-insensitive `XL/Worksheets/Sheet1.XML` must still enforce sheet dimension/cell guards
    let upper_bad_sheet = build_zip(&[(
        "XL/Worksheets/Sheet1.XML",
        br#"<worksheet><dimension ref="XFD1"/><sheetData/></worksheet>"#,
    )]);
    assert_eq!(
        parse_document(&upper_bad_sheet, DocExtension::Xlsx).expect_err("uppercase sheet guard"),
        ExtractionError::ExcelDimensionOutOfRange
    );

    // 2) Relationship `Target` pointing to non-.xml/.rels member must be rejected
    let bad_docx_rel = build_zip(&[
        (
            "_rels/.rels",
            br#"<Relationships><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/media/payload.bin"/></Relationships>"#,
        ),
        (
            "word/media/payload.bin",
            br#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>bypass</w:t></w:r></w:p></w:body></w:document>"#,
        ),
    ]);
    assert_eq!(
        parse_document(&bad_docx_rel, DocExtension::Docx).expect_err("non-xml docx rel target"),
        ExtractionError::InvalidOfficeMemberPath
    );

    let bad_xlsx_rel = build_zip(&[
        (
            "xl/workbook.xml",
            br#"<workbook xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="S1" sheetId="1" r:id="rId1"/></sheets></workbook>"#,
        ),
        (
            "xl/_rels/workbook.xml.rels",
            br#"<Relationships><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="media/sheet1.bin"/></Relationships>"#,
        ),
        (
            "xl/media/sheet1.bin",
            br#"<worksheet><sheetData><row r="1"><c r="A1" t="inlineStr"><is><t>bypass</t></is></c></row></sheetData></worksheet>"#,
        ),
    ]);
    assert_eq!(
        parse_document(&bad_xlsx_rel, DocExtension::Xlsx).expect_err("non-xml xlsx rel target"),
        ExtractionError::InvalidOfficeMemberPath
    );

    // 3) Direct `Event::DocType` rejection in `ooxml.rs`, `xlsx.rs`, and `docx.rs`
    assert_eq!(
        parse_relationships("<!DOCTYPE Relationships><Relationships/>", "")
            .expect_err("rels doctype"),
        ExtractionError::DisallowedXmlDtdOrEntity
    );
    assert_eq!(
        parse_shared_strings("<!DOCTYPE sst><sst/>").expect_err("sst doctype"),
        ExtractionError::DisallowedXmlDtdOrEntity
    );
    let doctype_docx = build_zip(&[(
        "word/document.xml",
        br#"<!DOCTYPE document><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body/></w:document>"#,
    )]);
    assert_eq!(
        extract_docx(&doctype_docx).expect_err("direct extract_docx doctype"),
        ExtractionError::DisallowedXmlDtdOrEntity
    );
    let doctype_xlsx = build_zip(&[
        (
            "xl/workbook.xml",
            br#"<workbook><sheets><sheet name="S1" sheetId="1"/></sheets></workbook>"#,
        ),
        (
            "xl/worksheets/sheet1.xml",
            br#"<!DOCTYPE worksheet><worksheet><sheetData/></worksheet>"#,
        ),
    ]);
    assert_eq!(
        extract_xlsx(&doctype_xlsx).expect_err("direct extract_xlsx doctype"),
        ExtractionError::DisallowedXmlDtdOrEntity
    );

    // 4) Zero-amplification DOCX `grid_span` / `gridBefore` + `gridAfter` > MAX_COLUMNS checks
    let over_cols_docx = build_zip(&[(
        "word/document.xml",
        br#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
            <w:tbl><w:tr>
                <w:trPr><w:gridBefore w:val="200"/><w:gridAfter w:val="100"/></w:trPr>
                <w:tc><w:p><w:r><w:t>x</w:t></w:r></w:p></w:tc>
            </w:tr></w:tbl>
        </w:body></w:document>"#,
    )]);
    assert_eq!(
        parse_document(&over_cols_docx, DocExtension::Docx).expect_err("gridBefore+gridAfter>256"),
        ExtractionError::WordTableDimensionsExceeded
    );

    let big_cell = "A".repeat(10_000);
    let span_overflow_xml = format!(
        r#"<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>
            <w:tbl><w:tr>
                <w:tc><w:tcPr><w:gridSpan w:val="256"/></w:tcPr><w:p><w:r><w:t>{big_cell}</w:t></w:r></w:p></w:tc>
            </w:tr></w:tbl>
        </w:body></w:document>"#
    );
    let span_overflow_docx = build_zip(&[("word/document.xml", span_overflow_xml.as_bytes())]);
    assert_eq!(
        parse_document(&span_overflow_docx, DocExtension::Docx).expect_err("256 * 10k > 1M chars"),
        ExtractionError::ContentTooLong
    );
}
