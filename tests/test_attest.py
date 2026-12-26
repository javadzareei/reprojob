"""Tests for reprojob.attest, `reprojob attest` CLI, and workflow integration (offline)."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from reprojob import attest as attest_mod
from reprojob import cli
from reprojob import run as run_mod
from tests._helpers import make_repo, toy_job
from tests.test_verify import _build_run_dir

REPO = Path(__file__).resolve().parent.parent
COMPUTE_WORKFLOW = REPO / "examples" / "workflows" / "compute.yml"


def _workflow_jobs(text: str) -> dict[str, str]:
    """Split a workflow into the text of its jobs (the standard library has no YAML parser)."""
    parts = re.split(r"(?m)^  ([\w-]+):\n", text.split("\njobs:\n", 1)[1])
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def _job_permissions(job: str) -> dict[str, str]:
    block = re.search(r"(?m)^    permissions:\n((?:      .*\n)+)", job)
    return dict(line.strip().split(": ") for line in block[1].splitlines()) if block else {}


class AttestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(run_mod._rmtree_force, self.tmp)

    def _validate_statement_schema(self, statement: dict) -> None:
        self.assertEqual(statement.get("_type"), "https://in-toto.io/Statement/v1")
        self.assertEqual(
            statement.get("predicateType"),
            "https://github.com/javadzareei/reprojob/blob/main/docs/attestation-v1.md",
        )
        subjects = statement.get("subject")
        self.assertIsInstance(subjects, list)
        names = []
        for entry in subjects:
            self.assertIsInstance(entry, dict)
            self.assertIsInstance(entry.get("name"), str)
            digest = entry.get("digest")
            self.assertIsInstance(digest, dict)
            self.assertRegex(digest.get("sha256", ""), r"^[0-9a-f]{64}$")
            names.append(entry["name"])
        self.assertEqual(names, sorted(names))
        self.assertIsInstance(statement.get("predicate"), dict)
        self.assertRegex(statement["predicate"].get("manifest_sha256", ""), r"^[0-9a-f]{64}$")

    def test_attest_writes_deterministic_redacted_intoto_and_predicate(self) -> None:
        """Attest writes valid sorted in-toto + predicate JSON, redacting host/env by default."""
        run_dir = _build_run_dir(
            self.tmp,
            "run-one",
            files={"z.csv": b"z\n", "a/b.txt": b"b\n"},
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc1 = cli.main(["attest", str(run_dir)])
        self.assertEqual(rc1, 0)
        self.assertIn("(4 subjects)", buf.getvalue())

        stmt_path = run_dir / attest_mod.STATEMENT_FILE
        pred_path = run_dir / attest_mod.PREDICATE_FILE
        first_stmt = stmt_path.read_bytes()
        first_pred = pred_path.read_bytes()

        statement = json.loads(first_stmt.decode("utf-8"))
        predicate = json.loads(first_pred.decode("utf-8"))
        self._validate_statement_schema(statement)
        self.assertEqual(statement["predicate"], predicate)
        self.assertEqual(
            [s["name"] for s in statement["subject"]],
            ["results/a/b.txt", "results/z.csv", "stderr.txt", "stdout.txt"],
        )

        expected_manifest_sha = hashlib.sha256((run_dir / "manifest.json").read_bytes()).hexdigest()
        self.assertEqual(predicate["manifest_sha256"], expected_manifest_sha)

        env = predicate["environment"]
        self.assertNotIn("cpu_model", env)
        self.assertNotIn("mem_total_mb", env)
        self.assertNotIn("job_python_env", env)
        self.assertRegex(env["host_details_sha256"], r"^[0-9a-f]{64}$")
        self.assertRegex(env["job_python_env_sha256"], r"^[0-9a-f]{64}$")

        # Second invocation produces byte-identical output files
        with contextlib.redirect_stdout(io.StringIO()):
            rc2 = cli.main(["attest", str(run_dir)])
        self.assertEqual(rc2, 0)
        self.assertEqual(stmt_path.read_bytes(), first_stmt)
        self.assertEqual(pred_path.read_bytes(), first_pred)

    def test_include_host_env_flag_preserves_host_and_env_values(self) -> None:
        """--include-host-env keeps host details and job_python_env in the predicate."""
        run_dir = _build_run_dir(self.tmp, "run-full")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = attest_mod.main([str(run_dir), "--include-host-env", "--json"])
        self.assertEqual(rc, 0)
        summary = json.loads(buf.getvalue())
        self.assertTrue(summary["include_host_env"])

        predicate = json.loads((run_dir / attest_mod.PREDICATE_FILE).read_text(encoding="utf-8"))
        env = predicate["environment"]
        self.assertEqual(env["cpu_model"], "Synthetic CPU")
        self.assertEqual(env["mem_total_mb"], 4096)
        self.assertEqual(env["job_python_env"], {"PYTHONPATH": "/opt/libs", "PYTHONHASHSEED": "42"})
        self.assertNotIn("host_details_sha256", env)
        self.assertNotIn("job_python_env_sha256", env)

    def test_attest_refuses_unverified_or_strict_failing_runs(self) -> None:
        """Attest refuses tampered folders (exit 1) and strict failures (exit 3) without writing."""
        bad = _build_run_dir(self.tmp, "tampered")
        (bad / "results" / "out.txt").write_bytes(b"tampered\n")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(attest_mod.main([str(bad)]), 1)
        self.assertFalse((bad / attest_mod.STATEMENT_FILE).exists())
        self.assertFalse((bad / attest_mod.PREDICATE_FILE).exists())

        mismatch = _build_run_dir(self.tmp, "mismatch")
        m = json.loads((mismatch / "manifest.json").read_text(encoding="utf-8"))
        m["environment"]["matches_lock"] = False
        (mismatch / "manifest.json").write_text(json.dumps(m), encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(attest_mod.main([str(mismatch), "--strict"]), 3)
        self.assertFalse((mismatch / attest_mod.STATEMENT_FILE).exists())

        post_err = _build_run_dir(
            self.tmp,
            "post-err",
            manifest_overrides={"post_run_error": "recording the results failed: /home/alice/disk"},
        )
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(attest_mod.main([str(post_err)]), 2)
        self.assertIn("refusing to attest", err.getvalue())
        self.assertFalse((post_err / attest_mod.STATEMENT_FILE).exists())
        self.assertFalse((post_err / attest_mod.PREDICATE_FILE).exists())

    def test_default_predicate_leaves_no_host_paths_in_command_or_symlinks(self) -> None:
        """Default predicate omits host paths in interpreter, command, and result_symlinks."""
        run_dir = _build_run_dir(self.tmp, "host-paths")
        m_path = run_dir / "manifest.json"
        m = json.loads(m_path.read_text(encoding="utf-8"))
        m["environment"]["interpreter"] = "/home/alice/venv/bin/python"
        m["environment"]["platform"] = "Linux-6.8-alice"
        m["environment"]["codespace"] = "alice-space"
        m["command"] = ["/home/alice/venv/bin/python", "job.py", "--flag"]
        m["job_spec"] = {"command": ["{python}", "job.py", "--flag"]}
        m["result_symlinks"] = [
            {"path": "toy/sub/out.lnk", "target": "/home/alice/secret/data.txt", "status": "new"}
        ]
        m_path.write_text(json.dumps(m, indent=1, sort_keys=True) + "\n", encoding="utf-8")

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(attest_mod.main([str(run_dir)]), 0)

        stmt_text = (run_dir / attest_mod.STATEMENT_FILE).read_text(encoding="utf-8")
        pred_text = (run_dir / attest_mod.PREDICATE_FILE).read_text(encoding="utf-8")
        self.assertNotIn("/home/alice", stmt_text)
        self.assertNotIn("/home/alice", pred_text)
        self.assertNotIn("alice-space", pred_text)

        pred = json.loads(pred_text)
        self.assertEqual(pred["command"], ["{python}", "job.py", "--flag"])
        self.assertEqual(pred["result_symlinks"][0]["path"], "toy/sub/out.lnk")
        self.assertNotIn("target", pred["result_symlinks"][0])
        self.assertRegex(pred["result_symlinks"][0]["target_sha256"], r"^[0-9a-f]{64}$")

        # --include-host-env keeps raw command, interpreter, and symlink targets
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(attest_mod.main([str(run_dir), "--include-host-env"]), 0)
        full_pred = json.loads((run_dir / attest_mod.PREDICATE_FILE).read_text(encoding="utf-8"))
        self.assertEqual(full_pred["command"][0], "/home/alice/venv/bin/python")
        self.assertEqual(full_pred["environment"]["interpreter"], "/home/alice/venv/bin/python")
        self.assertEqual(full_pred["result_symlinks"][0]["target"], "/home/alice/secret/data.txt")

    def test_real_runs_leave_no_host_path_in_the_attestation(self) -> None:
        """Wherever ``{python}`` stands in the command, the interpreter's path is not published."""
        named = Path(sys.executable).name
        commands = {
            "first": ["{python}", "job.py"],
            "later": [named, "job.py", "0", "{python}"],
            "shell": ["sh", "-c", '"$0" job.py', "{python}"],
        }
        root = make_repo(self.tmp, {name: toy_job(command=c) for name, c in commands.items()})
        path = os.pathsep.join([str(Path(sys.executable).parent), os.environ.get("PATH", "")])
        host_paths = {str(self.tmp), str(self.tmp.resolve()), str(Path(sys.executable).parent)}
        for name, command in commands.items():
            out = self.tmp / f"out-{name}"
            with (
                self.subTest(name),
                mock.patch.dict(os.environ, {"PATH": path}),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(run_mod.run(name, root, out), 0)
                self.assertEqual(attest_mod.main([str(out)]), 0)
                for filename in (attest_mod.STATEMENT_FILE, attest_mod.PREDICATE_FILE):
                    text = (out / filename).read_text(encoding="utf-8")
                    self.assertEqual([p for p in host_paths if p in text], [])
                predicate = json.loads((out / attest_mod.PREDICATE_FILE).read_text(encoding="utf-8"))
                self.assertEqual(predicate["command"], command)

                self.assertEqual(attest_mod.main([str(out), "--include-host-env"]), 0)
                full = json.loads((out / attest_mod.PREDICATE_FILE).read_text(encoding="utf-8"))
                self.assertIn(sys.executable, full["command"])

    def test_a_link_in_place_of_an_expected_file_hides_its_target(self) -> None:
        """``expected_sha256`` names the target of such a link; the attestation must not."""
        code = "import os; open('real.csv', 'w').close(); os.symlink(os.path.abspath('real.csv'), 'r.csv')"
        spec = toy_job(command=["{python}", "-c", code], expect_sha256={"toy/sub/r.csv": "0" * 64})
        root = make_repo(self.tmp, {"link": spec})
        out = self.tmp / "out"
        with contextlib.redirect_stdout(io.StringIO()):
            run_mod.run("link", root, out)
            self.assertIn(str(out), (out / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(attest_mod.main([str(out)]), 0)
        for filename in (attest_mod.STATEMENT_FILE, attest_mod.PREDICATE_FILE):
            text = (out / filename).read_text(encoding="utf-8")
            self.assertNotIn(self.tmp.name, text)
        self.assertEqual(json.loads(text)["expected_sha256"]["toy/sub/r.csv"]["got"], "symlink")

    def test_a_command_without_a_job_spec_is_hashed(self) -> None:
        """A manifest that lacks the job file's command shows only a hash of what was run."""
        run_dir = _build_run_dir(
            self.tmp, "no-spec", manifest_overrides={"command": ["/home/alice/bin/python", "job.py"]}
        )
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(attest_mod.main([str(run_dir)]), 0)
        text = (run_dir / attest_mod.PREDICATE_FILE).read_text(encoding="utf-8")
        self.assertNotIn("/home/alice", text)
        self.assertNotIn("command", json.loads(text))
        self.assertRegex(json.loads(text)["command_sha256"], r"^[0-9a-f]{64}$")

    def test_attest_refuses_symlinked_output_path(self) -> None:
        """Attest refuses to overwrite a symlinked attestation output file."""
        run_dir = _build_run_dir(self.tmp, "sym-out")
        stmt_path = run_dir / attest_mod.STATEMENT_FILE
        orig_is_symlink = Path.is_symlink

        def fake_is_symlink(self_path: Path) -> bool:
            if self_path == stmt_path:
                return True
            return orig_is_symlink(self_path)

        with (
            mock.patch.object(Path, "is_symlink", fake_is_symlink),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(attest_mod.main([str(run_dir)]), 1)

    def test_compute_workflow_opts_into_signing(self) -> None:
        """The example workflow signs only on request, and with the documented predicate type."""
        wf = COMPUTE_WORKFLOW.read_text(encoding="utf-8")
        self.assertRegex(wf, r"      attest:\n(?:        .*\n)*        default: false\n")
        self.assertIn(f"predicate-type: {attest_mod.PREDICATE_TYPE}\n", _workflow_jobs(wf)["sign"])
        # `examples/jobs/unit-tests.json` omits docs/ when staging the isolated work tree.
        guide = REPO / "docs" / "attestation.md"
        if guide.is_file():
            page = REPO / "docs" / attest_mod.PREDICATE_TYPE.rpartition("/docs/")[2]
            self.assertIn(f"\n{attest_mod.PREDICATE_TYPE}\n", page.read_text(encoding="utf-8"))
            self.assertIn(
                f"--predicate-type {attest_mod.PREDICATE_TYPE}\n", guide.read_text(encoding="utf-8")
            )

    def test_github_can_look_the_predicate_type_up(self) -> None:
        """GitHub's API answers 422 for a predicate type with ``#`` or ``_``."""
        self.assertRegex(attest_mod.PREDICATE_TYPE, r"\Ahttps://[A-Za-z0-9./-]+\Z")

    def test_compute_workflow_keeps_signing_rights_away_from_the_users_code(self) -> None:
        """The job that runs the user's code can only read; the job that can sign runs none of it."""
        wf = COMPUTE_WORKFLOW.read_text(encoding="utf-8")
        jobs = _workflow_jobs(wf)
        self.assertEqual(set(jobs), {"run", "sign"})
        self.assertRegex(wf, r"(?m)^permissions:\n  contents: read\n\n")

        self.assertIn("reprojob run ", jobs["run"])
        self.assertEqual(_job_permissions(jobs["run"]), {"contents": "read", "actions": "read"})
        self.assertNotIn("reprojob attest", jobs["run"])
        self.assertNotIn("actions/attest@", jobs["run"])

        sign = jobs["sign"]
        self.assertEqual(_job_permissions(sign), {"id-token": "write", "attestations": "write"})
        self.assertRegex(sign, r"(?m)^    needs: run$")
        self.assertRegex(
            sign,
            r"(?m)^    if: inputs\.attest && "
            r"\(inputs\.backend == 'actions' \|\| inputs\.backend == 'self-hosted'\)$",
        )
        self.assertNotIn("actions/checkout", sign)
        commands = re.findall(r"(?m)^ +(?:- )?run: (.*)$", sign)
        self.assertEqual(len(commands), 2, commands)
        self.assertRegex(commands[0], r'^python -m pip install --quiet "reprojob==[0-9.]+"$')
        self.assertEqual(commands[1], 'reprojob attest "$RUN_DIR"')
        uses = re.findall(r"(?m)^ +(?:- )?uses: (.*)$", sign)
        self.assertEqual(
            [u.split("@")[0] for u in uses],
            [
                "actions/setup-python",
                "actions/download-artifact",
                "actions/attest",
                "actions/upload-artifact",
            ],
        )
        for ref in uses:
            self.assertRegex(ref, r"^[\w/-]+@[0-9a-f]{40} # v[0-9.]+$")
        # Versions before 7 can write outside `path` when the archive is crafted (GHSA-6jrj-vc65-c983),
        # and the user's code can shape this archive.
        self.assertGreaterEqual(int(uses[1].split(" # v")[1].split(".")[0]), 7)

    def test_compute_workflow_hands_the_whole_run_to_the_signing_job(self) -> None:
        """The signing job downloads the artifact of the compute job, dot files included."""
        jobs = _workflow_jobs(COMPUTE_WORKFLOW.read_text(encoding="utf-8"))
        name = "name: compute-${{ env.JOB }}-${{ env.BACKEND }}-${{ github.run_id }}\n"
        for job in jobs.values():
            self.assertEqual(job.count(name), 1)
            self.assertIn("      JOB: ${{ inputs.job }}\n", job)
            self.assertIn("      BACKEND: ${{ inputs.backend }}\n", job)
        self.assertIn("          include-hidden-files: ${{ inputs.attest }}\n", jobs["run"])
        self.assertIn("          path: ${{ env.RUN_DIR }}\n", jobs["sign"])
        for subject in ("results/**", "stdout.txt", "stderr.txt"):
            self.assertIn(f"            ${{{{ env.RUN_DIR }}}}/{subject}\n", jobs["sign"])

    def test_attest_accepts_only_a_complete_copy_of_a_run(self) -> None:
        """A copy without dot files (what an artifact holds by default) is refused; a full one is not."""
        run_dir = _build_run_dir(self.tmp, "original", files={"a.csv": b"a\n", "toy/.hidden.csv": b"h\n"})

        without_dot_files = self.tmp / "without-dot-files"
        shutil.copytree(run_dir, without_dot_files, ignore=shutil.ignore_patterns(".*"))
        stderr = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr):
            self.assertEqual(attest_mod.main([str(without_dot_files)]), 1)
        self.assertIn("toy/.hidden.csv", stderr.getvalue())
        self.assertFalse((without_dot_files / attest_mod.PREDICATE_FILE).exists())

        full = self.tmp / "full"
        shutil.copytree(run_dir, full)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(attest_mod.main([str(run_dir)]), 0)
            self.assertEqual(attest_mod.main([str(full)]), 0)
        for name in (attest_mod.STATEMENT_FILE, attest_mod.PREDICATE_FILE):
            self.assertEqual((full / name).read_bytes(), (run_dir / name).read_bytes())


if __name__ == "__main__":
    unittest.main()
