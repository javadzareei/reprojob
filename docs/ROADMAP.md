# reprojob Roadmap

`reprojob` 0.1.0 provides the core reproducible job runner, read-only Git data branch fetcher, deterministic offline Kaggle kernel bundler/verifier, and verified private dataset publisher.

## Planned Milestones

### 0.2.0 — Developer Experience and Verification Tooling
- Standalone `reprojob verify <out-dir>` subcommand to re-verify local `run` output directories against `manifest.json` (matching `reprojob kaggle verify`).
- `reprojob diff <manifest-a> <manifest-b>` to summarize environment, input listing, timing, and output hash differences between two runs.
- Strict reproducibility mode (`--strict`) to distinguish lock mismatch, failed exact checks, and ordinary non-zero exits in CI.
- Minimal inherited child environment with explicit allowlist, manifest/artifact redaction, and an OIDC-only Hugging Face publishing mode (`--oidc-only`).
- JSON Schema file exported for job specifications (`schemas/job.schema.json`) to enable editor autocompletion and validation.

### 0.3.0 — Extended Backends and Artifact Inspection
- Optional read-only file-permission hardening (`chmod 0o444`) during `fetch` so symlink-mounted data cannot be accidentally overwritten by a job script.
- Online remote dataset version and digest capture at `reprojob kaggle submit` time for `kaggle.dataset_sources` and `model_sources`.
- Richer lockfile parsers (support for `uv.lock` and `pip freeze` / PEP 508 environment markers in addition to `requirements.lock`).
- Structured `--json` output mode across all CLI subcommands for scripting and CI pipelines.

## Additional contribution ideas

See the [root roadmap](../ROADMAP.md) for the review's good first issues.

1. **Add `reprojob verify <dir>` for local runs**: Reuse the result and `stdout.txt`/`stderr.txt` SHA-256 verification logic from `reprojob/kaggle.py` to validate local `reprojob run` output folders against `manifest.json`, with unit tests for missing/tampered files and path traversal.
2. **Add `reprojob diff <manifest_a> <manifest_b>`**: Compare two `manifest.json` files and report changed exit codes, timings, environment differences, and added/removed/changed result SHA-256 digests.
3. **Publish a JSON Schema for job specs**: Create `schemas/job.schema.json` matching `reprojob/run.py`'s `KNOWN_JOB_KEYS` and add a test verifying that all files under `examples/jobs/` conform to it (either via a lightweight stdlib validator or by skipping optional `jsonschema` validation when `jsonschema` is not installed, so `python -m unittest` stays green with no extra dependencies).
4. **Support `--json` flag on `reprojob run --list` and `reprojob fetch`**: Emit machine-readable JSON output to stdout while keeping human-readable output as the default.
5. **Add `reprojob init` scaffold command**: Generate a starter `reprojob.toml` and minimal `jobs/smoke.json` in a new repository without overwriting existing files unless `--force` is passed.
6. **Add Windows-safe path and symlink fallback tests**: Verify `mount_data()` falls back gracefully from `symlink` to `hardlink` and `copy` when `Path.symlink_to` raises `OSError`.
