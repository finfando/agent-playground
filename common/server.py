"""Shared FastAPI app factory: /api/chat (SSE), /api/models, /api/config and the UI."""
from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path

from deepagents.backends.protocol import BackendProtocol
from fastapi import APIRouter, FastAPI
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from . import runner

STATIC = Path(__file__).parent / "static"


class ChatReq(BaseModel):
    repo: str
    prompt: str
    thread_id: str | None = None
    model: str = "demo"
    system_prompt: str | None = None


def create_app(
    *,
    title: str,
    subtitle: str,
    make_memory: Callable[[str], BackendProtocol],
    has_agents_md: Callable[[str], bool],
    head: Callable[[str], str | None],
    routers: list[APIRouter],
    admin: bool,
    ensure_repo: Callable[[str], None] | None = None,
) -> FastAPI:
    """`make_memory(repo)` is called per run so each run sees edits made in the UI."""
    app = FastAPI(title=title)
    for r in routers:
        app.include_router(r)

    @app.get("/api/models")
    def models():
        return runner.list_models()

    @app.get("/api/config")
    def config():
        return {"title": title, "subtitle": subtitle, "admin": admin}

    @app.post("/api/chat")
    async def chat(req: ChatReq):
        if ensure_repo:
            ensure_repo(req.repo)
        thread = req.thread_id or str(uuid.uuid4())
        graph = runner.build_agent(make_memory(req.repo), req.model, req.prompt,
                                   req.system_prompt, has_agents_md(req.repo))

        async def stream():
            yield runner.sse({"type": "thread", "thread_id": thread})
            try:
                async for ev in runner.run(graph, req.prompt, thread):
                    yield runner.sse(ev)
            except Exception as e:  # surface to the UI instead of dropping the stream
                yield runner.sse({"type": "error", "text": f"{type(e).__name__}: {e}"})
            yield runner.sse({"type": "done", "head": head(req.repo)})

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    return app
