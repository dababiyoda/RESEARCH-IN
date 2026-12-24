"""CLI entrypoint for RESEARCH-IN read-only external research API."""

from __future__ import annotations

import os
import signal
import sys
import threading

from .server import ResearchHTTPServer
from .store import ResearchStore


def _is_truthy(value: str | None) -> bool:
    return (value or "").strip().lower() in {"1", "true", "yes", "on"}


def main() -> int:
    # Hard guardrail: this adapter is strictly read-only-external / dry-run safe.
    if _is_truthy(os.environ.get("LIVE")) or _is_truthy(os.environ.get("RESEARCH_IN_LIVE")):
        sys.stderr.write("REFUSED: RESEARCH-IN read-only API cannot run with LIVE=true\n")
        return 2

    host = os.environ.get("RESEARCH_IN_HOST", "127.0.0.1")
    raw_port = os.environ.get("RESEARCH_IN_PORT", "8080")
    try:
        port = int(raw_port)
    except ValueError:
        sys.stderr.write(f"ERROR: invalid RESEARCH_IN_PORT: {raw_port!r}\n")
        return 2
    if port < 0 or port > 65535:
        sys.stderr.write(f"ERROR: RESEARCH_IN_PORT out of range: {port}\n")
        return 2

    db_path = os.environ.get("RESEARCH_IN_DB_PATH", "/data/research.sqlite3")
    mutations_disabled = _is_truthy(os.environ.get("RESEARCH_API_READ_ONLY"))

    store = ResearchStore(db_path=db_path)
    server = ResearchHTTPServer((host, port), store, mutations_disabled=mutations_disabled)
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: object) -> None:
        if not stop_event.is_set():
            stop_event.set()
            threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    actual_host, actual_port = server.server_address[:2]
    sys.stdout.write(
        f"research-in-readonly-api listening on {actual_host}:{actual_port} "
        f"(db={db_path}, live=false, read_only_external=true, mutations_disabled={mutations_disabled})\n"
    )
    sys.stdout.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        store.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
