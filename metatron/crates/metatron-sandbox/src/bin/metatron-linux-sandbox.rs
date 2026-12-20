//! Standalone Linux sandbox helper (the `metatron` CLI embeds the same entry point behind the
//! hidden `__metatron-linux-sandbox` argv[1]). Applies Landlock + seccomp, then execs the tool.

#[cfg(target_os = "linux")]
fn main() {
    let argv: Vec<std::ffi::OsString> = std::env::args_os().skip(1).collect();
    metatron_sandbox::linux::helper_main(&argv);
}

#[cfg(not(target_os = "linux"))]
fn main() {
    eprintln!("metatron-linux-sandbox only runs on Linux");
    std::process::exit(126);
}
