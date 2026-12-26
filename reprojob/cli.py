"""Unified command-line interface for reprojob.

Subcommands:
    - ``reprojob new``: write a new job file from a command line.
    - ``reprojob run``: execute or list named compute jobs.
    - ``reprojob verify``: verify a local run output directory against ``manifest.json``.
    - ``reprojob attest``: write a deterministic in-toto v1 attestation statement.
    - ``reprojob diff``: compare two run manifests or run directories.
    - ``reprojob fetch``: fetch a job's configured Git data branches.
    - ``reprojob kaggle {build,submit,status,collect,verify}``: offline Kaggle kernel lifecycle.
    - ``reprojob publish {verify,hf,kaggle}``: verify and publish private datasets.
"""

from __future__ import annotations

import argparse
import sys

from reprojob import __version__, attest, diff, fetch, kaggle, newjob, publish, run, verify

_DISPATCH = {
    "new": newjob.main,
    "run": run.main,
    "verify": verify.main,
    "attest": attest.main,
    "diff": diff.main,
    "fetch": fetch.main,
    "kaggle": kaggle.main,
    "publish": publish.main,
}


def main(argv: list[str] | None = None) -> int:
    """Dispatch top-level ``reprojob`` CLI commands and return the process exit code."""
    raw = list(sys.argv[1:] if argv is None else argv)
    ap = argparse.ArgumentParser(
        prog="reprojob",
        description="Run named, declarative compute jobs reproducibly locally, in CI, or on Kaggle.",
    )
    ap.add_argument("--version", action="version", version=f"reprojob {__version__}")
    ap.add_argument(
        "command",
        choices=list(_DISPATCH),
        help="subcommand to run (pass --help after the subcommand for its options)",
    )
    if not raw or raw[0] in ("-h", "--help", "--version"):
        ap.parse_args(raw)
        return 0
    cmd, rest = raw[0], raw[1:]
    if cmd not in _DISPATCH:
        ap.parse_args(raw)
        return 2
    return _DISPATCH[cmd](rest)


if __name__ == "__main__":
    raise SystemExit(main())
