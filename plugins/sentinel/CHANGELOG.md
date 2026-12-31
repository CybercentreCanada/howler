# Changelog

## [0.3.0](https://github.com/CybercentreCanada/howler/compare/sentinel-v0.2.0...sentinel-v0.3.0) (2026-12-31)

- **Native Sentinel Case Ingestion** _(breaking change)_: New Sentinel incidents are now stored as native Howler cases with a summary hit, alert hits, and separate evidence hits. Upgrade to an API release newer than 4.2.0; existing Sentinel bundles and evidence records are not migrated ([#687](https://github.com/CybercentreCanada/howler/pull/687), [#953](https://github.com/CybercentreCanada/howler/pull/953)).
- **Tenant Organization Mapping** _(new feature)_: Sentinel ingestion now assigns organizations from configured tenant IDs; configure `tenant_mapping` for every tenant or its incidents are rejected with HTTP 400 ([#685](https://github.com/CybercentreCanada/howler/pull/685)).
- **Reliable Post-Write Processing** _(backend improvement)_: Persisted Sentinel hits now pass through Howler's shared post-write processing, and failed correlation enqueueing is retained for retry with a warning instead of repeating completed create actions ([#871](https://github.com/CybercentreCanada/howler/pull/871), [#860](https://github.com/CybercentreCanada/howler/pull/860)).
- **Versioned Case Events** _(bugfix)_: Case events now include the version of the saved case, allowing clients to recognize the latest state and avoid applying stale updates ([#953](https://github.com/CybercentreCanada/howler/pull/953)).
- **Current Case Hit Lookup** _(backend improvement)_: Case reconciliation now loads descendant hits in bounded real-time multi-get batches, keeping updates aligned with stored case membership ([#924](https://github.com/CybercentreCanada/howler/pull/924)).

## Changelog

The native release baseline is **v0.2.0**. This baseline is recorded in the release manifest; no generated release entry is created for it. See the [historical release archive](../../docs/RELEASES.md) for earlier repository-wide release notes, where applicable.
