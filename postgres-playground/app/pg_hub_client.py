"""PostgresHubClient: make a SQL store look like a LangSmith Hub client (same trick as GitHubHubClient).

ContextHubBackend only calls `pull_agent` / `push_agent`; implement them over PgStore and the stock backend
supplies tree cache, ~50 ms write batching, rebase-and-retry on conflict, ls/read/grep/glob/edit/delete.
Bound to one branch (`ref`): main or testing.
"""
from __future__ import annotations

import uuid

from langsmith.schemas import AgentContext, FileEntry
from langsmith.utils import LangSmithConflictError, LangSmithError, LangSmithNotFoundError, parse_hub_identifier

from common.github_api import summarize, tag

from .pgstore import Conflict, NotFound, PgStore


class PostgresHubClient:
    def __init__(self, store: PgStore, ref: str):
        self.store, self.ref = store, ref

    def pull_agent(self, identifier: str, *, version: str | None = None) -> AgentContext:
        _, repo, commit = parse_hub_identifier(identifier)
        try:
            h = self.store.resolve(repo, version or (commit if commit != "latest" else None), self.ref)
            if h is None:
                raise LangSmithNotFoundError(f"branch {self.ref!r} has no commits yet")
            files = self.store.snapshot(h)
        except NotFound as e:
            raise LangSmithNotFoundError(str(e)) from e
        return AgentContext(
            commit_id=uuid.uuid5(uuid.NAMESPACE_URL, h), commit_hash=h,
            files={p: FileEntry(type="file", content=t) for p, t in files.items()})

    def push_agent(self, identifier: str, *, files: dict, parent_commit: str | None = None, **_ignored) -> str:
        _, repo, _ = parse_hub_identifier(identifier)
        changes = {p: (e.content if e is not None else None) for p, e in files.items()}
        try:
            h = self.store.commit_changes(repo, self.ref, changes, tag(summarize(changes), "agent"), parent_commit)
        except Conflict as e:
            raise LangSmithConflictError(str(e)) from e
        except Exception as e:  # DB down etc.: the backend turns LangSmithError into a tool error for the agent
            raise LangSmithError(f"{type(e).__name__}: {e}") from e
        return f"https://postgres.invalid/context/{repo}/{h[:8]}"  # only the path shape matters to the backend
