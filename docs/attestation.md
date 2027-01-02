# Signed Provenance and Attestations

`reprojob attest <out-dir>` verifies a run directory against `manifest.json` and writes a deterministic [in-toto Statement v1](https://in-toto.io/) file along with a standalone predicate file that [GitHub Artifact Attestations](https://docs.github.com/actions/security-for-github-actions/using-artifact-attestations) can sign in CI.

[Predicate type v1](attestation-v1.md) says what the statement contains and which details of the host are left out of it. Its address is the predicate type that GitHub stores with the signature.

## Signing in GitHub Actions

[`examples/workflows/compute.yml`](https://github.com/javadzareei/reprojob/blob/main/examples/workflows/compute.yml) shows how to opt in (`attest: true`) for runs on GitHub-hosted or self-hosted runners. It signs in a job of its own:

1. `run` executes your code with `reprojob run` and uploads the run directory as an artifact. It has read permissions only.
2. `sign` starts only with `attest: true` and only after `run` has succeeded. It has the permissions `id-token: write` and `attestations: write`, checks out nothing, and starts no program from your repository or from the run. It downloads the artifact, lets `reprojob attest` check every file against `manifest.json` again, and hands the files to `actions/attest` (pinned by commit SHA). The two attestation files are uploaded as a second artifact, `attestation-<job>-<backend>-<run id>`.

Keep the jobs apart when you change the template. Every program in a job with those two permissions can ask GitHub for the workflow's identity and sign a statement of its own with it, so your code must not run there. For the same reason `sign` needs `actions/download-artifact` v7.0.0 or newer: older versions can write outside the target folder when the archive is crafted ([GHSA-6jrj-vc65-c983](https://github.com/advisories/GHSA-6jrj-vc65-c983)).

`sign` can only check what the artifact holds. With `attest: true` the artifact therefore also includes results whose name starts with a dot; if a file is missing or changed, `reprojob attest` fails and nothing is signed.

With `subject-path`, `actions/attest` records only the base file name (for example `summary.csv`) while `attestation.intoto.json` records `results/summary.csv`; `gh attestation verify` compares the file's SHA-256 digest, so verification works either way.

GitHub Artifact Attestations are free for public repositories; in private repositories they are available only on GitHub Enterprise Cloud (see [GitHub's artifact attestations documentation](https://docs.github.com/en/actions/how-tos/secure-your-work/use-artifact-attestations/use-artifact-attestations)).

## Verifying a Downloaded Result

With the [GitHub CLI (`gh`)](https://cli.github.com/), anyone can verify a downloaded result file (`results/<file>`, `stdout.txt`, or `stderr.txt`) against the repository's signed attestations:

```bash
gh attestation verify results/summary.csv \
  --repo <owner>/<repo> \
  --predicate-type https://github.com/javadzareei/reprojob/blob/main/docs/attestation-v1.md
```

(`--predicate-type` is required because `gh attestation verify` defaults to SLSA provenance `https://slsa.dev/provenance/v1`.)

### What Verification Proves — and What It Does Not

- **What it proves**: the exact file bytes match an attestation that a GitHub Actions workflow in `<owner>/<repo>` signed. The signing certificate names the workflow file, the commit and the workflow run. GitHub fills these in, so the code of the compute job cannot change them. The signing job also checked that the files match the manifest in the predicate (`manifest_sha256`, environment hashes/versions, input digests, and exit code).
- **What it says about the compute job**: the predicate is what the compute job handed over. Your code runs in that job next to `reprojob run`, so code that wants to cheat can change the results and the manifest before they are uploaded. Read `git_commit`, `environment`, `inputs` and `exit_code` as the compute job's own report. It cannot sign anything itself.
- **Where it was computed**: the certificate describes the runner of the signing job, which is GitHub-hosted even with `backend: self-hosted`. `gh attestation verify --deny-self-hosted-runners` therefore says nothing about the compute job. `environment.backend` in the predicate names its runner, again as the compute job's own report.
- **What it does not prove**: that the compute job's code was bug-free or scientifically valid, or that external inputs were trustworthy.
