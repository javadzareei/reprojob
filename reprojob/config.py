"""Configuration loading and validation for reprojob.

Configuration is resolved in the following order when ``config_path`` is not given:

1. ``BUNDLE_INFO.json`` embedded ``config`` block (only inside an extracted Kaggle bundle).
2. The file named by the ``REPROJOB_CONFIG`` environment variable (if set).
3. ``<root>/reprojob.toml``
4. ``<root>/reprojob.json``
5. ``[tool.reprojob]`` inside ``<root>/pyproject.toml``
6. Built-in defaults (no configuration file required).
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # pragma: no cover - Python 3.10 fallback inside Kaggle images
    tomllib = None  # type: ignore[assignment]

BUNDLE_INFO = "BUNDLE_INFO.json"
DEFAULT_JOBS_DIR = "jobs"
DEFAULT_TIMEOUT_GRACE_SECONDS = 5.0
DEFAULT_DATA_DIR = "data-in"
DEFAULT_REF_PREFIX = "refs/reprojob-data"
DEFAULT_DATA_MODE = "symlink"
VALID_DATA_MODES = ("symlink", "hardlink", "copy")
DEFAULT_SLUG_PREFIX = "reprojob"
DEFAULT_RESULT_DIR = "reprojob-result"
DEFAULT_MAX_BUNDLE_BYTES = 4_000_000
DEFAULT_REQUIRED_FILES: tuple[str, ...] = ("README.md", "LICENSE")
DEFAULT_META_FILES: tuple[str, ...] = (
    "SHA256SUMS",
    "README.md",
    "LICENSE",
    "manifest.json",
    "provenance.json",
    "publish-metadata.json",
)


class ConfigError(ValueError):
    """Raised when a reprojob configuration file is missing or malformed."""


def validate_relpath(value: object, what: str) -> str:
    """Validate and normalize a repository-relative POSIX path.

    Rejects empty strings, ``"."``, absolute paths, ``"~"``, backslashes, ``".."``,
    and ``".git"`` path components, raising :class:`ConfigError`.
    """
    if not isinstance(value, str) or not value or value.startswith(("/", "~")) or "\\" in value:
        raise ConfigError(f"{what}: {value!r} is not a relative path")
    path = Path(value)
    if path.is_absolute():
        raise ConfigError(f"{what}: {value!r} is not a relative path")
    parts = path.parts
    norm = path.as_posix()
    if not parts or norm == ".":
        raise ConfigError(f"{what}: {value!r} must name a path inside the repository, not '.'")
    if ".." in parts or any(part == ".git" for part in parts):
        raise ConfigError(f"{what}: {value!r} leaves the repository or names git metadata")
    return norm


@dataclass(frozen=True)
class LockConfig:
    """Environment lockfile settings used to decide whether exact checks are enforced."""

    file: str | None = None
    python_prefix: str | None = None
    implementation: str = "CPython"
    packages: tuple[str, ...] = ()


@dataclass(frozen=True)
class DataConfig:
    """Settings for read-only Git data branches or refs mounted into job workspaces."""

    dir: str = DEFAULT_DATA_DIR
    ref_prefix: str = DEFAULT_REF_PREFIX
    remote: str = "origin"
    mode: str = DEFAULT_DATA_MODE
    allowed_branches: tuple[str, ...] = ()
    refs: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class KaggleConfig:
    """Default Kaggle kernel build and collection settings."""

    slug_prefix: str = DEFAULT_SLUG_PREFIX
    result_dir: str = DEFAULT_RESULT_DIR
    max_bundle_bytes: int = DEFAULT_MAX_BUNDLE_BYTES
    enable_gpu: bool = False
    enable_tpu: bool = False
    enable_internet: bool = False


@dataclass(frozen=True)
class PublishConfig:
    """Settings for SHA256SUMS verification and private dataset publishing."""

    datasets: dict[str, str] = field(default_factory=dict)
    required_files: tuple[str, ...] = DEFAULT_REQUIRED_FILES
    meta_files: tuple[str, ...] = DEFAULT_META_FILES
    meta_dirs: tuple[str, ...] = ()
    sidecar_suffix: str | None = None
    hf_namespace: str = ""
    source: str = ""


@dataclass(frozen=True)
class ReprojobConfig:
    """Top-level reprojob project configuration."""

    jobs_dir: str = DEFAULT_JOBS_DIR
    timeout_grace_seconds: float = DEFAULT_TIMEOUT_GRACE_SECONDS
    lock: LockConfig = field(default_factory=LockConfig)
    data: DataConfig = field(default_factory=DataConfig)
    kaggle: KaggleConfig = field(default_factory=KaggleConfig)
    publish: PublishConfig = field(default_factory=PublishConfig)


def _as_str_tuple(value: Any, what: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) and v for v in value):
        raise ConfigError(f"{what} must be a list of non-empty strings")
    return tuple(value)


def _as_str_dict(value: Any, what: str) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and k and isinstance(v, str) and v for k, v in value.items()
    ):
        raise ConfigError(f"{what} must map non-empty strings to non-empty strings")
    return dict(value)


_DATA_REF = re.compile(r"^refs/[A-Za-z0-9._/-]{1,200}$")


def _validate_data_ref(ref: str, what: str) -> str:
    """Accept only a full Git ref name under ``refs/`` that is safe to put in a refspec."""
    parts = ref.split("/")
    if (
        not _DATA_REF.fullmatch(ref)
        or ".." in ref
        or any(not p or p.startswith(".") or p.endswith(".lock") for p in parts)
        or ref.endswith(".")
    ):
        raise ConfigError(f"{what}: invalid Git ref {ref!r} (use a full ref such as refs/tags/v1)")
    return ref


def _as_bool(value: Any, what: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{what} must be a boolean")
    return value


def validate_timeout_grace(value: object, what: str) -> float:
    """Validate a timeout grace period in seconds (0 to 3600)."""
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or not 0 <= value <= 3600
        or not math.isfinite(value)
    ):
        raise ConfigError(f"{what} must be a number between 0 and 3600")
    return float(value)


def _check_unknown(mapping: dict[str, Any], known: set[str], section: str) -> None:
    unknown = set(mapping) - known
    if unknown:
        raise ConfigError(f"{section}: unknown configuration keys {sorted(unknown)}")


def lock_config_from_dict(raw: dict[str, Any], base: LockConfig | None = None) -> LockConfig:
    """Build a :class:`LockConfig` from a dictionary, optionally overriding ``base``."""
    if not isinstance(raw, dict):
        raise ConfigError("lock section must be a table/object")
    _check_unknown(raw, {"file", "python_prefix", "implementation", "packages"}, "lock")
    base = base or LockConfig()
    lock_file = raw.get("file", base.file)
    if lock_file is not None:
        lock_file = validate_relpath(lock_file, "lock.file")
    python_prefix = raw.get("python_prefix", base.python_prefix)
    if python_prefix is not None and (not isinstance(python_prefix, str) or not python_prefix):
        raise ConfigError("lock.python_prefix must be a non-empty string or null")
    implementation = raw.get("implementation", base.implementation)
    if not isinstance(implementation, str) or not implementation:
        raise ConfigError("lock.implementation must be a non-empty string")
    packages = (
        _as_str_tuple(raw["packages"], "lock.packages") if "packages" in raw else base.packages
    )
    if packages and lock_file is None:
        raise ConfigError("lock.packages needs lock.file: package versions are read from the lockfile")
    return LockConfig(
        file=lock_file,
        python_prefix=python_prefix,
        implementation=implementation,
        packages=packages,
    )


def config_from_dict(raw: dict[str, Any]) -> ReprojobConfig:
    """Parse and validate a :class:`ReprojobConfig` from a plain dictionary."""
    if not isinstance(raw, dict):
        raise ConfigError("configuration root must be a table/object")
    _check_unknown(
        raw,
        {"jobs_dir", "timeout_grace_seconds", "lock", "data", "kaggle", "publish"},
        "reprojob",
    )

    jobs_dir = validate_relpath(raw.get("jobs_dir", DEFAULT_JOBS_DIR), "jobs_dir")
    timeout_grace_seconds = (
        validate_timeout_grace(raw["timeout_grace_seconds"], "timeout_grace_seconds")
        if "timeout_grace_seconds" in raw
        else DEFAULT_TIMEOUT_GRACE_SECONDS
    )

    lock_cfg = lock_config_from_dict(raw["lock"]) if "lock" in raw else LockConfig()

    data_raw = raw.get("data", {})
    if not isinstance(data_raw, dict):
        raise ConfigError("data section must be a table/object")
    _check_unknown(
        data_raw,
        {"dir", "ref_prefix", "remote", "mode", "allowed_branches", "refs"},
        "data",
    )
    data_dir = validate_relpath(data_raw.get("dir", DEFAULT_DATA_DIR), "data.dir")
    ref_prefix = data_raw.get("ref_prefix", DEFAULT_REF_PREFIX)
    if not isinstance(ref_prefix, str) or not ref_prefix.startswith("refs/"):
        raise ConfigError("data.ref_prefix must start with 'refs/'")
    remote = data_raw.get("remote", "origin")
    if not isinstance(remote, str) or not remote.strip() or remote.startswith("-"):
        raise ConfigError("data.remote must be a non-empty string not starting with '-'")
    mode = data_raw.get("mode", DEFAULT_DATA_MODE)
    if mode not in VALID_DATA_MODES:
        raise ConfigError(f"data.mode must be one of {VALID_DATA_MODES}")
    allowed_branches = _as_str_tuple(
        data_raw.get("allowed_branches", ()), "data.allowed_branches"
    )
    refs = {
        name: _validate_data_ref(ref, f"data.refs.{name}")
        for name, ref in _as_str_dict(data_raw.get("refs", {}), "data.refs").items()
    }
    data_cfg = DataConfig(
        dir=data_dir,
        ref_prefix=ref_prefix,
        remote=remote,
        mode=mode,
        allowed_branches=allowed_branches,
        refs=refs,
    )

    kaggle_raw = raw.get("kaggle", {})
    if not isinstance(kaggle_raw, dict):
        raise ConfigError("kaggle section must be a table/object")
    _check_unknown(
        kaggle_raw,
        {
            "slug_prefix",
            "result_dir",
            "max_bundle_bytes",
            "enable_gpu",
            "enable_tpu",
            "enable_internet",
        },
        "kaggle",
    )
    slug_prefix = kaggle_raw.get("slug_prefix", DEFAULT_SLUG_PREFIX)
    if not isinstance(slug_prefix, str) or not slug_prefix:
        raise ConfigError("kaggle.slug_prefix must be a non-empty string")
    result_dir = kaggle_raw.get("result_dir", DEFAULT_RESULT_DIR)
    if not isinstance(result_dir, str) or not result_dir:
        raise ConfigError("kaggle.result_dir must be a non-empty string")
    max_bundle_bytes = kaggle_raw.get("max_bundle_bytes", DEFAULT_MAX_BUNDLE_BYTES)
    if (
        not isinstance(max_bundle_bytes, int)
        or isinstance(max_bundle_bytes, bool)
        or max_bundle_bytes <= 0
    ):
        raise ConfigError("kaggle.max_bundle_bytes must be a positive integer")
    kaggle_cfg = KaggleConfig(
        slug_prefix=slug_prefix,
        result_dir=result_dir,
        max_bundle_bytes=max_bundle_bytes,
        enable_gpu=_as_bool(kaggle_raw.get("enable_gpu", False), "kaggle.enable_gpu"),
        enable_tpu=_as_bool(kaggle_raw.get("enable_tpu", False), "kaggle.enable_tpu"),
        enable_internet=_as_bool(
            kaggle_raw.get("enable_internet", False), "kaggle.enable_internet"
        ),
    )

    pub_raw = raw.get("publish", {})
    if not isinstance(pub_raw, dict):
        raise ConfigError("publish section must be a table/object")
    _check_unknown(
        pub_raw,
        {
            "datasets",
            "required_files",
            "meta_files",
            "meta_dirs",
            "sidecar_suffix",
            "hf_namespace",
            "source",
        },
        "publish",
    )
    required_files = (
        _as_str_tuple(pub_raw["required_files"], "publish.required_files")
        if "required_files" in pub_raw
        else DEFAULT_REQUIRED_FILES
    )
    for item in required_files:
        validate_relpath(item, "publish.required_files")
    meta_files = (
        _as_str_tuple(pub_raw["meta_files"], "publish.meta_files")
        if "meta_files" in pub_raw
        else DEFAULT_META_FILES
    )
    for item in meta_files:
        validate_relpath(item, "publish.meta_files")
    meta_dirs = _as_str_tuple(pub_raw.get("meta_dirs", ()), "publish.meta_dirs")
    for item in meta_dirs:
        validate_relpath(item, "publish.meta_dirs")
    sidecar_suffix = pub_raw.get("sidecar_suffix")
    if sidecar_suffix is not None and (not isinstance(sidecar_suffix, str) or not sidecar_suffix):
        raise ConfigError("publish.sidecar_suffix must be a non-empty string or null")
    hf_namespace = pub_raw.get("hf_namespace", "")
    if not isinstance(hf_namespace, str):
        raise ConfigError("publish.hf_namespace must be a string")
    source = pub_raw.get("source", "")
    if not isinstance(source, str):
        raise ConfigError("publish.source must be a string")
    pub_cfg = PublishConfig(
        datasets=_as_str_dict(pub_raw.get("datasets", {}), "publish.datasets"),
        required_files=required_files,
        meta_files=meta_files,
        meta_dirs=meta_dirs,
        sidecar_suffix=sidecar_suffix,
        hf_namespace=hf_namespace,
        source=source,
    )

    return ReprojobConfig(
        jobs_dir=jobs_dir,
        timeout_grace_seconds=timeout_grace_seconds,
        lock=lock_cfg,
        data=data_cfg,
        kaggle=kaggle_cfg,
        publish=pub_cfg,
    )


def config_to_dict(config: ReprojobConfig) -> dict[str, Any]:
    """Serialize a :class:`ReprojobConfig` to a JSON-compatible dictionary."""
    raw = asdict(config)
    raw["lock"]["packages"] = list(config.lock.packages)
    raw["data"]["allowed_branches"] = list(config.data.allowed_branches)
    raw["publish"]["required_files"] = list(config.publish.required_files)
    raw["publish"]["meta_files"] = list(config.publish.meta_files)
    raw["publish"]["meta_dirs"] = list(config.publish.meta_dirs)
    return raw


def _read_text_no_follow(path: Path) -> str:
    """Read ``path`` as UTF-8 text, refusing a symlink at the last path component."""
    if path.is_symlink():
        raise ConfigError(
            f"{path} is a symlink; reprojob does not follow symlinks for configuration it "
            "finds by itself (pass the file with --config to use it)"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    with os.fdopen(fd, "rb") as fh:
        if not stat.S_ISREG(os.fstat(fh.fileno()).st_mode):
            raise ConfigError(f"{path} is not a regular file")
        try:
            return fh.read().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"{path}: {exc}") from exc


def _read_config_file(path: Path, *, follow_symlinks: bool = True) -> dict[str, Any]:
    if not follow_symlinks:
        text = _read_text_no_follow(path)
    elif not path.is_file():
        raise ConfigError(f"configuration file does not exist: {path}")
    else:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ConfigError(f"{path}: {exc}") from exc
    suffix = path.suffix.lower()
    if suffix == ".json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{path}: {exc}") from exc
        if not isinstance(data, dict):
            raise ConfigError(f"{path}: JSON root must be an object")
        return data
    if suffix == ".toml":
        if tomllib is None:
            raise ConfigError(f"{path}: tomllib is unavailable on this Python version; use JSON")
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"{path}: {exc}") from exc
        if path.name == "pyproject.toml":
            tool = data.get("tool", {})
            section = tool.get("reprojob", {}) if isinstance(tool, dict) else {}
            if not isinstance(section, dict):
                raise ConfigError(f"{path}: [tool.reprojob] must be a table")
            return section
        return data
    raise ConfigError(f"{path}: unsupported configuration format (expected .toml or .json)")


def discover_config_file(root: Path) -> Path | None:
    """Return the default configuration file under ``root``, if one exists."""
    for name in ("reprojob.toml", "reprojob.json", "pyproject.toml"):
        candidate = root / name
        if candidate.is_symlink():
            if name == "pyproject.toml":
                # Not read through a link; it may not even hold a [tool.reprojob] table.
                continue
            # Returned so that loading it reports the symlink instead of skipping it quietly.
            return candidate
        if candidate.is_file():
            if name == "pyproject.toml" and tomllib is not None:
                try:
                    data = tomllib.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
                    return candidate
                tool = data.get("tool")
                if not isinstance(tool, dict) or "reprojob" not in tool:
                    continue
            return candidate
    return None


def is_bundle(root: Path) -> bool:
    """Return whether ``root`` is an extracted Kaggle bundle rather than a Git checkout."""
    info = root / BUNDLE_INFO
    return (info.is_symlink() or info.is_file()) and not (root / ".git").exists()


def load_config(root: Path, config_path: Path | None = None) -> ReprojobConfig:
    """Load :class:`ReprojobConfig` for ``root`` from an explicit file, env var, or defaults.

    A ``BUNDLE_INFO.json`` left in a Git checkout is ignored; see :func:`is_bundle`.
    """
    if config_path is not None:
        return config_from_dict(_read_config_file(config_path))

    if is_bundle(root):
        bundle_info = root / BUNDLE_INFO
        try:
            info = json.loads(_read_text_no_follow(bundle_info))
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{bundle_info}: {exc}") from exc
        if isinstance(info, dict) and isinstance(info.get("config"), dict):
            return config_from_dict(info["config"])

    env_path = os.environ.get("REPROJOB_CONFIG")
    if env_path:
        return config_from_dict(_read_config_file(Path(env_path)))

    discovered = discover_config_file(root)
    if discovered is not None:
        return config_from_dict(_read_config_file(discovered, follow_symlinks=False))

    return ReprojobConfig()
