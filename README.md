[![CI](https://github.com/FrederikOuvrard/zero-trust-mcp-pdf/actions/workflows/ci.yml/badge.svg)](https://github.com/FrederikOuvrard/zero-trust-mcp-pdf/actions/workflows/ci.yml)

# zero-trust-mcp-pdf

Search a local PDF index and retrieve a short passage with its physical PDF page. The two MCP tools are `search_corpus` and `get_passage`. A researcher can follow a result back to the page and check the quotation. Corpus text is returned as untrusted evidence in a structured tool result.

## Try two citations on Windows

Use ordinary PowerShell and **Python 3.12**. Extract the source ZIP for this version into a writable folder, open that folder in PowerShell, and run these commands from the directory containing `pyproject.toml`.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install .
.\.venv\Scripts\python.exe -I -B scripts\verify_citation.py
```

Installation downloads Python dependencies. The verification then runs locally without a Claude account, API key, OCR setup or dedicated drive. It starts a child process over MCP stdio, searches an in-memory FTS5 index of the bundled PDF, retrieves each result by its opaque citation ID, and checks the passage and physical page. The last line on success is `2/2 page citations verified.`

| Query | Where to check in the included PDF |
| --- | --- |
| `bankruptcies` | Page 1, Article I, section 8, clause 4 |
| `obligation` | Page 2, Article I, section 10, clause 1 |

Open the PDF and compare the output with each printed page. The accompanying README identifies the source transcription and document checksum. [Example PDF](examples/constitution/constitution-excerpts.pdf) · [Source and expected quotations](examples/constitution/README.md) · [Guide en français](docs/INSTALLATION_FR.md)

### Connect the example to Claude Desktop

To query the example interactively, add the following entry to the `mcpServers` object of your existing `claude_desktop_config.json`. Replace both example paths with the actual absolute paths. Restart Claude Desktop, enable the two tools, search for `bankruptcies`, and ask Claude to retrieve the passage by its returned citation ID. The excerpts you request are sent to your client.

```json
{
  "mcpServers": {
    "public-citation-example": {
      "command": "D:\\projects\\zero-trust-mcp-pdf\\.venv\\Scripts\\python.exe",
      "args": ["-I", "-B", "D:\\projects\\zero-trust-mcp-pdf\\scripts\\citation_demo.py", "--stdio"]
    }
  }
}
```

The example accepts only the distributed two-page PDF, checks its SHA-256 before parsing and serves an in-memory index in SQLite query-only mode. It uses the project's FTS5 index, passage identifiers and stdio adapter. Inventory validation, signed pagination receipts and Windows file locking belong to the production deployment. The sample deliberately accepts no corpus path.

## Existing TheseIA production installation

On a provisioned TheseIA workstation, use a non-elevated Windows account and the installed Python 3.12 interpreter. The launcher reads `D:\TheseIA\app\corpus-these\config\config.toml` and expects the approved roots and indexed catalogue. The package's source configuration documents the required layout. [Configuration](config/config.example.toml) · [Launcher](src/corpus_these/mcp_entry.py) · [Security policy](SECURITY.md)

```json
{
  "mcpServers": {
    "theseia-corpus": {
      "command": "D:\\TheseIA\\runtimes\\venvs\\corpus-these\\Scripts\\python.exe",
      "args": ["-I", "-B", "-m", "corpus_these.mcp_entry"]
    }
  }
}
```

The `mcpb/` directory contains the source of the desktop extension for that production layout. The extension uses the same installed Python runtime.

## Report an independent trial

If you try the release, you can record the version, the step you reached and the PDF page you checked. Reporting is optional. Feedback on unsuccessful installations is welcome. [Record your trial](https://github.com/FrederikOuvrard/zero-trust-mcp-pdf/issues/new?template=independent-trial.yml)

## Development

Install `ruff` and `pytest` in the project's virtual environment. Run `ruff check .` and `pytest` on a disposable Windows test machine configured as in the repository workflow. The full suite uses canonical TheseIA test paths. The public example above runs independently of those paths. [Windows workflow](.github/workflows/ci.yml)

## License and roadmap

The project code is available under the [MIT License](LICENSE). Source attribution for the public-domain sample is provided with the PDF.

Future work includes user-configured production storage roots, Linux and macOS file-handle validation, optional local hybrid retrieval and additional threat-model tests.

[![M8ven Score](https://m8ven.ai/badge/mcp/frederikouvrard-zero-trust-mcp-pdf-46zfj9?v=8956b4968156260b680cecf6a47be56d)](https://m8ven.ai/mcp/frederikouvrard-zero-trust-mcp-pdf-46zfj9?s=readme)
