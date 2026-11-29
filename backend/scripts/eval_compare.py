"""Paired comparison of two eval_codegen summaries (exact McNemar on per-task pass@1)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_ROOT))

from noesis.benchmarks.codegen import compare


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if len(args) < 2:
        print("usage: eval_compare.py A_summary.json B_summary.json [out.json]", file=sys.stderr)
        return 2
    a = json.loads(Path(args[0]).read_text())
    b = json.loads(Path(args[1]).read_text())
    result = compare(a, b)
    text = json.dumps(result, indent=2)
    print(text)
    if len(args) > 2:
        Path(args[2]).write_text(text)
    if not result["valid_for_reporting"]:
        print("\nNOTE: at least one run used a subset or non-standard dataset — not for reporting.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
