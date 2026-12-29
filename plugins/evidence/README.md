# Howler Evidence Plugin

A howler plugin to add additional nested ECS fields to the Howler ODM.

## Validation

Run these from `plugins/evidence/`:

```bash
poetry install --with dev,types
poetry run ruff format evidence --diff
poetry run ruff check evidence --output-format=github
poetry run type_check
poetry run ty check
poetry run mypy_check
```

`type_check` runs basedpyright. basedpyright, ty and mypy are all blocking in CI.
