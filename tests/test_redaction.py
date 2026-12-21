from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from blackboard.redaction import (
    _value_contains_secret_assignment,
    redact_url_for_error,
    redact_urls_for_error,
)


class RedactionBehaviorTests(unittest.TestCase):
    def test_redacts_underscore_hyphen_and_space_separated_secret_keys(self) -> None:
        cases = [
            ("failed: access_token=secret123", "failed: access_token=<redacted>"),
            ("failed: X-Amz-Signature=sig987", "failed: X-Amz-Signature=<redacted>"),
            ("failed: access token=secret456", "failed: access token=<redacted>"),
            ("failed: client secret=topsecret", "failed: client secret=<redacted>"),
            ("failed: key_pair_id=K12345", "failed: key_pair_id=<redacted>"),
            ("failed: api key =abc123", "failed: api key=<redacted>"),
            ("failed: access%5Ftoken=encsecret", "failed: access%5Ftoken=<redacted>"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(redact_urls_for_error(raw), expected)

    def test_preserves_non_secret_assignments(self) -> None:
        text = "course_id=_12345_1 page=2 label=week-1"
        self.assertEqual(redact_urls_for_error(text), text)

    def test_redacts_nested_secret_assignment_in_value_and_url_path(self) -> None:
        self.assertEqual(
            redact_urls_for_error("next=access_token%3Dsecret123"),
            "next=<redacted>",
        )
        self.assertEqual(
            redact_url_for_error("https://example.com/access%20token%3Dsecret/file"),
            "https://example.com/redacted/file",
        )

    def test_redacts_secret_after_long_adversarial_prefix(self) -> None:
        cases = [
            ("_" * 500 + " access_token=secret123", "_" * 500 + " access_token=<redacted>"),
            ("-" * 500 + " X-Amz-Signature=sig987", "-" * 500 + " X-Amz-Signature=<redacted>"),
            ("a " * 500 + "access token=secret456", "a " * 500 + "access token=<redacted>"),
        ]
        for raw, expected in cases:
            with self.subTest(prefix=raw[:8]):
                self.assertEqual(redact_urls_for_error(raw), expected)


class RedactionLinearTimeTests(unittest.TestCase):
    def test_adversarial_runs_complete_in_linear_time(self) -> None:
        # Include both payloads without '=' (fast-path) and payloads with '='
        # (exercises _QUERY_ASSIGNMENT_IN_TEXT directly across the full input).
        payloads = [
            ("url_underscores_500", "https://example.com/" + "_" * 500),
            ("url_underscores_4000", "https://example.com/" + "_" * 4000),
            ("hyphens_500", "-" * 500),
            ("hyphens_4000", "-" * 4000),
            ("spaces_words_500", "a " * 500),
            ("spaces_run_2000", "a" + " " * 2000),
            ("underscores_with_eq_2000", "_" * 2000 + " page=1"),
            ("hyphens_with_eq_2000", "-" * 2000 + " page=1"),
            ("spaces_with_eq_2000", "a" + " " * 2000 + "page=1"),
            ("url_underscores_with_eq_2000", "https://example.com/" + "_" * 2000 + "=1"),
            ("mixed_tokens_with_eq", ("_" * 200 + " " + "-" * 200 + " ") * 5 + "page=1"),
        ]
        for name, payload in payloads:
            with self.subTest(payload=name):
                start = time.perf_counter()
                result = redact_urls_for_error(payload)
                elapsed = time.perf_counter() - start
                self.assertLess(
                    elapsed,
                    0.05,
                    f"{name} took {elapsed * 1000:.2f}ms (expected linear time)",
                )
                self.assertIsInstance(result, str)

    def test_value_contains_secret_assignment_linear_time(self) -> None:
        payloads = [
            "_" * 4000,
            "-" * 4000,
            "a " * 2000,
            "_" * 2000 + " page=1",
            "-" * 2000 + " page=1",
        ]
        for payload in payloads:
            with self.subTest(prefix=payload[:8], length=len(payload)):
                start = time.perf_counter()
                found = _value_contains_secret_assignment(payload)
                elapsed = time.perf_counter() - start
                self.assertFalse(found)
                self.assertLess(
                    elapsed,
                    0.05,
                    f"took {elapsed * 1000:.2f}ms (expected linear time)",
                )


if __name__ == "__main__":
    unittest.main()
