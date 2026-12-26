# reprojob run attestation, predicate type v1

This page describes the statement that `reprojob attest` writes. Its address is the predicate type:

```text
https://github.com/javadzareei/reprojob/blob/main/docs/attestation-v1.md
```

GitHub looks attestations up by this address and refuses one that contains `#` or `_`, so a later version gets a page of its own. [Signed provenance and attestations](attestation.md) shows how to sign a run and how to check a file.

## Output Files

Running `reprojob attest <out-dir>` first runs all `reprojob verify` checks (and refuses to write anything if verification fails, if `manifest.json` records a `post_run_error` or a `launch_error`, or under `--strict` if lock/exact-check warnings are present). When verification passes, it writes two deterministic UTF-8 JSON files (sorted keys, sorted subjects, no extra timestamps):

- `<out-dir>/attestation.intoto.json`:
  - `_type`: `"https://in-toto.io/Statement/v1"`
  - `subject`: sorted list of `{"name": "<relative-path>", "digest": {"sha256": "<hex>"}}` entries for every file in `results/` (`results/<path>`), `stdout.txt`, and `stderr.txt`.
  - `predicateType`: `https://github.com/javadzareei/reprojob/blob/main/docs/attestation-v1.md`
  - `predicate`: the manifest object plus `"manifest_sha256"` (the SHA-256 of `manifest.json` as written on disk).
- `<out-dir>/attestation.predicate.json`: the `predicate` JSON object alone, ready to pass to `actions/attest` via `predicate-path`.

## Privacy and Redaction

Because public artifact attestations expose their predicate payload, `reprojob attest` leaves host details and recorded values out of the predicate by default:

- `environment` host fields (`interpreter`, `platform`, `machine`, `cpus`, `cpu_model`, `mem_total_mb`, `codespace`) are replaced with `host_details_sha256`.
- `environment.job_python_env` is replaced with `job_python_env_sha256`.
- `command` is the command of the job file, so `"{python}"` stays in place of the interpreter's path. A manifest without a job file's command gets `command_sha256` instead.
- `result_symlinks[].target` entries are replaced with `target_sha256`.
- `expected_sha256.<file>.got` is only `"symlink"` when the job left a link in place of an expected file.
- `job_spec` comes from the committed job specification file and is published as-is, with its `command` and `env` (never store secrets in job `env`).

Pass `--include-host-env` when you intentionally want the full unredacted host details, `command`, `result_symlinks` targets, and `job_python_env` values in the predicate.
