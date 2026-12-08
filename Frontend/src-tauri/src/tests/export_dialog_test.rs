use super::*;

#[test]
fn filename_is_safe_and_keeps_the_requested_format() {
    let english = ExportLocale::new(UiLocale::En);
    assert_eq!(
        sanitize_filename("Quarterly: planning?.PDF", "pdf", english),
        "Quarterly_ planning_.PDF"
    );
    assert_eq!(
        sanitize_filename("   ", "docx", english),
        "Meeting export.docx"
    );
    assert_eq!(sanitize_filename("CON.pdf", "pdf", english), "_CON.pdf");
    assert_eq!(
        sanitize_filename("conout$.pdf", "pdf", english),
        "_conout$.pdf"
    );
    assert_eq!(
        sanitize_filename("Lpt9.notes", "md", english),
        "_Lpt9.notes.md"
    );
}

#[test]
fn unicode_filename_limits_are_boundary_safe_and_preserve_extension() {
    let filename = sanitize_filename(
        &format!("{} report.pdf", "🪶".repeat(200)),
        "pdf",
        ExportLocale::new(UiLocale::En),
    );
    assert!(filename.ends_with(".pdf"));
    assert!(filename.len() <= MAX_FILENAME_UTF8_BYTES);
    assert!(filename.encode_utf16().count() <= MAX_FILENAME_UTF16_UNITS);
}

#[test]
fn unsupported_formats_are_rejected() {
    assert_eq!(normalize_extension(".PDF").unwrap(), "pdf");
    assert_eq!(normalize_extension(".OPUS").unwrap(), "opus");
    assert_eq!(normalize_extension(".ZIP").unwrap(), "zip");
    assert_eq!(
        normalize_extension("exe").unwrap_err(),
        ExportError::UnsupportedFormat
    );
}

#[test]
fn dialog_copy_and_fallback_filenames_follow_the_interface_locale() {
    let german = ExportLocale::new(UiLocale::De);
    let english = ExportLocale::new(UiLocale::En);

    assert_eq!(german.save_dialog_title(), "Meeting-Export speichern");
    assert_eq!(english.save_dialog_title(), "Save meeting export");
    assert_eq!(
        german.save_transcript_dialog_title(),
        "Transkript exportieren"
    );
    assert_eq!(english.save_transcript_dialog_title(), "Export transcript");
    assert_eq!(
        german.save_support_bundle_dialog_title(),
        "Supportpaket speichern"
    );
    assert_eq!(
        english.save_support_bundle_dialog_title(),
        "Save support bundle"
    );
    assert_eq!(
        german.save_audio_dialog_title(),
        "Komprimiertes Meeting-Audio speichern"
    );
    assert_eq!(german.filter_label("docx"), "Word-Dokument");
    assert_eq!(english.filter_label("docx"), "Word document");
    assert_eq!(sanitize_filename("", "pdf", german), "Meeting-Export.pdf");
    assert_eq!(
        sanitize_filename("", "opus", german),
        "Komprimiertes Meeting-Audio.opus"
    );
    assert_eq!(
        sanitize_filename("", "opus", english),
        "Compressed meeting audio.opus"
    );
}

#[test]
fn transcript_export_errors_do_not_claim_to_be_meeting_exports() {
    let german = ExportLocale::new(UiLocale::De);
    let english = ExportLocale::new(UiLocale::En);
    assert_eq!(
        german
            .buffered_error(ExportError::SaveFailed, BufferedExportSubject::Transcript)
            .message,
        "Scriber konnte den Transkript-Export nicht speichern. Versuche es erneut."
    );
    assert_eq!(
        english
            .buffered_error(ExportError::EmptyExport, BufferedExportSubject::Transcript)
            .message,
        "The transcript export was empty. Please try again."
    );
}

#[test]
fn native_export_errors_are_localized_and_do_not_leak_internal_details() {
    let german = ExportLocale::new(UiLocale::De);
    let english = ExportLocale::new(UiLocale::En);
    let errors = [
        ExportError::RegistryUnavailable,
        ExportError::SavedActionExpired,
        ExportError::UnsupportedFormat,
        ExportError::EmptyExport,
        ExportError::ExportTooLarge,
        ExportError::InvalidSaveLocation,
        ExportError::SaveFailed,
        ExportError::InvalidAudioAddress,
        ExportError::AudioPrepareFailed,
        ExportError::AudioReadFailed,
        ExportError::AudioNotReady,
        ExportError::AudioExportFailed,
        ExportError::AudioTooLarge,
        ExportError::AudioUnexpectedType,
        ExportError::AudioEmpty,
        ExportError::AudioSaveFailed,
        ExportError::AudioStopped,
        ExportError::SavedFileMissing,
        ExportError::OpenFailed,
        ExportError::RevealFailed,
        ExportError::ClipboardFailed,
    ];

    for error in errors {
        for localized in [german.error(error), english.error(error)] {
            assert_eq!(localized.code, error.code());
            assert!(localized.code.starts_with("meeting_export_"));
            let message = localized.message;
            assert!(!message.trim().is_empty());
            assert!(!message.contains("C:\\"));
            assert!(!message.contains("/Users/"));
            assert!(!message.contains("os error"));
            assert!(!message.contains("http://"));
            assert!(!message.contains("https://"));
        }
    }
    assert_eq!(
        german.error(ExportError::OpenFailed).message,
        "Scriber konnte die gespeicherte Datei nicht öffnen."
    );
    assert_eq!(
        english.error(ExportError::RevealFailed).message,
        "Scriber could not open the folder."
    );
}

#[test]
fn meeting_audio_export_ids_are_strictly_scoped() {
    assert!(valid_meeting_export_id("meeting_123-abc"));
    assert!(!valid_meeting_export_id(""));
    assert!(!valid_meeting_export_id("../meeting"));
    assert!(!valid_meeting_export_id(&"a".repeat(129)));
}

#[test]
fn selected_path_is_forced_to_the_requested_extension() {
    assert_eq!(
        ensure_extension(PathBuf::from("meeting.exe"), "pdf"),
        PathBuf::from("meeting.pdf")
    );
    assert_eq!(
        ensure_extension(PathBuf::from("meeting.PDF"), "pdf"),
        PathBuf::from("meeting.PDF")
    );
}

#[cfg(windows)]
#[test]
fn windows_file_clipboard_payload_is_a_wide_double_null_terminated_drop_list() {
    let path = PathBuf::from(r"C:\Temp\scriber-support.zip");
    let payload = windows_file_drop_payload(&path);
    assert_eq!(&payload[0..4], &20_u32.to_le_bytes());
    assert_eq!(&payload[16..20], &1_i32.to_le_bytes());
    assert_eq!(&payload[payload.len() - 4..], &[0, 0, 0, 0]);
    let wide: Vec<u16> = payload[20..]
        .chunks_exact(2)
        .map(|unit| u16::from_le_bytes([unit[0], unit[1]]))
        .take_while(|unit| *unit != 0)
        .collect();
    assert_eq!(String::from_utf16(&wide).unwrap(), path.to_string_lossy());
}

#[test]
fn atomic_writer_replaces_an_existing_export() {
    let root = std::env::temp_dir().join(format!(
        "scriber-export-dialog-test-{}",
        Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&root).unwrap();
    let destination = root.join("meeting.md");
    std::fs::write(&destination, b"old").unwrap();
    write_export_atomically(&destination, b"new").unwrap();
    assert_eq!(std::fs::read(&destination).unwrap(), b"new");
    assert!(root.read_dir().unwrap().all(|entry| !entry
        .unwrap()
        .file_name()
        .to_string_lossy()
        .contains(".tmp")));
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn atomic_writer_keeps_existing_destination_when_replace_fails() {
    let root = std::env::temp_dir().join(format!(
        "scriber-export-dialog-failure-test-{}",
        Uuid::new_v4().simple()
    ));
    let destination = root.join("occupied.md");
    std::fs::create_dir_all(&destination).unwrap();

    assert!(write_export_atomically(&destination, b"new").is_err());
    assert!(destination.is_dir());
    assert!(root.read_dir().unwrap().all(|entry| !entry
        .unwrap()
        .file_name()
        .to_string_lossy()
        .contains(".tmp")));
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn streamed_audio_writer_is_atomic_and_bounded() {
    let root = std::env::temp_dir().join(format!(
        "scriber-streamed-audio-export-test-{}",
        Uuid::new_v4().simple()
    ));
    std::fs::create_dir_all(&root).unwrap();
    let destination = root.join("meeting.opus");
    let mut source = io::Cursor::new(b"OggS-opus-audio".to_vec());
    assert_eq!(
        write_export_stream_atomically(&destination, &mut source, 64).unwrap(),
        15
    );
    assert_eq!(std::fs::read(&destination).unwrap(), b"OggS-opus-audio");

    let mut oversized = io::Cursor::new(vec![1u8; 9]);
    assert!(write_export_stream_atomically(&destination, &mut oversized, 8).is_err());
    assert_eq!(std::fs::read(&destination).unwrap(), b"OggS-opus-audio");
    assert!(root.read_dir().unwrap().all(|entry| !entry
        .unwrap()
        .file_name()
        .to_string_lossy()
        .contains(".tmp")));
    std::fs::remove_dir_all(root).unwrap();
}

#[test]
fn registry_expires_old_actions() {
    let registry = MeetingExportRegistry::default();
    let mut first = String::new();
    for index in 0..=MAX_RECENT_EXPORTS {
        let token = registry
            .remember(PathBuf::from(format!("meeting-{index}.pdf")))
            .unwrap();
        if index == 0 {
            first = token;
        }
    }
    assert!(registry.resolve(&first).is_err());
}
