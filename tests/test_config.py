"""Tests for reprojob.config and package-clean imports."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from reprojob import config


class ConfigTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_defaults_without_config_file(self) -> None:
        cfg = config.load_config(self.root)
        self.assertEqual(cfg.jobs_dir, "jobs")
        self.assertEqual(cfg.data.dir, "data-in")
        self.assertEqual(cfg.data.mode, "symlink")
        self.assertEqual(cfg.data.allowed_branches, ())
        self.assertEqual(cfg.kaggle.slug_prefix, "reprojob")
        self.assertEqual(cfg.kaggle.result_dir, "reprojob-result")
        self.assertFalse(cfg.kaggle.enable_gpu)
        self.assertFalse(cfg.kaggle.enable_tpu)
        self.assertFalse(cfg.kaggle.enable_internet)

    def test_load_reprojob_toml(self) -> None:
        (self.root / "reprojob.toml").write_text(
            'jobs_dir = "custom-jobs"\n'
            "[lock]\n"
            'file = "locks/prod.lock"\n'
            'python_prefix = "3.12."\n'
            'packages = ["pytest", "ruff"]\n'
            "[data]\n"
            'mode = "hardlink"\n'
            'allowed_branches = ["alpha-data"]\n'
            "[kaggle]\n"
            'slug_prefix = "lab"\n'
            'result_dir = "lab-out"\n'
            "enable_gpu = true\n"
            "[publish]\n"
            'required_files = ["README.md", "provenance.json"]\n'
            'sidecar_suffix = ".CHECKSUM"\n'
            "[publish.datasets]\n"
            'alpha-data = "lab-alpha"\n',
            encoding="utf-8",
        )
        cfg = config.load_config(self.root)
        self.assertEqual(cfg.jobs_dir, "custom-jobs")
        self.assertEqual(cfg.lock.file, "locks/prod.lock")
        self.assertEqual(cfg.lock.python_prefix, "3.12.")
        self.assertEqual(cfg.lock.packages, ("pytest", "ruff"))
        self.assertEqual(cfg.data.mode, "hardlink")
        self.assertEqual(cfg.data.allowed_branches, ("alpha-data",))
        self.assertEqual(cfg.kaggle.slug_prefix, "lab")
        self.assertEqual(cfg.kaggle.result_dir, "lab-out")
        self.assertTrue(cfg.kaggle.enable_gpu)
        self.assertEqual(cfg.publish.required_files, ("README.md", "provenance.json"))
        self.assertEqual(cfg.publish.sidecar_suffix, ".CHECKSUM")
        self.assertEqual(cfg.publish.datasets, {"alpha-data": "lab-alpha"})

    def test_load_reprojob_json_and_roundtrip(self) -> None:
        raw = {
            "jobs_dir": "my-jobs",
            "lock": {"file": "requirements.lock", "packages": ["pkg-a"]},
            "data": {"allowed_branches": ["sample-data"], "refs": {"sample-data": "refs/tags/v1"}},
            "kaggle": {"slug_prefix": "demo", "enable_internet": True},
        }
        (self.root / "reprojob.json").write_text(json.dumps(raw), encoding="utf-8")
        cfg = config.load_config(self.root)
        self.assertEqual(cfg.jobs_dir, "my-jobs")
        self.assertEqual(cfg.data.refs, {"sample-data": "refs/tags/v1"})
        self.assertTrue(cfg.kaggle.enable_internet)
        again = config.config_from_dict(config.config_to_dict(cfg))
        self.assertEqual(cfg, again)

    def test_load_pyproject_tool_section(self) -> None:
        (self.root / "pyproject.toml").write_text(
            '[project]\nname = "demo"\n\n[tool.reprojob]\njobs_dir = "spec-jobs"\n',
            encoding="utf-8",
        )
        cfg = config.load_config(self.root)
        self.assertEqual(cfg.jobs_dir, "spec-jobs")

    def test_load_from_env_var(self) -> None:
        alt = self.root / "alt.json"
        alt.write_text(json.dumps({"jobs_dir": "env-jobs"}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"REPROJOB_CONFIG": str(alt)}):
            cfg = config.load_config(self.root)
        self.assertEqual(cfg.jobs_dir, "env-jobs")

    def test_invalid_config_rejected(self) -> None:
        bad = self.root / "bad.toml"
        bad.write_text('unknown_key = "x"\n', encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            config.load_config(self.root, bad)

        bad_mode = self.root / "bad_mode.toml"
        bad_mode.write_text('[data]\nmode = "ftp"\n', encoding="utf-8")
        with self.assertRaises(config.ConfigError):
            config.load_config(self.root, bad_mode)

    def test_unsafe_paths_and_remote_rejected_in_config(self) -> None:
        """Unsafe data.dir, remote, and publish paths fail."""
        bad_cases = [
            {"data": {"dir": "../ext"}},
            {"data": {"remote": "--upload-pack=id"}},
            {"publish": {"required_files": ["/etc/passwd"]}},
            {"publish": {"required_files": ["../secret"]}},
            {"publish": {"meta_files": ["../meta"]}},
            {"publish": {"meta_dirs": ["../dir"]}},
            {"lock": {"file": "../outside.lock"}},
        ]
        for raw in bad_cases:
            with self.subTest(raw=raw), self.assertRaises(config.ConfigError):
                config.config_from_dict(raw)

    def test_invalid_utf8_config_files_raise_config_error(self) -> None:
        """Invalid UTF-8 bytes in config files raise ConfigError, not UnicodeDecodeError."""
        for fname in ("pyproject.toml", "reprojob.toml", "reprojob.json", "BUNDLE_INFO.json"):
            with self.subTest(fname=fname):
                sub = self.root / fname.replace(".", "_")
                sub.mkdir()
                (sub / fname).write_bytes(b"\xff\xfe[project]\n")
                with self.assertRaises(config.ConfigError):
                    config.load_config(sub)

    def test_imports_do_not_mutate_sys_path(self) -> None:
        """Importing reprojob modules never mutates sys.path."""
        code = (
            "import sys\n"
            "before = list(sys.path)\n"
            "import reprojob, reprojob.config, reprojob.run, reprojob.fetch, "
            "reprojob.kaggle, reprojob.publish, reprojob.cli\n"
            "assert sys.path == before, (before, sys.path)\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
