"""Run a named, declarative compute job in an isolated working copy and write a manifest.

Job specification schema (``<jobs_dir>/<job>.json``):

Required keys:
    - ``description`` (str): non-empty human-readable summary.
    - ``paths`` (list[str]): non-empty list of repository-relative files or directories to copy.
    - ``workdir`` (str): repository-relative working directory inside one of ``paths``.
    - ``command`` (list[str]): non-empty command vector; ``"{python}"`` expands to ``sys.executable``.
    - ``timeout_minutes`` (int): integer timeout between 1 and 720.

Optional keys:
    - ``env`` (dict[str, str]): extra environment variables merged into the subprocess environment.
    - ``pass_env`` (list[str]): names of variables from the caller's environment to pass to the job,
      on top of the default allow-list (``JOB_ENV_ALLOWLIST``). Nothing else is inherited.
    - ``expect_stdout`` (str): repository-relative file inside ``paths`` that stdout must match.
    - ``expect_sha256`` (dict[str, str]): output path to 64-hex lower-case SHA-256 digest (cannot
      match any pattern in ``results_exclude``).
    - ``results_exclude`` (list[str]): glob patterns of modified/created files omitted from ``results/``.
    - ``data_branches`` (list[str]): allowed read-only Git data branches mounted at
      ``<data_dir>/<branch>/``.
    - ``allowed_data_branches`` (list[str]): per-job allowlist used when project config defines none.
    - ``data_mode`` (str): ``"symlink"`` (default), ``"hardlink"``, or ``"copy"``.
    - ``lock`` (dict): lockfile settings (``file``, ``python_prefix``, ``implementation``, ``packages``).
    - ``kaggle`` (dict): Kaggle settings (``timeout_minutes``, ``slug_prefix``, ``result_dir``,
      ``enable_gpu``, ``enable_tpu``, ``enable_internet``, ``dataset_sources``,
      ``competition_sources``, ``kernel_sources``, ``model_sources``).

Exit status:
    - ``0``: job succeeded and all enforced exact checks passed.
    - ``2``: invalid job specification, configuration, or CLI arguments.
    - ``3``: job exited 0, but ``expect_stdout`` or ``expect_sha256`` differed under a matching lock.
    - ``4``: with ``--strict``, job exited 0, but no lock file is configured or the runtime does not
      match it (``strict_lock_problems`` in the manifest says what differed).
    - ``124``: job exceeded its timeout (``timed_out`` in the manifest).
    - ``126``: the command was found but could not be started, for example without execute
      permission or when the file is not a valid executable (``launch_error`` in the manifest).
    - ``127``: the command was not found (``launch_error`` in the manifest).
    - Otherwise: the job's own exit code.
"""

from __future__ import annotations

import argparse
import contextlib
import ctypes
import datetime as dt
import errno
import fnmatch
import hashlib
import json
import os
import platform
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Collection, Iterator, Sequence
from pathlib import Path
from typing import IO, Any

from reprojob.config import (
    BUNDLE_INFO,
    DEFAULT_TIMEOUT_GRACE_SECONDS,
    VALID_DATA_MODES,
    ConfigError,
    LockConfig,
    ReprojobConfig,
    is_bundle,
    load_config,
    lock_config_from_dict,
    validate_relpath,
    validate_timeout_grace,
)

JOB_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
SLUG_PREFIX = re.compile(r"^[a-z0-9][a-z0-9-]{0,30}$")
RESULT_DIR_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,60}$")
BRANCH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,100}$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
SKIP_DIRS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache"}
COMMIT_MARKER = ".reprojob-commit"
INVENTORY_DIR = ".reprojob-inventories"
TIMEOUT_EXIT = 124
# The job's command could not be started: 127 when it was not found, 126 for every other
# reason (no permission, not a valid executable, ...), as POSIX shells do. A job can return
# these codes itself; `launch_error` in the manifest tells the two apart.
NOT_FOUND_EXIT = 127
CANNOT_START_EXIT = 126
MISMATCH_EXIT = 3
STRICT_LOCK_EXIT = 4
MANIFEST_VERSION = 1
# Most bytes kept in each of stdout.txt and stderr.txt.
MAX_LOG_BYTES = 256 * 1024 * 1024
# How long after the job's end its output may stay open in a process that could not be stopped.
OUTPUT_DRAIN_SECONDS = 30.0

# Python settings in the job's environment that are recorded in ``manifest.json``.
JOB_PYTHON_ENV_RECORDED = ("PYTHONPATH", "PYTHONHASHSEED")
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
SYMLINK_PREFIX = "symlink:"
# A command name that runs Python: python, python3, python3.12, pythonw, python.exe and so on.
PYTHON_NAME = re.compile(r"^python(\d+(\.\d+)*)?w?(\.exe)?$", re.IGNORECASE)

# Variables a job inherits from the caller without being listed in ``pass_env``: what an
# interpreter, a shell and common numeric libraries need to start, and nothing that usually
# holds a credential. Everything else must be named in the job's ``pass_env``.
JOB_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "USERNAME",
        "LOGNAME",
        "SHELL",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TERM",
        "TMPDIR",
        "TMP",
        "TEMP",
        "PYTHONPATH",
        "PYTHONHASHSEED",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
        "VIRTUAL_ENV",
        "CONDA_PREFIX",
        "CONDA_DEFAULT_ENV",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "OMP_NUM_THREADS",
        "MKL_NUM_THREADS",
        "OPENBLAS_NUM_THREADS",
        "NUMEXPR_NUM_THREADS",
        "CUDA_VISIBLE_DEVICES",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
    }
)
JOB_ENV_ALLOWED_PREFIXES = ("LC_",)

# Options for every Git command reprojob runs: never start a file system monitor, and never
# use the ``ext::`` transport, whatever the repository's own config says.
GIT_SAFE_OPTIONS = ("-c", "core.fsmonitor=false", "-c", "protocol.ext.allow=never")

KNOWN_JOB_KEYS = {
    "description",
    "paths",
    "workdir",
    "command",
    "timeout_minutes",
    "timeout_grace_seconds",
    "env",
    "pass_env",
    "kaggle",
    "expect_stdout",
    "expect_sha256",
    "results_exclude",
    "data_branches",
    "allowed_data_branches",
    "data_mode",
    "lock",
}

KNOWN_KAGGLE_KEYS = {
    "timeout_minutes",
    "slug_prefix",
    "result_dir",
    "enable_gpu",
    "enable_tpu",
    "enable_internet",
    "dataset_sources",
    "competition_sources",
    "kernel_sources",
    "model_sources",
}


class JobError(ValueError):
    """Raised when a job specification, path, or runtime precondition is invalid."""


def utc_now() -> str:
    """Return the current UTC timestamp formatted as ISO-8601 (``YYYY-MM-DDTHH:MM:SSZ``)."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: UP017


def sha256_file(path: Path) -> str:
    """Compute and return the lower-case SHA-256 hex digest of ``path``."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def normalize_package_name(name: str) -> str:
    """Normalize a Python distribution name according to PEP 503."""
    return re.sub(r"[-_.]+", "-", name).lower()


def safe_relpath(value: object, what: str) -> str:
    """Validate and normalize a repository-relative POSIX path.

    Rejects empty strings, ``"."``, absolute paths, ``"~"``, backslashes, ``".."``,
    and ``".git"`` path components.
    """
    try:
        return validate_relpath(value, what)
    except ConfigError as exc:
        raise JobError(str(exc)) from exc


def validate_branch_name(branch: object, what: str = "data_branches") -> str:
    """Validate a Git branch or data source identifier."""
    if not isinstance(branch, str) or not BRANCH_NAME.fullmatch(branch):
        raise JobError(f"{what}: invalid branch name {branch!r}")
    parts = branch.split("/")
    if any(p in ("", ".", "..", ".git") for p in parts):
        raise JobError(f"{what}: unsafe branch name {branch!r}")
    return branch


def _validate_kaggle_section(kaggle: Any, path: Path) -> dict[str, Any]:
    if not isinstance(kaggle, dict):
        raise JobError(f"{path}: kaggle must be an object")
    unknown = set(kaggle) - KNOWN_KAGGLE_KEYS
    if unknown:
        raise JobError(f"{path}: unknown kaggle keys {sorted(unknown)}")
    out = dict(kaggle)
    if "timeout_minutes" in out:
        tm = out["timeout_minutes"]
        if not isinstance(tm, int) or isinstance(tm, bool) or not 1 <= tm <= 720:
            raise JobError(f"{path}: kaggle.timeout_minutes must be an integer from 1 to 720")
    if "slug_prefix" in out:
        prefix = out["slug_prefix"]
        if not isinstance(prefix, str) or not SLUG_PREFIX.fullmatch(prefix):
            raise JobError(
                f"{path}: kaggle.slug_prefix {prefix!r} must match lower-case letters, digits, '-'"
            )
    if "result_dir" in out:
        rdir = out["result_dir"]
        if (
            not isinstance(rdir, str)
            or not RESULT_DIR_NAME.fullmatch(rdir)
            or rdir in (".", "..")
        ):
            raise JobError(f"{path}: kaggle.result_dir {rdir!r} must be a safe folder name")
    for flag in ("enable_gpu", "enable_tpu", "enable_internet"):
        if flag in out and not isinstance(out[flag], bool):
            raise JobError(f"{path}: kaggle.{flag} must be a boolean")
    for list_key in (
        "dataset_sources",
        "competition_sources",
        "kernel_sources",
        "model_sources",
    ):
        if list_key in out:
            val = out[list_key]
            if not isinstance(val, list) or not all(isinstance(x, str) and x for x in val):
                raise JobError(f"{path}: kaggle.{list_key} must be a list of non-empty strings")
    return out


def resolve_lock_config(spec: dict[str, Any], config: ReprojobConfig) -> LockConfig:
    """Merge project-level and job-level lockfile configuration."""
    job_lock = spec.get("lock")
    if not job_lock:
        return config.lock
    try:
        merged = lock_config_from_dict(job_lock, base=config.lock)
    except ConfigError as exc:
        raise JobError(str(exc)) from exc
    if merged.file is not None:
        safe_relpath(merged.file, "lock.file")
    return merged


def parse_job_bytes(
    name: str,
    raw: bytes,
    *,
    source: str | Path = "<job>",
    config: ReprojobConfig | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Validate and normalize job specification JSON bytes for ``name``.

    Returns a ``(spec, raw_bytes)`` tuple or raises :class:`JobError`.
    """
    if not JOB_NAME.fullmatch(name):
        raise JobError(f"job name {name!r}: lower-case letters, digits and '-' only")
    try:
        spec = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JobError(f"{source}: {exc}") from exc
    if not isinstance(spec, dict):
        raise JobError(f"{source}: not a JSON object")

    unknown = set(spec) - KNOWN_JOB_KEYS
    if unknown:
        raise JobError(f"{source}: unknown keys {sorted(unknown)}")
    if not isinstance(spec.get("description"), str) or not spec["description"].strip():
        raise JobError(f"{source}: description missing")

    paths = spec.get("paths")
    if not isinstance(paths, list) or not paths:
        raise JobError(f"{source}: paths must be a non-empty list")
    spec["paths"] = [safe_relpath(p, "paths") for p in paths]

    spec["workdir"] = safe_relpath(spec.get("workdir"), "workdir")
    if not any(
        spec["workdir"] == p or spec["workdir"].startswith(p.rstrip("/") + "/")
        for p in spec["paths"]
    ):
        raise JobError(f"{source}: workdir {spec['workdir']!r} is not inside one of the paths")

    cmd = spec.get("command")
    if not isinstance(cmd, list) or not cmd or not all(isinstance(c, str) and c for c in cmd):
        raise JobError(f"{source}: command must be a non-empty list of strings")

    timeout = spec.get("timeout_minutes")
    if not isinstance(timeout, int) or isinstance(timeout, bool) or not 1 <= timeout <= 720:
        raise JobError(f"{source}: timeout_minutes must be an integer from 1 to 720")

    if "timeout_grace_seconds" in spec:
        try:
            spec["timeout_grace_seconds"] = validate_timeout_grace(
                spec["timeout_grace_seconds"], f"{source}: timeout_grace_seconds"
            )
        except ConfigError as exc:
            raise JobError(str(exc)) from exc

    env = spec.get("env", {})
    if not isinstance(env, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in env.items()
    ):
        raise JobError(f"{source}: env must map strings to strings")
    spec["env"] = env

    if "pass_env" in spec:
        pass_env = spec["pass_env"]
        if not isinstance(pass_env, list) or not all(
            isinstance(n, str) and ENV_NAME.fullmatch(n) for n in pass_env
        ):
            raise JobError(f"{source}: pass_env must be a list of environment variable names")
        spec["pass_env"] = sorted(set(pass_env))

    if "expect_stdout" in spec:
        exp = safe_relpath(spec["expect_stdout"], "expect_stdout")
        if not any(exp == p or exp.startswith(p.rstrip("/") + "/") for p in spec["paths"]):
            raise JobError(f"{source}: expect_stdout {exp!r} is not inside one of the paths")
        spec["expect_stdout"] = exp

    sums = spec.get("expect_sha256", {})
    if not isinstance(sums, dict) or not all(
        isinstance(v, str) and SHA256_HEX.fullmatch(v) for v in sums.values()
    ):
        raise JobError(f"{source}: expect_sha256 must map paths to lower-case SHA-256 hex digests")
    spec["expect_sha256"] = {safe_relpath(k, "expect_sha256"): v for k, v in sums.items()}

    cfg = config or ReprojobConfig()
    spec_allowed = spec.get("allowed_data_branches")
    if spec_allowed is not None:
        if not isinstance(spec_allowed, list):
            raise JobError(f"{source}: allowed_data_branches must be a list of branch names")
        spec["allowed_data_branches"] = sorted(
            {validate_branch_name(b, "allowed_data_branches") for b in spec_allowed}
        )

    cfg_allowed = set(cfg.data.allowed_branches) | set(cfg.data.refs)
    effective_allowed = (
        cfg_allowed if cfg_allowed else set(spec.get("allowed_data_branches", []))
    )

    data = spec.get("data_branches", [])
    if not isinstance(data, list):
        raise JobError(f"{source}: data_branches must be a list of branch names")
    validated_data = [validate_branch_name(b, "data_branches") for b in data]
    if validated_data:
        if not effective_allowed:
            raise JobError(
                f"{source}: data_branches requested {validated_data}, "
                "but no allowed data branches are configured"
            )
        disallowed = [b for b in validated_data if b not in effective_allowed]
        if disallowed:
            raise JobError(
                f"{source}: data_branches {disallowed} not in allowed branches "
                f"{sorted(effective_allowed)}"
            )
    spec["data_branches"] = sorted(set(validated_data))

    if "data_mode" in spec and spec["data_mode"] not in VALID_DATA_MODES:
        raise JobError(f"{source}: data_mode must be one of {VALID_DATA_MODES}")

    if "lock" in spec:
        try:
            # Merge with the project's lock settings: a job that overrides only
            # `packages` is valid when the project already names a lock file.
            lock_cfg = lock_config_from_dict(spec["lock"], base=cfg.lock)
        except ConfigError as exc:
            raise JobError(f"{source}: {exc}") from exc
        if lock_cfg.file is not None:
            safe_relpath(lock_cfg.file, "lock.file")

    excl = spec.get("results_exclude", [])
    if not isinstance(excl, list) or not all(isinstance(g, str) and g for g in excl):
        raise JobError(f"{source}: results_exclude must be a list of glob patterns")
    spec["results_exclude"] = excl

    conflicting = [
        rel
        for rel in sorted(spec["expect_sha256"])
        if any(fnmatch.fnmatch(rel, g) for g in excl)
    ]
    if conflicting:
        raise JobError(
            f"{source}: expect_sha256 paths cannot also match results_exclude: {conflicting}"
        )

    spec["kaggle"] = _validate_kaggle_section(spec.get("kaggle", {}), Path(source))
    return spec, raw


def load_job(
    name: str,
    jobs_dir: Path,
    *,
    config: ReprojobConfig | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Load, validate, and normalize ``<jobs_dir>/<name>.json``.

    Returns a ``(spec, raw_bytes)`` tuple or raises :class:`JobError`.
    """
    if not JOB_NAME.fullmatch(name):
        raise JobError(f"job name {name!r}: lower-case letters, digits and '-' only")
    path = jobs_dir / f"{name}.json"
    if not path.is_file():
        raise JobError(f"no job file {path}")
    return parse_job_bytes(name, path.read_bytes(), source=path, config=config)


def snapshot(
    tree: Path, *, skip_paths: Collection[str] = (), directories: set[str] | None = None
) -> dict[str, str]:
    """Return a mapping of relative POSIX paths under ``tree`` to what each one holds.

    A regular file maps to the SHA-256 digest of its bytes. A symlink, to a file or a
    directory, maps to ``"symlink:<target>"`` and is never followed, so a link that a job
    leaves behind is recorded instead of being skipped. If supplied, directories
    collects real directory paths separately so empty folders need no file digest.
    """
    skip_set = set(skip_paths)
    out: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(tree):
        rel_root = Path(dirpath).relative_to(tree).as_posix()
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            if d in SKIP_DIRS:
                continue
            rel_d = d if rel_root == "." else f"{rel_root}/{d}"
            if rel_d in skip_set:
                continue
            dp = Path(dirpath) / d
            if dp.is_symlink():
                out[rel_d] = SYMLINK_PREFIX + os.readlink(dp)
                continue
            if directories is not None:
                directories.add(rel_d)
            kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            rel = p.relative_to(tree).as_posix()
            if p.is_symlink():
                out[rel] = SYMLINK_PREFIX + os.readlink(p)
            elif p.is_file():
                out[rel] = sha256_file(p)
    return out


def list_all_files(tree: Path) -> set[str]:
    """Return the relative POSIX paths of all regular files under ``tree``.

    Unlike ``snapshot`` this does not prune ``SKIP_DIRS``, so it sees the cache
    folders too. Callers use it as the "what existed before the run" baseline.
    """
    out: set[str] = set()
    if not tree.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(tree):
        dirnames[:] = sorted(dirnames)
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.is_file():
                out.add(p.relative_to(tree).as_posix())
    return out


def skipped_new_files(tree: Path, existing: set[str]) -> list[str]:
    """Return new regular files under ``SKIP_DIRS`` that the result snapshot leaves out.

    ``snapshot`` prunes cache directories (``SKIP_DIRS``) entirely, so a file a job
    writes on purpose into such a folder would otherwise vanish from the manifest with
    no trace. The caller lists the returned paths in the manifest so a run can never
    look like it produced nothing when it wrote into a skipped directory. ``existing``
    is the baseline from ``list_all_files`` taken before the job ran.
    """
    out: list[str] = []
    if not tree.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(tree):
        # Do not prune SKIP_DIRS here: those folders are exactly what we look into.
        dirnames[:] = sorted(dirnames)
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if not p.is_file() or p.is_symlink():
                continue
            rel = p.relative_to(tree).as_posix()
            if rel in existing:
                continue
            # Folders only: a file whose own name is a skipped folder's name
            # (a file called .ruff_cache) is a normal result, not skipped.
            if any(part in SKIP_DIRS for part in Path(rel).parts[:-1]):
                out.append(rel)
    return sorted(out)


def _executable_files(tree: Path, entries: dict[str, str]) -> set[str]:
    """Return the regular files among ``entries`` that have an execute bit set."""
    out: set[str] = set()
    for rel, value in entries.items():
        if value.startswith(SYMLINK_PREFIX):
            continue
        with contextlib.suppress(OSError):
            if os.lstat(tree / rel).st_mode & 0o111:
                out.add(rel)
    return out


def job_environment(spec: dict[str, Any], base: dict[str, str] | None = None) -> dict[str, str]:
    """Return the environment for a job's process.

    Only variables in :data:`JOB_ENV_ALLOWLIST`, locale variables (``LC_*``) and names the job
    lists in ``pass_env`` are taken from ``base`` (default: ``os.environ``); the job's own
    ``env`` is applied on top.
    """
    source = dict(os.environ if base is None else base)
    windows = os.name == "nt"
    wanted = set(JOB_ENV_ALLOWLIST) | set(spec.get("pass_env", ()))
    if windows:
        wanted = {w.upper() for w in wanted}
    env: dict[str, str] = {}
    for key, value in source.items():
        cmp_key = key.upper() if windows else key
        if cmp_key in wanted or cmp_key.startswith(JOB_ENV_ALLOWED_PREFIXES):
            env[key] = value
    env.update(spec.get("env", {}))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def git_env(base: dict[str, str] | None = None) -> dict[str, str]:
    """Return the environment for Git commands reprojob runs.

    System and global Git config, and config passed in through ``GIT_CONFIG_COUNT``,
    ``GIT_CONFIG_KEY_<n>``/``GIT_CONFIG_VALUE_<n>`` or ``GIT_CONFIG_PARAMETERS``, are ignored and
    Git never prompts for credentials, unless ``REPROJOB_GIT_CONFIG=inherit`` is set.
    Credentials for ``reprojob fetch`` come from ``REPROJOB_GIT_TOKEN`` or ``GH_TOKEN``.
    """
    env = dict(os.environ if base is None else base)
    if env.get("REPROJOB_GIT_CONFIG", "").strip().lower() != "inherit":
        # Config passed in through the environment counts as outside config too.
        for key in list(env):
            upper = key.upper()
            if upper in ("GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS") or upper.startswith(
                ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
            ):
                del env[key]
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_GLOBAL"] = os.devnull
        env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _check_no_symlinks(root: Path, rel: str) -> None:
    cur = root
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            raise JobError(f"symlink in input path {cur.relative_to(root).as_posix()!r}")
    if cur.is_dir():
        for dirpath, dirnames, filenames in os.walk(cur, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
            for d in dirnames:
                dp = Path(dirpath) / d
                if dp.is_symlink():
                    raise JobError(f"symlink in input path {dp.relative_to(root).as_posix()!r}")
            for fn in sorted(filenames):
                fp = Path(dirpath) / fn
                if fp.is_symlink():
                    raise JobError(f"symlink in input path {fp.relative_to(root).as_posix()!r}")


def copy_inputs(root: Path, paths: list[str], work: Path) -> None:
    """Copy declared input files and directories from ``root`` into ``work``."""
    for rel in paths:
        _check_no_symlinks(root, rel)
        src = root / rel
        if not src.exists():
            raise JobError(f"input path {rel!r} does not exist under {root}")
        dst = work / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            if src.is_dir():
                shutil.copytree(
                    src, dst, ignore=shutil.ignore_patterns(*SKIP_DIRS), dirs_exist_ok=True
                )
            else:
                shutil.copy2(src, dst)
        except (OSError, shutil.Error) as exc:
            raise JobError(f"failed to copy input path {rel!r}: {exc}") from exc


def _validate_data_tree(src: Path) -> None:
    src_resolved = src.resolve()
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        for name in (*dirnames, *filenames):
            entry = Path(dirpath) / name
            if entry.is_symlink():
                raw_target = os.readlink(entry)
                if Path(raw_target).is_absolute():
                    raise JobError(f"absolute symlink in data tree: {entry}")
                try:
                    resolved = entry.resolve()
                except OSError as exc:
                    raise JobError(f"invalid symlink in data tree: {entry}") from exc
                if not resolved.is_relative_to(src_resolved):
                    raise JobError(f"escaping symlink in data tree: {entry}")


def _hardlink_tree(src: Path, dst: Path) -> None:
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        rel_dir = Path(dirpath).relative_to(src)
        target_dir = dst / rel_dir
        target_dir.mkdir(parents=True, exist_ok=True)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            src_dir = Path(dirpath) / d
            dst_dir = target_dir / d
            if src_dir.is_symlink():
                link_target = os.readlink(src_dir)
                try:
                    dst_dir.symlink_to(link_target, target_is_directory=True)
                except OSError:
                    shutil.copytree(src_dir, dst_dir, dirs_exist_ok=True)
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in sorted(filenames):
            src_file = Path(dirpath) / fn
            dst_file = target_dir / fn
            if src_file.is_symlink():
                link_target = os.readlink(src_file)
                try:
                    dst_file.symlink_to(link_target)
                except OSError:
                    if src_file.is_file():
                        shutil.copy2(src_file, dst_file)
                continue
            if not src_file.is_file():
                continue
            try:
                os.link(src_file, dst_file)
            except OSError:
                shutil.copy2(src_file, dst_file)


def _make_owner_writable(tree: Path) -> None:
    """Give a private copy of fetched data its write permissions back."""
    for dirpath, _dirnames, filenames in os.walk(tree):
        for path in (Path(dirpath), *(Path(dirpath, name) for name in filenames)):
            if not path.is_symlink():
                path.chmod(stat.S_IMODE(path.stat().st_mode) | stat.S_IWUSR)


def data_inventory_path(data_root: Path, branch: str) -> Path:
    """Return the metadata inventory file path for ``branch`` under ``data_root``."""
    validate_branch_name(branch, "data_branches")
    key = hashlib.sha256(branch.encode("utf-8")).hexdigest()
    return data_root / INVENTORY_DIR / f"{key}.json"


def _inventory_digest(
    branch: str,
    commit: str,
    files: dict[str, str],
    symlinks: dict[str, str],
) -> str:
    payload = {
        "branch": branch,
        "commit": commit,
        "files": files,
        "symlinks": symlinks,
    }
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def compute_data_inventory(src: Path, branch: str, commit: str) -> dict[str, Any]:
    """Compute a deterministic content inventory for a fetched data branch directory."""
    validate_branch_name(branch, "data_branches")
    if src.is_symlink() or not src.is_dir():
        raise JobError(f"data branch {branch!r} directory {src} is missing or a symlink")
    _validate_data_tree(src)
    files: dict[str, str] = {}
    symlinks: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        rel_root = Path(dirpath).relative_to(src)
        kept_dirs: list[str] = []
        for d in sorted(dirnames):
            entry = Path(dirpath) / d
            rel = (rel_root / d).as_posix()
            if entry.is_symlink():
                symlinks[rel] = os.readlink(entry)
            else:
                kept_dirs.append(d)
        dirnames[:] = kept_dirs
        for fn in sorted(filenames):
            entry = Path(dirpath) / fn
            rel = (rel_root / fn).as_posix()
            if rel == COMMIT_MARKER:
                if entry.is_symlink() or not entry.is_file():
                    raise JobError(f"invalid commit marker in data branch {branch!r}")
                continue
            if entry.is_symlink():
                symlinks[rel] = os.readlink(entry)
            elif entry.is_file():
                files[rel] = sha256_file(entry)
            else:
                raise JobError(f"unsupported file type in data branch {branch!r}: {rel}")
    return {
        "inventory_version": 1,
        "branch": branch,
        "commit": commit,
        "files": files,
        "symlinks": symlinks,
        "inventory_sha256": _inventory_digest(branch, commit, files, symlinks),
    }


def write_data_inventory(data_root: Path, branch: str, commit: str) -> dict[str, Any]:
    """Compute and atomically persist the content inventory for ``data_root / branch``."""
    src = data_root / branch
    inv = compute_data_inventory(src, branch, commit)
    inv_path = data_inventory_path(data_root, branch)
    if inv_path.parent.is_symlink() or inv_path.is_symlink():
        raise JobError(f"unsafe symlink at data inventory path for {branch!r}")
    inv_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{inv_path.stem}-", dir=inv_path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(inv, indent=1, sort_keys=True) + "\n")
        os.replace(tmp_path, inv_path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return inv


def verify_data_inventory(data_root: Path, branch: str, expected_commit: str) -> dict[str, Any]:
    """Verify ``data_root / branch`` matches its persisted fetch content inventory."""
    validate_branch_name(branch, "data_branches")
    src = data_root / branch
    marker = src / COMMIT_MARKER
    if marker.is_symlink() or not marker.is_file():
        raise JobError(
            f"data branch {branch!r} is missing {COMMIT_MARKER} (run 'reprojob fetch <job>')"
        )
    try:
        marker_commit = marker.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        raise JobError(f"cannot read commit marker {marker}: {exc}") from exc
    if marker_commit != expected_commit:
        raise JobError(
            f"data branch {branch!r} commit marker changed ({marker_commit!r} != {expected_commit!r})"
        )

    inv_path = data_inventory_path(data_root, branch)
    if inv_path.parent.is_symlink() or inv_path.is_symlink() or not inv_path.is_file():
        raise JobError(
            f"data branch {branch!r} has no content inventory (run 'reprojob fetch <job>')"
        )
    try:
        inv = json.loads(inv_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise JobError(f"cannot read data inventory for {branch!r}: {exc}") from exc
    if (
        not isinstance(inv, dict)
        or inv.get("inventory_version") != 1
        or inv.get("branch") != branch
        or inv.get("commit") != expected_commit
        or not isinstance(inv.get("files"), dict)
        or not isinstance(inv.get("symlinks"), dict)
        or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in inv["files"].items()
        )
        or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in inv["symlinks"].items()
        )
        or inv.get("inventory_sha256")
        != _inventory_digest(branch, expected_commit, inv["files"], inv["symlinks"])
    ):
        raise JobError(
            f"invalid or stale content inventory for data branch {branch!r} (re-run 'reprojob fetch <job>')"
        )

    actual = compute_data_inventory(src, branch, expected_commit)
    if (
        actual["files"] != inv["files"]
        or actual["symlinks"] != inv["symlinks"]
        or actual["inventory_sha256"] != inv["inventory_sha256"]
    ):
        raise JobError(
            f"mounted data branch {branch!r} contents do not match its fetched inventory "
            "(re-run 'reprojob fetch <job>')"
        )
    return {
        "commit": expected_commit,
        "files": len(actual["files"]),
        "symlinks": len(actual["symlinks"]),
        "inventory_sha256": actual["inventory_sha256"],
    }


def _mount_data_with_inventory(
    root: Path,
    branches: list[str],
    work: Path,
    *,
    data_dir: str = "data-in",
    mode: str = "symlink",
) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    if mode not in VALID_DATA_MODES:
        raise JobError(f"data_mode {mode!r} must be one of {VALID_DATA_MODES}")
    safe_data_dir = safe_relpath(data_dir, "data.dir")
    data_root = root / safe_data_dir
    commits: dict[str, str] = {}
    inventories: dict[str, dict[str, Any]] = {}
    for branch in branches:
        validate_branch_name(branch, "data_branches")
        src = data_root / branch
        marker = src / COMMIT_MARKER
        if marker.is_symlink() or not marker.is_file():
            raise JobError(
                f"data branch {branch!r} was not fetched into {safe_data_dir}/{branch} "
                "(run 'reprojob fetch <job>')"
            )
        try:
            commit = marker.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise JobError(f"cannot read commit marker {marker}: {exc}") from exc
        if not commit:
            raise JobError(f"empty commit marker {marker}")
        inv_summary = verify_data_inventory(data_root, branch, commit)
        dst = work / safe_data_dir / branch
        if dst.exists() or dst.is_symlink():
            raise JobError(
                f"data mount path {safe_data_dir}/{branch} collides with job input paths"
            )
        dst.parent.mkdir(parents=True, exist_ok=True)
        if mode == "symlink":
            try:
                dst.symlink_to(src.resolve(), target_is_directory=True)
            except OSError:
                _hardlink_tree(src, dst)
        elif mode == "hardlink":
            _hardlink_tree(src, dst)
        else:
            shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
            _make_owner_writable(dst)
            copied_inv = compute_data_inventory(dst, branch, commit)
            if copied_inv["inventory_sha256"] != inv_summary["inventory_sha256"]:
                raise JobError(
                    f"copied data branch {branch!r} changed while mounting (re-run 'reprojob fetch <job>')"
                )
        commits[branch] = commit
        inventories[branch] = inv_summary
    return commits, inventories


def mount_data(
    root: Path,
    branches: list[str],
    work: Path,
    *,
    data_dir: str = "data-in",
    mode: str = "symlink",
) -> dict[str, str]:
    """Mount fetched data branches into ``work/<data_dir>/<branch>/``.

    ``mode`` controls how data is exposed:
    - ``"symlink"`` (default): creates a directory symlink (zero copy overhead).
    - ``"hardlink"``: hard-links individual files (falls back to copy across devices).
    - ``"copy"``: copies the full directory tree into ``work``.

    Verifies every branch against its persisted content inventory before mounting.
    Returns ``{branch: commit_sha}``. Raises :class:`JobError` if a branch was not fetched
    or its contents differ from the inventory.
    """
    commits, _ = _mount_data_with_inventory(
        root,
        branches,
        work,
        data_dir=data_dir,
        mode=mode,
    )
    return commits


def git_commit(root: Path) -> str | None:
    """Return the commit SHA from ``git rev-parse HEAD``.

    Only an extracted bundle with no ``.git`` falls back to ``BUNDLE_INFO.json``.
    """
    info = root / BUNDLE_INFO
    if is_bundle(root):
        try:
            data = json.loads(info.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return None
        if not isinstance(data, dict):
            return None
        commit = data.get("git_commit")
        if commit is None:
            return None
        if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
            raise JobError(
                f"{info.name}: git_commit {commit!r} is not a 40-character lowercase commit SHA"
            )
        return commit
    try:
        res = subprocess.run(
            ["git", *GIT_SAFE_OPTIONS, "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=git_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if res.returncode != 0:
        return None
    commit = res.stdout.strip()
    return commit if re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) else None


def git_dirty(root: Path, paths: list[str]) -> bool | None:
    """Return whether ``paths`` have uncommitted Git changes under ``root``."""
    if is_bundle(root):
        return False
    try:
        res = subprocess.run(
            [
                "git",
                *GIT_SAFE_OPTIONS,
                "-c",
                "core.quotePath=false",
                "-C",
                str(root),
                "status",
                "--porcelain",
                "--",
                *paths,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=git_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return bool(res.stdout.strip()) if res.returncode == 0 else None


def git_error(root: Path) -> str | None:
    """Explain why ``git_commit`` or ``git_dirty`` could not read Git under ``root``.

    Returns ``None`` when Git answers normally. The manifest stores this text next to
    the ``null`` commit and dirty flags, so a missing provenance line has a reason.
    """
    if is_bundle(root):
        return None
    try:
        res = subprocess.run(
            ["git", *GIT_SAFE_OPTIONS, "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=git_env(),
        )
    except OSError as exc:
        return f"git could not be started: {exc}"
    except subprocess.TimeoutExpired:
        return "git rev-parse HEAD timed out after 30s"
    if res.returncode != 0:
        detail = (res.stderr or res.stdout).strip().splitlines()
        return (
            f"git rev-parse HEAD failed ({res.returncode}): {detail[-1] if detail else 'no output'}"
        )
    # The commit is readable but the work tree may not be: a damaged index or a
    # broken checkout makes ``git status`` fail, which ``git_dirty`` reports as
    # ``None``. Record that case too, with the same arguments ``git_dirty`` uses.
    try:
        status_res = subprocess.run(
            [
                "git",
                *GIT_SAFE_OPTIONS,
                "-c",
                "core.quotePath=false",
                "-C",
                str(root),
                "status",
                "--porcelain",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=git_env(),
        )
    except OSError as exc:
        return f"git could not be started: {exc}"
    except subprocess.TimeoutExpired:
        return "git status --porcelain timed out after 30s"
    if status_res.returncode != 0:
        detail = (status_res.stderr or status_res.stdout).strip().splitlines()
        return (
            f"git status --porcelain failed ({status_res.returncode}): "
            f"{detail[-1] if detail else 'no output'}"
        )
    return None


def inputs_match_commit(root: Path, commit: str, paths: list[str], work: Path) -> bool | None:
    """Return whether the copied inputs in ``work`` hold the bytes of ``paths`` at ``commit``.

    The copy is compared with a fresh index read from the commit, so neither the checkout
    nor index flags such as ``assume-unchanged`` or ``skip-worktree`` can hide a change made
    while the inputs were being copied. ``root`` may be a folder inside its repository: the
    index is read from the commit's tree at that folder. Attributes come from the copy and,
    for files it lacks, from that tree. A file that still differs is hashed once more with
    the attributes of the checkout at its full path, so a ``.gitattributes`` above ``root``
    (line endings set at the top of a repository with several projects) is honoured too.
    Files the commit does not track, the folders ``copy_inputs`` leaves out, and the files
    inside a submodule are not compared (a submodule's own commit is not checked either).
    ``None`` means Git could not tell.
    """
    env = {**git_env(), "GIT_OPTIONAL_LOCKS": "0"}

    def git(
        *args: str, cwd: Path | None = None, index: str | None = None
    ) -> subprocess.CompletedProcess[bytes]:
        run_env = env if index is None else {**env, "GIT_INDEX_FILE": index}
        return subprocess.run(
            ["git", *GIT_SAFE_OPTIONS, *args],
            capture_output=True,
            timeout=600,
            check=False,
            env=run_env,
            cwd=cwd,
        )

    try:
        info = git(
            "-C", str(root), "rev-parse", "--absolute-git-dir", "--show-toplevel", "--show-prefix"
        )
        if info.returncode != 0:
            return None
        lines = info.stdout.decode("utf-8", "surrogateescape").split("\n")
        if len(lines) < 2 or not lines[1]:
            return None
        git_dir, top = lines[0], lines[1]
        prefix = (lines[2] if len(lines) > 2 else "").rstrip("/")
        tree = f"{commit}:{prefix}" if prefix else commit
        work_abs = work.resolve()
        base = ("--git-dir", git_dir, "--work-tree", str(work_abs))
        with tempfile.TemporaryDirectory(prefix="reprojob-index-") as tmp:
            index = str(Path(tmp) / "index")
            if git(*base, "read-tree", tree, index=index).returncode != 0:
                return None
            # Fills in the stat data, hashing each copied file as Git would store it.
            git(*base, "update-index", "-q", "--refresh", cwd=work_abs, index=index)
            skipped = [f":(exclude,glob)**/{d}/**" for d in sorted(SKIP_DIRS)]
            diff = git(
                *base,
                "diff-files",
                "--raw",
                "-z",
                "--ignore-submodules=all",
                "--",
                *paths,
                *skipped,
                cwd=work_abs,
                index=index,
            )
            if diff.returncode != 0:
                return None
            return _differences_are_attributes_only(diff.stdout, git, top, prefix, work_abs)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None


def _differences_are_attributes_only(
    raw: bytes,
    git: Callable[..., subprocess.CompletedProcess[bytes]],
    top: str,
    prefix: str,
    work: Path,
) -> bool:
    """Return whether every entry of ``diff-files --raw -z`` output is only a filter difference.

    A modified regular file with its mode unchanged is hashed as if it lay at its full path in
    the checkout at ``top``, so attributes above the project folder apply; when that hash is
    the commit's blob, the file is the same. Any other difference (a deleted file, a new mode,
    a type change) counts as a change.
    """
    fields = raw.split(b"\0")
    i = 0
    while i + 1 < len(fields) and fields[i]:
        meta, name = fields[i].decode("ascii").split(), fields[i + 1]
        i += 2
        if len(meta) != 5:
            return False
        old_mode, new_mode, old_sha, _new_sha, status = meta
        old_mode = old_mode.lstrip(":")
        if status != "M" or old_mode != new_mode or old_mode not in ("100644", "100755"):
            return False
        rel = name.decode("utf-8", "surrogateescape")
        full = f"{prefix}/{rel}" if prefix else rel
        copied = work / rel
        if copied.is_symlink() or not copied.is_file():
            return False
        rehash = git("-C", top, "hash-object", f"--path={full}", "--", str(copied))
        if rehash.returncode != 0 or rehash.stdout.strip().decode("ascii") != old_sha:
            return False
    return True


def lock_pins(root: Path, lockfile: str | None) -> dict[str, str]:
    """Parse exact ``package==version`` pins from ``root / lockfile``."""
    pins: dict[str, str] = {}
    if not lockfile:
        return pins
    rel = safe_relpath(lockfile, "lock.file")
    lock = root / rel
    if not lock.is_file():
        raise JobError(f"lockfile {rel!r} does not exist under {root}")
    try:
        content = lock.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise JobError(f"cannot read lockfile {rel!r}: {exc}") from exc
    for line in content.splitlines():
        m = re.match(
            r"^([A-Za-z0-9_.-]+)(?:\[[A-Za-z0-9_.,\s-]+\])?\s*==\s*([^\s;#\\]+)",
            line.strip(),
        )
        if m:
            pins[normalize_package_name(m.group(1))] = m.group(2)
    return pins


def cpu_model() -> str | None:
    """Return the host CPU model name on Linux, or ``None`` if unavailable."""
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        return None
    return None


def mem_total_mb() -> int | None:
    """Return total host memory in MiB on Linux, or ``None`` if unavailable."""
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        return None
    return None


def job_interpreter(command: list[str]) -> str:
    """Return the Python a job runs: ``command[0]`` when it names a Python, else ``sys.executable``.

    ``"{python}"`` is reprojob's own interpreter. A command that starts with anything else that
    is not a Python (a shell, for example) falls back to ``sys.executable`` too.
    """
    first = command[0]
    if first != "{python}" and PYTHON_NAME.match(Path(first).name):
        return first
    return sys.executable


# Interpreter options that decide where Python looks for modules and startup code.
MODULE_PATH_OPTIONS = "EIPSs"


def interpreter_options(command: list[str]) -> list[str]:
    """Return the :data:`MODULE_PATH_OPTIONS` that a job gives its Python, such as ``["-I"]``.

    Reads the options as Python does: up to the script, ``-c``, ``-m``, ``-`` or ``--``, with
    several letters in one argument (``-Im``) and the values of ``-W`` and ``-X`` skipped. Empty
    when ``command[0]`` is not a Python.
    """
    if command[0] != "{python}" and not PYTHON_NAME.match(Path(command[0]).name):
        return []
    found: list[str] = []
    args = iter(command[1:])
    for arg in args:
        if arg == "--check-hash-based-pycs":
            next(args, None)
            continue
        if not arg.startswith("-") or arg in ("-", "--"):
            break
        if arg.startswith("--"):
            continue
        for position, letter in enumerate(arg[1:], start=1):
            if letter in "cm":
                return found
            if letter in "WX":
                if position == len(arg) - 1:
                    next(args, None)
                break
            if letter in MODULE_PATH_OPTIONS and f"-{letter}" not in found:
                found.append(f"-{letter}")
    return found


# Run with -I -S: only the interpreter's own standard library is on the path, and no
# sitecustomize.py or .pth file runs.
INTERPRETER_PROBE = (
    "import json, platform, sys\n"
    "print(json.dumps({'python': platform.python_version(),\n"
    "    'implementation': platform.python_implementation(), 'path': sys.path}))"
)
# Run as the job runs. Everything the package check needs is imported from the standard library
# (the path that the first probe found, in sys.argv[2:]) before the job's own path counts, so a
# json.py there cannot change the answer. The first line is written before ``platform`` is
# imported the way the job would import it: from its own path, unless its startup code
# (sitecustomize.py) has loaded it already.
JOB_PROBE = (
    "import sys\n"
    "loaded = sys.modules.get('platform')\n"
    "safe = sys.flags.isolated or getattr(sys.flags, 'safe_path', False)\n"
    "path = sys.path[:] if safe else sys.path[1:]\n"
    "sys.path[:] = sys.argv[2:]\n"
    "import email.parser, importlib.metadata as md, json\n"
    "write, dumps = sys.stdout.write, json.dumps\n"
    "sys.modules.pop('platform', None)\n"
    "if loaded is not None:\n"
    "    sys.modules['platform'] = loaded\n"
    "sys.path[:] = path\n"
    "pkgs = {}\n"
    "for name in json.loads(sys.argv[1]):\n"
    "    try:\n"
    "        pkgs[name] = md.version(name)\n"
    "    except md.PackageNotFoundError:\n"
    "        pkgs[name] = None\n"
    "write(dumps(pkgs) + '\\n')\n"
    "sys.stdout.flush()\n"
    "try:\n"
    "    import platform\n"
    "    seen = {'python': str(platform.python_version())[:100],\n"
    "            'implementation': str(platform.python_implementation())[:100]}\n"
    "except BaseException:\n"
    "    seen = {}\n"
    "write(dumps(seen) + '\\n')\n"
)


# Variables that make the dynamic loader put other code into every program it starts. A job may
# use them, but they could answer in place of the interpreter, so the probes run without them.
LOADER_INJECTION = ("LD_PRELOAD", "LD_AUDIT", "DYLD_INSERT_LIBRARIES")


def _probe_lines(
    command: list[str], env: dict[str, str] | None, cwd: Path | None
) -> list[Any]:
    """Run a probe and return the JSON value of each line it printed; empty when it failed."""
    try:
        res = subprocess.run(
            command, cwd=cwd, env=env, capture_output=True, text=True, timeout=60, check=True
        )
        return [json.loads(line) for line in res.stdout.splitlines()]
    except (OSError, subprocess.SubprocessError, ValueError):
        return []


def environment(
    root: Path,
    python: str,
    lock_config: LockConfig | None = None,
    *,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
    options: Sequence[str] = (),
) -> dict[str, Any]:
    """Inspect the Python interpreter, checked packages, lock status, and host hardware.

    Two probes run ``python`` in ``cwd`` with ``env`` (default: ``os.environ``), as the job runs, but
    without :data:`LOADER_INJECTION`. The first one is isolated (``-I -S``) and gives the version and
    the implementation, so nothing on the job's ``PYTHONPATH`` can change them; for reprojob's own
    interpreter it does not get the job's environment at all. The second one gives the package versions, with
    ``PYTHONPATH`` and user site-packages as the job sees them, and what the job itself would read
    as its Python: ``python_seen_by_job`` holds that when it differs, and is ``None`` when not.
    ``options`` are the job's own :func:`interpreter_options`; only the second probe gets them, so
    with ``-I`` it ignores ``PYTHONPATH`` as the job does.
    """
    lock_cfg = lock_config or LockConfig()
    pins = lock_pins(root, lock_cfg.file)
    # With a lockfile but no explicit package list, every pinned package is checked, so
    # "matches_lock" never passes on the Python version alone.
    checked_packages = (
        [normalize_package_name(p) for p in lock_cfg.packages]
        if lock_cfg.packages
        else sorted(pins)
    )
    interp: dict[str, Any] = {"python": None, "implementation": None}
    packages: dict[str, str | None] = {p: None for p in checked_packages}
    seen: dict[str, str | None] | None = None
    host_env, env = (
        {name: value for name, value in source.items() if name not in LOADER_INJECTION}
        for source in (os.environ, os.environ if env is None else env)
    )
    own = _probe_lines(
        [python, "-I", "-S", "-c", INTERPRETER_PROBE], host_env if python == sys.executable else env, cwd
    )
    answer = own[0] if len(own) == 1 and isinstance(own[0], dict) else {}
    stdlib = answer.get("path")
    if (
        all(isinstance(answer.get(key), str) for key in interp)
        and isinstance(stdlib, list)
        and all(isinstance(entry, str) for entry in stdlib)
    ):
        interp = {key: answer[key] for key in interp}
        job = _probe_lines(
            [python, *options, "-c", JOB_PROBE, json.dumps(checked_packages), *stdlib], env, cwd
        )
        if job and isinstance(job[0], dict):
            found = {p: job[0].get(p) for p in checked_packages}
            packages = {p: v if isinstance(v, str) else None for p, v in found.items()}
        view = job[1] if len(job) == 2 and isinstance(job[1], dict) else {}
        view = {key: view.get(key) for key in interp}
        if view != interp:
            seen = view

    expected_pkgs = {p: pins.get(p) for p in checked_packages} if lock_cfg.file is not None else {}
    lock_file_sha256 = (
        sha256_file(root / safe_relpath(lock_cfg.file, "lock.file"))
        if lock_cfg.file is not None
        else None
    )

    matches: bool | None = None
    has_lock_check = lock_cfg.file is not None or lock_cfg.python_prefix is not None
    if has_lock_check:
        py_ok = True
        if lock_cfg.python_prefix is not None:
            py_ok = bool(
                interp["python"] and interp["python"].startswith(lock_cfg.python_prefix)
            )
        impl_ok = interp["implementation"] == lock_cfg.implementation
        pkgs_ok = True
        if lock_cfg.file is not None and checked_packages:
            pkgs_ok = all(
                pins.get(p) is not None and packages.get(p) == pins.get(p)
                for p in checked_packages
            )
        matches = py_ok and impl_ok and pkgs_ok

    return {
        "interpreter": python,
        "python": interp["python"],
        "implementation": interp["implementation"],
        "python_seen_by_job": seen,
        "packages": packages,
        "lock_file": lock_cfg.file,
        "lock_file_sha256": lock_file_sha256,
        "lock_python_prefix": lock_cfg.python_prefix,
        "lock_packages": expected_pkgs,
        "matches_lock": matches,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "cpus": os.cpu_count(),
        "cpu_model": cpu_model(),
        "mem_total_mb": mem_total_mb(),
        "backend": os.environ.get("REPROJOB_BACKEND", "local"),
        "github_run": os.environ.get("GITHUB_RUN_ID"),
        "codespace": os.environ.get("CODESPACE_NAME"),
    }


def strict_lock_problems(
    env_info: dict[str, Any], lock_config: LockConfig, command: list[str] | None = None
) -> list[str]:
    """Return why ``env_info`` does not prove a run matched its lock; empty when it does.

    Used by ``reprojob run --strict``. Each entry is one stable word, so CI can read it:
    ``no_lock_file``, ``interpreter_unknown``, ``interpreter_probe_failed``,
    ``interpreter_mismatch`` (the job would read another version or implementation than the
    interpreter has, see ``python_seen_by_job``), ``python``,
    ``implementation``, ``no_checked_packages`` or ``package:<name>``. Without
    ``lock.python_prefix`` the Python version itself is not compared, only the implementation.
    ``interpreter_unknown`` means ``command[0]`` is neither ``{python}`` nor a Python (a shell,
    ``uv``, ``make``, a script), so the probe could only look at reprojob's own interpreter.
    """
    problems: list[str] = []
    if lock_config.file is None:
        problems.append("no_lock_file")
    if command and command[0] != "{python}" and not PYTHON_NAME.match(Path(command[0]).name):
        problems.append("interpreter_unknown")
    if env_info.get("python") is None:
        problems.append("interpreter_probe_failed")
        return problems
    if env_info.get("python_seen_by_job") is not None:
        problems.append("interpreter_mismatch")
    prefix = lock_config.python_prefix
    if prefix is not None and not env_info["python"].startswith(prefix):
        problems.append("python")
    if env_info.get("implementation") != lock_config.implementation:
        problems.append("implementation")
    if lock_config.file is not None:
        expected = env_info.get("lock_packages") or {}
        if not expected:
            problems.append("no_checked_packages")
        got = env_info.get("packages") or {}
        for name in sorted(expected):
            if expected[name] is None or got.get(name) != expected[name]:
                problems.append(f"package:{name}")
    return problems


def resolve_jobs_dir(
    root: Path,
    config: ReprojobConfig,
    jobs_dir: Path | None = None,
) -> Path:
    """Resolve the jobs directory from an explicit path or project configuration."""
    if jobs_dir is not None:
        return jobs_dir if jobs_dir.is_absolute() else (root / jobs_dir)
    return root / safe_relpath(config.jobs_dir, "jobs_dir")


def list_jobs(
    root: Path,
    *,
    config: ReprojobConfig | None = None,
    jobs_dir: Path | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Return ``(name, spec)`` pairs for all job files in ``jobs_dir`` sorted by name."""
    cfg = config or load_config(root)
    directory = resolve_jobs_dir(root, cfg, jobs_dir)
    out: list[tuple[str, dict[str, Any]]] = []
    if not directory.is_dir():
        return out
    for p in sorted(directory.glob("*.json")):
        if not p.is_file():
            continue
        try:
            spec, _ = load_job(p.stem, directory, config=cfg)
        except JobError as exc:
            print(f"reprojob run: warning: skipping {p.name}: {exc}", file=sys.stderr)
            continue
        out.append((p.stem, spec))
    return out


def _rmtree_force(path: Path) -> None:
    def _make_writable(target: str) -> None:
        tp = Path(target)
        if not tp.parent.is_symlink():
            with contextlib.suppress(OSError):
                tp.parent.chmod(tp.parent.stat().st_mode | 0o700)
        if not tp.is_symlink():
            with contextlib.suppress(OSError):
                tp.chmod(tp.stat().st_mode | 0o700)

    if sys.version_info >= (3, 12):

        def _on_exc(func: Any, target: str, exc: BaseException) -> None:
            if isinstance(exc, PermissionError):
                _make_writable(target)
                func(target)
            else:
                raise exc

        shutil.rmtree(path, onexc=_on_exc)
    else:

        def _on_err(func: Any, target: str, exc_info: Any) -> None:
            exc = exc_info[1]
            if isinstance(exc, PermissionError):
                _make_writable(target)
                func(target)
            else:
                raise exc

        shutil.rmtree(path, onerror=_on_err)


def _default_out_dir(root: Path, job: str) -> Path:
    parent = root / "out" / "compute"
    try:
        parent.mkdir(parents=True, exist_ok=True)
        stamp = utc_now().replace(":", "")
        return Path(tempfile.mkdtemp(prefix=f"{job}-{stamp}-", dir=parent)).resolve()
    except OSError as exc:
        raise JobError(f"cannot create output directory under {parent}: {exc}") from exc


@contextlib.contextmanager
def data_lock(data_root: Path, *, shared: bool) -> Iterator[None]:
    """Hold the data root's lock: shared for a run reading data, exclusive for a fetch.

    On Windows only ``reprojob fetch`` takes the lock (``msvcrt`` has no shared locks), so a
    fetch there can still replace data under a running job.
    """
    data_root.mkdir(parents=True, exist_ok=True)
    path = data_root / ".reprojob-fetch.lock"
    if path.is_symlink():
        raise JobError(f"unsafe symlink at fetch lock {path}")
    if os.name == "nt" and shared:  # pragma: no cover - Windows
        yield
        return
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "r+b") as lock:
        if os.name == "nt":  # pragma: no cover - Windows
            import msvcrt

            try:
                msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
            except OSError as exc:
                raise JobError(f"cannot acquire {path}: another reprojob fetch may hold the lock") from exc
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_SH if shared else fcntl.LOCK_EX)
        yield


def _open_log(path: Path) -> IO[bytes]:
    """Open a job log unbuffered, so a write error shows at the write and not at close."""
    return path.open("wb", buffering=0)


def _write_log(dst: IO[bytes], data: bytes, state: dict[str, Any]) -> None:
    """Write all of ``data`` to a job log; the first error goes to ``state["log_error"]``."""
    if state["log_error"] is not None:
        return
    view = memoryview(data)
    try:
        while view:
            # An unbuffered file may take only part of the data, for example on a full disk.
            view = view[dst.write(view) :]
    except (OSError, ValueError) as exc:
        state["log_error"] = f"writing the job's output failed: {exc}"


def _chunks(src: IO[bytes], stop: threading.Event) -> Iterator[bytes]:
    """Yield what an unbuffered pipe holds until it ends or, on POSIX, until ``stop`` is set.

    Windows cannot wait on a pipe with a time limit, so there a read waits for the pipe itself.
    """
    if os.name == "posix":
        # Poll needs no file descriptor of its own, so it also works when none is left.
        with selectors.PollSelector() as ready:
            ready.register(src, selectors.EVENT_READ)
            while not stop.is_set():
                if ready.select(timeout=0.5):
                    if not (chunk := src.read(65536)):
                        return
                    yield chunk
    else:
        while not stop.is_set() and (chunk := src.read(65536)):
            yield chunk


def _pump(
    src: IO[bytes], dst: IO[bytes], limit: int, state: dict[str, Any], stop: threading.Event
) -> None:
    """Copy ``src`` to ``dst`` until ``limit`` bytes are written, then read and drop the rest.

    A failed write does not stop the reading: a job whose output nobody reads blocks on a
    full pipe until its timeout. Setting ``stop`` does, see :func:`_chunks`.
    """
    written = 0
    try:
        for chunk in _chunks(src, stop):
            room = limit - written
            if room > 0:
                _write_log(dst, chunk[:room], state)
                written += min(room, len(chunk))
            if len(chunk) > room:
                state["truncated"] = True
    except (OSError, ValueError):
        pass


def _group_exists(pgid: int) -> bool:
    """Whether a process group still has a member that can be signalled."""
    try:
        os.killpg(pgid, 0)
    except OSError:
        return False
    return True


def _signal_process_group(proc: subprocess.Popen[bytes], sig: int) -> None:
    """Send ``sig`` to ``proc``'s process group on POSIX, falling back to ``proc`` itself."""
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except OSError:
        if sig == signal.SIGTERM:
            proc.terminate()
        else:
            proc.kill()


def _stop_timed_out(
    proc: subprocess.Popen[bytes], grace_seconds: float, reap: Callable[[], None] | None = None
) -> None:
    """Stop a timed-out job, waiting up to ``grace_seconds`` after SIGTERM before SIGKILL.

    ``reap`` collects processes handed to this one that have exited: as a subreaper, it keeps
    them as zombies, and a zombie still counts as a member of the job's process group.
    """
    if os.name == "posix":
        if grace_seconds > 0:
            deadline = time.monotonic() + grace_seconds
            _signal_process_group(proc, signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=grace_seconds)
            # A shell or wrapper ends at once on SIGTERM; the program it started may still be saving.
            while time.monotonic() < deadline:
                if reap is not None:
                    reap()
                if not _group_exists(proc.pid):
                    break
                time.sleep(0.05)
        _signal_process_group(proc, signal.SIGKILL)
    else:
        proc.kill()
    proc.wait()


def launch_error_text(exc: OSError) -> str:
    """Say why a command could not be started, without the paths that ``str(exc)`` names."""
    reason = exc.strerror or type(exc).__name__
    name = errno.errorcode.get(exc.errno) if isinstance(exc.errno, int) else None
    return f"{reason} ({name})" if name else reason


PR_SET_CHILD_SUBREAPER = 36
PR_GET_CHILD_SUBREAPER = 37
MAX_STOP_ROUNDS = 100


def _prctl_subreaper(on: bool | None) -> bool | None:
    """Get (``on`` is None) or set this process's Linux child subreaper flag.

    A subreaper inherits the descendants whose parents exit, even ones that started their
    own session, so it can still find and stop them. Returns the flag, ``True`` after a
    successful set, or ``None`` where ``prctl`` is not available.
    """
    if not sys.platform.startswith("linux"):
        return None
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        if on is None:
            flag = ctypes.c_int(0)
            if libc.prctl(PR_GET_CHILD_SUBREAPER, ctypes.byref(flag), 0, 0, 0) != 0:
                return None
            return bool(flag.value)
        return libc.prctl(PR_SET_CHILD_SUBREAPER, int(on), 0, 0, 0) == 0 or None
    except (OSError, AttributeError):
        return None


def _children(parent: int, proc: Path = Path("/proc")) -> dict[int, tuple[int, bool]]:
    """Map each child PID of ``parent`` to its process group and whether it has exited (Linux)."""
    found: dict[int, tuple[int, bool]] = {}
    try:
        names = os.listdir(proc)
    except OSError:
        return found
    for name in names:
        if not name.isdigit():
            continue
        try:
            data = (proc / name / "stat").read_bytes()
        except OSError:
            continue
        # The command name may hold spaces and parentheses; the fields after it do not.
        fields = data[data.rfind(b")") + 2 :].split()
        try:
            if int(fields[1]) == parent:
                found[int(name)] = (int(fields[2]), fields[0] in (b"Z", b"X"))
        except (IndexError, ValueError):
            continue
    return found


RUN_MARK_VARIABLE = "REPROJOB_RUN_MARK"
_SUBREAPER_LOCK = threading.Lock()
_subreaper_users = 0
_subreaper_turned_on = False


def _subreaper_enter() -> bool:
    """Start using the subreaper flag for one run; return whether this process adopts orphans.

    Runs in several threads share the flag: the first turns it on if it was off, and the
    last to leave turns it off again. A flag that was on before stays on.
    """
    global _subreaper_users, _subreaper_turned_on
    with _SUBREAPER_LOCK:
        if _subreaper_users == 0:
            was = _prctl_subreaper(None)
            _subreaper_turned_on = was is False and _prctl_subreaper(True) is True
            active = was is True or _subreaper_turned_on
        else:
            active = _prctl_subreaper(None) is True
        if active:
            _subreaper_users += 1
        return active


def _subreaper_leave() -> None:
    """End one run's use of the subreaper flag."""
    global _subreaper_users, _subreaper_turned_on
    with _SUBREAPER_LOCK:
        _subreaper_users -= 1
        if _subreaper_users == 0 and _subreaper_turned_on:
            _prctl_subreaper(False)
            _subreaper_turned_on = False


def _has_mark(pid: int, needle: bytes, proc: Path = Path("/proc")) -> bool:
    """Whether process ``pid`` has ``needle`` (``NAME=value``) in its environment (Linux)."""
    try:
        data = (proc / str(pid) / "environ").read_bytes()
    except OSError:
        return False
    return needle in data.split(b"\0")


class _Adopter:
    """Finds, reaps and stops the processes one run started, among this process's children.

    A child counts as the run's when it is in the job's process group, or when it carried
    the run's mark in its environment while it was alive. Other children, such as those of
    another run in another thread or of the program that called ``run()``, are left alone.
    A process that left the job's group, dropped the mark and exited before it was seen is
    not reaped, because it cannot be told apart from those.
    """

    def __init__(self, known: Collection[int], job_pid: int, mark: str) -> None:
        self.known = set(known) | {job_pid}
        self.group = job_pid
        self.needle = f"{RUN_MARK_VARIABLE}={mark}".encode()
        self.ours: set[int] = set()

    def _mine(self) -> dict[int, tuple[int, bool]]:
        found = {}
        for pid, (pgid, exited) in _children(os.getpid()).items():
            if pid in self.known:
                continue
            if pid in self.ours or pgid == self.group or (not exited and _has_mark(pid, self.needle)):
                self.ours.add(pid)
                found[pid] = (pgid, exited)
        return found

    def reap(self) -> None:
        """Reap the run's processes that have ended, so they leave the job's group."""
        for pid, (_pgid, exited) in self._mine().items():
            if exited:
                with contextlib.suppress(OSError):
                    os.waitpid(pid, os.WNOHANG)

    def stop(self) -> tuple[int, bool]:
        """Kill and reap the run's remaining processes.

        Returns how many were still running outside the job's process group, which
        ``killpg`` cannot reach, and whether none were left at the end.
        """
        outside: set[int] = set()
        for _ in range(MAX_STOP_ROUNDS):
            fresh = self._mine()
            if not fresh:
                return len(outside), True
            for pid, (pgid, exited) in fresh.items():
                if pgid != self.group and not exited:
                    outside.add(pid)
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
            for pid in fresh:
                with contextlib.suppress(OSError):
                    os.waitpid(pid, 0)
        return len(outside), False


def _wait(proc: subprocess.Popen[bytes], timeout: float, adopter: _Adopter | None) -> int:
    """Wait for ``proc`` like ``proc.wait(timeout)``, reaping the run's ended helpers meanwhile."""
    if adopter is None:
        return proc.wait(timeout=timeout)
    deadline = time.monotonic() + timeout
    while True:
        left = deadline - time.monotonic()
        try:
            return proc.wait(timeout=max(0.0, min(0.5, left)))
        except subprocess.TimeoutExpired:
            if left <= 0.5:
                raise
            adopter.reap()


def _execute(
    cmd: list[str],
    cwd: Path,
    env: dict[str, str],
    out: Path,
    timeout: float,
    max_log_bytes: int,
    report: dict[str, Any] | None = None,
    *,
    timeout_grace_seconds: float = DEFAULT_TIMEOUT_GRACE_SECONDS,
) -> tuple[int, bool, bool, str | None, str | None]:
    """Run ``cmd`` with output captured to ``out``.

    Returns (exit code, timed out, truncated, log error, launch error). Each of ``stdout.txt``
    and ``stderr.txt`` keeps at most ``max_log_bytes`` bytes. The log error says why a log could
    not be written; the job still runs to its own end. The launch error says why the command
    could not be started at all, and is ``None`` when it started.

    On Linux, this process is a child subreaper while the job runs, so a process the job
    started in another session is handed to it when its parent exits, and is stopped with the
    job's own process group. If ``report`` is given, ``report["escaped"]`` counts those
    processes, ``report["unstopped"]`` says whether any could not be stopped, and
    ``report["unchecked"]`` says that Linux would not let this process adopt them. A process
    that was already a subreaper stays one. Other systems stop only the job's process group.
    ``report["held"]`` says that something still had the job's output open
    :data:`OUTPUT_DRAIN_SECONDS` after the job ended; the logs then end there.
    """
    if report is None:
        report = {}
    report.update(escaped=0, unstopped=False, unchecked=False, held=False)
    timed_out = False
    state: dict[str, Any] = {"truncated": False, "log_error": None}
    adopting = _subreaper_enter()
    # On Linux the flag should always be available; if it is not, the run cannot show that
    # nothing it started is still running, so it says so instead of passing.
    report["unchecked"] = sys.platform.startswith("linux") and not adopting
    adopter: _Adopter | None = None
    try:
        known = set(_children(os.getpid())) if adopting else set()
        mark = secrets.token_hex(16)
        if adopting:
            env = {**env, RUN_MARK_VARIABLE: mark}
        with _open_log(out / "stdout.txt") as so, _open_log(out / "stderr.txt") as se:
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    env=env,
                    start_new_session=(os.name == "posix"),
                )
            except OSError as exc:
                report["unchecked"] = False  # nothing ran, so nothing can be left running
                _write_log(se, f"reprojob: failed to execute {cmd[0]!r}: {exc}\n".encode(), state)
                code = NOT_FOUND_EXIT if isinstance(exc, FileNotFoundError) else CANNOT_START_EXIT
                return code, False, False, state["log_error"], launch_error_text(exc)
            assert proc.stdout is not None and proc.stderr is not None
            stop_reading = threading.Event()
            pumps = [
                threading.Thread(
                    target=_pump, args=(stream, dst, max_log_bytes, state, stop_reading), daemon=True
                )
                for stream, dst in ((proc.stdout, so), (proc.stderr, se))
            ]
            for t in pumps:
                t.start()
            if adopting:
                adopter = _Adopter(known, proc.pid, mark)
            stopped_leftovers = False
            try:
                code = _wait(proc, timeout, adopter)
                if adopter is not None:
                    # A helper that ended by itself is still a member of the group until reaped.
                    adopter.reap()
                if os.name == "posix":
                    # Stop processes the job left running so they cannot change
                    # the work tree while it is being snapshotted.
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError):
                        pass
                    else:
                        stopped_leftovers = True
            except subprocess.TimeoutExpired:
                _stop_timed_out(proc, timeout_grace_seconds, adopter.reap if adopter else None)
                timed_out, code = True, TIMEOUT_EXIT
            if adopter is not None:
                escaped, all_stopped = adopter.stop()
                report.update(escaped=escaped, unstopped=not all_stopped)
                stopped_leftovers = stopped_leftovers or escaped > 0
            # A process outside the job's group can keep a pipe open; do not wait on it forever.
            deadline = time.monotonic() + OUTPUT_DRAIN_SECONDS
            for t in pumps:
                t.join(timeout=max(0.0, deadline - time.monotonic()))
            report["held"] = any(t.is_alive() for t in pumps)
            stop_reading.set()
            for t, stream in zip(pumps, (proc.stdout, proc.stderr), strict=True):
                t.join(timeout=5)
                # Never close a stream that a thread still reads (Windows): that could block, or
                # hand the thread another file with the same number.
                if not t.is_alive():
                    stream.close()
            if stopped_leftovers:
                _write_log(se, b"reprojob: stopped processes the job left running\n", state)
            if state["truncated"]:
                note = f"reprojob: output cut at {max_log_bytes} bytes per stream\n"
                _write_log(se, note.encode(), state)
    finally:
        # Given back however the run ends; the flag goes off with the last run that uses it.
        if adopting:
            _subreaper_leave()
    return code, timed_out, state["truncated"], state["log_error"], None


def run(
    name: str,
    root: Path,
    out: Path,
    *,
    keep_work: bool = False,
    timeout_seconds: float | None = None,
    timeout_grace_seconds: float | None = None,
    config: ReprojobConfig | None = None,
    jobs_dir: Path | None = None,
    data_mode: str | None = None,
    max_log_bytes: int = MAX_LOG_BYTES,
    strict: bool = False,
) -> int:
    """Execute job ``name`` from ``root``, writing results and ``manifest.json`` to ``out``.

    ``timeout_seconds`` overrides ``timeout_minutes`` (intended for tests).
    ``timeout_grace_seconds`` overrides how long to wait after ``SIGTERM`` before sending
    ``SIGKILL`` on timeout (POSIX). ``stdout.txt`` and ``stderr.txt`` each keep at most
    ``max_log_bytes`` bytes. With ``strict``, a job that exited 0 ends with
    ``STRICT_LOCK_EXIT`` when no lock file is configured or the runtime differs from it; the
    job's own failure, a timeout and an error after the run keep their codes.
    """
    if timeout_seconds is not None and timeout_seconds < 0:
        raise JobError("timeout_seconds must be non-negative")
    cfg = config or load_config(root)
    directory = resolve_jobs_dir(root, cfg, jobs_dir)
    spec, raw = load_job(name, directory, config=cfg)
    raw_grace = (
        timeout_grace_seconds
        if timeout_grace_seconds is not None
        else spec.get("timeout_grace_seconds", cfg.timeout_grace_seconds)
    )
    try:
        effective_grace = validate_timeout_grace(raw_grace, "timeout_grace_seconds")
    except ConfigError as exc:
        raise JobError(str(exc)) from exc
    lock_cfg = resolve_lock_config(spec, cfg)
    if lock_cfg.file is not None:
        lock_pins(root, lock_cfg.file)

    if out.is_symlink() or (out.exists() and not out.is_dir()):
        raise JobError(f"output path {out} is not a directory")
    if out.exists() and any(out.iterdir()):
        raise JobError(f"output directory {out} is not empty")

    out_resolved = out.resolve()
    for rel in spec["paths"]:
        if out_resolved.is_relative_to((root / rel).resolve()):
            raise JobError(f"output directory {out} must not lie inside input path {rel!r}")
    data_dir = safe_relpath(cfg.data.dir, "data.dir")
    for branch in spec["data_branches"]:
        if out_resolved.is_relative_to((root / data_dir / branch).resolve()):
            raise JobError(
                f"output directory {out} must not lie inside data path '{data_dir}/{branch}'"
            )

    workdir_src = root / spec["workdir"]
    if workdir_src.is_symlink() or not workdir_src.is_dir():
        raise JobError(f"workdir {spec['workdir']!r} is not a directory under {root}")
    expected_stdout_bytes: bytes | None = None
    if "expect_stdout" in spec:
        exp_src = root / spec["expect_stdout"]
        if exp_src.is_symlink() or not exp_src.is_file():
            raise JobError(
                f"expect_stdout file {spec['expect_stdout']!r} does not exist under {root}"
            )
        expected_stdout_bytes = exp_src.read_bytes()

    pre_git_commit = git_commit(root)
    pre_inputs_dirty = git_dirty(root, spec["paths"])
    pre_git_error = (
        git_error(root) if pre_git_commit is None or pre_inputs_dirty is None else None
    )

    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise JobError(f"cannot create output directory {out}: {exc}") from exc

    work = out / "work"
    copy_inputs(root, spec["paths"], work)
    # The checkout can change between the Git checks above and the copy; check the copy.
    inputs_dirty = pre_inputs_dirty
    if inputs_dirty is False and pre_git_commit is not None and not is_bundle(root):
        if git_commit(root) != pre_git_commit:
            inputs_dirty = True
        else:
            match = inputs_match_commit(root, pre_git_commit, spec["paths"], work)
            inputs_dirty = None if match is None else not match
            if match is None and pre_git_error is None:
                pre_git_error = "git could not compare the copied inputs with the commit"
    before_dirs: set[str] = set()
    before = snapshot(work, directories=before_dirs)
    before_all = list_all_files(work)
    before_exec = _executable_files(work, before)
    effective_data_mode = data_mode or spec.get("data_mode") or cfg.data.mode
    data_guard = contextlib.ExitStack()
    if spec["data_branches"]:
        # Shared with other runs; `reprojob fetch` takes it exclusively before it swaps data.
        data_guard.enter_context(data_lock(root / data_dir, shared=True))
    try:
        data_commits, data_inputs = _mount_data_with_inventory(
            root,
            spec["data_branches"],
            work,
            data_dir=data_dir,
            mode=effective_data_mode,
        )
        work_cwd = work / spec["workdir"]
        if not work_cwd.is_dir():
            raise JobError(f"workdir {spec['workdir']!r} is not a directory")
        python = sys.executable
        cmd = [python if c == "{python}" else c for c in spec["command"]]
        env = job_environment(spec)
        started, t0 = utc_now(), time.monotonic()
        stop_report: dict[str, Any] = {}
        code, timed_out, truncated, log_error, launch_error = _execute(
            cmd,
            work_cwd,
            env,
            out,
            timeout_seconds if timeout_seconds is not None else spec["timeout_minutes"] * 60,
            max_log_bytes,
            report=stop_report,
            timeout_grace_seconds=effective_grace,
        )
        wall = round(time.monotonic() - t0, 3)
        # Popen reports a job killed by signal N as -N. Record 128 + N, the status a shell
        # reports, so the manifest, the CLI exit status and the Kaggle bootstrap agree.
        killed_by = -code if code < 0 else None
        if killed_by is not None:
            code = 128 + killed_by

        post_errors: list[str] = [] if log_error is None else [log_error]
        if stop_report.get("escaped"):
            post_errors.append(
                f"the job left {stop_report['escaped']} process(es) running outside its process "
                "group; they were stopped, so files they were writing may be incomplete"
            )
        if stop_report.get("unstopped"):
            post_errors.append("processes the job started could not all be stopped")
        if stop_report.get("held"):
            post_errors.append(
                "a process the job left running still had the job's output open "
                f"{OUTPUT_DRAIN_SECONDS:g} seconds after the job ended; it was not waited for, so "
                "the logs and the files it was writing may be incomplete"
            )
        if stop_report.get("unchecked"):
            post_errors.append(
                "could not check for processes the job left running in other sessions "
                "(prctl PR_SET_CHILD_SUBREAPER failed)"
            )
        if spec["data_branches"]:
            data_root = root / data_dir
            try:
                for branch in spec["data_branches"]:
                    verify_data_inventory(data_root, branch, data_commits[branch])
            except JobError as exc:
                post_errors.append(str(exc))
    finally:
        data_guard.close()

    manifest: dict[str, Any] = {
        "manifest_version": MANIFEST_VERSION,
        "job": name,
        "job_file_sha256": hashlib.sha256(raw).hexdigest(),
        "job_spec": spec,
        "command": cmd,
        "git_commit": pre_git_commit,
        "git_error": pre_git_error,
        "inputs_dirty": inputs_dirty,
        "data_branches": data_commits,
        "data_inputs": data_inputs,
        "data_mode": effective_data_mode if spec["data_branches"] else None,
        "started_utc": started,
        "finished_utc": utc_now(),
        "wall_seconds": wall,
        "exit_code": code,
        "signal": killed_by,
        "timed_out": timed_out,
        "launch_error": launch_error,
        "output_truncated": truncated,
        "strict": strict,
        "strict_lock_problems": None,
    }
    results: list[dict[str, Any]] = []
    result_symlinks: list[dict[str, str]] = []
    exact_ok = True
    strict_failed = False
    try:
        mounted_paths = {f"{data_dir}/{branch}" for branch in spec["data_branches"]}
        after_dirs: set[str] = set()
        after = snapshot(work, skip_paths=mounted_paths, directories=after_dirs)
        after_exec = _executable_files(work, after)
        excluded = 0
        skipped_new: list[str] = []
        for rel, digest in sorted(after.items()):
            mode_changed = rel in before and (rel in before_exec) != (rel in after_exec)
            if before.get(rel) == digest and not mode_changed:
                continue
            if any(fnmatch.fnmatch(rel, g) for g in spec["results_exclude"]):
                excluded += 1
                continue
            if digest.startswith(SYMLINK_PREFIX):
                # Never follow a link the job made: record where it points instead.
                result_symlinks.append(
                    {
                        "path": rel,
                        "target": digest[len(SYMLINK_PREFIX) :],
                        "status": "changed" if rel in before else "new",
                    }
                )
                continue
            dst = out / "results" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(work / rel, dst)
            copied = sha256_file(dst)
            if copied != digest:
                # The recorded digest always describes the copied bytes.
                post_errors.append(f"result {rel!r} changed while it was being recorded")
                digest = copied
            results.append(
                {
                    "path": rel,
                    "sha256": digest,
                    "bytes": dst.stat().st_size,
                    "status": "changed" if rel in before else "new",
                }
            )
        removed = sorted((before.keys() - after.keys()) | (before_dirs - after_dirs - after.keys()))
        # Files the job wrote into cache directories (SKIP_DIRS): the snapshot prunes
        # those folders, so list them instead of leaving them out silently.
        # Known limit: a job that OVERWRITES a pre-existing file under a SKIP_DIRS
        # folder is not detected here (the baseline records paths, not content);
        # only new paths are reported in results_skipped.
        skipped_new = [
            rel
            for rel in skipped_new_files(work, before_all)
            if not any(rel == m or rel.startswith(m + "/") for m in mounted_paths)
        ]
        # Mounting creates parent directories that are not job outputs.
        mount_parents = {p.as_posix() for path in mounted_paths for p in Path(path).parents}
        result_dirs = sorted(
            rel
            for rel in after_dirs - before_dirs - mount_parents
            if not any(fnmatch.fnmatch(rel, g) for g in spec["results_exclude"])
        )
        env_info = environment(
            root,
            job_interpreter(spec["command"]),
            lock_cfg,
            env=env,
            cwd=work_cwd,
            options=interpreter_options(spec["command"]),
        )
        # Variables that change which code a job imports or how it hashes: recorded so a
        # rerun can tell whether it used the same setting (None means it was not set).
        env_info["job_python_env"] = {name: env.get(name) for name in JOB_PYTHON_ENV_RECORDED}
        enforce = env_info["matches_lock"] is not False
        stdout_ok: bool | None = None
        stdout_line_endings_differ = False
        if expected_stdout_bytes is not None:
            stdout_ok = False
            if not truncated and log_error is None:
                stdout_bytes = (out / "stdout.txt").read_bytes()
                stdout_ok = stdout_bytes == expected_stdout_bytes
                if not stdout_ok:
                    stdout_line_endings_differ = stdout_bytes.replace(
                        b"\r\n", b"\n"
                    ) == expected_stdout_bytes.replace(b"\r\n", b"\n")
                del stdout_bytes
        sums = {}
        for rel, h in sorted(spec["expect_sha256"].items()):
            got = after.get(rel)
            if got is None and any(rel.startswith(p + "/") for p in mounted_paths):
                # Mounted data is left out of the snapshot; hash the expected file itself.
                candidate = work / rel
                if candidate.is_file():
                    got = sha256_file(candidate)
            sums[rel] = {"expected": h, "got": got, "ok": got == h}
        exact_ok = stdout_ok is not False and all(c["ok"] for c in sums.values())
        job_exited_zero = code == 0 and not timed_out
        if code == 0 and enforce and not exact_ok:
            code = MISMATCH_EXIT
        problems = strict_lock_problems(env_info, lock_cfg, spec["command"]) if strict else None
        if problems and job_exited_zero:
            code = STRICT_LOCK_EXIT
            strict_failed = True
        manifest.update(
            {
                "exit_code": code,
                "environment": env_info,
                "inputs": {
                    "files": len(before),
                    "directories": sorted(before_dirs),
                    "sha256_of_listing": hashlib.sha256(
                        json.dumps(before, sort_keys=True).encode()
                    ).hexdigest(),
                    "digests": before,
                },
                "results": results,
                "result_symlinks": result_symlinks,
                "result_directories": result_dirs,
                "results_excluded": excluded,
                "results_skipped": skipped_new,
                "stdout_matches_expected": stdout_ok,
                "expected_sha256": sums,
                "expected_sha256_all_ok": all(c["ok"] for c in sums.values()) if sums else None,
                "exact_checks_enforced": enforce,
                "strict_lock_problems": problems,
                "removed_inputs": removed,
                "stdout_sha256": sha256_file(out / "stdout.txt"),
                "stderr_sha256": sha256_file(out / "stderr.txt"),
            }
        )
    except OSError as exc:
        post_errors.append(f"recording the results failed: {exc}")
    finally:
        if not keep_work:
            with contextlib.suppress(OSError):
                _rmtree_force(work)
    post_error = "; ".join(post_errors) or None
    manifest["post_run_error"] = post_error
    manifest_path = out / "manifest.json"
    # Atomic write, like the data inventory: a crash or a full disk during the write
    # leaves the previous manifest (or none), never a truncated half of a new one.
    # The temporary file is created with open(..., "x"), so it gets the mode a plain
    # open() gives (0666 with the process umask); fsync makes the bytes durable
    # before the rename.
    tmp_path = manifest_path.parent / f".{manifest_path.stem}-{secrets.token_hex(8)}"
    try:
        with open(tmp_path, "x", encoding="utf-8") as fh:
            fh.write(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, manifest_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise
    if post_error is not None:
        raise JobError(f"{post_error} (job exit {code}; manifest kept at {manifest_path})")
    if launch_error is not None:
        note = f" (the command could not be started: {launch_error})"
    elif timed_out:
        note = " (timed out)"
    elif strict_failed:
        note = f" (strict lock check failed: {', '.join(manifest['strict_lock_problems'])})"
    elif code == MISMATCH_EXIT:
        note = " (output differs from expect_stdout or expect_sha256)"
        if stdout_line_endings_differ and all(check["ok"] for check in sums.values()):
            note = " (stdout differs from expect_stdout only in CRLF/LF line endings)"
    elif exact_ok:
        note = ""
    else:
        note = " (exact checks differ; not enforced outside the configured lock)"
    print(
        f"job {name}: exit {code}{note}, {wall:.1f} s, "
        f"{len(results)} result files, manifest {out / 'manifest.json'}"
    )
    if result_symlinks:
        print(
            f"job {name}: {len(result_symlinks)} symlinks left in the work tree were recorded "
            "in result_symlinks and not copied"
        )
    return code


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for running or listing compute jobs."""
    ap = argparse.ArgumentParser(
        prog="reprojob run",
        description="Run a named compute job in an isolated working copy.",
    )
    ap.add_argument("job", nargs="?", help="job name (<jobs_dir>/<job>.json)")
    ap.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="repository or bundle root (default: current directory)",
    )
    ap.add_argument("--jobs-dir", type=Path, help="override jobs directory")
    ap.add_argument("--config", type=Path, help="path to reprojob config file")
    ap.add_argument(
        "--out",
        type=Path,
        help="output directory (default: <root>/out/compute/<job>-<utc>-<id>)",
    )
    ap.add_argument(
        "--keep-work",
        action="store_true",
        help="keep the job's working copy under <out>/work",
    )
    ap.add_argument(
        "--data-mode",
        choices=VALID_DATA_MODES,
        help="how to expose fetched data branches (default from config: symlink)",
    )
    ap.add_argument(
        "--timeout-grace-seconds",
        type=float,
        help="seconds to wait after SIGTERM before sending SIGKILL on timeout (POSIX)",
    )
    ap.add_argument(
        "--strict",
        action="store_true",
        help=f"exit {STRICT_LOCK_EXIT} when the job exited 0 but no lock file is configured, or the "
        "Python, its implementation or a locked package version differs from the lock",
    )
    ap.add_argument("--list", action="store_true", help="list available jobs and exit")
    args = ap.parse_args(argv)

    root = args.root.resolve()
    try:
        cfg = load_config(root, args.config)
        if args.list:
            for name, spec in list_jobs(root, config=cfg, jobs_dir=args.jobs_dir):
                print(f"{name:24} {spec['timeout_minutes']:>4} min  {spec['description']}")
            return 0
        if not args.job:
            ap.error("a job name is needed (or --list)")
        created_default_out = False
        if args.out is not None:
            out = args.out.resolve()
        else:
            directory = resolve_jobs_dir(root, cfg, args.jobs_dir)
            spec, _ = load_job(args.job, directory, config=cfg)
            default_parent = (root / "out" / "compute").resolve()
            for rel in spec["paths"]:
                if default_parent.is_relative_to((root / rel).resolve()):
                    raise JobError(
                        f"default output directory {default_parent} lies inside input path {rel!r}; "
                        "pass --out outside inputs"
                    )
            out = _default_out_dir(root, args.job)
            created_default_out = True
        try:
            return run(
                args.job,
                root,
                out,
                keep_work=args.keep_work,
                timeout_grace_seconds=args.timeout_grace_seconds,
                config=cfg,
                jobs_dir=args.jobs_dir,
                data_mode=args.data_mode,
                strict=args.strict,
            )
        except JobError:
            if created_default_out and out.exists() and not any(out.iterdir()):
                with contextlib.suppress(OSError):
                    out.rmdir()
            raise
    except (JobError, ConfigError) as exc:
        print(f"reprojob run: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
