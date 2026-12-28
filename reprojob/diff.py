"""Compare two reprojob run manifests and summarize why two runs match or differ.

Exit status:
    - ``0``: the two runs produced identical results and ``stdout_sha256``.
    - ``1``: results or ``stdout_sha256`` differ between the two runs.
    - ``2``: invalid CLI arguments or unreadable/malformed manifest.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


class DiffError(Exception):
    """Raised when a manifest path or file cannot be loaded for comparison."""


def resolve_manifest_path(target: Path) -> Path:
    """Resolve ``target`` as either a manifest file or a run directory containing ``manifest.json``."""
    resolved = target.resolve()
    if resolved.is_dir():
        candidate = (resolved / "manifest.json").resolve()
        if not candidate.is_relative_to(resolved) or not candidate.is_file():
            raise DiffError(f"no manifest.json in directory {target}")
        return candidate
    if resolved.is_file():
        base_dir = resolved.parent
        if not resolved.is_relative_to(base_dir):
            raise DiffError(f"unsafe manifest path {target}")
        return resolved
    raise DiffError(f"manifest or run directory not found: {target}")


def load_manifest(target: Path) -> tuple[Path, dict[str, Any]]:
    """Load and validate a manifest JSON object from ``target``."""
    path = resolve_manifest_path(target)
    base_dir = path.parent.resolve()
    resolved = path.resolve()
    if not resolved.is_relative_to(base_dir):
        raise DiffError(f"unsafe manifest path {target}")
    try:
        data = json.loads(resolved.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise DiffError(f"cannot read manifest {path}: {exc}") from None
    if not isinstance(data, dict) or not isinstance(data.get("results"), list):
        raise DiffError(f"{path}: not a valid reprojob manifest (missing results list)")
    if (
        "exit_code" not in data
        or isinstance(data["exit_code"], bool)
        or not isinstance(data["exit_code"], int)
    ):
        raise DiffError(f"{path}: not a valid reprojob manifest (missing integer exit_code)")
    stdout_sha = data.get("stdout_sha256")
    if not isinstance(stdout_sha, str) or not stdout_sha:
        raise DiffError(f"{path}: not a valid reprojob manifest (missing stdout_sha256)")
    return path, data


def _input_digests(manifest: dict[str, Any]) -> dict[str, str]:
    inputs = manifest.get("inputs")
    if not isinstance(inputs, dict):
        return {}
    digests = inputs.get("digests")
    if not isinstance(digests, dict):
        return {}
    return {str(k): str(v) for k, v in digests.items()}


def _result_digests(manifest: dict[str, Any]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for entry in manifest.get("results", []):
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            out[entry["path"]] = entry.get("sha256")
    return out


def _expected_sha256_outcomes(manifest: dict[str, Any]) -> dict[str, Any]:
    raw = manifest.get("expected_sha256")
    if not isinstance(raw, dict):
        return {}
    return {str(k): v.get("ok") if isinstance(v, dict) else v for k, v in raw.items()}


def compare_manifests(manifest_a: dict[str, Any], manifest_b: dict[str, Any]) -> dict[str, Any]:
    """Compare two manifests and return a structured diff summary."""
    exit_a, exit_b = manifest_a.get("exit_code"), manifest_b.get("exit_code")

    env_a = manifest_a.get("environment") if isinstance(manifest_a.get("environment"), dict) else {}
    env_b = manifest_b.get("environment") if isinstance(manifest_b.get("environment"), dict) else {}
    pkgs_a = env_a.get("packages") if isinstance(env_a.get("packages"), dict) else {}
    pkgs_b = env_b.get("packages") if isinstance(env_b.get("packages"), dict) else {}
    pkg_changes = {
        pkg: {"a": pkgs_a.get(pkg), "b": pkgs_b.get(pkg)}
        for pkg in sorted(set(pkgs_a) | set(pkgs_b))
        if pkgs_a.get(pkg) != pkgs_b.get(pkg)
    }

    in_a, in_b = _input_digests(manifest_a), _input_digests(manifest_b)
    in_added = sorted(in_b.keys() - in_a.keys())
    in_removed = sorted(in_a.keys() - in_b.keys())
    in_changed = sorted(k for k in in_a.keys() & in_b.keys() if in_a[k] != in_b[k])
    in_unchanged = sum(1 for k in in_a.keys() & in_b.keys() if in_a[k] == in_b[k])

    res_a, res_b = _result_digests(manifest_a), _result_digests(manifest_b)
    res_added = sorted(res_b.keys() - res_a.keys())
    res_removed = sorted(res_a.keys() - res_b.keys())
    res_changed = sorted(k for k in res_a.keys() & res_b.keys() if res_a[k] != res_b[k])
    res_unchanged = sum(1 for k in res_a.keys() & res_b.keys() if res_a[k] == res_b[k])

    stdout_a, stdout_b = manifest_a.get("stdout_sha256"), manifest_b.get("stdout_sha256")
    stderr_a, stderr_b = manifest_a.get("stderr_sha256"), manifest_b.get("stderr_sha256")

    exp_a, exp_b = _expected_sha256_outcomes(manifest_a), _expected_sha256_outcomes(manifest_b)
    exp_path_changes = {
        k: {"a": exp_a.get(k), "b": exp_b.get(k)}
        for k in sorted(set(exp_a) | set(exp_b))
        if exp_a.get(k) != exp_b.get(k)
    }

    wall_a, wall_b = manifest_a.get("wall_seconds"), manifest_b.get("wall_seconds")
    wall_delta = (
        round(float(wall_b) - float(wall_a), 3)
        if isinstance(wall_a, (int, float))
        and not isinstance(wall_a, bool)
        and isinstance(wall_b, (int, float))
        and not isinstance(wall_b, bool)
        else None
    )

    results_identical = not (res_added or res_removed or res_changed)
    stdout_identical = stdout_a == stdout_b

    return {
        "reproduced": results_identical and stdout_identical,
        "exit_code": {"a": exit_a, "b": exit_b, "changed": exit_a != exit_b},
        "environment": {
            "python": {"a": env_a.get("python"), "b": env_b.get("python")},
            "implementation": {
                "a": env_a.get("implementation"),
                "b": env_b.get("implementation"),
            },
            "python_seen_by_job": {
                "a": env_a.get("python_seen_by_job"),
                "b": env_b.get("python_seen_by_job"),
            },
            "packages_changed": pkg_changes,
            "matches_lock": {
                "a": env_a.get("matches_lock"),
                "b": env_b.get("matches_lock"),
            },
        },
        "git": {
            "git_commit": {
                "a": manifest_a.get("git_commit"),
                "b": manifest_b.get("git_commit"),
                "changed": manifest_a.get("git_commit") != manifest_b.get("git_commit"),
            },
            "inputs_dirty": {
                "a": manifest_a.get("inputs_dirty"),
                "b": manifest_b.get("inputs_dirty"),
                "changed": manifest_a.get("inputs_dirty") != manifest_b.get("inputs_dirty"),
            },
        },
        "inputs": {
            "added": in_added,
            "removed": in_removed,
            "changed": in_changed,
            "unchanged_count": in_unchanged,
        },
        "results": {
            "added": res_added,
            "removed": res_removed,
            "changed": res_changed,
            "unchanged_count": res_unchanged,
        },
        "streams": {
            "stdout_sha256": {"a": stdout_a, "b": stdout_b, "changed": stdout_a != stdout_b},
            "stderr_sha256": {"a": stderr_a, "b": stderr_b, "changed": stderr_a != stderr_b},
        },
        "expected_checks": {
            "stdout_matches_expected": {
                "a": manifest_a.get("stdout_matches_expected"),
                "b": manifest_b.get("stdout_matches_expected"),
            },
            "expected_sha256_all_ok": {
                "a": manifest_a.get("expected_sha256_all_ok"),
                "b": manifest_b.get("expected_sha256_all_ok"),
            },
            "exact_checks_enforced": {
                "a": manifest_a.get("exact_checks_enforced"),
                "b": manifest_b.get("exact_checks_enforced"),
            },
            "expected_sha256_changed": exp_path_changes,
        },
        "wall_seconds": {"a": wall_a, "b": wall_b, "delta": wall_delta},
    }


def _short_sha(value: Any) -> str:
    if value is None:
        return "null"
    text = str(value)
    return text[:12] if len(text) >= 12 else text


def _lock_label(value: Any) -> str:
    if value is True:
        return "match"
    if value is False:
        return "mismatch"
    return "none"


def _seen_label(value: Any) -> str:
    """Describe ``python_seen_by_job``. The job chose these words, so JSON escapes line breaks in them."""
    return "as recorded" if value is None else json.dumps(value, sort_keys=True)


def _fmt_paths(label: str, items: list[str]) -> str:
    if len(items) <= 3:
        return f"{len(items)} {label} ({', '.join(items)})"
    shown = ", ".join(items[:3])
    return f"{len(items)} {label} ({shown}, +{len(items) - 3} more)"


def format_diff(diff: dict[str, Any]) -> list[str]:
    """Render a compact human-readable comparison in canonical section order."""
    lines: list[str] = []

    ec = diff["exit_code"]
    lines.append(f"exit code: {ec['a']} -> {ec['b']}" if ec["changed"] else f"exit code: {ec['a']}")

    env = diff["environment"]
    env_parts: list[str] = []
    py = env["python"]
    if py["a"] != py["b"]:
        env_parts.append(f"python {py['a']} -> {py['b']}")
    impl = env["implementation"]
    if impl["a"] != impl["b"]:
        env_parts.append(f"implementation {impl['a']} -> {impl['b']}")
    seen = env["python_seen_by_job"]
    if seen["a"] != seen["b"]:
        env_parts.append(f"python seen by the job {_seen_label(seen['a'])} -> {_seen_label(seen['b'])}")
    for pkg, ch in env["packages_changed"].items():
        env_parts.append(f"{pkg} {ch['a']} -> {ch['b']}")
    lock = env["matches_lock"]
    lock_note = (
        f"lock: {_lock_label(lock['a'])} -> {_lock_label(lock['b'])}" if lock["a"] != lock["b"] else ""
    )
    if env_parts and lock_note:
        lines.append(f"environment: {'; '.join(env_parts)} ({lock_note})")
    elif env_parts:
        lines.append(f"environment: {'; '.join(env_parts)}")
    elif lock_note:
        lines.append(f"environment: {lock_note}")
    else:
        lines.append(f"environment: same (python {py['a']}, lock {_lock_label(lock['a'])})")

    git = diff["git"]
    gc = git["git_commit"]
    dirty = git["inputs_dirty"]
    git_parts = [
        f"commit {_short_sha(gc['a'])} -> {_short_sha(gc['b'])}"
        if gc["changed"]
        else f"commit {_short_sha(gc['a'])}"
    ]
    if dirty["changed"]:
        git_parts.append(f"dirty {dirty['a']} -> {dirty['b']}")
    elif dirty["a"] is not None:
        git_parts.append(f"dirty {dirty['a']}")
    lines.append(f"git: {', '.join(git_parts)}")

    inputs = diff["inputs"]
    in_parts: list[str] = []
    for key in ("added", "removed", "changed"):
        if inputs[key]:
            in_parts.append(_fmt_paths(key, inputs[key]))
    if in_parts:
        in_parts.append(f"{inputs['unchanged_count']} unchanged")
        lines.append(f"inputs: {'; '.join(in_parts)}")
    else:
        lines.append(f"inputs: unchanged ({inputs['unchanged_count']})")

    res = diff["results"]
    res_parts: list[str] = []
    for key in ("added", "removed", "changed"):
        if res[key]:
            res_parts.append(_fmt_paths(key, res[key]))
    if res_parts:
        res_parts.append(f"{res['unchanged_count']} unchanged")
        lines.append(f"results: {'; '.join(res_parts)}")
    else:
        lines.append(f"results: unchanged ({res['unchanged_count']})")

    streams = diff["streams"]
    so = streams["stdout_sha256"]
    se = streams["stderr_sha256"]
    so_str = (
        f"stdout changed ({_short_sha(so['a'])} -> {_short_sha(so['b'])})" if so["changed"] else "stdout same"
    )
    se_str = (
        f"stderr changed ({_short_sha(se['a'])} -> {_short_sha(se['b'])})" if se["changed"] else "stderr same"
    )
    lines.append(f"stdout/stderr: {so_str}; {se_str}")

    exp = diff["expected_checks"]
    exp_parts: list[str] = []
    for field, label in (
        ("stdout_matches_expected", "stdout"),
        ("expected_sha256_all_ok", "sha256"),
        ("exact_checks_enforced", "enforced"),
    ):
        vals = exp[field]
        if vals["a"] != vals["b"]:
            exp_parts.append(f"{label} {vals['a']} -> {vals['b']}")
    if exp["expected_sha256_changed"]:
        exp_parts.append(f"paths {sorted(exp['expected_sha256_changed'])}")
    lines.append(f"expected checks: {'; '.join(exp_parts)}" if exp_parts else "expected checks: same")

    wall = diff["wall_seconds"]
    lines.append(f"wall time: {wall['a']} s -> {wall['b']} s")
    return lines


def diff_runs(path_a: Path, path_b: Path, *, as_json: bool = False) -> int:
    """Compare manifests at ``path_a`` and ``path_b`` and print a summary."""
    try:
        _, manifest_a = load_manifest(path_a)
        _, manifest_b = load_manifest(path_b)
    except DiffError as exc:
        print(f"diff: {exc}", file=sys.stderr)
        return 2

    diff = compare_manifests(manifest_a, manifest_b)
    if as_json:
        print(json.dumps(diff, indent=1))
    else:
        for line in format_diff(diff):
            print(line)
    return 0 if diff["reproduced"] else 1


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``reprojob diff``."""
    ap = argparse.ArgumentParser(
        prog="reprojob diff",
        description="Compare two reprojob manifests or run directories.",
    )
    ap.add_argument("manifest_a", type=Path, help="first manifest.json or run directory")
    ap.add_argument("manifest_b", type=Path, help="second manifest.json or run directory")
    ap.add_argument("--json", action="store_true", dest="as_json", help="emit JSON diff")
    args = ap.parse_args(argv)
    return diff_runs(args.manifest_a, args.manifest_b, as_json=args.as_json)


if __name__ == "__main__":
    raise SystemExit(main())
