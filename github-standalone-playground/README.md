# github-standalone-playground  (Option B)

`app/github_backend.py::GitHubBackend` implements `BackendProtocol` directly. No LangSmith types.

- **Reads are live** (Contents API); ls/glob list from the Git tree (no blob downloads); grep fetches blobs.
- **Every write/edit/delete is its own commit** (Contents API PUT/DELETE) tagged `[agent]`. Directory delete = one commit per file.
- **Optimistic locking per file** via the blob `sha`; on 409/422 it re-reads and re-applies (edits re-run against the new text, so concurrent edits to different lines both survive; a conflicting edit fails with the usual "string not found").
- `write` overwrites existing files (same as `ContextHubBackend`), so both options behave identically to the agent.

    export GITHUB_REPO=you/repo GITHUB_TOKEN=...   # see ../README.md
    ./run.sh

Trade-off: more API calls and more commits than the adapter, but no cache to go stale and finer-grained history.
