"""Tests for reprojob.run (job validation, isolated execution, locks, and data mounting)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from reprojob import run as run_mod
from reprojob.config import ConfigError, DataConfig, LockConfig, ReprojobConfig
from tests._helpers import as_lock_match, git, make_repo, toy_job

REPO = Path(__file__).resolve().parent.parent
_PROC_ROOT = Path("/proc")


def _pid_is_alive(pid: int, *, proc_root: Path = _PROC_ROOT) -> bool:
    """Return True while ``pid`` is running, treating Linux zombies as dead.

    Reads ``<proc_root>/<pid>/status`` when it exists so unreaped zombies
    (``State: Z`` or ``State: X``) in containers whose PID 1 does not reap
    orphans count as dead even though ``os.kill(pid, 0)`` still succeeds.
    Falls back to ``os.kill(pid, 0)`` when the procfs status file does not exist.
    """
    status_path = proc_root / str(pid) / "status"
    try:
        status_text = status_path.read_text(encoding="utf-8", errors="replace")
    except ProcessLookupError:
        return False
    except OSError:
        pass
    else:
        for line in status_text.splitlines():
            if line.startswith("State:"):
                state = line.split(":", 1)[1].strip()
                return state[:1] not in {"Z", "X"}
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class LoadJobTest(unittest.TestCase):
    def test_example_jobs_are_valid_and_smoke_runs(self) -> None:
        jobs_dir = REPO / "examples" / "jobs"
        jobs = sorted(jobs_dir.glob("*.json"))
        self.assertTrue(jobs)
        for p in jobs:
            spec, _ = run_mod.load_job(p.stem, jobs_dir)
            for rel in spec["paths"]:
                self.assertTrue((REPO / rel).exists(), f"{p.name}: {rel} missing")
            self.assertTrue((REPO / spec["workdir"]).is_dir(), f"{p.name}: workdir missing")
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "smoke-out"
            rc = run_mod.run("smoke", REPO, out, jobs_dir=jobs_dir)
            self.assertEqual(rc, 0)
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            self.assertTrue(manifest["stdout_matches_expected"])
            self.assertEqual(
                [r["path"] for r in manifest["results"]], ["examples/scripts/summary.json"]
            )

    def test_bad_job_files_are_refused(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            cases = {
                "escape": toy_job(paths=["../outside"]),
                "absolute": toy_job(paths=["/etc"]),
                "gitdir": toy_job(paths=[".git"]),
                "dot": toy_job(paths=["."]),
                "outside": toy_job(workdir="elsewhere"),
                "unknown": {**toy_job(), "shell": "rm -rf /"},
                "nocmd": toy_job(command=[]),
                "longtime": toy_job(timeout_minutes=721),
                "boolean": toy_job(timeout_minutes=True),
                "expect": toy_job(expect_stdout="other/file.txt"),
            }
            for name, spec in cases.items():
                (d / f"{name}.json").write_text(json.dumps(spec), encoding="utf-8")
                with self.assertRaises(run_mod.JobError, msg=name):
                    run_mod.load_job(name, d)
            for bad in ("UPPER", "../x", "a b", ""):
                with self.assertRaises(run_mod.JobError):
                    run_mod.load_job(bad, d)

    def test_safe_relpath_rejects_dot_and_empty(self) -> None:
        """safe_relpath rejects '.', './', and empty paths."""
        for bad in ("", ".", "./", "./.", "/etc/passwd", "../x", "a/../b", ".git", "a\\b", "~/x"):
            with self.subTest(bad=bad), self.assertRaises(run_mod.JobError):
                run_mod.safe_relpath(bad, "paths")
        self.assertEqual(run_mod.safe_relpath("toy/sub", "paths"), "toy/sub")
        self.assertEqual(run_mod.safe_relpath("./toy/sub", "paths"), "toy/sub")


class RunJobTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = as_lock_match(True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_results_manifest_and_untouched_checkout(self) -> None:
        lock_text = "demo-pkg==1.2.3\n"
        cfg_toml = '[lock]\nfile = "locks/requirements.lock"\npackages = ["demo-pkg"]\n'
        root = make_repo(
            self.tmp, {"toy": toy_job()}, config_toml=cfg_toml, lock_content=lock_text
        )
        out = self.tmp / "out"
        self.assertEqual(run_mod.run("toy", root, out), 0)
        self.assertEqual(
            (root / "toy" / "sub" / "input.txt").read_text(encoding="utf-8"), "original\n"
        )
        self.assertEqual(git(root, "status", "--porcelain"), "")
        m = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        got = {r["path"]: r["status"] for r in m["results"]}
        self.assertEqual(got, {"toy/sub/made.txt": "new", "toy/sub/input.txt": "changed"})
        self.assertEqual(m["results_excluded"], 1)
        self.assertTrue(m["stdout_matches_expected"])
        self.assertEqual(m["git_commit"], git(root, "rev-parse", "HEAD").strip())
        self.assertFalse(m["inputs_dirty"])
        self.assertEqual(m["environment"]["lock_packages"], {"demo-pkg": "1.2.3"})
        for r in m["results"]:
            self.assertEqual(run_mod.sha256_file(out / "results" / r["path"]), r["sha256"])
        self.assertFalse((out / "work").exists())

    def test_exit_codes(self) -> None:
        sleeps = toy_job(command=["{python}", "-c", "import time; time.sleep(30)"])
        del sleeps["expect_stdout"]
        root = make_repo(
            self.tmp,
            {
                "fails": toy_job(command=["{python}", "job.py", "7"]),
                "differs": toy_job(expect_stdout="toy/sub/input.txt"),
                "sleeps": sleeps,
            },
        )
        self.assertEqual(run_mod.run("fails", root, self.tmp / "o1"), 7)
        self.assertEqual(run_mod.run("differs", root, self.tmp / "o2"), run_mod.MISMATCH_EXIT)
        self.assertFalse(
            json.loads((self.tmp / "o2" / "manifest.json").read_text(encoding="utf-8"))[
                "stdout_matches_expected"
            ]
        )
        self.assertEqual(
            run_mod.run("sleeps", root, self.tmp / "o3", timeout_seconds=1),
            run_mod.TIMEOUT_EXIT,
        )
        self.assertTrue(
            json.loads((self.tmp / "o3" / "manifest.json").read_text(encoding="utf-8"))[
                "timed_out"
            ]
        )

    def test_expected_hashes(self) -> None:
        made = "toy/sub/made.txt"
        good = hashlib.sha256(b"made\n").hexdigest()
        root = make_repo(
            self.tmp,
            {
                "good": toy_job(expect_sha256={made: good}),
                "bad": toy_job(expect_sha256={made: "0" * 64}),
                "absent": toy_job(expect_sha256={"toy/sub/never.txt": good}),
            },
        )
        self.assertEqual(run_mod.run("good", root, self.tmp / "g"), 0)
        m = json.loads((self.tmp / "g" / "manifest.json").read_text(encoding="utf-8"))
        self.assertTrue(m["expected_sha256_all_ok"])
        self.assertIn(made, [r["path"] for r in m["results"]])
        self.assertEqual(run_mod.run("bad", root, self.tmp / "b"), run_mod.MISMATCH_EXIT)
        self.assertEqual(run_mod.run("absent", root, self.tmp / "a"), run_mod.MISMATCH_EXIT)
        m = json.loads((self.tmp / "a" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["expected_sha256"]["toy/sub/never.txt"]["got"], None)
        (self.tmp / "x.json").write_text(
            json.dumps(toy_job(expect_sha256={made: "ABC"})), encoding="utf-8"
        )
        with self.assertRaises(run_mod.JobError):
            run_mod.load_job("x", self.tmp)

    def test_exact_checks_are_recorded_but_not_enforced_outside_lock(self) -> None:
        root = make_repo(
            self.tmp,
            {
                "differs": toy_job(
                    expect_stdout="toy/sub/input.txt",
                    expect_sha256={"toy/sub/made.txt": "0" * 64},
                )
            },
        )
        with as_lock_match(False):
            self.assertEqual(run_mod.run("differs", root, self.tmp / "o"), 0)
        m = json.loads((self.tmp / "o" / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(
            (
                m["stdout_matches_expected"],
                m["expected_sha256_all_ok"],
                m["exact_checks_enforced"],
            ),
            (False, False, False),
        )
        with as_lock_match(None):  # no lock configured: enforced
            self.assertEqual(
                run_mod.run("differs", root, self.tmp / "o2"), run_mod.MISMATCH_EXIT
            )

    def test_refuses_a_non_empty_output_directory(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        (self.tmp / "out").mkdir()
        (self.tmp / "out" / "old.txt").write_text("x", encoding="utf-8")
        self.assertEqual(
            run_mod.main(["toy", "--root", str(root), "--out", str(self.tmp / "out")]), 2
        )


class ConfigurableLockAndDataMountTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_configurable_lock_and_data_sources(self) -> None:
        """Lockfile, packages, python_prefix, and data sources come from config or job spec."""
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}."
        root = make_repo(
            self.tmp,
            {
                "custom-lock": toy_job(
                    lock={
                        "file": "locks/custom.lock",
                        "python_prefix": py_ver,
                        "packages": ["reprojob"],
                    }
                ),
                "mismatch-lock": toy_job(
                    expect_stdout="toy/sub/input.txt",
                    lock={"python_prefix": "9.99."},
                ),
                "job-allowed-data": toy_job(
                    allowed_data_branches=["sample-branch"],
                    data_branches=["sample-branch"],
                ),
            },
            lock_content="reprojob==0.1.0\n",
            lock_relpath="locks/custom.lock",
        )
        env_match = run_mod.environment(
            root,
            sys.executable,
            LockConfig(file="locks/custom.lock", python_prefix=py_ver, packages=("reprojob",)),
        )
        self.assertTrue(env_match["matches_lock"])
        self.assertEqual(env_match["packages"]["reprojob"], "0.1.0")
        self.assertEqual(env_match["lock_python_prefix"], py_ver)

        # Job with mismatched python_prefix records mismatch without enforcing
        rc = run_mod.run("mismatch-lock", root, self.tmp / "out-mismatch")
        self.assertEqual(rc, 0)
        m = json.loads(
            (self.tmp / "out-mismatch" / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertFalse(m["environment"]["matches_lock"])
        self.assertFalse(m["exact_checks_enforced"])
        self.assertFalse(m["stdout_matches_expected"])

        # Per-job allowed_data_branches is honored when config has no allowlist
        spec, _ = run_mod.load_job("job-allowed-data", root / "jobs")
        self.assertEqual(spec["data_branches"], ["sample-branch"])

    def test_data_mount_avoids_full_copy_by_default(self) -> None:
        """Default data_mode='symlink' mounts data branches without copying files."""
        script = (
            "import os, pathlib\n"
            "p = pathlib.Path('../../data-in/sample-data')\n"
            "print('islink=' + str(os.path.islink(p)))\n"
            "print((p / 'values.csv').read_text().strip())\n"
        )
        job_spec = toy_job(data_branches=["sample-data"], command=["{python}", "-c", script])
        del job_spec["expect_stdout"]
        cfg = ReprojobConfig(data=DataConfig(allowed_branches=("sample-data",)))
        root = make_repo(self.tmp, {"d": job_spec})
        data_branch = root / "data-in" / "sample-data"
        data_branch.mkdir(parents=True)
        (data_branch / "values.csv").write_text("10,20\n", encoding="utf-8")
        (data_branch / run_mod.COMMIT_MARKER).write_text("a" * 40 + "\n", encoding="utf-8")
        run_mod.write_data_inventory(root / "data-in", "sample-data", "a" * 40)

        out_sym = self.tmp / "out-symlink"
        self.assertEqual(
            run_mod.run("d", root, out_sym, keep_work=True, config=cfg), 0
        )
        self.assertTrue(os.path.islink(out_sym / "work" / "data-in" / "sample-data"))
        self.assertIn("islink=True", (out_sym / "stdout.txt").read_text(encoding="utf-8"))
        self.assertIn("10,20", (out_sym / "stdout.txt").read_text(encoding="utf-8"))

        # Cleanup (keep_work=False) removes only the symlink and preserves source data
        out_clean = self.tmp / "out-clean"
        self.assertEqual(run_mod.run("d", root, out_clean, config=cfg), 0)
        self.assertTrue((data_branch / "values.csv").is_file())

        # Hardlink and copy modes also work when requested
        out_hl = self.tmp / "out-hardlink"
        self.assertEqual(
            run_mod.run("d", root, out_hl, keep_work=True, config=cfg, data_mode="hardlink"), 0
        )
        self.assertFalse(os.path.islink(out_hl / "work" / "data-in" / "sample-data"))
        self.assertEqual(
            os.stat(data_branch / "values.csv").st_ino,
            os.stat(out_hl / "work" / "data-in" / "sample-data" / "values.csv").st_ino,
        )

        out_cp = self.tmp / "out-copy"
        self.assertEqual(
            run_mod.run("d", root, out_cp, keep_work=True, config=cfg, data_mode="copy"), 0
        )
        self.assertNotEqual(
            os.stat(data_branch / "values.csv").st_ino,
            os.stat(out_cp / "work" / "data-in" / "sample-data" / "values.csv").st_ino,
        )


class RegressionFixesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_run_rejects_out_inside_input_paths(self) -> None:
        """An --out directory equal to or inside spec['paths'] raises JobError / exit 2."""
        root = make_repo(self.tmp, {"toy": toy_job()})
        with self.assertRaises(run_mod.JobError):
            run_mod.run("toy", root, root / "toy" / "nested-out")
        self.assertFalse((root / "toy" / "nested-out").exists())
        self.assertEqual(
            run_mod.main(["toy", "--root", str(root), "--out", str(root / "toy")]), 2
        )

    def test_lockfile_missing_unpinned_and_extras(self) -> None:
        """Missing lockfile fails; unpinned package fails match; extras pins parsed."""
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}."
        root = make_repo(
            self.tmp,
            {
                "missing-lock": toy_job(
                    lock={
                        "file": "locks/nonexistent.lock",
                        "python_prefix": py_ver,
                        "packages": ["reprojob"],
                    }
                ),
                "unpinned-pkg": toy_job(
                    expect_stdout="toy/sub/input.txt",
                    lock={
                        "file": "locks/req.lock",
                        "python_prefix": py_ver,
                        "packages": ["reprojob", "nonexistent-pkg-xyz"],
                    },
                ),
            },
            lock_content="reprojob[dev]==0.1.0\n",
            lock_relpath="locks/req.lock",
        )
        # (c) extras pin parsed
        pins = run_mod.lock_pins(root, "locks/req.lock")
        self.assertEqual(pins, {"reprojob": "0.1.0"})

        # (a) missing configured lockfile raises JobError (exit 2)
        with self.assertRaises(run_mod.JobError):
            run_mod.run("missing-lock", root, self.tmp / "out-missing")
        self.assertEqual(
            run_mod.main(["missing-lock", "--root", str(root), "--out", str(self.tmp / "out-m2")]),
            2,
        )

        # (b) unpinned package in lock.packages must make matches_lock=False
        rc = run_mod.run("unpinned-pkg", root, self.tmp / "out-unpinned")
        self.assertEqual(rc, 0)
        m = json.loads((self.tmp / "out-unpinned" / "manifest.json").read_text(encoding="utf-8"))
        self.assertFalse(m["environment"]["matches_lock"])
        self.assertFalse(m["exact_checks_enforced"])

    def test_copy_inputs_rejects_external_and_dangling_symlinks(self) -> None:
        """Symlinks inside input paths raise JobError / exit 2 without traceback."""
        root_ext = make_repo(self.tmp / "ext", {"toy": toy_job()})
        (root_ext / "toy" / "leak").symlink_to("/etc/hostname")
        with self.assertRaises(run_mod.JobError):
            run_mod.run("toy", root_ext, self.tmp / "out-ext")

        root_dang = make_repo(self.tmp / "dang", {"toy": toy_job()})
        (root_dang / "toy" / "dangling").symlink_to("/nonexistent/target/xyz")
        with self.assertRaises(run_mod.JobError):
            run_mod.run("toy", root_dang, self.tmp / "out-dang")
        self.assertEqual(
            run_mod.main(["toy", "--root", str(root_dang), "--out", str(self.tmp / "out-d2")]), 2
        )

    def test_mount_data_rejects_unsafe_data_dir(self) -> None:
        """Unsafe data_dir is rejected in mount_data() and config_from_dict()."""
        ext = self.tmp / "ext29" / "b1"
        ext.mkdir(parents=True)
        (ext / run_mod.COMMIT_MARKER).write_text("a" * 40 + "\n", encoding="utf-8")
        (ext / "secret.txt").write_text("SECRET\n", encoding="utf-8")

        root = make_repo(
            self.tmp / "proj",
            {"d": toy_job(allowed_data_branches=["b1"], data_branches=["b1"])},
        )
        with self.assertRaises(run_mod.JobError):
            run_mod.mount_data(root, ["b1"], self.tmp / "w", data_dir="../ext29")

        (root / "reprojob.toml").write_text(
            '[data]\ndir = "../ext29"\nallowed_branches = ["b1"]\n', encoding="utf-8"
        )
        with self.assertRaises(ConfigError):
            run_mod.load_config(root)

    def test_data_modes_consistent_inputs_results_and_relative_symlinks(self) -> None:
        """Inputs.files, results, and internal symlinks are consistent across data modes."""
        script = (
            "import os, pathlib\n"
            "p = pathlib.Path('../../data-in/b1')\n"
            "print('link_ok=' + str((p / 'link.txt').exists()))\n"
            "print((p / 'link.txt').read_text().strip())\n"
        )
        job = toy_job(data_branches=["b1"], command=["{python}", "-c", script])
        del job["expect_stdout"]
        del job["results_exclude"]
        cfg = ReprojobConfig(data=DataConfig(allowed_branches=("b1",)))
        root = make_repo(self.tmp, {"m": job})
        b1 = root / "data-in" / "b1"
        b1.mkdir(parents=True)
        (b1 / "a.txt").write_text("hello-data\n", encoding="utf-8")
        (b1 / "link.txt").symlink_to("a.txt")
        (b1 / run_mod.COMMIT_MARKER).write_text("a" * 40 + "\n", encoding="utf-8")
        run_mod.write_data_inventory(root / "data-in", "b1", "a" * 40)

        manifests = {}
        for mode in ("symlink", "hardlink", "copy"):
            out = self.tmp / f"out-{mode}"
            with mock.patch("reprojob.run.snapshot", wraps=run_mod.snapshot) as snap_spy:
                rc = run_mod.run("m", root, out, config=cfg, data_mode=mode)
                self.assertEqual(rc, 0)
                # snapshot() should be called cleanly without re-hashing data-in
                self.assertEqual(snap_spy.call_count, 2)
            manifests[mode] = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            stdout = (out / "stdout.txt").read_text(encoding="utf-8")
            self.assertIn("link_ok=True", stdout)
            self.assertIn("hello-data", stdout)
            self.assertEqual(manifests[mode]["results"], [])

        self.assertEqual(
            manifests["symlink"]["inputs"],
            manifests["hardlink"]["inputs"],
        )
        self.assertEqual(
            manifests["symlink"]["inputs"],
            manifests["copy"]["inputs"],
        )

    def test_default_out_back_to_back_and_concurrent_runs(self) -> None:
        """Omitted --out succeeds for back-to-back and concurrent runs within 1 s."""
        fast_job = toy_job(command=["{python}", "-c", "print('fast')"])
        del fast_job["expect_stdout"]
        root = make_repo(self.tmp, {"fast": fast_job})

        with mock.patch("reprojob.run.utc_now", return_value="2026-12-06T00:00:00Z"):
            self.assertEqual(run_mod.main(["fast", "--root", str(root)]), 0)
            self.assertEqual(run_mod.main(["fast", "--root", str(root)]), 0)

        p1 = subprocess.Popen(
            [sys.executable, "-m", "reprojob", "run", "fast", "--root", str(root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-m", "reprojob", "run", "fast", "--root", str(root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        _, err1 = p1.communicate(timeout=30)
        _, err2 = p2.communicate(timeout=30)
        self.assertEqual(p1.returncode, 0, err1)
        self.assertEqual(p2.returncode, 0, err2)
        dirs = list((root / "out" / "compute").glob("fast-*"))
        self.assertEqual(len(dirs), 4)

    def test_timeout_kills_grandchild_processes(self) -> None:
        """Timing out kills spawned grandchild processes (zombies count as dead)."""
        if os.name != "posix":
            self.skipTest("POSIX process group kill test")
        pid_file = self.tmp / "grandchild.pid"
        tmp_pid_file = self.tmp / "grandchild.pid.tmp"
        spawner = (
            "import os, subprocess, sys, time\n"
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(15)'])\n"
            f"with open({str(tmp_pid_file)!r}, 'w', encoding='utf-8') as f:\n"
            "    f.write(str(p.pid))\n"
            f"os.replace({str(tmp_pid_file)!r}, {str(pid_file)!r})\n"
            "time.sleep(15)\n"
        )
        job = toy_job(command=["{python}", "-c", spawner])
        del job["expect_stdout"]
        root = make_repo(self.tmp, {"sp": job})
        gpid: int | None = None
        try:
            rc = run_mod.run("sp", root, self.tmp / "out-sp", timeout_seconds=0.8)
            self.assertEqual(rc, run_mod.TIMEOUT_EXIT)
            deadline = time.monotonic() + 2.0
            while not pid_file.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            self.assertTrue(pid_file.exists(), "grandchild pid file was not written")
            gpid = int(pid_file.read_text(encoding="utf-8").strip())
            kill_deadline = time.monotonic() + 2.0
            while _pid_is_alive(gpid) and time.monotonic() < kill_deadline:
                time.sleep(0.05)
            self.assertFalse(
                _pid_is_alive(gpid),
                f"grandchild process {gpid} is still alive after job timeout",
            )
        finally:
            if gpid is not None:
                with contextlib.suppress(OSError):
                    os.kill(gpid, signal.SIGKILL)

    def test_pid_is_alive_handles_zombies_and_fallback(self) -> None:
        """_pid_is_alive treats zombies as dead, running processes as alive, and falls back."""
        if os.name != "posix":
            self.skipTest("POSIX process liveness test")
        no_proc = self.tmp / "no-proc"

        # Synthetic /proc/<pid>/status states for an existing PID
        my_pid = os.getpid()
        fake_proc = self.tmp / "fake-proc"
        status_file = fake_proc / str(my_pid) / "status"
        status_file.parent.mkdir(parents=True)
        for state_line, expected in (
            ("State:\tZ (zombie)\n", False),
            ("State:\tX (dead)\n", False),
            ("State:\tS (sleeping)\n", True),
            ("State:\tR (running)\n", True),
        ):
            status_file.write_text(f"Name:\tpython\n{state_line}", encoding="utf-8")
            with self.subTest(state=state_line.strip()):
                self.assertEqual(_pid_is_alive(my_pid, proc_root=fake_proc), expected)

        # Fallback to os.kill when /proc/<pid>/status does not exist
        self.assertTrue(_pid_is_alive(my_pid, proc_root=no_proc))

        # Real running child -> alive; after kill+wait -> dead
        sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
        try:
            self.assertTrue(_pid_is_alive(sleeper.pid))
            self.assertTrue(_pid_is_alive(sleeper.pid, proc_root=no_proc))
        finally:
            sleeper.kill()
            sleeper.wait(timeout=5)
        self.assertFalse(_pid_is_alive(sleeper.pid))
        self.assertFalse(_pid_is_alive(sleeper.pid, proc_root=no_proc))

        # Real unreaped zombie child on Linux procfs -> os.kill(pid, 0) succeeds, _pid_is_alive is False
        if (_PROC_ROOT / "self" / "status").is_file():
            zombie = subprocess.Popen([sys.executable, "-c", "pass"])
            try:
                z_status = _PROC_ROOT / str(zombie.pid) / "status"
                deadline = time.monotonic() + 2.0
                became_zombie = False
                while time.monotonic() < deadline:
                    try:
                        txt = z_status.read_text(encoding="utf-8", errors="replace")
                    except OSError:
                        break
                    if any(
                        line.startswith("State:") and line.split(":", 1)[1].strip().startswith("Z")
                        for line in txt.splitlines()
                    ):
                        became_zombie = True
                        break
                    time.sleep(0.02)
                self.assertTrue(became_zombie, "child process did not enter zombie state")
                os.kill(zombie.pid, 0)  # succeeds on unreaped zombie
                self.assertFalse(_pid_is_alive(zombie.pid))
            finally:
                zombie.wait(timeout=5)
            self.assertFalse(_pid_is_alive(zombie.pid))

    def test_runtime_edge_cases_and_post_run_cleanup(self) -> None:
        """Pre-run checks, missing command[0], 0o555 cleanup, BUNDLE_INFO []."""
        root = make_repo(
            self.tmp / "rt",
            {
                "toy": toy_job(),
                "bad-workdir": toy_job(workdir="toy/sub/input.txt"),
                "bad-expect": toy_job(expect_stdout="toy/missing_expected.txt"),
                "missing-cmd": {
                    "description": "missing exe",
                    "paths": ["toy"],
                    "workdir": "toy/sub",
                    "command": ["reprojob-nonexistent-cmd-xyz"],
                    "timeout_minutes": 1,
                },
                "ro-dir": {
                    "description": "readonly subdir",
                    "paths": ["toy"],
                    "workdir": "toy/sub",
                    "command": [
                        "{python}",
                        "-c",
                        "import pathlib; d = pathlib.Path('ro'); d.mkdir(); "
                        "f = d / 'a.txt'; f.write_text('x'); f.chmod(0o444); d.chmod(0o555)",
                    ],
                    "timeout_minutes": 1,
                },
            },
        )
        # (a) --out is a regular file
        out_file = self.tmp / "existing-file"
        out_file.write_text("x", encoding="utf-8")
        self.assertEqual(run_mod.main(["toy", "--root", str(root), "--out", str(out_file)]), 2)

        # (b) workdir is a regular file
        self.assertEqual(
            run_mod.main(["bad-workdir", "--root", str(root), "--out", str(self.tmp / "bw")]), 2
        )

        # (c) missing executable writes manifest.json cleanly without traceback
        out_mc = self.tmp / "mc"
        rc_mc = run_mod.main(["missing-cmd", "--root", str(root), "--out", str(out_mc)])
        self.assertNotEqual(rc_mc, 0)
        self.assertTrue((out_mc / "manifest.json").is_file())

        # (d) missing expect_stdout fails with exit 2 before running
        out_be = self.tmp / "be"
        self.assertEqual(run_mod.main(["bad-expect", "--root", str(root), "--out", str(out_be)]), 2)
        self.assertFalse((out_be / "stdout.txt").exists())

        # (e) 0o555 subdir in work/ is cleaned up and manifest.json is written
        out_ro = self.tmp / "ro"
        self.assertEqual(run_mod.main(["ro-dir", "--root", str(root), "--out", str(out_ro)]), 0)
        self.assertTrue((out_ro / "manifest.json").is_file())
        self.assertFalse((out_ro / "work").exists())

        # (f) BUNDLE_INFO.json containing [] does not raise AttributeError
        bundle_root = self.tmp / "binfo"
        shutil.copytree(root, bundle_root)
        (bundle_root / "BUNDLE_INFO.json").write_text("[]", encoding="utf-8")
        self.assertIsNone(run_mod.git_commit(bundle_root))
        out_bi = self.tmp / "bi"
        self.assertEqual(run_mod.main(["toy", "--root", str(bundle_root), "--out", str(out_bi)]), 0)
        self.assertTrue((out_bi / "manifest.json").is_file())

    def test_job_name_newline_list_jobs_tolerance_and_zero_timeout(self) -> None:
        """Newline job name rejected, non-job json skipped, timeout_seconds=0.0 honored."""
        sleeps = toy_job(command=["{python}", "-c", "import time; time.sleep(5)"])
        del sleeps["expect_stdout"]
        root = make_repo(self.tmp, {"a": toy_job(), "sleeps": sleeps})

        # (a) trailing newline rejected
        with self.assertRaises(run_mod.JobError):
            run_mod.load_job("a\n", root / "jobs")

        # (b) unrelated JSON in jobs/ does not abort list_jobs() / --list
        (root / "jobs" / "notes.json").write_text('{"note": "ignore me"}', encoding="utf-8")
        listed = run_mod.list_jobs(root)
        self.assertEqual([name for name, _ in listed], ["a", "sleeps"])

        # (c) timeout_seconds=0.0 expires immediately
        rc = run_mod.run("sleeps", root, self.tmp / "out-zero", timeout_seconds=0.0)
        self.assertEqual(rc, run_mod.TIMEOUT_EXIT)

    def test_conflicting_expect_sha256_and_results_exclude_rejected(self) -> None:
        """Declaring an output in both expect_sha256 and results_exclude is rejected."""
        made = "toy/sub/made.txt"
        good = hashlib.sha256(b"made\n").hexdigest()
        root = make_repo(
            self.tmp,
            {
                "glob-conflict": toy_job(
                    expect_sha256={made: good}, results_exclude=["toy/sub/*"]
                ),
                "exact-conflict": toy_job(
                    expect_sha256={made: good}, results_exclude=[made]
                ),
            },
        )
        for bad_name in ("glob-conflict", "exact-conflict"):
            with self.subTest(job=bad_name):
                with self.assertRaisesRegex(run_mod.JobError, "results_exclude"):
                    run_mod.load_job(bad_name, root / "jobs")
                self.assertEqual(
                    run_mod.main([bad_name, "--root", str(root), "--out", str(self.tmp / bad_name)]),
                    2,
                )

    def test_mounted_data_inventory_rejects_tampered_missing_or_extra_files(self) -> None:
        """Mounted data branches are verified against their fetched content inventory."""
        from reprojob import fetch as fetch_mod

        read_script = (
            "import pathlib\n"
            "print(pathlib.Path('../../data-in/sample-data/data/x.csv').read_text().strip())\n"
        )
        mutating_script = (
            "import pathlib\n"
            "p = pathlib.Path('../../data-in/sample-data/data/x.csv')\n"
            "p.write_text('mutated\\n')\n"
        )
        root = make_repo(
            self.tmp / "proj",
            {
                "reader": toy_job(
                    allowed_data_branches=["sample-data"],
                    data_branches=["sample-data"],
                    command=["{python}", "-c", read_script],
                    expect_stdout="toy/expected.txt",
                ),
                "mutator": toy_job(
                    allowed_data_branches=["sample-data"],
                    data_branches=["sample-data"],
                    command=["{python}", "-c", mutating_script],
                ),
            },
        )
        # Remove expect_stdout on both synthetic jobs so stdout content isn't tied to TOY_SCRIPT
        for name in ("reader", "mutator"):
            spec = json.loads((root / "jobs" / f"{name}.json").read_text(encoding="utf-8"))
            spec.pop("expect_stdout", None)
            (root / "jobs" / f"{name}.json").write_text(json.dumps(spec), encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "update jobs")

        remote = self.tmp / "remote-data"
        remote.mkdir()
        git(remote, "init", "-q")
        (remote / "data").mkdir()
        (remote / "data" / "x.csv").write_text("first\n", encoding="utf-8")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "first data")
        git(remote, "branch", "-M", "sample-data")
        commit = git(remote, "rev-parse", "HEAD").strip()
        git(root, "remote", "add", "origin", str(remote))

        fetch_mod.fetch("reader", root)
        out_ok = self.tmp / "out-ok"
        self.assertEqual(run_mod.run("reader", root, out_ok, data_mode="copy"), 0)
        manifest = json.loads((out_ok / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["data_branches"], {"sample-data": commit})
        self.assertEqual(manifest["data_inputs"]["sample-data"]["commit"], commit)
        self.assertEqual(manifest["data_inputs"]["sample-data"]["files"], 1)

        # Modify mounted file bytes without changing .reprojob-commit -> must fail
        data_file = root / "data-in" / "sample-data" / "data" / "x.csv"
        data_file.write_text("second\n", encoding="utf-8")
        with self.assertRaisesRegex(run_mod.JobError, "inventory"):
            run_mod.run("reader", root, self.tmp / "out-tampered", data_mode="copy")
        self.assertEqual(
            run_mod.main(
                [
                    "reader",
                    "--root",
                    str(root),
                    "--out",
                    str(self.tmp / "out-tampered-cli"),
                    "--data-mode",
                    "copy",
                ]
            ),
            2,
        )

        # Restore file, add extra unlisted file -> must fail
        data_file.write_text("first\n", encoding="utf-8")
        extra_file = root / "data-in" / "sample-data" / "data" / "extra.csv"
        extra_file.write_text("unlisted\n", encoding="utf-8")
        with self.assertRaisesRegex(run_mod.JobError, "inventory"):
            run_mod.run("reader", root, self.tmp / "out-extra", data_mode="copy")
        extra_file.unlink()

        # Symlink job mutating shared data-in during execution -> post-run check must fail
        with self.assertRaisesRegex(run_mod.JobError, "inventory"):
            run_mod.run("mutator", root, self.tmp / "out-mutator", data_mode="symlink")

        # Missing inventory file -> must fail even if .reprojob-commit exists
        inv_path = run_mod.data_inventory_path(root / "data-in", "sample-data")
        inv_path.unlink()
        data_file.write_text("first\n", encoding="utf-8")
        with self.assertRaisesRegex(run_mod.JobError, "content inventory"):
            run_mod.run("reader", root, self.tmp / "out-no-inv", data_mode="copy")

    def test_manifest_captures_pre_run_git_commit_input_digests_and_lock_sha256(self) -> None:
        """Manifest records pre-run git_commit, per-file digests, and lockfile SHA-256."""
        py_ver = f"{sys.version_info.major}.{sys.version_info.minor}."
        commit_during_run = (
            "import os, pathlib, subprocess\n"
            "r = pathlib.Path(os.environ['TARGET_REPO'])\n"
            "(r / 'toy' / 'sub' / 'input.txt').write_text('later-commit\\n', encoding='utf-8')\n"
            "env = {**os.environ, 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 'test', "
            "'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 'test'}\n"
            "subprocess.run(['git', '-C', str(r), 'add', 'toy/sub/input.txt'], check=True, env=env)\n"
            "subprocess.run(['git', '-C', str(r), 'commit', '-q', '-m', 'second'], check=True, env=env)\n"
            "print('done')\n"
        )
        root = make_repo(
            self.tmp,
            {
                "advance": {
                    "description": "advances HEAD during run",
                    "paths": ["toy"],
                    "workdir": "toy/sub",
                    "command": ["{python}", "-c", commit_during_run],
                    "timeout_minutes": 1,
                    "lock": {"file": "locks/req.lock", "python_prefix": py_ver, "packages": ["reprojob"]},
                }
            },
            lock_content="reprojob==0.1.0\n",
            lock_relpath="locks/req.lock",
        )
        spec_path = root / "jobs" / "advance.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec["env"] = {"TARGET_REPO": str(root)}
        spec_path.write_text(json.dumps(spec), encoding="utf-8")
        git(root, "add", "-A")
        git(root, "commit", "-q", "-m", "set target repo")
        commit_before = git(root, "rev-parse", "HEAD").strip()

        out = self.tmp / "out-pre"
        self.assertEqual(run_mod.run("advance", root, out), 0)
        commit_after = git(root, "rev-parse", "HEAD").strip()
        self.assertNotEqual(commit_before, commit_after)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["git_commit"], commit_before)
        self.assertEqual(
            manifest["environment"]["lock_file_sha256"],
            run_mod.sha256_file(root / "locks" / "req.lock"),
        )
        self.assertEqual(
            manifest["inputs"]["digests"]["toy/sub/input.txt"],
            hashlib.sha256(b"original\n").hexdigest(),
        )


if __name__ == "__main__":
    unittest.main()
