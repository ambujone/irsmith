"""Long-running tools as jobs that outlive a single tool call.

A call waits up to `wait_s` and then returns `state: "running"`, because many
clients drop calls after about 60 s. job_status picks the job up again.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

import anyio
from anyio.abc import TaskGroup
from pydantic import BaseModel

from .models import ErrorInfo, JobState, JobStatus, Progress
from .errors import IrsmithError
from .store import JobDir, MiB

MAX_WAIT_S = 55
QUOTA_CHECK_S = 5


@dataclass
class Job:
    dir: JobDir
    kind: str
    state: JobState = "running"
    progress: Progress = field(default_factory=lambda: Progress(phase="queued"))
    started: float = field(default_factory=time.monotonic)
    ended: float | None = None
    result: BaseModel | None = None
    error: ErrorInfo | None = None
    next: list[str] = field(default_factory=list)
    scope: anyio.CancelScope = field(default_factory=anyio.CancelScope)
    done: anyio.Event = field(default_factory=anyio.Event)

    def report(self, phase: str, fraction: float | None = None, message: str | None = None) -> None:
        self.progress = Progress(phase=phase, fraction=fraction, message=message)

    def status(self) -> JobStatus:
        return JobStatus(
            job_id=self.dir.id,
            kind=self.kind,
            state=self.state,
            progress=self.progress,
            elapsed_s=round((self.ended or time.monotonic()) - self.started, 1),
            result=self.result.model_dump(exclude_none=True) if self.result else None,
            error=self.error,
            next=self.next,
        )


JobFn = Callable[[Job], Awaitable[BaseModel]]


class JobManager:
    def __init__(self, tg: TaskGroup, *, max_heavy: int, disk_quota_mb: int):
        self.tg = tg
        self.heavy = anyio.Semaphore(max_heavy)
        self.quota = disk_quota_mb * MiB
        self.jobs: dict[str, Job] = {}

    async def start(self, job_dir: JobDir, kind: str, fn: JobFn, *, budget_s: float, wait_s: float) -> JobStatus:
        job = Job(dir=job_dir, kind=kind)
        self.jobs[job_dir.id] = job
        self.tg.start_soon(self._run, job, fn, budget_s)
        return await self.wait(job.dir.id, wait_s)

    async def _run(self, job: Job, fn: JobFn, budget_s: float) -> None:
        with job.scope:
            async with self.heavy, anyio.create_task_group() as tg:
                tg.start_soon(self._watch_quota, job)
                try:
                    with anyio.move_on_after(budget_s):
                        job.result = await fn(job)
                        job.state = "succeeded"
                    if job.state == "running":
                        job.state = "timed_out"
                        job.error = ErrorInfo(code="timeout", message=f"job exceeded its budget of {budget_s:g} s")
                except IrsmithError as e:
                    job.state, job.error = "failed", e.info
                except Exception as e:  # reported to the client instead of killing the server
                    job.state, job.error = "failed", ErrorInfo(code="internal", message=f"{type(e).__name__}: {e}")
                finally:
                    tg.cancel_scope.cancel()
        if job.state == "running":
            job.state = "failed" if job.error else "cancelled"
        job.ended = time.monotonic()
        job.dir.finish()
        job.done.set()

    async def _watch_quota(self, job: Job) -> None:
        while True:
            await anyio.sleep(QUOTA_CHECK_S)
            if job.dir.bytes() > self.quota:
                job.error = ErrorInfo(code="disk_quota", message=f"job used more than {self.quota // MiB} MiB of disk")
                job.scope.cancel()

    def get(self, job_id: str) -> Job:
        if job_id not in self.jobs:
            raise IrsmithError("not_found", f"no job {job_id!r} in this server session")
        return self.jobs[job_id]

    async def wait(self, job_id: str, wait_s: float) -> JobStatus:
        """Wait up to `wait_s` for the job. If this call is cancelled, the job is cancelled too."""
        job = self.get(job_id)
        try:
            with anyio.move_on_after(min(wait_s, MAX_WAIT_S)):
                await job.done.wait()
        except anyio.get_cancelled_exc_class():
            with anyio.CancelScope(shield=True):
                await self.cancel(job_id)
            raise
        return job.status()

    async def cancel(self, job_id: str) -> JobStatus:
        """Cancel the job and return once its process trees are gone."""
        job = self.get(job_id)
        job.scope.cancel()
        await job.done.wait()
        return job.status()
