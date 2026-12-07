//! Runtime opt-out shared by shell diagnostics and managed-backend output.
//!
//! The gate covers the write itself. Once disabling returns, no admitted
//! writer can append later. Enabled writers rotate bounded files under the
//! same gate; disabling alone retains existing files without truncation.

use std::{
    collections::HashMap,
    env,
    fs::{self, OpenOptions},
    io::{self, Read, Write},
    path::{Path, PathBuf},
    sync::{Mutex, OnceLock},
    thread::{self, JoinHandle},
};

pub(crate) const ENABLED_ENV: &str = "SCRIBER_DIAGNOSTIC_LOGGING_ENABLED";
const MAX_LOG_BYTES: usize = 5 * 1024 * 1024;
const LOG_ARCHIVE_COUNT: usize = 3;

#[derive(Default)]
struct RotationFailure {
    notified: bool,
    dropped_bytes: u64,
    dropped_writes: u64,
    write_failures: u64,
    os_error: Option<i32>,
}

impl RotationFailure {
    fn marker(&self, recovered: bool) -> String {
        let outcome = if recovered { "recovered" } else { "blocked" };
        // Fixed fields and numeric counters only. Never echo a failed record,
        // path or OS exception; do not recurse through the diagnostic writer.
        format!(
            "\n{{\"event\":\"diagnostic.rotation.{outcome}\",\"level\":\"WARNING\",\"message\":\"Diagnostic log rotation {outcome}\",\"meta\":{{\"dropped_bytes\":{},\"dropped_writes\":{},\"write_failures\":{},\"os_error\":{}}}}}\n",
            self.dropped_bytes,
            self.dropped_writes,
            self.write_failures,
            self.os_error.unwrap_or(0)
        )
    }
}

struct DiagnosticState {
    enabled: bool,
    rotation_failures: HashMap<PathBuf, RotationFailure>,
}

struct DiagnosticGate(Mutex<DiagnosticState>);

impl DiagnosticGate {
    fn new(enabled: bool) -> Self {
        Self(Mutex::new(DiagnosticState {
            enabled,
            rotation_failures: HashMap::new(),
        }))
    }

    fn enabled(&self) -> bool {
        self.0
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .enabled
    }

    fn set_enabled(&self, enabled: bool) {
        self.0
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .enabled = enabled;
    }

    fn append(&self, path: &Path, bytes: &[u8]) -> io::Result<()> {
        self.append_with_limit(path, bytes, MAX_LOG_BYTES)
    }

    fn append_with_limit(&self, path: &Path, bytes: &[u8], max_bytes: usize) -> io::Result<()> {
        let mut state = self
            .0
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        if !state.enabled || bytes.is_empty() {
            return Ok(());
        }
        let max_bytes = max_bytes.max(1);
        let hard_limit = max_bytes.saturating_mul(2) as u64;
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        for (index, chunk) in bytes.chunks(max_bytes).enumerate() {
            let mut current_size = match fs::metadata(path) {
                Ok(metadata) => metadata.len(),
                Err(error) if error.kind() == io::ErrorKind::NotFound => 0,
                Err(error) => return Err(error),
            };
            if current_size > 0
                && current_size.saturating_add(chunk.len() as u64) > max_bytes as u64
            {
                // A viewer can deny delete sharing on either the active file
                // or the oldest archive. Keep recent evidence up to a hard
                // ceiling while it is locked, then count rejected writes.
                if let Err(error) = rotate_log(path) {
                    let failure = state.rotation_failures.entry(path.to_owned()).or_default();
                    failure.os_error = error.raw_os_error();
                    let marker = failure.marker(false);
                    if !failure.notified
                        && current_size
                            .saturating_add(marker.len() as u64)
                            .saturating_add(chunk.len() as u64)
                            <= hard_limit
                        && append_bytes(path, marker.as_bytes()).is_ok()
                    {
                        failure.notified = true;
                        current_size += marker.len() as u64;
                    }
                    if current_size.saturating_add(chunk.len() as u64) > hard_limit {
                        failure.dropped_bytes = failure
                            .dropped_bytes
                            .saturating_add((bytes.len() - index * max_bytes) as u64);
                        failure.dropped_writes = failure.dropped_writes.saturating_add(1);
                        return Err(error);
                    }
                    if let Err(error) = append_bytes(path, chunk) {
                        // write_all may have written a prefix, so only count
                        // the failed call instead of inventing a byte count.
                        failure.write_failures = failure.write_failures.saturating_add(1);
                        return Err(error);
                    }
                    continue;
                }
                current_size = 0;
            }
            if let Some(failure) = state.rotation_failures.get(path) {
                let marker = failure.marker(true);
                if current_size
                    .saturating_add(marker.len() as u64)
                    .saturating_add(chunk.len() as u64)
                    <= hard_limit
                    && append_bytes(path, marker.as_bytes()).is_ok()
                {
                    state.rotation_failures.remove(path);
                }
            }
            append_bytes(path, chunk)?;
        }
        Ok(())
    }
}

fn append_bytes(path: &Path, bytes: &[u8]) -> io::Result<()> {
    OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)?
        .write_all(bytes)
}

fn archive_path(path: &Path, index: usize) -> PathBuf {
    let mut extension = std::ffi::OsString::from(index.to_string());
    if let Some(original_extension) = path.extension() {
        extension.push(".");
        extension.push(original_extension);
    }
    // Keep the final suffix discoverable by debug logs and support bundles.
    path.with_extension(extension)
}

fn rotate_log(path: &Path) -> io::Result<()> {
    // Retain an oversized legacy file whole until normal archive eviction;
    // migrating to bounded logs must not truncate its existing history.
    let mut target = archive_path(path, 1);
    let mut oldest_modified = None;
    for index in 1..=LOG_ARCHIVE_COUNT {
        let archive = archive_path(path, index);
        let metadata = match fs::metadata(&archive) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {
                return fs::rename(path, archive);
            }
            Err(error) => return Err(error),
        };
        let modified = metadata.modified()?;
        if oldest_modified.is_none_or(|oldest| modified < oldest) {
            oldest_modified = Some(modified);
            target = archive;
        }
    }
    // Replace the oldest slot in the rename itself, without deleting it first.
    // std::fs::rename replaces existing files (MoveFileExW with
    // MOVEFILE_REPLACE_EXISTING on Windows). If a reader denies delete sharing
    // on the active file, the failed rename leaves every archive intact.
    fs::rename(path, target)
}

fn gate() -> &'static DiagnosticGate {
    static GATE: OnceLock<DiagnosticGate> = OnceLock::new();
    GATE.get_or_init(|| {
        let process_override = env::var(ENABLED_ENV).ok();
        let settings = fs::read_to_string(super::scriber_data_dir().join(".env")).ok();
        DiagnosticGate::new(startup_enabled(
            process_override.as_deref(),
            settings.as_deref(),
        ))
    })
}

fn startup_enabled(process_override: Option<&str>, settings: Option<&str>) -> bool {
    let persisted = settings.and_then(|text| {
        text.lines().rev().find_map(|line| {
            let (key, value) = line.trim().split_once('=')?;
            (key.trim() == ENABLED_ENV).then_some(value.trim())
        })
    });
    let value = process_override
        .or(persisted)
        .unwrap_or("1")
        .trim()
        .trim_matches(['\'', '"']);
    !matches!(
        value.to_ascii_lowercase().as_str(),
        "0" | "false" | "off" | "no"
    )
}

pub(crate) fn enabled() -> bool {
    gate().enabled()
}

pub(crate) fn set_enabled(enabled: bool) {
    gate().set_enabled(enabled);
}

pub(crate) fn append(path: &Path, bytes: &[u8]) {
    let _ = gate().append(path, bytes);
}

pub(crate) fn forward_backend_output(
    reader: impl Read + Send + 'static,
    path: PathBuf,
) -> io::Result<JoinHandle<()>> {
    // The child owns the pipe lifetime. Always drain it, including while
    // disabled, so logging preferences cannot block backend work on a full pipe.
    thread::Builder::new()
        .name("scriber-backend-output".to_string())
        .spawn(move || {
            drain_output(reader, |bytes| append(&path, bytes));
        })
}

fn drain_output(mut reader: impl Read, mut sink: impl FnMut(&[u8])) {
    let mut buffer = [0u8; 8192];
    loop {
        match reader.read(&mut buffer) {
            Ok(0) => break,
            Ok(count) => sink(&buffer[..count]),
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
}

#[cfg(test)]
mod tests {
    include!("tests/diagnostic_logging_test.rs");
}
