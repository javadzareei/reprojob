"""Tests for the unified reprojob CLI dispatcher."""

from __future__ import annotations

import hashlib
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from reprojob import cli
from reprojob.config import DEFAULT_RESULT_DIR
from tests._helpers import git, make_repo, toy_job


class CliTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_cli_run_list_and_execute(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(["run", "--list", "--root", str(root)])
        self.assertEqual(rc, 0)
        self.assertIn("toy", buf.getvalue())

        out = self.tmp / "run-out"
        rc = cli.main(["run", "toy", "--root", str(root), "--out", str(out)])
        self.assertEqual(rc, 0)
        self.assertTrue((out / "manifest.json").is_file())

    def test_cli_kaggle_build_and_verify(self) -> None:
        root = make_repo(self.tmp, {"toy": toy_job()})
        built = self.tmp / "kbuild"
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli.main(
                [
                    "kaggle",
                    "build",
                    "toy",
                    "--owner",
                    "someone",
                    "--out",
                    str(built),
                    "--root",
                    str(root),
                ]
            )
        self.assertEqual(rc, 0)
        info = json.loads(buf.getvalue())
        self.assertEqual(info["kernel"], "someone/reprojob-toy")

        # Execute the built bootstrap locally, then verify via `reprojob kaggle verify`
        working = self.tmp / "working"
        working.mkdir()
        meta = json.loads((built / "kernel-metadata.json").read_text(encoding="utf-8"))
        import os
        import subprocess
        import sys

        env = {**os.environ, "REPROJOB_KAGGLE_WORKING": str(working)}
        subprocess.run(
            [sys.executable, str(built / meta["code_file"])],
            check=True,
            env=env,
            capture_output=True,
        )
        rc = cli.main(
            [
                "kaggle",
                "verify",
                str(working),
                "--expect-bundle",
                info["bundle_sha256"],
                "--result-dir",
                DEFAULT_RESULT_DIR,
            ]
        )
        self.assertEqual(rc, 0)

    def test_cli_fetch_and_publish_verify(self) -> None:
        job = toy_job(data_branches=["sample-data"])
        del job["expect_stdout"]
        cfg_toml = '[data]\nallowed_branches = ["sample-data"]\n'
        root = make_repo(self.tmp / "r", {"d": job}, config_toml=cfg_toml)
        remote = self.tmp / "remote"
        remote.mkdir()
        git(remote, "init", "-q")
        (remote / "a.txt").write_text("ok\n", encoding="utf-8")
        git(remote, "add", "-A")
        git(remote, "commit", "-q", "-m", "data")
        git(remote, "branch", "-M", "sample-data")
        git(root, "remote", "add", "origin", str(remote))

        self.assertEqual(cli.main(["fetch", "d", "--root", str(root)]), 0)
        self.assertTrue((root / "data-in" / "sample-data" / "a.txt").is_file())

        ds = self.tmp / "ds"
        ds.mkdir()
        payload = b"1,2\n"
        (ds / "file.csv").write_bytes(payload)
        (ds / "SHA256SUMS").write_text(
            f"{hashlib.sha256(payload).hexdigest()}  ./file.csv\n", encoding="utf-8"
        )
        (ds / "README.md").write_text("readme\n", encoding="utf-8")
        (ds / "LICENSE").write_text("MIT\n", encoding="utf-8")
        self.assertEqual(cli.main(["publish", "verify", str(ds)]), 0)

    def test_cli_version_exits_zero(self) -> None:
        with self.assertRaises(SystemExit) as cm:
            cli.main(["--version"])
        self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
