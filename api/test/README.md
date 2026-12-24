# API test guidelines

## Assert on outcomes, not calls

A unit test should still pass after a change that does not alter behaviour, such as passing a new keyword argument to
`save()` or reading a record one more time. Assert, in order of preference, on:

1. The return value or raised exception.
2. The saved state, read back from the fake datastore.
3. A call, only when the call is the behaviour.

A call is the behaviour when nothing else can observe it: an event or notification being sent, the `access_control`
passed to a search or delete, the write cause that drives post-write processing, or the request sent to Elasticsearch
in datastore tests. Check the arguments that matter and ignore the rest:

```python
assert notification.call_args.args[0].recipient == "analyst"
```

Avoid `assert_called_once_with` on `save()` and `get()`, and avoid asserting how many times a record was read.

## Test resources in Elasticsearch

Each `poetry run test` run uses its own `howler-test-<run_id>` index prefix, and deletes the indices, index templates
and ILM policies under it when the run passes, fails or is interrupted.

A run that was killed outright (for example with `kill -9`) cannot clean up. Leftovers eventually exhaust the
cluster's shard limit, which shows up as many unrelated `validation_exception` errors. Everything named `howler-test-*`
is disposable, so remove it all while no other test run is active:

```bash
poetry run python -m build_scripts.cleanup_test_resources
```

## The fake datastore

`test/utils/fake_datastore.py` keeps documents in memory for `analytic`, `case`, `event`,
`hit` and `notification`. Its `get`, `get_if_exists`,
`save` and `delete` raise the same version conflicts as Elasticsearch does for an index without ILM. Other methods,
including `multiget` and `exists`, are not implemented.

Patch `datastore` in every module that reaches it. Saving a model goes through `howler.odm.mixins`:

```python
ds = FakeDatastore()
with (
    patch("howler.services.case_service.datastore", return_value=ds),
    patch("howler.odm.mixins.datastore", return_value=ds),
    patch("howler.services.case_service.comms_service"),
):
    ds.case.save("case-001", case)
    case_service.update_case("case-001", {"title": "New"}, user)

assert ds.case.get("case-001").title == "New"
```

- To prove that a write is protected by a version check, call `ds.case.contend("case-001")` and expect
  `VersionConflictException`. Asserting on saved state alone does not notice a missing `version=`.
- `ds.case.writes` records the version and refresh setting of each save, for tests where those are the behaviour.
- Search, bulk and script updates are not implemented, because a fake cannot match Elasticsearch closely enough.
  Stub them on the collection (`ds.case.stream_search = MagicMock(return_value=[...])`) or write an integration test.
- When you add behaviour to the fake, add a case to `test/integration/test_fake_datastore_contract.py`, which runs the
  same expectations against the fake and Elasticsearch.

See `TestDeleteCases` and `TestRemoveCaseItemsByIds` in `test/unit/services/test_case_service.py` for examples.
