import importlib.util
from importlib.machinery import SourceFileLoader
import json
import os
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
LOADER = SourceFileLoader("nogon_dead_letter", str(ROOT / "bin" / "nogon-dead-letter"))
SPEC = importlib.util.spec_from_loader(LOADER.name, LOADER)
dead_letter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(dead_letter)


class DeadLetterTests(unittest.TestCase):
    def test_safe_url_removes_credentials_and_query(self):
        self.assertEqual(
            "https://example.com/article",
            dead_letter.safe_url("https://user:secret@example.com/article?token=secret"),
        )

    def test_read_entries_is_read_only_and_expurges_url(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "nogon-dead-alice.jsonl")
            content = json.dumps({
                "failed_at": 1,
                "reason": "http_400",
                "http_code": 400,
                "payload": {"url": "https://example.com/a?token=secret"},
            }) + "\n"
            Path(path).write_text(content, encoding="utf-8")
            entries = dead_letter.read_entries(directory, "alice")
            self.assertEqual("https://example.com/a", entries[0]["url"])
            self.assertEqual("http_400", entries[0]["reason"])
            self.assertEqual(content, Path(path).read_text(encoding="utf-8"))

    def test_scalar_json_lines_are_invalid_not_crashing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "nogon-dead-alice.jsonl")
            Path(path).write_text("null\n[]\n", encoding="utf-8")
            entries = dead_letter.read_entries(directory, "alice")
            self.assertEqual(["invalid_payload", "invalid_payload"], [entry["reason"] for entry in entries])

    def test_legacy_http_entries_get_reasons_and_filter_correctly(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "nogon-dead-alice.jsonl")
            rows = [
                {"failed_at": 1, "http_code": 422, "payload": {"url": "https://example.com/a"}},
                {"failed_at": 2, "http_code": 400, "payload": {"url": "https://example.com/b"}},
                {"failed_at": 3, "http_code": 400, "payload": {"url": "https://example.com/c"}},
            ]
            Path(path).write_text(
                "".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8"
            )
            entries = dead_letter.read_entries(directory, "alice")
            self.assertEqual(
                ["http_422", "http_400", "http_400"],
                [entry["reason"] for entry in entries],
            )
            filtered = dead_letter.read_entries(directory, "alice", "http_400")
            self.assertEqual([2, 3], [entry["line"] for entry in filtered])


if __name__ == "__main__":
    unittest.main()
