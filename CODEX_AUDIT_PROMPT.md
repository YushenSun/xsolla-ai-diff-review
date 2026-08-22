# Codex audit prompt

You are reviewing my take-home assessment implementation. Do NOT rewrite the project from scratch and do NOT optimize for elegance. Treat `CANDIDATE-TASK.md` as the authoritative specification and optimize for automated contract compliance plus code I can explain in an interview.

Tasks:

1. Read `CANDIDATE-TASK.md`, then inspect every file in `app/` and `tests/`.
2. Build a checklist of every scored behavior from the task and mark each as PASS / RISK / FAIL with file+line evidence.
3. Look specifically for hidden-test failures in:
   - exact mock regex semantics and new-file line numbering
   - unified diff validation
   - 64 KiB file-boundary chunking, especially one file >64 KiB
   - global ordering/dedup and maxFindings
   - exact raw-body idempotency versus cache identity
   - duplicate requests while original work is still in flight
   - SSE event ordering, live streaming, finished-job replay, failure streams
   - auth on every `/v1/*` method/path
   - all non-2xx error envelopes
   - POST-only rate limiting and Retry-After
   - four-way concurrency with a fifth queued
   - payload byte counting and UTF-8
   - LLM unavailability causing a failed job rather than a 5xx/crash
4. Add or improve tests for every concrete risk you find before changing production code.
5. Make only narrowly justified fixes. Preserve the simple single-process architecture unless the contract actually requires otherwise.
6. Run the complete test suite.
7. Return a concise report containing:
   - tests added
   - code changes
   - remaining risks/ambiguities in the specification
   - anything I must understand well enough to defend in the interview

Important: do not claim compliance merely because code appears reasonable; demonstrate it with tests.
