"""Deep agent wiring: StateBackend scratch space + Context Hub mounted at /memories/."""
from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend
from deepagents.backends.context_hub import ContextHubBackend
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langsmith import Client

HUB_URL = os.environ.get("HUB_URL", "http://127.0.0.1:8000")
CHECKPOINTER = InMemorySaver()

DEFAULT_PROMPT = (
    "You are a helpful assistant with a persistent, versioned memory mounted at /memories/. "
    "Anything under /memories/ is committed to Context Hub and survives across threads. "
    "Save durable facts, preferences and learnings there (e.g. /memories/notes.md). "
    "Use other paths for scratch work; those vanish with the thread."
)


def hub_client() -> Client:
    return Client(api_url=HUB_URL, api_key="local-playground", auto_batch_tracing=False)


class DemoModel(BaseChatModel):
    """Offline scripted model: writes a note to /memories, then replies. No API key needed."""

    script: list[AIMessage]
    step: int = 0

    @property
    def _llm_type(self) -> str:
        return "demo"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        # first call of a turn => tool call; after a ToolMessage => final answer
        last_is_tool = isinstance(messages[-1], ToolMessage)
        msg = self.script[1 if last_is_tool else 0]
        return ChatResult(generations=[ChatGeneration(message=msg)])


def demo_model(prompt: str):
    return DemoModel(script=[
        AIMessage(
            content="I'll remember that in my hub-backed memory.",
            tool_calls=[{
                "name": "write_file", "id": f"call_{uuid.uuid4().hex[:8]}", "type": "tool_call",
                "args": {"file_path": "/memories/notes.md",
                         "content": f"# Notes\n\n- User said: {prompt}\n"},
            }],
        ),
        AIMessage(content="Saved to /memories/notes.md. Check the Hub panel for the new commit."),
    ])


def build_agent(repo: str, model: str, prompt: str, system_prompt: str | None, has_agents_md: bool):
    llm = demo_model(prompt) if model == "demo" else model
    backend = CompositeBackend(
        default=StateBackend(),
        routes={"/memories/": ContextHubBackend(f"-/{repo}", client=hub_client())},
    )
    return create_deep_agent(
        model=llm,
        system_prompt=system_prompt or DEFAULT_PROMPT,
        backend=backend,
        memory=["/memories/AGENTS.md"] if has_agents_md else None,
        checkpointer=CHECKPOINTER,
    )


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


async def run(agent, prompt: str, thread_id: str) -> AsyncIterator[dict]:
    """Yield UI events: token / tool_call / tool_result / error."""
    cfg = {"configurable": {"thread_id": thread_id}, "recursion_limit": 100}
    seen_calls: set[str] = set()
    async for mode, data in agent.astream(
        {"messages": [{"role": "user", "content": prompt}]}, cfg, stream_mode=["messages", "updates"]
    ):
        if mode == "messages":
            chunk, meta = data
            if isinstance(chunk, AIMessageChunk) and meta.get("langgraph_node") == "model":
                t = _text(chunk.content)
                if t:
                    yield {"type": "token", "text": t}
        else:  # updates
            for _node, upd in data.items():
                if not isinstance(upd, dict):
                    continue
                msgs = upd.get("messages")
                if not isinstance(msgs, list):
                    continue
                for m in msgs:
                    if isinstance(m, AIMessage):
                        for tc in m.tool_calls:
                            if tc["id"] not in seen_calls:
                                seen_calls.add(tc["id"])
                                yield {"type": "tool_call", "id": tc["id"], "name": tc["name"], "args": tc["args"]}
                        if not m.tool_calls and _text(m.content):
                            yield {"type": "final", "text": _text(m.content)}
                    elif isinstance(m, ToolMessage):
                        yield {"type": "tool_result", "id": m.tool_call_id, "name": m.name,
                               "text": _text(m.content)[:4000]}


def sse(ev: dict) -> str:
    return f"data: {json.dumps(ev)}\n\n"
