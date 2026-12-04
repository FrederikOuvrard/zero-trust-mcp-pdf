from __future__ import annotations

import ntpath
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

import corpus_these.search_index as search_module
from corpus_these.search_index import (
    MAX_QUERY_CHARACTERS,
    SEARCH_SCHEMA_VERSION,
    PageInput,
    SearchIndex,
    SearchIndexError,
    SearchQualityRegressionError,
    SearchQueryError,
    SearchReadOnlyError,
    SearchSafetyError,
    cjk_index_terms,
    fold_search_text,
    iter_chunks,
    search_lock_path,
    search_sidecar_paths,
    validate_search_database_path,
)


def index_one(
    index: SearchIndex,
    *,
    document_id: str = "doc-1",
    version_id: str = "version-1",
    inventory_run_id: str = "inventory-1",
    relative_path: str = r"Doctrine\ouvrage.pdf",
    source_size_bytes: int = 1234,
    source_mtime_ns: int = 42,
    source_ctime_ns: int = 43,
    pages: tuple[PageInput, ...],
) -> None:
    index.index_document(
        document_id=document_id,
        root_code="these",
        relative_path=relative_path,
        source_size_bytes=source_size_bytes,
        source_mtime_ns=source_mtime_ns,
        source_ctime_ns=source_ctime_ns,
        version_id=version_id,
        inventory_run_id=inventory_run_id,
        source_sha256="a" * 64,
        pages=pages,
        chunk_characters=300,
        chunk_overlap=40,
    )


def test_separate_search_schema_stores_relative_paths_and_page_citations(tmp_path: Path) -> None:
    database = tmp_path / "search.sqlite3"
    with SearchIndex(database) as index:
        index_one(
            index,
            pages=(
                PageInput(0, "Première page sans le terme recherché."),
                PageInput(
                    1,
                    "La dépossession effective garantit ici la publicité du gage.",
                    page_label="107",
                    extraction_method="ocr",
                    ocr_confidence=91.5,
                ),
            ),
        )
        hits = index.search("dépossession effective")
        assert len(hits) == 1
        hit = hits[0]
        assert hit.pdf_page_index == 1
        assert hit.pdf_page_number == 2
        assert hit.page_label == "107"
        assert hit.locator == r"Doctrine\ouvrage.pdf, p. 107 (vue PDF 2)"
        assert hit.relative_path == r"Doctrine\ouvrage.pdf"
        assert hit.inventory_run_id == "inventory-1"
        assert hit.ocr_confidence == 91.5
        assert not hit.relative_path.startswith("D:")
        passage = index.get_passage(hit.passage_id)
        assert passage is not None
        assert passage.inventory_run_id == "inventory-1"
        assert "dépossession effective" in passage.text
        index.integrity_check()

    raw_database = database.read_bytes()
    assert b"D:\\GoogleDrive" not in raw_database


def test_public_example_in_memory_index_opens_no_database_file() -> None:
    with SearchIndex.in_memory() as index:
        databases = list(index.connection.execute("PRAGMA database_list"))
        assert [(name, path) for _, name, path in databases] == [("main", "")]
        index_one(index, pages=(PageInput(0, "Public citation."),))
        assert index.search("citation")[0].pdf_page_number == 1


def test_trailing_newline_does_not_emit_overlapping_copies_of_the_last_chunk() -> None:
    text = "The passage ends here."
    assert list(iter_chunks(text + "\r\n")) == [(0, len(text))]


def test_chunks_are_deterministic_bounded_and_never_cross_pages(tmp_path: Path) -> None:
    text = ("alpha beta gamma. " * 100).strip()
    ranges = list(iter_chunks(text, target_characters=300, overlap=40))
    assert ranges == list(iter_chunks(text, target_characters=300, overlap=40))
    assert ranges[0][0] == 0
    assert ranges[-1][1] == len(text)
    assert all(0 <= start < end <= len(text) for start, end in ranges)

    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(
            index,
            pages=(
                PageInput(0, text + " marqueurpagezero"),
                PageInput(1, "marqueurpageun " + text),
            ),
        )
        zero = index.search("marqueurpagezero")[0]
        one = index.search("marqueurpageun")[0]
        assert zero.pdf_page_index == 0
        assert one.pdf_page_index == 1
        zero_passage = index.get_passage(zero.passage_id)
        assert zero_passage is not None
        assert "marqueurpageun" not in zero_passage.text


def test_latin_ligatures_and_polytonic_greek_have_folded_fallback(tmp_path: Path) -> None:
    assert fold_search_text("sūmpsit pignus encyclopædia") == "sumpsit pignus encyclopaedia"
    assert fold_search_text("Ὑποθήκη") == "υποθηκη"
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(
            index,
            pages=(PageInput(0, "Sūmpsit pignus. Ἡ ὑποθήκη. Encyclopædia iuris."),),
        )
        assert index.search("sumpsit")
        assert index.search("υποθηκη")
        assert index.search("encyclopaedia")


def test_chinese_and_japanese_one_or_two_character_queries(tmp_path: Path) -> None:
    assert cjk_index_terms("担保権") == "担 保 権"
    assert "か た か な" in cjk_index_terms("カタカナ")
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(
            index,
            pages=(PageInput(0, "担保权与抵押权。日本法上の抵当権。カタカナ表記。"),),
        )
        assert index.search("担")
        assert index.search("担保")
        assert index.search("抵当権")
        assert index.search("かたかな")


def test_mixed_script_query_requires_every_branch_by_default(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(
            index,
            document_id="both",
            version_id="both-v1",
            pages=(PageInput(0, "hypotheca 抵当権"),),
        )
        index_one(
            index,
            document_id="latin-only",
            version_id="latin-v1",
            relative_path=r"Doctrine\latin.pdf",
            pages=(PageInput(0, "hypotheca seulement"),),
        )
        all_hits = index.search("hypotheca 抵当", match_all=True)
        assert {hit.document_id for hit in all_hits} == {"both"}
        any_hits = index.search("hypotheca 抵当", match_all=False)
        assert {hit.document_id for hit in any_hits} == {"both", "latin-only"}


def test_mixed_script_intersection_recall_is_independent_of_result_limit(
    tmp_path: Path,
) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        for number in range(110):
            index_one(
                index,
                document_id=f"latin-{number:03}",
                version_id=f"latin-v{number:03}",
                relative_path=rf"Doctrine\latin-{number:03}.pdf",
                pages=(PageInput(0, "hypotheca"),),
            )
        index_one(
            index,
            document_id="mixed-after-common-results",
            version_id="mixed-late-v1",
            relative_path=r"Droit japonais\mixte.pdf",
            pages=(PageInput(0, "hypotheca 抵当権"),),
        )

        one = index.search("hypotheca 抵当", limit=1, match_all=True)
        ten = index.search("hypotheca 抵当", limit=10, match_all=True)

        assert [hit.document_id for hit in one] == ["mixed-after-common-results"]
        assert [hit.document_id for hit in ten] == ["mixed-after-common-results"]


def test_pilot_sample_discloses_partial_page_coverage(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        report = index.index_document(
            document_id="large-pilot",
            root_code="these",
            relative_path=r"Doctrine\ouvrage-volumineux.pdf",
            source_size_bytes=2_500_000_000,
            source_mtime_ns=42,
            version_id="pilot-v1",
            inventory_run_id="inventory-pilot",
            source_page_count=900,
            status="pilot_sample",
            pages=(
                PageInput(0, "première page échantillonnée"),
                PageInput(450, "gage et hypothèque dans la page échantillonnée"),
            ),
        )
        assert report.status == "pilot_sample"
        assert report.coverage_status == "pilot_sample"
        assert report.source_page_count == 900
        assert report.pages_indexed == 2
        hit = index.search("hypothèque")[0]
        assert hit.coverage_status == "pilot_sample"
        assert hit.source_page_count == 900
        assert hit.indexed_page_count == 2
        passage = index.get_passage(hit.passage_id)
        assert passage is not None
        assert passage.coverage_status == "pilot_sample"
        assert passage.source_page_count == 900
        assert passage.indexed_page_count == 2


def test_complete_status_cannot_hide_unindexed_source_pages(tmp_path: Path) -> None:
    with (
        SearchIndex(tmp_path / "search.sqlite3") as index,
        pytest.raises(SearchSafetyError, match="every source page"),
    ):
        index.index_document(
            document_id="false-complete",
            root_code="these",
            relative_path=r"Doctrine\incomplet.pdf",
            source_size_bytes=1_000,
            source_mtime_ns=42,
            version_id="false-v1",
            inventory_run_id="inventory-false",
            source_page_count=100,
            status="ready",
            pages=(PageInput(0, "une seule page"),),
        )


def test_unknown_source_page_total_is_never_reported_as_complete(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        report = index.index_document(
            document_id="unknown-total",
            root_code="these",
            relative_path=r"Doctrine\total-inconnu.pdf",
            source_size_bytes=1_000,
            source_mtime_ns=42,
            version_id="unknown-total-v1",
            inventory_run_id="inventory-unknown-total",
            status="ready",
            pages=(PageInput(0, "contenu à couverture inconnue"),),
        )
        hit = index.search("couverture")[0]

        assert report.coverage_status == "unknown"
        assert hit.coverage_status == "unknown"
        assert hit.source_page_count is None


def test_pilot_sample_requires_known_source_page_count(tmp_path: Path) -> None:
    with (
        SearchIndex(tmp_path / "search.sqlite3") as index,
        pytest.raises(SearchSafetyError, match="source_page_count"),
    ):
        index.index_document(
            document_id="unknown-pilot",
            root_code="these",
            relative_path=r"Doctrine\inconnu.pdf",
            source_size_bytes=1_000,
            source_mtime_ns=42,
            version_id="unknown-v1",
            inventory_run_id="inventory-unknown",
            status="pilot_sample",
            pages=(PageInput(0, "une page"),),
        )


def test_replacement_version_is_atomic_and_old_passages_disappear(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(index, version_id="v1", pages=(PageInput(0, "ancienconcept"),))
        old_hit = index.search("ancienconcept")[0]
        index_one(index, version_id="v2", pages=(PageInput(0, "nouveauconcept"),))
        assert index.search("ancienconcept") == []
        assert index.search("nouveauconcept")[0].version_id == "v2"
        assert index.get_passage(old_hit.passage_id) is None
        version_count = next(index.connection.execute("SELECT count(*) FROM document_version"))[0]
        assert version_count == 1
        index.integrity_check()


def test_same_revision_cannot_replace_more_pages_with_fewer(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(
            index,
            version_id="complete-sample",
            pages=(PageInput(0, "alpha"), PageInput(1, "beta")),
        )
        with pytest.raises(SearchQualityRegressionError, match="every active page"):
            index_one(index, version_id="degraded-sample", pages=(PageInput(0, "alpha"),))
        assert index.search("beta")[0].version_id == "complete-sample"
        assert next(index.connection.execute("SELECT count(*) FROM document_version"))[0] == 1


@pytest.mark.parametrize(
    ("replacement", "message"),
    (
        ((PageInput(0, ""), PageInput(1, "")), "blank page"),
        ((PageInput(0, "alpha"), PageInput(1, "beta gamma")), "meaningful characters"),
        (
            (
                PageInput(0, "alpha beta", extraction_method="ocr", ocr_confidence=99.0),
                PageInput(1, "beta gamma"),
            ),
            "downgrade the extraction method",
        ),
    ),
)
def test_same_revision_rejects_equal_page_count_quality_regressions(
    tmp_path: Path,
    replacement: tuple[PageInput, ...],
    message: str,
) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(
            index,
            version_id="quality-v1",
            pages=(PageInput(0, "alpha beta"), PageInput(1, "beta gamma")),
        )
        with pytest.raises(SearchQualityRegressionError, match=message):
            index_one(index, version_id="quality-v2", pages=replacement)

        assert index.search("alpha beta")[0].version_id == "quality-v1"
        assert next(index.connection.execute("SELECT count(*) FROM document_version"))[0] == 1


def test_same_revision_cannot_lower_ocr_confidence_for_same_method(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(
            index,
            version_id="confidence-v1",
            pages=(PageInput(0, "hypotheca", extraction_method="ocr", ocr_confidence=92.0),),
        )
        with pytest.raises(SearchQualityRegressionError, match="lower OCR confidence"):
            index_one(
                index,
                version_id="confidence-v2",
                pages=(PageInput(0, "hypotheca", extraction_method="ocr", ocr_confidence=91.0),),
            )
        assert index.search("hypotheca")[0].version_id == "confidence-v1"


def test_same_revision_accepts_monotone_quality_improvement(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(
            index,
            version_id="improvement-v1",
            pages=(PageInput(0, "hypotheca", extraction_method="ocr", ocr_confidence=50.0),),
        )
        index_one(
            index,
            version_id="improvement-v2",
            inventory_run_id="inventory-2",
            pages=(
                PageInput(
                    0,
                    "hypotheca pignus",
                    extraction_method="hybrid",
                    ocr_confidence=45.0,
                ),
                PageInput(1, "pagina addita"),
            ),
        )
        hit = index.search("pignus")[0]
        assert hit.version_id == "improvement-v2"
        assert hit.inventory_run_id == "inventory-2"


def test_stale_active_versions_are_excluded_from_search_and_passage_lookup(
    tmp_path: Path,
) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(index, pages=(PageInput(0, "ancienne hypothèque"),))
        hit = index.search("hypothèque")[0]
        index.connection.execute("UPDATE document_version SET status='stale'")
        assert index.search("hypothèque") == []
        assert index.get_passage(hit.passage_id) is None


def test_inventory_reconciliation_atomically_stales_changed_and_missing_heads(
    tmp_path: Path,
) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(index, document_id="same", version_id="same-v1", pages=(PageInput(0, "alpha"),))
        index_one(
            index,
            document_id="changed",
            version_id="changed-v1",
            relative_path=r"Doctrine\changed.pdf",
            pages=(PageInput(0, "beta"),),
        )
        index_one(
            index,
            document_id="missing",
            version_id="missing-v1",
            relative_path=r"Doctrine\missing.pdf",
            pages=(PageInput(0, "gamma"),),
        )
        missing_passage = index.search("gamma")[0].passage_id

        report = index.reconcile_inventory(
            "inventory-2",
            {
                "same": (1234, 42, 43),
                "changed": (1235, 42, 43),
            },
        )

        assert report.active_documents == 3
        assert report.retained_documents == 1
        assert report.marked_stale_documents == 2
        assert report.already_stale_documents == 0
        assert index.search("alpha")[0].inventory_run_id == "inventory-2"
        assert index.search("beta") == []
        assert index.search("gamma") == []
        assert index.get_passage(missing_passage) is None
        rows = {
            str(row[0]): (str(row[1]), str(row[2]))
            for row in index.connection.execute(
                """
                SELECT d.document_id, v.status, v.inventory_run_id
                FROM indexed_document AS d
                JOIN document_head AS h ON h.document_pk=d.document_pk
                JOIN document_version AS v ON v.version_pk=h.active_version_pk
                """
            )
        }
        assert rows == {
            "same": ("ready", "inventory-2"),
            "changed": ("stale", "inventory-1"),
            "missing": ("stale", "inventory-1"),
        }


def test_inventory_reconciliation_does_not_revive_an_already_stale_version(
    tmp_path: Path,
) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(index, pages=(PageInput(0, "ancienne hypothèque"),))
        first = index.reconcile_inventory("inventory-2", {})
        second = index.reconcile_inventory("inventory-3", {"doc-1": (1234, 42, 43)})

        assert first.marked_stale_documents == 1
        assert second.already_stale_documents == 1
        assert second.retained_documents == 0
        assert index.search("hypothèque") == []
        stored = next(
            index.connection.execute("SELECT status, inventory_run_id FROM document_version")
        )
        assert stored == ("stale", "inventory-1")


def test_invalid_inventory_reconciliation_is_rejected_before_any_update(
    tmp_path: Path,
) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(index, pages=(PageInput(0, "hypothèque"),))
        with pytest.raises(SearchSafetyError, match="non-negative integers"):
            index.reconcile_inventory("inventory-2", {"doc-1": (1234, -1, 43)})
        hit = index.search("hypothèque")[0]
        assert hit.inventory_run_id == "inventory-1"


def test_read_only_service_cannot_reconcile_inventory(tmp_path: Path) -> None:
    database = tmp_path / "search.sqlite3"
    with SearchIndex(database) as writer:
        index_one(writer, pages=(PageInput(0, "fiducie"),))
    with SearchIndex(database, read_only=True) as reader, pytest.raises(SearchReadOnlyError):
        reader.reconcile_inventory("inventory-2", {"doc-1": (1234, 42, 43)})


@pytest.mark.parametrize(
    "relative_path",
    (
        r"D:\GoogleDrive\Thèse\secret.pdf",
        r"..\Anglais\secret.pdf",
        r"Doctrine\.tmp.driveupload\secret.pdf",
        r"Doctrine\secret.pdf:stream",
        r"\\server\share\secret.pdf",
    ),
)
def test_untrusted_relative_paths_are_rejected(tmp_path: Path, relative_path: str) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index, pytest.raises(SearchSafetyError):
        index_one(index, relative_path=relative_path, pages=(PageInput(0, "secret"),))


def test_redaction_root_cannot_be_published(tmp_path: Path) -> None:
    with (
        SearchIndex(tmp_path / "search.sqlite3") as index,
        pytest.raises(SearchSafetyError, match="Unapproved source root code"),
    ):
        index.index_document(
            document_id="thesis-body",
            root_code="redaction",
            relative_path=r"Rédaction 4\Thèse.pdf",
            source_size_bytes=1_000,
            source_mtime_ns=42,
            version_id="forbidden-v1",
            inventory_run_id="inventory-old",
            pages=(PageInput(0, "corps de la thèse"),),
        )


def test_legacy_search_schema_fails_closed_until_sanitized(tmp_path: Path) -> None:
    database = tmp_path / "search.sqlite3"
    with SearchIndex(database):
        pass
    with sqlite3.connect(database) as connection:
        connection.execute(
            "UPDATE search_meta SET value=? WHERE key='schema_version'",
            (str(SEARCH_SCHEMA_VERSION - 1),),
        )

    with pytest.raises(SearchIndexError, match="Unsupported or missing search schema version"):
        SearchIndex(database, read_only=True)


def test_tampered_database_with_redaction_content_fails_closed(tmp_path: Path) -> None:
    database = tmp_path / "search.sqlite3"
    with SearchIndex(database):
        pass
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.execute(
            """
            INSERT INTO indexed_document(
                document_id, root_code, relative_utf16, relative_path, file_name,
                source_size_bytes, source_mtime_ns, source_ctime_ns
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "thesis-body",
                "redaction",
                b"forbidden",
                r"Rédaction 4\Thèse.pdf",
                "Thèse.pdf",
                1_000,
                42,
                43,
            ),
        )

    with pytest.raises(SearchSafetyError, match="forbidden source root"):
        SearchIndex(database, read_only=True)


def test_search_rechecks_root_boundary_after_open(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index.connection.execute("PRAGMA ignore_check_constraints=ON")
        index.connection.execute(
            """
            INSERT INTO indexed_document(
                document_id, root_code, relative_utf16, relative_path, file_name,
                source_size_bytes, source_mtime_ns, source_ctime_ns
            ) VALUES('tampered', 'redaction', X'00', 'Thèse.pdf', 'Thèse.pdf', 1, 1, 1)
            """
        )
        with pytest.raises(SearchSafetyError, match="forbidden source root"):
            index.search("sûreté")


def test_query_grammar_is_bounded_and_fts_syntax_is_not_executed(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        index_one(index, pages=(PageInput(0, "alpha beta gamma"),))
        # Punctuation and FTS operators are treated as ordinary separators/tokens.
        assert index.search('alpha" OR * NOT') == []
        assert next(index.connection.execute("SELECT count(*) FROM indexed_document"))[0] == 1
        with pytest.raises(SearchQueryError):
            index.search("x" * (MAX_QUERY_CHARACTERS + 1))
        with pytest.raises(SearchQueryError):
            index.search("alpha", limit=51)
        with pytest.raises(SearchQueryError):
            index.search("alpha", max_per_document=6)
        with pytest.raises(SearchQueryError):
            index.search("alpha", root_codes=("anglais",))


def test_read_only_service_can_search_but_cannot_publish(tmp_path: Path) -> None:
    database = tmp_path / "search.sqlite3"
    with SearchIndex(database) as writer:
        index_one(writer, pages=(PageInput(0, "fiducie sûreté"),))

    with SearchIndex(database, read_only=True) as reader:
        assert reader.search("fiducie")
        with pytest.raises(SearchReadOnlyError):
            index_one(reader, version_id="v2", pages=(PageInput(0, "interdit"),))


def test_page_and_result_limits_are_enforced(tmp_path: Path) -> None:
    with SearchIndex(tmp_path / "search.sqlite3") as index:
        with pytest.raises(SearchSafetyError, match="Page text exceeds"):
            index_one(index, pages=(PageInput(0, "x" * 500_001),))
        index_one(index, pages=(PageInput(0, "gage " * 1_000),))
        hits = index.search("gage", limit=2, max_per_document=1, max_excerpt_characters=80)
        assert len(hits) == 1
        assert len(hits[0].excerpt) <= 80
        passage = index.get_passage(hits[0].passage_id, max_characters=80)
        assert passage is not None
        assert len(passage.text) <= 80


WINDOWS_SEARCH_DB = r"D:\TheseIA\data\index\search.sqlite3"


def windows_lstat(
    *,
    special_path: str | None = None,
    special_mode: int = stat.S_IFREG,
    special_attributes: int = 0,
):
    parent = ntpath.dirname(WINDOWS_SEARCH_DB)
    directories: set[str] = set()
    cursor = parent
    while cursor:
        directories.add(ntpath.normcase(ntpath.normpath(cursor)))
        next_cursor = ntpath.dirname(cursor)
        if next_cursor == cursor:
            break
        cursor = next_cursor
    special_key = None if special_path is None else ntpath.normcase(ntpath.normpath(special_path))

    def fake_lstat(path):
        key = ntpath.normcase(ntpath.normpath(str(path)))
        if key == special_key:
            return SimpleNamespace(
                st_mode=special_mode,
                st_file_attributes=special_attributes,
            )
        if key in directories:
            return SimpleNamespace(
                st_mode=stat.S_IFDIR,
                st_file_attributes=search_module.FILE_ATTRIBUTE_DIRECTORY,
            )
        raise FileNotFoundError(str(path))

    return fake_lstat


def test_windows_database_outside_d_is_rejected_before_connection(monkeypatch) -> None:
    connection_attempted = False

    def forbidden_connect(*_args, **_kwargs):
        nonlocal connection_attempted
        connection_attempted = True
        raise AssertionError("SQLite must not be called")

    monkeypatch.setattr(search_module, "_running_on_windows", lambda: True)
    monkeypatch.setattr(SearchIndex, "_connect", forbidden_connect)
    with pytest.raises(SearchSafetyError, match="absolute file on D"):
        SearchIndex(r"C:\TheseIA\data\index\search.sqlite3")
    assert connection_attempted is False


def test_windows_database_is_forbidden_inside_google_drive(monkeypatch) -> None:
    monkeypatch.setattr(search_module.os, "lstat", windows_lstat())
    with pytest.raises(SearchSafetyError, match="outside Google Drive"):
        validate_search_database_path(r"D:\GoogleDrive\Thèse\search.sqlite3")


def test_windows_reparse_parent_is_rejected(monkeypatch) -> None:
    parent_reparse = r"D:\TheseIA\data"
    monkeypatch.setattr(
        search_module.os,
        "lstat",
        windows_lstat(
            special_path=parent_reparse,
            special_mode=stat.S_IFDIR,
            special_attributes=(
                search_module.FILE_ATTRIBUTE_DIRECTORY | search_module.FILE_ATTRIBUTE_REPARSE_POINT
            ),
        ),
    )
    with pytest.raises(SearchSafetyError, match="Reparse point forbidden"):
        validate_search_database_path(WINDOWS_SEARCH_DB)


@pytest.mark.parametrize(
    "managed_path",
    (
        WINDOWS_SEARCH_DB,
        search_lock_path(WINDOWS_SEARCH_DB),
        *search_sidecar_paths(WINDOWS_SEARCH_DB),
    ),
)
def test_windows_managed_search_files_cannot_be_reparse_points(
    monkeypatch, managed_path: str
) -> None:
    monkeypatch.setattr(
        search_module.os,
        "lstat",
        windows_lstat(
            special_path=managed_path,
            special_attributes=search_module.FILE_ATTRIBUTE_REPARSE_POINT,
        ),
    )
    with pytest.raises(SearchSafetyError, match="Managed search file is a reparse point"):
        validate_search_database_path(WINDOWS_SEARCH_DB)


def test_windows_database_file_must_be_regular(monkeypatch) -> None:
    monkeypatch.setattr(
        search_module.os,
        "lstat",
        windows_lstat(
            special_path=WINDOWS_SEARCH_DB,
            special_mode=stat.S_IFDIR,
            special_attributes=search_module.FILE_ATTRIBUTE_DIRECTORY,
        ),
    )
    with pytest.raises(SearchSafetyError, match="Managed search file is not regular"):
        validate_search_database_path(WINDOWS_SEARCH_DB)


def test_windows_path_is_revalidated_immediately_before_sqlite_open(monkeypatch) -> None:
    events: list[str] = []

    def record_validation(path) -> None:
        events.append(f"validate:{path}")

    def stop_before_open(_self, _apsw, *, read_only: bool):
        events.append(f"open:{read_only}")
        raise RuntimeError("controlled stop before SQLite")

    monkeypatch.setattr(search_module, "_running_on_windows", lambda: True)
    monkeypatch.setattr(search_module, "validate_search_database_path", record_validation)
    monkeypatch.setattr(SearchIndex, "_open_connection", stop_before_open)
    with pytest.raises(RuntimeError, match="controlled stop"):
        SearchIndex(WINDOWS_SEARCH_DB)
    assert events == [
        f"validate:{WINDOWS_SEARCH_DB}",
        f"validate:{WINDOWS_SEARCH_DB}",
        "open:False",
    ]


def test_search_page_is_deterministic_and_respects_document_cap_across_pages(
    tmp_path: Path,
) -> None:
    database = tmp_path / "search.sqlite3"
    with SearchIndex(database) as index:
        index_one(
            index,
            document_id="many",
            version_id="many-v1",
            relative_path=r"Doctrine\many.pdf",
            pages=(
                PageInput(0, "gage premier " * 80),
                PageInput(1, "gage second " * 80),
                PageInput(2, "gage third " * 80),
            ),
        )
        for number in range(3):
            index_one(
                index,
                document_id=f"other-{number}",
                version_id=f"other-v{number}",
                relative_path=rf"Doctrine\other-{number}.pdf",
                pages=(PageInput(0, "gage autre"),),
            )

        pages = []
        offset = 0
        while True:
            page = index.search_page(
                "gage",
                limit=2,
                offset=offset,
                max_per_document=2,
            )
            pages.append(page)
            if page.next_offset is None:
                break
            offset = page.next_offset

        documents = [hit.document_id for page in pages for hit in page.hits]
        assert documents.count("many") == 2
        assert len(documents) == 5
        assert len({hit.passage_id for page in pages for hit in page.hits}) == 5
        assert pages[-1].exhausted is True


def test_scope_summary_is_stable_and_binds_all_pages_including_empty_pages(
    tmp_path: Path,
) -> None:
    database = tmp_path / "search.sqlite3"
    with SearchIndex(database) as index:
        index_one(
            index,
            pages=(
                PageInput(0, "gage"),
                PageInput(1, ""),
            ),
        )
        first = index.scope_summary()
        second = index.scope_summary()
        assert first == second
        assert first.inventory_run_id == "inventory-1"
        assert first.document_count == 1
        assert first.page_count == 2
        assert first.chunk_count == 1
        assert first.coverage_dict() == {"unknown": 1}

        index_one(
            index,
            document_id="doc-1",
            version_id="version-2",
            pages=(
                PageInput(0, "gage"),
                PageInput(1, "texte auparavant vide"),
            ),
        )
        changed = index.scope_summary()
        assert changed.document_count == 1
        assert changed.page_count == 2
        assert changed.chunk_count == 2
        assert changed.binding_sha256 == first.binding_sha256
        assert changed.snapshot_sha256 != first.snapshot_sha256
