# Changelog

## [0.3.0](https://github.com/CybercentreCanada/howler/compare/sentinel-v0.2.0...sentinel-v0.3.0) (2026-12-24)

- **Sentinel Case Ingestion** _(new feature)_: Sentinel incidents are now ingested as native Howler cases containing the incident, alert, and evidence hits, with stable IDs preventing duplicates on replay. Existing Sentinel records are not migrated or backfilled ([#687](https://github.com/CybercentreCanada/howler/pull/687)).
- **Tenant Organization Mapping** _(new feature)_: Sentinel ingestion now maps each incident's exact `tenantId` to a configured Howler organization and rejects missing or unmapped tenants. Configure `tenant_mapping` for every tenant before sending incidents ([#685](https://github.com/CybercentreCanada/howler/pull/685)).
- **Reliable Post-Write Processing** _(backend improvement)_: Sentinel incident creates and status updates now use Howler's post-write processing; correlation enqueue failures are retained for retry, and processing warnings are returned with the ingest response ([#871](https://github.com/CybercentreCanada/howler/pull/871), [#860](https://github.com/CybercentreCanada/howler/pull/860)).
- **Batched Incident Replay Lookups** _(backend improvement)_: Sentinel now loads existing case hits in bounded multi-get batches during incident replay, reducing index search work while preserving case order ([#924](https://github.com/CybercentreCanada/howler/pull/924)).

## Changelog

The native release baseline is **v0.2.0**. This baseline is recorded in the release manifest; no generated release entry is created for it. See the [historical release archive](../../docs/RELEASES.md) for earlier repository-wide release notes, where applicable.
