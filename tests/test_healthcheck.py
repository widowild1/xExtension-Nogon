import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "bin" / "nogon-healthcheck.sh"


class HealthcheckTests(unittest.TestCase):
    @staticmethod
    def write_executable(path, content):
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)

    def run_healthcheck(
        self,
        batch_response,
        stats_response='{"doc_count":1}',
        search_response='{"total":1}',
        batch_curl_error=False,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            freshrss_dir = root / "freshrss"
            config = freshrss_dir / "data" / "users" / "alice" / "config.php"
            config.parent.mkdir(parents=True)
            config.write_text("<?php return [];\n", encoding="utf-8")

            php_stub = """#!/usr/bin/env bash
if [[ "$#" -eq 2 && "$2" == *PHP_MAJOR_VERSION* ]]; then
    printf '8.2'
    exit 0
fi
printf '%s' '{"api_url":"http://nogon.test","endpoint_path":"/api/add","api_token":"test-token","api_origin":"http://nogon.test"}'
"""
            self.write_executable(fake_bin / "php", php_stub)
            self.write_executable(fake_bin / "php8.2", php_stub)
            self.write_executable(
                fake_bin / "systemctl",
                """#!/usr/bin/env bash
case "$1" in
    is-active) exit 0 ;;
    is-failed) exit 1 ;;
    show)
        if [[ "$2" == "nogon-drain.timer" ]]; then
            printf 'imminent\\n'
        else
            printf 'success\\n'
        fi
        ;;
esac
exit 0
""",
            )
            self.write_executable(
                fake_bin / "curl",
                """#!/usr/bin/env bash
url=""
for arg in "$@"; do
    case "$arg" in
        http://*|https://*) url="$arg" ;;
    esac
done
if [[ "$url" == */api/batch ]]; then
    if [[ "$FAKE_BATCH_CURL_ERROR" == "1" ]]; then
        exit 7
    fi
    printf '%s' "$FAKE_BATCH_RESPONSE"
elif [[ "$url" == */api/stats ]]; then
    printf '%s' "$FAKE_STATS_RESPONSE"
elif [[ "$url" == */api/search* ]]; then
    printf '%s' "$FAKE_SEARCH_RESPONSE"
else
    printf '200'
fi
""",
            )

            env = os.environ.copy()
            env.update({
                "PATH": f"{fake_bin}:{env['PATH']}",
                "FRESHRSS_USER": "alice",
                "FRESHRSS_DIR": str(freshrss_dir),
                "NOGON_BASE_URL": "http://nogon.test",
                "NOGON_ORIGIN": "http://nogon.test",
                "FAKE_BATCH_RESPONSE": batch_response,
                "FAKE_STATS_RESPONSE": stats_response,
                "FAKE_SEARCH_RESPONSE": search_response,
                "FAKE_BATCH_CURL_ERROR": "1" if batch_curl_error else "0",
            })
            return subprocess.run(
                ["bash", str(SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=20,
            )

    def test_empty_batch_400_is_accepted(self):
        result = self.run_healthcheck(
            'HTTP/1.1 400 Bad Request\n\n{"error":"empty batch"}'
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("HTTP 400 sur ops vide", result.stdout)

    def test_other_400_is_rejected(self):
        result = self.run_healthcheck(
            'HTTP/1.1 400 Bad Request\n\n{"error":"invalid token"}'
        )
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("Réponse inattendue", result.stdout)

    def test_403_is_rejected(self):
        result = self.run_healthcheck(
            'HTTP/1.1 403 Forbidden\n\n{"error":"bad token"}'
        )
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("Rejet HTTP 403", result.stdout)

    def test_invalid_stats_and_search_are_rejected(self):
        result = self.run_healthcheck(
            'HTTP/1.1 400 Bad Request\n\n{"error":"empty batch"}',
            stats_response="not-json",
            search_response="not-json",
        )
        self.assertEqual(1, result.returncode, result.stdout + result.stderr)
        self.assertIn("API de recherche indisponible", result.stdout)

    def test_curl_failure_is_not_hidden(self):
        result = self.run_healthcheck(
            'HTTP/1.1 400 Bad Request\n\n{"error":"empty batch"}',
            batch_curl_error=True,
        )
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)

    def test_error_json_is_not_a_healthy_response(self):
        result = self.run_healthcheck(
            'HTTP/1.1 400 Bad Request\n\n{"error":"empty batch"}',
            stats_response='{"error":"unauthorized"}',
            search_response='{"error":"unauthorized"}',
        )
        self.assertNotEqual(0, result.returncode, result.stdout + result.stderr)
        self.assertIn("API de recherche indisponible", result.stdout)


if __name__ == "__main__":
    unittest.main()
