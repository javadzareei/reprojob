# reprojob Roadmap

`reprojob` 0.4.1 provides the core reproducible job runner, commands to verify, compare and attest finished runs, read-only Git data branch fetcher, deterministic offline Kaggle kernel bundler/verifier, and verified private dataset publisher.

## Planned Milestones

### 0.3.0 — Developer Experience and Verification Tooling
- [x] Standalone `reprojob verify <out-dir>` subcommand to re-verify local `run` output directories against `manifest.json` (matching `reprojob kaggle verify`).
- [x] `reprojob attest <out-dir>` subcommand and GitHub Artifact Attestations workflow support (`attestation.intoto.json`, `attestation.predicate.json`, and `docs/attestation.md`).
- [x] `reprojob diff <manifest-a> <manifest-b>` to summarize environment, input listing, timing, and output hash differences between two runs.
- [x] `reprojob run --strict` for CI: exit `4` for a lock mismatch, `3` for a failed exact check, and the job's own code otherwise.

### Later — Extended Backends and Artifact Inspection
- Minimal inherited child environment with explicit allowlist, manifest/artifact redaction, and an OIDC-only Hugging Face publishing mode (`--oidc-only`).
- JSON Schema file exported for job specifications (`schemas/job.schema.json`) to enable editor autocompletion and validation.
- Online remote dataset version and digest capture at `reprojob kaggle submit` time for `kaggle.dataset_sources` and `model_sources`.
- Richer lockfile parsers (support for `uv.lock` and `pip freeze` / PEP 508 environment markers in addition to `requirements.lock`).
- Structured `--json` output mode across all CLI subcommands for scripting and CI pipelines.

## Additional contribution ideas

See the [root roadmap](https://github.com/javadzareei/reprojob/blob/main/ROADMAP.md) for the review's good first issues.

1. **Publish a JSON Schema for job specs**: Create `schemas/job.schema.json` matching `reprojob/run.py`'s `KNOWN_JOB_KEYS` and add a test verifying that all files under `examples/jobs/` conform to it (either via a lightweight stdlib validator or by skipping optional `jsonschema` validation when `jsonschema` is not installed, so `python -m unittest` stays green with no extra dependencies).
2. **Support `--json` flag on `reprojob run --list` and `reprojob fetch`**: Emit machine-readable JSON output to stdout while keeping human-readable output as the default.
3. **Add `reprojob init` scaffold command**: Generate a starter `reprojob.toml` and minimal `jobs/smoke.json` in a new repository without overwriting existing files unless `--force` is passed.
4. **Add Windows-safe path and symlink fallback tests**: Verify `mount_data()` falls back gracefully from `symlink` to `hardlink` and `copy` when `Path.symlink_to` raises `OSError`.
