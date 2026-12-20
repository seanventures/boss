//! OS-level sandboxing wrappers for local Metatron tools (`MT-3`):
//! - macOS: Seatbelt (`sandbox-exec -p <SBPL>`)
//! - Linux: Bubblewrap (`bwrap --unshare-all --ro-bind ... --bind <scratch>`) running the
//!   Metatron sandbox helper, which adds Landlock (filesystem) and a seccomp filter (network and
//!   dangerous syscalls) before it execs the tool; see [`linux`].
//! - Fail-closed fallback: returns `SandboxError::Unavailable` so the orchestrator
//!   prompts the human instead of silently running unsandboxed. On Linux that covers a missing
//!   `bwrap` and a missing helper; a kernel without Landlock makes the helper refuse (exit 126).

use std::collections::BTreeSet;
use std::path::{Path, PathBuf};
use std::sync::OnceLock;

use thiserror::Error;

#[cfg(target_os = "linux")]
pub mod linux;

pub const SEATBELT_BINARY: &str = "/usr/bin/sandbox-exec";

/// argv[1] that turns a Metatron binary into the Linux sandbox helper.
pub const HELPER_ARG: &str = "__metatron-linux-sandbox";

/// Env override for the Linux helper binary (tests and unusual installs).
pub const HELPER_ENV: &str = "METATRON_LINUX_SANDBOX_HELPER";

/// System runtime paths a sandboxed tool may read and execute on Linux (bind-mounted read-only by
/// bubblewrap and granted read+execute by Landlock).
pub const LINUX_SYSTEM_READ_PATHS: &[&str] =
    &["/usr", "/bin", "/lib", "/lib64", "/etc/ld.so.cache"];

static REGISTERED_HELPER: OnceLock<PathBuf> = OnceLock::new();

/// Called first thing in a Metatron binary's `main`: when argv[1] is [`HELPER_ARG`], this
/// process is the Linux sandbox helper, so it applies Landlock + seccomp and execs the tool (it
/// never returns). Otherwise it registers the running executable as the helper for
/// [`wrap_command`] and returns.
pub fn dispatch_helper_or_register() {
    #[cfg(target_os = "linux")]
    {
        let argv: Vec<std::ffi::OsString> = std::env::args_os().collect();
        if argv.get(1).is_some_and(|a| a.as_os_str() == HELPER_ARG) {
            linux::helper_main(&argv[1..]);
        }
        if let Ok(exe) = std::env::current_exe() {
            let _ = REGISTERED_HELPER.set(exe);
        }
    }
}

/// The Linux helper to run inside bubblewrap: `$METATRON_LINUX_SANDBOX_HELPER`, else the
/// executable registered by [`dispatch_helper_or_register`], else `metatron-linux-sandbox` next
/// to the running executable (or, for a cargo test binary in `deps/`, the one cargo built beside
/// it). `None` means sandboxing is unavailable (fail closed).
pub fn linux_helper_path() -> Option<PathBuf> {
    #[cfg(target_os = "linux")]
    {
        resolve_helper(
            std::env::var_os(HELPER_ENV).map(PathBuf::from),
            REGISTERED_HELPER.get().cloned(),
            std::env::current_exe().ok(),
        )
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = &REGISTERED_HELPER;
        None
    }
}

#[cfg(target_os = "linux")]
fn resolve_helper(
    env_override: Option<PathBuf>,
    registered: Option<PathBuf>,
    exe: Option<PathBuf>,
) -> Option<PathBuf> {
    if let Some(p) = env_override {
        return linux::is_executable(&p).then_some(p);
    }
    if registered.is_some() {
        return registered;
    }
    let exe = exe?;
    let sibling = exe.with_file_name("metatron-linux-sandbox");
    if linux::is_executable(&sibling) {
        return Some(sibling);
    }
    // A cargo test binary lives in `target/<profile>/deps/`; the helper bin is one level up.
    let dir = exe.parent()?;
    if dir.file_name()? != "deps" {
        return None;
    }
    let built = dir.parent()?.join("metatron-linux-sandbox");
    linux::is_executable(&built).then_some(built)
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SandboxBackend {
    Seatbelt,
    Bubblewrap,
    Unavailable,
}

impl SandboxBackend {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Seatbelt => "macos-seatbelt",
            Self::Bubblewrap => "linux-bwrap",
            Self::Unavailable => "unavailable",
        }
    }
}

#[derive(Debug, Clone)]
pub struct SandboxPolicy {
    pub allowed_read_roots: Vec<PathBuf>,
    pub writable_scratch_dir: PathBuf,
    pub network_allowed: bool,
}

#[derive(Debug, Clone)]
pub struct SandboxedCommand {
    pub backend: SandboxBackend,
    pub program: String,
    pub args: Vec<String>,
    pub profile_text: Option<String>,
}

#[derive(Debug, Error)]
pub enum SandboxError {
    #[error(
        "no OS sandbox backend is available on this machine (fallback to human prompt required)"
    )]
    Unavailable,
    #[error("invalid sandbox policy: {0}")]
    InvalidPolicy(String),
}

/// Detect the available OS sandbox backend on the current host.
pub fn detect_backend() -> SandboxBackend {
    #[cfg(target_os = "macos")]
    {
        if Path::new(SEATBELT_BINARY).is_file() {
            return SandboxBackend::Seatbelt;
        }
        SandboxBackend::Unavailable
    }
    #[cfg(target_os = "linux")]
    {
        if find_in_path("bwrap").is_some() && linux_helper_path().is_some() {
            return SandboxBackend::Bubblewrap;
        }
        SandboxBackend::Unavailable
    }
    #[cfg(not(any(target_os = "macos", target_os = "linux")))]
    {
        SandboxBackend::Unavailable
    }
}

#[cfg(target_os = "linux")]
fn find_in_path(bin: &str) -> Option<PathBuf> {
    let path_var = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path_var) {
        let candidate = dir.join(bin);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

/// Wrap `program` + `args` in the active OS sandbox according to `policy`.
/// Fails closed with `SandboxError::Unavailable` if no backend exists.
pub fn wrap_command(
    policy: &SandboxPolicy,
    program: &str,
    args: &[String],
    cwd: &Path,
) -> Result<SandboxedCommand, SandboxError> {
    match detect_backend() {
        SandboxBackend::Seatbelt => wrap_seatbelt(policy, program, args),
        SandboxBackend::Bubblewrap => wrap_bwrap(policy, program, args, cwd),
        SandboxBackend::Unavailable => Err(SandboxError::Unavailable),
    }
}

/// Build a macOS Seatbelt SBPL profile and `sandbox-exec` command invocation.
pub fn build_seatbelt_profile(policy: &SandboxPolicy) -> Result<String, SandboxError> {
    if policy.writable_scratch_dir.as_os_str().is_empty() {
        return Err(SandboxError::InvalidPolicy(
            "writable_scratch_dir is required".to_string(),
        ));
    }

    let mut read_roots = BTreeSet::new();
    for root in &policy.allowed_read_roots {
        read_roots.insert(canonical_or_original(root));
    }
    let scratch = canonical_or_original(&policy.writable_scratch_dir);
    read_roots.insert(scratch.clone());

    let mut sbpl = String::new();
    sbpl.push_str("(version 1)\n");
    sbpl.push_str("(deny default)\n");
    sbpl.push_str("(allow process-exec process-fork)\n");
    sbpl.push_str("(allow process-info* (target self))\n");
    sbpl.push_str("(allow signal (target self))\n");
    sbpl.push_str("(allow sysctl-read)\n");
    sbpl.push_str("(allow mach-lookup)\n");
    sbpl.push_str("(allow file-read-metadata)\n");
    sbpl.push_str("(allow file-read* (literal \"/\"))\n");
    sbpl.push_str(
        "(allow file-map-executable (subpath \"/System\") (subpath \"/usr/lib\") (subpath \"/bin\") (subpath \"/usr/bin\") (subpath \"/usr/libexec\") (subpath \"/opt/homebrew\") (subpath \"/usr/local/Cellar\") (subpath \"/Library/Frameworks/Python.framework\") (subpath \"/Library/Developer/CommandLineTools\"))\n",
    );

    // Minimal system runtime paths needed to execute `/bin/*`, `/usr/bin/*`, dynamic libs.
    for sys_path in [
        "/bin",
        "/usr/bin",
        "/usr/lib",
        "/usr/libexec",
        "/usr/share",
        "/System",
        "/Library/Preferences",
        "/private/var/db",
        "/dev/null",
        "/dev/zero",
        "/dev/urandom",
        "/dev/random",
        "/dev/tty",
        "/dev/dtracehelper",
    ] {
        sbpl.push_str(&format!(
            "(allow file-read* (subpath \"{}\"))\n",
            escape_sbpl(sys_path)
        ));
    }

    for root in &read_roots {
        sbpl.push_str(&format!(
            "(allow file-read* (subpath \"{}\"))\n",
            escape_sbpl(&root.to_string_lossy())
        ));
    }

    // Writable strictly to scratch dir and /dev/null.
    sbpl.push_str(&format!(
        "(allow file-write* (subpath \"{}\"))\n",
        escape_sbpl(&scratch.to_string_lossy())
    ));
    sbpl.push_str("(allow file-write* (literal \"/dev/null\"))\n");
    sbpl.push_str("(allow file-write* (literal \"/dev/tty\"))\n");

    if policy.network_allowed {
        sbpl.push_str("(allow network-outbound)\n");
        sbpl.push_str("(allow network-inbound)\n");
    } else {
        sbpl.push_str("(deny network*)\n");
    }

    Ok(sbpl)
}

pub fn wrap_seatbelt(
    policy: &SandboxPolicy,
    program: &str,
    args: &[String],
) -> Result<SandboxedCommand, SandboxError> {
    let profile = build_seatbelt_profile(policy)?;
    let mut wrapped_args = Vec::with_capacity(args.len() + 3);
    wrapped_args.push("-p".to_string());
    wrapped_args.push(profile.clone());
    wrapped_args.push(program.to_string());
    wrapped_args.extend(args.iter().cloned());
    Ok(SandboxedCommand {
        backend: SandboxBackend::Seatbelt,
        program: SEATBELT_BINARY.to_string(),
        args: wrapped_args,
        profile_text: Some(profile),
    })
}

/// Build a Linux Bubblewrap (`bwrap`) command invocation with read-only binds,
/// per-session writable scratch dir, and network namespace isolation by default. Inside, the
/// helper (see [`linux_helper_path`]) applies Landlock + seccomp before exec. Fails closed with
/// `Unavailable` when no helper can be found.
pub fn wrap_bwrap(
    policy: &SandboxPolicy,
    program: &str,
    args: &[String],
    cwd: &Path,
) -> Result<SandboxedCommand, SandboxError> {
    let helper = linux_helper_path().ok_or(SandboxError::Unavailable)?;
    wrap_bwrap_with_helper(policy, &helper, program, args, cwd)
}

/// [`wrap_bwrap`] with an explicit helper binary.
pub fn wrap_bwrap_with_helper(
    policy: &SandboxPolicy,
    helper: &Path,
    program: &str,
    args: &[String],
    cwd: &Path,
) -> Result<SandboxedCommand, SandboxError> {
    if policy.writable_scratch_dir.as_os_str().is_empty() {
        return Err(SandboxError::InvalidPolicy(
            "writable_scratch_dir is required".to_string(),
        ));
    }
    let mut bwrap_args = vec![
        "--unshare-all".to_string(),
        "--die-with-parent".to_string(),
        "--new-session".to_string(),
    ];
    if policy.network_allowed {
        bwrap_args.push("--share-net".to_string());
    }
    for sys_dir in LINUX_SYSTEM_READ_PATHS {
        if Path::new(sys_dir).exists() {
            bwrap_args.push("--ro-bind".to_string());
            bwrap_args.push(sys_dir.to_string());
            bwrap_args.push(sys_dir.to_string());
        }
    }
    bwrap_args.extend([
        "--dev".to_string(),
        "/dev".to_string(),
        "--proc".to_string(),
        "/proc".to_string(),
        "--tmpfs".to_string(),
        "/tmp".to_string(),
    ]);

    for root in &policy.allowed_read_roots {
        let s = root.to_string_lossy().into_owned();
        bwrap_args.push("--ro-bind".to_string());
        bwrap_args.push(s.clone());
        bwrap_args.push(s);
    }

    let scratch_s = policy.writable_scratch_dir.to_string_lossy().into_owned();
    bwrap_args.push("--bind".to_string());
    bwrap_args.push(scratch_s.clone());
    bwrap_args.push(scratch_s);

    let helper_s = helper.to_string_lossy().into_owned();
    bwrap_args.push("--ro-bind".to_string());
    bwrap_args.push(helper_s.clone());
    bwrap_args.push(helper_s.clone());
    bwrap_args.push("--setenv".to_string());
    bwrap_args.push("TMPDIR".to_string());
    bwrap_args.push(policy.writable_scratch_dir.to_string_lossy().into_owned());

    bwrap_args.push("--chdir".to_string());
    bwrap_args.push(cwd.to_string_lossy().into_owned());
    bwrap_args.push("--".to_string());
    bwrap_args.push(helper_s);
    bwrap_args.extend(helper_args(policy, program, args));

    Ok(SandboxedCommand {
        backend: SandboxBackend::Bubblewrap,
        program: "bwrap".to_string(),
        args: bwrap_args,
        profile_text: None,
    })
}

/// Arguments for the Linux helper: `__metatron-linux-sandbox (--ro P)* --rw S [--net] -- prog args`.
pub fn helper_args(policy: &SandboxPolicy, program: &str, args: &[String]) -> Vec<String> {
    let mut out = vec![HELPER_ARG.to_string()];
    for root in &policy.allowed_read_roots {
        out.push("--ro".to_string());
        out.push(root.to_string_lossy().into_owned());
    }
    out.push("--rw".to_string());
    out.push(policy.writable_scratch_dir.to_string_lossy().into_owned());
    if policy.network_allowed {
        out.push("--net".to_string());
    }
    out.push("--".to_string());
    out.push(program.to_string());
    out.extend(args.iter().cloned());
    out
}

/// Heuristic to detect whether a failed sandboxed command was blocked by the OS sandbox
/// (triggering the Codex orchestrator's fresh-decision escalation flow).
pub fn looks_like_sandbox_denial(exit_code: i32, output: &str) -> bool {
    if exit_code == 0 {
        return false;
    }
    let lower = output.to_ascii_lowercase();
    // bubblewrap failing to build the sandbox (user namespaces off, AppArmor, mounts) prints
    // `bwrap: …`; the Linux helper refusing (no Landlock) prints `metatron sandbox: …` and exits
    // 126. Both are the sandbox failing closed, so they escalate like a denial.
    lower.contains("bwrap:")
        || lower.contains("metatron sandbox:")
        || lower.contains("operation not permitted")
        || lower.contains("permission denied")
        || lower.contains("read-only file system")
        || lower.contains("sandbox")
}

fn canonical_or_original(p: &Path) -> PathBuf {
    std::fs::canonicalize(p).unwrap_or_else(|_| p.to_path_buf())
}

fn escape_sbpl(s: &str) -> String {
    s.replace('\\', "\\\\").replace('"', "\\\"")
}

#[cfg(test)]
mod tests {
    use super::*;
    #[cfg(target_os = "macos")]
    use std::process::Command;
    #[cfg(target_os = "macos")]
    use tempfile::TempDir;

    #[test]
    fn bwrap_command_enforces_unshare_ro_bind_and_scratch() {
        let policy = SandboxPolicy {
            allowed_read_roots: vec![PathBuf::from("/opt/evidence")],
            writable_scratch_dir: PathBuf::from("/tmp/metatron-scratch"),
            network_allowed: false,
        };
        let cmd = wrap_bwrap_with_helper(
            &policy,
            Path::new("/opt/metatron/bin/metatron"),
            "/usr/bin/env",
            &["ls".to_string()],
            Path::new("/tmp/metatron-scratch"),
        )
        .expect("bwrap");
        assert_eq!(cmd.backend, SandboxBackend::Bubblewrap);
        assert!(cmd.args.contains(&"--unshare-all".to_string()));
        assert!(!cmd.args.contains(&"--share-net".to_string()));
        assert!(cmd.args.windows(3).any(|w| {
            w[0] == "--ro-bind" && w[1] == "/opt/evidence" && w[2] == "/opt/evidence"
        }));
        assert!(cmd.args.windows(3).any(|w| {
            w[0] == "--bind" && w[1] == "/tmp/metatron-scratch" && w[2] == "/tmp/metatron-scratch"
        }));
        // bwrap runs the helper (Landlock + seccomp), which then execs the tool.
        let dashdash = cmd.args.iter().position(|a| a == "--").expect("--");
        assert_eq!(
            &cmd.args[dashdash + 1..],
            &[
                "/opt/metatron/bin/metatron",
                HELPER_ARG,
                "--ro",
                "/opt/evidence",
                "--rw",
                "/tmp/metatron-scratch",
                "--",
                "/usr/bin/env",
                "ls"
            ]
        );
    }

    #[test]
    fn sandbox_setup_failures_count_as_denials() {
        assert!(looks_like_sandbox_denial(
            1,
            "bwrap: No permissions to create a new namespace, likely because the kernel does not allow non-privileged user namespaces."
        ));
        assert!(looks_like_sandbox_denial(
            126,
            "metatron sandbox: refusing to run the command unsandboxed: this kernel does not enforce Landlock"
        ));
        assert!(!looks_like_sandbox_denial(0, "bwrap: fine"));
        assert!(!looks_like_sandbox_denial(1, "grep: no match"));
    }

    #[test]
    fn helper_args_carry_network_permission_only_when_allowed() {
        let mut policy = SandboxPolicy {
            allowed_read_roots: vec![],
            writable_scratch_dir: PathBuf::from("/s"),
            network_allowed: false,
        };
        assert!(!helper_args(&policy, "x", &[]).contains(&"--net".to_string()));
        policy.network_allowed = true;
        assert!(helper_args(&policy, "x", &[]).contains(&"--net".to_string()));
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn linux_helper_resolution_fails_closed() {
        use std::os::unix::fs::PermissionsExt;
        let tmp = tempfile::TempDir::new().expect("tmp");
        let missing = tmp.path().join("nope");
        // An env override that is not executable is never replaced by a fallback.
        assert_eq!(resolve_helper(Some(missing), None, None), None);
        // Nothing registered, no sibling, not in a deps dir: unavailable.
        assert_eq!(
            resolve_helper(None, None, Some(tmp.path().join("app"))),
            None
        );
        // A cargo test binary in target/debug/deps finds target/debug/metatron-linux-sandbox.
        let deps = tmp.path().join("debug").join("deps");
        std::fs::create_dir_all(&deps).expect("mkdir");
        let built = tmp.path().join("debug").join("metatron-linux-sandbox");
        std::fs::write(&built, "#!/bin/sh\n").expect("write");
        std::fs::set_permissions(&built, std::fs::Permissions::from_mode(0o755)).expect("chmod");
        assert_eq!(
            resolve_helper(None, None, Some(deps.join("metatron_core-abc"))),
            Some(built.clone())
        );
        // Without the execute bit it does not count.
        std::fs::set_permissions(&built, std::fs::Permissions::from_mode(0o644)).expect("chmod");
        assert_eq!(
            resolve_helper(None, None, Some(deps.join("metatron_core-abc"))),
            None
        );
        // And with no helper at all, wrapping fails closed.
        let policy = SandboxPolicy {
            allowed_read_roots: vec![],
            writable_scratch_dir: PathBuf::from("/tmp"),
            network_allowed: false,
        };
        if linux_helper_path().is_none() {
            assert!(matches!(
                wrap_bwrap(&policy, "true", &[], Path::new("/tmp")),
                Err(SandboxError::Unavailable)
            ));
        }
    }

    #[cfg(target_os = "macos")]
    #[test]
    fn macos_seatbelt_blocks_reads_outside_allowed_roots_and_writes_outside_scratch() {
        if !Path::new(SEATBELT_BINARY).is_file() {
            return;
        }
        let allowed_dir = TempDir::new().expect("allowed");
        let scratch_dir = TempDir::new().expect("scratch");
        let forbidden_dir = TempDir::new().expect("forbidden");

        let allowed_file = allowed_dir.path().join("evidence.txt");
        let secret_file = forbidden_dir.path().join("secret.txt");
        let escaped_write = forbidden_dir.path().join("pwned.txt");
        let scratch_write = scratch_dir.path().join("ok.txt");

        std::fs::write(&allowed_file, "visible-evidence").expect("write allowed");
        std::fs::write(&secret_file, "top-secret-outside-root").expect("write secret");

        let policy = SandboxPolicy {
            allowed_read_roots: vec![allowed_dir.path().to_path_buf()],
            writable_scratch_dir: scratch_dir.path().to_path_buf(),
            network_allowed: false,
        };

        // 1. Reading inside allowed root MUST succeed.
        let ok_read = wrap_seatbelt(
            &policy,
            "/bin/cat",
            &[allowed_file.to_string_lossy().into_owned()],
        )
        .expect("wrap");
        let out = Command::new(&ok_read.program)
            .args(&ok_read.args)
            .output()
            .expect("exec");
        assert!(
            out.status.success(),
            "allowed read failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert_eq!(String::from_utf8_lossy(&out.stdout), "visible-evidence");

        // 2. Reading outside allowed roots MUST FAIL (sandbox escape blocked).
        let blocked_read = wrap_seatbelt(
            &policy,
            "/bin/cat",
            &[secret_file.to_string_lossy().into_owned()],
        )
        .expect("wrap");
        let out = Command::new(&blocked_read.program)
            .args(&blocked_read.args)
            .output()
            .expect("exec");
        assert!(
            !out.status.success(),
            "sandbox failed to block read outside allowed roots!"
        );
        assert!(!String::from_utf8_lossy(&out.stdout).contains("top-secret-outside-root"));
        assert!(looks_like_sandbox_denial(
            out.status.code().unwrap_or(1),
            &String::from_utf8_lossy(&out.stderr)
        ));

        // 3. Writing outside scratch dir MUST FAIL.
        let blocked_write = wrap_seatbelt(
            &policy,
            "/bin/sh",
            &[
                "-c".to_string(),
                format!("echo bad > '{}'", escaped_write.display()),
            ],
        )
        .expect("wrap");
        let out = Command::new(&blocked_write.program)
            .args(&blocked_write.args)
            .output()
            .expect("exec");
        assert!(
            !out.status.success(),
            "sandbox failed to block write outside scratch dir!"
        );
        assert!(!escaped_write.exists());

        // 4. Writing inside scratch dir MUST SUCCEED.
        let ok_write = wrap_seatbelt(
            &policy,
            "/bin/sh",
            &[
                "-c".to_string(),
                format!("echo good > '{}'", scratch_write.display()),
            ],
        )
        .expect("wrap");
        let out = Command::new(&ok_write.program)
            .args(&ok_write.args)
            .output()
            .expect("exec");
        assert!(
            out.status.success(),
            "scratch write failed: {}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert_eq!(
            std::fs::read_to_string(&scratch_write)
                .expect("read scratch")
                .trim(),
            "good"
        );
    }
}
