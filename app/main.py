from __future__ import annotations

import os
import uuid
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

from . import agent as ag
from .hub import HubStore, build_router

ROOT = Path(__file__).parent
store = HubStore(Path(os.environ.get("HUB_DATA", ROOT.parent / "data" / "hub.json")))
app = FastAPI(title="Deep Agents Playground + local Context Hub")
app.include_router(build_router(store))


class ChatReq(BaseModel):
    repo: str
    prompt: str
    thread_id: str | None = None
    model: str = "demo"
    system_prompt: str | None = None


@app.get("/api/models")
def models():
    out = [{"id": "demo", "label": "demo (offline, scripted)"}]
    if os.environ.get("ANTHROPIC_API_KEY"):
        out += [{"id": "anthropic:claude-sonnet-5-5", "label": "Claude Sonnet 5.5"},
                {"id": "anthropic:claude-opus-5-5", "label": "Claude Opus 5.5"},
                {"id": "anthropic:claude-haiku-5-5", "label": "Claude Haiku 5.5"}]
    if os.environ.get("OPENAI_API_KEY"):
        out += [{"id": "openai:gpt-5", "label": "OpenAI gpt-5"}]
    return out


@app.post("/api/chat")
async def chat(req: ChatReq):
    repo = store.repos.get(req.repo)
    if repo is None:
        store.create(req.repo)
        repo = store.repos[req.repo]
    head = repo["commits"][-1]["files"] if repo["commits"] else {}
    thread = req.thread_id or str(uuid.uuid4())
    # fresh backend per run => sees edits made in the UI between turns
    graph = ag.build_agent(req.repo, req.model, req.prompt, req.system_prompt, "AGENTS.md" in head)

    async def stream():
        yield ag.sse({"type": "thread", "thread_id": thread})
        try:
            async for ev in ag.run(graph, req.prompt, thread):
                yield ag.sse(ev)
        except Exception as e:  # surface to UI instead of dropping the stream
            yield ag.sse({"type": "error", "text": f"{type(e).__name__}: {e}"})
        yield ag.sse({"type": "done", "head": store.repos[req.repo]["commits"][-1]["hash"]
                      if store.repos[req.repo]["commits"] else None})

    return StreamingResponse(stream(), media_type="text/event-stream")


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")
