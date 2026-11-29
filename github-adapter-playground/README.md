# github-adapter-playground  (Option A)

Storage for the skills modes (default / editor / testing, see ../README.md).

The SDK's **`ContextHubBackend` is reused unchanged**; only its client is swapped for
`app/github_hub_client.py::GitHubHubClient`, which implements the two methods the backend calls:

- `pull_agent(identifier)` → `AgentContext(commit_hash, files)` from the branch head (tree + blobs). Missing branch → `LangSmithNotFoundError` (backend treats it as empty).
- `push_agent(identifier, files, parent_commit)` → one atomic Git Data commit (blobs → tree → commit → non-force ref update). `None` = delete. Stale parent or non-fast-forward → `LangSmithConflictError`. Returns a URL shaped `/context/<name>/<hash8>`; the backend parses the new hash from it.

You inherit the SDK's cache, 50 ms write batching, rebase-and-retry on conflict, grep/glob/ls semantics.

From the repo root (after `uv sync`):

    export GITHUB_REPO=you/repo GITHUB_TOKEN=...   # see ../README.md
    uv run uvicorn --app-dir github-adapter-playground app.main:app --port 8000

Risk: depends on `ContextHubBackend` internals (the commit-URL shape). Pin your `deepagents` version; the test
`test_adapter_conflict_path_really_runs` plus the shared contract tests will fail loudly if the SDK changes.
