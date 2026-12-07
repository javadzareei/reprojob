# Contributing to reprojob

Thank you for your interest in contributing to `reprojob`.

## Before Opening a Pull Request

- **Open an issue first** for new features, schema/CLI changes, or non-trivial refactors so we can agree on scope and design before you invest time.
- Small bug fixes, test additions, and documentation or typo fixes can go straight to a pull request.
- **AI-assisted contributions** are welcome, provided you disclose AI assistance in your pull request description and have personally reviewed and tested every line you submit.
- **Security vulnerabilities** must be reported privately — see [SECURITY.md](SECURITY.md) instead of opening a public issue or PR.

## Development Setup

Clone the repository and install in editable mode with development tools (`pytest` and `ruff`):

```bash
python -m pip install -e ".[dev]"
```

Run the linter, formatter check, and test suite:

```bash
ruff check .
ruff format --check <modified-files>
python -m pytest -q
```

You can also run the full test suite using only the Python standard library (with neither `[kaggle]` nor `[hf]` installed):

```bash
python -m unittest discover -s tests -q
```

Shared synthetic fixtures and fake clients (`make_repo`, `toy_job`, `as_lock_match`, `FakeKaggle`) live in [`tests/_helpers.py`](tests/_helpers.py).

## Guidelines

1. **Standard library only at runtime.** Core `reprojob` modules must not import third-party packages at module import time. Optional integrations (`kaggle`, `huggingface_hub`) must be imported lazily inside the functions that require them and declared as extras in `pyproject.toml`.
2. **Type hints and docstrings.** Every public function, class, and method must have complete PEP 484 type annotations and a clear English docstring. Type hints are checked during code review (CI does not currently enforce `mypy` or `pyright`, though running either locally is welcome).
3. **Formatting and linting.** `ruff check .` is enforced in CI (line length 110, configured in `pyproject.toml`). Please format new or modified Python files with `ruff format`.
4. **Offline, deterministic tests.** Never make live network calls or require external credentials in unit tests. All tests must pass offline with only the standard library (no `[kaggle]` or `[hf]` extras installed) under both `pytest` and `python -m unittest`. Use tiny synthetic fixtures and fake clients from `tests/_helpers.py`.
5. **Security invariants.** Preserve strict path validation (`safe_relpath`), symlink rejection, SHA-256 verification of results and stdout/stderr, non-mutating staging in publishers, and private-only dataset guards.
6. **Provider terms.** Any example dataset or data source must permit automated collection and storage under its published terms, with a citation URL. Never add code that circumvents rate limits, geographic restrictions, licences, or access controls.
7. **Keep CI green.** Ensure `ruff check .`, `python -m pytest -q`, and `python -m unittest discover -s tests -q` pass cleanly before opening a pull request.
