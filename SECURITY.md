# Security Policy

## Reporting a Vulnerability

Please **do not** report security vulnerabilities through public GitHub issues, pull requests, or discussions.

Instead, report vulnerabilities privately using **GitHub Security Advisories** ("Report a vulnerability" under the repository's **Security** tab).

Please include:

- A clear description of the issue and the affected command or module.
- Minimal reproduction steps or a synthetic proof of concept.
- Any relevant `reprojob` version, Python version, and operating system details.

We aim to acknowledge reports within 7 days and coordinate a fix before public disclosure.

## Scope and Threat Model Notes

`reprojob` focuses on reproducible execution, path safety (`safe_relpath`), symlink rejection, SHA-256 verification of results and datasets, and private-only dataset guards. Please note the current non-goals and known limits:

- **`reprojob run` is not a sandbox or container.** Jobs execute as the current OS user with access to that user's environment, network, and filesystem.
- **Job `env` is not for secrets.** Every `reprojob run` writes `job_spec` verbatim into `manifest.json`; never put tokens or passwords in a job file's `env` map.
- **Data-branch mounts are not OS-enforced read-only yet.** Default `symlink` and `hardlink` mounts avoid copying large datasets, and share the source files' permissions. Use `--data-mode copy` if a job script might write into mounted data paths.
