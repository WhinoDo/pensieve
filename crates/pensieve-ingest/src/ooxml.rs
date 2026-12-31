//! Shared OOXML relationship resolution and XML attribute helpers for `office_guard`, `xlsx`, and `docx`.

use std::borrow::Cow;
use std::collections::HashMap;
use std::io::Cursor;

use quick_xml::events::{BytesStart, Event};
use quick_xml::Reader;
use zip::ZipArchive;

use crate::office_guard::{
    contains_dtd_or_entity_decl, read_archive_xml_member, resolve_xml_general_ref,
};
use crate::types::ExtractionError;

#[derive(Debug, Clone)]
pub(crate) struct RelEntry {
    pub rel_type: String,
    pub target: String,
}

/// Checks that a normalized internal OOXML relationship target is a safe archive-relative
/// `.xml` or `.rels` path (case-insensitive).
pub(crate) fn is_allowed_xml_target(path: &str) -> bool {
    let lower = path.to_ascii_lowercase();
    !path.is_empty()
        && !path.starts_with('/')
        && !path.starts_with('\\')
        && !path.contains('\\')
        && !path.contains(':')
        && !path.contains('\0')
        && !path
            .split('/')
            .any(|seg| seg.is_empty() || seg == "." || seg == "..")
        && (lower.ends_with(".xml") || lower.ends_with(".rels"))
}

pub(crate) fn ensure_allowed_xml_target(path: &str) -> Result<(), ExtractionError> {
    if is_allowed_xml_target(path) {
        Ok(())
    } else {
        Err(ExtractionError::InvalidOfficeMemberPath)
    }
}

pub(crate) fn resolve_office_document_path(
    archive: &mut ZipArchive<Cursor<&[u8]>>,
    default_path: &str,
) -> Result<String, ExtractionError> {
    ensure_allowed_xml_target(default_path)?;
    let Some(root_rels) = read_archive_xml_member(archive, "_rels/.rels")? else {
        return Ok(default_path.to_string());
    };
    let rels = parse_relationships(&root_rels, "")?;
    for entry in rels.values() {
        if entry.rel_type.ends_with("/officeDocument") && !entry.target.is_empty() {
            ensure_allowed_xml_target(&entry.target)?;
            return Ok(entry.target.clone());
        }
    }
    Ok(default_path.to_string())
}

pub(crate) fn derive_rels_path(part_path: &str) -> (String, String) {
    match part_path.rsplit_once('/') {
        Some((dir, file)) => (dir.to_string(), format!("{dir}/_rels/{file}.rels")),
        None => (String::new(), format!("_rels/{part_path}.rels")),
    }
}

pub(crate) fn normalize_zip_target(base_dir: &str, target: &str) -> String {
    if target.contains('\\') || target.contains(':') || target.contains('\0') {
        return target.to_string();
    }
    let combined = if let Some(stripped) = target.strip_prefix('/') {
        stripped.to_string()
    } else if base_dir.is_empty() {
        target.to_string()
    } else {
        format!("{base_dir}/{target}")
    };

    let mut stack = Vec::new();
    for seg in combined.split('/') {
        if seg.is_empty() || seg == "." {
            continue;
        }
        if seg == ".." {
            if stack.last().is_some_and(|&top| top != "..") {
                let _ = stack.pop();
            } else {
                stack.push("..");
            }
        } else {
            stack.push(seg);
        }
    }
    stack.join("/")
}

pub(crate) fn parse_relationships(
    xml: &str,
    base_dir: &str,
) -> Result<HashMap<String, RelEntry>, ExtractionError> {
    if contains_dtd_or_entity_decl(xml) {
        return Err(ExtractionError::DisallowedXmlDtdOrEntity);
    }
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(false);
    let mut map = HashMap::new();

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::GeneralRef(ref entity)) => {
                let _ = resolve_xml_general_ref(entity)?;
            }
            Ok(Event::Start(ref e) | Event::Empty(ref e)) => {
                if e.local_name().as_ref() == b"Relationship" {
                    let id = get_attr_local_value(e, b"Id")?.unwrap_or_default();
                    let rel_type = get_attr_local_value(e, b"Type")?.unwrap_or_default();
                    let raw_target = get_attr_local_value(e, b"Target")?.unwrap_or_default();
                    let target_mode = get_attr_local_value(e, b"TargetMode")?.unwrap_or_default();
                    if !id.is_empty() && !target_mode.eq_ignore_ascii_case("External") {
                        map.insert(
                            id,
                            RelEntry {
                                rel_type,
                                target: normalize_zip_target(base_dir, &raw_target),
                            },
                        );
                    }
                }
            }
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }
    Ok(map)
}

pub(crate) fn get_attr_value(
    element: &BytesStart<'_>,
    exact_key: &[u8],
) -> Result<Option<String>, ExtractionError> {
    for attr in element.attributes().with_checks(true) {
        let attr = attr.map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
        if attr.key.as_ref() == exact_key {
            return decode_attr_value(&attr).map(Some);
        }
    }
    Ok(None)
}

pub(crate) fn get_attr_local_value(
    element: &BytesStart<'_>,
    local_key: &[u8],
) -> Result<Option<String>, ExtractionError> {
    for attr in element.attributes().with_checks(true) {
        let attr = attr.map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
        if attr.key.local_name().as_ref() == local_key {
            return decode_attr_value(&attr).map(Some);
        }
    }
    Ok(None)
}

pub(crate) fn decode_attr_value(
    attr: &quick_xml::events::attributes::Attribute<'_>,
) -> Result<String, ExtractionError> {
    let raw_str =
        std::str::from_utf8(&attr.value).map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
    check_attr_entities(raw_str)?;
    attr.unescape_value()
        .map(Cow::into_owned)
        .map_err(|_| ExtractionError::CorruptOrUnreadableFile)
}

fn check_attr_entities(raw: &str) -> Result<(), ExtractionError> {
    let mut rest = raw;
    while let Some(amp_idx) = rest.find('&') {
        let after_amp = &rest[amp_idx + 1..];
        let Some(semi_idx) = after_amp.find(';') else {
            return Err(ExtractionError::CorruptOrUnreadableFile);
        };
        let entity = &after_amp[..semi_idx];
        if !entity.starts_with('#') && !matches!(entity, "lt" | "gt" | "amp" | "apos" | "quot") {
            return Err(ExtractionError::DisallowedXmlDtdOrEntity);
        }
        rest = &after_amp[semi_idx + 1..];
    }
    Ok(())
}

pub(crate) fn parse_shared_strings(xml: &str) -> Result<Vec<String>, ExtractionError> {
    if contains_dtd_or_entity_decl(xml) {
        return Err(ExtractionError::DisallowedXmlDtdOrEntity);
    }
    let mut reader = Reader::from_str(xml);
    reader.config_mut().trim_text(false);

    let mut items = Vec::new();
    let mut in_si = false;
    let mut in_t = false;
    let mut rph_depth = 0usize;
    let mut current = String::new();

    loop {
        match reader.read_event() {
            Ok(Event::DocType(_)) => return Err(ExtractionError::DisallowedXmlDtdOrEntity),
            Ok(Event::Start(ref e)) => match e.local_name().as_ref() {
                b"si" => {
                    in_si = true;
                    current.clear();
                }
                b"rPh" if in_si => rph_depth += 1,
                b"t" if in_si && rph_depth == 0 => in_t = true,
                _ => {}
            },
            Ok(Event::Empty(ref e)) if e.local_name().as_ref() == b"si" => {
                items.push(String::new());
            }
            Ok(Event::Text(ref e)) if in_si && in_t && rph_depth == 0 => {
                let text = e
                    .xml10_content()
                    .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
                current.push_str(&text);
            }
            Ok(Event::CData(ref e)) if in_si && in_t && rph_depth == 0 => {
                let text = e
                    .xml10_content()
                    .map_err(|_| ExtractionError::CorruptOrUnreadableFile)?;
                current.push_str(&text);
            }
            Ok(Event::GeneralRef(ref entity)) => {
                let ch = resolve_xml_general_ref(entity)?;
                if in_si && in_t && rph_depth == 0 {
                    current.push(ch);
                }
            }
            Ok(Event::End(ref e)) => match e.local_name().as_ref() {
                b"t" if in_t => in_t = false,
                b"rPh" if rph_depth > 0 => rph_depth -= 1,
                b"si" if in_si => {
                    in_si = false;
                    in_t = false;
                    rph_depth = 0;
                    items.push(std::mem::take(&mut current));
                }
                _ => {}
            },
            Ok(Event::Eof) => break,
            Ok(_) => {}
            Err(_) => return Err(ExtractionError::CorruptOrUnreadableFile),
        }
    }

    Ok(items)
}
