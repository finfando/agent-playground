"""App factory shared by the two GitHub skills playgrounds; they differ only in the storage backend."""
from __future__ import annotations

from collections.abc import Callable

from deepagents.backends.protocol import BackendProtocol

from .github_api import GitHub, GitHubError
from .github_ui import build_router
from .modes import DEFAULT_MODE, MODES
from .readonly import ReadOnlyBackend
from .server import create_app

MOUNT = "/skills/"


def create_github_app(*, title: str, subtitle: str, make_backend: Callable[[GitHub], BackendProtocol],
                      gh: GitHub | None = None):
    base = gh or GitHub.from_env()

    def branch_of(mode: str) -> str:
        if MODES[mode].source == "main":
            try:
                return base.resolved_main()
            except GitHubError:  # API unreachable at config time: don't take the whole UI down
                return "main"
        return base.branch

    def gh_for(mode: str | None) -> tuple[GitHub, bool]:
        m = MODES[mode or DEFAULT_MODE]
        return base.for_branch(branch_of(m.id)), m.writable

    def make_memory(repo: str, mode: str | None) -> BackendProtocol:
        g, writable = gh_for(mode)
        backend = make_backend(g)
        return backend if writable else ReadOnlyBackend(backend, f"'{mode}' mode is read-only")

    return create_app(
        title=title,
        subtitle=f"{subtitle} · {base.repo}:{base.prefix}",
        make_memory=make_memory,
        head=lambda repo, mode: gh_for(mode)[0].ref_sha(),
        routers=[build_router(base, gh_for)],
        admin=False,
        mount=MOUNT,
        modes=MODES,
        branch_of=branch_of,
    )
