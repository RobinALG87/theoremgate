"""One-off example: import a reviewed catalog seed file through the running service.

Not part of the installed package and not covered by the test suite; it is a short,
readable starting point for populating the service catalog, not a supported CLI
surface. Review every entry in the seed file before running this; nothing here
scans the filesystem or Azure DevOps automatically.

Usage:
    THEOREMGATE_URL=https://theoremgate.example THEOREMGATE_TOKEN=... \
        python examples/catalog_import.py examples/catalog-seed.json
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import httpx


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: catalog_import.py SEED_FILE.json", file=sys.stderr)
        return 2
    url = os.environ.get("THEOREMGATE_URL")
    token = os.environ.get("THEOREMGATE_TOKEN")
    if not url or not token:
        print("Set THEOREMGATE_URL and THEOREMGATE_TOKEN (an admin identity).", file=sys.stderr)
        return 2
    entries = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    with httpx.Client(
        base_url=url.rstrip("/"),
        headers={"Authorization": f"Bearer {token}"},
        timeout=15,
    ) as client:
        for entry in entries:
            body = {k: v for k, v in entry.items() if not k.startswith("_")}
            response = client.post("/v1/catalog", json=body)
            if response.status_code == 201:
                print(f"created {body['name']}: {response.json()['id']}")
            else:
                print(f"skipped {body['name']}: {response.status_code} {response.text}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
