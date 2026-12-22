#!/usr/bin/env bash
# The OpenAI-compatible API and the MCP server with nothing but curl.
set -euo pipefail
: "${NOESIS_API_KEY:?Set NOESIS_API_KEY to a key from Settings → API keys & integrations}"
URL="${NOESIS_URL:-http://localhost:8000}"
AUTH="Authorization: Bearer ${NOESIS_API_KEY}"

echo "== models"
curl -fsS "$URL/v1/models" -H "$AUTH"
echo

echo "== chat (grounded in your documents)"
curl -fsS "$URL/v1/chat/completions" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"model": "noesis-chat", "messages": [{"role": "user", "content": "What are the main points of my documents?"}]}'
echo

echo "== MCP: list tools"
curl -fsS "$URL/mcp" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}'
echo

echo "== MCP: search documents"
curl -fsS "$URL/mcp" -H "$AUTH" -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_documents", "arguments": {"query": "main points", "k": 2}}}'
echo
