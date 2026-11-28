"""Five-process topology: four workers, one broker; broker routes point-to-point messages."""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import queue
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from .engine import changed_enough, load_occupancy, occupancy, predict
from .scrape import collect

WORKERS = ("occupancy", "scraper", "predictor", "publisher")


def atomic_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".innpred-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def send(bus, sender: str, recipient: str, kind: str, payload: dict) -> None:
    bus.put({"from": sender, "to": recipient, "kind": kind, "payload": payload,
             "time": datetime.now(timezone.utc).isoformat()})


def broker(bus, inboxes, blotter_dir):
    directory = Path(blotter_dir)
    while True:
        message = bus.get()
        if message["kind"] == "shutdown" and message["to"] == "broker":
            break
        target = message["to"]
        if target not in inboxes:
            continue
        # Latest routed message per recipient; only the broker writes these files.
        atomic_json(directory / f"{target}.json", message)
        inboxes[target].put(message)


def read_state(config):
    if config.logistics_script:
        # Profile scripts are operator-trusted code, not untrusted scraped content.
        completed = subprocess.run([sys.executable, str(config.logistics_script)],
                                   cwd=config.profile.parent, capture_output=True, text=True,
                                   timeout=30, check=True)
        return occupancy(json.loads(completed.stdout))
    return load_occupancy(config.occupancy_file)


def worker(name, inbox, bus, config):
    last_state = None
    last_poll = 0.0
    while True:
        try:
            message = inbox.get(timeout=1 if name == "occupancy" else 30)
        except queue.Empty:
            message = None
        if message and message["kind"] == "stop":
            break
        try:
            if name == "occupancy":
                force = bool(message and message["kind"] == "tick")
                if not force and time.monotonic() - last_poll < 5:
                    continue
                last_poll = time.monotonic()
                state = read_state(config)
                if force or changed_enough(last_state, state, config):
                    send(bus, name, "scraper", "scrape", {"occupancy": state})
                last_state = state
            elif message is not None and name == "scraper" and message["kind"] == "scrape":
                snapshot = collect(config)
                send(bus, name, "predictor", "predict", {"snapshot": snapshot,
                                                          "occupancy": message["payload"]["occupancy"]})
            elif message is not None and name == "predictor" and message["kind"] == "predict":
                payload = message["payload"]
                result = predict(payload["snapshot"], payload["occupancy"], config)
                result["source"] = config.url
                result["scrape"] = payload["snapshot"]
                result["generated_at"] = datetime.now(timezone.utc).isoformat()
                send(bus, name, "publisher", "publish", result)
            elif message is not None and name == "publisher" and message["kind"] == "publish":
                atomic_json(config.output_file, message["payload"])
                send(bus, name, "supervisor", "done", {"file": str(config.output_file)})
        except Exception as exc:
            send(bus, name, "supervisor", "error", {"worker": name, "error": str(exc)})


def run(config) -> int:
    config.blotter_dir.mkdir(parents=True, exist_ok=True)
    # Ensure `bin/daemon.sh stop` drains children rather than orphaning them.
    previous_term = signal.getsignal(signal.SIGTERM)
    def on_term(signum, frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, on_term)
    # spawn avoids inheriting network/socket state from the parent.
    ctx = mp.get_context("spawn")
    bus = ctx.Queue()
    inboxes = {name: ctx.Queue() for name in (*WORKERS, "supervisor")}
    router = ctx.Process(target=broker, args=(bus, inboxes, config.blotter_dir), name="broker")
    workers = [ctx.Process(target=worker, args=(name, inboxes[name], bus, config), name=name)
               for name in WORKERS]
    processes = [router, *workers]
    for process in processes:
        process.start()
    next_tick = time.monotonic()
    status = 0
    try:
        while True:
            if any(not process.is_alive() for process in processes):
                print("A worker or broker exited unexpectedly", file=sys.stderr)
                return 1
            if time.monotonic() >= next_tick:
                send(bus, "supervisor", "occupancy", "tick", {})
                next_tick = time.monotonic() + config.interval_seconds
            try:
                notice = inboxes["supervisor"].get(timeout=min(1, max(0.01, next_tick-time.monotonic())))
            except queue.Empty:
                continue
            if notice["kind"] == "error":
                print(f"innpred: {notice['payload']}", file=sys.stderr)
                status = 1
                if config.once:
                    break
            elif notice["kind"] == "done" and config.once:
                break
    except KeyboardInterrupt:
        pass
    finally:
        for name in WORKERS:
            send(bus, "supervisor", name, "stop", {})
        for process in workers:
            process.join(timeout=3)
            if process.is_alive():
                process.terminate()
                process.join()
        send(bus, "supervisor", "broker", "shutdown", {})
        router.join(timeout=3)
        if router.is_alive():
            router.terminate()
            router.join()
        signal.signal(signal.SIGTERM, previous_term)
    return status
