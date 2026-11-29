"""Option B: a standalone `GitHubBackend(BackendProtocol)`; no LangSmith types involved.

Deliberately different from ContextHubBackend in how it talks to GitHub:

  * no cache: every read hits GitHub (Contents API), so it always sees the latest head
  * one commit PER file operation (Contents API PUT/DELETE), not batched
  * per-file optimistic locking with the blob `sha`; a 409 re-reads and retries
  * ls/glob list from the Git tree (paths only, no blob downloads); grep fetches blobs

Mounted at /memories/ via CompositeBackend, so paths here are relative to the
configured branch + prefix (see common/github_api.py).
"""
from __future__ import annotations

import fnmatch
import logging
import os
import re

from deepagents.backends.protocol import (
    FILE_NOT_FOUND,
    INVALID_PATH,
    BackendProtocol,
    DeleteResult,
    EditResult,
    FileDownloadResponse,
    FileInfo,
    FileUploadResponse,
    GlobResult,
    GrepMatch,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import (
    InvalidGlobPatternError,
    _filter_files_by_path,
    _normalize_path,
    _relative_to_root,
    compile_grep_include_glob,
    create_file_data,
    perform_string_replacement,
    slice_read_response,
)

from common.github_api import GitHub, GitHubError, tag

log = logging.getLogger(__name__)
_RETRIES = 3


class GitHubBackend(BackendProtocol):
    def __init__(self, gh: GitHub, author: str = "agent"):
        self.gh, self.author = gh, author

    @staticmethod
    def _rel(path: str) -> str:
        return path.lstrip("/")

    def _paths(self) -> list[str]:
        head = self.gh.ref_sha()
        return list(self.gh.tree(head)) if head else []

    def _snapshot(self) -> dict[str, str]:
        head = self.gh.ref_sha()
        return self.gh.snapshot(head) if head else {}

    # ---- reads ----
    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        try:
            item = self.gh.contents_get(self._rel(file_path))
        except GitHubError as e:
            return ReadResult(error=f"GitHub unavailable: {e}")
        if item is None:
            return ReadResult(error=f"File '{file_path}' not found")
        if isinstance(item, list):
            return ReadResult(error=f"'{file_path}' is a directory")
        return slice_read_response(create_file_data(self.gh.decode(item)), offset, limit)

    def ls(self, path: str = "/") -> LsResult:
        prefix = self._rel(path).rstrip("/")
        try:
            paths = self._paths()
        except GitHubError as e:
            return LsResult(error=f"GitHub unavailable: {e}")
        dirs: set[str] = set()
        entries: list[FileInfo] = []
        for p in paths:
            if prefix and not p.startswith(prefix + "/"):
                continue
            rest = p[len(prefix) + 1:] if prefix else p
            head, sep, _ = rest.partition("/")
            if not sep:
                entries.append(FileInfo(path=f"/{p}", is_dir=False))
            else:
                d = f"{prefix}/{head}" if prefix else head
                if d not in dirs:
                    dirs.add(d)
                    entries.append(FileInfo(path=f"/{d}", is_dir=True))
        return LsResult(entries=entries)

    def grep(self, pattern: str, path: str | None = None, glob: str | None = None, *,
             max_count: int | None = None) -> GrepResult:
        try:
            snap = self._snapshot()
        except GitHubError as e:
            return GrepResult(error=f"GitHub unavailable: {e}")
        prefix = self._rel(path).rstrip("/") if path else ""
        glob_re = re.compile(fnmatch.translate(os.path.normcase(glob))) if glob else None
        matches: list[GrepMatch] = []
        for p, text in snap.items():
            if prefix and not p.startswith(prefix):
                continue
            if glob_re is not None and not glob_re.match(os.path.normcase(p)):
                continue
            for i, line in enumerate(text.splitlines(), start=1):
                if pattern in line:
                    if max_count is not None and len(matches) >= max_count:
                        return GrepResult(matches=matches, truncated=True)
                    matches.append(GrepMatch(path=f"/{p}", line=i, text=line))
        return GrepResult(matches=matches)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        try:
            paths = self._paths()
        except GitHubError as e:
            return GlobResult(error=f"GitHub unavailable: {e}")
        try:
            matcher = compile_grep_include_glob(pattern)
        except InvalidGlobPatternError as e:
            return GlobResult(error=str(e))
        try:
            root = _normalize_path(path)
        except ValueError:
            return GlobResult(matches=[])
        files = _filter_files_by_path(dict.fromkeys(f"/{p}" for p in paths), root)
        return GlobResult(matches=[FileInfo(path=f, is_dir=False) for f in files
                                   if matcher(_relative_to_root(f, root)) or matcher(f[1:])])

    # ---- writes: one commit per call ----
    def _put(self, rel: str, make_text, message: str):
        """Read-modify-write with the blob sha as lock; retry on 409/422. `make_text(old|None)`
        returns the new text, or raises ValueError(msg) to abort."""
        last: GitHubError | None = None
        for _ in range(_RETRIES):
            self.gh.ensure_branch()
            item = self.gh.contents_get(rel)
            if isinstance(item, list):
                raise ValueError(f"'{rel}' is a directory")
            old = self.gh.decode(item) if item else None
            text = make_text(old)
            try:
                return self.gh.contents_put(rel, text, tag(message, self.author), item["sha"] if item else None)
            except GitHubError as e:
                if not e.conflict:
                    raise
                last = e
        raise last  # type: ignore[misc]

    def write(self, file_path: str, content: str) -> WriteResult:
        rel = self._rel(file_path)
        try:
            self._put(rel, lambda _old: content, f"write {rel}")
        except (GitHubError, ValueError) as e:
            return WriteResult(error=f"GitHub unavailable: {e}")
        return WriteResult(path=file_path)

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:  # noqa: FBT001, FBT002
        rel = self._rel(file_path)
        count = 0

        def apply(old: str | None) -> str:
            nonlocal count
            if old is None:
                raise ValueError(f"Error: File '{file_path}' not found")
            res = perform_string_replacement(old, old_string, new_string, replace_all)
            if isinstance(res, str):
                raise ValueError(res)
            new, count = res
            return new

        try:
            self._put(rel, apply, f"edit {rel}")
        except ValueError as e:
            return EditResult(error=str(e))
        except GitHubError as e:
            return EditResult(error=f"GitHub unavailable: {e}")
        return EditResult(path=file_path, occurrences=count)

    def delete(self, file_path: str) -> DeleteResult:
        base = self._rel(file_path).rstrip("/")
        try:
            targets = [p for p in self._paths() if p == base or p.startswith(base + "/")]
            if not targets:
                return DeleteResult(error=f"Error: File '{file_path}' not found")
            for p in targets:  # one commit per file (Contents API has no multi-delete)
                item = self.gh.contents_get(p)
                if isinstance(item, dict):
                    self.gh.contents_delete(p, item["sha"], tag(f"delete {p}", self.author))
        except GitHubError as e:
            return DeleteResult(error=f"GitHub unavailable: {e}")
        return DeleteResult(path=file_path)

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        out = []
        for path, content in files:
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                out.append(FileUploadResponse(path=path, error=INVALID_PATH))
                continue
            r = self.write(path, text)
            out.append(FileUploadResponse(path=path, error=r.error))
        return out

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        out = []
        for path in paths:
            try:
                item = self.gh.contents_get(self._rel(path))
            except GitHubError as e:
                out.append(FileDownloadResponse(path=path, error=f"GitHub unavailable: {e}"))
                continue
            if isinstance(item, dict):
                out.append(FileDownloadResponse(path=path, content=self.gh.decode(item).encode()))
            else:
                out.append(FileDownloadResponse(path=path, error=FILE_NOT_FOUND))
        return out
