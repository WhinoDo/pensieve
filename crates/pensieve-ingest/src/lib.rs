//! Pure-Rust bounded document extraction & inbox validation engine
//! (CSV, TSV, XLSX, DOCX, PDF + optional on-demand Pdfium helper discovery).

#![forbid(unsafe_code)]

pub mod delimited;
pub mod docx;
pub mod inbox_doc;
pub mod office_guard;
pub(crate) mod ooxml;
pub mod pdf;
pub(crate) mod pdf_filter;
pub mod pdf_plugin;
pub mod types;
pub mod xlsx;

#[cfg(test)]
mod tests_extract;
#[cfg(test)]
mod tests_inbox;
#[cfg(test)]
mod tests_office_pdf;

pub use delimited::{extract_delimited, DELIMITED_WARNING};
pub use docx::{extract_docx, DOCX_WARNING};
pub use inbox_doc::{
    batch_request_hash, document_hash, normalize_safe_source_path, validate_document,
    validate_timestamp, InboxValidationError, SourceKind, ValidatedInboxDocument,
};
pub use office_guard::{check_office_package, parse_excel_coordinate};
pub use pdf::{extract_pdf, extract_pdf_pure_rust, PDF_WARNING_BASE, PDF_WARNING_STRIPPED_NUL};
pub use pdf_plugin::{
    extract_pdf_via_helper, probe_pdfium_plugin, PdfiumDiscoverySource, PdfiumPluginStatus,
    PDFIUM_HELPER_ENV,
};
pub use types::{
    validate_filename, write_table_row, BoundedTextWriter, DocExtension, ExtractResult,
    ExtractionError, MAX_CELLS, MAX_COLUMNS, MAX_CONTENT, MAX_DOCUMENTS, MAX_DOCX_TABLE_DEPTH,
    MAX_MEMBER_SIZE, MAX_OUTPUT, MAX_PAGES, MAX_PDF_OPERATIONS, MAX_PDF_STREAM, MAX_ROWS,
    MAX_SECONDS, MAX_SHEETS, MAX_TOTAL_CONTENT, MAX_UPLOAD, MAX_XML_DEPTH, MAX_XML_ELEMENTS,
    MAX_ZIP_ENTRIES, MAX_ZIP_SIZE,
};
pub use xlsx::{extract_xlsx, XLSX_WARNING_CELLS, XLSX_WARNING_FORMULA};

/// Parses an untrusted document byte slice for the given [`DocExtension`], enforcing all
/// upload, archive, XML, table, page, stream, NUL, and Unicode character quotas.
///
/// Mirrors `server/inbox_extract.py::parse_document`.
pub fn parse_document(
    data: &[u8],
    extension: DocExtension,
) -> Result<ExtractResult, ExtractionError> {
    if data.len() > MAX_UPLOAD {
        return Err(ExtractionError::UploadTooLarge);
    }
    if data.is_empty() {
        return Err(ExtractionError::EmptyFile);
    }

    let result = match extension {
        DocExtension::Csv | DocExtension::Tsv => extract_delimited(data, extension)?,
        DocExtension::Xlsx => {
            check_office_package(data, DocExtension::Xlsx)?;
            extract_xlsx(data)?
        }
        DocExtension::Docx => {
            check_office_package(data, DocExtension::Docx)?;
            extract_docx(data)?
        }
        DocExtension::Pdf => extract_pdf(data)?,
    };

    if result.content.contains('\0') {
        return Err(ExtractionError::ExtractedTextContainsNul);
    }
    if result.content.chars().count() > MAX_CONTENT {
        return Err(ExtractionError::ContentTooLong);
    }
    Ok(result)
}

/// Validates `filename` and extracts bounded UTF-8 text from `data`.
pub fn parse_document_by_filename(
    filename: &str,
    data: &[u8],
) -> Result<ExtractResult, ExtractionError> {
    let extension = validate_filename(filename)?;
    parse_document(data, extension)
}

/// Parses `data` using a canonical dot-prefixed extension string (`".csv"`, `".tsv"`, `".xlsx"`, `".docx"`, `".pdf"`),
/// preserving the exact check ordering of `server/inbox_extract.py::parse_document(data, extension)`.
pub fn parse_document_by_ext_str(
    data: &[u8],
    extension: &str,
) -> Result<ExtractResult, ExtractionError> {
    if data.len() > MAX_UPLOAD {
        return Err(ExtractionError::UploadTooLarge);
    }
    if data.is_empty() {
        return Err(ExtractionError::EmptyFile);
    }
    let ext = DocExtension::parse_extension(extension)?;
    parse_document(data, ext)
}
