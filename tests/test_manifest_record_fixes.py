"""Tests for reprojob#99: atomic manifest, skipped cache-dir files, git_error."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from reprojob import run as run_mod
from tests._helpers import git, make_repo, toy_job


def _hello_command(extra: str = "") -> list[str]:
    return [
        "{python}",
        "-c",
        extra + "print('hello from the toy job')",
    ]


class ManifestRecordFixesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)
        patcher = _as_lock_match()
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_manifest_write_leaves_no_temporary_file(self) -> None:
        """The manifest is written atomically; no half-written temp file survives."""
        root = make_repo(self.tmp, {"toy": toy_job()})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("toy", root, out), 0)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["exit_code"], 0)
        leftovers = [p.name for p in out.iterdir() if p.name.startswith(".manifest-")]
        self.assertEqual(leftovers, [])
        # Same content as before the change: sorted keys, one trailing newline.
        text = (out / "manifest.json").read_text(encoding="utf-8")
        self.assertEqual(text, json.dumps(manifest, indent=1, sort_keys=True) + "\n")

    def test_file_written_into_a_cache_directory_is_listed(self) -> None:
        """A new file under __pycache__ shows up in results_skipped, not nowhere."""
        job = toy_job(
            command=_hello_command(
                "import pathlib;"
                "pathlib.Path('__pycache__').mkdir(exist_ok=True);"
                "pathlib.Path('__pycache__/table.csv').write_text('x\\n');"
            )
        )
        root = make_repo(self.tmp, {"toy": job})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("toy", root, out), 0)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["results_skipped"], ["toy/sub/__pycache__/table.csv"])
        self.assertEqual(
            [r["path"] for r in m["results"]], []
        )  # the cache file is not copied as a result either

    def test_file_named_like_a_cache_folder_is_a_normal_result(self) -> None:
        """A job writing a file called .ruff_cache lists it once, in results."""
        job = toy_job(
            command=_hello_command(
                "import pathlib;"
                "pathlib.Path('.ruff_cache').write_text('cache-ish\\n');"
            )
        )
        root = make_repo(self.tmp, {"toy": job})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("toy", root, out), 0)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual([r["path"] for r in m["results"]], ["toy/sub/.ruff_cache"])
        self.assertEqual(m["results_skipped"], [])

    def test_manifest_mode_matches_a_plain_open(self) -> None:
        """manifest.json is readable with the mode a normal open() would give."""
        root = make_repo(self.tmp, {"toy": toy_job()})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("toy", root, out), 0)
        self.assertEqual((out / "manifest.json").stat().st_mode & 0o777, run_mod._default_file_mode())

    def test_cache_file_that_existed_before_is_not_listed(self) -> None:
        """A cache file the repo already had is not reported as new."""
        cache = self.tmp / "repo" / "toy" / "sub" / "__pycache__"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "old.csv").write_text("old\n", encoding="utf-8")
        job = toy_job()
        root = make_repo(self.tmp, {"toy": job})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("toy", root, out), 0)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["results_skipped"], [])

    def test_git_error_is_recorded_when_git_cannot_answer(self) -> None:
        """A broken Git gives null provenance with a reason in the manifest."""
        root = make_repo(self.tmp, {"toy": toy_job()})
        out = self.tmp / "out"
        with mock.patch.object(
            run_mod,
            "git_commit",
            return_value=None,
        ), mock.patch.object(
            run_mod,
            "git_dirty",
            return_value=None,
        ), mock.patch.object(
            run_mod,
            "git_error",
            return_value="git rev-parse HEAD failed (128): fatal: not a git repository",
        ):
            self.assertEqual(run_mod.run("toy", root, out), 0)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIsNone(m["git_commit"])
        self.assertEqual(m["git_error"], "git rev-parse HEAD failed (128): fatal: not a git repository")

    def test_git_error_is_none_when_git_answers(self) -> None:
        """A normal run records git_error: null."""
        root = make_repo(self.tmp, {"toy": toy_job()})
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("toy", root, out), 0)
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertIsNone(m["git_error"])
        self.assertEqual(m["git_commit"], git(root, "rev-parse", "HEAD").strip())


def _as_lock_match():
    """Reuse tests._helpers.as_lock_match without importing it twice."""
    from tests._helpers import as_lock_match

    return as_lock_match(True)
