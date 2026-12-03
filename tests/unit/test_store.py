import json

import pytest

from irsmith.errors import IrsmithError
from irsmith.store import Store


def test_handles_and_read(tmp_path):
    store = Store(tmp_path, min_free_mb=1)
    job = store.new_job("run")
    job.file("log.txt").write_text("".join(f"\x1b[31mline {i}\x1b[0m\n" for i in range(10)))
    out = store.read(job.handle("log.txt"), offset=2, limit=3)
    assert out.lines == ["line 2", "line 3", "line 4"]
    assert (out.next_offset, out.total_lines, out.truncated) == (5, 10, True)
    out = store.read(job.handle("log.txt"), grep=r"line [79]")
    assert out.lines == ["8:line 7", "10:line 9"] and not out.truncated


def test_read_respects_max_bytes(tmp_path):
    store = Store(tmp_path, min_free_mb=1)
    job = store.new_job("run")
    job.file("big").write_text("x" * 300 + "\n" + "y" * 300 + "\n")
    out = store.read(job.handle("big"), max_bytes=400)
    assert out.lines == ["x" * 300] and out.next_offset == 1


@pytest.mark.parametrize("handle", ["art:r-123456/../../etc/passwd", "/etc/passwd", "art:../x/y", "art:r-zzzzzz/a"])
def test_bad_handles_are_rejected(tmp_path, handle):
    with pytest.raises(IrsmithError) as e:
        Store(tmp_path, min_free_mb=1).resolve(handle)
    assert e.value.info.code in ("invalid_argument", "not_found")


def test_eviction_keeps_pinned_files_and_running_jobs(tmp_path):
    store = Store(tmp_path, total_cap_mb=1, min_free_mb=1)
    old, running = store.new_job("reduce"), store.new_job("run")
    for job in (old, running):
        job.file("big").write_bytes(b"0" * 700_000)
    old.file("reduced.ll").write_text("define void @f() { ret void }\n")
    old.pin("reduced.ll")
    old.finish()
    store.new_job("run")
    assert not old.file("big").exists() and old.file("reduced.ll").exists()
    assert running.file("big").exists()
    assert json.loads(old.file("meta.json").read_text())["pinned"] == ["reduced.ll"]


def test_low_disk_is_refused(tmp_path):
    with pytest.raises(IrsmithError) as e:
        Store(tmp_path, min_free_mb=10**9).new_job("run")
    assert e.value.info.code == "disk_quota"
