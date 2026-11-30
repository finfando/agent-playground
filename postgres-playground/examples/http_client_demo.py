"""Use the Postgres-backed Hub server through the *stock* langsmith client + ContextHubBackend.

    # terminal 1
    uv run uvicorn --app-dir postgres-playground app.hub_server:app --port 8100
    # terminal 2
    uv run python postgres-playground/examples/http_client_demo.py

Nothing here knows about Postgres: it is the same code you would point at LangSmith's hosted Hub, with only
`api_url` changed. (LANGSMITH_ENDPOINT=http://localhost:8100 works too.)
"""
import os

from deepagents.backends.context_hub import ContextHubBackend
from langsmith import Client

URL = os.environ.get("HUB_URL", "http://127.0.0.1:8100")
client = Client(api_url=URL, api_key=os.environ.get("HUB_API_KEY", "dev"), auto_batch_tracing=False)

backend = ContextHubBackend("-/demo-skills", client=client)
backend.write("/greeter/SKILL.md", "---\nname: greeter\ndescription: Greets people.\n---\nSay hello.\n")
backend.edit("/greeter/SKILL.md", "Say hello.", "Say hello warmly.")

fresh = ContextHubBackend("-/demo-skills", client=client)          # new process, no cache
print("ls  :", [e["path"] for e in fresh.ls("/").entries])
print("read:", fresh.read("/greeter/SKILL.md").file_data["content"].splitlines()[-1])

ctx = client.pull_agent("-/demo-skills")
print("head:", ctx.commit_hash[:8])
for r in client.list_agents().repos:
    print("repo:", r.repo_handle, "commits:", r.num_commits, "last:", (r.last_commit_hash or "")[:8])
