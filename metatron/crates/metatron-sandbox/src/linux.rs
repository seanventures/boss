//! Linux in-sandbox enforcement (`MT-3`): the helper that bubblewrap runs first.
//!
//! bubblewrap gives the tool a private mount, PID, IPC and (unless policy allows it) network
//! namespace. Inside that, this helper adds two kernel-enforced layers before it execs the tool:
//!
//! - **Landlock** (filesystem): read+execute on the system runtime dirs and the policy's read
//!   roots, read+write on the scratch dir and a handful of device files, nothing else.
//! - **seccomp** (syscalls): always blocks namespace, mount, module, kexec, ptrace, bpf and
//!   io_uring syscalls; when the policy denies network it also blocks every socket family but
//!   `AF_UNIX`.
//!
//! It fails closed: if the kernel has no Landlock, or a filter cannot be installed, it prints why
//! and exits 126 without running the command. It never execs the tool unsandboxed.

use std::ffi::OsString;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::Command;

use landlock::{
    ABI, Access, AccessFs, BitFlags, PathBeneath, PathFd, Ruleset, RulesetAttr, RulesetCreatedAttr,
    RulesetStatus,
};
use seccompiler::{
    BpfProgram, SeccompAction, SeccompCmpArgLen, SeccompCmpOp, SeccompCondition, SeccompFilter,
    SeccompRule, TargetArch,
};

use crate::{HELPER_ARG, LINUX_SYSTEM_READ_PATHS};

/// Exit code when the helper refuses to run (the shell's "cannot execute" code).
pub const REFUSED_EXIT_CODE: i32 = 126;

/// Device files a tool may read and write (never execute).
const DEVICE_FILES: &[&str] = &[
    "/dev/null",
    "/dev/zero",
    "/dev/full",
    "/dev/random",
    "/dev/urandom",
    "/dev/tty",
];

/// Parsed helper arguments: `[__metatron-linux-sandbox] (--ro P)* --rw P [--net] -- prog args…`.
#[derive(Debug, PartialEq, Eq)]
pub struct HelperArgs {
    pub read_roots: Vec<PathBuf>,
    pub scratch: PathBuf,
    pub network_allowed: bool,
    pub program: OsString,
    pub args: Vec<OsString>,
}

pub fn parse_helper_args(argv: &[OsString]) -> Result<HelperArgs, String> {
    let mut it = argv.iter().peekable();
    if it.peek().is_some_and(|a| a.as_os_str() == HELPER_ARG) {
        it.next();
    }
    let mut read_roots = Vec::new();
    let mut scratch = None;
    let mut network_allowed = false;
    loop {
        let Some(flag) = it.next() else {
            return Err("missing `--` before the command".to_string());
        };
        match flag.to_str() {
            Some("--ro") => read_roots.push(PathBuf::from(it.next().ok_or("--ro needs a path")?)),
            Some("--rw") => scratch = Some(PathBuf::from(it.next().ok_or("--rw needs a path")?)),
            Some("--net") => network_allowed = true,
            Some("--") => break,
            _ => return Err(format!("unknown argument {flag:?}")),
        }
    }
    let scratch = scratch.ok_or("--rw <scratch dir> is required")?;
    let program = it.next().ok_or("no command after `--`")?.clone();
    Ok(HelperArgs {
        read_roots,
        scratch,
        network_allowed,
        program,
        args: it.cloned().collect(),
    })
}

/// Entry point: apply Landlock + seccomp, then exec. Never returns.
pub fn helper_main(argv: &[OsString]) -> ! {
    let parsed = match parse_helper_args(argv) {
        Ok(p) => p,
        Err(e) => refuse(&format!("bad helper arguments: {e}")),
    };
    if let Err(e) = apply_landlock(&parsed) {
        refuse(&e);
    }
    if let Err(e) = apply_seccomp(parsed.network_allowed) {
        refuse(&e);
    }
    let err = Command::new(&parsed.program).args(&parsed.args).exec();
    eprintln!(
        "metatron sandbox: could not exec {:?}: {err}",
        parsed.program
    );
    std::process::exit(127);
}

fn refuse(reason: &str) -> ! {
    eprintln!("metatron sandbox: refusing to run the command unsandboxed: {reason}");
    std::process::exit(REFUSED_EXIT_CODE);
}

fn apply_landlock(p: &HelperArgs) -> Result<(), String> {
    let abi = ABI::V5;
    let all = AccessFs::from_all(abi);
    let read = AccessFs::from_read(abi);
    let device = (AccessFs::from_file(abi) & !AccessFs::Execute) | AccessFs::ReadFile;

    let mut rules: Vec<(PathBuf, BitFlags<AccessFs>)> = Vec::new();
    for sys in LINUX_SYSTEM_READ_PATHS {
        rules.push((PathBuf::from(sys), read));
    }
    rules.push((PathBuf::from("/proc"), read & !AccessFs::Execute));
    for dev in DEVICE_FILES {
        rules.push((PathBuf::from(dev), device));
    }
    for root in &p.read_roots {
        rules.push((root.clone(), read));
    }
    rules.push((p.scratch.clone(), all));

    let mut created = Ruleset::default()
        .handle_access(all)
        .map_err(|e| format!("Landlock ruleset: {e}"))?
        .create()
        .map_err(|e| format!("Landlock ruleset: {e}"))?;
    for (path, access) in rules {
        let Ok(fd) = PathFd::new(&path) else {
            continue; // absent on this host (e.g. /lib64 on arm64)
        };
        let access = if path.is_dir() {
            access
        } else {
            access & AccessFs::from_file(abi)
        };
        created = created
            .add_rule(PathBeneath::new(fd, access))
            .map_err(|e| format!("Landlock rule for {}: {e}", path.display()))?;
    }
    let status = created
        .restrict_self()
        .map_err(|e| format!("Landlock restrict_self: {e}"))?;
    if status.ruleset == RulesetStatus::NotEnforced {
        return Err(
            "this kernel does not enforce Landlock (needs Linux 5.13+ with landlock in the LSM list)"
                .to_string(),
        );
    }
    Ok(())
}

// libc's musl bindings lack kexec_file_load: 320 on x86_64, 294 in the generic table
// (aarch64, riscv64) that seccompiler's other targets use.
#[cfg(target_arch = "x86_64")]
const SYS_KEXEC_FILE_LOAD: i64 = 320;
#[cfg(not(target_arch = "x86_64"))]
const SYS_KEXEC_FILE_LOAD: i64 = 294;

/// Syscalls no sandboxed tool needs: namespaces, mounts, kernel modules, kexec, tracing other
/// processes, eBPF, keyrings, clock and swap changes, and io_uring (which can open sockets and
/// files outside seccomp's view).
fn blocked_syscalls() -> Vec<i64> {
    vec![
        libc::SYS_ptrace,
        libc::SYS_process_vm_readv,
        libc::SYS_process_vm_writev,
        libc::SYS_mount,
        libc::SYS_umount2,
        libc::SYS_pivot_root,
        libc::SYS_chroot,
        libc::SYS_unshare,
        libc::SYS_setns,
        libc::SYS_kexec_load,
        SYS_KEXEC_FILE_LOAD,
        libc::SYS_init_module,
        libc::SYS_finit_module,
        libc::SYS_delete_module,
        libc::SYS_bpf,
        libc::SYS_perf_event_open,
        libc::SYS_userfaultfd,
        libc::SYS_keyctl,
        libc::SYS_add_key,
        libc::SYS_request_key,
        libc::SYS_open_by_handle_at,
        libc::SYS_name_to_handle_at,
        libc::SYS_swapon,
        libc::SYS_swapoff,
        libc::SYS_reboot,
        libc::SYS_acct,
        libc::SYS_settimeofday,
        libc::SYS_clock_settime,
        libc::SYS_io_uring_setup,
        libc::SYS_io_uring_enter,
        libc::SYS_io_uring_register,
    ]
}

pub fn build_seccomp_program(network_allowed: bool) -> Result<BpfProgram, String> {
    let arch = TargetArch::try_from(std::env::consts::ARCH)
        .map_err(|e| format!("seccomp: unsupported architecture: {e}"))?;
    let mut rules: std::collections::BTreeMap<i64, Vec<SeccompRule>> = blocked_syscalls()
        .into_iter()
        .map(|nr| (nr, Vec::new()))
        .collect();
    if !network_allowed {
        // socket(domain, …): any domain but AF_UNIX is refused.
        let not_unix = SeccompCondition::new(
            0,
            SeccompCmpArgLen::Dword,
            SeccompCmpOp::Ne,
            libc::AF_UNIX as u64,
        )
        .map_err(|e| format!("seccomp: {e}"))?;
        rules.insert(
            libc::SYS_socket,
            vec![SeccompRule::new(vec![not_unix]).map_err(|e| format!("seccomp: {e}"))?],
        );
    }
    let filter = SeccompFilter::new(
        rules,
        SeccompAction::Allow,
        SeccompAction::Errno(libc::EPERM as u32),
        arch,
    )
    .map_err(|e| format!("seccomp: {e}"))?;
    BpfProgram::try_from(filter).map_err(|e| format!("seccomp: {e}"))
}

fn apply_seccomp(network_allowed: bool) -> Result<(), String> {
    let program = build_seccomp_program(network_allowed)?;
    seccompiler::apply_filter(&program).map_err(|e| format!("seccomp: {e}"))
}

/// Whether `path` names an executable file.
pub(crate) fn is_executable(path: &Path) -> bool {
    use std::os::unix::fs::PermissionsExt;
    std::fs::metadata(path).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0)
}

#[cfg(test)]
#[allow(clippy::expect_used, clippy::unwrap_used)]
mod tests {
    use super::*;

    fn os(v: &[&str]) -> Vec<OsString> {
        v.iter().map(OsString::from).collect()
    }

    #[test]
    fn parses_the_helper_protocol() {
        let p = parse_helper_args(&os(&[
            HELPER_ARG, "--ro", "/a", "--ro", "/b", "--rw", "/s", "--", "cat", "-n", "x",
        ]))
        .expect("parse");
        assert_eq!(p.read_roots, vec![PathBuf::from("/a"), PathBuf::from("/b")]);
        assert_eq!(p.scratch, PathBuf::from("/s"));
        assert!(!p.network_allowed);
        assert_eq!(p.program, OsString::from("cat"));
        assert_eq!(p.args, os(&["-n", "x"]));
    }

    #[test]
    fn refuses_incomplete_arguments() {
        assert!(parse_helper_args(&os(&["--ro", "/a", "--", "cat"])).is_err()); // no --rw
        assert!(parse_helper_args(&os(&["--rw", "/s", "cat"])).is_err()); // no --
        assert!(parse_helper_args(&os(&["--rw", "/s", "--"])).is_err()); // no command
        assert!(parse_helper_args(&os(&["--bogus", "--rw", "/s", "--", "x"])).is_err());
    }

    #[test]
    fn seccomp_program_compiles_for_both_network_modes() {
        assert!(!build_seccomp_program(false).expect("deny net").is_empty());
        assert!(!build_seccomp_program(true).expect("allow net").is_empty());
    }
}
