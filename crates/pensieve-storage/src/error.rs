//! Domain and persistence errors for `pensieve-storage`.

use pensieve_domain::{CanonicalError, SpanError};
use serde_json::Value;

/// Convenient result alias for storage operations.
pub type StorageResult<T> = Result<T, StorageError>;

/// Structured error type covering SQLite persistence, schema compatibility guards,
/// full-backup validation, optimistic concurrency conflicts, and domain input errors.
#[derive(Debug, thiserror::Error)]
pub enum StorageError {
    /// Database contains unsupported future migrations, non-contiguous migration history,
    /// corrupt existing table columns, or an incompatible mobile-sync contract version.
    #[error("{0}")]
    SchemaCompatibility(String),

    /// A numbered SQL migration failed and was rolled back atomically.
    #[error("数据库迁移 v{version} 失败：{message}")]
    Migration { version: i64, message: String },

    /// Requested entity, document, or import batch does not exist (`HTTP 404`).
    #[error("{0}")]
    NotFound(String),

    /// Malformed request parameter or invalid input (`HTTP 400`).
    #[error("{0}")]
    BadRequest(String),

    /// Structured malformed request payload (`HTTP 400`).
    #[error("请求参数错误")]
    BadRequestDetail(Value),

    /// Full-backup envelope, checksum, schema, or empty-database restore guard failed (`HTTP 400`).
    #[error("{0}")]
    BackupValidation(String),

    /// Inbox preview hash no longer matches the submitted document list (`HTTP 409`).
    #[error("{0}")]
    PreviewChanged(String),

    /// Domain state conflict such as pending lite-sync branch rollback or conflict version mismatch (`HTTP 409`).
    #[error("{0}")]
    Conflict(String),

    /// Structured domain state conflict (`HTTP 409`).
    #[error("状态冲突")]
    ConflictDetail(Value),

    /// Optimistic concurrency (`expected_version`) mismatch or missing version on draft/submit (`HTTP 409`).
    #[error("{message}")]
    DraftConflict {
        message: String,
        current_version: i64,
        server_draft: Option<Value>,
    },

    /// Requested entity has been permanently withdrawn (`HTTP 410`).
    #[error("{0}")]
    Gone(String),

    /// UTF-16 or Unicode code-point span validation failed (`HTTP 422`).
    #[error(transparent)]
    Span(#[from] SpanError),

    /// Semantic validation error on submittable content (`HTTP 422`).
    #[error("{0}")]
    UnprocessableEntity(String),

    /// Canonical JSON serialization error.
    #[error(transparent)]
    Canonical(#[from] CanonicalError),

    /// Underlying SQLite error.
    #[error(transparent)]
    Sqlite(#[from] rusqlite::Error),

    /// JSON serialization/deserialization error.
    #[error(transparent)]
    Json(#[from] serde_json::Error),

    /// Filesystem I/O error.
    #[error(transparent)]
    Io(#[from] std::io::Error),

    /// Internal mutex poisoned by a panicking thread.
    #[error("数据库连接锁已损坏")]
    LockPoisoned,
}

impl StorageError {
    /// Maps this storage error to its canonical HTTP status code (`400`, `404`, `409`, `422`, `500`).
    #[must_use]
    pub const fn status_code(&self) -> u16 {
        match self {
            Self::NotFound(_) => 404,
            Self::Gone(_) => 410,
            Self::BadRequest(_) | Self::BadRequestDetail(_) | Self::BackupValidation(_) => 400,
            Self::PreviewChanged(_)
            | Self::Conflict(_)
            | Self::ConflictDetail(_)
            | Self::DraftConflict { .. } => 409,
            Self::Span(_) | Self::UnprocessableEntity(_) => 422,
            Self::SchemaCompatibility(_)
            | Self::Migration { .. }
            | Self::Canonical(_)
            | Self::Sqlite(_)
            | Self::Json(_)
            | Self::Io(_)
            | Self::LockPoisoned => 500,
        }
    }

    /// Returns `true` when this error is a schema compatibility rejection.
    #[must_use]
    pub const fn is_schema_compatibility(&self) -> bool {
        matches!(self, Self::SchemaCompatibility(_))
    }

    /// Returns the authoritative server draft attached to a `409` [`StorageError::DraftConflict`], if any.
    #[must_use]
    pub const fn server_draft(&self) -> Option<&Value> {
        match self {
            Self::DraftConflict { server_draft, .. } => server_draft.as_ref(),
            _ => None,
        }
    }
}
