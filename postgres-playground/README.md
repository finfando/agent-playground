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

## Example: Context-Hub-compatible HTTP server on Postgres

`app/hub_server.py` exposes the same SQL store over the **LangSmith Hub HTTP API**, so anything that talks to the Hub
(the stock `ContextHubBackend`, other services, non-Python callers) can use your database instead of LangSmith. It uses the
same tables as the in-process client, so the two can be mixed (tested).

```bash
# terminal 1: the server (HUB_API_KEY is optional; clients send it as x-api-key)
export DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/hub
HUB_API_KEY=dev uv run uvicorn --app-dir postgres-playground app.hub_server:app --port 8100

# terminal 2: a client that only changes api_url (LANGSMITH_ENDPOINT=http://localhost:8100 works too)
HUB_API_KEY=dev uv run python postgres-playground/examples/http_client_demo.py
```

```python
from langsmith import Client
from deepagents.backends.context_hub import ContextHubBackend
client = Client(api_url="http://localhost:8100", api_key="dev")
backend = ContextHubBackend("-/skills", client=client)      # same code you'd point at LangSmith's hosted Hub
```

Endpoints implemented (what `Client.pull_agent / push_agent / list_agents / delete_agent / agent_exists` call):
`GET /settings`, `GET /info`, `GET|POST /repos`, `GET|PATCH /repos/{owner}/{name}`, and under `/v1/platform/hub/repos/{owner}/{name}`:
`GET /directories?commit=` (pull; a hash or abbreviated hash pins an older version), `POST /directories/commits` (atomic push; a stale
`parent_commit` returns 409), `DELETE /directories`.

Choices and limits:
- **One hub repo = one linear history** (the `main` ref). The Hub API has no branches, so a main/testing split over HTTP means two repos
  (for example `skills` and `skills-testing`); the in-process playground above keeps real branches.
- Repo metadata (description, readme, tags, visibility) is accepted and ignored; likes/downloads are 0; agent/skill *links* inside a tree
  are rejected with 400 rather than silently dropped.
- `HUB_API_KEY` is a single shared secret compared in constant time. There is no per-user auth, rate limiting or TLS: put it behind your
  own gateway before exposing it beyond localhost.
- Deleting a repo removes its commits and trees; content-addressed blobs shared with other repos are kept (a GC job would reclaim orphans).
