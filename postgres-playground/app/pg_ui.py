"""UI routes (/hub/*) over PgStore, same shape as the GitHub playgrounds so the shared UI works unchanged."""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from common.github_api import tag, untag
from common.modes import DEFAULT_MODE, MODES

from .pgstore import MAIN, TESTING, BlobHash, Conflict, NotFound, PgStore


def ref_for(mode: str | None) -> tuple[str, bool]:
    m = MODES[mode or DEFAULT_MODE]
    return (MAIN if m.source == "main" else TESTING), m.writable


def build_router(store: PgStore, repo: str) -> APIRouter:
    r = APIRouter(prefix="/hub")

    def ctx(n: str, mode: str | None, write: bool = False) -> str:
        if n != repo:
            raise HTTPException(404, f"unknown repo {n!r}")
        try:
            ref, writable = ref_for(mode)
        except KeyError:
            raise HTTPException(400, f"unknown mode {mode!r}")
        if write and not writable:
            raise HTTPException(403, f"read-only in '{mode}' mode (switch to editor mode to change files)")
        return ref

    def call(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except Conflict as e:
            raise HTTPException(409, str(e))
        except NotFound as e:
            raise HTTPException(404, str(e))

    def view(c: dict) -> dict:
        return dict(hash=c["hash"], parent=c["parent"], created_at=c["created_at"],
                    author=c["author"], message=untag(c["message"])[1], num_files=0)

    @r.get("/repos")
    def repos():
        return [dict(repo_handle=repo, full_name=repo)]

    @r.post("/repos/{n}")
    def create(n: str):
        raise HTTPException(405, "the repo is fixed by PG_REPO")

    @r.delete("/repos/{n}")
    def delete(n: str):
        raise HTTPException(405, "refusing to delete the store from the playground")

    @r.get("/repos/{n}/commits")
    def commits(n: str, mode: str | None = None):
        ref = ctx(n, mode)
        return [view(c) for c in store.log(repo, ref)]

    @r.get("/repos/{n}/tree")
    def tree(n: str, ref: str | None = None, mode: str | None = None):
        default = ctx(n, mode)
        h = call(store.resolve, repo, ref, default)
        return dict(hash=h, files=store.snapshot(h) if h else {})

    @r.put("/repos/{n}/file")
    async def put(n: str, req: Request, mode: str | None = None):
        ref = ctx(n, mode, write=True)
        b = await req.json()
        path = b["path"].lstrip("/")
        if not path:
            raise HTTPException(400, "empty path")
        h = call(store.commit_changes, repo, ref, {path: b["content"]}, tag(b.get("message") or f"update {path}", "user"),
                 author="user")
        return dict(hash=h)

    @r.delete("/repos/{n}/file")
    def delete_file(n: str, path: str, message: str | None = None, mode: str | None = None):
        ref = ctx(n, mode, write=True)
        head = store.head(repo, ref)
        if not head or path.lstrip("/") not in store.tree(head):
            raise HTTPException(404, "file not found")
        return dict(hash=call(store.commit_changes, repo, ref, {path.lstrip("/"): None},
                              tag(message or f"delete {path}", "user"), author="user"))

    @r.get("/repos/{n}/diff")
    def diff(n: str, a: str | None = None, b: str | None = None, mode: str | None = None):
        default = ctx(n, mode)
        h = call(store.resolve, repo, b, default)
        if not h:
            raise HTTPException(404, "no commits")
        return dict(a=None, b=h, diff=call(store.diff, h))

    @r.post("/repos/{n}/restore")
    async def restore(n: str, req: Request, mode: str | None = None):
        ref = ctx(n, mode, write=True)
        body = await req.json()
        old_h = call(store.resolve, repo, body["hash"], ref)
        old = store.tree(old_h)
        head = store.head(repo, ref)
        cur = store.tree(head) if head else {}
        changes = {p: None for p in cur if p not in old}
        changes.update({p: BlobHash(b) for p, b in old.items() if cur.get(p) != b})
        return dict(hash=call(store.commit_changes, repo, ref, changes, tag(f"restore {old_h[:8]}", "user"), author="user"))

    @r.post("/repos/{n}/publish")
    def publish(n: str, mode: str | None = None):
        ctx(n, mode, write=True)  # editor only
        return dict(hash=call(store.publish, repo))

    return r
