"""App factory shared by the two GitHub playgrounds; they differ only in the memory backend."""
from __future__ import annotations

from collections.abc import Callable

from deepagents.backends.protocol import BackendProtocol

from .github_api import GitHub
from .github_ui import build_router, handle
from .server import create_app


def create_github_app(*, title: str, subtitle: str, make_backend: Callable[[GitHub], BackendProtocol],
                      gh: GitHub | None = None):
    gh = gh or GitHub.from_env()
    return create_app(
        title=title,
        subtitle=f"{subtitle} · {gh.repo}@{gh.branch}:{gh.prefix}",
        make_memory=lambda repo: make_backend(gh),
        has_agents_md=lambda repo: bool((h := gh.ref_sha()) and "AGENTS.md" in gh.tree(h)),
        head=lambda repo: gh.ref_sha(),
        routers=[build_router(gh)],
        admin=False,
    )
