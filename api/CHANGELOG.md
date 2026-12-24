# Changelog

## [4.3.0](https://github.com/CybercentreCanada/howler/compare/api-v4.2.0...api-v4.3.0) (2026-12-24)

- **Annotation API** _(new feature)_: Added authenticated API endpoints to create and retrieve annotations on hits and events, and made annotations searchable so analysts can find context attached to records ([#895](https://github.com/CybercentreCanada/howler/pull/895)).
- **Configurable Case Rule Triggers** _(new feature)_: Case rules can now run on selected events such as record creation, promotion, demotion, or label changes, and move matching records to their configured case location ([#894](https://github.com/CybercentreCanada/howler/pull/894)).
- **Case Search Classification Filtering** _(bugfix)_: Case search results now omit embedded items above the requester's classification, including when searches select only specific fields, preventing restricted items from appearing in results ([#936](https://github.com/CybercentreCanada/howler/pull/936), [#939](https://github.com/CybercentreCanada/howler/pull/939)).
- **EQL Access Control** _(bugfix)_: EQL searches now apply effective access-control filters alongside caller-provided filters, consistently limiting results to records the user may access ([#937](https://github.com/CybercentreCanada/howler/pull/937), [#941](https://github.com/CybercentreCanada/howler/pull/941)).
- **Hit Assignment Notifications** _(new feature)_: Assigning a hit now sends a notification to the assigned user, making ownership changes easier to track ([#940](https://github.com/CybercentreCanada/howler/pull/940)).
- **Reliable Correlation Links** _(bugfix)_: Concurrent correlation updates now retry version conflicts and append only missing case links, preventing one update from overwriting another's links ([#900](https://github.com/CybercentreCanada/howler/pull/900)).
- **Batched Datastore Lookups** _(backend improvement)_: Case and bundle operations now use batch reads instead of repeated single-record lookups, while ILM-backed lookups use real-time multi-get to reduce datastore work and avoid search visibility delays ([#924](https://github.com/CybercentreCanada/howler/pull/924), [#909](https://github.com/CybercentreCanada/howler/pull/909)).
- **Faster Missing-Record Reads** _(backend improvement)_: Datastore `get` now returns missing records immediately without retrying, reducing latency for lookups that cannot find a record ([#945](https://github.com/CybercentreCanada/howler/pull/945)).

## [4.2.0](https://github.com/CybercentreCanada/howler/compare/api-v4.1.0...api-v4.2.0) (2026-12-17)

- **Howler AI Integration** _(new feature)_: Added an optional AI triage action that sends alerts to a server-configured OpenAI-compatible provider and returns a conservative markdown assessment, with background workers and configurable limits on alert counts, input size, and response size ([#702](https://github.com/CybercentreCanada/howler/pull/702)).
- **Elasticsearch Scroll Support** _(new feature)_: Added scroll-based deep paging to the search endpoints with a configurable keep-alive (default 5 minutes, maximum 10 minutes) and tokens bound to the original query and user access, along with client support ([#652](https://github.com/CybercentreCanada/howler/pull/652)).
- **Analytic Notifications** _(new feature)_: Added endpoints to create, list, and mark notifications as read, and notify users when a comment is added to an analytic ([#727](https://github.com/CybercentreCanada/howler/pull/727)).
- **Post Write Hook** _(new feature)_: Added a centralized post-write hook that is called once for every hit or event written, covering saves, updates, transitions, bulk ingestion, and overwrites, and routed existing write paths and the Sentinel plugin through it ([#871](https://github.com/CybercentreCanada/howler/pull/871), [#860](https://github.com/CybercentreCanada/howler/pull/860)).
- **Annotation Link Validation** _(new feature)_: Added validation of annotation links and descriptors, deriving a canonical reference from either a reference string or structured fields ([#862](https://github.com/CybercentreCanada/howler/pull/862)).
- **Sentinel Case Integration** _(new feature)_: Updated the Sentinel plugin to ingest alerts using cases ([#687](https://github.com/CybercentreCanada/howler/pull/687)).
- **Action Argument Validation** _(improvement)_: Action arguments are now validated with Pydantic models, tightening transition and execute argument validation, and a migration updates existing stored action arguments ([#701](https://github.com/CybercentreCanada/howler/pull/701)).
- **Pivot Descriptions** _(improvement)_: Added an optional description to dossier pivots.
- **Case Insensitive Metadata Search** _(improvement)_: Updated the actions, dossiers, overviews, templates, and views indexes to support case-insensitive search ([#662](https://github.com/CybercentreCanada/howler/pull/662)).
- **Unstored Fields Search Option** _(bugfix)_: The v2 search endpoint now accepts `include_unstored_fields`, so unstored source fields can be requested when `fl` is omitted (not allowed for user indexes).
- **Hit Refresh Parameter** _(bugfix)_: Fixed the hit API not passing the `refresh` parameter through to the datastore.
- **Notebook Link Hardening** _(bugfix)_: Hardened notebook link validation and template rendering, including validation of triple-brace template tags ([#864](https://github.com/CybercentreCanada/howler/pull/864)).
- **Retention Sweep Pagination** _(bugfix)_: The retention sweep now pages through expiring records, enforces a single leader using a Redis lock, and reports deletion outcomes, cleaning up case references only for records that were deleted ([#893](https://github.com/CybercentreCanada/howler/pull/893)).
- **Lucene Field Case Sensitivity** _(bugfix)_: The Lucene service now respects field case sensitivity and handles negative ranges correctly ([#813](https://github.com/CybercentreCanada/howler/pull/813)).
- **Failed Response ETag Caching** _(bugfix)_: ETags from failed responses are no longer cached by the API or UI.
- **Dossier Matching with Named Queries** _(technical update)_: Replaced Luqum-based dossier matching with Elasticsearch named queries and removed the Luqum dependency ([#874](https://github.com/CybercentreCanada/howler/pull/874)).
- **Basedpyright Migration** _(technical update)_: Migrated type checking from pyright to basedpyright across the API, client, MCP, and plugins ([#876](https://github.com/CybercentreCanada/howler/pull/876)).
- **Deprecated Typing Cleanup** _(technical update)_: Replaced deprecated `Optional` and `Union` annotations with modern union syntax.

## Changelog

The native release baseline is **v4.1.0**. This baseline is recorded in the release manifest; no generated release entry is created for it. Earlier API release notes are archived in the [historical release archive](../docs/RELEASES.md#howler-api-v410).
