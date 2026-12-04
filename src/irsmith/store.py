"""Job directories under the state dir, artifact handles and disk limits.

A handle `art:<job>/<name>` names the file `<state>/jobs/<job>/<name>`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import time
from pathlib import Path

from .models import ReadArtifactOutput, Signature
from .errors import IrsmithError

_JOB_ID = re.compile(r"[a-z]-[0-9a-f]{6}")
_HANDLE = re.compile(r"art:([a-z]-[0-9a-f]{6})/([\w.\-/]+)")
_SIG_ID = re.compile(r"sig:([0-9a-f]{8})")
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
MiB = 2**20


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


def tree_bytes(path: Path) -> int:
    total = 0
    with os.scandir(path) as entries:
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                total += tree_bytes(Path(entry.path))
            else:
                total += entry.stat(follow_symlinks=False).st_size
    return total


class JobDir:
    def __init__(self, path: Path):
        self.path = path
        self.id = path.name
        self.tmp = path / "tmp"

    def file(self, name: str) -> Path:
        return self.path / name

    def handle(self, name: str) -> str:
        return f"art:{self.id}/{name}"

    def bytes(self) -> int:
        return tree_bytes(self.path)

    def _meta(self) -> dict:
        return json.loads((self.path / "meta.json").read_text())

    def _update_meta(self, **changes) -> None:
        meta = self._meta() | changes
        (self.path / "meta.json").write_text(json.dumps(meta))

    def pin(self, name: str) -> None:
        """Keep `name` when the job is evicted."""
        self._update_meta(pinned=sorted({*self._meta()["pinned"], name}))

    def finish(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)
        self._update_meta(finished=time.time())


class Store:
    def __init__(self, root: Path, *, total_cap_mb: int = 10240, min_free_mb: int = 2048):
        self.root = root
        self.jobs = root / "jobs"
        self.total_cap = total_cap_mb * MiB
        self.min_free = min_free_mb * MiB
        self.signatures = root / "signatures"
        self.jobs.mkdir(parents=True, exist_ok=True)

    def new_job(self, kind: str) -> JobDir:
        self.evict()
        free = shutil.disk_usage(self.root).free
        if free < self.min_free:
            raise IrsmithError(
                "disk_quota",
                f"only {free // MiB} MiB free on the state dir's disk; at least {self.min_free // MiB} MiB is required",
                hint="free disk space or set IRSMITH_STATE_DIR to a larger disk",
            )
        while True:
            path = self.jobs / f"{kind[0]}-{secrets.token_hex(3)}"
            try:
                path.mkdir()
                break
            except FileExistsError:
                continue
        job = JobDir(path)
        job.tmp.mkdir()
        (path / "meta.json").write_text(json.dumps({"kind": kind, "created": time.time(), "pinned": []}))
        return job

    def job(self, job_id: str) -> JobDir:
        path = self.jobs / job_id
        if not _JOB_ID.fullmatch(job_id) or not path.is_dir():
            raise IrsmithError("not_found", f"no job {job_id!r}")
        return JobDir(path)

    def resolve(self, handle: str) -> Path:
        m = _HANDLE.fullmatch(handle)
        if not m or ".." in m.group(2).split("/"):
            raise IrsmithError("invalid_argument", f"not an artifact handle: {handle!r}", hint="handles look like art:r-1a2b3c/stderr.txt")
        path = self.job(m.group(1)).file(m.group(2))
        if not path.is_file():
            raise IrsmithError("not_found", f"artifact {handle} does not exist (it may have been evicted)")
        return path

    def remember_signature(self, signature: Signature, *, tool: str, github_repo: str | None,
                           stderr: str | None = None) -> None:
        """Record a signature so find_duplicates can look it up by id later."""
        self.signatures.mkdir(exist_ok=True)
        entry = {"signature": signature.model_dump(exclude_none=True), "tool": tool,
                 "github_repo": github_repo, "stderr": stderr}
        (self.signatures / f"{signature.id[4:]}.json").write_text(json.dumps(entry))

    def recall_signature(self, signature_id: str) -> dict:
        m = _SIG_ID.fullmatch(signature_id)
        path = self.signatures / f"{m.group(1)}.json" if m else None
        if path is None or not path.is_file():
            raise IrsmithError("not_found", f"no signature {signature_id!r} was seen by this state dir",
                               hint="pass stderr_handle or text instead")
        return json.loads(path.read_text())

    def usage(self) -> tuple[int, int]:
        return tree_bytes(self.jobs), sum(1 for p in self.jobs.iterdir() if p.is_dir())

    def evict(self) -> None:
        """Delete unpinned files of the oldest finished jobs until the state dir fits its cap."""
        total, _ = self.usage()
        if total <= self.total_cap:
            return
        finished = []
        for path in self.jobs.iterdir():
            try:
                meta = json.loads((path / "meta.json").read_text())
            except (OSError, ValueError):
                continue
            if meta.get("finished"):
                finished.append((meta["finished"], path, set(meta["pinned"]) | {"meta.json"}))
        for _, path, keep in sorted(finished, key=lambda f: f[0]):
            if total <= self.total_cap:
                return
            before = tree_bytes(path)
            for entry in path.iterdir():
                if entry.name not in keep:
                    shutil.rmtree(entry) if entry.is_dir() else entry.unlink()
            total -= before - tree_bytes(path)

    def read(
        self, handle: str, *, offset: int = 0, limit: int = 200, grep: str | None = None, max_bytes: int = 8000
    ) -> ReadArtifactOutput:
        path = self.resolve(handle)
        try:
            pattern = re.compile(grep) if grep else None
        except re.error as e:
            raise IrsmithError("invalid_argument", f"bad grep pattern: {e}") from None
        lines: list[str] = []
        size = 0
        next_offset = None
        total = 0
        with path.open(encoding="utf-8", errors="replace") as f:
            for number, raw in enumerate(f):
                total += 1
                if number < offset or next_offset is not None:
                    continue
                line = strip_ansi(raw.rstrip("\n"))
                if pattern and not pattern.search(line):
                    continue
                if len(lines) == limit or size + len(line) > max_bytes and lines:
                    next_offset = number
                    continue
                if len(line) > max_bytes:
                    line = line[:max_bytes] + " [line cut]"
                lines.append(f"{number + 1}:{line}" if pattern else line)
                size += len(line) + 1
        return ReadArtifactOutput(lines=lines, next_offset=next_offset, total_lines=total, truncated=next_offset is not None)
