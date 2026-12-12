fn ensure_or_create_main_window<R: Runtime>(app: &AppHandle<R>) -> Option<WebviewWindow<R>> {
    static CREATE_LOCK: Mutex<()> = Mutex::new(());
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        return Some(window);
    }
    let _guard = lock_unpoisoned(&CREATE_LOCK);
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        return Some(window);
    }
    match WebviewWindowBuilder::new(app, MAIN_WINDOW_LABEL, WebviewUrl::App("index.html".into()))
        .title("Scriber")
        .inner_size(1280.0, 860.0)
        .min_inner_size(960.0, 640.0)
        .resizable(true)
        .visible(false)
        .background_color(Color(0x07, 0x11, 0x1D, 0xFF))
        .decorations(false)
        .shadow(false)
        .disable_drag_drop_handler()
        .additional_browser_args(MAIN_WINDOW_BROWSER_ARGS)
        .build()
    {
        Ok(window) => {
            write_shell_log("main window recreated lazily from tray");
            Some(window)
        }
        Err(err) => {
            write_shell_log(&format!("main window lazy recreate failed: {err}"));
            None
        }
    }
}

fn show_main_window<R: Runtime>(app: &AppHandle<R>) {
    let Some(window) = ensure_or_create_main_window(app) else {
        write_shell_log("main window focus requested, but the main window could not be created");
        return;
    };

    apply_desktop_window_icon_to_window(&window, "main window restore");
    if let Err(err) = ensure_main_window_visible(&window) {
        write_shell_log(&format!("main window visibility check failed: {err}"));
    }
    if let Err(err) = window.show() {
        write_shell_log(&format!("main window show failed: {err}"));
    }
    if let Err(err) = window.unminimize() {
        write_shell_log(&format!("main window unminimize failed: {err}"));
    }
    if let Err(err) = window.set_focus() {
        write_shell_log(&format!("main window focus failed: {err}"));
    }
}

fn ensure_main_window_visible<R: Runtime>(window: &WebviewWindow<R>) -> Result<(), String> {
    let monitors = window
        .available_monitors()
        .map_err(|err| format!("available monitor lookup failed: {err}"))?;
    if monitors.is_empty() {
        return Ok(());
    }

    let position = window
        .outer_position()
        .map_err(|err| format!("main window position lookup failed: {err}"))?;
    let size = window
        .outer_size()
        .map_err(|err| format!("main window size lookup failed: {err}"))?;

    let is_visible = monitors.iter().any(|monitor| {
        let work_area = monitor.work_area();
        physical_rect_has_min_visible_area(
            position.x,
            position.y,
            size.width,
            size.height,
            work_area.position.x,
            work_area.position.y,
            work_area.size.width,
            work_area.size.height,
            MIN_MAIN_WINDOW_VISIBLE_PX,
        )
    });
    if is_visible {
        return Ok(());
    }

    let target_monitor = window
        .current_monitor()
        .map_err(|err| format!("current monitor lookup failed: {err}"))?
        .or(window
            .primary_monitor()
            .map_err(|err| format!("primary monitor lookup failed: {err}"))?)
        .or_else(|| monitors.into_iter().next());

    let Some(monitor) = target_monitor else {
        return Ok(());
    };
    let work_area = monitor.work_area();
    let scale = monitor.scale_factor().max(0.25);
    let work_x = work_area.position.x as f64 / scale;
    let work_y = work_area.position.y as f64 / scale;
    let work_width = work_area.size.width as f64 / scale;
    let work_height = work_area.size.height as f64 / scale;
    let window_width = (size.width as f64 / scale).min(work_width);
    let window_height = (size.height as f64 / scale).min(work_height);
    let x = work_x + ((work_width - window_width) / 2.0).max(0.0);
    let y = work_y + ((work_height - window_height) / 2.0).max(0.0);

    window
        .set_position(LogicalPosition::new(x.round(), y.round()))
        .map_err(|err| format!("main window reposition failed: {err}"))?;
    write_shell_log("main window was off-screen and has been moved to a visible monitor");
    Ok(())
}

// Raw physical rectangles are intentionally passed without allocating wrapper
// structs because this helper also backs compact monitor-layout tests.
#[allow(clippy::too_many_arguments)]
fn physical_rect_has_min_visible_area(
    window_x: i32,
    window_y: i32,
    window_width: u32,
    window_height: u32,
    work_x: i32,
    work_y: i32,
    work_width: u32,
    work_height: u32,
    min_visible_px: i32,
) -> bool {
    if window_width == 0 || window_height == 0 || work_width == 0 || work_height == 0 {
        return false;
    }
    let minimum = i64::from(min_visible_px.max(1));
    let window_left = i64::from(window_x);
    let window_top = i64::from(window_y);
    let window_right = window_left + i64::from(window_width);
    let window_bottom = window_top + i64::from(window_height);
    let work_left = i64::from(work_x);
    let work_top = i64::from(work_y);
    let work_right = work_left + i64::from(work_width);
    let work_bottom = work_top + i64::from(work_height);
    let visible_width = (window_right.min(work_right) - window_left.max(work_left)).max(0);
    let visible_height = (window_bottom.min(work_bottom) - window_top.max(work_top)).max(0);
    visible_width >= minimum && visible_height >= minimum
}

fn parse_shell_menu_smoke_actions(raw: &str) -> Vec<ShellMenuSmokeAction> {
    raw.split([',', ';', ' ', '\n', '\r', '\t'])
        .filter_map(|part| match part.trim().to_ascii_lowercase().as_str() {
            "show" | "open" | "open-window" | "show-window" => {
                Some(ShellMenuSmokeAction::ShowWindow)
            }
            "copy-recent" | "copy-recent-transcript" | "recent-copy" => {
                Some(ShellMenuSmokeAction::CopyRecent)
            }
            "hotkey-press" | "push-to-talk-press" | "ptt-press" => {
                Some(ShellMenuSmokeAction::HotkeyPress)
            }
            "hotkey-release" | "push-to-talk-release" | "ptt-release" => {
                Some(ShellMenuSmokeAction::HotkeyRelease)
            }
            "overlay-initializing" | "overlay-preparing" => {
                Some(ShellMenuSmokeAction::OverlayInitializing)
            }
            "overlay-recording" => Some(ShellMenuSmokeAction::OverlayRecording),
            "overlay-transcribing" | "overlay-finalizing" => {
                Some(ShellMenuSmokeAction::OverlayTranscribing)
            }
            "overlay-hide" | "hide-overlay" => Some(ShellMenuSmokeAction::OverlayHide),
            "quit" | "exit" => Some(ShellMenuSmokeAction::Quit),
            _ => None,
        })
        .collect()
}

fn wait_for_shell_menu_smoke_trigger(path: &Path, timeout: Duration) -> bool {
    let deadline = Instant::now() + timeout;
    while Instant::now() < deadline {
        if path.exists() {
            return true;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    path.exists()
}

fn run_shell_menu_smoke_show_window<R: Runtime>(app: &AppHandle<R>) {
    let started = Instant::now();
    let mut hide_succeeded = false;
    if let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) {
        match window.hide() {
            Ok(()) => {
                hide_succeeded = true;
                std::thread::sleep(Duration::from_millis(100));
            }
            Err(err) => write_shell_log(&format!("shell menu smoke setup hide failed: {err}")),
        }
    } else {
        write_shell_log("shell menu smoke setup hide skipped: main window not found");
    }

    show_main_window(app);
    std::thread::sleep(Duration::from_millis(100));
    let visible = app
        .get_webview_window(MAIN_WINDOW_LABEL)
        .and_then(|window| window.is_visible().ok())
        .unwrap_or(false);
    write_shell_log(&format!(
        "shell menu smoke action show-window completed elapsedMs={} visible={} hideSucceeded={}",
        started.elapsed().as_millis(),
        visible,
        hide_succeeded
    ));
}

fn run_shell_menu_smoke_copy_recent<R: Runtime>(app: &AppHandle<R>) {
    let started = Instant::now();
    let manager = app.state::<BackendManager>();
    let status = manager.ensure_started();
    if !status.ready {
        write_shell_log(&format!(
            "shell menu smoke action copy-recent skipped ready=false message={}",
            status.message
        ));
        return;
    }
    match fetch_recent_transcript_ids(&manager.access()) {
        Ok(ids) => {
            let Some(transcript_id) = ids.first() else {
                write_shell_log(&format!(
                    "shell menu smoke action copy-recent completed elapsedMs={} copied=false reason=empty",
                    started.elapsed().as_millis()
                ));
                return;
            };
            let copied = copy_recent_transcript_from_shell(app, transcript_id);
            write_shell_log(&format!(
                "shell menu smoke action copy-recent completed elapsedMs={} copied={} transcriptId={}",
                started.elapsed().as_millis(),
                copied,
                transcript_id
            ));
        }
        Err(err) => write_shell_log(&format!(
            "shell menu smoke action copy-recent failed elapsedMs={} error={err}",
            started.elapsed().as_millis()
        )),
    }
}

fn run_shell_menu_smoke_hotkey_event<R: Runtime>(
    app: &AppHandle<R>,
    event_state: ShortcutState,
    label: &str,
) {
    let started = Instant::now();
    let status = match refresh_global_hotkey_for_app(app) {
        Ok(status) => status,
        Err(err) => {
            write_shell_log(&format!(
                "shell menu smoke action {label} completed elapsedMs={} mode=unknown path=none dispatched=false posted=false error=refresh_failed:{}",
                started.elapsed().as_millis(),
                sanitize_shell_log_token(&err)
            ));
            return;
        }
    };
    let action = app.try_state::<DesktopHotkeyState>().and_then(|state| {
        shortcut_id_for_hotkey(&status.hotkey).and_then(|shortcut_id| {
            state.action_for_event(shortcut_id, event_state, Instant::now())
        })
    });
    let Some(action) = action else {
        write_shell_log(&format!(
            "shell menu smoke action {label} completed elapsedMs={} mode={} path=none dispatched=false posted=false",
            started.elapsed().as_millis(),
            status.mode
        ));
        return;
    };

    let path = action.path;
    let manager = app.state::<BackendManager>();
    let backend_status = manager.ensure_started();
    let (posted, error) = if backend_status.ready {
        match post_backend_path_with_body(
            &manager.access(),
            path,
            action.request_body(None).as_ref(),
        ) {
            Ok(_) => (true, String::new()),
            Err(err) => (false, sanitize_shell_log_token(&err)),
        }
    } else {
        (
            false,
            sanitize_shell_log_token(&format!("backend_not_ready:{}", backend_status.message)),
        )
    };
    write_shell_log(&format!(
        "shell menu smoke action {label} completed elapsedMs={} mode={} path={} dispatched=true posted={} error={}",
        started.elapsed().as_millis(),
        status.mode,
        path,
        posted,
        error
    ));
}

fn run_shell_menu_smoke_overlay_show(mode: &str) {
    let started = Instant::now();
    match native_overlay::handle_shell_command_on_ui_thread("overlayShow", &json!({ "mode": mode }))
    {
        Ok(status) => {
            let visible = status
                .get("visible")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            let reported_mode = status
                .get("mode")
                .and_then(Value::as_str)
                .unwrap_or("unknown");
            let available = status
                .get("available")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            write_shell_log(&format!(
                "shell menu smoke action overlay-{mode} completed elapsedMs={} mode={} visible={} available={}",
                started.elapsed().as_millis(),
                sanitize_shell_log_token(reported_mode),
                visible,
                available
            ));
        }
        Err(err) => write_shell_log(&format!(
            "shell menu smoke action overlay-{mode} failed elapsedMs={} error={}",
            started.elapsed().as_millis(),
            sanitize_shell_log_token(&err)
        )),
    }
}

fn run_shell_menu_smoke_overlay_hide() {
    let started = Instant::now();
    match native_overlay::handle_shell_command_on_ui_thread("overlayHide", &json!({})) {
        Ok(status) => {
            let visible = status
                .get("visible")
                .and_then(Value::as_bool)
                .unwrap_or(true);
            let mode = status
                .get("mode")
                .and_then(Value::as_str)
                .unwrap_or("unknown");
            let available = status
                .get("available")
                .and_then(Value::as_bool)
                .unwrap_or(false);
            write_shell_log(&format!(
                "shell menu smoke action overlay-hide completed elapsedMs={} mode={} visible={} available={}",
                started.elapsed().as_millis(),
                sanitize_shell_log_token(mode),
                visible,
                available
            ));
        }
        Err(err) => write_shell_log(&format!(
            "shell menu smoke action overlay-hide failed elapsedMs={} error={}",
            started.elapsed().as_millis(),
            sanitize_shell_log_token(&err)
        )),
    }
}

fn run_shell_menu_smoke_quit<R: Runtime>(app: &AppHandle<R>) {
    let started = Instant::now();
    EXPLICIT_SHELL_EXIT_REQUESTED.store(true, Ordering::SeqCst);
    let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("shellMenuSmokeQuit");
    write_shell_log(&format!(
        "shell menu smoke action quit completed elapsedMs={} stoppedSidecars={} exitRequested=true",
        started.elapsed().as_millis(),
        stopped
    ));
    app.exit(0);
}

fn restart_backend_from_shell<R: Runtime>(app: &AppHandle<R>) {
    let stopped = audio_sidecar_client::shutdown_all_audio_sidecars("backendRestartMenu");
    if stopped > 0 {
        write_shell_log(&format!(
            "stopped {stopped} audio sidecar(s) before backend restart menu action"
        ));
    }
    let manager = app.state::<BackendManager>();
    match manager.restart() {
        Ok(status) => {
            let pid_hash = status
                .pid
                .map(diagnostic_process_id_hash)
                .unwrap_or_else(|| "none".to_string());
            write_shell_log(&format!(
                "backend restart requested from shell menu; pid_hash={} ready={} launch_kind={}",
                pid_hash, status.ready, status.launch_kind
            ));
        }
        Err(err) => write_shell_log(&format!("backend restart from shell menu failed: {err}")),
    }
    refresh_tray_menu_for_app(app, "backend restart");
}

fn is_shell_menu_item(item_id: &str) -> bool {
    matches!(
        item_id,
        MENU_ITEM_SHOW_WINDOW
            | MENU_ITEM_START_LIVE
            | MENU_ITEM_STOP_LIVE
            | MENU_ITEM_YOUTUBE
            | MENU_ITEM_FILE
            | MENU_ITEM_SETTINGS
            | MENU_ITEM_INSTALL_UPDATE
            | MENU_ITEM_RESTART_BACKEND
            | MENU_ITEM_REFRESH_RECENT
            | MENU_ITEM_QUIT
    ) || item_id.starts_with(MENU_ITEM_COPY_TRANSCRIPT_PREFIX)
}

#[cfg_attr(all(not(test), windows), allow(dead_code))]
fn build_native_tray_menu<R: Runtime>(
    app: &AppHandle<R>,
    recent: &[win32_tray_panel_render::TrayPanelRecentItem],
) -> tauri::Result<Menu<R>> {
    let locale = ui_locale_for_app(app);
    let status = tray_status_for_app(app);
    let is_de = locale == UiLocale::De;

    let open_label = if is_de {
        "Scriber öffnen"
    } else {
        "Open Scriber"
    };
    let live_label = if status.recording_active {
        if is_de {
            "Diktat stoppen"
        } else {
            "Stop dictation"
        }
    } else if is_de {
        "Diktat starten"
    } else {
        "Start dictation"
    };
    let recent_label = if is_de {
        "Letzte Transkripte kopieren"
    } else {
        "Copy recent transcripts"
    };
    let refresh_label = if is_de { "Aktualisieren" } else { "Refresh" };
    let empty_recent_label = if is_de {
        "Keine aktuellen Transkripte"
    } else {
        "No recent transcripts"
    };
    let file_label = if is_de {
        "Datei transkribieren"
    } else {
        "Transcribe file"
    };
    let settings_label = if is_de { "Einstellungen" } else { "Settings" };
    let update_label = if is_de {
        "Update anzeigen"
    } else {
        "View update"
    };
    let restart_label = if is_de {
        "Backend neu starten"
    } else {
        "Restart backend"
    };
    let quit_label = if is_de { "Beenden" } else { "Quit" };

    let menu = Menu::new(app)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_SHOW_WINDOW,
        open_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&MenuItem::with_id(
        app,
        if status.recording_active {
            MENU_ITEM_STOP_LIVE
        } else {
            MENU_ITEM_START_LIVE
        },
        live_label,
        status.recording_active || status.meeting_state.is_none(),
        None::<&str>,
    )?)?;
    menu.append(&PredefinedMenuItem::separator(app)?)?;

    let recent_submenu = Submenu::new(app, recent_label, true)?;
    if recent.is_empty() {
        recent_submenu.append(&MenuItem::with_id(
            app,
            "scriber-recent-empty",
            empty_recent_label,
            false,
            None::<&str>,
        )?)?;
    } else {
        for item in recent {
            let item_id = format!("{MENU_ITEM_COPY_TRANSCRIPT_PREFIX}{}", item.id);
            let label = item.label.replace('&', "&&");
            recent_submenu.append(&MenuItem::with_id(
                app,
                item_id,
                label,
                item.available,
                None::<&str>,
            )?)?;
        }
    }
    recent_submenu.append(&PredefinedMenuItem::separator(app)?)?;
    recent_submenu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_REFRESH_RECENT,
        refresh_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&recent_submenu)?;
    menu.append(&PredefinedMenuItem::separator(app)?)?;

    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_YOUTUBE,
        "YouTube",
        true,
        None::<&str>,
    )?)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_FILE,
        file_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_SETTINGS,
        settings_label,
        true,
        None::<&str>,
    )?)?;
    if status.update_available {
        menu.append(&MenuItem::with_id(
            app,
            MENU_ITEM_INSTALL_UPDATE,
            update_label,
            !status.recording_active && status.meeting_state.is_none(),
            None::<&str>,
        )?)?;
    }
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_RESTART_BACKEND,
        restart_label,
        true,
        None::<&str>,
    )?)?;
    menu.append(&PredefinedMenuItem::separator(app)?)?;
    menu.append(&MenuItem::with_id(
        app,
        MENU_ITEM_QUIT,
        quit_label,
        true,
        None::<&str>,
    )?)?;
    Ok(menu)
}

fn fetch_recent_transcript_menu_entries(
    access: &BackendAccess,
    german: bool,
) -> Option<Vec<win32_tray_panel_render::TrayPanelRecentItem>> {
    let value = request_backend_json(access, "GET", "/api/transcripts/recent").ok()?;
    recent_menu_entries(&value, german)
}

fn recent_menu_entries(
    value: &Value,
    german: bool,
) -> Option<Vec<win32_tray_panel_render::TrayPanelRecentItem>> {
    use win32_tray_panel_render::TrayPanelRecentItem;
    let items = value.get("items")?.as_array()?;
    let mut entries: Vec<TrayPanelRecentItem> = Vec::new();
    for item in items {
        if !value_string(item, "status").eq_ignore_ascii_case("completed") {
            continue;
        }
        let id = value_string(item, "id");
        if !is_safe_transcript_id(&id) || entries.iter().any(|entry| entry.id == id) {
            continue;
        }
        let preview = truncate_menu_label(&value_string(item, "preview"), 72);
        let unavailable = item.get("contentUnavailable").and_then(Value::as_bool) == Some(true);
        let available = !unavailable
            && item
                .get("contentAvailable")
                .and_then(Value::as_bool)
                .unwrap_or(!preview.is_empty());
        let label = if unavailable {
            if german {
                "Transkript nicht verfügbar"
            } else {
                "Transcript unavailable"
            }
            .to_owned()
        } else if !available {
            if german {
                "Leeres Transkript"
            } else {
                "Empty transcript"
            }
            .to_owned()
        } else if preview.is_empty() {
            if german { "Transkript" } else { "Transcript" }.to_owned()
        } else {
            preview
        };
        let kind = match value_string(item, "type").as_str() {
            "mic" => {
                if german {
                    "Mikrofon"
                } else {
                    "Mic"
                }
            }
            "file" => {
                if german {
                    "Datei"
                } else {
                    "File"
                }
            }
            "youtube" => "YouTube",
            "podcast" => "Podcast",
            "meeting" => "Meeting",
            _ => "",
        };
        let date = truncate_menu_label(&value_string(item, "date"), 24);
        let duration = truncate_menu_label(&value_string(item, "duration"), 12);
        let detail = [kind, date.as_str(), duration.as_str()]
            .into_iter()
            .filter(|part| !part.is_empty())
            .collect::<Vec<_>>()
            .join("  ·  ");
        entries.push(TrayPanelRecentItem {
            id,
            label,
            detail,
            available,
        });
        if entries.len() == TRAY_RECENT_TRANSCRIPT_LIMIT {
            break;
        }
    }
    Some(entries)
}

fn truncate_menu_label(text: &str, max_chars: usize) -> String {
    // Match the WebView's bounded plain-text previews. Direction overrides,
    // menu shortcuts and NULs must not change how a transcript is presented.
    let clean: String = text.split_whitespace().collect::<Vec<_>>().join(" ")
        .chars().filter(|ch| !ch.is_control() && !matches!(*ch, '\u{061c}' | '\u{200b}'..='\u{200f}' | '\u{202a}'..='\u{202e}' | '\u{2060}'..='\u{206f}' | '\u{feff}'))
        .take(max_chars+1).collect();
    if clean.chars().count() > max_chars {
        let mut label: String = clean.chars().take(max_chars.saturating_sub(1)).collect();
        label.push('…');
        label
    } else {
        clean.trim().to_owned()
    }
}

#[cfg(all(not(test), windows))]
fn refresh_tray_recent_cache_for_app<R: Runtime>(app: &AppHandle<R>) {
    let Some(request) = win32_tray_panel::begin_recent_refresh() else {
        return;
    };
    let entries = app.try_state::<BackendManager>().and_then(|manager| {
        fetch_recent_transcript_menu_entries(
            &manager.access(),
            ui_locale_for_app(app) == UiLocale::De,
        )
    });
    win32_tray_panel::finish_recent_refresh(request, entries);
}

#[cfg(all(not(test), windows))]
fn build_tray_panel_model<R: Runtime>(app: &AppHandle<R>) -> win32_tray_panel::TrayPanelModel {
    let status = tray_status_for_app(app);
    let is_german = ui_locale_for_app(app) == UiLocale::De;
    let app_version = app.package_info().version.to_string();
    let (recording_shortcut, meeting_shortcut) = app
        .try_state::<DesktopHotkeyState>()
        .map(|state| {
            let inner = lock_unpoisoned(&state.inner);
            (
                inner.registered_hotkey.clone().unwrap_or_default(),
                inner.meeting_hotkey.clone().unwrap_or_default(),
            )
        })
        .unwrap_or_default();
    win32_tray_panel::TrayPanelModel {
        is_german,
        app_version,
        recording_active: status.recording_active,
        recording_mode: status.recording_mode,
        meeting_state: status.meeting_state,
        update_available: status.update_available,
        update_version: status.update_version,
        update_installing: status.update_installing,
        recording_shortcut,
        meeting_shortcut,
        ..Default::default()
    }
}

#[cfg(all(not(test), windows))]
fn check_for_updates_from_tray<R: Runtime>(app: &AppHandle<R>) {
    use tauri_plugin_updater::UpdaterExt;
    let app = app.clone();
    let is_german = ui_locale_for_app(&app) == UiLocale::De;
    std::thread::spawn(move || {
        let (tx, rx) = std::sync::mpsc::sync_channel::<Result<Option<String>, String>>(1);
        let check_app = app.clone();
        tauri::async_runtime::spawn(async move {
            let res = match check_app.updater() {
                Ok(updater) => updater
                    .check()
                    .await
                    .map(|opt| opt.map(|u| u.version))
                    .map_err(|err| err.to_string()),
                Err(err) => Err(err.to_string()),
            };
            let _ = tx.send(res);
        });
        let result = match rx.recv_timeout(Duration::from_secs(20)) {
            Ok(res) => res,
            Err(_) => Err("update check timed out".to_string()),
        };
        match result {
            Ok(Some(version)) => {
                write_shell_log(&format!("tray update check found version {version}"));
                update_tray_status_for_app(&app, |state| {
                    state.update_available = true;
                    state.update_version = Some(version.clone());
                    state.update_installing = false;
                });
                let msg = if is_german {
                    format!("Update v{version} verfügbar")
                } else {
                    format!("Update v{version} available")
                };
                win32_tray_panel::set_update_check_result(false, msg);
            }
            Ok(None) => {
                write_shell_log("tray update check: Scriber is up to date");
                let msg = if is_german {
                    "Scriber ist aktuell".to_string()
                } else {
                    "Scriber is up to date".to_string()
                };
                win32_tray_panel::set_update_check_result(false, msg);
            }
            Err(err) => {
                write_shell_log(&format!("tray update check failed: {err}"));
                let msg = if is_german {
                    "Update-Prüfung fehlgeschlagen".to_string()
                } else {
                    "Update check failed".to_string()
                };
                win32_tray_panel::set_update_check_result(false, msg);
            }
        }
    });
}

#[cfg(any(test, not(windows)))]
fn check_for_updates_from_tray<R: Runtime>(app: &AppHandle<R>) {
    let _ = show_main_window_path(app, UPDATES_SETTINGS_PATH);
}

#[cfg(all(not(test), windows))]
fn refresh_tray_menu_for_app<R: Runtime>(app: &AppHandle<R>, reason: &str) {
    // On Windows, the custom native Win32 Tray Panel handles both left and right
    // tray icon clicks cleanly without attaching a competing Win32 popup menu.
    if matches!(reason, "backend ready" | "manual refresh") {
        refresh_tray_recent_cache_for_app(app);
    }
    win32_tray_panel::update_model(build_tray_panel_model(app));
}

#[cfg(any(test, not(windows)))]
fn refresh_tray_menu_for_app<R: Runtime>(app: &AppHandle<R>, reason: &str) {
    let Some(tray) = app.tray_by_id(TRAY_ID) else {
        write_shell_log(&format!(
            "tray menu refresh skipped ({reason}): tray not found"
        ));
        return;
    };
    let recent = if matches!(reason, "backend ready" | "manual refresh") {
        app.try_state::<BackendManager>()
            .and_then(|manager| {
                fetch_recent_transcript_menu_entries(
                    &manager.access(),
                    ui_locale_for_app(app) == UiLocale::De,
                )
            })
            .unwrap_or_default()
    } else {
        Vec::new()
    };
    match build_native_tray_menu(app, &recent) {
        Ok(menu) => {
            if let Err(err) = tray.set_menu(Some(menu)) {
                write_shell_log(&format!("tray native menu update failed ({reason}): {err}"));
            }
        }
        Err(err) => {
            write_shell_log(&format!("tray native menu build failed ({reason}): {err}"));
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum TrayIconKind {
    Normal,
    Update,
    Recording,
}

const TRAY_ICON_SIZES: [u32; 8] = [16, 20, 24, 28, 32, 36, 40, 48];

fn tray_icon_size_for_scale_factor(scale_factor: f64) -> u32 {
    let scale_factor = if scale_factor.is_finite() {
        scale_factor.clamp(1.0, 3.0)
    } else {
        1.0
    };
    let target = (16.0 * scale_factor).round() as u32;
    *TRAY_ICON_SIZES
        .iter()
        .min_by_key(|size| size.abs_diff(target))
        .expect("tray icon sizes must not be empty")
}

fn tray_icon_bytes(kind: TrayIconKind, size: u32) -> &'static [u8] {
    match (kind, size) {
        (TrayIconKind::Normal, 16) => include_bytes!("../icons/tray-normal-16.rgba"),
        (TrayIconKind::Normal, 20) => include_bytes!("../icons/tray-normal-20.rgba"),
        (TrayIconKind::Normal, 24) => include_bytes!("../icons/tray-normal-24.rgba"),
        (TrayIconKind::Normal, 28) => include_bytes!("../icons/tray-normal-28.rgba"),
        (TrayIconKind::Normal, 32) => include_bytes!("../icons/tray-normal-32.rgba"),
        (TrayIconKind::Normal, 36) => include_bytes!("../icons/tray-normal-36.rgba"),
        (TrayIconKind::Normal, 40) => include_bytes!("../icons/tray-normal-40.rgba"),
        (TrayIconKind::Normal, 48) => include_bytes!("../icons/tray-normal-48.rgba"),
        (TrayIconKind::Update, 16) => include_bytes!("../icons/tray-update-16.rgba"),
        (TrayIconKind::Update, 20) => include_bytes!("../icons/tray-update-20.rgba"),
        (TrayIconKind::Update, 24) => include_bytes!("../icons/tray-update-24.rgba"),
        (TrayIconKind::Update, 28) => include_bytes!("../icons/tray-update-28.rgba"),
        (TrayIconKind::Update, 32) => include_bytes!("../icons/tray-update-32.rgba"),
        (TrayIconKind::Update, 36) => include_bytes!("../icons/tray-update-36.rgba"),
        (TrayIconKind::Update, 40) => include_bytes!("../icons/tray-update-40.rgba"),
        (TrayIconKind::Update, 48) => include_bytes!("../icons/tray-update-48.rgba"),
        (TrayIconKind::Recording, 16) => include_bytes!("../icons/tray-recording-16.rgba"),
        (TrayIconKind::Recording, 20) => include_bytes!("../icons/tray-recording-20.rgba"),
        (TrayIconKind::Recording, 24) => include_bytes!("../icons/tray-recording-24.rgba"),
        (TrayIconKind::Recording, 28) => include_bytes!("../icons/tray-recording-28.rgba"),
        (TrayIconKind::Recording, 32) => include_bytes!("../icons/tray-recording-32.rgba"),
        (TrayIconKind::Recording, 36) => include_bytes!("../icons/tray-recording-36.rgba"),
        (TrayIconKind::Recording, 40) => include_bytes!("../icons/tray-recording-40.rgba"),
        (TrayIconKind::Recording, 48) => include_bytes!("../icons/tray-recording-48.rgba"),
        _ => unreachable!("unsupported tray icon size {size}"),
    }
}

fn tray_icon_image(kind: TrayIconKind, scale_factor: f64) -> Image<'static> {
    let size = tray_icon_size_for_scale_factor(scale_factor);
    Image::new(tray_icon_bytes(kind, size), size, size)
}

fn tray_scale_factor_for_app<R: Runtime>(app: &AppHandle<R>) -> f64 {
    app.primary_monitor()
        .ok()
        .flatten()
        .map(|monitor| monitor.scale_factor())
        .unwrap_or(1.0)
}

fn desktop_window_icon_image() -> Image<'static> {
    Image::new(include_bytes!("../icons/window-icon.rgba"), 256, 256)
}

#[cfg(windows)]
const WINDOWS_ICON_RESOURCE_VERSION: u32 = 0x0003_0000;
#[cfg(windows)]
const WINDOWS_TASKBAR_ICON_SIZE: u16 = 256;
#[cfg(windows)]
const WINDOWS_TITLEBAR_ICON_SIZE: u16 = 32;

#[cfg(windows)]
#[derive(Debug)]
struct OwnedWindowsIcon {
    // Store the opaque handle value rather than the pointer alias so the
    // process-lifetime icon set can safely live in a Sync OnceLock. Windows
    // HICON handles are immutable after creation and may be sent in a message
    // to the window thread.
    handle: usize,
}

#[cfg(windows)]
impl OwnedWindowsIcon {
    fn from_ico_resource_bits(bits: &[u8], requested_size: u16) -> Result<Self, String> {
        let resource_size = u32::try_from(bits.len())
            .map_err(|_| "Windows icon resource is too large".to_string())?;
        let handle = unsafe {
            CreateIconFromResourceEx(
                bits.as_ptr(),
                resource_size,
                1,
                WINDOWS_ICON_RESOURCE_VERSION,
                i32::from(requested_size),
                i32::from(requested_size),
                LR_DEFAULTCOLOR,
            )
        };
        if handle.is_null() {
            return Err(format!(
                "CreateIconFromResourceEx failed for {requested_size}px icon (Win32 error {})",
                unsafe { GetLastError() }
            ));
        }
        Ok(Self {
            handle: handle as usize,
        })
    }

    fn raw(&self) -> HICON {
        self.handle as HICON
    }
}

#[cfg(windows)]
impl Drop for OwnedWindowsIcon {
    fn drop(&mut self) {
        if self.handle != 0 {
            unsafe {
                DestroyIcon(self.raw());
            }
        }
    }
}

#[cfg(windows)]
#[derive(Debug)]
struct NativeWindowsWindowIcons {
    big: OwnedWindowsIcon,
    small: OwnedWindowsIcon,
}

#[cfg(windows)]
static NATIVE_WINDOWS_WINDOW_ICONS: OnceLock<Result<NativeWindowsWindowIcons, String>> =
    OnceLock::new();

#[cfg(windows)]
fn ico_resource_bits_for_size(ico: &[u8], requested_size: u16) -> Result<&[u8], String> {
    const ICO_HEADER_BYTES: usize = 6;
    const ICO_DIRECTORY_ENTRY_BYTES: usize = 16;

    if ico.len() < ICO_HEADER_BYTES {
        return Err("Windows icon resource has a truncated header".to_string());
    }
    let reserved = u16::from_le_bytes([ico[0], ico[1]]);
    let resource_type = u16::from_le_bytes([ico[2], ico[3]]);
    let entry_count = usize::from(u16::from_le_bytes([ico[4], ico[5]]));
    if reserved != 0 || resource_type != 1 || entry_count == 0 {
        return Err("Windows icon resource has an invalid ICO directory".to_string());
    }
    let directory_bytes = entry_count
        .checked_mul(ICO_DIRECTORY_ENTRY_BYTES)
        .and_then(|bytes| ICO_HEADER_BYTES.checked_add(bytes))
        .ok_or_else(|| "Windows icon resource directory overflowed".to_string())?;
    if ico.len() < directory_bytes {
        return Err("Windows icon resource has a truncated directory".to_string());
    }

    for index in 0..entry_count {
        let entry = ICO_HEADER_BYTES + index * ICO_DIRECTORY_ENTRY_BYTES;
        let width = if ico[entry] == 0 {
            256
        } else {
            u16::from(ico[entry])
        };
        let height = if ico[entry + 1] == 0 {
            256
        } else {
            u16::from(ico[entry + 1])
        };
        if width != requested_size || height != requested_size {
            continue;
        }

        let resource_size = u32::from_le_bytes([
            ico[entry + 8],
            ico[entry + 9],
            ico[entry + 10],
            ico[entry + 11],
        ]) as usize;
        let resource_offset = u32::from_le_bytes([
            ico[entry + 12],
            ico[entry + 13],
            ico[entry + 14],
            ico[entry + 15],
        ]) as usize;
        let resource_end = resource_offset
            .checked_add(resource_size)
            .ok_or_else(|| "Windows icon image range overflowed".to_string())?;
        if resource_offset < directory_bytes || resource_end > ico.len() || resource_size == 0 {
            return Err(format!(
                "Windows {requested_size}px icon image points outside the ICO resource"
            ));
        }
        return Ok(&ico[resource_offset..resource_end]);
    }

    Err(format!(
        "Windows icon resource does not contain a native {requested_size}px frame"
    ))
}

#[cfg(windows)]
fn load_native_windows_window_icons() -> Result<NativeWindowsWindowIcons, String> {
    let ico = include_bytes!("../icons/icon.ico");
    let big_bits = ico_resource_bits_for_size(ico, WINDOWS_TASKBAR_ICON_SIZE)?;
    let small_bits = ico_resource_bits_for_size(ico, WINDOWS_TITLEBAR_ICON_SIZE)?;
    let big = OwnedWindowsIcon::from_ico_resource_bits(big_bits, WINDOWS_TASKBAR_ICON_SIZE)?;
    let small = OwnedWindowsIcon::from_ico_resource_bits(small_bits, WINDOWS_TITLEBAR_ICON_SIZE)?;
    Ok(NativeWindowsWindowIcons { big, small })
}

#[cfg(windows)]
fn native_windows_window_icons() -> Result<&'static NativeWindowsWindowIcons, String> {
    match NATIVE_WINDOWS_WINDOW_ICONS.get_or_init(load_native_windows_window_icons) {
        Ok(icons) => Ok(icons),
        Err(err) => Err(err.clone()),
    }
}

#[cfg(windows)]
fn apply_native_windows_window_icons<R: Runtime>(window: &WebviewWindow<R>) -> Result<(), String> {
    let hwnd = window
        .hwnd()
        .map_err(|err| format!("failed to get main window handle: {err}"))?;
    let icons = native_windows_window_icons()?;

    // Tauri's WebviewWindow::set_icon currently reaches Tao's Small icon path
    // only. The Windows shell may ask WM_GETICON(ICON_BIG) for the live taskbar
    // button and otherwise fall back to the PE/class icon, which can leave a
    // stale icon visible until Windows refreshes its shell cache. Set both
    // per-window handles explicitly so the live HWND is authoritative.
    unsafe {
        SendMessageW(
            hwnd.0,
            WM_SETICON,
            ICON_BIG as usize,
            icons.big.raw() as isize,
        );
        SendMessageW(
            hwnd.0,
            WM_SETICON,
            ICON_SMALL as usize,
            icons.small.raw() as isize,
        );

        let observed_big = SendMessageW(hwnd.0, WM_GETICON, ICON_BIG as usize, 0);
        let observed_small = SendMessageW(hwnd.0, WM_GETICON, ICON_SMALL as usize, 0);
        if observed_big != icons.big.raw() as isize || observed_small != icons.small.raw() as isize
        {
            return Err(
                "Windows did not retain the explicit big and small window icons".to_string(),
            );
        }
    }

    Ok(())
}

fn apply_desktop_window_icon<R: Runtime>(app: &AppHandle<R>) {
    let Some(window) = app.get_webview_window(MAIN_WINDOW_LABEL) else {
        write_shell_log("desktop window icon skipped: main window not found");
        return;
    };
    apply_desktop_window_icon_to_window(&window, "desktop setup");
}

fn apply_desktop_window_icon_to_window<R: Runtime>(window: &WebviewWindow<R>, reason: &str) {
    if let Err(err) = window.set_icon(desktop_window_icon_image()) {
        write_shell_log(&format!(
            "desktop window icon update failed ({reason}): {err}"
        ));
    }
    #[cfg(windows)]
    if let Err(err) = apply_native_windows_window_icons(window) {
        write_shell_log(&format!(
            "native Windows taskbar icon update failed ({reason}): {err}"
        ));
    }
}

fn tray_icon_kind(status: &TrayStatus) -> TrayIconKind {
    if status.recording_active || status.meeting_state == Some(TrayMeetingState::Recording) {
        return TrayIconKind::Recording;
    }
    if status.update_available || status.update_installing {
        return TrayIconKind::Update;
    }
    TrayIconKind::Normal
}

fn tray_tooltip(status: &TrayStatus, locale: UiLocale) -> String {
    if status.recording_mode == "cleanup" {
        return match locale {
            UiLocale::De => "Scriber · Mikrofonstopp wiederholen",
            UiLocale::En => "Scriber · Retry stopping the microphone",
        }
        .to_string();
    }
    if status.recording_active {
        return match locale {
            UiLocale::De => "Scriber nimmt auf".to_string(),
            UiLocale::En => "Scriber is recording".to_string(),
        };
    }
    if let Some(meeting) = status.meeting_state {
        return match (meeting, locale) {
            (TrayMeetingState::Starting, UiLocale::De) => "Scriber startet das Meeting",
            (TrayMeetingState::Starting, UiLocale::En) => "Scriber is starting the meeting",
            (TrayMeetingState::Recording, UiLocale::De) => "Scriber zeichnet das Meeting auf",
            (TrayMeetingState::Recording, UiLocale::En) => "Scriber is recording the meeting",
            (TrayMeetingState::Paused, UiLocale::De) => "Scriber · Meeting pausiert",
            (TrayMeetingState::Paused, UiLocale::En) => "Scriber · Meeting paused",
            (TrayMeetingState::Processing, UiLocale::De) => "Scriber verarbeitet das Meeting",
            (TrayMeetingState::Processing, UiLocale::En) => "Scriber is processing the meeting",
        }
        .to_string();
    }
    if status.update_installing {
        return match locale {
            UiLocale::De => "Scriber installiert ein Update".to_string(),
            UiLocale::En => "Scriber is installing an update".to_string(),
        };
    }
    if status.update_available {
        if let Some(version) = status.update_version.as_deref() {
            if !version.trim().is_empty() {
                return match locale {
                    UiLocale::De => format!("Scriber {version} kann installiert werden"),
                    UiLocale::En => format!("Scriber {version} is ready to install"),
                };
            }
        }
        return match locale {
            UiLocale::De => "Das Scriber-Update kann installiert werden".to_string(),
            UiLocale::En => "Scriber update is ready to install".to_string(),
        };
    }
    "Scriber".to_string()
}

pub(crate) fn ui_locale_for_app<R: Runtime>(app: &AppHandle<R>) -> UiLocale {
    let Some(state) = app.try_state::<UiLocaleState>() else {
        return UiLocale::En;
    };
    let locale = *lock_unpoisoned(&state.inner);
    locale
}

fn tray_status_for_app<R: Runtime>(app: &AppHandle<R>) -> TrayStatus {
    let Some(state) = app.try_state::<TrayState>() else {
        return TrayStatus::from(&TrayStatusInner::default());
    };
    let state = state
        .inner
        .lock()
        .unwrap_or_else(|poisoned| poisoned.into_inner());
    TrayStatus::from(&*state)
}

fn update_tray_status_for_app<R: Runtime>(
    app: &AppHandle<R>,
    update: impl FnOnce(&mut TrayStatusInner),
) -> TrayStatus {
    let (status, changed) = app.state::<TrayState>().update(update);
    if changed {
        refresh_tray_visuals_for_app(app, &status);
        refresh_tray_menu_for_app(app, "tray status");
        emit_tray_status_for_app(app, &status);
    }
    status
}

#[cfg(not(test))]
pub(crate) fn sync_tray_recording_from_overlay<R: Runtime>(
    app: &AppHandle<R>,
    mode: &str,
    revision: u64,
) {
    static LAST_SYNCED_OVERLAY_REV: std::sync::atomic::AtomicU64 =
        std::sync::atomic::AtomicU64::new(0);
    let mut prev = LAST_SYNCED_OVERLAY_REV.load(Ordering::Acquire);
    loop {
        if revision != 0 && revision <= prev {
            return;
        }
        match LAST_SYNCED_OVERLAY_REV.compare_exchange_weak(
            prev,
            revision,
            Ordering::AcqRel,
            Ordering::Acquire,
        ) {
            Ok(_) => break,
            Err(actual) => prev = actual,
        }
    }
    let normalized = mode.trim().to_ascii_lowercase();
    let (active, tray_mode) = match normalized.as_str() {
        "initializing" => (true, "initializing"),
        "recording" => (true, "recording"),
        "transcribing" => (false, "transcribing"),
        _ => (false, "idle"),
    };
    let app = app.clone();
    tauri::async_runtime::spawn_blocking(move || {
        if revision != 0 && LAST_SYNCED_OVERLAY_REV.load(Ordering::Acquire) > revision {
            return;
        }
        update_tray_status_for_app(&app, |state| state.apply_overlay_status(active, tray_mode));
    });
}

fn refresh_tray_visuals_for_app<R: Runtime>(app: &AppHandle<R>, status: &TrayStatus) {
    let Some(tray) = app.tray_by_id(TRAY_ID) else {
        return;
    };
    if let Err(err) = tray.set_icon(Some(tray_icon_image(
        tray_icon_kind(status),
        tray_scale_factor_for_app(app),
    ))) {
        write_shell_log(&format!("tray icon refresh failed: {err}"));
    }
    let tooltip = tray_tooltip(status, ui_locale_for_app(app));
    if let Err(err) = tray.set_tooltip(Some(&tooltip)) {
        write_shell_log(&format!("tray tooltip refresh failed: {err}"));
    }
}
