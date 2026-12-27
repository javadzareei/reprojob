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
    (root / "src" / "train.py").write_text("print('hi')\n", encoding="utf-8")
    assert newjob.main(_argv(root, "--description", "Train", "--timeout-minutes", "30")) == 0
    target = root / "jobs" / "train.json"
    spec = json.loads(target.read_text(encoding="utf-8"))
    assert spec == {
        "description": "Train",
        "paths": ["src", "data/train.csv"],
        "workdir": "src",
        "command": ["{python}", "train.py"],
        "timeout_minutes": 30,
    }
    parsed, _ = parse_job_bytes("train", target.read_bytes(), source=str(target))
    assert parsed["command"] == ["{python}", "train.py"]
    out = capsys.readouterr().out
    assert "Wrote jobs/train.json" in out
    assert "src/train.py becomes train.py" in out
    assert f"reprojob run --root {root} train" in out


def test_new_defaults_and_cli_dispatch(tmp_path, monkeypatch, capsys):
    root = _repo(tmp_path)
    (root / "src" / "train.py").write_text("print('hi')\n", encoding="utf-8")
    monkeypatch.chdir(root)
    argv = ["new", "train", "--path", "src/", "--", "python3", "src/train.py"]
    assert cli.main(argv) == 0
    raw = (root / "jobs" / "train.json").read_text(encoding="utf-8")
    spec = json.loads(raw)
    assert spec["description"] == "Run the train job"
    assert spec["paths"] == ["src"]
    assert spec["workdir"] == "src"
    assert spec["command"] == ["{python}", "train.py"]
    assert spec["timeout_minutes"] == 60
    assert list(spec) == ["description", "paths", "workdir", "command", "timeout_minutes"]
    assert raw.endswith("}\n")
    assert "Run it:  reprojob run train" in capsys.readouterr().out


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


def _train_repo(tmp_path: Path) -> Path:
    """A small repository whose script reads its data and writes a result."""
    root = _repo(tmp_path)
    (root / "src" / "train.py").write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "seed = int(sys.argv[sys.argv.index('--seed') + 1])\n"
        "rows = Path(sys.argv[sys.argv.index('--data') + 1]).read_text().splitlines()\n"
        "Path('results').mkdir(exist_ok=True)\n"
        "Path('results/score.txt').write_text(f'{seed} {len(rows)}\\n')\n"
        "print('trained', seed, len(rows))\n",
        encoding="utf-8",
    )
    return root


def test_new_then_run_end_to_end(tmp_path, monkeypatch, capsys):
    root = _train_repo(tmp_path)
    monkeypatch.chdir(root)
    argv = [
        "new", "train", "--path", "src", "--path", "data/train.csv", "--timeout", "30",
        "--", "python", "src/train.py", "--seed", "7", "--data", "data/train.csv",
    ]  # fmt: skip
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "Wrote jobs/train.json" in out
    assert "Run it:  reprojob run train" in out
    spec = json.loads((root / "jobs" / "train.json").read_text(encoding="utf-8"))
    assert spec["command"] == [
        "{python}", "train.py", "--seed", "7", "--data", "../data/train.csv",
    ]  # fmt: skip
    assert spec["timeout_minutes"] == 30
    assert cli.main(["run", "train", "--out", str(tmp_path / "out")]) == 0
    assert (tmp_path / "out" / "stdout.txt").read_text(encoding="utf-8") == "trained 7 1\n"


def test_new_finds_the_path_in_the_command(tmp_path, monkeypatch, capsys):
    root = _train_repo(tmp_path)
    monkeypatch.chdir(root)
    argv = ["new", "train", "--", "python", "src/train.py", "--seed", "1", "--data", "x.csv"]
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "No --path given: using src" in out
    spec = json.loads((root / "jobs" / "train.json").read_text(encoding="utf-8"))
    assert spec["paths"] == ["src"]
    assert spec["command"][:2] == ["{python}", "train.py"]


def test_new_without_a_usable_path_asks_for_one(tmp_path, monkeypatch, capsys):
    root = _repo(tmp_path)
    monkeypatch.chdir(root)
    assert cli.main(["new", "train", "--", "python", "-c", "print(1)"]) == 2
    assert "pass --path" in capsys.readouterr().err
    (root / "train.py").write_text("print(1)\n", encoding="utf-8")
    assert cli.main(["new", "train", "--", "python", "train.py"]) == 2
    assert "top of the repository" in capsys.readouterr().err
    assert not (root / "jobs").exists()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--path", "nope", "--workdir", "nope"], "does not exist"),
        (["--path", "data/train.csv", "--workdir", "data/train.csv"], "not a folder"),
        (["--path", "/etc"], "not a relative path"),
        (["--path", "../outside"], "leaves the repository"),
    ],
)
def test_new_refuses_bad_paths(tmp_path, capsys, extra, message):
    root = _train_repo(tmp_path)
    (tmp_path.parent / "outside").mkdir(exist_ok=True)
    argv = ["train", "--root", str(root), *extra, "--", "python", "-c", "print(1)"]
    assert newjob.main(argv) == 2
    assert message in capsys.readouterr().err
    assert not (root / "jobs").exists()


def test_new_refuses_a_script_outside_every_path(tmp_path, capsys):
    root = _train_repo(tmp_path)
    argv = ["train", "--root", str(root), "--path", "data", "--", "python", "src/train.py"]
    assert newjob.main(argv) == 2
    assert "not inside any path" in capsys.readouterr().err
    assert not (root / "jobs").exists()


def test_new_refuses_a_symlink_inside_an_input_path(tmp_path, capsys):
    root = _train_repo(tmp_path / "repo")
    outside = tmp_path / "outside"
    outside.mkdir()
    _symlink(root / "src" / "linked", outside)
    assert newjob.main(_argv(root)) == 2
    assert "symlink in input path" in capsys.readouterr().err
    assert not (root / "jobs").exists()


@pytest.mark.parametrize("name", ["Train", "my_job", "x.y", "a" * 42, ""])
def test_new_refuses_bad_job_names(tmp_path, capsys, name):
    root = _train_repo(tmp_path)
    assert newjob.main([name, "--root", str(root), "--path", "src", "--", "true"]) == 2
    assert "invalid job name" in capsys.readouterr().err
    assert not (root / "jobs").exists()


def test_new_print_writes_nothing(tmp_path, capsys):
    root = _train_repo(tmp_path)
    assert newjob.main(_argv(root, "--print")) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["command"] == ["{python}", "train.py"]
    assert captured.out.endswith("}\n")
    assert "becomes train.py" in captured.err
    assert not (root / "jobs").exists()


def test_new_root_is_the_current_directory_as_for_run(tmp_path):
    outer = _train_repo(tmp_path)
    (outer / ".git").mkdir()
    nested = _train_repo(outer / "nested")
    assert newjob.main(_argv(nested)) == 0
    assert (nested / "jobs" / "train.json").is_file()
    assert not (outer / "jobs").exists()


def test_new_config_file_and_jobs_dir_errors(tmp_path, capsys):
    root = _train_repo(tmp_path)
    config = tmp_path / "cfg.toml"
    config.write_text('jobs_dir = "compute/jobs"\n', encoding="utf-8")
    assert newjob.main(_argv(root, "--config", str(config))) == 0
    assert (root / "compute" / "jobs" / "train.json").is_file()
    (root / "afile").write_text("x\n", encoding="utf-8")
    assert newjob.main(_argv(root, "--jobs-dir", "afile")) == 2
    assert "is not a directory" in capsys.readouterr().err
    for outside in (str(tmp_path.parent), "../escaped", "jobs/../../escaped"):
        assert newjob.main(_argv(root, "--jobs-dir", outside)) == 2
        assert "is outside" in capsys.readouterr().err
    assert not (tmp_path.parent / "escaped").exists()


def test_new_refuses_a_word_that_names_two_files(tmp_path, capsys):
    root = _train_repo(tmp_path)
    (root / "src" / "src").mkdir()
    (root / "src" / "src" / "train.py").write_text("print('other')\n", encoding="utf-8")
    argv = ["train", "--root", str(root), "--path", "src", "--", "python", "src/train.py"]
    assert newjob.main(argv) == 2
    assert "names both src/train.py and src/src/train.py" in capsys.readouterr().err
    assert not (root / "jobs").exists()


def test_new_keeps_a_local_executable_runnable(tmp_path):
    root = _train_repo(tmp_path)
    script = root / "src" / "task.sh"
    script.write_text("#!/bin/sh\necho task\n", encoding="utf-8")
    script.chmod(0o755)
    argv = ["task", "--root", str(root), "--path", "src", "--", "./src/task.sh"]
    assert newjob.main(argv) == 0
    spec = json.loads((root / "jobs" / "task.json").read_text(encoding="utf-8"))
    assert spec["command"] == ["./task.sh"]


def test_new_leaves_long_arguments_alone(tmp_path):
    root = _train_repo(tmp_path)
    code = "print('" + "x" * 300 + "')"
    argv = ["long", "--root", str(root), "--path", "src", "--", "python", "-c", code]
    assert newjob.main(argv) == 0
    spec = json.loads((root / "jobs" / "long.json").read_text(encoding="utf-8"))
    assert spec["command"] == ["{python}", "-c", code]


def test_new_jobs_dir_under_a_file_is_an_error(tmp_path, capsys):
    root = _train_repo(tmp_path)
    (root / "afile").write_text("x\n", encoding="utf-8")
    assert newjob.main(_argv(root, "--jobs-dir", "afile/jobs")) == 2
    assert "cannot create" in capsys.readouterr().err


def test_new_removes_a_partial_file_when_the_write_fails(tmp_path, monkeypatch, capsys):
    root = _train_repo(tmp_path)
    real_fdopen = newjob.os.fdopen

    class _Broken:
        def __init__(self, fd):
            self._handle = real_fdopen(fd, "wb")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()
            return False

        def write(self, data):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(newjob.os, "fdopen", lambda fd, mode: _Broken(fd))
    assert newjob.main(_argv(root)) == 2
    assert "No space left on device" in capsys.readouterr().err
    assert not (root / "jobs" / "train.json").exists()


def test_new_treats_absolute_repository_paths_like_relative_ones(tmp_path, capsys):
    root = _train_repo(tmp_path)
    (root / "other.py").write_text("print(1)\n", encoding="utf-8")
    inside = ["train", "--root", str(root), "--path", "src", "--print", "--"]
    assert newjob.main([*inside, "python", str(root / "src" / "train.py")]) == 0
    assert json.loads(capsys.readouterr().out)["command"] == ["{python}", "train.py"]
    assert newjob.main([*inside, "python", str(root / "other.py")]) == 2
    assert "other.py is in the command but not inside any path" in capsys.readouterr().err
    assert newjob.main([*inside, "/usr/bin/env", "true"]) == 0
    assert json.loads(capsys.readouterr().out)["command"] == ["/usr/bin/env", "true"]


def test_new_fits_absolute_paths_that_reach_the_root_through_a_link(tmp_path, capsys):
    real = _train_repo(tmp_path / "repo")
    link = tmp_path / "link"
    _symlink(link, real)
    script = str(link / "src" / "train.py")
    argv = ["link1", "--root", str(link), "--path", "src", "--print", "--", "python", script]
    assert newjob.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["command"] == ["{python}", "train.py"]
    argv = ["link2", "--root", str(link), "--print", "--", "python", script]
    assert newjob.main(argv) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["paths"] == ["src"]


def test_new_finds_the_path_from_an_absolute_word(tmp_path, capsys):
    root = _train_repo(tmp_path)
    argv = ["abs", "--root", str(root), "--print", "--", "python", str(root / "src" / "train.py")]
    assert newjob.main(argv) == 0
    spec = json.loads(capsys.readouterr().out)
    assert spec["paths"] == ["src"]
    assert spec["command"] == ["{python}", "train.py"]


def test_new_refuses_a_word_that_is_not_utf8(tmp_path, capsys):
    root = _train_repo(tmp_path)
    argv = ["bad", "--root", str(root), "--path", "src", "--", "python", "\udcff"]
    assert newjob.main(argv) == 2
    assert "not valid UTF-8" in capsys.readouterr().err
    assert not (root / "jobs").exists()


def test_new_notes_that_a_module_is_looked_up_from_the_workdir(tmp_path, capsys):
    root = _train_repo(tmp_path)
    argv = ["mod", "--root", str(root), "--path", "src", "--", "python", "-m", "train"]
    assert newjob.main(argv) == 0
    assert "The module after -m is looked up from src" in capsys.readouterr().out


def test_new_leaves_the_module_after_dash_m_alone(tmp_path, capsys):
    root = _train_repo(tmp_path)
    (root / "timeit").mkdir()
    argv = ["bench", "--root", str(root), "--path", "timeit", "--print", "--",
            "python", "-m", "timeit", "-n", "1", "pass"]  # fmt: skip
    assert newjob.main(argv) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["command"] == ["{python}", "-m", "timeit", "-n", "1", "pass"]
    assert "module after -m" in captured.err
    argv = ["train", "--root", str(root), "--path", "src", "--print", "--",
            "python", "src/train.py", "-m", "5"]  # fmt: skip
    assert newjob.main(argv) == 0
    assert "module after -m" not in capsys.readouterr().err


def test_new_keeps_finding_inputs_when_a_workdir_is_given(tmp_path, capsys):
    root = _train_repo(tmp_path)
    argv = ["train", "--root", str(root), "--workdir", "src", "--print", "--",
            "python", "src/train.py", "data/train.csv"]  # fmt: skip
    assert newjob.main(argv) == 0
    spec = json.loads(capsys.readouterr().out)
    assert spec["paths"] == ["src", "data"]
    assert spec["workdir"] == "src"
    assert spec["command"] == ["{python}", "train.py", "../data/train.csv"]


def test_new_normalizes_inner_dot_dot_in_command_words(tmp_path, capsys):
    root = _train_repo(tmp_path)
    argv = ["train", "--root", str(root), "--path", "src", "--print", "--",
            "python", "src/../src/train.py"]  # fmt: skip
    assert newjob.main(argv) == 0
    assert json.loads(capsys.readouterr().out)["command"] == ["{python}", "train.py"]
