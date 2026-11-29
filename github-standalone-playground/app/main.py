"""Playground 3: standalone GitHubBackend (Option B), no LangSmith client involved."""
from common.github_app import create_github_app

from .github_backend import GitHubBackend

app = create_github_app(
    title="Deep Agents Playground · GitHub (standalone)",
    subtitle="GitHubBackend (Contents API)",
    make_backend=lambda gh: GitHubBackend(gh),
)
