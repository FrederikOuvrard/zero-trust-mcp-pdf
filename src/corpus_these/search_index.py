"""Bounded local full-text search with page-accurate technical citations.

The search database is deliberately separate from the phase-2 inventory database.  It
contains no absolute source path and is safe to rebuild from a completed inventory.  This
module does not traverse or open source documents and does not perform OCR; callers publish
already extracted page text through :meth:`SearchIndex.index_document`.
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import sqlite3
import stat
import unicodedata
from collections import defaultdict
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any, Literal

SEARCH_SCHEMA_VERSION = 4
MINIMUM_CONTENTLESS_DELETE_SQLITE = (3, 43, 0)
FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
APPROVED_DRIVE_ROOT = r"D:\GoogleDrive"
APPROVED_ROOT_CODES = frozenset({"these", "modele"})
ROOT_LABELS = {
    "these": "Thèse",
    "modele": "Thèse modèle",
}
DRIVE_TEMP_NAMES = frozenset({".tmp.drivedownload", ".tmp.driveupload"})
MAX_QUERY_CHARACTERS = 500
MAX_QUERY_TERMS = 32
MAX_RESULTS = 50
MAX_PER_DOCUMENT = 5
MAX_CANDIDATES = 1_000
MAX_SEARCH_OFFSET = 2**63 - 1
MAX_EXCERPT_CHARACTERS = 4_000
MAX_PASSAGE_CHARACTERS = 12_000
MAX_PAGE_TEXT_CHARACTERS = 500_000
DEFAULT_CHUNK_CHARACTERS = 1_400
DEFAULT_CHUNK_OVERLAP = 180
_RRF_CONSTANT = 60.0


class SearchIndexError(RuntimeError):
    """Base error for a search schema, content, or query failure."""


class SearchSafetyError(SearchIndexError):
    """Raised when indexed metadata could cross the approved corpus boundary."""


class SearchQueryError(SearchIndexError):
    """Raised when a query or requested result size is unsafe or unbounded."""


class SearchReadOnlyError(SearchIndexError):
    """Raised when a write is requested from a read-only search service."""


class SearchQualityRegressionError(SearchIndexError):
    """Raised when a partial retry would discard a better copy of one revision."""


ExtractionMethod = Literal["native", "ocr", "hybrid", "none"]


def _running_on_windows() -> bool:
    return os.name == "nt"


def _is_reparse_stat(info: os.stat_result) -> bool:
    attributes = int(getattr(info, "st_file_attributes", 0))
    return bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(info.st_mode)


def search_lock_path(database_path: str | Path) -> str:
    """Return the advisory-lock name bound to one search database."""

    pure = PureWindowsPath(ntpath.normpath(os.fspath(database_path)))
    return str(pure.with_name(f"{pure.name}.search.lock"))


def search_sidecar_paths(database_path: str | Path) -> tuple[str, ...]:
    """Return every SQLite sidecar whose type must be checked before opening."""

    normalized = ntpath.normpath(os.fspath(database_path))
    return tuple(f"{normalized}{suffix}" for suffix in ("-wal", "-shm", "-journal"))


def _windows_directory_chain(directory: PureWindowsPath) -> tuple[PureWindowsPath, ...]:
    return tuple(reversed((directory, *directory.parents)))


def validate_search_database_path(database_path: str | Path) -> None:
    """Reject an unsafe Windows search DB before SQLite can open any managed file."""

    raw = os.fspath(database_path)
    if not isinstance(raw, str) or not raw:
        raise SearchSafetyError("A non-empty search database path is required")
    if raw.startswith(("\\\\?\\", "\\\\.\\")):
        raise SearchSafetyError("Windows device namespace prefixes are forbidden")
    normalized = ntpath.normpath(raw)
    pure = PureWindowsPath(normalized)
    if pure.drive.casefold() != "d:" or pure.root != "\\" or not pure.name:
        raise SearchSafetyError(f"Search database must be an absolute file on D:\\: {raw}")
    database_key = ntpath.normcase(normalized)
    drive_key = ntpath.normcase(APPROVED_DRIVE_ROOT)
    try:
        inside_drive = ntpath.commonpath((database_key, drive_key)) == drive_key
    except ValueError:
        inside_drive = False
    if inside_drive:
        raise SearchSafetyError("Search database must remain outside Google Drive")

    parent = pure.parent
    for component in _windows_directory_chain(parent):
        try:
            info = os.lstat(str(component))
        except FileNotFoundError as exc:
            raise SearchSafetyError(
                f"Required search database parent not found: {component}"
            ) from exc
        attributes = int(getattr(info, "st_file_attributes", 0))
        if _is_reparse_stat(info):
            raise SearchSafetyError(f"Reparse point forbidden in search DB path: {component}")
        if not (stat.S_ISDIR(info.st_mode) or attributes & FILE_ATTRIBUTE_DIRECTORY):
            raise SearchSafetyError(f"Search database parent is not a directory: {component}")

    managed_files = (
        normalized,
        search_lock_path(normalized),
        *search_sidecar_paths(normalized),
    )
    for managed_file in managed_files:
        try:
            info = os.lstat(managed_file)
        except FileNotFoundError:
            continue
        if _is_reparse_stat(info):
            raise SearchSafetyError(f"Managed search file is a reparse point: {managed_file}")
        if not stat.S_ISREG(info.st_mode):
            raise SearchSafetyError(f"Managed search file is not regular: {managed_file}")


@dataclass(frozen=True, slots=True)
class PageInput:
    """One extracted PDF page; ``page_index`` is always zero-based."""

    page_index: int
    text: str
    page_label: str | None = None
    extraction_method: ExtractionMethod = "native"
    ocr_confidence: float | None = None


@dataclass(frozen=True, slots=True)
class IndexReport:
    document_id: str
    version_id: str
    inventory_run_id: str
    status: str
    coverage_status: str
    source_page_count: int | None
    pages_indexed: int
    chunks_indexed: int
    characters_indexed: int


@dataclass(frozen=True, slots=True)
class SearchHit:
    """A bounded passage plus a non-bibliographic, page-accurate locator."""

    passage_id: str
    document_id: str
    version_id: str
    inventory_run_id: str
    root_code: str
    root_label: str
    relative_path: str
    file_name: str
    pdf_page_index: int
    pdf_page_number: int
    page_label: str | None
    locator: str
    extraction_method: str
    ocr_confidence: float | None
    source_sha256: str | None
    coverage_status: str
    source_page_count: int | None
    indexed_page_count: int
    excerpt: str
    score: float

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class SearchPage:
    """One deterministic page of active search hits."""

    hits: tuple[SearchHit, ...]
    offset: int
    next_offset: int | None
    exhausted: bool


@dataclass(frozen=True, slots=True)
class IndexScopeSummary:
    """Stable digest and coverage summary for the active read-only index."""

    inventory_run_id: str | None
    document_count: int
    page_count: int
    chunk_count: int
    coverage_counts: tuple[tuple[str, int], ...]
    binding_sha256: str
    snapshot_sha256: str

    def coverage_dict(self) -> dict[str, int]:
        return dict(self.coverage_counts)


@dataclass(frozen=True, slots=True)
class Passage:
    """An explicitly requested active passage, still bounded for agent use."""

    passage_id: str
    document_id: str
    version_id: str
    inventory_run_id: str
    root_code: str
    root_label: str
    relative_path: str
    file_name: str
    pdf_page_index: int
    pdf_page_number: int
    page_label: str | None
    locator: str
    extraction_method: str
    ocr_confidence: float | None
    source_sha256: str | None
    coverage_status: str
    source_page_count: int | None
    indexed_page_count: int
    text: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """Result of binding active search heads to one completed inventory snapshot."""

    inventory_run_id: str
    active_documents: int
    retained_documents: int
    marked_stale_documents: int
    already_stale_documents: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _version_tuple(value: str) -> tuple[int, ...]:
    try:
        return tuple(int(piece) for piece in value.split("."))
    except ValueError as exc:
        raise SearchIndexError(f"Invalid SQLite version: {value!r}") from exc


def _utf16_identity(value: str) -> bytes:
    return value.encode("utf-16-le", errors="surrogatepass")


def _stable_digest(*values: str) -> str:
    digest = hashlib.sha256()
    for value in values:
        digest.update(value.encode("utf-8", errors="surrogatepass"))
        digest.update(b"\x00")
    return digest.hexdigest()


def _update_digest(digest: Any, *values: object) -> None:
    for value in values:
        encoded = b"<null>" if value is None else str(value).encode("utf-8", errors="surrogatepass")
        digest.update(encoded)
        digest.update(b"\x00")


def _validate_inventory_run_id(value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 256
        or value != value.strip()
        or any(ord(character) < 32 for character in value)
    ):
        raise SearchSafetyError("inventory_run_id must be a bounded printable identifier")
    return value


def _meaningful_character_count(value: str) -> int:
    return sum(not character.isspace() for character in value)


_METHOD_QUALITY = {
    "none": 0,
    "ocr": 1,
    "native": 2,
    "hybrid": 3,
}


def _validate_relative_path(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise SearchSafetyError("A non-empty relative Windows path is required")
    if "\x00" in value:
        raise SearchSafetyError("NUL is forbidden in indexed paths")
    raw = value.replace("/", "\\")
    if raw.startswith(("\\\\", "\\?\\", "\\.\\")):
        raise SearchSafetyError("UNC and Windows device paths are forbidden")
    parsed = PureWindowsPath(raw)
    if parsed.is_absolute() or parsed.drive or parsed.root:
        raise SearchSafetyError("Only paths relative to an approved source root are accepted")
    if not parsed.parts:
        raise SearchSafetyError("An empty relative path is forbidden")
    for component in parsed.parts:
        if component in {"", ".", ".."}:
            raise SearchSafetyError("Dot path components are forbidden")
        if component.endswith((" ", ".")):
            raise SearchSafetyError("Path components cannot end in a space or dot")
        if ":" in component:
            raise SearchSafetyError("NTFS alternate data streams are forbidden")
        if component.casefold() in DRIVE_TEMP_NAMES:
            raise SearchSafetyError("Google Drive temporary paths are forbidden")
    return str(parsed)


def _validate_page(page: PageInput) -> None:
    if page.page_index < 0:
        raise SearchSafetyError("page_index must be zero or greater")
    if not isinstance(page.text, str):
        raise SearchSafetyError("Page text must be Unicode text")
    if "\x00" in page.text:
        raise SearchSafetyError("NUL is forbidden in page text")
    if len(page.text) > MAX_PAGE_TEXT_CHARACTERS:
        raise SearchSafetyError(f"Page text exceeds {MAX_PAGE_TEXT_CHARACTERS} characters")
    if page.page_label is not None and (
        len(page.page_label) > 64 or any(ord(char) < 32 for char in page.page_label)
    ):
        raise SearchSafetyError("PDF page labels must be printable and at most 64 characters")
    if page.extraction_method not in {"native", "ocr", "hybrid", "none"}:
        raise SearchSafetyError(f"Unsupported extraction method: {page.extraction_method}")
    if page.ocr_confidence is not None and not 0.0 <= page.ocr_confidence <= 100.0:
        raise SearchSafetyError("OCR confidence must be between 0 and 100")


def _coverage_status(status: str, source_page_count: int | None, indexed_count: int) -> str:
    """Return a stable, machine-readable disclosure of index coverage."""

    if status == "pilot_sample":
        return "pilot_sample"
    if source_page_count is None:
        return "unknown"
    if status == "ready_with_issues":
        return "complete_with_issues"
    if status == "ready" and source_page_count == indexed_count:
        return "complete"
    return "incomplete"


def _is_cjk_character(char: str) -> bool:
    codepoint = ord(char)
    return (
        0x3400 <= codepoint <= 0x4DBF
        or 0x4E00 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x20000 <= codepoint <= 0x2FA1F
        or 0x3040 <= codepoint <= 0x309F
        or 0x30A0 <= codepoint <= 0x30FF
        or 0x31F0 <= codepoint <= 0x31FF
        or codepoint in {0x3005, 0x3007, 0x303B, 0x30FC}
    )


def _katakana_to_hiragana(value: str) -> str:
    converted: list[str] = []
    for char in value:
        codepoint = ord(char)
        if 0x30A1 <= codepoint <= 0x30F6:
            converted.append(chr(codepoint - 0x60))
        else:
            converted.append(char)
    return "".join(converted)


def _cjk_runs(value: str) -> tuple[str, ...]:
    normalized = unicodedata.normalize("NFKC", value)
    runs: list[str] = []
    current: list[str] = []
    for char in normalized:
        if _is_cjk_character(char):
            current.append(char)
        elif current:
            runs.append("".join(current))
            current.clear()
    if current:
        runs.append("".join(current))
    return tuple(runs)


def cjk_index_terms(value: str) -> str:
    """Return positional one-character tokens for Han and Japanese scripts.

    One-character positions deliberately support legal terms and names that contain only one
    or two CJK characters.  A boundary token prevents phrase matches from crossing punctuation
    or a Latin-script passage.  A hiragana alias makes kana-width/script variants searchable.
    """

    sequences: list[str] = []
    for run in _cjk_runs(value):
        sequences.append(" ".join(run))
        kana_alias = _katakana_to_hiragana(run)
        if kana_alias != run:
            sequences.append(" ".join(kana_alias))
    return " zzzcjkboundaryzzz ".join(sequences)


_FOLD_TRANSLATION = str.maketrans(
    {
        "æ": "ae",
        "Æ": "ae",
        "œ": "oe",
        "Œ": "oe",
        "ø": "o",
        "Ø": "o",
        "ł": "l",
        "Ł": "l",
        "ð": "d",
        "Ð": "d",
        "þ": "th",
        "Þ": "th",
        "ς": "\u03c3",
    }
)


def fold_search_text(value: str) -> str:
    """Build a deterministic accent/ligature-insensitive Latin and Greek alias."""

    compatible = unicodedata.normalize("NFKD", value.translate(_FOLD_TRANSLATION)).casefold()
    return unicodedata.normalize(
        "NFC", "".join(char for char in compatible if unicodedata.category(char) != "Mn")
    ).replace("ς", "\u03c3")


def _without_cjk(value: str) -> str:
    return "".join(" " if _is_cjk_character(char) else char for char in value)


def _lexical_tokens(value: str) -> tuple[str, ...]:
    tokens: list[str] = []
    current: list[str] = []
    for char in unicodedata.normalize("NFC", value):
        category = unicodedata.category(char)
        if (not _is_cjk_character(char) and category[:1] in {"L", "N"}) or (
            current and category == "Mn"
        ):
            current.append(char)
        elif current:
            tokens.append("".join(current))
            current.clear()
    if current:
        tokens.append("".join(current))
    return tuple(tokens)


def _fts_quote(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def _lexical_match_expression(query: str, *, match_all: bool) -> str | None:
    exact_tokens = _lexical_tokens(query)
    if not exact_tokens:
        return None
    if len(exact_tokens) > MAX_QUERY_TERMS:
        raise SearchQueryError(f"Query exceeds {MAX_QUERY_TERMS} lexical terms")
    clauses: list[str] = []
    for token in exact_tokens:
        exact = _fts_quote(token)
        folded = _fts_quote(fold_search_text(token))
        clauses.append(f"(exact : {exact} OR folded : {folded})")
    operator = " AND " if match_all else " OR "
    return operator.join(clauses)


def _cjk_match_expression(query: str, *, match_all: bool) -> str | None:
    runs = _cjk_runs(query)
    if not runs:
        return None
    if sum(len(run) for run in runs) > MAX_QUERY_TERMS:
        raise SearchQueryError(f"Query exceeds {MAX_QUERY_TERMS} CJK characters")
    clauses: list[str] = []
    for run in runs:
        variants = {run, _katakana_to_hiragana(run)}
        phrases = [_fts_quote(" ".join(variant)) for variant in sorted(variants)]
        clauses.append("(" + " OR ".join(phrases) + ")")
    operator = " AND " if match_all else " OR "
    return operator.join(clauses)


def iter_chunks(
    text: str,
    *,
    target_characters: int = DEFAULT_CHUNK_CHARACTERS,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
) -> Iterator[tuple[int, int]]:
    """Yield deterministic, overlapping character ranges within one page only."""

    if target_characters < 200:
        raise SearchSafetyError("Chunk target must be at least 200 characters")
    if overlap < 0 or overlap >= target_characters // 2:
        raise SearchSafetyError("Chunk overlap must be non-negative and below half the target")
    if not text.strip():
        return
    length = len(text)
    start = 0
    while start < length:
        hard_end = min(length, start + target_characters)
        end = hard_end
        if hard_end < length:
            floor = start + max(1, target_characters // 2)
            candidates = (
                text.rfind("\n\n", floor, hard_end),
                max(text.rfind(mark, floor, hard_end) for mark in ".!?。\uff01\uff1f\uff1b;"),
                text.rfind("\n", floor, hard_end),
                text.rfind(" ", floor, hard_end),
            )
            boundary = next((candidate for candidate in candidates if candidate >= floor), -1)
            if boundary >= floor:
                end = boundary + (2 if text[boundary : boundary + 2] == "\n\n" else 1)
        while end > start and text[end - 1].isspace():
            end -= 1
        if end <= start:
            end = hard_end
        yield start, end
        if hard_end == length:
            break
        next_start = max(start + 1, end - overlap)
        while next_start < end and text[next_start].isspace():
            next_start += 1
        start = next_start


SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS search_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS indexed_document (
        document_pk INTEGER PRIMARY KEY,
        document_id TEXT NOT NULL UNIQUE,
        root_code TEXT NOT NULL CHECK (root_code IN ('these', 'modele')),
        relative_utf16 BLOB NOT NULL,
        relative_path TEXT NOT NULL,
        file_name TEXT NOT NULL,
        source_size_bytes INTEGER NOT NULL CHECK (source_size_bytes >= 0),
        source_mtime_ns INTEGER NOT NULL,
        source_ctime_ns INTEGER,
        UNIQUE(root_code, relative_utf16)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS document_version (
        version_pk INTEGER PRIMARY KEY,
        document_pk INTEGER NOT NULL REFERENCES indexed_document(document_pk) ON DELETE CASCADE,
        version_id TEXT NOT NULL UNIQUE,
        inventory_run_id TEXT NOT NULL CHECK (
            length(inventory_run_id) BETWEEN 1 AND 256
        ),
        source_sha256 TEXT CHECK (source_sha256 IS NULL OR length(source_sha256) = 64),
        pipeline_version TEXT NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN ('ready', 'ready_with_issues', 'pilot_sample', 'stale')
        ),
        source_page_count INTEGER CHECK (
            source_page_count IS NULL OR source_page_count >= 0
        ),
        indexed_page_count INTEGER NOT NULL CHECK (indexed_page_count >= 0),
        indexed_utc TEXT NOT NULL,
        UNIQUE(version_pk, document_pk)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS document_head (
        document_pk INTEGER PRIMARY KEY REFERENCES indexed_document(document_pk) ON DELETE CASCADE,
        active_version_pk INTEGER NOT NULL,
        FOREIGN KEY(active_version_pk, document_pk)
            REFERENCES document_version(version_pk, document_pk)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS page_text (
        page_pk INTEGER PRIMARY KEY,
        version_pk INTEGER NOT NULL REFERENCES document_version(version_pk) ON DELETE CASCADE,
        page_index INTEGER NOT NULL CHECK (page_index >= 0),
        page_number INTEGER NOT NULL CHECK (page_number = page_index + 1),
        page_label TEXT,
        extraction_method TEXT NOT NULL CHECK (
            extraction_method IN ('native', 'ocr', 'hybrid', 'none')
        ),
        ocr_confidence REAL CHECK (
            ocr_confidence IS NULL OR (ocr_confidence >= 0 AND ocr_confidence <= 100)
        ),
        text_raw TEXT NOT NULL,
        text_sha256 TEXT NOT NULL CHECK (length(text_sha256) = 64),
        UNIQUE(version_pk, page_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chunk (
        chunk_pk INTEGER PRIMARY KEY,
        passage_id TEXT NOT NULL UNIQUE,
        page_pk INTEGER NOT NULL REFERENCES page_text(page_pk) ON DELETE CASCADE,
        chunk_ordinal INTEGER NOT NULL CHECK (chunk_ordinal >= 0),
        char_start INTEGER NOT NULL CHECK (char_start >= 0),
        char_end INTEGER NOT NULL CHECK (char_end > char_start),
        text_sha256 TEXT NOT NULL CHECK (length(text_sha256) = 64),
        UNIQUE(page_pk, chunk_ordinal),
        UNIQUE(page_pk, char_start, char_end)
    )
    """,
    "CREATE INDEX IF NOT EXISTS page_version_index ON page_text(version_pk, page_index)",
    "CREATE INDEX IF NOT EXISTS chunk_page_index ON chunk(page_pk, chunk_ordinal)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts_lex USING fts5(
        exact,
        folded,
        content='',
        contentless_delete=1,
        detail='full',
        columnsize=1,
        tokenize="unicode61 remove_diacritics 0 categories 'L* N* Co Mn'"
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts_cjk USING fts5(
        characters,
        content='',
        contentless_delete=1,
        detail='full',
        columnsize=1,
        tokenize="unicode61 remove_diacritics 0 categories 'L* N* Co Mn'"
    )
    """,
)


class SearchIndex:
    """Own and query a minimal local FTS database.

    The class intentionally has no method accepting an absolute source path, SQL fragment,
    filesystem glob, or command.  Any future agent-facing facade should expose only
    ``search`` and ``get_passage`` with limits no larger than those enforced here.
    """

    def __init__(self, database_path: str | Path, *, read_only: bool = False) -> None:
        self.database_path = Path(database_path)
        self.read_only = read_only
        if _running_on_windows():
            validate_search_database_path(database_path)
        self.connection, self.backend = self._connect(read_only=read_only)
        try:
            self._configure_connection()
            if read_only:
                self._validate_existing_schema()
            else:
                self._initialize_schema()
        except BaseException:
            self.connection.close()
            raise

    @classmethod
    def in_memory(cls) -> SearchIndex:
        """Create a process-local FTS index without accepting a filesystem path."""
        import apsw

        index = cls.__new__(cls)
        index.database_path = None
        index.read_only = False
        index.connection = apsw.Connection(":memory:")
        index.backend = "apsw"
        try:
            index.connection.execute("PRAGMA temp_store=MEMORY")
            index._configure_connection(in_memory=True)
            index._initialize_schema()
        except BaseException:
            index.close()
            raise
        return index

    def _connect(self, *, read_only: bool) -> tuple[Any, str]:
        try:
            import apsw
        except ModuleNotFoundError:
            apsw = None
        if _running_on_windows():
            # Revalidate after imports and immediately before the SQLite open operation.
            validate_search_database_path(self.database_path)
        return self._open_connection(apsw, read_only=read_only)

    def _open_connection(self, apsw: Any | None, *, read_only: bool) -> tuple[Any, str]:
        if apsw is None:
            if read_only:
                uri = self.database_path.resolve().as_uri() + "?mode=ro"
                connection = sqlite3.connect(uri, uri=True, isolation_level=None)
            else:
                if not _running_on_windows():
                    self.database_path.parent.mkdir(parents=True, exist_ok=True)
                connection = sqlite3.connect(self.database_path, isolation_level=None)
            return connection, "sqlite3"
        if read_only:
            flags = apsw.SQLITE_OPEN_READONLY
        else:
            if not _running_on_windows():
                self.database_path.parent.mkdir(parents=True, exist_ok=True)
            flags = apsw.SQLITE_OPEN_READWRITE | apsw.SQLITE_OPEN_CREATE
        return apsw.Connection(str(self.database_path), flags=flags), "apsw"

    def _configure_connection(self, *, in_memory: bool = False) -> None:
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.execute("PRAGMA trusted_schema=OFF")
        if self.read_only:
            self.connection.execute("PRAGMA query_only=ON")
            return
        if not in_memory:
            journal = str(next(self.connection.execute("PRAGMA journal_mode=WAL"))[0]).casefold()
            if journal != "wal":
                raise SearchIndexError(f"SQLite refused WAL mode: {journal}")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute("PRAGMA secure_delete=ON")

    def _sqlite_version(self) -> str:
        return str(next(self.connection.execute("SELECT sqlite_version()"))[0])

    def _initialize_schema(self) -> None:
        version = self._sqlite_version()
        if _version_tuple(version) < MINIMUM_CONTENTLESS_DELETE_SQLITE:
            raise SearchIndexError(
                "SQLite 3.43.0 or later is required for contentless-delete FTS5 tables; "
                f"got {version}"
            )
        with self._transaction():
            for statement in SCHEMA_STATEMENTS:
                self.connection.execute(statement)
            row = next(
                self.connection.execute("SELECT value FROM search_meta WHERE key='schema_version'"),
                None,
            )
            if row is None:
                self.connection.execute(
                    "INSERT INTO search_meta(key, value) VALUES('schema_version', ?)",
                    (str(SEARCH_SCHEMA_VERSION),),
                )
            elif str(row[0]) != str(SEARCH_SCHEMA_VERSION):
                raise SearchIndexError("Unsupported search schema version")
            for table in ("chunk_fts_lex", "chunk_fts_cjk"):
                self.connection.execute(
                    f"INSERT INTO {table}({table}, rank) VALUES('secure-delete', 1)"
                )
        self._validate_existing_schema()

    def _validate_existing_schema(self) -> None:
        row = next(
            self.connection.execute("SELECT value FROM search_meta WHERE key='schema_version'"),
            None,
        )
        if row is None or str(row[0]) != str(SEARCH_SCHEMA_VERSION):
            raise SearchIndexError("Unsupported or missing search schema version")
        required = {
            "indexed_document",
            "document_version",
            "document_head",
            "page_text",
            "chunk",
            "chunk_fts_lex",
            "chunk_fts_cjk",
        }
        tables = {
            str(item[0])
            for item in self.connection.execute(
                "SELECT name FROM sqlite_schema WHERE type IN ('table', 'view')"
            )
        }
        if not required <= tables:
            raise SearchIndexError("Search schema is incomplete")
        self._assert_approved_root_content()

    def _assert_approved_root_content(self) -> None:
        """Fail closed if a database contains any document from a forbidden root.

        The schema constraint protects databases created by this release.  The explicit
        content check also covers a tampered database and prevents a legacy database whose
        metadata was relabelled from becoming readable without the explicit derived-data
        sanitization step.
        """

        approved = tuple(sorted(APPROVED_ROOT_CODES))
        placeholders = ", ".join("?" for _value in approved)
        row = next(
            self.connection.execute(
                f"SELECT root_code FROM indexed_document "
                f"WHERE root_code NOT IN ({placeholders}) LIMIT 1",
                approved,
            ),
            None,
        )
        if row is not None:
            raise SearchSafetyError(
                "Search database contains a forbidden source root; run the explicit "
                "derived-data sanitization before searching or publishing"
            )

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise
        else:
            self.connection.execute("COMMIT")

    def close(self) -> None:
        self.connection.close()

    def __enter__(self) -> SearchIndex:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def _ensure_writable(self) -> None:
        if self.read_only:
            raise SearchReadOnlyError("The search database was opened read-only")

    def _assert_no_quality_regression(
        self,
        active_version_pk: int,
        incoming_pages: Sequence[PageInput],
    ) -> None:
        """Keep a better active extraction of the same immutable source revision.

        The comparison is deliberately monotone and page-local.  A retry may add pages,
        text, or a stronger extraction method, but it may not make an already indexed page
        disappear, become blank, lose meaningful characters, downgrade its method, or lower
        a confidence value produced by the same OCR method.
        """

        incoming = {page.page_index: page for page in incoming_pages}
        rows = list(
            self.connection.execute(
                """
                SELECT page_index, text_raw, extraction_method, ocr_confidence
                FROM page_text WHERE version_pk=? ORDER BY page_index
                """,
                (active_version_pk,),
            )
        )
        missing = [int(row[0]) for row in rows if int(row[0]) not in incoming]
        if missing:
            raise SearchQualityRegressionError(
                "Refusing to replace the same source revision without every active page: "
                + ", ".join(str(index + 1) for index in missing[:12])
            )

        for row in rows:
            page_index = int(row[0])
            previous_text = str(row[1])
            previous_method = str(row[2])
            previous_confidence = None if row[3] is None else float(row[3])
            replacement = incoming[page_index]
            previous_characters = _meaningful_character_count(previous_text)
            replacement_characters = _meaningful_character_count(replacement.text)
            if previous_characters and not replacement_characters:
                raise SearchQualityRegressionError(
                    f"Refusing to replace non-empty PDF view {page_index + 1} with a blank page"
                )
            if replacement_characters < previous_characters:
                raise SearchQualityRegressionError(
                    "Refusing to reduce meaningful characters on PDF view "
                    f"{page_index + 1} ({replacement_characters} < {previous_characters})"
                )
            previous_method_quality = _METHOD_QUALITY[previous_method]
            replacement_method_quality = _METHOD_QUALITY[replacement.extraction_method]
            if replacement_method_quality < previous_method_quality:
                raise SearchQualityRegressionError(
                    "Refusing to downgrade the extraction method on PDF view "
                    f"{page_index + 1} ({replacement.extraction_method} < {previous_method})"
                )
            if previous_method_quality == replacement_method_quality and (
                previous_confidence is not None
                and (
                    replacement.ocr_confidence is None
                    or replacement.ocr_confidence < previous_confidence
                )
            ):
                replacement_confidence = (
                    "missing"
                    if replacement.ocr_confidence is None
                    else f"{replacement.ocr_confidence:.3f}"
                )
                raise SearchQualityRegressionError(
                    "Refusing to lower OCR confidence on PDF view "
                    f"{page_index + 1} ({replacement_confidence} < {previous_confidence:.3f})"
                )

    def index_document(
        self,
        *,
        document_id: str,
        root_code: str,
        relative_path: str,
        source_size_bytes: int,
        source_mtime_ns: int,
        source_ctime_ns: int | None = None,
        version_id: str,
        inventory_run_id: str,
        pages: Sequence[PageInput],
        source_sha256: str | None = None,
        source_page_count: int | None = None,
        pipeline_version: str = "1",
        status: Literal["ready", "ready_with_issues", "pilot_sample"] = "ready",
        chunk_characters: int = DEFAULT_CHUNK_CHARACTERS,
        chunk_overlap: int = DEFAULT_CHUNK_OVERLAP,
    ) -> IndexReport:
        """Atomically publish one complete document version.

        Existing active text remains searchable until the transaction for the replacement
        version commits.  Page text is stored once; FTS tables contain only token indexes.
        """

        self._ensure_writable()
        if not document_id or len(document_id) > 256:
            raise SearchSafetyError("document_id must contain between 1 and 256 characters")
        if root_code not in APPROVED_ROOT_CODES:
            raise SearchSafetyError(f"Unapproved source root code: {root_code!r}")
        relative = _validate_relative_path(relative_path)
        if source_size_bytes < 0:
            raise SearchSafetyError("source_size_bytes cannot be negative")
        if source_ctime_ns is not None and (
            isinstance(source_ctime_ns, bool) or not isinstance(source_ctime_ns, int)
        ):
            raise SearchSafetyError("source_ctime_ns must be an integer when provided")
        if not version_id or len(version_id) > 256:
            raise SearchSafetyError("version_id must contain between 1 and 256 characters")
        inventory_run_id = _validate_inventory_run_id(inventory_run_id)
        if not pipeline_version or len(pipeline_version) > 128:
            raise SearchSafetyError("pipeline_version is invalid")
        if source_sha256 is not None:
            if len(source_sha256) != 64 or any(
                character not in "0123456789abcdefABCDEF" for character in source_sha256
            ):
                raise SearchSafetyError("source_sha256 must be a hexadecimal SHA-256")
            source_sha256 = source_sha256.casefold()
        if status not in {"ready", "ready_with_issues", "pilot_sample"}:
            raise SearchSafetyError(f"Unpublishable document status: {status}")
        ordered_pages = sorted(pages, key=lambda page: page.page_index)
        if len({page.page_index for page in ordered_pages}) != len(ordered_pages):
            raise SearchSafetyError("Duplicate page indexes are forbidden")
        for page in ordered_pages:
            _validate_page(page)
        indexed_page_count = len(ordered_pages)
        if source_page_count is not None:
            if source_page_count < 0:
                raise SearchSafetyError("source_page_count cannot be negative")
            if source_page_count < indexed_page_count:
                raise SearchSafetyError(
                    "source_page_count cannot be below the number of indexed pages"
                )
            if status != "pilot_sample" and source_page_count != indexed_page_count:
                raise SearchSafetyError(
                    "A complete status requires every source page to be represented"
                )
        if status == "pilot_sample" and source_page_count is None:
            raise SearchSafetyError("pilot_sample requires the total source_page_count")
        coverage_status = _coverage_status(status, source_page_count, indexed_page_count)

        file_name = PureWindowsPath(relative).name
        pages_indexed = 0
        chunks_indexed = 0
        characters_indexed = 0
        with self._transaction():
            active = next(
                self.connection.execute(
                    """
                    SELECT d.source_size_bytes, d.source_mtime_ns, d.source_ctime_ns,
                           v.version_pk
                    FROM indexed_document AS d
                    JOIN document_head AS h ON h.document_pk=d.document_pk
                    JOIN document_version AS v ON v.version_pk=h.active_version_pk
                    WHERE d.document_id=?
                    """,
                    (document_id,),
                ),
                None,
            )
            if active is not None:
                same_revision = (
                    int(active[0]) == source_size_bytes
                    and int(active[1]) == source_mtime_ns
                    and (
                        (active[2] is None and source_ctime_ns is None)
                        or (
                            active[2] is not None
                            and source_ctime_ns is not None
                            and int(active[2]) == source_ctime_ns
                        )
                    )
                )
                if same_revision:
                    self._assert_no_quality_regression(int(active[3]), ordered_pages)
            self.connection.execute(
                """
                INSERT INTO indexed_document(
                    document_id, root_code, relative_utf16, relative_path, file_name,
                    source_size_bytes, source_mtime_ns, source_ctime_ns
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(document_id) DO UPDATE SET
                    root_code=excluded.root_code,
                    relative_utf16=excluded.relative_utf16,
                    relative_path=excluded.relative_path,
                    file_name=excluded.file_name,
                    source_size_bytes=excluded.source_size_bytes,
                    source_mtime_ns=excluded.source_mtime_ns,
                    source_ctime_ns=excluded.source_ctime_ns
                """,
                (
                    document_id,
                    root_code,
                    _utf16_identity(relative),
                    relative,
                    file_name,
                    source_size_bytes,
                    source_mtime_ns,
                    source_ctime_ns,
                ),
            )
            document_pk = int(
                next(
                    self.connection.execute(
                        "SELECT document_pk FROM indexed_document WHERE document_id=?",
                        (document_id,),
                    )
                )[0]
            )
            conflicting = next(
                self.connection.execute(
                    "SELECT document_pk FROM document_version WHERE version_id=?",
                    (version_id,),
                ),
                None,
            )
            if conflicting is not None:
                if int(conflicting[0]) != document_pk:
                    raise SearchSafetyError("version_id is already bound to another document")
                self._delete_version(document_pk, version_id)
            self.connection.execute(
                """
                INSERT INTO document_version(
                    document_pk, version_id, inventory_run_id, source_sha256, pipeline_version,
                    status, source_page_count, indexed_page_count, indexed_utc
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    document_pk,
                    version_id,
                    inventory_run_id,
                    source_sha256,
                    pipeline_version,
                    status,
                    source_page_count,
                    indexed_page_count,
                    _utc_now(),
                ),
            )
            version_pk = int(
                next(
                    self.connection.execute(
                        "SELECT version_pk FROM document_version WHERE version_id=?",
                        (version_id,),
                    )
                )[0]
            )
            for page in ordered_pages:
                raw_text = page.text
                text_sha256 = hashlib.sha256(
                    raw_text.encode("utf-8", errors="surrogatepass")
                ).hexdigest()
                self.connection.execute(
                    """
                    INSERT INTO page_text(
                        version_pk, page_index, page_number, page_label, extraction_method,
                        ocr_confidence, text_raw, text_sha256
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        version_pk,
                        page.page_index,
                        page.page_index + 1,
                        page.page_label,
                        page.extraction_method,
                        page.ocr_confidence,
                        raw_text,
                        text_sha256,
                    ),
                )
                page_pk = int(
                    next(
                        self.connection.execute(
                            "SELECT page_pk FROM page_text WHERE version_pk=? AND page_index=?",
                            (version_pk, page.page_index),
                        )
                    )[0]
                )
                pages_indexed += 1
                characters_indexed += len(raw_text)
                for ordinal, (char_start, char_end) in enumerate(
                    iter_chunks(
                        raw_text,
                        target_characters=chunk_characters,
                        overlap=chunk_overlap,
                    )
                ):
                    chunk_text = raw_text[char_start:char_end]
                    chunk_sha256 = hashlib.sha256(
                        chunk_text.encode("utf-8", errors="surrogatepass")
                    ).hexdigest()
                    passage_id = (
                        "p_"
                        + _stable_digest(
                            document_id,
                            version_id,
                            str(page.page_index),
                            str(char_start),
                            str(char_end),
                            chunk_sha256,
                        )[:32]
                    )
                    self.connection.execute(
                        """
                        INSERT INTO chunk(
                            passage_id, page_pk, chunk_ordinal, char_start, char_end, text_sha256
                        ) VALUES(?, ?, ?, ?, ?, ?)
                        """,
                        (
                            passage_id,
                            page_pk,
                            ordinal,
                            char_start,
                            char_end,
                            chunk_sha256,
                        ),
                    )
                    chunk_pk = int(
                        next(
                            self.connection.execute(
                                "SELECT chunk_pk FROM chunk WHERE passage_id=?", (passage_id,)
                            )
                        )[0]
                    )
                    exact = unicodedata.normalize("NFC", _without_cjk(chunk_text))
                    folded = fold_search_text(exact)
                    self.connection.execute(
                        "INSERT INTO chunk_fts_lex(rowid, exact, folded) VALUES(?, ?, ?)",
                        (chunk_pk, exact, folded),
                    )
                    cjk = cjk_index_terms(chunk_text)
                    if cjk:
                        self.connection.execute(
                            "INSERT INTO chunk_fts_cjk(rowid, characters) VALUES(?, ?)",
                            (chunk_pk, cjk),
                        )
                    chunks_indexed += 1

            old_head = next(
                self.connection.execute(
                    "SELECT active_version_pk FROM document_head WHERE document_pk=?",
                    (document_pk,),
                ),
                None,
            )
            self.connection.execute(
                """
                INSERT INTO document_head(document_pk, active_version_pk) VALUES(?, ?)
                ON CONFLICT(document_pk) DO UPDATE SET active_version_pk=excluded.active_version_pk
                """,
                (document_pk, version_pk),
            )
            if old_head is not None and int(old_head[0]) != version_pk:
                self._delete_version_pk(int(old_head[0]))

        return IndexReport(
            document_id=document_id,
            version_id=version_id,
            inventory_run_id=inventory_run_id,
            status=status,
            coverage_status=coverage_status,
            source_page_count=source_page_count,
            pages_indexed=pages_indexed,
            chunks_indexed=chunks_indexed,
            characters_indexed=characters_indexed,
        )

    def reconcile_inventory(
        self,
        inventory_run_id: str,
        revisions: Mapping[str, tuple[int, int, int]],
    ) -> ReconcileReport:
        """Reconcile every active head against one complete inventory snapshot.

        ``revisions`` must contain the complete present/local revision map in the approved
        corpus scope.  Active documents absent from the map, or whose size/mtime/ctime no
        longer match, become ``stale`` atomically and immediately disappear from search.
        Unchanged non-stale versions are rebound to ``inventory_run_id`` so every hit states
        exactly which inventory snapshot confirmed it.
        """

        self._ensure_writable()
        inventory_run_id = _validate_inventory_run_id(inventory_run_id)
        validated: dict[str, tuple[int, int, int]] = {}
        for document_id, revision in revisions.items():
            if not isinstance(document_id, str) or not document_id or len(document_id) > 256:
                raise SearchSafetyError(
                    "Inventory reconciliation document IDs must contain 1 to 256 characters"
                )
            if not isinstance(revision, tuple) or len(revision) != 3:
                raise SearchSafetyError(
                    "Each inventory revision must be a (size_bytes, mtime_ns, ctime_ns) tuple"
                )
            if any(
                isinstance(value, bool) or not isinstance(value, int) or value < 0
                for value in revision
            ):
                raise SearchSafetyError(
                    "Inventory revision size, mtime and ctime must be non-negative integers"
                )
            validated[document_id] = revision

        retained = 0
        marked_stale = 0
        already_stale = 0
        with self._transaction():
            rows = list(
                self.connection.execute(
                    """
                    SELECT d.document_id, d.source_size_bytes, d.source_mtime_ns,
                           d.source_ctime_ns, v.version_pk, v.status
                    FROM indexed_document AS d
                    JOIN document_head AS h ON h.document_pk=d.document_pk
                    JOIN document_version AS v ON v.version_pk=h.active_version_pk
                    ORDER BY d.document_id
                    """
                )
            )
            for row in rows:
                document_id = str(row[0])
                current = (
                    int(row[1]),
                    int(row[2]),
                    None if row[3] is None else int(row[3]),
                )
                version_pk = int(row[4])
                status = str(row[5])
                expected = validated.get(document_id)
                unchanged = expected is not None and current == expected
                if status == "stale":
                    already_stale += 1
                    continue
                if unchanged:
                    self.connection.execute(
                        "UPDATE document_version SET inventory_run_id=? WHERE version_pk=?",
                        (inventory_run_id, version_pk),
                    )
                    retained += 1
                else:
                    self.connection.execute(
                        "UPDATE document_version SET status='stale' WHERE version_pk=?",
                        (version_pk,),
                    )
                    marked_stale += 1

        return ReconcileReport(
            inventory_run_id=inventory_run_id,
            active_documents=len(rows),
            retained_documents=retained,
            marked_stale_documents=marked_stale,
            already_stale_documents=already_stale,
        )

    def _delete_version(self, document_pk: int, version_id: str) -> None:
        row = next(
            self.connection.execute(
                "SELECT version_pk FROM document_version WHERE document_pk=? AND version_id=?",
                (document_pk, version_id),
            ),
            None,
        )
        if row is None:
            return
        head = next(
            self.connection.execute(
                "SELECT 1 FROM document_head WHERE active_version_pk=?", (int(row[0]),)
            ),
            None,
        )
        if head is not None:
            self.connection.execute("DELETE FROM document_head WHERE document_pk=?", (document_pk,))
        self._delete_version_pk(int(row[0]))

    def _delete_version_pk(self, version_pk: int) -> None:
        chunk_rows = list(
            self.connection.execute(
                """
                SELECT c.chunk_pk
                FROM chunk AS c JOIN page_text AS p ON p.page_pk=c.page_pk
                WHERE p.version_pk=?
                """,
                (version_pk,),
            )
        )
        for row in chunk_rows:
            chunk_pk = int(row[0])
            self.connection.execute("DELETE FROM chunk_fts_lex WHERE rowid=?", (chunk_pk,))
            self.connection.execute("DELETE FROM chunk_fts_cjk WHERE rowid=?", (chunk_pk,))
        self.connection.execute("DELETE FROM document_version WHERE version_pk=?", (version_pk,))

    def _ranked_candidates(self, table: str, expression: str, limit: int) -> list[int]:
        if table not in {"chunk_fts_lex", "chunk_fts_cjk"}:
            raise SearchIndexError("Internal FTS table selection failed")
        rows = self.connection.execute(
            f"""
            SELECT f.rowid
            FROM {table}(?) AS f
            JOIN chunk AS c ON c.chunk_pk=f.rowid
            JOIN page_text AS p ON p.page_pk=c.page_pk
            JOIN document_version AS v ON v.version_pk=p.version_pk
            JOIN document_head AS h
              ON h.document_pk=v.document_pk AND h.active_version_pk=v.version_pk
            WHERE v.status<>'stale'
            ORDER BY f.rank
            LIMIT ?
            """,
            (expression, limit),
        )
        return [int(row[0]) for row in rows]

    def _ranked_mixed_candidates(
        self,
        lexical_expression: str,
        cjk_expression: str,
        limit: int,
    ) -> list[int]:
        """Intersect lexical and CJK matches before applying the bounded rank limit."""

        rows = self.connection.execute(
            """
            SELECT lex.rowid
            FROM chunk_fts_lex(?) AS lex
            JOIN chunk_fts_cjk(?) AS cjk ON cjk.rowid=lex.rowid
            JOIN chunk AS c ON c.chunk_pk=lex.rowid
            JOIN page_text AS p ON p.page_pk=c.page_pk
            JOIN document_version AS v ON v.version_pk=p.version_pk
            JOIN document_head AS h
              ON h.document_pk=v.document_pk AND h.active_version_pk=v.version_pk
            WHERE v.status<>'stale'
            ORDER BY lex.rank + cjk.rank, lex.rowid
            LIMIT ?
            """,
            (lexical_expression, cjk_expression, limit),
        )
        return [int(row[0]) for row in rows]

    def scope_summary(self) -> IndexScopeSummary:
        """Hash the complete active PDF index without opening source files."""

        self._assert_approved_root_content()
        document_rows = list(
            self.connection.execute(
                """
                SELECT
                    d.document_id, d.root_code, d.relative_path, d.file_name,
                    d.source_size_bytes, d.source_mtime_ns, d.source_ctime_ns,
                    v.version_id, v.inventory_run_id, v.source_sha256, v.status,
                    v.source_page_count, v.indexed_page_count
                FROM indexed_document AS d
                JOIN document_head AS h ON h.document_pk=d.document_pk
                JOIN document_version AS v ON v.version_pk=h.active_version_pk
                WHERE v.status<>'stale'
                ORDER BY d.document_id
                """
            )
        )

        binding_digest = hashlib.sha256()
        version_digest = hashlib.sha256()
        inventory_run_ids: set[str] = set()
        coverage: defaultdict[str, int] = defaultdict(int)

        for row in document_rows:
            document_id = str(row[0])
            root_code = str(row[1])
            relative_path = str(row[2])
            file_name = str(row[3])
            source_size_bytes = int(row[4])
            source_mtime_ns = int(row[5])
            source_ctime_ns = None if row[6] is None else int(row[6])
            version_id = str(row[7])
            inventory_run_id = _validate_inventory_run_id(str(row[8]))
            source_sha256 = None if row[9] is None else str(row[9])
            status = str(row[10])
            source_page_count = None if row[11] is None else int(row[11])
            indexed_page_count = int(row[12])

            if root_code not in APPROVED_ROOT_CODES:
                raise SearchSafetyError("Active index contains a forbidden root")
            normalized_relative = _validate_relative_path(relative_path)
            if file_name != PureWindowsPath(normalized_relative).name:
                raise SearchSafetyError("Active index contains an inconsistent file name")
            if source_size_bytes < 0 or source_mtime_ns < 0 or source_ctime_ns is None:
                raise SearchSafetyError("Active index contains an incomplete source revision")
            if source_ctime_ns < 0:
                raise SearchSafetyError("Active index contains an invalid source revision")
            if source_sha256 is not None and (
                len(source_sha256) != 64
                or any(character not in "0123456789abcdef" for character in source_sha256)
            ):
                raise SearchSafetyError("Active index contains an invalid source digest")

            coverage_status = _coverage_status(status, source_page_count, indexed_page_count)
            coverage[coverage_status] += 1
            inventory_run_ids.add(inventory_run_id)
            _update_digest(
                binding_digest,
                document_id,
                root_code,
                normalized_relative,
                file_name,
                source_size_bytes,
                source_mtime_ns,
                source_ctime_ns,
            )
            _update_digest(
                version_digest,
                document_id,
                version_id,
                inventory_run_id,
                source_sha256,
                status,
                source_page_count,
                indexed_page_count,
            )

        if len(inventory_run_ids) > 1:
            raise SearchSafetyError("Active index spans multiple inventory snapshots")

        page_digest = hashlib.sha256()
        page_count = 0
        for row in self.connection.execute(
            """
            SELECT
                d.document_id, v.version_id, p.page_index, p.page_number,
                p.page_label, p.extraction_method, p.ocr_confidence, p.text_sha256
            FROM indexed_document AS d
            JOIN document_head AS h ON h.document_pk=d.document_pk
            JOIN document_version AS v ON v.version_pk=h.active_version_pk
            JOIN page_text AS p ON p.version_pk=v.version_pk
            WHERE v.status<>'stale'
            ORDER BY d.document_id, v.version_id, p.page_index
            """
        ):
            page_count += 1
            _update_digest(page_digest, *row)

        chunk_digest = hashlib.sha256()
        chunk_count = 0
        for row in self.connection.execute(
            """
            SELECT
                d.document_id, v.version_id, p.page_index,
                c.chunk_ordinal, c.passage_id, c.char_start, c.char_end, c.text_sha256
            FROM indexed_document AS d
            JOIN document_head AS h ON h.document_pk=d.document_pk
            JOIN document_version AS v ON v.version_pk=h.active_version_pk
            JOIN page_text AS p ON p.version_pk=v.version_pk
            JOIN chunk AS c ON c.page_pk=p.page_pk
            WHERE v.status<>'stale'
            ORDER BY d.document_id, v.version_id, p.page_index, c.chunk_ordinal
            """
        ):
            chunk_count += 1
            _update_digest(chunk_digest, *row)

        binding_sha256 = binding_digest.hexdigest()
        snapshot_sha256 = _stable_digest(
            binding_sha256,
            version_digest.hexdigest(),
            page_digest.hexdigest(),
            chunk_digest.hexdigest(),
            str(len(document_rows)),
            str(page_count),
            str(chunk_count),
        )
        return IndexScopeSummary(
            inventory_run_id=next(iter(inventory_run_ids), None),
            document_count=len(document_rows),
            page_count=page_count,
            chunk_count=chunk_count,
            coverage_counts=tuple(sorted(coverage.items())),
            binding_sha256=binding_sha256,
            snapshot_sha256=snapshot_sha256,
        )

    def _paged_ranked_candidates(
        self,
        *,
        lexical_expression: str | None,
        cjk_expression: str | None,
        limit: int,
        offset: int,
        max_per_document: int,
        root_codes: tuple[str, ...],
    ) -> list[int]:
        if lexical_expression is None and cjk_expression is None:
            return []
        root_placeholders = ",".join("?" for _ in root_codes)
        if lexical_expression is not None and cjk_expression is not None:
            source = (
                "FROM chunk_fts_lex(?) AS lex JOIN chunk_fts_cjk(?) AS cjk ON cjk.rowid=lex.rowid "
            )
            rank_expression = "lex.rank + cjk.rank"
            rowid_expression = "lex.rowid"
            parameters: list[object] = [lexical_expression, cjk_expression]
        elif lexical_expression is not None:
            source = "FROM chunk_fts_lex(?) AS f "
            rank_expression = "f.rank"
            rowid_expression = "f.rowid"
            parameters = [lexical_expression]
        else:
            source = "FROM chunk_fts_cjk(?) AS f "
            rank_expression = "f.rank"
            rowid_expression = "f.rowid"
            parameters = [cjk_expression]

        sql = f"""
            WITH ranked AS (
                SELECT
                    {rowid_expression} AS chunk_pk,
                    d.document_id AS document_id,
                    {rank_expression} AS raw_rank,
                    ROW_NUMBER() OVER (
                        PARTITION BY d.document_id
                        ORDER BY {rank_expression}, {rowid_expression}
                    ) AS document_rank
                {source}
                JOIN chunk AS c ON c.chunk_pk={rowid_expression}
                JOIN page_text AS p ON p.page_pk=c.page_pk
                JOIN document_version AS v ON v.version_pk=p.version_pk
                JOIN indexed_document AS d ON d.document_pk=v.document_pk
                JOIN document_head AS h
                  ON h.document_pk=v.document_pk AND h.active_version_pk=v.version_pk
                WHERE v.status<>'stale'
                  AND d.root_code IN ({root_placeholders})
            )
            SELECT chunk_pk
            FROM ranked
            WHERE document_rank <= ?
            ORDER BY raw_rank, chunk_pk
            LIMIT ? OFFSET ?
        """
        parameters.extend(root_codes)
        parameters.extend((max_per_document, limit, offset))
        rows = self.connection.execute(sql, tuple(parameters))
        return [int(row[0]) for row in rows]

    def search_page(
        self,
        query: str,
        *,
        limit: int = 20,
        offset: int = 0,
        max_per_document: int = 3,
        max_excerpt_characters: int = 1_200,
        root_codes: Sequence[str] | None = None,
    ) -> SearchPage:
        """Return one deterministic page over the complete match-all result space."""

        self._assert_approved_root_content()
        if not isinstance(query, str) or not query.strip():
            raise SearchQueryError("A non-empty query is required")
        if len(query) > MAX_QUERY_CHARACTERS:
            raise SearchQueryError(f"Query exceeds {MAX_QUERY_CHARACTERS} characters")
        if "\x00" in query:
            raise SearchQueryError("NUL is forbidden in search queries")
        if not 1 <= limit <= MAX_RESULTS:
            raise SearchQueryError(f"limit must be between 1 and {MAX_RESULTS}")
        if (
            isinstance(offset, bool)
            or not isinstance(offset, int)
            or not 0 <= offset <= MAX_SEARCH_OFFSET
        ):
            raise SearchQueryError(f"offset must be between 0 and {MAX_SEARCH_OFFSET}")
        if not 1 <= max_per_document <= MAX_PER_DOCUMENT:
            raise SearchQueryError(f"max_per_document must be between 1 and {MAX_PER_DOCUMENT}")
        if not 80 <= max_excerpt_characters <= MAX_EXCERPT_CHARACTERS:
            raise SearchQueryError(
                f"max_excerpt_characters must be between 80 and {MAX_EXCERPT_CHARACTERS}"
            )
        selected_roots = tuple(sorted(set(root_codes or APPROVED_ROOT_CODES)))
        if not selected_roots or not set(selected_roots) <= APPROVED_ROOT_CODES:
            raise SearchQueryError("root_codes contains an unapproved source root")

        lexical = _lexical_match_expression(query, match_all=True)
        cjk = _cjk_match_expression(query, match_all=True)
        if lexical is None and cjk is None:
            raise SearchQueryError("Query contains no searchable letters, numbers, Han, or kana")

        ranked_ids = self._paged_ranked_candidates(
            lexical_expression=lexical,
            cjk_expression=cjk,
            limit=limit + 1,
            offset=offset,
            max_per_document=max_per_document,
            root_codes=selected_roots,
        )
        has_more = len(ranked_ids) > limit
        page_ids = ranked_ids[:limit]
        if not page_ids:
            return SearchPage(hits=(), offset=offset, next_offset=None, exhausted=True)

        details = self._fetch_details(page_ids)
        details_by_pk = {int(row[0]): row for row in details}
        if set(details_by_pk) != set(page_ids):
            raise SearchSafetyError("A paginated search result lost its active metadata")

        hits: list[SearchHit] = []
        for position, chunk_pk in enumerate(page_ids, start=1):
            row = details_by_pk[chunk_pk]
            root_code = str(row[4])
            if root_code not in selected_roots:
                raise SearchSafetyError("A paginated search result crossed its root scope")
            raw_text = str(row[18])
            char_start = int(row[19])
            char_end = int(row[20])
            version_status = str(row[21])
            source_page_count = None if row[22] is None else int(row[22])
            indexed_page_count = int(row[23])
            passage_text = raw_text[char_start:char_end]
            page_number = int(row[9])
            page_label = None if row[10] is None else str(row[10])
            relative_path = str(row[6])
            hits.append(
                SearchHit(
                    passage_id=str(row[1]),
                    document_id=str(row[2]),
                    version_id=str(row[3]),
                    inventory_run_id=str(row[24]),
                    root_code=root_code,
                    root_label=ROOT_LABELS[root_code],
                    relative_path=relative_path,
                    file_name=str(row[7]),
                    pdf_page_index=int(row[8]),
                    pdf_page_number=page_number,
                    page_label=page_label,
                    locator=_locator(relative_path, page_number, page_label),
                    extraction_method=str(row[11]),
                    ocr_confidence=None if row[12] is None else float(row[12]),
                    source_sha256=None if row[13] is None else str(row[13]),
                    coverage_status=_coverage_status(
                        version_status, source_page_count, indexed_page_count
                    ),
                    source_page_count=source_page_count,
                    indexed_page_count=indexed_page_count,
                    excerpt=_bounded_excerpt(passage_text, query, max_excerpt_characters),
                    score=1.0 / (_RRF_CONSTANT + offset + position),
                )
            )

        next_offset = offset + len(hits) if has_more else None
        return SearchPage(
            hits=tuple(hits),
            offset=offset,
            next_offset=next_offset,
            exhausted=not has_more,
        )

    def search(
        self,
        query: str,
        *,
        limit: int = 20,
        max_per_document: int = 3,
        max_excerpt_characters: int = 1_200,
        match_all: bool = True,
        root_codes: Sequence[str] | None = None,
    ) -> list[SearchHit]:
        """Search active versions using only a sanitized simple-query grammar."""

        self._assert_approved_root_content()
        if not isinstance(query, str) or not query.strip():
            raise SearchQueryError("A non-empty query is required")
        if len(query) > MAX_QUERY_CHARACTERS:
            raise SearchQueryError(f"Query exceeds {MAX_QUERY_CHARACTERS} characters")
        if "\x00" in query:
            raise SearchQueryError("NUL is forbidden in search queries")
        if not 1 <= limit <= MAX_RESULTS:
            raise SearchQueryError(f"limit must be between 1 and {MAX_RESULTS}")
        if not 1 <= max_per_document <= MAX_PER_DOCUMENT:
            raise SearchQueryError(f"max_per_document must be between 1 and {MAX_PER_DOCUMENT}")
        if not 80 <= max_excerpt_characters <= MAX_EXCERPT_CHARACTERS:
            raise SearchQueryError(
                f"max_excerpt_characters must be between 80 and {MAX_EXCERPT_CHARACTERS}"
            )
        selected_roots = set(root_codes or APPROVED_ROOT_CODES)
        if not selected_roots or not selected_roots <= APPROVED_ROOT_CODES:
            raise SearchQueryError("root_codes contains an unapproved source root")

        lexical = _lexical_match_expression(query, match_all=match_all)
        cjk = _cjk_match_expression(query, match_all=match_all)
        if lexical is None and cjk is None:
            raise SearchQueryError("Query contains no searchable letters, numbers, Han, or kana")
        # Candidate recall must never depend on the presentation limit requested by a
        # caller.  In particular, mixed-script AND queries are intersected in SQLite
        # before the fixed internal bound is applied.
        candidate_limit = MAX_CANDIDATES
        branches: list[list[int]] = []
        if match_all and lexical is not None and cjk is not None:
            branches.append(self._ranked_mixed_candidates(lexical, cjk, candidate_limit))
        elif lexical is not None:
            branches.append(self._ranked_candidates("chunk_fts_lex", lexical, candidate_limit))
        if (not match_all or lexical is None) and cjk is not None:
            branches.append(self._ranked_candidates("chunk_fts_cjk", cjk, candidate_limit))
        scores: defaultdict[int, float] = defaultdict(float)
        for branch in branches:
            for rank, chunk_pk in enumerate(branch, start=1):
                scores[chunk_pk] += 1.0 / (_RRF_CONSTANT + rank)
        if not scores:
            return []
        ranked_ids = sorted(scores, key=lambda item: (-scores[item], item))[:MAX_CANDIDATES]
        details = self._fetch_details(ranked_ids)
        details_by_pk = {int(row[0]): row for row in details}
        hits: list[SearchHit] = []
        per_document: defaultdict[str, int] = defaultdict(int)
        for chunk_pk in ranked_ids:
            row = details_by_pk.get(chunk_pk)
            if row is None:
                continue
            root_code = str(row[4])
            if root_code not in selected_roots:
                continue
            document_id = str(row[2])
            if per_document[document_id] >= max_per_document:
                continue
            raw_text = str(row[18])
            char_start = int(row[19])
            char_end = int(row[20])
            version_status = str(row[21])
            source_page_count = None if row[22] is None else int(row[22])
            indexed_page_count = int(row[23])
            passage_text = raw_text[char_start:char_end]
            excerpt = _bounded_excerpt(passage_text, query, max_excerpt_characters)
            page_number = int(row[9])
            page_label = None if row[10] is None else str(row[10])
            relative_path = str(row[6])
            locator = _locator(relative_path, page_number, page_label)
            hits.append(
                SearchHit(
                    passage_id=str(row[1]),
                    document_id=document_id,
                    version_id=str(row[3]),
                    inventory_run_id=str(row[24]),
                    root_code=root_code,
                    root_label=ROOT_LABELS[root_code],
                    relative_path=relative_path,
                    file_name=str(row[7]),
                    pdf_page_index=int(row[8]),
                    pdf_page_number=page_number,
                    page_label=page_label,
                    locator=locator,
                    extraction_method=str(row[11]),
                    ocr_confidence=None if row[12] is None else float(row[12]),
                    source_sha256=None if row[13] is None else str(row[13]),
                    coverage_status=_coverage_status(
                        version_status, source_page_count, indexed_page_count
                    ),
                    source_page_count=source_page_count,
                    indexed_page_count=indexed_page_count,
                    excerpt=excerpt,
                    score=scores[chunk_pk],
                )
            )
            per_document[document_id] += 1
            if len(hits) >= limit:
                break
        return hits

    def _fetch_details(self, chunk_ids: Sequence[int]) -> list[tuple[Any, ...]]:
        if not chunk_ids:
            return []
        placeholders = ",".join("?" for _ in chunk_ids)
        return list(
            self.connection.execute(
                f"""
                SELECT
                    c.chunk_pk, c.passage_id, d.document_id, v.version_id, d.root_code,
                    d.document_pk, d.relative_path, d.file_name, p.page_index, p.page_number,
                    p.page_label, p.extraction_method, p.ocr_confidence, v.source_sha256,
                    v.version_pk, c.chunk_ordinal, c.text_sha256, p.text_sha256,
                    p.text_raw, c.char_start, c.char_end, v.status,
                    v.source_page_count, v.indexed_page_count, v.inventory_run_id
                FROM chunk AS c
                JOIN page_text AS p ON p.page_pk=c.page_pk
                JOIN document_version AS v ON v.version_pk=p.version_pk
                JOIN indexed_document AS d ON d.document_pk=v.document_pk
                JOIN document_head AS h
                  ON h.document_pk=d.document_pk AND h.active_version_pk=v.version_pk
                WHERE c.chunk_pk IN ({placeholders}) AND v.status<>'stale'
                """,
                tuple(chunk_ids),
            )
        )

    def get_passage(
        self, passage_id: str, *, max_characters: int = MAX_PASSAGE_CHARACTERS
    ) -> Passage | None:
        """Return one active passage by opaque ID without accepting a path or page number."""

        self._assert_approved_root_content()
        if not isinstance(passage_id, str) or not passage_id.startswith("p_"):
            raise SearchQueryError("A valid opaque passage_id is required")
        if not 80 <= max_characters <= MAX_PASSAGE_CHARACTERS:
            raise SearchQueryError(
                f"max_characters must be between 80 and {MAX_PASSAGE_CHARACTERS}"
            )
        row = next(
            self.connection.execute(
                """
                SELECT
                    c.passage_id, d.document_id, v.version_id, d.root_code,
                    d.relative_path, d.file_name, p.page_index, p.page_number, p.page_label,
                    p.extraction_method, p.ocr_confidence, v.source_sha256,
                    p.text_raw, c.char_start, c.char_end, v.status,
                    v.source_page_count, v.indexed_page_count, v.inventory_run_id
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
        text = str(row[12])[int(row[13]) : int(row[14])]
        if len(text) > max_characters:
            text = text[: max_characters - 1] + "…"
        root_code = str(row[3])
        relative_path = str(row[4])
        page_number = int(row[7])
        page_label = None if row[8] is None else str(row[8])
        version_status = str(row[15])
        source_page_count = None if row[16] is None else int(row[16])
        indexed_page_count = int(row[17])
        return Passage(
            passage_id=str(row[0]),
            document_id=str(row[1]),
            version_id=str(row[2]),
            inventory_run_id=str(row[18]),
            root_code=root_code,
            root_label=ROOT_LABELS[root_code],
            relative_path=relative_path,
            file_name=str(row[5]),
            pdf_page_index=int(row[6]),
            pdf_page_number=page_number,
            page_label=page_label,
            locator=_locator(relative_path, page_number, page_label),
            extraction_method=str(row[9]),
            ocr_confidence=None if row[10] is None else float(row[10]),
            source_sha256=None if row[11] is None else str(row[11]),
            coverage_status=_coverage_status(version_status, source_page_count, indexed_page_count),
            source_page_count=source_page_count,
            indexed_page_count=indexed_page_count,
            text=text,
        )

    def integrity_check(self) -> None:
        """Run SQLite and both internal FTS5 integrity checks."""

        result = str(next(self.connection.execute("PRAGMA quick_check"))[0]).casefold()
        if result != "ok":
            raise SearchIndexError(f"SQLite quick_check failed: {result}")
        if self.read_only:
            return
        with self._transaction():
            for table in ("chunk_fts_lex", "chunk_fts_cjk"):
                self.connection.execute(f"INSERT INTO {table}({table}) VALUES('integrity-check')")


def _locator(relative_path: str, page_number: int, page_label: str | None) -> str:
    if page_label and page_label != str(page_number):
        return f"{relative_path}, p. {page_label} (vue PDF {page_number})"
    return f"{relative_path}, vue PDF {page_number}"


def _bounded_excerpt(text: str, query: str, maximum: int) -> str:
    if len(text) <= maximum:
        return text
    folded_text = fold_search_text(text)
    folded_terms = _lexical_tokens(fold_search_text(query))
    positions = [folded_text.find(term) for term in folded_terms if term]
    positions = [position for position in positions if position >= 0]
    center = min(positions) if positions else 0
    start = max(0, center - maximum // 3)
    end = min(len(text), start + maximum)
    if end - start < maximum:
        start = max(0, end - maximum)
    excerpt = text[start:end]
    if start:
        excerpt = "…" + excerpt[1:]
    if end < len(text):
        excerpt = excerpt[:-1] + "…"
    return excerpt
