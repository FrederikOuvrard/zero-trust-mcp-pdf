# Verification guide

This guide connects the two advertised MCP tools to their implementation and gives
reviewers a reproducible public example. It describes evidence that can be checked;
it does not assert an external certification or a particular catalogue score.

## Start with the public example

Use the source archive or checkout of the revision under review, with Python 3.12.
Run the commands from the directory containing `pyproject.toml`. Installation
downloads Python dependencies. The subsequent verifier uses the bundled public-domain
PDF and a local child process; it needs no Claude account, model tokens, API key,
private corpus, production configuration or dedicated drive.

Windows PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -I -B scripts\verify_citation.py
.\.venv\Scripts\python.exe -I -B scripts\verify_citation.py --json
```

Linux or macOS shell, for the public example:

```sh
python3.12 -m venv .venv
.venv/bin/python -m pip install .
.venv/bin/python -I -B scripts/verify_citation.py
.venv/bin/python -I -B scripts/verify_citation.py --json
```

The human-readable command prints both passages and ends with:

```text
2/2 page citations verified.
```

The `--json` command performs the same live checks and prints a JSON report only
after the child server has exited successfully. Failures produce a non-zero exit
status and a diagnostic on stderr. The report contains the Python/platform details,
negotiated protocol, server name/version, actual tool annotations, sample checksum,
and the two search-and-retrieval results. It contains only the public sample text
and no local absolute paths, account identifiers or credentials. The script does
not write a report file itself; callers may save stdout as UTF-8.

| Check performed by `verify_citation.py` | Expected observation |
| --- | --- |
| Real child process and JSON-RPC response identifiers | The demo answers over stdin/stdout with matching request IDs. |
| `initialize` and `notifications/initialized` | Protocol `2025-11-25`, server identity, fixed tools capability. |
| `tools/list` | Exactly `search_corpus` and `get_passage`, required string arguments and schemas that reject unknown arguments. |
| Four annotations on each tool | Actual JSON booleans `true`, `false`, `true`, `false`, in the order shown below. Numbers and strings are rejected. |
| `search_corpus("bankruptcies")` and `get_passage(id)` | One result, matching passage ID and quotation on physical PDF page 1. |
| `search_corpus("obligation")` and `get_passage(id)` | One result, matching passage ID and quotation on physical PDF page 2. |
| Tool-result and source metadata | Untrusted-data marker and the expected source SHA-256 on both passages. |

Open the [two-page PDF](../examples/constitution/constitution-excerpts.pdf) and check
the physical pages yourself. Its [source and expected quotations](../examples/constitution/README.md)
are published alongside it. The expected SHA-256 is
`999f82bad948eb6b83f9e4e9e47dc52907fabcd2e2f072808cb68a4973dcb8af`.
See also the [installation guide in French](INSTALLATION_FR.md).

## Scope of the execution evidence

The demonstration injects `PublicSample` from
[`scripts/citation_demo.py`](../scripts/citation_demo.py) into the same stdio adapter
used by the production launcher. It checks the fixed sample's size and SHA-256,
parses it, builds a process-local FTS5 index, and switches that index to SQLite
query-only mode before serving requests. No user-supplied corpus path is accepted.

This exercises the actual adapter, the search index and citation retrieval on the
public sample. It does **not** exercise the production `AgentSearchService`, the
authoritative inventory, signed search continuations, the production launcher or
Windows file-handle protections. A successful sample run on Linux or macOS does not
establish production support on those platforms. The JSON report therefore states
`"scope": "public_sample"`.

The [CI workflow](../.github/workflows/ci.yml) separates the public-example runs from
the Windows production test suite. For any claimed result, inspect the run's source
commit, individual job status and logs. A report produced by the project is
reproducible maintainer evidence; it is not an independent user testimonial or an
external sandbox-verification badge. GitHub Actions may attach a
`verification_context` object identifying the source commit, repository, run URL
and installation method to the verifier's report.

## Follow each tool to the production handler

All tool descriptors and dispatch logic are in
[`src/corpus_these/mcp_stdio.py`](../src/corpus_these/mcp_stdio.py).
The concrete production service is in
[`src/corpus_these/agent_service.py`](../src/corpus_these/agent_service.py).
The protocol named `AgentSearchService` in the adapter is an interface; the class
with the same name in `agent_service.py` implements the production behavior.

| Entry | Dispatch path | Concrete production function |
| --- | --- | --- |
| `tools/list` | `McpStdioServer.handle()` → `_tools_list()` → a fresh JSON copy of `_TOOLS` | The two literal descriptors, schemas and annotations in `_TOOLS`. |
| `tools/call`, name `search_corpus` | `handle()` → `_tools_call()` → `_call_search()` → `self._service.search_corpus(...)` | `agent_service.AgentSearchService.search_corpus()` |
| `tools/call`, name `get_passage` | `handle()` → `_tools_call()` → `_call_passage()` → `self._service.get_passage(...)` | `agent_service.AgentSearchService.get_passage()` |

[`mcp_entry.py`](../src/corpus_these/mcp_entry.py) constructs the concrete service in
`_default_service_factory()` and passes it to `serve_stdio()` through
`_default_server_runner()`. The public demo deliberately supplies the separate
`PublicSample` implementation of the same narrow interface.

The adapter exposes no write, delete, arbitrary SQL, shell or arbitrary-file tool.
It validates arguments before delegating, and encodes returned corpus text inside
an explicitly untrusted tool result.

## Read-only evidence and annotation meaning

The four annotation values are literal booleans in **both** tool descriptors:

| Annotation | Value | Intended meaning for these retrieval tools |
| --- | --- | --- |
| `readOnlyHint` | `true` | Tool requests retrieve evidence without changing the persistent corpus or index. |
| `destructiveHint` | `false` | No destructive operation is exposed. |
| `idempotentHint` | `true` | Repeating a request introduces no additional persistent mutation. Results can change if the separately maintained corpus changes. |
| `openWorldHint` | `false` | The tools operate on the approved local corpus, without querying public network services. |

Check these enforcement points, rather than relying on the annotations alone:

1. `AgentSearchService._open_index()` constructs `SearchIndex(..., read_only=True)`
   and rejects an index that is not marked read-only.
2. In [`search_index.py`](../src/corpus_these/search_index.py),
   `SearchIndex._open_connection()` uses APSW `SQLITE_OPEN_READONLY` or SQLite
   `mode=ro`. `_configure_connection()` enables `PRAGMA query_only=ON` and returns
   before the writable-index setup. The read-only constructor validates the
   existing schema instead of initializing it.
3. In `agent_service.py`, `_default_catalog_reader()` and
   `_default_catalog_scope_reader()` use `_read_only_uri()` (`mode=ro`) and
   `PRAGMA query_only=ON` for the authoritative inventory.
4. The service validates inventory/index bindings and rejects inconsistent or
   changed evidence. Search continuation receipts and scope caches are computed
   in memory; they are not a persistent request log.

Index creation and maintenance are separate workflows. The public demo creates its
in-memory sample index before serving; the production retrieval hints do not claim
that the project's indexing commands are read-only.

## Transport, authentication and resource limits

This is a local stdio server with no listening HTTP endpoint. The production
launcher requires an isolated, non-elevated Windows process, pins its configuration,
and removes common credential/proxy environment variables before loading the
service. Access is therefore bounded by local process permissions and the approved
corpus policy, not by an HTTP login. The
[MCP authorization specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)
defines its authorization flow for HTTP and says stdio implementations should not
follow that flow.

`mcp_stdio.py` bounds request lines to 65,536 bytes, serialized responses to 131,072
bytes, queries to 300 characters and results to 10. It also bounds JSON nesting,
collection sizes and diagnostics, and processes requests sequentially. These
controls are **not a requests-per-second rate limiter**. The server is not an OS
sandbox. See the [security policy](../SECURITY.md) and
[privacy notice](../PRIVACY.md) for boundaries and data flow.

## Locate the production regression evidence

| Test file | Examples of behavior covered |
| --- | --- |
| [`test_mcp_stdio.py`](../tests/test_mcp_stdio.py) | Exact read-only catalogue; narrow service dispatch; lifecycle; malformed and oversized inputs; bounded errors and output; cursor forwarding. |
| [`test_agent_service.py`](../tests/test_agent_service.py) | A single read-only index across catalogue reads; unchanged database files after requests; rejected stale/tampered inventory; snapshot/HMAC-bound search continuations. |
| [`test_search_index.py`](../tests/test_search_index.py) | Read-only retrieval with publication/reconciliation rejected; relative-path and excluded-root checks; stale source handling; page/result bounds. |
| [`test_mcp_entry.py`](../tests/test_mcp_entry.py) | Production preflight, environment cleanup and bounded startup errors. |

Run the full production suite only in the disposable Windows layout described by
the CI workflow; it uses canonical TheseIA test paths. Record results for the
specific source commit under review rather than copying a historical test count.
No live private corpus is needed for the public example or its JSON report.
