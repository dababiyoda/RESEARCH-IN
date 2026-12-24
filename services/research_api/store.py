"""Thread-safe SQLite store and deterministic BM25 search for RESEARCH-IN."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
from typing import Any

from . import TRUST_LABEL

TOKEN_RE = re.compile(r"[a-z0-9]+")
BM25_K1 = 1.2
BM25_B = 0.75
FIELD_WEIGHTS: dict[str, float] = {
    "title": 3.0,
    "tags": 2.5,
    "summary": 1.5,
    "content": 1.0,
    "url": 0.75,
}
SNIPPET_MAX_CHARS = 240


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def tokenize(text: str) -> list[str]:
    return TOKEN_RE.findall(text.lower())


def canonical_digest(normalized: dict[str, Any]) -> str:
    canonical_payload = {
        "content": normalized["content"],
        "source": normalized["source"],
        "summary": normalized["summary"],
        "tags": normalized["tags"],
        "title": normalized["title"],
        "url": normalized["url"],
    }
    encoded = json.dumps(
        canonical_payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _extract_snippet(row: dict[str, Any], query_terms: set[str]) -> str:
    candidates = [row["summary"], row["content"], row["title"]]
    text = next((part for part in candidates if part), row["url"])
    lower = text.lower()
    pos = -1
    for term in sorted(query_terms):
        idx = lower.find(term)
        if idx != -1 and (pos == -1 or idx < pos):
            pos = idx
    if len(text) <= SNIPPET_MAX_CHARS:
        return text
    if pos == -1:
        return text[: SNIPPET_MAX_CHARS - 3].rstrip() + "..."
    start = max(0, pos - 60)
    end = min(len(text), start + SNIPPET_MAX_CHARS - 6)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "..." + snippet
    if end < len(text):
        snippet = snippet + "..."
    return snippet


class ResearchStore:
    """Persistent SQLite storage for normalized, untrusted external research items."""

    def __init__(self, db_path: str = ":memory:") -> None:
        self.db_path = db_path
        if db_path != ":memory:":
            parent = Path(db_path).expanduser().resolve().parent
            parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS research_items (
                    id TEXT PRIMARY KEY,
                    content_sha256 TEXT NOT NULL UNIQUE,
                    url TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    content TEXT NOT NULL,
                    source TEXT NOT NULL,
                    tags_json TEXT NOT NULL,
                    ingested_at_utc TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_research_items_ingested_at "
                "ON research_items (ingested_at_utc)"
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM research_items").fetchone()
            return int(row["c"]) if row is not None else 0

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "url": row["url"],
            "title": row["title"],
            "summary": row["summary"],
            "content": row["content"],
            "source": row["source"],
            "tags": json.loads(row["tags_json"]),
            "content_sha256": row["content_sha256"],
            "ingested_at_utc": row["ingested_at_utc"],
            "trust": TRUST_LABEL,
            "live_fetch_performed": False,
            "authority_created": False,
        }

    def ingest(self, normalized: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        digest = canonical_digest(normalized)
        item_id = digest[:24]
        tags_json = json.dumps(normalized["tags"], separators=(",", ":"), ensure_ascii=True)
        now_utc = utc_now_iso()
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM research_items WHERE id = ?",
                (item_id,),
            ).fetchone()
            if existing is not None:
                record = self._row_to_record(existing)
                record["deduplicated"] = True
                return record, True

            self._conn.execute(
                """
                INSERT INTO research_items
                    (id, content_sha256, url, title, summary, content, source, tags_json, ingested_at_utc)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item_id,
                    digest,
                    normalized["url"],
                    normalized["title"],
                    normalized["summary"],
                    normalized["content"],
                    normalized["source"],
                    tags_json,
                    now_utc,
                ),
            )
            self._conn.commit()
            created = self._conn.execute(
                "SELECT * FROM research_items WHERE id = ?",
                (item_id,),
            ).fetchone()
            assert created is not None
            record = self._row_to_record(created)
            record["deduplicated"] = False
            return record, False

    def get_item(self, identifier: str) -> dict[str, Any] | None:
        column = "id" if len(identifier) == 24 else "content_sha256"
        with self._lock:
            row = self._conn.execute(
                f"SELECT * FROM research_items WHERE {column} = ?",
                (identifier,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def search(self, query: str, limit: int = 10) -> tuple[int, list[dict[str, Any]]]:
        query_tokens = tokenize(query)
        if not query_tokens:
            return 0, []
        query_counts = Counter(query_tokens)
        query_terms = set(query_counts.keys())

        with self._lock:
            rows = self._conn.execute("SELECT * FROM research_items").fetchall()
        if not rows:
            return 0, []

        docs: list[tuple[dict[str, Any], dict[str, float], float]] = []
        doc_freq: Counter[str] = Counter()
        total_len = 0.0

        for sqlite_row in rows:
            record = self._row_to_record(sqlite_row)
            weighted_tf: dict[str, float] = {}
            doc_len = 0.0
            fields = {
                "title": record["title"],
                "tags": " ".join(record["tags"]),
                "summary": record["summary"],
                "content": record["content"],
                "url": record["url"],
            }
            for field_name, field_text in fields.items():
                tokens = tokenize(field_text)
                weight = FIELD_WEIGHTS[field_name]
                doc_len += len(tokens) * weight
                for tok in tokens:
                    weighted_tf[tok] = weighted_tf.get(tok, 0.0) + weight

            for term in query_terms:
                if weighted_tf.get(term, 0.0) > 0.0:
                    doc_freq[term] += 1

            docs.append((record, weighted_tf, doc_len))
            total_len += doc_len

        num_docs = len(docs)
        avg_dl = (total_len / num_docs) if num_docs > 0 and total_len > 0 else 1.0

        scored: list[tuple[float, str, str, dict[str, Any]]] = []
        for record, weighted_tf, doc_len in docs:
            score = 0.0
            for term, q_tf in query_counts.items():
                tf = weighted_tf.get(term, 0.0)
                if tf <= 0.0:
                    continue
                df = doc_freq[term]
                idf = math.log(1.0 + (num_docs - df + 0.5) / (df + 0.5))
                denom = tf + BM25_K1 * (1.0 - BM25_B + BM25_B * (doc_len / avg_dl))
                score += idf * ((tf * (BM25_K1 + 1.0)) / denom) * q_tf
            if score <= 0.0:
                continue
            scored.append(
                (
                    score,
                    record["ingested_at_utc"],
                    record["id"],
                    {
                        "id": record["id"],
                        "title": record["title"],
                        "url": record["url"],
                        "snippet": _extract_snippet(record, query_terms),
                        "score": round(score, 6),
                        "content_sha256": record["content_sha256"],
                        "source": record["source"],
                        "tags": record["tags"],
                        "ingested_at_utc": record["ingested_at_utc"],
                        "trust": TRUST_LABEL,
                    },
                )
            )

        scored.sort(key=lambda entry: (-entry[0], entry[1], entry[2]))
        return len(scored), [entry[3] for entry in scored[:limit]]
