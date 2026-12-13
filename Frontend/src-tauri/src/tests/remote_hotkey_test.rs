use super::*;

fn chords() -> Chords {
    Chords {
        bindings: vec![Binding::parse("ctrl+space").unwrap()],
        held: Vec::new(),
        physical_down: Vec::new(),
    }
}

#[test]
fn only_exact_physical_chord_in_remote_session_is_consumed() {
    let mut c = chords();
    for (vk, injected, target, mods) in [
        (VK_SPACE, false, false, Modifiers::CONTROL),
        (VK_SPACE, true, true, Modifiers::CONTROL),
        (VK_SPACE, false, true, Modifiers::CONTROL | Modifiers::SHIFT),
        (VK_V, false, true, Modifiers::CONTROL),
    ] {
        assert_eq!(
            c.event(vk as u32, true, injected, target, mods),
            (false, None)
        );
        c.event(vk as u32, false, injected, target, mods);
    }
    assert_eq!(
        c.event(VK_SPACE as u32, true, false, true, Modifiers::CONTROL),
        (true, Some((c.bindings[0].id, true)))
    );
}

#[test]
fn repeats_are_swallowed_and_release_survives_focus_and_modifier_changes() {
    let mut c = chords();
    let id = c.bindings[0].id;
    c.event(VK_SPACE as u32, true, false, true, Modifiers::CONTROL);
    assert_eq!(
        c.event(VK_SPACE as u32, true, false, false, Modifiers::empty()),
        (true, None)
    );
    assert_eq!(
        c.event(VK_SPACE as u32, false, true, true, Modifiers::CONTROL),
        (false, None)
    );
    assert_eq!(
        c.event(VK_SPACE as u32, false, false, false, Modifiers::empty()),
        (true, Some((id, false)))
    );
    assert_eq!(
        c.event(VK_SPACE as u32, false, false, true, Modifiers::CONTROL),
        (false, None)
    );
}

#[test]
fn parsing_preserves_shortcut_identity_and_rejects_unsupported_keys() {
    for (key, vk) in [
        ("ctrl+space", VK_SPACE),
        ("ctrl+shift+d", VK_D),
        ("alt+1", VK_1),
        ("ctrl+F24", VK_F24),
    ] {
        let binding = Binding::parse(key).unwrap();
        assert_eq!(binding.vk, vk as u32);
        assert_eq!(binding.id, key.parse::<Shortcut>().unwrap().id());
    }
    assert!(Binding::parse("Space").is_err());
    assert!(Binding::parse("ctrl+MediaPlayPause").is_err());
}

#[test]
fn left_and_right_modifiers_have_independent_release_state() {
    let mut keys = [false; 8];
    keys[0] = true;
    keys[1] = true;
    keys[3] = true;
    assert_eq!(modifier_flags(&keys), Modifiers::CONTROL | Modifiers::SHIFT);
    keys[0] = false;
    assert_eq!(modifier_flags(&keys), Modifiers::CONTROL | Modifiers::SHIFT);
    keys[1] = false;
    assert_eq!(modifier_flags(&keys), Modifiers::SHIFT);
}

#[test]
fn focus_change_does_not_turn_an_existing_key_hold_into_a_new_shortcut() {
    let mut c = chords();
    assert_eq!(
        c.event(VK_SPACE as u32, true, false, false, Modifiers::CONTROL),
        (false, None)
    );
    assert_eq!(
        c.event(VK_SPACE as u32, true, false, true, Modifiers::CONTROL),
        (false, None)
    );
    c.event(VK_SPACE as u32, false, false, true, Modifiers::CONTROL);
    assert!(
        c.event(VK_SPACE as u32, true, false, true, Modifiers::CONTROL)
            .0
    );
}

#[test]
fn native_hook_thread_starts_and_shuts_down_repeatedly() {
    // Exercise the real Win32 hook/message-loop lifecycle without sending
    // keystrokes, changing foreground focus or requiring an RDP session.
    for _ in 0..3 {
        let monitor = Monitor::start(&["ctrl+shift+F24".into()], |_, _, _| {}).unwrap();
        drop(monitor);
    }
}

#[test]
fn missing_release_is_dispatched_once_and_next_press_is_accepted() {
    let mut c = chords();
    let id = c.bindings[0].id;
    c.event(VK_SPACE as u32, true, false, true, Modifiers::CONTROL);
    assert!(c.reconcile(|_| true).is_empty());
    assert_eq!(c.reconcile(|_| false), vec![id]);
    assert!(c.reconcile(|_| false).is_empty());
    assert_eq!(
        c.event(VK_SPACE as u32, true, false, true, Modifiers::CONTROL),
        (true, Some((id, true)))
    );
}
