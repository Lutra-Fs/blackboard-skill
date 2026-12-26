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
    clean,
    redact_url_for_error,
    redact_urls_for_error,
    stable_url,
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


    def test_redacts_relative_urls_and_auth_or_cookie_headers_in_errors(self) -> None:
        err = (
            "REST /learn/api/public/v1/courses/_123_1/contents"
            ";jsessionid=MARKER_JSESS_001?access_token=MARKER_REL_TOK_003"
            " failed: HTTP 500 (Cookie: BbRouter=MARKER_COOKIE_004;"
            " Authorization: Basic MARKER_BASIC_005)"
        )
        scrubbed = redact_urls_for_error(err)
        for marker in (
            "MARKER_JSESS_001",
            "MARKER_REL_TOK_003",
            "MARKER_COOKIE_004",
            "MARKER_BASIC_005",
        ):
            self.assertNotIn(marker, scrubbed)
        self.assertIn("/learn/api/public/v1/courses/_123_1/contents", scrubbed)
        self.assertEqual(redact_urls_for_error(scrubbed), scrubbed)

        # Relative URL with matrix param only (no query string)
        self.assertEqual(
            redact_urls_for_error(
                "GET /webapps/portal%3bjsessionid=MARKER_REL_001/page failed"
            ),
            "GET /webapps/portal/page failed",
        )

        # Auth and cookie header variants
        header_cases = [
            ("Authorization: Basic MARKER_BASIC_001", "MARKER_BASIC_001"),
            ('Authorization: Digest username="u", nonce="n", response="MARKER_DIGEST_002"', "MARKER_DIGEST_002"),
            ("Proxy-Authorization: Basic MARKER_PROXY_003", "MARKER_PROXY_003"),
            ("Cookie: BbRouter=MARKER_COOKIE_004; JSESSIONID=MARKER_COOKIE_005", "MARKER_COOKIE_004"),
            ("Cookie: BbRouter=MARKER_COOKIE_004; JSESSIONID=MARKER_COOKIE_005", "MARKER_COOKIE_005"),
            ("Set-Cookie: BbRouter=MARKER_SETCOOKIE_006; Path=/; HttpOnly", "MARKER_SETCOOKIE_006"),
            ("Authorization: Bearer MARKER_BEARER_007", "MARKER_BEARER_007"),
            ("Bearer MARKER_BEARER_008", "MARKER_BEARER_008"),
        ]
        for raw, marker in header_cases:
            with self.subTest(raw=raw):
                redacted = redact_urls_for_error(raw)
                self.assertNotIn(marker, redacted)
                self.assertEqual(redact_urls_for_error(redacted), redacted)


class StableUrlAndCleanTests(unittest.TestCase):
    def test_stable_url_strips_matrix_parameters_and_encoded_semicolons(self) -> None:
        cases = [
            (
                "https://bb.example.edu/webapps/portal;jsessionid=MARKER_JSESS_001/page",
                "https://bb.example.edu/webapps/portal/page",
            ),
            (
                "https://bb.example.edu/webapps/portal%3bjsessionid=MARKER_JSESS_001/page",
                "https://bb.example.edu/webapps/portal/page",
            ),
            (
                "https://bb.example.edu/webapps/portal%253Bjsessionid=MARKER_JSESS_001/page?version=2",
                "https://bb.example.edu/webapps/portal/page?version=2",
            ),
            (
                "https://bb.example.edu/access%20token%3DMARKER_PATH_001/file?version=2",
                "https://bb.example.edu/redacted/file?version=2",
            ),
            (
                "https://bb.example.edu/https%3A%2F%2Fevil.example%2Fsecret/file",
                "https://bb.example.edu/redacted/file",
            ),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                result = stable_url(raw)
                self.assertEqual(result, expected)
                self.assertNotIn("MARKER_", result)

    def test_stable_url_drops_nested_secret_queries_and_preserves_benign_params(self) -> None:
        self.assertEqual(
            stable_url(
                "https://bb.example.edu/webapps/content/view"
                "?next=access_token%3DMARKER_NESTED_002&version=2"
            ),
            "https://bb.example.edu/webapps/content/view?version=2",
        )
        self.assertEqual(
            stable_url(
                "https://bb.example.edu/webapps/content/view"
                "?next=https%3A%2F%2Fbb.example.edu%2Fportal%3Bjsessionid%3DMARKER_NESTED_003"
                "&course_id=_12345_1"
            ),
            "https://bb.example.edu/webapps/content/view?course_id=_12345_1",
        )

    def test_clean_scrubs_urls_protocol_relative_and_parameterized_relative_urls(self) -> None:
        # Protocol-relative URLs
        proto_rel = (
            "redirect //bb.example.edu/webapps/portal;jsessionid=MARKER_PROTO_001"
            "/page?token=MARKER_PROTO_002&version=2"
        )
        scrubbed_proto = clean(proto_rel)
        self.assertEqual(
            scrubbed_proto,
            "redirect //bb.example.edu/webapps/portal/page?version=2",
        )

        # Relative URL with matrix param and benign + secret query params
        self.assertEqual(
            clean("GET /webapps/portal%3bjsessionid=MARKER_REL_001/page?offset=200&token=MARKER_REL_002"),
            "GET /webapps/portal/page?offset=200",
        )

        # Bearer tokens remain masked in clean()
        self.assertEqual(
            clean("Use Bearer MARKER_BEARER_001 for the API"),
            "Use Bearer [redacted] for the API",
        )

    def test_clean_preserves_benign_lecture_and_code_text(self) -> None:
        samples = [
            "course_id=_12345_1 page=2 /courses/week-1/notes.md",
            "key=value state=ready design=modular author=Smith",
            "HTTP headers: Cookie: session cookies are sent by the browser.",
            "HTTP headers: Authorization: clients authenticate before accessing resources.",
            "const ratio = a /b; //comment;note",
            "Ask about /bar? or /regex/g; in lecture 3.",
        ]
        for text in samples:
            with self.subTest(text=text):
                self.assertEqual(clean(text), text)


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
            ("auth_header_spaces_2000", "Authorization" + " " * 2000 + "Basic token"),
            ("cookie_header_spaces_2000", "Cookie" + " " * 2000 + "a=1"),
            ("relative_path_2000", "/learn/api/" + "_" * 2000 + "?page=1"),
        ]
        for name, payload in payloads:
            with self.subTest(fn="redact_urls_for_error", payload=name):
                start = time.perf_counter()
                result = redact_urls_for_error(payload)
                elapsed = time.perf_counter() - start
                self.assertLess(
                    elapsed,
                    0.05,
                    f"{name} took {elapsed * 1000:.2f}ms (expected linear time)",
                )
                self.assertIsInstance(result, str)
            with self.subTest(fn="clean", payload=name):
                start = time.perf_counter()
                result = clean(payload)
                elapsed = time.perf_counter() - start
                self.assertLess(
                    elapsed,
                    0.05,
                    f"clean({name}) took {elapsed * 1000:.2f}ms (expected linear time)",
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
