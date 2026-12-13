use std::{env, path::PathBuf};

fn main() {
    println!("cargo:rerun-if-changed=windows-test-manifest.xml");
    if env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows")
        || env::var("CARGO_CFG_TARGET_ENV").as_deref() != Ok("msvc")
    {
        return;
    }

    // The test executable links Tauri's native menu code independently of
    // scriber-desktop. Without Common Controls v6, Windows fails to load it
    // before the test harness starts (STATUS_ENTRYPOINT_NOT_FOUND).
    // Link arguments stay in this rlib-only package, whose only executable
    // is its own test harness. The desktop app gets its manifest from Tauri.
    let manifest = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("windows-test-manifest.xml");
    println!("cargo:rustc-link-arg=/MANIFEST:EMBED");
    println!("cargo:rustc-link-arg=/MANIFESTINPUT:{}", manifest.display());
}
