# Changelog

## [4.3.0](https://github.com/CybercentreCanada/howler/compare/api-v4.2.0...api-v4.3.0) (2026-12-30)


### Features

* add configurable triggers and add-or-move to case rules ([#894](https://github.com/CybercentreCanada/howler/issues/894)) ([8e15680](https://github.com/CybercentreCanada/howler/commit/8e15680e91d0d1c5ffa1ca6b3f422ecfea00bf8f))
* **api:** create, read and search single annotations ([#895](https://github.com/CybercentreCanada/howler/issues/895)) ([6810f6a](https://github.com/CybercentreCanada/howler/commit/6810f6a8a3d5cb4575bd0b37db97c4e4dc03e0b2))
* **api:** replace id-based searches and single-get loops with get/multiget ([#924](https://github.com/CybercentreCanada/howler/issues/924)) ([d657634](https://github.com/CybercentreCanada/howler/commit/d6576340cc634a50398320683b1d2331f549bad8))
* **api:** replace search-backed ilm lookups with real-time multi-get ([#909](https://github.com/CybercentreCanada/howler/issues/909)) ([cfe9693](https://github.com/CybercentreCanada/howler/commit/cfe96930afb7d241a8339e95eea79b621f44f57b))
* send notification on hit assignment ([#940](https://github.com/CybercentreCanada/howler/issues/940)) ([6e9e436](https://github.com/CybercentreCanada/howler/commit/6e9e436c464445401908190bbe6b62c151aeb9ff))


### Bug Fixes

* **api:** delete elasticsearch resources after each test run ([#947](https://github.com/CybercentreCanada/howler/issues/947)) ([c0f09de](https://github.com/CybercentreCanada/howler/commit/c0f09dee024371e5d90cbd0d300c32d7dc5a3336))
* **api:** handle elasticsearch 8 errors in datastore retries and searches ([ea2fda1](https://github.com/CybercentreCanada/howler/commit/ea2fda16ee2b22f0c4feeb114e2c3d313ec54480)), refs [#880](https://github.com/CybercentreCanada/howler/issues/880)
* **api:** handle missing records from service getters ([#970](https://github.com/CybercentreCanada/howler/issues/970)) ([4e75318](https://github.com/CybercentreCanada/howler/commit/4e753180fe316507394ff139151e6572f7018463))
* **api:** move case item classification filtering into search policy ([#936](https://github.com/CybercentreCanada/howler/issues/936)) ([a5961d7](https://github.com/CybercentreCanada/howler/commit/a5961d71a43778f15587908569584415ec7fddb7))
* **api:** move case item classification filtering into search policy ([#939](https://github.com/CybercentreCanada/howler/issues/939)) ([a5961d7](https://github.com/CybercentreCanada/howler/commit/a5961d71a43778f15587908569584415ec7fddb7))
* **api:** pass eql access control via filters ([#937](https://github.com/CybercentreCanada/howler/issues/937)) ([aa2d3e7](https://github.com/CybercentreCanada/howler/commit/aa2d3e7391f7159b94e1ced9901c95a5aa92d069))
* **api:** pass eql access control via filters ([#941](https://github.com/CybercentreCanada/howler/issues/941)) ([aa2d3e7](https://github.com/CybercentreCanada/howler/commit/aa2d3e7391f7159b94e1ced9901c95a5aa92d069))
* **api:** retry correlation link conflicts ([#900](https://github.com/CybercentreCanada/howler/issues/900)) ([2a4c5b1](https://github.com/CybercentreCanada/howler/commit/2a4c5b1e3d39a5c202e820975a05a65a61bb6747))
* **api:** return false when updating a missing ILM document ([#949](https://github.com/CybercentreCanada/howler/issues/949)) ([0544ba8](https://github.com/CybercentreCanada/howler/commit/0544ba80acbb347b650b99c3e4baf7763856d83b))
* **api:** route ilm bulk overwrites to existing backing indexes ([#950](https://github.com/CybercentreCanada/howler/issues/950)) ([6767152](https://github.com/CybercentreCanada/howler/commit/676715275ec38484c1ae00d2d9f53824c90f0d61)), refs [#914](https://github.com/CybercentreCanada/howler/issues/914)
* **api:** send a single hit event on hit update ([#955](https://github.com/CybercentreCanada/howler/issues/955)) ([de7cb12](https://github.com/CybercentreCanada/howler/commit/de7cb1225bcfbae37d0aa6d079ff738cd27e70dd)), refs [#954](https://github.com/CybercentreCanada/howler/issues/954)


### Performance Improvements

* **api:** make escollection.get default to no-retry reads ([#945](https://github.com/CybercentreCanada/howler/issues/945)) ([62f141d](https://github.com/CybercentreCanada/howler/commit/62f141dd8a0849cbf1bee15b1acd0b9b3684f54a))


### Code Refactoring

* **api:** remove get_if_exists ([#946](https://github.com/CybercentreCanada/howler/issues/946)) ([0f4c52a](https://github.com/CybercentreCanada/howler/commit/0f4c52aaa594d0cad899ecc873b6b89d14d35f78))
* **api:** remove or justify type ignores hidden from ty ([111be28](https://github.com/CybercentreCanada/howler/commit/111be2819b0b7f03e84f4dffc28b6fe77450df24)), refs [#880](https://github.com/CybercentreCanada/howler/issues/880)


### Tests

* **api:** assert on saved state with an in-memory fake datastore ([#943](https://github.com/CybercentreCanada/howler/issues/943)) ([68e75b7](https://github.com/CybercentreCanada/howler/commit/68e75b7f0edb06940f0b69077580bc5c6812e359))
* **api:** consolidate redundant tests and speed up action tests ([#927](https://github.com/CybercentreCanada/howler/issues/927)) ([a9f2d78](https://github.com/CybercentreCanada/howler/commit/a9f2d7808b28269e5029c1f2ca365a0d84c9a996))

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
