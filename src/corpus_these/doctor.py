"""Non-destructive foundation diagnostics."""

from __future__ import annotations

import csv
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import stat
import struct
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass
from enum import StrEnum
from pathlib import Path

from corpus_these.config import (
    APPROVED_MANAGED_PATHS,
    APPROVED_MANAGED_ROOT,
    APPROVED_TOOL_PATHS,
    AppConfig,
    expected_source_roots,
    is_windows_subpath,
    normalize_windows_path,
    parse_version_tuple,
    required_excluded_roots,
    windows_drive,
    windows_policy_key,
)
from corpus_these.inventory import assert_no_reparse_components

GIB = 1024**3
HASH_CHUNK_SIZE = 8 * 1024 * 1024

EXPECTED_MODELS = frozenset(
    {
        "Fraktur",
        "Greek",
        "HanS",
        "HanS_vert",
        "HanT",
        "HanT_vert",
        "Japanese",
        "Japanese_vert",
        "Latin",
        "chi_sim",
        "chi_sim_vert",
        "chi_tra",
        "chi_tra_vert",
        "deu",
        "deu_latf",
        "ell",
        "eng",
        "enm",
        "fra",
        "frm",
        "grc",
        "ita",
        "ita_old",
        "jpn",
        "jpn_vert",
        "lat",
        "osd",
        "spa",
    }
)


class Status(StrEnum):
    PASS = "PASS"
    WARNING = "WARNING"
    FAIL = "FAIL"


@dataclass(frozen=True, slots=True)
class CheckResult:
    name: str
    status: Status
    detail: str


def diagnostic_exit_code(results: Iterable[CheckResult]) -> int:
    return 1 if any(result.status is Status.FAIL for result in results) else 0


def results_as_json(results: Iterable[CheckResult]) -> str:
    rows = [asdict(result) for result in results]
    for row in rows:
        row["status"] = str(row["status"])
    return json.dumps(rows, ensure_ascii=False, indent=2)


def sqlite_fts5_roundtrip(database_path: str | Path) -> tuple[str, int, str]:
    """Create a bounded WAL/FTS5 database and return its verification results."""
    import apsw

    connection = apsw.Connection(str(database_path))
    try:
        journal_mode = str(next(connection.execute("PRAGMA journal_mode=WAL"))[0]).lower()
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("CREATE VIRTUAL TABLE pages USING fts5(body)")
        connection.execute("INSERT INTO pages(body) VALUES (?)", ("gage hypotheque insolvabilite",))
        hit = int(
            next(
                connection.execute(
                    "SELECT count(*) FROM pages WHERE pages MATCH ?", ("hypotheque",)
                )
            )[0]
        )
        integrity = str(next(connection.execute("PRAGMA integrity_check"))[0]).lower()
        next(connection.execute("PRAGMA wal_checkpoint(TRUNCATE)"))
        return journal_mode, hit, integrity
    finally:
        connection.close()


def sha256_file(path: Path) -> str:
    """Hash a file incrementally so model validation never loads it into memory."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(HASH_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest().upper()


class FoundationDoctor:
    """Run bounded checks without traversing the corpus or opening a PDF."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def run(self) -> list[CheckResult]:
        if os.name != "nt":
            return [
                CheckResult(
                    "Operating system",
                    Status.FAIL,
                    "Phase 3 diagnostics are Windows-only; no filesystem probe was run",
                )
            ]
        results = [self.check_operating_system()]
        try:
            configuration_result = self.check_configuration()
        except Exception as exc:
            configuration_result = CheckResult(
                "Configuration safety", Status.FAIL, f"{type(exc).__name__}: {exc}"
            )
        results.append(configuration_result)
        if configuration_result.status is Status.FAIL:
            return results

        read_only_checks: tuple[Callable[[], CheckResult], ...] = (
            self.check_python,
            self.check_environment,
            self.check_uv,
            self.check_git,
            self.check_tesseract,
            self.check_fast_models,
            self.check_best_models,
            self.check_pymupdf,
            self.check_apsw,
            self.check_disk_space,
            self.check_hash_manifest,
            self.check_drive_root,
            self.check_source_roots,
        )
        for check in read_only_checks:
            try:
                results.append(check())
            except Exception as exc:
                results.append(
                    CheckResult(check.__name__, Status.FAIL, f"{type(exc).__name__}: {exc}")
                )
        if diagnostic_exit_code(results):
            return results

        mutating_checks: tuple[Callable[[], CheckResult], ...] = (
            self.check_fts5,
            self.check_write_access,
        )
        for check in mutating_checks:
            try:
                results.append(check())
            except Exception as exc:
                results.append(
                    CheckResult(check.__name__, Status.FAIL, f"{type(exc).__name__}: {exc}")
                )
        return results

    def check_operating_system(self) -> CheckResult:
        return CheckResult(
            "Operating system",
            Status.PASS,
            f"{platform.system()} {platform.release()} ({platform.machine()})",
        )

    def _corpus_policy_error(self) -> str | None:
        """Return a policy error before any configured corpus path is touched."""
        paths = self.config.paths
        try:
            source_keys = tuple(windows_policy_key(root) for root in paths.source_roots)
            approved_keys = tuple(
                windows_policy_key(root) for root in expected_source_roots(paths.drive_root)
            )
            excluded_keys = tuple(windows_policy_key(root) for root in paths.excluded_roots)
            required_keys = {
                windows_policy_key(root) for root in required_excluded_roots(paths.drive_root)
            }
        except Exception as exc:
            return f"Invalid corpus policy path: {type(exc).__name__}: {exc}"

        if source_keys != approved_keys:
            return (
                "Source roots do not exactly match the two approved branches: Thèse, Thèse modèle"
            )
        if len(excluded_keys) != len(set(excluded_keys)):
            return "Excluded roots contain duplicates"
        if not required_keys.issubset(excluded_keys):
            return "A mandatory privacy exclusion is missing, including Rédaction"
        for source in paths.source_roots:
            if any(
                is_windows_subpath(source, excluded) or is_windows_subpath(excluded, source)
                for excluded in paths.excluded_roots
            ):
                return "Source and excluded roots overlap"
        return None

    def check_configuration(self) -> CheckResult:
        paths = self.config.paths
        managed = tuple(getattr(paths, name) for name in APPROVED_MANAGED_PATHS)
        if any(
            normalize_windows_path(value) != normalize_windows_path(APPROVED_MANAGED_PATHS[name])
            for name, value in zip(APPROVED_MANAGED_PATHS, managed, strict=True)
        ):
            return CheckResult(
                "Configuration safety",
                Status.FAIL,
                "A managed output differs from its canonical D:\\TheseIA path",
            )

        if policy_error := self._corpus_policy_error():
            return CheckResult("Configuration safety", Status.FAIL, policy_error)

        source_paths = (paths.drive_root, *paths.source_roots)
        if any(windows_drive(path) == "C:" for path in source_paths):
            return CheckResult("Configuration safety", Status.FAIL, "A source path is on C:\\")

        tools = self.config.tools
        if any(
            normalize_windows_path(getattr(tools, name)) != normalize_windows_path(expected)
            for name, expected in APPROVED_TOOL_PATHS.items()
        ):
            return CheckResult(
                "Configuration safety",
                Status.FAIL,
                "A tool differs from its canonical D:\\TheseIA path",
            )
        resolved_managed = (
            Path(paths.index_database).resolve(strict=False),
            Path(paths.search_database).resolve(strict=False),
            Path(paths.ocr_store).resolve(strict=False),
            Path(paths.temp_directory).resolve(strict=False),
            Path(paths.log_directory).resolve(strict=False),
            Path(paths.state_directory).resolve(strict=False),
            Path(tools.uv_executable).resolve(strict=False),
            Path(tools.python_executable).resolve(strict=False),
            Path(tools.tesseract_executable).resolve(strict=False),
            Path(tools.tessdata_fast).resolve(strict=False),
            Path(tools.tessdata_best).resolve(strict=False),
            Path(tools.git_executable).resolve(strict=False),
            Path(tools.git_bash_executable).resolve(strict=False),
            Path(tools.tessdata_hash_manifest).resolve(strict=False),
            Path(r"D:\TheseIA\cache\uv").resolve(strict=False),
            Path(r"D:\TheseIA\cache\uv-python").resolve(strict=False),
            Path(r"D:\TheseIA\cache\pip").resolve(strict=False),
            Path(r"D:\TheseIA\cache\pycache").resolve(strict=False),
        )
        resolved_root = Path(APPROVED_MANAGED_ROOT).resolve(strict=True)
        if windows_drive(str(resolved_root)) != "D:" or normalize_windows_path(
            str(resolved_root)
        ) != normalize_windows_path(APPROVED_MANAGED_ROOT):
            return CheckResult(
                "Configuration safety",
                Status.FAIL,
                f"Managed root is a junction or alias: {resolved_root}",
            )
        escaped = [
            str(path)
            for path in resolved_managed
            if windows_drive(str(path)) != "D:"
            or not is_windows_subpath(str(path), str(resolved_root))
        ]
        if escaped:
            return CheckResult(
                "Configuration safety",
                Status.FAIL,
                f"A managed path resolves outside D:\\TheseIA (junction or alias): {escaped}",
            )

        resolved_drive = Path(paths.drive_root).resolve(strict=False)
        resolved_index = Path(paths.index_database).resolve(strict=False)
        resolved_search = Path(paths.search_database).resolve(strict=False)
        resolved_outputs = (
            resolved_index,
            resolved_search,
            Path(paths.ocr_store).resolve(strict=False),
            Path(paths.temp_directory).resolve(strict=False),
            Path(paths.log_directory).resolve(strict=False),
            Path(paths.state_directory).resolve(strict=False),
        )
        if any(is_windows_subpath(str(output), str(resolved_drive)) for output in resolved_outputs):
            return CheckResult(
                "Configuration safety",
                Status.FAIL,
                "A managed output physically resolves inside Google Drive",
            )
        resolved_fast = Path(tools.tessdata_fast).resolve(strict=False)
        resolved_best = Path(tools.tessdata_best).resolve(strict=False)
        if str(resolved_fast).casefold() == str(resolved_best).casefold():
            return CheckResult(
                "Configuration safety",
                Status.FAIL,
                "FAST and BEST tessdata directories resolve to the same location",
            )
        return CheckResult(
            "Configuration safety",
            Status.PASS,
            "Canonical managed paths physically resolve below D:\\TheseIA; "
            "SQLite is outside Google Drive",
        )

    def check_python(self) -> CheckResult:
        bits = struct.calcsize("P") * 8
        configured = normalize_windows_path(self.config.tools.python_executable)
        running = normalize_windows_path(sys.executable)
        base = normalize_windows_path(sys._base_executable)
        resolved_base = normalize_windows_path(str(Path(sys._base_executable).resolve(strict=True)))
        conditions = (
            sys.version_info[:2] == (3, 12),
            bits == 64,
            configured.casefold() == running.casefold(),
            base.casefold().startswith("d:\\theseia\\runtimes\\python\\"),
            resolved_base.casefold().startswith("d:\\theseia\\runtimes\\python\\"),
        )
        detail = (
            f"Python {platform.python_version()}, {bits}-bit, executable={sys.executable}, "
            f"base={sys._base_executable}, resolved_base={resolved_base}"
        )
        return CheckResult(
            "Python runtime", Status.PASS if all(conditions) else Status.FAIL, detail
        )

    def check_environment(self) -> CheckResult:
        expected = {
            "UV_CACHE_DIR": r"D:\TheseIA\cache\uv",
            "UV_PYTHON_CACHE_DIR": r"D:\TheseIA\cache\uv-python",
            "UV_PYTHON_INSTALL_DIR": r"D:\TheseIA\runtimes\python",
            "UV_PYTHON_BIN_DIR": r"D:\TheseIA\runtimes\python-bin",
            "UV_PROJECT_ENVIRONMENT": r"D:\TheseIA\runtimes\venvs\corpus-these",
            "UV_MANAGED_PYTHON": "1",
            "UV_PYTHON_DOWNLOADS": "never",
            "PIP_CACHE_DIR": r"D:\TheseIA\cache\pip",
            "PYTHONPYCACHEPREFIX": r"D:\TheseIA\cache\pycache",
            "XDG_CACHE_HOME": r"D:\TheseIA\cache\xdg",
            "TEMP": r"D:\TheseIA\temp",
            "TMP": r"D:\TheseIA\temp",
            "TMPDIR": r"D:\TheseIA\temp",
            "OMP_THREAD_LIMIT": "1",
        }
        mismatches = [
            f"{key}={os.environ.get(key)!r}"
            for key, value in expected.items()
            if os.environ.get(key, "").casefold() != value.casefold()
        ]
        if mismatches:
            return CheckResult("Process environment", Status.FAIL, "; ".join(mismatches))
        return CheckResult(
            "Process environment", Status.PASS, "Caches and temporary files point to D:\\"
        )

    @staticmethod
    def _run_tool(executable: str, *arguments: str, timeout: int = 30) -> str:
        path = Path(executable)
        if not path.is_file():
            raise FileNotFoundError(executable)
        completed = subprocess.run(
            [str(path), *arguments],
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
        )
        output = "\n".join(
            part.strip() for part in (completed.stdout, completed.stderr) if part.strip()
        )
        if completed.returncode != 0:
            raise RuntimeError(f"exit={completed.returncode}: {output[:500]}")
        return output

    def check_uv(self) -> CheckResult:
        output = self._run_tool(self.config.tools.uv_executable, "--version")
        first_line = output.splitlines()[0]
        tokens = first_line.split()
        version = tokens[1] if len(tokens) >= 2 and tokens[0].casefold() == "uv" else ""
        status = Status.PASS if version == self.config.safety.expected_uv_version else Status.FAIL
        return CheckResult(
            "uv",
            status,
            f"{first_line}; expected {self.config.safety.expected_uv_version}",
        )

    def check_git(self) -> CheckResult:
        git_output = self._run_tool(self.config.tools.git_executable, "--version")
        bash_output = self._run_tool(self.config.tools.git_bash_executable, "--version")
        return CheckResult(
            "Git and Git Bash",
            Status.PASS,
            f"{git_output.splitlines()[0]}; {bash_output.splitlines()[0]}",
        )

    def check_tesseract(self) -> CheckResult:
        output = self._run_tool(self.config.tools.tesseract_executable, "--version")
        first_line = output.splitlines()[0]
        expected = f"v{self.config.safety.expected_tesseract_version}"
        tokens = first_line.split()
        version = tokens[1] if len(tokens) >= 2 and tokens[0].casefold() == "tesseract" else ""
        status = (
            Status.PASS
            if version == expected or version.startswith(f"{expected}.")
            else Status.FAIL
        )
        return CheckResult("Tesseract", status, f"{first_line}; expected {expected}")

    def _check_models(self, directory: str, expected_count: int, label: str) -> CheckResult:
        model_dir = Path(directory)
        if not model_dir.is_dir():
            return CheckResult(label, Status.FAIL, f"Directory not found: {directory}")
        files = {path.stem for path in model_dir.glob("*.traineddata") if path.is_file()}
        missing = sorted(EXPECTED_MODELS - files)
        output = self._run_tool(
            self.config.tools.tesseract_executable,
            "--tessdata-dir",
            directory,
            "--list-langs",
        )
        listed = {
            line.strip()
            for line in output.splitlines()
            if line.strip() and not line.lower().startswith("list of available")
        }
        unlisted = sorted(EXPECTED_MODELS - listed)
        if len(files) != expected_count or missing or unlisted:
            detail = (
                f"files={len(files)}/{expected_count}; missing={missing or 'none'}; "
                f"not listed by Tesseract={unlisted or 'none'}"
            )
            return CheckResult(label, Status.FAIL, detail)
        return CheckResult(label, Status.PASS, f"{len(files)} models present and loadable")

    def check_fast_models(self) -> CheckResult:
        return self._check_models(
            self.config.tools.tessdata_fast,
            self.config.safety.expected_fast_models,
            "Tessdata FAST",
        )

    def check_best_models(self) -> CheckResult:
        return self._check_models(
            self.config.tools.tessdata_best,
            self.config.safety.expected_best_models,
            "Tessdata BEST",
        )

    def check_pymupdf(self) -> CheckResult:
        import pymupdf

        version = getattr(pymupdf, "__version__", importlib.metadata.version("PyMuPDF"))
        return CheckResult("PyMuPDF", Status.PASS, f"version {version}")

    def check_apsw(self) -> CheckResult:
        import apsw

        sqlite_version = apsw.sqlitelibversion()
        minimum = self.config.safety.minimum_sqlite_version
        status = (
            Status.PASS
            if parse_version_tuple(sqlite_version) >= parse_version_tuple(minimum)
            else Status.FAIL
        )
        return CheckResult(
            "APSW and SQLite",
            status,
            f"APSW {apsw.apswversion()}, SQLite {sqlite_version}, minimum {minimum}",
        )

    def check_fts5(self) -> CheckResult:
        if os.name != "nt":
            raise RuntimeError("The on-disk FTS5 probe is Windows-only")
        parent = Path(self.config.paths.index_database).parent
        database = parent / f".corpus-these-doctor-{uuid.uuid4().hex}.sqlite3"
        related = (database, Path(f"{database}-wal"), Path(f"{database}-shm"))
        try:
            journal_mode, hit, integrity = sqlite_fts5_roundtrip(database)
        finally:
            for path in related:
                path.unlink(missing_ok=True)
        if journal_mode != "wal" or hit != 1 or integrity != "ok":
            detail = f"journal={journal_mode}, hits={hit}, integrity={integrity}"
            return CheckResult("SQLite FTS5", Status.FAIL, detail)
        return CheckResult(
            "SQLite FTS5",
            Status.PASS,
            "D: WAL database, FTS5 insert/search, integrity check, and cleanup succeeded",
        )

    @staticmethod
    def _probe_writable(directory: Path) -> None:
        if not directory.is_dir():
            raise FileNotFoundError(str(directory))
        probe = directory / f".corpus-these-write-test-{uuid.uuid4().hex}.tmp"
        descriptor: int | None = None
        try:
            descriptor = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.write(descriptor, b"phase1")
            os.fsync(descriptor)
        finally:
            if descriptor is not None:
                os.close(descriptor)
            probe.unlink(missing_ok=True)

    def check_write_access(self) -> CheckResult:
        directories = (
            Path(self.config.paths.temp_directory),
            Path(self.config.paths.index_database).parent,
            Path(self.config.paths.search_database).parent,
            Path(self.config.paths.ocr_store),
            Path(self.config.paths.log_directory),
            Path(self.config.paths.state_directory),
        )
        for directory in directories:
            self._probe_writable(directory)
        return CheckResult(
            "D: write access",
            Status.PASS,
            "Temporary, index, OCR store, log, and state directories accepted a bounded probe",
        )

    def check_disk_space(self) -> CheckResult:
        usage = shutil.disk_usage(self.config.paths.temp_directory)
        free_gib = usage.free / GIB
        free_percent = usage.free / usage.total * 100
        detail = f"free={free_gib:.1f} GiB ({free_percent:.1f}%)"
        if (
            free_percent < self.config.safety.stop_free_percent
            or free_gib < self.config.safety.stop_free_gib
        ):
            return CheckResult("D: free space", Status.FAIL, detail)
        if free_percent < self.config.safety.warn_free_percent:
            return CheckResult("D: free space", Status.WARNING, detail)
        return CheckResult("D: free space", Status.PASS, detail)

    def check_hash_manifest(self) -> CheckResult:
        manifest = Path(self.config.tools.tessdata_hash_manifest)
        if not manifest.is_file() or manifest.stat().st_size == 0:
            return CheckResult("Tessdata SHA-256", Status.FAIL, f"Missing or empty: {manifest}")

        recorded: dict[str, str] = {}
        with manifest.open("r", encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            columns = {name.casefold(): name for name in (reader.fieldnames or [])}
            required = {"algorithm", "hash", "path"}
            if not required.issubset(columns):
                return CheckResult(
                    "Tessdata SHA-256",
                    Status.FAIL,
                    f"Manifest columns must contain {sorted(required)}",
                )
            for row in reader:
                algorithm = (row.get(columns["algorithm"]) or "").strip().upper()
                expected_hash = (row.get(columns["hash"]) or "").strip().upper()
                recorded_path = (row.get(columns["path"]) or "").strip()
                if algorithm != "SHA256" or len(expected_hash) != 64 or not recorded_path:
                    return CheckResult("Tessdata SHA-256", Status.FAIL, "Malformed manifest row")
                key = normalize_windows_path(recorded_path).casefold()
                if key in recorded:
                    return CheckResult(
                        "Tessdata SHA-256", Status.FAIL, f"Duplicate path: {recorded_path}"
                    )
                recorded[key] = expected_hash

        actual_files = sorted(
            (
                *Path(self.config.tools.tessdata_fast).glob("*.traineddata"),
                *Path(self.config.tools.tessdata_best).glob("*.traineddata"),
            ),
            key=lambda item: str(item).casefold(),
        )
        actual_keys = {normalize_windows_path(str(path)).casefold() for path in actual_files}
        expected_total = (
            self.config.safety.expected_fast_models + self.config.safety.expected_best_models
        )
        if len(actual_keys) != expected_total:
            return CheckResult(
                "Tessdata SHA-256",
                Status.FAIL,
                f"Expected {expected_total} distinct model paths, got {len(actual_keys)}",
            )
        if set(recorded) != actual_keys:
            return CheckResult(
                "Tessdata SHA-256",
                Status.FAIL,
                f"Manifest/files mismatch: manifest={len(recorded)}, files={len(actual_keys)}",
            )

        mismatches: list[str] = []
        for model in actual_files:
            key = normalize_windows_path(str(model)).casefold()
            if sha256_file(model) != recorded[key]:
                mismatches.append(model.name)
        if mismatches:
            return CheckResult(
                "Tessdata SHA-256",
                Status.FAIL,
                f"Hash mismatch: {', '.join(mismatches[:5])}",
            )
        return CheckResult(
            "Tessdata SHA-256",
            Status.PASS,
            f"{len(actual_files)} model hashes verified incrementally",
        )

    def check_drive_root(self) -> CheckResult:
        path = Path(self.config.paths.drive_root)
        if path.is_dir():
            return CheckResult(
                "Google Drive root",
                Status.PASS,
                f"Root exists; contents were not traversed: {path}",
            )
        return CheckResult(
            "Google Drive root",
            Status.WARNING,
            f"Root not found; contents were not traversed: {path}",
        )

    def check_source_roots(self) -> CheckResult:
        if policy_error := self._corpus_policy_error():
            return CheckResult("Corpus source roots", Status.FAIL, policy_error)
        if not self.config.paths.source_roots:
            return CheckResult(
                "Corpus source roots",
                Status.WARNING,
                "No source root is configured; no corpus was traversed",
            )
        invalid: list[str] = []
        for root in self.config.paths.source_roots:
            try:
                assert_no_reparse_components(root)
                info = os.lstat(root)
            except (OSError, RuntimeError) as exc:
                invalid.append(f"{root}: {type(exc).__name__}: {exc}")
                continue
            attributes = int(getattr(info, "st_file_attributes", 0))
            if not (stat.S_ISDIR(info.st_mode) or attributes & 0x10):
                invalid.append(f"{root}: not a directory")
        if invalid:
            return CheckResult("Corpus source roots", Status.FAIL, "; ".join(invalid))
        return CheckResult(
            "Corpus source roots",
            Status.PASS,
            f"Allowlisted roots={len(self.config.paths.source_roots)}; "
            f"mandatory exclusions={len(self.config.paths.excluded_roots)}; "
            "components validated without traversal",
        )
