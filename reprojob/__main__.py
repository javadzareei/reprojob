"""Allow running the CLI via ``python -m reprojob``."""

from __future__ import annotations

import sys

from reprojob.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
