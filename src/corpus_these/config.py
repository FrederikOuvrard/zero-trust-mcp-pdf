"""Strict, Windows-aware configuration for the corpus foundation."""

from __future__ import annotations

import ntpath
import tomllib
import unicodedata
from collections.abc import Mapping
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class ConfigurationError(ValueError):
    """Raised when a configuration would violate a safety invariant."""


WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        "CONIN$",
        "CONOUT$",
        *(f"COM{number}" for number in range(1, 10)),
        *(f"LPT{number}" for number in range(1, 10)),
    }
)

APPROVED_SOURCE_NAMES = ("Thèse", "Thèse modèle")
REQUIRED_EXCLUDED_NAMES = (
    "Rédaction",
    "Anglais",
    "Cours",
    "Dossier de location",
    "Recettes",
    "Réinscription",
)
DRIVE_TEMP_NAMES = (".tmp.drivedownload", ".tmp.driveupload")
APPROVED_DRIVE_ROOT = r"D:\GoogleDrive"
APPROVED_MANAGED_ROOT = r"D:\TheseIA"
APPROVED_MANAGED_PATHS: Mapping[str, str] = MappingProxyType(
    {
        "index_database": r"D:\TheseIA\data\index\corpus.sqlite3",
        "search_database": r"D:\TheseIA\data\index\search.sqlite3",
        "ocr_store": r"D:\TheseIA\data\ocr-store",
        "temp_directory": r"D:\TheseIA\temp",
        "log_directory": r"D:\TheseIA\logs",
        "state_directory": r"D:\TheseIA\state",
    }
)
APPROVED_TOOL_PATHS: Mapping[str, str] = MappingProxyType(
    {
        "uv_executable": r"D:\TheseIA\runtimes\python-bin\uv.exe",
        "python_executable": r"D:\TheseIA\runtimes\venvs\corpus-these\Scripts\python.exe",
        "tesseract_executable": r"D:\TheseIA\runtimes\tesseract\tesseract.exe",
        "tessdata_fast": r"D:\TheseIA\models\tessdata-fast",
        "tessdata_best": r"D:\TheseIA\models\tessdata-best",
        "git_executable": r"D:\TheseIA\tools\Git\cmd\git.exe",
        "git_bash_executable": r"D:\TheseIA\tools\Git\bin\bash.exe",
        "tessdata_hash_manifest": r"D:\TheseIA\state\tessdata-sha256.csv",
    }
)


def normalize_windows_path(value: str) -> str:
    """Return a normalized absolute Windows path without touching the filesystem."""
    if not isinstance(value, str) or not value.strip():
        raise ConfigurationError("A non-empty Windows path is required")
    if value != value.strip():
        raise ConfigurationError("Windows paths cannot start or end with whitespace")
    raw = value.replace("/", "\\")
    if raw.startswith(("\\\\?\\", "\\\\.\\")):
        raise ConfigurationError("Windows device namespace prefixes are forbidden")
    if "\x00" in raw:
        raise ConfigurationError("NUL is forbidden in Windows paths")
    raw_parts = PureWindowsPath(raw).parts
    for component in raw_parts[1:]:
        if component in {".", ".."}:
            continue
        if component.endswith((" ", ".")):
            raise ConfigurationError(
                f"Windows path components cannot end with a space or dot: {component!r}"
            )
        if ":" in component:
            raise ConfigurationError(f"NTFS alternate data streams are forbidden: {component!r}")
        stem = component.split(".", maxsplit=1)[0].upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise ConfigurationError(f"Reserved Windows device name: {component!r}")
    normalized = ntpath.normpath(raw)
    parsed = PureWindowsPath(normalized)
    if not parsed.drive or not parsed.root:
        raise ConfigurationError(f"An absolute Windows path is required: {value!r}")
    return str(parsed)


def windows_drive(value: str) -> str:
    """Return a normalized drive identifier such as ``D:``."""
    return PureWindowsPath(normalize_windows_path(value)).drive.upper()


def windows_policy_key(value: str) -> str:
    """Return a Unicode-normalized key used only for configuration comparisons."""
    normalized = normalize_windows_path(value)
    return unicodedata.normalize("NFC", normalized).casefold()


def windows_child(parent: str, name: str) -> str:
    """Join one trusted policy component to an absolute Windows path."""
    return normalize_windows_path(str(PureWindowsPath(normalize_windows_path(parent)) / name))


def require_d_drive(value: str, label: str) -> str:
    """Reject managed paths that are not on the dedicated D drive."""
    normalized = normalize_windows_path(value)
    if windows_drive(normalized) != "D:":
        raise ConfigurationError(f"{label} must be located on D:\\, got {value!r}")
    if len(PureWindowsPath(normalized).parts) < 2:
        raise ConfigurationError(f"{label} cannot be the root of D:\\")
    return normalized


def require_approved_drive_root(value: str) -> str:
    """Pin phase 3 to the user-confirmed local mirror on the dedicated NVMe."""
    normalized = require_d_drive(value, "drive_root")
    if windows_policy_key(normalized) != windows_policy_key(APPROVED_DRIVE_ROOT):
        raise ConfigurationError(
            f"drive_root must exactly match the approved local mirror: {APPROVED_DRIVE_ROOT}"
        )
    return normalized


def require_exact_managed_path(value: str, label: str, approved: Mapping[str, str]) -> str:
    """Pin one output or tool to its canonical location below ``D:\\TheseIA``."""
    normalized = require_d_drive(value, label)
    expected = approved[label]
    if windows_policy_key(normalized) != windows_policy_key(expected):
        raise ConfigurationError(f"{label} must exactly match the managed path: {expected}")
    return expected


def expected_source_roots(drive_root: str) -> tuple[str, ...]:
    """Return the user-approved thesis branches for a configured Drive root."""
    root = require_approved_drive_root(drive_root)
    return tuple(windows_child(root, name) for name in APPROVED_SOURCE_NAMES)


def required_excluded_roots(drive_root: str) -> tuple[str, ...]:
    """Return the mandatory privacy exclusions, including both Drive temp layouts."""
    root = require_approved_drive_root(drive_root)
    excluded = [windows_child(root, name) for name in REQUIRED_EXCLUDED_NAMES]
    excluded.extend(windows_child(root, name) for name in DRIVE_TEMP_NAMES)
    if len(PureWindowsPath(root).parts) > 1:
        excluded.extend(normalize_windows_path(f"{root}{name}") for name in DRIVE_TEMP_NAMES)
    return tuple(excluded)


def is_windows_subpath(candidate: str, parent: str) -> bool:
    """Compare Windows paths case-insensitively without resolving or reading them."""
    child_norm = ntpath.normcase(normalize_windows_path(candidate))
    parent_norm = ntpath.normcase(normalize_windows_path(parent))
    try:
        return ntpath.commonpath([child_norm, parent_norm]) == parent_norm
    except ValueError:
        return False


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PathsConfig(StrictModel):
    drive_root: str
    source_roots: tuple[str, ...] = Field(default_factory=tuple)
    excluded_roots: tuple[str, ...] = Field(default_factory=tuple)
    index_database: str
    search_database: str
    ocr_store: str
    temp_directory: str
    log_directory: str
    state_directory: str

    @field_validator(
        "index_database",
        "search_database",
        "ocr_store",
        "temp_directory",
        "log_directory",
        "state_directory",
    )
    @classmethod
    def validate_managed_path(cls, value: str, info: Any) -> str:
        return require_exact_managed_path(value, info.field_name, APPROVED_MANAGED_PATHS)

    @field_validator("drive_root")
    @classmethod
    def validate_drive_root(cls, value: str) -> str:
        return require_approved_drive_root(value)

    @field_validator("source_roots", "excluded_roots")
    @classmethod
    def validate_corpus_policy_paths(cls, values: tuple[str, ...], info: Any) -> tuple[str, ...]:
        return tuple(require_d_drive(value, info.field_name) for value in values)

    @model_validator(mode="after")
    def keep_database_outside_drive(self) -> PathsConfig:
        managed_outputs = {
            "index_database": self.index_database,
            "search_database": self.search_database,
            "ocr_store": self.ocr_store,
            "temp_directory": self.temp_directory,
            "log_directory": self.log_directory,
            "state_directory": self.state_directory,
        }
        for label, managed_path in managed_outputs.items():
            if is_windows_subpath(managed_path, self.drive_root):
                raise ConfigurationError(
                    f"{label} must be outside Google Drive to protect source immutability"
                )
        databases = {
            "index_database": self.index_database,
            "search_database": self.search_database,
        }
        for label, database in databases.items():
            if not database.lower().endswith((".sqlite", ".sqlite3", ".db")):
                raise ConfigurationError(f"{label} must use .sqlite, .sqlite3, or .db")
        if windows_policy_key(self.index_database) == windows_policy_key(self.search_database):
            raise ConfigurationError("index_database and search_database must be distinct")
        outside_root = [
            source
            for source in self.source_roots
            if not is_windows_subpath(source, self.drive_root)
        ]
        if outside_root:
            raise ConfigurationError(f"source_roots must be inside drive_root: {outside_root}")
        if any(
            normalize_windows_path(source).casefold()
            == normalize_windows_path(self.drive_root).casefold()
            for source in self.source_roots
        ):
            raise ConfigurationError("source_roots must select a folder below drive_root")
        broad_d_roots = [
            source
            for source in self.source_roots
            if windows_drive(source) == "D:" and len(PureWindowsPath(source).parts) < 2
        ]
        if broad_d_roots:
            raise ConfigurationError("source_roots cannot select the whole physical D:\\ drive")

        source_keys = [windows_policy_key(path) for path in self.source_roots]
        excluded_keys = [windows_policy_key(path) for path in self.excluded_roots]
        if len(source_keys) != len(set(source_keys)):
            raise ConfigurationError("source_roots cannot contain duplicates")
        if len(excluded_keys) != len(set(excluded_keys)):
            raise ConfigurationError("excluded_roots cannot contain duplicates")

        approved_keys = tuple(
            windows_policy_key(path) for path in expected_source_roots(self.drive_root)
        )
        if tuple(source_keys) != approved_keys:
            raise ConfigurationError(
                "source_roots must exactly match the approved thesis corpus allowlist "
                "in canonical order: Thèse, Thèse modèle"
            )

        required_excluded_keys = {
            windows_policy_key(path) for path in required_excluded_roots(self.drive_root)
        }
        missing_exclusions = required_excluded_keys - set(excluded_keys)
        if missing_exclusions:
            raise ConfigurationError(
                "excluded_roots is missing one or more mandatory privacy exclusions"
            )

        for index, source in enumerate(self.source_roots):
            for other in self.source_roots[index + 1 :]:
                if is_windows_subpath(source, other) or is_windows_subpath(other, source):
                    raise ConfigurationError("source_roots cannot be nested")
            for excluded in self.excluded_roots:
                if is_windows_subpath(source, excluded) or is_windows_subpath(excluded, source):
                    raise ConfigurationError(
                        "source_roots and excluded_roots cannot overlap in either direction"
                    )
        return self


class ToolsConfig(StrictModel):
    uv_executable: str
    python_executable: str
    tesseract_executable: str
    tessdata_fast: str
    tessdata_best: str
    git_executable: str
    git_bash_executable: str
    tessdata_hash_manifest: str

    @field_validator("*")
    @classmethod
    def validate_tool_path(cls, value: str, info: Any) -> str:
        return require_exact_managed_path(value, info.field_name, APPROVED_TOOL_PATHS)


class RuntimeConfig(StrictModel):
    ocr_workers: int = Field(default=4, ge=1, le=16)
    tesseract_threads_per_worker: int = Field(default=1, ge=1, le=4)
    sqlite_writers: int = Field(default=1, ge=1, le=1)
    max_inflight_pages: int = Field(default=8, ge=1, le=64)
    gpu_workers: int = Field(default=0, ge=0, le=2)


class InventoryConfig(StrictModel):
    progress_interval_seconds: float = Field(default=5.0, ge=1.0, le=60.0)
    max_files: int = Field(default=2_000_000, ge=1, le=10_000_000)
    max_errors: int = Field(default=1_000, ge=1, le=100_000)


class PilotConfig(StrictModel):
    """Conservative limits for the explicit PDF extraction pilot."""

    max_documents: int = Field(default=12, ge=4, le=100)
    pages_per_document: int = Field(default=12, ge=4, le=100)
    max_total_pages: int = Field(default=144, ge=16, le=2_000)
    workers: int = Field(default=1, ge=1, le=2)
    worker_memory_gib: float = Field(default=4.0, ge=2.0, le=16.0)
    worker_timeout_seconds: int = Field(default=3_600, ge=60, le=14_400)
    tesseract_timeout_seconds: int = Field(default=300, ge=30, le=1_800)
    render_dpi: int = Field(default=300, ge=150, le=400)
    max_render_pixels: int = Field(default=25_000_000, ge=1_000_000, le=60_000_000)
    max_page_dimension: int = Field(default=32_768, ge=4_096, le=65_535)
    max_document_pages: int = Field(default=200_000, ge=1_000, le=1_000_000)
    max_worker_output_bytes: int = Field(default=1_048_576, ge=65_536, le=8_388_608)
    max_task_temp_mib: int = Field(default=512, ge=64, le=2_048)
    min_available_memory_gib: float = Field(default=16.0, ge=4.0, le=48.0)
    stop_available_memory_gib: float = Field(default=8.0, ge=2.0, le=32.0)
    native_min_characters: int = Field(default=80, ge=10, le=1_000)
    best_retry_confidence: float = Field(default=65.0, ge=0.0, le=100.0)
    chunk_characters: int = Field(default=1_400, ge=300, le=4_000)
    chunk_overlap: int = Field(default=180, ge=0, le=800)
    max_page_text_characters: int = Field(default=500_000, ge=10_000, le=2_000_000)
    progress_interval_seconds: float = Field(default=5.0, ge=1.0, le=60.0)

    @model_validator(mode="after")
    def validate_pilot_limits(self) -> PilotConfig:
        if self.chunk_overlap >= self.chunk_characters:
            raise ConfigurationError("chunk_overlap must be smaller than chunk_characters")
        if self.max_total_pages > self.max_documents * self.pages_per_document:
            raise ConfigurationError(
                "max_total_pages cannot exceed max_documents * pages_per_document"
            )
        if self.stop_available_memory_gib >= self.min_available_memory_gib:
            raise ConfigurationError(
                "stop_available_memory_gib must be smaller than min_available_memory_gib"
            )
        return self


class SafetyConfig(StrictModel):
    warn_free_percent: float = Field(default=25.0, gt=0, le=100)
    stop_free_percent: float = Field(default=20.0, gt=0, le=100)
    stop_free_gib: float = Field(default=500.0, gt=0)
    expected_fast_models: int = Field(default=28, ge=1)
    expected_best_models: int = Field(default=28, ge=1)
    minimum_sqlite_version: str = "3.51.3"
    expected_uv_version: str = "0.12.3"
    expected_tesseract_version: str = "5.5.0"

    @model_validator(mode="after")
    def validate_threshold_order(self) -> SafetyConfig:
        if self.warn_free_percent <= self.stop_free_percent:
            raise ConfigurationError("warn_free_percent must be greater than stop_free_percent")
        parse_version_tuple(self.minimum_sqlite_version)
        parse_version_tuple(self.expected_uv_version)
        parse_version_tuple(self.expected_tesseract_version)
        return self


class AppConfig(StrictModel):
    schema_version: int = Field(default=4, ge=4, le=4)
    paths: PathsConfig
    tools: ToolsConfig
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    inventory: InventoryConfig = Field(default_factory=InventoryConfig)
    pilot: PilotConfig = Field(default_factory=PilotConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)


def parse_version_tuple(value: str) -> tuple[int, ...]:
    """Parse a dotted numeric version for conservative minimum comparisons."""
    pieces = value.split(".")
    if not pieces or any(not piece.isdigit() for piece in pieces):
        raise ConfigurationError(f"Invalid numeric version: {value!r}")
    return tuple(int(piece) for piece in pieces)


def load_config(path: str | Path) -> AppConfig:
    """Load and strictly validate a TOML configuration file."""
    config_path = Path(path)
    with config_path.open("rb") as stream:
        payload = tomllib.load(stream)
    return AppConfig.model_validate(payload)
