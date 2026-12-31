//! Unit tests for `inbox_doc`: ISO-8601 timestamp validation, SHA-256 hashing,
//! privacy-preserving `normalize_safe_source_path`, and `validate_document` parity.

use serde_json::json;

use crate::{
    batch_request_hash, document_hash, normalize_safe_source_path, validate_document,
    validate_timestamp, InboxValidationError, SourceKind, MAX_CONTENT,
};

#[test]
fn timestamp_validation_matches_python_inbox() {
    assert!(validate_timestamp("2026-10-20T12:34:56.789+08:00").is_ok());
    assert!(validate_timestamp("2026-10-21T00:00:00Z").is_ok());
    assert!(validate_timestamp("2026-01-01T00:00:00-05:30").is_ok());

    assert_eq!(
        validate_timestamp("2026-10-20").expect_err("date only"),
        InboxValidationError::TimestampFormatInvalid
    );
    assert_eq!(
        validate_timestamp("2026-10-20T12:00:00").expect_err("missing tz"),
        InboxValidationError::TimestampFormatInvalid
    );
    assert_eq!(
        validate_timestamp("2026-10-20T12:00:00+08:99").expect_err("bad tz minute"),
        InboxValidationError::TimestampFormatInvalid
    );
    assert_eq!(
        validate_timestamp("2026-02-30T12:00:00Z").expect_err("feb 30"),
        InboxValidationError::TimestampCalendarInvalid
    );
    assert_eq!(
        validate_timestamp("2026-12-31T23:59:60Z").expect_err("leap second rejected"),
        InboxValidationError::TimestampCalendarInvalid
    );
}

#[test]
fn document_hash_produces_64_hex_sha256() {
    let digest = document_hash("测试资料正文。");
    assert_eq!(digest.len(), 64);
    assert!(digest
        .chars()
        .all(|c| c.is_ascii_hexdigit() && !c.is_ascii_uppercase()));
    assert_eq!(
        document_hash("abc"),
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    );
}

#[test]
fn normalize_safe_source_path_strips_personal_homes_drives_and_schemes() {
    assert_eq!(
        normalize_safe_source_path("/Users/alice/workspace/repo/server/main.py"),
        Some("workspace/repo/server/main.py".to_string())
    );
    assert_eq!(
        normalize_safe_source_path("/home/bob/research/notes.md"),
        Some("research/notes.md".to_string())
    );
    assert_eq!(
        normalize_safe_source_path(r"C:\Users\charlie\Documents\report.pdf"),
        Some("Documents/report.pdf".to_string())
    );
    assert_eq!(
        normalize_safe_source_path(r"C:\repo\src\..\app.ts"),
        Some("repo/app.ts".to_string())
    );
    assert_eq!(
        normalize_safe_source_path("https://arxiv.org/abs/2501.01234?v=1#abstract"),
        Some("arxiv.org/abs/2501.01234".to_string())
    );
    assert_eq!(
        normalize_safe_source_path("file:///Users/alice/Desktop/paper.pdf?dl=1"),
        Some("Desktop/paper.pdf".to_string())
    );
    assert_eq!(normalize_safe_source_path("///../.."), None);
    assert_eq!(normalize_safe_source_path("   \0  "), None);

    // Case-insensitive, fixed-point, file://localhost, //, /./, and /C:/ privacy invariants
    for adversarial in [
        r"C:\users\alice\note.md",
        r"c:\USERS\Alice\note.md",
        "file://localhost/Users/alice/note.md",
        "FILE://LOCALHOST/users/alice/note.md",
        "file://localhost/C:/users/alice/note.md",
        "file:///c:/users/alice/note.md",
        "//Users/alice/note.md",
        "/./Users/alice/note.md",
        "/Users/bob/home/alice/note.md",
        "Users/alice/note.md",
        "HOME/alice/note.md",
    ] {
        assert_eq!(
            normalize_safe_source_path(adversarial),
            Some("note.md".to_string()),
            "must strip username from {adversarial}"
        );
    }
    assert_eq!(
        normalize_safe_source_path("Users/../Users/alice/notes.md"),
        Some("notes.md".to_string())
    );
    assert_eq!(
        normalize_safe_source_path("/home/bob/../alice/secret.md"),
        Some("secret.md".to_string())
    );
    assert_eq!(normalize_safe_source_path("Users/alice/.."), None);
    assert_eq!(normalize_safe_source_path("/home/bob/.."), None);
    assert_eq!(normalize_safe_source_path("/../Users/alice/note.md"), None);
    assert_eq!(normalize_safe_source_path(r"C:\..\Windows\win.ini"), None);
    assert_eq!(normalize_safe_source_path("/Users/alice"), None);
    assert_eq!(normalize_safe_source_path("/Users/alice/"), None);
    assert_eq!(
        normalize_safe_source_path("file://localhost/Users/alice"),
        None
    );

    // Non-converging pathological nested home prefixes (> MAX_NORMALIZE_ROUNDS) must fail-closed to None!
    let non_converging = format!("{}secret.md", "Users/alice/".repeat(20));
    assert_eq!(normalize_safe_source_path(&non_converging), None);

    // 2048-char truncation boundary forging `..` (e.g. `...` cut at 2048 to `..`) must fail-closed to None!
    let trunc_dotdot = format!("{}...", "a/".repeat(1023));
    assert_eq!(normalize_safe_source_path(&trunc_dotdot), None);
    let trunc_dot = format!("{}/.hidden", "x".repeat(2046));
    assert_eq!(normalize_safe_source_path(&trunc_dot), None);
    let trunc_home = format!("Users/alice/{}", "a".repeat(2040));
    assert!(!normalize_safe_source_path(&trunc_home)
        .unwrap_or_default()
        .to_ascii_lowercase()
        .contains("alice"));

    let huge = format!("/Users/alice/{}/leaf.md", "segment/".repeat(400));
    let cleaned = normalize_safe_source_path(&huge).expect("truncated safe path");
    assert!(cleaned.chars().count() <= 2048);
    assert!(!cleaned.starts_with('/'));
    assert!(!cleaned.ends_with('/'));
}

#[test]
fn validate_document_preserves_original_text_and_rejects_invalid_fields() {
    let original_body = " \r\n# 原始标题\r\n正文含 emoji🙂、制表符\t和末尾空格  \r\n";
    let valid = json!({
        "title": " 原标题 ",
        "content": original_body,
        "source_kind": "file",
        "source_path": "资料/测试.md",
        "source_modified_at": "2026-10-20T12:34:56.789+08:00"
    });
    let doc = validate_document(&valid).expect("valid document");
    assert_eq!(doc.title, " 原标题 ");
    assert_eq!(doc.content, original_body);
    assert_eq!(doc.source_kind, SourceKind::File);
    assert_eq!(doc.source_path.as_deref(), Some("资料/测试.md"));
    assert_eq!(
        doc.source_modified_at.as_deref(),
        Some("2026-10-20T12:34:56.789+08:00")
    );

    let paste_doc = validate_document(&json!({
        "title": "粘贴的资料",
        "content": "粘贴的原文",
        "source_kind": "paste",
        "source_path": null,
        "source_modified_at": null
    }))
    .expect("valid paste");
    assert_eq!(paste_doc.source_kind, SourceKind::Paste);
    assert_eq!(paste_doc.source_path, None);

    let invalid_cases = [
        (json!(null), "每份资料必须是对象"),
        (json!([]), "每份资料必须是对象"),
        (
            json!({"title": " ", "content": "ok", "source_kind": "paste"}),
            "标题不能为空，且不得超过 300 个字符或包含 NUL",
        ),
        (
            json!({"title": "a\0b", "content": "ok", "source_kind": "paste"}),
            "标题不能为空，且不得超过 300 个字符或包含 NUL",
        ),
        (
            json!({"title": "ok", "content": " \r\n\t", "source_kind": "paste"}),
            "正文不能为空",
        ),
        (
            json!({"title": "ok", "content": "正文\0后半", "source_kind": "paste"}),
            "正文不能包含 NUL",
        ),
        (
            json!({"title": "ok", "content": "x", "source_kind": "chat"}),
            "来源类型必须是 file 或 paste",
        ),
        (
            json!({"title": "ok", "content": "x", "source_kind": "file", "source_path": null}),
            "文件资料必须包含来源相对路径",
        ),
        (
            json!({"title": "ok", "content": "x", "source_kind": "file", "source_path": "../x.txt"}),
            "来源路径仅支持正斜杠相对路径，不能含绝对路径、盘符、空段或 . / ..",
        ),
        (
            json!({"title": "ok", "content": "x", "source_kind": "file", "source_path": "/tmp/x.txt"}),
            "来源路径仅支持正斜杠相对路径，不能含绝对路径、盘符、空段或 . / ..",
        ),
        (
            json!({"title": "ok", "content": "x", "source_kind": "file", "source_path": "C:x.txt"}),
            "来源路径仅支持正斜杠相对路径，不能含绝对路径、盘符、空段或 . / ..",
        ),
        (
            json!({"title": "ok", "content": "x", "source_kind": "file", "source_path": "目录\\x.txt"}),
            "来源路径仅支持正斜杠相对路径，不能含绝对路径、盘符、空段或 . / ..",
        ),
        (
            json!({"title": "ok", "content": "x", "source_kind": "file", "source_path": "目录//x.txt"}),
            "来源路径仅支持正斜杠相对路径，不能含绝对路径、盘符、空段或 . / ..",
        ),
    ];

    for (payload, expected_msg) in invalid_cases {
        let err = validate_document(&payload).expect_err("must fail");
        assert_eq!(err.to_string(), expected_msg);
    }

    let over_max = json!({
        "title": "ok",
        "content": "汉".repeat(MAX_CONTENT + 1),
        "source_kind": "paste"
    });
    assert_eq!(
        validate_document(&over_max)
            .expect_err("over max")
            .to_string(),
        "单份资料正文不得超过 1,000,000 个字符"
    );

    let batch = vec![valid];
    let batch_digest = batch_request_hash(&batch).expect("batch hash");
    assert_eq!(batch_digest.len(), 64);
}
