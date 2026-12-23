"""Shared configuration for the examples: where Noesis is and which key to use."""

import os
import sys


def settings() -> tuple[str, str]:
    url = os.environ.get("NOESIS_URL", "http://localhost:8000").rstrip("/")
    key = os.environ.get("NOESIS_API_KEY", "")
    if not key:
        sys.exit("Set NOESIS_API_KEY to a key from the dashboard (Settings → API keys & integrations).")
    return url, key
