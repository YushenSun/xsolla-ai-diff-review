# Submission Notes

## Architecture

1. FastAPI exposes the required HTTP contract and keeps `/health` and `/spec` public.
2. Middleware authenticates every `/v1/*` request before route resolution.
3. The request body is read as bytes so the 1 MiB limit and exact-body idempotency semantics are enforceable.
4. A small unified-diff parser creates file-level units and tracks new-file line numbers.
5. Files are packed into <=64 KiB chunks without splitting a file; a single oversized file forms one chunk.
6. `MockProvider` and `LLMProvider` share an async `review_chunk()` interface.
7. Jobs are created synchronously but processed in background tasks, guarded by a four-slot semaphore.
8. Cache keys are derived from normalized `{diff, options}` while idempotency keys use the exact raw request body hash.
9. Identical in-flight work is single-flighted so duplicate submissions do not redo provider work.
10. SSE events are retained per job, which makes finished-job replay deterministic.

## Provider design

The deterministic mock provider operates only on added lines and emits one finding per matching rule/line. Results are deduplicated by `id` and globally sorted by `(path, line, ruleId)` after all chunks have been scanned. The LLM provider uses the same parsed/chunked input but treats diff text as untrusted data and validates model-reported file/line locations against the parsed added lines before accepting a finding.

## Verification of cross-cutting behavior

The automated test suite covers exact mock rule output and line numbering, multi-rule ordering, prompt-injection inertness, multiline empty catches, file-boundary chunking, an oversized single-file chunk, authentication, error envelopes, raw-body idempotency conflict behavior, cache hits, SSE replay, graceful LLM failure, and four concurrent jobs with a fifth queued.

I also performed black-box verification against the deployed Railway service. This covered the public health/spec contract, bearer authentication, asynchronous submit/poll lifecycle, deterministic mock findings and finished-job SSE replay, semantic caching, raw-body idempotency and 409 conflicts, 400/413/422 error handling, a 142,689-byte diff split into three file-boundary chunks, and the real LLM provider successfully returning a validated finding. A concurrency probe showed four LLM jobs running while a fifth remained queued, with all five completing successfully. A fresh 40-request POST burst produced exactly 30 HTTP 202 responses followed by 10 HTTP 429 responses with `Retry-After`, confirming the advertised rate limit.

## AI tools used

I used Codex to inspect the implementation against the assessment contract, identify edge cases, and add regression tests. I treated the assessment contract and executable tests as the source of truth, then reviewed every changed module and ran the complete test suite rather than accepting suggestions solely because they looked plausible.

## AI suggestion I rejected

One tempting suggestion was to introduce Redis/Celery immediately for jobs, caching and idempotency. I rejected that for this assessment because it adds deployment dependencies and failure modes without improving the scored single-service contract. The current single-process async design is sufficient for the required four-way concurrency and 48-hour assessment window. In a production multi-instance deployment, I would move those responsibilities to shared durable infrastructure.

## What I would do next

With more time I would persist job/cache/idempotency state in Redis or Postgres, add structured metrics and tracing, make rate limiting distributed, harden the unified-diff parser for more path-quoting edge cases, add property/fuzz tests around chunk boundaries and hunk parsing, and add graceful recovery of queued/running jobs after process restart.
