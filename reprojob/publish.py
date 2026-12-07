"""Verify SHA256SUMS + required licence/terms files and publish private datasets.

Supports:
- ``verify``: checks every entry in ``SHA256SUMS`` (accepting ``./`` relative prefixes),
  ensures required licence/terms files exist, refuses symlinks and unlisted data files,
  and optionally verifies companion checksum sidecar files.
- ``hf``: zero-secret GitHub Actions OIDC to Hugging Face Trusted Publisher token exchange
  (falling back to ``REPROJOB_HF_TOKEN`` / ``HF_TOKEN``) and private-only dataset uploads
  staged in a temporary directory so the input folder is never mutated.
- ``kaggle``: private-only Kaggle dataset uploads using paginated listing so existing
  datasets (including public ones) beyond page 1 are never missed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Collection, Sequence
from pathlib import Path
from typing import Any

from reprojob import __version__
from reprojob.config import (
    DEFAULT_META_FILES,
    DEFAULT_REQUIRED_FILES,
    ConfigError,
    PublishConfig,
    load_config,
)
from reprojob.run import JobError, safe_relpath, sha256_file

HF_HUB = "https://huggingface.co"
TRUSTED = "trusted publisher"
USER_AGENT = f"reprojob/{__version__}"
PUBLISH_RECORD_FILE = "publish-metadata.json"

SUM_LINE = re.compile(r"^([0-9a-f]{64}) [ *](\S.*)$")
_SIDECAR_LINE = re.compile(r"^([0-9a-f]{64})(?: [ *]| )(\S.*)$")
SHA_40 = re.compile(r"^[0-9a-f]{40}$")
DATASET_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


class PublishError(Exception):
    """Raised when dataset verification fails or a publish target is refused."""


class PublishUsageError(PublishError):
    """Raised when publish CLI arguments or configured paths are invalid (exit 2)."""


def tree(root: Path) -> list[str]:
    """Return every regular file under ``root`` as a POSIX path relative to it, skipping ``.git``.

    Raises :class:`PublishError` if any symlink is encountered.
    """
    out: list[str] = []
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if rel == ".git" or rel.startswith(".git/"):
            continue
        if p.is_symlink():
            raise PublishError(f"symlink in dataset directory: {rel}")
        if p.is_file():
            out.append(rel)
    return out


def verify(
    root: Path,
    *,
    required_files: Sequence[str] | None = None,
    meta_files: Collection[str] | None = None,
    meta_dirs: Sequence[str] | None = None,
    sidecar_suffix: str | None = None,
    config: PublishConfig | None = None,
) -> dict[str, Any]:
    """Verify ``SHA256SUMS``, required licence/terms files, and completeness of ``root``.

    Accepts standard ``./`` relative prefixes in ``SHA256SUMS`` (e.g. from
    ``sha256sum ./data.csv``) and normalizes paths before checking duplicates and presence.
    Raises :class:`PublishError` enumerating every problem found.
    """
    cfg = config or PublishConfig()
    raw_req = (
        tuple(required_files)
        if required_files is not None
        else (cfg.required_files if config is not None else DEFAULT_REQUIRED_FILES)
    )
    raw_meta = (
        meta_files
        if meta_files is not None
        else (cfg.meta_files if config is not None else DEFAULT_META_FILES)
    )
    raw_meta_dirs = meta_dirs if meta_dirs is not None else cfg.meta_dirs
    try:
        req_files = tuple(safe_relpath(f, "required_files") for f in raw_req)
        allowed_meta = {safe_relpath(f, "meta_files") for f in raw_meta}
        allowed_meta_dirs = tuple(
            f"{safe_relpath(d, 'meta_dirs')}/" for d in raw_meta_dirs
        )
    except JobError as exc:
        raise PublishUsageError(str(exc)) from exc

    if not root.is_dir():
        raise PublishError(f"{root} is not a directory")
    sums = root / "SHA256SUMS"
    if not sums.is_file():
        raise PublishError("no SHA256SUMS at the top of the dataset directory")

    allowed_meta.update(req_files)
    allowed_meta.add("SHA256SUMS")
    allowed_meta.add(PUBLISH_RECORD_FILE)
    eff_sidecar = sidecar_suffix if sidecar_suffix is not None else cfg.sidecar_suffix

    missing_required = [
        f for f in req_files if (root / f).is_symlink() or not (root / f).is_file()
    ]
    if missing_required:
        raise PublishError(f"required files are missing: {', '.join(missing_required)}")

    try:
        sums_text = sums.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise PublishError(f"cannot read SHA256SUMS: {exc}") from exc

    listed: dict[str, str] = {}
    problems: list[str] = []
    for lineno, line in enumerate(sums_text.splitlines(), 1):
        if not line.strip():
            continue
        m = SUM_LINE.match(line)
        if not m:
            problems.append(f"SHA256SUMS:{lineno}: not '<sha256>  <path>'")
            continue
        digest, raw_rel = m.group(1), m.group(2)
        if (
            raw_rel.startswith("/")
            or "\\" in raw_rel
            or ".." in Path(raw_rel).parts
        ):
            problems.append(f"SHA256SUMS:{lineno}: bad or repeated path {raw_rel!r}")
            continue
        rel = Path(raw_rel).as_posix()
        if not rel or rel == "." or rel in listed:
            problems.append(f"SHA256SUMS:{lineno}: bad or repeated path {raw_rel!r}")
            continue
        listed[rel] = digest

    files = tree(root)
    present = set(files)
    for rel, digest in listed.items():
        if rel not in present:
            problems.append(f"listed but missing: {rel}")
        elif sha256_file(root / rel) != digest:
            problems.append(f"SHA-256 differs: {rel}")

    sidecar_count = 0
    for rel in files:
        is_sidecar = (
            bool(eff_sidecar)
            and rel.endswith(eff_sidecar)
            and rel[: -len(eff_sidecar)] in listed
        )
        if is_sidecar:
            assert eff_sidecar is not None
            target = rel[: -len(eff_sidecar)]
            try:
                side_text = (root / rel).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                side_text = ""
            side_lines = [ln for ln in side_text.splitlines() if ln.strip()]
            matched = False
            if len(side_lines) == 1:
                m_side = _SIDECAR_LINE.match(side_lines[0].rstrip("\r"))
                if m_side and m_side.group(1) == listed[target]:
                    side_name = m_side.group(2)
                    if side_name.startswith("./"):
                        side_name = side_name[2:]
                    matched = side_name in (Path(target).name, target)
            if not matched:
                problems.append(f"{rel} disagrees with SHA256SUMS")
            sidecar_count += 1
        if rel in listed or rel in allowed_meta or rel.startswith(allowed_meta_dirs) or is_sidecar:
            continue
        problems.append(f"data file not in SHA256SUMS: {rel}")

    if problems:
        raise PublishError("verification failed:\n  " + "\n  ".join(problems))
    return {
        "files": len(files),
        "listed": len(listed),
        "sidecar_checksums": sidecar_count,
        "bytes": sum((root / f).stat().st_size for f in files),
        "sha256sums_sha256": sha256_file(sums),
    }


def resolve_dataset_name(
    dataset: str | None,
    branch: str | None,
    config: PublishConfig,
) -> str:
    """Resolve the target dataset name from an explicit value or ``config.datasets``."""
    if dataset:
        if not DATASET_NAME.fullmatch(dataset):
            raise PublishUsageError(f"invalid dataset name {dataset!r}")
        return dataset
    if branch and branch in config.datasets:
        resolved = config.datasets[branch]
        if not DATASET_NAME.fullmatch(resolved):
            raise PublishUsageError(f"invalid dataset name {resolved!r} for branch {branch!r}")
        return resolved
    if branch:
        known = ", ".join(sorted(config.datasets)) or "(none configured)"
        raise PublishUsageError(
            f"branch {branch!r} is not mapped to a dataset in config (known: {known}); "
            "pass --dataset NAME or configure [publish.datasets]"
        )
    raise PublishUsageError("specify --dataset NAME or a configured --branch")


def _validate_publish_args(root: Path, dataset: str, commit: str) -> None:
    if not DATASET_NAME.fullmatch(dataset):
        raise PublishUsageError(f"invalid dataset name {dataset!r}")
    if not SHA_40.fullmatch(commit):
        raise PublishUsageError(f"commit {commit!r} is not a full 40-hex SHA")
    if not root.is_dir():
        raise PublishError(f"{root} is not a directory")


def _stage_folder(
    root: Path,
    staging_dir: Path,
    *,
    exclude: Collection[str] = (),
) -> None:
    """Stage regular files from ``root`` into ``staging_dir`` without mutating ``root``."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    exclude_set = set(exclude)
    for rel in tree(root):
        if rel in exclude_set:
            continue
        src = root / rel
        dst = staging_dir / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(src, dst, follow_symlinks=False)
        except OSError as exc:
            raise PublishError(f"cannot stage dataset file {rel}: {exc}") from exc


_ORIG_URLOPEN = urllib.request.urlopen


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects on credentialed OIDC token exchange calls."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"HTTP redirect refused on credentialed request ({msg})",
            headers,
            fp,
        )


def _open_no_redirects(req: urllib.request.Request, *, timeout: int = 30) -> Any:
    if urllib.request.urlopen is not _ORIG_URLOPEN:
        return urllib.request.urlopen(req, timeout=timeout)
    opener = urllib.request.build_opener(_NoRedirectHandler())
    return opener.open(req, timeout=timeout)


def hf_token(
    resource: str,
    *,
    hub_url: str = HF_HUB,
    user_agent: str = USER_AGENT,
) -> tuple[str, str]:
    """Return ``(token, auth_method)`` for a Hugging Face repository resource.

    In GitHub Actions with ``permissions: id-token: write``, exchanges the OIDC ID token
    for a short-lived Trusted Publisher token scoped to ``resource`` (for example,
    ``"datasets/<user>/<name>"``). Otherwise, or if the exchange fails, falls back to
    ``REPROJOB_HF_TOKEN`` or ``HF_TOKEN``. The token is never printed.
    """
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL", "")
    bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "")
    if resource and url.startswith("https://") and hub_url.startswith("https://") and bearer:
        ua = {"User-Agent": user_agent}
        try:
            aud = urllib.parse.quote(hub_url, safe="")
            sep = "&" if "?" in url else "?"
            req = urllib.request.Request(
                f"{url}{sep}audience={aud}",
                headers={"Authorization": f"Bearer {bearer}", **ua},
            )
            with _open_no_redirects(req, timeout=30) as resp:
                id_token = json.loads(resp.read().decode())["value"]
            body = json.dumps(
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
                    "subject_token_type": "urn:ietf:params:oauth:token-type:id_token",
                    "subject_token": id_token,
                    "resource": resource,
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"{hub_url}/oauth/token",
                data=body,
                headers={"Content-Type": "application/json", **ua},
            )
            with _open_no_redirects(req, timeout=30) as resp:
                return json.loads(resp.read().decode())["access_token"], TRUSTED
        except (OSError, ValueError, KeyError) as exc:
            print(
                f"::warning::no Trusted Publisher token for {resource} "
                f"({type(exc).__name__} {getattr(exc, 'code', '')}): falling back to HF_TOKEN",
                file=sys.stderr,
            )
    fallback = os.environ.get("REPROJOB_HF_TOKEN") or os.environ.get("HF_TOKEN", "")
    return fallback, "HF_TOKEN"


def publish_hf(
    root: Path,
    dataset: str,
    commit: str,
    *,
    branch: str | None = None,
    api: Any = None,
    namespace: str = "",
    how: str = "HF_TOKEN",
    source: str = "",
    config: PublishConfig | None = None,
) -> dict[str, Any]:
    """Verify ``root`` and upload it to a private Hugging Face dataset without mutating ``root``."""
    _validate_publish_args(root, dataset, commit)
    cfg = config or PublishConfig()

    with tempfile.TemporaryDirectory(prefix="reprojob-hf-") as tmp:
        staging = Path(tmp) / "upload"
        _stage_folder(root, staging, exclude={PUBLISH_RECORD_FILE})
        summary = verify(staging, config=cfg)

        eff_namespace = (
            namespace or cfg.hf_namespace or os.environ.get("REPROJOB_HF_NAMESPACE", "")
        )
        eff_source = source or cfg.source or os.environ.get("GITHUB_REPOSITORY", "")
        ref_label = branch or dataset

        if api is None:
            token, how = hf_token(
                f"datasets/{eff_namespace}/{dataset}" if eff_namespace else ""
            )
            if not token:
                raise PublishError(
                    "no Hugging Face token: neither a Trusted Publisher OIDC token "
                    "nor REPROJOB_HF_TOKEN / HF_TOKEN is available"
                )
            from huggingface_hub import HfApi

            api = HfApi(token=token)

        repo_id = (
            f"{eff_namespace}/{dataset}" if eff_namespace else f"{api.whoami()['name']}/{dataset}"
        )
        if how != TRUSTED:
            api.create_repo(repo_id, repo_type="dataset", private=True, exist_ok=True)
        if not api.repo_info(repo_id, repo_type="dataset").private:
            raise PublishError(f"{repo_id} exists and is not private: nothing uploaded")

        record = {
            "source": eff_source,
            "branch": branch,
            "dataset": dataset,
            "commit": commit,
            **summary,
        }
        (staging / PUBLISH_RECORD_FILE).write_text(
            json.dumps(record, indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )
        info = api.upload_folder(
            repo_id=repo_id,
            repo_type="dataset",
            folder_path=str(staging),
            commit_message=f"{ref_label} at {commit[:12]}",
            commit_description=(
                f"Mirror of {eff_source or 'dataset'} {ref_label} at {commit}; "
                f"verified against SHA256SUMS (sha256 {summary['sha256sums_sha256']}) "
                "before upload."
            ),
            ignore_patterns=[".git", ".git/*", ".git/**"],
            delete_patterns=["*", "**/*"],
        )

    tag: str | None = None
    if how != TRUSTED:
        tag = f"{ref_label}-{commit[:12]}"
        api.create_tag(repo_id, tag=tag, repo_type="dataset", exist_ok=True)
    return {
        "site": "huggingface",
        "dataset": repo_id,
        "private": True,
        "tag": tag,
        "auth": how,
        "hf_commit": getattr(info, "oid", None),
        **summary,
    }


def _find_kaggle_dataset(api: Any, ref: str, search: str) -> Any | None:
    """Paginate through ``api.dataset_list`` to find an exact ``ref`` match."""
    seen: set[str] = set()
    page = 1
    while True:
        try:
            batch = api.dataset_list(mine=True, search=search, page=page) or []
        except TypeError:
            if page > 1:
                break
            batch = api.dataset_list(mine=True, search=search) or []
        if not batch:
            break
        added = 0
        for item in batch:
            if not item:
                continue
            item_ref = str(item.ref)
            if item_ref == ref:
                return item
            if item_ref not in seen:
                seen.add(item_ref)
                added += 1
        if added == 0:
            break
        page += 1
    return None


def _validate_kaggle_dataset_response(res: Any, expected_ref: str) -> dict[str, Any]:
    """Validate and normalize the response from Kaggle dataset creation/version APIs."""
    if res is None:
        return {"remote_ref": expected_ref, "remote_url": None, "remote_version": None}
    if isinstance(res, bool):
        if not res:
            raise PublishError(f"kaggle dataset publish failed for {expected_ref}")
        return {"remote_ref": expected_ref, "remote_url": None, "remote_version": None}
    if isinstance(res, str):
        if "error" in res.lower() or "fail" in res.lower():
            raise PublishError(f"kaggle dataset publish failed for {expected_ref}: {res}")
        return {"remote_ref": expected_ref, "remote_url": None, "remote_version": None}

    if isinstance(res, dict):
        error = res.get("error") or res.get("errorMessage") or res.get("error_message")
        has_error = bool(res.get("hasError") or res.get("has_error"))
        status = res.get("status")
        message = res.get("message")
        remote_ref = res.get("ref")
        remote_url = res.get("url")
        remote_version = (
            res.get("versionNumber") or res.get("version_number") or res.get("version")
        )
    else:
        error = (
            getattr(res, "error", None)
            or getattr(res, "error_message", None)
            or getattr(res, "errorMessage", None)
        )
        has_error = bool(getattr(res, "hasError", False) or getattr(res, "has_error", False))
        status = getattr(res, "status", None)
        message = getattr(res, "message", None)
        remote_ref = getattr(res, "ref", None)
        remote_url = getattr(res, "url", None)
        remote_version = (
            getattr(res, "versionNumber", None)
            or getattr(res, "version_number", None)
            or getattr(res, "version", None)
        )

    status_str = (
        (status.name if hasattr(status, "name") else str(status)).strip().lower()
        if status is not None
        else ""
    )
    if error:
        raise PublishError(f"kaggle dataset publish failed for {expected_ref}: {error}")
    if has_error or status_str in {"error", "failed", "failure", "rejected"}:
        detail = message or status_str or "rejected by Kaggle API"
        raise PublishError(f"kaggle dataset publish failed for {expected_ref}: {detail}")

    return {
        "remote_ref": str(remote_ref) if isinstance(remote_ref, str) and remote_ref else expected_ref,
        "remote_url": str(remote_url) if isinstance(remote_url, str) and remote_url else None,
        "remote_version": remote_version,
    }


def publish_kaggle(
    root: Path,
    dataset: str,
    commit: str,
    *,
    branch: str | None = None,
    api: Any = None,
    source: str = "",
    config: PublishConfig | None = None,
) -> dict[str, Any]:
    """Verify ``root`` and publish or version it as a private Kaggle dataset."""
    _validate_publish_args(root, dataset, commit)
    cfg = config or PublishConfig()

    with tempfile.TemporaryDirectory(prefix="reprojob-kaggle-ds-") as tmp:
        folder = Path(tmp) / "upload"
        _stage_folder(root, folder, exclude={"dataset-metadata.json"})
        summary = verify(folder, config=cfg)

        if api is None:
            if not os.environ.get("KAGGLE_API_TOKEN"):
                raise PublishError("KAGGLE_API_TOKEN is not set")
            from kaggle.api.kaggle_api_extended import KaggleApi

            api = KaggleApi()
            api.authenticate()

        eff_source = source or cfg.source or os.environ.get("GITHUB_REPOSITORY", "")
        ref_label = branch or dataset
        user = str(api.config_values["username"])
        ref = f"{user}/{dataset}"
        meta = {
            "title": f"{dataset} (private)",
            "id": ref,
            "licenses": [{"name": "other"}],
            "subtitle": f"Private verified mirror of {ref_label}"[:80],
            "description": (
                f"Mirror of {eff_source or 'dataset'} {ref_label} at {commit}, "
                "verified against SHA256SUMS before upload. See README.md and licence files."
            ),
        }
        notes = f"{ref_label} at {commit}"
        (folder / "dataset-metadata.json").write_text(
            json.dumps(meta, indent=1) + "\n", encoding="utf-8"
        )
        existing = _find_kaggle_dataset(api, ref, dataset)
        exists = existing is not None
        if exists and not existing.is_private:
            raise PublishError(f"{ref} exists on Kaggle and is not private: nothing uploaded")
        if exists:
            res = api.dataset_create_version(
                str(folder), notes, quiet=True, convert_to_csv=False, dir_mode="zip"
            )
        else:
            res = api.dataset_create_new(
                str(folder), public=False, quiet=True, convert_to_csv=False, dir_mode="zip"
            )
    normalized = _validate_kaggle_dataset_response(res, ref)
    if normalized["remote_version"] is None and exists:
        existing_ver = getattr(existing, "current_version_number", None)
        if existing_ver is not None:
            normalized["remote_version"] = existing_ver
    return {
        "site": "kaggle",
        "dataset": ref,
        "private": True,
        "new": not exists,
        "version_notes": notes,
        **normalized,
        **summary,
    }


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for dataset verification and private publishing."""
    ap = argparse.ArgumentParser(
        prog="reprojob publish",
        description="Verify SHA256SUMS and publish verified private datasets.",
    )
    sub = ap.add_subparsers(dest="action", required=True)

    p_verify = sub.add_parser("verify", help="verify SHA256SUMS and required files")
    p_verify.add_argument("dir", type=Path, help="dataset directory")
    p_verify.add_argument(
        "--root",
        type=Path,
        default=Path.cwd(),
        help="repository root for config discovery (default: current directory)",
    )
    p_verify.add_argument("--config", type=Path, help="path to reprojob config file")
    p_verify.add_argument(
        "--require-file",
        action="append",
        dest="required_files",
        help="required licence/terms file (repeatable)",
    )
    p_verify.add_argument("--sidecar-suffix", help="optional checksum sidecar suffix")

    for site in ("hf", "kaggle"):
        p_site = sub.add_parser(site, help=f"publish verified private dataset to {site}")
        p_site.add_argument("dir", type=Path, help="dataset directory")
        p_site.add_argument("--dataset", help="target dataset name")
        p_site.add_argument("--branch", help="source branch name (can map to dataset in config)")
        p_site.add_argument("--commit", help="40-hex source Git commit SHA")
        p_site.add_argument("--source", default="", help="source repository label")
        p_site.add_argument(
            "--root",
            type=Path,
            default=Path.cwd(),
            help="repository root for config discovery (default: current directory)",
        )
        p_site.add_argument("--config", type=Path, help="path to reprojob config file")
        if site == "hf":
            p_site.add_argument("--namespace", default="", help="Hugging Face user/org namespace")

    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.root.resolve(), args.config).publish
        if args.action == "verify":
            out = verify(
                args.dir.resolve(),
                required_files=args.required_files,
                sidecar_suffix=args.sidecar_suffix,
                config=cfg,
            )
        else:
            if not args.commit:
                print("--commit is required to publish", file=sys.stderr)
                return 2
            dataset_name = resolve_dataset_name(args.dataset, args.branch, cfg)
            if args.action == "hf":
                out = publish_hf(
                    args.dir.resolve(),
                    dataset_name,
                    args.commit,
                    branch=args.branch,
                    namespace=args.namespace,
                    source=args.source,
                    config=cfg,
                )
            else:
                out = publish_kaggle(
                    args.dir.resolve(),
                    dataset_name,
                    args.commit,
                    branch=args.branch,
                    source=args.source,
                    config=cfg,
                )
    except (ConfigError, PublishUsageError) as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 2
    except PublishError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
