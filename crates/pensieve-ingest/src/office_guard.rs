//! Pre-extraction Office OpenXML ZIP archive & streaming `quick-xml` security guard.
//!
//! Defends against OLE2/encrypted packages, ZIP bombs (declared and actual decompressed byte budgets),
//! path traversal, XXE (`<!DOCTYPE` / `<!ENTITY` / custom entity references in UTF-8 or UTF-16),
//! XML structural complexity bombs, and Excel/Word coordinate overflows.

use std::borrow::Cow;
use std::collections::HashSet;
use std::io::{self, Cursor, Read};

use quick_xml::events::{BytesRef, BytesStart, Event};
use quick_xml::Reader;
use zip::result::ZipError;
use zip::ZipArchive;

use crate::delimited::decode_utf16_bytes;
use crate::ooxml::{ensure_allowed_xml_target, get_attr_local_value, get_attr_value};
use crate::types::{
    DocExtension, ExtractionError, MAX_CELLS, MAX_COLUMNS, MAX_MEMBER_SIZE, MAX_ROWS, MAX_SHEETS,
    MAX_XML_DEPTH, MAX_XML_ELEMENTS, MAX_ZIP_ENTRIES, MAX_ZIP_SIZE,
};

#[derive(Debug, Clone, Copy)]
pub(crate) struct OfficeGuardLimits {
    pub max_zip_entries: usize,
    pub max_zip_size: usize,
    pub max_member_size: usize,
    pub max_sheets: usize,
    pub max_rows: usize,
    pub max_columns: usize,
    pub max_cells: usize,
    pub max_xml_depth: usize,
    pub max_xml_elements: usize,
}

impl Default for OfficeGuardLimits {
    fn default() -> Self {
        Self {
            max_zip_entries: MAX_ZIP_ENTRIES,
            max_zip_size: MAX_ZIP_SIZE,
            max_member_size: MAX_MEMBER_SIZE,
            max_sheets: MAX_SHEETS,
            max_rows: MAX_ROWS,
            max_columns: MAX_COLUMNS,
            max_cells: MAX_CELLS,
            max_xml_depth: MAX_XML_DEPTH,
            max_xml_elements: MAX_XML_ELEMENTS,
        }
    }
}

/// Validates an `.xlsx` or `.docx` package before extraction.
///
/// Mirrors `server/inbox_extract.py::_check_package`.
pub fn check_office_package(data: &[u8], extension: DocExtension) -> Result<(), ExtractionError> {
    check_office_package_with_limits(data, extension, OfficeGuardLimits::default())
}

pub(crate) fn check_office_package_with_limits(
    data: &[u8],
    extension: DocExtension,
    limits: OfficeGuardLimits,
) -> Result<(), ExtractionError> {
    if data.starts_with(b"\xD0\xCF\x11\xE0") {
        return Err(ExtractionError::EncryptedOrLegacyOffice);
    }

    let mut archive = ZipArchive::new(Cursor::new(data)).map_err(map_zip_error)?;
    if archive.len() > limits.max_zip_entries {
        return Err(ExtractionError::OfficeArchiveLimitExceeded);
    }

    let mut declared_total: u64 = 0;
    let mut actual_total: u64 = 0;
    let mut seen_names = HashSet::with_capacity(archive.len());
    let mut total_elements: usize = 0;
    let mut total_cells: usize = 0;
    let mut total_sheets: usize = 0;

    // First pass checks declared total uncompressed bytes, matching Python `sum(entry.file_size ...) > MAX_ZIP_SIZE`.
    for idx in 0..archive.len() {
        let entry = archive.by_index_raw(idx).map_err(map_zip_error)?;
        if entry.encrypted() {
            return Err(ExtractionError::EncryptedOfficeArchive);
        }
        declared_total = declared_total.saturating_add(entry.size());
        if declared_total > limits.max_zip_size as u64 {
            return Err(ExtractionError::OfficeArchiveLimitExceeded);
        }
    }

    for idx in 0..archive.len() {
        let mut entry = archive.by_index(idx).map_err(map_zip_error)?;
        if entry.encrypted() {
            return Err(ExtractionError::EncryptedOfficeArchive);
        }

        let name = entry.name().to_string();
        if !is_safe_member_name(&name) || !seen_names.insert(name.clone()) {
            return Err(ExtractionError::InvalidOfficeMemberPath);
        }

        let uncompressed = entry.size();
        let compressed = entry.compressed_size();
        let max_ratio_bytes = (1024 * 1024_u64).max(compressed.saturating_mul(200));
        if uncompressed > limits.max_member_size as u64 || uncompressed > max_ratio_bytes {
            return Err(ExtractionError::OfficeMemberRatioOrSizeExceeded);
        }

        let per_member_cap = (limits.max_member_size as u64).min(max_ratio_bytes);
        let remaining_zip_cap = (limits.max_zip_size as u64).saturating_sub(actual_total);
        let lower_name = name.to_ascii_lowercase();
        let is_xml = lower_name.ends_with(".xml") || lower_name.ends_with(".rels");

        if !is_xml {
            // Verify actual decompressed size via `Read::take` without buffering binary media into RAM.
            let mut limited = (&mut entry).take(per_member_cap.saturating_add(1));
            let copied = io::copy(&mut limited, &mut io::sink())
                .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
            if copied > per_member_cap {
                return Err(ExtractionError::OfficeMemberRatioOrSizeExceeded);
            }
            if copied > remaining_zip_cap {
                return Err(ExtractionError::OfficeArchiveLimitExceeded);
            }
            actual_total = actual_total.saturating_add(copied);
            continue;
        }

        let is_sheet = extension == DocExtension::Xlsx
            && lower_name.starts_with("xl/worksheets/")
            && lower_name.ends_with(".xml");
        if is_sheet {
            total_sheets += 1;
            if total_sheets > limits.max_sheets {
                return Err(ExtractionError::ExcelTooManySheets);
            }
        }

        let raw_bytes = read_member_bounded(&mut entry, per_member_cap, remaining_zip_cap)?;
        actual_total = actual_total.saturating_add(raw_bytes.len() as u64);

        inspect_office_xml(
            &raw_bytes,
            extension,
            is_sheet,
            &limits,
            &mut total_elements,
            &mut total_cells,
        )?;
    }

    Ok(())
}

/// Parses and validates an Excel `A1` cell reference, returning 1-based `(column, row)`.
pub fn parse_excel_coordinate(value: &str) -> Result<(usize, usize), ExtractionError> {
    parse_excel_coordinate_with_limits(value, MAX_COLUMNS, MAX_ROWS)
}

pub(crate) fn parse_excel_coordinate_with_limits(
    value: &str,
    max_columns: usize,
    max_rows: usize,
) -> Result<(usize, usize), ExtractionError> {
    let bytes = value.as_bytes();
    let mut split = 0usize;
    while split < bytes.len() && bytes[split].is_ascii_uppercase() {
        split += 1;
    }
    let col_bytes = &bytes[..split];
    let row_bytes = &bytes[split..];

    if col_bytes.is_empty()
        || col_bytes.len() > 3
        || row_bytes.is_empty()
        || row_bytes.len() > 7
        || !(b'1'..=b'9').contains(&row_bytes[0])
        || !row_bytes.iter().all(u8::is_ascii_digit)
    {
        return Err(ExtractionError::InvalidExcelCoordinate);
    }

    let mut column = 0usize;
    for &b in col_bytes {
        column = column * 26 + usize::from(b - b'A' + 1);
    }
    let row: usize = value[split..]
        .parse()
        .map_err(|_| ExtractionError::InvalidExcelCoordinate)?;

    if column > max_columns || row > max_rows {
        return Err(ExtractionError::ExcelDimensionOutOfRange);
    }
    Ok((column, row))
}

/// Decodes UTF-8 or UTF-16 (LE/BE with or without BOM) XML member bytes into UTF-8 text.
pub(crate) fn decode_xml_bytes(raw: &[u8]) -> Result<Cow<'_, str>, ExtractionError> {
    if let Some(rest) = raw.strip_prefix(b"\xFF\xFE") {
        return decode_utf16_bytes(rest, true)
            .map(Cow::Owned)
            .map_err(|_| ExtractionError::CorruptOrUnreadableFile);
    }
    if let Some(rest) = raw.strip_prefix(b"\xFE\xFF") {
        return decode_utf16_bytes(rest, false)
            .map(Cow::Owned)
            .map_err(|_| ExtractionError::CorruptOrUnreadableFile);
    }
    if raw.len() >= 2 && raw[0] == b'<' && raw[1] == 0 {
        return decode_utf16_bytes(raw, true)
            .map(Cow::Owned)
            .map_err(|_| ExtractionError::CorruptOrUnreadableFile);
    }
    if raw.len() >= 2 && raw[0] == 0 && raw[1] == b'<' {
        return decode_utf16_bytes(raw, false)
            .map(Cow::Owned)
            .map_err(|_| ExtractionError::CorruptOrUnreadableFile);
    }
    let text = std::str::from_utf8(raw).map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
    Ok(Cow::Borrowed(text.strip_prefix('\u{feff}').unwrap_or(text)))
}

/// Resolves a `quick-xml` 0.38 `Event::GeneralRef` (`&lt;`, `&#10;`, etc.) while rejecting
/// any custom DTD entity reference (`&secret;`).
pub(crate) fn resolve_xml_general_ref(entity: &BytesRef<'_>) -> Result<char, ExtractionError> {
    if entity.is_char_ref() {
        return entity
            .resolve_char_ref()
            .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?
            .ok_or(ExtractionError::CorruptOrUnreadableFile);
    }
    let name = entity
        .decode()
        .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
    match name.as_ref() {
        "lt" => Ok('<'),
        "gt" => Ok('>'),
        "amp" => Ok('&'),
        "apos" => Ok('\''),
        "quot" => Ok('"'),
        _ => Err(ExtractionError::DisallowedXmlDtdOrEntity),
    }
}

/// Reads an archive XML/rels member by name with safe-path, `.xml`/`.rels` suffix, DTD, and `Read::take` caps enforced.
pub(crate) fn read_archive_xml_member(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    member_name: &str,
) -> Result<Option<String>, ExtractionError> {
    ensure_allowed_xml_target(member_name)?;
    let mut entry = match archive.by_name(member_name) {
        Ok(file) => file,
        Err(ZipError::FileNotFound) => return Ok(None),
        Err(other) => return Err(map_zip_error(other)),
    };
    if entry.encrypted() {
        return Err(ExtractionError::EncryptedOfficeArchive);
    }
    let max_ratio = (1024 * 1024_u64).max(entry.compressed_size().saturating_mul(200));
    let cap = (MAX_MEMBER_SIZE as u64).min(max_ratio);
    let raw = read_member_bounded(&mut entry, cap, MAX_ZIP_SIZE as u64)?;
    let decoded = decode_xml_bytes(&raw)?;
    if contains_dtd_or_entity_decl(&decoded) {
        return Err(ExtractionError::DisallowedXmlDtdOrEntity);
    }
    Ok(Some(decoded.into_owned()))
}

pub(crate) fn map_zip_error(err: ZipError) -> ExtractionError {
    match err {
        ZipError::UnsupportedArchive(msg)
            if msg.to_ascii_lowercase().contains("password")
                || msg.to_ascii_lowercase().contains("encrypt") =>
        {
            ExtractionError::EncryptedOfficeArchive
        }
        _ => ExtractionError::CorruptOrUnreadableFile,
    }
}

fn is_safe_member_name(name: &str) -> bool {
    !name.is_empty()
        && !name.starts_with('/')
        && !name.starts_with('\\')
        && !name.contains('\\')
        && !name.contains(':')
        && !name.contains('\0')
        && !name.split('/').any(|part| part == "." || part == "..")
}

fn read_member_bounded<R: Read>(
    reader: &mut R,
    per_member_cap: u64,
    remaining_zip_cap: u64,
) -> Result<Vec<u8>, ExtractionError> {
    let read_limit = per_member_cap.min(remaining_zip_cap).saturating_add(1);
    let mut buf = Vec::new();
    reader
        .take(read_limit)
        .read_to_end(&mut buf)
        .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
    if buf.len() as u64 > per_member_cap {
        return Err(ExtractionError::OfficeMemberRatioOrSizeExceeded);
    }
    if buf.len() as u64 > remaining_zip_cap {
        return Err(ExtractionError::OfficeArchiveLimitExceeded);
    }
    Ok(buf)
}

pub(crate) fn contains_dtd_or_entity_decl(xml: &str) -> bool {
    let bytes = xml.as_bytes();
    bytes
        .windows(9)
        .any(|w| w.eq_ignore_ascii_case(b"<!DOCTYPE"))
        || bytes
            .windows(8)
            .any(|w| w.eq_ignore_ascii_case(b"<!ENTITY"))
}

fn inspect_office_xml(
    raw: &[u8],
    extension: DocExtension,
    is_sheet: bool,
    limits: &OfficeGuardLimits,
    total_elements: &mut usize,
    total_cells: &mut usize,
) -> Result<(), ExtractionError> {
    let xml = decode_xml_bytes(raw)?;
    if contains_dtd_or_entity_decl(&xml) {
        return Err(ExtractionError::DisallowedXmlDtdOrEntity);
    }

    let mut reader = Reader::from_str(&xml);
    reader.config_mut().trim_text(false);

    let mut depth = 0usize;
    let mut row_cells = 0usize;

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::GeneralRef(entity)) => {
                let _ = resolve_xml_general_ref(&entity)?;
            }
            Ok(Event::Start(ref e)) => {
                depth += 1;
                *total_elements += 1;
                if depth > limits.max_xml_depth || *total_elements > limits.max_xml_elements {
                    return Err(ExtractionError::OfficeXmlTooComplex);
                }
                inspect_office_element(
                    e,
                    extension,
                    is_sheet,
                    limits,
                    &mut row_cells,
                    total_cells,
                )?;
            }
            Ok(Event::Empty(ref e)) => {
                let element_depth = depth + 1;
                *total_elements += 1;
                if element_depth > limits.max_xml_depth || *total_elements > limits.max_xml_elements
                {
                    return Err(ExtractionError::OfficeXmlTooComplex);
                }
                inspect_office_element(
                    e,
                    extension,
                    is_sheet,
                    limits,
                    &mut row_cells,
                    total_cells,
                )?;
            }
            Ok(Event::End(_)) => {
                depth = depth.saturating_sub(1);
            }
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(())
}

fn inspect_office_element(
    element: &BytesStart<'_>,
    extension: DocExtension,
    is_sheet: bool,
    limits: &OfficeGuardLimits,
    row_cells: &mut usize,
    total_cells: &mut usize,
) -> Result<(), ExtractionError> {
    let local = element.local_name();
    let tag = local.as_ref();

    if is_sheet {
        match tag {
            b"dimension" => {
                let ref_val = get_attr_value(element, b"ref")?.unwrap_or_default();
                for coord in ref_val.split(':') {
                    parse_excel_coordinate_with_limits(coord, limits.max_columns, limits.max_rows)?;
                }
            }
            b"row" => {
                *row_cells = 0;
                if let Some(r_val) = get_attr_value(element, b"r")? {
                    let valid = !r_val.is_empty()
                        && r_val.bytes().all(|b| b.is_ascii_digit())
                        && r_val
                            .parse::<u64>()
                            .ok()
                            .is_some_and(|n| (1..=limits.max_rows as u64).contains(&n));
                    if !valid {
                        return Err(ExtractionError::InvalidExcelRowNumber);
                    }
                }
            }
            b"c" => {
                *total_cells += 1;
                *row_cells += 1;
                if *total_cells > limits.max_cells || *row_cells > limits.max_columns {
                    return Err(ExtractionError::ExcelTooManyCells);
                }
                if let Some(r_val) = get_attr_value(element, b"r")? {
                    parse_excel_coordinate_with_limits(
                        &r_val,
                        limits.max_columns,
                        limits.max_rows,
                    )?;
                }
            }
            _ => {}
        }
    }

    if extension == DocExtension::Docx && matches!(tag, b"gridSpan" | b"gridBefore" | b"gridAfter")
    {
        let val = get_attr_local_value(element, b"val")?.unwrap_or_default();
        let valid = !val.is_empty()
            && val.bytes().all(|b| b.is_ascii_digit())
            && val
                .parse::<usize>()
                .ok()
                .is_some_and(|n| n <= limits.max_columns);
        if !valid {
            return Err(ExtractionError::InvalidWordGridSpan);
        }
    }

    Ok(())
}
