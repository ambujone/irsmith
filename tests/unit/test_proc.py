import json
import os
import subprocess
import sys
import time
from pathlib import Path

import anyio
import pytest

from irsmith.proc import GroupRegistry, Limits, reap_orphans, run

from ..conftest import FAKES

pytestmark = pytest.mark.anyio
FAKE_OPT = [sys.executable, str(FAKES / "fake_opt.py")]


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # A zombie still answers kill(0) until its parent reaps it.
    state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


def wait_dead(pid: int, timeout: float = 5) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not alive(pid):
            return True
        time.sleep(0.05)
    return False


async def fake_run(tmp_path: Path, marker: str, limits: Limits, **env: str):
    source = tmp_path / "in.ll"
    source.write_text(f"; {marker}\n")
    full_env = {"PATH": os.environ["PATH"], "FAKE_PID_FILE": str(tmp_path / "pid")} | env
    return await run([*FAKE_OPT, str(source)], cwd=tmp_path, env=full_env, limits=limits,
                     stdout=tmp_path / "out.txt", stderr=tmp_path / "err.txt")


async def test_clean_run_records_output(tmp_path):
    result = await fake_run(tmp_path, "hello", Limits(timeout_s=10))
    assert (result.exit_code, result.signal, result.timed_out) == (0, None, False)
    assert (tmp_path / "out.txt").read_text() == "; hello\n"


async def test_signal_is_reported(tmp_path):
    result = await fake_run(tmp_path, "@trigger MARK", Limits(timeout_s=10))
    assert result.exit_code is None and result.signal == 6
    assert "Assertion `" in (tmp_path / "err.txt").read_text()


async def test_timeout_kills_grandchild(tmp_path):
    result = await fake_run(tmp_path, "SPAWN_GRANDCHILD", Limits(timeout_s=1.5, grace_s=0.5))
    assert result.timed_out
    assert wait_dead(int((tmp_path / "pid").read_text()))


async def test_timeout_kills_child_that_left_the_group(tmp_path):
    result = await fake_run(tmp_path, "SPAWN_ESCAPEE", Limits(timeout_s=1.5, poll_s=0.2, grace_s=0.5))
    assert result.timed_out
    assert wait_dead(int((tmp_path / "pid").read_text()))


async def test_cancel_kills_tree(tmp_path):
    with anyio.move_on_after(1.5):
        await fake_run(tmp_path, "SPAWN_GRANDCHILD", Limits(timeout_s=60, grace_s=0.5))
    assert wait_dead(int((tmp_path / "pid").read_text()))


async def test_memory_limit_kills(tmp_path):
    result = await fake_run(tmp_path, "ALLOC", Limits(timeout_s=30, memory_mb=300, poll_s=0.2, grace_s=0.5))
    assert result.oom_killed and not result.timed_out
    assert result.peak_rss_mb and result.peak_rss_mb > 300


async def test_output_is_capped(tmp_path):
    result = await fake_run(tmp_path, "FLOOD", Limits(timeout_s=20, output_cap=1 << 20))
    assert result.truncated and result.exit_code == 0
    data = (tmp_path / "out.txt").read_bytes()
    assert data.startswith(b"y" * (1 << 20))
    assert data.endswith(b"[irsmith: output truncated, 19922944 bytes dropped]\n")


async def test_missing_executable_exits_127(tmp_path):
    result = await run(["/nonexistent/tool"], cwd=tmp_path, env={}, limits=Limits(timeout_s=5),
                       stdout=tmp_path / "o", stderr=tmp_path / "e")
    assert result.exit_code == 127
    assert "cannot execute /nonexistent/tool" in (tmp_path / "e").read_text()


async def test_orphans_of_dead_server_are_reaped(tmp_path):
    procs = tmp_path / "procs"
    registry = await GroupRegistry.create(procs)
    orphan = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=True)
    try:
        await registry.add(orphan.pid, ["sleep"])
        data = json.loads(registry.path.read_text())
        data["owner"] = {"pid": 999999, "start": "Thu Jan  1 00:00:00 1970"}
        registry.path.write_text(json.dumps(data))
        assert await reap_orphans(procs) == 1
        assert orphan.wait(timeout=5) == -9
        assert not registry.path.exists()
    finally:
        orphan.kill()


async def test_live_server_groups_are_kept(tmp_path):
    procs = tmp_path / "procs"
    registry = await GroupRegistry.create(procs)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], start_new_session=True)
    try:
        await registry.add(child.pid, ["sleep"])
        assert await reap_orphans(procs) == 0
        assert child.poll() is None
    finally:
        child.kill()
        child.wait()
