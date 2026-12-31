# Changelog

## [4.3.1](https://github.com/CybercentreCanada/howler/compare/api-v4.3.0...api-v4.3.1) (2026-12-31)

- **Classification-Based Access Filters** _(bugfix)_: Access filters now come only from classification: when enforcement is on, non-admins are limited by their classification and admins remain unrestricted, while filters stored on user accounts are ignored. Task search and AI triage no longer reject users who have no filter ([#983](https://github.com/CybercentreCanada/howler/pull/983)).

## [4.3.0](https://github.com/CybercentreCanada/howler/compare/api-v4.2.0...api-v4.3.0) (2026-12-30)

- **Classification-Aware Search** _(bugfix)_: Search now enforces case-item classification and access-control filters for EQL queries, preventing results from exposing records or case items a user cannot access ([#936](https://github.com/CybercentreCanada/howler/pull/936), [#939](https://github.com/CybercentreCanada/howler/pull/939), [#937](https://github.com/CybercentreCanada/howler/pull/937), [#941](https://github.com/CybercentreCanada/howler/pull/941)).
- **Individual Annotation API** _(new feature)_: Added authenticated support to create, retrieve, and search individual annotations, with permission checks to protect annotation content ([#895](https://github.com/CybercentreCanada/howler/pull/895)).
- **Case Rule Triggers and Moves** _(new feature)_: Case rules can now select which events trigger evaluation and move an existing hit or event when its rendered destination changes, keeping case contents aligned with rule results ([#894](https://github.com/CybercentreCanada/howler/pull/894)).
- **Hit Assignment Notifications** _(new feature)_: Users now receive a notification when a hit is assigned to them, so assignments are visible without repeatedly checking the hit ([#940](https://github.com/CybercentreCanada/howler/pull/940)).
- **ILM Document Updates** _(bugfix)_: ILM lookups now use real-time multi-get, missing-document updates return `false`, and bulk overwrites target the existing backing index to avoid duplicate documents ([#909](https://github.com/CybercentreCanada/howler/pull/909), [#949](https://github.com/CybercentreCanada/howler/pull/949), [#950](https://github.com/CybercentreCanada/howler/pull/950)).
- **Missing Record Responses** _(bugfix)_: Service endpoints now return `404` when a record disappears during a request instead of producing a `500` or a successful response with a null body ([#970](https://github.com/CybercentreCanada/howler/pull/970)).
- **Correlation Link Reliability** _(bugfix)_: Concurrent correlation updates now retry link conflicts and append only missing case IDs, preventing reverse links from being lost ([#900](https://github.com/CybercentreCanada/howler/pull/900)).
- **Single Hit Update Event** _(bugfix)_: Hit updates now emit one event containing the saved hit and its new version, avoiding duplicate update notifications ([#955](https://github.com/CybercentreCanada/howler/pull/955)).
- **Elasticsearch 8 Error Handling** _(bugfix)_: Datastore retries and searches now recognize Elasticsearch 8 HTTP errors and safely report errors without a root cause, avoiding failures in error handling.
- **Datastore Read Efficiency** _(backend improvement)_: Service lookups now batch document retrieval, while ordinary `get` reads return missing records immediately instead of retrying, reducing request overhead and latency ([#924](https://github.com/CybercentreCanada/howler/pull/924), [#945](https://github.com/CybercentreCanada/howler/pull/945)).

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
