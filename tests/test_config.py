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
        self.assertEqual(cfg.timeout_grace_seconds, 5.0)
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

    def test_timeout_grace_seconds_roundtrip_and_validation(self) -> None:
        custom = self.root / "grace.toml"
        custom.write_text("timeout_grace_seconds = 12.5\n", encoding="utf-8")
        cfg = config.load_config(self.root, custom)
        self.assertEqual(cfg.timeout_grace_seconds, 12.5)
        roundtrip = config.config_from_dict(config.config_to_dict(cfg))
        self.assertEqual(roundtrip.timeout_grace_seconds, 12.5)

        zero_cfg = config.config_from_dict({"timeout_grace_seconds": 0})
        self.assertEqual(zero_cfg.timeout_grace_seconds, 0.0)
        self.assertIs(type(zero_cfg.timeout_grace_seconds), float)

        for bad in (-1, True, "5", 3601, float("nan"), float("inf"), 10**400, -(10**400)):
            with self.subTest(bad=bad), self.assertRaises(config.ConfigError):
                config.config_from_dict({"timeout_grace_seconds": bad})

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

    def test_bundle_config_is_used_only_in_an_extracted_bundle(self) -> None:
        """A BUNDLE_INFO.json left in a Git checkout does not replace the project's own config."""
        (self.root / "BUNDLE_INFO.json").write_text(
            json.dumps({"config": {"jobs_dir": "from-bundle"}}), encoding="utf-8"
        )
        (self.root / "reprojob.toml").write_text('jobs_dir = "from-toml"\n', encoding="utf-8")
        other = self.root / "other.toml"
        other.write_text('jobs_dir = "from-env"\n', encoding="utf-8")
        named = {"REPROJOB_CONFIG": str(other)}

        self.assertEqual(config.load_config(self.root).jobs_dir, "from-bundle")
        with mock.patch.dict(os.environ, named):
            self.assertEqual(config.load_config(self.root).jobs_dir, "from-bundle")

        # .git is a folder in a clone and a file in a linked worktree or submodule.
        git_path = self.root / ".git"
        for make in (git_path.mkdir, lambda: git_path.write_text("gitdir: elsewhere\n")):
            make()
            with self.subTest(git_is_dir=git_path.is_dir()):
                self.assertEqual(config.load_config(self.root).jobs_dir, "from-toml")
                with mock.patch.dict(os.environ, named):
                    self.assertEqual(config.load_config(self.root).jobs_dir, "from-env")
            if git_path.is_dir():
                git_path.rmdir()

    @unittest.skipIf(os.name == "nt", "symlinks need extra rights on Windows")
    def test_found_config_files_are_not_read_through_symlinks(self) -> None:
        """Config that reprojob finds by itself must not be a symlink; --config may be one."""
        target = self.root / "elsewhere.toml"
        target.write_text('jobs_dir = "linked"\n', encoding="utf-8")
        for fname in ("reprojob.toml", "reprojob.json", "BUNDLE_INFO.json"):
            with self.subTest(fname=fname):
                sub = self.root / fname.replace(".", "_")
                sub.mkdir()
                (sub / fname).symlink_to(target)
                with self.assertRaisesRegex(config.ConfigError, "is a symlink"):
                    config.load_config(sub)

        # A linked pyproject.toml is skipped rather than read.
        sub = self.root / "pyproject_link"
        sub.mkdir()
        (sub / "pyproject.toml").symlink_to(target)
        self.assertEqual(config.load_config(sub).jobs_dir, "jobs")

        # A file the caller names explicitly may still be a symlink.
        explicit = self.root / "explicit.toml"
        explicit.symlink_to(target)
        self.assertEqual(config.load_config(self.root, explicit).jobs_dir, "linked")

    @unittest.skipIf(not hasattr(os, "O_NOFOLLOW"), "needs O_NOFOLLOW")
    def test_config_swapped_for_a_symlink_after_the_check_is_refused(self) -> None:
        """A file replaced by a symlink between the check and the open is not followed."""
        target = self.root / "elsewhere.toml"
        target.write_text('jobs_dir = "linked"\n', encoding="utf-8")
        found = self.root / "reprojob.toml"
        found.write_text('jobs_dir = "own"\n', encoding="utf-8")
        real_open = os.open

        def swap_then_open(path, flags, *args):  # type: ignore[no-untyped-def]
            if Path(path) == found:
                found.unlink()
                found.symlink_to(target)
            return real_open(path, flags, *args)

        with (
            mock.patch.object(config.os, "open", side_effect=swap_then_open),
            self.assertRaises(config.ConfigError),
        ):
            config.load_config(self.root)

    def test_invalid_utf8_config_files_raise_config_error(self) -> None:
        """Invalid UTF-8 bytes in config files raise ConfigError, not UnicodeDecodeError."""
        for fname in ("pyproject.toml", "reprojob.toml", "reprojob.json", "BUNDLE_INFO.json"):
            with self.subTest(fname=fname):
                sub = self.root / fname.replace(".", "_")
                sub.mkdir()
                (sub / fname).write_bytes(b"\xff\xfe[project]\n")
                with self.assertRaises(config.ConfigError):
                    config.load_config(sub)

    def test_config_mistakes_are_refused_with_their_message(self) -> None:
        """Every mistake in the parsed table names the setting that is wrong."""
        cases = [
            ([], "configuration root must be a table/object"),
            ({"lock": "x"}, "lock section must be a table/object"),
            ({"lock": {"python_prefix": ""}}, "lock.python_prefix must be a non-empty string or null"),
            ({"lock": {"implementation": ""}}, "lock.implementation must be a non-empty string"),
            ({"data": []}, "data section must be a table/object"),
            ({"data": {"ref_prefix": "heads/x"}}, "data.ref_prefix must start with 'refs/'"),
            (
                {"data": {"allowed_branches": [""]}},
                "data.allowed_branches must be a list of non-empty strings",
            ),
            ({"data": {"refs": {"a": ""}}}, "data.refs must map non-empty strings to non-empty strings"),
            ({"kaggle": 1}, "kaggle section must be a table/object"),
            ({"kaggle": {"slug_prefix": ""}}, "kaggle.slug_prefix must be a non-empty string"),
            ({"kaggle": {"result_dir": ""}}, "kaggle.result_dir must be a non-empty string"),
            ({"kaggle": {"max_bundle_bytes": 0}}, "kaggle.max_bundle_bytes must be a positive integer"),
            ({"kaggle": {"max_bundle_bytes": True}}, "kaggle.max_bundle_bytes must be a positive integer"),
            ({"kaggle": {"enable_gpu": "yes"}}, "kaggle.enable_gpu must be a boolean"),
            ({"publish": "x"}, "publish section must be a table/object"),
            (
                {"publish": {"sidecar_suffix": ""}},
                "publish.sidecar_suffix must be a non-empty string or null",
            ),
            ({"publish": {"hf_namespace": 3}}, "publish.hf_namespace must be a string"),
            ({"publish": {"source": 3}}, "publish.source must be a string"),
        ]
        for raw, message in cases:
            with self.subTest(raw=raw), self.assertRaises(config.ConfigError) as cm:
                config.config_from_dict(raw)
            self.assertEqual(str(cm.exception), message)

    def test_config_file_mistakes_are_refused_with_their_message(self) -> None:
        """Every unusable configuration file is named in the message."""
        missing = self.root / "missing.toml"
        with self.assertRaises(config.ConfigError) as cm:
            config.load_config(self.root, missing)
        self.assertEqual(str(cm.exception), f"configuration file does not exist: {missing}")

        for name, text, message in (
            ("broken.json", "{", "Expecting property name"),
            ("list.json", "[]", "JSON root must be an object"),
            ("pyproject.toml", "[tool]\nreprojob = 3\n", "[tool.reprojob] must be a table"),
            ("config.yaml", "", "unsupported configuration format (expected .toml or .json)"),
        ):
            path = self.root / name
            path.write_text(text, encoding="utf-8")
            with self.subTest(name=name), self.assertRaises(config.ConfigError) as cm:
                config.load_config(self.root, path)
            self.assertTrue(str(cm.exception).startswith(f"{path}: {message}"), cm.exception)

    def test_imports_do_not_mutate_sys_path(self) -> None:
        """Importing reprojob modules never mutates sys.path."""
        code = (
            "import sys\n"
            "before = list(sys.path)\n"
            "import reprojob, reprojob.config, reprojob.run, reprojob.fetch, "
            "reprojob.kaggle, reprojob.publish, reprojob.verify, reprojob.attest, "
            "reprojob.diff, reprojob.cli\n"
            "assert sys.path == before, (before, sys.path)\n"
        )
        res = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
