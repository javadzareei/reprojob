# Upgrade plan: signed provenance, `reprojob verify` and `reprojob diff`

Status: done in 0.3.0. [docs/attestation.md](../attestation.md) describes what was built; this page is the plan it
came from. Related and still open: issue #19 (receipts that link input hashes across tools).

## Why

reprojob's promise is "run a job, get a manifest that proves what ran". Today `manifest.json` is a plain JSON
file: it records hashes of inputs, outputs and the environment, but anyone can edit it, and someone who
receives a result has no standard way to check it.

Three additions close that gap:

1. **`reprojob verify <out-dir>`** checks a local run folder against its own manifest, the way
   `reprojob kaggle verify` already does for Kaggle output.
2. **Signed attestations**: reprojob writes the manifest as an [in-toto](https://in-toto.io/) statement, and
   a GitHub Actions workflow signs it with GitHub's artifact attestations (keyless, through the workflow's
   OIDC identity). Anyone can then check a result file with `gh attestation verify`, and see which repository,
   commit and workflow produced it.
3. **`reprojob diff <manifest-a> <manifest-b>`** explains why two runs differ: environment, inputs, outputs,
   exit code and timing, on one screen.

## What users get

```console
$ reprojob run smoke
$ reprojob verify out/compute/smoke-20261221T120000Z-1a2b
verify: OK (3 results, stdout and stderr match, inputs listing matches)

$ reprojob attest out/compute/smoke-20261221T120000Z-1a2b
wrote out/compute/smoke-20261221T120000Z-1a2b/attestation.intoto.json (3 subjects)

# in CI, after the step above, GitHub signs it (see the workflow below); later, anyone can run:
$ gh attestation verify results/summary.csv --repo owner/repo

$ reprojob diff runs/a/manifest.json runs/b/manifest.json
environment: python 3.12.7 -> 3.12.8; numpy 2.1.0 -> 2.1.3 (lock: match -> mismatch)
inputs: 1 changed (data-in/prices/2026-11.csv)
results: summary.csv changed; plot.png unchanged
exit code: 0 -> 0; time 41.2 s -> 39.8 s
```

## Non-goals

- No signing code in reprojob and no new runtime dependency. reprojob only writes a statement file; signing
  is done by GitHub's attestation action in the workflow. The runtime stays standard library only.
- No claim that a run is correct, only that it is what the manifest says it is.
- No support for other signing systems in this first version (Sigstore's own tools can be documented later).

## How the code works today

- `reprojob/run.py`: the end of `run()` (search for `manifest.update(`) builds the manifest: `results`
  (path, sha256, bytes, status), `inputs` (`digests`, `sha256_of_listing`), `environment` (from
  `environment()`), `stdout_sha256`, `stderr_sha256`, `exit_code`, `expected_sha256`, `git_commit` and more.
  It writes `manifest.json` with sorted keys.
- `reprojob/kaggle.py`: `verify()` and `_verify_dir()` already check a result folder against a manifest:
  safe relative paths, no symlinks or extra files, SHA-256 and size of each result, stdout and stderr digests.
  `_verify_single_file()` checks one file.
- `examples/workflows/compute.yml`: the GitHub Actions template that runs a job.

## Step-by-step

### Step 1: `reprojob verify <out-dir>` (do this first)

1. Move the generic parts of `_verify_dir()` (result path safety, result hashes and sizes, stdout and stderr
   digests, extra-file detection) into a shared function, for example `reprojob/verify.py:verify_run_dir()`,
   and make `kaggle.verify()` call it. The Kaggle-only checks (`kaggle_bootstrap.json`, bundle and receipt
   binding) stay in `kaggle.py`.
2. Add the `verify` subcommand in `reprojob/cli.py`: `reprojob verify OUT_DIR [--json] [--strict]`. `--strict`
   also fails when the manifest says the lock did not match or exact checks were not enforced, matching
   `kaggle verify --strict`.
3. Exit codes: 0 verified, 1 a check failed, 2 usage error. Add them to the README's **Exit Codes** table.
4. Tests: a clean run folder; a tampered result; a missing result; an extra file in `results/`; a symlink in
   `results/`; a path with `..` in the manifest; tampered `stdout.txt`. The existing Kaggle verify tests must
   still pass unchanged.

### Step 2: `reprojob attest <out-dir>`

1. First run the same checks as `verify`; refuse to attest a folder that does not verify.
2. Write `<out-dir>/attestation.intoto.json`, an in-toto Statement v1:
   - `_type`: `https://in-toto.io/Statement/v1`
   - `subject`: one entry per result, `{"name": "<relative path>", "digest": {"sha256": "<hex>"}}`, plus
     `stdout.txt` and `stderr.txt`.
   - `predicateType`: a reprojob-owned URI that names the manifest format and its version, for example
     `https://github.com/javadzareei/reprojob/blob/main/docs/attestation-v1.md`. Document it in that new page.
   - `predicate`: the manifest itself, minus anything that should not be published (see Risks), plus
     `manifest_sha256` (the SHA-256 of `manifest.json` as written).
3. Write a separate predicate file too (`attestation.predicate.json`) because GitHub's attestation action takes
   the predicate and the subjects separately.
4. Output is deterministic: sorted keys, sorted subjects, no timestamps beyond those already in the manifest.
5. Tests: the statement validates against a small hand-written schema check (fields, types, sorted subjects);
   attesting a folder that fails `verify` is refused; two calls give byte-identical files.

### Step 3: signing in GitHub Actions

1. In `examples/workflows/compute.yml`, after the run step, add:
   - a step that runs `reprojob attest "$OUT_DIR"`;
   - GitHub's attestation action (`actions/attest`, pinned to a full commit SHA as the repository does for
     other actions), with `subject-path` pointing at the result files and `predicate-type` /
     `predicate-path` pointing at the predicate file from step 2;
   - the permissions the action documents (`id-token: write` and `attestations: write`), scoped to that job
     only.
2. Check the action's current documentation for input names before writing the step; keep the step small
   and commented so it is easy to update.
3. Document in `docs/attestation.md`:
   - how to verify a downloaded result: `gh attestation verify <file> --repo <owner>/<repo>`, with the
     predicate-type filter if `gh` supports it in the version you test;
   - that GitHub's artifact attestations are free for public repositories and depend on the user's GitHub plan
     for private ones (link GitHub's own docs rather than restating plan rules);
   - what a successful check proves (this file came out of this workflow, at this commit, with this manifest)
     and what it does not (that the code is right, or that the inputs were trustworthy).

### Step 4: `reprojob diff`

1. New subcommand `reprojob diff MANIFEST_A MANIFEST_B [--json]`, accepting either manifest files or run
   folders.
2. Compare and report, in this order: exit code; environment (Python version and implementation, each checked
   package version, `matches_lock`); `git_commit` and `inputs_dirty`; inputs (added, removed, changed paths,
   from `inputs.digests`); results (added, removed, changed, unchanged count); stdout and stderr digests;
   `expected_sha256` outcomes; wall time.
3. Exit 0 when the two runs have identical results and stdout, 1 when they differ, 2 on usage errors, so CI
   can use it to check that a rerun reproduced.
4. Tests with two small hand-written manifests for each kind of difference, plus identical manifests.

### Step 5: docs

- README: add `verify`, `attest` and `diff` to the **CLI Reference** table and a short **Proving a result**
  section linking `docs/attestation.md`.
- `docs/ROADMAP.md`: mark the 0.3.0 `verify` and `diff` items done and add attestations.

## How to split the work

| Part | Depends on | Size |
|---|---|---|
| Step 1, `reprojob verify` | nothing | small to medium |
| Step 2, `reprojob attest` | step 1 | small |
| Step 3, workflow and attestation docs | step 2 | small |
| Step 4, `reprojob diff` | nothing | small to medium |
| Step 5, docs | the rest | small |

Please comment on the tracking issue with the part you are taking.

## Done when

- `reprojob verify`, `reprojob attest` and `reprojob diff` exist, with exit codes documented and offline tests.
- The example workflow produces a signed attestation for a run's results, and `docs/attestation.md` shows how
  to check one.
- `ruff check .` and the test suite pass; no new runtime dependency.

## Risks

- **Publishing too much.** A public attestation exposes its predicate. The manifest can contain host details
  (`cpu_model`, memory) and the values of recorded environment variables (`job_python_env`). Leave host
  details and environment values out of the predicate by default, keep their hashes only, and add a documented
  flag to include them.
- **GitHub-specific.** Signing relies on GitHub's attestation service. The statement format is open, so other
  signers can be documented later; the risk is only that the first version helps GitHub users most.
- **Action and CLI changes.** Pin the action by SHA, and keep the workflow step and the docs in one place so
  they can be updated together.
