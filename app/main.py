from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import ValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import get_settings
from app.diff_parser import InvalidDiff, make_chunks, parse_unified_diff
from app.models import JobRecord, ReviewRequest
from app.rate_limit import TokenBucket
from app.service import IdempotencyConflict, ReviewService


settings = get_settings()
app = FastAPI(title="AI Diff Review Service", version=settings.version, redirect_slashes=False)
started_at = time.monotonic()
service = ReviewService(settings)
rate_limiter = TokenBucket(
    capacity=settings.rate_limit_per_minute,
    refill_per_second=settings.rate_limit_per_minute / 60.0,
)


def error_response(code: str, message: str, status_code: int, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
        headers=headers,
    )


@app.middleware("http")
async def authenticate_v1(request: Request, call_next):  # type: ignore[no-untyped-def]
    if request.url.path.startswith("/v1/"):
        expected = f"Bearer {settings.service_token}"
        if request.headers.get("authorization") != expected:
            return error_response("unauthorized", "Missing or invalid bearer token", 401)
    return await call_next(request)


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    code = "not_found" if exc.status_code == 404 else "internal"
    return error_response(code, str(exc.detail), exc.status_code)


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return error_response("invalid_json", "Invalid request", 400)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    return error_response("internal", "Internal server error", 500)


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": settings.version,
        "uptimeSeconds": max(0, int(time.monotonic() - started_at)),
    }


@app.get("/spec")
async def spec() -> dict[str, Any]:
    return {
        "specVersion": "1.0",
        "providers": ["mock", "llm"],
        "limits": {
            "maxPayloadBytes": settings.max_payload_bytes,
            "chunkBytes": settings.chunk_bytes,
            "maxConcurrentJobs": settings.max_concurrent_jobs,
            "rateLimitPerMinute": settings.rate_limit_per_minute,
        },
    }


@app.post("/v1/reviews", status_code=202)
async def submit_review(request: Request) -> JSONResponse:
    allowed, retry_after = await rate_limiter.consume()
    if not allowed:
        return error_response(
            "rate_limited",
            "Rate limit exceeded",
            429,
            headers={"Retry-After": str(retry_after)},
        )

    raw_body = await request.body()
    if len(raw_body) > settings.max_payload_bytes:
        return error_response(
            "payload_too_large",
            f"Request body exceeds {settings.max_payload_bytes} bytes",
            413,
        )

    idempotency_key = request.headers.get("idempotency-key")
    try:
        prior_job = await service.resolve_idempotency(idempotency_key, raw_body)
    except IdempotencyConflict:
        return error_response(
            "idempotency_conflict",
            "Idempotency-Key was already used with a different request body",
            409,
        )
    if prior_job is not None:
        return JSONResponse(
            status_code=202,
            content={"jobId": prior_job.job_id, "status": "queued"},
        )

    try:
        decoded = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return error_response("invalid_json", "Request body is not valid JSON", 400)

    if not isinstance(decoded, dict):
        return error_response("invalid_json", "Request body must be a JSON object", 400)
    if "diff" not in decoded or not isinstance(decoded.get("diff"), str) or not decoded.get("diff", "").strip():
        return error_response("invalid_diff", "diff is missing or empty", 422)

    try:
        parsed_request = ReviewRequest.model_validate(decoded)
    except ValidationError:
        return error_response("invalid_json", "Request body does not match the expected shape", 400)

    try:
        files = parse_unified_diff(parsed_request.diff)
    except InvalidDiff as exc:
        return error_response("invalid_diff", str(exc), 422)

    chunks = make_chunks(files, settings.chunk_bytes)
    try:
        job = await service.submit(
            raw_body=raw_body,
            diff=parsed_request.diff,
            options=parsed_request.options,
            chunks=chunks,
            idempotency_key=idempotency_key,
        )
    except IdempotencyConflict:
        return error_response(
            "idempotency_conflict",
            "Idempotency-Key was already used with a different request body",
            409,
        )

    return JSONResponse(status_code=202, content={"jobId": job.job_id, "status": "queued"})


def job_payload(job: JobRecord) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "jobId": job.job_id,
        "status": job.status,
        "usage": {
            "inputBytes": job.input_bytes,
            "chunks": job.chunks,
            "cacheHit": job.cache_hit,
        },
    }
    if job.status == "done":
        payload["findings"] = [finding.model_dump() for finding in job.findings]
    if job.status == "failed":
        payload["error"] = {"code": "internal", "message": job.error or "Job failed"}
    return payload


@app.get("/v1/reviews/{job_id}")
async def get_review(job_id: str) -> JSONResponse:
    job = await service.get_job(job_id)
    if job is None:
        return error_response("not_found", "Unknown jobId", 404)
    return JSONResponse(status_code=200, content=job_payload(job))


def encode_sse(event: str, data: dict[str, Any]) -> bytes:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n".encode("utf-8")


@app.get("/v1/reviews/{job_id}/stream")
async def stream_review(job_id: str):  # type: ignore[no-untyped-def]
    job = await service.get_job(job_id)
    if job is None:
        return error_response("not_found", "Unknown jobId", 404)

    async def event_generator():  # type: ignore[no-untyped-def]
        index = 0
        while True:
            # Job objects are mutated on the event loop; copy only the new slice.
            while index < len(job.events):
                event = job.events[index]
                index += 1
                yield encode_sse(event.event, event.data)
            if job.status in {"done", "failed"}:
                break
            await asyncio.sleep(0.02)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
