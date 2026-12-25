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

    def run_healthcheck(self, batch_response):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            freshrss_dir = root / "freshrss"
            config = freshrss_dir / "data" / "users" / "alice" / "config.php"
            config.parent.mkdir(parents=True)
            config.write_text("<?php return [];\n", encoding="utf-8")

            self.write_executable(
                fake_bin / "php",
                "#!/usr/bin/env bash\nprintf 'test-token'\n",
            )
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
    printf '%s' "$FAKE_BATCH_RESPONSE"
elif [[ "$url" == */api/stats ]]; then
    printf '%s' '{"doc_count":1}'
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


if __name__ == "__main__":
    unittest.main()
