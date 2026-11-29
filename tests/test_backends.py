"""Run both GitHub-backed memory backends through the same behavioural contract against a fake GitHub."""
from __future__ import annotations

import importlib.util
import pathlib

import pytest
from deepagents.backends.context_hub import ContextHubBackend

from common.github_api import GitHub
from tests.fake_github import Server

ROOT = pathlib.Path(__file__).parent.parent


def _load(rel: str, name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GitHubHubClient = _load("github-adapter-playground/app/github_hub_client.py", "ghc").GitHubHubClient
GitHubBackend = _load("github-standalone-playground/app/github_backend.py", "ghb").GitHubBackend


@pytest.fixture()
def fake():
    with Server() as s:
        yield s


def mk_gh(fake) -> GitHub:
    return GitHub("o/r", token="t", branch="agent/memory", prefix="memory/", api_url=fake.url)


BACKENDS = {
    "adapter": lambda gh: ContextHubBackend("-/memory", client=GitHubHubClient(gh)),
    "standalone": lambda gh: GitHubBackend(gh),
}


@pytest.fixture(params=BACKENDS)
def env(request, fake):
    gh = mk_gh(fake)
    return fake, gh, BACKENDS[request.param], BACKENDS[request.param](gh)


def msgs(fake):
    return [fake.gh.commits[c]["message"] for c in _chain(fake, "agent/memory")]


def _chain(fake, branch):
    out, c = [], fake.gh.refs[branch]
    while c:
        out.append(c)
        ps = fake.gh.commits[c]["parents"]
        c = ps[0] if ps else None
    return out


def test_write_read_ls_grep_glob_edit_delete(env):
    fake, gh, _mk, b = env
    assert b.write("/notes.md", "hello\nworld\n").error is None
    assert b.write("/skills/a/SKILL.md", "# skill\nfoo\n").error is None

    r = b.read("/notes.md")
    assert r.error is None and r.file_data["content"] == "hello\nworld\n"
    assert b.read("/nope.md").error

    ls = {e["path"]: e["is_dir"] for e in b.ls("/").entries}
    assert ls == {"/notes.md": False, "/skills": True}
    assert [e["path"] for e in b.ls("/skills").entries] == ["/skills/a"]

    g = b.grep("foo")
    assert [(m["path"], m["line"]) for m in g.matches] == [("/skills/a/SKILL.md", 2)]
    assert {m["path"] for m in b.glob("*.md").matches} == {"/notes.md", "/skills/a/SKILL.md"}

    e = b.edit("/notes.md", "world", "there")
    assert e.error is None and e.occurrences == 1
    assert b.read("/notes.md").file_data["content"] == "hello\nthere\n"
    assert b.edit("/notes.md", "zzz", "y").error  # not found
    assert b.edit("/missing.md", "a", "b").error

    assert b.delete("/skills").error is None  # directory delete is recursive
    assert [e["path"] for e in b.ls("/").entries] == ["/notes.md"]
    assert b.delete("/skills").error  # already gone


def test_real_code_is_never_touched_and_prefix_is_respected(env):
    fake, gh, _mk, b = env
    b.write("/x.md", "x")
    main_flat = fake.gh.flat(fake.gh.refs["main"])
    assert set(main_flat) == {"README.md", "src/app.py"}          # main untouched
    branch_flat = fake.gh.flat(fake.gh.refs["agent/memory"])
    assert "memory/x.md" in branch_flat and "src/app.py" in branch_flat
    assert [e["path"] for e in b.ls("/").entries] == ["/x.md"]    # agent sees only memory/ content


def test_commits_are_tagged_for_the_ui(env):
    fake, gh, _mk, b = env
    b.write("/a.md", "1")
    assert msgs(fake)[0].startswith("[agent] ")


def test_concurrent_writer_is_handled(env):
    """Someone else commits between our read and our write; both backends must recover, not lose data."""
    fake, gh, mk, b = env
    b.write("/shared.md", "v1\n")
    b.read("/shared.md")                      # adapter backend now has v1 cached
    other = mk(mk_gh(fake))                   # a second writer
    other.write("/other.md", "from other\n")  # moves the branch head
    assert b.edit("/shared.md", "v1", "v2").error is None
    fresh = mk(mk_gh(fake))
    assert fresh.read("/shared.md").file_data["content"] == "v2\n"
    assert fresh.read("/other.md").file_data["content"] == "from other\n"


def test_upload_download(env):
    fake, gh, _mk, b = env
    res = b.upload_files([("/u.txt", b"abc"), ("/bad.bin", b"\xff\xfe")])
    assert res[0].error is None and res[1].error
    d = b.download_files(["/u.txt", "/none"])
    assert d[0].content == b"abc" and d[1].error


def test_adapter_batches_writes_standalone_does_not(fake):
    """The architectural difference: commits per N writes."""
    import concurrent.futures as cf
    for name, expect_max in (("adapter", 3), ("standalone", 99)):
        gh = mk_gh(fake)
        b = BACKENDS[name](gh)
        before = len(_chain(fake, "agent/memory")) if "agent/memory" in fake.gh.refs else 0
        with cf.ThreadPoolExecutor(6) as ex:
            list(ex.map(lambda i: b.write(f"/{name}{i}.md", str(i)), range(6)))
        added = len(_chain(fake, "agent/memory")) - before
        if name == "adapter":
            assert added < 6, f"expected batching, got {added} commits for 6 writes"
        else:
            assert added == 6


def test_adapter_conflict_path_really_runs(fake):
    """Prove the stale-parent -> 409 -> re-pull -> retry loop fires (not just that data survived)."""
    from langsmith.utils import LangSmithConflictError
    gh = mk_gh(fake)
    client = GitHubHubClient(gh)
    seen = []
    orig = client.push_agent

    def spy(*a, **kw):
        try:
            return orig(*a, **kw)
        except LangSmithConflictError:
            seen.append(1)
            raise
    client.push_agent = spy
    b = ContextHubBackend("-/memory", client=client)
    b.write("/a.md", "a")
    GitHubBackend(mk_gh(fake)).write("/b.md", "b")   # moves head behind b's back
    assert b.write("/c.md", "c").error is None
    assert seen, "expected at least one LangSmithConflictError"
    assert {e["path"] for e in GitHubBackend(mk_gh(fake)).ls("/").entries} == {"/a.md", "/b.md", "/c.md"}


def test_standalone_retries_on_stale_blob_sha(fake):
    gh = mk_gh(fake)
    b = GitHubBackend(gh)
    b.write("/f.md", "line1\nline2\n")
    rival = mk_gh(fake)
    real_put, calls = gh.contents_put, []

    def racing_put(path, text, message, sha=None):
        if not calls:  # first attempt: a rival commits first, so our sha is stale -> 409
            item = rival.contents_get(path)
            rival.contents_put(path, "line1\nRIVAL\n", "[user] rival", item["sha"])
        calls.append(1)
        return real_put(path, text, message, sha)

    gh.contents_put = racing_put
    r = b.edit("/f.md", "line1", "MINE")   # 409 on first put -> re-read -> reapply on the rival's version
    assert r.error is None and len(calls) == 2
    assert GitHubBackend(mk_gh(fake)).read("/f.md").file_data["content"] == "MINE\nRIVAL\n"  # both edits kept


@pytest.mark.parametrize("name", list(BACKENDS))
def test_empty_repo_is_bootstrapped_then_works(name):
    """A brand-new repo has no commits; Git Data API refuses it, so the client bootstraps via Contents API."""
    with Server(empty=True) as fake:
        gh = mk_gh(fake)
        assert gh.ref_sha() is None
        b = BACKENDS[name](gh)
        assert b.ls("/").entries == []                       # reading an empty repo is fine
        assert b.write("/first.md", "hello\n").error is None
        assert b.read("/first.md").file_data["content"] == "hello\n"
        refs = fake.gh.refs
        assert set(refs) == {"main", "agent/memory"}
        assert set(fake.gh.flat(refs["main"])) == {"README.md"}   # only the bootstrap README on main
        assert "memory/first.md" in fake.gh.flat(refs["agent/memory"])
