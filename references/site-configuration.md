# Site configuration

Read this document for optional service origins and trusted attachment hosts.

## Supply the site

Supply a full course URL or a course ID with `--site URL` on the first capture (the project has no institutional preset); subsequent commands reuse the site context recorded in the archive.

For optional integrations or custom trusted hosts, pass `--site-config PATH` instead of `--site`:

```json
{
  "origin": "https://learn.example.edu",
  "trusted_hosts": ["files.example.edu"],
  "leganto_origin": "https://library.example.edu",
  "panopto_origin": "https://video.example.edu",
  "display_timezone": "Europe/London"
}
```

## Configure optional services

| Field | Behavior |
|---|---|
| `origin` | Required Blackboard site origin. Its exact origin (scheme, host, port) is trusted for attachments. |
| `trusted_hosts` | Additional explicitly trusted attachment hosts. |
| `trusted_host_suffixes` | Explicitly trusted host suffixes with multiple labels (e.g. `example.edu`). |
| `leganto_origin` | Origin for the optional reading-list integration. |
| `panopto_origin` | Origin for the optional Panopto integration. |
| `display_timezone` | Display timezone (IANA name; default `UTC`). |
| `ultra_supported` | Set `false` to disable Ultra discovery and route shells. |

Omitting integration origins leaves those integrations unavailable while ordinary course capture stays usable.

## Select trusted hosts

Explicitly configured sites and trusted hosts can use internal addresses (including IPv4 and IPv6), and TLS certificate verification stays enabled. When `origin` uses HTTPS, `trusted_hosts` and `trusted_host_suffixes` also require HTTPS; cleartext HTTP is only allowed for trusted hosts when `origin` itself is explicitly configured with HTTP (prefer HTTPS where supported). Redirects to unrelated internal or loopback hosts remain rejected.
