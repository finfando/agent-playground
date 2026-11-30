# hub-server-postgres

A **Context-Hub-compatible HTTP server backed by Postgres** (or SQLite): an example of running your own Hub.
It speaks the subset of the LangSmith Hub API that `langsmith.Client.pull_agent / push_agent / list_agents / delete_agent /
agent_exists` use, so anything that talks to the Hub (the stock `ContextHubBackend`, other services, non-Python callers) can use
your database instead of LangSmith. It stores data with the shared `common/pgstore.py`, the same tables the in-process
[`postgres-playground`](../postgres-playground) uses, so the two can be mixed (tested).

From the repo root (after `uv sync`):

```bash
# terminal 1: the server (HUB_API_KEY is optional; clients send it as x-api-key)
export DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/hub      # default: SQLite in hub-server-postgres/data/
HUB_API_KEY=dev uv run uvicorn --app-dir hub-server-postgres app.main:app --port 8100

# terminal 2: a client that only changes api_url (LANGSMITH_ENDPOINT=http://localhost:8100 works too)
HUB_API_KEY=dev uv run python hub-server-postgres/examples/http_client_demo.py
```

```python
from langsmith import Client
from deepagents.backends.context_hub import ContextHubBackend
client = Client(api_url="http://localhost:8100", api_key="dev")
backend = ContextHubBackend("-/skills", client=client)      # same code you'd point at LangSmith's hosted Hub
```

Endpoints: `GET /settings`, `GET /info`, `GET|POST /repos`, `GET|PATCH /repos/{owner}/{name}`, and under
`/v1/platform/hub/repos/{owner}/{name}`: `GET /directories?commit=` (pull; a hash or abbreviated hash pins an older version),
`POST /directories/commits` (atomic push; a stale `parent_commit` returns 409 and the SDK re-pulls, rebases and retries),
`DELETE /directories`.

Choices and limits:
- **One hub repo = one linear history** (the `main` ref). The Hub API has no branches, so a main/testing split over HTTP means two repos
  (for example `skills` and `skills-testing`); `postgres-playground` keeps real branches in-process.
- Repo metadata (description, readme, tags, visibility) is accepted and ignored; likes/downloads are 0; agent/skill *links* inside a tree
  are rejected with 400 rather than silently dropped.
- `HUB_API_KEY` is a single shared secret compared in constant time. There is no per-user auth, rate limiting or TLS: put it behind your
  own gateway before exposing it beyond localhost.
- Deleting a repo removes its commits and trees; content-addressed blobs shared with other repos are kept (a GC job would reclaim orphans).
- The database must be UTF8.
