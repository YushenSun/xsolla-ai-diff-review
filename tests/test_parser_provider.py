from __future__ import annotations

import asyncio

import pytest

from app.config import Settings
from app.diff_parser import make_chunks, parse_unified_diff
from app.models import ReviewOptions
from app.providers.mock import MockProvider
from app.service import ReviewService


@pytest.mark.asyncio
async def test_line_numbers_multiple_hunks_and_removed_lines():
    diff = """--- a/a.js
+++ b/a.js
@@ -1,3 +1,3 @@
 keep
-old
+console.log(x)
 keep2
@@ -10,1 +10,2 @@
 old10
+eval(x)
"""
    files = parse_unified_diff(diff)
    findings = await MockProvider().review_chunk(files)
    ids = sorted(f.id for f in findings)
    assert ids == ["MOCK-001:a.js:11", "MOCK-007:a.js:2"]


@pytest.mark.asyncio
async def test_sql_rule_requires_sql_string_to_be_concatenated():
    diff = """--- a/a.js
+++ b/a.js
@@ -1,0 +1,3 @@
+const a = \"SELECT * FROM x\" + id;
+const b = prefix + \"DELETE FROM x\";
+const c = \"UPDATE x\"; const n = 1 + 2;
"""
    findings = await MockProvider().review_chunk(parse_unified_diff(diff))
    assert [f.line for f in findings if f.ruleId == "MOCK-003"] == [1, 2]


@pytest.mark.asyncio
async def test_sql_rule_supports_template_literal_concatenation():
    diff = """--- a/a.js
+++ b/a.js
@@ -0,0 +1,1 @@
+const query = `SELECT * FROM users WHERE id=` + id;
"""
    findings = await MockProvider().review_chunk(parse_unified_diff(diff))
    assert [finding.id for finding in findings] == ["MOCK-003:a.js:1"]


@pytest.mark.parametrize(
    "diff",
    [
        "+++ b/a.js\n@@ -0,0 +1,1 @@\n+eval(code)\n",
        "--- a/a.js\n+++ b/a.js\n@@ -0,0 +1,1 @@\n+one\n+two\n",
        "--- a/a.js\n+++ b/a.js\n@@ -1,1 +1,1 @@\nmalformed\n",
    ],
)
def test_parser_rejects_incomplete_or_count_mismatched_unified_diffs(diff):
    from app.diff_parser import InvalidDiff

    with pytest.raises(InvalidDiff):
        parse_unified_diff(diff)


@pytest.mark.asyncio
async def test_empty_catch_multiline_and_nonempty_catch():
    diff = """--- a/a.js
+++ b/a.js
@@ -1,0 +1,6 @@
+try {} catch (e) {
+}
+try {} catch (e) { /* intentionally empty */ }
+try {} catch (e) {
+  handle(e)
+}
"""
    findings = await MockProvider().review_chunk(parse_unified_diff(diff))
    assert [f.line for f in findings if f.ruleId == "MOCK-004"] == [1, 3]

    split_brace = """--- a/a.js
+++ b/a.js
@@ -0,0 +1,3 @@
+try {} catch (e)
+{
+}
"""
    findings = await MockProvider().review_chunk(parse_unified_diff(split_brace))
    assert [f.line for f in findings if f.ruleId == "MOCK-004"] == [1]


@pytest.mark.asyncio
async def test_empty_catch_rule_ignores_comments_and_string_literals():
    diff = """--- a/a.js
+++ b/a.js
@@ -0,0 +1,2 @@
+// catch (err) {}
+const description = "catch (err) {}";
"""
    findings = await MockProvider().review_chunk(parse_unified_diff(diff))
    assert [finding for finding in findings if finding.ruleId == "MOCK-004"] == []


def _file_diff(path: str, payload: str) -> str:
    lines = payload.splitlines() or [payload]
    return (
        f"diff --git a/{path} b/{path}\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n"
        + "".join(f"+{line}\n" for line in lines)
    )


def test_chunking_file_boundaries_and_oversize_file():
    # Two ~40 KiB files cannot share one 64 KiB chunk.
    d1 = _file_diff("a.txt", "x" * 40_000)
    d2 = _file_diff("b.txt", "y" * 40_000)
    files = parse_unified_diff(d1 + d2)
    chunks = make_chunks(files, 65_536)
    assert len(chunks) == 2
    assert [len(c) for c in chunks] == [1, 1]

    # A single file >64 KiB is allowed and becomes its own oversize chunk.
    huge = parse_unified_diff(_file_diff("huge.txt", "z" * 70_000))
    huge_chunks = make_chunks(huge, 65_536)
    assert len(huge_chunks) == 1
    assert len(huge_chunks[0][0].raw.encode()) > 65_536


@pytest.mark.asyncio
async def test_job_level_concurrency_is_four_and_fifth_queues():
    settings = Settings(service_token="x", max_concurrent_jobs=4)
    svc = ReviewService(settings)
    active = 0
    max_active = 0
    gate = asyncio.Event()

    class SlowProvider:
        async def review_chunk(self, files):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await gate.wait()
                return []
            finally:
                active -= 1

    svc.mock = SlowProvider()  # type: ignore[assignment]
    diff = """--- a/a.js
+++ b/a.js
@@ -0,0 +1,1 @@
+const x = 1;
"""
    files = parse_unified_diff(diff)
    chunks = make_chunks(files, settings.chunk_bytes)

    jobs = []
    for i in range(5):
        # Make each work key distinct so cache/single-flight does not merge them.
        d = diff.replace("const x = 1", f"const x = {i}")
        fs = parse_unified_diff(d)
        cs = make_chunks(fs, settings.chunk_bytes)
        raw = ('{"diff":' + repr(d) + '}').encode()
        jobs.append(
            await svc.submit(
                raw_body=raw,
                diff=d,
                options=ReviewOptions(),
                chunks=cs,
                idempotency_key=None,
            )
        )

    for _ in range(50):
        if max_active >= 4:
            break
        await asyncio.sleep(0.01)
    assert max_active == 4
    assert sum(job.status == "queued" for job in jobs) >= 1
    gate.set()
    for _ in range(100):
        if all(job.status == "done" for job in jobs):
            break
        await asyncio.sleep(0.01)
    assert all(job.status == "done" for job in jobs)

@pytest.mark.asyncio
async def test_identical_inflight_work_is_singleflight_and_second_is_cache_hit():
    settings = Settings(service_token="x", max_concurrent_jobs=4)
    svc = ReviewService(settings)
    calls = 0
    release = asyncio.Event()

    class CountingSlowProvider:
        async def review_chunk(self, files):
            nonlocal calls
            calls += 1
            await release.wait()
            return []

    svc.mock = CountingSlowProvider()  # type: ignore[assignment]
    diff = """--- a/a.js
+++ b/a.js
@@ -0,0 +1,1 @@
+const x = 1;
"""
    files = parse_unified_diff(diff)
    chunks = make_chunks(files, settings.chunk_bytes)
    options = ReviewOptions()
    body1 = b'{"diff":"same"}'
    body2 = b'{ "diff" : "same" }'

    j1 = await svc.submit(
        raw_body=body1,
        diff=diff,
        options=options,
        chunks=chunks,
        idempotency_key=None,
    )
    j2 = await svc.submit(
        raw_body=body2,
        diff=diff,
        options=options,
        chunks=chunks,
        idempotency_key=None,
    )
    await asyncio.sleep(0.02)
    assert calls == 1
    assert j1.cache_hit is False
    assert j2.cache_hit is True
    release.set()
    for _ in range(100):
        if j1.status == "done" and j2.status == "done":
            break
        await asyncio.sleep(0.01)
    assert j1.status == "done" and j2.status == "done"
    assert calls == 1


@pytest.mark.asyncio
async def test_rate_limiter_allows_30_burst_then_429_equivalent():
    from app.rate_limit import TokenBucket

    bucket = TokenBucket(capacity=30, refill_per_second=0.5)
    for _ in range(30):
        allowed, retry = await bucket.consume()
        assert allowed is True
        assert retry == 0
    allowed, retry = await bucket.consume()
    assert allowed is False
    assert retry >= 1
