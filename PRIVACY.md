# Privacy Policy

Updated: 2026-12-08.

This notice describes data handling in the software distributed in this repository. It covers the local MCP server, the public citation example, and the separate inventory and OCR commands. It does not describe the privacy practices of your MCP client, model provider, package registry, operating system, backup service, or GitHub.

**The server reads a local corpus index and sends the requested excerpts to your MCP client. What happens to those excerpts afterwards depends on that client and its provider.** A local server does not mean that a conversation using a remote model stays on your computer.

## Information used and returned by the MCP tools

The production server exposes two tools:

| Tool | Information received | Information returned to the client |
| --- | --- | --- |
| `search_corpus` | Search text, a result limit, and an optional pagination cursor. | Bounded excerpts; document-relative citation paths and page numbers; provenance; index coverage information; and pagination and receipt metadata. |
| `get_passage` | An opaque passage identifier from a search result. | A bounded passage, its document-relative citation path and page number, and provenance such as source checksums and extraction method. |

Document names, relative paths and excerpts can themselves contain personal or confidential information. The opaque identifiers and checksums are integrity and lookup mechanisms, not a guarantee of anonymisation. The production search response includes a hash of the query; the client already has the original query it submitted.

The production retrieval service opens the existing catalogue and search index in read-only mode. Its tools do not create an inventory, run OCR, change source PDFs, or save a search-history file. Pagination receipts are calculated for the response rather than appended to an audit file. Process-local caches may retain index metadata until the process exits.

Implementation: [tool adapter](src/corpus_these/mcp_stdio.py), [retrieval service and response fields](src/corpus_these/agent_service.py), and [read-only index connections](src/corpus_these/search_index.py).

## Local processing and network access

The MCP server communicates with its parent client through standard input and standard output (`stdio`). Its retrieval code does not call a remote search service, model API, telemetry service, or upload endpoint, and it does not start an HTTP listener. This describes the implementation, not an operating-system network sandbox.

Installing Python packages can contact package registries and their distribution servers. Installing runtimes or OCR models separately may also require downloads. These installation activities are different from serving an already installed local index. The MCP client can have its own network connections, accounts, logging and retention settings.

No model API key or Claude account is required for the local server or the supplied verification example. The production Python launcher removes a defined set of common credential and proxy environment variables before loading the service. This does not isolate the process from all resources accessible to the operating-system user. See the [launcher](src/corpus_these/mcp_entry.py) and [security policy](SECURITY.md).

## Storage created by inventory and OCR commands

Read-only retrieval is separate from preparing the corpus. If you run the inventory, extraction or indexing commands, they write derived data locally. The configured locations are listed in [the example configuration](config/config.example.toml).

| Configuration entry | Data that may be stored |
| --- | --- |
| `index_database` | Catalogue entries, source paths and file metadata, inventory progress, and scan issues. |
| `search_database` | Extracted page text, search indexes, document identifiers, source checksums, citation metadata, and extraction progress or errors. |
| `ocr_store` | OCR job artifacts, including JSONL records with extracted text and page metadata. |
| `temp_directory` | Temporary rendered page images and job control files. Normal processing removes some temporary files; interruption can leave artifacts requiring review. |
| `state_directory` | Coordination and lock files used by local maintenance commands. |

SQLite sidecar files can accompany databases during indexing. Extracted text and OCR artifacts may contain the same sensitive information as the original PDFs. The repository does not apply its own encryption layer to these files; access control, disk encryption and backup settings are managed outside this application.

Implementation: [inventory](src/corpus_these/inventory.py), [OCR worker](src/corpus_these/ocr_worker.py), [extraction coordinator](src/corpus_these/pilot_runtime.py), and [search index](src/corpus_these/search_index.py).

## Diagnostics and client records

The production MCP adapter writes bounded, fixed diagnostic event names to standard error. It does not include request bodies, corpus excerpts or exception details in those diagnostic messages, and it does not open a persistent log file. The production launcher also uses a generic startup error. The desktop extension forwards the child's standard error to the host.

The host can capture those diagnostics and the complete tool requests and responses. Its conversation history, logs and exports follow its own settings. The separate maintenance CLI and OCR commands can expose file paths and error details in terminal output or local artifacts. Review such output before sharing it.

## Public example

The [citation example](scripts/citation_demo.py) accepts only the bundled, checksum-checked public-domain PDF. It builds its search index in memory and switches it to query-only mode before serving requests. It does not accept a path to your private corpus or use the production catalogue. Closing the process releases that in-memory index; operating-system paging or crash dumps are outside this application's control.

The [verification script](scripts/verify_citation.py) prints the expected public quotations and their physical PDF pages to the terminal. It needs no model account and makes no model API call. If you connect the example to a client instead, the requested public excerpts are sent to that client in the same way as other tool results.

## Retention and removal

There is no general, time-based retention setting for the derived production files. Treat them as retained until removed or replaced by maintenance. To remove an installation's derived data:

1. Stop its MCP server and all inventory, extraction and indexing processes that use the same files.
2. Identify the databases, database sidecars, OCR artifacts and remaining temporary or coordination files belonging to that installation from its configuration. Remove only files whose ownership you have established; a TheseIA directory may be shared with other components.
3. Manage backup copies and any client history, logs or exports separately through the relevant applications.

Removing an index disables retrieval until it is rebuilt. Removing derived data does not delete the original PDFs. Normal file deletion is not a guarantee of secure erasure, and the server cannot erase copies previously retained by a client or another service.

## Voluntary reports and questions

The software has no automatic corpus-reporting channel to the maintainer. If you choose to open a GitHub issue or submit a trial report, that report is public and handled by GitHub. Include only the reproduction details needed; leave out private document text, personal paths, account identifiers and credentials. Questions about this notice can be raised in a repository issue without including private data. Report security vulnerabilities through the private route in [SECURITY.md](SECURITY.md).
