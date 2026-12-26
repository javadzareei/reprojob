"""Write a new job file from the command line (``reprojob new``).

The file is validated with the exact code path ``reprojob run`` uses
(:func:`reprojob.run.parse_job_bytes`) before anything is written, and it is
created with ``O_EXCL`` (plus ``O_NOFOLLOW`` where available) so an existing
file, directory or symlink at the target is never overwritten or followed.
A symlinked jobs directory -- or a symlinked parent between the repository
root and it -- is refused, so the write cannot be redirected outside the
tree the user pointed at.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import posixpath
import shlex
import sys
from pathlib import Path

from .config import ConfigError, load_config
from .run import (
    JOB_NAME,
    JobError,
    _check_no_symlinks,
    parse_job_bytes,
    resolve_jobs_dir,
    safe_relpath,
)

_PYTHON_WORDS = frozenset({"python", "python3"})


class _Usage(JobError):
    """A problem with the command line that writes nothing."""


def _inside(rel: str, base: str) -> bool:
    return rel == base or rel.startswith(base.rstrip("/") + "/")


def _repo_relpath(root: Path, word: str) -> str | None:
    """*word* as a normalized path of an existing file or folder in *root*, else ``None``."""
    if word and not word.startswith("/"):
        word = posixpath.normpath(word)  # src/../src/x.py names src/x.py
    try:
        rel = safe_relpath(word, "command")
    except JobError:
        return None
    candidate = root / rel
    try:
        if not candidate.exists() or candidate.is_symlink():
            return None
        candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError):  # not a usable path, e.g. a name that is too long
        return None
    return rel


def _from_root(root: Path, word: str) -> str:
    """An absolute *word* inside *root* as a path relative to it; any other word unchanged."""
    if not word.startswith("/") or "\x00" in word:
        return word
    path = Path(os.path.normpath(word))
    with contextlib.suppress(OSError, ValueError):
        # The root is resolved, so a path that reaches it through a link needs the same.
        path = path.parent.resolve() / path.name
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return word


def _check_path(root: Path, value: str) -> str:
    """Normalize a ``--path`` and check that it exists inside *root* without symlinks."""
    rel = safe_relpath(value.rstrip("/") or value, "--path")
    _check_no_symlinks(root, rel)
    target = root / rel
    if not target.exists():
        raise JobError(f"--path {value!r} does not exist under {root}")
    try:
        target.resolve().relative_to(root.resolve())
    except ValueError:
        raise JobError(f"--path {value!r} is outside {root}") from None
    return rel


def _paths_from_command(root: Path, command: list[str]) -> tuple[list[str], list[str]]:
    """Folders of the repository files named in *command*, and a note for each."""
    paths: list[str] = []
    notes: list[str] = []
    for word in command:
        rel = _repo_relpath(root, _from_root(root, word))
        if rel is None or not (root / rel).is_file():
            continue
        parent = Path(rel).parent.as_posix()
        if parent == ".":
            raise _Usage(
                f"{rel} is at the top of the repository, and a job runs inside one of its "
                "paths; pass --path with the folder to copy and --workdir"
            )
        if parent not in paths:
            paths.append(parent)
            notes.append(f"No --path given: using {parent} (it holds {rel} from the command)")
    if not paths:
        raise _Usage(
            "no --path given, and no file of the repository was found in the command; "
            "pass --path for each file or folder the job needs"
        )
    return paths, notes


def _default_workdir(root: Path, paths: list[str]) -> str:
    """The folder among *paths* that is closest to the repository root."""
    folders = [p for p in paths if (root / p).is_dir()]
    if not folders:
        raise _Usage(
            "none of the paths is a folder to run in; add --path with a folder, "
            "or pass --workdir inside one of the paths"
        )
    return min(folders, key=lambda p: (len(Path(p).parts), paths.index(p)))


def _fit_command(
    root: Path, command: list[str], paths: list[str], workdir: str
) -> tuple[list[str], list[str]]:
    """Turn a leading Python into ``{python}`` and make repository paths fit *workdir*.

    The command is written as if it ran from the repository root; the job runs in *workdir*,
    so a word that names a file or folder inside one of the paths is rewritten relative to
    it (``src/train.py`` becomes ``train.py`` in ``src``). A word that names a file of the
    repository outside every path is refused, because the job would not see it; a folder
    outside every path is left as it is.
    """
    out = list(command)
    notes: list[str] = []
    if out and out[0] in _PYTHON_WORDS:
        out[0] = "{python}"
    module_at = 2 if len(out) > 2 and out[0] == "{python}" and out[1] == "-m" else None
    if module_at is not None:
        notes.append(
            f"The module after -m is looked up from {workdir}, where the job runs; "
            "it is not rewritten"
        )
    for i, word in enumerate(out):
        if word == "{python}" or i == module_at:
            continue
        rel = _repo_relpath(root, _from_root(root, word))
        in_workdir = None if Path(word).is_absolute() else _repo_relpath(root, f"{workdir}/{word}")
        if rel is not None and in_workdir is not None and rel != in_workdir:
            raise _Usage(
                f"{word} names both {rel} and {in_workdir}; write the command as it runs "
                "from the repository root, and rename one of them or pass a path that names "
                "one file"
            )
        if rel is None:
            continue  # not a file of the repository, or already relative to the workdir
        if not any(_inside(rel, p) for p in paths):
            if (root / rel).is_dir():
                continue  # e.g. an output folder; the job makes its own
            raise _Usage(
                f"{rel} is in the command but not inside any path, so the job would not "
                "see it; add a --path that holds it"
            )
        fitted = os.path.relpath(rel, workdir).replace(os.sep, "/")
        if i == 0 and "/" not in fitted:
            fitted = f"./{fitted}"  # a bare name would be looked up on PATH, not in the workdir
        if fitted != word:
            out[i] = fitted
            notes.append(f"In the command, {word} becomes {fitted} (the job runs in {workdir})")
    return out, notes


def _run_hint(name: str, args: argparse.Namespace) -> str:
    parts = ["reprojob", "run"]
    if args.root is not None:
        parts += ["--root", shlex.quote(str(args.root))]
    if args.jobs_dir is not None:
        parts += ["--jobs-dir", shlex.quote(str(args.jobs_dir))]
    if args.config is not None:
        parts += ["--config", shlex.quote(str(args.config))]
    return " ".join([*parts, name])


def _symlink_between(root: Path, jobs_dir: Path) -> Path | None:
    """First symlink on the way from *root* to *jobs_dir*, if any."""
    current = root
    for part in jobs_dir.relative_to(root).parts:
        current = current / part
        if current.is_symlink():
            return current
    return None


def _write_new_file(root: Path, jobs_dir: Path, filename: str, raw: bytes) -> Path:
    """Create ``jobs_dir/filename`` without following or overwriting links."""
    link = _symlink_between(root, jobs_dir)
    if link is not None:
        raise JobError(f"refusing to write through symlinked path: {link}")
    try:
        jobs_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise JobError(f"cannot create {jobs_dir}: {exc.strerror or exc}") from None
    link = _symlink_between(root, jobs_dir)
    if link is not None:
        raise JobError(f"refusing to write through symlinked path: {link}")
    target = jobs_dir / filename
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    try:
        if os.name == "posix":
            # Traverse from the root one component at a time so a parent
            # swapped for a symlink after the check above is not followed.
            fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                for part in jobs_dir.relative_to(root).parts:
                    next_fd = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=fd,
                    )
                    os.close(fd)
                    fd = next_fd
                file_fd = os.open(filename, flags, 0o644, dir_fd=fd)
            finally:
                os.close(fd)
        else:  # Windows: no O_NOFOLLOW/dir_fd; the checks above still apply.
            file_fd = os.open(target, flags, 0o644)
    except FileExistsError:
        raise JobError(f"{target} already exists; refusing to overwrite it") from None
    except OSError as exc:
        raise JobError(f"cannot create {target}: {exc.strerror or exc}") from None
    try:
        handle = os.fdopen(file_fd, "wb")
    except OSError:
        os.close(file_fd)
        raise
    try:
        with handle:
            handle.write(raw)
    except OSError as exc:
        # Leave no partial job file behind; the next `reprojob new` would refuse it.
        with contextlib.suppress(OSError):
            target.unlink()
        raise JobError(f"cannot write {target}: {exc.strerror or exc}") from None
    return target


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="reprojob new",
        description="Write a new job file from a command line, e.g. "
        "reprojob new train --path src -- python src/train.py",
    )
    ap.add_argument("name", help="job name; writes <jobs-dir>/<name>.json")
    ap.add_argument("--description", help="job description (default: from the name)")
    ap.add_argument(
        "--path",
        dest="paths",
        action="append",
        metavar="PATH",
        help="input file or folder inside the repository; repeatable (default: the folders "
        "of the repository files named in the command)",
    )
    ap.add_argument(
        "--workdir",
        help="folder to run in, inside one of the paths (default: the path closest to the root)",
    )
    ap.add_argument(
        "--timeout",
        "--timeout-minutes",
        dest="timeout",
        type=int,
        default=60,
        metavar="MINUTES",
        help="timeout in minutes, 1 to 720 (default: 60)",
    )
    ap.add_argument(
        "--print",
        dest="print_only",
        action="store_true",
        help="write the job file to standard output instead of the jobs directory",
    )
    ap.add_argument(
        "--root", type=Path, help="repository or bundle root (default: current directory)"
    )
    ap.add_argument("--jobs-dir", type=Path, help="jobs directory (default: from the config)")
    ap.add_argument("--config", type=Path, help="path to reprojob config file")
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in argv:
        split = argv.index("--")
        option_argv, command = argv[:split], argv[split + 1 :]
    else:
        option_argv, command = argv, []
    args = _parser().parse_args(option_argv)
    notes: list[str] = []
    try:
        if not JOB_NAME.fullmatch(args.name):
            raise JobError(
                f"invalid job name {args.name!r}: lower-case letters, digits and '-' only"
            )
        if not command:
            raise JobError("no command given; put it after --, e.g. -- python train.py")
        for word in command:
            try:
                word.encode("utf-8")
            except UnicodeEncodeError:
                raise JobError(
                    f"command word {word!r} is not valid UTF-8, so it cannot go into a job file"
                ) from None
        root = (args.root if args.root is not None else Path.cwd()).resolve()
        if not root.is_dir():
            raise JobError(f"root is not a directory: {root}")
        cfg = load_config(root, args.config)
        jobs_dir = resolve_jobs_dir(root, cfg, args.jobs_dir)
        try:
            jobs_rel = Path(os.path.normpath(jobs_dir.absolute())).relative_to(root)
        except ValueError:
            raise JobError(f"jobs directory {jobs_dir} is outside {root}") from None
        jobs_dir = root / jobs_rel
        if jobs_dir.exists() and not jobs_dir.is_dir():
            raise JobError(f"jobs directory {jobs_dir} is not a directory")

        if args.paths:
            paths = list(dict.fromkeys(_check_path(root, p) for p in args.paths))
        else:
            try:
                paths, found = _paths_from_command(root, command)
            except _Usage:
                if not args.workdir:
                    raise
                paths, found = [], []
            paths = [_check_path(root, p) for p in paths]
            notes += found
            if args.workdir:
                wanted = _check_path(root, args.workdir)
                if not any(_inside(wanted, p) for p in paths):
                    paths.append(wanted)
        if args.workdir:
            workdir = safe_relpath(args.workdir.rstrip("/") or args.workdir, "--workdir")
            if not any(_inside(workdir, p) for p in paths):
                raise JobError(f"--workdir {args.workdir!r} is not inside one of the paths")
            if not (root / workdir).is_dir() or (root / workdir).is_symlink():
                raise JobError(f"--workdir {args.workdir!r} is not a folder under {root}")
        else:
            workdir = _default_workdir(root, paths)
        command, fitted = _fit_command(root, command, paths, workdir)
        notes += fitted

        spec = {
            "description": args.description or f"Run the {args.name} job",
            "paths": paths,
            "workdir": workdir,
            "command": command,
            "timeout_minutes": args.timeout,
        }
        raw = (json.dumps(spec, indent=2, ensure_ascii=False) + "\n").encode("utf-8")
        target = jobs_dir / f"{args.name}.json"
        # Validate exactly as `reprojob run` would, before writing anything.
        parse_job_bytes(args.name, raw, source=str(target), config=cfg)
        if args.print_only:
            for note in notes:
                print(note, file=sys.stderr)
            sys.stdout.write(raw.decode("utf-8"))
            return 0
        written = _write_new_file(root, jobs_dir, target.name, raw)
    except (JobError, ConfigError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    for note in notes:
        print(note)
    print(f"Wrote {written.relative_to(root).as_posix()}")
    print(f"Run it:  {_run_hint(args.name, args)}")
    return 0
