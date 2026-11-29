"""Storage-level read-only guard: reads pass through, every mutation is refused.

Used for the default/testing modes so read-only is enforced even if a model (or a bug) bypasses the
tool-level `permissions` rules.
"""
from __future__ import annotations

from deepagents.backends.protocol import (
    BackendProtocol,
    DeleteResult,
    EditResult,
    FileDownloadResponse,
    FileUploadResponse,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)


class ReadOnlyBackend(BackendProtocol):
    def __init__(self, inner: BackendProtocol, why: str = "read-only mode"):
        self.inner, self.why = inner, why

    def _msg(self, path: str) -> str:
        return f"Permission denied: cannot modify '{path}' ({self.why})"

    # reads delegate
    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        return self.inner.read(file_path, offset, limit)

    def ls(self, path: str = "/") -> LsResult:
        return self.inner.ls(path)

    def grep(self, pattern: str, path: str | None = None, glob: str | None = None, *,
             max_count: int | None = None) -> GrepResult:
        return self.inner.grep(pattern, path, glob, max_count=max_count)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        return self.inner.glob(pattern, path)

    def download_files(self, paths: list[str]) -> list[FileDownloadResponse]:
        return self.inner.download_files(paths)

    # mutations refuse
    def write(self, file_path: str, content: str) -> WriteResult:
        return WriteResult(error=self._msg(file_path))

    def edit(self, file_path: str, old_string: str, new_string: str, replace_all: bool = False) -> EditResult:  # noqa: FBT001, FBT002
        return EditResult(error=self._msg(file_path))

    def delete(self, file_path: str) -> DeleteResult:
        return DeleteResult(error=self._msg(file_path))

    def upload_files(self, files: list[tuple[str, bytes]]) -> list[FileUploadResponse]:
        return [FileUploadResponse(path=p, error="permission_denied") for p, _ in files]
