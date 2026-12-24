"""HTTP server exposing RESEARCH-IN read-only external ingestion & BM25 search API."""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from typing import Any
from urllib.parse import parse_qs, urlsplit

from . import TRUST_LABEL, __version__
from .store import ResearchStore, utc_now_iso
from .validation import (
    MAX_BODY_BYTES,
    ValidationError,
    validate_ingest_payload,
    validate_item_id,
    validate_search_params,
)

SERVICE_NAME = "research-in-readonly-api"


def _reject_json_constant(token: str) -> Any:
    raise ValidationError("INVALID_JSON", f"non-finite JSON constant not allowed: {token}")


class ResearchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: ResearchStore,
        *,
        mutations_disabled: bool = False,
    ) -> None:
        self.store = store
        self.mutations_disabled = mutations_disabled
        super().__init__(server_address, ResearchRequestHandler)


class ResearchRequestHandler(BaseHTTPRequestHandler):
    server: ResearchHTTPServer
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Structured minimal logging without echoing untrusted request bodies.
        return

    def _send_json(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Connection", "close")
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _send_error(
        self,
        status: int,
        code: str,
        message: str,
        *,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self._send_json(
            status,
            {"error": {"code": code, "message": message}},
            extra_headers=extra_headers,
        )

    def _read_json_body(self) -> Any:
        content_type = self.headers.get("Content-Type", "")
        media_type = content_type.split(";", 1)[0].strip().lower()
        if media_type != "application/json":
            raise ValidationError(
                "UNSUPPORTED_MEDIA_TYPE",
                "Content-Type must be application/json",
                status=415,
            )

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise ValidationError("INVALID_LENGTH", "Content-Length header is required", status=400)
        try:
            length = int(raw_length.strip())
        except ValueError as exc:
            raise ValidationError("INVALID_LENGTH", "Content-Length must be an integer", status=400) from exc
        if length < 0:
            raise ValidationError("INVALID_LENGTH", "Content-Length must be non-negative", status=400)
        if length > MAX_BODY_BYTES:
            raise ValidationError(
                "PAYLOAD_TOO_LARGE",
                f"request body exceeds {MAX_BODY_BYTES} bytes",
                status=413,
            )

        raw_bytes = self.rfile.read(length)
        if len(raw_bytes) != length:
            raise ValidationError("INVALID_BODY", "incomplete request body", status=400)
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError("INVALID_ENCODING", "request body must be valid UTF-8", status=400) from exc
        try:
            return json.loads(text, parse_constant=_reject_json_constant)
        except json.JSONDecodeError as exc:
            raise ValidationError("INVALID_JSON", f"malformed JSON: {exc.msg}", status=400) from exc

    def _route_known_methods(self, path: str) -> str | None:
        if path in {"/health", "/search"}:
            return "GET"
        if path == "/ingest":
            return "POST"
        if path.startswith("/items/"):
            return "GET"
        return None

    def _dispatch(self, method: str) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path

        try:
            if path == "/health":
                if method != "GET":
                    self._send_error(405, "METHOD_NOT_ALLOWED", "use GET for /health", extra_headers={"Allow": "GET"})
                    return
                self._send_json(
                    200,
                    {
                        "status": "ok",
                        "service": SERVICE_NAME,
                        "version": __version__,
                        "mode": "read_only_external",
                        "live": False,
                        "read_only_external": True,
                        "mutations_disabled": self.server.mutations_disabled,
                        "item_count": self.server.store.count(),
                        "store_backend": "sqlite",
                        "timestamp_utc": utc_now_iso(),
                    },
                )
                return

            if path == "/ingest":
                if method != "POST":
                    self._send_error(405, "METHOD_NOT_ALLOWED", "use POST for /ingest", extra_headers={"Allow": "POST"})
                    return
                if self.server.mutations_disabled:
                    self._send_error(
                        403,
                        "READ_ONLY_MODE",
                        "ingestion is disabled when RESEARCH_API_READ_ONLY=true",
                    )
                    return
                raw_payload = self._read_json_body()
                normalized = validate_ingest_payload(raw_payload)
                record, deduplicated = self.server.store.ingest(normalized)
                self._send_json(200 if deduplicated else 201, record)
                return

            if path == "/search":
                if method != "GET":
                    self._send_error(405, "METHOD_NOT_ALLOWED", "use GET for /search", extra_headers={"Allow": "GET"})
                    return
                query_values = parse_qs(parsed.query, keep_blank_values=True)
                q, limit = validate_search_params(query_values)
                total_matches, results = self.server.store.search(q, limit=limit)
                self._send_json(
                    200,
                    {
                        "query": q,
                        "limit": limit,
                        "total_matches": total_matches,
                        "trust": TRUST_LABEL,
                        "results": results,
                    },
                )
                return

            if path.startswith("/items/"):
                if method != "GET":
                    self._send_error(405, "METHOD_NOT_ALLOWED", "use GET for /items/<id>", extra_headers={"Allow": "GET"})
                    return
                identifier = path[len("/items/") :]
                validated_id = validate_item_id(identifier)
                item = self.server.store.get_item(validated_id)
                if item is None:
                    self._send_error(404, "ITEM_NOT_FOUND", f"item '{validated_id}' not found")
                    return
                self._send_json(200, item)
                return

            self._send_error(404, "NOT_FOUND", f"route '{path}' not found")
        except ValidationError as exc:
            self._send_error(exc.status, exc.code, exc.message)
        except Exception:
            self._send_error(500, "INTERNAL_ERROR", "request failed closed")

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")
