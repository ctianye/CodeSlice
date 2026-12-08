"""Real-model check of POST /api/completion (editor Tab completion).

Uses the model and key configured in the app's own settings, so configure a
provider in the app first. Run from ``backend/``:

    .venv\\Scripts\\python.exe scripts\\check_completion.py

Exit code 0 means the endpoint returned insertable text.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

os.environ.setdefault("CODESLICE_TOKEN", "completion-check")

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))

PREFIX = '''def merge(left: list[int], right: list[int]) -> list[int]:
    """Merge two sorted lists."""
    merged = []
    i = j = 0
    while i < len(left) and j < len(right):
        if left[i] <= right[j]:
            merged.append(left[i])
            i += 1
        else:
'''

SUFFIX = "\n\n    return merged\n"


def main() -> int:
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as client:
        client.headers.update({"X-Session-Token": os.environ["CODESLICE_TOKEN"]})
        started = time.perf_counter()
        resp = client.post(
            "/api/completion",
            json={
                "path": "merge.py",
                "language": "python",
                "prefix": PREFIX,
                "suffix": SUFFIX,
            },
        )
        elapsed = int((time.perf_counter() - started) * 1000)
        print(f"HTTP {resp.status_code} in {elapsed} ms")
        body = resp.json()
        if resp.status_code != 200:
            print(body)
            return 1
        completion = str(body.get("completion") or "")
        print(repr(completion))
        return 0 if completion else 1


if __name__ == "__main__":
    sys.exit(main())
