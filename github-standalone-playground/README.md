# github-standalone-playground  (Option B)

Storage for the skills modes (default / editor / testing, see ../README.md).

`app/github_backend.py::GitHubBackend` implements `BackendProtocol` directly. No LangSmith types.

- **Reads are live** (Contents API); ls/glob list from the Git tree (no blob downloads); grep fetches blobs.
- **Every write/edit/delete is its own commit** (Contents API PUT/DELETE) tagged `[agent]`. Directory delete = one commit per file.
- **Optimistic locking per file** via the blob `sha`; on 409/422 it re-reads and re-applies (edits re-run against the new text, so concurrent edits to different lines both survive; a conflicting edit fails with the usual "string not found").
- `write` overwrites existing files (same as `ContextHubBackend`), so both options behave identically to the agent.

From the repo root (after `uv sync`):

    export GITHUB_REPO=you/repo GITHUB_TOKEN=...   # see ../README.md
    uv run uvicorn --app-dir github-standalone-playground app.main:app --port 8000

Trade-off: more API calls and more commits than the adapter, but no cache to go stale and finer-grained history.
