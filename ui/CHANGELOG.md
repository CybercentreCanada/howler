# Changelog

## [3.3.0](https://github.com/CybercentreCanada/howler/compare/ui-v3.2.0...ui-v3.3.0) (2026-12-24)

- **Case Rule Triggers** _(new feature)_: Case rules can now run on selected hit events, including creation, promotion, demotion, and label changes, giving users control over when matching hits are added to or moved into a case ([#894](https://github.com/CybercentreCanada/howler/pull/894)).
- **Hit Assignment Notifications** _(new feature)_: Notifications now identify hits assigned to you, show the assigning analyst when available, and link directly to the hit ([#940](https://github.com/CybercentreCanada/howler/pull/940)).
- **Clue Action Forms** _(bugfix)_: Pinned JSON Forms to version 3.8 to prevent enum fields in clue action forms from crashing with MUI 7.

## [3.2.0](https://github.com/CybercentreCanada/howler/compare/ui-v3.1.0...ui-v3.2.0) (2026-12-21)

- **Resizable Case Panes** _(new feature)_: Case panes can now be resized and collapsed, with an activity bar and keyboard shortcuts (Alt+Shift+1 and Alt+Shift+2) for toggling the items and details panes ([#890](https://github.com/CybercentreCanada/howler/pull/890)).
- **Shared Case List Selection** _(new feature)_: Case lists now share hit search's record selection and context menus, and event records have their own route ([#889](https://github.com/CybercentreCanada/howler/pull/889)).
- **Analytic Notifications** _(new feature)_: Added a notifications card to the home page, shown when someone comments on your analytic, with options to mark notifications as read or unread and to delete them ([#727](https://github.com/CybercentreCanada/howler/pull/727)).
- **Howler AI Integration** _(new feature)_: Added an AI Triage action to the action and operation steps, with support for optional action arguments ([#702](https://github.com/CybercentreCanada/howler/pull/702)).
- **Temporarily Disable Filters** _(new feature)_: Hit search filters, sorts, spans, and views can now be temporarily disabled and re-enabled without removing them ([#640](https://github.com/CybercentreCanada/howler/pull/640)).
- **Case Destruction Confirmation** _(new feature)_: Deleting case folders and items now asks for confirmation, with folder deletion warning that everything inside it will be removed ([#711](https://github.com/CybercentreCanada/howler/pull/711)).
- **Pivot Descriptions** _(improvement)_: Pivots now support an optional description that can be edited in the pivot form and displayed on pivot links.
- **Documentation Improvements** _(improvement)_: Added case documentation to the help pages and expanded and clarified the advanced search and dossier documentation in English and French ([#651](https://github.com/CybercentreCanada/howler/pull/651)).
- **Clue UI Update** _(technical update)_: Updated `@cccsaurora/clue-ui` to 1.5.1.
- **TUI Update** _(technical update)_: Updated the bundled TUI packages to 4.0.12.
- **Pnpm Lockfile Repair** _(technical update)_: Repaired the pnpm lockfile.
- **Unstored Fields Prompt** _(bugfix)_: The UI now passes the unstored fields option through to the search API.
- **Failed Response ETag Caching** _(bugfix)_: ETags from failed responses are no longer cached.
- **Case Folder Menu Ordering** _(bugfix)_: Case folder menu entries are now sorted ([#888](https://github.com/CybercentreCanada/howler/pull/888)).
- **Long Indicator URLs** _(bugfix)_: Long URLs in the indicators of the hit banner are now truncated ([#665](https://github.com/CybercentreCanada/howler/pull/665)).
- **Monaco Theme Generation** _(bugfix)_: Fixed the generation of a compatible Monaco editor theme from the Howler theme ([#666](https://github.com/CybercentreCanada/howler/pull/666)).
- **Handlebars Helper Fixes** _(bugfix)_: Fixed parsing of nested JSON and improved handling of special characters in the replace helper ([#826](https://github.com/CybercentreCanada/howler/pull/826)).
- **Dropdown Actions View** _(bugfix)_: Fixed the layout of the hit actions dropdown.
- **Help Page Fixes** _(bugfix)_: Fixed the overview help page and the documentation on the compact and dense layouts.
- **UI Image Startup** _(bugfix)_: Fixed the UI image startup and the demo Docker Compose configuration ([#710](https://github.com/CybercentreCanada/howler/pull/710)).

## Changelog

The native release baseline is **v3.1.0**. This baseline is recorded in the release manifest; no generated release entry is created for it. Earlier UI release notes are archived in the [historical release archive](../docs/RELEASES.md#howler-ui-v310).
