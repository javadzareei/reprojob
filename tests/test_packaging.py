"""Packaging guards: the version has one source."""

from __future__ import annotations

import tomllib
import unittest
from pathlib import Path

PYPROJECT = Path(__file__).resolve().parent.parent / "pyproject.toml"


class VersionSourceTest(unittest.TestCase):
    def test_version_has_one_source(self) -> None:
        if not PYPROJECT.is_file():
            self.skipTest("pyproject.toml is not available")
        config = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
        self.assertNotIn("version", config["project"])
        self.assertEqual(config["project"]["dynamic"], ["version"])
        self.assertEqual(
            config["tool"]["setuptools"]["dynamic"]["version"], {"attr": "reprojob.__version__"}
        )


if __name__ == "__main__":
    unittest.main()
