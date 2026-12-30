---
status: accepted
---

# Let automation-only accounts create, vote on, and maintain annotations

Accounts whose only type is `automation_basic` or `automation_advanced` can create annotations through `POST /api/v2/annotation`, vote on annotations they do not own, and maintain annotations they own through edit, delete, lock, and recapture. This lets automated producers and maintainers work without also being given the `user` type.

The account needs the relevant read and write privileges, clearance for the annotation and target classifications, and a match against any custom access filter. It cannot use the `analyst` source method, which is reserved for `user` and `admin` accounts. As with other callers, an owner cannot vote on its own annotation and only an administrator can unlock an annotation.

## Consequences

- General reads and searches of annotations, hits and events through the API still require the `user` or `admin` type.
- Create and successful single-annotation mutation responses include the annotation. Bulk delete continues to return per-ID results. The create response includes the captured `value` and `snapshot`, so an automation-only account can see the content of a target it annotates, even though it cannot read that target directly.
- Deleting the caller's verdict when no such verdict exists returns an error without annotation content for automation-only accounts; it is not an alternate annotation read endpoint.
