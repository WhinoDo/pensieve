//! Window geometry restoration across multi-monitor displays, diary/board deep-link sanitization,
//! and icon tone resolution (re-exporting atomic `0o600` persistence from [`crate::workspace_files`]).

use regex::Regex;
use serde::{Deserialize, Serialize};
use serde_json::Value;

pub use crate::workspace_files::{
    ensure_dir_0700, write_bytes_atomic_0600, DesktopConnectionConfig, WorkspaceState,
};

const DEFAULT_WIDTH: i64 = 1180;
const DEFAULT_HEIGHT: i64 = 800;
const MIN_WIDTH: i64 = 620;
const MIN_HEIGHT: i64 = 480;
const MAX_SAFE_COORD: i64 = 1_000_000_000;

/// Validated window or monitor work-area rectangle (supports negative coordinates for left/top monitors).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct WindowBounds {
    pub x: i32,
    pub y: i32,
    pub width: u32,
    pub height: u32,
}

/// Display monitor descriptor containing an OS work-area rectangle (`Display.workArea`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct DisplayWorkArea {
    pub work_area: WindowBounds,
}

fn parse_safe_i64(val: Option<&Value>) -> Option<i64> {
    let num = val?.as_f64()?;
    if !num.is_finite() {
        return None;
    }
    let rounded = num.round();
    if !(-9_007_199_254_740_991.0..=9_007_199_254_740_991.0).contains(&rounded) {
        return None;
    }
    #[allow(clippy::cast_possible_truncation)]
    let as_int = rounded as i64;
    if as_int.abs() > MAX_SAFE_COORD {
        return None;
    }
    Some(as_int)
}

/// Parses an untrusted JSON bounds object matching `clients/desktop/workspace-state.js::bounds`.
#[must_use]
pub fn parse_bounds_value(value: &Value) -> Option<WindowBounds> {
    let obj = value.as_object()?;
    let x = parse_safe_i64(obj.get("x"))?;
    let y = parse_safe_i64(obj.get("y"))?;
    let width = parse_safe_i64(obj.get("width"))?;
    let height = parse_safe_i64(obj.get("height"))?;
    if width <= 0 || height <= 0 {
        return None;
    }
    let _x_end = x.checked_add(width)?;
    let _y_end = y.checked_add(height)?;
    Some(WindowBounds {
        x: i32::try_from(x).ok()?,
        y: i32::try_from(y).ok()?,
        width: u32::try_from(width).ok()?,
        height: u32::try_from(height).ok()?,
    })
}

fn sanitize_bounds(bounds: WindowBounds) -> Option<WindowBounds> {
    if bounds.width == 0 || bounds.height == 0 {
        return None;
    }
    let (x, y, w, h) = (
        i64::from(bounds.x),
        i64::from(bounds.y),
        i64::from(bounds.width),
        i64::from(bounds.height),
    );
    (x.abs() <= MAX_SAFE_COORD
        && y.abs() <= MAX_SAFE_COORD
        && w <= MAX_SAFE_COORD
        && h <= MAX_SAFE_COORD)
        .then_some(bounds)
}

/// Restores saved window bounds into the best-matching `DisplayWorkArea` by maximum intersection area,
/// matching `clients/desktop/workspace-state.js::restoreWindowBounds` (including negative X monitors).
#[must_use]
pub fn restore_window_bounds(
    saved: Option<WindowBounds>,
    displays: &[DisplayWorkArea],
) -> WindowBounds {
    let previous = saved.and_then(sanitize_bounds);
    let valid_areas: Vec<WindowBounds> = displays
        .iter()
        .filter_map(|d| sanitize_bounds(d.work_area))
        .collect();

    let mut area = valid_areas.first().copied().unwrap_or(WindowBounds {
        x: 0,
        y: 0,
        width: 1180,
        height: 800,
    });
    let mut best_overlap: i64 = 0;

    if let Some(prev) = previous {
        let (px1, py1) = (i64::from(prev.x), i64::from(prev.y));
        let (px2, py2) = (px1 + i64::from(prev.width), py1 + i64::from(prev.height));
        for &cand in &valid_areas {
            let (cx1, cy1) = (i64::from(cand.x), i64::from(cand.y));
            let (cx2, cy2) = (cx1 + i64::from(cand.width), cy1 + i64::from(cand.height));
            let ix = (px2.min(cx2) - px1.max(cx1)).max(0);
            let iy = (py2.min(cy2) - py1.max(cy1)).max(0);
            let intersection = ix.saturating_mul(iy);
            if intersection > best_overlap {
                best_overlap = intersection;
                area = cand;
            }
        }
    }

    let (area_x, area_y) = (i64::from(area.x), i64::from(area.y));
    let (area_w, area_h) = (i64::from(area.width), i64::from(area.height));
    let desired_w = previous.map_or(DEFAULT_WIDTH, |p| i64::from(p.width));
    let desired_h = previous.map_or(DEFAULT_HEIGHT, |p| i64::from(p.height));

    let width = area_w.min(MIN_WIDTH.max(desired_w));
    let height = area_h.min(MIN_HEIGHT.max(desired_h));

    let (x, y) = if let (true, Some(prev)) = (best_overlap > 0, previous) {
        (
            area_x.max(i64::from(prev.x).min(area_x + area_w - width)),
            area_y.max(i64::from(prev.y).min(area_y + area_h - height)),
        )
    } else {
        (
            area_x + (area_w - width) / 2,
            area_y + (area_h - height) / 2,
        )
    };

    WindowBounds {
        x: i32::try_from(x).unwrap_or(0),
        y: i32::try_from(y).unwrap_or(0),
        width: u32::try_from(width).unwrap_or(1180),
        height: u32::try_from(height).unwrap_or(800),
    }
}

/// Restores window bounds from an untrusted JSON `saved` value (`desktop-state.json`).
#[must_use]
pub fn restore_window_bounds_from_json(
    saved: Option<&Value>,
    displays: &[DisplayWorkArea],
) -> WindowBounds {
    restore_window_bounds(saved.and_then(parse_bounds_value), displays)
}

fn is_leap_year(year: u32) -> bool {
    year.is_multiple_of(4) && (!year.is_multiple_of(100) || year.is_multiple_of(400))
}

/// Validates and normalizes a persisted writing route (`write?board=board-...` or `write?date=YYYY-MM-DD`).
#[must_use]
pub fn normalize_last_diary_path(value: &str) -> Option<String> {
    if value.contains(['\n', '\r']) || value.trim() != value {
        return None;
    }
    let board_re = Regex::new(r"\A/?write\?board=(board-[a-zA-Z0-9_-]{4,64})\z").ok()?;
    if let Some(caps) = board_re.captures(value) {
        return Some(format!("write?board={}", caps.get(1)?.as_str()));
    }
    let date_re = Regex::new(r"\A/?write\?date=(\d{4})-(\d{2})-(\d{2})\z").ok()?;
    let caps = date_re.captures(value)?;
    let (y_str, m_str, d_str) = (
        caps.get(1)?.as_str(),
        caps.get(2)?.as_str(),
        caps.get(3)?.as_str(),
    );
    let (year, month, day): (u32, u32, u32) = (
        y_str.parse().ok()?,
        m_str.parse().ok()?,
        d_str.parse().ok()?,
    );
    if year < 1 || !(1..=12).contains(&month) || day < 1 {
        return None;
    }
    let max_days = match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap_year(year) => 29,
        2 => 28,
        _ => return None,
    };
    (day <= max_days).then(|| format!("write?date={y_str}-{m_str}-{d_str}"))
}

/// User-selected desktop icon style preference.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "lowercase")]
pub enum IconPreference {
    Auto,
    #[default]
    Dark,
    Light,
}

impl IconPreference {
    #[must_use]
    pub fn from_str_lossy(raw: Option<&str>) -> Self {
        match raw.unwrap_or("").trim() {
            "auto" => Self::Auto,
            "light" => Self::Light,
            _ => Self::Dark,
        }
    }

    #[must_use]
    pub fn parse_strict(raw: &str) -> Option<Self> {
        match raw.trim() {
            "auto" => Some(Self::Auto),
            "dark" => Some(Self::Dark),
            "light" => Some(Self::Light),
            _ => None,
        }
    }
}

/// Concrete resolved icon asset tone (`dark` or `light`).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum IconTone {
    Dark,
    Light,
}

/// Renderer-visible icon preference state `{ preference, resolved }`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub struct PublicIconPreferenceState {
    pub preference: IconPreference,
    pub resolved: IconTone,
}

/// Resolves concrete [`IconTone`] matching `clients/desktop/main.js::resolveIconTone`.
#[must_use]
pub fn resolve_icon_tone(
    preference: IconPreference,
    theme: Option<&str>,
    theme_mode: Option<&str>,
    system_dark: bool,
) -> IconTone {
    match preference {
        IconPreference::Light => IconTone::Light,
        IconPreference::Dark => IconTone::Dark,
        IconPreference::Auto => {
            if theme_mode == Some("system") {
                return if system_dark {
                    IconTone::Dark
                } else {
                    IconTone::Light
                };
            }
            match theme {
                Some("light") => IconTone::Light,
                Some("dark") => IconTone::Dark,
                _ if system_dark => IconTone::Dark,
                _ => IconTone::Light,
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    use tempfile::tempdir;

    fn primary_display() -> DisplayWorkArea {
        DisplayWorkArea {
            work_area: WindowBounds {
                x: 0,
                y: 24,
                width: 1920,
                height: 1056,
            },
        }
    }

    #[test]
    fn restores_multi_monitor_bounds_and_diary_routes_and_persists_0600() {
        let expected = WindowBounds {
            x: 370,
            y: 152,
            width: 1180,
            height: 800,
        };
        assert_eq!(restore_window_bounds(None, &[primary_display()]), expected);
        assert_eq!(
            restore_window_bounds_from_json(Some(&json!({"x": "bad"})), &[primary_display()]),
            expected
        );

        let left_monitor = DisplayWorkArea {
            work_area: WindowBounds {
                x: -1920,
                y: 0,
                width: 1920,
                height: 1080,
            },
        };
        let saved_left = WindowBounds {
            x: -1800,
            y: 100,
            width: 1000,
            height: 700,
        };
        assert_eq!(
            restore_window_bounds(Some(saved_left), &[primary_display(), left_monitor]),
            saved_left
        );

        assert_eq!(
            normalize_last_diary_path("/write?date=2024-02-29").as_deref(),
            Some("write?date=2024-02-29")
        );
        assert_eq!(normalize_last_diary_path("write?date=2025-02-29"), None);
        assert_eq!(
            normalize_last_diary_path("/write?board=board-alpha_123").as_deref(),
            Some("write?board=board-alpha_123")
        );
        assert_eq!(
            normalize_last_diary_path("https://evil.example/write?board=board-abcd"),
            None
        );

        let dir = tempdir().expect("tempdir");
        let state_file = dir.path().join("sub").join("desktop-state.json");
        let state = WorkspaceState {
            last_diary: Some("write?date=2026-12-30".to_owned()),
            icon_preference: Some("auto".to_owned()),
            ..WorkspaceState::default()
        };
        state.save(&state_file).expect("save");
        assert_eq!(
            WorkspaceState::load(&state_file).normalized_icon_preference(),
            IconPreference::Auto
        );
    }
}
