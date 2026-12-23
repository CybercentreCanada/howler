---
status: accepted
---

# Let automation-only accounts create annotations

Accounts whose only type is `automation_basic` or `automation_advanced` can create annotations through `POST /api/v2/annotation`, so that automated producers can ingest them without also being given the `user` type.

The account needs read and write privilege, clearance for the target's classification, and a match against any custom access filter on the target. It cannot use the `analyst` source method, which is reserved for `user` and `admin` accounts.

## Consequences

- Reading and searching annotations, hits and events through the API still requires the `user` or `admin` type.
- The create response includes the captured `value` and `snapshot`, so an automation-only account can see the content of a target it annotates, even though it cannot read that target directly.
