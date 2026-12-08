"""Verify the public two-page PDF example through a real local MCP stdio session."""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from typing import Any, TextIO

PROTOCOL_VERSION = "2025-11-25"
SERVER = Path(__file__).with_name("citation_demo.py").resolve()
SAMPLE_SHA256 = "999f82bad948eb6b83f9e4e9e47dc52907fabcd2e2f072808cb68a4973dcb8af"
EXPECTED_ANNOTATIONS = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}
REQUIRED_ARGUMENTS = {"search_corpus": "query", "get_passage": "passage_id"}
CASES = (
    ("bankruptcies", 1, "uniform Laws on the subject of Bankruptcies throughout the United States"),
    ("obligation", 2, "Law impairing the Obligation of Contracts"),
)


def verify_session(outgoing: TextIO, incoming: TextIO) -> dict[str, Any]:
    request_ids = count(1)

    def send(message: dict[str, Any]) -> None:
        outgoing.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        outgoing.flush()

    def request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        request_id = next(request_ids)
        send({"id": request_id, "method": method, "params": params})
        line = incoming.readline(131_073)
        if not line or not line.endswith("\n"):
            raise ValueError(f"{method}: incomplete or oversized server response")
        response = json.loads(line)
        if response.get("jsonrpc") != "2.0" or response.get("id") != request_id:
            raise ValueError(f"{method}: unexpected response version or ID")
        if "error" in response:
            raise ValueError(f"{method}: server returned {response['error']}")
        return response["result"]

    def tool(name: str, **arguments: object) -> dict[str, Any]:
        result = request("tools/call", {"name": name, "arguments": arguments})
        structured = result["structuredContent"]
        if result.get("isError") or structured.get("untrustedCorpusData") is not True:
            raise ValueError(f"{name}: tool failed or returned unmarked corpus data")
        return structured["data"]

    initialized = request(
        "initialize",
        {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "verify-citation", "version": "1"},
        },
    )
    if initialized["protocolVersion"] != PROTOCOL_VERSION:
        raise ValueError("initialize: unsupported MCP version")
    if initialized.get("capabilities", {}).get("tools") != {"listChanged": False}:
        raise ValueError("initialize: expected the fixed tools capability")
    server_info = initialized["serverInfo"]
    if any(
        not isinstance(server_info.get(key), str) or not server_info[key]
        for key in ("name", "version")
    ):
        raise ValueError("initialize: missing server name or version")
    send({"method": "notifications/initialized"})
    catalog = request("tools/list", {})
    descriptors = catalog["tools"]
    if len(descriptors) != 2 or {item["name"] for item in descriptors} != set(REQUIRED_ARGUMENTS):
        raise ValueError("tools/list: expected search_corpus and get_passage")
    annotations = {}
    for descriptor in descriptors:
        name = descriptor["name"]
        declared = descriptor.get("annotations", {})
        # Identity comparisons reject 0/1 and strings as well as missing hints.
        if any(declared.get(key) is not value for key, value in EXPECTED_ANNOTATIONS.items()):
            raise ValueError(f"tools/list: {name} has missing or incorrect boolean annotations")
        schema = descriptor["inputSchema"]
        required = REQUIRED_ARGUMENTS[name]
        if (
            schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
            or schema.get("required") != [required]
            or schema.get("properties", {}).get(required, {}).get("type") != "string"
        ):
            raise ValueError(f"tools/list: {name} has an unexpected input contract")
        annotations[name] = {key: declared[key] for key in EXPECTED_ANNOTATIONS}

    verified = []
    for query, expected_page, expected_text in CASES:
        hits = tool("search_corpus", query=query)["results"]
        if len(hits) != 1 or hits[0]["citation"]["pdf_page_number"] != expected_page:
            raise ValueError(f"{query}: expected exactly one hit on PDF page {expected_page}")
        passage_id = hits[0]["citation"]["citation_id"]
        passage = tool("get_passage", passage_id=passage_id)["passage"]
        if (
            passage["citation"]["citation_id"] != passage_id
            or passage["citation"]["pdf_page_number"] != expected_page
        ):
            raise ValueError(f"{query}: retrieved citation differs from search result")
        text = " ".join(passage["text"].split())
        if expected_text not in text:
            raise ValueError(f"{query}: expected quotation missing from page {expected_page}")
        if passage.get("provenance", {}).get("source_sha256") != SAMPLE_SHA256:
            raise ValueError(f"{query}: retrieved passage is not bound to the published sample")
        verified.append(
            {
                "query": query,
                "pdf_page_number": expected_page,
                "citation_id": passage_id,
                "text": text,
                "search_hits_verified": len(hits),
                "passage_retrieval_verified": True,
                "verified": True,
            }
        )
    return {
        "schema_version": 1,
        "status": "passed",
        "scope": "public_sample",
        "runtime": {"python": platform.python_version(), "platform": sys.platform},
        "protocol_version": initialized["protocolVersion"],
        "server_info": {key: server_info[key] for key in ("name", "version")},
        "tool_annotations": annotations,
        "sample_sha256": SAMPLE_SHA256,
        "citations": verified,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Print a JSON evidence report for the public sample instead of human-readable output.",
    )
    args = parser.parse_args()
    with (
        subprocess.Popen(
            [sys.executable, "-I", "-B", str(SERVER), "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            encoding="utf-8",
        ) as server,
        ThreadPoolExecutor(max_workers=1) as reader,
    ):
        assert server.stdin is not None and server.stdout is not None
        try:
            report = reader.submit(verify_session, server.stdin, server.stdout).result(timeout=30)
            server.stdin.close()
            if server.wait(timeout=5) != 0:
                raise ValueError("demo server exited unsuccessfully")
        finally:
            if server.poll() is None:
                server.kill()

    if args.as_json:
        print(json.dumps(report, ensure_ascii=True, indent=2))
    else:
        for item in report["citations"]:
            print(f"{item['query']} | PDF page {item['pdf_page_number']}\n  {item['text']}")
        print(f"{len(report['citations'])}/{len(CASES)} page citations verified.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (TimeoutError, subprocess.TimeoutExpired):
        sys.exit("Citation verification timed out waiting for the demo server.")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        sys.exit(f"Citation verification failed: {exc}")
