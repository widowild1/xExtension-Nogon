import importlib.util
from pathlib import Path
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("nogon_php_runtime", ROOT / "bin" / "drain_nogon_queue.py")
nogon = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(nogon)


class PhpRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name)

    def write_php(self, name, version):
        path = self.root / name
        path.write_text(
            "#!/usr/bin/env bash\n"
            "if [[ \"$#\" -eq 2 && \"$2\" == *PHP_MAJOR_VERSION* ]]; then\n"
            f"    printf '%s' '{version}'\n"
            "    exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        path.chmod(0o755)
        return path

    def test_apache_php_version_is_selected(self):
        current = self.write_php("php", "8.6")
        apache_php = self.write_php("php8.2", "8.2")
        mods = self.root / "mods"
        mods.mkdir()
        (mods / "php8.2.load").write_text(
            "LoadModule php_module /usr/lib/apache2/modules/libphp8.2.so\n",
            encoding="utf-8",
        )

        selected = nogon.detect_php_binary(
            current_binary=str(current), directories=[str(mods)], override=""
        )

        self.assertEqual(str(apache_php), selected)

    def test_freshrss_php_override_is_selected(self):
        current = self.write_php("php", "8.6")
        override = self.write_php("php8.2", "8.2")

        selected = nogon.detect_php_binary(
            current_binary=str(current), directories=[], override=str(override)
        )

        self.assertEqual(str(override), selected)

    def test_current_php_is_the_fallback(self):
        current = self.write_php("php", "8.6")

        selected = nogon.detect_php_binary(
            current_binary=str(current), directories=[], override=""
        )

        self.assertEqual(str(current), selected)

    def test_override_must_match_the_apache_runtime(self):
        current = self.write_php("php", "8.6")
        apache_php = self.write_php("php8.2", "8.2")
        override = self.write_php("php8.6", "8.6")
        mods = self.root / "mods"
        mods.mkdir()
        (mods / "php8.2.conf").write_text(
            "LoadModule php_module /usr/lib/apache2/modules/libphp8.2.so\n",
            encoding="utf-8",
        )

        selected = nogon.detect_php_binary(
            current_binary=str(current), directories=[str(mods)], override=str(override)
        )

        self.assertEqual(str(apache_php), selected)


if __name__ == "__main__":
    unittest.main()
