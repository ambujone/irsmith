"""Run tools in their own process group with time, memory and output limits.

Every child starts through `limits_exec` in a new session, so the whole tree
can be signalled as one group. Memory is watched by sampling `ps`, because
macOS ignores RLIMIT_AS. Descendants that leave the group with setsid() are
found through the ppid chain while their parent is alive and remembered by
(pid, start time) so they can still be killed after it exits.
"""

from __future__ import annotations

import functools
import hashlib
import json
import mmap
import os
import shutil
import signal
import subprocess
import sys
import time
from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

import anyio
from anyio.abc import ByteReceiveStream, Process

PS = shutil.which("ps") or "/bin/ps"
_PS_ENV = {"LC_ALL": "C", "PATH": "/bin:/usr/bin"}


@dataclass(frozen=True)
class Limits:
    timeout_s: float = 120.0
    memory_mb: int = 8192
    cpu_s: int | None = None
    output_cap: int = 64 * 2**20
    poll_s: float = 1.0
    grace_s: float = 2.0


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None
    signal: int | None
    timed_out: bool
    oom_killed: bool
    duration_s: float
    peak_rss_mb: float | None
    stdout: Path
    stderr: Path
    truncated: bool


@dataclass(frozen=True)
class ProcInfo:
    pid: int
    ppid: int
    pgid: int
    rss_kb: int
    start: str


async def process_table() -> dict[int, ProcInfo]:
    result = await anyio.run_process([PS, "-A", "-o", "pid=,ppid=,pgid=,rss=,lstart="], env=_PS_ENV, check=False)
    table = {}
    for line in result.stdout.decode(errors="replace").splitlines():
        fields = line.split(None, 4)
        if len(fields) == 5 and fields[0].isdigit():
            pid, ppid, pgid, rss = map(int, fields[:4])
            table[pid] = ProcInfo(pid, ppid, pgid, rss, " ".join(fields[4].split()))
    return table


def family(table: dict[int, ProcInfo], root: int, known: dict[int, str]) -> dict[int, str]:
    """Live processes of the run started as `root`, as {pid: start time}.

    That is the process group, previously seen members that are still the same
    process, and all descendants of either.
    """
    children: dict[int, list[int]] = defaultdict(list)
    for p in table.values():
        children[p.ppid].append(p.pid)
    members = {p.pid for p in table.values() if p.pgid == root}
    members |= {pid for pid, start in known.items() if pid in table and table[pid].start == start}
    pending = list(members)
    while pending:
        for child in children[pending.pop()]:
            if child not in members:
                members.add(child)
                pending.append(child)
    return {pid: table[pid].start for pid in members}


def _signal(root: int, pids: dict[int, str], sig: int) -> None:
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(root, sig)
    for pid in pids:
        with suppress(ProcessLookupError, PermissionError):
            os.kill(pid, sig)


class _Tree:
    def __init__(self, proc: Process, limits: Limits):
        self.proc = proc
        self.root = proc.pid
        self.limits = limits
        self.known: dict[int, str] = {}
        self.peak_kb = 0
        self.oom = False

    async def refresh(self) -> dict[int, ProcInfo]:
        table = await process_table()
        self.known = family(table, self.root, self.known)
        return table

    async def terminate(self) -> None:
        await self.refresh()
        _signal(self.root, self.known, signal.SIGTERM)
        with anyio.move_on_after(self.limits.grace_s):
            await self.proc.wait()
        await self.kill_rest()
        await self.proc.wait()

    async def kill_rest(self) -> None:
        await self.refresh()
        _signal(self.root, self.known, signal.SIGKILL)

    def may_have_rest(self) -> bool:
        if set(self.known) - {self.root}:
            return True
        try:
            os.killpg(self.root, 0)
        except (ProcessLookupError, PermissionError):
            return False
        return True

    async def watch_memory(self) -> None:
        limit_kb = self.limits.memory_mb * 1024
        while True:
            await anyio.sleep(self.limits.poll_s)
            table = await self.refresh()
            rss = sum(table[pid].rss_kb for pid in self.known)
            self.peak_kb = max(self.peak_kb, rss)
            if rss > limit_kb:
                self.oom = True
                await self.terminate()
                return


async def _copy(stream: ByteReceiveStream, path: Path, cap: int) -> bool:
    written = dropped = 0
    with path.open("wb") as f:
        async for chunk in stream:
            keep = chunk[: max(cap - written, 0)]
            f.write(keep)
            written += len(keep)
            dropped += len(chunk) - len(keep)
        if dropped:
            f.write(f"\n[irsmith: output truncated, {dropped} bytes dropped]\n".encode())
    return dropped > 0


@functools.cache
def _is_asan(path: str, mtime_ns: int) -> bool:
    with open(path, "rb") as f, mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ) as m:
        return m.find(b"__asan_init") != -1


def _shim_flags(tool: str, limits: Limits) -> list[str]:
    flags = []
    if limits.cpu_s:
        flags += ["--cpu", str(limits.cpu_s)]
    path = shutil.which(tool)
    if sys.platform == "linux" and path and not _is_asan(path, os.stat(path).st_mtime_ns):
        flags += ["--as-mb", str(limits.memory_mb)]
    return flags


async def run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str],
    limits: Limits,
    stdout: Path,
    stderr: Path,
    stdin: Path | None = None,
    registry: GroupRegistry | None = None,
) -> RunResult:
    shim = [sys.executable, "-I", "-m", "irsmith.limits_exec", *_shim_flags(argv[0], limits), "--", *argv]
    started = time.monotonic()
    with open(stdin or os.devnull, "rb") as stdin_file:
        proc = await anyio.open_process(
            shim,
            stdin=stdin_file,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=cwd,
            env=env,
            start_new_session=True,
        )
    tree = _Tree(proc, limits)
    truncated = timed_out = False
    try:
        if registry:
            await registry.add(proc.pid, argv)

        async def copy(stream: ByteReceiveStream | None, path: Path) -> None:
            nonlocal truncated
            assert stream is not None
            truncated |= await _copy(stream, path, limits.output_cap)

        async with anyio.create_task_group() as outer:
            outer.start_soon(tree.watch_memory)
            async with anyio.create_task_group() as io:
                io.start_soon(copy, proc.stdout, stdout)
                io.start_soon(copy, proc.stderr, stderr)
                with anyio.move_on_after(limits.timeout_s):
                    await proc.wait()
                if proc.returncode is None:
                    timed_out = True
                    await tree.terminate()
                if tree.may_have_rest():
                    await tree.kill_rest()
                # A survivor outside our reach may still hold the pipes open.
                io.cancel_scope.deadline = anyio.current_time() + limits.grace_s
            outer.cancel_scope.cancel()
    finally:
        with anyio.CancelScope(shield=True):
            if proc.returncode is None:
                await tree.terminate()
            elif tree.may_have_rest():
                await tree.kill_rest()
            await proc.aclose()
            if registry:
                registry.remove(proc.pid)

    code = proc.returncode
    assert code is not None
    return RunResult(
        exit_code=code if code >= 0 else None,
        signal=-code if code < 0 else None,
        timed_out=timed_out,
        oom_killed=tree.oom,
        duration_s=round(time.monotonic() - started, 3),
        peak_rss_mb=round(tree.peak_kb / 1024, 1) if tree.peak_kb else None,
        stdout=stdout,
        stderr=stderr,
        truncated=truncated,
    )


async def start_time(pid: int) -> str | None:
    result = await anyio.run_process([PS, "-o", "lstart=", "-p", str(pid)], env=_PS_ENV, check=False)
    text = " ".join(result.stdout.decode().split())
    return text or None


class GroupRegistry:
    """Records this server's live process groups in `<dir>/<server pid>.json`.

    A server that starts later kills the groups of servers that died without
    cleaning up (see `reap_orphans`).
    """

    def __init__(self, directory: Path, owner_start: str | None):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / f"{os.getpid()}.json"
        self.owner = {"pid": os.getpid(), "start": owner_start}
        self.groups: dict[int, dict] = {}

    @classmethod
    async def create(cls, directory: Path) -> GroupRegistry:
        return cls(directory, await start_time(os.getpid()))

    async def add(self, pid: int, argv: list[str]) -> None:
        digest = hashlib.sha1(json.dumps(argv).encode()).hexdigest()[:12]
        self.groups[pid] = {"pid": pid, "pgid": pid, "start": await start_time(pid), "argv_hash": digest}
        self._save()

    def remove(self, pid: int) -> None:
        if self.groups.pop(pid, None) is not None:
            self._save()

    def kill_all(self) -> None:
        """Last-resort synchronous cleanup for interpreter shutdown."""
        for group in self.groups.values():
            with suppress(ProcessLookupError, PermissionError):
                os.killpg(group["pgid"], signal.SIGKILL)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"owner": self.owner, "groups": list(self.groups.values())}))
        tmp.replace(self.path)


async def reap_orphans(directory: Path) -> int:
    """Kill groups left by servers that are no longer running. Returns how many were killed."""
    if not directory.is_dir():
        return 0
    table = await process_table()

    def alive(entry: dict) -> bool:
        p = table.get(entry["pid"])
        return p is not None and entry.get("start") is not None and p.start == entry["start"]

    killed = 0
    for path in directory.glob("*.json"):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            path.unlink(missing_ok=True)
            continue
        if alive(data["owner"]):
            continue
        for group in data["groups"]:
            if alive(group):
                with suppress(ProcessLookupError, PermissionError):
                    os.killpg(group["pgid"], signal.SIGKILL)
                    killed += 1
        path.unlink(missing_ok=True)
    return killed
