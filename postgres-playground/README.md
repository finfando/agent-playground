# postgres-playground

Stock `ContextHubBackend` over a SQL store, through `app/pg_hub_client.py::PostgresHubClient` (implements the two
methods the backend calls, `pull_agent` and `push_agent`, like `GitHubHubClient` does for GitHub). The same
default / editor / testing modes as the GitHub playgrounds, with `main` and `testing` as branch heads in the database.

From the repo root (after `uv sync`):

    # optional; default is a SQLite file in postgres-playground/data/
    export DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/skills
    uv run uvicorn --app-dir postgres-playground app.main:app --port 8000

- The database must be **UTF8** (the normal default; a `SQL_ASCII` database makes psycopg return bytes).
- Tables are created on startup (`blobs`, `repos`, `commits`, `trees`, `refs`). `PG_REPO` (default `skills`) names the repo inside the store.
- **Publish → main** (editor mode) fast-forwards `main` to `testing`. It refuses with a conflict if `main` has commits
  `testing` doesn't contain. There is no PR step here; that was out of scope.
- Writes are one transaction: blobs + commit + tree + a compare-and-swap move of the ref. A lost race rolls everything back
  and surfaces as the conflict the SDK expects, so it re-pulls, rebases and retries.
- Read-only modes are enforced by a Deep Agents `permissions` deny rule **and** a read-only storage wrapper.

See the root README for how this compares to Deep Agents' `StoreBackend`.
