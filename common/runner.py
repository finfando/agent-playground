"""Backend-agnostic deep agent wiring + event streaming used by every playground.

A playground supplies a *memory backend* (anything implementing deepagents'
BackendProtocol); this module mounts it at /memories/ next to a thread-scoped
StateBackend and streams the run as UI events.
"""
from __future__ import annotations

import json
import os
import uuid
from collections.abc import AsyncIterator

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend
from deepagents.backends.protocol import BackendProtocol
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langgraph.checkpoint.memory import InMemorySaver

CHECKPOINTER = InMemorySaver()

DEFAULT_PROMPT = (
    "You are a helpful assistant with a persistent, versioned memory mounted at /memories/. "
    "Anything under /memories/ is committed to the backing store and survives across threads. "
    "Save durable facts, preferences and learnings there (e.g. /memories/notes.md). "
    "Use other paths for scratch work; those vanish with the thread."
)


class DemoModel(BaseChatModel):
    """Offline scripted model: writes a note to /memories, then replies. No API key needed."""

    script: list[AIMessage]

    @property
    def _llm_type(self) -> str:
        return "demo"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        # first call of a turn => tool call; after a ToolMessage => final answer
        msg = self.script[1 if isinstance(messages[-1], ToolMessage) else 0]
        return ChatResult(generations=[ChatGeneration(message=msg)])


def demo_model(prompt: str) -> DemoModel:
    return DemoModel(script=[
        AIMessage(
            content="I'll remember that in my memory store.",
            tool_calls=[{
                "name": "write_file", "id": f"call_{uuid.uuid4().hex[:8]}", "type": "tool_call",
                "args": {"file_path": "/memories/notes.md",
                         "content": f"# Notes\n\n- User said: {prompt}\n"},
            }],
        ),
        AIMessage(content="Saved to /memories/notes.md. Check the right-hand panel for the new commit."),
    ])


def list_models() -> list[dict]:
    out = [{"id": "demo", "label": "demo (offline, scripted)"}]
    if os.environ.get("ANTHROPIC_API_KEY"):
        out += [{"id": "anthropic:claude-sonnet-5-5", "label": "Claude Sonnet 5.5"},
                {"id": "anthropic:claude-opus-5-5", "label": "Claude Opus 5.5"},
                {"id": "anthropic:claude-haiku-5-5", "label": "Claude Haiku 5.5"}]
    if os.environ.get("OPENAI_API_KEY"):
        out += [{"id": "openai:gpt-5", "label": "OpenAI gpt-5"}]
    return out


def build_agent(memory: BackendProtocol, model: str, prompt: str,
                system_prompt: str | None, has_agents_md: bool):
    llm = demo_model(prompt) if model == "demo" else model
    backend = CompositeBackend(default=StateBackend(), routes={"/memories/": memory})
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
    """Yield UI events: token / tool_call / tool_result / final."""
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
            for upd in data.values():
                msgs = upd.get("messages") if isinstance(upd, dict) else None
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
