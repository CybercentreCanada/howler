# Howler Sync Plugin

This plugin contains modules for data sync from Howler.

## Validation

Run these from `plugins/sync/`:

```bash
poetry install --with dev,types
poetry run ruff format sync --diff
poetry run ruff check sync --output-format=github
poetry run type_check
poetry run ty check
poetry run python -m mypy --disable-error-code=import-untyped sync
```

`type_check` runs basedpyright. basedpyright, ty and mypy are all blocking in CI.
