"""In-memory fake of the GitHub REST endpoints the playgrounds use (Git Data + Contents + commits).

Mirrors the real API's failure modes that matter here:
  * PATCH ref non-fast-forward            -> 422
  * Contents PUT on existing file w/o sha -> 422, with stale sha -> 409
  * tree entry deleting a missing path    -> 422
"""
from __future__ import annotations

import base64
import difflib
import hashlib
import json
import socket
import threading
import time

import uvicorn
from fastapi import FastAPI, HTTPException, Request


def _h(*parts: str) -> str:
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


class FakeGitHub:
    def __init__(self, empty: bool = False):
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, dict[str, str]] = {}  # tree sha -> {path: blob sha}
        self.commits: dict[str, dict] = {}
        self.refs: dict[str, str] = {}
        self.n = 0
        if not empty:
            files = {"README.md": b"# real project\n", "src/app.py": b"print('hi')\n"}
            self.refs["main"] = self._commit({p: self._blob(c) for p, c in files.items()}, "initial", None)

    # -- object helpers --
    def _blob(self, data: bytes) -> str:
        sha = _h("blob", data.decode("utf-8", "replace"))
        self.blobs[sha] = data
        return sha

    def _tree(self, flat: dict[str, str]) -> str:
        sha = _h("tree", json.dumps(flat, sort_keys=True))
        self.trees[sha] = dict(flat)
        return sha

    def _commit(self, flat: dict[str, str], msg: str, parent: str | None) -> str:
        self.n += 1
        t = self._tree(flat)
        sha = _h("commit", t, msg, parent or "", str(self.n))
        self.commits[sha] = dict(tree=t, parents=[parent] if parent else [], message=msg,
                                 date=f"2026-11-29T18:{self.n % 60:02d}:00Z")
        return sha

    def full(self, ref: str) -> str:
        if ref in self.commits:
            return ref
        m = [s for s in self.commits if s.startswith(ref)]
        if len(m) != 1:
            raise HTTPException(404, "Not Found")
        return m[0]

    def flat(self, commit: str) -> dict[str, str]:
        return self.trees[self.commits[commit]["tree"]]

    def is_ancestor(self, anc: str, desc: str) -> bool:
        stack, seen = [desc], set()
        while stack:
            c = stack.pop()
            if c == anc:
                return True
            if c in seen:
                continue
            seen.add(c)
            stack += self.commits[c]["parents"]
        return False


def make_app(gh: FakeGitHub) -> FastAPI:
    app = FastAPI()
    P = "/repos/{o}/{r}"

    @app.get(P)
    def repo(o: str, r: str):
        return {"default_branch": "main"}

    @app.get(P + "/git/ref/heads/{branch:path}")
    def get_ref(o: str, r: str, branch: str):
        if not gh.refs:
            raise HTTPException(409, "Git Repository is empty.")
        if branch not in gh.refs:
            raise HTTPException(404, "Not Found")
        return {"object": {"sha": gh.refs[branch]}}

    @app.post(P + "/git/refs")
    async def create_ref(o: str, r: str, req: Request):
        b = await req.json()
        name = b["ref"].removeprefix("refs/heads/")
        if name in gh.refs:
            raise HTTPException(422, "Reference already exists")
        gh.refs[name] = b["sha"]
        return {"ref": b["ref"]}

    @app.patch(P + "/git/refs/heads/{branch:path}")
    async def update_ref(o: str, r: str, branch: str, req: Request):
        b = await req.json()
        if not gh.is_ancestor(gh.refs[branch], b["sha"]):
            raise HTTPException(422, "Update is not a fast forward")
        gh.refs[branch] = b["sha"]
        return {"object": {"sha": b["sha"]}}

    @app.get(P + "/git/commits/{sha}")
    def get_commit(o: str, r: str, sha: str):
        c = gh.commits[gh.full(sha)]
        return {"sha": gh.full(sha), "tree": {"sha": c["tree"]}, "message": c["message"],
                "parents": [{"sha": p} for p in c["parents"]]}

    @app.post(P + "/git/commits")
    async def post_commit(o: str, r: str, req: Request):
        b = await req.json()
        parent = b["parents"][0] if b["parents"] else None
        # re-use the tree object as-is
        gh.n += 1
        sha = _h("commit", b["tree"], b["message"], parent or "", str(gh.n))
        gh.commits[sha] = dict(tree=b["tree"], parents=b["parents"], message=b["message"],
                               date=f"2026-11-29T18:{gh.n % 60:02d}:00Z")
        return {"sha": sha}

    @app.get(P + "/git/trees/{sha}")
    def get_tree(o: str, r: str, sha: str, recursive: str | None = None):
        return {"sha": sha, "tree": [{"path": p, "type": "blob", "sha": s, "mode": "100644"}
                                     for p, s in sorted(gh.trees[sha].items())]}

    @app.post(P + "/git/trees")
    async def post_tree(o: str, r: str, req: Request):
        b = await req.json()
        flat = dict(gh.trees[b["base_tree"]])
        for e in b["tree"]:
            if e["sha"] is None:
                if e["path"] not in flat:
                    raise HTTPException(422, "tree delete of missing path")
                del flat[e["path"]]
            else:
                flat[e["path"]] = e["sha"]
        return {"sha": gh._tree(flat)}

    @app.post(P + "/git/blobs")
    async def post_blob(o: str, r: str, req: Request):
        b = await req.json()
        return {"sha": gh._blob(b["content"].encode())}

    @app.get(P + "/git/blobs/{sha}")
    def get_blob(o: str, r: str, sha: str):
        return {"content": base64.b64encode(gh.blobs[sha]).decode(), "encoding": "base64"}

    # ---- contents ----
    @app.get(P + "/contents/{path:path}")
    def get_contents(o: str, r: str, path: str, ref: str | None = None):
        head = gh.refs.get(ref or "main") or gh.full(ref)
        flat = gh.flat(head)
        if path in flat:
            return {"type": "file", "sha": flat[path], "path": path, "encoding": "base64",
                    "content": base64.encodebytes(gh.blobs[flat[path]]).decode()}
        kids = [p for p in flat if p.startswith(path.rstrip("/") + "/")]
        if kids:
            return [{"type": "file", "path": p, "sha": flat[p]} for p in kids]
        raise HTTPException(404, "Not Found")

    def _write(branch: str, path: str, blob: str | None, msg: str, sha: str | None):
        head = gh.refs.get(branch)
        if head is None and gh.refs:
            raise HTTPException(404, "Branch not found")
        flat = dict(gh.flat(head)) if head else {}  # no refs at all => first commit of an empty repo
        if path in flat and sha is None and blob is not None:
            raise HTTPException(422, "sha wasn't supplied")
        if path in flat and sha is not None and flat[path] != sha:
            raise HTTPException(409, f"{path} does not match {sha}")
        if blob is None:
            flat.pop(path, None)
        else:
            flat[path] = blob
        gh.refs[branch] = gh._commit(flat, msg, head)
        return {"commit": {"sha": gh.refs[branch]}}

    @app.put(P + "/contents/{path:path}")
    async def put_contents(o: str, r: str, path: str, req: Request):
        b = await req.json()
        return _write(b.get("branch") or "main", path, gh._blob(base64.b64decode(b["content"])), b["message"], b.get("sha"))

    @app.delete(P + "/contents/{path:path}")
    async def del_contents(o: str, r: str, path: str, req: Request):
        b = await req.json()
        if gh.flat(gh.refs[b["branch"]]).get(path) != b["sha"]:
            raise HTTPException(409, "sha mismatch")
        return _write(b["branch"], path, None, b["message"], b["sha"])

    # ---- history ----
    @app.get(P + "/commits")
    def list_commits(o: str, r: str, sha: str, per_page: int = 30, path: str = ""):
        out, c = [], gh.refs.get(sha)
        if c is None:
            raise HTTPException(404, "Not Found")
        while c:
            info = gh.commits[c]
            par = info["parents"][0] if info["parents"] else None
            sub = lambda f: {p: s for p, s in f.items() if p.startswith(path)}  # noqa: E731
            if not path or sub(gh.flat(c)) != sub(gh.flat(par) if par else {}):
                out.append({"sha": c, "parents": [{"sha": p} for p in info["parents"]],
                            "commit": {"message": info["message"], "author": {"date": info["date"]}}})
            c = par
        return out[:per_page]

    @app.get(P + "/commits/{sha}")
    def get_commit_full(o: str, r: str, sha: str):
        c = gh.full(sha)
        info = gh.commits[c]
        new = gh.flat(c)
        old = gh.flat(info["parents"][0]) if info["parents"] else {}
        files = []
        for p in sorted(set(new) | set(old)):
            if new.get(p) != old.get(p):
                a = gh.blobs[old[p]].decode().splitlines(True) if p in old else []
                b = gh.blobs[new[p]].decode().splitlines(True) if p in new else []
                patch = "".join(list(difflib.unified_diff(a, b, "a", "b"))[2:])
                files.append({"filename": p, "status": "modified", "patch": patch})
        return {"sha": c, "files": files, "parents": [{"sha": p} for p in info["parents"]],
                "commit": {"message": info["message"], "author": {"date": info["date"]}}}

    return app


class Server:
    """Run the fake on a free port in a thread."""

    def __init__(self, empty: bool = False):
        self.gh = FakeGitHub(empty)
        s = socket.socket(); s.bind(("127.0.0.1", 0)); self.port = s.getsockname()[1]; s.close()
        self.server = uvicorn.Server(uvicorn.Config(make_app(self.gh), host="127.0.0.1", port=self.port, log_level="error"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self):
        self.thread.start()
        while not self.server.started:
            time.sleep(0.02)
        return self

    def __exit__(self, *a):
        self.server.should_exit = True
        self.thread.join(5)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"


if __name__ == "__main__":  # python -m tests.fake_github  -> manual playground against the fake
    with Server() as s:
        print("fake GitHub at", s.url, "repo any/any")
        while True:
            time.sleep(60)
