"""Background jobs, kept in memory only."""

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from .compact import human_time, plural
from .errors import ServiceError

log = logging.getLogger(__name__)

# No call holds the connection longer than 40 seconds; the rest is left for the answer itself.
MAX_WAIT = 39.0
MAX_FINISHED = 20
MAX_AGE = 2 * 60 * 60

# They change files of the library, so only one of them is at work, whatever series it is for. See gate.py.
LIBRARY_WORKS = ("import_files", "copy_episodes", "join_audio", "rearrange_episodes", "mark_plex_order")

Reporter = Callable[[float, str], Awaitable[None]]


@dataclass(eq=False)
class Job:
    kind: str
    key: Any = None
    arguments: Any = None
    # Somebody has got the id and will come back for the result.
    shown: bool = False
    id: str = field(default_factory=lambda: secrets.token_hex(4))
    stage: str = "running"
    state: str = "running"
    # What the job works on and what it has so far: the person sees the answer of job_status as it is.
    details: dict[str, Any] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    hint: str = ""
    result: Any = None
    error: ServiceError | None = None
    started: float = field(default_factory=time.monotonic)
    stage_started: float = field(default_factory=time.monotonic)
    finished: float | None = None
    task: asyncio.Task | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event)

    def update(self, stage: str | None = None, **counters: int) -> None:
        if stage and stage != self.stage:
            self.stage = stage
            self.stage_started = time.monotonic()
            self.counters = {}
        self.counters.update(counters)
        self.notify()

    def notify(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    async def wait_change(self, timeout: float) -> None:
        if self.finished is None and timeout > 0:
            try:
                await asyncio.wait_for(self._changed.wait(), timeout)
            except TimeoutError:
                pass

    @property
    def elapsed(self) -> float:
        return (self.finished or time.monotonic()) - self.started

    def message(self) -> str:
        passed = human_time(time.monotonic() - self.stage_started)
        c = self.counters
        match self.stage:
            case "sonarr_search":
                return f"Sonarr is searching, elapsed: {passed}"
            case "jackett_search":
                done, total = c.get("trackers_done", 0), c.get("trackers_total", 0)
                failed = f", {c['failed']} failed" if c.get("failed") else ""
                return f"{done - c.get('failed', 0)} of {plural(total, 'tracker')} answered{failed}, found {c.get('found', 0)}"
            case "reading_details":
                return f"Read {c.get('read', 0)} of {plural(c.get('total', 0), 'release')}"
            case "reading_order":
                return f"Read {c.get('read', 0)} of {plural(c.get('total', 0), 'season')} on Plex"
            case "reading_frames":
                return f"Frames of {c.get('read', 0)} of {plural(c.get('total', 0), 'file')} are ready"
            case "copying":
                return f"{c.get('read', 0)} of {plural(c.get('total', 0), 'file')} copied"
            case "rearranging":
                return "The files are getting their new numbers"
            case "regrab_search":
                return f"The result is out of date, searching again, elapsed: {passed}"
            case "importing":
                return f"Sonarr is importing, elapsed: {passed}"
            case "joining":
                return f"The sound is being put into the video, elapsed: {passed}"
            case "rescanning":
                return "The sound is joined, Sonarr is reading the files again"
            case "done":
                return "Done"
            case "failed":
                return self.error.reason if self.error else "Error"
        return f"The command is still running, elapsed: {passed}"

    def progress(self) -> dict[str, Any]:
        return {
            "job_id": self.id,
            "state": self.state,
            "stage": self.stage,
            "message": self.message(),
            "elapsed_seconds": int(self.elapsed),
            **self.details,
            "counters": self.counters,
            "warnings": self.warnings,
        }


class Jobs:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}

    def start(
        self, kind: str, work: Callable[[Job], Awaitable[Any]], key: Any = None, arguments: Any = None
    ) -> tuple[Job, bool]:
        """Start the work, or return the same job if it is already running. The same job with other arguments is refused.

        A work in the library is refused while any other one is running.
        """
        self._purge()
        if key is not None:
            for job in self._jobs.values():
                if job.finished is None and (job.kind, job.key) == (kind, key):
                    if job.arguments != arguments:
                        job.shown = True
                        raise ServiceError(
                            "Server",
                            f"{kind} is still running with other parameters, this command was not carried out",
                            "Wait for the end of that one through job_status, look at its result, then repeat this one if needed",
                            job_id=job.id,
                        )
                    return job, False
        if kind in LIBRARY_WORKS and (other := self.running(*LIBRARY_WORKS)):
            # Its number is given away here.
            other.shown = True
            raise ServiceError(
                "Server",
                f"{other.kind} is working in the library now, and works there never run together, {kind} was not started",
                "Wait for its end through job_status, look at its result, then repeat this command if it is still needed",
                job_id=other.id,
            )
        job = Job(kind, key, arguments)
        self._jobs[job.id] = job
        # A task of its own: closing the client connection does not cancel it.
        job.task = asyncio.create_task(self._run(job, work))
        return job, True

    async def _run(self, job: Job, work: Callable[[Job], Awaitable[Any]]) -> None:
        state = "failed"
        try:
            job.result = await work(job)
            state = "done"
        except ServiceError as error:
            job.error = error
        except asyncio.CancelledError:
            job.error = ServiceError("Server", "the job was stopped", "Start the command again")
            raise
        except Exception:
            log.exception("Job %s (%s) crashed", job.id, job.kind)
            job.error = ServiceError(
                "Server",
                "internal error, the details are in the log of the server",
                "Check the state of the service and repeat",
            )
        finally:
            job.finished = time.monotonic()
            job.state = state
            job.stage = state
            # Long commands answer with a number of the job, so their end is visible only here.
            level = logging.INFO if state == "done" else logging.WARNING
            reason = f": {job.error}" if job.error else ""
            log.log(level, "Job %s (%s) %s in %.1f s%s", job.id, job.kind, state, job.elapsed, reason)
            for warning in job.warnings:
                log.warning("Job %s (%s): %s", job.id, job.kind, warning)
            job.notify()

    async def wait(self, job: Job, timeout: float, report: Reporter | None = None) -> None:
        """Wait for the end of the job, reporting progress on the way."""
        deadline = time.monotonic() + timeout
        while job.finished is None and (left := deadline - time.monotonic()) > 0:
            await job.wait_change(min(left, 5))
            if report and job.finished is None:
                await report(job.elapsed, job.message())

    def running(self, *kinds: str) -> Job | None:
        return next((j for j in self._jobs.values() if j.finished is None and j.kind in kinds), None)

    def discard(self, job: Job) -> None:
        self._jobs.pop(job.id, None)

    def get(self, job_id: str) -> Job:
        self._purge()
        job = self._jobs.get(job_id)
        if job is None:
            raise ServiceError(
                "Server",
                "The job is not found: it ended long ago or the server was restarted",
                "A search: start it again. Any other command may have been carried out: first look at downloads, "
                "pending_imports or series_overview, which also tells about a rearrangement that was cut short. For copy_episodes "
                "repeat the call with apply=false: it leaves out what is already there",
            )
        return job

    def _purge(self) -> None:
        now = time.monotonic()
        finished = sorted((j for j in self._jobs.values() if j.finished is not None), key=lambda j: j.finished or 0)
        excess = len(finished) - MAX_FINISHED
        for index, job in enumerate(finished):
            if index < excess or now - (job.finished or 0) > MAX_AGE:
                del self._jobs[job.id]
