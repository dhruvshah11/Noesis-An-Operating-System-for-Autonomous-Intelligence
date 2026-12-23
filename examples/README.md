# Examples

Small, runnable programs that use a running Noesis from outside the dashboard.

Create an API key in the dashboard (**Settings → API keys & integrations**), then:

```bash
export NOESIS_URL=http://localhost:8000
```

```bash
export NOESIS_API_KEY=nsk_...
```

`NOESIS_URL` is the API address. The dashboard address plus `/api/backend` works as well (for example `http://jetson.local:3000/api/backend`), which is handy when only the dashboard port is reachable.

| File | Shows | Needs |
|---|---|---|
| [`chat_with_your_documents.py`](chat_with_your_documents.py) | Streaming chat grounded in your uploaded documents, with citations | `pip install openai` |
| [`run_agents.py`](run_agents.py) | A full multi-agent run through the OpenAI API: live progress, then the answer and the files it wrote | `pip install openai` |
| [`mcp_tools.py`](mcp_tools.py) | The MCP server: list tools, search documents, store and recall a memory | `pip install mcp` |
| [`curl.sh`](curl.sh) | The same endpoints with nothing but `curl` | — |

Each script is exercised against a live server with the scripted demo model as part of this repository's checks; with a real model the wording of the answers differs, the structure does not.
