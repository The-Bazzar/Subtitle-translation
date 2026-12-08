import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from subtitle_translation.artifacts import atomic_write_json, atomic_write_text


class AtomicWriteTests(unittest.TestCase):
    def test_failed_replace_preserves_existing_text_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "artifact.txt"
            path.write_text("old\n", encoding="utf-8")
            with patch("subtitle_translation.artifacts.os.replace", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    atomic_write_text(path, "new\n")
            self.assertEqual(path.read_text(encoding="utf-8"), "old\n")
            self.assertEqual([item.name for item in Path(directory).iterdir()], ["artifact.txt"])

    @unittest.skipIf(os.name == "nt", "POSIX file mode check")
    def test_atomic_write_preserves_existing_file_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "artifact.txt"
            path.write_text("old\n", encoding="utf-8")
            path.chmod(0o640)
            atomic_write_text(path, "new\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)

    def test_failed_replace_does_not_create_new_json_target(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "artifact.json"
            with patch("subtitle_translation.artifacts.os.replace", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    atomic_write_json(path, {"key": "value"})
            self.assertFalse(path.exists())
            self.assertEqual(list(Path(directory).iterdir()), [])


if __name__ == "__main__":
    unittest.main()
