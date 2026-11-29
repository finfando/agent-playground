"""Playground 1: local Context Hub server + stock ContextHubBackend."""
from __future__ import annotations

import os
from pathlib import Path

from deepagents.backends.context_hub import ContextHubBackend
from langsmith import Client

from common.server import create_app

from .hub import HubStore, build_router

HUB_URL = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
store = HubStore(Path(os.environ.get("HUB_DATA", Path(__file__).parent.parent / "data" / "hub.json")))


def make_memory(repo: str, mode: str | None = None):
    client = Client(api_url=HUB_URL, api_key="local-playground", auto_batch_tracing=False)
    return ContextHubBackend(f"-/{repo}", client=client)


def _files(repo: str) -> dict:
    r = store.repos.get(repo)
    return r["commits"][-1]["files"] if r and r["commits"] else {}


app = create_app(
    title="Deep Agents Playground · local Context Hub",
    subtitle="ContextHubBackend → local Hub server",
    make_memory=make_memory,
    has_agents_md=lambda repo: "AGENTS.md" in _files(repo),
    head=lambda repo, mode=None: (store.repos[repo]["commits"][-1]["hash"] if store.repos.get(repo, {}).get("commits") else None),
    routers=[build_router(store)],
    admin=True,
    ensure_repo=lambda repo: store.repos.get(repo) or store.create(repo),
)
