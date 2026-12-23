"""Hand a goal to the full agent pipeline and watch it work.

    python run_agents.py "Write a Python module that parses ISO-8601 durations, with tests"

Uses the `noesis-agent` model.  Progress (the plan and each step) arrives as
`reasoning_content`, the final answer as ordinary `content`.
"""

import sys

from _env import settings
from openai import OpenAI

url, key = settings()
client = OpenAI(base_url=f"{url}/v1", api_key=key, timeout=1800)
goal = " ".join(sys.argv[1:]) or "Write a Python module with add and mean functions and pytest tests"

stream = client.chat.completions.create(model="noesis-agent", messages=[{"role": "user", "content": goal}], stream=True)
answer_started = False
for chunk in stream:
    if not chunk.choices:
        continue
    delta = chunk.choices[0].delta
    progress = (delta.model_extra or {}).get("reasoning_content")
    if progress:
        print(progress, end="", flush=True)
    if delta.content:
        if not answer_started:
            print("\n--- answer ---")
            answer_started = True
        print(delta.content, end="", flush=True)
print()
