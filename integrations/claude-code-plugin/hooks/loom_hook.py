"""LOOM plugin hook dispatcher delegating to ~/.loom/sidecar/hook_client.py."""
from __future__ import annotations

import sys
from pathlib import Path


def main() -> int:
    sidecar = Path.home() / ".loom" / "sidecar"
    if not (sidecar / "hook_client.py").is_file():
        return 0
    s = str(sidecar)
    if s not in sys.path:
        sys.path.insert(0, s)
    try:
        import hook_client
        return int(hook_client.main(["claude-hook", *sys.argv[1:]]))
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
