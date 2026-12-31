//! Native macOS/Windows/Linux menu builder and menu event dispatcher for `pensieve-desktop`.

use tauri::menu::{
    CheckMenuItemBuilder, Menu, MenuBuilder, MenuItemBuilder, PredefinedMenuItem, SubmenuBuilder,
};
use tauri::{AppHandle, Emitter, Manager, Wry};

use crate::subwindows::{open_setup_window, reveal_static_icon_asset};
use crate::tauri_app::DesktopAppState;
use crate::tauri_commands::{
    apply_icon_preference_update, is_active_workspace_local, main_window_system_dark,
    open_model_settings_from_state,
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
    let nav_answer = MenuItemBuilder::with_id("nav_answer", "核对")
        .accelerator("CmdOrCtrl+2")
        .build(app)?;
    let nav_more = MenuItemBuilder::with_id("nav_more", "备份与数据管理")
        .accelerator("CmdOrCtrl+3")
        .build(app)?;
    let nav_inbox = MenuItemBuilder::with_id("nav_inbox", "资料收件箱与导入")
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
    let check_upd = MenuItemBuilder::with_id("check_updates", "检查更新…").build(app)?;
    let sep1 = PredefinedMenuItem::separator(app)?;
    let sep2 = PredefinedMenuItem::separator(app)?;
    let quit_item = PredefinedMenuItem::quit(app, Some("退出 Pensieve"))?;

    let file_submenu = SubmenuBuilder::new(app, "文件")
        .item(&nav_write)
        .item(&nav_answer)
        .item(&nav_more)
        .item(&nav_inbox)
        .item(&cmd_search)
        .item(&cmd_focus)
        .item(&sep1)
        .item(&open_model)
        .item(&icon_submenu)
        .item(&switch_ws)
        .item(&check_upd)
        .item(&sep2)
        .item(&quit_item)
        .build()?;

    let edit_submenu = SubmenuBuilder::new(app, "编辑")
        .undo()
        .redo()
        .separator()
        .cut()
        .copy()
        .paste()
        .select_all()
        .build()?;

    let window_submenu = SubmenuBuilder::new(app, "窗口")
        .minimize()
        .maximize()
        .close_window()
        .build()?;

    MenuBuilder::new(app)
        .item(&file_submenu)
        .item(&edit_submenu)
        .item(&window_submenu)
        .build()
}

pub(crate) fn handle_native_menu_event(app_handle: &AppHandle, menu_id: &str) {
    let state = app_handle.state::<DesktopAppState>();
    match menu_id {
        "nav_write" | "nav_answer" | "nav_more" | "nav_inbox" => {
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
        "cmd_search" if is_active_workspace_local(&state) => {
            let _ = app_handle.emit_to("main", "pensieve:command", "search");
        }
        "cmd_focus" if is_active_workspace_local(&state) => {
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
                let system_dark = main_window_system_dark(&handle);
                let icon_tone = st
                    .workspace_state
                    .lock()
                    .unwrap_or_else(|e| e.into_inner())
                    .public_icon_state(system_dark)
                    .resolved;
                let _ = open_setup_window(&handle, None, icon_tone);
            });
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
