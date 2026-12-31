import importlib.util
import io
import json
import os
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("nogon_drain", ROOT / "bin" / "drain_nogon_queue.py")
nogon = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nogon)


class DrainTests(unittest.TestCase):
    def setUp(self):
        self.safe_url_patcher = patch.object(nogon, "is_safe_http_url", return_value=True)
        self.safe_url_patcher.start()
        self.addCleanup(self.safe_url_patcher.stop)
        nogon.stop_event.clear()

    def test_empty_batch_response_is_retry(self):
        with patch.object(nogon, "post_json", return_value=(200, "")):
            result = nogon.send_batch_to_nogon(
                "https://example.invalid/api/batch",
                "https://example.invalid/api/add",
                "token",
                [{"url": "https://example.com/a"}],
            )
        self.assertEqual("retry", result[0][0])

    def test_non_object_batch_result_is_retry(self):
        with patch.object(nogon, "post_json", return_value=(200, '{"results":["unknown"]}')):
            result = nogon.send_batch_to_nogon(
                "https://example.invalid/api/batch",
                "https://example.invalid/api/add",
                "token",
                [{"url": "https://example.com/a"}],
            )
        self.assertEqual("retry", result[0][0])

    def test_invalid_lines_are_reported_and_versions_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            queue = os.path.join(directory, "queue.processing")
            rows = [
                "{invalid",
                json.dumps({"payload": {"url": "https://example.com/a", "title": "old"}}),
                json.dumps({"payload": {"url": "https://example.com/a", "title": "new"}}),
                json.dumps({"payload": {"url": "https://example.com/video.mp4"}}),
            ]
            Path(queue).write_text("\n".join(rows) + "\n", encoding="utf-8")
            skipped = []
            batches = list(nogon.iter_stream_batches([queue], 100, 1000000, skipped))

        payloads = [payload for batch in batches for payload in batch]
        self.assertEqual(["old", "new"], [payload["title"] for payload in payloads])
        self.assertEqual({"invalid_json", "media_excluded"}, {item["reason"] for item in skipped})

    def test_url_validation_rejects_malformed_hosts(self):
        invalid_urls = [
            "http://quentin%20durward/",
            "http://d%C3%A9mo%20api%20de%20floutage%20%22speedy%20gonzales%22/",
            "https://exa mple.com/article",
            "https://user:secret@example.com/article",
            "https://example.com:bad/article",
            "http://999.999.999.999/article",
        ]
        for url in invalid_urls:
            with self.subTest(url=url):
                self.assertFalse(nogon.is_valid_http_url(url))

    def test_url_validation_accepts_international_and_ip_urls(self):
        valid_urls = [
            "https://démo.example/article",
            "https://example.com:8443/article?utm_source=test",
            "http://[2001:4860:4860::8888]/article",
        ]
        for url in valid_urls:
            with self.subTest(url=url):
                self.assertTrue(nogon.is_valid_http_url(url))

    def test_orphan_retry_is_recovered_without_processing(self):
        with tempfile.TemporaryDirectory() as directory:
            processing = os.path.join(directory, "queue.processing")
            retry = processing + ".tmp"
            Path(retry).write_text("retry\n", encoding="utf-8")
            nogon.recover_interrupted_queue(processing, retry)
            self.assertEqual("retry\n", Path(processing).read_text(encoding="utf-8"))
            self.assertFalse(os.path.exists(retry))

    def test_conflicting_processing_and_retry_are_preserved(self):
        with tempfile.TemporaryDirectory() as directory:
            processing = os.path.join(directory, "queue.processing")
            retry = processing + ".tmp"
            Path(processing).write_text("processing\n", encoding="utf-8")
            Path(retry).write_text("retry\n", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                nogon.recover_interrupted_queue(processing, retry)
            self.assertEqual("processing\n", Path(processing).read_text(encoding="utf-8"))
            self.assertEqual("retry\n", Path(retry).read_text(encoding="utf-8"))

    def test_rotation_is_atomic(self):
        with tempfile.TemporaryDirectory() as directory:
            base = os.path.join(directory, "queue.jsonl")
            processing = base + ".processing"
            incoming = base + ".in"
            Path(base).write_text("article\n", encoding="utf-8")
            nogon.rotate_incoming_to_processing(base, base + ".lock", incoming, processing)
            self.assertFalse(os.path.exists(base))
            self.assertEqual("article\n", Path(processing).read_text(encoding="utf-8"))

    def test_read_errors_are_not_hidden(self):
        with tempfile.TemporaryDirectory() as directory:
            queue = os.path.join(directory, "queue")
            Path(queue).write_text("x", encoding="utf-8")
            real_open = open

            def denied(path, *args, **kwargs):
                if path == queue:
                    raise PermissionError("denied")
                return real_open(path, *args, **kwargs)

            with patch("builtins.open", denied):
                with self.assertRaises(PermissionError):
                    nogon.count_lines_streaming([queue])

    def test_usernames_do_not_collide(self):
        self.assertNotEqual(
            nogon.sanitize_username("alice@example.com"),
            nogon.sanitize_username("alice_example.com"),
        )

    def test_origin_is_forwarded(self):
        captured = {}

        def fake_post(url, token, body, **kwargs):
            captured.update(kwargs)
            return 200, '{"results":[{"status":200}]}'

        with patch.object(nogon, "post_json", fake_post):
            result = nogon.send_batch_to_nogon(
                "https://example.invalid/api/batch",
                "https://example.invalid/api/add",
                "token",
                [{"url": "https://example.com/a"}],
                origin="https://nogon.example.com",
            )
        self.assertEqual("sent", result[0][0])
        self.assertEqual("https://nogon.example.com", captured["origin"])

    def test_http_dead_letter_contains_reason(self):
        with tempfile.TemporaryDirectory() as directory:
            incoming = os.path.join(directory, "nogon-queue-alice.jsonl.in")
            Path(incoming).write_text(
                json.dumps({"payload": {"url": "https://example.com/a"}}) + "\n",
                encoding="utf-8",
            )
            nogon.stop_event.clear()
            with patch.object(nogon, "DATA_DIR", directory), \
                    patch.object(nogon, "USE_BATCH", False), \
                    patch.object(nogon, "REQUEST_DELAY", 0), \
                    patch.object(
                        nogon, "resolve_nogon_credentials",
                        return_value=("https://example.invalid/api/add", "token", True, ""),
                    ), \
                    patch.object(
                        nogon, "send_single_to_nogon", return_value=("dead", 422, "Article refusé"),
                    ):
                self.assertTrue(nogon.drain_user("alice"))
            dead_path = os.path.join(directory, "nogon-dead-alice.jsonl")
            entry = json.loads(Path(dead_path).read_text(encoding="utf-8"))
        self.assertEqual("http_422", entry["reason"])
        self.assertEqual(422, entry["http_code"])
        self.assertEqual("Article refusé", entry["error"])

    def test_error_messages_are_redacted(self):
        raw = json.dumps({"error": "Refus pour https://user:secret@example.com/a?token=secret"})
        message = nogon.error_message(raw)
        self.assertEqual("Refus pour [URL expurgée]", message)
        self.assertNotIn("secret", message)

    def test_http_error_details_are_preserved(self):
        error = urllib.error.HTTPError(
            "https://example.invalid/api/add",
            422,
            "Unprocessable",
            {},
            io.BytesIO(b'{"error":"Refus https://user:secret@example.com/a"}'),
        )
        with patch.object(nogon, "post_json", side_effect=error):
            result = nogon.send_single_to_nogon(
                "https://example.invalid/api/add", "token", {"url": "https://example.com/a"}
            )
        self.assertEqual(("dead", 422, "Refus [URL expurgée]"), result)

    def test_batch_error_details_are_preserved(self):
        payload = {"url": "https://example.com/a"}
        response = json.dumps({"results": [{"status": 422, "error": "Article refusé"}]})
        with patch.object(nogon, "post_json", return_value=(200, response)):
            result = nogon.send_batch_to_nogon(
                "https://example.invalid/api/batch",
                "https://example.invalid/api/add",
                "token",
                [payload],
            )
        self.assertEqual(("dead", 422, payload, "Article refusé"), result[0])


if __name__ == "__main__":
    unittest.main()
