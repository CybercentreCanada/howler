---
status: proposed
---

# Export finalized document models at import time

Proposed on the `elasticsearch-dsl` branch, plugins and optional features (such as Clue) declare extra fields via `ModelExtensionRegistry` (`howler.models.extensions`) rather than mutating model descriptors in place via `modify_odm` (`add_namespace`/`remove_namespace`), because Pydantic models cannot safely support post-definition descriptor mutation. Each document model module defines `Base<X>` and ends with `<X> = export_model(Base<X>, index=...)`: on first import, `export_model` runs the enabled extension hooks for that index (Clue for `hit` when `core.clue.enabled`, then each plugin's `modules.models.declare_extensions[index]` exactly once) and returns one finalized subclass named `<X>` in the defining module. The imported name is therefore the runtime schema everywhere — request validation, services, actions and the datastore (`datastore()[index].model_class is <X>`) — so a declared plugin field is never rejected as extra by code that validates with the imported class. An earlier design finalized subclasses at datastore startup, which left core code validating against the unextended base.

## Consequences

- Type checkers see `<X>` as an alias of `Base<X>` (`if TYPE_CHECKING: <X>: TypeAlias = Base<X>`), so static typing covers only core fields; extension fields are reached dynamically. Ruff `TID251` bans `Base<X>` outside `howler/models`, tests and build scripts.
- Extension fields must declare a default, and only document models (not embedded models) can be extended, so existing documents and clients remain valid.
- Hooks must import `Base<X>`, not `<X>`, which does not exist until the hook has run; doing otherwise fails with an explanatory error. Legacy `modify_odm`-only plugins fail when the affected model is exported.
- Plugin manifests reference code (routes, operations, token functions, generators, extension hooks) lazily: references are validated when the configuration loads and imported on first use, so loading plugin configuration never imports plugin code and cannot form a cycle with model imports. A route, operation, token function or generator that cannot be imported is logged once, with its plugin and dotted path, and skipped. This is new behaviour: previously a bad reference failed pydantic validation while `get_plugins()` loaded the configuration, which it did not catch, so Howler failed to start.
- Extension hooks are deliberately fail-fast: an import or declaration error in a `declare_extensions` hook aborts the model import. Skipping a hook would silently export a model, and therefore Elasticsearch mappings and request validation, without that plugin's fields.
- Plugin and Clue configuration (`core.plugins`, `core.clue.enabled`, and the plugin import path) must be in place before the first model import, because each model is finalized once per process. Tests that need a different composition finalize `Base<X>` inside `model_extensions.isolated()` and patch the name in the module under test.
