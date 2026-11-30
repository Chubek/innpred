import json
import os
from datetime import datetime, timezone

from innpred.occupancy import commit_cursor, read_events


NOW = datetime(2030, 1, 1, tzinfo=timezone.utc)
BASE = {"reservations": 1, "occupied_rooms": 2, "empty_rooms": 3, "guests": 0}
OTHER = {**BASE, "reservations": 2}


def line(value):
    return json.dumps(value).encode() + b"\n"


def poll(events, cursor, baseline=BASE, **kwargs):
    return read_events(events, cursor, baseline, now=NOW, **kwargs)


def test_reversal_replay_and_commit(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    events.write_bytes(line({"occupancy": OTHER, "timestamp": "2029-12-31T23:59:59Z"}) + line(BASE))
    latest, changed, proposal = poll(events, cursor)
    assert latest == BASE and changed
    assert not cursor.exists()
    assert poll(events, cursor) == (latest, changed, proposal)
    assert commit_cursor(cursor, proposal)
    assert commit_cursor(cursor, proposal)  # duplicate commit is harmless
    assert poll(events, cursor) == (BASE, False, proposal)


def test_malformed_future_invalid_and_partial_records(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    partial = line(OTHER)[:-1]
    events.write_bytes(b"not json\n\xff\n" + line({**BASE, "reservations": True})
                       + line({**BASE, "by_date": {"not-a-date": {}}})
                       + line({"occupancy": OTHER, "timestamp": "2030-01-02T00:00:00Z"})
                       + line({"occupancy": OTHER, "timestamp": "2030-01-01T00:00:00"})
                       + partial)
    latest, changed, proposal = poll(events, cursor)
    assert latest == BASE and not changed
    assert commit_cursor(cursor, proposal)
    with events.open("ab") as stream:
        stream.write(b"\n")
    latest, changed, proposal = poll(events, cursor)
    assert latest == OTHER and changed
    assert commit_cursor(cursor, proposal)
    assert poll(events, cursor, OTHER)[1] is False


def test_truncation_regrowth_and_rotation(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    events.write_bytes(line(BASE) + line(BASE))
    _, _, old = poll(events, cursor)
    assert commit_cursor(cursor, old)
    # Same inode and longer than the old offset; anchor detects rewritten data.
    events.write_bytes(line(OTHER) * 3)
    latest, changed, new = poll(events, cursor)
    assert latest == OTHER and changed and new["offset"] > old["offset"]
    assert commit_cursor(cursor, new)
    events.write_bytes(line(BASE))
    assert poll(events, cursor, OTHER)[:2] == (BASE, True)
    events.rename(tmp_path / "old")
    events.write_bytes(line(OTHER))
    latest, changed, new = poll(events, cursor)
    assert latest == OTHER and changed and new["inode"] != old["inode"]


def test_bad_cursor_missing_files_and_invalid_commit(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    assert poll(events, cursor) == (BASE, False, None)
    events.write_bytes(line(OTHER))
    for bad in (b"invalid", b"[]", b"{}", b"x" * 5000):
        cursor.write_bytes(bad)
        assert poll(events, cursor)[:2] == (OTHER, True)
    assert not commit_cursor(cursor, {"version": 1})
    assert not commit_cursor(tmp_path / "missing" / "cursor", None)


def test_budget_and_oversized_line_recovery(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    events.write_bytes(b"x" * 300 + b"\n" + line(OTHER))
    seen = False
    for _ in range(20):
        state, changed, proposal = poll(events, cursor, max_bytes=100)
        assert commit_cursor(cursor, proposal)
        assert proposal["oversized_lines"] == 1
        if changed:
            assert state == OTHER
            seen = True
            break
    assert seen


def test_budget_boundary_preserves_valid_record(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    events.write_bytes(line(BASE) + line(OTHER))
    latest, changed, proposal = poll(events, cursor, max_bytes=len(line(BASE)) + 10)
    assert latest == BASE and not changed
    assert proposal["offset"] == len(line(BASE))
    assert commit_cursor(cursor, proposal)
    assert poll(events, cursor, max_bytes=len(line(BASE)) + 10)[:2] == (OTHER, True)


def test_retained_rotations_recover_unread_records_in_order(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    events.write_bytes(line(BASE))
    assert commit_cursor(cursor, poll(events, cursor)[2])
    with events.open("ab") as stream:
        stream.write(line(OTHER))
    events.rename(tmp_path / "events.2")
    (tmp_path / "events.1").write_bytes(line(BASE))
    events.write_bytes(line(BASE))
    latest, changed, proposal = poll(events, cursor)
    assert latest == BASE and changed  # reversal occurred across retained files
    assert proposal["inode"] == events.stat().st_ino
    assert poll(events, cursor) == (latest, changed, proposal)
    assert commit_cursor(cursor, proposal)
    assert poll(events, cursor) == (BASE, False, proposal)


def test_rotation_budget_cursor_resumes_old_inode(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    events.write_bytes(line(BASE))
    assert commit_cursor(cursor, poll(events, cursor)[2])
    with events.open("ab") as stream:
        stream.write(line(OTHER) * 3)
    events.rename(tmp_path / "events.1")
    events.write_bytes(line(BASE))
    latest, changed, proposal = poll(events, cursor, max_bytes=len(line(OTHER)))
    assert latest == OTHER and changed
    assert proposal["inode"] == (tmp_path / "events.1").stat().st_ino
    assert commit_cursor(cursor, proposal)
    latest, changed, proposal = poll(events, cursor, max_bytes=1024)
    assert latest == BASE and changed
    assert proposal["inode"] == events.stat().st_ino


def test_separate_line_limit_and_active_partial(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    events.write_bytes(b"x" * 150 + b"\n" + line(OTHER)[:-1])
    latest, changed, proposal = poll(events, cursor, max_bytes=1024, max_line_bytes=100)
    assert latest == BASE and not changed and proposal["oversized_lines"] == 1
    assert commit_cursor(cursor, proposal)
    with events.open("ab") as stream:
        stream.write(b"\n")
    latest, changed, proposal = poll(events, cursor, max_bytes=1024, max_line_bytes=100)
    assert latest == OTHER and changed and proposal["oversized_lines"] == 1


def test_no_write_until_commit_and_never_writes_journal(tmp_path):
    events, cursor = tmp_path / "events", tmp_path / "cursor"
    data = line(OTHER)
    events.write_bytes(data)
    _, _, proposal = poll(events, cursor)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["events"]
    assert commit_cursor(cursor, proposal)
    assert events.read_bytes() == data
    assert os.stat(events).st_size == len(data)
