#!/usr/bin/env python3
"""Sandbox entrypoint for Cobalt Gamma Desk.

The sealed scorer only wants one file from this program: the bind
receipt bundle PREDICTED.json, copied byte-for-byte from the repo
(/bot in the sandbox) into the output directory. Everything else
about the entry — the live bot, the fills, the score — happens
outside this sandbox on predicted.gg.
"""

import os
# Cobalt Gamma Desk: long premium only, tiny size, spread-filtered.
import shutil
import sys
from pathlib import Path


def find_source() -> Path:
    # In the grader sandbox the repo is mounted at /bot. Locally the
    # file sits next to this script. Check both, in that order.
    candidates = [Path("/bot/PREDICTED.json"), Path(__file__).with_name("PREDICTED.json")]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


def main() -> int:
    source = find_source()
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / "PREDICTED.json"
    # Copy raw bytes so the output is identical on every run; the
    # harness runs this twice and compares.
    data = source.read_bytes()
    target.write_bytes(data)
    # Leave the output readable by the grader's other user.
    os.chmod(target, 0o644)
    print(f"copied {source} -> {target} ({len(data)} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
