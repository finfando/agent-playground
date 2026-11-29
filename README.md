# Deep Agents Playground

Chat playground for LangGraph **Deep Agents** where the agent's long-term memory is mounted at
`/memories/` and backed by a *versioned* store. Three self-contained playgrounds share one UI and
agent runner (`common/`) and differ only in **where memory lives**:

| Catalog | Memory backend | Storage | Needs |
|---|---|---|---|
| [`hub-playground/`](hub-playground) | stock `ContextHubBackend` | local Context-Hub-compatible server (`data/hub.json`) | nothing |
| [`github-adapter-playground/`](github-adapter-playground) | stock `ContextHubBackend` + `GitHubHubClient` | a branch + folder of a GitHub repo | `GITHUB_REPO`, `GITHUB_TOKEN` |
| [`github-standalone-playground/`](github-standalone-playground) | custom `GitHubBackend(BackendProtocol)` | same | same |

```bash
./hub-playground/run.sh                      # http://localhost:8000, no setup
export GITHUB_REPO=you/your-repo GITHUB_TOKEN=github_pat_...
./github-adapter-playground/run.sh           # or ./github-standalone-playground/run.sh
ANTHROPIC_API_KEY=... ./hub-playground/run.sh   # real models; otherwise the offline `demo` model
```

All three launch from the shared venv at `./.venv` (created on first run). Use `PORT=9000` to change the port.

## The two GitHub options, side by side

Both mount memory on a dedicated branch (default `agent/memory`, created from your default branch) under a
folder (default `memory/`), so the agent can never touch your code. Your `main` is never written to.

| | **Adapter** (`github-adapter-playground`) | **Standalone** (`github-standalone-playground`) |
|---|---|---|
| Backend class | SDK's `ContextHubBackend` | our `GitHubBackend` |
| What we wrote | ~50 lines: `pull_agent` / `push_agent` over GitHub's Git Data API | ~230 lines: whole `BackendProtocol` |
| GitHub API used | Git Data (blobs → tree → commit → ref) | Contents API (+ tree listing) |
| Reads | cached in memory, refreshed on conflict | live on every call |
| Commits | writes within ~50 ms are **batched into one atomic commit** | **one commit per file operation** |
| Concurrency | stale parent → 409 → SDK re-pulls, rebases pending edit, retries | per-file blob-`sha` lock → 409 → re-read, reapply, retry (3x) |
| Directory delete | one commit | one commit per file |
| Depends on LangSmith types | yes (`langsmith`, already required by `deepagents`) | no |
| Fragility | relies on two SDK contracts (client method shapes; commit URL path `/context/<name>/<hash8>`) | only the public `BackendProtocol` |
| Best when | you want Hub-like semantics and the SDK's tested file logic | you want zero LangSmith coupling or finer-grained history |

Details and the reasoning live in each catalog's README.

## GitHub setup
- Token: fine-grained PAT on the target repo with **Contents: Read and write**. Never commit it.
- Env: `GITHUB_REPO` (owner/name), `GITHUB_TOKEN`, optional `GITHUB_BRANCH` (default `agent/memory`),
  `GITHUB_PREFIX` (default `memory/`), `GITHUB_API_URL` (GitHub Enterprise).
- The repo must already have at least one commit (the Git Data API can't write to an empty repo).
- In the UI the repo is fixed by config; History shows the branch's commits that touch the prefix.
  Commit messages are tagged `[agent]` / `[user]` so you can tell who wrote what.

## Tests
```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest
PYTHONPATH=. .venv/bin/python -m pytest tests -q
```
`tests/fake_github.py` is an in-memory GitHub that reproduces the failure modes that matter
(non-fast-forward ref update → 422, stale/missing file sha → 409/422). Both GitHub backends run through the
same behavioural contract (read/write/edit/ls/grep/glob/delete/upload/download, prefix isolation,
concurrent writers) plus tests that prove each one's conflict-retry path actually fires.
`python -m tests.fake_github` starts the fake for manual poking (`GITHUB_API_URL=<printed url>`).

Not yet tested: against real api.github.com (rate limits, large files >1 MB, secondary rate limits on rapid commits).
This is a local dev tool: no auth on the web UI, so don't expose it publicly.
