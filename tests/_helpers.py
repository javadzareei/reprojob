"""Shared synthetic fixtures and helpers for reprojob unit tests (no network)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest import mock

from reprojob import run as run_mod

TOY_SCRIPT = """\
import pathlib, sys
pathlib.Path("made.txt").write_text("made\\n")
pathlib.Path("input.txt").write_text("changed\\n")
pathlib.Path("chunks").mkdir(exist_ok=True)
pathlib.Path("chunks/part.bin").write_bytes(b"x")
print("hello from the toy job")
sys.exit(int(sys.argv[1]) if len(sys.argv) > 1 else 0)
"""


def git(root: Path, *args: str) -> str:
    """Run git in ``root`` with synthetic author/committer identities."""
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test",
    }
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    ).stdout


def toy_job(**overrides: Any) -> dict[str, Any]:
    """Return a valid synthetic job specification dict."""
    spec: dict[str, Any] = {
        "description": "toy",
        "paths": ["toy"],
        "workdir": "toy/sub",
        "command": ["{python}", "job.py"],
        "timeout_minutes": 1,
        "results_exclude": ["toy/sub/chunks/*"],
        "expect_stdout": "toy/expected.txt",
    }
    spec.update(overrides)
    return spec


def make_repo(
    tmp: Path,
    jobs: dict[str, dict[str, Any]],
    *,
    config_toml: str | None = None,
    lock_content: str | None = None,
    lock_relpath: str = "locks/requirements.lock",
    jobs_dir: str = "jobs",
) -> Path:
    """Create a small committed Git repository with synthetic toy files and jobs."""
    root = tmp / "repo"
    (root / jobs_dir).mkdir(parents=True, exist_ok=True)
    if config_toml is not None:
        (root / "reprojob.toml").write_text(config_toml, encoding="utf-8")
    if lock_content is not None:
        lock_file = root / lock_relpath
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        lock_file.write_text(lock_content, encoding="utf-8")
    (root / "toy" / "sub").mkdir(parents=True, exist_ok=True)
    (root / "toy" / "sub" / "job.py").write_text(TOY_SCRIPT, encoding="utf-8")
    (root / "toy" / "sub" / "input.txt").write_text("original\n", encoding="utf-8")
    (root / "toy" / "expected.txt").write_text("hello from the toy job\n", encoding="utf-8")
    for name, spec in jobs.items():
        (root / jobs_dir / f"{name}.json").write_text(
            json.dumps(spec, indent=1), encoding="utf-8"
        )
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "initial synthetic fixture")
    return root


def as_lock_match(matches: bool | None = True):
    """Patch ``reprojob.run.environment`` to force ``matches_lock`` to ``matches``."""
    real = run_mod.environment

    def fake(root: Path, python: str, lock_config: Any = None) -> dict[str, Any]:
        return {**real(root, python, lock_config), "matches_lock": matches}

    return mock.patch.object(run_mod, "environment", fake)


class FakeKaggle:
    """In-process fake Kaggle client that executes generated bootstrap scripts locally."""

    def __init__(self, tmp: Path, state: str = "complete") -> None:
        self.tmp = tmp
        self.state = state
        self.pushed: list[tuple[dict[str, Any], int]] = []
        self.working = tmp / "kaggle-working"

    def username(self) -> str:
        return "someone"

    def push(self, folder: Path, timeout_seconds: int) -> tuple[str, int | None, str | None]:
        meta = json.loads((folder / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.pushed.append((meta, timeout_seconds))
        if self.state == "complete":
            self.working.mkdir(parents=True, exist_ok=True)
            env = {**os.environ, "REPROJOB_KAGGLE_WORKING": str(self.working)}
            subprocess.run(
                [sys.executable, str(folder / meta["code_file"])],
                check=True,
                env=env,
                capture_output=True,
                cwd=self.tmp,
            )
        return meta["id"], 1, None

    def status(self, ref: str) -> tuple[str, str | None]:
        return self.state, ("boom" if self.state == "error" else None)

    def output(self, ref: str, path: Path) -> list[str]:
        shutil.copytree(self.working, path, dirs_exist_ok=True)
        return [str(p) for p in path.rglob("*")]

    def logs(self, ref: str) -> str:
        return "the kernel log"
