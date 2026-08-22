from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from dataclasses import dataclass

from app.config import Settings
from app.diff_parser import FileDiff
from app.models import Finding, JobRecord, ReviewOptions, StreamEvent
from app.providers.llm import LLMProvider
from app.providers.mock import MockProvider


@dataclass(slots=True)
class CachedResult:
    findings: list[Finding]


class ReviewService:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.jobs: dict[str, JobRecord] = {}
        self.idempotency: dict[str, tuple[str, str]] = {}
        self.cache: dict[str, CachedResult] = {}
        self.inflight: dict[str, asyncio.Future[list[Finding]]] = {}
        self.lock = asyncio.Lock()
        self.semaphore = asyncio.Semaphore(settings.max_concurrent_jobs)
        self.tasks: set[asyncio.Task[None]] = set()
        self.mock = MockProvider()
        self.llm = LLMProvider(settings)

    @staticmethod
    def body_hash(raw_body: bytes) -> str:
        return hashlib.sha256(raw_body).hexdigest()

    @staticmethod
    def work_key(diff: str, options: ReviewOptions) -> str:
        canonical = json.dumps(
            {
                "diff": diff,
                "options": {
                    "provider": options.provider,
                    "maxFindings": options.maxFindings,
                },
            },
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()

    def _spawn(self, coro) -> None:  # type: ignore[no-untyped-def]
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def _append_status(self, job: JobRecord, status: str) -> None:
        job.status = status  # type: ignore[assignment]
        data: dict[str, object] = {"status": status}
        if job.error:
            data["error"] = job.error
        job.events.append(StreamEvent(event="status", data=data))

    @staticmethod
    def _append_done(job: JobRecord, total: int) -> None:
        job.events.append(
            StreamEvent(
                event="done",
                data={
                    "total": total,
                    "usage": {
                        "inputBytes": job.input_bytes,
                        "chunks": job.chunks,
                        "cacheHit": job.cache_hit,
                    },
                },
            )
        )

    @staticmethod
    def _ordered_dedup(findings: list[Finding]) -> list[Finding]:
        by_id: dict[str, Finding] = {}
        for finding in findings:
            by_id.setdefault(finding.id, finding)
        return sorted(by_id.values(), key=lambda f: (f.path, f.line, f.ruleId))

    async def resolve_idempotency(
        self, idempotency_key: str | None, raw_body: bytes
    ) -> JobRecord | None:
        if idempotency_key is None:
            return None
        digest = self.body_hash(raw_body)
        async with self.lock:
            prior = self.idempotency.get(idempotency_key)
            if prior is None:
                return None
            prior_hash, prior_job_id = prior
            if prior_hash != digest:
                raise IdempotencyConflict
            return self.jobs[prior_job_id]

    async def submit(
        self,
        *,
        raw_body: bytes,
        diff: str,
        options: ReviewOptions,
        chunks: list[list[FileDiff]],
        idempotency_key: str | None,
    ) -> JobRecord:
        body_hash = self.body_hash(raw_body)
        work_key = self.work_key(diff, options)
        input_bytes = len(diff.encode("utf-8"))

        async with self.lock:
            if idempotency_key is not None and idempotency_key in self.idempotency:
                prior_hash, prior_job_id = self.idempotency[idempotency_key]
                if prior_hash != body_hash:
                    raise IdempotencyConflict
                return self.jobs[prior_job_id]

            job = JobRecord(
                job_id=uuid.uuid4().hex,
                status="queued",
                diff=diff,
                provider=options.provider,
                max_findings=options.maxFindings,
                work_key=work_key,
                body_hash=body_hash,
                input_bytes=input_bytes,
                chunks=max(1, len(chunks)),
            )
            job.events.append(StreamEvent(event="status", data={"status": "queued"}))
            self.jobs[job.job_id] = job
            if idempotency_key is not None:
                self.idempotency[idempotency_key] = (body_hash, job.job_id)

            if work_key in self.cache:
                job.cache_hit = True
                cached = self.cache[work_key]
                self._spawn(self._complete_from_cached(job, cached.findings))
                return job

            if work_key in self.inflight:
                job.cache_hit = True
                future = self.inflight[work_key]
                self._spawn(self._complete_from_future(job, future))
                return job

            loop = asyncio.get_running_loop()
            future: asyncio.Future[list[Finding]] = loop.create_future()
            self.inflight[work_key] = future
            self._spawn(self._process_original(job, chunks, future))
            return job

    async def _complete_success(self, job: JobRecord, full_findings: list[Finding]) -> None:
        ordered = self._ordered_dedup(full_findings)
        job.full_findings = ordered
        job.findings = ordered[: job.max_findings]
        for finding in job.findings:
            job.events.append(StreamEvent(event="finding", data=finding.model_dump()))
        self._append_status(job, "done")
        self._append_done(job, len(job.findings))

    async def _complete_from_cached(self, job: JobRecord, findings: list[Finding]) -> None:
        await asyncio.sleep(0)
        self._append_status(job, "running")
        await self._complete_success(job, findings)

    async def _complete_from_future(
        self, job: JobRecord, future: asyncio.Future[list[Finding]]
    ) -> None:
        self._append_status(job, "running")
        try:
            findings = await asyncio.shield(future)
            await self._complete_success(job, findings)
        except Exception as exc:
            job.error = str(exc)
            self._append_status(job, "failed")
            self._append_done(job, 0)

    async def _process_original(
        self,
        job: JobRecord,
        chunks: list[list[FileDiff]],
        future: asyncio.Future[list[Finding]],
    ) -> None:
        try:
            async with self.semaphore:
                self._append_status(job, "running")
                provider = self.mock if job.provider == "mock" else self.llm
                findings: list[Finding] = []
                # Chunks are processed through the same provider interface. Keeping
                # this sequential makes output deterministic; job-level concurrency
                # is still four-way via the semaphore.
                for chunk in chunks:
                    findings.extend(await provider.review_chunk(chunk))
                ordered = self._ordered_dedup(findings)
                async with self.lock:
                    self.cache[job.work_key] = CachedResult(findings=ordered)
                if not future.done():
                    future.set_result(ordered)
                await self._complete_success(job, ordered)
        except Exception as exc:
            message = str(exc) or exc.__class__.__name__
            job.error = message
            self._append_status(job, "failed")
            self._append_done(job, 0)
            if not future.done():
                future.set_exception(RuntimeError(message))
                # Avoid "Future exception was never retrieved" when there are no followers.
                future.add_done_callback(lambda f: f.exception())
        finally:
            async with self.lock:
                if self.inflight.get(job.work_key) is future:
                    self.inflight.pop(job.work_key, None)

    async def get_job(self, job_id: str) -> JobRecord | None:
        async with self.lock:
            return self.jobs.get(job_id)


class IdempotencyConflict(Exception):
    pass
