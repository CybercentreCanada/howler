# Changelog

## [1.0.0](https://github.com/CybercentreCanada/howler/compare/mcp-v0.1.1...mcp-v1.0.0) (2026-12-30)

- **Index Field Discovery** _(breaking change)_: Field discovery now accepts an index and optional regex filter; update MCP clients to replace `get_hit_fields` with `get_index_fields(index=...)` ([#674](https://github.com/CybercentreCanada/howler/pull/674)).
- **Backend API-Key Authentication** _(new feature)_: Added opt-in API-key authentication for Howler requests using a dedicated backend account; configure `HOWLER_API_AUTH_MODE=apikey`, `HOWLER_API_USERNAME`, and an API key or key file to use the account's permissions instead of forwarding caller tokens.
- **Record Validation** _(new feature)_: Added `validate_records` to check hit or event records against Howler and return per-record validation errors without ingesting them ([#670](https://github.com/CybercentreCanada/howler/pull/670)).
- **Howler API Routing** _(technical update)_: MCP requests now use an API base URL ending in `/api` and include versioned route paths; update custom `HOWLER_API_BASE_URL` values that still end in `/api/v1` ([#670](https://github.com/CybercentreCanada/howler/pull/670)).
- **Iconify Tool Descriptions** _(bugfix)_: Added descriptions and parameter guidance to the Iconify search and icon-check tools so MCP clients can identify and use them correctly.

## Changelog

The native release baseline is **v0.1.1**. This baseline is recorded in the release manifest; no generated release entry is created for it. Earlier MCP release notes are archived in the [historical release archive](../docs/RELEASES.md#howler-mcp-v011).
