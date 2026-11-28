"""Contained execution of operator-supplied provider and logistics hooks.

Hooks remain trusted Python code.  This runner is deliberately conservative:
it starts a clean interpreter (`-B -I -S`) with a minimal environment, exposes
only explicitly allowlisted site-package imports, installs a CPython audit hook
that denies network access by default, process creation, native calls and writes
outside explicitly allowed directories, and applies CPU, address-space,
file-size and descriptor limits. An optional UID drop is fail-closed. Network
access can be explicitly enabled. These controls are defence in depth for
trusted code, not an adversarial security boundary: determined scripts can
misuse allowed capabilities. Set ``source.hook_sandbox = false`` only for a
reviewed hook that genuinely needs full service-user access.
"""
from __future__ import annotations

import json
import os
import re
import site
import subprocess
import sys
from pathlib import Path
from typing import Sequence

_WRAPPER = r'''
import importlib.abc, importlib.machinery, json, os, runpy, sys
_SCRIPT = os.environ["INNPRED_HOOK_SCRIPT"]
_WRITABLE = json.loads(os.environ["INNPRED_HOOK_WRITABLE"])
_SITE_PATHS = json.loads(os.environ["INNPRED_HOOK_SITE_PATHS"])
_SITE_NAMES = tuple(json.loads(os.environ["INNPRED_HOOK_SITE_NAMES"]))
_NETWORK = os.environ["INNPRED_HOOK_NETWORK"] == "1"
_NETWORK_TOP = frozenset({
    "socket", "_socket", "ssl", "_ssl", "ftplib", "smtplib", "telnetlib", "xmlrpc",
    "webbrowser", "requests", "httpx", "aiohttp", "urllib3", "paramiko",
})
_DENIED_TOP = frozenset({"subprocess", "multiprocessing", "ctypes", "_ctypes", "pty"})
_NETWORK_FULL = frozenset({"urllib.request", "http.client"})

class _SiteFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        # Parent packages must load for a permitted dotted import; submodules of
        # a permitted package are part of that package's allowed capability.
        if not any(fullname == name or fullname.startswith(name + ".") or
                   name.startswith(fullname + ".") for name in _SITE_NAMES):
            return None
        if path is not None:
            return None  # PathFinder handles submodules of the allowed package.
        return importlib.machinery.PathFinder.find_spec(fullname, _SITE_PATHS)

sys.meta_path.append(_SiteFinder())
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
    if not _NETWORK and event in _NETWORK_EVENTS:
        raise PermissionError("hook network access is disabled")
    if event in _PROCESS_EVENTS:
        raise PermissionError("hook process creation is disabled")
    if event.startswith("ctypes."):
        raise PermissionError("hook native calls are disabled")
    if event == "import" and args:
        name = str(args[0])
        top = name.split(".")[0]
        if top in _DENIED_TOP or (not _NETWORK and (top in _NETWORK_TOP or name in _NETWORK_FULL)):
            raise PermissionError("hook import of " + name + " is disabled")
    if event == "open" and len(args) >= 2:
        path, mode = args[0], args[1]
        flags = args[2] if len(args) > 2 and isinstance(args[2], int) else 0
        if any(marker in str(mode) for marker in "wax+") or (flags & _WRITE_FLAGS):
            if not _allowed(path):
                raise PermissionError("hook write outside allowed paths: " + str(path))
    if event in _PATH_EVENTS and args:
        paths = args[:2] if event in {"os.rename", "os.link", "os.symlink", "shutil.copyfile"} else args[:1]
        if not all(_allowed(path) for path in paths):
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


def _limits(seconds: float, uid: int | None = None):
    def apply() -> None:
        import resource  # POSIX only; hooks run on the same host as the workers.

        if uid is not None:
            # Never retain supplementary groups when dropping privileges.
            if os.geteuid() == 0:
                os.setgroups([])
            elif os.getgroups():
                raise PermissionError("cannot clear supplementary groups")
            if os.geteuid() == 0:
                import pwd
                gid = pwd.getpwuid(uid).pw_gid
                os.setgid(gid)
                if os.getgid() != gid or os.getegid() != gid:
                    raise PermissionError("hook GID drop failed")
            os.setuid(uid)
            if os.getuid() != uid or os.geteuid() != uid:
                raise PermissionError("hook UID drop failed")
        cpu = int(seconds) + 1
        resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu + 1))
        memory = 1024 * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
        resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))
        resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
    return apply


def run_hook(script: str | Path, *, cwd: Path, timeout: float,
             writable_paths: Sequence[Path] = (), sandbox: bool = True,
             allowed_site_packages: Sequence[str] = (), network: bool = False,
             uid: int | None = None, label: str = "trusted hook") -> str:
    """Run one hook and return its stdout; no shell, no inherited secrets."""
    path = Path(script).expanduser().resolve()
    if not path.is_file():
        raise HookError(f"hook script is not a regular file: {path}")
    if timeout <= 0:
        raise HookError("hook timeout must be positive")
    if uid is not None and (isinstance(uid, bool) or not isinstance(uid, int) or uid < 0):
        raise HookError("hook uid must be a nonnegative integer")
    if uid is not None and not sandbox:
        raise HookError("hook uid requires hook sandbox")
    if uid is not None and (os.name != "posix" or not hasattr(os, "setuid") or
                            not hasattr(os, "getgroups") or not hasattr(os, "setgroups")):
        raise HookError("hook uid privilege drop is unavailable")
    if any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", name, re.ASCII)
           for name in allowed_site_packages):
        raise HookError("invalid hook site-package import name")
    if sandbox:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "INNPRED_HOOK_SCRIPT": str(path),
            "INNPRED_HOOK_WRITABLE": json.dumps([str(Path(item).resolve()) for item in writable_paths]),
            "INNPRED_HOOK_SITE_PATHS": json.dumps(list(dict.fromkeys(
                [*site.getsitepackages(), site.getusersitepackages()]))),
            "INNPRED_HOOK_SITE_NAMES": json.dumps(list(allowed_site_packages)),
            "INNPRED_HOOK_NETWORK": "1" if network else "0",
        }
        command = [sys.executable, "-B", "-I", "-S", "-X", "utf8", "-c", _WRAPPER]
    else:
        env = None
        command = [sys.executable, str(path)]
    try:
        completed = subprocess.run(
            command, cwd=Path(cwd), env=env, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
            preexec_fn=_limits(timeout, uid) if sandbox and os.name == "posix" else None,
        )
    except subprocess.TimeoutExpired as exc:
        raise HookError(f"{label} exceeded its {timeout:g}s limit") from exc
    except (subprocess.SubprocessError, OSError) as exc:
        raise HookError(f"{label} could not start or apply its restrictions: {exc}") from exc
    if completed.returncode:
        detail = (completed.stderr or "").strip().splitlines()
        reason = detail[-1] if detail else "no diagnostic output"
        raise HookError(f"{label} failed (exit {completed.returncode}): {reason}")
    return completed.stdout
