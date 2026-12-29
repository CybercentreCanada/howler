---
status: accepted
---

# Assume unique document IDs across ILM backing indexes

For ILM-enabled collections (`hit`, `event`, `case`), Howler assumes that any document `_id` exists in at most one concrete backing index behind the collection's alias at any time. Elasticsearch only enforces `_id` uniqueness per physical index, not across an alias, so Howler owns enforcing this invariant on writes rather than compensating for duplicates on every read.

## Consequences

- Read paths such as `ESCollection._ilm_mget` do not rank, deduplicate, or merge copies across indexes, and on alias refresh after a miss they only retry missing IDs against newly discovered indexes.
- Unversioned bulk overwrites (`hit_service.overwrite_hits` and `ingest_service.bulk_create_records(..., overwrite=True)`) resolve each record's backing index with `ESCollection.get_overwrite_targets` before writing.
- Write paths that can still bypass cross-index uniqueness checks (check-then-write TOCTOU races across rollovers in `ESCollection.save`, `bulk_create_records`, and bulk overwrites) must be tightened in follow-up work to fully enforce this invariant.
- `api/howler/external/check_duplicates.py` remains available to audit and clean up historical duplicate IDs created before PR #554 (`9b6ab1cf`) or before the remaining write-path gaps are closed.
