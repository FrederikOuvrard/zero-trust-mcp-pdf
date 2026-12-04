"""Crash-resumable coordinator for the deliberately bounded phase-3 pilot.

Only this coordinator writes SQLite.  PDF parsing and OCR are delegated to a
disposable Python subprocess which receives one allowlisted source path and writes an
opaque JSONL artefact on ``D:``.  The artefact is parsed with explicit byte, record and
text limits before :class:`~corpus_these.search_index.SearchIndex` atomically publishes
the complete document sample.
"""

from __future__ import annotations

import hashlib
import json
import ntpath
import os
import re
import secrets
import shutil
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import corpus_these.ocr_worker as ocr_worker
from corpus_these.config import AppConfig
from corpus_these.inventory import (
    InventoryAlreadyRunningError,
    InventoryProcessLock,
    authoritative_inventory_run_id,
    inventory_lock_path,
    validate_managed_inventory_paths,
)
from corpus_these.pilot import (
    PilotCandidate,
    PilotError,
    PilotPlan,
    build_pilot_plan,
    source_path,
    validate_candidate_binding,
)
from corpus_these.process_control import (
    GIB,
    BoundedProcessResult,
    ProcessControlError,
    ProcessLimits,
    run_bounded_process,
)
from corpus_these.search_index import (
    PageInput,
    SearchIndex,
    SearchIndexError,
    SearchQualityRegressionError,
    search_lock_path,
    validate_search_database_path,
)

PILOT_RUNTIME_SCHEMA_VERSION = 3
PILOT_PIPELINE_VERSION = "pilot-0.3.5"
MAX_PILOT_DOCUMENTS = 12
MAX_PAGES_PER_DOCUMENT = 12
MAX_PILOT_PAGES = 144
MAX_ATTEMPTS = 2
MAX_REPORT_BYTES = 1024 * 1024
MAX_ERROR_CHARACTERS = 1_000
DRIVE_DEFERRED_MARKER = "DriveSourceDeferred"
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_SAFE_RUN_ID = re.compile(r"\Apr_[0-9a-f]{32}\Z")
_SAFE_JOB_ID = re.compile(r"\Ajob_[0-9a-f]{32}\Z")
_TRANSIENT_WORKER_ERROR_TYPES = frozenset(
    {
        "SourceDeferredError",
        "SourceBusyError",
        "SourceChangedError",
    }
)


class PilotRuntimeError(RuntimeError):
    """Base class for coordinator, state, worker and publication failures."""


class PilotSafetyError(PilotRuntimeError):
    """Raised when persisted state or a worker artefact violates a safety invariant."""


class PilotSourceRevisionError(PilotSafetyError):
    """Raised when an extracted artefact no longer matches the current source path."""


class PilotSourceDeferredError(PilotRuntimeError):
    """Raised when Drive has not yet exposed one stable, lockable source revision."""


class PilotSourceChangedDeferredError(PilotSourceDeferredError):
    """Raised when a new inventory is required before this source can be published."""


class PilotResourceError(PilotRuntimeError):
    """Raised when disk or RAM thresholds require a resumable stop."""


RunStatus = Literal[
    "planned",
    "running",
    "interrupted",
    "completed",
    "completed_with_issues",
    "failed",
]


@dataclass(frozen=True, slots=True)
class ResourceSnapshot:
    free_bytes: int
    free_percent: float
    available_memory_bytes: int


@dataclass(frozen=True, slots=True)
class PilotProgress:
    """One bounded, path-free progress event for a CLI or Cowork facade."""

    run_id: str
    status: str
    documents_total: int
    documents_published: int
    documents_failed: int
    documents_deferred: int
    documents_remaining: int
    attempts: int
    pages_published: int
    page_failures: int
    current_document_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PilotStatus:
    run_id: str
    inventory_run_id: str
    status: RunStatus
    created_utc: str
    started_utc: str | None
    finished_utc: str | None
    documents_total: int
    documents_published: int
    documents_failed: int
    documents_deferred: int
    documents_remaining: int
    attempts: int
    pages_requested: int
    pages_published: int
    page_failures: int
    selected_bytes: int
    last_error_type: str | None
    last_error_detail: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PilotRunReport:
    run_id: str
    inventory_run_id: str
    status: RunStatus
    resumed: bool
    documents_total: int
    documents_published: int
    documents_failed: int
    documents_deferred: int
    attempts: int
    pages_requested: int
    pages_published: int
    page_failures: int
    selected_bytes: int

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PreparedPilotPlan:
    """A reviewed plan durably bound to the exact run that will execute it."""

    run_id: str
    inventory_run_id: str
    pdf_candidates: int
    pdf_bytes: int
    selected: tuple[PilotCandidate, ...]
    reused: bool

    @property
    def selected_bytes(self) -> int:
        return sum(candidate.size_bytes for candidate in self.selected)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "inventory_run_id": self.inventory_run_id,
            "pdf_candidates": self.pdf_candidates,
            "pdf_bytes": self.pdf_bytes,
            "selected_bytes": self.selected_bytes,
            "reused": self.reused,
            "selected": [candidate.as_dict() for candidate in self.selected],
        }


@dataclass(frozen=True, slots=True)
class _ParsedArtifact:
    job_id: str
    document_id: str
    status: Literal["completed", "partial", "failed"]
    page_count: int
    pages_requested: int
    pages_completed: int
    pages_failed: int
    language_profile: str
    source_sha256: str
    pages: tuple[PageInput, ...]
    failures: tuple[tuple[int, str, str], ...]


@dataclass(frozen=True, slots=True)
class _DocumentState:
    ordinal: int
    candidate: PilotCandidate
    status: str
    attempts: int
    active_job_id: str | None
    last_error_type: str | None


@dataclass(frozen=True, slots=True)
class _ReportedWorkerFailure:
    error_type: str
    error_detail: str


PILOT_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS pilot_run (
        run_id TEXT PRIMARY KEY,
        inventory_run_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN (
            'planned', 'running', 'interrupted', 'completed',
            'completed_with_issues', 'failed'
        )),
        created_utc TEXT NOT NULL,
        started_utc TEXT,
        finished_utc TEXT,
        max_documents INTEGER NOT NULL CHECK (max_documents BETWEEN 1 AND 12),
        pages_per_document INTEGER NOT NULL CHECK (pages_per_document BETWEEN 1 AND 12),
        max_total_pages INTEGER NOT NULL CHECK (max_total_pages BETWEEN 1 AND 144),
        run_config_digest TEXT NOT NULL CHECK (length(run_config_digest) = 64),
        pipeline_version TEXT NOT NULL,
        pdf_candidates INTEGER NOT NULL CHECK (pdf_candidates >= 0),
        pdf_bytes INTEGER NOT NULL CHECK (pdf_bytes >= 0),
        last_error_type TEXT,
        last_error_detail TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pilot_document (
        run_id TEXT NOT NULL REFERENCES pilot_run(run_id) ON DELETE CASCADE,
        ordinal INTEGER NOT NULL CHECK (ordinal >= 0),
        document_id TEXT NOT NULL,
        root_id TEXT NOT NULL,
        root_code TEXT NOT NULL CHECK (root_code IN ('these', 'modele')),
        relative_utf16 BLOB NOT NULL,
        relative_raw TEXT NOT NULL,
        name TEXT NOT NULL,
        size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
        mtime_ns INTEGER NOT NULL CHECK (mtime_ns >= 0),
        ctime_ns INTEGER NOT NULL CHECK (ctime_ns >= 0),
        cohort TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN (
            'queued', 'running', 'extracted', 'published', 'failed'
        )),
        attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 2),
        active_job_id TEXT,
        page_count INTEGER CHECK (page_count IS NULL OR page_count >= 0),
        pages_requested INTEGER NOT NULL DEFAULT 0 CHECK (pages_requested >= 0),
        pages_published INTEGER NOT NULL DEFAULT 0 CHECK (pages_published >= 0),
        page_failures INTEGER NOT NULL DEFAULT 0 CHECK (page_failures >= 0),
        language_profile TEXT,
        last_error_type TEXT,
        last_error_detail TEXT,
        PRIMARY KEY(run_id, document_id),
        UNIQUE(run_id, ordinal)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pilot_page_failure (
        run_id TEXT NOT NULL,
        document_id TEXT NOT NULL,
        attempt INTEGER NOT NULL CHECK (attempt BETWEEN 1 AND 2),
        page_index INTEGER NOT NULL CHECK (page_index >= 0),
        error_type TEXT NOT NULL,
        error_detail TEXT NOT NULL,
        PRIMARY KEY(run_id, document_id, attempt, page_index),
        FOREIGN KEY(run_id, document_id)
            REFERENCES pilot_document(run_id, document_id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS pilot_run_status_index ON pilot_run(status, created_utc)",
    "CREATE INDEX IF NOT EXISTS pilot_document_status_index "
    "ON pilot_document(run_id, status, ordinal)",
)


def _utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


def _new_identifier(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(16)}"


def _require_opaque_id(value: str, *, kind: Literal["run", "job"]) -> str:
    pattern = _SAFE_RUN_ID if kind == "run" else _SAFE_JOB_ID
    if not pattern.fullmatch(value):
        raise PilotSafetyError(f"Persisted pilot {kind} identifier is invalid")
    return value


_DIGEST_PILOT_FIELDS = (
    "max_documents",
    "pages_per_document",
    "max_total_pages",
    "workers",
    "worker_memory_gib",
    "worker_timeout_seconds",
    "tesseract_timeout_seconds",
    "render_dpi",
    "max_render_pixels",
    "max_page_dimension",
    "max_document_pages",
    "max_worker_output_bytes",
    "max_task_temp_mib",
    "min_available_memory_gib",
    "stop_available_memory_gib",
    "native_min_characters",
    "best_retry_confidence",
    "chunk_characters",
    "chunk_overlap",
    "max_page_text_characters",
)


def _policy_path(value: str) -> str:
    return ntpath.normcase(ntpath.normpath(value))


def _run_config_digest(config: AppConfig) -> str:
    """Hash every input that can change selection, extraction, or publication limits."""
    payload = {
        "pipeline_version": PILOT_PIPELINE_VERSION,
        "hard_limits": {
            "max_attempts": MAX_ATTEMPTS,
            "max_documents": MAX_PILOT_DOCUMENTS,
            "max_pages_per_document": MAX_PAGES_PER_DOCUMENT,
            "max_total_pages": MAX_PILOT_PAGES,
        },
        "paths": {
            "drive_root": _policy_path(config.paths.drive_root),
            "source_roots": sorted(_policy_path(root) for root in config.paths.source_roots),
            "excluded_roots": sorted(_policy_path(root) for root in config.paths.excluded_roots),
            "ocr_store": _policy_path(config.paths.ocr_store),
            "temp_directory": _policy_path(config.paths.temp_directory),
        },
        "tools": {
            name: _policy_path(str(getattr(config.tools, name)))
            for name in (
                "python_executable",
                "tesseract_executable",
                "tessdata_fast",
                "tessdata_best",
            )
        },
        "runtime": {
            "tesseract_threads_per_worker": config.runtime.tesseract_threads_per_worker,
        },
        "pilot": {name: getattr(config.pilot, name) for name in _DIGEST_PILOT_FIELDS},
        "safety": {
            "stop_free_gib": config.safety.stop_free_gib,
            "stop_free_percent": config.safety.stop_free_percent,
        },
    }
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _utf16_identity(value: str) -> bytes:
    return value.encode("utf-16-le", errors="surrogatepass")


def _safe_detail(value: object, *, source: str | None = None) -> str:
    detail = str(value).replace("\r", " ").replace("\n", " ")
    if source:
        variants = {
            source,
            source.replace("\\", "/"),
            ntpath.normpath(source),
        }
        for variant in sorted(variants, key=len, reverse=True):
            if variant:
                detail = detail.replace(variant, "<SOURCE>")
    return detail[:MAX_ERROR_CHARACTERS]


def _is_transient_source_exception(error: BaseException, *, source: str) -> bool:
    """Recognize only source-availability races; never downgrade a path violation."""

    del source
    return isinstance(
        error,
        (
            ocr_worker.SourceDeferredError,
            ocr_worker.SourceBusyError,
            ocr_worker.SourceChangedError,
        ),
    )


def _deferred_source_error(error: BaseException, *, source: str) -> PilotSourceDeferredError:
    detail = _safe_detail(error, source=source)
    if isinstance(error, ocr_worker.SourceChangedError):
        return PilotSourceChangedDeferredError(
            "Source revision changed while Google Drive was synchronizing; wait for Drive, "
            f"then complete a new inventory: {detail}"
        )
    return PilotSourceDeferredError(
        f"Source temporarily unavailable while Google Drive is synchronizing: "
        f"{type(error).__name__}: {detail}"
    )


@contextmanager
def _locked_current_source(
    config: AppConfig,
    candidate: PilotCandidate,
    *,
    job_id: str,
    reconstructed_source: str,
    artifact_directory: Path,
) -> Iterator[ocr_worker.LockedSourceHandle]:
    """Revalidate and hold the inventoried source throughout artefact publication.

    A worker necessarily releases its Win32 source handle before the coordinator can
    ingest its result.  Google Drive may therefore replace or remove the path between
    extraction and publication, especially across a resumable interruption.  Reusing
    the worker's exact path and identity checks here prevents stale text from being
    published under a citation that now names a different file.
    """

    payload = _job_payload(
        config,
        candidate,
        job_id=job_id,
        reconstructed_source=reconstructed_source,
        artifact_directory=artifact_directory,
    )
    payload["allowed_roots"] = tuple(payload["allowed_roots"])
    payload["excluded_roots"] = tuple(payload["excluded_roots"])
    job = ocr_worker.PdfWorkerJob(**payload)
    try:
        validated_source = ocr_worker._validate_source_path(job)
        if not _same_windows_path(validated_source, reconstructed_source):
            raise PilotSourceRevisionError(
                "The current source path differs from the prepared inventory binding"
            )
        with ocr_worker.LockedSourceHandle(validated_source) as held_source:
            initial_identity = held_source.identity()
            ocr_worker._validate_identity(job, initial_identity)
            ocr_worker._validate_pdf_signature(held_source.read_prefix(1_024))
            yield held_source
            final_identity = held_source.identity()
            ocr_worker._validate_identity(job, final_identity)
            if not ocr_worker._same_identity(initial_identity, final_identity):
                raise PilotSourceChangedDeferredError(
                    "The source identity changed while its pilot text was being published"
                )
    except PilotRuntimeError:
        raise
    except (OSError, ocr_worker.OcrWorkerError) as exc:
        if _is_transient_source_exception(exc, source=reconstructed_source):
            raise _deferred_source_error(exc, source=reconstructed_source) from exc
        detail = _safe_detail(exc, source=reconstructed_source)
        raise PilotSourceRevisionError(
            f"Current source revision cannot be safely published: {type(exc).__name__}: {detail}"
        ) from exc


def _preflight_source(
    config: AppConfig,
    candidate: PilotCandidate,
    *,
    reconstructed_source: str,
    artifact_directory: Path,
) -> None:
    """Require one stable no-recall lock before an OCR attempt is consumed."""

    with _locked_current_source(
        config=config,
        candidate=candidate,
        job_id=_new_identifier("job"),
        reconstructed_source=reconstructed_source,
        artifact_directory=artifact_directory,
    ):
        pass


@contextmanager
def _transaction(connection: Any) -> Iterator[None]:
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    else:
        connection.execute("COMMIT")


def _initialize_state(index: SearchIndex) -> None:
    with _transaction(index.connection):
        for statement in PILOT_SCHEMA_STATEMENTS:
            index.connection.execute(statement)
        run_columns = {
            str(row[1]) for row in index.connection.execute("PRAGMA table_info(pilot_run)")
        }
        required_run_columns = {
            "run_config_digest",
            "pipeline_version",
            "pdf_candidates",
            "pdf_bytes",
        }
        if not required_run_columns <= run_columns:
            raise PilotRuntimeError(
                "Pilot runtime schema is incomplete; rebuild the reconstructible search database"
            )
        row = next(
            index.connection.execute(
                "SELECT value FROM search_meta WHERE key='pilot_runtime_schema_version'"
            ),
            None,
        )
        if row is None:
            index.connection.execute(
                "INSERT INTO search_meta(key, value) VALUES(?, ?)",
                ("pilot_runtime_schema_version", str(PILOT_RUNTIME_SCHEMA_VERSION)),
            )
        elif str(row[0]) != str(PILOT_RUNTIME_SCHEMA_VERSION):
            raise PilotRuntimeError("Unsupported pilot runtime schema version")


def _validate_limits(config: AppConfig) -> None:
    pilot = config.pilot
    if pilot.max_documents > MAX_PILOT_DOCUMENTS:
        raise PilotSafetyError(f"The pilot is capped at {MAX_PILOT_DOCUMENTS} documents")
    if pilot.pages_per_document > MAX_PAGES_PER_DOCUMENT:
        raise PilotSafetyError(
            f"The pilot is capped at {MAX_PAGES_PER_DOCUMENT} pages per document"
        )
    if pilot.max_total_pages > MAX_PILOT_PAGES:
        raise PilotSafetyError(f"The pilot is capped at {MAX_PILOT_PAGES} pages")
    if pilot.max_documents * pilot.pages_per_document > MAX_PILOT_PAGES:
        raise PilotSafetyError("Configured document samples can exceed the 144-page pilot cap")
    if pilot.workers > 2:
        raise PilotSafetyError("The phase-3 pilot permits at most two worker slots")


def _resource_snapshot(config: AppConfig) -> ResourceSnapshot:
    probe = Path(config.paths.search_database).parent
    probe.mkdir(parents=True, exist_ok=True)
    usage = shutil.disk_usage(probe)
    try:
        import psutil
    except ModuleNotFoundError as exc:  # pragma: no cover - foundation dependency
        raise PilotResourceError("psutil is required for bounded RAM checks") from exc
    available = int(psutil.virtual_memory().available)
    percent = (usage.free * 100.0 / usage.total) if usage.total else 0.0
    return ResourceSnapshot(int(usage.free), percent, available)


def _assert_resources(config: AppConfig, *, stage: Literal["dispatch", "publication"]) -> None:
    snapshot = _resource_snapshot(config)
    free_gib = snapshot.free_bytes / GIB
    if (
        free_gib < config.safety.stop_free_gib
        or snapshot.free_percent < config.safety.stop_free_percent
    ):
        raise PilotResourceError(
            f"D: free space is below the stop threshold before {stage}: "
            f"{free_gib:.1f} GiB ({snapshot.free_percent:.1f}%)"
        )
    memory_gib = snapshot.available_memory_bytes / GIB
    memory_threshold = (
        config.pilot.min_available_memory_gib
        if stage == "dispatch"
        else config.pilot.stop_available_memory_gib
    )
    if memory_gib < memory_threshold:
        raise PilotResourceError(
            f"Available RAM is below the {memory_threshold:.1f} GiB threshold before "
            f"{stage}: {memory_gib:.1f} GiB"
        )


def _is_reparse(info: os.stat_result) -> bool:
    attributes = int(getattr(info, "st_file_attributes", 0))
    return stat.S_ISLNK(info.st_mode) or bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def _ensure_directory(path: Path) -> Path:
    """Create a managed directory and reject an existing reparse point in its chain."""
    missing: list[Path] = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        if cursor == cursor.parent:
            break
        cursor = cursor.parent
    chain = tuple(reversed((cursor, *cursor.parents))) if cursor.exists() else ()
    for component in chain:
        if _is_reparse(os.lstat(component)):
            raise PilotSafetyError(f"Reparse point forbidden in managed path: {component}")
    for component in reversed(missing):
        component.mkdir()
        if _is_reparse(os.lstat(component)):
            raise PilotSafetyError(f"Reparse point forbidden in managed path: {component}")
    if not path.is_dir():
        raise PilotSafetyError(f"Managed path is not a directory: {path}")
    return path


def _artifact_directory(config: AppConfig, run_id: str) -> Path:
    _require_opaque_id(run_id, kind="run")
    return _ensure_directory(Path(config.paths.ocr_store) / "pilot" / run_id)


def _control_directory(config: AppConfig, run_id: str) -> Path:
    _require_opaque_id(run_id, kind="run")
    return _ensure_directory(Path(config.paths.temp_directory) / "pilot-control" / run_id)


def _cleanup_control_files(directory: Path, job_id: str) -> None:
    """Remove only exact opaque IPC files after dispatch or crash recovery."""
    _require_opaque_id(job_id, kind="job")
    for name in (
        f"{job_id}.job.json",
        f"{job_id}.job.json.partial",
        f"{job_id}.report.json",
        f"{job_id}.report.partial.json",
    ):
        (directory / name).unlink(missing_ok=True)


def _cleanup_partial_artifact(directory: Path, job_id: str) -> None:
    """Remove only the incomplete JSONL owned by one validated opaque job."""

    _require_opaque_id(job_id, kind="job")
    (directory / f"{job_id}.partial.jsonl").unlink(missing_ok=True)


def _atomic_json(path: Path, payload: Mapping[str, Any]) -> None:
    partial = path.with_suffix(path.suffix + ".partial")
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with partial.open("wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(partial, path)


def _read_json_object(path: Path, maximum_bytes: int) -> dict[str, Any]:
    info = os.lstat(path)
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise PilotSafetyError("Worker report must be a regular non-reparse file")
    if info.st_size > maximum_bytes:
        raise PilotSafetyError(f"Worker report exceeds {maximum_bytes} bytes")
    value = json.loads(path.read_bytes().decode("utf-8", errors="strict"))
    if not isinstance(value, dict):
        raise PilotSafetyError("Worker report must contain one JSON object")
    return value


def _same_windows_path(left: str, right: str) -> bool:
    return ntpath.normcase(ntpath.normpath(left)) == ntpath.normcase(ntpath.normpath(right))


def _require_int(record: Mapping[str, Any], name: str, *, minimum: int = 0) -> int:
    value = record.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise PilotSafetyError(f"Worker JSONL field {name!r} is invalid")
    return value


def _validate_source_identity(identity: object, candidate: PilotCandidate) -> Mapping[str, Any]:
    if not isinstance(identity, Mapping):
        raise PilotSafetyError("Worker source identity is missing")
    if _require_int(identity, "size_bytes") != candidate.size_bytes:
        raise PilotSafetyError("Worker source size differs from the inventory revision")
    if _require_int(identity, "mtime_ns") != candidate.mtime_ns:
        raise PilotSafetyError("Worker source mtime differs from the inventory revision")
    if _require_int(identity, "ctime_ns") != candidate.ctime_ns:
        raise PilotSafetyError("Worker source ctime differs from the inventory revision")
    return identity


def _artifact_byte_limit(config: AppConfig) -> int:
    # JSON may contain native, OCR and combined search text.  Four UTF-8 bytes per
    # character times three text fields is the conservative per-page upper bound.
    calculated = (
        config.pilot.pages_per_document * (config.pilot.max_page_text_characters * 12 + 256 * 1024)
        + 512 * 1024
    )
    return min(calculated, config.pilot.max_task_temp_mib * 1024**2)


def _parse_artifact(
    path: Path,
    *,
    config: AppConfig,
    candidate: PilotCandidate,
    job_id: str,
    expected_source: str,
) -> _ParsedArtifact:
    """Parse one atomically completed JSONL artefact without an unbounded read."""
    info = os.lstat(path)
    if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
        raise PilotSafetyError("Worker artefact must be a regular non-reparse file")
    maximum_bytes = _artifact_byte_limit(config)
    if info.st_size > maximum_bytes:
        raise PilotSafetyError(f"Worker artefact exceeds the {maximum_bytes}-byte limit")

    maximum_record_bytes = config.pilot.max_page_text_characters * 12 + 256 * 1024
    maximum_records = config.pilot.pages_per_document + 2
    records: list[dict[str, Any]] = []
    consumed = 0
    with path.open("rb") as stream:
        for raw_line in stream:
            consumed += len(raw_line)
            if consumed > maximum_bytes or len(raw_line) > maximum_record_bytes:
                raise PilotSafetyError("Worker JSONL exceeded a bounded parser limit")
            if not raw_line.strip():
                continue
            if not raw_line.endswith(b"\n"):
                raise PilotSafetyError("Completed worker JSONL has a truncated final record")
            try:
                value = json.loads(raw_line.decode("utf-8", errors="strict"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise PilotSafetyError("Worker JSONL contains malformed UTF-8 or JSON") from exc
            if not isinstance(value, dict):
                raise PilotSafetyError("Every worker JSONL record must be an object")
            records.append(value)
            if len(records) > maximum_records:
                raise PilotSafetyError("Worker JSONL contains too many records")

    if len(records) < 2:
        raise PilotSafetyError("Worker JSONL is missing document boundary records")
    start, end = records[0], records[-1]
    if start.get("record_type") != "document_start" or end.get("record_type") != "document_end":
        raise PilotSafetyError("Worker JSONL document boundaries are invalid")
    if start.get("schema_version") != ocr_worker.JSONL_SCHEMA_VERSION:
        raise PilotSafetyError("Unsupported worker JSONL schema version")
    if start.get("job_id") != job_id or start.get("document_id") != candidate.document_id:
        raise PilotSafetyError("Worker JSONL identity does not match its dispatched job")
    recorded_source = start.get("source_path")
    if not isinstance(recorded_source, str) or not _same_windows_path(
        recorded_source, expected_source
    ):
        raise PilotSafetyError("Worker opened a source other than the reconstructed allowlist path")
    initial_identity = _validate_source_identity(start.get("source_identity"), candidate)
    final_identity = _validate_source_identity(end.get("source_identity"), candidate)
    for field in ("size_bytes", "mtime_ns", "ctime_ns", "volume_serial", "file_index"):
        if initial_identity.get(field) != final_identity.get(field):
            raise PilotSafetyError("Worker source identity changed during extraction")
    source_sha256 = start.get("source_sha256")
    if not isinstance(source_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise PilotSafetyError("Worker JSONL source SHA-256 is missing or invalid")
    if end.get("source_sha256") != source_sha256:
        raise PilotSafetyError("Worker JSONL source SHA-256 changed across boundaries")

    status = end.get("status")
    if status not in {"completed", "partial", "failed"}:
        raise PilotSafetyError("Worker document status is invalid")
    page_count = _require_int(end, "page_count")
    pages_requested = _require_int(end, "pages_requested")
    pages_completed = _require_int(end, "pages_completed")
    pages_failed = _require_int(end, "pages_failed")
    if page_count > config.pilot.max_document_pages:
        raise PilotSafetyError("Worker reported an excessive source page count")
    if pages_requested > config.pilot.pages_per_document:
        raise PilotSafetyError("Worker exceeded the per-document pilot page cap")

    page_records = records[1:-1]
    if len(page_records) != pages_requested:
        raise PilotSafetyError("Worker page record count does not match document_end")
    pages: list[PageInput] = []
    failures: list[tuple[int, str, str]] = []
    seen: set[int] = set()
    method_map = {
        "native": "native",
        "ocr_fast": "ocr",
        "ocr_best": "ocr",
        "mixed": "hybrid",
        "blank": "none",
    }
    for record in page_records:
        if record.get("record_type") != "page":
            raise PilotSafetyError("Unexpected record inside the worker page sequence")
        page_index = _require_int(record, "page_index")
        if page_index >= page_count or page_index in seen:
            raise PilotSafetyError("Worker page index is duplicate or outside the PDF")
        seen.add(page_index)
        if record.get("page_number") != page_index + 1:
            raise PilotSafetyError("Worker page number is inconsistent")
        page_status = record.get("status")
        method = record.get("method")
        if page_status == "failed":
            if method != "failed":
                raise PilotSafetyError("A failed page must use method='failed'")
            error_type = str(record.get("error_type") or "UnknownPageError")[:128]
            error_detail = _safe_detail(
                record.get("error_detail") or "No detail",
                source=expected_source,
            )
            failures.append((page_index, error_type, error_detail))
            continue
        if page_status != "completed" or method not in method_map:
            raise PilotSafetyError("Worker page status or extraction method is invalid")
        text = record.get("search_text")
        if not isinstance(text, str) or "\x00" in text:
            raise PilotSafetyError("Worker page search text is invalid")
        if len(text) > config.pilot.max_page_text_characters:
            raise PilotSafetyError("Worker page text exceeds the publication limit")
        confidence = record.get("ocr_confidence")
        if confidence is not None and (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0.0 <= float(confidence) <= 100.0
        ):
            raise PilotSafetyError("Worker OCR confidence is invalid")
        pages.append(
            PageInput(
                page_index=page_index,
                text=text,
                extraction_method=method_map[method],  # type: ignore[arg-type]
                ocr_confidence=None if confidence is None else float(confidence),
            )
        )

    if len(pages) != pages_completed or len(failures) != pages_failed:
        raise PilotSafetyError("Worker completed/failed page counters are inconsistent")
    expected_status = "completed" if not failures else "partial" if pages else "failed"
    if status != expected_status:
        raise PilotSafetyError("Worker aggregate status is inconsistent with its pages")
    language_profile = start.get("language_profile")
    if not isinstance(language_profile, str) or not language_profile:
        raise PilotSafetyError("Worker language profile is missing")
    return _ParsedArtifact(
        job_id=job_id,
        document_id=candidate.document_id,
        status=status,
        page_count=page_count,
        pages_requested=pages_requested,
        pages_completed=pages_completed,
        pages_failed=pages_failed,
        language_profile=language_profile,
        source_sha256=source_sha256,
        pages=tuple(sorted(pages, key=lambda page: page.page_index)),
        failures=tuple(sorted(failures)),
    )


def _job_payload(
    config: AppConfig,
    candidate: PilotCandidate,
    *,
    job_id: str,
    reconstructed_source: str,
    artifact_directory: Path,
) -> dict[str, Any]:
    return {
        "job_id": job_id,
        "document_id": candidate.document_id,
        "source_path": reconstructed_source,
        "allowed_roots": list(config.paths.source_roots),
        "excluded_roots": list(config.paths.excluded_roots),
        "artifact_directory": str(artifact_directory),
        "temp_directory": config.paths.temp_directory,
        "tesseract_executable": config.tools.tesseract_executable,
        "tessdata_fast": config.tools.tessdata_fast,
        "tessdata_best": config.tools.tessdata_best,
        "expected_size_bytes": candidate.size_bytes,
        "expected_mtime_ns": candidate.mtime_ns,
        "expected_ctime_ns": candidate.ctime_ns,
        "sample_pages": config.pilot.pages_per_document,
        "language_profile": "auto",
        "ocr_policy": "auto",
        "model_policy": "fast_then_best",
        "retry_best_below_confidence": config.pilot.best_retry_confidence,
        "render_dpi": config.pilot.render_dpi,
        "minimum_render_dpi": 150,
        "max_render_pixels": config.pilot.max_render_pixels,
        "tesseract_timeout_seconds": config.pilot.tesseract_timeout_seconds,
        "max_tsv_bytes": min(
            64 * 1024**2,
            max(8 * 1024**2, config.pilot.max_page_text_characters * 16),
        ),
        "max_text_chars_per_page": config.pilot.max_page_text_characters,
        "max_document_pages": config.pilot.max_document_pages,
        "max_page_dimension": float(config.pilot.max_page_dimension),
        "native_min_meaningful_chars": config.pilot.native_min_characters,
    }


def _worker_environment(config: AppConfig) -> dict[str, str]:
    # Do not hand API keys, tokens, proxy credentials, user profiles, or an ambient
    # executable search path to an untrusted parser.  Python and Tesseract are invoked
    # by absolute path; only the minimum Windows process bootstrap variables survive.
    environment: dict[str, str] = {}
    inherited = {key.casefold(): value for key, value in os.environ.items()}
    for canonical in ("SystemRoot", "WINDIR", "ComSpec", "PATHEXT"):
        value = inherited.get(canonical.casefold())
        if value is not None:
            environment[canonical] = value
    for name in ("TEMP", "TMP", "TMPDIR"):
        environment[name] = config.paths.temp_directory
    environment["PATH"] = ""
    environment["PYTHONUTF8"] = "1"
    environment["PYTHONIOENCODING"] = "utf-8"
    environment["OMP_THREAD_LIMIT"] = str(config.runtime.tesseract_threads_per_worker)
    environment["OMP_NUM_THREADS"] = str(config.runtime.tesseract_threads_per_worker)
    environment.pop("TESSDATA_PREFIX", None)
    return environment


def _search_process_lock_path(database_path: str | Path) -> Path:
    """Return the canonical Windows search lock, with a POSIX unit-test equivalent."""
    canonical = search_lock_path(database_path)
    if os.name == "nt":
        return Path(canonical)
    database = Path(database_path)
    return database.with_name(f"{database.name}.search.lock")


def _invoke_worker(
    config: AppConfig,
    *,
    job_path: Path,
    report_path: Path,
) -> BoundedProcessResult:
    worker_bytes = int(config.pilot.worker_memory_gib * GIB)
    limits = ProcessLimits(
        process_memory_bytes=worker_bytes,
        job_memory_bytes=worker_bytes + 2 * GIB,
        active_process_limit=3,
    )
    return run_bounded_process(
        (
            config.tools.python_executable,
            "-X",
            "utf8",
            "-I",
            "-B",
            "-m",
            "corpus_these.ocr_entry",
            "--job",
            str(job_path),
            "--report",
            str(report_path),
        ),
        timeout_seconds=config.pilot.worker_timeout_seconds,
        limits=limits,
        cwd=config.paths.temp_directory,
        env=_worker_environment(config),
        max_output_bytes=config.pilot.max_worker_output_bytes,
        check=False,
        hide_window=True,
    )


def _candidate_from_row(row: Sequence[Any], config: AppConfig) -> _DocumentState:
    relative = str(row[5])
    encoded = bytes(row[4])
    if encoded != _utf16_identity(relative):
        raise PilotSafetyError("Persisted pilot relative-path identity is corrupt")
    active_job_id = None if row[13] is None else str(row[13])
    if active_job_id is not None:
        _require_opaque_id(active_job_id, kind="job")
    candidate = PilotCandidate(
        document_id=str(row[1]),
        root_id=str(row[2]),
        root_code=str(row[3]),
        relative_raw=relative,
        name=str(row[6]),
        size_bytes=int(row[7]),
        mtime_ns=int(row[8]),
        ctime_ns=int(row[9]),
        cohort=str(row[10]),
    )
    validate_candidate_binding(config, candidate)
    source_path(config, candidate)
    return _DocumentState(
        ordinal=int(row[0]),
        candidate=candidate,
        status=str(row[11]),
        attempts=int(row[12]),
        active_job_id=active_job_id,
        last_error_type=None if row[14] is None else str(row[14]),
    )


def _documents(index: SearchIndex, run_id: str, config: AppConfig) -> list[_DocumentState]:
    rows = index.connection.execute(
        """
        SELECT ordinal, document_id, root_id, root_code, relative_utf16, relative_raw,
               name, size_bytes, mtime_ns, ctime_ns, cohort, status, attempts,
               active_job_id, last_error_type
        FROM pilot_document WHERE run_id=? ORDER BY ordinal
        """,
        (run_id,),
    )
    return [_candidate_from_row(row, config) for row in rows]


def _create_run(
    index: SearchIndex,
    config: AppConfig,
    *,
    plan: PilotPlan | None = None,
) -> str:
    plan = plan or build_pilot_plan(config, hold_inventory_lock=False)
    if not plan.selected:
        raise PilotRuntimeError("The pilot plan selected no PDF")
    if len(plan.selected) > config.pilot.max_documents:
        raise PilotSafetyError("Pilot planner exceeded max_documents")
    if len(plan.selected) * config.pilot.pages_per_document > config.pilot.max_total_pages:
        raise PilotSafetyError("Pilot planner exceeded max_total_pages")
    run_id = _new_identifier("pr")
    with _transaction(index.connection):
        index.connection.execute(
            """
            INSERT INTO pilot_run(
                run_id, inventory_run_id, status, created_utc,
                max_documents, pages_per_document, max_total_pages,
                run_config_digest, pipeline_version, pdf_candidates, pdf_bytes
            ) VALUES(?, ?, 'planned', ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                plan.inventory_run_id,
                _utc_now(),
                config.pilot.max_documents,
                config.pilot.pages_per_document,
                config.pilot.max_total_pages,
                _run_config_digest(config),
                PILOT_PIPELINE_VERSION,
                plan.pdf_candidates,
                plan.pdf_bytes,
            ),
        )
        for ordinal, candidate in enumerate(plan.selected):
            index.connection.execute(
                """
                INSERT INTO pilot_document(
                    run_id, ordinal, document_id, root_id, root_code,
                    relative_utf16, relative_raw, name, size_bytes, mtime_ns,
                    ctime_ns, cohort, status
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued')
                """,
                (
                    run_id,
                    ordinal,
                    candidate.document_id,
                    candidate.root_id,
                    candidate.root_code,
                    _utf16_identity(candidate.relative_raw),
                    candidate.relative_raw,
                    candidate.name,
                    candidate.size_bytes,
                    candidate.mtime_ns,
                    candidate.ctime_ns,
                    candidate.cohort,
                ),
            )
    return run_id


def _verify_run_contract(index: SearchIndex, config: AppConfig, run_id: str) -> None:
    """Refuse a resume if any persisted pipeline or bounded-config input changed."""
    _require_opaque_id(run_id, kind="run")
    row = next(
        index.connection.execute(
            """
            SELECT run_config_digest, pipeline_version, max_documents,
                   pages_per_document, max_total_pages
            FROM pilot_run WHERE run_id=?
            """,
            (run_id,),
        ),
        None,
    )
    if row is None:
        raise PilotRuntimeError(f"Unknown pilot run: {run_id}")
    expected = (
        _run_config_digest(config),
        PILOT_PIPELINE_VERSION,
        config.pilot.max_documents,
        config.pilot.pages_per_document,
        config.pilot.max_total_pages,
    )
    actual = (str(row[0]), str(row[1]), int(row[2]), int(row[3]), int(row[4]))
    if actual != expected:
        raise PilotSafetyError(
            "Pilot configuration or pipeline changed since this run was prepared; do not resume it"
        )
    document_count = int(
        next(
            index.connection.execute(
                "SELECT count(*) FROM pilot_document WHERE run_id=?", (run_id,)
            )
        )[0]
    )
    if (
        not 1 <= document_count <= int(row[2])
        or document_count * int(row[3]) > int(row[4])
        or document_count * int(row[3]) > MAX_PILOT_PAGES
    ):
        raise PilotSafetyError("Persisted pilot selection exceeds its bound run contract")


def _prepared_plan_from_index(
    index: SearchIndex,
    config: AppConfig,
    run_id: str,
    *,
    reused: bool,
) -> PreparedPilotPlan:
    _verify_run_contract(index, config, run_id)
    row = next(
        index.connection.execute(
            "SELECT inventory_run_id, pdf_candidates, pdf_bytes FROM pilot_run WHERE run_id=?",
            (run_id,),
        ),
        None,
    )
    if row is None:
        raise PilotRuntimeError(f"Unknown pilot run: {run_id}")
    states = _documents(index, run_id, config)
    return PreparedPilotPlan(
        run_id=run_id,
        inventory_run_id=str(row[0]),
        pdf_candidates=int(row[1]),
        pdf_bytes=int(row[2]),
        selected=tuple(state.candidate for state in states),
        reused=reused,
    )


def _latest_inventory_run(config: AppConfig) -> tuple[str, str]:
    """Return the latest inventory identifier and status from the read-only catalogue."""
    import apsw

    database = Path(config.paths.index_database)
    try:
        connection = apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY)
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            latest = next(
                connection.execute(
                    "SELECT run_id, status FROM inventory_run "
                    "ORDER BY started_utc DESC, rowid DESC LIMIT 1"
                ),
                None,
            )
            authoritative_run_id = authoritative_inventory_run_id(connection)
        finally:
            connection.close()
    except (OSError, apsw.Error) as exc:
        raise PilotRuntimeError(
            "The latest inventory run could not be validated before PDF processing"
        ) from exc
    if latest is None:
        raise PilotSafetyError("No inventory run exists for the prepared pilot")
    latest_run_id = str(latest[0])
    latest_status = str(latest[1])
    if latest_status == "completed" and authoritative_run_id != latest_run_id:
        raise PilotSafetyError(
            "The latest completed inventory is not authoritative because it lacks durable "
            "Google Drive synchronization confirmation"
        )
    return latest_run_id, latest_status


def _assert_latest_inventory_matches(config: AppConfig, expected_run_id: str) -> None:
    """Require the prepared inventory snapshot to remain the latest completed run."""

    latest_run_id, latest_status = _latest_inventory_run(config)
    if latest_status != "completed":
        raise PilotSafetyError(
            "The latest inventory run is not completed; resume or replace the inventory "
            "before running the prepared pilot"
        )
    if latest_run_id != expected_run_id:
        raise PilotSafetyError(
            "The latest completed inventory differs from the snapshot bound to this pilot; "
            "prepare a new pilot plan before opening any PDF"
        )


def _inventory_revision_map(
    config: AppConfig,
    expected_run_id: str,
) -> dict[str, tuple[int, int, int]]:
    """Load the complete present/local identity map for one locked inventory snapshot."""

    import apsw

    _assert_latest_inventory_matches(config, expected_run_id)
    database = Path(config.paths.index_database)
    try:
        connection = apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY)
        try:
            connection.execute("PRAGMA query_only=ON")
            connection.execute("PRAGMA trusted_schema=OFF")
            rows = connection.execute(
                """
                SELECT d.document_id, d.size_bytes, d.mtime_ns, d.ctime_ns
                FROM document AS d
                JOIN source_root AS s ON s.root_id=d.root_id
                WHERE s.enabled=1 AND d.state='present' AND d.availability='local'
                ORDER BY d.document_id
                """
            )
            return {str(row[0]): (int(row[1]), int(row[2]), int(row[3])) for row in rows}
        finally:
            connection.close()
    except (OSError, apsw.Error) as exc:
        raise PilotRuntimeError(
            "The completed inventory revisions could not be loaded safely"
        ) from exc


def _reconcile_search_inventory(
    index: SearchIndex,
    config: AppConfig,
    inventory_run_id: str,
) -> None:
    """Fail closed when active search text is no longer confirmed by the catalogue."""

    active = int(next(index.connection.execute("SELECT count(*) FROM document_head"))[0])
    if active == 0:
        return
    index.reconcile_inventory(
        inventory_run_id,
        _inventory_revision_map(config, inventory_run_id),
    )


def validate_search_snapshot(config: AppConfig, index: SearchIndex) -> str:
    """Require searchable heads to be confirmed by the latest completed inventory."""

    latest_run_id, latest_status = _latest_inventory_run(config)
    if latest_status != "completed":
        raise PilotSafetyError(
            "The latest inventory is not completed; local search is disabled until it finishes"
        )
    bound_runs = {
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
    if bound_runs and bound_runs != {latest_run_id}:
        raise PilotSafetyError(
            "The search index is older than the latest completed inventory; "
            "run pilot-plan to reconcile it before searching"
        )
    return latest_run_id


def _select_run(index: SearchIndex, run_id: str | None, resume: bool) -> tuple[str, bool]:
    if run_id is not None:
        _require_opaque_id(run_id, kind="run")
        row = next(
            index.connection.execute("SELECT status FROM pilot_run WHERE run_id=?", (run_id,)),
            None,
        )
        if row is None:
            raise PilotRuntimeError(f"Unknown pilot run: {run_id}")
        return run_id, str(row[0]) != "planned"
    if resume:
        row = next(
            index.connection.execute(
                "SELECT run_id, status FROM pilot_run "
                "ORDER BY created_utc DESC, run_id DESC LIMIT 1"
            ),
            None,
        )
        if row is not None:
            selected = _require_opaque_id(str(row[0]), kind="run")
            return selected, str(row[1]) != "planned"
    else:
        row = next(
            index.connection.execute(
                "SELECT run_id FROM pilot_run WHERE status='planned' "
                "ORDER BY created_utc DESC, run_id DESC LIMIT 1"
            ),
            None,
        )
        if row is not None:
            return _require_opaque_id(str(row[0]), kind="run"), False
    active = next(
        index.connection.execute("SELECT run_id FROM pilot_run WHERE status='running' LIMIT 1"),
        None,
    )
    if active is not None:
        raise PilotRuntimeError("Another pilot run is marked running; resume it first")
    raise LookupError


def _set_run_status(
    index: SearchIndex,
    run_id: str,
    status: RunStatus,
    *,
    error: BaseException | None = None,
) -> None:
    now = _utc_now()
    terminal = status in {"completed", "completed_with_issues", "failed"}
    with _transaction(index.connection):
        index.connection.execute(
            """
            UPDATE pilot_run SET
                status=?,
                started_utc=CASE
                    WHEN ?='running' THEN COALESCE(started_utc, ?) ELSE started_utc
                END,
                finished_utc=CASE WHEN ? THEN ? ELSE NULL END,
                last_error_type=?, last_error_detail=?
            WHERE run_id=?
            """,
            (
                status,
                status,
                now,
                int(terminal),
                now,
                None if error is None else type(error).__name__,
                None if error is None else _safe_detail(error),
                run_id,
            ),
        )


def _status_from_row(row: Sequence[Any]) -> PilotStatus:
    return PilotStatus(
        run_id=str(row[0]),
        inventory_run_id=str(row[1]),
        status=str(row[2]),  # type: ignore[arg-type]
        created_utc=str(row[3]),
        started_utc=None if row[4] is None else str(row[4]),
        finished_utc=None if row[5] is None else str(row[5]),
        documents_total=int(row[6]),
        documents_published=int(row[7]),
        documents_failed=int(row[8]),
        documents_deferred=int(row[9]),
        documents_remaining=int(row[6]) - int(row[7]) - int(row[8]),
        attempts=int(row[10]),
        pages_requested=int(row[11]),
        pages_published=int(row[12]),
        page_failures=int(row[13]),
        selected_bytes=int(row[14]),
        last_error_type=None if row[15] is None else str(row[15]),
        last_error_detail=None if row[16] is None else str(row[16]),
    )


_STATUS_SQL = """
    SELECT r.run_id, r.inventory_run_id, r.status, r.created_utc, r.started_utc,
           r.finished_utc,
           count(d.document_id),
           coalesce(sum(CASE WHEN d.status='published' THEN 1 ELSE 0 END), 0),
           coalesce(sum(CASE WHEN d.status='failed' THEN 1 ELSE 0 END), 0),
           coalesce(sum(CASE WHEN d.last_error_type='DriveSourceDeferred'
                             AND d.status IN ('queued', 'running', 'extracted')
                             THEN 1 ELSE 0 END), 0),
           coalesce(sum(d.attempts), 0),
           coalesce(sum(d.pages_requested), 0),
           coalesce(sum(d.pages_published), 0),
           coalesce(sum(d.page_failures), 0),
           coalesce(sum(d.size_bytes), 0),
           r.last_error_type, r.last_error_detail
    FROM pilot_run AS r
    LEFT JOIN pilot_document AS d ON d.run_id=r.run_id
    WHERE r.run_id=?
    GROUP BY r.run_id
"""


def _get_status_from_index(index: SearchIndex, run_id: str) -> PilotStatus:
    row = next(index.connection.execute(_STATUS_SQL, (run_id,)), None)
    if row is None:
        raise PilotRuntimeError(f"Unknown pilot run: {run_id}")
    return _status_from_row(row)


def get_pilot_status(config: AppConfig, run_id: str | None = None) -> PilotStatus | None:
    """Return the latest (or requested) durable pilot status without mutating SQLite."""
    database = Path(config.paths.search_database)
    if not database.is_file():
        return None
    try:
        with SearchIndex(database, read_only=True) as index:
            tables = {
                str(row[0])
                for row in index.connection.execute(
                    "SELECT name FROM sqlite_schema WHERE type='table' AND name='pilot_run'"
                )
            }
            if "pilot_run" not in tables:
                return None
            selected = run_id
            if selected is None:
                row = next(
                    index.connection.execute(
                        "SELECT run_id FROM pilot_run "
                        "ORDER BY created_utc DESC, run_id DESC LIMIT 1"
                    ),
                    None,
                )
                if row is None:
                    return None
                selected = str(row[0])
            return _get_status_from_index(index, selected)
    except SearchIndexError as exc:
        raise PilotRuntimeError(str(exc)) from exc


def _report(status: PilotStatus, *, resumed: bool) -> PilotRunReport:
    return PilotRunReport(
        run_id=status.run_id,
        inventory_run_id=status.inventory_run_id,
        status=status.status,
        resumed=resumed,
        documents_total=status.documents_total,
        documents_published=status.documents_published,
        documents_failed=status.documents_failed,
        documents_deferred=status.documents_deferred,
        attempts=status.attempts,
        pages_requested=status.pages_requested,
        pages_published=status.pages_published,
        page_failures=status.page_failures,
        selected_bytes=status.selected_bytes,
    )


def _emit_progress(
    index: SearchIndex,
    run_id: str,
    callback: Callable[[PilotProgress], None] | None,
    *,
    current_document_id: str | None = None,
) -> None:
    if callback is None:
        return
    status = _get_status_from_index(index, run_id)
    callback(
        PilotProgress(
            run_id=run_id,
            status=status.status,
            documents_total=status.documents_total,
            documents_published=status.documents_published,
            documents_failed=status.documents_failed,
            documents_deferred=status.documents_deferred,
            documents_remaining=status.documents_remaining,
            attempts=status.attempts,
            pages_published=status.pages_published,
            page_failures=status.page_failures,
            current_document_id=current_document_id,
        )
    )


def _record_attempt_failure(
    index: SearchIndex,
    run_id: str,
    state: _DocumentState,
    error: BaseException,
    *,
    reconstructed_source: str,
    retryable: bool = True,
) -> None:
    terminal = not retryable or state.attempts >= MAX_ATTEMPTS
    with _transaction(index.connection):
        index.connection.execute(
            """
            UPDATE pilot_document SET status=?, active_job_id=NULL,
                   last_error_type=?, last_error_detail=?
            WHERE run_id=? AND document_id=?
            """,
            (
                "failed" if terminal else "queued",
                type(error).__name__,
                _safe_detail(error, source=reconstructed_source),
                run_id,
                state.candidate.document_id,
            ),
        )


def _record_source_deferred(
    index: SearchIndex,
    run_id: str,
    state: _DocumentState,
    error: BaseException,
    *,
    reconstructed_source: str,
    rollback_attempt: bool,
    keep_active_artifact: bool,
) -> None:
    """Persist a Drive wait checkpoint without spending a bounded OCR attempt."""

    attempts = state.attempts - int(rollback_attempt)
    if attempts < 0:
        raise PilotSafetyError("A deferred pilot attempt counter would become negative")
    active_job_id = state.active_job_id if keep_active_artifact else None
    if keep_active_artifact and active_job_id is None:
        raise PilotSafetyError("A deferred complete artefact has no active job identity")
    with _transaction(index.connection):
        index.connection.execute(
            """
            UPDATE pilot_document SET status=?, attempts=?, active_job_id=?,
                   pages_published=0, last_error_type=?, last_error_detail=?
            WHERE run_id=? AND document_id=?
            """,
            (
                "running" if keep_active_artifact else "queued",
                attempts,
                active_job_id,
                DRIVE_DEFERRED_MARKER,
                _safe_detail(error, source=reconstructed_source),
                run_id,
                state.candidate.document_id,
            ),
        )


def _restore_deferred_artifact_attempt(
    index: SearchIndex,
    run_id: str,
    state: _DocumentState,
) -> _DocumentState:
    """Count a retained worker artefact only when it can be safely reused."""

    if state.last_error_type != DRIVE_DEFERRED_MARKER:
        return state
    if state.active_job_id is None:
        raise PilotSafetyError("A deferred artefact checkpoint lost its job identity")
    attempts = state.attempts + 1
    if attempts > MAX_ATTEMPTS:
        raise PilotSafetyError("A deferred artefact exceeds the bounded attempt contract")
    with _transaction(index.connection):
        index.connection.execute(
            """
            UPDATE pilot_document SET attempts=?, last_error_type=NULL,
                   last_error_detail=NULL
            WHERE run_id=? AND document_id=?
            """,
            (attempts, run_id, state.candidate.document_id),
        )
    return _DocumentState(
        ordinal=state.ordinal,
        candidate=state.candidate,
        status=state.status,
        attempts=attempts,
        active_job_id=state.active_job_id,
        last_error_type=None,
    )


def _mark_active_search_version_stale(index: SearchIndex, document_id: str) -> None:
    """Hide any active text after a source-identity failure, including post-commit checks."""

    with _transaction(index.connection):
        index.connection.execute(
            """
            UPDATE document_version SET status='stale'
            WHERE version_pk=(
                SELECT h.active_version_pk
                FROM document_head AS h
                JOIN indexed_document AS d ON d.document_pk=h.document_pk
                WHERE d.document_id=?
            )
            """,
            (document_id,),
        )


def _mark_extracted(
    index: SearchIndex,
    run_id: str,
    state: _DocumentState,
    parsed: _ParsedArtifact,
) -> None:
    with _transaction(index.connection):
        index.connection.execute(
            "DELETE FROM pilot_page_failure WHERE run_id=? AND document_id=? AND attempt=?",
            (run_id, state.candidate.document_id, state.attempts),
        )
        for page_index, error_type, error_detail in parsed.failures:
            index.connection.execute(
                """
                INSERT INTO pilot_page_failure(
                    run_id, document_id, attempt, page_index, error_type, error_detail
                ) VALUES(?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    state.candidate.document_id,
                    state.attempts,
                    page_index,
                    error_type,
                    error_detail,
                ),
            )
        index.connection.execute(
            """
            UPDATE pilot_document SET status='extracted', page_count=?, pages_requested=?,
                   page_failures=?, language_profile=?, last_error_type=NULL,
                   last_error_detail=NULL
            WHERE run_id=? AND document_id=?
            """,
            (
                parsed.page_count,
                parsed.pages_requested,
                parsed.pages_failed,
                parsed.language_profile,
                run_id,
                state.candidate.document_id,
            ),
        )


def _publish(
    index: SearchIndex,
    config: AppConfig,
    run_id: str,
    state: _DocumentState,
    parsed: _ParsedArtifact,
    *,
    source_sha256: str,
) -> None:
    _assert_resources(config, stage="publication")
    if parsed.status == "failed" or not parsed.pages:
        with _transaction(index.connection):
            index.connection.execute(
                """
                UPDATE pilot_document SET status='failed', pages_published=0,
                       last_error_type='PageExtractionFailure',
                       last_error_detail='No pilot page could be extracted'
                WHERE run_id=? AND document_id=?
                """,
                (run_id, state.candidate.document_id),
            )
        return
    inventory_row = next(
        index.connection.execute(
            "SELECT inventory_run_id FROM pilot_run WHERE run_id=?",
            (run_id,),
        ),
        None,
    )
    if inventory_row is None:
        raise PilotSafetyError("Pilot run lost its bound inventory snapshot")
    inventory_run_id = str(inventory_row[0])
    version_id = f"{PILOT_PIPELINE_VERSION}:{run_id}:{state.candidate.document_id}"
    if not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise PilotSafetyError("Stable source SHA-256 is absent before publication")
    if parsed.source_sha256 != source_sha256:
        raise PilotSafetyError("Stable source SHA-256 differs from the worker artefact")
    try:
        index.index_document(
            document_id=state.candidate.document_id,
            root_code=state.candidate.root_code,
            relative_path=state.candidate.relative_raw,
            source_size_bytes=state.candidate.size_bytes,
            source_mtime_ns=state.candidate.mtime_ns,
            source_ctime_ns=state.candidate.ctime_ns,
            source_sha256=source_sha256,
            inventory_run_id=inventory_run_id,
            version_id=version_id,
            pages=parsed.pages,
            source_page_count=parsed.page_count,
            pipeline_version=PILOT_PIPELINE_VERSION,
            status="pilot_sample",
            chunk_characters=config.pilot.chunk_characters,
            chunk_overlap=config.pilot.chunk_overlap,
        )
    except SearchQualityRegressionError as exc:
        with _transaction(index.connection):
            index.connection.execute(
                """
                UPDATE pilot_document SET status='failed', pages_published=0,
                       last_error_type=?, last_error_detail=?
                WHERE run_id=? AND document_id=?
                """,
                (
                    type(exc).__name__,
                    _safe_detail(exc),
                    run_id,
                    state.candidate.document_id,
                ),
            )
        return
    with _transaction(index.connection):
        index.connection.execute(
            """
            UPDATE pilot_document SET status='published', pages_published=?,
                   last_error_type=NULL, last_error_detail=NULL
            WHERE run_id=? AND document_id=?
            """,
            (len(parsed.pages), run_id, state.candidate.document_id),
        )


def _validate_report(
    report: Mapping[str, Any],
    *,
    job_id: str,
    candidate: PilotCandidate,
    artifact_path: Path,
) -> None:
    if report.get("job_id") != job_id or report.get("document_id") != candidate.document_id:
        raise PilotSafetyError("Worker report identity is invalid")
    if report.get("schema_version") != ocr_worker.JSONL_SCHEMA_VERSION:
        raise PilotSafetyError("Worker report schema version is invalid")
    if report.get("status") not in {"completed", "partial", "failed"}:
        raise PilotSafetyError("Worker report status is invalid")
    recorded = report.get("artifact_path")
    if not isinstance(recorded, str) or not _same_windows_path(recorded, str(artifact_path)):
        raise PilotSafetyError("Worker report points to an unexpected artefact")
    source_sha256 = report.get("source_sha256")
    if not isinstance(source_sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", source_sha256):
        raise PilotSafetyError("Worker report source SHA-256 is missing or invalid")


def _reported_worker_failure(
    report_path: Path,
    *,
    job_id: str,
    candidate: PilotCandidate,
) -> _ReportedWorkerFailure | None:
    """Read the bounded top-level failure report emitted before any JSONL publication."""

    if not report_path.is_file():
        return None
    report = _read_json_object(report_path, MAX_REPORT_BYTES)
    if "artifact_path" in report:
        return None
    if report.get("job_id") != job_id or report.get("document_id") != candidate.document_id:
        raise PilotSafetyError("Worker failure report identity is invalid")
    if report.get("status") != "failed":
        raise PilotSafetyError("Worker failure report status is invalid")
    error_type = report.get("error_type")
    error_detail = report.get("error_detail")
    if (
        not isinstance(error_type, str)
        or not error_type
        or len(error_type) > 128
        or not isinstance(error_detail, str)
        or "\x00" in error_detail
    ):
        raise PilotSafetyError("Worker failure report detail is invalid")
    return _ReportedWorkerFailure(
        error_type=error_type,
        error_detail=error_detail[:MAX_ERROR_CHARACTERS],
    )


def _reported_worker_failure_is_transient(
    failure: _ReportedWorkerFailure,
    *,
    source: str,
) -> bool:
    del source
    return failure.error_type in _TRANSIENT_WORKER_ERROR_TYPES


def _reported_deferred_error(
    failure: _ReportedWorkerFailure,
    *,
    source: str,
) -> PilotSourceDeferredError:
    detail = _safe_detail(failure.error_detail, source=source)
    if failure.error_type == "SourceChangedError":
        return PilotSourceChangedDeferredError(
            "Source revision changed while Google Drive was synchronizing; wait for Drive, "
            f"then complete a new inventory: {detail}"
        )
    return PilotSourceDeferredError(
        "Source temporarily unavailable while Google Drive is synchronizing: "
        f"{failure.error_type}: {detail}"
    )


def _process_document(
    index: SearchIndex,
    config: AppConfig,
    run_id: str,
    state: _DocumentState,
) -> Literal["processed", "deferred"]:
    candidate = state.candidate
    reconstructed = source_path(config, candidate)
    artifacts = _artifact_directory(config, run_id)
    controls = _control_directory(config, run_id)

    # A hard crash may leave a complete atomically-published artefact behind.  Reuse it
    # before spending the second and final attempt.
    if state.active_job_id and state.status in {"running", "extracted"}:
        existing = artifacts / f"{state.active_job_id}.jsonl"
        if existing.is_file():
            recovery_state = _restore_deferred_artifact_attempt(index, run_id, state)
            try:
                try:
                    with _locked_current_source(
                        config=config,
                        candidate=candidate,
                        job_id=recovery_state.active_job_id or "",
                        reconstructed_source=reconstructed,
                        artifact_directory=artifacts,
                    ) as held_source:
                        source_sha256 = held_source.sha256()
                        parsed = _parse_artifact(
                            existing,
                            config=config,
                            candidate=candidate,
                            job_id=recovery_state.active_job_id or "",
                            expected_source=reconstructed,
                        )
                        if parsed.source_sha256 != source_sha256:
                            raise PilotSafetyError(
                                "Recovered artefact source SHA-256 differs from the locked source"
                            )
                        if recovery_state.status != "extracted":
                            _mark_extracted(index, run_id, recovery_state, parsed)
                        _publish(
                            index,
                            config,
                            run_id,
                            recovery_state,
                            parsed,
                            source_sha256=source_sha256,
                        )
                except PilotResourceError:
                    raise
                except PilotSourceDeferredError as exc:
                    if isinstance(exc, PilotSourceChangedDeferredError):
                        _mark_active_search_version_stale(
                            index,
                            recovery_state.candidate.document_id,
                        )
                    _record_source_deferred(
                        index,
                        run_id,
                        recovery_state,
                        exc,
                        reconstructed_source=reconstructed,
                        rollback_attempt=True,
                        keep_active_artifact=True,
                    )
                    _cleanup_partial_artifact(artifacts, recovery_state.active_job_id or "")
                    return "deferred"
                except PilotSourceRevisionError as exc:
                    _mark_active_search_version_stale(
                        index,
                        recovery_state.candidate.document_id,
                    )
                    _record_attempt_failure(
                        index,
                        run_id,
                        recovery_state,
                        exc,
                        reconstructed_source=reconstructed,
                        retryable=False,
                    )
                    return "processed"
                except (OSError, ValueError, json.JSONDecodeError, PilotRuntimeError) as exc:
                    _record_attempt_failure(
                        index,
                        run_id,
                        recovery_state,
                        exc,
                        reconstructed_source=reconstructed,
                    )
                    return "processed"
            finally:
                _cleanup_control_files(controls, state.active_job_id)
            return "processed"
        _cleanup_control_files(controls, state.active_job_id)
        _cleanup_partial_artifact(artifacts, state.active_job_id)
        if state.status == "extracted":
            missing = PilotSafetyError("Extracted pilot state has no complete opaque artefact")
            _record_attempt_failure(
                index,
                run_id,
                state,
                missing,
                reconstructed_source=reconstructed,
            )
            return "processed"

    try:
        _preflight_source(
            config,
            candidate,
            reconstructed_source=reconstructed,
            artifact_directory=artifacts,
        )
    except PilotSourceDeferredError as exc:
        if isinstance(exc, PilotSourceChangedDeferredError):
            _mark_active_search_version_stale(index, candidate.document_id)
        _record_source_deferred(
            index,
            run_id,
            state,
            exc,
            reconstructed_source=reconstructed,
            rollback_attempt=False,
            keep_active_artifact=False,
        )
        return "deferred"
    except PilotSourceRevisionError as exc:
        _mark_active_search_version_stale(index, candidate.document_id)
        _record_attempt_failure(
            index,
            run_id,
            state,
            exc,
            reconstructed_source=reconstructed,
            retryable=False,
        )
        return "processed"

    if state.attempts >= MAX_ATTEMPTS:
        with _transaction(index.connection):
            index.connection.execute(
                "UPDATE pilot_document SET status='failed' WHERE run_id=? AND document_id=?",
                (run_id, candidate.document_id),
            )
        return "processed"

    _assert_resources(config, stage="dispatch")
    job_id = _new_identifier("job")
    attempt = state.attempts + 1
    job_path = controls / f"{job_id}.job.json"
    report_path = controls / f"{job_id}.report.json"
    artifact_path = artifacts / f"{job_id}.jsonl"
    with _transaction(index.connection):
        index.connection.execute(
            """
            UPDATE pilot_document SET status='running', attempts=?, active_job_id=?,
                   last_error_type=NULL, last_error_detail=NULL
            WHERE run_id=? AND document_id=?
            """,
            (attempt, job_id, run_id, candidate.document_id),
        )
    current = _DocumentState(
        ordinal=state.ordinal,
        candidate=candidate,
        status="running",
        attempts=attempt,
        active_job_id=job_id,
        last_error_type=None,
    )
    _atomic_json(
        job_path,
        _job_payload(
            config,
            candidate,
            job_id=job_id,
            reconstructed_source=reconstructed,
            artifact_directory=artifacts,
        ),
    )
    try:
        result = _invoke_worker(config, job_path=job_path, report_path=report_path)
        if result.timed_out:
            raise PilotRuntimeError("Bounded OCR worker timed out")
        if result.stdout_truncated or result.stderr_truncated:
            raise PilotSafetyError("Bounded OCR worker console output was truncated")
        top_level_failure = (
            _reported_worker_failure(
                report_path,
                job_id=job_id,
                candidate=candidate,
            )
            if result.returncode != 0
            else None
        )
        if top_level_failure is not None and _reported_worker_failure_is_transient(
            top_level_failure,
            source=reconstructed,
        ):
            deferred_error = _reported_deferred_error(
                top_level_failure,
                source=reconstructed,
            )
            if isinstance(deferred_error, PilotSourceChangedDeferredError):
                _mark_active_search_version_stale(index, candidate.document_id)
            _record_source_deferred(
                index,
                run_id,
                current,
                deferred_error,
                reconstructed_source=reconstructed,
                rollback_attempt=True,
                keep_active_artifact=False,
            )
            _cleanup_partial_artifact(artifacts, job_id)
            return "deferred"
        if result.returncode != 0 and not (report_path.is_file() and artifact_path.is_file()):
            detail = result.stderr_text() or result.stdout_text()
            raise PilotRuntimeError(
                f"Bounded OCR worker exited with code {result.returncode}: {detail}"
            )
        report = _read_json_object(report_path, MAX_REPORT_BYTES)
        _validate_report(
            report,
            job_id=job_id,
            candidate=candidate,
            artifact_path=artifact_path,
        )
        with _locked_current_source(
            config=config,
            candidate=candidate,
            job_id=job_id,
            reconstructed_source=reconstructed,
            artifact_directory=artifacts,
        ) as held_source:
            source_sha256 = held_source.sha256()
            parsed = _parse_artifact(
                artifact_path,
                config=config,
                candidate=candidate,
                job_id=job_id,
                expected_source=reconstructed,
            )
            if parsed.source_sha256 != source_sha256:
                raise PilotSafetyError(
                    "Worker artefact source SHA-256 differs from the locked source"
                )
            if report.get("source_sha256") != source_sha256:
                raise PilotSafetyError(
                    "Worker report source SHA-256 differs from the locked source"
                )
            report_counters = {
                "page_count": parsed.page_count,
                "pages_requested": parsed.pages_requested,
                "pages_completed": parsed.pages_completed,
                "pages_failed": parsed.pages_failed,
            }
            if report.get("status") != parsed.status or any(
                report.get(field) != expected for field, expected in report_counters.items()
            ):
                raise PilotSafetyError("Worker report and document artefact are inconsistent")
            expected_return_code = 1 if parsed.status == "failed" else 0
            if result.returncode != expected_return_code:
                raise PilotSafetyError(
                    "Worker exit code is inconsistent with its complete document artefact"
                )
            _mark_extracted(index, run_id, current, parsed)
            _publish(
                index,
                config,
                run_id,
                current,
                parsed,
                source_sha256=source_sha256,
            )
    except (KeyboardInterrupt, SystemExit):
        raise
    except PilotResourceError:
        # A completed artefact remains resumable in 'extracted' state.
        raise
    except PilotSourceDeferredError as exc:
        if isinstance(exc, PilotSourceChangedDeferredError):
            _mark_active_search_version_stale(index, candidate.document_id)
        keep_active_artifact = False
        try:
            artifact_info = os.lstat(artifact_path)
            keep_active_artifact = stat.S_ISREG(artifact_info.st_mode) and not _is_reparse(
                artifact_info
            )
        except OSError:
            pass
        _record_source_deferred(
            index,
            run_id,
            current,
            exc,
            reconstructed_source=reconstructed,
            rollback_attempt=True,
            keep_active_artifact=keep_active_artifact,
        )
        _cleanup_partial_artifact(artifacts, job_id)
        return "deferred"
    except PilotSourceRevisionError as exc:
        _mark_active_search_version_stale(index, candidate.document_id)
        _record_attempt_failure(
            index,
            run_id,
            current,
            exc,
            reconstructed_source=reconstructed,
            retryable=False,
        )
    except (
        OSError,
        ValueError,
        json.JSONDecodeError,
        ProcessControlError,
        PilotRuntimeError,
    ) as exc:
        _record_attempt_failure(
            index,
            run_id,
            current,
            exc,
            reconstructed_source=reconstructed,
        )
    finally:
        _cleanup_control_files(controls, job_id)
    return "processed"


def _run_pilot_locked(
    config: AppConfig,
    *,
    run_id: str | None = None,
    resume: bool = True,
    progress: Callable[[PilotProgress], None] | None = None,
) -> PilotRunReport:
    try:
        with SearchIndex(config.paths.search_database) as index:
            _initialize_state(index)
            try:
                selected_run, resumed = _select_run(index, run_id, resume)
            except LookupError as exc:
                raise PilotRuntimeError(
                    "No prepared pilot plan exists; run pilot-plan before pilot-run"
                ) from exc
            _verify_run_contract(index, config, selected_run)
            initial = _get_status_from_index(index, selected_run)
            _assert_latest_inventory_matches(config, initial.inventory_run_id)
            if initial.status in {"completed", "completed_with_issues", "failed"}:
                return _report(initial, resumed=True)

            _reconcile_search_inventory(index, config, initial.inventory_run_id)
            _set_run_status(index, selected_run, "running")
            _emit_progress(index, selected_run, progress)
            deferred_document_ids: set[str] = set()
            try:
                while True:
                    states = _documents(index, selected_run, config)
                    pending = [
                        state
                        for state in states
                        if state.status in {"queued", "running", "extracted"}
                        and state.candidate.document_id not in deferred_document_ids
                    ]
                    if not pending:
                        break
                    state = pending[0]
                    outcome = _process_document(index, config, selected_run, state)
                    if outcome == "deferred":
                        deferred_document_ids.add(state.candidate.document_id)
                    _emit_progress(
                        index,
                        selected_run,
                        progress,
                        current_document_id=state.candidate.document_id,
                    )
            except (KeyboardInterrupt, SystemExit):
                _set_run_status(
                    index,
                    selected_run,
                    "interrupted",
                    error=KeyboardInterrupt("Pilot interrupted by user"),
                )
                _emit_progress(index, selected_run, progress)
                raise
            except PilotResourceError as exc:
                _set_run_status(index, selected_run, "interrupted", error=exc)
                _emit_progress(index, selected_run, progress)
                raise
            except SearchIndexError as exc:
                # Atomic publication can be retried from the retained extracted JSONL.
                _set_run_status(index, selected_run, "interrupted", error=exc)
                _emit_progress(index, selected_run, progress)
                raise
            except BaseException as exc:
                _set_run_status(index, selected_run, "failed", error=exc)
                _emit_progress(index, selected_run, progress)
                raise

            if deferred_document_ids:
                waiting = PilotSourceDeferredError(
                    f"{len(deferred_document_ids)} source document(s) remain deferred while "
                    "Google Drive is synchronizing; rerun the same pilot to resume"
                )
                _set_run_status(index, selected_run, "interrupted", error=waiting)
                interrupted = _get_status_from_index(index, selected_run)
                _emit_progress(index, selected_run, progress)
                return _report(interrupted, resumed=resumed)

            status = _get_status_from_index(index, selected_run)
            final_status: RunStatus = (
                "completed"
                if status.documents_failed == 0 and status.page_failures == 0
                else "completed_with_issues"
            )
            _set_run_status(index, selected_run, final_status)
            final = _get_status_from_index(index, selected_run)
            _emit_progress(index, selected_run, progress)
            return _report(final, resumed=resumed)
    except (PilotError, SearchIndexError) as exc:
        raise PilotRuntimeError(str(exc)) from exc


@contextmanager
def _pilot_process_locks(config: AppConfig) -> Iterator[None]:
    inventory_database = Path(config.paths.index_database)
    pilot_search_lock = _search_process_lock_path(config.paths.search_database)
    if os.name == "nt":
        validate_managed_inventory_paths(
            inventory_database,
            Path(config.paths.state_directory),
        )
        validate_search_database_path(config.paths.search_database)
    with ExitStack() as locks:
        locks.enter_context(InventoryProcessLock(inventory_lock_path(inventory_database)))
        locks.enter_context(InventoryProcessLock(pilot_search_lock))
        if os.name == "nt":
            validate_managed_inventory_paths(
                inventory_database,
                Path(config.paths.state_directory),
            )
            validate_search_database_path(config.paths.search_database)
        yield


def _is_exclusive_drive_wait(index: SearchIndex, run_id: str) -> bool:
    """Recognize an old resumable run whose only pending work is Drive-deferred."""

    row = next(
        index.connection.execute(
            "SELECT status, last_error_type FROM pilot_run WHERE run_id=?",
            (run_id,),
        ),
        None,
    )
    if row is None or tuple(map(str, row)) != (
        "interrupted",
        PilotSourceDeferredError.__name__,
    ):
        return False
    unresolved, deferred = next(
        index.connection.execute(
            """
            SELECT
                sum(CASE WHEN status IN ('queued', 'running', 'extracted')
                         THEN 1 ELSE 0 END),
                sum(CASE WHEN status IN ('queued', 'running', 'extracted')
                              AND last_error_type=? THEN 1 ELSE 0 END)
            FROM pilot_document WHERE run_id=?
            """,
            (DRIVE_DEFERRED_MARKER, run_id),
        )
    )
    return int(unresolved or 0) > 0 and int(unresolved or 0) == int(deferred or 0)


def _prepare_pilot_locked(config: AppConfig) -> PreparedPilotPlan:
    try:
        with SearchIndex(config.paths.search_database) as index:
            _initialize_state(index)
            plan = build_pilot_plan(config, hold_inventory_lock=False)
            _reconcile_search_inventory(index, config, plan.inventory_run_id)
            active_rows = list(
                index.connection.execute(
                    "SELECT run_id, inventory_run_id, status FROM pilot_run "
                    "WHERE status IN ('running', 'interrupted') "
                    "ORDER BY created_utc, run_id"
                )
            )
            for active_run_id, active_inventory_run_id, active_status in active_rows:
                active_run_id = _require_opaque_id(str(active_run_id), kind="run")
                if str(active_status) == "running" or not _is_exclusive_drive_wait(
                    index, active_run_id
                ):
                    raise PilotRuntimeError(
                        "A pilot run is active or interrupted; resume it before preparing another"
                    )
                if str(active_inventory_run_id) == plan.inventory_run_id:
                    raise PilotRuntimeError(
                        "The interrupted pilot is waiting only on Google Drive for this same "
                        "inventory; resume it instead of preparing a duplicate"
                    )
            planned_rows = list(
                index.connection.execute(
                    "SELECT run_id FROM pilot_run WHERE status='planned' "
                    "ORDER BY created_utc DESC, run_id DESC"
                )
            )
            if len(planned_rows) > 1:
                raise PilotSafetyError("Multiple prepared pilot plans exist")
            if planned_rows:
                prepared = _prepared_plan_from_index(
                    index,
                    config,
                    _require_opaque_id(str(planned_rows[0][0]), kind="run"),
                    reused=True,
                )
                if (
                    prepared.inventory_run_id != plan.inventory_run_id
                    or prepared.pdf_candidates != plan.pdf_candidates
                    or prepared.pdf_bytes != plan.pdf_bytes
                    or prepared.selected != plan.selected
                ):
                    raise PilotSafetyError(
                        "The prepared plan differs from the latest completed inventory; "
                        "it must not be silently replaced"
                    )
                return prepared
            run_id = _create_run(index, config, plan=plan)
            return _prepared_plan_from_index(index, config, run_id, reused=False)
    except (PilotError, SearchIndexError) as exc:
        raise PilotRuntimeError(str(exc)) from exc


def prepare_pilot(config: AppConfig) -> PreparedPilotPlan:
    """Persist and return the exact metadata-only plan that ``run_pilot`` will execute."""
    _validate_limits(config)
    try:
        with _pilot_process_locks(config):
            return _prepare_pilot_locked(config)
    except InventoryAlreadyRunningError as exc:
        raise PilotRuntimeError(
            "Inventory or pilot state is locked by another process; retry after it finishes"
        ) from exc


def run_pilot(
    config: AppConfig,
    *,
    run_id: str | None = None,
    resume: bool = True,
    progress: Callable[[PilotProgress], None] | None = None,
) -> PilotRunReport:
    """Explicitly run or resume the bounded 12-document/144-page extraction pilot.

    Calling this function is the opt-in boundary: importing the module, asking for
    status, and using search never opens a corpus source.  The inventory lock prevents
    metadata revisions while source identities are in use; the distinct search lock
    permits exactly one pilot coordinator.  Both are held until every worker has been
    reaped and the database has closed.  ``resume=True`` is idempotent for a completed
    latest run.  A new run must first be durably prepared with :func:`prepare_pilot`.
    """
    _validate_limits(config)
    try:
        with _pilot_process_locks(config):
            return _run_pilot_locked(
                config,
                run_id=run_id,
                resume=resume,
                progress=progress,
            )
    except InventoryAlreadyRunningError as exc:
        raise PilotRuntimeError(
            "Inventory or pilot state is locked by another process; retry after it finishes"
        ) from exc


__all__ = [
    "DRIVE_DEFERRED_MARKER",
    "MAX_ATTEMPTS",
    "MAX_PAGES_PER_DOCUMENT",
    "MAX_PILOT_DOCUMENTS",
    "MAX_PILOT_PAGES",
    "PILOT_PIPELINE_VERSION",
    "PilotProgress",
    "PilotResourceError",
    "PilotRunReport",
    "PilotRuntimeError",
    "PilotSafetyError",
    "PilotSourceChangedDeferredError",
    "PilotSourceDeferredError",
    "PilotStatus",
    "PreparedPilotPlan",
    "get_pilot_status",
    "prepare_pilot",
    "run_pilot",
    "validate_search_snapshot",
]
