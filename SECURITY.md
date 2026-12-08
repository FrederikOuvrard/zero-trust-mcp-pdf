# Security Policy

## Threat Model & Architecture

`zero-trust-mcp-pdf` is designed as a **strictly read-only, stdio-only Model Context Protocol (MCP)** server for querying local PDF corpora:

- **Zero network exposure:** No HTTP server, no listening sockets; communication occurs strictly over `stdio`.
- **Fail-closed path validation:** Rejects Windows device namespace prefixes (`\\?\`, `\\.\`), symlinks/reparse points, alternate data streams, and cloud temporary directories (`.tmp.driveupload`, `.tmp.drivedownload`).
- **Prompt-injection isolation:** Returned passages are bounded in size, strictly cited, and marked as untrusted data.
- **Tamper detection:** Authoritative inventory bindings, cryptographic HMAC-signed pagination cursors, and page-text integrity checks fail closed on mismatch.
- **Scope limitation:** The local MCP process runs under the current user's OS permissions and does not claim to be an OS-level sandbox.

## Data handling scope

The read-only guarantee above applies to the two MCP retrieval tools. The separate inventory, extraction and indexing commands write local derived databases, OCR artifacts and operational state. Excerpts and citation metadata returned by the MCP tools are visible to the client, which may process or retain them remotely. See the [Privacy Policy](PRIVACY.md) for storage, diagnostics, client forwarding and removal details.

## Reporting a Vulnerability

If you discover a security vulnerability, please report it privately via **GitHub Security Advisories** (`Security` tab -> `Report a vulnerability`) rather than opening a public issue.
