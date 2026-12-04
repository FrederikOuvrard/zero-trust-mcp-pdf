from __future__ import annotations

from pathlib import Path

import apsw
import pytest

from corpus_these.config import AppConfig
from corpus_these.inventory import exact_path_bytes, opaque_id, root_policy_key
from corpus_these.pilot import PilotCandidate, PilotError, build_pilot_plan, source_path


def _candidate_database(
    path: Path,
    config: AppConfig,
    *,
    latest_status: str | None = None,
) -> None:
    connection = apsw.Connection(str(path))
    connection.execute("CREATE TABLE inventory_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute(
        "CREATE TABLE inventory_run(run_id TEXT, status TEXT, started_utc TEXT, finished_utc TEXT)"
    )
    connection.execute(
        "CREATE TABLE source_root(root_id TEXT, configured_path TEXT, enabled INTEGER)"
    )
    connection.execute(
        """
        CREATE TABLE document(
            document_id TEXT, root_id TEXT, relative_raw TEXT, name_nfc TEXT,
            size_bytes INTEGER, mtime_ns INTEGER, ctime_ns INTEGER,
            state TEXT, availability TEXT, extension TEXT
        )
        """
    )
    connection.execute("INSERT INTO inventory_run VALUES('completed-run', 'completed', '1', '2')")
    connection.execute("INSERT INTO inventory_meta VALUES('authoritative_run_id', 'completed-run')")
    if latest_status is not None:
        connection.execute(
            "INSERT INTO inventory_run VALUES('newer-run', ?, '3', NULL)",
            (latest_status,),
        )
        if latest_status == "completed":
            connection.execute(
                "UPDATE inventory_meta SET value='newer-run' WHERE key='authoritative_run_id'"
            )
    roots: list[tuple[str, str]] = []
    for root in config.paths.source_roots:
        root_id = opaque_id("root", root_policy_key(root))
        roots.append((root_id, root))
        connection.execute("INSERT INTO source_root VALUES(?, ?, 1)", (root_id, root))
    sizes = (
        1_000,
        12 * 1024**2,
        150 * 1024**2,
        2 * 1024**3,
    )
    hints = ("Latin", "Droit chinois", "Droit japonais", "Droit allemand")
    for index in range(18):
        root_id, _root = roots[index % len(roots)]
        relative = f"{hints[index % len(hints)]}\\document-{index:02d}.pdf"
        connection.execute(
            "INSERT INTO document VALUES(?, ?, ?, ?, ?, ?, ?, 'present', 'local', '.pdf')",
            (
                f"doc-{index:02d}",
                root_id,
                relative,
                f"document-{index:02d}.pdf",
                sizes[index % len(sizes)] + index,
                100 + index,
                90 + index,
            ),
        )
    connection.close()


def _insert_pdf(
    connection: apsw.Connection,
    config: AppConfig,
    *,
    document_id: str,
    relative_raw: str,
    size_bytes: int,
    root_index: int = 0,
) -> None:
    root = config.paths.source_roots[root_index]
    root_id = opaque_id("root", root_policy_key(root))
    connection.execute(
        "INSERT INTO document VALUES(?, ?, ?, ?, ?, ?, ?, 'present', 'local', '.pdf')",
        (
            document_id,
            root_id,
            relative_raw,
            relative_raw.rsplit("\\", maxsplit=1)[-1],
            size_bytes,
            10_000 + size_bytes,
            9_000 + size_bytes,
        ),
    )


def test_plan_is_deterministic_bounded_and_uses_only_metadata(
    tmp_path: Path, valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig.model_validate(valid_payload)
    database = tmp_path / "inventory.sqlite3"
    _candidate_database(database, config)

    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY),
    )
    first = build_pilot_plan(config)
    second = build_pilot_plan(config)

    assert first == second
    assert first.inventory_run_id == "completed-run"
    assert len(first.selected) == config.pilot.max_documents == 12
    assert {candidate.root_code for candidate in first.selected} == {
        "these",
        "modele",
    }
    assert sum(candidate.size_bytes >= 2 * 1024**3 for candidate in first.selected) == 1
    assert all(
        source_path(config, candidate).casefold().endswith(".pdf") for candidate in first.selected
    )


def test_plan_refuses_a_legacy_completed_run_without_authoritative_marker(
    tmp_path: Path, valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig.model_validate(valid_payload)
    database = tmp_path / "inventory.sqlite3"
    _candidate_database(database, config)
    connection = apsw.Connection(str(database))
    connection.execute("DELETE FROM inventory_meta WHERE key='authoritative_run_id'")
    connection.close()
    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY),
    )

    with pytest.raises(PilotError, match="lacks durable Google Drive synchronization"):
        build_pilot_plan(config)


def test_plan_uses_bounded_tokens_and_distinct_moderate_language_candidates(
    tmp_path: Path, valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig.model_validate(valid_payload)
    database = tmp_path / "inventory.sqlite3"
    _candidate_database(database, config)
    connection = apsw.Connection(str(database))
    connection.execute(
        "UPDATE document SET relative_raw='Doctrine\\generic-' || document_id || '.pdf'"
    )
    for document_id, relative_raw, size_bytes in (
        ("greek-small", r"Dictionnaires\Grec ancien\petit.pdf", 5 * 1024**2),
        ("greek-moderate", r"Dictionnaires\Grec ancien\Bailly.pdf", 50 * 1024**2),
        ("greek-large", r"Dictionnaires\Greek\grand.pdf", 500 * 1024**2),
        ("latin-small", r"Dictionnaires\Latin\petit.pdf", 7 * 1024**2),
        ("latin-moderate", r"Dictionnaires\Latin\Forcellini.pdf", 70 * 1024**2),
        ("latin-large", r"Dictionnaires\Latin\grand.pdf", 700 * 1024**2),
        ("chinese-real", r"Droit chinois\source.pdf", 30 * 1024**2),
        ("machine-false-positive", r"Informatique\machine juridique.pdf", 300 * 1024**2),
        ("japanese-real", r"Droit japonais\Kanayama.pdf", 40 * 1024**2),
        ("one-to-two-gib", r"Doctrine\volume moyen.pdf", 1536 * 1024**2),
        ("stress-exact", r"Doctrine\stress exact.pdf", 2 * 1024**3),
    ):
        _insert_pdf(
            connection,
            config,
            document_id=document_id,
            relative_raw=relative_raw,
            size_bytes=size_bytes,
        )
    connection.close()
    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY),
    )

    plan = build_pilot_plan(config)
    by_cohort = {candidate.cohort: candidate for candidate in plan.selected}

    assert len(plan.selected) == 12
    assert by_cohort["ancient-greek"].document_id == "greek-moderate"
    assert by_cohort["ancient-latin"].document_id == "latin-moderate"
    assert by_cohort["ancient-greek"].document_id != by_cohort["ancient-latin"].document_id
    assert by_cohort["chinese"].document_id == "chinese-real"
    assert by_cohort["chinese"].document_id != "machine-false-positive"
    assert by_cohort["japanese"].document_id == "japanese-real"
    assert by_cohort["stress-at-least-2gib"].document_id == "stress-exact"
    assert sum(candidate.size_bytes >= 2 * 1024**3 for candidate in plan.selected) == 1
    assert {
        "modele",
        "size-under-10mib",
        "size-10-to-100mib",
        "size-100mib-to-1gib",
        "size-1-to-2gib",
        "stress-at-least-2gib",
        "stable-fill",
    }.issubset(by_cohort)


def test_plan_never_exceeds_twelve_even_if_configuration_limit_is_higher(
    tmp_path: Path, valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    valid_payload["pilot"]["max_documents"] = 20
    config = AppConfig.model_validate(valid_payload)
    database = tmp_path / "inventory.sqlite3"
    _candidate_database(database, config)
    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY),
    )

    assert len(build_pilot_plan(config).selected) == 12


@pytest.mark.parametrize("latest_status", ("running", "interrupted", "partial", "abandoned"))
def test_plan_refuses_any_latest_inventory_that_is_not_completed(
    tmp_path: Path,
    valid_payload: dict,
    monkeypatch: pytest.MonkeyPatch,
    latest_status: str,
) -> None:
    config = AppConfig.model_validate(valid_payload)
    database = tmp_path / "inventory.sqlite3"
    _candidate_database(database, config, latest_status=latest_status)
    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY),
    )
    with pytest.raises(PilotError, match="latest inventory run is not completed"):
        build_pilot_plan(config)


def test_plan_rejects_unsafe_relative_inventory_path(
    tmp_path: Path, valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig.model_validate(valid_payload)
    database = tmp_path / "inventory.sqlite3"
    _candidate_database(database, config)
    connection = apsw.Connection(str(database))
    connection.execute(
        "UPDATE document SET relative_raw='..\\Cours\\secret.pdf' WHERE document_id='doc-00'"
    )
    connection.close()
    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY),
    )
    with pytest.raises(PilotError, match="unsafe relative path"):
        build_pilot_plan(config)


def test_exact_utf16_identity_remains_available_for_inventory_contract() -> None:
    raw = "Droit du nume\u0301rique\\source.pdf"
    assert exact_path_bytes(raw) != exact_path_bytes("Droit du numérique\\source.pdf")


def test_plan_rejects_nested_google_drive_temporary_component(
    tmp_path: Path, valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig.model_validate(valid_payload)
    database = tmp_path / "inventory.sqlite3"
    _candidate_database(database, config)
    connection = apsw.Connection(str(database))
    connection.execute(
        "UPDATE document SET relative_raw='Doctrine\\.tmp.driveupload\\secret.pdf' "
        "WHERE document_id='doc-00'"
    )
    connection.close()
    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY),
    )
    with pytest.raises(PilotError, match="temporary component"):
        build_pilot_plan(config)


def test_source_path_rejects_corrupt_root_id(valid_payload: dict) -> None:
    config = AppConfig.model_validate(valid_payload)
    candidate = PilotCandidate(
        document_id="doc",
        root_id="wrong",
        root_code="these",
        relative_raw=r"Doctrine\source.pdf",
        name="source.pdf",
        size_bytes=1,
        mtime_ns=1,
        ctime_ns=1,
        cohort="test",
    )
    with pytest.raises(PilotError, match="root_id"):
        source_path(config, candidate)


def test_plan_rejects_a_legacy_inventory_with_redaction_enabled(
    tmp_path: Path, valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig.model_validate(valid_payload)
    database = tmp_path / "inventory.sqlite3"
    _candidate_database(database, config)
    redaction = r"D:\GoogleDrive\Rédaction"
    connection = apsw.Connection(str(database))
    connection.execute(
        "INSERT INTO source_root VALUES(?, ?, 1)",
        (opaque_id("root", root_policy_key(redaction)), redaction),
    )
    connection.close()
    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: apsw.Connection(str(database), flags=apsw.SQLITE_OPEN_READONLY),
    )

    with pytest.raises(PilotError, match="exactly match the approved allowlist"):
        build_pilot_plan(config)


def test_pilot_fails_closed_before_database_access_if_redaction_is_reintroduced(
    valid_payload: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = AppConfig.model_validate(valid_payload)
    unsafe_paths = config.paths.model_copy(
        update={
            "source_roots": (
                *config.paths.source_roots,
                r"D:\GoogleDrive\Rédaction",
            )
        }
    )
    unsafe_config = config.model_copy(update={"paths": unsafe_paths})
    monkeypatch.setattr(
        "corpus_these.pilot._inventory_connection",
        lambda _path: (_ for _ in ()).throw(AssertionError("database access forbidden")),
    )

    with pytest.raises(PilotError, match="two approved branches"):
        build_pilot_plan(unsafe_config)


def test_source_path_rejects_retired_redaction_root_code(valid_payload: dict) -> None:
    config = AppConfig.model_validate(valid_payload)
    candidate = PilotCandidate(
        document_id="doc",
        root_id="legacy-root",
        root_code="redaction",
        relative_raw=r"Doctrine\source.pdf",
        name="source.pdf",
        size_bytes=1,
        mtime_ns=1,
        ctime_ns=1,
        cohort="test",
    )

    with pytest.raises(PilotError, match="Invalid approved root code"):
        source_path(config, candidate)
