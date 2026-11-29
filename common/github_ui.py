"""UI-facing routes (/hub/*) for the GitHub playgrounds; same shape the shared UI uses for the local Hub."""
from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, HTTPException, Request

from .github_api import BlobSha, GitHub, GitHubError, tag, untag


def handle(gh: GitHub) -> str:
    return gh.repo.split("/")[-1]


def build_router(base: GitHub, gh_for: Callable[[str | None], tuple[GitHub, bool]]) -> APIRouter:
    """UI routes. Every route takes ?mode=; `gh_for(mode)` -> (GitHub bound to that mode's branch, writable)."""
    r = APIRouter(prefix="/hub")
    name = handle(base)

    def check(n: str):
        if n != name:
            raise HTTPException(404, f"unknown repo {n!r}")

    def ctx(n: str, mode: str | None, write: bool = False) -> GitHub:
        check(n)
        try:
            gh, writable = gh_for(mode)
        except KeyError:
            raise HTTPException(400, f"unknown mode {mode!r}")
        if write and not writable:
            raise HTTPException(403, f"read-only in '{mode}' mode (switch to editor mode to change files)")
        return gh

    def gh_call(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except GitHubError as e:
            raise HTTPException(409 if e.conflict else e.status if e.status < 600 else 502, str(e))

    def view(c: dict) -> dict:
        who, msg = untag(c["commit"]["message"])
        return dict(hash=c["sha"], parent=(c.get("parents") or [{}])[0].get("sha"),
                    created_at=c["commit"]["author"]["date"], author=who, message=msg, num_files=0)

    @r.get("/repos")
    def repos():
        return [dict(repo_handle=name, full_name=base.repo, prefix=base.prefix)]

    @r.post("/repos/{n}")
    def create(n: str):
        raise HTTPException(405, "repo/branch are fixed by GITHUB_REPO / GITHUB_BRANCH")

    @r.delete("/repos/{n}")
    def delete(n: str):
        raise HTTPException(405, "refusing to delete a GitHub repo from the playground")

    @r.get("/repos/{n}/commits")
    def commits(n: str, mode: str | None = None):
        gh = ctx(n, mode)
        return [view(c) for c in gh_call(gh.list_commits)]

    @r.get("/repos/{n}/tree")
    def tree(n: str, ref: str | None = None, mode: str | None = None):
        gh = ctx(n, mode)
        sha = gh_call(gh.resolve, ref)
        return dict(hash=sha, files=gh_call(gh.snapshot, sha) if sha else {})

    @r.put("/repos/{n}/file")
    async def put(n: str, req: Request, mode: str | None = None):
        gh = ctx(n, mode, write=True)
        b = await req.json()
        path = b["path"].lstrip("/")
        if not path:
            raise HTTPException(400, "empty path")
        gh_call(gh.ensure_branch)
        item = gh_call(gh.contents_get, path)
        sha = gh_call(gh.contents_put, path, b["content"], tag(b.get("message") or f"update {path}", "user"),
                      item["sha"] if isinstance(item, dict) else None)
        return dict(hash=sha)

    @r.delete("/repos/{n}/file")
    def delete_file(n: str, path: str, message: str | None = None, mode: str | None = None):
        gh = ctx(n, mode, write=True)
        item = gh_call(gh.contents_get, path)
        if not isinstance(item, dict):
            raise HTTPException(404, "file not found")
        return dict(hash=gh_call(gh.contents_delete, path.lstrip("/"), item["sha"],
                                 tag(message or f"delete {path}", "user")))

    @r.get("/repos/{n}/diff")
    def diff(n: str, a: str | None = None, b: str | None = None, mode: str | None = None):
        gh = ctx(n, mode)
        sha = gh_call(gh.resolve, b)
        if not sha:
            raise HTTPException(404, "no commits")
        return dict(a=None, b=sha, diff=gh_call(gh.commit_diff, sha))

    @r.post("/repos/{n}/restore")
    async def restore(n: str, req: Request, mode: str | None = None):
        """New commit whose tree (under the prefix) equals an older commit's; history is preserved."""
        gh = ctx(n, mode, write=True)
        body = await req.json()
        old_sha = gh_call(gh.resolve, body["hash"])
        old, head = gh_call(gh.tree, old_sha), gh_call(gh.tree, gh_call(gh.ensure_branch))
        changes = {p: None for p in head if p not in old}
        changes.update({p: BlobSha(s) for p, s in old.items() if head.get(p) != s})
        sha = gh_call(gh.commit_changes, changes, tag(f"restore {old_sha[:8]}", "user"))
        return dict(hash=sha)

    return r
