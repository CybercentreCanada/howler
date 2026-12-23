---
status: accepted
---

# Keep annotation classification independent of target reclassification

An annotation's classification is set at creation time and is not automatically updated when its target hit or event is reclassified. Annotations are separate operational records with their own access-control marking rather than derived views of the target record.

At creation time, an annotation inherits the target's current classification by default, and callers cannot create an annotation with a classification less restrictive than the target's current classification or higher than their own clearance. Once stored, access checks on annotation GET, search, and websocket delivery evaluate the annotation's own classification marking, while target existence is checked separately where applicable.

## Consequences

- Reclassifying a hit or event (up or down) does not mutate or reclassify existing annotations linked to it; an annotation retains the classification assigned when it was created (unless explicitly updated on the annotation itself).
- Raising a target's classification does not hide previously created annotations from readers cleared for the annotation's stored classification, including any field value snapshot captured when the annotation was created.
- Lowering a target's classification does not automatically expose annotations created under a higher marking.
- Code, reviews, and tests must treat this independence as intentional—as verified by `test_target_reclassification_preserves_annotation_classification`—and must not introduce implicit cross-record reclassification coupling on target updates.
