//! Public test vector from tauri-plugin-updater 2.14.0, offline_tests.
//! The four bytes b"test" were signed with a disposable key and --app-version 2.0.0.
pub const VERSION: &str = "2.0.0";
pub const PUBLIC_KEY_TEXT: &str = concat!(
    "untrusted comment: minisign public key: A49EF4746FA6E6D7\n",
    "RWTX5qZvdPSepDGWg2bz8n6ArQnBMwgQK1geVosorcbLzcunD+KJ+cYe",
);
pub const SIGNATURE: &str = concat!(
    "untrusted comment: signature from tauri secret key\n",
    "RUTX5qZvdPSepPF2zsjvP/L/TQtBLRnWRvaq+4omK1UEugtQp/USrGiI1v762sDy3id3aor7bRC9ETyeot6lMHHrWoZ5hjUM1Qc=\n",
    "trusted comment: timestamp:1791649051\tfile:payload\tversion:2.0.0\n",
    "DDq2CLOEl5cQmC2eJRHlnZPVViOZsu1CjpPKQoei4A/XBfkDqGO0B+QMrcrHgEQ5qV3mne75tdFWhJpqUXh9AA==",
);
