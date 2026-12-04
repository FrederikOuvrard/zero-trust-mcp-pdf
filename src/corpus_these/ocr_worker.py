"""Disposable, local-only PDF text/OCR worker.

The worker deliberately has no SQLite access.  A coordinator supplies one already
allowlisted PDF and ingests the JSONL artefact produced here.  This separation keeps
database writes single-threaded and makes a crashed or timed-out PDF worker disposable.

Production paths are revalidated immediately before opening the source.  On Windows a
read handle that denies write and delete sharing is held for the complete job.  PyMuPDF
still opens the file by name (opening a multi-gigabyte PDF as an in-memory ``stream`` is
explicitly forbidden), so the post-processing identity check remains mandatory.
"""

from __future__ import annotations

import csv
import hashlib
import json
import math
import ntpath
import os
import re
import stat
import sys
import time
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Final, Literal

from corpus_these.process_control import ProcessControlError, run_bounded_process

FILE_ATTRIBUTE_REPARSE_POINT: Final = 0x400
FILE_ATTRIBUTE_OFFLINE: Final = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN: Final = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS: Final = 0x400000
FILE_FLAG_OPEN_NO_RECALL: Final = 0x00100000
FILE_FLAG_OPEN_REPARSE_POINT: Final = 0x00200000
FILE_FLAG_RANDOM_ACCESS: Final = 0x10000000
FILE_NAME_OPENED: Final = 0x00000008
ERROR_SHARING_VIOLATION: Final = 32
ERROR_LOCK_VIOLATION: Final = 33
ERROR_DRIVE_LOCKED: Final = 108
ERROR_PATH_BUSY: Final = 148
ERROR_LOCK_FAILED: Final = 167
ERROR_BUSY: Final = 170
ERROR_CLOUD_FILE_PROVIDER_NOT_RUNNING: Final = 362
WINDOWS_SOURCE_BUSY_ERRORS: Final = frozenset(
    {
        ERROR_SHARING_VIOLATION,
        ERROR_LOCK_VIOLATION,
        ERROR_DRIVE_LOCKED,
        ERROR_PATH_BUSY,
        ERROR_LOCK_FAILED,
        ERROR_BUSY,
    }
)
WINDOWS_SOURCE_DEFERRED_ERRORS: Final = frozenset({ERROR_CLOUD_FILE_PROVIDER_NOT_RUNNING})
WINDOWS_EPOCH_TICKS: Final = 116_444_736_000_000_000
JSONL_SCHEMA_VERSION: Final = 2
SAFE_JOB_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z")
DRIVE_TEMP_NAMES: Final = frozenset({".tmp.drivedownload", ".tmp.driveupload"})
# This policy is deliberately duplicated at the worker trust boundary.  A direct or
# forged PdfWorkerJob must not be able to weaken it by supplying permissive
# ``allowed_roots`` or an empty ``excluded_roots`` tuple.
MANDATORY_ALLOWED_WINDOWS_ROOTS: Final = (
    r"D:\GoogleDrive\Thèse",
    r"D:\GoogleDrive\Thèse modèle",
)
MANDATORY_PRIVATE_WINDOWS_ROOTS: Final = (
    r"D:\GoogleDrive\Rédaction",
    r"D:\GoogleDrive\Anglais",
    r"D:\GoogleDrive\Cours",
    r"D:\GoogleDrive\Dossier de location",
    r"D:\GoogleDrive\Recettes",
    r"D:\GoogleDrive\Réinscription",
)
MAX_TESSERACT_STDERR_BYTES: Final = 1_000_000


class OcrWorkerError(RuntimeError):
    """Base class for a bounded worker failure."""


class OcrWorkerSafetyError(OcrWorkerError):
    """Raised when a source or managed path violates a safety boundary."""


class SourceTransientError(OcrWorkerError):
    """Base class for a source state that may become usable without changing policy."""


class SourceDeferredError(SourceTransientError):
    """Raised without hydration when source bytes are not currently local."""


class SourceLockError(OcrWorkerError):
    """Raised when an unclassified source handle operation fails."""


class SourceBusyError(SourceTransientError):
    """Raised for an explicit Win32 sharing or lock conflict."""


class SourceChangedError(SourceTransientError):
    """Raised when a source no longer matches its inventory revision."""


class EncryptedPdfError(OcrWorkerError):
    """Raised when a PDF requires a password."""


class OversizedPageError(OcrWorkerError):
    """Raised instead of allocating an unbounded page pixmap."""


class TesseractError(OcrWorkerError):
    """Raised for a failed, timed-out, or unbounded Tesseract invocation."""


@dataclass(frozen=True, slots=True)
class LanguageProfile:
    """A deliberately small Tesseract language group.

    Loading every installed model simultaneously is both slower and generally less
    accurate.  Profiles therefore cover the scripts actually expected in one document.
    """

    name: str
    languages: tuple[str, ...]
    psm: int = 3
    vertical: bool = False

    @property
    def tesseract_language_argument(self) -> str:
        return "+".join(self.languages)


LANGUAGE_PROFILES: Final[Mapping[str, LanguageProfile]] = {
    "latin": LanguageProfile("latin", ("Latin",)),
    "french_latin": LanguageProfile("french_latin", ("fra", "lat", "eng")),
    "ancient_latin_greek": LanguageProfile("ancient_latin_greek", ("lat", "grc")),
    "ancient_greek": LanguageProfile("ancient_greek", ("grc", "ell", "lat")),
    "medieval_french": LanguageProfile("medieval_french", ("frm", "lat", "fra")),
    "middle_english": LanguageProfile("middle_english", ("enm", "lat", "eng")),
    "old_italian": LanguageProfile("old_italian", ("ita_old", "lat", "ita")),
    "fraktur": LanguageProfile("fraktur", ("deu_latf", "Fraktur", "deu")),
    "chinese_simplified": LanguageProfile("chinese_simplified", ("chi_sim", "eng")),
    "chinese_simplified_vertical": LanguageProfile(
        "chinese_simplified_vertical", ("chi_sim_vert", "eng"), psm=5, vertical=True
    ),
    "chinese_traditional": LanguageProfile("chinese_traditional", ("chi_tra", "eng")),
    "chinese_traditional_vertical": LanguageProfile(
        "chinese_traditional_vertical", ("chi_tra_vert", "eng"), psm=5, vertical=True
    ),
    "chinese_mixed": LanguageProfile("chinese_mixed", ("HanS", "HanT", "eng")),
    "japanese": LanguageProfile("japanese", ("jpn", "eng")),
    "japanese_vertical": LanguageProfile(
        "japanese_vertical", ("jpn_vert", "eng"), psm=5, vertical=True
    ),
    "han_simplified": LanguageProfile("han_simplified", ("HanS",)),
    "han_simplified_vertical": LanguageProfile(
        "han_simplified_vertical", ("HanS_vert",), psm=5, vertical=True
    ),
    "han_traditional": LanguageProfile("han_traditional", ("HanT",)),
    "han_traditional_vertical": LanguageProfile(
        "han_traditional_vertical", ("HanT_vert",), psm=5, vertical=True
    ),
    "japanese_script": LanguageProfile("japanese_script", ("Japanese",)),
    "japanese_script_vertical": LanguageProfile(
        "japanese_script_vertical", ("Japanese_vert",), psm=5, vertical=True
    ),
    "greek_script": LanguageProfile("greek_script", ("Greek",)),
}


@dataclass(frozen=True, slots=True)
class PdfWorkerJob:
    """Complete immutable input for one disposable PDF worker."""

    job_id: str
    document_id: str
    source_path: str
    allowed_roots: tuple[str, ...]
    excluded_roots: tuple[str, ...]
    artifact_directory: str
    temp_directory: str
    tesseract_executable: str
    tessdata_fast: str
    tessdata_best: str
    expected_size_bytes: int | None = None
    expected_mtime_ns: int | None = None
    expected_ctime_ns: int | None = None
    page_indices: tuple[int, ...] | None = None
    sample_pages: int | None = None
    language_profile: str = "auto"
    ocr_policy: Literal["auto", "always", "never"] = "auto"
    model_policy: Literal["fast", "best", "fast_then_best"] = "fast"
    retry_best_below_confidence: float = 70.0
    render_dpi: int = 300
    minimum_render_dpi: int = 150
    max_render_pixels: int = 24_000_000
    blank_dark_fraction: float = 0.001
    tesseract_timeout_seconds: float = 180.0
    max_tsv_bytes: int = 64 * 1024 * 1024
    max_text_chars_per_page: int = 4_000_000
    max_document_pages: int = 200_000
    max_page_dimension: float = 32_768.0
    native_min_meaningful_chars: int = 24
    mixed_image_coverage_threshold: float = 0.65
    mixed_native_char_limit: int = 500

    def __post_init__(self) -> None:
        if not SAFE_JOB_ID.fullmatch(self.job_id):
            raise ValueError("job_id must be a safe ASCII artefact name")
        if not self.document_id:
            raise ValueError("document_id cannot be empty")
        if not self.allowed_roots:
            raise ValueError("At least one allowed root is required")
        if self.expected_size_bytes is not None and self.expected_size_bytes < 0:
            raise ValueError("expected_size_bytes cannot be negative")
        if self.expected_mtime_ns is not None and self.expected_mtime_ns < 0:
            raise ValueError("expected_mtime_ns cannot be negative")
        if self.expected_ctime_ns is not None and self.expected_ctime_ns < 0:
            raise ValueError("expected_ctime_ns cannot be negative")
        if self.page_indices is not None and any(page < 0 for page in self.page_indices):
            raise ValueError("page indices are zero-based and cannot be negative")
        if self.page_indices is not None and self.sample_pages is not None:
            raise ValueError("page_indices and sample_pages are mutually exclusive")
        if self.sample_pages is not None and self.sample_pages <= 0:
            raise ValueError("sample_pages must be positive")
        if self.language_profile not in {*LANGUAGE_PROFILES, "auto"}:
            raise ValueError(f"Unknown language profile: {self.language_profile}")
        if self.ocr_policy not in {"auto", "always", "never"}:
            raise ValueError(f"Unknown OCR policy: {self.ocr_policy}")
        if self.model_policy not in {"fast", "best", "fast_then_best"}:
            raise ValueError(f"Unknown model policy: {self.model_policy}")
        if not 0 <= self.retry_best_below_confidence <= 100:
            raise ValueError("retry confidence must be between 0 and 100")
        if not 72 <= self.minimum_render_dpi <= self.render_dpi <= 600:
            raise ValueError("render DPI limits are inconsistent")
        if self.max_render_pixels < 1_000_000:
            raise ValueError("max_render_pixels is unreasonably small")
        if not 0 <= self.blank_dark_fraction <= 1:
            raise ValueError("blank_dark_fraction must be between 0 and 1")
        if self.tesseract_timeout_seconds <= 0:
            raise ValueError("tesseract timeout must be positive")
        if self.max_tsv_bytes <= 0 or self.max_text_chars_per_page <= 0:
            raise ValueError("output limits must be positive")
        if self.max_document_pages <= 0:
            raise ValueError("max_document_pages must be positive")
        if not math.isfinite(self.max_page_dimension) or self.max_page_dimension <= 0:
            raise ValueError("max_page_dimension must be finite and positive")


@dataclass(frozen=True, slots=True)
class SourceIdentity:
    """Stable fields captured from the held source handle."""

    final_path: str
    size_bytes: int
    mtime_ns: int
    volume_serial: int
    file_index: int
    locked: bool
    attributes: int = 0
    ctime_ns: int = 0


@dataclass(frozen=True, slots=True)
class NativeAssessment:
    text: str
    nonspace_chars: int
    meaningful_chars: int
    word_count: int
    printable_ratio: float
    replacement_ratio: float
    image_coverage: float
    sufficient: bool
    mixed_page_candidate: bool


@dataclass(frozen=True, slots=True)
class TesseractResult:
    text: str
    mean_confidence: float | None
    word_count: int
    model_set: Literal["fast", "best"]
    profile: str
    elapsed_seconds: float


@dataclass(frozen=True, slots=True)
class PageResult:
    record_type: Literal["page"] = "page"
    page_index: int = 0
    page_number: int = 1
    status: Literal["completed", "failed"] = "completed"
    method: Literal["native", "ocr_fast", "ocr_best", "mixed", "blank", "failed"] = "native"
    native_text: str = ""
    ocr_text: str = ""
    search_text: str = ""
    native_meaningful_chars: int = 0
    native_word_count: int = 0
    image_coverage: float = 0.0
    ocr_confidence: float | None = None
    ocr_word_count: int = 0
    language_profile: str | None = None
    model_set: str | None = None
    dpi: int | None = None
    width_points: float = 0.0
    height_points: float = 0.0
    rotation: int = 0
    text_sha256: str = ""
    elapsed_seconds: float = 0.0
    error_type: str | None = None
    error_detail: str | None = None


@dataclass(frozen=True, slots=True)
class WorkerReport:
    schema_version: int
    job_id: str
    document_id: str
    status: Literal["completed", "partial", "failed"]
    artifact_path: str
    page_count: int
    pages_requested: int
    pages_completed: int
    pages_failed: int
    native_pages: int
    ocr_pages: int
    blank_pages: int
    source_identity: SourceIdentity
    source_sha256: str
    language_profile: str
    elapsed_seconds: float


def _path_key(path: str) -> str:
    absolute = os.path.abspath(path)
    return os.path.normcase(os.path.normpath(absolute))


def _is_subpath(candidate: str, parent: str) -> bool:
    try:
        return os.path.commonpath((_path_key(candidate), _path_key(parent))) == _path_key(parent)
    except ValueError:
        return False


def _is_windows_d_path(path: str) -> bool:
    return ntpath.splitdrive(ntpath.abspath(path))[0].casefold() == "d:"


def _contains_drive_temporary_component(path: str) -> bool:
    normalized = path.replace("/", "\\")
    return any(part.casefold() in DRIVE_TEMP_NAMES for part in PureWindowsPath(normalized).parts)


def _canonical_windows_policy_path(path: str) -> str | None:
    """Return a comparison key for an absolute local Windows path.

    ``ntpath`` is intentional: policy tests must retain Windows semantics on every
    development host.  NFC normalization also fails closed for canonically equivalent
    spellings of the accented private directory names.
    """
    normalized = unicodedata.normalize("NFC", path).replace("/", "\\")
    if normalized.startswith("\\\\?\\UNC\\"):
        normalized = "\\\\" + normalized[8:]
    elif normalized.startswith("\\\\?\\"):
        normalized = normalized[4:]
    normalized = ntpath.normpath(normalized)
    drive, tail = ntpath.splitdrive(normalized)
    if drive.casefold() != "d:" or not tail.startswith("\\"):
        return None
    return ntpath.normcase(normalized).casefold()


def _is_mandatory_private_source(path: str) -> bool:
    candidate = _canonical_windows_policy_path(path)
    if candidate is None:
        return False
    for private_root in MANDATORY_PRIVATE_WINDOWS_ROOTS:
        root = _canonical_windows_policy_path(private_root)
        assert root is not None
        try:
            if ntpath.commonpath((candidate, root)) == root:
                return True
        except ValueError:
            continue
    return False


def _is_mandatory_allowed_windows_source(path: str) -> bool:
    candidate = _canonical_windows_policy_path(path)
    if candidate is None:
        return False
    for allowed_root in MANDATORY_ALLOWED_WINDOWS_ROOTS:
        root = _canonical_windows_policy_path(allowed_root)
        assert root is not None
        try:
            if ntpath.commonpath((candidate, root)) == root:
                return True
        except ValueError:
            continue
    return False


def _assert_not_mandatory_private_source(path: str) -> None:
    if _is_mandatory_private_source(path):
        raise OcrWorkerSafetyError("Source is inside a mandatory private Google Drive branch")


def _file_attributes(info: os.stat_result) -> int:
    return int(getattr(info, "st_file_attributes", 0))


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(_file_attributes(info) & FILE_ATTRIBUTE_REPARSE_POINT)


def _is_cloud_placeholder(info: os.stat_result) -> bool:
    attributes = _file_attributes(info)
    return bool(
        attributes
        & (
            FILE_ATTRIBUTE_OFFLINE
            | FILE_ATTRIBUTE_RECALL_ON_OPEN
            | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
        )
    )


def _assert_mandatory_windows_source_allowlist(path: str) -> None:
    # POSIX paths are retained for portable unit tests and development.  Every absolute
    # D: path, including a DOS 8.3 alias, must use one of the two exact long roots.
    if _canonical_windows_policy_path(path) is None:
        return
    if not _is_mandatory_allowed_windows_source(path):
        raise OcrWorkerSafetyError(
            "Source is outside the mandatory long-name Google Drive allowlist"
        )


def _windows_source_lock_exception(operation: str, code: int) -> OcrWorkerError:
    """Classify Win32 source-handle failures without weakening the lock contract."""
    if code in WINDOWS_SOURCE_DEFERRED_ERRORS:
        return SourceDeferredError(
            f"{operation} deferred because cloud provider is not running (WinError {code})"
        )
    if code in WINDOWS_SOURCE_BUSY_ERRORS:
        return SourceBusyError(f"{operation} deferred because source is busy (WinError {code})")
    return SourceLockError(f"{operation} failed (WinError {code})")


def _assert_existing_chain_without_reparse(
    path: str, *, defer_missing_source: bool = False
) -> None:
    absolute = Path(os.path.abspath(path))
    chain = tuple(reversed((absolute, *absolute.parents)))
    for component in chain:
        try:
            info = os.lstat(component)
        except FileNotFoundError as exc:
            if defer_missing_source:
                raise SourceDeferredError(
                    f"Source path component is currently unavailable: {component}"
                ) from exc
            raise OcrWorkerSafetyError(f"Required path component not found: {component}") from exc
        except OSError as exc:
            if (
                defer_missing_source
                and getattr(exc, "winerror", None) in WINDOWS_SOURCE_DEFERRED_ERRORS
            ):
                raise SourceDeferredError(
                    "Cloud file provider is not currently running; source deferred"
                ) from exc
            raise
        if _is_reparse(info):
            raise OcrWorkerSafetyError(f"Reparse point forbidden in worker path: {component}")


def _validate_source_path(job: PdfWorkerJob) -> str:
    # Validate the lexical name before any filesystem operation.  The second check
    # covers drive-relative names after Windows expands them to an absolute path.
    _assert_not_mandatory_private_source(job.source_path)
    _assert_mandatory_windows_source_allowlist(job.source_path)
    source = os.path.abspath(job.source_path)
    _assert_not_mandatory_private_source(source)
    _assert_mandatory_windows_source_allowlist(source)
    if os.name == "nt" and not _is_windows_d_path(source):
        raise OcrWorkerSafetyError(f"Source must remain on D:\\: {source}")
    if Path(source).suffix.casefold() != ".pdf":
        raise OcrWorkerSafetyError("The phase 3 worker accepts PDF files only")
    if _contains_drive_temporary_component(source):
        raise OcrWorkerSafetyError("Google Drive temporary paths are forbidden")
    if not any(_is_subpath(source, root) for root in job.allowed_roots):
        raise OcrWorkerSafetyError("Source is outside the exact corpus allowlist")
    if any(_is_subpath(source, root) for root in job.excluded_roots):
        raise OcrWorkerSafetyError("Source is inside an excluded corpus branch")
    # Parent reparse points are always a safety violation.  The leaf is inspected
    # separately so a cloud placeholder carrying both REPARSE and OFFLINE/RECALL can
    # be deferred without following or hydrating it.
    _assert_existing_chain_without_reparse(str(Path(source).parent), defer_missing_source=True)
    try:
        info = os.lstat(source)
    except FileNotFoundError as exc:
        raise SourceDeferredError("Source disappeared during metadata validation") from exc
    except OSError as exc:
        if getattr(exc, "winerror", None) in WINDOWS_SOURCE_DEFERRED_ERRORS:
            raise SourceDeferredError(
                "Cloud file provider is not currently running; source deferred"
            ) from exc
        raise
    # Cloud metadata is not used as an availability gate.
    # The locked open, read and SHA-256 operations determine actual availability.
    if _is_reparse(info):
        raise OcrWorkerSafetyError("Reparse points cannot be opened")
    if not stat.S_ISREG(info.st_mode):
        raise OcrWorkerSafetyError("Source is not a regular file")
    return source


def _validate_managed_directory(path: str, allowed_roots: Sequence[str]) -> str:
    absolute = os.path.abspath(path)
    if os.name == "nt" and not _is_windows_d_path(absolute):
        raise OcrWorkerSafetyError(f"Managed worker directory must be on D:\\: {absolute}")
    _assert_existing_chain_without_reparse(absolute)
    info = os.lstat(absolute)
    if not stat.S_ISDIR(info.st_mode):
        raise OcrWorkerSafetyError(f"Managed worker path is not a directory: {absolute}")
    if any(_is_subpath(absolute, source_root) for source_root in allowed_roots):
        raise OcrWorkerSafetyError("Worker output cannot be stored inside a corpus source")
    return absolute


def _identity_from_stat(path: str, info: os.stat_result, *, locked: bool) -> SourceIdentity:
    return SourceIdentity(
        final_path=os.path.abspath(path),
        size_bytes=int(info.st_size),
        mtime_ns=int(info.st_mtime_ns),
        volume_serial=int(info.st_dev),
        file_index=int(info.st_ino),
        locked=locked,
        attributes=_file_attributes(info),
        ctime_ns=int(info.st_ctime_ns),
    )


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _ByHandleFileInformation(ctypes.Structure):
        _fields_ = [
            ("dwFileAttributes", wintypes.DWORD),
            ("ftCreationTime", wintypes.FILETIME),
            ("ftLastAccessTime", wintypes.FILETIME),
            ("ftLastWriteTime", wintypes.FILETIME),
            ("dwVolumeSerialNumber", wintypes.DWORD),
            ("nFileSizeHigh", wintypes.DWORD),
            ("nFileSizeLow", wintypes.DWORD),
            ("nNumberOfLinks", wintypes.DWORD),
            ("nFileIndexHigh", wintypes.DWORD),
            ("nFileIndexLow", wintypes.DWORD),
        ]


class LockedSourceHandle(AbstractContextManager["LockedSourceHandle"]):
    """Hold a source open while denying write/delete sharing on Windows."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._handle: Any | None = None
        self._descriptor: int | None = None

    def __enter__(self) -> LockedSourceHandle:
        if sys.platform == "win32":
            self._open_windows()
        else:
            self._open_posix()
        return self

    def __exit__(self, *_exc: object) -> None:
        if sys.platform == "win32" and self._handle is not None:
            import ctypes
            from ctypes import wintypes

            close_handle = ctypes.WinDLL("kernel32", use_last_error=True).CloseHandle
            close_handle.argtypes = (wintypes.HANDLE,)
            close_handle.restype = wintypes.BOOL
            close_handle(self._handle)
            self._handle = None
        if self._descriptor is not None:
            try:
                if os.name == "posix":
                    import fcntl

                    fcntl.flock(self._descriptor, fcntl.LOCK_UN)
            finally:
                os.close(self._descriptor)
                self._descriptor = None

    def _open_posix(self) -> None:
        flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
        self._descriptor = os.open(self.path, flags)
        try:
            import fcntl

            fcntl.flock(self._descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BaseException:
            os.close(self._descriptor)
            self._descriptor = None
            raise

    def _open_windows(self) -> None:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        create_file = kernel32.CreateFileW
        create_file.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        create_file.restype = wintypes.HANDLE
        handle = create_file(
            self.path,
            0x80000000,  # GENERIC_READ
            0x00000001,  # FILE_SHARE_READ only: deny writes and replacement
            None,
            3,  # OPEN_EXISTING
            FILE_FLAG_RANDOM_ACCESS | FILE_FLAG_OPEN_REPARSE_POINT | FILE_FLAG_OPEN_NO_RECALL,
            None,
        )
        invalid = wintypes.HANDLE(-1).value
        if handle == invalid:
            code = ctypes.get_last_error()
            raise _windows_source_lock_exception("CreateFileW could not lock source", code)
        self._handle = handle

    def identity(self) -> SourceIdentity:
        if sys.platform != "win32":
            if self._descriptor is None:
                raise RuntimeError("Source handle is not open")
            return _identity_from_stat(self.path, os.fstat(self._descriptor), locked=True)

        import ctypes
        from ctypes import wintypes

        if self._handle is None:
            raise RuntimeError("Source handle is not open")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        get_information = kernel32.GetFileInformationByHandle
        get_information.argtypes = (
            wintypes.HANDLE,
            ctypes.POINTER(_ByHandleFileInformation),
        )
        get_information.restype = wintypes.BOOL
        information = _ByHandleFileInformation()
        if not get_information(self._handle, ctypes.byref(information)):
            code = ctypes.get_last_error()
            raise _windows_source_lock_exception("GetFileInformationByHandle", code)
        capacity = 32_768
        buffer = ctypes.create_unicode_buffer(capacity)
        get_final_path = kernel32.GetFinalPathNameByHandleW
        get_final_path.argtypes = (
            wintypes.HANDLE,
            wintypes.LPWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
        )
        get_final_path.restype = wintypes.DWORD
        # FILE_NAME_OPENED preserves the exact allowlisted name supplied to CreateFileW.
        # The normalized-name default may select another name for the same NTFS hardlink
        # (Google Drive mirror uses such aliases under .tmp.driveupload).
        length = get_final_path(
            self._handle,
            buffer,
            wintypes.DWORD(capacity),
            wintypes.DWORD(FILE_NAME_OPENED),
        )
        if not length:
            code = ctypes.get_last_error()
            raise _windows_source_lock_exception("GetFinalPathNameByHandleW", code)
        if length >= capacity:
            raise SourceLockError("GetFinalPathNameByHandleW exceeded the bounded path buffer")
        final_path = buffer.value
        if final_path.startswith("\\\\?\\UNC\\"):
            final_path = "\\\\" + final_path[8:]
        elif final_path.startswith("\\\\?\\"):
            final_path = final_path[4:]
        ticks = (int(information.ftLastWriteTime.dwHighDateTime) << 32) | int(
            information.ftLastWriteTime.dwLowDateTime
        )
        creation_ticks = (int(information.ftCreationTime.dwHighDateTime) << 32) | int(
            information.ftCreationTime.dwLowDateTime
        )
        return SourceIdentity(
            final_path=final_path,
            size_bytes=(int(information.nFileSizeHigh) << 32) | int(information.nFileSizeLow),
            mtime_ns=max(0, (ticks - WINDOWS_EPOCH_TICKS) * 100),
            volume_serial=int(information.dwVolumeSerialNumber),
            file_index=(int(information.nFileIndexHigh) << 32) | int(information.nFileIndexLow),
            locked=True,
            attributes=int(information.dwFileAttributes),
            ctime_ns=max(0, (creation_ticks - WINDOWS_EPOCH_TICKS) * 100),
        )

    def read_prefix(self, maximum_bytes: int = 1_024) -> bytes:
        """Read a bounded prefix through the already validated and locked handle."""
        if maximum_bytes <= 0 or maximum_bytes > 1_024:
            raise ValueError("PDF signature probing is bounded to 1024 bytes")
        if sys.platform != "win32":
            if self._descriptor is None:
                raise RuntimeError("Source handle is not open")
            if hasattr(os, "pread"):
                return os.pread(self._descriptor, maximum_bytes, 0)
            current = os.lseek(self._descriptor, 0, os.SEEK_CUR)
            try:
                os.lseek(self._descriptor, 0, os.SEEK_SET)
                return os.read(self._descriptor, maximum_bytes)
            finally:
                os.lseek(self._descriptor, current, os.SEEK_SET)

        import ctypes
        from ctypes import wintypes

        if self._handle is None:
            raise RuntimeError("Source handle is not open")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        set_pointer = kernel32.SetFilePointerEx
        set_pointer.argtypes = (
            wintypes.HANDLE,
            ctypes.c_longlong,
            ctypes.POINTER(ctypes.c_longlong),
            wintypes.DWORD,
        )
        set_pointer.restype = wintypes.BOOL
        new_position = ctypes.c_longlong()
        if not set_pointer(self._handle, ctypes.c_longlong(0), ctypes.byref(new_position), 0):
            code = ctypes.get_last_error()
            raise _windows_source_lock_exception("SetFilePointerEx", code)
        buffer = ctypes.create_string_buffer(maximum_bytes)
        bytes_read = wintypes.DWORD()
        read_file = kernel32.ReadFile
        read_file.argtypes = (
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        )
        read_file.restype = wintypes.BOOL
        if not read_file(
            self._handle,
            buffer,
            wintypes.DWORD(maximum_bytes),
            ctypes.byref(bytes_read),
            None,
        ):
            code = ctypes.get_last_error()
            raise _windows_source_lock_exception("ReadFile", code)
        return bytes(buffer.raw[: bytes_read.value])

    def sha256(self, *, chunk_bytes: int = 1024 * 1024) -> str:
        """Hash the complete source through the already locked source handle.

        Publication uses this digest while the same handle denies write/delete sharing
        on Windows.  The file pointer is restored so the identity/signature probes and
        any later diagnostics remain independent of the hashing pass.
        """

        if (
            not isinstance(chunk_bytes, int)
            or isinstance(chunk_bytes, bool)
            or not (4_096 <= chunk_bytes <= 4 * 1024 * 1024)
        ):
            raise ValueError("Source hashing chunk size is outside its closed bound")
        digest = hashlib.sha256()
        expected_size = self.identity().size_bytes
        hashed_bytes = 0
        if sys.platform != "win32":
            if self._descriptor is None:
                raise RuntimeError("Source handle is not open")
            if hasattr(os, "pread"):
                offset = 0
                while True:
                    block = os.pread(self._descriptor, chunk_bytes, offset)
                    if not block:
                        break
                    digest.update(block)
                    hashed_bytes += len(block)
                    offset += len(block)
                if hashed_bytes != expected_size:
                    raise SourceChangedError("Source size changed during SHA-256 hashing")
                return digest.hexdigest()
            current = os.lseek(self._descriptor, 0, os.SEEK_CUR)
            try:
                os.lseek(self._descriptor, 0, os.SEEK_SET)
                while True:
                    block = os.read(self._descriptor, chunk_bytes)
                    if not block:
                        break
                    digest.update(block)
                    hashed_bytes += len(block)
            finally:
                os.lseek(self._descriptor, current, os.SEEK_SET)
            if hashed_bytes != expected_size:
                raise SourceChangedError("Source size changed during SHA-256 hashing")
            return digest.hexdigest()

        import ctypes
        from ctypes import wintypes

        if self._handle is None:
            raise RuntimeError("Source handle is not open")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        set_pointer = kernel32.SetFilePointerEx
        set_pointer.argtypes = (
            wintypes.HANDLE,
            ctypes.c_longlong,
            ctypes.POINTER(ctypes.c_longlong),
            wintypes.DWORD,
        )
        set_pointer.restype = wintypes.BOOL
        original = ctypes.c_longlong()
        if not set_pointer(self._handle, ctypes.c_longlong(0), ctypes.byref(original), 1):
            code = ctypes.get_last_error()
            raise _windows_source_lock_exception("SetFilePointerEx", code)
        reset_position = ctypes.c_longlong()
        if not set_pointer(
            self._handle,
            ctypes.c_longlong(0),
            ctypes.byref(reset_position),
            0,
        ):
            code = ctypes.get_last_error()
            raise _windows_source_lock_exception("SetFilePointerEx", code)
        read_file = kernel32.ReadFile
        read_file.argtypes = (
            wintypes.HANDLE,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
            wintypes.LPVOID,
        )
        read_file.restype = wintypes.BOOL
        buffer = ctypes.create_string_buffer(chunk_bytes)
        try:
            while True:
                bytes_read = wintypes.DWORD()
                if not read_file(
                    self._handle,
                    buffer,
                    wintypes.DWORD(chunk_bytes),
                    ctypes.byref(bytes_read),
                    None,
                ):
                    code = ctypes.get_last_error()
                    raise _windows_source_lock_exception("ReadFile", code)
                if bytes_read.value == 0:
                    break
                digest.update(buffer.raw[: bytes_read.value])
                hashed_bytes += bytes_read.value
        finally:
            restored = ctypes.c_longlong()
            if not set_pointer(
                self._handle,
                ctypes.c_longlong(original.value),
                ctypes.byref(restored),
                0,
            ):
                code = ctypes.get_last_error()
                raise _windows_source_lock_exception("SetFilePointerEx", code)
        if hashed_bytes != expected_size:
            raise SourceChangedError("Source size changed during SHA-256 hashing")
        return digest.hexdigest()


def _validate_identity(job: PdfWorkerJob, identity: SourceIdentity) -> None:
    if not identity.locked:
        raise OcrWorkerSafetyError("Source identity was not captured from a locked handle")
    # FILE_NAME_OPENED is checked independently of the caller-provided allow/exclude
    # lists and before any bytes are read or the path is passed to PyMuPDF.
    _assert_not_mandatory_private_source(identity.final_path)
    _assert_mandatory_windows_source_allowlist(identity.final_path)
    if os.name == "nt" and not _is_windows_d_path(identity.final_path):
        raise OcrWorkerSafetyError("Opened handle resolved outside D:\\")
    if Path(identity.final_path).suffix.casefold() != ".pdf":
        raise OcrWorkerSafetyError("Opened handle did not resolve to a PDF path")
    if _contains_drive_temporary_component(identity.final_path):
        raise OcrWorkerSafetyError("Opened handle resolved inside a Google Drive temporary path")
    if not any(_is_subpath(identity.final_path, root) for root in job.allowed_roots):
        raise OcrWorkerSafetyError("Opened handle resolved outside the corpus allowlist")
    if any(_is_subpath(identity.final_path, root) for root in job.excluded_roots):
        raise OcrWorkerSafetyError("Opened handle resolved inside an excluded branch")
    if identity.attributes & FILE_ATTRIBUTE_REPARSE_POINT:
        raise OcrWorkerSafetyError("The opened source handle is a reparse point")
    # OFFLINE and RECALL flags do not prove that an opened handle is unreadable.
    # Actual locked reads and hashing remain mandatory.
    if job.expected_size_bytes is not None and identity.size_bytes != job.expected_size_bytes:
        raise SourceChangedError(
            f"Source size changed: expected {job.expected_size_bytes}, got {identity.size_bytes}"
        )
    if job.expected_mtime_ns is not None and identity.mtime_ns != job.expected_mtime_ns:
        raise SourceChangedError(
            f"Source mtime changed: expected {job.expected_mtime_ns}, got {identity.mtime_ns}"
        )
    if job.expected_ctime_ns is not None and identity.ctime_ns != job.expected_ctime_ns:
        raise SourceChangedError(
            "Source creation time changed: "
            f"expected {job.expected_ctime_ns}, got {identity.ctime_ns}"
        )


def _same_identity(before: SourceIdentity, after: SourceIdentity) -> bool:
    volatile_cloud_attributes = (
        FILE_ATTRIBUTE_OFFLINE
        | FILE_ATTRIBUTE_RECALL_ON_OPEN
        | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
    )
    return (
        _path_key(before.final_path),
        before.size_bytes,
        before.mtime_ns,
        before.ctime_ns,
        before.volume_serial,
        before.file_index,
        before.attributes & ~volatile_cloud_attributes,
        before.locked,
    ) == (
        _path_key(after.final_path),
        after.size_bytes,
        after.mtime_ns,
        after.ctime_ns,
        after.volume_serial,
        after.file_index,
        after.attributes & ~volatile_cloud_attributes,
        after.locked,
    )


def _validate_pdf_signature(prefix: bytes) -> None:
    """Require the PDF header marker within the ISO-permitted bounded prefix."""
    if b"%PDF-" not in prefix[:1_024]:
        raise OcrWorkerSafetyError("Missing %PDF- marker in the first 1024 source bytes")


def select_language_profile(source_path: str, requested: str = "auto") -> LanguageProfile:
    """Select a conservative profile from an explicit name or trusted path hint."""
    if requested != "auto":
        try:
            return LANGUAGE_PROFILES[requested]
        except KeyError as exc:
            raise ValueError(f"Unknown language profile: {requested}") from exc

    hint = unicodedata.normalize("NFC", source_path).casefold()
    if any(token in hint for token in ("japon", "japanese", "日本")):
        return LANGUAGE_PROFILES["japanese"]
    if any(token in hint for token in ("chinois", "chinese", "中国", "中文")):
        return LANGUAGE_PROFILES["chinese_mixed"]
    if any(token in hint for token in ("grec", "greek", "hellén", "ελλην")):
        return LANGUAGE_PROFILES["ancient_greek"]
    if any(token in hint for token in ("fraktur", "gothique", "deu_latf")):
        return LANGUAGE_PROFILES["fraktur"]
    if any(token in hint for token in ("ancien français", "old french", "médiéval français")):
        return LANGUAGE_PROFILES["medieval_french"]
    if any(token in hint for token in ("gaius", "latin", "romain", "xii tables")):
        return LANGUAGE_PROFILES["ancient_latin_greek"]
    return LANGUAGE_PROFILES["french_latin"]


def _validate_profile_models(profile: LanguageProfile, tessdata_directory: str) -> None:
    directory = Path(tessdata_directory)
    if not directory.is_dir():
        raise OcrWorkerSafetyError(f"Tessdata directory not found: {directory}")
    if os.name == "nt" and not _is_windows_d_path(str(directory)):
        raise OcrWorkerSafetyError("Tessdata directory must remain on D:\\")
    _assert_existing_chain_without_reparse(str(directory))
    missing: list[str] = []
    for language in profile.languages:
        model = directory / f"{language}.traineddata"
        try:
            info = os.lstat(model)
        except FileNotFoundError:
            missing.append(language)
            continue
        if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise OcrWorkerSafetyError(f"Unsafe traineddata model path: {model}")
    if missing:
        raise OcrWorkerSafetyError(
            f"Profile {profile.name!r} is missing traineddata models: {missing}"
        )


def _clean_text(text: str, max_chars: int) -> str:
    normalized = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    if len(normalized) > max_chars:
        raise OcrWorkerError(f"Page text exceeded max_text_chars_per_page={max_chars}")
    return normalized.strip()


def _is_meaningful_character(character: str) -> bool:
    category = unicodedata.category(character)
    return category[0] in {"L", "N"}


def _is_cjk_or_kana(character: str) -> bool:
    codepoint = ord(character)
    return (
        0x2E80 <= codepoint <= 0x9FFF
        or 0xF900 <= codepoint <= 0xFAFF
        or 0x3040 <= codepoint <= 0x30FF
        or 0x31F0 <= codepoint <= 0x31FF
        or 0x20000 <= codepoint <= 0x3134F
    )


def _image_coverage(page: Any) -> float:
    """Return a bounded, inexpensive approximation without extracting image bytes."""
    rectangle = page.rect
    page_area = max(0.0, float(rectangle.width) * float(rectangle.height))
    if page_area <= 0:
        return 0.0
    try:
        images = page.get_image_info(hashes=False, xrefs=False)
    except (AttributeError, RuntimeError, ValueError):
        return 0.0
    area = 0.0
    for image in images:
        bbox = image.get("bbox") if isinstance(image, Mapping) else None
        if not bbox or len(bbox) != 4:
            continue
        x0, y0, x1, y1 = (float(value) for value in bbox)
        width = max(0.0, min(x1, float(rectangle.x1)) - max(x0, float(rectangle.x0)))
        height = max(0.0, min(y1, float(rectangle.y1)) - max(y0, float(rectangle.y0)))
        area += width * height
    return min(1.0, area / page_area)


def assess_native_text(page: Any, job: PdfWorkerJob) -> NativeAssessment:
    """Extract and assess native PDF text before considering expensive OCR."""
    text = _clean_text(
        str(page.get_text("text", sort=True)),
        job.max_text_chars_per_page,
    )
    characters = [character for character in text if not character.isspace()]
    meaningful = sum(_is_meaningful_character(character) for character in characters)
    printable = sum(character.isprintable() for character in characters)
    replacements = text.count("\ufffd")
    denominator = max(1, len(characters))
    printable_ratio = printable / denominator
    replacement_ratio = replacements / denominator
    words = re.findall(r"[^\W_]+", text, flags=re.UNICODE)
    cjk_count = sum(_is_cjk_or_kana(character) for character in characters)
    sufficient = (
        meaningful >= job.native_min_meaningful_chars
        and printable_ratio >= 0.90
        and replacement_ratio <= 0.02
        and (len(words) >= 4 or cjk_count >= 12)
    )
    image_coverage = _image_coverage(page)
    mixed = (
        image_coverage >= job.mixed_image_coverage_threshold
        and meaningful < job.mixed_native_char_limit
    )
    return NativeAssessment(
        text=text,
        nonspace_chars=len(characters),
        meaningful_chars=meaningful,
        word_count=len(words),
        printable_ratio=printable_ratio,
        replacement_ratio=replacement_ratio,
        image_coverage=image_coverage,
        sufficient=sufficient,
        mixed_page_candidate=mixed,
    )


def _bounded_render_dpi(page: Any, job: PdfWorkerJob) -> int:
    width_inches = max(0.01, float(page.rect.width) / 72.0)
    height_inches = max(0.01, float(page.rect.height) / 72.0)
    desired_pixels = width_inches * height_inches * job.render_dpi**2
    if desired_pixels <= job.max_render_pixels:
        return job.render_dpi
    bounded = math.floor(math.sqrt(job.max_render_pixels / (width_inches * height_inches)))
    if bounded < job.minimum_render_dpi:
        minimum_pixels = width_inches * height_inches * job.minimum_render_dpi**2
        raise OversizedPageError(
            "Page would require "
            f"{int(minimum_pixels):,} pixels even at {job.minimum_render_dpi} DPI; "
            "tiling is required"
        )
    return bounded


def _pixmap_is_blank(pixmap: Any, dark_fraction_threshold: float) -> bool:
    samples = memoryview(pixmap.samples)
    if not samples:
        return True
    maximum_samples = 200_000
    step = max(1, len(samples) // maximum_samples)
    sampled = samples[::step]
    dark = sum(value < 245 for value in sampled)
    return dark / max(1, len(sampled)) < dark_fraction_threshold


def _join_ocr_tokens(tokens: Sequence[str]) -> str:
    result = ""
    for token in tokens:
        if not token:
            continue
        if not result:
            result = token
        elif _is_cjk_or_kana(result[-1]) and _is_cjk_or_kana(token[0]):
            result += token
        else:
            result += " " + token
    return result


def parse_tesseract_tsv(
    payload: str,
    *,
    max_text_chars: int,
) -> tuple[str, float | None, int]:
    """Reconstruct searchable text and a length-weighted word confidence."""
    reader = csv.DictReader(payload.splitlines(), delimiter="\t")
    required = {"page_num", "block_num", "par_num", "line_num", "conf", "text"}
    if not required.issubset(reader.fieldnames or ()):
        raise TesseractError("Tesseract TSV is missing required columns")
    grouped: dict[tuple[int, int, int, int], list[str]] = {}
    confidence_total = 0.0
    confidence_weight = 0
    word_count = 0
    for row in reader:
        token = (row.get("text") or "").strip()
        if not token:
            continue
        try:
            confidence = float(row.get("conf") or "-1")
            key = tuple(
                int(row.get(name) or 0) for name in ("page_num", "block_num", "par_num", "line_num")
            )
        except ValueError as exc:
            raise TesseractError("Malformed numeric value in Tesseract TSV") from exc
        grouped.setdefault(key, []).append(token)
        if confidence >= 0:
            weight = max(1, len(token))
            confidence_total += confidence * weight
            confidence_weight += weight
        word_count += 1
    lines: list[str] = []
    previous_paragraph: tuple[int, int, int] | None = None
    for key in sorted(grouped):
        paragraph = key[:3]
        if previous_paragraph is not None and paragraph != previous_paragraph:
            lines.append("")
        lines.append(_join_ocr_tokens(grouped[key]))
        previous_paragraph = paragraph
    text = _clean_text("\n".join(lines), max_text_chars)
    mean_confidence = confidence_total / confidence_weight if confidence_weight else None
    return text, mean_confidence, word_count


def _run_tesseract(
    *,
    image_path: Path,
    scratch_directory: Path,
    executable: str,
    tessdata_directory: str,
    profile: LanguageProfile,
    model_set: Literal["fast", "best"],
    dpi: int,
    timeout_seconds: float,
    max_tsv_bytes: int,
    max_text_chars: int,
) -> TesseractResult:
    """Run Tesseract with drained, bounded pipes and no shell or output file."""
    _validate_profile_models(profile, tessdata_directory)
    arguments = [
        executable,
        str(image_path),
        "stdout",
        "--tessdata-dir",
        tessdata_directory,
        "-l",
        profile.tesseract_language_argument,
        "--oem",
        "1",
        "--psm",
        str(profile.psm),
        "--dpi",
        str(dpi),
        # A positional ``tsv`` asks Tesseract to load ``configs/tsv`` from
        # --tessdata-dir.  Our FAST/BEST directories intentionally contain
        # trained models only, so select the renderer without that external file.
        "-c",
        "tessedit_create_tsv=1",
        "-c",
        "tessedit_create_txt=0",
    ]
    started = time.monotonic()
    try:
        result = run_bounded_process(
            arguments,
            timeout_seconds=timeout_seconds,
            cwd=scratch_directory,
            env=_worker_environment(scratch_directory),
            max_output_bytes=max(max_tsv_bytes, MAX_TESSERACT_STDERR_BYTES),
            check=False,
        )
    except ProcessControlError as exc:
        raise TesseractError(f"Tesseract process containment failed: {exc}") from exc
    if result.timed_out:
        raise TesseractError(f"Tesseract timed out after {timeout_seconds:.1f} seconds")
    if result.stdout_truncated or len(result.stdout) > max_tsv_bytes:
        raise TesseractError(f"Tesseract output exceeded {max_tsv_bytes} bytes")
    if result.stderr_truncated or len(result.stderr) > MAX_TESSERACT_STDERR_BYTES:
        raise TesseractError(f"Tesseract stderr exceeded {MAX_TESSERACT_STDERR_BYTES} bytes")
    stderr_text = result.stderr.decode("utf-8", errors="replace")
    if result.returncode != 0:
        raise TesseractError(f"Tesseract exited with code {result.returncode}: {stderr_text[:500]}")
    payload = result.stdout.decode("utf-8", errors="replace")
    text, confidence, word_count = parse_tesseract_tsv(payload, max_text_chars=max_text_chars)
    return TesseractResult(
        text=text,
        mean_confidence=confidence,
        word_count=word_count,
        model_set=model_set,
        profile=profile.name,
        elapsed_seconds=time.monotonic() - started,
    )


def _worker_environment(managed_temp: Path) -> dict[str, str]:
    """Return a minimal inherited environment with no implicit Tesseract path lookup."""
    environment = os.environ.copy()
    # Do not rely on the caller: pin every subprocess temporary location to this exact,
    # already validated worker directory on D:.
    # TESSDATA_PREFIX is removed because every invocation supplies --tessdata-dir.
    environment.pop("TESSDATA_PREFIX", None)
    environment["OMP_THREAD_LIMIT"] = "1"
    for name in ("TEMP", "TMP", "TMPDIR"):
        environment[name] = str(managed_temp)
    return environment


def _choose_ocr_result(
    fast: TesseractResult,
    best: TesseractResult | None,
) -> TesseractResult:
    if best is None:
        return fast
    fast_confidence = -1.0 if fast.mean_confidence is None else fast.mean_confidence
    best_confidence = -1.0 if best.mean_confidence is None else best.mean_confidence
    if best_confidence > fast_confidence:
        return best
    if best_confidence == fast_confidence and len(best.text) > len(fast.text):
        return best
    return fast


def _text_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).hexdigest()


def _process_page(
    *,
    page: Any,
    page_index: int,
    job: PdfWorkerJob,
    profile: LanguageProfile,
    scratch_directory: Path,
    pymupdf_module: Any,
) -> PageResult:
    started = time.monotonic()
    width = float(page.rect.width)
    height = float(page.rect.height)
    if (
        not math.isfinite(width)
        or not math.isfinite(height)
        or width <= 0
        or height <= 0
        or width > job.max_page_dimension
        or height > job.max_page_dimension
    ):
        raise OversizedPageError(
            "PDF page dimensions are outside the bounded range: "
            f"{width!r} x {height!r} points (maximum {job.max_page_dimension})"
        )
    rotation = int(getattr(page, "rotation", 0))
    native = assess_native_text(page, job)
    needs_ocr = job.ocr_policy == "always" or (
        job.ocr_policy == "auto" and (not native.sufficient or native.mixed_page_candidate)
    )
    if not needs_ocr:
        text = native.text
        return PageResult(
            page_index=page_index,
            page_number=page_index + 1,
            method="native",
            native_text=text,
            search_text=text,
            native_meaningful_chars=native.meaningful_chars,
            native_word_count=native.word_count,
            image_coverage=native.image_coverage,
            width_points=width,
            height_points=height,
            rotation=rotation,
            text_sha256=_text_digest(text),
            elapsed_seconds=time.monotonic() - started,
        )
    if job.ocr_policy == "never":
        text = native.text
        return PageResult(
            page_index=page_index,
            page_number=page_index + 1,
            method="native",
            native_text=text,
            search_text=text,
            native_meaningful_chars=native.meaningful_chars,
            native_word_count=native.word_count,
            image_coverage=native.image_coverage,
            width_points=width,
            height_points=height,
            rotation=rotation,
            text_sha256=_text_digest(text),
            elapsed_seconds=time.monotonic() - started,
        )

    dpi = _bounded_render_dpi(page, job)
    pixmap = page.get_pixmap(
        dpi=dpi,
        colorspace=pymupdf_module.csGRAY,
        alpha=False,
        annots=False,
    )
    if _pixmap_is_blank(pixmap, job.blank_dark_fraction):
        text = native.text
        return PageResult(
            page_index=page_index,
            page_number=page_index + 1,
            method="blank" if not text else "native",
            native_text=text,
            search_text=text,
            native_meaningful_chars=native.meaningful_chars,
            native_word_count=native.word_count,
            image_coverage=native.image_coverage,
            dpi=dpi,
            width_points=width,
            height_points=height,
            rotation=rotation,
            text_sha256=_text_digest(text),
            elapsed_seconds=time.monotonic() - started,
        )

    image_path = scratch_directory / f"page-{page_index + 1:08d}.png"
    try:
        pixmap.save(str(image_path))
        fast_result: TesseractResult | None = None
        best_result: TesseractResult | None = None
        if job.model_policy in {"fast", "fast_then_best"}:
            fast_result = _run_tesseract(
                image_path=image_path,
                scratch_directory=scratch_directory,
                executable=job.tesseract_executable,
                tessdata_directory=job.tessdata_fast,
                profile=profile,
                model_set="fast",
                dpi=dpi,
                timeout_seconds=job.tesseract_timeout_seconds,
                max_tsv_bytes=job.max_tsv_bytes,
                max_text_chars=job.max_text_chars_per_page,
            )
        if job.model_policy == "best" or (
            job.model_policy == "fast_then_best"
            and fast_result is not None
            and (
                fast_result.mean_confidence is None
                or fast_result.mean_confidence < job.retry_best_below_confidence
            )
        ):
            best_result = _run_tesseract(
                image_path=image_path,
                scratch_directory=scratch_directory,
                executable=job.tesseract_executable,
                tessdata_directory=job.tessdata_best,
                profile=profile,
                model_set="best",
                dpi=dpi,
                timeout_seconds=job.tesseract_timeout_seconds,
                max_tsv_bytes=job.max_tsv_bytes,
                max_text_chars=job.max_text_chars_per_page,
            )
        if fast_result is None and best_result is None:
            raise TesseractError("No OCR model was selected")
        chosen = (
            best_result if fast_result is None else _choose_ocr_result(fast_result, best_result)
        )
        assert chosen is not None
        if native.text and chosen.text:
            search_text = f"{native.text}\n\n{chosen.text}"
            method: Literal["ocr_fast", "ocr_best", "mixed"] = "mixed"
        else:
            search_text = chosen.text or native.text
            method = "ocr_best" if chosen.model_set == "best" else "ocr_fast"
        return PageResult(
            page_index=page_index,
            page_number=page_index + 1,
            method=method,
            native_text=native.text,
            ocr_text=chosen.text,
            search_text=search_text,
            native_meaningful_chars=native.meaningful_chars,
            native_word_count=native.word_count,
            image_coverage=native.image_coverage,
            ocr_confidence=chosen.mean_confidence,
            ocr_word_count=chosen.word_count,
            language_profile=profile.name,
            model_set=chosen.model_set,
            dpi=dpi,
            width_points=width,
            height_points=height,
            rotation=rotation,
            text_sha256=_text_digest(search_text),
            elapsed_seconds=time.monotonic() - started,
        )
    finally:
        image_path.unlink(missing_ok=True)


def _deterministic_sample(page_count: int, sample_pages: int) -> tuple[int, ...]:
    """Choose evenly spaced beginning/middle/end pages without reopening the PDF."""
    count = min(page_count, sample_pages)
    if count <= 0:
        return ()
    if count == 1:
        return ((page_count - 1) // 2,)
    pages = tuple(round(index * (page_count - 1) / (count - 1)) for index in range(count))
    # For count <= page_count the rounded sequence should already be unique, but keep
    # this defensive check explicit so a future sampling change cannot duplicate work.
    unique = tuple(dict.fromkeys(pages))
    if len(unique) != count:
        remaining = (page for page in range(page_count) if page not in unique)
        unique = (*unique, *tuple(remaining)[: count - len(unique)])
    return unique


def _requested_pages(
    page_count: int,
    requested: tuple[int, ...] | None,
    sample_pages: int | None,
) -> tuple[int, ...]:
    if requested is not None:
        pages = tuple(dict.fromkeys(requested))
    elif sample_pages is not None:
        pages = _deterministic_sample(page_count, sample_pages)
    else:
        pages = tuple(range(page_count))
    invalid = [page for page in pages if page >= page_count]
    if invalid:
        raise OcrWorkerError(
            f"Requested page indices exceed page_count={page_count}: {invalid[:10]}"
        )
    return pages


def _json_record(payload: Mapping[str, Any] | Any) -> str:
    if not isinstance(payload, Mapping):
        payload = asdict(payload)
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"


class _DurableJsonl:
    """Write recoverable page records and atomically publish a complete artefact."""

    def __init__(self, artifact_directory: Path, job_id: str) -> None:
        self.final_path = artifact_directory / f"{job_id}.jsonl"
        self.partial_path = artifact_directory / f"{job_id}.partial.jsonl"
        self._stream: Any | None = None

    def __enter__(self) -> _DurableJsonl:
        if self.final_path.exists() or self.partial_path.exists():
            raise OcrWorkerSafetyError(
                f"Worker artefact already exists for unique job_id: {self.final_path.name}"
            )
        self._stream = self.partial_path.open("w", encoding="utf-8", newline="\n")
        return self

    def write(self, payload: Mapping[str, Any] | Any) -> None:
        if self._stream is None:
            raise RuntimeError("JSONL stream is not open")
        self._stream.write(_json_record(payload))
        self._stream.flush()
        os.fsync(self._stream.fileno())

    def publish(self) -> None:
        if self._stream is None:
            raise RuntimeError("JSONL stream is not open")
        self._stream.flush()
        os.fsync(self._stream.fileno())
        self._stream.close()
        self._stream = None
        os.replace(self.partial_path, self.final_path)

    def __exit__(self, *_exc: object) -> None:
        if self._stream is not None:
            self._stream.close()
            self._stream = None


def _safe_error_detail(exc: BaseException) -> str:
    return str(exc).replace("\r", " ").replace("\n", " ")[:1_000]


def run_pdf_worker(job: PdfWorkerJob) -> WorkerReport:
    """Process one PDF locally and return a durable page-by-page JSONL artefact.

    The function is intended to be the entry point of a spawned, disposable process.
    It never imports or opens the corpus SQLite database and never mutates the source.
    """
    started = time.monotonic()
    source = _validate_source_path(job)
    artifact_directory = Path(
        _validate_managed_directory(job.artifact_directory, job.allowed_roots)
    )
    temp_parent = Path(_validate_managed_directory(job.temp_directory, job.allowed_roots))
    tesseract = os.path.abspath(job.tesseract_executable)
    if not Path(tesseract).is_file():
        raise OcrWorkerSafetyError(f"Tesseract executable not found: {tesseract}")
    if os.name == "nt" and not _is_windows_d_path(tesseract):
        raise OcrWorkerSafetyError("Tesseract executable must remain on D:\\")
    _assert_existing_chain_without_reparse(tesseract)
    profile = select_language_profile(source, job.language_profile)
    if job.model_policy in {"fast", "fast_then_best"}:
        _validate_profile_models(profile, job.tessdata_fast)
    if job.model_policy in {"best", "fast_then_best"}:
        _validate_profile_models(profile, job.tessdata_best)

    scratch = temp_parent / "corpus-these-ocr-worker" / job.job_id
    scratch.parent.mkdir(exist_ok=True)
    if scratch.exists():
        _assert_existing_chain_without_reparse(str(scratch))
        if any(scratch.iterdir()):
            raise OcrWorkerSafetyError(f"Worker scratch directory is not empty: {scratch}")
    else:
        scratch.mkdir()

    import pymupdf

    completed = 0
    failed = 0
    native_pages = 0
    ocr_pages = 0
    blank_pages = 0
    page_count = 0
    requested_pages: tuple[int, ...] = ()
    initial_identity: SourceIdentity | None = None
    source_sha256: str | None = None
    artifact = _DurableJsonl(artifact_directory, job.job_id)
    try:
        with LockedSourceHandle(source) as held_source, artifact:
            initial_identity = held_source.identity()
            _validate_identity(job, initial_identity)
            _validate_pdf_signature(held_source.read_prefix(1_024))
            source_sha256 = held_source.sha256()
            artifact.write(
                {
                    "record_type": "document_start",
                    "schema_version": JSONL_SCHEMA_VERSION,
                    "job_id": job.job_id,
                    "document_id": job.document_id,
                    "source_path": initial_identity.final_path,
                    "source_identity": asdict(initial_identity),
                    "source_sha256": source_sha256,
                    "language_profile": profile.name,
                    "model_policy": job.model_policy,
                    "ocr_policy": job.ocr_policy,
                    "pymupdf_version": getattr(pymupdf, "__version__", "unknown"),
                }
            )
            # Filename opening is intentional: passing a >2 GiB byte stream would copy the
            # document into RAM.  The held Win32 handle prevents cooperative replacement.
            with pymupdf.open(source) as document, LockedSourceHandle(source) as named_source:
                named_identity = named_source.identity()
                _validate_identity(job, named_identity)
                if not _same_identity(initial_identity, named_identity):
                    raise SourceChangedError(
                        "The path opened by PyMuPDF no longer identifies the locked source"
                    )
                if bool(document.needs_pass):
                    raise EncryptedPdfError(
                        "PDF requires a password; no password guessing is allowed"
                    )
                page_count = int(document.page_count)
                if page_count < 0 or page_count > job.max_document_pages:
                    raise OcrWorkerError(
                        f"PDF page_count={page_count} exceeds max_document_pages="
                        f"{job.max_document_pages}"
                    )
                requested_pages = _requested_pages(
                    page_count,
                    job.page_indices,
                    job.sample_pages,
                )
                for page_index in requested_pages:
                    try:
                        page = document.load_page(page_index)
                        result = _process_page(
                            page=page,
                            page_index=page_index,
                            job=job,
                            profile=profile,
                            scratch_directory=scratch,
                            pymupdf_module=pymupdf,
                        )
                    except (KeyboardInterrupt, SystemExit):
                        raise
                    except BaseException as exc:
                        result = PageResult(
                            page_index=page_index,
                            page_number=page_index + 1,
                            status="failed",
                            method="failed",
                            error_type=type(exc).__name__,
                            error_detail=_safe_error_detail(exc),
                        )
                    artifact.write(result)
                    if result.status == "failed":
                        failed += 1
                    else:
                        completed += 1
                        if result.method == "native":
                            native_pages += 1
                        elif result.method == "blank":
                            blank_pages += 1
                        elif result.method in {"ocr_fast", "ocr_best", "mixed"}:
                            ocr_pages += 1

                named_final_identity = named_source.identity()
                _validate_identity(job, named_final_identity)
                if not _same_identity(named_identity, named_final_identity):
                    raise SourceChangedError(
                        "The PyMuPDF source path identity changed during page processing"
                    )

            final_identity = held_source.identity()
            _validate_identity(job, final_identity)
            if not _same_identity(initial_identity, final_identity):
                raise SourceChangedError("Source identity changed while PDF pages were processed")
            status: Literal["completed", "partial", "failed"] = (
                "completed" if failed == 0 else "partial" if completed else "failed"
            )
            artifact.write(
                {
                    "record_type": "document_end",
                    "status": status,
                    "page_count": page_count,
                    "pages_requested": len(requested_pages),
                    "pages_completed": completed,
                    "pages_failed": failed,
                    "source_identity": asdict(final_identity),
                    "source_sha256": source_sha256,
                }
            )
            artifact.publish()
        if initial_identity is None or source_sha256 is None:
            raise OcrWorkerSafetyError("Worker source proof was not established")
        return WorkerReport(
            schema_version=JSONL_SCHEMA_VERSION,
            job_id=job.job_id,
            document_id=job.document_id,
            status=status,
            artifact_path=str(artifact.final_path),
            page_count=page_count,
            pages_requested=len(requested_pages),
            pages_completed=completed,
            pages_failed=failed,
            native_pages=native_pages,
            ocr_pages=ocr_pages,
            blank_pages=blank_pages,
            source_identity=initial_identity,
            source_sha256=source_sha256,
            language_profile=profile.name,
            elapsed_seconds=time.monotonic() - started,
        )
    finally:
        # Remove only exact, worker-owned files.  A non-empty directory is deliberately
        # retained for bounded forensic cleanup by the coordinator after a failure.
        with suppress(OSError):
            scratch.rmdir()


def iter_jsonl_records(path: str | Path) -> Iterator[dict[str, Any]]:
    """Read complete JSONL records, ignoring only a crash-truncated final line."""
    with Path(path).open("r", encoding="utf-8") as stream:
        lines = stream.readlines()
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except json.JSONDecodeError:
            if index == len(lines) - 1 and not line.endswith("\n"):
                break
            raise
        if not isinstance(value, dict):
            raise OcrWorkerError("JSONL worker record must be an object")
        yield value
