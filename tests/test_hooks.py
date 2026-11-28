"""Offline checks for containment of trusted operator hooks."""
import os
import subprocess

import pytest

from innpred import hooks


def run(tmp_path, source, **kwargs):
    script = tmp_path / "hook.py"
    script.write_text(source, encoding="utf-8")
    return hooks.run_hook(script, cwd=tmp_path, timeout=kwargs.pop("timeout", 3), **kwargs)


def test_network_denied_by_default_and_opt_in(tmp_path):
    source = "import socket\ns = socket.socket()\ns.close()\nprint('allowed')\n"
    with pytest.raises(hooks.HookError, match="disabled"):
        run(tmp_path, source)
    # Creating an unconnected socket is deterministic and performs no network I/O.
    assert run(tmp_path, source, network=True).strip() == "allowed"


def test_write_denied_and_allowlisted(tmp_path):
    target = tmp_path / "result.txt"
    source = f"open({str(target)!r}, 'w').write('ok')\n"
    with pytest.raises(hooks.HookError, match="write outside allowed paths"):
        run(tmp_path, source)
    assert not target.exists()
    run(tmp_path, source, writable_paths=[tmp_path])
    assert target.read_text() == "ok"


def test_rename_outside_allowed_path_denied(tmp_path):
    writable = tmp_path / "allowed"
    writable.mkdir()
    source = writable / "source"
    source.write_text("content")
    target = tmp_path / "outside"
    with pytest.raises(hooks.HookError, match="filesystem change outside allowed paths"):
        run(tmp_path, f"import os\nos.rename({str(source)!r}, {str(target)!r})\n", writable_paths=[writable])
    assert source.exists() and not target.exists()


def test_explicit_site_package_import(tmp_path, monkeypatch):
    site_dir = tmp_path / "site-packages"
    site_dir.mkdir()
    (site_dir / "sample_pkg.py").write_text("value = 42\n", encoding="utf-8")
    (site_dir / "other_pkg.py").write_text("value = 1\n", encoding="utf-8")
    monkeypatch.setattr(hooks.site, "getsitepackages", lambda: [str(site_dir)])
    monkeypatch.setattr(hooks.site, "getusersitepackages", lambda: str(site_dir))
    source = "import sample_pkg\nprint(sample_pkg.value)\n"
    with pytest.raises(hooks.HookError, match="No module named"):
        run(tmp_path, source)
    assert run(tmp_path, source, allowed_site_packages=["sample_pkg"]).strip() == "42"
    with pytest.raises(hooks.HookError, match="No module named"):
        run(tmp_path, "import other_pkg\n", allowed_site_packages=["sample_pkg"])


def test_timeout(tmp_path):
    with pytest.raises(hooks.HookError, match="exceeded"):
        run(tmp_path, "while True: pass\n", timeout=0.2)


def test_opt_out_restores_environment_and_writes(tmp_path, monkeypatch):
    monkeypatch.setenv("INNPRED_TEST_HOOK_SECRET", "available")
    target = tmp_path / "result.txt"
    source = f"import os\nopen({str(target)!r}, 'w').write(os.environ['INNPRED_TEST_HOOK_SECRET'])\n"
    run(tmp_path, source, sandbox=False)
    assert target.read_text() == "available"


def test_privilege_drop_failure_is_closed(tmp_path, monkeypatch):
    monkeypatch.delattr(hooks.os, "setuid", raising=False)
    with pytest.raises(hooks.HookError, match="privilege drop is unavailable"):
        run(tmp_path, "print('must not run')\n", uid=12345)


def test_privilege_drop_subprocess_failure_is_reported(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise subprocess.SubprocessError("Exception occurred in preexec_fn")

    monkeypatch.setattr(hooks.subprocess, "run", fail)
    with pytest.raises(hooks.HookError, match="could not start or apply its restrictions"):
        run(tmp_path, "print('must not run')\n", uid=12345)


def test_privilege_drop_rejected_for_unsandboxed_hook(tmp_path):
    with pytest.raises(hooks.HookError, match="requires hook sandbox"):
        run(tmp_path, "print('must not run')\n", uid=os.getuid() if hasattr(os, "getuid") else 1, sandbox=False)
