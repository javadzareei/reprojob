"""Verify a reprojob run output directory against its ``manifest.json``.

Checks:
    - ``manifest.json`` is present, non-symlinked, readable JSON with valid required fields.
    - Every entry in ``manifest["results"]`` is a safe relative path under ``results/`` (no
      ``..``, absolute paths, symlinks, duplicate entries, or unlisted extra files) whose
      SHA-256 and byte count match.
    - ``stdout.txt`` and ``stderr.txt`` exist, are not symlinks, and match ``stdout_sha256`` and
      ``stderr_sha256``.
    - If ``inputs`` is recorded in ``manifest.json``, ``inputs.sha256_of_listing`` matches the
      canonical listing of ``inputs.digests``.

Exit status:
    - ``0``: run directory verified against ``manifest.json``.
    - ``1``: verification failed (missing, unsafe, tampered, or unlisted files).
    - ``2``: invalid CLI usage, or the manifest records a ``post_run_error`` or a
      ``launch_error`` (the job's command could not be started).
    - ``3``: with ``--strict``, verification succeeded but ``manifest.json`` records a lock
      mismatch or exact checks that differed without being enforced.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from reprojob.run import MISMATCH_EXIT, SHA256_HEX, JobError, safe_relpath, sha256_file

POST_RUN_ERROR_EXIT = 2


class VerifyError(Exception):
    """Raised when a run directory fails integrity checks against its manifest."""


def has_symlink_component(base: Path, rel: str) -> bool:
    """Return ``True`` if any path component along ``base / rel`` is a symlink."""
    cur = base
    for part in Path(rel).parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def verify_single_file(base_dir: Path, filename: str, expected_sha: Any) -> str | None:
    """Verify ``base_dir / filename`` is a regular file inside ``base_dir`` with ``expected_sha``."""
    if not isinstance(expected_sha, str) or not SHA256_HEX.fullmatch(expected_sha):
        return f"missing or invalid hash for {filename}"
    candidate = base_dir / filename
    if candidate.is_symlink():
        return f"missing file {filename}"
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base_dir.resolve()):
        return f"unsafe path {filename}"
    if not resolved.is_file():
        return f"missing file {filename}"
    if sha256_file(resolved) != expected_sha:
        return f"SHA-256 mismatch for {filename}"
    return None


def unenforced_problems(
    manifest: dict[str, Any],
    env: dict[str, Any],
    *,
    env_label: str = "runtime",
) -> list[str]:
    """Return what a zero exit code does not cover: lock mismatches and unenforced exact checks."""
    problems: list[str] = []
    if env.get("matches_lock") is False:
        problems.append(f"the {env_label} environment does not match the configured lock")
    if env.get("python_seen_by_job") is not None:
        problems.append(
            f"the {env_label} environment made the job see another Python than the interpreter it ran on"
        )
    if manifest.get("exact_checks_enforced") is False and (
        manifest.get("stdout_matches_expected") is False or manifest.get("expected_sha256_all_ok") is False
    ):
        problems.append("expect_stdout or expect_sha256 differed but was not enforced")
    return problems


def _load_and_validate_manifest(run_dir: Path, run_resolved: Path) -> tuple[dict[str, Any], str]:
    manifest_path = run_dir / "manifest.json"
    if manifest_path.is_symlink():
        raise VerifyError("unsafe manifest.json path")
    manifest_resolved = manifest_path.resolve()
    if not manifest_resolved.is_relative_to(run_resolved):
        raise VerifyError("unsafe manifest.json path")
    try:
        manifest_bytes = manifest_resolved.read_bytes()
        manifest_sha256 = hashlib.sha256(manifest_bytes).hexdigest()
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise VerifyError(f"no readable manifest.json ({exc})") from None

    if not isinstance(manifest, dict) or not isinstance(manifest.get("results"), list):
        raise VerifyError("manifest.json missing results list")
    if not isinstance(manifest.get("job"), str) or not manifest["job"]:
        raise VerifyError("manifest.json missing job name")
    exit_code = manifest.get("exit_code")
    if not isinstance(exit_code, int) or isinstance(exit_code, bool):
        raise VerifyError("manifest.json missing integer exit_code")
    if not isinstance(manifest.get("timed_out"), bool):
        raise VerifyError("manifest.json missing boolean timed_out")
    wall_seconds = manifest.get("wall_seconds")
    if not isinstance(wall_seconds, (int, float)) or isinstance(wall_seconds, bool):
        raise VerifyError("manifest.json missing numeric wall_seconds")
    if "git_commit" not in manifest or (
        manifest["git_commit"] is not None and not isinstance(manifest["git_commit"], str)
    ):
        raise VerifyError("manifest.json missing valid git_commit")
    if not isinstance(manifest.get("environment"), dict):
        raise VerifyError("manifest.json environment must be an object")
    post_run_error = manifest.get("post_run_error")
    if post_run_error is not None and not isinstance(post_run_error, str):
        raise VerifyError("manifest.json post_run_error must be a string or null")
    launch_error = manifest.get("launch_error")
    if launch_error is not None and not isinstance(launch_error, str):
        raise VerifyError("manifest.json launch_error must be a string or null")
    return manifest, manifest_sha256


def run_failure(manifest: dict[str, Any]) -> str | None:
    """Say why a verified run counts as failed, or return ``None`` when the job ran.

    A command that could not be started (``launch_error``) and an error after the job ended
    (``post_run_error``) both fail a run; manifests written before ``launch_error`` existed
    lack the key.
    """
    launch_error = manifest.get("launch_error")
    if isinstance(launch_error, str):
        return f"the job's command could not be started: {launch_error}"
    post_run_error = manifest.get("post_run_error")
    if isinstance(post_run_error, str):
        return f"the run failed after the job ended: {post_run_error}"
    return None


def _verify_inputs_listing(manifest: dict[str, Any]) -> bool | None:
    if "inputs" not in manifest:
        return None
    inputs = manifest["inputs"]
    if not isinstance(inputs, dict):
        raise VerifyError("manifest.json inputs must be an object")
    digests = inputs.get("digests")
    listing_sha = inputs.get("sha256_of_listing")
    if (
        not isinstance(digests, dict)
        or not all(isinstance(k, str) and isinstance(v, str) for k, v in digests.items())
        or not isinstance(listing_sha, str)
        or not SHA256_HEX.fullmatch(listing_sha)
    ):
        raise VerifyError("manifest.json has invalid inputs listing")
    if "files" in inputs:
        files_count = inputs["files"]
        if not isinstance(files_count, int) or isinstance(files_count, bool) or files_count != len(digests):
            raise VerifyError("manifest.json inputs file count does not match digests")
    actual_sha = hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()
    if actual_sha != listing_sha:
        raise VerifyError("inputs listing SHA-256 mismatch")
    return True


def _verify_results(
    run_dir: Path,
    run_resolved: Path,
    entries: list[Any],
) -> list[dict[str, Any]]:
    results_dir = run_dir / "results"
    if (
        results_dir.is_symlink()
        or (results_dir.exists() and not results_dir.is_dir())
        or not results_dir.resolve().is_relative_to(run_resolved)
    ):
        raise VerifyError("unsafe results directory")
    results_root = results_dir.resolve()
    bad_results: list[str] = []
    declared_paths: set[str] = set()
    subjects: list[dict[str, Any]] = []

    for entry in entries:
        if not isinstance(entry, dict):
            bad_results.append("<invalid-entry>")
            continue
        raw_path = entry.get("path")
        expected_hash = entry.get("sha256")
        try:
            rel = safe_relpath(raw_path, "result path")
        except JobError:
            bad_results.append(str(raw_path))
            continue
        if rel in declared_paths:
            bad_results.append(rel)
            continue
        declared_paths.add(rel)
        candidate = results_dir / rel
        if (
            has_symlink_component(results_dir, rel)
            or not candidate.is_file()
            or not candidate.resolve().is_relative_to(results_root)
            or not isinstance(expected_hash, str)
            or not SHA256_HEX.fullmatch(expected_hash)
            or sha256_file(candidate) != expected_hash
        ):
            bad_results.append(rel)
            continue
        if "bytes" in entry:
            expected_bytes = entry["bytes"]
            if (
                not isinstance(expected_bytes, int)
                or isinstance(expected_bytes, bool)
                or candidate.stat().st_size != expected_bytes
            ):
                bad_results.append(rel)
                continue
        subjects.append({"name": f"results/{rel}", "digest": {"sha256": expected_hash}})

    if results_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(results_dir, followlinks=False):
            for name in (*dirnames, *filenames):
                item = Path(dirpath) / name
                if item.is_symlink():
                    bad_results.append(item.relative_to(results_dir).as_posix())
            for fn in filenames:
                item = Path(dirpath) / fn
                rel_item = item.relative_to(results_dir).as_posix()
                if rel_item not in declared_paths:
                    bad_results.append(rel_item)

    if bad_results:
        raise VerifyError(f"{len(bad_results)} result files missing, unsafe, or changed: {bad_results[:5]}")
    return subjects


def verify_run_dir(run_dir: Path) -> dict[str, Any]:
    """Verify ``run_dir`` against ``run_dir / 'manifest.json'`` and return verified metadata.

    Raises :class:`VerifyError` if any file, digest, path safety check, or inputs listing fails.
    """
    if run_dir.is_symlink() or not run_dir.is_dir():
        raise VerifyError(f"{run_dir} is not a directory")
    run_resolved = run_dir.resolve()
    manifest, manifest_sha256 = _load_and_validate_manifest(run_dir, run_resolved)
    inputs_listing_ok = _verify_inputs_listing(manifest)
    subjects = _verify_results(run_dir, run_resolved, manifest["results"])

    for fname, hash_key in (("stdout.txt", "stdout_sha256"), ("stderr.txt", "stderr_sha256")):
        err = verify_single_file(run_dir, fname, manifest.get(hash_key))
        if err:
            raise VerifyError(err)
        subjects.append({"name": fname, "digest": {"sha256": manifest[hash_key]}})

    return {
        "manifest": manifest,
        "manifest_sha256": manifest_sha256,
        "subjects": subjects,
        "results": len(manifest["results"]),
        "inputs_listing_ok": inputs_listing_ok,
    }


def verify_run(out_dir: Path, *, strict: bool = False, as_json: bool = False) -> int:
    """Verify local run folder ``out_dir`` and print a human-readable or JSON summary."""
    try:
        verified = verify_run_dir(out_dir)
    except VerifyError as exc:
        print(f"verify: {exc}", file=sys.stderr)
        return 1

    manifest = verified["manifest"]
    env = manifest["environment"]
    post_run_error = manifest.get("post_run_error")
    failure = run_failure(manifest)
    problems = unenforced_problems(manifest, env)
    summary = {
        "verified": failure is None,
        "job": manifest["job"],
        "exit_code": manifest["exit_code"],
        "timed_out": manifest["timed_out"],
        "launch_error": manifest.get("launch_error"),
        "wall_seconds": manifest["wall_seconds"],
        "git_commit": manifest["git_commit"],
        "manifest_sha256": verified["manifest_sha256"],
        "results": verified["results"],
        "inputs_listing_ok": verified["inputs_listing_ok"],
        "stdout_matches_expected": manifest.get("stdout_matches_expected"),
        "expected_sha256_all_ok": manifest.get("expected_sha256_all_ok"),
        "exact_checks_enforced": manifest.get("exact_checks_enforced"),
        "post_run_error": post_run_error,
        "python": env.get("python"),
        "packages": env.get("packages"),
        "matches_lock": env.get("matches_lock"),
        "warnings": problems,
    }
    if as_json:
        print(json.dumps(summary, indent=1))
    elif failure is None:
        n_res = verified["results"]
        res_label = "1 result" if n_res == 1 else f"{n_res} results"
        parts = [res_label, "stdout and stderr match"]
        if verified["inputs_listing_ok"]:
            parts.append("inputs listing matches")
        print(f"verify: OK ({', '.join(parts)})")

    for problem in problems:
        print(f"verify: warning: {problem}", file=sys.stderr)
    if failure is not None:
        print(f"verify: {failure}", file=sys.stderr)
        return POST_RUN_ERROR_EXIT
    if strict and problems:
        print("verify: --strict: treating the warnings above as a failed check", file=sys.stderr)
        return MISMATCH_EXIT
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``reprojob verify``."""
    ap = argparse.ArgumentParser(
        prog="reprojob verify",
        description="Verify a local run output directory against its manifest.json.",
    )
    ap.add_argument("out_dir", type=Path, help="run output directory containing manifest.json")
    ap.add_argument("--json", action="store_true", dest="as_json", help="emit JSON summary")
    ap.add_argument(
        "--strict",
        action="store_true",
        help="exit 3 when the manifest records a lock mismatch or unenforced exact checks",
    )
    args = ap.parse_args(argv)
    return verify_run(args.out_dir, strict=args.strict, as_json=args.as_json)


if __name__ == "__main__":
    raise SystemExit(main())
