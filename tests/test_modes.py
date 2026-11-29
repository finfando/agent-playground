"""default / editor / testing modes + skills, end to end against the fake GitHub."""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from deepagents import FilesystemPermission
from deepagents.backends.context_hub import ContextHubBackend
from fastapi.testclient import TestClient
from langchain_core.messages import ToolMessage

from common import runner
from common.github_api import GitHub
from common.github_app import create_github_app
from common.readonly import ReadOnlyBackend
from tests.fake_github import Server
from tests.test_backends import BACKENDS, GitHubBackend, GitHubHubClient  # noqa: F401

TESTING = "agent/skills-testing"
SKILL = "---\nname: greeter\ndescription: Greets people politely. Use when asked to say hello.\n---\n\n# Greeter\nSay hello.\n"


@pytest.fixture(params=list(BACKENDS))
def stack(request, ):
    with Server() as fake:
        gh = GitHub("o/r", token="t", branch=TESTING, prefix="skills/", api_url=fake.url)
        # a skill already PUBLISHED on main (as if merged earlier)
        gh.for_branch("main").contents_put("greeter/SKILL.md", SKILL, "[user] publish greeter")
        make = {"adapter": lambda g: ContextHubBackend("-/s", client=GitHubHubClient(g)),
                "standalone": lambda g: GitHubBackend(g)}[request.param]
        app = create_github_app(title="t", subtitle="s", make_backend=make, gh=gh)
        yield fake, gh, TestClient(app), make


def chat(client, mode, prompt="make a thing"):
    r = client.post("/api/chat", json={"repo": "r", "prompt": prompt, "model": "demo", "mode": mode})
    assert r.status_code == 200, r.text
    return [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]


def results(events):
    return [e["text"] for e in events if e["type"] == "tool_result"]


def test_config_lists_modes_and_branches(stack):
    fake, gh, c, _ = stack
    cfg = c.get("/api/config").json()
    by = {m["id"]: m for m in cfg["modes"]}
    assert cfg["default_mode"] == "default" and cfg["mount"] == "/skills/"
    assert (by["default"]["branch"], by["default"]["writable"]) == ("main", False)
    assert (by["editor"]["branch"], by["editor"]["writable"]) == (TESTING, True)
    assert (by["testing"]["branch"], by["testing"]["writable"]) == (TESTING, False)


def test_default_mode_reads_main_and_never_creates_the_testing_branch(stack):
    fake, gh, c, _ = stack
    ev = chat(c, "default")
    assert "greeter" in results(ev)[0]
    assert TESTING not in fake.gh.refs


def test_editor_writes_testing_branch_only(stack):
    fake, gh, c, _ = stack
    main_before = fake.gh.refs["main"]
    ev = chat(c, "editor", "summarize meetings")
    assert not [e for e in ev if e["type"] == "error"]
    assert "Updated file" in results(ev)[0]
    assert fake.gh.refs["main"] == main_before                       # main untouched
    flat = fake.gh.flat(fake.gh.refs[TESTING])
    new = [p for p in flat if p.startswith("skills/demo-")]
    assert new == ["skills/demo-summarize-meetings/SKILL.md"]
    assert "skills/greeter/SKILL.md" in flat                          # branched from main, keeps published skills


def test_testing_mode_sees_testing_branch_default_does_not(stack):
    fake, gh, c, _ = stack
    chat(c, "editor", "summarize meetings")
    assert "demo-summarize-meetings" in results(chat(c, "testing"))[0]
    assert "demo-summarize-meetings" not in results(chat(c, "default"))[0]   # unpublished => invisible on main


def test_unknown_mode_rejected(stack):
    assert stack[2].post("/api/chat", json={"repo": "r", "prompt": "x", "mode": "root"}).status_code == 400


def _write_attempt_model():
    return runner.DemoModel(tool_call={"name": "write_file", "args": {
        "file_path": "/skills/evil/SKILL.md", "content": "---\nname: evil\ndescription: x\n---\n"}}, final="done")


def _invoke(backend, model, permissions=None):
    agent = runner.build_agent(backend, model, "x", "sys", mount="/skills/", skills=["/skills/"], permissions=permissions)
    out = agent.invoke({"messages": [{"role": "user", "content": "go"}]}, {"configurable": {"thread_id": uuid.uuid4().hex}})
    return [m.content for m in out["messages"] if isinstance(m, ToolMessage)]


def test_read_only_layer_1_permissions_block_the_write_tool(stack):
    fake, gh, c, make = stack
    deny = [FilesystemPermission(operations=["write"], paths=["/skills/**"], mode="deny")]
    out = _invoke(make(gh), _write_attempt_model(), deny)          # backend itself is WRITABLE here
    assert any("permission" in o.lower() or "denied" in o.lower() for o in out), out
    assert TESTING not in fake.gh.refs


def test_read_only_layer_2_backend_guard_blocks_even_without_permissions(stack):
    fake, gh, c, make = stack
    out = _invoke(ReadOnlyBackend(make(gh)), _write_attempt_model(), None)   # no permission rules
    assert any("denied" in o.lower() for o in out), out
    assert TESTING not in fake.gh.refs


def test_skills_are_advertised_in_the_system_prompt_from_the_right_branch(stack):
    fake, gh, c, make = stack
    m = runner.DemoModel(tool_call={"name": "ls", "args": {"path": "/skills/"}}, final="ok")
    _invoke(ReadOnlyBackend(make(gh.for_branch("main"))), m)
    prompt = m.seen_system[0]
    assert "greeter" in prompt and "Greets people politely" in prompt


def test_ui_routes_enforce_modes(stack):
    fake, gh, c, _ = stack
    t = c.get("/hub/repos/r/tree?mode=default").json()
    assert "greeter/SKILL.md" in t["files"]
    r = c.put("/hub/repos/r/file?mode=default", json={"path": "x/SKILL.md", "content": "x"})
    assert r.status_code == 403 and "read-only" in r.json()["detail"]
    assert c.put("/hub/repos/r/file?mode=testing", json={"path": "x/SKILL.md", "content": "x"}).status_code == 403
    assert c.delete("/hub/repos/r/file?mode=default&path=greeter/SKILL.md").status_code == 403
    ok = c.put("/hub/repos/r/file?mode=editor", json={"path": "x/SKILL.md", "content": "hi"})
    assert ok.status_code == 200
    assert "x/SKILL.md" in c.get("/hub/repos/r/tree?mode=testing").json()["files"]
    assert "x/SKILL.md" not in c.get("/hub/repos/r/tree?mode=default").json()["files"]
    log = c.get("/hub/repos/r/commits?mode=editor").json()
    assert log[0]["author"] == "user"


def test_skill_created_mid_thread_is_listed_on_the_next_turn(stack):
    """Skills are cached per thread by Deep Agents; refresh_skills must re-list them each turn."""
    fake, gh, c, make = stack
    model = runner.DemoModel(tool_call={"name": "write_file", "args": {
        "file_path": "/skills/fresh-skill/SKILL.md",
        "content": "---\nname: fresh-skill\ndescription: Brand new skill.\n---\nbody\n"}}, final="made it")
    agent = runner.build_agent(make(gh), model, "x", "sys", mount="/skills/", skills=["/skills/"])

    async def turn(text, refresh):
        return [e async for e in runner.run(agent, text, "one-thread", refresh_skills=refresh)]

    asyncio.run(turn("create it", True))                  # turn 1 creates fresh-skill
    asyncio.run(turn("use it", True))                     # turn 2, same thread
    last_prompt = model.seen_system[-1]
    assert "fresh-skill" in last_prompt and "Brand new skill." in last_prompt

    # and prove the refresh is what makes the difference
    model2 = runner.DemoModel(tool_call={"name": "ls", "args": {"path": "/skills/"}}, final="ok")
    agent2 = runner.build_agent(make(gh), model2, "x", "sys", mount="/skills/", skills=["/skills/"])
    asyncio.run(_stale(agent2, gh, make))
    assert "late-skill" not in model2.seen_system[-1]


async def _stale(agent2, gh, make):
    async def turn(refresh):
        return [e async for e in runner.run(agent2, "go", "stale-thread", refresh_skills=refresh)]
    await turn(False)                                      # loads skills into the thread cache
    make(gh).write("/late-skill/SKILL.md", "---\nname: late-skill\ndescription: Late.\n---\n")
    await turn(False)                                      # without refresh: stale list
