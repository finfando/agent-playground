"""Option A: make GitHub look like a LangSmith Hub client.

`deepagents.backends.context_hub.ContextHubBackend` only ever calls two methods
on its client, `pull_agent` and `push_agent`. Implement those on top of GitHub's
Git Data API and the stock backend gives us, for free:

  * in-memory tree cache and all of ls/read/grep/glob/edit/delete/upload/download
  * write batching (writes within ~50 ms become ONE commit)
  * conflict handling: on a stale parent it re-pulls, rebases pending edits, retries

Contracts we must honour (see ContextHubBackend):
  * pull_agent -> AgentContext(commit_hash, files={path: FileEntry}); raise
    LangSmithNotFoundError when there is nothing to pull (backend treats it as empty).
  * push_agent(files={path: FileEntry | None}, parent_commit) -> URL whose *path* is
    /context/<name>/<8 hex of the new commit>; the backend parses the hash out of it.
    None deletes. A stale parent_commit -> LangSmithConflictError.
"""
from __future__ import annotations

import uuid

from langsmith.schemas import AgentContext, FileEntry
from langsmith.utils import LangSmithConflictError, LangSmithError, LangSmithNotFoundError, parse_hub_identifier

from common.github_api import GitHub, GitHubError, summarize, tag


class GitHubHubClient:
    def __init__(self, gh: GitHub):
        self.gh = gh

    def pull_agent(self, identifier: str, *, version: str | None = None) -> AgentContext:
        _, _, commit = parse_hub_identifier(identifier)
        try:
            sha = self.gh.resolve(version or (commit if commit != "latest" else None))
            if sha is None:
                raise LangSmithNotFoundError(f"branch {self.gh.branch!r} does not exist yet")
            files = self.gh.snapshot(sha)
        except GitHubError as e:
            raise (LangSmithNotFoundError if e.not_found else LangSmithError)(str(e)) from e
        return AgentContext(
            commit_id=uuid.uuid5(uuid.NAMESPACE_URL, sha), commit_hash=sha,
            files={p: FileEntry(type="file", content=t) for p, t in files.items()},
        )

    def push_agent(self, identifier: str, *, files: dict, parent_commit: str | None = None, **_ignored) -> str:
        _, name, _ = parse_hub_identifier(identifier)
        changes = {p: (e.content if e is not None else None) for p, e in files.items()}
        try:
            sha = self.gh.commit_changes(changes, tag(summarize(changes), "agent"), parent_commit)
        except GitHubError as e:
            raise (LangSmithConflictError if e.conflict else LangSmithError)(str(e)) from e
        # Not a real page; the path shape is all ContextHubBackend looks at.
        return f"https://github.invalid/context/{name}/{sha[:8]}"
