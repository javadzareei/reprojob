"""Commit metadata must be a real object ID, never rev-parse's error output."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from reprojob import run as run_mod
from tests._helpers import git, make_repo, toy_job


class GitCommitTest(unittest.TestCase):
    def test_run_without_commits_records_null(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            root = make_repo(base, {"toy": toy_job()})
            run_mod._rmtree_force(root / ".git")
            git(root, "init", "-q")
            git(root, "add", "-A")
            out = base / "out"
            self.assertEqual(run_mod.run("toy", root, out), 0)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertIsNone(manifest["git_commit"])

    def test_normal_checkout_records_full_sha(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = make_repo(Path(directory), {"toy": toy_job()})
            self.assertEqual(run_mod.git_commit(root), git(root, "rev-parse", "HEAD").strip())

    def test_rejects_failed_or_malformed_git_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for code, output in [
                (128, "HEAD\n"),
                (1, "a" * 40),
                (0, "HEAD"),
                (0, "A" * 40),
                (0, "a" * 39),
                (0, "a" * 41),
                (0, ""),
            ]:
                with (
                    self.subTest(code=code, output=output),
                    mock.patch.object(
                        run_mod.subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess([], code, output, ""),
                    ),
                ):
                    self.assertIsNone(run_mod.git_commit(root))

    def test_accepts_sha1_and_sha256_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            for size in (40, 64):
                with (
                    self.subTest(size=size),
                    mock.patch.object(
                        run_mod.subprocess,
                        "run",
                        return_value=subprocess.CompletedProcess([], 0, "a" * size + "\n", ""),
                    ),
                ):
                    self.assertEqual(run_mod.git_commit(Path(directory)), "a" * size)
