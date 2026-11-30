"""hub-server-postgres/app/main.py: a Hub-API-compatible HTTP server on SQL, driven by the *stock* langsmith
client + ContextHubBackend over real HTTP (SQLite and real Postgres)."""
from __future__ import annotations

import importlib
import importlib.util
import pathlib
import socket
import sys
import threading
import time

import pytest
import uvicorn
from deepagents.backends.context_hub import ContextHubBackend
from langsmith import Client
from langsmith.utils import LangSmithConflictError, LangSmithNotFoundError

from tests.test_postgres import pg  # noqa: F401  (fixture: loads pgapp, clean tables, SQLite and Postgres)


HUB_DIR = pathlib.Path(__file__).parent.parent / "hub-server-postgres"


def load_hub_module():
    """Import hub-server-postgres/app as package `hubapp` (hyphenated dir, so not importable by name)."""
    for m in [m for m in sys.modules if m == "hubapp" or m.startswith("hubapp.")]:
        del sys.modules[m]
    spec = importlib.util.spec_from_file_location("hubapp", HUB_DIR / "app" / "__init__.py",
                                                  submodule_search_locations=[str(HUB_DIR / "app")])
    pkg = importlib.util.module_from_spec(spec)
    sys.modules["hubapp"] = pkg
    spec.loader.exec_module(pkg)
    return importlib.import_module("hubapp.main")


class Serve:
    def __init__(self, app):
        s = socket.socket(); s.bind(("127.0.0.1", 0)); self.port = s.getsockname()[1]; s.close()
        self.srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error"))
        self.t = threading.Thread(target=self.srv.run, daemon=True)

    def __enter__(self):
        self.t.start()
        while not self.srv.started:
            time.sleep(0.02)
        return self

    def __exit__(self, *a):
        self.srv.should_exit = True
        self.t.join(5)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


@pytest.fixture()
def hub(pg, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HUB_SERVER_AUTOSTART", "0")
    main, pgstore, client_mod = pg
    mod = load_hub_module()
    with Serve(mod.create_app(main.store)) as srv:
        yield srv, main, pgstore, client_mod, mod


def commit_of(url: str) -> str:
    """push_agent returns '<host>/context/<name>/<hash8>?organizationId=...'; the hash is the last path segment."""
    from urllib.parse import urlsplit
    return urlsplit(url).path.rsplit("/", 1)[-1]


def sdk(url, key="dev"):
    return Client(api_url=url, api_key=key, auto_batch_tracing=False)


def be(url, repo="skills"):
    return ContextHubBackend(f"-/{repo}", client=sdk(url))


def test_stock_client_and_backend_contract_over_http(hub):
    srv, main, *_ = hub
    b = be(srv.url)
    assert b.ls("/").entries == []                                   # repo does not exist yet => treated as empty
    assert b.write("/notes.md", "hello\nworld\n").error is None
    assert b.write("/a/SKILL.md", "# skill\nfoo\n").error is None
    assert b.read("/notes.md").file_data["content"] == "hello\nworld\n"
    assert {e["path"]: e["is_dir"] for e in b.ls("/").entries} == {"/notes.md": False, "/a": True}
    assert [(m["path"], m["line"]) for m in b.grep("foo").matches] == [("/a/SKILL.md", 2)]
    assert {m["path"] for m in b.glob("*.md").matches} == {"/notes.md", "/a/SKILL.md"}
    assert b.edit("/notes.md", "world", "there").occurrences == 1
    assert b.delete("/a").error is None
    res = b.upload_files([("/u.txt", b"abc"), ("/bad.bin", b"\xff\xfe")])
    assert res[0].error is None and res[1].error
    fresh = be(srv.url)                                              # new client, no cache: data really is server-side
    assert fresh.read("/notes.md").file_data["content"] == "hello\nthere\n"
    assert {e["path"] for e in fresh.ls("/").entries} == {"/notes.md", "/u.txt"}


def test_batched_writes_are_one_commit_and_land_in_the_database(hub):
    srv, main, *_ = hub
    be(srv.url).upload_files([("/1.md", b"1"), ("/2.md", b"2"), ("/3.md", b"3")])
    log = main.store.log("skills", "main")
    assert len(log) == 1 and log[0]["author"] == "hub-api" and log[0]["parent"] is None
    assert set(main.store.snapshot(log[0]["hash"])) == {"1.md", "2.md", "3.md"}


def test_http_409_makes_the_sdk_rebase_and_both_writers_survive(hub):
    srv, *_ = hub
    a = be(srv.url)
    a.write("/a.md", "a")
    be(srv.url).write("/b.md", "b")                                  # second client moves the head
    assert a.write("/c.md", "c").error is None                       # a's cached parent is stale -> 409 -> retry
    assert {e["path"] for e in be(srv.url).ls("/").entries} == {"/a.md", "/b.md", "/c.md"}


def test_raw_409_on_stale_parent_commit(hub):
    srv, *_ = hub
    c = sdk(srv.url)
    from langsmith.schemas import FileEntry
    h1 = commit_of(c.push_agent("-/r", files={"x": FileEntry(content="1")}))
    c.push_agent("-/r", files={"y": FileEntry(content="2")}, parent_commit=h1)
    with pytest.raises(LangSmithConflictError):
        c.push_agent("-/r", files={"z": FileEntry(content="3")}, parent_commit=h1)      # h1 is no longer head


def test_sdk_admin_calls_time_travel_list_exists_delete(hub):
    srv, main, *_ = hub
    c = sdk(srv.url)
    assert not c.agent_exists("-/proj")
    from langsmith.schemas import FileEntry
    u1 = c.push_agent("-/proj", files={"f.md": FileEntry(content="v1")})
    c.push_agent("-/proj", files={"f.md": FileEntry(content="v2")})
    assert c.agent_exists("-/proj")
    old = c.pull_agent("-/proj", version=commit_of(u1))               # pin an older commit
    assert old.files["f.md"].content == "v1" and c.pull_agent("-/proj").files["f.md"].content == "v2"
    listed = {r.repo_handle: r for r in c.list_agents().repos}
    assert listed["proj"].num_commits == 2 and listed["proj"].full_name == "local/proj"
    assert [r.repo_handle for r in c.list_agents(query="pro").repos] == ["proj"]
    c.delete_agent("-/proj")
    assert not c.agent_exists("-/proj")
    with pytest.raises(LangSmithNotFoundError):
        c.pull_agent("-/proj")


def test_links_are_rejected_not_silently_dropped(hub):
    srv, *_ = hub
    import httpx
    r = httpx.post(f"{srv.url}/v1/platform/hub/repos/-/r/directories/commits",
                   json={"files": {"l": {"type": "skill", "repo_handle": "other"}}})
    assert r.status_code == 400 and "only type='file'" in r.json()["detail"]


def test_api_key_is_enforced_when_configured(hub, pg):  # noqa: F811
    srv, main, pgstore, client_mod, mod = hub
    with Serve(mod.create_app(main.store, api_key="s3cret")) as locked:
        import httpx
        assert httpx.get(f"{locked.url}/settings").status_code == 401
        assert httpx.get(f"{locked.url}/settings", headers={"x-api-key": "wrong"}).status_code == 401
        assert be(locked.url).write("/x.md", "x").error is not None                  # SDK built with api_key="dev"
        ok = ContextHubBackend("-/skills", client=sdk(locked.url, key="s3cret"))
        assert ok.write("/x.md", "x").error is None


def test_interop_http_writes_are_readable_in_process_and_vice_versa(hub):
    """Same tables: the HTTP server and the in-process PostgresHubClient see each other's commits."""
    srv, main, pgstore, client_mod, mod = hub
    be(srv.url).write("/via-http.md", "http")
    inproc = ContextHubBackend("-/skills", client=client_mod.PostgresHubClient(main.store, "main"))
    assert inproc.read("/via-http.md").file_data["content"] == "http"
    assert inproc.write("/via-inproc.md", "db").error is None
    assert be(srv.url).read("/via-inproc.md").file_data["content"] == "db"
    assert len(main.store.log("skills", "main")) == 2
