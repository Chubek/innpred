"""Install a fixed application bundle locally, over SSH, or in a running container."""
import argparse
import io
import json
import ipaddress
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[2]
BASE = Path.home() / ".local/share/innpred-mcp"
DEFAULT = dict(type="local", address="", user="", host_kind="", host_key="", ssh_port=22,
               mcp_port=8888, control_port=8833, endpoint="/mcp", control_endpoint="/mcp/cmd",
               mcp_bind="127.0.0.1", control_bind="127.0.0.1", mcp_auth="bearer", control_auth="password",
               daemonize=True, init_sys="systemd", postpone_init=False, kronize_scraper=False,
               telnet_control=False, telnet_port=8834, scrape_delay="1h", reverse_proxy="none", proxy_target="auto", profile="",
               control_script="addons/mcp/control/basic.sh", innml_reader="")


def convert(key, value):
    kind = type(DEFAULT[key])
    if kind is bool:
        if str(value).lower() not in {"true", "false"}:
            raise ValueError(f"{key} requires true or false")
        return str(value).lower() == "true"
    if kind is int:
        if not re.fullmatch(r"[0-9]+", str(value)) or not 1 <= int(value) <= 65535:
            raise ValueError(f"invalid port {key}")
        return int(value)
    if not isinstance(value, str) or any(ord(c) < 32 for c in value):
        raise ValueError(f"invalid {key}")
    return value


def settings(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--config", type=Path)
    p.add_argument("--override", action="append", metavar="KEY=VALUE", default=[])
    p.add_argument("--dry-run", action="store_true")
    for key in DEFAULT:
        p.add_argument("--" + key.replace("_", "-"))
    args = p.parse_args(argv)
    cfg = DEFAULT.copy()
    file = json.loads(args.config.read_text()) if args.config else {}
    for k, v in list(file.items()) + [(k, getattr(args, k)) for k in DEFAULT if getattr(args, k) is not None]:
        k = k.replace("-", "_")
        cfg[k] = convert(k, v)
    for pair in args.override:
        key, val = pair.split("=", 1)
        key = key.replace("-", "_")
        cfg[key] = convert(key, val)
    if cfg["type"] not in {"ssh", "local", "docker"} or cfg["host_kind"] not in {"", cfg["type"]}:
        raise ValueError("choose matching type and host-kind: local, ssh or docker")
    for prefix in ("control", "mcp"):
        cfg[prefix+"_bind"] = str(ipaddress.IPv4Address(cfg[prefix+"_bind"]))
        if cfg[prefix+"_auth"] not in {"password", "bearer", "none"}:
            raise ValueError("choose password, bearer or none")
        if cfg[prefix+"_auth"] == "none" and cfg[prefix+"_bind"] != "127.0.0.1":
            raise ValueError("auth none requires 127.0.0.1")
    for key in ("endpoint", "control_endpoint"):
        cfg[key] = "/" + cfg[key].lstrip("/")
        if not re.fullmatch(r"/[A-Za-z0-9_./-]+", cfg[key]):
            raise ValueError("invalid endpoint")
    if cfg["telnet_control"] and cfg["telnet_port"] in (cfg["mcp_port"], cfg["control_port"]):
        raise ValueError("choose a distinct telnet-port")
    if cfg["mcp_port"] == cfg["control_port"]:
        raise ValueError("use distinct listener ports")
    if not re.fullmatch(r"[1-9][0-9]*(s|min|m|h|d)", cfg["scrape_delay"]):
        raise ValueError("invalid scrape-delay (examples: 30min, 1h)")
    if cfg["init_sys"] not in {"systemd", "none"} or cfg["reverse_proxy"] not in {"none", "cloudflared"}:
        raise ValueError("unknown init system or proxy")
    if cfg["proxy_target"] == "auto":
        cfg["proxy_target"] = "control" if cfg["mcp_auth"] == "none" else "mcp"
    if cfg["proxy_target"] not in {"mcp", "control"}:
        raise ValueError("proxy-target must be mcp or control")
    if cfg["reverse_proxy"] != "none" and cfg[cfg["proxy_target"]+"_bind"] not in {"127.0.0.1", "0.0.0.0"}:
        raise ValueError("cloudflared needs its target to listen on loopback or all interfaces")
    if cfg["reverse_proxy"] != "none" and cfg[cfg["proxy_target"]+"_auth"] == "none":
        raise ValueError("cloudflared requires credentials on its target listener")
    if (cfg["daemonize"] or cfg["reverse_proxy"] != "none" or cfg["kronize_scraper"]) and cfg["init_sys"] != "systemd":
        raise ValueError("background services and timers require systemd")
    if not cfg["daemonize"] and (cfg["kronize_scraper"] or cfg["reverse_proxy"] != "none"):
        raise ValueError("managed timer and tunnel require daemonize true")
    if cfg["type"] != "local" and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]*", cfg["address"]):
        raise ValueError("supply a host or container address")
    if cfg["user"] and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", cfg["user"]):
        raise ValueError("invalid user")
    if cfg["innml_reader"] and not Path(cfg["innml_reader"]).is_absolute():
        raise ValueError("innml-reader must be an absolute path on the destination")
    return cfg, args.dry_run


def bundle(cfg, stream):
    script = (ROOT / cfg["control_script"]).resolve(strict=True)
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        for pattern in ("innpred/*.py", "innml/*.py", "addons/mcp/*.py", "examples/profile-offline.toml",
                        "examples/occupancy.json", "examples/history.json", "examples/market.json"):
            for file in ROOT.glob(pattern):
                tar.add(file, arcname=str(file.relative_to(ROOT)), recursive=False)
        tar.add(script, arcname="control.sh", recursive=False)
        data = json.dumps(cfg).encode()
        info = tarfile.TarInfo("deployment.json")
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))


def install():
    os.umask(0o077)
    cfg = json.loads(Path("deployment.json").read_text())
    BASE.mkdir(parents=True, exist_ok=True)
    releases = BASE / "releases"
    releases.mkdir(exist_ok=True)
    release = Path(tempfile.mkdtemp(dir=releases))
    for folder in ("innpred", "innml", "addons"):
        shutil.copytree(folder, release / folder)
    shutil.copy2("control.sh", release / "control.sh")
    if not cfg["profile"] and not (BASE / "example").exists():
        shutil.copytree("examples", BASE / "example")
        p = BASE / "example/profile-offline.toml"
        p.write_text(p.read_text().replace("/dev/shm/innpred-offline", "blotter"))
    profile = Path(cfg["profile"]).expanduser() if cfg["profile"] else BASE / "example/profile-offline.toml"
    if not profile.is_absolute():
        raise ValueError("profile must be absolute on the destination")
    from innpred.config import load
    if cfg.get("innml_reader"):
        os.environ["INNML_READER"] = cfg["innml_reader"]
    load(profile)
    cfg["profile"] = str(profile)
    (release / "server.json").write_text(json.dumps(cfg))
    env = BASE / "credentials.env"
    if not env.exists():
        with env.open("x") as f:
            for name in ("MCP", "CONTROL"):
                print(f"INNPRED_{name}_SECRET={secrets.token_urlsafe(32)}", file=f)
    bind = cfg["control_bind"] if cfg["control_bind"] != "0.0.0.0" else "127.0.0.1"
    (release / "control.env").write_text(f"INNPRED_CONTROL_AUTH={cfg['control_auth']}\n"
        f"INNPRED_CONTROL_URL=http://{bind}:{cfg['control_port']}{cfg['control_endpoint']}\n")
    link = release / "activate"
    link.symlink_to(release)
    os.replace(link, BASE / "current")
    print(f"Installed in {BASE}. Credentials: {env}", flush=True)
    if cfg["init_sys"] == "systemd":
        units = Path.home() / ".config/systemd/user"
        units.mkdir(parents=True, exist_ok=True)
        work = "%h/.local/share/innpred-mcp/current"
        common = (f"[Service]\nWorkingDirectory={work}\nEnvironmentFile=%h/.local/share/innpred-mcp/credentials.env\n"
                  f"EnvironmentFile={work}/control.env\nUMask=0077\n")
        service = "innpred-mcp.service"
        timer = "innpred-scrape.timer"
        tunnel = "innpred-tunnel.service"
        (units/service).write_text("[Unit]\nDescription=InnPRED MCP\n" + common +
            "ExecStart=/usr/bin/env python3 -m addons.mcp.server --config server.json\nRestart=on-failure\n[Install]\nWantedBy=default.target\n")
        (units/"innpred-scrape.service").write_text("[Unit]\nAfter=innpred-mcp.service\nRequires=innpred-mcp.service\n" +
            common + f"Type=oneshot\nExecStart=/bin/sh {work}/control.sh '{{\"command\":\"cycle_start\"}}'\n")
        (units/timer).write_text(f"[Unit]\nDescription=Periodic InnPRED cycles\n[Timer]\nOnActiveSec={cfg['scrape_delay']}\n"
            f"OnUnitActiveSec={cfg['scrape_delay']}\n[Install]\nWantedBy=timers.target\n")
        port = cfg[cfg["proxy_target"]+"_port"]
        (units/tunnel).write_text("[Unit]\nAfter=innpred-mcp.service\nRequires=innpred-mcp.service\n"
            f"[Service]\nExecStart=/usr/bin/env cloudflared tunnel --url http://127.0.0.1:{port}\nRestart=on-failure\n"
            "[Install]\nWantedBy=default.target\n")
        if cfg["postpone_init"]:
            return
        ctl = ["systemctl", "--user"]
        subprocess.run(ctl+["daemon-reload"], check=True)
        for name, enabled in ((service,cfg["daemonize"]), (timer,cfg["kronize_scraper"]), (tunnel,cfg["reverse_proxy"]=="cloudflared")):
            if enabled:
                subprocess.run(ctl+["enable",name], check=True)
                subprocess.run(ctl+["restart",name], check=True)
            else:
                subprocess.run(ctl+["disable","--now",name], check=True)
    if not cfg["daemonize"] and not cfg["postpone_init"]:
        for line in env.read_text().splitlines():
            key, val = line.split("=",1)
            os.environ[key] = val
        os.chdir(release)
        os.execv(sys.executable,[sys.executable,"-m","addons.mcp.server","--config","server.json"])


def main():
    cfg, dry = settings(sys.argv[1:])
    if dry:
        print(json.dumps(cfg, indent=2))
        return
    bootstrap = ('set -eu; umask 077; d=$(mktemp -d); trap \'rm -rf "$d"\' EXIT; '
                 'cd "$d"; tar xzf -; python3 -m addons.mcp.deploy --install-bundle')
    if cfg["type"] == "local":
        cmd = ["sh","-c",bootstrap]
    elif cfg["type"] == "ssh":
        cmd = ["ssh","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes","-p",str(cfg["ssh_port"])]
        if cfg["host_key"]:
            cmd += ["-i",str(Path(cfg["host_key"]).expanduser())]
        if cfg["user"]:
            cmd += ["-l",cfg["user"]]
        cmd += [cfg["address"], bootstrap]
    else:
        cmd = ["docker","exec","-i"]
        if cfg["user"]:
            cmd += ["--user",cfg["user"]]
        cmd += [cfg["address"],"sh","-c",bootstrap]
    with tempfile.TemporaryFile() as f:
        bundle(cfg,f)
        f.seek(0)
        subprocess.run(cmd,stdin=f,check=True)


if __name__ == "__main__":
    try:
        install() if sys.argv[1:] == ["--install-bundle"] else main()
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError) as exc:
        sys.exit(str(exc))
