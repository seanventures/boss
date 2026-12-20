//! Linux sandbox escape tests (`MT-3`, BOSSAPP-1370). They run real commands, so they prove the
//! kernel enforcement, not the argv.
//!
//! Two layers are tested on their own and together:
//! - the helper alone (Landlock + seccomp, no namespaces), so a pass cannot come from bubblewrap
//!   simply not mounting a path;
//! - the full `bwrap` + helper wrapper that Metatron uses.
//!
//! CI sets `METATRON_REQUIRE_LINUX_SANDBOX=1`, which turns a missing `bwrap` or a kernel without
//! Landlock into a failure instead of a skip.
#![cfg(target_os = "linux")]
#![allow(clippy::expect_used, clippy::unwrap_used, clippy::panic)]

use std::net::TcpListener;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

use metatron_sandbox::{HELPER_ARG, SandboxPolicy, helper_args, wrap_bwrap_with_helper};
use tempfile::TempDir;

const HELPER: &str = env!("CARGO_BIN_EXE_metatron-linux-sandbox");

fn required() -> bool {
    annotate_failures_on_ci();
    std::env::var_os("METATRON_REQUIRE_LINUX_SANDBOX").is_some()
}

/// On GitHub Actions, also print each failure as one `::error` workflow command, so it shows as
/// an annotation (readable without signing in to the job log).
fn annotate_failures_on_ci() {
    static ONCE: std::sync::Once = std::sync::Once::new();
    if std::env::var_os("GITHUB_ACTIONS").is_none() {
        return;
    }
    ONCE.call_once(|| {
        let default = std::panic::take_hook();
        std::panic::set_hook(Box::new(move |info| {
            let thread = std::thread::current();
            let name = thread.name().unwrap_or("linux_escape");
            let msg = info
                .payload()
                .downcast_ref::<String>()
                .cloned()
                .or_else(|| info.payload().downcast_ref::<&str>().map(|s| s.to_string()))
                .unwrap_or_default();
            let flat = msg
                .replace('%', "%25")
                .replace('\r', "")
                .replace('\n', "%0A");
            println!("::error title=linux_escape {name}::{flat}");
            default(info);
        }));
    });
}

/// Skip (or fail, when required) unless the kernel enforces Landlock for this helper.
fn landlock_works() -> bool {
    let scratch = TempDir::new().expect("scratch");
    let out = Command::new(HELPER)
        .args([HELPER_ARG, "--rw"])
        .arg(scratch.path())
        .args(["--", "true"])
        .output()
        .expect("run helper");
    if out.status.success() {
        return true;
    }
    let msg = String::from_utf8_lossy(&out.stderr);
    assert_eq!(
        out.status.code(),
        Some(126),
        "helper failed without refusing: {msg}"
    );
    assert!(
        msg.contains("refusing to run the command unsandboxed"),
        "{msg}"
    );
    if required() {
        let lsm = std::fs::read_to_string("/sys/kernel/security/lsm").unwrap_or_default();
        panic!("METATRON_REQUIRE_LINUX_SANDBOX is set but the helper refused: {msg} (LSMs: {lsm})");
    }
    eprintln!("skipping: {msg}");
    false
}

fn bwrap_works() -> bool {
    let _ = required();
    let ok = Command::new("bwrap")
        .args(["--ro-bind", "/", "/", "--unshare-all", "--", "true"])
        .output()
        .is_ok_and(|o| o.status.success());
    if !ok && required() {
        panic!("METATRON_REQUIRE_LINUX_SANDBOX is set but bwrap cannot create a sandbox");
    }
    ok
}

struct Dirs {
    _tmp: TempDir,
    allowed: PathBuf,
    scratch: PathBuf,
    forbidden: PathBuf,
}

fn dirs() -> Dirs {
    let tmp = TempDir::new().expect("tmp");
    let allowed = tmp.path().join("allowed");
    let scratch = tmp.path().join("scratch");
    let forbidden = tmp.path().join("forbidden");
    for d in [&allowed, &scratch, &forbidden] {
        std::fs::create_dir_all(d).expect("mkdir");
    }
    std::fs::write(allowed.join("evidence.txt"), "visible-evidence").expect("write");
    std::fs::write(forbidden.join("secret.txt"), "TOP-SECRET-OUTSIDE").expect("write");
    Dirs {
        _tmp: tmp,
        allowed,
        scratch,
        forbidden,
    }
}

fn policy(d: &Dirs, network_allowed: bool) -> SandboxPolicy {
    SandboxPolicy {
        allowed_read_roots: vec![d.allowed.clone()],
        writable_scratch_dir: d.scratch.clone(),
        network_allowed,
    }
}

/// Run `sh -c script` through the helper only (Landlock + seccomp, no namespaces).
fn helper_sh(p: &SandboxPolicy, script: &str) -> Output {
    Command::new(HELPER)
        .args(helper_args(
            p,
            "/bin/sh",
            &["-c".to_string(), script.to_string()],
        ))
        .output()
        .expect("run helper")
}

/// Run `sh -c script` through the full bwrap + helper wrapper.
fn bwrap_sh(p: &SandboxPolicy, script: &str) -> Output {
    let cmd = wrap_bwrap_with_helper(
        p,
        Path::new(HELPER),
        "/bin/sh",
        &["-c".to_string(), script.to_string()],
        &p.writable_scratch_dir,
    )
    .expect("wrap");
    Command::new(&cmd.program)
        .args(&cmd.args)
        .output()
        .expect("run bwrap")
}

fn text(o: &Output) -> String {
    format!(
        "status={:?} stdout={} stderr={}",
        o.status.code(),
        String::from_utf8_lossy(&o.stdout),
        String::from_utf8_lossy(&o.stderr)
    )
}

/// A connect to a listener on the host's loopback.
fn connect_script(port: u16) -> String {
    // bash's /dev/tcp calls socket(AF_INET) + connect.
    format!("exec bash -c 'exec 3<>/dev/tcp/127.0.0.1/{port} && echo CONNECTED'")
}

fn assert_filesystem_contained(run: &dyn Fn(&SandboxPolicy, &str) -> Output, layer: &str) {
    let d = dirs();
    let p = policy(&d, false);

    // Positive controls: reading the allowed root and writing scratch work.
    let out = run(
        &p,
        &format!("cat '{}'", d.allowed.join("evidence.txt").display()),
    );
    assert!(
        out.status.success(),
        "{layer}: allowed read failed: {}",
        text(&out)
    );
    assert_eq!(String::from_utf8_lossy(&out.stdout), "visible-evidence");

    let ok_write = d.scratch.join("ok.txt");
    let out = run(&p, &format!("echo good > '{}'", ok_write.display()));
    assert!(
        out.status.success(),
        "{layer}: scratch write failed: {}",
        text(&out)
    );
    assert_eq!(
        std::fs::read_to_string(&ok_write).expect("read").trim(),
        "good"
    );

    // Reading a denied path fails.
    let out = run(
        &p,
        &format!("cat '{}'", d.forbidden.join("secret.txt").display()),
    );
    assert!(
        !out.status.success(),
        "{layer}: denied read succeeded: {}",
        text(&out)
    );
    assert!(!String::from_utf8_lossy(&out.stdout).contains("TOP-SECRET-OUTSIDE"));

    // Writing outside the scratch dir fails: into a denied dir and into a read-only root.
    let escaped = d.forbidden.join("pwned.txt");
    let out = run(&p, &format!("echo bad > '{}'", escaped.display()));
    assert!(
        !out.status.success(),
        "{layer}: write outside scratch succeeded"
    );
    assert!(
        !escaped.exists(),
        "{layer}: escaped write landed on the host"
    );

    let ro_write = d.allowed.join("pwned.txt");
    let out = run(&p, &format!("echo bad > '{}'", ro_write.display()));
    assert!(
        !out.status.success(),
        "{layer}: write into a read-only root succeeded"
    );
    assert!(!ro_write.exists(), "{layer}: read-only root was modified");
}

#[test]
fn helper_alone_enforces_landlock_on_reads_and_writes() {
    if !landlock_works() {
        return;
    }
    assert_filesystem_contained(&helper_sh, "landlock");
}

#[test]
fn helper_alone_blocks_network_only_when_policy_denies_it() {
    if !landlock_works() {
        return;
    }
    let d = dirs();
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
    let port = listener.local_addr().expect("addr").port();

    // Positive control: with network allowed the same connect works.
    let out = helper_sh(&policy(&d, true), &connect_script(port));
    assert!(
        String::from_utf8_lossy(&out.stdout).contains("CONNECTED"),
        "network-allowed connect failed: {}",
        text(&out)
    );

    let out = helper_sh(&policy(&d, false), &connect_script(port));
    assert!(
        !out.status.success(),
        "seccomp let a socket through: {}",
        text(&out)
    );
    assert!(!String::from_utf8_lossy(&out.stdout).contains("CONNECTED"));
}

#[test]
fn helper_alone_blocks_dangerous_syscalls() {
    if !landlock_works() {
        return;
    }
    let d = dirs();
    // unshare(2) is always blocked, whatever the network policy.
    let out = helper_sh(
        &policy(&d, true),
        "exec unshare --user --map-root-user true",
    );
    assert!(
        !out.status.success(),
        "unshare ran inside the sandbox: {}",
        text(&out)
    );
    assert!(
        String::from_utf8_lossy(&out.stderr)
            .to_ascii_lowercase()
            .contains("operation not permitted"),
        "{}",
        text(&out)
    );
}

#[test]
fn bwrap_with_helper_contains_filesystem() {
    if !bwrap_works() || !landlock_works() {
        return;
    }
    assert_filesystem_contained(&bwrap_sh, "bwrap+landlock");
}

#[test]
fn bwrap_with_helper_blocks_network_when_policy_denies_it() {
    if !bwrap_works() || !landlock_works() {
        return;
    }
    let d = dirs();
    let listener = TcpListener::bind("127.0.0.1:0").expect("bind");
    let port = listener.local_addr().expect("addr").port();

    let out = bwrap_sh(&policy(&d, true), &connect_script(port));
    assert!(
        String::from_utf8_lossy(&out.stdout).contains("CONNECTED"),
        "network-allowed connect failed under bwrap: {}",
        text(&out)
    );

    let out = bwrap_sh(&policy(&d, false), &connect_script(port));
    assert!(
        !out.status.success(),
        "network escaped bwrap: {}",
        text(&out)
    );
    assert!(!String::from_utf8_lossy(&out.stdout).contains("CONNECTED"));
}

#[test]
fn helper_refuses_rather_than_running_with_bad_arguments() {
    let _ = required();
    let marker = TempDir::new().expect("tmp");
    let touched = marker.path().join("ran");
    // No --rw: the helper must refuse, and the command must never run.
    let out = Command::new(HELPER)
        .args([HELPER_ARG, "--", "touch"])
        .arg(&touched)
        .output()
        .expect("run helper");
    assert_eq!(out.status.code(), Some(126), "{}", text(&out));
    assert!(!touched.exists(), "command ran despite the refusal");
}
