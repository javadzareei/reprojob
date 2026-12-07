"""Minimal deterministic example script for the reprojob smoke job."""

from __future__ import annotations

import json
from pathlib import Path


def main() -> None:
    """Compute a deterministic sum of squares and write summary.json."""
    values = [i * i for i in range(1, 11)]
    summary = {"count": len(values), "sum_of_squares": sum(values)}
    Path("summary.json").write_text(
        json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(f"OK count={summary['count']} sum_of_squares={summary['sum_of_squares']}")


if __name__ == "__main__":
    main()
