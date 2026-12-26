"""A job whose command cannot be started: its exit code, its manifest, and the commands that read it."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any

from reprojob import attest as attest_mod
from reprojob import kaggle as kaggle_mod
from reprojob import run as run_mod
from reprojob import verify as verify_mod
from reprojob.kaggle import DEFAULT_RESULT_DIR
from tests._helpers import FakeKaggle, git, make_repo, toy_job

# Executable bits, but neither a script nor a binary the system can load.
NOT_AN_EXECUTABLE = b"\x00\x01\x02 this is not a program\n"


def _job(command: list[str], **overrides: Any) -> dict[str, Any]:
    job = toy_job(command=command, **overrides)
    del job["expect_stdout"]
    return job


def _add_bad_program(root: Path) -> None:
    bad = root / "toy" / "sub" / "bad.bin"
    bad.write_bytes(NOT_AN_EXECUTABLE)
    bad.chmod(0o755)
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", "add a file that cannot be executed")


@unittest.skipUnless(os.name == "posix", "an executable file without a valid format is a POSIX case")
class LaunchErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)
        self.root = make_repo(
            self.tmp,
            {
                "bad-format": _job(["./bad.bin"]),
                # job.py is a file, so a path below it is "not a directory".
                "not-a-dir": _job(["./job.py/run"]),
                "missing": _job(["./no-such-program"]),
                "own-126": _job(["{python}", "-c", "import sys; sys.exit(126)"]),
            },
        )
        _add_bad_program(self.root)

    def _run(self, job: str) -> tuple[int, dict[str, Any], Path, str]:
        out = self.tmp / f"out-{job}"
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            code = run_mod.run(job, self.root, out)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        return code, manifest, out, printed.getvalue()

    def test_an_executable_without_a_valid_format_exits_126_with_the_reason(self) -> None:
        code, m, out, printed = self._run("bad-format")
        self.assertEqual(code, run_mod.CANNOT_START_EXIT)
        self.assertEqual(code, 126)
        self.assertEqual(m["exit_code"], 126)
        self.assertEqual(m["launch_error"], "Exec format error (ENOEXEC)")
        self.assertFalse(m["timed_out"])
        self.assertIsNone(m["post_run_error"])
        self.assertIn("could not be started: Exec format error", printed)
        self.assertIn("failed to execute './bad.bin'", (out / "stderr.txt").read_text(encoding="utf-8"))

    def test_a_path_below_a_file_exits_126_and_not_2(self) -> None:
        code, m, _, _ = self._run("not-a-dir")
        self.assertEqual(code, 126)
        self.assertEqual(m["launch_error"], "Not a directory (ENOTDIR)")

    def test_a_missing_command_keeps_127_and_records_why(self) -> None:
        code, m, _, _ = self._run("missing")
        self.assertEqual(code, run_mod.NOT_FOUND_EXIT)
        self.assertEqual(code, 127)
        self.assertEqual(m["launch_error"], "No such file or directory (ENOENT)")

    def test_the_reason_names_no_path(self) -> None:
        _, m, _, _ = self._run("missing")
        self.assertNotIn(str(self.tmp), m["launch_error"])
        self.assertNotIn("no-such-program", m["launch_error"])

    def test_a_job_that_returns_126_itself_has_no_launch_error(self) -> None:
        code, m, _, _ = self._run("own-126")
        self.assertEqual(code, 126)
        self.assertIsNone(m["launch_error"])

    def test_a_spec_error_is_still_2(self) -> None:
        (self.root / "jobs" / "broken.json").write_text('{"description": "x"}', encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(run_mod.main(["broken", "--root", str(self.root)]), 2)

    def test_the_command_line_exits_with_126(self) -> None:
        out = self.tmp / "cli-out"
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = run_mod.main(["bad-format", "--root", str(self.root), "--out", str(out)])
        self.assertEqual(code, 126)

    def test_verify_counts_the_run_as_failed(self) -> None:
        _, _, out, _ = self._run("bad-format")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(err):
            code = verify_mod.verify_run(out)
        self.assertEqual(code, verify_mod.POST_RUN_ERROR_EXIT)
        self.assertNotIn("verify: OK", printed.getvalue())
        self.assertIn("the job's command could not be started: Exec format error", err.getvalue())

        with contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()):
            verify_mod.verify_run(out, as_json=True)
        summary = json.loads(printed.getvalue())
        self.assertFalse(summary["verified"])
        self.assertEqual(summary["launch_error"], "Exec format error (ENOEXEC)")

    def test_verify_refuses_a_launch_error_that_is_not_text(self) -> None:
        _, m, out, _ = self._run("bad-format")
        m["launch_error"] = 8
        (out / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(verify_mod.verify_run(out), 1)
        self.assertIn("launch_error must be a string or null", err.getvalue())

    def test_verify_accepts_a_manifest_from_before_launch_error(self) -> None:
        _, m, out, _ = self._run("own-126")
        del m["launch_error"]
        (out / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as printed, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(verify_mod.verify_run(out), 0)
        self.assertIn("verify: OK", printed.getvalue())

    def test_attest_refuses_the_run_and_writes_nothing(self) -> None:
        _, _, out, _ = self._run("bad-format")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = attest_mod.attest_run(out)
        self.assertEqual(code, attest_mod.POST_RUN_ERROR_EXIT)
        self.assertIn("refusing to attest: the job's command could not be started", err.getvalue())
        self.assertFalse((out / attest_mod.STATEMENT_FILE).exists())
        self.assertFalse((out / attest_mod.PREDICATE_FILE).exists())


@unittest.skipUnless(os.name == "posix", "an executable file without a valid format is a POSIX case")
class KaggleLaunchErrorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = make_repo(
            self.tmp, {"bad": _job(["./bad.bin"], kaggle={"timeout_minutes": 5})}
        )
        _add_bad_program(self.root)

    def test_collect_reports_the_job_that_could_not_start(self) -> None:
        fake = FakeKaggle(self.tmp)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(kaggle_mod.submit("bad", fake, self.root), 0)
        got = self.tmp / "got"
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = kaggle_mod.collect("bad", fake, got, None, root=self.root)
        self.assertEqual(code, 126)
        self.assertIn("the job's command could not be started: Exec format error", err.getvalue())
        m = json.loads((got / DEFAULT_RESULT_DIR / "manifest.json").read_text(encoding="utf-8"))
        boot = json.loads((got / "kaggle_bootstrap.json").read_text(encoding="utf-8"))
        self.assertEqual((m["exit_code"], boot["run_job_exit"]), (126, 126))

    def test_a_downloaded_launch_error_with_exit_code_0_does_not_pass(self) -> None:
        fake = FakeKaggle(self.tmp)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(kaggle_mod.submit("bad", fake, self.root), 0)
            got = self.tmp / "got"
            kaggle_mod.collect("bad", fake, got, None, root=self.root)
        boot_p = got / "kaggle_bootstrap.json"
        boot = json.loads(boot_p.read_text(encoding="utf-8"))
        boot["run_job_exit"] = 0
        boot_p.write_text(json.dumps(boot), encoding="utf-8")
        man_p = got / DEFAULT_RESULT_DIR / "manifest.json"
        man = json.loads(man_p.read_text(encoding="utf-8"))
        man["exit_code"] = 0
        man_p.write_text(json.dumps(man), encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            code = kaggle_mod.verify(got)
        self.assertEqual(code, kaggle_mod.POST_RUN_ERROR_EXIT)
        self.assertIn("the job's command could not be started", err.getvalue())


if __name__ == "__main__":
    unittest.main()
