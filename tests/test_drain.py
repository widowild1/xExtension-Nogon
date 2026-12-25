import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("nogon_drain", ROOT / "bin" / "drain_nogon_queue.py")
nogon = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nogon)


class DrainTests(unittest.TestCase):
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
                        nogon, "send_single_to_nogon", return_value=("dead", 422),
                    ):
                self.assertTrue(nogon.drain_user("alice"))
            dead_path = os.path.join(directory, "nogon-dead-alice.jsonl")
            entry = json.loads(Path(dead_path).read_text(encoding="utf-8"))
        self.assertEqual("http_422", entry["reason"])
        self.assertEqual(422, entry["http_code"])


if __name__ == "__main__":
    unittest.main()
