from __future__ import annotations

import json
from pathlib import Path

import pytest

from reprojob import cli, newjob
from reprojob.run import parse_job_bytes


def _repo(tmp_path: Path) -> Path:
    (tmp_path / "src").mkdir(parents=True)
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "train.csv").write_text("x\n", encoding="utf-8")
    return tmp_path


def _argv(root: Path, *extra: str) -> list[str]:
    return [
        "train",
        "--root",
        str(root),
        "--path",
        "src",
        "--path",
        "data/train.csv",
        *extra,
        "--",
        "python",
        "src/train.py",
    ]


def test_new_writes_a_job_that_round_trips(tmp_path, capsys):
    root = _repo(tmp_path)
    assert newjob.main(_argv(root, "--description", "Train", "--timeout-minutes", "30")) == 0
    target = root / "jobs" / "train.json"
    spec = json.loads(target.read_text(encoding="utf-8"))
    assert spec == {
        "description": "Train",
        "paths": ["src", "data/train.csv"],
        "workdir": "src",
        "command": ["python", "src/train.py"],
        "timeout_minutes": 30,
    }
    job = parse_job_bytes("train", target.read_bytes(), source=str(target))
    assert job.command == ["python", "src/train.py"]
    out = capsys.readouterr().out
    assert "wrote" in out and "reprojob run train" in out


def test_new_defaults_and_cli_dispatch(tmp_path, monkeypatch):
    root = _repo(tmp_path)
    (root / ".git").mkdir()
    monkeypatch.chdir(root / "src")
    argv = ["new", "train", "--path", "src", "--", "python", "train.py"]
    assert cli.main(argv) == 0
    spec = json.loads((root / "jobs" / "train.json").read_text(encoding="utf-8"))
    assert spec["description"] == "Run the train job"
    assert spec["workdir"] == "src"
    assert spec["timeout_minutes"] == 60


def test_new_refuses_to_overwrite(tmp_path):
    root = _repo(tmp_path)
    assert newjob.main(_argv(root)) == 0
    target = root / "jobs" / "train.json"
    before = target.read_bytes()
    assert newjob.main(_argv(root)) == 2
    assert target.read_bytes() == before


def test_new_uses_config_and_explicit_jobs_dir(tmp_path):
    root = _repo(tmp_path)
    (root / "reprojob.toml").write_text(
        'jobs_dir = "compute/jobs"\n', encoding="utf-8"
    )
    assert newjob.main(_argv(root)) == 0
    assert (root / "compute" / "jobs" / "train.json").is_file()
    assert newjob.main(_argv(root, "--jobs-dir", "elsewhere")) == 0
    assert (root / "elsewhere" / "train.json").is_file()


@pytest.mark.parametrize(
    "extra",
    [
        ["--timeout-minutes", "0"],
        ["--timeout-minutes", "9999"],
        ["--workdir", "data"],
        ["--path", "../outside"],
    ],
)
def test_new_invalid_input_writes_nothing(tmp_path, extra):
    root = _repo(tmp_path)
    assert newjob.main(_argv(root, *extra)) == 2
    assert not (root / "jobs").exists()


def test_new_rejects_traversal_name_and_missing_command(tmp_path):
    root = _repo(tmp_path)
    assert newjob.main(["../evil", "--root", str(root), "--path", "src", "--", "true"]) == 2
    assert newjob.main(["train", "--root", str(root), "--path", "src"]) == 2
    assert not (root / "jobs").exists()


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError:
        pytest.skip("symlinks are not available here")


def test_new_refuses_symlinked_jobs_dir(tmp_path):
    root = _repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink(root / "jobs", outside)
    assert newjob.main(_argv(root)) == 2
    assert list(outside.iterdir()) == []


def test_new_refuses_symlinked_jobs_parent(tmp_path):
    root = _repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink(root / "compute", outside)
    assert newjob.main(_argv(root, "--jobs-dir", "compute/jobs")) == 2
    assert list(outside.iterdir()) == []


def test_new_refuses_symlink_at_target(tmp_path):
    root = _repo(tmp_path / "repo")
    outside = tmp_path / "outside.json"
    outside.write_text("{}", encoding="utf-8")
    (root / "jobs").mkdir()
    try:
        (root / "jobs" / "train.json").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks are not available here")
    assert newjob.main(_argv(root)) == 2
    assert outside.read_text(encoding="utf-8") == "{}"
