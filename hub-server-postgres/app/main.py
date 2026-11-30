"""Context-Hub-compatible HTTP server backed by Postgres (or SQLite): an example.

Speaks the subset of the LangSmith Hub HTTP API that `langsmith.Client.pull_agent / push_agent / list_agents /
delete_agent` use, so ANY client of the Hub API (the stock `ContextHubBackend`, non-Python callers, other
services) can use your own database instead of LangSmith. It stores data in the same tables as the in-process
`PostgresHubClient` (see ../../postgres-playground), so the two can be mixed.

    DATABASE_URL=postgresql+psycopg://user:pass@host/db     (default: SQLite file in ./data)
    HUB_API_KEY=secret                                       (optional; clients send it as `x-api-key`)
    uv run uvicorn --app-dir hub-server-postgres app.main:app --port 8100

Mapping:  hub repo  ->  one repo in PgStore, ONE linear history (the `main` ref).
The Hub API has no branches, so a main/testing split over HTTP means two repos (e.g. `skills`, `skills-testing`).
Not implemented / not persisted: repo metadata (description, readme, tags, visibility are accepted and ignored),
agent/skill *links* inside a tree (rejected with 400), likes/downloads (always 0), per-tenant ownership.
"""
from __future__ import annotations

import hmac
import os
import uuid
from datetime import datetime, timezone
from pathlib import Path

import sqlalchemy as sa
from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request

from common.github_api import summarize

from common.pgstore import MAIN, Conflict, NotFound, PgStore, commits, repos

TENANT, TENANT_ID = "local", "00000000-0000-0000-0000-000000000001"
REF = MAIN


def _view(store: PgStore, name: str, created_at: str) -> dict:
    log = store.log(name, REF, limit=1)
    n = 0
    with store.engine.connect() as c:
        n = c.execute(sa.select(sa.func.count()).select_from(commits).where(commits.c.repo == name)).scalar() or 0
    updated = log[0]["created_at"] if log else created_at
    return dict(
        repo_handle=name, description=None, readme=None, id=str(uuid.uuid5(uuid.NAMESPACE_URL, name)),
        tenant_id=TENANT_ID, created_at=created_at, updated_at=updated, is_public=False, is_archived=False,
        tags=[], owner=TENANT, full_name=f"{TENANT}/{name}", num_likes=0, num_downloads=0, num_views=0,
        last_commit_hash=log[0]["hash"] if log else None, num_commits=n, repo_type="agent")


def build_router(store: PgStore, api_key: str | None = None) -> APIRouter:
    def auth(x_api_key: str | None = Header(default=None)):
        if api_key and not (x_api_key and hmac.compare_digest(x_api_key, api_key)):
            raise HTTPException(401, "missing or invalid x-api-key")

    r = APIRouter(dependencies=[Depends(auth)])

    def repo_row(name: str) -> str:
        with store.engine.connect() as c:
            row = c.execute(sa.select(repos.c.created_at).where(repos.c.name == name)).scalar()
        if row is None:
            raise HTTPException(404, f"repo {name!r} not found")
        return row

    # ---- used by langsmith.Client for every hub call ----
    @r.get("/settings")
    def settings():
        return dict(id=TENANT_ID, display_name="Postgres Hub", created_at=datetime.now(timezone.utc).isoformat(),
                    tenant_handle=TENANT)

    @r.get("/info")
    def info():
        return dict(version="postgres-hub-example")

    @r.get("/repos")
    def list_repos(repo_type: str | None = None, query: str | None = None, limit: int = 100, offset: int = 0,
                   is_archived: str = "false", is_public: str | None = None, match_prefix: str | None = None):
        with store.engine.connect() as c:
            rows = c.execute(sa.select(repos.c.name, repos.c.created_at).order_by(repos.c.created_at.desc())).all()
        rows = [x for x in rows if not query or query in x.name]
        return dict(repos=[_view(store, x.name, x.created_at) for x in rows[offset:offset + limit]], total=len(rows))

    @r.post("/repos/")
    @r.post("/repos")  # the SDK's final URL has no trailing slash; accept both spellings
    async def create_repo(req: Request):
        b = await req.json()
        name = b["repo_handle"]
        with store.engine.connect() as c:
            exists = c.execute(sa.select(repos.c.name).where(repos.c.name == name)).first()
        if exists:
            raise HTTPException(409, "repo exists")
        store.ensure_repo(name)
        return dict(repo=_view(store, name, repo_row(name)))

    @r.get("/repos/{owner}/{name}")
    def get_repo(owner: str, name: str):
        return dict(repo=_view(store, name, repo_row(name)))

    @r.patch("/repos/{owner}/{name}")
    async def patch_repo(owner: str, name: str, req: Request):
        await req.json()  # metadata is accepted but not persisted (see module docstring)
        return dict(repo=_view(store, name, repo_row(name)))

    for prefix in ("/v1/platform/hub/repos", "/platform/hub/repos"):
        @r.get(prefix + "/{owner}/{name}/directories")
        def pull(owner: str, name: str, commit: str | None = None, repo_type: str | None = None):
            repo_row(name)
            try:
                h = store.resolve(name, commit, REF)
            except NotFound as e:
                raise HTTPException(404, str(e))
            if h is None:
                raise HTTPException(404, "repo has no commits")
            return dict(commit_id=str(uuid.uuid5(uuid.NAMESPACE_URL, h)), commit_hash=h,
                        files={p: {"type": "file", "content": t} for p, t in store.snapshot(h).items()})

        @r.post(prefix + "/{owner}/{name}/directories/commits")
        async def push(owner: str, name: str, req: Request):
            b = await req.json()
            changes = {}
            for path, entry in b["files"].items():
                if entry is not None and entry.get("type") != "file":
                    raise HTTPException(400, f"entry {path!r}: only type='file' is supported, got {entry.get('type')!r}")
                changes[path] = None if entry is None else entry["content"]
            try:
                h = store.commit_changes(name, REF, changes, summarize(changes), b.get("parent_commit"), author="hub-api")
            except Conflict as e:
                raise HTTPException(409, str(e))
            info = store.commit_info(h)
            return dict(commit=dict(id=str(uuid.uuid5(uuid.NAMESPACE_URL, h)), commit_hash=h, created_at=info["created_at"]))

        @r.delete(prefix + "/{owner}/{name}/directories")
        def delete_dir(owner: str, name: str):
            repo_row(name)
            store.delete_repo(name)
            return {}

    return r


def create_app(store: PgStore | None = None, api_key: str | None = None) -> FastAPI:
    if store is None:
        url = os.environ.get("DATABASE_URL") or f"sqlite:///{Path(__file__).parent.parent / 'data' / 'hub.db'}"
        store = PgStore(url)
    app = FastAPI(title="Context-Hub-compatible server (Postgres)")
    app.include_router(build_router(store, api_key or os.environ.get("HUB_API_KEY")))
    return app


app = create_app() if os.environ.get("HUB_SERVER_AUTOSTART", "1") == "1" else None
