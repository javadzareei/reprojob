# Reprojob roadmap

See the [planned milestones](docs/ROADMAP.md) for longer-term work.

<!-- status:start -->
## Current status

Last reviewed: 2026-12-24. This section lists the open issues and pull requests on that date, so you can see what is known, what is being worked on and where help is welcome. The issue tracker is always more current: [open issues](https://github.com/javadzareei/reprojob/issues), [good first issues](https://github.com/javadzareei/reprojob/issues?q=is%3Aopen+is%3Aissue+label%3A%22good+first+issue%22), [help wanted](https://github.com/javadzareei/reprojob/issues?q=is%3Aopen+is%3Aissue+label%3A%22help+wanted%22).

### In progress

Pull requests under review or being revised:

- [#37](https://github.com/javadzareei/reprojob/pull/37) fix(kaggle): verify pre-submit output hashes and record mounted dataset versions
- [#42](https://github.com/javadzareei/reprojob/pull/42) fix(kaggle): enforce pre-submit expected outputs and record mounted dataset versions (#23)
- [#54](https://github.com/javadzareei/reprojob/pull/54) ci: move GitHub Actions off deprecated Node.js 20
- [#79](https://github.com/javadzareei/reprojob/pull/79) feat: add reprojob new to write a job file
- [#86](https://github.com/javadzareei/reprojob/pull/86) Send SIGTERM with grace period before SIGKILL on timeout (#11)

### Known problems

Confirmed bugs. A fix is welcome for any of them; comment on the issue first so two people do not do the same work.

- [#23](https://github.com/javadzareei/reprojob/issues/23) Kaggle verify trusts a manifest the kernel wrote (help wanted) - pull request #37, #42 open

### Good first issues

Small, self-contained tasks with acceptance criteria, suitable for a first contribution.

- [#2](https://github.com/javadzareei/reprojob/issues/2) Verify wheels and source archives in CI
- [#3](https://github.com/javadzareei/reprojob/issues/3) Pin actions in the example workflow templates (documentation)
- [#7](https://github.com/javadzareei/reprojob/issues/7) Optional extras have no version floor
- [#34](https://github.com/javadzareei/reprojob/issues/34) Move CI off GitHub Actions that target the deprecated Node.js 20 (help wanted) - pull request #54 open

### Help wanted

Larger tasks where outside help is especially welcome.

- [#4](https://github.com/javadzareei/reprojob/issues/4) Add read-only data mounts
- [#19](https://github.com/javadzareei/reprojob/issues/19) Receipt provenance that links input hashes across tools
- [#78](https://github.com/javadzareei/reprojob/issues/78) Write a job file from a command line: reprojob new - pull request #79 open

### Other planned improvements

Accepted ideas and maintenance work that is not scheduled yet.

- [#9](https://github.com/javadzareei/reprojob/issues/9) Exit codes collide with config errors and the job's own codes
- [#11](https://github.com/javadzareei/reprojob/issues/11) Timeout kills with SIGKILL and no SIGTERM grace period - pull request #86 open

<!-- status:end -->

## Good first issues

1. **Record remote Kaggle input versions**  
   Capture versions and digests of attached datasets and models when the provider exposes them.  
   Save them with the submission receipt and document how to interpret missing values.
2. **Add read-only data mounts**  
   Offer a mount mode that prevents job scripts from accidentally editing fetched files.  
   Test that a job cannot overwrite shared input and a subsequent run reads the same bytes.
3. **Add a strict reproducibility mode**  
   Add an opt-in flag for CI to require a matching runtime and dependency lock.  
   Give lock mismatch a distinct outcome from failed exact checks and process errors.
4. **Pin actions in the example workflow templates**  
   Pin each reusable action to a full commit SHA.  
   Document protected refs and the trust assumptions for self-hosted runners.
5. **Reduce credential exposure in jobs and artifacts**  
   Add an allowlist for the job environment and redact sensitive artifact metadata.  
   Add an OIDC-only publishing mode that requires successful token exchange.
6. **Verify wheels and source archives in CI**  
   Build both distributions and install each into a fresh virtual environment.  
   Run CLI smoke checks against both installations.
7. **Document provider compatibility and dataset rights**  
   List the supported SDK versions and provider capabilities that affect reproducibility.  
   Document licence, provenance, and approval requirements before transferring data.
