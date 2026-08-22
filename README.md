# AI Diff Review Service

A small asynchronous HTTP service implementing the Xsolla AI-First Intern assessment contract. The deterministic `mock` provider is the scored path; an OpenAI-compatible `llm` provider is available behind the same chunked review pipeline.

## Run locally

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
# edit SERVICE_TOKEN and, optionally, LLM_* values
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

Run tests:

```bash
python -m pytest -q
```

## Configuration

| Variable | Meaning |
|---|---|
| `SERVICE_TOKEN` | Bearer token required by every `/v1/*` route |
| `LLM_API_KEY` | API key for the real LLM provider |
| `LLM_BASE_URL` | OpenAI-compatible API base URL, default `https://api.openai.com/v1` |
| `LLM_MODEL` | Model name, default `gpt-4.1-mini` |

Never commit `.env` or API keys.

## API

Public:

- `GET /health`
- `GET /spec`

Authenticated (`Authorization: Bearer <SERVICE_TOKEN>`):

- `POST /v1/reviews`
- `GET /v1/reviews/{jobId}`
- `GET /v1/reviews/{jobId}/stream`

Example:

```bash
curl -X POST http://localhost:8000/v1/reviews \
  -H "Authorization: Bearer $SERVICE_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"diff":"--- a/a.js\n+++ b/a.js\n@@ -0,0 +1,1 @@\n+eval(code)\n"}'
```

## Architecture

- FastAPI handles HTTP routing and the public contract.
- A prefix middleware authenticates all `/v1/*` requests before routing.
- Unified diffs are parsed into file-level units, preserving new-file line numbers.
- File units are packed into <=64 KiB chunks; a single oversized file remains one chunk.
- Providers implement one async `review_chunk()` interface.
- The deterministic mock provider scans added lines only and implements the published rules exactly.
- Jobs run asynchronously with a four-slot `asyncio.Semaphore`; additional jobs remain queued.
- Successful results are cached by normalized `{diff, options}`; in-flight identical work is single-flighted.
- Idempotency keys are tracked independently using a hash of the exact request body bytes.
- SSE events are stored on the job record, so a finished stream replays the same event sequence.
- State is intentionally in-memory for this take-home deployment; a production version would move jobs/cache/idempotency to Redis/Postgres.

## LLM provider

The `llm` provider sends only added lines plus their path/line metadata to an OpenAI-compatible `/chat/completions` endpoint. Diff text is explicitly treated as untrusted data. Returned locations are checked against the parsed diff before findings are accepted.

If the API is unavailable or not configured, the background job becomes `failed` with a clear error while the HTTP service stays healthy.

## Deployment

The repository includes a `Dockerfile`. Run exactly one application worker because the assessment state is process-local.

For a hosted deployment, configure `SERVICE_TOKEN` and the three `LLM_*` variables as environment variables. Do not bake secrets into the image or repository.
