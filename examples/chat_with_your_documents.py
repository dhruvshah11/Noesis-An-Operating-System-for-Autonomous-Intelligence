"""Ask a question about your uploaded documents and stream the answer.

    python chat_with_your_documents.py "What does the handbook say about power?"

Uses the `noesis-chat` model: one call to your local model, grounded in the
passages Noesis retrieves from your documents and in your long-term memories.
"""

import sys

from _env import settings
from openai import OpenAI

url, key = settings()
client = OpenAI(base_url=f"{url}/v1", api_key=key)
question = " ".join(sys.argv[1:]) or "What are the main points of my documents?"

stream = client.chat.completions.create(
    model="noesis-chat",
    messages=[{"role": "user", "content": question}],
    stream=True,
)
for chunk in stream:
    if chunk.choices and chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
print()
