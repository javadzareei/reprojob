"""Regression tests for local Kaggle verify enforcement and mounted dataset versions."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from reprojob import kaggle as kaggle_mod
from reprojob import run as run_mod
from reprojob.config import DEFAULT_RESULT_DIR
from tests._helpers import FakeKaggle, make_repo, toy_job


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class KaggleVerifyIntegrityTest(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_substituted_consistent_output_tree_fails_verify_with_receipt(self) -> None:
        """An internally consistent forged output tree must not pass receipt-bound verify."""
        made_sha = _sha256_bytes(b"made\n")
        root = make_repo(
            self.tmp,
            {"toy": toy_job(expect_sha256={"toy/sub/made.txt": made_sha})},
        )
        fake = FakeKaggle(self.tmp)
        receipt = self.tmp / "receipt.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kaggle_mod.submit("toy", fake, root, receipt_path=receipt), 0)
        good = self.tmp / "good"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kaggle_mod.collect("toy", fake, good, root=root, receipt_path=receipt), 0)

        # Case 1: Substitute stdout.txt and made.txt with a self-consistent forged manifest,
        # and lie that stdout_matches_expected and expected_sha256_all_ok are True.
        forged = self.tmp / "forged-both"
        shutil.copytree(good, forged)
        res_dir = forged / DEFAULT_RESULT_DIR
        fake_stdout = b"forged stdout\n"
        fake_made = b"forged result\n"
        (res_dir / "stdout.txt").write_bytes(fake_stdout)
        (res_dir / "results" / "toy" / "sub" / "made.txt").write_bytes(fake_made)
        mpath = res_dir / "manifest.json"
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        manifest["stdout_sha256"] = _sha256_bytes(fake_stdout)
        for entry in manifest["results"]:
            if entry["path"] == "toy/sub/made.txt":
                entry["sha256"] = _sha256_bytes(fake_made)
                entry["bytes"] = len(fake_made)
        manifest["stdout_matches_expected"] = True
        manifest["expected_sha256_all_ok"] = True
        manifest["expected_sha256"] = {
            "toy/sub/made.txt": {
                "expected": _sha256_bytes(fake_made),
                "got": _sha256_bytes(fake_made),
                "ok": True,
            }
        }
        mpath.write_text(json.dumps(manifest), encoding="utf-8")

        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = kaggle_mod.verify(forged, receipt_path=receipt)
        self.assertEqual(rc, 1)
        self.assertIn("pre-submit expect_stdout", err.getvalue())

        # Case 2: Keep stdout valid, substitute only results/toy/sub/made.txt with forged manifest.
        forged_res = self.tmp / "forged-res"
        shutil.copytree(good, forged_res)
        res_dir2 = forged_res / DEFAULT_RESULT_DIR
        (res_dir2 / "results" / "toy" / "sub" / "made.txt").write_bytes(fake_made)
        mpath2 = res_dir2 / "manifest.json"
        manifest2 = json.loads(mpath2.read_text(encoding="utf-8"))
        for entry in manifest2["results"]:
            if entry["path"] == "toy/sub/made.txt":
                entry["sha256"] = _sha256_bytes(fake_made)
                entry["bytes"] = len(fake_made)
        manifest2["expected_sha256_all_ok"] = True
        manifest2["expected_sha256"] = {
            "toy/sub/made.txt": {
                "expected": _sha256_bytes(fake_made),
                "got": _sha256_bytes(fake_made),
                "ok": True,
            }
        }
        mpath2.write_text(json.dumps(manifest2), encoding="utf-8")

        err2 = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err2):
            rc2 = kaggle_mod.verify(forged_res, receipt_path=receipt)
        self.assertEqual(rc2, 1)
        self.assertIn("pre-submit expect_sha256", err2.getvalue())

        # Case 3: Attempt to downgrade exact checks by spoofing matches_lock=False on a lockless job.
        spoof_lock = self.tmp / "spoof-lock"
        shutil.copytree(forged_res, spoof_lock)
        mpath3 = spoof_lock / DEFAULT_RESULT_DIR / "manifest.json"
        manifest3 = json.loads(mpath3.read_text(encoding="utf-8"))
        manifest3["environment"]["matches_lock"] = False
        manifest3["exact_checks_enforced"] = False
        manifest3["expected_sha256_all_ok"] = False
        manifest3["expected_sha256"]["toy/sub/made.txt"]["ok"] = False
        mpath3.write_text(json.dumps(manifest3), encoding="utf-8")
        err3 = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err3):
            rc3 = kaggle_mod.verify(spoof_lock, receipt_path=receipt)
        self.assertEqual(rc3, 1)
        self.assertIn("no lockfile", err3.getvalue())

    def test_honest_unenforced_mismatch_with_lock_preserves_warning_and_strict(self) -> None:
        """A job with a real lock mismatch still warns without --strict and exits 3 with --strict."""
        wrong_sha = "0" * 64
        root = make_repo(
            self.tmp,
            {"toy": toy_job(expect_sha256={"toy/sub/made.txt": wrong_sha})},
            config_toml='[lock]\nfile = "locks/requirements.lock"\n',
            lock_content="reprojob-surely-not-installed==1.0\n",
        )
        fake = FakeKaggle(self.tmp)
        receipt = self.tmp / "receipt.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kaggle_mod.submit("toy", fake, root, receipt_path=receipt), 0)
        out = self.tmp / "out"
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = kaggle_mod.collect("toy", fake, out, root=root, receipt_path=receipt, strict=False)
        self.assertEqual(rc, 0)
        self.assertIn("does not match the configured lock", err.getvalue())
        self.assertIn("not enforced", err.getvalue())

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                kaggle_mod.verify(out, receipt_path=receipt, strict=True),
                run_mod.MISMATCH_EXIT,
            )

        # If the manifest lies that expected_sha256_all_ok is True despite mismatch, fail closed (1).
        lying = self.tmp / "lying"
        shutil.copytree(out, lying)
        mpath = lying / DEFAULT_RESULT_DIR / "manifest.json"
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        manifest["expected_sha256_all_ok"] = True
        manifest["expected_sha256"]["toy/sub/made.txt"]["ok"] = True
        mpath.write_text(json.dumps(manifest), encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(kaggle_mod.verify(lying, receipt_path=receipt, strict=False), 1)

    def test_mounted_dataset_version_recorded_in_receipt_fingerprint_and_verified(self) -> None:
        """Mounted dataset version is recorded in receipt, fingerprint, bootstrap, and verified."""
        root = make_repo(
            self.tmp,
            {"toy": toy_job(kaggle={"dataset_sources": ["alice/public-sample"]})},
        )
        input_root = self.tmp / "kaggle-input"
        ds_dir = input_root / "public-sample"
        ds_dir.mkdir(parents=True)
        (ds_dir / "dataset-metadata.json").write_text(
            json.dumps({"currentVersionNumber": 3}), encoding="utf-8"
        )
        (ds_dir / "data.csv").write_text("a,b\n1,2\n", encoding="utf-8")

        class VersionedFakeKaggle(FakeKaggle):
            def __init__(self, tmp: Path, ver: int) -> None:
                super().__init__(tmp)
                self.ver = ver

            def dataset_version(self, source: str) -> int | None:
                return self.ver if source == "alice/public-sample" else None

            def push(self, folder: Path, timeout_seconds: int) -> tuple[str, int | None, str | None]:
                meta = json.loads((folder / "kernel-metadata.json").read_text(encoding="utf-8"))
                self.pushed.append((meta, timeout_seconds))
                self.working.mkdir(parents=True, exist_ok=True)
                env = dict(os.environ)
                env["REPROJOB_KAGGLE_WORKING"] = str(self.working)
                env["REPROJOB_KAGGLE_INPUT"] = str(input_root)
                subprocess.run(
                    [sys.executable, str(folder / meta["code_file"])],
                    check=True,
                    env=env,
                    capture_output=True,
                    cwd=self.tmp,
                )
                return meta["id"], 1, None

        fake_v3 = VersionedFakeKaggle(self.tmp / "run3", 3)
        receipt_v3 = self.tmp / "receipt-v3.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kaggle_mod.submit("toy", fake_v3, root, receipt_path=receipt_v3), 0)
        rec3 = json.loads(receipt_v3.read_text(encoding="utf-8"))
        self.assertEqual(rec3["dataset_versions"], {"alice/public-sample": 3})

        # Submitting against version 4 changes execution_fingerprint.
        fake_v4 = VersionedFakeKaggle(self.tmp / "run4", 4)
        receipt_v4 = self.tmp / "receipt-v4.json"
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(kaggle_mod.submit("toy", fake_v4, root, receipt_path=receipt_v4), 0)
        rec4 = json.loads(receipt_v4.read_text(encoding="utf-8"))
        self.assertEqual(rec4["dataset_versions"], {"alice/public-sample": 4})
        self.assertNotEqual(rec3["execution_fingerprint"], rec4["execution_fingerprint"])

        out = self.tmp / "out-v3"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(kaggle_mod.collect("toy", fake_v3, out, root=root, receipt_path=receipt_v3), 0)
        summary = json.loads(buf.getvalue())
        self.assertEqual(summary["dataset_versions"], {"alice/public-sample": 3})
        self.assertEqual(summary["mounted_datasets"]["alice/public-sample"]["version"], 3)
        self.assertIsNotNone(summary["mounted_datasets"]["alice/public-sample"]["sha256_of_listing"])

        # Mutating mounted dataset version in bootstrap fails verify closed.
        wrong_ver = self.tmp / "wrong-ver"
        shutil.copytree(out, wrong_ver)
        bpath = wrong_ver / "kaggle_bootstrap.json"
        boot = json.loads(bpath.read_text(encoding="utf-8"))
        boot["mounted_datasets"]["alice/public-sample"]["version"] = 4
        bpath.write_text(json.dumps(boot), encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(kaggle_mod.verify(wrong_ver, receipt_path=receipt_v3), 1)
        self.assertIn("does not match receipt 3", err.getvalue())

    def test_real_kaggle_dataset_version_adapter(self) -> None:
        """RealKaggle.dataset_version reads currentVersionNumber safely."""
        adapter = kaggle_mod.RealKaggle.__new__(kaggle_mod.RealKaggle)
        adapter.api = SimpleNamespace(
            dataset_view=mock.Mock(return_value=SimpleNamespace(currentVersionNumber=7))
        )
        self.assertEqual(adapter.dataset_version("alice/public-sample"), 7)
        adapter.api.dataset_view.assert_called_once_with("alice", "public-sample")


if __name__ == "__main__":
    unittest.main()
