use crate::{
    lock_unpoisoned, shortcut_id_for_hotkey, unregister_shortcuts, DesktopHotkeyAction,
    DesktopHotkeyState, ShortcutState,
};
use std::{
    sync::{mpsc, Arc, Mutex},
    thread,
    time::{Duration, Instant},
};

const WAIT: Duration = Duration::from_secs(3);

fn register_ptt(hotkeys: &DesktopHotkeyState) -> u32 {
    let key = "ctrl+alt+s";
    hotkeys.set_registered(
        key.into(),
        String::new(),
        false,
        String::new(),
        "push_to_talk".into(),
        "registered".into(),
    );
    shortcut_id_for_hotkey(key).unwrap()
}

// Model the plugin's lookup *before* the shell callback. In particular, a
// key-up after unregister_all must never reach action_for_event via this path.
fn plugin_event(
    map: &Mutex<Option<u32>>,
    hotkeys: &DesktopHotkeyState,
    edge: ShortcutState,
) -> Option<DesktopHotkeyAction> {
    let id = (*map
        .try_lock()
        .expect("WM_HOTKEY must be able to read the map"))?;
    hotkeys.action_for_event(id, edge, Instant::now())
}

#[test]
fn queued_hotkey_can_dispatch_before_ui_removal_and_filtered_key_up_cannot_strand_ptt() {
    let hotkeys = Arc::new(DesktopHotkeyState::new());
    let id = register_ptt(&hotkeys);
    let map = Arc::new(Mutex::new(Some(id)));
    let press = plugin_event(&map, &hotkeys, ShortcutState::Pressed).unwrap();
    let (schedule, queue) = mpsc::channel();
    let (send, releases) = mpsc::channel();
    let ui_thread = thread::current().id();
    let worker_hotkeys = Arc::clone(&hotkeys);
    let plugin_map = Arc::clone(&map);
    let worker = thread::spawn(move || {
        let _registration = lock_unpoisoned(&worker_hotkeys.registration);
        unregister_shortcuts(
            &worker_hotkeys,
            |held| {
                assert_eq!(held, id);
                let release = worker_hotkeys
                    .action_for_event(held, ShortcutState::Released, Instant::now())
                    .unwrap();
                send.send(release).unwrap();
            },
            |task| schedule.send(task).map_err(|err| err.to_string()),
            move || {
                assert_eq!(thread::current().id(), ui_thread);
                assert_eq!(plugin_map.lock().unwrap().take(), Some(id));
                Ok(())
            },
            WAIT,
        )?;
        worker_hotkeys.set_capture_suspended(true, "editing".into());
        Ok::<_, String>(())
    });

    let remove = queue.recv_timeout(WAIT).unwrap();
    assert!(hotkeys.registration.try_lock().is_err());
    // This Windows message was ahead of the task. The plugin map is still
    // readable, but admission to the old registration is already closed.
    assert_eq!(*map.try_lock().unwrap(), Some(id));
    assert!(plugin_event(&map, &hotkeys, ShortcutState::Pressed).is_none());
    remove();
    worker.join().unwrap().unwrap();
    assert!(hotkeys.status().capture_suspended);
    assert_eq!(*map.lock().unwrap(), None);
    assert!(plugin_event(&map, &hotkeys, ShortcutState::Released).is_none());

    let stop = releases.recv_timeout(WAIT).unwrap();
    assert!(releases.try_recv().is_err());
    assert_eq!(stop.path, "/api/live-mic/stop-request");
    let stop_body = stop.request_body(None).unwrap();
    assert!(stop_body.get("dictationTarget").is_none());
    let start = press.push_to_talk.unwrap();
    let released = stop.push_to_talk.unwrap();
    assert_eq!(released.gesture_id, start.gesture_id);
    assert!(released.revision > start.revision);

    *map.lock().unwrap() = Some(register_ptt(&hotkeys));
    let next = plugin_event(&map, &hotkeys, ShortcutState::Pressed)
        .unwrap()
        .push_to_talk
        .unwrap();
    assert_ne!(next.gesture_id, start.gesture_id);
    assert!(next.revision > released.revision);
}

#[cfg(windows)]
#[test]
fn rdp_teardown_and_synthetic_release_finish_one_gesture_even_on_plugin_error() {
    for monitor_first in [true, false] {
        let hotkeys = DesktopHotkeyState::new();
        let id = register_ptt(&hotkeys);
        let _registration = lock_unpoisoned(&hotkeys.registration);
        let press = hotkeys
            .action_for_event(id, ShortcutState::Pressed, Instant::now())
            .unwrap();
        let mut releases = Vec::new();
        let result = unregister_shortcuts(
            &hotkeys,
            |held| {
                let monitor = |releases: &mut Vec<DesktopHotkeyAction>| {
                    crate::remote_hotkey::release_delivered(vec![id], |key, pressed, target| {
                        assert!(!pressed);
                        assert!(target.is_none());
                        releases.extend(hotkeys.action_for_event(
                            key,
                            ShortcutState::Released,
                            Instant::now(),
                        ));
                    });
                };
                let synthetic =
                    || hotkeys.action_for_event(held, ShortcutState::Released, Instant::now());
                if monitor_first {
                    monitor(&mut releases);
                    releases.extend(synthetic());
                } else {
                    releases.extend(synthetic());
                    monitor(&mut releases);
                }
            },
            |task| {
                task();
                Ok(())
            },
            || Err("plugin failed".into()),
            WAIT,
        );
        assert_eq!(result, Err("plugin failed".into()));
        assert_eq!(releases.len(), 1);
        let release = releases.pop().unwrap().push_to_talk.unwrap();
        assert_eq!(release.gesture_id, press.push_to_talk.unwrap().gesture_id);
    }
}

#[test]
fn timed_out_ui_task_cannot_clear_a_newer_registration() {
    let hotkeys = DesktopHotkeyState::new();
    let _registration = lock_unpoisoned(&hotkeys.registration);
    let mut queued = None;
    let result = unregister_shortcuts(
        &hotkeys,
        |_| panic!("no active gesture"),
        |task| {
            queued = Some(task);
            Ok(())
        },
        || panic!("stale UI operation must not touch the plugin"),
        Duration::ZERO,
    );
    assert!(result.unwrap_err().contains("timed out"));
    register_ptt(&hotkeys);
    queued.unwrap()();
    assert!(hotkeys.status().registered);
}

#[test]
fn rejected_or_discarded_ui_tasks_return_an_error_without_waiting_for_a_result() {
    let hotkeys = DesktopHotkeyState::new();
    let _registration = lock_unpoisoned(&hotkeys.registration);
    for reject in [false, true] {
        let result = unregister_shortcuts(
            &hotkeys,
            |_| panic!("no active gesture"),
            |_| {
                if reject {
                    Err("rejected".into())
                } else {
                    Ok(())
                }
            },
            || panic!("the UI never ran this task"),
            WAIT,
        );
        let expected = if reject { "rejected" } else { "cancelled" };
        assert!(result.unwrap_err().contains(expected));
    }
}
