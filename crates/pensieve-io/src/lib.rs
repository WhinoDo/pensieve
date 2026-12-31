//! Pure-Rust multi-format thinking board import/export engine (Native JSON, Markdown, XMind, Obsidian Canvas, OPML, Mermaid, SVG, Dossier).

#![forbid(unsafe_code)]

mod common;
mod export;
mod import;
mod svg;
pub mod svg_math;
mod types;

pub use common::{
    break_parent_cycles, clamp_coord, detect_import_format, escape_xml, escape_xml_attr,
    is_non_tree_report, sanitize_export_filename,
};
pub use export::{
    export_board_payload, export_canvas, export_markdown, export_mermaid, export_native_json,
    export_opml, export_research_dossier, export_xmind_bytes,
};
pub use import::{
    import_board_payload, import_canvas, import_markdown, import_native_json, import_opml,
    import_xmind_bytes,
};
pub use svg::{export_svg, render_board_svg};
pub use svg_math::{
    apply_math_style, layout_math_ast, measure_math_str, plan_svg_math_block, render_math_delim,
    render_svg_math_block, split_top_level_latex_lines, AccentKind, MathAst, MathFont, MathSpacing,
    SvgMathBlockPlan, SvgMathBox, TexParser, MAX_TEX_DEPTH, MAX_TEX_TOKENS,
};
pub use types::{
    ExportFormat, ExportOptions, ImportFormat, ImportedBoard, MermaidDirection, SvgThemeMode,
    ThinkingIoError, MAX_ABS_COORD, MAX_AI_REVIEW_CHARS, MAX_ARCHIVE_BYTES, MAX_ARCHIVE_ENTRIES,
    MAX_ARCHIVE_UNCOMPRESSED_BYTES, MAX_BODY_CHARS, MAX_EDGE_ID_CHARS, MAX_EDGE_RELATION_CHARS,
    MAX_EVIDENCE_ID_CHARS, MAX_ICON_CHARS, MAX_IMPORT_NODES, MAX_LABEL_CHARS, MAX_LATEX_CHARS,
    MAX_NODE_ID_CHARS, MAX_NOTE_CHARS, MAX_TAG_CHARS, MAX_TREE_WALK_DEPTH, NATIVE_SCHEMA_VERSION,
    VALID_CARD_KINDS, VALID_DEV_STATUSES, VALID_ORIGINS, VALID_STAGES,
};

#[cfg(test)]
mod tests;
