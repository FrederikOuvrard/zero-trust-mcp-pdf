from __future__ import annotations

import inspect
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import corpus_these.ocr_worker as worker
from corpus_these.ocr_worker import (
    LANGUAGE_PROFILES,
    OcrWorkerSafetyError,
    PdfWorkerJob,
    SourceChangedError,
    SourceIdentity,
    TesseractResult,
    iter_jsonl_records,
    parse_tesseract_tsv,
    run_pdf_worker,
    select_language_profile,
)
from corpus_these.process_control import BoundedProcessResult


@pytest.fixture(autouse=True)
def allow_isolated_windows_test_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep fake D:-hosted test corpora isolated from the production allowlist."""
    if sys.platform != "win32":
        return
    original = worker._assert_mandatory_windows_source_allowlist

    def validate(path: str) -> None:
        if worker._is_subpath(path, str(tmp_path)):
            return
        original(path)

    monkeypatch.setattr(worker, "_assert_mandatory_windows_source_allowlist", validate)


class FakeRect:
    def __init__(self, width: float = 612.0, height: float = 792.0) -> None:
        self.x0 = 0.0
        self.y0 = 0.0
        self.x1 = width
        self.y1 = height
        self.width = width
        self.height = height


class FakePixmap:
    def __init__(self, samples: bytes) -> None:
        self.samples = samples

    def save(self, path: str) -> None:
        Path(path).write_bytes(b"bounded-png")


class FakePage:
    def __init__(
        self,
        text: str,
        *,
        image_coverage: float = 0.0,
        samples: bytes = b"\x00" * 10_000,
        width: float = 612.0,
        height: float = 792.0,
    ) -> None:
        self._text = text
        self._coverage = image_coverage
        self._samples = samples
        self.rect = FakeRect(width, height)
        self.rotation = 0
        self.pixmap_calls: list[dict] = []

    def get_text(self, option: str, *, sort: bool) -> str:
        assert (option, sort) == ("text", True)
        return self._text

    def get_image_info(self, *, hashes: bool, xrefs: bool) -> list[dict]:
        assert hashes is xrefs is False
        if not self._coverage:
            return []
        height = self.rect.height * self._coverage
        return [{"bbox": (0.0, 0.0, self.rect.width, height)}]

    def get_pixmap(self, **kwargs) -> FakePixmap:
        self.pixmap_calls.append(kwargs)
        return FakePixmap(self._samples)


class FakeDocument:
    def __init__(self, pages: list[FakePage], *, needs_pass: bool = False) -> None:
        self.pages = pages
        self.needs_pass = needs_pass
        self.page_count = len(pages)

    def __enter__(self) -> FakeDocument:
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def load_page(self, page_index: int) -> FakePage:
        return self.pages[page_index]


def install_fake_pymupdf(monkeypatch: pytest.MonkeyPatch, pages: list[FakePage]) -> None:
    module = SimpleNamespace(
        __version__="1.28.2-test",
        csGRAY="GRAY",
        open=lambda path: FakeDocument(pages),
    )
    monkeypatch.setitem(sys.modules, "pymupdf", module)


def make_job(
    tmp_path: Path,
    *,
    source: Path | None = None,
    **overrides: object,
) -> PdfWorkerJob:
    corpus = tmp_path / "corpus"
    corpus.mkdir(exist_ok=True)
    source = source or corpus / "document.pdf"
    if not source.exists():
        source.write_bytes(b"%PDF-1.7\nfake pdf bytes")
    artifacts = tmp_path / "artifacts"
    scratch = tmp_path / "temp"
    fast = tmp_path / "tessdata-fast"
    best = tmp_path / "tessdata-best"
    for directory in (artifacts, scratch, fast, best):
        directory.mkdir(exist_ok=True)
    for profile in LANGUAGE_PROFILES.values():
        for model in profile.languages:
            (fast / f"{model}.traineddata").touch(exist_ok=True)
            (best / f"{model}.traineddata").touch(exist_ok=True)
    executable = tmp_path / "tesseract.exe"
    executable.touch(exist_ok=True)
    stat_info = source.stat()
    values: dict[str, object] = {
        "job_id": "job-001",
        "document_id": "document-id",
        "source_path": str(source),
        "allowed_roots": (str(corpus),),
        "excluded_roots": (str(tmp_path / "private"),),
        "artifact_directory": str(artifacts),
        "temp_directory": str(scratch),
        "tesseract_executable": str(executable),
        "tessdata_fast": str(fast),
        "tessdata_best": str(best),
        "expected_size_bytes": stat_info.st_size,
        "expected_mtime_ns": stat_info.st_mtime_ns,
        "expected_ctime_ns": stat_info.st_ctime_ns,
        "language_profile": "french_latin",
    }
    values.update(overrides)
    return PdfWorkerJob(**values)  # type: ignore[arg-type]


def test_profiles_cover_requested_historical_and_cjk_models() -> None:
    assert LANGUAGE_PROFILES["ancient_latin_greek"].languages == ("lat", "grc")
    assert LANGUAGE_PROFILES["ancient_greek"].languages[:2] == ("grc", "ell")
    assert "frm" in LANGUAGE_PROFILES["medieval_french"].languages
    assert "enm" in LANGUAGE_PROFILES["middle_english"].languages
    assert "ita_old" in LANGUAGE_PROFILES["old_italian"].languages
    assert "Fraktur" in LANGUAGE_PROFILES["fraktur"].languages
    assert LANGUAGE_PROFILES["chinese_simplified_vertical"].vertical is True
    assert "chi_tra_vert" in LANGUAGE_PROFILES["chinese_traditional_vertical"].languages
    assert "jpn_vert" in LANGUAGE_PROFILES["japanese_vertical"].languages


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (r"D:\GoogleDrive\Thèse\Droit japonais\ouvrage.pdf", "japanese"),
        (r"D:\GoogleDrive\Thèse\Droit chinois\ouvrage.pdf", "chinese_mixed"),
        (r"D:\GoogleDrive\Thèse\grec ancien\ouvrage.pdf", "ancient_greek"),
        (r"D:\GoogleDrive\Thèse\Institutes de Gaius\ouvrage.pdf", "ancient_latin_greek"),
        (r"D:\GoogleDrive\Thèse\Fraktur\ouvrage.pdf", "fraktur"),
        (r"D:\GoogleDrive\Thèse\Droit civil\ouvrage.pdf", "french_latin"),
    ],
)
def test_auto_profile_uses_only_trusted_path_hints(path: str, expected: str) -> None:
    assert select_language_profile(path).name == expected


def test_parse_tesseract_tsv_preserves_cjk_joining_and_weighted_confidence() -> None:
    payload = "\n".join(
        [
            "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext",
            "5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t80\t日",
            "5\t1\t1\t1\t1\t2\t1\t0\t1\t1\t90\t本",
            "5\t1\t1\t1\t2\t1\t0\t1\t1\t1\t100\tlaw",
        ]
    )
    text, confidence, words = parse_tesseract_tsv(payload, max_text_chars=1_000)
    assert text == "日本\nlaw"
    assert confidence == pytest.approx((80 + 90 + 300) / 5)
    assert words == 3


def test_native_pdf_never_renders_or_invokes_tesseract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage("Le gage et l'hypothèque assurent effectivement le paiement de la créance.")
    install_fake_pymupdf(monkeypatch, [page])
    monkeypatch.setattr(
        worker,
        "_run_tesseract",
        lambda **_kwargs: pytest.fail("Tesseract must not run for sufficient native text"),
    )
    job = make_job(tmp_path)

    report = run_pdf_worker(job)

    assert report.status == "completed"
    assert report.native_pages == 1
    assert report.ocr_pages == 0
    assert page.pixmap_calls == []
    records = list(iter_jsonl_records(report.artifact_path))
    assert [record["record_type"] for record in records] == [
        "document_start",
        "page",
        "document_end",
    ]
    assert records[1]["method"] == "native"
    assert records[1]["page_number"] == 1
    assert not Path(job.artifact_directory, f"{job.job_id}.partial.jsonl").exists()


def test_scanned_page_runs_fast_then_best_and_keeps_best_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage("", image_coverage=1.0, samples=b"\x00" * 10_000)
    install_fake_pymupdf(monkeypatch, [page])
    calls: list[str] = []

    def fake_tesseract(**kwargs) -> TesseractResult:
        model_set = kwargs["model_set"]
        calls.append(model_set)
        if model_set == "fast":
            return TesseractResult("texte rapide", 42.0, 2, "fast", "ancient_greek", 0.1)
        return TesseractResult("texte grec ancien exact", 91.0, 4, "best", "ancient_greek", 0.2)

    monkeypatch.setattr(worker, "_run_tesseract", fake_tesseract)
    job = make_job(
        tmp_path,
        language_profile="ancient_greek",
        model_policy="fast_then_best",
    )

    report = run_pdf_worker(job)

    assert calls == ["fast", "best"]
    assert report.ocr_pages == 1
    page_record = list(iter_jsonl_records(report.artifact_path))[1]
    assert page_record["method"] == "ocr_best"
    assert page_record["ocr_text"] == "texte grec ancien exact"
    assert page_record["model_set"] == "best"
    assert page.pixmap_calls == [
        {"dpi": 300, "colorspace": "GRAY", "alpha": False, "annots": False}
    ]


def test_blank_scan_skips_tesseract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    page = FakePage("", image_coverage=1.0, samples=b"\xff" * 50_000)
    install_fake_pymupdf(monkeypatch, [page])
    monkeypatch.setattr(
        worker,
        "_run_tesseract",
        lambda **_kwargs: pytest.fail("Blank pages must not invoke Tesseract"),
    )

    report = run_pdf_worker(make_job(tmp_path))

    assert report.blank_pages == 1
    assert list(iter_jsonl_records(report.artifact_path))[1]["method"] == "blank"


def test_excluded_source_is_rejected_before_pymupdf_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"
    private = corpus / "private"
    private.mkdir(parents=True)
    source = private / "secret.pdf"
    source.write_bytes(b"secret")
    job = make_job(
        tmp_path,
        source=source,
        allowed_roots=(str(corpus),),
        excluded_roots=(str(private),),
    )
    monkeypatch.delitem(sys.modules, "pymupdf", raising=False)

    with pytest.raises(OcrWorkerSafetyError, match="excluded"):
        run_pdf_worker(job)


@pytest.mark.parametrize(
    "private_path",
    [
        r"D:\GoogleDrive\Rédaction\Rédaction 4\Thèse.pdf",
        r"d:/googledrive/ANGLAIS/secret.pdf",
        r"D:\GoogleDrive\Cours\support.pdf",
        r"D:\GoogleDrive\Dossier de location\bail.pdf",
        r"D:\GoogleDrive\Recettes\recette.pdf",
        r"D:\GoogleDrive\Réinscription\dossier.pdf",
    ],
)
def test_mandatory_private_source_rejects_hostile_worker_job_before_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    private_path: str,
) -> None:
    job = replace(
        make_job(tmp_path),
        source_path=private_path,
        allowed_roots=(r"D:\GoogleDrive", private_path),
        excluded_roots=(),
        expected_size_bytes=None,
        expected_mtime_ns=None,
        expected_ctime_ns=None,
    )
    monkeypatch.delitem(sys.modules, "pymupdf", raising=False)

    with pytest.raises(OcrWorkerSafetyError, match="mandatory private"):
        run_pdf_worker(job)

    assert "pymupdf" not in sys.modules


def test_mandatory_private_source_normalizes_dot_segments_and_extended_prefix() -> None:
    assert worker._is_mandatory_private_source(
        r"D:\GoogleDrive\Thèse\..\Rédaction\Rédaction 4\Thèse.pdf"
    )
    assert worker._is_mandatory_private_source(
        r"\\?\D:\GoogleDrive\Rédaction\Rédaction 4\Thèse.pdf"
    )
    assert not worker._is_mandatory_private_source(
        r"D:\GoogleDrive\Thèse\Rédaction scientifique\ouvrage.pdf"
    )


def test_mandatory_long_name_allowlist_accepts_only_the_two_public_roots() -> None:
    assert worker._is_mandatory_allowed_windows_source(
        r"D:\GoogleDrive\Thèse\Droit civil\ouvrage.pdf"
    )
    assert worker._is_mandatory_allowed_windows_source(
        r"d:/googledrive/THÈSE MODÈLE/va_El_hage_Yves.pdf"
    )
    assert worker._is_mandatory_allowed_windows_source(
        r"D:\GoogleDrive\Thèse\Rédaction scientifique\ouvrage.pdf"
    )
    assert not worker._is_mandatory_allowed_windows_source(r"D:\GOOGLE~1\REDACT~1\these.pdf")


def test_dos_alias_source_is_rejected_before_filesystem_or_pymupdf_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alias = r"D:\GOOGLE~1\REDACT~1\x.pdf"
    job = replace(
        make_job(tmp_path),
        source_path=alias,
        allowed_roots=("D:\\", alias),
        excluded_roots=(),
        expected_size_bytes=None,
        expected_mtime_ns=None,
        expected_ctime_ns=None,
    )
    monkeypatch.delitem(sys.modules, "pymupdf", raising=False)
    monkeypatch.setattr(
        worker.os,
        "lstat",
        lambda _path: pytest.fail("A DOS alias must be rejected before filesystem access"),
    )

    with pytest.raises(OcrWorkerSafetyError, match="mandatory long-name"):
        run_pdf_worker(job)

    assert "pymupdf" not in sys.modules


def test_symlink_source_is_never_followed(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    target = corpus / "target.pdf"
    target.write_bytes(b"target")
    link = corpus / "link.pdf"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("Symlinks are unavailable in this test environment")
    job = make_job(tmp_path, source=link)

    with pytest.raises(OcrWorkerSafetyError, match="Reparse point"):
        run_pdf_worker(job)


def test_parent_symlink_is_always_a_safety_error(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    outside = tmp_path / "outside"
    corpus.mkdir()
    outside.mkdir()
    (outside / "document.pdf").write_bytes(b"%PDF-1.7\noutside")
    linked_parent = corpus / "linked-parent"
    try:
        linked_parent.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("Directory symlinks are unavailable in this test environment")
    job = make_job(tmp_path, source=linked_parent / "document.pdf")

    with pytest.raises(OcrWorkerSafetyError, match="Reparse point"):
        run_pdf_worker(job)


@pytest.mark.parametrize("temporary_name", [".tmp.driveupload", ".tmp.drivedownload"])
def test_nested_google_drive_temporary_source_is_never_opened(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    temporary_name: str,
) -> None:
    corpus = tmp_path / "corpus"
    temporary = corpus / "nested" / temporary_name
    temporary.mkdir(parents=True)
    source = temporary / "secret.pdf"
    source.write_bytes(b"%PDF-1.7\nprivate")
    job = make_job(tmp_path, source=source, allowed_roots=(str(corpus),))
    monkeypatch.delitem(sys.modules, "pymupdf", raising=False)

    with pytest.raises(OcrWorkerSafetyError, match="temporary paths"):
        run_pdf_worker(job)


def test_opened_identity_rejects_temporary_and_reparse_but_allows_cloud_flags(
    tmp_path: Path,
) -> None:
    job = make_job(tmp_path)
    source = Path(job.source_path)
    identity = worker._identity_from_stat(str(source.resolve()), source.stat(), locked=True)
    assert identity.ctime_ns == source.stat().st_ctime_ns
    assert identity.attributes == worker._file_attributes(source.stat())

    with pytest.raises(OcrWorkerSafetyError, match="temporary path"):
        worker._validate_identity(
            job,
            replace(
                identity,
                final_path=str(source.parent / ".tmp.driveupload" / "secret.pdf"),
            ),
        )

    cloud_flags = (
        worker.FILE_ATTRIBUTE_OFFLINE
        | worker.FILE_ATTRIBUTE_RECALL_ON_OPEN
        | worker.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
    )
    worker._validate_identity(
        job,
        replace(identity, attributes=identity.attributes | cloud_flags),
    )

    with pytest.raises(OcrWorkerSafetyError, match="reparse point"):
        worker._validate_identity(
            job,
            replace(
                identity,
                attributes=worker.FILE_ATTRIBUTE_REPARSE_POINT,
            ),
        )

    with pytest.raises(SourceChangedError, match="creation time changed"):
        worker._validate_identity(
            job,
            replace(identity, ctime_ns=identity.ctime_ns + 1),
        )


def test_opened_identity_rejects_mandatory_private_name_despite_hostile_policy(
    tmp_path: Path,
) -> None:
    job = replace(
        make_job(tmp_path),
        allowed_roots=(r"D:\GoogleDrive",),
        excluded_roots=(),
        expected_size_bytes=None,
        expected_mtime_ns=None,
        expected_ctime_ns=None,
    )
    source = Path(job.source_path)
    identity = replace(
        worker._identity_from_stat(str(source), source.stat(), locked=True),
        final_path=r"D:\GoogleDrive\Rédaction\Rédaction 4\Thèse.pdf",
    )

    with pytest.raises(OcrWorkerSafetyError, match="mandatory private"):
        worker._validate_identity(job, identity)


def test_private_opened_identity_is_rejected_before_signature_read_or_pymupdf_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = make_job(
        tmp_path,
        allowed_roots=(str(tmp_path / "corpus"), r"D:\GoogleDrive"),
        excluded_roots=(),
    )
    source = Path(job.source_path)
    private_identity = replace(
        worker._identity_from_stat(str(source), source.stat(), locked=True),
        final_path=r"D:\GoogleDrive\Rédaction\Rédaction 4\Thèse.pdf",
    )
    pymupdf_opens: list[str] = []
    module = SimpleNamespace(
        __version__="1.28.2-test",
        csGRAY="GRAY",
        open=lambda path: pymupdf_opens.append(path),
    )
    monkeypatch.setitem(sys.modules, "pymupdf", module)
    monkeypatch.setattr(
        worker.LockedSourceHandle,
        "identity",
        lambda _self: private_identity,
    )
    monkeypatch.setattr(
        worker.LockedSourceHandle,
        "read_prefix",
        lambda _self, _maximum=1_024: pytest.fail("Private source bytes must not be read"),
    )

    with pytest.raises(OcrWorkerSafetyError, match="mandatory private"):
        run_pdf_worker(job)

    assert pymupdf_opens == []


def test_dos_alias_opened_identity_is_rejected_before_signature_read_or_pymupdf_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    job = make_job(
        tmp_path,
        allowed_roots=(
            str(tmp_path / "corpus"),
            r"D:\GOOGLE~1\REDACT~1",
        ),
        excluded_roots=(),
    )
    source = Path(job.source_path)
    alias_identity = replace(
        worker._identity_from_stat(str(source), source.stat(), locked=True),
        final_path=r"D:\GOOGLE~1\REDACT~1\x.pdf",
    )
    pymupdf_opens: list[str] = []
    module = SimpleNamespace(
        __version__="1.28.2-test",
        csGRAY="GRAY",
        open=lambda path: pymupdf_opens.append(path),
    )
    monkeypatch.setitem(sys.modules, "pymupdf", module)
    monkeypatch.setattr(
        worker.LockedSourceHandle,
        "identity",
        lambda _self: alias_identity,
    )
    monkeypatch.setattr(
        worker.LockedSourceHandle,
        "read_prefix",
        lambda _self, _maximum=1_024: pytest.fail("Alias source bytes must not be read"),
    )

    with pytest.raises(OcrWorkerSafetyError, match="mandatory long-name"):
        run_pdf_worker(job)

    assert pymupdf_opens == []


def test_windows_source_open_forbids_recall_and_final_reparse_following() -> None:
    source = inspect.getsource(worker.LockedSourceHandle._open_windows)
    assert "FILE_FLAG_OPEN_NO_RECALL" in source
    assert "FILE_FLAG_OPEN_REPARSE_POINT" in source
    assert "FILE_FLAG_RANDOM_ACCESS" in source


def test_windows_handle_identity_preserves_the_opened_hardlink_name() -> None:
    source = inspect.getsource(worker.LockedSourceHandle.identity)
    assert "FILE_NAME_OPENED" in source
    assert "wintypes.DWORD(FILE_NAME_OPENED)" in source


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 hardlink handle integration test")
def test_windows_hardlink_handle_reports_the_approved_opened_name(tmp_path: Path) -> None:
    corpus = tmp_path / "Thèse"
    upload = tmp_path / ".tmp.driveupload"
    corpus.mkdir()
    upload.mkdir()
    source = corpus / "document.pdf"
    source.write_bytes(b"%PDF-1.7\nlocal")
    alias = upload / "208813"
    alias.hardlink_to(source)

    with worker.LockedSourceHandle(str(source)) as locked:
        identity = locked.identity()

    assert worker._path_key(identity.final_path) == worker._path_key(str(source))
    assert source.stat().st_ino == alias.stat().st_ino


def test_allowlisted_name_remains_valid_when_file_has_drive_temporary_hardlink(
    tmp_path: Path,
) -> None:
    drive = tmp_path / "drive"
    corpus = drive / "Thèse"
    upload = drive / ".tmp.driveupload"
    corpus.mkdir(parents=True)
    upload.mkdir()
    source = corpus / "document.pdf"
    source.write_bytes(b"%PDF-1.7\nlocal")
    alias = upload / "208813"
    try:
        alias.hardlink_to(source)
    except OSError:
        pytest.skip("Hardlinks are unavailable in this test environment")
    job = make_job(tmp_path, source=source, allowed_roots=(str(corpus),))
    identity = worker._identity_from_stat(str(source.resolve()), source.stat(), locked=True)

    worker._validate_identity(job, identity)

    assert source.stat().st_ino == alias.stat().st_ino


def test_cloud_attributes_do_not_defer_locally_readable_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage("Locally readable cloud-marked PDF content remains processable.")
    install_fake_pymupdf(monkeypatch, [page])
    job = make_job(tmp_path)
    original_attributes = worker._file_attributes

    def cloud_attributes(info) -> int:
        attributes = original_attributes(info)
        if info.st_ino == Path(job.source_path).stat().st_ino:
            return attributes | worker.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
        return attributes

    monkeypatch.setattr(worker, "_file_attributes", cloud_attributes)

    report = run_pdf_worker(job)

    assert report.status == "completed"
    assert Path(
        job.artifact_directory,
        f"{job.job_id}.jsonl",
    ).exists()


def test_cloud_reparse_leaf_is_rejected_without_being_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = make_job(tmp_path)
    original_attributes = worker._file_attributes

    def cloud_reparse_attributes(info) -> int:
        attributes = original_attributes(info)
        if info.st_ino == Path(job.source_path).stat().st_ino:
            return attributes | worker.FILE_ATTRIBUTE_REPARSE_POINT | worker.FILE_ATTRIBUTE_OFFLINE
        return attributes

    monkeypatch.setattr(
        worker,
        "_file_attributes",
        cloud_reparse_attributes,
    )
    monkeypatch.delitem(sys.modules, "pymupdf", raising=False)

    with pytest.raises(
        OcrWorkerSafetyError,
        match="Reparse points cannot be opened",
    ):
        run_pdf_worker(job)

    assert "pymupdf" not in sys.modules


def test_missing_source_is_deferred_before_pymupdf_import(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = make_job(tmp_path)
    Path(job.source_path).unlink()
    monkeypatch.delitem(sys.modules, "pymupdf", raising=False)

    with pytest.raises(worker.SourceDeferredError, match="disappeared"):
        run_pdf_worker(job)

    assert "pymupdf" not in sys.modules


def test_stopped_cloud_provider_is_deferred_explicitly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = make_job(tmp_path)
    source = worker._path_key(job.source_path)
    original_lstat = worker.os.lstat

    def provider_stopped_lstat(path):
        if worker._path_key(str(path)) == source:
            error = OSError("cloud provider stopped")
            error.winerror = worker.ERROR_CLOUD_FILE_PROVIDER_NOT_RUNNING
            raise error
        return original_lstat(path)

    monkeypatch.setattr(worker.os, "lstat", provider_stopped_lstat)
    monkeypatch.delitem(sys.modules, "pymupdf", raising=False)

    with pytest.raises(worker.SourceDeferredError, match="provider is not currently running"):
        run_pdf_worker(job)

    assert "pymupdf" not in sys.modules


@pytest.mark.parametrize("code", sorted(worker.WINDOWS_SOURCE_BUSY_ERRORS))
def test_windows_busy_errors_are_distinctly_retryable(code: int) -> None:
    error = worker._windows_source_lock_exception("CreateFileW", code)
    assert type(error) is worker.SourceBusyError
    assert isinstance(error, worker.SourceTransientError)
    assert f"WinError {code}" in str(error)


@pytest.mark.parametrize("code", sorted(worker.WINDOWS_SOURCE_DEFERRED_ERRORS))
def test_windows_cloud_provider_errors_are_distinctly_deferred(code: int) -> None:
    error = worker._windows_source_lock_exception("CreateFileW", code)
    assert type(error) is worker.SourceDeferredError
    assert isinstance(error, worker.SourceTransientError)
    assert f"WinError {code}" in str(error)


def test_unclassified_windows_handle_error_remains_a_lock_error() -> None:
    error = worker._windows_source_lock_exception("CreateFileW", 5)
    assert type(error) is worker.SourceLockError
    assert not isinstance(error, worker.SourceBusyError)
    assert not isinstance(error, worker.SourceTransientError)


def test_name_reopen_must_match_the_original_locked_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage("Ce texte ne doit pas être chargé après une réorientation du chemin source.")
    install_fake_pymupdf(monkeypatch, [page])
    job = make_job(tmp_path)
    source = Path(job.source_path)
    stable = worker._identity_from_stat(str(source.resolve()), source.stat(), locked=True)
    identities = iter((stable, stable, replace(stable, file_index=stable.file_index + 1)))
    monkeypatch.setattr(worker.LockedSourceHandle, "identity", lambda _self: next(identities))

    with pytest.raises(SourceChangedError, match="opened by PyMuPDF"):
        run_pdf_worker(job)

    assert page.pixmap_calls == []


def test_post_processing_identity_change_prevents_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage("Texte natif assez long pour ne jamais déclencher une reconnaissance OCR.")
    install_fake_pymupdf(monkeypatch, [page])
    job = make_job(tmp_path)
    actual = Path(job.source_path).stat()
    stable = SourceIdentity(
        str(Path(job.source_path).resolve()),
        actual.st_size,
        actual.st_mtime_ns,
        actual.st_dev,
        actual.st_ino,
        True,
        ctime_ns=actual.st_ctime_ns,
    )
    identities = iter(
        [
            stable,
            stable,
            stable,
            SourceIdentity(
                str(Path(job.source_path).with_name("moved.pdf").resolve()),
                actual.st_size,
                actual.st_mtime_ns,
                actual.st_dev,
                actual.st_ino,
                True,
                ctime_ns=actual.st_ctime_ns,
            ),
        ]
    )
    monkeypatch.setattr(worker.LockedSourceHandle, "identity", lambda _self: next(identities))

    with pytest.raises(SourceChangedError, match="changed during"):
        run_pdf_worker(job)

    assert not Path(job.artifact_directory, f"{job.job_id}.jsonl").exists()
    partial = Path(job.artifact_directory, f"{job.job_id}.partial.jsonl")
    assert partial.exists()
    assert [record["record_type"] for record in iter_jsonl_records(partial)] == [
        "document_start",
        "page",
    ]


def test_final_identity_allows_cloud_flags_after_successful_locked_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage("Native text long enough to validate the final PDF identity.")
    install_fake_pymupdf(monkeypatch, [page])
    job = make_job(tmp_path)
    source = Path(job.source_path)
    stable = worker._identity_from_stat(str(source.resolve()), source.stat(), locked=True)
    identities = iter(
        (
            stable,
            stable,
            stable,
            stable,
            replace(
                stable,
                attributes=(stable.attributes | worker.FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS),
            ),
        )
    )
    monkeypatch.setattr(
        worker.LockedSourceHandle,
        "identity",
        lambda _self: next(identities),
    )

    report = run_pdf_worker(job)

    assert report.status == "completed"
    assert Path(
        job.artifact_directory,
        f"{job.job_id}.jsonl",
    ).exists()


def test_oversized_page_fails_boundedly_but_publishes_page_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage("", image_coverage=1.0, width=10_000.0, height=10_000.0)
    install_fake_pymupdf(monkeypatch, [page])
    job = make_job(tmp_path, max_render_pixels=2_000_000, minimum_render_dpi=150)

    report = run_pdf_worker(job)

    assert report.status == "failed"
    assert report.pages_failed == 1
    record = list(iter_jsonl_records(report.artifact_path))[1]
    assert record["method"] == "failed"
    assert record["error_type"] == "OversizedPageError"
    assert page.pixmap_calls == []


def test_requested_pages_are_zero_based_unique_and_ordered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = [
        FakePage(f"Page {index} contient suffisamment de texte natif pour la recherche locale.")
        for index in range(4)
    ]
    install_fake_pymupdf(monkeypatch, pages)
    job = make_job(tmp_path, page_indices=(3, 1, 3))

    report = run_pdf_worker(job)

    page_records = [
        record
        for record in iter_jsonl_records(report.artifact_path)
        if record["record_type"] == "page"
    ]
    assert report.pages_requested == 2
    assert [record["page_index"] for record in page_records] == [3, 1]
    assert [record["page_number"] for record in page_records] == [4, 2]


def test_sample_pages_is_deterministic_beginning_middle_end_without_second_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pages = [
        FakePage(f"Page {index} contient suffisamment de texte natif pour le test pilote.")
        for index in range(11)
    ]
    opens: list[str] = []
    module = SimpleNamespace(
        __version__="1.28.2-test",
        csGRAY="GRAY",
        open=lambda path: opens.append(path) or FakeDocument(pages),
    )
    monkeypatch.setitem(sys.modules, "pymupdf", module)
    job = make_job(tmp_path, sample_pages=3)

    report = run_pdf_worker(job)

    page_records = [
        record
        for record in iter_jsonl_records(report.artifact_path)
        if record["record_type"] == "page"
    ]
    assert opens == [job.source_path]
    assert [record["page_index"] for record in page_records] == [0, 5, 10]


def test_page_indices_and_sampling_are_mutually_exclusive(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="mutually exclusive"):
        make_job(tmp_path, page_indices=(0,), sample_pages=3)


def test_expected_creation_time_cannot_be_negative(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="expected_ctime_ns"):
        make_job(tmp_path, expected_ctime_ns=-1)


def test_missing_pdf_signature_is_rejected_before_pymupdf_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    source = corpus / "not-really.pdf"
    source.write_bytes(b"not a pdf")
    job = make_job(tmp_path, source=source)
    opened: list[str] = []
    module = SimpleNamespace(
        __version__="1.28.2-test",
        csGRAY="GRAY",
        open=lambda path: opened.append(path),
    )
    monkeypatch.setitem(sys.modules, "pymupdf", module)

    with pytest.raises(OcrWorkerSafetyError, match="%PDF-"):
        run_pdf_worker(job)

    assert opened == []


def test_pdf_marker_may_appear_within_bounded_1024_byte_prefix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    source = corpus / "prefixed.pdf"
    source.write_bytes(b"X" * 100 + b"%PDF-1.7\n")
    page = FakePage("Le contenu natif est suffisamment long pour valider ce document PDF.")
    install_fake_pymupdf(monkeypatch, [page])

    report = run_pdf_worker(make_job(tmp_path, source=source))

    assert report.status == "completed"


def test_document_page_count_limit_fails_before_loading_a_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded: list[int] = []

    class TooManyPages(FakeDocument):
        def __init__(self) -> None:
            super().__init__([])
            self.page_count = 200_001

        def load_page(self, page_index: int) -> FakePage:
            loaded.append(page_index)
            raise AssertionError("No page may be loaded")

    module = SimpleNamespace(
        __version__="1.28.2-test",
        csGRAY="GRAY",
        open=lambda _path: TooManyPages(),
    )
    monkeypatch.setitem(sys.modules, "pymupdf", module)

    with pytest.raises(worker.OcrWorkerError, match="max_document_pages=200000"):
        run_pdf_worker(make_job(tmp_path))

    assert loaded == []


def test_page_dimension_limit_is_an_explicit_page_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    page = FakePage(
        "Texte présent mais page structurellement hors limites.",
        width=32_769.0,
        height=792.0,
    )
    install_fake_pymupdf(monkeypatch, [page])

    report = run_pdf_worker(make_job(tmp_path))

    assert report.status == "failed"
    record = list(iter_jsonl_records(report.artifact_path))[1]
    assert record["error_type"] == "OversizedPageError"
    assert "maximum 32768" in record["error_detail"]


def test_iter_jsonl_ignores_only_a_truncated_last_record(tmp_path: Path) -> None:
    artifact = tmp_path / "partial.jsonl"
    artifact.write_text('{"record_type":"page","page_index":0}\n{"record', encoding="utf-8")
    assert list(iter_jsonl_records(artifact)) == [{"record_type": "page", "page_index": 0}]


def test_tesseract_invocation_uses_no_shell_and_managed_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "page.png"
    image.write_bytes(b"png")
    tessdata = tmp_path / "tessdata"
    tessdata.mkdir()
    (tessdata / "lat.traineddata").touch()
    (tessdata / "grc.traineddata").touch()
    seen: dict[str, object] = {}
    payload = (
        b"level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        b"5\t1\t1\t1\t1\t1\t0\t0\t1\t1\t95\tpignus\n"
    )

    def fake_bounded_process(arguments, **kwargs) -> BoundedProcessResult:
        seen["arguments"] = arguments
        seen.update(kwargs)
        return BoundedProcessResult(
            args=tuple(arguments),
            returncode=0,
            stdout=payload,
            stderr=b"",
            timed_out=False,
            stdout_truncated=False,
            stderr_truncated=False,
            duration_seconds=0.1,
        )

    monkeypatch.setattr(worker, "run_bounded_process", fake_bounded_process)

    result = worker._run_tesseract(
        image_path=image,
        scratch_directory=tmp_path,
        executable=str(tmp_path / "tesseract.exe"),
        tessdata_directory=str(tessdata),
        profile=LANGUAGE_PROFILES["ancient_latin_greek"],
        model_set="fast",
        dpi=300,
        timeout_seconds=12.0,
        max_tsv_bytes=1_000_000,
        max_text_chars=1_000,
    )

    assert result.text == "pignus"
    assert seen["timeout_seconds"] == 12.0
    assert seen["cwd"] == tmp_path
    assert seen["max_output_bytes"] == 1_000_000
    assert seen["check"] is False
    arguments = seen["arguments"]
    assert isinstance(arguments, list)
    assert "lat+grc" in arguments
    assert "--tessdata-dir" in arguments
    assert "1" in arguments  # OEM 1
    assert arguments[-4:] == [
        "-c",
        "tessedit_create_tsv=1",
        "-c",
        "tessedit_create_txt=0",
    ]
    assert "tsv" not in arguments
    assert seen["env"]["OMP_THREAD_LIMIT"] == "1"  # type: ignore[index]
    assert not list(tmp_path.glob("*.tsv"))
    assert not list(tmp_path.glob("*.stderr.txt"))


@pytest.mark.parametrize(
    ("result_overrides", "message"),
    [
        ({"stdout_truncated": True}, "output exceeded"),
        ({"stderr_truncated": True}, "stderr exceeded"),
        ({"timed_out": True, "returncode": -1}, "timed out"),
    ],
)
def test_tesseract_pipe_limits_and_timeout_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    result_overrides: dict[str, object],
    message: str,
) -> None:
    image = tmp_path / "page.png"
    image.write_bytes(b"png")
    tessdata = tmp_path / "tessdata"
    tessdata.mkdir()
    (tessdata / "Latin.traineddata").touch()
    base: dict[str, object] = {
        "args": (str(tmp_path / "tesseract.exe"),),
        "returncode": 0,
        "stdout": b"bounded",
        "stderr": b"",
        "timed_out": False,
        "stdout_truncated": False,
        "stderr_truncated": False,
        "duration_seconds": 0.1,
    }
    base.update(result_overrides)
    monkeypatch.setattr(
        worker,
        "run_bounded_process",
        lambda *_args, **_kwargs: BoundedProcessResult(**base),
    )

    with pytest.raises(worker.TesseractError, match=message):
        worker._run_tesseract(
            image_path=image,
            scratch_directory=tmp_path,
            executable=str(tmp_path / "tesseract.exe"),
            tessdata_directory=str(tessdata),
            profile=LANGUAGE_PROFILES["latin"],
            model_set="fast",
            dpi=300,
            timeout_seconds=1.0,
            max_tsv_bytes=128,
            max_text_chars=1_000,
        )

    assert not list(tmp_path.glob("*.tsv"))
    assert not list(tmp_path.glob("*.stderr.txt"))


def test_worker_source_contains_no_database_or_cloud_client_import() -> None:
    source = Path(worker.__file__).read_text(encoding="utf-8").casefold()
    assert "import apsw" not in source
    assert "import sqlite3" not in source
    assert "requests" not in source
    assert "httpx" not in source
    assert "shell=true" not in source
