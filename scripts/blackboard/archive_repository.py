from __future__ import annotations

import json
import os
import re
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .archive_io import (
    ArchiveIntegrityError,
    atomic_write_json,
    fsync_directory,
    load_course_tree,
    load_json_object,
    safe_archive_path,
    safe_path_component,
    utc_now_iso,
)
from .content_rules import (
    assessment_number_for_title,
    normalize_block,
    sha256_text,
)
from .sync_models import Attachment, Page
from .site_config import SiteConfig


def snapshot_id(tree: dict[str, Any]) -> str:
    """The published generation label, or ``legacy`` for pre-generation archives."""
    return tree.get("generation_id") or "legacy"


def attachment_urls(links: dict[str, Any]) -> list[str]:
    raw = links.get("attachments")
    if not isinstance(raw, list):
        raise ArchiveIntegrityError("links.json attachments must be a JSON array")
    return [
        str(item.get("href"))
        for item in raw
        if isinstance(item, dict) and item.get("href")
    ]


def verify_node_links(node: dict[str, Any], links: dict[str, Any]) -> list[str]:
    """Verify one published tree node against its page links artifact."""
    node_id = str(node.get("id") or "unknown")
    actual_urls = attachment_urls(links)
    expected_count = int(node.get("attachment_count") or 0)
    if len(actual_urls) != expected_count:
        raise ArchiveIntegrityError(
            f"attachment count mismatch for {node_id}: tree={expected_count}, links={len(actual_urls)}"
        )

    recorded_urls = node.get("attachment_urls")
    if recorded_urls is not None:
        if not isinstance(recorded_urls, list) or any(not isinstance(value, str) for value in recorded_urls):
            raise ArchiveIntegrityError(f"attachment_urls is invalid for {node_id}")
        if set(recorded_urls) != set(actual_urls):
            raise ArchiveIntegrityError(f"attachment URL identity mismatch for {node_id}")
    return actual_urls


class ArchiveState:
    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.blackboard_root = safe_archive_path(self.root, "_blackboard")
        self.course_tree_path = self.blackboard_root / "course-tree.json"
        self.existing_tree = load_course_tree(self.course_tree_path) or {}
        self.old_hashes = {n["id"]: n.get("page_text_sha256") for n in self.existing_tree.get("nodes", [])}

    def bucket_for_page(self, page: Page) -> str:
        hierarchy_text = " > ".join([*page.breadcrumbs, page.parent_title or "", page.title])
        assessment_number = assessment_number_for_title(hierarchy_text)
        if assessment_number is None:
            return page.bucket

        base = self.root / "20_Assessments"
        if base.exists():
            candidates = sorted(
                path for path in base.iterdir()
                if path.is_dir() and re.search(rf"\bAssessment\s*{assessment_number}(?:\b|[A-Za-z])", path.name, re.IGNORECASE)
            )
            if candidates:
                return str(candidates[0].relative_to(self.root))

        return page.bucket

    def load_generation_tree(self, generation_id: str, *, expected_run_id: str | None = None) -> dict[str, Any]:
        safe_generation = safe_path_component(generation_id, label="metadata generation id")
        tree_path = safe_archive_path(
            self.root,
            Path("_blackboard/generations") / safe_generation / "course-tree.json",
            label="prepared course tree",
        )
        tree = load_course_tree(tree_path, required=True)
        assert tree is not None
        if tree.get("generation_id") != safe_generation:
            raise ArchiveIntegrityError(f"Prepared course tree generation mismatch: {tree_path}")
        if expected_run_id is not None and tree.get("run_id") != expected_run_id:
            raise ArchiveIntegrityError(f"Prepared course tree does not belong to run {expected_run_id}")
        return tree

    def validate_tree_structure(
        self,
        tree: dict[str, Any],
        *,
        expected_run_id: str | None = None,
    ) -> tuple[str, list[tuple[str, Path, dict[str, Any]]]]:
        """Validate tree generation/path invariants without reading page files."""
        if expected_run_id is not None and tree.get("run_id") != expected_run_id:
            raise ArchiveIntegrityError(
                f"Published course tree does not belong to resumable run {expected_run_id}"
            )
        generation_id = str(tree.get("generation_id") or "")
        if generation_id:
            generation_id = safe_path_component(generation_id, label="metadata generation id")
        entries: list[tuple[str, Path, dict[str, Any]]] = []
        verified_dirs: set[str] = set()
        for node in tree["nodes"]:
            content_id = safe_path_component(str(node.get("id") or ""), label="published content id")
            page_dir = safe_archive_path(
                self.root,
                str(node.get("page_dir") or ""),
                label=f"published page directory for {content_id}",
                root_resolved=True,
                verified_dirs=verified_dirs,
            )
            if generation_id:
                expected_page_dir = safe_archive_path(
                    self.root,
                    Path("_blackboard/generations") / generation_id / "pages" / content_id,
                    label=f"generation page directory for {content_id}",
                    root_resolved=True,
                    verified_dirs=verified_dirs,
                )
                if page_dir != expected_page_dir:
                    raise ArchiveIntegrityError(
                        f"Published tree mixes metadata generations for {content_id}: {page_dir}"
                    )
            entries.append((content_id, page_dir, node))
        return generation_id, entries

    def load_tree_pages(
        self,
        tree: dict[str, Any],
        *,
        expected_run_id: str | None = None,
        verify_page_files: bool = True,
    ) -> list[Page]:
        """Rehydrate pages selected by one tree payload.

        With ``verify_page_files`` False and an embedded ``links`` index, pages come
        from ``course-tree.json`` alone — avoiding hundreds of iCloud dataless materializations.
        """
        generation_id, entries = self.validate_tree_structure(tree, expected_run_id=expected_run_id)
        tree_course_id = str(tree.get("course_id") or "")
        tree_site_origin = str(tree.get("site_origin") or "").strip()
        pages: list[Page] = []
        for content_id, page_dir, node in entries:
            embedded_links = node.get("links")
            if not verify_page_files and isinstance(embedded_links, dict):
                raw_attachments = embedded_links.get("attachments")
                if not isinstance(raw_attachments, list) or any(not isinstance(item, dict) for item in raw_attachments):
                    raise ArchiveIntegrityError(f"Published tree has invalid embedded attachments: {content_id}")
                attachments = [
                    Attachment(
                        text=str(item.get("text") or ""),
                        href=str(item.get("href") or ""),
                        mime_type=str(item.get("mime_type")) if item.get("mime_type") else None,
                        source_kind=str(item.get("source_kind")) if item.get("source_kind") else None,
                        original_filename=str(item.get("original_filename")) if item.get("original_filename") else None,
                    )
                    for item in raw_attachments
                ]
                breadcrumbs = [str(value) for value in (node.get("breadcrumbs") or [])]
                pages.append(Page(
                    content_id=content_id,
                    title=str(node.get("title") or content_id),
                    parent_title=str(node.get("parent_title")) if node.get("parent_title") else None,
                    parent_id=str(node.get("parent_id")) if node.get("parent_id") else None,
                    depth=max(0, len(breadcrumbs) - 1),
                    breadcrumbs=breadcrumbs,
                    url=str(node.get("fetched_url") or ""),
                    body_text="",
                    attachments=attachments,
                    child_links=list(embedded_links.get("child_pages") or []),
                    external_links=list(embedded_links.get("external_links") or []),
                    unresolved_assets=list(embedded_links.get("unresolved_embedded_assets") or []),
                    node_type_hint=str(node.get("node_type") or "") or None,
                    description_text="",
                    due_at=str(node.get("due_at")) if node.get("due_at") else None,
                ))
                continue
            source = load_json_object(page_dir / "source.json", required=True)
            links = load_json_object(page_dir / "links.json", required=True)
            assert source is not None and links is not None
            if source.get("content_id") != content_id:
                raise ArchiveIntegrityError(f"Published page source identity mismatch: {page_dir}")
            if generation_id and source.get("course_id") != tree_course_id:
                raise ArchiveIntegrityError(f"Published page course identity mismatch: {page_dir}")
            if tree_site_origin and source.get("site_origin") != tree_site_origin:
                raise ArchiveIntegrityError(f"Published page site identity mismatch: {page_dir}")
            raw_attachments = links.get("attachments")
            if not isinstance(raw_attachments, list) or any(not isinstance(item, dict) for item in raw_attachments):
                raise ArchiveIntegrityError(f"Published page has invalid attachments: {page_dir}")
            attachments = [
                Attachment(
                    text=str(item.get("text") or ""),
                    href=str(item.get("href") or ""),
                    mime_type=str(item.get("mime_type")) if item.get("mime_type") else None,
                    source_kind=str(item.get("source_kind")) if item.get("source_kind") else None,
                    original_filename=str(item.get("original_filename")) if item.get("original_filename") else None,
                )
                for item in raw_attachments
            ]
            markdown_path = page_dir / "page.md"
            if not markdown_path.is_file():
                raise ArchiveIntegrityError(f"Published page markdown is missing: {markdown_path}")
            markdown = markdown_path.read_text(encoding="utf-8")
            expected_hash = str(source.get("page_text_sha256") or "")
            body, description = _extract_page_texts(markdown, expected_body_hash=expected_hash)
            if not expected_hash or sha256_text(normalize_block(body)) != expected_hash:
                raise ArchiveIntegrityError(f"Published page text hash mismatch: {page_dir}")
            expected_description_hash = str(source.get("description_text_sha256") or "")
            if expected_description_hash and sha256_text(normalize_block(description)) != expected_description_hash:
                raise ArchiveIntegrityError(f"Published page description hash mismatch: {page_dir}")
            breadcrumbs = [str(value) for value in (source.get("breadcrumbs") or node.get("breadcrumbs") or [])]
            pages.append(Page(
                content_id=content_id,
                title=str(source.get("title") or node.get("title") or content_id),
                parent_title=str(source.get("parent_title")) if source.get("parent_title") else None,
                parent_id=str(source.get("parent_id")) if source.get("parent_id") else None,
                depth=max(0, len(breadcrumbs) - 1),
                breadcrumbs=breadcrumbs,
                url=str(source.get("fetched_url") or node.get("fetched_url") or ""),
                body_text=body,
                attachments=attachments,
                child_links=list(links.get("child_pages") or []),
                external_links=list(links.get("external_links") or []),
                unresolved_assets=list(links.get("unresolved_embedded_assets") or []),
                node_type_hint=str(source.get("node_type") or node.get("node_type") or "") or None,
                description_text=description,
                due_at=str(source.get("due_at")) if source.get("due_at") else None,
            ))
        return pages

    def verify_snapshot(self, tree: dict[str, Any] | None, *, verify_page_files: bool = True) -> list[Page]:
        """Verify one published tree and return its pages.

        Nodes must agree with published attachment inventory/URLs, text/description
        hashes, due date and parent. With ``verify_page_files`` False, embedded ``links``
        nodes are checked against that index alone (no page file opened).
        """
        if not tree or not isinstance(tree.get("nodes"), list):
            raise ArchiveIntegrityError("Published course tree is missing or invalid")
        pages = self.load_tree_pages(tree, verify_page_files=verify_page_files)
        for node, page in zip(tree["nodes"], pages, strict=True):
            verify_node_links(node, {"attachments": [a.to_dict() for a in page.attachments]})
            page_files_read = verify_page_files or not isinstance(node.get("links"), dict)
            if page_files_read and node.get("page_text_sha256") and node["page_text_sha256"] != page.text_hash:
                raise ArchiveIntegrityError("Tree/source text hash disagreement")
            if page_files_read and node.get("description_text_sha256"):
                if node["description_text_sha256"] != sha256_text(normalize_block(page.description_text)):
                    raise ArchiveIntegrityError("Tree/source description hash disagreement")
            if "due_at" in node and node.get("due_at") != page.due_at:
                raise ArchiveIntegrityError("Tree/source due-date disagreement")
            if node.get("parent_id") != page.parent_id:
                raise ArchiveIntegrityError("Tree/source parent disagreement")
        return pages


class MetadataWriter:
    def __init__(
        self,
        state: ArchiveState,
        course_id: str,
        *,
        run_id: str | None = None,
        generation_id: str | None = None,
        site_config: SiteConfig,
    ) -> None:
        self.state = state
        self.course_id = course_id
        self.site = site_config
        self.run_id = safe_path_component(run_id or uuid.uuid4().hex, label="metadata generation id")
        self.generation_id = safe_path_component(
            generation_id or self.run_id,
            label="metadata generation id",
        )
        self.last_generation_id: str | None = None
        self.last_tree_payload: dict[str, Any] | None = None

    def write_page_artifacts(
        self,
        pages: list[Page],
        crawl_status: dict[str, Any],
        *,
        defer_publish: bool = False,
    ) -> tuple[int, int, bool]:
        new_pages = 0
        changed_pages = 0
        nodes: list[dict[str, Any]] = []
        safe_to_replace = bool(crawl_status.get("safe_to_replace"))

        published_root = safe_archive_path(self.state.root, Path("_blackboard/generations") / self.generation_id)
        staging_root = safe_archive_path(self.state.root, Path("_blackboard/generations") / f".{self.generation_id}.staging")
        if staging_root.exists() or published_root.exists():
            raise ArchiveIntegrityError(
                f"Metadata generation already exists and will not be overwritten: {self.generation_id}"
            )
        seen_ids: set[str] = set()
        for page in pages:
            content_id = safe_path_component(page.content_id, label="Blackboard content id")
            if content_id in seen_ids:
                raise ArchiveIntegrityError(f"Duplicate Blackboard content id: {content_id!r}")
            seen_ids.add(content_id)

        staging_root.mkdir(parents=True, exist_ok=False)
        published_stage = False
        try:
            for page in pages:
                text = normalize_block(page.body_text)
                description_text = normalize_block(page.description_text)
                page_hash = sha256_text(text)
                description_hash = sha256_text(description_text)
                if page.content_id not in self.state.old_hashes:
                    new_pages += 1
                elif self.state.old_hashes.get(page.content_id) != page_hash:
                    changed_pages += 1

                content_id = safe_path_component(page.content_id, label="Blackboard content id")
                page_dir = published_root / "pages" / content_id
                staged_page_dir = staging_root / "pages" / content_id
                source = self._source_for(page, page_hash, description_hash=description_hash)
                links = {
                    "attachments": [attachment.to_dict() for attachment in page.attachments],
                    "child_pages": page.child_links,
                    "external_links": page.external_links,
                    "unresolved_embedded_assets": page.unresolved_assets,
                }
                markdown = self._page_markdown(page, text, description_text=description_text)
                self._validate_staged_page(
                    page,
                    page_hash,
                    description_hash,
                    staged_page_dir,
                    markdown=markdown,
                    source=source,
                    links=links,
                )
                staged_page_dir.mkdir(parents=True, exist_ok=False)
                # Staging is private and unpublished until os.replace(staging_root, published_root),
                # so direct writes avoid thousands of redundant per-file fsync() calls on APFS/iCloud.
                (staged_page_dir / "page.md").write_text(markdown, encoding="utf-8")
                with (staged_page_dir / "links.json").open("w", encoding="utf-8") as handle:
                    json.dump(links, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                with (staged_page_dir / "source.json").open("w", encoding="utf-8") as handle:
                    json.dump(source, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                nodes.append(self._node_for(page, page_hash, page_dir, source=source, links=links))

            nodes.sort(key=lambda node: (node.get("breadcrumbs") or [], node.get("title") or ""))
            tree_payload = {
                "schema_version": 2,
                "course_id": self.course_id,
                "site_origin": self.site.origin,
                "site_config": self.site.to_dict(),
                "run_id": self.run_id,
                "generation_id": self.generation_id,
                "generated_at": utc_now_iso(),
                "previous_snapshot": self.state.existing_tree.get("generation_id"),
                "generator": "scripts/blackboard_cli.py",
                "crawl": crawl_status,
                "nodes": nodes,
            }
            if not safe_to_replace:
                tree_payload["rejected_as_shallow"] = True
                tree_payload["preserved_course_tree"] = str(self.state.course_tree_path)
            atomic_write_json(staging_root / "course-tree.json", tree_payload)
            self.state.blackboard_root.mkdir(parents=True, exist_ok=True)
            os.replace(staging_root, published_root)
            published_stage = True
        except BaseException:
            if not published_stage:
                shutil.rmtree(staging_root, ignore_errors=True)
            raise
        fsync_directory(published_root.parent)
        self.last_generation_id = self.generation_id
        self.last_tree_payload = tree_payload
        if safe_to_replace:
            if not defer_publish:
                self.publish_generation(self.generation_id)
        return new_pages, changed_pages, safe_to_replace

    def publish_generation(self, generation_id: str) -> dict[str, Any]:
        """Atomically select a complete immutable generation as the course tree."""
        if (
            generation_id == self.last_generation_id
            and self.last_tree_payload is not None
            and self.last_tree_payload.get("generation_id") == generation_id
            and self.last_tree_payload.get("run_id") == self.run_id
        ):
            tree_payload = self.last_tree_payload
        else:
            tree_payload = self.state.load_generation_tree(
                generation_id,
                expected_run_id=self.run_id,
            )
        # This replacement is the logical course commit marker. Downloads and
        # the attachment index are additive, so readers of the previous tree
        # remain valid until this pointer changes.
        atomic_write_json(self.state.course_tree_path, tree_payload)
        keep = {generation_id}
        if tree_payload.get("previous_snapshot"):
            keep.add(str(tree_payload["previous_snapshot"]))
        self._prune_old_generations(keep)
        return tree_payload

    def _prune_old_generations(self, keep: set[str]) -> None:
        """Retain the current and immediate previous generations; prune older ones."""
        generations_dir = safe_archive_path(self.state.root, "_blackboard/generations", root_resolved=True)
        if not generations_dir.is_dir():
            return
        for entry in list(generations_dir.iterdir()):
            if not entry.is_dir() or entry.is_symlink() or entry.name.startswith(".") or entry.name in keep:
                continue
            shutil.rmtree(entry, ignore_errors=True)

    def _validate_staged_page(
        self,
        page: Page,
        page_hash: str,
        description_hash: str,
        page_dir: Path,
        *,
        markdown: str,
        source: dict[str, Any],
        links: dict[str, Any],
    ) -> None:
        if not markdown.startswith(f"# {page.title}\n"):
            raise ArchiveIntegrityError(f"Staged page markdown failed validation: {page_dir / 'page.md'}")
        extracted_body, extracted_description = _extract_page_texts(
            markdown,
            expected_body_hash=page_hash,
        )
        if sha256_text(normalize_block(extracted_body)) != page_hash:
            raise ArchiveIntegrityError(f"Staged page body round-trip failed validation: {page_dir / 'page.md'}")
        if sha256_text(normalize_block(extracted_description)) != description_hash:
            raise ArchiveIntegrityError(f"Staged page description round-trip failed validation: {page_dir / 'page.md'}")
        if source.get("content_id") != page.content_id or source.get("page_text_sha256") != page_hash:
            raise ArchiveIntegrityError(f"Staged page source identity failed validation: {page_dir}")
        expected_description_hash = str(source.get("description_text_sha256") or "")
        if expected_description_hash != description_hash:
            raise ArchiveIntegrityError(f"Staged page description identity failed validation: {page_dir}")
        attachments = links.get("attachments")
        if not isinstance(attachments, list) or len(attachments) != len(page.attachments):
            raise ArchiveIntegrityError(f"Staged page attachment inventory failed validation: {page_dir}")

    def _source_for(
        self,
        page: Page,
        page_hash: str,
        *,
        description_hash: str | None = None,
    ) -> dict[str, Any]:
        if description_hash is None:
            description_hash = sha256_text(normalize_block(page.description_text))
        return {
            "course_id": self.course_id,
            "site_origin": self.site.origin,
            "content_id": page.content_id,
            "title": page.title,
            "node_type": page.node_type,
            "parent_id": page.parent_id,
            "parent_title": page.parent_title,
            "breadcrumbs": page.breadcrumbs,
            "normalized_bucket": page.bucket,
            "fetched_url": page.url,
            "captured_at": utc_now_iso(),
            "page_text_sha256": page_hash,
            "description_text_sha256": description_hash,
            "due_at": page.due_at,
            "attachment_count": len(page.attachments),
            "attachment_urls": [attachment.href for attachment in page.attachments if attachment.href],
            "child_page_count": len(page.child_links),
            "external_link_count": len(page.external_links),
            "unresolved_embedded_asset_count": len(page.unresolved_assets),
        }

    def _node_for(
        self,
        page: Page,
        page_hash: str,
        page_dir: Path,
        *,
        source: dict[str, Any] | None = None,
        links: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if source is None:
            source = self._source_for(page, page_hash)
        if links is None:
            links = {
                "attachments": [attachment.to_dict() for attachment in page.attachments],
                "child_pages": page.child_links,
                "external_links": page.external_links,
                "unresolved_embedded_assets": page.unresolved_assets,
            }
        return {
            "id": page.content_id,
            "title": page.title,
            "node_type": page.node_type,
            "parent_id": page.parent_id,
            "parent_title": page.parent_title,
            "breadcrumbs": page.breadcrumbs,
            "normalized_bucket": page.bucket,
            "page_dir": str(page_dir.relative_to(self.state.root)),
            "fetched_url": page.url,
            "page_text_sha256": source["page_text_sha256"],
            "description_text_sha256": source["description_text_sha256"],
            "due_at": source["due_at"],
            "attachment_count": source["attachment_count"],
            "attachment_urls": source["attachment_urls"],
            "child_page_count": source["child_page_count"],
            "external_link_count": source["external_link_count"],
            "unresolved_embedded_asset_count": source["unresolved_embedded_asset_count"],
            "captured_at": source["captured_at"],
            "links": links,
        }

    def _page_markdown(self, page: Page, text: str, description_text: str | None = None) -> str:
        lines = [
            f"# {page.title}",
            "",
            f"- Content ID: `{page.content_id}`",
            f"- Node Type: `{page.node_type}`",
            f"- Parent ID: `{page.parent_id or ''}`",
            f"- Parent Title: {page.parent_title or ''}",
            f"- Normalized Bucket: `{page.bucket}`",
            f"- Source URL: {page.url}",
            f"- Breadcrumbs: {' > '.join(page.breadcrumbs)}",
            f"- Unresolved Embedded Assets: `{len(page.unresolved_assets)}`",
        ]
        normalized_description = (
            description_text if description_text is not None else normalize_block(page.description_text)
        )
        body_content = text or "No visible body text extracted."
        metadata: list[str] = []
        if page.due_at:
            metadata.append(f"- Due ({self.site.display_timezone}): `{_local_due_display(page.due_at, self.site.display_timezone)}`")
            metadata.append(f"- Due (UTC source): `{page.due_at}`")
        token = _section_boundary_token(
            "\n".join(lines),
            normalized_description,
            body_content,
            "\n".join(metadata),
        )
        if normalized_description:
            lines.extend([
                "",
                "## Description",
                "",
                _section_start_marker("description", token),
                normalized_description,
                _section_end_marker("description", token),
            ])
        lines.extend([
            "",
            "## Body",
            "",
            _section_start_marker("body", token),
            body_content,
            _section_end_marker("body", token),
        ])
        if metadata:
            lines.extend(["", "## Blackboard Metadata", "", *metadata])
        lines.extend(["", f"<!-- blackboard-section-boundary: {token} -->", ""])
        return "\n".join(lines)


_SECTION_BOUNDARY_RE = re.compile(r"^<!-- blackboard-section-boundary: ([0-9a-f]+) -->$")


def _section_boundary_token(*parts: str) -> str:
    """Return a deterministic hex token guaranteed not to appear in any part."""
    seed = "\0".join(parts)
    counter = 0
    while True:
        candidate = sha256_text(f"{seed}\0{counter}")[:16]
        if all(candidate not in part for part in parts):
            return candidate
        counter += 1


def _section_start_marker(section_key: str, token: str) -> str:
    return f"<!-- blackboard-section:{section_key}:start:{token} -->"


def _section_end_marker(section_key: str, token: str) -> str:
    return f"<!-- blackboard-section:{section_key}:end:{token} -->"


def _extract_page_texts(markdown: str, *, expected_body_hash: str) -> tuple[str, str]:
    """Extract normalized-ready body and description sections from ``page.md``."""
    body = _markdown_section(markdown, "Body")
    description = _markdown_section(markdown, "Description")
    if body == "No visible body text extracted." and expected_body_hash == sha256_text(""):
        body = ""
    return body, description


def _markdown_section(markdown: str, heading: str) -> str:
    """Read one generated ``##`` section without consuming later sections."""
    trimmed = markdown.rstrip("\n")
    last_line = trimmed.rsplit("\n", 1)[-1] if trimmed else ""
    match = _SECTION_BOUNDARY_RE.match(last_line)
    if match:
        token = match.group(1)
        section_key = heading.lower()
        start_marker = f"\n{_section_start_marker(section_key, token)}\n"
        end_marker = f"\n{_section_end_marker(section_key, token)}\n"
        start_idx = markdown.find(start_marker)
        if start_idx < 0:
            return ""
        content_start = start_idx + len(start_marker)
        if markdown.find(start_marker, content_start) >= 0:
            raise ArchiveIntegrityError(f"Duplicate {heading} section start marker in page markdown")
        end_idx = markdown.find(end_marker, content_start)
        if end_idx < 0:
            raise ArchiveIntegrityError(f"Missing {heading} section end marker in page markdown")
        if markdown.find(end_marker, end_idx + len(end_marker)) >= 0:
            raise ArchiveIntegrityError(f"Duplicate {heading} section end marker in page markdown")
        return markdown[content_start:end_idx]

    # Legacy fallback for archives written before collision-proof section markers.
    marker = f"\n## {heading}\n\n"
    if marker not in markdown:
        return ""
    section = markdown.split(marker, 1)[1]
    next_heading = section.find("\n## ")
    if next_heading >= 0:
        section = section[:next_heading]
    return section.rstrip()


def _local_due_display(value: str, timezone_name: str = "Australia/Sydney") -> str:
    """Render an API timestamp in the configured display timezone."""
    from zoneinfo import ZoneInfo

    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        local = parsed.astimezone(ZoneInfo(timezone_name))
        return local.strftime("%Y-%m-%d %H:%M %Z")
    except (TypeError, ValueError):
        # Keep malformed upstream data visible rather than hiding it during
        # rendering; the raw value remains the source of truth in source.json.
        return value
