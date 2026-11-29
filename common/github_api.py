"""Thin GitHub REST client (httpx) shared by both GitHub-backed playgrounds.

All agent memory lives on one *branch* of one repo, under one *path prefix*
(default branch `agent/memory`, prefix `memory/`) so the agent can never touch
your real code. Configuration (env):

    GITHUB_REPO     owner/name                      (required)
    GITHUB_TOKEN    fine-grained PAT, Contents: read+write (required)
    GITHUB_BRANCH   the TESTING branch, default agent/skills-testing (created from the default branch on first write)
    GITHUB_MAIN_BRANCH  the published branch, default = the repo's default branch
    GITHUB_PREFIX   folder holding the skills, default skills/
    GITHUB_API_URL  default https://api.github.com   (override for GHES / tests)
"""
from __future__ import annotations

import base64
import copy
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import httpx


class GitHubError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitHub {status}: {message}")
        self.status = status

    @property
    def conflict(self) -> bool:  # stale sha / non-fast-forward ref update
        return self.status in (409, 422)

    @property
    def not_found(self) -> bool:
        return self.status == 404


@dataclass(frozen=True)
class BlobSha:
    """Reference an existing blob (used by restore: no re-upload of content)."""
    sha: str


def tag(message: str, who: str) -> str:
    return f"[{who}] {message}"


def untag(message: str) -> tuple[str, str]:
    """Split '[who] msg' -> (who, msg); commits not made by us count as 'external'."""
    first = message.split("\n", 1)[0]
    if first.startswith("[") and "] " in first:
        who, rest = first[1:].split("] ", 1)
        return who, rest
    return "external", first


def summarize(changes: dict) -> str:
    parts = []
    for label, ps in (("update", [p for p, v in changes.items() if v is not None]),
                      ("delete", [p for p, v in changes.items() if v is None])):
        if ps:
            parts.append(f"{label} {', '.join(ps[:3])}{'…' if len(ps) > 3 else ''}")
    return "; ".join(parts) or "empty commit"


class GitHub:
    def __init__(self, repo: str, token: str | None = None, branch: str = "agent/memory",
                 prefix: str = "skills/", api_url: str | None = None, main_branch: str | None = None):
        self.repo, self.branch, self.main_branch = repo, branch, main_branch
        self.prefix = prefix.strip("/") + "/" if prefix.strip("/") else ""
        token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self.http = httpx.Client(base_url=api_url or os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                                 headers=headers, timeout=30)
        self._blobs: dict[str, str] = {}  # blob sha -> text (immutable, safe to cache forever)

    @classmethod
    def from_env(cls) -> "GitHub":
        repo = os.environ.get("GITHUB_REPO")
        if not repo or "/" not in repo:
            raise RuntimeError("Set GITHUB_REPO=owner/name (and GITHUB_TOKEN) to use a GitHub-backed playground.")
        return cls(repo, branch=os.environ.get("GITHUB_BRANCH", "agent/skills-testing"),
                   prefix=os.environ.get("GITHUB_PREFIX", "skills/"),
                   main_branch=os.environ.get("GITHUB_MAIN_BRANCH"))

    def for_branch(self, branch: str) -> "GitHub":
        """Same repo/prefix/connection (and blob cache), different branch."""
        g = copy.copy(self)
        g.branch = branch
        return g

    def resolved_main(self) -> str:
        if not self.main_branch:
            self.main_branch = self.default_branch()
        return self.main_branch

    # ---- low level ----
    def request(self, method: str, path: str, **kw):
        r = self.http.request(method, f"/repos/{self.repo}{path}", **kw)
        if r.status_code >= 400:
            try:
                msg = r.json().get("message", r.text)
            except Exception:
                msg = r.text
            raise GitHubError(r.status_code, msg)
        return r.json() if r.content else {}

    # ---- refs / commits ----
    def default_branch(self) -> str:
        return self.request("GET", "")["default_branch"]

    def ref_sha(self, branch: str | None = None) -> str | None:
        try:
            return self.request("GET", f"/git/ref/heads/{branch or self.branch}")["object"]["sha"]
        except GitHubError as e:
            if e.not_found or (e.status == 409 and "empty" in str(e).lower()):
                return None
            raise

    def _bootstrap_empty_repo(self) -> str:
        """The Git Data API refuses empty repos; the Contents API can create the first commit
        (on the default branch). Only ever runs once, and only for a repo with no commits at all."""
        text = ("# Agent memory store\n\nCommits on the `%s` branch under `%s` are written by the "
                "Deep Agents playground.\n" % (self.branch, self.prefix))
        body = {"message": "[bootstrap] initialize repository",
                "content": base64.b64encode(text.encode()).decode()}
        return self.request("PUT", "/contents/README.md", json=body)["commit"]["sha"]

    def ensure_branch(self) -> str:
        sha = self.ref_sha()
        if sha:
            return sha
        base = self.ref_sha(self.default_branch()) or self._bootstrap_empty_repo()
        try:
            self.request("POST", "/git/refs", json={"ref": f"refs/heads/{self.branch}", "sha": base})
        except GitHubError as e:
            if not e.conflict:  # 422 "Reference already exists": lost a race, that's fine
                raise
        return self.ref_sha() or base

    def resolve(self, ref: str | None) -> str | None:
        """Full sha for None (branch head) or an abbreviated/full commit sha."""
        if not ref or ref == "latest":
            return self.ref_sha()
        return self.request("GET", f"/commits/{ref}")["sha"] if len(ref) < 40 else ref

    # ---- trees / blobs ----
    def tree(self, commit_sha: str) -> dict[str, str]:
        """{path relative to prefix: blob sha} for files under the prefix."""
        tree_sha = self.request("GET", f"/git/commits/{commit_sha}")["tree"]["sha"]
        entries = self.request("GET", f"/git/trees/{tree_sha}", params={"recursive": "1"})["tree"]
        return {e["path"][len(self.prefix):]: e["sha"] for e in entries
                if e["type"] == "blob" and e["path"].startswith(self.prefix)}

    def blob(self, sha: str) -> str:
        if sha not in self._blobs:
            b = self.request("GET", f"/git/blobs/{sha}")
            self._blobs[sha] = base64.b64decode(b["content"]).decode("utf-8", errors="replace")
        return self._blobs[sha]

    def snapshot(self, commit_sha: str) -> dict[str, str]:
        tree = self.tree(commit_sha)
        with ThreadPoolExecutor(8) as ex:
            texts = list(ex.map(self.blob, tree.values()))
        return dict(zip(tree.keys(), texts))

    # ---- atomic multi-file commit (Git Data API) ----
    def commit_changes(self, changes: dict[str, "str | BlobSha | None"], message: str,
                       parent: str | None = None) -> str:
        """One commit for many files. None deletes. Raises GitHubError(conflict) if `parent`
        (full or abbreviated sha) is not the branch head, or the ref moved underneath us."""
        head = self.ensure_branch()
        if parent and not head.startswith(parent):
            raise GitHubError(409, f"parent {parent[:8]} is not head {head[:8]}")
        existing = self.tree(head)
        entries = []
        for path, val in changes.items():
            full = self.prefix + path.lstrip("/")
            if val is None:
                if path.lstrip("/") in existing:
                    entries.append({"path": full, "mode": "100644", "type": "blob", "sha": None})
            elif isinstance(val, BlobSha):
                entries.append({"path": full, "mode": "100644", "type": "blob", "sha": val.sha})
            else:
                sha = self.request("POST", "/git/blobs", json={"content": val, "encoding": "utf-8"})["sha"]
                self._blobs[sha] = val
                entries.append({"path": full, "mode": "100644", "type": "blob", "sha": sha})
        if not entries:
            return head
        base_tree = self.request("GET", f"/git/commits/{head}")["tree"]["sha"]
        tree = self.request("POST", "/git/trees", json={"base_tree": base_tree, "tree": entries})["sha"]
        commit = self.request("POST", "/git/commits", json={"message": message, "tree": tree, "parents": [head]})["sha"]
        self.request("PATCH", f"/git/refs/heads/{self.branch}", json={"sha": commit, "force": False})
        return commit

    # ---- Contents API (single file, per-file optimistic lock via blob sha) ----
    def contents_get(self, path: str, ref: str | None = None):
        """File dict ({content (base64), sha, ...}), a list for a directory, or None if missing."""
        try:
            return self.request("GET", f"/contents/{self.prefix}{path.lstrip('/')}".rstrip("/"),
                                params={"ref": ref or self.branch})
        except GitHubError as e:
            if e.not_found:
                return None
            raise

    @staticmethod
    def decode(item: dict) -> str:
        return base64.b64decode(item["content"]).decode("utf-8", errors="replace")

    def contents_put(self, path: str, text: str, message: str, sha: str | None = None) -> str:
        body = {"message": message, "content": base64.b64encode(text.encode()).decode(), "branch": self.branch}
        if sha:
            body["sha"] = sha
        return self.request("PUT", f"/contents/{self.prefix}{path.lstrip('/')}", json=body)["commit"]["sha"]

    def contents_delete(self, path: str, sha: str, message: str) -> str:
        return self.request("DELETE", f"/contents/{self.prefix}{path.lstrip('/')}",
                            json={"message": message, "sha": sha, "branch": self.branch})["commit"]["sha"]

    # ---- history ----
    def list_commits(self, limit: int = 50) -> list[dict]:
        try:
            return self.request("GET", "/commits", params={"sha": self.branch, "per_page": limit,
                                                           "path": self.prefix.rstrip("/")})
        except GitHubError as e:
            if e.not_found or e.status == 409:
                return []
            raise

    def commit_diff(self, sha: str) -> str:
        files = self.request("GET", f"/commits/{sha}").get("files", [])
        out = []
        for f in files:
            if f["filename"].startswith(self.prefix):
                rel = f["filename"][len(self.prefix):]
                out.append(f"--- a/{rel}\n+++ b/{rel}\n{f.get('patch', '')}")
        return "\n".join(out)
