use crate::{
    acquire_single_instance_guard, acquire_single_instance_guard_with_handoff, wide_null,
    CreateEventW, GetLastError, WaitForSingleObject, ERROR_ALREADY_EXISTS,
};
use std::os::windows::io::{FromRawHandle, OwnedHandle};
use windows_sys::Win32::Foundation::{ERROR_INVALID_HANDLE, WAIT_TIMEOUT};

#[test]
fn restart_survives_predecessor_exit_between_the_two_object_opens() {
    let name = format!("Local\\ScriberRestartOrder-{}", uuid::Uuid::new_v4());
    let previous = acquire_single_instance_guard(&name).unwrap();
    previous.announce_restart();

    // Drop the predecessor's last handles at exactly the vulnerable point.
    // Opening the mutex first would keep a now-unowned mutex alive but lose
    // the restart signal, misclassifying this successor as a duplicate.
    let primary =
        acquire_single_instance_guard_with_handoff(&name, None, || drop(previous)).unwrap();
    assert_eq!(
        unsafe { WaitForSingleObject(primary.restart_event, 0) },
        WAIT_TIMEOUT
    );
    assert!(acquire_single_instance_guard(&name).is_err());
}

#[test]
fn mutex_creation_failure_preserves_the_error_and_closes_the_restart_event() {
    let name = format!("Local\\ScriberRestartCollision-{}", uuid::Uuid::new_v4());
    let create_event = |name: &str| {
        let wide = wide_null(name);
        let handle = unsafe { CreateEventW(std::ptr::null(), 1, 0, wide.as_ptr()) };
        let last_error = unsafe { GetLastError() };
        assert!(!handle.is_null());
        assert_ne!(last_error, ERROR_ALREADY_EXISTS);
        unsafe { OwnedHandle::from_raw_handle(handle) }
    };
    // An event with the mutex's name forces ERROR_INVALID_HANDLE.
    let _collision = create_event(&name);
    let Err(error) = acquire_single_instance_guard(&name) else {
        panic!("the mutex name is already in use");
    };
    let expected = std::io::Error::from_raw_os_error(ERROR_INVALID_HANDLE as i32);
    assert_eq!(
        error,
        format!("single-instance mutex creation failed: {expected}")
    );
    let _fresh_event = create_event(&format!("{name}.RestartPending"));
}
