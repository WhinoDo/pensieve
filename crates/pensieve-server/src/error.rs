//! HTTP error envelopes for standard Pensieve routes (`{"detail": ...}`)
//! and frozen mobile-sync routes (`{"code": ..., "message": ..., "retryable": ...}`).

use axum::extract::rejection::JsonRejection;
use axum::extract::{FromRequest, Request};
use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use pensieve_storage::StorageError;
use serde::de::DeserializeOwned;
use serde_json::{json, Value};

/// Standard Pensieve API error rendering `{"detail": <string_or_object>}`.
#[derive(Debug, Clone)]
pub struct ApiError {
    pub status: StatusCode,
    pub detail: Value,
}

impl ApiError {
    #[must_use]
    pub fn new(status: StatusCode, detail: impl Into<Value>) -> Self {
        Self {
            status,
            detail: detail.into(),
        }
    }

    #[must_use]
    pub fn bad_request(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::BAD_REQUEST, Value::String(msg.into()))
    }

    #[must_use]
    pub fn bad_request_detail(detail: Value) -> Self {
        Self::new(StatusCode::BAD_REQUEST, detail)
    }

    #[must_use]
    pub fn unauthorized(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::UNAUTHORIZED, Value::String(msg.into()))
    }

    #[must_use]
    pub fn unauthorized_detail(detail: Value) -> Self {
        Self::new(StatusCode::UNAUTHORIZED, detail)
    }

    #[must_use]
    pub fn forbidden(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::FORBIDDEN, Value::String(msg.into()))
    }

    #[must_use]
    pub fn forbidden_detail(detail: Value) -> Self {
        Self::new(StatusCode::FORBIDDEN, detail)
    }

    #[must_use]
    pub fn not_found(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::NOT_FOUND, Value::String(msg.into()))
    }

    #[must_use]
    pub fn conflict(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::CONFLICT, Value::String(msg.into()))
    }

    #[must_use]
    pub fn conflict_detail(detail: Value) -> Self {
        Self::new(StatusCode::CONFLICT, detail)
    }

    #[must_use]
    pub fn payload_too_large(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::PAYLOAD_TOO_LARGE, Value::String(msg.into()))
    }

    #[must_use]
    pub fn unsupported_media_type(msg: impl Into<String>) -> Self {
        Self::new(
            StatusCode::UNSUPPORTED_MEDIA_TYPE,
            Value::String(msg.into()),
        )
    }

    #[must_use]
    pub fn unprocessable(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::UNPROCESSABLE_ENTITY, Value::String(msg.into()))
    }

    #[must_use]
    pub fn unprocessable_detail(detail: Value) -> Self {
        Self::new(StatusCode::UNPROCESSABLE_ENTITY, detail)
    }

    #[must_use]
    pub fn too_many_requests(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::TOO_MANY_REQUESTS, Value::String(msg.into()))
    }

    #[must_use]
    pub fn service_unavailable(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::SERVICE_UNAVAILABLE, Value::String(msg.into()))
    }

    #[must_use]
    pub fn internal(msg: impl Into<String>) -> Self {
        Self::new(StatusCode::INTERNAL_SERVER_ERROR, Value::String(msg.into()))
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> Response {
        (self.status, Json(json!({ "detail": self.detail }))).into_response()
    }
}

impl From<StorageError> for ApiError {
    fn from(err: StorageError) -> Self {
        match err {
            StorageError::NotFound(msg) => Self::not_found(msg),
            StorageError::Gone(msg) => Self::new(StatusCode::GONE, Value::String(msg)),
            StorageError::BadRequest(msg) | StorageError::BackupValidation(msg) => {
                Self::bad_request(msg)
            }
            StorageError::BadRequestDetail(detail) => Self::bad_request_detail(detail),
            StorageError::PreviewChanged(msg) | StorageError::Conflict(msg) => Self::conflict(msg),
            StorageError::ConflictDetail(detail) => Self::conflict_detail(detail),
            StorageError::DraftConflict {
                message,
                server_draft,
                ..
            } => Self::conflict_detail(json!({
                "code": "version_conflict",
                "message": message,
                "server_draft": server_draft,
            })),
            StorageError::Span(span_err) => Self::unprocessable(span_err.to_string()),
            StorageError::UnprocessableEntity(msg) => Self::unprocessable(msg),
            StorageError::SchemaCompatibility(msg) => Self::internal(msg),
            StorageError::Migration { .. }
            | StorageError::Canonical(_)
            | StorageError::Sqlite(_)
            | StorageError::Json(_)
            | StorageError::Io(_)
            | StorageError::LockPoisoned => Self::internal("内部存储服务暂时不可用"),
        }
    }
}

/// JSON body extractor that converts Axum `JsonRejection` into JSON `{"detail": ...}` responses.
pub struct AppJson<T>(pub T);

impl<S, T> FromRequest<S> for AppJson<T>
where
    S: Send + Sync,
    T: DeserializeOwned,
{
    type Rejection = ApiError;

    async fn from_request(req: Request, state: &S) -> Result<Self, Self::Rejection> {
        match Json::<T>::from_request(req, state).await {
            Ok(Json(value)) => Ok(Self(value)),
            Err(rejection) => {
                let status = match rejection {
                    JsonRejection::MissingJsonContentType(_) => StatusCode::UNSUPPORTED_MEDIA_TYPE,
                    JsonRejection::BytesRejection(ref br)
                        if br.status() == StatusCode::PAYLOAD_TOO_LARGE =>
                    {
                        StatusCode::PAYLOAD_TOO_LARGE
                    }
                    JsonRejection::JsonSyntaxError(_)
                    | JsonRejection::JsonDataError(_)
                    | JsonRejection::BytesRejection(_) => StatusCode::UNPROCESSABLE_ENTITY,
                    _ => StatusCode::BAD_REQUEST,
                };
                Err(ApiError::new(status, Value::String(rejection.body_text())))
            }
        }
    }
}

/// Frozen top-level error envelope for `/api/mobile-sync/*` (`MobileSyncError`: no `"detail"` wrapper).
#[derive(Debug, Clone)]
pub struct MobileSyncApiError {
    pub status: StatusCode,
    pub code: &'static str,
    pub message: String,
    pub retryable: bool,
}

impl MobileSyncApiError {
    #[must_use]
    pub fn auth_required() -> Self {
        Self {
            status: StatusCode::UNAUTHORIZED,
            code: "auth_required",
            message: "未登录，请先登录后再同步".to_owned(),
            retryable: false,
        }
    }

    #[must_use]
    pub fn invalid_request(msg: impl Into<String>) -> Self {
        Self {
            status: StatusCode::BAD_REQUEST,
            code: "invalid_request",
            message: msg.into(),
            retryable: false,
        }
    }

    #[must_use]
    pub fn internal_error() -> Self {
        Self {
            status: StatusCode::INTERNAL_SERVER_ERROR,
            code: "internal_error",
            message: "同步服务暂时不可用，请稍后重试".to_owned(),
            retryable: true,
        }
    }
}

impl IntoResponse for MobileSyncApiError {
    fn into_response(self) -> Response {
        (
            self.status,
            Json(json!({
                "code": self.code,
                "message": self.message,
                "retryable": self.retryable,
            })),
        )
            .into_response()
    }
}
