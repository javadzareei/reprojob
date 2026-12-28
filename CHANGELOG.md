# Changelog

## Unreleased

## 0.4.1 (2026-12-28)

Three fixes to 0.4.0. No job file has to be changed when you upgrade, but two results can differ:

- **A run can now fail where it passed before**: when a process that the job left behind kept the job's output open for more than 30 seconds. The run used to wait for it; now it ends with `2`.
- **A job with `-I`, `-E` or `-S` no longer matches its lock** when a locked package is only where that option makes Python not look (see the first entry below). `run --strict` then ends with `4`. Without `--strict`, `expect_stdout` and `expect_sha256` are then not enforced, so a run that ended with `3` can end with `0`; the output of `run` and `exact_checks_enforced` in the manifest say so.

- `reprojob run --strict` no longer refuses a job that starts Python with `-I` or `-E` because of a module on its `PYTHONPATH`. Both the check of what the job sees and the package check now start Python with the job's own `-E`, `-I`, `-P`, `-s` and `-S`, so a package that only `PYTHONPATH` has does not count for a job with `-I` or `-E`, and nothing from site-packages counts for one with `-S`.
- `reprojob diff` shows when two jobs saw different Pythons (`environment.python_seen_by_job`), in the text and with `--json`. Before, it printed `environment: same`.
- `reprojob run` no longer waits without end for a process that the job left behind in its own session and that keeps the job's output open, where such a process is not stopped (macOS, Windows). It stops reading 30 seconds after the job ended, records what is there, and ends with a `post_run_error`. On Windows, a reading thread stays in the calling program until that process ends.

## 0.4.0 (2026-12-28)

A job can no longer change which Python its own record names, a new command writes job files for you, and a run stops what the job left behind. Things that can behave differently after the upgrade:

- **A run can now fail where it passed before**: when a job left a process running in a session of its own (Linux), when `--strict` finds that the job saw another Python, and when a program could not be started (see the entries below).
- A job that times out gets `SIGTERM` and 5 seconds before `SIGKILL`. Set `timeout_grace_seconds` to `0` for the old behaviour.
- `manifest.json` has new keys; `verify` reads manifests of earlier versions as before. As with every new version, `kaggle build` gives the same job a new `bundle_sha256`.

- Security: a file on the job's `PYTHONPATH`, such as a `platform.py`, and a library in its `LD_PRELOAD` can no longer change the `python` and `implementation` that `manifest.json` records and `reprojob attest` signs. They now come from an isolated run of the interpreter. When Python code on the job's path makes it see another Python, the new key `environment.python_seen_by_job` holds what it sees, `run --strict` ends with `4` (`interpreter_mismatch`), and `verify` and `attest` warn. This holds for a job that starts with `{python}`. A job that names another command, such as `python3`, still decides which program answers, for example with a `PATH` in its `env`, and that program can name any version. A manifest of 0.3.0 or earlier can hold a wrong version if the job set `PYTHONPATH`, `LD_PRELOAD` or `PATH`: run the job again if you rely on it. An interpreter that needs `PYTHONHOME` is now recorded as `null`, so its lock check fails.
- `reprojob new JOB -- COMMAND...` writes a checked job file from a command line, fitted to the job's working folder, without overwriting files or following symlinks. Thanks to [@dantebo3010](https://github.com/dantebo3010).
- `reprojob run` stops processes that a job left running in their own session on Linux, and fails the run when it had to. Results are hashed as they are copied, and inputs that changed while they were copied are marked as changed.
- On a timeout on Linux and macOS, the job gets `SIGTERM` and time to finish (`timeout_grace_seconds`, 5 seconds by default) before `SIGKILL` ([#11](https://github.com/javadzareei/reprojob/issues/11), by [@Margish-sojitra](https://github.com/Margish-sojitra)).
- `reprojob run` exits `126` when the job's command was found but could not be started (for example `Exec format error`), instead of `2`, and records the reason in `launch_error`. `verify` and `attest` treat such a run, and one whose command was not found, as failed ([#9](https://github.com/javadzareei/reprojob/issues/9)).
- `reprojob run` says so when stdout differs from the expected file only in its line endings, CRLF or LF. Thanks to [@KaranDev316](https://github.com/KaranDev316).

## 0.3.0 (2026-12-24)

You can now check a finished run again, compare two runs, and sign results on GitHub so that others can see where they came from. Nothing has to be changed when you upgrade. `manifest.json` has two new keys, `strict` and `strict_lock_problems`. As with every new version, `kaggle build` gives the same job a new `bundle_sha256`, because the bundle contains reprojob itself; 0.3.0 still collects and verifies kernels that 0.2.2 submitted.

- `reprojob verify DIR` checks the results, the logs and the list of inputs of a finished run against its `manifest.json`. Thanks to @Margish-sojitra.
- `reprojob diff A B` compares two runs: exit code, environment, commit, inputs, results, logs, checks and time. It exits `1` when the results or stdout differ. It compares what the two manifests recorded, not the files as they are now, so run `reprojob verify` on both first. Thanks to @Margish-sojitra.
- `reprojob attest DIR` verifies a run and writes a statement about it that GitHub Artifact Attestations can sign. Paths, the interpreter and other details of the host are replaced by hashes unless you pass `--include-host-env`. The example workflow [compute.yml](examples/workflows/compute.yml) signs in a job of its own that runs none of your code; [docs/attestation.md](docs/attestation.md) says what a signature proves and what it does not. Thanks to @Margish-sojitra.
- `reprojob run --strict` ends with exit code `4` when the job succeeded but the run cannot show that it matched its lock, so CI can stop there. `strict_lock_problems` in the manifest names the reasons ([#5](https://github.com/javadzareei/reprojob/issues/5)).

## 0.2.2 (2026-12-22)

Fixes for jobs that could use the wrong settings or lose data, and for the record of a run. Two things to know when you upgrade: folders of fetched data are read-only now, so run `chmod -R u+w data-in` before you delete them by hand, and `kaggle build` refuses a folder that holds other files.

- A `BUNDLE_INFO.json` left in a Git checkout no longer replaces the project's own configuration; it is used only in an extracted bundle.
- Folders of fetched data are read-only too, so a job cannot delete, add or replace shared files. A `copy` mount is writable.
- `kaggle submit` keeps the receipt of every submission: each one is also written to `<job>.<submission id>.json` beside the latest `<job>.json`, and an unusable receipt path is refused before the kernel is pushed.
- `kaggle collect` can reuse a folder that holds only the log of an earlier failed kernel, and a failed collect no longer writes into a folder with other files. `kaggle build` refuses a folder that holds anything but an earlier build of the same kernel.
- The job manifest records empty directories that a job creates or removes.
- A job that overrides only `lock.packages` is accepted when the project configuration names the lock file.
- `reprojob publish` reports a missing `huggingface_hub` and failures of the Hugging Face or Kaggle SDK as one `::error::` line instead of a traceback.
- On Windows, a fetch that cannot get the data lock names the lock file and says that another fetch may hold it.

## 0.2.1 (2026-12-22)

Three fixes to what the manifest says about a run. If a script reads `exit_code`, note the change for jobs killed by a signal.

- A job killed by a signal now exits 128 + N, and the new `signal` field in the manifest records N. Before, the manifest held -N and the command exited with another number. `kaggle collect` and `kaggle verify` accept such runs, and runs with a `post_run_error`, instead of reporting them as inconsistent.
- `reprojob run` checks lock package versions with the job's own Python and environment (`PYTHONPATH`, user site-packages, venv interpreter), so the manifest records the versions the job actually imported.
- A job whose output log cannot be written (for example on a full disk) runs to its own end, and the manifest gives the reason in `post_run_error`, instead of hanging until the timeout.
- The PyPI page links to the repository, issues and changelog.
- The package version is set in one place, `reprojob/__init__.py`; `pyproject.toml` reads it at build time.
- CI pins every GitHub Action to a commit, checks out without saved credentials, lints the workflows with zizmor, reports test coverage, and runs the test suite on macOS as well as Linux.

## 0.2.0 (2026-12-18)

- Runs in Git repositories with no commits record `git_commit: null` rather than `HEAD`; Git commit metadata must be a successful full lowercase SHA-1 or SHA-256 object ID.
- reprojob needs Python 3.11.4 or later, the first version with `tarfile.data_filter`, and a source checkout on an older Python stops before it stages anything or starts `git archive`. No unfiltered extraction path is used.
- `reprojob fetch` errors include Git's own message, and Git calls time out (300 seconds for `fetch` and `archive`, 60 for `rev-parse`) instead of waiting forever on a hung remote.
- A multi-line checksum sidecar verifies the row for the named file: exactly one row must match its name and digest. A malformed row, duplicate name, missing target or wrong digest still fails.
- `publish hf` checks both Trusted Publisher token fields and falls back when the response is malformed. If tagging fails after an upload, the error names the uploaded dataset and the tag. Kaggle SDK failures are reported without printing response bodies.
- `publish kaggle` reports `remote_version` as `null` when the Kaggle SDK response has no version, instead of the version from before the upload.
- The `kaggle` extra also installs `six`. kaggle 2.2.5 imports it without listing it as a dependency, and python-dateutil 4 no longer brings it in, so `pip install "reprojob[kaggle]"` in a new environment gave a kaggle package that could not be imported. When the kaggle package cannot be imported, reprojob now says so and names the missing module, instead of `Kaggle authentication failed (ModuleNotFoundError)` (`kaggle` commands) or a traceback (`publish kaggle`). CI now installs both extras in a fresh environment and imports them.
- `manifest.json` records the job's `PYTHONPATH` and `PYTHONHASHSEED` under `environment.job_python_env` (`null` when not set), since both change what a job imports or how it hashes.
- `reprojob fetch` clears the write bits on fetched data files, so a job cannot change shared data through a `symlink` or `hardlink` mount by accident (a job running as root still can).
- Configuration that reprojob finds by itself (`BUNDLE_INFO.json`, `reprojob.toml`, `reprojob.json`) is no longer read through a symlink, and a symlinked `pyproject.toml` is skipped. A file passed with `--config` or `REPROJOB_CONFIG` may still be a symlink.
- `kaggle collect` says when the installed `kaggle` package cannot ask for the submitted kernel version and the latest version is collected instead.
- `reprojob fetch` checks a data branch against its top-level `SHA256SUMS`, when it has one: every listed file must be there with the listed SHA-256, or the fetch stops and the old data stays. Files the list does not name are still allowed.
- `reprojob run` keeps at most 256 MiB of each of the job's `stdout` and `stderr`; the rest is read and dropped. The new `output_truncated` manifest field says when this happened, `stderr.txt` notes it, and `expect_stdout` then counts as a mismatch.
- An error after the job ends (data that no longer matches its inventory, or a failure while recording results) still writes `manifest.json` with the job's exit code and the new `post_run_error` field, then exits `2` and names the kept manifest.
- On POSIX, a run holds a shared lock on the data directory while it mounts, runs and re-checks fetched data, so `reprojob fetch` waits instead of replacing data under a running job. Windows has no shared locks, so there only `fetch` takes the lock.
- `expect_sha256` can name a file inside mounted data (for example `data-in/my-data/input.csv`). Before, such a file was left out of the result snapshot and always counted as a mismatch.
- The docs say what `kaggle collect` trusts: apart from the bundle and receipt binding, it trusts the manifest the kernel wrote, and Kaggle dataset sources are recorded by name only, not by version.
- On POSIX, processes a job leaves running in its process group are stopped when the job exits, before the result snapshot, so they cannot change results while they are recorded. `stderr.txt` notes when this happened.
- `publish hf` warns in GitHub Actions when no Hugging Face namespace is set, because the Trusted Publisher exchange needs one and is skipped without it.
- DESIGN.md says that `BUNDLE_INFO.json`'s `files_sha256` covers file names only, while `bundle_sha256` covers contents.
- reprojob's own Git commands also ignore Git config passed in through the environment (`GIT_CONFIG_COUNT`, `GIT_CONFIG_KEY_<n>`, `GIT_CONFIG_VALUE_<n>`, `GIT_CONFIG_PARAMETERS`) unless `REPROJOB_GIT_CONFIG=inherit` is set. The fetch token is still passed this way.
- Inside an extracted bundle, a `BUNDLE_INFO.json` `git_commit` that is not a full 40-character SHA is now a job error. Before, it was recorded as is and `kaggle verify` later failed with a confusing commit mismatch.
- `reprojob kaggle collect` and `kaggle verify` warn when the job exited 0 but the kernel did not match the lock, or exact checks differed without being enforced. The new `--strict` option turns these warnings into exit `3`.
- A lockfile without a `lock.packages` list now checks every pinned package, so `matches_lock` no longer passes on the Python version alone. This can turn `matches_lock` from true to false for existing configs.
- `lock.packages` without `lock.file` is now a config error (before, the packages were silently not checked).
- Jobs now inherit only an allow-list of environment variables (`PATH`, `HOME`, locale, temp directories, Python and thread-count settings, Windows system variables). Name anything else in the new `pass_env` job key. This is a breaking change for jobs that read a token or setting from the environment.
- reprojob's Git commands ignore system and global Git config, never prompt for credentials, and never run a configured file system monitor or the `ext::` transport. Set `REPROJOB_GIT_CONFIG=inherit` to use your Git config again.
- `[data.refs]` values must be full, safe Git ref names under `refs/`.
- `git_commit` and `inputs_dirty` come from Git whenever the root is a Git checkout; `BUNDLE_INFO.json` is only used inside an extracted bundle.
- Symlinks a job leaves in its work tree are listed in the new `result_symlinks` manifest field instead of being skipped, and a file whose execute bit changed counts as a changed result.

Project files: issue forms, a pull request template, a governance document, a current status section in the roadmap, a pinned PyPI publish action, a weekly Dependabot check for GitHub Actions, a Contributing section in the README and a CONTRIBUTORS.md file.

## 0.1.0 (2026-12-07)

- Run declarative jobs in isolated working directories and record Git, environment, input, and output provenance.
- Fetch Git data branches by resolved commit and verify the mounted files against content inventories.
- Build deterministic offline Kaggle bundles and verify asynchronous results against submission receipts.
- Verify dataset checksums and licence files before publishing to private Hugging Face or Kaggle datasets.
