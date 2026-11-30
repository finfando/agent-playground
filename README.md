# Deep Agents Playground

Chat playground for LangGraph **Deep Agents** backed by a *versioned* store: `/memories/` in the local Hub
playground, and **skills** at `/skills/` (loaded through Deep Agents' skills support) in the GitHub and Postgres playgrounds. Four self-contained playgrounds (plus one example server) share one UI and
agent runner (`common/`) and differ only in **where memory lives**:

| Catalog | Memory backend | Storage | Needs |
|---|---|---|---|
| [`hub-playground/`](hub-playground) | stock `ContextHubBackend` | local Context-Hub-compatible server (`data/hub.json`) | nothing |
| [`github-adapter-playground/`](github-adapter-playground) | stock `ContextHubBackend` + `GitHubHubClient` | a branch + folder of a GitHub repo | `GITHUB_REPO`, `GITHUB_TOKEN` |
| [`github-standalone-playground/`](github-standalone-playground) | custom `GitHubBackend(BackendProtocol)` | same | same |
| [`postgres-playground/`](postgres-playground) | stock `ContextHubBackend` + `PostgresHubClient` | SQL tables (Postgres, or SQLite by default) | optional `DATABASE_URL` |
| [`hub-server-postgres/`](hub-server-postgres) | *(example server, no agent UI)*: a Context-Hub-compatible HTTP API over the same SQL store | Postgres or SQLite | optional `DATABASE_URL` |

Requires [uv](https://docs.astral.sh/uv/). From the repo root (first run creates `.venv` and installs everything):

```bash
uv sync
```

**1. Local Hub** (no setup; http://localhost:8000):

```bash
uv run uvicorn --app-dir hub-playground app.main:app --port 8000
```

**2. GitHub, adapter:**

```bash
export GITHUB_REPO=you/your-store-repo GITHUB_TOKEN=github_pat_...
uv run uvicorn --app-dir github-adapter-playground app.main:app --port 8000
```

**3. GitHub, standalone:**

```bash
export GITHUB_REPO=you/your-store-repo GITHUB_TOKEN=github_pat_...
uv run uvicorn --app-dir github-standalone-playground app.main:app --port 8000
```

**4. Postgres** (SQLite file in `postgres-playground/data/` unless `DATABASE_URL` is set; needs a UTF8 database):

```bash
export DATABASE_URL=postgresql+psycopg://user:pass@localhost:5432/skills   # optional
uv run uvicorn --app-dir postgres-playground app.main:app --port 8000
```

Without a model key you get the offline `demo` model (scripted: lists skills in default/testing mode, creates one in editor mode). For real models:
`export ANTHROPIC_API_KEY=...` (or `OPENAI_API_KEY`, which also needs `uv add langchain-openai`) before starting. Change `--port` freely.

## Skills and modes (GitHub and Postgres playgrounds)

The repo folder `skills/` holds skills (`skills/<name>/SKILL.md` with `name`/`description` frontmatter). The agent
runs in one of three modes, chosen in the header dropdown (switching starts a new thread):

| Mode | Access | Skills come from | Use it to |
|---|---|---|---|
| **default** | read-only | `main` | behave like any consumer of the published skills |
| **editor** | read/write | testing branch (`GITHUB_BRANCH`) | create and improve skills; every write is a commit on the testing branch |
| **testing** | read-only | testing branch | try out what the editor wrote before it is published |

- Read-only is enforced twice: Deep Agents `permissions` deny `write` under `/skills/**` (the model gets a permission error), **and**
  the storage backend is wrapped so any mutation is refused even if something bypasses the tool layer.
- Skills are re-listed on **every turn**, so a skill the editor just created shows up in its own next prompt.
- The testing branch is created from `main` on the first editor write. Publishing testing → main is out of scope here: merge on GitHub.
- The Files / History panel follows the mode (branch shown next to HEAD) and becomes read-only outside editor mode.
- The Postgres playground has the same modes with `main` and `testing` as branch heads in the database, plus a **Publish → main** button (fast-forward) in editor mode, since there is no GitHub PR to merge.
- `hub-playground` has no branches, so it stays a plain `/memories/` playground without modes.

## The two GitHub options, side by side

Both read `main` and read/write a dedicated testing branch (default `agent/skills-testing`) under a folder (default `skills/`),
so the agent can never touch your code, and **nothing in the playground ever writes to `main`** (except the one-time README
bootstrap of a completely empty repo).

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

## Postgres playground vs. Deep Agents' `StoreBackend`

The Postgres playground keeps the Context Hub *interface* (commits, parent hashes, atomic batches) and swaps GitHub for SQL.
`PostgresHubClient` implements the two methods `ContextHubBackend` calls (`pull_agent`, `push_agent`), exactly like `GitHubHubClient`.

| | `StoreBackend` + `PostgresStore` | `ContextHubBackend` + `PostgresHubClient` (this repo) |
|---|---|---|
| Model | current state, one item per file | commits: parent, author, message, full tree snapshot |
| History / diff / restore | none (build it) | built in |
| Multi-file atomicity | none | one transaction per batch |
| Concurrent writers | last write wins | compare-and-swap on the branch head; loser gets a conflict and the SDK rebases + retries |
| Reads | per-operation queries | whole tree pulled and cached (fine for skill-sized trees) |
| Namespacing | built in (namespace factory) | you add it (here: repo name) |
| Code | none | ~100 lines + schema |

Schema (`common/pgstore.py`): `blobs` (content-addressed), `commits`, `trees` (snapshot per commit), `refs`
(`main`, `testing`). A write inserts blobs + commit + tree and moves the ref with `UPDATE ... WHERE commit = :parent`; zero rows
updated means someone else won, the whole transaction rolls back, and the caller gets a conflict. Trees are full snapshots per
commit, which is simple and fine for small skill sets but would want delta storage for thousands of files.

## GitHub setup
- Token: fine-grained PAT on the target repo with **Contents: Read and write**. Never commit it.
- Env: `GITHUB_REPO` (owner/name), `GITHUB_TOKEN`, optional `GITHUB_BRANCH` (testing branch, default `agent/skills-testing`),
  `GITHUB_MAIN_BRANCH` (default: the repo's default branch), `GITHUB_PREFIX` (default `skills/`), `GITHUB_API_URL` (GitHub Enterprise).
- An **empty** repo is fine: on the first write the client creates an initial `README.md` commit on the default branch (the Git Data API can't write to a repo with no commits), then branches off it.
- Use a different `GITHUB_BRANCH` per playground if you run both against the same repo.
- In the UI the repo is fixed by config; History shows the current mode's branch (commits touching the prefix).
  Commit messages are tagged `[agent]` / `[user]` so you can tell who wrote what.

## Tests
```bash
uv run pytest tests -q                       # fake GitHub + SQLite
```
To also run the Postgres tests against a real server (they **drop and recreate the store's tables**, so use a throwaway
database; it must be UTF8):

```bash
docker run -d --name pgtest -p 5433:5432 -e POSTGRES_HOST_AUTH_METHOD=trust postgres:16
export TEST_PG_URL=postgresql+psycopg://postgres@127.0.0.1:5433/postgres
uv run pytest tests -q
```
The Postgres tests include a real 8-thread race on the branch head (exactly one writer wins) and check that a rejected commit
leaves no partial state.

`tests/fake_github.py` is an in-memory GitHub that reproduces the failure modes that matter
(non-fast-forward ref update → 422, stale/missing file sha → 409/422, empty repo → 409). Both GitHub backends run through the
same behavioural contract (read/write/edit/ls/grep/glob/delete/upload/download, prefix isolation,
concurrent writers, empty-repo bootstrap) plus tests that prove each one's conflict-retry path actually fires.
`uv run python -m tests.fake_github` starts the fake for manual poking (`GITHUB_API_URL=<printed url>`).

**Verification status:** the read path (tree, blobs, history, diff, ls/read/grep/glob) of both backends was checked against
real api.github.com. The write path is verified against the fake only: the sandbox this was built in blocks GitHub REST writes,
so run the commands above with your token against a scratch repo to confirm real-GitHub writes (rate limits, files > 1 MB,
secondary rate limits on rapid commits are untested).

This is a local dev tool: no auth on the web UI, so don't expose it publicly.
