# Howler Evidence Plugin

A Howler plugin that adds additional nested ECS fields to Hit records through typed model extensions.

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
