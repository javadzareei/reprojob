"""Write deterministic in-toto Statement v1 and predicate files for a verified run.

Produces:
    - ``<out-dir>/attestation.intoto.json`` (in-toto Statement v1)
    - ``<out-dir>/attestation.predicate.json`` (predicate payload for ``actions/attest``)

Runs full verification via :func:`reprojob.verify.verify_run_dir` first and refuses to
attest any directory that fails checks. By default, host details and recorded environment
variable values are replaced with canonical SHA-256 digests so public attestations do not
expose host paths or environment values; pass ``--include-host-env`` to include them.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from reprojob.run import MISMATCH_EXIT, SYMLINK_PREFIX
from reprojob.verify import (
    POST_RUN_ERROR_EXIT,
    VerifyError,
    run_failure,
    unenforced_problems,
    verify_run_dir,
)

INTOTO_STATEMENT_TYPE = "https://in-toto.io/Statement/v1"
PREDICATE_TYPE = "https://github.com/javadzareei/reprojob/blob/main/docs/attestation-v1.md"
STATEMENT_FILE = "attestation.intoto.json"
PREDICATE_FILE = "attestation.predicate.json"
HOST_DETAIL_KEYS = (
    "interpreter",
    "platform",
    "machine",
    "cpus",
    "cpu_model",
    "mem_total_mb",
    "codespace",
)


class AttestError(Exception):
    """Raised when an attestation cannot be written safely."""


class PostRunError(AttestError):
    """Raised when refusing to attest a run that recorded a ``post_run_error`` or ``launch_error``."""


def _canonical_sha256(obj: Any) -> str:
    encoded = json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _sanitize_environment(env: dict[str, Any], *, include_host_env: bool) -> dict[str, Any]:
    if include_host_env:
        return dict(env)
    cleaned = {k: v for k, v in env.items() if k not in HOST_DETAIL_KEYS and k != "job_python_env"}
    host_details = {k: env[k] for k in HOST_DETAIL_KEYS if k in env}
    if host_details:
        cleaned["host_details_sha256"] = _canonical_sha256(host_details)
    if "job_python_env" in env:
        cleaned["job_python_env_sha256"] = _canonical_sha256(env["job_python_env"])
    return cleaned


def _sanitize_manifest(manifest: dict[str, Any], *, include_host_env: bool) -> dict[str, Any]:
    predicate = dict(manifest)
    env = manifest["environment"]
    predicate["environment"] = _sanitize_environment(env, include_host_env=include_host_env)
    if not include_host_env:
        if "command" in predicate:
            # Publish the command as the job file has it, with "{python}" instead of the path that it
            # stood for. Without a job file's command, a hash is all that is safe to show.
            command = predicate.pop("command")
            spec = predicate.get("job_spec")
            spec_command = spec.get("command") if isinstance(spec, dict) else None
            if isinstance(spec_command, list):
                predicate["command"] = list(spec_command)
            else:
                predicate["command_sha256"] = _canonical_sha256(command)
        if isinstance(predicate.get("result_symlinks"), list):
            redacted_symlinks = []
            for entry in predicate["result_symlinks"]:
                if isinstance(entry, dict) and "target" in entry:
                    cleaned = {k: v for k, v in entry.items() if k != "target"}
                    cleaned["target_sha256"] = _canonical_sha256(entry["target"])
                    redacted_symlinks.append(cleaned)
                else:
                    redacted_symlinks.append(entry)
            predicate["result_symlinks"] = redacted_symlinks
        if isinstance(predicate.get("expected_sha256"), dict):
            # When the job left a link in place of an expected file, "got" holds the link's target.
            predicate["expected_sha256"] = {
                rel: {**check, "got": "symlink"}
                if isinstance(check, dict) and str(check.get("got")).startswith(SYMLINK_PREFIX)
                else check
                for rel, check in predicate["expected_sha256"].items()
            }
        if isinstance(predicate.get("post_run_error"), str):
            error_text = predicate.pop("post_run_error")
            predicate["post_run_error_sha256"] = _canonical_sha256(error_text)
    return predicate


def _write_json_atomic(path: Path, payload: dict[str, Any], root_resolved: Path) -> None:
    if path.is_symlink() or not path.resolve().is_relative_to(root_resolved):
        raise AttestError(f"unsafe symlink at attestation output {path}")
    text = json.dumps(payload, indent=1, sort_keys=True) + "\n"
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.stem}-", dir=path.parent)
    except OSError as exc:
        raise AttestError(f"cannot write {path}: {exc}") from None
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp_path, path)
    except OSError as exc:
        tmp_path.unlink(missing_ok=True)
        raise AttestError(f"cannot write {path}: {exc}") from None


def build_attestation(
    out_dir: Path,
    *,
    include_host_env: bool = False,
    strict: bool = False,
) -> tuple[dict[str, Any], list[str], bool]:
    """Verify ``out_dir`` and construct ``(statement, warnings, strict_failed)``."""
    verified = verify_run_dir(out_dir)
    manifest = verified["manifest"]
    failure = run_failure(manifest)
    if failure is not None:
        raise PostRunError(failure)
    env = manifest["environment"]
    problems = unenforced_problems(manifest, env)
    if strict and problems:
        return {}, problems, True

    predicate = _sanitize_manifest(manifest, include_host_env=include_host_env)
    predicate["manifest_sha256"] = verified["manifest_sha256"]

    subjects = sorted(verified["subjects"], key=lambda item: item["name"])
    statement = {
        "_type": INTOTO_STATEMENT_TYPE,
        "subject": subjects,
        "predicateType": PREDICATE_TYPE,
        "predicate": predicate,
    }
    return statement, problems, False


def attest_run(
    out_dir: Path,
    *,
    include_host_env: bool = False,
    strict: bool = False,
    as_json: bool = False,
) -> int:
    """Verify ``out_dir`` and write ``attestation.intoto.json`` and ``attestation.predicate.json``."""
    try:
        statement, problems, strict_failed = build_attestation(
            out_dir, include_host_env=include_host_env, strict=strict
        )
    except VerifyError as exc:
        print(f"attest: verification failed: {exc}", file=sys.stderr)
        return 1
    except PostRunError as exc:
        print(f"attest: refusing to attest: {exc}", file=sys.stderr)
        return POST_RUN_ERROR_EXIT

    for problem in problems:
        print(f"verify: warning: {problem}", file=sys.stderr)
    if strict_failed:
        print("attest: --strict: refusing to attest due to the warnings above", file=sys.stderr)
        return MISMATCH_EXIT

    out_resolved = out_dir.resolve()
    statement_path = out_dir / STATEMENT_FILE
    predicate_path = out_dir / PREDICATE_FILE
    try:
        _write_json_atomic(predicate_path, statement["predicate"], out_resolved)
        _write_json_atomic(statement_path, statement, out_resolved)
    except AttestError as exc:
        print(f"attest: {exc}", file=sys.stderr)
        return 1

    subjects = statement["subject"]
    if as_json:
        print(
            json.dumps(
                {
                    "statement": str(statement_path),
                    "predicate": str(predicate_path),
                    "predicate_type": PREDICATE_TYPE,
                    "subjects": len(subjects),
                    "manifest_sha256": statement["predicate"]["manifest_sha256"],
                    "include_host_env": include_host_env,
                },
                indent=1,
            )
        )
    else:
        n_subj = len(subjects)
        subj_label = "1 subject" if n_subj == 1 else f"{n_subj} subjects"
        print(f"wrote {statement_path} ({subj_label})")
    return 0


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``reprojob attest``."""
    ap = argparse.ArgumentParser(
        prog="reprojob attest",
        description="Write a deterministic in-toto v1 attestation statement for a verified run.",
    )
    ap.add_argument("out_dir", type=Path, help="run output directory containing manifest.json")
    ap.add_argument(
        "--include-host-env",
        action="store_true",
        help="include host details and job_python_env values in the predicate instead of hashes",
    )
    ap.add_argument(
        "--strict",
        action="store_true",
        help="refuse to attest (exit 3) when the manifest records a lock mismatch or unenforced checks",
    )
    ap.add_argument("--json", action="store_true", dest="as_json", help="emit JSON summary")
    args = ap.parse_args(argv)
    return attest_run(
        args.out_dir,
        include_host_env=args.include_host_env,
        strict=args.strict,
        as_json=args.as_json,
    )


if __name__ == "__main__":
    raise SystemExit(main())
