# Page hierarchy and source mappings

Read this document when connecting local evidence to its course source.

## Read source evidence

`_blackboard/course-tree.json` records the current captured pages. Use `parent_id` and `breadcrumbs` to trace source hierarchy; top-level pages can carry a boundary `parent_id` whose enclosing course container is not captured as its own page.

| File in a page directory | Content |
|---|---|
| `page.md` | Readable text and source context. |
| `links.json` | `attachments`, `child_pages`, `external_links`, and `unresolved_embedded_assets`. |
| `source.json` | Page identity and capture source metadata. |

Use `files` for registered paths and actual on-disk `present` status, and connect files to source pages via recorded page and attachment identities (`source_pages` in `status`/`change diff`, or URLs in `links.json`). An `asset_id` identifies an acquisition target by kind and stable URL; read page text and acquired files to interpret content, and check `files` or `status` to confirm whether an LTI tool launch link's documents or captions were actually acquired.

## Preserve the course layout

Select the course root from its applicable instructions and existing layout. The CLI controls file placement and content-addressed filename collisions, so ordinary `fetch` preserves registered paths and local annotations. For reviewed changes or file deletion, read [change plans](change-plan.md).
