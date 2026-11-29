"""postgres-playground: PgStore + PostgresHubClient + stock ContextHubBackend, on SQLite and real Postgres.

Set TEST_PG_URL (e.g. postgresql+psycopg://postgres@127.0.0.1:5433/skills_test) to include Postgres.
"""
from __future__ import annotations

import concurrent.futures as cf
import importlib
import importlib.util
import json
import os
import pathlib
import sys
import threading

import pytest
from deepagents.backends.context_hub import ContextHubBackend
from fastapi.testclient import TestClient
from langsmith.utils import LangSmithConflictError

from common import runner
from common.readonly import ReadOnlyBackend
from tests.test_modes import SKILL, _invoke, _write_attempt_model

PG_DIR = pathlib.Path(__file__).parent.parent / "postgres-playground"
URLS = [pytest.param("sqlite", id="sqlite")]
if os.environ.get("TEST_PG_URL"):
    URLS.append(pytest.param(os.environ["TEST_PG_URL"], id="postgres"))


def load_pg_app(url: str):
    """Import postgres-playground/app as package `pgapp` with DATABASE_URL set (module-level store)."""
    for m in [m for m in sys.modules if m == "pgapp" or m.startswith("pgapp.")]:
        del sys.modules[m]
    os.environ["DATABASE_URL"] = url
    spec = importlib.util.spec_from_file_location("pgapp", PG_DIR / "app" / "__init__.py",
                                                  submodule_search_locations=[str(PG_DIR / "app")])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules["pgapp"] = pkg
    spec.loader.exec_module(pkg)
    return importlib.import_module("pgapp.main"), importlib.import_module("pgapp.pgstore"), \
        importlib.import_module("pgapp.pg_hub_client")


@pytest.fixture(params=URLS)
def pg(request, tmp_path):
    url = f"sqlite:///{tmp_path}/t.db" if request.param == "sqlite" else request.param
    main, pgstore, client_mod = load_pg_app(url)
    pgstore.md.drop_all(main.store.engine)       # clean slate (also for shared Postgres)
    pgstore.md.create_all(main.store.engine)
    main.store.ensure_repo(main.REPO)
    yield main, pgstore, client_mod
    main.store.engine.dispose()


def backend(pg, ref):
    main, _, client_mod = pg
    return ContextHubBackend(f"-/{main.REPO}", client=client_mod.PostgresHubClient(main.store, ref))


# ---------------- backend contract ----------------
def test_contract_write_read_ls_grep_glob_edit_delete_upload(pg):
    b = backend(pg, "testing")
    assert b.write("/notes.md", "hello\nworld\n").error is None
    assert b.write("/a/SKILL.md", "# skill\nfoo\n").error is None
    assert b.read("/notes.md").file_data["content"] == "hello\nworld\n"
    assert b.read("/nope.md").error
    assert {e["path"]: e["is_dir"] for e in b.ls("/").entries} == {"/notes.md": False, "/a": True}
    assert [(m["path"], m["line"]) for m in b.grep("foo").matches] == [("/a/SKILL.md", 2)]
    assert {m["path"] for m in b.glob("*.md").matches} == {"/notes.md", "/a/SKILL.md"}
    e = b.edit("/notes.md", "world", "there")
    assert e.error is None and e.occurrences == 1
    assert b.edit("/notes.md", "zzz", "y").error and b.edit("/missing.md", "a", "b").error
    assert b.delete("/a").error is None and [x["path"] for x in b.ls("/").entries] == ["/notes.md"]
    res = b.upload_files([("/u.txt", b"abc"), ("/bad.bin", b"\xff\xfe")])
    assert res[0].error is None and res[1].error
    d = b.download_files(["/u.txt", "/none"])
    assert d[0].content == b"abc" and d[1].error
    # fresh backend (no cache) sees the same committed state
    assert backend(pg, "testing").read("/notes.md").file_data["content"] == "hello\nthere\n"


def test_batched_upload_is_one_atomic_commit(pg):
    main, *_ = pg
    b = backend(pg, "testing")
    b.upload_files([("/1.md", b"1"), ("/2.md", b"2"), ("/3.md", b"3")])
    log = main.store.log(main.REPO, "testing")
    assert len(log) == 1 and set(main.store.snapshot(log[0]["hash"])) == {"1.md", "2.md", "3.md"}


# ---------------- optimistic concurrency ----------------
def test_stale_parent_is_rejected_and_leaves_no_partial_state(pg):
    main, pgstore, _ = pg
    s = main.store
    h1 = s.commit_changes(main.REPO, "testing", {"a": "1"}, "[agent] a")
    h2 = s.commit_changes(main.REPO, "testing", {"b": "2"}, "[agent] b", parent=h1[:8])   # abbreviated parent ok
    n_commits = len(s.log(main.REPO, "testing"))
    with pytest.raises(pgstore.Conflict):
        s.commit_changes(main.REPO, "testing", {"c": "NEVER-STORED-BLOB"}, "[agent] stale", parent=h1)
    assert len(s.log(main.REPO, "testing")) == n_commits and s.head(main.REPO, "testing") == h2
    with s.engine.connect() as c:   # rolled back entirely: not even the orphan blob remains
        import sqlalchemy as sa
        assert c.execute(sa.select(pgstore.blobs.c.hash).where(pgstore.blobs.c.content == "NEVER-STORED-BLOB")).first() is None


def test_real_race_exactly_one_writer_wins(pg):
    """8 threads commit on the same parent at once; the CAS must let exactly one through."""
    main, pgstore, _ = pg
    s = main.store
    base = s.commit_changes(main.REPO, "testing", {"seed": "x"}, "[agent] seed")
    gate = threading.Barrier(8)

    def attempt(i):
        gate.wait()
        try:
            return s.commit_changes(main.REPO, "testing", {f"f{i}": str(i)}, f"[agent] {i}", parent=base)
        except pgstore.Conflict:
            return None

    with cf.ThreadPoolExecutor(8) as ex:
        out = list(ex.map(attempt, range(8)))
    assert sum(o is not None for o in out) == 1, out
    assert len(s.log(main.REPO, "testing")) == 2                       # seed + the single winner


def test_unconditional_concurrent_writers_never_lose_a_commit_or_fork_history(pg):
    """No parent given => writers may all succeed (if serialized) or lose a CAS (-> Conflict). Either way
    every success must be in the history exactly once and history must stay one line (no shared parents),
    including while the branch itself is being created."""
    main, pgstore, _ = pg
    s = main.store
    gate = threading.Barrier(6)

    def write(i):
        gate.wait()
        try:
            return s.commit_changes(main.REPO, "testing", {f"f{i}": "x"}, f"[agent] {i}")
        except pgstore.Conflict:
            return None

    with cf.ThreadPoolExecutor(6) as ex:
        won = [o for o in ex.map(write, range(6)) if o]
    log = s.log(main.REPO, "testing")
    assert won and {c["hash"] for c in log} == set(won)                 # nothing lost, nothing phantom
    parents = [c["parent"] for c in log]
    assert len(parents) == len(set(parents))                            # linear: no two commits share a parent


def test_backend_conflict_path_really_runs_and_both_writes_survive(pg):
    main, _, client_mod = pg
    client = client_mod.PostgresHubClient(main.store, "testing")
    seen, orig = [], client.push_agent

    def spy(*a, **kw):
        try:
            return orig(*a, **kw)
        except LangSmithConflictError:
            seen.append(1)
            raise
    client.push_agent = spy
    a = ContextHubBackend(f"-/{main.REPO}", client=client)
    a.write("/a.md", "a")
    backend(pg, "testing").write("/b.md", "b")             # moves head behind a's back
    assert a.write("/c.md", "c").error is None and seen
    assert {e["path"] for e in backend(pg, "testing").ls("/").entries} == {"/a.md", "/b.md", "/c.md"}


# ---------------- branches / publish ----------------
def test_testing_forks_from_main_and_main_is_never_touched_by_editing(pg):
    main, pgstore, _ = pg
    s = main.store
    m1 = s.commit_changes(main.REPO, "main", {"greeter/SKILL.md": SKILL}, "[user] publish")
    backend(pg, "testing").write("/new/SKILL.md", "x")
    assert s.head(main.REPO, "main") == m1
    assert set(s.snapshot(s.head(main.REPO, "testing"))) == {"greeter/SKILL.md", "new/SKILL.md"}


def test_publish_fast_forwards_main_and_refuses_when_main_moved(pg):
    main, pgstore, _ = pg
    s = main.store
    with pytest.raises(pgstore.NotFound):
        s.publish(main.REPO)                                # nothing on testing yet
    backend(pg, "testing").write("/a/SKILL.md", "1")
    t1 = s.publish(main.REPO)
    assert s.head(main.REPO, "main") == t1
    s.commit_changes(main.REPO, "main", {"hotfix": "h"}, "[user] hotfix on main")     # main diverges
    backend(pg, "testing").write("/b/SKILL.md", "2")
    with pytest.raises(pgstore.Conflict):
        s.publish(main.REPO)


# ---------------- modes end to end through the app ----------------
def chat(client, mode, prompt="make a thing"):
    r = client.post("/api/chat", json={"repo": "skills", "prompt": prompt, "model": "demo", "mode": mode})
    assert r.status_code == 200, r.text
    return [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: ")]


def results(ev):
    return [e["text"] for e in ev if e["type"] == "tool_result"]


def test_three_modes_and_publish_through_the_app(pg):
    main, *_ = pg
    s, c = main.store, TestClient(main.app)
    s.commit_changes(main.REPO, "main", {"greeter/SKILL.md": SKILL}, "[user] publish greeter")

    cfg = c.get("/api/config").json()
    assert cfg["publish"] and cfg["mount"] == "/skills/"
    assert {m["id"]: m["branch"] for m in cfg["modes"]} == {"default": "main", "editor": "testing", "testing": "testing"}

    assert "greeter" in results(chat(c, "default"))[0]
    assert s.head(main.REPO, "testing") is None                                  # reading never creates the branch
    ev = chat(c, "editor", "summarize meetings")
    assert not [e for e in ev if e["type"] == "error"] and "Updated file" in results(ev)[0]
    assert "demo-summarize-meetings" in results(chat(c, "testing"))[0]
    assert "demo-summarize-meetings" not in results(chat(c, "default"))[0]       # unpublished => invisible on main

    assert c.post("/hub/repos/skills/publish?mode=default").status_code == 403   # only the editor can publish
    assert c.post("/hub/repos/skills/publish?mode=editor").status_code == 200
    assert "demo-summarize-meetings" in results(chat(c, "default"))[0]           # now visible to default agents


def test_ui_routes_enforce_modes_diff_and_restore(pg):
    main, *_ = pg
    c = TestClient(main.app)
    main.store.commit_changes(main.REPO, "main", {"greeter/SKILL.md": SKILL}, "[user] publish")
    r = c.put("/hub/repos/skills/file?mode=default", json={"path": "x/SKILL.md", "content": "x"})
    assert r.status_code == 403 and "read-only" in r.json()["detail"]
    assert c.put("/hub/repos/skills/file?mode=testing", json={"path": "x", "content": "x"}).status_code == 403
    assert c.delete("/hub/repos/skills/file?mode=default&path=greeter/SKILL.md").status_code == 403
    assert c.put("/hub/repos/skills/file?mode=editor", json={"path": "x/SKILL.md", "content": "v1\n"}).status_code == 200
    assert c.put("/hub/repos/skills/file?mode=editor", json={"path": "x/SKILL.md", "content": "v2\n"}).status_code == 200
    log = c.get("/hub/repos/skills/commits?mode=editor").json()
    assert [x["author"] for x in log[:2]] == ["user", "user"]
    d = c.get(f"/hub/repos/skills/diff?mode=editor&b={log[0]['hash']}").json()["diff"]
    assert "-v1" in d and "+v2" in d
    first = log[1]["hash"]                                                         # x/SKILL.md == v1 here
    assert c.post("/hub/repos/skills/restore?mode=editor", json={"hash": first}).status_code == 200
    assert c.get("/hub/repos/skills/tree?mode=editor").json()["files"]["x/SKILL.md"] == "v1\n"
    assert c.delete("/hub/repos/skills/file?mode=editor&path=x/SKILL.md").status_code == 200
    assert "x/SKILL.md" not in c.get("/hub/repos/skills/tree?mode=editor").json()["files"]
    assert "x/SKILL.md" not in c.get("/hub/repos/skills/tree?mode=default").json()["files"]


def test_read_only_both_layers_and_skills_in_prompt(pg):
    from deepagents import FilesystemPermission
    main, *_ = pg
    main.store.commit_changes(main.REPO, "main", {"greeter/SKILL.md": SKILL}, "[user] publish")
    deny = [FilesystemPermission(operations=["write"], paths=["/skills/**"], mode="deny")]
    out = _invoke(backend(pg, "testing"), _write_attempt_model(), deny)             # layer 1 (backend writable)
    assert any("denied" in o.lower() or "permission" in o.lower() for o in out)
    out = _invoke(ReadOnlyBackend(backend(pg, "testing")), _write_attempt_model(), None)   # layer 2 (no rules)
    assert any("denied" in o.lower() for o in out)
    assert main.store.head(main.REPO, "testing") is None                            # nothing was written
    m = runner.DemoModel(tool_call={"name": "ls", "args": {"path": "/skills/"}}, final="ok")
    _invoke(ReadOnlyBackend(backend(pg, "main")), m)
    assert "greeter" in m.seen_system[0] and "Greets people politely" in m.seen_system[0]
