# Pure-HTTP LTI handshakes and minimal CookieProvider seam

All course **Capture**, **Fetch**, LTI tool launches (Panopto and Leganto), and opt-in gradebook reads run over HTTP rather than driving browser page navigation or DOM/cookie polling scripts. The browser backend (`ego-browser`) sits behind a minimal `CookieProvider` protocol whose sole runtime job is reading scoped session cookies via CDP `Network.getCookies`.

## Considered Options

- **Keep browser DOM/cookie polling as an automatic fallback**: Masks broken HTTP handshakes, keeps hundreds of lines of fragile injected JavaScript and subprocess polling alive, and binds every provider to browser automation.
- **Pure-HTTP LTI 1.1/1.3 replay with strict per-hop origin and cookie scoping**: Replays OIDC login initiation, signed `id_token` handoffs, and Panopto WebForms postbacks directly in `lti_http.py`, merges minted tool cookies into `CookieStore` (persisted across TTL refreshes without touching Blackboard's own host cookies), and fails closed with `SessionRequired` when authentication expires.

## Consequences

- `BrowserSession` performs no page navigation; alternative cookie runtimes only need to implement `CookieProvider`.
- Non-standard SAML/JavaScript LTI tenants that cannot complete HTTP handshakes fail closed instead of silently launching hidden browser tabs.
- `RateLimitedError` is a sibling of `FetchError` under `AcquisitionError`, so per-item `except FetchError` handlers cannot swallow HTTP 429 rate limits.
