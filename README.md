# reprojob

[![PyPI](https://img.shields.io/pypi/v/reprojob)](https://pypi.org/project/reprojob/)
[![Python](https://img.shields.io/pypi/pyversions/reprojob)](https://pypi.org/project/reprojob/)
[![CI](https://github.com/javadzareei/reprojob/actions/workflows/ci.yml/badge.svg)](https://github.com/javadzareei/reprojob/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/javadzareei/reprojob/blob/main/LICENSE)
> Documentation: https://javadzareei.github.io/reprojob/ (built from `docs/`; the site itself is not published yet)

Run a job, get a manifest that proves what ran: hashes of inputs, outputs and environment. Jobs run locally, on a GitHub Actions runner, or offloaded to a free private Kaggle kernel, with no runtime dependencies outside the Python standard library.

![Terminal recording: reprojob runs the smoke job and its manifest shows the exit code, the stdout check and SHA-256 hashes of inputs and results](https://raw.githubusercontent.com/javadzareei/reprojob/main/docs/demo/quickstart.gif)

<sub>A real run of the offline quick start, on made-up data.</sub>

```bash
pip install reprojob
reprojob new train --path src -- python src/train.py   # turn a command you already run into a job
reprojob run train                                     # run it and write manifest.json
```

Run both commands from the root of your own Git repository, with your folder and script in place of `src` and `src/train.py`. Python 3.11.4 or newer, no other packages.

## Why reprojob?

Heavy research scripts and data pipelines frequently outgrow free CI minutes or drift silently across machines. `reprojob` packages each job as a small declarative JSON file and runs it in an isolated working copy with:

- **SHA-256 snapshots** of every input file before execution and every created or changed output file afterward.
- **Structured `manifest.json`** recording the Git commit, dirty status, interpreter, configured package versions, lockfile match status, machine specs, timings, and stdout/stderr digests.
- **Lock-aware byte-exact checks** (`expect_stdout` and `expect_sha256`): checks that compare stdout and output file hashes byte-for-byte against expected values only when the current Python version prefix (e.g. `3.12.`), runtime implementation (e.g. `CPython`), and configured packages match your pinned lockfile — and record mismatches without failing when running in a different environment (such as a Kaggle container).
- **Deterministic offline Kaggle bundles**: packs committed files at `HEAD` plus the `reprojob` runner into a POSIX PAX `tar.gz` archive (fixed timestamps and permissions so identical inputs always produce the same `.tar.gz` hash) embedded inside one self-extracting private kernel script, with asynchronous `submit` and `collect` (exit code `75`, the Unix `EX_TEMPFAIL` convention meaning "still pending — try again later") and full SHA-256 verification before accepting results.
- **Git data branches**: separate Git branches used only to store versioned datasets, extracted cleanly into a local folder via streaming `git archive` without checking them out into your main working tree (removing stale files atomically) and mounted via symlinks by default with zero copy overhead.
- **Verified private dataset publishing**: checks `SHA256SUMS` plus required licence/terms files before mirroring to private Hugging Face datasets — supporting GitHub Actions OIDC Trusted Publishers (short-lived authentication tokens issued automatically by GitHub Actions via OpenID Connect so you can publish without storing a long-lived API secret) — or private Kaggle datasets.

## How the Workflows Fit Together

1. **Local or CI compute (`fetch` + `run`)**: Store versioned datasets on dedicated Git data branches (for example, an orphan branch created with `git switch --orphan my-data`, containing your data files, `README.md`, `LICENSE`, and `SHA256SUMS`). Run `reprojob fetch <job>` to extract declared branches into `data-in/<branch>/`, then `reprojob run <job>` to execute in an isolated working copy.
2. **Verified dataset publishing (`publish verify|hf|kaggle`)**: Verify `SHA256SUMS` and required licence/terms files on a dataset folder or checked-out data branch, then mirror it to a **private** Hugging Face or Kaggle dataset.
3. **Kaggle offload (`kaggle build|submit|status|collect|verify`)**: Offline Kaggle bundles pack only committed files at `HEAD` (capped at `[kaggle].max_bundle_bytes`, default 4 MB) and reject jobs that declare `data_branches`. To use large datasets on Kaggle, first publish the data branch as a private Kaggle dataset with `reprojob publish kaggle`, then attach it in the job spec via `kaggle.dataset_sources` (for example `["your-kaggle-user/my-dataset"]`), which Kaggle mounts under `/kaggle/input/<dataset>/`.

Use Kaggle offload for machine-learning and data-science workloads that comply with its [Acceptable Use Policy](https://www.kaggle.com/aup). Before publishing any dataset, confirm that you have the right to transfer its contents and that your use complies with the destination provider's terms.

## Requirements

- **Python 3.11.4 or newer** (standard library only at runtime — zero third-party runtime dependencies).
- **`git` on `PATH`** (required for `reprojob fetch` and `reprojob kaggle build|submit`; used by `reprojob run` to record `git_commit` and `inputs_dirty`, falling back to `null` if unavailable).
- **Operating systems**: tested in CI on Linux (Ubuntu) and macOS. Windows is meant to work through Python's `pathlib` and `shutil`, but it is not tested in CI yet. Three platform notes:
  - `cpu_model` and `mem_total_mb` in `manifest.json` read Linux `/proc` files and are recorded as `null` on macOS/Windows.
  - When a job exits, `reprojob run` stops what it left running before it records the results. On Linux this includes processes the job started in their own session (for example with `setsid`): such a process is stopped, and because files it was writing may be incomplete, the run ends with a `post_run_error`. If Linux does not allow `reprojob` to adopt such processes (`prctl(PR_SET_CHILD_SUBREAPER)`), the run also ends with a `post_run_error`, because it cannot show that nothing is still running. A run only stops processes it started: those in the job's process group, and those that carry the `REPROJOB_RUN_MARK` variable it adds to the job's environment, so other runs and other children of a program that calls `run()` are left alone. A process that leaves the job's process group and also removes that variable is not stopped. On macOS only the job's own process group is stopped, and on Windows nothing is stopped after the job exits. When a process that was not stopped still has the job's output open 30 seconds later, the run does not wait for it any longer: it records what is there and ends with a `post_run_error`.
  - On Windows, if creating a directory symlink fails without Developer Mode or elevated privileges, `mount_data()` automatically falls back to hard-linking (or copying across devices); you can also pass `--data-mode copy`.
- **Optional extras** (only needed for remote API commands):
  - `pip install "reprojob[kaggle]"` — for `reprojob kaggle submit|status|collect` and `reprojob publish kaggle` (requires a current `kaggle` SDK supporting `KAGGLE_API_TOKEN`).
  - `pip install "reprojob[hf]"` — for `reprojob publish hf`.
  - `pip install -e ".[dev]"` — for `pytest` and `ruff` during local development.

## Quickstart

Cloning and package installation require network access (or a local checkout/wheel); all post-install commands below run offline with no external accounts or network calls.

### 1. Install from a fresh clone

Clone this repository using its Git clone URL, then open the root of the clone in your shell.

```bash
python -m pip install -e .
```

*(Use `python -m pip install -e ".[dev]"` if you also want `pytest` and `ruff`.)*

To turn a command you already run into a job, run it through `reprojob new` from the root of your repository:

```console
$ reprojob new train --path src --path data/train.csv --timeout 30 -- python src/train.py --seed 7
In the command, src/train.py becomes train.py (the job runs in src)
Wrote jobs/train.json
Run it:  reprojob run train
```

Everything after `--` becomes the job's `command`, with a leading `python` or `python3` turned into `{python}`, reprojob's own interpreter. The job runs in the path closest to the root (`--workdir` picks another one), so words of the command that name files inside the paths are rewritten to fit it, and a file outside every path is refused, because the job would not see it; a word like `--data=data/x.csv` is left as it is. Without `--path`, the folders of the repository files named in the command are used. The job file is checked exactly as `reprojob run` checks it before it is written, an existing file is never overwritten, and `--print` writes it to standard output instead.

### 2. List and run the deterministic smoke job

```bash
reprojob run --list --jobs-dir examples/jobs
reprojob run smoke --jobs-dir examples/jobs --out out/reprojob-smoke
cat out/reprojob-smoke/manifest.json
```

*(On Windows PowerShell, use `Get-Content out\reprojob-smoke\manifest.json` instead of `cat`. The `--out` directory must not already exist and be non-empty, and must not lie inside any input `paths` or mounted data directory; omit `--out` to write to a unique timestamped `out/compute/<job>-<utc>-<id>` directory automatically.)*

What this produces:

- `--list` prints both included example jobs (`smoke` and `unit-tests`, both runnable from the repository root with `--jobs-dir examples/jobs`; `unit-tests` runs `reprojob`'s own test suite as a live pytest + JUnit XML example and requires dev dependencies from `pip install -e ".[dev]"`).
- `reprojob run smoke` prints `job smoke: exit 0, ...` and writes:
  - `out/reprojob-smoke/manifest.json` (`"exit_code": 0`, `"stdout_matches_expected": true`)
  - `out/reprojob-smoke/stdout.txt` (`OK count=10 sum_of_squares=385`) and `stderr.txt`
  - `out/reprojob-smoke/results/examples/scripts/summary.json` (copied from the job's working copy because it was newly created)

### 3. Build an offline Kaggle kernel bundle

```bash
reprojob kaggle build smoke --owner your-kaggle-user --out out/kaggle-smoke --jobs-dir examples/jobs
```

- `--owner` is required even offline because Kaggle's `kernel-metadata.json` must record `"id": "<owner>/<slug_prefix>-<job>"` (here `your-kaggle-user/reprojob-smoke`).
- Reads the job specification and repository config from committed `HEAD` (unless `--config` or `REPROJOB_CONFIG` is passed), guaranteeing that `bundle_sha256` and `kernel-metadata.json` always reflect the exact same committed snapshot.
- Writes two files to `out/kaggle-smoke/`:
  - `reprojob_smoke.py` — self-extracting Python script containing the committed files at `HEAD` plus the `reprojob` runner.
  - `kernel-metadata.json` — private Kaggle kernel metadata (`"is_private": true`).
- Prints a JSON summary with `bundle_sha256` and `execution_fingerprint`. Each `kaggle submit` also records a unique submission ID in both the kernel and the receipt (`out/kaggle/receipts/<job>.json` by default). That file always holds the latest receipt; each submission also gets a copy of its own beside it, `<job>.<submission id>.json`, so a second submit never replaces the receipt of a run you have not collected yet. Keep the receipt and pass `--receipt FILE` when collecting from another checkout or CI run. Receipt-based collection checks the ID even when two submissions have identical bundle hashes. With older receipts, submit again to create a receipt with the submission ID.

### 4. Verify the included synthetic example dataset

```bash
reprojob publish verify examples/dataset
```

`examples/dataset/` contains a tiny CC0 synthetic fixture (`sample.csv`, `SHA256SUMS`, `README.md`, and `LICENSE`). Each line of `SHA256SUMS` uses standard `sha256sum` format (`<64-hex-sha256>  <relative-path>`, also accepting `./` prefixes). Expected output:

```json
{
 "files": 4,
 "listed": 1,
 "sidecar_checksums": 0,
 "bytes": 801,
 "sha256sums_sha256": "..."
}
```

### Proving a result

Re-verify any local run directory against its `manifest.json`, generate an in-toto v1 statement for GitHub Artifact Attestations, or compare two runs:

```bash
reprojob verify out/reprojob-smoke
reprojob attest out/reprojob-smoke
reprojob diff out/run-a out/run-b
```

In CI, [compute.yml](examples/workflows/compute.yml) runs your code in one job and signs in a second one, which passes `attestation.predicate.json` and the result files to `actions/attest`, so anyone can later check a downloaded file with `gh attestation verify`. See [Signed provenance and attestations](docs/attestation.md) for the predicate format, redaction flags, and verification steps.

## CLI Reference

Run `reprojob --version` to print the installed version, or `reprojob <subcommand> --help` for full option help.

| Command | Flags | Purpose |
|---|---|---|
| `reprojob --version` | — | Print the installed `reprojob` version and exit |
| `reprojob new JOB` | `--path PATH` (repeatable), `--workdir DIR`, `--timeout MINUTES`, `--description TEXT`, `--print`, `--root DIR`, `--jobs-dir DIR`, `--config FILE`, `-- COMMAND...` | Write a validated job file from a command line, without overwriting or following symlinks |
| `reprojob run [JOB]` | `--list`, `--root DIR`, `--jobs-dir DIR`, `--config FILE`, `--out DIR`, `--keep-work`, `--data-mode {symlink,hardlink,copy}`, `--timeout-grace-seconds SEC`, `--strict` | List or execute a named compute job in an isolated working copy (default `--out`: `<root>/out/compute/<job>-<utc>-<id>`); with `--strict` a run that cannot show it matched `[lock]` exits `4` |
| `reprojob verify DIR` | `--json`, `--strict` | Verify a local run directory against its `manifest.json` (`results/`, `stdout.txt`, `stderr.txt`, and `inputs` listing) |
| `reprojob attest DIR` | `--include-host-env`, `--strict`, `--json` | Verify a run directory and write deterministic `attestation.intoto.json` and `attestation.predicate.json` files |
| `reprojob diff MANIFEST_A MANIFEST_B` | `--json` | Compare what two manifests recorded (exits `0` if results and stdout match, `1` if they differ); it does not read the result files, so run `reprojob verify` on both first |
| `reprojob fetch JOB` | `--root DIR`, `--jobs-dir DIR`, `--config FILE`, `--remote NAME` | Fetch a job's configured Git data branches by resolved commit SHA and write content inventories under `<data_dir>/.reprojob-inventories/` |
| `reprojob kaggle build JOB` | `--owner USER` (req), `--out DIR` (req), `--root DIR`, `--jobs-dir DIR`, `--config FILE` | Build a deterministic offline Kaggle kernel folder from committed `HEAD` |
| `reprojob kaggle submit JOB` | `--root DIR`, `--jobs-dir DIR`, `--config FILE`, `--receipt FILE` | Build and push a private Kaggle kernel and save a submit receipt (default `out/kaggle/receipts/<job>.json`, with a copy per submission beside it) |
| `reprojob kaggle status JOB` | `--root DIR`, `--jobs-dir DIR`, `--config FILE` | Check the current execution state of a Kaggle kernel |
| `reprojob kaggle collect JOB` | `--out DIR` (req), `--expect-bundle SHA`, `--receipt FILE`, `--allow-unbound`, `--strict`, `--root DIR`, `--jobs-dir DIR`, `--config FILE` | Download outputs into an empty staging dir, verify against the submit receipt (or `--expect-bundle`), and install into `--out` (exits `75` if pending; for a failed kernel it saves the log there as `kaggle-log.txt`) |
| `reprojob kaggle verify DIR` | `--expect-bundle SHA`, `--receipt FILE`, `--result-dir NAME`, `--strict` | Verify an already-downloaded Kaggle output directory (marks unbound inspection with `"unbound": true`) |
| `reprojob publish verify DIR` | `--root DIR`, `--config FILE`, `--require-file PATH` (repeatable), `--sidecar-suffix SUFFIX` | Verify `SHA256SUMS`, required licence/terms files, and optional sidecar checksums |
| `reprojob publish hf DIR` | `--dataset NAME` or `--branch BRANCH`, `--commit SHA` (req), `--namespace USER_OR_ORG`, `--source LABEL`, `--root DIR`, `--config FILE` | Mirror verified files to a private Hugging Face dataset |
| `reprojob publish kaggle DIR` | `--dataset NAME` or `--branch BRANCH`, `--commit SHA` (req), `--source LABEL`, `--root DIR`, `--config FILE` | Mirror verified files to a private Kaggle dataset (checking SDK return status) |

## Configuration, Lockfile Format, and Limits

When `--config` is not passed, `reprojob` loads configuration in order: `BUNDLE_INFO.json` (only inside an extracted Kaggle bundle, not in a folder with a `.git`) -> `REPROJOB_CONFIG` -> `<root>/reprojob.toml` -> `<root>/reprojob.json` -> `[tool.reprojob]` in `<root>/pyproject.toml` -> built-in defaults. Files that reprojob finds by itself (`BUNDLE_INFO.json`, `reprojob.toml`, `reprojob.json`) must not be symlinks, and a symlinked `pyproject.toml` is skipped; a file passed with `--config` or `REPROJOB_CONFIG` may be a symlink.

See [`examples/reprojob.toml`](examples/reprojob.toml) for a complete template:

- `jobs_dir`: directory containing `<job>.json` specs (default: `jobs`).
- `timeout_grace_seconds`: seconds to wait on POSIX after sending `SIGTERM` on timeout before sending `SIGKILL` (default: `5.0`, `0`–`3600`). Can also be overridden per job in `<job>.json` or per run via `--timeout-grace-seconds`.
- `[lock]`: optional `file`, `python_prefix` (e.g. `"3.12."`), `implementation` (default: `"CPython"`), and `packages` list checked for exact-match enforcement.
  - **Lockfile format**: `[lock].file` must exist on disk when configured (missing lockfiles exit `2`) and parses plain `requirements.lock` / `requirements.txt` lines starting with `<package>==<version>` or `<package>[extras]==<version>` (normalizing names per PEP 503; blank lines, `#` comments, and `--hash=...` continuation lines are ignored). Every package listed in `lock.packages` must have an exact pin in the lockfile to satisfy `matches_lock`; with no `lock.packages`, every pinned package is checked. `lock.packages` without `lock.file` is a config error. `uv.lock`, `poetry.lock`, and PEP 508 environment-marker evaluation are not parsed yet.
- `[data]`:
  - `dir`: local extraction folder (default: `data-in`).
  - `ref_prefix`: private local Git ref namespace where fetched data branches are stored so they stay separate from normal `refs/heads/*` branches (default: `refs/reprojob-data`).
  - `remote`: Git remote name (default: `origin`; cannot start with `-`).
  - `mode`: `"symlink"` (default), `"hardlink"`, or `"copy"`.
  - `allowed_branches`: explicit allowlist of data branch names jobs may request.
  - `[data.refs]`: optional table mapping a logical branch name to a full remote Git ref (e.g. `sample-data = "refs/tags/v1.0"`; defaults to `refs/heads/<branch>` when omitted; keys listed here are also allowed). Each value must start with `refs/` and use only letters, digits, `.`, `_`, `-` and `/`, with no `..`, empty parts, parts starting with `.`, or parts ending in `.lock`.
- `[kaggle]`:
  - `slug_prefix`: prefix added to the URL-safe Kaggle kernel identifier, forming `<owner>/<slug_prefix>-<job>` (default: `reprojob`).
  - `result_dir`: subfolder written under `/kaggle/working/` (default: `reprojob-result`).
  - `max_bundle_bytes`: maximum compressed bundle size in bytes (default: `4000000`, ~4 MB).
  - `enable_gpu`, `enable_tpu`, `enable_internet`: booleans (all `false` by default).
- `[publish]`:
  - `[publish.datasets]`: maps Git data branch names to private dataset slugs on Hugging Face or Kaggle (used with `--branch`).
  - `required_files`: safe relative files that must exist at the top of the dataset folder (default: `["README.md", "LICENSE"]`).
  - `meta_files` / `meta_dirs`: safe relative metadata files or folders permitted in the dataset directory without being listed in `SHA256SUMS`.
  - `sidecar_suffix`: optional extension for companion checksum files (for example `".CHECKSUM"`, matching `<sha256>  <filename>` or `<sha256> *<filename>`, including filenames with spaces) verified alongside data files.
  - `hf_namespace`: Hugging Face user or organisation namespace (required for OIDC Trusted Publisher token scoping).
  - `source`: human-readable source repository label (e.g. `"your-org/your-repo"`) recorded in `publish-metadata.json` and dataset descriptions (falls back to `GITHUB_REPOSITORY`).

### Core Limits

- **Job name**: must match `^[a-z0-9][a-z0-9-]{0,40}$`.
- **`timeout_minutes`**: integer from `1` to `720` (12 hours).
- **`timeout_grace_seconds`**: optional float/int from `0` to `3600` (default `5.0` from config); on timeout on POSIX, `reprojob` sends `SIGTERM` to the job's process group, waits up to this grace period so the job can flush output, and then sends `SIGKILL`. On Kaggle, set `kaggle.timeout_minutes` higher than `timeout_minutes` plus the grace period so Kaggle does not stop the kernel during the grace period.
- **`workdir`**: must name a safe relative **directory** inside one of `paths` (not a regular file) and **cannot** be `.` (because `safe_relpath` rejects `.`). If a tool expects to run at the repository root, set `workdir` to a subfolder inside `paths` and change directory to `..`, as shown in [`examples/jobs/unit-tests.json`](examples/jobs/unit-tests.json).
- **`results_exclude`**: uses Python's `fnmatch.fnmatch` against relative POSIX output paths (so `*` matches across `/` path separators and case sensitivity follows the host OS). Any path declared in `expect_sha256` cannot also match a pattern in `results_exclude` (conflicting specs are rejected with exit `2`).
- **Kaggle kernel slug and title**: `<slug_prefix>-<job>` (and the generated kernel title) must be `5` to `50` characters.
- **Job output**: `reprojob run` keeps at most 256 MiB of each of `stdout.txt` and `stderr.txt`. The rest is dropped, `manifest.json` records `output_truncated: true`, and `expect_stdout` counts as a mismatch. If a log cannot be written, for example on a full disk, the job still runs to its own end; `post_run_error` in the manifest gives the reason and `reprojob run` exits `2`.
- **Kaggle bundle size**: capped at `kaggle.max_bundle_bytes` (default `4_000_000` bytes).
- **Dataset commit**: `reprojob publish hf|kaggle --commit` requires a full 40-character lower-case hex Git SHA.

## Environment Variables and Credentials

| Variable | Used by | Purpose |
|---|---|---|
| `REPROJOB_CONFIG` | all commands | Path to a `reprojob.toml`, `reprojob.json`, or `pyproject.toml` (`[tool.reprojob]`) file (used when `--config` is omitted) |
| `REPROJOB_BACKEND` | `run` (set automatically in Kaggle bundles) | Backend label stored in `manifest.json["environment"]["backend"]` (default: `"local"`) |
| `REPROJOB_GIT_CONFIG` | `fetch`, `run`, `kaggle` | Set to `inherit` to let reprojob's Git commands read your system and global Git config (ignored by default) |
| `REPROJOB_GIT_TOKEN` | `fetch` | GitHub access token passed via `GIT_CONFIG_*` HTTP header (never CLI args) for private data branches |
| `GH_TOKEN` | `fetch` (and `datapub.yml`) | Fallback GitHub token for `fetch` when `REPROJOB_GIT_TOKEN` is unset |
| `REPROJOB_KAGGLE_WORKING` | generated Kaggle script | Overrides `/kaggle/working` when testing a built Kaggle script locally |
| `KAGGLE_API_TOKEN` | `kaggle submit\|status\|collect`, `publish kaggle` | Required Kaggle API token (see setup note below) |
| `REPROJOB_HF_NAMESPACE` | `publish hf` | Fallback Hugging Face user/org namespace when `--namespace` and `[publish].hf_namespace` are unset |
| `REPROJOB_HF_TOKEN` | `publish hf` | Fallback Hugging Face token when OIDC Trusted Publisher auth is unavailable (preferred over `HF_TOKEN`) |
| `HF_TOKEN` | `publish hf` | Secondary fallback Hugging Face token |
| `ACTIONS_ID_TOKEN_REQUEST_URL`, `ACTIONS_ID_TOKEN_REQUEST_TOKEN` | `publish hf` | Set automatically by GitHub Actions when a job has `permissions: id-token: write`; exchanged for a short-lived Trusted Publisher token |
| `GITHUB_REPOSITORY`, `GITHUB_RUN_ID`, `CODESPACE_NAME` | `run`, `publish` | Standard platform metadata recorded in `manifest.json` and `publish-metadata.json` |

### Credential Setup Notes

- **Kaggle (`KAGGLE_API_TOKEN`)**: Generate an API token in Kaggle Account Settings and export `KAGGLE_API_TOKEN` (or store it as a GitHub Actions secret). `reprojob` explicitly checks `KAGGLE_API_TOKEN` and refuses to run without it — legacy `KAGGLE_USERNAME`/`KAGGLE_KEY` or `~/.kaggle/kaggle.json` alone are **not** accepted unless `KAGGLE_API_TOKEN` is set.
- **Hugging Face OIDC Trusted Publishers (recommended on GitHub Actions)**:
  1. Create the **private** dataset repository on Hugging Face first (OIDC Trusted Publisher tokens are repo-scoped, so `reprojob publish hf` skips `create_repo` and `create_tag` under OIDC auth).
  2. In that dataset's **Settings -> Trusted Publishers**, register your GitHub repository and workflow filename (e.g. `datapub.yml`).
  3. Grant `permissions: id-token: write` in the workflow job (see [`examples/workflows/datapub.yml`](examples/workflows/datapub.yml)) and set `[publish].hf_namespace` or `REPROJOB_HF_NAMESPACE`. Without a namespace, `publish hf` warns and uses the token from the environment instead.
  4. If OIDC exchange fails or you run locally, `reprojob` falls back to `REPROJOB_HF_TOKEN` or `HF_TOKEN` (which can also create missing private repos and tags).

## Exit Codes

| Exit code | Meaning |
|---|---|
| `0` | Success (all enforced checks passed) |
| `1` | Verification failure (`verify`, `attest`, `kaggle verify`, `publish verify`), `diff` mismatch (results or stdout differ), or Kaggle/publish runtime error |
| `2` | Invalid CLI usage, bad job spec or config, missing configured lockfile, symlinked/unsafe inputs, non-empty `--out` directory, or Git error; also a run that failed after the job ended (`post_run_error` in `manifest.json`, which `verify`, `attest`, and `kaggle collect/verify` report the same way) or `diff` manifests missing `stdout_sha256` |
| `3` | Job exited `0`, but `expect_stdout` or `expect_sha256` differed under a matching lock (`exact_checks_enforced: true`); with `--strict` on `verify`, `attest`, or `kaggle collect/verify`, also when the lock did not match or exact checks differed without being enforced |
| `4` | With `reprojob run --strict`: the job exited `0`, but no `lock.file` is configured, `command[0]` is not a Python, the interpreter could not be probed or looks different to the job, or the Python prefix, the implementation or a checked package version differs from the lock. `strict_lock_problems` in `manifest.json` lists what differed. The job's own failure, a timeout and `2` come first |
| `75` | Kaggle kernel is still queued or running (`EX_TEMPFAIL` — run `reprojob kaggle collect` again later) |
| `124` | Job exceeded `timeout_minutes` (on POSIX, sends `SIGTERM` to the job's process group and waits `timeout_grace_seconds` before `SIGKILL`). A job can return `124` itself; `timed_out: true` in `manifest.json` marks a real timeout |
| `126` | `command[0]` was found but could not be started: no execute permission, not a valid executable (`Exec format error`), or any other reason the system gives except "not found". `launch_error` in `manifest.json` gives the reason; `verify` and `attest` then exit `2`, and `kaggle collect/verify` exit `126` with the reason (`2` if a downloaded manifest says `0`) |
| `127` | `command[0]` was not found, or the interpreter that its first line names was not found; `launch_error` in `manifest.json` says so, and the commands that read the run treat it as for `126` |
| *other* | The compute job's own non-zero exit code; a job killed by signal N exits `128 + N` (for example `137` for `SIGKILL`) and `manifest.json` records N in `signal`. A job that returns `126` or `127` itself has `launch_error: null` |

## Security Notes

- **Not a sandbox or container**: `reprojob run` isolates only the working directory (`<out>/work`). The job runs as your current OS user with your environment, network, and filesystem permissions.
- **Never put secrets in job `env`**: `reprojob run` writes `job_spec` (including its `env` map) verbatim into `manifest.json`. Pass credentials via process environment variables or CI secrets, never in `<job>.json`.
- **A job inherits only an allow-list of variables**: `PATH`, `HOME`, user and shell names, locale (`LANG`, `LC_*`, `TZ`), temp directories, Python settings (`PYTHONPATH`, `PYTHONHASHSEED`, `VIRTUAL_ENV`, ...), CA bundle paths, thread counts (`OMP_NUM_THREADS`, ...), `CUDA_VISIBLE_DEVICES` and Windows system variables. Anything else, such as `GH_TOKEN`, `KAGGLE_API_TOKEN`, `HF_TOKEN` or proxy and package-index settings (`HTTPS_PROXY`, `NO_PROXY`, `PIP_INDEX_URL`, ...), reaches the job only if its `pass_env` list names it (for example `"pass_env": ["MY_API_TOKEN"]`). Proxy and index URLs are left out on purpose because they can hold a password. `pass_env` holds names only, so the values never appear in `manifest.json`.
- **Git config**: reprojob's own Git commands ignore system and global Git config, and config passed in through `GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_<n>`/`GIT_CONFIG_VALUE_<n>` or `GIT_CONFIG_PARAMETERS`, and never run a configured file system monitor or the `ext::` transport. Private data branches are fetched with `REPROJOB_GIT_TOKEN` or `GH_TOKEN`; set `REPROJOB_GIT_CONFIG=inherit` if you rely on a credential helper or `safe.directory` in your global config.
- **Symlinks in outputs**: a symlink the job leaves in `work/` is listed under `result_symlinks` in `manifest.json` with its target, and is never followed or copied into `results/`.
- **Symlink rejection**: `reprojob run` rejects symlinks in declared input `paths` (and `mount_data` rejects symlinks escaping the fetched data tree), `reprojob kaggle build` rejects committed symlinks (`120000`), and `reprojob kaggle verify` / `reprojob publish verify` reject symlinks before resolving paths.
- **Data-branch mounts and content inventories**: `reprojob fetch` archives the resolved commit SHA and writes a SHA-256 content inventory; `reprojob run` verifies mounted data against that inventory before mounting and re-verifies shared sources after execution. `reprojob fetch` clears the write bits on fetched files and, except on Windows, on their folders. A job that tries to change, delete, add or rename something through the default `symlink` mount gets a permission error; with `hardlink` the folders are the run's own, but the shared files stay read-only. A job running as root ignores these bits. For such a job, and for one that has to write into its data paths, pass `--data-mode copy` (or set `data_mode = "copy"`), which gives it a private, writable copy. To delete fetched data by hand, or with `git clean`, first run `chmod -R u+w data-in`; a new `reprojob fetch` replaces it without that. When a data branch carries a top-level `SHA256SUMS`, `fetch` refuses it unless every listed file matches. On POSIX a run holds a shared lock on the data directory, so a `fetch` started during a run waits for it; Windows has no shared locks, so avoid fetching while a job runs there.
- **Kaggle result isolation and receipt binding**: `reprojob kaggle collect` requires a fresh empty `--out` directory (only the `kaggle-log.txt` of an earlier failed kernel may be there, and a verified result replaces it), downloads into a clean staging directory, refuses empty downloads or unlisted files under `results/`, reconciles `kaggle_bootstrap.json` with `manifest.json`, and checks the submission ID against the receipt. Where the Kaggle SDK supports versioned kernel refs, collection requests the version recorded in the receipt. Otherwise `collect` says so and downloads the latest version, which must still match the receipt. Use the receipt to identify a specific execution. `--expect-bundle` alone does not identify an execution, and `--allow-unbound` enables inspection without either check. Past that binding, `collect` trusts what the kernel wrote: it checks that the files match the kernel's own `manifest.json`, not that the job computed them honestly. Kaggle attaches the current version of each `kaggle.dataset_sources` dataset when the kernel runs, and its API does not report which version, so reprojob records dataset sources by name only.
- **OIDC redirect guard**: `reprojob publish hf` requires `https://` URLs and refuses HTTP redirects on credentialed OIDC token exchange calls.
- See [SECURITY.md](SECURITY.md) for private vulnerability reporting and [docs/DESIGN.md](docs/DESIGN.md) for path safety, symlink rejection, SHA-256 verification, and private-only dataset guards.

## Troubleshooting

- **`matches_lock: false` and `exact_checks_enforced: false`**: Your Python prefix, implementation, or checked package versions differ from `[lock]`. `reprojob` still runs the job and records exact-check outcomes in `manifest.json`, without failing with exit `3`. Inspect `manifest.json["environment"]` to see which version differed.
- **Exit code `4` (`strict lock check failed: ...`)**: You ran `reprojob run --strict`, and the run cannot show that it used the locked runtime. The words after the colon, also in `manifest.json["strict_lock_problems"]`, say why: `no_lock_file`, `interpreter_unknown` (`command[0]` is a shell, `uv`, `make` or another program that is not a Python, so the job's interpreter cannot be checked; start the command with `{python}` or a Python path), `interpreter_probe_failed`, `interpreter_mismatch` (something on the job's `PYTHONPATH`, usually a module named `platform`, makes the job see another Python than the one it runs on; `environment.python_seen_by_job` holds what it sees), `python`, `implementation`, `no_checked_packages` or `package:<name>`. The Python version is compared only when `lock.python_prefix` is set.
- **Exit code `3` (`output differs from expect_stdout or expect_sha256`)**: Your runtime matches the lock (or no lock is configured), so exact checks are enforced. Compare `<out>/stdout.txt` against `expect_stdout` and inspect `manifest.json["expected_sha256"]`.
  On Windows, a program may write CRLF where Linux writes LF. These are different bytes even if the text looks identical. The example dataset disables Git line-ending conversion so its checksums survive checkout. For your own cross-platform jobs, mark byte-sensitive fixtures with `-text` in `.gitattributes` and make the producing program write the same bytes on each system. If stdout differs only in CRLF/LF line endings, the run reports that explicitly.
- **`verify: warning: ...` on `reprojob kaggle collect` or `verify`**: The job exited `0`, but the kernel did not match the lock, or `expect_stdout` / `expect_sha256` differed without being enforced. A Kaggle container rarely matches a local lock, so this is a warning by default; pass `--strict` to make it exit `3`.
- **Exit code `75` on `reprojob kaggle collect`**: Normal — the Kaggle kernel is still `queued`, `running`, or `new_script`. Wait and re-run `collect` later (the [example compute workflow](examples/workflows/compute.yml) collects using the `submit_run_id` of the workflow run that saved the receipt and treats `75` as a non-fatal notice).
- **`no submit receipt found` or `submit receipt is for commit ...` on `reprojob kaggle collect`**: `collect` refuses unbound or stale runs by default. Re-run `reprojob kaggle submit`, pass `--receipt <file>` / `--expect-bundle <sha>`, or pass `--allow-unbound` explicitly.
- **`contents do not match its fetched inventory` / `has no content inventory`**: A mounted data branch directory was modified after `fetch` or created without an inventory; re-run `reprojob fetch <job>`.
- **`not committed at HEAD: [...]` or `uncommitted_changes: true` on `kaggle build|submit`**: Kaggle bundles pack only committed files at `HEAD` via `git show`. Commit your job spec, config, and input paths first, and make sure `--root` points to the Git repository root and `--jobs-dir` points to your jobs folder.
- **`bundle is ... bytes, more than ...`**: The compressed bundle exceeded `[kaggle].max_bundle_bytes` (default 4 MB). Narrow `paths`, move data out of Git into a private Kaggle dataset (`reprojob publish kaggle` + `kaggle.dataset_sources`), or raise `max_bundle_bytes` in `reprojob.toml`.
- **`output directory ... is not empty`**: `reprojob run` and `reprojob kaggle collect` refuse to overwrite previous results, and `reprojob kaggle build` writes only to a new or empty folder or over an earlier build of the same kernel. Remove the folder, choose a fresh `--out`, or omit `--out` on `reprojob run` for a unique timestamped folder.
- **Windows symlink errors**: `mount_data()` automatically falls back to hardlinks/copies when `Path.symlink_to` raises `OSError`, or you can pass `--data-mode copy` explicitly.
- **A job can no longer see a token or setting it used to read from the environment**: jobs inherit only an allow-list of variables. Add the names the job needs to its `pass_env` list.
- **`git_commit: null` or `fetch` fails with `dubious ownership` or an authentication error**: reprojob ignores your global Git config, including `safe.directory` and credential helpers. Fetch private data with `REPROJOB_GIT_TOKEN` or `GH_TOKEN`, or set `REPROJOB_GIT_CONFIG=inherit`.
- **`KAGGLE_API_TOKEN is not set`**: Export `KAGGLE_API_TOKEN` in your environment; `~/.kaggle/kaggle.json` alone is not read by `reprojob`.

## Documentation

- [Architecture, schemas, and security invariants](docs/DESIGN.md)
- [Signed provenance and attestations](docs/attestation.md)
- [Contributing guide](CONTRIBUTING.md)
- [Security policy](SECURITY.md)
- [Roadmap and good first issues](ROADMAP.md)
- [Example specs, dataset, and GitHub Actions templates](examples/)

## Contributing

New here? Pick an issue nobody is working on yet:

- [Good first issues nobody has opened a pull request for yet](https://github.com/javadzareei/reprojob/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22good%20first%20issue%22%20-linked%3Apr).
  If one doesn't say which code to change or how to check the result, ask in a comment.
- [Help wanted](https://github.com/javadzareei/reprojob/issues?q=is%3Aissue%20is%3Aopen%20label%3A%22help%20wanted%22%20-linked%3Apr): larger tasks. Please comment with your plan before
  you start.

Comment on the issue before you start so two people don't work on the same change. See
[CONTRIBUTING.md](CONTRIBUTING.md) for setup and checks, and report security problems as described in
[SECURITY.md](SECURITY.md), not in a public issue. Merged pull requests from contributors are credited to their
authors in the GitHub release notes.

## AI use

AI coding agents helped write the code, documentation, and tests. People and other AI reviewers reviewed the work. The MIT licence provides the software without warranty.

## Licence

MIT — see [LICENSE](LICENSE).
