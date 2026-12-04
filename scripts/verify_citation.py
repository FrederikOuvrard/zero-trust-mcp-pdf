"""Verify the public two-page PDF example through a real local MCP stdio session."""

from __future__ import annotations

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from pathlib import Path
from typing import Any, TextIO

PROTOCOL_VERSION = "2025-11-25"
SERVER = Path(__file__).with_name("citation_demo.py").resolve()
CASES = (
    ("bankruptcies", 1, "uniform Laws on the subject of Bankruptcies throughout the United States"),
    ("obligation", 2, "Law impairing the Obligation of Contracts"),
)


def verify_session(outgoing: TextIO, incoming: TextIO) -> list[str]:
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
    send({"method": "notifications/initialized"})
    catalog = request("tools/list", {})
    if {item["name"] for item in catalog["tools"]} != {"search_corpus", "get_passage"}:
        raise ValueError("tools/list: expected search_corpus and get_passage")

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
        verified.append(f"{query} | PDF page {expected_page}\n  {text}")
    return verified


def main() -> int:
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
            verified = reader.submit(verify_session, server.stdin, server.stdout).result(timeout=30)
            server.stdin.close()
            if server.wait(timeout=5) != 0:
                raise ValueError("demo server exited unsuccessfully")
        finally:
            if server.poll() is None:
                server.kill()

    print(*verified, sep="\n")
    print(f"{len(verified)}/{len(CASES)} page citations verified.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (TimeoutError, subprocess.TimeoutExpired):
        sys.exit("Citation verification timed out waiting for the demo server.")
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        sys.exit(f"Citation verification failed: {exc}")
