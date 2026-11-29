"""Local, LangSmith-Context-Hub-compatible service.

Implements the subset of the Hub HTTP API that `langsmith.Client.pull_agent` /
`push_agent` / `list_agents` use, so deepagents' real `ContextHubBackend` works
against it unchanged. Adds a few extra endpoints (history, diff, restore, raw
file edits) used by the playground UI.

Model: a repo is a linear chain of commits; each commit stores a full snapshot
`{path: content}`. Pushing with a stale `parent_commit` returns 409, exactly
like the hosted Hub (optimistic concurrency).
"""
from __future__ import annotations

import difflib
import hashlib
import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, HTTPException, Query, Request

TENANT = "local"
TENANT_ID = "00000000-0000-0000-0000-000000000001"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class HubStore:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.repos: dict[str, dict] = {}
        if path.exists():
            self.repos = json.loads(path.read_text())

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.repos, indent=1))
        tmp.replace(self.path)

    def get(self, name: str) -> dict:
        r = self.repos.get(name)
        if not r:
            raise HTTPException(404, f"repo {name!r} not found")
        return r

    def create(self, name: str, repo_type="agent", description=None, readme=None,
               tags=None, is_public=False) -> dict:
        with self.lock:
            if name in self.repos:
                raise HTTPException(409, "repo exists")
            self.repos[name] = dict(
                id=str(uuid.uuid4()), repo_handle=name, repo_type=repo_type,
                description=description, readme=readme, tags=tags or [],
                is_public=is_public, is_archived=False,
                created_at=_now(), updated_at=_now(), commits=[],
            )
            self._save()
            return self.repos[name]

    def delete(self, name: str) -> None:
        with self.lock:
            self.get(name)
            del self.repos[name]
            self._save()

    @staticmethod
    def resolve(repo: dict, ref: str | None) -> dict:
        commits = repo["commits"]
        if not commits:
            raise HTTPException(404, "repo has no commits")
        if not ref or ref == "latest":
            return commits[-1]
        for c in commits:
            if c["hash"].startswith(ref):
                return c
        raise HTTPException(404, f"commit {ref!r} not found")

    def commit(self, name: str, changes: dict[str, dict | None],
               parent: str | None, message: str | None = None,
               author: str = "agent") -> dict:
        """Apply `changes` ({path: entry|None}) on top of head. 409 if parent is stale."""
        with self.lock:
            repo = self.get(name)
            head = repo["commits"][-1] if repo["commits"] else None
            if parent is not None and head is not None and not head["hash"].startswith(parent):
                raise HTTPException(409, f"parent_commit {parent!r} is not head {head['hash'][:8]}")
            files = dict(head["files"]) if head else {}
            for p, entry in changes.items():
                if entry is None:
                    files.pop(p, None)
                else:
                    files[p] = entry
            h = hashlib.sha1(
                (json.dumps(files, sort_keys=True) + (head["hash"] if head else "") + _now()).encode()
            ).hexdigest()
            c = dict(
                id=str(uuid.uuid4()), hash=h, parent=head["hash"] if head else None,
                files=files, created_at=_now(), author=author,
                message=message or _summarize(head["files"] if head else {}, files),
            )
            repo["commits"].append(c)
            repo["updated_at"] = c["created_at"]
            self._save()
            return c


def _summarize(old: dict, new: dict) -> str:
    add = [p for p in new if p not in old]
    rem = [p for p in old if p not in new]
    mod = [p for p in new if p in old and new[p] != old[p]]
    parts = []
    for label, ps in (("add", add), ("update", mod), ("delete", rem)):
        if ps:
            parts.append(f"{label} {', '.join(ps[:3])}{'…' if len(ps) > 3 else ''}")
    return "; ".join(parts) or "empty commit"


def _repo_view(r: dict) -> dict:
    last = r["commits"][-1]["hash"] if r["commits"] else None
    return dict(
        repo_handle=r["repo_handle"], description=r["description"], readme=r["readme"],
        id=r["id"], tenant_id=TENANT_ID, created_at=r["created_at"], updated_at=r["updated_at"],
        is_public=r["is_public"], is_archived=r["is_archived"], tags=r["tags"],
        owner=TENANT, full_name=f"{TENANT}/{r['repo_handle']}",
        num_likes=0, num_downloads=0, num_views=0,
        last_commit_hash=last, num_commits=len(r["commits"]),
    )


def _commit_view(c: dict) -> dict:
    return dict(hash=c["hash"], parent=c["parent"], created_at=c["created_at"],
                author=c["author"], message=c["message"], num_files=len(c["files"]))


def build_router(store: HubStore) -> APIRouter:
    r = APIRouter()

    # ---- endpoints used by langsmith.Client (SDK-compatible) ----
    @r.get("/settings")
    def settings():
        return dict(id=TENANT_ID, display_name="Local Hub", created_at=_now(), tenant_handle=TENANT)

    @r.get("/info")
    def info():
        return dict(version="local-context-hub")

    @r.get("/repos")
    def list_repos(repo_type: str | None = None, query: str | None = None,
                   limit: int = 100, offset: int = 0, is_archived: str = "false",
                   is_public: str | None = None, match_prefix: str | None = None):
        items = [x for x in store.repos.values()
                 if (not repo_type or x["repo_type"] == repo_type)
                 and (not query or query in x["repo_handle"])]
        items.sort(key=lambda x: x["updated_at"], reverse=True)
        return dict(repos=[_repo_view(x) for x in items[offset:offset + limit]], total=len(items))

    @r.post("/repos/")
    async def create_repo(req: Request):
        b = await req.json()
        repo = store.create(b["repo_handle"], b.get("repo_type", "agent"), b.get("description"),
                            b.get("readme"), b.get("tags"), b.get("is_public", False))
        return dict(repo=_repo_view(repo))

    @r.get("/repos/{owner}/{name}")
    def get_repo(owner: str, name: str):
        return dict(repo=_repo_view(store.get(name)))

    @r.patch("/repos/{owner}/{name}")
    async def patch_repo(owner: str, name: str, req: Request):
        b = await req.json()
        repo = store.get(name)
        with store.lock:
            for k in ("description", "readme", "tags", "is_public"):
                if k in b:
                    repo[k] = b[k]
            store._save()
        return dict(repo=_repo_view(repo))

    for prefix in ("/v1/platform/hub/repos", "/platform/hub/repos"):
        @r.get(prefix + "/{owner}/{name}/directories")
        def pull(owner: str, name: str, commit: str | None = None, repo_type: str | None = None):
            c = store.resolve(store.get(name), commit)
            return dict(commit_id=c["id"], commit_hash=c["hash"], files=c["files"])

        @r.post(prefix + "/{owner}/{name}/directories/commits")
        async def push(owner: str, name: str, req: Request):
            b = await req.json()
            c = store.commit(name, b["files"], b.get("parent_commit"))
            return dict(commit=dict(id=c["id"], commit_hash=c["hash"], created_at=c["created_at"]))

        @r.delete(prefix + "/{owner}/{name}/directories")
        def delete_dir(owner: str, name: str):
            store.delete(name)
            return {}

    # ---- extra endpoints for the playground UI ----
    ui = APIRouter(prefix="/hub")

    @ui.get("/repos")
    def ui_repos():
        return [_repo_view(x) for x in sorted(store.repos.values(), key=lambda x: x["updated_at"], reverse=True)]

    @ui.post("/repos/{name}")
    def ui_create(name: str):
        if not name or not name.replace("-", "").replace("_", "").isalnum() or not name[0].isalpha():
            raise HTTPException(400, "name must start with a letter; letters, digits, - and _ only")
        repo = store.create(name.lower())
        return _repo_view(repo)

    @ui.delete("/repos/{name}")
    def ui_delete(name: str):
        store.delete(name)
        return {}

    @ui.get("/repos/{name}/commits")
    def ui_commits(name: str):
        return [_commit_view(c) for c in reversed(store.get(name)["commits"])]

    @ui.get("/repos/{name}/tree")
    def ui_tree(name: str, ref: str | None = None):
        repo = store.get(name)
        if not repo["commits"]:
            return dict(hash=None, files={})
        c = store.resolve(repo, ref)
        return dict(hash=c["hash"], files={p: e.get("content", "") if e.get("type") == "file" else f"<link {e}>"
                                           for p, e in c["files"].items()})

    @ui.put("/repos/{name}/file")
    async def ui_put(name: str, req: Request):
        b = await req.json()
        path = b["path"].lstrip("/")
        if not path:
            raise HTTPException(400, "empty path")
        c = store.commit(name, {path: {"type": "file", "content": b["content"]}},
                         b.get("parent"), b.get("message"), author="user")
        return _commit_view(c)

    @ui.delete("/repos/{name}/file")
    def ui_del(name: str, path: str, message: str | None = None):
        c = store.commit(name, {path.lstrip("/"): None}, None, message or f"delete {path}", author="user")
        return _commit_view(c)

    @ui.get("/repos/{name}/diff")
    def ui_diff(name: str, a: str | None = None, b: str | None = None):
        """Unified diff between two commits (default: head vs its parent)."""
        repo = store.get(name)
        cb = store.resolve(repo, b)
        ca = store.resolve(repo, a) if a else next((c for c in repo["commits"] if c["hash"] == cb["parent"]), None)
        fa = ca["files"] if ca else {}
        out = []
        for p in sorted(set(fa) | set(cb["files"])):
            x = fa.get(p, {}).get("content", "")
            y = cb["files"].get(p, {}).get("content", "")
            if x != y or (p in fa) != (p in cb["files"]):
                out.append("".join(difflib.unified_diff(
                    x.splitlines(True), y.splitlines(True), f"a/{p}", f"b/{p}")) or f"--- {p} (empty)\n")
        return dict(a=ca["hash"] if ca else None, b=cb["hash"], diff="\n".join(out))

    @ui.post("/repos/{name}/restore")
    async def ui_restore(name: str, req: Request):
        """Create a new commit whose tree equals an older commit (non-destructive revert)."""
        b = await req.json()
        repo = store.get(name)
        old = store.resolve(repo, b["hash"])
        head = repo["commits"][-1]
        changes = {p: None for p in head["files"] if p not in old["files"]}
        changes.update(old["files"])
        c = store.commit(name, changes, None, f"restore {old['hash'][:8]}", author="user")
        return _commit_view(c)

    r.include_router(ui)
    return r
