"""Tests for reprojob.verify and `reprojob verify` CLI (offline, synthetic fixtures)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from reprojob import cli
from reprojob import run as run_mod
from reprojob import verify as verify_mod
from tests._helpers import make_repo, toy_job


def _build_run_dir(
    root: Path,
    name: str = "clean",
    *,
    files: dict[str, bytes] | None = None,
    stdout: bytes = b"hello\n",
    stderr: bytes = b"",
    manifest_overrides: dict[str, Any] | None = None,
) -> Path:
    run_dir = root / name
    results_dir = run_dir / "results"
    results_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "stdout.txt").write_bytes(stdout)
    (run_dir / "stderr.txt").write_bytes(stderr)

    payloads = {"out.txt": b"result-bytes\n"} if files is None else files
    results: list[dict[str, Any]] = []
    for rel, content in sorted(payloads.items()):
        target = results_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        results.append(
            {
                "path": rel,
                "sha256": hashlib.sha256(content).hexdigest(),
                "bytes": len(content),
                "status": "new",
            }
        )

    input_digests = {"toy/sub/input.txt": hashlib.sha256(b"original\n").hexdigest()}
    manifest: dict[str, Any] = {
        "manifest_version": 1,
        "job": "toy",
        "git_commit": "a" * 40,
        "inputs_dirty": False,
        "wall_seconds": 0.1,
        "exit_code": 0,
        "timed_out": False,
        "environment": {
            "python": "3.13.4",
            "implementation": "CPython",
            "packages": {"demo-pkg": "1.0.0"},
            "matches_lock": True,
            "cpu_model": "Synthetic CPU",
            "mem_total_mb": 4096,
            "job_python_env": {"PYTHONPATH": "/opt/libs", "PYTHONHASHSEED": "42"},
        },
        "inputs": {
            "files": len(input_digests),
            "directories": ["toy", "toy/sub"],
            "sha256_of_listing": hashlib.sha256(
                json.dumps(input_digests, sort_keys=True).encode()
            ).hexdigest(),
            "digests": input_digests,
        },
        "results": results,
        "stdout_matches_expected": True,
        "expected_sha256_all_ok": None,
        "exact_checks_enforced": True,
        "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
        "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
    }
    if manifest_overrides:
        manifest.update(manifest_overrides)
    (run_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    return run_dir


class VerifyRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)

    def test_clean_run_from_runner_and_synthetic_verify_cleanly(self) -> None:
        """Both a real local run output and synthetic run directory verify with exit 0."""
        spec = toy_job()
        del spec["expect_stdout"]
        repo = make_repo(self.tmp, {"toy": spec})
        out = self.tmp / "real-run"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(run_mod.run("toy", repo, out), 0)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(["verify", str(out)])
        self.assertEqual(rc, 0)
        self.assertIn(
            "verify: OK (2 results, stdout and stderr match, inputs listing matches)", buf.getvalue()
        )

        synth = _build_run_dir(self.tmp, "synth", files={"a.txt": b"one\n"})
        jbuf = io.StringIO()
        with contextlib.redirect_stdout(jbuf):
            rc2 = cli.main(["verify", str(synth), "--json"])
        self.assertEqual(rc2, 0)
        data = json.loads(jbuf.getvalue())
        self.assertTrue(data["verified"])
        self.assertEqual(data["results"], 1)
        self.assertTrue(data["inputs_listing_ok"])

    def test_tampered_missing_extra_and_stream_failures_exit_1(self) -> None:
        """Tampered/missing results, extra files, and altered logs fail with exit 1."""
        base = _build_run_dir(self.tmp, "base")

        tampered = self.tmp / "tampered"
        shutil.copytree(base, tampered)
        (tampered / "results" / "out.txt").write_bytes(b"tampered\n")

        missing = self.tmp / "missing"
        shutil.copytree(base, missing)
        (missing / "results" / "out.txt").unlink()

        extra = self.tmp / "extra"
        shutil.copytree(base, extra)
        (extra / "results" / "rogue.txt").write_bytes(b"rogue\n")

        bad_stdout = self.tmp / "bad-stdout"
        shutil.copytree(base, bad_stdout)
        (bad_stdout / "stdout.txt").write_bytes(b"forged\n")

        bad_stderr = self.tmp / "bad-stderr"
        shutil.copytree(base, bad_stderr)
        (bad_stderr / "stderr.txt").write_bytes(b"forged-err\n")

        bad_inputs = self.tmp / "bad-inputs"
        shutil.copytree(base, bad_inputs)
        m = json.loads((bad_inputs / "manifest.json").read_text(encoding="utf-8"))
        m["inputs"]["digests"]["toy/sub/input.txt"] = "f" * 64
        (bad_inputs / "manifest.json").write_text(json.dumps(m), encoding="utf-8")

        for label, folder in (
            ("tampered", tampered),
            ("missing", missing),
            ("extra", extra),
            ("bad_stdout", bad_stdout),
            ("bad_stderr", bad_stderr),
            ("bad_inputs", bad_inputs),
            ("nonexistent", self.tmp / "no-such-dir"),
        ):
            with self.subTest(case=label), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(verify_mod.main([str(folder)]), 1)

    def test_traversal_path_and_symlink_in_results_are_rejected(self) -> None:
        """Manifest traversal paths and symlinks inside results/ fail with exit 1."""
        outside = self.tmp / "secret.txt"
        outside.write_bytes(b"secret\n")
        outside_sha = hashlib.sha256(b"secret\n").hexdigest()

        for bad_rel in ("../secret.txt", "/etc/passwd", "."):
            bad = _build_run_dir(self.tmp, f"bad-{bad_rel.replace('/', '_').replace('.', 'dot')}", files={})
            m = json.loads((bad / "manifest.json").read_text(encoding="utf-8"))
            m["results"] = [{"path": bad_rel, "sha256": outside_sha, "bytes": 7, "status": "new"}]
            (bad / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
            with self.subTest(bad_rel=bad_rel), contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(verify_mod.main([str(bad)]), 1)

        sym_dir = _build_run_dir(self.tmp, "sym-result", files={})
        link = sym_dir / "results" / "link.txt"
        m = json.loads((sym_dir / "manifest.json").read_text(encoding="utf-8"))
        m["results"] = [{"path": "link.txt", "sha256": outside_sha, "bytes": 7, "status": "new"}]
        (sym_dir / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        try:
            link.symlink_to(outside)
        except OSError:
            # Windows without Developer Mode lacks symlink creation privileges; exercise the guard via mock.
            link.write_bytes(b"secret\n")
            orig_is_symlink = Path.is_symlink

            def fake_is_symlink(self_path: Path) -> bool:
                if self_path == link:
                    return True
                return orig_is_symlink(self_path)

            with (
                mock.patch.object(Path, "is_symlink", fake_is_symlink),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(verify_mod.main([str(sym_dir)]), 1)
        else:
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(verify_mod.main([str(sym_dir)]), 1)

    def test_strict_mode_and_usage_errors(self) -> None:
        """--strict returns 3 on lock mismatch or unenforced checks; bad args exit 2."""
        mismatch = _build_run_dir(self.tmp, "mismatch")
        m = json.loads((mismatch / "manifest.json").read_text(encoding="utf-8"))
        m["environment"]["matches_lock"] = False
        (mismatch / "manifest.json").write_text(json.dumps(m), encoding="utf-8")

        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(verify_mod.main([str(mismatch)]), 0)
            self.assertEqual(verify_mod.main([str(mismatch), "--strict"]), 3)
        self.assertIn("does not match the configured lock", err.getvalue())

        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            verify_mod.main([])
        self.assertEqual(cm.exception.code, 2)

    def test_post_run_error_exits_2_with_and_without_strict(self) -> None:
        """Runs with post_run_error exit 2 (not 0) and do not print verify: OK."""
        post_err = _build_run_dir(
            self.tmp,
            "post-err",
            manifest_overrides={"post_run_error": "mounted data changed during the run"},
        )
        for strict in (False, True):
            out = io.StringIO()
            err = io.StringIO()
            args = [str(post_err), "--strict"] if strict else [str(post_err)]
            with (
                self.subTest(strict=strict),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                rc = verify_mod.main(args)
            self.assertEqual(rc, 2)
            self.assertNotIn("verify: OK", out.getvalue())
            self.assertIn("the run failed after the job ended", err.getvalue())

        jout = io.StringIO()
        with contextlib.redirect_stdout(jout), contextlib.redirect_stderr(io.StringIO()):
            rc_json = verify_mod.main([str(post_err), "--json"])
        self.assertEqual(rc_json, 2)
        summary = json.loads(jout.getvalue())
        self.assertFalse(summary["verified"])
        self.assertEqual(summary["post_run_error"], "mounted data changed during the run")


class DamagedRunFolderTests(unittest.TestCase):
    """Each way to damage a run folder is refused with its own message."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)
        self.run_dir = _build_run_dir(self.tmp)

    def _manifest(self) -> dict[str, Any]:
        return json.loads((self.run_dir / "manifest.json").read_text(encoding="utf-8"))

    def _save(self, manifest: dict[str, Any]) -> None:
        (self.run_dir / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def _assert_refused(self, message: str) -> None:
        with self.assertRaisesRegex(verify_mod.VerifyError, re.escape(message)):
            verify_mod.verify_run_dir(self.run_dir)

    def _assert_symlink_refused(self, name: str, message: str) -> None:
        path = self.run_dir / name
        target = self.run_dir / "target"  # inside the folder, so only the link itself is wrong
        shutil.move(path, target)
        try:
            path.symlink_to(target)
        except OSError:
            # Windows without Developer Mode lacks symlink creation privileges; exercise the guard via mock.
            shutil.copy(target, path)
            is_symlink = Path.is_symlink
            with mock.patch.object(Path, "is_symlink", lambda p: p == path or is_symlink(p)):
                self._assert_refused(message)
        else:
            self._assert_refused(message)

    def test_wrong_manifest_fields(self) -> None:
        cases = [
            ({"results": {}}, "manifest.json missing results list"),
            ({"timed_out": None}, "manifest.json missing boolean timed_out"),
            ({"wall_seconds": True}, "manifest.json missing numeric wall_seconds"),
            ({"git_commit": 7}, "manifest.json missing valid git_commit"),
            ({"post_run_error": 7}, "manifest.json post_run_error must be a string or null"),
            ({"inputs": []}, "manifest.json inputs must be an object"),
            ({"stdout_sha256": "abc"}, "missing or invalid hash for stdout.txt"),
        ]
        clean = self._manifest()
        for change, message in cases:
            with self.subTest(change=change):
                self._save({**clean, **change})
                self._assert_refused(message)

    def test_missing_manifest_fields(self) -> None:
        clean = self._manifest()
        for key, message in (
            ("timed_out", "manifest.json missing boolean timed_out"),
            ("git_commit", "manifest.json missing valid git_commit"),
        ):
            with self.subTest(key=key):
                self._save({k: v for k, v in clean.items() if k != key})
                self._assert_refused(message)

    def test_wrong_inputs_listing(self) -> None:
        clean = self._manifest()
        for change, message in (
            ({"sha256_of_listing": "abc"}, "manifest.json has invalid inputs listing"),
            ({"files": 2}, "manifest.json inputs file count does not match digests"),
        ):
            with self.subTest(change=change):
                self._save({**clean, "inputs": {**clean["inputs"], **change}})
                self._assert_refused(message)

    def test_wrong_result_entries(self) -> None:
        clean = self._manifest()
        entry = clean["results"][0]
        changed = "1 result files missing, unsafe, or changed: "
        for results, message in (
            ([entry, "out.txt"], changed + "['<invalid-entry>']"),
            ([entry, entry], changed + "['out.txt']"),
            ([{**entry, "bytes": entry["bytes"] + 1}], changed + "['out.txt']"),
        ):
            with self.subTest(results=results):
                self._save({**clean, "results": results})
                self._assert_refused(message)

    def test_manifest_that_is_not_utf8(self) -> None:
        (self.run_dir / "manifest.json").write_bytes(b"\xff\xfe{}")
        self._assert_refused("no readable manifest.json (")

    def test_manifest_symlink(self) -> None:
        self._assert_symlink_refused("manifest.json", "unsafe manifest.json path")

    def test_stdout_symlink(self) -> None:
        self._assert_symlink_refused("stdout.txt", "missing file stdout.txt")


if __name__ == "__main__":
    unittest.main()
