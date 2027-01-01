"""Pure-HTTP Blackboard Gradebook, teacher feedback, rubric, and submission archival.

Uses student-authorized Blackboard Learn REST endpoints (no browser navigation).
Sensitive content (scores, rubric cells, feedback) is only recorded when the server
returns it; unpublished evaluations (``completed=True, published=False`` with no
cells) are recorded as ``marked_unpublished`` without fabricating scores.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin

from .archive_io import safe_archive_path
from .bbml import parse_body
from .content_rules import assessment_number_for_title, normalize_inline, safe_filename
from .redaction import redact_urls_for_error
from .resource_store import file_evidence, file_stat_key, record_stage_evidence
from .safe_fetch import FetchError, HttpFetcher
from .site_config import SiteConfig
from .sync_models import Page
from .url_policy import (
    is_safe_public_https_url,
    is_trusted_attachment_source_url,
    require_blackboard_id,
)

ASSESSMENTS_DIRNAME = "assessments"
FEEDBACK_DIRNAME = "feedback"
BLACKBOARD_DIRNAME = "_blackboard"
SCHEMA_VERSION = "blackboard.grades.v1"
_MAX_PAGES = 50
_SLUG_RE = re.compile(r"[^a-z0-9]+")
# Optional per-column/per-attempt detail a student may simply not be permitted to see;
# any other FetchError (5xx, timeout, malformed JSON) fails the gradebook run.
_OPTIONAL_ATTEMPT_STATUSES: frozenset[int | None] = frozenset({403, 404})


def gradebook_url(course_id: str, *, site_config: SiteConfig) -> str:
    """Canonical resource URL for a course's student gradebook."""
    cid = require_blackboard_id(course_id, label="course id")
    return f"{site_config.origin.rstrip('/')}/learn/api/v1/courses/{cid}/gradebook"


def _bb_url(site_config: SiteConfig, path: str) -> str:
    return urljoin(site_config.origin.rstrip("/") + "/", path.lstrip("/"))


def _fetch_paginated(
    fetcher: HttpFetcher,
    start_path: str,
    *,
    site_config: SiteConfig,
) -> list[dict[str, Any]]:
    """Follow Blackboard ``paging.nextPage`` links under strict same-origin policy."""
    items: list[dict[str, Any]] = []
    next_url: str | None = _bb_url(site_config, start_path)
    seen: set[str] = set()
    for _ in range(_MAX_PAGES):
        if not next_url or next_url in seen:
            break
        seen.add(next_url)
        payload = fetcher.fetch_json(next_url, url_policy=site_config.matches_origin)
        if not isinstance(payload, dict):
            break
        results = payload.get("results")
        if isinstance(results, list):
            items.extend(row for row in results if isinstance(row, dict))
        paging = payload.get("paging")
        raw_next = paging.get("nextPage") if isinstance(paging, dict) else None
        if isinstance(raw_next, str) and raw_next.strip():
            candidate = _bb_url(site_config, raw_next.strip())
            next_url = candidate if site_config.matches_origin(candidate) else None
        else:
            next_url = None
    return items


def _fetch_current_user_id(fetcher: HttpFetcher, *, site_config: SiteConfig) -> str:
    payload = fetcher.fetch_json(
        _bb_url(site_config, "/learn/api/public/v1/users/me"),
        url_policy=site_config.matches_origin,
    )
    user_id = payload.get("id") if isinstance(payload, dict) else None
    if not isinstance(user_id, str) or not user_id.strip():
        raise FetchError("Blackboard /users/me did not return a user id")
    return require_blackboard_id(user_id.strip(), label="user id")


def _grades_fingerprint(grades: list[dict[str, Any]]) -> str:
    """Stable SHA-256 fingerprint over student grade rows for change detection."""
    rows = []
    for row in grades:
        display = row.get("displayGrade") if isinstance(row.get("displayGrade"), dict) else {}
        rows.append({
            "columnId": row.get("columnId"),
            "status": row.get("status"),
            "manualStatus": row.get("manualStatus"),
            "version": row.get("version"),
            "effectiveScore": row.get("effectiveScore"),
            "displayGrade": {
                "score": display.get("score"),
                "grade": display.get("grade"),
                "text": display.get("text"),
                "isOverride": display.get("isOverride"),
            },
            "firstAttemptId": row.get("firstAttemptId"),
            "lastAttemptId": row.get("lastAttemptId"),
            "isExempt": row.get("isExempt"),
        })
    rows.sort(key=lambda item: str(item.get("columnId") or ""))
    encoded = json.dumps(rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def fetch_gradebook_fingerprint(
    fetcher: HttpFetcher,
    course_id: str,
    *,
    site_config: SiteConfig,
) -> str:
    """Lightweight remote fingerprint used by ``GradesProvider.check_revision``."""
    cid = require_blackboard_id(course_id, label="course id")
    user_id = _fetch_current_user_id(fetcher, site_config=site_config)
    query = urlencode({"userId": user_id, "limit": 100})
    grades = _fetch_paginated(
        fetcher,
        f"/learn/api/v1/courses/{cid}/gradebook/grades?{query}",
        site_config=site_config,
    )
    return _grades_fingerprint(grades)


def _turnitin_content_ids(pages: list[Page]) -> set[str]:
    """Identify archived content IDs that link to Turnitin so LTI columns classify cleanly."""
    ids: set[str] = set()
    for page in pages:
        urls = [a.href for a in page.attachments] + [
            str(link.get("href") or "") for link in page.external_links
        ]
        if any("turnitin" in u.lower() for u in urls):
            ids.add(page.content_id)
    return ids


def _classify_source(column: dict[str, Any], grade: dict[str, Any], turnitin_ids: set[str]) -> str:
    handle = str(column.get("scoreProviderHandle") or "").lower()
    content_id = str(column.get("contentId") or "")
    if grade.get("isCalculatedColumnGrade") or (
        column.get("calculationType") and not content_id and not handle
    ):
        return "calculated"
    if "blti" in handle or column.get("ltiDomainId"):
        if content_id and content_id in turnitin_ids:
            return "turnitin"
        return "lti"
    return "blackboard"


def _clean_text_field(value: Any, *, site_config: SiteConfig) -> tuple[str, list[dict[str, str]]]:
    """Extract clean Markdown text and trusted attachment links from a Blackboard text object."""
    if isinstance(value, str):
        parsed = parse_body(value, site_config=site_config)
        links = [{"name": a.filename, "url": a.href} for a in parsed.attachments]
        return parsed.text, links
    if not isinstance(value, dict):
        return "", []
    html = str(value.get("displayText") or value.get("rawText") or "")
    if not html.strip():
        return "", []
    parsed = parse_body(html, site_config=site_config)
    links = [{"name": a.filename, "url": a.href} for a in parsed.attachments]
    return parsed.text, links


def _rubric_definition_index(column: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Index ``rubricAssociations`` by association ID for fast evaluation lookup."""
    associations = column.get("rubricAssociations")
    if not isinstance(associations, list):
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for assoc in associations:
        if not isinstance(assoc, dict):
            continue
        assoc_id = str(assoc.get("id") or "")
        rdef = assoc.get("rubricDefinition")
        if assoc_id and isinstance(rdef, dict):
            indexed[assoc_id] = rdef
    return indexed


def _resolve_rubric(
    evaluation: Any,
    rubric_defs: dict[str, dict[str, Any]],
    *,
    site_config: SiteConfig,
) -> dict[str, Any]:
    """Resolve a Blackboard ``rubricEvaluation`` against its ``rubricDefinition``.

    Blackboard returns ``cells`` whenever graded rubric detail is student-visible
    (even when ``published`` is false on some completed grades), and omits ``cells``
    when an evaluation is marked internally but not yet released.
    """
    if not isinstance(evaluation, dict):
        return {"status": "none"}
    assoc_id = str(evaluation.get("rubricAssociationId") or "")
    rdef = rubric_defs.get(assoc_id) or (next(iter(rubric_defs.values())) if len(rubric_defs) == 1 else {})
    title = normalize_inline(str(rdef.get("title") or ""))
    rubric_type = str(rdef.get("rubricType") or "")
    raw_cells = evaluation.get("cells")
    cells_list = [c for c in raw_cells if isinstance(c, dict)] if isinstance(raw_cells, list) else []
    if not cells_list:
        if evaluation.get("completed") and not evaluation.get("published"):
            return {
                "status": "marked_unpublished",
                "title": title,
                "rubric_type": rubric_type,
                "max_score": evaluation.get("maxScore"),
                "submitted_at": evaluation.get("submitted"),
            }
        return {"status": "none"}

    col_headers: dict[str, str] = {}
    for hdr in rdef.get("columnHeaders") or ():
        if isinstance(hdr, dict) and hdr.get("id"):
            col_headers[str(hdr["id"])] = normalize_inline(str(hdr.get("header") or ""))

    rows_by_id: dict[str, dict[str, Any]] = {}
    cells_by_id: dict[str, dict[str, Any]] = {}
    for row in rdef.get("rows") or ():
        if not isinstance(row, dict) or not row.get("id"):
            continue
        rows_by_id[str(row["id"])] = row
        for cell in row.get("cells") or ():
            if isinstance(cell, dict) and cell.get("id"):
                cells_by_id[str(cell["id"])] = cell

    criteria: list[dict[str, Any]] = []
    for ecell in cells_list:
        row_id = str(ecell.get("rubricRowId") or "")
        cell_id = str(ecell.get("rubricCellId") or "")
        row_def = rows_by_id.get(row_id, {})
        cell_def = cells_by_id.get(cell_id, {})
        col_id = str(cell_def.get("rubricColumnId") or "")
        feedback_text, _ = _clean_text_field(ecell.get("feedback"), site_config=site_config)
        descriptor_text, _ = _clean_text_field(cell_def.get("description"), site_config=site_config)
        criteria.append({
            "criterion": normalize_inline(str(row_def.get("header") or row_id)),
            "position": row_def.get("position"),
            "level": col_headers.get(col_id, ""),
            "points": ecell.get("points") if ecell.get("points") is not None else cell_def.get("points"),
            "percentage": (
                ecell.get("percentage") if ecell.get("percentage") is not None else cell_def.get("percentage")
            ),
            "descriptor": descriptor_text,
            "feedback": feedback_text,
        })
    criteria.sort(key=lambda item: (item["position"] is None, item["position"] or 0))
    return {
        "status": "graded",
        "title": title,
        "rubric_type": rubric_type,
        "max_score": evaluation.get("maxScore"),
        "criteria": criteria,
    }


def _extract_submission_files(attempt: dict[str, Any], *, site_config: SiteConfig) -> list[dict[str, str]]:
    """Extract downloadable student submission file metadata from an attempt payload."""
    raw_files = attempt.get("studentSubmissionFiles")
    if not isinstance(raw_files, list):
        return []
    files: list[dict[str, str]] = []
    for entry in raw_files:
        if not isinstance(entry, dict):
            continue
        file_meta = entry.get("file") if isinstance(entry.get("file"), dict) else {}
        raw_url = str(file_meta.get("permanentUrl") or file_meta.get("url") or "").strip()
        if not raw_url:
            continue
        url = _bb_url(site_config, raw_url) if raw_url.startswith("/") else raw_url
        name = str(entry.get("name") or file_meta.get("fileName") or entry.get("linkName") or "submission").strip()
        files.append({
            "id": str(entry.get("id") or ""),
            "name": name,
            "file_type": str(entry.get("fileType") or "STUDENT"),
            "mime_type": str(file_meta.get("mimeType") or ""),
            "url": url,
        })
    return files


def _collect_attempt_ids(
    fetcher: HttpFetcher,
    course_id: str,
    column_id: str,
    user_id: str,
    grade: dict[str, Any],
    *,
    site_config: SiteConfig,
) -> list[str]:
    """Return ordered unique attempt IDs for one column, querying v2 only when multiple attempts exist."""
    first_id = str(grade.get("firstAttemptId") or "").strip()
    last_id = str(grade.get("lastAttemptId") or "").strip()
    ordered: list[str] = []
    if first_id and last_id and first_id != last_id:
        query = urlencode({"userId": user_id, "limit": 50})
        try:
            v2_attempts = _fetch_paginated(
                fetcher,
                f"/learn/api/public/v2/courses/{course_id}/gradebook/columns/{column_id}/attempts?{query}",
                site_config=site_config,
            )
            for row in v2_attempts:
                aid = str(row.get("id") or "").strip()
                if aid and aid not in ordered:
                    ordered.append(aid)
        except FetchError as exc:
            if exc.http_status not in _OPTIONAL_ATTEMPT_STATUSES:
                raise
    for candidate in (first_id, last_id):
        if candidate and candidate not in ordered:
            ordered.append(candidate)
    valid: list[str] = []
    for aid in ordered:
        try:
            valid.append(require_blackboard_id(aid, label="attempt id"))
        except ValueError:
            continue
    return valid


def fetch_gradebook(
    fetcher: HttpFetcher,
    course_id: str,
    *,
    site_config: SiteConfig,
    pages: list[Page] | None = None,
) -> dict[str, Any]:
    """Fetch full read-only student gradebook, feedback, rubrics, and submission refs over HTTP."""
    cid = require_blackboard_id(course_id, label="course id")
    user_id = _fetch_current_user_id(fetcher, site_config=site_config)
    columns = _fetch_paginated(
        fetcher,
        f"/learn/api/v1/courses/{cid}/gradebook/columns?limit=100",
        site_config=site_config,
    )
    query = urlencode({"userId": user_id, "limit": 100})
    grades = _fetch_paginated(
        fetcher,
        f"/learn/api/v1/courses/{cid}/gradebook/grades?{query}",
        site_config=site_config,
    )
    fingerprint = _grades_fingerprint(grades)
    grades_by_col = {str(g.get("columnId") or ""): g for g in grades if g.get("columnId")}
    turnitin_ids = _turnitin_content_ids(pages or [])

    columns.sort(key=lambda c: (c.get("position") is None, c.get("position") or 0, str(c.get("id") or "")))
    items: list[dict[str, Any]] = []

    for col in columns:
        raw_col_id = str(col.get("id") or "").strip()
        if not raw_col_id:
            continue
        try:
            col_id = require_blackboard_id(raw_col_id, label="column id")
        except ValueError:
            continue
        grade = grades_by_col.get(col_id, {})
        source = _classify_source(col, grade, turnitin_ids)
        display = grade.get("displayGrade") if isinstance(grade.get("displayGrade"), dict) else {}
        attempt_ids = _collect_attempt_ids(fetcher, cid, col_id, user_id, grade, site_config=site_config)

        rubric_defs: dict[str, dict[str, Any]] = {}
        category_name = ""
        if attempt_ids or grade.get("status"):
            try:
                detail = fetcher.fetch_json(
                    _bb_url(
                        site_config,
                        f"/learn/api/v1/courses/{cid}/gradebook/columns/{col_id}"
                        "?expand=gradebookCategory,associatedRubrics,externalGrade",
                    ),
                    url_policy=site_config.matches_origin,
                )
                if isinstance(detail, dict):
                    rubric_defs = _rubric_definition_index(detail)
                    cat = detail.get("gradebookCategory")
                    if isinstance(cat, dict):
                        category_name = normalize_inline(str(cat.get("title") or ""))
            except FetchError as exc:
                if exc.http_status not in _OPTIONAL_ATTEMPT_STATUSES:
                    raise

        attempts: list[dict[str, Any]] = []
        for aid in attempt_ids:
            try:
                raw_attempt = fetcher.fetch_json(
                    _bb_url(site_config, f"/learn/api/v1/courses/{cid}/gradebook/attempts/{aid}"),
                    url_policy=site_config.matches_origin,
                )
            except FetchError as exc:
                # Only a permission/not-found answer is "optional detail missing"; a 5xx, timeout or
                # malformed payload must fail the run rather than publish a truncated gradebook.
                if exc.http_status not in _OPTIONAL_ATTEMPT_STATUSES:
                    raise
                continue
            if not isinstance(raw_attempt, dict):
                continue
            fb_text, fb_links = _clean_text_field(raw_attempt.get("feedbackToUser"), site_config=site_config)
            sub_text, _ = _clean_text_field(raw_attempt.get("studentSubmission"), site_config=site_config)
            rubric = _resolve_rubric(raw_attempt.get("rubricEvaluation"), rubric_defs, site_config=site_config)
            sub_files = _extract_submission_files(raw_attempt, site_config=site_config)
            att_display = (
                raw_attempt.get("displayGrade") if isinstance(raw_attempt.get("displayGrade"), dict) else {}
            )
            attempts.append({
                "attempt_id": aid,
                "status": raw_attempt.get("status"),
                "attempt_date": raw_attempt.get("attemptDate"),
                "graded_date": raw_attempt.get("attemptLastGradedDate") or raw_attempt.get("attemptFirstGradedDate"),
                "graded_via_lti_ags": raw_attempt.get("attemptLastGradedDateViaLtiAgs"),
                "group_attempt_id": raw_attempt.get("groupAttemptId"),
                "display_grade": {
                    "score": att_display.get("score"),
                    "grade": att_display.get("grade"),
                    "text": att_display.get("text"),
                },
                "feedback": fb_text,
                "feedback_links": fb_links,
                "rubric": rubric,
                "submission_text": sub_text,
                "submission_files": sub_files,
            })

        items.append({
            "column_id": col_id,
            "content_id": col.get("contentId"),
            "name": normalize_inline(str(col.get("columnName") or col.get("effectiveColumnName") or col_id)),
            "category": category_name,
            "source": source,
            "due_at": col.get("dueDate"),
            "points_possible": col.get("possible"),
            "grades_released": col.get("gradesReleased"),
            "status": grade.get("status"),
            "display_grade": {
                "score": display.get("score"),
                "grade": display.get("grade"),
                "text": display.get("text"),
                "is_override": bool(display.get("isOverride", False)),
            },
            "exempt": bool(grade.get("isExempt", False)),
            "attempts": attempts,
        })

    return {
        "schema_version": SCHEMA_VERSION,
        "course_id": cid,
        "site_origin": site_config.origin,
        "revision_fingerprint": fingerprint,
        "items": items,
    }


def _slug(name: str, fallback: str) -> str:
    cleaned = _SLUG_RE.sub("-", (name or "").lower()).strip("-")
    return cleaned[:60].rstrip("-") or _SLUG_RE.sub("-", fallback.lower()).strip("-") or "item"


def _format_score(display: dict[str, Any], possible: Any) -> str:
    score = display.get("score")
    grade = display.get("grade") or display.get("text")
    parts: list[str] = []
    if score is not None:
        score_s = f"{score:g}" if isinstance(score, (int, float)) else str(score)
        if possible is not None:
            poss_s = f"{possible:g}" if isinstance(possible, (int, float)) else str(possible)
            parts.append(f"{score_s} / {poss_s}")
        else:
            parts.append(score_s)
    if grade:
        parts.append(str(grade))
    return " · ".join(parts) if parts else "—"


def _render_item_markdown(item: dict[str, Any]) -> str:
    lines = [
        f"# {item['name']}",
        "",
        f"- **Source**: `{item['source']}`",
        f"- **Status**: `{item.get('status') or 'unsubmitted'}`",
        f"- **Grade**: {_format_score(item.get('display_grade') or {}, item.get('points_possible'))}",
    ]
    if item.get("category"):
        lines.append(f"- **Category**: {item['category']}")
    if item.get("due_at"):
        lines.append(f"- **Due**: {item['due_at']}")
    lines.append("")

    attempts = item.get("attempts") or []
    for idx, att in enumerate(attempts, start=1):
        heading = f"## Attempt {idx}" if len(attempts) > 1 else "## Attempt"
        lines.append(heading)
        lines.append("")
        if att.get("attempt_date"):
            lines.append(f"- **Submitted**: {att['attempt_date']}")
        if att.get("graded_date"):
            lines.append(f"- **Graded**: {att['graded_date']}")
        if att.get("status"):
            lines.append(f"- **Attempt Status**: `{att['status']}`")
        att_score = _format_score(att.get("display_grade") or {}, item.get("points_possible"))
        if att_score != "—":
            lines.append(f"- **Attempt Grade**: {att_score}")
        lines.append("")

        if att.get("feedback"):
            lines.extend(["### Instructor Feedback", "", att["feedback"], ""])

        rubric = att.get("rubric") or {}
        if rubric.get("status") == "marked_unpublished":
            lines.extend([
                "### Rubric",
                "",
                "_Marked internally; not yet published by the instructor._",
                "",
            ])
        elif rubric.get("status") == "graded":
            title = f" — {rubric['title']}" if rubric.get("title") else ""
            lines.extend([f"### Rubric{title}", ""])
            lines.append("| Criterion | Level | Score | Feedback |")
            lines.append("|---|---|---|---|")
            for crit in rubric.get("criteria") or []:
                c_name = str(crit.get("criterion") or "").replace("|", "\\|")
                level = str(crit.get("level") or "—").replace("|", "\\|")
                pts = crit.get("points")
                pct = crit.get("percentage")
                score_cell = f"{pts:g}" if isinstance(pts, (int, float)) else (
                    f"{pct:g}%" if isinstance(pct, (int, float)) else "—"
                )
                fb_cell = str(crit.get("feedback") or "—").replace("\n", "<br>").replace("|", "\\|")
                lines.append(f"| {c_name} | {level} | {score_cell} | {fb_cell} |")
            lines.append("")

        if att.get("submission_text"):
            lines.extend(["### Submission Text", "", att["submission_text"], ""])

        files = att.get("submission_files") or []
        if files:
            lines.extend(["### Submitted Files", ""])
            for f in files:
                local_name = f.get("local_name")
                if local_name:
                    lines.append(f"- [{local_name}]({local_name})")
                elif f.get("download_error"):
                    lines.append(f"- {f.get('name', 'submission')} _(download failed: {f['download_error']})_")
                else:
                    lines.append(f"- {f.get('name', 'submission')}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _render_summary_markdown(payload: dict[str, Any], item_links: dict[str, str]) -> str:
    lines = [
        "# Grades and Feedback",
        "",
        f"- **Course ID**: `{payload['course_id']}`",
        "",
        "| Assessment | Source | Due | Status | Grade | Details |",
        "|---|---|---|---|---|---|",
    ]
    for item in payload.get("items") or []:
        name = str(item["name"]).replace("|", "\\|")
        source = item.get("source") or "blackboard"
        due = str(item.get("due_at") or "—")[:10]
        status = str(item.get("status") or "—")
        grade_str = _format_score(item.get("display_grade") or {}, item.get("points_possible")).replace("|", "\\|")
        rel_link = item_links.get(item["column_id"])
        details = f"[feedback.md]({rel_link})" if rel_link else "—"
        lines.append(f"| {name} | `{source}` | {due} | `{status}` | {grade_str} | {details} |")
    lines.append("")
    return "\n".join(lines)


def _has_detail(item: dict[str, Any]) -> bool:
    """Only items with student attempts (or rubric/feedback) need a dedicated feedback folder."""
    return bool(item.get("attempts"))


def _assessment_bucket_for_item(item: dict[str, Any], page_buckets: dict[str, str]) -> str | None:
    """Map a gradebook column to ``assessments/assessment-<N>`` when identifiable, else None."""
    content_id = str(item.get("content_id") or "")
    if content_id:
        bucket = page_buckets.get(content_id, "")
        if bucket.startswith(f"{ASSESSMENTS_DIRNAME}/assessment-"):
            return bucket
    num = assessment_number_for_title(str(item.get("name") or ""))
    if num is not None:
        return f"{ASSESSMENTS_DIRNAME}/assessment-{num}"
    return None


def save_gradebook(
    stage: Path,
    payload: dict[str, Any],
    fetcher: HttpFetcher,
    *,
    site_config: SiteConfig,
    pages: list[Page] | None = None,
) -> dict[str, Any]:
    """Write ``_blackboard/grades.json``, ``assessments/grades.md``, and per-assessment ``feedback/`` artifacts."""
    assessments_dir = safe_archive_path(stage, ASSESSMENTS_DIRNAME, label="assessments directory")
    assessments_dir.mkdir(parents=True, exist_ok=True)
    bb_dir = safe_archive_path(stage, BLACKBOARD_DIRNAME, label="blackboard metadata directory")
    bb_dir.mkdir(parents=True, exist_ok=True)

    page_buckets = {page.content_id: page.bucket for page in (pages or ())}
    detailed_items = [item for item in (payload.get("items") or []) if _has_detail(item)]
    bucket_counts: dict[str, int] = {}
    item_buckets: dict[str, str | None] = {}
    for item in detailed_items:
        bucket = _assessment_bucket_for_item(item, page_buckets)
        item_buckets[item["column_id"]] = bucket
        if bucket is not None:
            bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1

    item_links: dict[str, str] = {}
    submission_files_downloaded = 0
    used_rel_dirs: set[str] = set()

    for item in detailed_items:
        bucket = item_buckets[item["column_id"]]
        slug = _slug(item["name"], item["column_id"])
        if bucket is not None:
            if bucket_counts[bucket] == 1:
                base_rel = f"{bucket}/{FEEDBACK_DIRNAME}"
            else:
                base_rel = f"{bucket}/{FEEDBACK_DIRNAME}/{slug}"
        else:
            base_rel = f"{ASSESSMENTS_DIRNAME}/{FEEDBACK_DIRNAME}/{slug}"

        rel_dir = base_rel
        suffix = 2
        while rel_dir in used_rel_dirs:
            rel_dir = f"{base_rel}-{suffix}"
            suffix += 1
        used_rel_dirs.add(rel_dir)

        item_dir = safe_archive_path(stage, rel_dir, label="grade item directory")
        item_dir.mkdir(parents=True, exist_ok=True)

        used_names: set[str] = {"feedback.md"}
        for att in item.get("attempts") or []:
            for f_entry in att.get("submission_files") or []:
                url = str(f_entry.get("url") or "")
                if not url or not is_trusted_attachment_source_url(url, site_config=site_config):
                    f_entry["download_error"] = "untrusted submission file URL"
                    continue
                fname = safe_filename(str(f_entry.get("name") or "submission"), url)
                if fname.lower() in used_names:
                    stem = Path(fname).stem
                    ext = Path(fname).suffix
                    # Same-name files within one attempt get a running suffix so none overwrites another.
                    suffix = 2
                    while f"{stem}_{suffix}{ext}".lower() in used_names:
                        suffix += 1
                    fname = f"{stem}_{suffix}{ext}"
                used_names.add(fname.lower())
                dest = safe_archive_path(item_dir, fname, label="submission file")
                try:
                    fetcher.download(url, dest, url_policy=is_safe_public_https_url)
                except FetchError as exc:
                    f_entry["download_error"] = redact_urls_for_error(str(exc))
                    continue
                evidence = file_evidence(dest)
                stat_key = file_stat_key(dest)
                if stat_key is not None:
                    record_stage_evidence(dest, stat_key, evidence)
                f_entry["local_name"] = fname
                f_entry["local_path"] = f"{rel_dir}/{fname}"
                f_entry["sha256"] = evidence["sha256"]
                f_entry["size"] = evidence["size"]
                submission_files_downloaded += 1

        fb_path = safe_archive_path(item_dir, "feedback.md", label="feedback markdown")
        fb_path.write_text(_render_item_markdown(item), encoding="utf-8")
        item["feedback_path"] = f"{rel_dir}/feedback.md"
        # Relative link from ``assessments/grades.md`` to this item's feedback.md.
        rel_from_assessments = Path(item["feedback_path"]).relative_to(ASSESSMENTS_DIRNAME).as_posix()
        item_links[item["column_id"]] = rel_from_assessments

    summary_path = safe_archive_path(assessments_dir, "grades.md", label="grades summary markdown")
    summary_path.write_text(_render_summary_markdown(payload, item_links), encoding="utf-8")

    json_path = safe_archive_path(bb_dir, "grades.json", label="grades json")
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    items = payload.get("items") or []
    graded_count = sum(
        1 for it in items
        if (it.get("status") or "").upper() == "GRADED"
        or (it.get("display_grade") or {}).get("score") is not None
    )
    return {
        "status": "downloaded",
        "revision_fingerprint": payload["revision_fingerprint"],
        "item_count": len(items),
        "graded_count": graded_count,
        "submission_file_count": submission_files_downloaded,
    }
