"""Trusted launcher of limited children: apply the limits and the sandbox, then run the script.

Standard library only: it runs in the child's interpreter (the evaluator environment
included) before any of the script's code. Usage: ``launcher.py CONFIG_JSON SCRIPT ARGS...``.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import platform
import resource
import runpy
import signal
import struct
import sys
import traceback
from typing import Any

# Exit status when the sandbox cannot be applied; the script never ran
SANDBOX_UNAVAILABLE_EXIT = 121

_PR_SET_PDEATHSIG = 1
_PR_SET_NO_NEW_PRIVS = 38
_PR_SET_SECCOMP = 22
_SECCOMP_MODE_FILTER = 2

# ── Landlock (include/uapi/linux/landlock.h) ──
_SYS_LANDLOCK_CREATE_RULESET = 444
_SYS_LANDLOCK_ADD_RULE = 445
_SYS_LANDLOCK_RESTRICT_SELF = 446
_LANDLOCK_CREATE_RULESET_VERSION = 1
_LANDLOCK_RULE_PATH_BENEATH = 1
_FS_EXECUTE = 1 << 0
_FS_WRITE_FILE = 1 << 1
_FS_READ_FILE = 1 << 2
_FS_READ_DIR = 1 << 3
_FS_TRUNCATE = 1 << 14
# Every filesystem right of each ABI: ABI 1 has 13, 2 adds refer, 3 truncate, 5 ioctl_dev
_FS_HANDLED = {1: (1 << 13) - 1, 2: (1 << 14) - 1, 3: (1 << 15) - 1, 5: (1 << 16) - 1}
_NET_HANDLED_TCP = (1 << 0) | (1 << 1)
_SCOPE_ABSTRACT_UNIX_AND_SIGNAL = (1 << 0) | (1 << 1)
_FILE_RIGHTS = _FS_EXECUTE | _FS_WRITE_FILE | _FS_READ_FILE | _FS_TRUNCATE | (1 << 15)
_READ = _FS_EXECUTE | _FS_READ_FILE | _FS_READ_DIR
_WRITE = _FS_READ_FILE | _FS_WRITE_FILE | _FS_TRUNCATE

# ── seccomp-BPF (include/uapi/linux/seccomp.h, filter.h, audit.h) ──
_SECCOMP_RET_KILL_PROCESS = 0x80000000
_SECCOMP_RET_ERRNO = 0x00050000
_SECCOMP_RET_ALLOW = 0x7FFF0000
_BPF_LD_W_ABS = 0x20
_BPF_JEQ_K = 0x15
_BPF_JGE_K = 0x35
_BPF_JSET_K = 0x45
_BPF_RET_K = 0x06
_EPERM = 1
_ENOSYS = 38
_CLONE_THREAD = 0x00010000
_X32_SYSCALL_BIT = 0x40000000

# The syscalls a scoring script never needs: new processes, programs, sockets, tracing
# other processes, io_uring (sockets without socket()), the metadata changes Landlock
# does not cover (mode, owner, times, extended attributes) and kernel attack surface
_METADATA = (
    "chmod",
    "fchmod",
    "fchmodat",
    "fchmodat2",
    "chown",
    "fchown",
    "lchown",
    "fchownat",
    "utime",
    "utimes",
    "futimesat",
    "utimensat",
    "setxattr",
    "lsetxattr",
    "fsetxattr",
    "removexattr",
    "lremovexattr",
    "fremovexattr",
    "setxattrat",
    "removexattrat",
)
_DENIED = (
    "fork",
    "vfork",
    "execve",
    "execveat",
    "ptrace",
    "process_vm_readv",
    "process_vm_writev",
    "pidfd_getfd",
    "socket",
    "io_uring_setup",
    "io_uring_enter",
    "io_uring_register",
    "unshare",
    "setns",
    "mount",
    "bpf",
    "perf_event_open",
    "userfaultfd",
    "keyctl",
    "add_key",
    "request_key",
    "open_by_handle_at",
    "kcmp",
    *_METADATA,
)
# Numbers 463 and 466 (Linux 6.13) are the same on every architecture
_METADATA_COMMON = {"fchmodat2": 452, "setxattrat": 463, "removexattrat": 466}
_ARCHES: dict[str, tuple[int, dict[str, int]]] = {
    "x86_64": (
        0xC000003E,
        {
            "fork": 57,
            "vfork": 58,
            "clone": 56,
            "clone3": 435,
            "execve": 59,
            "execveat": 322,
            "ptrace": 101,
            "process_vm_readv": 310,
            "process_vm_writev": 311,
            "pidfd_getfd": 438,
            "socket": 41,
            "io_uring_setup": 425,
            "io_uring_enter": 426,
            "io_uring_register": 427,
            "unshare": 272,
            "setns": 308,
            "mount": 165,
            "bpf": 321,
            "perf_event_open": 298,
            "userfaultfd": 323,
            "keyctl": 250,
            "add_key": 248,
            "request_key": 249,
            "open_by_handle_at": 304,
            "kcmp": 312,
            "chmod": 90,
            "fchmod": 91,
            "fchmodat": 268,
            "chown": 92,
            "fchown": 93,
            "lchown": 94,
            "fchownat": 260,
            "utime": 132,
            "utimes": 235,
            "futimesat": 261,
            "utimensat": 280,
            "setxattr": 188,
            "lsetxattr": 189,
            "fsetxattr": 190,
            "removexattr": 197,
            "lremovexattr": 198,
            "fremovexattr": 199,
            **_METADATA_COMMON,
        },
    ),
    "aarch64": (
        0xC00000B7,
        {
            "clone": 220,
            "clone3": 435,
            "execve": 221,
            "execveat": 281,
            "ptrace": 117,
            "process_vm_readv": 270,
            "process_vm_writev": 271,
            "pidfd_getfd": 438,
            "socket": 198,
            "io_uring_setup": 425,
            "io_uring_enter": 426,
            "io_uring_register": 427,
            "unshare": 97,
            "setns": 268,
            "mount": 40,
            "bpf": 280,
            "perf_event_open": 241,
            "userfaultfd": 282,
            "keyctl": 219,
            "add_key": 217,
            "request_key": 218,
            "open_by_handle_at": 265,
            "kcmp": 272,
            "fchmod": 52,
            "fchmodat": 53,
            "fchownat": 54,
            "fchown": 55,
            "utimensat": 88,
            "setxattr": 5,
            "lsetxattr": 6,
            "fsetxattr": 7,
            "removexattr": 14,
            "lremovexattr": 15,
            "fremovexattr": 16,
            **_METADATA_COMMON,
        },
    ),
}
# Read-only system paths the interpreter and its native libraries load from
_SYSTEM_READ = ("/usr", "/lib", "/lib64", "/lib32", "/bin", "/etc/ld.so.cache", "/etc/localtime")


class SandboxError(RuntimeError):
    """The kernel refused a part of the sandbox, so the script must not run."""


def _libc() -> Any:
    return ctypes.CDLL(None, use_errno=True)


def _check(result: int, what: str) -> int:
    if result < 0:
        raise SandboxError(f"{what} failed: {os.strerror(ctypes.get_errno())}")
    return result


def apply_limits(limits: dict[str, list[int]]) -> None:
    for name, (soft, hard) in limits.items():
        kind = getattr(resource, name)
        current_hard = resource.getrlimit(kind)[1]
        if current_hard != resource.RLIM_INFINITY:
            hard = min(hard, current_hard)
            soft = min(soft, hard)
        resource.setrlimit(kind, (soft, hard))


def die_with_parent(parent: int) -> None:
    """Get SIGKILL when the parent ends, and end now if it already has."""
    _check(_libc().prctl(_PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0), "PR_SET_PDEATHSIG")
    if os.getppid() != parent:
        os._exit(SANDBOX_UNAVAILABLE_EXIT)


def landlock_abi() -> int:
    """The Landlock ABI version of the running kernel, 0 when Landlock is unavailable."""
    libc = _libc()
    version = libc.syscall(
        _SYS_LANDLOCK_CREATE_RULESET, None, ctypes.c_size_t(0), _LANDLOCK_CREATE_RULESET_VERSION
    )
    return max(0, int(version))


def _fs_handled(abi: int) -> int:
    return _FS_HANDLED[max(level for level in _FS_HANDLED if level <= abi)]


def apply_landlock(read: list[str], write: list[str]) -> int:
    """Allow reading *read* and writing the existing files in *write*, and nothing else.

    From ABI 4 TCP bind and connect are denied; from ABI 6 signals and abstract UNIX
    sockets cannot reach processes outside the sandbox. Returns the ABI used.
    """
    abi = landlock_abi()
    if abi < 1:
        raise SandboxError("Landlock is not available in this kernel")
    handled_fs = _fs_handled(abi)
    attr = struct.pack(
        "=QQQ",
        handled_fs,
        _NET_HANDLED_TCP if abi >= 4 else 0,
        _SCOPE_ABSTRACT_UNIX_AND_SIGNAL if abi >= 6 else 0,
    )
    size = 24 if abi >= 6 else 16 if abi >= 4 else 8
    libc = _libc()
    buffer = ctypes.create_string_buffer(attr[:size], size)
    ruleset = _check(
        libc.syscall(_SYS_LANDLOCK_CREATE_RULESET, buffer, ctypes.c_size_t(size), 0),
        "landlock_create_ruleset",
    )
    try:
        rules = [(path, _READ) for path in read] + [(path, _WRITE) for path in write]
        for path, access in rules:
            try:
                fd = os.open(path, os.O_PATH | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            try:
                allowed = access & handled_fs
                if not os.path.isdir(path):
                    allowed &= _FILE_RIGHTS
                rule = ctypes.create_string_buffer(struct.pack("=Qi", allowed, fd), 12)
                _check(
                    libc.syscall(
                        _SYS_LANDLOCK_ADD_RULE, ruleset, _LANDLOCK_RULE_PATH_BENEATH, rule, 0
                    ),
                    f"landlock_add_rule {path}",
                )
            finally:
                os.close(fd)
        _check(libc.syscall(_SYS_LANDLOCK_RESTRICT_SELF, ruleset, 0), "landlock_restrict_self")
    finally:
        os.close(ruleset)
    return abi


def _bpf(code: int, jt: int, jf: int, k: int) -> bytes:
    return struct.pack("=HBBI", code, jt, jf, k)


def seccomp_program(machine: str) -> list[bytes]:
    """The filter: deny the listed syscalls, allow only thread clones, kill other arches.

    clone3 gets ENOSYS so libc falls back to clone, whose flags a filter can read.
    """
    if machine not in _ARCHES:
        raise SandboxError(f"No seccomp filter for the {machine} architecture")
    arch, numbers = _ARCHES[machine]
    errno_eperm = _SECCOMP_RET_ERRNO | _EPERM
    denied = [numbers[name] for name in _DENIED if name in numbers]
    program = [
        _bpf(_BPF_LD_W_ABS, 0, 0, 4),
        _bpf(_BPF_JEQ_K, 1, 0, arch),
        _bpf(_BPF_RET_K, 0, 0, _SECCOMP_RET_KILL_PROCESS),
        _bpf(_BPF_LD_W_ABS, 0, 0, 0),
    ]
    if machine == "x86_64":
        # The x32 ABI shares the arch value, so a deny list must refuse its syscalls outright
        program += [
            _bpf(_BPF_JGE_K, 0, 1, _X32_SYSCALL_BIT),
            _bpf(_BPF_RET_K, 0, 0, _SECCOMP_RET_KILL_PROCESS),
        ]
    for number in denied:
        program += [_bpf(_BPF_JEQ_K, 0, 1, number), _bpf(_BPF_RET_K, 0, 0, errno_eperm)]
    program += [
        _bpf(_BPF_JEQ_K, 0, 1, numbers["clone3"]),
        _bpf(_BPF_RET_K, 0, 0, _SECCOMP_RET_ERRNO | _ENOSYS),
        _bpf(_BPF_JEQ_K, 0, 4, numbers["clone"]),
        # The low half of the flags argument (args[0] at offset 16, little endian)
        _bpf(_BPF_LD_W_ABS, 0, 0, 16),
        _bpf(_BPF_JSET_K, 1, 0, _CLONE_THREAD),
        _bpf(_BPF_RET_K, 0, 0, errno_eperm),
        _bpf(_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW),
        _bpf(_BPF_RET_K, 0, 0, _SECCOMP_RET_ALLOW),
    ]
    return program


def apply_seccomp() -> None:
    program = seccomp_program(platform.machine())
    filters = ctypes.create_string_buffer(b"".join(program))

    class _SockFprog(ctypes.Structure):
        _fields_ = (("len", ctypes.c_ushort), ("filter", ctypes.c_void_p))

    prog = _SockFprog(len(program), ctypes.cast(filters, ctypes.c_void_p))
    _check(
        _libc().prctl(_PR_SET_SECCOMP, _SECCOMP_MODE_FILTER, ctypes.byref(prog), 0, 0),
        "seccomp filter",
    )


def interpreter_paths() -> list[str]:
    """The installation of this interpreter: its prefixes and the folder of its binary."""
    paths = {sys.prefix, sys.base_prefix, sys.exec_prefix, sys.base_exec_prefix}
    paths.add(os.path.dirname(os.path.realpath(sys.executable)))
    return sorted(path for path in paths if path)


def enter_sandbox(read: list[str], write: list[str]) -> None:
    """No new privileges, Landlock on files and TCP, then the seccomp filter, in that order."""
    _check(_libc().prctl(_PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0), "PR_SET_NO_NEW_PRIVS")
    readable = [*_SYSTEM_READ, *interpreter_paths(), *read, "/dev/urandom", "/dev/null"]
    apply_landlock(readable, [*write, "/dev/null"])
    apply_seccomp()


def main(argv: list[str]) -> None:
    config = json.loads(argv[1])
    try:
        die_with_parent(int(config["parent"]))
        apply_limits(config["limits"])
        sandbox = config.get("sandbox")
        if sandbox is not None:
            enter_sandbox(list(sandbox["read"]), list(sandbox["write"]))
    except (SandboxError, OSError) as exc:
        sys.stderr.write(f"The sandbox could not be applied: {exc}\n")
        sys.stderr.flush()
        os._exit(SANDBOX_UNAVAILABLE_EXIT)
    status = run_script(argv[2:])
    for flush in (sys.stdout.flush, sys.stderr.flush, lambda: _libc().fflush(None)):
        with contextlib.suppress(Exception):
            flush()
    # No interpreter teardown: a native thread asking for the GIL then aborts the process
    os._exit(status & 0xFF)


def run_script(argv: list[str]) -> int:
    """Run ``argv[0]`` as ``python SCRIPT ARGS...`` would and return its exit status."""
    sys.argv = argv
    try:
        runpy.run_path(argv[0], run_name="__main__")
    except SystemExit as exc:
        return exit_status(exc.code)
    except BaseException:
        traceback.print_exc()
        return 1
    return 0


def exit_status(code: object) -> int:
    """The status the interpreter gives ``sys.exit(code)``, printing a non-int code."""
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    sys.stderr.write(f"{code}\n")
    return 1


if __name__ == "__main__":
    main(sys.argv)
