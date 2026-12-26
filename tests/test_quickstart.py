"""End-to-end offline tests verifying README quickstart commands and workflow templates."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

from reprojob import run as run_mod

REPO = Path(__file__).resolve().parent.parent


class QuickstartTest(unittest.TestCase):
    """Run every offline README quickstart command as a subprocess from the repo root."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "reprojob", *args],
            cwd=REPO,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_quickstart_run_list_and_smoke(self) -> None:
        """Quickstart step 2: list jobs and run smoke from repo root with --jobs-dir."""
        listed = self._run_cli("run", "--list", "--jobs-dir", "examples/jobs")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("smoke", listed.stdout)
        self.assertIn("unit-tests", listed.stdout)

        out = self.tmp / "reprojob-smoke"
        ran = self._run_cli("run", "smoke", "--jobs-dir", "examples/jobs", "--out", str(out))
        self.assertEqual(ran.returncode, 0, ran.stderr)
        manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["exit_code"], 0)
        self.assertTrue(manifest["stdout_matches_expected"])
        self.assertTrue((out / "results" / "examples" / "scripts" / "summary.json").is_file())

    def test_quickstart_kaggle_build_and_local_verify(self) -> None:
        """Quickstart step 3: build offline Kaggle bundle for smoke and verify execution."""
        from tests._helpers import git

        # Verify the exact README command against the repository itself when .git is present
        if (REPO / ".git").exists():
            direct_out = self.tmp / "kaggle-smoke-direct"
            built_direct = self._run_cli(
                "kaggle",
                "build",
                "smoke",
                "--owner",
                "your-kaggle-user",
                "--out",
                str(direct_out),
                "--jobs-dir",
                "examples/jobs",
            )
            self.assertEqual(built_direct.returncode, 0, built_direct.stderr)
            direct_info = json.loads(built_direct.stdout)
            self.assertEqual(direct_info["kernel"], "your-kaggle-user/reprojob-smoke")
            self.assertTrue((direct_out / "reprojob_smoke.py").is_file())
            self.assertTrue((direct_out / "kernel-metadata.json").is_file())

        # Also test full build -> execute -> verify against a clean committed copy of examples/
        clone = self.tmp / "fresh-clone"
        shutil.copytree(REPO / "examples", clone / "examples")
        git(clone, "init", "-q")
        git(clone, "add", "-A")
        git(clone, "commit", "-q", "-m", "fresh clone of examples")

        out = self.tmp / "kaggle-smoke"
        built = subprocess.run(
            [
                sys.executable,
                "-m",
                "reprojob",
                "kaggle",
                "build",
                "smoke",
                "--owner",
                "your-kaggle-user",
                "--out",
                str(out),
                "--jobs-dir",
                "examples/jobs",
            ],
            cwd=clone,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(built.returncode, 0, built.stderr)
        info = json.loads(built.stdout)
        self.assertFalse(info["uncommitted_changes"])
        self.assertEqual(info["kernel"], "your-kaggle-user/reprojob-smoke")

        working = self.tmp / "kaggle-working"
        working.mkdir()
        env = {**os.environ, "REPROJOB_KAGGLE_WORKING": str(working)}
        subprocess.run(
            [sys.executable, str(out / "reprojob_smoke.py")],
            check=True,
            env=env,
            capture_output=True,
            cwd=self.tmp,
        )
        verified = self._run_cli(
            "kaggle",
            "verify",
            str(working),
            "--expect-bundle",
            info["bundle_sha256"],
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)

    def test_quickstart_publish_verify_example_dataset(self) -> None:
        """Quickstart step 4: verify the committed synthetic example dataset."""
        res = self._run_cli("publish", "verify", "examples/dataset")
        self.assertEqual(res.returncode, 0, res.stderr)
        summary = json.loads(res.stdout)
        self.assertEqual(summary["listed"], 1)
        self.assertGreaterEqual(summary["files"], 4)

    def test_example_workflows_install_reprojob_not_dot(self) -> None:
        """Example workflow templates install reprojob itself, never '.' of the user's repo."""
        workflows_dir = REPO / "examples" / "workflows"
        files = sorted(workflows_dir.glob("*.yml"))
        self.assertTrue(files)
        bad_install = re.compile(r'pip install[^\n]*\s+["\']?\.(?:\[[^\]]+\])?["\']?(\s|$)')
        for wf in files:
            text = wf.read_text(encoding="utf-8")
            self.assertNotRegex(text, bad_install, f"{wf.name} must not pip install '.'")
            self.assertIn("reprojob", text)

    def test_unit_tests_example_job_paths_and_no_git_worktree(self) -> None:
        """Unit-tests.json includes examples/ and quickstart tests pass without .git/."""
        spec = json.loads((REPO / "examples" / "jobs" / "unit-tests.json").read_text(encoding="utf-8"))
        self.assertIn("examples", spec["paths"])

        work_copy = self.tmp / "work-copy"
        for name in ("reprojob", "tests", "examples"):
            shutil.copytree(REPO / name, work_copy / name)
        shutil.copy2(REPO / "pyproject.toml", work_copy / "pyproject.toml")

        res = subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "tests.test_quickstart.QuickstartTest.test_quickstart_run_list_and_smoke",
                "tests.test_quickstart.QuickstartTest.test_quickstart_kaggle_build_and_local_verify",
                "tests.test_quickstart.QuickstartTest.test_quickstart_publish_verify_example_dataset",
                "tests.test_quickstart.QuickstartTest.test_example_workflows_install_reprojob_not_dot",
                "tests.test_run.LoadJobTest.test_example_jobs_are_valid_and_smoke_runs",
            ],
            cwd=work_copy,
            env={**os.environ, "PYTHONPATH": str(work_copy)},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)

    @staticmethod
    def _extract_step_run_block(workflow_text: str, step_name: str) -> tuple[str, str]:
        marker = f"      - name: {step_name}\n"
        start = workflow_text.index(marker) + len(marker)
        next_step = workflow_text.find("\n      - ", start)
        if next_step == -1:
            next_step = len(workflow_text)
        block = workflow_text[start:next_step]
        run_match = re.search(r"        run:\s*\|\n((?:          [^\n]*\n?|\n)+)", block)
        if not run_match:
            raise AssertionError(f"step {step_name!r} does not have a multiline run block")
        return block, textwrap.dedent(run_match.group(1))

    def test_compute_and_datapub_workflows_fail_on_piped_cli_errors(self) -> None:
        """Submit/publish steps use bash pipefail so tee never masks CLI failures."""
        compute_text = (REPO / "examples" / "workflows" / "compute.yml").read_text(encoding="utf-8")
        datapub_text = (REPO / "examples" / "workflows" / "datapub.yml").read_text(encoding="utf-8")

        submit_block, submit_script = self._extract_step_run_block(
            compute_text, "Submit Kaggle kernel"
        )
        self.assertIn("shell: bash", submit_block)
        self.assertIn("pipefail", submit_script)

        collect_block, collect_script = self._extract_step_run_block(
            compute_text, "Collect and verify Kaggle kernel results"
        )
        self.assertIn("shell: bash", collect_block)

        self.assertRegex(datapub_text, r"defaults:\s*\n\s*run:\s*\n\s*shell:\s*bash")
        _, dp_verify_script = self._extract_step_run_block(
            datapub_text, "Verify SHA256SUMS and required files"
        )
        self.assertIn("pipefail", dp_verify_script)
        _, dp_hf_script = self._extract_step_run_block(
            datapub_text, "Publish private dataset to Hugging Face"
        )
        self.assertIn("pipefail", dp_hf_script)

        bash_bin = shutil.which("bash")
        if bash_bin is None:
            self.skipTest("bash not available on PATH")

        stub_bin = self.tmp / "bin"
        stub_bin.mkdir()
        stub_exe = stub_bin / "reprojob"
        stub_exe.write_text(
            "#!/bin/sh\n"
            'if [ "$1 $2" = "kaggle collect" ]; then\n'
            '  while [ "$#" -gt 0 ] && [ "$1" != "--receipt" ]; do shift; done\n'
            '  [ "$#" -ge 2 ] && [ -s "$2" ] || exit 9\n'
            'fi\n'
            "echo stub-output\n"
            'exit "${STUB_EXIT:-1}"\n',
            encoding="utf-8",
        )
        stub_exe.chmod(0o755)
        stub_gh = stub_bin / "gh"
        stub_gh.write_text(
            "#!/bin/sh\n"
            '[ "$*" = "run download 123 --name compute-smoke-kaggle-submit-123 --dir $7" ] || exit 8\n'
            'echo "{}" > "$7/submit-receipt.json"\n',
            encoding="utf-8",
        )
        stub_gh.chmod(0o755)
        summary = self.tmp / "step-summary.md"
        base_env = {
            **os.environ,
            "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
            "JOB": "smoke",
            "OUT_DIR": str(self.tmp / "out"),
            "EXPECT_BUNDLE": "",
            "SUBMIT_RUN_ID": "123",
            "BRANCH": "sample-data",
            "COMMIT": "0" * 40,
            "GITHUB_STEP_SUMMARY": str(summary),
        }

        # Submit exiting 1 must exit 1 even when piped to tee
        res_submit = subprocess.run(
            [bash_bin, "-e", "-c", submit_script],
            env={**base_env, "STUB_EXIT": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_submit.returncode, 1)

        missing_run = subprocess.run(
            [bash_bin, "-e", "-c", collect_script],
            env={**base_env, "SUBMIT_RUN_ID": ""},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(missing_run.returncode, 2)
        self.assertIn("provide the run ID", missing_run.stdout)

        # Collect exiting 75 prints notice and exits 0; exiting 1 fails with 1
        res_pending = subprocess.run(
            [bash_bin, "-e", "-c", collect_script],
            env={**base_env, "STUB_EXIT": "75"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_pending.returncode, 0)
        self.assertIn("::notice::", res_pending.stdout)

        res_collect_fail = subprocess.run(
            [bash_bin, "-e", "-c", collect_script],
            env={**base_env, "STUB_EXIT": "1"},
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_collect_fail.returncode, 1)

        # datapub verify and hf steps exiting 1 must exit 1
        for dp_script in (dp_verify_script, dp_hf_script):
            res_dp = subprocess.run(
                [bash_bin, "-e", "-c", dp_script],
                env={**base_env, "STUB_EXIT": "1"},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res_dp.returncode, 1)

    def test_manifest_in_includes_test_helpers_examples_and_release_docs(self) -> None:
        """The source distribution includes tests, examples, and release documentation."""
        manifest_file = REPO / "MANIFEST.in"
        if not manifest_file.is_file():
            self.skipTest("MANIFEST.in not present in minimal job workspace copy")
        content = manifest_file.read_text(encoding="utf-8")
        for expected in (
            "recursive-include tests *.py",
            "recursive-include examples *",
            "include docs/DESIGN.md docs/ROADMAP.md",
            "include LICENSE README.md CHANGELOG.md ROADMAP.md CONTRIBUTING.md SECURITY.md pyproject.toml",
        ):
            self.assertIn(expected, content)


if __name__ == "__main__":
    unittest.main()
