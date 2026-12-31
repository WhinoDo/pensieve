//! Pure-Rust `.docx` WordprocessingML extraction (`zip` + `quick-xml` on `word/document.xml`).
//!
//! Preserves body paragraphs and tables in document order, enforces recursive table nesting
//! `<= 8` (`"Word 嵌套表格过深"`), honors `<w:gridBefore>` / `<w:gridAfter>` / `<w:gridSpan>`,
//! ignores non-body textboxes/drawings/deleted revisions, and formats tab-delimited table rows
//! matching `server/inbox_extract.py::_docx`.

use std::io::Cursor;

use quick_xml::events::{BytesStart, Event};
use quick_xml::Reader;
use zip::ZipArchive;

use crate::office_guard::{
    contains_dtd_or_entity_decl, map_zip_error, read_archive_xml_member, resolve_xml_general_ref,
};
use crate::ooxml::{ensure_allowed_xml_target, get_attr_local_value, resolve_office_document_path};
use crate::types::{
    write_table_row, BoundedTextWriter, ExtractResult, ExtractionError, MAX_CELLS, MAX_COLUMNS,
    MAX_CONTENT, MAX_DOCX_TABLE_DEPTH, MAX_ROWS,
};

pub const DOCX_WARNING: &str =
    "仅提取正文段落与表格文本，不保存原文件、排版、图片、修订、文本框、页眉页脚或脚注。";

#[derive(Debug, Clone)]
enum DocxBlock {
    Paragraph(String),
    Table(DocxTable),
}

#[derive(Debug, Clone, Default)]
struct DocxTable {
    grid_cols: usize,
    rows: Vec<DocxRow>,
}

#[derive(Debug, Clone, Default)]
struct DocxRow {
    grid_before: usize,
    grid_after: usize,
    cells: Vec<DocxCell>,
}

#[derive(Debug, Clone)]
struct DocxCell {
    grid_span: usize,
    blocks: Vec<DocxBlock>,
}

impl Default for DocxCell {
    fn default() -> Self {
        Self {
            grid_span: 1,
            blocks: Vec::new(),
        }
    }
}

/// Extracts paragraphs and tables from a pre-checked `.docx` archive.
pub fn extract_docx(data: &[u8]) -> Result<ExtractResult, ExtractionError> {
    let mut archive = ZipArchive::new(Cursor::new(data)).map_err(map_zip_error)?;
    let doc_path = resolve_office_document_path(&mut archive, "word/document.xml")?;
    ensure_allowed_xml_target(&doc_path)?;
    let xml = read_archive_xml_member(&mut archive, &doc_path)?
        .ok_or(ExtractionError::CorruptOrUnreadableFile)?;
    if contains_dtd_or_entity_decl(&xml) {
        return Err(ExtractionError::DisallowedXmlDtdOrEntity);
    }

    let mut reader = Reader::from_str(&xml);
    reader.config_mut().trim_text(false);

    let body_blocks = parse_document_body(&mut reader)?;

    let mut total_cells = 0usize;
    let mut has_text = false;
    let content = render_blocks(&body_blocks, 0, &mut total_cells, &mut has_text)?;

    if !has_text {
        return Err(ExtractionError::EmptyWordText);
    }
    if content.chars().count() > MAX_CONTENT {
        return Err(ExtractionError::ContentTooLong);
    }

    Ok(ExtractResult {
        content,
        warnings: vec![DOCX_WARNING.to_string()],
    })
}

fn parse_document_body(reader: &mut Reader<&[u8]>) -> Result<Vec<DocxBlock>, ExtractionError> {
    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::GeneralRef(ref entity)) => {
                let _ = resolve_xml_general_ref(entity)?;
            }
            Ok(Event::Start(ref e)) if e.local_name().as_ref() == b"body" => {
                return parse_block_container(reader, b"body", 0);
            }
            Ok(Event::Empty(ref e)) if e.local_name().as_ref() == b"body" => {
                return Ok(Vec::new());
            }
            Ok(Event::Eof) => return Ok(Vec::new()),
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }
}

/// Parses block-level children (`<w:p>`, `<w:tbl>`, and transparent `<w:sdtContent>` / `<w:ins>` wrappers)
/// until the matching closing `end_tag` is reached.
fn parse_block_container(
    reader: &mut Reader<&[u8]>,
    end_tag: &[u8],
    table_depth: usize,
) -> Result<Vec<DocxBlock>, ExtractionError> {
    let mut blocks = Vec::new();
    let mut skip_depth = 0usize;

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::GeneralRef(ref entity)) => {
                let _ = resolve_xml_general_ref(entity)?;
            }
            Ok(Event::Start(ref e)) => {
                let local = e.local_name();
                let tag = local.as_ref();
                if skip_depth > 0 {
                    skip_depth += 1;
                    continue;
                }
                if is_ignored_subtree(tag) {
                    skip_depth = 1;
                    continue;
                }
                match tag {
                    b"p" => {
                        let text = parse_paragraph(reader)?;
                        blocks.push(DocxBlock::Paragraph(text));
                    }
                    b"tbl" => {
                        let next_depth = table_depth + 1;
                        if next_depth > MAX_DOCX_TABLE_DEPTH {
                            return Err(ExtractionError::WordNestedTableTooDeep);
                        }
                        let table = parse_table(reader, next_depth)?;
                        blocks.push(DocxBlock::Table(table));
                    }
                    _ => {}
                }
            }
            Ok(Event::Empty(ref e)) if skip_depth == 0 => {
                let local = e.local_name();
                match local.as_ref() {
                    b"p" => blocks.push(DocxBlock::Paragraph(String::new())),
                    b"tbl" => {
                        if table_depth + 1 > MAX_DOCX_TABLE_DEPTH {
                            return Err(ExtractionError::WordNestedTableTooDeep);
                        }
                        blocks.push(DocxBlock::Table(DocxTable::default()));
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref e)) => {
                if skip_depth > 0 {
                    skip_depth -= 1;
                    continue;
                }
                if e.local_name().as_ref() == end_tag {
                    break;
                }
            }
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(blocks)
}

fn parse_paragraph(reader: &mut Reader<&[u8]>) -> Result<String, ExtractionError> {
    let mut text = String::new();
    let mut in_t = false;
    let mut skip_depth = 0usize;

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::Start(ref e)) => {
                let local = e.local_name();
                let tag = local.as_ref();
                if skip_depth > 0 {
                    skip_depth += 1;
                    continue;
                }
                if is_ignored_subtree(tag) {
                    skip_depth = 1;
                    continue;
                }
                match tag {
                    b"t" => in_t = true,
                    b"tab" => text.push('\t'),
                    b"br" if is_line_break(e)? => text.push('\n'),
                    b"cr" => text.push('\n'),
                    _ => {}
                }
            }
            Ok(Event::Empty(ref e)) if skip_depth == 0 => {
                let local = e.local_name();
                match local.as_ref() {
                    b"tab" => text.push('\t'),
                    b"br" if is_line_break(e)? => text.push('\n'),
                    b"cr" => text.push('\n'),
                    _ => {}
                }
            }
            Ok(Event::Text(ref e)) if skip_depth == 0 && in_t => {
                let chunk = e
                    .xml10_content()
                    .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
                text.push_str(&chunk);
            }
            Ok(Event::CData(ref e)) if skip_depth == 0 && in_t => {
                let chunk = e
                    .xml10_content()
                    .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
                text.push_str(&chunk);
            }
            Ok(Event::GeneralRef(ref entity)) => {
                let ch = resolve_xml_general_ref(entity)?;
                if skip_depth == 0 && in_t {
                    text.push(ch);
                }
            }
            Ok(Event::End(ref e)) => {
                if skip_depth > 0 {
                    skip_depth -= 1;
                    continue;
                }
                match e.local_name().as_ref() {
                    b"t" => in_t = false,
                    b"p" => break,
                    _ => {}
                }
            }
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(text)
}

fn parse_table(
    reader: &mut Reader<&[u8]>,
    table_depth: usize,
) -> Result<DocxTable, ExtractionError> {
    let mut table = DocxTable::default();
    let mut in_tbl_grid = false;

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::GeneralRef(ref entity)) => {
                let _ = resolve_xml_general_ref(entity)?;
            }
            Ok(Event::Start(ref e)) => match e.local_name().as_ref() {
                b"tblGrid" => in_tbl_grid = true,
                b"gridCol" if in_tbl_grid => table.grid_cols += 1,
                b"tr" => {
                    let row = parse_table_row(reader, table_depth)?;
                    table.rows.push(row);
                }
                _ => {}
            },
            Ok(Event::Empty(ref e)) => match e.local_name().as_ref() {
                b"gridCol" if in_tbl_grid => table.grid_cols += 1,
                b"tr" => table.rows.push(DocxRow::default()),
                _ => {}
            },
            Ok(Event::End(ref e)) => match e.local_name().as_ref() {
                b"tblGrid" => in_tbl_grid = false,
                b"tbl" => break,
                _ => {}
            },
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(table)
}

fn parse_table_row(
    reader: &mut Reader<&[u8]>,
    table_depth: usize,
) -> Result<DocxRow, ExtractionError> {
    let mut row = DocxRow::default();
    let mut in_tr_pr = false;

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::GeneralRef(ref entity)) => {
                let _ = resolve_xml_general_ref(entity)?;
            }
            Ok(Event::Start(ref e)) => match e.local_name().as_ref() {
                b"trPr" => in_tr_pr = true,
                b"gridBefore" if in_tr_pr => {
                    row.grid_before = parse_grid_val(e)?;
                }
                b"gridAfter" if in_tr_pr => {
                    row.grid_after = parse_grid_val(e)?;
                }
                b"tc" => {
                    let cell = parse_table_cell(reader, table_depth)?;
                    row.cells.push(cell);
                }
                _ => {}
            },
            Ok(Event::Empty(ref e)) => match e.local_name().as_ref() {
                b"gridBefore" if in_tr_pr => {
                    row.grid_before = parse_grid_val(e)?;
                }
                b"gridAfter" if in_tr_pr => {
                    row.grid_after = parse_grid_val(e)?;
                }
                b"tc" => row.cells.push(DocxCell::default()),
                _ => {}
            },
            Ok(Event::End(ref e)) => match e.local_name().as_ref() {
                b"trPr" => in_tr_pr = false,
                b"tr" => break,
                _ => {}
            },
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(row)
}

fn parse_table_cell(
    reader: &mut Reader<&[u8]>,
    table_depth: usize,
) -> Result<DocxCell, ExtractionError> {
    let mut cell = DocxCell::default();
    let mut in_tc_pr = false;
    let mut skip_depth = 0usize;

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::GeneralRef(ref entity)) => {
                let _ = resolve_xml_general_ref(entity)?;
            }
            Ok(Event::Start(ref e)) => {
                let local = e.local_name();
                let tag = local.as_ref();
                if skip_depth > 0 {
                    skip_depth += 1;
                    continue;
                }
                if is_ignored_subtree(tag) {
                    skip_depth = 1;
                    continue;
                }
                match tag {
                    b"tcPr" => in_tc_pr = true,
                    b"gridSpan" if in_tc_pr => {
                        cell.grid_span = parse_grid_val(e)?.max(1);
                    }
                    b"p" if !in_tc_pr => {
                        cell.blocks
                            .push(DocxBlock::Paragraph(parse_paragraph(reader)?));
                    }
                    b"tbl" if !in_tc_pr => {
                        let next_depth = table_depth + 1;
                        if next_depth > MAX_DOCX_TABLE_DEPTH {
                            return Err(ExtractionError::WordNestedTableTooDeep);
                        }
                        cell.blocks
                            .push(DocxBlock::Table(parse_table(reader, next_depth)?));
                    }
                    _ => {}
                }
            }
            Ok(Event::Empty(ref e)) if skip_depth == 0 => {
                let local = e.local_name();
                match local.as_ref() {
                    b"gridSpan" if in_tc_pr => {
                        cell.grid_span = parse_grid_val(e)?.max(1);
                    }
                    b"p" if !in_tc_pr => cell.blocks.push(DocxBlock::Paragraph(String::new())),
                    b"tbl" if !in_tc_pr => {
                        if table_depth + 1 > MAX_DOCX_TABLE_DEPTH {
                            return Err(ExtractionError::WordNestedTableTooDeep);
                        }
                        cell.blocks.push(DocxBlock::Table(DocxTable::default()));
                    }
                    _ => {}
                }
            }
            Ok(Event::End(ref e)) => {
                if skip_depth > 0 {
                    skip_depth -= 1;
                    continue;
                }
                match e.local_name().as_ref() {
                    b"tcPr" => in_tc_pr = false,
                    b"tc" => break,
                    _ => {}
                }
            }
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(cell)
}

fn render_blocks(
    blocks: &[DocxBlock],
    depth: usize,
    total_cells: &mut usize,
    has_text: &mut bool,
) -> Result<String, ExtractionError> {
    if depth > MAX_DOCX_TABLE_DEPTH {
        return Err(ExtractionError::WordNestedTableTooDeep);
    }

    let mut output = BoundedTextWriter::new();
    for block in blocks {
        match block {
            DocxBlock::Paragraph(text) => {
                if !text.trim().is_empty() {
                    *has_text = true;
                }
                output.write_str(text)?;
                output.write_str("\n")?;
            }
            DocxBlock::Table(table) => {
                if table.grid_cols > MAX_COLUMNS || table.rows.len() > MAX_ROWS {
                    return Err(ExtractionError::WordTableDimensionsExceeded);
                }
                for row in &table.rows {
                    if row.grid_before.saturating_add(row.grid_after) > MAX_COLUMNS {
                        return Err(ExtractionError::WordTableDimensionsExceeded);
                    }
                    let mut col_count = row.grid_before;
                    let mut rendered_cells: Vec<(String, usize)> =
                        Vec::with_capacity(row.cells.len());

                    for cell in &row.cells {
                        if col_count.saturating_add(cell.grid_span) > MAX_COLUMNS {
                            return Err(ExtractionError::WordTableDimensionsExceeded);
                        }
                        col_count += cell.grid_span;
                        if col_count.saturating_add(row.grid_after) > MAX_COLUMNS {
                            return Err(ExtractionError::WordTableDimensionsExceeded);
                        }
                        *total_cells = total_cells.saturating_add(cell.grid_span);
                        if *total_cells > MAX_CELLS {
                            return Err(ExtractionError::WordTableCellsExceeded);
                        }
                        let rendered =
                            render_blocks(&cell.blocks, depth + 1, total_cells, has_text)?;
                        rendered_cells.push((rendered, cell.grid_span));
                    }

                    let total_cols = col_count.saturating_add(row.grid_after);
                    if total_cols > MAX_COLUMNS {
                        return Err(ExtractionError::WordTableDimensionsExceeded);
                    }

                    let mut values: Vec<&str> = Vec::with_capacity(total_cols);
                    values.resize(row.grid_before, "");
                    for (rendered, span) in &rendered_cells {
                        let trimmed_cell = rendered.strip_suffix('\n').unwrap_or(rendered.as_str());
                        values.extend(std::iter::repeat_n(trimmed_cell, *span));
                    }
                    values.extend(std::iter::repeat_n("", row.grid_after));
                    let row_has_text = write_table_row(&mut output, &values)?;
                    *has_text = *has_text || row_has_text;
                }
            }
        }
    }

    Ok(output.into_string())
}

fn is_ignored_subtree(local_tag: &[u8]) -> bool {
    matches!(
        local_tag,
        b"drawing"
            | b"pict"
            | b"Fallback"
            | b"del"
            | b"moveFrom"
            | b"instrText"
            | b"tblPr"
            | b"tblPrEx"
            | b"pPr"
            | b"rPr"
            | b"sectPr"
    )
}

fn is_line_break(element: &BytesStart<'_>) -> Result<bool, ExtractionError> {
    let br_type = get_attr_local_value(element, b"type")?;
    Ok(!matches!(br_type.as_deref(), Some("page" | "column")))
}

fn parse_grid_val(element: &BytesStart<'_>) -> Result<usize, ExtractionError> {
    let val = get_attr_local_value(element, b"val")?.unwrap_or_default();
    let parsed: usize = val
        .parse()
        .map_err(|_| ExtractionError::InvalidWordGridSpan)?;
    if parsed > MAX_COLUMNS {
        return Err(ExtractionError::InvalidWordGridSpan);
    }
    Ok(parsed)
}
