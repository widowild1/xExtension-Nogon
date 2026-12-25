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

    def test_legacy_http_entry_gets_reason_from_http_code(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "nogon-dead-alice.jsonl")
            Path(path).write_text(json.dumps({
                "failed_at": 1,
                "http_code": 422,
                "payload": {"url": "https://example.com/a"},
            }) + "\n", encoding="utf-8")
            entries = dead_letter.read_entries(directory, "alice")
            self.assertEqual("http_422", entries[0]["reason"])


if __name__ == "__main__":
    unittest.main()
