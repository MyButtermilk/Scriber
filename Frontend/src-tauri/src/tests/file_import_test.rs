use super::{lock_unpoisoned, Close, FileImportState, ImportGate, ImportNotice, ImportWindow};

fn update(gate: &mut ImportGate, active: bool, revision: u64) -> Result<bool, &'static str> {
    gate.update(gate.document, active, revision, ImportNotice::default())
}

#[test]
fn idle_close_destroys_the_renderer_and_explicit_exit_never_waits() {
    let mut gate = ImportGate::default();
    assert_eq!(gate.window.close_requested(false), Close::Destroy);
    assert_eq!(update(&mut gate, true, 1), Err("file_import_stale"));
    gate.discard_document();
    assert_eq!(update(&mut gate, true, 1), Ok(false));
    assert_eq!(gate.window.close_requested(true), Close::Destroy);
}

#[test]
fn close_to_tray_keeps_one_import_renderer_until_the_queue_drains() {
    let mut window = ImportWindow::default();
    assert!(!window.update(true, 1));
    assert_eq!(window.close_requested(false), Close::Hide);
    assert_eq!(window.close_requested(false), Close::Hide);
    assert!(window.update(false, 2));
    assert!(!window.update(false, 3));
    assert_eq!(window.close_requested(false), Close::Destroy);
}

#[test]
fn a_reopen_cancels_the_close_before_or_after_it_is_posted() {
    for posted in [false, true] {
        let mut window = ImportWindow::default();
        assert!(!window.update(true, 1));
        assert_eq!(window.close_requested(false), Close::Hide);
        if posted {
            assert!(window.update(false, 2));
        }
        window.reopen();
        if posted {
            assert_eq!(window.close_requested(false), Close::Cancel);
        } else {
            assert!(!window.update(false, 2));
        }
        // A subsequent, deliberate close is still honored.
        assert_eq!(window.close_requested(false), Close::Destroy);
    }
}

#[test]
fn a_new_batch_supersedes_a_delayed_release_even_after_the_close_is_posted() {
    let mut gate = ImportGate::default();
    assert_eq!(update(&mut gate, true, 1), Ok(false));
    assert_eq!(gate.window.close_requested(false), Close::Hide);
    assert_eq!(update(&mut gate, false, 2), Ok(true));
    assert_eq!(update(&mut gate, true, 3), Ok(false));
    assert_eq!(update(&mut gate, false, 2), Err("file_import_stale"));
    assert_eq!(gate.window.close_requested(false), Close::Hide);
    assert_eq!(update(&mut gate, false, 4), Ok(true));
    assert_eq!(gate.window.close_requested(false), Close::Destroy);
}

#[test]
fn reloaded_document_restarts_revisions_without_accepting_late_commands() {
    let mut gate = ImportGate::default();
    let old = gate.document;
    assert_eq!(update(&mut gate, true, 51), Ok(false));
    assert_eq!(update(&mut gate, false, 52), Ok(false));
    gate.discard_document();
    assert_eq!(update(&mut gate, true, 1), Ok(false));
    assert_eq!(
        gate.update(old, false, 53, ImportNotice::default()),
        Err("file_import_stale")
    );
    assert_eq!(gate.window.close_requested(false), Close::Hide);
    assert_eq!(update(&mut gate, false, 2), Ok(true));
}

#[test]
fn an_import_even_if_completed_or_reloaded_invalidates_a_pending_update() {
    let state = FileImportState::default();
    let previous = state.idle_generation().unwrap();
    assert_eq!(
        update(&mut lock_unpoisoned(&state.gate), true, 1),
        Ok(false)
    );
    assert_eq!(state.idle_generation(), None);
    assert!(state.reserve_update(previous).is_none());
    assert_eq!(
        update(&mut lock_unpoisoned(&state.gate), false, 2),
        Ok(false)
    );
    lock_unpoisoned(&state.gate).discard_document();
    assert!(state.reserve_update(previous).is_none());
    let current = state.idle_generation().unwrap();
    assert_ne!(current, previous);
    let reserved = state.reserve_update(current).unwrap();
    lock_unpoisoned(&state.gate).discard_document();
    assert_eq!(state.idle_generation(), None);
    assert!(state.reserve_update(current).is_none());
    assert_eq!(
        update(&mut lock_unpoisoned(&state.gate), true, 1),
        Err("file_import_update_reserved")
    );
    std::thread::spawn(move || drop(reserved)).join().unwrap();
    assert_eq!(state.idle_generation(), Some(current));
    assert_eq!(
        update(&mut lock_unpoisoned(&state.gate), true, 3),
        Ok(false)
    );
}

#[test]
fn installer_and_import_cannot_both_claim_an_idle_window() {
    use std::sync::{Arc, Barrier};

    let files = Arc::new(FileImportState::default());
    let generation = files.idle_generation().unwrap();
    let start = Arc::new(Barrier::new(2));
    let installer = std::thread::spawn({
        let files = files.clone();
        let start = start.clone();
        move || {
            start.wait();
            files.reserve_update(generation)
        }
    });
    start.wait();
    let import = update(&mut lock_unpoisoned(&files.gate), true, 1);
    let reservation = installer.join().unwrap();
    assert!(matches!(
        (import, reservation),
        (Ok(false), None) | (Err("file_import_update_reserved"), Some(_))
    ));
}

#[test]
fn only_a_destroyed_hidden_queue_reports_its_outcome_once() {
    let state = FileImportState::default();
    let notice = ImportNotice {
        failed: true,
        unconfirmed: true,
        duplicate: true,
    };
    for reopened in [true, false] {
        let mut gate = lock_unpoisoned(&state.gate);
        let document = gate.document;
        assert_eq!(update(&mut gate, true, 1), Ok(false));
        assert_eq!(gate.window.close_requested(false), Close::Hide);
        assert_eq!(gate.update(document, false, 2, notice), Ok(true));
        if reopened {
            gate.window.reopen();
            assert_eq!(gate.window.close_requested(false), Close::Cancel);
        }
        gate.discard_document();
        drop(gate);
        assert_eq!(state.take_notice(), (!reopened).then_some(notice));
        assert_eq!(state.take_notice(), None);
    }
}

#[test]
fn a_later_success_does_not_clear_an_earlier_hidden_failure() {
    let mut gate = ImportGate::default();
    let failure = ImportNotice {
        failed: true,
        ..ImportNotice::default()
    };
    assert_eq!(update(&mut gate, true, 1), Ok(false));
    assert_eq!(gate.window.close_requested(false), Close::Hide);
    assert_eq!(gate.update(gate.document, false, 2, failure), Ok(true));
    assert_eq!(update(&mut gate, true, 3), Ok(false));
    assert_eq!(update(&mut gate, false, 4), Ok(false));
    assert_eq!(gate.window.close_requested(false), Close::Destroy);
    gate.discard_document();
    assert_eq!(gate.notice, failure);
}

#[test]
fn a_reload_mid_transfer_can_only_offer_a_redacted_history_check() {
    let state = FileImportState::default();
    assert_eq!(
        update(&mut lock_unpoisoned(&state.gate), true, 1),
        Ok(false)
    );
    lock_unpoisoned(&state.gate).discard_document();
    assert_eq!(
        serde_json::to_value(state.take_notice().unwrap()).unwrap(),
        serde_json::json!({"failed":false, "unconfirmed":true, "duplicate":false})
    );
    assert!(serde_json::from_value::<ImportNotice>(serde_json::json!({
        "failed":false, "unconfirmed":false, "duplicate":true, "fileName":"private"
    }))
    .is_err());
}
