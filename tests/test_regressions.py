import base64
import importlib.util
import json
import os
import tempfile
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("nogon_regressions", ROOT / "bin" / "drain_nogon_queue.py")
nogon = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nogon)


class DrainRegressionTests(unittest.TestCase):
    def setUp(self):
        nogon.stop_event.clear()

    def tearDown(self):
        nogon.stop_event.clear()

    def run_drain(self, item, outcome, flare=None, safe=True):
        with tempfile.TemporaryDirectory() as directory:
            queue = Path(directory) / "nogon-queue-alice.jsonl.in"
            queue.write_text(json.dumps(item) + "\n", encoding="utf-8")
            with patch.object(nogon, "DATA_DIR", directory), \
                    patch.object(nogon, "USE_BATCH", False), \
                    patch.object(nogon, "REQUEST_DELAY", 0), \
                    patch.object(nogon, "WORKERS", 1), \
                    patch.object(nogon, "is_safe_http_url", return_value=safe), \
                    patch.object(
                        nogon,
                        "resolve_nogon_credentials",
                        return_value=("https://example.invalid/api/add", "token", True, ""),
                    ), \
                    patch.object(nogon, "send_single_to_nogon", return_value=outcome) as send:
                if flare is not None:
                    with patch.object(nogon, "resolve_flare_settings", return_value=flare[0]), \
                            patch.object(nogon, "fetch_html_with_flare", return_value=flare[1]):
                        result = nogon.drain_user("alice")
                else:
                    result = nogon.drain_user("alice")
            processing = Path(directory) / "nogon-queue-alice.jsonl.processing"
            dead = Path(directory) / "nogon-dead-alice.jsonl"
            processing_rows = [json.loads(line) for line in processing.read_text(encoding="utf-8").splitlines()] if processing.exists() else []
            dead_rows = [json.loads(line) for line in dead.read_text(encoding="utf-8").splitlines()] if dead.exists() else []
            sent_payload = send.call_args.args[2] if send.call_args else None
        return result, processing_rows, dead_rows, sent_payload

    @staticmethod
    def item(**overrides):
        value = {
            "queued_at": 123,
            "fetch": False,
            "payload": {"url": "https://example.com/a", "title": "A", "text": "T"},
        }
        value.update(overrides)
        return value

    def test_retry_preserves_envelope(self):
        item = self.item(fetch_attempts=2)
        result, processing, _, _ = self.run_drain(item, ("retry", 500, "error"))
        self.assertTrue(result)
        self.assertEqual(1, len(processing))
        self.assertEqual(123, processing[0]["queued_at"])
        self.assertEqual(2, processing[0]["fetch_attempts"])
        self.assertEqual(item["payload"], processing[0]["payload"])

    def test_conflict_is_archived_not_lost(self):
        result, processing, dead, _ = self.run_drain(self.item(), ("conflict", 409, "duplicate"))
        self.assertTrue(result)
        self.assertEqual([], processing)
        self.assertEqual("conflict", dead[0]["reason"])
        self.assertEqual("A", dead[0]["payload"]["title"])

    def test_auth_failure_is_not_global_success(self):
        result, processing, _, _ = self.run_drain(self.item(), ("auth", 401, "bad token"))
        self.assertFalse(result)
        self.assertEqual(1, len(processing))
        self.assertFalse(nogon.stop_event.is_set())

    def test_fetch_html_is_sent_and_preserved_on_retry(self):
        item = self.item(fetch=True)
        flare = ((True, "http://127.0.0.1:8191", 60), ("<html>ok</html>", ""))
        result, processing, _, sent_payload = self.run_drain(item, ("retry", 500, "error"), flare)
        self.assertTrue(result)
        self.assertEqual("<html>ok</html>", sent_payload["html"])
        self.assertNotIn("text", sent_payload)
        self.assertFalse(processing[0]["fetch"])
        self.assertEqual("<html>ok</html>", processing[0]["payload"]["html"])
        self.assertEqual(123, processing[0]["queued_at"])

    def test_fetch_failure_keeps_attempt_metadata(self):
        item = self.item(fetch=True)
        flare = ((True, "http://127.0.0.1:8191", 60), (None, "down"))
        result, processing, _, sent_payload = self.run_drain(item, ("sent", 200, ""), flare)
        self.assertTrue(result)
        self.assertIsNone(sent_payload)
        self.assertTrue(processing[0]["fetch"])
        self.assertEqual(1, processing[0]["fetch_attempts"])
        self.assertEqual(123, processing[0]["queued_at"])

    def test_dns_failure_keeps_queue_for_retry(self):
        item = self.item()
        result, processing, dead, sent_payload = self.run_drain(item, ("sent", 200, ""), safe=None)
        self.assertTrue(result)
        self.assertIsNone(sent_payload)
        self.assertEqual([], dead)
        self.assertEqual(1, len(processing))
        self.assertEqual(123, processing[0]["queued_at"])

    def test_flare_down_never_disables_fetch(self):
        item = self.item(fetch=True, fetch_attempts=2)
        flare = ((True, "http://127.0.0.1:8191", 60), (None, "flare_down"))
        result, processing, dead, sent_payload = self.run_drain(item, ("sent", 200, ""), flare)
        self.assertTrue(result)
        self.assertIsNone(sent_payload)
        self.assertEqual([], dead)
        self.assertTrue(processing[0]["fetch"])
        self.assertEqual(3, processing[0]["fetch_attempts"])

    def test_private_ip_and_dns_are_rejected(self):
        for url in (
            "http://127.0.0.1/admin",
            "http://10.0.0.5/internal",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
        ):
            with self.subTest(url=url):
                self.assertFalse(nogon.is_valid_http_url(url))
        with patch.object(nogon.socket, "getaddrinfo", return_value=[(None, None, None, None, ("10.0.0.5", 443))]):
            self.assertFalse(nogon.is_safe_http_url("https://example.com/article"))
        with patch.object(nogon.socket, "getaddrinfo", side_effect=OSError("DNS down")):
            self.assertIsNone(nogon.is_safe_http_url("https://example.com/article"))

    def test_public_ip_is_accepted(self):
        self.assertTrue(nogon.is_valid_http_url("https://[2001:4860:4860::8888]/article"))

    def test_error_text_does_not_turn_500_into_conflict(self):
        payload = {"url": "https://example.com/a"}
        response = json.dumps({"results": [{"status": 500, "error": "already exists but failed"}]})
        with patch.object(nogon, "post_json", return_value=(200, response)):
            result = nogon.send_batch_to_nogon(
                "https://example.invalid/api/batch",
                "https://example.invalid/api/add",
                "token",
                [payload],
            )
        self.assertEqual("retry", result[0][0])

    def test_invalid_utf8_is_preserved_in_dead_letter_data(self):
        with tempfile.TemporaryDirectory() as directory:
            queue = Path(directory) / "queue.processing"
            queue.write_bytes(b"\xff\xfe\n")
            skipped = []
            batches = list(nogon.iter_stream_batches([str(queue)], 25, 1000000, skipped))
        self.assertEqual([], batches)
        self.assertEqual("invalid_utf8", skipped[0]["reason"])
        self.assertEqual(b"\xff\xfe", base64.b64decode(skipped[0]["raw"]["base64"]))

    def test_partial_environment_does_not_mix_credentials(self):
        with patch.dict(os.environ, {"NOGON_URL": "https://global.invalid", "NOGON_TOKEN": ""}, clear=True):
            self.assertEqual(
                ("https://global.invalid", "", True, ""),
                nogon.resolve_nogon_credentials("alice", allow_env=True),
            )

    def test_invalid_username_is_rejected(self):
        self.assertFalse(nogon.is_valid_username("../other"))
        self.assertEqual(("", "", True, ""), nogon.resolve_nogon_credentials("../other"))


class RedirectRegressionTests(unittest.TestCase):
    def test_redirect_is_not_followed(self):
        seen = []

        class Target(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append(self.path)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        target = HTTPServer(("127.0.0.1", 0), Target)
        Thread(target=target.serve_forever, daemon=True).start()

        class Redirect(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{target.server_port}/capture")
                self.end_headers()

            do_GET = do_POST

            def log_message(self, *args):
                pass

        source = HTTPServer(("127.0.0.1", 0), Redirect)
        Thread(target=source.serve_forever, daemon=True).start()
        try:
            source_url = f"http://127.0.0.1:{source.server_port}/start"
            with patch.object(nogon, "is_safe_http_url", side_effect=lambda url: url == source_url):
                self.assertFalse(nogon.is_safe_redirect_chain(source_url))
            self.assertEqual([], seen)
            with self.assertRaises(urllib.error.HTTPError) as caught:
                nogon.post_json(
                    source_url,
                    "test-token",
                    {"url": "https://example.com"},
                )
            self.assertEqual(302, caught.exception.code)
            self.assertEqual([], seen)
            caught.exception.close()
        finally:
            source.shutdown()
            target.shutdown()
            source.server_close()
            target.server_close()


if __name__ == "__main__":
    unittest.main()
