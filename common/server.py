"""Shared FastAPI app factory: /api/chat (SSE), /api/models, /api/config and the UI."""
from __future__ import annotations

import uuid
from collections.abc import Callable
from pathlib import Path

from deepagents.backends.protocol import BackendProtocol
from deepagents import FilesystemPermission
from fastapi import APIRouter, FastAPI, HTTPException
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from . import runner
from .modes import DEFAULT_MODE, Mode

STATIC = Path(__file__).parent / "static"


class ChatReq(BaseModel):
    repo: str
    prompt: str
    thread_id: str | None = None
    model: str = "demo"
    system_prompt: str | None = None
    mode: str | None = None


def create_app(
    *,
    title: str,
    subtitle: str,
    make_memory: Callable[[str, str | None], BackendProtocol],
    head: Callable[[str, str | None], str | None],
    routers: list[APIRouter],
    admin: bool,
    has_agents_md: Callable[[str], bool] | None = None,
    ensure_repo: Callable[[str], None] | None = None,
    mount: str = "/memories/",
    modes: dict[str, Mode] | None = None,
    branch_of: Callable[[str], str] | None = None,
    extra_config: dict | None = None,
) -> FastAPI:
    """`make_memory(repo, mode)` is called per run so each run sees edits made in the UI.
    With `modes`, the mount holds *skills* (loaded via Deep Agents' skills support) instead of memory."""
    app = FastAPI(title=title)
    for r in routers:
        app.include_router(r)

    @app.get("/api/models")
    def models():
        return runner.list_models()

    @app.get("/api/config")
    def config():
        out = {"title": title, "subtitle": subtitle, "admin": admin, "mount": mount, "modes": None, **(extra_config or {})}
        if modes:
            out["modes"] = [{"id": m.id, "label": m.label, "writable": m.writable,
                             "branch": branch_of(m.id) if branch_of else m.source} for m in modes.values()]
            out["default_mode"] = DEFAULT_MODE
        return out

    @app.post("/api/chat")
    async def chat(req: ChatReq):
        mode = None
        if modes:
            mode = req.mode or DEFAULT_MODE
            if mode not in modes:
                raise HTTPException(400, f"unknown mode {mode!r}; expected one of {list(modes)}")
        if ensure_repo:
            ensure_repo(req.repo)
        thread = req.thread_id or str(uuid.uuid4())
        kw: dict = {}
        if modes:
            m = modes[mode]
            kw = dict(skills=[mount], mode=mode)
            if not m.writable:  # tool-level guard; the backend is ALSO wrapped read-only
                kw["permissions"] = [FilesystemPermission(operations=["write"], paths=[mount + "**"], mode="deny")]
            system_prompt = req.system_prompt or m.prompt
        else:
            system_prompt = req.system_prompt
            if has_agents_md and has_agents_md(req.repo):
                kw["memory"] = [mount + "AGENTS.md"]
        graph = runner.build_agent(make_memory(req.repo, mode), req.model, req.prompt, system_prompt,
                                   mount=mount, **kw)

        async def stream():
            yield runner.sse({"type": "thread", "thread_id": thread})
            try:
                async for ev in runner.run(graph, req.prompt, thread, refresh_skills=bool(modes)):
                    yield runner.sse(ev)
            except Exception as e:  # surface to the UI instead of dropping the stream
                yield runner.sse({"type": "error", "text": f"{type(e).__name__}: {e}"})
            yield runner.sse({"type": "done", "head": head(req.repo, mode)})

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    return app
