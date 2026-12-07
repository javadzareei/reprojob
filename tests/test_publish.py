"""Tests for reprojob.publish with fake Hugging Face and Kaggle clients (no network)."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest import mock

from reprojob import publish
from reprojob.config import PublishConfig

COMMIT = "0123456789abcdef0123456789abcdef01234567"

TEST_PUB_CONFIG = PublishConfig(
    datasets={"sample-a": "demo-sample-a", "sample-b": "demo-sample-b"},
    required_files=("README.md", "provenance.json"),
    meta_dirs=("tools/",),
    sidecar_suffix=".CHECKSUM",
    source="example-org/example-repo",
)


def make_dataset_dir(root: Path, *, dot_slash: bool = False) -> None:
    files = {"data/a.csv.gz": b"aaa", "raw/x/b.zip": b"bbbb"}
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    prefix = "./" if dot_slash else ""
    lines = [f"{hashlib.sha256(d).hexdigest()}  {prefix}{rel}" for rel, d in files.items()]
    (root / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / "README.md").write_text("terms\n", encoding="utf-8")
    (root / "LICENSE").write_text("MIT\n", encoding="utf-8")
    (root / "provenance.json").write_text("{}\n", encoding="utf-8")
    (root / "raw/x/b.zip.CHECKSUM").write_text(
        f"{hashlib.sha256(b'bbbb').hexdigest()}  b.zip", encoding="utf-8"
    )
    (root / "tools").mkdir()
    (root / "tools/fetch.py").write_text("print(1)\n", encoding="utf-8")
    (root / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")


class FakeHf:
    def __init__(self, private: bool = True) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.private = private
        self.uploaded_files: list[str] = []
        self.uploaded_record: dict[str, Any] | None = None

    def whoami(self) -> dict[str, str]:
        return {"name": "owner"}

    def create_repo(self, repo_id: str, **kw: Any) -> None:
        self.calls.append(("create_repo", (repo_id, kw)))

    def repo_info(self, repo_id: str, **kw: Any) -> SimpleNamespace:
        return SimpleNamespace(private=self.private)

    def upload_folder(self, **kw: Any) -> SimpleNamespace:
        folder = Path(kw["folder_path"])
        self.uploaded_files = sorted(
            p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file()
        )
        rec = folder / publish.PUBLISH_RECORD_FILE
        if rec.is_file():
            self.uploaded_record = json.loads(rec.read_text(encoding="utf-8"))
        self.calls.append(("upload_folder", kw))
        return SimpleNamespace(oid="c0ffee")

    def create_tag(self, repo_id: str, **kw: Any) -> None:
        self.calls.append(("create_tag", (repo_id, kw)))


class FakeKaggleDs:
    def __init__(
        self,
        exists: bool,
        private: bool = True,
        *,
        pages: dict[int, list[SimpleNamespace]] | None = None,
    ) -> None:
        self.exists = exists
        self.private = private
        self.pages = pages
        self.config_values = {"username": "owner"}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.pages_requested: list[int] = []
        self.seen: dict[str, Any] | None = None

    def dataset_list(
        self, mine: bool = False, search: str | None = None, page: int = 1
    ) -> list[SimpleNamespace]:
        self.pages_requested.append(page)
        if self.pages is not None:
            return list(self.pages.get(page, []))
        if page > 1:
            return []
        other = SimpleNamespace(ref=f"owner/{search}-old", is_private=False)
        if not self.exists:
            return [other]
        return [other, SimpleNamespace(ref=f"owner/{search}", is_private=self.private)]

    def _record(self, name: str, folder: str, kw: dict[str, Any]) -> None:
        p = Path(folder)
        self.seen = {
            "files": sorted(
                f.relative_to(p).as_posix() for f in p.rglob("*") if f.is_file()
            ),
            "meta": json.loads((p / "dataset-metadata.json").read_text(encoding="utf-8")),
        }
        self.calls.append((name, kw))

    def dataset_create_new(self, folder: str, **kw: Any) -> None:
        self._record("new", folder, kw)

    def dataset_create_version(self, folder: str, notes: str, **kw: Any) -> None:
        self._record("version", folder, {"notes": notes, **kw})


class PublishTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        make_dataset_dir(self.root)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_publish_uses_verified_snapshot_for_both_providers(self) -> None:
        """A source edit during upload preparation does not change the staged data or digest."""
        data = self.root / "data/a.csv.gz"
        sums = self.root / "SHA256SUMS"
        original_sums = sums.read_bytes()
        expected_digest = hashlib.sha256(original_sums).hexdigest()

        def check_upload(folder: Path) -> None:
            data.write_bytes(b"changed during upload")
            sums.write_bytes(b"changed too")
            self.assertEqual((folder / "data/a.csv.gz").read_bytes(), b"aaa")
            self.assertEqual((folder / "SHA256SUMS").read_bytes(), original_sums)

        class SnapshotHf(FakeHf):
            def upload_folder(self, **kwargs: Any) -> SimpleNamespace:
                check_upload(Path(kwargs["folder_path"]))
                return super().upload_folder(**kwargs)

        class SnapshotKaggle(FakeKaggleDs):
            def _record(self, name: str, folder: str, kw: dict[str, Any]) -> None:
                check_upload(Path(folder))
                super()._record(name, folder, kw)

        hf = SnapshotHf()
        kaggle = SnapshotKaggle(exists=False)
        for provider, client in ((publish.publish_hf, hf), (publish.publish_kaggle, kaggle)):
            with self.subTest(provider=provider.__name__):
                data.write_bytes(b"aaa")
                sums.write_bytes(original_sums)
                result = provider(self.root, "sample", COMMIT, api=client, config=TEST_PUB_CONFIG)
                self.assertEqual(result["sha256sums_sha256"], expected_digest)
        self.assertIsNotNone(hf.uploaded_record)
        self.assertEqual(hf.uploaded_record["sha256sums_sha256"], expected_digest)

    def test_publish_checks_integrity_of_the_copied_snapshot(self) -> None:
        """Corruption while copying is refused before contacting either provider."""
        copyfile = publish.shutil.copyfile

        def corrupt_copy(src: Path, dst: Path, **kwargs: Any) -> None:
            copyfile(src, dst, **kwargs)
            if dst.name == "a.csv.gz":
                dst.write_bytes(b"corrupt copy")

        for provider, client in (
            (publish.publish_hf, FakeHf()), (publish.publish_kaggle, FakeKaggleDs(exists=False))
        ):
            with (
                self.subTest(provider=provider.__name__),
                mock.patch.object(publish.shutil, "copyfile", side_effect=corrupt_copy),
                self.assertRaisesRegex(publish.PublishError, "SHA-256 differs"),
            ):
                provider(self.root, "sample", COMMIT, api=client, config=TEST_PUB_CONFIG)
            self.assertEqual(client.calls, [])

    def test_verify_ok(self) -> None:
        out = publish.verify(self.root, config=TEST_PUB_CONFIG)
        self.assertEqual((out["listed"], out["sidecar_checksums"]), (2, 1))
        self.assertEqual(out["files"], 8)  # .git is omitted

    def test_verify_accepts_dot_slash_paths_and_rejects_normalized_duplicates(self) -> None:
        """'./' paths in SHA256SUMS verify cleanly and duplicates after normalization are rejected."""
        ds = Path(self.tmp.name) / "dot-slash"
        ds.mkdir()
        make_dataset_dir(ds, dot_slash=True)
        out = publish.verify(ds, config=TEST_PUB_CONFIG)
        self.assertEqual(out["listed"], 2)

        # Adding duplicate without './' must fail
        digest = hashlib.sha256(b"aaa").hexdigest()
        with (ds / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(f"{digest}  data/a.csv.gz\n")
        with self.assertRaisesRegex(publish.PublishError, "bad or repeated path"):
            publish.verify(ds, config=TEST_PUB_CONFIG)

    def test_verify_refuses_changed_missing_unlisted_and_bad_sidecar(self) -> None:
        (self.root / "data/a.csv.gz").write_bytes(b"changed")
        (self.root / "raw/x/b.zip").unlink()
        (self.root / "data/extra.csv").write_text("x", encoding="utf-8")
        with self.assertRaises(publish.PublishError) as cm:
            publish.verify(self.root, config=TEST_PUB_CONFIG)
        msg = str(cm.exception)
        for part in [
            "SHA-256 differs: data/a.csv.gz",
            "listed but missing: raw/x/b.zip",
            "data file not in SHA256SUMS: data/extra.csv",
        ]:
            self.assertIn(part, msg)

        second = Path(self.tmp.name) / "second"
        second.mkdir()
        make_dataset_dir(second)
        (second / "raw/x/b.zip.CHECKSUM").write_text("0" * 64 + "  b.zip", encoding="utf-8")
        with self.assertRaisesRegex(publish.PublishError, "CHECKSUM disagrees"):
            publish.verify(second, config=TEST_PUB_CONFIG)

    def test_verify_refuses_paths_outside(self) -> None:
        with (self.root / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write("0" * 64 + "  ../etc/passwd\n")
        with self.assertRaisesRegex(publish.PublishError, "bad or repeated path"):
            publish.verify(self.root, config=TEST_PUB_CONFIG)

    def test_unknown_branch_and_short_commit(self) -> None:
        with self.assertRaisesRegex(publish.PublishError, "not mapped to a dataset"):
            publish.resolve_dataset_name(None, "unknown-branch", TEST_PUB_CONFIG)
        with self.assertRaisesRegex(publish.PublishError, "40-hex"):
            publish.publish_hf(
                self.root, "demo-sample-a", "abc", api=FakeHf(), config=TEST_PUB_CONFIG
            )

    def test_hf_private_mirror_with_tag(self) -> None:
        api = FakeHf()
        out = publish.publish_hf(
            self.root,
            "demo-sample-a",
            COMMIT,
            branch="sample-a",
            api=api,
            config=TEST_PUB_CONFIG,
        )
        self.assertEqual(out["dataset"], "owner/demo-sample-a")
        create, upload, tag = api.calls
        self.assertTrue(create[1][1]["private"])
        self.assertEqual(create[1][1]["repo_type"], "dataset")
        self.assertIn(".git", upload[1]["ignore_patterns"])
        self.assertEqual(tag[1][1]["tag"], "sample-a-0123456789ab")

    def test_hf_refuses_a_public_dataset(self) -> None:
        api = FakeHf(private=False)
        with self.assertRaisesRegex(publish.PublishError, "not private"):
            publish.publish_hf(
                self.root, "demo-sample-a", COMMIT, api=api, config=TEST_PUB_CONFIG
            )
        self.assertEqual([c[0] for c in api.calls], ["create_repo"])

    def test_hf_trusted_publisher_uses_namespace_and_creates_nothing(self) -> None:
        api = FakeHf()
        out = publish.publish_hf(
            self.root,
            "demo-sample-a",
            COMMIT,
            branch="sample-a",
            api=api,
            namespace="example-user",
            how=publish.TRUSTED,
            config=TEST_PUB_CONFIG,
        )
        self.assertEqual(out["dataset"], "example-user/demo-sample-a")
        self.assertEqual(out["auth"], "trusted publisher")
        self.assertIsNone(out["tag"])
        self.assertEqual([c[0] for c in api.calls], ["upload_folder"])
        assert api.uploaded_record is not None
        self.assertEqual(
            (api.uploaded_record["branch"], api.uploaded_record["commit"]), ("sample-a", COMMIT)
        )

    def test_publish_hf_never_mutates_input_folder(self) -> None:
        """publish_hf stages uploads in a temporary directory and leaves root untouched."""
        before = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        api = FakeHf()
        publish.publish_hf(
            self.root,
            "demo-sample-a",
            COMMIT,
            branch="sample-a",
            api=api,
            config=TEST_PUB_CONFIG,
        )
        after = sorted(p.relative_to(self.root).as_posix() for p in self.root.rglob("*"))
        self.assertEqual(before, after)
        self.assertFalse((self.root / publish.PUBLISH_RECORD_FILE).exists())
        self.assertIn(publish.PUBLISH_RECORD_FILE, api.uploaded_files)
        self.assertNotIn(".git", api.uploaded_files)

    def test_hf_without_any_token(self) -> None:
        with (
            mock.patch.dict(os.environ, {}, clear=True),
            self.assertRaisesRegex(publish.PublishError, "no Hugging Face token"),
        ):
            publish.publish_hf(
                self.root, "demo-sample-a", COMMIT, config=TEST_PUB_CONFIG
            )

    def test_hf_token_exchange_and_fallback(self) -> None:
        seen: list[tuple[str, bytes | None]] = []

        def fake(answers: list[Any]):
            def urlopen(req: Any, timeout: int | None = None) -> io.BytesIO:
                seen.append((req.full_url, req.data))
                ans = answers.pop(0)
                if isinstance(ans, Exception):
                    raise ans
                return io.BytesIO(json.dumps(ans).encode())

            return urlopen

        env = {
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://gh.invalid/t?api-version=2.0",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req",
            "HF_TOKEN": "classic",
        }
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch(
                "urllib.request.urlopen", fake([{"value": "jwt"}, {"access_token": "scoped"}])
            ),
        ):
            self.assertEqual(publish.hf_token("datasets/u/d"), ("scoped", publish.TRUSTED))
        self.assertEqual(
            seen[0][0], "https://gh.invalid/t?api-version=2.0&audience=https%3A%2F%2Fhuggingface.co"
        )
        assert seen[1][1] is not None
        body = json.loads(seen[1][1].decode())
        self.assertEqual((body["resource"], body["subject_token"]), ("datasets/u/d", "jwt"))
        self.assertEqual(seen[1][0], "https://huggingface.co/oauth/token")

        err = urllib.error.HTTPError("https://huggingface.co/oauth/token", 400, "bad", {}, None)
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("urllib.request.urlopen", fake([{"value": "jwt"}, err])),
            mock.patch("sys.stderr", io.StringIO()) as warn,
        ):
            self.assertEqual(publish.hf_token("datasets/u/d"), ("classic", "HF_TOKEN"))
        self.assertIn("400", warn.getvalue())
        self.assertNotIn("jwt", warn.getvalue())

        with mock.patch.dict(os.environ, {"HF_TOKEN": "classic"}, clear=True):
            self.assertEqual(publish.hf_token("datasets/u/d"), ("classic", "HF_TOKEN"))

    def test_kaggle_new_then_version(self) -> None:
        api = FakeKaggleDs(exists=False)
        out = publish.publish_kaggle(
            self.root,
            "demo-sample-b",
            COMMIT,
            branch="sample-b",
            api=api,
            config=TEST_PUB_CONFIG,
        )
        self.assertTrue(out["new"])
        name, kw = api.calls[0]
        self.assertEqual(name, "new")
        self.assertFalse(kw["public"])
        self.assertEqual(kw["dir_mode"], "zip")
        assert api.seen is not None
        self.assertEqual(api.seen["meta"]["id"], "owner/demo-sample-b")
        self.assertNotIn(".git", api.seen["files"])
        self.assertIn("data/a.csv.gz", api.seen["files"])

        api2 = FakeKaggleDs(exists=True)
        publish.publish_kaggle(
            self.root,
            "demo-sample-b",
            COMMIT,
            branch="sample-b",
            api=api2,
            config=TEST_PUB_CONFIG,
        )
        self.assertEqual(api2.calls[0][0], "version")
        self.assertIn(COMMIT, api2.calls[0][1]["notes"])
        self.assertFalse((self.root / "dataset-metadata.json").exists())

    def test_kaggle_refuses_a_public_dataset(self) -> None:
        api = FakeKaggleDs(exists=True, private=False)
        with self.assertRaisesRegex(publish.PublishError, "not private"):
            publish.publish_kaggle(
                self.root, "demo-sample-a", COMMIT, api=api, config=TEST_PUB_CONFIG
            )
        self.assertEqual(api.calls, [])

    def test_publish_kaggle_paginates_dataset_list(self) -> None:
        """publish_kaggle paginates beyond page 1 when checking existing datasets."""
        page1 = [SimpleNamespace(ref=f"owner/other-{i}", is_private=True) for i in range(20)]
        # Public dataset on page 2 must be detected and refused
        api_pub = FakeKaggleDs(
            exists=True,
            pages={
                1: page1,
                2: [SimpleNamespace(ref="owner/demo-sample-a", is_private=False)],
            },
        )
        with self.assertRaisesRegex(publish.PublishError, "not private"):
            publish.publish_kaggle(
                self.root, "demo-sample-a", COMMIT, api=api_pub, config=TEST_PUB_CONFIG
            )
        self.assertEqual(api_pub.pages_requested, [1, 2])
        self.assertEqual(api_pub.calls, [])

        # Private dataset on page 2 must be updated as a new version, not recreated
        api_priv = FakeKaggleDs(
            exists=True,
            pages={
                1: page1,
                2: [SimpleNamespace(ref="owner/demo-sample-a", is_private=True)],
            },
        )
        out = publish.publish_kaggle(
            self.root, "demo-sample-a", COMMIT, api=api_priv, config=TEST_PUB_CONFIG
        )
        self.assertEqual(api_priv.pages_requested, [1, 2])
        self.assertFalse(out["new"])
        self.assertEqual(api_priv.calls[0][0], "version")

    def test_listed_sidecar_is_still_checked(self) -> None:
        side = self.root / "raw/x/b.zip.CHECKSUM"
        side.write_text("0" * 64 + "  b.zip", encoding="utf-8")
        with (self.root / "SHA256SUMS").open("a", encoding="utf-8") as fh:
            fh.write(
                f"{hashlib.sha256(side.read_bytes()).hexdigest()}  raw/x/b.zip.CHECKSUM\n"
            )
        with self.assertRaisesRegex(publish.PublishError, "CHECKSUM disagrees"):
            publish.verify(self.root, config=TEST_PUB_CONFIG)

    def test_required_files_are_enforced(self) -> None:
        for name in ("README.md", "provenance.json"):
            with self.subTest(name=name):
                root = Path(self.tmp.name) / f"no-{name}"
                root.mkdir()
                make_dataset_dir(root)
                (root / name).unlink()
                with self.assertRaisesRegex(publish.PublishError, "required files are missing"):
                    publish.verify(root, config=TEST_PUB_CONFIG)

    def test_publish_configurable_options_and_optional_sidecar(self) -> None:
        """Sidecar verification is optional and defaults require README.md and LICENSE."""
        ds = Path(self.tmp.name) / "generic-ds"
        ds.mkdir()
        payload = b"a,b\n1,2\n"
        (ds / "data.csv").write_bytes(payload)
        (ds / "SHA256SUMS").write_text(
            f"{hashlib.sha256(payload).hexdigest()}  data.csv\n", encoding="utf-8"
        )
        (ds / "README.md").write_text("readme\n", encoding="utf-8")
        (ds / "LICENSE").write_text("CC0\n", encoding="utf-8")
        out = publish.verify(ds)
        self.assertEqual(out["sidecar_checksums"], 0)
        self.assertEqual(out["listed"], 1)

        # Without sidecar_suffix configured, an unlisted .CHECKSUM file is treated as an unlisted file
        (ds / "data.csv.CHECKSUM").write_text("anything\n", encoding="utf-8")
        with self.assertRaisesRegex(publish.PublishError, "data file not in SHA256SUMS"):
            publish.verify(ds)

    def test_publish_main_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as cfg_dir:
            cfg_file = Path(cfg_dir) / "pub.toml"
            cfg_file.write_text(
                "[publish]\n"
                'required_files = ["README.md", "provenance.json"]\n'
                'meta_dirs = ["tools/"]\n'
                'sidecar_suffix = ".CHECKSUM"\n',
                encoding="utf-8",
            )
            self.assertEqual(
                publish.main(["verify", str(self.root), "--config", str(cfg_file)]), 0
            )
            self.assertEqual(publish.main(["hf", str(self.root)]), 2)
            (self.root / "SHA256SUMS").unlink()
            self.assertEqual(
                publish.main(["verify", str(self.root), "--config", str(cfg_file)]), 1
            )

    def test_publish_does_not_overwrite_existing_metadata_files(self) -> None:
        """Publish_hf and publish_kaggle never overwrite existing metadata in root."""
        marker = '{"marker": "DO_NOT_OVERWRITE"}\n'
        (self.root / "publish-metadata.json").write_text(marker, encoding="utf-8")
        api_hf = FakeHf()
        publish.publish_hf(
            self.root, "demo-sample-a", COMMIT, branch="sample-a", api=api_hf, config=TEST_PUB_CONFIG
        )
        self.assertEqual(
            (self.root / "publish-metadata.json").read_text(encoding="utf-8"), marker
        )
        assert api_hf.uploaded_record is not None
        self.assertEqual(api_hf.uploaded_record["dataset"], "demo-sample-a")

        cfg_with_ds_meta = PublishConfig(
            datasets=TEST_PUB_CONFIG.datasets,
            required_files=TEST_PUB_CONFIG.required_files,
            meta_files=(*publish.DEFAULT_META_FILES, "dataset-metadata.json"),
            meta_dirs=TEST_PUB_CONFIG.meta_dirs,
            sidecar_suffix=TEST_PUB_CONFIG.sidecar_suffix,
            source=TEST_PUB_CONFIG.source,
        )
        (self.root / "dataset-metadata.json").write_text(marker, encoding="utf-8")
        api_kg = FakeKaggleDs(exists=False)
        publish.publish_kaggle(
            self.root, "demo-sample-b", COMMIT, branch="sample-b", api=api_kg, config=cfg_with_ds_meta
        )
        self.assertEqual(
            (self.root / "dataset-metadata.json").read_text(encoding="utf-8"), marker
        )
        assert api_kg.seen is not None
        self.assertEqual(api_kg.seen["meta"]["id"], "owner/demo-sample-b")

    def test_publish_rejects_unsafe_required_and_meta_paths(self) -> None:
        """Required_files, meta_files, and meta_dirs reject traversal and absolute paths."""
        (self.root / "outside.txt").write_text("x", encoding="utf-8")
        for bad in ("/etc/passwd", "../outside.txt", ".", ".git/config"):
            with self.subTest(bad=bad):
                with self.assertRaises(publish.PublishError):
                    publish.verify(self.root, required_files=[bad])
                with self.assertRaises(publish.PublishError):
                    publish.verify(self.root, meta_files=[bad])
                with self.assertRaises(publish.PublishError):
                    publish.verify(self.root, meta_dirs=[bad])
        self.assertEqual(
            publish.main(["verify", str(self.root), "--require-file", "../outside.txt"]), 2
        )

    def test_publish_main_uses_root_config_and_exit_2_on_usage_and_config_errors(self) -> None:
        """Publish loads config from --root/cwd and returns exit 2 on usage/config errors."""
        proj = Path(self.tmp.name) / "proj"
        proj.mkdir()
        (proj / "reprojob.toml").write_text(
            '[publish]\nrequired_files = ["README.md"]\n', encoding="utf-8"
        )
        ds = proj / "databranch"
        ds.mkdir()
        payload = b"1,2\n"
        (ds / "a.csv").write_bytes(payload)
        (ds / "SHA256SUMS").write_text(
            f"{hashlib.sha256(payload).hexdigest()}  a.csv\n", encoding="utf-8"
        )
        (ds / "README.md").write_text("hi\n", encoding="utf-8")
        # Deliberately no LICENSE in ds, and put a rogue config inside ds that must be ignored
        (ds / "reprojob.toml").write_text('[publish]\nrequired_files = ["LICENSE"]\n', encoding="utf-8")
        # Make ds/reprojob.toml listed or verified by passing explicit meta_files via proj config
        (proj / "reprojob.toml").write_text(
            '[publish]\nrequired_files = ["README.md"]\nmeta_files = ["reprojob.toml"]\n',
            encoding="utf-8",
        )
        self.assertEqual(publish.main(["verify", str(ds), "--root", str(proj)]), 0)

        bad_cfg = proj / "bad.toml"
        bad_cfg.write_text("not = [valid\n", encoding="utf-8")
        self.assertEqual(publish.main(["verify", str(ds), "--config", str(bad_cfg)]), 2)
        self.assertEqual(
            publish.main(["hf", str(ds), "--root", str(proj), "--commit", COMMIT]), 2
        )
        self.assertEqual(
            publish.main(
                ["hf", str(ds), "--root", str(proj), "--dataset", "bad/name", "--commit", COMMIT]
            ),
            2,
        )
        self.assertEqual(
            publish.main(
                ["hf", str(ds), "--root", str(proj), "--dataset", "ok-ds", "--commit", "short"]
            ),
            2,
        )

    def test_sidecar_with_spaces_and_dot_slash_meta_dirs(self) -> None:
        """Sidecars support spaces in filenames and meta_dirs accepts './' prefixes."""
        ds = Path(self.tmp.name) / "spaced-ds"
        ds.mkdir()
        payload = b"hello space\n"
        digest = hashlib.sha256(payload).hexdigest()
        (ds / "my file.csv").write_bytes(payload)
        (ds / "my file.csv.CHECKSUM").write_text(f"{digest}  my file.csv\n", encoding="utf-8")
        (ds / "SHA256SUMS").write_text(f"{digest}  my file.csv\n", encoding="utf-8")
        (ds / "README.md").write_text("readme\n", encoding="utf-8")
        (ds / "LICENSE").write_text("MIT\n", encoding="utf-8")
        (ds / "tools").mkdir()
        (ds / "tools" / "t.py").write_text("print(1)\n", encoding="utf-8")

        out = publish.verify(ds, meta_dirs=["./tools"], sidecar_suffix=".CHECKSUM")
        self.assertEqual(out["sidecar_checksums"], 1)

        (ds / "my file.csv.CHECKSUM").write_text(f"{digest}  other file.csv\n", encoding="utf-8")
        with self.assertRaisesRegex(publish.PublishError, "CHECKSUM disagrees"):
            publish.verify(ds, meta_dirs=["./tools"], sidecar_suffix=".CHECKSUM")

    def test_verify_invalid_utf8_sha256sums_and_newline_commit(self) -> None:
        """Invalid UTF-8 SHA256SUMS raises PublishError; newline commit rejected."""
        with self.assertRaises(publish.PublishError):
            publish.publish_hf(
                self.root, "demo-sample-a", ("0" * 40) + "\n", api=FakeHf(), config=TEST_PUB_CONFIG
            )
        (self.root / "SHA256SUMS").write_bytes(b"\xff\xfe\x00\x01")
        with self.assertRaises(publish.PublishError):
            publish.verify(self.root, config=TEST_PUB_CONFIG)

    def test_publish_kaggle_checks_and_normalizes_sdk_response(self) -> None:
        """Publish_kaggle rejects structured SDK errors and records remote metadata."""

        class ReturningKaggleDs(FakeKaggleDs):
            def __init__(self, exists: bool, response: Any) -> None:
                super().__init__(exists=exists)
                self.response = response

            def dataset_create_new(self, folder: str, **kw: Any) -> Any:
                super().dataset_create_new(folder, **kw)
                return self.response

            def dataset_create_version(self, folder: str, notes: str, **kw: Any) -> Any:
                super().dataset_create_version(folder, notes, **kw)
                return self.response

        # Structured object rejection without raising
        with self.assertRaisesRegex(publish.PublishError, "quota exceeded"):
            publish.publish_kaggle(
                self.root,
                "demo-sample-a",
                COMMIT,
                api=ReturningKaggleDs(False, SimpleNamespace(error="quota exceeded", status="error")),
                config=TEST_PUB_CONFIG,
            )

        # Dict rejection on version update
        with self.assertRaisesRegex(publish.PublishError, "locked"):
            publish.publish_kaggle(
                self.root,
                "demo-sample-a",
                COMMIT,
                api=ReturningKaggleDs(True, {"status": "failed", "message": "locked"}),
                config=TEST_PUB_CONFIG,
            )

        # Boolean False rejection
        with self.assertRaises(publish.PublishError):
            publish.publish_kaggle(
                self.root,
                "demo-sample-a",
                COMMIT,
                api=ReturningKaggleDs(False, False),
                config=TEST_PUB_CONFIG,
            )

        # Structured success response populates remote_ref, remote_url, and remote_version
        ok_resp = SimpleNamespace(
            ref="owner/demo-sample-a",
            url="https://www.kaggle.com/datasets/owner/demo-sample-a",
            error=None,
            status="ok",
            version_number=3,
        )
        out = publish.publish_kaggle(
            self.root,
            "demo-sample-a",
            COMMIT,
            api=ReturningKaggleDs(True, ok_resp),
            config=TEST_PUB_CONFIG,
        )
        self.assertEqual(out["remote_ref"], "owner/demo-sample-a")
        self.assertEqual(out["remote_url"], "https://www.kaggle.com/datasets/owner/demo-sample-a")
        self.assertEqual(out["remote_version"], 3)

    def test_hf_token_refuses_redirects_and_non_https_hub(self) -> None:
        """Hf_token refuses HTTP redirects on OIDC calls and rejects non-HTTPS hubs."""
        handler = publish._NoRedirectHandler()
        req = urllib.request.Request("https://gh.invalid/token", headers={"Authorization": "Bearer x"})
        with self.assertRaises(urllib.error.HTTPError) as cm:
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.invalid/steal")
        self.assertIn("redirect refused", str(cm.exception))

        # When build_opener raises redirect error, hf_token warns and falls back safely
        env = {
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://gh.invalid/t",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "req",
            "HF_TOKEN": "fallback-tok",
        }
        fake_opener = SimpleNamespace(
            open=mock.Mock(
                side_effect=urllib.error.HTTPError(
                    "https://gh.invalid/t", 302, "redirect refused", {}, None
                )
            )
        )
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("urllib.request.build_opener", return_value=fake_opener),
            mock.patch("sys.stderr", io.StringIO()) as err,
        ):
            tok, how = publish.hf_token("datasets/u/d")
        self.assertEqual((tok, how), ("fallback-tok", "HF_TOKEN"))
        self.assertIn("302", err.getvalue())

        # Non-HTTPS hub_url skips OIDC exchange
        with (
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch("urllib.request.build_opener") as opener_spy,
        ):
            tok2, how2 = publish.hf_token("datasets/u/d", hub_url="http://insecure.invalid")
        self.assertEqual((tok2, how2), ("fallback-tok", "HF_TOKEN"))
        opener_spy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
