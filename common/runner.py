"""Backend-agnostic deep agent wiring + event streaming used by every playground.

A playground supplies a *memory backend* (anything implementing deepagents'
BackendProtocol); this module mounts it at /memories/ next to a thread-scoped
StateBackend and streams the run as UI events.
"""
from __future__ import annotations

import json
import os
import re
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
    """Offline scripted model (no API key): one tool call, then a final answer.
    `{tool_result}` in `final` is replaced by the tool's output. Records the system prompt it was given."""

    tool_call: dict
    first_text: str = "On it."
    final: str = "Done."
    seen_system: list[str] = []

    @property
    def _llm_type(self) -> str:
        return "demo"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        if messages and getattr(messages[0], "type", "") == "system":
            self.seen_system.append(_text(messages[0].content))
        last = messages[-1]
        if isinstance(last, ToolMessage):
            msg = AIMessage(content=self.final.replace("{tool_result}", _text(last.content)[:400]))
        else:
            call = {**self.tool_call, "id": f"call_{uuid.uuid4().hex[:8]}", "type": "tool_call"}
            msg = AIMessage(content=self.first_text, tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=msg)])


def demo_model(prompt: str, mode: str | None = None) -> DemoModel:
    if mode is None:  # memory playground
        return DemoModel(
            first_text="I'll remember that in my memory store.",
            tool_call={"name": "write_file", "args": {
                "file_path": "/memories/notes.md", "content": f"# Notes\n\n- User said: {prompt}\n"}},
            final="Saved to /memories/notes.md. Check the right-hand panel for the new commit.")
    if mode == "editor":
        slug = re.sub(r"[^a-z0-9]+", "-", prompt.lower()).strip("-")[:30].strip("-") or "demo"
        name = f"demo-{slug}"
        desc = re.sub(r"\s+", " ", prompt).replace(":", " -")[:80]
        return DemoModel(
            first_text=f"I'll create a skill called {name} on the testing branch.",
            tool_call={"name": "write_file", "args": {
                "file_path": f"/skills/{name}/SKILL.md",
                "content": f"---\nname: {name}\ndescription: Demo skill: {desc}\n---\n\n# {name}\n\n{prompt}\n"}},
            final=f"Created /skills/{name}/SKILL.md. Switch to Testing mode to try it.")
    return DemoModel(  # default / testing: read-only
        first_text=f"Let me look at the skills available in {mode} mode.",
        tool_call={"name": "ls", "args": {"path": "/skills/"}},
        final=f"Skills visible in {mode} mode: {{tool_result}}")


def list_models() -> list[dict]:
    out = [{"id": "demo", "label": "demo (offline, scripted)"}]
    if os.environ.get("ANTHROPIC_API_KEY"):
        out += [{"id": "anthropic:claude-sonnet-5-5", "label": "Claude Sonnet 5.5"},
                {"id": "anthropic:claude-opus-5-5", "label": "Claude Opus 5.5"},
                {"id": "anthropic:claude-haiku-5-5", "label": "Claude Haiku 5.5"}]
    if os.environ.get("OPENAI_API_KEY"):
        out += [{"id": "openai:gpt-5", "label": "OpenAI gpt-5"}]
    return out


def build_agent(backend: BackendProtocol, model, prompt: str, system_prompt: str | None = None, *,
                mount: str = "/memories/", memory: list[str] | None = None, skills: list[str] | None = None,
                permissions: list | None = None, mode: str | None = None):
    """Mount `backend` at `mount` beside a thread-scoped StateBackend. `model` is "demo", a provider
    string like "anthropic:claude-sonnet-5-5", or a ready chat model."""
    llm = demo_model(prompt, mode) if model == "demo" else model
    composite = CompositeBackend(default=StateBackend(), routes={mount: backend})
    return create_deep_agent(
        model=llm,
        system_prompt=system_prompt or DEFAULT_PROMPT,
        backend=composite,
        memory=memory,
        skills=skills,
        permissions=permissions,
        checkpointer=CHECKPOINTER,
    )


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


async def run(agent, prompt: str, thread_id: str, refresh_skills: bool = False) -> AsyncIterator[dict]:
    """Yield UI events: token / tool_call / tool_result / final.

    Deep Agents caches the skills list per thread; `refresh_skills` clears it each turn so skills
    created or edited since the last turn (e.g. by the agent itself in editor mode) are re-listed."""
    cfg = {"configurable": {"thread_id": thread_id}, "recursion_limit": 100}
    seen_calls: set[str] = set()
    inp: dict = {"messages": [{"role": "user", "content": prompt}]}
    if refresh_skills:
        inp["skills_metadata"] = None
    async for mode, data in agent.astream(inp, cfg, stream_mode=["messages", "updates"]):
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
