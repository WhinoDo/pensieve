//! Shared constants, error definitions, filename validation, and bounded Unicode text writer.

use std::path::Path;

use serde::{Deserialize, Serialize};
use thiserror::Error;

pub const MAX_UPLOAD: usize = 20 * 1024 * 1024;
pub const MAX_ZIP_SIZE: usize = 64 * 1024 * 1024;
pub const MAX_MEMBER_SIZE: usize = 16 * 1024 * 1024;
pub const MAX_PDF_STREAM: usize = 8 * 1024 * 1024;
pub const MAX_PAGES: usize = 200;
pub const MAX_SHEETS: usize = 32;
pub const MAX_ROWS: usize = 50_000;
pub const MAX_COLUMNS: usize = 256;
pub const MAX_CELLS: usize = 200_000;
pub const MAX_CONTENT: usize = 1_000_000;
pub const MAX_DOCUMENTS: usize = 500;
pub const MAX_TOTAL_CONTENT: usize = 10_000_000;

pub const MAX_ZIP_ENTRIES: usize = 2000;
pub const MAX_XML_DEPTH: usize = 128;
pub const MAX_XML_ELEMENTS: usize = 300_000;
pub const MAX_DOCX_TABLE_DEPTH: usize = 8;
pub const MAX_PDF_OPERATIONS: usize = 200_000;
pub const MAX_SECONDS: u64 = 20;
pub const MAX_OUTPUT: usize = MAX_CONTENT * 6 + 8192;

/// Supported document formats for bounded extraction.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, Serialize, Deserialize)]
pub enum DocExtension {
    #[serde(rename = ".csv")]
    Csv,
    #[serde(rename = ".tsv")]
    Tsv,
    #[serde(rename = ".xlsx")]
    Xlsx,
    #[serde(rename = ".docx")]
    Docx,
    #[serde(rename = ".pdf")]
    Pdf,
}

impl DocExtension {
    /// Returns the canonical lowercase dot-prefixed extension string.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Csv => ".csv",
            Self::Tsv => ".tsv",
            Self::Xlsx => ".xlsx",
            Self::Docx => ".docx",
            Self::Pdf => ".pdf",
        }
    }

    /// Parses an exact canonical dot-prefixed extension (matching `inbox_extract.py::EXTENSIONS`).
    pub fn parse_extension(ext: &str) -> Result<Self, ExtractionError> {
        match ext {
            ".csv" => Ok(Self::Csv),
            ".tsv" => Ok(Self::Tsv),
            ".xlsx" => Ok(Self::Xlsx),
            ".docx" => Ok(Self::Docx),
            ".pdf" => Ok(Self::Pdf),
            _ => Err(ExtractionError::UnsupportedFormat),
        }
    }
}

/// Extracted UTF-8 document text and user-facing Chinese warnings.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ExtractResult {
    pub content: String,
    pub warnings: Vec<String>,
}

/// Bounded document extraction error with exact Chinese user-facing messages matching `server/inbox_extract.py`.
#[derive(Debug, Clone, PartialEq, Eq, Error)]
pub enum ExtractionError {
    #[error("请提供文件名，不要包含目录或特殊字符")]
    InvalidFilename,
    #[error("文件名包含无效字符")]
    InvalidFilenameEncoding,
    #[error("仅支持 CSV、TSV、XLSX、DOCX 和 PDF 文本提取")]
    UnsupportedFilenameExtension,
    #[error("文件超过 20 MiB，请拆分文件")]
    UploadTooLarge,
    #[error("文件为空")]
    EmptyFile,
    #[error("不支持的文件格式")]
    UnsupportedFormat,
    #[error("提取后的正文超过 1,000,000 个字符，请拆分文件")]
    ContentTooLong,
    #[error("提取文字包含 NUL，无法导入")]
    ExtractedTextContainsNul,
    #[error("表格超过 256 列，请拆分文件")]
    TableTooManyColumns,
    #[error("表格编码无法识别，请另存为 UTF-8 或带 BOM 的 UTF-16 文件")]
    UnrecognizedTableEncoding,
    #[error("表格包含 NUL，无法作为文本导入")]
    TableContainsNul,
    #[error("表格包含二进制控制字符，无法作为文本导入")]
    TableContainsControlChars,
    #[error("表格行数或单元格数超限，请拆分文件")]
    TableRowsOrCellsExceeded,
    #[error("表格单元格超过 1,000,000 个字符，请拆分文件")]
    TableFieldTooLarge,
    #[error("表格格式损坏，请检查分隔符和引号后重新导出")]
    CorruptTableFormat,
    #[error("文件中没有可提取的文字")]
    EmptyExtractedText,
    #[error("Excel 单元格坐标无效")]
    InvalidExcelCoordinate,
    #[error("Excel 工作表行列范围超限，请缩小使用区域或拆分文件")]
    ExcelDimensionOutOfRange,
    #[error("文件已加密或使用旧版 Office 格式，请另存为未加密的 XLSX 或 DOCX")]
    EncryptedOrLegacyOffice,
    #[error("Office 文件解压大小或内部文件数量超限")]
    OfficeArchiveLimitExceeded,
    #[error("Office 文件内部路径无效")]
    InvalidOfficeMemberPath,
    #[error("不支持加密的 Office 文件，请先解除密码")]
    EncryptedOfficeArchive,
    #[error("Office 文件解压大小或压缩比例超限")]
    OfficeMemberRatioOrSizeExceeded,
    #[error("Excel 超过 32 张工作表，请拆分文件")]
    ExcelTooManySheets,
    #[error("Office 文件结构过于复杂，请拆分文件")]
    OfficeXmlTooComplex,
    #[error("Excel 行号超限或无效")]
    InvalidExcelRowNumber,
    #[error("Excel 单元格数量超限")]
    ExcelTooManyCells,
    #[error("Word 表格列范围超限或无效")]
    InvalidWordGridSpan,
    #[error("Office 文件包含不允许的 DTD 或 XML 实体")]
    DisallowedXmlDtdOrEntity,
    #[error("Excel 行数或单元格数超限，请拆分文件")]
    ExcelRowsOrCellsExceeded,
    #[error("Excel 中没有可提取的文字或数值")]
    EmptyExcelText,
    #[error("Word 嵌套表格过深")]
    WordNestedTableTooDeep,
    #[error("Word 表格行列范围超限")]
    WordTableDimensionsExceeded,
    #[error("Word 表格单元格数超限")]
    WordTableCellsExceeded,
    #[error("Word 正文中没有可提取的文字")]
    EmptyWordText,
    #[error("不支持加密的 PDF，请先解除密码")]
    EncryptedPdf,
    #[error("PDF 超过 200 页，请拆分文件")]
    PdfTooManyPages,
    #[error("PDF 解压后的内容流总大小超限")]
    PdfTotalStreamExceeded,
    #[error("PDF 解析资源或内容流大小超限，请拆分文件")]
    PdfResourceLimitExceeded,
    #[error("PDF 含有无法完整解析的内容，请重新导出或拆分文件")]
    PdfIncompleteParse,
    #[error("PDF 中没有可提取的文字；扫描件或图片 PDF 请先进行 OCR 文字识别")]
    EmptyPdfTextNeedsOcr,
    #[error("提取结果大小超限")]
    OutputTooLarge,
    #[error("文件解析超过 20 秒，请拆分文件后重试")]
    ParseTimeout,
    #[error("文件损坏、格式不匹配或无法提取文字，请重新导出后再试")]
    CorruptOrUnreadableFile,
    #[error("{0}")]
    Custom(String),
}

/// Validates an untrusted upload filename and extracts its [`DocExtension`].
///
/// Mirrors `server/inbox_extract.py::validate_filename`.
pub fn validate_filename(filename: &str) -> Result<DocExtension, ExtractionError> {
    let char_count = filename.chars().count();
    if filename.is_empty()
        || char_count > 300
        || filename == "."
        || filename == ".."
        || filename
            .chars()
            .any(|c| matches!(c, '/' | '\\' | ':' | '\0') || (c as u32) < 32)
    {
        return Err(ExtractionError::InvalidFilename);
    }

    // Match Python's Path(filename).suffix.lower(): a leading-dot-only name like ".csv"
    // has no stem and therefore has an empty suffix.
    let ext = Path::new(filename)
        .extension()
        .and_then(|s| s.to_str())
        .map(str::to_ascii_lowercase);

    match ext.as_deref() {
        Some("csv") => Ok(DocExtension::Csv),
        Some("tsv") => Ok(DocExtension::Tsv),
        Some("xlsx") => Ok(DocExtension::Xlsx),
        Some("docx") => Ok(DocExtension::Docx),
        Some("pdf") => Ok(DocExtension::Pdf),
        _ => Err(ExtractionError::UnsupportedFilenameExtension),
    }
}

/// Accumulates extracted UTF-8 text while enforcing a strict Unicode `char` count cap (`MAX_CONTENT`).
#[derive(Debug, Clone)]
pub struct BoundedTextWriter {
    buf: String,
    char_len: usize,
    max_chars: usize,
}

impl Default for BoundedTextWriter {
    fn default() -> Self {
        Self::new()
    }
}

impl BoundedTextWriter {
    /// Creates a new writer capped at [`MAX_CONTENT`] (1,000,000 Unicode characters).
    #[must_use]
    pub fn new() -> Self {
        Self::with_limit(MAX_CONTENT)
    }

    /// Creates a new writer with a custom character limit (useful for deterministic boundary tests).
    #[must_use]
    pub fn with_limit(max_chars: usize) -> Self {
        Self {
            buf: String::new(),
            char_len: 0,
            max_chars,
        }
    }

    /// Returns the accumulated Unicode scalar count.
    #[must_use]
    pub const fn char_len(&self) -> usize {
        self.char_len
    }

    /// Returns the maximum permitted Unicode scalar count.
    #[must_use]
    pub const fn max_chars(&self) -> usize {
        self.max_chars
    }

    pub(crate) fn exceeded_error(&self) -> ExtractionError {
        if self.max_chars == MAX_CONTENT {
            ExtractionError::ContentTooLong
        } else {
            ExtractionError::Custom(format!(
                "提取后的正文超过 {} 个字符，请拆分文件",
                format_thousands(self.max_chars)
            ))
        }
    }

    /// Appends `text` after verifying the total Unicode character count does not exceed `max_chars`.
    pub fn write_str(&mut self, text: &str) -> Result<usize, ExtractionError> {
        let added = text.chars().count();
        let next_len = self.char_len.saturating_add(added);
        if next_len > self.max_chars {
            return Err(self.exceeded_error());
        }
        self.char_len = next_len;
        self.buf.push_str(text);
        Ok(added)
    }

    /// Consumes the writer and returns the accumulated UTF-8 string.
    #[must_use]
    pub fn into_string(self) -> String {
        self.buf
    }
}

/// Writes a single row of cell strings in tab-delimited format with `\n` line terminator,
/// matching `server/inbox_extract.py::_table_row`.
///
/// Returns `Ok(true)` if at least one cell contains non-whitespace characters.
pub fn write_table_row<S: AsRef<str>>(
    output: &mut BoundedTextWriter,
    values: &[S],
) -> Result<bool, ExtractionError> {
    write_table_row_with_max_cols(output, values, MAX_COLUMNS)
}

pub(crate) fn write_table_row_with_max_cols<S: AsRef<str>>(
    output: &mut BoundedTextWriter,
    values: &[S],
    max_columns: usize,
) -> Result<bool, ExtractionError> {
    if values.len() > max_columns {
        if max_columns == MAX_COLUMNS {
            return Err(ExtractionError::TableTooManyColumns);
        }
        return Err(ExtractionError::Custom(format!(
            "表格超过 {max_columns} 列，请拆分文件"
        )));
    }
    if values.is_empty() {
        output.write_str("\n")?;
        return Ok(false);
    }

    let mut min_row_chars = values.len();
    for val in values {
        min_row_chars = min_row_chars.saturating_add(val.as_ref().chars().count());
        if output.char_len().saturating_add(min_row_chars) > output.max_chars() {
            return Err(output.exceeded_error());
        }
    }

    let mut row_bytes = Vec::new();
    {
        let mut wtr = csv::WriterBuilder::new()
            .delimiter(b'\t')
            .terminator(csv::Terminator::Any(b'\n'))
            .flexible(true)
            .from_writer(&mut row_bytes);
        wtr.write_record(values.iter().map(AsRef::as_ref))
            .map_err(|_| ExtractionError::CorruptTableFormat)?;
        wtr.flush()
            .map_err(|_| ExtractionError::CorruptTableFormat)?;
    }
    let row_str =
        std::str::from_utf8(&row_bytes).map_err(|_| ExtractionError::CorruptTableFormat)?;
    output.write_str(row_str)?;
    Ok(values.iter().any(|v| !v.as_ref().trim().is_empty()))
}

fn format_thousands(value: usize) -> String {
    let digits = value.to_string();
    let mut out = String::with_capacity(digits.len() + digits.len() / 3);
    for (idx, ch) in digits.chars().enumerate() {
        if idx > 0 && (digits.len() - idx).is_multiple_of(3) {
            out.push(',');
        }
        out.push(ch);
    }
    out
}
