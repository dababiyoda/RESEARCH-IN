# RESEARCH-IN Read-Only External Research API (`services/research_api`)

Lightweight Python 3.12 stdlib HTTP service exposing a deterministic, SQLite-backed research ingestion and BM25 search API with zero outbound scraping (`LIVE=false`, `READ_ONLY_EXTERNAL=true`).

The existing Rust stub in `services/ingest/` is preserved intact (zero deletion).

## Run Locally or via Docker Compose

```bash
# Local unit/integration tests (stdlib only)
python3 -m unittest discover -s services/research_api/tests -v

# Docker Compose (binds strictly to 127.0.0.1:8080)
docker compose up --build -d
curl -sf http://127.0.0.1:8080/health
docker compose down
```

## Environment Variables

- `RESEARCH_IN_HOST` — bind address (default `127.0.0.1` locally, `0.0.0.0` inside container mapped to `127.0.0.1:8080`).
- `RESEARCH_IN_PORT` — listening port (default `8080`).
- `RESEARCH_IN_DB_PATH` — SQLite file path (default `/data/research.sqlite3`).
- `RESEARCH_API_READ_ONLY` — when `true`, disables `POST /ingest` (`403 READ_ONLY_MODE`) while keeping `GET` endpoints live.
- `LIVE` / `RESEARCH_IN_LIVE` — refused at startup if truthy (exit code `2`).

## API Contract v1 (`trust: "untrusted-external-data"`)

- `GET /health` -> `200 OK` `{status, service, version, mode, live, read_only_external, mutations_disabled, item_count, store_backend, timestamp_utc}`
- `POST /ingest` -> `201 Created` (or `200 OK` with `deduplicated: true`) accepting `{url, title?, summary?, content?, source?, tags?}` (`Content-Type: application/json`, max 256 KB). Strict `http://`/`https://` + SSRF guard (blocks loopback, private RFC1918, link-local, CGNAT, obfuscated IPv4, IPv6 zone IDs, `.localhost`/`.local`/`.internal`/`.home.arpa`, embedded creds). Performs **zero** outbound fetches.
- `GET /search?q=<term>&limit=<1..100>` -> `200 OK` `{query, limit, total_matches, trust, results: [{id, title, url, snippet, score, content_sha256, source, tags, ingested_at_utc, trust}]}` using deterministic field-weighted Okapi BM25 (`title: 3.0`, `tags: 2.5`, `summary: 1.5`, `content: 1.0`, `url: 0.75`).
- `GET /items/<id>` -> `200 OK` full record by `24-hex` `id` or `64-hex` `content_sha256` (`400` invalid id, `404` missing).
- All errors return structured JSON `{"error": {"code": "...", "message": "..."}}` with `X-Content-Type-Options: nosniff`, `Content-Security-Policy: default-src 'none'`, `Cache-Control: no-store`, and `Referrer-Policy: no-referrer`.
