"""Versioned file store on SQL (Postgres in production, SQLite for zero-setup), git-like.

Model
  blobs(hash, content)                 content-addressed file bodies (deduplicated across commits)
  commits(hash, repo, parent, ...)     linear history per repo
  trees(commit, path, blob)            full snapshot per commit (fine for skill-sized trees)
  refs(repo, name, commit)             branch heads: `main` (published) and `testing` (editor's branch)

A write is ONE transaction: insert blobs + commit + tree, then move the ref with a compare-and-swap
(`UPDATE refs ... WHERE commit = :parent`). If another writer moved the ref first the CAS matches no
row, the transaction rolls back (nothing partial persists) and the caller gets `Conflict` -- the same
optimistic-concurrency contract ContextHubBackend expects from the hosted Hub (HTTP 409).
"""
from __future__ import annotations

import difflib
import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import Connection, Engine

MAIN, TESTING = "main", "testing"
md = sa.MetaData()
blobs = sa.Table("blobs", md, sa.Column("hash", sa.String(40), primary_key=True), sa.Column("content", sa.Text, nullable=False))
repos = sa.Table("repos", md, sa.Column("name", sa.String(100), primary_key=True), sa.Column("created_at", sa.String(40)))
commits = sa.Table(
    "commits", md,
    sa.Column("hash", sa.String(40), primary_key=True), sa.Column("repo", sa.String(100), nullable=False, index=True),
    sa.Column("parent", sa.String(40)), sa.Column("message", sa.Text), sa.Column("author", sa.String(40)),
    sa.Column("created_at", sa.String(40)),
)
trees = sa.Table(
    "trees", md,
    sa.Column("commit", sa.String(40), primary_key=True), sa.Column("path", sa.Text, primary_key=True),
    sa.Column("blob", sa.String(40), nullable=False),
)
refs = sa.Table(
    "refs", md,
    sa.Column("repo", sa.String(100), primary_key=True), sa.Column("name", sa.String(100), primary_key=True),
    sa.Column("commit", sa.String(40), nullable=False),
)


class StoreError(Exception):
    pass


class Conflict(StoreError):
    """Stale parent / ref moved underneath us."""


class NotFound(StoreError):
    pass


@dataclass(frozen=True)
class BlobHash:
    """Reuse an existing blob (restore): no content re-upload."""
    hash: str


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _blob_hash(text: str) -> str:
    return hashlib.sha1(b"blob\0" + text.encode()).hexdigest()


class PgStore:
    def __init__(self, url: str):
        kw = {"connect_args": {"timeout": 30}} if url.startswith("sqlite") else {"pool_pre_ping": True}
        self.engine: Engine = sa.create_engine(url, **kw)
        md.create_all(self.engine)

    # ---------------- helpers ----------------
    def _insert_ignore(self, conn: Connection, table: sa.Table, rows: list[dict]):
        if not rows:
            return
        d = postgresql if self.engine.dialect.name == "postgresql" else sqlite
        conn.execute(d.insert(table).values(rows).on_conflict_do_nothing())

    @staticmethod
    def _head(conn: Connection, repo: str, ref: str) -> str | None:
        return conn.execute(sa.select(refs.c.commit).where(refs.c.repo == repo, refs.c.name == ref)).scalar()

    @staticmethod
    def _tree(conn: Connection, commit: str) -> dict[str, str]:
        return {r.path: r.blob for r in conn.execute(sa.select(trees.c.path, trees.c.blob).where(trees.c.commit == commit))}

    def ensure_repo(self, repo: str) -> None:
        with self.engine.begin() as c:
            self._insert_ignore(c, repos, [{"name": repo, "created_at": _now()}])

    def delete_repo(self, repo: str) -> None:
        """Remove a repo and everything it owns (used by the Hub-compatible HTTP server)."""
        with self.engine.begin() as c:
            hs = c.execute(sa.select(commits.c.hash).where(commits.c.repo == repo)).scalars().all()
            for chunk in range(0, len(hs), 500):
                c.execute(trees.delete().where(trees.c.commit.in_(hs[chunk:chunk + 500])))
            c.execute(commits.delete().where(commits.c.repo == repo))
            c.execute(refs.delete().where(refs.c.repo == repo))
            c.execute(repos.delete().where(repos.c.name == repo))
            # blobs are content-addressed and shared across repos; unreferenced ones are left for a GC job

    # ---------------- reads ----------------
    def head(self, repo: str, ref: str) -> str | None:
        with self.engine.connect() as c:
            return self._head(c, repo, ref)

    def resolve(self, repo: str, ref_or_hash: str | None, default_ref: str) -> str | None:
        """Branch name / full or abbreviated commit hash / None (-> default_ref head)."""
        with self.engine.connect() as c:
            if not ref_or_hash or ref_or_hash == "latest":
                return self._head(c, repo, default_ref)
            if (h := self._head(c, repo, ref_or_hash)) is not None:
                return h
            rows = c.execute(sa.select(commits.c.hash).where(
                commits.c.repo == repo, commits.c.hash.like(ref_or_hash + "%"))).scalars().all()
            if len(rows) != 1:
                raise NotFound(f"commit {ref_or_hash!r} not found")
            return rows[0]

    def snapshot(self, commit: str) -> dict[str, str]:
        with self.engine.connect() as c:
            rows = c.execute(sa.select(trees.c.path, blobs.c.content)
                             .join(blobs, blobs.c.hash == trees.c.blob).where(trees.c.commit == commit))
            return {r.path: r.content for r in rows}

    def tree(self, commit: str) -> dict[str, str]:
        with self.engine.connect() as c:
            return self._tree(c, commit)

    def commit_info(self, commit: str) -> dict:
        with self.engine.connect() as c:
            r = c.execute(sa.select(commits).where(commits.c.hash == commit)).mappings().first()
        if not r:
            raise NotFound(f"commit {commit!r} not found")
        return dict(r)

    def log(self, repo: str, ref: str, limit: int = 50) -> list[dict]:
        out: list[dict] = []
        with self.engine.connect() as c:
            h = self._head(c, repo, ref)
            while h and len(out) < limit:
                r = c.execute(sa.select(commits).where(commits.c.hash == h)).mappings().first()
                if not r:
                    break
                out.append(dict(r))
                h = r["parent"]
        return out

    def is_ancestor(self, conn: Connection, anc: str, desc: str) -> bool:
        h: str | None = desc
        while h:
            if h == anc:
                return True
            h = conn.execute(sa.select(commits.c.parent).where(commits.c.hash == h)).scalar()
        return False

    def diff(self, commit: str) -> str:
        info = self.commit_info(commit)
        new = self.snapshot(commit)
        old = self.snapshot(info["parent"]) if info["parent"] else {}
        out = []
        for p in sorted(set(new) | set(old)):
            if new.get(p) != old.get(p):
                out.append("".join(difflib.unified_diff(
                    old.get(p, "").splitlines(True), new.get(p, "").splitlines(True), f"a/{p}", f"b/{p}")))
        return "\n".join(out)

    # ---------------- writes ----------------
    def commit_changes(self, repo: str, ref: str, changes: dict[str, "str | BlobHash | None"], message: str,
                       parent: str | None = None, author: str = "agent") -> str:
        """Atomic multi-file commit on `ref` (None deletes a path). `parent` (full or abbreviated hash)
        must be the ref's current head or Conflict is raised. `testing` is forked from `main` on first write."""
        with self.engine.begin() as c:
            self._insert_ignore(c, repos, [{"name": repo, "created_at": _now()}])
            head = self._head(c, repo, ref)
            forked = False
            if head is None and ref != MAIN:
                head, forked = self._head(c, repo, MAIN), True       # branch off main
            if parent and (head is None or not head.startswith(parent)):
                raise Conflict(f"parent {parent[:8]} is not head {(head or 'none')[:8]}")
            tree = self._tree(c, head) if head else {}
            new_blobs: list[dict] = []
            for path, val in changes.items():
                path = path.lstrip("/")
                if val is None:
                    tree.pop(path, None)
                elif isinstance(val, BlobHash):
                    tree[path] = val.hash
                else:
                    h = _blob_hash(val)
                    new_blobs.append({"hash": h, "content": val})
                    tree[path] = h
            self._insert_ignore(c, blobs, new_blobs)
            ts = _now()
            h = hashlib.sha1(json.dumps([head, sorted(tree.items()), message, ts, uuid.uuid4().hex]).encode()).hexdigest()
            c.execute(commits.insert().values(hash=h, repo=repo, parent=head, message=message, author=author, created_at=ts))
            self._insert_ignore(c, trees, [{"commit": h, "path": p, "blob": b} for p, b in tree.items()])
            self._move_ref(c, repo, ref, old=None if (head is None or forked) else head, new=h)
            return h

    def _move_ref(self, c: Connection, repo: str, ref: str, old: str | None, new: str) -> None:
        """Compare-and-swap. old=None means the ref must not exist yet."""
        if old is None:
            try:
                c.execute(refs.insert().values(repo=repo, name=ref, commit=new))
            except sa.exc.IntegrityError as e:
                raise Conflict(f"ref {ref!r} was created concurrently") from e
            return
        res = c.execute(refs.update().where(refs.c.repo == repo, refs.c.name == ref, refs.c.commit == old).values(commit=new))
        if res.rowcount != 1:
            raise Conflict(f"ref {ref!r} moved concurrently")

    def publish(self, repo: str) -> str:
        """Fast-forward main to testing. Conflict if main has commits testing doesn't contain."""
        with self.engine.begin() as c:
            test, main = self._head(c, repo, TESTING), self._head(c, repo, MAIN)
            if test is None:
                raise NotFound("nothing to publish: the testing branch has no commits")
            if main == test:
                return test
            if main is not None and not self.is_ancestor(c, main, test):
                raise Conflict("main has changes that testing does not contain; cannot fast-forward")
            self._move_ref(c, repo, MAIN, old=main, new=test)
            return test
