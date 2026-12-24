# Changelog

## [1.0.0](https://github.com/CybercentreCanada/howler/compare/mcp-v0.1.1...mcp-v1.0.0) (2026-12-24)

- **Index Field Discovery** _(breaking change)_: Replaced `get_hit_fields` with `get_index_fields`, which returns valid fields for a selected index and can filter them with a regular expression. Update MCP clients to call `get_index_fields(index="hit")` for hit queries ([#674](https://github.com/CybercentreCanada/howler/pull/674)).
- **Record Validation** _(new feature)_: Added `validate_records` to check hit or event records against Howler's validation rules and return rejected records with reasons; validation does not ingest records ([#670](https://github.com/CybercentreCanada/howler/pull/670)).
- **API Key Backend Authentication** _(new feature)_: Added opt-in API key authentication for backend requests while callers continue to authenticate through the MCP JWKS. Configure `HOWLER_API_AUTH_MODE=apikey` with a Howler username and API key or key file to use the key's ACL for backend permissions.
- **Versioned API Routing** _(technical update)_: MCP now uses `/api` as its base URL and selects API versions per request to support both v1 and v2 endpoints. Operators with a custom `HOWLER_API_BASE_URL` should remove its `/v1` suffix ([#670](https://github.com/CybercentreCanada/howler/pull/670)).
- **Iconify Tool Descriptions** _(improvement)_: Added descriptions to the Iconify search and existence-check tools so MCP clients can discover and validate icons for dossier leads and pivots.

## Changelog

The native release baseline is **v0.1.1**. This baseline is recorded in the release manifest; no generated release entry is created for it. Earlier MCP release notes are archived in the [historical release archive](../docs/RELEASES.md#howler-mcp-v011).
