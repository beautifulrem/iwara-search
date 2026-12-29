# Agent & Contributor Guide

Follow the repository conventions in [`CONTRIBUTING.md`](CONTRIBUTING.md).

## Local Verification

Before opening or updating a pull request, run the full local check suite:

```bash
make check
```

`make check` runs:
- `make lint` — `uv run ruff format --check .` and `uv run ruff check .`
- `make typecheck` — `uv run mypy` (strict mode)
- `make jscheck` — `npm ci` (when `node_modules/.bin/tsc` is missing) + `npm run typecheck` (`tsc -p jsconfig.json`)
- `make pre-commit` — `uv run pre-commit run --all-files --show-diff-on-failure`
- `make cov` — `uv run pytest -m "not slow and not e2e" -n auto --cov` (`>= 95%` branch coverage gate)

To run all pre-commit hooks directly (matching the CI `lint` job):

```bash
uv run pre-commit run --all-files
```

To verify deployment scripts and GitHub Actions SHA pinning:

```bash
uv run pytest tests/deploy/test_scripts.py
```

## Guardrails

- **Python tooling parity**: `ruff` and `mypy` hooks in `.pre-commit-config.yaml` run via local `uv run` so versions always match `uv.lock`.
- **Node/TypeScript locking**: Browser JS type-checking uses the `typescript` version locked in `package-lock.json` via `npm ci` and `npm run typecheck`.
- **GitHub Actions pinning**: Pin every `uses:` reference in `.github/workflows/*.yml` to a full 40-character commit SHA with its version tag in a trailing comment (`# vX.Y.Z`), enforced by `tests/deploy/test_scripts.py`.
