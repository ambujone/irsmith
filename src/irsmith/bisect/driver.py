"""The `bisect` tool: find the commit that introduced (or fixed) a crash, using the user's own build.

Refuses to start on a dirty tree, during another bisect, rebase or merge, or
with a build that is not Ninja. Bisects with `git bisect --no-checkout` and
checks out each commit itself, after checking that the tree is still clean.
Whatever happens, HEAD and the branch are restored at the end.
"""

from __future__ import annotations

import math
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import anyio

from ..app import App, existing_file, refuse_plugins, substitute
from ..config import Toolchain
from ..errors import IrsmithError
from ..jobs import Job
from ..models import BisectOracle, BisectResult, BisectStep, CommitInfo, Signature
from ..oracle.check import REJECT
from ..oracle.spec import classify
from ..proc import RunResult
from ..signature.normalize import signature_key
from ..signature.report import CrashReport
from .git import Git, Head, RepoLock

Outcome = Literal["bad", "good", "skip"]


@dataclass
class Bisection:
    """What the search found. Kept apart from the restore, which runs whatever happens."""

    old: str
    new: str
    estimated_steps: int
    steps: list[BisectStep] = field(default_factory=list)
    found: str | None = None
    candidates: list[str] = field(default_factory=list)
    report: CrashReport | None = None
    notes: list[str] = field(default_factory=list)


def _toolchain(app: App, name: str) -> Toolchain:
    chain = next((t for t in app.config.toolchains if t.name == name), None)
    if chain is None:
        raise IrsmithError("tool_not_found", f"no toolchain named {name!r}", hint="run doctor to list toolchains")
    if chain.build_dir is None or chain.source_dir is None:
        raise IrsmithError("unsupported_input", f"toolchain {name!r} has no CMake build dir with a source dir",
                           hint="bisect needs a toolchain configured with build_dir")
    if chain.generator != "Ninja":
        raise IrsmithError("unsupported_input", f"the build in {chain.build_dir} uses {chain.generator!r}, not Ninja",
                           hint="bisect drives ninja. Configure a build with cmake -G Ninja.")
    return chain


class _Run:
    def __init__(self, app: App, job: Job, chain: Toolchain, command: list[str], input: Path, oracle: BisectOracle,
                 find: str, targets: list[str], max_build_s: float, git: Git):
        self.app, self.job, self.chain, self.oracle, self.git = app, job, chain, oracle, git
        self.find, self.targets, self.max_build_s = find, targets, max_build_s
        self.make = chain.make_program or Path(shutil.which("ninja") or "ninja")
        work = job.dir
        values = {"input": str(input), "out": str(work.file("out")), "tmp": str(work.tmp)}
        template = oracle.custom_command if oracle.kind == "custom" else command
        assert template
        self.argv = [template[0], *substitute(template[1:], values)]
        self.env: dict[str, str] = {"LLVM_DISABLE_SYMBOLIZATION": "1"}
        self.expect: str | None = None
        self.report: CrashReport | None = None
        self.built_other = False
        self.count = 0
        self.fraction: float | None = None

    def exe(self) -> Path:
        built = self.chain.bin / self.argv[0]
        if built.exists() or self.oracle.kind != "custom":
            return built
        return self.app.config.resolve(self.argv[0])[1]

    async def build(self, name: str) -> RunResult:
        argv = [str(self.make), "-C", str(self.chain.build_dir), "-l", str(os.cpu_count() or 4), *self.targets]
        return await self.app.run_tool(self.job.dir, argv, toolchain=None, name=name, timeout_s=self.max_build_s)

    async def check(self) -> tuple[RunResult, CrashReport]:
        result = await self.app.run_tool(self.job.dir, [str(self.exe()), *self.argv[1:]], toolchain=self.chain,
                                         name=f"step{self.count}", env=self.env)
        return result, classify(result)

    def judge(self, result: RunResult, report: CrashReport) -> tuple[Outcome, str | None]:
        if result.timed_out or result.oom_killed:
            return "skip", report.kind
        if self.oracle.kind == "custom":
            return ("bad" if result.exit_code == 0 else "good"), None
        if self.oracle.kind == "exit_nonzero":
            return ("good" if result.exit_code == 0 else "bad"), None
        if report.kind == "clean":
            return "good", None
        if report.kind in REJECT:
            return "skip", report.kind
        if self.expect is None or signature_key(report, self.oracle.match) == self.expect:
            return "bad", None
        return "skip", "other_signature"

    async def test(self, sha: str, head: Head) -> BisectStep:
        """Check out, build and test one commit."""
        self.count += 1
        if changes := await self.git.changes():
            here = await self.git.head()
            switch = f"git switch {head.branch}" if head.branch else f"git switch --detach {head.sha[:12]}"
            raise IrsmithError(
                "dirty_tree", f"the working tree changed during the bisect: {changes.splitlines()[0].strip()}",
                hint=f"irsmith stopped without checking anything out. HEAD is at {here.label} with your changes. "
                     f"It started from {head.label}: commit or stash the changes, then {switch}.")
        if (await self.git.head()).sha != sha:
            await self.git.switch(sha, detach=True)
        self.built_other |= sha != head.sha
        self.job.report("building", self.fraction, f"step {self.count}: {sha[:12]}")
        build = await self.build(f"build{self.count}")
        build_s = round(build.duration_s, 1)
        if build.timed_out:
            return BisectStep(sha=sha[:12], build_s=build_s, outcome="skip", reason="build_timeout")
        if build.exit_code != 0:
            return BisectStep(sha=sha[:12], build_s=build_s, outcome="skip", reason="build_failed")
        self.job.report("testing", self.fraction, f"step {self.count}: {sha[:12]}")
        result, report = await self.check()
        if self.oracle.kind == "crash" and self.expect is None:
            if report.message is None and report.kind not in ("clean", "timeout", "oom"):
                self.env = {}  # the key will use frames, so symbolize them
                result, report = await self.check()
            self.report = report
        outcome, reason = self.judge(result, report)
        return BisectStep(sha=sha[:12], build_s=build_s, outcome=outcome, reason=reason)


async def _search(run: _Run, head: Head, bad: str, old: str, new: str, max_steps: int, estimated: int) -> Bisection:
    git, found = run.git, Bisection(old=old, new=new, estimated_steps=estimated)

    endpoint = await run.test(bad, head)
    found.steps.append(endpoint)
    if endpoint.outcome != "bad":
        raise IrsmithError("not_reproducible", f"the bug does not show at bad ({bad[:12]}): the step was "
                           f"{endpoint.outcome}{' (' + endpoint.reason + ')' if endpoint.reason else ''}",
                           hint=f"see {run.job.dir.handle('build1.stdout')} and {run.job.dir.handle('step1.stderr')}")
    if run.oracle.kind == "crash":
        found.report = run.report
        run.expect = signature_key(run.report, run.oracle.match)

    await git.run("bisect", "start", "--term-old=old", "--term-new=new", "--no-checkout", new, old)
    while True:
        first_new, remaining, untested = await git.bisect_range()
        if not untested:
            if remaining == [first_new]:
                found.found = first_new
            else:
                found.candidates = [sha[:12] for sha in remaining]
            return found
        if len(found.steps) > max_steps:
            found.notes.append(f"stopped after max_steps={max_steps}: the change is after {found.old[:12]} "
                               f"and at or before {found.new[:12]}")
            return found
        sha = await git.out("rev-parse", "BISECT_HEAD")
        run.fraction = round(min(1.0, (len(found.steps) - 1) / max(estimated, 1)), 2)
        step = await run.test(sha, head)
        found.steps.append(step)
        term = "skip" if step.outcome == "skip" else ("new" if (step.outcome == "bad") == (run.find == "regression") else "old")
        if term == "new":
            found.new = sha
        elif term == "old":
            found.old = sha
        code, out = await git.run("bisect", term, sha, check=False)
        if code != 0 and sha in (await git.bisect_range())[2]:
            raise IrsmithError("internal", f"git bisect {term} failed: {(out.splitlines() or [''])[-1]}")


async def _commit_info(git: Git, sha: str) -> CommitInfo:
    full, subject, author, date = (await git.out("show", "-s", "--format=%H%n%s%n%an%n%as", sha)).splitlines()[:4]
    return CommitInfo(sha=full, subject=subject, author=author, date=date)


async def bisect(app: App, job: Job, *, toolchain: str, good: str, bad: str, command: list[str], input: str,
                 oracle: BisectOracle, find: Literal["regression", "fix"], targets: list[str] | None,
                 max_build_s: float, max_steps: int, restore_build: bool) -> BisectResult:
    chain = _toolchain(app, toolchain)
    template = oracle.custom_command if oracle.kind == "custom" else command
    if not template or not any("{input}" in arg for arg in template):
        raise IrsmithError("invalid_argument", "the command must contain {input} where the input file goes")
    if not command or any("/" in name for name in [command[0], *(targets or [])]):
        raise IrsmithError("invalid_argument", "command[0] and targets must be tool names such as opt, not paths")
    refuse_plugins(app.config, [*command[1:], *template[1:]])
    path = existing_file(input)
    source = job.dir.file(f"input{path.suffix}")
    shutil.copyfile(path, source)  # checkouts must not change the input

    assert chain.source_dir is not None
    git = Git(Path(await Git(chain.source_dir).out("rev-parse", "--show-toplevel")))
    lock = RepoLock(app.config.state_dir, git.repo)
    if not lock.acquire():
        raise IrsmithError("bisect_in_progress", f"another irsmith bisect is running in {git.repo}",
                           hint="wait for it or cancel it with job_cancel")
    try:
        notes = [note] if (note := await lock.recover(git)) else []
        if what := await git.in_progress():
            raise IrsmithError("bisect_in_progress" if what == "a bisect" else "dirty_tree",
                               f"{what} is in progress in {git.repo}", hint="finish or abort it first")
        if changes := await git.changes():
            raise IrsmithError("dirty_tree", f"{git.repo} has uncommitted changes: {changes.splitlines()[0].strip()}",
                               hint="commit or stash them first. Untracked files are fine.")
        good_sha, bad_sha = await git.commit(good), await git.commit(bad)
        old, new = (good_sha, bad_sha) if find == "regression" else (bad_sha, good_sha)
        if old == new or not await git.is_ancestor(old, new):
            first, second = ("good", "bad") if find == "regression" else ("bad", "good")
            raise IrsmithError("invalid_argument", f"{first} must be an ancestor of {second} when find={find}")
        count = int(await git.out("rev-list", "--count", f"{old}..{new}"))
        estimated = math.ceil(math.log2(count)) if count > 1 else 0
        job.report("starting", 0.0, f"{count} commits to search, about {estimated} steps")

        head = await git.head()
        lock.save(head, job.dir.id)
        run = _Run(app, job, chain, command, source, oracle, find, targets or [command[0]], max_build_s, git)
        interrupted = False
        try:
            found = await _search(run, head, bad_sha, old, new, max_steps, estimated)
        except BaseException as e:
            interrupted = isinstance(e, anyio.get_cancelled_exc_class())
            raise
        finally:
            with anyio.CancelScope(shield=True):
                code, log = await git.run("bisect", "log", check=False)
                if code == 0:
                    job.dir.file("bisect.log").write_text(log + "\n")
                why = await git.restore(head)
                lock.clear()
                rebuilt = False
                if why is None and run.built_other and restore_build and not interrupted:
                    job.report("rebuilding", message=f"{head.label} at {head.sha[:12]}")
                    rebuilt = (await run.build("rebuild")).exit_code == 0
                state = f"HEAD restored to {head.label}" if why is None else f"HEAD not restored: {why}"
                job.report("finished", 1.0, state + ("" if rebuilt or not run.built_other else ", build dir not rebuilt"))
    finally:
        lock.release()

    if why:
        notes.append(f"HEAD not restored to {head.label}: {why}")
    if run.built_other and not rebuilt:
        notes.append(f"the build dir holds binaries from another commit. Rebuild {head.label} before using them.")
    commit = await _commit_info(git, found.found) if found.found else None
    return BisectResult(
        find=find,
        first_bad=commit if find == "regression" else None,
        first_good=commit if find == "fix" else None,
        candidates=found.candidates,
        signature=Signature.from_report(found.report) if found.report else None,
        estimated_steps=estimated,
        steps=found.steps,
        skipped=[s.sha for s in found.steps if s.outcome == "skip"],
        head=head.label,
        restored_head=why is None,
        build_dir_rebuilt=rebuilt,
        notes=notes + found.notes,
        artifacts={"log": job.dir.handle("bisect.log")} if job.dir.file("bisect.log").exists() else {},
    )
