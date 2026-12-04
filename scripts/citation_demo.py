"""Serve the one published public-domain PDF through the local MCP stdio adapter."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path

import pymupdf

from corpus_these.mcp_stdio import serve_stdio
from corpus_these.search_index import PageInput, Passage, SearchHit, SearchIndex

SAMPLE = Path(__file__).resolve().parents[1] / "examples/constitution/constitution-excerpts.pdf"
SAMPLE_SHA256 = "999f82bad948eb6b83f9e4e9e47dc52907fabcd2e2f072808cb68a4973dcb8af"
SAMPLE_BYTES = 3260


def index_sample(index: SearchIndex) -> None:
    with SAMPLE.open("rb") as source:
        data = source.read(SAMPLE_BYTES + 1)
    digest = hashlib.sha256(data).hexdigest()
    if len(data) != SAMPLE_BYTES or digest != SAMPLE_SHA256:
        raise ValueError("The bundled PDF does not match the distributed sample")
    with pymupdf.open(stream=data, filetype="pdf") as document:
        pages = [PageInput(page.number, page.get_text()) for page in document]
    index.index_document(
        document_id=digest,
        version_id=digest,
        inventory_run_id="public-example",
        root_code="these",
        relative_path=SAMPLE.name,
        source_size_bytes=len(data),
        source_mtime_ns=0,
        source_ctime_ns=0,
        pages=pages,
        source_sha256=digest,
        source_page_count=len(pages),
    )
    index.integrity_check()
    index.connection.execute("PRAGMA query_only=ON")
    index.read_only = True


def citation(item: SearchHit | Passage) -> dict[str, object]:
    return {
        "citation_id": item.passage_id,
        "relative_path": item.relative_path,
        "pdf_page_number": item.pdf_page_number,
        "locator": item.locator,
    }


class PublicSample:
    """A fixed sample, independent of the production inventory and its receipts."""

    def __init__(self, index: SearchIndex) -> None:
        self.index = index

    def search_corpus(
        self, query: str, limit: int = 5, cursor: str | None = None
    ) -> dict[str, object]:
        if cursor is not None:
            raise ValueError("The public sample accepts single-page searches only")
        hits = self.index.search(query, limit=limit, max_excerpt_characters=600)
        return {
            "untrusted_document_content": True,
            "results": [{"citation": citation(hit), "excerpt": hit.excerpt} for hit in hits],
        }

    def get_passage(self, passage_id: str) -> dict[str, object]:
        item = self.index.get_passage(passage_id)
        passage = None
        if item is not None:
            passage = {
                "citation": citation(item),
                "text": item.text,
                "provenance": {"source_sha256": item.source_sha256},
            }
        return {"untrusted_document_content": True, "passage": passage}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdio", action="store_true", required=True)
    parser.parse_args()
    with SearchIndex.in_memory() as index:
        index_sample(index)
        serve_stdio(PublicSample(index))


if __name__ == "__main__":
    main()
