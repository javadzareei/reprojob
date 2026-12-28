# Reprojob roadmap

See the [planned milestones](docs/ROADMAP.md) for longer-term work.

<!-- status:start -->
## Current status

Last reviewed: 2026-12-28. This section lists the open issues and pull requests on that date, so you can see what is known, what is being worked on and where help is welcome. The issue tracker is always more current: [open issues](https://github.com/javadzareei/reprojob/issues), [good first issues](https://github.com/javadzareei/reprojob/issues?q=is%3Aopen+is%3Aissue+label%3A%22good+first+issue%22), [help wanted](https://github.com/javadzareei/reprojob/issues?q=is%3Aopen+is%3Aissue+label%3A%22help+wanted%22).

### In progress

Pull requests under review or being revised:

- [#37](https://github.com/javadzareei/reprojob/pull/37) fix(kaggle): verify pre-submit output hashes and record mounted dataset versions
- [#42](https://github.com/javadzareei/reprojob/pull/42) fix(kaggle): enforce pre-submit expected outputs and record mounted dataset versions (#23)
- [#106](https://github.com/javadzareei/reprojob/pull/106) Record skipped cache files and Git errors; write the manifest atomically
- [#108](https://github.com/javadzareei/reprojob/pull/108) Take the recorded Python from an isolated run of the interpreter

### Known problems

Confirmed bugs. A fix is welcome for any of them; comment on the issue first so two people do not do the same work.

- [#23](https://github.com/javadzareei/reprojob/issues/23) Kaggle verify trusts a manifest the kernel wrote (help wanted) - pull request #37, #42 open
- [#90](https://github.com/javadzareei/reprojob/issues/90) Byte-exact checks on Windows depend on how Git checked out the expected files (help wanted)
- [#99](https://github.com/javadzareei/reprojob/issues/99) manifest.json is not written atomically, new files under cache folders are left out silently, and Git errors leave no trace - pull request #106 open

### Good first issues

Small, self-contained tasks with acceptance criteria, suitable for a first contribution.

- [#3](https://github.com/javadzareei/reprojob/issues/3) Pin actions in the example workflow templates (documentation)
- [#7](https://github.com/javadzareei/reprojob/issues/7) Optional extras have no version floor

### Help wanted

Larger tasks where outside help is especially welcome.

- [#19](https://github.com/javadzareei/reprojob/issues/19) Receipt provenance that links input hashes across tools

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
