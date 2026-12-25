"""Tests for ``reprojob run --strict``: a run fails when nothing proves it matched its lock."""

from __future__ import annotations

import importlib.metadata
import io
import json
import platform
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any

from reprojob import run as run_mod
from reprojob.config import LockConfig
from reprojob.verify import unenforced_problems
from tests._helpers import make_repo, toy_job

INSTALLED = importlib.metadata.version("reprojob")
PY_PREFIX = f"{sys.version_info.major}.{sys.version_info.minor}."
LOCK = "locks/requirements.lock"


def _lock(**overrides: Any) -> dict[str, Any]:
    lock: dict[str, Any] = {"file": LOCK, "python_prefix": PY_PREFIX, "packages": ["reprojob"]}
    lock.update(overrides)
    return lock


class StrictRunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)
        self.root = make_repo(
            self.tmp,
            {
                "no-lock": toy_job(),
                "matches": toy_job(lock=_lock()),
                "other-python": toy_job(lock=_lock(python_prefix="9.99.")),
                "other-package": toy_job(lock=_lock(packages=["reprojob", "not-installed-pkg"])),
                "fails": toy_job(command=["{python}", "job.py", "7"], lock=_lock(python_prefix="9.99.")),
                "differs": toy_job(expect_stdout="toy/sub/input.txt"),
                "sleeps": toy_job(command=["{python}", "-c", "import time; time.sleep(30)"]),
                "via-shell": toy_job(command=["sh", "-c", "echo hello from the toy job"], lock=_lock()),
                "named-python": toy_job(command=[sys.executable, "job.py"], lock=_lock()),
            },
            lock_content=f"reprojob=={INSTALLED}\nnot-installed-pkg==1.0\n",
            lock_relpath=LOCK,
        )
        self.count = 0

    def _run(self, job: str, **kwargs: Any) -> tuple[int, dict[str, Any], str]:
        self.count += 1
        out = self.tmp / f"out{self.count}"
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_mod.run(job, self.root, out, **kwargs)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        return code, manifest, buf.getvalue()

    def test_without_the_flag_nothing_changes(self) -> None:
        for job in ("no-lock", "other-python", "other-package"):
            code, m, _ = self._run(job)
            self.assertEqual(code, 0, job)
            self.assertFalse(m["strict"])
            self.assertIsNone(m["strict_lock_problems"])

    def _shim_job(self, files: dict[str, str], **overrides: Any) -> None:
        """Commit a job whose PYTHONPATH holds ``files``."""
        shim = self.root / "toy" / "sub" / "shim"
        for name, text in files.items():
            (shim / name).parent.mkdir(parents=True, exist_ok=True)
            (shim / name).write_text(text, encoding="utf-8")
        job = toy_job(env={"PYTHONPATH": "shim"}, lock=_lock(), **overrides)
        (self.root / "jobs" / "shim.json").write_text(json.dumps(job), encoding="utf-8")

    def test_a_module_on_the_jobs_path_cannot_change_the_recorded_python(self) -> None:
        fake = (
            "def python_version():\n    return '9.9.9'\n"
            "def python_implementation():\n    return 'FAKE'\n"
        )
        self._shim_job({"platform.py": fake})
        code, m, _ = self._run("shim")
        env = m["environment"]
        self.assertEqual(code, 0)
        self.assertEqual(env["python"], platform.python_version())
        self.assertEqual(env["implementation"], platform.python_implementation())
        self.assertEqual(env["python_seen_by_job"], {"python": "9.9.9", "implementation": "FAKE"})
        self.assertEqual(env["packages"], {"reprojob": INSTALLED})
        self.assertTrue(env["matches_lock"])
        code, m, out = self._run("shim", strict=True)
        self.assertEqual((code, m["strict_lock_problems"]), (4, ["interpreter_mismatch"]))
        self.assertIn("interpreter_mismatch", out)

    def test_a_shim_cannot_pass_a_lock_for_another_python(self) -> None:
        self._shim_job({"platform.py": "python_version = lambda: '9.99.1'\n"
                                       "python_implementation = lambda: 'CPython'\n"})
        path = self.root / "jobs" / "shim.json"
        job = json.loads(path.read_text(encoding="utf-8"))
        job["lock"]["python_prefix"] = "9.99."
        path.write_text(json.dumps(job), encoding="utf-8")
        _, m, _ = self._run("shim")
        self.assertFalse(m["environment"]["matches_lock"])

    def test_modules_the_probe_uses_come_from_the_standard_library(self) -> None:
        poison = "raise RuntimeError('loaded from the path of the job')\n"
        names = ["json/__init__.py", "importlib/__init__.py", "email/__init__.py", "csv.py", "zipfile.py"]
        self._shim_job(dict.fromkeys(names, poison))
        code, m, _ = self._run("shim", strict=True)
        env = m["environment"]
        self.assertEqual(env["python"], platform.python_version())
        self.assertEqual(env["packages"], {"reprojob": INSTALLED})
        self.assertNotIn("package:reprojob", m["strict_lock_problems"])

    def test_startup_code_on_the_jobs_path_cannot_change_the_recorded_python(self) -> None:
        self._shim_job({"sitecustomize.py": "import platform\n"
                                            "platform.python_version = lambda: '9.9.9'\n"
                                            "import sys\nsys.version_info = (9, 9, 9)\n"})
        _, m, _ = self._run("shim")
        self.assertEqual(m["environment"]["python"], platform.python_version())

    def test_a_module_that_breaks_is_reported_and_the_python_is_still_recorded(self) -> None:
        for text in ("", "import os\nos._exit(0)\n", "raise SystemExit\n", "print('noise')\n"):
            with self.subTest(text=text):
                self._shim_job({"platform.py": text})
                code, m, _ = self._run("shim", strict=True)
                self.assertEqual(code, 4)
                self.assertIn("interpreter_mismatch", m["strict_lock_problems"])
                self.assertEqual(m["environment"]["python"], platform.python_version())
                self.assertEqual(
                    m["environment"]["python_seen_by_job"], {"python": None, "implementation": None}
                )

    def test_verify_warns_when_the_job_saw_another_python(self) -> None:
        self._shim_job({"platform.py": "python_version = python_implementation = lambda: 'X'\n"})
        _, m, _ = self._run("shim")
        self.assertEqual(
            unenforced_problems(m, m["environment"]),
            ["the runtime environment made the job see another Python than the interpreter it ran on"],
        )

    def test_nothing_is_reported_without_a_shim(self) -> None:
        _, m, _ = self._run("matches")
        self.assertIsNone(m["environment"]["python_seen_by_job"])

    def test_a_matching_lock_passes(self) -> None:
        code, m, out = self._run("matches", strict=True)
        self.assertEqual(code, 0)
        self.assertTrue(m["environment"]["matches_lock"])
        self.assertEqual((m["strict"], m["strict_lock_problems"]), (True, []))
        self.assertNotIn("strict", out)

    def test_no_lock_file_fails(self) -> None:
        code, m, out = self._run("no-lock", strict=True)
        self.assertEqual(code, run_mod.STRICT_LOCK_EXIT)
        self.assertEqual(m["exit_code"], run_mod.STRICT_LOCK_EXIT)
        self.assertEqual(m["strict_lock_problems"], ["no_lock_file"])
        self.assertIn("strict lock check failed: no_lock_file", out)

    def test_a_different_python_fails(self) -> None:
        code, m, _ = self._run("other-python", strict=True)
        self.assertEqual(code, run_mod.STRICT_LOCK_EXIT)
        self.assertEqual(m["strict_lock_problems"], ["python"])
        self.assertFalse(m["environment"]["matches_lock"])

    def test_a_different_package_version_fails(self) -> None:
        code, m, _ = self._run("other-package", strict=True)
        self.assertEqual(code, run_mod.STRICT_LOCK_EXIT)
        self.assertEqual(m["strict_lock_problems"], ["package:not-installed-pkg"])

    def test_a_command_that_is_not_a_python_fails(self) -> None:
        # The probe can only check reprojob's own Python here, which proves nothing about the job's.
        code, m, _ = self._run("via-shell", strict=True)
        self.assertEqual(code, run_mod.STRICT_LOCK_EXIT)
        self.assertEqual(m["strict_lock_problems"], ["interpreter_unknown"])
        self.assertTrue(m["environment"]["matches_lock"])  # matches_lock itself is unchanged
        self.assertEqual(self._run("via-shell")[0], 0)

    def test_a_python_named_by_path_passes(self) -> None:
        code, m, _ = self._run("named-python", strict=True)
        self.assertEqual((code, m["strict_lock_problems"]), (0, []))

    def test_the_jobs_own_failure_keeps_its_code(self) -> None:
        code, m, _ = self._run("fails", strict=True)
        self.assertEqual(code, 7)
        self.assertEqual(m["exit_code"], 7)
        self.assertEqual(m["strict_lock_problems"], ["python"])

    def test_a_timeout_keeps_its_code(self) -> None:
        code, m, _ = self._run("sleeps", strict=True, timeout_seconds=1)
        self.assertEqual(code, run_mod.TIMEOUT_EXIT)
        self.assertTrue(m["timed_out"])
        self.assertEqual(m["strict_lock_problems"], ["no_lock_file"])

    def test_an_exact_check_without_a_lock_ends_with_the_strict_code(self) -> None:
        # Without --strict this is 3; with it, nothing proves the comparison meant anything.
        self.assertEqual(self._run("differs")[0], run_mod.MISMATCH_EXIT)
        code, m, _ = self._run("differs", strict=True)
        self.assertEqual(code, run_mod.STRICT_LOCK_EXIT)
        self.assertFalse(m["stdout_matches_expected"])

    def test_the_cli_flag(self) -> None:
        args = ["no-lock", "--root", str(self.root), "--out", str(self.tmp / "cli")]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run_mod.main(args), 0)
            args[-1] = str(self.tmp / "cli-strict")
            self.assertEqual(run_mod.main([*args, "--strict"]), run_mod.STRICT_LOCK_EXIT)

    def test_the_strict_code_is_apart_from_the_others(self) -> None:
        others = {0, 2, run_mod.MISMATCH_EXIT, run_mod.TIMEOUT_EXIT, 75}
        self.assertNotIn(run_mod.STRICT_LOCK_EXIT, others)


class StrictLockProblemsTest(unittest.TestCase):
    def _env(self, **overrides: Any) -> dict[str, Any]:
        env: dict[str, Any] = {
            "python": platform.python_version(),
            "implementation": platform.python_implementation(),
            "packages": {"a": "1.0"},
            "lock_packages": {"a": "1.0"},
        }
        env.update(overrides)
        return env

    def test_cases(self) -> None:
        cfg = LockConfig(file=LOCK, python_prefix=PY_PREFIX)
        problems = run_mod.strict_lock_problems
        self.assertEqual(problems(self._env(), cfg), [])
        self.assertEqual(problems(self._env(implementation="PyPy"), cfg), ["implementation"])
        self.assertEqual(
            problems(self._env(python=None), cfg), ["interpreter_probe_failed"]
        )
        self.assertEqual(problems(self._env(lock_packages={}), cfg), ["no_checked_packages"])
        # A package listed in lock.packages but not pinned in the lock file.
        self.assertEqual(
            problems(self._env(packages={"a": "1.0"}, lock_packages={"a": None}), cfg),
            ["package:a"],
        )
        self.assertEqual(
            problems(self._env(python="9.99.0", packages={"a": "2.0"}), cfg),
            ["python", "package:a"],
        )
        # Without python_prefix only the implementation is compared.
        no_prefix = LockConfig(file=LOCK)
        self.assertEqual(problems(self._env(python="9.99.0"), no_prefix), [])
        self.assertEqual(problems(self._env(), cfg, ["bash", "-c", "x"]), ["interpreter_unknown"])
        self.assertEqual(problems(self._env(), cfg, ["{python}", "x.py"]), [])
        self.assertEqual(problems(self._env(), cfg, [".venv/bin/python3.12", "x.py"]), [])
        no_file = LockConfig(python_prefix=PY_PREFIX)
        self.assertEqual(problems(self._env(lock_packages={}), no_file), ["no_lock_file"])


if __name__ == "__main__":
    unittest.main()
