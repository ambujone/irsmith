"""A stand-in for gh that answers from recorded responses.

$FAKE_GH_DIR holds responses.json ({"search terms joined by spaces": [issues]})
and gets calls.jsonl, one argv per call. A file named logged_out there makes
`auth status` fail, and one named rate_limited makes searches fail.
"""

import json
import os
import sys
from pathlib import Path


def main(args: list[str]) -> int:
    root = Path(os.environ["FAKE_GH_DIR"])
    with open(root / "calls.jsonl", "a") as log:
        log.write(json.dumps(args) + "\n")
    if args[:2] == ["auth", "status"]:
        return 1 if (root / "logged_out").exists() else 0
    if args[:2] == ["search", "issues"]:
        if (root / "rate_limited").exists():
            print("HTTP 403: API rate limit exceeded for user ID 1.", file=sys.stderr)
            return 1
        terms = " ".join(args[args.index("--") + 1:])
        responses = json.loads((root / "responses.json").read_text())
        print(json.dumps(responses.get(terms, [])))
        return 0
    print(f"unknown command {args}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
