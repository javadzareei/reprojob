"""Tests for reprojob.kaggle (offline bundle, flags, verification, and security fixes)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from reprojob import __version__
from reprojob import kaggle as kaggle_mod
from reprojob import run as run_mod
from reprojob.config import DEFAULT_RESULT_DIR, config_from_dict
from tests._helpers import FakeKaggle, git, make_repo, toy_job


class KaggleJobTest(unittest.TestCase):
    def test_status_sdk_failure_is_a_single_cli_error(self) -> None:
        """Report the failed SDK operation without dumping the response body."""
        client = kaggle_mod.RealKaggle.__new__(kaggle_mod.RealKaggle)
        client.api = SimpleNamespace(
            config_values={"username": "demo"},
            kernels_status=mock.Mock(side_effect=RuntimeError("private details\nsecond line")),
        )
        with mock.patch("sys.stderr", io.StringIO()) as err:
            code = kaggle_mod.main(["status", "toy", "--root", str(self.root)], client=client)
        self.assertEqual(code, 2)
        self.assertIn("status", err.getvalue())
        self.assertNotIn("private details", err.getvalue())
        self.assertEqual(len(err.getvalue().splitlines()), 1)

    def test_unimportable_kaggle_package_is_reported_as_an_install_problem(self) -> None:
        """A kaggle package that fails to import names the missing module and the install command."""
        real_import = __import__

        def fake_import(name: str, *args: object, **kwargs: object) -> object:
            if name == "kaggle" or name.startswith("kaggle."):
                raise ModuleNotFoundError("No module named 'six'", name="six")
            return real_import(name, *args, **kwargs)

        with (
            mock.patch.dict(os.environ, {"KAGGLE_API_TOKEN": "test-token"}),
            mock.patch("builtins.__import__", side_effect=fake_import),
            self.assertRaises(run_mod.JobError) as caught,
        ):
            kaggle_mod.RealKaggle()
        message = str(caught.exception)
        self.assertIn("missing module 'six'", message)
        self.assertIn('pip install "reprojob[kaggle]"', message)
        self.assertNotIn("authentication", message)

    def test_missing_username_is_a_job_error(self) -> None:
        client = kaggle_mod.RealKaggle.__new__(kaggle_mod.RealKaggle)
        for config in ({}, {"username": None}, {"username": "   "}):
            with self.subTest(config=config):
                client.api = SimpleNamespace(config_values=config)
                with self.assertRaisesRegex(run_mod.JobError, "username"):
                    client.username()
        client.api = SimpleNamespace(config_values={"username": "demo"})
        self.assertEqual(client.username(), "demo")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)
        self.root = make_repo(self.tmp, {"toy": toy_job(kaggle={"timeout_minutes": 5})})

    def test_kernel_folder_meets_the_cli_rules(self) -> None:
        info = kaggle_mod.build("toy", "someone", self.tmp / "k", self.root)
        meta = json.loads((self.tmp / "k" / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(meta["title"]), 5)
        self.assertEqual(meta["title"].lower().replace(" ", "-"), meta["id"].split("/")[1])
        self.assertTrue((self.tmp / "k" / meta["code_file"]).is_file())
        self.assertEqual((meta["language"], meta["kernel_type"]), ("python", "script"))
        self.assertTrue(meta["is_private"])
        self.assertFalse(meta["enable_internet"] or meta["enable_gpu"] or meta["enable_tpu"])
        self.assertEqual(info["git_commit"], git(self.root, "rev-parse", "HEAD").strip())
        again = kaggle_mod.build("toy", "someone", self.tmp / "k2", self.root)
        self.assertEqual(info["bundle_sha256"], again["bundle_sha256"])

    def test_bundle_holds_only_committed_files(self) -> None:
        (self.root / "toy" / "sub" / "job.py").write_text("raise SystemExit(9)\n", encoding="utf-8")
        (self.root / "toy" / "uncommitted.txt").write_text("x", encoding="utf-8")
        _, info = kaggle_mod.bundle("toy", self.root)
        self.assertTrue(info["uncommitted_changes"])
        fake = FakeKaggle(self.tmp)
        self.assertEqual(kaggle_mod.submit("toy", fake, self.root), 0)
        self.assertEqual(
            kaggle_mod.collect("toy", fake, self.tmp / "got", None, root=self.root), 0
        )
        m = json.loads(
            (self.tmp / "got" / DEFAULT_RESULT_DIR / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(m["inputs"]["files"], 3)

    def test_submit_and_collect_end_to_end(self) -> None:
        fake = FakeKaggle(self.tmp)
        self.assertEqual(kaggle_mod.submit("toy", fake, self.root), 0)
        meta, timeout_s = fake.pushed[0]
        self.assertEqual((meta["id"], timeout_s), ("someone/reprojob-toy", 300))
        _, info = kaggle_mod.bundle("toy", self.root)
        out = self.tmp / "got"
        self.assertEqual(
            kaggle_mod.collect("toy", fake, out, info["bundle_sha256"], root=self.root), 0
        )
        m = json.loads((out / DEFAULT_RESULT_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(m["environment"]["backend"], "kaggle")
        self.assertEqual(m["git_commit"], info["git_commit"])
        self.assertTrue(m["stdout_matches_expected"])
        self.assertEqual(
            kaggle_mod.collect("toy", fake, self.tmp / "got2", "0" * 64, root=self.root), 1
        )

    def test_collect_refuses_a_changed_result(self) -> None:
        fake = FakeKaggle(self.tmp)
        kaggle_mod.submit("toy", fake, self.root)
        target = fake.working / DEFAULT_RESULT_DIR / "results" / "toy" / "sub" / "made.txt"
        target.write_text("tampered\n", encoding="utf-8")
        self.assertEqual(
            kaggle_mod.collect("toy", fake, self.tmp / "got", None, root=self.root), 1
        )

    def test_pending_and_failed_kernels(self) -> None:
        self.assertEqual(
            kaggle_mod.collect(
                "toy", FakeKaggle(self.tmp, "running"), self.tmp / "a", None, root=self.root
            ),
            kaggle_mod.PENDING_EXIT,
        )
        self.assertEqual(
            kaggle_mod.collect(
                "toy", FakeKaggle(self.tmp, "error"), self.tmp / "b", None, root=self.root
            ),
            1,
        )
        self.assertEqual(
            (self.tmp / "b" / "kaggle-log.txt").read_text(encoding="utf-8"), "the kernel log"
        )

    def test_collect_after_a_failed_kernel_can_reuse_the_folder(self) -> None:
        """The log of the failed kernel does not block the next collect, and stays until it succeeds."""
        out = self.tmp / "got"
        failed = FakeKaggle(self.tmp, "error")
        good = FakeKaggle(self.tmp)
        for attempt in range(2):
            with self.subTest(attempt=attempt):
                self.assertEqual(kaggle_mod.collect("toy", failed, out, root=self.root), 1)
                self.assertEqual([p.name for p in out.iterdir()], ["kaggle-log.txt"])
        self.assertEqual(kaggle_mod.submit("toy", good, self.root), 0)
        self.assertEqual(kaggle_mod.collect("toy", good, out, "0" * 64, root=self.root), 1)
        bootstrap = good.working / "kaggle_bootstrap.json"
        content = bootstrap.read_bytes()
        bootstrap.unlink()
        self.assertEqual(kaggle_mod.collect("toy", good, out, root=self.root), 1)
        self.assertEqual([p.name for p in out.iterdir()], ["kaggle-log.txt"])
        bootstrap.write_bytes(content)
        self.assertEqual(kaggle_mod.collect("toy", good, out, root=self.root), 0)
        self.assertTrue((out / DEFAULT_RESULT_DIR / "manifest.json").is_file())
        self.assertFalse((out / "kaggle-log.txt").exists())

    def test_collect_of_a_failed_kernel_leaves_other_files_alone(self) -> None:
        """The log is not added to a folder that holds something else, such as earlier results."""
        failed = FakeKaggle(self.tmp, "error")
        target = self.tmp / "target.txt"
        target.write_text("keep", encoding="utf-8")
        used, linked, plain = self.tmp / "used", self.tmp / "linked", self.tmp / "plain"
        used.mkdir()
        (used / "manifest.json").write_text("{}", encoding="utf-8")
        linked.mkdir()
        (linked / "kaggle-log.txt").symlink_to(target)
        plain.write_text("a file", encoding="utf-8")
        for out, reason in ((used, "not empty"), (linked, "not empty"), (plain, "not a directory")):
            err = io.StringIO()
            with self.subTest(out.name), contextlib.redirect_stderr(err):
                self.assertEqual(kaggle_mod.collect("toy", failed, out, root=self.root), 1)
                self.assertIn("someone/reprojob-toy: error: boom (log not saved: ", err.getvalue())
                self.assertIn(reason, err.getvalue())
        self.assertEqual([p.name for p in used.iterdir()], ["manifest.json"])
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_build_writes_only_to_a_fresh_folder_or_its_own_earlier_build(self) -> None:
        """Another kernel's files, or any other file, stop the build; the same kernel is rebuilt."""
        out = self.tmp / "k"
        first = kaggle_mod.build("toy", "someone", out, self.root)
        self.assertEqual(kaggle_mod.build("toy", "someone", out, self.root), first)

        def files() -> dict[str, bytes]:
            return {p.name: p.read_bytes() for p in out.iterdir()}

        before = files()
        with self.assertRaisesRegex(run_mod.JobError, "not an earlier build of other/reprojob-toy"):
            kaggle_mod.build("toy", "other", out, self.root)
        self.assertEqual(files(), before)
        (out / "notes.txt").write_text("mine", encoding="utf-8")
        with self.assertRaisesRegex(run_mod.JobError, "not empty"):
            kaggle_mod.build("toy", "someone", out, self.root)
        (out / "notes.txt").unlink()
        for text in ("not JSON", "[]"):
            with self.subTest(text):
                (out / "kernel-metadata.json").write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(run_mod.JobError, "not empty"):
                    kaggle_mod.build("toy", "someone", out, self.root)
        with self.assertRaisesRegex(run_mod.JobError, "not a directory"):
            kaggle_mod.build("toy", "someone", out / "kernel-metadata.json", self.root)

    def test_a_failing_job_still_reports_through_the_manifest(self) -> None:
        root = make_repo(self.tmp / "r2", {"toy": toy_job(command=["{python}", "job.py", "5"])})
        fake = FakeKaggle(self.tmp / "r2")
        self.assertEqual(kaggle_mod.submit("toy", fake, root), 0)
        self.assertEqual(
            kaggle_mod.collect("toy", fake, self.tmp / "r2" / "got", None, root=root), 5
        )

    def test_missing_token_is_a_clear_error(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "KAGGLE_API_TOKEN"}
        res = subprocess.run(
            [sys.executable, "-m", "reprojob", "kaggle", "status", "toy", "--root", str(self.root)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(res.returncode, 2)
        self.assertIn("KAGGLE_API_TOKEN is not set", res.stderr)

    def test_kaggle_refuses_a_data_job(self) -> None:
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(
            self.tmp / "data-repo",
            {"d": toy_job(data_branches=["sample-data"])},
            config_toml=cfg_toml,
        )
        with self.assertRaises(run_mod.JobError):
            kaggle_mod.bundle("d", root)

    def test_kaggle_build_reads_flags_prefix_and_result_dir(self) -> None:
        """slug_prefix, result_dir, and GPU/TPU/internet flags come from the spec and config."""
        root = make_repo(
            self.tmp / "custom",
            {
                "gpu-job": toy_job(
                    kaggle={
                        "slug_prefix": "lab-gpu",
                        "result_dir": "custom-out",
                        "enable_gpu": True,
                        "enable_tpu": False,
                        "enable_internet": True,
                        "dataset_sources": ["alice/public-sample"],
                    }
                )
            },
        )
        out_dir = self.tmp / "built"
        info = kaggle_mod.build("gpu-job", "someone", out_dir, root)
        meta = json.loads((out_dir / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["id"], "someone/lab-gpu-gpu-job")
        self.assertEqual(info["kernel"], "someone/lab-gpu-gpu-job")
        self.assertTrue(meta["enable_gpu"])
        self.assertFalse(meta["enable_tpu"])
        self.assertTrue(meta["enable_internet"])
        self.assertEqual(meta["dataset_sources"], ["alice/public-sample"])

        # End-to-end execution writes to custom-out and collects cleanly
        fake = FakeKaggle(self.tmp / "custom-run")
        self.assertEqual(kaggle_mod.submit("gpu-job", fake, root), 0)
        collected = self.tmp / "custom-collected"
        self.assertEqual(kaggle_mod.collect("gpu-job", fake, collected, None, root=root), 0)
        self.assertTrue((collected / "custom-out" / "manifest.json").is_file())

    def test_verify_rejects_absolute_and_traversal_paths(self) -> None:
        """verify() rejects absolute, '..', '.', and symlink result paths."""
        outside = self.tmp / "secret.txt"
        outside.write_text("outside-secret\n", encoding="utf-8")
        outside_hash = run_mod.sha256_file(outside)

        for label, bad_path in (
            ("absolute", str(outside)),
            ("traversal", "../../../secret.txt"),
            ("dot", "."),
        ):
            with self.subTest(case=label):
                out = self.tmp / f"attack-{label}"
                res = out / DEFAULT_RESULT_DIR
                (res / "results").mkdir(parents=True)
                (res / "stdout.txt").write_text("ok\n", encoding="utf-8")
                (res / "stderr.txt").write_text("", encoding="utf-8")
                manifest = {
                    "job": "t",
                    "exit_code": 0,
                    "timed_out": False,
                    "wall_seconds": 0.1,
                    "git_commit": "a" * 40,
                    "results": [{"path": bad_path, "sha256": outside_hash}],
                    "stdout_sha256": run_mod.sha256_file(res / "stdout.txt"),
                    "stderr_sha256": run_mod.sha256_file(res / "stderr.txt"),
                    "environment": {},
                }
                (res / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                (out / "kaggle_bootstrap.json").write_text(
                    json.dumps({"bundle_sha256": "b" * 64, "result_dir": DEFAULT_RESULT_DIR}),
                    encoding="utf-8",
                )
                self.assertEqual(kaggle_mod.verify(out, "b" * 64), 1)

        # Also reject a symlink inside results/ pointing outside
        sym_out = self.tmp / "attack-symlink"
        sym_res = sym_out / DEFAULT_RESULT_DIR
        (sym_res / "results").mkdir(parents=True)
        (sym_res / "results" / "link.txt").symlink_to(outside)
        (sym_res / "stdout.txt").write_text("", encoding="utf-8")
        (sym_res / "stderr.txt").write_text("", encoding="utf-8")
        manifest = {
            "job": "t",
            "exit_code": 0,
            "timed_out": False,
            "wall_seconds": 0.1,
            "git_commit": "a" * 40,
            "results": [{"path": "link.txt", "sha256": outside_hash}],
            "stdout_sha256": run_mod.sha256_file(sym_res / "stdout.txt"),
            "stderr_sha256": run_mod.sha256_file(sym_res / "stderr.txt"),
            "environment": {},
        }
        (sym_res / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (sym_out / "kaggle_bootstrap.json").write_text(
            json.dumps({"bundle_sha256": "b" * 64, "result_dir": DEFAULT_RESULT_DIR}),
            encoding="utf-8",
        )
        self.assertEqual(kaggle_mod.verify(sym_out, "b" * 64), 1)

    def test_verify_checks_stdout_and_stderr_hashes(self) -> None:
        """verify() fails if stdout.txt or stderr.txt are missing or altered."""
        fake = FakeKaggle(self.tmp)
        kaggle_mod.submit("toy", fake, self.root)

        # Baseline verifies cleanly
        good_out = self.tmp / "good-verify"
        self.assertEqual(kaggle_mod.collect("toy", fake, good_out, None, root=self.root), 0)

        # Tampered stdout.txt fails
        bad_stdout = self.tmp / "bad-stdout"
        shutil.copytree(good_out, bad_stdout)
        (bad_stdout / DEFAULT_RESULT_DIR / "stdout.txt").write_text("tampered\n", encoding="utf-8")
        self.assertEqual(kaggle_mod.verify(bad_stdout), 1)

        # Missing stdout.txt fails
        no_stdout = self.tmp / "no-stdout"
        shutil.copytree(good_out, no_stdout)
        (no_stdout / DEFAULT_RESULT_DIR / "stdout.txt").unlink()
        self.assertEqual(kaggle_mod.verify(no_stdout), 1)

        # Tampered stderr.txt fails
        bad_stderr = self.tmp / "bad-stderr"
        shutil.copytree(good_out, bad_stderr)
        (bad_stderr / DEFAULT_RESULT_DIR / "stderr.txt").write_text("injected\n", encoding="utf-8")
        self.assertEqual(kaggle_mod.verify(bad_stderr), 1)

        # Missing stderr.txt fails
        no_stderr = self.tmp / "no-stderr"
        shutil.copytree(good_out, no_stderr)
        (no_stderr / DEFAULT_RESULT_DIR / "stderr.txt").unlink()
        self.assertEqual(kaggle_mod.verify(no_stderr), 1)

    def test_verify_rejects_symlinked_results_dir_and_intermediate_dirs(self) -> None:
        """Verify() rejects symlinked results/ or intermediate subdirs before resolving."""
        secret_dir = self.tmp / "secret_dir"
        secret_dir.mkdir()
        leak = secret_dir / "leak.txt"
        leak.write_text("top-secret\n", encoding="utf-8")
        leak_hash = run_mod.sha256_file(leak)

        out = self.tmp / "sym-results-dir"
        res = out / DEFAULT_RESULT_DIR
        res.mkdir(parents=True)
        (res / "results").symlink_to(secret_dir)
        (res / "stdout.txt").write_text("ok\n", encoding="utf-8")
        (res / "stderr.txt").write_text("", encoding="utf-8")
        manifest = {
            "job": "t",
            "exit_code": 0,
            "timed_out": False,
            "wall_seconds": 0.1,
            "git_commit": "a" * 40,
            "results": [{"path": "leak.txt", "sha256": leak_hash}],
            "stdout_sha256": run_mod.sha256_file(res / "stdout.txt"),
            "stderr_sha256": run_mod.sha256_file(res / "stderr.txt"),
            "environment": {},
        }
        (res / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (out / "kaggle_bootstrap.json").write_text(
            json.dumps({"bundle_sha256": "b" * 64, "result_dir": DEFAULT_RESULT_DIR}),
            encoding="utf-8",
        )
        self.assertEqual(kaggle_mod.verify(out, "b" * 64), 1)

        # Also check symlinked intermediate directory inside results/
        out2 = self.tmp / "sym-sub-dir"
        res2 = out2 / DEFAULT_RESULT_DIR
        (res2 / "results").mkdir(parents=True)
        (res2 / "results" / "sub").symlink_to(secret_dir)
        (res2 / "stdout.txt").write_text("ok\n", encoding="utf-8")
        (res2 / "stderr.txt").write_text("", encoding="utf-8")
        manifest["results"] = [{"path": "sub/leak.txt", "sha256": leak_hash}]
        manifest["stdout_sha256"] = run_mod.sha256_file(res2 / "stdout.txt")
        manifest["stderr_sha256"] = run_mod.sha256_file(res2 / "stderr.txt")
        (res2 / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        (out2 / "kaggle_bootstrap.json").write_text(
            json.dumps({"bundle_sha256": "b" * 64, "result_dir": DEFAULT_RESULT_DIR}),
            encoding="utf-8",
        )
        self.assertEqual(kaggle_mod.verify(out2, "b" * 64), 1)

    def test_bundle_handles_non_ascii_and_jobs_dir_dot(self) -> None:
        """Bundle() handles non-ASCII paths and --jobs-dir '.'."""
        (self.root / "toy" / "caf\u00e9 file.txt").write_text("espresso\n", encoding="utf-8")
        root_job = toy_job()
        del root_job["expect_stdout"]
        (self.root / "rootjob.json").write_text(json.dumps(root_job), encoding="utf-8")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "non-ascii and root job")

        out = self.tmp / "built-dot"
        info = kaggle_mod.build(
            "rootjob", "someone", out, self.root, jobs_dir=Path(".")
        )
        self.assertEqual(info["jobs_dir"], ".")
        meta = json.loads((out / "kernel-metadata.json").read_text(encoding="utf-8"))
        working = self.tmp / "working-dot"
        working.mkdir()
        subprocess.run(
            [sys.executable, str(out / meta["code_file"])],
            check=True,
            env={**os.environ, "REPROJOB_KAGGLE_WORKING": str(working)},
            capture_output=True,
        )
        self.assertEqual(kaggle_mod.verify(working, info["bundle_sha256"]), 0)

    def test_verify_handles_malformed_manifest_fields(self) -> None:
        """Malformed/null/missing manifest fields return 1 cleanly."""
        base_manifest = {
            "job": "t",
            "exit_code": 0,
            "timed_out": False,
            "wall_seconds": 0.1,
            "git_commit": "a" * 40,
            "results": [],
            "environment": {},
        }
        bad_manifests = [
            {**base_manifest, "environment": None},
            {**base_manifest, "environment": []},
            {k: v for k, v in base_manifest.items() if k != "job"},
            {k: v for k, v in base_manifest.items() if k != "exit_code"},
            {**base_manifest, "exit_code": True},
        ]
        for idx, bad in enumerate(bad_manifests):
            with self.subTest(idx=idx):
                out = self.tmp / f"bad-manifest-{idx}"
                res = out / DEFAULT_RESULT_DIR
                res.mkdir(parents=True)
                (res / "stdout.txt").write_text("", encoding="utf-8")
                (res / "stderr.txt").write_text("", encoding="utf-8")
                bad["stdout_sha256"] = run_mod.sha256_file(res / "stdout.txt")
                bad["stderr_sha256"] = run_mod.sha256_file(res / "stderr.txt")
                (res / "manifest.json").write_text(json.dumps(bad), encoding="utf-8")
                (out / "kaggle_bootstrap.json").write_text(
                    json.dumps({"bundle_sha256": "b" * 64, "result_dir": DEFAULT_RESULT_DIR}),
                    encoding="utf-8",
                )
                self.assertEqual(kaggle_mod.verify(out), 1)

    def test_bundle_preserves_executable_mode_owner_and_slug_bounds(self) -> None:
        """Preserve 0o755, allow underscore owner & lowercase id, check slug length 5..50."""
        sh_path = self.root / "toy" / "sub" / "run.sh"
        sh_path.write_text("#!/bin/sh\necho ran-sh\n", encoding="utf-8")
        sh_path.chmod(0o755)
        sh_job = toy_job(command=["./run.sh"])
        del sh_job["expect_stdout"]
        (self.root / "jobs" / "shjob.json").write_text(json.dumps(sh_job), encoding="utf-8")
        short_job = toy_job(kaggle={"slug_prefix": "a"})
        del short_job["expect_stdout"]
        (self.root / "jobs" / "b.json").write_text(json.dumps(short_job), encoding="utf-8")
        long_job = toy_job(kaggle={"slug_prefix": "p" * 25})
        del long_job["expect_stdout"]
        (self.root / "jobs" / ("j" * 30 + ".json")).write_text(
            json.dumps(long_job), encoding="utf-8"
        )
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "executable script and slug tests")

        built = self.tmp / "sh-built"
        info = kaggle_mod.build("shjob", "Alex_Smith", built, self.root)
        self.assertEqual(info["kernel"], "alex_smith/reprojob-shjob")
        meta = json.loads((built / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(meta["id"], "alex_smith/reprojob-shjob")

        working = self.tmp / "sh-working"
        working.mkdir()
        subprocess.run(
            [sys.executable, str(built / meta["code_file"])],
            check=True,
            env={**os.environ, "REPROJOB_KAGGLE_WORKING": str(working)},
            capture_output=True,
        )
        self.assertEqual(kaggle_mod.verify(working, info["bundle_sha256"]), 0)

        with self.assertRaises(run_mod.JobError):
            kaggle_mod.build("b", "someone", self.tmp / "short", self.root)
        with self.assertRaises(run_mod.JobError):
            kaggle_mod.build("j" * 30, "someone", self.tmp / "long", self.root)

    def test_bundle_and_build_read_kaggle_settings_from_committed_head(self) -> None:
        """Uncommitted Kaggle options cannot diverge from the bundle hash."""
        out_a = self.tmp / "k-a"
        info_a = kaggle_mod.build("toy", "someone", out_a, self.root)
        meta_a = json.loads((out_a / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertFalse(info_a["uncommitted_changes"])
        self.assertFalse(meta_a["enable_internet"])
        self.assertEqual(meta_a["dataset_sources"], [])
        self.assertEqual(info_a["reprojob_version"], __version__)

        # Modify uncommitted job Kaggle options and uncommitted reprojob.toml
        spec_path = self.root / "jobs" / "toy.json"
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        spec["kaggle"] = {
            "timeout_minutes": 5,
            "enable_internet": True,
            "dataset_sources": ["alice/public-sample"],
        }
        spec_path.write_text(json.dumps(spec, indent=1), encoding="utf-8")
        (self.root / "reprojob.toml").write_text(
            '[kaggle]\nslug_prefix = "dirty"\n', encoding="utf-8"
        )

        out_b = self.tmp / "k-b"
        info_b = kaggle_mod.build("toy", "someone", out_b, self.root)
        meta_b = json.loads((out_b / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertTrue(info_b["uncommitted_changes"])
        self.assertEqual(info_b["bundle_sha256"], info_a["bundle_sha256"])
        self.assertEqual(info_b["execution_fingerprint"], info_a["execution_fingerprint"])
        self.assertEqual(meta_b, meta_a)

        # Commit those changes -> bundle hash, execution fingerprint, and metadata all change together
        git(self.root, "add", "jobs/toy.json", "reprojob.toml")
        git(self.root, "commit", "-q", "-m", "commit kaggle settings")
        out_c = self.tmp / "k-c"
        info_c = kaggle_mod.build("toy", "someone", out_c, self.root)
        meta_c = json.loads((out_c / "kernel-metadata.json").read_text(encoding="utf-8"))
        self.assertNotEqual(info_c["bundle_sha256"], info_a["bundle_sha256"])
        self.assertNotEqual(info_c["execution_fingerprint"], info_a["execution_fingerprint"])
        self.assertTrue(meta_c["enable_internet"])
        self.assertEqual(meta_c["dataset_sources"], ["alice/public-sample"])
        self.assertEqual(meta_c["id"], "someone/dirty-toy")

    def test_collect_binds_to_submit_receipt_and_refuses_stale_commit_or_old_output(self) -> None:
        """Collect binds to submit receipt and refuses stale commits or old outputs."""
        fake = FakeKaggle(self.tmp)
        self.assertEqual(kaggle_mod.submit("toy", fake, self.root), 0)
        receipt_path = kaggle_mod.default_receipt_path(self.root, "toy")
        self.assertTrue(receipt_path.is_file())
        receipt_a = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt_a["kernel"], "someone/reprojob-toy")
        self.assertEqual(receipt_a["ref"], "someone/reprojob-toy")
        self.assertEqual(receipt_a["provider_version"], 1)
        self.assertEqual(len(receipt_a["execution_fingerprint"]), 64)

        saved_receipt_a = self.tmp / "receipt-a.json"
        shutil.copy2(receipt_path, saved_receipt_a)

        # Source moves to commit B without submitting B -> default collect must refuse
        (self.root / "toy" / "sub" / "extra.txt").write_text("commit-b\n", encoding="utf-8")
        git(self.root, "add", "toy/sub/extra.txt")
        git(self.root, "commit", "-q", "-m", "commit B")
        self.assertEqual(
            kaggle_mod.collect("toy", fake, self.tmp / "stale-out", None, root=self.root), 1
        )
        self.assertFalse((self.tmp / "stale-out").exists())

        # Explicit saved receipt A still verifies commit A's output cleanly
        explicit_out = self.tmp / "explicit-a-out"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = kaggle_mod.collect(
                "toy",
                fake,
                explicit_out,
                None,
                root=self.root,
                receipt_path=saved_receipt_a,
            )
        self.assertEqual(rc, 0)
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["binding"], "receipt")
        self.assertFalse(summary["unbound"])
        self.assertEqual(summary["provider_version"], 1)

        # Submit commit B, while fake still serves old commit A output -> collect must refuse
        old_working = self.tmp / "old-working-a"
        shutil.copytree(fake.working, old_working)

        class StaleResultKaggle(FakeKaggle):
            def push(self, folder: Path, timeout_seconds: int) -> tuple[str, int | None, str | None]:
                meta = json.loads((folder / "kernel-metadata.json").read_text(encoding="utf-8"))
                self.pushed.append((meta, timeout_seconds))
                return meta["id"], 2, None

            def output(self, ref: str, path: Path) -> list[str]:
                shutil.copytree(old_working, path, dirs_exist_ok=True)
                return [str(p) for p in path.rglob("*")]

        stale_fake = StaleResultKaggle(self.tmp)
        self.assertEqual(kaggle_mod.submit("toy", stale_fake, self.root), 0)
        receipt_b = json.loads(receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt_b["provider_version"], 2)
        out_b = self.tmp / "mismatched-b-out"
        self.assertEqual(kaggle_mod.collect("toy", stale_fake, out_b, None, root=self.root), 1)
        self.assertFalse(out_b.exists())

    def test_identical_submissions_reject_previous_execution(self) -> None:
        """An unchanged bundle can have two runs, each bound to its own receipt."""
        fake = FakeKaggle(self.tmp)
        first_receipt = self.tmp / "first.json"
        second_receipt = self.tmp / "second.json"
        self.assertEqual(kaggle_mod.submit("toy", fake, self.root, receipt_path=first_receipt), 0)
        old_working = self.tmp / "prior-result"
        shutil.copytree(fake.working, old_working)

        class SecondRun(FakeKaggle):
            def push(self, folder: Path, timeout_seconds: int) -> tuple[str, int, None]:
                ref, _, _ = super().push(folder, timeout_seconds)
                return ref, 2, None

        second_root = self.tmp / "second-run"
        second_root.mkdir()
        second = SecondRun(second_root)
        self.assertEqual(kaggle_mod.submit("toy", second, self.root, receipt_path=second_receipt), 0)
        fresh_working = second.working
        second.working = old_working
        out = self.tmp / "collected"
        self.assertEqual(kaggle_mod.collect("toy", second, out, receipt_path=second_receipt), 1)
        self.assertFalse(out.exists())
        first = json.loads(first_receipt.read_text(encoding="utf-8"))
        new = json.loads(second_receipt.read_text(encoding="utf-8"))
        self.assertEqual(first["bundle_sha256"], new["bundle_sha256"])
        self.assertEqual(first["execution_fingerprint"], new["execution_fingerprint"])
        self.assertNotEqual(first["submission_id"], new["submission_id"])
        second.working = fresh_working
        self.assertEqual(kaggle_mod.collect("toy", second, out, receipt_path=second_receipt), 0)

    def test_a_second_submit_keeps_the_first_receipt(self) -> None:
        """The usual path holds the latest receipt; each submission also has a file of its own."""
        for name, explicit in (("default", None), ("explicit", self.tmp / "runs" / "submit.json")):
            with self.subTest(name):
                latest = explicit or kaggle_mod.default_receipt_path(self.root, "toy")
                copies = []
                for run in ("first", "second"):
                    work = self.tmp / name / run
                    work.mkdir(parents=True)
                    fake = FakeKaggle(work)
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        self.assertEqual(
                            kaggle_mod.submit("toy", fake, self.root, receipt_path=explicit), 0
                        )
                    summary = json.loads(buf.getvalue())
                    self.assertEqual(summary["receipt"], str(latest))
                    copy = Path(summary["receipt_copy"])
                    self.assertEqual(copy.name, f"{latest.stem}.{summary['submission_id']}.json")
                    self.assertEqual(copy.read_bytes(), latest.read_bytes())
                    copies.append((copy, fake))
                self.assertEqual(sorted(latest.parent.iterdir()), sorted([latest, *(c for c, _ in copies)]))
                for number, (copy, fake) in enumerate(copies):
                    out = self.tmp / name / f"out-{number}"
                    self.assertEqual(
                        kaggle_mod.collect("toy", fake, out, root=self.root, receipt_path=copy), 0
                    )

    def test_submit_keeps_whatever_file_is_at_the_receipt_path(self) -> None:
        """A receipt from an older release, or another file, moves aside instead of being lost."""
        path = kaggle_mod.default_receipt_path(self.root, "toy")
        path.parent.mkdir(parents=True)
        for text in ('{"submission_id": "' + "a" * 32 + '"}', '{"receipt_version": 1}', "[]", "not JSON"):
            with self.subTest(text):
                path.write_text(text, encoding="utf-8")
                self.assertEqual(kaggle_mod.submit("toy", FakeKaggle(self.tmp), self.root), 0)
                kept = [p for p in path.parent.iterdir() if p.read_text(encoding="utf-8") == text]
                self.assertEqual(len(kept), 1)
        self.assertTrue((path.parent / f"toy.{'a' * 32}.json").is_file())

    def test_submit_checks_the_receipt_path_before_it_pushes(self) -> None:
        """A kernel without a receipt cannot be collected, so a bad path stops the submit first."""
        target = self.tmp / "target.json"
        target.write_text("keep", encoding="utf-8")
        link = self.tmp / "link.json"
        link.symlink_to(target)
        folder = self.tmp / "folder.json"
        folder.mkdir()
        fake = FakeKaggle(self.tmp)
        for path in (link, folder, target / "below-a-file.json"):
            with self.subTest(path.name), self.assertRaisesRegex(run_mod.JobError, "receipt path"):
                kaggle_mod.submit("toy", fake, self.root, receipt_path=path)
        self.assertEqual(fake.pushed, [])
        self.assertEqual(target.read_text(encoding="utf-8"), "keep")

    def test_status_and_collect_read_the_pinned_job_with_explicit_config(self) -> None:
        """Working-tree edits do not override the committed job; a receipt preserves its settings."""
        path = self.root / "jobs" / "toy.json"
        path.write_text("{}", encoding="utf-8")
        config = config_from_dict({"kaggle": {"slug_prefix": "custom", "result_dir": "custom-out"}})
        info = kaggle_mod.build("toy", "someone", self.tmp / "build", self.root, config=config)
        fake = FakeKaggle(self.tmp)
        self.assertEqual(info["kernel"], "someone/custom-toy")
        self.assertEqual(kaggle_mod.status("toy", fake, root=self.root, config=config), ("complete", None))
        receipt = self.tmp / "pinned.json"
        self.assertEqual(kaggle_mod.submit("toy", fake, self.root, config=config, receipt_path=receipt), 0)
        path.unlink()
        git(self.root, "commit", "-qam", "remove current job")
        out = self.tmp / "bound"
        self.assertEqual(
            kaggle_mod.collect("toy", fake, out, root=self.root, receipt_path=receipt), 0
        )
        self.assertTrue((out / "custom-out" / "manifest.json").is_file())

    def test_sdk_version_is_scoped_when_supported_and_checked_if_returned(self) -> None:
        """Use the version-aware SDK path and reject a conflicting version response."""
        adapter = kaggle_mod.RealKaggle.__new__(kaggle_mod.RealKaggle)
        scoped_sdk = SimpleNamespace(
            _kernel_version_label=lambda version: f"v{version}",
            kernels_status=mock.Mock(
                return_value=SimpleNamespace(status="complete", failure_message=None, version_number=1)
            ),
        )
        adapter.api = scoped_sdk
        ref = adapter.collection_ref("someone/reprojob-toy", 2)
        self.assertEqual(ref, "someone/reprojob-toy/2")
        with self.assertRaisesRegex(run_mod.JobError, "version 1, expected 2"):
            adapter.status(ref)
        scoped_sdk.kernels_status.assert_called_once_with(ref)
        del scoped_sdk._kernel_version_label
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(
                adapter.collection_ref("someone/reprojob-toy", 2), "someone/reprojob-toy"
            )
        self.assertIn("cannot ask for version 2", err.getvalue())

    def test_collect_refuses_empty_download_reused_dir_and_requires_binding(self) -> None:
        """Refuse empty downloads, reused non-empty dirs, and unbound collect by default."""

        class EmptyDownloadKaggle(FakeKaggle):
            def output(self, ref: str, path: Path) -> list[str]:
                return []

        empty_fake = EmptyDownloadKaggle(self.tmp)
        self.assertEqual(kaggle_mod.submit("toy", empty_fake, self.root), 0)

        # Empty download must fail even with a valid receipt
        empty_out = self.tmp / "empty-out"
        self.assertEqual(
            kaggle_mod.collect("toy", empty_fake, empty_out, None, root=self.root), 1
        )
        self.assertFalse(empty_out.exists())

        # Reused non-empty directory must fail without touching existing contents
        reused = self.tmp / "reused-out"
        shutil.copytree(empty_fake.working, reused)
        self.assertEqual(
            kaggle_mod.collect("toy", empty_fake, reused, None, root=self.root), 1
        )

        # Collect without a receipt or --expect-bundle must fail unless allow_unbound=True
        fresh_root = make_repo(self.tmp / "noreceipt", {"toy": toy_job()})
        fake_no_submit = FakeKaggle(self.tmp / "noreceipt-work")
        shutil.copytree(empty_fake.working, fake_no_submit.working)
        self.assertEqual(
            kaggle_mod.collect("toy", fake_no_submit, self.tmp / "no-r", None, root=fresh_root),
            1,
        )

        # Explicit allow_unbound=True works and marks unbound=True
        unbound_out = self.tmp / "unbound-out"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = kaggle_mod.collect(
                "toy",
                fake_no_submit,
                unbound_out,
                None,
                root=fresh_root,
                allow_unbound=True,
            )
        self.assertEqual(rc, 0)
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["binding"], "unbound")
        self.assertTrue(summary["unbound"])

        # Direct verify() without receipt or expect_bundle marks unbound=True
        vbuf = io.StringIO()
        with redirect_stdout(vbuf):
            vrc = kaggle_mod.verify(unbound_out)
        self.assertEqual(vrc, 0)
        vsummary = json.loads(vbuf.getvalue())
        self.assertEqual(vsummary["binding"], "unbound")
        self.assertTrue(vsummary["unbound"])

    def test_verify_reconciles_bootstrap_manifest_and_unlisted_results(self) -> None:
        """Verify reconciles bootstrap vs manifest and rejects unlisted result files."""
        fake = FakeKaggle(self.tmp)
        self.assertEqual(kaggle_mod.submit("toy", fake, self.root), 0)
        good = self.tmp / "good"
        self.assertEqual(kaggle_mod.collect("toy", fake, good, None, root=self.root), 0)

        # Bootstrap run_job_exit != manifest exit_code
        bad_exit = self.tmp / "bad-exit"
        shutil.copytree(good, bad_exit)
        boot_p = bad_exit / "kaggle_bootstrap.json"
        boot = json.loads(boot_p.read_text(encoding="utf-8"))
        boot["run_job_exit"] = 9
        boot_p.write_text(json.dumps(boot), encoding="utf-8")
        self.assertEqual(kaggle_mod.verify(bad_exit), 1)

        # Bootstrap job != manifest job
        bad_job = self.tmp / "bad-job"
        shutil.copytree(good, bad_job)
        boot_p2 = bad_job / "kaggle_bootstrap.json"
        boot2 = json.loads(boot_p2.read_text(encoding="utf-8"))
        boot2["job"] = "other"
        boot_p2.write_text(json.dumps(boot2), encoding="utf-8")
        self.assertEqual(kaggle_mod.verify(bad_job), 1)

        # Unlisted extra file inside results/ rejected
        extra_res = self.tmp / "extra-res"
        shutil.copytree(good, extra_res)
        (extra_res / DEFAULT_RESULT_DIR / "results" / "unlisted.txt").write_text(
            "rogue\n", encoding="utf-8"
        )
        self.assertEqual(kaggle_mod.verify(extra_res), 1)

    def test_a_job_killed_by_a_signal_is_collected_with_its_exit_code(self) -> None:
        """A signal death on Kaggle is a job failure, not a bootstrap/manifest mismatch."""
        if os.name != "posix":
            self.skipTest("POSIX signals only")
        killed = toy_job(
            command=["{python}", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"]
        )
        del killed["expect_stdout"]
        root = make_repo(self.tmp / "r3", {"toy": killed})
        fake = FakeKaggle(self.tmp / "r3")
        self.assertEqual(kaggle_mod.submit("toy", fake, root), 0)
        got = self.tmp / "r3" / "got"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kaggle_mod.collect("toy", fake, got, None, root=root), 137)
        m = json.loads((got / DEFAULT_RESULT_DIR / "manifest.json").read_text(encoding="utf-8"))
        boot = json.loads((got / "kaggle_bootstrap.json").read_text(encoding="utf-8"))
        self.assertEqual((m["exit_code"], m["signal"], boot["run_job_exit"]), (137, 9, 137))

    def test_verify_accepts_post_run_error_and_old_negative_exit_codes(self) -> None:
        """``run`` exits 2 after a post_run_error, and older runners stored ``-N`` for signals."""
        fake = FakeKaggle(self.tmp)
        self.assertEqual(kaggle_mod.submit("toy", fake, self.root), 0)
        good = self.tmp / "good"
        self.assertEqual(kaggle_mod.collect("toy", fake, good, None, root=self.root), 0)

        def variant(name: str, run_job_exit: int, **manifest_fields: object) -> Path:
            target = self.tmp / name
            shutil.copytree(good, target)
            boot_p = target / "kaggle_bootstrap.json"
            boot = json.loads(boot_p.read_text(encoding="utf-8"))
            boot["run_job_exit"] = run_job_exit
            boot_p.write_text(json.dumps(boot), encoding="utf-8")
            man_p = target / DEFAULT_RESULT_DIR / "manifest.json"
            man = json.loads(man_p.read_text(encoding="utf-8"))
            man.update(manifest_fields)
            man_p.write_text(json.dumps(man), encoding="utf-8")
            return target

        with contextlib.redirect_stdout(io.StringIO()):
            post_err = variant("post-err", 2, post_run_error="recording the results failed: disk full")
            self.assertEqual(kaggle_mod.verify(post_err), 2)
            self.assertEqual(kaggle_mod.verify(variant("post-err-bad", 9, post_run_error="x")), 1)
            self.assertEqual(kaggle_mod.verify(variant("old-signal", 247, exit_code=-9)), 137)
            self.assertEqual(kaggle_mod.verify(variant("old-signal-bad", 137, exit_code=-9)), 1)


if __name__ == "__main__":
    unittest.main()
