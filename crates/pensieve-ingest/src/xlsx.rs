//! Pure-Rust `.xlsx` workbook, shared strings, and worksheet extraction (`zip` + `quick-xml`).
//!
//! Preserves formulas (`<f>`) verbatim as `=<formula>` without evaluating or trusting stale cached `<v>` values,
//! expands sparse cell coordinates (`r="C2"`) across each sheet's active bounding box, and outputs
//! tab-delimited rows matching `server/inbox_extract.py::_xlsx`.

use std::collections::{BTreeMap, HashMap};
use std::io::Cursor;

use quick_xml::events::{BytesStart, Event};
use quick_xml::Reader;
use zip::ZipArchive;

use crate::office_guard::{
    contains_dtd_or_entity_decl, map_zip_error, parse_excel_coordinate, read_archive_xml_member,
    resolve_xml_general_ref,
};
use crate::ooxml::{
    decode_attr_value, derive_rels_path, ensure_allowed_xml_target, get_attr_local_value,
    get_attr_value, normalize_zip_target, parse_relationships, parse_shared_strings,
    resolve_office_document_path, RelEntry,
};
use crate::types::{
    write_table_row, BoundedTextWriter, ExtractResult, ExtractionError, MAX_CELLS, MAX_COLUMNS,
    MAX_ROWS, MAX_SHEETS,
};

pub const XLSX_WARNING_CELLS: &str =
    "仅提取各工作表的单元格文本，不保存原文件、格式、图片或图表；合并单元格只保留原有值。";
pub const XLSX_WARNING_FORMULA: &str =
    "公式保留为公式文本，不执行计算，也不使用可能过期的缓存结果。";

#[derive(Debug, Clone)]
struct SheetTarget {
    title: String,
    member_path: String,
}

#[derive(Debug, Default)]
struct ParsedWorksheet {
    cells: BTreeMap<(usize, usize), String>,
    max_row: usize,
    max_col: usize,
}

/// Extracts all worksheets from a pre-checked `.xlsx` archive into tab-delimited text.
pub fn extract_xlsx(data: &[u8]) -> Result<ExtractResult, ExtractionError> {
    let mut archive = ZipArchive::new(Cursor::new(data)).map_err(map_zip_error)?;

    let workbook_path = resolve_office_document_path(&mut archive, "xl/workbook.xml")?;
    ensure_allowed_xml_target(&workbook_path)?;
    let (workbook_dir, workbook_rels_path) = derive_rels_path(&workbook_path);
    ensure_allowed_xml_target(&workbook_rels_path)?;

    let workbook_xml = read_archive_xml_member(&mut archive, &workbook_path)?
        .ok_or(ExtractionError::CorruptOrUnreadableFile)?;
    let rels_xml = read_archive_xml_member(&mut archive, &workbook_rels_path)?;
    let rels_map = match rels_xml {
        Some(ref xml) => parse_relationships(xml, &workbook_dir)?,
        None => HashMap::new(),
    };

    let shared_strings_path = find_shared_strings_path(&rels_map, &workbook_dir)?;
    let shared_strings = match read_archive_xml_member(&mut archive, &shared_strings_path)? {
        Some(ref xml) => parse_shared_strings(xml)?,
        None => Vec::new(),
    };

    let sheets = parse_workbook_sheets(&workbook_xml, &rels_map, &workbook_dir)?;
    if sheets.len() > MAX_SHEETS {
        return Err(ExtractionError::ExcelTooManySheets);
    }

    let mut output = BoundedTextWriter::new();
    let mut has_text = false;
    let mut emitted_cells = 0usize;

    for sheet in &sheets {
        let sheet_xml = resolve_and_read_sheet(&mut archive, &sheet.member_path, &workbook_dir)?;
        let parsed = parse_worksheet_xml(&sheet_xml, &shared_strings)?;

        output.write_str(&format!("## 工作表：{}\n", sheet.title))?;
        if parsed.max_row > 0 && parsed.max_col > 0 {
            for row_idx in 1..=parsed.max_row {
                emitted_cells = emitted_cells.saturating_add(parsed.max_col);
                if row_idx > MAX_ROWS || emitted_cells > MAX_CELLS {
                    return Err(ExtractionError::ExcelRowsOrCellsExceeded);
                }
                let mut row_values = Vec::with_capacity(parsed.max_col);
                for col_idx in 1..=parsed.max_col {
                    let cell_val = parsed
                        .cells
                        .get(&(row_idx, col_idx))
                        .map_or("", String::as_str);
                    row_values.push(cell_val);
                }
                let row_has_text = write_table_row(&mut output, &row_values)?;
                has_text = has_text || row_has_text;
            }
        }
        output.write_str("\n")?;
    }

    if !has_text {
        return Err(ExtractionError::EmptyExcelText);
    }

    Ok(ExtractResult {
        content: output.into_string(),
        warnings: vec![
            XLSX_WARNING_CELLS.to_string(),
            XLSX_WARNING_FORMULA.to_string(),
        ],
    })
}

fn find_shared_strings_path(
    rels: &HashMap<String, RelEntry>,
    workbook_dir: &str,
) -> Result<String, ExtractionError> {
    for entry in rels.values() {
        if entry.rel_type.ends_with("/sharedStrings") && !entry.target.is_empty() {
            ensure_allowed_xml_target(&entry.target)?;
            return Ok(entry.target.clone());
        }
    }
    let fallback = normalize_zip_target(workbook_dir, "sharedStrings.xml");
    ensure_allowed_xml_target(&fallback)?;
    Ok(fallback)
}

fn parse_workbook_sheets(
    workbook_xml: &str,
    rels: &HashMap<String, RelEntry>,
    workbook_dir: &str,
) -> Result<Vec<SheetTarget>, ExtractionError> {
    if contains_dtd_or_entity_decl(workbook_xml) {
        return Err(ExtractionError::DisallowedXmlDtdOrEntity);
    }
    let mut reader = Reader::from_str(workbook_xml);
    reader.config_mut().trim_text(false);
    let mut sheets = Vec::new();
    let mut auto_idx = 0usize;

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::GeneralRef(ref entity)) => {
                let _ = resolve_xml_general_ref(entity)?;
            }
            Ok(Event::Start(ref e) | Event::Empty(ref e)) => {
                if e.local_name().as_ref() == b"sheet" {
                    auto_idx += 1;
                    let title = get_attr_local_value(e, b"name")?
                        .ok_or(ExtractionError::CorruptOrUnreadableFile)?;
                    let rel_id = extract_rel_id(e)?;

                    if let Some(rid) = rel_id {
                        if let Some(rel) = rels.get(&rid) {
                            // Skip non-worksheet tabs such as chartsheets or macrosheets.
                            if rel.rel_type.ends_with("/chartsheet")
                                || rel.rel_type.ends_with("/dialogsheet")
                                || rel.rel_type.ends_with("/macrosheet")
                            {
                                continue;
                            }
                            ensure_allowed_xml_target(&rel.target)?;
                            sheets.push(SheetTarget {
                                title,
                                member_path: rel.target.clone(),
                            });
                            continue;
                        }
                    }

                    let fallback = normalize_zip_target(
                        workbook_dir,
                        &format!("worksheets/sheet{auto_idx}.xml"),
                    );
                    ensure_allowed_xml_target(&fallback)?;
                    sheets.push(SheetTarget {
                        title,
                        member_path: fallback,
                    });
                }
            }
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(sheets)
}

fn extract_rel_id(element: &BytesStart<'_>) -> Result<Option<String>, ExtractionError> {
    for attr in element.attributes().with_checks(true) {
        let attr = attr.map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
        let key = attr.key.as_ref();
        if key == b"r:id" || (attr.key.local_name().as_ref() == b"id" && key != b"sheetId") {
            return decode_attr_value(&attr).map(Some);
        }
    }
    Ok(None)
}

fn resolve_and_read_sheet(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    member_path: &str,
    workbook_dir: &str,
) -> Result<String, ExtractionError> {
    ensure_allowed_xml_target(member_path)?;
    if let Some(xml) = read_archive_xml_member(archive, member_path)? {
        return Ok(xml);
    }
    if let Some(stripped) = member_path.strip_prefix(&format!("{workbook_dir}/")) {
        ensure_allowed_xml_target(stripped)?;
        if let Some(xml) = read_archive_xml_member(archive, stripped)? {
            return Ok(xml);
        }
    }
    Err(ExtractionError::CorruptOrUnreadableFile)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum CellSection {
    None,
    Formula,
    Value,
    InlineStr,
}

fn parse_worksheet_xml(
    xml: &str,
    shared_strings: &[String],
) -> Result<ParsedWorksheet, ExtractionError> {
    if contains_dtd_or_entity_decl(xml) {
        return Err(ExtractionError::DisallowedXmlDtdOrEntity);
    }
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(false);

    let mut parsed = ParsedWorksheet::default();
    let mut in_sheet_data = false;
    let mut current_row = 0usize;
    let mut current_col = 0usize;
    let mut sheet_cells = 0usize;
    let mut row_cells = 0usize;

    let mut in_cell = false;
    let mut cell_coord = (0usize, 0usize);
    let mut cell_type = String::new();
    let mut section = CellSection::None;
    let mut inline_in_t = false;
    let mut inline_rph_depth = 0usize;
    let mut has_formula = false;
    let mut formula_buf = String::new();
    let mut value_buf = String::new();
    let mut inline_buf = String::new();

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::Start(ref e)) => match e.local_name().as_ref() {
                b"dimension" => {
                    let ref_val = get_attr_value(e, b"ref")?.unwrap_or_default();
                    for coord in ref_val.split(':') {
                        let _ = parse_excel_coordinate(coord)?;
                    }
                }
                b"sheetData" => in_sheet_data = true,
                b"row" if in_sheet_data => {
                    current_col = 0;
                    row_cells = 0;
                    if let Some(r_attr) = get_attr_value(e, b"r")? {
                        let r_num: usize = r_attr
                            .parse()
                            .map_err(|_| ExtractionError::InvalidExcelRowNumber)?;
                        if !(1..=MAX_ROWS).contains(&r_num) {
                            return Err(ExtractionError::InvalidExcelRowNumber);
                        }
                        current_row = r_num;
                    } else {
                        current_row += 1;
                        if current_row > MAX_ROWS {
                            return Err(ExtractionError::InvalidExcelRowNumber);
                        }
                    }
                }
                b"c" if in_sheet_data => {
                    sheet_cells += 1;
                    row_cells += 1;
                    if sheet_cells > MAX_CELLS || row_cells > MAX_COLUMNS {
                        return Err(ExtractionError::ExcelTooManyCells);
                    }
                    let (col, row) = resolve_cell_coord(e, &mut current_row, &mut current_col)?;
                    parsed.max_row = parsed.max_row.max(row);
                    parsed.max_col = parsed.max_col.max(col);

                    in_cell = true;
                    cell_coord = (row, col);
                    cell_type = get_attr_value(e, b"t")?.unwrap_or_default();
                    section = CellSection::None;
                    inline_in_t = false;
                    inline_rph_depth = 0;
                    has_formula = false;
                    formula_buf.clear();
                    value_buf.clear();
                    inline_buf.clear();
                }
                b"f" if in_cell => {
                    has_formula = true;
                    section = CellSection::Formula;
                }
                b"v" if in_cell => {
                    section = CellSection::Value;
                }
                b"is" if in_cell => {
                    section = CellSection::InlineStr;
                    inline_in_t = false;
                    inline_rph_depth = 0;
                }
                b"rPh" if in_cell && section == CellSection::InlineStr => {
                    inline_rph_depth += 1;
                }
                b"t" if in_cell && section == CellSection::InlineStr && inline_rph_depth == 0 => {
                    inline_in_t = true;
                }
                _ => {}
            },
            Ok(Event::Empty(ref e)) => match e.local_name().as_ref() {
                b"dimension" => {
                    let ref_val = get_attr_value(e, b"ref")?.unwrap_or_default();
                    for coord in ref_val.split(':') {
                        let _ = parse_excel_coordinate(coord)?;
                    }
                }
                b"c" if in_sheet_data => {
                    sheet_cells += 1;
                    row_cells += 1;
                    if sheet_cells > MAX_CELLS || row_cells > MAX_COLUMNS {
                        return Err(ExtractionError::ExcelTooManyCells);
                    }
                    let (col, row) = resolve_cell_coord(e, &mut current_row, &mut current_col)?;
                    parsed.max_row = parsed.max_row.max(row);
                    parsed.max_col = parsed.max_col.max(col);
                }
                _ => {}
            },
            Ok(Event::Text(ref e)) if in_cell => {
                let text = e
                    .xml10_content()
                    .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
                append_cell_text(
                    section,
                    inline_in_t,
                    inline_rph_depth,
                    &text,
                    &mut formula_buf,
                    &mut value_buf,
                    &mut inline_buf,
                );
            }
            Ok(Event::CData(ref e)) if in_cell => {
                let text = e
                    .xml10_content()
                    .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
                append_cell_text(
                    section,
                    inline_in_t,
                    inline_rph_depth,
                    &text,
                    &mut formula_buf,
                    &mut value_buf,
                    &mut inline_buf,
                );
            }
            Ok(Event::GeneralRef(ref entity)) => {
                let ch = resolve_xml_general_ref(entity)?;
                if in_cell {
                    let mut tmp = [0u8; 4];
                    let s = ch.encode_utf8(&mut tmp);
                    append_cell_text(
                        section,
                        inline_in_t,
                        inline_rph_depth,
                        s,
                        &mut formula_buf,
                        &mut value_buf,
                        &mut inline_buf,
                    );
                }
            }
            Ok(Event::End(ref e)) => match e.local_name().as_ref() {
                b"sheetData" => in_sheet_data = false,
                b"f" | b"v" if in_cell => section = CellSection::None,
                b"t" if in_cell && section == CellSection::InlineStr => inline_in_t = false,
                b"rPh" if in_cell && section == CellSection::InlineStr && inline_rph_depth > 0 => {
                    inline_rph_depth -= 1;
                }
                b"is" if in_cell => {
                    section = CellSection::None;
                    inline_in_t = false;
                    inline_rph_depth = 0;
                }
                b"c" if in_cell => {
                    in_cell = false;
                    let resolved = finalize_cell_value(
                        &cell_type,
                        has_formula,
                        &formula_buf,
                        &value_buf,
                        &inline_buf,
                        shared_strings,
                    )?;
                    if !resolved.is_empty() {
                        parsed.cells.insert(cell_coord, resolved);
                    }
                }
                _ => {}
            },
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(parsed)
}

fn resolve_cell_coord(
    e: &BytesStart<'_>,
    current_row: &mut usize,
    current_col: &mut usize,
) -> Result<(usize, usize), ExtractionError> {
    if let Some(r_attr) = get_attr_value(e, b"r")? {
        let (col, row) = parse_excel_coordinate(&r_attr)?;
        *current_row = row;
        *current_col = col;
        Ok((col, row))
    } else {
        if *current_row == 0 {
            *current_row = 1;
        }
        *current_col += 1;
        if *current_col > MAX_COLUMNS || *current_row > MAX_ROWS {
            return Err(ExtractionError::ExcelDimensionOutOfRange);
        }
        Ok((*current_col, *current_row))
    }
}

fn append_cell_text(
    section: CellSection,
    inline_in_t: bool,
    inline_rph_depth: usize,
    text: &str,
    formula_buf: &mut String,
    value_buf: &mut String,
    inline_buf: &mut String,
) {
    match section {
        CellSection::Formula => formula_buf.push_str(text),
        CellSection::Value => value_buf.push_str(text),
        CellSection::InlineStr if inline_in_t && inline_rph_depth == 0 => inline_buf.push_str(text),
        _ => {}
    }
}

fn finalize_cell_value(
    cell_type: &str,
    has_formula: bool,
    formula_buf: &str,
    value_buf: &str,
    inline_buf: &str,
    shared_strings: &[String],
) -> Result<String, ExtractionError> {
    if has_formula && !formula_buf.trim().is_empty() {
        let trimmed_f = formula_buf.trim();
        if trimmed_f.starts_with('=') {
            return Ok(trimmed_f.to_string());
        }
        return Ok(format!("={trimmed_f}"));
    }

    match cell_type {
        "s" => {
            let trimmed = value_buf.trim();
            if trimmed.is_empty() {
                return Ok(String::new());
            }
            let idx: usize = trimmed
                .parse()
                .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
            shared_strings
                .get(idx)
                .cloned()
                .ok_or(ExtractionError::CorruptOrUnreadableFile)
        }
        "inlineStr" => Ok(inline_buf.to_string()),
        "b" => {
            let trimmed = value_buf.trim();
            if trimmed.is_empty() {
                Ok(String::new())
            } else if trimmed == "1" || trimmed.eq_ignore_ascii_case("true") {
                Ok("True".to_string())
            } else if trimmed == "0" || trimmed.eq_ignore_ascii_case("false") {
                Ok("False".to_string())
            } else {
                Ok(trimmed.to_string())
            }
        }
        _ => Ok(value_buf.to_string()),
    }
}
