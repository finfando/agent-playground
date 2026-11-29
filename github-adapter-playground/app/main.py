"""Playground 2: stock ContextHubBackend + GitHub-backed client (Option A)."""
from deepagents.backends.context_hub import ContextHubBackend

from common.github_app import create_github_app

from .github_hub_client import GitHubHubClient

app = create_github_app(
    title="Deep Agents Playground · GitHub (adapter)",
    subtitle="ContextHubBackend → GitHubHubClient",
    make_backend=lambda gh: ContextHubBackend("-/memory", client=GitHubHubClient(gh)),
)
