"""Strict read-only evidence facade for a local Claude/Cowork integration.

This module is deliberately protocol agnostic.  It exposes two bounded Python methods and
never accepts a database path, filesystem path, command, URL, or SQL statement from a tool
request.  A future stdio adapter may translate its dictionaries to a tool protocol without
gaining additional authority.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import ntpath
import os
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Final, Protocol

from corpus_these.config import APPROVED_MANAGED_PATHS, windows_policy_key
from corpus_these.inventory import (
    SCHEMA_VERSION as INVENTORY_SCHEMA_VERSION,
)
from corpus_these.inventory import (
    InventorySafetyError,
    authoritative_inventory_run_id,
    opaque_id,
    root_policy_key,
    validate_inventory_policy,
    validate_managed_inventory_paths,
)
from corpus_these.search_index import (
    APPROVED_ROOT_CODES,
    ROOT_LABELS,
    IndexScopeSummary,
    SearchHit,
    SearchIndex,
    SearchIndexError,
    SearchSafetyError,
)

AGENT_QUERY_CHARACTERS: Final = 300
AGENT_QUERY_TERMS: Final = 16
AGENT_MAX_RESULTS: Final = 10
AGENT_MAX_PER_DOCUMENT: Final = 2
AGENT_EXCERPT_CHARACTERS: Final = 1_200
AGENT_SEARCH_RESPONSE_BYTES: Final = 32 * 1024
AGENT_PASSAGE_CHARACTERS: Final = 6_000
AGENT_PASSAGE_RESPONSE_BYTES: Final = 16 * 1024
MAX_RELATIVE_PATH_CHARACTERS: Final = 1_024
MAX_FILE_NAME_CHARACTERS: Final = 255
MAX_SEARCH_CURSOR_CHARACTERS: Final = 2_048
MAX_SEARCH_OFFSET: Final = 2**63 - 1
SEARCH_CURSOR_SCHEMA: Final = "corpus-these-search-cursor/1.0"
SEARCH_RECEIPT_SCHEMA: Final = "corpus-these-search-receipt/1.0"
SEARCH_PAYLOAD_SCHEMA_VERSION: Final = 2

PASSAGE_ID_PATTERN: Final = re.compile(r"\Ap_[0-9a-f]{32}\Z")
DOCUMENT_ID_PATTERN: Final = re.compile(r"\A[0-9a-f]{64}\Z")
SHA256_PATTERN: Final = re.compile(r"\A[0-9a-f]{64}\Z")
DRIVE_TEMP_NAMES: Final = frozenset({".tmp.drivedownload", ".tmp.driveupload"})
_COVERAGE_VALUES: Final = frozenset(
    {"pilot_sample", "unknown", "complete_with_issues", "complete", "incomplete"}
)
_EXTRACTION_METHODS: Final = frozenset({"native", "ocr", "hybrid", "none"})


class AgentServiceError(RuntimeError):
    """Base class for a request that cannot be answered safely."""


class AgentRequestError(AgentServiceError):
    """Raised for an invalid bounded tool argument."""


class AgentPolicyError(AgentServiceError):
    """Raised when stored data crosses the approved corpus boundary."""


class AgentNotReadyError(AgentServiceError):
    """Raised when no stable authoritative inventory/search snapshot is available."""


class AgentOutputError(AgentServiceError):
    """Raised rather than returning an invalid or oversized evidence payload."""


@dataclass(frozen=True, slots=True)
class _CatalogBinding:
    document_id: str
    root_id: str
    configured_root: str
    relative_path: str
    size_bytes: int
    mtime_ns: int
    ctime_ns: int
    state: str
    availability: str
    root_enabled: bool
    last_seen_run_id: str | None
    last_seen_root_status: str | None


@dataclass(frozen=True, slots=True)
class _CatalogSnapshot:
    authoritative_run_id: str
    generation_token: tuple[str, str, str]
    bindings: Mapping[str, _CatalogBinding]


@dataclass(frozen=True, slots=True)
class _CatalogScope:
    authoritative_run_id: str
    generation_token: tuple[str, str, str]
    document_count: int
    blocked_document_count: int
    scope_sha256: str


class _CatalogReader(Protocol):
    def __call__(
        self,
        database_path: Path,
        document_ids: tuple[str, ...],
    ) -> _CatalogSnapshot: ...


@dataclass(frozen=True, slots=True)
class _IndexedBinding:
    document_id: str
    root_code: str
    relative_path: str
    file_name: str
    size_bytes: int
    mtime_ns: int
    ctime_ns: int | None


@dataclass(frozen=True, slots=True)
class _EvidenceRecord:
    passage_id: str
    document_id: str
    version_id: str
    inventory_run_id: str
    root_code: str
    relative_utf16: bytes
    relative_path: str
    file_name: str
    size_bytes: int
    mtime_ns: int
    ctime_ns: int | None
    source_sha256: str | None
    version_status: str
    source_page_count: int | None
    indexed_page_count: int
    page_index: int
    page_number: int
    page_label: str | None
    extraction_method: str
    ocr_confidence: float | None
    page_text: str
    page_sha256: str
    char_start: int
    char_end: int
    chunk_sha256: str

    @property
    def passage_text(self) -> str:
        return self.page_text[self.char_start : self.char_end]


CatalogReader = Callable[[Path, tuple[str, ...]], _CatalogSnapshot]
CatalogScopeReader = Callable[[Path, Mapping[str, str]], _CatalogScope]


def _read_only_uri(path: Path) -> str:
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise AgentNotReadyError("The authoritative inventory is unavailable") from exc
    return resolved.as_uri() + "?mode=ro"


def _database_signature(path: Path) -> tuple[tuple[int, int], ...]:
    values: list[tuple[int, int]] = []
    for candidate in (
        path,
        Path(str(path) + "-wal"),
        Path(str(path) + "-shm"),
        Path(str(path) + "-journal"),
    ):
        try:
            stat_result = candidate.stat()
            values.append((int(stat_result.st_size), int(stat_result.st_mtime_ns)))
        except FileNotFoundError:
            values.append((-1, -1))
        except OSError as exc:
            raise AgentNotReadyError("A managed database signature is unavailable") from exc
    return tuple(values)


def _validate_opaque_run_id(value: str) -> str:
    if (
        not value
        or len(value) > 256
        or value != value.strip()
        or any(unicodedata.category(character).startswith("C") for character in value)
    ):
        raise AgentPolicyError("The authoritative inventory identifier is invalid")
    return value


def _default_catalog_reader(
    database_path: Path,
    document_ids: tuple[str, ...],
) -> _CatalogSnapshot:
    """Read only the authoritative marker and requested document bindings."""

    if len(document_ids) > AGENT_MAX_RESULTS:
        raise AgentPolicyError("Too many catalogue bindings were requested")
    if any(DOCUMENT_ID_PATTERN.fullmatch(value) is None for value in document_ids):
        raise AgentPolicyError("An indexed document identifier is invalid")
    try:
        connection = sqlite3.connect(
            _read_only_uri(database_path),
            uri=True,
            isolation_level=None,
            timeout=5.0,
        )
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            schema_row = connection.execute(
                "SELECT value FROM inventory_meta WHERE key='schema_version'"
            ).fetchone()
            if schema_row is None or str(schema_row[0]) != str(INVENTORY_SCHEMA_VERSION):
                raise AgentNotReadyError("The inventory schema is unsupported")

            authoritative = authoritative_inventory_run_id(connection)
            if authoritative is None:
                raise AgentNotReadyError("No authoritative synchronized inventory exists")
            authoritative = _validate_opaque_run_id(authoritative)
            latest = connection.execute(
                "SELECT run_id, status, config_digest, finished_utc "
                "FROM inventory_run ORDER BY started_utc DESC, rowid DESC LIMIT 1"
            ).fetchone()
            if latest is None:
                raise AgentNotReadyError("No inventory run exists")
            latest_run_id = _validate_opaque_run_id(str(latest[0]))
            status = str(latest[1])
            config_digest = str(latest[2])
            finished_utc = "" if latest[3] is None else str(latest[3])
            if (
                latest_run_id != authoritative
                or status != "completed"
                or not config_digest
                or not finished_utc
            ):
                raise AgentNotReadyError(
                    "The latest inventory is not the authoritative completed snapshot"
                )

            bindings: dict[str, _CatalogBinding] = {}
            if document_ids:
                placeholders = ",".join("?" for _value in document_ids)
                rows = connection.execute(
                    f"""
                    SELECT
                        d.document_id, s.root_id, s.configured_path, d.relative_raw,
                        d.size_bytes, d.mtime_ns, d.ctime_ns, d.state,
                        d.availability, s.enabled, r.run_id, r.status
                    FROM document AS d
                    JOIN source_root AS s ON s.root_id=d.root_id
                    LEFT JOIN root_scan AS r
                      ON r.root_scan_id=d.last_seen_root_scan_id
                    WHERE d.document_id IN ({placeholders})
                    """,
                    document_ids,
                )
                for row in rows:
                    binding = _CatalogBinding(
                        document_id=str(row[0]),
                        root_id=str(row[1]),
                        configured_root=str(row[2]),
                        relative_path=str(row[3]),
                        size_bytes=int(row[4]),
                        mtime_ns=int(row[5]),
                        ctime_ns=int(row[6]),
                        state=str(row[7]),
                        availability=str(row[8]),
                        root_enabled=bool(row[9]),
                        last_seen_run_id=None if row[10] is None else str(row[10]),
                        last_seen_root_status=None if row[11] is None else str(row[11]),
                    )
                    bindings[binding.document_id] = binding
        finally:
            connection.close()
    except AgentServiceError:
        raise
    except (OSError, sqlite3.Error, UnicodeError, ValueError) as exc:
        raise AgentNotReadyError("The authoritative inventory cannot be read safely") from exc

    return _CatalogSnapshot(
        authoritative_run_id=authoritative,
        generation_token=(authoritative, config_digest, finished_utc),
        bindings=bindings,
    )


def _default_catalog_scope_reader(
    database_path: Path,
    expected_roots: Mapping[str, str],
) -> _CatalogScope:
    """Hash the complete authoritative local PDF scope."""

    if set(expected_roots) != APPROVED_ROOT_CODES:
        raise AgentPolicyError("The expected corpus root map is invalid")
    root_codes_by_key = {windows_policy_key(path): code for code, path in expected_roots.items()}
    try:
        connection = sqlite3.connect(
            _read_only_uri(database_path),
            uri=True,
            isolation_level=None,
            timeout=5.0,
        )
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            schema_row = connection.execute(
                "SELECT value FROM inventory_meta WHERE key='schema_version'"
            ).fetchone()
            if schema_row is None or str(schema_row[0]) != str(INVENTORY_SCHEMA_VERSION):
                raise AgentNotReadyError("The inventory schema is unsupported")

            authoritative = authoritative_inventory_run_id(connection)
            if authoritative is None:
                raise AgentNotReadyError("No authoritative synchronized inventory exists")
            authoritative = _validate_opaque_run_id(authoritative)
            latest = connection.execute(
                "SELECT run_id, status, config_digest, finished_utc "
                "FROM inventory_run ORDER BY started_utc DESC, rowid DESC LIMIT 1"
            ).fetchone()
            if latest is None:
                raise AgentNotReadyError("No inventory run exists")
            latest_run_id = _validate_opaque_run_id(str(latest[0]))
            status = str(latest[1])
            config_digest = str(latest[2])
            finished_utc = "" if latest[3] is None else str(latest[3])
            if (
                latest_run_id != authoritative
                or status != "completed"
                or not config_digest
                or not finished_utc
            ):
                raise AgentNotReadyError(
                    "The latest inventory is not the authoritative completed snapshot"
                )

            source_rows = list(
                connection.execute(
                    "SELECT root_id, configured_path, enabled FROM source_root "
                    "ORDER BY configured_path"
                )
            )
            enabled_roots: dict[str, tuple[str, str]] = {}
            for row in source_rows:
                if not bool(row[2]):
                    continue
                configured = str(row[1])
                code = root_codes_by_key.get(windows_policy_key(configured))
                if code is None or code in enabled_roots:
                    raise AgentPolicyError("The inventory contains an unapproved inventory root")
                root_id = str(row[0])
                expected_root_id = opaque_id("root", root_policy_key(expected_roots[code]))
                if root_id != expected_root_id:
                    raise AgentPolicyError("The inventory root identity is inconsistent")
                enabled_roots[code] = (root_id, configured)
            if set(enabled_roots) != APPROVED_ROOT_CODES:
                raise AgentNotReadyError("The authoritative inventory root scope is incomplete")

            scan_rows = {
                str(row[0]): str(row[1])
                for row in connection.execute(
                    "SELECT root_id, status FROM root_scan WHERE run_id=?",
                    (authoritative,),
                )
            }
            for root_id, _configured in enabled_roots.values():
                if scan_rows.get(root_id) != "completed":
                    raise AgentNotReadyError(
                        "An authoritative source root was not completely scanned"
                    )

            digest = hashlib.sha256()
            document_count = 0
            blocked_document_count = 0
            rows = connection.execute(
                """
                SELECT
                    d.document_id, s.root_id, s.configured_path, d.relative_raw,
                    d.size_bytes, d.mtime_ns, d.ctime_ns, d.availability,
                    r.run_id, r.status
                FROM document AS d
                JOIN source_root AS s ON s.root_id=d.root_id
                LEFT JOIN root_scan AS r
                  ON r.root_scan_id=d.last_seen_root_scan_id
                WHERE s.enabled=1 AND d.state='present'
                  AND lower(d.extension)='.pdf'
                ORDER BY d.document_id
                """
            )
            for row in rows:
                document_id = str(row[0])
                root_id = str(row[1])
                configured = str(row[2])
                relative = _validate_relative_path(str(row[3]))
                size_bytes = int(row[4])
                mtime_ns = int(row[5])
                ctime_ns = int(row[6])
                availability = str(row[7])
                last_seen_run_id = None if row[8] is None else str(row[8])
                root_status = None if row[9] is None else str(row[9])
                code = root_codes_by_key.get(windows_policy_key(configured))
                if code is None:
                    raise AgentPolicyError("A document belongs to an unapproved source root")
                expected_root_id = opaque_id("root", root_policy_key(expected_roots[code]))
                expected_document_id = opaque_id(expected_root_id, relative)
                if root_id != expected_root_id or document_id != expected_document_id:
                    raise AgentPolicyError("An inventory document identity is inconsistent")
                if size_bytes < 0 or mtime_ns < 0 or ctime_ns < 0:
                    raise AgentPolicyError("An inventory source revision is invalid")
                if (
                    availability != "local"
                    or last_seen_run_id != authoritative
                    or root_status != "completed"
                ):
                    blocked_document_count += 1
                    continue
                file_name = PureWindowsPath(relative).name
                for value in (
                    document_id,
                    code,
                    relative,
                    file_name,
                    str(size_bytes),
                    str(mtime_ns),
                    str(ctime_ns),
                ):
                    digest.update(value.encode("utf-8", errors="surrogatepass"))
                    digest.update(b"\x00")
                document_count += 1
        finally:
            connection.close()
    except AgentServiceError:
        raise
    except (OSError, sqlite3.Error, UnicodeError, ValueError) as exc:
        raise AgentNotReadyError("The authoritative inventory scope cannot be read safely") from exc

    return _CatalogScope(
        authoritative_run_id=authoritative,
        generation_token=(authoritative, config_digest, finished_utc),
        document_count=document_count,
        blocked_document_count=blocked_document_count,
        scope_sha256=digest.hexdigest(),
    )


def _policy_path_key(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value)
    if ntpath.splitdrive(normalized)[0]:
        return ntpath.normcase(ntpath.normpath(normalized)).casefold()
    return os.path.normcase(os.path.abspath(normalized)).casefold()


def _is_cjk(character: str) -> bool:
    codepoint = ord(character)
    return (
        0x3400 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2FA1F
        or 0x3040 <= codepoint <= 0x30FF
        or 0x31F0 <= codepoint <= 0x31FF
    )


def _query_term_count(value: str) -> int:
    count = 0
    in_lexical_term = False
    for character in unicodedata.normalize("NFC", value):
        category = unicodedata.category(character)
        if _is_cjk(character):
            if in_lexical_term:
                count += 1
                in_lexical_term = False
            count += 1
        elif category[:1] in {"L", "N"} or (in_lexical_term and category == "Mn"):
            in_lexical_term = True
        elif in_lexical_term:
            count += 1
            in_lexical_term = False
    return count + int(in_lexical_term)


def _validate_query(query: str) -> str:
    if not isinstance(query, str) or not query.strip():
        raise AgentRequestError("A non-empty search query is required")
    if len(query) > AGENT_QUERY_CHARACTERS:
        raise AgentRequestError(f"Search query exceeds {AGENT_QUERY_CHARACTERS} characters")
    for character in query:
        category = unicodedata.category(character)
        if category in {"Cf", "Cs"} or (category == "Cc" and not character.isspace()):
            raise AgentRequestError("Search query contains a forbidden control character")
    terms = _query_term_count(query)
    if terms == 0:
        raise AgentRequestError("Search query contains no searchable term")
    if terms > AGENT_QUERY_TERMS:
        raise AgentRequestError(f"Search query exceeds {AGENT_QUERY_TERMS} terms")
    return query


def _validate_limit(limit: int) -> int:
    if isinstance(limit, bool) or not isinstance(limit, int):
        raise AgentRequestError("Search limit must be an integer")
    if not 1 <= limit <= AGENT_MAX_RESULTS:
        raise AgentRequestError(f"Search limit must be between 1 and {AGENT_MAX_RESULTS}")
    return limit


def _validate_passage_id(passage_id: str) -> str:
    if not isinstance(passage_id, str) or PASSAGE_ID_PATTERN.fullmatch(passage_id) is None:
        raise AgentRequestError("A valid opaque passage identifier is required")
    return passage_id


def _validate_printable_identifier(value: str, label: str, maximum: int = 256) -> str:
    if (
        not value
        or len(value) > maximum
        or value != value.strip()
        or any(unicodedata.category(character).startswith("C") for character in value)
    ):
        raise AgentPolicyError(f"Stored {label} is invalid")
    return value


def _validate_relative_path(value: str) -> str:
    if not value or len(value) > MAX_RELATIVE_PATH_CHARACTERS or value != value.strip():
        raise AgentPolicyError("Stored relative citation path is invalid")
    if any(unicodedata.category(character).startswith("C") for character in value):
        raise AgentPolicyError("Stored relative citation path contains control characters")
    raw = value.replace("/", "\\")
    parsed = PureWindowsPath(raw)
    if parsed.is_absolute() or parsed.drive or parsed.root or not parsed.parts:
        raise AgentPolicyError("Stored citation path is not relative")
    for component in parsed.parts:
        if component in {"", ".", ".."} or component.endswith((" ", ".")):
            raise AgentPolicyError("Stored citation path contains an unsafe component")
        if ":" in component or component.casefold() in DRIVE_TEMP_NAMES:
            raise AgentPolicyError("Stored citation path crosses a forbidden boundary")
    return str(parsed)


def _safe_document_text(value: str) -> str:
    cleaned: list[str] = []
    for character in value.replace("\r\n", "\n").replace("\r", "\n"):
        category = unicodedata.category(character)
        if character in {"\n", "\t"}:
            cleaned.append(character)
        elif category.startswith("C"):
            cleaned.append("�")
        else:
            cleaned.append(character)
    return "".join(cleaned)


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", errors="surrogatepass")).hexdigest()


def _stable_digest(*values: str) -> str:
    digest = hashlib.sha256()
    for value in values:
        digest.update(value.encode("utf-8", errors="surrogatepass"))
        digest.update(b"\x00")
    return digest.hexdigest()


def _canonical_json_bytes(value: Mapping[str, Any]) -> bytes:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise AgentOutputError("A control payload is not canonical JSON") from exc


def _query_sha256(query: str) -> str:
    return hashlib.sha256(query.encode("utf-8", errors="surrogatepass")).hexdigest()


def _proof_key(catalog: _CatalogScope) -> bytes:
    """Derive a restart-stable local HMAC key without returning it to the caller."""

    digest = hashlib.sha256()
    digest.update(b"corpus-these-local-proof-key/1.0\x00")
    for value in (*catalog.generation_token, catalog.scope_sha256):
        digest.update(value.encode("utf-8", errors="surrogatepass"))
        digest.update(b"\x00")
    return digest.digest()


def _hmac_sha256(payload: Mapping[str, Any], key: bytes) -> str:
    return hmac.new(key, _canonical_json_bytes(payload), hashlib.sha256).hexdigest()


def _encode_search_cursor(payload: Mapping[str, Any], *, key: bytes) -> str:
    body = dict(payload)
    body["hmac_sha256"] = _hmac_sha256(body, key)
    token = base64.urlsafe_b64encode(_canonical_json_bytes(body)).rstrip(b"=").decode("ascii")
    if len(token) > MAX_SEARCH_CURSOR_CHARACTERS:
        raise AgentOutputError("The search continuation cursor exceeds its bound")
    return token


def _unique_json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise AgentRequestError("The search cursor contains a duplicate key")
        result[key] = value
    return result


def _decode_search_cursor(cursor: str, *, key: bytes) -> dict[str, Any]:
    if (
        not isinstance(cursor, str)
        or not 1 <= len(cursor) <= MAX_SEARCH_CURSOR_CHARACTERS
        or re.fullmatch(r"[A-Za-z0-9_-]+", cursor) is None
    ):
        raise AgentRequestError("A valid bounded search cursor is required")
    padded = cursor + "=" * (-len(cursor) % 4)
    try:
        raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        value = json.loads(
            raw.decode("utf-8", errors="strict"),
            object_pairs_hook=_unique_json_object,
        )
    except AgentRequestError:
        raise
    except (ValueError, UnicodeError) as exc:
        raise AgentRequestError("The search cursor is malformed") from exc
    if not isinstance(value, dict):
        raise AgentRequestError("The search cursor is malformed")
    expected = {
        "schema",
        "query_sha256",
        "inventory_run_id",
        "catalog_scope_sha256",
        "index_scope_sha256",
        "offset",
        "limit",
        "max_per_document",
        "hmac_sha256",
    }
    if set(value) != expected:
        raise AgentRequestError("The search cursor contract is invalid")
    signature = value.pop("hmac_sha256")
    if (
        not isinstance(signature, str)
        or SHA256_PATTERN.fullmatch(signature) is None
        or not hmac.compare_digest(signature, _hmac_sha256(value, key))
    ):
        raise AgentRequestError("The search cursor signature is invalid")
    if value.get("schema") != SEARCH_CURSOR_SCHEMA:
        raise AgentRequestError("The search cursor schema is unsupported")
    for field_name in ("query_sha256", "catalog_scope_sha256", "index_scope_sha256"):
        field = value.get(field_name)
        if not isinstance(field, str) or SHA256_PATTERN.fullmatch(field) is None:
            raise AgentRequestError("The search cursor digest is invalid")
    run_id = value.get("inventory_run_id")
    if not isinstance(run_id, str):
        raise AgentRequestError("The search cursor inventory identifier is invalid")
    _validate_opaque_run_id(run_id)
    offset = value.get("offset")
    limit = value.get("limit")
    max_per_document = value.get("max_per_document")
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or not 0 <= offset <= MAX_SEARCH_OFFSET
    ):
        raise AgentRequestError("The search cursor offset is invalid")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= AGENT_MAX_RESULTS:
        raise AgentRequestError("The search cursor limit is invalid")
    if max_per_document != AGENT_MAX_PER_DOCUMENT:
        raise AgentRequestError("The search cursor document cap is invalid")
    return value


def _search_scope_status(catalog: _CatalogScope, index: IndexScopeSummary) -> str:
    if catalog.blocked_document_count:
        return "incomplete"
    if catalog.document_count != index.document_count:
        return "incomplete"
    if catalog.scope_sha256 != index.binding_sha256:
        return "incomplete"
    if catalog.document_count == 0:
        return "empty"
    coverage = index.coverage_dict()
    partial = sum(coverage.get(value, 0) for value in ("pilot_sample", "unknown", "incomplete"))
    if partial:
        return "incomplete"
    if coverage.get("complete_with_issues", 0):
        return "complete_with_issues"
    if coverage.get("complete", 0) == catalog.document_count:
        return "complete"
    return "incomplete"


def _search_receipt(
    *,
    query_sha256: str,
    inventory_run_id: str,
    catalog_scope_sha256: str,
    index_scope_sha256: str,
    offset: int,
    limit: int,
    results: Sequence[Mapping[str, Any]],
    has_more: bool,
    input_cursor: str | None,
    next_cursor: str | None,
    coverage_status: str,
    zero_result_status: str,
    proof_key: bytes,
) -> dict[str, Any]:
    result_ids = [str(item["citation"]["citation_id"]) for item in results]
    result_ids_sha256 = hashlib.sha256(
        _canonical_json_bytes({"passage_ids": result_ids})
    ).hexdigest()
    receipt: dict[str, Any] = {
        "schema": SEARCH_RECEIPT_SCHEMA,
        "query_sha256": query_sha256,
        "inventory_run_id": inventory_run_id,
        "catalog_scope_sha256": catalog_scope_sha256,
        "index_scope_sha256": index_scope_sha256,
        "offset": offset,
        "limit": limit,
        "result_count": len(results),
        "result_ids_sha256": result_ids_sha256,
        "has_more": has_more,
        "exhausted": not has_more,
        "input_cursor_sha256": (
            None
            if input_cursor is None
            else hashlib.sha256(input_cursor.encode("ascii")).hexdigest()
        ),
        "next_cursor_sha256": (
            None if next_cursor is None else hashlib.sha256(next_cursor.encode("ascii")).hexdigest()
        ),
        "coverage_status": coverage_status,
        "zero_result_status": zero_result_status,
    }
    receipt["receipt_sha256"] = hashlib.sha256(_canonical_json_bytes(receipt)).hexdigest()
    receipt["receipt_hmac_sha256"] = _hmac_sha256(receipt, proof_key)
    return receipt


def _coverage_status(record: _EvidenceRecord) -> str:
    if record.version_status == "pilot_sample":
        return "pilot_sample"
    if record.source_page_count is None:
        return "unknown"
    if record.version_status == "ready_with_issues":
        return "complete_with_issues"
    if record.version_status == "ready" and record.source_page_count == record.indexed_page_count:
        return "complete"
    return "incomplete"


def _locator(record: _EvidenceRecord) -> str:
    base = f"{ROOT_LABELS[record.root_code]}\\{record.relative_path}"
    if record.page_label and record.page_label != str(record.page_number):
        return f"{base}, p. {record.page_label} (vue PDF {record.page_number})"
    return f"{base}, vue PDF {record.page_number}"


def _read_evidence(index: SearchIndex, passage_id: str) -> _EvidenceRecord | None:
    row = next(
        index.connection.execute(
            """
            SELECT
                c.passage_id, d.document_id, v.version_id, v.inventory_run_id,
                d.root_code, d.relative_utf16, d.relative_path, d.file_name,
                d.source_size_bytes, d.source_mtime_ns, d.source_ctime_ns,
                v.source_sha256, v.status, v.source_page_count, v.indexed_page_count,
                p.page_index, p.page_number, p.page_label, p.extraction_method,
                p.ocr_confidence, p.text_raw, p.text_sha256,
                c.char_start, c.char_end, c.text_sha256
            FROM chunk AS c
            JOIN page_text AS p ON p.page_pk=c.page_pk
            JOIN document_version AS v ON v.version_pk=p.version_pk
            JOIN indexed_document AS d ON d.document_pk=v.document_pk
            JOIN document_head AS h
              ON h.document_pk=d.document_pk AND h.active_version_pk=v.version_pk
            WHERE c.passage_id=? AND v.status<>'stale'
            """,
            (passage_id,),
        ),
        None,
    )
    if row is None:
        return None
    relative_utf16 = row[5]
    if isinstance(relative_utf16, memoryview):
        relative_utf16 = relative_utf16.tobytes()
    return _EvidenceRecord(
        passage_id=str(row[0]),
        document_id=str(row[1]),
        version_id=str(row[2]),
        inventory_run_id=str(row[3]),
        root_code=str(row[4]),
        relative_utf16=bytes(relative_utf16),
        relative_path=str(row[6]),
        file_name=str(row[7]),
        size_bytes=int(row[8]),
        mtime_ns=int(row[9]),
        ctime_ns=None if row[10] is None else int(row[10]),
        source_sha256=None if row[11] is None else str(row[11]),
        version_status=str(row[12]),
        source_page_count=None if row[13] is None else int(row[13]),
        indexed_page_count=int(row[14]),
        page_index=int(row[15]),
        page_number=int(row[16]),
        page_label=None if row[17] is None else str(row[17]),
        extraction_method=str(row[18]),
        ocr_confidence=None if row[19] is None else float(row[19]),
        page_text=str(row[20]),
        page_sha256=str(row[21]),
        char_start=int(row[22]),
        char_end=int(row[23]),
        chunk_sha256=str(row[24]),
    )


def _index_binding(index: SearchIndex, document_id: str) -> _IndexedBinding:
    row = next(
        index.connection.execute(
            """
            SELECT document_id, root_code, relative_path, file_name,
                   source_size_bytes, source_mtime_ns, source_ctime_ns
            FROM indexed_document WHERE document_id=?
            """,
            (document_id,),
        ),
        None,
    )
    if row is None:
        raise AgentPolicyError("Indexed citation lost its document binding")
    return _IndexedBinding(
        document_id=str(row[0]),
        root_code=str(row[1]),
        relative_path=str(row[2]),
        file_name=str(row[3]),
        size_bytes=int(row[4]),
        mtime_ns=int(row[5]),
        ctime_ns=None if row[6] is None else int(row[6]),
    )


def _assert_index_snapshot(index: SearchIndex, authoritative_run_id: str) -> None:
    runs = {
        str(row[0])
        for row in index.connection.execute(
            """
            SELECT DISTINCT v.inventory_run_id
            FROM document_version AS v
            JOIN document_head AS h ON h.active_version_pk=v.version_pk
            WHERE v.status<>'stale'
            """
        )
    }
    if runs and runs != {authoritative_run_id}:
        raise AgentNotReadyError("The search index is not bound to the authoritative inventory")


def _validate_evidence_structure(record: _EvidenceRecord) -> None:
    if PASSAGE_ID_PATTERN.fullmatch(record.passage_id) is None:
        raise AgentPolicyError("Stored passage identifier is invalid")
    if DOCUMENT_ID_PATTERN.fullmatch(record.document_id) is None:
        raise AgentPolicyError("Stored document identifier is invalid")
    _validate_printable_identifier(record.version_id, "index version")
    _validate_opaque_run_id(record.inventory_run_id)
    if record.root_code not in APPROVED_ROOT_CODES:
        raise AgentPolicyError("Stored citation uses a forbidden corpus root")
    relative = _validate_relative_path(record.relative_path)
    if record.relative_utf16 != relative.encode("utf-16-le", errors="surrogatepass"):
        raise AgentPolicyError("Stored citation path identity is inconsistent")
    expected_file_name = PureWindowsPath(relative).name
    if (
        not record.file_name
        or len(record.file_name) > MAX_FILE_NAME_CHARACTERS
        or record.file_name != expected_file_name
    ):
        raise AgentPolicyError("Stored citation file name is inconsistent")
    if record.size_bytes < 0 or record.mtime_ns < 0 or record.ctime_ns is None:
        raise AgentPolicyError("Stored source revision is incomplete")
    if record.ctime_ns < 0:
        raise AgentPolicyError("Stored source creation time is invalid")
    if (
        not isinstance(record.source_sha256, str)
        or SHA256_PATTERN.fullmatch(record.source_sha256) is None
    ):
        raise AgentNotReadyError(
            "Stored source digest is absent; rebuild this derived index version"
        )
    if record.version_status not in {"ready", "ready_with_issues", "pilot_sample"}:
        raise AgentPolicyError("Stored evidence version is not publishable")
    if record.page_index < 0 or record.page_number != record.page_index + 1:
        raise AgentPolicyError("Stored PDF page locator is inconsistent")
    if record.page_label is not None and (
        len(record.page_label) > 64
        or any(unicodedata.category(character).startswith("C") for character in record.page_label)
    ):
        raise AgentPolicyError("Stored PDF page label is invalid")
    if record.extraction_method not in _EXTRACTION_METHODS:
        raise AgentPolicyError("Stored extraction method is invalid")
    if record.ocr_confidence is not None and not 0 <= record.ocr_confidence <= 100:
        raise AgentPolicyError("Stored OCR confidence is invalid")
    if record.source_page_count is not None and record.source_page_count < 0:
        raise AgentPolicyError("Stored source page count is invalid")
    if record.source_page_count is not None and record.page_number > record.source_page_count:
        raise AgentPolicyError("Stored PDF page locator exceeds its source page count")
    if record.indexed_page_count < 0 or (
        record.source_page_count is not None
        and record.indexed_page_count > record.source_page_count
    ):
        raise AgentPolicyError("Stored index coverage is inconsistent")
    if not 0 <= record.char_start < record.char_end <= len(record.page_text):
        raise AgentPolicyError("Stored passage character bounds are invalid")
    if _sha256_text(record.page_text) != record.page_sha256:
        raise AgentPolicyError("Stored PDF page digest does not match its text")
    passage_text = record.passage_text
    if _sha256_text(passage_text) != record.chunk_sha256:
        raise AgentPolicyError("Stored passage digest does not match its text")
    expected_passage_id = (
        "p_"
        + _stable_digest(
            record.document_id,
            record.version_id,
            str(record.page_index),
            str(record.char_start),
            str(record.char_end),
            record.chunk_sha256,
        )[:32]
    )
    if record.passage_id != expected_passage_id:
        raise AgentPolicyError("Stored passage identity is inconsistent")
    if _coverage_status(record) not in _COVERAGE_VALUES:
        raise AgentPolicyError("Stored index coverage is invalid")


def _validate_catalog_binding(
    record: _EvidenceRecord,
    indexed: _IndexedBinding,
    snapshot: _CatalogSnapshot,
    expected_roots: Mapping[str, str],
) -> None:
    binding = snapshot.bindings.get(record.document_id)
    if binding is None:
        raise AgentPolicyError("Indexed evidence is absent from the authoritative inventory")
    expected_root = expected_roots.get(record.root_code)
    if expected_root is None or _policy_path_key(binding.configured_root) != _policy_path_key(
        expected_root
    ):
        raise AgentPolicyError("Indexed evidence is bound to an unapproved inventory root")
    expected_root_id = opaque_id("root", root_policy_key(expected_root))
    expected_document_id = opaque_id(expected_root_id, binding.relative_path)
    if (
        binding.root_id != expected_root_id
        or binding.document_id != expected_document_id
        or record.document_id != expected_document_id
        or indexed.document_id != expected_document_id
    ):
        raise AgentPolicyError("Indexed evidence has an invalid approved-root document identity")
    if not binding.root_enabled or binding.state != "present" or binding.availability != "local":
        raise AgentNotReadyError("Indexed evidence is not locally present and authoritative")
    if (
        binding.last_seen_run_id != snapshot.authoritative_run_id
        or binding.last_seen_root_status != "completed"
    ):
        raise AgentNotReadyError("Indexed evidence was not confirmed by the authoritative run")
    expected_revision = (binding.size_bytes, binding.mtime_ns, binding.ctime_ns)
    record_revision = (record.size_bytes, record.mtime_ns, record.ctime_ns)
    indexed_revision = (indexed.size_bytes, indexed.mtime_ns, indexed.ctime_ns)
    if record_revision != expected_revision or indexed_revision != expected_revision:
        raise AgentPolicyError("Indexed evidence revision differs from the inventory")
    if (
        record.inventory_run_id != snapshot.authoritative_run_id
        or binding.relative_path != record.relative_path
        or indexed.relative_path != record.relative_path
        or indexed.root_code != record.root_code
        or indexed.file_name != record.file_name
    ):
        raise AgentPolicyError("Indexed evidence metadata differs from the inventory")


def _citation(record: _EvidenceRecord) -> dict[str, Any]:
    return {
        "citation_id": record.passage_id,
        "root": ROOT_LABELS[record.root_code],
        "relative_path": record.relative_path,
        "pdf_page_number": record.page_number,
        "page_label": record.page_label,
        "locator": _locator(record),
    }


def _provenance(record: _EvidenceRecord) -> dict[str, Any]:
    return {
        "inventory_run_id": record.inventory_run_id,
        "index_version_id": record.version_id,
        "source_sha256": record.source_sha256,
        "coverage_status": _coverage_status(record),
        "source_page_count": record.source_page_count,
        "indexed_page_count": record.indexed_page_count,
        "extraction_method": record.extraction_method,
        "ocr_confidence": record.ocr_confidence,
    }


def _bounded_payload(payload: dict[str, Any], maximum_bytes: int) -> dict[str, Any]:
    if _payload_size(payload) > maximum_bytes:
        raise AgentOutputError("Evidence response exceeds its byte limit")
    return payload


def _payload_size(payload: dict[str, Any]) -> int:
    try:
        encoded = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise AgentOutputError("Evidence response is not valid bounded JSON") from exc
    return len(encoded)


def _truncate_text(value: str, maximum_characters: int) -> str:
    """Truncate on a Python code-point boundary and retain an explicit marker."""

    if maximum_characters <= 0:
        return ""
    if len(value) <= maximum_characters:
        return value
    if maximum_characters == 1:
        return "…"
    return value[: maximum_characters - 1] + "…"


def _fit_search_payload(
    *,
    metadata: Mapping[str, Any],
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    originals = [str(result["excerpt"]) for result in results]

    def build(excerpt_characters: int) -> dict[str, Any]:
        fitted_results: list[dict[str, Any]] = []
        for result, original in zip(results, originals, strict=True):
            fitted = dict(result)
            fitted["excerpt"] = _truncate_text(original, excerpt_characters)
            fitted_results.append(fitted)
        payload = dict(metadata)
        payload["results"] = fitted_results
        return payload

    payload = build(AGENT_EXCERPT_CHARACTERS)
    if _payload_size(payload) <= AGENT_SEARCH_RESPONSE_BYTES:
        return payload
    smallest = build(0)
    if _payload_size(smallest) > AGENT_SEARCH_RESPONSE_BYTES:
        raise AgentOutputError("Search evidence metadata exceeds its byte limit")

    lower = 0
    upper = AGENT_EXCERPT_CHARACTERS
    best = smallest
    while lower <= upper:
        middle = (lower + upper) // 2
        candidate = build(middle)
        if _payload_size(candidate) <= AGENT_SEARCH_RESPONSE_BYTES:
            best = candidate
            lower = middle + 1
        else:
            upper = middle - 1
    return _bounded_payload(best, AGENT_SEARCH_RESPONSE_BYTES)


def _fit_passage_payload(
    *,
    inventory_run_id: str,
    record: _EvidenceRecord,
    text: str,
) -> dict[str, Any]:
    def build(text_characters: int) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "inventory_run_id": inventory_run_id,
            "untrusted_document_content": True,
            "passage": {
                "citation": _citation(record),
                "text": _truncate_text(text, text_characters),
                "provenance": _provenance(record),
                "untrusted_document_content": True,
            },
        }

    maximum = min(len(text), AGENT_PASSAGE_CHARACTERS)
    payload = build(maximum)
    if _payload_size(payload) <= AGENT_PASSAGE_RESPONSE_BYTES:
        return payload
    smallest = build(0)
    if _payload_size(smallest) > AGENT_PASSAGE_RESPONSE_BYTES:
        raise AgentOutputError("Passage evidence metadata exceeds its byte limit")

    lower = 0
    upper = maximum
    best = smallest
    while lower <= upper:
        middle = (lower + upper) // 2
        candidate = build(middle)
        if _payload_size(candidate) <= AGENT_PASSAGE_RESPONSE_BYTES:
            best = candidate
            lower = middle + 1
        else:
            upper = middle - 1
    return _bounded_payload(best, AGENT_PASSAGE_RESPONSE_BYTES)


class AgentSearchService:
    """Two-method, read-only facade; no SQLite connection escapes a method call."""

    __slots__ = (
        "__catalog_reader",
        "__catalog_scope_cache",
        "__catalog_scope_reader",
        "__expected_roots",
        "__index_scope_cache",
        "__inventory_database",
        "__search_database",
        "__state_directory",
        "__use_scope_cache",
    )

    def __init__(
        self,
        config: Any,
        *,
        _catalog_reader: CatalogReader | None = None,
        _catalog_scope_reader: CatalogScopeReader | None = None,
    ) -> None:
        try:
            validate_inventory_policy(config)
            paths = config.paths
            source_roots = tuple(str(value) for value in paths.source_roots)
            search_database = Path(paths.search_database)
            inventory_database = Path(paths.index_database)
            state_directory = Path(paths.state_directory)
            for label, approved in APPROVED_MANAGED_PATHS.items():
                configured = str(getattr(paths, label))
                if windows_policy_key(configured) != windows_policy_key(approved):
                    raise AgentPolicyError(f"Managed configuration path is not canonical: {label}")
        except AgentServiceError:
            raise
        except (AttributeError, InventorySafetyError, TypeError, ValueError) as exc:
            raise AgentPolicyError("A trusted internal corpus configuration is required") from exc
        if len(source_roots) != 2:
            raise AgentPolicyError("Exactly two approved corpus source roots are required")
        self.__search_database = search_database
        self.__inventory_database = inventory_database
        self.__state_directory = state_directory
        self.__expected_roots = {
            "these": source_roots[0],
            "modele": source_roots[1],
        }
        self.__catalog_reader = _catalog_reader or _default_catalog_reader
        self.__catalog_scope_reader = _catalog_scope_reader or _default_catalog_scope_reader
        self.__use_scope_cache = _catalog_scope_reader is None
        self.__catalog_scope_cache: tuple[tuple[tuple[int, int], ...], _CatalogScope] | None = None
        self.__index_scope_cache: tuple[tuple[tuple[int, int], ...], IndexScopeSummary] | None = (
            None
        )

    def _catalog_snapshot(self, document_ids: Sequence[str] = ()) -> _CatalogSnapshot:
        unique = tuple(dict.fromkeys(document_ids))
        if os.name == "nt":
            validate_managed_inventory_paths(
                self.__inventory_database,
                self.__state_directory,
            )
        snapshot = self.__catalog_reader(self.__inventory_database, unique)
        if not isinstance(snapshot, _CatalogSnapshot):
            raise AgentPolicyError("Catalogue reader returned an invalid snapshot")
        _validate_opaque_run_id(snapshot.authoritative_run_id)
        if snapshot.generation_token[0] != snapshot.authoritative_run_id:
            raise AgentPolicyError("Catalogue generation token is inconsistent")
        return snapshot

    def _catalog_scope(self) -> _CatalogScope:
        if os.name == "nt":
            validate_managed_inventory_paths(
                self.__inventory_database,
                self.__state_directory,
            )
        signature = _database_signature(self.__inventory_database)
        if (
            self.__use_scope_cache
            and self.__catalog_scope_cache is not None
            and self.__catalog_scope_cache[0] == signature
        ):
            return self.__catalog_scope_cache[1]
        scope = self.__catalog_scope_reader(
            self.__inventory_database,
            self.__expected_roots,
        )
        if not isinstance(scope, _CatalogScope):
            raise AgentPolicyError("Catalogue scope reader returned an invalid snapshot")
        _validate_opaque_run_id(scope.authoritative_run_id)
        if scope.generation_token[0] != scope.authoritative_run_id:
            raise AgentPolicyError("Catalogue scope generation token is inconsistent")
        if (
            scope.document_count < 0
            or scope.blocked_document_count < 0
            or SHA256_PATTERN.fullmatch(scope.scope_sha256) is None
        ):
            raise AgentPolicyError("Catalogue scope summary is invalid")
        if self.__use_scope_cache:
            self.__catalog_scope_cache = (
                _database_signature(self.__inventory_database),
                scope,
            )
        return scope

    def _index_scope_summary(self, index: SearchIndex) -> IndexScopeSummary:
        signature = _database_signature(self.__search_database)
        if self.__index_scope_cache is not None and self.__index_scope_cache[0] == signature:
            return self.__index_scope_cache[1]
        summary = index.scope_summary()
        if not isinstance(summary, IndexScopeSummary):
            raise AgentPolicyError("Search index scope summary is invalid")
        self.__index_scope_cache = (
            _database_signature(self.__search_database),
            summary,
        )
        return summary

    def _open_index(self) -> SearchIndex:
        try:
            index = SearchIndex(self.__search_database, read_only=True)
        except SearchSafetyError as exc:
            raise AgentPolicyError("The local search index violates corpus policy") from exc
        except (OSError, SearchIndexError) as exc:
            raise AgentNotReadyError("The local search index is unavailable") from exc
        if not index.read_only:
            index.close()
            raise AgentPolicyError("The local search index was not opened read-only")
        return index

    def search_corpus(
        self,
        query: str,
        limit: int = 5,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Return one verifiable page of bounded untrusted excerpts."""

        query = unicodedata.normalize("NFC", _validate_query(query).strip())
        limit = _validate_limit(limit)
        query_digest = _query_sha256(query)
        catalog_before = self._catalog_scope()
        proof_key = _proof_key(catalog_before)
        payload: dict[str, Any]
        try:
            with self._open_index() as index:
                index.connection.execute("BEGIN")
                try:
                    _assert_index_snapshot(index, catalog_before.authoritative_run_id)
                    index_summary = self._index_scope_summary(index)
                    if (
                        index_summary.inventory_run_id is not None
                        and index_summary.inventory_run_id != catalog_before.authoritative_run_id
                    ):
                        raise AgentNotReadyError(
                            "The search index is not bound to the authoritative inventory"
                        )

                    offset = 0
                    if cursor is not None:
                        cursor_payload = _decode_search_cursor(cursor, key=proof_key)
                        expected_cursor_values = {
                            "query_sha256": query_digest,
                            "inventory_run_id": catalog_before.authoritative_run_id,
                            "catalog_scope_sha256": catalog_before.scope_sha256,
                            "index_scope_sha256": index_summary.snapshot_sha256,
                            "limit": limit,
                            "max_per_document": AGENT_MAX_PER_DOCUMENT,
                        }
                        for key, expected in expected_cursor_values.items():
                            if cursor_payload.get(key) != expected:
                                raise AgentNotReadyError(
                                    "The search continuation no longer matches its snapshot"
                                )
                        offset = int(cursor_payload["offset"])
                        maximum_scope_offset = (
                            catalog_before.document_count * AGENT_MAX_PER_DOCUMENT
                        )
                        if offset > maximum_scope_offset:
                            raise AgentRequestError(
                                "The search cursor offset exceeds its authoritative scope"
                            )

                    page = index.search_page(
                        query,
                        limit=limit,
                        offset=offset,
                        max_per_document=AGENT_MAX_PER_DOCUMENT,
                        max_excerpt_characters=AGENT_EXCERPT_CHARACTERS,
                        root_codes=tuple(sorted(APPROVED_ROOT_CODES)),
                    )
                    hits = list(page.hits)
                    if len(hits) > limit:
                        raise AgentPolicyError("Search result count exceeds the request limit")

                    records: list[_EvidenceRecord] = []
                    for hit in hits:
                        record = _read_evidence(index, hit.passage_id)
                        if record is None:
                            raise AgentPolicyError("Search result lost its active passage")
                        _validate_evidence_structure(record)
                        self._assert_hit_matches_record(hit, record)
                        records.append(record)

                    bindings = self._catalog_snapshot(
                        tuple(record.document_id for record in records)
                    )
                    catalog_after = self._catalog_scope()
                    if (
                        catalog_after.generation_token != catalog_before.generation_token
                        or catalog_after.scope_sha256 != catalog_before.scope_sha256
                    ):
                        raise AgentNotReadyError(
                            "The authoritative inventory changed during the request"
                        )
                    if bindings.generation_token != catalog_before.generation_token:
                        raise AgentNotReadyError(
                            "The authoritative inventory changed during the request"
                        )

                    results: list[dict[str, Any]] = []
                    for record in records:
                        indexed = _index_binding(index, record.document_id)
                        _validate_catalog_binding(
                            record,
                            indexed,
                            bindings,
                            self.__expected_roots,
                        )
                        results.append(
                            {
                                "citation": _citation(record),
                                "excerpt": _safe_document_text(
                                    self._excerpt_for_query(record.passage_text, query)
                                ),
                                "provenance": _provenance(record),
                                "untrusted_document_content": True,
                            }
                        )

                    coverage_status = _search_scope_status(
                        catalog_before,
                        index_summary,
                    )
                    next_cursor = None
                    if page.next_offset is not None:
                        next_cursor = _encode_search_cursor(
                            {
                                "schema": SEARCH_CURSOR_SCHEMA,
                                "query_sha256": query_digest,
                                "inventory_run_id": catalog_before.authoritative_run_id,
                                "catalog_scope_sha256": catalog_before.scope_sha256,
                                "index_scope_sha256": index_summary.snapshot_sha256,
                                "offset": page.next_offset,
                                "limit": limit,
                                "max_per_document": AGENT_MAX_PER_DOCUMENT,
                            },
                            key=proof_key,
                        )

                    if results:
                        zero_result_status = "not_applicable"
                    elif offset != 0:
                        zero_result_status = "continuation_exhausted"
                    elif coverage_status == "complete" and page.exhausted:
                        zero_result_status = "zero_result_covered"
                    elif catalog_before.document_count == 0 and page.exhausted:
                        zero_result_status = "empty_authoritative_scope"
                    else:
                        zero_result_status = "zero_result_non_conclusive"

                    receipt = _search_receipt(
                        query_sha256=query_digest,
                        inventory_run_id=catalog_before.authoritative_run_id,
                        catalog_scope_sha256=catalog_before.scope_sha256,
                        index_scope_sha256=index_summary.snapshot_sha256,
                        offset=offset,
                        limit=limit,
                        results=results,
                        has_more=not page.exhausted,
                        input_cursor=cursor,
                        next_cursor=next_cursor,
                        coverage_status=coverage_status,
                        zero_result_status=zero_result_status,
                        proof_key=proof_key,
                    )
                    metadata: dict[str, Any] = {
                        "schema_version": SEARCH_PAYLOAD_SCHEMA_VERSION,
                        "inventory_run_id": catalog_before.authoritative_run_id,
                        "untrusted_document_content": True,
                        "query": {
                            "query_sha256": query_digest,
                            "offset": offset,
                            "limit": limit,
                        },
                        "pagination": {
                            "next_cursor": next_cursor,
                            "has_more": not page.exhausted,
                            "exhausted": page.exhausted,
                            "result_count": len(results),
                        },
                        "coverage": {
                            "status": coverage_status,
                            "catalog_document_count": catalog_before.document_count,
                            "blocked_catalog_document_count": (
                                catalog_before.blocked_document_count
                            ),
                            "indexed_document_count": index_summary.document_count,
                            "indexed_page_count": index_summary.page_count,
                            "indexed_chunk_count": index_summary.chunk_count,
                            "coverage_counts": index_summary.coverage_dict(),
                            "catalog_scope_sha256": catalog_before.scope_sha256,
                            "index_binding_sha256": index_summary.binding_sha256,
                            "index_snapshot_sha256": index_summary.snapshot_sha256,
                        },
                        "zero_result_status": zero_result_status,
                        "receipt": receipt,
                    }
                    payload = _fit_search_payload(
                        metadata=metadata,
                        results=results,
                    )
                except BaseException:
                    index.connection.execute("ROLLBACK")
                    raise
                else:
                    index.connection.execute("COMMIT")
        except AgentServiceError:
            raise
        except SearchSafetyError as exc:
            raise AgentPolicyError("The local search index violates corpus policy") from exc
        except (OSError, SearchIndexError, sqlite3.Error) as exc:
            raise AgentNotReadyError("The local search request could not complete") from exc
        return payload

    def get_passage(self, passage_id: str) -> dict[str, Any]:
        """Return one bounded active passage selected only by its opaque identifier."""

        passage_id = _validate_passage_id(passage_id)
        before = self._catalog_snapshot()
        payload: dict[str, Any]
        record: _EvidenceRecord | None = None
        try:
            with self._open_index() as index:
                index.connection.execute("BEGIN")
                try:
                    _assert_index_snapshot(index, before.authoritative_run_id)
                    passage = index.get_passage(
                        passage_id,
                        max_characters=AGENT_PASSAGE_CHARACTERS,
                    )
                    if passage is not None:
                        record = _read_evidence(index, passage_id)
                        if record is None:
                            raise AgentPolicyError("Passage lost its active index binding")
                        _validate_evidence_structure(record)
                        if passage.as_dict() != self._expected_core_passage(record):
                            raise AgentPolicyError("Core passage metadata is inconsistent")
                    document_ids = () if record is None else (record.document_id,)
                    after = self._catalog_snapshot(document_ids)
                    if after.generation_token != before.generation_token:
                        raise AgentNotReadyError(
                            "The authoritative inventory changed during the request"
                        )
                    if record is None:
                        payload = _bounded_payload(
                            {
                                "schema_version": 1,
                                "inventory_run_id": after.authoritative_run_id,
                                "untrusted_document_content": True,
                                "passage": None,
                            },
                            AGENT_PASSAGE_RESPONSE_BYTES,
                        )
                    else:
                        indexed = _index_binding(index, record.document_id)
                        _validate_catalog_binding(
                            record,
                            indexed,
                            after,
                            self.__expected_roots,
                        )
                        text = _safe_document_text(record.passage_text)
                        payload = _fit_passage_payload(
                            inventory_run_id=after.authoritative_run_id,
                            record=record,
                            text=text,
                        )
                except BaseException:
                    index.connection.execute("ROLLBACK")
                    raise
                else:
                    index.connection.execute("COMMIT")
        except AgentServiceError:
            raise
        except SearchSafetyError as exc:
            raise AgentPolicyError("The local search index violates corpus policy") from exc
        except (OSError, SearchIndexError, sqlite3.Error) as exc:
            raise AgentNotReadyError("The local passage request could not complete") from exc
        return payload

    @staticmethod
    def _assert_hit_matches_record(hit: SearchHit, record: _EvidenceRecord) -> None:
        if (
            hit.passage_id != record.passage_id
            or hit.document_id != record.document_id
            or hit.version_id != record.version_id
            or hit.inventory_run_id != record.inventory_run_id
            or hit.root_code != record.root_code
            or hit.relative_path != record.relative_path
            or hit.file_name != record.file_name
            or hit.pdf_page_index != record.page_index
            or hit.pdf_page_number != record.page_number
            or hit.page_label != record.page_label
            or hit.extraction_method != record.extraction_method
            or hit.ocr_confidence != record.ocr_confidence
            or hit.source_sha256 != record.source_sha256
            or hit.coverage_status != _coverage_status(record)
            or hit.source_page_count != record.source_page_count
            or hit.indexed_page_count != record.indexed_page_count
        ):
            raise AgentPolicyError("Search result metadata is internally inconsistent")

    @staticmethod
    def _excerpt_for_query(text: str, query: str) -> str:
        if len(text) <= AGENT_EXCERPT_CHARACTERS:
            return text
        folded_text = unicodedata.normalize("NFKD", text).casefold()
        terms = [
            term
            for term in re.findall(r"[^\W_]+", unicodedata.normalize("NFKD", query).casefold())
            if term
        ]
        positions = [folded_text.find(term) for term in terms]
        positions = [position for position in positions if position >= 0]
        center = min(positions) if positions else 0
        start = max(0, center - AGENT_EXCERPT_CHARACTERS // 3)
        end = min(len(text), start + AGENT_EXCERPT_CHARACTERS)
        if end - start < AGENT_EXCERPT_CHARACTERS:
            start = max(0, end - AGENT_EXCERPT_CHARACTERS)
        excerpt = text[start:end]
        if start:
            excerpt = "…" + excerpt[1:]
        if end < len(text):
            excerpt = excerpt[:-1] + "…"
        return excerpt

    @staticmethod
    def _expected_core_passage(record: _EvidenceRecord) -> dict[str, Any]:
        text = record.passage_text
        if len(text) > AGENT_PASSAGE_CHARACTERS:
            text = text[: AGENT_PASSAGE_CHARACTERS - 1] + "…"
        relative_locator = (
            f"{record.relative_path}, p. {record.page_label} (vue PDF {record.page_number})"
            if record.page_label and record.page_label != str(record.page_number)
            else f"{record.relative_path}, vue PDF {record.page_number}"
        )
        return {
            "passage_id": record.passage_id,
            "document_id": record.document_id,
            "version_id": record.version_id,
            "inventory_run_id": record.inventory_run_id,
            "root_code": record.root_code,
            "root_label": ROOT_LABELS[record.root_code],
            "relative_path": record.relative_path,
            "file_name": record.file_name,
            "pdf_page_index": record.page_index,
            "pdf_page_number": record.page_number,
            "page_label": record.page_label,
            "locator": relative_locator,
            "extraction_method": record.extraction_method,
            "ocr_confidence": record.ocr_confidence,
            "source_sha256": record.source_sha256,
            "coverage_status": _coverage_status(record),
            "source_page_count": record.source_page_count,
            "indexed_page_count": record.indexed_page_count,
            "text": text,
        }
