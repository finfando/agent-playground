"""Playground 4: stock ContextHubBackend + PostgresHubClient over a SQL store (Postgres or SQLite).

    DATABASE_URL=postgresql+psycopg://user:pass@host:5432/dbname   (default: SQLite file in ./data)
    PG_REPO=skills                                                   (repo name inside the store)
"""
import os
from pathlib import Path

from deepagents.backends.context_hub import ContextHubBackend

from common.modes import DEFAULT_MODE, MODES
from common.readonly import ReadOnlyBackend
from common.server import create_app

from .pg_hub_client import PostgresHubClient
from .pg_ui import build_router, ref_for
from .pgstore import PgStore

URL = os.environ.get("DATABASE_URL") or f"sqlite:///{Path(__file__).parent.parent / 'data' / 'skills.db'}"
REPO = os.environ.get("PG_REPO", "skills")
store = PgStore(URL)
store.ensure_repo(REPO)


def make_memory(repo: str, mode: str | None):
    ref, writable = ref_for(mode)
    backend = ContextHubBackend(f"-/{REPO}", client=PostgresHubClient(store, ref))
    return backend if writable else ReadOnlyBackend(backend, f"'{mode}' mode is read-only")


app = create_app(
    title="Deep Agents Playground · Postgres hub",
    subtitle=f"ContextHubBackend → PostgresHubClient · {store.engine.dialect.name}:{REPO}",
    make_memory=make_memory,
    head=lambda repo, mode: store.head(REPO, ref_for(mode)[0]),
    routers=[build_router(store, REPO)],
    admin=False,
    mount="/skills/",
    modes=MODES,
    branch_of=lambda mode: ref_for(mode)[0],
    extra_config={"publish": True},
)
