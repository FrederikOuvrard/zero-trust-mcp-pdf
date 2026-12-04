"""Resumable, metadata-only inventory for the approved thesis corpus."""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import stat
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from corpus_these.config import (
    AppConfig,
    expected_source_roots,
    required_excluded_roots,
    windows_policy_key,
)

FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
IO_REPARSE_TAG_CLOUD = 0x9000001A
IO_REPARSE_TAG_CLOUD_MASK = 0xFFFF0FFF
CLOUD_PLACEHOLDER_ATTRIBUTES = (
    FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)
TEMPORARY_DRIVE_NAMES = frozenset({".tmp.drivedownload", ".tmp.driveupload"})
SCHEMA_VERSION = 2
INVENTORY_POLICY_VERSION = 4
AUTHORITATIVE_RUN_META_KEY = "authoritative_run_id"
WRITE_BATCH_SIZE = 1_000


class InventoryError(RuntimeError):
    """Base error for an inventory safety or consistency failure."""


class InventorySafetyError(InventoryError):
    """Raised before a path could escape the approved inventory boundary."""


class InventoryAlreadyRunningError(InventoryError):
    """Raised when another process already owns the inventory lock."""


class InventoryLimitError(InventoryError):
    """Raised when a configured inventory safety limit is reached."""


def authoritative_inventory_run_id(connection: Any) -> str | None:
    """Return the completed run durably confirmed as Drive-synchronized, if any."""

    row = next(
        connection.execute(
            "SELECT value FROM inventory_meta WHERE key=?",
            (AUTHORITATIVE_RUN_META_KEY,),
        ),
        None,
    )
    return None if row is None else str(row[0])


@dataclass(frozen=True, slots=True)
class DirectoryJob:
    root_scan_id: str
    root_id: str
    source_root_raw: str
    directory_raw: str
    relative_raw: str


@dataclass(frozen=True, slots=True)
class ChildDirectory:
    absolute_raw: str
    relative_raw: str


@dataclass(frozen=True, slots=True)
class DocumentMetadata:
    document_id: str
    root_id: str
    absolute_raw: str
    relative_raw: str
    name_raw: str
    name_nfc: str
    extension: str
    size_bytes: int
    mtime_ns: int
    ctime_ns: int
    attributes: int
    availability: str


@dataclass(frozen=True, slots=True)
class InventoryProgress:
    run_id: str
    directories_done: int
    directories_pending: int
    files_seen: int
    bytes_seen: int
    blocking_issues: int


@dataclass(frozen=True, slots=True)
class InventoryReport:
    run_id: str
    status: str
    resumed: bool
    authoritative: bool
    roots_completed: int
    roots_partial: int
    directories_done: int
    files_seen: int
    bytes_seen: int
    files_present: int
    files_missing: int
    deferred_files: int
    blocking_issues: int
    started_utc: str
    finished_utc: str | None

    def as_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=2)


def utc_now() -> str:
    """Return a stable UTC timestamp for SQLite records."""
    return datetime.now(UTC).isoformat(timespec="seconds")


def exact_path_bytes(value: str) -> bytes:
    """Encode a path losslessly for SQLite identity without Unicode normalization."""
    return value.encode("utf-16-le", errors="surrogatepass")


def opaque_id(*values: str) -> str:
    """Create an opaque identifier from raw path strings, never file contents."""
    digest = hashlib.sha256()
    for value in values:
        digest.update(exact_path_bytes(value))
        digest.update(b"\x00\x00")
    return digest.hexdigest()


def root_policy_key(value: str) -> str:
    """Return one stable logical identity for an approved Windows source root."""
    if ntpath.splitdrive(value)[0]:
        normalized = ntpath.normcase(ntpath.normpath(value))
    else:
        normalized = lexical_path_key(value)
    return unicodedata.normalize("NFC", normalized).casefold()


def lexical_path_key(value: str) -> str:
    """Normalize separators and case without resolving links or normalizing Unicode."""
    return os.path.normcase(os.path.abspath(value))


def is_lexical_subpath(candidate: str, parent: str) -> bool:
    """Return whether candidate is lexically inside parent without following links."""
    child_key = lexical_path_key(candidate)
    parent_key = lexical_path_key(parent)
    try:
        return os.path.commonpath((child_key, parent_key)) == parent_key
    except ValueError:
        return False


def is_reparse_stat(info: os.stat_result) -> bool:
    """Detect a Windows reparse point (and remain harmless on other platforms)."""
    attributes = int(getattr(info, "st_file_attributes", 0))
    return bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(info.st_mode)


def is_trusted_cloud_placeholder(info: os.stat_result) -> bool:
    """Accept only Microsoft cloud-family reparse tags carrying recall attributes."""
    attributes = int(getattr(info, "st_file_attributes", 0))
    reparse_tag = int(getattr(info, "st_reparse_tag", 0))
    return (
        bool(attributes & CLOUD_PLACEHOLDER_ATTRIBUTES)
        and (reparse_tag & IO_REPARSE_TAG_CLOUD_MASK) == IO_REPARSE_TAG_CLOUD
    )


def assert_no_reparse_components(path: str | Path) -> None:
    """Reject any existing symlink or Windows reparse point in a path chain."""
    absolute = Path(os.path.abspath(os.fspath(path)))
    chain = tuple(reversed((absolute, *absolute.parents)))
    for component in chain:
        try:
            info = os.lstat(component)
        except FileNotFoundError as exc:
            raise InventorySafetyError(f"Required path component not found: {component}") from exc
        if is_reparse_stat(info):
            raise InventorySafetyError(f"Reparse point forbidden in inventory path: {component}")


def inventory_lock_path(database_path: Path) -> Path:
    """Bind the process lock to the SQLite database, independent of configuration."""
    return database_path.with_name(f"{database_path.name}.inventory.lock")


def sqlite_sidecar_paths(database_path: Path) -> tuple[Path, ...]:
    """Return every SQLite sidecar that must remain a regular file beside the database."""
    return tuple(Path(f"{database_path}{suffix}") for suffix in ("-wal", "-shm", "-journal"))


def validate_managed_inventory_paths(database_path: Path, state_directory: Path) -> None:
    """Revalidate write targets immediately before SQLite or lock-file access."""
    if os.name != "nt":
        raise InventorySafetyError("Managed inventory path validation is Windows-only")
    for managed_path in (database_path, state_directory):
        if ntpath.splitdrive(str(managed_path))[0].casefold() != "d:":
            raise InventorySafetyError(
                f"Managed inventory path must remain on D:\\: {managed_path}"
            )
    for directory in (database_path.parent, state_directory):
        assert_no_reparse_components(directory)
        info = os.lstat(directory)
        attributes = int(getattr(info, "st_file_attributes", 0))
        if not (stat.S_ISDIR(info.st_mode) or attributes & FILE_ATTRIBUTE_DIRECTORY):
            raise InventorySafetyError(f"Managed inventory directory is invalid: {directory}")
    protected_files = (
        database_path,
        inventory_lock_path(database_path),
        *sqlite_sidecar_paths(database_path),
    )
    for file_path in protected_files:
        try:
            info = os.lstat(file_path)
        except FileNotFoundError:
            continue
        if is_reparse_stat(info):
            raise InventorySafetyError(f"Managed inventory file is a reparse point: {file_path}")
        if not stat.S_ISREG(info.st_mode):
            raise InventorySafetyError(f"Managed inventory file is not regular: {file_path}")


def validate_inventory_boundaries(
    source_roots: Sequence[str], excluded_roots: Sequence[str]
) -> None:
    """Validate roots without enumerating their parent and without following links."""
    source_keys = [lexical_path_key(root) for root in source_roots]
    if len(source_keys) != len(set(source_keys)):
        raise InventorySafetyError("Duplicate source roots are forbidden")
    for index, source in enumerate(source_roots):
        assert_no_reparse_components(source)
        source_info = os.lstat(source)
        source_attributes = int(getattr(source_info, "st_file_attributes", 0))
        if source_attributes & CLOUD_PLACEHOLDER_ATTRIBUTES:
            raise InventorySafetyError(f"Source root is a cloud placeholder: {source}")
        if not (stat.S_ISDIR(source_info.st_mode) or source_attributes & FILE_ATTRIBUTE_DIRECTORY):
            raise InventorySafetyError(f"Source root is not a directory: {source}")
        for other in source_roots[index + 1 :]:
            if is_lexical_subpath(source, other) or is_lexical_subpath(other, source):
                raise InventorySafetyError("Nested source roots are forbidden")
        for excluded in excluded_roots:
            if is_lexical_subpath(source, excluded) or is_lexical_subpath(excluded, source):
                raise InventorySafetyError(
                    f"Source and excluded roots overlap: {source!r}, {excluded!r}"
                )


def validate_inventory_policy(config: AppConfig) -> None:
    """Reject a drifted corpus policy before inventory performs a filesystem probe."""
    try:
        source_keys = tuple(windows_policy_key(root) for root in config.paths.source_roots)
        approved_keys = tuple(
            windows_policy_key(root) for root in expected_source_roots(config.paths.drive_root)
        )
        excluded_keys = {windows_policy_key(root) for root in config.paths.excluded_roots}
        required_keys = {
            windows_policy_key(root) for root in required_excluded_roots(config.paths.drive_root)
        }
    except Exception as exc:
        raise InventorySafetyError(f"Invalid configured corpus policy: {exc}") from exc

    if source_keys != approved_keys:
        raise InventorySafetyError(
            "Inventory source roots must exactly match the two approved branches: "
            "Thèse, Thèse modèle"
        )
    if not required_keys.issubset(excluded_keys):
        raise InventorySafetyError(
            "Inventory policy is missing a mandatory privacy exclusion, including Rédaction"
        )


class InventoryProcessLock:
    """Cross-platform advisory lock; the Windows path is the production path."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._stream: Any | None = None

    def __enter__(self) -> InventoryProcessLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._stream = self.path.open("a+b")
        self._stream.seek(0, os.SEEK_END)
        if self._stream.tell() == 0:
            self._stream.write(b"0")
            self._stream.flush()
        self._stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self._stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self._stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._stream.close()
            self._stream = None
            raise InventoryAlreadyRunningError("Another inventory process is running") from exc
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._stream is None:
            return
        self._stream.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self._stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(self._stream.fileno(), fcntl.LOCK_UN)
        self._stream.close()
        self._stream = None


SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS inventory_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS source_root (
        root_id TEXT PRIMARY KEY,
        path_utf16 BLOB NOT NULL UNIQUE,
        configured_path TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        last_complete_root_scan_id TEXT,
        current_root_scan_id TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS inventory_run (
        run_id TEXT PRIMARY KEY,
        config_digest TEXT NOT NULL,
        status TEXT NOT NULL CHECK (
            status IN (
                'running', 'completed', 'partial', 'interrupted', 'failed', 'abandoned'
            )
        ),
        resumed INTEGER NOT NULL DEFAULT 0 CHECK (resumed IN (0, 1)),
        started_utc TEXT NOT NULL,
        heartbeat_utc TEXT NOT NULL,
        finished_utc TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS root_scan (
        root_scan_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL REFERENCES inventory_run(run_id),
        root_id TEXT NOT NULL REFERENCES source_root(root_id),
        status TEXT NOT NULL CHECK (
            status IN ('pending', 'running', 'completed', 'partial', 'failed')
        ),
        started_utc TEXT,
        finished_utc TEXT,
        directories_done INTEGER NOT NULL DEFAULT 0,
        files_seen INTEGER NOT NULL DEFAULT 0,
        bytes_seen INTEGER NOT NULL DEFAULT 0,
        files_present INTEGER NOT NULL DEFAULT 0,
        files_missing INTEGER NOT NULL DEFAULT 0,
        deferred_files INTEGER NOT NULL DEFAULT 0,
        blocking_issues INTEGER NOT NULL DEFAULT 0,
        UNIQUE(run_id, root_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS scan_directory (
        root_scan_id TEXT NOT NULL REFERENCES root_scan(root_scan_id),
        path_utf16 BLOB NOT NULL,
        absolute_raw TEXT NOT NULL,
        relative_utf16 BLOB NOT NULL,
        relative_raw TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'scanning', 'done', 'error')),
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        PRIMARY KEY(root_scan_id, path_utf16)
    ) WITHOUT ROWID
    """,
    """
    CREATE INDEX IF NOT EXISTS scan_directory_queue
    ON scan_directory(root_scan_id, status, path_utf16)
    """,
    """
    CREATE TABLE IF NOT EXISTS staged_directory (
        root_scan_id TEXT NOT NULL REFERENCES root_scan(root_scan_id),
        parent_path_utf16 BLOB NOT NULL,
        path_utf16 BLOB NOT NULL,
        absolute_raw TEXT NOT NULL,
        relative_utf16 BLOB NOT NULL,
        relative_raw TEXT NOT NULL,
        PRIMARY KEY(root_scan_id, parent_path_utf16, path_utf16)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS staged_document (
        root_scan_id TEXT NOT NULL REFERENCES root_scan(root_scan_id),
        directory_path_utf16 BLOB NOT NULL,
        document_id TEXT NOT NULL,
        root_id TEXT NOT NULL REFERENCES source_root(root_id),
        relative_utf16 BLOB NOT NULL,
        relative_raw TEXT NOT NULL,
        absolute_raw TEXT NOT NULL,
        path_nfc TEXT NOT NULL,
        name_raw TEXT NOT NULL,
        name_nfc TEXT NOT NULL,
        extension TEXT NOT NULL,
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        mtime_ns INTEGER NOT NULL,
        ctime_ns INTEGER NOT NULL,
        attributes INTEGER NOT NULL,
        availability TEXT NOT NULL CHECK (
            availability IN ('local', 'deferred_placeholder', 'deferred_reparse')
        ),
        PRIMARY KEY(root_scan_id, directory_path_utf16, relative_utf16)
    ) WITHOUT ROWID
    """,
    """
    CREATE TABLE IF NOT EXISTS document (
        document_id TEXT PRIMARY KEY,
        root_id TEXT NOT NULL REFERENCES source_root(root_id),
        relative_utf16 BLOB NOT NULL,
        relative_raw TEXT NOT NULL,
        absolute_raw TEXT NOT NULL,
        path_nfc TEXT NOT NULL,
        name_raw TEXT NOT NULL,
        name_nfc TEXT NOT NULL,
        extension TEXT NOT NULL,
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        mtime_ns INTEGER NOT NULL,
        ctime_ns INTEGER NOT NULL,
        attributes INTEGER NOT NULL,
        availability TEXT NOT NULL CHECK (
            availability IN ('local', 'deferred_placeholder', 'deferred_reparse')
        ),
        first_seen_root_scan_id TEXT NOT NULL REFERENCES root_scan(root_scan_id),
        last_seen_root_scan_id TEXT NOT NULL REFERENCES root_scan(root_scan_id),
        last_changed_root_scan_id TEXT REFERENCES root_scan(root_scan_id),
        reappeared_root_scan_id TEXT REFERENCES root_scan(root_scan_id),
        missing_since_root_scan_id TEXT REFERENCES root_scan(root_scan_id),
        state TEXT NOT NULL CHECK (state IN ('present', 'missing')),
        UNIQUE(root_id, relative_utf16)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS document_present
    ON document(root_id, state, extension)
    """,
    """
    CREATE INDEX IF NOT EXISTS document_last_seen
    ON document(root_id, last_seen_root_scan_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS scan_issue (
        issue_id INTEGER PRIMARY KEY,
        root_scan_id TEXT NOT NULL REFERENCES root_scan(root_scan_id),
        directory_path_utf16 BLOB NOT NULL,
        path_utf16 BLOB NOT NULL,
        path_raw TEXT NOT NULL,
        category TEXT NOT NULL,
        operation TEXT NOT NULL,
        error_type TEXT,
        detail TEXT NOT NULL,
        blocking INTEGER NOT NULL CHECK (blocking IN (0, 1)),
        occurred_utc TEXT NOT NULL,
        UNIQUE(root_scan_id, directory_path_utf16, path_utf16, category, operation)
    )
    """,
)

REQUIRED_TABLES = frozenset(
    {
        "inventory_meta",
        "source_root",
        "inventory_run",
        "root_scan",
        "scan_directory",
        "staged_directory",
        "staged_document",
        "document",
        "scan_issue",
    }
)


class InventoryRepository:
    """Single-writer APSW repository with short, idempotent transactions."""

    def __init__(self, database_path: Path, *, read_only: bool = False) -> None:
        import apsw

        self.database_path = database_path
        flags = (
            apsw.SQLITE_OPEN_READONLY
            if read_only
            else apsw.SQLITE_OPEN_READWRITE | apsw.SQLITE_OPEN_CREATE
        )
        self.connection = apsw.Connection(str(database_path), flags=flags)
        existing_tables = {
            str(row[0])
            for row in self.connection.execute(
                "SELECT name FROM sqlite_schema WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        schema_row = None
        if "inventory_meta" in existing_tables:
            schema_row = next(
                self.connection.execute(
                    "SELECT value FROM inventory_meta WHERE key='schema_version'"
                ),
                None,
            )
        if existing_tables and (schema_row is None or str(schema_row[0]) != str(SCHEMA_VERSION)):
            self.connection.close()
            raise InventoryError("Unsupported or missing inventory schema version")
        if schema_row is not None and not REQUIRED_TABLES.issubset(existing_tables):
            self.connection.close()
            raise InventoryError("Inventory schema is incomplete")
        if read_only:
            self.connection.execute("PRAGMA query_only=ON")
            if schema_row is None or str(schema_row[0]) != str(SCHEMA_VERSION):
                self.connection.close()
                raise InventoryError("Unsupported or missing inventory schema version")
            return
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=5000")
        journal = str(next(self.connection.execute("PRAGMA journal_mode=WAL"))[0]).lower()
        if journal != "wal":
            raise InventoryError(f"SQLite refused WAL mode: {journal}")
        self.connection.execute("PRAGMA synchronous=FULL")
        if schema_row is None:
            with self.transaction():
                for statement in SCHEMA_STATEMENTS:
                    self.connection.execute(statement)
                self.connection.execute(
                    "INSERT INTO inventory_meta(key, value) VALUES('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
        integrity = str(next(self.connection.execute("PRAGMA quick_check"))[0]).lower()
        if integrity != "ok":
            raise InventoryError(f"SQLite quick_check failed: {integrity}")

    def close(self) -> None:
        self.connection.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        self.connection.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise
        else:
            self.connection.execute("COMMIT")

    def _discard_scanning_attempts(self, run_id: str) -> None:
        """Drop every unpublished observation left by an interrupted directory attempt."""
        self.connection.execute(
            """
            DELETE FROM staged_directory
            WHERE EXISTS (
                SELECT 1 FROM scan_directory AS d
                JOIN root_scan AS r ON r.root_scan_id=d.root_scan_id
                WHERE r.run_id=? AND d.status='scanning'
                  AND d.root_scan_id=staged_directory.root_scan_id
                  AND d.path_utf16=staged_directory.parent_path_utf16
            )
            """,
            (run_id,),
        )
        self.connection.execute(
            """
            DELETE FROM staged_document
            WHERE EXISTS (
                SELECT 1 FROM scan_directory AS d
                JOIN root_scan AS r ON r.root_scan_id=d.root_scan_id
                WHERE r.run_id=? AND d.status='scanning'
                  AND d.root_scan_id=staged_document.root_scan_id
                  AND d.path_utf16=staged_document.directory_path_utf16
            )
            """,
            (run_id,),
        )
        self.connection.execute(
            """
            DELETE FROM scan_issue
            WHERE EXISTS (
                SELECT 1 FROM scan_directory AS d
                JOIN root_scan AS r ON r.root_scan_id=d.root_scan_id
                WHERE r.run_id=? AND d.status='scanning'
                  AND d.root_scan_id=scan_issue.root_scan_id
                  AND d.path_utf16=scan_issue.directory_path_utf16
            )
            """,
            (run_id,),
        )

    def start_or_resume(
        self,
        source_roots: Sequence[str],
        config_digest: str,
        *,
        resume: bool,
        drive_synchronized_confirmed: bool,
    ) -> tuple[str, bool]:
        if not drive_synchronized_confirmed:
            raise InventorySafetyError(
                "Every new or resumed inventory requires explicit confirmation that the "
                "Google Drive UI reports synchronization complete"
            )
        now = utc_now()
        with self.transaction():
            self.connection.execute("UPDATE source_root SET enabled=0")
            for root in source_roots:
                root_id = opaque_id("root", root_policy_key(root))
                self.connection.execute(
                    """
                    INSERT INTO source_root(root_id, path_utf16, configured_path, enabled)
                    VALUES(?, ?, ?, 1)
                    ON CONFLICT(root_id) DO UPDATE SET
                        path_utf16=excluded.path_utf16,
                        configured_path=excluded.configured_path,
                        enabled=1
                    """,
                    (root_id, exact_path_bytes(root), root),
                )

            active = None
            if resume:
                active = next(
                    self.connection.execute(
                        """
                        SELECT run_id
                        FROM inventory_run
                        WHERE config_digest=? AND status IN ('running', 'interrupted')
                          AND NOT EXISTS (
                              SELECT 1 FROM root_scan AS r
                              JOIN source_root AS s ON s.root_id=r.root_id
                              WHERE r.run_id=inventory_run.run_id
                                AND s.current_root_scan_id IS NOT r.root_scan_id
                          )
                        ORDER BY started_utc DESC
                        LIMIT 1
                        """,
                        (config_digest,),
                    ),
                    None,
                )
            if active is not None:
                run_id = str(active[0])
                self._discard_scanning_attempts(run_id)
                self.connection.execute(
                    "UPDATE scan_directory SET status='pending' WHERE status='scanning' "
                    "AND root_scan_id IN (SELECT root_scan_id FROM root_scan WHERE run_id=?)",
                    (run_id,),
                )
                self.connection.execute(
                    "UPDATE inventory_run SET status='running', resumed=1, heartbeat_utc=?, "
                    "finished_utc=NULL WHERE run_id=?",
                    (now, run_id),
                )
                return run_id, True

            if resume:
                raise InventoryError(
                    "No matching interrupted inventory run exists; start a new run "
                    "explicitly after confirming that the Google Drive UI is synchronized"
                )

            self.connection.execute(
                """
                UPDATE inventory_run
                SET status='abandoned', heartbeat_utc=?, finished_utc=?
                WHERE status IN ('running', 'interrupted')
                """,
                (now, now),
            )
            self.connection.execute(
                """
                DELETE FROM staged_directory
                WHERE root_scan_id IN (
                    SELECT r.root_scan_id FROM root_scan AS r
                    JOIN inventory_run AS u ON u.run_id=r.run_id
                    WHERE u.status='abandoned'
                )
                """
            )
            self.connection.execute(
                """
                DELETE FROM staged_document
                WHERE root_scan_id IN (
                    SELECT r.root_scan_id FROM root_scan AS r
                    JOIN inventory_run AS u ON u.run_id=r.run_id
                    WHERE u.status='abandoned'
                )
                """
            )
            run_id = uuid.uuid4().hex
            self.connection.execute(
                """
                INSERT INTO inventory_run(
                    run_id, config_digest, status, resumed, started_utc, heartbeat_utc
                ) VALUES(?, ?, 'running', 0, ?, ?)
                """,
                (run_id, config_digest, now, now),
            )
            for root in source_roots:
                root_id = opaque_id("root", root_policy_key(root))
                root_scan_id = uuid.uuid4().hex
                self.connection.execute(
                    """
                    INSERT INTO root_scan(root_scan_id, run_id, root_id, status)
                    VALUES(?, ?, ?, 'pending')
                    """,
                    (root_scan_id, run_id, root_id),
                )
                self.connection.execute(
                    "UPDATE source_root SET current_root_scan_id=? WHERE root_id=?",
                    (root_scan_id, root_id),
                )
                self.connection.execute(
                    """
                    INSERT INTO scan_directory(
                        root_scan_id, path_utf16, absolute_raw,
                        relative_utf16, relative_raw, status
                    ) VALUES(?, ?, ?, ?, '', 'pending')
                    """,
                    (
                        root_scan_id,
                        exact_path_bytes(root),
                        root,
                        b"",
                    ),
                )
            return run_id, False

    def claim_directory(self, run_id: str) -> DirectoryJob | None:
        with self.transaction():
            row = next(
                self.connection.execute(
                    """
                    SELECT d.root_scan_id, r.root_id, s.configured_path,
                           d.absolute_raw, d.relative_raw
                    FROM scan_directory AS d
                    JOIN root_scan AS r ON r.root_scan_id=d.root_scan_id
                    JOIN source_root AS s ON s.root_id=r.root_id
                    WHERE r.run_id=? AND d.status='pending'
                    ORDER BY d.path_utf16
                    LIMIT 1
                    """,
                    (run_id,),
                ),
                None,
            )
            if row is None:
                return None
            root_scan_id = str(row[0])
            directory_key = exact_path_bytes(str(row[3]))
            self.connection.execute(
                "DELETE FROM staged_directory WHERE root_scan_id=? AND parent_path_utf16=?",
                (root_scan_id, directory_key),
            )
            self.connection.execute(
                "DELETE FROM staged_document WHERE root_scan_id=? AND directory_path_utf16=?",
                (root_scan_id, directory_key),
            )
            self.connection.execute(
                "DELETE FROM scan_issue WHERE root_scan_id=? AND directory_path_utf16=?",
                (root_scan_id, directory_key),
            )
            self.connection.execute(
                """
                UPDATE scan_directory
                SET status='scanning', attempts=attempts+1, last_error=NULL
                WHERE root_scan_id=? AND path_utf16=? AND status='pending'
                """,
                (root_scan_id, directory_key),
            )
            self.connection.execute(
                """
                UPDATE root_scan SET status='running', started_utc=COALESCE(started_utc, ?)
                WHERE root_scan_id=?
                """,
                (utc_now(), root_scan_id),
            )
            return DirectoryJob(
                root_scan_id=root_scan_id,
                root_id=str(row[1]),
                source_root_raw=str(row[2]),
                directory_raw=str(row[3]),
                relative_raw=str(row[4]),
            )

    def commit_batch(
        self,
        job: DirectoryJob,
        documents: Sequence[DocumentMetadata],
        child_directories: Sequence[ChildDirectory],
    ) -> None:
        with self.transaction():
            directory_key = exact_path_bytes(job.directory_raw)
            for child in child_directories:
                self.connection.execute(
                    """
                    INSERT OR REPLACE INTO staged_directory(
                        root_scan_id, parent_path_utf16, path_utf16, absolute_raw,
                        relative_utf16, relative_raw
                    ) VALUES(?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.root_scan_id,
                        directory_key,
                        exact_path_bytes(child.absolute_raw),
                        child.absolute_raw,
                        exact_path_bytes(child.relative_raw),
                        child.relative_raw,
                    ),
                )
            for document in documents:
                self.connection.execute(
                    """
                    INSERT OR REPLACE INTO staged_document(
                        root_scan_id, directory_path_utf16, document_id, root_id,
                        relative_utf16, relative_raw, absolute_raw, path_nfc, name_raw,
                        name_nfc, extension, size_bytes, mtime_ns, ctime_ns, attributes,
                        availability
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        job.root_scan_id,
                        directory_key,
                        document.document_id,
                        document.root_id,
                        exact_path_bytes(document.relative_raw),
                        document.relative_raw,
                        document.absolute_raw,
                        unicodedata.normalize("NFC", document.absolute_raw),
                        document.name_raw,
                        document.name_nfc,
                        document.extension,
                        document.size_bytes,
                        document.mtime_ns,
                        document.ctime_ns,
                        document.attributes,
                        document.availability,
                    ),
                )
            self.connection.execute(
                "UPDATE inventory_run SET heartbeat_utc=? WHERE run_id="
                "(SELECT run_id FROM root_scan WHERE root_scan_id=?)",
                (utc_now(), job.root_scan_id),
            )

    def finish_directory(self, job: DirectoryJob) -> None:
        with self.transaction():
            directory_key = exact_path_bytes(job.directory_raw)
            self.connection.execute(
                """
                INSERT OR IGNORE INTO scan_directory(
                    root_scan_id, path_utf16, absolute_raw,
                    relative_utf16, relative_raw, status
                )
                SELECT root_scan_id, path_utf16, absolute_raw,
                       relative_utf16, relative_raw, 'pending'
                FROM staged_directory
                WHERE root_scan_id=? AND parent_path_utf16=?
                """,
                (job.root_scan_id, directory_key),
            )
            self.connection.execute(
                """
                INSERT INTO document(
                    document_id, root_id, relative_utf16, relative_raw, absolute_raw,
                    path_nfc, name_raw, name_nfc, extension, size_bytes, mtime_ns,
                    ctime_ns, attributes, availability, first_seen_root_scan_id,
                    last_seen_root_scan_id, state
                )
                SELECT document_id, root_id, relative_utf16, relative_raw, absolute_raw,
                       path_nfc, name_raw, name_nfc, extension, size_bytes, mtime_ns,
                       ctime_ns, attributes, availability, root_scan_id, root_scan_id,
                       'present'
                FROM staged_document
                WHERE root_scan_id=? AND directory_path_utf16=?
                ON CONFLICT(root_id, relative_utf16) DO UPDATE SET
                    absolute_raw=excluded.absolute_raw,
                    path_nfc=excluded.path_nfc,
                    name_raw=excluded.name_raw,
                    name_nfc=excluded.name_nfc,
                    extension=excluded.extension,
                    last_changed_root_scan_id=CASE
                        WHEN document.size_bytes<>excluded.size_bytes
                          OR document.mtime_ns<>excluded.mtime_ns
                          OR document.attributes<>excluded.attributes
                          OR document.availability<>excluded.availability
                        THEN excluded.last_seen_root_scan_id
                        ELSE document.last_changed_root_scan_id
                    END,
                    reappeared_root_scan_id=CASE
                        WHEN document.state='missing' THEN excluded.last_seen_root_scan_id
                        ELSE document.reappeared_root_scan_id
                    END,
                    size_bytes=excluded.size_bytes,
                    mtime_ns=excluded.mtime_ns,
                    ctime_ns=excluded.ctime_ns,
                    attributes=excluded.attributes,
                    availability=excluded.availability,
                    last_seen_root_scan_id=excluded.last_seen_root_scan_id,
                    missing_since_root_scan_id=NULL,
                    state='present'
                """,
                (job.root_scan_id, directory_key),
            )
            self.connection.execute(
                """
                UPDATE scan_directory SET status='done', last_error=NULL
                WHERE root_scan_id=? AND path_utf16=?
                """,
                (job.root_scan_id, exact_path_bytes(job.directory_raw)),
            )
            self.connection.execute(
                "DELETE FROM staged_directory WHERE root_scan_id=? AND parent_path_utf16=?",
                (job.root_scan_id, directory_key),
            )
            self.connection.execute(
                "DELETE FROM staged_document WHERE root_scan_id=? AND directory_path_utf16=?",
                (job.root_scan_id, directory_key),
            )

    def record_issue(
        self,
        job: DirectoryJob,
        path_raw: str,
        category: str,
        operation: str,
        detail: str,
        *,
        blocking: bool,
        error_type: str | None = None,
    ) -> None:
        with self.transaction():
            self.connection.execute(
                """
                INSERT INTO scan_issue(
                    root_scan_id, directory_path_utf16, path_utf16, path_raw,
                    category, operation, error_type, detail, blocking, occurred_utc
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(
                    root_scan_id, directory_path_utf16, path_utf16, category, operation
                ) DO UPDATE SET
                    error_type=excluded.error_type,
                    detail=excluded.detail,
                    blocking=excluded.blocking,
                    occurred_utc=excluded.occurred_utc
                """,
                (
                    job.root_scan_id,
                    exact_path_bytes(job.directory_raw),
                    exact_path_bytes(path_raw),
                    path_raw,
                    category,
                    operation,
                    error_type,
                    detail[:1_000],
                    int(blocking),
                    utc_now(),
                ),
            )

    def fail_directory(self, job: DirectoryJob, exc: BaseException) -> None:
        detail = f"{type(exc).__name__}: {exc}"
        with self.transaction():
            directory_key = exact_path_bytes(job.directory_raw)
            self.connection.execute(
                "DELETE FROM staged_directory WHERE root_scan_id=? AND parent_path_utf16=?",
                (job.root_scan_id, directory_key),
            )
            self.connection.execute(
                "DELETE FROM staged_document WHERE root_scan_id=? AND directory_path_utf16=?",
                (job.root_scan_id, directory_key),
            )
            self.connection.execute(
                """
                UPDATE scan_directory SET status='error', last_error=?
                WHERE root_scan_id=? AND path_utf16=?
                """,
                (detail[:1_000], job.root_scan_id, directory_key),
            )
            self.connection.execute(
                """
                INSERT INTO scan_issue(
                    root_scan_id, directory_path_utf16, path_utf16, path_raw,
                    category, operation, error_type, detail, blocking, occurred_utc
                ) VALUES(?, ?, ?, ?, 'filesystem_error', 'scandir', ?, ?, 1, ?)
                ON CONFLICT(
                    root_scan_id, directory_path_utf16, path_utf16, category, operation
                ) DO UPDATE SET
                    error_type=excluded.error_type,
                    detail=excluded.detail,
                    blocking=1,
                    occurred_utc=excluded.occurred_utc
                """,
                (
                    job.root_scan_id,
                    directory_key,
                    directory_key,
                    job.directory_raw,
                    type(exc).__name__,
                    detail[:1_000],
                    utc_now(),
                ),
            )

    def blocking_issue_count(self, run_id: str) -> int:
        row = next(
            self.connection.execute(
                """
                SELECT count(*) FROM scan_issue AS i
                JOIN root_scan AS r ON r.root_scan_id=i.root_scan_id
                WHERE r.run_id=? AND i.blocking=1
                """,
                (run_id,),
            )
        )
        return int(row[0])

    def current_entry_count(self, run_id: str) -> int:
        """Count published and staged observations for the current run."""
        row = next(
            self.connection.execute(
                """
                SELECT
                    (SELECT count(*) FROM document AS f
                     JOIN root_scan AS r ON r.root_id=f.root_id
                     WHERE r.run_id=? AND f.last_seen_root_scan_id=r.root_scan_id)
                    +
                    (SELECT count(*) FROM staged_document AS f
                     JOIN root_scan AS r ON r.root_scan_id=f.root_scan_id
                     WHERE r.run_id=?)
                """,
                (run_id, run_id),
            )
        )
        return int(row[0] or 0)

    def progress(self, run_id: str) -> InventoryProgress:
        row = next(
            self.connection.execute(
                """
                SELECT
                    (SELECT count(*) FROM scan_directory AS d
                     JOIN root_scan AS r ON r.root_scan_id=d.root_scan_id
                     WHERE r.run_id=? AND d.status='done'),
                    (SELECT count(*) FROM scan_directory AS d
                     JOIN root_scan AS r ON r.root_scan_id=d.root_scan_id
                     WHERE r.run_id=? AND d.status='pending'),
                    (SELECT count(*) FROM document AS f
                     JOIN root_scan AS r ON r.root_id=f.root_id
                     WHERE r.run_id=? AND f.last_seen_root_scan_id=r.root_scan_id),
                    (SELECT coalesce(sum(f.size_bytes), 0) FROM document AS f
                     JOIN root_scan AS r ON r.root_id=f.root_id
                     WHERE r.run_id=? AND f.last_seen_root_scan_id=r.root_scan_id)
                """,
                (run_id, run_id, run_id, run_id),
            )
        )
        return InventoryProgress(
            run_id=run_id,
            directories_done=int(row[0] or 0),
            directories_pending=int(row[1] or 0),
            files_seen=int(row[2] or 0),
            bytes_seen=int(row[3] or 0),
            blocking_issues=self.blocking_issue_count(run_id),
        )

    def finalize_run(
        self,
        run_id: str,
        *,
        resumed: bool,
        drive_synchronized_confirmed: bool,
    ) -> InventoryReport:
        if not drive_synchronized_confirmed:
            raise InventorySafetyError(
                "An inventory cannot become authoritative without current Drive "
                "synchronization confirmation"
            )
        root_rows = list(
            self.connection.execute(
                "SELECT root_scan_id, root_id FROM root_scan WHERE run_id=?",
                (run_id,),
            )
        )
        roots_completed = 0
        roots_partial = 0
        for root_scan_id_value, root_id_value in root_rows:
            root_scan_id = str(root_scan_id_value)
            root_id = str(root_id_value)
            queue_row = next(
                self.connection.execute(
                    """
                    SELECT
                        sum(CASE WHEN status='done' THEN 1 ELSE 0 END),
                        sum(CASE WHEN status IN ('pending', 'scanning') THEN 1 ELSE 0 END),
                        sum(CASE WHEN status='error' THEN 1 ELSE 0 END)
                    FROM scan_directory WHERE root_scan_id=?
                    """,
                    (root_scan_id,),
                )
            )
            issue_count = int(
                next(
                    self.connection.execute(
                        "SELECT count(*) FROM scan_issue WHERE root_scan_id=? AND blocking=1",
                        (root_scan_id,),
                    )
                )[0]
            )
            pending = int(queue_row[1] or 0)
            errors = int(queue_row[2] or 0)
            if pending:
                raise InventoryError("Cannot finalize a run with pending directories")
            complete = errors == 0 and issue_count == 0
            now = utc_now()
            with self.transaction():
                generation = next(
                    self.connection.execute(
                        """
                        SELECT s.current_root_scan_id, u.status
                        FROM source_root AS s
                        JOIN root_scan AS r ON r.root_id=s.root_id
                        JOIN inventory_run AS u ON u.run_id=r.run_id
                        WHERE r.root_scan_id=?
                        """,
                        (root_scan_id,),
                    ),
                    None,
                )
                if generation is None or str(generation[0]) != root_scan_id:
                    raise InventoryError("A newer inventory generation superseded this run")
                if str(generation[1]) != "running":
                    raise InventoryError("Only the current running inventory can be finalized")
                if complete:
                    self.connection.execute(
                        """
                        UPDATE document
                        SET state='missing', missing_since_root_scan_id=?
                        WHERE root_id=? AND state='present' AND last_seen_root_scan_id<>?
                        """,
                        (root_scan_id, root_id, root_scan_id),
                    )
                    roots_completed += 1
                    root_status = "completed"
                    self.connection.execute(
                        "UPDATE source_root SET last_complete_root_scan_id=? WHERE root_id=?",
                        (root_scan_id, root_id),
                    )
                else:
                    roots_partial += 1
                    root_status = "partial"
                stats = next(
                    self.connection.execute(
                        """
                        SELECT
                            count(CASE WHEN last_seen_root_scan_id=? THEN 1 END),
                            coalesce(sum(CASE WHEN last_seen_root_scan_id=?
                                              THEN size_bytes ELSE 0 END), 0),
                            count(CASE WHEN state='present' THEN 1 END),
                            count(CASE WHEN state='missing' THEN 1 END),
                            count(CASE WHEN state='present' AND availability<>'local' THEN 1 END)
                        FROM document WHERE root_id=?
                        """,
                        (root_scan_id, root_scan_id, root_id),
                    )
                )
                self.connection.execute(
                    """
                    UPDATE root_scan SET
                        status=?, finished_utc=?, directories_done=?, files_seen=?,
                        bytes_seen=?, files_present=?, files_missing=?, deferred_files=?,
                        blocking_issues=?
                    WHERE root_scan_id=?
                    """,
                    (
                        root_status,
                        now,
                        int(queue_row[0] or 0),
                        int(stats[0] or 0),
                        int(stats[1] or 0),
                        int(stats[2] or 0),
                        int(stats[3] or 0),
                        int(stats[4] or 0),
                        issue_count,
                        root_scan_id,
                    ),
                )
        status = "completed" if roots_partial == 0 else "partial"
        with self.transaction():
            durable_run = next(
                self.connection.execute(
                    "SELECT resumed FROM inventory_run WHERE run_id=?",
                    (run_id,),
                ),
                None,
            )
            if durable_run is None:
                raise InventoryError(f"Inventory run not found: {run_id}")
            was_resumed = bool(durable_run[0])
            self.connection.execute(
                "UPDATE inventory_run SET status=?, heartbeat_utc=?, finished_utc=? WHERE run_id=?",
                (status, utc_now(), utc_now(), run_id),
            )
            if status == "completed" and not was_resumed:
                self.connection.execute(
                    """
                    INSERT INTO inventory_meta(key, value) VALUES(?, ?)
                    ON CONFLICT(key) DO UPDATE SET value=excluded.value
                    """,
                    (AUTHORITATIVE_RUN_META_KEY, run_id),
                )
        return self.report(run_id)

    def interrupt_run(self, run_id: str) -> None:
        now = utc_now()
        with self.transaction():
            status_row = next(
                self.connection.execute(
                    "SELECT status FROM inventory_run WHERE run_id=?", (run_id,)
                ),
                None,
            )
            if status_row is None:
                raise InventoryError(f"Inventory run not found: {run_id}")
            if str(status_row[0]) != "running":
                return
            self._discard_scanning_attempts(run_id)
            self.connection.execute(
                "UPDATE inventory_run SET status='interrupted', heartbeat_utc=?, "
                "finished_utc=? WHERE run_id=?",
                (now, now, run_id),
            )
            self.connection.execute(
                "UPDATE scan_directory SET status='pending' WHERE status='scanning' "
                "AND root_scan_id IN (SELECT root_scan_id FROM root_scan WHERE run_id=?)",
                (run_id,),
            )

    def report(self, run_id: str, *, resumed: bool | None = None) -> InventoryReport:
        self.connection.execute("BEGIN")
        try:
            run = next(
                self.connection.execute(
                    "SELECT status, resumed, started_utc, finished_utc "
                    "FROM inventory_run WHERE run_id=?",
                    (run_id,),
                ),
                None,
            )
            if run is None:
                raise InventoryError(f"Inventory run not found: {run_id}")
            authoritative_run_id = authoritative_inventory_run_id(self.connection)
            totals = next(
                self.connection.execute(
                    """
                    SELECT
                        sum(CASE WHEN status='completed' THEN 1 ELSE 0 END),
                        sum(CASE WHEN status='partial' THEN 1 ELSE 0 END),
                        sum(directories_done), sum(files_seen), sum(bytes_seen),
                        sum(files_present), sum(files_missing), sum(deferred_files),
                        sum(blocking_issues)
                    FROM root_scan WHERE run_id=?
                    """,
                    (run_id,),
                )
            )
        except BaseException:
            self.connection.execute("ROLLBACK")
            raise
        else:
            self.connection.execute("COMMIT")
        return InventoryReport(
            run_id=run_id,
            status=str(run[0]),
            resumed=bool(run[1]) if resumed is None else resumed,
            authoritative=(str(run[0]) == "completed" and authoritative_run_id == run_id),
            roots_completed=int(totals[0] or 0),
            roots_partial=int(totals[1] or 0),
            directories_done=int(totals[2] or 0),
            files_seen=int(totals[3] or 0),
            bytes_seen=int(totals[4] or 0),
            files_present=int(totals[5] or 0),
            files_missing=int(totals[6] or 0),
            deferred_files=int(totals[7] or 0),
            blocking_issues=int(totals[8] or 0),
            started_utc=str(run[2]),
            finished_utc=None if run[3] is None else str(run[3]),
        )

    def latest_report(self) -> InventoryReport | None:
        row = next(
            self.connection.execute(
                "SELECT run_id FROM inventory_run ORDER BY started_utc DESC, rowid DESC LIMIT 1"
            ),
            None,
        )
        return None if row is None else self.report(str(row[0]))


def config_digest(config: AppConfig) -> str:
    """Hash only the inventory policy, never a document or document content."""
    payload = {
        "inventory_policy_version": INVENTORY_POLICY_VERSION,
        "schema": config.schema_version,
        "sources": list(config.paths.source_roots),
        "excluded": list(config.paths.excluded_roots),
        "temporary_names": sorted(TEMPORARY_DRIVE_NAMES),
        "entry_policy": "all_regular_files_metadata_only",
        "reparse_policy": "cloud_file_tags_only_never_follow",
        "database": config.paths.index_database,
        "max_files": config.inventory.max_files,
        "max_errors": config.inventory.max_errors,
    }
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


class InventoryService:
    """Enumerate approved roots using metadata calls only and persist checkpoints."""

    def __init__(
        self,
        config: AppConfig,
        *,
        repository_factory: Callable[..., InventoryRepository] = InventoryRepository,
    ) -> None:
        self.config = config
        self.repository_factory = repository_factory
        self.source_roots = tuple(config.paths.source_roots)
        self.excluded_roots = tuple(config.paths.excluded_roots)

    def _is_excluded(self, candidate: str) -> bool:
        return any(is_lexical_subpath(candidate, root) for root in self.excluded_roots)

    def _relative_path(self, candidate: str, source_root: str) -> str:
        if not is_lexical_subpath(candidate, source_root):
            raise InventorySafetyError(f"Path escaped source root: {candidate}")
        relative = os.path.relpath(candidate, source_root)
        return "" if relative == os.curdir else relative

    @staticmethod
    def _document_metadata(
        job: DirectoryJob,
        path_raw: str,
        name_raw: str,
        relative_raw: str,
        info: os.stat_result,
        *,
        reparse: bool,
    ) -> DocumentMetadata:
        attributes = int(getattr(info, "st_file_attributes", 0))
        if attributes & CLOUD_PLACEHOLDER_ATTRIBUTES:
            availability = "deferred_placeholder"
        elif reparse:
            availability = "deferred_reparse"
        else:
            availability = "local"
        extension = ntpath.splitext(name_raw)[1].casefold()
        return DocumentMetadata(
            document_id=opaque_id(job.root_id, relative_raw),
            root_id=job.root_id,
            absolute_raw=path_raw,
            relative_raw=relative_raw,
            name_raw=name_raw,
            name_nfc=unicodedata.normalize("NFC", name_raw),
            extension=extension,
            size_bytes=max(0, int(info.st_size)),
            mtime_ns=int(info.st_mtime_ns),
            ctime_ns=int(info.st_ctime_ns),
            attributes=attributes,
            availability=availability,
        )

    def _flush(
        self,
        repository: InventoryRepository,
        job: DirectoryJob,
        documents: list[DocumentMetadata],
        children: list[ChildDirectory],
    ) -> None:
        if documents or children:
            repository.commit_batch(job, documents, children)
            documents.clear()
            children.clear()
            run_id = str(
                next(
                    repository.connection.execute(
                        "SELECT run_id FROM root_scan WHERE root_scan_id=?",
                        (job.root_scan_id,),
                    )
                )[0]
            )
            if repository.current_entry_count(run_id) > self.config.inventory.max_files:
                raise InventoryLimitError(
                    f"Inventory exceeded max_files={self.config.inventory.max_files}"
                )

    def _check_limits(self, repository: InventoryRepository, run_id: str) -> None:
        if repository.current_entry_count(run_id) > self.config.inventory.max_files:
            raise InventoryLimitError(
                f"Inventory exceeded max_files={self.config.inventory.max_files}"
            )
        if repository.blocking_issue_count(run_id) > self.config.inventory.max_errors:
            raise InventoryLimitError(
                f"Inventory exceeded max_errors={self.config.inventory.max_errors}"
            )

    def _scan_directory(self, repository: InventoryRepository, job: DirectoryJob) -> None:
        if not is_lexical_subpath(job.directory_raw, job.source_root_raw):
            raise InventorySafetyError(f"Queued path escaped source root: {job.directory_raw}")
        if self._is_excluded(job.directory_raw):
            raise InventorySafetyError(
                f"Excluded path reached inventory queue: {job.directory_raw}"
            )
        assert_no_reparse_components(job.directory_raw)
        directory_info = os.lstat(job.directory_raw)
        if is_reparse_stat(directory_info):
            raise InventorySafetyError(
                f"Queued directory became a reparse point: {job.directory_raw}"
            )
        directory_attributes = int(getattr(directory_info, "st_file_attributes", 0))
        if directory_attributes & CLOUD_PLACEHOLDER_ATTRIBUTES:
            raise InventorySafetyError(
                f"Directory placeholder was not enumerated: {job.directory_raw}"
            )

        documents: list[DocumentMetadata] = []
        children: list[ChildDirectory] = []
        entries_seen = 0
        with os.scandir(job.directory_raw) as entries:
            for entry in entries:
                entries_seen += 1
                if entries_seen > self.config.inventory.max_files:
                    raise InventoryLimitError(
                        "A single directory exceeded the configured max_files limit"
                    )
                path_raw = entry.path
                if entry.name.casefold() in TEMPORARY_DRIVE_NAMES:
                    continue
                if self._is_excluded(path_raw):
                    continue
                relative_raw = self._relative_path(path_raw, job.source_root_raw)
                info = entry.stat(follow_symlinks=False)
                reparse = entry.is_symlink() or is_reparse_stat(info)
                attributes = int(getattr(info, "st_file_attributes", 0))
                is_directory = stat.S_ISDIR(info.st_mode) or bool(
                    attributes & FILE_ATTRIBUTE_DIRECTORY
                )
                trusted_cloud_reparse = is_trusted_cloud_placeholder(info)
                if is_directory and attributes & CLOUD_PLACEHOLDER_ATTRIBUTES:
                    repository.record_issue(
                        job,
                        path_raw,
                        "directory_placeholder",
                        "enumerate",
                        "Cloud directory placeholder was not queued or hydrated",
                        blocking=True,
                    )
                    continue
                if reparse and (is_directory or not trusted_cloud_reparse):
                    repository.record_issue(
                        job,
                        path_raw,
                        "reparse_entry",
                        "enumerate",
                        "Untrusted reparse point was not followed or inventoried",
                        blocking=True,
                    )
                    continue
                if is_directory:
                    children.append(
                        ChildDirectory(absolute_raw=path_raw, relative_raw=relative_raw)
                    )
                elif stat.S_ISREG(info.st_mode) or reparse:
                    documents.append(
                        self._document_metadata(
                            job,
                            path_raw,
                            entry.name,
                            relative_raw,
                            info,
                            reparse=reparse,
                        )
                    )
                else:
                    repository.record_issue(
                        job,
                        path_raw,
                        "unsupported_entry",
                        "stat",
                        "Non-regular filesystem entry was not inventoried",
                        blocking=False,
                    )
                if len(documents) + len(children) >= WRITE_BATCH_SIZE:
                    self._flush(repository, job, documents, children)
        self._flush(repository, job, documents, children)
        repository.finish_directory(job)

    def run(
        self,
        *,
        resume: bool = True,
        drive_synchronized_confirmed: bool = False,
        progress_callback: Callable[[InventoryProgress], None] | None = None,
    ) -> InventoryReport:
        if not drive_synchronized_confirmed:
            raise InventorySafetyError(
                "Every new or resumed inventory requires explicit confirmation that the "
                "Google Drive UI reports synchronization complete"
            )
        if os.name != "nt":
            raise InventorySafetyError("Corpus inventory is Windows-only")
        validate_inventory_policy(self.config)
        validate_inventory_boundaries(self.source_roots, self.excluded_roots)
        database_path = Path(self.config.paths.index_database)
        state_directory = Path(self.config.paths.state_directory)
        validate_managed_inventory_paths(database_path, state_directory)
        lock_path = inventory_lock_path(database_path)
        with InventoryProcessLock(lock_path):
            validate_managed_inventory_paths(database_path, state_directory)
            repository = self.repository_factory(database_path)
            run_id = ""
            resumed = False
            try:
                run_id, resumed = repository.start_or_resume(
                    self.source_roots,
                    config_digest(self.config),
                    resume=resume,
                    drive_synchronized_confirmed=drive_synchronized_confirmed,
                )
                last_progress = 0.0
                while True:
                    self._check_limits(repository, run_id)
                    job = repository.claim_directory(run_id)
                    if job is None:
                        break
                    try:
                        self._scan_directory(repository, job)
                    except InventoryLimitError:
                        raise
                    except (OSError, InventorySafetyError) as exc:
                        repository.fail_directory(job, exc)
                    self._check_limits(repository, run_id)
                    progress = repository.progress(run_id)
                    now = time.monotonic()
                    if (
                        progress_callback is not None
                        and now - last_progress >= self.config.inventory.progress_interval_seconds
                    ):
                        progress_callback(progress)
                        last_progress = now
                self._check_limits(repository, run_id)
                return repository.finalize_run(
                    run_id,
                    resumed=resumed,
                    drive_synchronized_confirmed=drive_synchronized_confirmed,
                )
            except KeyboardInterrupt:
                if run_id:
                    repository.interrupt_run(run_id)
                    return repository.report(run_id, resumed=resumed)
                raise
            except BaseException:
                if run_id:
                    repository.interrupt_run(run_id)
                raise
            finally:
                repository.close()

    def latest_status(self) -> InventoryReport | None:
        if os.name != "nt":
            raise InventorySafetyError("Corpus inventory status is Windows-only")
        validate_inventory_policy(self.config)
        database_path = Path(self.config.paths.index_database)
        state_directory = Path(self.config.paths.state_directory)
        validate_managed_inventory_paths(database_path, state_directory)
        try:
            os.lstat(database_path)
        except FileNotFoundError:
            return None
        repository = self.repository_factory(database_path, read_only=True)
        try:
            return repository.latest_report()
        finally:
            repository.close()
