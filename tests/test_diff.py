"""Tests for reprojob.diff and `reprojob diff` CLI (offline, synthetic manifests)."""

from __future__ import annotations

import contextlib
import copy
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from reprojob import cli
from reprojob import diff as diff_mod
from reprojob import run as run_mod


def _manifest(
    *,
    exit_code: int = 0,
    python: str = "3.12.7",
    implementation: str = "CPython",
    packages: dict[str, str | None] | None = None,
    matches_lock: bool | None = True,
    git_commit: str | None = "a" * 40,
    inputs_dirty: bool | None = False,
    inputs: dict[str, str] | None = None,
    results: dict[str, str] | None = None,
    stdout_sha: str | None = None,
    stderr_sha: str | None = None,
    stdout_matches_expected: bool | None = True,
    expected_sha256: dict[str, dict[str, Any]] | None = None,
    expected_sha256_all_ok: bool | None = None,
    exact_checks_enforced: bool | None = True,
    wall_seconds: float = 10.0,
) -> dict[str, Any]:
    in_map = {"in.csv": "1" * 64} if inputs is None else inputs
    res_map = {"summary.csv": "2" * 64, "plot.png": "3" * 64} if results is None else results
    return {
        "manifest_version": 1,
        "job": "toy",
        "exit_code": exit_code,
        "timed_out": False,
        "wall_seconds": wall_seconds,
        "git_commit": git_commit,
        "inputs_dirty": inputs_dirty,
        "environment": {
            "python": python,
            "implementation": implementation,
            "packages": {"numpy": "2.1.0"} if packages is None else packages,
            "matches_lock": matches_lock,
        },
        "inputs": {
            "files": len(in_map),
            "sha256_of_listing": hashlib.sha256(json.dumps(in_map, sort_keys=True).encode()).hexdigest(),
            "digests": in_map,
        },
        "results": [
            {"path": p, "sha256": h, "bytes": 1, "status": "new"} for p, h in sorted(res_map.items())
        ],
        "stdout_sha256": stdout_sha or ("4" * 64),
        "stderr_sha256": stderr_sha or ("5" * 64),
        "stdout_matches_expected": stdout_matches_expected,
        "expected_sha256": expected_sha256 or {},
        "expected_sha256_all_ok": expected_sha256_all_ok,
        "exact_checks_enforced": exact_checks_enforced,
    }


class DiffTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)

    def _write(self, name: str, data: dict[str, Any], *, as_dir: bool = False) -> Path:
        if as_dir:
            d = self.tmp / name
            d.mkdir(parents=True, exist_ok=True)
            (d / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
            return d
        p = self.tmp / f"{name}.json"
        p.write_text(json.dumps(data), encoding="utf-8")
        return p

    def test_identical_manifests_and_run_dirs_exit_0(self) -> None:
        """Identical results and stdout exit 0, even across run directories or differing wall time."""
        a = _manifest(wall_seconds=41.2)
        b = copy.deepcopy(a)
        b["wall_seconds"] = 39.8
        pa = self._write("run-a", a, as_dir=True)
        pb = self._write("run-b", b, as_dir=False)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["diff", str(pa), str(pb)])
        self.assertEqual(rc, 0)
        text = buf.getvalue()
        self.assertIn("exit code: 0", text)
        self.assertIn("results: unchanged (2)", text)
        self.assertIn("wall time: 41.2 s -> 39.8 s", text)

    def test_each_difference_category_reported_in_text_and_json(self) -> None:
        """Exit code, env, git, inputs, results, streams, expected checks, and wall time diffs work."""
        a = _manifest(
            expected_sha256={"summary.csv": {"expected": "2" * 64, "got": "2" * 64, "ok": True}},
            expected_sha256_all_ok=True,
        )
        b = _manifest(
            exit_code=3,
            python="3.12.8",
            implementation="PyPy",
            packages={"numpy": "2.1.3", "scipy": "1.14.0"},
            matches_lock=False,
            git_commit="b" * 40,
            inputs_dirty=True,
            inputs={"in.csv": "9" * 64, "extra.csv": "8" * 64},
            results={"summary.csv": "7" * 64, "new.txt": "6" * 64},
            stdout_sha="c" * 64,
            stderr_sha="d" * 64,
            stdout_matches_expected=False,
            expected_sha256={"summary.csv": {"expected": "2" * 64, "got": "7" * 64, "ok": False}},
            expected_sha256_all_ok=False,
            exact_checks_enforced=False,
            wall_seconds=12.5,
        )
        pa = self._write("a", a)
        pb = self._write("b", b)

        text_buf = io.StringIO()
        with contextlib.redirect_stdout(text_buf):
            rc = diff_mod.main([str(pa), str(pb)])
        self.assertEqual(rc, 1)
        lines = text_buf.getvalue().splitlines()
        self.assertEqual(len(lines), 8)
        self.assertTrue(lines[0].startswith("exit code: 0 -> 3"))
        self.assertIn("python 3.12.7 -> 3.12.8", lines[1])
        self.assertIn("numpy 2.1.0 -> 2.1.3", lines[1])
        self.assertIn("lock: match -> mismatch", lines[1])
        self.assertIn("aaaaaaaaaaaa -> bbbbbbbbbbbb", lines[2])
        self.assertIn("1 changed (in.csv)", lines[3])
        self.assertIn("1 added (extra.csv)", lines[3])
        self.assertIn("1 added (new.txt)", lines[4])
        self.assertIn("1 removed (plot.png)", lines[4])
        self.assertIn("1 changed (summary.csv)", lines[4])
        self.assertIn("stdout changed", lines[5])
        self.assertIn("stderr changed", lines[5])
        self.assertIn("stdout True -> False", lines[6])
        self.assertIn("wall time: 10.0 s -> 12.5 s", lines[7])

        json_buf = io.StringIO()
        with contextlib.redirect_stdout(json_buf):
            rc_json = diff_mod.main([str(pa), str(pb), "--json"])
        self.assertEqual(rc_json, 1)
        parsed = json.loads(json_buf.getvalue())
        self.assertFalse(parsed["reproduced"])
        self.assertEqual(parsed["inputs"]["added"], ["extra.csv"])
        self.assertEqual(parsed["inputs"]["changed"], ["in.csv"])
        self.assertEqual(parsed["results"]["removed"], ["plot.png"])
        self.assertEqual(parsed["wall_seconds"]["delta"], 2.5)

    def test_another_python_seen_by_the_job_is_a_difference(self) -> None:
        plain, null = _manifest(), _manifest()
        null["environment"]["python_seen_by_job"] = None
        seen = _manifest()
        shown = {"python": "9.9.9\nenvironment: same", "implementation": "FAKE"}
        seen["environment"]["python_seen_by_job"] = shown
        paths = {n: str(self._write(n, m)) for n, m in (("plain", plain), ("null", null), ("seen", seen))}

        def environment_line(a: str, b: str) -> str:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertEqual(diff_mod.main([paths[a], paths[b]]), 0)
            lines = buf.getvalue().splitlines()
            self.assertEqual(len(lines), 8)
            return lines[1]

        label = '{"implementation": "FAKE", "python": "9.9.9\\nenvironment: same"}'
        self.assertEqual(
            environment_line("null", "seen"), f"environment: python seen by the job as recorded -> {label}"
        )
        self.assertIn(f"{label} -> as recorded", environment_line("seen", "plain"))
        # A manifest from before 0.4.0 has no such key.
        self.assertTrue(environment_line("plain", "null").startswith("environment: same"))
        self.assertTrue(environment_line("seen", "seen").startswith("environment: same"))

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            diff_mod.main([paths["null"], paths["seen"], "--json"])
        parsed = json.loads(buf.getvalue())
        self.assertEqual(parsed["environment"]["python_seen_by_job"], {"a": None, "b": shown})

    def test_stdout_diff_alone_returns_1_and_stderr_diff_alone_returns_0(self) -> None:
        """Differing stdout_sha256 returns 1; differing stderr_sha256 alone returns 0."""
        base = self._write("base", _manifest())
        diff_stdout = self._write("diff-so", _manifest(stdout_sha="e" * 64))
        diff_stderr = self._write("diff-se", _manifest(stderr_sha="f" * 64))

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(diff_mod.main([str(base), str(diff_stdout)]), 1)
            self.assertEqual(diff_mod.main([str(base), str(diff_stderr)]), 0)

    def test_invalid_inputs_return_exit_2(self) -> None:
        """Missing paths, empty dirs, or malformed manifests return exit code 2."""
        valid = self._write("valid", _manifest())
        empty_dir = self.tmp / "empty"
        empty_dir.mkdir()
        bad_json = self.tmp / "bad.json"
        bad_json.write_text("{not json", encoding="utf-8")
        not_manifest = self.tmp / "other.json"
        not_manifest.write_text('{"foo": 1}', encoding="utf-8")

        for bad in (self.tmp / "missing.json", empty_dir, bad_json, not_manifest):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(diff_mod.main([str(valid), str(bad)]), 2)

    def test_missing_stdout_sha256_in_both_manifests_exits_2(self) -> None:
        """Manifests lacking stdout_sha256 never count as reproduced (exit 2)."""
        a = _manifest()
        b = _manifest()
        del a["stdout_sha256"]
        b["stdout_sha256"] = None
        pa = self._write("no-so-a", a)
        pb = self._write("no-so-b", b)

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = diff_mod.main([str(pa), str(pb)])
        self.assertEqual(rc, 2)
        self.assertIn("stdout_sha256", err.getvalue())


if __name__ == "__main__":
    unittest.main()
