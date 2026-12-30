# Unavailable resources remain coverage gaps

A **Resource** marked `unavailable` stays in **Coverage** **Gaps** rather than turning **Coverage** complete. Confirming that a broken link or removed item cannot be acquired documents the reason and stops blind retries, but it never means the material was archived; only an explicit `exclude` **Decision** removes a **Resource** from scope.

## Consequences

- `validate` continues to exit `1` whenever any `unavailable` **Gap** exists, so downstream callers and agents cannot mistake a reviewed failure for a complete **Course Archive**.
