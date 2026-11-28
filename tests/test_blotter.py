"""MMap ring, fcntl serialization, CRC rejection and wrap behavior."""
from __future__ import annotations

import mmap
import multiprocessing as mp
import os
from pathlib import Path

import pytest

from innpred.blotter import Blotter, _HEADER, _SLOT


def test_append_read_order_limit_and_reopen(tmp_path: Path):
    directory = tmp_path / "ring"
    blotter = Blotter(directory, slots=8, slot_size=256)
    assert blotter.append({"event": "first", "value": 1}) == 1
    assert blotter.append({"event": "second", "value": 2}) == 2
    assert [row["event"] for row in blotter.read()] == ["first", "second"]
    assert [row["event"] for row in blotter.read(limit=1)] == ["second"]
    assert blotter.read(limit=0) == []
    blotter.close()
    with pytest.raises(ValueError):
        blotter.read()

    reopened = Blotter(directory, slots=8, slot_size=256)
    assert [row["value"] for row in reopened.read(limit=10)] == [1, 2]
    reopened.clear()
    assert reopened.read() == []
    assert reopened.append({"event": "after-clear"}) == 1
    reopened.close()


def test_ring_wraps_and_returns_newest_slots(tmp_path: Path):
    blotter = Blotter(tmp_path / "wrap", slots=3, slot_size=256)
    for index in range(6):
        blotter.append({"event": "tick", "index": index})
    rows = blotter.read(limit=100)
    assert [row["index"] for row in rows] == [3, 4, 5]
    assert [row["index"] for row in blotter.read(limit=2)] == [4, 5]
    blotter.close()


def test_crc_corruption_is_skipped(tmp_path: Path):
    directory = tmp_path / "crc"
    blotter = Blotter(directory, slots=2, slot_size=256)
    blotter.append({"event": "corrupt-me", "payload": "abcdef"})
    blotter.close()
    target = directory / "blotter.mmap"
    size = _HEADER.size + 2 * 256
    with target.open("r+b") as stream:
        mapping = mmap.mmap(stream.fileno(), size)
        try:
            offset = _HEADER.size + _SLOT.size
            mapping[offset] ^= 0xFF
            mapping.flush()
        finally:
            mapping.close()
    reopened = Blotter(directory, slots=2, slot_size=256)
    assert reopened.read() == []
    reopened.close()


def test_oversized_record_is_bounded_and_json(tmp_path: Path):
    blotter = Blotter(tmp_path / "truncate", slots=2, slot_size=256)
    blotter.append({"event": "x" * 10_000, "cycle_id": "c" * 2_000,
                    "detail": {"blob": "y" * 10_000}})
    rows = blotter.read(limit=1)
    assert len(rows) == 1
    row = rows[0]
    assert row["truncated"] is True
    assert len(row.get("event", "")) <= 128
    assert row["original_bytes"] > 256 - _SLOT.size
    assert "detail" not in row
    blotter.close()


def test_invalid_options_and_name(tmp_path: Path):
    with pytest.raises(ValueError):
        Blotter(tmp_path / "bad", name="../escape")
    with pytest.raises(ValueError):
        Blotter(tmp_path / "bad", slots=0)
    with pytest.raises(ValueError):
        Blotter(tmp_path / "bad", slot_size=4)


def _append_from_process(directory: str, count: int, worker: int) -> None:
    blotter = Blotter(Path(directory), slots=256, slot_size=512)
    try:
        for index in range(count):
            blotter.append({"event": "concurrent", "worker": worker, "index": index})
    finally:
        blotter.close()


def test_fcntl_serializes_processes(tmp_path: Path):
    if "fork" not in mp.get_all_start_methods():
        pytest.skip("fork start method unavailable")
    directory = tmp_path / "concurrent"
    Blotter(directory, slots=256, slot_size=512).close()
    context = mp.get_context("fork")
    processes = [context.Process(target=_append_from_process, args=(str(directory), 20, index))
                 for index in range(4)]
    for process in processes:
        process.start()
    for process in processes:
        process.join(15)
        assert process.exitcode == 0
    blotter = Blotter(directory, slots=256, slot_size=512)
    rows = blotter.read(limit=200)
    blotter.close()
    assert len(rows) == 80
    assert len({(row["worker"], row["index"]) for row in rows}) == 80
