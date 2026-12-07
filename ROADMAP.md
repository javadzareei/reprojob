# Reprojob roadmap

See the [planned milestones](docs/ROADMAP.md) for longer-term work.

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
