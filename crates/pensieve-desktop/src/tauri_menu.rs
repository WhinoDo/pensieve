//! Native macOS/Windows/Linux menu builder and menu event dispatcher for `pensieve-desktop`.

use tauri::menu::{
    AboutMetadata, CheckMenuItemBuilder, Menu, MenuBuilder, MenuItemBuilder, PredefinedMenuItem,
    SubmenuBuilder,
};
use tauri::{AppHandle, Emitter, Manager, Wry};

use crate::subwindows::{open_local_data_dir, open_setup_window, reveal_static_icon_asset};
use crate::tauri_app::{create_or_show_main_window, DesktopAppState};
use crate::tauri_commands::{
    apply_icon_preference_update, is_active_workspace_local, open_model_settings_from_state,
    resolve_workspace_theme_for_subwindow,
};
use crate::tauri_updates::run_desktop_update_check;
use crate::window_state::{IconPreference, IconTone};

pub(crate) fn build_native_menu(
    app: &AppHandle,
    active_icon_pref: IconPreference,
) -> tauri::Result<Menu<Wry>> {
    let nav_write = MenuItemBuilder::with_id("nav_write", "思考图谱")
        .accelerator("CmdOrCtrl+1")
        .build(app)?;
    let nav_inbox = MenuItemBuilder::with_id("nav_inbox", "资料库")
        .accelerator("CmdOrCtrl+2")
        .build(app)?;
    let nav_more = MenuItemBuilder::with_id("nav_more", "数据与备份")
        .accelerator("CmdOrCtrl+3")
        .build(app)?;
    let nav_answer = MenuItemBuilder::with_id("nav_answer", "核对")
        .accelerator("CmdOrCtrl+4")
        .build(app)?;
    let cmd_search = MenuItemBuilder::with_id("cmd_search", "搜索日记…")
        .accelerator("CmdOrCtrl+K")
        .build(app)?;
    let cmd_focus = MenuItemBuilder::with_id("cmd_focus", "切换专注模式")
        .accelerator("CmdOrCtrl+Shift+F")
        .build(app)?;
    let open_model = MenuItemBuilder::with_id("open_model_settings", "模型设置…")
        .accelerator("CmdOrCtrl+,")
        .build(app)?;

    let icon_dark = CheckMenuItemBuilder::with_id("icon_dark", "深色 · 曜石青玉")
        .checked(active_icon_pref == IconPreference::Dark)
        .build(app)?;
    let icon_light = CheckMenuItemBuilder::with_id("icon_light", "浅色 · 暖亚麻墨玉")
        .checked(active_icon_pref == IconPreference::Light)
        .build(app)?;
    let icon_auto = CheckMenuItemBuilder::with_id("icon_auto", "跟随界面主题")
        .checked(active_icon_pref == IconPreference::Auto)
        .build(app)?;
    let reveal_light_label = if cfg!(target_os = "macos") {
        "在访达中显示浅色图标 (.icns)…"
    } else {
        "在文件夹中显示浅色图标 (.ico)…"
    };
    let reveal_dark_label = if cfg!(target_os = "macos") {
        "在访达中显示深色图标 (.icns)…"
    } else {
        "在文件夹中显示深色图标 (.ico)…"
    };
    let reveal_icon_light =
        MenuItemBuilder::with_id("reveal_icon_light", reveal_light_label).build(app)?;
    let reveal_icon_dark =
        MenuItemBuilder::with_id("reveal_icon_dark", reveal_dark_label).build(app)?;
    let icon_submenu = SubmenuBuilder::new(app, "应用图标")
        .item(&icon_dark)
        .item(&icon_light)
        .item(&icon_auto)
        .separator()
        .item(&reveal_icon_light)
        .item(&reveal_icon_dark)
        .build()?;

    let switch_ws = MenuItemBuilder::with_id("switch_workspace", "选择本机或服务器…")
        .accelerator("CmdOrCtrl+U")
        .build(app)?;
    let open_data_dir = MenuItemBuilder::with_id("open_data_dir", "打开本机数据文件夹").build(app)?;
    let check_upd = MenuItemBuilder::with_id("check_updates", "检查更新…").build(app)?;

    let undo_item = PredefinedMenuItem::undo(app, Some("撤销"))?;
    let redo_item = PredefinedMenuItem::redo(app, Some("重做"))?;
    let cut_item = PredefinedMenuItem::cut(app, Some("剪切"))?;
    let copy_item = PredefinedMenuItem::copy(app, Some("拷贝"))?;
    let paste_item = PredefinedMenuItem::paste(app, Some("粘贴"))?;
    let select_all_item = PredefinedMenuItem::select_all(app, Some("全选"))?;

    let edit_submenu = SubmenuBuilder::new(app, "编辑")
        .item(&undo_item)
        .item(&redo_item)
        .separator()
        .item(&cut_item)
        .item(&copy_item)
        .item(&paste_item)
        .item(&select_all_item)
        .build()?;

    let fullscreen_item = PredefinedMenuItem::fullscreen(app, Some("切换全屏"))?;
    let view_submenu = SubmenuBuilder::new(app, "视图")
        .item(&cmd_focus)
        .separator()
        .item(&fullscreen_item)
        .build()?;

    let min_item = PredefinedMenuItem::minimize(app, Some("最小化"))?;
    let max_item = PredefinedMenuItem::maximize(app, Some("缩放"))?;
    let close_item = PredefinedMenuItem::close_window(app, Some("关闭窗口"))?;
    let window_submenu = SubmenuBuilder::new(app, "窗口")
        .item(&min_item)
        .item(&max_item)
        .separator()
        .item(&close_item)
        .build()?;

    #[cfg(target_os = "macos")]
    {
        let about_item = PredefinedMenuItem::about(
            app,
            Some("关于 Pensieve"),
            Some(AboutMetadata {
                name: Some("Pensieve".to_owned()),
                version: Some(env!("CARGO_PKG_VERSION").to_owned()),
                ..Default::default()
            }),
        )?;
        let hide_item = PredefinedMenuItem::hide(app, Some("隐藏 Pensieve"))?;
        let hide_others_item = PredefinedMenuItem::hide_others(app, Some("隐藏其他"))?;
        let show_all_item = PredefinedMenuItem::show_all(app, Some("全部显示"))?;
        let quit_item = PredefinedMenuItem::quit(app, Some("退出 Pensieve"))?;

        let app_submenu = SubmenuBuilder::new(app, "Pensieve")
            .item(&about_item)
            .separator()
            .item(&open_model)
            .item(&icon_submenu)
            .item(&check_upd)
            .separator()
            .item(&hide_item)
            .item(&hide_others_item)
            .item(&show_all_item)
            .separator()
            .item(&quit_item)
            .build()?;

        let file_submenu = SubmenuBuilder::new(app, "文件")
            .item(&nav_write)
            .item(&nav_inbox)
            .item(&nav_more)
            .item(&nav_answer)
            .separator()
            .item(&cmd_search)
            .separator()
            .item(&switch_ws)
            .item(&open_data_dir)
            .build()?;

        MenuBuilder::new(app)
            .item(&app_submenu)
            .item(&file_submenu)
            .item(&edit_submenu)
            .item(&view_submenu)
            .item(&window_submenu)
            .build()
    }

    #[cfg(not(target_os = "macos"))]
    {
        let _ = AboutMetadata::default();
        let quit_item = PredefinedMenuItem::quit(app, Some("退出 Pensieve"))?;
        let file_submenu = SubmenuBuilder::new(app, "文件")
            .item(&nav_write)
            .item(&nav_inbox)
            .item(&nav_more)
            .item(&nav_answer)
            .separator()
            .item(&cmd_search)
            .separator()
            .item(&open_model)
            .item(&icon_submenu)
            .item(&switch_ws)
            .item(&open_data_dir)
            .item(&check_upd)
            .separator()
            .item(&quit_item)
            .build()?;

        MenuBuilder::new(app)
            .item(&file_submenu)
            .item(&edit_submenu)
            .item(&view_submenu)
            .item(&window_submenu)
            .build()
    }
}

fn is_main_window_focused_or_only_window(app: &AppHandle) -> bool {
    let Some(main_win) = app.get_webview_window("main") else {
        return false;
    };
    if !main_win.is_visible().unwrap_or(false) {
        return false;
    }
    if main_win.is_focused().unwrap_or(false) {
        return true;
    }
    // Allow menu-bar click delivery when no subwindow currently holds focus.
    app.webview_windows()
        .iter()
        .all(|(label, win)| label == "main" || !win.is_focused().unwrap_or(false))
}

pub(crate) fn handle_native_menu_event(app_handle: &AppHandle, menu_id: &str) {
    let state = app_handle.state::<DesktopAppState>();
    match menu_id {
        "nav_write" | "nav_answer" | "nav_more" | "nav_inbox" => {
            let _ = create_or_show_main_window(app_handle, false);
            let route = menu_id.strip_prefix("nav_").unwrap_or("write");
            if is_active_workspace_local(&state) {
                let _ = app_handle.emit_to("main", "pensieve:command", format!("navigate:{route}"));
            } else if let Some(win) = app_handle.get_webview_window("main") {
                let active_base = state
                    .active_workspace_url
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .clone();
                if let Ok(parsed) = format!("{}/{route}", active_base.trim_end_matches('/')).parse()
                {
                    let _ = win.navigate(parsed);
                }
            }
        }
        "cmd_search"
            if is_active_workspace_local(&state)
                && is_main_window_focused_or_only_window(app_handle) =>
        {
            let _ = app_handle.emit_to("main", "pensieve:command", "search");
        }
        "cmd_focus"
            if is_active_workspace_local(&state)
                && is_main_window_focused_or_only_window(app_handle) =>
        {
            let _ = app_handle.emit_to("main", "pensieve:command", "focus");
        }
        "open_model_settings" => {
            let handle = app_handle.clone();
            tauri::async_runtime::spawn(async move {
                let st = handle.state::<DesktopAppState>();
                let _ = open_model_settings_from_state(&handle, &st);
            });
        }
        "switch_workspace" => {
            let handle = app_handle.clone();
            tauri::async_runtime::spawn(async move {
                let st = handle.state::<DesktopAppState>();
                let (dark, theme_mode, icon_tone) =
                    resolve_workspace_theme_for_subwindow(&handle, &st);
                let _ = open_setup_window(&handle, None, dark, theme_mode.as_deref(), icon_tone);
            });
        }
        "open_data_dir" => {
            let _ = open_local_data_dir(&state.user_data_dir);
        }
        "icon_dark" => {
            let _ = apply_icon_preference_update(app_handle, &state, IconPreference::Dark, true);
        }
        "icon_light" => {
            let _ = apply_icon_preference_update(app_handle, &state, IconPreference::Light, true);
        }
        "icon_auto" => {
            let _ = apply_icon_preference_update(app_handle, &state, IconPreference::Auto, true);
        }
        "reveal_icon_light" => {
            let _ = reveal_static_icon_asset(app_handle, IconTone::Light);
        }
        "reveal_icon_dark" => {
            let _ = reveal_static_icon_asset(app_handle, IconTone::Dark);
        }
        "check_updates" => {
            let handle = app_handle.clone();
            tauri::async_runtime::spawn(async move {
                let st = handle.state::<DesktopAppState>();
                let _ = run_desktop_update_check(&handle, &st).await;
            });
        }
        _ => {}
    }
}
