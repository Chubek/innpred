"""Contained execution of operator-supplied provider and logistics hooks.

Hooks remain trusted Python code.  This runner is deliberately conservative:
it starts a clean interpreter (`-B -I -S`, so global site-packages are not
available) with a minimal environment, installs a CPython audit hook that
denies ordinary network use, process creation, native calls and writes outside
explicitly allowed directories, and applies CPU, address-space, file-size and
descriptor limits.  It is defence in depth against accidental
network access or writes, not a security boundary against an adversary who has
already been allowed to place a script on the machine.  Set
``source.hook_sandbox = false`` only for a reviewed hook that genuinely needs
full access.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Sequence

_WRAPPER = r'''
import os, runpy, sys
_SCRIPT = os.environ["INNPRED_HOOK_SCRIPT"]
_WRITABLE = [p for p in os.environ.get("INNPRED_HOOK_WRITABLE", "").split(os.pathsep) if p]
_DENIED_TOP = frozenset({
    "socket", "_socket", "ssl", "_ssl", "subprocess", "multiprocessing", "ctypes",
    "_ctypes", "pty", "ftplib", "smtplib", "telnetlib", "xmlrpc", "webbrowser",
    "requests", "httpx", "aiohttp", "urllib3", "paramiko",
})
_DENIED_FULL = frozenset({"urllib.request", "http.client"})
_NETWORK_EVENTS = frozenset({
    "socket.__new__", "socket.connect", "socket.getaddrinfo", "socket.gethostbyname",
    "socket.gethostbyname_ex", "socket.bind", "socket.sendto", "urllib.Request",
})
_PROCESS_EVENTS = frozenset({
    "os.system", "os.exec", "os.spawn", "os.posix_spawn", "os.fork", "os.forkpty",
    "subprocess.Popen",
})
_WRITE_FLAGS = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND
_PATH_EVENTS = frozenset({
    "os.remove", "os.rename", "os.rmdir", "os.mkdir", "os.chmod", "os.chown",
    "os.truncate", "os.link", "os.symlink", "os.utime", "shutil.rmtree", "shutil.copyfile",
})

def _allowed(path):
    try:
        target = os.path.realpath(path)
    except (TypeError, ValueError, OSError):
        return False
    for root in _WRITABLE:
        base = os.path.realpath(root)
        try:
            if os.path.commonpath((target, base)) == base:
                return True
        except ValueError:
            continue
    return False

def _audit(event, args):
    if event in _NETWORK_EVENTS:
        raise PermissionError("hook network access is disabled")
    if event in _PROCESS_EVENTS:
        raise PermissionError("hook process creation is disabled")
    if event.startswith("ctypes."):
        raise PermissionError("hook native calls are disabled")
    if event == "import" and args:
        name = str(args[0])
        if name.split(".")[0] in _DENIED_TOP or name in _DENIED_FULL:
            raise PermissionError("hook import of " + name + " is disabled")
    if event == "open" and len(args) >= 2:
        path, mode = args[0], args[1]
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        if any(marker in str(mode) for marker in "wax+") or (flags & _WRITE_FLAGS):
            if not _allowed(path):
                raise PermissionError("hook write outside allowed paths: " + str(path))
    if event in _PATH_EVENTS and args:
        if not _allowed(args[0]):
            raise PermissionError("hook filesystem change outside allowed paths")
    if event == "sqlite3.connect" and args:
        if not _allowed(args[0]):
            raise PermissionError("hook database write outside allowed paths")

sys.addaudithook(_audit)
sys.path.insert(0, os.path.dirname(_SCRIPT))
runpy.run_path(_SCRIPT, run_name="__main__")
'''


class HookError(ValueError):
    """A hook failed, was denied an operation, or exceeded its limit."""


def _limits(seconds: float):
    def apply() -> None:
        import resource  # POSIX only; hooks run on the same host as the workers.

        cpu = int(seconds) + 1
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        memory = 1024 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    return apply


def run_hook(script: str | Path, *, cwd: Path, timeout: float,
             writable_paths: Sequence[Path] = (), sandbox: bool = True,
             label: str = "trusted hook") -> str:
    """Run one hook and return its stdout; no shell, no inherited secrets."""
    path = Path(script).expanduser().resolve()
    if not path.is_file():
        raise HookError(f"hook script is not a regular file: {path}")
    if timeout <= 0:
        raise HookError("hook timeout must be positive")
    if sandbox:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "INNPRED_HOOK_SCRIPT": str(path),
            "INNPRED_HOOK_WRITABLE": os.pathsep.join(str(Path(item).resolve()) for item in writable_paths),
        }
        command = [sys.executable, "-B", "-I", "-S", "-X", "utf8", "-c", _WRAPPER]
    else:
        env = None
        command = [sys.executable, str(path)]
    try:
        completed = subprocess.run(
            command, cwd=Path(cwd), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
            preexec_fn=_limits(timeout) if sandbox and os.name == "posix" else None,
        )
    except subprocess.TimeoutExpired as exc:
        raise HookError(f"{label} exceeded its {timeout:g}s limit") from exc
    if completed.returncode:
        detail = (completed.stderr or "").strip().splitlines()
        reason = detail[-1] if detail else "no diagnostic output"
        raise HookError(f"{label} failed (exit {completed.returncode}): {reason}")
    return completed.stdout
