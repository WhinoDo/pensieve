//! Pure-Rust 100% safe-Rust PDF extraction engine (`lopdf` + bounded streaming filter pipeline + fallback operator decoding).
//!
//! Enforces `MAX_PDF_STREAM` per stream, `MAX_ZIP_SIZE` cumulative streams, `<= MAX_PAGES (200)`,
//! encrypted PDF rejection, single-pass bounded stream decoding without uncapped `decompressed_content()`,
//! fallback `Tj`/`TJ`/`'`/`"` operator decoding, and LaTeX/Type1 `\0` glyph stripping.

use std::collections::BTreeMap;
use std::io::Cursor;

use lopdf::content::{Content, Operation};
use lopdf::{Document, Object, ObjectId};

use crate::pdf_filter::{decode_pdf_stream_bounded, validate_declared_stream_length};
use crate::pdf_plugin::{
    extract_pdf_via_helper, probe_pdfium_plugin, PdfiumDiscoverySource, PdfiumPluginStatus,
};
use crate::types::{
    BoundedTextWriter, ExtractResult, ExtractionError, MAX_CONTENT, MAX_PAGES, MAX_PDF_OPERATIONS,
    MAX_PDF_STREAM, MAX_ZIP_SIZE,
};

pub const PDF_WARNING_BASE: &str =
    "仅提取 PDF 文字并标注页码，不保存原文件、图片或原版式；复杂排版的阅读顺序可能不同。";
pub const PDF_WARNING_STRIPPED_NUL: &str = "已自动剔除 PDF 数学或特殊字体中未映射的空字形字符。";

#[derive(Debug, Clone, Copy)]
pub(crate) struct PdfLimits {
    pub max_pages: usize,
    pub max_pdf_stream: usize,
    pub max_total_stream_bytes: usize,
    pub max_operations: usize,
    pub max_content: usize,
}

impl Default for PdfLimits {
    fn default() -> Self {
        Self {
            max_pages: MAX_PAGES,
            max_pdf_stream: MAX_PDF_STREAM,
            max_total_stream_bytes: MAX_ZIP_SIZE,
            max_operations: MAX_PDF_OPERATIONS,
            max_content: MAX_CONTENT,
        }
    }
}

/// Extracts text from PDF bytes, delegating to an explicitly configured external Pdfium helper
/// if `PENSIEVE_PDFIUM_HELPER_BIN` points to a valid executable, or using the default pure-Rust engine.
pub fn extract_pdf(data: &[u8]) -> Result<ExtractResult, ExtractionError> {
    if let PdfiumPluginStatus::Available {
        helper_path,
        source: PdfiumDiscoverySource::EnvVar,
    } = probe_pdfium_plugin(None)
    {
        return extract_pdf_via_helper(&helper_path, data);
    }
    extract_pdf_pure_rust(data)
}

/// Runs the 100% pure-Rust `lopdf` bounded PDF extraction engine unconditionally.
pub fn extract_pdf_pure_rust(data: &[u8]) -> Result<ExtractResult, ExtractionError> {
    extract_pdf_with_limits(data, PdfLimits::default())
}

pub(crate) fn extract_pdf_with_limits(
    data: &[u8],
    limits: PdfLimits,
) -> Result<ExtractResult, ExtractionError> {
    let mut doc = match Document::load_from(Cursor::new(data)) {
        Ok(doc) => doc,
        Err(_) => {
            if data.starts_with(b"%PDF-") && data.windows(8).any(|w| w == b"/Encrypt") {
                return Err(ExtractionError::EncryptedPdf);
            }
            return Err(ExtractionError::CorruptOrUnreadableFile);
        }
    };

    if doc.is_encrypted() {
        return Err(ExtractionError::EncryptedPdf);
    }

    let pages: BTreeMap<u32, ObjectId> = doc.get_pages();
    if pages.len() > limits.max_pages {
        if limits.max_pages == MAX_PAGES {
            return Err(ExtractionError::PdfTooManyPages);
        }
        return Err(ExtractionError::Custom(format!(
            "PDF 超过 {} 页，请拆分文件",
            limits.max_pages
        )));
    }
    if pages.is_empty() {
        return Err(ExtractionError::EmptyPdfTextNeedsOcr);
    }

    // Decode every non-image stream in `doc` once through our bounded filter pipeline and store
    // the decoded raw bytes in-place (clearing `/Filter` and `/DecodeParms`), eliminating any
    // double decompression or uncapped `lopdf::Stream::decompressed_content()` execution.
    predecode_all_document_streams(&mut doc, &limits)?;

    let mut output = BoundedTextWriter::with_limit(limits.max_content);
    let mut has_text = false;
    let mut stripped_nul_glyphs = false;
    let mut empty_pages = Vec::new();
    let mut total_stream_bytes = 0usize;
    let mut total_operations = 0usize;

    for (idx, (&page_num, &page_id)) in pages.iter().enumerate() {
        let display_page = idx + 1;
        let page_content_bytes =
            collect_bounded_page_content(&doc, page_id, &limits, &mut total_stream_bytes)?;

        let decoded_ops = if page_content_bytes.is_empty() {
            Vec::new()
        } else {
            let content = Content::decode(&page_content_bytes)
                .map_err(|_| ExtractionError::PdfIncompleteParse)?;
            total_operations = total_operations.saturating_add(content.operations.len());
            if total_operations > limits.max_operations {
                return Err(ExtractionError::PdfResourceLimitExceeded);
            }
            content.operations
        };

        let (mut page_text, raw_nul_seen) = extract_single_page_text(&doc, page_num, &decoded_ops);
        if raw_nul_seen || page_text.contains('\0') {
            stripped_nul_glyphs = true;
            page_text = page_text.replace('\0', "");
        }

        if !page_text.trim().is_empty() {
            has_text = true;
        } else {
            empty_pages.push(display_page.to_string());
        }

        output.write_str(&format!("## 第 {display_page} 页\n{page_text}\n\n"))?;
    }

    if !has_text {
        return Err(ExtractionError::EmptyPdfTextNeedsOcr);
    }

    let mut warnings = vec![PDF_WARNING_BASE.to_string()];
    if stripped_nul_glyphs {
        warnings.push(PDF_WARNING_STRIPPED_NUL.to_string());
    }
    if !empty_pages.is_empty() {
        warnings.push(format!(
            "第 {} 页没有可提取文字，可能需要 OCR 文字识别。",
            empty_pages.join(", ")
        ));
    }

    Ok(ExtractResult {
        content: output.into_string(),
        warnings,
    })
}

fn predecode_all_document_streams(
    doc: &mut Document,
    limits: &PdfLimits,
) -> Result<(), ExtractionError> {
    let object_ids: Vec<ObjectId> = doc.objects.keys().copied().collect();
    let mut total_decoded_work = 0usize;

    for obj_id in object_ids {
        let decoded_opt = {
            let Some(object) = doc.objects.get(&obj_id) else {
                continue;
            };
            let Ok(stream) = object.as_stream() else {
                continue;
            };
            if stream.dict.get(b"Subtype").and_then(Object::as_name).ok() == Some(b"Image") {
                validate_declared_stream_length(doc, &stream.dict, limits.max_pdf_stream)?;
                continue;
            }
            let has_filter = stream
                .dict
                .get(b"Filter")
                .is_ok_and(|f| !matches!(f, Object::Null));
            let decoded = decode_pdf_stream_bounded(doc, stream, limits.max_pdf_stream)?;
            total_decoded_work = total_decoded_work.saturating_add(decoded.len());
            if total_decoded_work > limits.max_total_stream_bytes {
                return Err(ExtractionError::PdfTotalStreamExceeded);
            }
            if has_filter {
                Some(decoded)
            } else {
                None
            }
        };

        if let Some(decoded) = decoded_opt {
            if let Some(Object::Stream(ref mut stream)) = doc.objects.get_mut(&obj_id) {
                let len_i64 = i64::try_from(decoded.len()).unwrap_or(0);
                stream.content = decoded;
                stream.dict.remove(b"Filter");
                stream.dict.remove(b"DecodeParms");
                stream.dict.remove(b"DP");
                stream.dict.set(b"Length", Object::Integer(len_i64));
            }
        }
    }
    Ok(())
}

fn collect_bounded_page_content(
    doc: &Document,
    page_id: ObjectId,
    limits: &PdfLimits,
    total_stream_bytes: &mut usize,
) -> Result<Vec<u8>, ExtractionError> {
    let stream_ids = doc.get_page_contents(page_id);
    let mut combined = Vec::new();
    for stream_id in stream_ids {
        let Ok(stream) = doc.get_object(stream_id).and_then(Object::as_stream) else {
            continue;
        };
        if stream
            .dict
            .get(b"Filter")
            .is_ok_and(|f| !matches!(f, Object::Null))
        {
            return Err(ExtractionError::PdfIncompleteParse);
        }
        let decoded = &stream.content;
        if decoded.len() > limits.max_pdf_stream {
            return Err(ExtractionError::PdfResourceLimitExceeded);
        }
        *total_stream_bytes = total_stream_bytes.saturating_add(decoded.len());
        if *total_stream_bytes > limits.max_total_stream_bytes {
            return Err(ExtractionError::PdfTotalStreamExceeded);
        }
        if !combined.is_empty() && !combined.ends_with(b"\n") && !combined.ends_with(b" ") {
            combined.push(b'\n');
        }
        combined.extend_from_slice(decoded);
    }
    Ok(combined)
}

fn extract_single_page_text(
    doc: &Document,
    page_num: u32,
    operations: &[Operation],
) -> (String, bool) {
    let (fallback_text, raw_nul_seen, has_quote_ops) = decode_operations_fallback(operations);
    if !has_quote_ops {
        if let Ok(primary) = doc.extract_text(&[page_num]) {
            let trimmed = primary.strip_suffix('\n').unwrap_or(&primary).to_string();
            if !trimmed.trim().is_empty() || fallback_text.trim().is_empty() {
                return (trimmed, raw_nul_seen);
            }
        }
    }
    (fallback_text, raw_nul_seen)
}

fn decode_operations_fallback(operations: &[Operation]) -> (String, bool, bool) {
    let mut out = String::new();
    let mut raw_nul_seen = false;
    let mut has_quote_ops = false;

    for op in operations {
        match op.operator.as_str() {
            "Tj" | "TJ" => append_pdf_operands(&op.operands, &mut out, &mut raw_nul_seen),
            "'" => {
                has_quote_ops = true;
                if !out.is_empty() && !out.ends_with('\n') {
                    out.push('\n');
                }
                append_pdf_operands(&op.operands, &mut out, &mut raw_nul_seen);
            }
            "\"" => {
                has_quote_ops = true;
                if !out.is_empty() && !out.ends_with('\n') {
                    out.push('\n');
                }
                if let Some(last) = op.operands.last() {
                    append_pdf_operands(std::slice::from_ref(last), &mut out, &mut raw_nul_seen);
                }
            }
            "T*" | "ET" if !out.is_empty() && !out.ends_with('\n') => out.push('\n'),
            "Td" | "TD" if op.operands.len() >= 2 => {
                let dy = match &op.operands[1] {
                    Object::Real(r) => *r,
                    Object::Integer(i) => *i as f32,
                    _ => 0.0,
                };
                if dy.abs() > 0.5 && !out.is_empty() && !out.ends_with('\n') {
                    out.push('\n');
                }
            }
            _ => {}
        }
    }

    if let Some(stripped) = out.strip_suffix('\n') {
        out.truncate(stripped.len());
    }
    (out, raw_nul_seen, has_quote_ops)
}

fn append_pdf_operands(operands: &[Object], out: &mut String, raw_nul_seen: &mut bool) {
    for operand in operands {
        match operand {
            Object::String(bytes, _) => {
                let (decoded, had_nul) = decode_pdf_string_bytes(bytes);
                *raw_nul_seen |= had_nul;
                out.push_str(&decoded);
            }
            Object::Array(items) => {
                for item in items {
                    match item {
                        Object::String(bytes, _) => {
                            let (decoded, had_nul) = decode_pdf_string_bytes(bytes);
                            *raw_nul_seen |= had_nul;
                            out.push_str(&decoded);
                        }
                        Object::Integer(kern) if *kern < -100 => out.push(' '),
                        Object::Real(kern) if *kern < -100.0 => out.push(' '),
                        _ => {}
                    }
                }
            }
            _ => {}
        }
    }
}

fn decode_pdf_string_bytes(bytes: &[u8]) -> (String, bool) {
    if let Some(rest) = bytes.strip_prefix(b"\xFE\xFF") {
        let mut had_nul = false;
        let units: Vec<u16> = rest
            .chunks(2)
            .map(|chunk| {
                let unit = if chunk.len() == 2 {
                    u16::from_be_bytes([chunk[0], chunk[1]])
                } else {
                    u16::from_be_bytes([chunk[0], 0])
                };
                had_nul |= unit == 0;
                unit
            })
            .collect();
        return (String::from_utf16_lossy(&units), had_nul);
    }

    let had_nul = bytes.contains(&0);
    if let Some(rest) = bytes.strip_prefix(b"\xEF\xBB\xBF") {
        if let Ok(utf8) = std::str::from_utf8(rest) {
            return (utf8.to_string(), had_nul);
        }
    }
    if let Ok(utf8) = std::str::from_utf8(bytes) {
        return (utf8.to_string(), had_nul);
    }
    (bytes.iter().map(|&b| char::from(b)).collect(), had_nul)
}
