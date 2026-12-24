"""Strict URL, SSRF, and payload validation for RESEARCH-IN ingest payloads."""

from __future__ import annotations

import ipaddress
import re
import socket
import unicodedata
from typing import Any
from urllib.parse import urlsplit, urlunsplit

MAX_URL_LENGTH = 2048
MAX_TITLE_LENGTH = 500
MAX_SUMMARY_LENGTH = 4000
MAX_CONTENT_LENGTH = 100_000
MAX_SOURCE_LENGTH = 120
MAX_TAGS = 32
MAX_TAG_LENGTH = 64
MAX_QUERY_LENGTH = 512
MAX_SEARCH_LIMIT = 100
MAX_BODY_BYTES = 262_144

ALLOWED_INGEST_KEYS = frozenset({"url", "title", "summary", "content", "source", "tags"})
ITEM_ID_RE = re.compile(r"^(?:[0-9a-f]{24}|[0-9a-f]{64})$")
CONTROL_OR_SPACE_RE = re.compile(r"[\x00-\x20\x7f]")
BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa", ".localdomain")
_IDNA_DOT_TRANSLATION = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})


class ValidationError(ValueError):
    """Raised when caller input fails strict schema or URL safety checks."""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _parse_ip_literal(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse standard and obfuscated (decimal/hex/octal/short) IP literals."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    # Catch obfuscated IPv4 literals accepted by POSIX inet_aton (e.g. 2130706433, 0x7f000001, 0177.0.0.1, 127.1).
    try:
        packed = socket.inet_aton(host)
    except OSError:
        return None
    return ipaddress.IPv4Address(packed)


def _is_forbidden_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        not addr.is_global
        or addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    )


def _normalize_host_candidate(host: str) -> str:
    """NFKC-normalize host, map IDNA dot equivalents to '.', strip trailing dots, and lowercase."""
    return unicodedata.normalize("NFKC", host).translate(_IDNA_DOT_TRANSLATION).rstrip(".").lower()


def _assert_host_allowed(candidate: str) -> None:
    if not candidate:
        raise ValidationError("INVALID_URL", "url must include a valid host")
    if candidate == "localhost" or candidate.endswith(BLOCKED_HOST_SUFFIXES):
        raise ValidationError("SSRF_BLOCKED", f"host '{candidate}' is blocked by SSRF guard")
    ip_literal = _parse_ip_literal(candidate)
    if ip_literal is not None and _is_forbidden_ip(ip_literal):
        raise ValidationError("SSRF_BLOCKED", f"IP address '{ip_literal}' is blocked by SSRF guard")


def _decode_punycode_labels(host_norm: str) -> str:
    parts: list[str] = []
    for label in host_norm.split("."):
        if label.startswith("xn--"):
            try:
                parts.append(label[4:].encode("ascii").decode("punycode"))
            except (UnicodeError, ValueError):
                parts.append(label)
        else:
            parts.append(label)
    return ".".join(parts)


def validate_and_normalize_url(raw_url: Any) -> str:
    """Validate an http(s) URL, blocking SSRF targets and embedded credentials."""
    if not isinstance(raw_url, str) or not raw_url:
        raise ValidationError("INVALID_URL", "url must be a non-empty string")
    if len(raw_url) > MAX_URL_LENGTH:
        raise ValidationError("INVALID_URL", f"url exceeds {MAX_URL_LENGTH} characters")
    if CONTROL_OR_SPACE_RE.search(raw_url):
        raise ValidationError("INVALID_URL", "url must not contain whitespace or control characters")

    try:
        parsed = urlsplit(raw_url)
    except ValueError as exc:
        raise ValidationError("INVALID_URL", "url is malformed") from exc
    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"}:
        raise ValidationError("INVALID_URL_SCHEME", "only http:// and https:// URLs are permitted")
    if parsed.username is not None or parsed.password is not None:
        raise ValidationError("INVALID_URL", "URLs must not embed credentials")

    host = parsed.hostname
    if not host:
        raise ValidationError("INVALID_URL", "url must include a host")
    if "%" in host:
        raise ValidationError("SSRF_BLOCKED", "IPv6 zone identifiers are not permitted")

    # Fail closed on any non-ASCII netloc or host (blocks fullwidth digits/letters, ideographic dots, and homoglyphs).
    if not parsed.netloc.isascii() or not host.isascii():
        _assert_host_allowed(_normalize_host_candidate(host))
        try:
            idna_ascii = host.encode("idna").decode("ascii")
        except UnicodeError:
            pass
        else:
            _assert_host_allowed(_normalize_host_candidate(idna_ascii))
        raise ValidationError("INVALID_URL", "url netloc and host must contain only ASCII characters")

    # Defense in depth: NFKC-normalize and validate against localhost, trailing-dot, and IP literal SSRF rules.
    host_norm = _normalize_host_candidate(host)
    if not host_norm.isascii():
        raise ValidationError("INVALID_URL", "normalized url host must contain only ASCII characters")
    _assert_host_allowed(host_norm)

    if any(label.startswith("xn--") for label in host_norm.split(".")):
        try:
            decoded_idna = host_norm.encode("ascii").decode("idna")
        except UnicodeError as exc:
            _assert_host_allowed(_normalize_host_candidate(_decode_punycode_labels(host_norm)))
            raise ValidationError("INVALID_URL", "url host contains invalid punycode") from exc
        _assert_host_allowed(_normalize_host_candidate(decoded_idna))

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationError("INVALID_URL", "url port must be an integer") from exc
    if port is not None and (port <= 0 or port > 65535):
        raise ValidationError("INVALID_URL", "url port must be between 1 and 65535")

    host_formatted = f"[{host_norm}]" if ":" in host_norm else host_norm
    if port is None or (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        netloc = host_formatted
    else:
        netloc = f"{host_formatted}:{port}"

    path = parsed.path or ""
    return urlunsplit((scheme, netloc, path, parsed.query, ""))


def _validate_optional_str(payload: dict[str, Any], key: str, max_len: int, default: str) -> str:
    value = payload.get(key, default)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValidationError("INVALID_FIELD", f"{key} must be a string")
    if "\x00" in value:
        raise ValidationError("INVALID_FIELD", f"{key} must not contain null bytes")
    trimmed = value.strip()
    if len(trimmed) > max_len:
        raise ValidationError("INVALID_FIELD", f"{key} exceeds {max_len} characters")
    return trimmed


def validate_ingest_payload(payload: Any) -> dict[str, Any]:
    """Validate and normalize a POST /ingest JSON body."""
    if not isinstance(payload, dict):
        raise ValidationError("INVALID_PAYLOAD", "request body must be a JSON object")

    unknown = sorted(set(payload.keys()) - ALLOWED_INGEST_KEYS)
    if unknown:
        raise ValidationError("INVALID_FIELD", f"unexpected field(s): {', '.join(unknown)}")

    if "url" not in payload:
        raise ValidationError("MISSING_FIELD", "url is required")
    canonical_url = validate_and_normalize_url(payload["url"])

    title = _validate_optional_str(payload, "title", MAX_TITLE_LENGTH, "") or canonical_url
    summary = _validate_optional_str(payload, "summary", MAX_SUMMARY_LENGTH, "")
    content = _validate_optional_str(payload, "content", MAX_CONTENT_LENGTH, "")
    source = _validate_optional_str(payload, "source", MAX_SOURCE_LENGTH, "manual") or "manual"

    raw_tags = payload.get("tags", [])
    if raw_tags is None:
        raw_tags = []
    if not isinstance(raw_tags, list):
        raise ValidationError("INVALID_FIELD", "tags must be a list of strings")
    if len(raw_tags) > MAX_TAGS:
        raise ValidationError("INVALID_FIELD", f"tags exceeds maximum count of {MAX_TAGS}")
    norm_tags: set[str] = set()
    for tag in raw_tags:
        if not isinstance(tag, str) or "\x00" in tag:
            raise ValidationError("INVALID_FIELD", "every tag must be a valid string")
        cleaned = tag.strip().lower()
        if not cleaned:
            continue
        if len(cleaned) > MAX_TAG_LENGTH:
            raise ValidationError("INVALID_FIELD", f"tag exceeds {MAX_TAG_LENGTH} characters")
        norm_tags.add(cleaned)

    return {
        "url": canonical_url,
        "title": title,
        "summary": summary,
        "content": content,
        "source": source,
        "tags": sorted(norm_tags),
    }


def validate_search_params(query_values: dict[str, list[str]]) -> tuple[str, int]:
    """Validate q and limit query parameters for GET /search."""
    raw_q = query_values.get("q", [""])[0]
    if not isinstance(raw_q, str) or "\x00" in raw_q:
        raise ValidationError("INVALID_QUERY", "q must be a valid string")
    q = raw_q.strip()
    if not q:
        raise ValidationError("INVALID_QUERY", "query parameter 'q' is required")
    if len(q) > MAX_QUERY_LENGTH:
        raise ValidationError("INVALID_QUERY", f"query parameter 'q' exceeds {MAX_QUERY_LENGTH} characters")

    raw_limit = query_values.get("limit", ["10"])[0]
    try:
        limit = int(raw_limit)
    except ValueError as exc:
        raise ValidationError("INVALID_LIMIT", "limit must be an integer") from exc
    if limit <= 0 or limit > MAX_SEARCH_LIMIT:
        raise ValidationError("INVALID_LIMIT", f"limit must be between 1 and {MAX_SEARCH_LIMIT}")
    return q, limit


def validate_item_id(identifier: str) -> str:
    """Validate item lookup identifier (24-hex id or 64-hex content_sha256)."""
    if not isinstance(identifier, str) or not ITEM_ID_RE.fullmatch(identifier):
        raise ValidationError("INVALID_ITEM_ID", "item id must be 24 or 64 lowercase hexadecimal characters")
    return identifier
