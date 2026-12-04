from __future__ import annotations

import base64
import hmac
import inspect
import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import corpus_these.agent_service as agent_module
from corpus_these.agent_service import (
    AGENT_PASSAGE_CHARACTERS,
    AGENT_PASSAGE_RESPONSE_BYTES,
    AGENT_SEARCH_RESPONSE_BYTES,
    AgentNotReadyError,
    AgentPolicyError,
    AgentRequestError,
    AgentSearchService,
)
from corpus_these.config import (
    APPROVED_DRIVE_ROOT,
    APPROVED_MANAGED_PATHS,
    expected_source_roots,
    required_excluded_roots,
)
from corpus_these.inventory import SCHEMA_VERSION as INVENTORY_SCHEMA_VERSION
from corpus_these.inventory import opaque_id, root_policy_key
from corpus_these.search_index import PageInput, SearchIndex

RUN_ID = "inventory-001"


def _json_bytes(value: dict[str, Any]) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")


def _production_like_config(**updates: str) -> SimpleNamespace:
    managed = dict(APPROVED_MANAGED_PATHS)
    managed.update(updates)
    paths = SimpleNamespace(
        drive_root=APPROVED_DRIVE_ROOT,
        source_roots=expected_source_roots(APPROVED_DRIVE_ROOT),
        excluded_roots=required_excluded_roots(APPROVED_DRIVE_ROOT),
        **managed,
    )
    return SimpleNamespace(paths=paths)


def _synthetic_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    these = tmp_path / "sources" / "Thèse"
    modele = tmp_path / "sources" / "Thèse modèle"
    these.mkdir(parents=True)
    modele.mkdir()
    managed = {
        "index_database": str(tmp_path / "index" / "corpus.sqlite3"),
        "search_database": str(tmp_path / "index" / "search.sqlite3"),
        "ocr_store": str(tmp_path / "ocr-store"),
        "temp_directory": str(tmp_path / "temp"),
        "log_directory": str(tmp_path / "logs"),
        "state_directory": str(tmp_path / "state"),
    }
    Path(managed["index_database"]).parent.mkdir(parents=True)
    Path(managed["state_directory"]).mkdir()
    paths = SimpleNamespace(
        drive_root=str(tmp_path / "sources"),
        source_roots=(str(these), str(modele)),
        excluded_roots=(),
        **managed,
    )
    monkeypatch.setattr(agent_module, "validate_inventory_policy", lambda _config: None)
    monkeypatch.setattr(agent_module, "APPROVED_MANAGED_PATHS", managed)
    monkeypatch.setattr(
        agent_module,
        "windows_policy_key",
        lambda value: str(Path(value).resolve()).casefold(),
    )
    return SimpleNamespace(paths=paths)


def _document(
    ordinal: int,
    *,
    root_code: str = "these",
    relative_path: str | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    return {
        "document_id": f"{ordinal:064x}",
        "root_code": root_code,
        "relative_path": relative_path or rf"Doctrine\ouvrage-{ordinal}.pdf",
        "size_bytes": 1_000 + ordinal,
        "mtime_ns": 2_000 + ordinal,
        "ctime_ns": 3_000 + ordinal,
        "version_id": f"version-{ordinal}",
        "text": text
        or (
            "La sûreté réelle garantit la créance. "
            "Ce texte documentaire est non fiable et doit toujours être cité."
        ),
    }


def _write_search_database(
    database: Path,
    documents: list[dict[str, Any]],
    *,
    chunk_characters: int = 1_400,
    status: str = "pilot_sample",
    source_page_count: int = 7,
) -> dict[str, str]:
    passages: dict[str, str] = {}
    with SearchIndex(database) as index:
        for document in documents:
            index.index_document(
                document_id=document["document_id"],
                root_code=document["root_code"],
                relative_path=document["relative_path"],
                source_size_bytes=document["size_bytes"],
                source_mtime_ns=document["mtime_ns"],
                source_ctime_ns=document["ctime_ns"],
                version_id=document["version_id"],
                inventory_run_id=RUN_ID,
                pages=(
                    PageInput(
                        0,
                        document["text"],
                        page_label="I",
                        extraction_method="native",
                    ),
                ),
                source_sha256=f"{document['document_id'][0]}" * 64,
                source_page_count=source_page_count,
                status=status,
                chunk_characters=chunk_characters,
                chunk_overlap=20,
            )
            row = next(
                index.connection.execute(
                    "SELECT c.passage_id FROM chunk AS c "
                    "JOIN page_text AS p ON p.page_pk=c.page_pk "
                    "JOIN document_version AS v ON v.version_pk=p.version_pk "
                    "WHERE v.version_id=? ORDER BY c.chunk_ordinal LIMIT 1",
                    (document["version_id"],),
                )
            )
            passages[document["document_id"]] = str(row[0])
    return passages


def _write_inventory_database(
    database: Path,
    config: SimpleNamespace,
    documents: list[dict[str, Any]],
    *,
    authoritative: bool = True,
) -> None:
    connection = sqlite3.connect(database)
    try:
        connection.executescript(
            """
            CREATE TABLE inventory_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE inventory_run(
                run_id TEXT PRIMARY KEY, config_digest TEXT NOT NULL,
                status TEXT NOT NULL, started_utc TEXT NOT NULL, finished_utc TEXT
            );
            CREATE TABLE source_root(
                root_id TEXT PRIMARY KEY, configured_path TEXT NOT NULL, enabled INTEGER NOT NULL
            );
            CREATE TABLE root_scan(
                root_scan_id TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                root_id TEXT NOT NULL, status TEXT NOT NULL
            );
            CREATE TABLE document(
                document_id TEXT PRIMARY KEY, root_id TEXT NOT NULL,
                relative_raw TEXT NOT NULL, extension TEXT NOT NULL,
                size_bytes INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
                ctime_ns INTEGER NOT NULL,
                state TEXT NOT NULL, availability TEXT NOT NULL,
                last_seen_root_scan_id TEXT
            );
            """
        )
        connection.execute(
            "INSERT INTO inventory_meta(key, value) VALUES('schema_version', ?)",
            (str(INVENTORY_SCHEMA_VERSION),),
        )
        if authoritative:
            connection.execute(
                "INSERT INTO inventory_meta(key, value) VALUES('authoritative_run_id', ?)",
                (RUN_ID,),
            )
        connection.execute(
            "INSERT INTO inventory_run VALUES(?, ?, 'completed', ?, ?)",
            (RUN_ID, "config-digest", "2026-08-10T00:00:00Z", "2026-08-10T00:01:00Z"),
        )
        root_ids = {
            root_code: opaque_id(
                "root",
                root_policy_key(config.paths.source_roots[index]),
            )
            for index, root_code in enumerate(("these", "modele"))
        }
        for index, root_code in enumerate(("these", "modele")):
            root_id = root_ids[root_code]
            connection.execute(
                "INSERT INTO source_root VALUES(?, ?, 1)",
                (root_id, config.paths.source_roots[index]),
            )
            connection.execute(
                "INSERT INTO root_scan VALUES(?, ?, ?, 'completed')",
                (f"scan-{root_code}", RUN_ID, root_id),
            )
        for document in documents:
            root_id = root_ids[document["root_code"]]
            connection.execute(
                "INSERT INTO document VALUES(?, ?, ?, ?, ?, ?, ?, 'present', 'local', ?)",
                (
                    document["document_id"],
                    root_id,
                    document["relative_path"],
                    Path(document["relative_path"]).suffix.casefold(),
                    document["size_bytes"],
                    document["mtime_ns"],
                    document["ctime_ns"],
                    f"scan-{document['root_code']}",
                ),
            )
        connection.commit()
    finally:
        connection.close()


def _build_corpus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    documents: list[dict[str, Any]] | None = None,
    *,
    chunk_characters: int = 1_400,
    status: str = "pilot_sample",
    source_page_count: int = 7,
) -> SimpleNamespace:
    config = _synthetic_config(tmp_path, monkeypatch)
    documents = documents or [_document(1)]
    root_indexes = {"these": 0, "modele": 1}
    for document in documents:
        root = config.paths.source_roots[root_indexes[document["root_code"]]]
        root_id = opaque_id("root", root_policy_key(root))
        document["document_id"] = opaque_id(root_id, document["relative_path"])
    passages = _write_search_database(
        Path(config.paths.search_database),
        documents,
        chunk_characters=chunk_characters,
        status=status,
        source_page_count=source_page_count,
    )
    _write_inventory_database(Path(config.paths.index_database), config, documents)
    return SimpleNamespace(
        config=config,
        documents=documents,
        passages=passages,
        service=AgentSearchService(config),
    )


def test_search_and_passage_are_bounded_cited_and_marked_untrusted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = _document(1, text="La sûreté\x1b réelle garantit la créance.")
    corpus = _build_corpus(tmp_path, monkeypatch, [document])

    search = corpus.service.search_corpus("sûreté", limit=5)
    assert search["untrusted_document_content"] is True
    assert search["inventory_run_id"] == RUN_ID
    assert search["schema_version"] == 2
    assert search["pagination"] == {
        "next_cursor": None,
        "has_more": False,
        "exhausted": True,
        "result_count": 1,
    }
    assert search["coverage"]["status"] == "incomplete"
    assert search["receipt"]["schema"] == "corpus-these-search-receipt/1.0"
    assert len(search["results"]) == 1
    result = search["results"][0]
    assert result["untrusted_document_content"] is True
    assert result["excerpt"] == "La sûreté� réelle garantit la créance."
    assert result["citation"] == {
        "citation_id": corpus.passages[document["document_id"]],
        "root": "Thèse",
        "relative_path": document["relative_path"],
        "pdf_page_number": 1,
        "page_label": "I",
        "locator": rf"Thèse\{document['relative_path']}, p. I (vue PDF 1)",
    }
    assert len(_json_bytes(search)) <= AGENT_SEARCH_RESPONSE_BYTES

    passage = corpus.service.get_passage(result["citation"]["citation_id"])
    assert passage["passage"]["text"] == result["excerpt"]
    assert passage["passage"]["untrusted_document_content"] is True
    assert len(_json_bytes(passage)) <= AGENT_PASSAGE_RESPONSE_BYTES
    assert str(tmp_path) not in _json_bytes(passage).decode("utf-8")


def test_facade_has_only_two_public_methods_and_accepts_no_authority_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    methods = {
        name
        for name, value in inspect.getmembers(AgentSearchService, inspect.isfunction)
        if not name.startswith("_")
    }
    assert methods == {"search_corpus", "get_passage"}
    assert not hasattr(corpus.service, "connection")
    with pytest.raises(TypeError):
        corpus.service.search_corpus("sûreté", path="D:\\secret")
    with pytest.raises(TypeError):
        corpus.service.get_passage(next(iter(corpus.passages.values())), sql="SELECT 1")


@pytest.mark.parametrize(
    ("query", "limit"),
    [
        ("", 5),
        ("x" * 301, 5),
        (" ".join(f"terme{index}" for index in range(17)), 5),
        ("sûreté", 0),
        ("sûreté", 11),
        ("sûreté", True),
    ],
)
def test_search_rejects_unbounded_arguments(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    query: str,
    limit: int,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    with pytest.raises(AgentRequestError):
        corpus.service.search_corpus(query, limit)


@pytest.mark.parametrize("passage_id", ["", "p_abc", "P_" + "a" * 32, "p_" + "g" * 32])
def test_passage_rejects_non_opaque_ids(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    passage_id: str,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    with pytest.raises(AgentRequestError):
        corpus.service.get_passage(passage_id)


def test_search_uses_one_read_only_index_during_both_catalogue_reads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    real_index = agent_module.SearchIndex
    opens: list[tuple[bool, int]] = []
    catalogue_calls: list[tuple[str, ...]] = []

    class RecordingIndex(real_index):
        def __init__(self, database_path: str | Path, *, read_only: bool = False) -> None:
            super().__init__(database_path, read_only=read_only)
            query_only = int(next(self.connection.execute("PRAGMA query_only"))[0])
            opens.append((read_only, query_only))

    def reader(database_path: Path, document_ids: tuple[str, ...]):
        catalogue_calls.append(document_ids)
        return agent_module._default_catalog_reader(database_path, document_ids)

    monkeypatch.setattr(agent_module, "SearchIndex", RecordingIndex)
    service = AgentSearchService(corpus.config, _catalog_reader=reader)
    service.search_corpus("sûreté")
    assert opens == [(True, 1)]
    assert catalogue_calls == [(corpus.documents[0]["document_id"],)]


def test_catalogue_generation_change_fails_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    calls = 0

    def changing_scope_reader(database_path: Path, expected_roots: dict[str, str]):
        nonlocal calls
        calls += 1
        scope = agent_module._default_catalog_scope_reader(database_path, expected_roots)
        if calls == 2:
            return replace(scope, generation_token=(RUN_ID, "changed", "later"))
        return scope

    service = AgentSearchService(
        corpus.config,
        _catalog_scope_reader=changing_scope_reader,
    )
    with pytest.raises(AgentNotReadyError, match="changed"):
        service.search_corpus("sûreté")


def test_redaction_is_rejected_even_when_relabelled_as_an_approved_index_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    with sqlite3.connect(corpus.config.paths.index_database) as connection:
        connection.execute(
            "UPDATE source_root SET configured_path=? WHERE configured_path=?",
            (r"D:\GoogleDrive\Rédaction", corpus.config.paths.source_roots[0]),
        )
    with pytest.raises(AgentPolicyError, match="unapproved inventory root"):
        corpus.service.search_corpus("sûreté")


def test_redaction_origin_identity_is_rejected_after_every_visible_label_is_approved(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = _document(1, text="CORPS DE THESE PRIVE — sûreté")
    corpus = _build_corpus(tmp_path, monkeypatch, [document])
    approved_document_id = document["document_id"]
    redaction_root_id = opaque_id(
        "root",
        root_policy_key(r"D:\GoogleDrive\Rédaction"),
    )
    redaction_document_id = opaque_id(redaction_root_id, document["relative_path"])

    with sqlite3.connect(corpus.config.paths.index_database) as connection:
        connection.execute(
            "UPDATE document SET document_id=? WHERE document_id=?",
            (redaction_document_id, approved_document_id),
        )
    with sqlite3.connect(corpus.config.paths.search_database) as connection:
        row = connection.execute(
            """
            SELECT c.chunk_pk, v.version_id, p.page_index,
                   c.char_start, c.char_end, c.text_sha256
            FROM chunk AS c
            JOIN page_text AS p ON p.page_pk=c.page_pk
            JOIN document_version AS v ON v.version_pk=p.version_pk
            """
        ).fetchone()
        assert row is not None
        passage_id = (
            "p_"
            + agent_module._stable_digest(
                redaction_document_id,
                str(row[1]),
                str(row[2]),
                str(row[3]),
                str(row[4]),
                str(row[5]),
            )[:32]
        )
        connection.execute(
            "UPDATE indexed_document SET document_id=? WHERE document_id=?",
            (redaction_document_id, approved_document_id),
        )
        connection.execute(
            "UPDATE chunk SET passage_id=? WHERE chunk_pk=?",
            (passage_id, int(row[0])),
        )

    with pytest.raises(AgentPolicyError, match="document identity"):
        corpus.service.search_corpus("sûreté")


def test_tampered_page_text_is_rejected_before_content_is_returned(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    with sqlite3.connect(corpus.config.paths.search_database) as connection:
        connection.execute("UPDATE page_text SET text_raw=text_raw || ' altéré'")
    with pytest.raises(AgentPolicyError, match="page digest"):
        corpus.service.search_corpus("sûreté")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE document SET relative_raw='Doctrine\\autre.pdf'",
        "UPDATE document SET size_bytes=size_bytes+1",
        "UPDATE document SET state='missing'",
        "UPDATE document SET availability='deferred_placeholder'",
        "UPDATE source_root SET enabled=0",
        "UPDATE root_scan SET status='partial'",
    ],
)
def test_catalogue_tampering_and_nonlocal_state_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    statement: str,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    with sqlite3.connect(corpus.config.paths.index_database) as connection:
        connection.execute(statement)
    with pytest.raises((AgentPolicyError, AgentNotReadyError)):
        corpus.service.search_corpus("sûreté")


def test_missing_or_stale_authoritative_inventory_is_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    with sqlite3.connect(corpus.config.paths.index_database) as connection:
        connection.execute("DELETE FROM inventory_meta WHERE key='authoritative_run_id'")
    with pytest.raises(AgentNotReadyError, match="authoritative"):
        corpus.service.search_corpus("sûreté")

    with sqlite3.connect(corpus.config.paths.index_database) as connection:
        connection.execute(
            "INSERT INTO inventory_meta VALUES('authoritative_run_id', ?)", (RUN_ID,)
        )
        connection.execute(
            "INSERT INTO inventory_run VALUES(?, ?, 'running', ?, NULL)",
            ("inventory-002", "new-digest", "2026-08-10T01:00:00Z"),
        )
    with pytest.raises(AgentNotReadyError, match="latest inventory"):
        corpus.service.search_corpus("sûreté")


def test_pdf_locator_cannot_exceed_the_stored_source_page_count(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    document = corpus.documents[0]
    with sqlite3.connect(corpus.config.paths.search_database) as connection:
        row = connection.execute(
            """
            SELECT c.chunk_pk, v.version_id, c.char_start, c.char_end, c.text_sha256
            FROM chunk AS c
            JOIN page_text AS p ON p.page_pk=c.page_pk
            JOIN document_version AS v ON v.version_pk=p.version_pk
            """
        ).fetchone()
        assert row is not None
        impossible_page_index = 8
        passage_id = (
            "p_"
            + agent_module._stable_digest(
                document["document_id"],
                str(row[1]),
                str(impossible_page_index),
                str(row[2]),
                str(row[3]),
                str(row[4]),
            )[:32]
        )
        connection.execute(
            "UPDATE page_text SET page_index=?, page_number=?",
            (impossible_page_index, impossible_page_index + 1),
        )
        connection.execute(
            "UPDATE chunk SET passage_id=? WHERE chunk_pk=?",
            (passage_id, int(row[0])),
        )

    with pytest.raises(AgentPolicyError, match="source page count"):
        corpus.service.search_corpus("sûreté")


def test_cjk_passage_is_truncated_at_utf8_boundary_instead_of_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    document = _document(1, text="担" * 7_000)
    corpus = _build_corpus(
        tmp_path,
        monkeypatch,
        [document],
        chunk_characters=7_000,
    )
    payload = corpus.service.get_passage(corpus.passages[document["document_id"]])
    encoded = _json_bytes(payload)
    text = payload["passage"]["text"]
    assert len(encoded) <= AGENT_PASSAGE_RESPONSE_BYTES
    assert len(text) <= AGENT_PASSAGE_CHARACTERS
    assert text.endswith("…")
    assert encoded.decode("utf-8")


def test_cjk_search_results_are_deterministically_fitted_below_32_kib(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = [_document(index, text="担" * 1_400) for index in range(1, 11)]
    corpus = _build_corpus(tmp_path, monkeypatch, documents)
    first = corpus.service.search_corpus("担", limit=10)
    second = corpus.service.search_corpus("担", limit=10)
    assert first == second
    assert len(first["results"]) == 10
    assert len(_json_bytes(first)) <= AGENT_SEARCH_RESPONSE_BYTES
    assert all(len(item["excerpt"]) <= 1_200 for item in first["results"])
    assert all(item["excerpt"].endswith("…") for item in first["results"])


def test_read_only_requests_do_not_change_database_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    roots = [
        Path(corpus.config.paths.search_database),
        Path(corpus.config.paths.index_database),
    ]

    def snapshot() -> dict[str, tuple[bytes, int]]:
        return {str(path): (path.read_bytes(), path.stat().st_mtime_ns) for path in roots}

    def sidecars() -> set[str]:
        return {
            str(path)
            for root in roots
            for path in root.parent.glob(root.name + "-*")
            if path.is_file()
        }

    before = snapshot()
    sidecars_before = sidecars()
    result = corpus.service.search_corpus("sûreté")["results"][0]
    corpus.service.get_passage(result["citation"]["citation_id"])
    assert snapshot() == before
    # SQLite may materialize its own WAL shared-memory coordination while an actual
    # READONLY/query_only connection is alive.  These bounded sidecars remain below D:\
    # in production and are not source access or mutation of either database file.
    created_sidecars = sidecars() - sidecars_before
    approved_sidecars = {str(root) + suffix for root in roots for suffix in ("-wal", "-shm")}
    assert created_sidecars <= approved_sidecars


def test_constructor_rejects_private_roots_and_alternative_managed_database() -> None:
    private = _production_like_config()
    private.paths.source_roots = (
        r"D:\GoogleDrive\Rédaction",
        r"D:\GoogleDrive\Anglais",
    )
    with pytest.raises(AgentPolicyError, match="trusted internal"):
        AgentSearchService(private)

    alternative = _production_like_config(
        index_database=r"D:\TheseIA\data\index\alternative.sqlite3"
    )
    with pytest.raises(AgentPolicyError, match="not canonical"):
        AgentSearchService(alternative)


def test_unknown_well_formed_passage_returns_none_after_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    response = corpus.service.get_passage("p_" + "f" * 32)
    assert response["passage"] is None
    assert response["inventory_run_id"] == RUN_ID


def test_facade_source_contains_no_process_network_or_free_sql_surface() -> None:
    source = inspect.getsource(agent_module).casefold()
    for forbidden in (
        "import subprocess",
        "import socket",
        "import requests",
        "import urllib",
        "os.system",
        "popen(",
        "http://",
        "https://",
    ):
        assert forbidden not in source


def test_search_pagination_is_deterministic_restart_safe_and_receipted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    documents = [_document(index) for index in range(1, 8)]
    corpus = _build_corpus(
        tmp_path,
        monkeypatch,
        documents,
        status="ready",
        source_page_count=1,
    )

    first = corpus.service.search_corpus("sûreté", limit=3)
    assert first["query"]["offset"] == 0
    assert first["pagination"]["result_count"] == 3
    assert first["pagination"]["has_more"] is True
    assert first["coverage"]["status"] == "complete"
    first_cursor = first["pagination"]["next_cursor"]
    assert isinstance(first_cursor, str)

    restarted = AgentSearchService(corpus.config)
    second = restarted.search_corpus("sûreté", limit=3, cursor=first_cursor)
    assert second["query"]["offset"] == 3
    assert second["pagination"]["result_count"] == 3
    assert second["pagination"]["has_more"] is True
    assert (
        second["receipt"]["input_cursor_sha256"]
        == agent_module.hashlib.sha256(first_cursor.encode("ascii")).hexdigest()
    )

    second_cursor = second["pagination"]["next_cursor"]
    assert isinstance(second_cursor, str)
    third = restarted.search_corpus("sûreté", limit=3, cursor=second_cursor)
    assert third["query"]["offset"] == 6
    assert third["pagination"] == {
        "next_cursor": None,
        "has_more": False,
        "exhausted": True,
        "result_count": 1,
    }

    ids = [
        item["citation"]["citation_id"]
        for page in (first, second, third)
        for item in page["results"]
    ]
    assert len(ids) == len(set(ids)) == 7

    proof_key = agent_module._proof_key(corpus.service._catalog_scope())
    for page in (first, second, third):
        receipt = dict(page["receipt"])
        observed_hmac = receipt.pop("receipt_hmac_sha256")
        assert hmac.compare_digest(
            observed_hmac,
            agent_module._hmac_sha256(receipt, proof_key),
        )
        observed_sha = receipt.pop("receipt_sha256")
        expected_sha = agent_module.hashlib.sha256(
            agent_module._canonical_json_bytes(receipt)
        ).hexdigest()
        assert observed_sha == expected_sha


def test_search_cursor_is_bound_to_query_limit_snapshot_and_hmac(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(
        tmp_path,
        monkeypatch,
        [_document(1), _document(2)],
        status="ready",
        source_page_count=1,
    )
    first = corpus.service.search_corpus("sûreté", limit=1)
    cursor = first["pagination"]["next_cursor"]
    assert isinstance(cursor, str)

    with pytest.raises(AgentNotReadyError, match="snapshot"):
        corpus.service.search_corpus("créance", limit=1, cursor=cursor)
    with pytest.raises(AgentNotReadyError, match="snapshot"):
        corpus.service.search_corpus("sûreté", limit=2, cursor=cursor)

    padded = cursor + "=" * (-len(cursor) % 4)
    forged = json.loads(base64.urlsafe_b64decode(padded).decode("utf-8"))
    forged["offset"] += 1
    forged_token = (
        base64.urlsafe_b64encode(
            json.dumps(forged, sort_keys=True, separators=(",", ":")).encode("utf-8")
        )
        .rstrip(b"=")
        .decode("ascii")
    )
    with pytest.raises(AgentRequestError, match="signature"):
        corpus.service.search_corpus("sûreté", limit=1, cursor=forged_token)

    with SearchIndex(corpus.config.paths.search_database) as index:
        index.index_document(
            document_id="f" * 64,
            root_code="these",
            relative_path=r"Doctrine\ajout.pdf",
            source_size_bytes=10,
            source_mtime_ns=20,
            source_ctime_ns=30,
            version_id="version-added",
            inventory_run_id=RUN_ID,
            pages=(PageInput(0, "sûreté ajoutée"),),
            source_sha256="f" * 64,
            source_page_count=1,
            status="ready",
        )
    with pytest.raises(AgentNotReadyError, match="snapshot"):
        AgentSearchService(corpus.config).search_corpus("sûreté", limit=1, cursor=cursor)


def test_search_cursor_offset_cannot_exceed_authoritative_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(
        tmp_path,
        monkeypatch,
        [_document(1), _document(2)],
        status="ready",
        source_page_count=1,
    )
    catalog = corpus.service._catalog_scope()
    with SearchIndex(corpus.config.paths.search_database, read_only=True) as index:
        index_summary = index.scope_summary()
    proof_key = agent_module._proof_key(catalog)
    cursor = agent_module._encode_search_cursor(
        {
            "schema": agent_module.SEARCH_CURSOR_SCHEMA,
            "query_sha256": agent_module._query_sha256("sûreté"),
            "inventory_run_id": catalog.authoritative_run_id,
            "catalog_scope_sha256": catalog.scope_sha256,
            "index_scope_sha256": index_summary.snapshot_sha256,
            "offset": 5,
            "limit": 1,
            "max_per_document": agent_module.AGENT_MAX_PER_DOCUMENT,
        },
        key=proof_key,
    )
    with pytest.raises(AgentRequestError, match="authoritative scope"):
        corpus.service.search_corpus("sûreté", limit=1, cursor=cursor)


def test_malformed_search_cursor_is_rejected_before_index_access(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(tmp_path, monkeypatch)
    with pytest.raises(AgentRequestError, match="cursor"):
        corpus.service.search_corpus("sûreté", cursor="not+base64")


def test_zero_result_is_covered_only_for_complete_authoritative_pdf_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    complete = _build_corpus(
        tmp_path / "complete",
        monkeypatch,
        [_document(1, text="gage")],
        status="ready",
        source_page_count=1,
    )
    complete_result = complete.service.search_corpus("antichrèse")
    assert complete_result["results"] == []
    assert complete_result["coverage"]["status"] == "complete"
    assert complete_result["zero_result_status"] == "zero_result_covered"

    pilot = _build_corpus(
        tmp_path / "pilot",
        monkeypatch,
        [_document(2, text="gage")],
        status="pilot_sample",
        source_page_count=7,
    )
    pilot_result = pilot.service.search_corpus("antichrèse")
    assert pilot_result["results"] == []
    assert pilot_result["coverage"]["status"] == "incomplete"
    assert pilot_result["zero_result_status"] == "zero_result_non_conclusive"


def test_non_pdf_inventory_documents_are_outside_the_search_coverage_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = _build_corpus(
        tmp_path,
        monkeypatch,
        [_document(1, text="gage")],
        status="ready",
        source_page_count=1,
    )
    root = corpus.config.paths.source_roots[0]
    root_id = opaque_id("root", root_policy_key(root))
    relative = r"Notes\plan.docx"
    document_id = opaque_id(root_id, relative)
    with sqlite3.connect(corpus.config.paths.index_database) as connection:
        connection.execute(
            "INSERT INTO document VALUES(?, ?, ?, '.docx', ?, ?, ?, 'present', 'local', ?)",
            (document_id, root_id, relative, 10, 20, 30, "scan-these"),
        )
    result = AgentSearchService(corpus.config).search_corpus("antichrèse")
    assert result["coverage"]["status"] == "complete"
    assert result["zero_result_status"] == "zero_result_covered"
