"""Git access for bisect: refusal checks, HEAD restore, and the per-repository lock and session file.

Every git command runs shielded from cancellation, so a cancelled job never
kills git halfway through a checkout and leaves index.lock behind.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path

import anyio

from ..errors import IrsmithError

GIT_TIMEOUT_S = 600
_ENV = ("PATH", "HOME", "LANG")
_IN_PROGRESS = (("BISECT_START", "a bisect"), ("rebase-merge", "a rebase"), ("rebase-apply", "a rebase or am"),
                ("MERGE_HEAD", "a merge"), ("CHERRY_PICK_HEAD", "a cherry-pick"), ("REVERT_HEAD", "a revert"))


@dataclass(frozen=True)
class Head:
    branch: str | None
    sha: str

    @property
    def label(self) -> str:
        return self.branch or self.sha[:12]


class Git:
    def __init__(self, repo: Path):
        self.repo = repo
        self.env = {k: v for k, v in os.environ.items() if k in _ENV} | {"LC_ALL": "C", "GIT_TERMINAL_PROMPT": "0"}

    async def run(self, *args: str, check: bool = True) -> tuple[int, str]:
        """Run git and return (exit code, stdout plus stderr)."""
        with anyio.CancelScope(shield=True):
            with anyio.fail_after(GIT_TIMEOUT_S):
                result = await anyio.run_process(["git", "-C", str(self.repo), *args], env=self.env, check=False)
        out = (result.stdout + result.stderr).decode(errors="replace").strip()
        if check and result.returncode != 0:
            last = (out.splitlines() or ["no output"])[-1]
            raise IrsmithError("internal", f"git {' '.join(args[:2])} failed: {last}")
        return result.returncode, out

    async def out(self, *args: str) -> str:
        return (await self.run(*args))[1]

    async def git_dir(self) -> Path:
        return Path(await self.out("rev-parse", "--absolute-git-dir"))

    async def head(self) -> Head:
        code, ref = await self.run("symbolic-ref", "-q", "--short", "HEAD", check=False)
        return Head(branch=ref if code == 0 else None, sha=await self.out("rev-parse", "HEAD"))

    async def changes(self) -> str:
        return await self.out("status", "--porcelain", "--untracked-files=no")

    async def in_progress(self) -> str | None:
        git_dir = await self.git_dir()
        return next((what for name, what in _IN_PROGRESS if (git_dir / name).exists()), None)

    async def commit(self, rev: str) -> str:
        code, sha = await self.run("rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
        if code != 0:
            raise IrsmithError("invalid_argument", f"{rev!r} is not a commit in {self.repo}")
        return sha

    async def bisect_range(self) -> tuple[str, list[str], list[str]]:
        """Read the bisect state from its refs: the current new commit, the commits that may
        still be the first new one (new included), and those of them not yet tested.

        Reading refs/bisect/ instead of `git bisect` messages keeps this independent of the
        git version and its wording.
        """
        new, olds, skips = "", [], set()
        for line in (await self.out("for-each-ref", "--format=%(refname) %(objectname)", "refs/bisect/")).splitlines():
            ref, sha = line.split()
            if ref == "refs/bisect/new":
                new = sha
            elif ref.startswith("refs/bisect/old-"):
                olds.append(sha)
            elif ref.startswith("refs/bisect/skip-"):
                skips.add(sha)
        remaining = (await self.out("rev-list", new, "--not", *olds)).splitlines()
        return new, remaining, [sha for sha in remaining if sha != new and sha not in skips]

    async def is_ancestor(self, old: str, new: str) -> bool:
        return (await self.run("merge-base", "--is-ancestor", old, new, check=False))[0] == 0

    async def switch(self, target: str, *, detach: bool) -> None:
        if detach:
            await self.run("switch", "-q", "--detach", target)
        else:
            await self.run("switch", "-q", "--no-guess", target)
        if (self.repo / ".gitmodules").exists():
            await self.run("submodule", "update", "-q")

    async def restore(self, head: Head) -> str | None:
        """End irsmith's bisect and put HEAD back. Returns why HEAD was left alone, or None when it is restored.

        The bisect runs with --no-checkout, so `git bisect reset` only removes
        the bisect state and never touches the working tree.
        """
        if (await self.git_dir() / "BISECT_START").exists():
            await self.run("bisect", "reset")
        if await self.changes():
            return "the working tree has changes"
        if await self.head() != head:
            await self.switch(head.branch or head.sha, detach=head.branch is None)
        now = await self.head()
        return None if now == head else f"HEAD is {now.label} after the restore, not {head.label}"


class RepoLock:
    """One bisect per repository, across servers: a flock plus a session file a later server can restore from."""

    def __init__(self, state_dir: Path, repo: Path):
        self.repo = repo
        key = hashlib.sha1(str(repo.resolve()).encode()).hexdigest()[:12]
        directory = state_dir / "bisect"
        directory.mkdir(parents=True, exist_ok=True)
        self.lock_path = directory / f"{key}.lock"
        self.session = directory / f"{key}.json"
        self.fd: int | None = None

    def acquire(self) -> bool:
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        self.fd = fd
        return True

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def save(self, head: Head, job: str) -> None:
        data = {"repo": str(self.repo), "branch": head.branch, "sha": head.sha, "job": job, "time": time.time()}
        self.session.write_text(json.dumps(data))

    def clear(self) -> None:
        self.session.unlink(missing_ok=True)

    async def recover(self, git: Git) -> str | None:
        """Restore HEAD for a bisect whose server died. Call with the lock held."""
        try:
            data = json.loads(self.session.read_text())
        except (OSError, ValueError):
            self.clear()
            return None
        head = Head(branch=data["branch"], sha=data["sha"])
        start = await git.git_dir() / "BISECT_START"
        if not start.exists() or start.read_text().strip() not in (head.branch, head.sha):
            self.clear()  # not our bisect any more: the user has moved on
            return None
        why = await git.restore(head)
        self.clear()
        if why:
            return f"an interrupted irsmith bisect was cleaned up, but HEAD was not restored to {head.label}: {why}"
        return f"restored {head.label} after an interrupted irsmith bisect"


async def recover_sessions(state_dir: Path) -> list[str]:
    """Restore repositories left mid-bisect by servers that died. Run at startup."""
    notes = []
    directory = state_dir / "bisect"
    for session in sorted(directory.glob("*.json")) if directory.is_dir() else []:
        try:
            repo = Path(json.loads(session.read_text())["repo"])
        except (OSError, ValueError, KeyError):
            session.unlink(missing_ok=True)
            continue
        if not repo.is_dir():
            session.unlink(missing_ok=True)
            continue
        lock = RepoLock(state_dir, repo)
        if not lock.acquire():
            continue
        try:
            if note := await lock.recover(Git(repo)):
                notes.append(note)
        except IrsmithError as e:
            notes.append(f"{repo}: {e.info.message}")
        finally:
            lock.release()
    return notes
