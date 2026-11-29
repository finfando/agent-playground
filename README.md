# Deep Agents Playground + local Context Hub

A chat playground for LangGraph **Deep Agents**, with a built-in backend that behaves like
LangSmith **Context Hub**: versioned file repos that the agent mounts at `/memories/`.

    ./run.sh                      # http://localhost:8000
    ANTHROPIC_API_KEY=... ./run.sh   # enables real Claude models in the picker

Without a key you get the `demo` model (scripted; writes `/memories/notes.md`) so you can see the loop.

## How it works
- `app/hub.py`: Hub server. Implements the same HTTP endpoints `langsmith.Client.pull_agent/push_agent`
  use (`/v1/platform/hub/repos/{owner}/{name}/directories[/commits]`, `/repos`, `/settings`), so the
  **stock `deepagents.backends.context_hub.ContextHubBackend` runs against it unchanged**.
  Linear commit history; a push with a stale `parent_commit` returns 409 (optimistic concurrency).
  Extra `/hub/*` routes power the UI (history, diff, restore, raw edits). Data: `data/hub.json`.
- `app/agent.py`: `create_deep_agent(backend=CompositeBackend(default=StateBackend(), routes={"/memories/": ContextHubBackend("-/<repo>", client=<local>)}))`.
  `/memories/AGENTS.md` is loaded as agent memory when present. A fresh backend is built per run, so UI edits are seen.
- `app/static/index.html`: chat (token + tool-call streaming, hub writes highlighted), file editor, commit history, diff, restore.

## Pointing at the real hosted Hub instead
Drop `hub_client()` in `agent.py` for `Client()` with a real `LANGSMITH_API_KEY`.

## Caveat
Deep Agents docs advise against exposing filesystem-style backends via public HTTP APIs; this is a local dev tool, no auth.
