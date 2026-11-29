# hub-playground

Stock `deepagents.backends.context_hub.ContextHubBackend` against a **local server that speaks the
LangSmith Context Hub HTTP API** (`app/hub.py`). Repos are linear commit chains of full snapshots;
a push with a stale `parent_commit` returns 409 like the hosted Hub. Extra `/hub/*` routes serve the UI.

From the repo root (after `uv sync`):

    uv run uvicorn --app-dir hub-playground app.main:app --port 8000

Opens on http://localhost:8000; data in `hub-playground/data/hub.json`.

Create / delete repos from the header. Env: `HUB_URL` (if you change host/port), `HUB_DATA` (data file).
To use the *hosted* Hub, replace the client in `app/main.py` with `Client()` and set `LANGSMITH_API_KEY`.
