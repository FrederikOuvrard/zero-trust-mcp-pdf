"""Deterministic, metadata-only planning for the explicit PDF extraction pilot."""

from __future__ import annotations

import ntpath
import os
import re
import unicodedata
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

from corpus_these.config import (
    DRIVE_TEMP_NAMES,
    AppConfig,
    expected_source_roots,
    required_excluded_roots,
    windows_policy_key,
)
from corpus_these.inventory import (
    InventoryError,
    InventoryProcessLock,
    authoritative_inventory_run_id,
    inventory_lock_path,
    opaque_id,
    root_policy_key,
    validate_managed_inventory_paths,
)


class PilotError(RuntimeError):
    """Raised when a pilot cannot be planned without weakening a safety invariant."""


@dataclass(frozen=True, slots=True)
class PilotCandidate:
    document_id: str
    root_id: str
    root_code: str
    relative_raw: str
    name: str
    size_bytes: int
    mtime_ns: int
    ctime_ns: int
    cohort: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class PilotPlan:
    inventory_run_id: str
    pdf_candidates: int
    pdf_bytes: int
    selected: tuple[PilotCandidate, ...]

    @property
    def selected_bytes(self) -> int:
        return sum(candidate.size_bytes for candidate in self.selected)

    def as_dict(self) -> dict[str, Any]:
        return {
            "inventory_run_id": self.inventory_run_id,
            "pdf_candidates": self.pdf_candidates,
            "pdf_bytes": self.pdf_bytes,
            "selected_bytes": self.selected_bytes,
            "selected": [candidate.as_dict() for candidate in self.selected],
        }


@dataclass(frozen=True, slots=True)
class _RawCandidate:
    document_id: str
    root_id: str
    root_code: str
    relative_raw: str
    name: str
    size_bytes: int
    mtime_ns: int
    ctime_ns: int


SPECIAL_COHORTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "ancient-greek",
        (
            "grec",
            "grecque",
            "greek",
            "bailly",
            "liddell",
            "montanari",
            "chantraine",
            "stephanus",
        ),
    ),
    (
        "ancient-latin",
        (
            "latin",
            "latine",
            "gaius",
            "gaïus",
            "forcellini",
            "du cange",
            "xii tables",
            "roman",
            "romain",
            "romaine",
        ),
    ),
    ("chinese", ("chinois", "chinoise", "chinese", "chine", "中文", "中国", "中國")),
    ("japanese", ("japonais", "japonaise", "japanese", "japon", "日本")),
)

SIZE_COHORTS: tuple[tuple[str, int, int | None], ...] = (
    ("size-under-10mib", 0, 10 * 1024**2),
    ("size-10-to-100mib", 10 * 1024**2, 100 * 1024**2),
    ("size-100mib-to-1gib", 100 * 1024**2, 1024**3),
    ("size-1-to-2gib", 1024**3, 2 * 1024**3),
)

ROOT_CODES = ("these", "modele")
_DRIVE_TEMP_KEYS = frozenset(name.casefold() for name in DRIVE_TEMP_NAMES)
_MAX_PILOT_DOCUMENTS = 12
_STRESS_THRESHOLD_BYTES = 2 * 1024**3
_TOKEN_PATTERN = re.compile(r"[^\W_]+", flags=re.UNICODE)


def _approved_root_bindings(config: AppConfig) -> dict[str, tuple[str, str]]:
    """Bind stable root codes to configured paths and their inventory identifiers.

    Configuration policy intentionally accepts Unicode-equivalent paths, so bindings are
    resolved by policy key rather than by raw spelling. This keeps citations and persisted
    runs stable across equivalent spellings of the two roots.
    """
    try:
        canonical_roots = expected_source_roots(config.paths.drive_root)
        configured_keys = tuple(windows_policy_key(root) for root in config.paths.source_roots)
        canonical_keys = tuple(windows_policy_key(root) for root in canonical_roots)
        excluded_keys = {windows_policy_key(root) for root in config.paths.excluded_roots}
        mandatory_excluded_keys = {
            windows_policy_key(root) for root in required_excluded_roots(config.paths.drive_root)
        }
    except ValueError as exc:
        raise PilotError("Configured corpus policy is invalid") from exc
    if configured_keys != canonical_keys:
        raise PilotError("Configured roots do not exactly match the two approved branches")
    if not mandatory_excluded_keys.issubset(excluded_keys):
        raise PilotError(
            "Configured roots are missing a mandatory privacy exclusion, including Rédaction"
        )

    configured = {windows_policy_key(root): root for root in config.paths.source_roots}
    bindings: dict[str, tuple[str, str]] = {}
    for root_code, canonical in zip(
        ROOT_CODES,
        canonical_roots,
        strict=True,
    ):
        try:
            root = configured[windows_policy_key(canonical)]
        except KeyError as exc:  # defensive: AppConfig normally enforces this set
            raise PilotError("Configured roots do not match the approved allowlist") from exc
        bindings[root_code] = (
            root,
            opaque_id("root", root_policy_key(root)),
        )
    return bindings


def _root_code(config: AppConfig, configured_root: str) -> str:
    configured_key = windows_policy_key(configured_root)
    for root_code, (approved, _root_id) in _approved_root_bindings(config).items():
        if configured_key == windows_policy_key(approved):
            return root_code
    raise PilotError("Inventory contains a source root outside the approved allowlist")


def validate_candidate_binding(config: AppConfig, candidate: PilotCandidate) -> str:
    """Return the approved root after validating a persisted candidate binding."""
    try:
        root, expected_root_id = _approved_root_bindings(config)[candidate.root_code]
    except KeyError as exc:
        raise PilotError(f"Invalid approved root code: {candidate.root_code}") from exc
    if candidate.root_id != expected_root_id:
        raise PilotError("Persisted pilot root_id does not match its approved root code")
    return root


def _safe_relative_path(value: str) -> str:
    """Validate an inventory relative path without resolving or touching the source."""
    if not value or value != value.strip():
        raise PilotError("Inventory contains an empty or whitespace-padded relative path")
    raw = value.replace("/", "\\")
    parsed = PureWindowsPath(raw)
    if parsed.is_absolute() or parsed.drive or parsed.root:
        raise PilotError("Inventory contains an absolute path where a relative path is required")
    if any(part in {"", ".", ".."} for part in parsed.parts):
        raise PilotError("Inventory contains an unsafe relative path component")
    if any(part.casefold() in _DRIVE_TEMP_KEYS for part in parsed.parts):
        raise PilotError("Inventory contains a forbidden Google Drive temporary component")
    if any(":" in part or part.endswith((" ", ".")) for part in parsed.parts):
        raise PilotError("Inventory contains an ambiguous Windows relative path")
    return str(parsed)


def _inventory_connection(database: Path) -> Any:
    import apsw

    if not database.is_file():
        raise PilotError(f"Completed inventory database not found: {database}")
    connection = apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("PRAGMA trusted_schema=OFF")
    return connection


def _load_candidates(config: AppConfig) -> tuple[str, list[_RawCandidate]]:
    connection = _inventory_connection(Path(config.paths.index_database))
    try:
        latest = next(
            connection.execute(
                "SELECT run_id, status FROM inventory_run "
                "ORDER BY started_utc DESC, rowid DESC LIMIT 1"
            ),
            None,
        )
        if latest is None:
            raise PilotError("No inventory run is available")
        if str(latest[1]) != "completed":
            raise PilotError(
                "The latest inventory run is not completed; resume or replace it before planning"
            )
        inventory_run_id = str(latest[0])
        if authoritative_inventory_run_id(connection) != inventory_run_id:
            raise PilotError(
                "The latest completed inventory lacks durable Google Drive synchronization "
                "confirmation; run a new confirmed inventory before planning"
            )

        bindings = _approved_root_bindings(config)
        expected_root_ids = {root_id for _root, root_id in bindings.values()}
        enabled_rows = list(
            connection.execute("SELECT root_id, configured_path FROM source_root WHERE enabled=1")
        )
        if {str(row[0]) for row in enabled_rows} != expected_root_ids:
            raise PilotError("Enabled inventory roots do not exactly match the approved allowlist")

        roots = {str(row[0]): str(row[1]) for row in enabled_rows}
        candidates: list[_RawCandidate] = []
        rows = connection.execute(
            """
            SELECT d.document_id, d.root_id, d.relative_raw, d.name_nfc,
                   d.size_bytes, d.mtime_ns, d.ctime_ns
            FROM document AS d
            JOIN source_root AS s ON s.root_id=d.root_id
            WHERE s.enabled=1 AND d.state='present' AND d.availability='local'
              AND lower(d.extension)='.pdf'
            ORDER BY d.document_id
            """
        )
        for row in rows:
            root_id = str(row[1])
            configured_root = roots.get(root_id)
            if configured_root is None:
                raise PilotError("A PDF candidate references a disabled inventory root")
            root_code = _root_code(config, configured_root)
            if root_id != bindings[root_code][1]:
                raise PilotError("Inventory root_id does not match its configured approved root")
            relative = _safe_relative_path(str(row[2]))
            candidates.append(
                _RawCandidate(
                    document_id=str(row[0]),
                    root_id=root_id,
                    root_code=root_code,
                    relative_raw=relative,
                    name=str(row[3]),
                    size_bytes=int(row[4]),
                    mtime_ns=int(row[5]),
                    ctime_ns=int(row[6]),
                )
            )
        return inventory_run_id, candidates
    except InventoryError as exc:
        raise PilotError(str(exc)) from exc
    finally:
        connection.close()


def _path_search_key(candidate: _RawCandidate) -> str:
    return unicodedata.normalize("NFC", candidate.relative_raw).casefold()


def _contains_unsegmented_cjk(value: str) -> bool:
    return any(
        "\u3400" <= character <= "\u4dbf"
        or "\u4e00" <= character <= "\u9fff"
        or "\u3040" <= character <= "\u30ff"
        for character in value
    )


def _component_tokens(value: str) -> tuple[tuple[str, ...], ...]:
    components = PureWindowsPath(value.replace("/", "\\")).parts
    return tuple(
        tuple(_TOKEN_PATTERN.findall(unicodedata.normalize("NFC", component).casefold()))
        for component in components
    )


def _special_match(candidate: _RawCandidate, hints: tuple[str, ...]) -> bool:
    """Match complete component tokens, except naturally unsegmented CJK hints."""
    key = _path_search_key(candidate)
    component_keys = tuple(
        unicodedata.normalize("NFC", component).casefold()
        for component in PureWindowsPath(key.replace("/", "\\")).parts
    )
    token_sequences = _component_tokens(key)
    for raw_hint in hints:
        hint = unicodedata.normalize("NFC", raw_hint).casefold()
        if _contains_unsegmented_cjk(hint):
            if any(hint in component for component in component_keys):
                return True
            continue
        hint_tokens = tuple(_TOKEN_PATTERN.findall(hint))
        if not hint_tokens:
            continue
        width = len(hint_tokens)
        if any(
            tokens[index : index + width] == hint_tokens
            for tokens in token_sequences
            for index in range(len(tokens) - width + 1)
        ):
            return True
    return False


def _pick_moderate(candidates: list[_RawCandidate]) -> _RawCandidate | None:
    eligible = [item for item in candidates if item.size_bytes < _STRESS_THRESHOLD_BYTES]
    if not eligible:
        return None
    ordered = sorted(eligible, key=lambda item: (item.size_bytes, item.document_id))
    return ordered[(len(ordered) - 1) // 2]


def _pick_near_midpoint(
    candidates: list[_RawCandidate], lower: int, upper: int
) -> _RawCandidate | None:
    if not candidates:
        return None
    midpoint = lower + (upper - lower) // 2
    return min(
        candidates,
        key=lambda item: (abs(item.size_bytes - midpoint), item.size_bytes, item.document_id),
    )


def _pick_smallest(candidates: list[_RawCandidate]) -> _RawCandidate | None:
    if not candidates:
        return None
    return min(candidates, key=lambda item: (item.size_bytes, item.document_id))


def _cohort_candidate(candidate: _RawCandidate, cohort: str) -> PilotCandidate:
    return PilotCandidate(
        document_id=candidate.document_id,
        root_id=candidate.root_id,
        root_code=candidate.root_code,
        relative_raw=candidate.relative_raw,
        name=candidate.name,
        size_bytes=candidate.size_bytes,
        mtime_ns=candidate.mtime_ns,
        ctime_ns=candidate.ctime_ns,
        cohort=cohort,
    )


def build_pilot_plan(config: AppConfig, *, hold_inventory_lock: bool = True) -> PilotPlan:
    """Return a deterministic stratified plan without opening any corpus document."""
    _approved_root_bindings(config)
    database = Path(config.paths.index_database)
    if os.name == "nt":
        validate_managed_inventory_paths(database, Path(config.paths.state_directory))
    lock = (
        InventoryProcessLock(inventory_lock_path(database))
        if hold_inventory_lock
        else nullcontext()
    )
    with lock:
        if os.name == "nt":
            validate_managed_inventory_paths(database, Path(config.paths.state_directory))
        inventory_run_id, candidates = _load_candidates(config)
    if not candidates:
        raise PilotError("The completed inventory contains no local PDF")

    selected: dict[str, PilotCandidate] = {}
    selection_limit = min(config.pilot.max_documents, _MAX_PILOT_DOCUMENTS)

    def add(candidate: _RawCandidate | None, cohort: str) -> None:
        if candidate is None or candidate.document_id in selected:
            return
        if len(selected) < selection_limit:
            selected[candidate.document_id] = _cohort_candidate(candidate, cohort)

    def available() -> list[_RawCandidate]:
        return [item for item in candidates if item.document_id not in selected]

    for cohort, hints in SPECIAL_COHORTS:
        add(
            _pick_moderate([item for item in available() if _special_match(item, hints)]),
            cohort,
        )

    for root_code in ("modele",):
        add(
            _pick_moderate([item for item in available() if item.root_code == root_code]),
            root_code,
        )

    for cohort, lower, upper in SIZE_COHORTS:
        if upper is None:  # defensive: bounded size cohorts must never select stress inputs
            raise PilotError(f"Unbounded regular size cohort: {cohort}")
        members = [
            item
            for item in available()
            if item.size_bytes >= lower and (upper is None or item.size_bytes < upper)
        ]
        add(_pick_near_midpoint(members, lower, upper), cohort)

    add(
        _pick_smallest(
            [item for item in available() if item.size_bytes >= _STRESS_THRESHOLD_BYTES]
        ),
        "stress-at-least-2gib",
    )

    if len(selected) < selection_limit:
        for candidate in sorted(
            (item for item in available() if item.size_bytes < _STRESS_THRESHOLD_BYTES),
            key=lambda item: item.document_id,
        ):
            add(candidate, "stable-fill")
            if len(selected) >= selection_limit:
                break

    return PilotPlan(
        inventory_run_id=inventory_run_id,
        pdf_candidates=len(candidates),
        pdf_bytes=sum(item.size_bytes for item in candidates),
        selected=tuple(selected.values()),
    )


def source_path(config: AppConfig, candidate: PilotCandidate) -> str:
    """Reconstruct a source path only from an approved root code and safe relative path."""
    root = validate_candidate_binding(config, candidate)
    relative = _safe_relative_path(candidate.relative_raw)
    joined = ntpath.normpath(ntpath.join(root, relative))
    root_prefix = f"{ntpath.normcase(ntpath.normpath(root))}\\"
    if not ntpath.normcase(joined).startswith(root_prefix):
        raise PilotError("Reconstructed source escaped its approved root")
    return joined
