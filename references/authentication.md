# Browser authentication

Read this document when preparing the ego-browser profile or recovering protected access.

## Prepare access

Sign in externally in the browser profile Blackboard will use; the CLI checks browser dependencies lazily when a protected request runs (`ego-browser` is the only browser backend).

- `--browser-session` (on `capture`, `sync`, `fetch`) names an ego-browser task group rather than a cookie profile; closing the task group preserves the profile's login.
- Public document and caption acquisition need no Blackboard browser. If a public YouTube or TED caption attempt fails (e.g., bot check or gated video), `sync` and `fetch` accept `--youtube-cookies-browser BROWSER` as an optional `yt-dlp` fallback.

## Restore access

A detected login failure returns `blackboard.browser_session_required` (exit `4`) and stops acquisition; an inaccessible browser returns `browser.unavailable` (exit `4`). Other resource failures appear individually.

1. Read the current error and `errors[].solution`.
2. Sign in externally in the same browser profile.
3. Run the recovery command from `errors[].solution`.
4. Verify the result against the requested scope.

Completed acquisitions stay reusable, and external batch runners can halt on `blackboard.browser_session_required`. For non-authentication retries, read [archive recovery](archive-state.md#continue-or-retry).
