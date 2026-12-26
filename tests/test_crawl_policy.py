from __future__ import annotations

import statistics
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from blackboard.crawl_policy import evaluate_crawl_completeness
from blackboard.sync_models import Page


def _page(
    content_id: str,
    *,
    title: str | None = None,
    parent_id: str | None = None,
    parent_title: str | None = None,
    depth: int = 0,
    breadcrumbs: list[str] | None = None,
    body_text: str = 'Body',
) -> Page:
    label = title or f'Page {content_id}'
    return Page(
        content_id=content_id,
        title=label,
        parent_title=parent_title,
        parent_id=parent_id,
        depth=depth,
        breadcrumbs=breadcrumbs if breadcrumbs is not None else [label],
        url=f'https://learn.example.edu/ultra/courses/_1_1/outline/edit/document/{content_id}',
        body_text=body_text,
    )


def _make_flat_boundary(count: int) -> list[Page]:
    return [
        _page(
            f'_{i}_1',
            title=f'Item {i}',
            parent_id='_course_root_1',
            parent_title='_course_root_1',
            depth=0,
            breadcrumbs=[f'Item {i}'],
            body_text=f'Body {i}',
        )
        for i in range(count)
    ]


def _make_deep_chain(count: int) -> list[Page]:
    return [
        _page(
            f'_{i}_1',
            title=f'Node {i}',
            parent_id=None if i == 0 else f'_{i - 1}_1',
            parent_title=None if i == 0 else f'Node {i - 1}',
            depth=i,
            breadcrumbs=[f'Node {i}'],
            body_text=f'Body {i}',
        )
        for i in range(count)
    ]


class CrawlPolicyTests(unittest.TestCase):
    def test_duplicate_node_ids_are_flagged(self) -> None:
        pages = [
            _page('_1_1', title='First'),
            _page('_1_1', title='Duplicate'),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertEqual(result['status'], 'blocked')
        self.assertFalse(result['complete'])
        self.assertFalse(result['safe_to_replace'])
        self.assertEqual(result['reasons'], ['duplicate-node-id'])

    def test_boundary_parents_are_sorted_and_allowed(self) -> None:
        pages = [
            _page('_1_1', parent_id='_container_b', parent_title='_container_b', depth=0, breadcrumbs=['One']),
            _page('_2_1', parent_id='_container_a', parent_title='_container_a', depth=0, breadcrumbs=['Two']),
            _page('_3_1', parent_id='_container_b', parent_title='_container_b', depth=0, breadcrumbs=['Three']),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertEqual(result['status'], 'complete')
        self.assertTrue(result['complete'])
        self.assertEqual(result['reasons'], [])
        self.assertEqual(result['boundary_parent_ids'], ['_container_a', '_container_b'])

    def test_missing_parent_is_flagged_when_not_boundary(self) -> None:
        cases = [
            # depth != 0
            _page('_1_1', parent_id='_missing_1', parent_title='_missing_1', depth=1, breadcrumbs=['One']),
            # len(breadcrumbs) != 1
            _page('_2_1', parent_id='_missing_2', parent_title='_missing_2', depth=0, breadcrumbs=['Root', 'Two']),
            # parent_title != parent_id
            _page('_3_1', parent_id='_missing_3', parent_title='Missing Folder', depth=0, breadcrumbs=['Three']),
        ]
        for page in cases:
            with self.subTest(content_id=page.content_id):
                result = evaluate_crawl_completeness([page], {})
                self.assertFalse(result['complete'])
                self.assertEqual(result['reasons'], ['missing-parent'])
                self.assertEqual(result['boundary_parent_ids'], [])

    def test_self_loop_is_detected(self) -> None:
        pages = [_page('_1_1', parent_id='_1_1')]
        result = evaluate_crawl_completeness(pages, {})
        self.assertFalse(result['complete'])
        self.assertEqual(result['reasons'], ['parent-cycle'])

    def test_multi_node_cycle_is_detected(self) -> None:
        pages = [
            _page('_1_1', parent_id='_3_1', depth=1, breadcrumbs=['A']),
            _page('_2_1', parent_id='_1_1', depth=1, breadcrumbs=['B']),
            _page('_3_1', parent_id='_2_1', depth=1, breadcrumbs=['C']),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertFalse(result['complete'])
        self.assertEqual(result['reasons'], ['parent-cycle'])

    def test_lasso_cycle_is_detected(self) -> None:
        pages = [
            _page('_tail_1', parent_id='_entry_1', depth=2, breadcrumbs=['Tail']),
            _page('_entry_1', parent_id='_loop_1', depth=1, breadcrumbs=['Entry']),
            _page('_loop_1', parent_id='_entry_1', depth=1, breadcrumbs=['Loop']),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertFalse(result['complete'])
        self.assertEqual(result['reasons'], ['parent-cycle'])

    def test_disconnected_cyclic_component_after_acyclic_components_is_detected_once(self) -> None:
        pages = [
            # Acyclic component populates the verified set first.
            _page('_ok_root', parent_id=None, depth=0),
            _page('_ok_child', parent_id='_ok_root', depth=1),
            _page('_ok_leaf', parent_id='_ok_child', depth=2),
            # Disconnected cyclic components later in iteration order.
            _page('_cyc1_a', parent_id='_cyc1_b', depth=1),
            _page('_cyc1_b', parent_id='_cyc1_a', depth=1),
            _page('_cyc2_a', parent_id='_cyc2_b', depth=1),
            _page('_cyc2_b', parent_id='_cyc2_a', depth=1),
        ]
        result = evaluate_crawl_completeness(pages, {})
        self.assertFalse(result['complete'])
        self.assertEqual(result['reasons'], ['parent-cycle'])
        self.assertEqual(result['reasons'].count('parent-cycle'), 1)

    def test_scaling_remains_linear_for_deep_chain_and_flat_boundary(self) -> None:
        for name, builder in (
            ('flat_boundary', _make_flat_boundary),
            ('deep_chain', _make_deep_chain),
        ):
            with self.subTest(topology=name):
                small_pages = builder(200)
                large_pages = builder(2000)

                small_result = evaluate_crawl_completeness(small_pages, {})
                large_result = evaluate_crawl_completeness(large_pages, {})
                self.assertTrue(small_result['complete'])
                self.assertTrue(large_result['complete'])

                small_samples = []
                large_samples = []
                for _ in range(5):
                    t0 = time.perf_counter()
                    evaluate_crawl_completeness(small_pages, {})
                    small_samples.append(time.perf_counter() - t0)

                    t0 = time.perf_counter()
                    evaluate_crawl_completeness(large_pages, {})
                    large_samples.append(time.perf_counter() - t0)

                ratio = statistics.median(large_samples) / statistics.median(small_samples)
                self.assertLess(
                    ratio,
                    25.0,
                    f'{name} 2000/200 median runtime ratio {ratio:.2f}x exceeded linear bound',
                )


if __name__ == '__main__':
    unittest.main()
