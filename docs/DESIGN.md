# reprojob Design

This document describes the architecture, schemas, and security invariants of `reprojob`.

## Architecture Overview

`reprojob` is intentionally split into five focused standard-library modules plus a thin CLI dispatcher:

1. **`reprojob.config`** — Typed configuration dataclasses (`ReprojobConfig`, `LockConfig`, `DataConfig`, `KaggleConfig`, `PublishConfig`) loaded from `reprojob.toml`, `reprojob.json`, `[tool.reprojob]` in `pyproject.toml`, `REPROJOB_CONFIG`, or embedded `BUNDLE_INFO.json` inside an offline Kaggle bundle.
2. **`reprojob.run`** — Declarative job spec loader, path validator (`safe_relpath`), lock-aware environment probe, isolated working-copy execution, before/after SHA-256 snapshotting, and `manifest.json` writer.
3. **`reprojob.fetch`** — Streaming `git archive` fetcher for separate Git branches used only to store versioned datasets ("data branches"), extracting them cleanly into a local folder via atomic staging-directory swaps so stale files never survive a re-fetch and the main working tree is never checked out onto a data branch.
4. **`reprojob.kaggle`** — Deterministic POSIX PAX `tar.gz` offline bundler (a portable tar archive written with fixed timestamps and permissions so identical inputs always produce the same `.tar.gz` hash, packing committed repository files plus the `reprojob` runtime modules into one self-extracting Python script), asynchronous submit/status/collect protocol (exit `75`, the Unix `EX_TEMPFAIL` convention meaning "still pending — try again later"), and strict result verification.
5. **`reprojob.publish`** — `SHA256SUMS` + required licence/terms file verifier, GitHub Actions OIDC (OpenID Connect) short-lived token exchange for Hugging Face Trusted Publishers (removing the need for long-lived API secrets), and private-only dataset mirroring to Hugging Face and Kaggle without mutating the input folder.
6. **`reprojob.cli`** — Unified `reprojob` entry point routing `run`, `fetch`, `kaggle`, and `publish`.

Optional third-party SDKs (`kaggle`, `huggingface_hub`) are imported lazily only inside the network-facing functions that require them.

## Job Specification Schema

Each job lives at `<jobs_dir>/<job>.json`, where `<job>` matches `^[a-z0-9][a-z0-9-]{0,40}$`. Unknown keys are rejected.

| Key | Type | Required | Description |
|---|---|---|---|
| `description` | `string` | Yes | Non-empty summary of the job |
| `paths` | `list[string]` | Yes | Non-empty list of safe repository-relative files or directories to copy into `work/` |
| `workdir` | `string` | Yes | Safe repository-relative **directory** inside one of `paths` |
| `command` | `list[string]` | Yes | Non-empty argv list; `{python}` expands to `sys.executable` |
| `timeout_minutes` | `int` | Yes | Integer from `1` to `720` |
| `env` | `dict[string, string]` | No | Extra environment variables merged into the subprocess environment |
| `expect_stdout` | `string` | No | Safe relative path inside `paths` that `stdout.txt` must match byte-for-byte |
| `expect_sha256` | `dict[string, string]` | No | Map of relative output paths to 64-char lower-case SHA-256 digests (rejected at load time if any path matches `results_exclude`) |
| `results_exclude` | `list[string]` | No | Glob patterns (`fnmatch.fnmatch` on relative POSIX paths, where `*` matches `/`) of changed/new files omitted from `results/` |
| `data_branches` | `list[string]` | No | Read-only Git data branches to mount under `<data_dir>/<branch>/` |
| `allowed_data_branches` | `list[string]` | No | Per-job allowlist used only when project config does not define an allowlist |
| `data_mode` | `string` | No | `"symlink"` (default), `"hardlink"`, or `"copy"` |
| `lock` | `object` | No | Per-job overrides for `file`, `python_prefix`, `implementation`, `packages` |
| `kaggle` | `object` | No | Kaggle overrides: `timeout_minutes`, `slug_prefix`, `result_dir`, `enable_gpu`, `enable_tpu`, `enable_internet`, `dataset_sources`, `competition_sources`, `kernel_sources`, `model_sources` (`<slug_prefix>-<job>` must be `5` to `50` characters) |

### Path Safety Invariants (`safe_relpath`)

Every repository-relative path in a job spec, configuration (`jobs_dir`, `lock.file`, `data.dir`, `publish.required_files`, `publish.meta_files`, `publish.meta_dirs`), or verification manifest must satisfy:

- Non-empty string with no leading `/` or `~` and no `\`
- Normalized POSIX path is not empty and not `.` (rejecting `.`, `./`, `./.`). Because `workdir` cannot be `.`, commands that need to run from the repository root should set `workdir` to a subfolder inside `paths` and change directory to `..` (as shown in `examples/jobs/unit-tests.json`).
- Contains no `..` component and no `.git` component

Additionally, `reprojob run` refuses symlinks anywhere in `spec["paths"]`, requires `--out` to stay outside `spec["paths"]` and mounted data branch directories, validates `workdir` and `expect_stdout` upfront, captures pre-run `git_commit`, `inputs_dirty`, and `expect_stdout` bytes before copying/executing, runs timeouts against the child's process group on POSIX (`start_new_session=True`), and uses a unique per-run suffix when `--out` is omitted.

## Manifest Schema (`manifest.json`)

Every `reprojob run` writes `<out>/manifest.json` (`manifest_version: 1`) together with `stdout.txt`, `stderr.txt`, and `results/`:

- Provenance: `job`, `job_file_sha256`, `job_spec` (written verbatim — never put secrets in `job_spec.env`), `command`, `git_commit`, `inputs_dirty`, `data_branches`, `data_inputs` (per-branch verified inventory summary: `commit`, `files`, `symlinks`, `inventory_sha256`), `data_mode`
- Timing and outcome: `started_utc`, `finished_utc`, `wall_seconds`, `exit_code`, `timed_out`
- Environment: `interpreter`, `python`, `implementation`, `packages`, `lock_file`, `lock_file_sha256`, `lock_python_prefix`, `lock_packages`, `matches_lock`, `platform`, `machine`, `cpus`, `cpu_model`, `mem_total_mb`, `backend`, `github_run`, `codespace`
- Integrity: `inputs` (`files`, `sha256_of_listing`, `digests`), `results` (`path`, `sha256`, `bytes`, `status`), `results_excluded`, `removed_inputs`, `stdout_sha256`, `stderr_sha256`
- Exact checks: `stdout_matches_expected`, `expected_sha256`, `expected_sha256_all_ok`, `exact_checks_enforced`

## Lock-Aware Exact Checks

Byte-exact reproducibility checks (`expect_stdout` and `expect_sha256`) are sensitive to Python version and native library builds. When `[lock]` configures a lockfile or Python prefix:

- **Lockfile format**: `[lock].file` must exist on disk when configured (missing lockfiles raise `JobError` / exit `2`) and parses plain `requirements.lock` / `requirements.txt` lines of the form `<package>==<version>` or `<package>[extras]==<version>` (normalizing names per PEP 503; blank lines, `#` comments, and `--hash=...` continuation lines are ignored). Every package listed in `lock.packages` must be pinned in `[lock].file` for `matches_lock` to be `True`. `uv.lock`, `poetry.lock`, and PEP 508 environment-marker evaluation are not parsed yet.
- If `environment.matches_lock` is `True` (or `None` when no lock check is configured), `exact_checks_enforced` is `True` and a mismatch changes exit code `0` to `3`.
- If `environment.matches_lock` is `False` (for example, inside a Kaggle container with a different Python or library version), `exact_checks_enforced` is `False`: mismatches are still recorded in `manifest.json`, but exit code `0` is preserved.

## Data Branch Lifecycle (`fetch` and `mount_data`)

1. `reprojob fetch` performs a shallow fetch (`--depth 1`, rejecting `-`-prefixed remotes and passing `--` before the remote name) of each configured remote ref into `<ref_prefix>/<branch>` (appending optional tokens to existing `GIT_CONFIG_*` entries via `GIT_CONFIG_COUNT`, never CLI arguments) and dereferences `<local_ref>^{commit}` to a 40-hex commit SHA.
2. `git archive --format=tar <commit>` (using the resolved commit SHA, never the mutable ref) is streamed directly into `tarfile.open(..., mode="r|", filter="data")` inside a sibling temporary directory (converting `tarfile` extraction errors such as unsafe symlinks into `JobError` / exit `2`). `.reprojob-commit` and a canonical SHA-256 content inventory (`<data_dir>/.reprojob-inventories/<branch-sha256>.json`) are computed over every extracted file and internal symlink before atomically swapping the directory into `<data_dir>/<branch>`. Stale files from previous revisions cannot persist.
3. At run time, `before = snapshot(work)` runs **before** `mount_data()`, and `after = snapshot(work, skip_paths=...)` skips mounted data branch paths, ensuring consistent `inputs.files`, `results`, and zero redundant hashing across `symlink`, `hardlink`, and `copy` modes. `mount_data()` verifies every branch against its persisted content inventory before mounting (and re-verifies copied trees in `copy` mode), rejects symlinks escaping the fetched data tree, and replicates internal relative symlinks consistently across all three modes. `reprojob run` re-verifies the mounted data branch inventories after execution so shared-source mutations fail cleanly. Note that OS-level read-only file permissions (`chmod 0o444`) are not yet enforced on fetched files (planned for 0.3.0), so use `data_mode = "copy"` if a job script might write into mounted data paths.

## Offline Kaggle Kernel Lifecycle

1. **Deterministic bundle**: `bundle()` reads both the job specification (`HEAD:<jobs_dir>/<job>.json`), repository config (unless `--config` or `REPROJOB_CONFIG` is explicitly passed), and input files from committed `HEAD` via NUL-delimited `git ls-tree -r -z` and `git show` (supporting non-ASCII paths and `--jobs-dir .`, rejecting committed symlinks `120000`, preserving `0o755` for `100755` executables, and refusing jobs that declare `data_branches`; attach large datasets via `kaggle.dataset_sources` after publishing with `reprojob publish kaggle`). It embeds the installed `reprojob` runtime modules under `_reprojob/reprojob/`, writes `BUNDLE_INFO.json` (including the serialized configuration, canonical `kaggle` settings, and `reprojob_version`), and packs everything into a POSIX PAX tar archive with `mtime=0` and gzip `mtime=0` so identical inputs always produce the same `bundle_sha256` digest and `kernel-metadata.json` settings. Kernel slugs and titles (`<slug_prefix>-<job>`) are bounded to `5`–`50` characters, and `--owner` is normalized to lower case in `"id"`.
2. **Self-extracting execution**: `build()` computes a canonical `execution_fingerprint` over `bundle_sha256`, `git_commit`, `job`, `kernel`, `kaggle` settings, and `reprojob_version`. The generated script verifies its own SHA-256, rejects unsafe archive members, extracts to a temporary directory, runs `python -m reprojob.run` with `REPROJOB_BACKEND=kaggle`, writes `kaggle_bootstrap.json` (recording `job`, `kernel`, `git_commit`, `bundle_sha256`, `execution_fingerprint`, `reprojob_version`, `result_dir`, and `run_job_exit`), and always exits `0` so Kaggle retains outputs even if the job fails.
3. **Asynchronous submit/collect with receipts**: `submit` pushes the private kernel, persists a submit receipt (default `out/kaggle/receipts/<job>.json` or `--receipt`) containing `receipt_version`, `job`, `kernel`, `ref`, `provider_version`, `git_commit`, `bundle_sha256`, `execution_fingerprint`, `result_dir`, `kaggle`, `reprojob_version`, and `submitted_utc`, and prints the summary JSON. `collect` returns exit code `75` (`EX_TEMPFAIL`) while `queued`, `running`, or `new_script`, refuses unbound collection unless `--expect-bundle` or `--allow-unbound` is explicitly given, refuses stale default receipts when `HEAD` or the committed bundle moved, refuses non-empty `--out` directories, downloads into a fresh empty staging directory, rejects empty downloads or symlinks, verifies inside staging, and atomically installs into `--out` only after verification succeeds.
4. **Hardened verification (`verify`)**: Before accepting downloaded outputs, `verify()` checks:
   - `kaggle_bootstrap.json` and `<result_dir>/manifest.json` non-symlink status, readability, safe `result_dir` containment, required field types (`job`, `exit_code`, `timed_out`, `wall_seconds`, `git_commit`, `environment`, `results`), and agreement between `kaggle_bootstrap.json` (`job`, `run_job_exit`, `git_commit`) and `manifest.json`
   - `<result_dir>/results/` itself and every intermediate directory/entry via `safe_relpath()`, symlink rejection before `.resolve()`, `resolve().is_relative_to((res / "results").resolve())`, SHA-256 and `bytes` equality, no duplicate entries, and no unlisted extra files under `results/`
   - `stdout.txt` and `stderr.txt` existence, non-symlink status, and exact SHA-256 match against `stdout_sha256` and `stderr_sha256`
   - Optional `expect_bundle` equality and full submit receipt binding (`job`, `kernel`, `bundle_sha256`, `execution_fingerprint`, `result_dir`, `git_commit`); unbound inspections are explicitly marked `"binding": "unbound"` and `"unbound": true`

## Verified Private Dataset Publishing

- **Pre-upload integrity**: `publish.verify()` requires `SHA256SUMS` and all configured `required_files` (default: `README.md`, `LICENSE`), validates `required_files`, `meta_files`, and `meta_dirs` with `safe_relpath()` (normalizing `./` prefixes), accepts `./` relative prefixes in `SHA256SUMS` while normalizing and rejecting duplicates, rejects symlinks and path traversal, verifies companion checksum files matching `sidecar_suffix` (supporting filenames with spaces), and rejects any unlisted data file outside `meta_files`/`meta_dirs`.
- **CLI config & exit codes**: `reprojob publish` accepts `--root` (defaulting to the current working directory) for project config discovery and exits `2` on `ConfigError` or invalid CLI/usage arguments (`PublishUsageError`) and `1` on verification or remote runtime errors (`PublishError`).
- **Zero-secret OIDC exchange**: On GitHub Actions with `permissions: id-token: write`, `hf_token()` requires `https://` for both `ACTIONS_ID_TOKEN_REQUEST_URL` and `hub_url`, refuses HTTP redirects on credentialed calls (`_NoRedirectHandler`), exchanges the short-lived OIDC ID token (JWT) for a repo-scoped Hugging Face Trusted Publisher token (skipping `create_repo` and `create_tag`, so the private repo must exist beforehand), and falls back cleanly to `REPROJOB_HF_TOKEN` / `HF_TOKEN` without printing secrets.
- **Non-mutating staging**: Both `publish_hf()` and `publish_kaggle()` stage uploads in a temporary directory (using hard links with copy fallback and excluding generated `publish-metadata.json` / `dataset-metadata.json` from linking) so the input checkout is never modified.
- **Private-only and SDK response enforcement**: Both publishers check existing repository visibility before uploading — including paginated listing across all pages on Kaggle — and refuse to touch any public dataset. `publish_kaggle()` also inspects and normalizes the SDK response from `dataset_create_new` / `dataset_create_version`, rejecting structured errors even when no exception is raised and recording `remote_ref`, `remote_url`, and `remote_version`.
