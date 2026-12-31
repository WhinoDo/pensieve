use serde::{Deserialize, Serialize};
use serde_json::Value;
use std::fmt;
use std::str::FromStr;

pub const MAX_ARCHIVE_BYTES: usize = 16 * 1024 * 1024;
pub const MAX_ARCHIVE_UNCOMPRESSED_BYTES: usize = 32 * 1024 * 1024;
pub const MAX_ARCHIVE_ENTRIES: usize = 64;
pub const MAX_IMPORT_NODES: usize = 1200;
pub const MAX_TREE_WALK_DEPTH: usize = 128;
pub const MAX_ABS_COORD: f64 = 1_000_000.0;
pub const MAX_NODE_ID_CHARS: usize = 64;
pub const MAX_TAG_CHARS: usize = 12;
pub const MAX_ICON_CHARS: usize = 8;
pub const MAX_LABEL_CHARS: usize = 240;
pub const MAX_NOTE_CHARS: usize = 8000;
pub const MAX_AI_REVIEW_CHARS: usize = 2000;
pub const MAX_LATEX_CHARS: usize = 600;
pub const MAX_EDGE_ID_CHARS: usize = 80;
pub const MAX_EDGE_RELATION_CHARS: usize = 40;
pub const MAX_EVIDENCE_ID_CHARS: usize = 128;
pub const MAX_BODY_CHARS: usize = 50_000;

pub const NATIVE_SCHEMA_VERSION: u32 = 1;

pub const VALID_CARD_KINDS: &[&str] = &[
    "issue",
    "conclusion",
    "formula",
    "fact",
    "action",
    "option",
    "pro",
    "con",
    "ghost_question",
    "source",
];

pub const VALID_ORIGINS: &[&str] = &["body", "node_input", "reference", "ai_diverged"];
pub const VALID_STAGES: &[&str] = &["committed", "candidate"];
pub const VALID_DEV_STATUSES: &[&str] =
    &["open", "investigating", "located", "verified", "pitfall"];

#[derive(Debug, thiserror::Error)]
pub enum ThinkingIoError {
    #[error("不支持的导入/导出格式：{0}")]
    UnsupportedFormat(String),
    #[error("安全策略拒绝：{0}")]
    SecurityViolation(String),
    #[error("格式解析失败：{0}")]
    InvalidPayload(String),
    #[error("缺少导入内容：{0}")]
    MissingContent(String),
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ImportFormat {
    Json,
    Md,
    Xmind,
    Canvas,
    Opml,
}

impl ImportFormat {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Json => "json",
            Self::Md => "md",
            Self::Xmind => "xmind",
            Self::Canvas => "canvas",
            Self::Opml => "opml",
        }
    }
}

impl fmt::Display for ImportFormat {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ImportFormat {
    type Err = ThinkingIoError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_lowercase().as_str() {
            "json" => Ok(Self::Json),
            "md" | "markdown" => Ok(Self::Md),
            "xmind" => Ok(Self::Xmind),
            "canvas" => Ok(Self::Canvas),
            "opml" => Ok(Self::Opml),
            other => Err(ThinkingIoError::UnsupportedFormat(other.to_string())),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ExportFormat {
    Dossier,
    Json,
    Md,
    Xmind,
    Canvas,
    Opml,
    Mermaid,
    Svg,
}

impl ExportFormat {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Dossier => "dossier",
            Self::Json => "json",
            Self::Md => "md",
            Self::Xmind => "xmind",
            Self::Canvas => "canvas",
            Self::Opml => "opml",
            Self::Mermaid => "mermaid",
            Self::Svg => "svg",
        }
    }

    pub const fn mime_type(self) -> &'static str {
        match self {
            Self::Dossier => "text/markdown; charset=utf-8",
            Self::Json => "application/json; charset=utf-8",
            Self::Md => "text/markdown; charset=utf-8",
            Self::Xmind => "application/vnd.xmind.workbook",
            Self::Canvas => "application/json; charset=utf-8",
            Self::Opml => "text/xml; charset=utf-8",
            Self::Mermaid => "text/plain; charset=utf-8",
            Self::Svg => "image/svg+xml; charset=utf-8",
        }
    }

    pub const fn extension(self) -> &'static str {
        match self {
            Self::Dossier => ".dossier.md",
            Self::Json => ".pensieve-board.json",
            Self::Md => ".md",
            Self::Xmind => ".xmind",
            Self::Canvas => ".canvas",
            Self::Opml => ".opml",
            Self::Mermaid => ".mmd",
            Self::Svg => ".svg",
        }
    }
}

impl fmt::Display for ExportFormat {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for ExportFormat {
    type Err = ThinkingIoError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_lowercase().as_str() {
            "dossier" => Ok(Self::Dossier),
            "json" => Ok(Self::Json),
            "md" | "markdown" => Ok(Self::Md),
            "xmind" => Ok(Self::Xmind),
            "canvas" => Ok(Self::Canvas),
            "opml" => Ok(Self::Opml),
            "mermaid" | "mmd" => Ok(Self::Mermaid),
            "svg" => Ok(Self::Svg),
            other => Err(ThinkingIoError::UnsupportedFormat(other.to_string())),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum SvgThemeMode {
    #[default]
    Adaptive,
    Light,
    Dark,
}

impl SvgThemeMode {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Adaptive => "adaptive",
            Self::Light => "light",
            Self::Dark => "dark",
        }
    }
}

impl FromStr for SvgThemeMode {
    type Err = ThinkingIoError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_lowercase().as_str() {
            "adaptive" | "" => Ok(Self::Adaptive),
            "light" => Ok(Self::Light),
            "dark" => Ok(Self::Dark),
            other => Err(ThinkingIoError::UnsupportedFormat(format!(
                "svg_theme={other}"
            ))),
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
pub enum MermaidDirection {
    #[default]
    #[serde(rename = "TD")]
    Td,
    #[serde(rename = "LR")]
    Lr,
}

impl MermaidDirection {
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Td => "TD",
            Self::Lr => "LR",
        }
    }
}

impl FromStr for MermaidDirection {
    type Err = ThinkingIoError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s.trim().to_ascii_uppercase().as_str() {
            "TD" | "TB" | "" => Ok(Self::Td),
            "LR" => Ok(Self::Lr),
            other => Err(ThinkingIoError::UnsupportedFormat(format!(
                "direction={other}"
            ))),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct ImportedBoard {
    pub title: String,
    pub body: String,
    pub graph: Value,
    pub source_format: ImportFormat,
    pub mood: Option<String>,
    pub energy: Option<String>,
    pub suggest_ai_extract: bool,
    pub warnings: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct ExportOptions<'a> {
    pub fmt: ExportFormat,
    pub board_id: Option<&'a str>,
    pub title: &'a str,
    pub body: &'a str,
    pub graph: &'a Value,
    pub mood: Option<&'a str>,
    pub energy: Option<&'a str>,
    pub include_candidates: bool,
    pub direction: MermaidDirection,
    pub references: Option<&'a [Value]>,
    pub svg_theme: SvgThemeMode,
}

impl<'a> ExportOptions<'a> {
    pub fn new(fmt: ExportFormat, title: &'a str, body: &'a str, graph: &'a Value) -> Self {
        Self {
            fmt,
            board_id: None,
            title,
            body,
            graph,
            mood: None,
            energy: None,
            include_candidates: false,
            direction: MermaidDirection::Td,
            references: None,
            svg_theme: SvgThemeMode::Adaptive,
        }
    }
}
