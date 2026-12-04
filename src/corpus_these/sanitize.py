"""Explicitly remove reconstructible corpus data after a boundary-policy change.

This module never receives or opens a corpus source path.  It operates only on fixed managed
targets below ``D:\\TheseIA``: the inventory database, the search database, their exact
SQLite sidecars, the contents of the dedicated OCR store, and two exact pilot scratch
subdirectories.  The source PDFs below ``D:\\GoogleDrive`` are consequently outside both
the API and its deletion plan.

Unlinking removes derived text from the active application state, including SQLite free
pages and WAL files.  It deliberately makes no forensic-erasure claim for SSD media.
"""

from __future__ import annotations

import ntpath
import os
import stat
from contextlib import ExitStack
from dataclasses import asdict, dataclass
from pathlib import Path

from corpus_these.config import APPROVED_MANAGED_PATHS
from corpus_these.inventory import (
    InventoryAlreadyRunningError,
    InventoryProcessLock,
    inventory_lock_path,
    sqlite_sidecar_paths,
    validate_managed_inventory_paths,
)
from corpus_these.search_index import (
    SEARCH_SCHEMA_VERSION,
    SearchIndex,
    search_lock_path,
    search_sidecar_paths,
    validate_search_database_path,
)

FILE_ATTRIBUTE_DIRECTORY = 0x10
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
MAX_DERIVED_ENTRIES = 200_000


class SanitizationError(RuntimeError):
    """Base error for a derived-data sanitization failure."""


class SanitizationSafetyError(SanitizationError):
    """Raised before deletion when a managed target violates a safety invariant."""


class SanitizationBusyError(SanitizationError):
    """Raised when inventory or pilot/search state is in use by another process."""


@dataclass(frozen=True, slots=True)
class DerivedDataSanitizationReport:
    """Bounded audit summary; it intentionally contains no corpus source path."""

    search_schema_version: int
    search_files_removed: int
    inventory_files_removed: int
    ocr_files_removed: int
    ocr_directories_removed: int
    temporary_files_removed: int
    temporary_directories_removed: int
    bytes_removed: int
    search_database_recreated: bool
    inventory_rebuild_required: bool
    source_files_touched: int = 0

    def as_dict(self) -> dict[str, int | bool]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class _TreeDeletionPlan:
    files: tuple[Path, ...]
    directories: tuple[Path, ...]


def _running_on_windows() -> bool:
    return os.name == "nt"


def _is_reparse(info: os.stat_result) -> bool:
    attributes = int(getattr(info, "st_file_attributes", 0))
    return bool(attributes & FILE_ATTRIBUTE_REPARSE_POINT) or stat.S_ISLNK(info.st_mode)


def _is_directory(info: os.stat_result) -> bool:
    attributes = int(getattr(info, "st_file_attributes", 0))
    return stat.S_ISDIR(info.st_mode) or bool(attributes & FILE_ATTRIBUTE_DIRECTORY)


def _exact_windows_managed_path(value: str | Path, field: str) -> None:
    raw = os.fspath(value)
    expected = APPROVED_MANAGED_PATHS[field]
    if (
        not isinstance(raw, str)
        or raw.startswith(("\\\\?\\", "\\\\.\\"))
        or ntpath.normcase(ntpath.normpath(raw)) != ntpath.normcase(ntpath.normpath(expected))
    ):
        raise SanitizationSafetyError(f"{field} must be the exact managed path {expected!r}")


def _assert_directory_chain(path: Path) -> None:
    absolute = Path(os.path.abspath(os.fspath(path)))
    for component in reversed((absolute, *absolute.parents)):
        try:
            info = os.lstat(component)
        except FileNotFoundError as exc:
            raise SanitizationSafetyError(
                f"Required managed directory is missing: {component}"
            ) from exc
        if _is_reparse(info):
            raise SanitizationSafetyError(f"Reparse point forbidden in managed path: {component}")
        if not _is_directory(info):
            raise SanitizationSafetyError(f"Managed path component is not a directory: {component}")


def _validate_regular_or_missing(path: Path) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if _is_reparse(info):
        raise SanitizationSafetyError(f"Managed derived file is a reparse point: {path}")
    if not stat.S_ISREG(info.st_mode):
        raise SanitizationSafetyError(f"Managed derived file is not regular: {path}")


def _portable_search_lock_path(database: Path) -> Path:
    if _running_on_windows():
        return Path(search_lock_path(database))
    return database.with_name(f"{database.name}.search.lock")


def _database_targets(database: Path, *, search: bool) -> tuple[Path, ...]:
    if search and _running_on_windows():
        sidecars = tuple(Path(item) for item in search_sidecar_paths(database))
    elif search:
        sidecars = tuple(Path(f"{database}{suffix}") for suffix in ("-wal", "-shm", "-journal"))
    else:
        sidecars = sqlite_sidecar_paths(database)
    return (database, *sidecars)


def _validate_managed_targets(
    inventory_database: Path,
    search_database: Path,
    ocr_store: Path,
    temp_directory: Path,
    state_directory: Path,
) -> None:
    if _running_on_windows():
        _exact_windows_managed_path(inventory_database, "index_database")
        _exact_windows_managed_path(search_database, "search_database")
        _exact_windows_managed_path(ocr_store, "ocr_store")
        _exact_windows_managed_path(temp_directory, "temp_directory")
        _exact_windows_managed_path(state_directory, "state_directory")
        try:
            validate_managed_inventory_paths(inventory_database, state_directory)
            validate_search_database_path(search_database)
        except RuntimeError as exc:
            raise SanitizationSafetyError(str(exc)) from exc
    else:
        # Production is Windows.  This branch preserves the same no-link/no-broad-target
        # invariants for isolated POSIX tests without pretending that POSIX paths are the
        # approved deployment paths.
        for value in (
            inventory_database,
            search_database,
            ocr_store,
            temp_directory,
            state_directory,
        ):
            if not value.is_absolute():
                raise SanitizationSafetyError("Managed test paths must be absolute")
        if (
            inventory_database.name != "corpus.sqlite3"
            or search_database.name != "search.sqlite3"
            or ocr_store.name != "ocr-store"
            or temp_directory.name != "temp"
            or state_directory.name != "state"
            or len(ocr_store.parts) < 3
        ):
            raise SanitizationSafetyError("Managed test targets are too broad or misnamed")
        if inventory_database == search_database:
            raise SanitizationSafetyError("Inventory and search databases must be distinct")
        try:
            search_inside_ocr = os.path.commonpath((search_database, ocr_store)) == os.fspath(
                ocr_store
            )
            inventory_inside_ocr = os.path.commonpath((inventory_database, ocr_store)) == os.fspath(
                ocr_store
            )
        except ValueError:
            search_inside_ocr = inventory_inside_ocr = False
        if search_inside_ocr or inventory_inside_ocr:
            raise SanitizationSafetyError("Database targets cannot be inside the OCR store")
        _assert_directory_chain(inventory_database.parent)
        _assert_directory_chain(search_database.parent)
        _assert_directory_chain(state_directory)

    _assert_directory_chain(ocr_store)
    _assert_directory_chain(temp_directory)
    for target in (
        *_database_targets(search_database, search=True),
        _portable_search_lock_path(search_database),
        *_database_targets(inventory_database, search=False),
        inventory_lock_path(inventory_database),
    ):
        _validate_regular_or_missing(target)


def _plan_tree_deletion(
    root: Path, *, preserve_root: bool, missing_allowed: bool = False
) -> _TreeDeletionPlan:
    """Preflight every entry without following a link, then return a bounded plan."""

    try:
        root_info = os.lstat(root)
    except FileNotFoundError:
        if missing_allowed:
            return _TreeDeletionPlan((), ())
        raise SanitizationSafetyError(f"Required managed directory is missing: {root}") from None
    if _is_reparse(root_info) or not _is_directory(root_info):
        raise SanitizationSafetyError(f"Managed derived tree is not a regular directory: {root}")
    _assert_directory_chain(root)
    files: list[Path] = []
    directories: list[Path] = []
    pending = [root]
    entries = 0
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as scanner:
                children = list(scanner)
        except OSError as exc:
            raise SanitizationSafetyError(
                f"Cannot enumerate managed OCR directory: {directory}"
            ) from exc
        for child in children:
            entries += 1
            if entries > MAX_DERIVED_ENTRIES:
                raise SanitizationSafetyError(
                    f"Derived tree exceeds the {MAX_DERIVED_ENTRIES}-entry sanitization bound"
                )
            child_path = Path(child.path)
            try:
                info = os.lstat(child_path)
            except OSError as exc:
                raise SanitizationSafetyError(
                    f"Cannot inspect managed OCR entry: {child_path}"
                ) from exc
            if _is_reparse(info):
                raise SanitizationSafetyError(
                    f"Reparse point forbidden in managed derived tree: {child_path}"
                )
            if _is_directory(info):
                directories.append(child_path)
                pending.append(child_path)
            elif stat.S_ISREG(info.st_mode):
                files.append(child_path)
            else:
                raise SanitizationSafetyError(
                    f"Unsupported entry type in managed derived tree: {child_path}"
                )
    if not preserve_root:
        directories.append(root)
    # Children must be removed before parents.
    directories.sort(key=lambda item: len(item.parts), reverse=True)
    return _TreeDeletionPlan(tuple(files), tuple(directories))


def _unlink_regular_files(paths: tuple[Path, ...]) -> tuple[int, int]:
    removed = 0
    removed_bytes = 0
    for path in paths:
        try:
            info = os.lstat(path)
        except FileNotFoundError:
            continue
        if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise SanitizationSafetyError(
                f"Managed derived file changed type before deletion: {path}"
            )
        size = int(info.st_size)
        try:
            path.unlink()
        except OSError as exc:
            raise SanitizationError(f"Could not remove managed derived file: {path}") from exc
        removed += 1
        removed_bytes += size
    return removed, removed_bytes


def _apply_tree_deletion(plan: _TreeDeletionPlan) -> tuple[int, int, int]:
    files_removed, bytes_removed = _unlink_regular_files(plan.files)
    directories_removed = 0
    for directory in plan.directories:
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            continue
        if _is_reparse(info) or not _is_directory(info):
            raise SanitizationSafetyError(
                f"Managed OCR directory changed type before deletion: {directory}"
            )
        try:
            directory.rmdir()
        except OSError as exc:
            raise SanitizationError(f"Could not remove managed OCR directory: {directory}") from exc
        directories_removed += 1
    return files_removed, directories_removed, bytes_removed


def sanitize_derived_corpus_data(
    inventory_database: str | Path,
    search_database: str | Path,
    ocr_store: str | Path,
    temp_directory: str | Path,
    state_directory: str | Path,
) -> DerivedDataSanitizationReport:
    """Purge all local inventory/search/OCR derivatives and create an empty search DB.

    The operation acquires the same inventory-then-search locks as the pilot coordinator.
    It accepts no source-root argument and leaves the inventory database absent so a new
    two-root inventory is mandatory.  Repeating the operation is safe and produces the same
    empty application state.
    """

    inventory_path = Path(inventory_database)
    search_path = Path(search_database)
    ocr_path = Path(ocr_store)
    temp_path = Path(temp_directory)
    state_path = Path(state_directory)
    _validate_managed_targets(inventory_path, search_path, ocr_path, temp_path, state_path)

    try:
        with ExitStack() as locks:
            locks.enter_context(InventoryProcessLock(inventory_lock_path(inventory_path)))
            locks.enter_context(InventoryProcessLock(_portable_search_lock_path(search_path)))
            # Revalidate after lock-file opens and immediately before constructing the
            # deletion plan.  The held lock files are validated but never deleted.
            _validate_managed_targets(inventory_path, search_path, ocr_path, temp_path, state_path)
            ocr_plan = _plan_tree_deletion(ocr_path, preserve_root=True)
            temporary_plans = tuple(
                _plan_tree_deletion(
                    temp_path / child_name,
                    preserve_root=False,
                    missing_allowed=True,
                )
                for child_name in ("pilot-control", "corpus-these-ocr-worker")
            )
            search_targets = _database_targets(search_path, search=True)
            inventory_targets = _database_targets(inventory_path, search=False)
            for target in (*search_targets, *inventory_targets):
                _validate_regular_or_missing(target)

            search_removed, search_bytes = _unlink_regular_files(search_targets)
            inventory_removed, inventory_bytes = _unlink_regular_files(inventory_targets)
            (
                ocr_files_removed,
                ocr_directories_removed,
                ocr_bytes,
            ) = _apply_tree_deletion(ocr_plan)
            temporary_files_removed = 0
            temporary_directories_removed = 0
            temporary_bytes = 0
            for temporary_plan in temporary_plans:
                files_removed, directories_removed, bytes_removed = _apply_tree_deletion(
                    temporary_plan
                )
                temporary_files_removed += files_removed
                temporary_directories_removed += directories_removed
                temporary_bytes += bytes_removed

            # Opening happens only after every legacy database/sidecar was unlinked, so an
            # old schema is never parsed or migrated.  The new DB contains no document row.
            with SearchIndex(search_path) as index:
                index.integrity_check()
                if next(index.connection.execute("SELECT count(*) FROM indexed_document"))[0]:
                    raise SanitizationError("Recreated search database is unexpectedly non-empty")

            _validate_managed_targets(inventory_path, search_path, ocr_path, temp_path, state_path)
            if inventory_path.exists():
                raise SanitizationError("Inventory database must remain absent after sanitization")
            with os.scandir(ocr_path) as entries:
                if next(entries, None) is not None:
                    raise SanitizationError("OCR store is not empty after sanitization")
            if any(
                (temp_path / child_name).exists()
                for child_name in ("pilot-control", "corpus-these-ocr-worker")
            ):
                raise SanitizationError("Pilot temporary artifacts remain after sanitization")
    except InventoryAlreadyRunningError as exc:
        raise SanitizationBusyError(
            "Inventory or pilot/search state is locked by another process"
        ) from exc

    return DerivedDataSanitizationReport(
        search_schema_version=SEARCH_SCHEMA_VERSION,
        search_files_removed=search_removed,
        inventory_files_removed=inventory_removed,
        ocr_files_removed=ocr_files_removed,
        ocr_directories_removed=ocr_directories_removed,
        temporary_files_removed=temporary_files_removed,
        temporary_directories_removed=temporary_directories_removed,
        bytes_removed=search_bytes + inventory_bytes + ocr_bytes + temporary_bytes,
        search_database_recreated=True,
        inventory_rebuild_required=True,
    )


__all__ = [
    "DerivedDataSanitizationReport",
    "SanitizationBusyError",
    "SanitizationError",
    "SanitizationSafetyError",
    "sanitize_derived_corpus_data",
]
