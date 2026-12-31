//! Bounded streaming PDF filter pipeline decoder (`FlateDecode`, `ASCIIHexDecode`, `ASCII85Decode`).
//!
//! Eliminates uncapped `lopdf::Stream::decompressed_content()` calls by streaming through
//! `flate2::read::ZlibDecoder` / `DeflateDecoder` with `Read::take((max_pdf_stream + 1) as u64)`
//! and enforcing strict byte caps at every stage of multi-filter chains.

use std::io::{Cursor, Read};

use flate2::read::{DeflateDecoder, ZlibDecoder};
use lopdf::{Dictionary, Document, Object, Stream};

use crate::types::ExtractionError;

/// Maximum number of chained filters permitted on a single PDF stream.
pub(crate) const MAX_PDF_FILTER_CHAIN: usize = 8;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
struct FlatePredictorParams {
    predictor: usize,
    colors: usize,
    bits_per_component: usize,
    columns: usize,
}

impl Default for FlatePredictorParams {
    fn default() -> Self {
        Self {
            predictor: 1,
            colors: 1,
            bits_per_component: 8,
            columns: 1,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum PdfFilterStep {
    Flate(FlatePredictorParams),
    AsciiHex,
    Ascii85,
}

/// Validates a PDF stream's declared `/Length`, raw byte size, and `/Filter` pipeline,
/// returning the bounded decoded bytes (`<= max_pdf_stream`) without RAM amplification.
pub(crate) fn decode_pdf_stream_bounded(
    doc: &Document,
    stream: &Stream,
    max_pdf_stream: usize,
) -> Result<Vec<u8>, ExtractionError> {
    if stream.dict.has(b"F") || stream.dict.has(b"FFilter") {
        return Err(ExtractionError::PdfIncompleteParse);
    }
    if stream.content.len() > max_pdf_stream {
        return Err(ExtractionError::PdfResourceLimitExceeded);
    }
    validate_declared_stream_length(doc, &stream.dict, max_pdf_stream)?;

    let steps = resolve_filter_pipeline(doc, &stream.dict)?;
    if steps.is_empty() {
        return Ok(stream.content.clone());
    }

    let mut current: &[u8] = &stream.content;
    let mut owned_buf: Vec<u8>;
    for step in steps {
        let next = match step {
            PdfFilterStep::Flate(params) => decode_flate_bounded(current, max_pdf_stream, params)?,
            PdfFilterStep::AsciiHex => decode_ascii_hex_bounded(current, max_pdf_stream)?,
            PdfFilterStep::Ascii85 => decode_ascii85_bounded(current, max_pdf_stream)?,
        };
        owned_buf = next;
        current = &owned_buf;
    }
    Ok(current.to_vec())
}

pub(crate) fn validate_declared_stream_length(
    doc: &Document,
    dict: &Dictionary,
    max_pdf_stream: usize,
) -> Result<(), ExtractionError> {
    let Ok(raw_len_obj) = dict.get(b"Length") else {
        return Ok(());
    };
    let resolved = resolve_indirect_once(doc, raw_len_obj);
    if let Ok(declared_len) = resolved.as_i64() {
        let parsed_len =
            usize::try_from(declared_len).map_err(|_| ExtractionError::PdfResourceLimitExceeded)?;
        if parsed_len > max_pdf_stream {
            return Err(ExtractionError::PdfResourceLimitExceeded);
        }
    }
    Ok(())
}

fn resolve_indirect_once<'a>(doc: &'a Document, obj: &'a Object) -> &'a Object {
    match obj {
        Object::Reference(id) => doc.get_object(*id).unwrap_or(obj),
        other => other,
    }
}

fn resolve_filter_pipeline(
    doc: &Document,
    dict: &Dictionary,
) -> Result<Vec<PdfFilterStep>, ExtractionError> {
    let Ok(raw_filter) = dict.get(b"Filter") else {
        return Ok(Vec::new());
    };
    let filter_obj = resolve_indirect_once(doc, raw_filter);
    let parms_obj = dict
        .get(b"DecodeParms")
        .or_else(|_| dict.get(b"DP"))
        .ok()
        .map(|o| resolve_indirect_once(doc, o));

    match filter_obj {
        Object::Null => Ok(Vec::new()),
        Object::Name(name) => {
            let parm_dict = parms_obj.and_then(|p| resolve_indirect_once(doc, p).as_dict().ok());
            Ok(vec![parse_single_filter(doc, name, parm_dict)?])
        }
        Object::Array(items) => {
            if items.len() > MAX_PDF_FILTER_CHAIN {
                return Err(ExtractionError::PdfResourceLimitExceeded);
            }
            let parm_array = parms_obj.and_then(|p| p.as_array().ok());
            let mut steps = Vec::with_capacity(items.len());
            for (idx, item) in items.iter().enumerate() {
                let resolved_item = resolve_indirect_once(doc, item);
                let Ok(name) = resolved_item.as_name() else {
                    return Err(ExtractionError::PdfIncompleteParse);
                };
                let step_parm = parm_array
                    .and_then(|arr| arr.get(idx))
                    .map(|p| resolve_indirect_once(doc, p))
                    .and_then(|p| p.as_dict().ok());
                steps.push(parse_single_filter(doc, name, step_parm)?);
            }
            Ok(steps)
        }
        _ => Err(ExtractionError::PdfIncompleteParse),
    }
}

fn parse_single_filter(
    doc: &Document,
    name: &[u8],
    parm_dict: Option<&Dictionary>,
) -> Result<PdfFilterStep, ExtractionError> {
    match name {
        b"FlateDecode" | b"Fl" => {
            let params = parse_flate_predictor_params(doc, parm_dict)?;
            Ok(PdfFilterStep::Flate(params))
        }
        b"ASCIIHexDecode" | b"AHx" => Ok(PdfFilterStep::AsciiHex),
        b"ASCII85Decode" | b"A85" => Ok(PdfFilterStep::Ascii85),
        _ => Err(ExtractionError::PdfIncompleteParse),
    }
}

fn parse_flate_predictor_params(
    doc: &Document,
    parm_dict: Option<&Dictionary>,
) -> Result<FlatePredictorParams, ExtractionError> {
    let Some(d) = parm_dict else {
        return Ok(FlatePredictorParams::default());
    };
    let get_usize = |key: &[u8], default: usize| -> Result<usize, ExtractionError> {
        let Ok(obj) = d.get(key) else {
            return Ok(default);
        };
        let resolved = resolve_indirect_once(doc, obj);
        if matches!(resolved, Object::Null) {
            return Ok(default);
        }
        let raw = resolved
            .as_i64()
            .map_err(|_| ExtractionError::PdfIncompleteParse)?;
        usize::try_from(raw).map_err(|_| ExtractionError::PdfIncompleteParse)
    };

    let predictor = get_usize(b"Predictor", 1)?;
    if predictor <= 1 {
        return Ok(FlatePredictorParams::default());
    }
    let colors = get_usize(b"Colors", 1)?;
    let bits_per_component = get_usize(b"BitsPerComponent", 8)?;
    let columns = get_usize(b"Columns", 1)?;
    if colors == 0
        || colors > 32
        || bits_per_component != 8
        || columns == 0
        || !(predictor == 2 || (10..=15).contains(&predictor))
    {
        return Err(ExtractionError::PdfIncompleteParse);
    }
    Ok(FlatePredictorParams {
        predictor,
        colors,
        bits_per_component,
        columns,
    })
}

fn has_valid_zlib_header(input: &[u8]) -> bool {
    if input.len() < 2 {
        return false;
    }
    let (cmf, flg) = (input[0], input[1]);
    (cmf & 0x0F) == 8 && (cmf >> 4) <= 7 && u16::from_be_bytes([cmf, flg]).is_multiple_of(31)
}

fn decode_flate_bounded(
    input: &[u8],
    max_pdf_stream: usize,
    params: FlatePredictorParams,
) -> Result<Vec<u8>, ExtractionError> {
    let cap_plus_one = (max_pdf_stream as u64).saturating_add(1);
    let mut out = Vec::new();
    let zlib_res = ZlibDecoder::new(Cursor::new(input))
        .take(cap_plus_one)
        .read_to_end(&mut out);

    if out.len() > max_pdf_stream {
        return Err(ExtractionError::PdfResourceLimitExceeded);
    }

    let decoded = match zlib_res {
        Ok(_) => out,
        Err(_) if !has_valid_zlib_header(input) => {
            let mut raw_out = Vec::new();
            let raw_res = DeflateDecoder::new(Cursor::new(input))
                .take(cap_plus_one)
                .read_to_end(&mut raw_out);
            if raw_out.len() > max_pdf_stream {
                return Err(ExtractionError::PdfResourceLimitExceeded);
            }
            raw_res.map_err(|_| ExtractionError::PdfIncompleteParse)?;
            raw_out
        }
        Err(_) => return Err(ExtractionError::PdfIncompleteParse),
    };

    if params.predictor <= 1 {
        return Ok(decoded);
    }
    apply_flate_predictor(&decoded, max_pdf_stream, params)
}

fn apply_flate_predictor(
    data: &[u8],
    max_pdf_stream: usize,
    params: FlatePredictorParams,
) -> Result<Vec<u8>, ExtractionError> {
    let bpp = params
        .colors
        .checked_mul(params.bits_per_component / 8)
        .filter(|&v| v > 0)
        .ok_or(ExtractionError::PdfIncompleteParse)?;
    let row_bytes = params
        .columns
        .checked_mul(bpp)
        .filter(|&v| v > 0 && v <= max_pdf_stream)
        .ok_or(ExtractionError::PdfResourceLimitExceeded)?;

    if params.predictor == 2 {
        if !data.len().is_multiple_of(row_bytes) {
            return Err(ExtractionError::PdfIncompleteParse);
        }
        let mut out = data.to_vec();
        for row in out.chunks_exact_mut(row_bytes) {
            for i in bpp..row_bytes {
                row[i] = row[i].wrapping_add(row[i - bpp]);
            }
        }
        return Ok(out);
    }

    // PNG predictors (10..=15): each scanline is prefixed with 1 filter-type byte.
    let stride = row_bytes
        .checked_add(1)
        .ok_or(ExtractionError::PdfResourceLimitExceeded)?;
    if !data.len().is_multiple_of(stride) {
        return Err(ExtractionError::PdfIncompleteParse);
    }
    let row_count = data.len() / stride;
    let out_len = row_count
        .checked_mul(row_bytes)
        .filter(|&n| n <= max_pdf_stream)
        .ok_or(ExtractionError::PdfResourceLimitExceeded)?;

    let mut out = Vec::with_capacity(out_len);
    let mut prev = vec![0u8; row_bytes];
    let mut cur = vec![0u8; row_bytes];

    for raw_row in data.chunks_exact(stride) {
        let filter_type = raw_row[0];
        let body = &raw_row[1..];
        for i in 0..row_bytes {
            let left = if i >= bpp { cur[i - bpp] } else { 0 };
            let up = prev[i];
            let up_left = if i >= bpp { prev[i - bpp] } else { 0 };
            cur[i] = match filter_type {
                0 => body[i],
                1 => body[i].wrapping_add(left),
                2 => body[i].wrapping_add(up),
                3 => {
                    let avg = ((u16::from(left) + u16::from(up)) / 2) as u8;
                    body[i].wrapping_add(avg)
                }
                4 => body[i].wrapping_add(paeth_predictor(left, up, up_left)),
                _ => return Err(ExtractionError::PdfIncompleteParse),
            };
        }
        out.extend_from_slice(&cur);
        prev.copy_from_slice(&cur);
    }
    Ok(out)
}

fn paeth_predictor(a: u8, b: u8, c: u8) -> u8 {
    let p = i32::from(a) + i32::from(b) - i32::from(c);
    let pa = (p - i32::from(a)).abs();
    let pb = (p - i32::from(b)).abs();
    let pc = (p - i32::from(c)).abs();
    if pa <= pb && pa <= pc {
        a
    } else if pb <= pc {
        b
    } else {
        c
    }
}

const fn is_pdf_whitespace(b: u8) -> bool {
    matches!(b, 0x00 | 0x09 | 0x0A | 0x0C | 0x0D | 0x20)
}

const fn hex_nibble(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

fn decode_ascii_hex_bounded(
    input: &[u8],
    max_pdf_stream: usize,
) -> Result<Vec<u8>, ExtractionError> {
    let mut out = Vec::new();
    let mut high_nibble: Option<u8> = None;

    for &b in input {
        if is_pdf_whitespace(b) {
            continue;
        }
        if b == b'>' {
            break;
        }
        let Some(nib) = hex_nibble(b) else {
            return Err(ExtractionError::PdfIncompleteParse);
        };
        if let Some(hi) = high_nibble.take() {
            if out.len() >= max_pdf_stream {
                return Err(ExtractionError::PdfResourceLimitExceeded);
            }
            out.push((hi << 4) | nib);
        } else {
            high_nibble = Some(nib);
        }
    }

    if let Some(hi) = high_nibble {
        if out.len() >= max_pdf_stream {
            return Err(ExtractionError::PdfResourceLimitExceeded);
        }
        out.push(hi << 4);
    }
    Ok(out)
}

fn decode_ascii85_bounded(input: &[u8], max_pdf_stream: usize) -> Result<Vec<u8>, ExtractionError> {
    let mut out = Vec::new();
    let mut group = [0u64; 5];
    let mut count = 0usize;
    let mut idx = 0usize;
    while idx < input.len() && is_pdf_whitespace(input[idx]) {
        idx += 1;
    }
    if idx + 1 < input.len() && input[idx] == b'<' && input[idx + 1] == b'~' {
        idx += 2;
    }

    while idx < input.len() {
        let b = input[idx];
        idx += 1;

        if is_pdf_whitespace(b) {
            continue;
        }
        if b == b'~' {
            while idx < input.len() && is_pdf_whitespace(input[idx]) {
                idx += 1;
            }
            if idx >= input.len() || input[idx] != b'>' {
                return Err(ExtractionError::PdfIncompleteParse);
            }
            break;
        }
        if b == b'z' {
            if count != 0 {
                return Err(ExtractionError::PdfIncompleteParse);
            }
            if out.len().saturating_add(4) > max_pdf_stream {
                return Err(ExtractionError::PdfResourceLimitExceeded);
            }
            out.extend_from_slice(&[0, 0, 0, 0]);
            continue;
        }
        if !(b'!'..=b'u').contains(&b) {
            return Err(ExtractionError::PdfIncompleteParse);
        }

        group[count] = u64::from(b - b'!');
        count += 1;
        if count == 5 {
            let acc =
                (((group[0] * 85 + group[1]) * 85 + group[2]) * 85 + group[3]) * 85 + group[4];
            let word = u32::try_from(acc).map_err(|_| ExtractionError::PdfIncompleteParse)?;
            if out.len().saturating_add(4) > max_pdf_stream {
                return Err(ExtractionError::PdfResourceLimitExceeded);
            }
            out.extend_from_slice(&word.to_be_bytes());
            count = 0;
        }
    }

    if count == 1 {
        return Err(ExtractionError::PdfIncompleteParse);
    }
    if count > 1 {
        for slot in &mut group[count..5] {
            *slot = 84;
        }
        let acc = (((group[0] * 85 + group[1]) * 85 + group[2]) * 85 + group[3]) * 85 + group[4];
        let word = u32::try_from(acc).map_err(|_| ExtractionError::PdfIncompleteParse)?;
        let emit_len = count - 1;
        if out.len().saturating_add(emit_len) > max_pdf_stream {
            return Err(ExtractionError::PdfResourceLimitExceeded);
        }
        out.extend_from_slice(&word.to_be_bytes()[..emit_len]);
    }
    Ok(out)
}
